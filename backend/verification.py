"""Pure verification checks B1-B2 and V1-V8 against normalized JUnit reports (TRD Section 7)."""

from __future__ import annotations

import re
from pathlib import Path

from backend.parsers.junit import TestResult, TestSuiteReport

COMPILE_IMPORT_ERROR_PATTERNS = [
    re.compile(r"\bSyntaxError\b"),
    re.compile(r"\bIndentationError\b"),
    re.compile(r"\bImportError\b"),
    re.compile(r"\bModuleNotFoundError\b"),
    re.compile(r"ERROR collecting", re.IGNORECASE),
    re.compile(r"Test suite failed to run", re.IGNORECASE),
    re.compile(r"Cannot find module\b"),
    re.compile(r"COMPILATION ERROR", re.IGNORECASE),
    re.compile(r"cannot find symbol", re.IGNORECASE),
    re.compile(r"package .+ does not exist", re.IGNORECASE),
    re.compile(r"CMake Error", re.IGNORECASE),
    re.compile(r"undefined reference to", re.IGNORECASE),
    re.compile(r"fatal error: .+: No such file or directory", re.IGNORECASE),
]

ASSERTION_PATTERNS = [
    re.compile(r"\bAssertionError\b"),
    re.compile(r"\bAssertionFailedError\b"),
    re.compile(r"\bassert\b"),
    re.compile(r"\bexpect\s*\("),
    re.compile(r"\bExpected\s*:"),
    re.compile(r"\bActual\s*:"),
    re.compile(r"\bEXPECT_"),
    re.compile(r"\bASSERT_"),
    re.compile(r"\bREQUIRE\s*\("),
    re.compile(r"==|!=|<=|>="),
]


def check_baseline(report: TestSuiteReport | None, exit_code: int) -> tuple[bool, str]:
    """B1 & B2: Baseline suite must run cleanly with >=1 test and zero failures/errors/skips."""
    if exit_code != 0 and (report is None or report.total == 0):
        return False, f"Baseline test command exited with code {exit_code} and produced no test report."
    if report is None or report.total == 0:
        return False, "No tests were discovered in the baseline suite."
    if report.failed_total > 0:
        failing = [r.id for r in report.results.values() if r.status in ("failed", "error")]
        return False, f"Baseline suite already has {report.failed_total} failing test(s): {', '.join(failing[:5])}"
    if report.skipped > 0:
        return False, f"Baseline suite has {report.skipped} skipped test(s); all baseline tests must pass."
    if exit_code != 0:
        return False, f"Baseline test command exited with non-zero code {exit_code}."
    return True, f"Baseline passed ({report.passed}/{report.total} tests passing)."


def check_v1_discovered(
    baseline: TestSuiteReport,
    run_report: TestSuiteReport | None,
    raw_output: str = "",
) -> tuple[bool, list[TestResult], str]:
    """V1: New test file must yield at least one new test ID not present in baseline."""
    if run_report is None or run_report.total == 0:
        return False, [], f"V1 failed: no tests reported when running the new test. Output: {raw_output[:300]}"

    new_results = [res for tid, res in run_report.results.items() if tid not in baseline.results]
    if not new_results:
        # Also handle single-test run where pytest/jest class/path matches no new ID
        return False, [], "V1 failed: test report contains no newly discovered test ID compared to baseline."
    return True, new_results, f"V1 passed: discovered new test(s): {', '.join(r.id for r in new_results)}"


def _trace_points_to_source(stack_trace: str, test_rel_path: str, source_files: set[str]) -> bool:
    if not stack_trace:
        return False
    test_name = Path(test_rel_path).name
    for line in stack_trace.splitlines():
        if test_name in line:
            continue
        for src in source_files:
            src_name = Path(src).name
            if src in line or (src_name and src_name in line):
                return True
    return False


