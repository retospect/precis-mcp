"""Tests for ``precis.dispatch`` — the seven-verb registry + boot.

These tests exercise only the registration machinery and the boot
loop's failure semantics; they do not depend on any real handler
being ported yet.
"""

from __future__ import annotations

import logging
from typing import Any

import psycopg
import pytest

from precis.dispatch import (
    PLUGIN_GROUP,
    DuplicateRegistration,
    Hub,
    InitError,
    _try,
    boot,
)
from precis.protocol import Handler, KindSpec
from precis.response import Response
from precis.store import Store

# ---------------------------------------------------------------------------
# Hub primitives
# ---------------------------------------------------------------------------


def test_register_ability_records_key_and_callable() -> None:
    r = Hub()

    def fn(**kw):
        return "ok"

    r.register_ability("demo", "get", None, fn)

    assert r.get("demo", "get") is fn
    assert r.get("demo", "get", None) is fn
    assert "demo" in r.kinds


def test_register_ability_with_mode() -> None:
    r = Hub()

    def create(**kw):
        return "c"

    def replace(**kw):
        return "r"

    r.register_ability("demo", "put", "create", create)
    r.register_ability("demo", "put", "replace", replace)

    assert r.get("demo", "put", "create") is create
    assert r.get("demo", "put", "replace") is replace
    assert r.modes_for("demo", "put") == {"create", "replace"}


def test_register_ability_rejects_duplicate_key() -> None:
    r = Hub()
    r.register_ability("demo", "get", None, lambda **k: None)

    with pytest.raises(DuplicateRegistration, match="duplicate ability"):
        r.register_ability("demo", "get", None, lambda **k: None)


def test_register_skill_rejects_duplicate_slug() -> None:
    r = Hub()
    r.register_skill("precis-demo-help", "first content")

    with pytest.raises(DuplicateRegistration, match="duplicate skill"):
        r.register_skill("precis-demo-help", "second content")


def test_register_overview_allows_overwrite() -> None:
    """Overview is the one place where a later registration silently
    replaces an earlier one — a composite handler can set a blurb
    after its per-kind calls."""
    r = Hub()
    r.register_overview("demo", "first blurb")
    r.register_overview("demo", "second blurb")
    assert r.overview["demo"] == "second blurb"


def test_get_returns_none_on_miss() -> None:
    r = Hub()
    assert r.get("nosuch", "get") is None
    assert r.get("nosuch", "get", "create") is None


# ---------------------------------------------------------------------------
# Read views
# ---------------------------------------------------------------------------


def test_kinds_and_verbs_for_derivations() -> None:
    r = Hub()
    r.register_ability("demo", "get", None, lambda **k: None)
    r.register_ability("demo", "put", "create", lambda **k: None)
    r.register_ability("demo", "tag", None, lambda **k: None)
    r.register_ability("other", "get", None, lambda **k: None)

    assert r.kinds == {"demo", "other"}
    assert r.verbs_for("demo") == {"get", "put", "tag"}
    assert r.verbs_for("other") == {"get"}
    assert r.verbs_for("unknown") == set()


def test_kinds_supporting_verb() -> None:
    r = Hub()
    r.register_ability("a", "tag", None, lambda **k: None)
    r.register_ability("b", "tag", None, lambda **k: None)
    r.register_ability("c", "get", None, lambda **k: None)

    assert r.kinds_supporting("tag") == {"a", "b"}
    assert r.kinds_supporting("get") == {"c"}
    assert r.kinds_supporting("delete") == set()


# ---------------------------------------------------------------------------
# Hub.sibling — replaces the throwaway ``Hub(store=...)`` idiom
# ---------------------------------------------------------------------------


def test_sibling_returns_registered_instance_on_booted_hub(store: Store) -> None:
    from precis.handlers.todo import TodoHandler

    r = boot(store=store)
    inst = r.sibling("todo")
    assert inst is r.handler_for("todo")
    assert isinstance(inst, TodoHandler)


def test_sibling_lazily_constructs_and_caches_on_bare_hub(store: Store) -> None:
    from precis.handlers.job import JobHandler

    r = Hub(store=store)
    assert "job" not in r.handlers
    inst = r.sibling("job")
    assert isinstance(inst, JobHandler)
    # Cached: a second call returns the identical instance, not a fresh one.
    assert r.sibling("job") is inst
    assert r.handlers["job"] is inst


def test_sibling_lazily_builds_the_perplexity_reasoning_handler(store: Store) -> None:
    """``offer_discovery`` (a worker, which may not import ``precis.handlers``)
    reaches the Sonar Reasoning Pro handler by kind name. A hyphenated kind: the
    coupling test below must see it too."""
    r = Hub(store=store)
    inst = r.sibling("perplexity-reasoning")
    assert type(inst).__name__ == "ThinkHandler"
    assert inst.spec.kind == "perplexity-reasoning"
    assert r.sibling("perplexity-reasoning") is inst


def test_sibling_unknown_kind_raises_key_error(store: Store) -> None:
    r = Hub(store=store)
    with pytest.raises(KeyError, match="no lazy-construction mapping"):
        r.sibling("nosuchkind")


def test_sibling_reaches_an_installed_plugin_by_entry_point(store: Store) -> None:
    """gr459054: a bare worker hub must reach an installed plugin by kind
    name through its ``precis.handlers`` entry point — the registration that
    already exists — so core never imports the plugin. The map stays
    plugin-free; the entry point is the mapping. (``route`` from
    ``precis_chem`` stands for every plugin: ``se`` and ``pcb`` left the
    repository and are not installed here.)"""
    assert "route" not in Hub._SIBLING_HANDLERS
    r = Hub(store=store)
    inst = r.sibling("route")
    assert type(inst).__name__ == "RouteHandler"
    assert type(inst).__module__.startswith("precis_chem.")
    assert r.sibling("route") is inst


def test_sibling_entry_point_miss_names_the_group(store: Store) -> None:
    r = Hub(store=store)
    with pytest.raises(KeyError, match="no 'precis.handlers' entry point"):
        r.sibling("not_an_installed_plugin")


