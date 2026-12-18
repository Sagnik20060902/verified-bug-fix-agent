"""Unit tests for URL validation, language profile detection, and FastAPI routes."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import app, manager, validate_github_url
from backend.config import Settings, with_llm_overrides
from backend.profiles import detect_verified_profile


def test_validate_github_url():
    assert validate_github_url("https://github.com/octocat/Hello-World") == "https://github.com/octocat/Hello-World"
    assert validate_github_url("https://github.com/octocat/Hello-World.git/") == "https://github.com/octocat/Hello-World"

    for bad in [
        "http://github.com/octocat/Hello-World",
        "https://gitlab.com/octocat/Hello-World",
        "https://github.com/octocat",
        "https://github.com/octocat/Hello-World/issues",
        "file:///etc/passwd",
        "",
    ]:
        with pytest.raises(ValueError):
            validate_github_url(bad)


def test_detect_verified_profiles_and_best_effort(tmp_path: Path):
    py_repo = tmp_path / "py_app"
    py_repo.mkdir()
    (py_repo / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (py_repo / "app.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
    assert detect_verified_profile(py_repo).name == "python"

    js_repo = tmp_path / "js_app"
    js_repo.mkdir()
    (js_repo / "package.json").write_text('{"devDependencies": {"jest": "^29.0.0"}}', encoding="utf-8")
    assert detect_verified_profile(js_repo).name == "javascript"

    java_repo = tmp_path / "java_app"
    java_repo.mkdir()
    (java_repo / "pom.xml").write_text("<project></project>", encoding="utf-8")
    assert detect_verified_profile(java_repo).name == "java"

    cpp_repo = tmp_path / "cpp_app"
    cpp_repo.mkdir()
    (cpp_repo / "CMakeLists.txt").write_text("find_package(GTest REQUIRED)\n", encoding="utf-8")
    assert detect_verified_profile(cpp_repo).name == "cpp"

    # Vitest JS repo should NOT falsely match Jest profile -> routes to best effort
    vitest_repo = tmp_path / "vitest_app"
    vitest_repo.mkdir()
    (vitest_repo / "package.json").write_text('{"devDependencies": {"vitest": "^1.0.0"}}', encoding="utf-8")
    assert detect_verified_profile(vitest_repo) is None

    # Safe placeholder replacement even when shell command contains braces
    java_prof = detect_verified_profile(java_repo)
    assert java_prof.format_test_one("src/test/java/com/demo/BugTest.java").endswith("-Dtest=BugTest")
    from backend.profiles import LanguageProfile
    be_prof = LanguageProfile(
        name="awk-test",
        display_name="Awk",
        support_level="best_effort",
        setup=[],
        test_all="echo {ok}",
        test_one="run {test_path} && echo {ok}",
        report=None,
        test_dir_hint="tests",
        test_file_pattern="*test*",
        source_extensions=(),
        ignore_dirs=(),
    )
    assert be_prof.format_test_one("tests/t1.txt") == "run tests/t1.txt && echo {ok}"


def test_with_llm_overrides_byok():
    base = Settings(llm_provider="openai", llm_model="gpt-4o-mini", llm_api_key="")
    s1 = with_llm_overrides(base, provider="anthropic", api_key="sk-ant-123")
    assert s1.llm_provider == "anthropic"
    assert s1.llm_model == "claude-3-5-sonnet-latest"
    assert s1.llm_api_key == "sk-ant-123"
    assert base.llm_api_key == ""

    s2 = with_llm_overrides(base, provider="gemini", model="gemini-2.5-pro", api_key="AIzaTest")
    assert s2.llm_provider == "gemini"
    assert s2.llm_model == "gemini-2.5-pro"
    assert s2.llm_api_key == "AIzaTest"


def test_api_routes_validation_and_replay(monkeypatch, tmp_path):
    monkeypatch.setattr("backend.app.RUNS_DIR", tmp_path / "runs")
    client = TestClient(app)

    # Index HTML serves
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "Verified Bug-Fix Agent" in r_index.text

    # Invalid URL returns 400
    r_bad = client.post("/api/runs", json={"repo_url": "https://example.com/not-github"})
    assert r_bad.status_code == 400

    # BYOK: missing both server key and request key returns 400
    monkeypatch.setenv("SANDBOX_MODE", "local")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_API_KEY", "")
    r_nokey = client.post("/api/runs", json={"repo_url": "https://github.com/octocat/Hello-World"})
    assert r_nokey.status_code == 400
    assert "API key" in r_nokey.json()["detail"]

    # BYOK: unsupported provider returns 400
    r_bad_prov = client.post(
        "/api/runs",
        json={
            "repo_url": "https://github.com/octocat/Hello-World",
            "llm_provider": "unknown-provider",
            "llm_api_key": "sk-test-123",
        },
    )
    assert r_bad_prov.status_code == 400

    # Healthcheck reports BYOK support and stays 200 in local mode even without server key
    r_health = client.get("/healthz")
    assert r_health.status_code == 200
    assert r_health.json()["byok"] is True
    assert r_health.json()["server_llm_configured"] is False

    # Active run lock returns 409 when BYOK key is supplied
    manager.active_run_id = "existing123"
    try:
        r_conflict = client.post(
            "/api/runs",
            json={
                "repo_url": "https://github.com/octocat/Hello-World",
                "llm_provider": "anthropic",
                "llm_api_key": "sk-ant-judge-key",
            },
        )
        assert r_conflict.status_code == 409
    finally:
        manager.active_run_id = None

    # Access code enforcement returns 401 when configured
    monkeypatch.setenv("ACCESS_CODE", "secret-judge")
    r_unauth = client.post(
        "/api/runs",
        json={"repo_url": "https://github.com/octocat/Hello-World", "llm_api_key": "sk-test"},
    )
    assert r_unauth.status_code == 401

    # Replay endpoint streams stored JSONL events
    fake_run_dir = tmp_path / "runs" / "test_replay_1"
    fake_run_dir.mkdir(parents=True, exist_ok=True)
    log_file = fake_run_dir / "events.jsonl"
    log_file.write_text(
        '{"id": 1, "ts": "2026-12-14T00:00:00Z", "type": "run_started", "phase": "init", "message": "Hi", "data": {}}\n'
        '{"id": 2, "ts": "2026-12-14T00:00:01Z", "type": "result", "phase": "done", "message": "Done", "data": {"status": "no_provable_bug"}}\n',
        encoding="utf-8",
    )
    r_rep = client.get("/api/replay/test_replay_1?fast=1")
    assert r_rep.status_code == 200
    assert "event: run_started" in r_rep.text
    assert "event: result" in r_rep.text
