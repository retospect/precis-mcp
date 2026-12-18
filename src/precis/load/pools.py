"""Which ledger pool carries each probed window. Standard library only.

One map for every reader and writer: :mod:`precis.load.view` joins and
records through it, and the per-host ``quota_probe`` job persists through
it. A window absent here prints but never records.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

#: (vendor, window) -> the ``external_rate_limits`` pool key
#: (``llm:<account>:<window>``) that carries it.
POOL_KEYS: Mapping[tuple[str, str], str] = MappingProxyType(
    {
        ("claude", "5h"): "llm:claude-sub:5h",
        ("claude", "7d"): "llm:claude-sub:7d",
        ("codex", "5h"): "llm:codex:5h",
        ("codex", "week"): "llm:codex:weekly",
        ("agy", "gemini-5h"): "llm:agy:gemini5h",
        ("agy", "gemini-weekly"): "llm:agy:geminiweekly",
        ("agy", "3p-5h"): "llm:agy:3p5h",
        ("agy", "3p-weekly"): "llm:agy:3pweekly",
        ("kimi", "5h"): "llm:kimi:5h",
        ("kimi", "month"): "llm:kimi:monthly",
        ("devin", "week"): "llm:devin:sessions",
    }
)

#: How a source is read: ``passive`` reads a file the vendor CLI already
#: wrote; ``active`` runs the CLI (agy) or a vendor call (Claude's
#: ``quota_check``) to get a fresh figure.
POOL_PROBE_MODE: Mapping[str, str] = MappingProxyType(
    {
        "codex": "passive",
        "codex rollout": "passive",
        "agy": "active",
        "claude": "active",
        "kimi": "active",
    }
)


def pool_key(vendor: str, window: str, account: str | None = None) -> str | None:
    """The pool key for one window, with its account segment replaced by
    ``account`` when a host's login writes under a different account name."""
    key = POOL_KEYS.get((vendor, window))
    if key is None or account is None:
        return key
    prefix, _, rest = key.partition(":")
    _, _, window_seg = rest.partition(":")
    return f"{prefix}:{account}:{window_seg}"


__all__ = ["POOL_KEYS", "POOL_PROBE_MODE", "pool_key"]
