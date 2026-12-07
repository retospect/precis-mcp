"""Content's generated tools, selection and native arguments through the host."""

from __future__ import annotations

import importlib
import inspect
import runpy
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, get_type_hints
from unittest.mock import Mock

import pytest
from mcp_dispatch import Plugin
from mcp_dispatch.registry import Registry
from mcp_dispatch_pg import Content

from precis.config import PrecisConfig
from precis.content import CORE_HANDLERS
from precis.content.gripe import GripeHandler
from precis.content.handler import ContentHandler
from precis.content.memory import MemoryHandler
from precis.content.todo import TodoHandler
from precis.dispatch import Hub
from precis.mcpd import _inventory as inventory
from precis.mcpd.host import Host, build_dispatch
from precis.mcpd.kinds import KINDS, all_kinds
from precis.mcpd.kinds.gripe import Gripe as LegacyGripe
from precis.mcpd.kinds.gripe_core import Gripe
from precis.mcpd.kinds.memory import Memory as LegacyMemory
from precis.mcpd.kinds.memory_core import Memory
from precis.mcpd.kinds.todo import Todo as LegacyTodo
from precis.mcpd.kinds.todo_core import Todo
from precis.protocol import Response
from precis.runtime import PrecisRuntime
from precis.testing.content import ACTOR
from precis.testing.mcpd_wrapper import assert_wrapper_parity
from tests.test_content_runtime import runtime as runtime

GENERATOR = Path(__file__).resolve().parents[1] / "scripts/gen_mcpd_wrappers.py"


def test_inventory_discovers_registered_content_classes() -> None:
    handlers = inventory.content_handlers()
    assert handlers.keys() == CORE_HANDLERS.keys()
    assert handlers["memory"] is MemoryHandler
    assert handlers["gripe"] is GripeHandler
    assert handlers["todo"] is TodoHandler
    assert inventory.handler_kinds()["memory"] is not MemoryHandler


def test_another_content_kind_uses_the_same_generator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Example(ContentHandler):
        type = "example"
        code = "ex"
        data_keys = frozenset({"detail"})
        spec = replace(MemoryHandler.spec, kind="example", title="Example")

    monkeypatch.setattr(sys.modules[__name__], "Example", Example, raising=False)
    monkeypatch.setitem(CORE_HANDLERS, "example", (__name__, "Example"))
    assert inventory.content_handlers()["example"] is Example
    assert inventory.runtime_keys(Example, "search") == {}
    generate = runpy.run_path(str(GENERATOR))["main"]
    arguments = ["--core", "--kind", "example", "--out", str(tmp_path)]
    assert generate(arguments) == 0
    text = (tmp_path / "example_core.py").read_text(encoding="utf-8")
    assert "detail: Any = None" in text
    assert "Accepted: summary, keywords, full." in text
    assert 'Literal["summary", "keywords", "full", "index"]' not in text
    assert "TODO(mcpd)" not in text
    assert generate([*arguments, "--check"]) == 0


@pytest.mark.parametrize("kind", sorted(CORE_HANDLERS))
def test_content_wrapper_parity_in_both_directions(kind: str) -> None:
    handler = inventory.content_handlers()[kind]
    module = importlib.import_module(f"precis.mcpd.kinds.{kind}_core")
    assert_wrapper_parity(kind, module.WRAPPER, handler)
    package = Registry(builtin_skills=False).register(kind, module.WRAPPER)
    actions = dict(package.actions)
    if package.search:
        actions["search"] = package.search
    assert set(actions) == set(inventory.supported_verbs(handler))
    for verb, action in actions.items():
        args = inventory.argument_set(handler, verb)
        assert {p.name for p in action.params} == args.keys()
        assert list(action.doc.args) == [p.name for p in action.params]
        # Signatures govern shared arguments; declarations enable per-kind
        # data, comments and open listings through the strict catch-alls.
        signature = inspect.signature(getattr(handler, verb))
        declared = {
            name
            for name, param in signature.parameters.items()
            if param.kind is inspect.Parameter.KEYWORD_ONLY
        }
        if verb in ("put", "edit"):
            declared |= handler.data_keys
        if verb == "put" and handler.comment_type is not None:
            declared.add("id")
        if verb == "get" and handler.terminal_statuses:
            declared.add("offset")
        assert args.keys() == declared
        hints = get_type_hints(action.fn)
        for name, arg in args.items():
            if name not in handler.door_choices(verb):
                assert hints[name] == arg.annotation
    assert module.RENAMES == module.EXCLUDED == {}


