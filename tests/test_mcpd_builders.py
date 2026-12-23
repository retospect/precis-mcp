"""Keep corrected calls and refusal hints in the supported MCP call form."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from precis import corrected_call
from precis.errors import BadInput, Unsupported, render_corrected_call
from precis.mcpd import calls
from precis.mcpd.translate import find_old_calls, translate, translate_text
from precis.mcpd.verbcall import render_verb
from precis.runtime import PrecisRuntime
from precis.runtime import dispatch as rt_dispatch
from precis.runtime import error as rt_error
from precis.utils import skill_scope

# ── reference implementations: the legacy bodies, copied verbatim ─────────


def _legacy_render_corrected_call(
    verb: str,
    args: Mapping[str, Any],
    *,
    extras: Mapping[str, Any] | None = None,
    top_level: Iterable[str] | None = None,
) -> str:
    top = set(top_level) if top_level is not None else None
    parts: list[str] = []
    nested: dict[str, Any] = {}
    for k, v in args.items():
        ks = str(k)
        if ks.startswith("__") or v is None:
            continue
        if ks == "args" and isinstance(v, Mapping):
            nested.update(v)
        elif top is None or ks in top:
            parts.append(f"{ks}={v!r}")
        else:
            nested[ks] = v
    if extras:
        for k, v in extras.items():
            nested[str(k)] = v
    if nested:
        parts.append(f"args={nested!r}")
    return f"{verb}({', '.join(parts)})"


def _only_call(text: str) -> tuple[str, str | None, dict[str, Any]]:
    found = calls.extract(text)
    assert len(found) == 1, text
    _span, tool, path, params = found[0]
    return tool, path, params


def _assert_new_form(text: str) -> None:
    assert find_old_calls(text) == [], f"old-form call left in {text!r}"
    assert calls.extract(text), f"no call in {text!r}"


# ── render_corrected_call ─────────────────────────────────────────────────

_TOP_GET = ("kind", "id", "view", "extent", "q", "args")
_TOP_PUT = ("kind", "id", "text", "title", "mode", "tags", "args")

CORRECTED_CASES: list[tuple[str, dict[str, Any], dict[str, Any] | None, Any]] = [
    ("get", {"kind": "todo", "id": 1, "view": "comments"}, None, None),
    ("get", {"kind": "memory", "id": "me5", "view": "body"}, None, _TOP_GET),
    # a key the wire schema does not declare folds into the old args dict
    (
        "get",
        {"kind": "alert", "id": 3, "view": "context", "host": "web1", "minutes": 30},
        None,
        _TOP_GET,
    ),
    (
        "get",
        {"kind": "alert", "id": 3, "view": "context", "args": {"host": "web1"}},
        {"minutes": 30},
        _TOP_GET,
    ),
    # dispatch-internal and None keys never render
    (
        "get",
        {"kind": "todo", "id": 2, "__trace": "x", "view": None, "q": "a b"},
        None,
        None,
    ),
    (
        "search",
        {"kind": "todo", "q": "x", "tags": ["t:one"], "page_size": 5, "view": "active"},
        {"page": 2},
        ("kind", "q", "tags", "page_size", "view", "args"),
    ),
    (
        "search",
        {"kind": "job", "q": "ingest", "job_type": "ingest"},
        None,
        ("kind", "q"),
    ),
    ("put", {"kind": "memory", "id": "me1", "text": "note"}, None, _TOP_PUT),
    ("edit", {"kind": "paper", "id": "pa1", "mode": "replace"}, None, None),
    ("delete", {"kind": "todo", "id": 4}, None, None),
    ("tag", {"kind": "todo", "id": 4, "add": ["STATUS:open"]}, None, None),
    (
        "link",
        {"kind": "todo", "id": 4, "target": "todo:5", "rel": "blocks"},
        None,
        None,
    ),
    # a handle id and no kind: the kind comes from the prefix
    ("get", {"id": "pa12", "view": "toc"}, None, None),
    # the eye ladder spelling in view= is written as extent=
    ("get", {"kind": "paper", "id": "pa12", "view": "fisheye"}, None, None),
    # values that are not str
    ("get", {"kind": "todo", "id": 7, "full": True}, None, None),
    ("search", {"kind": "paper", "q": "café λ", "page_size": 3}, None, None),
]


@pytest.mark.parametrize(("verb", "args", "extras", "top"), CORRECTED_CASES)
def test_render_corrected_call_matches_translated_legacy(
    verb: str, args: dict[str, Any], extras: dict[str, Any] | None, top: Any
) -> None:
    new = render_corrected_call(verb, args, extras=extras, top_level=top)
    old = _legacy_render_corrected_call(verb, args, extras=extras, top_level=top)
    assert translate(old) == new
    _assert_new_form(new)


def test_render_corrected_call_kind_is_never_folded_into_args() -> None:
    """The old body nested ``kind`` when ``top_level`` left it out; it is the path."""
    text = render_corrected_call(
        "search", {"kind": "job", "q": "x", "job_type": "i"}, top_level=("q",)
    )
    assert _only_call(text)[2] == {"t": "job", "q": "x", "job_type": "i"}


def test_render_corrected_call_shape() -> None:
    text = render_corrected_call(
        "get", {"kind": "todo", "id": 1, "view": "comments", "__x": 1}
    )
    assert text == 'get {"path": "todo/get", "id": 1, "view": "comments"}'
    tool, path, params = _only_call(text)
    assert (tool, path, params) == ("get", "todo/get", {"id": 1, "view": "comments"})


def test_render_corrected_call_tool_per_verb() -> None:
    tools = {
        verb: _only_call(render_corrected_call(verb, {"kind": "todo", "id": 1}))[0]
        for verb in ("get", "put", "edit", "delete", "tag", "link")
    }
    assert tools == {
        "get": "get",
        "put": "create",
        "edit": "create",
        "delete": "destroy",
        "tag": "create",
        "link": "create",
    }
    search = render_corrected_call("search", {"kind": "todo", "q": "x"})
    assert search == 'search {"t": "todo", "q": "x"}'


def test_render_corrected_call_nested_key_that_shares_a_core_name_is_renamed() -> None:
    """A key nested in the old args (not top-level) keeps its nested meaning."""
    new = render_corrected_call(
        "edit",
        {"kind": "paper", "id": "pa1", "args": {"reason": "typo"}},
        top_level=("kind", "id", "args"),
    )
    old = _legacy_render_corrected_call(
        "edit",
        {"kind": "paper", "id": "pa1", "args": {"reason": "typo"}},
        top_level=("kind", "id", "args"),
    )
    assert translate(old) == new
    assert '"args_reason": "typo"' in new
    top = render_corrected_call(
        "edit", {"kind": "paper", "id": "pa1", "reason": "typo"}, top_level=None
    )
    assert '"reason": "typo"' in top and "args_reason" not in top


def test_render_corrected_call_without_kind_or_handle_writes_a_placeholder() -> None:
    text = render_corrected_call("get", {"id": "not a handle"})
    assert _only_call(text)[1] == "<kind>/get"


def test_render_corrected_call_never_raises_on_odd_values() -> None:
    text = render_corrected_call(
        "get", {"kind": "todo", "id": 1, "weird": {1, 2}, "where": Path("/x")}
    )
    assert _only_call(text)[2]["where"] == "/x"


# ── retry_call (the in-flight corrector) ──────────────────────────────────


def test_retry_call_outside_dispatch_renders_the_call_form() -> None:
    text = corrected_call.retry_call("get", kind="checklist", id=1, view="page")
    assert text == 'get {"path": "checklist/get", "id": 1, "view": "page"}'
    assert corrected_call.retry_call() is None


def test_retry_call_in_flight_keeps_filters_and_drops_wrapper_defaults() -> None:
    token = corrected_call.IN_FLIGHT_CALL.set(
        (
            "search",
            "todo",
            {"q": "x", "page": 1, "args": {"under": "me1"}, "tags": ["t:one"]},
        )
    )
    try:
        text = corrected_call.retry_call(view="active")
    finally:
        corrected_call.IN_FLIGHT_CALL.reset(token)
    new = 'search {"t": "todo", "q": "x", "tags": ["t:one"], "under": "me1", "view": "active"}'
    assert text is not None
    tool, path, params = _only_call(text)
    assert (tool, path) == ("search", None)
    assert params["t"] == "todo" and params["under"] == "me1"
    assert params["tags"] == ["t:one"] and params["view"] == "active"
    assert "page" not in params
    assert set(calls.parse(new)[2]) == set(params)


# ── the gripe standing order dedups by parsed call ────────────────────────

_GRIPE_CALL = render_verb("put", "todo", tags=["gripe"], text="<what it showed>")


def _old_call(verb: str, **kwargs: Any) -> str:
    """Old-form call text, built so the call-form codemod leaves it alone.

    The standing order must still recognise a gripe call written in the form
    ``verb(key=literal)`` that skills taught before the cutover.
    """
    return f"{verb}({', '.join(f'{k}={v!r}' for k, v in kwargs.items())})"


@pytest.mark.parametrize(
    "hint",
    [
        _GRIPE_CALL,
        'create {"path": "gripe/put", "text": "x", "id": "gr1"}',
        "file one gripe naming this call",
        _old_call("put", kind="gripe", text="..."),
        render_verb("get", "skill", id="precis-gripe-help"),
        f"report it: {_GRIPE_CALL} (then retry)",
        skill_scope.GENERIC_POINTER,
        translate_text(skill_scope.GENERIC_POINTER).text,
    ],
)
def test_points_at_gripe(hint: str) -> None:
    assert rt_error._points_at_gripe(hint)


@pytest.mark.parametrize(
    "hint",
    [
        render_verb("get", "memory", id="me1"),
        'create {"path": "memory/put", "text": "note"}',
        "try get again",
        "",
    ],
)
def test_does_not_point_at_gripe(hint: str) -> None:
    assert not rt_error._points_at_gripe(hint)


def test_standing_order_is_a_call_in_the_call_form() -> None:
    hint = rt_error._ARG_SHAPE_GRIPE_HINT
    tool, path, params = _only_call(hint[hint.index("create") :])
    assert (tool, path) == ("create", "todo/put")
    assert set(params) == {"text", "tags"}
    assert (
        'create {"path": "todo/put", "tags": ["gripe"], "text": "<what it showed; what the tool did>"}'
    ) in (hint)


def _render(err: Any) -> str:
    return rt_error.ErrorMixin().render_error(err)


def test_standing_order_rides_a_bare_refusal_once() -> None:
    out = _render(BadInput("nope", next="try something else"))
    lines = [x for x in out.splitlines() if "gripe" in x]
    assert len(lines) == 1 and rt_error._ARG_SHAPE_GRIPE_HINT in lines[0]
    assert _render(Unsupported("nope", next=None)).count("gripe") >= 1


def test_standing_order_is_suppressed_by_a_gripe_call_in_either_form() -> None:
    for pointer in (_GRIPE_CALL, _old_call("put", kind="gripe", text="x")):
        out = _render(BadInput("nope", next=[pointer]))
        assert out.count("gripe") == 1, out


@pytest.mark.parametrize("form", ["old", "new"])
def test_read_scope_pointer_dedups_against_the_standing_order(
    form: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GENERIC_POINTER replaces a write hint on a read connection; the standing
    order must not be added next to it, whichever form each is written in."""
    pointer = skill_scope.GENERIC_POINTER
    if form == "new":
        pointer = translate_text(pointer).text
        monkeypatch.setattr(skill_scope, "GENERIC_POINTER", pointer)
    monkeypatch.setattr("precis.runtime.scope.current_scope", lambda: "read")
    write_hint = render_verb("put", "memory", text="note")
    out = _render(BadInput("nope", next=[write_hint]))
    assert pointer in out
    assert rt_error._ARG_SHAPE_GRIPE_HINT not in out
    assert write_hint not in out


