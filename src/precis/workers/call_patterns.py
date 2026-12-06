"""Weekly call-pattern findings over the full dispatch ledger (gr692112).

Only identified sessions establish adjacency. A terminal error reflects
the observed ledger through the window end. The completion stamp commits
with the findings so a retry cannot duplicate a partially published digest.

The spec has this pass pulled from the unified worker stash; the stash
does not exist yet, so the weekly fire comes from the host-agnostic
scheduler cadence instead, and the ``app_state`` period stamp under a
transaction-scoped advisory lock is what makes a duplicate fire a no-op.

Flood control mirrors ``call_errors``: the three sequence detectors
file only over :data:`MIN_OBSERVATIONS` observations or
:data:`MIN_SESSIONS` identified sessions (misuse keeps its spec
threshold — ≥5 failures across ≥2 sessions — applied in
:func:`_detect`), and at most :data:`MAX_NEW_GRIPES` new gripes file
per run; bumps of existing gripes are uncapped. Below-threshold and
capped counts go to the weekly digest memory. These gripes never
auto-close: a pattern that stops recurring simply stops being bumped.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import groupby, islice
from typing import TYPE_CHECKING, Any

from psycopg.errors import UniqueViolation

from precis.store.types import ChunkInsert, Tag
from precis.utils.dispatch_score import SCORE_META_KEY
from precis.utils.secret_scan import mask_secrets
from precis.workers import call_errors
from precis.workers.auto_gripe import AUTO_SCORE
from precis.workers.runner import BatchResult

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store.store import Store

WINDOW = timedelta(days=7)
STATE_KEY = "call_patterns:last_completed_week"
SOURCE_TAG = "origin:call-patterns"
DETECTORS = ("misuse", "post-error help-seeking", "retry-to-success", "abandon")
#: A sequence-detector pattern (not misuse — its threshold is the spec's
#: ≥5 failures across ≥2 sessions) files or bumps when it has >= this
#: many observations OR >= MIN_SESSIONS identified sessions in the window.
MIN_OBSERVATIONS = 3
MIN_SESSIONS = 2
#: New gripes filed per run, max — the first-run flood cap. Bumps are
#: uncapped (a comment is cheap and bounded by the pattern count anyway).
MAX_NEW_GRIPES = 5

_SCAN = """
SELECT COALESCE(session_id, 'agentlog:' || agentlog_id::text) AS session,
       ts, verb, kind, outcome, error_type, error_head, input_keys, arg_sample
  FROM tool_calls
 WHERE ts >= %s AND ts < %s
 ORDER BY session, seq NULLS LAST, ts, call_id