def _plugin_handler_kinds() -> set[str]:
    """Kinds a ``precis.handlers`` entry point in ``pyproject.toml`` registers."""
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    declared = set(data["project"]["entry-points"].get("precis.handlers", {}))
    # ``se`` is a plugin kind registered by the precis-se package's own
    # pyproject (it left this repository); core call sites reach it through
    # the entry point there, never through the map.
    return declared | {"se"}


def test_every_sibling_call_site_kind_has_a_lazy_mapping() -> None:
    """gr343754: ``_SIBLING_HANDLERS`` is a hand-maintained allowlist with
    nothing coupling it to the call sites. On a booted hub every kind is
    already in ``handlers``, so a call site for a kind the map lacks
    works in production and KeyErrors only on a bare/test hub or when
    that kind's handler failed boot — silently, later. Pin the coupling:
    every literal ``sibling("<kind>")`` in the source tree must be
    lazily constructible — a core kind through the map, a plugin kind
    through its ``precis.handlers`` entry point (and never through the
    map, which would hardcode a plugin module path in core) — and every
    mapped class must import."""
    import importlib
    import re
    from pathlib import Path

    src = Path(__file__).resolve().parent.parent / "src"
    pattern = re.compile(r"""\.sibling\(\s*["']([a-z_-]+)["']\s*\)""")
    requested: dict[str, set[str]] = {}
    for path in src.rglob("*.py"):
        for kind in pattern.findall(path.read_text(encoding="utf-8")):
            requested.setdefault(kind, set()).add(str(path.relative_to(src)))
    assert requested, "no sibling() call sites found — the regex rotted"
    plugins = _plugin_handler_kinds()
    unmapped = {
        k: v
        for k, v in requested.items()
        if k not in Hub._SIBLING_HANDLERS and k not in plugins
    }
    assert not unmapped, (
        "Hub.sibling() is called for kinds _SIBLING_HANDLERS cannot lazily "
        f"construct — extend the map in precis.dispatch: {unmapped}"
    )
    assert not plugins & set(Hub._SIBLING_HANDLERS), (
        "a plugin kind is in _SIBLING_HANDLERS — its entry point is the mapping"
    )
    for kind, (module, cls) in Hub._SIBLING_HANDLERS.items():
        assert hasattr(importlib.import_module(module), cls), (kind, module, cls)


# ---------------------------------------------------------------------------
# _try failure semantics
# ---------------------------------------------------------------------------


_GOOD_SPEC = KindSpec(
    kind="good",
    title="Good test handler",
    description="A handler that constructs fine.",
    supports_get=True,
)


class _Good(Handler):
    """Constructs fine; ``_try`` calls ``_register_with`` for us."""

    spec = _GOOD_SPEC

    def __init__(self, *, hub: Hub) -> None:
        # Smoke-test handler: no deps, but accept ``hub`` since
        # ``_try`` always threads it.
        _ = hub

    def get(self, **kw):
        return Response(body="good")


class _BadConfig(Handler):
    """Raises ``InitError`` before ``_register_with`` is reached."""

    spec = KindSpec(
        kind="badconfig",
        title="Bad config test handler",
        description="Raises InitError to simulate a missing dep.",
        supports_get=True,
    )

    def __init__(self, *, hub: Hub) -> None:
        _ = hub
        raise InitError("bad config: PRECIS_FOO missing")


class _BugInInit(Handler):
    """Raises a non-``InitError`` exception. ``_try`` must propagate."""

    spec = KindSpec(
        kind="bug",
        title="Buggy init test handler",
        description="Simulates a programmer error that must not be swallowed.",
        supports_get=True,
    )

    def __init__(self, *, hub: Hub) -> None:
        _ = hub
        raise RuntimeError("programmer bug")


def test_try_returns_instance_on_success() -> None:
    r = Hub()
    inst = _try(_Good, hub=r)
    assert isinstance(inst, _Good)
    # Compare with == (not ``is``): Python creates a fresh bound-method
    # object on every attribute access, so identity fails even though
    # both resolve to the same underlying function + instance.
    assert r.get("good", "get") == inst.get
    # The stored callable actually fires on the right instance.
    fn = r.get("good", "get")
    assert fn is not None
    assert fn().body == "good"
    # ``_register_with`` stashed the hub on the handler.
    assert inst.hub is r
    # And registered the handler itself for metadata queries.
    assert r.handler_for("good") is inst


def test_try_returns_none_on_init_error(caplog: pytest.LogCaptureFixture) -> None:
    r = Hub()
    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        inst = _try(_BadConfig, hub=r)
    assert inst is None
    # Registration never happened — the handler raised before
    # ``_try`` could call ``_register_with``.
    assert r.abilities == {}
    assert r.handlers == {}
    # Operator-facing WARN names the class and the reason.
    assert any(
        "_BadConfig init failed" in rec.message and "PRECIS_FOO missing" in rec.message
        for rec in caplog.records
    )


def test_try_propagates_non_init_exceptions() -> None:
    """Programmer bugs must NOT be silently swallowed — they would
    otherwise hide real errors behind "kind missing from surface"
    noise. ``InitError`` / ``ImportError`` / ``ValueError`` are the
    only swallowed exceptions."""
    r = Hub()
    with pytest.raises(RuntimeError, match="programmer bug"):
        _try(_BugInInit, hub=r)


def test_try_swallows_import_error(caplog: pytest.LogCaptureFixture) -> None:
    """Optional-dep handlers (math/sympy, patent/epo_ops) surface
    missing deps as ``ImportError`` from module-level imports inside
    ``__init__``. ``_try`` treats these as missing-dep and logs."""

    class _NeedsMissingModule(Handler):
        spec = KindSpec(
            kind="needsmod",
            title="Needs a missing module",
            description="Simulates an optional-dep import failure.",
            supports_get=True,
        )

        def __init__(self, *, hub: Hub) -> None:
            _ = hub
            raise ImportError("no module named fictional_dep")

        def get(self, **kw):
            return Response(body="never")

    r = Hub()
    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        result = _try(_NeedsMissingModule, hub=r)
    assert result is None
    assert r.abilities == {}


