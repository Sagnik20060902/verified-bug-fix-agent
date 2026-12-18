"""Pydantic schemas for structured LLM stages and run results."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Suspect(BaseModel):
    file: str = Field(..., min_length=1)
    function: str = Field(..., min_length=1)
    reason: str = Field(..., min_length=1)
    confidence: float = Field(..., ge=0.0, le=1.0)


class TriageResponse(BaseModel):
    suspects: list[Suspect] = Field(default_factory=list, max_length=6)


class HypothesisResponse(BaseModel):
    claim: str = Field(..., min_length=1)
    evidence: str = Field(..., min_length=1)
    expected_behavior: str = Field(..., min_length=1)
    test_path: str = Field(..., min_length=1)
    test_name: str = Field(..., min_length=1)
    test_code: str = Field(..., min_length=1)


class PatchEdit(BaseModel):
    path: str = Field(..., min_length=1)
    old: str = Field(..., min_length=1)
    new: str


class PatchResponse(BaseModel):
    edits: list[PatchEdit] = Field(..., min_length=1)
    explanation: str = Field(..., min_length=1)


class BestEffortSetupResponse(BaseModel):
    language: str = Field(..., min_length=1)
    install_commands: list[str] = Field(default_factory=list)
    test_all_command: str = Field(..., min_length=1)
    test_one_command: str = Field(..., min_length=1)
    test_dir_hint: str = "tests"
    test_file_pattern: str = "*test*"
    source_extensions: list[str] = Field(default_factory=list)


class BugSummary(BaseModel):
    file: str
    function: str
    summary: str
    evidence: str


class TestArtifact(BaseModel):
    path: str
    name: str
    code: str


class TestCounts(BaseModel):
    passed: int
    failed: int


class RunStats(BaseModel):
    seconds: float
    llm_calls: int
    tokens: int


class RunResult(BaseModel):
    status: Literal["verified_fix", "no_provable_bug", "could_not_run"]
    language: str | None = None
    support_level: Literal["verified", "best_effort"] | None = None
    bug: BugSummary | None = None
    test: TestArtifact | None = None
    diff: str | None = None
    tests_before: TestCounts | None = None
    tests_after: TestCounts | None = None
    stats: RunStats
    reason: str | None = None
