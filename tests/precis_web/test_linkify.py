"""Tests for the inline ``kind:ref`` linkifier filter.

Pure Python — no Postgres, no FastAPI. The HTML routes that consume the
filter's output (``/preview/...``, ``/r/...``) are exercised in
``test_routes.py`` with the FakeStore fixture.
"""

from __future__ import annotations

import re

from precis_web.linkify import linkify_refs, render_cloze, render_markdown


def test_escaped_dollars_render_as_isolated_spans() -> None:
    """gr515227: ``\\$`` (title_md's literal-dollar marker) renders as its
    own ``<span>$</span>`` element — KaTeX auto-render pairs ``$…$``
    delimiters only within a single text node, so two escaped dollars in
    one title can never collapse into fake math in the browser."""
    out = str(render_markdown("The \\$100 and \\$200 laptops"))
    assert out.count("<span>$</span>") == 2
    assert "$100" not in out and "$200" not in out


def test_no_refs_passes_through_unchanged() -> None:
    assert str(linkify_refs("just plain prose here")) == "just plain prose here"


def test_simple_paper_ref_becomes_anchor() -> None:
    out = str(linkify_refs("See paper:acheson26 for details."))
    assert 'href="/r/paper/acheson26"' in out
    assert "paper:acheson26" in out  # display preserved
    assert 'hx-get="/preview/paper/acheson26"' in out


def test_numeric_ref_strips_hash_in_url() -> None:
    out = str(linkify_refs("memory:#6184 covers this."))
    assert 'href="/r/memory/6184"' in out
    # Display preserves the user's literal text including the ``#``.
    assert "memory:#6184" in out


def test_numeric_ref_without_hash_resolves_same() -> None:
    out = str(linkify_refs("memory:6184 covers this."))
    assert 'href="/r/memory/6184"' in out


def test_paper_chunk_address_carried_through() -> None:
    out = str(linkify_refs("paper:acheson26~7 page reference"))
    assert 'href="/r/paper/acheson26?chunk=7"' in out
    # Display shows the full address.
    assert "paper:acheson26~7" in out


def test_paper_chunk_range_address() -> None:
    out = str(linkify_refs("paper:inamuddin21~5..9 for this."))
    assert "?chunk=5..9" in out


def test_paper_page_address_uses_p_prefix() -> None:
    out = str(linkify_refs("paper:inamuddin21~p23 talks about it."))
    assert "?chunk=p23" in out


def test_multiple_refs_in_one_string() -> None:
    out = str(linkify_refs("see paper:foo and memory:42 for context"))
    assert 'href="/r/paper/foo"' in out
    assert 'href="/r/memory/42"' in out


def test_untrusted_html_is_escaped_not_rendered() -> None:
    """Regression — a raw ``<title or DOI>`` placeholder in a planner
    prompt used to render as a live ``<title>`` element, flipping the
    HTML tokenizer to RAWTEXT and swallowing the rest of the page
    (every inline ``<script>`` after it stopped firing — the Todo
    filter/collapse buttons went dead with no JS error). Input is plain
    text now: angle brackets are escaped, never opened as a tag."""
    out = str(
        linkify_refs(
            'search q=\'<title or DOI>\' then mint create {"path": "finding/put"}'
        )
    )
    assert "<title" not in out  # no live element
    assert "&lt;title or DOI&gt;" in out


def test_script_injection_is_escaped() -> None:
    """Stored-XSS guard: a todo/memory body containing a ``<script>`` is
    escaped to inert text, not executed."""
    out = str(linkify_refs("<script>alert(1)</script>"))
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_literal_html_tags_in_text_are_escaped_but_ref_still_links() -> None:
    """A literal ``<code>`` in plain text is escaped (it is not a real
    code block — every caller passes text, not HTML), and a real
    ``kind:ref`` mention beside it still linkifies."""
    out = str(linkify_refs("Use <code>X</code> with paper:acheson26"))
    assert "<code>" not in out
    assert "&lt;code&gt;" in out
    assert 'href="/r/paper/acheson26"' in out


def test_foreign_anchor_markup_is_escaped() -> None:
    """An ``<a href=...>`` typed into a body is inert text, not a live
    link — only the anchors this filter generates are trusted."""
    raw = 'click <a href="elsewhere">paper:foo</a> here'
    out = str(linkify_refs(raw))
    assert '<a href="elsewhere">' not in out
    assert "&lt;a href=" in out
    # Our own generated anchor for the ref is still emitted.
    assert 'href="/r/paper/foo"' in out


def test_word_boundary_prevents_runon_capture() -> None:
    """``memory:6184foobar`` should NOT capture — the regex requires that
    the id be followed by a non-word character (or end of string)."""
    out = str(linkify_refs("ids like memory:6184foobar should not link"))
    assert 'href="/r/memory/' not in out


def test_anchor_uses_settimeout_for_hover_delay() -> None:
    """The hover delay rides through a setTimeout/clearTimeout pair on the
    outer span — NOT Alpine's ``.debounce`` modifier. The debounce form
    had a race where a delayed mouseenter would fire after mouseleave
    already closed the popover, leaving an orphaned card on screen."""
    out = str(linkify_refs("paper:acheson26"))
    assert "@mouseenter.debounce" not in out  # the bug — must stay removed
    # clearTimeout on both enter (idempotency) and leave (cancel pending).
    assert "clearTimeout(hoverTimer)" in out
    assert "setTimeout(() => {" in out


def test_anchor_has_htmx_eager_preview_attributes() -> None:
    """gripe 56681 residual: the preview fragment starts fetching the
    INSTANT the pointer enters (no 200ms wait), so it's already loaded by
    the time the (separately-debounced) hover-intent SHOWS the card. Only
    once — the fetch is cached after the first hover."""
    out = str(linkify_refs("paper:acheson26"))
    assert 'hx-trigger="mouseenter once"' in out
    assert "delay:200ms" not in out  # that delay now gates the SHOW, not the fetch


def test_popover_teleported_to_body() -> None:
    """gripe 56806: the popover card lives in a ``<template x-teleport=
    "body">`` so Alpine relocates it to <body> at init, escaping any
    overflow-clipped ancestor pane (smartdraft's reader columns)."""
    out = str(linkify_refs("paper:acheson26"))
    assert '<template x-teleport="body">' in out
    assert "ref-popover" in out


def test_popover_card_is_seeded_so_a_slow_fetch_is_never_a_blank_box() -> None:
    """The 200ms hover-intent timer reveals the card independently of the
    fetch, so a preview slower than that used to paint an empty white box —
    the "sometimes it shows nicely, sometimes just an empty box" flake (and
    only ever on the FIRST hover of an anchor, since ``once`` caches the
    result for the rest of the page's life). The card ships with a
    ``loading…`` seed that the htmx swap replaces."""
    out = str(linkify_refs("paper:acheson26"))
    card = out[out.index('<template x-teleport="body">') :]
    assert "loading…" in card
    assert "ref-popover-status" in card  # the hook base.html.j2 rewrites on error
    # …and it really is INSIDE the card (so hx-swap="innerHTML" clears it),
    # not a sibling that would survive the swap and stack above the preview.
    assert 'hx-swap="innerHTML"' in out
    assert card.rstrip().endswith("</span></template></span>")


def test_popover_hx_target_is_unique_id_not_dom_adjacency() -> None:
    """Once teleported, the card is no longer a DOM sibling of the anchor,
    so ``hx-target`` can't rely on ``next .ref-popover`` any more — each
    anchor mints its own popover id and targets it directly."""
    out = str(linkify_refs("paper:acheson26"))
    assert 'hx-target="next .ref-popover"' not in out
    m = re.search(r'id="(refpop-[0-9a-f]+)"', out)
    assert m is not None
    assert f'hx-target="#{m.group(1)}"' in out


def test_teleported_card_has_its_own_pointer_bridge() -> None:
    """gripe 56806 regression #1: moving the pointer from the (now
    teleported) trigger across the gap onto the card must not close it —
    the card gets its own mouseenter (cancel the pending close) / mouseleave
    (schedule one) pair sharing the wrapper's component state."""
    out = str(linkify_refs("paper:acheson26"))
    card_start = out.index('<template x-teleport="body">')
    card = out[card_start:]
    assert '@mouseenter="clearTimeout(closeTimer); hovered = true"' in card
    assert "closeTimer = setTimeout(() => { hovered = false; " in card


def test_wrapper_close_is_delayed_not_immediate() -> None:
    """The wrapper's mouseleave used to close instantly; now it schedules a
    ~120ms close so the pointer has time to reach the teleported card."""
    out = str(linkify_refs("paper:acheson26"))
    enter_idx = out.index("@mouseenter=")
    leave_idx = out.index("@mouseleave=", enter_idx)
    wrapper_leave = out[leave_idx : out.index('"', out.index('"', leave_idx) + 1)]
    assert "closeTimer = setTimeout" in wrapper_leave


def test_anchor_has_no_per_anchor_window_listeners() -> None:
    """gr171760: an anchor-heavy draft (thousands of refs) used to attach
    THREE window-scoped listeners PER anchor (``@scroll.window.capture``,
    ``@keydown.escape.window``, ``@ref-popover-open.window``) — thousands of
    capture-phase handlers firing on every scroll tick. That coordination
    now lives in one delegated listener pair installed once, page-wide, by
    ``templates/base.html.j2`` (``window.__refPopover``) — so a single
    anchor's markup must carry none of these three any more."""
    out = str(linkify_refs("paper:acheson26"))
    assert "@scroll.window.capture=" not in out
    assert "@keydown.escape.window=" not in out
    assert "@ref-popover-open.window=" not in out
    assert "$dispatch('ref-popover-open'" not in out


def test_anchor_delegates_open_close_to_shared_popover_registry() -> None:
    """Each anchor calls into the shared ``window.__refPopover`` registry
    instead of managing cross-anchor coordination itself: ``open($el)`` on
    hover-in (closes whichever OTHER popover is open, tracks this one) and
    ``release($el)`` on every close path (mouseleave-delay / click-outside /
    card mouseleave), so a later page-wide Escape/scroll is a no-op once
    this popover has already closed."""
    out = str(linkify_refs("paper:acheson26"))
    assert "window.__refPopover.open(el)" in out
    assert out.count("window.__refPopover.release($el)") >= 2
    # The wrapper carries its popover id as a data attribute so the shared,
    # delegated scroll listener (base.html.j2) can find its teleported card
    # without needing Alpine's own (per-component) ``$refs``.
    m = re.search(r'id="(refpop-[0-9a-f]+)"', out)
    assert m is not None
    assert f'data-popid="{m.group(1)}"' in out


def test_popover_card_own_mouseleave_still_shares_close_expr() -> None:
    """The teleported card's own mouseleave still schedules the SAME
    delayed-close (which also releases it from the shared registry) as the
    wrapper's — leaving either one starts one countdown, re-entering either
    one cancels it (gripe 56806's "pointer bridge")."""
    out = str(linkify_refs("paper:acheson26"))
    card_start = out.index('<template x-teleport="body">')
    card = out[card_start:]
    assert "closeTimer = setTimeout(() => { hovered = false; " in card
    assert "window.__refPopover.release($el); }, 120)" in card


