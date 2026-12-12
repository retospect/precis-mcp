"""Discover wrapper contracts without constructing handlers or opening a store."""

from __future__ import annotations

import functools
import importlib
import inspect
import operator
import pkgutil
import sys
import types
import typing
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, fields
from functools import cache
from importlib.metadata import entry_points
from typing import Any, Literal, get_args, get_origin, get_type_hints

import precis.handlers
from precis.content import registry
from precis.content._search import _Query
from precis.content.handler import ContentHandler
from precis.dispatch import PLUGIN_GROUP
from precis.protocol import Handler, KindSpec
from precis.runtime import canon, trust_verb
from precis.runtime._shared import UNCITED_UNSUPPORTED_KINDS
from precis.runtime.angle import AngleMixin
from precis.runtime.dispatch import DispatchMixin, _handler_accepted_kwargs
from precis.runtime.introspect import IntrospectionMixin
from precis.runtime.memory_batch import dispatch_memory_batch
from precis.runtime.search import SearchMixin
from precis.tools import core
from precis.tools.mcp_slim import _CORE_NAMES
from precis.utils.handle_registry import STATIC_SERVED as STATIC_SERVED

VERBS = ("get", "search", "put", "edit", "delete", "tag", "link")
VERB_LEVEL = {"get": ("extent",)}
#: ``text`` on put and edit may be a handle envelope the runtime expands
#: before the handler sees a string (``DispatchMixin._dereference_write_args``)
TEXT_REF = dict[str, str]
#: edit modes the runtime answers itself on every kind (``mode='trust'``)
RUNTIME_EDIT_MODES = ("trust",)
_UNIONS = (types.UnionType, typing.Union)


def _every(cls: type[Handler]) -> bool:
    return True


def _walks_under(cls: type[Handler]) -> bool:
    # todo/taxon/job keep their own under=; the unsupported kinds refuse it
    return not cls.owns_under and cls.spec.kind not in UNCITED_UNSUPPORTED_KINDS


def _ref_id_facets(cls: type[Handler]) -> bool:
    # the facets resolve into ref-id channels the kind's search must read
    channels = {"include_ref_ids", "exclude_ref_ids"}
    return cls.spec.kind not in UNCITED_UNSUPPORTED_KINDS and channels <= (
        _handler_accepted_kwargs(cls, "search")
    )


def _merges(cls: type[Handler]) -> bool:
    # folder= runs the cross-kind fan-out, even for one kind
    return bool(cls.spec.supports_search_hits)


def _paper(cls: type[Handler]) -> bool:
    return cls.spec.kind == "paper"


def _memory(cls: type[Handler]) -> bool:
    # the labelled batch route expands memory searches only
    return cls.spec.kind == "memory"


def _finds_in_ref(cls: type[Handler]) -> bool:
    return bool(getattr(cls, "supports_find_in_ref", False))


@dataclass(frozen=True)
class RuntimeKey:
    """A key the runtime reads above the handler, so no handler declares it.

    ``consumer`` is the runtime code that reads it (the inventory reports its
    location); ``applies`` names the kinds it reaches: the runtime refuses it
    on the others before any handler runs."""

    annotation: Any
    consumer: Callable[..., Any]
    applies: Callable[[type[Handler]], bool] = _every


_FACET = DispatchMixin._resolve_source_facets
_UNDER = DispatchMixin._resolve_under
_INVOKE = DispatchMixin._invoke_handler

