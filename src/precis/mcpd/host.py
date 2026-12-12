"""The host: precis's four mcp-dispatch tools, run through precis's own runtime.

``build_dispatch()`` makes the library's :class:`~mcp_dispatch.Dispatch` with
the four tools (``get search create destroy``), every kind wrapper of
``precis.mcpd.kinds.all_kinds()``, and precis-static's ``calc`` and ``time``.
:class:`Host` runs one request on it: help, one call, or a batch.

What the host adds to the library's own dispatch:

* each item gets a :class:`~precis.mcpd.call.PrecisCall`, so an action reaches
  today's core verbs (identity, scopes, ledger, retry, hint footer, answer
  fitting); images and ``isError`` come from ``PrecisCall.result``;
* an old-form call (``kind=``), a handle without a path, a handle code for a
  kind, are refused with the exact new call (:func:`bare_refusal`), as is a
  retired argument spelling on a kind served from core
  (:func:`retired_refusal`, e.g. ``extent`` on ``memory/get``);
* ``search`` with no ``t``, ``*`` or a comma list goes to today's cross-kind
  ranked search, not to the library's per-package fan-out;
* ``search?`` and ``<kind>/search?`` are built here (the library's page lists
  every kind's search in full);
* a batch of writes is checked whole before any runs, and its answer has
  ``isError`` only when every item failed;
* one error dialect: a refusal reads ``[error:Code] message`` then
  ``  next: <call>``, whoever raised it (the library and precis-static say
  ``hint:``; precis says ``next:``, as does the library's own help).

Not here: the FastMCP tool objects (``precis.mcpd.tools``), the texts
(``precis.mcpd.texts``), the scope gates (``precis.mcpd.gates``, wired by the
server).
"""

from __future__ import annotations

import importlib
import inspect
import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from functools import cache
from typing import Any

from mcp.types import CallToolResult, ImageContent, TextContent
from mcp_dispatch import BAD_INPUT, SEARCH, Dispatch, DispatchError, Plugin
from mcp_dispatch.registry import (
    Action,
    Batch,
    Help,
    Registry,
    failed,
    label,
    repaired,
    report,
)
from mcp_dispatch.tags import SHARE, standard_tools

from precis.mcpd import texts
from precis.mcpd.call import PrecisCall
from precis.mcpd.calls import render
from precis.mcpd.static_host import register_static
from precis.mcpd.verbcall import kind_of_handle, render_verb
from precis.mcpd.wire import LEGACY_VERBS, TOOL_DEFAULT_VERB, TOOL_VERBS, path_parts

log = logging.getLogger(__name__)

#: tools whose batches are checked whole before any call runs
WRITE_TOOLS = frozenset({"create", "destroy"})
#: bytes of one help page
HELP_LIMIT = 24_000
#: bytes of all answers of one batch, unless this env var says otherwise
BATCH_BYTES = 24_000
BATCH_BYTES_ENV = "PRECIS_MCP_BATCH_BYTES"
#: ``t`` values that mean every kind
_EVERY_KIND = frozenset({"*", "all", "any"})
#: ``t`` values the cross-kind search expands to a fixed set of kinds:
#: ``source`` is paper + finding (``CROSS_KIND_SOURCE_ALIAS``)
_KIND_SETS = frozenset({"source"})
#: the one key of ``args`` a search takes: the resume point it gave
_SEARCH_ARGS = frozenset({"offset"})
#: keys that are no argument of a search: what the host hands over, and the
#: kind (it is ``t``)
_NOT_ARGS = frozenset({"ctx", "call", "kind"})

# ------------------------------------------------------------ registration


def _wrapper_kinds() -> Mapping[str, type[Plugin]]:
    """``precis.mcpd.kinds.KINDS`` (the built-in table) plus the wrappers the
    ``precis.mcpd_kinds`` entry points name, imported when the host is built,
    so the host works before the wrappers land and picks them up when they
    do."""
    try:
        module = importlib.import_module("precis.mcpd.kinds")
    except ModuleNotFoundError as exc:
        if exc.name != "precis.mcpd.kinds":
            raise
        log.warning("precis.mcpd.kinds is not there: serving no kind wrappers")
        return {}
    # A staged wrapper module can predate the selection helper.
    discover = getattr(module, "all_kinds", lambda: module.KINDS)
    return dict(discover())


