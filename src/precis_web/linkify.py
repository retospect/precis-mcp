"""Inline ``kind:ref`` linkifier for prose surfaces.

Scans rendered text for ``kind:slug``/``kind:#id``/``kind:N`` and
replaces each match with an anchor: hover (200ms grace) → htmx fetches a
preview card from ``/preview/{kind}/{id}`` into a sibling popover;
click → ``/r/{kind}/{id}`` redirects to the ref's canonical view (paper
viewer, todo dashboard focused, generic refs detail).

Input is **plain text**, HTML-escaped: callers pass raw store fields
(todo title, memory/conv body, console output) that may legitimately
contain ``<``/``>``/``&`` (e.g. planner placeholder syntax
``q='<title or DOI>'``). Only the generated anchor markup is HTML;
surrounding prose stays escaped so a literal ``<title>`` can't open a
real ``<title>`` element (flips the tokenizer to RAWTEXT, swallowing
the rest of the page incl. later ``<script>`` tags) or inject script
(stored XSS) — see ``test_untrusted_html_is_escaped``.

Pattern ``<kind>:<ref>``: ``kind`` lowercase ``[a-z][a-z0-9-]*``; ``ref``
is a slug ``[A-Za-z][A-Za-z0-9_-]*`` (no internal slashes — reserved for
path views, so LLM-emitted bare ``paper:slug~7`` falls through cleanly)
or an explicit numeric ``#?[0-9]+`` (``memory:6184``/``memory:#6184``).
Optional trailing ``~N`` (chunk address) rides into the anchor's URL
fragment; popover ignores it (chunk-level previews are a follow-on).

``kind`` validated lazily: every match renders as an anchor regardless
of registration; unknown kinds 404 on preview/redirect, popover renders
an "unknown kind" stub. No per-render dependency on the live ``Hub``.

Claim rendering (R2): an optional ``claims`` side-channel (frozenset of
Taproot hub-cite heads in the render window) renders a matching bracket
cite as a filled violet ``◆`` claim anchor (:func:`_render_claim_hub`,
click → ``/claim/<head>``, hover → ``/preview/claim/<head>``); ``None``
outside smartdraft/paper readers, so other surfaces render unchanged.
Rail-only drafts (``smartdraft.is_rail_only``, briefings) pre-strip resolved
cites from display text via :func:`strip_claim_cites` — no inline anchor,
the Claims rail still lists them.
Three sibling maps, precedence-ordered (a head can appear in only one in
practice, but ``refuted`` wins if it doesn't): ``pending_claims`` — head
resolves to a finding, not yet a hub — hollow muted-violet ``◇`` to the
finding. ``refuted_claims`` — head tagged ``STATUS:refuted``
(me690849 §"Refuted lifecycle") — filled
RED ``◆`` to the finding, wins over live/pending. ``hypothesis_claims`` —
hub has ``refs.meta.artifact_type == 'hypothesis'``
(docs/backlog/hypothesis-cites-render-not-stored.md) — fuchsia ``◈`` to
``/claim/<head>``, loses only to ``refuted_claims``. Nothing is stored
in the cite itself — status is derived at render time from the DB, same
living-cite discipline as ``STATUS:refuted``.
"""

from __future__ import annotations

import bisect
import re
import uuid
from collections.abc import Callable, Collection, Mapping
from html import escape, unescape

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markupsafe import Markup

from precis.utils import adsorbate_star, handle_registry
from precis.utils.handles import is_ambiguous_record_handle
from precis.utils.handles import is_handle as _is_handle

# Grammar moved to ``precis.utils.mentions`` so the write-time
# autolinker shares it (single source). Re-exported here under the
# historical private names every web call site already imports —
# ``_REF_PATTERN`` / ``_BARE_CONV_PATTERN`` / ``_BARE_PAPER_PATTERN``
# and the kind allowlists. See that module for the per-pattern notes.
from precis.utils.mentions import (
    AUTHORING_PATTERN as _AUTHORING_PATTERN,
)
from precis.utils.mentions import (
    BARE_BRACKET_REF_PATTERN as _BARE_BRACKET_REF_PATTERN,
)
from precis.utils.mentions import (
    BARE_CONV_PATTERN as _BARE_CONV_PATTERN,
)
from precis.utils.mentions import (
    BARE_HANDLE_PATTERN as _BARE_HANDLE_PATTERN,
)
from precis.utils.mentions import (
    BARE_PAPER_PATTERN as _BARE_PAPER_PATTERN,
)
from precis.utils.mentions import (
    DISPLAY_LINK_PATTERN as _DISPLAY_LINK_PATTERN,
)
from precis.utils.mentions import (
    DRAFT_CITE_PATTERN as _DRAFT_CITE_PATTERN,
)
from precis.utils.mentions import (
    LINKIFY_KINDS as _LINKIFY_KINDS,
)
from precis.utils.mentions import (
    LOW_SIGNAL_KINDS as _LOW_SIGNAL_KINDS,
)
from precis.utils.mentions import (
    PAGE_ANCHOR_HREF_RE,
    strip_page_anchor_links,
)
from precis.utils.mentions import (
    REF_PATTERN as _REF_PATTERN,
)
from precis.utils.table_data import parse_markdown_table
from precis_web.ref_urls import ref_url


def _render_anchor(
    kind: str, raw_id: str, chunk: str | None, *, label: str | None = None
) -> str:
    """Build the per-match anchor + sibling popover slot.

    The anchor's ``href`` points at ``/r/{kind}/{id}`` (the resolver
    redirector) so right-click → "Open in new tab" still works without
    needing JS. htmx + Alpine drive the hover preview.

    ``label`` overrides the visible text — used by the draft display-link
    form ``[text](kind:id)`` so the reader sees ``text``, not the raw
    handle. The href / preview target are unchanged.
    """
    safe_kind = escape(kind)
    # Strip a leading ``#`` from numeric refs so the URL path stays
    # clean: ``memory:#6184`` and ``memory:6184`` both route to
    # ``/r/memory/6184``.
    cleaned_id = raw_id.lstrip("#")
    safe_id = escape(cleaned_id)
    if label is not None:
        display = escape(label)
    else:
        display = f"{safe_kind}:{escape(raw_id)}"
        if chunk:
            display += escape(chunk)
    # The ``~suffix`` rides into the resolver as a query param so the
    # redirector can decide what to do per-kind (paper → PDF#page=N;
    # other kinds → ignore the suffix and land on the ref overview).
    suffix_q = ""
    if chunk:
        # ``chunk`` here is the regex group including the leading ``~``;
        # the resolver expects it without.
        suffix_q = f"?chunk={escape(chunk[1:])}"
    href = f"/r/{safe_kind}/{safe_id}{suffix_q}"
    # Carry the chunk into the preview too, so a ``paper:slug~N`` hover
    # shows chunk N's quote (not the paper's first chunk).
    return _anchor_html(
        href=href,
        preview_url=f"/preview/{safe_kind}/{safe_id}{suffix_q}",
        label=display,
    )


# Anchor CSS for the lighter external-link anchor (no hover popover).
_LINK_CLASS = "text-info-strong underline decoration-dotted hover:decoration-solid"


#: Default anchor styling for inline refs (chips override via anchor_cls).
_ANCHOR_CLS = "text-info-strong underline decoration-dotted hover:decoration-solid"

#: Compact-reader styling for a paper citation, split local vs external. A
#: *local* cite — a paper chunk we hold in the corpus — keeps the familiar
#: sky ``§``; an *external* cite — a paper we don't have ingested — pops amber
#: with a ``↗`` glyph, so a reader scanning the prose sees at a glance which
#: citations are grounded in a source they can open. ``local=None`` (every
#: non-draft call site) means "don't distinguish": local styling, unchanged.
_CITE_LOCAL_CLS = _ANCHOR_CLS
_CITE_EXTERNAL_CLS = "text-warning underline decoration-dotted hover:decoration-solid"

#: A Taproot claim-hub cite — a violet marker so it reads distinctly from a
#: sky ``§`` paper cite. Hover shows the claim + its evidence; click opens the
#: ``/claim`` page.
_CLAIM_ANCHOR_CLS = (
    "text-accent-strong underline decoration-dotted hover:decoration-solid"
)
_CLAIM_SIGIL = "◆"

#: A finding cite whose head resolves but ISN'T (yet) a hub — "claim in
#: chase, not yet canonical". Same violet family as a hub cite, muted, and
#: hollow rather than filled — the ◆/◇ pairing reads at a glance as
#: "landed" vs "still being chased" without a reader needing to hover.
_CLAIM_PENDING_ANCHOR_CLS = (
    "text-accent-faint underline decoration-dotted hover:decoration-solid"
)
_CLAIM_PENDING_SIGIL = "◇"

#: A finding cite whose head is tagged ``STATUS:refuted`` — the
#: do-not-repropose ledger (me690849
#: §"Refuted lifecycle"). Red, filled — "the claim as stated is dead" —
#: so every cite site turns red automatically the moment the underlying
#: finding is stamped refuted, with no per-surface rendering work. Wins
#: over both the live ``◆`` and pending ``◇`` renderings (see
#: :func:`_render_claim_hub`'s precedence check).
_CLAIM_REFUTED_ANCHOR_CLS = (
    "text-danger underline decoration-dotted hover:decoration-solid"
)
_CLAIM_REFUTED_SIGIL = "◆"

#: A finding cite whose head resolves to a hub marked ``refs.meta.
#: artifact_type == 'hypothesis'`` — a conjecture, not a finding
#: (docs/backlog/hypothesis-cites-render-not-stored.md). Distinct
#: fuchsia so it reads apart from every other cite family (sky paper, amber
#: external, violet claim, red refuted). Still a HUB — it carries
#: ``data-claim-head`` and links to ``/claim/<head>`` like the canonical
#: branch, since a hypothesis hub is a hub; only its epistemic status
#: differs. Loses to ``refuted_claims`` (a refuted hypothesis is dead
#: regardless of type) but wins over the plain canonical ``claims`` branch —
#: :func:`~precis_web.claim_render.claim_cite_head_sets` already carves a
#: hypothesis head out of ``claims`` so the two can never actually collide,
#: but the precedence is enforced here too, belt-and-suspenders.
_CLAIM_HYPOTHESIS_ANCHOR_CLS = (
    "text-fuchsia-strong underline decoration-dotted hover:decoration-solid"
)
_CLAIM_HYPOTHESIS_SIGIL = "◈"

#: Named window target for a paper citation (the claim-UX paper-at-position
#: behaviour): successive clicks on paper cites reuse ONE side window instead of
#: spawning a new tab per click, so a reader can keep the manuscript and the
#: cited paper open side-by-side. Only the compact ``§`` glyph cite
#: (:func:`_render_compact_cite`) and a paper-*chunk* (``pc<id>``) universal
#: handle get this — every other anchor keeps the ordinary ``target="_blank"``
#: (a fresh tab per ref).
_PAPER_WINDOW = "precis-paper"

#: The four reserved ``target`` keywords. A named window (anything NOT in this
#: set — e.g. ``precis-paper``) must NOT carry ``rel="noopener"``: per the HTML
#: spec noopener makes the browser treat any custom target name like ``_blank``,
#: so every click would spawn a fresh tab instead of reusing the one named
#: window (the whole point of :data:`_PAPER_WINDOW`). Reserved keywords keep
#: ``noopener`` — a fresh ``_blank`` tab should not get a live ``window.opener``
#: back into the manuscript. Named reuse is same-origin internal navigation, so
#: the retained opener is harmless.
_RESERVED_TARGETS = frozenset({"_blank", "_self", "_parent", "_top"})

