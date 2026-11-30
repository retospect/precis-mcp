"""Refresh shared draft cite-gap notes at the end of a topic-classifier batch.

A full sweep sees the tags the classifier just committed. The draft's
metadata holds the current pending set so the next sweep can detect additions.
A metadata-only update preserves the draft's authored recency.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from precis.store._secret_scope import secret_fence, viewing_public_refs

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)


def run_cite_gap_pass(store: Store, *, now: datetime | None = None) -> dict[str, Any]:
    """Refresh each public draft with public corpus results."""
    with viewing_public_refs():
        return _refresh_drafts(store, now or datetime.now(UTC))


def _refresh_drafts(store: Store, now: datetime) -> dict[str, Any]:
    from precis.draft.cite_gap import (
        META_CITE_GAP_KEY,
        compute_cite_gap,
        note_line,
    )

    fence = secret_fence(path="cite-gap worker")
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id FROM refs r WHERE r.kind = 'draft' "
            f"AND r.retired_at IS NULL AND {fence} ORDER BY r.ref_id",
        ).fetchall()

    scanned = written = notified = failed = 0
    for (ref_id,) in rows:
        try:
            ref = store.get_ref(kind="draft", id=int(ref_id))
            if ref is None:
                continue
            report = compute_cite_gap(store, ref, now=now)
            scanned += 1
            pending = report.pending_ids
            prev = (ref.meta or {}).get(META_CITE_GAP_KEY) or {}
            prev_pending = sorted(int(r) for r in (prev.get("pending") or []))
            prev_covers = sorted(str(s) for s in (prev.get("covers") or []))
            if (
                prev_pending == pending
                and prev_covers == sorted(report.covers)
                and prev.get("covers_source") == report.covers_source
            ):
                continue  # no change — keep the older stamp
            new_ids = set(pending) - set(prev_pending)
            new_rows = [r for r in report.rows if r.ref_id in new_ids]
            sub: dict[str, Any] = {
                "scanned_at": now.isoformat(),
                "covers": list(report.covers),
                "covers_source": report.covers_source,
                "count": len(pending),
                "pending": pending,
            }
            if new_rows:
                sub["new"] = sorted(new_ids)
                sub["note"] = note_line(str(ref.slug or ref.id), new_rows, len(pending))
                sub["note_at"] = now.isoformat()
            with store.pool.connection() as conn:
                updated = conn.execute(
                    "UPDATE refs r SET meta = r.meta || %s "
                    "WHERE r.ref_id = %s AND r.retired_at IS NULL "
                    "AND r.updated_at = %s "
                    "AND (r.meta -> %s::text) IS NOT DISTINCT FROM %s "
                    f"AND {fence}",
                    (
                        Jsonb({META_CITE_GAP_KEY: sub}),
                        ref.id,
                        ref.updated_at,
                        META_CITE_GAP_KEY,
                        Jsonb(ref.meta[META_CITE_GAP_KEY])
                        if ref.meta and META_CITE_GAP_KEY in ref.meta
                        else None,
                    ),
                ).rowcount
            written += updated
            notified += updated if new_rows else 0
        except Exception:
            failed += 1
            log.exception("cite_gap: scan failed for draft ref_id=%s", ref_id)
    return {
        "claimed": written,
        "ok": scanned,
        "failed": failed,
        "extra": {"scanned": scanned, "notified": notified},
    }


__all__ = ["run_cite_gap_pass"]