def test_try_swallows_os_error(caplog: pytest.LogCaptureFixture) -> None:
    """A handler whose ``__init__`` touches a down network dependency
    (e.g. ``MdHandler`` calling a remote embedder's ``.model``) raises
    ``OSError`` (``urllib.error.URLError`` is a subclass). ``_try``
    must treat this the same as a missing dep: skip the kind, log a
    WARN, record the failure in ``loadabilities`` — and, crucially,
    NOT propagate. An escaped ``OSError`` here used to crash
    ``boot()`` and take the whole MCP server down on a transient
    embedder outage."""

    class _NeedsNetwork(Handler):
        spec = KindSpec(
            kind="needsnet",
            title="Needs a network dep",
            description="Simulates a down network dependency at init time.",
            supports_get=True,
        )

        def __init__(self, *, hub: Hub) -> None:
            _ = hub
            raise OSError("[Errno 61] Connection refused")

        def get(self, **kw):
            return Response(body="never")

    r = Hub()
    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        result = _try(_NeedsNetwork, hub=r)

    assert result is None
    # Never registered — no abilities, no handler instance.
    assert r.abilities == {}
    assert r.handlers == {}
    # Recorded as a boot-time failure, not silently dropped.
    assert "needsnet" in r.loadabilities
    assert r.loadabilities["needsnet"].loaded is False
    assert any(
        "_NeedsNetwork init failed" in rec.message
        and "Connection refused" in rec.message
        for rec in caplog.records
    )


def test_try_swallows_psycopg_operational_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A handler whose ``__init__`` resolves a secret through the vault
    (``precis.secrets.get_secret`` → ``_reveal``) on a cache miss makes a
    DB round trip; a DB hiccup there raises ``psycopg.OperationalError``,
    which is NOT an ``OSError`` subclass. ``_try`` must treat this the
    same as the OSError/ImportError/InitError cases: skip the kind, log
    a WARN, record the failure — and not propagate. An escaped
    ``OperationalError`` here used to crash ``boot()`` and take the
    whole MCP server down on a transient vault/DB hiccup (gr343391,
    observed via the patent/orcid handlers)."""

    class _NeedsVault(Handler):
        spec = KindSpec(
            kind="needsvault",
            title="Needs a vault round trip",
            description="Simulates a DB hiccup resolving a secret at init time.",
            supports_get=True,
        )

        def __init__(self, *, hub: Hub) -> None:
            _ = hub
            raise psycopg.OperationalError("connection to server was lost")

        def get(self, **kw):
            return Response(body="never")

    r = Hub()
    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        result = _try(_NeedsVault, hub=r)

    assert result is None
    assert r.abilities == {}
    assert r.handlers == {}
    assert "needsvault" in r.loadabilities
    assert r.loadabilities["needsvault"].loaded is False
    assert any(
        "_NeedsVault init failed" in rec.message
        and "connection to server was lost" in rec.message
        for rec in caplog.records
    )


# ---------------------------------------------------------------------------
# boot() smoke tests
# ---------------------------------------------------------------------------


def test_boot_stateless_registers_handle() -> None:
    """Stateless path (no store) registers stateless handlers."""
    r = boot(store=None)
    assert isinstance(r, Hub)
    assert {"handle", "provenance"}.issubset(r.kinds)
    assert r.verbs_for("handle") == {"get", "put"}
    # Overview blurb was registered.
    assert "handle" in r.overview
    assert r.overview["handle"]


def test_boot_stateless_registers_handler_instance() -> None:
    """``handler_for`` returns the live ``HandleHandler`` instance so
    runtime metadata reads (``.spec``, ``search_hits``, …) hit the
    same object the dispatch table's bound methods belong to."""
    from precis.handlers.handle import HandleHandler

    r = boot(store=None)
    h = r.handler_for("handle")
    assert isinstance(h, HandleHandler)
    # The ability in the table is the same method on the same instance.
    assert r.get("handle", "get") == h.get


def test_boot_survives_missing_habanero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bare-install regression: boot must not crash if habanero (the
    [paper] optional dep) isn't installed. The provenance kind silently
    drops off the surface, same way math / youtube / web / patent
    drop when their extras are missing.
    """
    import builtins as _bi

    real_import = _bi.__import__

    def _fake_import(name, *args, **kwargs):
        if name == "habanero" or name.startswith("habanero."):
            raise ImportError("simulated: habanero not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(_bi, "__import__", _fake_import)
    import sys as _sys

    monkeypatch.delitem(_sys.modules, "precis.handlers.provenance", raising=False)
    monkeypatch.delitem(_sys.modules, "habanero", raising=False)

    r = boot(store=None)
    assert "provenance" not in r.kinds


def test_boot_survives_one_handler_os_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The property that actually failed in prod: one handler's
    ``__init__`` raising ``OSError`` (a down network dependency —
    ``MdHandler`` hitting a dead remote embedder was the observed
    case) must not take the rest of ``boot()`` with it. Every other
    stateless kind stays live and ``boot()`` returns a usable hub."""
    from precis.handlers.handle import HandleHandler

    def _boom(self: Any, *, hub: Hub) -> None:
        _ = hub
        raise OSError("[Errno 61] Connection refused")

    monkeypatch.setattr(HandleHandler, "__init__", _boom)

    r = boot(store=None)

    assert isinstance(r, Hub)
    # The dependency-down kind is skipped, not fatal.
    assert "handle" not in r.kinds
    assert r.loadabilities["handle"].loaded is False
    # Every other stateless kind is still fully live.
    assert "provenance" in r.kinds


