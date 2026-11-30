#!/usr/bin/env python3
"""Classify the failed jobs of a release run for a safe automatic retry.

Only jobs that never started are candidates: conclusion "cancelled", zero
steps, no runner assigned. The caller must additionally verify the check-run
annotation "The job was not acquired by Runner of type hosted"; the script
only names the candidates.

Output:
  first line "RETRY" or "BLOCK <reason>";
  on RETRY, one "JOB<TAB><check-run id><TAB><job name>" line per candidate.

A job that executed and failed is never retried automatically: repeating it
would hide a defect instead of fixing it.
"""
from __future__ import annotations

import json
import sys


def classify(jobs: list[dict]) -> tuple[list[str], list[dict]]:
    """Return (blocking reasons, retryable jobs) for one run's job list."""
    blocking: list[str] = []
    retryable: list[dict] = []
    for job in jobs:
        conclusion = job.get("conclusion")
        if conclusion in (None, "success", "skipped"):
            continue
        steps = len(job.get("steps") or [])
        runner = job.get("runner_id") or 0
        if conclusion == "cancelled" and steps == 0 and runner == 0:
            retryable.append(job)
        else:
            blocking.append(
                "%s: %s after %d steps (runner %s)" % (job.get("name") or "?", conclusion, steps, runner)
            )
    return blocking, retryable


def check_run_id(job: dict) -> str:
    url = str(job.get("check_run_url") or "")
    return url.rstrip("/").rsplit("/", 1)[-1]


def verdict(jobs: list[dict]) -> str:
    """One-line verdict used by the unit tests."""
    blocking, retryable = classify(jobs)
    if blocking:
        return "BLOCK " + "; ".join(blocking[:10])
    if retryable:
        return "RETRY " + ", ".join(job.get("name") or "?" for job in retryable[:10])
    return "BLOCK no failed jobs to classify"


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else "-"
    data = json.load(sys.stdin if path == "-" else open(path, encoding="utf-8"))
    jobs = data.get("jobs") or []
    blocking, retryable = classify(jobs)
    if blocking:
        print("BLOCK " + "; ".join(blocking[:10]))
        return 0
    if not retryable:
        print("BLOCK no failed jobs to classify")
        return 0
    print("RETRY")
    for job in retryable:
        print("JOB\t%s\t%s" % (check_run_id(job), job.get("name") or "?"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
