"""The focus page — ``/eye/<handle>``: the fisheye ladder in the browser.

``docs/backlog/fisheye-everywhere.md`` in-scope 4. Renders the same text
the MCP ``get(id=<handle>, extent=<rung>)`` returns, through the same
dispatcher (so every kind the ladder covers — and every refusal — is the
agent's, not a second renderer), with every handle in it linked to its own
focus page. It renders, it does not act: the ``focus`` verb and the
render→act loop stay in ``context-navigation.md`` §8; the picture (radial SVG,
``/graph/<kind>/<id>``) is ``web-graph-navigation.md``'s and the two
cross-link. The one write is the owner's own walk: each authenticated focus
render appends a per-login row (handle, kind, previous handle, UTC ts — no
query text or content) so /learning can show "your recent walk"
(gr743231, :mod:`precis.eye_visits`).

* ``GET /eye/`` — a box that takes a handle (``me4641``, ``pc13234``,
  ``sk:precis-get-help``) or a query. A handle redirects to its focus; a
  query runs the cross-kind ``search`` and shows the hits with their
  handles linked, so one click focuses the hit.
* ``GET /eye/{handle}?extent=<rung>&q=<kind:label>&kind=<csv>&space=<csv>``
  — the focus. The rung defaults to ``fisheye+1hop`` (the neighbourhood,
  which is the point of the page); the ladder is a row of links; ``q=``
  expands one second-hop group at ``fisheye+2hop``, as on the MCP door.
  ``kind=``/``space=`` narrow every ring — by neighbour kind and the
  ``SPACE:`` tag axis (``fisheye-everywhere.md`` in-scope 1), parsed by
  the same :mod:`precis_web.graph_filters` the ``/graph`` pages read —
  the URL is the state and the chips above the body reflect it.

The header carries one "up" link: the node the focus hangs on, read from
``utils/refeye.py::UP_RELATIONS`` via ``resolve_up`` — the same table the
``/graph`` focus page's zoom-out reads — or shown disabled with the rule's
reason (``web-graph-navigation.md`` item 7). Like ``/graph``, the focus
resolves ``include_deleted``: a soft-deleted focus 404s its body on
``[error:Gone]`` but keeps its up link to a live far end.
"""

from __future__ import annotations

import html
import logging
import re
import time
from collections.abc import Collection
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from precis import profiles
from precis.eye_visits import EyeVisitStore
from precis.handlers._eye import EYE_LADDER, is_eye_view
from precis.mcpd.calls import extract
from precis.mcpd.verbcall import render_verb
from precis.user_context import user_scope
from precis.users import WebUser
from precis.utils import handle_registry
from precis.utils.eye_render import _TREE_KINDS
from precis.utils.refeye import resolve_up
from precis_web.auth import current_user
from precis_web.deps import await_dispatch, get_store, templates, timed_response
from precis_web.graph_filters import parse_kind_filter, parse_space_filter
from precis_web.linkify import _anchor_html
from precis_web.ref_urls import ref_url

router = APIRouter(prefix="/eye", tags=["eye"])
log = logging.getLogger(__name__)

#: The rung the page opens on: the neighbourhood is why one comes here.
DEFAULT_EXTENT = "fisheye+1hop"

#: A skill eye's handle form (``handlers.skill``'s slug addressing).
_SKILL_PREFIX = "sk:"