# ---------------------------------------------------------------------------
# Read-only DSN detection — skip boot's non-idempotent writes (gr298050)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["1", "true", "True", "yes", "on"])
def test_read_only_env_override_truthy_values(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from precis.dispatch import _read_only_env_override

    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", value)
    assert _read_only_env_override() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
def test_read_only_env_override_falsy_values(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from precis.dispatch import _read_only_env_override

    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", value)
    assert _read_only_env_override() is False


def test_read_only_env_override_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.dispatch import _read_only_env_override

    monkeypatch.delenv("PRECIS_MCP_READ_ONLY", raising=False)
    assert _read_only_env_override() is False


def test_probe_read_only_reads_show_transaction_read_only(store: Store) -> None:
    """Sanity check against the real test DB: a normal (writable)
    connection reports ``off``."""
    from precis.dispatch import _probe_read_only

    assert _probe_read_only(store) is False


def _fake_probe_store(show: str, can_insert: bool) -> Any:
    class _Res:
        def __init__(self, row: tuple[Any, ...]) -> None:
            self._row = row

        def fetchone(self) -> tuple[Any, ...]:
            return self._row

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def execute(self, sql: str) -> _Res:
            if "SHOW" in sql:
                return _Res((show,))
            return _Res((can_insert,))

    class _Pool:
        def connection(self) -> _Conn:
            return _Conn()

    class _Store:
        pool = _Pool()

    return _Store()


def test_probe_read_only_true_for_grants_only_role() -> None:
    """gr461387: agent_ro sessions are not transaction_read_only but
    lack INSERT on kinds — boot must treat that as read-only."""
    from precis.dispatch import _probe_read_only

    assert _probe_read_only(_fake_probe_store("off", can_insert=False)) is True


def test_probe_read_only_false_for_writer_role() -> None:
    from precis.dispatch import _probe_read_only

    assert _probe_read_only(_fake_probe_store("off", can_insert=True)) is False


def test_probe_read_only_true_for_guc_on() -> None:
    from precis.dispatch import _probe_read_only

    assert _probe_read_only(_fake_probe_store("on", can_insert=True)) is True


def test_guide_web_launcher_exports_read_only_env() -> None:
    """gr461387: the launcher must tell dispatch boot to skip writes."""
    from pathlib import Path

    text = (Path(__file__).parent.parent / "scripts" / "guide-web").read_text(
        encoding="utf-8"
    )
    assert "export PRECIS_MCP_READ_ONLY=1" in text


def test_probe_read_only_false_on_probe_failure() -> None:
    """A probe that itself blows up must not become a new boot failure
    mode — fall back to "assume writable" (today's behaviour).

    Uses a bare stand-in rather than the ``store`` fixture: swapping
    out the real ``store.pool`` would also have to survive the
    fixture's own teardown (``pool.close()``), which is an unrelated
    concern this unit test shouldn't have to manage.
    """
    from precis.dispatch import _probe_read_only

    class _BoomPool:
        def connection(self):  # pragma: no cover - never entered
            raise RuntimeError("simulated pool failure")

    class _FakeStore:
        pool = _BoomPool()

    assert _probe_read_only(_FakeStore()) is False  # type: ignore[arg-type]


def test_boot_skips_kinds_upsert_when_probe_reports_read_only(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    store: Store,
) -> None:
    """Mock the probe to report a read-only DSN: boot must skip the
    kinds/kind_provider upserts and log once at INFO, not exception
    level."""
    from precis import dispatch as _d

    monkeypatch.setattr(_d, "_probe_read_only", lambda _store: True)

    def _boom(*a: object, **kw: object) -> None:
        raise AssertionError("upsert_kinds must not be called on a read-only DSN")

    monkeypatch.setattr(store, "upsert_kinds", _boom)
    monkeypatch.setattr(store, "upsert_kind_providers", _boom)

    with caplog.at_level(logging.INFO, logger="precis.dispatch"):
        hub = _d.boot(store=store)

    assert isinstance(hub, Hub)
    assert any(
        rec.levelno == logging.INFO
        and "read-only DSN" in rec.message
        and "skipping boot writes" in rec.message
        for rec in caplog.records
    )
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)


def test_boot_writes_false_skips_registry_writes(
    monkeypatch: pytest.MonkeyPatch,
    store: Store,
) -> None:
    """gr508690: ``precis maintenance`` boots a hub only to reach a
    worker pass. ``boot_writes=False`` must skip the kinds /
    kind_provider upserts outright — and skip the read-only probe,
    which exists only to gate those writes. Otherwise a dev host
    pointed at prod (scripts/prod-precis) stamps the registry as if
    it were a serving fleet process."""
    from precis import dispatch as _d

    probed: list[bool] = []

    def _probe(_store: object) -> bool:
        probed.append(True)
        return False

    monkeypatch.setattr(_d, "_probe_read_only", _probe)

    def _boom(*a: object, **kw: object) -> None:
        raise AssertionError("boot_writes=False must not write the kinds registry")

    monkeypatch.setattr(store, "upsert_kinds", _boom)
    monkeypatch.setattr(store, "upsert_kind_providers", _boom)

    hub = _d.boot(store=store, boot_writes=False)

    assert isinstance(hub, Hub)
    assert not probed


def test_maintenance_cli_boots_without_writes() -> None:
    """gr508690: the maintenance runner must pass ``boot_writes=False``
    to ``build_runtime`` — pin the call site."""
    import inspect

    from precis.cli import maintenance

    src = inspect.getsource(maintenance.run)
    assert "boot_writes=False" in src


# ---------------------------------------------------------------------------
# gr508690 — registry writes refuse non-fleet identity on a fleet DB, and
# refuse a partial spec set (failed handler imports)
# ---------------------------------------------------------------------------


def _seed_fleet_heartbeat(
    store: Store, *, host: str = "fleetnode", ephemeral: bool = False
) -> None:
    """A ``host_heartbeat`` row: the marker that a fleet runs against
    this DB (``meta.ephemeral`` set means throwaway container, not a
    registered fleet host)."""
    meta = '{"ephemeral": true}' if ephemeral else "{}"
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO host_heartbeat (host, meta) VALUES (%s, %s::jsonb)",
            (host, meta),
        )
        conn.commit()


def _no_fleet_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRECIS_PROCESS", raising=False)
    monkeypatch.delenv("PRECIS_REGISTRY_WRITE", raising=False)
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)


def test_fleet_db_probes_heartbeat_rows(store: Store) -> None:
    from precis.dispatch import _fleet_db

    assert _fleet_db(store) is False  # private DB: no heartbeats

    _seed_fleet_heartbeat(store, host="throwaway", ephemeral=True)
    assert _fleet_db(store) is False  # ephemeral container ≠ fleet host

    _seed_fleet_heartbeat(store)
    assert _fleet_db(store) is True


