"""Tests for SkillHandler — markdown docs served from data/skills/.

The skills are real package data (`src/precis/data/skills/*.md`), so
these tests assert against the actual files shipped with the package.
That's intentional: they double as a packaging smoke test.

Split into per-concern files (gr515135):

- tests/test_skill_search.py — terms, gap-cut, verbatim, axis filters
- tests/test_skill_toc.py — toc listing, categories, tag/kind filters
- tests/test_skill_rank.py — title boost, family roots, content tokens
- tests/test_skill_semantic.py — semantic rows, chunk-id round-trips
- tests/test_skill_corpus.py — corpus, personas, includes, overview
- tests/test_skill_graph.py — graph footers, wikilinks
- tests/test_skill_gates.py — loadability, requires, availability gates
- tests/test_skill_state.py — rev freshness, status, breadcrumbs, fleet
- tests/test_skill_index_graph.py — precis.skill_index.graph builder
  tests (pre-existing file, kept under a module-qualified name — the
  split took test_skill_graph.py for the handler's graph surface)
- tests/_skill_corpus.py — shared synthetic-corpus installer
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from precis.config import PrecisConfig
from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers.skill import (
    _SKILL_SLUG_ALIASES,
    SkillHandler,
    _get_skill_graph,
    _list_skills,
)
from precis.mcpd.verbcall import render_verb
from precis.runtime.core import PrecisRuntime
from tests._skill_corpus import _install_corpus


@pytest.fixture
def skill() -> SkillHandler:
    """SkillHandler doesn't need a store; an empty hub is enough."""
    return SkillHandler(hub=Hub())


# ── single fetch ──────────────────────────────────────────────────────


def test_get_existing_skill(skill: SkillHandler) -> None:
    out = skill.get(id="precis-overview")
    # The first H1 should match the canonical skill name.
    assert "precis-overview" in out.body or "Precis" in out.body
    assert len(out.body) > 100  # not empty


def test_full_view_serves_complete_body_past_rev_stub(skill: SkillHandler) -> None:
    """gr680237: the repeated full-view guess must reach the existing body door."""
    complete = skill.get(id="precis-overview", full=True).body
    rev = complete.rstrip().splitlines()[-1].removeprefix("skill rev ")
    out = skill.get(id="precis-overview", view="full", have=rev)
    note, body = out.body.split("\n", 1)
    assert note.startswith("interpreted: view='full' read as full=True")
    assert "extent='verbatim'" in note
    assert body == complete


def test_full_view_is_inert_on_section_selection(skill: SkillHandler) -> None:
    """gr680237 review (td706444): ``full`` cannot change a ``~N``
    section serve, so the alias is dropped silently — the read is
    byte-identical to the plain section read with no ``interpreted:``
    banner claiming a full body that was not served."""
    out = skill.get(id="precis-overview~0", view="full")
    assert out.body == skill.get(id="precis-overview~0").body
    assert not out.body.startswith("interpreted:")


def test_full_view_is_inert_on_toc(skill: SkillHandler) -> None:
    """The alias is likewise dropped on ``slug/toc`` — the TOC read is
    unchanged and carries no false full-read banner."""
    out = skill.get(id="precis-overview/toc", view="full")
    assert out.body == skill.get(id="precis-overview/toc").body
    assert not out.body.startswith("interpreted:")


def test_full_view_is_inert_on_index(skill: SkillHandler) -> None:
    """A no-id index read drops ``view=`` like any other view."""
    out = skill.get(view="full")
    assert out.body == skill.get().body
    assert not out.body.startswith("interpreted:")


def test_unrelated_skill_view_still_refuses(skill: SkillHandler) -> None:
    with pytest.raises(BadInput, match="unknown skill view 'build'") as caught:
        skill.get(id="precis-overview", view="build")
    assert caught.value.options


def test_get_bare_kind_aliases_to_help_skill(skill: SkillHandler) -> None:
    out = skill.get(id="memory")
    assert "(aliased from 'memory' → precis-memory-help)" in out.body
    assert len(out.body) > 100