#: Inline claim-hub cite grammar — the same heads + pins
#: :data:`precis.utils.pub_id_lookup.PLACEHOLDER_RE` mines, but with named
#: groups so :func:`_linkify_prose`'s dispatch stays a group-name check. It
#: sits AFTER the display-link pattern in :data:`_COMBINED_PATTERN` (so a
#: ``[method](target)`` display link whose text is six lowercase letters is
#: consumed whole first) and BEFORE the bare-bracket pattern (so a hub
#: ``[fi123]`` becomes a claim anchor rather than a generic finding anchor).
_CLAIM_CITE_PATTERN = re.compile(
    r"\[(?P<claimhead>(?:fi[0-9]+)|(?:[a-z2-7]{6}))"
    r"(?:(?P<claimop>[>+])(?P<claimpins>[a-z]{2}[0-9]+(?:,[a-z]{2}[0-9]+)*))?\]"
)


def strip_claim_cites(text: str, heads: Collection[str]) -> str:
    """Rail-only cite render: drop every ``[head]`` claim cite whose head is
    in ``heads`` (the resolved hub/pending/refuted/hypothesis heads) from
    display ``text``, with the whitespace before it, so no sigil, brackets or
    double space remain. The stored prose is untouched — the chunk-level
    ``cites`` edges and the Claims rail stay keyed on it. A cite-shaped
    bracket whose head isn't in ``heads`` is left for ordinary rendering."""
    if not text or not heads:
        return text
    wanted = set(heads)
    last = {"end": -1, "ls": False}  # previous removal: where it ended, line-start?

    def _sub(m: re.Match[str]) -> str:
        if m.group("claimhead") not in wanted:
            return m.group(0)
        at_line_start = (
            m.start() == 0
            or text[m.start() - 1] == "\n"
            or (last["end"] == m.start() and last["ls"])
        )
        last["end"], last["ls"] = m.end(), at_line_start
        # Mid-line: keep the space after the cite (the one before was eaten).
        return "" if at_line_start else m.group("trail")

    return re.sub(
        r"[ \t]*" + _CLAIM_CITE_PATTERN.pattern + r"(?P<trail>[ \t]*)", _sub, text
    )


def _cite_style(key: str, local: frozenset[str] | None) -> tuple[str, str]:
    """``(anchor_cls, glyph)`` for a compact paper citation keyed by ``key``
    (a normalised ``pc``/``pa`` handle or a ``§`` slug). External — amber
    ``↗`` — when a ``local`` set is supplied and ``key`` isn't in it; local —
    sky ``§`` — otherwise (including the ``local is None`` legacy default)."""
    if local is not None and key not in local:
        return _CITE_EXTERNAL_CLS, "↗"
    return _CITE_LOCAL_CLS, "§"


#: Seed content for a hover-preview card, replaced by the htmx swap when the
#: fetch lands. The card is REVEALED on a 200ms hover-intent timer that is
#: deliberately independent of the fetch (``hx-trigger="mouseenter once"``
#: fires immediately, and the result is cached for every later hover) — so a
#: preview slower than 200ms used to paint an empty white box for the gap, the
#: "sometimes it shows nicely, sometimes just an empty box" flake. It is the
#: FIRST hover on any given anchor that can be slow; every one after it hits
#: the already-swapped card, which is why the same chip looked fine on a
#: retry. Seeding the card means the slow case reads as "loading…", never as
#: a blank card. A failed fetch is rewritten to a terminal message by the
#: delegated ``htmx:responseError``/``htmx:sendError`` listener in
#: templates/base.html.j2 — ``once`` means there is no second attempt, so the
#: placeholder must not be left sitting there claiming to still be loading.
_POPOVER_PLACEHOLDER = (
    '<span class="ref-popover-status block px-1 py-1.5 text-xs text-fg-faint">'
    "loading…</span>"
)


def _anchor_html(
    *,
    href: str,
    preview_url: str,
    label: str,
    anchor_cls: str = _ANCHOR_CLS,
    target: str = "_blank",
    extra_attrs: str = "",
) -> str:
    """Shared hover-preview anchor: ``<a href>`` (right-click/open-in-new-tab
    work without JS) wrapped in an Alpine/htmx span that fetches a popover
    card from ``preview_url`` on hover-intent delay. ``href``,
    ``preview_url``, ``label`` must already be HTML-safe. Single source
    for every reference surface (``kind:ref`` mentions AND chunk
    cross-refs) so hover-preview + click-navigate stay
    identical across kinds.

    ``target`` defaults ``"_blank"`` (fresh tab per click); a named window
    (e.g. ``"precis-paper"``) is reused across clicks — opened via
    ``base.html.j2``'s site-wide handler calling ``window.open(href,
    name)`` (Safari drops a native ``<a target="name">`` nav when that
    window doesn't exist yet; ``window.open`` creates-or-reuses).
    ``extra_attrs`` splices verbatim onto the ``<a>`` (HTML-safe,
    caller-built, e.g. ``data-claim-head="…"``).

    Popover card is ``<template x-teleport="body">`` (gripe 56806): Alpine
    relocates it to ``<body>`` at init so it escapes any clipping
    ``overflow:auto`` ancestor (physical relocation is the only fix for a
    clipped ``position:absolute``/``fixed`` descendant). The clone stays
    in the WRAPPER's reactive scope (Alpine tracks state against the
    originating component, not DOM location); being ``<body>``-detached,
    it can't use an ``hx-target`` DOM-adjacency selector, so each anchor
    mints its own popover id and targets it directly.

    Cross-anchor coordination (≤1 popover open; Escape/outside-scroll
    closes it) is ONE delegated ``window`` listener pair
    (``window.__refPopover.open/release``, installed once by
    ``templates/base.html.j2``, reaching into the open wrapper's Alpine
    scope via ``Alpine.$data(el)``) — replacing N per-anchor window
    listeners that fired thousands of capture-phase handlers per scroll
    tick on a citation-heavy draft (gr171760). ``@click.outside`` stays
    per-anchor (Alpine's own directive; one document listener either way).
    """
    # ``whitespace-normal`` on the popover container resets the
    # ``white-space: pre-wrap`` it inherits from the parent ``<pre>``
    # on ref-detail pages — otherwise every newline in the popover
    # Jinja template becomes visible vertical whitespace and the card
    # reads like it's been double-spaced. ``max-h-72`` + ``overflow-y-auto``
    # keep very long previews inside a tidy 18rem-tall box rather than
    # growing the popover off-screen.
    # The hover/leave handlers live on the outer span (not the anchor)
    # so moving the mouse from the link onto the popover doesn't close
    # it — Alpine sees a single bounding box that includes both. Now that
    # the popover is teleported out to <body> it is no longer physically
    # inside that bounding box, so the card gets its OWN mouseenter/leave
    # pair below that shares the same component state — see the "pointer
    # bridge" note on ``delayed_close_expr``.
    #
    # Robustness affordances guard against the stuck-popover / vanishes-
    # too-soon symptoms we've hit in the wild:
    #
    # 1. ``setTimeout`` + ``clearTimeout`` on enter/leave — mouseleave
    #    cancels the pending hover so a quick fly-by never opens it.
    # 2. ``window.__refPopover.open($el)`` (gr171760) — closes whichever
    #    OTHER popover is currently open (cluster-wide ≤1 open at a time)
    #    by calling straight into its Alpine scope, no event needed. See
    #    the module-level note below ``_anchor_html`` for why this replaced
    #    a per-anchor ``@ref-popover-open.window`` listener.
    # 3. ``@click.outside`` — clicking anywhere outside the span shuts
    #    the popover. Belt-and-suspenders for the Safari case where
    #    mouseleave never fires (touch input, scroll past, swipe). Alpine
    #    treats the teleported card as "inside" for this purpose, so a
    #    click on the card itself does not count as outside.
    # 4. A DELAYED close (~120ms), cancellable by a mouseenter on EITHER
    #    the wrapper (re-entering the link) or the teleported card —
    #    otherwise the physical gap between the link and a now-teleported,
    #    independently-positioned card would fire mouseleave and close it
    #    before the pointer arrives (gripe 56806 regression #1).
    # 5. Escape and an OUTSIDE window scroll also close the popover, since a
    #    ``position:fixed`` card computed from a point-in-time bounding rect
    #    won't track a scrolling page — handled by the single delegated
    #    ``window`` listener below (gr171760), not a per-anchor one.
    # Reveal needs BOTH the hover-intent delay (``want``) and the fetched
    # content (``loaded``, set on the anchor's ``htmx:afterRequest``): the
    # timer is a minimum, not the trigger, so a slow first fetch never
    # paints a stale placeholder (gr240051). ``show`` positions + opens.
    show_fn = (
        "show(el) { if (!(this.want && this.loaded)) return; "
        "const r = el.getBoundingClientRect(); "
        "const below = r.bottom + 8 + 200 < window.innerHeight; "
        "const left = Math.max(4, Math.min(r.left, window.innerWidth - 392)); "
        "this.popStyle = 'position:fixed;z-index:100;left:' + left + 'px;' + "
        "(below ? ('top:' + (r.bottom + 4) + 'px') "
        ": ('bottom:' + (window.innerHeight - r.top + 4) + 'px')); "
        "window.__refPopover.open(el); "
        "this.hovered = true; }"
    )
    open_expr = (
        "clearTimeout(hoverTimer); clearTimeout(closeTimer); "
        "hoverTimer = setTimeout(() => { want = true; show($el); }, 200)"
    )
    loaded_expr = "loaded = true; show($el.closest('[data-popid]'))"
    # Delayed close — shared by the wrapper's mouseleave and the
    # teleported card's own mouseleave, so leaving either one starts the
    # same countdown and re-entering either one cancels it. Also releases
    # ``$el`` from the shared "currently open" registry (gr171760) if it's
    # still the one holding it, so a later Escape/scroll is a no-op instead
    # of re-closing an already-closed popover.
    delayed_close_expr = (
        "clearTimeout(hoverTimer); clearTimeout(closeTimer); want = false; "
        "closeTimer = setTimeout(() => { hovered = false; "
        "window.__refPopover.release($el); }, 120)"
    )
    # Immediate close — click-outside wants the card gone right away, not
    # after a travel grace.
    immediate_close_expr = (
        "clearTimeout(hoverTimer); clearTimeout(closeTimer); want = false; "
        "hovered = false; window.__refPopover.release($el);"
    )
    pop_id = f"refpop-{uuid.uuid4().hex[:10]}"
    attrs = f" {extra_attrs}" if extra_attrs else ""
    # See _RESERVED_TARGETS: a named window must not carry noopener or the
    # browser treats it like _blank and never reuses the one tab.
    rel = ' rel="noopener"' if target in _RESERVED_TARGETS else ""
    return (
        f'<span x-data="{{hovered: false, hoverTimer: null, closeTimer: null, '
        f"popStyle: '', want: false, loaded: false, {show_fn}}}\" "
        f'class="relative inline-block" data-popid="{pop_id}" '
        f'@mouseenter="{open_expr}" '
        f'@mouseleave="{delayed_close_expr}" '
        f'@click.outside="{immediate_close_expr}">'
        f'<a class="{anchor_cls}"{attrs} '
        f'href="{href}" target="{target}"{rel} '
        f'hx-get="{preview_url}" '
        f'hx-trigger="mouseenter once" '
        f'@htmx:after-request.camel="{loaded_expr}" '
        f'hx-target="#{pop_id}" hx-swap="innerHTML">'
        f"{label}</a>"
        f'<template x-teleport="body">'
        f'<span id="{pop_id}" x-ref="card" class="ref-popover w-96 '
        f"rounded-lg border border-line bg-surface shadow-xl px-2 pb-2 pt-2 "
        f'text-sm whitespace-normal max-h-96 overflow-y-auto" '
        f'x-show="hovered" x-cloak :style="popStyle" '
        f'@mouseenter="clearTimeout(closeTimer); hovered = true" '
        f'@mouseleave="{delayed_close_expr}">{_POPOVER_PLACEHOLDER}</span>'
        f"</template>"
        f"</span>"
    )