def test_popover_closes_on_click_outside() -> None:
    """Belt-and-suspenders for Safari, where touch/scroll can leave a
    popover open with no follow-up mouseleave."""
    out = str(linkify_refs("paper:acheson26"))
    assert "@click.outside=" in out


def test_hover_listeners_on_outer_span_not_anchor() -> None:
    """Listeners must live on the outer wrapper so moving the cursor
    from the anchor onto the popover doesn't fire mouseleave on the
    anchor and close the popover before the user can read it."""
    out = str(linkify_refs("paper:acheson26"))
    # The outer x-data span carries the handlers — find the open of
    # the x-data span and verify @mouseenter is on it, not on <a>.
    open_idx = out.index("<span x-data")
    anchor_idx = out.index("<a class=")
    enter_idx = out.index("@mouseenter")
    assert open_idx < enter_idx < anchor_idx


def test_empty_string_returns_empty() -> None:
    assert str(linkify_refs("")) == ""


def test_none_value_returns_empty() -> None:
    # `value` isn't Optional, but the `if not value` guard makes None a
    # genuinely handled case (Jinja passes raw, possibly-NULL DB fields).
    assert str(linkify_refs(None)) == ""  # type: ignore[arg-type]


# ---- Allowlist gate (no false positives on prose tokens) -------------


def test_user_colon_handle_is_NOT_linkified() -> None:
    """``user:asa`` is prose shorthand, not a precis kind. Must fall
    through to plain text so the resolver doesn't get a 404 request."""
    out = str(linkify_refs("asked user:asa about it"))
    assert "/r/user/asa" not in out
    assert "user:asa" in out
    assert "<a" not in out


def test_note_colon_thing_is_NOT_linkified() -> None:
    out = str(linkify_refs("note:keep this in mind"))
    assert "/r/note/" not in out
    assert "<a" not in out


def test_tag_colon_value_is_NOT_linkified() -> None:
    """``tag:open`` etc. are ambient tag namespaces, not refs."""
    out = str(linkify_refs("filed under tag:open and tier:dream"))
    assert "/r/tag/" not in out
    assert "/r/tier/" not in out
    assert "<a" not in out


def test_real_kind_in_allowlist_still_linkifies() -> None:
    """Regression check — the allowlist gate must not break the
    happy path for every kind we DO want as a link."""
    for kind in [
        "memory",
        "todo",
        "paper",
        "patent",
        "youtube",
        "perplexity-research",
    ]:
        out = str(linkify_refs(f"see {kind}:foo for context"))
        assert f"/r/{kind}/foo" in out, f"{kind} should linkify"


# ---- Popover layout flags (whitespace + max-height) ------------------


def test_popover_breaks_inherited_pre_whitespace() -> None:
    """The popover lives inside a ``<pre class='whitespace-pre-wrap'>``
    on detail pages. Without ``whitespace-normal`` on the popover
    container the popover's own template newlines become visible
    vertical gaps in the rendered card."""
    out = str(linkify_refs("paper:acheson26"))
    assert "whitespace-normal" in out


def test_popover_caps_height_for_long_content() -> None:
    """Long titles / body previews must stay inside a scrollable box
    rather than growing the popover off-screen."""
    out = str(linkify_refs("paper:acheson26"))
    assert "max-h-96" in out  # widened for cite quotes (≤ ~20 lines)
    assert "overflow-y-auto" in out


# ---- Path-shape slugs (conv handles) ---------------------------------


def test_prefixed_conv_path_slug_linkifies() -> None:
    """``conv:discord/<server>/<channel>/<thread>`` was getting cut at
    the first ``/`` because the id-group rejected slashes."""
    handle = "discord/1490327108830892182/1515091538529619979/1515091538529619979"
    out = str(linkify_refs(f"see conv:{handle} for context"))
    assert f"/r/conv/{handle}" in out
    assert f"conv:{handle}" in out  # display preserved


def test_prefixed_conv_path_slug_with_chunk_address() -> None:
    """The ``~N`` chunk suffix rides through path slugs too."""
    handle = "discord/1490327108830892182/1515091538529619979/1515091538529619979"
    out = str(linkify_refs(f"conv:{handle}~31"))
    assert f"/r/conv/{handle}?chunk=31" in out


def test_bare_discord_handle_linkifies_to_conv() -> None:
    """Asa-bot emits ``discord/<server>/<channel>/<thread>`` without a
    ``conv:`` prefix in memory bodies. The linkifier maps the bare
    handle to the ``conv`` kind."""
    handle = "discord/1490327108830892182/1515091538529619979/1515091538529619979"
    out = str(linkify_refs(f"continued from {handle} earlier"))
    assert f"/r/conv/{handle}" in out


def test_bare_discord_handle_with_chunk_suffix() -> None:
    handle = "discord/1490327108830892182/1515091538529619979/1515091538529619979"
    out = str(linkify_refs(f"see {handle}~31"))
    assert f"/r/conv/{handle}?chunk=31" in out


def test_bare_discord_handle_requires_all_three_path_segments() -> None:
    """``discord/general`` is prose, not a conv handle — don't linkify."""
    out = str(linkify_refs("posted in discord/general"))
    assert "/r/conv/" not in out
    assert "<a" not in out


# ---- Bare paper cite_keys -------------------------------------------


def test_bare_paper_cite_key_with_chunk_address_linkifies() -> None:
    """``xu25f~12`` is unambiguously a paper chunk pointer — the
    chunk suffix disambiguates it from prose."""
    out = str(linkify_refs("see xu25f~12 for the proof"))
    assert "/r/paper/xu25f?chunk=12" in out


def test_bare_paper_cite_key_three_letter_surname() -> None:
    """Bare cite_keys without a chunk suffix need ≥3 letters of
    surname to dodge false positives like ``ml22``."""
    out = str(linkify_refs("acheson26 covers the topic"))
    assert "/r/paper/acheson26" in out


def test_bare_paper_cite_key_with_disambig_letter() -> None:
    """``futrell25b`` (the et-al disambig suffix) is a real shape."""
    out = str(linkify_refs("see futrell25b"))
    assert "/r/paper/futrell25b" in out


def test_bare_paper_two_letter_no_chunk_does_NOT_match() -> None:
    """``ml22`` / ``ai99`` are false-positive risks — require ≥3 letters
    of surname when there's no chunk suffix."""
    out = str(linkify_refs("the ml22 conference and ai99 problem"))
    assert "/r/paper/ml22" not in out
    assert "/r/paper/ai99" not in out


def test_bare_paper_two_letter_with_chunk_DOES_match() -> None:
    """With a chunk suffix the pattern relaxes: ``xu25~3`` is plausibly
    a paper chunk pointer even with a 2-letter surname."""
    out = str(linkify_refs("xu25~3 has the data"))
    assert "/r/paper/xu25?chunk=3" in out


def test_prefixed_paper_doesnt_double_linkify_into_anchor() -> None:
    """After ``paper:acheson26`` becomes an anchor, the bare-cite-key
    pass must NOT re-match ``acheson26`` inside the anchor — that would
    nest <a> tags and break the popover."""
    out = str(linkify_refs("paper:acheson26 and acheson26"))
    # Exactly two anchor opens — one for the prefixed match, one for
    # the bare cite_key in the second half. Not three.
    assert out.count("<a ") == 2


def test_prose_word_not_linkified() -> None:
    """Plain prose words without the cite_key shape don't get linkified."""
    out = str(linkify_refs("the morning paper was good"))
    assert "<a " not in out


def test_html5_not_linkified_only_one_digit() -> None:
    """``html5`` has only ONE digit — the pattern requires exactly 2."""
    out = str(linkify_refs("html5 spec"))
    assert "/r/paper/html5" not in out


def test_covid19_IS_linkified_known_acceptable_false_positive() -> None:
    """``covid19`` shaped exactly like a cite_key (5 letters + 2 digits).
    We accept this as a known false positive — the resolver 404s cleanly
    so the hover popover just shows 'no such paper'. The cost of a tight
    enough regex to exclude it would also exclude real surnames like
    ``covid``."""
    out = str(linkify_refs("covid19 study"))
    assert "/r/paper/covid19" in out


# --- Draft superset grammar -----------------------------------
# The same filter highlights the bracket / sigil forms a draft chunk may
# carry, in addition to the bare ``kind:ref`` mentions above.


def test_display_link_to_kind_ref_shows_text_not_handle() -> None:
    out = str(linkify_refs("see [the intro](memory:6184) please"))
    assert ">the intro<" in out  # display text is the anchor label
    assert "/r/memory/6184" in out  # …pointing at the resolver
    assert "memory:6184" not in out  # raw handle is hidden behind the text


def test_display_link_to_paper_chunk_carries_address() -> None:
    out = str(linkify_refs("as [Miller](paper:miller89~4) showed"))
    assert ">Miller<" in out and "/r/paper/miller89" in out
    assert "chunk=4" in out


def test_display_link_section_sigil_points_at_chunk_route() -> None:
    out = str(linkify_refs("recall [the setup](¶5BL5xQ) above"))
    assert ">the setup<" in out and 'href="/c/5BL5xQ"' in out


def test_citation_sigil_resolves_to_paper() -> None:
    out = str(linkify_refs("per [Miller](§miller89~4)"))
    assert "/r/paper/miller89" in out and "chunk=4" in out and ">Miller<" in out


def test_bare_bracket_xref_renders_handle_anchor() -> None:
    out = str(linkify_refs("see [¶5BL5xQ]"))
    assert 'href="/c/5BL5xQ"' in out and ">¶5BL5xQ<" in out


def test_pilcrow_wrapped_universal_handle_still_links() -> None:
    # ``¶`` is a sigil, not a scheme (gr693825 review): a ``¶``-wrapped
    # *universal* handle decodes exactly like the bare form — the citation
    # graph and sidebar already resolve it, so inline prose agrees.
    out = str(linkify_refs("see [¶dc41] and [¶me5]"))
    assert 'href="/c/dc41"' in out
    assert 'href="/r/memory/5"' in out
    disp = str(linkify_refs("recall [the setup](¶dc41) above"))
    assert ">the setup<" in disp and 'href="/c/dc41"' in disp
    compact = str(linkify_refs("see [¶dc41]", compact=True))
    assert ">¶</a>" in compact and 'href="/c/dc41"' in compact


def test_pilcrow_mixed_case_token_keeps_its_case() -> None:
    # A case-sensitive legacy mint (``Dc1647``) that parses as a decimal
    # handle must reach the resolver with its ORIGINAL case: when chunk_id
    # 1647 is absent the ``chunks.handle`` fallback matches case-
    # sensitively, so a lowercased ``/c/dc1647`` would miss the mint.
    out = str(linkify_refs("see [¶Dc1647]"))
    assert 'href="/c/Dc1647"' in out
    assert "/preview/chunk/Dc1647" in out
    disp = str(linkify_refs("recall [the setup](¶Dc1647) above"))
    assert 'href="/c/Dc1647"' in disp


