"""Calls that hold f-string expressions become ``render_verb(...)`` code.

The expression's template has every f-string replacement field as a sentinel
name ``__FV<n>__`` (the translator's own sentinel, which it refuses). A call
with sentinels cannot be translated to text; it is converted to the code
``render_verb("get", kind, id=expr, ...)`` that builds the same text at run
time, so the path and rename rules stay in :mod:`precis.mcpd.verbcall`.
"""

from __future__ import annotations

import ast
import keyword
import re
from collections.abc import Callable
from dataclasses import dataclass

from precis.mcpd.renames import RENAMES, RESERVED_KEYS
from precis.mcpd.translate import (
    DETECTOR,
    Untranslatable,
    _parse_call,
    _to_json,
)
from precis.mcpd.verbcall import plan_call

from .emit import Code, Unit, py_fstring, py_str, py_value

SENT = re.compile(r"__FV(\d+)__")
_SENT_FULL = re.compile(r"__FV(\d+)__")
#: wrapped in parentheses when used as a keyword value
_PLAIN_EXPR = (ast.Name, ast.Attribute, ast.Call, ast.Subscript, ast.Constant)
_COMPLEX = (
    ast.JoinedStr,
    ast.IfExp,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)
#: top-level search keys the wire reads as aliases: flat here, plain in ``args``
_SEARCH_ALIASES = frozenset({"k", "limit", "offset", "page_size"})


def _keys_renamed(verb: str, kind: str | None) -> frozenset[str]:
    """Handler and wrapper names the RENAMES table touches for ``verb`` (of one
    kind, or of every kind when the kind is only known at run time)."""
    names: set[str] = set()
    for name, verbs in RENAMES.items():
        if kind is not None and name != kind:
            continue
        for wrapper, handler in verbs.get(verb, {}).items():
            names.update((wrapper, handler.removeprefix("args.")))
    return frozenset(names)


@dataclass(frozen=True)
class UnitInfo:
    """What the codemod needs to know about one f-string replacement field."""

    text: str  # ``{...}`` as written
    expr: str  # the expression source
    conversion: str  # '', 'r', 's' or 'a'
    spec: bool
    complex: bool
    wrap: bool

    @property
    def code(self) -> str:
        return f"({self.expr})" if self.wrap else self.expr


def unit_info(fv: ast.FormattedValue, part_text: str, unit_text: str) -> UnitInfo:
    expr = ast.get_source_segment(part_text, fv.value) or ""
    conversion = "" if fv.conversion == -1 else chr(fv.conversion)
    return UnitInfo(
        text=unit_text,
        expr=expr,
        conversion=conversion,
        spec=fv.format_spec is not None,
        complex=any(isinstance(n, _COMPLEX) for n in ast.walk(fv.value)),
        wrap=not isinstance(fv.value, _PLAIN_EXPR),
    )


def sentinels(node: ast.AST) -> set[int]:
    """The indexes of the f-string fields a subtree of the call mentions."""
    found: set[int] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            found.update(int(m) for m in SENT.findall(n.id))
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            found.update(int(m) for m in SENT.findall(n.value))
    return found