def _render_chunk_anchor(handle: str, label: str) -> str:
    """A ``¶<handle>`` draft-chunk cross-ref. Same hover-preview +
    click-navigate as a ``kind:ref`` anchor: hover fetches a chunk card
    from ``/preview/chunk/<handle>``; click navigates via ``/c/<handle>``
    (which redirects into the draft reader, anchored at that chunk).

    A ``¶`` whose token isn't a minted handle (a 6-char base-58 code) —
    e.g. an LLM that wrote a numeric id ``¶45650`` — can never resolve, so
    flag it visibly instead of emitting a dead-looking live anchor."""
    if not _is_handle(handle):
        return (
            f'<span style="color:rgb(var(--text-danger-strong));'
            f"text-decoration:underline wavy rgb(var(--text-danger-faint));"
            f'cursor:help" title="unresolved chunk reference — not a valid '
            f'¶handle (must be a 6-char code, not a numeric id)">'
            f"{escape(label)}</span>"
        )
    safe_h = escape(handle)
    return _anchor_html(
        href=f"/c/{safe_h}",
        preview_url=f"/preview/chunk/{safe_h}",
        label=escape(label),
    )


def _render_ext_anchor(url: str, label: str) -> str:
    """An external ``[text](https://…)`` link. ``url`` is escaped (quotes
    included) into the href so it can't break out of the attribute."""
    return (
        f'<a class="{_LINK_CLASS}" href="{escape(url)}" '
        f'rel="noopener nofollow" target="_blank">{escape(label)}</a>'
    )


def _render_int_anchor(url: str, label: str) -> str:
    """A site-internal ``[text](/path)`` link — same surface, same tab, so no
    ``_blank``/``nofollow`` (e.g. a reading-brief ``/clusters`` tile link)."""
    return f'<a class="{_LINK_CLASS}" href="{escape(url)}">{escape(label)}</a>'


def _render_display_link(disp: str, tgt: str, raw: str) -> str:
    """``[disp](target)`` — render an anchor showing ``disp`` when the
    target is a recognised reference; otherwise leave the literal text
    (so prose like ``[see](note)`` survives untouched)."""
    label = disp or tgt
    if tgt.startswith("¶"):
        handle = tgt[1:]
        if not is_ambiguous_record_handle(handle):
            universal = _render_universal_handle(handle, label)
            if universal is not None:
                return universal
        return _render_chunk_anchor(handle, label)
    if tgt.startswith("§"):
        m = _DRAFT_CITE_PATTERN.fullmatch(tgt)
        if m is not None:
            return _render_anchor(
                "paper", m.group("slug"), m.group("chunk"), label=label
            )
    if tgt.startswith(("http://", "https://")):
        return _render_ext_anchor(tgt, label)
    if tgt.startswith("/") and not tgt.startswith("//"):
        # Site-rooted path — an internal link a producer deliberately wrote
        # (the morning brief's ``[name](/clusters?…)`` tile links). A bare
        # ``[see](note)`` relative target still falls through to literal.
        return _render_int_anchor(tgt, label)
    universal = _render_universal_handle(tgt, label)
    if universal is not None:
        return universal
    m = _REF_PATTERN.fullmatch(tgt)
    if m is not None and m.group("kind") in _LINKIFY_KINDS:
        if m.group("kind") not in _LOW_SIGNAL_KINDS:
            return _render_anchor(
                m.group("kind"), m.group("id"), m.group("chunk"), label=label
            )
    if PAGE_ANCHOR_HREF_RE.fullmatch(tgt):
        # Marker's inert PDF page-anchor citation — collapse to a plain
        # bracketed ``[11]`` rather than leaking the raw markdown. Scoped to
        # this href shape only, so the general "unresolved target stays
        # literal" behaviour below (load-bearing for authored [see](note))
        # is unchanged. See mentions.strip_page_anchor_links.
        return escape(strip_page_anchor_links(raw))
    return escape(raw)  # not a reference target — keep the literal


def _render_bare_bracket(
    bare: str,
    *,
    compact: bool = False,
    local: frozenset[str] | None = None,
    callouts: dict[str, str] | None = None,
) -> str:
    """``[¶h]`` / ``[§p~n]`` — a sigil ref with no display text.

    In ``compact`` mode (the draft reader) the verbose handle is replaced
    by a 1-char superscript sigil so it doesn't break the reading flow;
    the hover popover + sidebar carry the meaning. A ``[dc…]`` that is a
    render-policy part carries its numeral instead (``callouts``).
    """
    # The universal form: ``[me6184]`` / ``[dc41]`` / ``[pc10]`` — a handle
    # is a ref to something, rendered as an anchor (the 2-char prefix says
    # what it is). In compact mode a chunk handle collapses to a kind sigil
    # (§ paper / Ⓟ patent / ¶ other — see the helper).
    universal = _render_universal_handle(
        bare, bare, compact=compact, local=local, callouts=callouts
    )
    if universal is not None:
        return universal
    if bare.startswith("¶"):
        handle = bare[1:]
        # A ``¶``-sigiled *universal* handle (``[¶dc5]``, ``[¶me5]``)
        # still decodes — the citation graph and sidebar chips resolve
        # it, so inline prose agrees (gr693825).
        if not is_ambiguous_record_handle(handle):
            universal = _render_universal_handle(
                handle, bare, compact=compact, local=local, callouts=callouts
            )
            if universal is not None:
                return universal
        # An invalid token (e.g. a numeric ``¶45650``) never resolves —
        # flag it in both modes rather than emit a dead 1-char sigil.
        if compact and _is_handle(handle):
            # Full-size 1-char ¶ — keeps the sentence flowing but stays an
            # easy hover/click target (a superscript was too small to grab).
            return _anchor_html(
                href=f"/c/{escape(handle)}",
                preview_url=f"/preview/chunk/{escape(handle)}",
                label="¶",
            )
        return _render_chunk_anchor(handle, bare)
    m = _DRAFT_CITE_PATTERN.fullmatch(bare)
    if m is not None:
        if compact:
            return _render_compact_cite(m.group("slug"), m.group("chunk"), local=local)
        return _render_anchor("paper", m.group("slug"), m.group("chunk"), label=bare)
    return escape(f"[{bare}]")


def _render_claim_hub(
    head: str,
    *,
    claims: frozenset[str] | None,
    pending_claims: Mapping[str, int] | None = None,
    refuted_claims: Mapping[str, int] | None = None,
    hypothesis_claims: frozenset[str] | None = None,
    compact: bool = False,
    local: frozenset[str] | None = None,
    callouts: dict[str, str] | None = None,
) -> str:
    """A Taproot claim-hub cite (``[fi123]`` / ``[<pub_id>]``, optionally
    pinned) whose ``head`` is a known hub for this window → a violet claim
    anchor: hover shows the claim + its evidence, click opens ``/claim``.

    A head tagged ``STATUS:refuted`` — present in ``refuted_claims`` — wins
    over every other rendering (checked FIRST, below): a filled RED ``◆``
    linking to the refuted finding itself (``/r/finding/<id>``, the same
    href convention the pending branch uses — there is no separate refuted
    page), ``title="refuted — see ruling"``. This is the do-not-repropose
    ledger's cite-site rendering (me690849
    §"Refuted lifecycle") — "red = the claim as stated is dead", not "this
    document is wrong".

    A head whose hub carries ``refs.meta.artifact_type == 'hypothesis'`` —
    present in ``hypothesis_claims`` — renders next (checked SECOND, still
    ahead of the plain canonical branch): a distinct fuchsia ``◈``, linking
    to ``/claim/<head>`` exactly like the canonical branch (a hypothesis
    hub IS a hub — :func:`~precis.taproot.hub.mint_hub` tags it
    ``TAPROOT:claim`` unconditionally), carrying ``data-claim-head`` so the
    smartdraft diamond↔rail sync still works, and
    ``title="hypothesis — motivation, not evidence"``
    (docs/backlog/hypothesis-cites-render-not-stored.md — status is derived
    at render time from the DB, never stored in the cite itself, the same
    living-cite discipline ``STATUS:refuted`` already uses). Loses to
    ``refuted_claims`` — a refuted hypothesis is dead regardless of type —
    but wins over the plain ``claims`` branch.

    A head that resolves to a finding but ISN'T (yet) a hub — present in
    ``pending_claims`` instead — renders as the hollow, muted-violet ``◇``
    twin: "claim in chase, not yet canonical". It links straight to the
    finding (``/r/finding/<id>``), not ``/claim/<head>`` — there is no hub
    page to show yet — and carries no ``data-claim-head`` (the smartdraft
    diamond↔rail sync is hubs-only; a pending cite has no rail row).

    A head in neither map (or a call site with no
    ``claims``/``pending_claims``/``refuted_claims``/``hypothesis_claims``
    at all) falls back to the ordinary rendering of the bare ``head`` — the
    export-only pin (`>`/`+` …) is dropped in every branch (a reader shows
    the cite, not the bibliography directive), so ``[fi42>pa5]`` renders
    identically to ``[fi42]``, and nothing that used to be a plain finding
    anchor / literal changes.
    """
    if refuted_claims and head in refuted_claims:
        ref_id = refuted_claims[head]
        label = _CLAIM_REFUTED_SIGIL if compact else escape(head)
        return _anchor_html(
            href=f"/r/finding/{ref_id}",
            preview_url=f"/preview/finding/{ref_id}",
            label=label,
            anchor_cls=_CLAIM_REFUTED_ANCHOR_CLS,
            extra_attrs='title="refuted — see ruling"',
        )
    if hypothesis_claims is not None and head in hypothesis_claims:
        safe_head = escape(head)
        label = _CLAIM_HYPOTHESIS_SIGIL if compact else escape(head)
        return _anchor_html(
            href=f"/claim/{safe_head}",
            preview_url=f"/preview/claim/{safe_head}",
            label=label,
            anchor_cls=_CLAIM_HYPOTHESIS_ANCHOR_CLS,
            # Same rail-sync hook as the canonical branch — a hypothesis
            # hub is a hub — plus a title distinguishing its epistemic
            # status (spec wording: "motivation, not evidence").
            extra_attrs=(
                f'data-claim-head="{safe_head}" '
                'title="hypothesis — motivation, not evidence"'
            ),
        )
    if claims is not None and head in claims:
        safe_head = escape(head)
        label = _CLAIM_SIGIL if compact else escape(head)
        return _anchor_html(
            href=f"/claim/{safe_head}",
            preview_url=f"/preview/claim/{safe_head}",
            label=label,
            anchor_cls=_CLAIM_ANCHOR_CLS,
            # Smartdraft's diamond↔rail sync + docked claim pane (smartdraft-
            # claim-ux slice 2) key off this attribute — additive, so every
            # other cite kind's anchor markup is unchanged.
            extra_attrs=f'data-claim-head="{safe_head}"',
        )
    if pending_claims and head in pending_claims:
        ref_id = pending_claims[head]
        label = _CLAIM_PENDING_SIGIL if compact else escape(head)
        return _anchor_html(
            # Straight to the finding record — same href/preview shape the
            # record-handle branch of `_render_universal_handle` uses for a
            # `finding` (it isn't in `_CHUNK_SIGIL`, so it never takes that
            # branch's compact-sigil path either; a hub's `/claim/<head>` page
            # doesn't exist yet for this ref).
            href=f"/r/finding/{ref_id}",
            preview_url=f"/preview/finding/{ref_id}",
            label=label,
            anchor_cls=_CLAIM_PENDING_ANCHOR_CLS,
            extra_attrs='title="claim in chase — not yet canonical"',
        )
    return _render_bare_bracket(head, compact=compact, local=local, callouts=callouts)