#: One pass over every linkable token in rendered eye text
#: (structure-workspaces 2e): a ``~``/``#a<El><n>`` focus handle, a
#: ``sk:<slug>`` skill handle, or a plain universal handle. The single
#: alternation keeps ``st7~aC12`` one link — a multi-pass linkifier used
#: to nest an ``<a>`` on the base inside it. The ``~`` focus allows the
#: selector alphabet (``: / ( ) [ ] , ! * + - _ .``) but not trailing
#: sentence punctuation (stripped below); the ``#`` focus requires the
#: legacy atom shape or a numeric atom address on a structure handle
#: (``st7#12``, ``st7#Al12`` — a display name resolves the same atom),
#: so ``issue#5`` and ``c#1`` stay text.
#: A ``/`` boundary keeps tokens out of URL path segments
#: (``/eye/td573348`` in a pasted URL stays text). A token admitted on
#: its own boundary may carry ``/<handle>`` tails — a handle chained
#: off a handle (``gr592999/gr592563``, gr594855); a ``/`` after
#: anything else stays the path guard, so ``/2026/gr592563`` in a URL
#: keeps ``gr592563`` text.
_TOKEN_IN_TEXT = re.compile(
    r"(?<![\w/:.-])("
    r"sk:[a-z0-9][a-z0-9-]*"
    r"|[a-z0-9][a-z0-9-]*~[A-Za-z0-9_.#:/()\[\],!*+-]+"
    r"|[a-z0-9][a-z0-9-]*#a[A-Z][a-z]?\d+"
    r"|st\d+#(?:[A-Z][a-z]?)?\d+"
    r"|[a-z]{2}\d+"
    r")((?:/[a-z]{2}\d+)*)(?![\w-])"
)

#: A ``fisheye+2hop`` count line as rendered (already HTML-escaped) by
#: ``eye_render._second_hop``: "  12 paper via cites". The label may read
#: ``&lt;-rel`` for an inbound edge with no inverse name.
_SECOND_HOP_LINE = re.compile(r"(?m)^  (≥?\d+) ([a-z][a-z0-9-]*) via (\S+)[ \t]*$")

#: The ``… +N more · get(…)`` overflow hint as rendered (already
#: linkified) by ``eye_render._render_first_hop`` —
#: ``_more_hint_factory``'s scoped re-read for a capped 1-hop group, and
#: the hub-member listing's ``q='contains'`` line (gr520244: the hint
#: text was there but dead — no link). Matches whatever anchor
#: ``linkify_handles`` wrapped around the handle inside ``id='…'`` —
#: today the Alpine/htmx popover span, so the pattern walks the markup
#: lazily to the first ``>handle</a>`` rather than naming the anchor's
#: attributes (they grow: gr575024 added the hover-preview fetch).
_MORE_HINT = re.compile(
    r"(?P<more>… \+\d+ more) · get\(kind='[^']*', "
    r"id='.*?>(?P<handle>[^<]+)</a>.*?', "
    r"extent='(?P<extent>[^']*)', q='(?P<label>[^']*)'\)"
)

#: The head of the same overflow line in the new call form: ``… +N more · ``
#: then ``get {"path": "<kind>/get", "id": "<handle>", "extent": "…",
#: "q": "<label>"}``. The call is read with ``precis.mcpd.calls.extract``
#: from the tag-stripped, unescaped rest of the line
#: (:func:`_more_hint_call`), not matched here.
_MORE_HEAD = re.compile(r"(?P<more>… \+\d+ more) · ")

#: One markup token: a whole hover-popover wrapper (``_anchor_html``'s
#: ``<span x-data=…><a …>handle</a><template …>…</template></span>``, read
#: as its handle text), a tag, an entity, or one character.
_MARKUP_TOKEN = re.compile(
    r"<span x-data=.*?</template></span>|<[^>]*>|&#?\w+;|[^<&]|[<&]"
)

#: The handle text inside a popover wrapper.
_WRAPPED_TEXT = re.compile(r">([^<>]*)</a>")

