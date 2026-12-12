"""The lane adapters, found where they are declared.

An adapter exists because its module exists: one module (or package) of
:data:`PACKAGE` per adapter, named for it, whose top-level
``SPEC = LaneAdapterSpec(...)`` is read from the source text without
importing the module. A vendor shipped in another distribution names its
module in the :data:`GROUP` entry-point group (``<name> = "pkg.mod"``); its
spec is read the same way. Nothing else lists the adapters, the way
:mod:`precis.content.registry` finds the core kinds.

``SPEC`` must be plain values: string and boolean literals, tuples, and
``LaneAdapterSpec(...)`` / ``Terms(...)`` calls with keyword arguments. A
spec that needs code to compute cannot be read by ``plans/`` and is
refused, as is one that :class:`~precis.lane_adapters.declare.LaneAdapterSpec`
itself refuses (a missing field, an unknown capability).

Nothing is dropped silently. A built-in module that cannot be read, whose
``SPEC.name`` is not its module name, or that claims a placement token
another built-in claims (no order between them could be right), is left out
and named by :func:`broken`; so is an entry point that cannot be read, that
claims a name or token a built-in holds (the built-in wins), or that shares
a name or token with another entry point (neither is used). A guard test
fails while :func:`broken` is not empty.

:func:`load` imports one adapter's module for the worker and checks that the
module's own ``SPEC`` equals the one read from source and that it defines
:data:`~precis.lane_adapters.declare.REQUIRED_FUNCTIONS`.
"""

from __future__ import annotations

import ast
import importlib
import logging
import pkgutil
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from importlib.metadata import EntryPoint, entry_points
from importlib.util import decode_source, find_spec
from pathlib import Path
from types import MappingProxyType, ModuleType

from precis.lane_adapters.declare import (
    REQUIRED_FUNCTIONS,
    LaneAdapterSpec,
    SpecError,
    Terms,
)

#: The package whose modules are the built-in lane adapters.
PACKAGE = "precis.lane_adapters"
#: The entry-point group of lane adapters that ship in another distribution.
GROUP = "precis.lane_adapters"
#: Modules of :data:`PACKAGE` that are the machinery, not adapters.
INFRASTRUCTURE = frozenset({"declare", "registry", "testing"})

#: The calls a ``SPEC`` may make, by the name it is called with.
_CONSTRUCTORS: dict[str, Callable[..., object]] = {
    "LaneAdapterSpec": LaneAdapterSpec,
    "Terms": Terms,
}

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AdapterEntry:
    """One registered lane adapter: its spec and the module that declares it."""

    spec: LaneAdapterSpec
    module: str
    builtin: bool


def _literal(node: ast.expr, where: str) -> object:
    """A plain value of a ``SPEC`` expression; raises SpecError on anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str | bool):
        return node.value
    if isinstance(node, ast.Tuple):
        return tuple(_literal(item, where) for item in node.elts)
    if isinstance(node, ast.Call):
        called = node.func
        named = (
            called.id if isinstance(called, ast.Name) else getattr(called, "attr", "")
        )
        constructor = _CONSTRUCTORS.get(named)
        if constructor is None or node.args:
            raise SpecError(
                f"{where}: a call in SPEC must be LaneAdapterSpec(...) or "
                "Terms(...) with keyword arguments only"
            )
        kwargs: dict[str, object] = {}
        for keyword in node.keywords:
            if keyword.arg is None:
                raise SpecError(f"{where}: SPEC may not unpack **arguments")
            kwargs[keyword.arg] = _literal(keyword.value, f"{where}.{keyword.arg}")
        try:
            return constructor(**kwargs)
        except TypeError as error:
            # A missing or unknown field: the dataclass names it.
            raise SpecError(f"{where}: {error}") from error
    raise SpecError(
        f"{where}: SPEC holds {ast.unparse(node)!r}, not a plain value "
        "(string, boolean, tuple)"
    )


def spec_from_source(source: str, where: str = "SPEC") -> LaneAdapterSpec:
    """The ``SPEC`` a module's source declares; raises SpecError when unreadable."""
    found: list[ast.expr] = []
    for statement in ast.parse(source).body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "SPEC" for t in targets):
            found.append(value)
    if len(found) != 1:
        raise SpecError(
            f"{where}: an adapter module assigns SPEC exactly once at top level; "
            f"found {len(found)}"
        )
    spec = _literal(found[0], where)
    if not isinstance(spec, LaneAdapterSpec):
        raise SpecError(f"{where}: SPEC is not a LaneAdapterSpec(...)")
    return spec


