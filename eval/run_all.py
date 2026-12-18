"""Evaluation harness running a list of repos and writing eval/results.csv (TRD Section 14)."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from backend.config import BASE_DIR
from backend.orchestrator import RunOrchestrator

RESULTS_CSV = BASE_DIR / "eval" / "results.csv"


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate Verified Bug-Fix Agent on repositories.")
    parser.add_argument(
        "--repos",
        nargs="+",
        default=[],
        help="GitHub repo URLs or local directory paths to evaluate",
    )
    parser.add_argument(
        "--manifest",
        default=None,
        help="Optional JSON manifest file containing [{name, path, language, has_bug, planted_bug}]",
    )
    parser.add_argument("--repeats", type=int, default=3, help="Runs per repo (default: 3)")
    args = parser.parse_args()

    entries: list[dict[str, object]] = []
    if args.manifest:
        entries.extend(json.loads(Path(args.manifest).read_text(encoding="utf-8")))
    for repo in args.repos:
        entries.append({
            "name": repo.rstrip("/").split("/")[-1],
            "path": repo,
            "language": "",
            "has_bug": True,
            "planted_bug": "unknown",
        })

    if not entries:
        parser.error("Provide --repos <url...> or --manifest <file.json>.")

    RESULTS_CSV.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "repo",
        "language",
        "planted_bug",
        "outcome",
        "verified",
        "false_reports",
        "seconds",
        "llm_calls",
        "tokens",
    ]

    rows: list[dict[str, object]] = []
    for entry in entries:
        target = str(entry["path"])
        for iteration in range(1, args.repeats + 1):
            print(f"\n=== Running {entry['name']} ({iteration}/{args.repeats}) ===", flush=True)
            orch = RunOrchestrator(target)
            result = orch.run()

            has_bug = bool(entry.get("has_bug", True))
            verified = 1 if (has_bug and result.status == "verified_fix") else 0
            false_reports = 1 if (not has_bug and result.status == "verified_fix") else 0

            row = {
                "repo": entry["name"],
                "language": result.language or entry.get("language", ""),
                "planted_bug": entry.get("planted_bug", ""),
                "outcome": result.status,
                "verified": verified,
                "false_reports": false_reports,
                "seconds": result.stats.seconds,
                "llm_calls": result.stats.llm_calls,
                "tokens": result.stats.tokens,
            }
            rows.append(row)
            print(f"-> {row}", flush=True)

    with RESULTS_CSV.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"\nWrote {len(rows)} row(s) to {RESULTS_CSV}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