def _render_compact_cite(
    slug: str, chunk: str | None, *, local: frozenset[str] | None = None
) -> str:
    """A citation as a full-size 1-char marker (compact draft reader): sky
    ``§`` when the cited paper is one we hold, amber ``↗`` when it's an
    external reference (``local`` decides; ``None`` keeps the sky ``§``)."""
    safe_slug = escape(slug)
    suffix = f"?chunk={escape(chunk[1:])}" if chunk else ""
    anchor_cls, glyph = _cite_style(slug, local)
    return _anchor_html(
        href=f"/r/paper/{safe_slug}{suffix}",
        preview_url=f"/preview/paper/{safe_slug}{suffix}",
        label=glyph,  # full-size 1-char marker (easy to hover), flow intact
        anchor_cls=anchor_cls,
        # href already lands at the cited chunk (the ``?chunk=`` suffix
        # above); the named window means successive clicks reuse ONE paper
        # tab instead of spawning one per citation.
        target=_PAPER_WINDOW,
    )


# Inline-markdown: render **bold**, *italic*, `code`, and <sub>/<sup>. The same
# subset the LaTeX/docx exporters render (precis.export.{latex,docx}) so the
# reader, PDF and Word show one thing. Only SINGLE-``*`` italic is honoured —
# ``_`` italic stays literal because it collides with LaTeX subscripts
# (``$x_1$``). Math is left as $…$ for client-side KaTeX (stashed here so ``*``
# inside a formula, e.g. ``$a*b$``, is never mistaken for emphasis).
_MD_CODE = re.compile(r"`([^`]+)`")
#: Fenced code blocks AND inline code spans, scanned on raw prose so the
#: bare-handle autolinker can refuse to fire inside them (a handle an
#: author quotes as literal code stays literal — gripe 553317). The
#: fenced alternative runs first so `` ```…``` `` consumes its interior
#: backticks whole; the single-backtick form mirrors ``_MD_CODE``.
_CODE_SPAN_RE = re.compile(r"```.*?```|`[^`]+`", re.DOTALL)
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
#: Single-``*`` emphasis — the exact guard the exporters use
#: (export/latex ``_MD_ITALIC`` = export/docx ``_SPAN``): no adjacent
#: ``*``/word char (so ``**bold**`` and ``a*b`` are excluded), no space just
#: inside the stars (so a stray ``2 * 3`` multiplication is left alone), no
#: ``\*`` escape and no adsorbate star (``*NO``, ``H*`` —
#: ``utils/adsorbate_star``, gr674905). Applied AFTER bold, so a consumed
#: ``**…**`` never reaches it.
_MD_ITALIC = re.compile(
    rf"(?<![*\w\\])\*(?!\s){adsorbate_star.STAR_NOT_FOLLOWED_BY_ELEMENT}"
    rf"([^*]+?)(?<![\s\\]){adsorbate_star.STAR_NOT_PRECEDED_BY_ELEMENT}\*(?!\w)"
)
#: ``$$…$$`` (display) before ``$…$`` (inline) — stashed verbatim for KaTeX.
#: ``(?<!\\)`` guards: an escaped ``\$`` (``title_md``'s literal-dollar
#: marker, gr515227) is a currency sign, not a math delimiter — without
#: the lookbehind ``The \$100 and \$200 laptops`` would stash ``$100 and
#: \$`` as a formula.
_MD_MATH = re.compile(r"(?<!\\)\$\$.+?(?<!\\)\$\$|(?<!\\)\$[^$]+?(?<!\\)\$", re.DOTALL)
#: Empty-base chemistry math (``C$_{60}$`` / ``UO$_2^{2+}$``): the author put
#: the base outside the ``$…$``, which KaTeX renders as a floating subscript
#: with an empty base. Pull the preceding token in (``C$_{60}$`` → ``$C_{60}$``)
#: — the SAME repair the exporters do (export.latex ``_EMPTY_BASE_MATH`` /
#: ``preprocess_draft_inline``), run before math is stashed.
_MD_EMPTY_BASE_MATH = re.compile(r"(?<!\w)([A-Za-z0-9)\]]+)\$([_^][^$]+)\$")
# Authors mix HTML sub/sup into prose (``NH<sub>2</sub>``, ``g<sup>-1</sup>``).
# After escaping they're ``&lt;sub&gt;…&lt;/sub&gt;``; re-promote that exact
# allowlisted pair back to real tags (content stays escaped → safe).
_MD_SUB = re.compile(r"&lt;sub&gt;(.+?)&lt;/sub&gt;")
_MD_SUP = re.compile(r"&lt;sup&gt;(.+?)&lt;/sup&gt;")


def _md_inline(escaped: str) -> str:
    """Render the bold / italic / code / sub / sup markdown subset over
    ALREADY-ESCAPED text.

    Math and code spans are stashed first (so ``**``/``*`` inside a formula or
    backticks isn't treated as emphasis) and restored last — math verbatim (for
    KaTeX), code wrapped. Operating on escaped text keeps it injection-safe: we
    only ever add a fixed allowlist of wrappers (``<strong>`` / ``<em>`` /
    ``<code>`` / ``<sub>`` / ``<sup>``), never reinterpreting content as HTML.
    """
    # Repair empty-base chemistry math BEFORE stashing, so ``C$_{60}$`` becomes
    # a well-formed ``$C_{60}$`` KaTeX renders (parity with the exporters).
    escaped = _MD_EMPTY_BASE_MATH.sub(r"$\1\2$", escaped)

    stash: list[tuple[str, str]] = []

    def _hide(kind: str, body: str) -> str:
        stash.append((kind, body))
        return f"\x00{len(stash) - 1}\x00"

    # Carve out verbatim spans first — math ($…$, kept for KaTeX) then code.
    s = _MD_MATH.sub(lambda m: _hide("math", m.group(0)), escaped)
    s = _MD_CODE.sub(lambda m: _hide("code", m.group(1)), s)

    # An escaped dollar (\$) displays as a plain $ — wrapped in its own
    # element so client-side KaTeX can't pair two of them into fake math:
    # auto-render matches delimiters within a single text node, and each
    # <span> is a separate node ("The $100 and $200 laptops" stays prose).
    # Math/code interiors are stashed sentinels here, so the replace can't
    # touch them.
    s = s.replace("\\$", "<span>$</span>")

    # Bold before italic so a ``**…**`` run is consumed before single-* italic.
    s = _MD_BOLD.sub(r"<strong>\1</strong>", s)
    s = _MD_ITALIC.sub(r"<em>\1</em>", s)
    # An author-escaped \* is a literal star (the italic arm already refused
    # it as a delimiter) — drop the backslash AFTER emphasis runs so
    # ``\*word\*`` can't round-trip into real <em>.
    s = s.replace("\\*", "*")
    s = _MD_SUB.sub(r"<sub>\1</sub>", s)
    s = _MD_SUP.sub(r"<sup>\1</sup>", s)

    def _restore(m: re.Match[str]) -> str:
        kind, body = stash[int(m.group(1))]
        if kind == "math":
            return body  # verbatim $…$ for client-side KaTeX
        return f'<code class="rounded bg-surface-muted px-1 text-[0.9em]">{body}</code>'

    return re.sub(r"\x00(\d+)\x00", _restore, s)


#: Per-kind 1-char sigil for a *compact* chunk-handle anchor (the draft
#: reader). A chunk handle points into some kind's body; the sigil says
#: which kind without spelling the verbose code, keeping the reading flow.
#: ``¶`` (paragraph) is the generic "a block" default — draft cross-refs
#: (``dc41``) fall into it, matching the legacy ``[¶h]`` form. Specific
#: kinds override with a glyph that reads as *its* citation:
#:   * paper  → ``§`` — a cited section (same glyph as the ``[§slug~n]`` form)
#:   * patent → ``Ⓟ`` — a cited patent passage (full-size circled P, U+24C5,
#:     not the small ``℗`` sound-recording mark)
#:   * structure → ``⚛`` — a cited simulation structure (``[stNNN]``,
#:     U+269B ATOM SYMBOL); without an entry here compact mode fell through
#:     to the verbose handle (``st245406``) mid-prose (qu164903 dossier
#:     audit, slice A item 3 — shipped item; git log keeps the backlog file)
#: Notes / dreams etc. are never inline chunk refs (they surface in the
#: sidebar Connections panel), so they need no entry here.
_CHUNK_SIGIL: dict[str, str] = {"paper": "§", "patent": "Ⓟ", "structure": "⚛"}
_CHUNK_SIGIL_DEFAULT = "¶"


def _render_universal_handle(
    handle: str,
    label: str,
    *,
    compact: bool = False,
    local: frozenset[str] | None = None,
    callouts: dict[str, str] | None = None,
) -> str | None:
    """An universal handle (``dc41`` chunk, ``pc10`` paper chunk,
    ``me5`` record, …) → an anchor. The one rule: a handle is a ref to
    something. A chunk navigates via ``/c/<handle>`` (which resolves draft
    AND paper/other chunks) with its quote on hover from
    ``/preview/chunk/<handle>``; a record via ``/r/<kind>/<pk>``. ``None`` if
    ``handle`` isn't a well-formed universal handle.

    In ``compact`` mode (the draft reader) a *chunk* handle collapses to a
    full-size, kind-specific sigil (:data:`_CHUNK_SIGIL`: ``§`` paper, ``Ⓟ``
    patent, ``¶`` for any other block) — easy hover/click target, no verbose
    code breaking the flow; the popover + click carry the meaning. Record
    handles (``me5``) keep their label — they aren't paragraph pointers.
    Compact only collapses the *bare* handle; a display link
    (``[text](dc41)``) keeps its text."""
    parsed = handle_registry.parse(handle)
    base, sel = handle_registry.split_selector(handle)
    if parsed is None and sel is not None:
        # ``<record>~<sel>`` — a chunk selector on a record (``pr592588~124``):
        # not a handle itself, but the base resolves and the selector rides
        # into the URL as ``?chunk=<sel>`` (gr593143).
        parsed = handle_registry.parse(base)
    if parsed is None:
        return None
    kind, is_chunk, pk = parsed
    if is_chunk:
        norm = handle_registry.normalize(handle)
        # The URL carries the ORIGINAL token, not ``norm``: folding the
        # code's case (``Dc1647`` → ``dc1647``) is fine for the decimal
        # read, but when that pk is absent the resolver's opaque-mint
        # fallback matches ``chunks.handle`` case-sensitively — a
        # lowercased href would miss a case-sensitive legacy mint
        # (gr693825). ``norm`` still keys the callout/local maps.
        h = escape(handle.strip())
        # A render-policy part reference shows its **numeral** — the
        # display label the callout series assigns at render — in place of the
        # verbose handle / ¶ sigil, still hovering the part. Takes precedence
        # over the sigil since the numeral *is* the reference in patent prose.
        numeral = callouts.get(norm) if callouts else None
        if numeral is not None:
            anchor_cls = _ANCHOR_CLS
            shown = escape(str(numeral))
        # Full-size sigil (not a <sup>) so it stays an easy hover/click target.
        # A *paper* chunk cite (``pc10``) additionally colours local vs external
        # (sky ``§`` / amber ``↗``); other chunk kinds keep the neutral sigil.
        elif compact and kind == "paper":
            anchor_cls, shown = _cite_style(norm, local)
        else:
            anchor_cls = _ANCHOR_CLS
            shown = (
                _CHUNK_SIGIL.get(kind, _CHUNK_SIGIL_DEFAULT)
                if compact
                else escape(label)
            )
        return _anchor_html(
            href=f"/c/{h}",
            preview_url=f"/preview/chunk/{h}",
            label=shown,
            anchor_cls=anchor_cls,
            # A paper-chunk handle (``pc10``) already lands at the cited
            # passage (``/c/<h>`` resolves through the universal-chunk →
            # ``/r/paper/<id>?chunk=<ord>`` redirect chain); the named
            # window reuses one paper tab across successive citations
            # — other chunk kinds keep ``_blank``.
            target=_PAPER_WINDOW if kind == "paper" else "_blank",
        )
    # A record handle. In the compact draft reader an inline *evidence
    # citation* — a paper/patent referenced in the prose, e.g. ``[pa42624]``
    # — collapses to its 1-char sigil (``§`` / ``Ⓟ``), the same treatment a
    # ``paper:slug`` cite or a paper *chunk* handle already gets. Without
    # this a run of cites (``[pa1][pa2][pa3]``) rendered as the verbose
    # ``pa1pa2pa3`` run-on. Other record kinds (memory, conv, …) keep their
    # label — they surface as Connections chips, not inline citations.
    # A ``~<sel>`` on a record handle rides into the resolver as a query
    # param — the same convention ``kind:id~n`` mentions use.
    suffix_q = f"?chunk={escape(sel)}" if sel is not None else ""
    if compact and kind in _CHUNK_SIGIL:
        if kind == "paper":
            anchor_cls, sigil = _cite_style(handle_registry.normalize(handle), local)
        else:
            anchor_cls, sigil = _ANCHOR_CLS, _CHUNK_SIGIL[kind]
        return _anchor_html(
            href=f"/r/{kind}/{pk}{suffix_q}",
            preview_url=f"/preview/{kind}/{pk}{suffix_q}",
            label=sigil,
            anchor_cls=anchor_cls,
        )
    return _anchor_html(
        href=f"/r/{kind}/{pk}{suffix_q}",
        preview_url=f"/preview/{kind}/{pk}{suffix_q}",
        label=escape(label),
    )