#: A rendered ``[ns:value]`` tag chip (gr575024). ``tag_chips`` renders a
#: closed tag as ``ns:value`` and an ``OPEN``/``FLAG`` chip as its bare
#: value — a bare chip has no colon and is left alone, since ``[todo]``
#: kind chips read identically. The value half keeps ``:``/``/`` so an
#: ``OPEN`` value that itself carries a colon (``project:precis``) is
#: taken whole; a ``:``-less or ``/``-leading tail (``[https://x]``)
#: can't start it. ``[error:…]`` is the dispatcher's error marker, not a
#: tag — filtered in ``_chip_link`` so error bodies stay honest. A
#: trailing ``(`` means a markdown-style ``[x](y)``, not a chip.
_TAG_CHIP = re.compile(
    r"\[(?P<tag>[A-Za-z_*][A-Za-z0-9_.*+~-]*:[A-Za-z0-9][A-Za-z0-9_.*+~:/-]*)\]"
    r"(?!\()"
)


def _eye_href(
    handle: str,
    extent: str = DEFAULT_EXTENT,
    *,
    kinds: frozenset[str] | None = None,
    spaces: frozenset[str] | None = None,
) -> str:
    href = f"/eye/{quote(handle, safe=':~')}?extent={quote(extent, safe='')}"
    if kinds:
        href += "&kind=" + quote(",".join(sorted(kinds)), safe="")
    if spaces:
        href += "&space=" + quote(",".join(sorted(spaces)), safe="")
    return href


def _preview_url(seg: str) -> str | None:
    """The hover-popover fragment a handle anchor fetches on first hover
    (gr575024): ``/preview/<kind>/<pk>`` for a record handle,
    ``/preview/chunk/<handle>`` for a chunk handle (the route resolves
    every universal chunk code). ``~``/``#`` focus tokens preview their
    base (``st7~aC12`` → ``st7``'s card — the selector is a position, not
    a thing). ``None`` for ``sk:<slug>`` (the skill eye's own handle
    form — not ref-addressable) and anything the registry can't parse."""
    if seg.startswith(_SKILL_PREFIX):
        return None
    base = re.split(r"[~#]", seg, maxsplit=1)[0]
    parsed = handle_registry.parse(base)
    if parsed is None:
        return None
    kind, is_chunk, pk = parsed
    if is_chunk:
        return f"/preview/chunk/{quote(base, safe='')}"
    return f"/preview/{kind}/{pk}"


def _chip_link(m: re.Match[str]) -> str:
    """One ``[ns:value]`` chip → an anchor to the tag view, with the same
    hover-popover slot a handle carries: the card fetched on demand
    (``/preview/tag``) is the count the mouseover asks for (gr575024).
    ``/tags/refs?tag=`` takes the chip text verbatim and resolves the
    closed-vs-OPEN ambiguity server-side — the renderer can't (an
    ``OPEN`` chip's bare value may itself carry a colon)."""
    inner = m.group("tag")
    if inner.startswith("error:"):
        return m.group(0)  # the dispatcher's ``[error:…]`` marker, not a tag
    q = quote(inner, safe="")
    return _anchor_html(
        href=f"/tags/refs?tag={q}",
        preview_url=f"/preview/tag?text={q}",
        label=m.group(0),
        anchor_cls="eye-handle text-info underline",
        target="_self",
    )


