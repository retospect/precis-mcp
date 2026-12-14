"""The call renderer's stdlib-only core: the call form, the renames, the planner.

This module imports nothing from ``precis`` (standard library only, at module
level or lazily), so the precis-geom wheel ships it: the hint and error text
that modules in that wheel and in ``precis.store`` build is written here, with
no ``precis.mcpd`` import. :mod:`precis.mcpd.calls`, :mod:`precis.mcpd.renames`
and :mod:`precis.mcpd.verbcall` keep their public names and re-export from
here, so every existing import keeps working.

Three layers, bottom up:

* :func:`render`: a call is written ``<tool> <json>``, the tool name, one
  space, one JSON object, ``path`` first when given (``search`` has none)::

      get {"path": "memory/get", "id": "me1"}
      search {"q": "ligand", "t": "paper"}

* :data:`RENAMES`, :data:`RESERVED_KEYS`, :func:`to_wrapper`: the one table of
  handler argument keys that cannot be wrapper names.
* :func:`plan_call` and :func:`render_verb`: an old-shape call (verb, kind,
  flat keys) to call text. The path rules (verb to tool, kind to path,
  renames, the precis-static rows) live here.

Three decisions need tables that live outside the standard library: the kind a
handle's two-letter code names (``precis.utils.handle_registry``, which reads
entry points), whether a head before a colon is a known kind, and whether a
time text names a span (``precis_static.time.is_window``). They arrive as
:class:`Resolvers`. ``plan_call(..., resolvers=...)`` takes them explicitly;
without the argument it uses the installed ones, which are :data:`NO_RESOLVERS`
until :func:`install_resolvers` replaces them. :mod:`precis.mcpd.verbcall`
installs the real ones when it is imported and passes them explicitly in its
own :func:`~precis.mcpd.verbcall.render_verb`, so that function does not depend
on what was installed. Where nothing is installed (the wheel) a call with no
kind and a handle id keeps the ``<kind>`` placeholder, a ``kind:id`` head is
left alone, and a time text is never a window.

The legacy call shape appears here only as the argument names of the
``verb, kind, **params`` signature; no old-form call text, so the codemod and
its ratchet need no exemption for this file.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, NamedTuple

# --- the call form -----------------------------------------------------------


def render(tool: str, path: str | None = None, **params: Any) -> str:
    """``<tool> <json>`` with ``path`` first (when given), then ``params``."""
    body: dict[str, Any] = {} if path is None else {"path": path}
    body.update(params)
    return f"{tool} {json.dumps(body, ensure_ascii=False)}"


# --- the renames table ---------------------------------------------------------

#: ``kind -> verb -> {wrapper name: handler key}``. The wrapper classes
#: (``precis.mcpd.kinds.<kind>``) take their ``RENAMES`` from
#: :func:`precis.mcpd.renames.for_kind`; the translator and :func:`render_verb`
#: read the same table, so a wrapper and the call text cannot drift.
#:
#: Shape: the legacy verb words (``get``, ``put``, ...). The wrapper name is
#: what the new-form call spells; the handler key is what today's handler reads.
#: Reasons (plans/T2 section 6): ``path`` and ``calls`` are reserved by the
#: library; ``from``, ``with`` and ``class`` are Python keywords; ``kind``
#: collides with the kind in the path.
#:
#: A target ``args.<key>`` is a handler ARGS key that has the same name as one
#: of the verb's core parameters (``title`` on paper put, ``q`` on quest get
#: ...). The plain public name keeps the core meaning (top level); the ARGS key
#: gets its own public name, ``args_<key>``, and the wrapper's ``forward`` puts
#: it into the explicit ``args`` dict, which the wire fold leaves alone. Only a
#: key that was nested in the old ``args={...}`` is renamed this way (plans/T1
#: finding 2).
#:
#: ``time`` is not a precis wrapper (precis-static serves it); its row lives
#: here only so the translator has one table. Wrappers never read it.
RENAMES: Mapping[str, Mapping[str, Mapping[str, str]]] = MappingProxyType(
    {
        "cad": {"get": {"file_path": "path"}},
        "se": {
            "get": {
                "file_path": "path",
                "from_": "from",
                "with_": "with",
                "node_kind": "kind",
            }
        },
        "structure": {"get": {"from_": "from", "with_": "with", "args_q": "args.q"}},
        "pcb": {"put": {"from_": "from", "args_meta": "args.meta"}},
        "handle": {"get": {"candidate_kind": "kind"}},
        "agentlog": {"get": {"searched_kind": "kind"}},
        # ARGS keys named like a core parameter (the plain name stays core)
        "datasheet": {
            "put": {"file_path": "path"},
            "edit": {"args_reason": "args.reason"},
        },
        "paper": {
            "put": {"args_title": "args.title"},
            "edit": {"args_reason": "args.reason"},
        },
        "pathway": {
            "get": {"class_": "class"},
            "search": {"args_status": "args.status"},
        },
        "quest": {"get": {"class_": "class", "args_q": "args.q"}},
        "todo": {"search": {"args_scope": "args.scope"}},
        # translator-only (precis-static's Time names the zone argument ``zone``)
        "time": {"get": {"zone": "from"}},
    }
)

#: argument names a flat call cannot carry (library-reserved), see plans/T2 A2
RESERVED_KEYS: frozenset[str] = frozenset({"path", "t", "calls"})


def to_wrapper(kind: str | None, verb: str, key: str, *, nested: bool = False) -> str:
    """The wrapper name of the handler key ``key`` (``key`` itself if none).

    ``nested`` is True for a key the old call put inside ``args={...}``: only
    those match an ``args.<key>`` target.
    """
    if kind is None:
        return key
    wanted = f"args.{key}" if nested else key
    pairs = RENAMES.get(kind, {}).get(verb, {})
    for wrapper_name, handler_key in pairs.items():
        if handler_key == wanted:
            return wrapper_name
    if nested:  # a plain target (``path`` -> ``file_path``) applies to both
        for wrapper_name, handler_key in pairs.items():
            if handler_key == key:
                return wrapper_name
    return key


# --- the planner's tables ------------------------------------------------------

#: legacy verb -> new tool (C1)
TOOL: Mapping[str, str] = {
    "get": "get",
    "search": "search",
    "put": "create",
    "edit": "create",
    "delete": "destroy",
    "tag": "create",
    "link": "create",
}
# The first verb listed for a tool is the default for a plugin action.
LEGACY_VERBS = tuple(TOOL)
TOOLS = tuple(dict.fromkeys(TOOL.values()))

#: ``kind=`` values of a search that mean "every kind": the new form omits ``t``
CROSS_ALIASES: frozenset[str] = frozenset({"*", "", "all", "any", "*all*"})

#: ``view=<label>`` labels of a get that the dispatcher reads as ``extent=``
#: (``handlers/_eye.is_eye_view``: the ladder labels or a ``+recall`` suffix)
EYE_LABELS: frozenset[str] = frozenset(
    {"kwd", "summary", "verbatim", "fisheye", "fisheye+1hop", "fisheye+2hop"}
)
RECALL_SUFFIX = "+recall"

#: a handle: two letters, then digits or a placeholder, then an optional suffix
HANDLE_RE = re.compile(r"^([a-z]{2})(\d+|<[^<>]*>|N|…|\.\.\.)(?:[~+\-.#/].*)?$")
KIND_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_PLACEHOLDER_RE = re.compile(r"^(<[^<>\n]*>|…|\.\.\.)$")
_COLON_ID_RE = re.compile(r"^([a-z][a-z0-9_-]*):(?!:)(.+)$", re.DOTALL)

#: leading address sigil -> (kind, keep the sigil in the id)  (dispatch._SIGIL_KIND)
_SIGILS: Mapping[str, tuple[str, bool]] = {"¶": ("draft", True), "§": ("paper", False)}

#: keys ``render`` cannot take as a keyword (its own parameters)
_RENDER_OWN = ("tool", "path")


class Untranslatable(Exception):
    """A call that cannot be written in the new form; ``code`` says why."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}:{detail}" if detail else code)

    @property
    def reason(self) -> str:
        return str(self)