def build_dispatch(kinds: Mapping[str, type[Plugin]] | None = None) -> Dispatch:
    """The library's host for precis: four tools, no library guides, every
    kind wrapper, precis-static's calc (guarded) and time.

    ``kinds`` replaces ``precis.mcpd.kinds.all_kinds()`` (tests). The list is
    explicit: ``find_plugins()`` is not called, because precis-static's own
    entry points (``random``, ``chem``, ``words``) would clash with precis's.
    """
    tools = tuple(t for t in standard_tools(texts.TOOLS) if t.name != SHARE)
    dispatch = Dispatch(
        tools,
        search=texts.SEARCH,
        skill_search="words",
        builtin_skills=False,
        doc_limit=12_000,
    )
    for name, plugin in (_wrapper_kinds() if kinds is None else kinds).items():
        dispatch.add(name, plugin)
    register_static(dispatch.registry)
    dispatch.add_initial_message(texts.INSTRUCTIONS)
    return dispatch


@cache
def get_host() -> Host:
    """The one host of this process."""
    return Host(
        build_dispatch(),
        unavailable=runtime_unavailable,
        copied_cross_kind_kinds=runtime_copied_cross_kind_kinds,
    )


def runtime_unavailable() -> dict[str, str]:
    """``{kind: reason}`` of the kinds the runtime gated out (missing key or
    service); kinds that merely need a store are not listed."""
    from precis.tools import core

    verdicts = getattr(core._get_runtime().hub, "loadabilities", None) or {}
    return {
        kind: str(v.reason)
        for kind, v in verdicts.items()
        if not v.loaded and v.reason != "store required"
    }


def _copied_cross_kind_kinds(runtime: Any) -> tuple[str, ...] | None:
    """Available copied-database cross-kind search kinds for ``runtime``, or
    ``None`` when ``runtime`` is not on a copied database."""
    if not getattr(getattr(runtime, "hub", None), "copied_database", False):
        return None
    selector = getattr(runtime, "copied_cross_kind_kinds", None)
    if selector is None:
        return ()
    return tuple(str(kind) for kind in selector())


def runtime_copied_cross_kind_kinds() -> tuple[str, ...] | None:
    """Available copied-database cross-kind search kinds on the process
    runtime, or ``None`` when it is not on a copied database."""
    from precis.tools import core

    return _copied_cross_kind_kinds(core._get_runtime())


# ------------------------------------------------------------------ errors


def render_error(exc: DispatchError) -> str:
    """A refusal as precis writes them: ``[error:Code] message`` and a
    ``  next:`` line. The library's and precis-static's ``hint:`` line is the
    same thing under another name."""
    text = f"[error:{exc.code}] {exc.message}"
    if exc.hint:
        text += f"\n  next: {exc.hint}"
    return text


def _result(
    text: str, is_error: bool, images: list[ImageContent]
) -> str | CallToolResult:
    if not is_error and not images:
        return text
    return CallToolResult(
        content=[TextContent(type="text", text=text), *images], isError=is_error
    )


def _bad(message: str, hint: str | None = None) -> DispatchError:
    return DispatchError(BAD_INPUT, message, hint=hint)


# ------------------------------------------------- the old form, bare handles

_EDIT_KEYS = frozenset({"find", "where", "before", "after", "match", "nth"})
_EDIT_MODES = frozenset({"find-replace", "insert", "append", "replace"})


def infer_create_verb(keys: Mapping[str, Any]) -> str:
    """Which of put, edit, tag, link an old-form write with these keys meant."""
    if "add" in keys or "remove" in keys:
        return "tag"
    if "target" in keys:
        return "link"
    if _EDIT_KEYS & keys.keys() or keys.get("mode") in _EDIT_MODES:
        return "edit"
    return "put"