#: Acronym kinds rendered uppercase in a bare-handle autolink's
#: ``<Kind> <id>`` label (``kind.title()`` would produce ``Llm``).
_KIND_ACRONYMS = {"llm": "LLM", "cad": "CAD", "pcb": "PCB", "orcid": "ORCID"}


def _kind_display(kind: str) -> str:
    """``pathway`` → ``Pathway`` — the ``<Kind>`` in a bare-handle
    autolink's ``<Kind> <id>`` label (gripe 553317's rendering rule)."""
    if kind in _KIND_ACRONYMS:
        return _KIND_ACRONYMS[kind]
    return kind.replace("-", " ").title()


def _render_bare_handle(
    token: str,
    *,
    handles: Mapping[str, tuple[str, bool, int]] | None,
    canonical_handles: bool = False,
) -> str:
    """A bare ``<code><digits>`` whole word (``gr553317``, ``dc5824472``)
    → the same hover-preview anchor a bracketed ``[gr553317]`` gets, but
    labelled ``<Kind> <id>`` (``Gripe 553317``) — kind + number, not the
    ref title (pathways all share one title, so the title alone can't
    identify; gripe 553317 comment 1).

    Fires ONLY on resolution: ``handles`` is the render's batch-resolved
    map (``mentions.resolve_handle_tokens`` — one query per render
    window), keyed by normalised handle to ``(kind, is_chunk, pk)`` where
    ``kind`` is the resolved ROW kind (a converted ref renders under its
    new kind). A token absent from the map — unknown prefix, dead row, or
    a call site that never resolved (``handles=None``, every non-reader
    surface) — stays literal prose (``_linkify_prose_core`` skips the
    match upstream so the token never leaves the gap; the ``resolved is
    None`` branch below is the defensive twin). The chunk branch links
    ``/c/<h>`` / previews ``/preview/chunk/<h>`` exactly like the
    bracketed form; the record branch ``/r/<kind>/<pk>`` /
    ``/preview/<kind>/<pk>``.
    """
    norm = handle_registry.normalize(token)
    resolved = handles.get(norm) if handles else None
    if resolved is None:
        return escape(token)
    kind, is_chunk, pk = resolved
    label = escape(f"{_kind_display(kind)} {pk}")
    if is_chunk:
        h = escape(norm)
        return _anchor_html(
            href=f"/c/{h}",
            preview_url=f"/preview/chunk/{h}",
            label=label,
            target=_PAPER_WINDOW if kind == "paper" else "_blank",
        )
    # ``kind`` is a DB value here (the resolved row's kind, incl. a
    # ``converted_from_kind`` redirect) — escape it into the URL paths
    # too, defence in depth alongside the label.
    safe_kind = escape(kind)
    return _anchor_html(
        href=escape(ref_url(kind, pk)) if canonical_handles else f"/r/{safe_kind}/{pk}",
        preview_url=f"/preview/{safe_kind}/{pk}",
        label=label,
    )


def _render_authoring(
    handle: str,
    *,
    compact: bool = False,
    local: frozenset[str] | None = None,
    callouts: dict[str, str] | None = None,
) -> str:
    """``[[<handle>]]`` — the universal reference form. A handle resolves
    to an anchor (chunk / record); a legacy ``[[kind:id]]`` authoring link
    surfaces its inner handle for discoverability when it is a known kind;
    anything else stays literal. A ``[[dc…]]`` render-policy part shows its
    numeral (``callouts``)."""
    universal = _render_universal_handle(
        handle, handle, compact=compact, local=local, callouts=callouts
    )
    if universal is not None:
        return universal
    m = _REF_PATTERN.fullmatch(handle)
    if m is not None and m.group("kind") in _LINKIFY_KINDS:
        if m.group("kind") not in _LOW_SIGNAL_KINDS:
            return _render_anchor(m.group("kind"), m.group("id"), m.group("chunk"))
    return escape(f"[[{handle}]]")


#: Splits rendered HTML into tag (``<…>``) vs text runs so the abbrev
#: highlighter only ever rewrites the text between tags — never inside an
#: attribute, href, or tag name.
_TAG_SPLIT = re.compile(r"(<[^>]+>)")


def _term_pop_html(entry: object) -> str:
    """Inner HTML for a registry surface's ``.pa-pop`` tooltip.

    A plain glossary/patent entry (``{definition}`` or a bare ``str``) renders
    just the definition, exactly as before. A manufacturing **part** entry adds
    optional rows from its attribute bag — MPN, manufacturer, and a datasheet
    link (an ``<a>`` that stays clickable because hovering it keeps ``:hover``
    on the enclosing ``.pa``). A term carrying a dedicated ``abbrev`` (gripe
    56690) shows it too, e.g. hovering ``stereolithography`` surfaces ``STL``.
    Every value is HTML-escaped here."""
    if isinstance(entry, str):
        return f'<span class="pa-def">{escape(entry)}</span>'
    e = entry if isinstance(entry, dict) else {}
    parts = [f'<span class="pa-def">{escape(str(e.get("definition", "")))}</span>']
    abbrev = e.get("abbrev")
    if abbrev:
        parts.append(f'<span class="pa-attr">{escape(str(abbrev))}</span>')
    mpn = e.get("mpn")
    if mpn:
        parts.append(f'<span class="pa-attr">MPN {escape(str(mpn))}</span>')
    mfr = e.get("manufacturer")
    if mfr:
        parts.append(f'<span class="pa-attr">{escape(str(mfr))}</span>')
    url = e.get("url")
    if url:
        parts.append(
            f'<a class="pa-link" href="{escape(str(url))}" '
            f'target="_blank" rel="noopener nofollow">datasheet ↗</a>'
        )
    return "".join(parts)


def _highlight_abbrevs(html: str, terms: dict[str, object]) -> str:
    """Wrap each occurrence of a known surface ``short`` (in the *text* runs of
    already-rendered HTML) in an ``<abbr>`` carrying an **instant** custom
    tooltip — the record rides in a nested ``.pa-pop`` span shown on hover/focus
    via CSS (``.pa`` styling lives in the draft reader's ``<style>``). We
    deliberately avoid the native ``title=`` tooltip: its ~1s browser-controlled
    show-delay is the "lag" — the content is already inline, so there's nothing
    to precompute, only a faster way to reveal it.

    ``terms`` maps each string surface (an abbreviation ``short``, a part name,
    a ``surface_forms`` alias, or an ``mpn``) to either a bare definition
    ``str`` (a glossary term / inline pair) or a rich ``TermEntry`` dict (a
    manufacturing part — definition + attribute bag).

    Operates on the final HTML: splits off ``<…>`` tag runs and only rewrites
    the plain-text runs between them, so a surface that happens to look like
    part of an attribute / handle is never touched. Longest surfaces first so
    ``RNA-seq`` wins over ``RNA``. The matched text is already HTML-escaped; the
    record is escaped in :func:`_term_pop_html`.

    The matcher is compiled **once** for the whole HTML (not per call site), so
    a long draft doesn't recompile the alternation per chunk.
    """
    if not terms:
        return html
    shorts = sorted((s for s in terms if s), key=len, reverse=True)
    if not shorts:
        return html
    # Match the defined surface, plus an optional plural / possessive
    # inflection (``FET`` → ``FETs`` / ``FET's``) so an inflected mention
    # inherits the same hover. We only store the base form; the suffix is
    # matched here, not in ``defined_terms``.
    # Trailing guard is ``(?!\w)`` (not ``(?![\w-])``) so a defined surface
    # used as a hyphenated-compound prefix still highlights its base —
    # ``GNR`` in ``GNR-FETs`` / ``GNR-based``. The leading ``(?<![\w-])``
    # still prevents matching inside a longer token (e.g. ``AGNR``).
    pat = re.compile(
        r"(?<![\w-])(" + "|".join(re.escape(s) for s in shorts) + r")"
        r"(?:s|es|'s|’s)?(?!\w)"
    )

    def _wrap(m: re.Match[str]) -> str:
        short = m.group(1)  # the defined key
        shown = m.group(0)  # surface + any inflection, e.g. "FETs"
        return (
            f'<abbr class="pa" tabindex="0">{shown}'
            f'<span class="pa-pop">{_term_pop_html(terms[short])}</span></abbr>'
        )

    parts = _TAG_SPLIT.split(html)
    for i, part in enumerate(parts):
        if not part.startswith("<"):
            parts[i] = pat.sub(_wrap, part)
    return "".join(parts)


