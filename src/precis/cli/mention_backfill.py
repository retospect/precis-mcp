"""Audit and fill missing graph links for resolvable stored prose mentions."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from precis.cli._common import resolve_dsn
from precis.errors import BadInput, NotFound
from precis.store._secret_scope import secret_fence
from precis.utils import draft_markup, mentions

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store import Store


@dataclass
class BackfillResult:
    scanned: Counter[str] = field(default_factory=Counter)
    missing: Counter[str] = field(default_factory=Counter)
    written: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)


def _ref_mentions(
    store: Store, conn: Connection, ref_id: int, kind: str, prose: str
) -> set[tuple[int | None, mentions.LinkTarget]]:
    # Keep the draft writer's chunk boundary, including the code exclusion.
    if kind == "draft":
        ords = store.drafts.chunk_ord_map(ref_id)
        sections: list[tuple[int | None, str]] = [(None, prose)]
        sections.extend(
            (ords[chunk.chunk_id], chunk.text)
            for chunk in store.drafts.reading_order(ref_id)
            if chunk.chunk_kind != "code" and chunk.chunk_id in ords
        )
        return {
            (pos, target)
            for pos, text in sections
            for target in draft_markup.resolve_draft_link_targets(
                store, text, exclude_ref_id=ref_id
            )
        }

    rows = conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s AND ord >= 0 "
        "AND retired_at IS NULL AND chunk_kind <> 'code' ORDER BY ord",
        (ref_id,),
    ).fetchall()
    text = "\n\n".join([prose, *(row[0] for row in rows)])
    return {
        (None, target)
        for target in mentions.resolve_link_targets(store, text, exclude_ref_id=ref_id)
    }


def _fill_missing(
    store: Store,
    conn: Connection,
    result: BackfillResult,
    kind: str,
    ref_id: int | None,
    targets: set[tuple[int | None, mentions.LinkTarget]],
    *,
    apply: bool,
    checklist_id: int | None = None,
) -> None:
    result.scanned[kind] += 1
    if not targets:
        return
    destinations = store.fetch_refs_by_ids(
        sorted({target.dst_ref_id for _, target in targets}),
        include_deleted=False,
        conn=conn,
    )
    existing = (
        {
            (edge.src_ord, edge.dst_ref_id, edge.dst_ord)
            for edge in store.links_for(ref_id, direction="out")
            if edge.src_ref_id == ref_id
        }
        if ref_id is not None
        else set()
    )
    for src_pos, target in targets:
        dst = destinations.get(target.dst_ref_id)
        if dst is None or dst.kind in mentions.NO_REFERENCE_KINDS:
            continue
        if (src_pos, target.dst_ref_id, target.dst_pos) in existing:
            continue
        # A legacy slug can resolve even when its explicit ordinal never did.
        if (
            target.dst_pos is not None
            and not conn.execute(
                "SELECT 1 FROM chunks WHERE ref_id = %s AND ord = %s "
                "AND retired_at IS NULL",
                (dst.id, target.dst_pos),
            ).fetchone()
        ):
            result.skipped[kind] += 1
            continue
        result.missing[kind] += 1
        if not apply:
            continue
        if ref_id is None:
            assert checklist_id is not None
            ref_id = store.checklist_ensure_graph_ref(checklist_id, conn=conn)
        try:
            with conn.transaction():
                store.add_link(
                    src_ref_id=ref_id,
                    src_pos=src_pos,
                    dst_ref_id=dst.id,
                    dst_pos=target.dst_pos,
                    relation=(
                        "cites"
                        if kind == "draft" and dst.kind in draft_markup.CITABLE_KINDS
                        else "related-to"
                    ),
                    meta={"auto": "mention"},
                    preserve_fingerprint=True,
                    conn=conn,
                )
        except (BadInput, NotFound):
            result.skipped[kind] += 1
        else:
            result.written[kind] += 1


def backfill_mentions(
    store: Store, *, apply: bool = False, kind: str | None = None
) -> BackfillResult:
    """Scan live sources in bounded pages and reconcile one source per transaction."""
    from precis.content import core_kind_for, stood_down

    result = BackfillResult()
    if kind == "memory" and (message := stood_down("memory", "mention backfill")):
        print(message)
        return result
    excluded = mentions.NO_REFERENCE_KINDS | {"checklist"}
    if core_kind_for("memory"):
        excluded |= {"memory"}
    # Building the fence emits the admin bypass audit warning.
    ref_fence = secret_fence("refs", path="get")
    if kind != "checklist":
        after = 0
        while True:
            with store.pool.connection() as conn:
                rows = conn.execute(
                    "SELECT ref_id FROM refs WHERE ref_id > %s "
                    "AND retired_at IS NULL AND kind <> ALL(%s) "
                    "AND (%s::text IS NULL OR kind = %s) "
                    f"AND {ref_fence} "
                    "ORDER BY ref_id LIMIT 500",
                    (
                        after,
                        sorted(excluded),
                        kind,
                        kind,
                    ),
                ).fetchall()
            if not rows:
                break
            for (after,) in rows:
                with store.atomic() as conn:
                    row = conn.execute(
                        "SELECT kind, title, meta->>'hook', meta->>'definition' "
                        "FROM refs WHERE ref_id = %s AND retired_at IS NULL "
                        f"AND {ref_fence}" + (" FOR NO KEY UPDATE" if apply else ""),
                        (after,),
                    ).fetchone()
                    if row is None:
                        continue
                    source_kind, *fields = row
                    if source_kind in excluded:
                        continue
                    # The draft title is already stored as its own chunk.
                    if source_kind == "draft":
                        fields = fields[1:]
                    prose = "\n\n".join(value for value in fields if value)
                    _fill_missing(
                        store,
                        conn,
                        result,
                        source_kind,
                        after,
                        _ref_mentions(store, conn, after, source_kind, prose),
                        apply=apply,
                    )

    if kind in (None, "checklist"):
        after = 0
        while True:
            with store.pool.connection() as conn:
                rows = conn.execute(
                    "SELECT id FROM checklists WHERE id > %s AND retired_at IS NULL "
                    "ORDER BY id LIMIT 500",
                    (after,),
                ).fetchall()
            if not rows:
                break
            for (after,) in rows:
                with store.atomic() as conn:
                    row = conn.execute(
                        "SELECT 1 FROM checklists WHERE id = %s AND retired_at IS NULL"
                        + (" FOR UPDATE" if apply else ""),
                        (after,),
                    ).fetchone()
                    if row is None:
                        continue
                    ref_id = store.checklist_graph_ref_id(after, conn=conn)
                    if (
                        ref_id is not None
                        and not conn.execute(
                            "SELECT 1 FROM refs WHERE ref_id = %s AND retired_at IS NULL "
                            f"AND {ref_fence}",
                            (ref_id,),
                        ).fetchone()
                    ):
                        continue
                    text = store.checklist_sources_text(after, conn)
                    targets = mentions.resolve_link_targets(
                        store, text, exclude_ref_id=ref_id
                    )
                    _fill_missing(
                        store,
                        conn,
                        result,
                        "checklist",
                        ref_id,
                        {(None, target) for target in targets},
                        apply=apply,
                        checklist_id=after,
                    )
    return result


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = sub.add_parser(
        "backfill-mention-links",
        help="Count missing prose mention links by kind and optionally insert them.",
    )
    parser.add_argument("--apply", action="store_true", help="Insert missing links.")
    parser.add_argument("--kind", help="Scan only this source kind.")
    parser.add_argument("--database-url", help="Override PRECIS_DATABASE_URL.")
    return parser


def run(args: argparse.Namespace) -> None:
    from precis.store import Store

    store = Store.connect(resolve_dsn(args.database_url), min_size=1, max_size=4)
    try:
        result = backfill_mentions(store, apply=args.apply, kind=args.kind)
    finally:
        store.close()
    print("kind\tscanned\tmissing\twritten\tskipped")
    for kind in sorted(result.scanned):
        print(
            f"{kind}\t{result.scanned[kind]}\t{result.missing[kind]}\t"
            f"{result.written[kind]}\t{result.skipped[kind]}"
        )
    print(
        f"total\t{result.scanned.total()}\t{result.missing.total()}\t"
        f"{result.written.total()}\t{result.skipped.total()}"
    )
