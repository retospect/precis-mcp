"""The translator core (C5): case file, skill corpus, idempotence.

Holds old-form call text on purpose (it is the translator's input), so it is on
the call-form ratchet's exclusion list.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest

from precis.mcpd.calls import parse, render
from precis.mcpd.translate import (
    DETECTOR,
    Untranslatable,
    find_old_calls,
    translate,
    translate_detail,
    translate_prefix,
    translate_text,
)
from precis.mcpd.verbcall import render_verb
from tests._skill_roots import skill_files

CASES = json.loads(
    (Path(__file__).parent / "data" / "mcpd_translate_cases.json").read_text(
        encoding="utf-8"
    )
)

#: every reason code ``Untranslatable.reason`` / ``Site.reason`` can carry
REASON_CODES = {
    "unbalanced",
    "unparseable",
    "empty-call",
    "positional",
    "star-args",
    "nonjson",
    "args-not-dict",
    "args-nonjson",
    "collision",
    "reserved-key",
    "no-kind",
    "id-not-handle",
    "id-mixed-kinds",
    "kind-placeholder",
    "kind-not-str",
    "kind-invalid",
    "multi-kind-nonsearch",
    "fstring-expr",
    "backtick-in-inline",
    "comment-in-call",
    "not-a-call",
    "nested-call",
    "pipe-in-table",
}
#: reason codes the case file does not reach through ``translate`` /
#: ``translate_text``, with the test that does
_COVERED_ELSEWHERE = {
    "positional",  # test_positional_arguments
    "backtick-in-inline",  # test_backtick_in_inline_is_refused
    "star-args",  # test_positional_arguments
}
RULES = {f"R{n}" for n in range(1, 15)}


def _ids(kind: str) -> list[str]:
    return [c["id"] for c in CASES if c["kind"] == kind]


def _of(kind: str) -> list[dict]:
    return [c for c in CASES if c["kind"] == kind]


def _code(reason: str) -> str:
    return reason.split(":", 1)[0]


def _case_reason_matches(got: str, want: str) -> bool:
    return got == want or (":" not in want and _code(got) == want)


@pytest.mark.parametrize("case", _of("translate"), ids=_ids("translate"))
def test_translate_case(case: dict) -> None:
    if "reason" in case:
        with pytest.raises(Untranslatable) as info:
            translate(case["old"])
        assert _case_reason_matches(info.value.reason, case["reason"]), (
            info.value.reason
        )
    else:
        assert translate(case["old"]) == case["new"]


@pytest.mark.parametrize("case", _of("text"), ids=_ids("text"))
def test_text_case(case: dict) -> None:
    res = translate_text(case["old"], ctx=case["ctx"])
    assert res.text == case["new"]
    if "n" in case:
        assert res.n_replaced == case["n"]
    assert [_code(s.reason) for s in res.sites] == case["sites"]
    for flag in case.get("flags", []):
        assert res.flags[flag] >= 1
    # a second pass changes nothing (idempotence)
    again = translate_text(res.text, ctx=case["ctx"])
    if not case["sites"]:
        assert again.n_replaced == 0
        assert again.text == res.text


@pytest.mark.parametrize("case", _of("prefix"), ids=_ids("prefix"))
def test_prefix_case(case: dict) -> None:
    assert translate_prefix(case["old"]) == case["new"]


@pytest.mark.parametrize("case", _of("render_verb"), ids=_ids("render_verb"))
def test_render_verb_case(case: dict) -> None:
    assert render_verb(case["verb"], case["arg_kind"], **case["params"]) == case["new"]


def test_case_file_covers_every_rule_and_reason() -> None:
    rules = {c["rule"] for c in CASES}
    assert rules >= RULES, sorted(RULES - rules)
    seen: set[str] = set()
    for c in CASES:
        if "reason" in c:
            seen.add(_code(c["reason"]))
        seen.update(c.get("sites", []))
    missing = REASON_CODES - seen - _COVERED_ELSEWHERE
    assert not missing, sorted(missing)
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids)), "duplicate case ids"


def test_positional_arguments() -> None:
    # a positional argument parses (the detector needs ``name=`` first), then
    # ``positional`` / ``star-args`` refuse it
    with pytest.raises(Untranslatable) as info:
        translate("get(kind='memory', id='x', *rest)")
    assert info.value.code == "star-args"
    res = translate_text("get(id='me1', ...)\nget(..., id='me1')")
    assert res.n_replaced == 1
    assert [_code(s.reason) for s in res.sites] == ["positional"]


def test_backtick_in_inline_is_refused() -> None:
    res = translate_text("see ``get(kind='memory', q='a`b')`` now")
    assert res.n_replaced == 0
    assert [s.reason for s in res.sites] == ["backtick-in-inline"]


def test_reason_codes_are_in_the_documented_set() -> None:
    for c in CASES:
        if "reason" in c:
            assert _code(c["reason"]) in REASON_CODES
        for s in c.get("sites", []):
            assert s in REASON_CODES


def test_every_translation_is_a_call_the_renderer_reads_back() -> None:
    for case in _of("translate"):
        if "new" not in case:
            continue
        tool, path, params = parse(case["new"])
        assert render(tool, path, **params) == case["new"], case["id"]


def test_translate_detail_reports_flags() -> None:
    done = translate_detail("get(kind='se', args={'path': '/x'}, id=<id>)")
    assert "rename:file_path" in done.flags
    assert "placeholder" in done.flags


def test_translate_ctx_is_checked() -> None:
    with pytest.raises(ValueError):
        translate_text("get(kind='x', id='y')", ctx="html")


def test_pyfconst_refuses_an_fstring_sentinel() -> None:
    res = translate_text("get(kind='todo', id=__FV0__)", ctx="pyfconst")
    assert res.n_replaced == 0
    assert res.sites[0].reason == "fstring-expr"


def test_find_old_calls_spans() -> None:
    text = "a get(kind='x', id='y') b put(kind='z'  c"
    spans = find_old_calls(text)
    assert [(s.verb, s.balanced) for s in spans] == [("get", True), ("put", False)]
    assert text[spans[0].start : spans[0].end] == "get(kind='x', id='y')"


def test_find_old_calls_skips_a_nested_inner_call() -> None:
    text = "put(kind='m', text='run get(kind=\"x\", id=\"y\")')"
    assert len(find_old_calls(text)) == 1


def test_detector_ignores_prose_and_methods() -> None:
    for text in (
        "tag(s)",
        "link(s)",
        "x.get(id=1)",
        "get(self, url)",
        "my-get(kind='x')",
        'get {"path": "memory/get"}',
    ):
        assert not DETECTOR.search(text), text
    for text in ("get()", "put(...)", "edit(id=1)", "search(…)", "link(kind='x')"):
        assert DETECTOR.search(text), text


def test_property_text_translation_is_independent_of_other_calls() -> None:
    old = [c["old"] for c in _of("translate") if "new" in c]
    joined = "\n".join(old)
    res = translate_text(joined, ctx="pystr")
    assert res.n_replaced == len(old)
    assert res.text.split("\n") == [c["new"] for c in _of("translate") if "new" in c]


# --- the skill corpus --------------------------------------------------------------

_CALL = re.compile(r"\b(get|create|destroy|share|search) (?=\{)")


def _library_examples(text: str) -> list[tuple[str, dict]]:
    """The rule of ``mcp_dispatch.skills.example_calls`` (0.3.0), in-process."""
    decoder = json.JSONDecoder(
        parse_constant=lambda name: (_ for _ in ()).throw(ValueError(name))
    )
    found: list[tuple[str, dict]] = []
    for m in _CALL.finditer(text):
        value, _ = decoder.raw_decode(text, m.end())
        calls = value.get("calls", [value])
        assert isinstance(calls, list)
        for one in calls:
            assert isinstance(one, dict)
            if m.group(1) != "search":
                assert "path" in one, f"no path: {one!r}"
            found.append((m.group(1), one))
    return found


def _corpus() -> list[tuple[str, str]]:
    return [(p.name, p.read_text(encoding="utf-8")) for p in skill_files()]


def test_skill_corpus_translates_and_parses() -> None:
    """Every skill call the translator rewrites is a valid library example."""
    replaced = 0
    old_hits = 0
    refusals: Counter[str] = Counter()
    for name, text in _corpus():
        old_hits += len(find_old_calls(text))
        res = translate_text(text)
        replaced += res.n_replaced
        refusals.update(_code(s.reason) for s in res.sites)
        try:
            _library_examples(res.text)
        except (ValueError, AssertionError) as exc:  # json.JSONDecodeError is one
            pytest.fail(f"{name}: {exc}")
        again = translate_text(res.text)
        assert again.n_replaced == 0, f"{name}: second pass replaced calls"
    if old_hits >= 3900:  # the corpus still holds its old-form calls
        assert replaced >= 3520, (replaced, refusals)
    else:  # the generated layer has already run over the skills
        assert replaced <= old_hits


def test_skill_corpus_refusals_have_known_reasons() -> None:
    codes: set[str] = set()
    for _, text in _corpus():
        codes.update(_code(s.reason) for s in translate_text(text).sites)
    assert codes <= REASON_CODES, sorted(codes - REASON_CODES)


def test_skill_corpus_parses_with_the_library() -> None:
    skills = pytest.importorskip("mcp_dispatch.skills")
    for name, text in _corpus():
        new = translate_text(text).text
        try:
            list(skills.example_calls(new))
        except ValueError as exc:
            pytest.fail(f"{name}: {exc}")


def test_time_window_rule_matches_precis_static() -> None:
    window = pytest.importorskip("precis_static.time.window")
    for q in (
        "last week",
        "recently",
        "last year",
        "a few months ago",
        "2026-10-01..2026-10-15",
        "tomorrow 9am",
        "in 3 hours",
        "2026-10-01",
        "now",
    ):
        want = "time/window" if window.is_window(q) else "time/at"
        got = translate(f"get(kind='time', q={q!r})")
        assert f'"path": "{want}"' in got, (q, got)
