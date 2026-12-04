"""Hint builders write the call form (S3.6).

``render_corrected_call``, ``corrected_call.retry_call``, the search hint
builder ``_search_call_text`` and the dispatch/protocol hint sites compose a
call from parts through :func:`precis.mcpd.verbcall.render_verb`. The contract
checked here is the one the codemod relies on: for a builder that used to
write ``verb(kind=..., ...)``, ``translate(old text) == new text``, so the
tests the codemod regenerates later say exactly what the builders now emit.

Holds old-form call text on purpose: the ``_legacy_*`` functions are verbatim
copies of the bodies this slice replaced (the reference side of the check).
"""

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
from precis.runtime import search as rt_search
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


def _legacy_search_call_text(
    kind: str | None, args: dict[str, Any], drop: set[str]
) -> str:
    from precis.runtime.dispatch import CORE_PARAMS

    top_level = frozenset(CORE_PARAMS["search"]) - {"kind", "args"}
    resolved = args.get(rt_search.RESOLVED_FACETS_KEY)
    resolved_map = resolved if isinstance(resolved, dict) else {}
    parts = [f"kind={kind!r}"] if kind is not None else []
    nested: dict[str, Any] = {}

    def _emit(k: str, v: Any) -> None:
        if k in top_level:
            parts.append(f"{k}={v!r}")
        else:
            nested[k] = v

    for k, v in args.items():
        if (
            k in drop
            or k.startswith("__")
            or k in resolved_map
            or v is None
            or v in rt_search._PAGE_TOLERATED.get(k, ())
        ):
            continue
        _emit(k, v)
    for channel, origins in resolved_map.items():
        if channel in drop:
            continue
        for ok, ov in origins:
            if ok in drop or ov is None:
                continue
            _emit(ok, ov)
    extras = args.get("__extras__")
    if isinstance(extras, dict):
        for k, v in extras.items():
            if k not in drop and v is not None:
                _emit(k, v)
    if nested:
        parts.append(f"args={nested!r}")
    return f"search({', '.join(parts)})"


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


# ── _search_call_text ─────────────────────────────────────────────────────

_FACETS = {
    "q": "ligand",
    "exclude_ref_ids": [1, 2],
    rt_search.RESOLVED_FACETS_KEY: {"exclude_ref_ids": [("uncited", "dr1")]},
}

SEARCH_CASES: list[tuple[str | None, dict[str, Any], set[str]]] = [
    ("paper", {"q": "x", "scope": "pa1"}, set()),
    (None, {"q": "x"}, set()),
    ("*", {"q": "x", "tags": ["a"]}, set()),
    ("all", {"q": "x"}, set()),
    ("paper,patent", {"q": "x", "sort": "recency"}, set()),
    ("paper", {"q": "x", "sort": "recency", "since": "2026-01-01"}, {"sort"}),
    ("paper", {"q": "x", "page": 1}, set()),
    ("paper", {"q": "x", "page": 2}, set()),
    ("paper", {"q": "x", "__extras__": {"offset": 25}}, set()),
    ("paper", {"q": "x", "__extras__": {"page": 3, "serves": "quest:<id>"}}, set()),
    ("paper", {"q": "x", "page_size": 5, "__extras__": {"offset": 5}}, set()),
    ("paper", dict(_FACETS), set()),
    ("paper", dict(_FACETS), {"uncited"}),
    ("paper", {"q": "x", "__trace": 1, "mode": None}, set()),
    ("paper", {"q": "x", "folder": "tn1", "view": "keywords"}, {"folder"}),
    # a nested key that shares a core name keeps its nested spelling
    ("todo", {"q": "x", "__extras__": {"scope": "abc"}}, set()),
    ("memory", {"q": "x", "view": "reads", "__extras__": {"sort": "reads"}}, set()),
]


@pytest.mark.parametrize(("kind", "args", "drop"), SEARCH_CASES)
def test_search_call_text_matches_translated_legacy(
    kind: str | None, args: dict[str, Any], drop: set[str]
) -> None:
    new = rt_search._search_call_text(kind, args, drop)
    old = _legacy_search_call_text(kind, args, drop)
    assert translate(old) == new
    _assert_new_form(new)


