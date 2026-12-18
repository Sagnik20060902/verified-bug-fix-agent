"""End-to-end orchestrator tests with scripted mock LLM and deterministic sandbox behavior."""

from pathlib import Path

from backend.config import Settings
from backend.llm import LLMClient
from backend.orchestrator import RunOrchestrator
from backend.sandbox import CommandResult


def _fake_junit_xml(cases: list[tuple[str, str, str]]) -> str:
    body = []
    failures = sum(1 for _, st, _ in cases if st == "failed")
    for name, st, msg in cases:
        if st == "passed":
            body.append(f'<testcase classname="tests.test_pricing" name="{name}" time="0.001"/>')
        else:
            body.append(
                f'<testcase classname="tests.test_pricing" name="{name}" time="0.001">'
                f'<failure message="{msg}">pricing.py:5: AssertionError</failure></testcase>'
            )
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<testsuite name="pytest" tests="{len(cases)}" failures="{failures}" errors="0" skipped="0">'
        + "".join(body)
        + "</testsuite>"
    )


def _create_sample_buggy_repo(root: Path) -> Path:
    repo = root / "sample_buggy_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "README.md").write_text(
        "# Sample\nCustomers buying 10 or more items (quantity >= 10) receive 15% discount.\n",
        encoding="utf-8",
    )
    (repo / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (repo / "pricing.py").write_text(
        "def bulk_tier_discount(quantity: int, unit_price: float) -> float:\n"
        "    subtotal = quantity * unit_price\n"
        "    if quantity > 10:\n"
        "        return round(subtotal * 0.85, 2)\n"
        "    return round(subtotal, 2)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_pricing.py").write_text(
        "from pricing import bulk_tier_discount\n\n"
        "def test_below():\n    assert bulk_tier_discount(5, 10.0) == 50.0\n",
        encoding="utf-8",
    )
    return repo


def _create_sample_clean_repo(root: Path) -> Path:
    repo = root / "sample_clean_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "README.md").write_text("# Clean\nAdds two integers.\n", encoding="utf-8")
    (repo / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    return repo


def test_orchestrator_verified_fix_e2e(monkeypatch, tmp_path: Path):
    """Run full RunOrchestrator pipeline using simulated sandbox & mock LLM."""
    repo_dir = _create_sample_buggy_repo(tmp_path)
    settings = Settings(llm_provider="mock", sandbox_mode="local", max_llm_calls=20, max_tokens_per_run=50000)

    def mock_llm(stage: str, _sys: str, _user: str):
        if stage == "triage":
            return {
                "suspects": [
                    {
                        "file": "pricing.py",
                        "function": "bulk_tier_discount",
                        "reason": "Uses > 10 instead of >= 10",
                        "confidence": 0.95,
                    }
                ]
            }
        if stage == "hypothesis":
            return {
                "claim": "bulk_tier_discount misses exact quantity == 10 boundary",
                "evidence": "README states customers buying 10 or more items (quantity >= 10) receive 15% discount.",
                "expected_behavior": "bulk_tier_discount(10, 10.0) returns 85.0",
                "test_path": "tests/test_bulk_boundary.py",
                "test_name": "test_bulk_tier_exact_ten",
                "test_code": "from pricing import bulk_tier_discount\n\ndef test_bulk_tier_exact_ten():\n    assert bulk_tier_discount(10, 10.0) == 85.0\n",
            }
        if stage == "patch":
            return {
                "edits": [
                    {
                        "path": "pricing.py",
                        "old": "    if quantity > 10:",
                        "new": "    if quantity >= 10:",
                    }
                ],
                "explanation": "Use >= 10 to match documented 10-or-more bulk discount rule.",
            }
        raise AssertionError(f"Unexpected stage: {stage}")

    def fake_sandbox_run(self, command: str, *, allow_network: bool = False, timeout_seconds: int | None = None):
        if allow_network:
            return CommandResult(command, 0, "ok", "", False, 0.01)

        src_text = (self.work_dir / "pricing.py").read_text(encoding="utf-8")
        is_fixed = "quantity >= 10" in src_text
        has_new_test = (self.work_dir / "tests" / "test_bulk_boundary.py").is_file()

        base_cases = [(f"test_base_{i}", "passed", "") for i in range(6)]
        if "test_bulk_boundary.py" in command:
            cases = [("test_bulk_tier_exact_ten", "passed" if is_fixed else "failed", "assert 100.0 == 85.0")]
            exit_code = 0 if is_fixed else 1
        else:
            cases = list(base_cases)
            if has_new_test:
                cases.append(("test_bulk_tier_exact_ten", "passed" if is_fixed else "failed", "assert 100.0 == 85.0"))
            exit_code = 0 if (not has_new_test or is_fixed) else 1

        (self.work_dir / "report.xml").write_text(_fake_junit_xml(cases), encoding="utf-8")
        return CommandResult(command, exit_code, "ran pytest", "", False, 0.02)

    monkeypatch.setattr("backend.orchestrator.SandboxRunner.run", fake_sandbox_run)
    monkeypatch.setattr("backend.orchestrator.RUNS_DIR", tmp_path / "runs")

    orch = RunOrchestrator(
        str(repo_dir),
        run_id="test_e2e_fix",
        settings=settings,
        llm_client=LLMClient(settings, mock_handler=mock_llm),
    )
    result = orch.run()
    assert result.status == "verified_fix"
    assert result.language == "python"
    assert result.support_level == "verified"
    assert result.tests_before.passed == 6
    assert result.tests_after.passed == 7
    assert result.tests_after.failed == 0
    assert "-    if quantity > 10:" in result.diff
    assert "+    if quantity >= 10:" in result.diff


def test_orchestrator_clean_repo_reports_no_provable_bug(monkeypatch, tmp_path: Path):
    repo_dir = _create_sample_clean_repo(tmp_path)
    settings = Settings(llm_provider="mock", sandbox_mode="local")

    def mock_llm(stage: str, _sys: str, _user: str):
        assert stage == "triage"
        return {"suspects": []}

    def fake_sandbox_run(self, command: str, *, allow_network: bool = False, timeout_seconds: int | None = None):
        if allow_network:
            return CommandResult(command, 0, "ok", "", False, 0.01)
        cases = [(f"test_base_{i}", "passed", "") for i in range(5)]
        (self.work_dir / "report.xml").write_text(_fake_junit_xml(cases), encoding="utf-8")
        return CommandResult(command, 0, "ok", "", False, 0.01)

    monkeypatch.setattr("backend.orchestrator.SandboxRunner.run", fake_sandbox_run)
    monkeypatch.setattr("backend.orchestrator.RUNS_DIR", tmp_path / "runs")

    orch = RunOrchestrator(
        str(repo_dir),
        run_id="test_e2e_clean",
        settings=settings,
        llm_client=LLMClient(settings, mock_handler=mock_llm),
    )
    result = orch.run()
    assert result.status == "no_provable_bug"
    assert result.tests_before.passed == 5


def test_orchestrator_budget_cap_stops_cleanly(monkeypatch, tmp_path: Path):
    repo_dir = _create_sample_buggy_repo(tmp_path)
    settings = Settings(llm_provider="mock", sandbox_mode="local", max_llm_calls=1)

    def mock_llm(stage: str, _sys: str, _user: str):
        if stage == "triage":
            return {
                "suspects": [
                    {
                        "file": "pricing.py",
                        "function": "bulk_tier_discount",
                        "reason": "Boundary check",
                        "confidence": 0.9,
                    }
                ]
            }
        raise AssertionError("Should stop at call cap before second LLM call")

    def fake_sandbox_run(self, command: str, *, allow_network: bool = False, timeout_seconds: int | None = None):
        if allow_network:
            return CommandResult(command, 0, "ok", "", False, 0.01)
        cases = [(f"test_base_{i}", "passed", "") for i in range(6)]
        (self.work_dir / "report.xml").write_text(_fake_junit_xml(cases), encoding="utf-8")
        return CommandResult(command, 0, "ok", "", False, 0.01)

    monkeypatch.setattr("backend.orchestrator.SandboxRunner.run", fake_sandbox_run)
    monkeypatch.setattr("backend.orchestrator.RUNS_DIR", tmp_path / "runs")

    orch = RunOrchestrator(
        str(repo_dir),
        run_id="test_e2e_budget",
        settings=settings,
        llm_client=LLMClient(settings, mock_handler=mock_llm),
    )
    result = orch.run()
    assert result.status == "no_provable_bug"
    assert "budget cap" in (result.reason or "").lower()


def test_orchestrator_best_effort_three_failed_attempts_returns_could_not_run(monkeypatch, tmp_path: Path):
    best_effort_repo = tmp_path / "go_sample"
    best_effort_repo.mkdir()
    (best_effort_repo / "README.md").write_text("Go sample", encoding="utf-8")
    (best_effort_repo / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")

    settings = Settings(llm_provider="mock", sandbox_mode="local")
    attempts = {"count": 0}

    def mock_llm(stage: str, _sys: str, _user: str):
        assert stage == "best_effort_setup"
        attempts["count"] += 1
        return {
            "language": "go",
            "install_commands": [],
            "test_all_command": "go test ./...",
            "test_one_command": "go test ./...",
            "test_dir_hint": ".",
            "test_file_pattern": "*_test.go",
            "source_extensions": [".go"],
        }

    def fake_sandbox_run(self, command: str, *, allow_network: bool = False, timeout_seconds: int | None = None):
        return CommandResult(command, 1, "", "go: command not found", False, 0.01)

    monkeypatch.setattr("backend.orchestrator.SandboxRunner.run", fake_sandbox_run)
    monkeypatch.setattr("backend.orchestrator.RUNS_DIR", tmp_path / "runs")

    orch = RunOrchestrator(
        str(best_effort_repo),
        run_id="test_e2e_best_effort_fail",
        settings=settings,
        llm_client=LLMClient(settings, mock_handler=mock_llm),
    )
    result = orch.run()
    assert attempts["count"] == 3
    assert result.status == "could_not_run"
    assert "3 attempts" in (result.reason or "")
