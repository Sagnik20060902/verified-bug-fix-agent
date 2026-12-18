"""FastAPI application: run lifecycle, SSE streaming, replay, healthcheck, and static UI."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from backend.config import FRONTEND_DIR, RUNS_DIR, get_settings, with_llm_overrides
from backend.events import EventBus, load_events_from_file
from backend.llm import LLMClient
from backend.orchestrator import RunOrchestrator
from backend.sandbox import check_docker_available

GITHUB_REPO_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def validate_github_url(url: str) -> str:
    """Validate and normalize a public GitHub repository URL."""
    cleaned = (url or "").strip()
    match = GITHUB_REPO_RE.match(cleaned)
    if not match:
        raise ValueError(
            "Invalid repository URL. Must match https://github.com/{owner}/{repo}."
        )
    owner, repo = match.group(1), match.group(2)
    if owner in (".", "..") or repo in (".", ".."):
        raise ValueError("Invalid owner or repository name in GitHub URL.")
    return f"https://github.com/{owner}/{repo}"


class CreateRunRequest(BaseModel):
    repo_url: str
    llm_provider: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = None
    llm_base_url: str | None = None


class RunState:
    def __init__(self, run_id: str, repo_url: str, bus: EventBus) -> None:
        self.run_id = run_id
        self.repo_url = repo_url
        self.bus = bus
        self.status = "running"
        self.result: dict[str, Any] | None = None


class RunManager:
    """Tracks the single active run, historical runs, and per-IP rate limiting."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.active_run_id: str | None = None
        self.runs: dict[str, RunState] = {}
        self.ip_timestamps: dict[str, list[float]] = defaultdict(list)

    def check_rate_limit(self, client_ip: str, limit_per_hour: int) -> bool:
        now = time.time()
        cutoff = now - 3600.0
        with self._lock:
            recent = [t for t in self.ip_timestamps[client_ip] if t >= cutoff]
            self.ip_timestamps[client_ip] = recent
            if len(recent) >= limit_per_hour:
                return False
            recent.append(now)
            return True

    def is_busy(self) -> bool:
        with self._lock:
            return self.active_run_id is not None

    def try_acquire_run(self, run_id: str, repo_url: str, bus: EventBus) -> RunState | None:
        with self._lock:
            if self.active_run_id is not None:
                return None
            state = RunState(run_id=run_id, repo_url=repo_url, bus=bus)
            self.active_run_id = run_id
            self.runs[run_id] = state
            return state

    def finish_run(self, run_id: str, result_dict: dict[str, Any]) -> None:
        with self._lock:
            if run_id in self.runs:
                self.runs[run_id].status = "completed"
                self.runs[run_id].result = result_dict
            if self.active_run_id == run_id:
                self.active_run_id = None


manager = RunManager()
app = FastAPI(title="Verified Bug-Fix Agent", version="1.0.0")


@app.get("/", response_class=HTMLResponse)
async def serve_index() -> FileResponse:
    index_path = FRONTEND_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="Frontend index.html not found.")
    return FileResponse(index_path)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    return Response(status_code=204)


@app.get("/healthz")
async def healthz() -> JSONResponse:
    settings = get_settings()
    docker_ok, docker_detail = check_docker_available()
    llm_ok = LLMClient(settings).is_configured()
    sandbox_ready = docker_ok or settings.sandbox_mode == "local"
    return JSONResponse(
        status_code=200 if sandbox_ready else 503,
        content={
            "status": "ok" if sandbox_ready else "degraded",
            "sandbox_mode": settings.sandbox_mode,
            "docker": docker_ok,
            "docker_detail": docker_detail,
            "byok": True,
            "server_llm_configured": llm_ok,
            "server_llm_provider": settings.llm_provider if llm_ok else None,
            "server_llm_model": settings.llm_model if llm_ok else None,
        },
    )