# ── dispatch and protocol hint sites ──────────────────────────────────────


def _nexts(err: Exception) -> list[str]:
    nxt = getattr(err, "next", None)
    return [nxt] if isinstance(nxt, str) else list(nxt or [])


def test_prose_alias_collision_names_the_call() -> None:
    class H:
        def put(self, *, text: str | None = None, id: Any = None) -> None: ...

    with pytest.raises(BadInput) as exc:
        rt_dispatch._alias_prose_field(
            cast(Any, H),
            "put",
            "demo",
            {"text": "a", "body": "b"},
        )
    assert exc.value.cause.startswith('create {"path": "demo/put"}: text= and body=')
    assert _nexts(exc.value) == [render_verb("put", "demo", text="...")]
    assert _nexts(exc.value)[0] == 'create {"path": "demo/put", "text": "..."}'


def test_mode_gate_names_the_call() -> None:
    handler: Any = SimpleNamespace(
        spec=SimpleNamespace(modes=("a", "b"), edit_modes=None)
    )
    with pytest.raises(BadInput) as exc:
        PrecisRuntime._validate_mode(handler, "put", "demo", {"mode": "zzz"})
    assert exc.value.cause.startswith('create {"path": "demo/put"} only supports mode=')
    assert _nexts(exc.value)[0] == 'create {"path": "demo/put", "mode": "a"}'
    none_allowed: Any = SimpleNamespace(spec=SimpleNamespace(modes=(), edit_modes=None))
    with pytest.raises(BadInput) as exc2:
        PrecisRuntime._validate_mode(none_allowed, "put", "demo", {"mode": "a"})
    assert _nexts(exc2.value) == [
        'omit mode= — create {"path": "demo/put"} doesn\'t take one'
    ]