def linkify_handles(
    text: str,
    *,
    extent: str = DEFAULT_EXTENT,
    kinds: frozenset[str] | None = None,
    spaces: frozenset[str] | None = None,
    exclude: Collection[str] | None = None,
) -> str:
    """HTML-escape ``text`` and turn every handle it names into a link to
    that handle's focus page at ``extent`` — the active ring filter
    (``kinds``/``spaces``) rides the URL so a click keeps the narrowed
    view. Linked handles (and ``[ns:value]`` tag chips) carry the shared
    Alpine/htmx hover-popover slot — a mouseover with a delay fetches the
    card on demand (gr575024): ``/preview/<kind>/<pk>`` or
    ``/preview/chunk/<h>`` for a handle, ``/preview/tag`` for a chip.
    Pure text transform (no store): a handle that does not parse —
    ``ab12`` with no such code — is left as text, so a false positive
    costs a plain word, never a dead link. ``exclude`` names handles
    that must stay text (the quest page's self-handle — the page already
    links it once); an excluded handle still counts as live inside a
    ``/``-chain."""

    def _link(m: re.Match[str]) -> str:
        # A match is a head token plus its chained ``/<handle>`` tails
        # (group 2 — ``gr592999/gr592563``). Each segment links only
        # while the chain stays live: a segment that is not a handle
        # ends it, so text after ``foo/zz99`` stays a path tail.
        segs = [m.group(1)] + m.group(2).split("/")[1:]
        # Sentence punctuation clinging to a focus handle
        # (``hcol-a2~p#aC12,``) is not part of the link; a trailing ``)``
        # only splits when it never opened — ``~p/w3/(2,1,A)` legitimately
        # ends on it.
        h = segs[-1].rstrip(",.;")
        while h.endswith(")") and h.count(")") > h.count("("):
            h = h[:-1]
        tail = segs[-1][len(h) :]
        if not h:
            return m.group(0)
        segs[-1] = h
        out: list[str] = []
        live = True
        for seg in segs:
            if live and exclude and seg in exclude:
                out.append(seg)  # a real handle — stays text, chain stays live
                continue
            if live and (
                seg.startswith(_SKILL_PREFIX)
                or "~" in seg
                or "#" in seg
                or handle_registry.parse(seg) is not None
            ):
                href = _eye_href(seg, extent, kinds=kinds, spaces=spaces)
                preview = _preview_url(seg)
                if preview is None:
                    out.append(
                        f'<a class="eye-handle text-info underline" '
                        f'href="{href}">{seg}</a>'
                    )
                else:
                    out.append(
                        _anchor_html(
                            href=href,
                            preview_url=preview,
                            label=seg,
                            anchor_cls="eye-handle text-info underline",
                            target="_self",
                        )
                    )
            else:
                live = False  # ``sp2``/``zz9``-shaped non-handles stay text
                out.append(seg)
        return "/".join(out) + tail

    escaped = html.escape(text, quote=False)
    return _TAG_CHIP.sub(_chip_link, _TOKEN_IN_TEXT.sub(_link, escaped))


def _tree_root_handle(request: Request, target: dict[str, Any]) -> str | None:
    """For a whole-draft/plan record handle (``dr<id>`` / ``po<id>``) — no
    eye of its own, the tree kind focuses one section — return the root
    section's chunk handle so ``/eye/dr<id>`` lands on it instead of
    dead-ending on the MCP ``Unsupported`` (gr489478). ``None`` for a
    non-tree target, a dead ref or an empty tree (the dispatch error page
    then says what happened)."""
    parsed = handle_registry.parse(str(target.get("id") or ""))
    if parsed is None or parsed[1] or parsed[0] not in _TREE_KINDS:
        return None
    kind, _is_chunk, pk = parsed
    ref = get_store(request).get_ref(kind=kind, id=pk)
    if ref is None:
        return None
    order = get_store(request).drafts.reading_order(int(ref.id), kind=kind)
    if not order:
        return None
    return handle_registry.format_handle(kind, int(order[0].chunk_id), chunk=True)


def _linkify_second_hop(
    body_html: str,
    handle: str,
    extent: str,
    *,
    kinds: frozenset[str] | None = None,
    spaces: frozenset[str] | None = None,
) -> str:
    """Make each ``fisheye+2hop`` count line a link to that group's
    expansion — ``?q=<kind>:<label>`` on the same rung, carrying the
    active ring filter (gr489577). Other rungs render no count lines, so
    the pass is a no-op off ``fisheye+2hop`` anyway; gating on it keeps
    the intent legible."""
    base = extent[: -len("+recall")] if extent.endswith("+recall") else extent
    if base != "fisheye+2hop":
        return body_html

    def _sub(m: re.Match[str]) -> str:
        kind, label = m.group(2), html.unescape(m.group(3))
        href = _eye_href(handle, extent, kinds=kinds, spaces=spaces)
        href += "&q=" + quote(f"{kind}:{label}", safe="")
        return (
            f'  <a class="eye-handle text-info underline" href="{href}">'
            f"{m.group(0).strip()}</a>"
        )

    return _SECOND_HOP_LINE.sub(_sub, body_html)