def linkify_refs(
    value: str,
    footnotes: dict[tuple[str, str, str | None], int] | None = None,
    *,
    markdown: bool = False,
    compact: bool = False,
    abbrevs: dict[str, object] | None = None,
    local: frozenset[str] | None = None,
    callouts: dict[str, str] | None = None,
    claims: frozenset[str] | None = None,
    pending_claims: Mapping[str, int] | None = None,
    refuted_claims: Mapping[str, int] | None = None,
    hypothesis_claims: frozenset[str] | None = None,
    handles: Mapping[str, tuple[str, bool, int]] | None = None,
    canonical_handles: bool = False,
) -> Markup:
    """Replace ``kind:ref`` mentions in ``value`` with hover-preview
    anchors. Escaping contract + claim-rendering precedence (``claims``/
    ``pending_claims``/``refuted_claims``/``hypothesis_claims``): module
    docstring above. Every ``*_claims``/``pending_claims`` param defaults
    ``None`` (all non-reader call sites) = unchanged prior rendering.

    ``handles`` — the smartdraft reader's batch-resolved bare-handle map
    (``mentions.resolve_handle_tokens``, ``{normalised: (kind, is_chunk,
    pk)}``, one query per render window): a bare ``gr553317``-shaped
    whole word renders a ``<Kind> <id>`` hover anchor when it resolves,
    stays literal otherwise — an unresolved token is never consumed, so
    `` `ab12` `` / ``**the sp2 carbon**`` / ``$x_{ab12}$`` keep their
    markdown rendering. ``None``/empty disables bare-handle autolinking
    entirely — every other surface keeps plain text (gripe 553317 is a
    web-reader change only). Code/math spans stay literal. In bold and
    italic spans, anchors are stashed until Markdown has paired the
    surrounding delimiters, preserving both emphasis and links.

    ``canonical_handles`` sends resolved bare record handles directly to
    their reader URL. The default retains the usual ``/r`` redirect.

    ``footnotes`` — optional ``{(kind, id, chunk): N}`` map (References-panel
    numbering on memory detail pages): a present key appends a ``[N]``
    superscript (→ ``#ref-N``) after the hover anchor, composed *inside*
    the escaping pass so no raw ``<a>`` is ever spliced into the body.

    ``local`` — draft reader's local-vs-external citation set
    (:func:`_cite_style`): normalised ``pc``/``pa`` handles and ``§`` slugs
    for a held paper. A compact cite not in the set renders amber ``↗``
    instead of sky ``§``. ``None`` (non-draft) keeps uniform ``§``.

    ``callouts`` — draft reader's ``{normalised dc-handle: numeral}`` for
    ``assign="render"`` registry parts: a ``[[dc…]]``/``[dc…]`` reference
    renders as its numeral (e.g. ``105``) instead of ``¶``, still
    hover-previewing the part.

    Returns :class:`markupsafe.Markup` so Jinja's autoescape treats it as
    already-safe HTML.
    """
    if not value:
        return Markup("")
    html = _linkify_prose(
        str(value),
        footnotes,
        markdown=markdown,
        compact=compact,
        local=local,
        callouts=callouts,
        claims=claims,
        pending_claims=pending_claims,
        refuted_claims=refuted_claims,
        hypothesis_claims=hypothesis_claims,
        handles=handles,
        canonical_handles=canonical_handles,
    )
    if abbrevs:
        html = _highlight_abbrevs(html, abbrevs)
    return Markup(html)


def _footnote_marker(n: int) -> str:
    """``[N]`` superscript anchor jumping to the References-panel entry."""
    return (
        f'<sup class="text-info-strong ml-0.5">'
        f'<a href="#ref-{n}" class="hover:underline">[{n}]</a></sup>'
    )


#: Combined alternation so the three pattern shapes (prefixed
#: ``kind:ref``, bare conv handle, bare paper cite_key) consume a
#: given span ONCE — otherwise a sequential-substitution pass would
#: re-match cite_keys inside the anchors produced by the first pass.
#: Order in the alternation matters: longer/more specific shapes
#: first so the regex engine commits to them before falling through
#: to the broad bare paper pattern.
#: The draft bracket forms come FIRST so ``[text](memory:1)`` is consumed
#: whole (display link) rather than the inner ``memory:1`` matching the
#: bare ``kind:ref`` shape. Authoring (``[[…]]``) precedes the display
#: form so it wins on doubled brackets. The bracket groups carry unique
#: names (auth / disp+tgt / bare) so dispatch stays a group-name check.
_COMBINED_PATTERN = re.compile(
    _AUTHORING_PATTERN.pattern
    + r"|"
    + _DISPLAY_LINK_PATTERN.pattern
    + r"|"
    + _CLAIM_CITE_PATTERN.pattern
    + r"|"
    + _BARE_BRACKET_REF_PATTERN.pattern
    + r"|"
    r"(?P<ref>" + _REF_PATTERN.pattern + r")"
    r"|"
    r"(?P<bare_conv>" + _BARE_CONV_PATTERN.pattern + r")"
    r"|"
    r"(?P<bare_paper>" + _BARE_PAPER_PATTERN.pattern + r")"
)


#: The same alternation plus the bare universal handle (``gr553317``)
#: LAST — used only when a render supplies a non-empty ``handles`` map.
#: Without resolved handles the alternative stays out of the pattern
#: entirely and a handle-shaped word is just prose, including inside
#: code and emphasis. Every earlier shape is either bracketed (consumed
#: whole, so a handle inside a link never reaches this) or carries a
#: colon/slash/cite-key shape the handle grammar doesn't touch.
#: Deliberately AFTER ``bare_paper`` so a ``me05~3``-shaped cite_key
#: keeps its paper interpretation (a record handle takes no ``~``
#: selector — they can't both be right, and cite_key is the established
#: reading).
_COMBINED_PATTERN_HANDLE = re.compile(
    _COMBINED_PATTERN.pattern + r"|" + _BARE_HANDLE_PATTERN.pattern
)


#: A block-level list-item line: leading-space indent, a ``-``/``*`` bullet
#: or ``N.`` numbered marker, then a required run of spaces/tabs before the
#: item text. Deliberately line-anchored (``^``/``$`` against one already-
#: split line, never ``re.MULTILINE`` over the whole blob) so it only ever
#: classifies one line at a time for :func:`_split_list_blocks`.
_LIST_ITEM_RE = re.compile(r"^( *)([-*]|\d+\.)[ \t]+(.*)$")


def _split_list_blocks(text: str) -> list[tuple[bool, list[str]]]:
    """Split ``text`` into ``(is_list_run, lines)`` runs: a list run is one
    or more CONSECUTIVE lines matching :data:`_LIST_ITEM_RE` (a blank line
    or any non-list line ends the run); everything else groups into prose
    runs. ``"\\n".join`` of every line in order reconstructs ``text``
    exactly, so a text with no list lines round-trips as a single prose
    run — the byte-identical no-lists case falls out of this for free."""
    blocks: list[tuple[bool, list[str]]] = []
    for line in text.split("\n"):
        is_item = _LIST_ITEM_RE.match(line) is not None
        if blocks and blocks[-1][0] == is_item:
            blocks[-1][1].append(line)
        else:
            blocks.append((is_item, [line]))
    return blocks


class _ListLevel:
    """One open ``<ul>``/``<ol>`` in :func:`_render_list_run`'s nesting
    stack — mutable so the in-progress ``<li>`` can be tracked and closed
    at the right moment (only when a sibling arrives or the level pops)."""

    __slots__ = ("indent", "li_open", "tag")

    def __init__(self, indent: int, tag: str) -> None:
        self.indent = indent
        self.tag = tag
        self.li_open = False


def _render_list_run(lines: list[str], render_line: Callable[[str], str]) -> str:
    """Nested ``<ul>``/``<ol>`` HTML for one consecutive run of list-marker
    lines (as split out by :func:`_split_list_blocks`).

    A real indent stack, not a fixed 2-/4-space multiple — any indent
    increase (2, 4, or otherwise) opens one nested level, so mixed-width
    authors still nest correctly; a decrease pops back down. Marker shape
    decides the tag per level (``-``/``*`` → ``ul``, ``N.`` → ``ol``); a
    marker-type change at the SAME indent closes and reopens rather than
    mixing tags in one list. A deeper level's opening ``<ul>``/``<ol>`` is
    spliced in before its parent ``<li>`` is closed, so it nests INSIDE
    that ``<li>`` — not as a sibling of it. ``render_line`` renders each
    item's text through the same escape/linkify(/inline-markdown) pipeline
    prose already gets, so a ``kind:ref`` or ``**bold**`` inside a list
    item is unchanged from before this existed."""
    parts: list[str] = []
    stack: list[_ListLevel] = []

    def _close_level() -> None:
        level = stack.pop()
        if level.li_open:
            parts.append("</li>")
        parts.append(f"</{level.tag}>")

    for line in lines:
        m = _LIST_ITEM_RE.match(line)
        assert m is not None  # every line here passed _LIST_ITEM_RE already
        indent = len(m.group(1))
        tag = "ol" if m.group(2)[0].isdigit() else "ul"
        content = m.group(3)

        while stack and stack[-1].indent > indent:
            _close_level()

        if not stack or stack[-1].indent < indent:
            parts.append(f"<{tag}>")
            stack.append(_ListLevel(indent, tag))
        elif stack[-1].tag != tag:
            _close_level()
            parts.append(f"<{tag}>")
            stack.append(_ListLevel(indent, tag))
        elif stack[-1].li_open:
            parts.append("</li>")

        parts.append(f"<li>{render_line(content)}")
        stack[-1].li_open = True

    while stack:
        _close_level()
    return "".join(parts)


def _linkify_prose(
    prose: str,
    footnotes: dict[tuple[str, str, str | None], int] | None = None,
    *,
    markdown: bool = False,
    compact: bool = False,
    local: frozenset[str] | None = None,
    callouts: dict[str, str] | None = None,
    claims: frozenset[str] | None = None,
    pending_claims: Mapping[str, int] | None = None,
    refuted_claims: Mapping[str, int] | None = None,
    hypothesis_claims: frozenset[str] | None = None,
    handles: Mapping[str, tuple[str, bool, int]] | None = None,
    canonical_handles: bool = False,
) -> str:
    """Wraps :func:`_linkify_prose_core` with a block-level list transform,
    ``markdown``-only: consecutive lines matching :data:`_LIST_ITEM_RE`
    become nested ``<ul>``/``<ol>``/``<li>`` (see :func:`_render_list_run`),
    each item's text still running through the ordinary escape/linkify(/
    inline-markdown) core. Text with no list lines round-trips through a
    single prose block, so it is byte-identical to calling the core
    directly — see :func:`_split_list_blocks`. ``markdown=False`` skips
    the split entirely (zero cost, zero behaviour change) — lists are a
    markdown-mode feature, same gate as bold/italic/code."""
    if not markdown:
        return _linkify_prose_core(
            prose,
            footnotes,
            markdown=markdown,
            compact=compact,
            local=local,
            callouts=callouts,
            claims=claims,
            pending_claims=pending_claims,
            refuted_claims=refuted_claims,
            hypothesis_claims=hypothesis_claims,
            handles=handles,
            canonical_handles=canonical_handles,
        )

    def _render_line(line: str) -> str:
        return _linkify_prose_core(
            line,
            footnotes,
            markdown=markdown,
            compact=compact,
            local=local,
            callouts=callouts,
            claims=claims,
            pending_claims=pending_claims,
            refuted_claims=refuted_claims,
            hypothesis_claims=hypothesis_claims,
            handles=handles,
            canonical_handles=canonical_handles,
        )

    out: list[str] = []
    for is_list, lines in _split_list_blocks(prose):
        if is_list:
            out.append(_render_list_run(lines, _render_line))
        else:
            out.append(_render_line("\n".join(lines)))
    return "".join(out)