def _plain(value: Any) -> Any:
    """``value`` as plain JSON data: what ``render`` cannot dump becomes ``str``.

    ``render`` writes ``json.dumps`` without ``default``, and a hint builder
    must never raise on an odd value (a set, a Path).
    """
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)


@dataclass
class Plan:
    """A planned new-form call: ``tool``, ``path`` (None for search), flat params."""

    tool: str
    path: str | None
    params: dict[str, Any]
    flags: list[str] = field(default_factory=list)

    def text(self) -> str:
        return render(
            self.tool,
            self.path,
            **{k: _plain(v) for k, v in self.params.items() if k not in _RENDER_OWN},
        )


# --- resolvers -----------------------------------------------------------------


class Resolvers(NamedTuple):
    """The three decisions that need a table outside the standard library."""

    #: the kind a handle's two-letter code names, or None for an unknown code
    kind_for_code: Callable[[str], str | None]
    #: whether a name is a known kind (the head of a ``kind:id`` id)
    is_known_kind: Callable[[str], bool]
    #: whether a time text names a span (``time/window``, else ``time/at``)
    is_window: Callable[[str], bool]


#: Resolves nothing: no handle code is known, no colon head is a kind, no time
#: text is a window.
NO_RESOLVERS = Resolvers(lambda _code: None, lambda _kind: False, lambda _expr: False)