def test_ref_kind_with_a_handle_id_names_the_call(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("get", {"kind": "ref", "id": "td504852"})
    assert 'get {"path": "todo/get", "id": "td504852"}' in out
    assert find_old_calls(out.split("next: ")[1]) == []


def test_ref_kind_generic_noun_names_the_typed_paths(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("get", {"kind": "ref", "id": 460128})
    assert 'get {"path": "memory/get", "id": "me123"}' in out
    assert 'get {"path": "todo/get", "id": 12}' in out


def test_missing_kind_on_link_names_the_whole_call(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("link", {"rel": "blocks"})
    assert (
        render_verb(
            "link",
            "<source kind>",
            id="<source id>",
            target="<kind>:<identifier>",
            rel="blocks",
        )
        in out
    )
    assert render_verb("link", None, id="td12", target="todo:34") in out


def test_unsupported_verb_recovery_is_the_call_form(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("edit", {"kind": "handle", "id": "1", "text": "x"})
    assert f"try {render_verb('get', 'handle')}" in out


def test_unknown_kwarg_subject_is_the_call_path(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("get", {"kind": "handle", "id": "1", "bogus": 1})
    assert f"{render_verb('get', 'handle')} does not accept ['bogus']" in out


def test_verb_docstrings_hold_no_old_form_call() -> None:
    from precis.tools import core

    for name in ("get", "search", "put", "edit", "delete", "tag", "link"):
        doc = getattr(core, name).__doc__ or ""
        assert find_old_calls(doc) == [], name
    assert calls.extract(core.get.__doc__ or "")
    assert 'get {"path": "skill/get", "id": "precis-get-help"}' in (
        core.get.__doc__ or ""
    )
