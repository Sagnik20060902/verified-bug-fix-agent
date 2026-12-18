"""Unit tests for JUnit XML parser across Python, JS, Java, and C++ formats."""

from pathlib import Path

from backend.parsers.junit import parse_junit_files, parse_junit_xml_string


def test_parse_pytest_junit_xml():
    xml = """<?xml version="1.0" encoding="utf-8"?>
    <testsuites>
      <testsuite name="pytest" tests="2" errors="0" failures="1" skipped="0">
        <testcase classname="tests.test_pricing" name="test_apply_discount" time="0.002"/>
        <testcase classname="tests.test_pricing" name="test_bulk_tier" time="0.003">
          <failure message="assert 100.0 == 85.0">tests/test_pricing.py:12: AssertionError</failure>
        </testcase>
      </testsuite>
    </testsuites>"""
    results = parse_junit_xml_string(xml)
    assert len(results) == 2
    assert results[0].id == "tests.test_pricing::test_apply_discount"
    assert results[0].status == "passed"
    assert results[1].status == "failed"
    assert "100.0 == 85.0" in results[1].message
    assert "AssertionError" in results[1].stack_trace


def test_parse_jest_junit_xml():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <testsuites name="jest tests" tests="2" failures="1">
      <testsuite name="cart.test.js" tests="2" failures="1" skipped="0">
        <testcase classname="cart" name="calculateTotal handles empty cart" time="0.01"/>
        <testcase classname="cart" name="findMostExpensive returns null" time="0.02">
          <failure>TypeError: Cannot read properties of undefined
    at Object.&lt;anonymous&gt; (tests/cart.test.js:5:10)</failure>
        </testcase>
      </testsuite>
    </testsuites>"""
    results = parse_junit_xml_string(xml)
    assert len(results) == 2
    assert results[0].status == "passed"
    assert results[1].status == "failed"
    assert "TypeError" in results[1].message


def test_parse_java_surefire_and_ctest(tmp_path: Path):
    surefire = tmp_path / "TEST-InventoryTest.xml"
    surefire.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <testsuite name="com.demo.InventoryServiceTest" tests="2" errors="1" skipped="0" failures="0">
          <testcase name="reservePartial" classname="com.demo.InventoryServiceTest" time="0.01"/>
          <testcase name="reserveAll" classname="com.demo.InventoryServiceTest" time="0.01">
            <error message="Insufficient stock" type="java.lang.IllegalStateException">java.lang.IllegalStateException: Insufficient stock
        at com.demo.InventoryService.reserveStock(InventoryService.java:14)</error>
          </testcase>
        </testsuite>""",
        encoding="utf-8",
    )

    ctest = tmp_path / "ctest_report.xml"
    ctest.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <testsuite name="ScoresTest" tests="2" failures="1" skipped="1">
          <testcase name="TopScores" classname="ScoresTest" status="run" time="0.001">
            <failure message="Expected equality">Expected: {30, 20} Actual: {10, 20}</failure>
          </testcase>
          <testcase name="SkippedOne" classname="ScoresTest" time="0.0">
            <skipped message="disabled"/>
          </testcase>
        </testsuite>""",
        encoding="utf-8",
    )

    report = parse_junit_files([surefire, ctest])
    assert report.total == 4
    assert report.passed == 1
    assert report.failed == 1
    assert report.errors == 1
    assert report.skipped == 1
    assert report.failed_total == 2
    assert not report.all_passed()
