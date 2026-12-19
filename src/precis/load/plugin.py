"""Native mcp-dispatch plugin for model availability, local inference and host load.

Registered as built-in standard furniture under ``load``:

    get {"path": "load/get"}
    get {"path": "load/get", "group": "plan", "exclude_vendor": "openai"}
    search {"t": "load", "q": "need longterm planner"}
    search {"t": "load", "q": "need coder"}
    search {"t": "load", "q": "need reasoning magic"}

Reads the cached pool ledger, ``config:model-availability`` display overlay,
local inference gauges and host heartbeats (or folds in live local CLI probes
when ``live=true``). Read-only: never writes to the database.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Literal

from mcp_dispatch import BAD_INPUT, GET, DispatchError, Plugin, action, searches

from precis.load.availability import OfferingAvailability
from precis.load.view import collect, render, to_json, to_toon

_KIND = "load"
_TOKEN_RE = re.compile(r"[a-z0-9]+")

#: Grouping keywords for natural-language ``search {"t": "load", "q": "..."}``.
_GROUP_HINTS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "plan",
        frozenset(
            {
                "plan",
                "planner",
                "planning",
                "longterm",
                "architect",
                "architecture",
                "spec",
                "specification",
                "design",
                "strategy",
                "strategic",
            }
        ),
    ),
    (
        "exec",
        frozenset(
            {
                "exec",
                "execute",
                "execution",
                "executor",
                "implement",
                "implementation",
                "runner",
            }
        ),
    ),
    (
        "code",
        frozenset(
            {
                "code",
                "coder",
                "bugfix",
                "fix",
                "patch",
                "refactor",
                "swe",
            }
        ),
    ),
)

_SORT_HINTS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "reasoning",
        frozenset(
            {
                "reasoning",
                "reason",
                "magic",
                "hard",
                "deep",
                "hle",
                "math",
                "clever",
                "smart",
                "think",
                "thinking",
            }
        ),
    ),
    (
        "coding",
        frozenset({"coding", "benchmark", "tb"}),
    ),
    (
        "urgency",
        frozenset({"urgent", "urgency", "burn", "headroom", "spare", "idle"}),
    ),
)

_STOP_WORDS = frozenset(
    {"a", "an", "and", "best", "for", "i", "me", "model", "need", "of", "the", "to"}
)


def _resolve_store(call: Any) -> Any | None:
    """Return the active Store, or ``None`` when no database is configured."""
    if call is not None and hasattr(call, "store"):
        return call.store
    from precis.tools import core

    if core._runtime is not None:
        return core._runtime.store
    try:
        return core._get_runtime().store
    except Exception:
        return None


def _csv(value: str | None) -> list[str] | None:
    if not value:
        return None
    parts = [part.strip() for part in value.split(",") if part.strip()]
    return parts or None


def _interpret_query(
    q: str,
    *,
    group: str | None,
    sort: str | None,
) -> tuple[list[str] | None, str, tuple[str, ...]]:
    """Map a free-text query to ``(groups, sort, text_tokens)``.

    Explicit ``group`` / ``sort`` arguments always win over inferred hints.
    When the query matches neither a group nor a sort hint (e.g. ``"opus"`` or
    ``"local"``), non-stop tokens filter matching offerings directly.
    """
    raw = (q or "").strip()
    if not raw or raw == "*":
        return ([group] if group else None), (sort or "pick"), ()

    low = raw.lower()
    tokens = set(_TOKEN_RE.findall(low))
    if "long term" in low or "long-term" in low:
        tokens.add("longterm")

    inferred_groups: list[str] = []
    if group is not None:
        inferred_groups = [group]
    else:
        for grp, words in _GROUP_HINTS:
            if tokens & words:
                inferred_groups.append(grp)

    inferred_sort = sort
    if inferred_sort is None:
        for mode, words in _SORT_HINTS:
            if tokens & words:
                inferred_sort = mode
                break

    if inferred_groups or inferred_sort is not None:
        return (inferred_groups or None), (inferred_sort or "pick"), ()

    keep = tuple(t for t in _TOKEN_RE.findall(low) if t not in _STOP_WORDS)
    return None, "pick", keep


def _row_matches(row: OfferingAvailability, tokens: tuple[str, ...]) -> bool:
    hay = " ".join(
        p
        for p in (
            row.label,
            row.model,
            row.provider,
            row.vendor_class or "",
            row.group or "",
            row.billing,
            row.run or "",
            row.host or "",
        )
        if p
    ).lower()
    return all(tok in hay for tok in tokens)


def _run_load(
    call: Any,
    *,
    sort: str,
    groups: list[str] | None,
    exclude_vendor: str | None,
    billing: str | None,
    live: bool,
    format: str,
    hint: str,
    text_tokens: tuple[str, ...] = (),
) -> str:
    store = _resolve_store(call)
    billing_parts = _csv(billing)
    include_all = bool(billing_parts and any(b.lower() == "all" for b in billing_parts))
    billing_filter = None if include_all else billing_parts
    exclude_vendors = _csv(exclude_vendor)
    try:
        view = collect(
            store,
            live=live,
            billing=billing_filter,
            include_all=include_all,
            sort=sort,
            groups=groups,
            exclude_vendors=exclude_vendors,
        )
    except ValueError as exc:
        raise DispatchError(BAD_INPUT, str(exc), hint=hint) from None
    if text_tokens and view.availability.rows:
        matched = tuple(
            r for r in view.availability.rows if _row_matches(r, text_tokens)
        )
        view = dataclasses.replace(
            view,
            availability=dataclasses.replace(view.availability, rows=matched),
        )
    if format == "json":
        return to_json(view)
    if format == "text":
        return render(view)
    return to_toon(view)


class Load(Plugin):
    """Model availability, quota headroom, local inference and cluster host load."""

    @action(GET, kinds=[_KIND])
    def get(
        self,
        call: Any,
        *,
        sort: Literal["pick", "cleverness", "urgency", "coding", "reasoning"] = "pick",
        group: Literal["plan", "exec", "code"] | None = None,
        exclude_vendor: str | None = None,
        billing: str | None = None,
        live: bool = False,
        format: Literal["toon", "text", "json"] = "toon",
    ) -> str:
        """Read model availability, quota headroom, local inference and host load.

        Returns owned offerings (subscription, local, free) sorted by capability
        group and unified burn urgency by default, plus local inference and host
        heartbeats. Read-only: never writes to the database.

        Args:
            sort: Ordering mode — "pick" (capability group then unified urgency,
                default), "cleverness", "urgency", "coding", or "reasoning",
                e.g. "pick".
            group: Narrow to one capability tier — "plan", "exec", or "code",
                e.g. "plan".
            exclude_vendor: Comma-separated vendor classes to omit for
                cross-vendor selection (e.g. "openai", "claude", "google",
                "moonshot"), e.g. "openai".
            billing: Billing filter — "all" to include metered offerings, or
                comma-separated classes from subscription, local, free, metered;
                omitted shows owned billing only, e.g. "all".
            live: Run local vendor CLI probes now and fold their readings into
                the view without writing to the database, e.g. false.
            format: Output shape — "toon" (compact tab-separated tables,
                default), "text" (human-readable), or "json", e.g. "toon".

        Returns:
            Model availability, local inference, and host load in the requested
            format.

        Example:
            get {"path": "load/get"}
        """
        return _run_load(
            call,
            sort=sort,
            groups=[group] if group is not None else None,
            exclude_vendor=exclude_vendor,
            billing=billing,
            live=live,
            format=format,
            hint='get {"path": "load/get?"}',
        )

    @searches(kinds=[_KIND])
    def search(
        self,
        call: Any,
        *,
        q: str = "",
        group: Literal["plan", "exec", "code"] | None = None,
        sort: Literal["pick", "cleverness", "urgency", "coding", "reasoning"]
        | None = None,
        exclude_vendor: str | None = None,
        billing: str | None = None,
        live: bool = False,
        format: Literal["toon", "text", "json"] = "toon",
    ) -> str:
        """Find available models by role, grouping, capability or model name.

        Natural phrases map onto capability groups and sort orders: e.g.
        "need longterm planner" -> group="plan", "need coder" -> group="code",
        "need reasoning magic" -> sort="reasoning", "need executor" ->
        group="exec". Model/provider names (e.g. "opus", "kimi", "local")
        filter matching offerings directly.

        Args:
            q: Role, capability or model query, e.g. "need longterm planner".
            group: Optional explicit tier override ("plan", "exec", or "code"),
                e.g. "plan".
            sort: Optional explicit sort override ("pick", "cleverness",
                "urgency", "coding", or "reasoning"), e.g. "reasoning".
            exclude_vendor: Comma-separated vendor classes to omit for
                cross-vendor selection, e.g. "openai".
            billing: Billing filter — "all" or comma-separated classes; omitted
                shows owned billing only, e.g. "all".
            live: Run local vendor CLI probes now and fold their readings into
                the view without writing to the database, e.g. false.
            format: Output shape — "toon" (default), "text", or "json",
                e.g. "toon".

        Returns:
            Matching model availability rows (with local inference and host load)
            in the requested format.

        Example:
            search {"t": "load", "q": "need longterm planner"}
        """
        groups, mode, text_tokens = _interpret_query(q, group=group, sort=sort)
        return _run_load(
            call,
            sort=mode,
            groups=groups,
            exclude_vendor=exclude_vendor,
            billing=billing,
            live=live,
            format=format,
            hint='get {"path": "load/search?"}',
            text_tokens=text_tokens,
        )


__all__ = ["Load"]
