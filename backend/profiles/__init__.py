"""Language profile loader and repository detection (TRD Section 6)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import yaml

from backend.config import PROFILES_DIR


@dataclass(frozen=True)
class LanguageProfile:
    name: str
    display_name: str
    support_level: str  # "verified" | "best_effort"
    setup: list[str]
    test_all: str
    test_one: str
    report: str | None
    test_dir_hint: str
    test_file_pattern: str
    source_extensions: tuple[str, ...]
    ignore_dirs: tuple[str, ...]

    def format_test_one(self, test_path: str) -> str:
        """Render the single-test command for the given relative test path."""
        test_class = Path(test_path).stem
        return (
            self.test_one
            .replace("{test_path}", test_path)
            .replace("{test_class}", test_class)
        )


def load_verified_profiles() -> dict[str, LanguageProfile]:
    """Load all YAML profiles from backend/profiles/."""
    profiles: dict[str, LanguageProfile] = {}
    for yaml_path in sorted(PROFILES_DIR.glob("*.yaml")):
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        profiles[raw["name"]] = LanguageProfile(
            name=raw["name"],
            display_name=raw.get("display_name", raw["name"]),
            support_level="verified",
            setup=list(raw.get("setup", [])),
            test_all=raw["test_all"],
            test_one=raw.get("test_one", raw["test_all"]),
            report=raw.get("report"),
            test_dir_hint=raw.get("test_dir_hint", "tests"),
            test_file_pattern=raw.get("test_file_pattern", "*test*"),
            source_extensions=tuple(raw.get("source_extensions", [])),
            ignore_dirs=tuple(raw.get("ignore_dirs", [".git"])),
        )
    return profiles


def _is_jest_project(work_dir: Path) -> bool:
    pkg_path = work_dir / "package.json"
    if not pkg_path.is_file():
        return False
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return False

    deps = {}
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        val = pkg.get(section)
        if isinstance(val, dict):
            deps.update(val)

    if "jest" in deps or "jest" in pkg:
        return True
    scripts = pkg.get("scripts")
    if isinstance(scripts, dict) and "jest" in str(scripts.get("test", "")).lower():
        return True
    for cfg in ("jest.config.js", "jest.config.cjs", "jest.config.mjs", "jest.config.ts", "jest.config.json"):
        if (work_dir / cfg).is_file():
            return True
    return False


def _is_cpp_gtest_or_catch2(work_dir: Path) -> bool:
    cmake_root = work_dir / "CMakeLists.txt"
    if not cmake_root.is_file():
        return False
    texts = [cmake_root.read_text(encoding="utf-8", errors="replace")]
    for sub in work_dir.glob("*/CMakeLists.txt"):
        texts.append(sub.read_text(encoding="utf-8", errors="replace"))
    combined = "\n".join(texts).lower()
    return "gtest" in combined or "googletest" in combined or "catch2" in combined


def _is_python_pytest(work_dir: Path) -> bool:
    markers = ("pytest.ini", "pyproject.toml", "requirements.txt", "setup.py", "setup.cfg")
    if any((work_dir / m).is_file() for m in markers):
        # Avoid mistaking a JS/Java/C++ repo that happens to have no python tests
        py_files = list(work_dir.glob("*.py")) + list(work_dir.glob("*/*.py"))
        if py_files or (work_dir / "pytest.ini").is_file() or (work_dir / "pyproject.toml").is_file():
            return True
    test_py = list(work_dir.glob("test_*.py")) + list(work_dir.glob("tests/test_*.py"))
    return bool(test_py)


def detect_verified_profile(work_dir: Path) -> LanguageProfile | None:
    """Detect whether work_dir matches one of the verified language profiles."""
    profiles = load_verified_profiles()

    if (work_dir / "pom.xml").is_file() and "java" in profiles:
        return profiles["java"]
    if _is_jest_project(work_dir) and "javascript" in profiles:
        return profiles["javascript"]
    if _is_cpp_gtest_or_catch2(work_dir) and "cpp" in profiles:
        return profiles["cpp"]
    if _is_python_pytest(work_dir) and "python" in profiles:
        return profiles["python"]
    return None
