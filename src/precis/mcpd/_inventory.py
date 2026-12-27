"""Discover wrapper contracts without constructing handlers or opening a store."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, fields
from functools import cache
from importlib.metadata import entry_points
from typing import Any, Literal, get_type_hints

import precis.handlers
from precis.content import registry
from precis.content._search import _Query
from precis.content.handler import ContentHandler
from precis.dispatch import PLUGIN_GROUP
from precis.protocol import Handler, KindSpec
from precis.runtime.dispatch import _handler_accepted_kwargs
from precis.tools import core
from precis.tools.mcp_slim import _CORE_NAMES
from precis.utils.callform import LEGACY_VERBS as VERBS

RUNTIME_EDIT_MODES: tuple[str, ...] = ()


@dataclass(frozen=True)
class Arg:
    """Handler target (qualified as args.<key> on collision) and its declaration."""

    name: str
    annotation: Any
    default: Any
    source: Literal["param", "args", "verb"]
    location: str


def runtime_keys(cls: type[Handler], verb: str) -> dict[str, Arg]:
    """Arguments consumed by native dispatch before the named handler method."""
    if cls.spec.kind == "skill" and verb == "get":
        return {"ring": Arg("ring", dict[str, Any], None, "verb", _location(cls.eye))}
    return {}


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
    return handler_kinds()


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
                if (field.name != "root" or cls.comment_type)
                and (field.name != "sealed" or cls.type == "memory")
                and (field.name != "doable" or cls.type == "todo")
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
        if verb == "edit" and cls.type == "todo":
            content_args["parent"] = Arg(
                "parent", str | int | None, None, "param", _location(func)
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
        if verb == "get" and (cls.terminal_statuses or cls.page_links):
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
    # Native job calls reach the handler directly, without legacy eye or reference expansion.
    shared = ("extent",) if cls.spec.kind == "skill" and verb == "get" else ()
    for name in (*shared, *sorted(collisions)):
        if name not in args:
            func = getattr(core, verb)
            param = _parameters(func)[name]
            args[name] = Arg(
                name, param.annotation, param.default, "verb", _location(func)
            )
    for name, entry in runtime_keys(cls, verb).items():
        args.setdefault(name, entry)
    return args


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
