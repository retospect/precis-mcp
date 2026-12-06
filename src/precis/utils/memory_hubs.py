"""Memory hub graph: ``section:index`` hubs, ``part-of`` membership, ``qualifies``.

A *hub* is a memory tagged ``section:index``. Every other memory carries one
``part-of`` edge to its subject hub (``part-of``/``contains`` is one relation
pair, stored in either orientation) and a type tag ``section:<type>``; a
gotcha links to a thread it applies to with ``qualifies`` (the thread reads
``qualified-by``). The batch readers here feed the memory export manifest
(``precis.cli.memory``); :func:`link_hints` feeds the write-path hints of
``put`` / ``edit`` on a memory and :func:`sub_hub_hints` the narrower
``link`` ack (``precis.handlers.memory``).
Summaries past the eye's child cap need the hub tag, not pruned membership.
:func:`refuse_unregistered_sections` closes the ``section:`` axis per space
on ``put`` / ``tag`` / ``edit``: the allowed set is what the space's root hub
names. Edits check the stored tags because they change prose and metadata,
while the tag verb can still remove an invalid legacy value.

The placement, hub-less and thread-prefix hints read a :class:`MemoryDraft`
(title, body, hook, tags, ``part-of`` parents), not the ref row, so
``put(dry_run=True)`` previews the same ``Next:`` block before any row
exists (gr548271): a duplicate caught after the write had to be deleted.
"""

from __future__ import annotations

import difflib
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from precis.errors import BadInput
from precis.mcpd.verbcall import render_verb
from precis.store.types import Tag
from precis.todo import TERMINAL_TODO_STATUSES
from precis.utils.eye_render import (
    _HUB_TAG,
    _NEIGHBOR_GROUP_CAP,
    _VERBATIM_CAP,
    RECALL_MAX_DISTANCE,
    _hub_ids,
)
from precis.utils.memory_threads import THREADS_TAG

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from precis.store import Store

#: The type tags a memory node carries besides ``section:index``.
SECTION_TYPES = ("threads", "runbooks", "gotchas", "workflow", "reference")

_HINT_HUBS = 2
_HINT_GOTCHAS = 5
_QUERY_BODY_CHARS = 300

#: The handle a dry-run preview prints for the memory a ``put`` would
#: create — no id exists until the row does.
NEW_MEMORY = "<new>"


@dataclass(frozen=True)
class MemoryDraft:
    """What the write-path hints read off a memory, before or after it exists.

    ``tags`` uses the :func:`_tag_values` shape (``SPACE:x`` for a space, the
    bare value otherwise); ``parents`` are the ``part-of`` targets a draft's
    ``put(link=..., rel='part-of')`` would add (a written ref reads its own).
    """

    title: str
    body: str
    hook: str | None
    tags: frozenset[str]
    parents: tuple[int, ...] = ()


def parents_of(store: Store, ref_ids: list[int]) -> dict[int, list[int]]:
    """``{ref id: [live part-of parents]}`` — direct parents only, either
    stored orientation (``part-of`` member→parent, ``contains`` parent→member).
    Refs with no parent are absent."""
    if not ref_ids:
        return {}
    ids = list(ref_ids)
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT l.src_ref_id, l.dst_ref_id, l.relation FROM links l "
            "WHERE (l.relation = 'part-of' AND l.src_ref_id = ANY(%s)) "
            "   OR (l.relation = 'contains' AND l.dst_ref_id = ANY(%s))",
            (ids, ids),
        ).fetchall()
        pairs = [
            (int(s), int(d)) if rel == "part-of" else (int(d), int(s))
            for s, d, rel in rows
        ]
        if not pairs:
            return {}
        live = {
            int(r[0])
            for r in conn.execute(
                "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) AND retired_at IS NULL",
                (sorted({p for _m, p in pairs}),),
            ).fetchall()
        }
    out: dict[int, list[int]] = {}
    for member, parent in pairs:
        if parent in live and parent != member and parent not in out.get(member, []):
            out.setdefault(member, []).append(parent)
    return out


_MAX_DEPTH = 8


def hubs_of(store: Store, ref_ids: list[int]) -> dict[int, list[int]]:
    """``{ref id: [nearest live section:index ancestors]}`` along the
    ``part-of`` chain: a node's parent hub, else (a detail node under a
    summary node) the hub its parent reaches. Refs whose chain never reaches
    a hub are absent. The chain is acyclic by relation constraint; a depth cap
    and a seen-set guard it anyway."""
    out: dict[int, list[int]] = {}
    frontier: dict[int, set[int]] = {r: {r} for r in ref_ids}
    seen: dict[int, set[int]] = {r: {r} for r in ref_ids}
    for _ in range(_MAX_DEPTH):
        nodes = sorted({n for ns in frontier.values() for n in ns})
        if not nodes:
            break
        parents = parents_of(store, nodes)
        hubs = _live_hubs(store, {p for ps in parents.values() for p in ps})
        for origin, ns in list(frontier.items()):
            nxt: set[int] = set()
            for n in ns:
                for p in parents.get(n, []):
                    if p in hubs:
                        if p not in out.setdefault(origin, []):
                            out[origin].append(p)
                    elif p not in seen[origin]:
                        seen[origin].add(p)
                        nxt.add(p)
            frontier[origin] = set() if origin in out else nxt
    return out