_INSTALLED: dict[str, Resolvers] = {"resolvers": NO_RESOLVERS}


def install_resolvers(resolvers: Resolvers) -> None:
    """Make ``resolvers`` the ones :func:`plan_call` uses when given none."""
    _INSTALLED["resolvers"] = resolvers


def installed_resolvers() -> Resolvers:
    """The resolvers :func:`plan_call` uses when given none."""
    return _INSTALLED["resolvers"]


# --- handles ---------------------------------------------------------------


def kind_of_handle(value: Any, resolvers: Resolvers | None = None) -> str | None:
    """The kind a handle's two-letter code names, or None.

    ``value`` is one handle (``'pa12'``, ``'pc345'``, ``'me<N>'``, a handle
    with a ``~sel`` suffix) or a list/tuple of them that all name the same kind.
    A record code and a chunk code both name the owning record kind (``pc`` is
    ``paper``). ``md`` is the code of ``markdown`` and ``mi`` of the kind
    ``md``. Anything that is not a handle, an unknown code or a mixed list is
    None.
    """
    res = resolvers or installed_resolvers()
    if isinstance(value, (list, tuple)):
        kinds = {kind_of_handle(v, res) for v in value}
        return kinds.pop() if len(kinds) == 1 else None
    if not isinstance(value, str):
        return None
    m = HANDLE_RE.match(value.strip())
    return res.kind_for_code(m.group(1)) if m else None


def infer_kind_from_id(
    value: Any, resolvers: Resolvers | None = None
) -> tuple[str, Any]:
    """``(kind, id)`` for a call that names no kind; raises Untranslatable.

    Order: a handle's two-letter code; a ``kind:id`` head that is a known kind
    (the head is stripped); a ``¶`` or ``§`` sigil (the dispatcher's own rule).
    A bare slug or number is not guessed.
    """
    kind, ident, _ = _infer_kind(value, resolvers or installed_resolvers())
    return kind, ident


def _infer_kind(value: Any, res: Resolvers) -> tuple[str, Any, str]:
    if isinstance(value, (list, tuple)):
        found = [_infer_kind(v, res) for v in value]
        kinds = {k for k, _, _ in found}
        if len(kinds) != 1:
            raise Untranslatable("id-mixed-kinds")
        return kinds.pop(), [i for _, i, _ in found], found[0][2]
    if not isinstance(value, str):
        raise Untranslatable("id-not-handle")
    kind = kind_of_handle(value, res)
    if kind is not None:
        return kind, value, "kind-from-handle"
    stripped = value.strip()
    colon = _COLON_ID_RE.match(stripped)
    if colon and res.is_known_kind(colon.group(1)):
        return colon.group(1), colon.group(2), "kind-from-colon"
    sigil = _SIGILS.get(stripped[:1])
    if sigil is not None:
        return sigil[0], (stripped if sigil[1] else stripped[1:]), "kind-from-sigil"
    raise Untranslatable("id-not-handle")


# --- static-kind rows (plans/T5 section 1.4) ---------------------------------

Entry = list[Any]  # [key, value, nested]


def _find(entries: list[Entry], key: str) -> Entry | None:
    return next((e for e in entries if e[0] == key), None)


