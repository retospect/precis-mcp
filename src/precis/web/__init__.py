"""Composable ``mcp-dispatch-web`` services for Précis plugins.

Exports resolve lazily via PEP 562 so ``python -m precis.web.load`` starts
without triggering a ``runpy`` double-import ``RuntimeWarning``.

The standalone precis-web distribution owns the browser frame, sign-in
and operator-managed password changes. Its public and private Load views
share make_service and the same filtered projection. The credential
record stays here so local operators can rotate a verifier atomically
without importing the UI. No session secret is stored in this record.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from precis.web.load import (
        DEFAULT_FAIL_CLOSED_SCOPE,
        LOAD_SCOPE,
        MIN_SECRET_BYTES,
        DualAuth,
        build_prod_web_app,
        build_web_app,
        create_prod_app,
        default_scope_policy,
        main,
        make_service,
        render_load_html,
        service,
    )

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


def __getattr__(name: str) -> Any:
    if name in __all__:
        from precis.web import load

        return getattr(load, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
