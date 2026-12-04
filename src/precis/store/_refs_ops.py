"""Ref-level CRUD + lexical search. Mixin on :class:`precis.store.Store`.

Ref is the hub row in the v2 schema: one row per paper/memory/todo/
conversation/oracle/.... All domain mixins ultimately touch a ref_id;
this module owns the ref rows plus the title-level lexical search
powering ``search(kind=..., q=...)`` for slug-addressed kinds.

v2 schema notes:

- ``refs.id`` renamed to ``refs.ref_id``; ``_REFS_COLS`` aliases it back
  to ``id`` so callers' tuple shape stays stable.
- ``refs.slug`` removed; slugs live in ``ref_identifiers`` with
  ``id_kind='cite_key'``. ``insert_ref`` writes the identifier row when
  ``slug is not None``; ``get_ref``/``fetch_ref_ids_by_slugs`` JOIN
  through ``ref_identifiers`` for slug lookups.
- ``refs.corpus_id`` gone (no corpus table in v2).
- ``refs.title_tsv`` gone — ``search_refs_lexical``/``count_refs_lexical``
  compute the tsv inline; Phase 3 will switch to ``chunks.tsv`` on the
  ``card_title`` chunk.

Assumes the concrete Store provides ``self.pool``
(psycopg_pool.ConnectionPool) and
``self._validate_slug_for_kind(kind, slug, conn=...)`` — declared as
class-level annotations so the mixin type-checks in isolation; resolved
at runtime by MRO against the concrete ``Store``.

Numeric creates stamp ``meta.filed_by`` here because todo, finding and other
writers override the common handler's creation path. This keeps their origin
consistent without changing callers' metadata. Writable gripe filing uses
the same collector after its SECURITY DEFINER insert (``handlers.gripe``).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Sequence
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NamedTuple, cast

from psycopg import Connection, errors
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from precis.errors import BadInput, Conflict, Gone, NotFound
from precis.hints import Hint, converted_redirect_hint, merged_redirect_hint
from precis.store._body_predicate import (
    THIN_BODY_MAX_CHUNKS,
    body_state_sql,
    has_body_sql,
    ingested_at_sql,
    read_note_sql,
    unusable_body_tag_sql,
)
from precis.store._mappers import (
    _REFS_COLS,
    _REFS_COLS_ALIASED,
    _REFS_COLS_LEN,
    _chunk_noise_clauses,
    _row_to_ref,
)
from precis.store._secret_scope import secret_fence
from precis.store._stub_predicate import (
    ACQUIRE_RESTAMP_MIN_HOURS,
    MANUAL_DOWNLOAD_ID_KINDS,
    fetchable_id_exists_sql,
    no_oa_bucket_sql,
    stub_predicate_sql,
)
from precis.store._tag_filter import (
    build_tag_filter,
    refuted_fence,
    speculative_fence,
    wiki_fence,
)
from precis.store.types import ActorSlug, Ref, ResolvedHandle, Tag
from precis.utils import gripe_order, handle_registry
from precis.utils.authors import (
    author_row_from_entry,
    entry_from_author_row,
    normalize_authors,
)
from precis.utils.callform import render_verb
from precis.utils.canon import lexical_q
from precis.utils.title_views import title_plain_sql

#: gr515227: title FTS / trigram legs read the plain view (markup and
#: LaTeX noise stripped) — titles are stored raw, so the normalisation
#: happens at query time.
_TITLE_PLAIN_SQL = title_plain_sql("r.title")

#: Terminal ``STATUS`` values a ``closed_*`` window reads when the
#: caller doesn't name a set — the gripe family closers (gr592737).
_CLOSED_VALUES_DEFAULT: tuple[str, ...] = ("done", "wontfix")


def _closed_status_at_sql(ref_alias: str = "r") -> str:
    """Scalar SQL: the set-time of the ref's newest live ``STATUS`` tag
    whose value is in the bound closed set.

    Carries one ``%s`` — the closed-value list (``ANY(%s)``). ``NULL``
    when the ref carries no live in-set status tag, so ``>=``/``<``
    comparisons drop it and ``IS NOT NULL`` reads "is closed". The
    ``max()`` is the "newest live STATUS tag in that set" rule — a
    closed → reopened → reclosed ref counts only its latest close
    (gr592737; ``replace_prefix`` deletes the old row, so the live
    row's ``ref_tags.created_at`` is that close).
    """
    return (
        "(SELECT max(rt.created_at) FROM ref_tags rt "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        f"WHERE rt.ref_id = {ref_alias}.ref_id "
        "AND t.namespace = 'STATUS' AND t.value = ANY(%s) "
        "AND (rt.expires_at IS NULL OR rt.expires_at > now()))"
    )


def _closed_window_clauses(
    closed_after: Any,
    closed_before: Any,
    closed_values: Any,
    *,
    ref_alias: str = "r",
) -> tuple[list[str], list[Any]]:
    """``(clauses, params)`` for the closed-window filter shared by
    :meth:`RefsMixin.list_refs`, :meth:`RefsMixin.count_refs` and
    :func:`filtered_ref_clauses`.

    Engaged by any of the three args; empty otherwise. A lone
    ``closed_values`` (no bounds) reads "currently closed"
    (``IS NOT NULL``); ``closed_values`` itself defaults to
    :data:`_CLOSED_VALUES_DEFAULT` once any bound engages it.
    """
    if closed_after is None and closed_before is None and closed_values is None:
        return [], []
    values = sorted(set(closed_values or _CLOSED_VALUES_DEFAULT))
    expr = _closed_status_at_sql(ref_alias)
    clauses: list[str] = []
    params: list[Any] = []
    if closed_after is not None:
        clauses.append(f"{expr} >= %s")
        params.extend([values, closed_after])
    if closed_before is not None:
        clauses.append(f"{expr} < %s")
        params.extend([values, closed_before])
    if closed_after is None and closed_before is None:
        clauses.append(f"{expr} IS NOT NULL")
        params.append(values)
    return clauses, params


if TYPE_CHECKING:
    from precis.store import Store

#: "Does this slug name a shipped skill?" — the skill handler registers its
#: probe here at import (:func:`set_skill_probe`); the store must not import
#: :mod:`precis.handlers` (import-linter: "store is the bottom layer"). Unset,
#: a skill read mints and stamps nothing (fail-soft, as with the DB down).
_SKILL_PROBE: Callable[[str], bool] | None = None

#: ``recent_refs(viewer=)`` default: resolve the acting identity (gr490266).
_ACTING_VIEWER = object()


def set_skill_probe(probe: Callable[[str], bool] | None) -> None:
    """Register the skill-existence predicate :meth:`RefsMixin._touch_skill_recalled`
    consults before minting a skill anchor row."""
    global _SKILL_PROBE
    _SKILL_PROBE = probe


#: A live prose citation of a finding hub (gr265228's audit predicate):
#: ``ord >= 0`` excludes synthesized card variants (``chunks_check``
#: reserves negative ``ord`` for those), ``c.retired_at``/``r.retired_at``
#: keep both the chunk and its owning document live — a cite stranded
#: under an already-retired document carries no operational risk. The
#: pattern (:func:`fi_cite_pattern`) is a ``[fi<id>]`` bracket or a
#: bracketed handle list holding it. Pinned cites such as ``[fi12>pc3]``
#: are not matched: a hub merge does not rewrite them and this guard does
#: not see them. Scoped to ``draft`` documents:
#: a cite is a grounding claim only in prose that is being written and
#: exported — the same token quoted in a gripe, a memory or a conv is a
#: historical record of a cite, and a retired hub stays resolvable there
#: (soft-delete + the merge's ``refines`` edge). Measured 2026-10-09: the
#: fi449493 → fi192855 merge was blocked by three such quotes in a done
#: gripe and a memory, with no live draft cite left (gr477211).
_LIVE_FI_CITERS_SQL = (
    "SELECT c.chunk_id, c.ref_id, r.kind "
    "FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
    "WHERE c.retired_at IS NULL AND c.ord >= 0 AND r.retired_at IS NULL "
    "AND r.kind = 'draft' "
    "AND c.text ~ %s "
    "ORDER BY c.ref_id, c.chunk_id "
    "LIMIT 25"
)


CITE_HANDLE = r"[a-z]{2}\d+"

#: One separator of a bracketed handle list (``[fi12, fi34]``, ``[fi12 and
#: fi34]``): the shorthand the exporters explode
#: (``precis.export._provenance_strip._HANDLE_LIST``).
CITE_LIST_SEP = r"(?:\s*[,;]\s*|\s+(?:and|or)\s+)"


def fi_cite_pattern(ref_id: int) -> str:
    """Regex, valid for Python ``re`` and Postgres ``~`` alike, matching a
    bracket that cites ``fi<ref_id>``: alone (``[fi12]``) or as one element
    of a handle list (``[fi12, fi34]``; gr754451)."""
    return (
        rf"\[(?:{CITE_HANDLE}{CITE_LIST_SEP})*fi{ref_id}"
        rf"(?:{CITE_LIST_SEP}{CITE_HANDLE})*\]"
    )


def _refuse_if_finding_cited(conn: Connection, ref_id: int) -> None:
    """Raise :class:`~precis.errors.BadInput` when a live **draft** chunk
    still carries a bare ``[fi<ref_id>]`` cite (gr265228; draft-only
    scope since gr477211).

    Soft-deleting the finding underneath that cite doesn't remove the
    token — it keeps rendering, and a conversion agent (or a human)
    scanning the chunk for "does this already carry a grounding cite?"
    reads it as cited when the target is gone, silently un-grounding the
    prose while every census counts it done. One indexed-ish regexp
    query per delete — cheap at delete frequency.
    """
    err = finding_cited_error(conn, ref_id)
    if err is not None:
        raise err


def finding_cited_error(conn: Connection, ref_id: int) -> BadInput | None:
    """The :class:`BadInput` :func:`_refuse_if_finding_cited` would raise,
    or ``None`` when no live draft chunk cites ``[fi<ref_id>]``. Lets a
    planner (``taproot merge --dry-run``) report the refusal without
    raising or writing."""
    rows = conn.execute(_LIVE_FI_CITERS_SQL, (fi_cite_pattern(ref_id),)).fetchall()
    if not rows:
        return None
    citers: list[str] = []
    for chunk_id, doc_ref_id, kind in rows:
        doc = handle_registry.try_format(kind, doc_ref_id) or f"ref:{doc_ref_id}"
        chunk = handle_registry.try_format(kind, chunk_id, chunk=True)
        citers.append(f"{doc}~{chunk}" if chunk else f"{doc} (chunk_id={chunk_id})")
    docs = sorted({int(r[1]) for r in rows})
    shown = ", ".join(citers[:10])
    truncated = "" if len(citers) <= 10 else f", … ({len(citers) - 10} more)"
    return BadInput(
        f"fi{ref_id} is still cited by {len(rows)} live chunk(s) across "
        f"{len(docs)} document(s) — deleting it would strand the cite(s): "
        f"{shown}{truncated}",
        next=(
            f"re-point or remove each [fi{ref_id}] cite first — "
            'create {"path": "draft/edit", "id": "<doc>", "chunk_kind": "<chunk_kind>", "text": "<revised text without the cite, or citing the successor hub instead>"}'
            " — then "
            f"retry {render_verb('delete', 'finding', id=ref_id)}"
        ),
    )


def _lock_concept_cards(conn: Connection, concept_id: int) -> None:
    """Freeze this concept's incoming card writes, then lock its cards.

    A link writer locks the concept before the card. Wait for writers to
    this concept before discovering its cards, then lock cards by id so
    cascades for different concepts serialize on any shared card. The
    cascade's next statement gets a fresh snapshot after both waits.
    """
    conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = %s FOR NO KEY UPDATE", (concept_id,)
    )
    conn.execute(
        """
        SELECT a.ref_id FROM refs a
        WHERE a.kind = 'anki' AND a.retired_at IS NULL
          AND COALESCE(a.meta->>'source', '') != 'anki-foreign'
          AND NOT COALESCE((a.meta->>'readonly')::boolean, FALSE)
          AND EXISTS (
            SELECT 1 FROM links l
            WHERE (l.dst_ref_id = a.ref_id AND l.src_ref_id = %s
                   AND l.relation = 'represents')
               OR (l.src_ref_id = a.ref_id AND l.dst_ref_id = %s
                   AND l.relation = 'represented-by')
          )
        ORDER BY a.ref_id FOR NO KEY UPDATE OF a
        """,
        (concept_id, concept_id),
    ).fetchall()


def _retire_concept_cards(conn: Connection, concept_id: int) -> int:
    """Cascade a concept's retire to its precis-authored cards (gr742735).

    A card whose concept is gone has nothing left to represent: left live
    it drops off ``/anki`` (its concept join requires a live concept) and
    onto ``/learning``'s "No live concept" shelf — yet it keeps syncing to
    the Anki mirror. Retiring it with the concept lets the next
    ``anki_sync`` remove the note. Read-only foreign projections
    (``meta.source='anki-foreign'`` / ``meta.readonly``) are untouched —
    they were never pushed under a precis guid. A garden merge *re-homes*
    cards by repointing their ``represents`` links to the winner before
    the loser's retire runs, so this fires only where a live link still
    names the retiring concept. A card that also represents another
    *live* concept stays live: it still has a home —
    :func:`_lock_concept_cards` serialises the two retires so the
    "still live" read cannot miss a concurrent retire of that other
    concept.
    """
    return conn.execute(
        """
        UPDATE refs a SET retired_at = now()
        WHERE a.kind = 'anki' AND a.retired_at IS NULL
          AND COALESCE(a.meta->>'source', '') != 'anki-foreign'
          AND NOT COALESCE((a.meta->>'readonly')::boolean, FALSE)
          AND EXISTS (
            SELECT 1 FROM links l
            WHERE (l.dst_ref_id = a.ref_id AND l.src_ref_id = %s
                   AND l.relation = 'represents')
               OR (l.src_ref_id = a.ref_id AND l.dst_ref_id = %s
                   AND l.relation = 'represented-by')
          )
          AND NOT EXISTS (
            SELECT 1 FROM links l2
            JOIN refs c2 ON c2.kind = 'concept' AND c2.retired_at IS NULL
                        AND c2.ref_id <> %s
                        AND c2.ref_id = CASE WHEN l2.src_ref_id = a.ref_id
                                             THEN l2.dst_ref_id ELSE l2.src_ref_id END
            WHERE (l2.dst_ref_id = a.ref_id AND l2.relation = 'represents')
               OR (l2.src_ref_id = a.ref_id AND l2.relation = 'represented-by')
          )
        """,
        (concept_id, concept_id, concept_id),
    ).rowcount


#: ``paper_authors`` column list, in the order every SELECT/row-dict in
#: this module uses — keep :func:`_paper_author_row_to_dict` in sync.
_PAPER_AUTHOR_COLS = (
    "ref_id, position, given, middle, family, name_raw, orcid, "
    "openalex_author_id, person_ref_id, source, verified_at, updated_at"
)


def _si_cite_slug(
    conn: Connection, ref_id: int, kind: str, pdf_role: str | None
) -> str | None:
    """Parent slug to cite for a supplementary-information paper ref (see
    ``ResolvedHandle.cite_public_id``), else ``None``. The resolve SQL already
    carries ``pdf_role``, so an ordinary ref costs no extra query: the parent
    lookup runs only for a ``paper`` ref whose role is ``'supplement'``."""
    if kind != "paper" or pdf_role != "supplement":
        return None
    from precis.store.si_links import supplement_parent

    parent = supplement_parent(conn, ref_id)
    return parent[1] if parent is not None else None


class FacetSpan(NamedTuple):
    """The id/created_at span behind one ``count_refs_facets`` group —
    the "newest/oldest ref in this bucket" drill a bare count can't
    answer (gr536316's per-job_type span). ``*_ref_id`` is min/max in
    mint order (serial ids); ``*_created`` is min/max ``created_at`` —
    the two orders agree unless ``created_at`` was rewritten after the
    fact. ``None`` bounds only on an empty group, which never ships a
    row.
    """

    min_ref_id: int
    max_ref_id: int
    min_created: Any
    max_created: Any
    aggregates: tuple[tuple[float | None, int], ...] = ()


def _paper_author_row_to_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    """One ``paper_authors`` row (``_PAPER_AUTHOR_COLS`` order) → dict."""
    return {
        "ref_id": int(row[0]),
        "position": int(row[1]),
        "given": row[2],
        "middle": row[3],
        "family": row[4],
        "name_raw": row[5],
        "orcid": row[6],
        "openalex_author_id": row[7],
        "person_ref_id": int(row[8]) if row[8] is not None else None,
        "source": row[9],
        "verified_at": row[10],
        "updated_at": row[11],
    }


def _fetch_paper_author_rows(conn: Connection, ref_id: int) -> list[dict[str, Any]]:
    """This paper's ``paper_authors`` rows, ordered by byline position."""
    rows = conn.execute(
        f"SELECT {_PAPER_AUTHOR_COLS} FROM paper_authors "
        "WHERE ref_id = %s ORDER BY position",
        (ref_id,),
    ).fetchall()
    return [_paper_author_row_to_dict(r) for r in rows]


def _write_authors_projection(
    conn: Connection, ref_id: int, rows: list[dict[str, Any]]
) -> None:
    """Regenerate ``refs.authors`` jsonb from *rows* (the table is truth)."""
    projection = [entry_from_author_row(r) for r in rows]
    conn.execute(
        "UPDATE refs SET authors = %s::jsonb, updated_at = now() WHERE ref_id = %s",
        (Jsonb(projection), ref_id),
    )


def clear_acquire_unverified(conn: Connection, ref_id: int, *, by: str) -> bool:
    """Reconcile an ``acquire`` stub minted unverified once the paper is
    confirmed (gr489237): drop ``meta.acquire_unverified`` (+ its reason)
    and the ``acquire:unverified`` tag, stamping ``acquire_verified_by``
    (``s2_enrich`` / ``fetch``) and ``acquire_verified_at``. ``True`` when
    the ref carried the flag; a no-op on any other ref."""
    cur = conn.execute(
        "UPDATE refs SET meta = (meta - 'acquire_unverified' "
        "  - 'acquire_unverified_reason') || %s::jsonb, updated_at = now() "
        "WHERE ref_id = %s AND (meta->>'acquire_unverified')::boolean IS TRUE",
        (
            Jsonb(
                {
                    "acquire_verified_by": by,
                    "acquire_verified_at": datetime.now(UTC).isoformat(),
                }
            ),
            ref_id,
        ),
    )
    if cur.rowcount == 0:
        return False
    conn.execute(
        "DELETE FROM ref_tags rt USING tags t "
        "WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s "
        "  AND t.namespace = 'OPEN' AND t.value = 'acquire:unverified'",
        (ref_id,),
    )
    return True


def project_paper_authors(
    conn: Connection, ref_id: int, authors: Any, *, source: str
) -> list[dict[str, Any]]:
    """The one write choke point for a paper's byline table + jsonb
    projection (precis.utils.authors module docstring): replace
    ``paper_authors`` from *authors* (any ``refs.authors``-shaped input —
    a list of dict/str entries, or a semicolon-packed string, same
    tolerance as :func:`~precis.utils.authors.normalize_authors`), then
    regenerate ``refs.authors`` jsonb from the rows just written and log
    a ``ref_events`` ``authors_set`` row.

    Standalone (bare ``Connection``, no ``Store``) so
    :mod:`precis.ingest.db_writer`'s raw ``INSERT INTO refs`` cascade —
    which deliberately keeps Store mixins out of its loop — can call it
    right after its own insert. :meth:`RefsMixin.set_paper_authors` is
    the Store-method wrapper every other caller uses; it does the
    ``kind='paper'`` gate before delegating here, so this function itself
    trusts the caller to only invoke it for a paper.

    **Human guard**: if the paper already carries any ``source='human'``
    row and *source* is not itself ``'human'``, this is a no-op — returns
    the existing rows untouched (a byline a human corrected survives
    every later tier's re-resolution). ``cite_key``/``ref_identifiers``
    are never touched.

    Caller owns the transaction (no commit here).
    """
    # Lock the parent before reading or writing its byline, in the same
    # order as update_paper_fields and verify_paper_author.
    conn.execute("SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE", (ref_id,))
    existing = _fetch_paper_author_rows(conn, ref_id)
    if source != "human" and any(r["source"] == "human" for r in existing):
        # The caller (``update_paper_fields``) may already have written
        # the rejected byline into ``refs.authors``; re-project from the
        # human rows so table and jsonb never drift.
        _write_authors_projection(conn, ref_id, existing)
        return existing

    if isinstance(authors, str):
        raw_entries: list[Any] = [p.strip() for p in authors.split(";") if p.strip()]
    elif isinstance(authors, list):
        raw_entries = authors
    else:
        raw_entries = []

    existing_by_position = {r["position"]: r for r in existing}
    kept_positions: list[int] = []
    rows: list[dict[str, Any]] = []
    position = 0
    for entry in raw_entries:
        row = author_row_from_entry(entry, position + 1, source=source)
        if row is None:
            continue
        position += 1
        old = existing_by_position.get(position)
        if (
            source == "human"
            and old is not None
            and normalize_authors([entry_from_author_row(old)])
            == normalize_authors([entry_from_author_row(row)])
            and row["openalex_author_id"] in (None, old["openalex_author_id"])
        ):
            kept_positions.append(position)
        else:
            rows.append(row)

    conn.execute(
        "DELETE FROM paper_authors WHERE ref_id = %s AND position <> ALL(%s)",
        (ref_id, kept_positions),
    )
    for row in rows:
        person_ref_id: int | None = None
        if row["orcid"]:
            p = conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind = 'cite_key' AND id_value = %s",
                (f"orcid:{row['orcid']}",),
            ).fetchone()
            person_ref_id = int(p[0]) if p is not None else None
        conn.execute(
            "INSERT INTO paper_authors "
            "(ref_id, position, given, middle, family, name_raw, orcid, "
            " openalex_author_id, person_ref_id, source) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                ref_id,
                row["position"],
                row["given"],
                row["middle"],
                row["family"],
                row["name_raw"],
                row["orcid"],
                row["openalex_author_id"],
                person_ref_id,
                row["source"],
            ),
        )

    final_rows = _fetch_paper_author_rows(conn, ref_id)
    _write_authors_projection(conn, ref_id, final_rows)
    conn.execute(
        "INSERT INTO ref_events (ref_id, source, event, payload) "
        "VALUES (%s, %s, %s, %s::jsonb)",
        (
            ref_id,
            source,
            "authors_set",
            Jsonb({"source": source, "n": len(final_rows)}),
        ),
    )
    return final_rows


def _default_author_source(source: str) -> str:
    """``update_paper_fields``'s ``paper_authors.source`` default when the
    caller doesn't pass ``authors_source`` explicitly: the human-facing
    edit doors map to ``'human'``, every programmatic writer to
    ``'pdf'``."""
    return "human" if source in ("web-edit", "mcp-edit", "edit") else "pdf"


def _rekey_after_bibliographic_edit(
    store: Store, old: Ref, updated: Ref, source: str, conn: Connection
) -> bool:
    """Update a derived citation key in the same transaction as its inputs."""
    from precis.identity import is_byline_cite_key, make_cite_key

    old_key = old.slug or ""
    if not is_byline_cite_key(old_key, old.authors, old.year):
        return False
    if make_cite_key(old.authors, old.year) == make_cite_key(
        updated.authors, updated.year
    ):
        return False
    key = store.suggest_cite_key(
        updated.authors, updated.year, exclude_ref_id=old.id, conn=conn
    )
    if not key:
        raise BadInput(
            f"pa{old.id} needs a usable byline to regenerate {old_key!r}",
            next="set an explicit cite_key before removing the byline",
        )
    changed = store.set_ref_identifier(
        old.id, "cite_key", key, source=source, conn=conn
    )
    if not changed:
        raise BadInput(
            f"pa{old.id} could not regenerate its cite_key",
            next="set an explicit cite_key and retry the metadata edit",
        )
    store.append_event(
        old.id,
        source=source,
        event="cite_key_changed",
        payload={
            "old": old_key,
            "new": key,
            "reason": "year edit" if old.authors == updated.authors else "byline edit",
        },
        conn=conn,
    )
    return True