def _verb_for(tool: str, rest: Mapping[str, Any]) -> str:
    return infer_create_verb(rest) if tool == "create" else TOOL_VERBS[tool][0]


def _real_kind(registry: Registry, token: str) -> str:
    """``paper`` for the handle code ``pa``; any other word as it is."""
    token = token.strip()
    names = registry.names()
    if token in names or len(token) != 2:
        return token
    from precis.utils import handle_registry

    try:
        kind = handle_registry.kind_for_code(token)[0]
    except KeyError:
        return token
    return kind if kind in names else token


def _real_kinds(registry: Registry, text: str) -> str:
    fixed = ",".join(_real_kind(registry, token) for token in text.split(","))
    return text if fixed == ",".join(t.strip() for t in text.split(",")) else fixed


def _calls_hint(
    tool: str, verb: str, ids: list[Any], kinds: list[str | None], rest: dict[str, Any]
) -> str:
    """One call for each kind among ``ids``, as a ``{"calls": [...]}``."""
    bodies = []
    for kind in dict.fromkeys(kinds):
        mine = [i for i, k in zip(ids, kinds, strict=True) if k == kind]
        # The arguments of the call as it is written: read back with the plain
        # decoder, which reads whatever ``render_verb`` wrote, a client's NaN
        # included, so a refusal is never lost to its own hint.
        _, _, body = render_verb(verb, kind, **{**rest, "id": mine}).partition(" ")
        bodies.append(json.loads(body))
    return f"{tool} " + json.dumps({"calls": bodies}, ensure_ascii=False)


def _handle_refusal(
    tool: str, verb: str, ident: Any, rest: dict[str, Any]
) -> DispatchError | None:
    """A call whose ``id`` is handles and which names no path."""
    if isinstance(ident, list):
        kinds = [kind_of_handle(i) for i in ident]
        if not ident or None in kinds:
            return None
        if len(set(kinds)) > 1:
            hint = _calls_hint(tool, verb, ident, kinds, rest)
            return _bad(texts.NO_PATH_HANDLES, hint)
    kind = kind_of_handle(ident)
    if kind is None:
        return None
    first = ident[0] if isinstance(ident, list) else ident
    return _bad(
        texts.NO_PATH_HANDLE.format(handle=first, kind=kind),
        render_verb(verb, kind, **{**rest, "id": ident}),
    )


def _no_path(
    registry: Registry, tool: str, item: Mapping[str, Any]
) -> DispatchError | None:
    rest = {k: v for k, v in item.items() if k != "path"}
    verb = _verb_for(tool, rest)
    note = texts.CREATE_VERBS if tool == "create" else ""
    kind = rest.pop("kind", None)
    if isinstance(kind, str) and kind.strip():
        hint = render_verb(verb, _real_kinds(registry, kind), **rest)
        return _bad(texts.NO_PATH_KIND + note, hint)
    if rest.get("id") is None:
        return None
    found = _handle_refusal(tool, verb, rest["id"], rest)
    if found is not None and note:
        found.message += note
    return found


def _path_without_slash(
    registry: Registry, tool: str, path: str, item: Mapping[str, Any]
) -> DispatchError | None:
    """``path`` is one word: a verb, a kind or a handle."""
    rest = {k: v for k, v in item.items() if k != "path"}
    note = texts.CREATE_VERBS if tool == "create" else ""
    message = texts.PATH_NOT_FULL.format(path=path) + note
    if path in LEGACY_VERBS:
        kind = rest.pop("kind", None)
        if kind is None and rest.get("id") is not None:
            kind = kind_of_handle(rest["id"])
        if not isinstance(kind, str):
            return None
        verb = path if path in TOOL_VERBS[tool] else _verb_for(tool, rest)
        return _bad(message, render_verb(verb, _real_kinds(registry, kind), **rest))
    if path in registry.names():
        return _bad(message, render_verb(_verb_for(tool, rest), path, **rest))
    kind = kind_of_handle(path)
    if kind is None:
        return None
    if rest.get("id") is None:
        rest = {"id": path, **rest}
    return _bad(message, render_verb(_verb_for(tool, rest), kind, **rest))