def test_search_call_text_shape() -> None:
    assert (
        rt_search._search_call_text("paper", {"q": "x", "scope": "pa1"}, set())
        == 'search {"t": "paper", "q": "x", "scope": "pa1"}'
    )
    assert rt_search._search_call_text(None, {"q": "x"}, set()) == 'search {"q": "x"}'
    assert rt_search._search_call_text("*", {"q": "x"}, set()) == 'search {"q": "x"}'


def test_search_call_text_resume_offset_stays_an_args_dict() -> None:
    text = rt_search._search_call_text(
        "paper", {"q": "x", "__extras__": {"offset": 25}}, set()
    )
    assert _only_call(text)[2] == {"t": "paper", "q": "x", "args": {"offset": 25}}


def test_search_call_text_names_the_drop() -> None:
    args = {"q": "x", "sort": "recency", "folder": "tn1"}
    text = rt_search._search_call_text("paper", args, {"folder"})
    assert "folder" not in _only_call(text)[2]
    assert _only_call(text)[2]["sort"] == "recency"


# ── the gripe standing order dedups by parsed call ────────────────────────

_GRIPE_CALL = render_verb("put", "gripe", text="<what it showed>")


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
    assert (tool, path) == ("create", "gripe/put")
    assert set(params) == {"text"}
    assert (
        'create {"path": "gripe/put", "text": "<what it showed; what the tool did>"}'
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


def test_default_write_reason_is_the_call_path() -> None:
    with rt_dispatch._write_context("put", "memory", None):
        ctx = rt_dispatch.current_revision_context()
        assert ctx is not None
        assert ctx.reason == 'create {"path": "memory/put"}'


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


def test_parent_alias_collision_names_the_call() -> None:
    kw = {"parent": 1, "parent_id": 2}
    with pytest.raises(BadInput) as exc:
        rt_dispatch._alias_parent_id({"parent_id"}, "put", "todo", kw)
    assert exc.value.cause.startswith('create {"path": "todo/put"}: parent and')
    assert _nexts(exc.value)[0] == 'create {"path": "todo/put", "parent_id": "<N>"}'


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


def _dry_run_hint(cls: type) -> str:
    with pytest.raises(BadInput) as exc:
        rt_dispatch._fold_get_dry_run(
            cast(Any, cls),
            cast(Any, cls).get,
            "demo",
            {"id": "x", "dry_run": True},
            None,
        )
    assert exc.value.cause.startswith('get {"path": "demo/get"} is a read')
    (hint,) = _nexts(exc.value)
    return hint


def test_get_dry_run_refusal_names_the_write_paths() -> None:
    class H:
        def get(self, *, id: Any = None) -> None: ...
        def put(self, *, dry_run: bool = False) -> None: ...
        def edit(self, *, id: Any = None, dry_run: bool = False) -> None: ...
        def delete(self, *, id: Any = None, dry_run: bool = False) -> None: ...

    hint = _dry_run_hint(H)
    assert (
        render_verb("put", "demo", dry_run=True)
        + " (or the demo/edit, demo/delete path)"
    ) in hint
    _assert_new_form(hint)


def test_get_dry_run_refusal_skips_a_put_without_dry_run() -> None:
    class H:
        def get(self, *, id: Any = None) -> None: ...
        def put(self, *, text: str = "") -> None: ...
        def edit(self, *, id: Any = None, dry_run: bool = False) -> None: ...

    hint = _dry_run_hint(H)
    assert render_verb("edit", "demo", id="x", dry_run=True) in hint
    assert "demo/put" not in hint
    _assert_new_form(hint)


def test_get_dry_run_refusal_for_memory_names_each_preview() -> None:
    class H:
        def get(self, *, id: Any = None) -> None: ...

    with pytest.raises(BadInput) as exc:
        rt_dispatch._fold_get_dry_run(
            cast(Any, H),
            H.get,
            "memory",
            {"id": "me5", "dry_run": True},
            None,
        )
    edit_hint, delete_hint, put_hint = _nexts(exc.value)
    assert edit_hint.startswith(
        'create {"path": "memory/edit", "id": "me5", "mode": "find-replace", '
        '"find": "old", "text": "new", "dry_run": true}'
    )
    assert delete_hint.startswith(
        'destroy {"path": "memory/delete", "id": "me5", "dry_run": true}'
    )
    assert put_hint.startswith(
        'create {"path": "memory/put", "text": "...", "title": "...", "dry_run": true}'
    )
    # no id in the call: the placeholder stands in
    with pytest.raises(BadInput) as exc2:
        rt_dispatch._fold_get_dry_run(
            cast(Any, H),
            H.get,
            "memory",
            {"dry_run": True},
            None,
        )
    assert '"id": "<N>"' in _nexts(exc2.value)[0]


def test_facet_refusal_names_a_plain_search(runtime: PrecisRuntime) -> None:
    with pytest.raises(Unsupported) as exc:
        runtime._reject_source_facet_unfiltered_shape(
            {"uncited": "dr1", "view": "dreamable"}
        )
    (hint,) = _nexts(exc.value)
    assert render_verb("search", None, q="<q>", uncited="<uncited>") in hint
    assert 'search {"q": "<q>", "uncited": "<uncited>"}' in hint


def test_edit_id_list_refusals_name_the_per_id_call(
    runtime: PrecisRuntime,
) -> None:
    refuse: Any = SimpleNamespace(edit_id_list="refuse")
    with pytest.raises(BadInput) as exc:
        runtime._dispatch_edit_id_list(
            refuse,
            kind="plaintext",
            kind_was_defaulted=False,
            args={"id": ["a.txt", "b.txt"]},
        )
    assert exc.value.cause.startswith('create {"path": "plaintext/edit"} takes one id=')
    (hint,) = _nexts(exc.value)
    assert 'create {"path": "plaintext/edit", "id": "a.txt"}' in hint
    repeat: Any = SimpleNamespace(edit_id_list="repeat")
    with pytest.raises(Unsupported) as exc2:
        runtime._dispatch_edit_id_list(
            repeat,
            kind="todo",
            kind_was_defaulted=False,
            args={"id": [1, 2]},
        )
    assert exc2.value.cause.startswith('create {"path": "todo/edit"} with an id list')
    assert 'create {"path": "todo/edit", "id": 1}' in _nexts(exc2.value)[0]


def test_unresolved_handle_errors_name_new_form_calls(
    runtime_with_store: PrecisRuntime,
) -> None:
    # A store-backed runtime: the hint names a search only for a kind the hub
    # serves, and the stateless runtime serves none.
    runtime = runtime_with_store
    err = runtime._unresolved_record_handle_error("paper", "pa900009", 900009)
    assert _nexts(err) == ['search {"t": "paper", "q": "..."} to find existing']
    chunk = runtime._unresolved_chunk_handle_error("pc900009", "paper", 900009)
    (hint,) = _nexts(chunk)
    assert 'search {"t": "paper", "q": "..."}' in hint


def test_ref_kind_with_a_handle_id_names_the_call(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("get", {"kind": "ref", "id": "td504852"})
    assert 'get {"path": "todo/get", "id": "td504852"}' in out
    assert find_old_calls(out.split("next: ")[1]) == []


def test_ref_kind_generic_noun_names_the_typed_paths(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("get", {"kind": "ref", "id": 460128})
    assert 'get {"path": "paper/get", "id": "pa123"}' in out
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


def test_eye_batch_hints_name_the_call() -> None:
    from precis.protocol import Handler

    class H(Handler):
        pass

    h = object.__new__(H)
    object.__setattr__(h, "spec", SimpleNamespace(kind="demo"))
    with pytest.raises(BadInput) as exc:
        h._eye_combined([], extent="fisheye", q=None, ring=None)
    assert _nexts(exc.value) == [
        render_verb("get", "demo", id=["<id>", "<id>"], extent="fisheye")
    ]
    with pytest.raises(BadInput) as exc2:
        h._eye_combined(["a", "b"], extent="kwd", q="g", ring=None)
    assert _nexts(exc2.value) == [
        'get {"path": "demo/get", "id": "a", "extent": "kwd", "q": "g"}'
    ]


# ── the verb docstrings (agent-visible) ───────────────────────────────────


def test_verb_docstrings_hold_no_old_form_call() -> None:
    from precis.tools import core

    for name in ("get", "search", "put", "edit", "delete", "tag", "link"):
        doc = getattr(core, name).__doc__ or ""
        assert find_old_calls(doc) == [], name
    assert calls.extract(core.get.__doc__ or "")
    assert 'get {"path": "skill/get", "id": "precis-get-help"}' in (
        core.get.__doc__ or ""
    )
