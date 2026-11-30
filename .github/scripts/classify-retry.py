#!/usr/bin/env python3
"""Classify the failed jobs of a release run for a safe automatic retry.

Prints exactly one verdict line:
  RETRY <names>  - every failed job is a proven pre-runner capacity
                   cancellation (conclusion cancelled, zero steps, no runner);
  BLOCK <reason> - anything else, including a real test or build failure.

A job that ran and failed is never retried automatically: repeating it would
hide a defect instead of fixing it.
"""
from __future__ import annotations

import json
import sys


def verdict(jobs: list[dict]) -> str:
    blocking: list[str] = []
    retryable: list[str] = []
    for job in jobs:
        conclusion = job.get("conclusion")
        if conclusion in (None, "success", "skipped"):
            continue
        steps = len(job.get("steps") or [])
        runner = job.get("runner_id") or 0
        if conclusion == "cancelled" and steps == 0 and runner == 0:
            retryable.append(job.get("name") or "?")
        else:
            blocking.append(
                "%s: %s after %d steps (runner %s)" % (job.get("name") or "?", conclusion, steps, runner)
            )
    if blocking:
        return "BLOCK " + "; ".join(blocking[:10])
    if retryable:
        return "RETRY " + ", ".join(retryable[:10])
    return "BLOCK no failed jobs to classify"


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else "-"
    data = json.load(sys.stdin if path == "-" else open(path, encoding="utf-8"))
    print(verdict(data.get("jobs") or []))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
