"""A completed copy closes every runtime route into frozen content tables."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content
from psycopg import sql

import precis.content as api
import precis.dispatch as registry
from precis import principal
from precis.config import PrecisConfig
from precis.content.memory import MemoryHandler
from precis.dispatch import Hub, boot
from precis.errors import Denied
from precis.handlers.memory import MemoryHandler as OldMemoryHandler
from precis.kind_gate import Loadability, format_unavailable, gate
from precis.port.runner import Runner
from precis.protocol import KindSpec
from precis.response import Response
from precis.runtime import PrecisRuntime
from precis.runtime.dispatch import _ref_carries_ns
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, register_type

REASON = "not on the new layout yet"


class RecordingCursor:
    """Record statements sent through a cursor, including context-manager use."""

    def __init__(self, cursor: Any, statements: list[str]) -> None:
        self._cursor = cursor
        self._statements = statements

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def __enter__(self) -> RecordingCursor:
        self._cursor.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        return self._cursor.__exit__(*args)

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> RecordingCursor:
        self._statements.append(_statement(query, self._cursor.connection))
        self._cursor.execute(query, *args, **kwargs)
        return self


def _statement(query: Any, connection: psycopg.Connection[Any]) -> str:
    if isinstance(query, sql.Composable):
        return query.as_string(connection)
    if isinstance(query, bytes):
        return query.decode("utf-8")
    return str(query)


class RecordingConnection:
    """Forward the fixture connection while recording both SQL entry points."""

    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self._connection = connection
        self.statements: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        self.statements.append(_statement(query, self._connection))
        return self._connection.execute(query, *args, **kwargs)

    def cursor(self, *args: Any, **kwargs: Any) -> RecordingCursor:
        return RecordingCursor(
            self._connection.cursor(*args, **kwargs), self.statements
        )


@pytest.fixture
def store(store: Store, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield store
    # The store fixture closes its pool after this one: give the real one back.
    monkeypatch.undo()


def _prepare(
    monkeypatch: pytest.MonkeyPatch,
    store: Store,
    connection: Any,
    *,
    enabled: str = "memory",
) -> None:
    """Borrow the existing content fixture and omit unrelated plugin discovery."""
    monkeypatch.setenv("PRECIS_CORE_KINDS", enabled)
    monkeypatch.setenv("PRECIS_DEFAULT_TAGS", "")
    monkeypatch.setenv("PRECIS_SEARCH_TRACES", "0")
    monkeypatch.setattr(
        store, "pool", SimpleNamespace(connection=lambda: nullcontext(connection))
    )
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    monkeypatch.setattr(registry, "_load_plugins", lambda *args, **kwargs: None)


def _boot(store: Store) -> Hub:
    return boot(store=store, embedder=Mock(), boot_writes=False)


def _ledger(connection: psycopg.Connection[Any], *, complete: bool) -> None:
    """Seed the real runner's immutable file identities in the fixture transaction."""
    connection.execute("CREATE SCHEMA IF NOT EXISTS port")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS port.step (step integer PRIMARY KEY, "
        "started timestamptz NOT NULL, finished timestamptz, rows_written bigint, "
        "checksum text NOT NULL)"
    )
    steps = Runner().steps
    for step in steps if complete else steps[:-1]:
        connection.execute(
            "INSERT INTO port.step(step, checksum, started, finished, rows_written) "
            "VALUES (%s, %s, clock_timestamp(), clock_timestamp(), 0)",
            (step.step, step.checksum),
        )


@pytest.mark.db
@pytest.mark.parametrize("complete", [False, True])
def test_the_last_installed_copy_step_decides_activation(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
) -> None:
    _prepare(monkeypatch, store, content_db)
    _ledger(content_db, complete=complete)
    assert api.is_copied(store) is complete