def _alias_package(
    registry: Registry, tool: str, path: str, item: Mapping[str, Any]
) -> DispatchError | None:
    """``pa/get`` for ``paper/get``: one name for a kind."""
    package = path.split("/", 1)[0]
    real = _real_kind(registry, package)
    if real == package:
        return None
    rest = {k: v for k, v in item.items() if k != "path"}
    hint = render(tool, real + path[len(package) :], **rest)
    return _bad(texts.CODE_AS_KIND.format(code=package, kind=real), hint)


def _search_refusal(
    registry: Registry, item: Mapping[str, Any]
) -> DispatchError | None:
    if item.get("path") is not None:
        return None
    rest = {k: v for k, v in item.items() if k != "path"}
    if "kind" in rest:
        kind = rest.pop("kind")
        if rest.get("t") is not None:
            return _bad(texts.KIND_AND_T, render("search", None, **rest))
        if not isinstance(kind, str):
            return None
        hint = render_verb("search", _real_kinds(registry, kind), **rest)
        return _bad(texts.KIND_ON_SEARCH, hint)
    t = rest.get("t")
    if isinstance(t, str) and (fixed := _real_kinds(registry, t)) != t:
        rest["t"] = fixed
        message = texts.CODE_AS_KIND.format(code=t.strip(), kind=fixed)
        return _bad(message, render("search", None, **rest))
    return None


def bare_refusal(
    registry: Registry, tool: str, item: Mapping[str, Any]
) -> DispatchError | None:
    """The refusal, with the exact new call, for an item that is in the old
    form or has no usable path; ``None`` for any other item (the registry says
    what is wrong with those)."""
    if tool == SEARCH:
        return _search_refusal(registry, item)
    path = item.get("path")
    if path is None:
        return _no_path(registry, tool, item)
    if not isinstance(path, str) or not path.strip():
        return None
    path = path.strip()
    if "/" in path or path.endswith("?"):
        return _alias_package(registry, tool, path, item) if "/" in path else None
    return _path_without_slash(registry, tool, path, item)


def retired_refusal(tool: str, item: Mapping[str, Any]) -> DispatchError | None:
    """A retired argument spelling on a kind served from core, refused with the
    exact served call; ``None`` otherwise.

    The served signature is the core handler's (the ``<kind>_core`` wrapper is
    generated from it), so the handler also owns the translation of its
    retired spellings: :meth:`ContentHandler.retired_call`.
    """
    parts = path_parts(item.get("path"))
    if parts is None:
        return None
    from precis.content import core_handler_class

    cls = core_handler_class(parts[0])
    if cls is None:
        return None
    rest = {k: v for k, v in item.items() if k != "path"}
    found = cls.retired_call(parts[1], rest)
    if found is None:
        return None
    message, fixed = found
    path = f"{parts[0]}/{parts[1]}"
    # The corrected call may be on another path (a delete's comment=<number>
    # on a kind whose comments are evidence becomes a put).
    to = str(fixed.pop("path", path))
    verb = to.rsplit("/", 1)[-1]
    tool = next((t for t, verbs in TOOL_VERBS.items() if verb in verbs), tool)
    return _bad(f"{path}: {message}", render(tool, to, **fixed))


# ------------------------------------------------------------------ labels


def legacy_label(
    tool: str, item: Mapping[str, Any]
) -> tuple[str, str | None, str | None]:
    """``(verb, kind, view)`` of one call in today's words, for the ledger-side
    wrappers (calllat, the detached-call log). Never raises, reads no runtime."""
    view = item.get("view")
    view = view if isinstance(view, str) else None
    path = item.get("path")
    text = path.strip() if isinstance(path, str) else ""
    if tool == SEARCH and not text:
        t = item.get("t")
        return "search", t.strip() if isinstance(t, str) and t.strip() else None, view
    if text.endswith("?"):
        head = text[:-1].split("/", 1)[0].strip()
        return "get", head or None, None
    parts = path_parts(text)
    if parts is None:
        return TOOL_DEFAULT_VERB.get(tool, tool), None, view
    kind, action = parts
    verb = action if action in TOOL_VERBS.get(tool, ()) else TOOL_DEFAULT_VERB[tool]
    return verb, kind, view


