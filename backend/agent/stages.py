"""Agent stages: shortlist heuristic, triage, hypothesis+test, patch, and best-effort setup."""

from __future__ import annotations

import os
import re
from pathlib import Path

from backend.agent.guards import is_existing_test_path
from backend.agent.models import (
    BestEffortSetupResponse,
    HypothesisResponse,
    PatchResponse,
    Suspect,
    TriageResponse,
)
from backend.agent.prompts import (
    BEST_EFFORT_SETUP_SYSTEM,
    HYPOTHESIS_SYSTEM,
    PATCH_SYSTEM,
    TRIAGE_SYSTEM,
)
from backend.llm import LLMClient

IGNORED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    ".m2",
    "build",
    "target",
    "dist",
    "vendor",
    "__pycache__",
    ".pytest_cache",
    "coverage",
}

SOURCE_EXTS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".java", ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp",
    ".go", ".rs", ".rb", ".php", ".cs",
}

LOGIC_PATTERN = re.compile(r"(<=|>=|<|>|==|!=|\+\s*1|-\s*1|\bfor\b|\bwhile\b|\[|\breturn\b)")


def list_repo_files(work_dir: Path) -> list[str]:
    """Return sorted relative file paths excluding dependency/build directories."""
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(work_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            rel = full.relative_to(work_dir).as_posix()
            files.append(rel)
    return files


def read_readme_excerpt(work_dir: Path, max_chars: int = 3000) -> str:
    for candidate in ("README.md", "README.rst", "README.txt", "README"):
        path = work_dir / candidate
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")[:max_chars]
    return "(No README found)"


def shortlist_source_files(work_dir: Path, max_chars: int = 45000) -> tuple[list[str], list[str], str]:
    """Rank source files by bug-likelihood heuristics and pack within token budget.

    Returns (existing_test_files, shortlisted_source_files, formatted_contents).
    """
    all_files = list_repo_files(work_dir)
    test_files: list[str] = []
    source_candidates: list[str] = []

    for rel in all_files:
        ext = Path(rel).suffix.lower()
        if ext not in SOURCE_EXTS:
            continue
        if is_existing_test_path(rel):
            test_files.append(rel)
        else:
            source_candidates.append(rel)

    test_corpus = ""
    for tf in test_files[:25]:
        try:
            test_corpus += "\n" + (work_dir / tf).read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            pass

    scored: list[tuple[float, str, str]] = []
    for rel in source_candidates:
        try:
            text = (work_dir / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        n_lines = len(lines)
        if n_lines == 0 or n_lines > 1200:
            continue

        score = 0.0
        stem = Path(rel).stem
        if stem and stem not in test_corpus:
            score += 3.0
        if 10 <= n_lines <= 400:
            score += 2.0
        score += min(5.0, len(LOGIC_PATTERN.findall(text)) * 0.25)
        scored.append((score, rel, text))

    scored.sort(key=lambda item: (-item[0], item[1]))

    selected_paths: list[str] = []
    chunks: list[str] = []
    used = 0
    for _score, rel, text in scored:
        numbered = "\n".join(f"{i + 1}: {line}" for i, line in enumerate(text.splitlines()))
        block = f"=== FILE: {rel} ===\n{numbered}\n"
        if used + len(block) > max_chars and selected_paths:
            break
        chunks.append(block[:max_chars - used])
        selected_paths.append(rel)
        used += len(block)

    return test_files, selected_paths, "\n".join(chunks)


def pick_template_test(work_dir: Path, test_files: list[str], max_chars: int = 5000) -> tuple[str, str]:
    """Pick a representative existing test file as a style template."""
    for rel in test_files:
        path = work_dir / rel
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="replace")
            if content.strip():
                return rel, content[:max_chars]
    return "(none)", "(No existing test file found)"


def run_triage_stage(llm: LLMClient, work_dir: Path) -> list[Suspect]:
    """Run Triage stage and filter suspects whose file or function cannot be verified locally."""
    all_files = list_repo_files(work_dir)
    readme = read_readme_excerpt(work_dir)
    test_files, _selected, sources_text = shortlist_source_files(work_dir)

    tree_text = "\n".join(all_files[:200])
    tests_text = "\n".join(test_files[:50]) or "(none)"

    user_prompt = (
        f"Repository file tree:\n{tree_text}\n\n"
        f"Existing test files:\n{tests_text}\n\n"
        f"README excerpt:\n{readme}\n\n"
        f"Shortlisted source files:\n{sources_text}"
    )

    resp = llm.complete_json("triage", TRIAGE_SYSTEM, user_prompt, TriageResponse)

    verified_suspects: list[Suspect] = []
    for s in resp.suspects:
        rel = s.file.replace("\\", "/").lstrip("./")
        candidate = (work_dir / rel).resolve()
        try:
            candidate.relative_to(work_dir.resolve())
        except ValueError:
            continue
        if not candidate.is_file():
            continue
        src = candidate.read_text(encoding="utf-8", errors="replace")
        func_token = s.function.split(".")[-1].split("::")[-1].rstrip("()")
        if not func_token or func_token not in src:
            continue
        verified_suspects.append(
            Suspect(file=rel, function=s.function, reason=s.reason, confidence=s.confidence)
        )

    verified_suspects.sort(key=lambda s: -s.confidence)
    return verified_suspects[:6]


def run_hypothesis_stage(
    llm: LLMClient,
    work_dir: Path,
    suspect: Suspect,
    test_files: list[str],
    test_dir_hint: str,
    test_file_pattern: str,
    prior_discarded: list[str] | None = None,
) -> HypothesisResponse:
    """Ask LLM for a grounded hypothesis and a single new failing test."""
    src_path = work_dir / suspect.file
    src_text = src_path.read_text(encoding="utf-8", errors="replace")[:16000]
    readme = read_readme_excerpt(work_dir)
    tpl_path, tpl_code = pick_template_test(work_dir, test_files)

    notes = ""
    if prior_discarded:
        notes = "\nPreviously discarded attempts:\n" + "\n".join(f"- {d}" for d in prior_discarded[-4:])

    user_prompt = (
        f"Suspect file: {suspect.file}\n"
        f"Suspect function: {suspect.function}\n"
        f"Suspicion reason: {suspect.reason}\n\n"
        f"README excerpt:\n{readme}\n\n"
        f"Suspect source file ({suspect.file}):\n{src_text}\n\n"
        f"Existing test template ({tpl_path}):\n{tpl_code}\n\n"
        f"Recommended test directory: {test_dir_hint}\n"
        f"Test file naming pattern: {test_file_pattern}\n"
        f"Existing files (do NOT overwrite any of these): {', '.join(test_files[:30])}"
        f"{notes}"
    )
    return llm.complete_json("hypothesis", HYPOTHESIS_SYSTEM, user_prompt, HypothesisResponse)


def run_patch_stage(
    llm: LLMClient,
    work_dir: Path,
    suspect: Suspect,
    hypothesis: HypothesisResponse,
    failure_output: str,
    retry_feedback: str | None = None,
) -> PatchResponse:
    """Ask LLM for minimal source edits to fix the proven bug."""
    src_text = (work_dir / suspect.file).read_text(encoding="utf-8", errors="replace")[:16000]
    readme = read_readme_excerpt(work_dir, max_chars=1500)

    retry_section = ""
    if retry_feedback:
        retry_section = f"\n\nPrevious patch attempt failed verification:\n{retry_feedback[:3000]}\nProvide a corrected patch."

    user_prompt = (
        f"Bug claim: {hypothesis.claim}\n"
        f"Evidence: {hypothesis.evidence}\n"
        f"Expected behavior: {hypothesis.expected_behavior}\n\n"
        f"README excerpt:\n{readme}\n\n"
        f"Target source file ({suspect.file}):\n{src_text}\n\n"
        f"Failing test ({hypothesis.test_path}):\n{hypothesis.test_code}\n\n"
        f"Real test failure output:\n{failure_output[:3000]}"
        f"{retry_section}"
    )
    return llm.complete_json("patch", PATCH_SYSTEM, user_prompt, PatchResponse)


def propose_best_effort_setup(
    llm: LLMClient,
    work_dir: Path,
    previous_failures: list[str],
) -> BestEffortSetupResponse:
    """Ask LLM to propose install & test commands when no verified profile matched (FR18, FR22)."""
    all_files = list_repo_files(work_dir)
    readme = read_readme_excerpt(work_dir)

    config_names = {
        "package.json", "Makefile", "makefile", "go.mod", "Cargo.toml",
        "build.gradle", "build.gradle.kts", "pyproject.toml", "setup.py",
        "requirements.txt", "CMakeLists.txt", "composer.json", "Gemfile",
    }
    snippets: list[str] = []
    for rel in all_files:
        name = Path(rel).name
        if name in config_names or rel.startswith(".github/workflows/"):
            try:
                content = (work_dir / rel).read_text(encoding="utf-8", errors="replace")[:3000]
                snippets.append(f"=== {rel} ===\n{content}")
            except OSError:
                pass

    fail_note = ""
    if previous_failures:
        fail_note = "\n\nPrevious command attempts failed:\n" + "\n".join(previous_failures)

    user_prompt = (
        f"File tree:\n{chr(10).join(all_files[:150])}\n\n"
        f"README:\n{readme}\n\n"
        f"Build/config files:\n{chr(10).join(snippets[:8])}"
        f"{fail_note}"
    )
    return llm.complete_json("best_effort_setup", BEST_EFFORT_SETUP_SYSTEM, user_prompt, BestEffortSetupResponse)
