"""Content's generated tools, selection and native arguments through the host.

Every test that is generic about a core kind is parametrized over the registry
(``sorted(registry.entries())``), so a new kind is covered with no edit here.
"""

from __future__ import annotations

import itertools
import json
import logging
import runpy
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from mcp_dispatch import Plugin
from mcp_dispatch.registry import Registry
from mcp_dispatch_pg import Content

import precis.content.kinds as kinds_package
from precis.config import PrecisConfig
from precis.content import registry
from precis.content.handler import ContentHandler
from precis.dispatch import Hub
from precis.mcpd import _inventory as inventory
from precis.mcpd.host import Host, build_dispatch
from precis.mcpd.kinds import all_kinds
from precis.protocol import Response
from precis.runtime import PrecisRuntime
from precis.testing.content import (
    ACTOR,
    check_wrapper,
    core_wrapper,
    modules_on_path,
    old_handler,
)
from tests.test_content_runtime import runtime as runtime

_logger = logging.getLogger(__name__)

GENERATOR = Path(__file__).resolve().parents[1] / "scripts/gen_mcpd_wrappers.py"

#: Every core kind the registry finds; a new kind joins each test below. This
#: is the only registry work done at import: nothing here imports a kind.
CORE_KINDS = sorted(registry.entries())

EXAMPLE = '''"""A throwaway kind: this module is all that says it exists."""

from precis.content.handler import ContentHandler
from precis.protocol import KindSpec


class ExampleHandler(ContentHandler):
    """A record with one writable data key and no data docs."""

    type = "example"
    code = "zw"
    data_keys = frozenset({"detail"})
    spec = KindSpec(
        kind=type,
        uses_legacy_content=False,
        title="Example",
        description="A throwaway kind.",
        supports_get=True,
        supports_put=True,
        supports_edit=True,
        supports_search=True,
        supports_search_hits=True,
        supports_tag=True,
        supports_link=True,
        supports_delete=True,
        views=ContentHandler.get_views,
        edit_modes=ContentHandler.edit_modes,
        note_like=True,
        is_numeric=True,
        supports_chunk_selectors=False,
    )
'''


#: Every verb a core wrapper may offer; a handler supports some of them.
VERBS = ("get", "search", "put", "edit", "delete", "tag", "link")

#: Call arguments the retired routes took; a kind may store data under one.
RETIRED_ARGUMENTS = frozenset(
    {"extent", "page_size", "dry_run", "reason", "superseded_by"}
)


def partner_of(kind: str) -> str:
    """The second kind a test needs, fixed on purpose.

    It is not the next kind in sorted order: a kind landing must never change
    what another kind's test means.
    """
    return "todo" if kind == "memory" else "memory"


def _supported(kind: str) -> tuple[str, ...]:
    return inventory.supported_verbs(registry.handler_class(kind))


def _action(kind: str, verb: str) -> Any:
    """The generated wrapper's action for ``verb``, or None where it has none."""
    wrapper = core_wrapper(kind).WRAPPER
    package = Registry(builtin_skills=False).register(kind, wrapper)
    return package.search if verb == "search" else package.actions.get(verb)


def _importable() -> dict[str, type[ContentHandler]]:
    """The registered kinds whose handler imports; one that does not fails its
    own cases (every test that names it), not the tests that name no kind."""
    found: dict[str, type[ContentHandler]] = {}
    for kind in registry.entries():
        try:
            found[kind] = registry.handler_class(kind)
        except Exception:
            # Importing a kind module runs its code, which can raise anything;
            # the failure is that kind's own, logged here with its traceback.
            _logger.exception("kind module for %r failed to import", kind)
            continue
    return found


def test_inventory_discovers_registered_content_classes() -> None:
    """The whole inventory is the registry's kinds. A kind that cannot be
    imported is left to its own case below, so this test names no kind and
    fails for no single kind's fault."""
    found = _importable()
    assert inventory.content_kinds() == registry.entries().keys()
    assert inventory.content_handlers(found) == found
    if found.keys() == registry.entries().keys():
        assert inventory.content_handlers() == found


@pytest.mark.parametrize("kind", CORE_KINDS)
def test_the_old_inventory_holds_a_different_class_where_it_holds_one(
    kind: str,
) -> None:
    assert inventory.content_handlers([kind]) == {kind: registry.handler_class(kind)}
    old = inventory.handler_kinds().get(kind)
    assert (old is None) == (old_handler(kind) is None)
    if old is not None:
        assert old is not registry.handler_class(kind)


