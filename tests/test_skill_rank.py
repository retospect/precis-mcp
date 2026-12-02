"""SkillHandler ranking — title boost, family-root pins and content tokens (split out of test_skill.py, gr515135)."""

from __future__ import annotations

import pytest

from precis.dispatch import Hub
from precis.handlers.skill import SkillHandler
from tests._skill_corpus import _install_corpus, _md


@pytest.fixture
def skill() -> SkillHandler:
    """SkillHandler doesn't need a store; an empty hub is enough."""
    return SkillHandler(hub=Hub())


# ── tokenized matcher: word-overlap title boost (discoverability audit) ──
#
# Regression tests for the 2026-07 skill-search discoverability audit.
# The old lexical leg + title boost required the *entire* query to appear
# as one contiguous substring of the body / of title+H1, so punctuated or
# reordered natural-language queries surfaced nothing even when the
# obviously-correct skill existed. These run on the no-embedder ``skill``
# fixture, so they exercise exactly the lexical + title-boost legs that
# were changed (the semantic leg is absent and contributes nothing).


def _ranked_slugs(body: str) -> list[str]:
    """Slugs of the TOON data rows, in rendered (score) order."""
    out: list[str] = []
    for ln in body.splitlines():
        if "\t" not in ln or ln.startswith("{"):
            continue
        head = ln.split("\t", 1)[0].strip()
        if head.startswith("precis-") or "-" in head:
            out.append(head)
    return out


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("add remove tags refs", {"precis-tags", "precis-tag-help"}),
        ("typed links between refs", {"precis-link-help"}),
    ],
)
def test_tool_description_lookup_ranks_relevant_skill(
    skill: SkillHandler, query: str, expected: set[str]
) -> None:
    top = _ranked_slugs(skill.search(q=query).body)[:3]
    assert expected.intersection(top), top


def _pinned_slugs(body: str) -> list[str]:
    """Slugs whose row is a title pin, in rendered order.

    gr520283 replaced the literal ``title match`` label with a section
    handle: a pinned row shows ``~0``/``~N`` (``title match`` remains
    only when no chunk overlaps any query token). The ``skill`` fixture
    has no embedder, so no semantic ``~N`` rows can appear, and lexical
    rows read ``N word matches`` / ``N substring hits`` — a ``~`` or
    ``title match`` section here can only be a pin.
    """
    out: list[str] = []
    for ln in body.splitlines():
        if "\t" not in ln or ln.startswith("{"):
            continue
        head, _, rest = ln.partition("\t")
        section = rest.split("\t", 1)[0].strip()
        if section.startswith("~") or "title match" in section:
            out.append(head.strip())
    return out


def test_title_boost_matches_word_overlap_not_contiguous_phrase(
    skill: SkillHandler,
) -> None:
    """A query whose words overlap a skill's title/headers surfaces it,
    even though it never appears as one contiguous substring.

    Both queries returned *zero / absent* under the old atomic-substring
    matcher: `precis-toolpath-help`'s title reads "canonical call
    sequences per scenario" (the word "toolpath" lives only in the slug),
    and `precis-cite-paper-help`'s relevant text is in H2 headers
    ("## How do I cite a paper?") the old boost never looked at.
    """
    top = _ranked_slugs(skill.search(q="toolpath canonical call sequences").body)[:3]
    assert "precis-toolpath-help" in top, top

    top = _ranked_slugs(skill.search(q="how to cite a paper, add a citation").body)[:3]
    assert "precis-cite-paper-help" in top, top


def test_title_boost_requires_identity_match_not_mere_mention(
    skill: SkillHandler,
) -> None:
    """The boost pins the skill the query *names*, not every skill that
    mentions the words in some section — so "cite a paper" surfaces the
    citing skills, and a single common word doesn't promote the whole
    catalogue.
    """
    top5 = _ranked_slugs(skill.search(q="cite a paper").body)[:5]
    assert "precis-cite-paper-help" in top5, top5
    # A lone common word must not title-boost (would pin half the corpus);
    # it still returns lexical hits without crashing.
    out = skill.search(q="citation")
    assert "skill match" in out.body or "no skills mention" in out.body


