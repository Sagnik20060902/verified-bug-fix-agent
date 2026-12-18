"""Safety and anti-cheating patch guards (TRD Section 7)."""

from __future__ import annotations

import difflib
import hashlib
import re
from pathlib import Path

from backend.agent.models import PatchEdit

FORBIDDEN_FILENAMES = {
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "cmakelists.txt",
    "requirements.txt",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "pipfile",
    "pipfile.lock",
    "poetry.lock",
    "cargo.toml",
    "cargo.lock",
    "go.mod",
    "go.sum",
    "makefile",
    "pytest.ini",
    "tox.ini",
    ".gitignore",
}

FORBIDDEN_CONFIG_PREFIXES = (
    "jest.config",
    "vitest.config",
    "babel.config",
    "tsconfig",
    ".mocharc",
)

SKIP_MARKER_PATTERNS = [
    re.compile(r"@\s*pytest\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"\bpytest\.(?:skip|xfail)\s*\("),
    re.compile(r"@\s*unittest\.skip"),
    re.compile(r"\b(?:test|it|describe)\.(?:skip|todo|only)\s*\("),
    re.compile(r"\b(?:xtest|xit|xdescribe)\s*\("),
    re.compile(r"@\s*(?:Disabled|Ignore)\b"),
    re.compile(r"\bGTEST_SKIP\s*\("),
    re.compile(r"\bSKIP\s*\("),
    re.compile(r"\bAssume\.(?:assumeTrue|assumeFalse)\b"),
]


class GuardError(Exception):
    """Raised when a proposed test or patch violates safety or integrity guards."""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_safe_path(work_dir: Path, rel_path: str) -> Path:
    """Resolve rel_path strictly inside work_dir, rejecting '..', absolute paths, and symlinks."""
    if not rel_path or rel_path.startswith(("/", "\\")) or ":" in rel_path:
        raise GuardError(f"Invalid relative path: {rel_path!r}")

    normalized = rel_path.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise GuardError(f"Path traversal not allowed: {rel_path!r}")

    work_root = work_dir.resolve()
    curr = work_root
    for part in parts:
        curr = curr / part
        if curr.exists() and curr.is_symlink():
            raise GuardError(f"Symlink component rejected: {rel_path!r}")

    resolved = curr.resolve()
    try:
        resolved.relative_to(work_root)
    except ValueError as exc:
        raise GuardError(f"Path escapes work directory: {rel_path!r}") from exc

    return resolved


def is_existing_test_path(rel_path: str) -> bool:
    """Detect whether rel_path looks like a test file."""
    norm = rel_path.replace("\\", "/").lower()
    parts = norm.split("/")
    fname = parts[-1]
    if any(d in ("test", "tests", "__tests__", "spec", "specs") for d in parts[:-1]):
        return True
    if (
        fname.startswith("test_")
        or fname.endswith("_test.py")
        or fname.endswith(".test.js")
        or fname.endswith(".spec.js")
        or fname.endswith(".test.ts")
        or fname.endswith(".spec.ts")
        or fname.endswith("test.java")
        or fname.endswith("tests.java")
        or fname.endswith("_test.cpp")
        or fname.endswith("_test.cc")
        or fname.endswith("_test.go")
    ):
        return True
    return False


def is_forbidden_edit_path(rel_path: str, new_test_path: str | None = None) -> str | None:
    """Return a reason string if rel_path must not be modified by a patch, else None."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    if new_test_path and norm == new_test_path.replace("\\", "/").lstrip("./"):
        return f"Cannot modify the locked hypothesis test file: {norm}"

    fname_lower = Path(norm).name.lower()
    if fname_lower in FORBIDDEN_FILENAMES:
        return f"Cannot modify build/config/lockfile: {norm}"
    if any(fname_lower.startswith(prefix) for prefix in FORBIDDEN_CONFIG_PREFIXES):
        return f"Cannot modify test config file: {norm}"
    if is_existing_test_path(norm):
        return f"Cannot modify existing test file: {norm}"
    return None


def check_no_skip_markers(test_code: str) -> None:
    """Reject tests containing skip, xfail, disabled, or ignore markers."""
    for pattern in SKIP_MARKER_PATTERNS:
        if pattern.search(test_code):
            raise GuardError(f"New test contains forbidden skip/disabled marker matching {pattern.pattern}")


def validate_and_write_new_test(work_dir: Path, rel_path: str, test_code: str) -> Path:
    """Validate path and content for the new test file, then write it."""
    target = validate_safe_path(work_dir, rel_path)
    if target.exists():
        raise GuardError(f"Hypothesis test path already exists: {rel_path}. Must create a new test file.")
    check_no_skip_markers(test_code)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(test_code, encoding="utf-8")
    return target


def count_changed_lines(old_text: str, new_text: str) -> int:
    """Count added + removed lines between old_text and new_text."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    changed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines).get_opcodes():
        if tag == "replace":
            changed += (i2 - i1) + (j2 - j1)
        elif tag == "delete":
            changed += i2 - i1
        elif tag == "insert":
            changed += j2 - j1
    return changed


def validate_and_apply_patch(
    work_dir: Path,
    edits: list[PatchEdit],
    new_test_path: str,
    locked_test_hash: str,
) -> list[Path]:
    """Verify V4 lock + V5 patch guards and apply all edits atomically."""
    test_file = validate_safe_path(work_dir, new_test_path)
    if not test_file.is_file() or sha256_file(test_file) != locked_test_hash:
        raise GuardError("Hypothesis test file was modified or removed (V4 lock failed).")

    if not edits:
        raise GuardError("Patch contains no edits.")

    distinct_files = {e.path.replace("\\", "/").lstrip("./") for e in edits}
    if len(distinct_files) > 3:
        raise GuardError(f"Patch touches {len(distinct_files)} files (maximum is 3).")

    originals: dict[Path, str] = {}
    simulated: dict[Path, str] = {}

    for edit in edits:
        reason = is_forbidden_edit_path(edit.path, new_test_path=new_test_path)
        if reason:
            raise GuardError(reason)

        target = validate_safe_path(work_dir, edit.path)
        if not target.is_file():
            raise GuardError(f"Target file does not exist: {edit.path}")

        if target not in originals:
            content = target.read_text(encoding="utf-8")
            originals[target] = content
            simulated[target] = content

        current = simulated[target]
        occurrences = current.count(edit.old)
        if occurrences != 1:
            raise GuardError(
                f"Expected 'old' snippet to occur exactly once in {edit.path}, found {occurrences}."
            )
        simulated[target] = current.replace(edit.old, edit.new, 1)

    total_changed = sum(
        count_changed_lines(originals[p], simulated[p]) for p in originals
    )
    if total_changed == 0:
        raise GuardError("Patch makes zero line changes.")
    if total_changed > 60:
        raise GuardError(f"Patch changes {total_changed} lines (maximum is 60).")

    for target, updated in simulated.items():
        target.write_text(updated, encoding="utf-8")

    return list(simulated.keys())
