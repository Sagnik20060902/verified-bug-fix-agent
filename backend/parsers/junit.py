"""JUnit XML parser normalizing pytest, jest-junit, Maven Surefire, and CTest output."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import defusedxml.ElementTree as ET


@dataclass(frozen=True)
class TestResult:
    id: str
    name: str
    classname: str
    status: str  # "passed" | "failed" | "error" | "skipped"
    message: str = ""
    stack_trace: str = ""


@dataclass(frozen=True)
class TestSuiteReport:
    results: dict[str, TestResult]
    passed: int
    failed: int
    errors: int
    skipped: int

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def failed_total(self) -> int:
        return self.failed + self.errors

    def all_passed(self) -> bool:
        return self.total > 0 and self.failed == 0 and self.errors == 0 and self.skipped == 0


def parse_junit_xml_string(xml_text: str) -> list[TestResult]:
    """Parse a single JUnit XML document into normalized TestResult entries."""
    root = ET.fromstring(xml_text)
    results: list[TestResult] = []

    if root.tag == "testsuite":
        suites = [root]
    elif root.tag == "testsuites":
        suites = list(root.findall(".//testsuite"))
        if not suites:
            suites = [root]
    else:
        suites = list(root.findall(".//testsuite"))

    for suite in suites:
        suite_name = suite.attrib.get("name", "").strip()
        for tc in suite.findall("testcase"):
            name = tc.attrib.get("name", "").strip()
            classname = tc.attrib.get("classname", "").strip() or suite_name
            test_id = f"{classname}::{name}" if classname else name

            failure_el = tc.find("failure")
            error_el = tc.find("error")
            skipped_el = tc.find("skipped")

            if failure_el is not None:
                status = "failed"
                msg = (failure_el.attrib.get("message") or "").strip()
                trace = (failure_el.text or "").strip()
                if not msg and trace:
                    msg = trace.splitlines()[0].strip()
            elif error_el is not None:
                status = "error"
                msg = (error_el.attrib.get("message") or "").strip()
                trace = (error_el.text or "").strip()
                if not msg and trace:
                    msg = trace.splitlines()[0].strip()
            elif skipped_el is not None:
                status = "skipped"
                msg = (skipped_el.attrib.get("message") or "").strip()
                trace = (skipped_el.text or "").strip()
            else:
                status = "passed"
                msg = ""
                trace = ""

            results.append(
                TestResult(
                    id=test_id,
                    name=name,
                    classname=classname,
                    status=status,
                    message=msg,
                    stack_trace=trace,
                )
            )

    return results


def parse_junit_files(paths: Iterable[Path]) -> TestSuiteReport:
    """Parse one or more JUnit XML files into a unified TestSuiteReport."""
    results: dict[str, TestResult] = {}
    for path in sorted(paths):
        if not path.is_file():
            continue
        xml_text = path.read_text(encoding="utf-8", errors="replace")
        if not xml_text.strip():
            continue
        for item in parse_junit_xml_string(xml_text):
            key = item.id
            # Disambiguate rare duplicate IDs in parameterized suites
            if key in results:
                suffix = 2
                while f"{key}#{suffix}" in results:
                    suffix += 1
                key = f"{key}#{suffix}"
                item = TestResult(
                    id=key,
                    name=item.name,
                    classname=item.classname,
                    status=item.status,
                    message=item.message,
                    stack_trace=item.stack_trace,
                )
            results[key] = item

    passed = sum(1 for r in results.values() if r.status == "passed")
    failed = sum(1 for r in results.values() if r.status == "failed")
    errors = sum(1 for r in results.values() if r.status == "error")
    skipped = sum(1 for r in results.values() if r.status == "skipped")

    return TestSuiteReport(
        results=results,
        passed=passed,
        failed=failed,
        errors=errors,
        skipped=skipped,
    )


def find_and_parse_junit(work_dir: Path, report_glob: str) -> TestSuiteReport | None:
    """Resolve a report path or glob relative to work_dir and parse it."""
    matched = sorted(work_dir.glob(report_glob))
    if not matched:
        return None
    try:
        report = parse_junit_files(matched)
    except Exception:
        return None
    if report.total == 0:
        return None
    return report