def test_single_word_query_pins_named_skill(skill: SkillHandler) -> None:
    """A one-word query that names a skill's subject still pins it via the
    identity path (parity with the old single-word title substring boost).
    """
    assert "precis-memory-help" in _ranked_slugs(skill.search(q="memory").body)[:3]
    top3 = _ranked_slugs(skill.search(q="gripe").body)[:3]
    assert any("gripe" in s for s in top3), top3


def test_search_ranking_independent_of_corpus_order(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr569532: ``_load_skills_map`` walks the package dir in filesystem
    order — sorted under the gate's ``git archive`` extract, arbitrary
    under the bind-mounted dev container. Score ties (every title pin
    carries the same flat boost) must not inherit that order, or the same
    query ranks differently per environment."""
    import precis.handlers.skill as skill_mod
    import precis.utils.skill_common as skill_common
    from precis.handlers.skill import _load_skills_map

    corpus = _load_skills_map()

    def _ranked(files: dict[str, str]) -> list[str]:
        monkeypatch.setattr(skill_common, "_SKILLS_MAP_CACHE", files)
        monkeypatch.setattr(skill_mod, "_SKILL_GRAPH_CACHE", None)
        return _ranked_slugs(skill.search(q="memory").body)

    forward = _ranked(dict(sorted(corpus.items())))
    backward = _ranked(dict(sorted(corpus.items(), reverse=True)))
    assert forward == backward
    assert "precis-memory-help" in forward[:3]


# ── DF-aware rare-identity-token bypass (gr259665, narrowed gr575142) ──
#
# The 70%-coverage bar starves a long, multi-topic query even when one of
# its words names a skill unambiguously (catalogue document frequency ==
# 1) — a rare identity token bypasses the bar; a common one (DF > 1)
# still needs it. Real-corpus note: the gripe's original repro query
# ("taproot help merge repoint demote claim") was diagnosed against
# ``precis-taproot-help`` as the expected top hit, but post the taproot
# skill split (a08ba404) "merge"/"repoint" are ``precis-taproot-mint-
# help``'s territory (DF(identity)['merge'] == 1, naming that skill, not
# ``precis-taproot-help`` — none of ``precis-taproot-help``'s own matched
# identity tokens {taproot, claim, help} have DF == 1: taproot names 3
# sibling skills, help names 100+).
#
# gr575142 then demoted the bypass on long queries: a lone rare word in
# a >``_RARE_PIN_MAX_QTOKENS``-token query no longer scores
# ``_TITLE_MATCH_SCORE`` — the row still enters but ranks as plain word
# overlap. For the repro query that means the family-root word "taproot"
# pins ``precis-taproot-help`` to the top and
# ``precis-taproot-hub-edit-help`` follows on its own word matches —
# matching the *original* diagnosis after all.


def test_title_boost_df1_token_bypasses_coverage_bar_for_taproot_family(
    skill: SkillHandler,
) -> None:
    """gr259665's repro query must still surface both taproot-family
    skills in the top rows. Under gr575142's narrowing the family-root
    word "taproot" pins ``precis-taproot-help`` at rank 1 — the rare
    "merge" (identity-DF == 1 for ``precis-taproot-hub-edit-help``)
    admits that skill but no longer hard-pins it above the honest hits
    on a 6-token query."""
    ranked = _ranked_slugs(
        skill.search(q="taproot help merge repoint demote claim").body
    )
    assert ranked, "expected at least one ranked hit"
    assert ranked[0] == "precis-taproot-help", ranked[:5]
    assert "precis-taproot-hub-edit-help" in ranked[:5], ranked[:5]


def test_title_boost_df1_bypass_demotes_below_strong_hit_on_long_query(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr575142: past ``_RARE_PIN_MAX_QTOKENS`` content tokens a lone
    DF==1 identity word still bypasses the coverage bar — its skill
    stays in the menu — but the row scores as plain word overlap, so a
    strong section hit outranks it. At ≤4 tokens the same rare word
    keeps the full ``_TITLE_MATCH_SCORE`` pin, leading even a 0.8
    semantic hit."""
    from precis.skill_index import SearchHit

    monkeypatch.setattr(
        skill,
        "_semantic_hits",
        lambda q, *, page_size, query_vec=None: [
            SearchHit(
                slug="precis-memory-help",
                chunk_idx=0,
                heading="sec",
                score=0.8,
                snippet="snip",
                variant="heading_only",
            )
        ],
    )
    # The review's repro query: "merge" used to hard-pin
    # precis-taproot-hub-edit-help at rank 1 while precis-memory-help
    # — the skill the caller opened — sat at rank 5.
    q = "consolidate overlapping memories supersede merge"
    ranked = _ranked_slugs(skill.search(q=q).body)
    assert ranked[0] == "precis-memory-help", ranked[:5]
    # The bypass still admitted the rare word's skill — demoted, not
    # dropped (an explicit page_size shows every row, gap cut aside).
    assert "precis-taproot-hub-edit-help" in _ranked_slugs(
        skill.search(q=q, page_size=10).body
    )
    # Same rare word on a ≤4-token query: the full pin still beats the
    # stubbed 0.8 semantic hit — the measured ~85%-correct regime.
    ranked = _ranked_slugs(skill.search(q="merge banana kiwi grape").body)
    assert ranked[0] == "precis-taproot-hub-edit-help", ranked[:3]


def test_title_boost_df1_token_pins_taproot_help_on_its_own_identity(
    skill: SkillHandler,
) -> None:
    """A query whose ONLY on-topic word is a genuinely DF==1 identity
    token for ``precis-taproot-help`` itself ("many", from its H1 "one
    claim, many papers, one citable hub" — unique to this skill) still
    pins it, even padded with enough unrelated words to push coverage
    to 33% — well under the 70% bar."""
    ranked = _ranked_slugs(
        skill.search(q="many detailed technical notes about taproot workflows").body
    )
    assert ranked, "expected at least one ranked hit"
    assert ranked[0] == "precis-taproot-help", ranked[:5]


def test_title_boost_ubiquitous_token_alone_does_not_bypass_coverage_bar(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A multi-word query whose only identity overlap is a ubiquitous
    word ("help" — a slug token on every ``*-help`` skill) must NOT get
    title-boosted just because the word is present; it's exactly the
    "documented limitation guard" the 70% bar exists to keep.

    Controlled corpus: "help" is the ONLY token any skill's identity
    shares with the query, and every slug carries it (DF > 1 — neither
    rare nor single-word), so no pin path can legitimately fire. On the
    real catalogue a wrongly admitted pin could pass undetected — the
    gap cut can hide it, or a lexical hit can rank above it (gr830685);
    asserting on the first row only caught a leading pin. An explicit
    ``page_size`` bypasses the cut, so any pin — full-strength or
    demoted (gr575142) — renders and fails the ``== []`` check."""
    _install_corpus(
        monkeypatch,
        {
            "precis-aaa-help": _md(body="documentation manual guide here"),
            "precis-bbb-help": _md(body="zzz unrelated body"),
            "precis-ccc-help": _md(body="zzz unrelated body"),
        },
    )
    out = skill.search(
        q="help documentation manual guide extra words here", page_size=10
    )
    assert _pinned_slugs(out.body) == [], out.body


# ── boundary pins for the DF-aware bypass cluster (gr333204) ───────────
#
# The three tests below each isolate one edge of
# ``if not single and not rare_identity_hit and (len(matched) < 2 or
# coverage < 0.7): continue`` that the tests above exercise only in
# combination with other true/false legs, so a mutant on one leg can
# still pass because a different leg already forces the same outcome.


def test_title_boost_df_exactly_one_bypasses_but_df_two_does_not(
    skill: SkillHandler,
) -> None:
    """``rare_identity_hit`` must fire on catalogue identity-DF ==
    *exactly* 1, not "not 1" or "exactly 2" — a mutant on either the
    ``==`` or the ``1`` would make a DF==2 word bypass identically to a
    genuine DF==1 word. "merge" is DF==1 (only
    ``precis-taproot-hub-edit-help``'s title carries it); "anki" is
    DF==2 (``precis-anki-help`` and ``precis-cloze`` both do). Both
    queries pad the same way to well under the 70% coverage bar and
    below the 2-word-match floor, so only the DF==1 bypass can explain
    a difference in outcome.

    The DF premises are asserted first: this test used to use "bounded"
    (DF==1 on ``precis-search-help``) until ``soul-structure`` put the
    word in its title and made it DF==2 — a catalogue edit, not a
    search regression, so the premise check names that cause.
    """
    from precis.handlers import skill as skill_mod

    idents = {s: skill_mod._skill_title_tokens(s)[0] for s in skill_mod._list_skills()}
    for word, want in (("merge", 1), ("anki", 2)):
        owners = sorted(s for s, ident in idents.items() if word in ident)
        assert len(owners) == want, (
            f"{word!r} must be identity-DF=={want}, now {owners}: pick another "
            "filler/rare word, the catalogue moved under this test"
        )

    out = skill.search(q="merge banana orange grape mango kiwi")
    assert _pinned_slugs(out.body) == ["precis-taproot-hub-edit-help"], out.body

    out = skill.search(q="anki banana orange grape mango kiwi")
    assert _pinned_slugs(out.body) == [], out.body


def test_title_boost_single_word_query_bypasses_bar_for_a_common_identity_word(
    skill: SkillHandler,
) -> None:
    """The single-word exemption (``not single`` short-circuits the
    whole bar) must hold even when the query word is *not* a rare
    (DF==1) identity token — "anki" is DF==2, so this can't pass by
    accident via the rare-identity bypass; only the single-word
    exemption explains the boost. Distinct from
    ``test_single_word_query_pins_named_skill``, which only checks the
    slug ranks somewhere and would still pass off a bare lexical hit if
    the boost never fired.
    """
    out = skill.search(q="anki")
    assert set(_pinned_slugs(out.body)) == {
        "precis-cloze",
        "precis-anki-help",
    }, out.body


def test_title_boost_two_word_match_at_full_coverage_beats_one_word_match(
    skill: SkillHandler,
) -> None:
    """``len(matched) < 2`` is the exact floor: two matched words at
    full coverage clears the OR (both legs false) and boosts; one
    matched word at reduced coverage trips ``matched < 2`` and is
    blocked. Both queries share the same identity tokens ("anki",
    "cloze" — both DF > 1, so the rare-identity bypass can't explain
    a difference) and the same padding shape, isolating the matched-
    count boundary from the coverage leg.
    """
    out = skill.search(q="anki cloze")
    assert set(_pinned_slugs(out.body)) == {
        "precis-cloze",
        "precis-anki-help",
    }, out.body

    out = skill.search(q="anki extra banana")
    assert _pinned_slugs(out.body) == [], out.body


# ── hyphenated compounds + family-root pin (skill-search audit 2026-10) ──
#
# The third skill-search review found two under-ranking shapes: a
# hyphenated compound tokenised into generic parts ("child-failed-parked"
# → child/failed/parked, so the skill literally documenting the term lost
# to skills mentioning the parts), and a family-root word ("cad") shared
# by sibling slugs so the DF==1 relief couldn't fire and the root skill
# sank below a pile of section-word matches. The matcher now indexes the
# unsplit compound alongside its parts (weighted above them in the
# lexical leg and the title boost) and pins ``precis-<word>-help`` /
# ``precis-<word>`` when a query token is a ≥2-member slug family's root
# word.


def test_content_tokens_emit_compound_and_parts() -> None:
    """A hyphenated run yields the unsplit compound AND its parts (each
    part under the usual ≥3-char/stopword rules)."""
    from precis.handlers.skill import _content_tokens

    tokens = set(_content_tokens("why is my todo child-failed-parked today"))
    assert "child-failed-parked" in tokens
    assert {"child", "failed", "parked"} <= tokens
    # A compound survives whole even when one part would be dropped
    # (stopword or too short) — it is its own token.
    tokens = set(_content_tokens("pass-dead"))
    assert "pass-dead" in tokens and {"pass", "dead"} <= tokens


def test_family_root_slugs_only_pins_canonical_roots() -> None:
    """``_family_root_slugs`` requires ≥2 members and a canonical root
    slug — a group without ``precis-<word>-help``/``precis-<word>``
    (e.g. claim-adversary + claim-fidelity-help) pins nothing."""
    from precis.handlers.skill import _family_root_slugs, _list_skills

    roots = _family_root_slugs(_list_skills())
    assert roots["cad"] == "precis-cad-help"
    assert roots["job"] == "precis-job-help"  # the compute split's family
    assert roots["mermaid"] == "precis-mermaid-help"  # -help beats the bare slug
    for word in ("anki", "help", "claim", "review", "doi"):
        assert word not in roots, (word, roots.get(word))

    # Synthetic shapes: -help preferred, bare precis-<word> next, a
    # group with no canonical root unpinned, one member is no family.
    slugs = [
        "precis-foo-help",
        "precis-foo-build",
        "precis-bar",
        "precis-bar-x",
        "precis-baz-one",
        "precis-baz-two",
        "precis-solo-help",
        "patent-abstract",
        "patent-claim",
    ]
    roots = _family_root_slugs(slugs)
    assert roots["foo"] == "precis-foo-help"
    assert roots["bar"] == "precis-bar"
    assert "baz" not in roots  # no canonical root slug
    assert "solo" not in roots  # one member — not a family
    assert "patent" not in roots  # only precis-* slugs form families


def test_search_hyphenated_compound_finds_owning_skill(
    skill: SkillHandler,
) -> None:
    """Audit acceptance: ``search(q='child-failed-parked')`` puts
    precis-job-help in the top 2 — the skill that literally documents
    the compound, not skills matching its generic parts."""
    ranked = _ranked_slugs(skill.search(q="child-failed-parked").body)
    assert "precis-job-help" in ranked[:2], ranked[:5]


def test_search_family_root_word_pins_root_skill(skill: SkillHandler) -> None:
    """Audit acceptance: ``cad`` heads the precis-cad-* family, so the
    root skill pins top-2 even though the word is shared by sibling
    slugs (DF>1 — unreachable by the gr259665 bypass)."""
    ranked = _ranked_slugs(
        skill.search(
            q="cad units mm primitives shell hollow frame lattice pattern"
        ).body
    )
    assert "precis-cad-help" in ranked[:2], ranked[:5]


def test_family_root_pin_is_the_root_only_never_siblings(
    skill: SkillHandler,
) -> None:
    """Padding a family-root word to kill coverage still pins the root
    — and pins NOTHING for a sibling slug or a one-member stem."""
    body = skill.search(q="cad banana orange grape mango kiwi").body
    assert _pinned_slugs(body) == ["precis-cad-help"], _pinned_slugs(body)

    out = skill.search(q="anki banana orange grape mango kiwi")
    assert _pinned_slugs(out.body) == [], out.body


# ── snake_case identifiers + slug-named queries (gr575145) ──────────
#
# The 2026-11-06 skill-search review found two matcher gaps: a snake_case
# identifier tokenised into generic parts (``served_sha`` →
# ``served``/``sha``, so the skill literally documenting the identifier
# carried no discriminating weight — ~18% of fleet queries), and a query
# token that *is* a served slug or alias never putting that skill on the
# menu (``precis-status served_sha`` showed precis-status-help while the
# caller opened ``precis-status`` — a synthesised slug no hit stream can
# ever surface).


def test_content_tokens_emit_snake_case_and_parts() -> None:
    """A snake_case run yields the unsplit identifier AND its parts (each
    part under the usual ≥3-char/stopword rules) — the same
    replication-over-cleverness shape hyphenated compounds already had."""
    from precis.handlers.skill import _content_tokens

    tokens = set(_content_tokens("survey_extract job params run_token"))
    assert "survey_extract" in tokens
    assert {"survey", "extract", "run", "token", "run_token"} <= tokens
    # The unsplit form survives whole even when a part would drop
    # (<3 chars) — it is its own token.
    tokens = set(_content_tokens("run_id"))
    assert "run_id" in tokens and "run" in tokens and "id" not in tokens


def test_search_snake_case_identifier_finds_owning_skill(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr575145 repro: a query of snake_case identifiers ranks the skill
    that literally documents them above one matching only the generic
    parts — the alphabetical-tiebreak shape proves the unsplit token did
    the ranking (``precis-zzz-help`` would lose a parts-only tie)."""
    _install_corpus(
        monkeypatch,
        {
            "precis-aaa-help": _md(body="the served sha and run token values"),
            "precis-zzz-help": _md(body="pass served_sha and run_token to the job"),
        },
    )
    ranked = _ranked_slugs(skill.search(q="served_sha run_token").body)
    assert ranked and ranked[0] == "precis-zzz-help", ranked[:5]


def test_search_slug_token_pins_named_skill_first(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A query token that IS a file-backed slug pins that skill first —
    even when another skill carries the same slug in prose (a parts-only
    word match) and the named skill matches nothing else."""
    _install_corpus(
        monkeypatch,
        {
            "precis-aaa-help": _md(body="precis-zzz-help is documented elsewhere"),
            "precis-zzz-help": _md(body="unrelated body text"),
        },
    )
    ranked = _ranked_slugs(skill.search(q="precis-zzz-help banana").body)
    assert ranked and ranked[0] == "precis-zzz-help", ranked[:5]


def test_search_synth_slug_token_pins_synth_skill_first(
    skill: SkillHandler,
) -> None:
    """gr575145 acceptance: ``precis-status`` is synthesised — no file
    body — so lexical and semantic search can never surface it; the
    caller who typed the slug still gets it first."""
    ranked = _ranked_slugs(skill.search(q="precis-status served_sha").body)
    assert ranked and ranked[0] == "precis-status", ranked[:5]


def test_search_served_alias_token_pins_canonical_slug(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A query token that is a *served alias* (:data:`_SKILL_SLUG_ALIASES`)
    pins its canonical slug — same rule as a verbatim slug."""
    import precis.handlers.skill as skill_mod

    _install_corpus(
        monkeypatch,
        {
            "precis-aaa-help": _md(body="precis-zzz-help shows up in prose"),
            "precis-zzz-help": _md(body="canonical body"),
        },
    )
    monkeypatch.setitem(
        skill_mod._SKILL_SLUG_ALIASES, "precis-eee-help", "precis-zzz-help"
    )
    ranked = _ranked_slugs(skill.search(q="precis-eee-help banana").body)
    assert ranked and ranked[0] == "precis-zzz-help", ranked[:5]


def test_search_synth_alias_token_pins_canonical_slug(skill: SkillHandler) -> None:
    """``toc`` — the :data:`_SYNTH_ALIASES` short form — pins the
    canonical ``precis-toc``, not the alias spelling."""
    ranked = _ranked_slugs(skill.search(q="toc").body)
    assert ranked and ranked[0] == "precis-toc", ranked[:5]


def test_slugs_named_in_query_resolves_each_slug_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slug pin's candidate set: hyphenated file slugs verbatim,
    synth slugs and synth aliases, served aliases resolved to canonical
    — and nothing else. A bare word that happens to be a one-word file
    slug (``components``) does NOT qualify: only slug-shaped tokens do,
    so a common word can't hard-pin off a mid-query mention."""
    import precis.handlers.skill as skill_mod
    from precis.handlers.skill import _slugs_named_in_query

    monkeypatch.setitem(
        skill_mod._SKILL_SLUG_ALIASES, "precis-eee-help", "precis-zzz-help"
    )
    slug_set = {"precis-aaa-help", "precis-zzz-help", "components"}
    out = _slugs_named_in_query(
        {
            "precis-aaa-help",  # verbatim file slug
            "precis-status",  # synthesised skill (no file body)
            "toc",  # synth alias → precis-toc
            "precis-eee-help",  # served alias → canonical precis-zzz-help
            "components",  # one-word file slug — not slug-shaped
            "banana",  # ordinary word
        },
        slug_set,
    )
    assert sorted(out) == [
        "precis-aaa-help",
        "precis-status",
        "precis-toc",
        "precis-zzz-help",
    ]
