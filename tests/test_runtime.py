"""Runtime dispatcher — verb routing, error rendering, hint integration."""

from __future__ import annotations

from uuid import uuid4

import pytest

from precis.hints import Hint, HintBus
from precis.runtime import PrecisRuntime
from precis.store import Store


def test_handle_through_dispatch(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("get", {"kind": "handle", "id": 648264})
    assert "sticky otter" in out


def test_unknown_verb(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("frobnicate", {})
    assert "[error:BadInput]" in out
    assert "options:" in out


@pytest.mark.parametrize("args", [{}, {"id": ""}, {"id": "  "}])
def test_missing_kind(runtime: PrecisRuntime, args: dict[str, str]) -> None:
    out = runtime.dispatch("get", args)
    assert "[error:BadInput]" in out
    assert "missing kind" in out
    assert "options:" in out
    assert "pass kind=<one of the listed options>" in out
    assert 'get {"path": "skill/get", "id": "precis-overview"}' in out


def test_unknown_kind(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("get", {"kind": "nope"})
    assert "[error:NotFound] unknown kind 'nope'" in out
    assert "next:" in out


def test_internal_error_names_the_gripe_procedure(
    runtime_with_store: PrecisRuntime, monkeypatch
) -> None:
    """gr564017: the opaque Internal fallback is the one envelope that
    names a server bug — its ``next:`` must point at the selectively
    loaded filing procedure (the gripe skill), not just say "file a
    gripe" with no route to the shape."""

    def boom(*a, **kw):
        raise RuntimeError("mystery failure")

    monkeypatch.setattr(runtime_with_store, "_dispatch_with_retry", boom)
    out = runtime_with_store.dispatch("get", {"kind": "memory", "id": "me1"})
    assert "[error:Internal]" in out
    assert "server bug" in out
    assert 'get {"path": "skill/get", "id": "precis-gripe-help"}' in out


def test_unsupported_verb_for_kind(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("link", {"kind": "handle", "id": "648264", "target": "x:y"})
    assert "[error:Unsupported]" in out
    assert "handle does not support link" in out


def test_handle_bad_input_renders(runtime: PrecisRuntime) -> None:
    out = runtime.dispatch("get", {"kind": "handle", "id": "@@@"})
    assert "[error:BadInput]" in out
    assert "not a word handle: need at least 3 words, got 0" in out
    assert "next:" in out


def test_hints_appended_to_response(runtime: PrecisRuntime) -> None:
    """Verify hints emitted during a verb call land in the rendered output."""

    # Wrap handle.get to emit a hint mid-call
    handle = runtime.hub.handler_for("handle")
    assert handle is not None
    original = handle.get

    def wrapped(**kw):
        runtime.hints.emit(Hint("handle tip", topic="test.tip"))
        return original(**kw)

    handle.get = wrapped
    try:
        out = runtime.dispatch("get", {"kind": "handle", "id": 648264})
    finally:
        handle.get = original

    assert "sticky otter" in out
    assert "[tip] handle tip" in out


@pytest.mark.parametrize(
    "id_val, expected",
    [
        (None, True),
        ("", True),
        ("  ", True),
        ("/", True),
        ("abc", False),
        (5, False),
    ],
    ids=["none", "empty-str", "whitespace-str", "slash", "real-id", "non-str-int"],
)
def test_is_id_empty(id_val: object, expected: bool) -> None:

    assert PrecisRuntime._is_id_empty(id_val) is expected


def test_empty_search_declares_the_unavailable_content_surface(
    runtime: PrecisRuntime,
) -> None:
    body, failed = runtime.dispatch_with_status("search", {"q": "word"})
    assert failed and "Unsupported" in body


def test_build_runtime_no_database() -> None:
    """Without PRECIS_DATABASE_URL set, build_runtime returns a
    stateless runtime (no store)."""
    import os

    from precis.runtime import build_runtime

    # Ensure the env var is unset for this test
    original = os.environ.pop("PRECIS_DATABASE_URL", None)
    try:
        rt = build_runtime()
        assert "handle" in rt.hub
        assert "memory" not in rt.hub
        assert rt.store is None
        assert isinstance(rt.hints, HintBus)
    finally:
        if original is not None:
            os.environ["PRECIS_DATABASE_URL"] = original


def test_live_store_narrows_the_delegated_store(
    runtime_with_store: PrecisRuntime, runtime: PrecisRuntime
) -> None:
    """gr515820: ``rt.live_store`` hands back ``Store`` (not
    ``Store | None``), so a test on ``runtime_with_store`` needs no
    second ``store`` fixture and no ``assert store is not None``. On a
    stateless runtime it raises — the same contract
    :attr:`precis.dispatch.Hub.live_store` carries."""
    assert runtime_with_store.live_store is runtime_with_store.hub.store
    with pytest.raises(RuntimeError, match="no store"):
        _ = runtime.live_store


def test_build_runtime_honors_embedder_config(
    fresh_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`PRECIS_EMBEDDER` selects the active embedder; mock is the default."""
    from precis import route_log, secrets, settings
    from precis.budget import meter
    from precis.embedder import BoundedConcurrencyEmbedder, MockEmbedder
    from precis.runtime import build_runtime
    from precis.store import Migrator

    Migrator(fresh_db, _migrations_dir()).apply_all()

    # Boot adopts the database for the process. A later fake API request
    # would otherwise debit the real limiter on this worker's test clone.
    for module in (secrets, route_log, meter, settings):
        monkeypatch.setattr(module, "_STORE", None)
    monkeypatch.setattr(secrets, "_ADOPTED_DSN", None)
    monkeypatch.setenv("PRECIS_DATABASE_URL", fresh_db)
    monkeypatch.setenv("PRECIS_EMBEDDER", "mock")
    rt = build_runtime()
    assert rt.store is not None
    try:
        embedder = rt.hub.embedder
        assert isinstance(embedder, BoundedConcurrencyEmbedder)
        assert isinstance(embedder.inner, MockEmbedder)
        assert embedder.dim == rt.store.embedding_dim()
    finally:
        rt.store.close()


def test_build_runtime_falls_back_to_adopted_dsn_after_env_scrubbed(
    store, monkeypatch
) -> None:
    """A second ``build_runtime()`` after the first scrubbed the env must not
    come up storeless; it should reuse the DSN captured by the adopted store."""
    import os

    from precis import runtime as runtime_mod
    from precis import secrets as secrets_mod
    from precis.runtime import build_runtime

    monkeypatch.setattr(secrets_mod, "_STORE", None)
    monkeypatch.setattr(secrets_mod, "_ADOPTED_DSN", None)
    monkeypatch.setenv("PRECIS_DATABASE_URL", store.dsn)
    monkeypatch.setenv("PRECIS_EMBEDDER", "mock")

    # First build adopts the store and scrubs PRECIS_DATABASE_URL.
    rt1 = build_runtime()
    assert rt1.store is not None
    assert rt1.store.dsn == store.dsn
    assert "PRECIS_DATABASE_URL" not in os.environ

    # Second build: env is gone, but the adopted DSN should be recovered.
    rt2 = build_runtime()
    assert rt2.store is not None
    assert rt2.store.dsn == store.dsn

    rt1.store.close()
    rt2.store.close()

    # The fallback path should also be reachable via a fresh process state:
    # when build_runtime is called with an explicit config and no database_url,
    # it still consults the adopted DSN.
    monkeypatch.setattr(secrets_mod, "_ADOPTED_DSN", store.dsn)
    monkeypatch.delenv("PRECIS_DATABASE_URL", raising=False)
    rt3 = build_runtime(runtime_mod.PrecisConfig())
    assert rt3.store is not None
    assert rt3.store.dsn == store.dsn
    rt3.store.close()


# ── boot-time store connect: ride out a transient outage, then crash ──
#
# Regression for the 2026-07-14 asa incident: a `precis serve` spawned
# during a node reboot (DB briefly unreachable) must NOT come up
# storeless — it should retry within a bounded budget and, if the DB is
# still down, raise so the parent respawns rather than serving a
# memory/gripe-less surface. See PrecisConfig.db_connect_retry_seconds.


def test_connect_store_retries_then_succeeds(monkeypatch) -> None:
    import precis.store as store_mod
    from precis.runtime import _connect_store_or_raise

    monkeypatch.setattr("time.sleep", lambda _s: None)
    calls = {"n": 0}
    sentinel = object()

    def flaky_connect(dsn):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("Network is unreachable")
        return sentinel

    monkeypatch.setattr(store_mod.Store, "connect", staticmethod(flaky_connect))
    got = _connect_store_or_raise("postgresql://x", retry_seconds=30.0)
    assert got is sentinel
    assert calls["n"] == 3


def test_connect_store_raises_after_budget(monkeypatch) -> None:
    import precis.store as store_mod
    from precis.runtime import _connect_store_or_raise

    monkeypatch.setattr("time.sleep", lambda _s: None)
    # monotonic jumps past the deadline after the first failure so the
    # budget is exhausted immediately (no real waiting in the test).
    ticks = iter([0.0, 100.0, 100.0, 100.0, 100.0])
    monkeypatch.setattr("time.monotonic", lambda: next(ticks))

    def always_fail(dsn):
        raise ConnectionError("Network is unreachable")

    monkeypatch.setattr(store_mod.Store, "connect", staticmethod(always_fail))
    import pytest

    with pytest.raises(ConnectionError):
        _connect_store_or_raise("postgresql://x", retry_seconds=30.0)


def test_connect_store_zero_budget_fails_fast(monkeypatch) -> None:
    import precis.store as store_mod
    from precis.runtime import _connect_store_or_raise

    slept = {"n": 0}
    monkeypatch.setattr("time.sleep", lambda _s: slept.__setitem__("n", slept["n"] + 1))
    calls = {"n": 0}

    def always_fail(dsn):
        calls["n"] += 1
        raise ConnectionError("Network is unreachable")

    monkeypatch.setattr(store_mod.Store, "connect", staticmethod(always_fail))
    import pytest

    with pytest.raises(ConnectionError):
        _connect_store_or_raise("postgresql://x", retry_seconds=0.0)
    assert calls["n"] == 1  # single attempt, no retry
    assert slept["n"] == 0  # never slept


def _migrations_dir():
    from pathlib import Path

    return Path(__file__).parent.parent / "src" / "precis" / "migrations"


# ── kind= accepts a handle code ──────────────────────


def test_expand_kind_code_record(runtime: PrecisRuntime) -> None:
    """A 2-char record code resolves to its kind name."""
    assert runtime._expand_kind_code("dr") == "draft"
    assert runtime._expand_kind_code("me") == "memory"
    assert runtime._expand_kind_code("pa") == "paper"


def test_expand_kind_code_known_kind_wins(runtime: PrecisRuntime) -> None:
    """A literal that's already a registered kind is never shadowed."""
    assert runtime._expand_kind_code("handle") == "handle"
    assert runtime._expand_kind_code("draft") == "draft"


def test_expand_kind_code_chunk_codes_untouched(runtime: PrecisRuntime) -> None:
    """Chunk codes are address-only — left for the normal unknown-kind path."""
    assert runtime._expand_kind_code("dc") == "dc"
    assert runtime._expand_kind_code("pc") == "pc"


def test_expand_kind_code_unknown_passthrough(runtime: PrecisRuntime) -> None:
    assert runtime._expand_kind_code("zz") == "zz"
    assert runtime._expand_kind_code("draftish") == "draftish"


def test_dispatch_kind_code_equivalent_to_name(copied_memory: PrecisRuntime) -> None:
    receipt = copied_memory.dispatch("put", {"kind": "me", "text": "Code example"})
    handle = receipt.split()[1]
    assert handle.startswith("me")
    for kind in ("me", "memory"):
        body, failed = copied_memory.dispatch_with_status(
            "get", {"kind": kind, "id": handle}
        )
        assert not failed and "Code example" in body


def test_dispatch_chunk_code_rejected_as_kind(runtime: PrecisRuntime) -> None:
    """``kind='dc'`` is not a put/get kind — it stays unresolved and errors."""
    out = runtime.dispatch("get", {"kind": "dc"})
    assert "[error:NotFound] unknown kind 'dc'" in out


# ── complete-result budgets ───────────────────────────────────────────


def test_in_process_dispatch_skips_context_budget(
    runtime: PrecisRuntime, monkeypatch
) -> None:
    monkeypatch.setenv("PRECIS_TOOL_RESULT_CONTEXT_BYTES", "1500")
    monkeypatch.setattr(runtime, "_render", lambda response: "x" * 5000)
    out, is_error = runtime.dispatch_with_status(
        "get", {"kind": "handle", "id": 648264}
    )
    assert is_error is False
    assert out == "x" * 5000


def test_agent_context_oversize_returns_fitted_head(
    runtime: PrecisRuntime, monkeypatch
) -> None:
    monkeypatch.setenv("PRECIS_TOOL_RESULT_CONTEXT_BYTES", "1500")
    monkeypatch.setattr(runtime, "_render", lambda response: "x" * 5000)
    out, is_error = runtime.dispatch_with_status(
        "get", {"kind": "handle", "id": 648264}, fold=True
    )
    assert is_error is False
    assert "… truncated: showing" in out
    assert len(out.encode("utf-8")) <= 2000


def test_frame_cap_fits_even_without_context_budget(
    runtime: PrecisRuntime, monkeypatch
) -> None:
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "400")
    monkeypatch.setattr(runtime, "_render", lambda response: "x" * 5000)
    out, is_error = runtime.dispatch_with_status(
        "get", {"kind": "handle", "id": 648264}
    )
    assert is_error is False
    assert "… truncated: showing" in out
    assert len(out.encode("utf-8")) <= 600


def test_transient_live_response_also_fits_oversize(runtime, monkeypatch):
    from precis.response import Response

    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "1000")
    monkeypatch.setattr(
        runtime,
        "_dispatch_inner",
        lambda *a: Response(body="live supplier fact\n" * 500, transient=True),
    )
    out, is_error = runtime.dispatch_with_status(
        "get", {"kind": "component", "id": "dogfood"}
    )
    assert is_error is False
    assert "… truncated: showing" in out


# ── gr540851: whole up to the transport cap, size is a meter ─────────


def _ledger_result_bytes(store: Store, marker: str) -> int | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT result_bytes FROM tool_calls WHERE verb='get' "
            "AND arg_sample::text LIKE %s ORDER BY ts DESC LIMIT 1",
            (f"%{marker}%",),
        ).fetchone()
    return row[0] if row else None


def test_default_get_13kb_returns_whole_and_logs_bytes(
    runtime_with_store: PrecisRuntime, store: Store, monkeypatch
) -> None:
    """No 4096 refusal by default: ~13 kB comes back whole; the size is
    the ledger's result_bytes meter."""
    monkeypatch.delenv("PRECIS_TOOL_RESULT_CONTEXT_BYTES", raising=False)
    monkeypatch.delenv("PRECIS_MAX_BODY_BYTES", raising=False)
    body = "\n".join(f"line {i} of prose padding" for i in range(500))
    assert 12_000 < len(body.encode("utf-8")) < 14_000
    monkeypatch.setattr(runtime_with_store, "_render", lambda response: body)
    marker = str(uuid4().int % 10**9)
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "handle", "id": marker}, fold=True
    )
    assert is_error is False
    assert out == body
    assert _ledger_result_bytes(store, marker) == len(body.encode("utf-8"))


def test_default_get_over_transport_cap_returns_head_and_outline(
    runtime_with_store: PrecisRuntime, store: Store, monkeypatch
) -> None:
    from precis.response import Response

    monkeypatch.delenv("PRECIS_TOOL_RESULT_CONTEXT_BYTES", raising=False)
    monkeypatch.delenv("PRECIS_MAX_BODY_BYTES", raising=False)
    body = "# Top\n" + "\n".join(f"line {i} of prose padding" for i in range(1400))
    assert len(body.encode("utf-8")) > 30_000
    # A kind with a search: the generic recovery names one. (``handle`` has
    # no search, so its truncation carries no ``next:`` line.)
    monkeypatch.setattr(
        runtime_with_store, "_dispatch_inner", lambda *a: Response(body=body)
    )
    monkeypatch.setattr(runtime_with_store, "_render", lambda response: body)
    marker = str(uuid4().int % 10**9)
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "memory", "id": marker}, fold=True
    )
    assert is_error is False
    assert "… truncated: showing" in out
    assert "outline:" in out
    assert "next:" in out
    assert len(out.encode("utf-8")) <= 24576
    assert _ledger_result_bytes(store, marker) == len(out.encode("utf-8"))
