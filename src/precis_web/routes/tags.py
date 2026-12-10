"""Tag maintenance routes — the browse surfaces moved into ``/drive``
(gr636493): ``GET /tags`` redirects to ``/drive?k=tag`` (the tag kind's
own listing) and ``GET /tags/refs`` to ``/drive?tag=…`` (the drive's
tag facet, which lists the same refs grouped as rows instead of the
old per-kind table). Both 302s preserve the meaningful params — the
index's ``q`` substring filter and page, the refs listing's tag /
kind / page — so existing links (status page chips, eye ``[ns:value]``
chips, bookmarks) keep landing on the equivalent view.

Kept here: :func:`resolve_tag_chip` + :func:`count_tag_refs` (the eye
chip's closed-vs-OPEN resolution and hover count), the protected-
namespace roster, and ``POST /tags/delete`` — the cluster-wide tag
wipe the drive's tag rows post to.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from precis import profiles
from precis.errors import Denied, PrecisError
from precis.store._tag_filter import tag_filter_string
from precis.store._tags_ops import _bust_tag_caches
from precis_web.deps import (
    get_runtime,
    get_store,
    human_write_context,
    templates,
    web_viewer,
)
from precis_web.routes.flags import _safe_local_redirect

if TYPE_CHECKING:
    from mcp_dispatch_pg import Content, Record

    from precis.content.gate import Principal
    from precis.content.handler import ContentHandler

router = APIRouter(prefix="/tags", tags=["tags"])

#: Namespaces the delete button never offers. Structural / closed-vocab
#: tags (``STATUS``, ``DREAM``, ``PRIO``, ``SRC``, ``CACHE``, ``EMBED``,
#: …) carry semantic meaning the handlers rely on. Blanket-deleting them
#: across the cluster would break things in obscure ways (a job whose
#: ``STATUS:running`` vanished would never appear failed). ``LLM`` stays
#: listed defensively even though the axis is retired (§M facet
#: normalization moved it to ``meta.llm_tier`` — migration 0102 rewrites
#: every stored ``LLM:*`` tag row, so none should remain) in case a
#: legacy row somehow survives. Per-ref removal via the standard
#: ``tag(remove=[...])`` verb is still available for those.
_PROTECTED_NAMESPACES: frozenset[str] = frozenset(
    {
        "STATUS",
        "LLM",
        "DREAM",
        "PRIO",
        "SRC",
        "CACHE",
        "EMBED",
    }
)


def _refs_drive_url(
    *,
    tag_filter: str,
    ref_kinds: list[str],
    page: int,
) -> str:
    """Build the ``/drive`` URL a ``/tags/refs`` call maps to.

    The old listing was kind-agnostic (every ref carrying the tag) and
    folder-agnostic, so the target pins every row-backed kind as an
    explicit ``k=`` (no ``k=`` would resolve the ``items_kinds`` cookie,
    silently dropping kinds) plus ``folder=*`` ("anywhere" — the drive's
    default top-level filter would hide filed refs). ``page=`` rides
    along."""
    pairs: list[tuple[str, str]] = [("tag", tag_filter)]
    pairs.extend(("k", kk) for kk in ref_kinds)
    pairs.append(("folder", "*"))
    if page > 1:
        pairs.append(("page", str(page)))
    return "/drive?" + urlencode(pairs)


def resolve_tag_chip(store: Any, text: str) -> tuple[str, str] | None:
    """Map a rendered ``[ns:value]`` chip back to its stored
    ``(namespace, value)`` row — ``None`` when no row matches either
    shape (gr575024).

    The chip text is ambiguous by design: a closed tag renders
    ``ns:value``, but an ``OPEN``/``FLAG`` chip renders just its value —
    which may itself carry a colon (``project:precis`` renders
    ``[project:precis]`` exactly like a closed ``programme``-axis tag
    would). Probe order mirrors :meth:`Tag.parse`: an all-uppercase
    prefix tries the closed ``(ns, v)`` split first, anything else tries
    the ``OPEN``/``FLAG`` sentinels with the whole text first; the
    stored row decides.
    """
    ns, sep, v = text.partition(":")
    closed_split = (ns, v) if sep and ns and v else None
    probes: list[tuple[str, str]] = []
    if closed_split is not None and ns.isupper():
        probes.append(closed_split)
    probes += [("OPEN", text), ("FLAG", text)]
    if closed_split is not None and not ns.isupper():
        probes.append(closed_split)
    marks = ", ".join("(%s, %s)" for _ in probes)
    params = tuple(p for pair in probes for p in pair)
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"SELECT namespace, value FROM tags WHERE (namespace, value) IN ({marks})",
            params,
        ).fetchall()
    found = {(str(r[0]), str(r[1])) for r in rows}
    for pair in probes:
        if pair in found:
            return pair
    return None


def count_tag_refs(store: Any, namespace: str, value: str, login: str | None) -> int:
    """Live, viewer-visible refs carrying ``(namespace, value)`` — the
    same WHERE the ``/tags/refs`` listing counted on (gr575024's
    chip-hover number)."""
    acl_sql, acl_params = profiles.visible_sql("r", login)
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM refs r "
            "JOIN ref_tags rt ON rt.ref_id = r.ref_id "
            "JOIN tags t USING(tag_id) "
            "WHERE t.namespace = %s AND t.value = %s "
            f"AND r.retired_at IS NULL AND {acl_sql}",
            (namespace, value, *acl_params),
        ).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


@router.get("", response_class=RedirectResponse)
@router.get("/", response_class=RedirectResponse)
async def index(q: str = "", page: int = 1) -> RedirectResponse:
    """The tag leaderboard lives in the drive now (gr636493): ``k=tag``
    lists the same roster — most-used first, ``q`` a substring filter,
    same pager."""
    pairs: list[tuple[str, str]] = [("k", "tag")]
    if q.strip():
        pairs.append(("q", q.strip()))
    if page > 1:
        pairs.append(("page", str(page)))
    return RedirectResponse(url="/drive?" + urlencode(pairs), status_code=302)


@router.get("/refs", response_class=RedirectResponse)
async def refs_by_tag(
    request: Request,
    namespace: str | None = None,
    value: str | None = None,
    tag: str | None = None,
    page: int = 1,
) -> RedirectResponse:
    """The refs-carrying-a-tag listing is the drive's ``tag=`` facet
    (gr636493). Call shapes all map:

    * ``?namespace=NS&value=V`` → ``/drive?tag=<filter>`` (+ every
      row-backed kind pinned — the old page was kind-agnostic). The
      filter string is :func:`tag_filter_string`'s canonical spelling,
      so a lowercase axis (``tier:dream`` …) keeps its stored pair as
      ``=ns:value`` instead of flattening to an OPEN/FLAG filter that
      matches nothing.
    * ``?tag=<chip text>`` → resolves the closed-vs-OPEN split via
      :func:`resolve_tag_chip` first, then the same tag= mapping —
      eye ``[ns:value]`` chips link here verbatim (gr575024).

    The ``?kind=`` narrowing param is gone (gr664412): nothing linked
    the kind-only call shape, and the one chip that combined it with a
    tag (the status page's per-STATUS count) now links ``/drive``
    directly — a kind-scoped tag pivot is ``/drive?tag=<f>&k=<kind>``.
    """
    if namespace is None and value is None and tag is None:
        raise HTTPException(
            status_code=400,
            detail="needs ?namespace=NS&value=V or ?tag=T",
        )
    store = get_store(request)
    if tag is not None and namespace is None and value is None:
        resolved = None
        if getattr(store, "pool", None) is not None:
            resolved = await asyncio.to_thread(resolve_tag_chip, store, tag)
        if resolved is not None:
            namespace, value = resolved
        else:
            # No stored row matches any probe — mirror ``Tag.parse``'s
            # split (uppercase prefix → closed pair, else the OPEN
            # whole-text the chip most likely renders).
            ns, sep, v = tag.partition(":")
            namespace, value = (ns, v) if sep and ns and ns.isupper() else ("OPEN", tag)
    page = max(1, page)
    if namespace is not None and value is not None:
        ref_kinds = sorted(await asyncio.to_thread(store.ref_kinds_present))
        target = _refs_drive_url(
            tag_filter=tag_filter_string(str(namespace), str(value)),
            ref_kinds=ref_kinds,
            page=page,
        )
    else:
        # A half-given pair (``?namespace=`` without ``value=``, or the
        # reverse) has no stored tag to pivot on — land on the tag
        # leaderboard, the nearest Drive equivalent.
        target = "/drive?k=tag"
    return RedirectResponse(url=target, status_code=302)


@router.post("/delete")
async def delete_tag(
    request: Request,
    namespace: str = Form(...),
    value: str = Form(...),
    q: str = Form(""),
    back: str = Form(""),
) -> Response:
    """Wipe one tag from the entire cluster.

    ``DELETE FROM tags`` — the FK on ``ref_tags.tag_id`` is
    ``ON DELETE CASCADE``, so every ref carrying the tag is unhooked
    in the same statement. Protected (closed-vocab) namespaces refuse
    the operation; per-ref removal via the standard ``tag`` verb is
    still available for those. Core taggings are removed through Content
    in the same transaction, including retired records. On a copied
    database the old tables refuse writes, so only core taggings change.

    Each core record passes the gate first (gr8888536): check_read, then
    one check_write per kind per page of 1000. A record the caller may not
    change keeps the tag, and the answer is a 403 page that counts what
    was removed and what was kept, by reason. A read-only server refuses
    before anything changes.

    ``back`` returns to the page the button was posted from (the
    drive's tag rows pass the current filtered URL); ``q`` is the
    legacy search-box query — folded into the ``/drive?k=tag`` landing
    when no ``back`` rides along.
    """
    name = value if namespace in {"OPEN", "FLAG"} else f"{namespace}:{value}"
    # Core stores one flat name: an OPEN or FLAG value spelled with a
    # protected prefix names that protected tag (gr8888536 review).
    prefix, colon, _ = name.partition(":")
    if namespace in _PROTECTED_NAMESPACES or (
        colon and prefix in _PROTECTED_NAMESPACES
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"tag {name!r} is in a protected namespace; use the standard "
                f'create {{"path": "<kind>/tag", "id": "<id>", "remove": ["<tag>"]}} verb to drop it from a specific ref'
            ),
        )
    store = get_store(request)
    hub = get_runtime(request).hub
    copied = bool(getattr(hub, "copied_database", False))

    def delete(name: str) -> tuple[str, int, Counter[str]]:
        from precis.content import bind, core_kinds, gate
        from precis.runtime.dispatch import request_actor

        removed = 0
        kept: Counter[str] = Counter()
        with human_write_context(request):
            enabled = core_kinds()
            # Resolve the viewer and judge the caller before borrowing the
            # write connection: a run that may not write changes nothing.
            viewer = web_viewer(store) if enabled else None
            who = gate.principal(viewer=viewer) if enabled else None
            if who is not None and who.read_only:
                raise Denied(
                    "this server is read-only; no tag was removed",
                    next="remove the tag from a server that may write",
                )
            with store.pool.connection() as conn, conn.transaction():
                if not copied:
                    conn.execute(
                        "DELETE FROM tags WHERE namespace = %s AND value = %s",
                        (namespace, value),
                    )
                if who is not None and name and not name.startswith(":"):
                    if name.endswith(":"):
                        name += "unnamed"
                    content = bind(conn, actor=request_actor(), viewer=viewer)
                    found: list[Record] = []
                    offset = 0
                    while True:
                        rows = content.find(
                            tags=[name], retired=True, limit=1000, offset=offset
                        )
                        assert isinstance(rows, list)
                        found.extend(rows)
                        if len(rows) < 1000:
                            break
                        offset += len(rows)
                    # Collect before removing: mutation would shift later offsets.
                    doors = _doors(hub, enabled) if found else {}
                    for start in range(0, len(found), 1000):
                        page = found[start : start + 1000]
                        ids = _writable(who, content, page, doors, name, kept)
                        if ids:
                            content.tag(ids, remove=[name])
                            removed += len(ids)
            # Drop the cached roster only after both layouts commit.
            _bust_tag_caches(conn)
        return name, removed, kept

    name, removed, kept = await asyncio.to_thread(delete, name)
    if kept:
        reasons = "\n".join(
            f"  {count} × {reason}" for reason, count in sorted(kept.items())
        )
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "title": f"Tag {name} kept on {sum(kept.values())} records",
                "detail": (
                    f"Removed {name} from {removed} records. These records "
                    f"are not yours to change here and keep it:\n{reasons}"
                ),
                "status": 403,
            },
            status_code=403,
        )
    pairs: list[tuple[str, str]] = [("k", "tag")]
    if q.strip():
        pairs.append(("q", q.strip()))
    # ``back`` is caller-supplied — the gr541794 open-redirect guard
    # (``/\host`` collapses to ``//host`` in the browser) before it can
    # become the 303's Location.
    target = _safe_local_redirect(back, "/drive?" + urlencode(pairs))
    return RedirectResponse(url=target, status_code=303)


def _doors(hub: Any, kinds: Iterable[str]) -> dict[str, ContentHandler]:
    """The door that serves each record type on this surface, by type.

    Only the doors the hub booted: a kind it left out (disabled at boot, or
    not loaded here) has none, so its records count as not served. Nothing
    is constructed or registered on the hub (gr8888536 review).
    """
    from precis.content.handler import ContentHandler

    doors: dict[str, ContentHandler] = {}
    for kind in sorted(kinds):
        door = hub.handler_for(kind)
        if not isinstance(door, ContentHandler):
            continue
        for record_type in (door.type, door.comment_type):
            if record_type is not None:
                doors[record_type] = door
    return doors


def _writable(
    who: Principal,
    content: Content,
    page: Sequence[Record],
    doors: Mapping[str, ContentHandler],
    name: str,
    kept: Counter[str],
) -> list[int]:
    """The ids of one page the gate lets this caller untag; counts the rest.

    Each kind's records pass check_read (served here, on this surface,
    admitted by the credential, the owner's own in an owner-private kind)
    and then one check_write per kind for the page, under that kind's tag
    rules. A record that fails either keeps the tag, counted by reason in
    ``kept``.
    """
    from precis.content import gate

    by_type: dict[str, list[Record]] = {}
    for row in page:
        if row.type in doors:
            by_type.setdefault(doors[row.type].type, []).append(row)
        elif gate.nameable(who, row):
            kept[f"{row.type}: not served here"] += 1
        else:
            # Naming the type would tell the caller what another owner keeps.
            kept[gate.HIDDEN] += 1
    ids: list[int] = []
    for kind, rows in by_type.items():
        door = doors[kind]
        masks = gate.check_read(who, rows, door=door)
        readable = []
        for row, mask in zip(rows, masks, strict=True):
            if mask is None:
                readable.append(row)
            else:
                kept[mask] += 1
        if not readable:
            continue
        try:
            gate.check_write(
                who,
                gate.Write("tag", subjects=readable, remove=[name]),
                door=door,
                content=content,
            )
        except PrecisError as error:
            kept[f"{kind}: {error}"] += len(readable)
            continue
        ids.extend(row.id for row in readable)
    return ids
