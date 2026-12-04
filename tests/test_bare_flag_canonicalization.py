"""gr802627 — a bare flag that collides with a closed-vocab value is
canonicalised to the closed spelling when the kind pins it to exactly
one *plain* tag axis, instead of bouncing with ``BadInput``.

The rewrite is deliberately narrow:

* the kind must be listed in ``_KIND_ALLOWED_AXES`` (unrestricted kinds
  leave every registered axis a candidate — genuinely ambiguous);
* exactly one usable axis may carry the value (``unknown`` on ``paper``
  spans nine axes — still refused, now with the spellings named);
* ``STATUS``/``PRIO``/``CACHE`` never rewrite — their spellings run
  guarded machinery (lifecycle transitions, ``split_prio``'s column
  write, cache-state rendering) or produce inert rows, so the strict
  rejection stands;
* ``kind=None`` stays strict for unscoped writes/filters;
* system-set targets (``DREAM:consolidated``/``acquire``,
  ``STALE:retracted-premise`` on ``memory``) refuse on both spellings —
  the bare form must not slip the system-set guards.
"""

from __future__ import annotations

import re

import pytest

import precis.runtime.scope as scope_mod
from precis.dispatch import Hub
from precis.errors import BadInput
from precis.graph.garden.candidates import GardenCandidate
from precis.graph.garden.proposals import emit_proposal
from precis.handlers._memory_environment import _scope_nodes
from precis.handlers.memory import MemoryHandler
from precis.runtime.core import PrecisRuntime
from precis.store import ChunkInsert, Store, Tag
from precis.store._tag_filter import _parse_tag_string, tag_filter_echo
from tests.conftest import id_of


@pytest.fixture
def memory(hub: Hub) -> MemoryHandler:
    return MemoryHandler(hub=hub)


# ── parse-level canonicalisation ──────────────────────────────────


def test_speculative_canonicalises_on_memory() -> None:
    """The gripe's failing call: ``tags=['speculative']`` on a memory is
    ``DREAM:speculative`` — the only axis the kind allows it under."""
    tag = Tag.parse_strict("speculative", kind="memory")
    assert tag.namespace == "closed"
    assert str(tag) == "DREAM:speculative"


def test_personal_canonicalises_on_memory() -> None:
    """The gripe's second shape: ``tags=['personal']`` → ``SPACE:personal``."""
    assert str(Tag.parse_strict("personal", kind="memory")) == "SPACE:personal"


def test_axis_not_usable_on_kind_stays_open() -> None:
    """``pinned`` collides with ``CACHE:pinned`` but memory carries no
    ``CACHE:`` axis — nothing is shadowed, so it stays an open tag
    (the documented ``tag(kind='memory', add=['pinned'])`` example)."""
    tag = Tag.parse_strict("pinned", kind="memory")
    assert tag.namespace == "open"
    assert tag.value == "pinned"


def test_unscoped_parse_still_rejects() -> None:
    for s in ("speculative", "urgent", "done"):
        with pytest.raises(BadInput, match="collides"):
            Tag.parse_strict(s)


def test_unrestricted_kind_still_rejects() -> None:
    """``finding`` isn't in ``_KIND_ALLOWED_AXES`` — every registered
    axis is a candidate, so the bare flag stays ambiguous."""
    with pytest.raises(BadInput, match="collides"):
        Tag.parse_strict("speculative", kind="finding")


def test_ambiguous_axes_reject_with_spellings() -> None:
    """``unknown`` lives under several ref axes usable on ``paper`` —
    refused, and the options name the closed spellings."""
    with pytest.raises(BadInput, match="ambiguous") as exc:
        Tag.parse_strict("unknown", kind="paper")
    assert "MATERIAL:unknown" in str(exc.value)


def test_multi_axis_collision_resolves_past_the_global_winner() -> None:
    """``unknown`` sits on ten closed axes; the ``_RESERVED_FLAGS``
    winner (``TRANSPORT:unknown``) is unusable on ``memory`` and used
    to mask the one usable collision, ``MOVE:unknown`` — the flag
    stayed an open tag no filter could find. The collision set now
    reads *every* axis the kind allows: one reading, canonicalised."""
    assert str(Tag.parse_strict("unknown", kind="memory")) == "MOVE:unknown"


def test_multi_axis_collision_unscoped_is_ambiguous() -> None:
    """Without a kind every registered axis is a candidate — refused,
    and the options name all the spellings, not just the map winner."""
    with pytest.raises(BadInput, match="ambiguous") as exc:
        Tag.parse_strict("unknown")
    assert "MOVE:unknown" in str(exc.value)
    assert "TRANSPORT:unknown" in str(exc.value)


def test_machinery_axes_still_reject() -> None:
    """``STATUS:``/``PRIO:`` spellings route through lifecycle and
    prio-column machinery that reads the raw tag list — the bare flag
    must spell the axis."""
    with pytest.raises(BadInput, match="bare flag 'urgent'"):
        Tag.parse_strict("urgent", kind="todo")
    with pytest.raises(BadInput, match="bare flag 'done'"):
        Tag.parse_strict("done", kind="todo")


def test_cache_axis_still_rejects() -> None:
    """A ``CACHE:`` row is rendered cache state, not a flag — a rewritten
    ``pinned`` would be inert, so the bare form stays refused."""
    with pytest.raises(BadInput, match="bare flag 'pinned'"):
        Tag.parse_strict("pinned", kind="paper")


def test_watch_axis_still_rejects() -> None:
    """``WATCH:<interval>`` schedules a real re-fetch — a stray ``daily``
    must not silently program the watch sweep."""
    with pytest.raises(BadInput, match="bare flag 'daily'"):
        Tag.parse_strict("daily", kind="web")
    with pytest.raises(BadInput, match="bare flag 'hourly'"):
        Tag.parse_strict("hourly", kind="websearch")


def test_filter_normalization_canonicalises() -> None:
    """``tags=['speculative']`` as a memory search filter resolves to
    the fenced closed form — before, it raised. The emitted ``~``
    spelling marks the stored-shape expansion: the flag names the
    token, so the filter also reaches ``OPEN``/``FLAG`` rows written
    before the flag had a closed home (gr802627 review)."""
    assert Tag.normalize_filter(["speculative"], kind="memory") == [
        "~DREAM:speculative"
    ]
    assert Tag.normalize_filter(["!speculative"], kind="memory") == [
        "!~DREAM:speculative"
    ]