@pytest.mark.db
def test_an_unreadable_copy_ledger_stops_the_boot_instead_of_reading_as_absent(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare(monkeypatch, store, content_db)
    _ledger(content_db, complete=True)

    def denied(self: Runner, connection: psycopg.Connection[Any]) -> bool:
        raise psycopg.errors.InsufficientPrivilege("permission denied for schema port")

    monkeypatch.setattr(Runner, "copied", denied)
    with pytest.raises(RuntimeError, match="precis migrate"):
        api.is_copied(store)


@pytest.mark.db
def test_the_grants_step_lets_service_roles_read_the_ledger_and_nothing_else_in_port(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.modules import grant_service_roles

    _prepare(monkeypatch, store, content_db)
    _ledger(content_db, complete=True)
    for role in ("agent_rw", "agent_ro"):
        content_db.execute(
            sql.SQL(
                "DO $$ BEGIN IF pg_catalog.to_regrole({name}) IS NULL THEN "
                "CREATE ROLE {role} NOLOGIN; END IF; END $$"
            ).format(name=sql.Literal(role), role=sql.Identifier(role))
        )
    content_db.execute("CREATE TABLE port.other (id integer PRIMARY KEY)")
    grant_service_roles(content_db)
    rows = content_db.execute(
        "SELECT r.rolname, "
        "pg_catalog.has_table_privilege(r.rolname, 'port.step', 'SELECT'), "
        "pg_catalog.has_table_privilege(r.rolname, 'port.step', 'INSERT, UPDATE, DELETE'), "
        "pg_catalog.has_table_privilege(r.rolname, 'port.other', 'SELECT') "
        "FROM pg_catalog.pg_roles r WHERE r.rolname IN ('agent_rw', 'agent_ro') "
        "ORDER BY r.rolname"
    ).fetchall()
    assert rows == [("agent_ro", True, False, False), ("agent_rw", True, False, False)]


@pytest.mark.db
@pytest.mark.parametrize("missing", ["schema", "table"])
def test_missing_copy_ledger_is_not_activation(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    _prepare(monkeypatch, store, content_db)
    _ledger(content_db, complete=True)
    if missing == "schema":
        content_db.execute("DROP SCHEMA port CASCADE")
    else:
        content_db.execute("DROP TABLE port.step CASCADE")
    assert not api.is_copied(store)


@pytest.mark.db
def test_an_uncopied_database_loads_the_same_kinds_with_a_false_predicate(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare(monkeypatch, store, content_db, enabled="")
    assert not api.is_copied(store)
    ordinary = _boot(store)
    monkeypatch.setattr(api, "is_copied", lambda store: False)
    unchanged = _boot(store)
    assert ordinary.kinds == unchanged.kinds
    assert ordinary.loadabilities == unchanged.loadabilities
    assert isinstance(unchanged.handler_for("memory"), OldMemoryHandler)


@pytest.mark.db
def test_copied_boot_constructs_only_core_and_content_free_handlers(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare(monkeypatch, store, content_db)
    _ledger(content_db, complete=True)
    probe = Mock(wraps=api.is_copied)
    monkeypatch.setattr(api, "is_copied", probe)
    specs: dict[str, KindSpec] = {}

    def record_spec(spec: KindSpec, **kwargs: Any) -> Loadability:
        specs[spec.kind] = spec
        return gate(spec, **kwargs)

    monkeypatch.setattr("precis.kind_gate.gate", record_spec)
    hub = _boot(store)
    assert hub.copied_database
    probe.assert_called_once_with(store)
    assert isinstance(hub.handler_for("memory"), MemoryHandler)
    old_kinds = {
        kind
        for kind, spec in specs.items()
        if spec.uses_legacy_content and kind != "memory"
    }
    assert {"paper", "todo", "random", "provenance"} <= old_kinds
    for kind in old_kinds:
        assert hub.handler_for(kind) is None
        assert hub.loadabilities[kind] == Loadability(kind, False, REASON)
    content_free = {
        kind for kind, spec in specs.items() if not spec.uses_legacy_content
    }
    assert len(content_free & hub.kinds) >= 2
    assert all(
        not handler.spec.uses_legacy_content or isinstance(handler, MemoryHandler)
        for handler in hub.handlers.values()
    )
    # Repeated accesses consume only the verdict cached at boot.
    hub.handler_for("memory")
    hub.handler_for("paper")
    probe.assert_called_once_with(store)


@pytest.mark.db
def test_empty_core_setting_never_constructs_the_old_memory_handler(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare(monkeypatch, store, content_db, enabled="")
    _ledger(content_db, complete=True)
    old_constructor = Mock(side_effect=AssertionError("old memory constructed"))
    monkeypatch.setattr(OldMemoryHandler, "__init__", old_constructor)
    hub = _boot(store)
    assert "memory" not in hub.handlers
    assert hub.handler_for("memory") is None
    assert not hub.verbs_for("memory")
    assert hub.loadabilities["memory"] == Loadability("memory", False, REASON)
    old_constructor.assert_not_called()


@pytest.mark.db
@pytest.mark.parametrize("as_text", [False, True])
def test_bare_numeric_unavailable_kind_never_queries_frozen_tables(
    store: Store,
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
    as_text: bool,
) -> None:
    register_type(content_db, type="todo", code="td")
    row = content.put("todo", title="Unavailable task", text="Frozen content")
    recording = RecordingConnection(content_db)
    _prepare(monkeypatch, store, recording)
    _ledger(content_db, complete=True)
    hub = _boot(store)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    recording.statements.clear()
    with revision_context(actor=ACTOR):
        body, failed = runtime.dispatch_with_status(
            "get", {"id": str(row.id) if as_text else row.id}
        )
    assert failed and "todo" in body and REASON in body
    assert recording.statements
    assert not any(
        re.search(r"\b(?:refs|chunks)\b", statement, re.IGNORECASE)
        for statement in recording.statements
    ), recording.statements


@pytest.mark.db
def test_unqualified_get_and_search_use_core_and_disclose_unavailable_kinds(
    store: Store,
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = content.put("memory", title="Saffron", text="Saffron knowledge")
    recording = RecordingConnection(content_db)
    _prepare(monkeypatch, store, recording)
    _ledger(content_db, complete=True)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=_boot(store))
    recording.statements.clear()
    with revision_context(actor=ACTOR):
        body, failed = runtime.dispatch_with_status("get", {"id": row.id})
        assert not failed and "Saffron knowledge" in body
        body, failed = runtime.dispatch_with_status(
            "search", {"q": "saffron", "mode": "words"}
        )
        assert not failed and row.handle in body
        assert REASON in body
    assert not any(
        re.search(r"\b(?:refs|chunks)\b", statement, re.IGNORECASE)
        for statement in recording.statements
    ), recording.statements


@pytest.mark.db
@pytest.mark.parametrize("enabled", ["memory", ""])
def test_unavailable_explicit_and_coded_doors_cannot_use_frozen_tables(
    store: Store,
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
    enabled: str,
) -> None:
    register_type(content_db, type="todo", code="td")
    row = content.put("todo", title="Unavailable task", text="Frozen content")
    recording = RecordingConnection(content_db)
    _prepare(monkeypatch, store, recording, enabled=enabled)
    _ledger(content_db, complete=True)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=_boot(store))
    recording.statements.clear()
    requests: list[tuple[str, dict[str, Any]]] = [
        ("get", {"id": row.id}),
        ("get", {"id": row.handle}),
        ("get", {"kind": "todo", "id": row.id}),
        ("get", {"kind": "td", "id": row.id}),
        ("search", {"kind": "todo", "q": "frozen"}),
        ("put", {"kind": "todo", "text": "A task"}),
        ("edit", {"kind": "todo", "id": row.id, "text": {"$ref": "me1"}}),
    ]
    if not enabled:
        requests.extend(
            [
                ("get", {"id": "me1"}),
                ("get", {"kind": "memory", "id": "me1"}),
                ("search", {"q": "frozen"}),
            ]
        )
    with revision_context(actor=ACTOR):
        for verb, arguments in requests:
            body, failed = runtime.dispatch_with_status(verb, arguments)
            assert failed and REASON in body, (verb, arguments, body)
    assert not any(
        re.search(r"\b(?:refs|chunks)\b", statement, re.IGNORECASE)
        for statement in recording.statements
    ), recording.statements


@pytest.mark.db
def test_the_banner_names_each_unavailable_kind_once(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare(monkeypatch, store, content_db)
    _ledger(content_db, complete=True)
    hub = _boot(store)
    banner = format_unavailable(hub.loadabilities)
    assert banner.startswith("Kinds unavailable:")
    for kind, verdict in hub.loadabilities.items():
        if not verdict.loaded:
            assert banner.count(f"{kind} ({verdict.reason})") == 1


def test_undeclared_handler_storage_is_closed_after_a_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    spec = KindSpec(kind="external", title="External", description="A plugin")
    assert spec.uses_legacy_content
    assert gate(spec, disabled=frozenset(), copied_database=True) == Loadability(
        "external", False, REASON
    )


def test_explicit_content_free_handler_passes_the_copied_gate() -> None:
    spec = KindSpec(
        kind="external",
        title="External",
        description="A calculator",
        uses_legacy_content=False,
    )
    assert gate(spec, disabled=frozenset(), copied_database=True).loaded


@pytest.mark.parametrize(
    ("tags", "expected"),
    [(["DREAM:insight"], True), (["topic:insight"], False)],
)
def test_copied_namespace_exemptions_read_current_core_tags(
    monkeypatch: pytest.MonkeyPatch, tags: list[str], expected: bool
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    store = Mock(spec=Store)
    store.get_ref.side_effect = AssertionError("frozen refs read")
    store.tags_for.side_effect = AssertionError("frozen tags read")
    handler = Mock(spec=MemoryHandler)
    handler.records.return_value = [
        SimpleNamespace(type="memory", tags=tags, retired_at=None)
    ]
    hub = SimpleNamespace(
        copied_database=True, store=store, handler_for=lambda kind: handler
    )
    assert _ref_carries_ns(hub, "memory", "me1", "DREAM") is expected
    handler.records.assert_called_once_with("me1", mark=None)
    store.get_ref.assert_not_called()
    store.tags_for.assert_not_called()


def test_unselected_namespace_exemption_has_no_old_table_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    store = Mock(spec=Store)
    store.get_ref.side_effect = AssertionError("frozen refs read")
    store.tags_for.side_effect = AssertionError("frozen tags read")
    hub = SimpleNamespace(copied_database=True, store=store, handler_for=Mock())
    assert not _ref_carries_ns(hub, "memory", "me1", "DREAM")
    hub.handler_for.assert_not_called()
    store.get_ref.assert_not_called()
    store.tags_for.assert_not_called()


@pytest.mark.parametrize("role", ["builder", "generator", "triage"])
@pytest.mark.parametrize("verb", ["put", "edit", "delete", "tag", "link"])
def test_copied_slice_writes_refuse_before_mode_or_target_lookups(
    monkeypatch: pytest.MonkeyPatch, role: str, verb: str
) -> None:
    store = Mock(spec=Store)
    store.get_ref.side_effect = AssertionError("frozen refs read")
    store.links_for.side_effect = AssertionError("frozen links read")
    store.fetch_refs_by_ids.side_effect = AssertionError("frozen refs read")
    runtime = SimpleNamespace(hub=SimpleNamespace(copied_database=True), store=store)
    mode = Mock(side_effect=AssertionError("scope mode read before copied refusal"))
    verdict = Mock(side_effect=AssertionError("legacy slice target lookup"))
    monkeypatch.setattr(principal, "slice_scope_mode", mode)
    monkeypatch.setattr(principal, "slice_scope_verdict", verdict)
    with principal.bind(principal.for_slice("td42j7", role)):
        with pytest.raises(Denied):
            principal.check(runtime, verb, {"kind": "memory", "id": "me1"})
    mode.assert_not_called()
    verdict.assert_not_called()
    store.get_ref.assert_not_called()
    store.links_for.assert_not_called()
    store.fetch_refs_by_ids.assert_not_called()


@pytest.mark.parametrize("verb", ["get", "search"])
def test_copied_slice_reads_do_not_need_old_scope_records(
    monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    mode = Mock(side_effect=AssertionError("scope mode read for a read verb"))
    monkeypatch.setattr(principal, "slice_scope_mode", mode)
    runtime = SimpleNamespace(hub=SimpleNamespace(copied_database=True), store=Mock())
    with principal.bind(principal.for_slice("td42j7", "triage")):
        assert principal.check(runtime, verb, {"kind": "memory", "id": "me1"}) is None
    mode.assert_not_called()


@pytest.mark.parametrize("boundary", ["server", "dispatch"])
def test_copied_triage_boundaries_never_read_frozen_grant_links(
    monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    from mcp import types

    from precis import server, slice_reader_scope, slice_tokens
    from precis.tools import core

    runtime = PrecisRuntime(config=PrecisConfig(), hub=Hub(copied_database=True))
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    monkeypatch.setattr(
        core, "_asgi_scope", lambda ctx: {slice_tokens.SCOPE_GRANT_SCOPE: "triage"}
    )
    lookup = Mock(side_effect=AssertionError("frozen grant links read"))
    monkeypatch.setattr(slice_reader_scope, "fixes_targets", lookup)
    payload = {"kind": "memory", "text": "A claim"}
    if boundary == "server":
        request = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name="create", arguments=payload),
        )
        monkeypatch.setattr(
            server, "_request_calls", lambda request: [("put", payload)]
        )
        refused = server._slice_request_refusal(request, Mock())
        assert refused is not None and REASON in refused
    else:
        with pytest.raises(Denied, match=REASON):
            core._require_slice_grant_scope("put", payload, None)
    lookup.assert_not_called()


def test_unqualified_tool_search_preserves_core_paging_and_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.tools import core

    runtime = PrecisRuntime(config=PrecisConfig(), hub=Hub(copied_database=True))
    monkeypatch.setattr(core, "_runtime", runtime)
    dispatch = Mock(return_value="core result")
    monkeypatch.setattr(core, "_dispatch", dispatch)
    assert core.search(q="saffron", limit=7, mode="both") == "core result"
    assert dispatch.call_args.args == (
        "search",
        {"q": "saffron", "limit": 7, "mode": "both"},
    )


def test_mixed_get_keeps_core_results_around_an_unavailable_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    pool = Mock()
    pool.connection.side_effect = AssertionError("unexpected database read")
    handler = MemoryHandler(pool, actor=ACTOR)
    read = Mock(side_effect=lambda **kwargs: Response(body=f"Read {kwargs['id']}"))
    monkeypatch.setattr(handler, "get", read)
    hub = Hub(copied_database=True, handlers={"memory": handler})
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    body, failed = runtime.dispatch_with_status("get", {"id": ["me1", "td2", "me3"]})
    assert not failed, body
    assert body.index("Read me1") < body.index(REASON) < body.index("Read me3")
    assert read.call_count == 2
    pool.connection.assert_not_called()


@pytest.mark.parametrize("kind", ["source", "SOURCE", " source "])
def test_unported_source_search_never_expands_to_memory(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    handler = MemoryHandler(Mock(), actor=ACTOR)
    search = Mock(side_effect=AssertionError("source search reached memory"))
    monkeypatch.setattr(handler, "search", search)
    runtime = PrecisRuntime(
        config=PrecisConfig(),
        hub=Hub(copied_database=True, handlers={"memory": handler}),
    )
    body, failed = runtime.dispatch_with_status("search", {"kind": kind, "q": "source"})
    assert failed and "paper" in body and "finding" in body and REASON in body
    search.assert_not_called()


def test_copied_transport_does_not_supply_old_store_to_run_or_role_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.tools import core

    store = Mock(spec=Store)
    runtime = PrecisRuntime(
        config=PrecisConfig(), hub=Hub(store=store, copied_database=True)
    )
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    run_probe = Mock(return_value=None)
    role_probe = Mock(return_value=None)
    monkeypatch.setattr(core, "_ctx_run_context", run_probe)
    monkeypatch.setattr(core, "_ctx_principal", role_probe)
    monkeypatch.setattr(
        runtime, "dispatch_with_status", Mock(return_value=("ok", False))
    )
    assert core._dispatch_as_user("get", {"kind": "memory", "id": "me1"}) == "ok"
    run_probe.assert_called_once_with(None, store=None)
    role_probe.assert_called_once_with(None, None, "get")
