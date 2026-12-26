"""Composable ``mcp-dispatch-web`` service for model availability (``/load``).

Exposes ``GET /load`` (HTML with unified headroom bullet bars), ``GET /load/toon``
and ``GET /load/json`` under the host's deny-by-default authentication umbrella
and shared :class:`~mcp_dispatch_web.ScopePolicy`. Read-only: never writes to
the database and declares zero public routes.

The page and its routes live in the store-free ``precis_load.web``. This module
binds them to the host ``Store`` and builds the authenticated production app.
"""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

from mcp_dispatch import Dispatch
from mcp_dispatch_web import (
    AppConfig,
    Authenticator,
    PasswordAuth,
    PasswordUser,
    Principal,
    ScopePolicy,
    StaticBearerAuth,
    WebApp,
    WebService,
    render_page,
)
from precis_load import web as load_web
from precis_load.source import LoadSource
from precis_load.web import render as _render
from precis_load.web import render_load_html
from precis_load.web import service as _routes
from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.routing import Route
from starlette.types import ASGIApp

from precis.load import availability as availability
from precis.load import view
from precis.load.availability import OfferingAvailability as OfferingAvailability
from precis.load.availability import WindowEval as WindowEval
from precis.load.overlay import BILLING_CLASSES as BILLING_CLASSES
from precis.load.plugin import Load
from precis.load.plugin import _interpret_query as _interpret_query
from precis.load.plugin import _row_matches as _row_matches
from precis.web import common
from precis.web.common import (
    DEFAULT_FAIL_CLOSED_SCOPE,
    LOAD_SCOPE,
    MIN_SECRET_BYTES,
    default_scope_policy,
    read_secret,
)

#: Private names kept until 11.0.0 for precis-web releases that predate
#: ``precis.web.common``.
_read_secret = read_secret
_DEFAULT_STORE_CACHE = common._DEFAULT_STORE_CACHE
log = logging.getLogger(__name__)

# Preserve private rendering names during rolling upgrades. The implementation
# lives in the shared renderer. Drop these names with the other 10.x aliases.
_CADENCE_SHORT = _render._CADENCE_SHORT
_PAGE_CSS = _render._PAGE_CSS
_POOL_FILTERS = _render._POOL_FILTERS
_VALID_GROUPS = _render._VALID_GROUPS
_VENDOR_CHOICES = _render._VENDOR_CHOICES
_bar_numbers_for_row = _render._bar_numbers_for_row
_e = _render._e
_fmt_fresh_compact = _render._fmt_fresh_compact
_fmt_num = _render._fmt_num
_fmt_reset_compact = _render._fmt_reset_compact
_href = _render._href
_render_bar = _render._render_bar
_render_footer = _render._render_footer
_render_model_cell = _render._render_model_cell
_render_offerings_table = _render._render_offerings_table
_render_pills = _render._render_pills
_render_raw_pools = _render._render_raw_pools
_render_status_badge = _render._render_status_badge
_selection = _render._selection
_normalize_params = _routes._normalize_params


def _collect_filtered(
    store: Any | None,
    *,
    billing: str,
    sort: str,
    groups: list[str] | None,
    excluded: tuple[str, ...],
    text_tokens: tuple[str, ...],
) -> view.LoadView:
    """Keep the original store-first helper while sharing all query handling."""
    return _routes._collect_filtered(
        view.PgLoadSource(store),
        billing=billing,
        sort=sort,
        groups=groups,
        excluded=excluded,
        text_tokens=text_tokens,
    )


def _open_default_store(database_url: str | None = None) -> Any | None:
    """Old name of ``common.open_default_store``; a patch on either name applies."""
    return common.open_default_store(database_url)


def _resolve_request_store(
    request: Request, get_store: Callable[[], Any | None] | None
) -> Any | None:
    if get_store is not None:
        return get_store()
    app_state = getattr(request.app, "state", None)
    attached = getattr(app_state, "store", None) if app_state is not None else None
    if attached is not None:
        return attached
    return _open_default_store()


def make_service(
    get_store: Callable[[], Any | None] | None = None,
    *,
    prefix: str = "/load",
    scopes: frozenset[str] = frozenset({LOAD_SCOPE}),
    renderer: Callable[[Request, str, str], HTMLResponse] = render_page,
) -> WebService:
    """Build the authenticated, read-only ``WebService`` for ``/load``."""

    def _get_source(request: Request) -> LoadSource:
        # Runs on the worker thread, so opening the store never blocks the loop.
        return view.PgLoadSource(_resolve_request_store(request, get_store))

    return load_web.make_service(
        _get_source, prefix=prefix, scopes=scopes, renderer=renderer
    )


