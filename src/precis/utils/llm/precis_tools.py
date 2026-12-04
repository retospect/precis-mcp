"""Expose the active precis tool surface to the OSS loop without an MCP socket.

The dispatch profile uses the host's JSON schemas and translates each call
back to the verb and payload the runtime executes and records. The typed
profile builds its schemas directly from the seven registered verbs.

Kept out of :mod:`precis.utils.llm.router` so the router stays free of the
worker/DB import chain — the provider imports this lazily, only when the
OpenAI tools loop actually runs.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from precis.mcpd.wire import (
    LEGACY_VERBS,
    Refusal,
    Routed,
    legacy_payload,
    route_call,
)
from precis.tools.mcp_slim import fold_call
from precis.utils.llm.openai_tools import ToolSpec

if TYPE_CHECKING:
    from collections.abc import Callable

    from precis.utils.llm.openai_tools import ToolExecutor

_DEFAULT_EXCLUDE: frozenset[str] = frozenset()


def _dispatch_profile() -> bool:
    # Share the pre-cutover default without importing the live MCP server.
    from precis.utils.claude_agent import _DEFAULT_MCP_PROFILE

    return os.environ.get("PRECIS_MCP_PROFILE", _DEFAULT_MCP_PROFILE) == "dispatch"


def _json_schema_for(pinfo: dict[str, Any], *, description: str = "") -> dict[str, Any]:
    """Map one registry parameter to a JSON-Schema property.

    Annotations are strings (the verb modules use ``from __future__ import
    annotations``), so this reads the string form. Scalars collapse to
    ``string`` — precis coerces ``id`` from ``"42"`` and every verb tolerates
    string scalars — while lists and dicts keep their container shape so the
    model fills them correctly.
    """
    ann = str(pinfo.get("annotation", "")).strip()
    schema: dict[str, Any]
    if pinfo.get("is_list") or ann.startswith("list["):
        schema = {"type": "array", "items": {"type": "string"}}
    elif ann.startswith("dict"):
        # startswith, not membership: a ``str | dict | list | None`` union
        # (``text=``/``q=`` after gr330034/gr650516) tolerates a bridge-coerced
        # container but the *documented* contract stays the string — advertise
        # that, or the model would be told to send raw dicts.
        schema = {"type": "object", "additionalProperties": True}
    elif ann.startswith("bool"):
        schema = {"type": "boolean"}
    elif ann.startswith("int"):
        schema = {"type": "integer"}
    elif ann.startswith("float"):
        schema = {"type": "number"}
    else:
        schema = {"type": "string"}
    if description:
        schema["description"] = description
    return schema


def _spec_from_registry(name: str, info: dict[str, Any]) -> ToolSpec:
    params: dict[str, dict[str, Any]] = info.get("parameters", {})
    cli_help = info.get("cli_help") or {}
    props: dict[str, Any] = {}
    required: list[str] = []
    for pname, pinfo in params.items():
        desc = cli_help.get(pname, "") if isinstance(cli_help, dict) else ""
        props[pname] = _json_schema_for(pinfo, description=desc)
        if pinfo.get("required"):
            required.append(pname)
    parameters: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        parameters["required"] = required
    return ToolSpec(
        name=name,
        description=(info.get("doc") or "").strip(),
        parameters=parameters,
    )


def precis_tool_specs(*, exclude: frozenset[str] = _DEFAULT_EXCLUDE) -> list[ToolSpec]:
    """The profile's advertised OpenAI tool specs."""
    if _dispatch_profile():
        from mcp_dispatch import Tool
        from mcp_dispatch.mcp_tools import schema

        descriptions = {
            "get": 'Read one ref. Set path to "<kind>/get" and pass arguments flat.',
            "search": "Search with q. Set t to a kind or comma-separated kinds, "
            "or omit t to search all kinds.",
            "create": "Write one ref using <kind>/put, <kind>/edit, <kind>/tag "
            "or <kind>/link as path. Pass arguments flat.",
            "destroy": 'Delete a ref. Set path to "<kind>/delete" and pass arguments flat.',
        }
        return [
            ToolSpec(name, doc, schema(Tool(name, doc)))
            for name, doc in descriptions.items()
            if name not in exclude
        ]

    from precis.tools import TOOL_REGISTRY

    return [
        _spec_from_registry(name, info)
        for name, info in TOOL_REGISTRY.items()
        if name not in exclude
    ]


