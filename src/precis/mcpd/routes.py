"""Canonicalize reads, discovery and acquisition before policy or execution.

Both paths use exactly the same routing. The supplied arguments never choose
the owner of a bare id. Plugins register the schemes and retrieval families they
serve. A kind's own readiness checks and ordinary action validation still run.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from mcp_dispatch import BAD_INPUT, DispatchError
from mcp_dispatch.registry import MAX_CALLS, Batch, Registry

from precis.errors import PrecisError
from precis.mcpd.verbcall import kind_of_handle

_ARCHIVE = {"gr": "gripe", "gc": "gripe", "fi": "finding", "ci": "citation"}


def owner(handle: str) -> str | None:
    from precis.content import core_kinds, registry
    from precis.tools import core

    historical = re.fullmatch(r"(gr|gc|fi|ci)[0-9]+", handle)
    if historical:
        return _ARCHIVE[historical[1]]
    if resolved := kind_of_handle(handle):
        return resolved
    if handle.startswith("sk:"):
        return "skill"
    if not (
        ":" in handle or handle.isdecimal() or re.fullmatch(r"[a-z]+[0-9]+", handle)
    ):
        return None
    if core._runtime is None:
        return None
    try:
        for name in sorted(core_kinds()):
            handler = core._runtime.hub.handler_for(name)
            if handler is not None:
                found = handler.record_type(handle)
                if found is None:
                    return None
                if found in core_kinds():
                    return str(found)
                return next(
                    (
                        k
                        for k in core_kinds()
                        if registry.handler_class(k).comment_type == found
                    ),
                    None,
                )
    except PrecisError as exc:
        raise DispatchError(
            type(exc).__name__, exc.cause, hint='get {"path":"?"}'
        ) from exc
    return None


def archive(kind: str, handle: Any) -> bool:
    return isinstance(handle, str) and any(
        kind == name and re.fullmatch(code + r"[0-9]+", handle)
        for code, name in _ARCHIVE.items()
    )


def _search(registry: Registry, item: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if "path" in item or "kind" in item:
        return [item]
    t = item.get("t")
    if t is None:
        tokens = ["*"]
    elif (
        isinstance(t, list)
        and t
        and all(isinstance(k, str) and k.strip() and "," not in k for k in t)
    ):
        tokens = list(dict.fromkeys(k.strip() for k in t))
    elif isinstance(t, str) and t.strip():
        tokens = list(dict.fromkeys(k.strip() for k in t.split(",")))
    else:
        return [item]
    if "conv" in tokens and len(tokens) > 1 and "conv" in registry.names():
        remaining = ",".join(k for k in tokens if k != "conv")
        return [*_search(registry, {**item, "t": remaining}), {**item, "t": "conv"}]
    normal = {**item, "t": ",".join(tokens)} if isinstance(t, list) else item
    if "doc" not in registry.names():
        return [normal]
    plugin = registry.package("doc").plugin
    names = set(getattr(plugin, "search_types", ()))
    if not names:
        return [normal]
    names.add("doc")
    all_types = any(k in ("*", "all", "any") for k in tokens)
    selected = [k for k in tokens if k in names]
    if not selected and not all_types:
        return [normal]
    if "types" in item and t != "doc":
        raise DispatchError(
            BAD_INPUT,
            "One selector for document types",
            hint='search {"t":"paper","q":"words"}',
        )
    other = [k for k in tokens if k not in names]
    docs = {
        **item,
        "t": "doc",
        "types": "doc" if all_types or "doc" in selected else ",".join(selected),
    }
    if "types" in item:
        docs["types"] = item["types"]
    rows: list[Mapping[str, Any]] = []
    if other:
        rows.append(item if t is None else {**item, "t": ",".join(other)})
    if item.get("scope", "both") in ("both", "meta", "content") or not other:
        rows.append(docs)
    return rows


def _item(
    registry: Registry, tool: str, item: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    path = item.get("path")
    if isinstance(path, str) and (
        (path == "fetch?" and tool in ("get", "create"))
        or (path == "fetch" and tool == "create")
    ):
        return [{**item, "path": "doc/" + path}]
    if tool == "search":
        return _search(registry, item)
    if tool == "get" and isinstance(path, str):
        name, sep, remote = path.partition("/")
        if sep and name in registry.names() and ("/" in remote or remote == "?"):
            plugin = registry.package(name).plugin
            if getattr(plugin, "nested_get", False):
                if "id" in item:
                    raise DispatchError(
                        BAD_INPUT, "A nested read names one resource", hint="omit id"
                    )
                return [{**item, "path": f"{name}/get", "id": remote}]
    return [item]


def _archived(registry: Registry, item: Mapping[str, Any]) -> bool:
    kind = str(item.get("path", "")).removesuffix("/get")
    return (
        kind in _ARCHIVE.values()
        and kind not in registry.names()
        and archive(kind, item.get("id"))
    )


def batch(registry: Registry, tool: str, arguments: Mapping[str, Any]) -> Batch | None:
    parsed = registry.batch(arguments, tool)
    items = parsed.calls if parsed else [arguments]
    if (
        tool == "get"
        and registry.resolve_alias is owner
        and any(_archived(registry, i) for i in items)
    ):
        # Parse only the original batch envelope to distinguish qualified
        # action calls from generated paths. History has no named actions.
        envelope = registry.batch(arguments)
        supplied = envelope.calls if envelope else [arguments]
        if any(_archived(registry, i) for i in supplied):
            raise DispatchError(
                BAD_INPUT, "Historical handles use bare get", hint='get {"id":"gr1"}'
            )
    calls = [r for item in items for r in _item(registry, tool, item)]
    if not parsed and calls == [arguments]:
        return None
    if len(calls) > MAX_CALLS:
        raise DispatchError(
            BAD_INPUT, "Too many calls after routing", hint="send smaller lists"
        )
    return Batch(calls, parsed.repairs if parsed else ())
