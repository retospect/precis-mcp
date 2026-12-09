"""The core kinds, found where they are declared.

A core kind exists because its module exists: one module in
:data:`PACKAGE` per kind, holding exactly one ``ContentHandler`` subclass
with a ``spec``. A kind that ships in another distribution names its class
in the :data:`GROUP` entry-point group (``<kind> = "pkg.mod:Class"``).
Nothing else lists the kinds, so adding one edits no shared file.

Why a scan and not a decorator or a hand list: a decorator registers only
when its module is imported, so something would still have to name every
module to import; a hand list is that same shared file. The scan needs
neither.

:func:`entries` reads each built-in module's source and does not import it:
the kind and the code are string literals in the class body (``code = "me"``
and ``spec = KindSpec(kind="memory", ...)``, where ``kind=`` may also name a
string attribute of the same class). A request path that asks which kinds
exist therefore pays for no handler's imports; :func:`handler_class` imports
the one module asked for. The source is believed only when it also proves
that the class descends from ContentHandler (its bases are followed by name
through ``from ... import``). Anything the source does not settle is imported
and the class itself is checked, so the answer stays right and only the cost
changes; a module with no such class raises. Entry-point classes are loaded,
as the plugin handlers already are at boot.

A built-in wins a clash with a plugin, and a plugin that fails to load is
logged and skipped. A built-in module that cannot be read, and each of two
built-ins that claim one kind or one code (no order between them could be
right), is left out and named by :func:`broken`. The other kinds are not
affected; the kind left out is unknown, so a switch that names it stops the
boot, and a guard test fails while :func:`broken` is not empty.
"""

from __future__ import annotations

import ast
import importlib
import logging
import pkgutil
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib.metadata import entry_points
from importlib.util import find_spec
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler

#: The package whose modules are the built-in core kinds, one module per kind.
PACKAGE = "precis.content.kinds"
#: The entry-point group of core kinds that ship in another distribution.
GROUP = "precis.content_kinds"

#: Where every core kind's ancestry must end, as ``(module, class name)``.
_BASE = ("precis.content.handler", "ContentHandler")
#: How many bases :func:`_descends` follows before it stops proving.
_DEPTH = 8

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class KindEntry:
    """One core kind, as its own module declares it."""

    kind: str
    code: str
    storage: Literal["core"]
    #: ``(module, attribute path)``; :func:`handler_class` imports it on demand.
    #: For an entry point this is the path the entry point itself names.
    handler: tuple[str, str]


def _assignment(statement: ast.stmt) -> tuple[str | None, ast.expr | None]:
    """The name and value of a plain or annotated class-body assignment."""
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target: ast.expr = statement.targets[0]
        value: ast.expr | None = statement.value
    elif isinstance(statement, ast.AnnAssign):
        target, value = statement.target, statement.value
    else:
        return None, None
    return (target.id, value) if isinstance(target, ast.Name) else (None, None)


def _source(module: str) -> str | None:
    """A module's source text, found without importing the module itself."""
    try:
        spec = find_spec(module)
    except (ImportError, ValueError):
        return None
    get_source = getattr(spec.loader if spec is not None else None, "get_source", None)
    text: str | None = get_source(module) if get_source is not None else None
    return text


def _descends(tree: ast.Module, cls: ast.ClassDef, depth: int = _DEPTH) -> bool:
    """Whether the source alone proves that ``cls`` descends from ContentHandler.

    A base is followed by name: to a class of the same module, or through an
    absolute ``from ... import`` to the source of the module it names. Any
    other spelling of a base proves nothing here, and the caller imports.
    """
    if depth == 0:
        return False
    imported = {
        alias.asname or alias.name: (node.module, alias.name)
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
        for alias in node.names
    }
    local = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    for base in cls.bases:
        if not isinstance(base, ast.Name):
            continue
        origin = imported.get(base.id)
        if origin == _BASE:
            return True
        if base.id in local:
            if local[base.id] is not cls and _descends(tree, local[base.id], depth - 1):
                return True
            continue
        text = _source(origin[0]) if origin is not None else None
        if origin is None or not text:
            continue
        other = ast.parse(text)
        for node in other.body:
            if isinstance(node, ast.ClassDef) and node.name == origin[1]:
                if _descends(other, node, depth - 1):
                    return True
    return False


