"""Named write fields must be reachable over the active tool interface.

Every handler parameter absent from the outer signature must be listed
here and verified through args. Additions and stale entries both fail.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.store import Store
from precis.testing.content import boot_hub
from precis.tools import core as tools_core

_GUARDED_VERBS = ("put", "edit")
_ARGS_ONLY = frozenset(
    (kind, verb, param)
    for kind in ("memory", "todo")
    for verb, fields in (
        ("put", ("data", "links")),
        ("edit", ("data", "old", "new", "expect")),
    )
    for param in fields
) | {("seal", "put", "expect"), ("seal", "put", "level")}


def _accepted_handler_kwargs(method: Any) -> set[str]:
    """Named kwargs ``method`` accepts, minus ``self`` and any catch-all.

    Mirrors ``DispatchMixin._accepted_kwargs`` (the same rule the live
    dispatcher uses to validate ``args=`` extras) — ``**_kw`` doesn't
    count, only real positional-or-keyword / keyword-only parameters.
    """
    sig = inspect.signature(method)
    return {
        name
        for name, p in sig.parameters.items()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
        and name != "self"
    }


@pytest.fixture
def full_hub(store: Store, monkeypatch: pytest.MonkeyPatch) -> Hub:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,alert,seal")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    hub = boot_hub(store)
    assert {"memory", "todo", "seal", "alert", "job", "handle"} <= set(hub.kinds)
    return hub


def test_args_only_kwargs_are_reachable_through_args(
    full_hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every ``_ARGS_ONLY`` kwarg, passed as ``args={param: v}`` to the slim
    (advertised) verb, reaches the dispatch payload -- top-level or in
    ``__extras__`` -- and the real handler's accepted-kwargs gate admits it.
    """
    from precis.runtime.dispatch import _handler_accepted_kwargs
    from precis.tools.mcp_slim import make_slim_verb

    sentinel = object()
    seen: dict[str, Any] = {}

    def fake_dispatch(
        verb: str, payload: dict[str, Any], ctx: object = None, **_: Any
    ) -> str:
        seen.clear()
        seen.update(payload)
        return "ok"

    monkeypatch.setattr(tools_core, "_dispatch", fake_dispatch)
    slim = {v: make_slim_verb(v, getattr(tools_core, v)) for v in _GUARDED_VERBS}

    unreachable: list[str] = []
    for kind, verb, param in sorted(_ARGS_ONLY):
        handler = full_hub.handlers[kind]
        kwargs: dict[str, Any] = {"kind": kind, "args": {param: sentinel}}
        if verb == "edit":
            kwargs["id"] = "x"
        slim[verb](**kwargs)
        reached = seen.get(param) is sentinel or (
            (seen.get("__extras__") or {}).get(param) is sentinel
        )
        admitted = param in _handler_accepted_kwargs(handler.__class__, verb)
        if not (reached and admitted):
            unreachable.append(
                f"{kind}.{verb}({param}=) reached={reached} gate={admitted}"
            )
    assert not unreachable, unreachable


def test_put_and_edit_handler_kwarg_gap_set_matches_the_ratchet(
    full_hub: Hub,
) -> None:
    """The live (kind, verb, param) gap set must equal ``_ARGS_ONLY``
    exactly — no new silent-drop instance, and no stale ledger entry for a
    gap that's already been fixed."""
    core_params = {
        "put": set(inspect.signature(tools_core.put).parameters),
        "edit": set(inspect.signature(tools_core.edit).parameters),
    }
    live_gaps: set[tuple[str, str, str]] = set()
    for verb in _GUARDED_VERBS:
        for kind in sorted(full_hub.handlers):
            handler = full_hub.handlers[kind]
            if not handler.spec.supports(verb):
                continue
            method = getattr(handler, verb, None)
            if method is None:
                continue
            for name in _accepted_handler_kwargs(method):
                key = (kind, verb, name)
                if name not in core_params[verb]:
                    live_gaps.add(key)

    new_gaps = sorted(live_gaps - _ARGS_ONLY)
    assert not new_gaps, f"New handler fields missing from the wire: {new_gaps}"
    assert live_gaps == _ARGS_ONLY, (
        f"Stale args ledger: {sorted(_ARGS_ONLY - live_gaps)}"
    )
