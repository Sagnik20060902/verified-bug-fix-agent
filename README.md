# Verified Bug-Fix Agent

An autonomous repository bug-auditor and verified patch agent. Point it at a public GitHub repository (or local path) in any language with an automated test suite—it finds logic bugs, proves each bug is real with a deterministic failing test, writes a minimal guarded patch, and verifies the entire original test suite still passes.

> **Core Product Principle:** The agent reports a bug **only** if:
> 1. A newly written test in the repo's own test framework fails deterministically because of the bug (`V1–V4`).
> 2. A guarded source-only patch makes that test pass (`V5–V6`).
> 3. Every baseline test still passes with zero regressions (`V7–V8`).

---

## Architecture

```
Browser (frontend/index.html)
  │  POST /api/runs  ──►  GET /api/runs/{id}/events (SSE)
  ▼
FastAPI (backend/app.py)
  └──► RunOrchestrator (backend/orchestrator.py)
         ├──► SandboxRunner (backend/sandbox.py) ──► Docker (--network none for tests)
         ├──► Language Profiles (backend/profiles/*.yaml) + JUnit Parser (backend/parsers/junit.py)
         └──► LLM Stages (backend/agent/stages.py + guards.py)
```

### Verification Pipeline (`B1–B2`, `V1–V8`)

1. **Clone & Detect**: Clones the repository (`--depth 1`, capped at 50 MB / 5,000 files) and detects a Verified language profile or proposes best-effort install/test commands (up to 3 attempts).
2. **Setup & Baseline (`B1–B2`)**: Installs dependencies inside the container (network enabled), snapshots a clean git baseline commit, then runs the full existing test suite with **network disabled** (`--network none`). All baseline tests must pass.
3. **Triage**: Shortlists source files using boundary/comparison/coverage heuristics and identifies up to 6 suspicious functions with concrete reasoning.
4. **Hypothesis & Proof (`V1–V4`)**: Writes one new test file in the repo's own framework, verifies it is discovered (`V1`), fails with a real assertion or source-file runtime error—not an import/compile error (`V2`), fails identically across two runs (`V3`), and locks its SHA-256 hash (`V4`).
5. **Patch & Regression Verification (`V5–V8`)**: Applies up to 3 patch attempts validated by strict safety guards (`V5`: no edits to tests/config/lockfiles, `<= 60` changed lines, `<= 3` files, unique `old` match), confirms the new test passes (`V6`), re-runs the full suite with zero regressions (`V7`), and verifies stability on a final run (`V8`).

---

## Language Support

| Level | Languages / Runners | Evidence |
| --- | --- | --- |
| **Verified** | Python (`pytest`), JavaScript (`Jest`), Java (`Maven + JUnit`), C++ (`CMake + GTest/Catch2`) | Normalized JUnit XML report (`V1–V8`) |
| **Best effort** | Any language/runner with an automated test command (e.g., Go, Rust, Gradle, Vitest, Mocha) | Exit-code verification (up to 3 setup proposals) |

---

## Bring Your Own Key (BYOK)

Judges and users do **not** need a server-side `.env` API key to run the agent:

- **Web UI**: Select your provider (`OpenAI`, `Anthropic`, or `Google Gemini`), optional model/base URL, and paste your own API key directly into the form.
- **API (`POST /api/runs`)**: Pass `llm_provider`, `llm_model`, `llm_api_key`, and optional `llm_base_url` in the request JSON.
- **CLI**: Pass `--provider`, `--model`, `--api-key`, and `--base-url` flags.
- **Key isolation**: Supplied keys stay strictly in memory for that single run—never persisted to `.env`, `events.jsonl`, `result.json`, or passed into Docker sandbox containers. If a server-side `LLM_API_KEY` is configured in `.env`, the UI/API key field becomes optional.

---

## API Endpoints

| Method & Path | Description |
| --- | --- |
| `GET /` | Single-page live log, BYOK selector, and result UI (`?replay={run_id}` supported) |
| `POST /api/runs` | Start a run (`{"repo_url": "https://github.com/owner/repo", "llm_provider": "openai", "llm_api_key": "..."}`); returns `202` with `run_id` |
| `GET /api/runs/{id}/events` | Server-Sent Events (SSE) stream of plain-English progress and check events |
| `GET /api/runs/{id}` | Current run status, event list, and final `RunResult` JSON |
| `GET /api/replay/{id}` | SSE replay of a stored `runs/{id}/events.jsonl` log |
| `GET /healthz` | Docker daemon, BYOK support, and server LLM configuration health check |

---

## Quick Start

### 1. Build the Sandbox Image

```bash
docker build -t bugfix-sandbox:latest -f sandbox/Dockerfile .
```

### 2. Install Backend Dependencies

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 3. Optional Server Defaults (`.env`)

For a pure **BYOK** deployment, no `.env` is required (the default is `SANDBOX_MODE=docker`). If you want default server credentials or local mode, copy [.env.example](.env.example) to `.env`:

```env
LLM_PROVIDER=openai              # openai, anthropic, gemini, or mock
LLM_MODEL=gpt-4o-mini
LLM_API_KEY=                     # optional when using BYOK in the UI
SANDBOX_MODE=docker              # docker (default) or local
```

Optional controls: `LLM_BASE_URL`, `ACCESS_CODE`, `MAX_HYPOTHESES`, `MAX_PATCH_ATTEMPTS`, `MAX_LLM_CALLS`, `MAX_TOKENS_PER_RUN`, `RUN_TIMEOUT_SECONDS`.

### 4. Run the Web UI or CLI

**Web UI:**

```bash
uvicorn backend.app:app --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000` in your browser, paste a public GitHub repository URL, choose your provider, and enter your API key.

**CLI:**

```bash
python -m backend.orchestrator https://github.com/owner/repo --provider openai --api-key sk-...
```

**Batch Evaluation:**

```bash
python -m eval.run_all --repos https://github.com/owner/repo1 https://github.com/owner/repo2 --repeats 3
```

---

## Running Tests

```bash
pytest -v
```

---

## Project Layout

```
.
├── backend/
│   ├── app.py                 # FastAPI routes, SSE streaming, rate limiting, UI serving
│   ├── config.py              # Environment settings and run limits
│   ├── events.py              # JSONL event persistence and SSE EventBus
│   ├── llm.py                 # Multi-provider JSON LLM client with caps & retries
│   ├── orchestrator.py        # Verification state machine and CLI entrypoint
│   ├── sandbox.py             # Docker sandbox execution, cloning, git baseline/reset/diff
│   ├── verification.py        # B1-B2 and V1-V8 verification logic
│   ├── agent/
│   │   ├── guards.py          # Anti-cheating patch and path guards
│   │   ├── models.py          # Pydantic schemas
│   │   ├── prompts.py         # Stage prompt templates
│   │   └── stages.py          # Shortlist heuristic, triage, hypothesis, patch, best-effort setup
│   ├── parsers/
│   │   └── junit.py           # Unified JUnit XML parser
│   └── profiles/
│       ├── python.yaml
│       ├── javascript.yaml
│       ├── java.yaml
│       └── cpp.yaml
├── eval/
│   └── run_all.py             # Multi-run CSV evaluation harness
├── frontend/
│   └── index.html             # Single-page live log & diff UI
├── sandbox/
│   └── Dockerfile             # Multi-language Ubuntu 24.04 sandbox image
├── tests/                     # Unit and end-to-end tests
├── .env.example
├── pytest.ini
└── requirements.txt
```
