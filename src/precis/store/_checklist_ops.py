"""Store ops for the ``checklist`` kind (me693927,
slice 1) — named, versioned check ledgers with per-target accumulating
verdicts. See ``migrations/0158_checklist_kind.sql`` for the schema and
the write-ownership rules this module enforces:

- ``checklist_items`` is append-only per ``(checklist_id, name)``:
  :meth:`checklist_item_add_rev` always inserts a new row (never an
  UPDATE); "current" is derived as the highest live rev.
- ``checklist_verdicts`` is append-only: :meth:`checklist_verdict_insert`
  only ever inserts.
- ``checklist_notes`` follows the ``se_notes`` shape (name-keyed,
  append-only; :meth:`checklist_note_remove` retires rather than
  deletes).

Mixin assumes the concrete Store provides ``self.pool`` / ``self.tx``.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

_CHECKLIST_COLS = "id, name, origin, created_at, retired_at, default_for"
_ITEM_COLS = (
    "id, checklist_id, name, rev, phase, severity, decidability, "
    "prevents, applies, body, origin, target_ref_id, created_at, retired_at"
)
_VERDICT_COLS = (
    "id, target_ref_id, checklist_id, item_name, item_rev, verdict, "
    "evidence, fingerprint, checked_at, checked_by, retired_at, anchors, "
    "origin, inputs"
)
_NOTE_COLS = (
    "id, target_ref_id, checklist_id, item_name, name, kind, body, re, "
    "about, origin, created_at, retired_at"
)


def _row_to_checklist(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "name": row[1],
        "origin": row[2],
        "created_at": row[3],
        "retired_at": row[4],
        "default_for": list(row[5] or []),
    }


def _row_to_item(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "checklist_id": row[1],
        "name": row[2],
        "rev": row[3],
        "phase": row[4],
        "severity": row[5],
        "decidability": row[6],
        "prevents": row[7],
        "applies": row[8],
        "body": row[9],
        "origin": row[10],
        "target_ref_id": row[11],
        "created_at": row[12],
        "retired_at": row[13],
    }


def _row_to_verdict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "target_ref_id": row[1],
        "checklist_id": row[2],
        "item_name": row[3],
        "item_rev": row[4],
        "verdict": row[5],
        "evidence": row[6],
        "fingerprint": row[7],
        "checked_at": row[8],
        "checked_by": row[9],
        "retired_at": row[10],
        "anchors": list(row[11] or []),
        "origin": row[12],
        "inputs": dict(row[13] or {}),
    }


def _row_to_note(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "target_ref_id": row[1],
        "checklist_id": row[2],
        "item_name": row[3],
        "name": row[4],
        "kind": row[5],
        "body": row[6],
        "re": row[7],
        "about": row[8],
        "origin": row[9],
        "created_at": row[10],
        "retired_at": row[11],
    }


class ChecklistMixin:
    pool: Any
    tx: Any

    # -- checklists ------------------------------------------------------

    def checklist_get(self, name: str) -> dict[str, Any] | None:
        """A live checklist by name, or ``None``."""
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_CHECKLIST_COLS} FROM checklists "
                "WHERE name = %s AND retired_at IS NULL",
                (name,),
            ).fetchone()
        return None if row is None else _row_to_checklist(row)

    def checklist_get_by_id(self, checklist_id: int) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_CHECKLIST_COLS} FROM checklists WHERE id = %s",
                (checklist_id,),
            ).fetchone()
        return None if row is None else _row_to_checklist(row)

    def checklist_sources_text(self, checklist_id: int, conn: Connection) -> str:
        """The checklist's full mention-bearing prose, as one string."""
        items = self.checklist_items_current(checklist_id, all_targets=True, conn=conn)
        texts = [
            item[field]
            for item in items
            for field in ("name", "prevents", "applies", "body")
            if item[field]
        ]
        # The argument threads are prose too: a source named only in a
        # note body or a current verdict's evidence still grounds the
        # checklist, so it links (and dangles) like an item mention.
        texts.extend(self.checklist_note_bodies(checklist_id, conn=conn))
        texts.extend(self.checklist_verdict_evidence_texts(checklist_id, conn=conn))
        return "\n\n".join(texts)

    def checklist_graph_ref_id(
        self, checklist_id: int, *, conn: Connection | None = None
    ) -> int | None:
        sql = "SELECT ref_id FROM checklist_graph_refs WHERE checklist_id = %s"
        if conn is not None:
            row = conn.execute(sql, (checklist_id,)).fetchone()
        else:
            with self.pool.connection() as c:
                row = c.execute(sql, (checklist_id,)).fetchone()
        return int(row[0]) if row is not None else None

    def checklist_ensure_graph_ref(
        self, checklist_id: int, *, conn: Connection | None = None
    ) -> int:
        """Allocate one graph endpoint without claiming a global cite key."""
        with nullcontext(conn) if conn is not None else self.tx() as conn:
            row = conn.execute(
                "SELECT name FROM checklists WHERE id = %s FOR UPDATE",
                (checklist_id,),
            ).fetchone()
            assert row is not None
            ref_id = self.checklist_graph_ref_id(checklist_id, conn=conn)
            if ref_id is None:
                ref = conn.execute(
                    "INSERT INTO refs (kind, title) VALUES ('checklist', %s) "
                    "RETURNING ref_id",
                    (row[0],),
                ).fetchone()
                assert ref is not None
                ref_id = ref[0]
                conn.execute(
                    "INSERT INTO checklist_graph_refs (checklist_id, ref_id) VALUES (%s, %s)",
                    (checklist_id, ref_id),
                )
            return int(ref_id)

    def checklist_create(
        self,
        *,
        name: str,
        origin: str = "local",
        default_for: list[str] | None = None,
        conn: Connection | None = None,
    ) -> dict[str, Any]:
        """Insert a new checklist row. Caller has already checked ``name``
        doesn't exist (the DB UNIQUE constraint is the backstop, not the
        primary error path — the handler wants a friendlier message).
        ``default_for`` is the kind-default assignment list (0192)."""
        sql = (
            "INSERT INTO checklists (name, origin, default_for) VALUES (%s, %s, %s) "
            f"RETURNING {_CHECKLIST_COLS}"
        )
        params = (name, origin, list(default_for or []))
        if conn is not None:
            row = conn.execute(sql, params).fetchone()
        else:
            with self.tx() as c:
                row = c.execute(sql, params).fetchone()
        assert row is not None
        return _row_to_checklist(row)

    def checklist_set_default_for(
        self,
        *,
        checklist_id: int,
        default_for: list[str],
        conn: Connection | None = None,
    ) -> None:
        """Replace the kind-default assignment list (sync owns it for
        shipped checklists — the YAML's ``default_for`` is the source)."""
        sql = "UPDATE checklists SET default_for = %s WHERE id = %s"
        if conn is not None:
            conn.execute(sql, (list(default_for), checklist_id))
        else:
            with self.tx() as c:
                c.execute(sql, (list(default_for), checklist_id))

    def checklist_list(
        self, *, q: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Live checklists, optionally name-filtered (case-insensitive
        substring)."""
        clauses = ["retired_at IS NULL"]
        params: list[Any] = []
        if q:
            clauses.append("name ILIKE %s")
            params.append(f"%{q}%")
        params.append(limit)
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_CHECKLIST_COLS} FROM checklists "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY name LIMIT %s",
                params,
            ).fetchall()
        return [_row_to_checklist(r) for r in rows]

    # -- items -------------------------------------------------------------

    def checklist_item_current(
        self, checklist_id: int, name: str
    ) -> dict[str, Any] | None:
        """The current (highest-rev, live) row for one item name, or
        ``None`` when the item has no live rev (never existed, or its
        latest rev was retired)."""
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_ITEM_COLS} FROM checklist_items "
                "WHERE checklist_id = %s AND name = %s AND retired_at IS NULL "
                "ORDER BY rev DESC LIMIT 1",
                (checklist_id, name),
            ).fetchone()
        return None if row is None else _row_to_item(row)

    def checklist_item_max_rev(
        self, checklist_id: int, name: str, *, conn: Connection | None = None
    ) -> int:
        """Highest rev ever recorded for this item name (live or retired) —
        the append-only sequence never reuses a rev number."""
        sql = (
            "SELECT COALESCE(MAX(rev), 0) FROM checklist_items "
            "WHERE checklist_id = %s AND name = %s"
        )
        if conn is not None:
            row = conn.execute(sql, (checklist_id, name)).fetchone()
        else:
            with self.pool.connection() as c:
                row = c.execute(sql, (checklist_id, name)).fetchone()
        assert row is not None
        return int(row[0])

    def checklist_items_current(
        self,
        checklist_id: int,
        *,
        target_ref_id: int | None = None,
        all_targets: bool = False,
        conn: Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Every live current-rev item, scoped to the checklist-wide items
        (``target_ref_id IS NULL``) plus any items scoped to
        ``target_ref_id`` when given. Ordered by phase (in order of first
        appearance — the checklist owns its phase sequence, the file/put
        order IS that sequence) then by the item's first-ever rev, so a
        revved item keeps its place and a new one lands at the end."""
        clauses = ["ci.retired_at IS NULL", "ci.checklist_id = %s"]
        params: list[Any] = [checklist_id]
        if not all_targets:
            if target_ref_id is None:
                clauses.append("ci.target_ref_id IS NULL")
            else:
                clauses.append("(ci.target_ref_id IS NULL OR ci.target_ref_id = %s)")
                params.append(target_ref_id)
        cols = ", ".join("ci." + c.strip() for c in _ITEM_COLS.split(", "))
        with nullcontext(conn) if conn is not None else self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM ("
                f"  SELECT DISTINCT ON (ci.name) {cols}, "
                "    (SELECT MIN(x.id) FROM checklist_items x "
                "     WHERE x.checklist_id = ci.checklist_id AND x.name = ci.name)"
                "    AS first_id "
                "  FROM checklist_items ci "
                f"  WHERE {' AND '.join(clauses)} "
                "  ORDER BY ci.name, ci.rev DESC"
                ") t ORDER BY first_id",
                params,
            ).fetchall()
        items = [_row_to_item(r) for r in rows]
        phase_rank: dict[str, int] = {}
        for it in items:
            phase_rank.setdefault(it["phase"] or "", len(phase_rank))
        items.sort(key=lambda it: phase_rank[it["phase"] or ""])
        return items

    def checklist_item_add_rev(
        self,
        *,
        checklist_id: int,
        name: str,
        rev: int,
        phase: str | None,
        severity: str,
        decidability: str,
        prevents: str | None,
        applies: str | None,
        body: str | None,
        origin: str,
        target_ref_id: int | None = None,
        conn: Connection | None = None,
    ) -> dict[str, Any]:
        """Insert a new item rev. Never updates a prior rev — the caller
        (handler or sync) has already computed ``rev`` (current max + 1)."""
        sql = (
            "INSERT INTO checklist_items "
            "(checklist_id, name, rev, phase, severity, decidability, "
            " prevents, applies, body, origin, target_ref_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            f"RETURNING {_ITEM_COLS}"
        )
        params = (
            checklist_id,
            name,
            rev,
            phase,
            severity,
            decidability,
            prevents,
            applies,
            body,
            origin,
            target_ref_id,
        )
        if conn is not None:
            row = conn.execute(sql, params).fetchone()
        else:
            with self.tx() as c:
                row = c.execute(sql, params).fetchone()
        assert row is not None
        return _row_to_item(row)

    def checklist_item_retire(
        self, *, checklist_id: int, name: str, conn: Connection | None = None
    ) -> bool:
        """Retire the current live rev of one item. Returns ``False`` when
        there was nothing live to retire."""
        sql = (
            "UPDATE checklist_items SET retired_at = now() "
            "WHERE checklist_id = %s AND name = %s AND retired_at IS NULL"
        )
        if conn is not None:
            cur = conn.execute(sql, (checklist_id, name))
        else:
            with self.tx() as c:
                cur = c.execute(sql, (checklist_id, name))
        return cur.rowcount > 0

    # -- assignments -------------------------------------------------------

    def checklist_assign(self, *, target_ref_id: int, checklist_id: int) -> bool:
        """Idempotent: ``True`` when a new assignment row was created,
        ``False`` when one was already live."""
        with self.tx() as conn:
            row = conn.execute(
                "INSERT INTO checklist_assignments (target_ref_id, checklist_id) "
                "SELECT %s, %s WHERE NOT EXISTS ("
                "  SELECT 1 FROM checklist_assignments "
                "  WHERE target_ref_id = %s AND checklist_id = %s "
                "  AND retired_at IS NULL"
                ") RETURNING id",
                (target_ref_id, checklist_id, target_ref_id, checklist_id),
            ).fetchone()
        return row is not None

    def checklist_unassign(self, *, target_ref_id: int, checklist_id: int) -> bool:
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE checklist_assignments SET retired_at = now() "
                "WHERE target_ref_id = %s AND checklist_id = %s "
                "AND retired_at IS NULL",
                (target_ref_id, checklist_id),
            )
        return cur.rowcount > 0

    def checklist_assignment_live(
        self, *, target_ref_id: int, checklist_id: int
    ) -> bool:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM checklist_assignments "
                "WHERE target_ref_id = %s AND checklist_id = %s "
                "AND retired_at IS NULL",
                (target_ref_id, checklist_id),
            ).fetchone()
        return row is not None

    def checklist_assignments_for_target(
        self, target_ref_id: int, *, target_kind: str | None = None
    ) -> list[dict[str, Any]]:
        """Every checklist assigned to a target — explicitly (a live
        ``checklist_assignments`` row) or by kind default (``target_kind``
        in ``checklists.default_for``, 0192)."""
        cols = ", ".join("c." + c.strip() for c in _CHECKLIST_COLS.split(", "))
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {cols} FROM checklists c "
                "WHERE c.retired_at IS NULL AND ("
                "  EXISTS (SELECT 1 FROM checklist_assignments ca "
                "          WHERE ca.checklist_id = c.id "
                "          AND ca.target_ref_id = %s AND ca.retired_at IS NULL)"
                "  OR %s = ANY (c.default_for)"
                ") ORDER BY c.name",
                (target_ref_id, target_kind),
            ).fetchall()
        from precis.checklist.status import default_applies

        return [
            cl
            for r in rows
            if default_applies(
                self, cl := _row_to_checklist(r), target_kind, target_ref_id
            )
            or self.checklist_assignment_live(
                target_ref_id=target_ref_id, checklist_id=cl["id"]
            )
        ]

    # -- verdicts ------------------------------------------------------------

    def checklist_verdict_insert(
        self,
        *,
        target_ref_id: int,
        checklist_id: int,
        item_name: str,
        item_rev: int,
        verdict: str,
        evidence: dict[str, Any] | None = None,
        fingerprint: str | None = None,
        checked_by: str | None = None,
        anchors: list[str] | None = None,
        origin: str = "human",
        inputs: dict[str, Any] | None = None,
    ) -> int:
        """Append one verdict row. Never updates a prior verdict — the
        ledger is the primitive, "current status" is a read-time query
        over ``checked_at DESC``. ``anchors`` names the sub-objects the
        fingerprint was narrowed to (empty = whole target).

        ``origin`` is the slice-4 lifecycle class (0213): ``human``
        verdicts are sticky — ``op='forget'`` keeps them, staleness only
        ever SHOWS; ``machine`` verdicts are disposable and forget-
        droppable. ``inputs`` is the ``{name: revision}`` consumed-input
        map a verdict records so a later revision bump marks exactly the
        verdicts that read it stale (read-time compare via the kind
        bridge's ``input_revision``)."""
        if origin not in ("human", "machine"):
            raise ValueError(
                f"checklist verdict origin {origin!r} must be 'human' or "
                "'machine' — nothing else can retire under op='forget'"
            )
        with self.tx() as conn:
            row = conn.execute(
                "INSERT INTO checklist_verdicts "
                "(target_ref_id, checklist_id, item_name, item_rev, verdict, "
                " evidence, fingerprint, checked_by, anchors, origin, inputs) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (
                    target_ref_id,
                    checklist_id,
                    item_name,
                    item_rev,
                    verdict,
                    Jsonb(evidence or {}),
                    fingerprint,
                    checked_by,
                    list(anchors or []),
                    origin,
                    Jsonb(inputs or {}),
                ),
            ).fetchone()
        assert row is not None
        return int(row[0])

    def checklist_verdicts_forget(
        self,
        *,
        target_ref_id: int,
        checklist_id: int,
        item_name: str | None = None,
        input_name: str | None = None,
    ) -> list[str]:
        """Retire every live MACHINE-origin verdict for one (target,
        checklist) — pcb-datasheet-review slice 4's ``op='forget'``:
        machine verdicts are disposable (dropped so the next pass
        re-derives them); human verdicts are never touched. ``item_name``
        narrows to one item, ``input_name`` to verdicts that consumed
        that named input (a rule/policy revision, a part fact). Returns
        the distinct item names whose verdicts were forgotten."""
        clauses = [
            "target_ref_id = %s",
            "checklist_id = %s",
            "retired_at IS NULL",
            "origin = 'machine'",
        ]
        params: list[Any] = [target_ref_id, checklist_id]
        if item_name is not None:
            clauses.append("item_name = %s")
            params.append(item_name)
        if input_name is not None:
            clauses.append("jsonb_exists(inputs, %s)")
            params.append(input_name)
        with self.tx() as conn:
            rows = conn.execute(
                "UPDATE checklist_verdicts SET retired_at = now() "
                f"WHERE {' AND '.join(clauses)} RETURNING item_name",
                params,
            ).fetchall()
        return sorted({str(r[0]) for r in rows})

    def checklist_verdict_latest(
        self, *, target_ref_id: int, checklist_id: int, item_name: str
    ) -> dict[str, Any] | None:
        """The most recently checked live verdict for one item, or
        ``None`` — "not checked"."""
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_VERDICT_COLS} FROM checklist_verdicts "
                "WHERE target_ref_id = %s AND checklist_id = %s "
                "AND item_name = %s AND retired_at IS NULL "
                "ORDER BY checked_at DESC, id DESC LIMIT 1",
                (target_ref_id, checklist_id, item_name),
            ).fetchone()
        return None if row is None else _row_to_verdict(row)

    def checklist_verdicts_latest_for_target(
        self, *, target_ref_id: int, checklist_id: int
    ) -> dict[str, dict[str, Any]]:
        """Every item's latest live verdict for one (target, checklist),
        keyed by ``item_name`` — one query for the whole status view
        instead of N."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT ON (item_name) {_VERDICT_COLS} "
                "FROM checklist_verdicts "
                "WHERE target_ref_id = %s AND checklist_id = %s "
                "AND retired_at IS NULL "
                "ORDER BY item_name, checked_at DESC, id DESC",
                (target_ref_id, checklist_id),
            ).fetchall()
        out = {}
        for r in rows:
            v = _row_to_verdict(r)
            out[v["item_name"]] = v
        return out

    def checklist_verdict_evidence_texts(
        self, checklist_id: int, *, conn: Connection | None = None
    ) -> list[str]:
        """String values in the current ledger's evidence, across targets —
        the newest live verdict per (target, item), the same row the status
        view reads. The mention sync treats this prose like the item fields:
        a source named only in a verdict's rationale still grounds the
        checklist (gr746600)."""
        sql = (
            "SELECT DISTINCT ON (target_ref_id, item_name) evidence "
            "FROM checklist_verdicts "
            "WHERE checklist_id = %s AND retired_at IS NULL "
            "ORDER BY target_ref_id, item_name, checked_at DESC, id DESC"
        )
        if conn is not None:
            rows = conn.execute(sql, (checklist_id,)).fetchall()
        else:
            with self.pool.connection() as c:
                rows = c.execute(sql, (checklist_id,)).fetchall()
        return [
            value
            for row in rows
            for value in (row[0] or {}).values()
            if isinstance(value, str) and value.strip()
        ]

    # -- notes (se_notes shape) ------------------------------------------

    def checklist_note_insert(
        self,
        *,
        target_ref_id: int,
        checklist_id: int,
        name: str,
        kind: str,
        body: str,
        item_name: str | None = None,
        re: str | None = None,
        about: list[str] | None = None,
        origin: str = "user",
    ) -> int:
        with self.tx() as conn:
            row = conn.execute(
                "INSERT INTO checklist_notes "
                "(target_ref_id, checklist_id, item_name, name, kind, body, "
                " re, about, origin) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (
                    target_ref_id,
                    checklist_id,
                    item_name,
                    name,
                    kind,
                    body,
                    re,
                    Jsonb(about or []),
                    origin,
                ),
            ).fetchone()
        assert row is not None
        return int(row[0])

    def checklist_note_remove(
        self, *, target_ref_id: int, checklist_id: int, name: str
    ) -> bool:
        """Retire (not delete) the live note(s) with this name — a genuine
        retraction, mirroring ``se_notes``'s ``remove_note``."""
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE checklist_notes SET retired_at = now() "
                "WHERE target_ref_id = %s AND checklist_id = %s AND name = %s "
                "AND retired_at IS NULL",
                (target_ref_id, checklist_id, name),
            )
        return cur.rowcount > 0

    def checklist_notes_list(
        self,
        *,
        target_ref_id: int,
        checklist_id: int,
        item_name: str | None = None,
        include_retired: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["target_ref_id = %s", "checklist_id = %s"]
        params: list[Any] = [target_ref_id, checklist_id]
        if item_name is not None:
            clauses.append("item_name = %s")
            params.append(item_name)
        if not include_retired:
            clauses.append("retired_at IS NULL")
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_NOTE_COLS} FROM checklist_notes "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at",
                params,
            ).fetchall()
        return [_row_to_note(r) for r in rows]

    def checklist_note_bodies(
        self, checklist_id: int, *, conn: Connection | None = None
    ) -> list[str]:
        """Every live note body on the checklist, across targets — the
        argument-thread prose the mention sync reads alongside the item
        fields and verdict evidence (gr746600)."""
        sql = (
            "SELECT body FROM checklist_notes "
            "WHERE checklist_id = %s AND retired_at IS NULL ORDER BY created_at"
        )
        if conn is not None:
            rows = conn.execute(sql, (checklist_id,)).fetchall()
        else:
            with self.pool.connection() as c:
                rows = c.execute(sql, (checklist_id,)).fetchall()
        return [str(r[0]) for r in rows]

    # -- generic ref resolution (any kind, not just checklist) ------------

    def checklist_resolve_ref_any_kind(
        self, ref_id: int
    ) -> tuple[int, str, str | None] | None:
        """``(ref_id, kind, title)`` for a bare numeric target, regardless
        of kind — ``get_ref`` requires the caller to already know the
        kind, which a checklist target generically doesn't."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT ref_id, kind, title FROM refs "
                "WHERE ref_id = %s AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
        return None if row is None else (row[0], row[1], row[2])


__all__ = ["ChecklistMixin"]