def _declared(source: str) -> tuple[str, str, str] | None:
    """``(class name, kind, code)`` read from source text, or None.

    None means the text does not settle it, and the caller then imports the
    module and checks the class itself. The text settles it only when there
    is a single class with a ``spec``, the class provably descends from
    ContentHandler, ``spec`` is a ``KindSpec(...)`` call, and its ``kind`` and
    the class's ``code`` are string literals. A looser reading would let a
    name into the switch that fails only when its handler is constructed.
    """
    tree = ast.parse(source)
    found: list[tuple[ast.ClassDef, ast.expr | None, dict[str, str]]] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        literals: dict[str, str] = {}
        spec: ast.expr | None = None
        has_spec = False
        for statement in node.body:
            name, value = _assignment(statement)
            if name == "spec":
                has_spec, spec = True, value
            elif (
                name is not None
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
            ):
                literals[name] = value.value
        if has_spec:
            found.append((node, spec, literals))
    if len(found) != 1:
        return None
    cls, spec, literals = found[0]
    if not isinstance(spec, ast.Call) or not _descends(tree, cls):
        return None
    called = spec.func
    named = called.id if isinstance(called, ast.Name) else getattr(called, "attr", "")
    if named != "KindSpec":
        return None
    kind: str | None = None
    for keyword in spec.keywords:
        if keyword.arg != "kind":
            continue
        if isinstance(keyword.value, ast.Constant) and isinstance(
            keyword.value.value, str
        ):
            kind = keyword.value.value
        elif isinstance(keyword.value, ast.Name):
            kind = literals.get(keyword.value.id)
    code = literals.get("code")
    return None if kind is None or code is None else (cls.name, kind, code)


def _imported(module: str) -> tuple[str, str, str]:
    """``(class name, kind, code)`` from the imported module; raises when unclear."""
    from precis.content.handler import ContentHandler
    from precis.protocol import KindSpec

    loaded = importlib.import_module(module)
    classes = [
        value
        for value in vars(loaded).values()
        if isinstance(value, type)
        and issubclass(value, ContentHandler)
        and value.__module__ == module
        and isinstance(vars(value).get("spec"), KindSpec)
        and isinstance(getattr(value, "code", None), str)
    ]
    if len(classes) != 1:
        names = ", ".join(sorted(cls.__name__ for cls in classes)) or "none"
        raise ValueError(
            f"{module}: a kind module holds exactly one ContentHandler subclass "
            f"with a spec; found {names}"
        )
    cls = classes[0]
    return cls.__name__, cls.spec.kind, cls.code


def _module_entry(module: str) -> KindEntry:
    """Read one built-in module, from its source when that settles it."""
    source = _source(module)
    declared = _declared(source) if source else None
    name, kind, code = declared if declared is not None else _imported(module)
    return KindEntry(kind=kind, code=code, storage="core", handler=(module, name))


def _plugin_entries() -> list[KindEntry]:
    """Load the entry points; a failure is logged and that kind is skipped."""
    found: list[KindEntry] = []
    try:
        points = sorted(entry_points(group=GROUP), key=lambda point: point.name)
    except Exception as error:  # any installed distribution's metadata is read here
        _logger.warning("%s discovery failed: %s", GROUP, error, exc_info=True)
        return found
    for point in points:
        try:
            cls = point.load()
            from precis.content.handler import ContentHandler

            if not (isinstance(cls, type) and issubclass(cls, ContentHandler)):
                raise TypeError("not a ContentHandler subclass")
            if cls.spec.kind != point.name:
                raise ValueError(f"its spec names kind {cls.spec.kind!r}")
            # The entry point's own path, which just resolved: the class's
            # __module__ and __qualname__ need not lead back to it.
            entry = KindEntry(
                kind=point.name,
                code=cls.code,
                storage="core",
                handler=(point.module, point.attr),
            )
        except Exception as error:
            # Loading an entry point runs third-party code, which can raise
            # anything: one broken plugin is logged and must not stop the server.
            _logger.warning(
                "%s plugin %r failed to load (%s): %s",
                GROUP,
                point.name,
                type(error).__name__,
                error,
                exc_info=True,
            )
            continue
        found.append(entry)
    return found


