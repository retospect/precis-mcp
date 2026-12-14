"""Contract shared by the guide resolution pass and the differential run."""

from __future__ import annotations

from typing import Any

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent
from mcp_dispatch import GET, action
from precis_static.calc import Calc

from precis.mcpd.calls import render
from precis.mcpd.host import get_host
from precis.runtime import PrecisRuntime
from precis.tools import core
from tests._mcpd import Example, Outcome, calls_in, outcome_class, run_example
from tests._mcpd_drycall import DryCall


def _one(text: str) -> Example:
    (example,) = calls_in(text)
    return example


def test_calls_retain_source_spans_and_local_annotations() -> None:
    first = render("get", "memory/get", id="me1")
    second = 'get {\n"path": "memory/get", "typo": 1}'
    third = render("get", "calc/eval", q="2+2")
    text = f"Read `{first}` then {second} # rejected\n{third}\n  # → 4\n"
    examples = list(calls_in(text))
    assert [text[start:end] for (start, end) in (e.span for e in examples)] == [
        first,
        second,
        third,
    ]
    assert [e.line for e in examples] == [1, 1, 3]
    assert [e.rejected for e in examples] == [False, True, False]
    assert [e.expected for e in examples] == [None, None, "4"]


def test_quoted_calls_and_names_ending_in_tool_are_not_examples() -> None:
    inner = render("search", q="braces } {", t="memory")
    outer = render("create", "memory/put", text=inner)
    example = _one(f"forget {{bad}} and file/get {{bad}}. {outer}")
    assert example.arguments == {"path": "memory/put", "text": inner}


@pytest.mark.parametrize(
    "bad", ['get {"path": "memory/get",}', 'create {"path": 5}', 'search {"q":']
)
def test_unreadable_candidate_between_good_examples_is_reported(bad: str) -> None:
    good = render("search", q="words")
    with pytest.raises(ValueError, match="line 2"):
        list(calls_in(f"{good}\n{bad}\n{good}"))


def test_unreadable_final_candidate_is_reported() -> None:
    with pytest.raises(ValueError, match="line 2"):
        list(calls_in('words\nsearch {"q": NaN}'))


def test_nested_placeholder_can_be_resolved() -> None:
    example = _one(render("get", "memory/get", id=["me1", "<handle>"]))
    recorder = DryCall()
    assert example.placeholder
    assert run_example(example, dry=recorder) == Outcome("ok", False)
    (record,) = recorder.calls
    assert (record.verb, record.kind, record.top["id"]) == (
        "get",
        "memory",
        ["me1", "<handle>"],
    )


def test_typed_search_goes_through_the_wrapper() -> None:
    recorder = DryCall()
    example = _one(render("search", t="memory", q="calibration"))
    assert not run_example(example, dry=recorder).is_error
    (record,) = recorder.calls
    assert (record.verb, record.kind, record.top["q"]) == (
        "search",
        "memory",
        "calibration",
    )


@pytest.mark.parametrize("target", [None, "*", "paper,memory"])
def test_host_cross_kind_search_resolves(target: str | None) -> None:
    flat = {"q": "words"} if target is None else {"q": "words", "t": target}
    assert run_example(_one(render("search", **flat))) == Outcome("ok", False)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (render("get", "absent/get"), "NotFound"),
        (render("destroy", "memory/put"), "BadInput"),
        (render("get", "memory/get", typo="x"), "BadInput"),
        (render("search", t="memory", page_size="many"), "BadInput"),
        (render("search", q="x", t="*", args={"unexpected": 1}), "BadInput"),
        (render("get", None, id="me1"), "BadInput"),
    ],
)
def test_negative_examples_keep_the_actual_refusal(text: str, code: str) -> None:
    example = _one(text + " # rejected")
    assert example.rejected
    assert outcome_class(run_example(example)) == code