# --------------------------------------------------------------------- host


@dataclass
class _Plan:
    """One item, checked: help text, a refusal, or something to run."""

    label: str
    text: str | None = None
    error: DispatchError | None = None
    run: Callable[[PrecisCall], str] | None = None
    repairs: tuple[str, ...] = ()
    supplied: frozenset[str] | None = None


@dataclass
class _Done:
    label: str
    text: str
    is_error: bool
    images: list[ImageContent] = field(default_factory=list)


def _cap(text: str) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= HELP_LIMIT:
        return text
    cut = raw[:HELP_LIMIT].decode("utf-8", errors="ignore")
    return cut + texts.HELP_CUT.format(limit=HELP_LIMIT)


def _mode_choices(kind: str, action: Action) -> tuple[str, ...]:
    """The ``mode`` values ``kind``'s served search takes, from its
    declaration: the parameter's Literal, else (a core kind, whose wrapper
    takes any spelling for Content to check) the handler's ``door_choices``;
    ``()`` when it has no ``mode`` or no finite set."""
    param = next((p for p in action.params if p.name == "mode"), None)
    if param is None:
        return ()
    schema = param.adapter.json_schema()
    for option in [schema, *schema.get("anyOf", [])]:
        if isinstance(option, dict) and isinstance(option.get("enum"), list):
            return tuple(str(v) for v in option["enum"])
    from precis.content import core_kind_for, registry

    if core_kind_for(kind) is None:
        return ()
    return tuple(registry.handler_class(kind).door_choices("search").get("mode", ()))


def _cross_kind_keys(copied_kinds: Sequence[str] | None) -> tuple[str, ...]:
    """Keys the served cross-kind search accepts beyond ``q``, derived from
    its declaration (gr8888457).

    ``copied_kinds`` is ``None`` on an uncopied database; on a copied database
    it is the selection from
    :meth:`~precis.runtime.dispatch.DispatchMixin.copied_cross_kind_kinds`.
    When no copied handler is available, ``_dispatch_copied`` refuses with
    ``Unsupported`` before checking keys, so help omits the key list. When at
    least one handler is available, copied cross-kind search dispatches to
    ``ContentHandler.search``, whose ``_Query`` dataclass owns the accepted
    keys. On an uncopied database, it uses the legacy fan-out
    (``_FAN_OUT_CONSUMED``) and source-search triggers
    (``_SOURCE_SEARCH_TRIGGERS`` & ``_SOURCE_SEARCH_CONSUMED``), intersected
    with the public ``core.search`` parameters so internal channels stay out
    of help.
    """
    if copied_kinds is not None:
        if not copied_kinds:
            return ()
        from precis.content import _search as content_search

        return tuple(f.name for f in fields(content_search._Query) if f.name != "q")
    from precis.runtime import search as runtime_search
    from precis.tools import core

    accepted = runtime_search._FAN_OUT_CONSUMED | (
        runtime_search._SOURCE_SEARCH_TRIGGERS & runtime_search._SOURCE_SEARCH_CONSUMED
    )
    sorts = runtime_search._SOURCE_SEARCH_SORTS
    items: list[str] = []
    for name in inspect.signature(core.search).parameters:
        if name == "q" or name not in accepted:
            continue
        if name == "sort" and sorts:
            items.append(f"sort ({' or '.join(sorts)})")
        else:
            items.append(name)
    return tuple(items)


def _cross_kind(t: Any) -> bool:
    """A ``t`` that today's cross-kind search answers: none, ``*``, a list,
    a named set of kinds (``source``)."""
    if t is None:
        return True
    return isinstance(t, str) and (
        t.strip().lower() in _EVERY_KIND | _KIND_SETS or "," in t
    )