def test_get_bare_verb_aliases_to_help_skill(skill: SkillHandler) -> None:
    out = skill.get(id="search")
    assert "(aliased from 'search' → precis-search-help)" in out.body


def test_get_unknown_id_without_help_alias_still_not_found(
    skill: SkillHandler,
) -> None:
    with pytest.raises(NotFound):
        skill.get(id="zz-no-such-skill")


# ── registered served aliases (_SKILL_SLUG_ALIASES, gr524267) ──────────


@pytest.fixture
def guide_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.handlers.skill import _SKILL_ALIASES_INLINE

    monkeypatch.setitem(_SKILL_SLUG_ALIASES, "probe-guide", "precis-link-help")
    monkeypatch.setitem(_SKILL_ALIASES_INLINE, "precis-link-help", ("probe-guide",))


@pytest.mark.usefixtures("guide_alias")
def test_get_registered_alias_serves_canonical_skill(
    skill: SkillHandler,
) -> None:
    out = skill.get(id="probe-guide")
    assert "(aliased from 'probe-guide' → precis-link-help)" in out.body
    assert "Link two visible records" in out.body


@pytest.mark.usefixtures("guide_alias")
def test_registered_alias_resolves_toc_and_chunk_selectors(
    skill: SkillHandler,
) -> None:
    """Unlike the bare-kind one-hop, a registered alias carries the
    selectors too — ``/toc`` and ``~N`` land on the canonical skill's
    handles."""
    out = skill.get(id="probe-guide/toc")
    assert "precis-link-help" in out.body
    out = skill.get(id="probe-guide~0")
    assert "precis-link-help~0" in out.body


@pytest.mark.usefixtures("guide_alias")
def test_registered_alias_find_in_ref(skill: SkillHandler) -> None:
    """``get(id=<alias>, q=…)`` scans the canonical skill's body."""
    out = skill.get(id="probe-guide", q="existing")
    assert "existing" in out.body


def test_verbatim_skill_query_finds_passages() -> None:
    hub = Hub()
    SkillHandler(hub=hub)._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    payload = {"kind": "skill", "id": "precis-link-help", "q": "existing"}

    body, is_error = runtime.dispatch_with_status(
        "get", {**payload, "extent": "verbatim", "__extras__": {"context": 0}}
    )

    assert is_error is False
    assert "# find 'existing' in precis-link-help" in body
    assert "How do I link existing records?" in body


@pytest.mark.usefixtures("guide_alias")
def test_registered_alias_is_noted_on_the_canonical_row(
    skill: SkillHandler,
) -> None:
    """The canonical row carries its registered alias."""
    out = skill.get(id="/")
    assert "precis-link-help (alias: probe-guide)" in out.body


def test_get_skill_body_sets_result_budget_hint(skill: SkillHandler) -> None:
    """A whole-skill-body ``get`` names its targeted TOC and section reads."""
    out = skill.get(id="precis-overview")
    assert out.result_budget_hint is not None
    assert "precis-overview/toc" in out.result_budget_hint
    assert "precis-overview~N" in out.result_budget_hint


def test_get_skill_toc_omits_result_budget_hint(skill: SkillHandler) -> None:
    """The ``/toc`` view is already the targeted-access affordance."""
    out = skill.get(id="precis-overview/toc")
    assert out.result_budget_hint is None


def test_get_skill_chunk_omits_result_budget_hint(skill: SkillHandler) -> None:
    out = skill.get(id="precis-overview~0")
    assert out.result_budget_hint is None


_SIBLING_SLUG = "probe-help"
#: Section ~1 names only the backticked sibling handle ``probe-help~2``.
_SIBLING_SKILL = (
    "---\nflavor: reference\n---\n"
    "# Probe\nintro\n"
    "## One\nsee `probe-help~2` for the details.\n"
    "## Two\nthe details.\n"
)


