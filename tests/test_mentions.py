"""Examples of stored handles, including numeric, bracketed and plugin references."""

from __future__ import annotations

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


def test_extract_handles_for_an_optional_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kinds = dict(handle_registry._kind_codes())
    kinds.pop("pathway", None)
    monkeypatch.setattr(handle_registry, "_kind_codes", lambda: kinds)
    text = "energetics in pathway:198000"
    assert mentions.extract_handles(text) == []
    kinds["pathway"] = "zz"
    assert mentions.extract_handles(text) == [("pathway", "198000", None)]


class _FakeStore:
    """One live memory for the reference reader."""

    def resolve_handle(self, token: str) -> Any:
        if handle_registry.normalize(token) == "me5":
            return types.SimpleNamespace(ref_id=5, chunk_id=None, chunk_ord=None)
        return None


def test_unresolved_mentions_reports_bracketed_and_bare() -> None:
    store = _FakeStore()
    out = mentions.unresolved_handle_mentions(store, "see ME5 and [me7] or Me9")
    assert out == [("me7", True), ("me9", False)]


def test_unresolved_mentions_bare_dedupes_and_skips_self() -> None:
    store = _FakeStore()
    # me5 resolves (a self-mention is still resolved — never reported);
    # me9 written both bare and bracketed reports once — the bracketed
    # pass runs first, so the bracketed form wins the label.
    out = mentions.unresolved_handle_mentions(
        store, "me9 then me5 and me9 again [me9]", exclude_ref_id=5
    )
    assert out == [("me9", True)]


def test_unresolved_mentions_ignores_non_handle_words() -> None:
    store = _FakeStore()
    assert mentions.unresolved_handle_mentions(store, "zz9 py3 some5 me5-x") == []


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