def test_another_content_kind_uses_the_same_generator(tmp_path: Path) -> None:
    with modules_on_path(kinds_package, tmp_path / "kinds", {"example": EXAMPLE}):
        cls = registry.handler_class("example")
        assert "example" in registry.entries()
        assert inventory.content_handlers(["example"]) == {"example": cls}
        assert inventory.runtime_keys(cls, "search") == {}
        generate = runpy.run_path(str(GENERATOR))["main"]
        arguments = ["--core", "--kind", "example", "--out", str(tmp_path / "out")]
        assert generate(arguments) == 0
        text = (tmp_path / "out" / "example_core.py").read_text(encoding="utf-8")
        assert "detail: Any = None" in text
        assert "Accepted: summary, keywords, full." in text
        assert 'Literal["summary", "keywords", "full", "index"]' not in text
        assert "TODO(mcpd)" not in text
        assert generate([*arguments, "--check"]) == 0


@pytest.mark.parametrize("kind", CORE_KINDS)
def test_content_wrapper_parity_in_both_directions(kind: str) -> None:
    check_wrapper(kind, registry.handler_class(kind))


#: The switch settings the selection is checked under: none, each kind alone,
#: every pair, and all. With three kinds that is all eight subsets; pairs are
#: what catch a selector that turns on a kind nobody named.
SETTINGS = [
    "",
    *CORE_KINDS,
    *(",".join(pair) for pair in itertools.combinations(CORE_KINDS, 2)),
    ",".join(CORE_KINDS),
]


def test_the_selection_settings_cover_every_pair_of_kinds() -> None:
    chosen = {frozenset(filter(None, setting.split(","))) for setting in SETTINGS}
    assert frozenset() in chosen and frozenset(CORE_KINDS) in chosen
    for pair in itertools.combinations(CORE_KINDS, 2):
        assert frozenset(pair) in chosen
    for kind in CORE_KINDS:
        assert frozenset({kind}) in chosen
    if len(CORE_KINDS) == 3:
        assert len(chosen) == 8


