"""Unit tests for the shared ref-mention grammar + resolver.

DB-free: ``resolve_link_targets`` is exercised against a hand-rolled
fake store (duck-typed ``fetch_refs_by_ids`` + ``pool.connection``) so
the write-time autolinker's resolution logic is covered without a live
postgres. The end-to-end "memory create writes links" path is covered
by the DB-backed tests in ``test_memory.py``.
"""

from __future__ import annotations

import re
import types
from typing import Any

import pytest

from precis.utils import handle_registry, mentions

# ---------------------------------------------------------------------------
# extract_handles
# ---------------------------------------------------------------------------


def test_extract_prefixed_bare_paper_and_conv() -> None:
    body = (
        "see memory:6134 and paper:acheson26~12 plus the thread "
        "discord/1490/151/999 — also futrell25 bare."
    )
    handles = mentions.extract_handles(body)
    assert ("memory", "6134", None) in handles
    assert ("paper", "acheson26", "~12") in handles
    assert ("conv", "discord/1490/151/999", None) in handles
    assert ("paper", "futrell25", None) in handles


def test_hyphenated_slug_is_not_a_bare_key_prefix() -> None:
    """gr477964: ``paper:zhang09-bilayer-gap`` must not also yield the bare
    key ``zhang09`` (a real alias of an unrelated paper)."""
    handles = mentions.extract_handles("see paper:zhang09-bilayer-gap and zhang09-foo")
    assert ("paper", "zhang09", None) not in handles
    assert ("paper", "zhang09-bilayer-gap", None) in handles
    # the plain key still resolves, incl. before sentence punctuation
    assert ("paper", "zhang09", None) in mentions.extract_handles("see zhang09.")


def test_extract_dedups_and_strips_hash() -> None:
    # ``memory:#6134`` and ``memory:6134`` collapse; repeats dropped.
    handles = mentions.extract_handles("memory:#6134 memory:6134 memory:6134")
    assert handles == [("memory", "6134", None)]


def test_extract_gates_on_kind_registry() -> None:
    handles = mentions.extract_handles("user:asa tag:open learning:1 email:2 memory:1")
    assert handles == [("tag", "open", None), ("memory", "1", None)]


def test_linkify_kinds_cover_handle_registry() -> None:
    """gr702989: every registered record kind supports legacy mentions."""
    expected = handle_registry.record_kinds() - mentions.LOW_SIGNAL_KINDS
    assert expected <= mentions.LINKIFY_KINDS
    assert not mentions.LINKIFY_KINDS & mentions.LOW_SIGNAL_KINDS
    assert mentions.LINKIFY_KINDS - expected == (
        set(handle_registry.CODELESS_KINDS) - mentions.NO_REFERENCE_KINDS
    )
    assert "calc" not in mentions.LINKIFY_KINDS
    assert "time" not in mentions.LINKIFY_KINDS


