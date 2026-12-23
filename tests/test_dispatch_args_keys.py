"""Declared arguments on the handlers shipped by the Memory and Factory host."""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
import textwrap
from collections.abc import Callable
from importlib.metadata import entry_points
from typing import Any

import pytest

import precis.handlers as handlers_pkg
from precis.errors import BadInput
from precis.protocol import ArgsSpec, Handler, UndeclaredArgsKey
from precis.runtime import PrecisRuntime
from tests import test_content_runtime

content_runtime = test_content_runtime.runtime


def _handler_class(runtime: PrecisRuntime, kind: str) -> type[Handler]:
    return type(runtime.hub.handlers[kind])


def _call(runtime: PrecisRuntime, kind: str, verb: str, extras: dict) -> str:
    return runtime.dispatch(verb, {"kind": kind, "__extras__": extras})


def _load_kind_classes() -> dict[str, type[Handler]]:
    out: dict[str, type[Handler]] = {}
    for mod in pkgutil.iter_modules(handlers_pkg.__path__):
        m = importlib.import_module(f"precis.handlers.{mod.name}")
        for _, cls in inspect.getmembers(m, inspect.isclass):
            spec = cls.__dict__.get("spec")
            if issubclass(cls, Handler) and spec is not None:
                out[spec.kind] = cls
    # Plugin packages register through the ``precis.handlers`` entry point.
    for ep in entry_points(group="precis.handlers"):
        cls = ep.load()
        if inspect.isclass(cls) and issubclass(cls, Handler):
            out[cls.spec.kind] = cls
    return out


_KIND_CLASS = _load_kind_classes()


# Share discovery across the declaration check and parametrized tests so
# every passthrough verb receives coverage as soon as it is added.
PASSTHROUGH = sorted(
    (kind, verb)
    for kind, cls in _KIND_CLASS.items()
    for verb in ("get", "put", "edit", "search", "delete")
    if (fn := cls.__dict__.get(verb)) is not None
    and "args" in inspect.signature(fn).parameters
)


@pytest.mark.parametrize(("kind", "verb"), PASSTHROUGH)
def test_junk_args_key_rejected_naming_accepted_keys(
    runtime_with_store: PrecisRuntime, kind: str, verb: str
) -> None:
    if runtime_with_store.hub.handler_for(kind) is None:
        # Gated out in this build (e.g. pathway without autocatpath on CI).
        pytest.skip(f"kind {kind!r} disabled in this build")
    out = _call(runtime_with_store, kind, verb, {"zz_bogus_key": 1})
    assert "[error:BadInput]" in out, out
    assert f"not accepted by {kind}.{verb}" in out, out
    assert "zz_bogus_key" in out
    cls = _handler_class(runtime_with_store, kind)
    for key in cls.ARGS_KEYS[verb]:
        assert key in out, f"accepted key {key!r} missing from error: {out}"


def _declared_cases() -> list[tuple[str, str, str]]:
    # Static import-time view of the declarations (no runtime needed).
    cases: list[tuple[str, str, str]] = []
    for kind, verb in PASSTHROUGH:
        cls = _KIND_CLASS[kind]
        cases.extend((kind, verb, k) for k in sorted(cls.ARGS_KEYS.get(verb, ())))
    return cases


@pytest.mark.parametrize(("kind", "verb", "key"), _declared_cases())
@pytest.mark.nightly(
    reason="133 s at run 42354225792 (me580555, gate-s2): tests >=30 s run on the nightly FULL shape (the gate's soak also deselects -m 'not nightly'), off the 5-minute gate"
)
def test_declared_args_key_not_rejected(
    runtime_with_store: PrecisRuntime, kind: str, verb: str, key: str
) -> None:
    if runtime_with_store.hub.handler_for(kind) is None:
        # Disabled kinds answer Unsupported, which would pass vacuously.
        pytest.skip(f"kind {kind!r} disabled in this build")
    out = _call(runtime_with_store, kind, verb, {key: 1})
    assert f"not accepted by {kind}.{verb}" not in out, out


def test_every_args_passthrough_verb_declares_its_keys() -> None:
    """A new ``args: dict`` verb without ``ARGS_KEYS`` fails here, loudly."""
    for kind, verb in PASSTHROUGH:
        cls = _KIND_CLASS[kind]
        assert verb in cls.ARGS_KEYS, (
            f"{cls.__name__}.{verb} declares args but ARGS_KEYS lacks it"
        )


def test_args_keys_derive_from_args_spec() -> None:
    """Every ``ARGS_KEYS`` is built from the class's ``ARGS`` specs; none is
    a hand-written frozenset that can drift from them."""
    for kind, cls in _KIND_CLASS.items():
        if "ARGS" in cls.__dict__:
            assert {v: s.keys for v, s in cls.ARGS.items()} == cls.ARGS_KEYS, kind
        else:
            assert "ARGS_KEYS" not in cls.__dict__, f"{kind}: ARGS_KEYS without ARGS"


def test_args_view_rejects_undeclared_reads() -> None:
    view = ArgsSpec({"a": int, "b": str}).view({"a": 1}, "x.get args=")
    assert view["a"] == 1
    assert view.get("b") is None
    assert "b" not in view
    assert dict(view) == {"a": 1}
    for read in (
        lambda: view["c"],
        lambda: view.get("c"),
        lambda: "c" in view,
        lambda: view.pop("c", None),
        lambda: view.setdefault("c", 1),
    ):
        with pytest.raises(UndeclaredArgsKey):
            read()