#: ``verb -> {key: RuntimeKey}``: what each verb's runtime consumes for the
#: kinds it applies to, beside the handler's own arguments
RUNTIME_KEYS: Mapping[str, Mapping[str, RuntimeKey]] = {
    "get": {
        "ring": RuntimeKey(dict[str, Any], _INVOKE),
        "context": RuntimeKey(int, _INVOKE, _finds_in_ref),
    },
    "search": {
        "under": RuntimeKey(str | int | list[str], _UNDER, _walks_under),
        "depth": RuntimeKey(int, _UNDER, _walks_under),
        "axis": RuntimeKey(str, _UNDER, _walks_under),
        "folder": RuntimeKey(str | int, DispatchMixin._hoist_folder_arg, _merges),
        "uncited": RuntimeKey(str, _FACET, _ref_id_facets),
        "cited": RuntimeKey(str, _FACET, _ref_id_facets),
        "hubbed": RuntimeKey(bool, _FACET, _paper),
        "novel_for": RuntimeKey(str, _FACET, _ref_id_facets),
        "canon": RuntimeKey(bool, canon.pop_canon_flag),
        "angle": RuntimeKey(float, AngleMixin._dispatch_angle),
        "like": RuntimeKey(str, AngleMixin._dispatch_angle),
        "n": RuntimeKey(int, AngleMixin._dispatch_angle),
        "key": RuntimeKey(str, IntrospectionMixin._meta_view),
        "bucket": RuntimeKey(
            Literal["hour", "day", "week", "month"], IntrospectionMixin._flow_view
        ),
        "exhausted": RuntimeKey(bool, SearchMixin._dispatch_stubs, _paper),
        "batch": RuntimeKey(list[dict[str, Any]], dispatch_memory_batch, _memory),
    },
    "put": {
        "reason": RuntimeKey(str, _INVOKE),
        "trust": RuntimeKey(dict[str, Any], trust_verb.pop_trust_payload),
        "writer": RuntimeKey(dict[str, str], trust_verb.pop_writer_payload),
    },
    "edit": {
        "mode": RuntimeKey(str, trust_verb.edit_trust),
        "reason": RuntimeKey(str, _INVOKE),
        "trust": RuntimeKey(dict[str, Any], trust_verb.pop_trust_payload),
        "writer": RuntimeKey(dict[str, str], trust_verb.pop_writer_payload),
    },
    "delete": {
        "writer": RuntimeKey(dict[str, str], trust_verb.pop_writer_payload),
    },
}


def runtime_keys(cls: type[Handler], verb: str) -> dict[str, RuntimeKey]:
    """The runtime keys of ``verb`` that reach this kind."""
    if issubclass(cls, ContentHandler):
        return {}
    return {
        name: key
        for name, key in RUNTIME_KEYS.get(verb, {}).items()
        if key.applies(cls)
    }


# These packages combine a precis handler with actions inherited from precis-static.
STATIC_BASES = {
    "chem": "precis_static.chem.Chem",
    "random": "precis_static.random.Random",
}


@dataclass(frozen=True)
class Arg:
    """Handler target (qualified as args.<key> on collision) and its declaration."""

    name: str
    annotation: Any
    default: Any
    source: Literal["param", "args", "verb"]
    location: str


def handler_kinds() -> dict[str, type[Handler]]:
    """Find built-ins and installed handlers, independent of credentials and test subclasses."""
    modules = {
        importlib.import_module(info.name).__name__
        for info in pkgutil.iter_modules(precis.handlers.__path__, "precis.handlers.")
    }
    plugins = {ep.load() for ep in entry_points(group=PLUGIN_GROUP)}
    kinds: dict[str, type[Handler]] = {}
    pending = Handler.__subclasses__()
    seen: set[type[Handler]] = set()
    while pending:
        cls = pending.pop()
        if cls in seen:
            continue
        seen.add(cls)
        pending.extend(cls.__subclasses__())
        if cls.__module__ not in modules and cls not in plugins:
            continue
        # A module imported twice (a failed or repeated import) leaves its old
        # class among the subclasses; only the class the module exports counts.
        if getattr(sys.modules.get(cls.__module__), cls.__qualname__, None) is not cls:
            continue
        spec = getattr(cls, "spec", None)
        if isinstance(spec, KindSpec):
            if spec.kind in kinds:
                raise ValueError(
                    f"{spec.kind!r} claimed by both {kinds[spec.kind]} and {cls}"
                )
            kinds[spec.kind] = cls
    return dict(sorted(kinds.items()))


def wrapper_handlers() -> dict[str, type[Handler]]:
    return {
        kind: cls for kind, cls in handler_kinds().items() if kind not in STATIC_SERVED
    }


def content_kinds() -> frozenset[str]:
    """The names of the registered Content kinds; imports none of them."""
    return frozenset(registry.entries())