def test_pilcrow_record_shaped_mint_uses_chunk_fallback_urls() -> None:
    for prose in ("[¶Me1234]", "[the setup](¶Me1234)"):
        out = str(linkify_refs(prose))
        assert 'href="/c/Me1234"' in out
        assert "/preview/chunk/Me1234" in out


def test_universal_handle_renders_anchor() -> None:
    # The one rule: a handle in brackets is a ref to something. A chunk
    # handle navigates via /c/, a record handle via /r/<kind>/<pk>.
    out = str(linkify_refs("see [dc41] and [me5]"))
    assert 'href="/c/dc41"' in out
    assert 'href="/r/memory/5"' in out


def test_pinned_finding_handle_renders_same_anchor_as_bare() -> None:
    # Taproot slice A2 (Phase 2): `[fi42>pa5]` / `[fi42+pa5]` is an
    # export-time directive, not reader content — the reader drops the
    # pin and renders the SAME finding anchor as the bare handle. The
    # popover id is a random per-call nonce, so normalize it before
    # comparing.
    def _norm(s: str) -> str:
        return re.sub(r"refpop-[0-9a-f]{10}", "refpop-X", s)

    bare = _norm(str(linkify_refs("see [fi42]")))
    replace_pin = _norm(str(linkify_refs("see [fi42>pa5,pc9]")))
    supplement_pin = _norm(str(linkify_refs("see [fi42+pa5]")))
    assert bare == replace_pin == supplement_pin
    assert 'href="/r/finding/42"' in bare


def test_paper_chunk_handle_renders_hoverable_anchor() -> None:
    # A paper-chunk handle [pc10] is a ref to a paper chunk — it must hover
    # (the chunk preview) + click through, same as a draft chunk, not be
    # left dead. Routes resolve any chunk kind via /c/ + /preview/chunk/.
    out = str(linkify_refs("supported by [pc10]"))
    assert 'href="/c/pc10"' in out
    assert 'hx-get="/preview/chunk/pc10"' in out or "/preview/chunk/pc10" in out


def test_paper_chunk_handle_is_section_sigil_in_compact() -> None:
    # In the draft reader (compact) a paper-chunk handle collapses to a §
    # citation sigil (hover carries the meaning); a draft chunk stays ¶.
    paper = str(linkify_refs("text [pc10] here", compact=True))
    assert "/preview/chunk/pc10" in paper and ">§<" in paper
    draft = str(linkify_refs("text [dc41] here", compact=True))
    assert "/preview/chunk/dc41" in draft and ">¶<" in draft


def test_paper_record_handle_is_section_sigil_in_compact() -> None:
    # In the draft reader (compact) an inline paper *record* citation
    # [pa42624] collapses to a § sigil too (not just paper *chunk* handles)
    # so a run of cites [pa1][pa2][pa3] reads as §§§ markers rather than the
    # verbose "pa1pa2pa3" run-on. The anchor points at the paper record.
    out = str(linkify_refs("pathogens [pa42624][pa3655]", compact=True))
    assert out.count(">§<") == 2
    assert "/r/paper/42624" in out and "/r/paper/3655" in out
    assert "pa42624" not in out  # the verbose label is gone


def test_record_handle_keeps_label_when_not_compact() -> None:
    # Outside the compact reader a paper record handle keeps its full label.
    out = str(linkify_refs("see [pa42624] here"))
    assert "/r/paper/42624" in out and ">pa42624<" in out


def test_non_evidence_record_keeps_label_in_compact() -> None:
    # A non-citation record kind (memory) keeps its label even in compact —
    # it's a Connections pointer, not an inline cite.
    out = str(linkify_refs("see [me5] here", compact=True))
    assert "/r/memory/5" in out and ">me5<" in out


def test_non_handle_bracket_stays_literal() -> None:
    # A bracketed non-handle isn't a ref — left as prose.
    out = str(linkify_refs("see [the note] below"))
    assert "[the note]" in out and "href" not in out


def test_display_link_to_handle_renders_anchor() -> None:
    out = str(linkify_refs("[the intro](dc41)"))
    assert 'href="/c/dc41"' in out and ">the intro<" in out


def test_bare_bracket_citation_renders_paper_anchor() -> None:
    out = str(linkify_refs("see [§miller89~4]"))
    assert "/r/paper/miller89" in out and ">§miller89~4<" in out


def test_authoring_link_surfaces_inner_handle() -> None:
    out = str(linkify_refs("background [[memory:7]] informs this"))
    # the [[ ]] wrapper is dropped; the inner handle becomes an anchor
    assert "/r/memory/7" in out and "[[" not in out


def test_external_display_link_opens_new_tab() -> None:
    out = str(linkify_refs("visit [DDG](https://duckduckgo.com)"))
    assert ">DDG<" in out and 'href="https://duckduckgo.com"' in out
    assert "nofollow" in out


def test_unrecognised_display_target_stays_literal() -> None:
    # ``[see](note)`` is prose, not a reference — left untouched (escaped)
    out = str(linkify_refs("a [see](note) here"))
    assert "[see](note)" in out and "<a" not in out


def test_internal_display_link_renders_anchor() -> None:
    # The morning brief's ``[name](/clusters?…)`` tile links (gr415941): a
    # site-rooted target is an internal link — same tab, no nofollow.
    out = str(
        linkify_refs("the [azobenzene photoswitch](/clusters?scope=paper&path=4.7)")
    )
    assert 'href="/clusters?scope=paper&amp;path=4.7"' in out
    assert ">azobenzene photoswitch<" in out
    assert "nofollow" not in out and "_blank" not in out


def test_protocol_relative_display_target_stays_literal() -> None:
    # ``//host`` is network-path-relative (external) — NOT an internal path;
    # it must not anchor into the site.
    out = str(linkify_refs("a [x](//evil.example/x) here"))
    assert "<a" not in out


def test_marker_page_anchor_cite_renders_clean_bracket() -> None:
    # Marker turns an inline citation "[11]" into a link [11](#page-5-0) whose
    # target is inert PDF-viewer nav chrome. It must render as a plain "[11]",
    # NOT leak the raw markdown (contrast the [see](note) case above, whose
    # literal fallback is load-bearing and stays untouched).
    out = str(linkify_refs("our previous Letter [11](#page-5-0)."))
    assert "[11](#page-5-0)" not in out
    assert "(#page-5-0)" not in out
    assert "[11]" in out
    assert out.count("11") == 1  # no duplication
    assert "<a" not in out  # no dead anchor emitted


def test_display_link_target_is_escaped_no_attribute_breakout() -> None:
    out = str(linkify_refs('[x](https://e.com" onclick="alert(1))'))
    # the double-quote in the URL must be escaped, never closing the attr
    assert 'onclick="alert(1)"' not in out


# --- Reader rendering: markdown subset + compact sigils -----------


def test_markdown_bold_rendered_when_enabled() -> None:
    out = str(linkify_refs("yield **2.63 mmol** today", markdown=True))
    assert "<strong>2.63 mmol</strong>" in out


def test_markdown_inline_code_rendered() -> None:
    out = str(linkify_refs("call `embed_one(q)` now", markdown=True))
    assert "<code" in out and "embed_one(q)" in out


def test_markdown_italic_single_star_rendered() -> None:
    # Single-* emphasis → <em> (parity with the LaTeX/docx exporters). ** stays
    # bold, a spaced multiplication is left alone, and _ italic is NOT rendered
    # (it collides with $x_1$ subscripts).
    out = str(
        linkify_refs("a *directly bonded* pair, **bold**, 2 * 3, x_1_", markdown=True)
    )
    assert "<em>directly bonded</em>" in out
    assert "<strong>bold</strong>" in out and "<em>bold</em>" not in out
    assert "2 * 3" in out  # spaced multiplication untouched
    assert "<em>" in out and out.count("<em>") == 1  # the _..._ did not italicise


def test_markdown_star_inside_math_not_emphasis() -> None:
    # A * inside $…$ (multiplication) must stay math, not become <em>.
    out = str(linkify_refs("the product $a*b$ here", markdown=True))
    assert "$a*b$" in out and "<em>" not in out


def test_adsorbate_star_not_emphasis() -> None:
    # gr674905: *NO / H* style adsorbate stars are literal in the reader,
    # same rule as the exporters (utils/adsorbate_star).
    out = str(
        linkify_refs("*NO3- to *NO2- + O*, adsorbed *H *OH Pd* O*", markdown=True)
    )
    assert "<em>" not in out and "*NO" in out and "Pd*" in out
    # \* is the literal-star escape — never a delimiter, rendered bare.
    out = str(linkify_refs(r"a \*literal\* star and a *word*", markdown=True))
    assert "*literal*" in out and "\\*" not in out
    assert "<em>word</em>" in out and out.count("<em>") == 1


def test_markdown_empty_base_math_folds_base_in() -> None:
    # Chemistry math with the base outside the $…$ (C$_{60}$) is repaired to
    # $C_{60}$ so KaTeX renders a proper subscripted base — parity with export.
    out = str(linkify_refs("the C$_{60}$ cage and UO$_2^{2+}$ ion", markdown=True))
    assert "$C_{60}$" in out and "$UO_2^{2+}$" in out


def test_markdown_off_by_default_keeps_raw() -> None:
    out = str(linkify_refs("a **b** c"))
    assert "<strong>" not in out and "**b**" in out


def test_markdown_escapes_before_wrapping() -> None:
    out = str(linkify_refs("**<script>**", markdown=True))
    assert "<strong>" in out and "<script>" not in out and "&lt;script&gt;" in out


def test_compact_citation_is_one_char_marker() -> None:
    out = str(linkify_refs("see [§kong24~2] here", compact=True))
    assert ">§</a>" in out  # full-size 1-char marker (easy hover), not <sup>
    assert "/r/paper/kong24?chunk=2" in out
    assert "§kong24~2" not in out  # verbose handle hidden


def test_compact_xref_is_one_char_marker() -> None:
    out = str(linkify_refs("recall [¶aB3xQ9]", compact=True))
    assert ">¶</a>" in out and 'href="/c/aB3xQ9"' in out


def test_compact_universal_chunk_handle_uses_kind_sigil() -> None:
    # A universal *chunk* handle collapses to a kind-specific sigil in the
    # compact reader (not the verbose code): a paper block (``pc123``) reads
    # as a citation §, a draft block (``dc41``) as a paragraph ¶ — both still
    # navigate via /c/ and carry the hover preview.
    out = str(linkify_refs("see [pc123] and [dc41]", compact=True))
    assert ">§</a>" in out and ">¶</a>" in out
    assert 'href="/c/pc123"' in out and 'href="/c/dc41"' in out
    # verbose code hidden from the visible label (still fine in href/preview).
    assert ">pc123</a>" not in out and ">dc41</a>" not in out