@pytest.mark.parametrize(
    "enabled",
    [
        "",
        "memory",
        "gripe",
        "todo",
        "memory,gripe",
        "memory,todo",
        "gripe,todo",
        "memory,gripe,todo",
    ],
)
def test_registration_selects_each_kinds_storage_surface(
    enabled: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", enabled)
    monkeypatch.setattr("precis.mcpd.kinds.plugin_kinds", lambda: {})
    expected = Memory if "memory" in enabled else LegacyMemory
    assert all_kinds()["memory"] is expected
    assert KINDS["memory"] is LegacyMemory
    package = build_dispatch().registry.package("memory")
    assert package.actions["get"].fn.__module__ == expected.__module__
    expected_gripe = Gripe if "gripe" in enabled else LegacyGripe
    assert all_kinds()["gripe"] is expected_gripe
    gripe_package = build_dispatch().registry.package("gripe")
    assert gripe_package.actions["get"].fn.__module__ == expected_gripe.__module__
    expected_todo = Todo if "todo" in enabled else LegacyTodo
    assert all_kinds()["todo"] is expected_todo
    assert KINDS["todo"] is LegacyTodo
    todo_package = build_dispatch().registry.package("todo")
    assert todo_package.actions["get"].fn.__module__ == expected_todo.__module__


def test_generator_checks_completed_content_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    generate = runpy.run_path(str(GENERATOR))["main"]
    arguments = ["--core", "--kind", "memory", "--out", str(tmp_path)]
    assert generate(arguments) == 0
    path = tmp_path / "memory_core.py"
    actual = Path(inspect.getfile(Memory)).read_text(encoding="utf-8")
    assert path.read_text(encoding="utf-8") == actual
    assert generate([*arguments, "--check"]) == 0
    path.write_text(
        actual.replace('Literal["replace", "find-replace"]', "str"), encoding="utf-8"
    )
    assert generate([*arguments, "--check"]) == 1
    assert "generated Content wrapper is stale" in capsys.readouterr().out


# Each public door exercises names that used to be rewritten, rejected or
# defaulted by the old tool route. Include null, false, zero, objects and lists.
CALLS: list[tuple[str, dict[str, Any]]] = [
    ("get", {"id": "me12", "view": "fisheye", "depth": 2, "limit": 3, "mark": None}),
    (
        "search",
        {
            "q": "claim",
            "mode": " WORDS ",
            "limit": 2,
            "offset": 0,
            "without": ["project:old"],
            "view": "index",
        },
    ),
    (
        "put",
        {
            "text": "A claim",
            "tags": ["SPACE:repo-dev"],
            "hook": None,
            "data": {"type": ["arbitrary", 1]},
        },
    ),
    ("edit", {"id": "me12", "old": "old", "new": "new", "hook": {"value": 0}}),
    (
        "tag",
        {"id": ["me12", "me13"], "add": ["project:new"], "remove": ["project:old"]},
    ),
    (
        "link",
        {
            "id": "me12",
            "relation": "cites",
            "target": 13,
            "remove": False,
            "note": "evidence",
        },
    ),
    ("delete", {"id": "me12", "replaced_by": "me13", "restore": False}),
]
TOOLS = {"get": "get", "search": "search", "delete": "destroy"}


def execute(host: Host, verb: str, args: dict[str, Any]) -> Any:
    tool = TOOLS.get(verb, "create")
    route = {"t": "memory"} if verb == "search" else {"path": f"memory/{verb}"}
    return host.execute(tool, {**route, **args})


@pytest.mark.parametrize(("verb", "arguments"), CALLS, ids=[v for v, _ in CALLS])
def test_typed_route_preserves_supplied_content_arguments(
    verb: str, arguments: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.tools import core

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    hub = Hub()
    handler = MemoryHandler(Mock(), actor=ACTOR)
    handler._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    method = Mock(return_value=Response(body="Reached Content"))
    monkeypatch.setattr(handler, verb, method)
    host = Host(build_dispatch({"memory": Memory}))
    assert execute(host, verb, arguments) == "Reached Content"
    method.assert_called_once_with(**arguments)


@pytest.mark.db
@pytest.mark.parametrize("verb", inventory.supported_verbs(MemoryHandler))
def test_typed_doors_reach_real_content_handler(
    verb: str, runtime: PrecisRuntime, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.tools import core

    first = content.put("memory", title="First", text="old claim")
    second = content.put("memory", title="Second", text="target claim")
    args = dict(dict(CALLS)[verb])
    if "id" in args:
        args["id"] = [first.handle, second.handle] if verb == "tag" else first.handle
    if verb == "put":
        args["tags"] = ["SPACE:repo-dev", "project:runtime"]
    if verb == "link":
        args["target"] = second.id
    if verb == "delete":
        args["replaced_by"] = second.handle
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    handler = runtime.hub.handler_for("memory")
    observed = Mock(wraps=getattr(handler, verb))
    monkeypatch.setattr(handler, verb, observed)
    host = Host(build_dispatch({"memory": Memory}))
    answer = execute(host, verb, args)
    assert isinstance(answer, str), answer
    observed.assert_called_once_with(**args)


def test_no_legacy_arguments_or_modes_are_advertised() -> None:
    assert issubclass(Memory, Plugin)
    package = Registry(builtin_skills=False).register("memory", Memory)
    for verb in inventory.supported_verbs(MemoryHandler):
        action = package.search if verb == "search" else package.actions[verb]
        assert action is not None
        assert not {
            "extent",
            "page_size",
            "dry_run",
            "reason",
            "superseded_by",
        }.intersection(p.name for p in action.params)


@pytest.mark.parametrize(
    ("verb", "arguments"),
    [
        ("get", {"id": "/open", "limit": 2, "offset": 4}),
        ("put", {"text": "Body"}),
        ("put", {"id": 1, "text": "Comment", "tags": ["STATUS:done"]}),
        ("tag", {"id": 1, "add": ["STATUS:done"]}),
    ],
)
@pytest.mark.parametrize(
    ("kind", "cls", "wrapper"),
    [("gripe", GripeHandler, Gripe), ("todo", TodoHandler, Todo)],
)
def test_typed_comment_kind_route_preserves_its_declared_arguments(
    monkeypatch: pytest.MonkeyPatch,
    verb: str,
    arguments: dict[str, Any],
    kind: str,
    cls: type[ContentHandler],
    wrapper: type[Plugin],
) -> None:
    from precis.tools import core

    monkeypatch.setenv("PRECIS_CORE_KINDS", kind)
    hub = Hub()
    handler = cls(Mock(), actor=ACTOR)
    handler._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    method = Mock(return_value=Response(body="Reached Content"))
    monkeypatch.setattr(handler, verb, method)
    host = Host(build_dispatch({kind: wrapper}))
    tool = "get" if verb == "get" else "create"
    assert (
        host.execute(tool, {"path": f"{kind}/{verb}", **arguments}) == "Reached Content"
    )
    method.assert_called_once_with(**arguments)


@pytest.mark.parametrize(
    ("verb", "arguments"),
    [
        ("get", {"id": "me12", "view": None, "mark": None}),
        ("search", {"q": None, "mode": None, "since": None, "where": None}),
        ("put", {"text": "body", "title": None, "meta": None, "hook": None}),
        ("edit", {"id": "me12", "text": "body", "title": None, "meta": None}),
        ("tag", {"id": "me12", "add": ["test"], "remove": None}),
        ("link", {"id": "me12", "target": 13, "relation": "cites", "note": None}),
        ("delete", {"id": "me12", "replaced_by": None}),
    ],
)
def test_typed_route_preserves_optional_nulls(
    verb: str, arguments: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    test_typed_route_preserves_supplied_content_arguments(verb, arguments, monkeypatch)