class _Convert:
    """One conversion of a call, spelled with one inner quote character."""

    def __init__(self, verb: str, units: dict[int, UnitInfo], quote: str) -> None:
        self.verb = verb
        self.units = units
        self.q = quote
        self.flags: list[str] = []
        self.probes: list[tuple[str, object, bool]] = []

    def _unit(self, index: int) -> UnitInfo:
        info = self.units.get(index)
        if info is None:
            raise Untranslatable("fstring-expr", "unknown field")
        if info.complex:
            raise Untranslatable("fstring-expr", "complex")
        if "\n" in info.expr or not info.expr:
            raise Untranslatable("fstring-expr", "multiline")
        return info

    def value(self, node: ast.expr, key: str) -> str:
        """Python source of the value ``node`` of keyword ``key``."""
        if not sentinels(node):
            return py_value(_to_json(node, self.flags, key), self.q)
        if isinstance(node, ast.Name):
            m = _SENT_FULL.fullmatch(node.id)
            if m is None:
                raise Untranslatable("fstring-expr", "adjacent fields")
            info = self._unit(int(m[1]))
            if info.spec or info.conversion not in ("", "r"):
                raise Untranslatable("fstring-expr", "conversion")
            return info.code
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return self._string(node.value)
        if isinstance(node, (ast.List, ast.Tuple)):
            return "[" + ", ".join(self.value(e, key) for e in node.elts) + "]"
        if isinstance(node, ast.Dict):
            pairs = []
            for knode, vnode in zip(node.keys, node.values):
                if (
                    not isinstance(knode, ast.Constant)
                    or not isinstance(knode.value, str)
                    or sentinels(knode)
                ):
                    raise Untranslatable("fstring-expr", "dict key")
                pairs.append(
                    f"{py_str(knode.value, self.q)}: {self.value(vnode, knode.value)}"
                )
            return "{" + ", ".join(pairs) + "}"
        raise Untranslatable("fstring-expr", type(node).__name__)

    def _string(self, value: str) -> str:
        whole = _SENT_FULL.fullmatch(value)
        if whole is not None:
            info = self._unit(int(whole[1]))
            if not info.conversion and not info.spec:
                return f"str({info.code})"
        pieces: list[str | Unit] = []
        pos = 0
        for m in SENT.finditer(value):
            if m.start() > pos:
                pieces.append(value[pos : m.start()])
            info = self._unit(int(m[1]))
            if info.conversion in ("r", "a"):
                raise Untranslatable("fstring-expr", "repr inside quotes")
            pieces.append(Unit(info.text))
            pos = m.end()
        if pos < len(value):
            pieces.append(value[pos:])
        if any(isinstance(p, str) and DETECTOR.search(p) for p in pieces):
            raise Untranslatable("fstring-expr", "nested call")
        return py_fstring(pieces, self.q)

    def kind(self, node: ast.expr) -> str:
        if isinstance(node, ast.Constant) and node.value is Ellipsis:
            raise Untranslatable("kind-placeholder")
        if not sentinels(node):
            kind = _to_json(node, self.flags, "kind")
            if kind is not None and not isinstance(kind, str):
                raise Untranslatable("kind-not-str")
            return py_value(kind, self.q)
        if isinstance(node, ast.Name):
            m = _SENT_FULL.fullmatch(node.id)
            if m is None:
                raise Untranslatable("fstring-expr", "adjacent fields")
            info = self._unit(int(m[1]))
            if info.spec or info.conversion != "r":
                raise Untranslatable("kind-not-str")
            return info.code
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            whole = _SENT_FULL.fullmatch(node.value)
            if whole is not None:
                info = self._unit(int(whole[1]))
                if not info.conversion and not info.spec:
                    return info.code
            return self._string(node.value)
        raise Untranslatable("fstring-expr", type(node).__name__)


def _kwarg(name: str, code: str, quote: str) -> str:
    if name.isidentifier() and not keyword.iskeyword(name):
        return f"{name}={code}"
    return f"**{{{py_str(name, quote)}: {code}}}"