def _linkify_prose_core(
    prose: str,
    footnotes: dict[tuple[str, str, str | None], int] | None = None,
    *,
    markdown: bool = False,
    compact: bool = False,
    local: frozenset[str] | None = None,
    callouts: dict[str, str] | None = None,
    claims: frozenset[str] | None = None,
    pending_claims: Mapping[str, int] | None = None,
    refuted_claims: Mapping[str, int] | None = None,
    hypothesis_claims: frozenset[str] | None = None,
    handles: Mapping[str, tuple[str, bool, int]] | None = None,
    canonical_handles: bool = False,
) -> str:
    """Replace every ``kind:ref``, bare conv handle, and bare paper
    cite_key in plain prose with an anchor — single pass so we never
    double-match inside an anchor we just produced.

    Text *between* matches (and any match that falls through to plain
    text) is HTML-escaped; only ``_render_anchor`` emits live markup.
    Walking the matches by hand (rather than ``re.sub``) lets us escape
    the inter-match gaps — ``re.sub`` would copy them through verbatim.

    ``markdown`` renders the bold/code subset over escaped prose with
    anchors stashed, so emphasis can span links without parsing their HTML.
    ``compact`` collapses bare ``§``/``¶`` refs to a 1-char
    superscript sigil so they don't break reading flow. Called per-block
    by :func:`_linkify_prose` (the block-level list-transform wrapper) —
    this function itself never sees a multi-block split, only either the
    whole prose (no lists) or one already-carved block/list-item's text."""
    if not prose:
        return ""

    # Code and math are literal contexts; emphasis is not. Scan the raw
    # prose before replacing links, and bisect the merged spans per match.
    protected: list[tuple[int, int]] = []
    protected_starts: list[int] = []
    if handles and markdown:
        raw_spans: list[tuple[int, int]] = []
        for rx in (
            _MD_EMPTY_BASE_MATH,
            _MD_MATH,
            _CODE_SPAN_RE,
        ):
            raw_spans.extend((m.start(), m.end()) for m in rx.finditer(prose))
        raw_spans.sort()
        for s, e in raw_spans:
            if protected and s < protected[-1][1]:
                if e > protected[-1][1]:
                    protected[-1] = (protected[-1][0], e)
            else:
                protected.append((s, e))
        protected_starts = [s for s, _e in protected]

    def _in_protected(pos: int) -> bool:
        i = bisect.bisect_right(protected_starts, pos) - 1
        return i >= 0 and pos < protected[i][1]

    def _dispatch(m: re.Match[str]) -> str:
        # Draft bracket forms — checked first; their groups
        # are consumed before the bare ``kind:ref`` alternatives.
        if m.group("auth") is not None:
            return _render_authoring(
                m.group("auth"), compact=compact, local=local, callouts=callouts
            )
        if m.group("disp") is not None:
            return _render_display_link(m.group("disp"), m.group("tgt"), m.group(0))
        if m.group("claimhead") is not None:
            return _render_claim_hub(
                m.group("claimhead"),
                claims=claims,
                pending_claims=pending_claims,
                refuted_claims=refuted_claims,
                hypothesis_claims=hypothesis_claims,
                compact=compact,
                local=local,
                callouts=callouts,
            )
        if m.group("bare") is not None:
            return _render_bare_bracket(
                m.group("bare") + (m.group("sel") or ""),
                compact=compact,
                local=local,
                callouts=callouts,
            )
        if m.group("ref") is not None:
            kind = m.group("kind")
            raw_id = m.group("id")
            chunk = m.group("chunk")
            # Allowlist gate: skip kinds that look like ``noun:value``
            # in prose but aren't precis kinds (user:asa, tag:open).
            if kind not in _LINKIFY_KINDS or kind in _LOW_SIGNAL_KINDS:
                return escape(m.group(0))
            # Compact draft reader: a bare ``paper:slug~n`` citation also
            # collapses to a ``§`` superscript so it doesn't break flow.
            if compact and kind == "paper":
                return _render_compact_cite(raw_id, chunk, local=local)
            anchor = _render_anchor(kind, raw_id, chunk)
            if footnotes:
                # Footnote numbering keys on the bare id (no leading ``#``)
                # — same shape ``mentions.extract_handles`` produced.
                n = footnotes.get((kind, raw_id.lstrip("#"), chunk))
                if n is not None:
                    anchor += _footnote_marker(n)
            return anchor
        if m.group("bare_conv") is not None:
            whole = m.group("bare_conv")
            slug = whole
            chunk = None
            if "~" in slug:
                slug, _, suffix = slug.partition("~")
                chunk = "~" + suffix
            return _render_anchor("conv", slug, chunk)
        if m.group("bare_paper") is not None:
            whole = m.group("bare_paper")
            slug = whole
            chunk = None
            if "~" in slug:
                slug, _, suffix = slug.partition("~")
                chunk = "~" + suffix
            if compact:
                return _render_compact_cite(slug, chunk, local=local)
            return _render_anchor("paper", slug, chunk)
        if m.group("bhandle") is not None:
            return _render_bare_handle(
                m.group("bhandle"),
                handles=handles,
                canonical_handles=canonical_handles,
            )
        return escape(m.group(0))

    # The handle alternative only exists when ``handles`` is non-empty —
    # without a resolved map a handle-shaped word can't even match.
    pattern = _COMBINED_PATTERN_HANDLE if handles else _COMBINED_PATTERN
    out: list[str] = []
    anchors: list[str] = []
    anchor_prefix = f"\x00link{uuid.uuid4().hex}:" if markdown else ""
    last = 0
    for m in pattern.finditer(prose):
        if (
            handles
            and m.group("bhandle") is not None
            and (
                handle_registry.normalize(m.group("bhandle")) not in handles
                or _in_protected(m.start())
            )
        ):
            # Unresolved handles and code/math stay in the escaped prose.
            continue
        out.append(escape(prose[last : m.start()]))
        rendered = _dispatch(m)
        if markdown:
            # Keep Markdown away from generated HTML, without splitting
            # emphasis pairs. Preserve the match's boundary character classes:
            # gr5*word* must not gain italics because gr5 became a sentinel.
            # The word stand-in sits outside _MD_EMPTY_BASE_MATH's ASCII
            # base, so a following ``$_{2}$`` can't swallow the sentinel.
            left = "æ" if re.match(r"\w", m.group(0)[0]) else ":"
            right = "æ" if re.match(r"\w", m.group(0)[-1]) else ":"
            out.append(f"{left}{anchor_prefix}{len(anchors)}\x00{right}")
            anchors.append(rendered)
        else:
            out.append(rendered)
        last = m.end()
    out.append(escape(prose[last:]))
    html = "".join(out)
    if markdown:
        html = _md_inline(html)
        html = re.sub(
            rf"[æ:]{re.escape(anchor_prefix)}(\d+)\x00[æ:]",
            lambda m: anchors[int(m.group(1))],
            html,
        )
    return html


_CHIP_CLS = (
    "inline-block max-w-[12rem] truncate rounded bg-surface-muted px-1.5 py-0.5 "
    "text-info-strong hover:bg-surface-emphasis align-middle"
)


def popover_chip(
    label: str, href: str, preview_url: str | None, *, warn: str | None = None
) -> Markup:
    """A sidebar reference chip — chip-styled, carrying the same lazy
    hover-preview popover as an inline ref when ``preview_url`` is given
    (so the cited quote shows on hover). External links (no preview) get
    a plain new-tab chip. ``label`` / ``href`` are escaped here.

    When ``warn`` is given, a red ▲ is appended (with ``warn`` as its
    tooltip) — used by the draft reader to flag a cited paper whose PDF is
    held but missing on disk. Chip + marker are wrapped in one inline-flex
    span so they stay glued together when the chip row wraps."""
    safe_label = escape(label)
    if preview_url is None:
        anchor = (
            f'<a class="{_CHIP_CLS}" href="{escape(href)}" '
            f'target="_blank" rel="noopener nofollow">{safe_label}</a>'
        )
    else:
        anchor = _anchor_html(
            href=escape(href),
            preview_url=escape(preview_url),
            label=safe_label,
            anchor_cls=_CHIP_CLS,
        )
    if not warn:
        return Markup(anchor)
    safe_warn = escape(warn)
    return Markup(
        f'<span class="inline-flex items-center gap-0.5">{anchor}'
        f'<span class="text-danger" role="img" title="{safe_warn}" '
        f'aria-label="{safe_warn}">&#9650;</span></span>'
    )


def render_markdown(value: str) -> Markup:
    """Render the bold / code / sub / sup markdown subset on plain text —
    no ref-linking (so it's safe to use inside a hover popover without
    spawning nested ref anchors). Math ($…$) is left for client KaTeX."""
    if not value:
        return Markup("")
    return Markup(_md_inline(escape(str(value))))


# ── TOON / TSV tabular rendering ─────────────────────────────────────
#
# Handler ``get`` output is plain text, but a lot of it is *tabular*:
# every ``Next:`` hint block is a TOON table (tab-separated rows, the
# header wrapped in ``{...}`` — see ``precis.format.toon``), and the
# oracle kind is used as a general tab-delimited text share. Inside a
# ``<pre>`` those tabs land on fixed 8-col tab-stops, so the columns
# don't line up and the tabularity is invisible. ``linkify_toon`` splits
# the body into prose runs (linkified + whitespace-preserved as before)
# and tab-separated runs (rendered as aligned HTML ``<table>``s), so a
# shared table reads as a table on the web.

_TOON_TAB = "\t"

#: ``doi:10.…/…`` tokens inside otherwise-plain citation text (the rxn
#: source cells — "nasa7-fit: Glarborg et al. (2018),
#: doi:10.1016/j.pecs.2018.01.002"). Trailing punctuation is excluded so a
#: sentence-final DOI keeps its period. ``linkify_toon``'s ``doi_links``
#: map (lower DOI → URL) turns each into an anchor (gr489578).
_DOI_CITE_RE = re.compile(
    r"(?i)\bdoi:\s*(10\.\d{4,9}/[^\s<>'\"`{}]*[^\s<>'\"`{}.,;:)\]])"
)

#: A stashed DOI token rides the escaping passes as a NUL-bracketed
#: sentinel — the ``doi`` prefix keeps it disjoint from ``_md_inline``'s
#: ``\x00<N>\x00`` slots — then becomes an anchor on the final HTML.
_DOI_SENTINEL = re.compile(r"\x00doi(\d+)\x00")


def extract_dois(text: str) -> list[str]:
    """Every ``doi:``-prefixed DOI in plain ``text``, lowercased and
    deduped in order — the key set a ``doi_links`` map must cover."""
    return list(
        dict.fromkeys(m.group(1).lower() for m in _DOI_CITE_RE.finditer(text or ""))
    )


def _toon_header_cells(cells: list[str]) -> list[str] | None:
    """If ``cells`` is a TOON braced header (``{col1<TAB>col2}``), return
    the de-braced column names; else ``None``.

    The braces are visible markers on the first cell's open and the last
    cell's close (``precis.format.toon._braced_header``), so we peel one
    ``{`` off the front and one ``}`` off the back.
    """
    if not cells:
        return None
    first, last = cells[0], cells[-1]
    if not (first.startswith("{") and last.endswith("}")):
        return None
    out = list(cells)
    out[0] = out[0][1:]
    out[-1] = out[-1][:-1]
    return out


_TOON_TD = (
    "border border-line px-2 py-1 align-top text-fg-secondary "
    "whitespace-pre-wrap break-words"
)
_TOON_TH = (
    "border border-line bg-surface-subtle px-2 py-1 text-left "
    "font-semibold text-fg-muted whitespace-pre-wrap break-words"
)


def _render_text_table(
    header: list[str] | None,
    rows: list[list[str]],
    render_inline: Callable[[str], str],
) -> str:
    """TOON and Markdown tables share the surrounding prose's inline renderer."""
    ncols = max((len(r) for r in rows), default=0)
    if header is not None:
        ncols = max(ncols, len(header))

    def _cell(text: str, cls: str) -> str:
        return f'<td class="{cls}">{render_inline(text)}</td>'

    parts: list[str] = ['<table class="my-2 border-collapse text-xs font-sans">']
    if header is not None:
        cells = header + [""] * (ncols - len(header))
        head = "".join(f'<th class="{_TOON_TH}">{render_inline(c)}</th>' for c in cells)
        parts.append(f"<thead><tr>{head}</tr></thead>")
    parts.append("<tbody>")
    for row in rows:
        padded = row + [""] * (ncols - len(row))
        tds = "".join(_cell(c, _TOON_TD) for c in padded)
        parts.append(f"<tr>{tds}</tr>")
    parts.append("</tbody></table>")
    return "".join(parts)