def content_handlers(
    kinds: Iterable[str] | None = None,
) -> dict[str, type[ContentHandler]]:
    """Discover every registered Content class, regardless of the live switch.

    Both layouts need wrappers in the tree before an installation opts in.
    Keep the legacy inventory separate so its parity remains unchanged.
    ``kinds`` imports those kinds only: work on one kind must not depend on
    every other kind's module importing.
    """
    names = registry.entries() if kinds is None else kinds
    return {kind: registry.handler_class(kind) for kind in names}


def supported_verbs(cls: type[Handler]) -> tuple[str, ...]:
    return tuple(verb for verb in VERBS if getattr(cls.spec, f"supports_{verb}"))


@cache
def _parameters(func: Callable[..., Any]) -> dict[str, inspect.Parameter]:
    hints = get_type_hints(func)
    return {
        name: param.replace(annotation=hints.get(name, Any))
        for name, param in inspect.signature(func).parameters.items()
    }


def _location(func: Callable[..., Any]) -> str:
    code = func.__code__
    return f"{code.co_filename}:{code.co_firstlineno}"


def argument_set(cls: type[Handler], verb: str) -> dict[str, Arg]:
    """Inventory distinct targets that the wire fold can deliver to this handler.

    A handler parameter named ``kind`` is one: the fold files a flat ``kind``
    under ``args`` and the runtime hands it to the parameter (agentlog get)."""
    if issubclass(cls, ContentHandler):
        func = getattr(cls, verb)
        if verb == "search":
            # _select checks exactly this table, including arguments received
            # through search's catch-all. Do not maintain a parallel key list.
            hints = get_type_hints(_Query)
            return {
                field.name: Arg(
                    field.name,
                    hints[field.name],
                    field.default,
                    "param",
                    _location(func),
                )
                for field in fields(_Query)
            }
        content_args = {
            name: Arg(name, param.annotation, param.default, "param", _location(func))
            for name, param in _parameters(func).items()
            if param.kind is inspect.Parameter.KEYWORD_ONLY
        }
        # These keys stay in the shared doors' catch-alls so undeclared kinds
        # retain their existing refusal, including an explicitly supplied null.
        if verb == "put" and cls.comment_type is not None:
            content_args["id"] = Arg(
                "id", str | int | None, None, "param", _location(func)
            )
        if verb == "put" and cls.placeable:
            content_args["parent_id"] = Arg(
                "parent_id", str | int | None, None, "param", _location(func)
            )
        if (
            verb == "tag"
            and cls.comment_type is not None
            and cls.tag is ContentHandler.tag
        ):
            # The shared tag door's reason= (precis.content._reason).
            content_args["reason"] = Arg(
                "reason", str | None, None, "param", _location(func)
            )
        if verb == "get" and cls.terminal_statuses:
            content_args["offset"] = Arg("offset", int, 0, "param", _location(func))
        if verb in ("put", "edit"):
            for name in sorted(cls.data_keys):
                if name in content_args:
                    raise ValueError(f"{cls.spec.kind}/{verb}: data key shadows {name}")
                content_args[name] = Arg(name, Any, None, "args", _location(func))
        return content_args
    accepted = {
        name
        for name in _handler_accepted_kwargs(cls, verb)
        if name != "args" and not name.startswith("_")
    }
    args: dict[str, Arg] = {}
    for base in cls.__mro__:
        if verb not in base.__dict__:
            continue
        func = inspect.unwrap(base.__dict__[verb])
        for name, param in _parameters(func).items():
            if name in accepted and name not in args:
                args[name] = Arg(
                    name, param.annotation, param.default, "param", _location(func)
                )
        if accepted.issubset(args):
            break
    extra_keys = cls.ARGS_KEYS.get(verb, ())
    # The fold always routes a flat core name to the verb. Even handlers that
    # only declare its nested spelling (e.g. pcb put meta) expose both targets.
    collisions = _CORE_NAMES.get(verb, frozenset()).intersection(extra_keys) - {
        "kind",
        "args",
    }
    extras = cls.ARGS.get(verb)
    for name in sorted(extra_keys):
        target = f"args.{name}" if name in collisions else name
        if name.startswith("_") or target in args:
            continue
        annotation = extras.types.get(name, Any) if extras else Any
        args[target] = Arg(
            target, annotation, None, "args", _location(getattr(cls, verb))
        )
    for name in (*VERB_LEVEL.get(verb, ()), *sorted(collisions)):
        if name not in args:
            func = getattr(core, verb)
            param = _parameters(func)[name]
            args[name] = Arg(
                name, param.annotation, param.default, "verb", _location(func)
            )
    for name, consumed in runtime_keys(cls, verb).items():
        if name not in args:
            args[name] = Arg(
                name, consumed.annotation, None, "verb", _location(consumed.consumer)
            )
    if verb in ("put", "edit") and "text" in args:
        text = args["text"]
        args["text"] = Arg(
            "text",
            _with_text_ref(text.annotation),
            text.default,
            text.source,
            text.location,
        )
    if cls.spec.kind == "random" and verb == "get":
        # Slug selection and configuration belong to Random.slug in the base plugin.
        for key in ("view", "len", "alphabet"):
            args.pop(key, None)
    return args


