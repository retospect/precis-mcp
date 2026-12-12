"""Runtime environment-immutability guard for pytest sessions (gr8889115).

Inside the gate container, ``/opt/venv`` is writable; any test or transitive
child process that invokes ``uv run`` without ``UV_NO_SYNC=1`` can sync the
environment against ``uv.lock`` mid-suite under live xdist workers.

This module records a fingerprint of the running interpreter's environment at
session start — every installed distribution ``(name, version)`` from
``importlib.metadata.distributions()`` plus the ``st_mtime_ns`` of
``Path(sys.prefix) / "pyvenv.cfg"`` — and compares it at session end in every
xdist worker, the xdist controller, and serial runs. Any difference fails the
session and prints every changed distribution and marker-file change.

This module intentionally does not read ``os.environ`` or honour any opt-out
switch; ``tests/test_uv_no_sync_ratchet.py`` enforces that invariant.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest


@dataclass(frozen=True)
class EnvironmentFingerprint:
    """Snapshot of installed distributions and ``pyvenv.cfg`` mtime."""

    distributions: tuple[tuple[str, str], ...]
    pyvenv_cfg_path: Path
    pyvenv_cfg_mtime_ns: int | None


_BASELINE_KEY = pytest.StashKey[EnvironmentFingerprint]()
_DRIFT_KEY = pytest.StashKey[list[tuple[str, list[str]]]]()
_WORKER_DRIFT_FIELD = "precis_env_drift"


def capture_environment_fingerprint(
    *,
    distributions: Iterable[Any] | None = None,
    prefix: str | os.PathLike[str] | None = None,
) -> EnvironmentFingerprint:
    """Capture ``(name, version)`` of every installed dist plus ``pyvenv.cfg`` mtime.

    Looks up ``importlib.metadata.distributions`` and ``sys.prefix`` dynamically
    at call time so tests can inject fake environments without mutating the real
    interpreter's venv.
    """
    importlib.invalidate_caches()
    raw_dists = (
        importlib.metadata.distributions() if distributions is None else distributions
    )
    pairs: list[tuple[str, str]] = []
    for dist in raw_dists:
        name = getattr(dist, "name", None)
        if not name:
            meta = getattr(dist, "metadata", None)
            if meta is not None and "Name" in meta:
                name = meta["Name"]
        version = getattr(dist, "version", None)
        pairs.append((str(name or "<unknown>"), str(version or "<unknown>")))
    pairs.sort(key=lambda item: (item[0].lower(), item[0], item[1]))

    cfg_path = Path(sys.prefix if prefix is None else prefix) / "pyvenv.cfg"
    try:
        mtime_ns: int | None = cfg_path.stat().st_mtime_ns
    except OSError:
        mtime_ns = None
    return EnvironmentFingerprint(
        distributions=tuple(pairs),
        pyvenv_cfg_path=cfg_path,
        pyvenv_cfg_mtime_ns=mtime_ns,
    )


def diff_fingerprints(
    before: EnvironmentFingerprint,
    after: EnvironmentFingerprint,
) -> list[str]:
    """Return human-readable lines describing every difference between snapshots."""
    changes: list[str] = []
    before_by_key: dict[str, list[tuple[str, str]]] = {}
    for name, version in before.distributions:
        before_by_key.setdefault(name.lower(), []).append((name, version))
    after_by_key: dict[str, list[tuple[str, str]]] = {}
    for name, version in after.distributions:
        after_by_key.setdefault(name.lower(), []).append((name, version))

    for key in sorted(before_by_key.keys() | after_by_key.keys()):
        b_items = before_by_key.get(key, [])
        a_items = after_by_key.get(key, [])
        if b_items == a_items:
            continue
        if not b_items:
            for name, version in a_items:
                changes.append(f"+{name} {version}")
        elif not a_items:
            for name, version in b_items:
                changes.append(f"-{name} {version}")
        elif len(b_items) == 1 and len(a_items) == 1:
            b_name, b_ver = b_items[0]
            a_name, a_ver = a_items[0]
            if b_ver != a_ver:
                changes.append(f"{a_name} {b_ver} -> {a_ver}")
            else:
                changes.append(f"{b_name} {b_ver} -> {a_name} {a_ver}")
        else:
            b_counts = Counter(b_items)
            a_counts = Counter(a_items)
            removed = sorted((b_counts - a_counts).elements())
            added = sorted((a_counts - b_counts).elements())
            if len(removed) == 1 and len(added) == 1:
                changes.append(f"{added[0][0]} {removed[0][1]} -> {added[0][1]}")
            else:
                for name, version in removed:
                    changes.append(f"-{name} {version}")
                for name, version in added:
                    changes.append(f"+{name} {version}")

    if before.pyvenv_cfg_mtime_ns != after.pyvenv_cfg_mtime_ns:
        b_str = (
            "missing"
            if before.pyvenv_cfg_mtime_ns is None
            else str(before.pyvenv_cfg_mtime_ns)
        )
        a_str = (
            "missing"
            if after.pyvenv_cfg_mtime_ns is None
            else str(after.pyvenv_cfg_mtime_ns)
        )
        changes.append(f"pyvenv.cfg mtime changed ({b_str} -> {a_str})")

    return changes


def _process_label(config: pytest.Config) -> str:
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        return str(workerinput.get("workerid", "worker"))
    pluginmanager = getattr(config, "pluginmanager", None)
    if pluginmanager is not None and pluginmanager.get_plugin("dsession") is not None:
        return "controller"
    return "main"


def record_session_start(session: pytest.Session) -> None:
    """Capture the session-start environment fingerprint in ``config.stash``."""
    stash = getattr(session.config, "stash", None)
    if stash is None:
        return
    stash[_BASELINE_KEY] = capture_environment_fingerprint()


def collect_worker_drift(node: Any) -> None:
    """Collect any environment drift reported by a finishing xdist worker."""
    workeroutput = getattr(node, "workeroutput", None)
    if not isinstance(workeroutput, dict):
        return
    drift = workeroutput.get(_WORKER_DRIFT_FIELD)
    if not drift:
        return
    config = getattr(node, "config", None)
    stash = getattr(config, "stash", None)
    if stash is None:
        return
    gateway = getattr(node, "gateway", None)
    worker_id = str(getattr(gateway, "id", "worker"))
    entries = stash.setdefault(_DRIFT_KEY, [])
    entries.append((worker_id, [str(line) for line in drift]))


def format_drift_summary(drifts: Sequence[tuple[str, Sequence[str]]]) -> str:
    """One-line summary for ``session.shouldfail`` listing every distinct change."""
    seen: list[str] = []
    for _owner, lines in drifts:
        for line in lines:
            if line not in seen:
                seen.append(line)
    return f"environment mutated during test session (gr8889115): {'; '.join(seen)}"


def _mark_session_failed(
    session: pytest.Session,
    drifts: Sequence[tuple[str, Sequence[str]]],
) -> None:
    exitstatus = getattr(session, "exitstatus", None)
    if exitstatus in (
        None,
        0,
        pytest.ExitCode.OK,
        pytest.ExitCode.NO_TESTS_COLLECTED,
    ):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    if not getattr(session, "shouldfail", False):
        session.shouldfail = format_drift_summary(drifts)


def verify_session_end(session: pytest.Session) -> list[tuple[str, list[str]]]:
    """Compare current environment against the start fingerprint and fail on drift.

    Runs in every xdist worker (sending diffs back in ``config.workeroutput``),
    in the xdist controller (combining worker diffs with its own check), and in
    serial runs. Returns every ``(owner, changes)`` entry detected.
    """
    config = session.config
    stash = getattr(config, "stash", None)
    if stash is None:
        return []

    own_diffs: list[str] = []
    baseline = stash.get(_BASELINE_KEY, None)
    if baseline is not None:
        current = capture_environment_fingerprint()
        own_diffs = diff_fingerprints(baseline, current)

    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        if own_diffs:
            workeroutput = getattr(config, "workeroutput", None)
            if isinstance(workeroutput, dict):
                workeroutput[_WORKER_DRIFT_FIELD] = own_diffs
            owner = _process_label(config)
            _mark_session_failed(session, [(owner, own_diffs)])
            return [(owner, own_diffs)]
        return []

    drifts: list[tuple[str, list[str]]] = list(stash.get(_DRIFT_KEY, ()))
    if own_diffs:
        drifts.append((_process_label(config), own_diffs))
    if drifts:
        stash[_DRIFT_KEY] = drifts
        _mark_session_failed(session, drifts)
    return drifts


def report_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    """Print every detected environment mutation in the terminal summary."""
    stash = getattr(config, "stash", None)
    if stash is None:
        return
    drifts = stash.get(_DRIFT_KEY, None)
    if not drifts:
        return
    terminalreporter.write_sep(
        "=", "environment mutated during test session (gr8889115)"
    )
    for owner, changes in drifts:
        terminalreporter.write_line(f"  [{owner}]")
        for change in changes:
            terminalreporter.write_line(f"    {change}")