@app.post("/api/runs", status_code=status.HTTP_202_ACCEPTED)
async def start_run(
    body: CreateRunRequest,
    request: Request,
    x_access_code: str | None = Header(default=None),
) -> dict[str, str]:
    base_settings = get_settings()

    if base_settings.access_code and x_access_code != base_settings.access_code:
        raise HTTPException(status_code=401, detail="Invalid or missing access code.")

    try:
        normalized_url = validate_github_url(body.repo_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        run_settings = with_llm_overrides(
            base_settings,
            provider=body.llm_provider,
            model=body.llm_model,
            api_key=body.llm_api_key,
            base_url=body.llm_base_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not LLMClient(run_settings).is_configured():
        raise HTTPException(
            status_code=400,
            detail="Missing LLM API key. Enter your API key (BYOK) in the form or configure LLM_API_KEY on the server.",
        )

    if run_settings.sandbox_mode == "docker":
        docker_ok, docker_detail = check_docker_available()
        if not docker_ok:
            raise HTTPException(
                status_code=503,
                detail=f"Docker sandbox unavailable: {docker_detail}",
            )

    if manager.is_busy():
        raise HTTPException(
            status_code=409,
            detail="Another verification run is currently active. Please wait for it to finish.",
        )

    client_ip = request.client.host if request.client else "unknown"
    if not manager.check_rate_limit(client_ip, run_settings.rate_limit_per_hour):
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({run_settings.rate_limit_per_hour} runs per hour).",
        )

    run_id = uuid.uuid4().hex[:12]
    log_path = RUNS_DIR / run_id / "events.jsonl"
    bus = EventBus(run_id, log_path)
    state = manager.try_acquire_run(run_id, normalized_url, bus)
    if state is None:
        raise HTTPException(
            status_code=409,
            detail="Another verification run is currently active. Please wait for it to finish.",
        )

    def _worker() -> None:
        orch = RunOrchestrator(
            normalized_url,
            run_id=run_id,
            settings=run_settings,
            event_bus=bus,
        )
        res = orch.run()
        manager.finish_run(run_id, res.model_dump())

    thread = threading.Thread(target=_worker, name=f"run-{run_id}", daemon=True)
    thread.start()
    return {"run_id": run_id}


@app.get("/api/runs/{run_id}")
async def get_run_status(run_id: str) -> dict[str, Any]:
    state = manager.runs.get(run_id)
    if state is not None:
        return {
            "run_id": run_id,
            "repo_url": state.repo_url,
            "status": state.status,
            "result": state.result,
            "events": [e.to_dict() for e in state.bus.events],
        }

    run_dir = RUNS_DIR / run_id
    log_path = run_dir / "events.jsonl"
    result_path = run_dir / "result.json"
    if not log_path.exists() and not result_path.exists():
        raise HTTPException(status_code=404, detail="Run not found.")

    result_data = None
    if result_path.is_file():
        result_data = json.loads(result_path.read_text(encoding="utf-8"))

    events = load_events_from_file(log_path)
    return {
        "run_id": run_id,
        "status": "completed" if result_data is not None else "unknown",
        "result": result_data,
        "events": events,
    }


@app.get("/api/runs/{run_id}/events")
async def stream_run_events(run_id: str) -> StreamingResponse:
    state = manager.runs.get(run_id)
    if state is None:
        log_path = RUNS_DIR / run_id / "events.jsonl"
        if not log_path.is_file():
            raise HTTPException(status_code=404, detail="Run not found.")
        return await replay_run_events(run_id, fast=1)

    history, queue = state.bus.subscribe()
    finished = state.status == "completed"

    async def event_generator():
        try:
            for ev in history:
                yield f"event: {ev.type}\ndata: {ev.to_json()}\n\n"
                if ev.type == "result":
                    return

            if finished:
                return

            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue

                if ev is None:
                    break
                yield f"event: {ev.type}\ndata: {ev.to_json()}\n\n"
                if ev.type == "result":
                    break
        finally:
            state.bus.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/replay/{run_id}")
async def replay_run_events(run_id: str, fast: int = 0) -> StreamingResponse:
    log_path = RUNS_DIR / run_id / "events.jsonl"
    if not log_path.is_file():
        raise HTTPException(status_code=404, detail="Stored run log not found.")

    events = load_events_from_file(log_path)
    delay = 0.0 if fast else 0.12

    async def replay_generator():
        for ev in events:
            ev_type = ev.get("type", "message")
            yield f"event: {ev_type}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
            if delay:
                await asyncio.sleep(delay)

    return StreamingResponse(
        replay_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