def test_compact_patent_chunk_handle_is_circle_p() -> None:
    # A patent block (``pk7``) reads as Ⓟ (full-size circled P) in the
    # compact reader — not the small ℗ sound-recording mark.
    out = str(linkify_refs("see [pk7]", compact=True))
    assert ">Ⓟ</a>" in out and 'href="/c/pk7"' in out
    assert ">pk7</a>" not in out


def test_compact_structure_handle_is_atom_sigil() -> None:
    # qu164903 dossier audit, slice A item 3: a cited simulation
    # structure ([stNNN], a record handle — structure has no chunk code)
    # collapses to a compact ⚛ sigil in the draft reader, not the verbose
    # "st245406" mid-prose.
    out = str(linkify_refs("see [st245406] for the relaxed geometry", compact=True))
    assert ">⚛</a>" in out and 'href="/r/structure/245406"' in out
    assert ">st245406</a>" not in out


def test_compact_universal_record_handle_stays_verbose() -> None:
    # A *record* handle (``me5``) isn't a paragraph pointer — it keeps its
    # label even in compact mode (only chunk handles collapse to ¶).
    out = str(linkify_refs("background [me5] here", compact=True))
    assert ">me5</a>" in out and 'href="/r/memory/5"' in out


def test_non_compact_universal_chunk_handle_stays_verbose() -> None:
    # Outside the reader the handle keeps its readable code.
    out = str(linkify_refs("see [pc123]"))
    assert ">pc123</a>" in out and 'href="/c/pc123"' in out


def test_compact_display_link_to_chunk_keeps_text() -> None:
    # A display link chose its text — compact must NOT clobber it with ¶.
    out = str(linkify_refs("recall [the block](dc41) above", compact=True))
    assert ">the block</a>" in out and 'href="/c/dc41"' in out


def test_non_compact_citation_stays_verbose() -> None:
    out = str(linkify_refs("see [§kong24~2]"))
    assert "§kong24~2" in out


def test_chunk_address_carried_into_preview_hover() -> None:
    out = str(linkify_refs("paper:kong24~2"))
    assert "/preview/paper/kong24?chunk=2" in out


# --- sub/sup + render_markdown + new-tab -------------------------------------


def test_markdown_renders_sub_and_sup() -> None:
    out = str(linkify_refs("NH<sub>2</sub> at 3.1 mmol g<sup>-1</sup>", markdown=True))
    assert "<sub>2</sub>" in out and "<sup>-1</sup>" in out


def test_render_markdown_filter_no_ref_anchors() -> None:
    from precis_web.linkify import render_markdown

    out = str(render_markdown("see **CO2** `code` x<sub>2</sub> and paper:kong24~2"))
    assert "<strong>CO2</strong>" in out and "<sub>2</sub>" in out and "<code" in out
    # render_markdown does NOT linkify refs (no nested anchors in popovers)
    assert "/r/paper/kong24" not in out and "<a " not in out


def test_render_markdown_escapes_unknown_html() -> None:
    from precis_web.linkify import render_markdown

    out = str(render_markdown("<script>alert(1)</script> <sub>ok</sub>"))
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert "<sub>ok</sub>" in out  # allowlisted tag still promoted


def test_ref_anchor_opens_new_tab() -> None:
    out = str(linkify_refs("paper:kong24~2"))
    assert 'target="_blank"' in out and 'rel="noopener"' in out


# ---- Paper cite anchors reuse a named window + land at the cited passage ---
# (the claim-UX paper-at-position behaviour): the compact § cite and a paper-chunk
# (pc<id>) universal handle both already carry the cited chunk in their href
# (the existing ``?chunk=`` deep-link — the paper reader jumps to it,
# routes_web.papers._cited_chunk + the reader's ``paperDoc()`` JS); this pins
# that they ALSO share one ``target="precis-paper"`` window instead of
# spawning a new tab per citation.


def test_compact_paper_cite_targets_named_window() -> None:
    out = str(linkify_refs("see [§kong24~2] here", compact=True))
    assert 'target="precis-paper"' in out
    assert "/r/paper/kong24?chunk=2" in out  # href already lands at the passage
    # A named target must NOT carry rel="noopener": the HTML spec makes the
    # browser treat noopener'd custom names like _blank, so successive clicks
    # would spawn fresh tabs instead of reusing the one window.
    assert "noopener" not in out


def test_paper_chunk_handle_targets_named_window() -> None:
    out = str(linkify_refs("supported by [pc10]", compact=True))
    assert 'target="precis-paper"' in out
    assert 'href="/c/pc10"' in out  # /c/ resolves through to ?chunk=<ord>
    assert "noopener" not in out  # else the named window is never reused


def test_non_paper_chunk_handle_keeps_default_target() -> None:
    """A draft-chunk handle (¶) isn't a paper citation — it must keep the
    ordinary ``_blank`` target, not the paper window."""
    out = str(linkify_refs("see [dc41] here", compact=True))
    assert 'target="precis-paper"' not in out
    assert 'target="_blank"' in out


def test_paper_record_handle_bare_cite_keeps_default_target() -> None:
    """Only the § compact cite / pc-handle chunk anchors get the named
    window — a non-compact paper ref (outside the compact reader) is
    untouched, still a fresh tab per click."""
    out = str(linkify_refs("paper:kong24~2"))
    assert 'target="precis-paper"' not in out
    assert 'target="_blank"' in out


def test_abbrev_highlight_wraps_known_tokens() -> None:
    """A defined abbreviation is wrapped in an instant-tooltip <abbr.pa>
    (definition in .pa-pop, NOT the laggy native title); the longest short
    wins; word boundaries are respected."""
    out = str(
        linkify_refs(
            "PEI loaded; PEINE is different; mention PEI again.",
            abbrevs={"PEI": "polyethyleneimine"},
        )
    )
    assert out.count('<abbr class="pa"') == 2  # two standalone PEI, not PEINE
    # The definition rides in a .pa-def span inside .pa-pop (rich
    # hover — a part additionally shows MPN/manufacturer/datasheet rows).
    assert '<span class="pa-pop"><span class="pa-def">polyethyleneimine</span>' in out
    assert "title=" not in out  # no native tooltip (that was the lag)
    assert "PEINE" in out  # untouched (PEI is not a whole token there)


def test_abbrev_highlight_skips_tags_and_attrs() -> None:
    """The pass only rewrites text runs — never inside an anchor's href /
    attributes (so an abbrev that collides with a slug is safe)."""
    out = str(
        linkify_refs(
            "see paper:PEI~2 then PEI",
            compact=True,
            abbrevs={"PEI": "polyethyleneimine"},
        )
    )
    # the slug PEI inside the citation href is NOT wrapped …
    assert "/r/paper/PEI" in out
    # … but the bare PEI in prose IS.
    assert '<abbr class="pa"' in out


def test_abbrev_highlight_noop_without_dict() -> None:
    out = str(linkify_refs("PEI everywhere", abbrevs=None))
    assert "<abbr" not in out


def test_abbrev_highlight_covers_plural_inflection() -> None:
    """A defined short form's plural / possessive inflection (FET → FETs /
    FET's) inherits the same hover-definition — we store only the base."""
    out = str(
        linkify_refs(
            "one FET, several FETs, the FET's gate",
            abbrevs={"FET": "field-effect transistor"},
        )
    )
    assert out.count('<abbr class="pa"') == 3
    assert ">FETs<span" in out  # the plural form is the visible text
    assert out.count("field-effect transistor") == 3


def test_abbrev_highlight_shows_dedicated_abbrev_field() -> None:
    """A term's dedicated ``abbrev`` (gripe 56690) — distinct from the
    generic ``short``/``surface_forms`` bag — rides in the rich hover
    record and renders as an attribute row, mirroring MPN/manufacturer."""
    out = str(
        linkify_refs(
            "stereolithography is a common process",
            abbrevs={
                "stereolithography": {
                    "definition": "a 3D printing process",
                    "abbrev": "STL",
                }
            },
        )
    )
    assert '<abbr class="pa"' in out
    assert '<span class="pa-attr">STL</span>' in out


def test_invalid_pilcrow_ref_flagged_not_anchored() -> None:
    """A ¶ token that isn't a minted 6-char handle (e.g. a numeric id an
    LLM invented, ¶45650) renders as a flagged span, never a live anchor —
    in both compact and verbose modes, bracketed or display-link form."""
    for text in ("see [¶45650]", "[the intro](¶45650)"):
        for compact in (True, False):
            out = str(linkify_refs(text, compact=compact))
            assert "unresolved chunk reference" in out
            assert "/c/45650" not in out
    # a real handle still resolves to a live anchor
    ok = str(linkify_refs("see [¶1asdf1]", compact=True))
    assert "/c/1asdf1" in ok


# ── TOON / TSV tabular rendering (linkify_toon) ──────────────────────


def test_toon_memory_markdown_blocks_preserve_lines() -> None:
    """gr574981: block formatting must not collapse existing memory lines."""
    from precis_web.linkify import linkify_toon

    out = str(
        linkify_toon(
            "## Work\n\nRouter: first\nBuilder: second\n\n"
            "3. **Build**\n   continuation\n4. Release\n\n"
            "- One\n- Two\n\n> Quoted\n> second line\n\n<script>alert(1)</script>",
            handles={},
        )
    )
    assert '<h2 class="font-semibold my-2">' in out
    assert '<ol start="3" class="list-decimal pl-5 my-2">' in out
    assert '<ul class="list-disc pl-5 my-2">' in out
    assert '<blockquote class="border-l pl-4 my-2">' in out
    assert 'class="whitespace-pre-wrap">Router: first\nBuilder: second</span>' in out
    assert "<strong>Build</strong>\ncontinuation</span>" in out
    assert 'class="whitespace-pre-wrap">Quoted\nsecond line</span>' in out
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_toon_nested_fences_restore_literal_dois() -> None:
    """Nested code must bypass linkification and restore DOI placeholders."""
    from precis_web.linkify import linkify_toon

    out = str(
        linkify_toon(
            "> ```text\n> doi:10.1234/example <tag>\n> ```\n\n"
            "- Code:\n\n    ```\n    doi:10.1234/example\n    ```",
            handles={},
            doi_links={"10.1234/example": "/paper/example"},
        )
    )
    assert "<pre><code>doi:10.1234/example &lt;tag&gt;\n</code></pre>" in out
    assert "<pre><code>doi:10.1234/example\n</code></pre>" in out
    assert "\x00" not in out
    assert "<a " not in out


