"""Slim advertised MCP schema for ``put`` / ``edit`` / ``search``.

``tools/core.py``'s verb functions double as FastMCP tool schemas, so their
~100 kind-specific parameters were paid for by every turn of every session
(me690774). This module registers a *slim*
twin per verb: only the CORE parameters (chosen from 30 days of the prod
tool-call ledger) are advertised; everything else rides ``args={...}``.

The slim function forwards to the unchanged full function in
:mod:`precis.tools.core` (still used in-process, by the CLI adapter and by
the ``command`` profile), after promoting any ``args`` key that names one of
the full function's own parameters back to that parameter, provided the
target kind's handler declares it top-level. Other keys stay in ``args`` and ride the ``__extras__``
channel through the dispatcher's accepted-kwargs gate (unknown key ->
``BadInput`` listing the kind's accepted keys).

Backward compatibility: FastMCP's argument model silently drops undeclared
top-level keys (``extra='ignore'``), which would turn every legacy
``put`` call with a top-level ``rxn_smiles=`` key into a silent no-op.
:func:`allow_extra_arguments` swaps the registered tool's argument model for
one that keeps extras, and the slim function treats them as if they had been
passed inside ``args`` and appends a one-line deprecation note to the response.
"""

from __future__ import annotations

import functools
import inspect
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from mcp.types import CallToolResult, TextContent
from pydantic import ConfigDict

from precis.content import core_kind_for
from precis.mcpd.verbcall import render_verb
from precis.runtime.dispatch import CORE_PARAMS, coerce_json_container

#: FastMCP-injected, not part of the wire schema; kept in the signature so
#: FastMCP still detects it.
_INJECTED = ("ctx",)

_ARGS_LINE = (
    "Kind-specific fields go in `args={...}`; an unknown key fails the "
    "call with `[error:BadInput]` listing the kind's accepted ones."
)

#: Full-verb parameters the wrapper itself consumes — they never reach a
#: kind handler, so the ``accepted_top`` handler-kwargs gate must not keep
#: them in ``args``. ``search``'s legacy paging spellings are the case
#: that bites (gr530420): ``limit=3`` top-level was filed into ``args``,
#: died on the kind's unknown-key gate, and the deprecation note aimed
#: the caller at ``args={'limit': 3}`` — a second failing form. Nested
#: inside ``args=`` they still refuse (the args= slot is for kind keys);
#: the dispatcher's refusal names the canonical spelling in ``next:``.
_VERB_CONSUMED_PARAMS: dict[str, frozenset[str]] = {
    "search": frozenset({"k", "limit", "offset"}),
}

_SEARCH_DOC = """Hybrid lexical + semantic search across kinds.

`page_size` ≤ 100 bounds the top-N set (`k=`/`limit=` read as it). Omit
`kind` (or `'*'`) for cross-kind fan-out. `mode=` 'hybrid' (default) /
'lexical' / 'semantic' / 'verbatim'.
`scope=` is find-in-ref (handle or slug) on supported kinds. A refusal lists them.
`status=` filters `STATUS:` tags where supported. See the skill for row fields.
In voice chat, describe the ref first. Speak its `word` handle, never its number.
See get {"path": "skill/get", "id": "precis-word-handles-help"}.
`queries=` (ranked paper: `q=` and `answers=` optional; skill: fused
sections) and `batch=` (memory) are verb params. Unsupported kinds
refuse them with `not on <kind> yet`.
`NotFound … routes through the <role> node` identifies a kind
served elsewhere. Kind-specific fields go in
`args={...}`; an unknown key fails the call with `[error:BadInput]`
listing the kind's accepted keys.

Full docs: get {"path": "skill/get", "id": "precis-search-help"}.
"""


def _slim_doc(verb: str, full: Callable[..., Any]) -> str:
    if verb == "search":
        return _SEARCH_DOC
    doc = inspect.cleandoc(full.__doc__ or "")
    marker = "Full reference:"
    head, sep, tail = doc.partition(marker)
    return (
        f"{head.rstrip()}\n\n{_ARGS_LINE}\n\n{sep}{tail}"
        if sep
        else (f"{doc}\n\n{_ARGS_LINE}")
    )