def check_v2_fails_before_patch(
    new_results: list[TestResult],
    test_rel_path: str,
    source_files: set[str],
    raw_output: str = "",
) -> tuple[bool, str]:
    """V2: New test must fail for a real assertion or source-file runtime exception, not compile/import error."""
    combined_raw = raw_output or ""
    for pat in COMPILE_IMPORT_ERROR_PATTERNS:
        if pat.search(combined_raw):
            return False, f"V2 failed: compile/import/collection error detected ({pat.pattern})."

    failing = [r for r in new_results if r.status in ("failed", "error")]
    if not failing:
        return False, "V2 failed: new test passed before the patch, so the bug is not proven."

    for res in failing:
        blob = f"{res.message}\n{res.stack_trace}"
        for pat in COMPILE_IMPORT_ERROR_PATTERNS:
            if pat.search(blob):
                return False, f"V2 failed: test failed with compile/import error ({pat.pattern})."

        is_assertion = res.status == "failed" and (
            any(p.search(blob) for p in ASSERTION_PATTERNS) or "error" not in res.message.lower()
        )
        if is_assertion:
            return True, f"V2 passed: new test failed with assertion ({res.message[:180]})"

        # Runtime exception / error: must point into repo source files, not just the test file
        if _trace_points_to_source(res.stack_trace or blob, test_rel_path, source_files):
            return True, f"V2 passed: runtime failure in repo source ({res.message[:180]})"
        return False, (
            "V2 failed: runtime exception stack trace does not point into repository source files "
            f"({res.message[:180]})."
        )

    return False, "V2 failed: no valid failing test found."


def normalize_failure_signature(results: list[TestResult]) -> str:
    """Normalize failure messages across repeated runs for stability comparison (V3)."""
    sigs: list[str] = []
    for res in sorted(results, key=lambda r: r.id):
        if res.status in ("failed", "error"):
            msg = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", res.message)
            msg = re.sub(r"\b\d+\.\d+s\b", "TIME", msg)
            sigs.append(f"{res.id}|{res.status}|{msg.strip()}")
    return "\n".join(sigs)


def check_v3_stable_failure(
    first_results: list[TestResult],
    second_results: list[TestResult],
) -> tuple[bool, str]:
    """V3: New test must fail twice with the same failure message."""
    sig1 = normalize_failure_signature(first_results)
    sig2 = normalize_failure_signature(second_results)
    if not sig1 or not sig2:
        return False, "V3 failed: test did not fail consistently on second run."
    if sig1 != sig2:
        return False, f"V3 failed: flaky failure output changed between runs.\nRun 1: {sig1}\nRun 2: {sig2}"
    return True, "V3 passed: failure is deterministic across two runs."


def check_v6_fixed(
    new_test_ids: set[str],
    run_report: TestSuiteReport | None,
    exit_code: int,
) -> tuple[bool, str]:
    """V6: New test passes after patch."""
    if exit_code != 0 or run_report is None:
        return False, f"V6 failed: patched test run exited with code {exit_code}."
    for tid in new_test_ids:
        res = run_report.results.get(tid)
        if res is None or res.status != "passed":
            detail = res.message if res else "missing from report"
            return False, f"V6 failed: test {tid} did not pass ({detail})."
    return True, f"V6 passed: new test ({', '.join(sorted(new_test_ids))}) now passes."


def check_v7_no_regressions(
    baseline: TestSuiteReport,
    full_report: TestSuiteReport | None,
    new_test_ids: set[str],
    exit_code: int,
) -> tuple[bool, str]:
    """V7: Every baseline test still passes, new test passes, and passed == baseline + len(new_test_ids)."""
    if exit_code != 0 or full_report is None:
        return False, f"V7 failed: full suite exited with code {exit_code}."
    if full_report.failed_total > 0 or full_report.skipped > 0:
        bad = [r.id for r in full_report.results.values() if r.status != "passed"]
        return False, f"V7 failed: suite has non-passing test(s): {', '.join(bad[:5])}"

    for base_id in baseline.results:
        res = full_report.results.get(base_id)
        if res is None or res.status != "passed":
            return False, f"V7 failed: baseline test {base_id} regressed or is missing."

    for tid in new_test_ids:
        res = full_report.results.get(tid)
        if res is None or res.status != "passed":
            return False, f"V7 failed: new test {tid} missing or not passing in full suite."

    expected_passed = baseline.passed + len(new_test_ids)
    if full_report.passed != expected_passed:
        return (
            False,
            f"V7 failed: expected {expected_passed} passing tests "
            f"(baseline {baseline.passed} + {len(new_test_ids)} new), got {full_report.passed}.",
        )

    return True, f"V7 passed: {full_report.passed}/{full_report.total} tests passing with zero regressions."