def test_toon_without_handles_preserves_legacy_fences_and_pipe_tables() -> None:
    """gr561018: non-memory readers retain origin/main's literal prose HTML."""
    from precis_web.linkify import linkify_toon

    # Literal expectations from origin/main's linkify_toon: these lines
    # all stay in one escaped prose block; only tab runs become tables.
    cases = (
        (
            "before\n```python\nvalue < limit\n```\nafter",
            '<div class="whitespace-pre-wrap">before\n```python\n'
            "value &lt; limit\n```\nafter</div>",
        ),
        (
            "before\n~~~text\nvalue & limit\n~~~\nafter",
            '<div class="whitespace-pre-wrap">before\n~~~text\n'
            "value &amp; limit\n~~~\nafter</div>",
        ),
        (
            "before\n```\nunfinished <code>\nstill visible",
            '<div class="whitespace-pre-wrap">before\n```\n'
            "unfinished &lt;code&gt;\nstill visible</div>",
        ),
        (
            "before\n~~~\nunfinished <code>\nstill visible",
            '<div class="whitespace-pre-wrap">before\n~~~\n'
            "unfinished &lt;code&gt;\nstill visible</div>",
        ),
        (
            "before\n| name | value |\n| --- | --- |\n| a | <b> |\nafter",
            '<div class="whitespace-pre-wrap">before\n| name | value |\n'
            "| --- | --- |\n| a | &lt;b&gt; |\nafter</div>",
        ),
        (
            "```\nclosed\n```\n| name | value |\n| --- | --- |\n"
            "| a | b |\n~~~\nunfinished\nstill visible",
            '<div class="whitespace-pre-wrap">```\nclosed\n```\n'
            "| name | value |\n| --- | --- |\n| a | b |\n~~~\n"
            "unfinished\nstill visible</div>",
        ),
    )
    for body, expected in cases:
        assert str(linkify_toon(body, handles=None)) == expected


def test_toon_next_block_renders_as_table() -> None:
    """A ``Next:`` TOON block (braced header + tab-separated rows) renders
    as an aligned HTML table with a ``<thead>``; the prose above stays a
    whitespace-preserved, non-table block."""
    from precis_web.linkify import linkify_toon

    body = (
        "A proverb.\n\nNext:\n"
        "{if you want to\texecute this call}\n"
        'consult again (random pick)\tget {"path": "oracle/get", "id": "or50948"}\n'
        'see all 39 entries\tget {"path": "oracle/get", "id": "or50948/index"}'
    )
    out = str(linkify_toon(body))
    assert "<table" in out
    assert "<thead>" in out
    assert ">if you want to</th>" in out
    assert ">execute this call</th>" in out
    # two body rows, four data cells
    assert out.count("<tr>") == 3  # header row + 2 body rows
    # cell content is HTML-escaped (no raw quote breaking the attribute)
    assert (
        "get {&quot;path&quot;: &quot;oracle/get&quot;, &quot;id&quot;: "
        "&quot;or50948&quot;}"
    ) in out
    # prose preserved outside the table
    assert "A proverb." in out
    assert "whitespace-pre-wrap" in out


def test_toon_lone_tab_line_stays_prose() -> None:
    """A single incidental tab-bearing line (no braced header) is left as
    prose — the guard keeps a stray tab from becoming a one-row table."""
    from precis_web.linkify import linkify_toon

    out = str(linkify_toon("a line\twith one tab and nothing else"))
    assert "<table" not in out
    assert "a line" in out


def test_toon_headerless_multiline_tsv_renders_as_table() -> None:
    """Two+ consecutive tab lines with no ``{...}`` header still tabularise
    (a plain TSV share) — but with no ``<thead>``."""
    from precis_web.linkify import linkify_toon

    out = str(linkify_toon("a\t1\nb\t2\nc\t3"))
    assert "<table" in out
    assert "<thead>" not in out
    assert out.count("<tr>") == 3


def test_toon_ref_handles_in_cells_are_linkified() -> None:
    """A ``kind:ref`` handle inside a table cell stays a clickable anchor."""
    from precis_web.linkify import linkify_toon

    out = str(linkify_toon("see this\tpaper:acheson26\nand that\tmemory:6184"))
    assert 'href="/r/paper/acheson26"' in out
    assert 'href="/r/memory/6184"' in out


def test_toon_ragged_rows_padded() -> None:
    """A row with fewer cells than the header is padded so the table stays
    rectangular."""
    from precis_web.linkify import linkify_toon

    out = str(linkify_toon("{a\tb\tc}\nx\ty"))
    # header has 3 cols; the single body row is padded to 3 <td>s
    assert out.count("<td") == 3


# ── render_cloze: Anki cloze bodies render as highlighted deletions ─────


def test_render_cloze_highlights_deletion_and_hides_braces() -> None:
    out = str(render_cloze("Paris is the {{c1::capital}} of France."))
    # The raw double-brace markup never reaches the reader.
    assert "{{" not in out and "}}" not in out
    # The answer text is shown, styled as a deletion, tagged with its index.
    assert "capital" in out
    assert "<span" in out
    assert "c1" in out


def test_render_cloze_carries_hint_on_hover() -> None:
    out = str(render_cloze("The capital is {{c1::Paris::a French city}}."))
    assert "Paris" in out
    assert "a French city" in out  # hint surfaced (in the title=)
    assert "::" not in out  # the hint separator is consumed, not printed


def test_render_cloze_escapes_untrusted_text() -> None:
    out = str(render_cloze("<script>alert(1)</script> {{c1::x}}"))
    # Surrounding prose is escaped — no live element injected.
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_render_cloze_no_deletion_is_plain_escaped_text() -> None:
    assert str(render_cloze("no cloze here <b>")) == "no cloze here &lt;b&gt;"


def test_render_cloze_card_html_renders_the_back_extra_list() -> None:
    """gr745846: a card's Back Extra carries the symbol glossary as
    ``<ul><li>…</li></ul><hr>``. The card's detail page asks for those
    attribute-less list tags to render; everything else stays escaped."""
    body = (
        "Hop rate Γ = {{c1::ν::prefactor}}·exp(−E_a/(k·T)).\n---\n"
        "<ul><li>Γ (Gamma) = hop rate (1/s)</li></ul><hr>Arrhenius law.<br />"
        '<script>alert(1)</script> <a href="x">l</a> <li onclick="x"> <b>'
    )
    out = str(render_cloze(body, card_html=True))
    assert "<ul><li>Γ (Gamma) = hop rate (1/s)</li></ul><hr>Arrhenius law.<br />" in out
    for live in ("<script", "<a ", "<li onclick", "<b>"):
        assert live not in out
    assert "&lt;li onclick=&quot;x&quot;&gt;" in out
    # The default keeps every tag escaped (the /learning and /anki card text).
    assert "&lt;ul&gt;&lt;li&gt;" in str(render_cloze(body))


def test_render_cloze_card_html_leaves_math_source_escaped() -> None:
    out = str(render_cloze(r"\(a <br> b\) {{c1::x}}", card_html=True))
    assert '<span data-cloze-math="inline">a &lt;br&gt; b</span>' in out


# ── render_cloze_masked: every gap masked until hover (gr664414) ─────────
# The /learning current-context list quizzes instead of displaying answers:
# the answer stays in the DOM (a hidden .cloze-answer span the page CSS
# reveals on hover/focus), the blank shows a visible label instead.


def test_render_cloze_masked_hides_answer_under_a_labeled_blank() -> None:
    from precis_web.linkify import render_cloze_masked

    out = str(render_cloze_masked("Paris is the {{c1::capital}} of France."))
    assert "{{" not in out and "}}" not in out
    assert 'class="cloze-mask"' in out
    assert 'class="cloze-blank"' in out
    assert 'class="cloze-answer">capital</span>' in out  # present, CSS-hidden
    # The answer and blank sit in one .cloze-gap box so the CSS can size the
    # blank to the answer's own width — reveal without reflow (gr813512).
    assert 'class="cloze-gap"' in out
    assert out.index('class="cloze-answer"') < out.index('class="cloze-blank"')
    assert ">c1</sup>" in out


def test_render_cloze_masked_numbers_gaps_from_c1_positionally() -> None:
    """Quiz labels start at c1 in order of appearance — the card's own
    ``{{cN}}`` indices (here c3/c7) never surface in the masked view."""
    from precis_web.linkify import render_cloze_masked

    out = str(render_cloze_masked("{{c3::alpha}} pairs with {{c7::omega}}"))
    assert ">c1</sup>" in out and ">c2</sup>" in out
    assert "c3" not in out and "c7" not in out
    assert 'class="cloze-answer">alpha</span>' in out


def test_render_cloze_masked_carries_hint_and_escapes() -> None:
    from precis_web.linkify import render_cloze_masked

    out = str(render_cloze_masked("<b>x</b> {{c1::a <i>b</i>::say it}}"))
    assert "<b>x</b>" not in out
    assert "&lt;b&gt;x&lt;/b&gt;" in out
    assert "<i>" not in out  # the answer is escaped too
    assert "hint: say it" in out  # hint rides the title tooltip


def test_render_cloze_masked_no_deletion_is_plain_escaped_text() -> None:
    from precis_web.linkify import render_cloze_masked

    assert str(render_cloze_masked("no cloze <b>")) == "no cloze &lt;b&gt;"


def test_render_cloze_math_keeps_tex_together_and_escapes_html() -> None:
    out = str(
        render_cloze(
            r"\[x^2\] {{c1::\(\sqrt{x^{2}} :: y\)::latex}} "
            r"{{c2::<anki-mathjax>a &lt; b <img></anki-mathjax>::symbol}}"
        )
    )
    assert '<span data-cloze-math="block">x^2</span>' in out
    assert r'<span data-cloze-math="inline">\sqrt{x^{2}} :: y</span>' in out
    assert '<span data-cloze-math="inline">a &lt; b &lt;img&gt;</span>' in out
    assert 'title="cloze c1 · hint: latex"' in out
    assert 'title="cloze c2 · hint: symbol"' in out


# ── Taproot claim-hub cites (the `claims` side-channel) ─────────────────
# A hub cite head (`fi<id>` / a 6-char pub_id) in the `claims` set renders a
# violet claim anchor; a head not in the set keeps its prior rendering, so
# passing no `claims` (every non-reader call site) is a no-op.


def test_claim_hub_head_renders_claim_anchor() -> None:
    out = str(linkify_refs("see [fi123]", compact=True, claims=frozenset({"fi123"})))
    assert 'href="/claim/fi123"' in out
    assert 'hx-get="/preview/claim/fi123"' in out
    assert "◆" in out  # compact claim sigil


def test_claim_hub_anchor_carries_data_claim_head() -> None:
    """The claim-UX diamond↔rail sync: the prose ◆ carries
    ``data-claim-head`` so the reader's diamond↔rail-sync JS can find every
    element citing the same hub."""
    out = str(linkify_refs("see [fi123]", compact=True, claims=frozenset({"fi123"})))
    assert 'data-claim-head="fi123"' in out


def test_pub_id_head_renders_claim_anchor_when_hub() -> None:
    out = str(linkify_refs("x [ab23cd] y", compact=True, claims=frozenset({"ab23cd"})))
    assert 'href="/claim/ab23cd"' in out


def test_pinned_hub_cite_is_recognised() -> None:
    out = str(linkify_refs("[fi123>pc9]", compact=True, claims=frozenset({"fi123"})))
    assert 'href="/claim/fi123"' in out


