"""Run orchestrator state machine and CLI entrypoint (TRD Sections 3, 7, 12, 14)."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

from backend.agent.guards import (
    GuardError,
    is_existing_test_path,
    sha256_file,
    validate_and_apply_patch,
    validate_and_write_new_test,
)
from backend.agent.models import (
    BugSummary,
    RunResult,
    RunStats,
    TestArtifact,
    TestCounts,
)
from backend.agent.stages import (
    list_repo_files,
    propose_best_effort_setup,
    run_hypothesis_stage,
    run_patch_stage,
    run_triage_stage,
)
from backend.config import RUNS_DIR, Settings, get_settings, with_llm_overrides
from backend.events import EventBus
from backend.llm import BudgetExceededError, LLMClient, LLMUnavailableError
from backend.parsers.junit import TestResult, TestSuiteReport, find_and_parse_junit
from backend.profiles import LanguageProfile, detect_verified_profile
from backend.sandbox import (
    CommandResult,
    SandboxRunner,
    clone_or_copy_repo,
    get_baseline_diff,
    init_baseline_git,
    reset_to_baseline,
)
from backend.verification import (
    check_baseline,
    check_v1_discovered,
    check_v2_fails_before_patch,
    check_v3_stable_failure,
    check_v6_fixed,
    check_v7_no_regressions,
)


class RunTimeoutError(Exception):
    """Raised when total run duration exceeds run_timeout_seconds."""


class RunOrchestrator:
    """Drives clone -> detect -> setup -> baseline -> triage -> hypothesis/patch -> verdict."""

    def __init__(
        self,
        repo_source: str,
        *,
        run_id: str | None = None,
        settings: Settings | None = None,
        event_bus: EventBus | None = None,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.repo_source = repo_source
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self.settings = settings or get_settings()
        self.run_dir = RUNS_DIR / self.run_id
        self.work_dir = self.run_dir / "work"
        self.events = event_bus or EventBus(self.run_id, self.run_dir / "events.jsonl")
        self.llm = llm_client or LLMClient(self.settings)
        self.start_time = time.monotonic()

    def _elapsed(self) -> float:
        return round(time.monotonic() - self.start_time, 2)

    def _check_run_timeout(self) -> None:
        if time.monotonic() - self.start_time > self.settings.run_timeout_seconds:
            raise RunTimeoutError(
                f"Run exceeded total timeout of {self.settings.run_timeout_seconds} seconds."
            )

    def _stats(self) -> RunStats:
        return RunStats(
            seconds=self._elapsed(),
            llm_calls=self.llm.usage.calls,
            tokens=self.llm.usage.total_tokens,
        )

    def _finalize(
        self,
        result: RunResult,
        *,
        keep_workdir: bool = False,
    ) -> RunResult:
        result_path = self.run_dir / "result.json"
        result_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")

        if result.status == "verified_fix":
            msg = (
                f"Verified fix found in {result.bug.file} ({result.bug.function}): "
                f"{result.tests_after.passed}/{result.tests_after.passed} tests passing."
            )
        elif result.status == "no_provable_bug":
            msg = result.reason or "No provable bug found."
        else:
            msg = f"Could not run: {result.reason}"

        self.events.emit("result", "done", msg, result.model_dump())
        self.events.close()

        if not keep_workdir and os.getenv("KEEP_WORKDIR", "0") != "1":
            shutil.rmtree(self.work_dir, ignore_errors=True)
        return result

    def _run_setup_and_baseline(
        self,
        sandbox: SandboxRunner,
        profile: LanguageProfile,
    ) -> tuple[bool, TestSuiteReport | None, CommandResult | None, str]:
        """Run setup commands (network on) and baseline suite (network off)."""
        self.events.emit(
            "phase",
            "setup",
            f"Installing dependencies for {profile.display_name} inside sandbox...",
        )
        for cmd in profile.setup:
            self._check_run_timeout()
            self.events.emit("command", "setup", f"Running setup: {cmd}", {"command": cmd})
            res = sandbox.run(cmd, allow_network=True, timeout_seconds=self.settings.setup_timeout_seconds)
            if res.timed_out:
                return False, None, res, f"Setup command timed out: {cmd}"
            if res.exit_code != 0:
                tail = res.tail_lines(20)
                return False, None, res, f"Setup command failed ({cmd}):\n{tail}"

        init_baseline_git(self.work_dir)

        self.events.emit("phase", "baseline", "Running existing test suite to record baseline...")
        self._check_run_timeout()
        self.events.emit("command", "baseline", f"Running tests: {profile.test_all}", {"command": profile.test_all})
        base_res = sandbox.run(
            profile.test_all,
            allow_network=False,
            timeout_seconds=self.settings.command_timeout_seconds,
        )
        if base_res.timed_out:
            return False, None, base_res, "Baseline test suite timed out."

        if profile.support_level == "verified" and profile.report:
            report = find_and_parse_junit(self.work_dir, profile.report)
            ok, detail = check_baseline(report, base_res.exit_code)
            if not ok:
                tail = base_res.tail_lines(20)
                return False, report, base_res, f"{detail}\n{tail}".strip()
            return True, report, base_res, detail

        # Best-effort fallback: exit-code baseline check
        if base_res.exit_code != 0:
            tail = base_res.tail_lines(20)
            return False, None, base_res, f"Baseline test command exited with {base_res.exit_code}:\n{tail}"
        synthetic = TestSuiteReport(results={}, passed=1, failed=0, errors=0, skipped=0)
        return True, synthetic, base_res, "Baseline test command exited with 0 (best effort)."

    def _resolve_profile_and_baseline(
        self,
        sandbox: SandboxRunner,
    ) -> tuple[LanguageProfile | None, TestSuiteReport | None, str | None]:
        """Detect verified profile or try up to 3 LLM best-effort proposals (FR22)."""
        self.events.emit("phase", "detect", "Detecting repository language and test runner...")
        verified = detect_verified_profile(self.work_dir)
        if verified is not None:
            self.events.emit(
                "phase",
                "detect",
                f"Detected {verified.display_name} (Verified support).",
                {"language": verified.name, "support_level": "verified"},
            )
            ok, report, _res, reason = self._run_setup_and_baseline(sandbox, verified)
            if ok:
                return verified, report, None
            return verified, None, reason

        # Best-effort up to 3 attempts (FR22)
        self.events.emit(
            "phase",
            "detect",
            "No verified language profile matched; inspecting build/CI files for best-effort setup...",
        )
        previous_failures: list[str] = []
        last_lang: str | None = None
        for attempt in range(1, 4):
            self._check_run_timeout()
            proposal = propose_best_effort_setup(self.llm, self.work_dir, previous_failures)
            last_lang = proposal.language
            profile = LanguageProfile(
                name=proposal.language.lower(),
                display_name=f"{proposal.language} (Best effort)",
                support_level="best_effort",
                setup=proposal.install_commands,
                test_all=proposal.test_all_command,
                test_one=proposal.test_one_command,
                report=None,
                test_dir_hint=proposal.test_dir_hint,
                test_file_pattern=proposal.test_file_pattern,
                source_extensions=tuple(proposal.source_extensions),
                ignore_dirs=(".git", "node_modules", ".venv", "venv", "target", "build", "dist"),
            )
            self.events.emit(
                "phase",
                "detect",
                f"Best-effort attempt {attempt}/3 for {proposal.language}: `{proposal.test_all_command}`",
                {"language": profile.name, "support_level": "best_effort"},
            )
            # Clean any partial setup artifacts if retrying
            if attempt > 1:
                clone_or_copy_repo(self.repo_source, self.work_dir, self.settings)
            ok, report, _res, reason = self._run_setup_and_baseline(sandbox, profile)
            if ok:
                return profile, report, None
            previous_failures.append(f"Attempt {attempt}: {reason[:800]}")

        return (
            LanguageProfile(
                name=last_lang or "unknown",
                display_name=last_lang or "Unknown",
                support_level="best_effort",
                setup=[],
                test_all="",
                test_one="",
                report=None,
                test_dir_hint="tests",
                test_file_pattern="*test*",
                source_extensions=(),
                ignore_dirs=(),
            ),
            None,
            f"Could not find a working install and test command within 3 attempts. Last error:\n{previous_failures[-1]}",
        )

    def _clear_reports(self, profile: LanguageProfile) -> None:
        if profile.report:
            for p in list(self.work_dir.glob(profile.report)):
                try:
                    p.unlink()
                except OSError:
                    pass

    def _run_test_command(
        self,
        sandbox: SandboxRunner,
        profile: LanguageProfile,
        command: str,
        *,
        parse_report: bool = True,
    ) -> tuple[CommandResult, TestSuiteReport | None]:
        self._clear_reports(profile)
        self._check_run_timeout()
        res = sandbox.run(
            command,
            allow_network=False,
            timeout_seconds=self.settings.command_timeout_seconds,
        )
        report = None
        if parse_report and profile.support_level == "verified" and profile.report:
            report = find_and_parse_junit(self.work_dir, profile.report)
        return res, report

    def run(self) -> RunResult:
        """Execute the full verification pipeline and return RunResult."""
        language_name: str | None = None
        support_level: str | None = None
        baseline_counts: TestCounts | None = None

        try:
            self.events.emit(
                "run_started",
                "init",
                f"Starting verification run for {self.repo_source}.",
                {"run_id": self.run_id, "repo": self.repo_source, "sandbox_mode": self.settings.sandbox_mode},
            )

            self.events.emit("phase", "clone", "Cloning repository into isolated workspace...")
            ok_clone, clone_msg = clone_or_copy_repo(self.repo_source, self.work_dir, self.settings)
            if not ok_clone:
                return self._finalize(
                    RunResult(status="could_not_run", reason=clone_msg, stats=self._stats())
                )

            sandbox = SandboxRunner(self.work_dir, self.settings)
            profile, baseline_report, fail_reason = self._resolve_profile_and_baseline(sandbox)
            if profile is not None:
                language_name = profile.name
                support_level = profile.support_level

            if fail_reason or profile is None or baseline_report is None:
                return self._finalize(
                    RunResult(
                        status="could_not_run",
                        language=language_name,
                        support_level=support_level,  # type: ignore[arg-type]
                        reason=fail_reason or "Setup or baseline failed.",
                        stats=self._stats(),
                    )
                )

            baseline_counts = TestCounts(
                passed=baseline_report.passed,
                failed=baseline_report.failed_total,
            )
            if profile.support_level == "verified":
                self.events.emit(
                    "phase",
                    "baseline",
                    f"Baseline passed: {baseline_report.passed}/{baseline_report.total} tests passing.",
                    {"passed": baseline_report.passed, "failed": baseline_report.failed_total},
                )
            else:
                self.events.emit(
                    "phase",
                    "baseline",
                    "Baseline test command passed (Best effort exit-code mode).",
                )

            # Triage stage
            self._check_run_timeout()
            self.events.emit("phase", "triage", "Reading source files and looking for suspicious logic...")
            suspects = run_triage_stage(self.llm, self.work_dir)
            if not suspects:
                return self._finalize(
                    RunResult(
                        status="no_provable_bug",
                        language=language_name,
                        support_level=support_level,  # type: ignore[arg-type]
                        tests_before=TestCounts(
                            passed=baseline_report.passed,
                            failed=baseline_report.failed_total,
                        ),
                        reason="No suspicious logic bugs found during triage.",
                        stats=self._stats(),
                    )
                )

            self.events.emit(
                "suspects",
                "triage",
                f"Identified {len(suspects)} suspicious function(s). Testing highest-confidence suspect first.",
                {"suspects": [s.model_dump() for s in suspects]},
            )

            all_files = list_repo_files(self.work_dir)
            test_files = [f for f in all_files if is_existing_test_path(f)]
            source_files = {f for f in all_files if not is_existing_test_path(f)}

            # Hypothesis loop (up to max_hypotheses)
            for idx, suspect in enumerate(suspects[: self.settings.max_hypotheses], start=1):
                self._check_run_timeout()
                reset_to_baseline(self.work_dir)

                self.events.emit(
                    "hypothesis",
                    "hypothesis",
                    f"Checking suspect {idx}/{min(len(suspects), self.settings.max_hypotheses)}: "
                    f"{suspect.function} in {suspect.file} ({suspect.reason})",
                    {"suspect": suspect.model_dump()},
                )

                hyp = run_hypothesis_stage(
                    self.llm,
                    self.work_dir,
                    suspect,
                    test_files=test_files,
                    test_dir_hint=profile.test_dir_hint,
                    test_file_pattern=profile.test_file_pattern,
                )

                if not hyp.evidence.strip():
                    self.events.emit(
                        "check",
                        "hypothesis",
                        f"Discarding hypothesis for {suspect.function}: no concrete evidence cited.",
                        {"check": "evidence", "passed": False, "detail": "Missing evidence"},
                    )
                    continue

                try:
                    test_file_path = validate_and_write_new_test(self.work_dir, hyp.test_path, hyp.test_code)
                except GuardError as exc:
                    self.events.emit(
                        "check",
                        "hypothesis",
                        f"Discarding test {hyp.test_path}: {exc}",
                        {"check": "guard", "passed": False, "detail": str(exc)},
                    )
                    continue

                test_one_cmd = profile.format_test_one(hyp.test_path)
                self.events.emit(
                    "command",
                    "verify",
                    f"Wrote test {hyp.test_path}. Running it to see if the bug reproduces...",
                    {"command": test_one_cmd},
                )

                run1_res, run1_report = self._run_test_command(sandbox, profile, test_one_cmd)
                if run1_res.timed_out:
                    self.events.emit(
                        "check",
                        "verify",
                        f"New test {hyp.test_path} timed out; discarding hypothesis.",
                        {"check": "V1", "passed": False, "detail": "Timed out"},
                    )
                    continue

                if profile.support_level == "verified":
                    v1_ok, new_results_1, v1_msg = check_v1_discovered(
                        baseline_report, run1_report, run1_res.combined_output
                    )
                    self.events.emit("check", "verify", v1_msg, {"check": "V1", "passed": v1_ok, "detail": v1_msg})
                    if not v1_ok:
                        continue

                    v2_ok, v2_msg = check_v2_fails_before_patch(
                        new_results_1, hyp.test_path, source_files, run1_res.combined_output
                    )
                    plain_v2 = (
                        f"Wrote a test for {suspect.function}. It fails, so the bug is real."
                        if v2_ok
                        else f"Test for {suspect.function} did not prove a valid bug failure: {v2_msg}"
                    )
                    self.events.emit("check", "verify", plain_v2, {"check": "V2", "passed": v2_ok, "detail": v2_msg})
                    if not v2_ok:
                        continue

                    # V3: Run a second time to verify deterministic failure
                    run2_res, run2_report = self._run_test_command(sandbox, profile, test_one_cmd)
                    if run2_res.timed_out or run2_report is None:
                        self.events.emit(
                            "check",
                            "verify",
                            "Second verification run failed or timed out; discarding.",
                            {"check": "V3", "passed": False, "detail": "Run 2 failed"},
                        )
                        continue
                    new_ids = {r.id for r in new_results_1}
                    new_results_2 = [r for tid, r in run2_report.results.items() if tid in new_ids]
                    v3_ok, v3_msg = check_v3_stable_failure(new_results_1, new_results_2)
                    self.events.emit("check", "verify", v3_msg, {"check": "V3", "passed": v3_ok, "detail": v3_msg})
                    if not v3_ok:
                        continue

                    failure_output = "\n".join(
                        f"{r.id}: {r.message}\n{r.stack_trace}" for r in new_results_1
                    ).strip() or run1_res.combined_output
                else:
                    # Best-effort exit-code V1-V3
                    if run1_res.exit_code == 0:
                        self.events.emit(
                            "check",
                            "verify",
                            f"Test for {suspect.function} passed before any patch; discarding.",
                            {"check": "V2", "passed": False, "detail": "Exit code 0 before patch"},
                        )
                        continue
                    run2_res, _ = self._run_test_command(sandbox, profile, test_one_cmd, parse_report=False)
                    if run2_res.exit_code == 0 or run2_res.timed_out:
                        self.events.emit(
                            "check",
                            "verify",
                            f"Test for {suspect.function} was not consistently failing; discarding.",
                            {"check": "V3", "passed": False, "detail": "Inconsistent exit code"},
                        )
                        continue
                    new_ids = set()
                    self.events.emit(
                        "check",
                        "verify",
                        f"Wrote a test for {suspect.function}. It fails consistently (Best effort), so the bug is reproduced.",
                        {"check": "V3", "passed": True, "detail": "Consistent non-zero exit"},
                    )
                    failure_output = run1_res.combined_output

                # V4: Lock test file hash
                locked_hash = sha256_file(test_file_path)
                self.events.emit(
                    "check",
                    "verify",
                    f"Locked test file {hyp.test_path} (SHA-256 {locked_hash[:12]}).",
                    {"check": "V4", "passed": True, "detail": locked_hash},
                )

                # Patch attempts (up to max_patch_attempts = 3)
                retry_feedback: str | None = None
                for attempt in range(1, self.settings.max_patch_attempts + 1):
                    self._check_run_timeout()
                    # Reset source edits from previous patch attempt, keeping the locked new test!
                    if attempt > 1:
                        reset_to_baseline(self.work_dir)
                        validate_and_write_new_test(self.work_dir, hyp.test_path, hyp.test_code)

                    patch_resp = run_patch_stage(
                        self.llm,
                        self.work_dir,
                        suspect,
                        hyp,
                        failure_output=failure_output,
                        retry_feedback=retry_feedback,
                    )
                    self.events.emit(
                        "patch",
                        "patch",
                        f"Applying candidate fix (attempt {attempt}/{self.settings.max_patch_attempts}): {patch_resp.explanation}",
                        {"attempt": attempt, "explanation": patch_resp.explanation},
                    )

                    try:
                        validate_and_apply_patch(
                            self.work_dir,
                            patch_resp.edits,
                            new_test_path=hyp.test_path,
                            locked_test_hash=locked_hash,
                        )
                        self.events.emit(
                            "check",
                            "patch",
                            "V5 passed: patch satisfies all file and line-count safety guards.",
                            {"check": "V5", "passed": True, "detail": "Guards passed"},
                        )
                    except GuardError as exc:
                        retry_feedback = f"Patch guard rejected edit: {exc}"
                        self.events.emit(
                            "check",
                            "patch",
                            f"V5 failed: {exc}",
                            {"check": "V5", "passed": False, "detail": str(exc)},
                        )
                        continue

                    # V6: Run new test after patch
                    p1_res, p1_report = self._run_test_command(sandbox, profile, test_one_cmd)
                    if profile.support_level == "verified":
                        v6_ok, v6_msg = check_v6_fixed(new_ids, p1_report, p1_res.exit_code)
                    else:
                        v6_ok = (not p1_res.timed_out) and p1_res.exit_code == 0
                        v6_msg = "V6 passed: new test exits 0 after patch." if v6_ok else f"V6 failed: exit {p1_res.exit_code}"
                    self.events.emit("check", "verify", v6_msg, {"check": "V6", "passed": v6_ok, "detail": v6_msg})
                    if not v6_ok:
                        retry_feedback = f"{v6_msg}\nOutput:\n{p1_res.combined_output}"
                        continue

                    # V7: Full suite regression check
                    full_res, full_report = self._run_test_command(sandbox, profile, profile.test_all)
                    if profile.support_level == "verified":
                        v7_ok, v7_msg = check_v7_no_regressions(
                            baseline_report, full_report, new_ids, full_res.exit_code
                        )
                    else:
                        v7_ok = (not full_res.timed_out) and full_res.exit_code == 0
                        v7_msg = "V7 passed: full suite exits 0 (Best effort)." if v7_ok else f"V7 failed: exit {full_res.exit_code}"
                    self.events.emit("check", "verify", v7_msg, {"check": "V7", "passed": v7_ok, "detail": v7_msg})
                    if not v7_ok:
                        retry_feedback = f"{v7_msg}\nOutput:\n{full_res.combined_output}"
                        continue

                    # V8: Run new test once more to verify stability
                    p2_res, p2_report = self._run_test_command(sandbox, profile, test_one_cmd)
                    if profile.support_level == "verified":
                        v8_ok, v8_msg = check_v6_fixed(new_ids, p2_report, p2_res.exit_code)
                        v8_msg = v8_msg.replace("V6", "V8")
                    else:
                        v8_ok = (not p2_res.timed_out) and p2_res.exit_code == 0
                        v8_msg = "V8 passed: new test remains green." if v8_ok else f"V8 failed: exit {p2_res.exit_code}"
                    self.events.emit("check", "verify", v8_msg, {"check": "V8", "passed": v8_ok, "detail": v8_msg})
                    if not v8_ok:
                        retry_feedback = f"{v8_msg}\nOutput:\n{p2_res.combined_output}"
                        continue

                    # Re-check V4 hash lock one final time before accepting
                    if not test_file_path.is_file() or sha256_file(test_file_path) != locked_hash:
                        retry_feedback = "Test file hash changed unexpectedly during verification."
                        continue

                    diff_text = get_baseline_diff(self.work_dir)
                    after_passed = full_report.passed if full_report else baseline_report.passed + 1
                    after_failed = full_report.failed_total if full_report else 0

                    return self._finalize(
                        RunResult(
                            status="verified_fix",
                            language=profile.name,
                            support_level=profile.support_level,  # type: ignore[arg-type]
                            bug=BugSummary(
                                file=suspect.file,
                                function=suspect.function,
                                summary=hyp.claim,
                                evidence=hyp.evidence,
                            ),
                            test=TestArtifact(
                                path=hyp.test_path,
                                name=hyp.test_name,
                                code=hyp.test_code,
                            ),
                            diff=diff_text,
                            tests_before=TestCounts(
                                passed=baseline_report.passed,
                                failed=baseline_report.failed_total,
                            ),
                            tests_after=TestCounts(
                                passed=after_passed,
                                failed=after_failed,
                            ),
                            stats=self._stats(),
                        )
                    )

            return self._finalize(
                RunResult(
                    status="no_provable_bug",
                    language=language_name,
                    support_level=support_level,  # type: ignore[arg-type]
                    tests_before=TestCounts(
                        passed=baseline_report.passed,
                        failed=baseline_report.failed_total,
                    ),
                    reason="Tested all candidate suspects; no provable bug with a verified fix was found.",
                    stats=self._stats(),
                )
            )

        except BudgetExceededError as exc:
            return self._finalize(
                RunResult(
                    status="no_provable_bug",
                    language=language_name,
                    support_level=support_level,  # type: ignore[arg-type]
                    tests_before=baseline_counts,
                    reason=f"Run stopped at budget cap: {exc}",
                    stats=self._stats(),
                )
            )
        except RunTimeoutError as exc:
            return self._finalize(
                RunResult(
                    status="could_not_run",
                    language=language_name,
                    support_level=support_level,  # type: ignore[arg-type]
                    reason=str(exc),
                    stats=self._stats(),
                )
            )
        except LLMUnavailableError as exc:
            return self._finalize(
                RunResult(
                    status="could_not_run",
                    language=language_name,
                    support_level=support_level,  # type: ignore[arg-type]
                    reason=f"LLM unavailable: {exc}",
                    stats=self._stats(),
                )
            )
        except Exception as exc:
            return self._finalize(
                RunResult(
                    status="could_not_run",
                    language=language_name,
                    support_level=support_level,  # type: ignore[arg-type]
                    reason=f"Unexpected orchestration error: {exc}",
                    stats=self._stats(),
                )
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Verified Bug-Fix Agent on a local path or GitHub URL.")
    parser.add_argument("repo", help="Public GitHub repo URL or local repository directory")
    parser.add_argument("--run-id", default=None, help="Optional run ID")
    parser.add_argument("--provider", default=None, help="LLM provider override (openai, anthropic, gemini)")
    parser.add_argument("--model", default=None, help="LLM model override")
    parser.add_argument("--api-key", default=None, help="LLM API key override (BYOK)")
    parser.add_argument("--base-url", default=None, help="Custom OpenAI-compatible base URL")
    args = parser.parse_args()

    settings = with_llm_overrides(
        get_settings(),
        provider=args.provider,
        model=args.model,
        api_key=args.api_key,
        base_url=args.base_url,
    )
    orch = RunOrchestrator(args.repo, run_id=args.run_id, settings=settings)

    # Print live events to stdout in CLI mode
    orig_emit = orch.events.emit

    def cli_emit(event_type: str, phase: str, message: str, data: dict | None = None):
        ev = orig_emit(event_type, phase, message, data)
        print(f"[{ev.phase}] {ev.message}", flush=True)
        return ev

    orch.events.emit = cli_emit  # type: ignore[method-assign]
    result = orch.run()
    print("\n=== FINAL RESULT ===")
    print(result.model_dump_json(indent=2))
    return 0 if result.status != "could_not_run" else 1


if __name__ == "__main__":
    sys.exit(main())
