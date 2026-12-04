"""Nanopub publish-state + proof-store CRUD (migration 0128).

Mixin on :class:`precis.store.Store`. Mechanical row access only — state-
machine *legality*, mint gates, and artifact assembly live in
:mod:`precis.nanopub`; this layer enforces just the invariants the DB
schema states (one non-terminal publish row per hub via the partial
unique index; append-only proof-store tables via triggers — an UPDATE or
DELETE against them raises from Postgres, deliberately uncatchable here).

Tables: ``nanopub_publish`` (the one mutable working row per hub),
``nanopub_artifacts`` (append-only exact signed bytes + indexed
extracts), ``nanopub_ots_batches`` / ``nanopub_ots_leaves`` /
``nanopub_ots_proofs`` (append-only Merkle batch family; an upgrade
INSERTs a new proof row, never rewrites the pending one).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from psycopg.types.json import Jsonb

from precis.errors import BadInput
from precis.nanopub.state import published_externally
from precis.store._events_ops import EventsMixin
from precis.utils.callform import render_verb

#: Publish states with no live claim on the hub — the partial unique
#: index `nanopub_publish_one_live_per_hub` excludes exactly these.
TERMINAL_STATES = ("superseded", "retracted", "rejected")


@dataclass(frozen=True, slots=True)
class PublishRow:
    """One ``nanopub_publish`` row (see migration 0128 for column docs)."""

    id: int
    claim_ref_id: int
    artifact_type: str
    approved_title: str | None
    claim_sha: str | None
    aida_uri: str | None
    #: Frozen payload envelope: ``{"passages": [...], "fields": {...},
    #: "motivation": str, "testable_by": str}`` — see
    #: :class:`precis.nanopub.assemble.MintInput`.
    grounding: dict[str, Any]
    dependency_codes: dict[str, Any]
    trusty_uri: str | None
    artifact_id: int | None
    batch_id: int | None
    state: str
    created_at: datetime
    updated_at: datetime
    #: Set once by the registry POST (slice 5) — the point of no return.
    published_at: datetime | None = None
    registry_url: str | None = None
    #: Claim time of an in-flight registry POST (``state='publishing'``).
    publishing_since: datetime | None = None


@dataclass(frozen=True, slots=True)
class RetireRow:
    """One ``nanopub_publish`` row as the hub retirement procedure reads it
    (gr760607): its state, the identifiers a signed or published artifact
    leaves behind, and any retirement already recorded on it."""

    id: int
    state: str
    trusty_uri: str | None
    aida_uri: str | None
    registry_url: str | None
    published_at: datetime | None
    batch_id: int | None
    artifact_id: int | None
    retired_reason: str | None
    retired_successor_ref_id: int | None
    updated_at: datetime

    @property
    def external(self) -> bool:
        """True iff an artifact for this row exists outside the working
        row: signed (a trusty URI), OTS-anchored (a batch) or published."""
        return bool(
            self.trusty_uri
            or self.batch_id is not None
            or self.registry_url
            or self.published_at is not None
        )


_RETIRE_COLS = (
    "id, state, trusty_uri, aida_uri, registry_url, published_at, batch_id, "
    "artifact_id, retired_reason, retired_successor_ref_id, updated_at"
)


def _row_to_retire(row: tuple[Any, ...]) -> RetireRow:
    return RetireRow(
        id=int(row[0]),
        state=str(row[1]),
        trusty_uri=row[2],
        aida_uri=row[3],
        registry_url=row[4],
        published_at=row[5],
        batch_id=int(row[6]) if row[6] is not None else None,
        artifact_id=int(row[7]) if row[7] is not None else None,
        retired_reason=row[8],
        retired_successor_ref_id=int(row[9]) if row[9] is not None else None,
        updated_at=row[10],
    )


@dataclass(frozen=True, slots=True)
class ArtifactRow:
    """One append-only ``nanopub_artifacts`` row. ``trig_bytes`` is the
    authority; every other column is a rebuildable extract."""

    id: int
    publish_id: int
    claim_ref_id: int
    artifact_type: str
    trig_bytes: bytes
    byte_sha256: str
    trusty_uri: str
    aida_uri: str
    claim_sha: str
    signer: str
    key_fingerprint: str
    dois: list[str]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class CandidateRegateRow:
    """One live ``state='candidate'`` publish row plus every field
    :func:`precis.nanopub.stale.candidate_stale_reason` needs to re-check
    it against the CURRENT mint rules (gr279770's scheduled sweep half —
    ``health_digest``'s liveness check runs the identical query inline,
    since it must stay import-light/SQL-only; this method is the sweep's
    own copy, not a shared call, for that reason)."""

    publish_id: int
    ref_id: int
    title: str
    artifact_type: str
    disputed: bool
    canonical: bool


@dataclass(frozen=True, slots=True)
class AllowlistEntry:
    """One ``nanopub_trust_allowlist`` row (migration 0129): an explicit
    (identity, key-fingerprint) pair trusted at publication time. Keys
    pinned, never bare identities; ``attesting`` marks the human key."""

    id: int
    identity_uri: str
    key_fingerprint: str
    attesting: bool
    valid_from: datetime
    valid_until: datetime | None
    note: str


@dataclass(frozen=True, slots=True)
class OtsBatchRow:
    """One append-only ``nanopub_ots_batches`` row plus its latest proof
    state (joined at read; ``proof_state`` is ``None`` for a batch with no
    proof row yet — a defect, surfaced by the audit)."""

    id: int
    merkle_root: str
    construction: str
    leaf_count: int
    calendar_url: str
    created_at: datetime
    proof_state: str | None


@dataclass(frozen=True, slots=True)
class OtsLeafRow:
    """One append-only ``nanopub_ots_leaves`` row: an artifact's inclusion
    path in one batch. Part of the proof, not metadata about it."""

    id: int
    batch_id: int
    artifact_id: int
    leaf_index: int
    leaf_hash: str
    path_proof: bytes


_PUBLISHING_MSG = (
    "publish row {row} is 'publishing': a registry POST is in flight or its "
    "outcome is unresolved — wait, or run `precis nanopub reconcile`"
)

_PUBLISH_COLS = (
    "id, claim_ref_id, artifact_type, approved_title, claim_sha, aida_uri, "
    "grounding, dependency_codes, trusty_uri, artifact_id, batch_id, state, "
    "created_at, updated_at, published_at, registry_url, publishing_since"
)

_ARTIFACT_COLS = (
    "id, publish_id, claim_ref_id, artifact_type, trig_bytes, byte_sha256, "
    "trusty_uri, aida_uri, claim_sha, signer, key_fingerprint, dois, "
    "created_at"
)


def _row_to_publish(row: tuple[Any, ...]) -> PublishRow:
    return PublishRow(
        id=int(row[0]),
        claim_ref_id=int(row[1]),
        artifact_type=str(row[2]),
        approved_title=row[3],
        claim_sha=row[4],
        aida_uri=row[5],
        grounding=dict(row[6] or {}),
        dependency_codes=dict(row[7] or {}),
        trusty_uri=row[8],
        artifact_id=int(row[9]) if row[9] is not None else None,
        batch_id=int(row[10]) if row[10] is not None else None,
        state=str(row[11]),
        created_at=row[12],
        updated_at=row[13],
        published_at=row[14],
        registry_url=row[15],
        publishing_since=row[16],
    )


def _row_to_artifact(row: tuple[Any, ...]) -> ArtifactRow:
    return ArtifactRow(
        id=int(row[0]),
        publish_id=int(row[1]),
        claim_ref_id=int(row[2]),
        artifact_type=str(row[3]),
        trig_bytes=bytes(row[4]),
        byte_sha256=str(row[5]),
        trusty_uri=str(row[6]),
        aida_uri=str(row[7]),
        claim_sha=str(row[8]),
        signer=str(row[9]),
        key_fingerprint=str(row[10]),
        dois=list(row[11] or []),
        created_at=row[12],
    )


def _check_explicit_reopen(row: PublishRow) -> None:
    if row.state == "publishing":
        raise BadInput(
            _PUBLISHING_MSG.format(row=row.id),
            next="Wait for publication or ask a human to run `precis nanopub reconcile`.",
        )
    if (
        published_externally(
            row.state, published_at=row.published_at, registry_url=row.registry_url
        )
        or row.state in TERMINAL_STATES
    ):
        raise BadInput(
            f"publish row {row.id} is {row.state!r}; further action requires a human",
            next="Ask the claim owner to review its publication history.",
        )
    if row.state == "anchored":
        raise BadInput(
            f"publish row {row.id} is anchored and cannot be reopened",
            next=(
                f"{render_verb('edit', 'finding', id=f'fi{row.claim_ref_id}', supersede=True, reason='<why>')}"
            ),
        )
    if row.state not in ("reviewed", "signed"):
        raise BadInput(
            f"publish row {row.id} is {row.state!r}; only reviewed or signed rows reopen",
            next="Review the candidate.",
        )


class NanopubMixin(EventsMixin):
    """Mixin: assumes the concrete Store provides ``self.pool``."""

    pool: Any

    # ── publish rows ─────────────────────────────────────────────────

    def nanopub_publish_row(self, claim_ref_id: int) -> PublishRow | None:
        """The hub's live (non-terminal) publish row, or ``None``."""
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_PUBLISH_COLS} FROM nanopub_publish "
                "WHERE claim_ref_id = %s AND state != ALL(%s)",
                (claim_ref_id, list(TERMINAL_STATES)),
            ).fetchone()
        return _row_to_publish(row) if row else None

    def nanopub_publish_row_by_id(self, row_id: int) -> PublishRow | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_PUBLISH_COLS} FROM nanopub_publish WHERE id = %s",
                (row_id,),
            ).fetchone()
        return _row_to_publish(row) if row else None

    def nanopub_publish_states_bulk(
        self, claim_ref_ids: Iterable[int]
    ) -> dict[int, tuple[str, datetime]]:
        """``{claim_ref_id: (state, updated_at)}`` for MANY hubs in one
        query — the smartdraft Claims-rail batch discipline (its bulk
        renderer resolves a render-window's worth of hubs per request;
        a per-hub :meth:`nanopub_publish_row` would re-add N round trips).

        Per hub: the live (non-terminal) row when one exists — the partial
        unique index guarantees at most one — else the most recently
        updated terminal row (so a retracted/superseded/rejected hub still
        reports what happened to it rather than vanishing). Hubs with no
        publish row at all are simply absent from the result."""
        ids = list(set(claim_ref_ids))
        if not ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT ON (claim_ref_id) claim_ref_id, state, updated_at "
                "FROM nanopub_publish WHERE claim_ref_id = ANY(%s) "
                "ORDER BY claim_ref_id, (state = ANY(%s)) ASC, updated_at DESC",
                (ids, list(TERMINAL_STATES)),
            ).fetchall()
        return {int(r[0]): (str(r[1]), r[2]) for r in rows}

    def nanopub_create_publish_row(
        self, claim_ref_id: int, *, artifact_type: str = "claim"
    ) -> PublishRow:
        """Insert a fresh ``candidate`` row. Raises (unique-index) if the
        hub already has a live one — callers check first via
        :meth:`nanopub_publish_row`. Reattach a discarded successor's pending
        predecessor obligation in the same transaction; ambiguous or rejected
        history refuses instead of silently shedding provenance."""
        with self.pool.connection() as conn:
            # Serialize staging with supersede and other restaging attempts.
            conn.execute(
                "SELECT ref_id FROM refs WHERE ref_id = %s FOR NO KEY UPDATE",
                (claim_ref_id,),
            )
            # A terminal transition must not free the live slot between
            # obligation inspection and insertion (rejected successor race).
            live = conn.execute(
                "SELECT id FROM nanopub_publish "
                "WHERE claim_ref_id = %s AND state = 'publishing' FOR UPDATE",
                (claim_ref_id,),
            ).fetchone()
            if live is not None:
                raise BadInput(_PUBLISHING_MSG.format(row=live[0]))
            conn.execute(
                "SELECT id FROM nanopub_publish WHERE claim_ref_id = %s FOR UPDATE",
                (claim_ref_id,),
            )
            obligations = conn.execute(
                "SELECT s.predecessor_id, s.successor_id FROM nanopub_supersessions s "
                "JOIN nanopub_publish p ON p.id = s.predecessor_id "
                "LEFT JOIN nanopub_publish n ON n.id = s.successor_id "
                "WHERE p.claim_ref_id = %s AND "
                "(s.successor_id IS NULL OR n.state IN ('rejected', 'retracted')) "
                "FOR UPDATE OF s",
                (claim_ref_id,),
            ).fetchall()
            if len(obligations) > 1 or any(r[1] is not None for r in obligations):
                raise BadInput(
                    "supersession history needs explicit resolution before restaging"
                )
            row = conn.execute(
                "INSERT INTO nanopub_publish (claim_ref_id, artifact_type) "
                f"VALUES (%s, %s) RETURNING {_PUBLISH_COLS}",
                (claim_ref_id, artifact_type),
            ).fetchone()
            assert row is not None
            if obligations:
                conn.execute(
                    "UPDATE nanopub_supersessions SET successor_id = %s "
                    "WHERE predecessor_id = %s",
                    (row[0], obligations[0][0]),
                )
        return _row_to_publish(row)

    def nanopub_supersede(
        self, row_id: int, *, reason: str | None = None, actor: str = "agent"
    ) -> PublishRow:
        """Atomically replace an anchored, unpublished row with a candidate.

        The local state changes; frozen bytes/fields and OTS proofs never do.
        The caller supplies an exact predecessor id, so a racing invocation
        cannot accidentally supersede the winner's newly staged successor.
        """
        with self.pool.connection() as conn:
            hub = conn.execute(
                "SELECT claim_ref_id FROM nanopub_publish WHERE id = %s", (row_id,)
            ).fetchone()
            if hub is None:
                raise BadInput(
                    f"no publish row {row_id}",
                    next="Read the claim's current state with view='publish-preflight'.",
                )
            conn.execute(
                "SELECT ref_id FROM refs WHERE ref_id = %s FOR NO KEY UPDATE", hub
            )
            raw = conn.execute(
                f"SELECT {_PUBLISH_COLS} FROM nanopub_publish WHERE id = %s FOR UPDATE",
                (row_id,),
            ).fetchone()
            if raw is None:
                raise BadInput(
                    f"publish row {row_id} disappeared",
                    next="Read the claim's current state with view='publish-preflight'.",
                )
            old = _row_to_publish(raw)
            if old.state == "publishing":
                raise BadInput(
                    _PUBLISHING_MSG.format(row=old.id),
                    next="Wait for publication or run `precis nanopub reconcile`.",
                )
            if published_externally(
                old.state, published_at=old.published_at, registry_url=old.registry_url
            ):
                raise BadInput(
                    "supersede requires an unpublished predecessor",
                    next="Ask a human to use `precis nanopub retract`.",
                )
            if old.state != "anchored":
                raise BadInput(
                    "supersede requires an anchored, unpublished predecessor",
                    next='Read get {"path": "finding/get", "id": "fi<N>", "view": "publish-preflight"}.',
                )
            proof = conn.execute(
                "SELECT 1 FROM nanopub_artifacts a "
                "JOIN nanopub_ots_leaves l ON l.artifact_id = a.id "
                "JOIN nanopub_ots_proofs p ON p.batch_id = l.batch_id "
                "WHERE a.id = %s AND a.publish_id = %s AND a.claim_ref_id = %s "
                "AND a.trusty_uri = %s AND l.batch_id = %s LIMIT 1",
                (
                    old.artifact_id,
                    old.id,
                    old.claim_ref_id,
                    old.trusty_uri,
                    old.batch_id,
                ),
            ).fetchone()
            if proof is None:
                raise BadInput(
                    "predecessor needs its own signed artifact and OTS proof",
                    next="Ask the claim owner to inspect the artifact and its OTS batch.",
                )
            conn.execute(
                "UPDATE nanopub_publish SET state = 'superseded', updated_at = now() "
                "WHERE id = %s",
                (old.id,),
            )
            new = conn.execute(
                "INSERT INTO nanopub_publish (claim_ref_id, artifact_type) "
                f"VALUES (%s, %s) RETURNING {_PUBLISH_COLS}",
                (old.claim_ref_id, old.artifact_type),
            ).fetchone()
            assert new is not None
            conn.execute(
                "INSERT INTO nanopub_supersessions (predecessor_id, successor_id) "
                "VALUES (%s, %s)",
                (old.id, new[0]),
            )
            if reason is not None:
                self.append_event(
                    old.claim_ref_id,
                    source="nanopub",
                    event="publish_superseded",
                    payload={
                        "actor": actor,
                        "reason": reason,
                        "from_state": old.state,
                        "predecessor_id": old.id,
                        "successor_id": new[0],
                        "trusty_uri": old.trusty_uri,
                        "artifact_id": old.artifact_id,
                    },
                    conn=conn,
                )
        return _row_to_publish(new)

    def nanopub_retire_rows(self, claim_ref_id: int, *, conn: Any) -> list[RetireRow]:
        """Every publish row of the hub, oldest first, locked ``FOR UPDATE``
        on the caller's transaction — the hub retirement procedure's read
        (gr760607). The caller holds the hub's ``refs`` row lock."""
        rows = conn.execute(
            f"SELECT {_RETIRE_COLS} FROM nanopub_publish "
            "WHERE claim_ref_id = %s ORDER BY id FOR UPDATE",
            (claim_ref_id,),
        ).fetchall()
        return [_row_to_retire(r) for r in rows]

    def nanopub_record_retirement(
        self,
        row_id: int,
        *,
        to_state: str,
        expect: str,
        reason: str,
        successor_ref_id: int | None,
        conn: Any,
    ) -> bool:
        """CAS: record the hub retirement on one publish row, moving it from
        ``expect`` to ``to_state`` (equal for a row already terminal, which
        keeps its state). Legality is
        :func:`precis.nanopub.state.check_retirement` — call that first.
        The row is kept, never deleted; ``False`` = it moved meanwhile."""
        cur = conn.execute(
            "UPDATE nanopub_publish SET state = %s, retired_reason = %s, "
            "retired_successor_ref_id = %s, updated_at = now() "
            "WHERE id = %s AND state = %s",
            (to_state, reason, successor_ref_id, row_id, expect),
        )
        return cur.rowcount == 1

    def nanopub_retirement(self, claim_ref_id: int) -> RetireRow | None:
        """The newest publish row of the hub carrying a recorded retirement
        (``retired_reason`` set), or ``None`` — the tombstone read."""
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_RETIRE_COLS} FROM nanopub_publish "
                "WHERE claim_ref_id = %s AND retired_reason IS NOT NULL "
                "ORDER BY updated_at DESC, id DESC LIMIT 1",
                (claim_ref_id,),
            ).fetchone()
        return _row_to_retire(row) if row else None

    def nanopub_predecessor_artifact(self, successor_id: int) -> ArtifactRow | None:
        """Resolve server-owned version provenance, never a payload-supplied URI."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT p.artifact_id, p.claim_ref_id, n.claim_ref_id "
                "FROM nanopub_supersessions s "
                "JOIN nanopub_publish p ON p.id = s.predecessor_id "
                "JOIN nanopub_publish n ON n.id = s.successor_id "
                "WHERE s.successor_id = %s",
                (successor_id,),
            ).fetchone()
        if row is None:
            return None
        if row[1] != row[2] or row[0] is None:
            raise BadInput("invalid supersession predecessor")
        artifact = self.nanopub_artifact(row[0])
        if artifact is None:
            raise BadInput("supersession predecessor artifact is missing")
        return artifact

    def nanopub_approve(
        self,
        row_id: int,
        *,
        approved_title: str,
        claim_sha: str,
        aida_uri: str,
        grounding: dict[str, Any],
        artifact_type: str | None = None,
    ) -> bool:
        """Freeze the reviewed claim string + grounding and flip
        ``candidate`` → ``reviewed``. CAS on state; ``False`` = the row
        was not in ``candidate`` (re-approval goes through
        :meth:`nanopub_reopen` first).

        The envelope is stamped ``frozen_at`` (UTC ISO-8601 'Z') from the
        same ``now()`` as ``updated_at`` and ``links.created_at`` — the
        freeze time :func:`precis.nanopub.freshness.stale_grounding`
        compares newer evidence against. A caller-supplied ``frozen_at``
        is overwritten and a ``checked_at`` (the sign-time stamp,
        :meth:`nanopub_record_signed`) is dropped, so neither can be
        smuggled in to hide newer evidence. Not an artifact input (``mint._mint_input`` reads
        named keys only).

        ``artifact_type`` (the type the gates just ran under) is written
        onto the row when given: a ``candidate`` staged as ``claim`` can be
        approved as a ``report``/``definition``, and the stored type must be
        the gated one (``COALESCE`` keeps the column for a caller that
        passes none)."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE nanopub_publish SET approved_title = %s, "
                "claim_sha = %s, aida_uri = %s, "
                "grounding = (%s::jsonb - 'checked_at') || "
                "jsonb_build_object('frozen_at', "
                "to_char(now() AT TIME ZONE 'UTC', "
                '\'YYYY-MM-DD"T"HH24:MI:SS.US"Z"\')), '
                "artifact_type = COALESCE(%s, artifact_type), "
                "state = 'reviewed', updated_at = now() "
                "WHERE id = %s AND state = 'candidate'",
                (
                    approved_title,
                    claim_sha,
                    aida_uri,
                    Jsonb(grounding),
                    artifact_type,
                    row_id,
                ),
            )
            return cur.rowcount == 1

    def nanopub_nonempirical_approvals_by_week(
        self, *, weeks: int = 8
    ) -> list[tuple[Any, str, int]]:
        """``report`` / ``definition`` approvals per ISO week, newest week
        first: ``(week_start, artifact_type, n)`` over the last ``weeks``
        weeks. The escape-hatch gauge: both types are approve-only and were
        measured at 5 hubs of ~3,600, so a count that climbs into the dozens
        means the hatch is being used as a sentence-gate bypass. Reads
        ``grounding.approved_at`` (stamped at approve; the row has no other
        approval timestamp). A reopened row has no grounding and drops out
        until it is approved again."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT date_trunc('week', (grounding->>'approved_at')::timestamptz) "
                "AS wk, artifact_type, count(*) "
                "FROM nanopub_publish "
                "WHERE artifact_type IN ('report', 'definition') "
                "AND grounding ? 'approved_at' "
                "AND (grounding->>'approved_at')::timestamptz "
                "    >= now() - make_interval(weeks => %s) "
                "GROUP BY 1, 2 ORDER BY 1 DESC, 2",
                (weeks,),
            ).fetchall()
        return [(r[0], str(r[1]), int(r[2])) for r in rows]

    def nanopub_record_signed(
        self,
        row_id: int,
        *,
        trusty_uri: str,
        artifact_id: int,
        dependency_codes: dict[str, str],
    ) -> bool:
        """Flip ``reviewed`` → ``signed``, binding the artifact. CAS.

        Also stamps ``checked_at`` (UTC ISO-8601 'Z', same ``now()`` and
        format as ``frozen_at``) into the grounding envelope in the same
        write: at this moment every supporting edge that existed was
        either in the grounding or confirmed by the signer, so a later
        signed → reviewed re-mint only needs to flag edges newer than this
        (:func:`precis.nanopub.freshness.grounded_since`). Not an artifact
        input — the artifact is already minted from named envelope keys."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE nanopub_publish SET trusty_uri = %s, artifact_id = %s, "
                "dependency_codes = %s, state = 'signed', updated_at = now(), "
                "grounding = COALESCE(grounding, '{}'::jsonb) || "
                "jsonb_build_object('checked_at', "
                "to_char(now() AT TIME ZONE 'UTC', "
                '\'YYYY-MM-DD"T"HH24:MI:SS.US"Z"\')) '
                "WHERE id = %s AND state = 'reviewed'",
                (trusty_uri, artifact_id, Jsonb(dependency_codes), row_id),
            )
            return cur.rowcount == 1

    def nanopub_transition(
        self, row_id: int, *, to_state: str, expect: tuple[str, ...]
    ) -> bool:
        """CAS state flip. Legality (which flips are allowed at all) is
        :func:`precis.nanopub.state.check_transition` — call that first.

        Two states have their own doors and are refused here regardless of
        legality: ``publishing`` (the registry-POST claim) and ``superseded``
        (gr482220 — only :meth:`nanopub_supersede` may terminalize a row, and
        it does so together with the ``nanopub_supersessions`` row naming the
        successor and the predecessor's signed-artifact check; a bare flip
        would leave a superseded row with no successor, past the signing
        boundary)."""
        if to_state == "publishing" or "publishing" in expect:
            raise BadInput(
                "'publishing' moves only through nanopub_claim_publishing / "
                "nanopub_release_publishing / nanopub_record_published"
            )
        if to_state == "superseded":
            raise BadInput(
                "'superseded' moves only through nanopub_supersede, which "
                "records the successor in nanopub_supersessions"
            )
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE nanopub_publish SET state = %s, updated_at = now() "
                "WHERE id = %s AND state = ANY(%s)",
                (to_state, row_id, list(expect)),
            )
            return cur.rowcount == 1

    def nanopub_reopen(
        self, row_id: int, *, reason: str | None = None, actor: str = "agent"
    ) -> bool:
        """Drift/edit reopen: flip a pre-anchor row (``reviewed`` or
        ``signed``) back to ``candidate``, discarding the frozen fields.
        The signed artifact row (if any) stays — append-only — but the
        publish row no longer points at it. Explicit requests pass a reason
        and audit the locked row in the same transaction as the flip."""
        with self.pool.connection() as conn:
            old = None
            if reason is not None:
                raw = conn.execute(
                    f"SELECT {_PUBLISH_COLS} FROM nanopub_publish WHERE id = %s FOR UPDATE",
                    (row_id,),
                ).fetchone()
                if raw is None:
                    return False
                old = _row_to_publish(raw)
                _check_explicit_reopen(old)
            cur = conn.execute(
                "UPDATE nanopub_publish SET state = 'candidate', "
                "approved_title = NULL, claim_sha = NULL, aida_uri = NULL, "
                "grounding = NULL, dependency_codes = NULL, trusty_uri = NULL, "
                "artifact_id = NULL, updated_at = now() "
                "WHERE id = %s AND state IN ('reviewed', 'signed')",
                (row_id,),
            )
            changed = cur.rowcount == 1
            if changed and old is not None:
                self.append_event(
                    old.claim_ref_id,
                    source="nanopub",
                    event="publish_reopened",
                    payload={
                        "actor": actor,
                        "reason": reason,
                        "from_state": old.state,
                        "publish_id": old.id,
                        "voided_trusty_uri": old.trusty_uri,
                        "voided_artifact_id": old.artifact_id,
                    },
                    conn=conn,
                )
            return changed

    def nanopub_discard_candidate(self, row_id: int) -> bool:
        """gr279770 sweep half: drop a ``candidate`` row that no longer
        passes the current mint gates (a lint code landed since it was
        staged, a live dispute arrived, or the hub is no longer a strict
        claim hub). CAS on state, like every other flip here — a row that
        moved off ``candidate`` between the sweep's read and this write
        (e.g. a reviewer just approved it) is simply left alone.

        Deletes rather than flips to a state, because a bare ``candidate``
        row carries no frozen content to preserve (``approved_title`` /
        ``claim_sha`` / grounding are all still NULL) and there is no
        state in ``nanopub.state.STATES`` for "was staged, no longer
        qualifies" that isn't either ``candidate`` itself or a human's
        terminal ``rejected`` verdict — this is neither. Deleting returns
        the hub to "unminted" (no live row), the exact precondition
        :func:`precis.nanopub.mint.approve` already treats as "insert a
        fresh row" — so the hub re-enters candidacy through the ordinary
        staging path the moment it re-clears the gates, never tombstoned.
        Supersession obligations survive via the relationship table's
        ON DELETE SET NULL and are reattached on ordinary restaging.
        The caller is responsible for the audit trail (this is a bare
        CRUD op, like :meth:`nanopub_reopen`)."""
        with self.pool.connection() as conn:
            hub = conn.execute(
                "SELECT claim_ref_id FROM nanopub_publish WHERE id = %s", (row_id,)
            ).fetchone()
            if hub is None:
                return False
            # Same lock order as staging: discard and reattachment cannot race.
            conn.execute(
                "SELECT ref_id FROM refs WHERE ref_id = %s FOR NO KEY UPDATE", hub
            )
            cur = conn.execute(
                "DELETE FROM nanopub_publish WHERE id = %s AND state = 'candidate'",
                (row_id,),
            )
            return cur.rowcount == 1

    def nanopub_candidate_regate_rows(self) -> list[CandidateRegateRow]:
        """Every live ``state='candidate'`` row with the fields
        :func:`precis.nanopub.stale.candidate_stale_reason` needs —
        the sweep's read half. Same shape as ``health_digest``'s inline
        query (:func:`precis.workers.health_digest._check_nanopub_candidates_fresh`),
        duplicated rather than shared because that check must stay
        SQL-only/import-light (no ``Store``) — see
        :class:`CandidateRegateRow`."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT p.id, r.ref_id, r.title, p.artifact_type,
                       EXISTS (
                           SELECT 1 FROM links l
                            JOIN refs pr ON pr.ref_id = l.src_ref_id
                                        AND pr.retired_at IS NULL
                           WHERE l.dst_ref_id = r.ref_id
                             AND l.relation = 'contradicts'
                       ) AS disputed,
                       (EXISTS (
                            SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                             WHERE rt.ref_id = r.ref_id
                               AND (rt.expires_at IS NULL OR rt.expires_at > now())
                               AND t.namespace = 'TAPROOT' AND t.value = 'claim'
                        )
                        AND EXISTS (
                            SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                             WHERE rt.ref_id = r.ref_id
                               AND (rt.expires_at IS NULL OR rt.expires_at > now())
                               AND t.namespace = 'STATUS' AND t.value = 'canonical'
                        )) AS canonical
                  FROM nanopub_publish p
                  JOIN refs r ON r.ref_id = p.claim_ref_id AND r.retired_at IS NULL
                 WHERE p.state = 'candidate'
                 ORDER BY p.id
                """
            ).fetchall()
        return [
            CandidateRegateRow(
                publish_id=int(r[0]),
                ref_id=int(r[1]),
                title=str(r[2] or ""),
                artifact_type=str(r[3]),
                disputed=bool(r[4]),
                canonical=bool(r[5]),
            )
            for r in rows
        ]

    def nanopub_reopen_stuck_batch(self, batch_id: int) -> int:
        """Stuck-pending remedy: flip every ``anchored`` row bound to
        ``batch_id`` back to ``signed`` and clear its ``batch_id``, so the
        next :func:`precis.nanopub.ots.stamp_batch` sweep picks the rows
        into a fresh batch (a later date, the old anchor left in place as
        history — ``nanopub_ots_batches`` is append-only, so the stuck
        batch itself is never marked; it just stops being any row's
        current batch). Deliberately narrower than :meth:`nanopub_reopen`
        (which never touches ``anchored`` rows at all): this is scoped to
        one named batch, not any anchored row, so it cannot be used to
        undo an anchor wholesale. Returns the row count reopened."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE nanopub_publish SET state = 'signed', batch_id = NULL, "
                "updated_at = now() WHERE batch_id = %s AND state = 'anchored'",
                (batch_id,),
            )
            return cur.rowcount

    def nanopub_rows_in_state(
        self, state: str, *, limit: int = 200
    ) -> list[PublishRow]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_PUBLISH_COLS} FROM nanopub_publish "
                "WHERE state = %s ORDER BY updated_at ASC LIMIT %s",
                (state, limit),
            ).fetchall()
        return [_row_to_publish(r) for r in rows]

    def nanopub_set_batch(self, row_id: int, batch_id: int) -> bool:
        """Bind an anchored publish row to its batch and flip
        ``signed`` → ``anchored``. CAS."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE nanopub_publish SET batch_id = %s, state = 'anchored', "
                "updated_at = now() WHERE id = %s AND state = 'signed'",
                (batch_id, row_id),
            )
            return cur.rowcount == 1

    def nanopub_claim_publishing(
        self, row_id: int, *, artifact_id: int, trusty_uri: str, registry_url: str
    ) -> bool:
        """Short transaction 1 of a publish: CAS ``anchored`` → ``publishing``,
        stamping ``publishing_since`` and the target ``registry_url`` so a
        stuck row is detectable and resolvable. The artifact/trusty guard
        pins the exact bytes the caller preflighted. ``False`` = lost the
        race (another publish/supersede moved the row) — nothing written.
        The connection is released on return: the POST holds none."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE nanopub_publish SET state = 'publishing', "
                "publishing_since = now(), registry_url = %s, updated_at = now() "
                "WHERE id = %s AND state = 'anchored' AND artifact_id = %s "
                "AND trusty_uri = %s AND published_at IS NULL",
                (registry_url, row_id, artifact_id, trusty_uri),
            )
            return cur.rowcount == 1

    def nanopub_release_publishing(self, row_id: int) -> bool:
        """Definite POST failure: revert ``publishing`` → ``anchored``,
        clearing the claim. CAS; ``False`` = the row was not ``publishing``."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE nanopub_publish SET state = 'anchored', "
                "publishing_since = NULL, registry_url = NULL, updated_at = now() "
                "WHERE id = %s AND state = 'publishing'",
                (row_id,),
            )
            return cur.rowcount == 1

    def nanopub_publishing_rows(
        self, *, older_than: timedelta = timedelta(0)
    ) -> list[PublishRow]:
        """``publishing`` rows claimed at least ``older_than`` ago, oldest first."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_PUBLISH_COLS} FROM nanopub_publish "
                "WHERE state = 'publishing' AND publishing_since <= now() - %s::interval "
                "ORDER BY publishing_since ASC",
                (older_than,),
            ).fetchall()
        return [_row_to_publish(r) for r in rows]

    def nanopub_record_published(self, row_id: int, *, registry_url: str) -> bool:
        """Short transaction 2 of a publish: ``publishing`` → ``published``,
        stamping when and where. CAS. The registry POST itself (the one true
        point of no return) happens in :mod:`precis.nanopub.registry` between
        :meth:`nanopub_claim_publishing` and this call — a ``False`` here
        after a successful POST means the row moved mid-publish and must be
        reconciled by hand, loudly."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE nanopub_publish SET state = 'published', "
                "published_at = now(), registry_url = %s, "
                "publishing_since = NULL, updated_at = now() "
                "WHERE id = %s AND state = 'publishing'",
                (registry_url, row_id),
            )
            return cur.rowcount == 1

    # ── trust allowlist (publication-time gate) ──────────────────────

    def nanopub_allowlist(self) -> list[AllowlistEntry]:
        """Every allowlist row, open and closed windows alike — window
        checks are the caller's (deferred until OTS supplies signature
        time; the preflight requires an entry with an open window NOW)."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, identity_uri, key_fingerprint, attesting, "
                "valid_from, valid_until, note FROM nanopub_trust_allowlist "
                "ORDER BY id ASC",
            ).fetchall()
        return [
            AllowlistEntry(
                id=int(r[0]),
                identity_uri=str(r[1]),
                key_fingerprint=str(r[2]),
                attesting=bool(r[3]),
                valid_from=r[4],
                valid_until=r[5],
                note=str(r[6] or ""),
            )
            for r in rows
        ]

    def nanopub_allowlist_add(
        self,
        *,
        identity_uri: str,
        key_fingerprint: str,
        attesting: bool = False,
        note: str = "",
    ) -> int:
        """Add (or re-open/amend) one pinned (identity, fingerprint) pair.
        Upsert on the pair: adding an existing pair updates ``attesting``/
        ``note`` and clears a closed window — entries are hand-curated
        (``approvesOf`` may inform this, never drive it)."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO nanopub_trust_allowlist (identity_uri, "
                "key_fingerprint, attesting, note) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (identity_uri, key_fingerprint) DO UPDATE SET "
                "attesting = EXCLUDED.attesting, note = EXCLUDED.note, "
                "valid_until = NULL RETURNING id",
                (identity_uri, key_fingerprint, attesting, note),
            ).fetchone()
        assert row is not None
        return int(row[0])

    def nanopub_allowlist_end(self, entry_id: int) -> bool:
        """Close an entry's validity window (never DELETE — rotation does
        not invalidate old signatures, and the history is the audit)."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE nanopub_trust_allowlist SET valid_until = now() "
                "WHERE id = %s AND valid_until IS NULL",
                (entry_id,),
            )
            return cur.rowcount == 1

    # ── artifacts (append-only) ──────────────────────────────────────

    def nanopub_artifact_by_trusty(self, code_or_uri: str) -> ArtifactRow | None:
        """Artifact lookup by full trusty URI or bare ``RA…`` artifact
        code — the review surface serves by artifact code locally while
        the w3id name resolves nowhere (embargo). Exact matches only —
        the code reaches here from an unauthenticated URL path, so no
        LIKE (`%`/`_` in the input must never widen the match; the w3id
        base is fixed at mint, spec: base-URI-fixed-at-mint)."""
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_ARTIFACT_COLS} FROM nanopub_artifacts "
                "WHERE trusty_uri = %s "
                "   OR trusty_uri = 'https://w3id.org/np/' || %s "
                "LIMIT 1",
                (code_or_uri, code_or_uri),
            ).fetchone()
        return _row_to_artifact(row) if row else None

    def nanopub_insert_artifact(
        self,
        *,
        publish_id: int,
        claim_ref_id: int,
        artifact_type: str,
        trig_bytes: bytes,
        trusty_uri: str,
        aida_uri: str,
        claim_sha: str,
        signer: str,
        key_fingerprint: str,
        dois: list[str],
    ) -> int:
        with self.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO nanopub_artifacts (publish_id, claim_ref_id, "
                "artifact_type, trig_bytes, trusty_uri, aida_uri, claim_sha, "
                "signer, key_fingerprint, dois) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    publish_id,
                    claim_ref_id,
                    artifact_type,
                    trig_bytes,
                    trusty_uri,
                    aida_uri,
                    claim_sha,
                    signer,
                    key_fingerprint,
                    Jsonb(dois),
                ),
            ).fetchone()
        assert row is not None
        return int(row[0])

    def nanopub_artifact(self, artifact_id: int) -> ArtifactRow | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_ARTIFACT_COLS} FROM nanopub_artifacts WHERE id = %s",
                (artifact_id,),
            ).fetchone()
        return _row_to_artifact(row) if row else None

    def nanopub_artifacts_since(
        self, *, after_id: int = 0, limit: int = 500
    ) -> list[ArtifactRow]:
        """Audit iterator: artifacts in id order, paged by ``after_id``."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_ARTIFACT_COLS} FROM nanopub_artifacts "
                "WHERE id > %s ORDER BY id ASC LIMIT %s",
                (after_id, limit),
            ).fetchall()
        return [_row_to_artifact(r) for r in rows]

    # ── OTS batches / leaves / proofs (append-only) ──────────────────

    def nanopub_create_batch(
        self,
        *,
        merkle_root: str,
        construction: str,
        calendar_url: str,
        leaves: list[tuple[int, int, str, bytes]],
        pending_proof: bytes,
    ) -> int:
        """One transaction: batch row + every leaf + the initial
        ``pending`` proof row. ``leaves`` items are
        ``(artifact_id, leaf_index, leaf_hash, path_proof)``."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO nanopub_ots_batches (merkle_root, construction, "
                "leaf_count, calendar_url) VALUES (%s, %s, %s, %s) "
                "RETURNING id",
                (merkle_root, construction, len(leaves), calendar_url),
            ).fetchone()
            assert row is not None
            batch_id = int(row[0])
            for artifact_id, leaf_index, leaf_hash, path_proof in leaves:
                conn.execute(
                    "INSERT INTO nanopub_ots_leaves (batch_id, artifact_id, "
                    "leaf_index, leaf_hash, path_proof) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (batch_id, artifact_id, leaf_index, leaf_hash, path_proof),
                )
            conn.execute(
                "INSERT INTO nanopub_ots_proofs (batch_id, state, ots_proof) "
                "VALUES (%s, 'pending', %s)",
                (batch_id, pending_proof),
            )
        return batch_id

    def nanopub_pending_batches(self) -> list[OtsBatchRow]:
        """Batches whose *latest* proof row is still ``pending`` AND that
        still have at least one current ``nanopub_publish`` row pointing
        at them.

        A stuck-batch re-stamp (:meth:`nanopub_reopen_stuck_batch`) clears
        every row's ``batch_id`` off the old batch without touching the
        batch or its (still-pending, forever-unresolvable — the calendar
        lost the commitment) proof row: that batch is *superseded*, not
        pending work, so it must not be polled or re-alerted. See
        :meth:`nanopub_superseded_batches` for its mirror."""
        return self._batches_where(
            "latest.state = 'pending' AND EXISTS ("
            "SELECT 1 FROM nanopub_publish np WHERE np.batch_id = b.id)",
        )

    def nanopub_superseded_batches(self) -> list[OtsBatchRow]:
        """Batches whose latest proof is still ``pending`` but whose rows
        have all moved off (a re-stamp cleared every reference) — the
        mirror image of :meth:`nanopub_pending_batches`'s filter. Any
        open stuck-pending alert for one of these is stale and should
        resolve, not keep re-firing forever."""
        return self._batches_where(
            "latest.state = 'pending' AND NOT EXISTS ("
            "SELECT 1 FROM nanopub_publish np WHERE np.batch_id = b.id)",
        )

    def nanopub_upgraded_batches(self) -> list[OtsBatchRow]:
        """Batches whose latest proof is ``upgraded`` — a completed batch
        never re-enters :meth:`nanopub_pending_batches`'s poll loop, so a
        stuck-pending alert opened before a *late* calendar upgrade would
        otherwise stay open forever with nothing left to fix."""
        return self._batches_where("latest.state = 'upgraded'")

    def nanopub_batches(self, *, limit: int = 500) -> list[OtsBatchRow]:
        return self._batches_where("TRUE", limit=limit)

    def _batches_where(self, predicate: str, *, limit: int = 500) -> list[OtsBatchRow]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT b.id, b.merkle_root, b.construction, b.leaf_count, "
                "b.calendar_url, b.created_at, latest.state "
                "FROM nanopub_ots_batches b "
                "LEFT JOIN LATERAL (SELECT state FROM nanopub_ots_proofs p "
                "  WHERE p.batch_id = b.id ORDER BY p.id DESC LIMIT 1"
                ") latest ON TRUE "
                f"WHERE {predicate} ORDER BY b.id ASC LIMIT %s",
                (limit,),
            ).fetchall()
        return [
            OtsBatchRow(
                id=int(r[0]),
                merkle_root=str(r[1]),
                construction=str(r[2]),
                leaf_count=int(r[3]),
                calendar_url=str(r[4]),
                created_at=r[5],
                proof_state=r[6],
            )
            for r in rows
        ]

    def nanopub_latest_proof(self, batch_id: int) -> tuple[str, bytes] | None:
        """The batch's newest proof row as ``(state, ots_bytes)``."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT state, ots_proof FROM nanopub_ots_proofs "
                "WHERE batch_id = %s ORDER BY id DESC LIMIT 1",
                (batch_id,),
            ).fetchone()
        return (str(row[0]), bytes(row[1])) if row else None

    def nanopub_add_proof(self, batch_id: int, *, state: str, ots_proof: bytes) -> int:
        with self.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO nanopub_ots_proofs (batch_id, state, ots_proof) "
                "VALUES (%s, %s, %s) RETURNING id",
                (batch_id, state, ots_proof),
            ).fetchone()
        assert row is not None
        return int(row[0])

    def nanopub_batch_leaves(self, batch_id: int) -> list[OtsLeafRow]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, batch_id, artifact_id, leaf_index, leaf_hash, "
                "path_proof FROM nanopub_ots_leaves WHERE batch_id = %s "
                "ORDER BY leaf_index ASC",
                (batch_id,),
            ).fetchall()
        return [
            OtsLeafRow(
                id=int(r[0]),
                batch_id=int(r[1]),
                artifact_id=int(r[2]),
                leaf_index=int(r[3]),
                leaf_hash=str(r[4]),
                path_proof=bytes(r[5]),
            )
            for r in rows
        ]