def recency_stamps(store: Store, ref_ids: list[int]) -> dict[int, Any]:
    """``{ref id: GREATEST(last_viewed_at, last_recalled_at, updated_at)}`` —
    NULLs ignored (``updated_at`` is never NULL, so every live ref is present)."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, GREATEST(last_viewed_at, last_recalled_at, updated_at) "
            "FROM refs WHERE ref_id = ANY(%s)",
            (list(ref_ids),),
        ).fetchall()
    return {int(r[0]): r[1] for r in rows}


#: Days a member may go untouched and still head its hub — the ACTIVE band's
#: time arm. ``scripts/memory-lint --bands`` uses the same ``< 7`` day window.
BAND_ACTIVE_DAYS = 7

#: Open-work words keeping a ``section:threads`` member ACTIVE however old it
#: is — the same alternatives ``scripts/memory-lint``'s ``open_re`` greps an
#: exported node file with (that file is ``# <title>`` + body, so this scans
#: title + body too). Open work is threads-scoped on purpose: a runbook or
#: gotcha legitimately cites "pending"/"deferred" as durable knowledge.
_OPEN_WORK_RE = re.compile(
    r"unshipped|not deployed|not shipped|deferred|remain|residual|pending"
    r"|blocked|dark|next|todo|wip|design-only|proposal|roadmap|backlog",
    re.IGNORECASE,
)


def band_order(
    store: Store,
    ref_ids: list[int],
    *,
    tags: Mapping[int, Iterable[str]] | None = None,
    stamps: Mapping[int, Any] | None = None,
    now: datetime | None = None,
) -> list[int]:
    """``ref_ids`` in band order: ACTIVE members first, then the rest —
    recency (viewed/recalled/updated, newest first) inside each group.

    The server-side half of the band placement
    (`me692173` S2): a hub's members
    render ACTIVE, SETTLED, SPENT. SPENT — every cited sha already in
    ``main`` — needs a git checkout no server has, so SETTLED and SPENT
    render as one tail group; ``scripts/memory-lint --bands`` keeps the
    three-band split.

    ACTIVE = touched within :data:`BAND_ACTIVE_DAYS`, or a
    ``section:threads`` member whose title+body carries an open-work word
    (:data:`_OPEN_WORK_RE`). Fail-soft like the recency read it replaces:
    a store fault returns the input order (stamps unreadable) or the plain
    recency order (band read failed). ``tags`` is the caller's
    ``{id: tag values}`` map when it has one (``ref_tags_bulk`` otherwise,
    fetched for stale members only)."""
    ids = [int(i) for i in ref_ids]
    if len(ids) < 2:
        return ids
    if stamps is None:
        try:
            stamps = recency_stamps(store, ids)
        except Exception:
            log.debug("band order recency read failed", exc_info=True)
            return ids
    oldest = datetime.min.replace(tzinfo=UTC)
    ordered = sorted(ids, key=lambda i: stamps.get(i) or oldest, reverse=True)
    try:
        active = _band_active(store, ordered, tags=tags, stamps=stamps, now=now)
    except Exception:
        log.debug("band order band read failed", exc_info=True)
        return ordered
    return [i for i in ordered if i in active] + [i for i in ordered if i not in active]


#: Recency prior on memory recall (gr548265, ``utils/memory_fusion``): the
#: fused score is multiplied by the node's band factor — ACTIVE (see
#: :func:`band_order`), SETTLED, or untouched past :data:`BAND_OLD_DAYS`.
BAND_FACTOR_ACTIVE = 1.15
BAND_FACTOR_SETTLED = 1.0
BAND_FACTOR_OLD = 0.9
BAND_OLD_DAYS = 60


def band_factors(
    store: Store, ref_ids: list[int], *, now: datetime | None = None
) -> dict[int, float]:
    """``{ref id: recency factor}`` from the node's band (the
    :func:`band_order` ACTIVE test; untouched past :data:`BAND_OLD_DAYS` =
    :data:`BAND_FACTOR_OLD`; else :data:`BAND_FACTOR_SETTLED`). Fail-soft:
    a store fault returns ``{}`` (every factor 1.0)."""
    ids = [int(i) for i in ref_ids]
    if not ids:
        return {}
    try:
        stamps = recency_stamps(store, ids)
        active = _band_active(store, ids, tags=None, stamps=stamps, now=now)
    except Exception:
        log.debug("band factor read failed", exc_info=True)
        return {}
    old_cut = (now or datetime.now(UTC)) - timedelta(days=BAND_OLD_DAYS)
    oldest = datetime.min.replace(tzinfo=UTC)
    return {
        i: BAND_FACTOR_ACTIVE
        if i in active
        else BAND_FACTOR_OLD
        if (stamps.get(i) or oldest) < old_cut
        else BAND_FACTOR_SETTLED
        for i in ids
    }


def _band_active(
    store: Store,
    ids: list[int],
    *,
    tags: Mapping[int, Iterable[str]] | None,
    stamps: Mapping[int, Any],
    now: datetime | None,
) -> set[int]:
    """The ACTIVE-band ids among ``ids`` (see :func:`band_order`)."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=BAND_ACTIVE_DAYS)
    oldest = datetime.min.replace(tzinfo=UTC)
    active = {i for i in ids if (stamps.get(i) or oldest) >= cutoff}
    stale = [i for i in ids if i not in active]
    if not stale:
        return active
    if tags is None:
        tags = {
            rid: {v for _ns, v in pairs}
            for rid, pairs in store.ref_tags_bulk(stale).items()
        }
    stale_threads = [i for i in stale if THREADS_TAG in set(tags.get(i, ()))]
    if not stale_threads:
        return active
    texts = _member_texts(store, stale_threads)
    return active | {i for i in stale_threads if _OPEN_WORK_RE.search(texts.get(i, ""))}


def _member_texts(store: Store, ref_ids: list[int]) -> dict[int, str]:
    """``{ref id: '<title>\\n<body>'}`` — the text the lint's ``open_re``
    scan sees in an exported ``<handle>.md`` (``# <title>`` line + body)."""
    refs = store.fetch_refs_by_ids(ref_ids)
    texts = {i: str(getattr(refs[i], "title", "") or "") for i in ref_ids if i in refs}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, text FROM chunks "
            "WHERE ref_id = ANY(%s) AND chunk_kind = 'memory_body' "
            "AND ord >= 0 ORDER BY ord",
            (list(ref_ids),),
        ).fetchall()
    for rid, text in rows:
        if int(rid) in texts:
            texts[int(rid)] += "\n" + str(text or "")
    return texts