def _own_file(module: str, origin: str, roots: Sequence[str]) -> Path:
    """``origin`` resolved, if it is ``module``'s own source under a trusted root.

    Its own source is ``<root>/<leaf>.py`` or ``<root>/<leaf>/__init__.py``,
    a regular file, with symlinks resolved on both sides. So a symlink
    escaping the root, or naming another file, is refused, as is a finder's
    spec that points at an unrelated file.
    """
    try:
        path = Path(origin).resolve(strict=True)
    except OSError as error:
        raise SpecError(
            f"{module}: its file {origin} cannot be resolved: {error}"
        ) from error
    leaf = module.rpartition(".")[2]
    if not leaf.isidentifier():
        raise SpecError(f"{module}: {leaf!r} is not a single module-name component")
    own: set[Path] = set()
    for root in roots:
        try:
            base = Path(root).resolve(strict=True)
        except OSError:
            continue
        own.update((base / f"{leaf}.py", base / leaf / "__init__.py"))
    if path.suffix != ".py" or not path.is_file() or path not in own:
        raise SpecError(
            f"{module}: its file {origin} is not its own .py source under "
            f"a trusted root ({', '.join(map(str, roots)) or 'none'})"
        )
    return path


def _source(module: str) -> str:
    """A module's source text, found without importing the module itself.

    The spec found must name ``module``. Its loader's ``get_source`` is
    asked first. A loader without one (an import hook such as pytest's
    assertion rewriter, which claims a module named on its command line)
    leaves the spec's file, read in its place only if it is the module's
    own source under the ``__path__`` of the package ``module`` names as
    its parent, never one the spec names. A top-level module has no parent
    to trust, so it gets no fallback.
    """
    spec = find_spec(module)
    if spec is None:
        raise SpecError(f"{module}: no source to read")
    if spec.name != module:
        raise SpecError(f"{module}: the import system's spec names {spec.name!r}")
    get_source = getattr(spec.loader, "get_source", None)
    text: str | None = get_source(module) if get_source is not None else None
    if text is None and spec.has_location and spec.origin:
        parent_name = module.rpartition(".")[0]
        parent = sys.modules.get(parent_name) if parent_name else None
        trusted = [str(root) for root in getattr(parent, "__path__", ())]
        text = decode_source(_own_file(module, spec.origin, trusted).read_bytes())
    if not text:
        raise SpecError(f"{module}: no source to read")
    return text


def read_spec(module: str) -> LaneAdapterSpec:
    """The spec of ``module``, read from its source; raises SpecError."""
    try:
        source = _source(module)
    except (ImportError, ValueError, OSError, SyntaxError) as error:
        raise SpecError(f"{module}: {error}") from error
    try:
        return spec_from_source(source, module)
    except SyntaxError as error:
        raise SpecError(f"{module}: {error}") from error


def _installed_points(group: str) -> Iterable[EntryPoint]:
    return entry_points(group=group)