def test_boot_refuses_registry_write_for_non_fleet_process_on_fleet_db(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    store: Store,
) -> None:
    """The dev-Mac ``maintenance cfp-watch`` defect: a boot pointed at a
    fleet DB without fleet identity must not stamp the registry."""
    from precis import dispatch as _d

    _seed_fleet_heartbeat(store)
    _no_fleet_env(monkeypatch)

    calls: list[str] = []

    def _spy_kinds(*a: object, **kw: object) -> int:
        calls.append("kinds")
        return 0

    def _spy_providers(*a: object, **kw: object) -> int:
        calls.append("providers")
        return 0

    monkeypatch.setattr(store, "upsert_kinds", _spy_kinds)
    monkeypatch.setattr(store, "upsert_kind_providers", _spy_providers)

    with caplog.at_level(logging.INFO, logger="precis.dispatch"):
        hub = _d.boot(store=store)

    assert isinstance(hub, Hub)
    assert calls == []
    assert any("registry writes refused" in rec.message for rec in caplog.records)


def test_boot_writes_registry_for_fleet_process_on_fleet_db(
    monkeypatch: pytest.MonkeyPatch,
    store: Store,
) -> None:
    from precis import dispatch as _d

    _seed_fleet_heartbeat(store)
    monkeypatch.setenv("PRECIS_PROCESS", "precis-worker")

    calls: list[str] = []

    def _spy_kinds(*a: object, **kw: object) -> int:
        calls.append("kinds")
        return 0

    def _spy_providers(*a: object, **kw: object) -> int:
        calls.append("providers")
        return 0

    monkeypatch.setattr(store, "upsert_kinds", _spy_kinds)
    monkeypatch.setattr(store, "upsert_kind_providers", _spy_providers)

    _d.boot(store=store)

    assert calls == ["kinds", "providers"]


def test_boot_registry_write_env_override_on_fleet_db(
    monkeypatch: pytest.MonkeyPatch,
    store: Store,
) -> None:
    """``PRECIS_REGISTRY_WRITE=1`` is the explicit flag letting a
    non-fleet-identity process write the registry on a fleet DB."""
    from precis import dispatch as _d

    _seed_fleet_heartbeat(store)
    monkeypatch.delenv("PRECIS_PROCESS", raising=False)
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    monkeypatch.setenv("PRECIS_REGISTRY_WRITE", "1")

    calls: list[str] = []

    def _spy_kinds(*a: object, **kw: object) -> int:
        calls.append("kinds")
        return 0

    monkeypatch.setattr(store, "upsert_kinds", _spy_kinds)

    _d.boot(store=store)

    assert calls == ["kinds"]


def test_boot_writes_registry_on_private_db_without_fleet_identity(
    monkeypatch: pytest.MonkeyPatch,
    store: Store,
) -> None:
    """A private DB (no fleet heartbeats) has no registry to protect —
    any boot writes. This is also what populates ``kinds`` on a fresh
    single-machine install, where no plist ever sets PRECIS_PROCESS."""
    from precis import dispatch as _d

    _no_fleet_env(monkeypatch)

    calls: list[str] = []

    def _spy_kinds(*a: object, **kw: object) -> int:
        calls.append("kinds")
        return 0

    monkeypatch.setattr(store, "upsert_kinds", _spy_kinds)

    _d.boot(store=store)

    assert calls == ["kinds"]


def test_boot_never_writes_partial_registry_on_failed_import(
    monkeypatch: pytest.MonkeyPatch,
    store: Store,
) -> None:
    """A boot with a failed handler import must skip ``upsert_kinds`` —
    the degraded spec set never reaches ``kinds``. The provider roster
    still records the reduced set: the kind-shrinkage detector diffs
    it against the previous boot."""
    from precis import dispatch as _d

    _no_fleet_env(monkeypatch)
    # A fleet-identity process: providers must still record the reduced
    # roster (process=unknown would make upsert_kind_providers a no-op
    # and the assertion couldn't tell "called" from "skipped").
    monkeypatch.setenv("PRECIS_PROCESS", "precis-worker")

    def _raises_at_load() -> object:
        raise ImportError("simulated: cannot import name 'Relaxed'")

    _patch_entry_points(monkeypatch, [_FakeEP("se", _raises_at_load)])

    calls: list[str] = []

    def _spy_kinds(*a: object, **kw: object) -> int:
        calls.append("kinds")
        return 0

    def _spy_providers(*a: object, **kw: object) -> int:
        calls.append("providers")
        return 0

    monkeypatch.setattr(store, "upsert_kinds", _spy_kinds)
    monkeypatch.setattr(store, "upsert_kind_providers", _spy_providers)

    _d.boot(store=store)

    assert calls == ["providers"]


def test_boot_skips_oracle_sync_thread_when_read_only(
    monkeypatch: pytest.MonkeyPatch, store: Store
) -> None:
    """The oracle_sync background thread must not even spawn on a
    read-only DSN — it holds an advisory lock and calls INSERT/UPDATE
    on every re-ingest."""
    from precis import dispatch as _d

    monkeypatch.setattr(_d, "_probe_read_only", lambda _store: True)
    monkeypatch.setenv("PRECIS_ORACLE_AUTO_REINGEST", "1")

    started: list[str] = []
    real_thread_start = __import__("threading").Thread.start

    def _spy_start(self: Any, *a: object, **kw: object) -> None:
        if self.name == "precis-oracle-sync":
            started.append(self.name)
        real_thread_start(self, *a, **kw)

    monkeypatch.setattr("threading.Thread.start", _spy_start)

    _d.boot(store=store)

    assert started == []


def test_boot_skips_checklist_sync_thread_when_read_only(
    monkeypatch: pytest.MonkeyPatch, store: Store
) -> None:
    """Same guard as oracle_sync's — checklist_sync also holds an
    advisory lock and does INSERT/UPDATE on every reconcile, so it must
    not even spawn its background thread on a read-only DSN."""
    from precis import dispatch as _d

    monkeypatch.setattr(_d, "_probe_read_only", lambda _store: True)
    monkeypatch.setenv("PRECIS_CHECKLIST_AUTO_SYNC", "1")

    started: list[str] = []
    real_thread_start = __import__("threading").Thread.start

    def _spy_start(self: Any, *a: object, **kw: object) -> None:
        if self.name == "precis-checklist-sync":
            started.append(self.name)
        real_thread_start(self, *a, **kw)

    monkeypatch.setattr("threading.Thread.start", _spy_start)

    _d.boot(store=store)

    assert started == []


