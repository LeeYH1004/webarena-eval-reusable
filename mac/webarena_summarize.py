#!/usr/bin/env python3
"""Summarize WebArena controller JSONL result files."""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path


def main(paths: list[str]) -> int:
    if not paths:
        print("Usage: python3 webarena_summarize.py webarena_results/*.jsonl", file=sys.stderr)
        return 2

    groups: dict[tuple[str, str, str, str], list[dict]] = defaultdict(list)
    for name in paths:
        path = Path(name)
        if not path.exists():
            print(f"Skip missing file: {path}", file=sys.stderr)
            continue
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                print(f"Skip malformed row: {path}:{line_number}", file=sys.stderr)
                continue
            key = (row.get("run_id", ""), row.get("model", ""), row.get("tier", ""), str(row.get("step_limit", "")))
            groups[key].append(row)

    print("run_id | model | tier | steps | unique_tasks | scored | score=1 | avg_score | infra_errors")
    for key in sorted(groups):
        attempts = groups[key]
        latest: dict[str, dict] = {}
        for row in attempts:
            task = str(row.get("task_key", row.get("task_id", "unknown")))
            current = latest.get(task)
            order = (int(row.get("attempt", 0)), str(row.get("timestamp", "")))
            current_order = (-1, "") if current is None else (int(current.get("attempt", 0)), str(current.get("timestamp", "")))
            if current is None or order >= current_order:
                latest[task] = row

        scored = [row for row in latest.values() if row.get("score") is not None]
        scores = [float(row["score"]) for row in scored]
        exact = sum(score >= 1.0 for score in scores)
        errors = sum(not row.get("completed", False) for row in latest.values())
        avg = sum(scores) / len(scores) if scores else 0.0
        print(
            f"{key[0]} | {key[1]} | {key[2]} | {key[3]} | {len(latest)} | {len(scored)} | "
            f"{exact} | {avg:.3f} | {errors}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
