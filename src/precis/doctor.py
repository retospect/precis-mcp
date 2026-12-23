"""Read-only checks for the installed memory and factory host.

The database checks use the configured store. Bootstrap runs read-only.
The vault check reports counts only. The optional roles check reads
the existing PostgreSQL catalog.
"""

from __future__ import annotations

import logging
import os
import platform
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from precis.utils.db import with_tcp_keepalive

if TYPE_CHECKING:
    from precis.config import PrecisConfig
    from precis.store import Store


log = logging.getLogger(__name__)

#: Check outcome levels. ``FAIL`` alone moves the CLI exit code.
OK = "ok"
WARN = "warn"
FAIL = "fail"


@dataclass(frozen=True, slots=True)
class Check:
    """One doctor check result.

    ``next`` is the remediation command printed on failure — the spec's
    "one line per check with the next command on failure". It is empty
    for passing checks and for warnings that need no command.
    """

    name: str
    level: str
    detail: str = ""
    next: str = ""


# Optional roles checks apply only to installations that use tiered roles.
_TIERED_DB_ROLES: tuple[str, ...] = (
    "agent_ro",
    "agent_rw",
    "precis_ingress",
    "precis_system",
)

#: Extensions the schema requires (migrate bootstrap creates the latter
#: two; ``vector`` must already be installed by the operator / setup).
_REQUIRED_EXTENSIONS: tuple[str, ...] = ("vector", "pg_trgm", "btree_gist")

#: Fallback Python floor when the installed dist's Requires-Python
#: metadata is unreadable (running from a checkout, not a wheel).
_MIN_PYTHON: tuple[int, int] = (3, 12)

#: Heartbeat freshness budget, seconds. Same order as the /status
#: panel's stale threshold; generous so a timer-skewed host isn't
#: flagged for a beat that is merely late.
_HEARTBEAT_STALE_S = 900

# Keep database and remote embedder diagnostics bounded.
_PROBE_TIMEOUT_S = 5.0


# ── small helpers ──────────────────────────────────────────────────────────


def _guard(fn, *args: Any, **kwargs: Any) -> Check:
    """Run one check, converting a crash into a FAIL line.

    A check that raises (missing table, unexpected schema, half-set-up
    install) is precisely what doctor exists to surface — it must not
    take the whole report down with it.
    """
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        name = getattr(fn, "_check_name", getattr(fn, "__name__", "check"))
        # First line only: psycopg connect failures can be multi-line
        # (one entry per resolved address), which would break the
        # one-line-per-check report shape.
        short = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        return Check(
            name=name.removeprefix("_check_"),
            level=FAIL,
            detail=f"check failed: {type(exc).__name__}: {short[:160]}",
            next="check the vault configuration with the database owner",
        )


@contextmanager
def _quiet_and_read_only() -> Iterator[None]:
    """Mute boot chatter and suppress boot's write sites for the sweep.

    Only the ``precis`` logger is muted — a global ``logging.disable``
    would also eat a web process's concurrent request logs while the
    ``/status`` Setup tab runs the same sweep.
    """
    prev = os.environ.get("PRECIS_MCP_READ_ONLY")
    os.environ["PRECIS_MCP_READ_ONLY"] = "1"
    precis_log = logging.getLogger("precis")
    prev_level = precis_log.level
    precis_log.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        precis_log.setLevel(prev_level)
        if prev is None:
            os.environ.pop("PRECIS_MCP_READ_ONLY", None)
        else:
            os.environ["PRECIS_MCP_READ_ONLY"] = prev


def _min_python() -> tuple[int, int]:
    """The ``>=X.Y`` floor from Requires-Python, else :data:`_MIN_PYTHON`."""
    try:
        from importlib.metadata import metadata

        spec = metadata("precis-mcp").get("Requires-Python") or ""
        m = re.search(r">=\s*(\d+)\.(\d+)", spec)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return _MIN_PYTHON