@cache
def _scan() -> tuple[Mapping[str, KindEntry], Mapping[str, str]]:
    """Read every kind once per process: the usable entries, and what is broken.

    One kind module that cannot be read, or two that claim one kind or one
    code, must not take the other kinds down: nine lanes add modules here in
    parallel. Such a module is left out and named in the second mapping, by
    module, with the reason. Its kind is then unknown, so a switch that names
    it stops the boot, and the guard test fails on the mapping.
    """
    package = importlib.import_module(PACKAGE)
    read: list[KindEntry] = []
    broken: dict[str, str] = {}
    for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda i: i.name):
        if info.name.startswith("_"):
            continue
        module = f"{PACKAGE}.{info.name}"
        try:
            read.append(_module_entry(module))
        except Exception as error:
            # Importing a kind module runs its code, which can raise anything:
            # the failure is that kind's own, logged with its traceback.
            broken[module] = f"{type(error).__name__}: {error}"
            _logger.error(
                "core kind module %s is not registered: %s",
                module,
                broken[module],
                exc_info=True,
            )
    found: dict[str, KindEntry] = {}
    codes: dict[str, str] = {}
    for entry in read:
        same_kind = [e.handler[0] for e in read if e.kind == entry.kind]
        same_code = [e.kind for e in read if e.code == entry.code]
        if len(same_kind) > 1:
            # No order between two claimants could be right: neither is used.
            reason = f"core kind {entry.kind!r} is claimed by both " + " and ".join(
                same_kind
            )
        elif len(same_code) > 1:
            reason = (
                f"code {entry.code!r} is claimed by both core kinds "
                + " and ".join(repr(kind) for kind in same_code)
            )
        else:
            found[entry.kind] = entry
            codes[entry.code] = entry.kind
            continue
        broken[entry.handler[0]] = reason
        _logger.error(
            "core kind module %s is not registered: %s", entry.handler[0], reason
        )
    for entry in _plugin_entries():
        if entry.kind in found or entry.code in codes:
            _logger.warning(
                "%s plugin %r skipped: kind or code %r is already taken",
                GROUP,
                entry.kind,
                entry.code,
            )
            continue
        found[entry.kind] = entry
        codes[entry.code] = entry.kind
    return (
        MappingProxyType(dict(sorted(found.items()))),
        MappingProxyType(dict(sorted(broken.items()))),
    )


def entries() -> Mapping[str, KindEntry]:
    """Every usable core kind by name; computed once per process."""
    return _scan()[0]


def broken() -> Mapping[str, str]:
    """Built-in kind modules that are not registered, each with its reason."""
    return _scan()[1]


def handler_class(kind: str) -> type[ContentHandler]:
    """Import and return the handler class of ``kind``; KeyError when unknown."""
    from precis.content.handler import ContentHandler

    entry = entries()[kind]
    module, name = entry.handler
    cls: object = importlib.import_module(module)
    # An entry point may name a nested attribute (``Outer.Inner``).
    for part in name.split("."):
        cls = getattr(cls, part, None)
    if (
        not isinstance(cls, type)
        or not issubclass(cls, ContentHandler)
        or cls.spec.kind != kind
        or cls.code != entry.code
    ):
        raise ValueError(
            f"{module}.{name} is not the ContentHandler of kind {kind!r} "
            f"with code {entry.code!r}"
        )
    return cls


def clear() -> None:
    """Forget the discovered kinds; for tests that change what can be found."""
    _scan.cache_clear()