def accessed_dates(store: Store, ref_ids: list[int]) -> dict[int, str]:
    """``{ref id: UTC date of GREATEST(last_viewed_at, last_recalled_at)}`` —
    the last human or agent access; refs never accessed are absent."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, to_char(GREATEST(last_viewed_at, last_recalled_at) "
            "AT TIME ZONE 'UTC', 'YYYY-MM-DD') FROM refs "
            "WHERE ref_id = ANY(%s) "
            "AND (last_viewed_at IS NOT NULL OR last_recalled_at IS NOT NULL)",
            (list(ref_ids),),
        ).fetchall()
    return {int(r[0]): str(r[1]) for r in rows}


def _live_hubs(store: Store, ids: set[int]) -> set[int]:
    if not ids:
        return set()
    hubs = _hub_ids(store, sorted(ids))
    if not hubs:
        return set()
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) AND retired_at IS NULL",
            (sorted(hubs),),
        ).fetchall()
    return {int(r[0]) for r in rows}


def qualified_counts(store: Store, ref_ids: list[int]) -> dict[int, int]:
    """``{ref id: live qualified-by edges}`` (``qualifies`` rows pointing at
    the ref, from a live ref). Refs with none are absent."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT l.dst_ref_id, count(DISTINCT l.src_ref_id) FROM links l "
            "JOIN refs s ON s.ref_id = l.src_ref_id AND s.retired_at IS NULL "
            "WHERE l.relation = 'qualifies' AND l.dst_ref_id = ANY(%s) "
            "GROUP BY l.dst_ref_id",
            (list(ref_ids),),
        ).fetchall()
    return {int(r[0]): int(r[1]) for r in rows}


REVIEW_TAG = "memory-review"


def review_todos(store: Store, ref_ids: list[int]) -> dict[int, str]:
    """``{memory id: 'td<id>:<created UTC date>,…'}`` — the open
    ``memory-review`` todos that point at the memory (a todo -> memory link).
    Open = no terminal ``STATUS`` (done / won't-do / auto-timeout). Memories
    with none are absent."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT l.dst_ref_id, t.ref_id, "
            "to_char(t.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') "
            "FROM links l JOIN refs t ON t.ref_id = l.src_ref_id "
            "AND t.kind = 'todo' AND t.retired_at IS NULL "
            "WHERE l.dst_ref_id = ANY(%s) "
            "AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags g "
            "ON g.tag_id = rt.tag_id WHERE rt.ref_id = t.ref_id "
            "AND g.namespace = 'OPEN' AND g.value = %s) "
            "AND NOT EXISTS (SELECT 1 FROM ref_tags rt JOIN tags g "
            "ON g.tag_id = rt.tag_id WHERE rt.ref_id = t.ref_id "
            "AND g.namespace = 'STATUS' "
            "AND g.value = ANY(%s)) "
            "ORDER BY t.ref_id",
            (list(ref_ids), REVIEW_TAG, sorted(TERMINAL_TODO_STATUSES)),
        ).fetchall()
    from precis.utils import handle_registry

    out: dict[int, list[str]] = {}
    for mem, todo, day in rows:
        h = handle_registry.try_format("todo", int(todo)) or f"td{todo}"
        out.setdefault(int(mem), []).append(f"{h}:{day}")
    return {k: ",".join(v) for k, v in out.items()}


#: Gripe STATUS values that take a complaint off the gardener's queue —
#: anything else still shows ``under review`` on the memory's fisheye.
#: Mirrors ``candidates._GRIPED_CLOSED_STATUS`` (utils must not import the
#: garden layer): ``parked`` and ``held`` are included even though they are
#: not terminal — a parked gripe waits on its wake condition and a held one
#: on the friction grouping lane (gr764123), and the ``griped`` detector
#: skips both, so listing them here would falsely claim they are queued.
_GRIPE_CLOSED_STATUSES = ("done", "wontfix", "parked", "held")


def open_memory_gripes(
    store: Store, ref_ids: list[int]
) -> dict[int, list[tuple[int, str]]]:
    """``{memory id: [(gripe id, title), …]}`` — the open gripes that
    ``raises-concern-about`` the memory, newest first (gr657257: triage
    links a memory gripe to its memory; the fisheye shows it is under
    review until the gardener closes it). Memories with none are absent."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT l.dst_ref_id, g.ref_id, coalesce(g.title, '') "
            "FROM links l JOIN refs g ON g.ref_id = l.src_ref_id "
            "AND g.kind = 'gripe' AND g.retired_at IS NULL "
            "WHERE l.relation = 'raises-concern-about' "
            "AND l.dst_ref_id = ANY(%s) "
            "AND NOT EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t "
            "ON t.tag_id = rt.tag_id WHERE rt.ref_id = g.ref_id "
            "AND t.namespace = 'STATUS' AND t.value = ANY(%s)) "
            "ORDER BY g.ref_id DESC",
            (list(ref_ids), list(_GRIPE_CLOSED_STATUSES)),
        ).fetchall()
    out: dict[int, list[tuple[int, str]]] = {}
    for mem, gripe, title in rows:
        out.setdefault(int(mem), []).append((int(gripe), str(title)))
    return out