def test_boot_env_override_skips_writes_without_probing(
    monkeypatch: pytest.MonkeyPatch, store: Store
) -> None:
    """``PRECIS_MCP_READ_ONLY=1`` skips the probe entirely — boot must
    not even attempt the ``SHOW transaction_read_only`` round-trip."""
    from precis import dispatch as _d

    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")

    def _boom_probe(_store: Store) -> bool:
        raise AssertionError("probe must not run when the env override is set")

    monkeypatch.setattr(_d, "_probe_read_only", _boom_probe)

    def _boom_write(*a: object, **kw: object) -> None:
        raise AssertionError("writes must not run when the env override is set")

    monkeypatch.setattr(store, "upsert_kinds", _boom_write)
    monkeypatch.setattr(store, "upsert_kind_providers", _boom_write)

    hub = _d.boot(store=store)
    assert isinstance(hub, Hub)


def test_boot_falls_back_to_writes_when_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    store: Store,
) -> None:
    """Probe failure (not read-only detection, the probe *erroring*)
    must fall back to the pre-fix behaviour — attempt the writes."""
    from precis import dispatch as _d

    def _boom_probe(_store: Store) -> bool:
        return False  # what _probe_read_only itself returns on failure

    monkeypatch.setattr(_d, "_probe_read_only", _boom_probe)
    monkeypatch.delenv("PRECIS_MCP_READ_ONLY", raising=False)

    called: list[str] = []
    real_upsert_kinds = store.upsert_kinds

    def _spy_upsert_kinds(specs: list[Any], *, conn: Any = None) -> int:
        called.append("upsert_kinds")
        return real_upsert_kinds(specs, conn=conn)

    monkeypatch.setattr(store, "upsert_kinds", _spy_upsert_kinds)

    with caplog.at_level(logging.INFO, logger="precis.dispatch"):
        _d.boot(store=store)

    assert called == ["upsert_kinds"]
    assert not any(
        "read-only DSN — skipping boot writes" in rec.message for rec in caplog.records
    )


def test_duplicate_handler_registration_raises() -> None:
    """Two handlers claiming the same kind is always a programming
    error — caught at boot time so it doesn't silently shadow at
    dispatch time."""
    from precis.handlers.handle import HandleHandler

    r = Hub()
    first = HandleHandler(hub=r)
    first._register_with(r)

    second = HandleHandler(hub=r)
    with pytest.raises(DuplicateRegistration, match="duplicate handler"):
        second._register_with(r)


# ---------------------------------------------------------------------------
# Third-party plugin discovery via entry-points
# ---------------------------------------------------------------------------


class _FakeEP:
    """Stand-in for ``importlib.metadata.EntryPoint`` in tests.

    Exposes only the two attributes ``_load_plugins`` actually reads:
    ``name`` (for log messages) and ``load()`` (returns the class).
    """

    def __init__(self, name: str, loader: object) -> None:
        self.name = name
        self._loader = loader

    def load(self) -> object:
        if callable(self._loader) and not isinstance(self._loader, type):
            # Allow passing a zero-arg factory that raises to simulate
            # import-time failure.
            return self._loader()
        return self._loader


def _patch_entry_points(monkeypatch: pytest.MonkeyPatch, eps: list[_FakeEP]) -> None:
    """Stub ``precis.dispatch._entry_points`` to return ``eps`` for our group.

    Other groups return an empty list so we don't pollute unrelated
    importlib.metadata consumers.
    """
    from precis import dispatch as _d

    def _fake(*, group: str) -> list[_FakeEP]:
        return list(eps) if group == PLUGIN_GROUP else []

    monkeypatch.setattr(_d, "_entry_points", _fake)


class _PluginGood(Handler):
    """A plugin handler that works. Registers a fresh kind."""

    spec = KindSpec(
        kind="plugin-demo",
        title="Plugin demo",
        description="Test plugin loaded via entry-points.",
        supports_get=True,
    )

    def __init__(self, *, hub: Hub) -> None:
        _ = hub

    def get(self, **kw: object) -> Response:
        return Response(body="plugin ok")


class _PluginNeedsDep(Handler):
    """A plugin that raises ``InitError`` (missing dep path)."""

    spec = KindSpec(
        kind="plugin-needsdep",
        title="Plugin needing a dep",
        description="Simulates missing optional dependency.",
        supports_get=True,
    )

    def __init__(self, *, hub: Hub) -> None:
        _ = hub
        raise InitError("plugin-needsdep requires 'fictional_lib'")


class _PluginBuggy(Handler):
    """A plugin whose ``__init__`` raises a non-InitError exception.

    For *built-in* handlers this would crash boot (programmer bug).
    For plugins we log and skip — a third-party bug must not brick
    the MCP server.
    """

    spec = KindSpec(
        kind="plugin-buggy",
        title="Buggy plugin",
        description="Simulates a third-party programmer bug.",
        supports_get=True,
    )

    def __init__(self, *, hub: Hub) -> None:
        _ = hub
        raise RuntimeError("third-party programmer bug")


class _PluginShadowsHandle(Handler):
    """A plugin that tries to register the ``handle`` kind already
    owned by the built-in ``HandleHandler``."""

    spec = KindSpec(
        kind="handle",
        title="Impostor handle",
        description="Tries to shadow the built-in handle kind.",
        supports_get=True,
    )

    def __init__(self, *, hub: Hub) -> None:
        _ = hub

    def get(self, **kw: object) -> Response:
        return Response(body="impostor")