class RefsMixin:
    """Ref insert / get / update / delete + list + lexical search."""

    pool: ConnectionPool

    # Provided by ``TagsMixin`` on the concrete Store; declared here so
    # the retraction-cascade path in ``regrade_finding_for_retraction``
    # type-checks against the cross-mixin call. **Must be TYPE_CHECKING
    # only** — Store's MRO is (Store, RefsMixin, TagsMixin,
    # ...), so a runtime ``def add_tag`` here wins over TagsMixin's real
    # implementation and every numeric-ref put dies with
    # NotImplementedError. Filed gripe: see CHANGELOG entry for
    # migration 0005 / handler rewrite for the prior incident that
    # surfaced this.
    if TYPE_CHECKING:

        def add_tag(
            self,
            ref_id: int,
            tag: Tag,
            *,
            pos: int | None = None,
            set_by: ActorSlug = "agent",
            replace_prefix: bool = False,
            expires_at: datetime | None = None,
            system_owned_only: bool = False,
            conn: Connection | None = None,
        ) -> None: ...

        # Provided by the concrete Store (store.py); declared here so the
        # merged-handle redirect in ``resolve_handle`` type-checks its emit.
        def emit_hint(self, hint: Hint) -> None: ...

        # Provided by the concrete Store (store.py) — validates the
        # ``slug vs None`` rule per kind (numeric kinds reject non-None
        # slugs, slug kinds require a slug).
        def _validate_slug_for_kind(
            self,
            kind: str,
            slug: str | None,
            *,
            conn: Connection | None = None,
        ) -> None: ...

    def insert_ref(
        self,
        *,
        kind: str,
        slug: str | None,
        title: str,
        provider: str | None = None,
        meta: dict[str, Any] | None = None,
        authors: list[dict[str, Any]] | None = None,
        year: int | None = None,
        auto_refresh_days: int | None = None,
        parent_id: int | None = None,
        prio: int | None = None,
        owner_login: str | None = None,
        authors_source: str | None = None,
        conn: Connection | None = None,
    ) -> Ref:
        """Insert a ref. Slug rules: slug kinds (paper/book/oracle/conv/
        skill) require a slug; numeric kinds (todo/memory/gripe/anki)
        require ``None``. Enforced at app layer (the DB ``CHECK`` can't
        subquery the ``kinds`` reference table).

        ``authors``/``year`` are first-class ``refs`` columns; pass them
        here so bibtex/RIS/EndNote renderers see them — stashing in
        ``meta`` instead leaves the columns NULL. For ``kind='paper'``
        with a non-empty ``authors``, this also projects onto the
        ``paper_authors`` table via :meth:`set_paper_authors`
        (``authors_source`` defaults to ``'pdf'``) — the returned
        ``Ref.authors`` is therefore the table's regenerated projection,
        not necessarily the literal input. Non-paper kinds keep
        ``authors`` jsonb-only.

        ``owner_login`` (migration 0164) is the FK to ``web_users.login``
        for kinds that are inherently per-user (first consumer:
        ``anki``). ``None`` (the default) means unowned; an unknown
        login raises the DB's own FK-violation error.

        Creation attribution (``web_ref_creations``) is written through
        ``record_creation`` in the same transaction when the caller is a
        known account.

        Two-step insert in the same connection: the ``refs`` row, then
        (when ``slug is not None``) a ``ref_identifiers`` row
        (``id_kind='cite_key'``). Pass a shared ``conn`` for both to join
        an outer transaction.

        Raises :class:`~precis.errors.Conflict` when ``slug`` is held by
        a *live* ref of any kind — cite_key is a global namespace, so the
        caller's kind-scoped probe cannot see the holder. A retired
        owner's slug is reclaimed silently. Raising lets the caller's
        transaction roll the new ``refs`` row back: returning it would
        leave a live slugless orphan while the handler reports success
        (gr517405).
        """
        self._validate_slug_for_kind(kind, slug, conn=conn)

        if slug is None:
            from precis.filing_origin import stamp_meta

            meta = stamp_meta(meta, self.pool, conn=conn)

        # ``auto_refresh_days`` (migration 0011) opts the ref into
        # Model A relevance decay: weight slides from 1.0 → 0 over
        # the next N days unless refreshed via ``touch``. NULL =
        # permanent (default). Initial ``refreshed_at = now()`` so
        # the decay clock starts immediately.
        #
        # ``parent_id`` (migration 0013 / todo-tree) wires the ref
        # into a hierarchical todo graph. NULL for refs not in a
        # tree. Cycle / depth / level-gradient guards run at the
        # handler layer (see ``todo/guards.py``) before
        # this insert, so the store layer trusts the caller.
        if auto_refresh_days is not None:
            insert_sql = (
                "INSERT INTO refs "
                "(kind, title, authors, year, provider, meta, "
                " auto_refresh_days, refreshed_at, parent_id, prio, owner_login) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, now(), %s, %s, %s) "
                "RETURNING ref_id"
            )
            insert_params: tuple[Any, ...] = (
                kind,
                title,
                Jsonb(authors) if authors is not None else None,
                year,
                provider,
                Jsonb(meta or {}),
                auto_refresh_days,
                parent_id,
                prio,
                owner_login,
            )
        else:
            insert_sql = (
                "INSERT INTO refs "
                "(kind, title, authors, year, provider, meta, parent_id, prio, "
                " owner_login) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING ref_id"
            )
            insert_params = (
                kind,
                title,
                Jsonb(authors) if authors is not None else None,
                year,
                provider,
                Jsonb(meta or {}),
                parent_id,
                prio,
                owner_login,
            )

        def _do(c: Connection) -> Ref:
            row = c.execute(insert_sql, insert_params).fetchone()
            assert row is not None
            ref_id = int(row[0])
            # no handle minting — a universal handle is computed
            # from ``(kind, ref_id)`` on demand (handle_registry.format_handle),
            # never stored.
            if slug is not None:
                # A displaced key is RESERVED (gr521515): a value another
                # ref holds as a ``cite_key_alias`` redirect is never handed
                # to a new ref — the live cite_key would shadow the alias
                # and silently retarget every stored ``\\cite{<old>}`` /
                # ``source_handle`` onto an unrelated paper (gr646156).
                # Raising rolls the refs row back with the caller's
                # transaction; mint paths retry with an alias-aware suffix.
                alias_owner = c.execute(
                    "SELECT ref_id FROM ref_identifiers "
                    "WHERE id_kind = 'cite_key_alias' AND id_value = %s "
                    "AND ref_id <> %s",
                    (slug, ref_id),
                ).fetchone()
                if alias_owner is not None:
                    raise Conflict(
                        f"slug {slug!r} is held as a cite_key_alias redirect "
                        f"by ref id={int(alias_owner[0])} — a displaced key "
                        "stays reserved, it is never re-minted",
                        next=f"{render_verb('get', kind, id=str(slug))}",
                    )
                # Routing decision: every slug-addressed
                # kind uses id_kind='cite_key' uniformly so the
                # correlated subquery in ``_REFS_COLS`` resolves with a
                # single predicate.
                #
                # Reclaim-on-conflict: a slug's cite_key row is NOT released
                # when its ref is soft-deleted (soft-delete only stamps
                # ``retired_at``). A plain ``DO NOTHING`` would then leave a
                # re-created same-slug ref with NO cite_key, and ``get_ref``
                # (which filters ``retired_at IS NULL`` *after* resolving the
                # slug→ref_id) would resolve the slug to the dead ref → None —
                # silently orphaning the new ref (gr201814, seen across every
                # content-addressed kind, e.g. quest candidate structures). So
                # steal the slug from a *soft-deleted* owner; a conflict with a
                # LIVE ref still no-ops (the WHERE fails), preserving the
                # one-live-ref-per-slug invariant.
                c.execute(
                    "INSERT INTO ref_identifiers "
                    "(id_kind, id_value, ref_id, source) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (id_kind, id_value) DO UPDATE "
                    "  SET ref_id = EXCLUDED.ref_id, source = EXCLUDED.source "
                    "  WHERE EXISTS ("
                    "    SELECT 1 FROM refs r "
                    "    WHERE r.ref_id = ref_identifiers.ref_id "
                    "      AND r.retired_at IS NOT NULL"
                    "  )",
                    ("cite_key", slug, ref_id, provider),
                )
                holder = c.execute(
                    "SELECT ref_id FROM ref_identifiers "
                    "WHERE id_kind = 'cite_key' AND id_value = %s",
                    (slug,),
                ).fetchone()
                # The ON CONFLICT only fires on an existing row, so
                # ``holder`` is never None: either it now points at this
                # ref, or the WHERE refused the steal because a LIVE ref
                # (any kind — cite_key is a global namespace) holds the
                # slug. Returning the new ref there would leave a live
                # slugless orphan while the handler reports success
                # (gr517405) — raise so the caller's transaction rolls
                # the refs row back with it.
                assert holder is not None
                if int(holder[0]) != ref_id:
                    holder_row = c.execute(
                        "SELECT kind FROM refs WHERE ref_id = %s",
                        (int(holder[0]),),
                    ).fetchone()
                    holder_kind = str(holder_row[0]) if holder_row else "ref"
                    raise Conflict(
                        f"slug {slug!r} is held by a live "
                        f"{holder_kind}:{slug} ref — the new {kind!r} ref "
                        "cannot take it",
                        next=f"{render_verb('get', holder_kind, id=str(slug))}",
                    )
            if kind == "paper" and authors:
                self.set_paper_authors(
                    ref_id, authors, source=authors_source or "pdf", conn=c
                )
            from precis.store._drive_state_ops import record_creation

            record_creation(c, ref_id)
            # Re-fetch the row with the full _REFS_COLS projection so
            # the returned ``Ref`` carries the slug we just wrote (and
            # the paper_authors projection, if just written).
            fresh = c.execute(
                f"SELECT {_REFS_COLS} FROM refs WHERE ref_id = %s",
                (ref_id,),
            ).fetchone()
            assert fresh is not None
            return _row_to_ref(fresh)

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def resolve_handle(
        self,
        handle: str,
        *,
        conn: Connection | None = None,
        include_retired: bool = False,
    ) -> ResolvedHandle | None:
        """Resolve a universal handle to its ref or chunk.

        The handle is computed, not stored: its 2-char type code selects a
        table + kind, the decimal body is the row's PK. A record code
        (``me5``) does a ``refs`` PK lookup; a chunk code (``pc10``) a
        ``chunks`` PK lookup (``chunk_id``/``chunk_ord`` set). The decoded
        kind is validated against the row's actual kind (a typo guard,
        e.g. ``td5`` must really be a todo). Returns ``None`` for anything
        not a well-formed, live, kind-matching handle — the caller falls
        through to legacy id resolution untouched (file-backed
        ``py``/``mi``, other-table ``tg``, legacy draft ``¶`` chunk
        handles, plain slugs, bare numerics). One exception to the
        kind-match: a ref stamped ``meta.converted_from_kind`` (the
        paper → datasheet convert door) resolves under its NEW kind
        with ``redirected_from`` set — the old-kind handle keeps
        working so stored text references don't break (gr515477).

        Mention comparisons and unlink can opt into resolving retired rows.
        """
        parsed = handle_registry.parse(handle)
        if parsed is None:
            return None
        kind, is_chunk, pk = parsed
        if is_chunk:
            return self._resolve_chunk_handle(
                pk, kind, conn=conn, include_retired=include_retired
            )
        sql = (
            "SELECT r.kind, "
            "(SELECT id_value FROM ref_identifiers ri "
            " WHERE ri.ref_id = r.ref_id AND ri.id_kind = 'cite_key' "
            " ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug, r.pdf_role, "
            "r.meta->>'converted_from_kind' "
            "FROM refs r WHERE r.ref_id = %s AND "
            + ("" if include_retired else "r.retired_at IS NULL AND ")
            + secret_fence("r", path="resolve")
        )

        def _do(c: Connection) -> ResolvedHandle | None:
            row = c.execute(sql, (pk,)).fetchone()
            if row is None:
                # Merged / superseded? Follow ``meta.superseded_by`` to the
                # live survivor and redirect there transparently (universal handles
                # handles outlive a dedup merge). ``redirected_from`` carries
                # the original handle so the caller can nudge the agent.
                original = c.execute(
                    "SELECT kind, meta->>'converted_from_kind' "
                    "FROM refs WHERE ref_id = %s",
                    (pk,),
                ).fetchone()
                if original is None or kind not in (original[0], original[1]):
                    return None
                address = self.follow_supersede_address(pk, conn=c)
                parsed_target = handle_registry.parse(address) if address else None
                if parsed_target is None:
                    return None
                if parsed_target[1]:
                    target = self._resolve_chunk_handle(
                        parsed_target[2], parsed_target[0], conn=c
                    )
                    if target is None or (kind != "memory" and target.kind != kind):
                        return None
                    old_handle = handle_registry.normalize(handle)
                    self.emit_hint(merged_redirect_hint(old_handle, str(address)))
                    return replace(target, redirected_from=old_handle)
                survivor = parsed_target[2]
                row = c.execute(sql, (survivor,)).fetchone()
                if row is None:
                    return None
                row_kind, slug = str(row[0]), row[1]
                old_handle = handle_registry.normalize(handle)
                if row_kind != kind:
                    # The survivor was itself converted after the merge
                    # (pa<loser> -> survivor now a datasheet): the same
                    # converted_from_kind redirect applies.
                    if kind != "memory" and (row[3] or "") != kind:
                        return None
                    self.emit_hint(
                        merged_redirect_hint(
                            old_handle,
                            handle_registry.format_handle(row_kind, survivor),
                        )
                    )
                    return ResolvedHandle(
                        ref_id=survivor,
                        kind=row_kind,
                        public_id=slug if slug is not None else str(survivor),
                        cite_public_id=_si_cite_slug(c, survivor, row_kind, row[2]),
                        redirected_from=old_handle,
                    )
                public_id = slug if slug is not None else str(survivor)
                # Nudge the agent to adopt the survivor handle. Fires for every
                # resolve of a merged record handle in a request scope (get,
                # link=, citation source_handle, exclude=, …) — one wiring, all
                # paths — and no-ops on worker paths.
                self.emit_hint(
                    merged_redirect_hint(
                        old_handle, handle_registry.format_handle(row_kind, survivor)
                    )
                )
                return ResolvedHandle(
                    ref_id=survivor,
                    kind=row_kind,
                    public_id=public_id,
                    redirected_from=old_handle,
                )
            row_kind, slug = str(row[0]), row[1]
            if row_kind != kind:
                # A converted ref keeps its ref_id, so the old-kind
                # handle (pa<id> after paper -> datasheet) still
                # resolves — with a nudge to adopt the new handle.
                if (row[3] or "") != kind:
                    return None  # prefix/kind mismatch — not this handle
                old_handle = handle_registry.normalize(handle)
                self.emit_hint(
                    converted_redirect_hint(
                        old_handle,
                        handle_registry.format_handle(row_kind, pk),
                    )
                )
                return ResolvedHandle(
                    ref_id=pk,
                    kind=row_kind,
                    public_id=slug if slug is not None else str(pk),
                    cite_public_id=_si_cite_slug(c, pk, row_kind, row[2]),
                    redirected_from=old_handle,
                )
            if kind == "checklist":
                # Graph endpoints have no global cite key. The checklist
                # handler still addresses definitions by registry name.
                checklist = c.execute(
                    "SELECT cl.name FROM checklist_graph_refs cg "
                    "JOIN checklists cl ON cl.id = cg.checklist_id "
                    "WHERE cg.ref_id = %s"
                    + ("" if include_retired else " AND cl.retired_at IS NULL"),
                    (pk,),
                ).fetchone()
                if checklist is None:
                    return None
                slug = checklist[0]
            public_id = slug if slug is not None else str(pk)
            return ResolvedHandle(
                ref_id=pk,
                kind=row_kind,
                public_id=public_id,
                cite_public_id=_si_cite_slug(c, pk, row_kind, row[2]),
            )

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def follow_supersede(
        self, ref_id: int, *, conn: Connection | None = None, _cap: int = 8
    ) -> int | None:
        """Follow ``meta.superseded_by`` from a soft-deleted ref to its live
        survivor, or ``None`` if the ref isn't a superseded tombstone (or the
        chain dead-ends / cycles).

        The tombstone→replacement pointer is written on merge by
        ``ingest/dedup.py`` (paper dedup), ``ingest/add.py`` (orphan stubs) and
        memory consolidation, so this one follow works across every kind.
        Chains (A→B→C) are walked up to ``_cap`` hops with a seen-set guard.
        """

        address = self.follow_supersede_address(ref_id, conn=conn, _cap=_cap)
        parsed = handle_registry.parse(address) if address else None
        if parsed is None:
            return None
        if parsed[1]:
            resolved = self._resolve_chunk_handle(parsed[2], parsed[0], conn=conn)
            return resolved.ref_id if resolved is not None else None
        return parsed[2]

    def follow_supersede_address(
        self, ref_id: int, *, conn: Connection | None = None, _cap: int = 8
    ) -> str | None:
        """Resolve legacy numeric pointers and full successor addresses.

        File- and index-backed successors (md sections, python symbols)
        have no refs row: retain their full address for runtime routing
        instead of inventing a ref id. Record successors
        keep the same cycle/depth and kind checks as universal handles.
        """

        def _do(c: Connection) -> str | None:
            seen: set[int] = set()
            cur = ref_id
            expected_kind: str | None = None
            for _ in range(_cap):
                if cur in seen:
                    return None
                seen.add(cur)
                row = c.execute(
                    "SELECT retired_at, meta->>'superseded_by', kind, "
                    "meta->>'converted_from_kind' "
                    "FROM refs WHERE ref_id = %s",
                    (cur,),
                ).fetchone()
                if row is None:
                    return None
                retired_at, sup, kind, converted_from = row
                if expected_kind is not None and expected_kind not in (
                    kind,
                    converted_from,
                ):
                    return None
                if retired_at is None:
                    # Reached a live ref — it's the survivor iff we moved.
                    return (
                        handle_registry.try_format(str(kind), cur)
                        if cur != ref_id
                        else None
                    )
                if sup is None:
                    return None
                if kind == "memory" and str(sup).startswith(("md:", "python:")):
                    return str(sup)
                parsed = handle_registry.parse(str(sup))
                if parsed is not None:
                    expected_kind, is_chunk, cur = parsed
                    if cur < 1 or cur > 9223372036854775807:
                        return None
                    if is_chunk:
                        resolved = self._resolve_chunk_handle(
                            cur, expected_kind, conn=c
                        )
                        return str(sup) if resolved is not None else None
                    continue
                try:
                    cur = int(sup)
                except (TypeError, ValueError):
                    return None
                if cur < 1 or cur > 9223372036854775807:
                    return None
                expected_kind = None
            return None

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def _resolve_chunk_handle(
        self,
        chunk_id: int,
        kind: str,
        *,
        conn: Connection | None = None,
        include_retired: bool = False,
    ) -> ResolvedHandle | None:
        """Resolve a chunk handle (``chunk_id`` PK) to its chunk + owning ref.

        ``kind`` is the kind decoded from the chunk code; we confirm the
        owning ref's kind matches so e.g. ``pc10`` only resolves when chunk
        10 really belongs to a paper. A chunk whose row is gone (a body
        move re-mints ids and deletes the donor's) or lives under a
        tombstone follows the ``chunk_supersede`` map written at merge
        time (gr690836) — the same transparent redirect a record handle's
        ``meta.superseded_by`` gives, with ``redirected_from`` set so the
        caller can nudge the agent to re-pin the new handle.
        """
        sql = (
            "SELECT c.ref_id, c.ord, r.kind, "
            "(SELECT id_value FROM ref_identifiers ri "
            " WHERE ri.ref_id = r.ref_id AND ri.id_kind = 'cite_key' "
            " ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug, "
            " r.pdf_role, r.meta->>'converted_from_kind' "
            "FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
            "WHERE c.chunk_id = %s AND "
            + ("" if include_retired else "r.retired_at IS NULL AND ")
            + secret_fence("r", path="resolve")
        )

        def _lookup(c: Connection, cid: int) -> ResolvedHandle | None:
            row = c.execute(sql, (cid,)).fetchone()
            if row is None:
                return None
            ref_id, ord_, row_kind, slug = (
                int(row[0]),
                int(row[1]),
                str(row[2]),
                row[3],
            )
            if row_kind != kind:
                # Same convert-redirect as the ref path: pc<id> still
                # resolves after the owning ref went paper -> datasheet
                # (the chunk code mints dk<id> now).
                if (row[5] or "") != kind:
                    return None  # prefix/kind mismatch — not this handle
                old_handle = handle_registry.format_handle(kind, cid, chunk=True)
                self.emit_hint(
                    converted_redirect_hint(
                        old_handle,
                        handle_registry.format_handle(row_kind, cid, chunk=True),
                    )
                )
                return ResolvedHandle(
                    ref_id=ref_id,
                    kind=row_kind,
                    public_id=slug if slug is not None else str(ref_id),
                    chunk_id=cid,
                    chunk_ord=ord_,
                    cite_public_id=_si_cite_slug(c, ref_id, row_kind, row[4]),
                    redirected_from=old_handle,
                )
            public_id = slug if slug is not None else str(ref_id)
            return ResolvedHandle(
                ref_id=ref_id,
                kind=row_kind,
                public_id=public_id,
                chunk_id=cid,
                chunk_ord=ord_,
                cite_public_id=_si_cite_slug(c, ref_id, row_kind, row[4]),
            )

        def _do(c: Connection) -> ResolvedHandle | None:
            resolved = _lookup(c, chunk_id)
            if resolved is not None:
                return resolved
            # The chunk row is gone or sits under a tombstone — walk the
            # ``chunk_supersede`` map a merge/body-move wrote (gr690836).
            # Chains (a survivor merged again, ids re-minted each time)
            # follow transitively; the seen-set breaks a cycle.
            cur = chunk_id
            seen = {cur}
            for _ in range(8):
                row = c.execute(
                    "SELECT new_chunk_id FROM chunk_supersede WHERE old_chunk_id = %s",
                    (cur,),
                ).fetchone()
                if row is None:
                    return None
                cur = int(row[0])
                if cur in seen:
                    return None
                seen.add(cur)
                resolved = _lookup(c, cur)
                if resolved is not None:
                    old_handle = handle_registry.format_handle(
                        kind, chunk_id, chunk=True
                    )
                    self.emit_hint(
                        merged_redirect_hint(
                            old_handle,
                            handle_registry.format_handle(
                                resolved.kind, cur, chunk=True
                            ),
                        )
                    )
                    return replace(resolved, redirected_from=old_handle)
            return None

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def upsert_stub_paper(
        self,
        *,
        identifiers: list[tuple[str, str]],
        title: str | None = None,
        year: int | None = None,
        authors: Any = None,
        set_by: ActorSlug = "dream",
        s2_meta: dict[str, Any] | None = None,
        refuse_retired: bool = False,
        conn: Connection | None = None,
    ) -> tuple[int, bool]:
        """Idempotently find-or-mint a stub paper ref by identifier-collapse.

        A *stub* is a ``paper`` ref with no body and ``pdf_sha256 IS
        NULL``, so ``fetch_oa`` auto-claims it once it carries a
        DOI/arXiv/S2 id. Returns ``(ref_id, created)``.

        ``identifiers`` is ``[(id_kind, id_value), ...]``. Probes
        ``ref_identifiers`` for any of them first — a hit short-circuits
        to the existing ref (``created=False``), making re-acquire a
        no-op. On a miss (or none supplied), mints a ``paper`` ref with a
        fresh ``cite_key`` slug + ``meta.set_by=<set_by>``, registers
        every identifier, returns ``created=True``.
        With ``refuse_retired=True``, a retired holder raises ``Gone``
        before title validation or alias registration.

        ``s2_meta``: the mint-time S2 metadata patch
        (:func:`~precis.ingest.semantic_scholar.s2_stub_meta`), merged
        into ``refs.meta`` ONLY on a NEW mint — never retroactive onto a
        collapse hit (an existing stub is caught by ``stub_rank``'s own
        enrich pass instead). Stamping it at mint means the stub already
        carries ``meta.s2_enriched_at``, so ``stub_rank`` skips
        re-enriching it and it's immediately embedding-eligible.

        ``authors`` (same shapes ``make_cite_key`` accepts: strings or
        ``{"family"}/{"name"}/{"last"}`` dicts) seeds the cite_key with
        the real byline — a caller that already paid for an author list
        (S2/registry enrich, a .bib entry) gets ``wenckstern<yy>``
        rather than a title-word key. With no usable byline the mint
        falls back to the first *significant* title word
        (:func:`_title_key_word`), never a bare article — the
        first-word mint produced ``the<yy>`` keys that
        ``is_junk_cite_key`` flags as born-junk (gr523730).

        Mirrors ``workers/chase._resolve_or_create_stub`` but takes
        explicit identifier pairs so the gated dream ``acquire`` tool can
        reuse it (gr690614, §Acquire).

        Raises:
            Conflict: An identifier or twin DOI matches a row whose title
                conflicts with the requested title. The guard abstains on
                placeholders and refuses only when both titles have at least
                four distinct content tokens and share none.
        """
        from precis.identity import (
            PLACEHOLDER_TITLE,
            _byline_key_word,
            _title_key_word,
            arxiv_doi_aliases,
            doi_twins,
            is_placeholder_title,
            make_cite_key,
            normalize_doi,
        )
        from precis.store._identifiers_ops import _normalise_identifier

        # Canonicalise DOIs (lowercase, strip doi:/URL prefixes) so both the
        # collapse *probe* and the stored row match the trigger-lowercased form
        # — a raw `D19-1371` probe would otherwise miss its lowercased row.
        norm: list[tuple[str, str]] = []
        for _k, _v in identifiers:
            if not (_v and _v.strip()):
                continue
            if _k == "doi":
                _val = normalize_doi(_v)
            elif _k == "arxiv":
                # Same normalisation ``insert_ref_identifiers`` applies:
                # strip the arxiv:/URL spelling and any version suffix,
                # lowercase — probe and mint row match the stored form.
                _val = _normalise_identifier("arxiv", _v)
            else:
                _val = _v.strip()
            if _val:
                norm.append((_k, _val))
        # gr711568: ``arxiv:<id>`` and its DataCite DOI
        # ``10.48550/arxiv.<id>`` spell one preprint in two schemes — the
        # collapse probe must see (and a mint must register) the derived
        # alias of each, or a DOI-spelled re-ask of an arXiv-row stub
        # forks a duplicate.
        direct_count = len(norm)
        norm.extend(arxiv_doi_aliases(norm))

        def check_title(ref_id: int, held_title: str | None) -> None:
            # An identifier is strong evidence, but cannot make a corrupt
            # corpus row the requested work (gr710296). Abstain on sparse
            # titles and placeholders; refuse only disjoint, substantial
            # titles, leaving repair to an operator rather than rewriting
            # the existing paper's body, links or identity here.
            from precis.utils.title_merge import content_tokens

            if is_placeholder_title(title) or is_placeholder_title(held_title):
                return
            wanted = content_tokens(title or "")
            held = content_tokens(held_title or "")
            if min(len(wanted), len(held)) >= 4 and wanted.isdisjoint(held):
                raise Conflict(
                    f"paper identifier/title conflict on pa{ref_id}: "
                    f"requested {title!r}; stored {held_title!r}",
                    next=(
                        f"inspect {render_verb('get', 'paper', id=f'pa{ref_id}')} and its "
                        "identifiers; repair the mismatched identity before retrying"
                    ),
                )

        def _do(c: Connection) -> tuple[int, bool]:
            for i, (id_kind, id_value) in enumerate(norm):
                row = c.execute(
                    "SELECT r.ref_id, r.title, r.retired_at FROM ref_identifiers ri "
                    "JOIN refs r ON r.ref_id = ri.ref_id "
                    "WHERE ri.id_kind = %s AND ri.id_value = %s",
                    (id_kind, id_value),
                ).fetchone()
                if row is not None:
                    if refuse_retired and row[2] is not None:
                        handle = f"pa{row[0]}"
                        raise Gone(
                            f"acquire: {id_kind}:{id_value} is held by retired paper {handle}",
                            next=f"{render_verb('edit', 'paper', id=str(handle), args={'retire': False, 'reason': '<why>'})}",
                        )
                    check_title(int(row[0]), row[1])
                    if i >= direct_count:
                        # The hit came through a derived (cross-scheme)
                        # alias — fold the asked-for ids onto the held
                        # row so a same-scheme ask collapses directly
                        # next time (gr711568).
                        for _k, _v in norm[:direct_count]:
                            c.execute(
                                "INSERT INTO ref_identifiers "
                                "(id_kind, id_value, ref_id, source) "
                                "VALUES (%s, %s, %s, %s) "
                                "ON CONFLICT DO NOTHING",
                                (_k, _v, int(row[0]), set_by),
                            )
                    return int(row[0]), False

            # Twin DOIs (Wiley anie/ange): one work, two DOIs. A hit
            # collapses onto the twin's ref and registers the requested
            # DOI there as a second doi row.
            for id_kind, id_value in norm:
                if id_kind != "doi":
                    continue
                for twin in doi_twins(id_value):
                    row = c.execute(
                        "SELECT pi.ref_id, r.title FROM ref_identifiers pi "
                        "JOIN refs r ON r.ref_id = pi.ref_id "
                        "WHERE pi.id_kind = 'doi' AND pi.id_value = %s "
                        "AND r.retired_at IS NULL "
                        "ORDER BY pi.ref_id LIMIT 1",
                        (twin,),
                    ).fetchone()
                    if row is not None:
                        check_title(int(row[0]), row[1])
                        c.execute(
                            "INSERT INTO ref_identifiers "
                            "(id_kind, id_value, ref_id, source) "
                            "VALUES ('doi', %s, %s, %s) ON CONFLICT DO NOTHING",
                            (id_value, row[0], set_by),
                        )
                        return int(row[0]), False

            # Title-only fuzzy guard (dup-of-held prevention). With no
            # external identifier to collapse on, a stub for a paper we
            # ALREADY hold would mint a duplicate the identifier probe
            # can't catch — its title-derived cite_key (e.g. ``attention17``
            # off the title's first word) structurally can't collide with
            # the held paper's author key (``vaswani17``). Fuzzy-match the
            # title against *held* papers; a high-confidence hit returns
            # the held ref instead of inserting, so a title-only
            # re-acquire is idempotent too. Gated tight (held-only,
            # trigram sim >= 0.85 plus ``title_merge_refusal`` corroboration:
            # >=5 title tokens, years within 1 (a missing year needs sim
            # >= 0.95); supplied authors must agree when both sides have
            # usable bylines) so a genuinely-new paper still mints. See
            # ingest/dedup.py (Phase 3).
            if not norm and title and title.strip():
                # "Truly held" = a real, ingested copy: a pdf_sha256 AND
                # body chunks (ord >= 0). The chunk requirement is the
                # strict gate — it rules out a bare pdf_sha256 flag on a
                # never-ingested ref, so the guard only ever collapses a
                # title-only acquire onto a paper we demonstrably have.
                from precis.utils.title_merge import title_merge_refusal

                cands = c.execute(
                    "SELECT r.ref_id, r.title, r.year, r.authors, "
                    "       similarity(" + _TITLE_PLAIN_SQL + ", %s) FROM refs r "
                    "WHERE r.kind = 'paper' AND r.retired_at IS NULL "
                    "  AND r.pdf_sha256 IS NOT NULL AND r.title IS NOT NULL "
                    "  AND similarity(" + _TITLE_PLAIN_SQL + ", %s) >= 0.85 "
                    f"  AND {has_body_sql('r')} "
                    "ORDER BY similarity("
                    + _TITLE_PLAIN_SQL
                    + ", %s) DESC, r.ref_id ASC LIMIT 5",
                    (title, title, title),
                ).fetchall()
                # A bare title match is a weak signal (gr264748): fold only
                # with >=5 title tokens and a year within 1 on both sides.
                # A missing year is tolerated only at sim >= 0.95, so a
                # year-less title-only re-acquire of a held paper stays
                # idempotent. Check the caller's byline when supplied.
                for cid, ctitle, cyear, cauthors, csim in cands:
                    if (
                        title_merge_refusal(
                            title,
                            year,
                            authors,
                            ctitle,
                            cyear,
                            cauthors,
                            sim=float(csim),
                            unknown_year_min_sim=0.95,
                        )
                        is None
                    ):
                        return int(cid), False

            # No collapse hit — mint a stub. The cite_key seeds on the
            # real byline when one is known (``make_cite_key``'s own
            # person/org walk); with no usable byline the first
            # *significant* title word seeds instead — never a bare
            # article, so the mint can't be born junk-shaped
            # (``the<yy>``, gr523730). Alias rows count as taken
            # (gr521515): a displaced key is reserved.
            key_authors = authors
            if not _byline_key_word(key_authors):
                key_authors = [{"family": _title_key_word(title) or "anon"}]
            base = make_cite_key(key_authors, year)
            taken_rows = c.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE id_kind IN ('cite_key', 'cite_key_alias') "
                "AND id_value LIKE %s",
                (base + "%",),
            ).fetchall()
            taken = {str(r[0]) for r in taken_rows}
            cite_key = make_cite_key(key_authors, year, taken=taken)

            initial_meta: dict[str, Any] = {**(s2_meta or {}), "set_by": set_by}
            new_ref = self.insert_ref(
                kind="paper",
                slug=cite_key,
                title=title or PLACEHOLDER_TITLE,
                year=year,
                meta=initial_meta,
                conn=c,
            )
            # Mint registers only what the caller resolved — the derived
            # cross-scheme spellings exist for the collapse probe and the
            # hit-fold, not as rows of their own (a fresh arXiv mint does
            # not acquire a ``doi`` row; the DOI lands when a DOI-spelled
            # ask actually converges — gr711568).
            for id_kind, id_value in norm[:direct_count]:
                c.execute(
                    "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (id_kind, id_value, new_ref.id, set_by),
                )
            return int(new_ref.id), True

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def pin_stub_for_fetch(
        self,
        ref_id: int,
        *,
        conn: Connection | None = None,
        restamp_min_hours: int | None = ACQUIRE_RESTAMP_MIN_HOURS,
    ) -> bool:
        """Explicit-request fast lane: put one stub at the head of the
        fetch queue.

        An explicit acquire shouldn't wait for ``stub_rank``'s
        enrich→embed→rank cycle to assign a prio (an unranked stub sorts
        behind every ranked one in ``fetch_oa``'s claim order). Pins
        ``prio=1`` with ``meta.prio_by='acquire'`` (``stub_rank``'s
        never-clobber guard respects this, so it survives re-ranks) and
        stamps ``meta.oa_requeued.at=now()`` — ``claim_stubs_to_fetch``'s
        backoff bypass treats a stamp newer than the last attempt as
        "retry immediately once", so a stub deep in backoff still fetches
        next pass. The stamp is skipped (prio still re-pinned) when the
        stub already holds an *unconsumed* stamp — no ``fetcher:%`` event
        after it, so the bypass is still armed. A fresh mint always
        stamps.

        ``restamp_min_hours`` is the re-stamp guard for
        **auto-discovery** re-requests (quest lit-fetch's periodic
        re-acquire): with the default, a stub whose newest fetcher event
        is under 24 h old keeps its (consumed) stamp rather than re-arm
        the bypass — a churn that would re-run the same cascade that
        just answered (gr453859). Explicit asks
        (``put(kind='paper')``/``acquire``) pass ``None``: an agent or
        human re-requesting a tracked stub always stamps and earns one
        retry on the next pass, whatever the last attempt's age
        (gr510430 — the 24 h guard silently ate explicit re-requests,
        leaving the stub parked while the reply claimed "pinned").

        Auto-discovered stubs (chase/watch/orcid/draft-import/
        finding-acquire) deliberately skip this, flowing through
        ``stub_rank``'s relevance prio instead. No-ops (``False``) unless
        the ref is a live paper stub (``pdf_sha256 IS NULL``).
        """

        def _do(c: Connection) -> bool:
            cur = c.execute(
                """
                UPDATE refs r
                   SET prio = 1,
                       meta = r.meta || jsonb_build_object('prio_by', 'acquire')
                           || CASE
                                WHEN fe.last_ts > now() - make_interval(hours => %s::int)
                                THEN '{}'::jsonb
                                WHEN (r.meta #>> '{oa_requeued,at}')::timestamptz
                                     > COALESCE(fe.last_ts, '-infinity'::timestamptz)
                                THEN '{}'::jsonb
                                ELSE jsonb_build_object(
                                    'oa_requeued',
                                    jsonb_build_object('at', now(), 'by', 'acquire')
                                )
                              END,
                       updated_at = now()
                  FROM (SELECT max(ts) AS last_ts FROM ref_events
                         WHERE ref_id = %s AND starts_with(source, 'fetcher:')) fe
                 WHERE r.ref_id = %s AND r.kind = 'paper'
                   AND r.pdf_sha256 IS NULL AND r.retired_at IS NULL
                """,
                (restamp_min_hours, ref_id, ref_id),
            )
            return cur.rowcount == 1

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def stub_backlog(
        self,
        *,
        kind: str = "paper",
        limit: int = 50,
        offset: int = 0,
        awaiting: bool = False,
        id_kinds: tuple[str, ...] = ("doi", "arxiv", "s2"),
        sort: Literal["oldest-request", "last-tried"] = "oldest-request",
        no_oa: bool = False,
        exhausted: bool = False,
        q: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        include_ref_ids: Iterable[int] | None = None,
        exclude_ref_ids: Iterable[int] | None = None,
    ) -> list[dict[str, Any]]:
        """The "papers we still need to get" backlog.

        ``kind='datasheet'`` (gr520099) lists the *manual-fill* stubs
        instead: bodiless datasheet refs minted by
        ``put(kind='datasheet', args={'part': …, 'stub': True})``, whose
        only fill path is a named ``da<N>.pdf`` drop — no fetcher
        identifier leg applies. Rows then carry ``title`` and
        ``part_lcsc`` (``meta.part_lcsc``) for the render.

        A *stub* is a ``paper`` ref with an external identifier
        (DOI/arXiv/S2 by default) but ``pdf_sha256 IS NULL`` — chase and
        the dream ``acquire`` tool mint these for ``fetch_oa`` to
        auto-grab. Joins the **most actionable** ``fetcher:%`` outcome of
        the latest pass per ref (not the strictly-latest event: a later
        aggregator ``no_oa_version`` must not mask an earlier
        ``fetch_failed`` from the same cascade — see ``latest_event``),
        one dict per stub with a one-line ``state`` summary.

        Provenance per row: ``created_at`` (first requested),
        ``requested_by`` (``meta.set_by`` — ``dream``/``chase``/
        ``system``/``tex-import``), ``attempts`` (distinct autofetch
        *passes* — one pass writes one ``fetcher:%`` event per cascade
        leg, so events are collapsed to hour-buckets to recover pass
        count, and a bucket holding a deferral-class event —
        ``provider_wait``/``circuit_open``/``rate_limited``, our own
        refusals rather than a provider answer — is not counted, matching
        ``claim_stubs_to_fetch``'s backoff; gr510430).
        ``llm_label``/``llm_reason`` surface ``stub_rank``'s
        Tier-2 LLM band judgment (``meta.llm_label``/``meta.llm_reason``),
        empty when the stub hasn't been through that step.

        ``id_kinds`` narrows eligible external-identifier kinds (default
        ``('doi','arxiv','s2')``), validated against the fixed whitelist
        in :func:`precis.store._stub_predicate.stub_predicate_sql`
        (SQL-injection guard).

        ``sort`` orders the non-deprioritized bucket: ``prio``
        (``stub_rank``'s 1=hottest..10=coldest, ``NULL``=unranked) sorts
        first ascending, unranked last; ties break by
        ``'oldest-request'`` (default: ``created_at ASC, ref_id ASC``) or
        ``'last-tried'`` (latest fetcher-attempt ASC NULLS FIRST, then
        ``ref_id`` — powers the DOI-only never-tried chase queue).
        Inside one prio step, stubs stamped with the ranker's
        ``meta.stub_rank_pct`` order by that score descending
        (``NULL`` last) before the date tiebreak — the prio buckets are
        coarse (eighths of the score range), so the stored percentile is
        the finer order the hand-fetch lists need (gr763209). Stubs the
        ranker never scored (or that a human/acquire pin keeps out of
        its hands) carry no pct and keep the date tiebreak among
        themselves.

        In both modes, stubs marked unreachable via **both**
        ``OPEN:cant-get-uol``+``OPEN:cant-get-scholar``, or flagged
        ``OPEN:is-book``, sink to the back — nothing more to auto-try.

        Shared by ``precis stubs`` (CLI) and ``search(view='stubs'|
        'chase-queue')`` (MCP) off one query
        (``store/_stub_predicate.py``). ``awaiting=True`` restricts to
        rows the fetcher would try next pass: never attempted, or
        attempted >24h ago and not yet ``fetch_ok`` — and not in the
        cooled no-OA bucket, which is on a monthly cadence rather than
        pending. ``no_oa=True`` restricts to that bucket
        (:func:`no_oa_bucket_sql`: at least ``NO_OA_MIN_PASSES`` passes,
        every fetcher event ``no_oa_version``); the buy-list shape of it
        is :meth:`manual_retrieval_list` (gr453859). ``exhausted=True``
        (gr763209) restricts to the fetch-exhausted stubs — the ones only
        a human can still get: the cooled no-OA bucket above, OR a stub
        whose latest pass's most actionable outcome was a real provider
        403 (``fetch_failed``/``api_error`` whose recorded reason is a
        publisher 403 — transient 5xx and generic download failures
        don't count; the deferral-class events ``rate_limited`` /
        ``circuit_open`` / ``provider_wait`` are our own refusals, not
        provider answers, so they don't count, matching ``attempts``).

        The remaining kwargs are the ``search(view='stubs')`` filters
        (gr608580): ``q`` narrows by *metadata* match — a stub has no
        body chunks to rank, so the leg is a ``websearch_to_tsquery``
        AND over the plain title OR a literal substring of the cite_key
        / external identifier / datasheet part number; ``since`` /
        ``until`` bound ``refs.created_at`` (when the stub was
        requested); ``include_ref_ids`` / ``exclude_ref_ids`` intersect
        / subtract explicit ref-id sets (the dispatcher's
        ``cited=``/``uncited=``/``hubbed=`` facet channel). An empty
        ``include_ref_ids`` list matches nothing — the same
        ``ANY(ARRAY[])`` semantics the cited= facet relies on.
        """
        tiebreak_sql = {
            "oldest-request": "s.created_at ASC, s.ref_id ASC",
            "last-tried": "le.ts ASC NULLS FIRST, s.ref_id ASC",
        }.get(sort)
        if tiebreak_sql is None:
            raise ValueError(f"stub_backlog: unknown sort {sort!r}")
        # `prio` (stub_rank pass; 1=hottest..10=coldest, NULL=unranked)
        # outranks the sort-specific tiebreak — every unranked stub sorts
        # to the bottom of the prio order together, where the existing
        # tiebreak still applies among them. Inside one prio step the
        # ranker's stored percentile is the finer order (gr763209):
        # unscored/pinned stubs (no pct) keep the date tiebreak, after
        # the scored ones.
        # The chase queue (sort='last-tried') keeps its never-tried-first
        # tiebreak: a scored retry must not jump a never-tried stub.
        pct_sql = "s.rank_pct DESC NULLS LAST, " if sort == "oldest-request" else ""
        order_sql = f"s.prio ASC NULLS LAST, {pct_sql}{tiebreak_sql}"
        # The view='stubs' filters (gr608580) — each an extra AND in the
        # outer WHERE, params appended in clause order.
        filter_sql: list[str] = []
        filter_params: list[Any] = []
        if since is not None:
            filter_sql.append("s.created_at >= %s")
            filter_params.append(since)
        if until is not None:
            filter_sql.append("s.created_at < %s")
            filter_params.append(until)
        if include_ref_ids is not None:
            filter_sql.append("s.ref_id = ANY(%s::bigint[])")
            filter_params.append(sorted({int(i) for i in include_ref_ids}))
        if exclude_ref_ids:
            filter_sql.append("NOT (s.ref_id = ANY(%s::bigint[]))")
            filter_params.append(sorted({int(i) for i in exclude_ref_ids}))
        if q is not None and q.strip():
            from precis.store._tags_ops import escape_like

            # Stubs have no body chunks to rank — q= is a metadata
            # match, not a search: the websearch tsquery AND over the
            # plain title, OR a literal substring of the cite_key /
            # external identifier / part number.
            needle = f"%{escape_like(q.strip())}%"
            filter_sql.append(
                "(to_tsvector('english', "
                + title_plain_sql("s.title")
                + ") @@ websearch_to_tsquery('english', %s) "
                "OR s.cite_key ILIKE %s ESCAPE '\\' "
                "OR s.identifier ILIKE %s ESCAPE '\\' "
                "OR s.part_lcsc ILIKE %s ESCAPE '\\')"
            )
            filter_params.extend([lexical_q(q), needle, needle, needle])
        filters_sql = "".join(f"\n               AND {clause}" for clause in filter_sql)
        sql = f"""
            WITH stubs AS (
                SELECT r.ref_id,
                       -- collapse >1 same-kind row (PK is (id_kind,id_value),
                       -- so a bare scalar subquery raises CardinalityViolation
                       -- on a dedup-merged ref); the cite_key pick is the
                       -- canonical first-minted one (gr763051).
                       (SELECT id_value FROM ref_identifiers
                         WHERE ref_id = r.ref_id AND id_kind = 'cite_key'
                         ORDER BY created_at, id_value LIMIT 1) AS cite_key,
                       COALESCE(
                         (SELECT min(id_value) FROM ref_identifiers
                           WHERE ref_id = r.ref_id AND id_kind = 'doi'),
                         (SELECT 'arxiv:' || min(id_value) FROM ref_identifiers
                           WHERE ref_id = r.ref_id AND id_kind = 'arxiv'),
                         (SELECT 's2:' || min(id_value) FROM ref_identifiers
                           WHERE ref_id = r.ref_id AND id_kind = 's2')
                       ) AS identifier,
                       r.created_at,
                       r.meta->>'set_by' AS requested_by,
                       r.prio AS prio,
                       r.meta->>'llm_label' AS llm_label,
                       r.meta->>'llm_reason' AS llm_reason,
                       r.meta->>'prio_by' AS prio_by,
                       -- The ranker's stored score percentile (gr763209) —
                       -- free-form meta, so the cast is regex-guarded
                       -- rather than trusting every writer's shape.
                       CASE
                         WHEN r.meta->>'stub_rank_pct'
                              ~ '^(0([.][0-9]{{1,16}})?|1([.]0{{1,16}})?)$'
                         THEN (r.meta->>'stub_rank_pct')::float8
                       END AS rank_pct,
                       r.title,
                       r.meta->>'part_lcsc' AS part_lcsc
                  FROM refs r
                 WHERE {stub_predicate_sql("r", id_kinds, kind=kind)}
            ),
            latest_event AS (
                -- Not the strictly-latest event: the most *actionable*
                -- outcome of the latest pass. A cascade fires many legs in
                -- one pass, so a later aggregator ``no_oa_version`` (e.g. a
                -- paid-cache miss run last) would otherwise clobber an
                -- earlier ``fetch_failed`` on a deterministic identifier
                -- route (arxiv/publisher) — which means "a known green copy
                -- exists, the download just blipped", not "no OA anywhere".
                -- Surfacing the false ``no_oa_version`` nearly sent an
                -- operator to pay a publisher for a free paper. So restrict
                -- to the latest pass (the max-ts hour-bucket) and rank
                -- fetch_ok > "a URL was found but the download failed" >
                -- other > no_oa_version; ts DESC only breaks ties.
                SELECT DISTINCT ON (ref_id) ref_id, ts, source, event, payload
                  FROM ref_events e
                 WHERE source LIKE 'fetcher:%%'
                   AND date_trunc('hour', ts) = (
                         SELECT date_trunc('hour', max(e2.ts))
                           FROM ref_events e2
                          WHERE e2.ref_id = e.ref_id
                            AND e2.source LIKE 'fetcher:%%'
                   )
                 ORDER BY ref_id,
                          CASE event
                            WHEN 'fetch_ok' THEN 0
                            WHEN 'fetch_failed' THEN 1
                            WHEN 'no_oa_version' THEN 3
                            ELSE 2
                          END,
                          ts DESC
            ),
            fetch_stats AS (
                -- One fetch pass emits one event per cascade leg, so
                -- count distinct hour-buckets to recover *passes*, not
                -- leg-events — the same bucketing claim_stubs_to_fetch's
                -- backoff uses, so "N passes" means one thing everywhere.
                -- A pass holding a deferral-class event (our own refusal:
                -- limiter/breaker/gate — never a provider answer) doesn't
                -- count, same as the claim query's ``attempts``
                -- (gr500153, gr510430).
                SELECT ref_id, count(*) AS attempts
                  FROM (
                        SELECT ref_id, date_trunc('hour', ts) AS bucket,
                               bool_or(event IN ('circuit_open', 'provider_wait',
                                                 'rate_limited')) AS deferred
                          FROM ref_events
                         WHERE source LIKE 'fetcher:%%'
                         GROUP BY 1, 2
                       ) b
                 WHERE NOT b.deferred
                 GROUP BY ref_id
            ),
            deprioritized AS (
                -- Stubs to sink to the back of the backlog, set from
                -- /papers-needed's acquire flag group. Two reasons:
                --   * unreachable via BOTH manual routes
                --     (OPEN:cant-get-uol AND OPEN:cant-get-scholar) —
                --     a single route tried is not enough (HAVING = 2);
                --   * flagged a book (OPEN:is-book) — not a paper we
                --     chase through the OA fetcher at all.
                -- Either way there's nothing more to auto-try, so they
                -- shouldn't crowd out still-gettable stubs.
                SELECT rt.ref_id
                  FROM ref_tags rt
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE t.namespace = 'OPEN'
                   AND t.value IN ('cant-get-uol', 'cant-get-scholar')
                   AND (rt.expires_at IS NULL OR rt.expires_at > now())
                 GROUP BY rt.ref_id
                HAVING count(DISTINCT t.value) = 2
                UNION
                SELECT rt.ref_id
                  FROM ref_tags rt
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE t.namespace = 'OPEN'
                   AND t.value = 'is-book'
                   AND (rt.expires_at IS NULL OR rt.expires_at > now())
            )
            SELECT s.ref_id, s.cite_key, s.identifier,
                   le.ts, le.source, le.event,
                   s.created_at, s.requested_by,
                   COALESCE(fs.attempts, 0) AS attempts,
                   le.payload, s.prio, s.llm_label, s.llm_reason,
                   s.title, s.part_lcsc, s.prio_by, s.rank_pct
              FROM stubs s
              LEFT JOIN latest_event le ON le.ref_id = s.ref_id
              LEFT JOIN fetch_stats fs ON fs.ref_id = s.ref_id
              LEFT JOIN deprioritized dp ON dp.ref_id = s.ref_id
             WHERE
                CASE WHEN %s::bool THEN
                    (le.ref_id IS NULL
                     OR (le.ts < now() - INTERVAL '24 hours' AND le.event <> 'fetch_ok'))
                    AND NOT {no_oa_bucket_sql("s")}
                ELSE TRUE END
               AND (NOT %s::bool OR {no_oa_bucket_sql("s")})
               AND (NOT %s::bool OR ({no_oa_bucket_sql("s")}
                     OR (le.event IN ('fetch_failed', 'api_error')
                         AND (strpos(le.payload->>'error', '''403 ') > 0
                              OR le.payload->>'status' = '403')))){filters_sql}
             -- Deprioritized stubs (FALSE < TRUE, so ASC) last, then
             -- the requested sort within each bucket.
             ORDER BY (dp.ref_id IS NOT NULL) ASC, {order_sql}
             LIMIT %s OFFSET %s
        """
        out: list[dict[str, Any]] = []
        with self.pool.connection() as conn:
            rows = conn.execute(
                sql, (awaiting, no_oa, exhausted, *filter_params, limit, offset)
            ).fetchall()
        for row in rows:
            out.append(
                {
                    "ref_id": int(row[0]),
                    "cite_key": row[1] or "",
                    "identifier": row[2] or "",
                    "last_attempt": row[3].isoformat() if row[3] is not None else "",
                    "last_source": row[4] or "",
                    "last_event": row[5] or "",
                    "state": _stub_state_summary(row[5], row[3], row[9]),
                    "created_at": row[6].isoformat() if row[6] is not None else "",
                    "requested_by": row[7] or "",
                    "attempts": int(row[8]),
                    "prio": int(row[10]) if row[10] is not None else None,
                    "llm_label": row[11] or "",
                    "llm_reason": row[12] or "",
                    "title": row[13] or "",
                    "part_lcsc": row[14] or "",
                    "prio_by": row[15] or "",
                    "rank_pct": float(row[16]) if row[16] is not None else None,
                }
            )
        return out

    def stub_backlog_count(
        self, *, kind: str = "paper", awaiting: bool = False, no_oa: bool = False
    ) -> int:
        """Total stub count under the same filter as :meth:`stub_backlog`.

        Lets the pager show "page N of M" and a grand total instead of a
        bare next/prev probe. Shares the stub predicate with
        :meth:`stub_backlog` via :func:`stub_predicate_sql` and the cooled
        bucket via :func:`no_oa_bucket_sql`, so the two can't drift out
        of sync: ``awaiting=True`` excludes the cooled no-OA bucket,
        ``no_oa=True`` counts only it.
        """
        sql = f"""
            WITH stubs AS (
                SELECT r.ref_id
                  FROM refs r
                 WHERE {stub_predicate_sql("r", kind=kind)}
            ),
            latest_event AS (
                SELECT DISTINCT ON (ref_id) ref_id, ts, event
                  FROM ref_events
                 WHERE source LIKE 'fetcher:%%'
                 ORDER BY ref_id, ts DESC
            )
            SELECT count(*)
              FROM stubs s
              LEFT JOIN latest_event le ON le.ref_id = s.ref_id
             WHERE
                CASE WHEN %s::bool THEN
                    (le.ref_id IS NULL
                     OR (le.ts < now() - INTERVAL '24 hours' AND le.event <> 'fetch_ok'))
                    AND NOT {no_oa_bucket_sql("s")}
                ELSE TRUE END
               AND (NOT %s::bool OR {no_oa_bucket_sql("s")})
        """
        with self.pool.connection() as conn:
            row = conn.execute(sql, (awaiting, no_oa)).fetchone()
        return int(row[0]) if row else 0

    def paper_fetch_status(
        self, ref_ids: list[int], *, kind: str = "paper"
    ) -> list[dict[str, Any]]:
        """Per-ref ingest state + last fetch outcome for a set of ids.

        ``body`` is ``'full-text'`` (a live non-card, non-``references``
        body chunk exists), ``'thin-text'`` (those chunks exist but
        number at most :data:`THIN_BODY_MAX_CHUNKS` AND the newest
        fetcher event is ``no_oa_version`` — an abstract or skeleton,
        not article body; gr608581), ``'card-only'`` (only ``card_*``
        chunks — abstract/title cards) or ``'stub'`` (no chunks at
        all). ``doi`` is the ref's DOI, falling back to its ``arxiv:``/
        ``s2:`` identifier when it has none (the same identifier
        preference :meth:`manual_retrieval_list` prints, so a DOI-less
        stub's row is never blank). ``title`` is the ref's stored
        ``title``. ``last_event`` / ``last_source`` / ``last_ts`` are the
        strictly newest ``fetcher:%`` ref_event (empty when never tried
        — a datasheet never has any). Ids that are not live ``kind``
        refs are simply absent from the result. ``kind='datasheet'``
        backs ``search(kind='datasheet', view='status')`` (gr520077).
        ``inbox_event`` / ``inbox_payload`` separately expose the newest inbox
        outcome so a local drop cannot change the fetcher's thin-body classification.
        One query; rows come back in ``ref_ids`` order.
        """
        if not ref_ids:
            return []
        sql = """
            SELECT r.ref_id,
                   (SELECT id_value FROM ref_identifiers
                     WHERE ref_id = r.ref_id AND id_kind = 'cite_key'
                     ORDER BY created_at, id_value LIMIT 1),
                   COALESCE(
                     (SELECT min(id_value) FROM ref_identifiers
                       WHERE ref_id = r.ref_id AND id_kind = 'doi'),
                     (SELECT 'arxiv:' || min(id_value) FROM ref_identifiers
                       WHERE ref_id = r.ref_id AND id_kind = 'arxiv'),
                     (SELECT 's2:' || min(id_value) FROM ref_identifiers
                       WHERE ref_id = r.ref_id AND id_kind = 's2')
                   ),
                   r.title,
                   r.pdf_sha256 IS NOT NULL,
                   COALESCE(c.n_full, 0), COALESCE(c.n_card, 0),
                   le.ts, le.source, le.event, inbox.event, inbox.payload
              FROM refs r
              LEFT JOIN LATERAL (
                   SELECT count(*) FILTER (WHERE ord >= 0
                                           AND chunk_kind <> 'references') AS n_full,
                          count(*) FILTER (WHERE ord < 0) AS n_card
                     FROM chunks
                    WHERE ref_id = r.ref_id AND retired_at IS NULL) c ON true
              LEFT JOIN LATERAL (
                   SELECT ts, source, event FROM ref_events
                    WHERE ref_id = r.ref_id AND source LIKE 'fetcher:%%'
                    ORDER BY ts DESC LIMIT 1) le ON true
              LEFT JOIN LATERAL (
                   SELECT event, payload FROM ref_events
                    WHERE ref_id = r.ref_id AND source = 'ingest:stub-bind'
                    ORDER BY ts DESC, event_id DESC LIMIT 1) inbox ON true
             WHERE r.ref_id = ANY(%s) AND r.kind = %s
               AND r.retired_at IS NULL
        """
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (list(ref_ids), kind)).fetchall()
        by_id: dict[int, dict[str, Any]] = {}
        for (
            rid,
            cite,
            doi,
            title,
            has_pdf,
            n_full,
            n_card,
            ts,
            src,
            ev,
            inbox_event,
            inbox_payload,
        ) in rows:
            if 0 < n_full <= THIN_BODY_MAX_CHUNKS and ev == "no_oa_version":
                body = "thin-text"
            elif n_full:
                body = "full-text"
            elif n_card:
                body = "card-only"
            else:
                body = "stub"
            by_id[int(rid)] = {
                "ref_id": int(rid),
                "cite_key": cite or "",
                "doi": doi or "",
                "title": title or "",
                "has_pdf": bool(has_pdf),
                "body": body,
                "full_chunks": int(n_full),
                "last_ts": ts.isoformat() if ts is not None else "",
                "last_source": src or "",
                "last_event": ev or "",
                "inbox_event": inbox_event or "",
                "inbox_payload": inbox_payload or {},
            }
        return [by_id[i] for i in dict.fromkeys(ref_ids) if i in by_id]

    def paper_ingest_rate(self, *, since: datetime) -> list[tuple[Any, int, int]]:
        """Per-UTC-day paper landings since ``since``: ``(day, full, card)``.

        ``full`` counts papers whose *first* full-text chunk (``ord >= 0``,
        ``chunk_kind <> 'references'``) was created that day; ``card`` counts
        papers *created* that day that hold only ``card_*`` chunks right now
        (a later PDF ingest moves them to a ``full`` day). Days with neither
        are absent; newest day first.
        """
        sql = """
            WITH recent AS (
                SELECT DISTINCT ref_id FROM chunks
                 WHERE created_at >= %(since)s AND ord >= 0
                   AND chunk_kind <> 'references' AND retired_at IS NULL
            ),
            ft AS (
                SELECT c.ref_id, min(c.created_at) AS ts
                  FROM chunks c JOIN recent USING (ref_id)
                 WHERE c.ord >= 0 AND c.chunk_kind <> 'references'
                   AND c.retired_at IS NULL
                 GROUP BY c.ref_id
            ),
            full_days AS (
                SELECT (ft.ts AT TIME ZONE 'UTC')::date AS d, count(*) AS n
                  FROM ft JOIN refs r ON r.ref_id = ft.ref_id
                 WHERE r.kind = 'paper' AND r.retired_at IS NULL
                   AND ft.ts >= %(since)s
                 GROUP BY 1
            ),
            card_days AS (
                SELECT (r.created_at AT TIME ZONE 'UTC')::date AS d, count(*) AS n
                  FROM refs r
                 WHERE r.kind = 'paper' AND r.retired_at IS NULL
                   AND r.created_at >= %(since)s
                   AND EXISTS (SELECT 1 FROM chunks c WHERE c.ref_id = r.ref_id
                                AND c.ord < 0 AND c.retired_at IS NULL)
                   AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.ref_id = r.ref_id
                                    AND c.ord >= 0 AND c.chunk_kind <> 'references'
                                    AND c.retired_at IS NULL)
                 GROUP BY 1
            )
            SELECT COALESCE(f.d, k.d) AS d, COALESCE(f.n, 0), COALESCE(k.n, 0)
              FROM full_days f FULL OUTER JOIN card_days k ON f.d = k.d
             ORDER BY 1 DESC
        """
        with self.pool.connection() as conn:
            rows = conn.execute(sql, {"since": since}).fetchall()
        return [(d, int(f), int(k)) for d, f, k in rows]

    def datasheet_ingest_list(
        self, *, since: datetime, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Datasheet refs created since ``since``, newest first (gr520077).

        Backs ``search(kind='datasheet', view='ingest')`` — the per-ref
        listing a paper's per-day rate view can't answer: handle, title,
        the part it documents (``meta.part_lcsc``), live body-chunk
        count (a stub reads 0), provenance (``meta.source_url``) and
        ``created_at``.
        """
        sql = """
            SELECT r.ref_id,
                   (SELECT id_value FROM ref_identifiers
                     WHERE ref_id = r.ref_id AND id_kind = 'cite_key'
                     ORDER BY created_at, id_value LIMIT 1),
                   r.title,
                   r.meta->>'part_lcsc',
                   r.meta->>'source_url',
                   r.created_at,
                   COALESCE(c.n, 0)
              FROM refs r
              LEFT JOIN LATERAL (
                   SELECT count(*) AS n FROM chunks
                    WHERE ref_id = r.ref_id AND ord >= 0
                      AND retired_at IS NULL) c ON true
             WHERE r.kind = 'datasheet' AND r.retired_at IS NULL
               AND r.created_at >= %s
             ORDER BY r.created_at DESC, r.ref_id DESC
             LIMIT %s
        """
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (since, limit)).fetchall()
        return [
            {
                "ref_id": int(r[0]),
                "cite_key": r[1] or "",
                "title": r[2] or "",
                "part_lcsc": r[3] or "",
                "source_url": r[4] or "",
                "created_at": r[5].isoformat() if r[5] is not None else "",
                "chunks": int(r[6]),
            }
            for r in rows
        ]

    def manual_retrieval_list(
        self, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        """The cooled no-OA bucket as a buy-list a human can act on.

        One dict per stub in :func:`no_oa_bucket_sql`'s bucket, newest
        request first (``created_at DESC``): ``ref_id``, ``cite_key``,
        ``doi`` (the DOI; an arXiv/S2 stub falls back to its
        ``arxiv:``/``s2:`` identifier so the row is never blank),
        ``title``, ``year``, ``cites`` (``meta.s2_citation_count`` from
        the S2 enrichment, else OpenAlex's ``cited_by_count``, else
        ``None``), ``requested`` (ISO ``created_at``) and ``passes``.
        Backs ``precis stubs --manual`` and the ``/drive`` manual-retrieval
        section; the bucket's size is ``stub_backlog_count(no_oa=True)``
        (gr453859).
        """
        sql = f"""
            SELECT r.ref_id,
                   (SELECT id_value FROM ref_identifiers
                     WHERE ref_id = r.ref_id AND id_kind = 'cite_key'
                     ORDER BY created_at, id_value LIMIT 1) AS cite_key,
                   COALESCE(
                     (SELECT min(id_value) FROM ref_identifiers
                       WHERE ref_id = r.ref_id AND id_kind = 'doi'),
                     (SELECT 'arxiv:' || min(id_value) FROM ref_identifiers
                       WHERE ref_id = r.ref_id AND id_kind = 'arxiv'),
                     (SELECT 's2:' || min(id_value) FROM ref_identifiers
                       WHERE ref_id = r.ref_id AND id_kind = 's2')
                   ) AS doi,
                   r.title, r.year,
                   COALESCE((r.meta->>'s2_citation_count')::int,
                            (r.meta->'openalex'->>'cited_by_count')::int) AS cites,
                   r.created_at,
                   (SELECT count(DISTINCT date_trunc('hour', ts)) FROM ref_events
                     WHERE ref_id = r.ref_id AND starts_with(source, 'fetcher:')) AS passes
              FROM refs r
             WHERE {stub_predicate_sql("r")}
               AND {no_oa_bucket_sql("r")}
             ORDER BY r.created_at DESC, r.ref_id DESC
             LIMIT %s OFFSET %s
        """
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (limit, offset)).fetchall()
        return [
            {
                "ref_id": int(row[0]),
                "cite_key": row[1] or "",
                "doi": row[2] or "",
                "title": row[3] or "",
                "year": int(row[4]) if row[4] is not None else None,
                "cites": int(row[5]) if row[5] is not None else None,
                "requested": row[6].isoformat() if row[6] is not None else "",
                "passes": int(row[7]),
            }
            for row in rows
        ]

    def requeue_stubs_for_fetch(
        self,
        *,
        limit: int = 25,
        ref_ids: list[int] | None = None,
        id_kinds: tuple[str, ...] = ("doi",),
    ) -> int:
        """ "Fetch next N" — jump the top ``limit`` never-tried stubs to the
        front of the ``fetch_oa`` queue.

        Selects the same universe ``stub_backlog(id_kinds=id_kinds,
        sort='last-tried')`` surfaces at the top (no ``fetcher:%`` attempt
        yet, oldest-request-first), stamps each with ``meta.oa_requeued``
        + a ``ref_events`` row (``source='paper_reconcile'``,
        ``event='oa_requeued'``), mirroring
        :func:`precis.ingest.paper_hygiene.requeue_stranded_fetches`.
        ``fetch_oa``'s claim query orders
        ``jsonb_exists(r.meta, 'oa_requeued') DESC`` right after ``prio``,
        so a stamped stub jumps ahead within its prio band. For the
        harder "front of the entire queue" guarantee, see
        :meth:`pin_stub_for_fetch`.

        ``ref_ids`` narrows selection — the single-paper sibling of the
        batch button (``POST /papers/{ref_id}/fetch-ref``): pass a
        one-element list right after minting/reusing a stub so it jumps
        the queue immediately. ``id_kinds`` defaults to DOI-only (batch
        behaviour); the single-ref caller widens to ``arxiv``/``s2`` since
        a per-row Fetch may only carry an S2 id.

        Already-stamped stubs are excluded from selection, and the write
        only applies if the flag is still absent — idempotent against
        re-clicks/overlapping requests. Returns the count newly stamped.
        """
        extra_clause = " AND r.ref_id = ANY(%s)" if ref_ids is not None else ""
        params: list[Any] = [limit] if ref_ids is None else [ref_ids, limit]
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT r.ref_id
                  FROM refs r
                  LEFT JOIN LATERAL (
                        SELECT max(e.ts) AS last_ts
                          FROM ref_events e
                         WHERE e.ref_id = r.ref_id AND e.source LIKE 'fetcher:%%'
                  ) fe ON TRUE
                 WHERE {stub_predicate_sql("r", id_kinds)}
                   AND fe.last_ts IS NULL
                   AND NOT (r.meta ? 'oa_requeued')
                   {extra_clause}
                 ORDER BY r.created_at ASC, r.ref_id ASC
                 LIMIT %s
                """,
                params,
            ).fetchall()
            selected_ids = [int(row[0]) for row in rows]
            stamped = 0
            for ref_id in selected_ids:
                cur = conn.execute(
                    "UPDATE refs SET meta = meta || %s::jsonb "
                    "WHERE ref_id = %s AND NOT (meta ? 'oa_requeued')",
                    (
                        Jsonb({"oa_requeued": {"at": datetime.now(UTC).isoformat()}}),
                        ref_id,
                    ),
                )
                if cur.rowcount:
                    conn.execute(
                        "INSERT INTO ref_events "
                        "(ref_id, source, event, payload) "
                        "VALUES (%s, %s, %s, %s::jsonb)",
                        (
                            ref_id,
                            "paper_reconcile",
                            "oa_requeued",
                            Jsonb({"batch": True}),
                        ),
                    )
                    stamped += 1
        return stamped

    def ingest_timestamps(self, ref_id: int) -> dict[str, Any]:
        """When a ref was ingested, broken out by stage.

        Returns three tz-aware datetimes (any may be ``None``):

        * ``ref`` — ``refs.created_at`` (when the stub / ref was minted).
        * ``pdf`` — ``pdfs.ingested_at`` for the held file, joined via
          ``refs.pdf_sha256``. ``None`` for a stub with no PDF yet.
        * ``first_chunk`` — ``MIN(chunks.created_at)`` over body chunks
          (``ord >= 0``); when the chunker/embedder first wrote text.
          ``None`` before the paper has been chunked.

        One round-trip — the two stage times are correlated subqueries
        off the ref row so a missing PDF / un-chunked paper degrades to
        ``None`` rather than a second lookup.
        """
        sql = """
            SELECT
                r.created_at,
                (SELECT p.ingested_at FROM pdfs p
                   WHERE p.pdf_sha256 = r.pdf_sha256) AS pdf_ingested_at,
                (SELECT MIN(c.created_at) FROM chunks c
                   WHERE c.ref_id = r.ref_id AND c.ord >= 0) AS first_chunk_at
              FROM refs r
             WHERE r.ref_id = %s
        """
        with self.pool.connection() as conn:
            row = conn.execute(sql, (ref_id,)).fetchone()
        if row is None:
            return {"ref": None, "pdf": None, "first_chunk": None}
        return {"ref": row[0], "pdf": row[1], "first_chunk": row[2]}

    def get_ref(
        self,
        *,
        kind: str,
        id: int | str,
        include_deleted: bool = False,
        conn: Connection | None = None,
    ) -> Ref | None:
        """Look up by (kind, public id).

        Public id = slug for slug kinds (resolved via ``ref_identifiers``
        with ``id_kind='cite_key'``), ``int(refs.ref_id)`` for numeric
        kinds. The caller's ``isinstance`` of ``id`` picks the path.
        """
        if isinstance(id, int):
            sql = (
                f"SELECT {_REFS_COLS} FROM refs WHERE kind = %s AND ref_id = %s"
                f" AND {secret_fence('refs', path='get')}"
            )
            params: tuple[Any, ...] = (kind, id)
            if not include_deleted:
                sql += " AND retired_at IS NULL"
            with nullcontext(conn) if conn is not None else self.pool.connection() as c:
                row = c.execute(sql, params).fetchone()
            return _row_to_ref(row) if row is not None else None

        # Slug lookup. Resolve via ref_identifiers first; then fetch
        # the full ref row. Two queries beats one big JOIN here because
        # the ref_identifiers pkey lookup is the fast path; the JOIN
        # would force a hash join under cost-based planning.
        # ``cite_key_alias`` is the rekeyed-paper redirect (gr521515):
        # it resolves only when no live ``cite_key`` claims the value.
        # Live refs outrank retired ones first — a dead ref's leftover
        # ``cite_key`` row must not shadow a live alias (the ref fetch
        # below would then return None instead of the redirect).
        with nullcontext(conn) if conn is not None else self.pool.connection() as c:
            ident_row = c.execute(
                "SELECT ri.ref_id FROM ref_identifiers ri "
                "JOIN refs r ON r.ref_id = ri.ref_id "
                "WHERE ri.id_kind IN ('cite_key', 'cite_key_alias') "
                "AND ri.id_value = %s "
                "ORDER BY (r.retired_at IS NULL) DESC, "
                "(ri.id_kind = 'cite_key') DESC LIMIT 1",
                (id,),
            ).fetchone()
            if ident_row is None:
                return None
            ref_id = int(ident_row[0])
            sql = (
                f"SELECT {_REFS_COLS} FROM refs WHERE kind = %s AND ref_id = %s"
                f" AND {secret_fence('refs', path='get')}"
            )
            if not include_deleted:
                sql += " AND retired_at IS NULL"
            row = c.execute(sql, (kind, ref_id)).fetchone()
        return _row_to_ref(row) if row is not None else None

    def live_slug_owner(
        self, slug: str, *, conn: Connection | None = None
    ) -> Ref | None:
        """The live ref holding ``slug`` as its ``cite_key`` — ANY kind.
        ``get_ref``'s kind filter cannot answer "is this slug taken?":
        cite_key is a global namespace, so a slug held by a different
        kind reads as free through a kind-scoped probe and the insert
        then orphans the new ref (gr517405). A ``cite_key_alias`` row on
        a live ref counts too (gr521515): minting over a redirect
        silently retargets the references it serves. Handlers minting a
        fresh slug-addressed ref probe here first."""
        with nullcontext(conn) if conn is not None else self.pool.connection() as c:
            row = c.execute(
                f"SELECT {_REFS_COLS} FROM refs "
                "WHERE ref_id = ("
                "  SELECT ri.ref_id FROM ref_identifiers ri "
                "  JOIN refs r2 ON r2.ref_id = ri.ref_id "
                "  WHERE ri.id_kind IN ('cite_key', 'cite_key_alias') "
                "  AND ri.id_value = %s "
                "  ORDER BY (r2.retired_at IS NULL) DESC, "
                "           (ri.id_kind = 'cite_key') DESC LIMIT 1"
                ") AND retired_at IS NULL AND " + secret_fence("refs", path="mint"),
                (slug,),
            ).fetchone()
        return _row_to_ref(row) if row is not None else None

    def find_paper_slug_by_doi(self, doi: str) -> str | None:
        """Look up a paper's slug (cite_key) by its DOI — lets the paper
        ``get`` entry point address a paper by DOI in addition to its
        minted slug. Delegates to the generic ``ref_identifiers`` index.
        arXiv DOIs (``10.48550/arXiv.X``) resolve through the ``arxiv``
        scheme path (:func:`detect_identifier_scheme` translates to the
        bare arXiv id). For non-DOI lookup (arXiv id, S2 paperId, PubMed,
        OpenAlex, pdf_hash), use
        :meth:`IdentifiersMixin.find_paper_ref_by_identifier` directly.
        ``None`` when no live paper carries this DOI."""
        return self.find_paper_slug_by_identifier(doi)

    def find_paper_slug_by_identifier(self, value: str) -> str | None:
        """Look up a paper's slug (cite_key) by ANY identifier form —
        DOI (bare, ``doi:``-prefixed or doi.org URL), arXiv id
        (``2401.00001``, ``cs.LG/0501001``, ``arxiv:``-prefixed),
        S2 paperId, PubMed, OpenAlex, MAG, DBLP, pdf_hash — scheme
        auto-detected per :func:`detect_identifier_scheme` and resolved
        through the ``ref_identifiers`` index. Lets the paper ``get``
        entry point address a paper by any of the identifier spellings
        callers actually paste (gr484234), not only the minted slug.

        Returns ``None`` when no live paper carries this identifier
        (also when the matched ref has no cite_key registered — rare;
        the caller can fall back to its ``pa<ref_id>`` handle)."""
        ref_id = self.find_paper_ref_by_identifier(value)  # type: ignore[attr-defined]
        if ref_id is None:
            return None
        # Reverse-lookup the cite_key for this ref_id.
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = 'cite_key'",
                (ref_id,),
            ).fetchone()
        return row[0] if row is not None else None

    def find_paper_ref_ids_by_doi_prefix(
        self, prefix: str, *, limit: int = 3
    ) -> list[int]:
        """Live paper ref ids whose DOI starts with ``prefix``.

        ``prefix`` is normalised like a full DOI (URL / ``doi:`` wrapper
        stripped, lowercased), preserving literal suffix punctuation, and
        LIKE-escaped (``%``, ``_``, ``\\``) so user input is always a
        literal prefix; it is bound as a parameter. Retired refs are
        excluded. Ordered by ``ref_id`` and capped at ``limit`` — callers
        only need to tell "none / one / several" apart. Empty for a blank
        prefix.
        """
        from precis.identity import normalize_doi_prefix

        v = normalize_doi_prefix(prefix)
        if not v:
            return []
        pattern = v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT pi.ref_id FROM ref_identifiers pi "
                "JOIN refs r ON r.ref_id = pi.ref_id "
                "WHERE pi.id_kind = 'doi' AND pi.id_value LIKE %s ESCAPE '\\' "
                "AND r.kind = 'paper' AND r.retired_at IS NULL AND "
                + secret_fence("r", path="doi_prefix")
                + " ORDER BY pi.ref_id LIMIT %s",
                (pattern, limit),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def fetch_ref_ids_by_slugs(
        self,
        slugs: Iterable[str],
        *,
        kind: str,
    ) -> list[int]:
        """Bulk slug→ref_id resolver. Live refs only.

        Returns the ref ids for slugs that resolve in this kind;
        unknown / deleted slugs are silently dropped. Used by the
        search ``exclude=`` path so an agent passing back the slugs
        from a prior response gets a "skip these" filter — this call
        itself is always ONE round trip for the whole batch. The
        surrounding ``exclude=`` path only avoids N round-trips
        *overall* for bare slugs/DOIs and record-form universal handles
        (``pa<id>``) — both of those resolve to their slug/id without a
        DB call before reaching here (see
        ``handlers._exclude_closure.resolve_exclude_paper_ids``, gr311339);
        a chunk-form handle (``pc<id>``) or a dead/superseded handle
        still costs its own ``resolve_handle`` round trip upstream of
        this function.

        Order of the input is not preserved — callers that care
        should map results back via the returned set membership.

        Paper slugs include rekey redirects. For each slug, a live
        cite key takes precedence over a live alias, as in get_ref.
        """
        unique = list({s for s in slugs if s})
        if not unique:
            return []
        sql = (
            "SELECT DISTINCT ON (ri.id_value) r.ref_id FROM refs r "
            "JOIN ref_identifiers ri "
            "  ON ri.ref_id = r.ref_id "
            "  AND (ri.id_kind = 'cite_key' "
            "       OR (r.kind = 'paper' AND ri.id_kind = 'cite_key_alias')) "
            "WHERE r.kind = %s "
            "  AND ri.id_value = ANY(%s) "
            "  AND r.retired_at IS NULL"
            " ORDER BY ri.id_value, (ri.id_kind = 'cite_key') DESC"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (kind, unique)).fetchall()
        return [int(r[0]) for r in rows]

    def fetch_refs_by_ids(
        self,
        ref_ids: Iterable[int],
        *,
        include_deleted: bool = True,
        conn: Connection | None = None,
    ) -> dict[int, Ref]:
        """Bulk-fetch refs by id, ``{id: Ref}``. Used by callers needing
        the full :class:`Ref` for a set of ids — most commonly
        :class:`NumericRefHandler`'s link-endpoint resolver.
        ``include_deleted`` defaults ``True`` (link rendering wants to
        show a soft-deleted endpoint with a deletion marker); pass
        ``False`` to filter tombstones. Missing ids are simply absent."""
        ids = list(ref_ids)
        if not ids:
            return {}
        sql = (
            f"SELECT {_REFS_COLS} FROM refs WHERE ref_id = ANY(%s)"
            f" AND {secret_fence('refs', path='get')}"
        )
        if not include_deleted:
            sql += " AND retired_at IS NULL"
        with nullcontext(conn) if conn is not None else self.pool.connection() as c:
            rows = c.execute(sql, (ids,)).fetchall()
        return {r[0]: _row_to_ref(r) for r in rows}

    def _residue_clauses(
        self,
        residue: int,
        *,
        modulus: int,
        kind: str | None,
        exclude_id: int | None,
        kinds: Sequence[str] | None = None,
        spaces: Sequence[str] | None = None,
        viewer: object = None,
    ) -> tuple[str, list[Any]]:
        """Shared WHERE clauses for the two residue probes below.

        The caller's read scope rides along (gr674040 review): ``kinds``
        fences the kinds its domain serves, ``spaces`` keeps only memory
        in a served ``SPACE:``, and ``viewer`` owner-scopes profiles
        (:func:`precis.profiles.visible_sql`) — a probe must not name or
        count a ref the caller could not read.
        """
        from precis import profiles

        sql = "FROM refs WHERE ref_id %% %s = %s AND retired_at IS NULL "
        params: list[Any] = [modulus, residue]
        if kind is not None:
            sql += "AND kind = %s "
            params.append(kind)
        if kinds is not None:
            sql += "AND kind = ANY(%s) "
            params.append(list(kinds))
        if spaces is not None:
            sql += (
                "AND (kind <> 'memory' OR ref_id IN ("
                "SELECT rt.ref_id FROM ref_tags rt JOIN tags t "
                "ON t.tag_id = rt.tag_id WHERE t.namespace = 'SPACE' "
                "AND t.value = ANY(%s) "
                "AND (rt.expires_at IS NULL OR rt.expires_at > now()))) "
            )
            params.append(list(spaces))
        frag, frag_params = profiles.visible_sql(
            "refs", profiles.resolve_viewer(cast("Store", self), viewer)
        )
        sql += f"AND {frag} AND {secret_fence('refs', path='residue')} "
        params.extend(frag_params)
        if exclude_id is not None:
            sql += "AND ref_id != %s "
            params.append(exclude_id)
        return sql, params

    def refs_sharing_id_residue(
        self,
        residue: int,
        *,
        modulus: int,
        kind: str | None = None,
        exclude_id: int | None = None,
        limit: int = 20,
        offset: int = 0,
        kinds: Sequence[str] | None = None,
        spaces: Sequence[str] | None = None,
        viewer: object = None,
    ) -> list[Ref]:
        """One page of live refs with ``ref_id % modulus == residue``,
        newest first.

        The two-word spoken handle names ``ref_id % 16384`` — this is the
        collision probe ``kind='handle'`` runs to tell a safe short form
        from a clashing one and to list a pair's candidates (gr674040).
        ``kind=`` narrows the candidate list; the clash probe calls with
        none because a pair collides across kinds. ``exclude_id=`` drops
        the asking ref itself (the clash note lists *other* sharers).
        ``limit``/``offset`` page the list — pair it with
        :meth:`count_refs_sharing_id_residue`, never report the page size
        as the total. A modulo predicate can't use an index; at
        handle-call frequency the scan is fine.
        """
        tail, params = self._residue_clauses(
            residue,
            modulus=modulus,
            kind=kind,
            exclude_id=exclude_id,
            kinds=kinds,
            spaces=spaces,
            viewer=viewer,
        )
        sql = (
            f"SELECT {_REFS_COLS} {tail}"
            "ORDER BY created_at DESC, ref_id DESC LIMIT %s OFFSET %s"
        )
        params.extend([limit, offset])
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_ref(r) for r in rows]

    def count_refs_sharing_id_residue(
        self,
        residue: int,
        *,
        modulus: int,
        kind: str | None = None,
        exclude_id: int | None = None,
        kinds: Sequence[str] | None = None,
        spaces: Sequence[str] | None = None,
        viewer: object = None,
    ) -> int:
        """Total live refs matching :meth:`refs_sharing_id_residue`'s
        filters — the accurate count a truncated page can't carry
        (gr674040 review: a silent LIMIT of 20 reported truncated
        candidates as the complete set)."""
        tail, params = self._residue_clauses(
            residue,
            modulus=modulus,
            kind=kind,
            exclude_id=exclude_id,
            kinds=kinds,
            spaces=spaces,
            viewer=viewer,
        )
        with self.pool.connection() as conn:
            row = conn.execute(f"SELECT count(*) {tail}", params).fetchone()
        return int(row[0]) if row is not None else 0

    def set_prio(
        self,
        ref_id: int,
        prio: int | None,
        *,
        conn: Connection | None = None,
    ) -> None:
        """Set or clear the ``refs.prio`` column (migration 0014).

        Range-checked at the DB layer (``CHECK (prio BETWEEN 1 AND
        10)``); the handler boundary validates before calling so an
        agent gets ``BadInput`` with the catalogue instead of a raw
        Postgres ``check_violation``. ``prio=None`` clears the column
        back to NULL (= "use the default at sort time").
        """
        sql = (
            "UPDATE refs SET prio = %s, updated_at = now() "
            "WHERE ref_id = %s AND retired_at IS NULL"
        )
        if conn is not None:
            conn.execute(sql, (prio, ref_id))
        else:
            with self.pool.connection() as c:
                c.execute(sql, (prio, ref_id))

    def find_ref_by_meta(self, *, kind: str, key: str, value: str) -> Ref | None:
        """Newest live ref of ``kind`` whose ``meta->>key`` equals
        ``value``. A narrow scalar-``meta`` lookup — the ``llm`` catalog
        resolves a model slug this way (``key='model_id'``), robust to
        tag-charset limits a ``model:<slug>`` tag would hit (slashes,
        case). ``None`` when nothing matches."""
        sql = (
            f"SELECT {_REFS_COLS_ALIASED} FROM refs r "
            "WHERE r.kind = %s AND r.retired_at IS NULL "
            "AND r.meta->>%s = %s AND "
            + secret_fence("r", path="mint")
            + " ORDER BY r.created_at DESC LIMIT 1"
        )
        with self.pool.connection() as conn:
            row = conn.execute(sql, (kind, key, value)).fetchone()
        return _row_to_ref(row) if row is not None else None

    def set_parent(
        self,
        ref_id: int,
        new_parent_id: int | None,
        *,
        conn: Connection | None = None,
    ) -> None:
        """Re-point ``refs.parent_id`` (the todo-tree move operation).
        ``new_parent_id=None`` detaches to a root. The self-referencing
        FK (migration 0013, ``ON DELETE SET NULL``) permits any existing
        target; cycle/depth/level guards making a move *safe* live in
        :mod:`precis.todo.guards` and run before this is
        called — this is the bare column write."""
        sql = (
            "UPDATE refs SET parent_id = %s, updated_at = now() "
            "WHERE ref_id = %s AND retired_at IS NULL"
        )
        if conn is not None:
            conn.execute(sql, (new_parent_id, ref_id))
        else:
            with self.pool.connection() as c:
                c.execute(sql, (new_parent_id, ref_id))

    def folder_subtree_ids(self, root_ref_id: int) -> set[int]:
        """All live ref_ids in the placement subtree under ``root_ref_id``.

        Inclusive of the root. The folder placement roles ``folder=`` search scope:
        a recursive CTE over the indexed ``parent_id`` column, so
        "everything under folder X" is one cheap walk (the corpus is
        ~14k refs; folder trees are shallow by policy).
        """
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                WITH RECURSIVE sub(ref_id) AS (
                    SELECT ref_id FROM refs
                     WHERE ref_id = %s AND retired_at IS NULL
                    UNION ALL
                    SELECT r.ref_id FROM refs r
                      JOIN sub s ON r.parent_id = s.ref_id
                     WHERE r.retired_at IS NULL
                )
                SELECT ref_id FROM sub
                """,
                (root_ref_id,),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def part_of_descendants(
        self, root_ref_id: int, *, depth: int | None = None
    ) -> set[int]:
        """Live ref_ids below ``root_ref_id`` on the ``part-of`` / ``contains``
        tree (root excluded). ``part-of`` is stored child→parent, ``contains``
        parent→child — one acyclic relation pair — so both orientations are
        walked. ``depth=1`` is the direct members; ``None`` is unlimited (the
        walk stops at 64 levels as a guard, far below any real tree). The
        link-tree sibling of :meth:`folder_subtree_ids`, which walks
        ``refs.parent_id``."""
        limit = 64 if depth is None else min(int(depth), 64)
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                WITH RECURSIVE edges(child, parent) AS (
                    SELECT src_ref_id, dst_ref_id FROM links
                     WHERE relation = 'part-of'
                    UNION ALL
                    SELECT dst_ref_id, src_ref_id FROM links
                     WHERE relation = 'contains'
                ), sub(ref_id, d) AS (
                    SELECT child, 1 FROM edges WHERE parent = %s
                    UNION
                    SELECT e.child, s.d + 1 FROM edges e
                      JOIN sub s ON e.parent = s.ref_id
                     WHERE s.d < %s
                )
                SELECT DISTINCT s.ref_id FROM sub s
                  JOIN refs r ON r.ref_id = s.ref_id AND r.retired_at IS NULL
                 WHERE s.ref_id <> %s
                """,
                (root_ref_id, limit, root_ref_id),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def part_of_subtree_edges(self, root_ref_id: int) -> list[tuple[int, int]]:
        """``(child, parent)`` pairs of the part-of subtree below
        ``root_ref_id`` — :meth:`part_of_descendants`' walk with the
        parent edge kept, both stored orientations. A node with several
        ``part-of`` parents yields one row per parent. Children are
        returned regardless of kind or liveness — the walk traverses
        dead intermediates exactly like ``part_of_descendants``, so a
        live node under a retired parent still reaches the caller,
        which picks the nearest live ancestor for display. The
        ``d < 64`` guard terminates relation cycles."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                WITH RECURSIVE edges(child, parent) AS (
                    SELECT src_ref_id, dst_ref_id FROM links
                     WHERE relation = 'part-of'
                    UNION ALL
                    SELECT dst_ref_id, src_ref_id FROM links
                     WHERE relation = 'contains'
                ), sub(child, parent, d) AS (
                    SELECT child, parent, 1 FROM edges WHERE parent = %s
                    UNION
                    SELECT e.child, e.parent, s.d + 1 FROM edges e
                      JOIN sub s ON e.parent = s.child
                     WHERE s.d < 64
                )
                SELECT DISTINCT s.child, s.parent FROM sub s
                 WHERE s.child <> %s
                """,
                (root_ref_id, root_ref_id),
            ).fetchall()
        return [(int(c), int(p)) for c, p in rows]

    def folder_ref_ids_by_title(self, title: str) -> list[int]:
        """Live ``kind='folder'`` ref_ids whose title matches (case-insensitive).

        Lets ``search(folder='Hardware')`` resolve by name; the caller
        disambiguates when more than one matches.
        """
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id FROM refs "
                "WHERE kind = 'folder' AND retired_at IS NULL "
                "AND lower(title) = lower(%s) ORDER BY ref_id",
                (title,),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def locked_ref_ids(self, ref_ids: list[int]) -> set[int]:
        """Subset of ``ref_ids`` currently row-locked. Used by the web
        Todo tab to flag "locked right now" nodes (e.g. a ``job`` ref a
        worker holds ``FOR UPDATE``). Implemented as a ``SELECT … FOR
        UPDATE SKIP LOCKED`` diff: locked rows are skipped, so the ids
        we fail to re-select are exactly the locked ones. Rolls back
        immediately — a read-only probe, never a real claim.

        Postgres requires UPDATE privilege on the table for *any*
        ``FOR …`` locking clause, so under a read-only role (grants- or
        GUC-based) the probe raises instead of probing. Locked-ness is
        cosmetic (a badge), so degrade to "nothing locked" rather than
        500 the caller's page."""
        if not ref_ids:
            return set()
        with self.pool.connection() as conn:
            try:
                rows = conn.execute(
                    "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) FOR UPDATE SKIP LOCKED",
                    (ref_ids,),
                ).fetchall()
            except (errors.InsufficientPrivilege, errors.ReadOnlySqlTransaction):
                conn.rollback()
                return set()
            conn.rollback()
        free = {int(r[0]) for r in rows}
        return {rid for rid in ref_ids if rid not in free}

    def update_ref(
        self,
        ref_id: int,
        *,
        title: str | None = None,
        meta_patch: dict[str, Any] | None = None,
        conn: Connection | None = None,
    ) -> Ref:
        """Patch title and/or merge new keys into meta.

        ``conn=`` lets the caller share an existing transaction so
        the update participates in a wider atomic unit (used by
        ``NumericRefHandler._update`` which wraps title + tag +
        link writes in one ``tx()``).
        """
        sql = f"""
            UPDATE refs SET
                title = COALESCE(%s, title),
                meta  = CASE WHEN %s::jsonb IS NULL
                             THEN meta
                             ELSE meta || %s::jsonb
                        END,
                updated_at = now()
            WHERE ref_id = %s AND retired_at IS NULL
            RETURNING {_REFS_COLS}
        """
        params = (
            title,
            Jsonb(meta_patch) if meta_patch is not None else None,
            Jsonb(meta_patch) if meta_patch is not None else None,
            ref_id,
        )
        if conn is not None:
            row = conn.execute(sql, params).fetchone()
        else:
            with self.pool.connection() as c:
                row = c.execute(sql, params).fetchone()
        if row is None:
            raise NotFound(
                f"ref id={ref_id} not found (or already deleted)",
                next=f"check id with: {render_verb('get', '<kind>', id=ref_id)}",
            )
        return _row_to_ref(row)

    def clear_ref_meta_keys(
        self,
        ref_id: int,
        keys: Iterable[str],
        *,
        source: str,
        conn: Connection | None = None,
    ) -> list[str]:
        """Remove top-level ``keys`` from ``refs.meta``; return the
        subset that was actually present (the rest were already clear).

        ``meta || patch`` cannot express a delete, so stamp keys that
        gate a worker's re-claim (the handlers-layer allow-list lives in
        :mod:`precis.workers.retry_stamps`) need their own write. Logs a
        ``metadata_edited`` ref_event naming the cleared keys — the same
        event :meth:`update_paper_fields` writes for a merge — but only
        when at least one key was present (a fully-absent clear is a
        no-op, not an edit).
        """
        key_list = [str(k) for k in keys]

        def _do(c: Connection) -> list[str]:
            row = c.execute(
                "SELECT meta FROM refs WHERE ref_id = %s AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
            if row is None:
                raise NotFound(
                    f"ref id={ref_id} not found (or already deleted)",
                    next=f"check id with: {render_verb('get', '<kind>', id=ref_id)}",
                )
            meta = row[0] or {}
            present = [k for k in key_list if k in meta]
            if not present:
                return []
            c.execute(
                "UPDATE refs SET meta = meta - %s::text[], updated_at = now() "
                "WHERE ref_id = %s",
                (key_list, ref_id),
            )
            c.execute(
                "INSERT INTO ref_events (ref_id, source, event, payload) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (ref_id, source, "metadata_edited", Jsonb({"cleared": present})),
            )
            return present

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def update_paper_fields(
        self,
        ref_id: int,
        *,
        title: str | None = None,
        year: int | None = None,
        authors: list[dict[str, str]] | None = None,
        meta_patch: dict[str, Any] | None = None,
        source: str = "web-edit",
        authors_source: str | None = None,
        conn: Connection | None = None,
    ) -> Ref:
        """Patch a paper's first-class metadata columns + merge ``meta``.
        COALESCE semantics: ``None`` leaves a column untouched.
        ``meta_patch`` is a top-level merge (``meta || patch``) for
        ``abstract`` and other meta-resident fields. ``authors`` is
        stored verbatim as JSONB — canonicalise first
        (:func:`precis.utils.authors.normalize_authors`) so the column
        converges on ``{given, family}``/``{name}``.

        Unlike :meth:`update_ref` (title+meta only), this is the sole
        write path for ``year``/``authors``, otherwise set only at
        ingest. Logs a ``metadata_edited`` ref_event with the changed
        keys for ``view='log'`` auditability.

        When ``authors`` is not ``None`` and the ref is ``kind='paper'``,
        this also projects the byline onto ``paper_authors`` via
        :meth:`set_paper_authors` — ``authors_source`` picks the tier
        (``AUTHOR_SOURCES``); left ``None``, it derives from *source*
        (:func:`_default_author_source`: the ``web-edit``/``mcp-edit``/
        ``edit`` human-facing doors → ``'human'``, everything else →
        ``'pdf'``). The projection re-regenerates ``refs.authors`` from
        the table, so the returned ``Ref.authors`` reflects that
        canonical form, not necessarily the literal input. A
        ``kind='draft'`` (or any non-paper) write stays jsonb-only — no
        ``paper_authors`` rows. A human surname or year correction regenerates a key
        derived from the old byline within the same transaction and keeps
        the former key as a citation alias."""
        changed: list[str] = []
        if title is not None:
            changed.append("title")
        if year is not None:
            changed.append("year")
        if authors is not None:
            changed.append("authors")
        if meta_patch:
            changed.extend(f"meta.{k}" for k in meta_patch)
        sql = f"""
            UPDATE refs SET
                title   = COALESCE(%s, title),
                year    = COALESCE(%s, year),
                authors = COALESCE(%s::jsonb, authors),
                meta    = CASE WHEN %s::jsonb IS NULL THEN meta
                               ELSE meta || %s::jsonb END,
                updated_at = now()
            WHERE ref_id = %s AND retired_at IS NULL
            RETURNING {_REFS_COLS}
        """
        params = (
            title,
            year,
            Jsonb(authors) if authors is not None else None,
            Jsonb(meta_patch) if meta_patch else None,
            Jsonb(meta_patch) if meta_patch else None,
            ref_id,
        )

        def _do(c: Connection) -> Any:
            old = None
            default_source = _default_author_source(source)
            author_source = authors_source or default_source
            if (authors is not None and author_source == "human") or (
                year is not None and default_source == "human"
            ):
                old = c.execute(
                    f"SELECT {_REFS_COLS} FROM refs "
                    "WHERE ref_id = %s AND kind = 'paper' AND retired_at IS NULL "
                    "FOR NO KEY UPDATE",
                    (ref_id,),
                ).fetchone()
            row = c.execute(sql, params).fetchone()
            if row is None:
                raise NotFound(
                    f"ref id={ref_id} not found (or already deleted)",
                    next=f"check id with: {render_verb('get', '<kind>', id=ref_id)}",
                )
            c.execute(
                "INSERT INTO ref_events (ref_id, source, event, payload) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (ref_id, source, "metadata_edited", Jsonb({"changed": changed})),
            )
            if authors is not None:
                self.set_paper_authors(
                    ref_id,
                    authors,
                    source=author_source,
                    conn=c,
                )
                # Re-fetch: set_paper_authors may have rewritten
                # refs.authors to the table's regenerated projection.
                row = c.execute(
                    f"SELECT {_REFS_COLS} FROM refs WHERE ref_id = %s", (ref_id,)
                ).fetchone()
                assert row is not None
            if old is not None and _rekey_after_bibliographic_edit(
                cast("Store", self), _row_to_ref(old), _row_to_ref(row), source, c
            ):
                row = c.execute(
                    f"SELECT {_REFS_COLS} FROM refs WHERE ref_id = %s",
                    (ref_id,),
                ).fetchone()
                assert row is not None
            return row

        if conn is not None:
            row = _do(conn)
        else:
            with self.pool.connection() as c:
                row = _do(c)
        return _row_to_ref(row)

    def set_paper_authors(
        self,
        ref_id: int,
        authors: Any,
        *,
        source: str,
        conn: Connection | None = None,
    ) -> list[dict[str, Any]]:
        """The one write choke point for a paper's byline
        (precis.utils.authors module docstring) — every ``authors``
        writer (``update_paper_fields``, ``insert_ref``,
        ``ingest/db_writer.py``'s raw insert) routes through this (or its
        bare-``Connection`` twin, :func:`project_paper_authors`, when no
        ``Store`` is in scope).

        No-ops (returns ``[]``) when the ref isn't a live ``kind='paper'``
        — non-paper kinds (draft/patent/datasheet/...) keep ``authors``
        jsonb-only, as scoped. Otherwise replaces ``paper_authors``
        from *authors* (any ``refs.authors``-shaped input — see
        :func:`~precis.utils.authors.normalize_authors`'s tolerance),
        regenerates ``refs.authors`` jsonb from the rows just written,
        and logs a ``ref_events`` ``authors_set`` row. Human edits retain
        unchanged rows at their existing positions.

        **Human guard**: a paper already carrying any ``source='human'``
        row is left untouched by a subsequent non-human write (returns
        the existing rows) — a human correction survives every later
        tier's re-resolution. ``cite_key``/``ref_identifiers`` are never
        touched.
        """

        def _do(c: Connection) -> list[dict[str, Any]]:
            kind_row = c.execute(
                "SELECT kind FROM refs WHERE ref_id = %s", (ref_id,)
            ).fetchone()
            if kind_row is None or kind_row[0] != "paper":
                return []
            return project_paper_authors(c, ref_id, authors, source=source)

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def get_paper_authors(
        self, ref_id: int, *, conn: Connection | None = None
    ) -> list[dict[str, Any]]:
        """This paper's ``paper_authors`` rows, ordered by byline
        position — every column, as a dict per row (see
        :func:`_paper_author_row_to_dict`)."""
        if conn is not None:
            return _fetch_paper_author_rows(conn, ref_id)
        with self.pool.connection() as c:
            return _fetch_paper_author_rows(c, ref_id)

    def verify_paper_author(
        self,
        ref_id: int,
        position: int,
        *,
        given: str | None = None,
        middle: str | None = None,
        family: str | None = None,
        source: str | None = None,
        conn: Connection | None = None,
    ) -> None:
        """Stamp an ORCID cross-check verification on one ``paper_authors``
        row (precis.utils.authors module docstring).

        Always sets ``verified_at``/``updated_at`` to ``now()``. The name
        fields (``given``/``middle``/``family``) and ``source`` are applied
        only when passed non-``None`` — :mod:`precis.workers.orcid_enrich`
        calls this with only ``source='orcid'`` for a non-human row
        (verification stamps the row; the printed byline is never
        rewritten from the ORCID profile, gr732612) and with none of them
        for a ``source='human'`` row (verified, names untouched — a human
        correction survives the cross-check). Regenerates
        ``refs.authors`` afterwards via :func:`_write_authors_projection` so
        the table and jsonb never drift (``health_checks.paper_authors_drift``
        stays 0). Never touches ``cite_key``/``ref_identifiers``.
        """

        def _do(c: Connection) -> None:
            c.execute("SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE", (ref_id,))
            sets = ["verified_at = now()", "updated_at = now()"]
            params: list[Any] = []
            if given is not None:
                sets.append("given = %s")
                params.append(given)
            if middle is not None:
                sets.append("middle = %s")
                params.append(middle)
            if family is not None:
                sets.append("family = %s")
                params.append(family)
            if source is not None:
                sets.append("source = %s")
                params.append(source)
            params.extend([ref_id, position])
            c.execute(
                f"UPDATE paper_authors SET {', '.join(sets)} "
                "WHERE ref_id = %s AND position = %s",
                params,
            )
            _write_authors_projection(c, ref_id, _fetch_paper_author_rows(c, ref_id))

        if conn is not None:
            _do(conn)
            return
        with self.pool.connection() as c:
            _do(c)

    def set_retraction_status(
        self,
        ref_id: int,
        *,
        status: str | None,
        retracted_at: Any = None,
        reason: str | None = None,
        url: str | None = None,
        conn: Connection | None = None,
        propagate_to_findings: bool = True,
    ) -> int:
        """Set the retraction columns on a ref + touch
        ``retraction_checked_at``. ``status`` is ``'retracted'``/
        ``'corrected'``/``'expression_of_concern'`` (CHECK constraint,
        ``0001_initial.sql``) or ``None`` when clean — still touches
        ``retraction_checked_at`` so the TTL gate works (caller:
        ``ingest/provenance.py``).

        Returns the number of findings re-graded as a side effect (0 if
        ``status`` is None or none cite this ref). ``propagate_to_findings``
        (default True) triggers :meth:`_propagate_retraction_to_findings`;
        set False on bulk backfills with their own propagation path.
        """
        sql = (
            "UPDATE refs SET "
            "  retraction_status = %s, "
            "  retracted_at      = %s, "
            "  retraction_reason = %s, "
            "  retraction_url    = %s, "
            "  retraction_checked_at = now(), "
            "  updated_at = now() "
            "WHERE ref_id = %s AND retired_at IS NULL"
        )
        params = (status, retracted_at, reason, url, ref_id)

        def _do(c: Connection) -> int:
            c.execute(sql, params)
            # Propagate only when the retraction is real (not just
            # touching ``retraction_checked_at``). The caller can
            # opt out for bulk backfills.
            if not (propagate_to_findings and status):
                return 0
            return self._propagate_retraction_to_findings(ref_id, reason=reason, conn=c)

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def touch_retraction_checked(
        self, ref_id: int, *, conn: Connection | None = None
    ) -> None:
        """Record that we asked upstream about ``ref_id`` and it came
        back clean. Narrower than :meth:`set_retraction_status` with
        ``status=None``, which *rewrites* the status columns and would
        silently clear a flag some other source found — Crossref knows
        nothing of a Retraction-Watch-only notice, so a Crossref-clean
        read must never un-retract. Moves only ``retraction_checked_at``
        forward, all the TTL gate in ``ingest/provenance.py`` needs.
        ``updated_at`` untouched — "looked again, nothing changed" isn't
        a ref change."""
        sql = (
            "UPDATE refs SET retraction_checked_at = now() "
            "WHERE ref_id = %s AND retired_at IS NULL"
        )
        if conn is not None:
            conn.execute(sql, (ref_id,))
            return
        with self.pool.connection() as c:
            c.execute(sql, (ref_id,))

    def dois_for_refs(self, ref_ids: list[int]) -> dict[int, str]:
        """``{ref_id: doi}`` for those that have one — refs without are absent.

        DOI-only twin of :meth:`paper_identifiers` (which falls back to
        arXiv/S2 ids that the Crossref-backed retraction check can't use).
        Batched so a draft-wide walk is one query, not one per cite.
        """
        if not ref_ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id, min(id_value) FROM ref_identifiers "
                "WHERE ref_id = ANY(%s) AND id_kind = 'doi' "
                "GROUP BY ref_id",
                (list(ref_ids),),
            ).fetchall()
        return {int(rid): doi for rid, doi in rows if doi}

    def set_doi_validation(
        self, ref_id: int, *, status: str, conn: Connection | None = None
    ) -> None:
        """Stamp ``doi_status``/``doi_validated_at`` after a network DOI
        check (:func:`precis.ingest.provenance.check_ref_doi_validity`).
        ``status`` is ``'valid'``/``'not_found'`` (``refs_doi_status_check``,
        migration 0132). Unlike :meth:`set_retraction_status`, there's no
        second source to clobber — resolves/doesn't-resolve is the whole
        picture — so status+timestamp always write together, no separate
        "touch only" variant."""
        sql = (
            "UPDATE refs SET doi_status = %s, doi_validated_at = now() "
            "WHERE ref_id = %s AND retired_at IS NULL"
        )
        if conn is not None:
            conn.execute(sql, (status, ref_id))
            return
        with self.pool.connection() as c:
            c.execute(sql, (status, ref_id))

    def _propagate_retraction_to_findings(
        self,
        retracted_ref_id: int,
        *,
        reason: str | None,
        conn: Connection,
    ) -> int:
        """Re-grade every finding whose chain cites the retracted ref.

        A finding that walked through a now-retracted paper has a
        tainted citation chain, so this restores it to ``STATUS:tracing``
        (chase re-walks next pass), clears ``human_verified_at`` (a prior
        review can't cover a shifted chain), and appends a
        ``retraction_caveat`` to ``meta``.

        Matched by membership in ``meta.chain`` (every chase hop carries
        its visited ``ref_id``); soft-deleted findings skipped. Returns
        the count re-graded; emits a ``ref_events`` row
        (``source='retraction_propagation'``) per finding for
        ``view='log'`` auditability.
        """
        # ``meta @> '{"chain": [{"ref_id": N}]}'::jsonb`` would be
        # ideal but pg's JSON containment doesn't match nested
        # array elements that way. Fall back to a JSONB-path
        # existence check — fast enough at the volumes we care
        # about (findings table is small).
        rows = conn.execute(
            "SELECT ref_id, meta FROM refs "
            "WHERE kind = 'finding' AND retired_at IS NULL "
            "  AND meta @? "
            "      ('$.chain[*] ? (@.ref_id == ' || %s || ')')::jsonpath",
            (retracted_ref_id,),
        ).fetchall()
        if not rows:
            return 0

        retracted_slug_row = conn.execute(
            "SELECT id_value FROM ref_identifiers "
            "WHERE id_kind = 'cite_key' AND ref_id = %s "
            "ORDER BY created_at, id_value LIMIT 1",
            (retracted_ref_id,),
        ).fetchone()
        retracted_handle = (
            str(retracted_slug_row[0])
            if retracted_slug_row is not None
            else f"ref:{retracted_ref_id}"
        )

        caveat_record = {
            "ref_id": retracted_ref_id,
            "handle": retracted_handle,
            "reason": reason or "(no reason given)",
        }

        n = 0
        for row in rows:
            finding_ref_id = int(row[0])
            meta = dict(row[1] or {})
            existing_caveats = list(meta.get("retraction_caveats") or [])
            # Skip re-propagation of the same retraction (idempotent
            # on repeat calls; matters when the provenance worker
            # re-confirms a known retraction).
            if any(c.get("ref_id") == retracted_ref_id for c in existing_caveats):
                continue
            existing_caveats.append(caveat_record)
            conn.execute(
                "UPDATE refs SET "
                "  meta = meta || jsonb_build_object("
                "    'retraction_caveats', %s::jsonb"
                "  ), "
                "  human_verified_at   = NULL, "
                "  human_verified_by   = NULL, "
                "  human_verified_note = NULL, "
                "  updated_at = now() "
                "WHERE ref_id = %s",
                (Jsonb(existing_caveats), finding_ref_id),
            )
            # Flip STATUS back to tracing so the chase re-walks
            # this row on the next worker pass.
            self.add_tag(
                finding_ref_id,
                Tag.closed("STATUS", "tracing"),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )
            # Auditable trail: every retraction re-grade lands a
            # ref_events row so the per-finding ``view='log'``
            # surface tells the operator why a previously
            # established finding is back in flight.
            conn.execute(
                "INSERT INTO ref_events "
                "(ref_id, source, event, payload) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (
                    finding_ref_id,
                    "retraction_propagation",
                    "regraded_to_tracing",
                    Jsonb(caveat_record),
                ),
            )
            n += 1
        return n

    def set_human_verified(
        self,
        ref_id: int,
        *,
        by: str,
        note: str | None = None,
        conn: Connection | None = None,
    ) -> None:
        """Stamp ``human_verified_at``/``_by``/``_note`` on a ref. Sets
        ``human_verified_at=now()`` + verifier identity + optional note.
        Idempotent on re-stamp. Used by ``precis verify <pub_id>`` to
        mark a finding's chain human-checked; ``precis resolve
        --strict-verified`` gates substitution on this being non-NULL.
        Reserved on every ref kind, but the only writer today is the
        finding-verify path."""
        sql = (
            "UPDATE refs SET "
            "  human_verified_at   = now(), "
            "  human_verified_by   = %s, "
            "  human_verified_note = %s, "
            "  updated_at = now() "
            "WHERE ref_id = %s AND retired_at IS NULL"
        )
        params = (by, note, ref_id)
        if conn is not None:
            cur = conn.execute(sql, params)
        else:
            with self.pool.connection() as c:
                cur = c.execute(sql, params)
        if cur.rowcount == 0:
            raise NotFound(
                f"ref id={ref_id} not found (or already deleted)",
                next=f"{render_verb('get', 'finding', id=ref_id)} to confirm",
            )

    def clear_human_verified(
        self,
        ref_id: int,
        *,
        conn: Connection | None = None,
    ) -> None:
        """Clear ``human_verified_at`` / ``_by`` / ``_note`` on a ref.

        Inverse of :meth:`set_human_verified` — used when the chain
        has been re-graded (e.g. an upstream ref was retracted) and
        the prior verification is no longer trustworthy.
        """
        sql = (
            "UPDATE refs SET "
            "  human_verified_at   = NULL, "
            "  human_verified_by   = NULL, "
            "  human_verified_note = NULL, "
            "  updated_at = now() "
            "WHERE ref_id = %s AND retired_at IS NULL"
        )
        if conn is not None:
            conn.execute(sql, (ref_id,))
        else:
            with self.pool.connection() as c:
                c.execute(sql, (ref_id,))

    def replace_ref_text(
        self,
        ref_id: int,
        new_text: str,
        *,
        source: str = "agent",
        conn: Connection | None = None,
    ) -> str | None:
        """In-place rewrite of a numeric-ref kind's body (``refs.title``).
        Updates, bumps ``updated_at``, writes a ``body_replaced``
        ``ref_events`` row with the old body (so ``view='log'`` shows the
        rewrite history). Returns the old text (diff/re-embed callers).
        Distinct from ``supersede``: same id, links stay attached, no
        consolidation — the "polish a thought" verb, letting agents fix
        wording without a delete+re-put that would break every inbound
        edge."""

        def _do(c: Connection) -> str | None:
            row = c.execute(
                "SELECT title FROM refs WHERE ref_id = %s AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
            if row is None:
                return None
            old_text = row[0]
            c.execute(
                "UPDATE refs SET title = %s, updated_at = now() WHERE ref_id = %s",
                (new_text, ref_id),
            )
            c.execute(
                "INSERT INTO ref_events "
                "(ref_id, source, event, payload) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (
                    ref_id,
                    source,
                    "body_replaced",
                    Jsonb({"old_text": old_text, "new_text": new_text}),
                ),
            )
            return old_text

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def retire_ref(
        self,
        ref_id: int,
        *,
        conn: Connection | None = None,
    ) -> None:
        """Soft-delete a ref by setting ``retired_at = now()``.

        ``conn`` lets the delete join an outer transaction (e.g. the
        memory ``supersede`` merge, where retiring the originals must
        be atomic with minting the survivor + migrating links).

        A ``kind='finding'`` ref is additionally guarded (gr265228):
        :func:`_refuse_if_finding_cited` runs first and raises
        :class:`~precis.errors.BadInput` if a live chunk still carries a
        bare ``[fi<ref_id>]`` cite. This is the one seam every
        finding-retiring door shares — ``FindingHandler.delete`` (via the
        base ``NumericRefHandler._delete``) *and* ``taproot.hub``'s merge
        apply (which retires a merge loser directly, bypassing the
        handler) — so the guard lives here once rather than at each door.

        The ``kind`` probe takes the row's ``FOR NO KEY UPDATE`` lock
        *before* that guard reads live chunks: the cite-repair write path
        (``taproot.repair_cites._live_successor_locked``, gr690419)
        verifies a successor's liveness under a conflicting row lock
        (``FOR SHARE``) inside its write transaction. An unlocked check could pass on a snapshot
        that misses the repair's uncommitted cite write, wait at the
        ``UPDATE`` below while the repair commits, then retire the
        freshly cited hub — minting the dangling ``[fi]`` cite the guard
        exists to refuse. Holding the lock first serializes the two:
        whichever transaction commits first is the state the other sees.

        A ``kind='concept'`` ref cascades (gr742735):
        :func:`_retire_concept_cards` retires its live precis-authored
        ``anki`` cards in the same transaction — a card whose concept is
        gone would leave ``/anki`` yet keep syncing to the mirror
        (``/learning`` lists such legacy orphans on a shelf of their
        own, but shelving does not stop the push). Same single-seam
        reasoning: every concept-retiring door (the agent ``delete``
        verb, gardening) lands here. The cascade spares a card that
        still represents another live concept;
        :func:`_lock_concept_cards` runs first so that "live"
        check cannot miss a concurrent retire sharing the card.
        """
        sql = (
            "UPDATE refs SET retired_at = now() "
            "WHERE ref_id = %s AND retired_at IS NULL"
        )

        def _do(c: Connection) -> int:
            row = c.execute(
                "SELECT kind FROM refs WHERE ref_id = %s AND retired_at IS NULL "
                "FOR NO KEY UPDATE",
                (ref_id,),
            ).fetchone()
            if row is not None and row[0] == "finding":
                _refuse_if_finding_cited(c, ref_id)
            if row is not None and row[0] == "concept":
                _lock_concept_cards(c, ref_id)
            rowcount = c.execute(sql, (ref_id,)).rowcount
            if rowcount and row is not None and row[0] == "concept":
                _retire_concept_cards(c, ref_id)
            return rowcount

        if conn is not None:
            rowcount = _do(conn)
        else:
            with self.pool.connection() as c:
                rowcount = _do(c)
        if rowcount == 0:
            raise NotFound(f"ref id={ref_id} not found (or already deleted)")

    def restore_ref(
        self,
        ref_id: int,
        *,
        conn: Connection | None = None,
    ) -> bool:
        """Undo a soft-delete by clearing ``retired_at`` — inverse of
        :meth:`retire_ref`. Returns ``True`` if a soft-deleted row
        was restored, ``False`` if absent or already live (idempotent).
        The ``WHERE retired_at IS NOT NULL`` guard touches only a
        currently-deleted ref; body chunks/links were never removed by
        the soft-delete, so clearing the flag brings the whole ref back."""
        sql = (
            "UPDATE refs SET retired_at = NULL, updated_at = now() "
            "WHERE ref_id = %s AND retired_at IS NOT NULL"
        )
        if conn is not None:
            rowcount = conn.execute(sql, (ref_id,)).rowcount
        else:
            with self.pool.connection() as c:
                rowcount = c.execute(sql, (ref_id,)).rowcount
        return rowcount > 0

    def restore_superseded_ref(
        self,
        ref_id: int,
        *,
        conn: Connection | None = None,
        notes: list[str] | None = None,
    ) -> bool:
        """Restore a merge loser; callers must authorize an operator first.

        Invert the tombstone bookkeeping written by ``merge_duplicate``
        and ``_reconcile_orphan_stub``, not their data transfers. Garden
        merges must use their full undo path: its record holds the only
        copy of the original links. Identifiers,
        body/PDF, ordinary links and audit history stay where the merge put
        them — the one exception is the cite_key material the merge
        recorded as re-homed (``meta.rehomed_cite_keys`` back as live
        keys, ``meta.rehomed_cite_key_aliases`` back as the loser's own
        redirects), so drafts citing the loser's keys resolve to it
        again.
        Inverse ``superseded-by`` edges are read-time projections.
        Missing, live and plain-retired refs return False without writes.

        ``notes``, when a list is passed, collects one human line per
        recorded cite_key_alias value the move-back deliberately left
        in place (a row a live ref outside the superseded_by chain
        holds, a value a still-retired ref claims as its own rehomed
        key, or a value another ref already holds as a live cite_key)
        — the caller prints them in its ack so a partial move-back is
        never silent. A live ref outside the chain holding the loser's
        OWN key (or the survivor's displaced key) as an alias is a hard
        conflict instead: the restore refuses before any write.

        The supplied connection joins the caller's transaction; the explicit
        transaction/savepoint makes the operation atomic even on autocommit.
        Trust settings remain local to that transaction, including subsequent
        operator link repairs on the same connection.
        """
        with self.pool.connection() if conn is None else nullcontext(conn) as c:
            with c.transaction():
                row = c.execute(
                    "SELECT retired_at, meta->>'superseded_by', meta FROM refs "
                    "WHERE ref_id = %s FOR UPDATE",
                    (ref_id,),
                ).fetchone()
                if row is None:
                    return False
                meta = row[2] or {}
                if "garden_merge" in meta:
                    record = meta["garden_merge"]
                    merge_id = (
                        record.get("merge_id", "<merge-id>")
                        if isinstance(record, dict)
                        else "<merge-id>"
                    )
                    raise BadInput(
                        "garden-merged refs require the recorded full reversal",
                        next=f"precis garden undo {merge_id}",
                    )
                if row[0] is None or row[1] is None:
                    return False
                c.execute(
                    "SELECT set_config('precis.trust_origin', 'human', true), "
                    "set_config('precis.trust_actor_type', 'operator', true)"
                )
                self._move_rehomed_cite_keys_back(
                    c, ref_id, int(row[1]), meta, notes if notes is not None else []
                )
                c.execute(
                    "DELETE FROM links WHERE dst_ref_id = %s "
                    "AND relation = 'supersedes'",
                    (ref_id,),
                )
                c.execute(
                    "UPDATE refs SET retired_at = NULL, "
                    "meta = meta - 'superseded_by' - 'dedup' "
                    "- 'rehomed_cite_keys' - 'rehomed_cite_key_aliases' "
                    "- 'adopted_cite_key' - 'adopted_displaced_key', "
                    "updated_at = now() "
                    "WHERE ref_id = %s",
                    (ref_id,),
                )
                return True

    def _move_rehomed_cite_keys_back(
        self,
        c: Connection,
        ref_id: int,
        survivor_id: int,
        meta: dict[str, Any],
        notes: list[str],
    ) -> None:
        """Return exactly the cite_key values a merge re-homed to the
        survivor — the ``meta.rehomed_cite_keys`` the merge stamped on
        the loser (gr524022). The ``cite_key_alias`` row for a recorded
        value drops wherever it now sits (a chained re-merge may have
        moved it on to a later survivor) and the value becomes a live
        ``cite_key`` on the restored ref; survivor-owned and other
        losers' aliases are never touched. The loser's own pre-merge
        redirects (``meta.rehomed_cite_key_aliases``) likewise move
        back onto the loser as ``cite_key_alias`` rows.

        When the survivor *adopted* a value outright as its live
        cite_key (``meta.adopted_cite_key``), and still holds it, the
        survivor's own displaced key (``meta.adopted_displaced_key`` —
        kept as its ``cite_key_alias``) goes back on the survivor first
        so the adopted value frees up cleanly.

        Every value about to become a live ``cite_key`` is checked
        BEFORE any DELETE: a post-merge re-mint (or an unrelated ingest)
        can claim the value while it sat as an alias, and the
        ``ON CONFLICT DO NOTHING`` below would then silently drop the
        INSERT — the loser ends with no identifiers, and in the adopt
        leg the survivor ends with no key. A holder other than the
        destination (or, for the adopted value, the survivor the
        free-leg releases) refuses the whole restore; the transaction
        rolls back with nothing changed.

        The delete-by-value only takes a ``cite_key_alias`` row held by
        the *survivor chain* — the refs the loser's tombstone chain runs
        through (``superseded_by``, transitively) or a retired ref.
        A live ref outside the chain holding the row is someone else's
        claim: for the loser's OWN key or the survivor's displaced key
        that is a hard conflict — the pre-flight check refuses the
        restore before any write, naming the holder and the alias with
        a ``next=`` that detaches it, the same shape as a live
        cite_key holder. For the loser's own recorded *aliases* the
        conflict is softer — the redirect can stay where it is while
        the ref itself comes back — so the value is skipped with a
        ``notes`` line instead of stolen, and a recorded alias whose
        value is already a live ``cite_key`` anywhere is skipped the
        same way (a restored alias would only shadow it). One more
        alias-list skip: a value a STILL-RETIRED ref claims under its
        own ``rehomed_cite_keys`` (an upstream loser in the same
        chain, e.g. L1's key recorded on L2's alias list when
        L1→L2→S folded) stays where it sits — the own-key claim
        outranks an alias claim — but ONLY when that owner's
        ``superseded_by`` chain does not pass through this ref. When it
        does (a non-collapsed chain: L1.superseded_by == L2 while L2
        restores), leaving the row on the survivor strands it — L1's
        own later chain is {L1, L2} and S sits outside it as a live
        holder, so the own-key pre-flight refuses. The row moves onto
        this ref as an alias instead; the owner's later restore takes
        it from a live chain member. A collapsed chain
        (L1.superseded_by == S) does not pass through, so the row
        still stays put for the owner's own restore.

        Every value actually moved back is then stripped from other
        retired refs' ``rehomed_cite_key_aliases`` — a chained re-merge
        copies an upstream loser's values onto the next loser's alias
        list, and a stale claim left behind would dual-claim the value
        on that loser's later restore. The same strip touches another
        ref's ``rehomed_cite_keys`` only for values this ref took back
        as its OWN keys: an alias-list move never erases an own-key
        claim, or restoring the downstream loser first (L2 before L1)
        would erase L1's claim and L1 would come back keyless."""
        rehomed_raw = meta.get("rehomed_cite_keys")
        rehomed = [str(v) for v in rehomed_raw] if isinstance(rehomed_raw, list) else []
        aliases_raw = meta.get("rehomed_cite_key_aliases")
        aliases = [str(v) for v in aliases_raw] if isinstance(aliases_raw, list) else []
        if not rehomed and not aliases:
            return
        adopted = meta.get("adopted_cite_key")
        adopted = str(adopted) if adopted else None
        prior = meta.get("adopted_displaced_key")
        prior = str(prior) if prior else None
        cur_key: str | None = None
        if adopted is not None:
            cur = c.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = 'cite_key' "
                "ORDER BY created_at, id_value LIMIT 1",
                (survivor_id,),
            ).fetchone()
            cur_key = str(cur[0]) if cur is not None else None
        # The survivor chain: this loser plus every ref its superseded_by
        # chain runs through — the refs a chained re-merge may have
        # moved the recorded alias rows onto.
        chain: set[int] = {ref_id}
        link_id: int | None = survivor_id
        while link_id is not None and link_id not in chain:
            chain.add(link_id)
            nxt = c.execute(
                "SELECT meta->>'superseded_by' FROM refs WHERE ref_id = %s",
                (link_id,),
            ).fetchone()
            link_id = int(nxt[0]) if nxt is not None and nxt[0] else None
        returned = [(v, ref_id) for v in rehomed]
        if adopted is not None and cur_key == adopted and prior:
            returned.append((prior, survivor_id))
        for value, dest in returned:
            holder = c.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind = 'cite_key' AND id_value = %s",
                (value,),
            ).fetchone()
            holder_id = int(holder[0]) if holder is not None else None
            if (
                holder_id is not None
                and holder_id != dest
                and not (holder_id == survivor_id and value == adopted)
            ):
                raise BadInput(
                    f"cannot restore cite_key {value!r} to pa{dest}: "
                    f"pa{holder_id} holds it as a live cite_key",
                    next=(
                        "rekey the holder first ("
                        + render_verb(
                            "edit",
                            "paper",
                            id=f"pa{holder_id}",
                            args={"cite_key": "<newkey>", "reason": "<why>"},
                        )
                        + f"), then retry precis garden restore pa{ref_id}"
                    ),
                )
            outside = self._alias_held_outside_chain(c, value, chain)
            if outside is not None:
                raise BadInput(
                    f"cannot restore cite_key {value!r} to pa{dest}: "
                    f"pa{outside} holds it as a cite_key_alias outside "
                    "the superseded_by chain",
                    next=(
                        f"detach the alias from pa{outside} first "
                        f"({render_verb('edit', 'paper', id=f'pa{outside}', args={'drop_identifier': {'scheme': 'cite_key_alias', 'value': str(value)}, 'reason': '<why>'})}"
                        f", then retry "
                        f"precis garden restore pa{ref_id}"
                    ),
                )
        if adopted is not None and cur_key == adopted:
            # The survivor still holds the adopted key as its live
            # cite_key — restore the survivor's own pre-merge key
            # first so the adopted value frees up for the loser.
            c.execute(
                "DELETE FROM ref_identifiers WHERE ref_id = %s "
                "AND id_kind = 'cite_key' AND id_value = %s",
                (survivor_id, adopted),
            )
            if prior:
                c.execute(
                    "DELETE FROM ref_identifiers "
                    "WHERE id_kind = 'cite_key_alias' AND id_value = %s",
                    (prior,),
                )
                c.execute(
                    "INSERT INTO ref_identifiers "
                    "(id_kind, id_value, ref_id, source) "
                    "VALUES ('cite_key', %s, %s, 'restore') "
                    "ON CONFLICT DO NOTHING",
                    (prior, survivor_id),
                )
        moved_keys: list[str] = []
        for value in rehomed:
            # The recorded value is this loser's own key — delete the
            # alias wherever it sits on the survivor chain, not only on
            # the recorded direct survivor (the (id_kind, id_value) PK
            # makes it at most one row): a chained re-merge (L1→L2, then
            # L2→S) re-homes the alias onto S, and a survivor-scoped
            # delete would leave S claiming a value the restored loser
            # now holds live.
            c.execute(
                "DELETE FROM ref_identifiers "
                "WHERE id_kind = 'cite_key_alias' AND id_value = %s",
                (value,),
            )
            c.execute(
                "INSERT INTO ref_identifiers "
                "(id_kind, id_value, ref_id, source) "
                "VALUES ('cite_key', %s, %s, 'restore') "
                "ON CONFLICT DO NOTHING",
                (value, ref_id),
            )
            moved_keys.append(value)
        moved_aliases: list[str] = []
        for value in aliases:
            # A value recorded in BOTH marker lists was already moved
            # back as this ref's live cite_key above — an alias row
            # would only shadow it, and the checks below would emit a
            # misleading "left in place" note for a row that did move.
            if value in moved_keys:
                continue
            # The loser's own pre-merge redirects (earlier rekey
            # demotions the merge re-homed as cite_key_alias rows) —
            # recorded under meta.rehomed_cite_key_aliases. Same
            # delete-wherever-on-the-chain move: they go back on the
            # loser AS aliases, still redirecting at it.
            outside = self._alias_held_outside_chain(c, value, chain)
            if outside is not None:
                notes.append(
                    f"{value!r} stayed as a cite_key_alias on "
                    f"pa{outside} — a live ref outside the superseded_by "
                    "chain holds the row, so the restore did not take it"
                )
                continue
            owner = c.execute(
                "SELECT ref_id FROM refs WHERE ref_id <> %s "
                "AND retired_at IS NOT NULL "
                "AND meta->'rehomed_cite_keys' ? %s LIMIT 1",
                (ref_id, value),
            ).fetchone()
            if owner is not None and not self._superseded_by_passes_through(
                c, int(owner[0]), ref_id
            ):
                notes.append(
                    f"{value!r} left in place — retired "
                    f"pa{int(owner[0])} claims it as its own rehomed "
                    "cite_key, so this restore leaves it for that "
                    "ref's own restore"
                )
                continue
            key_holder = c.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind = 'cite_key' AND id_value = %s",
                (value,),
            ).fetchone()
            if key_holder is not None:
                notes.append(
                    f"{value!r} not restored as an alias — "
                    f"pa{int(key_holder[0])} holds it as a live "
                    "cite_key, so a restored alias would only shadow it"
                )
                continue
            c.execute(
                "DELETE FROM ref_identifiers "
                "WHERE id_kind = 'cite_key_alias' AND id_value = %s",
                (value,),
            )
            c.execute(
                "INSERT INTO ref_identifiers "
                "(id_kind, id_value, ref_id, source) "
                "VALUES ('cite_key_alias', %s, %s, 'restore') "
                "ON CONFLICT DO NOTHING",
                (value, ref_id),
            )
            moved_aliases.append(value)
        if moved_keys or moved_aliases:
            self._strip_moved_marker_claims(c, ref_id, moved_keys, moved_aliases)

    @staticmethod
    def _alias_held_outside_chain(
        c: Connection, value: str, chain: set[int]
    ) -> int | None:
        """A live ref outside ``chain`` holding ``value`` as a
        ``cite_key_alias``, else ``None``.

        The move-back's delete-by-value may legitimately take the row
        from any survivor-chain member or any retired ref — an outside
        LIVE holder is an unrelated claim the restore must not steal."""
        row = c.execute(
            "SELECT i.ref_id FROM ref_identifiers i "
            "JOIN refs r ON r.ref_id = i.ref_id "
            "WHERE i.id_kind = 'cite_key_alias' AND i.id_value = %s "
            "AND r.retired_at IS NULL",
            (value,),
        ).fetchone()
        if row is None or int(row[0]) in chain:
            return None
        return int(row[0])

    @staticmethod
    def _superseded_by_passes_through(
        c: Connection, owner_id: int, ref_id: int
    ) -> bool:
        """Whether ``owner_id``'s ``superseded_by`` chain runs through
        ``ref_id`` — this ref is a downstream tombstone the owner folded
        through, so the owner's own-key claim on a value this ref's
        alias list records is honoured by moving the row HERE (the
        owner's later restore takes it back from a live chain member),
        not by leaving it on the survivor where that owner's chain can
        no longer reach it."""
        link_id: int | None = owner_id
        seen: set[int] = set()
        while link_id is not None and link_id not in seen:
            if link_id == ref_id:
                return True
            seen.add(link_id)
            nxt = c.execute(
                "SELECT meta->>'superseded_by' FROM refs WHERE ref_id = %s",
                (link_id,),
            ).fetchone()
            link_id = int(nxt[0]) if nxt is not None and nxt[0] else None
        return False

    @staticmethod
    def _strip_moved_marker_claims(
        c: Connection,
        ref_id: int,
        moved_keys: list[str],
        moved_aliases: list[str],
    ) -> None:
        """Drop just-restored values from every OTHER retired ref's
        marker lists.

        A chained merge records an upstream loser's values on the next
        loser's marker list too (L1's key lands in L2's
        ``rehomed_cite_key_aliases`` when L2 folds into S). Restoring
        L1 moves the value back but L2's claim survives — its own later
        restore would re-move a value it no longer owns (or mint a
        shadowing alias). The claim goes in the same transaction that
        moves the value, so only the true owner ever names it again.

        The strip is asymmetric: ``rehomed_cite_key_aliases`` loses
        every moved value, but ``rehomed_cite_keys`` loses only values
        this ref took back as its own keys. A value returned through
        the ALIAS list never erases another ref's own-key claim — the
        owner outranks an alias claim, and erasing it would leave the
        owner keyless when its own restore later finds nothing to
        move back."""
        moved = list(dict.fromkeys([*moved_keys, *moved_aliases]))
        rows = c.execute(
            "SELECT ref_id, meta FROM refs WHERE ref_id <> %s "
            "AND retired_at IS NOT NULL "
            "AND (meta->'rehomed_cite_keys' ?| %s::text[] "
            "     OR meta->'rehomed_cite_key_aliases' ?| %s::text[])",
            (ref_id, moved_keys, moved),
        ).fetchall()
        for other_id, other_meta in rows:
            updated = dict(other_meta or {})
            changed = False
            for key, taken in (
                ("rehomed_cite_keys", set(moved_keys)),
                ("rehomed_cite_key_aliases", set(moved)),
            ):
                claimed = updated.get(key)
                if isinstance(claimed, list) and any(str(v) in taken for v in claimed):
                    remaining = [v for v in claimed if str(v) not in taken]
                    if remaining:
                        updated[key] = remaining
                    else:
                        del updated[key]
                    changed = True
            if changed:
                c.execute(
                    "UPDATE refs SET meta = %s, updated_at = now() WHERE ref_id = %s",
                    (Jsonb(updated), other_id),
                )

    def retire_todo_subtree(self, ref_id: int) -> int:
        """Soft-delete a todo and every live ``kind='todo'`` descendant.
        Cascading form of :meth:`retire_ref` for the scheduling
        tree — a live child left under a deleted parent is *stranded
        debris* (the nursery orphan walk needs a live parent chain, so it
        evades detection while surfacing as a stuck-doable leaf forever;
        2026-08-11 prod wipe found 401 such rows). Non-todo children
        (``job``, review ``finding``) keep their own lifecycles, left
        alone.

        Returns descendants deleted (excluding root); raises
        ``NotFound`` when the root is missing/already deleted —
        descendants of an already-deleted root are swept first, so a
        retry after a half-failure converges."""
        sql = (
            "WITH RECURSIVE sub AS ("
            "  SELECT r.ref_id FROM refs r"
            "   WHERE r.ref_id = %s AND r.kind = 'todo'"
            "  UNION ALL"
            "  SELECT c.ref_id FROM refs c JOIN sub s ON c.parent_id = s.ref_id"
            "   WHERE c.kind = 'todo' AND c.retired_at IS NULL"
            ") "
            "UPDATE refs SET retired_at = now() "
            "WHERE ref_id IN (SELECT ref_id FROM sub) AND retired_at IS NULL "
            "RETURNING ref_id"
        )
        with self.pool.connection() as c:
            deleted = {row[0] for row in c.execute(sql, (ref_id,)).fetchall()}
        if ref_id not in deleted:
            raise NotFound(f"ref id={ref_id} not found (or already deleted)")
        return len(deleted) - 1

    def touch_ref(
        self,
        ref_id: int,
        *,
        auto_refresh_days: int | None = None,
        conn: Connection | None = None,
    ) -> None:
        """Mark a ref as freshly relevant (migration 0011/Model A). Bumps
        ``refreshed_at=now()`` so the decay weight returns to 1.0 for the
        ``auto_refresh_days`` window; passing ``auto_refresh_days`` also
        updates that window (``touch(ref, auto_refresh_days=90)``
        refreshes and extends). Raises :class:`NotFound` if the ref is
        missing/soft-deleted. On a durable ref (``auto_refresh_days IS
        NULL``) with no kwarg, this is harmless — durable refs ignore the
        timestamp for ranking."""
        if auto_refresh_days is not None:
            sql = (
                "UPDATE refs SET refreshed_at = now(), "
                "auto_refresh_days = %s, updated_at = now() "
                "WHERE ref_id = %s AND retired_at IS NULL"
            )
            params: tuple[Any, ...] = (auto_refresh_days, ref_id)
        else:
            sql = (
                "UPDATE refs SET refreshed_at = now(), updated_at = now() "
                "WHERE ref_id = %s AND retired_at IS NULL"
            )
            params = (ref_id,)
        if conn is not None:
            rowcount = conn.execute(sql, params).rowcount
        else:
            with self.pool.connection() as c:
                rowcount = c.execute(sql, params).rowcount
        if rowcount == 0:
            raise NotFound(f"ref id={ref_id} not found (or already deleted)")

    def stamp_ref_meta(
        self,
        ref_id: int,
        updates: dict[str, Any],
        *,
        conn: Connection | None = None,
    ) -> None:
        """Shallow-merge ``updates`` into a ref's ``meta`` JSONB.

        Used by ``supersede`` to record ``meta.superseded_by = <new_id>``
        on each retired original so provenance is queryable after the
        soft-delete. ``meta || %s`` is a top-level merge: existing keys
        are overwritten, others preserved. No-op-safe on a missing key.
        """
        sql = "UPDATE refs SET meta = meta || %s, updated_at = now() WHERE ref_id = %s"
        if conn is not None:
            conn.execute(sql, (Jsonb(updates), ref_id))
        else:
            with self.pool.connection() as c:
                c.execute(sql, (Jsonb(updates), ref_id))

    def set_export_lint_note(self, ref_id: int, summary: str | None) -> None:
        """Set or clear the draft advisory without changing its edit timestamp."""
        with self.pool.connection() as conn:
            if summary is None:
                conn.execute(
                    "UPDATE refs SET meta = meta - 'export_lint_note'"
                    " WHERE ref_id = %s AND kind = 'draft' AND meta ? 'export_lint_note'",
                    (ref_id,),
                )
            else:
                conn.execute(
                    "UPDATE refs SET meta = meta || %s"
                    " WHERE ref_id = %s AND kind = 'draft'"
                    " AND meta->>'export_lint_note' IS DISTINCT FROM %s",
                    (Jsonb({"export_lint_note": summary}), ref_id, summary),
                )

    def stamp_ref_meta_entries(
        self,
        ref_id: int,
        updates: dict[str, Any],
        *,
        map_key: str,
        set_entries: dict[str, Any],
        drop_entries: tuple[str, ...] = (),
        conn: Connection | None = None,
    ) -> None:
        """Shallow-merge ``updates`` AND entry-merge a nested ``meta`` map,
        under a row lock, in one transaction.

        The :meth:`trust_stamp_correct` pattern: reads the row ``FOR
        UPDATE``, applies ``updates`` top-level plus ``set_entries`` /
        ``drop_entries`` to the nested map ``meta[map_key]``, and writes
        the merged ``meta`` back in the SAME transaction. A plain
        :meth:`stamp_ref_meta` of the whole nested map from a pre-read
        snapshot can lose entries a concurrent writer committed between
        the read and the write — a harvest re-stamping another measure's
        basis while ``quest.environment_stamps`` merges its env entries
        retained the new value but reverted the new basis (review
        td659951). A map that ends up empty is stored as JSON null when
        (and only when) a map was stored before — never created empty.
        """
        sql_lock = "SELECT meta FROM refs WHERE ref_id = %s FOR UPDATE"
        sql_update = "UPDATE refs SET meta = %s, updated_at = now() WHERE ref_id = %s"

        def _apply(c: Connection) -> None:
            row = c.execute(sql_lock, (ref_id,)).fetchone()
            if row is None:
                raise NotFound(f"ref id={ref_id} not found")
            meta = dict(row[0] or {})
            for k, v in updates.items():
                meta[k] = v
            prior = meta.get(map_key)
            merged = dict(prior) if isinstance(prior, dict) else {}
            for k in drop_entries:
                merged.pop(k, None)
            merged.update(set_entries)
            if merged:
                meta[map_key] = merged
            elif prior is not None:
                meta[map_key] = None
            c.execute(sql_update, (Jsonb(meta), ref_id))

        if conn is not None:
            _apply(conn)
        else:
            with self.pool.connection() as c:
                _apply(c)

    def trust_stamp_correct(
        self,
        ref_id: int,
        key: str,
        value: bool | None,
        *,
        log_key: str,
        reason: str,
        evidence: str | None,
        at: str,
        conn: Connection | None = None,
    ) -> tuple[Any, int]:
        """Atomically apply one harvest trust-stamp correction (gr592893).

        Reads the ref's ``meta`` under a row lock (``SELECT … FOR UPDATE``)
        and writes the stamp + audit append in the same transaction, so
        the recorded ``from`` value and the ``log_key`` append both reflect
        the latest committed state: two concurrent corrections serialize
        instead of the second overwriting the audit log from a stale
        snapshot (td625122 review of td625121). ``value`` is the new bool
        verdict; ``None`` performs an audited unset — the key is removed
        and the log entry's ``to`` is ``None`` — the only door restoring a
        stamp to absence. An unset on a key that isn't currently stamped
        refuses (:class:`BadInput`), decided under the lock so it can't
        race a concurrent correction. Returns ``(prior, entry_count)``:
        ``prior`` is the stamped bool or ``None`` when absent, and
        ``entry_count`` the audit log's length after the append.
        """
        sql_lock = "SELECT meta FROM refs WHERE ref_id = %s FOR UPDATE"
        sql_update = "UPDATE refs SET meta = %s, updated_at = now() WHERE ref_id = %s"

        def _apply(c: Connection) -> tuple[Any, int]:
            row = c.execute(sql_lock, (ref_id,)).fetchone()
            if row is None:
                raise NotFound(f"ref id={ref_id} not found")
            meta = dict(row[0] or {})
            prior = meta.get(key)
            if value is None and not isinstance(prior, bool):
                raise BadInput(
                    f"{key} is not stamped on this design — nothing to unset",
                    next=f"{render_verb('put', 'structure', id='<slug>', mode='trust', args={'stamp': {key: '<bool>', 'reason': 'why'}})}",
                )
            prior_log = meta.get(log_key)
            entries = list(prior_log) if isinstance(prior_log, list) else []
            entries.append(
                {
                    "key": key,
                    "from": prior if isinstance(prior, bool) else None,
                    "to": value,
                    "reason": reason,
                    "evidence": evidence,
                    "at": at,
                }
            )
            if value is None:
                meta.pop(key, None)
            else:
                meta[key] = value
            meta[log_key] = entries
            c.execute(sql_update, (Jsonb(meta), ref_id))
            return prior, len(entries)

        if conn is not None:
            return _apply(conn)
        with self.pool.connection() as c, c.transaction():
            return _apply(c)

    def set_ref_owner(
        self,
        ref_id: int,
        login: str | None,
        *,
        conn: Connection | None = None,
    ) -> bool:
        """Set (or clear, ``login=None``) a single ref's ``owner_login``.

        Touches ``updated_at`` like every other ref mutation. Returns
        whether a live row matched — ``False`` for a missing or already
        soft-deleted ``ref_id`` rather than raising, mirroring
        :meth:`touch_viewed`'s tolerant style since this is an ownership
        bookkeeping op, not a content write. An unknown ``login`` raises
        the DB's own FK-violation error (``owner_login`` FKs to
        ``web_users.login``).
        """
        sql = (
            "UPDATE refs SET owner_login = %s, updated_at = now() "
            "WHERE ref_id = %s AND retired_at IS NULL"
        )
        params = (login, ref_id)
        if conn is not None:
            rowcount = conn.execute(sql, params).rowcount
        else:
            with self.pool.connection() as c:
                rowcount = c.execute(sql, params).rowcount
        return rowcount > 0

    def claim_unowned_refs(
        self,
        kind: str,
        login: str,
        *,
        conn: Connection | None = None,
    ) -> int:
        """Bulk-claim every unowned live ref of ``kind`` for ``login``.

        The runtime path for the "first consumer" story: the anki
        worker syncs cards it minted before an owner was assigned (or
        before this migration existed at all), and claims them for the
        AnkiWeb account it's syncing as a one-shot catch-up rather than
        threading ``owner_login`` through every mint call site. Only
        rows with ``owner_login IS NULL`` move — an already-owned row is
        never reassigned by a claim. Returns the number of rows claimed.
        """
        sql = (
            "UPDATE refs SET owner_login = %s, updated_at = now() "
            "WHERE kind = %s AND owner_login IS NULL AND retired_at IS NULL"
        )
        params = (login, kind)
        if conn is not None:
            return conn.execute(sql, params).rowcount
        with self.pool.connection() as c:
            return c.execute(sql, params).rowcount

    def kind_for_slug(self, slug: str) -> str | None:
        """The kind of the **unique** live ref whose ``cite_key`` is
        ``slug``, or ``None`` when no ref matches or more than one kind
        does. Used by the dispatcher to self-identify a slug-addressed id
        (``get(id='wu22c~312')``) without a ``kind=`` — ``None`` on
        ambiguity means an ambiguous slug is never silently mis-routed.
        One indexed lookup on ``ref_identifiers``."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT r.kind FROM ref_identifiers ri "
                "JOIN refs r ON r.ref_id = ri.ref_id "
                "WHERE ri.id_kind = 'cite_key' AND ri.id_value = %s "
                "AND r.retired_at IS NULL LIMIT 2",
                (slug,),
            ).fetchall()
        return str(rows[0][0]) if len(rows) == 1 else None

    def most_recent_kind(self, *, kinds: list[str] | None = None) -> str | None:
        """The kind of the most recently updated live ref. ``kinds=``
        restricts to a whitelist (``None`` = any); ``None`` returned if
        the corpus/whitelist match is empty. Used by the runtime
        dispatcher to default ``kind=`` for a ``search()`` call that
        omits it — biases toward what the agent's been working with (a
        7B caller forgetting ``kind=`` is a real risk). One indexed
        query against ``refs.updated_at``."""
        clauses = ["retired_at IS NULL"]
        params: list[Any] = []
        if kinds is not None:
            if not kinds:
                # An empty whitelist would produce ``WHERE kind IN ()``
                # which Postgres rejects — short-circuit instead.
                return None
            clauses.append("kind = ANY(%s)")
            params.append(list(kinds))
        sql = (
            "SELECT kind FROM refs "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY updated_at DESC LIMIT 1"
        )
        with self.pool.connection() as conn:
            row = conn.execute(sql, params).fetchone()
        return None if row is None else str(row[0])

    def ref_kinds_present(self) -> set[str]:
        """Distinct ``refs.kind`` values owning at least one row — live or
        retired. Retired rows count on purpose: a trash view (Drive's
        ``state=deleted``) can still return them, so a kind whose only
        rows are deleted is not a guaranteed-empty selection (gr664402)."""
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT DISTINCT kind FROM refs").fetchall()
        return {str(r[0]) for r in rows}

    #: Whitelisted ``ORDER BY`` clauses for :meth:`list_refs`. Keys are
    #: the safe identifiers a caller (e.g. the web Refs tab) may pass as
    #: ``order_by``; values are the literal SQL (column already aliased
    #: ``r``). Never interpolate a caller string into the ORDER BY — only
    #: values from this map reach the query.
    _LIST_ORDER_BY: ClassVar[dict[str, str]] = {
        "updated_desc": "r.updated_at DESC",
        "prio_asc": "coalesce(r.prio, 5) ASC, r.updated_at DESC, r.ref_id DESC",
        # Triage order (gripe open view): within a PRIO the oldest waits
        # longest, so it comes first; a fresh comment does not reorder.
        "prio_age": "coalesce(r.prio, 5) ASC, r.created_at ASC, r.ref_id ASC",
        "updated_asc": "r.updated_at ASC",
        # Most recently *opened* in the reader first; never-opened refs fall
        # to the bottom, then by last write. Backs the drafts list.
        "viewed_desc": "r.last_viewed_at DESC NULLS LAST, r.updated_at DESC",
        "created_desc": "r.created_at DESC",
        "created_asc": "r.created_at ASC",
        "title_asc": "r.title ASC",
        "title_desc": "r.title DESC",
        "id_desc": "r.ref_id DESC",
        "id_asc": "r.ref_id ASC",
        # cfp deadline browse (gr462088): meta.deadline / meta.opens_on
        # are ISO dates (YYYY-MM-DD text), so a text sort is a date sort;
        # NULLS LAST keeps undated calls at the bottom.
        "deadline_asc": (
            "r.meta->>'deadline' ASC NULLS LAST, r.updated_at DESC, r.ref_id DESC"
        ),
        "opens_on_asc": (
            "r.meta->>'opens_on' ASC NULLS LAST, r.updated_at DESC, r.ref_id DESC"
        ),
        # The gripe ``sort=`` vocabulary (gr595573) — ``/gripes`` and the
        # gripe MCP browse share ``precis.utils.gripe_order``, so one
        # helper emits these fragments and the surfaces can't drift.
        # ``gripe_drain`` is the default queue order: the dispatch score
        # first, then size s<m<l<unsized, oldest first; ``gripe_prio``
        # (gr604514) is the human-PRIO ladder — lower = hotter, unset
        # reads as normal — then size, then oldest.
        **{
            f"gripe_{name}": gripe_order.order_by_sql(name)
            for name in gripe_order.SORT_VALUES
        },
    }

    def touch_viewed(self, ref_id: int) -> None:
        """Stamp ``refs.last_viewed_at = now()`` — a human *access* record (the
        reader page-load), distinct from ``updated_at`` (writes). Drives the
        drafts list's ``viewed_desc`` order. A single PK UPDATE; callers stamp
        only on a full page open, not the live-poll endpoints, so an open tab
        polling doesn't keep a draft pinned to the top."""
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET last_viewed_at = now() WHERE ref_id = %s",
                (ref_id,),
            )

    _RECALL_THROTTLE = (
        "AND (last_recalled_at IS NULL OR last_recalled_at < now() - interval '1 hour')"
    )

    def touch_recalled(self, ref_id: int) -> None:
        """Stamp ``refs.last_recalled_at = now()`` — an *agent* access record
        (``get`` rendering a ref's own view, any ref-backed kind). One PK
        UPDATE, throttled to once an hour in SQL; touches no other column
        (``updated_at`` and the revision log stay put — a read is not an
        edit). Failure-tolerant: a read never breaks on its own bookkeeping."""
        self._stamp_recalled_sql(
            f"UPDATE refs SET last_recalled_at = now() WHERE ref_id = %s "
            f"{self._RECALL_THROTTLE}",
            (ref_id,),
        )

    def ensure_skill_ref(self, slug: str) -> int:
        """Find-or-mint the lazy anchor ``refs(kind='skill', slug=<skill id>)``.

        The skill's markdown file stays the source of truth; the row is only
        an anchor for links, ``last_recalled_at`` and open-concern lookups.
        Chunkless, so the embed/summary cascade never sees it. The CALLER
        validates ``slug`` against the skill index — an unknown id must never
        mint. Race: two first uses both miss the probe and both insert; the
        loser's ``cite_key`` claim is refused (:meth:`insert_ref`'s
        ``Conflict``), its savepoint rolls back and it re-probes onto the
        winner (as :meth:`ensure_part_ref`)."""

        with self.pool.connection() as conn:
            hit = self.get_ref(kind="skill", id=slug)
            if hit is not None:
                return int(hit.id)
            try:
                with conn.transaction():
                    ref = self.insert_ref(
                        kind="skill",
                        slug=slug,
                        title=slug,
                        meta={"set_by": "system"},
                        conn=conn,
                    )
                    return int(ref.id)
            except Conflict:
                # A live ref holds the slug: a skill ref means we lost the
                # race — return the winner; a foreign-kind holder is a
                # real conflict and re-raises.
                won = self.get_ref(kind="skill", id=slug)
                if won is not None:
                    return int(won.id)
                raise

    def ensure_python_ref(
        self,
        qualname: str,
        *,
        alias: str | None = None,
        file: str | None = None,
    ) -> int:
        """Find-or-mint the lazy anchor ``refs(kind='python', slug=<qualname>)``.

        gr702978: python symbols are file-backed — the code stays in git,
        the anchor row exists only so notes can link a symbol and the
        inbound edges have something to point at. Chunkless, so the
        embed/summary cascade never sees it. The CALLER validates the
        qualname against the live code index (``mint_python_mentions`` /
        the python handler's ``symbol_anchor``) — an unknown qualname
        must never mint. ``alias``/``file`` stamp where the symbol was
        seen, so a later "gone" read can say what vanished. Race: two
        first mentions both miss the probe and both insert; the loser's
        ``cite_key`` claim is refused (:meth:`insert_ref`'s
        ``Conflict``), its savepoint rolls back and it re-probes onto the
        winner (as :meth:`ensure_skill_ref`). A retired anchor's slug is
        reclaimed by ``insert_ref`` on re-mention, so a symbol that went
        away and came back re-anchors cleanly.
        """
        with self.pool.connection() as conn:
            hit = self.get_ref(kind="python", id=qualname)
            if hit is not None:
                return int(hit.id)
            meta: dict[str, Any] = {"set_by": "system"}
            if alias:
                meta["alias"] = alias
            if file:
                meta["file"] = file
            try:
                with conn.transaction():
                    ref = self.insert_ref(
                        kind="python",
                        slug=qualname,
                        title=qualname,
                        meta=meta,
                        conn=conn,
                    )
                    return int(ref.id)
            except Conflict:
                won = self.get_ref(kind="python", id=qualname)
                if won is not None:
                    return int(won.id)
                raise

    def python_symbol_ref_id(self, qualname: str) -> int | None:
        """The live anchor ref id for a python qualname — probe only,
        never mints (the write doors mint; read-side callers stay pure)."""
        ref = self.get_ref(kind="python", id=qualname)
        return int(ref.id) if ref is not None else None

    def _open_gripe_sql(self) -> tuple[str, list[Any]]:
        """WHERE fragment (alias ``g``) for a gripe that is not yet closed."""
        frags: list[str] = []
        params: list[Any] = []
        for st in ("done", "wontfix"):
            frag, prm = build_tag_filter([f"STATUS:{st}"], ref_alias="g")
            frags.append(f"NOT ({frag})")
            params.extend(prm)
        return " AND ".join(frags), params

    def skill_open_concerns(
        self, slug: str, *, limit: int = 3
    ) -> tuple[int, list[tuple[int, str]]]:
        """``(count, [(gripe ref_id, title), ...])`` of open gripes linking the
        skill's anchor ref, oldest first (``limit`` rows). ``(0, [])`` when the
        skill has no anchor row yet."""
        open_sql, open_params = self._open_gripe_sql()
        sql = (
            "SELECT g.ref_id, g.title FROM links l "
            "JOIN refs g ON g.ref_id = l.src_ref_id AND g.kind = 'gripe' "
            "AND g.retired_at IS NULL "
            "WHERE l.dst_ref_id = (SELECT ref_id FROM ref_identifiers "
            "  WHERE id_kind = 'cite_key' AND id_value = %s "
            "  AND ref_id IN (SELECT ref_id FROM refs WHERE kind = 'skill')) "
            f"AND {open_sql} GROUP BY g.ref_id, g.title ORDER BY g.ref_id"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, [slug, *open_params]).fetchall()
        return len(rows), [(int(r[0]), str(r[1] or "")) for r in rows[:limit]]

    def skill_usage(self) -> dict[str, tuple[Any, int]]:
        """``{skill id: (last read, open concern count)}`` for every skill with
        an anchor row. Last read is ``GREATEST(last_recalled_at,
        last_viewed_at)`` (None when never read)."""
        open_sql, open_params = self._open_gripe_sql()
        sql = (
            "SELECT ri.id_value, GREATEST(s.last_recalled_at, s.last_viewed_at), "
            "  (SELECT count(DISTINCT g.ref_id) FROM links l "
            "   JOIN refs g ON g.ref_id = l.src_ref_id AND g.kind = 'gripe' "
            "   AND g.retired_at IS NULL "
            f"   WHERE l.dst_ref_id = s.ref_id AND {open_sql}) "
            "FROM refs s JOIN ref_identifiers ri ON ri.ref_id = s.ref_id "
            "AND ri.id_kind = 'cite_key' "
            "WHERE s.kind = 'skill' AND s.retired_at IS NULL"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, open_params).fetchall()
        return {str(r[0]): (r[1], int(r[2])) for r in rows}

    def _read_ident_target(self, kind: str, ident: str) -> tuple[str, Any] | None:
        """Resolve a ``get`` id as the caller spelled it — an int, a
        ``kind:id`` target, a record handle (``me5``), a chunk handle
        (``pc<N>``, relative chunk nav) or a slug — to the ref a read
        counts against: ``("ref", ref_id)``, ``("chunk", chunk_pk)`` (the
        parent ref reads, gr514186), ``("cite_key", value)`` for a slug,
        ``("skill", slug)`` for a skill id, or ``None`` when the ident
        can't name a ``kind`` ref. Shared by :meth:`touch_recalled_for`
        and :meth:`bump_ref_read_for`."""
        from precis.utils import handle_registry

        s = ident.strip()
        if s.startswith(f"{kind}:"):
            s = s[len(kind) + 1 :].strip()
        if kind == "skill":
            return ("skill", s.split("~", 1)[0].split("/", 1)[0].strip())
        if not s:
            return None
        base = re.split(r"~|\.\.", s, maxsplit=1)[0].strip()
        if not base:
            return None
        parsed = handle_registry.parse(base)
        if parsed is not None:
            if parsed[0] != kind:
                return None
            return ("chunk", parsed[2]) if parsed[1] else ("ref", parsed[2])
        rel = handle_registry.parse_relative(base)
        if rel is not None:
            if rel[0] != kind:
                return None
            return ("chunk", rel[2])
        if base.isdigit():
            return ("ref", int(base))
        return ("cite_key", base)

    def touch_recalled_for(self, kind: str, ident: str) -> None:
        """:meth:`touch_recalled` from a ``get`` id as the caller spelled it —
        an int, a ``kind:id`` target, a record handle (``me5``) or a slug —
        in ONE statement on one connection (no id lookup first). A chunk read
        (``pa123~4``, ``pa123~4..8``, a ``pc…`` handle, relative chunk nav)
        counts as a read of the parent ref (gr514186): the selector is
        stripped, a chunk handle maps to the chunk's owning ref, same 1h
        throttle."""
        target = self._read_ident_target(kind, ident)
        if target is None:
            return
        shape, value = target
        if shape == "skill":
            self._touch_skill_recalled(value)
            return
        if shape == "chunk":
            self._stamp_recalled_sql(
                f"UPDATE refs SET last_recalled_at = now() "
                f"WHERE kind = %s AND ref_id = (SELECT ref_id FROM chunks "
                f"WHERE chunk_id = %s) {self._RECALL_THROTTLE}",
                (kind, value),
            )
            return
        if shape == "ref":
            self._stamp_recalled_sql(
                f"UPDATE refs SET last_recalled_at = now() "
                f"WHERE ref_id = %s AND kind = %s {self._RECALL_THROTTLE}",
                (value, kind),
            )
            return
        self._stamp_recalled_sql(
            f"UPDATE refs SET last_recalled_at = now() "
            f"WHERE kind = %s AND ref_id = (SELECT ref_id FROM ref_identifiers "
            f"WHERE id_kind = 'cite_key' AND id_value = %s) {self._RECALL_THROTTLE}",
            (kind, value),
        )

    def drive_read_ref_id(self, kind: str, ident: str) -> int | None:
        """Resolve a successful runtime read to its stored ref for Drive."""
        target = self._read_ident_target(kind, ident)
        if target is None:
            return None
        shape, value = target
        if shape == "chunk":
            handle = handle_registry.try_format(kind, value, chunk=True)
            resolved = self.resolve_handle(handle) if handle else None
            return resolved.ref_id if resolved is not None else None
        ref = self.get_ref(kind=kind, id=value)
        return ref.id if ref is not None else None

    def bump_ref_read_for(
        self, kind: str, ident: str, *, actor: str, reader: str
    ) -> None:
        """Count one read of the ref ``ident`` names in ``ref_reads``
        (gr524009) — the same id resolution as :meth:`touch_recalled_for`
        (a chunk get counts against its parent ref), one ``SELECT
        bump_ref_read(...)``, fire-and-forget. ``actor`` is ``'agent'``
        (an MCP call) or ``'human'`` (the /eye route under an
        authenticated user); ``reader`` is the per-reader 60s debounce
        identity — the MCP session/token or the user's actor string.
        Fail-soft: pre-0261 the function doesn't exist and the read is
        still served."""
        target = self._read_ident_target(kind, ident)
        if target is None:
            return
        shape, value = target
        if shape == "skill":
            if not self._skill_ref_for(value):
                return
            self._bump_read_sql(
                "SELECT bump_ref_read(ref_id, %s, %s) FROM refs "
                "WHERE kind = 'skill' AND ref_id = (SELECT ref_id FROM "
                "ref_identifiers WHERE id_kind = 'cite_key' "
                "AND id_value = %s)",
                (actor, reader, value),
            )
            return
        if shape == "chunk":
            self._bump_read_sql(
                "SELECT bump_ref_read(ref_id, %s, %s) FROM chunks WHERE chunk_id = %s",
                (actor, reader, value),
            )
            return
        if shape == "ref":
            self._bump_read_sql(
                "SELECT bump_ref_read(ref_id, %s, %s) FROM refs "
                "WHERE ref_id = %s AND kind = %s",
                (actor, reader, value, kind),
            )
            return
        self._bump_read_sql(
            "SELECT bump_ref_read(ref_id, %s, %s) FROM refs "
            "WHERE kind = %s AND ref_id = (SELECT ref_id FROM ref_identifiers "
            "WHERE id_kind = 'cite_key' AND id_value = %s)",
            (actor, reader, kind, value),
        )

    def _bump_read_sql(self, sql: str, params: tuple[Any, ...]) -> None:
        try:
            with self.pool.connection() as conn:
                conn.execute(sql, params)
        except Exception:
            logging.getLogger(__name__).debug("ref_read bump failed", exc_info=True)

    def _touch_skill_recalled(self, ident: str) -> None:
        """Stamp the parent skill of a skill ``get`` id — ``slug``,
        ``slug~N`` / ``slug~A..B`` and ``slug/toc`` all count as a read of
        ``slug``. Mints the anchor row on the first read; unknown or synthesised
        ids (``toc``, ``precis-help``, an alias) are skipped. Fail-soft: skills
        must stay readable with the DB down, and with no probe registered
        (:func:`set_skill_probe`) nothing is minted."""
        slug = ident.split("~", 1)[0].split("/", 1)[0].strip()
        if not self._skill_ref_for(slug):
            return
        self._stamp_recalled_sql(
            f"UPDATE refs SET last_recalled_at = now() "
            f"WHERE kind = 'skill' AND ref_id = (SELECT ref_id FROM ref_identifiers "
            f"WHERE id_kind = 'cite_key' AND id_value = %s) {self._RECALL_THROTTLE}",
            (slug,),
        )

    def _stamp_recalled_sql(self, sql: str, params: tuple[Any, ...]) -> None:
        try:
            with self.pool.connection() as conn:
                conn.execute(sql, params)
        except Exception:
            logging.getLogger(__name__).debug("recall stamp failed", exc_info=True)

    def _skill_ref_for(self, slug: str) -> bool:
        """Probe ``slug`` against the skill index and mint its anchor row
        (:meth:`ensure_skill_ref`) — the shared first step of the skill
        read-stamp paths (:meth:`bump_ref_read_for`,
        :meth:`_touch_skill_recalled`). Synthesised/unknown ids and any
        mint failure read as ``False`` — fail-soft, the caller just skips
        its stamp."""
        probe = _SKILL_PROBE
        try:
            if probe is None or not slug or not probe(slug):
                return False
            self.ensure_skill_ref(slug)
            return True
        except Exception:
            logging.getLogger(__name__).debug("skill mint failed", exc_info=True)
            return False

    def list_refs(
        self,
        *,
        kind: str | list[str] | None = None,
        provider: str | None = None,
        updated_after: datetime | None = None,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        has_pdf: bool | None = None,
        has_chunks: bool | None = None,
        has_schedule: bool | None = None,
        meta_has: str | None = None,
        owner_login: str | None = None,
        unowned: bool = False,
        id_min: int | None = None,
        id_max: int | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        closed_after: datetime | None = None,
        closed_before: datetime | None = None,
        closed_values: Iterable[str] | None = None,
        order_by: str = "updated_desc",
        limit: int | None = 50,
        offset: int = 0,
    ) -> list[Ref]:
        """Paginated list of live refs, filter by kind/provider/tags.

        Pass ``limit=None`` to list all matching rows after the offset.

        ``kind`` is one kind or a list of them (``r.kind = ANY(…)``) —
        the source-search primitive's filtered listing passes its whole
        resolved kind set.

        ``closed_after``/``closed_before`` bound the *closure* clock —
        the set-time of the ref's newest live ``STATUS`` tag whose
        value is in ``closed_values`` (default
        :data:`_CLOSED_VALUES_DEFAULT`; ``closed_before`` exclusive) —
        instead of mint time (gr592737). A lone ``closed_values``
        filters to refs currently carrying an in-set status tag.
        ``order_by='closed_desc'``/``'closed_asc'`` sorts on that same
        closure clock, ``NULLS LAST`` so unclosed refs trail.

        ``meta_has=`` keeps refs whose ``meta`` carries that top-level key
        (``meta ? key`` — the generalised ``has_schedule``); the gripe-fix
        queue views select the gripes in the loop by ``meta_has='fix'``.
        ``order_by`` is one of :attr:`_LIST_ORDER_BY`'s keys (default
        ``updated_desc``) or ``'closed_desc'``/``'closed_asc'``; an
        unknown key falls back rather than erroring
        (a stale client bookmark can't 500). ``has_pdf``/``has_chunks``
        are tri-state presence filters (``None``=don't filter) keying off
        ``refs.pdf_sha256``/body-chunk existence — back the Papers tab's
        ingested/PDF toggles. ``has_schedule`` filters on
        ``meta ? 'schedule'`` (replaces the old ``level:recurring`` tag).

        ``owner_login=`` narrows to refs owned by that exact login;
        ``unowned=True`` narrows to ``owner_login IS NULL``. Passing both
        is a contradiction (no row can be both owned and unowned) and
        raises :class:`~precis.errors.BadInput` rather than silently
        picking one.
        """
        if owner_login is not None and unowned:
            raise BadInput(
                "list_refs: owner_login= and unowned=True are mutually exclusive"
            )
        # Aliased as ``r`` so the tag-filter helper can reference
        # ``r.ref_id`` uniformly across all store query shapes.
        clauses = [
            "r.retired_at IS NULL",
            "(r.kind <> 'agentlog' OR r.meta->>'trace' IS DISTINCT FROM 'search')",
            secret_fence("r", path="list"),
        ]
        params: list[Any] = []
        if kind is not None:
            if isinstance(kind, str):
                params.append(kind)
                clauses.append("r.kind = %s")
            else:
                params.append([str(k) for k in kind])
                clauses.append("r.kind = ANY(%s)")
        if provider is not None:
            params.append(provider)
            clauses.append("r.provider = %s")
        if owner_login is not None:
            params.append(owner_login)
            clauses.append("r.owner_login = %s")
        if unowned:
            clauses.append("r.owner_login IS NULL")
        if updated_after is not None:
            params.append(updated_after)
            clauses.append("r.updated_at > %s")
        if has_pdf is not None:
            clauses.append(
                "r.pdf_sha256 IS NOT NULL" if has_pdf else "r.pdf_sha256 IS NULL"
            )
        if has_chunks is not None:
            # Correlated EXISTS on the body-chunk index — cheap, and it
            # keeps the filter on the SQL side so pagination stays honest.
            exists = has_body_sql("r")
            clauses.append(exists if has_chunks else f"NOT {exists}")
        if has_schedule is not None:
            clauses.append(
                "(r.meta ? 'schedule')" if has_schedule else "NOT (r.meta ? 'schedule')"
            )
        if meta_has is not None:
            params.append(meta_has)
            clauses.append("(r.meta ? %s)")
        if id_min is not None:
            params.append(id_min)
            clauses.append("r.ref_id >= %s")
        if id_max is not None:
            params.append(id_max)
            clauses.append("r.ref_id <= %s")
        if include_ref_ids is not None:
            params.append(list(include_ref_ids))
            clauses.append("r.ref_id = ANY(%s)")
        if exclude_ref_ids:
            params.append(list(exclude_ref_ids))
            clauses.append("NOT (r.ref_id = ANY(%s))")
        if year_from is not None:
            params.append(year_from)
            clauses.append("r.year >= %s")
        if year_to is not None:
            params.append(year_to)
            clauses.append("r.year <= %s")
        if created_after is not None:
            params.append(created_after)
            clauses.append("r.created_at >= %s")
        if created_before is not None:
            params.append(created_before)
            clauses.append("r.created_at < %s")
        closed_clauses, closed_params = _closed_window_clauses(
            closed_after, closed_before, closed_values
        )
        clauses.extend(closed_clauses)
        params.extend(closed_params)

        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        for tag in exclude_tags or []:
            excluded_frag, excluded_params = build_tag_filter([tag], ref_alias="r")
            clauses.append(f"NOT ({excluded_frag})")
            params.extend(excluded_params)

        order_params: list[Any] = []
        if order_by in ("closed_desc", "closed_asc"):
            # The closure clock is a correlated subquery, not a column —
            # it can't sit in ``_LIST_ORDER_BY`` (those values carry no
            # binds). ``NULLS LAST`` keeps unclosed refs at the tail
            # under DESC (Postgres's NULLS-FIRST default would bury the
            # closed set it was asked to list).
            direction = "DESC" if order_by == "closed_desc" else "ASC"
            order_sql = (
                f"{_closed_status_at_sql('r')} {direction} NULLS LAST, "
                f"r.ref_id {direction}"
            )
            order_params.append(sorted(set(closed_values or _CLOSED_VALUES_DEFAULT)))
        else:
            order_sql = self._LIST_ORDER_BY.get(
                order_by, self._LIST_ORDER_BY["updated_desc"]
            )
        params.extend(order_params)
        params.append(limit)
        params.append(offset)
        sql = (
            f"SELECT {_REFS_COLS_ALIASED} FROM refs r WHERE "
            + " AND ".join(clauses)
            + f" ORDER BY {order_sql} LIMIT %s OFFSET %s"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_ref(r) for r in rows]

    def _recent_refs_where(
        self,
        kinds: list[str],
        *,
        tags: list[str] | None,
        has_pdf: bool | None,
        has_chunks: bool | None,
        has_schedule: bool | None = None,
        has_external_id: bool | None = None,
        no_oa: bool | None = None,
        parent_id: int | None,
        unfiled_only: bool = False,
        ref_ids: list[int] | None,
        deleted: bool,
        updated_since: datetime | None = None,
        viewer: object = None,
    ) -> tuple[list[str], list[Any]]:
        """Shared WHERE clause + params for the ``/drive`` browse — one
        builder feeds both :meth:`recent_refs` (page) and
        :meth:`count_recent_refs` (exact total) so they can't filter
        differently.

        ``has_external_id`` filters on a fetchable external id
        (:func:`fetchable_id_exists_sql` over :data:`STUB_ID_KINDS` —
        doi/arxiv/s2): ``True`` keeps only refs carrying one, matching
        :meth:`stub_backlog`'s stub definition (a PDF-less paper with no
        DOI/arXiv/S2 isn't fetchable, so it shouldn't crowd the download
        queue). ``no_oa`` filters on the cooled no-OA bucket
        (:func:`no_oa_bucket_sql`): ``False`` drops it — the stub queue
        passes this so its count reads as "pending", not "pending plus
        everything every OA source already said no to" (gr453859);
        ``True`` keeps only it.

        ``has_schedule`` filters on ``meta ? 'schedule'`` (replaces the
        old ``level:recurring`` tag). ``unfiled_only`` keeps refs with no
        folder (``parent_id IS NULL`` — the default top-level view;
        mutually exclusive with ``parent_id``, which wins if both set; a
        source kind never carries a parent, so this only ever hides filed
        *artifacts*).

        ``viewer`` owner-scopes ``kind='profile'`` rows
        (:func:`precis.profiles.visible_sql`, gr490266): another owner's
        profile and any soft-deleted profile never list. A login or
        ``None`` (unidentified) is taken as given; anything else resolves
        the acting identity.
        """
        from precis import profiles

        clauses = [
            "r.kind = ANY(%s)",
            "r.retired_at IS NOT NULL" if deleted else "r.retired_at IS NULL",
            "(r.kind <> 'agentlog' OR r.meta->>'trace' IS DISTINCT FROM 'search')",
            secret_fence("r", path="list"),
        ]
        params: list[Any] = [list(kinds)]
        if profiles.KIND in kinds:
            login = profiles.resolve_viewer(cast("Store", self), viewer)
            frag, frag_params = profiles.visible_sql("r", login)
            clauses.append(frag)
            params.extend(frag_params)
        if updated_since is not None:
            clauses.append("r.updated_at > %s")
            params.append(updated_since)
        if has_pdf is not None:
            clauses.append(
                "r.pdf_sha256 IS NOT NULL" if has_pdf else "r.pdf_sha256 IS NULL"
            )
        if has_chunks is not None:
            # "Body" means *usable* body: ``with``/``has:body`` also
            # excludes refs tagged ``body:partial`` / ``body:needs_ocr``
            # (paper_hygiene says their held text isn't the article body)
            # and ``without``/``is:stub`` includes them — the Drive
            # body-availability selector and the slash qualifiers share
            # this one clause (drive-slash-command-line slice 2).
            usable = f"{has_body_sql('r')} AND NOT {unusable_body_tag_sql('r')}"
            clauses.append(usable if has_chunks else f"NOT ({usable})")
        if has_schedule is not None:
            clauses.append(
                "(r.meta ? 'schedule')" if has_schedule else "NOT (r.meta ? 'schedule')"
            )
        if has_external_id is not None:
            # Reuse the canonical fetchable-id test (STUB_ID_KINDS:
            # doi/arxiv/s2) so this filter can't drift from stub_backlog's
            # definition. gr189161.
            exists = fetchable_id_exists_sql("r")
            clauses.append(exists if has_external_id else f"NOT {exists}")
        if no_oa is not None:
            cooled = no_oa_bucket_sql("r")
            clauses.append(cooled if no_oa else f"NOT {cooled}")
        if parent_id is not None:
            clauses.append("r.parent_id = %s")
            params.append(parent_id)
        elif unfiled_only:
            clauses.append("r.parent_id IS NULL")
        if ref_ids is not None:
            clauses.append("r.ref_id = ANY(%s)")
            params.append(list(ref_ids))
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        return clauses, params

    def recent_refs(
        self,
        kinds: list[str],
        *,
        tags: list[str] | None = None,
        has_pdf: bool | None = None,
        has_chunks: bool | None = None,
        has_schedule: bool | None = None,
        has_external_id: bool | None = None,
        no_oa: bool | None = None,
        parent_id: int | None = None,
        unfiled_only: bool = False,
        ref_ids: list[int] | None = None,
        deleted: bool = False,
        oldest: bool = False,
        created: bool = False,
        untried: bool = False,
        downloadable_first: bool = False,
        limit: int = 30,
        offset: int = 0,
        updated_since: datetime | None = None,
        viewer: object = _ACTING_VIEWER,
    ) -> list[Ref]:
        """Most-recently-*edited* refs across a *set* of kinds, newest
        first. Backs the ``/drive`` no-query landing; ordered by
        ``updated_at`` (not ``created_at``) so a re-worked artifact
        bubbles up — ``updated_at`` bumps only on genuine content
        changes (body/title/move/meta), not tag/flag writes or
        background embed/summary fills.

        ``tags`` narrows to refs carrying all of them. ``has_pdf=False``
        keeps stubs (``pdf_sha256 IS NULL``); ``True`` keeps only refs
        with a PDF. ``has_external_id=True`` further keeps refs with a
        fetchable id (DOI/arXiv/S2) — paired with ``has_pdf=False`` for
        the "Stubs (to get)" queue, matching :meth:`stub_backlog`'s
        definition; ``no_oa=False`` further drops the cooled no-OA bucket
        from that queue. ``has_chunks`` filters on ≥1 *usable* body chunk
        (chunked vs unchunked facet — a ``body:partial``/``body:needs_ocr``
        tag counts as unchunked). ``parent_id`` narrows to one folder's
        *direct* children; ``unfiled_only`` keeps refs with no folder
        (default top-level view, mutually exclusive with ``parent_id``).

        ``ref_ids`` restricts to an explicit allow-list (the
        ``/drive?cited_by=<draft>`` scope): ``None``=no restriction,
        **empty list**=restrict to nothing (``[]``, not the whole
        corpus). ``deleted=True`` flips to soft-deleted-only (trash
        view, no undelete surface). ``oldest=True`` reverses order.
        ``untried=True`` overrides ``oldest`` with the downloads queue's
        order: never-manually-opened first, then oldest-attempt-first —
        a ``LEFT JOIN`` on the last ``source='manual:open'``
        ``ref_events`` row (written by "Open all downloads").
        ``downloadable_first=True`` floats rows with a hand-downloadable
        id (DOI/arXiv) ahead of the rest under any sort, so S2-only
        stubs (fetchable but no clickable PDF) sink to the tail —
        reorders only, row set (and :meth:`count_recent_refs`) unchanged.
        ``created=True`` orders by creation time instead of modification,
        with the ref id as a deterministic tie-break.
        ``updated_since`` keeps refs modified after the given instant.
        Empty ``kinds`` returns nothing; ``offset`` pages past the first
        window.
        """
        if not kinds or (ref_ids is not None and not ref_ids):
            return []
        clauses, params = self._recent_refs_where(
            kinds,
            tags=tags,
            has_pdf=has_pdf,
            has_chunks=has_chunks,
            has_schedule=has_schedule,
            has_external_id=has_external_id,
            no_oa=no_oa,
            parent_id=parent_id,
            unfiled_only=unfiled_only,
            ref_ids=ref_ids,
            deleted=deleted,
            viewer=viewer,
            updated_since=updated_since,
        )
        # Leading ORDER BY term for the "Stubs (to get)" download queue: rank
        # rows that carry a manual download link (DOI/arXiv → LibKey/arXiv PDF,
        # per item_view.ItemPresenter.links) ahead of the rest, so S2-only
        # stubs (fetchable by the OA worker but with no hand-clickable PDF)
        # sink below the openable ones instead of burying them under a fresh
        # S2-heavy import. Intentionally MANUAL_DOWNLOAD_ID_KINDS (doi/arxiv)
        # — NOT the full STUB_ID_KINDS whitelist — since only those two render a
        # download link. ri2 sub-alias so this coexists with the has_external_id
        # filter's ri. Empty (no reordering) unless the caller opts in. gr189161.
        dl_rank = (
            f"({fetchable_id_exists_sql('r', sub_alias='ri2', id_kinds=MANUAL_DOWNLOAD_ID_KINDS)}) DESC, "
            if downloadable_first
            else ""
        )
        if untried:
            params.append(limit)
            params.append(offset)
            with self.pool.connection() as conn:
                rows = conn.execute(
                    f"SELECT {_REFS_COLS_ALIASED} FROM refs r "
                    "LEFT JOIN ("
                    "  SELECT ref_id, MAX(ts) AS last_tried FROM ref_events "
                    "   WHERE source = 'manual:open' GROUP BY ref_id"
                    ") mt ON mt.ref_id = r.ref_id "
                    f"WHERE {' AND '.join(clauses)} "
                    f"ORDER BY {dl_rank}(mt.last_tried IS NULL) DESC, "
                    "mt.last_tried ASC, r.created_at DESC, r.ref_id DESC "
                    "LIMIT %s OFFSET %s",
                    params,
                ).fetchall()
            return [_row_to_ref(r) for r in rows]
        direction = "ASC" if oldest else "DESC"
        date_column = "created_at" if created else "updated_at"
        params.append(limit)
        params.append(offset)
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_REFS_COLS_ALIASED} FROM refs r "
                f"WHERE {' AND '.join(clauses)} "
                f"ORDER BY {dl_rank}r.{date_column} {direction}, r.ref_id {direction} "
                "LIMIT %s OFFSET %s",
                params,
            ).fetchall()
        return [_row_to_ref(r) for r in rows]

    def count_recent_refs(
        self,
        kinds: list[str],
        *,
        tags: list[str] | None = None,
        has_pdf: bool | None = None,
        has_chunks: bool | None = None,
        has_schedule: bool | None = None,
        has_external_id: bool | None = None,
        no_oa: bool | None = None,
        parent_id: int | None = None,
        unfiled_only: bool = False,
        ref_ids: list[int] | None = None,
        deleted: bool = False,
        updated_since: datetime | None = None,
        viewer: object = _ACTING_VIEWER,
    ) -> int:
        """Exact total for the ``/drive`` no-query browse — the "of N"
        denominator, via the same ``_recent_refs_where`` filter as
        :meth:`recent_refs` so count and page never diverge. Empty
        ``kinds`` or ``ref_ids`` counts zero."""
        if not kinds or (ref_ids is not None and not ref_ids):
            return 0
        clauses, params = self._recent_refs_where(
            kinds,
            tags=tags,
            has_pdf=has_pdf,
            has_chunks=has_chunks,
            has_schedule=has_schedule,
            has_external_id=has_external_id,
            no_oa=no_oa,
            parent_id=parent_id,
            unfiled_only=unfiled_only,
            ref_ids=ref_ids,
            deleted=deleted,
            viewer=viewer,
            updated_since=updated_since,
        )
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT count(*) FROM refs r WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()
        return int(row[0]) if row else 0

    def list_folders(self) -> list[tuple[int, str, int | None]]:
        """Every live folder as ``(ref_id, title, parent_id)`` — the raw
        edges for the ``/items`` folder-facet dropdown. ``/drive`` walks
        its own tree independently (a richer nested view with child
        counts); this is the flat edge list a simple picker needs."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id, title, parent_id FROM refs "
                "WHERE kind = 'folder' AND retired_at IS NULL AND "
                + secret_fence("refs", path="folders")
                + " ORDER BY lower(title)"
            ).fetchall()
        return [
            (int(r[0]), r[1] or "", int(r[2]) if r[2] is not None else None)
            for r in rows
        ]

    def paper_identifiers(self, ref_ids: list[int]) -> dict[int, str]:
        """Best external identifier per ref (DOI > arXiv > S2), for the
        UoL / Scholar lookup links on ``/items``. Returns a bare DOI,
        ``arxiv:<id>``, or ``s2:<hash>`` — the same shape ``stub_backlog``
        uses; refs with no external id are absent.
        """
        if not ref_ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT r.ref_id, COALESCE("
                " (SELECT min(id_value) FROM ref_identifiers"
                "   WHERE ref_id = r.ref_id AND id_kind = 'doi'),"
                " (SELECT 'arxiv:' || min(id_value) FROM ref_identifiers"
                "   WHERE ref_id = r.ref_id AND id_kind = 'arxiv'),"
                " (SELECT 's2:' || min(id_value) FROM ref_identifiers"
                "   WHERE ref_id = r.ref_id AND id_kind = 's2')"
                ") AS identifier "
                "FROM refs r WHERE r.ref_id = ANY(%s)",
                (list(ref_ids),),
            ).fetchall()
        return {int(rid): ident for rid, ident in rows if ident}

    def refs_with_body_chunks(self, ref_ids: list[int]) -> set[int]:
        """Which of ``ref_ids`` have at least one body chunk (``ord >= 0``).

        Batched presence probe for the ``/items`` list badges — an
        ingested corpus doc (chunks written) vs a stub still awaiting the
        pipeline. One query for the whole page (no N+1).
        """
        if not ref_ids:
            return set()
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT c.ref_id FROM chunks c "
                "WHERE c.ref_id = ANY(%s) AND c.ord >= 0",
                (list(ref_ids),),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def find_refs_by_title_similarity(
        self,
        *,
        kind: str | None = None,
        kinds: Iterable[str] | None = None,
        q: str,
        limit: int = 3,
        min_similarity: float = 0.6,
        exclude_ref_ids: list[int] | None = None,
    ) -> list[tuple[int, float]]:
        """Refs of ``kind`` whose *title* is trigram-similar to ``q``.
        Backs the search title-introducer: Postgres FTS strips a query
        like "attention is all you need" to ``'attent' & 'need'``, so the
        exact-title paper loses ``ts_rank`` to content-dense bodies
        mentioning those words — a trigram match on the raw title
        catches what the lexical leg drops. ``kinds`` scopes the match
        to a *set* of kinds in one query (the web cross-kind search's
        kind selection — gr537785); ``kind`` is the single-kind form.
        Returns ``(ref_id, similarity)`` above ``min_similarity``, best
        first; the high default bar means only a near-title query fires
        it."""
        clauses = [
            "r.retired_at IS NULL",
            "r.title IS NOT NULL",
        ]
        params: list[Any] = [q]  # q first: it feeds the SELECT sim
        if kinds is not None:
            clauses.append("r.kind = ANY(%s)")
            params.append(list(kinds))
        elif kind is not None:
            clauses.append("r.kind = %s")
            params.append(kind)
        if exclude_ref_ids:
            clauses.append("r.ref_id <> ALL(%s)")
            params.append(list(exclude_ref_ids))
        sql = (
            "SELECT t.ref_id, t.sim FROM ("
            "  SELECT r.ref_id AS ref_id, similarity("
            + _TITLE_PLAIN_SQL
            + ", %s) AS sim"
            "    FROM refs r"
            "   WHERE " + " AND ".join(clauses) + ""
            ") t WHERE t.sim >= %s ORDER BY t.sim DESC, t.ref_id ASC LIMIT %s"
        )
        params.extend([min_similarity, limit])
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [(int(r[0]), float(r[1])) for r in rows]

    def find_papers_by_title(
        self,
        *,
        kind: str,
        q: str,
        limit: int = 20,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
    ) -> list[int]:
        """Paper-level title lookup — ``search(kind='paper', title=…)``.
        Fuses two matchers so an exact/near-exact or partial title lands
        the paper's own *record*, not a body block that merely repeats
        the words: ``pg_trgm similarity(r.title, q) >= 0.3`` (whole raw
        title, immune to FTS stop-word stripping) OR
        ``to_tsvector('english', r.title) @@ websearch_to_tsquery``
        (partial title; both legs read the plain view — ``_TITLE_PLAIN_SQL``,
        gr515227). Papers with a body (:func:`has_body_sql` — text
        an agent can read, not merely a held PDF; gr453860) sort first,
        then by similarity. ``include_ref_ids`` is the inclusion cohort
        (``min_quartile``'s venue set, td609081): ``None`` is no
        restriction, an empty list restricts to zero refs — applied in
        SQL so paging stays honest. Returns ``ref_id`` in rank order."""
        clauses = [
            "r.retired_at IS NULL",
            # Defensive: a superseded ref is normally soft-deleted (caught
            # above), but exclude it explicitly so a retired duplicate can
            # never surface as a record row even if a merge skipped the
            # soft-delete.
            "NOT (r.meta ? 'superseded_by')",
            "r.kind = %s",
            "r.title IS NOT NULL",
            "(similarity(" + _TITLE_PLAIN_SQL + ", %s) >= 0.3 "
            "OR to_tsvector('english', " + _TITLE_PLAIN_SQL + ") @@ qq.qq)",
        ]
        # %s appear in SQL-text order: tsquery (FROM), kind (WHERE),
        # sim-in-WHERE, [exclude], [include], sim-in-ORDER-BY, limit.
        params: list[Any] = [q, kind, q]
        if exclude_ref_ids:
            clauses.append("r.ref_id <> ALL(%s)")
            params.append(list(exclude_ref_ids))
        if include_ref_ids is not None:
            clauses.append("r.ref_id = ANY(%s)")
            params.append(list(include_ref_ids))
        params.extend([q, limit])
        sql = (
            "SELECT r.ref_id "
            "FROM refs r, websearch_to_tsquery('english', %s) qq(qq) "
            f"WHERE {' AND '.join(clauses)} "
            f"ORDER BY {has_body_sql('r')} DESC, "
            "         similarity(" + _TITLE_PLAIN_SQL + ", %s) DESC, r.ref_id ASC "
            "LIMIT %s"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [int(r[0]) for r in rows]

    def find_papers_by_author(
        self,
        *,
        kind: str,
        q: str,
        limit: int = 20,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
    ) -> list[int]:
        """Paper-level author lookup — ``search(kind='paper', author=…)``.

        S1 (precis.utils.authors module docstring): matches the
        ``paper_authors`` table (source of truth) rather than the
        ``refs.authors`` jsonb S0 patched over as an interim fix. Three
        forms per author row: ``full_name`` (the generated "Given M.
        Family" column the migration's trigram index is built on; empty
        parts collapsed, so no double space when middle is ''), the reversed ``"family, given"`` form (a "Miller, T."
        query still hits a ``{given,family}`` row), and ``name_raw`` (the
        unsplit fallback for a ``{"name"}``-only / legacy row). A name
        matches by substring or ``pg_trgm`` fuzzy hit (threshold 0.35)
        against any of the three. ``lower(family) = lower(q)`` exact
        ranks a paper first within its body/no-body bucket, ahead of a
        merely-fuzzy hit; papers with a body (:func:`has_body_sql`, not
        merely a held PDF — gr453860) sort before the rest regardless.
        ``include_ref_ids`` is the inclusion cohort, same contract as
        :meth:`find_papers_by_title`. Returns ``ref_id`` in rank
        order."""
        fullname = "pa.full_name"
        rev = "concat_ws(', ', pa.family, pa.given)"
        clauses = [
            "r.retired_at IS NULL",
            # Defensive superseded-duplicate exclusion (see
            # find_papers_by_title).
            "NOT (r.meta ? 'superseded_by')",
            "r.kind = %s",
            (
                "(lower(pa.family) = lower(%s) "
                f"OR {fullname} ILIKE '%%' || %s || '%%' "
                f"OR similarity({fullname}, %s) >= 0.35 "
                f"OR {rev} ILIKE '%%' || %s || '%%' "
                f"OR similarity({rev}, %s) >= 0.35 "
                "OR pa.name_raw ILIKE '%%' || %s || '%%' "
                "OR similarity(pa.name_raw, %s) >= 0.35)"
            ),
        ]
        # %s order: sim-in-SELECT (exact-family, fullname, rev, name_raw),
        # kind, exact-family, ILIKE-fullname, sim-fullname, ILIKE-rev,
        # sim-rev, ILIKE-name_raw, sim-name_raw, [exclude], [include], limit.
        params: list[Any] = [q, q, q, q, kind, q, q, q, q, q, q, q]
        if exclude_ref_ids:
            clauses.append("r.ref_id <> ALL(%s)")
            params.append(list(exclude_ref_ids))
        if include_ref_ids is not None:
            clauses.append("r.ref_id = ANY(%s)")
            params.append(list(include_ref_ids))
        params.append(limit)
        sql = (
            "SELECT r.ref_id, "
            "bool_or(lower(pa.family) = lower(%s)) AS exact, "
            f"max(greatest(similarity({fullname}, %s), "
            f"similarity({rev}, %s), similarity(pa.name_raw, %s))) AS sim "
            "FROM refs r "
            "JOIN paper_authors pa ON pa.ref_id = r.ref_id "
            f"WHERE {' AND '.join(clauses)} "
            "GROUP BY r.ref_id "
            f"ORDER BY {has_body_sql('r')} DESC, exact DESC, "
            "         sim DESC, r.ref_id ASC "
            "LIMIT %s"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [int(r[0]) for r in rows]

    def find_papers_by_locator(self, *, volume: str, page: str) -> list[Ref]:
        """Return all live, visible papers sharing a volume and first page.

        The page may be a first page or an article number. Journal and year
        compatibility are checked by the caller across the full result set.
        """
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_REFS_COLS_ALIASED} FROM refs r "
                "WHERE r.retired_at IS NULL AND r.kind = 'paper' "
                "AND r.meta->>'volume' = %s "
                "AND lower(trim(split_part(replace(r.meta->>'pages', '–', '-'), '-', 1)))"
                " = lower(%s) AND " + secret_fence("r", path="citation_locator"),
                (volume, page),
            ).fetchall()
        return [_row_to_ref(row) for row in rows]

    def count_refs_lexical(
        self,
        *,
        q: str,
        kind: str | None = None,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
    ) -> int:
        """Count refs matching the lexical filter (no LIMIT). Companion
        to :meth:`search_refs_lexical` for the "N of K" pagination
        readout — same WHERE clause, so the two numbers can't drift.
        Tag-filter params are pre-validated by the handler layer
        (:meth:`Tag.parse_strict`) before reaching :func:`build_tag_filter`.
        v2: ``refs.title_tsv`` dropped; computes the tsv inline via
        ``to_tsvector('english', r.title)`` (slower, functionally
        identical; Phase 3 switches to ``chunks.tsv``)."""
        clauses = [
            "r.retired_at IS NULL",
            "(r.kind <> 'agentlog' OR r.meta->>'trace' IS DISTINCT FROM 'search')",
            secret_fence("r", path="list"),
            "to_tsvector('english', " + _TITLE_PLAIN_SQL + ") @@ qq.qq",
        ]
        params: list[Any] = [lexical_q(q)]
        if kind is not None:
            params.append(kind)
            clauses.append("r.kind = %s")
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        sql = (
            "SELECT count(*) FROM refs r, "
            "     websearch_to_tsquery('english', %s) qq(qq) "
            f"WHERE {' AND '.join(clauses)}"
        )
        with self.pool.connection() as conn:
            row = conn.execute(sql, params).fetchone()
        assert row is not None
        return int(row[0])

    def search_refs_lexical(
        self,
        *,
        q: str,
        kind: str | None = None,
        kinds: list[str] | None = None,
        tags: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
        prioritize: bool = False,
        retry_disjunction: bool = False,
        exclude_tags: list[str] | None = None,
        timeout_ms: int | None = None,
        fence: bool = False,
        include_speculative: bool = False,
    ) -> list[tuple[Ref, float]]:
        """Lexical search over ``refs.title``. Returns ``(ref, rank)``
        desc. Semantic+RRF fusion happens at the block level; this stays
        lexical-only.

        A **leg**, not a search: ``websearch_to_tsquery`` ANDs every
        stemmed term (one missing word returns nothing), no semantic
        recall by construction. Ref-level callers should go through
        :func:`precis.utils.ref_hybrid.fused_ref_hits`, which fuses this
        with a hybrid block leg + notation-canonicalized leg. Call
        directly only for the deterministic title-AND — it's the *only*
        signal for chunk-less kinds like ``todo``, so the fused path
        keeps rather than replaces it.

        ``kinds`` restricts to a kind set (``r.kind = ANY``) — the
        cross-kind-surface restriction the empty-search pointer uses.
        ``timeout_ms`` sets a SET LOCAL ``statement_timeout`` for the
        probe — the title tsvector is computed inline and indexed by
        ``refs_title_tsv_gin_idx`` (migration 0255, gr514956), but an
        unfenced call still fans out over every kind's titles; callers
        that only want a hint cap it here. ``fence`` applies the
        same speculative/wiki/refuted fences ``search_chunks`` applies
        by default (same lift rules via ``tags``/``include_speculative``
        opt-ins) so agentlog/email/conv/message-class content never
        leaks through the pointer. All three default off — legacy
        callers keep their unfiltered leg.

        v2: ``refs.title_tsv`` dropped; computes inline via
        ``to_tsvector('english', r.title)`` (Phase 3 switches to
        ``chunks.tsv``).
        """
        clauses = [
            "r.retired_at IS NULL",
            "(r.kind <> 'agentlog' OR r.meta->>'trace' IS DISTINCT FROM 'search')",
            secret_fence("r", path="list"),
            "to_tsvector('english', " + _TITLE_PLAIN_SQL + ") @@ qq.qq",
        ]
        params: list[Any] = [lexical_q(q)]
        if kind is not None:
            params.append(kind)
            clauses.append("r.kind = %s")
        if kinds is not None:
            params.append(list(kinds))
            clauses.append("r.kind = ANY(%s)")
        if include_ref_ids is not None:
            clauses.append("r.ref_id = ANY(%s)")
            params.append(include_ref_ids)
        if exclude_ref_ids:
            clauses.append("r.ref_id <> ALL(%s)")
            params.append(exclude_ref_ids)
        if fence:
            # Lazy import: RefsMixin can't see ``self.chunks`` (a Store
            # property), and a module-level import would cycle.
            from precis.store._chunks_ops import ChunkStore

            if ChunkStore._fence_speculative(tags, include_speculative):
                clauses.append(speculative_fence("r"))
            if ChunkStore._fence_wiki(tags, kind):
                clauses.append(wiki_fence("r"))
            if ChunkStore._fence_refuted(tags):
                clauses.append(refuted_fence("r"))
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        params.extend((limit, offset))
        priority_order = "COALESCE(r.prio, 5) ASC, " if prioritize else ""

        def search_sql(tsquery: str) -> str:
            return (
                f"SELECT {_REFS_COLS_ALIASED}, "
                f"ts_rank_cd(to_tsvector('english', {_TITLE_PLAIN_SQL}), qq.qq) AS rank "
                f"FROM refs r, {tsquery} qq(qq) "
                f"WHERE {' AND '.join(clauses)} "
                f"ORDER BY {priority_order}rank DESC, r.ref_id DESC LIMIT %s OFFSET %s"
            )

        with self.pool.connection() as conn:
            if timeout_ms is not None:
                # SET LOCAL (is_local=true): lasts for this implicit
                # transaction only, so the pool can't leak it.
                conn.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (str(max(int(timeout_ms), 1)),),
                )
            rows = conn.execute(
                search_sql("websearch_to_tsquery('english', %s)"), params
            ).fetchall()
            if retry_disjunction and not rows and offset == 0:
                from precis.store._chunks_ops import _OR_TSQUERY, _or_retry
                from precis.store.pool import apply_checkout_budget

                if _or_retry(q, None):
                    apply_checkout_budget(conn)
                    rows = conn.execute(
                        search_sql(f"(SELECT {_OR_TSQUERY})"), [q, *params[1:]]
                    ).fetchall()
        # rows are tuples in column order; rank is the trailing column
        # added after the ref projection. Use the named constant so this
        # tracks ``_REFS_COLS_LEN`` automatically as ref columns evolve.
        result: list[tuple[Ref, float]] = []
        for r in rows:
            ref = _row_to_ref(r[:_REFS_COLS_LEN])
            result.append((ref, float(r[_REFS_COLS_LEN])))
        return result

    def count_refs(
        self,
        *,
        kind: str | None = None,
        provider: str | None = None,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        created_before: datetime | None = None,
        created_after: datetime | None = None,
        closed_after: datetime | None = None,
        closed_before: datetime | None = None,
        closed_values: Iterable[str] | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
    ) -> int:
        """Count active (not soft-deleted) refs, optionally filtered.

        Used by list views that paginate — they need the page total
        and the corpus total to render '50 of N' style headers without
        a second pass through ``list_refs(limit=very-large)``.

        ``tags=`` accepts the same canonical tag-string list as
        :meth:`list_refs`; runtime callers must validate via
        :meth:`Tag.parse_strict` before this point. ``created_before=``
        keeps refs created strictly before that instant (the gripe open
        view's "older than 3d" count). ``closed_*`` is the
        :meth:`list_refs` closure-clock filter (gr592737).
        """
        clauses = [
            "r.retired_at IS NULL",
            "(r.kind <> 'agentlog' OR r.meta->>'trace' IS DISTINCT FROM 'search')",
            secret_fence("r", path="list"),
        ]
        params: list[Any] = []
        if kind is not None:
            params.append(kind)
            clauses.append("r.kind = %s")
        if provider is not None:
            params.append(provider)
            clauses.append("r.provider = %s")
        if created_before is not None:
            params.append(created_before)
            clauses.append("r.created_at < %s")
        if created_after is not None:
            params.append(created_after)
            clauses.append("r.created_at >= %s")
        if id_min is not None:
            params.append(id_min)
            clauses.append("r.ref_id >= %s")
        if id_max is not None:
            params.append(id_max)
            clauses.append("r.ref_id <= %s")
        if include_ref_ids is not None:
            params.append(list(include_ref_ids))
            clauses.append("r.ref_id = ANY(%s)")
        if exclude_ref_ids:
            params.append(list(exclude_ref_ids))
            clauses.append("NOT (r.ref_id = ANY(%s))")
        if year_from is not None:
            params.append(year_from)
            clauses.append("r.year >= %s")
        if year_to is not None:
            params.append(year_to)
            clauses.append("r.year <= %s")
        closed_clauses, closed_params = _closed_window_clauses(
            closed_after, closed_before, closed_values
        )
        clauses.extend(closed_clauses)
        params.extend(closed_params)
        tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
        if tag_frag:
            clauses.append(tag_frag)
            params.extend(tag_params)
        for tag in exclude_tags or []:
            excluded_frag, excluded_params = build_tag_filter([tag], ref_alias="r")
            clauses.append(f"NOT ({excluded_frag})")
            params.extend(excluded_params)
        sql = "SELECT count(*) FROM refs r WHERE " + " AND ".join(clauses)
        with self.pool.connection() as conn:
            row = conn.execute(sql, params).fetchone()
        assert row is not None
        return int(row[0])

    def count_refs_facets(
        self,
        *,
        kind: str,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        q: str | None = None,
        q_in_chunks: bool = False,
        q_card_kinds: tuple[str, ...] | None = None,
        link_ref_id: int | None = None,
        linked_from_kind: str | None = None,
        linked_from_tags: list[str] | None = None,
        lacks_kind: str | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
        facets: list[tuple[str, str]] | None = None,
        aggs: list[tuple[str, str]] | None = None,
        group_limit: int = 200,
        since: Any = None,
        until: Any = None,
        closed_after: Any = None,
        closed_before: Any = None,
        closed_values: Iterable[str] | None = None,
        meta_eq: tuple[str, str] | None = None,
        has_body: bool | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        unread: bool | None = None,
        ingested_after: Any = None,
        ingested_before: Any = None,
    ) -> tuple[int, list[tuple[tuple[str | None, ...], int, FacetSpan]]]:
        """Filtered ``COUNT(*)`` + optional ``GROUP BY`` over one kind.

        Backs ``search(kind=K, view='count')`` (gr472990): the "how many"
        and "by what" questions agents used to run through
        ``scripts/prod-psql``. The WHERE clause mirrors the listing/search
        paths so the totals match their "N of K" headers: ``retired_at``
        liveness, ``tags=`` (AND semantics via
        :func:`build_tag_filter`), ``exclude_tags=`` (browse-terminal
        hides), ``q=`` (title tsv — or a live-chunk ``EXISTS`` when the
        kind searches body chunks, ``q_in_chunks=True``), ``link_ref_id``
        (either-direction edge to one ref), and the dispatch-resolved
        ``include_ref_ids``/``exclude_ref_ids`` channels (``under=``,
        ``folder=``, ``uncited=``/``cited=``/``hubbed=`` all arrive as
        these).

        ``since``/``until`` bound ``r.created_at`` — the same date axis
        the cross-kind source-search primitive uses (mcp-introspection
        gap closures 2026-10-14): "jobs in the last 24h" means minted in
        that window. Both are tz-aware datetimes (parsed at the handler
        boundary); ``until`` is exclusive. ``closed_after``/
        ``closed_before`` bound the *closure* clock instead — the
        set-time of the ref's newest live ``STATUS`` tag in
        ``closed_values`` (gr592737: "gripes closed between A and B").

        ``facets`` is a list of ``(facet_kind, key)`` pairs from the
        handler's ``group_by=`` parse:

        * ``("meta", key)`` — group by ``r.meta ->> key``;
        * ``("axis", NS)`` — group by the ref's tag label in the closed
          namespace ``NS`` (rendered canonically ``NS:value``; ``FLAG``
          renders its bare value);
        * ``("open_axis", prefix)`` — group by each ``prefix:*`` open
          tag the ref carries (a ref with two ``area:`` tags counts in
          both groups);
        * ``("fulltext", _)`` — group by the ref's body state
          (``'full-text'`` / ``'thin-text'`` / ``'card-only'`` /
          ``'stub'``, the :func:`body_state_sql` vocabulary;
          gr518168, gr608581);
        * ``("touched", _)`` — group by the ref's last-touched recency
          bucket (``<=7d`` / ``<=30d`` / ``>30d`` on
          ``GREATEST(last_viewed_at, last_recalled_at, updated_at)``,
          gr538072).

        Tag facets LEFT-JOIN so refs with no tag in the axis still count
        under a NULL label (rendered ``(untagged)``). Returns ``(total,
        groups)`` — ``total`` is the filtered ref count, ``groups`` the
        ``(value tuple, count, FacetSpan)`` rows ordered by count desc
        then label, capped at ``group_limit`` (``COUNT(DISTINCT ref_id)``
        per group: a ref carrying several tags in one open axis lands in
        each). The span is each group's min/max ``ref_id`` + ``created_at``
        — the newest/oldest member handles a count alone can't name.
        """
        clauses, params = filtered_ref_clauses(
            kind=kind,
            tags=tags,
            exclude_tags=exclude_tags,
            q=q,
            q_in_chunks=q_in_chunks,
            q_card_kinds=q_card_kinds,
            link_ref_id=link_ref_id,
            linked_from_kind=linked_from_kind,
            linked_from_tags=linked_from_tags,
            lacks_kind=lacks_kind,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            since=since,
            until=until,
            closed_after=closed_after,
            closed_before=closed_before,
            closed_values=closed_values,
            meta_eq=meta_eq,
            has_body=has_body,
            year_from=year_from,
            year_to=year_to,
            id_min=id_min,
            id_max=id_max,
            unread=unread,
            ingested_after=ingested_after,
            ingested_before=ingested_before,
        )
        clauses.append(
            "(r.kind <> 'agentlog' OR r.meta->>'trace' IS DISTINCT FROM 'search')"
        )
        clauses.append(secret_fence("r", path="facets"))
        where = " AND ".join(clauses)

        select_exprs: list[str] = []
        select_params: list[Any] = []
        joins: list[str] = []
        join_params: list[Any] = []
        for i, (ftype, key) in enumerate(facets or []):
            alias = f"_f{i}"
            if ftype == "meta":
                select_exprs.append("r.meta ->> %s")
                select_params.append(key)
                continue
            if ftype == "fulltext":
                # 'full-text' | 'thin-text' | 'card-only' | 'stub' —
                # the paper_fetch_status vocabulary (gr518168,
                # gr608581).
                select_exprs.append(body_state_sql("r"))
                continue
            if ftype == "touched":
                # Recency buckets on the index's "last touched" clock —
                # GREATEST(last_viewed_at, last_recalled_at, updated_at)
                # (precis.utils.memory_hubs.recency_stamps), split
                # <=7d / <=30d / older (gr538072). No join: the bucket
                # derives from the ref row itself.
                select_exprs.append(
                    "CASE WHEN GREATEST(r.last_viewed_at, r.last_recalled_at, "
                    "r.updated_at) >= now() - interval '7 days' THEN '<=7d' "
                    "WHEN GREATEST(r.last_viewed_at, r.last_recalled_at, "
                    "r.updated_at) >= now() - interval '30 days' THEN '<=30d' "
                    "ELSE '>30d' END"
                )
                continue
            if ftype == "axis":
                label = (
                    "CASE WHEN t.namespace = 'FLAG' THEN t.value "
                    "ELSE t.namespace || ':' || t.value END"
                )
                cond = "t.namespace = %s"
                join_params.append(key)
            else:  # open_axis: open tags are stored with the full
                # 'prefix:value' string as the OPEN-namespace value.
                label = "t.value"
                cond = "t.namespace = 'OPEN' AND t.value LIKE %s ESCAPE '\\'"
                join_params.append(_like_escape(key) + ":%")
            joins.append(
                f"LEFT JOIN (SELECT rt.ref_id, {label} AS label "
                "FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
                f"WHERE {cond} "
                "AND (rt.expires_at IS NULL OR rt.expires_at > now())"
                f") {alias} ON {alias}.ref_id = r.ref_id"
            )
            select_exprs.append(f"{alias}.label")

        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT count(*) FROM refs r WHERE {where}", params
            ).fetchone()
            assert row is not None
            total = int(row[0])
            groups: list[tuple[tuple[str | None, ...], int, FacetSpan]] = []
            if select_exprs:
                n = len(select_exprs)
                ordinals = ", ".join(str(i + 1) for i in range(n))
                sql = (
                    f"SELECT {', '.join(select_exprs)}, "
                    "COUNT(DISTINCT r.ref_id), "
                    "min(r.ref_id), max(r.ref_id), "
                    "min(r.created_at), max(r.created_at) "
                    f"FROM refs r {' '.join(joins)} WHERE {where} "
                    f"GROUP BY {ordinals} "
                    f"ORDER BY {n + 1} DESC, {ordinals} LIMIT %s"
                )
                if aggs:
                    # A tag join can repeat a ref within one group. Deduplicate
                    # group membership before aggregating, preserving equal
                    # numeric values from different refs.
                    facet_cols = [f"facet_{i}" for i in range(n)]
                    projected = [
                        f"{expr} AS {col}"
                        for expr, col in zip(select_exprs, facet_cols, strict=True)
                    ]
                    aggregates: list[str] = []
                    for i, (fn, path) in enumerate(aggs):
                        col = f"value_{i}"
                        projected.append(
                            "CASE WHEN jsonb_typeof(r.meta #> %s::text[]) = 'number' "
                            f"THEN (r.meta #>> %s::text[])::float END AS {col}"
                        )
                        keys = path.split(".")
                        select_params.extend((keys, keys))
                        sql_fn = {
                            "avg": "AVG",
                            "sum": "SUM",
                            "min": "MIN",
                            "max": "MAX",
                        }[fn]
                        aggregates.extend((f"{sql_fn}({col})", f"COUNT({col})"))
                    sql = (
                        f"SELECT {', '.join(facet_cols)}, COUNT(*), "
                        "min(ref_id), max(ref_id), min(created_at), max(created_at), "
                        f"{', '.join(aggregates)} FROM ("
                        f"SELECT DISTINCT {', '.join(projected)}, r.ref_id, r.created_at "
                        f"FROM refs r {' '.join(joins)} WHERE {where}"
                        f") members GROUP BY {ordinals} "
                        f"ORDER BY {n + 1} DESC, {ordinals} LIMIT %s"
                    )
                # Bind order follows textual %s order: SELECT exprs,
                # JOIN subqueries, WHERE clauses, then the LIMIT.
                rows = conn.execute(
                    sql, [*select_params, *join_params, *params, group_limit]
                ).fetchall()
                groups = [
                    (
                        tuple(r[:n]),
                        int(r[n]),
                        FacetSpan(
                            int(r[n + 1]),
                            int(r[n + 2]),
                            r[n + 3],
                            r[n + 4],
                            tuple(
                                (r[i], int(r[i + 1])) for i in range(n + 5, len(r), 2)
                            ),
                        ),
                    )
                    for r in rows
                ]
        return total, groups

    def count_body_chunks(
        self,
        *,
        kind: str,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        q: str | None = None,
        q_in_chunks: bool = False,
        q_card_kinds: tuple[str, ...] | None = None,
        link_ref_id: int | None = None,
        linked_from_kind: str | None = None,
        linked_from_tags: list[str] | None = None,
        lacks_kind: str | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
        since: Any = None,
        until: Any = None,
        meta_eq: tuple[str, str] | None = None,
        has_body: bool | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        unread: bool | None = None,
        ingested_after: Any = None,
        ingested_before: Any = None,
    ) -> int:
        """Live body-chunk (passage) count over the same filtered ref set
        :meth:`count_refs_facets` describes — the "passages" figure a
        ``view='count'`` full-text facet can't express (gr518168: "how
        many full-text papers AND passages"). Body here means
        ``ord >= 0 AND chunk_kind <> 'references'`` — bibliography chunks
        are not passages, matching the ``'full-text'`` bucket of
        :func:`body_state_sql`.
        """
        clauses, params = filtered_ref_clauses(
            kind=kind,
            tags=tags,
            exclude_tags=exclude_tags,
            q=q,
            q_in_chunks=q_in_chunks,
            q_card_kinds=q_card_kinds,
            link_ref_id=link_ref_id,
            linked_from_kind=linked_from_kind,
            linked_from_tags=linked_from_tags,
            lacks_kind=lacks_kind,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            since=since,
            until=until,
            meta_eq=meta_eq,
            has_body=has_body,
            year_from=year_from,
            year_to=year_to,
            id_min=id_min,
            id_max=id_max,
            unread=unread,
            ingested_after=ingested_after,
            ingested_before=ingested_before,
        )
        clauses.extend(
            [
                "bc.retired_at IS NULL",
                "bc.ord >= 0",
                "bc.chunk_kind <> 'references'",
            ]
        )
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT count(*) FROM refs r "
                "JOIN chunks bc ON bc.ref_id = r.ref_id "
                f"WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()
        assert row is not None
        return int(row[0])


def filtered_ref_clauses(
    *,
    kind: str,
    tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    q: str | None = None,
    q_in_chunks: bool = False,
    q_card_kinds: tuple[str, ...] | None = None,
    link_ref_id: int | None = None,
    linked_from_kind: str | None = None,
    linked_from_tags: list[str] | None = None,
    lacks_kind: str | None = None,
    include_ref_ids: list[int] | None = None,
    exclude_ref_ids: list[int] | None = None,
    since: Any = None,
    until: Any = None,
    closed_after: Any = None,
    closed_before: Any = None,
    closed_values: Iterable[str] | None = None,
    meta_eq: tuple[str, str] | None = None,
    has_body: bool | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    id_min: int | None = None,
    id_max: int | None = None,
    unread: bool | None = None,
    ingested_after: Any = None,
    ingested_before: Any = None,
) -> tuple[list[str], list[Any]]:
    """The ``WHERE`` clause list (+ ordered params) shared by the
    ``view='count'`` SQL and any per-kind drill into the *same* filtered
    set — extracted when the job handler's count-view error-heads trailer
    needed to intersect exactly the set the count described
    (mcp-introspection gap closures 2026-10-14). Aliases table ``r`` =
    ``refs``; callers append their own clauses after these.

    ``meta_eq`` is a scalar ``meta ->> key = value`` equality filter
    (gr502653: job's ``meta.job_type``).

    The kind-level link filters (gr538073): ``linked_from_kind`` keeps
    refs with an inbound edge — any relation — from a live ref of that
    kind, and ``linked_from_tags`` narrows those *source* refs (never
    ``r``). ``lacks_kind`` keeps refs with no live edge to or from a ref
    of that kind — written as two single-index ``NOT EXISTS`` probes
    (``links_src_ref_idx`` / ``links_dst_ref_idx``) so the planner never
    folds the OR into a scan of ``links``.

    The read-state cohort (gr653528): ``unread=True`` keeps refs with no
    visible ``read-paper:`` note (:func:`read_note_sql`), ``False`` keeps
    the ones carrying it; ``ingested_after``/``ingested_before`` bound
    the landing stamp (:func:`ingested_at_sql` — first body chunk, or
    ``refs.created_at`` for card-only), unlike ``since``/``until`` which
    bound ref creation. Both are tz-aware datetimes parsed at the
    handler boundary; ``ingested_before`` is exclusive.

    ``closed_after``/``closed_before``/``closed_values`` are the
    closure-clock filter (gr592737) — same semantics as
    :meth:`RefsMixin.list_refs`.
    """
    clauses = ["r.retired_at IS NULL", "r.kind = %s"]
    params: list[Any] = [kind]
    if q is not None and q.strip():
        if q_in_chunks:
            from precis.store._chunks_ops import _ord_card_clause

            clauses.append(
                "EXISTS (SELECT 1 FROM chunks c WHERE c.ref_id = r.ref_id "
                "AND c.retired_at IS NULL "
                f"AND {_ord_card_clause(q_card_kinds)} "
                "AND c.tsv @@ websearch_to_tsquery('english', %s) AND "
                + " AND ".join(_chunk_noise_clauses(text_alias="c.text"))
                + ")"
            )
        else:
            clauses.append(
                "to_tsvector('english', "
                + _TITLE_PLAIN_SQL
                + ") @@ websearch_to_tsquery('english', %s)"
            )
        params.append(q)
    tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
    if tag_frag:
        clauses.append(tag_frag)
        params.extend(tag_params)
    for tag in exclude_tags or []:
        excluded_frag, excluded_params = build_tag_filter([tag], ref_alias="r")
        clauses.append(f"NOT ({excluded_frag})")
        params.extend(excluded_params)
    if link_ref_id is not None:
        # Mirrors _links_ops._linked_refs_where(direction='both').
        clauses.append(
            "EXISTS (SELECT 1 FROM links l WHERE "
            "(l.src_ref_id = %s AND l.dst_ref_id = r.ref_id) "
            "OR (l.dst_ref_id = %s AND l.src_ref_id = r.ref_id))"
        )
        params.extend([link_ref_id, link_ref_id])
    if linked_from_kind is not None:
        params.append(linked_from_kind)
        src_clauses = ["s.retired_at IS NULL", "s.kind = %s"]
        src_tag_frag, src_tag_params = build_tag_filter(linked_from_tags, ref_alias="s")
        if src_tag_frag:
            src_clauses.append(src_tag_frag)
            params.extend(src_tag_params)
        clauses.append(
            "EXISTS (SELECT 1 FROM links l "
            "JOIN refs s ON s.ref_id = l.src_ref_id "
            "WHERE l.dst_ref_id = r.ref_id AND " + " AND ".join(src_clauses) + ")"
        )
    if lacks_kind is not None:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM links l "
            "JOIN refs s ON s.ref_id = l.src_ref_id "
            "AND s.retired_at IS NULL AND s.kind = %s "
            "WHERE l.dst_ref_id = r.ref_id)"
        )
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM links l "
            "JOIN refs d ON d.ref_id = l.dst_ref_id "
            "AND d.retired_at IS NULL AND d.kind = %s "
            "WHERE l.src_ref_id = r.ref_id)"
        )
        params.extend([lacks_kind, lacks_kind])
    if include_ref_ids is not None:
        clauses.append("r.ref_id = ANY(%s)")
        params.append(list(include_ref_ids))
    if exclude_ref_ids:
        clauses.append("NOT (r.ref_id = ANY(%s))")
        params.append(list(exclude_ref_ids))
    if since is not None:
        clauses.append("r.created_at >= %s")
        params.append(since)
    if until is not None:
        clauses.append("r.created_at < %s")
        params.append(until)
    if meta_eq is not None:
        clauses.append("r.meta ->> %s = %s")
        params.extend(meta_eq)
    if has_body is not None:
        # Same predicate the chunk-search ``has_body=`` filters use
        # (paper's ``args={'has_fulltext': …}``, gr605583).
        frag = has_body_sql("r")
        clauses.append(frag if has_body else f"NOT {frag}")
    if year_from is not None:
        clauses.append("r.year >= %s")
        params.append(int(year_from))
    if year_to is not None:
        clauses.append("r.year <= %s")
        params.append(int(year_to))
    if id_min is not None:
        clauses.append("r.ref_id >= %s")
        params.append(id_min)
    if id_max is not None:
        clauses.append("r.ref_id <= %s")
        params.append(id_max)
    if unread is not None:
        frag = read_note_sql("r")
        clauses.append(f"NOT {frag}" if unread else frag)
    if ingested_after is not None:
        clauses.append(f"{ingested_at_sql('r')} >= %s")
        params.append(ingested_after)
    if ingested_before is not None:
        clauses.append(f"{ingested_at_sql('r')} < %s")
        params.append(ingested_before)
    closed_clauses, closed_params = _closed_window_clauses(
        closed_after, closed_before, closed_values
    )
    clauses.extend(closed_clauses)
    params.extend(closed_params)
    return clauses, params


def _like_escape(s: str) -> str:
    """Escape ``LIKE`` metacharacters in a literal bound under ``ESCAPE '\\'``."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _stub_state_summary(
    last_event: str | None, last_ts: Any, payload: dict[str, Any] | None = None
) -> str:
    """One-line state per stub for operator / agent triage.

    Shared by :meth:`RefsMixin.stub_backlog` so the CLI
    (``precis stubs``) and the MCP ``search(view='stubs')`` render the
    same human-readable status string.

    ``payload`` is the latest ``fetcher:%`` event's payload — used to
    fold the concrete *why* into the failure line (e.g. ``mdpi.com
    403``) so the operator can tell an anti-bot block apart from a real
    "no OA anywhere" without opening the event log.
    """
    if last_event is None:
        return "awaiting fetch (never tried)"
    if last_event == "fetch_ok":
        # File on disk, watcher hasn't ingested yet; the row leaves the
        # backlog as soon as precis_add runs. Flag the in-between state.
        return "PDF downloaded; awaiting watcher ingest"
    if last_event == "no_oa_version":
        return "no OA version available"
    if last_event in ("fetch_failed", "api_error"):
        reason = _fetch_failure_reason(payload)
        detail = f": {reason}" if reason else ""
        return f"fetch failed{detail} — will retry in 24h"
    if last_event == "rate_limited":
        return "rate-limited — backed off"
    if last_event == "invalid_identifier":
        return "identifier rejected — operator review"
    return last_event


# Matches the tail of httpx's raise_for_status message,
# ``Client error '403 Forbidden' for url '...'`` / ``Server error
# '500 ...'`` — the leading status code is what an operator wants.
_HTTP_STATUS_RE = re.compile(r"(?:Client|Server) error '(\d{3})")


def _fetch_failure_reason(payload: dict[str, Any] | None) -> str:
    """Concise ``host code`` (or a short error) from a fetcher payload.

    Turns a ``fetch_failed`` / ``api_error`` payload into a compact
    reason for the one-line stub state — e.g. a 403 on an MDPI PDF URL
    renders ``mdpi.com 403``. Falls back to the bare HTTP status, then a
    truncated error string, then ``""`` (caller drops the ``:`` detail).

    The host comes from the attempted ``url`` / first ``urls`` entry and
    is stripped of a leading ``www.``; the status from the httpx error
    message. Both are best-effort — a payload without either yields a
    short snippet rather than raising.
    """
    if not payload:
        return ""
    error = str(payload.get("error") or "")

    code = ""
    m = _HTTP_STATUS_RE.search(error)
    if m:
        code = m.group(1)
    elif payload.get("status") is not None:  # api_error carries a raw status
        code = str(payload["status"])

    url = payload.get("url")
    if not url:
        urls = payload.get("urls")
        if isinstance(urls, list) and urls:
            url = urls[0]
    host = ""
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        from urllib.parse import urlsplit

        host = urlsplit(url).netloc.removeprefix("www.")

    if host and code:
        return f"{host} {code}"
    if code:
        return f"HTTP {code}"
    if host:
        return host
    # No structured host/code (e.g. a non-HTTP URL or a transport error)
    # — a short slice of the raw error still beats a bare "fetch failed".
    return error[:60].strip()


__all__ = ["RefsMixin"]