class DualAuth:
    """Composite authenticator pairing browser cookies with Bearer ``/mcp`` tokens."""

    def __init__(
        self,
        cookie_auth: Authenticator,
        bearer_auth: Authenticator | None = None,
    ) -> None:
        self._cookie = cookie_auth
        self._bearer = bearer_auth

    def authenticate_bearer(self, token: str) -> Principal | None:
        """Delegate Bearer verification to *bearer_auth*, if configured."""
        if self._bearer is None:
            return None
        return self._bearer.authenticate_bearer(token)

    def authenticate_cookie(self, request: Request) -> Principal | None:
        """Delegate browser session cookie verification to *cookie_auth*."""
        return self._cookie.authenticate_cookie(request)

    def login_path(self) -> str | None:
        """Return the browser login path from *cookie_auth*."""
        return self._cookie.login_path()

    def auth_routes(self) -> Sequence[Route]:
        """Return the browser auth routes from *cookie_auth*."""
        return self._cookie.auth_routes()


def build_web_app(
    *,
    store: Any | None = None,
    get_store: Callable[[], Any | None] | None = None,
    auth: Authenticator | None = None,
    policy: ScopePolicy | None = None,
    public_origin: str = "http://127.0.0.1:8000",
    trusted_proxies: frozenset[str] = frozenset(),
    site_title: str = "Précis Load",
    extra_services: Sequence[WebService] = (),
    mount_mcp: bool = True,
) -> WebApp:
    """Build a composed :class:`WebApp` mounting ``/load`` and stateless ``/mcp``."""
    store_getter = get_store or (lambda: store)
    dispatch = Dispatch(builtin_skills=False)
    dispatch.add("load", Load)

    def _make_call(_principal: Principal) -> Any:
        return nullcontext(SimpleNamespace(store=store_getter()))

    services = (make_service(store_getter), *extra_services)
    eff_policy = policy if policy is not None else default_scope_policy()
    return WebApp(
        dispatch,
        services,
        auth=auth,
        policy=eff_policy,
        config=AppConfig(
            site_title=site_title,
            public_origin=public_origin,
            trusted_proxies=trusted_proxies,
            make_call=_make_call,
            mount_mcp=mount_mcp,
        ),
    )


