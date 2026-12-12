#!/usr/bin/env -S uv run python
"""Write ``.coverage.precis.json`` and combine sharded nightly coverage DBs.

``scripts/test --coverage`` and check.yml's nightly ``coverage-db-shard``
jobs run pytest with ``--cov-context=test`` so ``.coverage`` records which
lines each test node id executed. The DB itself stores neither file-content
hashes nor run-completeness metadata. This module closes both gaps:

* **Byte fingerprint** — reads the DB's ``file`` table (stdlib sqlite3),
  sha256s each measured path's current bytes, and writes
  ``.coverage.precis.json`` next to the DB.
* **Completeness vs partial** — a coverage DB is ``complete: true``
  (``partial: false``) ONLY when a private JSON outcome receipt emitted by
  ``tests/conftest.py::_CoverageOutcomePlugin`` proves every collected test
  across every expected shard ran to a terminal outcome. All-green is NOT
  required: tests that failed or errored (in ``setup``, ``call``, or
  ``teardown``) are recorded directly by ``report.nodeid`` in ``failed_tests``
  so the selector treats EXACTLY those tests as UNKNOWN (static rules decide
  for them — a failed test's coverage is not evidence). ``partial: true``
  (``complete: false``) is written whenever a receipt is absent or the run did
  not reach the end (timeout, cancel, xdist worker crash, collection error,
  interrupted/maxfail, missing shard, or unknown failures).
* **Atomic local publish** (``--publish-dir``) — writes the manifest beside
  the invocation-private DB, then moves that staging directory into an
  immutable ``.coverage.runs/run-...`` snapshot and flips ``.coverage.current``
  in ONE ``os.replace`` so concurrent ``--fast --coverage`` runs can never
  certify each other's DBs or leave a mixed DB/manifest pair.
* **Shard combine** (``--combine``) — merges per-shard ``.coverage.shard-K``
  SQLite DBs via ``coverage.Coverage.combine(keep=True)`` (preserving all
  per-test contexts), aggregates ``failed_tests`` across all shards' outcome
  receipts, writes the manifest, and emits a GitHub Job Summary table naming
  every shard's outcome and any failing test ids.

Usage:
  coverage_manifest.py [db-path] [--outcome RECEIPT] [--suite-outcome OUTCOME]
      [--pytest-exit RC] [--publish-dir DIR]
  coverage_manifest.py --write-shard-meta --shard K --total-shards N ...
  coverage_manifest.py --combine DIR --expected-shards N --out .coverage ...
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MANIFEST_VERSION = 1
OUTCOME_VERSION = 1

#: Keep the newest N immutable run directories under ``.coverage.runs/`` so an
#: in-flight reader pinned to the prior ``.coverage.current`` target finishes
#: cleanly.
_KEEP_RUN_DIRS = 2

#: Pytest-cov dynamic context phase suffixes (``<nodeid>|setup|run|teardown``).
_COV_PHASES = frozenset({"setup", "run", "teardown"})

#: Maximum failed test node ids printed inline in the job summary before
#: truncating with a ``+N more`` line.
_SUMMARY_FAILED_CAP = 50


def _context_nodeid(ctx: str) -> str:
    """Strip pytest-cov's trailing ``|setup``/``|run``/``|teardown`` phase suffix.

    Pytest node ids can legitimately contain ``|`` inside parametrized values,
    so splitting on the first ``|`` truncates valid node ids.
    """
    head, sep, tail = ctx.rpartition("|")
    if sep and tail in _COV_PHASES:
        return head
    return ctx


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


@dataclass(slots=True)
class OutcomeReceipt:
    """Parsed summary of one ``_CoverageOutcomePlugin`` JSON receipt."""

    valid: bool
    collected: int | None = None
    reported: int | None = None
    collection_errors: int | None = None
    worker_crashes: int | None = None
    interrupted: bool = False
    failed_tests: list[str] = field(default_factory=list)
    abort_reasons: list[str] = field(default_factory=list)


def is_complete_manifest(raw: object) -> bool:
    """True iff a decoded ``.coverage.precis.json`` explicitly declares a
    complete, non-partial coverage DB."""
    return (
        isinstance(raw, dict)
        and raw.get("complete") is True
        and raw.get("partial") is False
    )


def _nonneg_int(raw: dict[str, Any], key: str) -> int | None:
    val = raw.get(key)
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        return None
    return val


def inspect_outcome(path: Path | None) -> OutcomeReceipt:
    """Parse one private JSON outcome receipt emitted by ``tests/conftest.py``.

    Completeness and exact failing test node ids come straight from pytest
    reports recorded by ``_CoverageOutcomePlugin`` — never parsed from JUnit
    display names (which can be rewritten by ``--junit-prefix`` or classname
    heuristics).
    """
    if path is None or not path.is_file():
        return OutcomeReceipt(
            valid=False, abort_reasons=["outcome receipt missing or unreadable"]
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return OutcomeReceipt(
            valid=False, abort_reasons=["outcome receipt missing or unreadable"]
        )
    if not isinstance(raw, dict):
        return OutcomeReceipt(
            valid=False, abort_reasons=["outcome receipt malformed (expected object)"]
        )
    if raw.get("version") != OUTCOME_VERSION:
        return OutcomeReceipt(
            valid=False,
            abort_reasons=[
                f"unsupported outcome receipt version: {raw.get('version')!r}"
            ],
        )

    collected = _nonneg_int(raw, "collected")
    reported = _nonneg_int(raw, "reported")
    collection_errors = _nonneg_int(raw, "collection_errors")
    worker_crashes = _nonneg_int(raw, "worker_crashes")
    interrupted_raw = raw.get("interrupted")
    failed_raw = raw.get("failed_tests")

    if (
        collected is None
        or reported is None
        or collection_errors is None
        or worker_crashes is None
        or not isinstance(interrupted_raw, bool)
        or not isinstance(failed_raw, list)
        or any(not isinstance(item, str) or not item for item in failed_raw)
    ):
        return OutcomeReceipt(
            valid=False,
            abort_reasons=["outcome receipt missing or malformed structured fields"],
        )

    abort_reasons: list[str] = []
    if collected <= 0:
        abort_reasons.append("0 tests collected")
    elif reported < collected:
        abort_reasons.append(
            f"early stop: only {reported}/{collected} collected tests reached an outcome"
        )
    if collection_errors > 0:
        abort_reasons.append(
            f"{collection_errors} collection error(s) (not all tests collected)"
        )
    if worker_crashes > 0:
        abort_reasons.append(
            f"xdist worker crashed ({worker_crashes} crashed worker(s))"
        )
    if interrupted_raw:
        abort_reasons.append("pytest session stopped early (interrupted/maxfail)")

    return OutcomeReceipt(
        valid=True,
        collected=collected,
        reported=reported,
        collection_errors=collection_errors,
        worker_crashes=worker_crashes,
        interrupted=interrupted_raw,
        failed_tests=sorted(set(failed_raw)),
        abort_reasons=abort_reasons,
    )


def _db_is_readable(path: Path) -> bool:
    """True when ``path`` is an existing, non-empty readable coverage SQLite DB."""
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            con.execute("SELECT 1 FROM file LIMIT 1").fetchall()
            con.execute("SELECT 1 FROM context LIMIT 1").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return True


def evaluate_run_completeness(
    *,
    suite_outcome: str | None,
    pytest_exit: int | None,
    outcome: Path | None,
) -> tuple[bool, list[str], str | None, OutcomeReceipt | None]:
    """Decide ``(complete, failed_tests, partial_reason, receipt)`` for one run.

    A run is COMPLETE iff a valid completion receipt proves every collected
    test ran to a terminal outcome:
    - ``suite_outcome`` (when given) is ``success`` or ``failure``;
    - ``pytest_exit`` (when given) is ``0`` or ``1``;
    - ``outcome`` is supplied, parses cleanly, ran >0 tests with
      ``reported >= collected``, and recorded zero collection errors, zero
      worker crashes, and ``interrupted: false``;
    - on a failure outcome (``pytest_exit == 1`` or ``suite_outcome == 'failure'``),
      at least one failing test node id is recorded.
    """
    reasons: list[str] = []
    if suite_outcome is not None and suite_outcome not in ("success", "failure"):
        reasons.append(f"suite did not reach the end (outcome={suite_outcome})")
    if pytest_exit is not None and pytest_exit not in (0, 1):
        reasons.append(f"pytest exited {pytest_exit} (not 0/1)")

    receipt: OutcomeReceipt | None = None
    if outcome is None:
        reasons.append(
            "missing completion outcome receipt (cannot certify run completeness)"
        )
    else:
        receipt = inspect_outcome(outcome)
        if not receipt.valid or receipt.abort_reasons:
            reasons.extend(receipt.abort_reasons)
        elif (
            pytest_exit == 1 or suite_outcome == "failure"
        ) and not receipt.failed_tests:
            reasons.append(
                "non-zero test outcome without any recorded failed test node id"
            )

    failed_tests = receipt.failed_tests if receipt is not None else []
    complete = not reasons
    partial_reason = "; ".join(dict.fromkeys(reasons)) if reasons else None
    return complete, failed_tests, partial_reason, receipt


def write_manifest(
    db_path: Path,
    root: Path,
    *,
    suite_outcome: str | None = None,
    pytest_exit: int | None = None,
    outcome: Path | None = None,
    complete: bool | None = None,
    failed_tests: list[str] | None = None,
    partial_reason: str | None = None,
    shards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Hash every file recorded in ``db_path`` under ``root``; write JSON."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = [r[0] for r in con.execute("SELECT path FROM file")]
        contexts = sum(
            1
            for (c,) in con.execute("SELECT context FROM context")
            if _context_nodeid(c)
        )
    finally:
        con.close()

    db_sha256 = _sha256_file(db_path)

    files: dict[str, str] = {}
    for rel in rows:
        path = Path(rel)
        if not path.is_absolute():
            path = root / path
        try:
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue  # file deleted since the run — recorded as missing

    if complete is None:
        is_complete, eval_failed, eval_reason, _ = evaluate_run_completeness(
            suite_outcome=suite_outcome,
            pytest_exit=pytest_exit,
            outcome=outcome,
        )
        if failed_tests is None:
            failed_tests = eval_failed
        if partial_reason is None:
            partial_reason = eval_reason
    else:
        is_complete = bool(complete)
        if failed_tests is None:
            failed_tests = []

    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "db_sha256": db_sha256,
        "contexts": contexts,
        "files": files,
        "complete": is_complete,
        "partial": not is_complete,
        "failed_tests": sorted(set(failed_tests)),
    }
    if not is_complete and partial_reason:
        manifest["partial_reason"] = partial_reason
    if shards is not None:
        manifest["shards"] = shards

    out = db_path.parent / ".coverage.precis.json"
    payload = json.dumps(manifest, indent=1, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=out.parent, prefix=".coverage.precis.tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, out)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return manifest


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def publish_snapshot(
    target_dir: Path,
    staged_dir: Path,
    *,
    runs_dir_name: str = ".coverage.runs",
    current_link_name: str = ".coverage.current",
    run_label: str = "local",
    keep_run_dirs: int = _KEEP_RUN_DIRS,
) -> Path:
    """Publish a staged ``(.coverage, .coverage.precis.json)`` directory as ONE
    immutable unit via a single atomic ``os.replace`` on ``current_link_name``.
    """
    runs_dir = target_dir / runs_dir_name
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_dir = runs_dir / f"run-{run_label}-{uuid.uuid4().hex[:8]}"
    staged_dir.rename(run_dir)

    tmp_link = (
        target_dir
        / f".{current_link_name.lstrip('.')}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    )
    os.symlink(f"{runs_dir_name}/{run_dir.name}", tmp_link)
    try:
        os.replace(tmp_link, target_dir / current_link_name)
    except BaseException:
        tmp_link.unlink(missing_ok=True)
        raise

    for name in (".coverage", ".coverage.precis.json"):
        link = target_dir / name
        want = f"{current_link_name}/{name}"
        try:
            if link.is_symlink() and os.readlink(link) == want:
                continue
        except OSError:
            pass
        tmp_compat = (
            target_dir / f".{name.lstrip('.')}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        )
        os.symlink(want, tmp_compat)
        try:
            os.replace(tmp_compat, link)
        except BaseException:
            tmp_compat.unlink(missing_ok=True)
            raise

    keep_names = {run_dir.name}
    try:
        cur_resolved = (target_dir / current_link_name).resolve()
        if cur_resolved.parent == runs_dir.resolve():
            keep_names.add(cur_resolved.name)
    except OSError:
        pass
    try:
        existing = [
            p
            for p in runs_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name not in keep_names
        ]
        existing.sort(key=_safe_mtime, reverse=True)
    except OSError:
        existing = []
    for stale in existing[max(0, keep_run_dirs - len(keep_names)) :]:
        shutil.rmtree(stale, ignore_errors=True)
    return run_dir


def write_shard_meta(
    *,
    shard: int,
    total_shards: int,
    suite_outcome: str,
    exit_file: Path | None,
    coverage_file: Path | None,
    outcome: Path | None,
    root: Path,
    out_path: Path,
) -> dict[str, Any]:
    """Write a per-shard JSON receipt consumed by ``combine_shards``."""
    _ = root  # kept for call-site clarity; receipt already carries canonical node ids
    pytest_exit: int | None = None
    if exit_file is not None and exit_file.is_file():
        raw = exit_file.read_text(encoding="utf-8").strip()
        if raw.lstrip("-").isdigit():
            pytest_exit = int(raw)

    has_cov = (
        suite_outcome in ("success", "failure")
        and coverage_file is not None
        and _db_is_readable(coverage_file)
    )
    complete, failed_tests, reason, receipt = evaluate_run_completeness(
        suite_outcome=suite_outcome,
        pytest_exit=pytest_exit,
        outcome=outcome,
    )
    reasons: list[str] = [reason] if reason else []
    if suite_outcome in ("success", "failure") and not has_cov:
        reasons.append("coverage DB missing or unreadable")
    if suite_outcome in ("success", "failure") and pytest_exit is None:
        reasons.append("pytest exit code missing (step aborted before exit)")
    if reasons:
        complete = False
        reason = "; ".join(dict.fromkeys(reasons))

    meta: dict[str, Any] = {
        "shard": shard,
        "total_shards": total_shards,
        "suite_outcome": suite_outcome,
        "pytest_exit": pytest_exit,
        "has_coverage": has_cov,
        "has_outcome": bool(receipt and receipt.valid),
        "collected": receipt.collected if receipt else None,
        "reported": receipt.reported if receipt else None,
        "collection_errors": receipt.collection_errors if receipt else None,
        "worker_crashes": receipt.worker_crashes if receipt else None,
        "interrupted": bool(receipt.interrupted) if receipt else False,
        "failed_tests": failed_tests,
        "complete": complete,
        "incomplete_reason": reason,
    }
    out_path.write_text(
        json.dumps(meta, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    return meta


def _find_shard_file(shard_dir: Path, shard: int, filename: str) -> Path | None:
    """Locate a shard artifact file in either flat or ``coverage-db-shard-K/`` layout."""
    for cand in (
        shard_dir / f"coverage-db-shard-{shard}" / filename,
        shard_dir / filename,
    ):
        if cand.is_file():
            return cand
    return None


def _combine_coverage_files(cov_files: list[Path], out_db: Path, root: Path) -> None:
    """Merge per-shard ``.coverage`` DBs while preserving per-test contexts."""
    import coverage  # lazy: host `scripts/test --coverage` runs stdlib-only

    if out_db.exists():
        out_db.unlink()
    cfg = root / "pyproject.toml"
    cov = coverage.Coverage(
        data_file=str(out_db),
        config_file=str(cfg) if cfg.is_file() else False,
    )
    cov.combine(data_paths=[str(p) for p in cov_files], keep=True)
    cov.save()


def render_summary(
    *,
    expected_shards: int,
    shard_records: list[dict[str, Any]],
    complete: bool,
    failed_tests: list[str],
    has_db: bool,
    artifact_name: str | None,
) -> str:
    """Markdown summary for ``$GITHUB_STEP_SUMMARY`` and logs."""
    done = [s["shard"] for s in shard_records if s["complete"]]
    if complete and not failed_tests:
        verdict = (
            f"COMPLETE ({len(done)}/{expected_shards} shards finished, 0 failed tests)"
        )
    elif complete:
        verdict = (
            f"COMPLETE with test failures ({len(done)}/{expected_shards} shards finished, "
            f"{len(failed_tests)} failed/errored test(s) recorded as unknown)"
        )
    else:
        verdict = (
            f"PARTIAL ({len(done)}/{expected_shards} shards complete — "
            "NOT usable as precis-coverage-db)"
        )

    lines = [
        f"## Nightly Coverage DB: {verdict}",
        "",
    ]
    if has_db and artifact_name:
        lines.append(
            f"- Artifact: `{artifact_name}` (`complete={str(complete).lower()}`, `partial={str(not complete).lower()}`)"
        )
    else:
        lines.append("- Artifact: none (no readable shard coverage DBs)")
    lines.extend(
        [
            "",
            "| Shard | Complete | Outcome | Exit | Tests | Failed/Errored | Notes |",
            "| ---: | :--- | :--- | ---: | ---: | ---: | :--- |",
        ]
    )
    for rec in shard_records:
        status = "yes" if rec["complete"] else "NO"
        outcome = rec.get("suite_outcome") or "missing"
        exit_str = "-" if rec.get("pytest_exit") is None else str(rec["pytest_exit"])
        n_tests = rec.get("reported")
        if n_tests is None:
            n_tests = 0
        n_bad = len(rec.get("failed_tests") or [])
        note = rec.get("incomplete_reason") or (
            f"{n_bad} failed/errored test(s)" if n_bad else "ok"
        )
        lines.append(
            f"| {rec['shard']} | {status} | {outcome} | {exit_str} | "
            f"{n_tests} | {n_bad} | {note} |"
        )

    if failed_tests:
        lines.extend(
            [
                "",
                f"### Failed / errored tests treated as unknown ({len(failed_tests)})",
                "",
            ]
        )
        for nid in failed_tests[:_SUMMARY_FAILED_CAP]:
            lines.append(f"- `{nid}`")
        if len(failed_tests) > _SUMMARY_FAILED_CAP:
            lines.append(f"- *(+{len(failed_tests) - _SUMMARY_FAILED_CAP} more)*")
    return "\n".join(lines) + "\n"


def combine_shards(
    shard_dir: Path,
    *,
    expected_shards: int,
    out_db: Path,
    root: Path,
    summary_path: Path | None = None,
    github_output: Path | None = None,
) -> dict[str, Any]:
    """Combine per-shard coverage DBs, write manifest, and emit summary."""
    shard_records: list[dict[str, Any]] = []
    cov_files: list[Path] = []

    for k in range(1, expected_shards + 1):
        meta_path = _find_shard_file(shard_dir, k, f"shard-status-{k}.json")
        cov_path = _find_shard_file(shard_dir, k, f".coverage.shard-{k}")
        outcome_path = _find_shard_file(shard_dir, k, f"coverage-outcome-{k}.json")

        rec: dict[str, Any]
        if meta_path is not None:
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                rec = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                rec = {}
        else:
            rec = {}

        if not rec:
            dl_err_path = _find_shard_file(shard_dir, k, f"download-error-{k}.txt")
            dl_err = ""
            if dl_err_path is not None:
                try:
                    raw_err = dl_err_path.read_text(encoding="utf-8").strip()
                except OSError:
                    raw_err = ""
                if raw_err:
                    dl_err = re.sub(r"\s+", " ", raw_err).replace("|", "/")[:200]
            if dl_err and "no valid artifacts found" in dl_err.lower():
                missing_outcome = "missing"
                missing_reason = f"shard artifact not uploaded ({dl_err})"
            elif dl_err:
                missing_outcome = "download-failed"
                missing_reason = f"artifact download failed ({dl_err})"
            else:
                missing_outcome = "missing"
                missing_reason = "shard artifact missing (did not run or upload)"
            rec = {
                "shard": k,
                "total_shards": expected_shards,
                "suite_outcome": missing_outcome,
                "pytest_exit": None,
                "has_coverage": False,
                "has_outcome": False,
                "collected": None,
                "reported": 0,
                "failed_tests": [],
                "complete": False,
                "incomplete_reason": missing_reason,
            }
        else:
            rec["shard"] = k
            reasons: list[str] = (
                [str(rec["incomplete_reason"])] if rec.get("incomplete_reason") else []
            )
            # Re-verify outcome receipt if downloaded alongside the shard status.
            if outcome_path is not None:
                receipt = inspect_outcome(outcome_path)
                rec["has_outcome"] = receipt.valid
                rec["collected"] = receipt.collected
                rec["reported"] = receipt.reported
                rec["collection_errors"] = receipt.collection_errors
                rec["worker_crashes"] = receipt.worker_crashes
                rec["interrupted"] = receipt.interrupted
                if receipt.failed_tests:
                    rec["failed_tests"] = sorted(
                        set(rec.get("failed_tests") or []) | set(receipt.failed_tests)
                    )
                if receipt.abort_reasons:
                    reasons.extend(receipt.abort_reasons)
                elif (
                    rec.get("pytest_exit") == 1 or rec.get("suite_outcome") == "failure"
                ) and not (rec.get("failed_tests") or []):
                    reasons.append(
                        "non-zero test outcome without any recorded failed test node id"
                    )
            elif rec.get("suite_outcome") in ("success", "failure"):
                reasons.append("outcome receipt missing from shard artifact")

            # Verify downloaded coverage DB is present and readable.
            cov_ok = (
                rec.get("suite_outcome") in ("success", "failure")
                and cov_path is not None
                and _db_is_readable(cov_path)
            )
            rec["has_coverage"] = cov_ok
            if not cov_ok:
                reasons.append("coverage DB missing or unreadable in shard artifact")
            if rec.get("pytest_exit") not in (0, 1):
                reasons.append(f"pytest exited {rec.get('pytest_exit')} (not 0/1)")

            if reasons:
                rec["complete"] = False
                rec["incomplete_reason"] = "; ".join(dict.fromkeys(reasons))
            else:
                rec["complete"] = bool(rec.get("complete"))

            if cov_ok and cov_path is not None:
                cov_files.append(cov_path)

        shard_records.append(rec)

    completed_shards = [s["shard"] for s in shard_records if s["complete"]]
    incomplete_shards = [s["shard"] for s in shard_records if not s["complete"]]
    all_complete = len(completed_shards) == expected_shards and not incomplete_shards
    failed_tests = sorted(
        {nid for s in shard_records for nid in (s.get("failed_tests") or [])}
    )
    any_shard_red = (
        not all_complete
        or bool(failed_tests)
        or any(
            s.get("suite_outcome") != "success" or s.get("pytest_exit") != 0
            for s in shard_records
        )
    )
    partial_reasons = [
        f"shard {s['shard']}: {s.get('incomplete_reason') or 'incomplete'}"
        for s in shard_records
        if not s["complete"]
    ]

    manifest: dict[str, Any] | None = None
    has_db = False
    if cov_files:
        _combine_coverage_files(cov_files, out_db, root)
        if _db_is_readable(out_db):
            has_db = True
            manifest = write_manifest(
                out_db,
                root,
                complete=all_complete,
                failed_tests=failed_tests,
                partial_reason="; ".join(partial_reasons) or None,
                shards={
                    "expected": expected_shards,
                    "completed": completed_shards,
                    "incomplete": incomplete_shards,
                },
            )
        else:
            all_complete = False
            any_shard_red = True

    artifact_name = (
        ("precis-coverage-db" if all_complete else "precis-coverage-db-partial")
        if has_db
        else None
    )
    summary = render_summary(
        expected_shards=expected_shards,
        shard_records=shard_records,
        complete=all_complete,
        failed_tests=failed_tests,
        has_db=has_db,
        artifact_name=artifact_name,
    )
    if summary_path is not None:
        with summary_path.open("a", encoding="utf-8") as fh:
            fh.write(summary)
    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"has_db={'true' if has_db else 'false'}\n")
            fh.write(f"complete={'true' if all_complete else 'false'}\n")
            fh.write(f"artifact_name={artifact_name or ''}\n")
            fh.write(f"failed_count={len(failed_tests)}\n")
            fh.write(f"any_shard_red={'true' if any_shard_red else 'false'}\n")

    return {
        "has_db": has_db,
        "complete": all_complete,
        "partial": not all_complete,
        "artifact_name": artifact_name,
        "failed_tests": failed_tests,
        "any_shard_red": any_shard_red,
        "shards": shard_records,
        "manifest": manifest,
        "summary": summary,
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("db", nargs="?", default=".coverage")
    ap.add_argument(
        "--outcome",
        type=Path,
        default=None,
        help="private JSON outcome receipt from tests/conftest.py (required for complete: true)",
    )
    ap.add_argument(
        "--suite-outcome",
        choices=["success", "failure", "cancelled", "skipped"],
        default=None,
        help="measured suite's outcome; cancelled/skipped marks the map partial",
    )
    ap.add_argument(
        "--pytest-exit",
        type=int,
        default=None,
        help="pytest exit code (0/1 = ran to end; anything else = partial)",
    )
    ap.add_argument(
        "--publish-dir",
        type=Path,
        default=None,
        help="atomically publish db.parent as an immutable snapshot into DIR",
    )
    ap.add_argument(
        "--write-shard-meta",
        action="store_true",
        help="write a per-shard JSON receipt for --combine",
    )
    ap.add_argument("--shard", type=int, default=None)
    ap.add_argument("--total-shards", type=int, default=None)
    ap.add_argument("--exit-file", type=Path, default=None)
    ap.add_argument("--coverage-file", type=Path, default=None)
    ap.add_argument(
        "--combine",
        type=Path,
        default=None,
        help="directory of downloaded coverage-db-shard-* artifacts to combine",
    )
    ap.add_argument("--expected-shards", type=int, default=None)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--summary", type=Path, default=None)
    ap.add_argument("--github-output", type=Path, default=None)
    ap.add_argument("--root", type=Path, default=None)
    args = ap.parse_args(argv[1:])

    root = (args.root or Path.cwd()).resolve()

    if args.write_shard_meta:
        if args.shard is None or args.total_shards is None or args.out is None:
            print(
                "--write-shard-meta requires --shard, --total-shards, and --out",
                file=sys.stderr,
            )
            return 2
        meta = write_shard_meta(
            shard=args.shard,
            total_shards=args.total_shards,
            suite_outcome=args.suite_outcome or "missing",
            exit_file=args.exit_file,
            coverage_file=args.coverage_file,
            outcome=args.outcome,
            root=root,
            out_path=args.out,
        )
        print(
            f"shard {meta['shard']}/{meta['total_shards']}: "
            f"complete={meta['complete']} outcome={meta['suite_outcome']} "
            f"exit={meta['pytest_exit']} tests={meta['reported'] or 0} "
            f"failed={len(meta['failed_tests'])}"
        )
        return 0

    if args.combine is not None:
        if args.expected_shards is None:
            print("--combine requires --expected-shards", file=sys.stderr)
            return 2
        out_db = args.out or Path(".coverage")
        res = combine_shards(
            args.combine,
            expected_shards=args.expected_shards,
            out_db=out_db,
            root=root,
            summary_path=args.summary,
            github_output=args.github_output,
        )
        print(res["summary"], end="")
        return 0

    db = Path(args.db)
    if not db.is_file():
        print(f"no coverage DB at {db}", file=sys.stderr)
        return 1
    if args.publish_dir is not None and (
        db.resolve().parent == args.publish_dir.resolve() or db.name != ".coverage"
    ):
        print(
            "--publish-dir requires db to be named .coverage inside an "
            "invocation-private staging dir",
            file=sys.stderr,
        )
        return 2
    manifest = write_manifest(
        db,
        args.root.resolve() if args.root else db.parent.resolve(),
        suite_outcome=args.suite_outcome,
        pytest_exit=args.pytest_exit,
        outcome=args.outcome,
    )
    published_dir = db.parent
    if args.publish_dir is not None:
        if (
            args.outcome is not None
            and args.outcome.resolve().parent == db.resolve().parent
        ):
            args.outcome.unlink(missing_ok=True)
        publish_snapshot(
            args.publish_dir.resolve(),
            db.resolve().parent,
            run_label=f"pid-{os.getpid()}",
        )
        published_dir = args.publish_dir
    line = (
        f"{published_dir / '.coverage.precis.json'}: {len(manifest['files'])} files hashed, "
        f"{manifest['contexts']} test contexts"
    )
    if manifest.get("partial"):
        why = manifest.get("partial_reason") or "run did not finish"
        line += f" — PARTIAL map ({why})"
    elif manifest.get("failed_tests"):
        line += (
            f" — COMPLETE map ({len(manifest['failed_tests'])} failed test(s) "
            "recorded as unknown)"
        )
    else:
        line += " — COMPLETE map"
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
