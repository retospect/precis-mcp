"""Green evidence from check.yml, shared by the host ship waiter and release worker.

Keep this module stdlib-only so the host can read the checkout's gate rule
under the waiter's no-project interpreter.
"""

from __future__ import annotations

import re
from typing import Any

OK_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
_GATE_LEG = re.compile(r"gate-fast \((\S+), (\d+)\)")
_SOAK_LEG = re.compile(r"soak \(\S+, \d+\)")


def is_soak_job(name: str) -> bool:
    """Include the rollup when excluding soak jobs from a blocking verdict."""
    return name == "verdict-soak" or _SOAK_LEG.fullmatch(name) is not None


def run_succeeded(run: dict[str, Any]) -> bool:
    """The workflow's own green verdict, including runs without a soak."""
    return run.get("status") == "completed" and run.get("conclusion") == "success"


def gate_legs_green(jobs: list[dict[str, Any]]) -> bool:
    """A non-skipped soak shard proves GitHub expanded and passed gate-fast.

    Check the visible evidence as well. A contiguous prefix of the matrix
    alone cannot distinguish the final shard from a shard still to appear.
    """
    named = [(str(job.get("name") or ""), job) for job in jobs]
    if not any(
        _SOAK_LEG.fullmatch(name) and job.get("conclusion") != "skipped"
        for name, job in named
    ):
        return False
    names = [name for name, _ in named]
    if names.count("plan") != 1 or names.count("lint") != 1:
        return False
    shards: dict[str, list[int]] = {}
    for name, job in named:
        if is_soak_job(name):
            continue
        if job.get("status") != "completed":
            return False
        conclusion = job.get("conclusion")
        leg = _GATE_LEG.fullmatch(name)
        if leg or name in ("plan", "lint"):
            if conclusion != "success":
                return False
        elif conclusion not in OK_CONCLUSIONS:
            return False
        if leg:
            shards.setdefault(leg.group(1), []).append(int(leg.group(2)))
    return bool(shards) and all(
        sorted(legs) == list(range(1, len(legs) + 1)) for legs in shards.values()
    )
