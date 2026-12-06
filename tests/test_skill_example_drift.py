"""Skill-example drift check (gr657066 — gr657041 slice 3; gr657045 is
the instance that motivated it).

Every shipped skill teaches the surface through worked calls
(``create {"path": "memory/put", "text": ...}`` in fenced blocks and inline
code). When the surface moves — an argument renamed, a param refused, a kind
losing an action — the example rots silently: the structural lint
(``test_skills_examples.py``) checks kind/axis pairing and python aliases, not
the call surface itself. This test is the deploy-gate half of the gripe: it
resolves every call in every shipped skill the way the host does and fails on
the calls a real request would refuse.

The calls are read with :mod:`precis.skill_audit` and checked against the
host's registry (the same check as the docs-currency worker, no store needed):

- the path names an action of a kind wrapper (``<kind>/<verb>``), a search
  names a kind the registry knows (``t``), a batch is checked member by member;
- every flat argument is one the wrapper takes, with a value of its type;
- a call that cannot be read as JSON, and a call still in the old form
  (``get(kind='x')``), are findings too: ``old call form``.

A call whose ``path`` or ``t`` is a placeholder (``"<kind>/get"``) teaches
shape and is skipped. A deliberate counter-example is marked ``# rejected``:
the reader blanks it.

The second half — :func:`test_skill_examples_execute_on_the_live_surface`,
``nightly``-marked — is the gripe's live check: it *runs* every fully-literal
example through the host (``Host.execute`` on ``runtime_with_store``, the
dispatch host for calc and time included) and fails on what the call *sends*
that the surface refuses — the ``does not accept``/``not accepted by``/
``shadows``/``unknown view``/bad-mode refusals — plus ``# rejected`` calls that
silently stopped refusing and ``# →`` output annotations on deterministic
kinds (calc). Store/environment outcomes (NotFound, Denied, Upstream,
Internal, env-gated kinds, placeholder refs) are skipped, not failed. Broader
output drift stays with the advisory skill evals (``scripts/skill-eval``). A
finding names ``<file>:<line>`` — fix the skill, or (for a deliberate
counter-example) mark the line ``# rejected``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from precis.mcpd.static_host import STATIC_PLUGINS
from precis.runtime import PrecisRuntime
from precis.skill_audit import (
    LIVE_DRIFT_RES as _LIVE_DRIFT_RES,
)
from precis.skill_audit import (
    Example,
    Gap,
    audit_doc_text,
    call_kind,
    call_kwargs,
    check_call,
    iter_calls,
    iter_calls_live,
    iter_examples,
    iter_sample_calls,
    kind_parts,
    old_form_calls,
    render_call,
)
from precis.skill_audit import (
    has_placeholder as _has_placeholder,
)
from precis.skill_audit import (
    is_aspirational as _is_aspirational,
)
from tests._mcpd import outcome_class, run_example
from tests._skill_roots import skill_files


def test_kind_parts_splits_comma_lists() -> None:
    """A comma-list kind (``"memory,todo"``) is a fan-out, not a
    placeholder — splitting before the single-name check keeps those
    examples checked instead of silently skipped (review td658272)."""
    assert kind_parts("memory,todo") == ["memory", "todo"]
    assert kind_parts(" memory , todo ") == ["memory", "todo"]
    assert kind_parts("memory") == ["memory"]
    assert kind_parts("*") == []
    assert kind_parts("<kind>") is None


def test_iter_calls_live_reads_multiline_tails() -> None:
    """``# rejected``/``# →`` tails must be found when the call itself
    spans lines: the live pass reads the tail from the end of the call the
    extractor found, not from the first line (review td658273)."""
    text = (
        "```python\n"
        'create {"path": "memory/put",\n'
        '        "text": "x"}  # rejected\n'
        'get {"path": "calc/eval", "q": "2+2"\n'
        "     }  # → 4\n"
        "```"
    )
    calls = list(iter_calls_live(text))
    assert [(tool, neg, exp) for tool, _a, _l, neg, exp in calls] == [
        ("create", True, None),
        ("get", False, "4"),
    ]
    assert [line for _t, _a, line, _n, _e in calls] == [2, 4]


def test_the_reader_blanks_negative_lines_and_keeps_line_numbers() -> None:
    text = (
        "intro\n"  # 1
        "```python\n"  # 2
        'create {"path": "memory/tag", "id": 1, "add": ["PRIO:high"]}  # rejected\n'  # 3
        'search {"t": "memory", "q": "a"}\n'  # 4
        "```\n"
        'and inline `get {"path": "memory/get", "id": 7}`\n'  # 6
    )
    assert [(t, line) for t, _a, line in iter_calls(text)] == [
        ("search", 4),
        ("get", 6),
    ]
    assert [line for _t, _a, line, _n, _e in iter_calls_live(text)] == [3, 4, 6]


#: Tag spellings banned inside a ``search`` example's ``tags`` list —
#: filter entries that can never match. gr676981: a ``PRIO:*`` write
#: translates to the ``refs.prio`` column and is stripped from the
#: stored tag set, so a positive PRIO filter matches nothing on the
#: workflow kinds that accept it. The priority browse uses
#: ``{"sort": "prio"}``.
_BANNED_SEARCH_TAG_FILTERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"^\s*(?:!\s*)?PRIO:"),
        "PRIO: is the refs.prio column, not a stored tag — "
        'sort with {"sort": "prio"}, don\'t filter on it',
    ),
)


def _tag_entries(arguments: dict[str, Any]) -> Iterator[Any]:
    """The entries of a call's ``tags`` list — the flat key and the same key
    inside an explicit ``args`` object (both reach the same filter door)."""
    flat = call_kwargs(arguments)
    nested = flat.get("args")
    for holder in (flat, nested if isinstance(nested, dict) else {}):
        tags = holder.get("tags")
        if isinstance(tags, (list, tuple)):
            yield from tags


def _column_axis_filters(text: str, name: str) -> list[str]:
    findings: list[str] = []
    for tool, arguments, line in iter_calls(text):
        if tool != "search":
            continue
        for entry in _tag_entries(arguments):
            if not isinstance(entry, str):
                continue
            for pat, why in _BANNED_SEARCH_TAG_FILTERS:
                if pat.search(entry):
                    findings.append(f"{name}:{line}: tags entry {entry!r} — {why}")
    return findings


def test_search_examples_never_filter_on_column_axes() -> None:
    """Banned-pattern sweep: no ``search`` example may carry a ``tags``
    entry an agent can wait on forever (gr676981 — ``PRIO:*`` lives on
    the ``prio`` column, never as a tag row)."""
    findings: list[str] = []
    for path in skill_files():
        text = path.read_text(encoding="utf-8")
        if _is_aspirational(text):
            continue
        findings.extend(_column_axis_filters(text, path.name))
    assert not findings, (
        "skill search examples filter on a tag axis nothing stores "
        f"({len(findings)} finding(s)):\n" + "\n".join(findings)
    )


def test_column_axis_filter_is_found_in_both_places() -> None:
    text = (
        "```python\n"
        'search {"t": "todo", "tags": ["PRIO:high"]}\n'
        'search {"t": "todo", "tags": ["!PRIO:low", "STATUS:open"]}\n'
        'search {"t": "todo", "tags": ["STATUS:open"], "sort": "prio"}\n'
        'search {"t": "todo", "args": {"tags": ["PRIO:high"]}}\n'
        'create {"path": "todo/put", "tags": ["PRIO:high"]}\n'
        "```\n"
    )
    found = _column_axis_filters(text, "x.md")
    assert [f.split(" — ")[0] for f in found] == [
        "x.md:2: tags entry 'PRIO:high'",
        "x.md:3: tags entry '!PRIO:low'",
        "x.md:5: tags entry 'PRIO:high'",
    ]


def _gate_findings(text: str, name: str) -> list[str]:
    """What a real request for each call of a skill would refuse, and every
    call left in the old form."""
    return [
        f"{name}:{f.line}: {f.detail} — `{f.claim[:120]}`"
        for f in audit_doc_text(text)
        if f.check in {"call", "old-form"}
    ]


@pytest.fixture
def _core_memory_examples(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from precis.mcpd.host import get_host

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    get_host.cache_clear()
    yield
    get_host.cache_clear()


def test_skill_examples_survive_the_verb_gates(_core_memory_examples: None) -> None:
    """Every call in a shipped skill must name a path and arguments the host
    resolves, and no call may be left in the old form."""
    findings: list[str] = []
    for path in skill_files():
        findings.extend(_gate_findings(path.read_text(encoding="utf-8"), path.name))
    assert not findings, (
        "skill examples drifted from the live surface "
        f"({len(findings)} finding(s); mark deliberate counter-examples "
        "`# rejected`):\n" + "\n".join(findings)
    )


def test_core_memory_audit_preserves_supplied_null_without_wrapper_defaults(
    _core_memory_examples: None,
) -> None:
    from precis.skill_audit import Recorder, dry_run

    recorder = Recorder()
    body, failed = dry_run(
        "get", {"path": "memory/get", "id": "me1", "mark": None}, recorder
    )
    assert not failed, body
    assert recorder.calls == [("get", "memory", {"id": "me1", "mark": None})]


def test_gate_flags_an_unknown_path() -> None:
    text = '```python\nget {"path": "memoryy/get", "id": "me1"}\n```\n'
    (finding,) = _gate_findings(text, "x.md")
    assert finding.startswith("x.md:2: [error:NotFound]")
    assert "memoryy" in finding


def test_gate_flags_an_action_the_kind_does_not_have() -> None:
    text = '```python\ncreate {"path": "memory/frobnicate", "id": 1}\n```\n'
    (finding,) = _gate_findings(text, "x.md")
    assert "frobnicate" in finding and "[error:NotFound]" in finding


def test_gate_flags_an_argument_the_wrapper_refuses() -> None:
    """The wrapper takes no ``bogus`` argument: the host would refuse it."""
    text = '```python\nsearch {"t": "memory", "q": "x", "bogus": 1}\n```\n'
    (finding,) = _gate_findings(text, "x.md")
    assert "bogus" in finding and finding.startswith("x.md:2: [error:")


def test_gate_flags_an_argument_of_the_wrong_type() -> None:
    text = '```python\nget {"path": "tag/get", "id": {"bad": 1}}\n```\n'
    (finding,) = _gate_findings(text, "x.md")
    assert finding.startswith("x.md:2: [error:BadInput]")


def test_gate_checks_each_member_of_a_batch() -> None:
    text = (
        "```python\n"
        'get {"calls": [{"path": "memory/get", "id": 1},'
        ' {"path": "memory/get", "id": 2, "bogus": 3}]}\n'
        "```\n"
    )
    (finding,) = _gate_findings(text, "x.md")
    assert "bogus" in finding


def test_gate_flags_a_call_that_is_not_json() -> None:
    text = '```python\nget {"path": "memory/get", "id": 1,}\n```\n'
    (finding,) = _gate_findings(text, "x.md")
    assert "invalid call example" in finding and finding.startswith("x.md:2:")


def test_gate_flags_a_call_with_a_constant_json_does_not_have() -> None:
    text = '```python\nget {"path": "memory/get", "id": NaN}\n```\n'
    (finding,) = _gate_findings(text, "x.md")
    assert "invalid call example" in finding and finding.startswith("x.md:2:")


def test_gate_skips_placeholders_rejected_calls_and_help() -> None:
    text = (
        "```python\n"
        'get {"path": "<kind>/get", "id": "<handle>"}\n'  # shape only
        'get {"path": "memoryy/get", "id": 1}  # rejected\n'  # counter-example
        'get {"path": "memory/?"}\n'  # help
        'get {"path": "memory/get", "id": "<handle>"}\n'  # blank value: resolves
        'get {"path": "memory/get", "id": ..., "view": "toc"}\n'  # not JSON, shape
        "```\n"
    )
    assert _gate_findings(text, "x.md") == []


def test_gate_flags_a_call_left_in_the_old_form() -> None:
    text = (
        "```python\n"
        "get(kind='memory', id='me1')\n"
        "get(kind='memory', id='me2')  # old-form\n"
        "```\n"
        "```python old-form\n"
        "get(kind='memory', id='me3')\n"
        "```\n"
        "Prose may also say get(kind='memory', id='me4').\n"
    )
    findings = _gate_findings(text, "x.md")
    assert [f.split(" — ")[0] for f in findings] == [
        'x.md:2: old call form: write get {"path": "memory/get", "id": "me1"}',
        'x.md:8: old call form: write get {"path": "memory/get", "id": "me4"}',
    ]
    assert [(line, call) for line, call, _ in old_form_calls(text)] == [
        (2, "get(kind='memory', id='me1')"),
        (8, "get(kind='memory', id='me4')"),
    ]


def test_a_multiline_call_marked_rejected_on_its_last_line_is_a_counter_example() -> (
    None
):
    """The marker on the closing line of a call that spans lines leaves no
    dangling opener behind to be reported as an invalid example."""
    text = (
        "```python\n"
        'create {"path": "memoryy/put",\n'
        '        "text": "x"}  # rejected\n'
        "```\n"
    )
    assert _gate_findings(text, "x.md") == []
    assert list(iter_calls(text)) == []
    assert [(t, n) for t, _a, _l, n, _e in iter_calls_live(text)] == [("create", True)]


def test_the_audit_and_the_live_pass_read_negative_markers_alike() -> None:
    """One convention: the marker on the call's closing line, or on a
    comment-only line right after it, or before it on its line."""
    text = (
        "```python\n"
        'get {"path": "memoryy/get", "id": 1}\n'  # 2
        "# rejected: no such kind\n"  # 3, after the call
        'get {"path": "memoryy/get", "id": 2}  # raises NotFound\n'  # 4
        '# rejected: get {"path": "memoryy/get", "id": 3}\n'  # 5, before it
        'get {"path": "memoryy/get", "id": 4}\n'  # 6, a real finding
        "```\n"
    )
    assert [a["id"] for _t, a, _l in iter_calls(text)] == [4]
    live = [(a["id"], n) for _t, a, _l, n, _e in iter_calls_live(text)]
    assert live == [(1, True), (2, True), (3, True), (4, False)]
    (finding,) = _gate_findings(text, "x.md")
    assert finding.startswith("x.md:6:")


def test_a_batch_member_with_a_placeholder_path_is_a_template() -> None:
    text = (
        "```python\n"
        'get {"calls": [{"path": "<kind>/get", "id": 1},'
        ' {"path": "memory/get", "id": 2}]}\n'
        'get {"calls": [{"path": "<k>/get"}]}\n'
        "```\n"
    )
    assert _gate_findings(text, "x.md") == []
    # the members that are real calls are still judged
    bad = (
        "```python\n"
        'get {"calls": [{"path": "<kind>/get"},'
        ' {"path": "memory/get", "id": 2, "bogus": 3}]}\n'
        "```\n"
    )
    (finding,) = _gate_findings(bad, "x.md")
    assert "bogus" in finding


def test_call_members_and_judgeable() -> None:
    from precis.skill_audit import call_members, judgeable

    one = {"path": "memory/get", "id": 1}
    assert call_members(one) == [one]
    assert call_members({"calls": [one, "x", {"t": "paper"}]}) == [one, {"t": "paper"}]
    assert judgeable(one) is one
    assert judgeable({"path": "<k>/get"}) is None
    batch = {"calls": [one, {"t": "<kind>"}]}
    assert judgeable(batch) == {"calls": [one]}
    assert judgeable({"calls": [one, "junk"]}) == {"calls": [one, "junk"]}
    assert judgeable({"calls": [{"path": "<k>/get"}]}) is None


def test_sampling_skips_kinds_taught_as_proposed() -> None:
    text = (
        "```python\n"
        'get {"path": "quantum/get", "id": "x"}\n'
        'search {"t": "quantum", "q": "x"}\n'
        'search {"t": "memory", "q": "x"}\n'
        "```\n"
    )
    assert [a["t"] for _t, a, _l, _r in iter_sample_calls(text)] == ["memory"]


def test_check_call_passes_calls_the_host_resolves() -> None:
    assert check_call("get", {"path": "memory/get", "id": "me1"}) == []
    assert check_call("search", {"t": "memory", "q": "x"}) == []
    assert check_call("search", {"q": "x"}) == []  # every kind
    assert check_call("get", {"path": "calc/eval", "q": "1+1"}) == []
    assert check_call("get", {"path": "quantum/get", "id": "x"}) == []  # unshipped


def test_sampling_yields_calls_the_host_can_run() -> None:
    """The worker's candidates are ``(tool, arguments, line, rendered)``: the
    arguments are what ``Host.execute(tool, arguments)`` takes and ``rendered``
    is that call in text."""
    text = (
        "```python\n"
        'get {"path": "memory/get", "id": 5}  # rejected\n'
        'get {"path": "memory/get", "id": "<handle>"}\n'
        'get {"path": "memory/?"}\n'
        'get {"calls": [{"path": "memory/get", "id": 1}]}\n'
        'search {"q": "x"}\n'
        'search {"t": "memory,todo", "q": "x"}\n'
        'search {"t": "memory", "q": "alpha"}\n'
        'create {"path": "memory/put", "text": "x", "dry_run": true}\n'
        "```\n"
    )
    assert list(iter_sample_calls(text)) == [
        (
            "search",
            {"t": "memory", "q": "alpha"},
            8,
            'search {"t": "memory", "q": "alpha"}',
        ),
        (
            "create",
            {"path": "memory/put", "text": "x", "dry_run": True},
            9,
            'create {"path": "memory/put", "text": "x", "dry_run": true}',
        ),
    ]


def test_call_kind_names_the_package_or_t() -> None:
    assert call_kind("get", {"path": "memory/get"}) == "memory"
    assert call_kind("get", {"path": "memory/?"}) == "memory"
    assert call_kind("search", {"t": " paper "}) == "paper"
    assert call_kind("search", {"q": "x"}) is None
    assert call_kind("get", {"calls": []}) is None


def test_examples_report_gaps_and_calls_in_order() -> None:
    text = 'get {"path": "memory/get", "id": 1}\nget {"path": oops}\n'
    items = list(iter_examples(f"```\n{text}```"))
    assert [type(i).__name__ for i in items] == ["Example", "Gap"]
    assert isinstance(items[0], Example) and items[0].line == 2
    assert isinstance(items[1], Gap) and items[1].line == 3


# ── banned example shapes (gr676973) ────────────────────────────────
#
# The gate above catches args a live dispatch refuses today; it cannot
# catch a *reverted skill*: a future edit that teaches a call shape the
# handlers refuse again. This registry is the pin for the gr676973 fix —
# each entry is something that must never reappear in the named skill.
# ``precis-edit-help`` scoped ``mode="delete"`` to memory/todo (file kinds
# refuse it — their working form is ``mode="find-replace", find=…,
# text=""``) and ``precis-delete-help`` demoted the paper delete from
# ``Unsupported`` to ``BadInput`` with a retire path; either shape creeping
# back in fails here.

#: ``(skill file → banned substrings)`` — the old, refused call shapes
#: gr676973 removed, pinned against regression.
_BANNED_SKILL_STRINGS: dict[str, tuple[str, ...]] = {
    "precis-edit-help.md": (
        "edit(kind='markdown', mode='delete'",
        'edit(kind="markdown", mode="delete"',
    ),
    "precis-delete-help.md": (
        'delete(kind="paper", id="<slug>")  # raises Unsupported',
    ),
}


def _file_edit_with_delete_mode(call: Example) -> bool:
    flat = call_kwargs(call.arguments)
    return (
        call.tool == "create"
        and call.path in {"markdown/edit", "plaintext/edit", "tex/edit"}
        and flat.get("mode") == "delete"
    )


def _paper_delete_that_raises_unsupported(call: Example) -> bool:
    return (
        call.tool == "destroy"
        and call.path == "paper/delete"
        and "raises Unsupported" in call.tail
    )


#: The same shapes in the call form, as predicates on a call as written.
_BANNED_SKILL_CALLS: dict[str, tuple[Callable[[Example], bool], ...]] = {
    "precis-edit-help.md": (_file_edit_with_delete_mode,),
    "precis-delete-help.md": (_paper_delete_that_raises_unsupported,),
}


def _banned_shapes(name: str, text: str) -> list[str]:
    found = [
        f"{name}: banned shape reappeared: {needle!r}"
        for needle in _BANNED_SKILL_STRINGS.get(name, ())
        if needle in text
    ]
    for item in iter_examples(text, keep_negative=True):
        if isinstance(item, Example):
            found.extend(
                f"{name}:{item.line}: banned call shape reappeared"
                for banned in _BANNED_SKILL_CALLS.get(name, ())
                if banned(item)
            )
    return found


def test_skill_examples_banned_call_shapes() -> None:
    """The call shapes gr676973 removed from the edit/delete skills must
    not reappear: a file kind's ``edit`` has no ``mode="delete"``, and a
    paper delete is ``BadInput`` (with its retire path), never
    ``Unsupported``."""
    findings: list[str] = []
    for path in skill_files():
        if path.name in _BANNED_SKILL_STRINGS or path.name in _BANNED_SKILL_CALLS:
            findings.extend(_banned_shapes(path.name, path.read_text(encoding="utf-8")))
    assert not findings, "\n".join(findings)


def test_banned_shapes_are_recognised_in_both_spellings() -> None:
    edit = '```python\ncreate {"path": "markdown/edit", "id": "x", "mode": "delete"}\n```\n'
    assert _banned_shapes("precis-edit-help.md", edit) == [
        "precis-edit-help.md:2: banned call shape reappeared"
    ]
    assert _banned_shapes("precis-edit-help.md", "edit(kind='markdown', mode='delete')")
    delete = (
        '```python\ndestroy {"path": "paper/delete", "id": "<slug>"}'
        "  # raises Unsupported\n```\n"
    )
    assert _banned_shapes("precis-delete-help.md", delete)
    fine = (
        '```python\ndestroy {"path": "paper/delete", "id": "<slug>"}'
        "  # refused, retire it\n```\n"
    )
    assert not _banned_shapes("precis-delete-help.md", fine)


# ---------------------------------------------------------------------------
# Live-dispatch pass (nightly)
#
# The gate above resolves each call on the registry; this pass *runs* every
# fully-literal example through the host — ``Host.execute`` with
# ``runtime_with_store`` mounted, the wrapper's own forwarding, the core
# verbs and the dispatcher behind them. It catches the classes resolution
# cannot see: a wrapper-defaulted kwarg a handler refuses (``verdict=
# "approved"`` landing on ``fleet.edit``), a param the wrapper takes but the
# handler refuses for this view, an unknown view. It also checks
# ``# rejected``-marked calls still refuse and ``# →`` output annotations on
# the deterministic ``calc`` surface.
#
# Classification is deliberately asymmetric. A call that *sends* something
# the surface refuses — an unaccepted kwarg, a shadowing key, a mode outside
# the vocabulary, an unknown view, an action the kind doesn't have — is drift
# and fails. A call refused for what it *lacks* or *names* — a required param
# the shorthand citation never claimed to supply, a placeholder ref, a
# not-found handle, an env-gated kind or dependency (Denied/Unsupported/
# Upstream/Internal) — is environment, not drift, and is skipped.
# ---------------------------------------------------------------------------

#: Kinds whose ``# →`` annotations are literal, deterministic output —
#: compared against the first line of the live result. Other kinds'
#: arrows are prose expectations (``# → memory id=501``), not text.
_OUTPUT_CHECKED_KINDS = frozenset({"calc"})


def _expected_token(expect: str) -> str:
    """The checkable field of a ``# →`` annotation — text before the
    trailing ``(…)`` gloss (``# → sqrt(2)   (exact, not 1.4142…)``)."""
    return re.split(r"\s{2,}\(", expect)[0].strip()


def _output_matches(got_line: str, want: str) -> bool:
    """Whether the live first line honours a ``# →`` annotation — an
    exact or ``=``-suffix match, plus float rounding for shortened
    numeric annotations (``0.997495`` annotating
    ``… = 0.997494986604054``)."""
    tail = got_line.rsplit("=", 1)[-1].strip()
    if want in (got_line, tail):
        return True
    try:
        want_f = float(want)
        got_f = float(tail)
    except ValueError:
        return False
    decimals = len(want.partition(".")[2])
    if decimals and "e" not in want.lower():
        return format(got_f, f".{decimals}f") == want
    return got_f == want_f


def test_output_annotations_read_the_way_they_are_written() -> None:
    assert _expected_token("sqrt(2)   (exact, not 1.4142…)") == "sqrt(2)"
    assert _output_matches("1+1 = 2", "2")
    assert _output_matches("x = 0.997494986604054", "0.997495")
    assert not _output_matches("x = 0.5", "0.6")


def _live_findings(runtime: PrecisRuntime, text: str, name: str) -> list[str]:
    """What the live surface refuses of one doc's examples for *what they
    send* (see the nightly test). A call is shown as the call, not as text."""
    booted = set(runtime.hub.handlers) | STATIC_PLUGINS.keys()
    findings: list[str] = []
    for item in iter_examples(text, keep_negative=True):
        if not isinstance(item, Example) or item.placeholder:
            continue
        kind = call_kind(item.tool, item.arguments)
        parts = kind_parts(kind) if kind is not None else None
        if parts is not None and parts and not (set(parts) & booted):
            continue  # env-gated kind that didn't boot
        if "calls" in item.arguments:
            continue  # a batch is several requests; each member is judged alone
        shown = render_call(item.tool, item.arguments)
        loc = f"{name}:{item.line}"
        outcome = run_example(item, runtime=runtime)
        if item.rejected:
            if not outcome.is_error:
                findings.append(
                    f"{loc}: marked negative but the live "
                    f"call succeeded — `{shown[:120]}`"
                )
            continue
        checked = parts == list(_OUTPUT_CHECKED_KINDS)
        if outcome.is_error:
            head = (outcome.text.splitlines() or [""])[0]
            if item.expected is not None and checked:
                # A deterministic example promised a literal ``# →``
                # result: an error envelope — even a benign NotFound/
                # Denied one — means the promised output was not
                # produced (review td658273: this used to skip silently).
                findings.append(
                    f"{loc}: promised output {item.expected!r} but "
                    f"the call errored — {head[:110]} — `{shown[:120]}`"
                )
            elif any(p.search(outcome.text) for p in _LIVE_DRIFT_RES):
                findings.append(f"{loc}: {head[:110]} — `{shown[:120]}`")
            continue
        if item.expected is not None and checked:
            got = (outcome.text.splitlines() or [""])[0].strip()
            want = _expected_token(item.expected)
            if want and not _output_matches(got, want):
                findings.append(
                    f"{loc}: output drift — expected "
                    f"{want!r}, got {got[:80]!r} — `{shown[:120]}`"
                )
    return findings


@pytest.mark.nightly
def test_skill_examples_execute_on_the_live_surface(
    runtime_with_store: PrecisRuntime,
) -> None:
    """Run every fully-literal skill example through the host and fail on
    the calls a live dispatch refuses for *what they send*: wrong arg
    names, refused params, invalid modes — plus ``# rejected`` calls that no
    longer refuse and ``# →`` output annotations that drifted (calc).

    Env-dependent outcomes are skipped, not failed: placeholder refs,
    NotFound/Denied/Upstream/Internal envelopes, env-gated kinds that
    didn't boot, and value-level refusals (``requires``/``missing``/
    ``invalid``) on shorthand citations. Too heavy for the ship gate —
    the nightly run owns it, matching the gripe's nightly-or-gate ask.
    """
    findings: list[str] = []
    for path in skill_files():
        text = path.read_text(encoding="utf-8")
        if _is_aspirational(text):
            continue
        findings.extend(_live_findings(runtime_with_store, text, path.name))
    assert not findings, (
        "skill examples drifted from the live dispatch surface "
        f"({len(findings)} finding(s)):\n" + "\n".join(findings)
    )


def test_live_findings_show_the_call_not_a_slice_of_the_doc(
    runtime_with_store: PrecisRuntime,
) -> None:
    """The finding names the call, whatever prose and fences precede it."""
    text = (
        "intro text here\n\nintro text here again\n"
        "```python\n"
        'get {"path": "calc/eval", "q": "1+1"}  # rejected\n'
        "```\n"
    )
    (finding,) = _live_findings(runtime_with_store, text, "x.md")
    assert finding.startswith("x.md:5: marked negative but the live call succeeded")
    assert finding.endswith('`get {"path": "calc/eval", "q": "1+1"}`')


def test_outcome_class_reads_the_refusal_code() -> None:
    from tests._mcpd import Outcome

    assert outcome_class(Outcome("fine", False)) == "ok"
    assert outcome_class(Outcome("[error:NotFound] no such", True)) == "NotFound"
    assert outcome_class(Outcome("boom", True)) == "error"


def test_has_placeholder_reads_path_and_values() -> None:
    assert _has_placeholder({"path": "<kind>/get"})
    assert _has_placeholder({"id": ["me1", "…"]})
    assert not _has_placeholder({"path": "memory/get", "id": 5})