@pytest.mark.parametrize("enabled", list(dict.fromkeys(SETTINGS)))
def test_registration_selects_each_kinds_storage_surface(
    enabled: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", enabled)
    monkeypatch.setattr("precis.mcpd.kinds.plugin_kinds", lambda: {})
    chosen = set(enabled.split(","))
    selected = all_kinds()
    served = build_dispatch().registry
    for kind in CORE_KINDS:
        if kind not in registry.BUILTINS or kind not in chosen:
            assert kind not in selected, (kind, enabled)
            continue
        expected = core_wrapper(kind).WRAPPER
        assert selected[kind] is expected, (kind, enabled)
        package = served.package(kind)
        assert package.actions["get"].fn.__module__ == expected.__module__, kind


@pytest.mark.parametrize("kind", CORE_KINDS)
def test_generator_checks_completed_content_artifacts(
    kind: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    generate = runpy.run_path(str(GENERATOR))["main"]
    arguments = ["--core", "--kind", kind, "--out", str(tmp_path)]
    assert generate(arguments) == 0
    committed = Path(core_wrapper(kind).__file__)
    path = tmp_path / committed.name
    actual = committed.read_text(encoding="utf-8")
    assert path.read_text(encoding="utf-8") == actual
    assert generate([*arguments, "--check"]) == 0
    # Every generated wrapper holds this line; changing it makes the file stale.
    line = "RENAMES: dict[str, dict[str, str]] = {}"
    stale = actual.replace(line, "RENAMES: dict[str, dict[str, str]] = {'x': {}}")
    assert stale != actual
    path.write_text(stale, encoding="utf-8")
    assert generate([*arguments, "--check"]) == 1
    assert "generated Content wrapper is stale" in capsys.readouterr().out


#: Every (kind, verb) pair; a verb the handler lacks is checked as absent.
PAIRS = list(itertools.product(CORE_KINDS, VERBS))
PAIR_IDS = [f"{kind}-{verb}" for kind, verb in PAIRS]


def _data(handler: type[ContentHandler], value: Any) -> dict[str, Any]:
    return {key: value for key in sorted(handler.data_keys)}


def calls(kind: str) -> dict[str, dict[str, Any]]:
    """Each public door's arguments for ``kind``, from what the kind declares.

    The doors exercise names that used to be rewritten, rejected or defaulted
    by the old tool route; include null, false, zero, objects and lists.
    """
    handler = registry.handler_class(kind)
    code = registry.entries()[kind].code
    first, second = f"{code}12", f"{code}13"
    index = "index" in handler.search_views()
    view = "fisheye" if "fisheye" in handler.get_views else handler.get_views[0]
    keys = sorted(handler.data_keys)
    changed = {keys[0]: {"value": 0}} if keys else {}
    return {
        "get": {"id": first, "view": view, "depth": 2, "limit": 3, "mark": None},
        "search": {
            "q": "claim",
            "mode": " WORDS ",
            "limit": 2,
            "offset": 0,
            "without": ["project:old"],
            "view": "index" if index else "summary",
        },
        "put": {"id": "me12", "level": "human", "expect": "1" * 64}
        if kind == "seal"
        else {
            "text": "A claim",
            "tags": ["SPACE:repo-dev"],
            **_data(handler, None),
        },
        "edit": {"id": first, "old": "old", "new": "new", **changed},
        "tag": {
            "id": [first, second],
            "add": ["project:new"],
            "remove": ["project:old"],
        },
        "link": {
            "id": first,
            "relation": "cites",
            "target": 13,
            "remove": False,
            "note": "evidence",
        },
        "delete": {"id": first, "replaced_by": second, "restore": False},
    }


def nulls(kind: str) -> dict[str, dict[str, Any]]:
    """Each door's optional arguments passed as explicit nulls."""
    handler = registry.handler_class(kind)
    first = f"{registry.entries()[kind].code}12"
    return {
        "get": {"id": first, "view": None, "mark": None},
        "search": {"q": None, "mode": None, "since": None, "where": None},
        "put": {
            "id": "me12",
            "level": "human",
            "expect": "1" * 64,
            "vendor": None,
            "model": None,
            "text": None,
        }
        if kind == "seal"
        else {"text": "body", "title": None, "meta": None, **_data(handler, None)},
        "edit": {"id": first, "text": "body", "title": None, "meta": None},
        "tag": {"id": first, "add": ["test"], "remove": None},
        "link": {"id": first, "target": 13, "relation": "cites", "note": None},
        "delete": {"id": first, "replaced_by": None},
    }


TOOLS = {"get": "get", "search": "search", "delete": "destroy"}


def execute(host: Host, kind: str, verb: str, args: dict[str, Any]) -> Any:
    tool = TOOLS.get(verb, "create")
    route = {"t": kind} if verb == "search" else {"path": f"{kind}/{verb}"}
    return host.execute(tool, {**route, **args})


def _mocked_route(
    kind: str, verb: str, arguments: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The typed route hands ``arguments`` to the kind's handler door untouched."""
    from precis.tools import core

    monkeypatch.setenv("PRECIS_CORE_KINDS", kind)
    hub = Hub()
    handler = registry.handler_class(kind)(Mock(), actor=ACTOR)
    handler._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    method = Mock(return_value=Response(body="Reached Content"))
    monkeypatch.setattr(handler, verb, method)
    host = Host(build_dispatch({kind: core_wrapper(kind).WRAPPER}))
    assert execute(host, kind, verb, arguments) == "Reached Content"
    method.assert_called_once_with(**arguments)


@pytest.mark.parametrize(("kind", "verb"), PAIRS, ids=PAIR_IDS)
def test_typed_route_preserves_supplied_content_arguments(
    kind: str, verb: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if verb not in _supported(kind):
        assert _action(kind, verb) is None, (kind, verb)
        return
    _mocked_route(kind, verb, calls(kind)[verb], monkeypatch)


def memory_calls() -> dict[str, dict[str, Any]]:
    """This test is about memory's own semantics (the ``runtime`` fixture serves
    only memory), so its payloads and name are memory's."""
    return {
        **calls("memory"),
        "put": {
            "text": "A claim",
            "tags": ["SPACE:repo-dev"],
            "hook": None,
            "data": {"type": ["arbitrary", 1]},
        },
        "edit": {"id": "me12", "old": "old", "new": "new", "hook": {"value": 0}},
    }


@pytest.mark.db
@pytest.mark.parametrize("verb", VERBS)
def test_typed_doors_reach_real_content_handler(
    verb: str, runtime: PrecisRuntime, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.tools import core

    if verb not in _supported("memory"):
        assert _action("memory", verb) is None
        return
    # About memory: the runtime fixture and these records are memory's.
    first = content.put("memory", title="First", text="old claim")
    second = content.put("memory", title="Second", text="target claim")
    args = dict(memory_calls()[verb])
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
    host = Host(build_dispatch({"memory": core_wrapper("memory").WRAPPER}))
    answer = execute(host, "memory", verb, args)
    assert isinstance(answer, str), answer
    observed.assert_called_once_with(**args)


@pytest.mark.db
def test_memory_link_pages_replay_through_the_host(
    runtime: PrecisRuntime, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.tools import core

    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    host = Host(build_dispatch({"memory": core_wrapper("memory").WRAPPER}))
    focus = content.put("memory", text="Focus")
    for i in range(10):
        target = content.put(
            "memory", title=f"Target {i} " + "界" * 24, text="Evidence"
        )
        src, dst = (focus, target) if i % 2 else (target, focus)
        content.link(src.id, "cites", dst.id, note="two\nlines")
    first = {"path": "memory/get", "id": focus.handle, "view": "links", "mark": None}
    answer = host.execute("get", first)
    assert isinstance(answer, str), answer
    assert host.execute("get", {**first, "offset": 0}) == answer
    complete = answer.splitlines()
    assert len(complete) == 10
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "400")
    rows: list[str] = []
    request = first
    for _ in complete:
        page = host.execute("get", request)
        assert isinstance(page, str), page
        assert len(page.encode()) <= 400
        edges, more, call = page.partition("\nnext: get ")
        rows.extend(edges.splitlines())
        if not more:
            break
        request = json.loads(call)
        assert request == {**first, "offset": len(rows)}
    assert not more
    assert rows == complete


@pytest.mark.parametrize("kind", CORE_KINDS)
def test_no_legacy_arguments_or_modes_are_advertised(kind: str) -> None:
    wrapper = core_wrapper(kind).WRAPPER
    assert issubclass(wrapper, Plugin)
    package = Registry(builtin_skills=False).register(kind, wrapper)
    data_keys = registry.handler_class(kind).data_keys
    for verb in _supported(kind):
        action = package.search if verb == "search" else package.actions[verb]
        assert action is not None
        # Call arguments only: a kind may store data under a retired name, and
        # that name is then an argument of put and edit alone.
        found = RETIRED_ARGUMENTS.intersection(p.name for p in action.params)
        handler = registry.handler_class(kind)
        if (
            verb == "tag"
            and handler.comment_type is not None
            and handler.tag is ContentHandler.tag
        ):
            # S2 of the surface-on-core scope brought reason= back on the
            # shared tag door of comment kinds (precis.content._reason), and
            # there alone: every other retired name stays refused here.
            found -= {"reason"}
        if verb in ("put", "edit"):
            assert found <= data_keys, (kind, verb, found)
        else:
            assert not found, (kind, verb, found)


@pytest.mark.parametrize("kind", CORE_KINDS)
def test_reason_is_advertised_on_the_tag_door_of_comment_kinds_only(
    kind: str,
) -> None:
    """The one exemption above, from the positive side: reason= is an
    argument of the shared tag door exactly where the kind has a comment type, and
    of no other verb of any kind. A kind's own data key of that name (message
    stores one) is a put/edit field, not this argument, and is skipped."""
    wrapper = core_wrapper(kind).WRAPPER
    package = Registry(builtin_skills=False).register(kind, wrapper)
    handler = registry.handler_class(kind)
    comments = handler.comment_type is not None and handler.tag is ContentHandler.tag
    for verb in _supported(kind):
        if verb in ("put", "edit") and "reason" in handler.data_keys:
            continue
        action = package.search if verb == "search" else package.actions[verb]
        assert action is not None
        advertised = "reason" in {p.name for p in action.params}
        assert advertised is (verb == "tag" and comments), (kind, verb)


def _comment_arguments(kind: str) -> list[tuple[str, dict[str, Any]]]:
    handler = registry.handler_class(kind)
    listing: dict[str, Any] = {"id": "/open", "limit": 2}
    if handler.terminal_statuses:
        listing["offset"] = 4
    return [
        ("get", listing),
        ("put", {"text": "Body"}),
        ("put", {"id": 1, "text": "Comment", "tags": ["STATUS:done"]}),
        ("tag", {"id": 1, "add": ["STATUS:done"]}),
    ]


#: The number of calls ``_comment_arguments`` lists for a kind with comments.
COMMENT_CALLS = 4
COMMENT_CASES = list(itertools.product(CORE_KINDS, range(COMMENT_CALLS)))


@pytest.mark.parametrize(
    ("kind", "index"),
    COMMENT_CASES,
    ids=[f"{kind}-{index}" for kind, index in COMMENT_CASES],
)
def test_typed_comment_kind_route_preserves_its_declared_arguments(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    index: int,
) -> None:
    from precis.tools import core

    if registry.handler_class(kind).comment_type is None:
        # A kind without comments has no comment route to preserve.
        assert len(_comment_arguments(kind)) == COMMENT_CALLS
        return
    verb, arguments = _comment_arguments(kind)[index]
    monkeypatch.setenv("PRECIS_CORE_KINDS", kind)
    hub = Hub()
    handler = registry.handler_class(kind)(Mock(), actor=ACTOR)
    handler._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    method = Mock(return_value=Response(body="Reached Content"))
    monkeypatch.setattr(handler, verb, method)
    host = Host(build_dispatch({kind: core_wrapper(kind).WRAPPER}))
    tool = "get" if verb == "get" else "create"
    assert (
        host.execute(tool, {"path": f"{kind}/{verb}", **arguments}) == "Reached Content"
    )
    method.assert_called_once_with(**arguments)


@pytest.mark.parametrize(("kind", "verb"), PAIRS, ids=PAIR_IDS)
def test_typed_route_preserves_optional_nulls(
    kind: str, verb: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if verb not in _supported(kind):
        assert _action(kind, verb) is None, (kind, verb)
        return
    _mocked_route(kind, verb, nulls(kind)[verb], monkeypatch)