def _id_to_q(entries: list[Entry], flags: list[str]) -> None:
    ident = _find(entries, "id")
    if ident is None:
        return
    if _find(entries, "q") is not None:
        flags.append("id-dropped")
        entries.remove(ident)
        return
    ident[0] = "q"
    ident[1] = str(ident[1])


def _static_path(
    kind: str | None,
    verb: str,
    entries: list[Entry],
    flags: list[str],
    res: Resolvers,
) -> str | None:
    """The path of a precis-static action (rewriting ``entries``), else None."""
    if verb != "get":
        return None
    if kind == "calc":
        _id_to_q(entries, flags)
        view = _find(entries, "view")
        if view is not None:
            entries.remove(view)
            flags.append("view-dropped")
        return "calc/eval"
    if kind == "time":
        _id_to_q(entries, flags)
        q = _find(entries, "q")
        if q is not None and not isinstance(q[1], str):
            flags.append("q-not-literal")
        elif q is not None:
            if _PLACEHOLDER_RE.match(q[1].strip()) or "<" in q[1]:
                flags.append("q-not-literal")
            elif res.is_window(q[1]):
                return "time/window"
        return "time/at"
    if kind == "random":
        view = _find(entries, "view")
        if view is not None and view[1] == "slug":
            entries.remove(view)
            return "random/slug"
        return "random/get"
    return None


# --- the planner -------------------------------------------------------------


def _rename_keys(
    kind: str | None, verb: str, entries: list[Entry], flags: list[str]
) -> None:
    if kind is None:
        return
    for entry in entries:
        new = to_wrapper(kind, verb, entry[0], nested=bool(entry[2]))
        if new != entry[0]:
            entry[0] = new
            flags.append(f"rename:{new}")


def _flatten(items: Iterable[tuple[str, Any, bool]], *, strict: bool) -> list[Entry]:
    """Drop None values and ``__`` keys, splice ``args`` dicts in place.

    A key that ends up twice (after the renames) is a collision, see
    :func:`plan_call`.
    """
    seq = list(items)
    out: list[Entry] = []
    for key, value, nested in seq:
        if key.startswith("__") or value is None:
            continue
        if key == "args":
            if isinstance(value, Mapping):
                for k, v in value.items():
                    k = str(k)
                    if v is not None and not k.startswith("__"):
                        out.append([k, v, True])
                continue
            if strict:
                raise Untranslatable("args-not-dict")
        out.append([key, value, nested])
    return out


def plan_call(
    verb: str,
    kind: Any,
    items: Iterable[tuple[str, Any, bool]],
    *,
    strict: bool = False,
    resolvers: Resolvers | None = None,
) -> Plan:
    """Plan ``verb(kind=..., **items)`` as a new-form call.

    ``items`` are ``(key, value, nested)`` in call order; ``nested`` marks a
    key that came from the old ``args={...}`` dict. ``strict`` (the
    translator) raises :class:`Untranslatable` where the call cannot be
    written; lenient (``render_verb``, hint builders) never raises and writes a
    placeholder path instead. ``resolvers`` default to the installed ones.
    """
    res = resolvers or installed_resolvers()
    flags: list[str] = []
    entries = _flatten(items, strict=strict)
    if isinstance(kind, (list, tuple)):
        kind = ",".join(str(k) for k in kind) if verb == "search" else None
    kind = None if kind is None else str(kind).strip()
    search = verb == "search"

    if kind is None and not search:
        ident = _find(entries, "id")
        if ident is not None:
            try:
                kind, ident[1], how = _infer_kind(ident[1], res)
                flags.append(how)
            except Untranslatable:
                if strict:
                    raise
        elif strict:
            raise Untranslatable("no-kind")
    if kind is not None and _PLACEHOLDER_RE.match(kind) and strict:
        raise Untranslatable("kind-placeholder")

    path: str | None = None
    t: str | None = None
    if search:
        if kind is None:
            pass
        elif kind in CROSS_ALIASES:
            flags.append("star-kind")
        else:
            t = kind
            if "," in kind:
                flags.append("multi-kind")
    elif kind is not None:
        if strict and ("," in kind or kind in CROSS_ALIASES):
            raise Untranslatable("multi-kind-nonsearch", kind)
        if strict and not KIND_RE.match(kind):
            raise Untranslatable("kind-invalid", kind)
        path = _static_path(kind, verb, entries, flags, res)

    rename_kind = kind if not search else (t if t and "," not in t else None)
    _rename_keys(rename_kind, verb, entries, flags)

    if verb == "get":
        _eye_view(entries, flags)
    if search:
        _search_aliases(entries, flags, strict=strict)

    for key, _, _ in entries:
        if key in RESERVED_KEYS or key == "tool":
            if strict:
                raise Untranslatable("reserved-key", key)

    params: dict[str, Any] = {}
    if t is not None:
        params["t"] = t
    nested_keys: set[str] = set()
    for key, value, nested in entries:
        if key not in params:
            params[key] = value
            if nested:
                nested_keys.add(key)
        elif strict:
            raise Untranslatable("collision", key)
        elif key in nested_keys and not nested:
            params[key] = value  # the top-level key wins over an args one
            nested_keys.discard(key)

    tool = TOOL.get(verb, verb)
    if not search:
        shown = kind if kind is not None else "<kind>"
        path = path or f"{shown}/{verb}"
    return Plan(tool, path, params, flags)


