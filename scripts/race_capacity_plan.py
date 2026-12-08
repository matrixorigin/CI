"""Fail-closed planning for an isolated CS Race startup experiment.

This module performs no API calls or dispatches. A caller must hold an
exclusive admission lease across snapshot, dispatch and assignment; without
that externally supplied guarantee a capacity snapshot is not a reservation.
"""

import math


SITES = {"jed", "mty", "mnl2", "ruh"}
RACE_CPU_M = 7000
RACE_MEMORY_GIB = 14.0
MIN_WORK_FREE_GIB = 60.0
MAX_SNAPSHOT_AGE_SECONDS = 60


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def select(snapshot, *, now, lease_held, coverage_reserve=2):
    """Return one pinned pool or a reason to wait, never a shared fallback.

    `coverage_after` is independently calculated for the whole four-site
    snapshot after accounting for one Race runner on this exact node.
    Observations are intentionally supplied by the caller, not trusted from PR
    inputs. The holder must keep its lease until the runner is assigned or a
    dispatched worker is conclusively terminated.
    """
    if lease_held is not True:
        return {"action": "wait", "reason": "admission_lease_required"}
    if not isinstance(coverage_reserve, int) or isinstance(coverage_reserve, bool) or coverage_reserve < 0:
        raise ValueError("invalid coverage reserve")
    if not isinstance(snapshot, dict) or not _number(now) or not _number(snapshot.get("captured_at")):
        return {"action": "wait", "reason": "invalid_snapshot"}
    age = now - snapshot["captured_at"]
    if age < 0 or age > MAX_SNAPSHOT_AGE_SECONDS:
        return {"action": "wait", "reason": "stale_snapshot"}
    if snapshot.get("complete") is not True or not isinstance(snapshot.get("candidates"), list):
        return {"action": "wait", "reason": "incomplete_snapshot"}
    choices = []
    for row in snapshot["candidates"]:
        if not isinstance(row, dict) or row.get("site") not in SITES:
            continue
        site = row["site"]
        if row.get("pool") != f"cs-{site}-nc-n0-v1":
            continue
        if row.get("verified") is not True:
            continue
        fields = ("free_cpu_m", "free_memory_gib", "work_free_gib", "pool_remaining", "coverage_after")
        if not all(_number(row.get(field)) for field in fields):
            continue
        if (row["free_cpu_m"] < RACE_CPU_M or row["free_memory_gib"] < RACE_MEMORY_GIB
                or row["work_free_gib"] < MIN_WORK_FREE_GIB or row["pool_remaining"] < 1
                or row["coverage_after"] < coverage_reserve):
            continue
        choices.append(row)
    if not choices:
        return {"action": "wait", "reason": "no_safe_candidate"}
    choice = min(choices, key=lambda r: (-r["coverage_after"], -r["free_cpu_m"], r["site"]))
    return {"action": "dispatch", "pool": choice["pool"], "site": choice["site"]}