def _append_note(result: Any, note: str) -> Any:
    """Append ``note`` to a str result; lead an error envelope with it.

    On an error the misplaced key is the likeliest cause, so the fix goes
    first rather than under the handler's own complaint.
    """
    if isinstance(result, str):
        return f"{result}\n{note}"
    if isinstance(result, CallToolResult):
        for part in result.content:
            if isinstance(part, TextContent):
                part.text = (
                    f"{note}\n{part.text}" if result.isError else f"{part.text}\n{note}"
                )
                break
        return result
    return result


def deprecation_note(keys: list[str]) -> str:
    joined = ", ".join(keys)
    return f"note: pass {joined} inside args={{...}}; top-level {joined} is deprecated"


def _gripe_export_call(kind: Any, kwargs: dict[str, Any], args: dict[str, Any]) -> bool:
    from precis.utils.browse_sort import gripe_export

    return gripe_export(kind if isinstance(kind, str) else None, {**args, **kwargs})


#: Returned by :func:`_removed_search_arg_error` (``render=False``) in place
#: of the rendered refusal: the caller only needs to know it would refuse.
_WOULD_REFUSE = object()


def _refusal(message: str, next_call: str, render: bool) -> Any:
    if not render:
        return _WOULD_REFUSE
    from precis.errors import BadInput
    from precis.tools.core import _get_runtime, _validation_error

    return _validation_error(
        _get_runtime().render_error(BadInput(message, next=next_call))
    )


def _removed_search_arg_error(
    verb: str,
    kind: Any,
    kwargs: dict[str, Any],
    args: dict[str, Any],
    render: bool = True,
) -> Any:
    if verb != "search" or core_kind_for(kind) is not None:
        return None
    supplied = set(kwargs) | set(args)
    # Refusal ``next=`` calls echo the caller's kind; 'paper' is the
    # fallback only when no kind was given (gr536312).
    kind_name = kind if isinstance(kind, str) and kind else "paper"
    # Top-level k/limit/offset are verb-consumed — _VERB_CONSUMED_PARAMS
    # promotes them to the full function, which maps k=/limit= onto
    # page_size= and owns the offset= value check (offset=0 no-ops,
    # offset>0 refuses). Only an args=-nested spelling refuses here: it
    # names no kind arg. Exceptions include ``args={'offset': N}`` on
    # the sort=/since=/until= source search — its exact-resume primitive
    # (gr608577/td610130) and the gripe export continuation (gr676097).
    refused_aliases = {"k", "limit", "offset"} - (
        {"offset"}
        if _source_search_call(kwargs, args) or _gripe_export_call(kind, kwargs, args)
        else set()
    )
    nested = sorted(set(args) & refused_aliases)
    if nested:
        key = "offset" if "offset" in nested else nested[0]
        if key == "offset":
            message = (
                "'offset' counted items in the removed paging model — "
                "search returns a bounded top-N set, not pages"
            )
            next_call = f"{render_verb('search', kind_name, q='<more specific terms>', page_size=10)}"
        else:
            message = (
                f"'{key}' is a search-level spelling of 'page_size' — "
                f"pass page_size={args[key]!r} top-level, not inside args="
            )
            next_call = (
                f"{render_verb('search', kind_name, q='…', page_size=args[key])}"
            )
        return _refusal(message, next_call, render)
    if "kinds" in supplied and kind != "skill":
        return _refusal(
            "kinds= is only a skill catalogue filter; it does not select search kinds",
            'search {"t": "memory,finding", "q": "…"}',
            render,
        )
    if "page" in supplied:
        # Memory index and reads listings are bounded enumerations —
        # args={'page': N} pages them (gr538490, gr563563). Ranked
        # search and every other kind still refuse.
        # view='count' pages its facet groups the same way (gr592971) —
        # the other:-tail next: call is issued with the same filters
        # plus args={'page': N+1} (td595880). The sort=/since=/until=
        # source-search primitive pages the same way (gr608577), and so
        # does the todo reto-queue window (gr673370). view='toc' pages
        # its tag forest too (gr692939) — the footer's own next: call
        # must replay, with or without a q narrowing.
        count_view = str(kwargs.get("view") or args.get("view") or "").strip() == (
            "count"
        )
        if (
            count_view
            or _reto_queue_call(kind, kwargs, args)
            or _memory_listing_call(kind, kwargs, args)
            or _source_search_call(kwargs, args)
        ):
            if "page" in kwargs:
                args["page"] = kwargs.pop("page")
        else:
            return _refusal(
                "search no longer paginates; refine the query or reduce "
                "page_size instead of requesting another page",
                f"{render_verb('search', kind_name, q='<more specific terms>', page_size=10)}",
                render,
            )
    return None