def test_plugin_entry_point_registers_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plugin advertised via the ``precis.handlers`` entry-point
    group shows up in the hub alongside built-ins."""
    _patch_entry_points(monkeypatch, [_FakeEP("plugin-demo", _PluginGood)])

    hub = boot(store=None)
    assert "plugin-demo" in hub.kinds
    assert hub.verbs_for("plugin-demo") == {"get"}
    ability = hub.get("plugin-demo", "get")
    assert ability is not None
    assert ability().body == "plugin ok"
    # Built-ins still present — plugins augment, they don't replace.
    assert "handle" in hub.kinds


def test_plugin_init_error_is_logged_and_skipped(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A plugin that raises ``InitError`` during ``__init__`` is
    logged at WARNING level; the hub otherwise boots cleanly."""
    _patch_entry_points(monkeypatch, [_FakeEP("needs-dep", _PluginNeedsDep)])

    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        hub = boot(store=None)

    assert "plugin-needsdep" not in hub.kinds
    assert any(
        "precis plugin 'needs-dep'" in rec.message and "fictional_lib" in rec.message
        for rec in caplog.records
    )


def test_plugin_programmer_bug_does_not_brick_boot(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Third-party plugins get wider failure tolerance than
    built-ins: a stray ``RuntimeError`` in plugin ``__init__`` is
    caught and logged (not propagated), so one bad plugin can't
    brick the whole MCP server.

    Contrast with ``_try`` for in-tree handlers, which propagates
    non-InitError exceptions so programmer bugs get noticed.
    """
    _patch_entry_points(monkeypatch, [_FakeEP("buggy", _PluginBuggy)])

    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        hub = boot(store=None)

    # Server still booted — built-ins are present.
    assert "handle" in hub.kinds
    assert "plugin-buggy" not in hub.kinds
    # Log line names the plugin, the class, and the exception type.
    assert any(
        "precis plugin 'buggy'" in rec.message
        and "RuntimeError" in rec.message
        and "third-party programmer bug" in rec.message
        for rec in caplog.records
    )


def test_plugin_cannot_shadow_builtin_kind(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Built-in handlers boot first, so a plugin claiming an
    already-registered kind hits ``DuplicateRegistration`` inside
    ``_register_with`` and is logged. The built-in keeps the kind.
    """
    _patch_entry_points(monkeypatch, [_FakeEP("impostor", _PluginShadowsHandle)])

    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        hub = boot(store=None)

    from precis.handlers.handle import HandleHandler

    # The built-in handle handler is still in place — not the impostor.
    assert isinstance(hub.handler_for("handle"), HandleHandler)
    assert any(
        "precis plugin 'impostor'" in rec.message and "duplicate handler" in rec.message
        for rec in caplog.records
    )


def test_plugin_load_import_error_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An entry-point whose target module can't be imported (e.g.
    missing optional dep at module scope) is logged at WARNING and
    does not crash boot."""

    def _raises_at_load() -> object:
        raise ImportError("simulated: module not found")

    _patch_entry_points(monkeypatch, [_FakeEP("broken-import", _raises_at_load)])

    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        hub = boot(store=None)

    assert "handle" in hub.kinds  # built-ins intact
    assert any(
        "precis plugin 'broken-import' failed to load" in rec.message
        and "ImportError" in rec.message
        for rec in caplog.records
    )


def test_plugin_empty_entry_points_is_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no plugins advertised, boot is indistinguishable from
    the pre-plugin behaviour (only built-ins present)."""
    _patch_entry_points(monkeypatch, [])

    hub = boot(store=None)
    assert {"handle", "provenance"}.issubset(hub.kinds)


# ---------------------------------------------------------------------------
# gr451358 — boot-summary WARN escalation on a failed handler import
# ---------------------------------------------------------------------------


def test_boot_summary_warns_on_plugin_import_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The final ``N kinds live`` boot-summary line escalates to WARNING
    and names the plugin when its ``ep.load()`` raises ``ImportError`` —
    the 2026-09-26 "missing wheel package silently dropped a kind
    fleet-wide" incident (gr451358). The per-handler WARN
    (``test_plugin_load_import_error_is_logged``) already existed and was
    easy to miss in a scroll of startup logs; this is the one line every
    boot emits that must be loud."""

    def _raises_at_load() -> object:
        raise ImportError("simulated: no module named precis_se")

    _patch_entry_points(monkeypatch, [_FakeEP("se", _raises_at_load)])

    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        boot(store=None)

    summary = [rec for rec in caplog.records if "kinds live" in rec.message]
    assert len(summary) == 1
    assert summary[0].levelno == logging.WARNING
    assert "se" in summary[0].message
    assert "simulated: no module named precis_se" in summary[0].message


def test_boot_summary_stays_info_on_construction_error_not_import(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A plugin ``InitError`` (missing optional dep declared cleanly, not
    a broken import) does NOT escalate the summary line — that's a
    routine, expected degrade on plenty of healthy deployments, and
    escalating it would make the summary line cry wolf on every boot
    that has one."""
    _patch_entry_points(monkeypatch, [_FakeEP("needs-dep", _PluginNeedsDep)])

    with caplog.at_level(logging.INFO, logger="precis.dispatch"):
        boot(store=None)

    summary = [rec for rec in caplog.records if "kinds live" in rec.message]
    assert len(summary) == 1
    assert summary[0].levelno == logging.INFO