def _resume(value: Any) -> dict[str, Any]:
    """``args`` of a search: only the resume offset a ranked search gave."""
    if (
        isinstance(value, dict)
        and value
        and set(value) <= _SEARCH_ARGS
        and all(
            isinstance(v, int) and not isinstance(v, bool) and v >= 0
            for v in value.values()
        )
    ):
        return dict(value)
    raise _bad(texts.SEARCH_ARGS)


class Host:
    """One process's host: the dispatch, and how a request runs on it."""

    def __init__(
        self,
        dispatch: Dispatch,
        *,
        unavailable: Callable[[], Mapping[str, str]] | None = None,
        copied_cross_kind_kinds: Callable[[], Sequence[str] | None] | None = None,
        batch_bytes: int | None = None,
    ) -> None:
        self.dispatch = dispatch
        self.registry: Registry = dispatch.registry
        #: ``{kind: reason}`` of kinds that are registered and cannot be used
        self.unavailable = unavailable
        #: available copied-database cross-kind search kinds, or ``None`` when
        #: the served runtime is not on a copied database
        self.copied_cross_kind_kinds = copied_cross_kind_kinds
        if batch_bytes is None:
            try:
                batch_bytes = int(os.environ.get(BATCH_BYTES_ENV, BATCH_BYTES))
            except ValueError:
                batch_bytes = BATCH_BYTES
        self.batch_bytes = batch_bytes

    # ------------------------------------------------------------ the request

    def describe(
        self, tool: str, arguments: Mapping[str, Any]
    ) -> tuple[str, str | None, str | None]:
        """``(verb, kind, view)`` of a request in today's words: the common
        verb, kind and view of a batch's items, else ``batch`` and ``None``."""
        try:
            batch = self.registry.batch(arguments, tool)
        except DispatchError:
            return tool, None, None
        items = [arguments] if batch is None else batch.calls
        rows = {legacy_label(tool, item) for item in items}
        if len(rows) == 1:
            return rows.pop()
        verbs, kinds, views = (set(column) for column in zip(*rows, strict=True))
        return (
            verbs.pop() if len(verbs) == 1 else "batch",
            kinds.pop() if len(kinds) == 1 else None,
            views.pop() if len(views) == 1 else None,
        )

    def execute(
        self, tool: str, arguments: Mapping[str, Any], ctx: Any = None
    ) -> str | CallToolResult:
        """Run one request: help, one call, or a batch. Blocking: the caller
        runs it off the event loop."""
        try:
            batch = self.registry.batch(arguments, tool)
        except DispatchError as exc:
            return _result(render_error(exc), True, [])
        if batch is not None:
            return self._batch(tool, batch, ctx)
        done = self._finish(self._plan(tool, arguments), tool, ctx)
        return _result(done.text, done.is_error, done.images)

    def _batch(self, tool: str, batch: Batch, ctx: Any) -> str | CallToolResult:
        plans = [self._plan(tool, item) for item in batch.calls]
        # a write is not started while another call of its batch is wrong
        held = tool in WRITE_TOOLS and any(p.error is not None for p in plans)
        dones: list[_Done] = []
        spent = 0
        for plan in plans:
            if held and plan.run is not None:
                done = _Done(plan.label, f"[error:NotRun] {texts.NOT_RUN}", True)
            else:
                done = self._finish(plan, tool, ctx)
            size = len(done.text.encode("utf-8"))
            if spent and spent + size > self.batch_bytes:
                done = self._omitted(tool, done)
            else:
                spent += size
            dones.append(done)
        text = repaired(batch.repairs, report([(d.label, d.text) for d in dones]))
        images = [image for d in dones for image in d.images]
        return _result(text, all(d.is_error for d in dones), images)

    @staticmethod
    def _omitted(tool: str, done: _Done) -> _Done:
        if done.is_error:
            return _Done(done.label, f"[error:Omitted] {texts.OMITTED_ERROR}", True)
        said = texts.OMITTED_WRITE if tool in WRITE_TOOLS else texts.OMITTED_READ
        return _Done(done.label, said, False)

    def _finish(self, plan: _Plan, tool: str, ctx: Any) -> _Done:
        if plan.error is not None:
            return _Done(plan.label, render_error(plan.error), True)
        if plan.run is None:
            return _Done(plan.label, plan.text or "", False)
        call = PrecisCall(ctx, tool, supplied=plan.supplied)
        try:
            text = plan.run(call)
        except DispatchError as exc:
            # an action's refusal (precis-static's, the library's) reads like
            # every other
            return _Done(plan.label, render_error(exc), True)
        text = repaired(plan.repairs, text)
        stash = call.result
        if stash is None:
            # an action that never reached core: static plugins
            return _Done(plan.label, text, failed(text))
        return _Done(
            plan.label, text, stash.is_error or failed(text), list(stash.images)
        )

    # ------------------------------------------------------------ one item

    def _plan(self, tool: str, item: Mapping[str, Any]) -> _Plan:
        name = label(item, tool)
        try:
            return self._resolve(tool, item, name)
        except DispatchError as exc:
            return _Plan(name, error=exc)

    def _resolve(self, tool: str, item: Mapping[str, Any], name: str) -> _Plan:
        if "calls" in item:
            raise _bad(
                'a call inside "calls" is one call: it cannot hold "calls" itself'
            )
        refusal = bare_refusal(self.registry, tool, item) or retired_refusal(tool, item)
        if refusal is not None:
            raise refusal
        path = item.get("path")
        if isinstance(path, str) and path.strip().endswith("?"):
            return _Plan(name, text=self._help(path.strip()[:-1]))
        if tool == SEARCH:
            return self._search(item, name)
        found = self.registry.resolve(tool, item)
        if isinstance(found, Help):
            return _Plan(name, text=_cap(found.text))
        return _Plan(
            name, run=found.run, repairs=found.repairs, supplied=frozenset(found.params)
        )

    def _search(self, item: Mapping[str, Any], name: str) -> _Plan:
        flat = {k: v for k, v in item.items() if k not in ("path", "t")}
        t = item.get("t")
        resume = _resume(flat.pop("args")) if "args" in flat else None
        if _cross_kind(t) or (resume is not None and isinstance(t, str)):
            if stray := sorted(_NOT_ARGS & flat.keys()):
                raise _bad(texts.STRAY_KEY.format(name=stray[0]))
            kind = t.strip() if isinstance(t, str) else None
            if resume is not None:
                flat["args"] = resume
            return _Plan(name, run=lambda call: call.verb("search", kind, **flat))
        if isinstance(t, str) and item.get("path") is None:
            refusal = self._no_search(t.strip())
            if refusal is not None:
                raise refusal
        found = self.registry.resolve(SEARCH, item)
        if isinstance(found, Help):
            return _Plan(name, text=_cap(found.text))
        return _Plan(
            name, run=found.run, repairs=found.repairs, supplied=frozenset(found.params)
        )

    def _no_search(self, kind: str) -> DispatchError | None:
        """The refusal for a search of an installed kind that has no search
        (calc, time), or ``None``.

        The registry answers such a search with the kinds that do have one.
        The kind asked for is not among them, which reads as "this kind does
        not exist" (T6 trial: an assistant then said there is no calculator).
        This refusal names the kind's own calls instead.
        """
        if kind not in self.registry.names():
            return None
        try:
            package = self.registry.package(kind)
        except DispatchError:
            return None  # cannot be loaded: the registry says why
        if package.search is not None:
            return None
        reads = sorted(n for n, a in package.actions.items() if a.tool == "get")
        hint = render("get", f"{kind}/?") + " lists its calls"
        if reads:
            hint += "; it is read with " + ", ".join(f"{kind}/{n}" for n in reads)
        return DispatchError("NotFound", f"{kind} has no search of its own", hint=hint)

    # ---------------------------------------------------------------- help

    def _help(self, path: str) -> str:
        parts = [p for p in path.split("/") if p]
        if parts == [SEARCH]:
            return _cap(self._search_page())
        if len(parts) == 2 and parts[1] == SEARCH and parts[0] != SEARCH:
            return _cap(self._kind_search_page(parts[0]))
        text = self.registry.help(path)
        if not parts:
            text = self._mark_unavailable(text)
        return _cap(text)

    def _mark_unavailable(self, text: str) -> str:
        reasons = self.unavailable() if self.unavailable is not None else {}
        if not reasons:
            return text
        lines = []
        for line in text.split("\n"):
            name = line[2:].split(":", 1)[0] if line.startswith("- ") else ""
            if name in reasons:
                line += f" (unavailable: {reasons[name]})"
            lines.append(line)
        return "\n".join(lines)

    def _copied_cross_kind_kinds(self) -> tuple[str, ...] | None:
        """Available copied-database cross-kind search kinds, or ``None``
        when the served runtime is not on a copied database.

        Uses the injected probe when set (``get_host()`` wires the live
        runtime); otherwise inspects an already-initialized runtime without
        booting one, so dry help needs no store.
        """
        if self.copied_cross_kind_kinds is not None:
            found = self.copied_cross_kind_kinds()
            return None if found is None else tuple(found)
        from precis.tools import core

        return _copied_cross_kind_kinds(core._runtime)

    def _search_page(self) -> str:
        kinds = sorted(k for a in self.registry.searchers() for k in a.kinds)
        every = [a.package for a in self.registry.searchers() if not a.kinds]
        lines = [
            'search: one tool for every kind. Send {"q": "<words>", "t": "<kind>"}.',
            '`t` is one kind, several ("paper,patent") or left out for every kind.',
            "Kinds with a search of their own: " + (", ".join(kinds) or "none") + ".",
        ]
        if every:
            lines.append("Any other kind: " + ", ".join(every) + ".")
        lines += [
            'Each kind takes its own narrowing keys: {"path": "<kind>/search?"} lists'
            " them.",
        ]
        lines += self._mode_lines()
        across = _cross_kind_keys(self._copied_cross_kind_kinds())
        if across:
            lines.append("Across kinds: " + ", ".join(across) + ".")
        lines += [
            "Several searches: "
            + render(
                "search",
                None,
                calls=[{"q": "<words>", "t": "paper"}, {"q": "<words>", "t": "patent"}],
            )
            + ".",
        ]
        return "\n".join(lines)

    def _mode_lines(self) -> list[str]:
        """``mode`` per kind, grouped by the values taken (gr8887939).

        Read from what each served search declares, never one list for all:
        a legacy wrapper's Literal, a core kind's handler ``door_choices``.
        A kind that declares no finite set (none, or a free string) is not
        listed; its ``<kind>/search?`` page says what it takes.
        """
        groups: dict[tuple[str, ...], list[str]] = {}
        for action in self.registry.searchers():
            for kind in action.kinds:
                values = _mode_choices(kind, action)
                if values:
                    groups.setdefault(values, []).append(kind)
        if not groups:
            return []
        return ["`mode`, per kind (another value is refused):"] + [
            "- " + ", ".join(values) + ": " + ", ".join(sorted(kinds))
            for values, kinds in sorted(groups.items(), key=lambda g: -len(g[1]))
        ]

    def _kind_search_page(self, kind: str) -> str:
        package = self.registry.package(kind)
        action = package.search
        if action is None:
            raise DispatchError(
                "NotFound",
                f"{kind} has no search of its own",
                hint=render("get", "?")
                + " lists the kinds; "
                + render("search", None, q="<words>")
                + " searches every kind",
            )
        return _action_page(kind, action)


def _action_page(kind: str, action: Action) -> str:
    where = ", ".join(action.kinds) or "any kind"
    lines = [f'{kind}/search (the `search` tool, t="{where}"): {action.doc.summary}']
    if action.doc.body:
        lines += ["", action.doc.body]
    lines.append("")
    if action.params:
        lines.append("Arguments:")
        for p in action.params:
            need = "required" if p.required else f"default {json.dumps(p.default)}"
            lines.append(f"- {p.name} ({p.type_text()}; {need}): {p.text}".rstrip())
    else:
        lines.append("Arguments: none")
    if action.doc.returns:
        lines.append(f"Returns: {action.doc.returns}")
    if action.doc.example:
        lines += ["", f"Example: {action.doc.example}"]
    return "\n".join(lines)