def _build(
    verb: str, call: ast.Call, units: dict[int, UnitInfo], quote: str
) -> tuple[str, list[tuple[str, object, bool]], str | None]:
    """The ``render_verb(...)`` text, the planner probe items and the probe kind."""
    conv = _Convert(verb, units, quote)
    kind_code = "None"
    kind_probe: str | None = None
    kwargs: list[str] = []
    probes: list[tuple[str, object, bool]] = []
    kind_node = next((kw.value for kw in call.keywords if kw.arg == "kind"), None)
    static_kind = (
        kind_node.value
        if isinstance(kind_node, ast.Constant)
        and isinstance(kind_node.value, str)
        and not sentinels(kind_node)
        else None
    )
    flat_unsafe = _keys_renamed(verb, static_kind) | RESERVED_KEYS | {"tool"}
    if verb == "search":
        flat_unsafe |= _SEARCH_ALIASES
    top = {kw.arg for kw in call.keywords if kw.arg not in (None, "args")}
    for kw in call.keywords:
        name = kw.arg or ""
        if SENT.search(name):
            raise Untranslatable("fstring-expr", "field in a key")
        node = kw.value
        if name == "kind":
            kind_code = conv.kind(node)
            kind_probe = _probe_kind(node)
            continue
        if name == "args":
            if isinstance(node, ast.Constant) and node.value is None:
                continue
            if not isinstance(node, ast.Dict):
                raise Untranslatable("args-not-dict")
            entries = []
            for knode, vnode in zip(node.keys, node.values):
                if (
                    not isinstance(knode, ast.Constant)
                    or not isinstance(knode.value, str)
                    or sentinels(knode)
                ):
                    raise Untranslatable("args-nonjson", "dict key")
                entries.append((knode.value, vnode))
            keys = [k for k, _ in entries]
            flat = (
                not set(keys) & flat_unsafe
                and not set(keys) & top
                and len(set(keys)) == len(keys)
            )
            coded = [(k, conv.value(v, k), v) for k, v in entries]
            for k, _, v in coded:
                probes.append((k, _probe(v, k), True))
            if flat:
                kwargs.extend(_kwarg(k, c, quote) for k, c, _ in coded)
            else:
                body = ", ".join(f"{py_str(k, quote)}: {c}" for k, c, _ in coded)
                kwargs.append("args={" + body + "}")
            continue
        kwargs.append(_kwarg(name, conv.value(node, name), quote))
        probes.append((name, _probe(node, name), False))
    head = f"render_verb({py_str(verb, quote)}, {kind_code}"
    return head + "".join(", " + k for k in kwargs) + ")", probes, kind_probe


def _probe(node: ast.expr, key: str) -> object:
    """A stand-in value for the planner's checks."""
    if not sentinels(node):
        return _to_json(node, [], key)
    if key != "id":
        return "x"
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and not _SENT_FULL.fullmatch(node.value)
    ):
        return SENT.sub(
            "1", node.value
        )  # a compound id: the text around the field counts
    return "pa1"


def _probe_kind(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and node.value is None:
        return None
    if sentinels(node):
        return "paper"
    kind = _to_json(node, [], "kind")
    return kind if isinstance(kind, str) else None


def convert_call(
    verb: str, src: str, units: dict[int, UnitInfo], *, repair_flags: list[str]
) -> Code:
    """The ``render_verb`` code for the old call ``src`` that holds fields.

    Raises :class:`Untranslatable` where the translator would refuse the call
    for the same shape, or where a field is used in a way the codemod cannot
    keep equivalent (adjacent fields, a conversion in a value, ...).
    """
    call = _parse_call(verb, src, repair_flags)
    if any(isinstance(a, ast.Starred) for a in call.args) or any(
        k.arg is None for k in call.keywords
    ):
        raise Untranslatable("star-args")
    if call.args:
        raise Untranslatable("positional")
    if not call.keywords:
        raise Untranslatable("empty-call")
    variants: dict[str, str] = {}
    last_probes: list[tuple[str, object, bool]] = []
    last_kind: str | None = None
    for quote in ("'", '"'):
        text, last_probes, last_kind = _build(verb, call, units, quote)
        variants[quote] = text
    kinds_present = any(kw.arg == "kind" for kw in call.keywords)
    if not kinds_present:
        id_kw = next((kw for kw in call.keywords if kw.arg == "id"), None)
        if id_kw is not None and isinstance(id_kw.value, ast.Name):
            # a bare field: the id is not known to be a handle text
            m = _SENT_FULL.fullmatch(id_kw.value.id)
            if m is not None and not units[int(m[1])].conversion:
                raise Untranslatable("id-not-handle")
    items = [(k, v, nested) for k, v, nested in last_probes]
    plan_call(verb, last_kind, items, strict=True)
    return Code(variants)


def make_unit_resolver(
    infos: dict[int, UnitInfo],
) -> Callable[[re.Match[str]], str]:
    """Replace ``__FV<n>__`` in a text by the field's source, for diagnostics."""

    def sub(m: re.Match[str]) -> str:
        info = infos.get(int(m[1]))
        return info.text if info is not None else m[0]

    return sub
