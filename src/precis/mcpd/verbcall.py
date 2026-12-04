"""Old-shape call (verb, kind, flat keys) to new-form call text, in one place.

Code that builds a hint, a ``next=`` line or an error text calls
:func:`render_verb` instead of formatting ``get(kind=..., id=...)`` by hand,
so the path rules (verb to tool, kind to path, renames, the precis-static
rows) live in one module and a later rule change is a one-line edit.
:mod:`precis.mcpd.translate` plans its calls through :func:`plan_call` too.

The planner itself is :mod:`precis.utils.callform` (stdlib only, shipped in the
precis-geom wheel, which has no ``precis.mcpd``); the names it defines are
re-exported here. What stays here is what needs a table outside the standard
library: the handle-code table (``precis.utils.handle_registry``) and the
time-window test (``precis_static.time.is_window``), both imported lazily
inside the resolvers below, never at module level. This module hands them to
the planner as :data:`RESOLVERS` and installs them for
``precis.utils.callform.render_verb`` when it is imported, so a process that
loads :mod:`precis.mcpd` renders the same text through either function.
:func:`render_verb` here passes :data:`RESOLVERS` explicitly and does not
depend on what was installed.

This file legitimately holds the legacy call shape (it is on the codemod's
exclusion list).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from precis.utils import callform
from precis.utils.callform import CROSS_ALIASES as CROSS_ALIASES
from precis.utils.callform import EYE_LABELS as EYE_LABELS
from precis.utils.callform import HANDLE_RE as HANDLE_RE
from precis.utils.callform import KIND_RE as KIND_RE
from precis.utils.callform import RECALL_SUFFIX as RECALL_SUFFIX
from precis.utils.callform import TOOL as TOOL
from precis.utils.callform import Plan as Plan
from precis.utils.callform import Resolvers
from precis.utils.callform import Untranslatable as Untranslatable


def _kind_for_code(code: str) -> str | None:
    from precis.utils import handle_registry

    try:
        return handle_registry.kind_for_code(code)[0]
    except KeyError:
        return None


def _is_known_kind(kind: str) -> bool:
    from precis.utils import handle_registry

    return handle_registry.is_known_kind(kind)


def _is_window(expr: str) -> bool:
    """Whether a time text names a span: ``precis_static.time.is_window``."""
    from precis_static.time import is_window

    return bool(is_window(expr))


#: the real handle table, colon-kind test and time-window test
RESOLVERS = Resolvers(_kind_for_code, _is_known_kind, _is_window)

callform.install_resolvers(RESOLVERS)


def kind_of_handle(value: Any) -> str | None:
    """The kind a handle's two-letter code names, or None.

    ``value`` is one handle (``'pa12'``, ``'pc345'``, ``'me<N>'``, a handle
    with a ``~sel`` suffix) or a list/tuple of them that all name the same kind.
    A record code and a chunk code both name the owning record kind (``pc`` is
    ``paper``). ``md`` is the code of ``markdown`` and ``mi`` of the kind
    ``md``. Anything that is not a handle, an unknown code or a mixed list is
    None.
    """
    return callform.kind_of_handle(value, RESOLVERS)


def infer_kind_from_id(value: Any) -> tuple[str, Any]:
    """``(kind, id)`` for a call that names no kind; raises Untranslatable.

    Order: a handle's two-letter code; a ``kind:id`` head that is a known kind
    (the head is stripped); a ``¶`` or ``§`` sigil (the dispatcher's own rule).
    A bare slug or number is not guessed.
    """
    return callform.infer_kind_from_id(value, RESOLVERS)


def plan_call(
    verb: str,
    kind: Any,
    items: Iterable[tuple[str, Any, bool]],
    *,
    strict: bool = False,
) -> Plan:
    """Plan ``verb(kind=..., **items)`` as a new-form call.

    ``items`` are ``(key, value, nested)`` in call order; ``nested`` marks a
    key that came from the old ``args={...}`` dict. ``strict`` (the
    translator) raises :class:`Untranslatable` where the call cannot be
    written; lenient (``render_verb``, hint builders) never raises and writes a
    placeholder path instead. See :func:`precis.utils.callform.plan_call`.
    """
    return callform.plan_call(verb, kind, items, strict=strict, resolvers=RESOLVERS)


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
    * renames (:mod:`precis.mcpd.renames`), the precis-static rows (calc, time,
      random), eye-ladder ``view=`` to ``extent=`` on get, ``k=``/``limit=`` to
      ``page_size=`` on search.

    Keys are written in the order given, so converted f-strings keep today's
    order. A key named ``path`` or ``tool`` that no rename covers is dropped.
    """
    items: Sequence[tuple[str, Any, bool]] = [(k, v, False) for k, v in params.items()]
    return plan_call(verb, kind, items).text()