def _linkify_more_hints(
    body_html: str,
    *,
    kinds: frozenset[str] | None = None,
    spaces: frozenset[str] | None = None,
) -> str:
    """Wrap the ``… +N more`` head of a capped-group overflow line in a
    link to the group's own expansion — the ``get(…, q='<label>')`` call
    the line already prints, made clickable (gr520244). Runs AFTER
    :func:`linkify_handles` (it matches the anchor that pass wrapped
    around the hint's handle); the rest of the line stays text so the
    agent-facing call remains visible. The link keeps the ring filter;
    the rung comes from the hint itself (``fisheye+1hop``)."""

    def _link(handle: str, extent: str, label: str, more: str) -> str:
        href = _eye_href(handle, extent, kinds=kinds, spaces=spaces)
        href += "&q=" + quote(label, safe="")
        return f'<a class="eye-handle text-info underline" href="{href}">{more}</a>'

    def _sub(m: re.Match[str]) -> str:
        return _link(
            m.group("handle"),
            m.group("extent"),
            html.unescape(m.group("label")),
            m.group("more"),
        )

    body_html = _MORE_HINT.sub(_sub, body_html)
    out: list[str] = []
    pos = 0
    for head in _MORE_HEAD.finditer(body_html):
        if head.start() < pos:
            continue
        hint = _more_hint_call(body_html[head.end() :])
        if hint is None:
            continue
        handle, extent, label, consumed = hint
        out.append(body_html[pos : head.start()])
        out.append(_link(handle, extent, label, head.group("more")))
        pos = head.end() + consumed
    out.append(body_html[pos:])
    return "".join(out)


def _more_hint_call(markup: str) -> tuple[str, str, str, int] | None:
    """The new-form scoped re-read at the start of ``markup`` (the rest of
    an overflow line, escaped and possibly linkified): ``(handle, extent,
    label, consumed)`` where ``consumed`` is how many markup characters the
    call covers; ``None`` when it does not start with a ``get`` call that
    names an id, an extent and a label."""
    plain: list[str] = []
    ends: list[int] = []  # markup offset after each plain character
    pos = 0
    for tok in _MARKUP_TOKEN.finditer(markup.split("\n", 1)[0]):
        pos = tok.end()
        text = tok.group()
        if text.startswith("<span x-data="):
            inner = _WRAPPED_TEXT.search(text)
            text = html.unescape(inner.group(1)) if inner else ""
        elif text.startswith("<"):
            continue
        else:
            text = html.unescape(text)
        for ch in text:
            plain.append(ch)
            ends.append(pos)
    found = extract("".join(plain), ("get",))
    if not found:
        return None
    (start, end), _tool, _path, params = found[0]
    ident, extent, label = params.get("id"), params.get("extent"), params.get("q")
    if start != 0 or not all(isinstance(v, str) for v in (ident, extent, label)):
        return None
    return str(ident), str(extent), str(label), ends[end - 1]