def test_dry_help_and_static_actions_need_no_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden_runtime(*args: object, **kwargs: object) -> str:
        pytest.fail("the resolve pass started a runtime or a static action")

    # A stand-in that stays a registered action (same tag, same signature and
    # docstring), so a registry built after the patch still FINDS calc/eval and
    # the test proves the dry path does not RUN it.
    @action(GET)
    def forbidden_eval(self: Calc, call: Any, *, q: str) -> str:
        """Evaluate one expression.

        Args:
            q: The expression.

        Returns:
            Never.

        Example:
            get {"path": "calc/eval", "q": "1+1"}
        """
        pytest.fail("the resolve pass started a runtime or a static action")

    monkeypatch.setattr(core, "_get_runtime", forbidden_runtime)
    monkeypatch.setattr(Calc, "eval", forbidden_eval)
    # Build the registry fresh under the patch; drop it again afterwards so no
    # other test sees the forbidden stand-in.
    get_host.cache_clear()
    try:
        for path in ("?", "search?", "memory/search?", "memory/get?"):
            result = run_example(_one(render("get", path)))
            assert result.text and not result.is_error
        assert run_example(_one(render("get", "calc/eval", q="1+1"))) == Outcome(
            "ok", False
        )
        source = render("get", "package-file/get", id="oracle/stoic.yaml")
        assert run_example(_one(source)) == Outcome("ok", False)
    finally:
        get_host.cache_clear()


def test_a_bad_batch_member_fails_resolution_and_batch_is_one_example() -> None:
    request = render("get", calls=[{"path": "memory/get"}, {"path": "typo/get"}])
    assert outcome_class(run_example(_one(request))) == "NotFound"


def test_explicit_null_path_is_preserved_and_refused_beside_calls() -> None:
    example = _one('get {"path": null, "calls": [{"path": "memory/get"}]}')
    assert "path" in example.arguments and example.arguments["path"] is None
    assert outcome_class(run_example(example)) == "BadInput"


def test_live_mixed_batch_keeps_both_answers_and_the_hosts_error_bit(
    runtime_stateless: PrecisRuntime,
) -> None:
    request = render(
        "get", calls=[{"path": "handle/get", "id": 674030}, {"path": "typo/get"}]
    )
    result = run_example(_one(request), runtime=runtime_stateless)
    assert outcome_class(result) == "ok"
    assert "gentle beacon" in result.text
    assert "[error:NotFound]" in result.text


def test_live_example_executes_on_the_test_runtime_and_restores_it(
    runtime_stateless: PrecisRuntime,
) -> None:
    previous = core._runtime
    result = run_example(
        _one(render("get", "handle/get", id=674030)), runtime=runtime_stateless
    )
    assert core._runtime is previous
    assert outcome_class(result) == "ok"
    assert "674030 = gentle beacon" in result.text
    refused = run_example(
        _one(render("destroy", "memory/put", title="wrong tool")),
        runtime=runtime_stateless,
    )
    assert outcome_class(refused) == "BadInput"


def test_live_placeholders_are_never_sent(runtime_stateless: PrecisRuntime) -> None:
    with pytest.raises(ValueError, match="literal example"):
        run_example(
            _one(render("destroy", "memory/delete", id="<handle>")),
            runtime=runtime_stateless,
        )


def test_differential_text_keeps_only_text_blocks_and_the_wire_error_flag() -> None:
    result = CallToolResult(
        content=[
            TextContent(type="text", text="first"),
            ImageContent(type="image", mimeType="image/png", data="iVBORw=="),
            TextContent(type="text", text="second"),
        ],
        isError=True,
    )
    assert Outcome.from_result(result) == Outcome("first\nsecond", True)
    assert Outcome.from_result("first") == Outcome("first", False)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (Outcome("found\n[error:NotFound] quoted in a result", False), "ok"),
        (Outcome("note: repaired\n[error:Upstream] offline", True), "Upstream"),
        (Outcome("[error:Denied] unavailable", True), "Denied"),
        (Outcome("[error:NotFound] no seeded ref", True), "NotFound"),
        (Outcome("unlabelled failure", True), "error"),
    ],
)
def test_outcome_classes_preserve_distinct_errors(
    answer: Outcome, expected: str
) -> None:
    assert outcome_class(answer) == expected