def supersedes_targets(store: Store, ref_ids: list[int]) -> dict[int, list[int]]:
    """``{ref id: [dst ref ids]}`` for its ``supersedes`` edges — retired
    targets included (the edge is the record, independent of the target's
    lifecycle). Refs with none are absent."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT src_ref_id, dst_ref_id FROM links "
            "WHERE relation = 'supersedes' AND src_ref_id = ANY(%s) "
            "AND dst_ref_id IS NOT NULL ORDER BY dst_ref_id",
            (list(ref_ids),),
        ).fetchall()
    out: dict[int, list[int]] = {}
    for s, d in rows:
        out.setdefault(int(s), []).append(int(d))
    return out


def _tag_values(store: Store, ref_id: int) -> set[str]:
    """The ref's tags as strings: ``ns:value`` for a closed-namespace tag
    (``SPACE:repo-dev``), the bare value otherwise (``section:index`` is an
    open tag whose value holds the colon)."""
    return {
        f"{ns}:{v}" if ns == "SPACE" else v
        for ns, v in store.ref_tags_bulk([ref_id]).get(ref_id, [])
    }


def link_hints(handler: Any, ref_id: int) -> list[tuple[str, str]]:
    """Advisory lines for a just-written memory ``ref_id``; ``[]`` when all
    is in place or the node is a hub. Never raises."""
    try:
        return _link_hints(handler, ref_id)
    except Exception:
        log.debug("memory link hints skipped for %s", ref_id, exc_info=True)
        return []


def draft_link_hints(handler: Any, draft: MemoryDraft) -> list[tuple[str, str]]:
    """The :func:`link_hints` lines a ``put`` of ``draft`` would ack, with
    :data:`NEW_MEMORY` standing in for the id. Reads only. Never raises."""
    try:
        if _HUB_TAG in draft.tags:
            return []
        space = _space_tag(set(draft.tags))
        if space is None:
            return []
        hubs = handler.store.list_refs(
            kind="memory", tags=[space, _HUB_TAG], limit=10_000
        )
        if not hubs:
            return _hubless_lines(handler, draft, space, ref_id=None)
        return _placement_hints(handler, draft, hubs, space, ref_id=None)
    except Exception:
        log.debug("memory draft link hints skipped", exc_info=True)
        return []


def draft_tag_values(tags: Iterable[str], *, kind: str = "memory") -> frozenset[str]:
    """The :func:`_tag_values` set a create stamping ``tags`` in order would
    leave: a later closed tag replaces an earlier one on the same axis (the
    create's ``replace_prefix``). Raises ``BadInput`` on a tag the write
    would refuse."""
    from precis.store import Tag

    by_axis: dict[str, str] = {}
    values: list[str] = []
    for raw in tags:
        tag = Tag.parse_strict(raw, kind=kind)
        if tag.namespace == "closed" and tag.prefix:
            value = f"SPACE:{tag.value}" if tag.prefix == "SPACE" else tag.value
            if tag.prefix in by_axis:
                values.remove(by_axis[tag.prefix])
            by_axis[tag.prefix] = value
            values.append(value)
        else:
            values.append(tag.value)
    return frozenset(values)


_SECTION_NAME = re.compile(r"\bsection:([a-z0-9][a-z0-9_-]*)")


def space_roots(store: Store, space: str) -> list[int]:
    """Root hubs of ``space`` (``'SPACE:repo-dev'``): a hub with no live
    ``part-of`` parent that another hub hangs off. A fresh hub not yet
    linked has no sub-hub, so it never reads as a second root."""
    hubs = [
        int(r.id)
        for r in store.list_refs(kind="memory", tags=[space, _HUB_TAG], limit=10_000)
    ]
    parents = parents_of(store, hubs)
    with_sub_hub = {p for ps in parents.values() for p in ps}
    return sorted(h for h in hubs if h not in parents and h in with_sub_hub)


def registered_sections(store: Store, space: str) -> tuple[frozenset[str], list[int]]:
    """The ``section:`` types ``space`` registers, and the root ids read.

    ``section:`` is a closed axis per SPACE (gr688811): the set is every
    ``section:<name>`` the space's root hub names in its body, so adding a
    type is an explicit edit of that node, never a side effect of tagging.
    Empty set = the axis is open in this space: it has no root, or its root
    names no type besides the hub tag (research uses free chapter values).
    """
    roots = space_roots(store, space)
    names: set[str] = set()
    for rid in roots:
        for block in store.chunks.list_chunks_for_ref_by_kind(rid, "memory_body"):
            if block.ord >= 0:
                names.update(_SECTION_NAME.findall(block.text))
                break
    hub = _HUB_TAG.removeprefix("section:")
    if not names - {hub}:
        return frozenset(), roots
    return frozenset(names | {hub}), roots


def refuse_unregistered_sections(
    store: Store, tags: Iterable[str] | None, *, space: str | None
) -> None:
    """Raise ``BadInput`` when ``tags`` carry
    a ``section:`` value the node's space does not register. ``space`` is
    the fallback when ``tags`` names no ``SPACE:`` itself (the node's own
    space on ``tag``, the create default on ``put``).

    Each entry's space read uses its *stored* form: a bare flag that
    parses to a ``SPACE:`` value on ``memory`` (``repo-dev`` →
    ``SPACE:repo-dev``, gr802627) wins over the fallback exactly like
    the spelled-out axis — a raw-string scan would validate the
    section against the wrong space's root while the write stores the
    canonicalised one."""
    wanted: list[str] = []
    for raw in tags or []:
        if not isinstance(raw, str):
            continue
        t = raw.strip()
        try:
            t = str(Tag.parse_strict(t, kind="memory"))
        except BadInput:
            t = t.removeprefix("OPEN:")
        if t.startswith("SPACE:"):
            space = t
        elif t.lower().startswith("section:"):
            wanted.append(t.lower().removeprefix("section:"))
    if not wanted or space is None:
        return
    allowed, roots = registered_sections(store, space)
    bad = next((w for w in wanted if w not in allowed), None)
    if not allowed or bad is None:
        return
    close = difflib.get_close_matches(bad, sorted(allowed), n=3, cutoff=0.6)
    hint = f" — close matches: {', '.join(close)}" if close else ""
    root = _memory_handle(roots[0])
    raise BadInput(
        f"invalid section: value for {space}: {bad!r}{hint}",
        options=[f"section:{s}" for s in sorted(allowed)],
        next=(
            f"section: must be one of {sorted(allowed)} — the types "
            f"{root}'s body names; a new type is registered by an edit of "
            "that root node, not by tagging"
        ),
    )


def validate_stored_sections(store: Store, ref_id: int) -> None:
    """Refuse edits to a node carrying an unregistered live section tag."""
    tags = store.ref_tags_bulk([ref_id]).get(ref_id, [])
    space = next((f"SPACE:{value}" for ns, value in tags if ns == "SPACE"), None)
    refuse_unregistered_sections(
        store,
        (value for ns, value in tags if ns == "OPEN" and value.startswith("section:")),
        space=space,
    )


def sub_hub_hints(handler: Any, ref_id: int) -> list[tuple[str, str]]:
    """Only the sub-hub half of :func:`link_hints`: ``section:index``
    suggestion when the node lists more live part-of children than the
    fisheye shows. A ``link`` ack emits just this — the write just set
    membership, so the filing/typing/gotcha hints are noise there
    (gr548270). Never raises."""
    try:
        store: Store = handler.store
        return _sub_hub_lines(store, ref_id, _tag_values(store, ref_id))
    except Exception:
        log.debug("memory sub-hub hint skipped for %s", ref_id, exc_info=True)
        return []


def _sub_hub_lines(
    store: Store, ref_id: int, values: set[str]
) -> list[tuple[str, str]]:
    if _HUB_TAG in values:
        return []
    children = {
        link.dst_ref_id if link.src_ref_id == ref_id else link.src_ref_id
        for link in store.links_for(ref_id, direction="out", relation="contains")
    } - {ref_id}
    live_children = sum(
        child.retired_at is None for child in store.fetch_refs_by_ids(children).values()
    )
    if live_children <= _NEIGHBOR_GROUP_CAP:
        return []
    from precis.utils import handle_registry

    me = handle_registry.try_format("memory", ref_id) or f"me{ref_id}"
    return [
        (
            f"{render_verb('tag', 'memory', id=str(me), add=['section:index'])}",
            f"{live_children} part-of children — a hub lists them uncapped",
        )
    ]


def _space_tag(values: set[str]) -> str | None:
    return next((v for v in sorted(values) if v.startswith("SPACE:")), None)


def space_tag_of(store: Store, ref_id: int) -> str | None:
    """The ref's ``SPACE:<name>`` tag, ``None`` when it carries none."""
    return _space_tag(_tag_values(store, ref_id))


def _memory_handle(ref_id: int | None) -> str:
    if ref_id is None:
        return NEW_MEMORY
    from precis.utils import handle_registry

    return handle_registry.try_format("memory", ref_id) or f"me{ref_id}"


def _draft_of(handler: Any, ref: Any, values: Iterable[str]) -> MemoryDraft:
    return MemoryDraft(
        title=str(ref.title or ""),
        body=handler._body_text(ref),
        hook=(ref.meta or {}).get("hook"),
        tags=frozenset(values),
    )


def _link_hints(handler: Any, ref_id: int) -> list[tuple[str, str]]:
    store: Store = handler.store
    values = _tag_values(store, ref_id)
    space = _space_tag(values)
    if _HUB_TAG in values:
        return []
    lines: list[tuple[str, str]] = _sub_hub_lines(store, ref_id, values)
    if space is None:
        return lines
    # hubs are few; no practical cap (a silent 200 would drop the rest)
    hubs = store.list_refs(kind="memory", tags=[space, _HUB_TAG], limit=10_000)
    hubs = [h for h in hubs if h.id != ref_id]
    if not hubs:
        return lines + _hubless_hints(handler, ref_id, space)
    ref = store.get_ref(kind="memory", id=ref_id)
    if ref is None:
        return []
    draft = _draft_of(handler, ref, values)
    return lines + _placement_hints(handler, draft, hubs, space, ref_id=ref_id)


def _live_parents(store: Store, parents: Iterable[int]) -> list[int]:
    ids = sorted(set(parents))
    refs = store.fetch_refs_by_ids(ids) if ids else {}
    return [i for i in ids if i in refs and refs[i].retired_at is None]


def _draft_hubs(store: Store, parents: list[int]) -> list[int]:
    """The :func:`hubs_of` answer for a node whose live parents are
    ``parents``: a parent hub, else the hub a parent's chain reaches."""
    hubs = _live_hubs(store, set(parents))
    out = [p for p in parents if p in hubs]
    if out:
        return out
    reached = hubs_of(store, [p for p in parents if p not in hubs])
    for p in parents:
        out.extend(h for h in reached.get(p, []) if h not in out)
    return out


def _placement_hints(
    handler: Any,
    draft: MemoryDraft,
    hubs: list[Any],
    space: str,
    *,
    ref_id: int | None,
) -> list[tuple[str, str]]:
    """Hub, gotcha, split and type-tag lines for ``draft`` in ``space``, which
    has hubs; ``ref_id`` is ``None`` for a draft not written yet."""
    store: Store = handler.store
    h = _memory_handle
    me = h(ref_id)
    lines: list[tuple[str, str]] = []
    values = draft.tags
    if ref_id is not None:
        mine = hubs_of(store, [ref_id]).get(ref_id, [])
    else:
        mine = _draft_hubs(store, _live_parents(store, draft.parents))
    body = draft.body
    hook = str(draft.hook or body[:_QUERY_BODY_CHARS])
    query = f"{draft.title} {hook}".strip()

    if not mine:
        from precis.store import Tag

        hub_ids = {x.id for x in hubs}
        ranked: list[int] = []
        if query:
            hits, _total, _fold_info = handler._best_body_hits(
                query,
                Tag.normalize_filter([space, _HUB_TAG], kind="memory"),
                _HINT_HUBS + 1,
                mode="lexical",  # a write must not embed synchronously
                include_ref_ids=sorted(hub_ids),
            )
            ranked = [r.id for _b, r, _s in hits if r.id in hub_ids]
            if not ranked:
                ranked = _by_word_overlap(query, hubs)
        for hid in ranked[:_HINT_HUBS]:
            lines.append(
                (
                    f"{render_verb('link', 'memory', id=str(me), target=str(h(hid)), rel='part-of')}",
                    f"file this under hub {h(hid)}",
                )
            )
    elif "section:threads" in values:
        # A part-of child (its direct parent is a summary node, not a hub)
        # inherits the parent's gotcha links — the split convention puts
        # ``qualifies`` edges on the summary only, so a detail node never
        # gets this hint (gr489921).
        if ref_id is not None:
            direct = parents_of(store, [ref_id]).get(ref_id, [])
        else:
            direct = _live_parents(store, draft.parents)
        detail_child = bool(set(direct) - _live_hubs(store, set(direct)))
        gotchas = (
            [] if detail_child else _unlinked_gotchas(handler, query, ref_id, mine)
        )
        for gid in gotchas[:_HINT_GOTCHAS]:
            lines.append(
                (
                    f"{render_verb('link', 'memory', id=str(h(gid)), target=str(me), rel='qualifies')}",
                    f"mark gotcha {h(gid)} as applying to this thread",
                )
            )

    if len(body) > _VERBATIM_CAP:
        lines.append(
            (
                'get {"path": "skill/get", "id": "how-to-split-memory"}',
                f"Memory too large ({len(body)} > {_VERBATIM_CAP} goal).",
            )
        )
    if not any(v.startswith("section:") for v in values):
        types = " | ".join(f"section:{t}" for t in SECTION_TYPES)
        lines.append(
            (
                f"{render_verb('tag', 'memory', id=str(me), add=['section:threads'])}",
                f"type this node (one of {types})",
            )
        )
    return lines


#: Candidate neighbours the hub-less fallback offers (gr520279) —
#: "leads to check, not connections", so three is plenty.
_HUBLESS_CANDIDATES = 3
#: Query content-word coverage at which the lexical leg calls the
#: nearest same-space memory a possible duplicate.
_HUBLESS_DUP_COVERAGE = 0.5


def _hubless_hints(handler: Any, ref_id: int, space: str) -> list[tuple[str, str]]:
    """Fallback lines for a space with no ``section:index`` hub
    (gr520279). The hub hints above only exist in hub-shaped spaces
    (repo-dev today); elsewhere a fresh ``put`` acked with no link
    advice, no nearest-existing duplicate flag and no read-back, so
    the remember recipe's "the Next: block does most of it" was a
    dead end. Neighbours come from the same memory+finding pool the
    ``+recall`` rung renders: semantic when the ref already carries
    an embedding (edit/tag/link acks), lexical word-overlap otherwise
    (a ``put`` ack lands before the worker embeds the node).
    """
    store: Store = handler.store
    ref = store.get_ref(kind="memory", id=ref_id)
    if ref is None:
        return []
    return _hubless_lines(handler, _draft_of(handler, ref, ()), space, ref_id=ref_id)


def _hubless_lines(
    handler: Any, draft: MemoryDraft, space: str, *, ref_id: int | None
) -> list[tuple[str, str]]:
    from precis.utils import handle_registry

    me = _memory_handle(ref_id)
    hook = str(draft.hook or draft.body[:_QUERY_BODY_CHARS])
    query = f"{draft.title} {hook}".strip()

    cands, dup = _hubless_neighbours(handler, ref_id, space, query)
    lines: list[tuple[str, str]] = []
    if dup is not None:
        dup_id, dup_kind, dup_score = dup
        target = handle_registry.try_format(dup_kind, dup_id) or f"{dup_kind}:{dup_id}"
        score = f" ({dup_score:.2f})" if dup_score is not None else ""
        lines.append(
            (
                f"{render_verb('get', dup_kind, id=str(target))}",
                f"nearest existing{score} — same subject? edit it "
                "instead of keeping both",
            )
        )
    linked = _linked_ref_ids(handler, ref_id)
    for rid, kind, _dist in cands:
        if dup is not None and rid == dup_id:
            continue
        if rid in linked:
            continue
        target = handle_registry.try_format(kind, rid) or f"{kind}:{rid}"
        lines.append(
            (
                f"{render_verb('link', 'memory', id=str(me), target=str(target), rel='related-to')}",
                "leads to check, not connections",
            )
        )
    lines.append(
        (
            f"{render_verb('get', 'memory', id=str(me), extent='fisheye+1hop+recall')}",
            "see this node's link and recall neighbourhood",
        )
    )
    return lines


def _linked_ref_ids(handler: Any, ref_id: int | None) -> set[int]:
    """Refs already sharing any edge (either direction, any relation —
    mention-generated included) with ``ref_id``: a ``link(...)`` lead to
    one of them would re-propose a connection the node already has."""
    if ref_id is None:
        return set()
    try:
        links = handler.store.links_for(ref_id, direction="both")
    except Exception:
        log.debug("hub-less hint link lookup failed", exc_info=True)
        return set()
    out: set[int] = set()
    for lk in links:
        out.add(int(lk.src_ref_id))
        out.add(int(lk.dst_ref_id))
    out.discard(ref_id)
    return out


def _hubless_neighbours(
    handler: Any, ref_id: int | None, space: str, query: str
) -> tuple[list[tuple[int, str, float]], tuple[int, str, float | None] | None]:
    """``(candidates, dup)`` for the hub-less fallback.

    ``candidates`` is up to :data:`_HUBLESS_CANDIDATES` ``(ref_id, kind,
    distance)`` triples — memory + finding, same SPACE. ``dup`` is the
    nearest same-space *memory* that looks like the same subject:
    any semantic hit inside the recall floor, or a lexical hit sharing
    ≥ :data:`_HUBLESS_DUP_COVERAGE` of the query's content words.
    ``ref_id=None`` (a draft) takes the lexical leg, as a fresh ``put`` does.
    """
    store: Store = handler.store
    seed = store.chunks.seed_chunk_for_ref(ref_id) if ref_id is not None else None
    vec = store.chunks.get_chunk_vector(seed) if seed is not None else None
    if vec is not None and ref_id is not None:
        sem_hits = store.chunks.search_chunks_semantic(
            query_vec=vec,
            kinds=["finding", "memory"],
            tags=[space],
            limit=_HUBLESS_CANDIDATES * 3,
            max_distance=RECALL_MAX_DISTANCE,
            exclude_ref_ids=[ref_id],
            # memory/finding embed whole-ref cards (ord -1), not body
            # chunks — same leg the ``+recall`` rung opts back in.
            card_kinds=("card_combined",),
        )
        seen: set[int] = set()
        cands: list[tuple[int, str, float]] = []
        dup: tuple[int, str, float | None] | None = None
        for _b, r, dist in sem_hits:
            rid = int(r.id)
            if rid in seen:
                continue
            seen.add(rid)
            kind = str(r.kind)
            if dup is None and kind == "memory":
                dup = (rid, kind, float(dist))
            cands.append((rid, kind, float(dist)))
            if len(cands) == _HUBLESS_CANDIDATES:
                break
        return cands, dup

    # No embedding yet (the common ``put`` ack path): lexical search +
    # a word-overlap pass when FTS draws blank — no synchronous embed
    # on a write.
    if not query:
        return [], None
    from precis.store import Tag

    hits: list[tuple[Any, Any, float]] = []
    for kind in ("memory", "finding"):
        try:
            hits.extend(
                store.chunks.search_chunks(
                    q=query,
                    mode="lexical",
                    kind=kind,
                    tags=Tag.normalize_filter([space], kind=kind),
                    limit=_HUBLESS_CANDIDATES,
                    exclude_ref_ids=[ref_id] if ref_id is not None else None,
                )
            )
        except Exception:
            log.debug("hub-less hint lexical leg failed", exc_info=True)
    best_by_ref: dict[int, tuple[Any, Any, float]] = {}
    for _b, r, s in hits:
        best_by_ref.setdefault(int(r.id), (_b, r, s))
    scored = sorted(
        ((rid, str(r.kind), float(s)) for rid, (_b, r, s) in best_by_ref.items()),
        key=lambda t: -t[2],
    )
    if not scored:
        # FTS ANDs every term — a fresh neighbour that only shares the
        # topic words still surfaces via title/hook overlap.
        others = [
            m
            for m in store.list_refs(kind="memory", tags=[space], limit=10_000)
            if m.id != ref_id
        ]
        scored = [
            (i, "memory", float(n) / max(1, len(_content_words(query))))
            for n, i in _overlap_scored(query, others)
        ]
    dup = next(
        (
            (rid, kind, cov)
            for rid, kind, _score in scored
            if kind == "memory"
            and (cov := _dup_coverage(handler, query, rid)) is not None
        ),
        None,
    )
    return scored[:_HUBLESS_CANDIDATES], dup


def _content_words(text: str) -> set[str]:
    return {
        w.strip(".,;:!?()[]{}'\"").lower()
        for w in text.split()
        if len(w.strip(".,;:!?()[]{}'\"")) > 3
    }


def _dup_coverage(handler: Any, query: str, ref_id: int) -> float | None:
    """Shared query content-word fraction for ``ref_id`` — ≥ the dup bar
    returns the fraction, else ``None``. ``None`` also when the query
    has no content words (no honest bar to clear). Scored over the
    same text the hint query is built from — title + hook + body
    head — so a verbatim-repeat body flags as a dup."""
    words = _content_words(query)
    if not words:
        return None
    from precis.content import core_kind_for

    if core_kind_for("memory"):
        rows = handler.records(ref_id)
        if not rows:
            return None
        row = rows[0]
        text = (row.text or "")[:_QUERY_BODY_CHARS]
        words_in_record = _content_words(text)
        words_in_record |= _content_words(
            f"{row.title or ''} {(row.data or {}).get('hook') or ''}"
        )
        cov = len(words & words_in_record) / len(words)
        return cov if cov >= _HUBLESS_DUP_COVERAGE else None
    ref = handler.store.get_ref(kind="memory", id=ref_id)
    if ref is None:
        return None
    body = handler._body_text(ref)
    text = (
        f"{ref.title or ''} {(ref.meta or {}).get('hook') or ''} "
        f"{body[:_QUERY_BODY_CHARS]}"
    )
    cov = len(words & _content_words(text)) / len(words)
    return cov if cov >= _HUBLESS_DUP_COVERAGE else None


def _overlap_scored(query: str, refs: list[Any]) -> list[tuple[int, int]]:
    """``(shared_words, ref_id)`` for refs sharing ≥1 content word with
    ``query``, best first — the FTS-blank fallback for the hub-less
    hint."""
    words = _content_words(query)
    scored = []
    for r in refs:
        text = f"{r.title or ''} {(r.meta or {}).get('hook') or ''}"
        n = len(words & _content_words(text))
        if n:
            scored.append((n, int(r.id)))
    return sorted(scored, key=lambda t: (-t[0], t[1]))


def thread_dup_hint(store: Store, ref_id: int) -> list[tuple[str, str]]:
    """The create-ack nudge for a fresh ``section:threads`` node that
    duplicates a live one.

    One ``section:threads`` node per campaign is the rule — the campaign
    is identified by the *title prefix* (the title text before its first
    date/timestamp: ``Fleet wave — 2026-10-13`` and ``… — 2026-10-14``
    are the same campaign at two resume points). A ``put`` that lands a
    second node for a prefix an existing live thread node already carries
    gets a Next row offering the in-place rewrite; advisory only, never a
    refusal. ``[]`` for non-thread nodes, empty prefixes, or no peer —
    and never raises, like :func:`link_hints`.
    """
    try:
        return _thread_dup_hint(store, ref_id)
    except Exception:
        log.debug("memory thread-dup hint skipped for %s", ref_id, exc_info=True)
        return []


def draft_thread_dup_hint(store: Store, draft: MemoryDraft) -> list[tuple[str, str]]:
    """:func:`thread_dup_hint` for a ``put`` not written yet. Never raises."""
    try:
        return _thread_dup_lines(store, set(draft.tags), draft.title, ref_id=None)
    except Exception:
        log.debug("memory draft thread-dup hint skipped", exc_info=True)
        return []


def _thread_dup_hint(store: Store, ref_id: int) -> list[tuple[str, str]]:
    values = _tag_values(store, ref_id)
    if THREADS_TAG not in values:
        return []
    ref = store.get_ref(kind="memory", id=ref_id)
    if ref is None:
        return []
    return _thread_dup_lines(store, values, ref.title or "", ref_id=ref_id)


def _thread_dup_lines(
    store: Store, values: set[str], title: str, *, ref_id: int | None
) -> list[tuple[str, str]]:
    from precis.utils.memory_threads import title_prefix

    if THREADS_TAG not in values:
        return []
    prefix = title_prefix(title)
    if not prefix:
        return []
    # Peers live in the same SPACE — a same-named thread in another space
    # is a different corpus, not a duplicate.
    space = _space_tag(values)
    peers = store.list_refs(
        kind="memory",
        tags=[t for t in (space, THREADS_TAG) if t],
        limit=10_000,
    )
    for peer in peers:  # updated_desc — the freshest peer wins
        if peer.id != ref_id and title_prefix(peer.title or "") == prefix:
            from precis.utils import handle_registry

            me = handle_registry.try_format("memory", peer.id) or f"me{peer.id}"
            return [
                (
                    f"{render_verb('edit', 'memory', id=str(me), mode='replace', text='…')}",
                    f"thread node {me} already covers '{prefix}' — update it "
                    "in place (one thread node per campaign)",
                )
            ]
    return []


def _by_word_overlap(query: str, hubs: list[Any]) -> list[int]:
    """Hubs sharing words with ``query`` (title + hook), best first: the
    fallback when the chunk search finds nothing (its lexical leg ANDs every
    term, and a fresh hub may have no embeddings yet)."""
    words = {w for w in query.lower().split() if len(w) > 3}
    scored = []
    for h in hubs:
        text = f"{h.title or ''} {(h.meta or {}).get('hook') or ''}".lower().split()
        n = len(words & set(text))
        if n:
            scored.append((-n, h.id))
    return [i for _n, i in sorted(scored)]


def _unlinked_gotchas(
    handler: Any, query: str, thread_id: int | None, hub_ids: list[int]
) -> list[int]:
    """Live ``section:gotchas`` descendants of the thread's hubs (the same
    ``part-of`` subtree ``search(args={'under': hub})`` walks, detail nodes
    included) not yet linked to it with ``qualifies`` (``thread_id=None``:
    a draft, linked to nothing yet), ranked against the thread's
    ``title + hook``.

    Relevance-ranked since gr570724: the same lexical ``_best_body_hits``
    call the hub ranking above makes, scoped to the candidates with
    ``include_ref_ids`` — only candidates the query hits are offered,
    best match first. Id order hinted whichever gotchas happened to
    share the hub, subject or not.
    """
    store: Store = handler.store
    cand_set: set[int] = set()
    for hid in hub_ids:
        cand_set |= store.part_of_descendants(hid)
    if thread_id is not None:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT src_ref_id FROM links "
                "WHERE relation = 'qualifies' AND dst_ref_id = %s",
                (thread_id,),
            ).fetchall()
        cand_set -= {int(r[0]) for r in rows} | {thread_id}
    gotcha_ids = {
        r
        for r, vals in store.ref_tags_bulk(sorted(cand_set)).items()
        if "section:gotchas" in {v for _ns, v in vals}
    }
    if not gotcha_ids or not query:
        return []
    hits, _total, _fold_info = handler._best_body_hits(
        query,
        None,
        len(gotcha_ids),
        mode="lexical",  # a write must not embed synchronously
        include_ref_ids=sorted(gotcha_ids),
    )
    return [r.id for _b, r, _s in hits if r.id in gotcha_ids]