def test_fi_head_without_claims_map_stays_generic_finding_anchor() -> None:
    """No `claims` → prior behaviour: a bare `[fi123]` is a generic finding
    anchor, not a claim anchor."""
    out = str(linkify_refs("[fi123]", compact=True))
    assert 'href="/r/finding/123"' in out
    assert "/claim/" not in out


def test_non_hub_fi_head_falls_back_even_with_claims_map() -> None:
    out = str(linkify_refs("[fi123]", compact=True, claims=frozenset({"fi999"})))
    assert 'href="/r/finding/123"' in out
    assert "/claim/" not in out


def test_pub_id_shaped_token_stays_literal_when_not_a_hub() -> None:
    assert str(linkify_refs("[ab23cd]", compact=True)) == "[ab23cd]"


def test_claim_pattern_does_not_eat_display_links() -> None:
    """Regression: `[method](paper:5)` is a display link whose text is six
    lowercase letters — the claim pattern must not consume `[method]` and
    strand `(paper:5)`."""
    out = str(linkify_refs("[method](paper:5)", compact=True))
    assert 'href="/r/paper/5"' in out
    assert ">method</a>" in out
    assert "/claim/" not in out


def test_six_char_chunk_handle_unaffected_by_claim_pattern() -> None:
    """A 6-char paper-chunk handle `[pc2345]` still resolves to its chunk
    anchor (routed through the claim fallback, unchanged)."""
    out = str(linkify_refs("[pc2345]", compact=True))
    assert 'href="/c/pc2345"' in out
    assert "/claim/" not in out


# ── `pending_claims` — the hollow ◇ twin (claim in chase, not a hub yet) ──
# A head that resolves to a finding but ISN'T a hub renders hollow/muted
# when present in `pending_claims`, links straight to the finding (no
# `/claim` page exists yet), and never carries `data-claim-head` (the
# diamond↔rail sync is hubs-only).


def test_pending_head_renders_hollow_diamond_compact() -> None:
    out = str(linkify_refs("see [fi123]", compact=True, pending_claims={"fi123": 123}))
    assert "◇" in out
    assert 'href="/r/finding/123"' in out
    assert 'hx-get="/preview/finding/123"' in out
    assert "text-accent-faint" in out
    assert 'title="claim in chase — not yet canonical"' in out
    assert "data-claim-head" not in out
    assert "/claim/" not in out


def test_pending_head_noncompact_shows_head_text_not_diamond() -> None:
    out = str(linkify_refs("[fi123]", compact=False, pending_claims={"fi123": 123}))
    assert "◇" not in out
    assert ">fi123<" in out
    assert 'href="/r/finding/123"' in out


def test_hub_head_wins_over_pending_when_in_both_maps() -> None:
    """A head present in BOTH `claims` and `pending_claims` (shouldn't
    happen in practice — `claim_cite_head_sets` partitions them — but the
    hub branch is checked first) still renders the filled ◆ hub anchor,
    unchanged."""
    out = str(
        linkify_refs(
            "[fi123]",
            compact=True,
            claims=frozenset({"fi123"}),
            pending_claims={"fi123": 123},
        )
    )
    assert "◆" in out
    assert 'data-claim-head="fi123"' in out
    assert 'href="/claim/fi123"' in out


def test_head_in_neither_map_stays_generic_finding_anchor() -> None:
    """A head absent from both `claims` and `pending_claims` keeps the
    prior verbose generic finding anchor — the pending feature is additive,
    not a default-on."""
    out = str(
        linkify_refs("[fi123]", compact=True, claims=frozenset(), pending_claims={})
    )
    assert 'href="/r/finding/123"' in out
    assert "◇" not in out
    assert "◆" not in out
    assert "data-claim-head" not in out


# ── `refuted_claims` — the RED ◆ twin (the do-not-repropose ledger,
# docs/backlog/quest-dossier-dialectic.md §"Refuted lifecycle") ────────────
# A head tagged STATUS:refuted renders a filled red diamond, links straight
# to the refuted finding (no `/claim` page — same href convention as the
# pending branch), carries no `data-claim-head`, and wins over BOTH the
# live claim and pending renderings.


def test_refuted_head_renders_red_diamond_compact() -> None:
    out = str(linkify_refs("see [fi123]", compact=True, refuted_claims={"fi123": 123}))
    assert "◆" in out
    assert 'href="/r/finding/123"' in out
    assert 'hx-get="/preview/finding/123"' in out
    assert re.search(r"text-danger(?![\w-])", out)
    assert 'title="refuted — see ruling"' in out
    assert "data-claim-head" not in out
    assert "/claim/" not in out


def test_refuted_head_noncompact_shows_head_text_not_diamond() -> None:
    out = str(linkify_refs("[fi123]", compact=False, refuted_claims={"fi123": 123}))
    assert "◆" not in out
    assert ">fi123<" in out
    assert 'href="/r/finding/123"' in out


def test_refuted_wins_over_hub_claim() -> None:
    """A head in BOTH `claims` and `refuted_claims` renders red, not the
    violet hub anchor — the refuted lifecycle's cite-site rendering wins
    over "still a live claim hub"."""
    out = str(
        linkify_refs(
            "[fi123]",
            compact=True,
            claims=frozenset({"fi123"}),
            refuted_claims={"fi123": 123},
        )
    )
    assert re.search(r"text-danger(?![\w-])", out)
    assert "text-accent-strong" not in out
    assert 'href="/r/finding/123"' in out
    assert "/claim/" not in out
    assert "data-claim-head" not in out


def test_refuted_wins_over_pending_claim() -> None:
    """A head in BOTH `pending_claims` and `refuted_claims` renders red,
    not the hollow pending diamond."""
    out = str(
        linkify_refs(
            "[fi123]",
            compact=True,
            pending_claims={"fi123": 123},
            refuted_claims={"fi123": 123},
        )
    )
    assert re.search(r"text-danger(?![\w-])", out)
    assert "text-accent-faint" not in out
    assert 'title="refuted — see ruling"' in out


def test_head_absent_from_refuted_map_stays_generic() -> None:
    """`refuted_claims` is additive, same as `pending_claims` — a head
    absent from it (and `None`, the default everywhere but a reader) keeps
    prior rendering."""
    out = str(linkify_refs("[fi123]", compact=True, refuted_claims={}))
    assert 'href="/r/finding/123"' in out
    assert not re.search(r"text-danger(?![\w-])", out)


# ── `hypothesis_claims` — the fuchsia ◈ twin (a hub minted as a conjecture,
# docs/backlog/hypothesis-cites-render-not-stored.md) ──────────────────────
# A head whose hub is `refs.meta.artifact_type == 'hypothesis'` renders a
# distinct fuchsia diamond, links to `/claim/<head>` (still a hub), carries
# `data-claim-head` (the rail sync), and loses only to `refuted_claims`.


def test_hypothesis_head_renders_hypothesis_sigil_compact() -> None:
    out = str(
        linkify_refs(
            "see [fi123]", compact=True, hypothesis_claims=frozenset({"fi123"})
        )
    )
    assert "◈" in out
    assert 'href="/claim/fi123"' in out
    assert 'hx-get="/preview/claim/fi123"' in out
    assert "text-fuchsia-strong" in out
    assert 'title="hypothesis — motivation, not evidence"' in out
    assert 'data-claim-head="fi123"' in out


def test_hypothesis_head_noncompact_shows_head_text_not_diamond() -> None:
    out = str(
        linkify_refs("[fi123]", compact=False, hypothesis_claims=frozenset({"fi123"}))
    )
    assert "◈" not in out
    assert ">fi123<" in out
    assert 'href="/claim/fi123"' in out


def test_hypothesis_wins_over_canonical_claim() -> None:
    """A head in both `claims` and `hypothesis_claims` (shouldn't happen in
    practice — `claim_cite_head_sets` partitions them — but the hypothesis
    branch is checked first) renders the fuchsia hypothesis anchor, not the
    plain violet claim anchor."""
    out = str(
        linkify_refs(
            "[fi123]",
            compact=True,
            claims=frozenset({"fi123"}),
            hypothesis_claims=frozenset({"fi123"}),
        )
    )
    assert "text-fuchsia-strong" in out
    assert "text-accent-strong" not in out
    assert 'href="/claim/fi123"' in out


def test_refuted_wins_over_hypothesis_claim() -> None:
    """A head in both `hypothesis_claims` and `refuted_claims` renders red —
    a refuted hypothesis is dead regardless of type."""
    out = str(
        linkify_refs(
            "[fi123]",
            compact=True,
            hypothesis_claims=frozenset({"fi123"}),
            refuted_claims={"fi123": 123},
        )
    )
    assert re.search(r"text-danger(?![\w-])", out)
    assert "text-fuchsia-strong" not in out
    assert 'href="/r/finding/123"' in out
    assert "/claim/" not in out


def test_head_absent_from_hypothesis_map_stays_generic() -> None:
    """`hypothesis_claims` is additive, same as the other side-channels — a
    head absent from it (and `None`, the default everywhere but a reader)
    keeps prior rendering. A plain hub cite (`claims` only) is byte-
    identical to before this feature."""
    out = str(
        linkify_refs(
            "see [fi123]",
            compact=True,
            claims=frozenset({"fi123"}),
            hypothesis_claims=frozenset(),
        )
    )
    assert "◈" not in out
    assert "text-fuchsia-strong" not in out
    assert "◆" in out
    assert 'href="/claim/fi123"' in out


# ---- gr171760: the page-wide delegated popover registry --------------
#
# The registry itself is a browser-side singleton (``window.__refPopover``
# in ``templates/base.html.j2``) with no server-side unit surface — these
# checks are necessarily structural (the script text every page ships),
# not behavioral (that needs a real DOM + Alpine runtime, out of reach for
# this pure-Python test module). They pin the delegation contract every
# ``_anchor_html`` call site above already exercises the calling half of.


def _base_template_script() -> str:
    from pathlib import Path

    import precis_web

    path = Path(precis_web.__file__).parent / "templates" / "base.html.j2"
    return path.read_text(encoding="utf-8")


def test_base_template_installs_one_delegated_popover_registry() -> None:
    """``window.__refPopover`` is defined exactly once, page-wide (not per
    anchor), and exposes the ``open``/``release`` calls every anchor's
    markup invokes (see ``test_anchor_delegates_open_close_to_shared_
    popover_registry``)."""
    html = _base_template_script()
    assert html.count("window.__refPopover = ") == 1
    assert "open(el) {" in html
    assert "release(el) {" in html
    # gr171760 also caught a real regression: this template renders on
    # EVERY page (including error pages), and a couple of routes' tests
    # assert no bare, empty ``()`` leaks into an error page's rendered
    # text (an unrelated stale-template-substitution symptom) — so this
    # script must never introduce one (no zero-argument IIFE/call).
    assert "()" not in html