class Registry:
    """The adapters of one package plus one entry-point group, read once.

    The default instance (:func:`default`) reads :data:`PACKAGE` and
    :data:`GROUP`; a test builds its own over a package of fakes.
    """

    def __init__(
        self,
        package: str = PACKAGE,
        group: str = GROUP,
        *,
        points: Callable[[str], Iterable[EntryPoint]] = _installed_points,
        skip: frozenset[str] = INFRASTRUCTURE,
    ) -> None:
        self.package = package
        self.group = group
        self._points = points
        self._skip = skip

    def _builtins(self, broken: dict[str, str]) -> dict[str, AdapterEntry]:
        package = importlib.import_module(self.package)
        read: list[AdapterEntry] = []
        for info in sorted(
            pkgutil.iter_modules(package.__path__), key=lambda i: i.name
        ):
            if info.name.startswith("_") or info.name in self._skip:
                continue
            module = f"{self.package}.{info.name}"
            try:
                spec = read_spec(module)
                if spec.name != info.name:
                    raise SpecError(
                        f"SPEC.name {spec.name!r} is not the module's name {info.name!r}"
                    )
            except SpecError as error:
                broken[module] = str(error)
                continue
            read.append(AdapterEntry(spec=spec, module=module, builtin=True))
        found: dict[str, AdapterEntry] = {}
        for entry in read:
            same = [
                e.module
                for e in read
                if e.spec.placement_token == entry.spec.placement_token
            ]
            if len(same) > 1:
                # No order between two claimants could be right: neither is used.
                broken[entry.module] = (
                    f"placement token {entry.spec.placement_token!r} is claimed by "
                    + " and ".join(same)
                )
                continue
            found[entry.spec.name] = entry
        return found

    def _plugins(
        self, found: Mapping[str, AdapterEntry], broken: dict[str, str]
    ) -> dict[str, AdapterEntry]:
        try:
            points = sorted(self._points(self.group), key=lambda point: point.name)
        except Exception as error:  # any installed distribution's metadata is read here
            _logger.warning("%s discovery failed: %s", self.group, error, exc_info=True)
            broken[f"entry point group {self.group}"] = (
                f"{type(error).__name__}: {error}"
            )
            return {}
        read: list[AdapterEntry] = []
        for point in points:
            where = f"entry point {point.name} = {point.value}"
            try:
                if point.attr:
                    raise SpecError(
                        "an adapter entry point names a module, not an attribute"
                    )
                spec = read_spec(point.module)
                if spec.name != point.name:
                    raise SpecError(f"its SPEC.name is {spec.name!r}")
            except SpecError as error:
                broken[where] = str(error)
                continue
            except Exception as error:
                # find_spec imports the plugin's parent packages, which run
                # third-party code: one broken plugin must not take the
                # built-ins down with it.
                _logger.warning(
                    "%s plugin %r failed to read: %s",
                    self.group,
                    point.name,
                    error,
                    exc_info=True,
                )
                broken[where] = f"{type(error).__name__}: {error}"
                continue
            read.append(AdapterEntry(spec=spec, module=point.module, builtin=False))
        tokens = {e.spec.placement_token: e.spec.name for e in found.values()}
        plugins: dict[str, AdapterEntry] = {}
        for entry in read:
            spec = entry.spec
            where = f"entry point {spec.name} = {entry.module}"
            if spec.name in found or spec.placement_token in tokens:
                broken[where] = (
                    f"name {spec.name!r} or placement token {spec.placement_token!r} "
                    "is held by a built-in adapter"
                )
                continue
            rivals = [
                e.module
                for e in read
                if e is not entry
                and (
                    e.spec.name == spec.name
                    or e.spec.placement_token == spec.placement_token
                )
            ]
            if rivals:
                broken[where] = (
                    f"name {spec.name!r} or placement token {spec.placement_token!r} "
                    "is also claimed by " + " and ".join(rivals)
                )
                continue
            plugins[spec.name] = entry
        return plugins

    @cached_property
    def _scan(self) -> tuple[Mapping[str, AdapterEntry], Mapping[str, str]]:
        broken: dict[str, str] = {}
        found = self._builtins(broken)
        found.update(self._plugins(found, broken))
        for where, reason in sorted(broken.items()):
            _logger.error("lane adapter %s is not registered: %s", where, reason)
        return (
            MappingProxyType(dict(sorted(found.items()))),
            MappingProxyType(dict(sorted(broken.items()))),
        )

    def entries(self) -> Mapping[str, AdapterEntry]:
        """Every usable adapter by name."""
        return self._scan[0]

    def broken(self) -> Mapping[str, str]:
        """Modules and entry points that are not registered, each with its reason."""
        return self._scan[1]

    def spec(self, name: str) -> LaneAdapterSpec:
        """The spec of adapter ``name``; KeyError when it is not registered."""
        return self.entries()[name].spec

    def by_token(self, token: str) -> LaneAdapterSpec | None:
        """The adapter a host's placement token stands for, or None."""
        for entry in self.entries().values():
            if entry.spec.placement_token == token:
                return entry.spec
        return None

    def load(self, name: str) -> ModuleType:
        """Import adapter ``name``'s module for the worker side, checked.

        Raises KeyError when the adapter is not registered and SpecError when
        the imported module's ``SPEC`` differs from its source or a required
        function is missing.
        """
        entry = self.entries()[name]
        module = importlib.import_module(entry.module)
        if getattr(module, "SPEC", None) != entry.spec:
            raise SpecError(
                f"{entry.module}: the imported SPEC differs from its source"
            )
        missing = [
            fn for fn in REQUIRED_FUNCTIONS if not callable(getattr(module, fn, None))
        ]
        if missing:
            raise SpecError(f"{entry.module}: defines no {', '.join(missing)}")
        return module


_default: Registry | None = None


def default() -> Registry:
    """The registry of :data:`PACKAGE` and :data:`GROUP`, read once per process."""
    global _default
    if _default is None:
        _default = Registry()
    return _default


def entries() -> Mapping[str, AdapterEntry]:
    """Every usable built-in or plugin adapter by name."""
    return default().entries()


def broken() -> Mapping[str, str]:
    """Adapter modules and entry points that are not registered, with reasons."""
    return default().broken()


def spec(name: str) -> LaneAdapterSpec:
    """The spec of adapter ``name``; KeyError when it is not registered."""
    return default().spec(name)


def load(name: str) -> ModuleType:
    """Import adapter ``name``'s module for the worker side, checked."""
    return default().load(name)


def clear() -> None:
    """Forget the discovered adapters; for tests that change what can be found."""
    global _default
    _default = None