def legacy_tool_call(
    name: str, arguments: dict[str, Any]
) -> tuple[str, dict[str, Any]] | Refusal:
    """Translate a single executable verb. Gate views of host actions are lossy.

    The fold boots the runtime when none is up; a caller that must bind its
    store first uses :func:`route_tool_call` and folds after.
    """
    routed = route_tool_call(name, arguments)
    if isinstance(routed, Refusal):
        return routed
    verb, kind, rest = routed
    return verb, legacy_payload(kind, fold_call(verb, kind, rest, refuse=False).call)


def route_tool_call(name: str, arguments: dict[str, Any]) -> Routed | Refusal:
    """The checks and renames of :func:`legacy_tool_call`, without the fold.

    Returns ``(verb, kind, flat arguments)`` as :func:`route_call` does. It
    never looks a handler up, so it never boots the runtime.
    """
    if "calls" in arguments:
        return Refusal(
            "send one call at a time here, or use the dispatch MCP host for a batch"
        )
    kind = arguments.get("t")
    action = name
    path = arguments.get("path")
    if isinstance(path, str):
        path = path.strip()
        if path.endswith("?"):
            return Refusal("path help is served by the dispatch MCP host")
        kind, sep, action = path.partition("/")
        if sep and action not in LEGACY_VERBS:
            return Refusal(
                f"{path!r} is not a legacy verb path; use the dispatch MCP host"
            )
    if name == "search" and "kind" in arguments and "t" not in arguments:
        return Refusal('use "t" to select the kind to search')

    # A wrapper spelling (e.g. args_q) can coexist with the verb's q.
    # Feed the handler key to the shared fold at its explicit nested location.
    from precis.mcpd.renames import RENAMES

    renames = RENAMES.get(kind, {}).get(action, {}) if isinstance(kind, str) else {}
    if renames.keys() & arguments.keys():
        arguments = dict(arguments)
        nested = arguments.get("args")
        if nested is not None and not isinstance(nested, dict):
            return Refusal('"args" is an object')
        extra = dict(nested or {})
        for public, target in renames.items():
            if public in arguments:
                key = target.removeprefix("args.")
                if key in extra:
                    return Refusal(f"{public!r} and args.{key} name the same argument")
                extra[key] = arguments.pop(public)
        arguments["args"] = extra
    return route_call(name, arguments)


def runtime_executor(
    dispatch: Callable[[str, dict[str, Any]], str] | None = None,
) -> ToolExecutor:
    """Build the loop's ``execute`` callback over an in-process verb dispatcher.

    ``dispatch`` defaults to the process-global runtime's (the same one the MCP
    server uses); pass one in tests. Only advertised (non-excluded) tools should
    reach here, but an unknown/mistyped name still resolves to ``dispatch``'s
    rendered-error string, which the model reads and can correct.
    """

    def _resolve() -> Callable[[str, dict[str, Any]], str]:
        if dispatch is not None:
            return dispatch
        from precis.tools.core import _get_runtime

        runtime = _get_runtime()
        return lambda verb, args: runtime.dispatch(verb, args, fold=True)

    resolved = _resolve()
    if not _dispatch_profile():
        return resolved

    def execute(name: str, args: dict[str, Any]) -> str:
        translated = legacy_tool_call(name, args)
        if isinstance(translated, Refusal):
            return f"[error:BadInput] {translated.reason}"
        return resolved(*translated)

    return execute


__all__ = [
    "legacy_tool_call",
    "precis_tool_specs",
    "route_tool_call",
    "runtime_executor",
]