def _extra_for_module(module: str) -> str | None:
    """Map an import name to its ``[extra]`` via O3's extras table.

    ``precis.cli.main._EXTRA_FOR_MODULE`` lands with O3
    (worktree-g-ingest-metadata); until that commit is on main the
    lookup simply returns ``None`` and the report names the bare
    module. Import is lazy so this module stays importable either way.
    """
    try:
        from precis.cli import main as _cli_main
    except ImportError:
        return None
    table = getattr(_cli_main, "_EXTRA_FOR_MODULE", None)
    if not table:
        return None
    return table.get(module.split(".")[0])


# ── individual checks ──────────────────────────────────────────────────────


def _check_python() -> Check:
    floor = _min_python()
    ver = platform.python_version()
    if sys.version_info >= floor:
        return Check("python", OK, f"{ver} (>= {floor[0]}.{floor[1]})")
    return Check(
        "python",
        FAIL,
        f"{ver} < required {floor[0]}.{floor[1]}",
        next="install a newer Python",
    )


def _check_dsn(dsn: str | None) -> Check:
    """DSN configured + answers a bare connect. No DSN text is printed —
    it may carry a password."""
    if not dsn:
        return Check(
            "database",
            FAIL,
            "no PRECIS_DATABASE_URL configured",
            next="set PRECIS_DATABASE_URL",
        )
    import psycopg

    try:
        with psycopg.connect(
            with_tcp_keepalive(dsn), connect_timeout=int(_PROBE_TIMEOUT_S)
        ) as conn:
            conn.execute("SELECT 1").fetchone()
    except Exception as exc:
        short = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        return Check(
            "database",
            FAIL,
            f"connect failed: {type(exc).__name__}: {short[:160]}",
            next="check PRECIS_DATABASE_URL and database availability",
        )
    return Check("database", OK, "connected")


def _check_extensions(store: Store) -> Check:
    with store.pool.connection() as conn:
        rows = conn.execute("SELECT extname FROM pg_extension").fetchall()
    have = {str(r[0]) for r in rows}
    missing = [e for e in _REQUIRED_EXTENSIONS if e not in have]
    if missing:
        return Check(
            "extensions",
            FAIL,
            "missing: " + ", ".join(missing),
            next="review required PostgreSQL extensions with the database owner",
        )
    return Check("extensions", OK, ", ".join(_REQUIRED_EXTENSIONS))


def _check_migrations(dsn: str) -> Check:
    from precis.store.migrate import packaged_migrator

    status = packaged_migrator(dsn).schema_status()
    if status.pending:
        return Check(
            "migrations",
            FAIL,
            f"{len(status.pending)} pending",
            next="precis migrate",
        )
    if status.ahead:
        return Check(
            "migrations",
            WARN,
            f"{len(status.ahead)} applied migration(s) newer than this build",
        )
    return Check("migrations", OK, "ledger at head")


def _check_vault(store: Store) -> Check:
    """``vault.list()`` succeeding proves the vault schema is migrated and
    readable. Prints only the count — never names or hints."""
    from precis import secrets as vault

    try:
        entries = vault.list_secrets(store=store)
    except Exception as exc:
        return Check(
            "vault",
            FAIL,
            f"vault.list() failed: {type(exc).__name__} — vault._key provisioned?",
            next="check the vault configuration with the database owner",
        )
    return Check(
        "vault", OK, f"{len(entries)} entr{'y' if len(entries) == 1 else 'ies'}"
    )


def _check_pepper(store: Store) -> Check:
    from precis.users import resolve_pepper

    if resolve_pepper(store=store):
        return Check("pepper", OK, "configured")
    return Check(
        "pepper",
        WARN,
        "PRECIS_WEB_PASSWORD_PEPPER is unconfigured",
    )


def _check_roster(store: Store) -> Check:
    n = store.count_web_users()
    if n == 0:
        return Check(
            "roster",
            FAIL,
            "no accounts available for user sessions",
            next="check the account roster on the original installation",
        )
    # Multi-user S3 adds the role column + the "at least one enabled
    # admin" half of this check; before it lands every account is
    # fully authorised, so non-empty is the whole verdict.
    return Check("roster", OK, f"{n} user{'s' if n != 1 else ''}")


