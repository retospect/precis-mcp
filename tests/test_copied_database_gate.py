"""A completed copy closes every runtime route into frozen content tables.

The tests that are generic about a core kind run for every kind in the
registry; where one needs a second kind it takes a fixed partner, so a new kind
is covered with no edit here and a kind landing changes no other kind's test.
A kind that is registered but not yet served (see ``kind_state``) has its own
state asserted where a test is about the old-to-core swap.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from psycopg import sql

import precis.content as api
from precis import principal
from precis.config import PrecisConfig
from precis.content import registry
from precis.dispatch import Hub
from precis.errors import Denied
from precis.kind_gate import Loadability, format_unavailable, gate
from precis.mcpd import _inventory as inventory
from precis.mcpd.kinds import KINDS
from precis.port.runner import Runner
from precis.protocol import KindSpec
from precis.response import Response
from precis.runtime import PrecisRuntime
from precis.runtime.dispatch import _ref_carries_ns
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import (
    ACTOR,
    NOT_ON_NEW_LAYOUT,
    RecordingConnection,
    assert_no_old_tables,
    boot_hub,
    check_declared,
    copied_ledger,
    kind_state,
    old_handler,
    prepare_boot,
    seed_for,
    seed_words,
)

#: Every core kind the registry finds, in sorted order; the only registry work
#: done at import.
CORE_KINDS = sorted(registry.entries())
#: The kind the tests that are not about a kind serve; fixed, not CORE_KINDS[0].
FIRST = "memory"


def partner_of(kind: str) -> str:
    # Fixed on purpose, not the next kind in sorted order: a kind landing must
    # never change what another kind's test means.
    return "todo" if kind == "memory" else "memory"


def code_of(kind: str) -> str:
    return registry.entries()[kind].code


@pytest.fixture
def store(store: Store, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield store
    # The store fixture closes its pool after this one: give the real one back.
    monkeypatch.undo()


@pytest.mark.db
@pytest.mark.parametrize("complete", [False, True])
def test_the_last_installed_copy_step_decides_activation(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
) -> None:
    prepare_boot(monkeypatch, store, content_db, enabled=FIRST)
    copied_ledger(content_db, complete=complete)
    assert api.is_copied(store) is complete


@pytest.mark.db
def test_an_unreadable_copy_ledger_stops_the_boot_instead_of_reading_as_absent(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare_boot(monkeypatch, store, content_db, enabled=FIRST)
    copied_ledger(content_db)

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

    prepare_boot(monkeypatch, store, content_db, enabled=FIRST)
    copied_ledger(content_db)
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
    prepare_boot(monkeypatch, store, content_db, enabled=FIRST)
    copied_ledger(content_db)
    if missing == "schema":
        content_db.execute("DROP SCHEMA port CASCADE")
    else:
        content_db.execute("DROP TABLE port.step CASCADE")
    assert not api.is_copied(store)


@pytest.mark.db
@pytest.mark.parametrize("kind", CORE_KINDS)
def test_an_uncopied_database_loads_the_same_kinds_with_a_false_predicate(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    if kind_state(kind) == "declared":
        check_declared(kind, store, content_db)
        return
    prepare_boot(monkeypatch, store, content_db, enabled="")
    assert not api.is_copied(store)
    ordinary = boot_hub(store)
    monkeypatch.setattr(api, "is_copied", lambda store: False)
    unchanged = boot_hub(store)
    assert ordinary.kinds == unchanged.kinds
    assert ordinary.loadabilities == unchanged.loadabilities
    assert unchanged.handler_for(kind) is None


@pytest.mark.db
@pytest.mark.parametrize("kind", CORE_KINDS)
def test_copied_boot_constructs_only_core_and_content_free_handlers(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    if kind_state(kind) == "declared":
        check_declared(kind, store, content_db)
        return
    handler_cls = registry.handler_class(kind)
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    prepare_boot(monkeypatch, store, content_db, enabled=kind)
    copied_ledger(content_db)
    probe = Mock(wraps=api.is_copied)
    monkeypatch.setattr(api, "is_copied", probe)
    specs: dict[str, KindSpec] = {}

    def record_spec(spec: KindSpec, **kwargs: Any) -> Loadability:
        specs[spec.kind] = spec
        return gate(spec, **kwargs)

    monkeypatch.setattr("precis.kind_gate.gate", record_spec)
    hub = boot_hub(store)
    assert hub.copied_database
    probe.assert_called_once_with(store)
    assert isinstance(hub.handler_for(kind), handler_cls)
    old_kinds = {
        name
        for name, spec in specs.items()
        if spec.uses_legacy_content and name != kind
    }
    # What must be closed is read from the handler inventory, not from the
    # gate calls this boot happened to make: a kind that boot stopped listing
    # would otherwise leave the set unnoticed.
    expected = registry.BUILTINS - {kind}
    assert partner_of(kind) in expected
    assert expected <= old_kinds
    for name in expected:
        assert hub.handler_for(name) is None
        assert hub.loadabilities[name] == Loadability(name, False, NOT_ON_NEW_LAYOUT)
    assert "provenance" not in hub.kinds
    assert {"handle", "job", "skill", "schema"} <= hub.kinds
    content_free = {
        name for name, spec in specs.items() if not spec.uses_legacy_content
    }
    assert len(content_free & hub.kinds) >= 2
    assert all(
        not handler.spec.uses_legacy_content or isinstance(handler, handler_cls)
        for handler in hub.handlers.values()
    )
    # Repeated accesses consume only the verdict cached at boot.
    hub.handler_for(kind)
    hub.handler_for(sorted(old_kinds)[0])
    probe.assert_called_once_with(store)


@pytest.mark.db
def test_copied_support_calls_validate_arguments_and_batches(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    subtests: Any,
) -> None:
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    prepare_boot(monkeypatch, store, content_db, enabled="memory")
    copied_ledger(content_db)
    hub = boot_hub(store)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    with revision_context(actor=ACTOR):
        for verb, kind, args, expected in (
            ("get", "schema", {"id": "refs", "colum": "meta"}, "colum"),
            ("get", "schema", {"id": []}, "empty"),
            ("get", "job", {"id": []}, "empty"),
            ("get", "handle", {"id": []}, "empty"),
            ("get", "handle", {"id": 13, "__extras__": {"typo": 1}}, "typo"),
            ("put", "handle", {"text": "on", "reason": "x"}, "reason"),
            (
                "get",
                "skill",
                {"id": "precis-link-help", "q": "existing", "family": "get"},
                "family",
            ),
            ("get", "skill", {"q": "find", "category": "missing"}, "category"),
        ):
            with subtests.test(verb=verb, kind=kind, args=args):
                body, failed = runtime.dispatch_with_status(
                    verb, {"kind": kind, **args}
                )
                assert failed and "[error:BadInput]" in body and expected in body, body

        batch, failed = runtime.dispatch_with_status(
            "get", {"kind": "handle", "id": [13, 14]}
        )
        assert not failed, batch
        assert batch == hub.handlers["handle"].get(id=[13, 14]).body
        assert len(batch.splitlines()) == 2


@pytest.mark.db
@pytest.mark.parametrize("kind", CORE_KINDS)
def test_empty_core_setting_never_constructs_the_old_handler(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    if kind_state(kind) == "declared":
        check_declared(kind, store, content_db)
        return
    prepare_boot(monkeypatch, store, content_db, enabled="")
    copied_ledger(content_db)
    old_constructor = Mock(side_effect=AssertionError(f"old {kind} constructed"))
    monkeypatch.setattr(registry.handler_class(kind), "__init__", old_constructor)
    hub = boot_hub(store)
    assert kind not in hub.handlers
    assert hub.handler_for(kind) is None
    assert not hub.verbs_for(kind)
    assert hub.loadabilities[kind] == Loadability(kind, False, NOT_ON_NEW_LAYOUT)
    old_constructor.assert_not_called()


@pytest.mark.db
@pytest.mark.parametrize("as_text", [False, True])
@pytest.mark.parametrize("kind", CORE_KINDS)
def test_bare_numeric_unavailable_kind_never_queries_frozen_tables(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    as_text: bool,
    kind: str,
) -> None:
    if kind_state(kind) == "declared":
        check_declared(kind, store, content_db)
        return
    # ``kind`` is the unavailable one; its fixed partner is served.
    row = seed_for(kind)(content_db)
    recording = RecordingConnection(content_db)
    prepare_boot(monkeypatch, store, recording, enabled=partner_of(kind))
    copied_ledger(content_db)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=boot_hub(store))
    recording.statements.clear()
    with revision_context(actor=ACTOR):
        body, failed = runtime.dispatch_with_status(
            "get", {"id": str(row.id) if as_text else row.id}
        )
    assert failed and kind in body and NOT_ON_NEW_LAYOUT in body
    assert recording.statements
    assert_no_old_tables(recording.statements)


@pytest.mark.db
@pytest.mark.parametrize("kind", CORE_KINDS)
def test_unqualified_get_and_search_use_core_and_disclose_unavailable_kinds(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    if kind_state(kind) == "declared":
        check_declared(kind, store, content_db)
        return
    row = seed_for(kind)(content_db)
    recording = RecordingConnection(content_db)
    prepare_boot(monkeypatch, store, recording, enabled=kind)
    copied_ledger(content_db)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=boot_hub(store))
    recording.statements.clear()
    with revision_context(actor=ACTOR):
        body, failed = runtime.dispatch_with_status("get", {"id": row.id})
        assert not failed and row.handle in body, body
        body, failed = runtime.dispatch_with_status(
            "search", {"q": seed_words(row), "mode": "words"}
        )
        assert NOT_ON_NEW_LAYOUT in body
        if kind == "seal":
            assert row.handle not in body
            body, failed = runtime.dispatch_with_status(
                "search", {"kind": "seal", "q": seed_words(row), "mode": "words"}
            )
        assert not failed and row.handle in body, body
    assert_no_old_tables(recording.statements)


@pytest.mark.db
@pytest.mark.parametrize("serving", [True, False], ids=["served", "none-served"])
@pytest.mark.parametrize("kind", CORE_KINDS)
def test_unavailable_explicit_and_coded_doors_cannot_use_frozen_tables(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    serving: bool,
) -> None:
    if kind_state(kind) == "declared":
        check_declared(kind, store, content_db)
        return
    # ``kind`` is unavailable; with ``serving`` its fixed partner is served,
    # without it no core kind is.
    served = partner_of(kind)
    row = seed_for(kind)(content_db)
    recording = RecordingConnection(content_db)
    prepare_boot(monkeypatch, store, recording, enabled=served if serving else "")
    copied_ledger(content_db)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=boot_hub(store))
    recording.statements.clear()
    served_id = f"{code_of(served)}1"
    requests: list[tuple[str, dict[str, Any]]] = [
        ("get", {"id": row.id}),
        ("get", {"id": row.handle}),
        ("get", {"kind": kind, "id": row.id}),
        ("get", {"kind": code_of(kind), "id": row.id}),
        ("search", {"kind": kind, "q": seed_words(row)}),
        ("put", {"kind": kind, "text": "A record"}),
        ("edit", {"kind": kind, "id": row.id, "text": {"$ref": served_id}}),
    ]
    if not serving:
        requests.extend(
            [
                ("get", {"id": served_id}),
                ("get", {"kind": served, "id": served_id}),
                ("search", {"q": seed_words(row)}),
            ]
        )
    with revision_context(actor=ACTOR):
        for verb, arguments in requests:
            body, failed = runtime.dispatch_with_status(verb, arguments)
            assert failed and NOT_ON_NEW_LAYOUT in body, (verb, arguments, body)
    assert_no_old_tables(recording.statements)


@pytest.mark.db
@pytest.mark.parametrize("kind", CORE_KINDS)
def test_the_banner_names_each_unavailable_kind_once(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    if kind_state(kind) == "declared":
        check_declared(kind, store, content_db)
        return
    prepare_boot(monkeypatch, store, content_db, enabled=kind)
    copied_ledger(content_db)
    hub = boot_hub(store)
    banner = format_unavailable(hub.loadabilities)
    assert banner.startswith("Kinds unavailable:")
    by_reason: dict[str | None, list[str]] = {}
    for name, verdict in hub.loadabilities.items():
        if not verdict.loaded:
            by_reason.setdefault(verdict.reason, []).append(name)
    assert by_reason
    for reason, names in by_reason.items():
        # One group per reason: each of its kinds once, then the reason once.
        assert banner.count(f"{', '.join(sorted(names))} ({reason})") == 1


def test_undeclared_handler_storage_is_closed_after_a_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # About one undeclared plugin kind, not a core kind.
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    spec = KindSpec(kind="external", title="External", description="A plugin")
    assert spec.uses_legacy_content
    assert gate(spec, disabled=frozenset(), copied_database=True) == Loadability(
        "external", False, NOT_ON_NEW_LAYOUT
    )


def test_explicit_content_free_handler_passes_the_copied_gate() -> None:
    # About one content-free plugin kind, not a core kind.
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
    # About memory's DREAM namespace: the kind name is typed on purpose.
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    store = Mock(spec=Store)
    store.get_ref.side_effect = AssertionError("frozen refs read")
    store.tags_for.side_effect = AssertionError("frozen tags read")
    handler = Mock(spec=registry.handler_class("memory"))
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
    # About memory's DREAM namespace: the kind name is typed on purpose.
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    store = Mock(spec=Store)
    store.get_ref.side_effect = AssertionError("frozen refs read")
    store.tags_for.side_effect = AssertionError("frozen tags read")
    hub = SimpleNamespace(copied_database=True, store=store, handler_for=Mock())
    assert not _ref_carries_ns(hub, "memory", "me1", "DREAM")
    hub.handler_for.assert_not_called()
    store.get_ref.assert_not_called()
    store.tags_for.assert_not_called()


@pytest.mark.parametrize("kind", CORE_KINDS)
@pytest.mark.parametrize("role", ["builder", "generator", "triage"])
@pytest.mark.parametrize("verb", ["put", "edit", "delete", "tag", "link"])
def test_copied_slice_writes_refuse_before_mode_or_target_lookups(
    monkeypatch: pytest.MonkeyPatch, role: str, verb: str, kind: str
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
            principal.check(runtime, verb, {"kind": kind, "id": f"{code_of(kind)}1"})
    mode.assert_not_called()
    verdict.assert_not_called()
    store.get_ref.assert_not_called()
    store.links_for.assert_not_called()
    store.fetch_refs_by_ids.assert_not_called()


@pytest.mark.parametrize("kind", CORE_KINDS)
@pytest.mark.parametrize("verb", ["get", "search"])
def test_copied_slice_reads_do_not_need_old_scope_records(
    monkeypatch: pytest.MonkeyPatch, verb: str, kind: str
) -> None:
    mode = Mock(side_effect=AssertionError("scope mode read for a read verb"))
    monkeypatch.setattr(principal, "slice_scope_mode", mode)
    runtime = SimpleNamespace(hub=SimpleNamespace(copied_database=True), store=Mock())
    with principal.bind(principal.for_slice("td42j7", "triage")):
        arguments = {"kind": kind, "id": f"{code_of(kind)}1"}
        assert principal.check(runtime, verb, arguments) is None
    mode.assert_not_called()


@pytest.mark.parametrize("kind", CORE_KINDS)
@pytest.mark.parametrize("boundary", ["server", "dispatch"])
def test_copied_triage_boundaries_never_read_frozen_grant_links(
    monkeypatch: pytest.MonkeyPatch, boundary: str, kind: str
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
    payload = {"kind": kind, "text": "A claim"}
    if boundary == "server":
        request = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name="create", arguments=payload),
        )
        monkeypatch.setattr(
            server, "_request_calls", lambda request: [("put", payload)]
        )
        refused = server._slice_request_refusal(request, Mock())
        assert refused is not None and NOT_ON_NEW_LAYOUT in refused
    else:
        with pytest.raises(Denied, match=NOT_ON_NEW_LAYOUT):
            core._require_slice_grant_scope("put", payload, None)
    lookup.assert_not_called()


def test_unqualified_tool_search_preserves_core_paging_and_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # About the unqualified tool route's paging and modes, not a core kind.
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


@pytest.mark.parametrize("kind", CORE_KINDS)
def test_mixed_get_keeps_core_results_around_an_unavailable_kind(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    if kind_state(kind) == "declared":
        # Nothing routes a request to it, so there is no mixed get to keep.
        assert kind not in KINDS and old_handler(kind) is None
        assert inventory.handler_kinds().get(kind) is None
        return
    # ``kind`` is served; its fixed partner is the unavailable one.
    monkeypatch.setenv("PRECIS_CORE_KINDS", kind)
    pool = Mock()
    pool.connection.side_effect = AssertionError("unexpected database read")
    handler = registry.handler_class(kind)(pool, actor=ACTOR)
    read = Mock(side_effect=lambda **kwargs: Response(body=f"Read {kwargs['id']}"))
    monkeypatch.setattr(handler, "get", read)
    hub = Hub(copied_database=True, handlers={kind: handler})
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    served, unavailable = code_of(kind), code_of(partner_of(kind))
    body, failed = runtime.dispatch_with_status(
        "get", {"id": [f"{served}1", f"{unavailable}2", f"{served}3"]}
    )
    assert not failed, body
    assert (
        body.index(f"Read {served}1")
        < body.index(NOT_ON_NEW_LAYOUT)
        < body.index(f"Read {served}3")
    )
    assert read.call_count == 2
    pool.connection.assert_not_called()


@pytest.mark.parametrize("kind", ["source", "SOURCE", " source "])
def test_unported_source_search_never_expands_to_memory(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # About ``source`` and memory: the kind name is typed on purpose.
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    handler = registry.handler_class("memory")(Mock(), actor=ACTOR)
    search = Mock(side_effect=AssertionError("source search reached memory"))
    monkeypatch.setattr(handler, "search", search)
    runtime = PrecisRuntime(
        config=PrecisConfig(),
        hub=Hub(copied_database=True, handlers={"memory": handler}),
    )
    body, failed = runtime.dispatch_with_status("search", {"kind": kind, "q": "source"})
    assert failed and "paper" in body and "finding" in body
    assert NOT_ON_NEW_LAYOUT in body
    search.assert_not_called()


@pytest.mark.parametrize("kind", CORE_KINDS)
def test_copied_transport_does_not_supply_old_store_to_run_or_role_probes(
    monkeypatch: pytest.MonkeyPatch, kind: str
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
    arguments = {"kind": kind, "id": f"{code_of(kind)}1"}
    assert core._dispatch_as_user("get", arguments) == "ok"
    run_probe.assert_called_once_with(None, store=None)
    role_probe.assert_called_once_with(None, None, "get")
