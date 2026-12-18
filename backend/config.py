"""Central configuration and limits (TRD Section 11)."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
RUNS_DIR = BASE_DIR / "runs"
PROFILES_DIR = Path(__file__).resolve().parent / "profiles"
FRONTEND_DIR = BASE_DIR / "frontend"

SUPPORTED_PROVIDERS = {"openai", "anthropic", "gemini", "mock"}
DEFAULT_MODELS = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-sonnet-latest",
    "gemini": "gemini-3.5-flash-lite",
    "mock": "mock",
}


@dataclass(frozen=True)
class Settings:
    llm_provider: str = os.getenv("LLM_PROVIDER", "openai").lower()
    llm_model: str = os.getenv("LLM_MODEL", "gpt-4o-mini")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_base_url: str = os.getenv("LLM_BASE_URL", "")

    sandbox_mode: str = os.getenv("SANDBOX_MODE", "docker").lower()
    sandbox_image: str = os.getenv("SANDBOX_IMAGE", "bugfix-sandbox:latest")

    max_hypotheses: int = int(os.getenv("MAX_HYPOTHESES", "6"))
    max_patch_attempts: int = int(os.getenv("MAX_PATCH_ATTEMPTS", "3"))
    max_llm_calls: int = int(os.getenv("MAX_LLM_CALLS", "40"))
    max_tokens_per_run: int = int(os.getenv("MAX_TOKENS_PER_RUN", "400000"))

    command_timeout_seconds: int = int(os.getenv("COMMAND_TIMEOUT_SECONDS", "120"))
    setup_timeout_seconds: int = int(os.getenv("SETUP_TIMEOUT_SECONDS", "300"))
    run_timeout_seconds: int = int(os.getenv("RUN_TIMEOUT_SECONDS", "600"))

    max_clone_size_mb: int = int(os.getenv("MAX_CLONE_SIZE_MB", "50"))
    max_clone_files: int = int(os.getenv("MAX_CLONE_FILES", "5000"))
    max_output_chars: int = int(os.getenv("MAX_OUTPUT_CHARS", "4000"))

    access_code: str = os.getenv("ACCESS_CODE", "")
    rate_limit_per_hour: int = int(os.getenv("RATE_LIMIT_PER_HOUR", "5"))


def get_settings() -> Settings:
    """Return fresh settings loaded from current environment variables and .env."""
    load_dotenv(override=False)
    return Settings(
        llm_provider=os.getenv("LLM_PROVIDER", "openai").lower(),
        llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini"),
        llm_api_key=os.getenv("LLM_API_KEY", ""),
        llm_base_url=os.getenv("LLM_BASE_URL", ""),
        sandbox_mode=os.getenv("SANDBOX_MODE", "docker").lower(),
        sandbox_image=os.getenv("SANDBOX_IMAGE", "bugfix-sandbox:latest"),
        max_hypotheses=int(os.getenv("MAX_HYPOTHESES", "6")),
        max_patch_attempts=int(os.getenv("MAX_PATCH_ATTEMPTS", "3")),
        max_llm_calls=int(os.getenv("MAX_LLM_CALLS", "40")),
        max_tokens_per_run=int(os.getenv("MAX_TOKENS_PER_RUN", "400000")),
        command_timeout_seconds=int(os.getenv("COMMAND_TIMEOUT_SECONDS", "120")),
        setup_timeout_seconds=int(os.getenv("SETUP_TIMEOUT_SECONDS", "300")),
        run_timeout_seconds=int(os.getenv("RUN_TIMEOUT_SECONDS", "600")),
        max_clone_size_mb=int(os.getenv("MAX_CLONE_SIZE_MB", "50")),
        max_clone_files=int(os.getenv("MAX_CLONE_FILES", "5000")),
        max_output_chars=int(os.getenv("MAX_OUTPUT_CHARS", "4000")),
        access_code=os.getenv("ACCESS_CODE", ""),
        rate_limit_per_hour=int(os.getenv("RATE_LIMIT_PER_HOUR", "5")),
    )


def with_llm_overrides(
    base: Settings,
    *,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> Settings:
    """Return a per-run Settings copy with BYOK overrides applied in memory."""
    chosen_provider = (provider or "").strip().lower() or base.llm_provider
    if chosen_provider not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported LLM provider {chosen_provider!r}. Choose one of: openai, anthropic, gemini."
        )

    cleaned_model = (model or "").strip()
    if cleaned_model:
        chosen_model = cleaned_model
    elif chosen_provider != base.llm_provider:
        chosen_model = DEFAULT_MODELS[chosen_provider]
    else:
        chosen_model = base.llm_model or DEFAULT_MODELS[chosen_provider]

    cleaned_key = (api_key or "").strip()
    chosen_key = cleaned_key if cleaned_key else base.llm_api_key

    if base_url is not None and base_url.strip():
        chosen_base_url = base_url.strip()
    elif chosen_provider == "openai":
        chosen_base_url = base.llm_base_url
    else:
        chosen_base_url = ""

    return replace(
        base,
        llm_provider=chosen_provider,
        llm_model=chosen_model,
        llm_api_key=chosen_key,
        llm_base_url=chosen_base_url,
    )
