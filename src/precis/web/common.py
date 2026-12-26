"""Host helpers shared by the Précis web services and the precis-web portal.

Secrets, the default read-only ``Store`` and the fail-closed scope policy.
Importing this module never imports ``precis.web.load``.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import psycopg
from mcp_dispatch_web import ScopePolicy
from precis_load.web import LOAD_SCOPE

DEFAULT_FAIL_CLOSED_SCOPE = "admin"
MIN_SECRET_BYTES = 32

_DEFAULT_STORE_CACHE: dict[str, Any] = {}
#: Requests open the default store from worker threads; connect once per DSN.
_DEFAULT_STORE_LOCK = threading.Lock()


def open_default_store(database_url: str | None = None) -> Any | None:
    """Open or reuse a read-only Store from *database_url* or ``PRECIS_DATABASE_URL``."""
    from precis.config import load_config
    from precis.store import Store

    dsn: str | None = database_url
    if not dsn:
        try:
            dsn = load_config().database_url
        except (ValueError, OSError):
            return None
    if not dsn:
        return None
    with _DEFAULT_STORE_LOCK:
        cached = _DEFAULT_STORE_CACHE.get(dsn)
        if cached is not None:
            return cached
        try:
            store = Store.connect(dsn)
        except (psycopg.Error, OSError, ValueError):
            return None
        _DEFAULT_STORE_CACHE[dsn] = store
        return store


def read_secret(
    cfg: Mapping[str, str],
    env_key: str,
    file_key: str,
    *,
    required: bool,
) -> str | None:
    """Read a secret from *env_key* or *file_key* (mode 600 file), failing loud."""
    direct = (cfg.get(env_key) or "").strip()
    path_raw = (cfg.get(file_key) or "").strip()
    if direct and path_raw:
        raise ValueError(f"Set only one of {env_key} or {file_key}, not both.")
    if path_raw:
        try:
            value = Path(path_raw).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ValueError(f"Cannot read {file_key} ({path_raw!r}): {exc}") from None
        if not value:
            raise ValueError(f"{file_key} ({path_raw!r}) is empty.")
        return value
    if direct:
        return direct
    if required:
        raise ValueError(f"Missing required secret: set {env_key} or {file_key}.")
    return None


def default_scope_policy(
    extra_kinds: Mapping[str, frozenset[str]] | None = None,
) -> ScopePolicy:
    """Fail-closed ``ScopePolicy`` requiring explicit ``load:read`` and ``admin`` default."""
    kinds: dict[str, frozenset[str]] = {"load": frozenset({LOAD_SCOPE})}
    if extra_kinds:
        kinds.update({k: frozenset(v) for k, v in extra_kinds.items()})
    return ScopePolicy(
        kinds,
        default_scopes=frozenset({DEFAULT_FAIL_CLOSED_SCOPE}),
    )


__all__ = [
    "DEFAULT_FAIL_CLOSED_SCOPE",
    "LOAD_SCOPE",
    "MIN_SECRET_BYTES",
    "default_scope_policy",
    "open_default_store",
    "read_secret",
]