def test_filter_dedup_uses_the_parse_collision_set() -> None:
    """gr492995's dedup dropped a bare flag whenever the
    ``_RESERVED_FLAGS`` winner was in the filter — last-wins let
    ``TRANSPORT:unknown`` swallow the genuinely ambiguous ``unknown``.
    The dedup now applies the same collision rules as parsing: the
    flag drops only when the kind pins it to one spelling that is
    already given."""
    # Unambiguous duplicate preserved (the gr492995 case).
    assert Tag.normalize_filter(["DREAM:speculative", "speculative"]) == [
        "DREAM:speculative"
    ]
    # Kind-pinned duplicate: ``unknown`` on memory resolves to
    # ``MOVE:unknown`` — already given, so the flag drops.
    assert Tag.normalize_filter(["MOVE:unknown", "unknown"], kind="memory") == [
        "MOVE:unknown"
    ]
    # Ambiguous flag: ``unknown`` unscoped spans ten axes — kept, and
    # parsing refuses with every spelling named.
    with pytest.raises(BadInput, match="ambiguous"):
        Tag.normalize_filter(["TRANSPORT:unknown", "unknown"])


def test_open_sentinel_names_the_stored_open_row() -> None:
    """``OPEN:`` names the stored open namespace — even where the bare
    flag canonicalises, the displayed ``OPEN:unknown`` form still
    resolves to the pre-change open row."""
    tag = Tag.parse_strict("OPEN:unknown", kind="memory")
    assert tag.namespace == "open"
    assert tag.value == "unknown"
    tag = Tag.parse_strict("OPEN:unknown")
    assert tag.namespace == "open" and tag.value == "unknown"


def test_tilde_prefixed_open_tag_escapes_the_marker() -> None:
    """An open tag literally starting with ``~`` would collide with the
    stored-shape marker — normalize emits the ``=OPEN:`` exact escape so
    the filter still names the stored row."""
    assert Tag.normalize_filter(["~foo"], kind="memory") == ["=OPEN:~foo"]
    assert _parse_tag_string("=OPEN:~foo") == [("OPEN", "~foo")]


# ── write path (put / tag / supersede) ────────────────────────────


def test_put_canonicalises(memory: MemoryHandler, store: Store) -> None:
    resp = memory.put(text="a hunch", tags=["speculative"])
    rid = id_of(resp.body)
    assert "DREAM:speculative" in {str(t) for t in store.tags_for(rid)}


def test_put_canonicalises_space(memory: MemoryHandler, store: Store) -> None:
    """``personal`` → ``SPACE:personal`` displaces the default
    ``SPACE:research``; the non-colliding flags stay open tags."""
    resp = memory.put(text="trip notes", tags=["personal", "travel", "ireland"])
    rid = id_of(resp.body)
    tags = {str(t) for t in store.tags_for(rid)}
    assert "SPACE:personal" in tags
    assert "SPACE:research" not in tags
    assert {"travel", "ireland"} <= tags


def test_tag_verb_canonicalises_both_directions(
    memory: MemoryHandler, store: Store
) -> None:
    rid = id_of(memory.put(text="x").body)
    memory.tag(id=rid, add=["speculative"])
    assert "DREAM:speculative" in {str(t) for t in store.tags_for(rid)}
    memory.tag(id=rid, remove=["speculative"])
    assert "DREAM:speculative" not in {str(t) for t in store.tags_for(rid)}


def test_search_filter_finds_fenced_row(memory: MemoryHandler) -> None:
    """``DREAM:speculative`` is hidden from default search; the bare-flag
    filter lands the explicit closed spelling that lifts the fence."""
    rid = id_of(memory.put(text="a hunch about liminal tags").body)
    memory.tag(id=rid, add=["speculative"])
    out = memory.search(q="liminal tags", tags=["speculative"])
    assert str(rid) in out.body or f"id={rid}" in out.body


def test_system_dream_values_refused_on_both_spellings(
    memory: MemoryHandler,
) -> None:
    """The system-set guard catches the bare form too — canonicalising
    must not mint system provenance."""
    for bad in ("consolidated", "acquire", "DREAM:consolidated", "DREAM:acquire"):
        with pytest.raises(BadInput, match="system-set"):
            memory.put(text="x", tags=[bad])


def test_system_stale_refused_on_both_spellings(
    memory: MemoryHandler,
) -> None:
    with pytest.raises(BadInput, match="system-set"):
        memory.put(text="x", tags=["retracted-premise"])
    rid = id_of(memory.put(text="x").body)
    with pytest.raises(BadInput, match="system-set"):
        memory.tag(id=rid, add=["retracted-premise"])
    with pytest.raises(BadInput, match="system-set"):
        memory.tag(id=rid, remove=["retracted-premise"])


def test_supersede_new_tags_canonicalises_and_guards(
    memory: MemoryHandler, store: Store
) -> None:
    """``new_tags`` goes through the same canonicalising parse —
    ``personal`` → ``SPACE:personal`` (a closed prefix carries one
    value, so an explicit ``speculative`` → ``DREAM:speculative`` would
    then be displaced by the mandatory ``DREAM:consolidated``)."""
    a = id_of(memory.put(text="alpha hunch").body)
    b = id_of(memory.put(text="beta hunch").body)
    out = memory.supersede(
        merge_ids=[a, b], new_text="merged hunch", new_tags=["personal"]
    )
    sid = id_of(out.body)
    tags = {str(t) for t in store.tags_for(sid)}
    assert {"SPACE:personal", "DREAM:consolidated"} <= tags

    c = id_of(memory.put(text="gamma hunch").body)
    d = id_of(memory.put(text="delta hunch").body)
    with pytest.raises(BadInput, match="system-set"):
        memory.supersede(merge_ids=[c, d], new_text="merged", new_tags=["consolidated"])


# ── downstream checks read the canonical form ─────────────────────


def test_put_multi_axis_flag_canonicalises(memory: MemoryHandler, store: Store) -> None:
    resp = memory.put(text="unclear", tags=["unknown"])
    rid = id_of(resp.body)
    assert "MOVE:unknown" in {str(t) for t in store.tags_for(rid)}