def linkify_toon(
    value: str,
    footnotes: dict[tuple[str, str, str | None], int] | None = None,
    doi_links: dict[str, str] | None = None,
    *,
    handles: Mapping[str, tuple[str, bool, int]] | None = None,
) -> Markup:
    """Linkify a body, rendering tab-separated and Markdown runs as tables.

    A drop-in replacement for ``linkify_refs`` on ref-detail bodies. Runs
    of consecutive lines that each contain a tab are rendered as an
    aligned ``<table>`` (a TOON ``{...}`` header row becomes a ``<thead>``).
    With ``handles``, prose renders safe Markdown blocks, preserving single
    newlines for existing line-oriented memories. Without it, prose retains
    its legacy ``whitespace-pre-wrap`` block. A lone tab-bearing line without
    a ``{...}`` header is
    left as prose — the guard keeps an incidental tab from becoming a
    one-row table.

    ``doi_links`` maps a lowercased DOI to its in-app URL; each
    ``doi:<id>`` token then renders as an anchor (gr489578). ``None``
    leaves the text untouched — the caller skips the lookup entirely.

    ``handles`` enables Markdown blocks, tables, fenced code, inline rendering and
    batch-resolved bare handles, identically in prose, headers and cells.
    Resolved records use their canonical reader URLs; code spans and fenced
    blocks stay literal. ``None`` keeps the legacy presentation for other callers.

    Returns :class:`markupsafe.Markup` (safe HTML — cells + prose are
    escaped by :func:`_linkify_prose`).
    """
    if not value:
        return Markup("")
    text = str(value)
    doi_stash: list[tuple[str, str]] = []
    if doi_links:

        def _stash(m: re.Match[str]) -> str:
            doi_stash.append((m.group(0), doi_links.get(m.group(1).lower(), "")))
            return f"\x00doi{len(doi_stash) - 1}\x00"

        text = _DOI_CITE_RE.sub(_stash, text)
    lines = text.split("\n")
    out: list[str] = []
    prose: list[str] = []

    def _literal_code(value: str) -> str:
        if not doi_stash:
            return value
        return _DOI_SENTINEL.sub(lambda match: doi_stash[int(match.group(1))][0], value)

    def _inline(value: str) -> str:
        code_spans: list[str] = []

        def _hide_code(match: re.Match[str]) -> str:
            code_spans.append(str(render_markdown(_literal_code(match.group(0)))))
            return f"\x00tooncode {len(code_spans) - 1}\x00"

        if handles is not None:
            value = _CODE_SPAN_RE.sub(_hide_code, value)
        rendered = str(
            linkify_refs(
                value,
                footnotes,
                markdown=handles is not None,
                handles=handles,
                canonical_handles=True,
            )
        )
        if not code_spans:
            return rendered
        return re.sub(
            r"\x00tooncode (\d+)\x00",
            lambda match: code_spans[int(match.group(1))],
            rendered,
        )

    def _flush_prose() -> None:
        if not prose:
            return
        source = "\n".join(prose)
        if handles is None:
            out.append(f'<div class="whitespace-pre-wrap">{_inline(source)}</div>')
        else:
            md = MarkdownIt("commonmark", {"html": False})
            renderer = RendererHTML()
            # CommonMark normalizes NULs; protect our DOI sentinels while
            # parsing blocks, then restore them before inline/code rendering.
            null_marker = f"toon-null-{uuid.uuid4().hex}"
            tokens = md.parse(source.replace("\x00", null_marker))
            for index, token in enumerate(tokens):
                token.content = token.content.replace(null_marker, "\x00")
                if token.type == "inline":
                    out.append(
                        '<span class="whitespace-pre-wrap">'
                        f"{_inline(token.content)}</span>"
                    )
                elif token.type in {"code_block", "fence"}:
                    out.append(
                        f"<pre><code>{escape(_literal_code(token.content))}</code></pre>"
                    )
                else:
                    classes = {
                        "bullet_list_open": "list-disc pl-5 my-2",
                        "ordered_list_open": "list-decimal pl-5 my-2",
                        "blockquote_open": "border-l pl-4 my-2",
                        "heading_open": "font-semibold my-2",
                        "paragraph_open": "my-2",
                    }
                    if token.type in classes:
                        token.attrSet("class", classes[token.type])
                    out.append(renderer.renderToken(tokens, index, md.options, {}))
        prose.clear()

    i, n = 0, len(lines)
    while i < n:
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})", lines[i])
        if handles is not None and fence:
            _flush_prose()
            marker = fence.group(1)
            i += 1
            code: list[str] = []
            while i < n:
                closing = lines[i].strip()
                if len(closing) >= len(marker) and set(closing) == {marker[0]}:
                    i += 1
                    break
                code.append(lines[i])
                i += 1
            code_text = escape(_literal_code("\n".join(code)))
            out.append(f"<pre><code>{code_text}</code></pre>")
        elif (
            handles is not None
            and lines[i].lstrip().startswith("|")
            and i + 1 < n
            and lines[i + 1].lstrip().startswith("|")
            and parse_markdown_table("\n".join(lines[i : i + 2])) is not None
        ):
            run: list[str] = []
            while i < n and lines[i].lstrip().startswith("|"):
                run.append(lines[i])
                i += 1
            table = parse_markdown_table("\n".join(run))
            assert table is not None  # header and separator passed the lookahead
            _flush_prose()
            out.append(_render_text_table(table["header"], table["rows"], _inline))
        elif _TOON_TAB in lines[i]:
            run = []
            while i < n and _TOON_TAB in lines[i]:
                run.append(lines[i])
                i += 1
            has_header = _toon_header_cells(run[0].split(_TOON_TAB)) is not None
            if has_header or len(run) >= 2:
                _flush_prose()
                rows = [line.split(_TOON_TAB) for line in run]
                header = _toon_header_cells(rows[0])
                out.append(
                    _render_text_table(
                        header, rows[1:] if has_header else rows, _inline
                    )
                )
            else:
                prose.extend(run)
        else:
            prose.append(lines[i])
            i += 1
    _flush_prose()
    html_out = "".join(out)
    if doi_stash:

        def _unstash(m: re.Match[str]) -> str:
            raw, url = doi_stash[int(m.group(1))]
            if not url:
                return escape(raw)
            return (
                f'<a class="{_ANCHOR_CLS}" href="{escape(url, quote=True)}">'
                f"{escape(raw)}</a>"
            )

        html_out = _DOI_SENTINEL.sub(_unstash, html_out)
    return Markup(html_out)


# Match complete math spans before looking for cloze separators inside them.
_ANKI_MATH_RE = re.compile(
    r"<anki-mathjax>.*?</anki-mathjax>|\\\(.*?\\\)|\\\[.*?\\\]", re.DOTALL
)
# The atomic token prevents backtracking into a formula to find :: or }}.
_CLOZE_TOKEN = rf"(?>{_ANKI_MATH_RE.pattern}|.)"
_CLOZE_DISPLAY_RE = re.compile(
    rf"\{{\{{c(\d+)::({_CLOZE_TOKEN}+?)(?:::({_CLOZE_TOKEN}+?))?\}}\}}", re.DOTALL
)


#: Attribute-less list tags a card's Back Extra carries (the symbol glossary,
#: ``precis-cloze`` rule 7), restored after escaping when a caller asks. None
#: is a formatting element, so an unclosed one ends with its container.
_CARD_HTML_RE = re.compile(r"&lt;(/?(?:ul|ol|li)|(?:hr|br) ?/?)&gt;", re.IGNORECASE)


def _render_card_text(text: str, *, card_html: bool = False) -> str:
    def prose(raw: str) -> str:
        escaped = escape(raw)
        return _CARD_HTML_RE.sub(r"<\1>", escaped) if card_html else escaped

    out: list[str] = []
    pos = 0
    for match in _ANKI_MATH_RE.finditer(text):
        out.append(prose(text[pos : match.start()]))
        math = match[0]
        if math.startswith("<anki-mathjax>"):
            tex = unescape(
                math.removeprefix("<anki-mathjax>").removesuffix("</anki-mathjax>")
            )
        else:
            tex = math[2:-2]
        mode = "block" if math.startswith(r"\[") else "inline"
        out.append(f'<span data-cloze-math="{mode}">{escape(tex)}</span>')
        pos = match.end()
    out.append(prose(text[pos:]))
    return "".join(out)


def render_cloze(text: str, *, card_html: bool = False) -> Markup:
    """Render an Anki cloze body legibly instead of printing raw markup.

    ``{{c1::answer::hint}}`` → the *answer*, styled as a highlighted
    deletion with the cloze index as a small superscript and the hint (if
    any) on hover. Both prose and formula source are HTML-escaped. Complete
    Anki math spans become targets for the shared client-side KaTeX renderer.
    ``card_html`` renders the Back Extra list tags (``ul``, ``ol``, ``li``,
    ``hr``, ``br``, no attributes) in the prose; every other tag stays escaped.
    """
    out: list[str] = []
    pos = 0
    for m in _CLOZE_DISPLAY_RE.finditer(text or ""):
        out.append(_render_card_text(text[pos : m.start()], card_html=card_html))
        idx, answer, hint = m.group(1), m.group(2), m.group(3)
        title = f"cloze c{escape(idx)}"
        if hint:
            title += f" · hint: {escape(hint)}"
        out.append(
            f'<span class="rounded bg-warning-muted text-warning-deep px-1 '
            f'border-b border-dotted border-warning-emphasis" title="{title}">'
            f"{_render_card_text(answer, card_html=card_html)}"
            f'<sup class="text-[0.6em] text-warning-soft ml-0.5">c{escape(idx)}</sup>'
            f"</span>"
        )
        pos = m.end()
    out.append(_render_card_text(text[pos:] if text else "", card_html=card_html))
    return Markup("".join(out))


def render_cloze_masked(text: str) -> Markup:
    """Render an Anki cloze body as a self-quiz: every gap masked until hover.

    Same escaping contract as :func:`render_cloze`. Each deletion renders as a
    ``.cloze-gap`` box: the answer sits inside it rendered but visibility-
    hidden so the box takes the answer's own width (the page CSS overlays a
    ``.cloze-blank`` dash and reveals the answer on hover/focus — no reflow,
    gr813512), and the gaps are labelled ``c1``, ``c2``, … in order of
    appearance — the quiz numbering starts at c1 and is positional,
    independent of the card's own ``{{cN}}`` indices. The hint, when present,
    rides the ``title=`` tooltip.
    """
    out: list[str] = []
    pos = 0
    for gap, m in enumerate(_CLOZE_DISPLAY_RE.finditer(text or ""), start=1):
        out.append(_render_card_text(text[pos : m.start()]))
        _idx, answer, hint = m.group(1), m.group(2), m.group(3)
        title = "hover to reveal"
        if hint:
            title += f" · hint: {escape(hint)}"
        out.append(
            f'<span class="cloze-mask" tabindex="0" title="{title}">'
            f'<span class="cloze-gap">'
            f'<span class="cloze-answer">{_render_card_text(answer)}</span>'
            f'<span class="cloze-blank" aria-hidden="true">&mdash;</span>'
            f"</span>"
            f'<sup class="cloze-index">c{gap}</sup>'
            f"</span>"
        )
        pos = m.end()
    out.append(_render_card_text(text[pos:] if text else ""))
    return Markup("".join(out))


__all__ = [
    "extract_dois",
    "linkify_refs",
    "linkify_toon",
    "popover_chip",
    "render_cloze",
    "render_cloze_masked",
    "render_markdown",
]