def _is_args_expr(node: ast.AST, names: set[str]) -> bool:
    """Whether ``node`` evaluates to the args dict or an ``x or {}`` fallback
    on it — ``(args or {}).get('k')`` reads the same vocabulary
    (gr531204)."""
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return any(_is_args_expr(v, names) for v in node.values)
    return False


def _args_names(fn: ast.AST, name: str) -> set[str]:
    """``name`` plus locals bound to it or to ``name or {}`` —
    ``a = args or {}`` then ``'k' in a`` is a read all the same."""
    names = {name}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and _is_args_expr(node.value, names):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and _is_args_expr(node.value, names)
            and isinstance(node.target, ast.Name)
        ):
            names.add(node.target.id)
    return names


def _literal_args_reads(fn: ast.AST, name: str = "args") -> set[str]:
    """String literals a function body reads from its ``name`` parameter."""
    names = _args_names(fn, name)
    out: set[str] = set()
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("get", "pop")
            and _is_args_expr(node.func.value, names)
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            out.add(node.args[0].value)
        elif (
            isinstance(node, ast.Subscript)
            and _is_args_expr(node.value, names)
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            out.add(node.slice.value)
        elif (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)
            and any(isinstance(op, ast.In | ast.NotIn) for op in node.ops)
            and any(_is_args_expr(c, names) for c in node.comparators)
        ):
            out.add(node.left.value)
    return out


def _fn_node(fn: Callable[..., Any]) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(inspect.unwrap(fn))))
    except (OSError, TypeError):
        return None
    node = tree.body[0]
    return node if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) else None


def _reads_following_helpers(
    cls: type[Handler], fn: Callable[..., Any], name: str, seen: set[object]
) -> set[str]:
    """Literal keys read from ``name`` in ``fn`` and in every ``self.m(...)``
    / module-level helper it hands the whole dict to (``op='order'`` lives in
    ``_op_order(ref, args)``, not in ``put`` itself)."""
    node = _fn_node(fn)
    if node is None or (fn, name) in seen:
        return set()
    seen.add((fn, name))
    out = _literal_args_reads(node, name)
    module = inspect.getmodule(fn)
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        callee: object = None
        offset = 0
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in ("self", "cls")
        ):
            callee = inspect.getattr_static(cls, func.attr, None)
            offset = 0 if isinstance(callee, staticmethod) else 1
            callee = getattr(callee, "__func__", callee)
        elif isinstance(func, ast.Name) and module is not None:
            callee = getattr(module, func.id, None)
        if not inspect.isfunction(callee):
            continue
        params = list(inspect.signature(callee).parameters)
        passed: list[str] = []
        names = _args_names(node, name)
        for i, a in enumerate(call.args):
            if _is_args_expr(a, names) and i + offset < len(params):
                passed.append(params[i + offset])
        passed += [
            kw.arg for kw in call.keywords if kw.arg and _is_args_expr(kw.value, names)
        ]
        for p in passed:
            out |= _reads_following_helpers(cls, callee, p, seen)
    return out


@pytest.mark.parametrize(("kind", "verb"), PASSTHROUGH)
def test_verb_body_reads_only_declared_keys(kind: str, verb: str) -> None:
    """A literal ``args.get('k')`` / ``args['k']`` / ``'k' in args`` in the
    verb body, or in a helper the verb passes the whole dict to, must be a
    declared key (the static half of ``ArgsView``)."""
    cls = _KIND_CLASS[kind]
    reads = _reads_following_helpers(cls, cls.__dict__[verb], "args", set())
    undeclared = reads - cls.ARGS_KEYS[verb]
    assert not undeclared, f"{kind}.{verb} reads undeclared args keys {undeclared}"


def test_undeclared_args_key_is_badinput_envelope() -> None:
    """gr531204: an ARGS-spec gap renders ``[error:BadInput]`` naming the
    accepted keys, not ``[error:Internal]``."""
    assert issubclass(UndeclaredArgsKey, BadInput)
    assert issubclass(UndeclaredArgsKey, KeyError)
    err = UndeclaredArgsKey("probe", options=["level", "layers"], next="retry")
    assert isinstance(err, KeyError)
    s = str(err)
    assert "probe" in s and "level" in s and "retry" in s


@pytest.mark.db
@pytest.mark.parametrize(
    "key, value",
    [
        ("queries", ["x"]),
        ("answers", ["y"]),
        ("id_min", 5),
        ("id_max", 9),
        ("batch", [{"key": "a", "q": "x"}]),
        ("scope", "me1"),
    ],
)
def test_memory_search_refuses_unsupported_arguments_by_name(
    content_runtime: PrecisRuntime, key: str, value: object
) -> None:
    """A search must never silently discard a caller's constraints."""
    for extra in ({key: value}, {"__extras__": {key: value}}):
        body, failed = content_runtime.dispatch_with_status(
            "search", {"kind": "memory", **extra}
        )
        assert failed and "BadInput" in body and key in body, body


@pytest.mark.db
def test_memory_search_with_declared_arguments(content_runtime: PrecisRuntime) -> None:
    """Exercise pagination and filters together on the installed Content handler."""
    _, failed = content_runtime.dispatch_with_status(
        "search",
        {"kind": "memory", "tags": ["topic:no-hit"], "limit": 1, "offset": 1},
    )
    assert not failed