"""


@dataclass(frozen=True, slots=True)
class Call:
    session: str | None
    ts: datetime
    verb: str
    kind: str | None
    outcome: str
    error_type: str | None
    error_head: str | None
    input_keys: list[str] | None
    arg_sample: dict[str, Any] | None

    @property
    def shape(self) -> set[str]:
        args = (
            self.arg_sample.get("args") if isinstance(self.arg_sample, dict) else None
        )
        keys = set(self.input_keys or ())
        if isinstance(args, dict):
            keys.update(f"args.{key}" for key in args)
        return keys


@dataclass(slots=True)
class Pattern:
    detector: str
    kind: str | None
    head: str
    sessions: set[str] = field(default_factory=set)
    evidence: Counter[str] = field(default_factory=Counter)

    @property
    def n(self) -> int:
        return self.evidence.total()

    @property
    def fingerprint(self) -> str:
        key = json.dumps([self.detector, self.kind, self.head])
        return hashlib.sha256(key.encode()).hexdigest()[:24]

    def add(self, call: Call, evidence: str) -> None:
        if call.session:
            self.sessions.add(call.session)
        self.evidence[evidence] += 1


def _following(calls: Iterable[Call]) -> Iterator[tuple[Call, deque[Call]]]:
    """One ledger row per occurrence, with at most five subsequent calls."""
    rest = iter(calls)
    ahead = deque(islice(rest, 5))
    for call in rest:
        current = ahead.popleft()
        ahead.append(call)
        yield current, ahead
    while ahead:
        current = ahead.popleft()
        yield current, ahead


def _shape(keys: set[str]) -> str:
    return ", ".join(sorted(keys)) or "(none)"


def _help_target(call: Call) -> str:
    key = "id" if call.verb == "get" else "q"
    value = call.arg_sample.get(key) if isinstance(call.arg_sample, dict) else None
    return (
        f"skill {call.verb} {value!r}"
        if isinstance(value, str)
        else f"skill {call.verb}"
    )


def _sequences(call: Call, ahead: deque[Call]) -> Iterator[tuple[str, str]]:
    if not ahead:
        yield "abandon", f"{call.verb} with {_shape(call.shape)}"
        return
    # Count the failed call once per detector.
    help_call = next(
        (
            row
            for row in islice(ahead, 3)
            if row.kind == "skill" and row.verb in {"get", "search"}
        ),
        None,
    )
    if help_call is not None:
        yield "post-error help-seeking", f"{call.verb} → {_help_target(help_call)}"
    retry = next(
        (row for row in ahead if row.verb == call.verb and row.outcome == "ok"), None
    )
    if retry is not None:
        before, after = call.shape, retry.shape
        yield (
            "retry-to-success",
            f"{call.verb} {call.kind!r} → {retry.kind!r}, "
            f"added {_shape(after - before)}, removed {_shape(before - after)}",
        )


def _detect(
    calls: Iterable[Call], end: datetime
) -> tuple[int, list[Pattern], list[call_errors.Cluster], Counter[str]]:
    patterns: dict[tuple[str, str | None, str], Pattern] = {}
    misuse: dict[tuple[str, str | None, str], Pattern] = {}
    rejects: list[call_errors._Row] = []
    rejection_start = end - timedelta(hours=call_errors.LOOKBACK_HOURS)
    call_count = 0

    for session, thread in groupby(calls, key=lambda call: call.session):
        for call, ahead in _following(thread):
            call_count += 1
            if call.outcome != "error":
                continue
            head = call_errors.normalize_err_head(
                mask_secrets(call.error_head, warn=False) or ""
            )
            head = head or f"[error:{call.error_type or 'Unknown'}]"
            if (
                call.error_type in call_errors._REJECT_CLASSES
                and call.error_head is not None
                and call.ts >= rejection_start
            ):
                rejects.append(
                    call_errors._Row(
                        call.verb,
                        call.kind,
                        call.error_head,
                        None,
                        None,
                        None,
                        session or f"day:{call.ts.date()}",
                        call.ts,
                        call.error_type,
                    )
                )
            if call.error_type == "BadInput" and call.error_head and session:
                key = (call.verb, call.kind, head)
                group = misuse.setdefault(key, Pattern("misuse", call.kind, head))
                group.add(call, f"{call.verb} with {_shape(call.shape)}")
            # Synthetic day buckets cannot establish adjacency.
            if session:
                for detector, evidence in _sequences(call, ahead):
                    key = (detector, call.kind, head)
                    patterns.setdefault(key, Pattern(*key)).add(call, evidence)

    for group in misuse.values():
        if group.n >= 5 and len(group.sessions) >= 2:
            key = (group.detector, group.kind, group.head)
            combined = patterns.setdefault(key, Pattern(*key))
            combined.sessions.update(group.sessions)
            combined.evidence.update(group.evidence)
    # Misuse groups reach `patterns` only past their spec threshold; the
    # sequence detectors threshold here, and the leftovers are counted
    # for the digest instead of becoming a gripe each.
    kept: list[Pattern] = []
    below: Counter[str] = Counter()
    for pattern in patterns.values():
        if pattern.detector == "misuse" or (
            pattern.n >= MIN_OBSERVATIONS or len(pattern.sessions) >= MIN_SESSIONS
        ):
            kept.append(pattern)
        else:
            below[pattern.detector] += 1
    return call_count, kept, call_errors._eligible_clusters(rejects), below


def _write_pattern(
    store: Store, conn: Connection, pattern: Pattern, existing_id: int | None, date: str
) -> int:
    summary = mask_secrets(
        f"{pattern.detector} on {pattern.kind or '(kind omitted)'} · {pattern.head}",
        warn=False,
    )
    evidence = "\n".join(
        mask_secrets(f"- {count} × {detail}", warn=False)[:500]
        for detail, count in pattern.evidence.most_common(5)
    )
    body = (
        f"Week ending {date}: {pattern.n} observed failures across "
        f"{len(pattern.sessions)} identified sessions.\n{evidence}"
    )
    if existing_id is None:
        ref = store.insert_ref(
            kind="gripe",
            slug=None,
            title=summary[:200],
            meta={"call_pattern": pattern.fingerprint, SCORE_META_KEY: AUTO_SCORE},
            conn=conn,
        )
        for tag in (
            Tag.closed("STATUS", "open"),
            Tag.open(SOURCE_TAG),
            Tag.open("origin-class:self-improvement"),
        ):
            store.add_tag(ref.id, tag, set_by="system", conn=conn)
        store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=0,
                    text=f"{summary}\n\n{body}",
                    meta={"chunk_kind": "gripe_body"},
                )
            ],
            conn=conn,
        )
        return int(ref.id)

    _append_comment(store, conn, existing_id, body)
    return existing_id


def _append_comment(store: Store, conn: Connection, ref_id: int, body: str) -> None:
    # A concurrent human comment may claim the next ordinal before insert.
    for attempt in range(3):
        try:
            with conn.transaction():
                row = conn.execute(
                    "SELECT coalesce(max(ord), 0) + 1 FROM chunks WHERE ref_id = %s",
                    (ref_id,),
                ).fetchone()
                assert row is not None
                store.chunks.insert_chunks(
                    ref_id,
                    [
                        ChunkInsert(
                            ord=int(row[0]),
                            text=body,
                            meta={"chunk_kind": "gripe_comment"},
                        )
                    ],
                    conn=conn,
                )
            return
        except UniqueViolation:
            if attempt == 2:
                raise


def run_call_patterns_pass(store: Store, *, now: datetime | None = None) -> BatchResult:
    """Publish findings, digest and completion stamp in one transaction."""
    from precis.content import stood_down

    if message := stood_down("memory", "run call patterns pass"):
        import logging

        logging.getLogger(__name__).info(message)
        return BatchResult(handler="call_patterns", claimed=0, ok=0, failed=0)

    end = now or datetime.now(UTC)
    period = end.strftime("%G-W%V")
    with store.tx() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (STATE_KEY,))
        state = conn.execute(
            "SELECT value FROM app_state WHERE key = %s", (STATE_KEY,)
        ).fetchone()
        if state and state[0] >= period:
            return BatchResult(handler="call_patterns", claimed=0, ok=0, failed=0)
        with conn.cursor(name="call_patterns_window") as cursor:
            cursor.execute(_SCAN, (end - WINDOW, end))
            scanned, patterns, rejects, below = _detect(
                (Call(*row) for row in cursor), end
            )
        legacy_hits = conn.execute(
            "SELECT count(DISTINCT meta->>'call_cluster') FROM refs "
            "WHERE kind = 'gripe' AND meta->>'call_cluster' = ANY(%s)",
            ([cluster.fingerprint for cluster in rejects],),
        ).fetchone()
        assert legacy_hits is not None
        matched = int(legacy_hits[0])
        rows = conn.execute(
            """
            SELECT meta->>'call_pattern', ref_id
              FROM refs
             WHERE kind = 'gripe' AND retired_at IS NULL AND meta ? 'call_pattern'
             ORDER BY ref_id
            """
        ).fetchall()
        existing = dict(rows)
        counts = Counter(pattern.detector for pattern in patterns)
        filed = bumped = capped = 0
        gripe_ids = []
        for pattern in sorted(
            patterns, key=lambda pattern: (-pattern.n, pattern.fingerprint)
        ):
            prior = existing.get(pattern.fingerprint)
            if prior is None and filed >= MAX_NEW_GRIPES:
                capped += 1
                continue
            gripe_ids.append(
                _write_pattern(store, conn, pattern, prior, end.date().isoformat())
            )
            filed += prior is None
            bumped += prior is not None

        breakdown = ", ".join(f"{counts[name]} {name}" for name in DETECTORS)
        top = ", ".join(f"gr{gid}" for gid in gripe_ids[:5])
        body = (
            f"From {(end - WINDOW).isoformat()} to {end.isoformat()}, call_patterns "
            f"scanned {scanned} calls and found {breakdown} over the filing "
            f"threshold ({filed} new gripes, {bumped} updates; {capped} deferred "
            f"by the per-run cap; {sum(below.values())} below the filing "
            f"threshold). The daily call_errors rejection rule found "
            f"{len(rejects)} eligible families in the final 24 hours "
            f"({matched} with existing daily gripes). "
            "An abandon marks a session whose last observed call was an error."
        )
        if top:
            body += f" Most observed patterns: {top}."
        digest = store.insert_ref(
            kind="memory",
            slug=None,
            title=f"Call patterns digest {period}",
            meta={"call_patterns_week": period},
            conn=conn,
        )
        store.chunks.insert_chunks(
            digest.id,
            [ChunkInsert(ord=0, text=body, meta={"chunk_kind": "memory_body"})],
            conn=conn,
        )
        store.add_tag(digest.id, Tag.open(SOURCE_TAG), set_by="system", conn=conn)
        conn.execute(
            "INSERT INTO app_state (key, value) VALUES (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (STATE_KEY, period),
        )
    return BatchResult(
        handler="call_patterns",
        claimed=len(patterns),
        ok=filed + bumped,
        failed=0,
        extra={
            "calls_scanned": scanned,
            "patterns": dict(counts),
            "filed": filed,
            "bumped": bumped,
            "capped": capped,
            "below_threshold": dict(below),
            "legacy_rejection_families": len(rejects),
            "legacy_rejection_matches": matched,
            "digest_id": int(digest.id),
        },
    )