def _handle_target(handle: str, store: Any = None) -> dict[str, Any] | None:
    """The ``get`` args that focus ``handle``, or ``None`` when it is not a
    handle at all (a query). ``~``/``#`` focus forms (``st7~aC12``,
    ``hcol-a2~p#C12``, ``st7#12`` — a stored ``a<El><n>`` key resolves
    the same atom) route by their base: the decimal
    handle's kind, else an ``se``/``structure`` slug when ``store`` is
    given (structure-workspaces 2e)."""
    h = handle.strip()
    if h.startswith(_SKILL_PREFIX):
        return {"kind": "skill", "id": h[len(_SKILL_PREFIX) :]}
    if "~" in h or "#" in h:
        base = re.split(r"[~#]", h, maxsplit=1)[0]
        normalized = handle_registry.normalize(base)
        parsed = handle_registry.parse(normalized)
        if parsed is not None:
            return {"kind": parsed[0], "id": h, "page_ref": normalized}
        if store is not None:
            for kind in ("se", "structure"):
                try:
                    ref = store.get_ref(kind=kind, id=base)
                    if ref is not None:
                        return {
                            "kind": kind,
                            "id": h,
                            "page_ref": handle_registry.format_handle(kind, ref.id),
                        }
                except Exception:
                    continue
        return None
    normalized = handle_registry.normalize(h)
    if handle_registry.parse(normalized) is not None:
        # kind= from the code so a dead handle is still routed to its kind's
        # eye (NotFound/Gone) rather than falling through to slug inference.
        kind, _is_chunk, _pk = handle_registry.parse(normalized) or ("", False, 0)
        return {"kind": kind, "id": normalized}
    return None


def _reader_url(handle: str) -> str | None:
    """The native reader for a record handle, for the "open" link."""
    parsed = handle_registry.parse(handle)
    if parsed is None or parsed[1]:
        return None
    return ref_url(parsed[0], parsed[2])


