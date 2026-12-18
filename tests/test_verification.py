"""Unit tests for B1-B2 and V1-V8 verification logic against fake TestSuiteReports."""

from backend.parsers.junit import TestResult, TestSuiteReport
from backend.verification import (
    check_baseline,
    check_v1_discovered,
    check_v2_fails_before_patch,
    check_v3_stable_failure,
    check_v6_fixed,
    check_v7_no_regressions,
)


def _report(items: list[TestResult]) -> TestSuiteReport:
    results = {r.id: r for r in items}
    return TestSuiteReport(
        results=results,
        passed=sum(1 for r in items if r.status == "passed"),
        failed=sum(1 for r in items if r.status == "failed"),
        errors=sum(1 for r in items if r.status == "error"),
        skipped=sum(1 for r in items if r.status == "skipped"),
    )


def test_baseline_checks():
    ok_rep = _report([TestResult("t1", "t1", "c", "passed")])
    ok, _ = check_baseline(ok_rep, 0)
    assert ok

    fail_rep = _report([
        TestResult("t1", "t1", "c", "passed"),
        TestResult("t2", "t2", "c", "failed", "bad"),
    ])
    ok2, msg2 = check_baseline(fail_rep, 1)
    assert not ok2
    assert "failing" in msg2


def test_v1_v2_v3_v6_v7_full_flow():
    base = _report([
        TestResult("test_a", "test_a", "c", "passed"),
        TestResult("test_b", "test_b", "c", "passed"),
    ])
    new_fail = TestResult(
        "test_bug",
        "test_bug",
        "tests.test_bug",
        "failed",
        "AssertionError: assert 100.0 == 85.0",
        "tests/test_bug.py:4: AssertionError",
    )
    run1 = _report([new_fail])
    v1_ok, discovered, _ = check_v1_discovered(base, run1)
    assert v1_ok and len(discovered) == 1

    v2_ok, _ = check_v2_fails_before_patch(discovered, "tests/test_bug.py", {"pricing.py"})
    assert v2_ok

    v3_ok, _ = check_v3_stable_failure(discovered, [new_fail])
    assert v3_ok

    # V6 after patch
    new_pass = TestResult("test_bug", "test_bug", "tests.test_bug", "passed")
    v6_ok, _ = check_v6_fixed({"test_bug"}, _report([new_pass]), 0)
    assert v6_ok

    # V7 full suite: baseline + new test
    full_ok_rep = _report([
        TestResult("test_a", "test_a", "c", "passed"),
        TestResult("test_b", "test_b", "c", "passed"),
        new_pass,
    ])
    v7_ok, _ = check_v7_no_regressions(base, full_ok_rep, {"test_bug"}, 0)
    assert v7_ok


def test_v2_rejects_import_error_and_test_only_runtime_error():
    import_err = [
        TestResult(
            "test_bug",
            "test_bug",
            "c",
            "error",
            "ModuleNotFoundError: No module named 'nope'",
            "tests/test_bug.py:1: ModuleNotFoundError",
        )
    ]
    v2_ok, _ = check_v2_fails_before_patch(import_err, "tests/test_bug.py", {"pricing.py"})
    assert not v2_ok

    test_only_err = [
        TestResult(
            "test_bug",
            "test_bug",
            "c",
            "error",
            "KeyError: 'foo'",
            "tests/test_bug.py:8: KeyError",
        )
    ]
    v2_ok2, msg2 = check_v2_fails_before_patch(test_only_err, "tests/test_bug.py", {"pricing.py"})
    assert not v2_ok2
    assert "source files" in msg2

    # Runtime exception inside repo source file IS accepted
    src_err = [
        TestResult(
            "test_bug",
            "test_bug",
            "c",
            "error",
            "ZeroDivisionError: division by zero",
            "tests/test_bug.py:8: in test_bug\npricing.py:14: ZeroDivisionError",
        )
    ]
    v2_ok3, _ = check_v2_fails_before_patch(src_err, "tests/test_bug.py", {"pricing.py"})
    assert v2_ok3


def test_v3_and_v7_reject_flaky_and_regressions():
    r1 = [TestResult("test_bug", "test_bug", "c", "failed", "assert 1 == 2")]
    r2 = [TestResult("test_bug", "test_bug", "c", "failed", "assert 1 == 3")]
    v3_ok, _ = check_v3_stable_failure(r1, r2)
    assert not v3_ok

    base = _report([TestResult("test_a", "test_a", "c", "passed")])
    regressed = _report([
        TestResult("test_a", "test_a", "c", "failed", "broke"),
        TestResult("test_bug", "test_bug", "c", "passed"),
    ])
    v7_ok, _ = check_v7_no_regressions(base, regressed, {"test_bug"}, 1)
    assert not v7_ok