#: Share of hits one hub / type tag must hold before a narrowing hint is worth a line.
_NARROW_SHARE = 0.6
_NARROW_MIN_HITS = 3


def narrowing_hints(store: Store, ref_ids: list[int], q: str) -> list[str]:
    """One-line, ready-to-run narrowing calls for a memory search: when at least
    :data:`_NARROW_SHARE` (but not all) of the hits sit under one hub, or share
    one ``section:<type>`` tag. ``[]`` when nothing would narrow; fail-soft."""
    ids = list(dict.fromkeys(ref_ids))
    if len(ids) < _NARROW_MIN_HITS:
        return []
    out: list[str] = []
    try:
        need = _NARROW_SHARE * len(ids)
        by_hub: dict[int, int] = {}
        for hubs in hubs_of(store, ids).values():
            by_hub[hubs[0]] = by_hub.get(hubs[0], 0) + 1
        if by_hub:
            hub, n = max(by_hub.items(), key=lambda kv: kv[1])
            if need <= n < len(ids):
                ref = store.get_ref(kind="memory", id=hub)
                title = ((ref.title if ref else "") or "").strip().splitlines()
                label = title[0][:60] if title else str(hub)
                out.append(
                    f"narrow to hub {label}: {render_verb('search', 'memory', q=q, under=f'me{hub}')}"
                )
        counts: dict[str, int] = {}
        tags = store.ref_tags_bulk(ids)
        for rid in ids:
            for _ns, val in tags.get(rid, []):
                if val.startswith("section:") and val != _HUB_TAG:
                    counts[val] = counts.get(val, 0) + 1
        if counts:
            tag, n = max(counts.items(), key=lambda kv: kv[1])
            if need <= n < len(ids):
                out.append(
                    f"narrow to {tag}: {render_verb('search', 'memory', q=q, tags=[tag])}"
                )
    except Exception:
        log.debug("memory narrowing hints skipped", exc_info=True)
        return []
    return out