def _reto_queue_call(kind: Any, kwargs: dict[str, Any], args: dict[str, Any]) -> bool:
    """True for ``search {"t": "todo", "view": "reto-queue"}``.

    The queue is a bounded enumeration ordered most-blocked-first —
    ``args={'page': N}`` walks it under the ``page_size`` cap, with or
    without a ``q`` narrowing (gr673370).
    """
    if not (isinstance(kind, str) and kind.strip().lower() == "todo"):
        return False
    return str(kwargs.get("view") or args.get("view") or "").strip() == "reto-queue"


def _memory_listing_call(
    kind: Any, kwargs: dict[str, Any], args: dict[str, Any]
) -> bool:
    """True for memory's bounded-enumeration listings.

    ``view='index'`` and ``view='reads'`` take ``args={'page': N}``
    (gr538490, gr563563). ``q='*'`` folds to no-q, so it exempts too; a
    real query stays on the no-paginate refusal — those views rank.
    ``view='toc'`` always pages (gr692939): its forest is a bounded
    enumeration and its ``q=`` narrows that enumeration rather than
    ranking it, so the listing pages with or without a query.
    """
    if not (isinstance(kind, str) and kind.strip().lower() == "memory"):
        return False
    view = kwargs.get("view") or args.get("view")
    if view == "toc":
        return True
    if view not in ("index", "reads"):
        return False
    q = kwargs.get("q") or args.get("q")
    return not (isinstance(q, str) and q.strip() and q.strip() != "*")


def _source_search_call(kwargs: dict[str, Any], args: dict[str, Any]) -> bool:
    """True when the call routes to the sort=/since=/until= primitive.

    Source search takes ``args={'page': N}`` (gr608577) — mirrors
    :meth:`SearchMixin._is_source_search_request` minus the per-kind
    carve-outs, which keep their own doors anyway.
    """

    def _v(key: str) -> Any:
        v = kwargs.get(key)
        return v if v is not None else args.get(key)

    sort = str(_v("sort") or "").strip().lower()
    return (
        sort in ("relevance", "recency")
        or _v("since") is not None
        or _v("until") is not None
    )


def _handler_top_level(verb: str, kind: Any) -> frozenset[str] | None:
    """Top-level kwargs the ``kind`` handler's ``verb`` declares, else ``None``.

    ``None`` means "cannot tell" (no kind, unknown/disabled kind, handler
    tolerates extras, runtime not up): the caller then lifts every full-verb
    name as before, so the dispatcher's own refusal text is unchanged.
    """
    if not isinstance(kind, str) or not kind:
        return None
    try:
        from precis.protocol import TOLERATES_EXTRA_KWARGS_ATTR
        from precis.runtime.dispatch import _handler_accepted_kwargs
        from precis.tools.core import _get_runtime

        handler = _get_runtime().hub.handler_for(kind)
        method = getattr(handler, verb, None)
        if handler is None or method is None:
            return None
        if getattr(method, TOLERATES_EXTRA_KWARGS_ATTR, False):
            return None
        cls: Any = type(handler)
        return cast(frozenset[str], _handler_accepted_kwargs(cls, verb))
    except Exception:
        return None


@dataclass
class Folded:
    """Result of :func:`fold_call`.

    ``call`` is the kwargs for the full verb function in
    :mod:`precis.tools.core` (without ``ctx``); ``refusal`` is the rendered
    refusal when the verb must not run (search only); ``deprecated`` lists
    the top-level keys that were not declared (``legal_flat=False`` only).
    """

    call: dict[str, Any]
    refusal: Any | None
    deprecated: list[str]


#: Each verb's own core names: a flat key with one of these goes top-level
#: whatever the handler declares. put/edit/search use ``CORE_PARAMS`` (what
#: the slim schema advertises); get and delete are not slimmed, so theirs
#: are listed here. ``kind`` and ``args`` are handled by the fold itself.
_CORE_NAMES: dict[str, frozenset[str]] = {
    **{verb: frozenset(names) for verb, names in CORE_PARAMS.items()},
    "get": frozenset({"id", "view", "q", "extent"}),
    "delete": frozenset({"id", "mode", "reason", "dry_run"}),
}