def _ladder(
    handle: str,
    extent: str,
    *,
    kinds: frozenset[str] | None = None,
    spaces: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    base = extent[: -len("+recall")] if extent.endswith("+recall") else extent
    recall = extent != base
    rungs = [
        {
            "label": r,
            "href": _eye_href(
                handle,
                r + ("+recall" if recall else ""),
                kinds=kinds,
                spaces=spaces,
            ),
            "on": r == base,
        }
        for r in EYE_LADDER
    ]
    rungs.append(
        {
            "label": "+recall",
            "href": _eye_href(
                handle,
                base if recall else f"{base}+recall",
                kinds=kinds,
                spaces=spaces,
            ),
            "on": recall,
        }
    )
    return rungs


def _filter_chips(
    handle: str,
    extent: str,
    *,
    kinds: frozenset[str] | None,
    spaces: frozenset[str] | None,
) -> list[dict[str, str]]:
    """One chip per active ring-filter value, each a link to the same page
    minus that value (the URL is the state, the chips reflect it). A
    trailing ``clear`` chip drops every axis when more than one is on."""
    on_kinds = kinds or frozenset()
    on_spaces = spaces or frozenset()
    chips = [
        {
            "label": f"kind:{k}",
            "href": _eye_href(
                handle, extent, kinds=on_kinds - {k} or None, spaces=spaces
            ),
        }
        for k in sorted(on_kinds)
    ]
    chips += [
        {
            "label": f"space:{s}",
            "href": _eye_href(
                handle, extent, kinds=kinds, spaces=on_spaces - {s} or None
            ),
        }
        for s in sorted(on_spaces)
    ]
    if len(chips) > 1:
        chips.append({"label": "clear", "href": _eye_href(handle, extent)})
    return chips


def _up_link(
    request: Request,
    target: dict[str, Any],
    extent: str,
    *,
    kinds: frozenset[str] | None = None,
    spaces: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """The header's "up" link under :data:`refeye.UP_RELATIONS`:
    ``{"href", "handle", "label", "rel", "others", "more"}`` when the focus
    hangs on a node, else ``{"reason"}`` (the rule's own for a disabled
    kind, a skill handle's, or which relations were tried). A chunk focus
    (``pc<id>``) hangs on its owning *record* — the ref the chunk belongs
    to, resolved through :meth:`store.resolve_handle` — with ``rel``
    ``"record"`` (gr520288: "zoom out from its record" made actionable).
    The focus resolves ``include_deleted`` like the ``/graph`` page's
    zoom-out — a soft-deleted focus keeps its up link; :func:`resolve_up`
    still wants a live far end. ``None`` for a ref that doesn't exist —
    the body already says so. The link keeps the rung and the ring
    filter."""
    store = get_store(request)
    if target["kind"] == "skill":
        return {"reason": resolve_up(store, "skill", 0)["reason"]}
    parsed = handle_registry.parse(str(target["id"]))
    if parsed is None:
        return None
    kind, is_chunk, pk = parsed
    # Another owner's profile is a missing ref here too (gr490266): no
    # up link, no title — on the focus itself or on an up target.
    user = current_user(request)
    login = user.login if user is not None else None
    if is_chunk:
        resolved = store.resolve_handle(str(target["id"]))
        if resolved is None:
            return None
        ref = store.get_ref(
            kind=resolved.kind, id=resolved.ref_id, include_deleted=True
        )
        if ref is None or not profiles.visible_to(ref, login):
            return None
        record_handle = handle_registry.format_handle(ref.kind, int(ref.id))
        return {
            "handle": record_handle,
            "label": ref.title or "",
            "href": _eye_href(record_handle, extent, kinds=kinds, spaces=spaces),
            "rel": "record",
            "others": [],
            "more": 0,
        }
    ref = store.get_ref(kind=kind, id=pk, include_deleted=True)
    if ref is None or not profiles.visible_to(ref, login):
        return None
    up = resolve_up(store, kind, pk, parent_id=ref.parent_id)
    if up["target"] is None or not profiles.visible_to(up["target"], login):
        return {"reason": up["reason"] or "no live up link"}

    def _card(r: Any) -> dict[str, str]:
        h = handle_registry.format_handle(r.kind, int(r.id))
        return {
            "handle": h,
            "label": r.title or "",
            "href": _eye_href(h, extent, kinds=kinds, spaces=spaces),
        }

    return {
        **_card(up["target"]),
        "rel": up["rel"],
        "others": [_card(r) for r in up["others"] if profiles.visible_to(r, login)],
        "more": up["n_others"] - len(up["others"]),
    }


@router.get("/", response_class=HTMLResponse)
async def eye_index(request: Request, q: str | None = None) -> Any:
    """The box: a handle redirects to its focus, a query shows hits."""
    hits: str | None = None
    error: str | None = None
    if q and q.strip():
        if _handle_target(q, store=get_store(request)) is not None:
            return RedirectResponse(_eye_href(q.strip()), status_code=303)
        body, is_error = await await_dispatch(request, "search", {"q": q.strip()})
        if is_error:
            error = body
        else:
            hits = linkify_handles(body)
    return templates.TemplateResponse(
        request,
        "eye/index.html.j2",
        {"q": q or "", "hits": hits, "error": error, "ladder": EYE_LADDER},
    )


def _record_walk(
    request: Request,
    user: WebUser,
    handle: str,
    kind: str,
    *,
    opened_handle: str | None,
) -> None:
    """Append this login's walk step (gr743231) — best-effort, never fatal.

    Runs on a worker thread after the dispatch read; a ledger failure must
    not turn a rendered focus into an error page, so every exception is
    logged and swallowed. The row carries handles only — no query text, no
    rendered content — and :func:`current_user` being ``None`` (auth off)
    means the caller never reaches here, so nothing is written."""
    try:
        with user_scope(user.id):
            EyeVisitStore(get_store(request)).record(handle=handle, kind=kind)
    except Exception:
        log.warning("eye walk record failed for %r", user.login, exc_info=True)
    if opened_handle is not None:
        try:
            store = get_store(request)
            ref_id = store.drive_read_ref_id(kind, opened_handle)
            if ref_id is not None:
                store.record_open(user.id, ref_id, attribution="human")
        except Exception:
            log.debug("Drive eye open record failed", exc_info=True)


@router.get("/{handle:path}", response_class=HTMLResponse)
async def eye_focus(
    request: Request,
    handle: str,
    extent: str = DEFAULT_EXTENT,
    q: str | None = None,
    kind: str = "",
    space: str = "",
) -> Any:
    """The focus page for one handle at one rung, optionally narrowed by
    ``kind=``/``space=`` ring filters."""
    t0 = time.monotonic()
    target = _handle_target(handle, store=get_store(request))
    if target is None:
        return timed_response(
            request,
            templates.TemplateResponse(
                request,
                "error.html.j2",
                {
                    "title": "Not a handle",
                    "status": 404,
                    "detail": f"{handle!r} is not a universal handle (me4641, pc13234, sk:<slug>)",
                },
                status_code=404,
            ),
            t0,
        )
    extent = extent.strip() or DEFAULT_EXTENT
    if not is_eye_view(extent):
        return timed_response(
            request,
            templates.TemplateResponse(
                request,
                "error.html.j2",
                {
                    "title": "Unknown rung",
                    "status": 400,
                    "detail": f"extent={extent!r}; the ladder is {', '.join(EYE_LADDER)}, "
                    "optionally +recall",
                },
                status_code=400,
            ),
            t0,
        )
    try:
        kinds = parse_kind_filter(kind)
        spaces = parse_space_filter(space)
    except ValueError as e:
        return timed_response(
            request,
            templates.TemplateResponse(
                request,
                "error.html.j2",
                {"title": "Bad ring filter", "status": 400, "detail": str(e)},
                status_code=400,
            ),
            t0,
        )
    root = _tree_root_handle(request, target)
    if root is not None:
        href = _eye_href(root, extent, kinds=kinds, spaces=spaces)
        if q:
            href += "&q=" + quote(q, safe="")
        return timed_response(request, RedirectResponse(href, status_code=303), t0)
    page_ref = target.pop("page_ref", target["id"])
    args: dict[str, Any] = {**target, "extent": extent}
    if q:
        args["q"] = q
    ring: dict[str, list[str]] = {}
    if kinds:
        ring["kinds"] = sorted(kinds)
    if spaces:
        ring["space"] = sorted(spaces)
    if ring:
        args["ring"] = ring
    # The call the page runs, shown in its header. ``_handle_target`` returns
    # a target only for a handle whose kind it knows (a decimal code, an
    # ``sk:`` skill, or a ``~``/``#`` form on a known base), so ``kind`` is
    # always set here and the call is never the ``<kind>`` placeholder.
    call_args = dict(args)
    call_text = render_verb("get", call_args.pop("kind"), **call_args)
    body, is_error = await await_dispatch(request, "get", args)
    status = 200
    if is_error:
        first = body.splitlines()[0] if body else ""
        status = 404 if "[error:NotFound]" in first or "[error:Gone]" in first else 200
    canonical = handle.strip()
    user = current_user(request)
    if user is not None:
        await run_in_threadpool(
            _record_walk,
            request,
            user,
            canonical,
            str(target["kind"]),
            opened_handle=None if is_error else str(page_ref),
        )
    return timed_response(
        request,
        templates.TemplateResponse(
            request,
            "eye/focus.html.j2",
            {
                "handle": canonical,
                "call": call_text,
                "highlight_page_ref": page_ref,
                "extent": extent,
                "q": q or "",
                "body": _linkify_second_hop(
                    _linkify_more_hints(
                        linkify_handles(
                            body, extent=extent, kinds=kinds, spaces=spaces
                        ),
                        kinds=kinds,
                        spaces=spaces,
                    ),
                    canonical,
                    extent,
                    kinds=kinds,
                    spaces=spaces,
                ),
                "is_error": is_error,
                "ladder": _ladder(canonical, extent, kinds=kinds, spaces=spaces),
                "chips": _filter_chips(canonical, extent, kinds=kinds, spaces=spaces),
                "ring": ring or None,
                "reader_url": _reader_url(canonical),
                # Computed even on a dispatch error: a Gone body is exactly
                # the soft-deleted focus that keeps its up link (/graph
                # parity); a missing ref still returns None inside.
                "up": _up_link(request, target, extent, kinds=kinds, spaces=spaces),
            },
            status_code=status,
        ),
        t0,
    )
