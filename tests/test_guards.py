"""Unit tests for patch guards, path traversal guards, skip-marker rejection, and V4 lock."""

from pathlib import Path

import pytest

from backend.agent.guards import (
    GuardError,
    sha256_file,
    validate_and_apply_patch,
    validate_and_write_new_test,
    validate_safe_path,
)
from backend.agent.models import PatchEdit


def test_path_guard_rejects_traversal_and_absolute(tmp_path: Path):
    with pytest.raises(GuardError):
        validate_safe_path(tmp_path, "../outside.py")
    with pytest.raises(GuardError):
        validate_safe_path(tmp_path, "/etc/passwd")
    with pytest.raises(GuardError):
        validate_safe_path(tmp_path, "C:\\Windows\\System32")

    ok = validate_safe_path(tmp_path, "src/app.py")
    assert ok == tmp_path.resolve() / "src" / "app.py"


def test_new_test_guard_rejects_existing_and_skip_markers(tmp_path: Path):
    existing = tmp_path / "tests" / "test_old.py"
    existing.parent.mkdir(parents=True)
    existing.write_text("def test_ok(): assert True\n", encoding="utf-8")

    with pytest.raises(GuardError, match="already exists"):
        validate_and_write_new_test(tmp_path, "tests/test_old.py", "def test_x(): pass")

    with pytest.raises(GuardError, match="skip"):
        validate_and_write_new_test(
            tmp_path,
            "tests/test_new.py",
            "import pytest\n@pytest.mark.skip\ndef test_x(): assert False\n",
        )

    with pytest.raises(GuardError, match="skip"):
        validate_and_write_new_test(
            tmp_path,
            "tests/new.test.js",
            "test.skip('should fail', () => { expect(1).toBe(2); });",
        )


def test_patch_guards_enforce_forbidden_files_uniqueness_line_and_file_limits(tmp_path: Path):
    src = tmp_path / "pricing.py"
    src.write_text("def f(x):\n    if x > 10:\n        return 1\n    return 0\n", encoding="utf-8")
    pkg = tmp_path / "package.json"
    pkg.write_text("{}", encoding="utf-8")
    existing_test = tmp_path / "tests" / "test_pricing.py"
    existing_test.parent.mkdir(parents=True)
    existing_test.write_text("def test_a(): assert True\n", encoding="utf-8")

    new_test = validate_and_write_new_test(
        tmp_path, "tests/test_bug.py", "def test_bug(): assert False\n"
    )
    locked = sha256_file(new_test)

    # Reject editing existing test file
    with pytest.raises(GuardError, match="existing test"):
        validate_and_apply_patch(
            tmp_path,
            [PatchEdit(path="tests/test_pricing.py", old="assert True", new="assert False")],
            "tests/test_bug.py",
            locked,
        )

    # Reject editing build/lockfile
    with pytest.raises(GuardError, match="build/config/lockfile"):
        validate_and_apply_patch(
            tmp_path,
            [PatchEdit(path="package.json", old="{}", new='{"a":1}')],
            "tests/test_bug.py",
            locked,
        )

    # Reject editing locked test file
    with pytest.raises(GuardError, match="locked"):
        validate_and_apply_patch(
            tmp_path,
            [PatchEdit(path="tests/test_bug.py", old="assert False", new="assert True")],
            "tests/test_bug.py",
            locked,
        )

    # Reject non-unique 'old'
    with pytest.raises(GuardError, match="exactly once"):
        validate_and_apply_patch(
            tmp_path,
            [PatchEdit(path="pricing.py", old="return", new="return 99")],
            "tests/test_bug.py",
            locked,
        )

    # Reject > 3 files
    for i in range(4):
        (tmp_path / f"f{i}.py").write_text(f"x = {i}\n", encoding="utf-8")
    with pytest.raises(GuardError, match="maximum is 3"):
        validate_and_apply_patch(
            tmp_path,
            [PatchEdit(path=f"f{i}.py", old=f"x = {i}", new=f"x = {i + 10}") for i in range(4)],
            "tests/test_bug.py",
            locked,
        )

    # Reject > 60 changed lines
    big = tmp_path / "big.py"
    big_lines = [f"line_{i} = {i}" for i in range(80)]
    big.write_text("\n".join(big_lines) + "\n", encoding="utf-8")
    with pytest.raises(GuardError, match="maximum is 60"):
        validate_and_apply_patch(
            tmp_path,
            [
                PatchEdit(
                    path="big.py",
                    old="\n".join(big_lines[:70]),
                    new="\n".join(f"changed_{i} = {i}" for i in range(70)),
                )
            ],
            "tests/test_bug.py",
            locked,
        )

    # Reject if V4 hash tampered
    new_test.write_text("def test_bug(): assert True\n", encoding="utf-8")
    with pytest.raises(GuardError, match="V4 lock"):
        validate_and_apply_patch(
            tmp_path,
            [PatchEdit(path="pricing.py", old="if x > 10:", new="if x >= 10:")],
            "tests/test_bug.py",
            locked,
        )

    # Restore V4 lock and verify valid edit succeeds
    new_test.write_text("def test_bug(): assert False\n", encoding="utf-8")
    validate_and_apply_patch(
        tmp_path,
        [PatchEdit(path="pricing.py", old="if x > 10:", new="if x >= 10:")],
        "tests/test_bug.py",
        locked,
    )
    assert "if x >= 10:" in src.read_text(encoding="utf-8")