#: Verbs with no ``args`` parameter: their keys all stay top-level.
_NO_ARGS_VERBS = frozenset({"tag", "link"})


@functools.cache
def _full_signature(full: Callable[..., Any]) -> inspect.Signature:
    return inspect.signature(full, eval_str=True)


def fold_call(
    verb: str,
    kind: str | None,
    flat: Mapping[str, Any],
    *,
    refuse: bool = True,
    legal_flat: bool = True,
    full: Callable[..., Any] | None = None,
    drop_none: bool = True,
) -> Folded:
    """Fold flat keys into the kwargs of the full ``verb`` function.

    A flat key goes top-level iff it is a parameter of the full verb function
    AND (the target handler declares it as an explicit parameter, via
    :func:`_handler_top_level`; or it is one of the verb's core names). Every
    other key goes into ``args``. When the handler is tolerant or unknown
    (``_handler_top_level`` is ``None``) every full-signature name is lifted.
    ``tag`` and ``link`` have no ``args``: their keys stay top-level. A flat
    key named ``kind`` always goes into ``args``: the discriminator is the
    positional ``kind``.

    ``refuse=False`` ignores search's removed-paging refusal (for the gates,
    which only need the call shape). ``legal_flat=False`` is the legacy
    slim-schema reading: an undeclared top-level key is reported in
    ``deprecated``. ``full`` overrides the function whose signature is read
    (default ``precis.tools.core.<verb>``). ``drop_none=False`` keeps
    ``None``-valued keys (``slim`` passes what FastMCP gives it unchanged).
    """
    if full is None:
        from precis.tools import core

        full = cast(Callable[..., Any], getattr(core, verb))
    full_sig = _full_signature(full)
    core_kind = core_kind_for(kind)
    kwargs: dict[str, Any] = dict(flat)
    if drop_none and core_kind is None:
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
    stray_kind = kwargs.pop("kind", None)
    stray_kind_given = stray_kind is not None or (not drop_none and "kind" in flat)
    deprecated: list[str] = []
    call: dict[str, Any] = {}
    if verb in _NO_ARGS_VERBS:
        call = kwargs
        if stray_kind_given:
            call["args"] = {**(call.get("args") or {}), "kind": stray_kind}
        if kind is not None or not drop_none:
            call["kind"] = kind
        return Folded(call, None, deprecated)
    args: dict[str, Any] = dict(kwargs.pop("args", None) or {})
    if drop_none and core_kind is None:
        args = {k: v for k, v in args.items() if v is not None}
    refused = _removed_search_arg_error(verb, kind, kwargs, args, render=refuse)
    if refused is not None and refuse:
        return Folded({}, refused, deprecated)
    core_names = _CORE_NAMES.get(verb, frozenset())
    for key, value in kwargs.items():
        if key in core_names:
            call[key] = value
        elif core_kind is None and key in _VERB_CONSUMED_PARAMS.get(verb, ()):
            # Verb-level alias (search's k=/limit=/offset=): the full
            # function consumes it — never a kind's args= key.
            call[key] = coerce_json_container(
                value, full_sig.parameters[key].annotation
            )
        else:
            # Undeclared top-level key: treat it as if it had been passed
            # inside ``args`` (a deprecated spelling only for ``slim``).
            if not legal_flat:
                deprecated.append(key)
            args.setdefault(key, value)
    if stray_kind_given:
        args.setdefault("kind", stray_kind)
    if kind is not None or not drop_none:
        call["kind"] = kind
    # Promote args keys that name a full-verb parameter back to that
    # parameter, so the verb function's own validation/forwarding runs.
    # Only lift what the target kind's handler declares top-level; any
    # other key (``source`` on pcb ``op=import_epro``) stays in ``args``.
    accepted_top = _handler_top_level(verb, kind)
    full_names = set(full_sig.parameters)
    nested_offset = verb == "search" and (
        _source_search_call(kwargs, args) or _gripe_export_call(kind, kwargs, args)
    )
    for key in list(args):
        if (
            key in full_names
            and key not in core_names
            and key not in ("kind", "args")
            and key not in _INJECTED
        ):
            # The source-search ``args={'offset': N}`` resume primitive
            # (td610130) rides ``__extras__`` — promoting it to the
            # verb-level param hits the removed-paging refusal.
            if nested_offset and key == "offset":
                continue
            if accepted_top is not None and key not in accepted_top:
                continue
            call[key] = coerce_json_container(
                args.pop(key), full_sig.parameters[key].annotation
            )
    if args:
        call["args"] = args
    return Folded(call, None, deprecated)


