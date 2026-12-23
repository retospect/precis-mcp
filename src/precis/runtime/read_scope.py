"""Kind checks shared by the read-only server and handle redirects."""

import os
from typing import Any

# The stock read-only profile is limited to packaged local reads.
# The separate bridge scope is set explicitly for its mounted providers.
READ_KIND_ALLOWLIST = frozenset({"memory", "todo", "seal", "skill"})


def _next_read(verb: str) -> str:
    """The call a kind refusal names, with the kind left for the reader to
    pick from the options."""
    if verb == "search":
        return 'search {"q": "<what to find>", "t": "<one of the options>"}'
    return 'get {"path": "<one of the options>/get", "id": "<id>"}'


def kind_refusal(verb: str, kind: Any) -> str | None:
    """The refusal text when a read-only ``get``/``search`` names a kind
    outside :data:`READ_KIND_ALLOWLIST` (or none at all), else ``None``.
    ``more`` carries no kind and is never gated.
    """
    if verb not in ("get", "search"):
        return None
    from precis.acting_user import BRIDGE_READ_KINDS_ENV

    bridge_kinds = os.environ.get(BRIDGE_READ_KINDS_ENV)
    if bridge_kinds is not None:
        allowed = frozenset(bridge_kinds.split(",")) - {""}
        names = [name.strip() for name in str(kind or "").split(",")]
        if all(name in allowed for name in names):
            return None
        return (
            f"[error:BadInput] {verb} of kind {kind!r} is outside the bridge's "
            f"read scope\n  options: {', '.join(sorted(allowed))}\n"
            f"  next: {_next_read(verb)}"
        )
    names = [k.strip() for k in str(kind or "").split(",") if k.strip()]
    if names and all(n in READ_KIND_ALLOWLIST for n in names):
        return None
    shown = ", ".join(names) if names else "(no kind)"
    return (
        f"[error:BadInput] {verb} of kind {shown!r} is not served by the sandbox "
        "read-only MCP: it answers corpus and local kinds only, never live-fetch "
        "or paid kinds\n"
        f"  options: {', '.join(sorted(READ_KIND_ALLOWLIST))}\n"
        f"  next: {_next_read(verb)}; fetch the page or "
        "paid result outside the sandbox and pass it in as a script input"
    )