def test_put_bare_speculative_stamps_dream_defaults(
    memory: MemoryHandler, store: Store
) -> None:
    """The refresh-floor stamp scanned the raw spelling, so a bare
    ``speculative`` skipped it even though the write stored
    ``DREAM:speculative`` — the canonical read restores the floor."""
    resp = memory.put(text="a hunch", tags=["speculative"])
    rid = id_of(resp.body)
    ref = store.get_ref(kind="memory", id=rid)
    assert ref is not None and ref.auto_refresh_days == 60


def test_bare_space_flag_engages_the_axis_on_domain_search(
    memory: MemoryHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tags=['personal']`` pins the ``SPACE:`` axis — the domain's
    default space filter must not AND on top of the canonicalised
    tag and demand both spaces at once."""
    rid = id_of(memory.put(text="Domspb trip notes", tags=["personal"]).body)
    monkeypatch.setenv(scope_mod.DOMAIN_ENV, "repo-dev")
    body = memory.search(q="Domspb", tags=["personal"]).body
    assert f"memory {rid}" in body or f"me{rid}" in body


def test_bare_space_flag_scopes_section_validation(hub: Hub) -> None:
    """``tags=['repo-dev', 'section:<x>']`` — the write stores
    ``SPACE:repo-dev``, so that space's registry gates the value. The
    raw-string scan used the ``SPACE:research`` fallback instead, whose
    open registry let an unregistered value through."""
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root_body = (
        "Root of the dev graph. Hubs are tagged section:index. Each node "
        "also carries one type tag: section:threads, section:runbooks, "
        "section:gotchas, section:workflow, section:reference."
    )
    root = id_of(handler.put(text=root_body, title="Dev root", tags=["repo-dev"]).body)
    handler.tag(id=root, add=["section:index"])
    sub = id_of(handler.put(text="members", title="Dev hub", tags=["repo-dev"]).body)
    handler.tag(id=sub, add=["section:index"])
    store.add_link(src_ref_id=sub, dst_ref_id=root, relation="part-of")

    with pytest.raises(BadInput, match="rulings"):
        handler.put(text="what was ruled", tags=["repo-dev", "section:rulings"])

    ok = handler.put(text="the rule", tags=["repo-dev", "section:workflow"])
    rid = id_of(ok.body)
    stored = {str(t) for t in store.tags_for(rid)}
    assert {"SPACE:repo-dev", "section:workflow"} <= stored


# ── legacy ``OPEN:<flag>`` rows stay reachable ─────────────────────
#
# ``unknown`` (and ``n-a``) were *accepted open tags* on memory before
# the flag gained its ``MOVE:`` home — the last-wins
# ``_RESERVED_FLAGS`` winner (``TRANSPORT:``) was unusable on the
# kind, so writes stored ``(OPEN, 'unknown')`` rows. The same
# ``tags=['unknown']`` / ``remove=['unknown']`` calls must still
# reach them, and the displayed ``OPEN:unknown`` spelling must too.


def _seed_open_unknown(memory: MemoryHandler, store: Store) -> int:
    """A memory carrying the pre-change ``OPEN:unknown`` row — seeded
    straight onto the store, the way the validated write path stored
    it before the flag had a closed home."""
    rid = id_of(memory.put(text="legacy-tagged note").body)
    store.add_tag(rid, Tag.open("unknown"), set_by="agent")
    return rid


def test_bare_flag_search_reaches_legacy_open_row(
    memory: MemoryHandler, store: Store
) -> None:
    """The pre-change ``search(tags=['unknown'])`` call still finds a
    row stamped when the flag was open — the emitted ``~`` spelling
    expands across every stored shape."""
    rid = _seed_open_unknown(memory, store)
    body = memory.search(q="legacy-tagged", tags=["unknown"]).body
    assert f"memory {rid}" in body or f"me{rid}" in body


def test_open_sentinel_search_reaches_legacy_open_row(
    memory: MemoryHandler, store: Store
) -> None:
    """The displayed ``OPEN:unknown`` spelling resolves to the stored
    open row rather than canonicalising away from it."""
    rid = _seed_open_unknown(memory, store)
    body = memory.search(q="legacy-tagged", tags=["OPEN:unknown"]).body
    assert f"memory {rid}" in body or f"me{rid}" in body


def test_bare_flag_search_still_reaches_the_closed_row(
    memory: MemoryHandler, store: Store
) -> None:
    """The same ``tags=['unknown']`` filter reaches both stored
    shapes — a new ``MOVE:unknown`` write and the legacy open row."""
    new_rid = id_of(memory.put(text="new-style unclear", tags=["unknown"]).body)
    old_rid = _seed_open_unknown(memory, store)
    body = memory.search(tags=["unknown"], page_size=50).body
    assert f"me{new_rid}" in body or f"memory {new_rid}" in body
    assert f"me{old_rid}" in body or f"memory {old_rid}" in body


def test_bare_flag_remove_reaches_legacy_open_row(
    memory: MemoryHandler, store: Store
) -> None:
    """The pre-change ``tag(remove=['unknown'])`` call clears the
    legacy open row — and a closed row with the same token."""
    rid = _seed_open_unknown(memory, store)
    memory.tag(id=rid, remove=["unknown"])
    assert {str(t) for t in store.tags_for(rid)} == {"SPACE:research"}

    both = id_of(memory.put(text="x").body)
    store.add_tag(both, Tag.open("unknown"), set_by="agent")
    store.add_tag(both, Tag.closed("MOVE", "unknown"), set_by="agent")
    memory.tag(id=both, remove=["unknown"])
    assert "unknown" not in {t.value for t in store.tags_for(both)}


def test_open_sentinel_remove_reaches_legacy_open_row(
    memory: MemoryHandler, store: Store
) -> None:
    """``remove=['OPEN:unknown']`` — the displayed form copy-pasted
    back — deletes exactly the open row it names."""
    rid = _seed_open_unknown(memory, store)
    memory.tag(id=rid, remove=["OPEN:unknown"])
    assert "unknown" not in {t.value for t in store.tags_for(rid)}


def test_open_sentinel_add_stays_open(memory: MemoryHandler, store: Store) -> None:
    """``add=['OPEN:unknown']`` writes the open row it names — the
    sentinel escape never canonicalises."""
    rid = id_of(memory.put(text="x").body)
    memory.tag(id=rid, add=["OPEN:unknown"])
    stored = {(t.namespace, t.value) for t in store.tags_for(rid)}
    assert ("open", "unknown") in stored
    assert ("closed", "unknown") not in stored


# ── ``OPEN:`` is open-only, whatever the remainder looks like ──────
#
# The sentinel names the *stored open row* verbatim — including
# remainders whose spelling resembles a closed axis (gr802627
# review). ``OPEN:SPACE:personal`` must resolve to the open tag
# ``space:personal``, not the closed ``SPACE:`` row, and an
# ``OPEN:x`` filter must not also match a ``FLAG`` row carrying the
# same token.


def test_open_sentinel_remainder_never_reads_as_closed_axis() -> None:
    """A ``OPEN:`` remainder that looks like ``AXIS:value`` still
    resolves to the open tag it names — the sentinel pins the
    namespace, it does not reparse."""
    tag = Tag.parse_strict("OPEN:SPACE:personal", kind="memory")
    assert tag.namespace == "open"
    assert tag.value == "space:personal"
    tag = Tag.parse_strict("OPEN:MOVE:unknown", kind="memory")
    assert tag.namespace == "open" and tag.value == "move:unknown"


def test_open_sentinel_filter_is_open_only() -> None:
    """``tags=['OPEN:unknown']`` emits the ``=OPEN:`` exact-axis
    escape — the displayed sentinel form names the stored open row
    only, not a ``FLAG`` row carrying the same token."""
    assert Tag.normalize_filter(["OPEN:unknown"], kind="memory") == ["=OPEN:unknown"]
    assert Tag.normalize_filter(["!OPEN:unknown"], kind="memory") == ["!=OPEN:unknown"]
    assert _parse_tag_string("=OPEN:unknown") == [("OPEN", "unknown")]


def _seed_flag_unknown(memory: MemoryHandler, store: Store) -> int:
    """A memory carrying a ``(FLAG, 'unknown')`` row — the other
    bare-word sentinel the ``~`` expansion must reach and
    ``=OPEN:`` must not."""
    rid = id_of(memory.put(text="legacy-flagged note").body)
    store.add_tag(rid, Tag.flag("unknown"), set_by="agent")
    return rid


def test_open_sentinel_search_skips_flag_row(
    memory: MemoryHandler, store: Store
) -> None:
    """``tags=['OPEN:unknown']`` finds the stored open row only — a
    ``FLAG`` row with the same token stays out."""
    open_rid = _seed_open_unknown(memory, store)
    flag_rid = _seed_flag_unknown(memory, store)
    body = memory.search(tags=["OPEN:unknown"], page_size=50).body
    assert f"me{open_rid}" in body or f"memory {open_rid}" in body
    assert f"me{flag_rid}" not in body


def test_bare_flag_search_reaches_flag_row(memory: MemoryHandler, store: Store) -> None:
    """The ``~`` expansion is what makes the sentinel distinction
    matter: ``tags=['unknown']`` names the token, so it reaches the
    ``FLAG`` shape too."""
    flag_rid = _seed_flag_unknown(memory, store)
    body = memory.search(tags=["unknown"], page_size=50).body
    assert f"me{flag_rid}" in body or f"memory {flag_rid}" in body


def test_open_sentinel_write_names_open_row_not_closed_axis(
    memory: MemoryHandler, store: Store
) -> None:
    """``add``/``remove`` honour the sentinel the same way —
    ``OPEN:MOVE:unknown`` writes and clears the open row
    ``move:unknown``, never the closed ``MOVE:`` axis it resembles."""
    rid = id_of(memory.put(text="x").body)
    memory.tag(id=rid, add=["OPEN:MOVE:unknown"])
    stored = {(t.namespace, t.prefix, t.value) for t in store.tags_for(rid)}
    assert ("open", None, "move:unknown") in stored
    assert ("closed", "MOVE", "unknown") not in stored
    memory.tag(id=rid, remove=["OPEN:MOVE:unknown"])
    assert "move:unknown" not in {t.value for t in store.tags_for(rid)}


# ── Python-side tag filters expand the same stored shapes ──────────
#
# ``view='smells'``, ``view='shape'`` and ``view='reads'`` filter
# refs off stored tags outside ``build_tag_filter``. A literal
# compare against the flattened spelling can't express ``~``/``=``
# emissions — positive filters dropped every matching row and
# negated ones kept them (gr802627 review). These check each view
# honours the expansion.


def _proposal(store: Store, ref_id: int) -> None:
    """One open garden proposal on the node — the ledger row the
    smells rollup counts."""
    assert (
        emit_proposal(
            store,
            GardenCandidate(
                detector="anchor_rot",
                action="rewrite",
                target_kind="ref",
                target_id=ref_id,
                title="Repair anchor_rot",
                evidence={"observed": "missing scripts/fixture"},
            ),
            rationale="Fixture evidence supports this repair",
        )
        is not None
    )


def test_smells_rollup_expands_stored_shapes(
    memory: MemoryHandler, store: Store
) -> None:
    closed_rid = id_of(memory.put(text="closed move", tags=["unknown"]).body)
    open_rid = _seed_open_unknown(memory, store)
    plain_rid = id_of(memory.put(text="plain note").body)
    for rid in (closed_rid, open_rid, plain_rid):
        _proposal(store, rid)

    body = memory.search(view="smells", tags=["unknown"], members=True).body
    assert f"me{closed_rid}" in body
    assert f"me{open_rid}" in body
    assert f"me{plain_rid}" not in body

    neg = memory.search(view="smells", tags=["!unknown"], members=True).body
    assert f"me{plain_rid}" in neg
    assert f"me{closed_rid}" not in neg
    assert f"me{open_rid}" not in neg


def test_shape_scope_expands_stored_shapes(memory: MemoryHandler, store: Store) -> None:
    """``view='shape'``'s ``_scope_nodes`` ran the same literal
    compare — ``_scope_nodes`` is the choke point ``render_shape``
    and ``count_shape_nodes`` share."""
    closed_rid = id_of(memory.put(text="closed move", tags=["unknown"]).body)
    open_rid = _seed_open_unknown(memory, store)
    plain_rid = id_of(memory.put(text="plain note").body)

    scoped = _scope_nodes(store, None, None, ["unknown"])
    assert closed_rid in scoped.nodes
    assert open_rid in scoped.nodes
    assert plain_rid not in scoped.nodes

    negated = _scope_nodes(store, None, None, ["!unknown"])
    assert plain_rid in negated.nodes
    assert closed_rid not in negated.nodes
    assert open_rid not in negated.nodes


def test_reads_view_expands_stored_shapes(memory: MemoryHandler, store: Store) -> None:
    """``view='reads'`` filtered the flattened ``tag_values`` array
    literally — the same ``~``/``=OPEN:`` blind spot, now routed
    through ``build_tag_filter`` itself."""
    closed_rid = id_of(memory.put(text="closed move", tags=["unknown"]).body)
    open_rid = _seed_open_unknown(memory, store)
    flag_rid = _seed_flag_unknown(memory, store)

    body = memory.search(view="reads", tags=["unknown"], page_size=50).body
    for rid in (closed_rid, open_rid, flag_rid):
        assert f"me{rid}" in body

    neg = memory.search(view="reads", tags=["!unknown"], page_size=50).body
    for rid in (closed_rid, open_rid, flag_rid):
        assert f"me{rid}" not in neg

    only_open = memory.search(view="reads", tags=["OPEN:unknown"], page_size=50).body
    assert f"me{open_rid}" in only_open
    assert f"me{closed_rid}" not in only_open
    assert f"me{flag_rid}" not in only_open


# ── emission spellings never reach a replayable call (review) ─────
#
# ``~AXIS:v``/``=OPEN:v`` are emission-only: replayed through
# ``normalize_filter`` the first misreads as an unknown closed axis
# and the second refuses, so a ``next:``/``narrow:`` call carrying
# them filters a different set. Next-page calls echo the caller's
# spellings; resolved-list echoes re-spell via ``tag_filter_echo``.


def test_tag_filter_echo_respells_emissions() -> None:
    assert tag_filter_echo("~MOVE:unknown") == "unknown"
    assert tag_filter_echo("!~MOVE:unknown") == "!unknown"
    assert tag_filter_echo("=OPEN:space:personal") == "OPEN:space:personal"
    assert tag_filter_echo("!=OPEN:x") == "!OPEN:x"
    # Anything else is already a caller spelling.
    assert tag_filter_echo("DREAM:speculative") == "DREAM:speculative"
    assert tag_filter_echo("spec:*") == "spec:*"
    # Round-trip: the respelled form re-normalises to the emission.
    assert Tag.normalize_filter(["unknown"], kind="memory") == ["~MOVE:unknown"]
    assert Tag.normalize_filter(["OPEN:x"], kind="memory") == ["=OPEN:x"]


def test_index_next_page_echoes_caller_tags(memory: MemoryHandler) -> None:
    """``view='index'``'s continuation used to carry ``~MOVE:unknown``
    — replaying it raised on the emission-only marker and lost the
    rest of the page set."""
    id_of(memory.put(text="unclear one", tags=["unknown"]).body)
    id_of(memory.put(text="unclear two", tags=["unknown"]).body)
    body = memory.search(tags=["unknown"], view="index", page_size=1).body
    assert 'next: search {"t": "memory", "tags": ["unknown"]' in body
    assert "~MOVE" not in body and "=OPEN" not in body


def test_toc_next_page_echoes_caller_tags(memory: MemoryHandler) -> None:
    """``view='toc'``'s ``more`` call echoes ``tags=`` as spelled —
    the normalized ``~``/``=OPEN:`` forms aren't replayable input."""
    for i in range(3):
        id_of(memory.put(text=f"unclear {i}", tags=["unknown"]).body)
    body = memory.search(tags=["unknown"], view="toc", page_size=1).body
    assert '"tags": ["unknown"]' in body
    assert "~MOVE" not in body and "=OPEN" not in body


# ── ``OPEN:`` routes through strict parsing, never the axis
#    fallback (review) ─────────────────────────────────────────────
#
# ``normalize_filter``'s axis-in-use pass-through answers "is this
# UPPERCASE namespace in the tags table?" — ``OPEN`` always is, so
# ``OPEN:SPACE:personal`` passed through verbatim and looked up the
# uppercase remainder while writes store ``space:personal``.


def test_open_sentinel_skips_axis_in_use_fallback() -> None:
    assert Tag.normalize_filter(
        ["OPEN:SPACE:personal"], kind="memory", axis_in_use=lambda p: True
    ) == ["=OPEN:space:personal"]
    assert Tag.normalize_filter(
        ["!OPEN:SPACE:personal"], kind="memory", axis_in_use=lambda p: True
    ) == ["!=OPEN:space:personal"]
    # A genuinely in-use unregistered axis still passes through.
    assert Tag.normalize_filter(
        ["MATERIAL:unknown"], kind="paper", axis_in_use=lambda p: True
    ) == ["MATERIAL:unknown"]


def test_open_sentinel_count_view_matches_stored_row(
    memory: MemoryHandler, store: Store
) -> None:
    """The axis-in-use path end to end: ``view='count'`` runs
    ``normalize_filter`` with ``axis_in_use`` — ``OPEN:SPACE:personal``
    must find the stored open ``space:personal`` row."""
    rid = id_of(memory.put(text="x").body)
    store.add_tag(rid, Tag.open("space:personal"), set_by="agent")
    resp = memory.search(view="count", tags=["OPEN:SPACE:personal"])
    assert resp.result_count == 1


# ── system-set guards read the resolved namespace (review) ────────
#
# The DREAM/STALE write guards stripped ``OPEN:`` then read the
# remainder — so ``OPEN:consolidated``/``OPEN:retracted-premise``
# were refused even though the sentinel resolves to ordinary open
# tags. The guards now apply to the resolved closed namespace and
# value.


def test_open_sentinel_passes_system_dream_guard(
    memory: MemoryHandler, store: Store
) -> None:
    resp = memory.put(text="x", tags=["OPEN:consolidated", "OPEN:acquire"])
    rid = id_of(resp.body)
    stored = {(t.namespace, t.prefix, t.value) for t in store.tags_for(rid)}
    assert ("open", None, "consolidated") in stored
    assert ("open", None, "acquire") in stored
    assert ("closed", "DREAM", "consolidated") not in stored
    assert ("closed", "DREAM", "acquire") not in stored


def test_open_sentinel_passes_system_stale_guard(
    memory: MemoryHandler, store: Store
) -> None:
    rid = id_of(memory.put(text="x").body)
    memory.tag(id=rid, add=["OPEN:retracted-premise"])
    assert ("open", "retracted-premise") in {
        (t.namespace, t.value) for t in store.tags_for(rid)
    }
    memory.tag(id=rid, remove=["OPEN:retracted-premise"])
    assert "retracted-premise" not in {t.value for t in store.tags_for(rid)}


def test_system_guards_still_refuse_both_spellings(memory: MemoryHandler) -> None:
    """The resolved-namespace guard still catches the closed spelling
    and the canonicalising bare flag — only the ``OPEN:`` escape is
    exempt."""
    for bad in (
        "consolidated",
        "acquire",
        "retracted-premise",
        "DREAM:consolidated",
        "STALE:retracted-premise",
    ):
        with pytest.raises(BadInput, match="system-set"):
            memory.put(text="x", tags=[bad])


# ── paper/cfp continuations echo caller spellings (review) ────────
#
# The tags-only and read-state listings' "see more"/keyset calls
# carried the *normalized* filter — replayed, ``=OPEN:x`` refuses
# outright and ``~AXIS:v`` misreads as an unknown closed axis, so the
# continuation couldn't be replayed at all. The echoes carry the
# caller spelling (raw list where it survives; ``tag_filter_echo``
# where only the resolved form reached the renderer).


def _seed_tagged_paper(store: Store, slug: str, tag: Tag) -> int:
    rid = store.insert_ref(kind="paper", slug=slug, title=f"Paper {slug}").id
    store.add_tag(rid, tag, set_by="agent")
    return rid


def test_paper_see_more_echoes_open_sentinel(hub: Hub, store: Store) -> None:
    """``search(kind='paper', tags=['OPEN:topic:x'])``'s continuation
    used to carry ``=OPEN:topic:x`` — a spelling ``normalize_filter``
    refuses — so raising ``page_size`` replayed a call that errors
    (gr802627 review). The echo keeps the caller's ``OPEN:``
    spelling."""
    from precis.handlers.paper import PaperHandler

    handler = PaperHandler(hub=hub)
    for i in range(3):
        _seed_tagged_paper(store, f"echo-{i}", Tag.open("topic:x"))
    body = handler.search(tags=["OPEN:topic:x"], page_size=1).body
    assert '"tags": ["OPEN:topic:x"]' in body
    assert "=OPEN:" not in body


def test_paper_see_more_echoes_bare_flag_and_expands(hub: Hub, store: Store) -> None:
    """``tags=['speculative']`` on paper pins to ``DREAM:`` — the
    ``~`` emission's stored-shape expansion reaches a legacy open row
    and the closed row, while the continuation echoes the bare flag
    the caller spelled, never ``~DREAM:…``."""
    from precis.handlers.paper import PaperHandler

    handler = PaperHandler(hub=hub)
    open_rid = _seed_tagged_paper(store, "spec-open", Tag.open("speculative"))
    closed_rid = _seed_tagged_paper(
        store, "spec-closed", Tag.closed("DREAM", "speculative")
    )
    _seed_tagged_paper(store, "spec-other", Tag.open("other-tag"))
    body = handler.search(tags=["speculative"], page_size=1).body
    assert '"tags": ["speculative"]' in body
    assert "~DREAM" not in body
    # The stored-shape expansion matches both rows — page one lists
    # one and reports the full total.
    assert " of 2" in body
    all_rows = handler.search(tags=["speculative"], page_size=50).body
    assert f"pa{open_rid}" in all_rows
    assert f"pa{closed_rid}" in all_rows


def test_read_state_keyset_echoes_caller_tags(hub: Hub, store: Store) -> None:
    """The read-state listing's keyset continuation re-issued the
    normalized filter the same way — ``tags=['~DREAM:speculative']``
    / ``'=OPEN:x'`` would error on replay; it echoes the caller
    spelling instead (gr802627 review)."""
    from precis.handlers.paper import PaperHandler

    handler = PaperHandler(hub=hub)
    for i in range(3):
        _seed_tagged_paper(store, f"rs-{i}", Tag.open("topic:x"))
    body = handler.search(tags=["OPEN:topic:x"], unread=True, page_size=1).body
    assert '"tags": ["OPEN:topic:x"]' in body
    assert "=OPEN:" not in body


# ── one table across every tag-handling path (td802978 round 6) ───

_FLAG_SPELLINGS = [
    pytest.param(spelling, id=spelling.replace(":", "-"))
    for flag in ("speculative", "personal", "unknown")
    for spelling in (flag, f"OPEN:{flag}")
]


@pytest.mark.parametrize("spelling", _FLAG_SPELLINGS)
def test_flag_spelling_table(
    runtime_with_store: PrecisRuntime, store: Store, spelling: str
) -> None:
    """Each caller spelling round-trips put / tag add / tag remove /
    plain, ``sort='recency'`` and dated search, and an index listing's
    next-page call — the filter, removal and echo all agree on it."""
    rt = runtime_with_store
    token = f"zorblax{abs(hash(spelling)) % 100000}"

    def search(**extra: object) -> str:
        out = rt.dispatch(
            "search",
            {"kind": "memory", "q": token, "tags": [spelling], **extra},
        )
        assert "[error:" not in out, out
        return out

    put = rt.dispatch(
        "put", {"kind": "memory", "text": f"{token} one", "tags": [spelling]}
    )
    assert "[error:" not in put, put
    rid = id_of(put)
    other = id_of(rt.dispatch("put", {"kind": "memory", "text": f"{token} two"}))
    rt.dispatch("tag", {"kind": "memory", "id": other, "add": [spelling]})

    for extra in (
        {},
        {"sort": "recency"},
        {"since": "2000-01-01"},
        {"sort": "recency", "since": "2000-01-01"},
    ):
        out = search(**extra)
        assert re.search(rf"(#|memory ){rid}\b", out), (spelling, extra, out)
        assert re.search(rf"(#|memory ){other}\b", out), (spelling, extra, out)

    listing = rt.dispatch(
        "search",
        {"kind": "memory", "tags": [spelling], "view": "index", "page_size": 1},
    )
    assert "[error:" not in listing, listing
    assert f'"tags": ["{spelling}"]' in listing, listing
    assert "~" not in listing.split("next:", 1)[-1].split("\n", 1)[0], listing
    assert "=OPEN" not in listing, listing
    replay = rt.dispatch(
        "search",
        {
            "kind": "memory",
            "tags": [spelling],
            "view": "index",
            "page_size": 1,
            "page": 2,
        },
    )
    assert "[error:" not in replay, replay

    for target in (rid, other):
        out = rt.dispatch("tag", {"kind": "memory", "id": target, "remove": [spelling]})
        assert "[error:" not in out, out
        assert not {t.value for t in store.tags_for(target)} & {
            spelling.removeprefix("OPEN:")
        }, (spelling, target)


@pytest.mark.parametrize("flag", ["speculative", "personal", "unknown"])
def test_apply_tag_ops_bare_remove_clears_every_stored_shape(
    memory: MemoryHandler, store: Store, flag: str
) -> None:
    """The shared ``apply_tag_ops`` path (paper, cfp, …) removes the
    closed row and the legacy ``OPEN:`` / ``FLAG:`` rows for a bare flag,
    but only the open row for an explicit ``OPEN:`` spelling."""
    from precis.utils.link_tag_ops import apply_tag_ops

    rid = id_of(memory.put(text="shapes").body)
    closed = Tag.parse_strict(flag, kind="memory")
    store.add_tag(rid, closed, set_by="agent")
    store.add_tag(rid, Tag.open(flag), set_by="agent")
    store.add_tag(rid, Tag.flag(flag), set_by="agent")
    apply_tag_ops(store, "memory", rid, tags=None, untags=[flag])
    assert flag not in {t.value for t in store.tags_for(rid)}

    store.add_tag(rid, closed, set_by="agent")
    store.add_tag(rid, Tag.open(flag), set_by="agent")
    apply_tag_ops(store, "memory", rid, tags=None, untags=[f"OPEN:{flag}"])
    assert closed in set(store.tags_for(rid))
    assert Tag.open(flag) not in set(store.tags_for(rid))


# ── sorted/dated source search keeps its pre-change reads ─────────
#
# ``_dispatch_source_search`` never validated ``tags=`` before
# gr802627 — the kind-scoped canonicalisation must not refuse the
# calls that path always answered (td802977 review): a bare flag the
# scope can't pin still searches its legacy OPEN/FLAG rows, a stored
# uppercase namespace the registry never lists still passes, and the
# ``status=`` desugar still works on a kind with no STATUS axis.


def _source_search(rt: PrecisRuntime, **args: object) -> str:
    out = rt.dispatch("search", args)
    assert "[error:" not in out, out
    return out


def _seed_chunked(store: Store, kind: str, title: str, text: str) -> int:
    """A ref of any kind with one searchable chunk — the source-search
    path ranks chunks, so a bare ``insert_ref`` never matches ``q=``."""
    slug = title.lower().replace(" ", "-") if kind == "paper" else None
    ref = store.insert_ref(kind=kind, slug=slug, title=title)
    store.chunks.insert_chunks(ref.id, [ChunkInsert(ord=0, text=text, embedding=None)])
    return ref.id


def test_source_search_multi_kind_bare_flag_reads_legacy_rows(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The review's failing call: ``search(kind='memory,paper', q=…,
    sort='recency', tags=['speculative'])`` — the unscoped parse can't
    pin the flag, so the filter keeps the caller's spelling and the
    store's OPEN/FLAG expansion finds the rows it always found."""
    token = "zorblaxmultikind"
    open_rid = _seed_chunked(store, "memory", "multi open hunch", f"{token} hunch")
    store.add_tag(open_rid, Tag.open("speculative"), set_by="agent")
    flag_rid = _seed_chunked(store, "memory", "multi flag notion", f"{token} notion")
    store.add_tag(flag_rid, Tag.flag("speculative"), set_by="agent")
    paper_rid = _seed_chunked(store, "paper", "multi paper hunch", f"{token} paper")
    store.add_tag(paper_rid, Tag.open("speculative"), set_by="agent")

    out = _source_search(
        runtime_with_store,
        kind="memory,paper",
        q=token,
        sort="recency",
        tags=["speculative"],
    )
    assert "multi open hunch" in out, out
    assert "multi flag notion" in out, out
    assert "multi paper hunch" in out, out


def test_source_search_single_kind_bare_flag_expands(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """One kind in scope still pins: ``tags=['speculative']`` on memory
    reaches the closed ``DREAM:`` row AND a legacy open row through the
    ``~`` stored-shape expansion."""
    token = "zorblaxsinglekind"
    closed_rid = _seed_chunked(store, "memory", "single closed hunch", f"{token} hunch")
    store.add_tag(closed_rid, Tag.closed("DREAM", "speculative"), set_by="agent")
    open_rid = _seed_chunked(store, "memory", "single open notion", f"{token} notion")
    store.add_tag(open_rid, Tag.open("speculative"), set_by="agent")

    out = _source_search(
        runtime_with_store, kind="memory", q=token, sort="recency", tags=["speculative"]
    )
    assert "single closed hunch" in out, out
    assert "single open notion" in out, out


def test_source_search_machinery_axis_flag_reads_legacy_rows(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """``tags=['done']`` on todo collides with the guarded ``STATUS:``
    axis — the write-side refusal stands, but the sorted read keeps
    its pre-change behaviour: the legacy open row it always found."""
    token = "zorblaxmachinery"
    rid = _seed_chunked(store, "todo", "legacy done task", f"{token} task")
    store.add_tag(rid, Tag.open("done"), set_by="agent")

    out = _source_search(
        runtime_with_store, kind="todo", q=token, sort="recency", tags=["done"]
    )
    assert "legacy done task" in out, out


def test_source_search_unregistered_axis_in_use_passes(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The review's second finding: a stored uppercase namespace the
    ``_CLOSED_VOCAB`` registry never lists (``METHOD:``) passes the
    sorted path — the ``axis_in_use`` lookup it used to omit — scoped
    and unscoped alike."""
    token = "zorblaxaxis"
    rid = _seed_chunked(store, "memory", "axis note", f"{token} note")
    store.add_tag(rid, Tag.closed("METHOD", "review"), set_by="agent")

    for kind in ("memory", "memory,paper"):
        out = _source_search(
            runtime_with_store,
            kind=kind,
            q=token,
            sort="recency",
            tags=["METHOD:review"],
        )
        assert "axis note" in out, (kind, out)


def test_source_search_unknown_axis_still_refuses(
    runtime_with_store: PrecisRuntime,
) -> None:
    """The gr504808 read contract stands on the sorted path: an axis
    neither registered nor carried by any stored row refuses with the
    recovery hint."""
    out = runtime_with_store.dispatch(
        "search",
        {"kind": "memory", "q": "x", "sort": "recency", "tags": ["NOSUCHAXIS:steel"]},
    )
    assert "[error:BadInput]" in out, out
    assert "unknown closed-prefix axis" in out, out


def test_source_search_status_desugar_on_axisless_kind(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """``status=`` on a kind with no STATUS axis desugars to a
    ``STATUS:open`` tag the kind scope refuses — the unscoped retry
    keeps the pre-change answer (zero rows, not ``BadInput``)."""
    _seed_chunked(store, "memory", "status note", "zorblaxstatus note")
    out = _source_search(
        runtime_with_store,
        kind="memory",
        q="zorblaxstatus",
        sort="recency",
        status="open",
    )
    assert "no matches across memory" in out, out


@pytest.mark.parametrize("route", [{"sort": "recency"}, {"since": "2000-01-01"}])
def test_source_search_exact_namespace_filter(
    runtime_with_store: PrecisRuntime, store: Store, route: dict[str, str]
) -> None:
    token = "zorblaxexact"
    open_rid = _seed_chunked(store, "paper", "literal review", token)
    closed_rid = _seed_chunked(store, "paper", "classified review", token)
    store.add_tag(open_rid, Tag.open("studytype:review"), set_by="agent")
    store.add_tag(closed_rid, Tag.closed("STUDYTYPE", "review"), set_by="agent")

    positive = _source_search(
        runtime_with_store,
        kind="paper",
        q=token,
        tags=["=OPEN:studytype:review"],
        **route,
    )
    assert "literal review" in positive and "classified review" not in positive, (
        positive
    )
    negated = _source_search(
        runtime_with_store,
        kind="paper",
        q=token,
        tags=["!=OPEN:studytype:review"],
        **route,
    )
    assert "classified review" in negated and "literal review" not in negated, negated


@pytest.mark.parametrize("invalid", ["!", "!!done", "two words"])
def test_source_search_refuses_invalid_bare_filter_with_status(
    runtime_with_store: PrecisRuntime, invalid: str
) -> None:
    out = runtime_with_store.dispatch(
        "search",
        {"kind": "todo", "q": "x", "sort": "recency", "status": "*", "tags": [invalid]},
    )
    assert "[error:BadInput]" in out, out


# ── td802978 review: source-mode dedup keeps legacy predicates ────
#
# ``tags=['STATUS:done', 'done']`` on a sorted todo search used to
# require the closed status AND a legacy OPEN/FLAG ``done`` row —
# the rewritten dedup dropped the flag (it restates a given closed
# spelling), letting closed-only rows through. In source mode a flag
# the kind cannot canonicalise stays its own predicate.


def test_source_mode_dedup_keeps_unrewritten_flag() -> None:
    """``STATUS`` is a no-rewrite axis, so ``done`` stays a literal
    OPEN/FLAG predicate beside ``STATUS:done`` — both required."""
    assert Tag.normalize_filter(
        ["STATUS:done", "done"], kind="todo", legacy_source_tags=True
    ) == ["STATUS:done", "done"]
    # A flag the kind *would* rewrite still drops — its ``~``
    # expansion already reaches the closed row, so it is a real
    # restatement.
    assert Tag.normalize_filter(
        ["DREAM:speculative", "speculative"],
        kind="memory",
        legacy_source_tags=True,
    ) == ["DREAM:speculative"]


def test_source_search_preserves_legacy_flag_predicate(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """End to end: a todo carrying only the closed ``STATUS:done``
    stays out — the ``done`` predicate still demands a legacy
    OPEN/FLAG row, exactly the pre-change read."""
    token = "zorblaxbothpred"
    closed_only = _seed_chunked(store, "todo", "closed-only task", f"{token} task")
    store.add_tag(closed_only, Tag.closed("STATUS", "done"), set_by="agent")
    dual = _seed_chunked(store, "todo", "dual-marked task", f"{token} task")
    store.add_tag(dual, Tag.closed("STATUS", "done"), set_by="agent")
    store.add_tag(dual, Tag.open("done"), set_by="agent")

    out = _source_search(
        runtime_with_store,
        kind="todo",
        q=token,
        sort="recency",
        tags=["STATUS:done", "done"],
    )
    assert "dual-marked task" in out, out
    assert "closed-only task" not in out, out


# ── td802978 review: system-set provenance off the write rewrite ──
#
# ``tag(add=['acquire'])`` on a paper used to bounce on the bare-flag
# collision; the rewrite let it reach ``apply_tag_ops`` and stamp
# ``DREAM:acquire`` on an ordinary paper — the acquisition workflow's
# provenance minted by hand. The resolved-namespace guard refuses
# both spellings; ``OPEN:`` writes the open row it names.


def test_paper_tag_refuses_system_dream_on_both_spellings(
    hub: Hub, store: Store
) -> None:
    """The bare flag and the explicit closed spelling both refuse —
    only the ``OPEN:`` sentinel escapes to the open row it names."""
    from precis.handlers.paper import PaperHandler

    handler = PaperHandler(hub=hub)
    rid = _seed_tagged_paper(store, "sysdream", Tag.open("topic:x"))
    for bad in (
        "acquire",
        "consolidated",
        "DREAM:acquire",
        "DREAM:consolidated",
    ):
        with pytest.raises(BadInput, match="system-set"):
            handler.tag(id=rid, add=[bad])

    handler.tag(id=rid, add=["OPEN:acquire"])
    stored = {(t.namespace, t.prefix, t.value) for t in store.tags_for(rid)}
    assert ("open", None, "acquire") in stored
    assert ("closed", "DREAM", "acquire") not in stored


def test_paper_acquire_tags_kwarg_refuses_system_dream(hub: Hub, store: Store) -> None:
    """The stub-mint door's caller ``tags=`` is the same write
    rewrite — ``put(kind='paper', …, tags=['acquire'])`` can't stamp
    the provenance the workflow itself owns."""
    from precis.handlers.paper import PaperHandler

    handler = PaperHandler(hub=hub)
    with pytest.raises(BadInput, match="system-set"):
        handler.acquire(title="a backlog stub", tags=["acquire"])


def test_paper_tag_still_canonicalises_agent_writable(hub: Hub, store: Store) -> None:
    """``speculative`` is agent-writable — the guard only owns the
    system-set values."""
    from precis.handlers.paper import PaperHandler

    handler = PaperHandler(hub=hub)
    rid = _seed_tagged_paper(store, "spec-paper", Tag.open("topic:x"))
    handler.tag(id=rid, add=["speculative"])
    stored = {(t.namespace, t.prefix, t.value) for t in store.tags_for(rid)}
    assert ("closed", "DREAM", "speculative") in stored
