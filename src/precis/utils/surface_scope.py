"""Compute disabled kinds for the active request."""

from __future__ import annotations

import os

from precis.kind_gate import parse_disabled
from precis.utils import inproc_context

_DISABLED_KINDS_ENV = "PRECIS_KINDS_DISABLED"


def surface_disabled_kinds() -> frozenset[str]:
    """The kinds gated off *this* surface right now.

    The union the verb gate honours: the env set (the spawned MCP
    server inherits the bridge's ``PRECIS_KINDS_DISABLED`` overlay, the
    same boot-time read ``precis.kind_gate`` makes) plus the in-process
    tick's ``disabled_kinds`` — the ContextVar twin for the OSS loop,
    where the worker's own env would answer for the wrong run.
    """
    disabled = parse_disabled(os.environ.get(_DISABLED_KINDS_ENV))
    ctx = inproc_context.current()
    if ctx is not None and ctx.disabled_kinds:
        disabled = disabled | frozenset(kind for kind, _hint in ctx.disabled_kinds)
    return disabled