def test_linkify_kinds_follow_plugin_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consumers retain a live view when plugin discovery adds kinds."""
    kinds = {"memory": "me"}
    monkeypatch.setattr(handle_registry, "_kind_codes", lambda: kinds)
    assert "sample" not in mentions.LINKIFY_KINDS
    kinds["sample"] = "zz"
    assert "sample" in mentions.LINKIFY_KINDS
    assert "sample" in set(mentions.LINKIFY_KINDS)
    assert len(mentions.LINKIFY_KINDS) == len(set(mentions.LINKIFY_KINDS))
    assert mentions.extract_handles("sample:123") == [("sample", "123", None)]


@pytest.mark.parametrize(
    "kind",
    sorted(mentions.LINKIFY_KINDS - {"python"}),
)
def test_extract_every_linkify_kind(kind: str) -> None:
    assert mentions.extract_handles(f"see {kind}:123~2") == [(kind, "123", "~2")]


def test_extract_python_numeric_mention_is_dead() -> None:
    """gr702978: python's mention grammar is qualname-based
    (``python:<dotted.qualname>``) — the REF_PATTERN pass skips ``python``
    so a numeric/single-segment id no longer extracts; a ``py<N>`` handle
    is not a decimal handle (python is file-backed)."""
    assert mentions.extract_handles("see python:123~2") == []
    assert mentions.extract_handles("see python:pkg.mod.Sym~2") == [
        ("python", "pkg.mod.Sym", None)
    ]


def test_extract_handles_structure() -> None:
    """qu164903 dossier audit, slice A item 2: ``structure`` was
    missing from LINKIFY_KINDS (drifted from ``_REFS_BROWSABLE_KINDS`` in
    ``routes/refs.py``), so a bare ``structure:245406`` mention rendered
    literal instead of resolving."""
    assert "structure" in mentions.LINKIFY_KINDS
    handles = mentions.extract_handles("see structure:245406 for the geometry")
    assert ("structure", "245406", None) in handles


def test_extract_handles_pathway() -> None:
    """``pathway`` is browsable (``/refs/pathway/<id>``) and counts as
    computational evidence in the provenance classifier — it must linkify,
    same drift as ``structure``."""
    assert "pathway" in mentions.LINKIFY_KINDS
    handles = mentions.extract_handles("energetics in pathway:198000")
    assert ("pathway", "198000", None) in handles


def test_extract_part_lcscs_bare_and_prefixed() -> None:
    # Bare uppercase token, the ``part:`` handle form (either case),
    # and repeats — deduped to one C-number each.
    body = "swap C5358484 for part:C2655145, again C5358484 and part:c25804"
    assert set(mentions.extract_part_lcscs(body)) == {
        "C5358484",
        "C2655145",
        "C25804",
    }


def test_extract_part_lcscs_grammar_edges() -> None:
    # A bare lowercase ``c`` is prose (the catalog's casing is the
    # signal); <3 digits is not a C-number; an alphanumeric prefix is
    # not a bare token; a *different* kind prefix does not name a part.
    body = "c1234 C12 XC1234 comp:C9999"
    assert mentions.extract_part_lcscs(body) == []
    # …while ``part:`` does name one even lowercase, and bare uppercase
    # works next to sentence punctuation.
    assert mentions.extract_part_lcscs("part:c25804, plus C1525.") == [
        "C25804",
        "C1525",
    ]


def test_extract_part_lcscs_skips_handle_forms() -> None:
    # ``kind:C…`` of another kind is neither a bare token nor a part
    # handle — the ``:`` lookbehind keeps it out of both passes.
    assert mentions.extract_part_lcscs("see memory:C25804") == []


def test_chunk_to_pos() -> None:
    assert mentions.chunk_to_pos("~12") == 12
    assert mentions.chunk_to_pos("~1..5") is None  # range, not one chunk
    assert mentions.chunk_to_pos("~p3") is None  # pdf page, not a chunk
    assert mentions.chunk_to_pos(None) is None


# ---------------------------------------------------------------------------
# resolve_link_targets — fake store
# ---------------------------------------------------------------------------


class _FakeRef:
    def __init__(
        self,
        ref_id: int,
        retired_at: object = None,
        kind: str = "memory",
        meta: dict[str, Any] | None = None,
    ) -> None:
        self.id = ref_id
        self.retired_at = retired_at
        self.kind = kind
        self.meta = meta or {}


class _FakeStore:
    """Minimal store double: numeric id lookup + cite_key → ref_id, plus the
    patent DOCDB-slug regex path (``patent_slugs`` maps a stored patent
    ``cite_key`` / DOCDB slug → ref_id)."""

    def __init__(
        self,
        refs: dict[int, _FakeRef],
        cite_keys: dict[str, int],
        patent_slugs: dict[str, int] | None = None,
        parts: dict[str, int] | None = None,
    ) -> None:
        self._refs = refs
        self._cite = cite_keys
        # A patent is addressed by its lowercased DOCDB slug (its cite_key).
        self._patent = {k.lower(): v for k, v in (patent_slugs or {}).items()}
        # An already-minted part ref: lcsc C-number -> ref_id. Resolution
        # never mints, so this maps only what a write path already made.
        self._parts = {k.upper(): v for k, v in (parts or {}).items()}
        self.pool = self  # resolve_handle_ref does `store.pool.connection()`

    def part_ref_id(self, lcsc: str) -> int | None:
        # Mirrors the real lookup: live part refs only.
        rid = self._parts.get(str(lcsc).strip().upper())
        ref = self._refs.get(rid) if rid is not None else None
        if ref is None or getattr(ref, "retired_at", None) is not None:
            return None
        return rid

    # -- cite_key lookup path ------------------------------------------
    def connection(self):
        store = self

        class _Ctx:
            def __enter__(self_):
                return store

            def __exit__(self_, *_a):
                return False

        return _Ctx()

    def execute(self, _sql: str, params: tuple):
        ident = params[0]
        # Route on the SQL: the patent path joins ``r.kind = 'patent'`` and
        # POSIX-regex-matches the DOCDB slug; the legacy path is cite_key.
        if "r.kind = 'patent'" in _sql:
            store_rid = None
            for slug in sorted(self._patent):  # deterministic: lowest slug
                rid = self._patent[slug]
                ref = self._refs.get(rid)
                if ref is None or getattr(ref, "retired_at", None) is not None:
                    continue
                if getattr(ref, "kind", None) != "patent":
                    continue
                if re.match(str(ident), slug):
                    store_rid = rid
                    break
        else:
            store_rid = self._cite.get(ident)

        class _Cur:
            def fetchone(self_):
                return (store_rid,) if store_rid is not None else None

        return _Cur()

    # -- universal-handle path -----------------------------------------
    def resolve_handle(self, token: str) -> Any:
        """Duck-typed ``Store.resolve_handle``: a live record row whose
        kind matches the token's code resolves; chunk codes, dead rows
        and kind mismatches return ``None`` (the typo guard)."""
        parsed = handle_registry.parse(handle_registry.normalize(token))
        if parsed is None:
            return None
        kind, is_chunk, pk = parsed
        if is_chunk:
            return None
        ref = self._refs.get(pk)
        if ref is None or ref.retired_at is not None or ref.kind != kind:
            return None
        return types.SimpleNamespace(ref_id=pk, chunk_id=None, chunk_ord=None)

    # -- numeric lookup path -------------------------------------------
    def fetch_refs_by_ids(
        self, ids: list[int], include_deleted: bool = False
    ) -> dict[int, _FakeRef]:
        out: dict[int, _FakeRef] = {}
        for i in ids:
            ref = self._refs.get(i)
            if ref is None:
                continue
            if ref.retired_at is not None and not include_deleted:
                continue
            out[i] = ref
        return out


# ---------------------------------------------------------------------------
# Bare-prose handles at write time (gr702966): a whole-word ``me5`` is the
# same mention as ``[me5]`` — it links at write and warns when dead,
# matching the web autolinker and the retire guard.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["me5", "ME5", "Me5"])
def test_resolve_targets_bare_prose_handle_links(token: str) -> None:
    store = _FakeStore(refs={5: _FakeRef(5)}, cite_keys={})
    targets = mentions.resolve_link_targets(store, f"the fix in {token} worked")
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(5, None)]


def test_resolve_targets_bare_handle_dedupes_with_bracketed() -> None:
    store = _FakeStore(refs={5: _FakeRef(5)}, cite_keys={})
    targets = mentions.resolve_link_targets(store, "[me5] and again me5 bare")
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(5, None)]


def test_resolve_targets_bare_handle_dead_or_mismatched_stays_literal() -> None:
    store = _FakeStore(refs={5: _FakeRef(5)}, cite_keys={})
    # me9 names nothing, td5 claims a todo while 5 is a memory (the typo
    # guard), zz is unregistered, and some5/me5-x are not whole words.
    assert mentions.resolve_link_targets(store, "me9 td5 zz9 some5 me5-x") == []


def test_resolve_targets_bare_handle_honours_exclude() -> None:
    store = _FakeStore(refs={5: _FakeRef(5)}, cite_keys={})
    assert mentions.resolve_link_targets(store, "see me5", exclude_ref_id=5) == []


def test_resolve_targets_pin_targets_stay_provenance() -> None:
    # ``[fi42>pa5]``'s pin list is inside the bracket span — export
    # provenance, not a link-graph mention (gr702966 must not mint it).
    store = _FakeStore(
        refs={42: _FakeRef(42, kind="finding"), 5: _FakeRef(5, kind="paper")},
        cite_keys={},
    )
    targets = mentions.resolve_link_targets(store, "see [fi42>pa5,pc9]")
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(42, None)]


def test_unresolved_mentions_reports_bracketed_and_bare() -> None:
    store = _FakeStore(refs={5: _FakeRef(5)}, cite_keys={})
    out = mentions.unresolved_handle_mentions(store, "see ME5 and [me7] or Me9")
    assert out == [("me7", True), ("me9", False)]


def test_unresolved_mentions_bare_dedupes_and_skips_self() -> None:
    store = _FakeStore(refs={5: _FakeRef(5)}, cite_keys={})
    # me5 resolves (a self-mention is still resolved — never reported);
    # me9 written both bare and bracketed reports once — the bracketed
    # pass runs first, so the bracketed form wins the label.
    out = mentions.unresolved_handle_mentions(
        store, "me9 then me5 and me9 again [me9]", exclude_ref_id=5
    )
    assert out == [("me9", True)]


def test_unresolved_mentions_ignores_non_handle_words() -> None:
    store = _FakeStore(refs={5: _FakeRef(5)}, cite_keys={})
    assert mentions.unresolved_handle_mentions(store, "zz9 py3 some5 me5-x") == []


def test_resolve_targets_numeric_slug_and_chunk() -> None:
    store = _FakeStore(
        refs={6134: _FakeRef(6134), 7: _FakeRef(7, kind="paper")},
        cite_keys={"acheson26": 7},
    )
    targets = mentions.resolve_link_targets(store, "memory:6134 and paper:acheson26~3")
    pairs = {(t.dst_ref_id, t.dst_pos) for t in targets}
    assert pairs == {(6134, None), (7, 3)}


def test_prefixed_mentions_require_matching_kind() -> None:
    store = _FakeStore(refs={7: _FakeRef(7, kind="paper")}, cite_keys={"acheson26": 7})
    assert mentions.resolve_link_targets(store, "tag:7 memory:acheson26") == []


def test_prefixed_mention_follows_converted_from_kind() -> None:
    # A ref converted paper -> datasheet keeps its ref_id and gains a
    # ``converted_from_kind='paper'`` stamp; a ``paper:<id>`` /
    # ``paper:<slug>`` mention written before the convert still resolves
    # (the redirect ``resolve_handle`` / ``resolve_handle_tokens`` already
    # honour, gr515477) instead of dropping the edge silently.
    store = _FakeStore(
        refs={
            9: _FakeRef(9, kind="datasheet", meta={"converted_from_kind": "paper"}),
        },
        cite_keys={"convd9": 9},
    )
    targets = mentions.resolve_link_targets(store, "see paper:9 and paper:convd9")
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(9, None)]


def test_prefixed_mention_kind_mismatch_without_redirect() -> None:
    # The converted stamp admits only the OLD kind: the same ref under
    # another prefix still fails the kind check.
    store = _FakeStore(
        refs={
            9: _FakeRef(9, kind="datasheet", meta={"converted_from_kind": "paper"}),
        },
        cite_keys={"convd9": 9},
    )
    assert mentions.resolve_link_targets(store, "memory:9 and todo:convd9") == []


def test_resolve_targets_agentlog_handle() -> None:
    """agentlog is on LINKIFY_KINDS so a dream memory can cite its tick's
    provenance node (``agentlog:<id>``) and auto-link back to it."""
    store = _FakeStore(refs={171286: _FakeRef(171286, kind="agentlog")}, cite_keys={})
    targets = mentions.resolve_link_targets(store, "I notice … (agentlog:171286)")
    assert {(t.dst_ref_id, t.dst_pos) for t in targets} == {(171286, None)}


def test_resolve_skips_missing_deleted_and_self() -> None:
    store = _FakeStore(
        refs={
            6134: _FakeRef(6134),
            50: _FakeRef(50, retired_at="2026-01-01"),  # soft-deleted
        },
        cite_keys={},
    )
    # 9999 missing, 50 deleted, 6134 == exclude → all dropped.
    targets = mentions.resolve_link_targets(
        store,
        "memory:6134 memory:9999 memory:50",
        exclude_ref_id=6134,
    )
    assert targets == []


def test_resolve_dedups_repeated_target() -> None:
    store = _FakeStore(refs={6134: _FakeRef(6134)}, cite_keys={})
    targets = mentions.resolve_link_targets(store, "memory:6134 memory:6134")
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(6134, None)]


# ---------------------------------------------------------------------------
# Part C-number autolinking (gr520243): bare ``C<n>`` / ``part:C<n>`` →
# the already-minted part ref. Resolution never mints — a write path
# mints first, so an unminted C-number stays literal.
# ---------------------------------------------------------------------------


def test_resolve_targets_c_number_to_minted_part_ref() -> None:
    store = _FakeStore(
        refs={88: _FakeRef(88, kind="part")},
        cite_keys={},
        parts={"C25804": 88},
    )
    targets = mentions.resolve_link_targets(store, "see C25804 and part:C25804")
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(88, None)]


def test_resolve_targets_unminted_c_number_stays_literal() -> None:
    store = _FakeStore(refs={}, cite_keys={})
    assert mentions.resolve_link_targets(store, "see C25804") == []


def test_resolve_targets_c_number_honours_exclude_and_retired() -> None:
    store = _FakeStore(
        refs={
            88: _FakeRef(88, kind="part"),
            89: _FakeRef(89, kind="part", retired_at="2026-01-01"),
        },
        cite_keys={},
        parts={"C25804": 88, "C1525": 89},
    )
    # exclude_ref_id drops the self-link; a retired part ref resolves
    # to nothing — ``part_ref_id`` returns live refs only.
    targets = mentions.resolve_link_targets(store, "C25804 C1525", exclude_ref_id=88)
    assert targets == []


# ---------------------------------------------------------------------------
# Patent public-number autolinking (gripe #48807)
# ---------------------------------------------------------------------------


def test_bracketed_patent_pubnum_links_case_insensitively() -> None:
    # Memory cites the public number lower-cased; the stored DOCDB slug is
    # matched case-insensitively.
    store = _FakeStore(
        refs={70: _FakeRef(70, kind="patent")},
        cite_keys={},
        patent_slugs={"us9927397b1": 70},
    )
    targets = mentions.resolve_link_targets(store, "see [US9927397B1] for the method")
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(70, None)]


def test_bracketed_pubnum_without_kind_code_matches_slug() -> None:
    # A citation writes the bare number (no kind code); the stored slug
    # carries the grant suffix. ``[US2943737]`` → ``us2943737a``.
    store = _FakeStore(
        refs={71: _FakeRef(71, kind="patent")},
        cite_keys={},
        patent_slugs={"us2943737a": 71},
    )
    targets = mentions.resolve_link_targets(store, "as in [US2943737], the oil…")
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(71, None)]


def test_bracketed_pubnum_dedups_across_case() -> None:
    store = _FakeStore(
        refs={70: _FakeRef(70, kind="patent")},
        cite_keys={},
        patent_slugs={"us9927397b1": 70},
    )
    # Two mentions in different case resolve to the same patent → one edge.
    targets = mentions.resolve_link_targets(
        store, "[us9927397b1] and again [US9927397B1]"
    )
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(70, None)]


def test_unknown_bracketed_pubnum_stays_literal() -> None:
    # No patent row → no link (the over-fire gate). Prose like [US0000]
    # must not spuriously link.
    store = _FakeStore(refs={}, cite_keys={}, patent_slugs={})
    assert mentions.resolve_link_targets(store, "the [US0000] filing") == []


def test_bracketed_pubnum_on_non_patent_kind_is_dropped() -> None:
    # A same-shaped slug belonging to another kind must not masquerade
    # as a patent link (the SQL join filters r.kind = 'patent').
    store = _FakeStore(
        refs={70: _FakeRef(70, kind="finding")},
        cite_keys={},
        patent_slugs={"us9927397b1": 70},
    )
    assert mentions.resolve_link_targets(store, "[us9927397b1]") == []


def test_unbracketed_pubnum_never_links() -> None:
    # Only the bracketed form is a link intent; bare prose stays literal
    # even when the patent exists (avoids over-firing on `US1234` text).
    store = _FakeStore(
        refs={70: _FakeRef(70, kind="patent")},
        cite_keys={},
        patent_slugs={"us9927397b1": 70},
    )
    assert mentions.resolve_link_targets(store, "US9927397B1 was granted") == []


# ---------------------------------------------------------------------------
# BARE_BRACKET_REF_PATTERN — authorial pin (Taproot slice A2, Phase 2):
# `[fi<id>>pa5,pc9]` (replace) / `[fi<id>+pa5]` (supplement). Additive
# optional group — `bare` is captured byte-identically with or without a
# pin, so every existing consumer that reads only `m.group("bare")` is
# unaffected by a pin's presence.
# ---------------------------------------------------------------------------


def test_strip_page_anchor_links_keeps_bracketed_label() -> None:
    # Marker's inert PDF page-anchor citation → plain bracketed citation.
    assert (
        mentions.strip_page_anchor_links("our previous Letter [11](#page-5-0).")
        == "our previous Letter [11]."
    )
    # Single-number anchor form (#page-N) too.
    assert mentions.strip_page_anchor_links("see [3](#page-2)") == "see [3]"


def test_strip_page_anchor_links_normalises_inner_whitespace() -> None:
    # A blank line Marker's block-merge fused inside the bracket span must be
    # collapsed — else the claim-page paragraph splitter shreds it into a
    # stray <p>11</p>.
    assert (
        mentions.strip_page_anchor_links("Letter [\n\n11\n\n](#page-5-0). Next")
        == "Letter [11]. Next"
    )


def test_strip_page_anchor_links_drops_empty_anchor() -> None:
    assert mentions.strip_page_anchor_links("x [](#page-5-0) y") == "x  y"


def test_strip_page_anchor_links_leaves_real_external_links() -> None:
    # Scoped to the #page-N-M href shape — a legitimate external link survives.
    src = "see [Nature](https://doi.org/10.1/abc) for more"
    assert mentions.strip_page_anchor_links(src) == src


def test_strip_page_anchor_links_is_idempotent() -> None:
    once = mentions.strip_page_anchor_links("Letter [11](#page-5-0).")
    assert mentions.strip_page_anchor_links(once) == once


def test_bare_bracket_pattern_no_pin_unchanged() -> None:
    m = mentions.BARE_BRACKET_REF_PATTERN.fullmatch("[fi42]")
    assert m is not None
    assert m.group("bare") == "fi42"
    assert m.group("pin") is None


def test_bare_bracket_pattern_replace_pin() -> None:
    m = mentions.BARE_BRACKET_REF_PATTERN.fullmatch("[fi42>pa5,pc9]")
    assert m is not None
    assert m.group("bare") == "fi42"
    assert m.group("pin") == ">pa5,pc9"


def test_bare_bracket_pattern_supplement_pin() -> None:
    m = mentions.BARE_BRACKET_REF_PATTERN.fullmatch("[fi42+pa5]")
    assert m is not None
    assert m.group("bare") == "fi42"
    assert m.group("pin") == "+pa5"


def test_bare_bracket_pattern_non_finding_handles_have_no_pin() -> None:
    for token in ("[me5]", "[pc10]", "[dc41]"):
        m = mentions.BARE_BRACKET_REF_PATTERN.fullmatch(token)
        assert m is not None, token
        assert m.group("bare") == token[1:-1]
        assert m.group("pin") is None


def test_bare_bracket_pattern_nav_selectors() -> None:
    """A ``~<ord>`` / ``~p<page>`` / ``~<lo>..<hi>`` selector on a record
    handle parses (``[pr592588~124]`` — gr593143); a table selector still
    parses too; junk selectors never attach."""
    for token, sel in (
        ("[pr592588~124]", "~124"),
        ("[dr7~p4]", "~p4"),
        ("[md9~1..3]", "~1..3"),
        ("[pc10~r2k7]", "~r2k7"),
        ("[pc10~r2k7.k5f9]", "~r2k7.k5f9"),
    ):
        m = mentions.BARE_BRACKET_REF_PATTERN.fullmatch(token)
        assert m is not None, token
        assert m.group("sel") == sel
        assert m.group("bare") == token[1 : token.index("~")]
    for bad in ("[pr592588~x9]", "[pr592588~1a]", "[pr592588~]"):
        assert mentions.BARE_BRACKET_REF_PATTERN.fullmatch(bad) is None, bad


def test_bare_bracket_pattern_sigil_forms_never_carry_a_pin() -> None:
    # The `[¶§][^\[\]]+` alternative is greedy and consumes to the closing
    # `]`, so a pin group can never attach to a sigil form — pins are
    # finding-only. `[§foo~1]` still parses exactly as before.
    m = mentions.BARE_BRACKET_REF_PATTERN.fullmatch("[§foo~1]")
    assert m is not None
    assert m.group("bare") == "§foo~1"
    assert m.group("pin") is None


def test_parse_pin_suffix() -> None:
    assert mentions.parse_pin_suffix(None) == (None, [])
    assert mentions.parse_pin_suffix(">pa5,pc9") == (">", ["pa5", "pc9"])
    assert mentions.parse_pin_suffix("+pa5") == ("+", ["pa5"])


def test_autolink_invariance_pin_ignored_for_link_targets(store: Any) -> None:
    """A pin is a draft-export directive, not a link-graph edge — a pinned
    finding handle must materialise the SAME autolink target as the bare
    handle (:func:`resolve_link_targets`, which reads only `bare`), never a
    broken/missing one."""
    from precis.utils import handle_registry

    ref = store.insert_ref(kind="finding", slug=None, title="t", meta={})
    handle = handle_registry.format_handle("finding", ref.id)

    plain = mentions.resolve_link_targets(store, f"see [{handle}]")
    pinned = mentions.resolve_link_targets(store, f"see [{handle}>pa5]")

    assert [(t.dst_ref_id, t.dst_pos) for t in plain] == [(ref.id, None)]
    assert [(t.dst_ref_id, t.dst_pos) for t in pinned] == [(ref.id, None)]


def test_resolve_prefixed_mention_on_converted_ref_db(store: Any) -> None:
    """Review td775756: the slug path's SQL kind clause must also admit a
    ref stamped ``converted_from_kind`` — ``paper:<slug>`` naming a ref
    flipped paper -> datasheet still materialises the edge."""
    ref = store.insert_ref(
        kind="datasheet",
        slug="convd2026",
        title="t",
        meta={"converted_from_kind": "paper"},
    )

    assert mentions.resolve_handle_ref(store, str(ref.id), kind="paper").id == ref.id
    assert mentions.resolve_handle_ref(store, "convd2026", kind="paper").id == ref.id
    # Its real kind resolves too; an unrelated prefix does not.
    assert mentions.resolve_handle_ref(store, "convd2026", kind="datasheet") is not None
    assert mentions.resolve_handle_ref(store, "convd2026", kind="memory") is None

    targets = mentions.resolve_link_targets(
        store, f"see paper:{ref.id} and paper:convd2026"
    )
    assert [(t.dst_ref_id, t.dst_pos) for t in targets] == [(ref.id, None)]


# ---------------------------------------------------------------------------
# Bare-handle autolinking (gripe 553317): ``gr553317`` as a whole word in
# prose — extraction (:func:`bare_handle_tokens`) and the one-query batch
# resolver (:func:`resolve_handle_tokens`) the web reader hands the
# linkifier. DB-free: a duck-typed pool models the UNION query.
# ---------------------------------------------------------------------------


def test_bare_handle_tokens_whole_words_only() -> None:
    body = (
        "see gr553317 and dc5824472, plus me5 — not x/gr12, foo-gr55, "
        "gr123-x, some5, or kind:gr12"
    )
    assert mentions.bare_handle_tokens(body) == ["gr553317", "dc5824472", "me5"]


def test_bare_handle_tokens_dedupes_and_keeps_order() -> None:
    assert mentions.bare_handle_tokens("gr1 me5 gr1 dc2 me5") == [
        "gr1",
        "me5",
        "dc2",
    ]


def test_bare_handle_tokens_table_selector_id_is_not_split_off() -> None:
    # ``gr12`` after ``~`` is a row/column selector id, not a mention.
    assert mentions.bare_handle_tokens("dc12~gr12") == ["dc12"]


class _HandleBatchStore:
    """Duck-typed ``store.pool.connection().execute`` double for
    :func:`resolve_handle_tokens`'s single UNION query. ``refs`` maps
    ``pk -> (kind, converted_from_kind, retired)``; ``chunks`` maps
    ``chunk_id -> (owning_kind, converted_from_kind)`` (a chunk's liveness
    rides its owning ref, which this double always keeps live — retire
    cases go through ``refs``). ``calls`` counts round-trips so a test
    can pin the one-query contract."""

    def __init__(
        self,
        refs: dict[int, tuple[str, str | None, bool]],
        chunks: dict[int, tuple[str, str | None]],
    ) -> None:
        self._refs = refs
        self._chunks = chunks
        self.pool = self
        self.calls = 0

    def connection(self):
        store = self

        class _Ctx:
            def __enter__(self_):
                return store

            def __exit__(self_, *_a):
                return False

        return _Ctx()

    def execute(self, _sql: str, params: tuple):
        self.calls += 1
        rec_ids, chk_ids = params
        rows = []
        for pk in rec_ids:
            row = self._refs.get(pk)
            if row is None:
                continue
            kind, conv, retired = row
            if retired:
                continue
            rows.append((False, pk, kind, conv))
        for cid in chk_ids:
            crow = self._chunks.get(cid)
            if crow is None:
                continue
            ckind, cconv = crow
            rows.append((True, cid, ckind, cconv))

        class _Cur:
            def fetchall(self_):
                return rows

        return _Cur()


def test_resolve_handle_tokens_one_query_for_many_handles() -> None:
    """N handles in one render — ONE resolution query, not N (the batch
    contract gripe 553317 asks for)."""
    store = _HandleBatchStore(
        refs={553317: ("gripe", None, False), 5: ("memory", None, False)},
        chunks={5824472: ("draft", None)},
    )
    out = mentions.resolve_handle_tokens(
        store, ["gr553317", "dc5824472", "me5", "gr553317", "dc5824472", "me5"]
    )
    assert store.calls == 1
    assert out == {
        "gr553317": ("gripe", False, 553317),
        "dc5824472": ("draft", True, 5824472),
        "me5": ("memory", False, 5),
    }


def test_resolve_handle_tokens_kind_mismatch_drops() -> None:
    # ``td5`` claims a todo, but ref 5 is a memory — the decoded kind must
    # match the row's (``Store.resolve_handle``'s typo guard).
    store = _HandleBatchStore(refs={5: ("memory", None, False)}, chunks={})
    assert mentions.resolve_handle_tokens(store, ["td5"]) == {}


def test_resolve_handle_tokens_missing_and_retired_drop() -> None:
    store = _HandleBatchStore(
        refs={7: ("gripe", None, True)},
        chunks={},
    )
    # 7 retired, 99 absent — neither resolves.
    assert mentions.resolve_handle_tokens(store, ["gr7", "gr99"]) == {}


def test_resolve_handle_tokens_converted_kind_reports_row_kind() -> None:
    # ``pa7`` on a ref converted paper -> datasheet resolves under its NEW
    # kind (the ``converted_from_kind`` redirect) — the map carries the
    # row's kind so ``<Kind> <id>`` shows what it is now.
    store = _HandleBatchStore(
        refs={7: ("datasheet", "paper", False)},
        chunks={},
    )
    assert mentions.resolve_handle_tokens(store, ["pa7"]) == {
        "pa7": ("datasheet", False, 7)
    }


def test_resolve_handle_tokens_malformed_tokens_cost_no_query() -> None:
    # ``zz`` isn't a registered code and ``hi`` has no digits — nothing
    # well-formed means the resolver never touches the pool.
    store = _HandleBatchStore(refs={}, chunks={})
    assert mentions.resolve_handle_tokens(store, ["zz99", "hi", "x" * 9]) == {}
    assert store.calls == 0


def test_resolve_handle_tokens_empty_costs_no_query() -> None:
    store = _HandleBatchStore(refs={}, chunks={})
    assert mentions.resolve_handle_tokens(store, []) == {}
    assert store.calls == 0