def test_skill_chunk_next_lifts_a_referenced_section(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr626104: a lone ``~N`` serve has no "below" — a sibling-section
    handle the chunk names rides the ``Next:`` trailer as a direct call,
    and the prose names it too. A synthetic skill, so the pair doesn't
    depend on how a shipped skill is sectioned or worded (gr735136)."""
    _install_corpus(monkeypatch, {_SIBLING_SLUG: _SIBLING_SKILL})
    out = skill.get(id=f"{_SIBLING_SLUG}~1")
    assert f"`{_SIBLING_SLUG}~2`" in out.body
    assert f"{render_verb('get', 'skill', id=f'{_SIBLING_SLUG}~2')}" in out.body


def test_skill_chunk_next_skips_handles_inside_the_served_range(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A range serve already includes a self-referenced chunk — the
    trailer doesn't re-advertise it."""
    _install_corpus(monkeypatch, {_SIBLING_SLUG: _SIBLING_SKILL})
    out = skill.get(id=f"{_SIBLING_SLUG}~1..2")
    # positive half: the served range carries the mention itself …
    assert f"`{_SIBLING_SLUG}~2`" in out.body
    # … and the Next trailer doesn't re-advertise the handle it already holds
    assert f"{render_verb('get', 'skill', id=f'{_SIBLING_SLUG}~2')}" not in out.body


def test_skill_result_budget_hint_recovers_oversize_read(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The full-body serve (``full=true`` — the default read of a big
    skill is its index, gr568475, which never needs fitting) names its
    targeted TOC/section reads, and the hint rides a fitted truncation
    as the recovery."""
    from precis._result_budget import fit_result_body
    from tests._skill_corpus import _md

    _install_corpus(
        monkeypatch,
        {"probe-long": _md(body="## Section\n" + "long paragraph\n" * 8000)},
    )
    out = skill.get(id="probe-long", full=True)
    fitted = fit_result_body(
        out.body,
        verb="get",
        kind="skill",
        context_limited=True,
        targeted_hint=out.result_budget_hint,
        read="single",
    )
    assert out.result_budget_hint is not None
    assert out.result_budget_hint in fitted
    assert "… truncated: showing" in fitted


def test_factory_guide_documents_one_source_and_review(skill: SkillHandler) -> None:
    body = skill.get(id="precis-factory-submit-help", full=True).body
    assert "precis flow start" in body and '"path":"todo/put"' in body
    assert "one open todo" in body and "independent review" in body
    assert "factory:build" not in body


@pytest.mark.parametrize("slug", ["precis-paper-help", "precis-plan-help"])
def test_removed_guide_is_absent_from_catalogue(skill: SkillHandler, slug: str) -> None:
    with pytest.raises(NotFound):
        skill.get(id=slug)
    assert slug not in skill.get().body


def test_get_missing_raises_with_options(skill: SkillHandler) -> None:
    # A near-miss slug gets difflib suggestions naming the right skill.
    with pytest.raises(NotFound) as excinfo:
        skill.get(id="precis-overvieww")
    err = excinfo.value
    assert err.options is not None
    assert any("precis-overview" in s for s in err.options)
    # A genuinely unknown slug gets the search redirect, not the old
    # every-skill options dump.
    with pytest.raises(NotFound) as excinfo:
        skill.get(id="nonexistent-skill")
    err = excinfo.value
    hints = err.next if isinstance(err.next, list) else [err.next or ""]
    assert any('search {"t": "skill"' in h for h in hints)


def test_missing_skill_notfound_names_deploy_gap(skill: SkillHandler) -> None:
    """gr514411 — a slug merged on main but not yet deployed raised a
    bare NotFound with no hint that the running build simply pre-dates
    it. The error now names the deploy gap and points at the
    ``precis-status`` build report so the agent can check."""
    with pytest.raises(NotFound) as excinfo:
        skill.get(id="nonexistent-skill")
    hints = excinfo.value.next
    hints = hints if isinstance(hints, list) else [hints or ""]
    assert any("not yet deployed" in h for h in hints)
    assert any("precis-status" in h for h in hints)
    # The find-in-ref path (q= on a concrete slug) carries the same hint.
    with pytest.raises(NotFound) as excinfo:
        skill.get(id="nonexistent-skill", q="anything")
    hints = excinfo.value.next
    hints = hints if isinstance(hints, list) else [hints or ""]
    assert any("not yet deployed" in h for h in hints)


def _next_hints(err: BadInput | NotFound) -> list[str]:
    nxt = err.next
    return nxt if isinstance(nxt, list) else [nxt or ""]


def test_repo_dev_skill_notfound_names_the_file(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr563570 — a ``.claude/skills/<name>/SKILL.md`` name is a repo-dev
    skill, not a product skill, so a NotFound for one names the file
    ahead of the search/deploy hints. gr657064: the pin originally used
    ``bug``, which the agent-local-skills migration now serves as a real
    skill; a stand-in name keeps the hint contract exercised."""
    monkeypatch.setattr(
        SkillHandler,
        "_repo_dev_skill_names",
        lambda self: frozenset({"fake-dev-skill"}),
    )
    with pytest.raises(NotFound) as excinfo:
        skill.get(id="fake-dev-skill")
    hints = _next_hints(excinfo.value)
    assert any(
        "repo-dev skill" in h and ".claude/skills/fake-dev-skill/SKILL.md" in h
        for h in hints
    )
    assert any('search {"t": "skill"' in h for h in hints)
    assert any("not yet deployed" in h for h in hints)
    # The selector views land on the same refusal.
    for sid in ("fake-dev-skill/toc", "fake-dev-skill~0"):
        with pytest.raises(NotFound) as excinfo:
            skill.get(id=sid)
        hints = _next_hints(excinfo.value)
        assert any(".claude/skills/fake-dev-skill/SKILL.md" in h for h in hints), sid
    # find-in-ref too.
    with pytest.raises(NotFound) as excinfo:
        skill.get(id="fake-dev-skill", q="anything")
    hints = _next_hints(excinfo.value)
    assert any(".claude/skills/fake-dev-skill/SKILL.md" in h for h in hints)


def test_repo_dev_skills_guard_covers_checkout_dirs() -> None:
    """A local-only guide must have a checkout hint even when absent from the host."""
    from precis.handlers._python_worktrees import WorktreeRegistry

    root = Path(__file__).resolve().parents[1]
    dirs = {
        p.name
        for p in (root / ".claude" / "skills").iterdir()
        if p.is_dir() and (p / "SKILL.md").is_file()
    }
    steering = set(_get_skill_graph().by_tag("governs:factory"))
    served = set(_list_skills())
    skill = SkillHandler(hub=Hub(), worktrees=WorktreeRegistry("wt", root))
    assert dirs | steering <= skill._repo_dev_skill_names()
    for name in dirs - served:
        assert f".claude/skills/{name}/SKILL.md" in (
            skill._repo_dev_skill_next(name) or ""
        )


def test_non_repo_dev_slug_gets_no_file_hint(skill: SkillHandler) -> None:
    """An ordinary unknown slug keeps the plain catalogue hints."""
    with pytest.raises(NotFound) as excinfo:
        skill.get(id="nonexistent-skill")
    hints = _next_hints(excinfo.value)
    assert not any("repo-dev skill" in h for h in hints)


def test_invalid_slug_raises(skill: SkillHandler) -> None:
    # The id parser is the first gate (regex-tight); the slug
    # validator the second. Both routes produce BadInput — that's
    # what the test pins. Phase B 2026-05-31: added the address
    # parser, so the specific error text shifted but the
    # error class stays the same.
    with pytest.raises(BadInput):
        skill.get(id="UPPERCASE")
    with pytest.raises(BadInput):
        skill.get(id="path/traversal")


# ── index view ────────────────────────────────────────────────────────


def test_bare_get_lists_skills(skill: SkillHandler) -> None:
    out = skill.get()
    assert "skill" in out.body.lower()
    assert "precis-overview" in out.body
    # The index trailer is now an explicit "Suggested starting
    # commands" section (round-2 picky reviewer flagged the old
    # generic "Next:" wording as ambiguous between recipe shortcuts
    # and new skills). Pin the new heading so a future rename
    # surfaces here.
    assert "Suggested starting commands" in out.body


def test_path_view_also_lists(skill: SkillHandler) -> None:
    out = skill.get(id="/index")
    assert "precis-overview" in out.body


def test_get_rejects_literal_args_dict(skill: SkillHandler) -> None:
    """gr514727: dispatch flattens ``args={'k': v}`` into kwargs before
    the handler runs, so a literal ``args=`` passed at handler level
    lands in ``**_kw`` and silently does nothing. Refuse it and name the
    kwarg spelling a handler-level test should use instead."""
    with pytest.raises(BadInput, match="args="):
        skill.get(id="toc", args={"family": "se"})


# ── batch get (``id=[...]``, gr665340) ───────────────────────────────


def test_get_batch_renders_one_block_per_id(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported call: a list of ``slug~N`` ids used to be
    ``str()``-ed into one unparseable slug; now each element gets its
    own read. Whole blocks page under the explicit-read cap
    (``batch_view_page_cap``, gr676312) — the unread tail is named as
    the ``next:`` call's id list. The cap sits far above these three
    blocks, so the test pins it down to exercise the page."""
    import precis.handlers._numeric_ref as numeric_ref_mod

    monkeypatch.setattr(numeric_ref_mod, "batch_view_page_cap", lambda *a: 250)
    out = skill.get(
        id=[
            "precis-memory-help~1",
            "precis-memory-help~2",
            "precis-memory-help~3",
        ]
    )
    assert out.body.startswith("# 3 skill ids (batch)")
    assert "precis-memory-help~1" in out.body
    # paged tail names the re-issue call with the unread ids
    assert '"id": ["precis-memory-help~2"' in out.body


def test_get_batch_miss_is_one_line_block_not_call_error(
    skill: SkillHandler,
) -> None:
    out = skill.get(id=["zz-no-such-skill", "precis-memory-help~1"])
    assert "zz-no-such-skill  not found" in out.body
    # the live id still renders
    assert "Write a memory that will be found later" in out.body


def test_get_batch_dedupes(skill: SkillHandler) -> None:
    out = skill.get(id=["precis-memory-help~1", "precis-memory-help~1"])
    assert out.body.startswith("# 1 skill ids (batch)")


def test_get_batch_empty_list_refuses(skill: SkillHandler) -> None:
    with pytest.raises(BadInput, match=r"id=\[\] is empty"):
        skill.get(id=[])


def test_get_batch_over_cap_refuses_with_split_next(
    skill: SkillHandler,
) -> None:
    ids: list[str | int] = ["precis-toc"] * 51
    with pytest.raises(BadInput, match="at most 50") as excinfo:
        skill.get(id=ids)
    assert '"id": ["precis-toc"' in str(excinfo.value.next)


def test_get_batch_non_id_element_refuses(skill: SkillHandler) -> None:
    # a JSON bridge can hand any element shape — validation is runtime
    bad: list[Any] = ["precis-toc", {"not": "an id"}]
    with pytest.raises(BadInput, match=r"id\[1\] must be a skill id"):
        skill.get(id=bad)


def test_get_batch_view_maps_per_id(skill: SkillHandler) -> None:
    out = skill.get(id=["precis-memory-help~1", "precis-memory-help~2"], view="toc")
    assert "view='toc'" in out.body
    assert "precis-memory-help~1..1" in out.body
    assert "precis-memory-help~2..2" in out.body


def test_get_batch_find_maps_q_per_element(skill: SkillHandler) -> None:
    """The dispatcher routes a get's ``q`` to ``find_in_ref`` before
    ``get``, so ``get(kind='skill', id=[...], q='…')`` arrives at
    ``find_in_ref`` as a list — the batch find is what must run."""
    out = skill.find_in_ref(id=["precis-memory-help", "precis-toc"], q="skill")
    assert out.body.startswith("# 2 skill ids (batch, q='skill')")
    assert "precis-memory-help" in out.body


# ── search scope=/view= (gr573037) ──────────────────────────────────


def test_search_scope_routes_to_find_in_ref(skill: SkillHandler) -> None:
    """gr573037: the slim search schema advertises ``scope=`` on every
    kind, and callers used it to mean "search inside that one skill" —
    20 of 32 refused calls carried it. It now routes to find-in-ref
    (``get(id='<slug>', q=…)``) instead of dying at the kwargs gate."""
    out = skill.search(q="executor", scope="precis-job-help")
    assert "# find 'executor' in precis-job-help" in out.body
    assert "match" in out.body


def test_search_scope_reordered_terms_hit(skill: SkillHandler) -> None:
    """An out-of-order phrase can still land on the matching heading."""
    out = skill.search(q="progress add note", scope="precis-todo-help")
    assert "term-wise" in out.body
    assert "How do I add a progress note?" in out.body


def test_search_scope_needs_q(skill: SkillHandler) -> None:
    with pytest.raises(BadInput, match="needs q="):
        skill.search(scope="precis-job-help")


def test_search_scope_unknown_slug_notfound(skill: SkillHandler) -> None:
    """A dead slug keeps find_in_ref's own refusal, with the catalogue
    hints — same as ``get(id=<slug>, q=…)``."""
    with pytest.raises(NotFound) as excinfo:
        skill.search(q="anything", scope="nonexistent-skill")
    assert any('search {"t": "skill"' in h for h in _next_hints(excinfo.value))


def test_search_view_index_folds_to_default(skill: SkillHandler) -> None:
    """``view='index'`` spells the default listing (the memory
    convention): q-less it is the catalogue, with q it is the hits —
    the second most common refused shape on the gripe (11 calls)."""
    assert skill.search(view="index").body == skill.get().body
    out = skill.search(q="kind", view="index")
    assert "skill match" in out.body


def test_search_view_refused_with_working_call(skill: SkillHandler) -> None:
    """Other ``view=`` values name get() reads — refused with the
    working call, the python handler's gr567275 convention."""
    with pytest.raises(BadInput) as excinfo:
        skill.search(q="kind", view="toc")
    hints = _next_hints(excinfo.value)
    assert any('get {"path": "skill/get"' in h for h in hints)
    assert any('"scope": ' in h for h in hints)


def test_search_scope_through_dispatch(
    runtime_with_store: PrecisRuntime,
) -> None:
    """The gripe's actual failure was the strictness gate rejecting
    ``scope=`` before the handler ran — pin the full dispatch path."""
    body, is_error = runtime_with_store.dispatch_with_status(
        "search",
        {"kind": "skill", "q": "executor", "scope": "precis-job-help"},
    )
    assert is_error is False
    assert "# find 'executor' in precis-job-help" in body


def test_search_tags_list_through_dispatch(
    runtime_with_store: PrecisRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tag filter should show each available Factory guide."""
    from precis.dispatch import boot

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,alert,seal")
    runtime = PrecisRuntime(
        config=PrecisConfig(), hub=boot(store=runtime_with_store.store)
    )
    expected = set(_get_skill_graph().by_tag("governs:factory"))
    assert "precis-factory-submit-help" in expected, (expected, _list_skills()[:4])
    body, is_error = runtime.dispatch_with_status(
        "search",
        {"kind": "skill", "tags": ["governs:factory"]},
    )
    assert is_error is False
    assert "Filtered by" in body
    assert all(slug in body for slug in expected), (expected, body[:565])
    assert "precis-memory-help" not in body