def _with_text_ref(annotation: Any) -> Any:
    """``annotation`` that also takes the ``{"$ref": ...}`` envelope."""
    parts = get_args(annotation) if get_origin(annotation) in _UNIONS else ()
    members = [p for p in (parts or (annotation,)) if p is not type(None)]
    if any(p is Any or p is dict or get_origin(p) is dict for p in members):
        return annotation
    return functools.reduce(operator.or_, [*members, TEXT_REF, type(None)])


@dataclass(frozen=True)
class KindFacts:
    title: str
    description: str
    modes: tuple[str, ...]
    edit_modes: tuple[str, ...]
    views: tuple[str, ...]
    accepted_views: tuple[str, ...]


def kind_spec_facts(cls: type[Handler]) -> KindFacts:
    spec = cls.spec
    if issubclass(cls, ContentHandler):
        return KindFacts(
            spec.title,
            spec.description,
            (),
            cls.edit_modes,
            cls.get_views,
            cls.get_views,
        )
    try:
        views = cls.__new__(cls).accepted_views()
    except AttributeError:
        # A handler built without __init__ lacks its store; none needs one for
        # its views today (checked over all kinds), so this stays narrow.
        views = []
    return KindFacts(
        spec.title,
        spec.description,
        spec.modes or (),
        spec.edit_modes or (),
        spec.views or (),
        tuple(sorted(views)),
    )


def argument_differences(
    cls: type[Handler],
    verb: str,
    parameters: Iterable[str],
    documented: Iterable[str],
    renames: Mapping[str, str],
    excluded: Mapping[str, str],
) -> list[str]:
    """Compare wrapper parameter and Args names to the handler, allowing reviewed exclusions."""
    needed = argument_set(cls, verb)
    names = list(parameters)
    docs = list(documented)
    exposed = [renames.get(name, name) for name in names]
    prefix = f"{cls.spec.kind}/{verb}"
    problems = [
        f"{prefix}: missing {name} ({needed[name].location})"
        for name in sorted(needed.keys() - exposed - excluded.keys())
    ]
    for name in sorted(set(exposed) - needed.keys()):
        problems.append(f"{prefix}: unexpected argument {name}")
    for name in sorted(renames.keys() - names):
        problems.append(f"{prefix}: unused rename {name}")
    for name in sorted(excluded):
        if name not in needed or name in exposed or len(excluded[name].strip()) < 20:
            problems.append(f"{prefix}: invalid exclusion {name}")
    if len(exposed) != len(set(exposed)):
        problems.append(f"{prefix}: multiple parameters map to the same handler key")
    for name in sorted(set(names) - set(docs)):
        problems.append(f"{prefix}: missing Args entry {name}")
    for name in sorted(set(docs) - set(names)):
        problems.append(f"{prefix}: unexpected Args entry {name}")
    if sorted(names) == sorted(docs) and names != docs:
        problems.append(f"{prefix}: Args entries are out of signature order")
    if len(docs) != len(set(docs)):
        problems.append(f"{prefix}: duplicate Args entry")
    return problems