def test_base_template_rewrites_a_failed_preview_off_its_loading_seed() -> None:
    """The card now ships seeded with ``loading…`` so a slow fetch never
    paints a blank box — which means a fetch that FAILS must be rewritten, or
    the card would sit there claiming to load forever (the anchor's
    ``hx-trigger`` is ``mouseenter once``: there is no second attempt).
    Delegated once page-wide, like the open/close registry above."""
    html = _base_template_script()
    assert html.count("document.addEventListener('htmx:responseError'") == 1
    assert html.count("document.addEventListener('htmx:sendError'") == 1
    # …and it only rewrites a card still showing the seed, so it can never
    # clobber a preview that already swapped in.
    assert "querySelector" in html and "ref-popover-status" in html
    assert "preview unavailable" in html


def test_base_template_registry_installs_one_scroll_and_keydown_listener() -> None:
    """The Escape-closes / outside-scroll-closes behavior that used to be a
    ``@keydown.escape.window`` + ``@scroll.window.capture`` pair PER anchor
    is now exactly one ``keydown`` and one capture-phase ``scroll`` listener
    on ``window``, regardless of how many refs the page renders."""
    html = _base_template_script()
    assert html.count("window.addEventListener('keydown'") == 1
    assert html.count("window.addEventListener(\n        'scroll',") == 1
    assert "e.key === 'Escape'" in html
    # Same outside-the-card guard the old per-anchor scroll handler had,
    # just resolved via the tracked element's popover id instead of Alpine's
    # per-component ``$refs``.
    assert "card.contains(e.target)" in html


def test_base_template_release_compares_by_popid_not_raw_element() -> None:
    """Review fix: ``release(el)`` is called from BOTH the wrapper's own
    close handlers (``$el`` = the wrapper, which ``openEl`` tracks) AND the
    teleported card's own mouseleave (``$el`` = the CARD — a different DOM
    node than ``openEl``, since the wrapper and card share only their
    popover id, not identity). Comparing raw element identity (``openEl ===
    el``) would silently never match — and never clear ``openEl`` — on the
    card-mouseleave path, leaving a stale reference until the next
    open/Escape/scroll lazily reconciled it. ``release`` must instead
    resolve both sides to their shared popover id (``popIdOf``) before
    comparing."""
    html = _base_template_script()
    assert "function popIdOf(el)" in html
    release_start = html.index("release(el) {")
    release_body = html[release_start : html.index("},", release_start)]
    assert "popIdOf(openEl) === popIdOf(el)" in release_body
    # The old (buggy) raw-identity comparison must be gone from this method.
    assert "openEl === el" not in release_body


# ---- gr298015: htmx/Alpine vendored, no unpkg CDN fetch ---------------
#
# base.html.j2 loads on EVERY page, so a runtime fetch of its core JS
# (htmx, Alpine) from unpkg would silently break every htmx swap and all
# ``x-data``/``x-show`` interactivity cluster-wide on the tailnet-only
# deployment (no guaranteed internet egress). katex/pdf.js are already
# vendored under static/ for the same reason (see the comments above them
# in the template) — this pins htmx/Alpine to the same pattern. Scoped to
# base.html.j2 specifically, not every template: a handful of kind-detail
# pages (cad/detail, refs/pathway_detail, structure/detail, smartdraft/view,
# todo/dashboard) still pull heavier third-party libs (three.js, 3Dmol,
# a second katex copy, mermaid) from a CDN — a separate, larger migration
# outside this gripe's scope.
def test_base_template_vendors_htmx_and_alpine_no_unpkg_cdn() -> None:
    html = _base_template_script()
    assert "unpkg.com" not in html
    assert "cdn.jsdelivr.net" not in html
    assert '<script src="/static/htmx.min.js" defer></script>' in html
    assert '<script src="/static/alpine.min.js" defer></script>' in html


# ── gr356760: smartdraft paragraph lists (block-level, markdown-only) ──
# Nested/ordered markdown bullet lines used to render as plain
# ``whitespace-pre-wrap`` text (literal ``- ``/4-space-indent characters
# visible) — no block-level list transform existed anywhere in the
# rendering stack. ``markdown=True`` now recognises consecutive
# ``-``/``*``/``N.`` lines as a list block.


def test_flat_markdown_list_renders_ul_li() -> None:
    out = str(linkify_refs("- one\n- two\n- three", markdown=True))
    assert out == "<ul><li>one</li><li>two</li><li>three</li></ul>"


def test_star_marker_also_renders_ul() -> None:
    out = str(linkify_refs("* alpha\n* beta", markdown=True))
    assert out == "<ul><li>alpha</li><li>beta</li></ul>"


def test_ordered_markdown_list_renders_ol_li() -> None:
    out = str(linkify_refs("1. first\n2. second\n3. third", markdown=True))
    assert out == "<ol><li>first</li><li>second</li><li>third</li></ol>"


def test_nested_markdown_list_two_space_indent() -> None:
    out = str(linkify_refs("- top\n  - nested\n- top2", markdown=True))
    assert out == ("<ul><li>top<ul><li>nested</li></ul></li><li>top2</li></ul>")


def test_nested_markdown_list_four_space_indent() -> None:
    """The gripe's exact reported shape: a 4-space-indented sub-bullet."""
    out = str(linkify_refs("- top\n    - nested\n- top2", markdown=True))
    assert out == ("<ul><li>top<ul><li>nested</li></ul></li><li>top2</li></ul>")


def test_nested_ordered_inside_bullet_list() -> None:
    out = str(linkify_refs("- outer\n  1. inner one\n  2. inner two", markdown=True))
    assert out == (
        "<ul><li>outer<ol><li>inner one</li><li>inner two</li></ol></li></ul>"
    )


def test_list_item_text_still_escaped_and_linkified() -> None:
    """A list item's text runs through the SAME escape/linkify(/inline-
    markdown) pipeline ordinary prose gets — a ``kind:ref`` still becomes
    an anchor and a raw ``<script>`` is still inert."""
    out = str(
        linkify_refs(
            "- see paper:acheson26 for <script>x</script>\n- **bold** item",
            markdown=True,
        )
    )
    assert 'href="/r/paper/acheson26"' in out
    assert "<script>x</script>" not in out and "&lt;script&gt;" in out
    assert "<strong>bold</strong>" in out


def test_list_requires_markdown_flag() -> None:
    """Without ``markdown=True`` list lines are untouched literal text —
    lists are gated the same way bold/italic/code already are."""
    out = str(linkify_refs("- one\n- two"))
    assert "<ul>" not in out and "<li>" not in out
    assert "- one" in out and "- two" in out


def test_blank_line_ends_a_list_run() -> None:
    out = str(linkify_refs("- one\n- two\n\nnot a list item", markdown=True))
    assert out.count("<ul>") == 1
    assert "not a list item" in out
    assert "<li>not a list item</li>" not in out


def test_prose_paragraph_without_lists_is_byte_identical() -> None:
    """The load-bearing regression guard: a markdown paragraph with no
    list-marker lines must render EXACTLY what the pre-existing single-pass
    renderer (``_linkify_prose_core``, what ``_linkify_prose`` WAS before
    this list transform wrapped it) produced — same bytes, not just
    "looks similar"."""
    from precis_web.linkify import _linkify_prose_core

    text = (
        "Yield was **2.63 mmol** per gram, see paper:acheson26 for the\n"
        "full write-up. The *directly bonded* pair forms at 3.1 mmol g<sup>-1</sup>."
    )

    def _norm(s: str) -> str:
        return re.sub(r"refpop-[0-9a-f]{10}", "refpop-X", s)

    # Each call mints a fresh random popover id (see
    # test_pinned_finding_handle_renders_same_anchor_as_bare above) — not
    # part of the "byte-identical" claim, so normalise it before comparing.
    before = _norm(_linkify_prose_core(text, markdown=True))
    after = _norm(str(linkify_refs(text, markdown=True)))
    assert after == before
    assert "<strong>2.63 mmol</strong>" in after
    assert "<em>directly bonded</em>" in after
    assert "<sup>-1</sup>" in after
    assert 'href="/r/paper/acheson26"' in after
    assert "<ul>" not in after and "<ol>" not in after


# ---- gr298594: repo-wide no-CDN guard ---------------------------------
#
# gr298015 (above) only pinned base.html.j2 (htmx/alpine). gr298594 found
# a second wave of runtime CDN fetches scattered across other templates
# (katex/mhchem dup in smartdraft, 3Dmol, mermaid ESM, three.js importmap)
# that silently break on the tailnet-only deployment (no internet egress).
# All of those are now vendored under precis_web/static/ — this walks
# EVERY template and fails the day a new CDN <script>/<link>/importmap
# entry sneaks back in, instead of relying on someone remembering to
# extend a single-file test.
_CDN_HOSTS = (
    "unpkg.com",
    "cdn.jsdelivr.net",
    "cdnjs.cloudflare.com",
    "cdn.tailwindcss.com",
    "esm.sh",
    "skypack.dev",
    "jspm.dev",
)


def test_no_template_loads_assets_from_a_runtime_cdn() -> None:
    from pathlib import Path

    import precis_web

    templates_dir = Path(precis_web.__file__).parent / "templates"
    offenders = []
    for path in sorted(templates_dir.rglob("*.j2")):
        text = path.read_text(encoding="utf-8")
        for host in _CDN_HOSTS:
            if host in text:
                offenders.append(f"{path.relative_to(templates_dir)}: {host}")
    assert not offenders, (
        "template(s) load assets from a live CDN, which silently no-ops on "
        f"the tailnet-only (no internet egress) deployment: {offenders}"
    )


def test_popover_reveals_on_content_arrival_not_just_timer() -> None:
    """gr240051: the 200ms hover-intent timer is a minimum; the card opens
    only once the htmx fetch has landed (``loaded``), so a slow first fetch
    never reveals a stale placeholder."""
    out = str(linkify_refs("paper:acheson26"))
    assert "@htmx:after-request.camel=" in out
    assert "loaded = true" in out
    assert (
        "this.want &amp;&amp; this.loaded" in out or "this.want && this.loaded" in out
    )
    # the timer no longer opens the card directly
    assert "want = true; show($el)" in out
    assert "}, 200)" in out


def test_preview_route_runs_db_work_off_the_event_loop() -> None:
    """gr240051: ``preview`` is ``async``; its blocking pool calls must go
    through ``asyncio.to_thread`` rather than stall the loop."""
    import inspect

    from precis_web.routes import preview as mod

    src = inspect.getsource(mod.preview)
    assert "store.pool.connection()" not in src
    assert "await asyncio.to_thread(" in src
    assert "_resolve_ref_id," in src and "store.fetch_refs_by_ids," in src
    assert "store.pool.connection()" in inspect.getsource(mod._fetch_preview_rows)


# ---------------------------------------------------------------------------
# Bare-handle autolinking (gripe 553317): a ``<code><digits>`` whole word in
# prose renders ``<Kind> <id>`` with the same hover-preview anchor a
# bracketed handle gets — but only when the render's batch-resolved
# ``handles`` map says it resolves. ``handles=None`` (every non-reader
# surface) leaves the text untouched.
# ---------------------------------------------------------------------------

