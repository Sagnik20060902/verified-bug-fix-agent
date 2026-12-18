"""Thin LLM provider wrapper with JSON parsing, retry/backoff, and call/token caps."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Type, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from backend.config import Settings

T = TypeVar("T", bound=BaseModel)


class BudgetExceededError(Exception):
    """Raised when LLM call or token caps are reached."""


class LLMUnavailableError(Exception):
    """Raised when the LLM API fails after retries or is misconfigured."""


@dataclass
class LLMUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


def extract_json_object(raw_text: str) -> Any:
    """Parse JSON from raw LLM output, tolerating optional markdown code fences."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise


class LLMClient:
    """Unified JSON-in / JSON-out LLM client enforcing per-run caps."""

    def __init__(
        self,
        settings: Settings,
        mock_handler: Callable[[str, str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.settings = settings
        self.usage = LLMUsage()
        self.mock_handler = mock_handler

    def is_configured(self) -> bool:
        if self.settings.llm_provider == "mock":
            return True
        return bool(self.settings.llm_api_key and self.settings.llm_api_key != "your-api-key-here")

    def _check_budget(self) -> None:
        if self.usage.calls >= self.settings.max_llm_calls:
            raise BudgetExceededError(
                f"Reached LLM call cap ({self.settings.max_llm_calls} calls)."
            )
        if self.usage.total_tokens >= self.settings.max_tokens_per_run:
            raise BudgetExceededError(
                f"Reached token cap ({self.settings.max_tokens_per_run} tokens)."
            )

    def complete_json(
        self,
        stage: str,
        system_prompt: str,
        user_prompt: str,
        schema: Type[T],
    ) -> T:
        """Call the LLM and validate output against a Pydantic schema, retrying once on parse error."""
        last_error: Exception | None = None
        prompt = user_prompt

        for parse_attempt in range(2):
            self._check_budget()
            raw_text, p_tok, c_tok = self._call_with_retry(stage, system_prompt, prompt)
            self.usage.calls += 1
            self.usage.prompt_tokens += p_tok
            self.usage.completion_tokens += c_tok

            if self.usage.total_tokens > self.settings.max_tokens_per_run:
                raise BudgetExceededError(
                    f"Reached token cap ({self.settings.max_tokens_per_run} tokens)."
                )

            try:
                parsed = extract_json_object(raw_text)
                return schema.model_validate(parsed)
            except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                last_error = exc
                if parse_attempt == 0:
                    prompt = (
                        f"{user_prompt}\n\n"
                        f"Your previous response failed JSON/schema validation:\n{exc}\n"
                        f"Return ONLY valid JSON matching the requested schema."
                    )

        raise LLMUnavailableError(f"LLM returned invalid JSON after retry in stage '{stage}': {last_error}")

    def _call_with_retry(self, stage: str, system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        if self.settings.llm_provider == "mock":
            if self.mock_handler is None:
                raise LLMUnavailableError("LLM_PROVIDER=mock requires a mock_handler.")
            data = self.mock_handler(stage, system_prompt, user_prompt)
            text = json.dumps(data)
            return text, max(100, len(user_prompt) // 4), max(50, len(text) // 4)

        if not self.is_configured():
            raise LLMUnavailableError("LLM_API_KEY is not configured.")

        delays = (1.0, 2.0)
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                return self._dispatch(system_prompt, user_prompt)
            except Exception as exc:
                last_exc = exc
                if attempt < len(delays):
                    time.sleep(delays[attempt])
        err_msg = str(last_exc)
        if self.settings.llm_api_key:
            err_msg = err_msg.replace(self.settings.llm_api_key, "[REDACTED]")
        raise LLMUnavailableError(f"LLM API failed after 3 attempts: {err_msg}")

    def _dispatch(self, system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        provider = self.settings.llm_provider
        if provider == "openai":
            return self._call_openai(system_prompt, user_prompt)
        if provider == "anthropic":
            return self._call_anthropic(system_prompt, user_prompt)
        if provider == "gemini":
            return self._call_gemini(system_prompt, user_prompt)
        raise LLMUnavailableError(f"Unsupported LLM_PROVIDER: {provider}")

    def _call_openai(self, system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        base = (self.settings.llm_base_url or "https://api.openai.com/v1").rstrip("/")
        url = f"{base}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.settings.llm_model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            body = resp.json()

        text = body["choices"][0]["message"]["content"]
        usage = body.get("usage", {})
        return (
            text,
            int(usage.get("prompt_tokens", len(user_prompt) // 4)),
            int(usage.get("completion_tokens", len(text) // 4)),
        )

    def _call_anthropic(self, system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "x-api-key": self.settings.llm_api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.settings.llm_model,
            "max_tokens": 4096,
            "temperature": 0.1,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            body = resp.json()

        blocks = body.get("content", [])
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        usage = body.get("usage", {})
        return (
            text,
            int(usage.get("input_tokens", len(user_prompt) // 4)),
            int(usage.get("output_tokens", len(text) // 4)),
        )

    def _call_gemini(self, system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        model = self.settings.llm_model.removeprefix("models/")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.settings.llm_api_key,
        }
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(url, headers=headers, json=payload)
            if resp.is_error:
                raise RuntimeError(f"Gemini HTTP {resp.status_code}: {resp.text[:400]}")
            body = resp.json()

        candidates = body.get("candidates", [])
        parts = candidates[0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts)
        meta = body.get("usageMetadata", {})
        return (
            text,
            int(meta.get("promptTokenCount", len(user_prompt) // 4)),
            int(meta.get("candidatesTokenCount", len(text) // 4)),
        )