def _bge_m3_cached() -> bool:
    """True when the HF hub cache holds a BAAI/bge-m3 snapshot on disk."""
    cache = os.environ.get("HF_HUB_CACHE") or os.path.join(
        os.environ.get("HF_HOME", "~/.cache/huggingface"), "hub"
    )
    snapshots = os.path.join(
        os.path.expanduser(cache), "models--BAAI--bge-m3", "snapshots"
    )
    try:
        return any(os.scandir(snapshots))
    except OSError:
        return False


def _check_embedder(cfg: PrecisConfig) -> Check:
    name = str(getattr(cfg, "embedder", "mock"))
    if name == "mock":
        return Check("embedder", OK, "mock")
    if name == "bge-m3":
        import importlib.util

        if importlib.util.find_spec("sentence_transformers") is None:
            return Check(
                "embedder",
                FAIL,
                "bge-m3 configured but sentence_transformers is not installed",
                next="pip install 'precis-mcp[embed]'",
            )
        if _bge_m3_cached():
            return Check("embedder", OK, "bge-m3 cached")
        return Check(
            "embedder",
            FAIL,
            "bge-m3 weights not in the HF cache — first embed would fetch ~2 GB",
            next="check the local bge-m3 model cache",
        )
    if name == "remote":
        url = getattr(cfg, "embedder_url", None)
        if not url:
            return Check(
                "embedder",
                FAIL,
                "embedder=remote but PRECIS_EMBEDDER_URL is unset",
                next="set PRECIS_EMBEDDER_URL",
            )
        import httpx

        from precis.utils.http import call_with_backoff

        endpoints = [e.strip().rstrip("/") for e in url.split(",") if e.strip()]
        for ep in endpoints:

            def _get(ep: str = ep) -> httpx.Response:
                return httpx.get(f"{ep}/healthz", timeout=_PROBE_TIMEOUT_S)

            try:
                resp = call_with_backoff(_get, service="doctor-probe")
            except Exception:
                continue
            if resp.status_code == 200:
                return Check("embedder", OK, f"remote answers ({ep})")
        return Check(
            "embedder",
            FAIL,
            f"no remote embedder endpoint answers /healthz ({len(endpoints)} tried)",
            next="precis serve-embeddings (on the embedder host)",
        )
    return Check("embedder", FAIL, f"unknown embedder {name!r}")


def _check_kinds(store: Store | None, cfg: PrecisConfig) -> Check:
    """Reproduce the server's boot sweep and list the kinds it would log.

    Runs ``precis.dispatch.boot`` read-only (``PRECIS_MCP_READ_ONLY``)
    with the configured roots, then reads ``hub.loadabilities`` — the
    same verdicts the cold-start banner prints. ImportError-derived
    failures are annotated with the ``[extra]`` that provides the
    missing module (O3's table). Always WARN: a minimal install
    legitimately darks kinds.
    """
    from precis.dispatch import boot
    from precis.kind_gate import parse_disabled, parse_disabled_reasons

    with _quiet_and_read_only():
        hub = boot(
            store=store,
            embedder=None,
            precis_root=cfg.root,
            precis_roots=cfg.roots,
            python_roots=cfg.python_roots,
            md_roots=cfg.md_roots,
            kinds_disabled=parse_disabled(cfg.kinds_disabled),
            kinds_disabled_reasons=parse_disabled_reasons(cfg.kinds_disabled),
        )
    dark = {k: v for k, v in hub.loadabilities.items() if not v.loaded}
    if not dark:
        return Check("kinds", OK, f"{len(hub.kinds)} kinds live, none dark")
    notes: list[str] = []
    extras: set[str] = set()
    missing_re = re.compile(r"No module named ['\"]([^'\"]+)['\"]")
    for kind in sorted(dark):
        reason = dark[kind].reason or "?"
        extra = None
        m = missing_re.search(reason)
        if m:
            extra = _extra_for_module(m.group(1))
        if extra:
            extras.add(extra)
            notes.append(f"{kind} ({reason} — needs [{extra}])")
        else:
            notes.append(f"{kind} ({reason})")
    detail = f"{len(hub.kinds)} live, {len(dark)} unavailable: " + "; ".join(notes)
    nxt = f"uv sync --extra {' --extra '.join(sorted(extras))}" if extras else ""
    return Check("kinds", WARN, detail, next=nxt)