def make_slim_verb(verb: str, full: Callable[..., Any]) -> Callable[..., Any]:
    """Build the slim twin of ``full`` advertising only ``CORE_PARAMS[verb]``."""
    full_sig = inspect.signature(full, eval_str=True)
    keep = set(CORE_PARAMS[verb]) | set(_INJECTED)
    slim_params = [p for n, p in full_sig.parameters.items() if n in keep]
    missing = set(CORE_PARAMS[verb]) - set(full_sig.parameters)
    if missing:  # pragma: no cover - guarded by tests
        raise RuntimeError(f"slim {verb}: core params not on full verb: {missing}")

    def slim(**kwargs: Any) -> Any:
        injected = {k: kwargs.pop(k) for k in _INJECTED if k in kwargs}
        had_kind = "kind" in kwargs
        folded = fold_call(
            verb,
            kwargs.pop("kind", None),
            kwargs,
            legal_flat=False,
            full=full,
            drop_none=False,
        )
        if folded.refusal is not None:
            return folded.refusal
        call = folded.call
        if not had_kind:
            call.pop("kind", None)
        result = full(**call, **injected)
        if folded.deprecated:
            result = _append_note(result, deprecation_note(sorted(folded.deprecated)))
        return result

    slim.__name__ = full.__name__
    slim.__qualname__ = full.__qualname__
    slim.__module__ = full.__module__
    slim.__doc__ = _slim_doc(verb, full)
    annotations: dict[str, Any] = {p.name: p.annotation for p in slim_params}
    annotations["return"] = full_sig.return_annotation
    slim.__annotations__ = annotations
    if sys.version_info >= (3, 14):
        # Python 3.14 (PEP 649): ``functools.wraps`` copies ``__annotate__``
        # and no longer ``__annotations__``, and assigning
        # ``__annotations__`` leaves ``__annotate__`` at None. The server
        # registers a ``functools.wraps`` wrapper of this function, and
        # FastMCP reads that wrapper's type hints to find the injected
        # ``ctx``. With no hints there, ``ctx`` was advertised as a tool
        # argument (about 1 kB of schema per verb) and was never injected.
        import annotationlib

        def annotate(format: int, /) -> dict[str, Any]:
            if format == annotationlib.Format.STRING:
                return annotationlib.annotations_to_string(annotations)
            if format == annotationlib.Format.VALUE_WITH_FAKE_GLOBALS:
                raise NotImplementedError(format)
            return dict(annotations)

        cast(Any, slim).__annotate__ = annotate
    cast(Any, slim).__signature__ = full_sig.replace(parameters=slim_params)
    return slim


def allow_extra_arguments(tool: Any) -> None:
    """Make ``tool``'s FastMCP argument model keep undeclared keys.

    FastMCP validates a call against a pydantic model built from the
    function signature (``extra='ignore'`` by default) and then calls the
    function with only the declared fields, so an undeclared key vanishes
    before any of our code runs. Replace the model with a subclass that
    keeps extras and returns them from ``model_dump_one_level``. The
    advertised JSON schema (``tool.parameters``) was computed at
    registration and is not affected.
    """
    base = tool.fn_metadata.arg_model

    def model_dump_one_level(self: Any) -> dict[str, Any]:
        out = base.model_dump_one_level(self)
        out.update(self.model_extra or {})
        return out

    tool.fn_metadata.arg_model = type(
        base.__name__,
        (base,),
        {
            "model_config": ConfigDict(extra="allow", arbitrary_types_allowed=True),
            "model_dump_one_level": model_dump_one_level,
            "__module__": base.__module__,
        },
    )


def slim_verbs(registry: dict[str, dict[str, Any]]) -> dict[str, Callable[..., Any]]:
    """The slim twins for every verb in ``CORE_PARAMS`` present in ``registry``."""
    return {
        v: make_slim_verb(v, registry[v]["func"]) for v in CORE_PARAMS if v in registry
    }
