"""Every ``precis`` CLI command that reaches the model router binds the
process store first (gr489244; was docs/backlog/cli-bind-store-audit.md).

Unbound, ``budget.meter.active_store()`` is None and every ``live_config``
override reads as "no override", silently: ``precis cast run`` ignored the
operator's live routing that way. The walk is static
(``tests/_cli_router_graph.py``): from each registered command's ``run``
function to the router, statement by statement, demanding a
``bind_store`` (directly, through ``cli._common.bind_process_store`` /
``connect_router_store``, or inside a callee such as ``build_runtime``)
before the first statement that can reach it.
"""

from __future__ import annotations

import types
from contextlib import nullcontext

import pytest

from precis.cli import derive, worker
from precis.cli.main import _build_parser
from precis.cli.registry import commands
from tests import _cli_router_graph as graph

_ALL = commands()


def _entry(module: str, run: str) -> str:
    return f"{module}.{run}"


def _routed() -> list[tuple[str, str]]:
    return [
        (c.name, _entry(c.module, c.run))
        for c in _ALL
        if graph.reaches([_entry(c.module, c.run)], graph.ROUTER_SINKS)
    ]


def test_the_walk_finds_the_known_router_commands() -> None:
    """Guard the guard: a resolver regression that found nothing would pass
    the main test vacuously."""
    names = {name for name, _ in _routed()}
    assert {"derive", "worker"} <= names


def test_a_command_that_routes_before_binding_is_caught() -> None:
    """A direct call to the derive loop would route without a bind."""
    entry = "precis.derive.loop.drain_once"
    assert graph.reaches([entry], graph.ROUTER_SINKS)
    assert graph.unbound_router_call(entry) is not None


@pytest.mark.parametrize(("name", "entry"), _routed(), ids=[n for n, _ in _routed()])
def test_command_binds_store_before_reaching_router(name: str, entry: str) -> None:
    offence = graph.unbound_router_call(entry)
    assert offence is None, (
        f"precis {name}: reaches the model router before binding the store "
        f"(call cli._common.bind_process_store(store) right after Store.connect, "
        f"or connect_router_store for a command with no database work): {offence}"
    )


BOUND = ["route_log", "budget", "settings"]


def _noop(*args, **kwargs):
    return None


@pytest.fixture
def bound(monkeypatch: pytest.MonkeyPatch) -> tuple[object, list[str]]:
    """A fake store, and a log of which router binders received it before close."""
    calls: list[str] = []
    store = types.SimpleNamespace(close=lambda: calls.append("close"))
    for mod in BOUND:
        binder = lambda s, m=mod: calls.append(m if s is store else "other")
        monkeypatch.setattr(f"precis.{mod}.bind_store", binder)
    return store, calls


def test_derive_binds_before_it_drains(bound, monkeypatch) -> None:
    store, calls = bound
    for attr, value in {
        "resolve_dsn": lambda url: "postgresql://unused",
        "with_tcp_keepalive": lambda dsn: dsn,
        "Store": types.SimpleNamespace(connect=lambda dsn: store),
        "is_copied": lambda s: True,
        "Pool": lambda *a, **k: calls.append("pool") or nullcontext(),
        "drain_once": lambda pool, **k: calls.append("drain") or {},
    }.items():
        monkeypatch.setattr(derive, attr, value)
    derive.run(_build_parser(("derive",)).parse_args(["derive", "run", "--once"]))
    assert calls == [*BOUND, "pool", "drain", "close"]


def test_worker_binds_its_store_before_the_loop(bound, monkeypatch) -> None:
    store, calls = bound
    monkeypatch.delenv("PRECIS_WORKER_SERVICES", raising=False)
    for target in (
        "store.migrate.check_schema_at_startup",
        "secrets.adopt_process_store",
        "workers.heartbeat.advertise_boot_id_now",
        "utils.llm.local_serving.release_process_holds",
    ):
        monkeypatch.setattr(f"precis.{target}", _noop)
    for attr in (
        "_attach_db_log_handler",
        "_record_boot_event",
        "host_name",
        "_install_signal_handlers",
        "build_ref_passes",
        "ServiceConfigResolver",
    ):
        monkeypatch.setattr(worker, attr, _noop)
    monkeypatch.setattr(worker, "resolve_dsn", lambda url: "postgresql://unused")
    monkeypatch.setattr(
        worker, "Store", types.SimpleNamespace(connect=lambda dsn: store)
    )
    monkeypatch.setattr(worker, "run_loop", lambda *a, **k: calls.append("loop"))
    argv = ["worker", "--once", "--only", "heartbeat"]
    worker.run(_build_parser(("worker",)).parse_args(argv))
    assert calls == [*BOUND, "loop", "close"]