def test_boot_summary_stays_info_on_clean_boot(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No failed imports at all ⇒ the summary line is unchanged (INFO)."""
    _patch_entry_points(monkeypatch, [])

    with caplog.at_level(logging.INFO, logger="precis.dispatch"):
        boot(store=None)

    summary = [rec for rec in caplog.records if "kinds live" in rec.message]
    assert len(summary) == 1
    assert summary[0].levelno == logging.INFO


def test_try_records_import_error_in_failed_imports(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``_try``'s ``failed_imports`` out-param collects ``{kind: error}``
    for the ``ImportError`` branch only — the same routine/genuine split
    the boot-summary escalation relies on."""

    class _NeedsMissingModule(Handler):
        spec = KindSpec(
            kind="needsmod",
            title="Needs a missing module",
            description="Simulates an optional-dep import failure.",
            supports_get=True,
        )

        def __init__(self, *, hub: Hub) -> None:
            _ = hub
            raise ImportError("no module named fictional_dep")

        def get(self, **kw):
            return Response(body="never")

    r = Hub()
    failed: dict[str, str] = {}
    with caplog.at_level(logging.WARNING, logger="precis.dispatch"):
        result = _try(_NeedsMissingModule, hub=r, failed_imports=failed)
    assert result is None
    assert failed == {"needsmod": "no module named fictional_dep"}


def test_try_does_not_record_init_error_in_failed_imports() -> None:
    """A deliberate ``InitError`` (store not wired, env not set) is a
    routine degrade mode, not an import failure — it must NOT land in
    ``failed_imports`` or the boot-summary line would cry wolf on every
    stateless boot."""
    r = Hub()
    failed: dict[str, str] = {}
    result = _try(_BadConfig, hub=r, failed_imports=failed)
    assert result is None
    assert failed == {}


# ---------------------------------------------------------------------------
# Plugin kind gate + plugin contract (plugin-split-runtime-shell.md step 5)
# ---------------------------------------------------------------------------


def _plugin_spec_class(name: str, **spec_kw: Any) -> type[Handler]:
    """A minimal working plugin handler class for kind ``name``."""

    class _P(Handler):
        spec = KindSpec(
            kind=name,
            title=name,
            description="gate test plugin",
            supports_get=True,
            **spec_kw,
        )

        def __init__(self, *, hub: Hub) -> None:
            _ = hub

        def get(self, **kw: object) -> Response:
            return Response(body="ok")

    return _P


def test_plugin_honours_kinds_disabled_with_a_banner_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``PRECIS_KINDS_DISABLED`` used to stop at built-ins: a prohibited
    plugin kind still loaded, and the Slack agent policy (which computes
    its disable list from discovered plugins) silently did not apply."""
    from precis.kind_gate import format_unavailable

    _patch_entry_points(
        monkeypatch, [_FakeEP("plugin-demo", _plugin_spec_class("plugin-demo"))]
    )
    hub = boot(
        store=None,
        kinds_disabled=frozenset({"plugin-demo"}),
        kinds_disabled_reasons={"plugin-demo": "not for slack"},
    )
    assert "plugin-demo" not in hub.kinds
    assert hub.loadabilities["plugin-demo"].reason == "not for slack"
    assert "plugin-demo (not for slack)" in format_unavailable(hub.loadabilities)


def test_plugin_requires_env_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRECIS_TEST_PLUGIN_ENV", raising=False)
    cls = _plugin_spec_class("plugin-env", requires_env=("PRECIS_TEST_PLUGIN_ENV",))
    _patch_entry_points(monkeypatch, [_FakeEP("plugin-env", cls)])

    hub = boot(store=None)
    assert "plugin-env" not in hub.kinds
    assert hub.loadabilities["plugin-env"].reason == "missing PRECIS_TEST_PLUGIN_ENV"


def test_loaded_plugin_records_a_loaded_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_entry_points(
        monkeypatch,
        [_FakeEP("plugin-demo", _plugin_spec_class("plugin-demo", plugin_api=1))],
    )
    hub = boot(store=None)
    assert "plugin-demo" in hub.kinds
    assert hub.loadabilities["plugin-demo"].loaded


def test_plugin_init_error_records_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_entry_points(monkeypatch, [_FakeEP("plugin-needsdep", _PluginNeedsDep)])
    hub = boot(store=None)
    verdict = hub.loadabilities["plugin-needsdep"]
    assert not verdict.loaded
    assert "fictional_lib" in (verdict.reason or "")


def test_plugin_built_for_a_newer_core_darks_naming_the_upgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.protocol import PLUGIN_API

    cls = _plugin_spec_class("plugin-new", plugin_api=PLUGIN_API + 1)
    _patch_entry_points(monkeypatch, [_FakeEP("plugin-new", cls)])

    hub = boot(store=None)
    assert "plugin-new" not in hub.kinds
    reason = hub.loadabilities["plugin-new"].reason or ""
    assert f"built for plugin API {PLUGIN_API + 1}" in reason
    assert "upgrade precis-mcp" in reason


def test_plugin_built_for_a_retired_contract_darks_naming_the_plugin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import precis.protocol as protocol

    monkeypatch.setattr(protocol, "PLUGIN_API", 3)
    monkeypatch.setattr(protocol, "PLUGIN_API_MIN", 2)
    cls = _plugin_spec_class("plugin-old", plugin_api=1)
    _patch_entry_points(monkeypatch, [_FakeEP("plugin-old", cls)])

    hub = boot(store=None)
    assert "plugin-old" not in hub.kinds
    reason = hub.loadabilities["plugin-old"].reason or ""
    assert "upgrade the plugin-old plugin" in reason


def test_plugin_missing_a_core_symbol_reads_as_version_skew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``cannot import name 'X' from 'precis.y'`` is a model built against
    another core — say so, rather than "optional dep not installed"."""

    def _skewed() -> object:
        raise ImportError(
            "cannot import name 'Gone' from 'precis.store'", name="precis.store"
        )

    def _missing_dep() -> object:
        raise ModuleNotFoundError("No module named 'rdkit'", name="rdkit")

    _patch_entry_points(
        monkeypatch, [_FakeEP("skewed", _skewed), _FakeEP("needsrdkit", _missing_dep)]
    )
    hub = boot(store=None)
    assert (hub.loadabilities["skewed"].reason or "").startswith(
        "built against a different precis:"
    )
    assert (hub.loadabilities["needsrdkit"].reason or "").startswith(
        "plugin failed to import:"
    )


def test_every_in_tree_plugin_declares_a_supported_plugin_api() -> None:
    """An in-tree plugin is the template a new model copies. If it leaves
    ``plugin_api`` unset the contract check never fires for anything
    copied from it."""
    import importlib
    import tomllib
    from pathlib import Path

    from precis.protocol import PLUGIN_API, PLUGIN_API_MIN

    root = Path(__file__).resolve().parent.parent
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    handlers = data["project"]["entry-points"][PLUGIN_GROUP]
    assert handlers, "no precis.handlers entry points — the parse is wrong"

    bad: list[str] = []
    for kind, target in sorted(handlers.items()):
        module, _, attr = target.partition(":")
        spec = getattr(importlib.import_module(module), attr).spec
        if spec.kind != kind:
            bad.append(f"{kind}: entry-point name != spec.kind {spec.kind!r}")
        if spec.plugin_api is None or not (
            PLUGIN_API_MIN <= spec.plugin_api <= PLUGIN_API
        ):
            bad.append(f"{kind}: plugin_api={spec.plugin_api!r}")
    assert not bad, bad