def _eye_view(entries: list[Entry], flags: list[str]) -> None:
    """A get's ``view=<eye label>`` becomes ``extent=`` (dispatch ``_eye_extent``)."""
    view = _find(entries, "view")
    if view is None or not isinstance(view[1], str):
        return
    label = view[1].strip()
    if label not in EYE_LABELS and not label.endswith(RECALL_SUFFIX):
        return
    extent = _find(entries, "extent")
    if extent is None:
        view[0] = "extent"
        flags.append("view-to-extent")
    elif str(extent[1]).strip() == label:
        entries.remove(view)
        flags.append("view-to-extent")
    else:
        flags.append("view-extent-conflict")


def _search_aliases(entries: list[Entry], flags: list[str], *, strict: bool) -> None:
    """Top-level ``k=``/``limit=`` are ``page_size=``; ``offset=0`` is a no-op."""
    for entry in list(entries):
        key, value, nested = entry
        if nested:
            if key == "offset":
                # the resume key of a ranked search: flat ``offset`` is the
                # verb-level alias, so the old ``args={'offset': N}`` stays an
                # explicit ``args`` dict, which the wire fold leaves alone
                entry[0], entry[1], entry[2] = "args", {"offset": value}, False
                flags.append("offset-in-args")
            continue
        if key in ("k", "limit"):
            if _find(entries, "page_size") is not None:
                if strict:
                    raise Untranslatable("collision", "page_size")
                continue
            entry[0] = "page_size"
            flags.append(f"{key}-to-page_size")
        elif key == "offset":
            if value in (0, "0"):
                entries.remove(entry)
                flags.append("offset-dropped")
            else:
                flags.append("offset-left")


def render_verb(verb: str, kind: Any, /, **params: Any) -> str:
    """New-form call text for an old-shape ``verb(kind=kind, **params)``.

    ``verb`` is one of the seven legacy verbs; ``kind`` the kind or None. The
    rules, applied in one place:

    * verb to tool (``put``/``edit``/``tag``/``link`` to ``create``, ``delete``
      to ``destroy``) and the kind to the path ``<kind>/<verb>``; ``search``
      has no path, its kind becomes ``t`` (first), absent for ``*``, ``all``,
      ``any``, ``''`` and ``*all*``, a comma list stays as given;
    * ``kind=None`` takes the kind from the ``id`` handle prefix, and otherwise
      writes the placeholder package ``<kind>``; this never raises;
    * ``None`` values and ``__``-prefixed keys are dropped; a dict-valued
      ``args`` is spliced into flat keys in place;
    * renames (:data:`RENAMES`), the precis-static rows (calc, time, random),
      eye-ladder ``view=`` to ``extent=`` on get, ``k=``/``limit=`` to
      ``page_size=`` on search.

    Keys are written in the order given, so converted f-strings keep today's
    order. A key named ``path`` or ``tool`` that no rename covers is dropped.
    The handle, colon-kind and time-window decisions use the installed
    :class:`Resolvers`; see the module docstring.
    """
    items: Sequence[tuple[str, Any, bool]] = [(k, v, False) for k, v in params.items()]
    return plan_call(verb, kind, items).text()