def _check_heartbeat(store: Store) -> Check:
    from datetime import UTC, datetime

    beats = store.recent_heartbeats()
    live = [b for b in beats if not (b.meta or {}).get("retired")]
    if not live:
        return Check(
            "heartbeat",
            WARN,
            "no host_heartbeat rows — worker never reported",
        )
    newest = max(b.ts for b in live)
    age = (datetime.now(UTC) - newest).total_seconds()
    if age <= _HEARTBEAT_STALE_S:
        return Check("heartbeat", OK, f"last beat {int(age)}s ago")
    return Check(
        "heartbeat",
        WARN,
        f"last beat {int(age // 60)} min ago — worker not running?",
    )


def _check_roles(store: Store) -> Check:
    """Check that the configured tiered roles exist."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
            (list(_TIERED_DB_ROLES),),
        ).fetchall()
    have = {str(r[0]) for r in rows}
    missing = [r for r in _TIERED_DB_ROLES if r not in have]
    if missing:
        return Check(
            "roles",
            FAIL,
            "missing DB roles: " + ", ".join(missing),
            next="check this installation's tiered roles with its database owner",
        )
    return Check("roles", OK, ", ".join(_TIERED_DB_ROLES))


# ── the sweep ──────────────────────────────────────────────────────────────


def run_checks(
    *,
    cfg: PrecisConfig | None = None,
    dsn: str | None = None,
    store: Store | None = None,
    roles: bool = False,
) -> list[Check]:
    """Run every doctor check, in report order.

    Pass a store to reuse a connection pool. A failed connection leaves
    dependent diagnostics in the report with a reason for skipping them.
    """
    if cfg is None:
        from precis.config import load_config

        cfg = load_config()
    if dsn is None:
        dsn = getattr(store, "dsn", None) or cfg.database_url

    checks: list[Check] = [_guard(_check_python)]

    if store is not None:
        # Caller's live store (the /status route): connectivity proven.
        checks.append(Check("database", OK, "connected"))
    else:
        checks.append(_guard(_check_dsn, dsn))

    own_store: Store | None = None
    if store is None and dsn and checks[-1].level != FAIL:
        try:
            from precis.store import Store as _Store

            own_store = _Store.connect(dsn)
            store = own_store
        except Exception:
            log.debug("doctor: store connect failed after DSN probe", exc_info=True)
        if store is not None:
            # Same bind every DB-touching command performs (the static
            # walk in tests/test_cli_binds_store.py demands it before a
            # callee that can reach the router — the kinds sweep's boot
            # references handler methods that do). Also genuinely
            # useful: ``requires_setting`` gates then read live DB
            # overrides, matching what ``precis serve`` sees.
            from precis.cli._common import bind_process_store

            bind_process_store(store)

    def _db(fn, *args: Any) -> Check:
        if store is None:
            return Check(
                fn.__name__.removeprefix("_check_"),
                FAIL,
                "skipped — database unavailable",
            )
        return _guard(fn, store, *args)

    checks.append(_db(_check_extensions))
    # The ledger diff opens its own psycopg connection — run it only
    # after a successful connect, or a dead host costs a second long
    # connect wait inside the report.
    if store is None:
        checks.append(Check("migrations", FAIL, "skipped — database unavailable"))
    elif dsn:
        checks.append(_guard(_check_migrations, dsn))
    else:
        checks.append(Check("migrations", FAIL, "skipped — no DSN for the ledger diff"))
    checks.append(_db(_check_vault))
    checks.append(_db(_check_pepper))
    checks.append(_db(_check_roster))
    checks.append(_guard(_check_embedder, cfg))
    checks.append(_guard(_check_kinds, store, cfg))
    checks.append(_db(_check_heartbeat))
    if roles:
        checks.append(_db(_check_roles))

    if own_store is not None:
        own_store.close()
    return checks


def has_failures(checks: list[Check]) -> bool:
    """True when any check failed — the CLI's exit-code signal."""
    return any(c.level == FAIL for c in checks)


__all__ = [
    "FAIL",
    "OK",
    "WARN",
    "Check",
    "has_failures",
    "run_checks",
]