def build_prod_web_app(
    env: Mapping[str, str] | None = None, *, mount_mcp: bool = True
) -> WebApp:
    """Build the production :class:`WebApp` from environment variables / secret files.

    Required configuration (fails loud — never drops into ``auth=None``):
    - ``PRECIS_WEB_PUBLIC_ORIGIN`` (e.g. ``https://precis.example.ts.net:8443``)
    - ``PRECIS_WEB_USER`` (e.g. ``reto``)
    - ``PRECIS_WEB_PASSWORD_HASH`` or ``PRECIS_WEB_PASSWORD_HASH_FILE``
    - ``PRECIS_WEB_SECRET`` or ``PRECIS_WEB_SECRET_FILE`` (at least 32 UTF-8 bytes)

    Optional configuration:
    - ``PRECIS_WEB_USER_SCOPES`` (default ``load:read``)
    - ``PRECIS_WEB_BEARER_TOKEN`` or ``PRECIS_WEB_BEARER_TOKEN_FILE``
    - ``PRECIS_WEB_BEARER_SCOPES`` (default ``load:read``)
    - ``PRECIS_WEB_TRUSTED_PROXIES`` (e.g. ``127.0.0.1,::1`` behind Tailscale serve)
    - ``PRECIS_WEB_SITE_TITLE`` (default ``Précis Load``)
    - ``PRECIS_DATABASE_URL`` or ``PRECIS_DATABASE_URL_FILE``
    """
    cfg = os.environ if env is None else env
    origin = (cfg.get("PRECIS_WEB_PUBLIC_ORIGIN") or "").strip()
    user = (cfg.get("PRECIS_WEB_USER") or "").strip()
    if not origin:
        raise ValueError("Missing required PRECIS_WEB_PUBLIC_ORIGIN.")
    if not user:
        raise ValueError("Missing required PRECIS_WEB_USER.")
    if cfg.get("PRECIS_WEB_CREDENTIAL_FILE", "").strip():
        raise ValueError(
            "Managed credentials require the standalone precis-web server."
        )
    pw_hash = read_secret(
        cfg, "PRECIS_WEB_PASSWORD_HASH", "PRECIS_WEB_PASSWORD_HASH_FILE", required=True
    )
    secret_raw = read_secret(
        cfg, "PRECIS_WEB_SECRET", "PRECIS_WEB_SECRET_FILE", required=True
    )
    assert pw_hash is not None and secret_raw is not None
    secret_bytes = secret_raw.encode("utf-8")
    if len(secret_bytes) < MIN_SECRET_BYTES:
        raise ValueError(
            f"PRECIS_WEB_SECRET must be at least {MIN_SECRET_BYTES} bytes."
        )

    scopes_raw = (cfg.get("PRECIS_WEB_USER_SCOPES") or LOAD_SCOPE).strip()
    user_scopes = frozenset(s.strip() for s in scopes_raw.split(",") if s.strip())
    users = {user: PasswordUser(pw_hash, user_scopes)}
    browser = PasswordAuth(users, secret_bytes, public_origin=origin)
    bearer_tok = read_secret(
        cfg,
        "PRECIS_WEB_BEARER_TOKEN",
        "PRECIS_WEB_BEARER_TOKEN_FILE",
        required=False,
    )
    bearer_auth: Authenticator | None = None
    if bearer_tok:
        bearer_scopes_raw = (cfg.get("PRECIS_WEB_BEARER_SCOPES") or LOAD_SCOPE).strip()
        bearer_scopes = frozenset(
            s.strip() for s in bearer_scopes_raw.split(",") if s.strip()
        )
        bearer_auth = StaticBearerAuth(
            {bearer_tok: Principal("mcp-client", bearer_scopes)}
        )

    dsn_override = read_secret(
        cfg, "PRECIS_DATABASE_URL", "PRECIS_DATABASE_URL_FILE", required=False
    )
    proxies_raw = (cfg.get("PRECIS_WEB_TRUSTED_PROXIES") or "").strip()
    trusted_proxies = frozenset(p.strip() for p in proxies_raw.split(",") if p.strip())
    title = (cfg.get("PRECIS_WEB_SITE_TITLE") or "Précis Load").strip()
    auth = DualAuth(browser, bearer_auth)
    return build_web_app(
        get_store=lambda: _open_default_store(dsn_override),
        auth=auth,
        mount_mcp=mount_mcp,
        public_origin=origin,
        trusted_proxies=trusted_proxies,
        site_title=title,
    )


def create_prod_app(env: Mapping[str, str] | None = None) -> ASGIApp:
    """ASGI factory for production launch.

    Prefer ``python -m precis.web.load --host 127.0.0.1 --port <PORT>``, which
    invokes :meth:`WebApp.serve` and unconditionally passes
    ``proxy_headers=False``. If launching via uvicorn directly, always pass
    ``--no-proxy-headers``:
    ``uvicorn precis.web.load:create_prod_app --factory --host 127.0.0.1 --port <PORT> --no-proxy-headers``.
    """
    return build_prod_web_app(env).asgi


def main(argv: Sequence[str] | None = None) -> int:
    """Run the production ``/load`` + ``/mcp`` server with ``proxy_headers=False``."""
    parser = argparse.ArgumentParser(
        prog="python -m precis.web.load",
        description="Serve the authenticated Précis /load web page and /mcp endpoint.",
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)."
    )
    parser.add_argument(
        "--port", type=int, default=8080, help="Bind port (default 8080)."
    )
    args = parser.parse_args(argv)
    app = build_prod_web_app()
    app.serve(host=args.host, port=args.port)
    return 0


#: Entry point target for ``[project.entry-points."mcp_dispatch.web"]``.
service: WebService = make_service()

if __name__ == "__main__":
    raise SystemExit(main())

__all__ = [
    "DEFAULT_FAIL_CLOSED_SCOPE",
    "LOAD_SCOPE",
    "MIN_SECRET_BYTES",
    "DualAuth",
    "build_prod_web_app",
    "build_web_app",
    "create_prod_app",
    "default_scope_policy",
    "main",
    "make_service",
    "render_load_html",
    "service",
]