_RESOLVED_HANDLES = {
    "gr553317": ("gripe", False, 553317),
    "me5": ("memory", False, 5),
    "dc5824472": ("draft", True, 5824472),
}


def test_bare_handle_links_as_kind_id_with_preview() -> None:
    out = str(
        linkify_refs(
            "filed under gr553317 last week", markdown=True, handles=_RESOLVED_HANDLES
        )
    )
    assert 'href="/r/gripe/553317"' in out
    assert 'hx-get="/preview/gripe/553317"' in out
    assert ">Gripe 553317</a>" in out


def test_bare_chunk_handle_links_through_c_route() -> None:
    out = str(
        linkify_refs(
            "the focus is dc5824472 here", markdown=True, handles=_RESOLVED_HANDLES
        )
    )
    assert 'href="/c/dc5824472"' in out
    assert 'hx-get="/preview/chunk/dc5824472"' in out
    assert ">Draft 5824472</a>" in out


def test_bare_handle_in_code_span_stays_plain() -> None:
    out = str(
        linkify_refs(
            "literally `gr553317` the token", markdown=True, handles=_RESOLVED_HANDLES
        )
    )
    assert 'href="/r/gripe/553317"' not in out
    assert "<code" in out and "gr553317" in out


def test_bare_handle_in_fenced_block_stays_plain() -> None:
    out = str(
        linkify_refs(
            "quote:\n```\ngr553317\n```\ndone", markdown=True, handles=_RESOLVED_HANDLES
        )
    )
    assert 'href="/r/gripe/553317"' not in out


def test_bare_handle_inside_display_link_target_is_one_anchor() -> None:
    # ``[label](handle)`` overrides the visible text — the handle inside the
    # target never also autolinks.
    out = str(
        linkify_refs(
            "see [the state note](me5) for it", markdown=True, handles=_RESOLVED_HANDLES
        )
    )
    assert out.count('href="/r/memory/5"') == 1
    assert ">the state note</a>" in out
    assert "me5" not in out


def test_bare_handle_inside_bare_bracket_renders_bracket_form() -> None:
    # ``[me5]`` keeps its bracketed rendering (verbose handle label, no
    # resolution gate) — the bare-word pass must not also fire inside it.
    out = str(linkify_refs("see [me5] too", markdown=True, handles=_RESOLVED_HANDLES))
    assert out.count('href="/r/memory/5"') == 1
    assert ">me5</a>" in out


def test_bare_handle_without_handles_param_stays_plain() -> None:
    # Non-reader surfaces (handles=None) keep the gripe-553317 change off.
    out = str(linkify_refs("filed under gr553317", markdown=True))
    assert 'href="/r/gripe/' not in out
    assert "gr553317" in out


def test_unresolved_bare_handle_stays_plain() -> None:
    # Well-formed shape, no live row behind it (absent from the resolved
    # map) → literal prose, not a dead anchor.
    out = str(
        linkify_refs(
            "filed under gr553317",
            markdown=True,
            handles={"me5": _RESOLVED_HANDLES["me5"]},
        )
    )
    assert 'href="/r/gripe/' not in out
    assert "gr553317" in out


def test_unknown_prefix_bare_token_stays_plain() -> None:
    # ``zz`` is no registered code — shape matches, resolution refuses.
    out = str(linkify_refs("word zz99 here", markdown=True, handles=_RESOLVED_HANDLES))
    assert "zz99" in out
    assert "href=" not in out


def test_bare_handle_not_a_whole_word_stays_plain() -> None:
    out = str(
        linkify_refs(
            "paths x/gr12, foo-gr55 and gr123-x; some5 gr123-bilayer dc12~gr12",
            markdown=True,
            handles={
                "me5": ("memory", False, 5),
                "gr12": ("gripe", False, 12),
                "gr55": ("gripe", False, 55),
                "gr123": ("gripe", False, 123),
            },
        )
    )
    assert "href=" not in out


def test_bare_handle_compact_reader_keeps_kind_id_label() -> None:
    # The smartdraft reader runs compact=True, but a bare-word handle still
    # renders the ``<Kind> <id>`` text — the sigil collapse is reserved for
    # the bracketed cite forms.
    out = str(
        linkify_refs(
            "see gr553317 and dc5824472",
            markdown=True,
            compact=True,
            handles=_RESOLVED_HANDLES,
        )
    )
    assert ">Gripe 553317</a>" in out
    assert ">Draft 5824472</a>" in out


def test_bare_handle_html_context_escapes_safely() -> None:
    out = str(
        linkify_refs(
            "<img src=x> and gr553317", markdown=True, handles=_RESOLVED_HANDLES
        )
    )
    assert "<img" not in out
    assert "&lt;img" in out
    assert 'href="/r/gripe/553317"' in out


# --- gr553317 review: an UNCONSUMED handle token must keep the gap whole ---
# Unresolved handles and literal code/math remain in the prose, preserving
# their Markdown delimiters without creating links.


def test_unresolved_handle_in_code_span_renders_code() -> None:
    # ``ab12`` matches the handle SHAPE but resolves to nothing — it must
    # stay inside the backtick gap, not split it into literal backticks.
    out = str(linkify_refs("run `ab12` now", markdown=True, handles=_RESOLVED_HANDLES))
    assert ">ab12</code>" in out
    assert "href=" not in out


def test_no_handles_map_keeps_code_and_emphasis_pairs() -> None:
    # ``handles=None`` (every non-reader surface): the handle alternative
    # isn't in the pattern at all, so ``_md_inline`` sees whole pairs.
    out = str(linkify_refs("run `ff00` and **the sp2 carbon**", markdown=True))
    assert ">ff00</code>" in out
    assert "<strong>the sp2 carbon</strong>" in out
    assert "href=" not in out


def test_empty_handles_map_behaves_like_none() -> None:
    # A render window where nothing resolved hands ``{}`` — same contract.
    out = str(
        linkify_refs("run `ff00` and **the sp2 carbon**", markdown=True, handles={})
    )
    assert ">ff00</code>" in out
    assert "<strong>the sp2 carbon</strong>" in out
    assert "href=" not in out


def test_unresolved_handle_inside_emphasis_keeps_strong() -> None:
    # ``sp2`` is unresolved, so it stays literal while emphasis renders.
    out = str(
        linkify_refs("**the sp2 carbon**", markdown=True, handles=_RESOLVED_HANDLES)
    )
    assert "<strong>the sp2 carbon</strong>" in out
    assert "href=" not in out


def test_handle_shaped_token_inside_math_stays_in_formula() -> None:
    # ``ab12`` inside ``$…$`` is part of the formula, not a mention — the
    # whole math span is stashed for KaTeX.
    out = str(
        linkify_refs("see $x_{ab12}$ here", markdown=True, handles=_RESOLVED_HANDLES)
    )
    assert "$x_{ab12}$" in out
    assert "href=" not in out


def test_resolved_handle_inside_emphasis_links() -> None:
    # gr564569: preserve the whole emphasis pair around the generated anchor.
    handles = {"gr5": ("gripe", False, 5)}
    out = str(linkify_refs("**see gr5 now**", markdown=True, handles=handles))
    assert out.startswith("<strong>see ") and out.endswith(" now</strong>")
    assert out.count('href="/r/gripe/5"') == 1
    assert 'hx-get="/preview/gripe/5"' in out
    assert ">Gripe 5</a>" in out
    assert "**" not in out


def test_bare_handle_in_bold_links() -> None:
    out = str(linkify_refs("**gr553317**", markdown=True, handles=_RESOLVED_HANDLES))
    assert out.startswith("<strong>") and out.endswith("</strong>")
    assert out.count('href="/r/gripe/553317"') == 1
    assert "**" not in out


def test_bare_handle_in_italic_links() -> None:
    out = str(linkify_refs("*me5*", markdown=True, handles=_RESOLVED_HANDLES))
    assert out.startswith("<em>") and out.endswith("</em>")
    assert out.count('href="/r/memory/5"') == 1
    assert "*" not in out


def test_bold_handle_beside_prose_links() -> None:
    out = str(
        linkify_refs(
            "before **gr553317** beside me5 after",
            markdown=True,
            handles=_RESOLVED_HANDLES,
        )
    )
    bold = re.search(r"<strong>(.*?)</strong>", out)
    assert bold is not None
    assert 'href="/r/gripe/553317"' in bold.group(1)
    assert 'href="/r/memory/5"' not in bold.group(1)
    assert out.count('href="/r/memory/5"') == 1
    assert out.startswith("before <strong>") and out.endswith(" after")
    assert "</strong> beside " in out


def test_code_span_inside_bold_stays_unlinked() -> None:
    out = str(
        linkify_refs(
            "**literal `gr553317` beside me5**",
            markdown=True,
            handles=_RESOLVED_HANDLES,
        )
    )
    assert out.startswith("<strong>literal ") and out.endswith("</strong>")
    assert "<code" in out and ">gr553317</code>" in out
    assert 'href="/r/gripe/553317"' not in out
    assert out.count('href="/r/memory/5"') == 1


def test_bare_handle_in_existing_link_label_stays_unlinked() -> None:
    out = str(linkify_refs("[gr553317](me5)", markdown=True, handles=_RESOLVED_HANDLES))
    assert out.count("<a ") == 1
    assert 'href="/r/memory/5"' in out
    assert ">gr553317</a>" in out
    assert 'href="/r/gripe/553317"' not in out


def test_bare_handle_preserves_adjacent_italic_word_guard() -> None:
    out = str(linkify_refs("me5*word*", markdown=True, handles=_RESOLVED_HANDLES))
    assert out.count('href="/r/memory/5"') == 1
    assert out.endswith("*word*")
    assert "<em>" not in out


def test_link_before_subscript_math_keeps_the_link() -> None:
    # Review: the math repair must not take the sentinel as a formula base.
    out = str(linkify_refs("paper:smith24$_{2}$", markdown=True))
    assert "\x00" not in out
    assert out.count("<a ") == 1
    assert "paper/smith24" in out


def test_resolved_handle_inside_math_stays_plain() -> None:
    handles = {"gr5": ("gripe", False, 5)}
    out = str(linkify_refs("the $x_{gr5}$ term", markdown=True, handles=handles))
    assert "$x_{gr5}$" in out
    assert 'href="/r/gripe/5"' not in out


def test_display_link_to_handle_shows_label_with_preview() -> None:
    # ``[label](handle)`` — the label overrides the visible text while
    # the anchor keeps the ref's href + hover preview.
    out = str(
        linkify_refs(
            "see [the state note](me5) for it",
            markdown=True,
            handles=_RESOLVED_HANDLES,
        )
    )
    assert 'href="/r/memory/5"' in out
    assert 'hx-get="/preview/memory/5"' in out
    assert ">the state note</a>" in out
