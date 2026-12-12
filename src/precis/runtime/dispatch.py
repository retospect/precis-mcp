"""Core dispatch: verb routing, kind/handler resolution, handler
invocation — the in-process MCP verb call (`runtime.dispatch`; not the
`Hub` registration table in `precis/dispatch.py`, nor the dispatch
worker).

``DispatchMixin`` carries ``dispatch()``/``dispatch_with_status()``, the
single-kind ``kind=`` resolution chain (2-char handle-code expansion,
id-prefix/sigil/relative-handle inference), and handler invocation
(extras whitelist, required-kwarg check, default-tags policy). Cross-kind/
source-search fan-out lives in :mod:`precis.runtime.search`; angle
spray+dreamable region in :mod:`precis.runtime.angle`; hint emission in
:mod:`precis.runtime.hints`; error rendering in
:mod:`precis.runtime.error`. ``PrecisRuntime`` (``precis.runtime.core``)
composes all of them via multiple inheritance — every method runs
against the same ``self`` regardless of defining file.

``dispatch_with_status`` is the single chokepoint every verb call passes
through (MCP server, CLI, in-process agent tick), so it's where the
best-effort tool-call ledger write lives
(:meth:`DispatchMixin._record_tool_call`, migration 0133,
:mod:`precis.tool_ledger`).
"""

from __future__ import annotations

import ast
import contextlib
import contextvars
import copy
import functools
import inspect
import json
import logging
import os
import random
import re
import textwrap
import time
import urllib.error
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import psycopg

from precis import search_feedback
from precis.agentlog import current_from_env, write_search_trace
from precis.content import core_kind_for, core_kinds
from precis.content import gate as content_gate
from precis.corrected_call import (
    IN_FLIGHT_CALL,
    drop_wrapper_defaults,
    verb_top_level,
)
from precis.errors import (
    BadInput,
    Denied,
    Gone,
    Internal,
    NotFound,
    PrecisError,
    RateLimited,
    Unsupported,
    Upstream,
    nearest_option,
    render_corrected_call,
)
from precis.filing_origin import writer_stamp
from precis.mcpd.verbcall import render_verb
from precis.protocol import (
    _ALL_VERBS,
    TOLERATES_EXTRA_KWARGS_ATTR,
    ArgsView,
    Handler,
    Verb,
)
from precis.response import Response
from precis.runtime._shared import CROSS_KIND_ALIASES as _CROSS_KIND_ALIASES
from precis.runtime._shared import (
    CROSS_KIND_SOURCE_ALIAS,
    CROSS_KIND_SOURCE_KINDS,
    RuntimeShape,
)
from precis.runtime._shared import CROSS_KIND_WILDCARD as _CROSS_KIND_WILDCARD
from precis.runtime._shared import (
    PAPER_QUERIES_DECIDED_KEY as _PAPER_QUERIES_DECIDED_KEY,
)
from precis.runtime._shared import Q_STAR_FOLDED_KEY as _Q_STAR_FOLDED_KEY
from precis.runtime._shared import RESOLVED_FACETS_KEY as _RESOLVED_FACETS_KEY
from precis.runtime._shared import (
    SOURCE_SEARCH_TRIGGER_LABEL as _SOURCE_SEARCH_TRIGGER_LABEL,
)
from precis.runtime._shared import (
    UNCITED_UNSUPPORTED_KINDS as _UNCITED_UNSUPPORTED_KINDS,
)
from precis.runtime.canon import (
    canon_line,
    pop_canon_flag,
    refuse_exact_mode,
)
from precis.runtime.canon import resolve as resolve_canon
from precis.runtime.provenance import capture_prior_prose, sync_write_mentions
from precis.runtime.trust_verb import (
    TRUST_VERBS,
    WRITER_NUDGE,
    WRITER_NUDGE_DRAFT,
    WRITER_NUDGE_KINDS,
    WRITER_VERBS,
    create_receipt,
    edit_trust,
    pop_trust_payload,
    pop_writer_payload,
    producer_kwargs,
    served_line,
    trust_footer,
    written_line,
)
from precis.runtime.under_facet import UNDER_NEXT
from precis.store._review_ops import trust_refusal
from precis.store._salience import current_background_actor
from precis.store.pool_health import (
    UNREACHABLE_CAUSE,
    UNREACHABLE_NEXT,
    diagnose_pool,
)
from precis.store.revision_context import (
    current_revision_context,
    process_actor,
    revision_context,
)
from precis.store.types import _KIND_STATUS_VALUES
from precis.utils import handle_registry, search_trace
from precis.utils.canon import CanonState
from precis.utils.canon import bind as canon_bind
from precis.utils.canon import unbind as canon_unbind
from precis.utils.hostname import node_role_labels
from precis.utils.http import VendorError
from precis.utils.match_all import fold_match_all_q
from precis.utils.secret_scan import mask_secrets

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler
    from precis.runtime.angle import AngleMixin
    from precis.store import Store
    from precis.store.types import ResolvedHandle

log = logging.getLogger(__name__)


_VERBS: tuple[Verb, ...] = _ALL_VERBS

#: Per-call image sink — the MCP tool layer binds a list around a
#: dispatch so a handler's ``Response.images`` (the figure render
#: check's PNG, gr592765) reach the wire as ``ImageContent`` blocks
#: instead of dying inside the text-only ``(body, is_error)`` contract.
#: A ContextVar — same pattern as ``search_trace.CURRENT`` — so
#: concurrent dispatches on one runtime never mix payloads; unbound
#: (``None``) on every in-process caller, where binary has no consumer.
_RESPONSE_IMAGES: contextvars.ContextVar[list[Any] | None] = contextvars.ContextVar(
    "precis_response_images", default=None
)

#: Post-resolution kind gate. The MCP tool layer binds a callable
#: ``(verb, args)`` that raises when the call, *after* handle routing has
#: rewritten ``args['kind']`` (a converted ``pa<id>`` handle becomes its
#: new kind), leaves a capability token's allow-list. ``None`` on every
#: in-process caller.
_KIND_GATE: contextvars.ContextVar[Callable[[str, dict[str, Any]], None] | None] = (
    contextvars.ContextVar("precis_kind_gate", default=None)
)

#: Top-level ``tools/core.py`` verb kwargs whose declared default is
#: **not** ``None``, or that the verb forwards unconditionally
#: (``edit(mode='find-replace', verdict='approved')``, ``link(mode='add')``,
#: ``search(page=1)`` — and ``page_size``, whose wrapper value is now
#: ``None`` when unset so the paper handler can pick its mode-aware
#: default, but which stays tolerated for callers that do pass it).
#: Every other
#: top-level kwarg defaults to ``None`` and is stripped by
#: :meth:`DispatchMixin._invoke_handler`'s ``clean`` filter unless the
#: caller actually supplied it — so its presence in ``clean`` reliably
#: means "the caller asked for this". These four can't make that promise:
#: they land in ``clean`` on *every* call to that verb regardless of
#: caller intent, including calls to kinds the kwarg has no meaning for
#: (e.g. every non-draft ``edit()`` call carries ``mode='find-replace'``
#: whether or not the caller ever mentioned ``mode=``). The caller-kwarg
#: strictness gate (gr334695, :func:`_handler_accepted_kwargs`) would
#: otherwise reject the (overwhelmingly common) case of a handler that
#: legitimately doesn't use one of these — so they're exempted from that
#: gate entirely rather than requiring every handler to declare them just
#: to stay silent. A handler that *does* care about one of these already
#: declares it explicitly and is unaffected either way.
#: A8: tolerance is per verb — only the wrapper's non-``None`` defaults
#: (``edit(mode=, verdict=)``, ``link(mode=)``, ``search(page=)``) land in
#: ``clean`` unprompted. Anywhere else a ``mode``/``verdict``/``page``/
#: ``page_size`` in ``clean`` was typed by the caller, and a handler that
#: does not read it now refuses instead of silently dropping it.
_WRAPPER_DEFAULTED_KWARGS: dict[str, frozenset[str]] = {
    "edit": frozenset({"mode", "verdict"}),
    "link": frozenset({"mode"}),
    "search": frozenset({"page"}),
}
_DROPPABLE_TOP_LEVEL_KWARGS = frozenset({"mode", "verdict", "page", "page_size"})


def _nearest_swapped(
    keys: dict[str, Any], unknown: list[str], accepted: Iterable[str]
) -> dict[str, Any] | None:
    """``keys`` with each ``unknown`` name swapped for its nearest
    accepted spelling — the corrected call's argument dict (gr613469).

    ``None`` unless *every* unknown name has a difflib near-match in
    ``accepted`` — a partial swap would leave the unmatched invalid
    key in the suggested retry, so it still would not run (mcp-authoring
    rule 2; review td680653). A typo'd key whose nearest spelling is
    already present is dropped rather than shadowing the correctly
    spelt value.
    """
    swaps = {k: nearest_option(k, accepted) for k in unknown}
    if not all(swaps.values()):
        return None
    out: dict[str, Any] = {}
    for k, v in keys.items():
        tgt = swaps.get(k)
        if tgt is not None:
            if tgt not in keys:
                out[tgt] = v
        else:
            out[k] = v
    return out


#: ``search``'s one-release legacy paging spellings (gr530420). The verb
#: wrapper reads ``k``/``limit`` as ``page_size`` aliases and no-ops
#: ``offset=0`` (an item count into a paging model that no longer
#: exists — ``offset>0`` refuses). Nested inside ``args=`` all three
#: name no kind arg, so the extras gate refuses and points at the
#: working call.
_SEARCH_PAGING_ALIASES: dict[str, str] = {
    "k": "page_size",
    "limit": "page_size",
}
_SEARCH_PAGING_SPELLINGS: frozenset[str] = frozenset(_SEARCH_PAGING_ALIASES) | {
    "offset"
}

#: Verb-level ``search`` knobs hoisted onto every kind's top level and
#: out of ``args=`` (gr568808): a kind whose handler can't apply one
#: refuses ``not on <kind> yet`` at the top-level kwargs gate, not with
#: the generic kwargs report. ``batch`` never reaches that gate — the
#: labelled-memory-batch route consumes it first and owns its own
#: ``not on <kind> yet`` refusal.
_SEARCH_VERB_LEVEL_PARAMS: frozenset[str] = frozenset({"queries", "answers"})


def _search_paging_alias_next(alias: str, value: Any) -> str:
    """``next=`` for a legacy paging spelling nested in ``args=``.

    ``k``/``limit`` map 1:1 onto ``page_size``; ``offset`` counted items
    under the removed paging model, so its working call is the bounded
    top-N one — same refusal shape as a top-level ``offset>0``
    (``tools/core.py::search``).
    """
    if alias in _SEARCH_PAGING_ALIASES:
        canon = _SEARCH_PAGING_ALIASES[alias]
        return (
            f"'{alias}' is a search-level spelling of '{canon}' — pass "
            f"{canon}={value!r} top-level, not inside args="
        )
    return (
        "'offset' counted items in the removed paging model — search "
        "returns a bounded top-N set: page_size= sizes it (max 100), "
        "refine q= for more; pass it top-level, not inside args="
    )


def _edit_status_tag_next(
    kind: str, args: dict[str, Any], extras: dict[str, Any]
) -> str:
    """``next=`` for a ``status`` key passed to ``edit(kind='todo')``.

    Todo status is a ``STATUS:`` tag
    (:data:`precis.store.types._KIND_STATUS_VALUES`), so the working
    call is ``tag(add=…)``, not an edit kwarg — name it with the
    caller's own id and value (gr813838: the bare keys refusal listed
    edit kwargs and skill pointers, never the door, and cost a skill
    search to recover). Todo-only: quest's lifecycle edges and
    finding's worker-owned ``established`` are guarded inside their own
    ``tag()`` handlers, so a generic hint there would name calls that
    refuse. The call is written by ``render_verb``, so an apostrophe
    value (``won't-do``) stays a parseable JSON string.
    """
    value = extras.get("status")
    if not isinstance(value, str) or value not in _KIND_STATUS_VALUES.get(
        kind, frozenset()
    ):
        # A value todo's tag handler would refuse: name the door,
        # not a call that fails the same way.
        return (
            f"status on {kind} is a STATUS: tag — change it with "
            f"{render_verb('tag', kind, add=['STATUS:<value>'])}"
        )
    rid = args.get("id")
    call = render_verb(
        "tag",
        kind,
        id=rid if isinstance(rid, (str, int)) else "N",
        add=[f"STATUS:{value}"],
    )
    return f"to change status: {call}"


#: ``tools/core.py::edit``'s own non-``None`` default for ``mode=``
#: (``"find-replace"``, the file-kind idiom) — the specific value
#: behind the comment above: every MCP ``edit()`` call carries this in
#: ``clean`` whether or not the caller ever mentioned ``mode=``, so it
#: can never be read as "the caller asked for find-replace" versus
#: "the caller didn't think about mode= at all". :meth:`DispatchMixin.
#: _validate_mode` (gr343755) exempts exactly this value from its
#: ``KindSpec.edit_modes`` membership check for that reason — a kind
#: whose only accepted mode is something else entirely (``todo``/
#: ``quest``/``memory``: ``edit_modes=('replace',)``) still has a
#: mode-agnostic edit path (e.g. todo's meta-only ``llm_tier`` park,
#: gr439934) that must not be rejected just because the wrapper always
#: fills this slot in. ``put``'s wrapper default is ``None`` (see
#: ``tools/core.py::put``), so no equivalent exemption is needed there
#: — an omitted ``mode=`` truly arrives as ``None``, which the gate
#: already treats as "not supplied".
_EDIT_MODE_WRAPPER_DEFAULT = "find-replace"

#: Sentinel key used by `precis.server` to forward the MCP tool's
#: ``args={...}`` payload through to the dispatcher without colliding
#: with the explicit positional kwargs. The dispatcher pops it before
#: calling the handler method and validates the keys against the
#: method's accepted-kwargs whitelist.
_EXTRAS_KEY = "__extras__"

# Each row must reach a reader that uses the caller's bound. Keep the view
# names explicit so new routes do not inherit max_bytes from a signature.
_MAX_BYTES_VIEWS: dict[str, tuple[str | None, ...]] = {
    "memory": ("body", "smells", "links", "index"),
    "gripe": ("body", "full"),
    "job": ("full", "result", "transcript", "run-files", "geometry"),
    "md": (None, "outline", "source"),
    "part": (None, "brief", "categories", "facts", "footprint", "pinmap"),
    "skill": (None, "full", "toc", "rulings"),
    "websearch": (None, "body"),
    "perplexity-reasoning": (None, "body"),
    "perplexity-research": (None, "body"),
}
_MAX_BYTES_ANSWER_KINDS = {"websearch", "perplexity-reasoning", "perplexity-research"}
#: Recall stamps remembered in-process (kind, id) -> monotonic time: a ref read
#: again inside the hour skips the database entirely. Bounded LRU; the SQL
#: throttle in ``Store.touch_recalled_for`` stays the cross-process guard.
_RECALL_TTL_S = 3600.0
_RECALL_CACHE_MAX = 10_000

#: Address sigils that self-identify a kind, so ``get(id='¶handle')``
#: works without ``kind=`` (the draft skill documents exactly that).
#: Value is ``(kind, keep_sigil)``: ``¶`` stays in ``id=`` because the
#: draft handler matches on a leading ``¶``; ``§`` is stripped to the
#: bare ``slug~n`` the paper handler resolves. Distinct from the
#: ``kind:slug`` colon prefix (also self-identifying) handled alongside.
_SIGIL_KIND: dict[str, tuple[str, bool]] = {
    "¶": ("draft", True),
    "§": ("paper", False),
}

#: A draft chunk handle ``dc<chunk_id>`` and any trailing relative operator;
#: group 1 is the bare ``<chunk_id>`` (existence probe), group 2 the operator.
_DRAFT_DC_RE = re.compile(r"^dc(\d+)(.*)$")
#: Same shape for plan chunk handles ``pe<id>`` — plans have their own
#: handle grammar (``pe<N>`` + relative ops), never ``slug~ord``.
_PLAN_PE_RE = re.compile(r"^pe(\d+)(.*)$")

#: Bare-DOI grammar (``10.1021/ja01019a011``) — a kindless
#: ``get(id='10.…')`` self-identifies as kind='paper' (gr676949). The
#: full DOI stays on ``id=``: suffixes contain ``/``, so the id is never
#: split for this shape. Same grammar as
#: ``precis.ingest.provenance``/``semanticscholar``.
_BARE_DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")

#: Matches the ``[error:ClassName]`` prefix :meth:`ErrorMixin.render_error`
#: always emits — the tool-call ledger (:mod:`precis.tool_ledger`) reads the
#: error class name back out of the already-rendered body instead of
#: threading the exception object through, so logging it costs one regex
#: match rather than a second code path.
_ERROR_TYPE_RE = re.compile(r"^\[error:(\w+)\]")

#: Kwargs that carry an id/handle-shaped address — the slots a pasted
#: list row pollutes. ``id`` (scalar or batch list) is gated by the
#: call's ``kind=``; the link endpoints and the ``like`` seed are always
#: ``kind:id``/handle-shaped, so they clean under any kind.
_ID_JUNK_ID_KEYS = ("id",)
_ID_JUNK_TARGET_KEYS = ("target", "link", "unlink", "like")
#: Tombstone-door targets arrive inside ``args=`` (``merge_into`` /
#: ``redirect_to``) alongside any of the above.
_ID_JUNK_EXTRAS_KEYS = (
    _ID_JUNK_ID_KEYS
    + _ID_JUNK_TARGET_KEYS
    + (
        "merge_into",
        "redirect_to",
    )
)


def _wants_retired_view(args: dict[str, Any]) -> bool:
    """True when the caller opted into the tombstone read (gr548660).

    Both spellings count — ``view='retired'`` and
    ``args={'retired': True}`` — because handle routing happens before
    the extras are flattened into handler kwargs.
    """
    if str(args.get("view") or "").strip() == "retired":
        return True
    extras = args.get(_EXTRAS_KEY)
    return isinstance(extras, dict) and bool(extras.get("retired"))


#: Kinds whose ``id=`` legitimately contains whitespace — a URL, file
#: path, free-text query or expression — where a pasted tail could be
#: real content. For these kinds ``id=`` is never trimmed.
_ID_JUNK_KEEP_KINDS = frozenset(
    {
        # stateless compute / lookups — expression or query ids
        "calc",
        "math",
        "time",
        "provenance",
        "random",
        "handle",
        # providers — URL or free-text query ids
        "web",
        "websearch",
        "perplexity-reasoning",
        "perplexity-research",
        "semanticscholar",
        "wikipedia",
        "youtube",
        "chem",
        "email",
        # file/path kinds — paths carry spaces
        "markdown",
        "md",
        "plaintext",
        "tex",
        "python",
        # word-shaped slug ids
        "skill",
        "folder",
    }
)

#: ``<2-char code><digits>`` universal-handle head — the row portion a
#: pasted size/title tail can follow. The code must be a real handle
#: code (``handle_registry.kind_for_code``); a trailing ``~selector``,
#: ``/view`` or relative operator stays part of the head.
_ID_HANDLE_HEAD = re.compile(r"^([a-zA-Z]{2})(\d+)(.*)$")

#: A pasted size cell — ``5k``, ``5kB``, ``8kB``, ``512B``, ``1.2MB``.
_ID_SIZE = re.compile(r"\d+(?:\.\d+)?\s*(?:[kKmMgG][bB]?|[bB])")
#: The same wrapped — ``(5k)`` / ``(5kB)`` / ``[3kB]`` — plus a bare
#: parenthesised count ``(12)``.
_ID_SIZE_WRAPPED = re.compile(r"[(\[]\s*\d+(?:\.\d+)?\s*[kKmMgG]?[bB]?\s*[)\]]")

#: Punctuation pasted with the handle — a trailing ``,``, ``.`` or
#: closing quote is never part of an id.
_ID_PUNCT_TAIL = ".,'\"`"


def _kind_has_handle_code(kind: str) -> bool:
    """Whether ``kind`` has a universal-handle record code — the
    refs-backed kinds whose bare digits are real ref ids."""
    try:
        handle_registry.code_for_kind(kind)
    except KeyError:
        return False
    return True


#: Per-(kind, verb) recovery hints for "kind does not support verb" — a
#: generic "try get(kind=…)" is a dead-end when the right move is a
#: *different shape entirely*. Drafts are the case that bites: an agent
#: reaches for the universal ``link``/``tag`` verbs, but a draft's
#: cross-references live in prose (the autolinker backlinks them), and it
#: has no whole-ref tag axis. Teach the real move inline.
_VERB_REDIRECTS: dict[tuple[str, str], str] = {
    # ("draft", "link") moved into DraftHandler.link itself — the verb
    # now exists for folder placement, so the prose-ref
    # teaching rides on its BadInput for every other relation.
    ("draft", "tag"): (
        "drafts have no whole-ref tag axis; tag the owning project todo "
        "instead, or use a glossary term / inline markup inside the prose."
    ),
    # gr338669: an agent generalizing from todo's supports_edit reaches
    # for edit(kind='gripe', ...) and gets a bare "does not support"
    # with no idiom to fall back to. Gripe (like every numeric-ref kind,
    # see KindSpec.supports_edit) has no region-edit verb by design —
    # its only text mutation is the put-with-id append-comment idiom
    # (GripeHandler.put), so name that directly rather than a generic
    # "try get(kind=...)".
    ("gripe", "edit"): (
        'gripe has no create {"path": "gripe/edit"}; append a comment with create {"path": "gripe/put", "id": "<N>", "text": "..."}'
    ),
}

#: Kinds that USED to exist, mapped to where their work moved. An agent
#: (or a stale prompt, or an old note) reaching for a retired kind gets
#: ``NotFound: unknown kind`` plus a generic "pick from the options" —
#: true, but it doesn't say that the capability still exists under a
#: different name. Registered here, the unknown-kind error leads with the
#: successor so the retry is one call away rather than a re-discovery.
#: Deliberately a small hand-curated map, not an alias that still
#: dispatches: the kind is *gone* (no handler, no tables), and silently
#: rerouting ``put(kind='nm', …)`` into another kind's op vocabulary
#: would write something the caller didn't ask for.
_RETIRED_KINDS: dict[str, str] = {
    # nm→se merge (docs/backlog/nm-se-merge.md): the nanomachine kind is
    # se's `atomic` manufacturing mode now — same six-level block tree,
    # same generators/bindings/views, one kind.
    "nm": (
        "kind 'nm' was merged into 'se' as its ATOMIC mode "
        "(docs/backlog/nm-se-merge.md): use the se kind (`se/<verb>`) — set_mode "
        "mode='atomic', bind_structure/generate, view='mechanics'/"
        '\'literature\'. get {"path": "skill/get", "id": "precis-se-help"}'
    ),
}


#: Verbs whose handler may change a ref or link, so the call runs inside a
#: :func:`~precis.store.revision_context.revision_context`.
_WRITE_VERBS = frozenset({"put", "edit", "delete", "tag", "link"})


def request_actor() -> str:
    """Resolve the same request attribution for legacy and Content writes."""
    outer = current_revision_context()
    if outer is not None and outer.actor is not None:
        return outer.actor
    return current_background_actor() or process_actor() or "agent"


def _write_context(
    verb: str,
    kind: str,
    reason: str | None,
    *,
    trust: dict[str, Any] | None = None,
    store: Store | None = None,
    claim: dict[str, str] | None = None,
) -> contextlib.AbstractContextManager[object]:
    """The revision context a write verb runs in (local-mesh-upkeep §2b).

    Reason: the caller's ``reason=``, else an enclosing context's, else
    the call's own path, ``render_verb(verb, kind)``. Actor: an enclosing
    context's (a worker calling the runtime), else the background actor,
    else the process actor (a stdio server run for one speaker,
    :mod:`precis.acting_user`), else ``agent``. ``trust`` is the producer part
    (:func:`precis.runtime.trust_verb.producer_kwargs`, migration 0214).
    Writer: an enclosing context's, else the stamp for this call
    (:func:`precis.filing_origin.writer_stamp`, migration 0279), which
    ``claim`` (the caller's ``args={'writer': ...}``) adds to.
    """
    if verb not in _WRITE_VERBS:
        return contextlib.nullcontext()
    outer = current_revision_context()
    if reason is None and (outer is None or outer.reason is None):
        reason = render_verb(verb, kind)
    actor = None
    if outer is None or outer.actor is None:
        actor = request_actor()
    writer = None
    if store is not None and (outer is None or not outer.writer):
        who = actor or (outer.actor if outer is not None else None)
        human_ingress = outer is not None and outer.trust_origin == "human"
        writer = writer_stamp(
            store.pool,
            actor=who,
            payload=claim,
            direct_human=who if human_ingress else None,
        )
    return revision_context(reason, actor=actor, writer=writer, **(trust or {}))


def _explicit_param_names(func: Any) -> frozenset[str]:
    """Keyword-accessible, non-catch-all parameter names of ``func``.

    Excludes ``self`` and any ``**kwargs`` catch-all. Shared by
    :func:`_forwards_catchall` and :func:`_handler_accepted_kwargs`.
    """
    sig = inspect.signature(func)
    return frozenset(
        name
        for name, p in sig.parameters.items()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
        and name != "self"
    )


def _catchall_param_name(func: Any) -> str | None:
    """The ``**name`` catch-all parameter of ``func``, or ``None``."""
    sig = inspect.signature(func)
    for name, p in sig.parameters.items():
        if p.kind is inspect.Parameter.VAR_KEYWORD:
            return name
    return None


def _forwards_catchall(func: Any, catchall_name: str) -> bool:
    """True if ``func``'s own body forwards its ``**catchall_name``
    catch-all on to another call (the cooperative-inheritance
    ``return super().<verb>(..., **_kw)`` idiom used throughout
    :mod:`precis.handlers`).

    Static (AST) check on ``func``'s source — run once per function and
    memoized by :func:`_handler_accepted_kwargs`, never per call. This is
    the signal that tells a pass-through override (declare a few
    kind-specific kwargs, forward the rest to a shared base
    implementation — genuine case (b) in the gr334695 sweep) apart from a
    terminal implementation whose ``**catchall_name`` is a dead end (case
    (a): exactly where an unrecognized caller kwarg would previously be
    silently dropped instead of erroring). Any failure to introspect the
    source (dynamically built function, C extension, etc.) is treated as
    "does not forward" — the conservative direction, since it only
    stops the accepted-kwargs union early rather than accepting a kwarg
    nothing can prove is actually consumed.
    """
    try:
        src = inspect.getsource(func)
    except (OSError, TypeError):
        return False
    try:
        tree = ast.parse(textwrap.dedent(src))
    except SyntaxError:  # pragma: no cover — defensive
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if (
                    kw.arg is None
                    and isinstance(kw.value, ast.Name)
                    and kw.value.id == catchall_name
                ):
                    return True
    return False


def _eye_extent(args: dict[str, Any]) -> tuple[str | None, str | None]:
    """The ladder rung a ``get`` asks for, plus its alias reading.

    ``extent=`` is the one argument (popped here, top-level or inside
    ``args=``, so the kwargs gate never sees it); a ladder label in
    ``view=`` means the same — the deprecated spelling the ladder
    shipped on first (gr568808): it still routes, and the returned
    reading is announced on the ``interpreted:`` line for a release.
    Both given and disagreeing is a ``BadInput`` — the rung is one
    argument, not two.
    """
    from precis.handlers._eye import is_eye_view

    extent = args.pop("extent", None)
    extras = args.get(_EXTRAS_KEY)
    if extent is None and isinstance(extras, dict):
        extent = extras.pop("extent", None)
    view = args.get("view")
    reading = (
        f"'view={view!r}' read as 'extent={view!r}' — the deprecated "
        "alias; 'extent=' is canonical"
        if view is not None and is_eye_view(str(view))
        else None
    )
    if extent is not None:
        extent = str(extent).strip()
        if view is not None and str(view) != extent:
            raise BadInput(
                f"extent={extent!r} and view={view!r} both given; the rung is one argument",
                next=f"{render_verb('get', '<kind>', id='<id>', extent=extent)}",
            )
        return extent, reading
    return (str(view), reading) if reading is not None else (None, None)


def _has_usable_leg(value: Any) -> bool:
    """Whether a ``queries=``/``answers=`` value carries at least one leg
    the fused search could run — a non-blank string that is not the
    ``'*'`` match-all spelling (gr538071). Empty lists, all-blank lists
    and all-``'*'`` lists carry nothing; a bare non-blank string counts
    as one leg (the handlers accept the scalar spelling)."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip()) and value.strip() != "*"
    try:
        return any(
            isinstance(s, str) and bool(s.strip()) and s.strip() != "*" for s in value
        )
    except TypeError:
        return bool(value)


def _asks_for_eye(args: dict[str, Any]) -> bool:
    """Whether ``args`` is a ``get`` for the eye ladder — the read-only
    twin of :func:`_eye_extent`, for the id-inference pass that runs
    before ``_invoke_handler`` pops ``extent=``."""
    from precis.handlers._eye import is_eye_view

    extras = args.get(_EXTRAS_KEY)
    if args.get("extent") is not None or (
        isinstance(extras, dict) and extras.get("extent") is not None
    ):
        return True
    view = args.get("view")
    return view is not None and is_eye_view(str(view))


def _whole_answer_address(kind: str, ident: Any, q: Any, view: Any) -> bool:
    if ident is None:
        return view is None and isinstance(q, str) and bool(q.strip())
    if q is not None:
        return False
    if isinstance(ident, str):
        address = ident.strip().removeprefix(f"{kind}:").strip()
        if not address or address.startswith("/") or "~" in address:
            return False
        handle = handle_registry.parse(handle_registry.normalize(address))
        return (handle is None or handle[:2] == (kind, False)) and (
            handle_registry.parse_relative(address) is None
        )
    return isinstance(ident, int) and not isinstance(ident, bool)


def _check_get_max_bytes(args: dict[str, Any]) -> dict[str, Any]:
    """Admit the dial before get can route around the bounded renderers."""
    raw_extras = args.get(_EXTRAS_KEY)
    extras = raw_extras if isinstance(raw_extras, dict) else {}
    if args.get("max_bytes") is None and extras.get("max_bytes") is None:
        return args

    kind, ident, view, q = (args.get(key) for key in ("kind", "id", "view", "q"))
    views = _MAX_BYTES_VIEWS.get(kind, ()) if isinstance(kind, str) else ()
    # These options can switch a read to a different route. Nested id/view/q
    # are reserved by the tool wrapper and must not alter in-process calls.
    rerouted = (
        _asks_for_eye(args)
        or any(extras.get(key) is not None for key in ("id", "view", "q", "reason"))
        or args.get("reason") is not None
        or bool(extras.get("retired"))
        or any(_flag_truthy(p.get("full")) for p in (args, extras))
    )
    if view in views and not rerouted:
        if kind in _MAX_BYTES_ANSWER_KINDS:
            if _whole_answer_address(kind, ident, q, view):
                return args
        elif q is None:
            if kind == "memory" and isinstance(ident, str):
                from precis.utils.id_list import bracketed_id_list

                ident = bracketed_id_list(ident)
            if (
                isinstance(ident, list)
                and ident
                and (
                    kind not in ("memory", "gripe", "job")
                    or all(
                        not isinstance(item, str) or "~" not in item for item in ident
                    )
                )
            ):
                return {**args, "id": ident}

    batches = "; ".join(
        f"{name} ({', '.join('default' if v is None else v for v in allowed)})"
        for name, allowed in _MAX_BYTES_VIEWS.items()
        if name not in _MAX_BYTES_ANSWER_KINDS
    )
    raise BadInput(
        '"max_bytes": "<N>" applies to explicit ID lists without q, reason '
        f"or extent for {batches}, and whole answers (default or body) for "
        "websearch, perplexity-reasoning and perplexity-research",
        next='drop max_bytes, or use get {"path": "memory/get", "id": ["me1", "me2"], "view": "body", "max_bytes": 65536}',
    )


#: ``_get_takes_id_list`` per handler class (class shape is process-stable).
_TAKES_ID_LIST: dict[type, bool] = {}


def _get_takes_id_list(cls: type[Any]) -> bool:
    """Whether ``cls.get`` declares a list in its ``id`` annotation — the
    handler owns its batch read (``get(id=[...])``)."""
    found = _TAKES_ID_LIST.get(cls)
    if found is None:
        try:
            param = inspect.signature(cls.get).parameters.get("id")
        except (TypeError, ValueError, AttributeError):
            param = None
        found = param is not None and "list[" in str(param.annotation)
        _TAKES_ID_LIST[cls] = found
    return found


@functools.cache
def _handler_accepted_kwargs(cls: type[Any], verb: str) -> frozenset[str]:
    """Every kwarg ``cls().<verb>(...)`` can actually consume (gr334695).

    Walks ``cls.__mro__`` starting at the most-derived class that defines
    ``verb`` in its own ``__dict__``, unioning in its explicit parameter
    names. If that override's ``**kwargs`` catch-all statically forwards
    (:func:`_forwards_catchall`), the walk continues to the next class up
    the MRO that also defines ``verb``, unioning its params in too —
    repeating until an override doesn't forward (a genuine dead end) or
    the MRO is exhausted. A class whose ``verb`` has no catch-all at all
    is inherently a dead end: Python itself rejects any extra kwarg
    there, so there is nothing further to union in.

    This is the MRO-aware generalization of the naive "just read the
    resolved method's own signature" check — necessary because
    :mod:`precis.handlers` is built on cooperative multiple inheritance
    (a subclass declares its own kwargs and forwards the rest to a
    shared base like ``NumericRefHandler``/``CacheBackedHandler`` for
    some verbs, while fully owning — and never forwarding — others). A
    plain per-method check would either reject legitimate forwarded
    kwargs (false positive, breaking real calls) or blindly union every
    ancestor regardless of whether the resolved override actually calls
    it (false negative, reintroducing the exact silent-swallow bug this
    exists to catch).

    Cached per ``(cls, verb)`` — class shape is fixed for the process
    lifetime, and this walks source/AST, too expensive to repeat on the
    hot dispatch path per call.
    """
    accepted: set[str] = set()
    for klass in cls.__mro__:
        raw = klass.__dict__.get(verb)
        if raw is None:
            continue
        func = inspect.unwrap(raw)
        accepted |= _explicit_param_names(func)
        catchall = _catchall_param_name(func)
        if catchall is None or not _forwards_catchall(func, catchall):
            break
    return frozenset(accepted)


def _link_applies_reason(cls: type[Any], clean: dict[str, Any]) -> bool:
    """Whether ``link(reason=…)`` can land on ``cls`` for the call shape
    in ``clean`` (gr753970).

    The strictness gate's ``reason=`` hint must name only kinds whose
    link really takes it, and signature membership alone over-promises:
    the shared ``NumericRefHandler.link`` base declares ``reason`` but
    refuses it at runtime unless the kind sets ``link_meta`` (gripe,
    quest). The walk mirrors :func:`_handler_accepted_kwargs`'s, tracking
    *which* class in the forwarding chain declares ``reason``: an
    override that consumes it itself (memory/todo/finding/paper/taxon/
    checklist, via :func:`precis.utils.link_tag_ops.merge_link_reason`)
    takes it on any kind — paper's also covers the cfp and datasheet
    subclasses, which don't override ``link``; the base takes it only
    under ``link_meta``.

    Three call-shape gates refuse ``reason=`` on *every* kind, so the
    hint stays silent there: ``rel='parent'`` (a virtual placement edge
    with no stored meta to carry a reason), ``mode='remove'``
    (``merge_link_reason`` is add-only) and a fan-in ``id`` (edge meta
    is single-id only; a comma-joined string is not a real fan-in
    spelling, but skipping the hint for it is harmless).
    """
    from precis.handlers._numeric_ref import NumericRefHandler
    from precis.handlers._placement import RESERVED_PARENT_REL

    if clean.get("rel") == RESERVED_PARENT_REL:
        return False
    if clean.get("mode") == "remove":
        return False
    id_arg = clean.get("id")
    if isinstance(id_arg, list) or (isinstance(id_arg, str) and "," in id_arg):
        return False
    for klass in cls.__mro__:
        raw = klass.__dict__.get("link")
        if raw is None:
            continue
        func = inspect.unwrap(raw)
        if "reason" in _explicit_param_names(func):
            if klass is NumericRefHandler:
                return bool(getattr(cls, "link_meta", False))
            return True
        catchall = _catchall_param_name(func)
        if catchall is None or not _forwards_catchall(func, catchall):
            break
    return False


#: The two spellings of the one prose slot a put/edit takes. The verbs
#: declare both at the top level (``body=`` because finding's write shape
#: made it canonical, ``text=`` because every numeric-ref/file kind uses
#: it), so callers generalise the wrong spelling across kinds — the
#: gr484230 near-miss: ``put(kind='gripe', body=…)`` learned from
#: ``put(kind='finding', body=…)``.
_PROSE_FIELD_SPELLINGS: tuple[str, str] = ("text", "body")


def _alias_prose_field(
    cls: type[Handler], verb: str, kind: str, clean: dict[str, Any]
) -> None:
    """Rewrite the other prose spelling onto the one a handler declares.

    When ``cls.<verb>`` accepts exactly one of :data:`_PROSE_FIELD_SPELLINGS`,
    a supplied other spelling is the same slot misnamed — alias it. A
    handler declaring both keeps them distinct (todo put: ``text=`` the
    title, ``body=`` the details; finding put runs its own text→body
    alias), and both spellings supplied to a single-spelling handler is
    a BadInput: two prose values can't collapse into one slot silently —
    except when creating a memory, where the pair reads as ``text=`` the
    title and ``body=`` the prose. Updates and other kinds keep the
    collision error so no supplied prose is silently discarded.
    """
    accepted = _handler_accepted_kwargs(cls, verb)
    declared = [s for s in _PROSE_FIELD_SPELLINGS if s in accepted]
    if len(declared) != 1:
        return
    canon = declared[0]
    alias = "body" if canon == "text" else "text"
    if alias not in clean:
        return
    if canon in clean:
        if (
            kind == "memory"
            and verb == "put"
            and clean.get("id") is None
            and canon == "text"
            and "title" in accepted
            and clean.get("title") is None
            and isinstance(clean[canon], str)
        ):
            # Memory creation alone reads the todo-style pair as a short
            # title plus prose (gr702039); existing refs keep both protected.
            clean["title"] = clean.pop("text")
            clean["text"] = clean.pop("body")
            return
        raise BadInput(
            f"{render_verb(verb, kind)}: {canon}= and {alias}= are the same "
            "prose field on this kind — pass one, not both",
            next=render_verb(verb, kind, **{canon: "..."}),
        )
    clean[canon] = clean.pop(alias)


def _alias_parent_id(
    accepted: set[str] | frozenset[str],
    verb: str,
    kind: str,
    kw: dict[str, Any],
    top: dict[str, Any] | None = None,
) -> None:
    """Rewrite the ``parent`` near-miss onto the declared ``parent_id``.

    ``parent`` is the name of the rel that parents a todo
    (``link(kind='todo', rel='parent')``), so callers generalise that
    spelling into the create call — gr581237: three sessions rejected on
    ``args={'parent': N}`` before real work. ``parent_id`` is the
    parenting kwarg on every kind that takes one (todo / job / finding
    ``put``), so the near-miss has exactly one reading and aliases — the
    :func:`_alias_prose_field` contract, applied at the kwargs gates
    because no verb advertises ``parent`` as a name of its own.

    ``kw`` is the dict the gate is about to check (``extras`` at the
    ``args=`` gate, ``clean`` at the top-level gate); ``top`` carries
    the already-promoted top-level kwargs for the collision check. Both
    spellings at once stay refused: two values can't collapse into one
    slot silently.
    """
    if "parent" not in kw or "parent" in accepted or "parent_id" not in accepted:
        return
    if "parent_id" in kw or (top is not None and top.get("parent_id") is not None):
        raise BadInput(
            f"{render_verb(verb, kind)}: parent and parent_id name the same "
            "slot on this kind — pass one, not both",
            next=render_verb(verb, kind, args={"parent_id": "<N>"}),
        )
    kw["parent_id"] = kw.pop("parent")


def _opens_with_title(text: str, title: str) -> bool:
    """``text`` opens with ``title`` as a complete first-line token.

    The char after the match must end the string or be a non-word
    char; a prefix that runs on into word characters names a
    different title (``'cat'`` inside ``'catalog'`` — td651769
    review), so the kwarg is not redundant.
    """
    if not text.startswith(title):
        return False
    rest = text[len(title) :]
    return not rest or (not rest[0].isalnum() and rest[0] != "_")


def _fold_title_kwarg(
    handler: Handler,
    verb: str,
    accepted: set[str] | frozenset[str],
    kw: dict[str, Any],
    top: dict[str, Any] | None = None,
) -> None:
    """Fold the ``title`` near-miss onto ``text``'s first line (gr635829).

    ``title=`` is a put/edit core param the slim schema advertises on
    every kind, so callers generalise it onto kinds whose title IS the
    first line of ``text=`` (todo, taxon, concept, …) — the prod ledger
    showed ``put(kind='taxon', title=…, text=…)`` refused 5× in one
    session, retried verbatim under the "title is the first line of
    text=" hint. On a kind whose handler declares ``text`` but not
    ``title`` the kwarg has exactly one reading: ``title`` alone becomes
    the whole ``text``; a ``text`` that already opens with the complete
    title — next char a boundary, not more of the same word — makes the
    kwarg redundant: it drops and the caller's text stands verbatim.
    A bare string prefix is not an opening title (``title='cat'`` inside
    ``text='catalog — …'`` is a different title, td651769 review), so it
    prepends like any non-match — both values land, nothing collapses
    into one slot silently. A
    handler that declares ``title`` itself (memory, gripe, finding, …)
    or tolerates extra kwargs keeps it untouched — except a
    :attr:`~precis.protocol.Handler.title_is_first_line` kind (taxon),
    whose declared ``title`` still names the first line of ``text=``:
    there a ``title`` + ``text`` pair folds the same way (its only
    reading is the ambiguity the fold resolves), while a ``title``
    riding without ``text`` stays the handler's to compose.

    On ``edit`` the wrapper's default ``mode='find-replace'`` would
    misroute a folded retitle (todo's title is replace-only) — it can
    never be read as caller intent
    (:data:`_EDIT_MODE_WRAPPER_DEFAULT`), so where the kind declares a
    ``'replace'`` edit mode and no ``find=`` rides along, the fold
    lands there. A supplied ``find=`` keeps the mode: the folded text
    is the replacement.

    ``kw`` is the dict the gate is about to check (``extras`` at the
    ``args=`` gate, ``clean`` at the top-level gate); ``top`` carries
    the already-promoted top-level kwargs the title merges into when
    ``kw`` holds no ``text`` of its own (the :func:`_alias_parent_id`
    contract).
    """
    method = getattr(handler, verb, None)
    declared = "title" in accepted
    if (
        getattr(method, TOLERATES_EXTRA_KWARGS_ATTR, False)
        or "title" not in kw
        or "text" not in accepted
        or (declared and not getattr(handler, "title_is_first_line", False))
    ):
        return
    raw = kw.pop("title")
    title = str(raw).strip()
    if not title:
        if declared:
            kw["title"] = raw  # a declared title stays the handler's to judge
        return
    target = kw
    if "text" not in kw and top is not None and top.get("text") is not None:
        target = top
    text = target.get("text")
    if text is not None and not isinstance(text, str):
        kw["title"] = raw  # can't take a first line — the gate refuses
        return
    if text is None or not text.strip():
        if declared:
            # The kind's title= is the handler's own first-line slot
            # (taxon composes title= + body= itself): with no text= to
            # disambiguate against, the kwarg stays the handler's.
            kw["title"] = raw
        else:
            target["text"] = title
    elif not _opens_with_title(text.lstrip(), title):
        target["text"] = f"{title}\n{text}"
    if verb == "edit" and "replace" in (handler.spec.edit_modes or ()):
        holder = kw if kw.get("mode") is not None else top
        find = (
            kw.get("find")
            if kw.get("find") is not None
            else (top.get("find") if top is not None else None)
        )
        if (
            holder is not None
            and holder.get("mode") == _EDIT_MODE_WRAPPER_DEFAULT
            and find is None
        ):
            holder["mode"] = "replace"


def _fold_get_full_flag(
    cls: type[Handler],
    method: Any,
    kind: str,
    args: dict[str, Any],
    extras: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fold a caller's ``full=`` flag onto ``view='full'`` (gr593337).

    ``full`` is get's verb-declared skill knob (``tools/core.py::get`` —
    it forces a full re-serve past ``have=<rev>``); no other kind's get
    declares it, but callers generalise the spelling anyway — the prod
    ledger showed ``get(kind='todo', id=…, full=true)`` refused 8× in
    one session. On a kind whose ``get`` doesn't declare it the flag
    has exactly one reading — "the complete read" — which is what
    ``view='full'`` already spells family-wide (todo/gripe/memory/job
    fold it to the complete card; a kind that doesn't know the view
    refuses with its own vocabulary). Normalise before the kwargs
    gates, like ``args={'retired': True}`` above: both the verb-level
    top-level kwarg and the ``args={'full': …}`` near-miss.

    A handler that declares ``full`` itself (skill) or tolerates extra
    kwargs (random) keeps it untouched; ``full=false`` asserts nothing
    and drops. ``full=true`` against an explicit ``view=`` other than
    'full' refuses — two readings can't collapse silently.

    Either way the flag is the deprecated spelling of the one size dial
    (gr568808): the returned reading rides the ``interpreted:`` line
    for a release, then ``full=`` goes.
    """
    if getattr(
        method, TOLERATES_EXTRA_KWARGS_ATTR, False
    ) or "full" in _handler_accepted_kwargs(cls, "get"):
        flag = args.get("full")
        if flag is None and isinstance(extras, dict):
            flag = extras.get("full")
        return extras, (
            "'full' is the deprecated spelling — 'extent=' is the one "
            "size dial (the complete read is extent='verbatim')"
            if _flag_truthy(flag)
            else None
        )
    flag = args.pop("full", None)
    if isinstance(extras, dict) and "full" in extras:
        extras = dict(extras)
        nested = extras.pop("full")
        if (
            flag is not None
            and nested is not None
            and _flag_truthy(flag) != _flag_truthy(nested)
        ):
            raise BadInput(
                f'full={flag!r} and "full": {json.dumps(nested, ensure_ascii=False, default=str)} disagree — '
                "the complete-read flag is one argument",
                next=f"{render_verb('get', kind, id='<ref>', view='full')}",
            )
        if flag is None:
            flag = nested
    if not _flag_truthy(flag):
        return extras, None
    if args.get("view") not in (None, "full"):
        raise BadInput(
            f"full=True conflicts with view={args['view']!r} — "
            "the complete read is view='full'",
            next=f"{render_verb('get', kind, id='<ref>', view='full')}",
        )
    args["view"] = "full"
    return extras, (
        "'full' read as 'view='full'' — the deprecated spelling; "
        "'extent=' is the one size dial"
    )


def _fold_get_dry_run(
    cls: type[Handler],
    method: Any,
    kind: str,
    args: dict[str, Any],
    extras: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Refuse a truthy ``dry_run=`` on ``get`` with the mutating door named
    (gr688477).

    ``get`` never writes, so ``dry_run`` has nothing to preview on it — no
    kind's ``get`` declares the flag. Callers generalise the spelling
    anyway: the gripe's 24h ledger shows six distinct sessions passing
    ``args={'dry_run': True}`` (once with ``view='delete'``) on
    ``get(kind='memory', id=…)``, each refused at the extras gate as
    ``keys ['dry_run'] not accepted by memory.get; its args= keys are
    listed below`` — a dead end the sessions retried. The flag belongs to
    the mutating verbs: ``put``/``edit``/``delete`` honour ``dry_run=True``
    as the write-nothing preview, so the refusal names that door.

    Mirrors :func:`_fold_get_full_flag`: a handler that declares ``dry_run``
    on ``get`` itself or tolerates extra kwargs keeps the flag untouched, a
    falsy flag asserts nothing and drops, and disagreeing top-level/nested
    spellings refuse as one argument.
    """
    if getattr(
        method, TOLERATES_EXTRA_KWARGS_ATTR, False
    ) or "dry_run" in _handler_accepted_kwargs(cls, "get"):
        return extras
    flag = args.pop("dry_run", None)
    if isinstance(extras, dict) and "dry_run" in extras:
        extras = dict(extras)
        nested = extras.pop("dry_run")
        if (
            flag is not None
            and nested is not None
            and _flag_truthy(flag) != _flag_truthy(nested)
        ):
            raise BadInput(
                f'dry_run={flag!r} and "dry_run": {json.dumps(nested, ensure_ascii=False, default=str)} disagree — '
                "the preview flag is one argument",
                next=(
                    f"{render_verb('get', kind, id='<ref>')} — "
                    "dry_run doesn't apply to get"
                ),
            )
        if flag is None:
            flag = nested
    if not _flag_truthy(flag):
        return extras
    ident = args.get("id")
    ident_v = ident if ident is not None else "<N>"
    if kind == "memory":
        # The anchored edit is the only body-edit preview: mode='replace'
        # (the direct-handler default) refuses dry_run outright, and the
        # find-replace anchor gate dies with text= but no find= — so the
        # example must carry mode='find-replace', find= AND text= (the
        # mode= spelling mirrors the refusal at memory.py's edit).
        next_hints = [
            render_verb(
                "edit",
                "memory",
                id=ident_v,
                mode="find-replace",
                find="old",
                text="new",
                dry_run=True,
            )
            + " previews a body edit (unified diff, nothing written)",
            render_verb("delete", "memory", id=ident_v, dry_run=True)
            + " previews a retirement",
            render_verb("put", "memory", text="...", title="...", dry_run=True)
            + " previews a create",
        ]
    else:
        # Name only the write paths whose handler takes dry_run (todo/put
        # does not; todo/edit and todo/delete do).
        writes = [
            verb
            for verb in ("put", "edit", "delete")
            if "dry_run" in _handler_accepted_kwargs(cls, verb)
        ]
        if writes:
            first, *rest = writes
            keys: dict[str, Any] = {} if first == "put" else {"id": ident_v}
            others = ", ".join(f"{kind}/{verb}" for verb in rest)
            next_hints = [
                "dry_run=True previews a write on a write path, not on a get: "
                + render_verb(first, kind, **keys, dry_run=True)
                + (f" (or the {others} path)" if others else "")
            ]
        else:
            next_hints = [f"no {kind} write path takes dry_run"]
    raise BadInput(
        f"{render_verb('get', kind)} is a read — it writes nothing, so "
        "dry_run has no meaning on it; dry_run=True is the write paths' "
        "write-nothing preview (create, destroy), not a get argument",
        next=next_hints,
    )


def _flag_truthy(value: Any) -> bool:
    """Truthiness of a caller flag that may arrive as a JSON string —
    undeclared keys aren't schema-coerced, so ``full='false'`` must not
    read as set."""
    if isinstance(value, str):
        try:
            return bool(json.loads(value))
        except ValueError:
            return bool(value.strip())
    return bool(value)


#: Top-level parameters each slim verb advertises (30-day prod ledger).
CORE_PARAMS: dict[str, tuple[str, ...]] = {
    "put": (
        "kind",
        "id",
        "text",
        "title",
        "body",
        "mode",
        "tags",
        "untags",
        "link",
        "unlink",
        "rel",
        "meta",
        "args",
    ),
    "edit": (
        "kind",
        "id",
        "mode",
        "text",
        # gr592766: same spelling as put — draft/memory/pres/finding/gripe/
        # paper all retitle via edit's own title= param.
        "title",
        "body",
        "find",
        "where",
        "before",
        "after",
        "match",
        "nth",
        "dry_run",
        "reason",
        "args",
    ),
    "search": (
        "kind",
        "q",
        "page_size",
        "mode",
        "view",
        "tags",
        "scope",
        "status",
        "sort",
        # gr568808: a knob that means the same on more than one kind is a
        # verb param advertised on the slim schema, not an args= key —
        # ``queries``/``answers`` (fused legs on paper and the dated
        # source search) and ``batch`` (memory's labelled multi-search).
        "queries",
        "answers",
        "batch",
        "args",
    ),
}


_LIST_ANN_RE = re.compile(r"\b(list|List|Sequence)\b")
_DICT_ANN_RE = re.compile(r"\b(dict|Dict|Mapping)\b")
_SCALAR_ANN_RE = re.compile(r"\b(int|float|bool)\b")
_STR_ANN_RE = re.compile(r"\bstr\b")


def coerce_json_container(value: Any, annotation: Any) -> Any:
    """Parse a JSON-string ``value`` when ``annotation`` wants a list/dict.

    Mirrors FastMCP's ``pre_parse_json`` for declared fields, which does not
    run for keys the schema doesn't declare (the slim verbs' ``args=`` keys
    and legacy top-level extras). Returns ``value`` unchanged unless it is a
    ``str`` that ``json.loads`` to a list (annotation mentions list) or dict
    (annotation mentions dict), or to an int/float/bool when the annotation
    names that scalar and not ``str``: a client has no schema type for an
    undeclared top-level key, so ``prio=9`` arrives as ``'9'``.
    """
    if not isinstance(value, str) or annotation is inspect.Parameter.empty:
        return value
    ann = annotation if isinstance(annotation, str) else repr(annotation)
    wants_list = bool(_LIST_ANN_RE.search(ann)) or "list[" in ann
    wants_dict = bool(_DICT_ANN_RE.search(ann)) or "dict[" in ann
    wants_scalar = bool(_SCALAR_ANN_RE.search(ann)) and not _STR_ANN_RE.search(ann)
    if not (wants_list or wants_dict or wants_scalar):
        return value
    try:
        parsed = json.loads(value)
    except ValueError:
        return value
    if (isinstance(parsed, list) and wants_list) or (
        isinstance(parsed, dict) and wants_dict
    ):
        return parsed
    if wants_scalar and isinstance(parsed, (int, float)):
        scalar = type(parsed).__name__
        if re.search(rf"\b{scalar}\b", ann) or (scalar == "int" and "float" in ann):
            return parsed
    return value


def _coerce_extras(cls: type[Any], verb: str, extras: dict[str, Any]) -> dict[str, Any]:
    """``extras`` with JSON-string values parsed where the handler's own
    parameter is annotated list/dict (first declaring class on the MRO)."""
    out = dict(extras)
    for klass in cls.__mro__:
        raw = klass.__dict__.get(verb)
        if raw is None:
            continue
        try:
            params = inspect.signature(inspect.unwrap(raw)).parameters
        except (TypeError, ValueError):  # pragma: no cover - defensive
            continue
        for name, value in extras.items():
            if name in params and out[name] is value:
                out[name] = coerce_json_container(value, params[name].annotation)
    return out


def _typed_kwargs(cls: type[Any], verb: str, names: Any) -> list[str]:
    """``name: type = default`` for each of ``names``, from ``cls``'s MRO.

    The accepted-keys list in an unknown-key ``BadInput`` carries types and
    defaults so a caller can fix the call in one round trip (the schema
    diet moved kind-specific kwargs under ``args=``, so this list is the
    in-band reference). The first class on the MRO declaring a name wins.
    """
    found: dict[str, str] = {}
    for klass in cls.__mro__:
        raw = klass.__dict__.get(verb)
        if raw is None:
            continue
        try:
            params = inspect.signature(inspect.unwrap(raw)).parameters
        except (TypeError, ValueError):  # pragma: no cover - defensive
            continue
        for name, p in params.items():
            if name not in names or name in found:
                continue
            ann = (
                ""
                if p.annotation is inspect.Parameter.empty
                else f": {inspect.formatannotation(p.annotation)}"
            )
            default = (
                "" if p.default is inspect.Parameter.empty else f" = {p.default!r}"
            )
            found[name] = f"{name}{ann}{default}"
    return [found.get(n, n) for n in sorted(names)]


def _batch_member(child: dict[str, Any]) -> dict[str, Any]:
    """One id split out of a get list keeps the list's read on a core kind.

    A core get of a list reads full (no per-id fisheye); the
    splitters hand each id on alone, so name that read explicitly unless the
    caller chose a view, depth or limit.
    """
    extras = child.get(_EXTRAS_KEY)
    given = {**(extras if isinstance(extras, dict) else {}), **child}
    chosen = {key for key, value in given.items() if value is not None}
    if {"view", "depth", "limit"} & chosen or core_kind_for(
        child.get("kind"), child.get("id")
    ) is None:
        return child
    return {**child, "view": "full"}


def _tick_disabled_hint(kind: str) -> str | None:
    """The per-tick disable hint for ``kind``, or ``None``.

    Reads the thread-scoped in-process tick ContextVar
    (:func:`precis.utils.inproc_context.current`): if the active tick prohibits
    ``kind``, returns its contextual hint (what to do instead), else ``None``.
    Unset outside an in-process agent tick — the MCP server / CLI / tests never
    bind it — so this is a no-op there. The import is local so ``runtime`` keeps
    no import-time coupling to the loop context (``inproc_context`` is stdlib-
    only, but the read is per-call and cheap either way)."""
    from precis.utils.inproc_context import current

    ctx = current()
    if ctx is None or not ctx.disabled_kinds:
        return None
    return dict(ctx.disabled_kinds).get(kind)


#: The kinds served from ``PRECIS_ROOT`` — off together on a host without it.
_FILE_KINDS = ("markdown", "plaintext", "tex")

_KINDS_DISABLED_POINTER = (
    'see get {"path": "skill/get", "id": "precis-kinds-disabled-help"} '
    "and precis-overview Needs column"
)

_NO_WORKSPACE_FILES = "this host cannot read workspace files"


def _disabled_kind_next(kind: str, reason: str, *, all_files_off: bool) -> list[str]:
    """``next:`` lines for a call on a kind gated out at boot.

    Every kind gets the disabled-kinds skill pointer. A file kind the host
    cannot serve (``missing PRECIS_ROOT``, or ``prohibited``) also gets the
    two things a worker can do without an operator, each as its own call
    line (gr649944: workers whose task named ``tex--<slug>`` files retried
    the same get two or three times per tick, because the pointer led to a
    skill that only said the env was the operator's to fix). Any other
    reason on a file kind is an instruction from whoever disabled it (the
    inline ``kind:reason`` hint a draft tick sets) and already says what to
    do, so it keeps the pointer alone. ``python`` with a ``missing ...``
    reason (no ``PRECIS_PYTHON_ROOTS``, gr753020) gets its own do-not-retry
    lead: read the code with the caller's own file tools, or the project's
    memories, then the pointer. The lead line claims the host reads
    no workspace files only when ``all_files_off`` (every kind in
    ``_FILE_KINDS`` is gated out); with a sibling file kind live it names
    the one kind."""
    if kind == "python" and reason.startswith("missing "):
        # gr753020: 14 calls from 12 sessions retried search(kind='python')
        # on a host with no PRECIS_PYTHON_ROOTS. The kind stays off for the
        # life of the process, so say do-not-retry and name the reads that do
        # work here: the caller's own file tools on its checkout.
        return [
            "kind 'python' is off on this host (no Python repo is configured); "
            "do not retry — read the code with your own file and search tools, "
            "or read the project's memories:",
            'search {"t": "memory", "tags": ["project:<project>"]}',
            _KINDS_DISABLED_POINTER,
        ]
    if reason == "store required":
        # gr779330: the kind exists in this build; the process simply has
        # no store. No in-process retry can succeed — the fix is to bind a
        # database and restart (or route the call to a deployment that has
        # one) — so say that instead of the generic "use a live kind"
        # advice, then keep the pointer for the full reason vocabulary.
        return [
            f"kind {kind!r} needs a store and this process has none; "
            "do not retry here — bind the database (PRECIS_DATABASE_URL) "
            "and restart this process, or run the call against a "
            "deployment that has one:",
            _KINDS_DISABLED_POINTER,
        ]
    if kind not in _FILE_KINDS or not (
        reason == "prohibited" or reason.startswith("missing ")
    ):
        return [_KINDS_DISABLED_POINTER]
    lead = (
        _NO_WORKSPACE_FILES if all_files_off else f"kind {kind!r} is off on this host"
    )
    return [
        f"{lead}; do not retry — read the same section as a memory, or "
        "park the todo with the reason:",
        'search {"t": "memory", "tags": ["project:<project>"]}',
        f"{render_verb('tag', 'todo', id='<todo id>', add=['STATUS:blocked'], reason=f'{kind} disabled on this host')}",
        _KINDS_DISABLED_POINTER,
    ]


#: Agent-authored text args of put/edit/supersede, across every kind's verbs
#: (collected from the handlers' signatures). ``meta`` / ``params`` /
#: ``items`` / ``terms`` are dict/list containers whose string values are
#: scanned recursively.
_SECRET_GATED_ARGS = (
    "text",
    "body",
    "title",
    "new_text",
    "new_title",
    "rule",
    "warrant",
    "reason",
    "note",
    "comment",
    "caption",
    "motivation",
    "testable_by",
    "belief",
    "evidence",
    "source_quote",
    "verifier_caveats",
    "unacquirable_note",
    "description",
    "abstract",
)
_SECRET_GATED_CONTAINERS = ("meta", "params", "items", "terms")


def _string_leaves(label: str, value: Any, out: list[tuple[str, str]]) -> None:
    if isinstance(value, str):
        out.append((label, value))
    elif isinstance(value, dict):
        for k, v in value.items():
            _string_leaves(f"{label}[{k}]", v, out)
    elif isinstance(value, list | tuple):
        for i, v in enumerate(value):
            _string_leaves(f"{label}[{i}]", v, out)


#: Env var the worker sets on a spawned ``precis serve`` to deny verbs for the
#: run's permission envelope (``precis.workers.envelope.DENY_VERBS_ENV`` — the
#: same literal, pinned by a test; not imported to keep runtime free of
#: workers). Both MCP profiles funnel through
#: :meth:`DispatchMixin.dispatch_with_status`, so unlike ``permissions.deny``
#: this cannot be erased by a tool-name mismatch.
_DENY_VERBS_ENV = "PRECIS_MCP_DENY_VERBS"

#: Scoped carve-out for the flat verb deny, written alongside it by the
#: dream pass (``workers/dream_agent._DREAM_EXEMPT_ENV``): ``<kind>:<ns>``
#: means a denied verb is still allowed when every ref the call *mutates*
#: is that kind carrying a tag in that namespace. ``link`` mutates only its
#: source — the dream may hang a ``contradicts``/``related-to`` edge off
#: its own dream memory to any target, but cannot rewrite the target.
_DENY_EXEMPT_ENV = "PRECIS_MCP_DENY_EXEMPT"


def _denied_verbs_env() -> frozenset[str]:
    """The run's denied verbs as a set; empty when the env var is unset."""
    raw = os.environ.get(_DENY_VERBS_ENV)
    if not raw:
        return frozenset()
    return frozenset(v.strip() for v in raw.split(",") if v.strip())


def _put_denied() -> bool:
    """Whether this run is read-scoped — i.e. it may not write at all.

    The gripe handler treats this as the read-only signal *independent of
    the connection's actual grants*: tier-2 (``SET ROLE agent_ro``,
    ``envelope.db_role``) is dark by default
    (``pool._db_role_enforced``), so an envelope-denied run usually holds
    an *rw* connection — keying the ro path off the grants probe alone
    would take the uncapped writer path (gr516603 review).

    Since gr512233 the signal is ``runtime.scope.current_scope()`` —
    the envelope deny naming ``put``, ``serve --read-only``,
    ``PRECIS_MCP_READ_ONLY`` and the boot probe verdict all land the
    same read scope (the spec's option-B ruling: a read token/run gets
    the same capped gripe channel a ``write:none`` run gets).
    """
    from precis.runtime.scope import current_scope

    return current_scope() == "read"


def _exempt_ref_ids(verb: str, args: dict[str, Any]) -> list[tuple[str, Any]]:
    """The ``(kind, id)`` refs a denied verb would *mutate*.

    ``edit``/``delete``/``tag`` mutate their (kind, id) target; ``link``
    mutates only the source ref (the target gains an inbound edge, never
    a changed body/tag/meta). ``put``/``supersede`` create, so they have
    no mutated-ref check here (put is never in the dream's deny list).
    """
    kind = args.get("kind")
    ref_id = args.get("id")
    if verb in ("edit", "delete", "tag", "link"):
        return [(kind, ref_id)] if kind is not None and ref_id is not None else []
    return []


def _ref_carries_ns(hub: Any, kind: str, ref_id: Any, ns: str) -> bool:
    """True when ``kind:ref_id`` is a live ref of ``kind`` tagged ``ns:*``."""
    if getattr(hub, "copied_database", False):
        handler = hub.handler_for(kind) if core_kind_for(kind) else None
        if handler is None:
            return False
        try:
            records = handler.records(ref_id, mark=None)
            return bool(records) and any(
                str(tag).startswith(f"{ns}:") for tag in records[0].tags
            )
        except Exception:
            # Same answer as the legacy branch below, but the failure is visible.
            log.warning(
                "tag-namespace check failed for %s %s", kind, ref_id, exc_info=True
            )
            return False
    try:
        ref = hub.store.get_ref(kind=kind, id=ref_id)
    except Exception:
        return False
    if ref is None:
        return False
    for tag in hub.store.tags_for(int(ref.id)):
        if str(tag).startswith(f"{ns}:"):
            return True
    return False


#: Search kinds the categorizer coverage note can appear on (gr515633
#: review): the axes' populations are paper+patent refs (finding when
#: opted in) and their chunks — on any other kind the note's math names
#: a corpus the search didn't even touch.
_CATEGORIZER_NOTE_KINDS = frozenset({"paper", "patent", "finding"})


def _with_categorizer_filter_notes(
    runtime: Any, args: dict[str, Any], response: Response
) -> Response:
    """Append the categorizer coverage note to a search response (gr515633).

    ``tags=[<NS>:<value>]`` on a below-threshold categorizer axis is an
    AND/exclusive filter over a partially-classified corpus — the
    unclassified share is dropped without a word. The note names it.
    Best-effort: a coverage-read failure (no store, pre-migration schema,
    DB blip) leaves the response untouched rather than breaking a search.
    """
    store = runtime.hub.store
    if store is None or not args.get("tags"):
        return response
    if _ERROR_TYPE_RE.match(response.body or ""):
        return response
    kind_arg = args.get("kind")
    kinds = (
        {runtime._expand_kind_code(k.strip()) for k in kind_arg.split(",") if k.strip()}
        if isinstance(kind_arg, str)
        else set()
    )
    if not kinds or not kinds <= _CATEGORIZER_NOTE_KINDS:
        return response
    try:
        from precis.categorizers import categorizer_filter_notes

        notes = categorizer_filter_notes(store, args.get("tags"))
    except Exception:
        log.exception("categorizer filter-note read failed; leaving body as-is")
        return response
    if not notes:
        return response
    return replace(response, body=response.body + "\n\n" + "\n".join(notes))


def _ro_gripe_create(verb: str, args: dict[str, Any], hub: Any) -> bool:
    """True when ``args`` is a create-only ``put(kind='gripe', ...)``.

    The write:none carve-out (gr516603, Reto 2026-10-21 in
    ``review-container-readonly-role.md``): a read-only run may still
    file a gripe. An ``id`` — top-level or smuggled inside ``args=``,
    which later flattens into kwargs — makes the call a comment on an
    existing ref and stays denied. ``kind='gr'`` resolves through the
    handle registry, mirroring :meth:`DispatchMixin._expand_kind_code`.
    What the create can write stays bounded by the DB role and
    ``file_gripe_readonly``. Legacy layout only: a gripe on core has no
    such handler behind it, so :func:`_refuse_envelope_denied_verb` asks
    ``precis.content.gate.read_only_refusal`` instead.
    """
    if verb != "put" or args.get("id") is not None:
        return False
    kind = args.get("kind")
    if not isinstance(kind, str):
        return False
    if kind != "gripe":
        if kind in hub.kinds:
            return False
        try:
            from precis.utils import handle_registry

            resolved, is_chunk = handle_registry.kind_for_code(kind)
        except Exception:
            return False
        if is_chunk or resolved != "gripe":
            return False
    extras = args.get(_EXTRAS_KEY)
    if isinstance(extras, dict) and extras.get("id") is not None:
        return False
    return True


def _refuse_envelope_denied_verb(verb: str, args: dict[str, Any], hub: Any) -> None:
    """Raise :class:`Denied` when the run's envelope forbids ``verb``.

    The flat env deny holds unless the scoped exemption
    (:data:`_DENY_EXEMPT_ENV`, ``<kind>:<ns>``) names this call: every ref
    the verb mutates must be that kind tagged ``ns:*``. The dream runs
    with ``memory:DREAM`` — it may edit/retire/link its own DREAM-tagged
    memories (the Step-7 correction flow) while every other ref stays
    read-only (gr179501's crafted-summary box, kept). The other opening
    is the ro gripe carve-out (:func:`_ro_gripe_create`).
    """
    if verb not in _denied_verbs_env():
        return
    kind = args.get("kind")
    core_kind = core_kind_for(kind) if isinstance(kind, str) else None
    refusal: PrecisError | None = None
    if core_kind is not None:
        # A kind on core declares what a run that may not write still files
        # (precis.content.gate): one function decides, with the next step.
        refusal = content_gate.read_only_refusal(
            verb, core_kind, content_gate.read_only_put_of(core_kind), args
        )
        if refusal is None:
            return
    elif _ro_gripe_create(verb, args, hub):
        return
    exempt = os.environ.get(_DENY_EXEMPT_ENV)
    if exempt:
        e_kind, _, e_ns = exempt.partition(":")
        targets = _exempt_ref_ids(verb, args)
        if (
            e_kind
            and e_ns
            and targets
            and all(
                k == e_kind and _ref_carries_ns(hub, e_kind, rid, e_ns)
                for k, rid in targets
            )
        ):
            return
    raise refusal or Denied(
        f"{verb} is denied by this run's permission envelope",
        next="this run is read-only or scoped; report the change you "
        "would make instead of making it",
    )


def _refuse_agent_secrets(verb: str, args: dict[str, Any], hub: Any = None) -> None:
    """Refuse a credential in an agent's put/edit/supersede text, for every
    kind whose handler does not set ``stores_opaque_text``.

    delete/tag join the scan only for ``reason=`` (gr504803) — the one
    agent-authored string either verb takes; link joins it for ``note=``.

    The MCP/CLI verb boundary is where an agent can still rephrase, so it is
    refused here (:func:`precis.utils.secret_scan.refuse_secrets`). The
    memory/todo/gripe handlers themselves *mask* (``mask_secrets``) instead,
    for the automated writers (alert / forensics workers, importers, web UI)
    that call them directly and would otherwise lose the record. A kind with
    no resolvable handler is gated (default-on).
    """
    if verb not in ("put", "edit", "supersede", "delete", "tag", "link"):
        return
    kind = args.get("kind")
    if isinstance(kind, str) and hub is not None:
        handler = hub.handler_for(kind)
        if handler is not None and getattr(handler, "stores_opaque_text", False):
            return
    from precis.utils.secret_scan import refuse_secrets

    if isinstance(kind, str) and core_kind_for(kind) is not None:
        # The Content doors take text under names this list never had
        # (data, a kind's own data keys, edit's new): scan what the call
        # carries, minus the arguments declared as not prose.
        refuse_secrets(content_gate.prose(args))
        return

    extras = args.get("__extras__") or {}
    fields: list[tuple[str, str]] = []
    for k in _SECRET_GATED_ARGS:
        v = args.get(k, extras.get(k) if isinstance(extras, dict) else None)
        if isinstance(v, str):
            fields.append((k, v))
    for k in _SECRET_GATED_CONTAINERS:
        v = args.get(k)
        if v is None and isinstance(extras, dict):
            v = extras.get(k)
        _string_leaves(k, v, fields)
    refuse_secrets(fields)


# ── library-exception boundary map (M3, gr494831) ─────────────────────────
#
# A transient infrastructure fault is not a precis bug. Each row maps an
# exception class (first isinstance match wins, most specific first; the
# ``__cause__``/``__context__`` chain is walked so a wrapped fault still
# maps) to the Upstream message + retry hint the agent sees. The library's
# own text never reaches the agent: it can carry SQL fragments, hosts,
# paths or driver internals (F10). tests/test_dispatch_boundary_map.py has
# one test per row.

_RETRY_NEXT = "retry the same call once; if it fails again, file a gripe naming it"


def _boundary_rows() -> list[tuple[type[BaseException], str, str]]:
    """``(exception class, agent-facing cause, next)`` rows, most specific
    first. Built lazily so an absent optional library just drops its rows."""
    rows: list[tuple[type[BaseException], str, str]] = []
    try:
        import psycopg.errors as pge
        import psycopg_pool

        rows += [
            (
                pge.LockNotAvailable,
                "the database row or table is locked by another writer",
                _RETRY_NEXT,
            ),
            (
                psycopg_pool.PoolTimeout,
                "the database connection pool is saturated",
                _RETRY_NEXT,
            ),
            (
                pge.QueryCanceled,
                "the database cancelled the query (statement timeout)",
                "narrow the call (smaller q=/limit) and retry once; "
                "if it fails again, file a gripe naming it",
            ),
            (
                pge.DeadlockDetected,
                "the database aborted the call to break a deadlock",
                _RETRY_NEXT,
            ),
            (
                pge.SerializationFailure,
                "the database aborted the call on a concurrent update",
                _RETRY_NEXT,
            ),
            (
                psycopg.OperationalError,
                "the database connection failed",
                _RETRY_NEXT,
            ),
        ]
    except ImportError:  # pragma: no cover — psycopg is a hard dependency
        pass
    try:
        import httpx

        rows += [
            (
                httpx.TimeoutException,
                "an upstream service timed out",
                _RETRY_NEXT,
            ),
            (
                httpx.HTTPStatusError,
                "an upstream service answered with an error status",
                _RETRY_NEXT,
            ),
            (
                httpx.TransportError,
                "an upstream service could not be reached",
                _RETRY_NEXT,
            ),
        ]
    except ImportError:  # pragma: no cover — httpx is a hard dependency
        pass
    # urllib is stdlib — always present (embedder, openai_tools, fixer,
    # liveness probes all urlopen); a URLError is an OSError, not the
    # builtin ConnectionError the rows below already cover.
    import urllib.error

    rows += [
        (
            urllib.error.URLError,
            "an upstream service could not be reached",
            _RETRY_NEXT,
        ),
    ]
    try:
        import requests.exceptions

        rows += [
            (
                requests.exceptions.Timeout,
                "an upstream service timed out",
                _RETRY_NEXT,
            ),
            (
                requests.exceptions.ConnectionError,
                "an upstream service could not be reached",
                _RETRY_NEXT,
            ),
        ]
    except ImportError:  # pragma: no cover — optional dependency
        pass
    # The LLM SDKs raise their own transport hierarchy — a model-endpoint
    # fault inside a handler (dedup judge, router call) is the same
    # transient upstream class as the HTTP rows above (gr538412).
    try:
        import openai

        rows += [
            (
                openai.APITimeoutError,
                "the model endpoint timed out",
                _RETRY_NEXT,
            ),
            (
                openai.APIConnectionError,
                "the model endpoint could not be reached",
                _RETRY_NEXT,
            ),
        ]
    except ImportError:  # pragma: no cover — optional dependency
        pass
    try:
        import anthropic

        rows += [
            (
                anthropic.APITimeoutError,
                "the model endpoint timed out",
                _RETRY_NEXT,
            ),
            (
                anthropic.APIConnectionError,
                "the model endpoint could not be reached",
                _RETRY_NEXT,
            ),
        ]
    except ImportError:  # pragma: no cover — optional dependency
        pass
    rows += [
        (TimeoutError, "an upstream call timed out", _RETRY_NEXT),
        (ConnectionError, "an upstream connection failed", _RETRY_NEXT),
    ]
    return rows


def _map_http_error(err: urllib.error.HTTPError) -> PrecisError:
    """Map a urllib ``HTTPError`` by its status code.

    ``HTTPError`` subclasses ``URLError``, so the table's generic
    URLError row would mislabel a 4xx "could not be reached" and advise
    a retry the upstream already refused. A 429 is throttle — the
    ``RateLimited`` envelope tells the agent exactly that; another 4xx
    is the request being rejected (retrying verbatim changes nothing),
    a 5xx is the transient class the table is for.
    """
    code = err.code if isinstance(err.code, int) else None
    if code == 429:
        return RateLimited(
            "an upstream service throttled the request (HTTP 429)",
            next="wait a minute, then retry the call once; "
            "if it 429s again, file a gripe naming it",
        )
    if code is not None and 400 <= code < 500:
        return Upstream(
            f"an upstream service rejected the request (HTTP {code})",
            next="the same call will fail again — fix the arguments "
            "or file a gripe naming it",
        )
    status = f"HTTP {code}" if code is not None else type(err).__name__
    return Upstream(
        f"an upstream service answered with an error status ({status})",
        next=_RETRY_NEXT,
    )


def map_boundary_exception(exc: BaseException) -> PrecisError | None:
    """Map a library exception to ``Upstream``/``RateLimited`` + retry
    hint, else ``None`` (the caller then falls back to ``Internal``).
    Walks the cause chain."""
    rows = _boundary_rows()
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        # Checked before the rows: HTTPError subclasses URLError, and
        # the table row can't see the status code that picks the
        # answer (see _map_http_error).
        if isinstance(cur, urllib.error.HTTPError):
            return _map_http_error(cur)
        for cls, cause, nxt in rows:
            if isinstance(cur, cls):
                return Upstream(f"{cause} ({type(cur).__name__})", next=nxt)
        # Explicit ``raise ... from`` links only: ``__context__`` is "raised
        # while handling", so a handler bug inside a recovery path would
        # otherwise read as a transient fault and never reach Internal.
        cur = cur.__cause__
    return None


#: Driver/transport noise that survives into handler-written Upstream text
#: (``ConnectTimeout: _ssl.c:993``, ``[Errno 61] ...``).
_LIB_NOISE_RE = re.compile(r"\(_ssl\.c:\d+\)|\[Errno -?\d+\]\s*|_ssl\.c:\d+")


def scrub_upstream(err: PrecisError) -> None:
    """Stop an ``Upstream`` leaking library text.

    Handlers write ``Upstream(f"... {exc}")``. When the error chains to a
    non-precis exception (``from exc``, or raised inside its ``except``),
    any ``str(cause)`` of 8+ characters embedded in the message is replaced
    by the cause's type name, and driver noise is stripped. A
    ``VendorError`` cause is replaced by its ``agent_text`` instead,
    secret-masked: the part precis wrote (service, status, reason, vendor
    code and trace id), never the response body or the url. Without it a
    refusal reads as a bare ``VendorError`` (gr720044). A missing
    ``next=`` gets the retry hint only when a library exception is chained
    (transient); otherwise a neutral gripe hint, since a missing key or a
    4xx will not heal on retry. No-op for other classes."""
    if not isinstance(err, Upstream):
        return
    lib = err.__cause__ or err.__context__
    if lib is not None and isinstance(lib, PrecisError):
        lib = None
    if lib is not None:
        text = str(lib).strip()
        if len(text) >= 8 and text in err.cause:
            kept = (
                mask_secrets(lib.agent_text, warn=False)
                if isinstance(lib, VendorError)
                else type(lib).__name__
            )
            err.cause = err.cause.replace(text, kept)
    err.cause = _LIB_NOISE_RE.sub("", err.cause).strip()
    if err.next is None:
        err.next = (
            _RETRY_NEXT
            if lib is not None
            else "if this persists, file a gripe naming the call and this message"
        )


def _semantic_hybrid_retry(
    method: Any, verb: str, kind: str, clean: dict[str, Any], exc: Upstream
) -> Response:
    """One ``mode='hybrid'`` retry for an explicit ``mode='semantic'``
    search whose query-embed leg failed (gr714744).

    ``semantic_unavailable_upstream`` raises a flagged ``Upstream``
    (``embedder_semantic_down`` — gripe #254606 keeps the leg loud at
    the handler level so a silent zero-hit page can never read as
    "no matches"). But the bare refusal is itself a dead end for a
    dedup check: the lexical legs still answer, so the dispatch
    boundary runs the degrade the error's own ``next=`` names — once —
    and discloses it on the response. The flagged error only ever
    comes out of a semantic embed leg, so the flag alone selects the
    retry; any other ``Upstream``, and every non-search verb, re-raises
    untouched.
    """
    if verb != "search" or not exc.embedder_semantic_down:
        raise exc
    # Rewrite mode= only where the caller's own spelling put it: a
    # top-level kwarg, or a nested args= key on a kind whose search
    # declares an ``args`` param (``ArgsView`` is a dict). Adding a
    # fresh mode= kwarg to a handler that never saw one would be a
    # strictness-gate violation of our own making.
    retry = dict(clean)
    rewrote = "mode" in retry
    if rewrote:
        retry["mode"] = "hybrid"
    nested = retry.get("args")
    if isinstance(nested, dict) and "mode" in nested:
        retry["args"] = {**nested, "mode": "hybrid"}
        rewrote = True
    if not rewrote:
        raise exc
    from precis.utils.embed_query import (
        _embedder_unavailable_cause,
        retry_has_query_vector,
    )

    token = retry_has_query_vector.set(False)
    try:
        response = method(**retry)
        recovered = retry_has_query_vector.get()
    finally:
        retry_has_query_vector.reset(token)
    log.info(
        "%s: mode='semantic' embed leg failed; answered once via hybrid fallback (%s)",
        render_verb("search", kind),
        exc.cause,
    )
    cause = _embedder_unavailable_cause(exc)
    window = (
        f" in ~{cause.retry_after_s:g} s"
        if cause is not None and cause.retry_after_s is not None
        else " shortly"
    )
    if recovered:
        note = (
            "_(the initial semantic search could not embed the query; "
            "query embedding recovered on the hybrid retry)_"
        )
    else:
        note = (
            "_(semantic leg skipped on the hybrid retry — the query embedder "
            "was unavailable; lexical-only coverage, not absence — "
            f"retry mode='semantic'{window} for the vector leg)_"
        )
    lines = response.body.splitlines()
    if lines:
        lines.insert(1, note)
    else:
        lines.append(note)
    return replace(response, body="\n".join(lines))


# ── transient retry (gr494831 step 1) ──────────────────────────────────
#
# A lock timeout, saturated pool or serialization abort usually heals in a
# moment, so the dispatcher retries the call itself instead of handing the
# agent a "retry once" chore. What may be replayed:
#
# * ``get`` / ``search`` on a local-database kind (``_LOCAL_READ_KINDS``) or
#   with no kind. Kinds that reach a paid or outside service are excluded:
#   a replay could bill twice.
# * ``put(kind=..., idem_key=...)`` where the kind's handler actually
#   consumes the key — ``meta.idem_key`` dedupe (``precis.utils.idem``)
#   under a transaction-scoped advisory lock makes the replay return the
#   first write's ref instead of minting a duplicate. The handler check
#   (``_put_accepts_idem_key``) is what makes this honest: a kind whose
#   put can't see the kwarg stays replay-unsafe. A job that already
#   finished before the replay is the one accepted gap (backoff is at
#   most ~2.4s).
# * never ``edit`` / ``delete`` / ``tag`` / ``link``, nor any ``put``
#   without ``idem_key``: a handler may have committed one of several
#   steps before the fault, and a replay would double-apply it
#   (gr658432 — a blind retry after a stalled put risks double-filing).
#
# Attempts total ``_RETRY_ATTEMPTS`` (the first included); backoff is full
# jitter over a doubling cap, ~2.4s worst-case sleep in all. Each attempt
# gets a deep copy of the args so a handler mutating nested values cannot
# change the replay's input.

_RETRY_ATTEMPTS = 3
_RETRY_BASE_S = 0.4
_RETRY_VERBS = frozenset({"get", "search"})
#: Kinds whose get/search only read the local database. Kinds that call a
#: paid or outside service (perplexity-*, llm, web, websearch, ...) may bill
#: again on a replay, so they stay out; so does any kind not listed.
_LOCAL_READ_KINDS = frozenset(
    {
        "paper",
        "memory",
        "gripe",
        "todo",
        "finding",
        "skill",
        "job",
        "draft",
        "concept",
        "quest",
        "fleet",
        "agentlog",
        "alert",
        "checklist",
        "component",
        "pcb",
        "provenance",
        "tag",
        "calc",
        "math",
    }
)


def _transient_db_classes() -> tuple[type[BaseException], ...]:
    import psycopg.errors as pge
    import psycopg_pool

    return (
        pge.LockNotAvailable,
        psycopg_pool.PoolTimeout,
        pge.SerializationFailure,
        pge.DeadlockDetected,
    )


def _is_pool_timeout(exc: BaseException) -> bool:
    import psycopg_pool

    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, psycopg_pool.PoolTimeout):
            return True
        cur = cur.__cause__
    return False


def _is_transient_db_fault(
    exc: BaseException, classes: tuple[type[BaseException], ...] | None = None
) -> bool:
    """True when ``exc`` or an explicit ``raise ... from`` cause is one of
    the retryable database faults."""
    if classes is None:
        classes = _transient_db_classes()
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, classes):
            return True
        cur = cur.__cause__
    return False


def _replay_safe(verb: str, args: dict[str, Any]) -> bool:
    """May this call be re-run after a transient fault? See the rule above.

    For ``put`` this answers only "does the call carry a dedupe key";
    ``DispatchMixin._dispatch_with_retry`` adds the handler-side check
    (:meth:`_put_accepts_idem_key`) since it needs the hub to resolve the
    kind's handler.
    """
    kind = args.get("kind")
    if verb in _RETRY_VERBS:
        return kind is None or kind in _LOCAL_READ_KINDS
    return verb == "put" and bool(args.get("idem_key"))


def _retry_sleep(attempt: int) -> None:
    """Full-jitter backoff before retry number ``attempt`` (1-based)."""
    time.sleep(random.uniform(0, _RETRY_BASE_S * 2**attempt))


#: What a ``get`` says about a ref whose kind this server does not serve
#: (:meth:`PrecisRuntime._absent_kind_get`). Fixed wording: callers and tests
#: match it.
KIND_NOT_INSTALLED_NOTE = "kind not installed on this server; data intact"


class DispatchMixin(RuntimeShape):
    """Verb dispatch, kind/handler resolution, and handler invocation."""

    track_ref_reads: bool = True

    def _dispatch_with_retry(
        self, verb: str, args: dict[str, Any], *, batch_child: bool = False
    ) -> Response:
        """:meth:`_dispatch_inner` with transient database faults retried.

        A persisting fault surfaces as ``Upstream`` whose text says how many
        times the call was retried; a replay-unsafe call (see the rule
        above) is never retried and surfaces through the normal mapping."""
        safe = _replay_safe(verb, args)
        if safe and verb == "put":
            # ``idem_key`` is only a dedupe where the kind's put declares
            # it — everywhere else it would be silently swallowed and a
            # replay could double-file (gr658432).
            safe = self._put_accepts_idem_key(args.get("kind"))
        attempt = 1
        while True:
            try:
                return self._dispatch_inner(verb, copy.deepcopy(args))
            except Exception as exc:
                if not _is_transient_db_fault(exc):
                    raise
                if (
                    _is_pool_timeout(exc)
                    and diagnose_pool(getattr(self.store, "pool", None))
                    == "unreachable"
                ):
                    # The pool cannot open connections (DB host down,
                    # Tailscale stopped): each replay burns another pool
                    # wait for nothing (gr663490).
                    raise Upstream(
                        f"{UNREACHABLE_CAUSE} ({type(exc).__name__})",
                        next=UNREACHABLE_NEXT,
                    ) from exc
                max_attempts = _RETRY_ATTEMPTS
                if batch_child and _is_transient_db_fault(
                    exc, (psycopg.errors.LockNotAvailable,)
                ):
                    max_attempts += 1
                if not safe or attempt >= max_attempts:
                    if attempt == 1:
                        raise
                    mapped = map_boundary_exception(exc)
                    cause = mapped.cause if mapped else "a transient database fault"
                    raise Upstream(
                        f"{cause}; retried {attempt - 1} times and it persisted",
                        next="wait a minute, then retry the call; if it still "
                        "fails, file a gripe naming it",
                    ) from exc
                log.warning(
                    "transient %s in %s; retry %d/%d",
                    type(exc).__name__,
                    verb,
                    attempt,
                    max_attempts - 1,
                )
                _retry_sleep(attempt)
                attempt += 1

    def _put_accepts_idem_key(self, kind: Any) -> bool:
        """True when the kind's ``put`` declares ``idem_key`` — the
        dedupe contract in :mod:`precis.utils.idem` makes the replay
        return the first write's ref (gr658432).

        The accepted-kwargs walk (:func:`_handler_accepted_kwargs`)
        unions a forwarding override's base params, so a kind whose put
        is a pass-through to ``NumericRefHandler.put`` is covered too.
        A kind whose ``**_kw`` catch-all swallows the key without
        forwarding it is a dead end here and stays replay-unsafe.
        """
        if not isinstance(kind, str):
            return False
        handler = self.hub.handler_for(self._expand_kind_code(kind.strip()))
        if handler is None:
            return False
        # ``handler.__class__`` (not ``type(handler)``): the cached walk's
        # signature wants a Hashable and ``type[Any]`` isn't one to mypy.
        return "idem_key" in _handler_accepted_kwargs(handler.__class__, "put")

    def dispatch(self, verb: str, args: dict[str, Any], *, fold: bool = False) -> str:
        """Run one verb call. Returns the rendered string for the agent.

        Errors are caught and rendered as text — they never propagate
        out (MCP expects a string return). Tests rely on this shape;
        callers that need the protocol-level error flag (e.g. the MCP
        tool wrappers) should use :meth:`dispatch_with_status`.

        ``fold`` opts into the write-time fold — see
        :meth:`dispatch_with_status`.
        """
        body, _is_error = self.dispatch_with_status(verb, args, fold=fold)
        return body

    def _chunk_exactly_readable(self, resolved: ResolvedHandle) -> bool:
        handler = self.hub.handler_for(resolved.kind)
        if (
            handler is not None
            and getattr(handler.spec, "supports_chunk_selectors", None) is False
        ):
            return True
        return self._kind_supports_chunk_selectors(
            resolved.kind, resolved.public_id, resolved.ref_id
        )

    def _dereference_write_args(
        self, verb: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        if verb not in ("put", "edit"):
            return args, None
        text = args.get("text")
        if not isinstance(text, dict) or "$ref" not in text:
            return args, None
        store = self.store
        if store is None:
            raise BadInput(
                "text $ref needs a store-backed deployment",
                next="pass literal text= instead",
            )
        from precis.runtime.handle_deref import expand_text_reference

        expanded = expand_text_reference(
            text, store=store, chunk_readable=self._chunk_exactly_readable
        )
        if expanded is None:
            return args, None
        dispatch_args = dict(args)
        dispatch_args["text"] = expanded.text
        return dispatch_args, expanded.ack

    def _resolve_content_address(
        self, verb: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        """Probe a bare number once before any legacy address or side-effect path.

        The tool boundary also calls this inside its authenticated request scope,
        before removing wrapper defaults. A resolved kind prevents a second read.
        """
        raw_id = args.get("id")
        if self.hub.copied_database:
            kind = args.get("kind")
            if isinstance(kind, str) and "," not in kind:
                kind = self._expand_kind_code(kind)
                verdict = self.hub.loadabilities.get(kind)
                if verdict is not None and not verdict.loaded:
                    raise Unsupported(
                        f"{kind}: {verdict.reason}", next="use an available kind"
                    )
            if (
                kind is None
                and verb in {"get", "edit", "tag", "link", "delete"}
                and isinstance(raw_id, int | str)
                and not isinstance(raw_id, bool)
                and core_kind_for(None, raw_id) is None
            ):
                from precis.content.handler import probe_record_type

                parsed = (
                    handle_registry.parse(raw_id) if isinstance(raw_id, str) else None
                )
                if parsed is not None:
                    raise Unsupported(
                        f"{parsed[0]}: not on the new layout yet",
                        next="use an available kind and its handle",
                    )
                # The generic probe is also available when no kind is enabled.
                # It never constructs the legacy memory handler or reads refs.
                handler = next(
                    (
                        self.hub.handler_for(k)
                        for k in sorted(core_kinds())
                        if self.hub.handler_for(k) is not None
                    ),
                    None,
                )
                found = (
                    handler.record_type(raw_id)
                    if handler is not None
                    else probe_record_type(
                        self.hub.live_store.pool, raw_id, actor=request_actor
                    )
                )
                if found is not None and core_kind_for(found):
                    return {**args, "kind": found}
                raise Unsupported(
                    f"{found or 'record'}: not on the new layout yet",
                    next="use an available kind and its handle",
                )
            return args
        if (
            args.get("kind") is None
            and verb in {"get", "edit", "tag", "link", "delete"}
            and (
                type(raw_id) is int or (isinstance(raw_id, str) and raw_id.isdecimal())
            )
            and (enabled := core_kinds())
        ):
            handler = self.hub.handler_for(sorted(enabled)[0])
            assert handler is not None
            found = cast("ContentHandler", handler).record_type(raw_id)
            if (kind := core_kind_for(found)) is not None:
                return {**args, "kind": kind}
        return args

    def dispatch_with_status(
        self,
        verb: str,
        args: dict[str, Any],
        *,
        fold: bool = False,
        content_address_resolved: bool = False,
    ) -> tuple[str, bool]:
        # The memory-ablation switches (``PRECIS_BENCH_SWITCHES``) are read
        # here, once per call, and held in a context var for the render and
        # rank code to consult; a value an in-process harness already applied
        # is kept (``precis.bench.switches.seeded``).
        from precis.bench import switches as bench_switches

        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(bench_switches.seeded())
                if verb == "search" and isinstance(args.get("kind"), list):
                    kinds = args["kind"]
                    if not all(isinstance(kind, str) for kind in kinds):
                        raise BadInput(
                            "kind requires names",
                            next='search {"t": ["<kind>", "<kind>"]}',
                        )
                    args = {**args, "kind": ",".join(kinds)}
                if not content_address_resolved:
                    args = self._resolve_content_address(verb, args)
                if (
                    verb == "get"
                    and core_kind_for(args.get("kind"), args.get("id")) is None
                ):
                    args = _check_get_max_bytes(args)
            except PrecisError as exc:
                return self._render_failure(exc), True
            except ValueError as e:
                err = BadInput(
                    str(e),
                    next=f"fix or unset {bench_switches.ENV_VAR} on the server",
                )
                return self._render_failure(err), True
            return self._dispatch_with_status(verb, args, fold=fold)

    def _dispatch_with_status(
        self, verb: str, args: dict[str, Any], *, fold: bool = False
    ) -> tuple[str, bool]:
        # One classification, before any layout branch: a private kind named
        # anywhere in the call owns it, so no Content door reads under a
        # private credential (precis.content.gate.route).
        private, core_kind = content_gate.route(args)
        if private is not None:
            from precis.runtime.private import dispatch_private

            return dispatch_private(self, verb, args, private)
        if core_kind is not None:
            result = self._dispatch_status(verb, args, fold=fold)
            # Feedback uses the cached hit handles, never a ref lookup.
            if (
                not result[1]
                and self.store is not None
                and not self.hub.copied_database
            ):
                search_feedback.record(self.store, current_from_env(), verb, args)
            return result
        if self.hub.copied_database:
            return self._dispatch_status(verb, args, fold=fold)
        if (
            verb != "search"
            or self.store is None
            or search_trace.CURRENT.get() is not None
            or os.environ.get("PRECIS_SEARCH_TRACES", "1").strip().lower()
            in {"0", "off", "false", "no"}
        ):
            original = dict(args)
            result = self._dispatch_status(verb, args, fold=fold)
            if not result[1] and self.store is not None:
                try:
                    search_feedback.record(
                        self.store, current_from_env(), verb, original
                    )
                except Exception:
                    log.debug("search trace feedback unavailable", exc_info=True)
            return result
        try:
            trace = search_trace.SearchTrace()
            token = search_trace.CURRENT.set(trace)
        except Exception:
            log.warning("search trace: collector unavailable", exc_info=True)
            return self._dispatch_status(verb, args, fold=fold)
        original = dict(args)
        try:
            result = self._dispatch_status(verb, args, fold=fold)
            try:
                write_search_trace(self.store, original, trace)
            except Exception:
                log.warning("search trace: attribution failed", exc_info=True)
            return result
        finally:
            trace.closed = True
            search_trace.CURRENT.reset(token)

    def _dispatch_status(
        self,
        verb: str,
        args: dict[str, Any],
        *,
        fold: bool = False,
        batch_child: bool = False,
    ) -> tuple[str, bool]:
        """Run one verb call and report whether it errored.

        Returns ``(body, is_error)``. ``body`` is the same rendered text
        that :meth:`dispatch` returns; ``is_error`` is True when the
        call raised a :class:`PrecisError` or unhandled exception.
        Lets the MCP tool wrapper raise so FastMCP sets the protocol-
        level ``isError`` flag while keeping a single source of truth
        for the rendering. (MCP critic MAJOR — errors silently masked
        as content because ``isError`` was never set.)

        ``fold`` opts into the agent-context result budget, which binds
        only when ``PRECIS_TOOL_RESULT_CONTEXT_BYTES`` is set (gr540851);
        by default a result returns whole up to ``PRECIS_MAX_BODY_BYTES``.
        Agent-serving surfaces pass it explicitly; direct in-process
        callers leave it off. An oversized open-ended result returns a fitted body — head,
        outline, and the targeted-read footer — never a refusal, never a
        continuation cursor; explicit part-reads (a ``~`` selector, a
        list of ids — with or without a view=/extent=, gr676312) skip
        the context cap, and only ``PRECIS_MAX_BODY_BYTES`` bounds them
        unless the caller stated its own ``args={'max_bytes': N}``
        bound (explicit reads only, up to
        ``MAX_STATED_BODY_BYTES``).
        """
        started = time.monotonic()
        from precis._result_budget import (
            DEFAULT_MAX_BODY_BYTES,
            _env_cap,
            fit_result_body,
            read_shape,
            result_context_cap,
        )

        # Trim pasted list-row tails off the address kwargs before
        # anything parses them — a ``~`` selector under the junk still
        # counts as an explicit read for the shape classifier below.
        core_kind = core_kind_for(args.get("kind"), args.get("id"))
        legacy = core_kind is None and not self.hub.copied_database
        id_junk_rewrites = self._strip_id_junk(args) if legacy else []
        # Classified before dispatch — _invoke_handler pops extent=/ring=
        # from args, and the shape is a property of the caller's spelling.
        shape = read_shape(verb, args)
        extras = args.get(_EXTRAS_KEY)
        # ``batch`` is a verb-level search param (gr568808): top-level or
        # nested in ``args=`` (``_dispatch_inner`` hoists it either way —
        # this flag runs before that hoist, so check both spellings).
        memory_batch = (
            legacy
            and verb == "search"
            and (
                args.get("batch") is not None
                or (isinstance(extras, dict) and "batch" in extras)
            )
        )
        with self.hub.request_scope(verb=verb):
            try:
                # Slice scope (td575705 G1): a slice bearer writes only what
                # its role's grant covers. Runs before the verb check so an
                # unknown verb logs would-refuse too; reads always pass. In
                # observe the verdict marks this call's own tool_calls row;
                # in enforce it raises Denied through the PrecisError path so
                # the row records the refusal either way.
                from precis import principal

                scope_verdict = principal.check(self, verb, args)
                if verb not in _VERBS:
                    raise BadInput(
                        f"unknown verb: {verb}",
                        options=list(_VERBS),
                    )
                if id_junk_rewrites:
                    from precis.hints import Hint

                    for slot, original, cleaned in id_junk_rewrites:
                        note = f"{slot} {original!r} read as {cleaned!r}"
                        self.hub.emit_hint(
                            Hint(
                                text=note,
                                topic=f"id.junk.{slot}.{original}",
                                level="info",
                                cooldown=0,
                                required=True,
                                read_text=note,
                            )
                        )
                dispatch_args, deref_ack = (
                    self._dereference_write_args(verb, args) if legacy else (args, None)
                )
                _refuse_envelope_denied_verb(verb, dispatch_args, self.hub)
                _refuse_agent_secrets(verb, dispatch_args, self.hub)
                if batch_child:
                    response = self._dispatch_with_retry(
                        verb, dispatch_args, batch_child=True
                    )
                else:
                    response = self._dispatch_with_retry(verb, dispatch_args)
                if deref_ack is not None:
                    response = replace(response, body=f"{deref_ack}\n{response.body}")
                # gr515633 ask 2: a ``tags=`` that names a categorizer
                # axis silently drops the still-unclassified share of the
                # corpus (the filter is AND/exclusive) — append the
                # coverage note while the axis sits below the
                # filter-ready bar. Best-effort: never fails a search.
                if verb == "search" and not memory_batch and legacy:
                    response = _with_categorizer_filter_notes(self, args, response)
                # Batch children have already rendered their own hints and
                # filter notes. Appending prose would corrupt the envelope.
                body = response.body if memory_batch else self._render(response)
                rendered = body
                if memory_batch:
                    from precis.runtime.memory_batch import fit_memory_batch_body

                    body = fit_memory_batch_body(body, context_limited=fold)
                else:
                    body = fit_result_body(
                        body,
                        verb=verb,
                        kind=args.get("kind"),
                        context_limited=fold,
                        targeted_hint=response.result_budget_hint,
                        read=shape,
                        outline=response.budget_outline,
                        structured_fit=response.budget_fit,
                        suffix=body[len(response.body) :],
                        stated_max_bytes=response.stated_max_bytes,
                        searchable=self._kind_searches(args.get("kind")),
                    )
                budget_fitted = body != rendered
                if (
                    verb == "get"
                    and legacy
                    and self.store is not None
                    and args.get("kind") in (None, "memory")
                    and shape == "single"
                    and args.get("view") in (None, "full", "meta", "body")
                    and args.get("q") is None
                    and not budget_fitted
                ):
                    from precis.runtime.handle_deref import memory_gripe_hint

                    try:
                        hint = memory_gripe_hint(
                            args.get("id"),
                            store=self.store,
                            explicit_kind=args.get("kind"),
                        )
                        if hint is not None:
                            # The optional line never takes space from the read.
                            cap = _env_cap(
                                "PRECIS_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES
                            )
                            if fold:
                                cap = min(cap, result_context_cap())
                            candidate = f"{body}\n{hint}"
                            if len(candidate.encode("utf-8")) <= cap:
                                body = candidate
                    except Exception:
                        log.debug("memory complaint hint skipped", exc_info=True)
                if (
                    verb == "search"
                    and legacy
                    and self.store is not None
                    and args.get("kind") == "memory"
                    and args.get("view") in (None, "index")
                    and response.result_count
                    and not memory_batch
                    and not budget_fitted
                ):
                    # gr564017: recall is where a stale or contradicted node
                    # is first used — the exact-get pointer above never
                    # fires for a session that only searches. One offer per
                    # session, on the default and index listing views only.
                    from precis.runtime.handle_deref import memory_search_gripe_hint

                    try:
                        hint = memory_search_gripe_hint(store=self.store)
                        if hint is not None:
                            # The optional line never takes space from the result.
                            cap = _env_cap(
                                "PRECIS_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES
                            )
                            if fold:
                                cap = min(cap, result_context_cap())
                            candidate = f"{body}\n{hint}"
                            if len(candidate.encode("utf-8")) <= cap:
                                body = candidate
                    except Exception:
                        log.debug("memory search gripe hint skipped", exc_info=True)
                if verb == "get" and self.store is not None and legacy:
                    from precis.runtime.handle_deref import record_exact_read

                    record_exact_read(
                        args.get("id"), store=self.store, explicit_kind=args.get("kind")
                    )
                self._record_tool_call(
                    verb,
                    args,
                    body,
                    False,
                    started,
                    response.result_count,
                    budget_fitted=budget_fitted,
                    scope_verdict=scope_verdict,
                    result_ids=response.result_ids,
                )
                images_sink = _RESPONSE_IMAGES.get()
                if images_sink is not None and response.images:
                    images_sink.extend(response.images)
                return body, False
            except PrecisError as e:
                scrub_upstream(e)
                self._maybe_add_skill_hint(e, verb, args)
                self._maybe_add_schema_drift_hint(e)
                self._maybe_add_kind_skills_hint(e, verb, args)
                body = self._render_failure(e)
                self._record_tool_call(verb, args, body, True, started)
                return body, True
            except Exception as e:
                # F10: full traceback (with SQL fragments, Python
                # signatures, file paths) goes to the server log only.
                # The user-visible body keeps the exception *type* —
                # enough signal for the LLM to recover ("UndefinedTable
                # → run migrations") — but strips the message body that
                # leaks internals. Specific exception classes that have
                # a clean recovery story should be caught upstream and
                # converted to a typed PrecisError (Unavailable,
                # NotFound, etc.) before reaching this fallback.
                log.exception("internal error in %s", verb)
                mapped = map_boundary_exception(e)
                if mapped is not None:
                    self._maybe_add_skill_hint(mapped, verb, args)
                    body = self._render_failure(mapped)
                    self._record_tool_call(verb, args, body, True, started)
                    return body, True
                body = self._render_failure(
                    Internal(
                        f"internal error in {verb}: {type(e).__name__} "
                        "(see server log)",
                        next=self._schema_drift_note(e)
                        or (
                            "this is a server bug — file one gripe naming this "
                            'call; get {"path": "skill/get", "id": "precis-gripe-help"} '
                            "shows the filing shape"
                        ),
                    )
                )
                self._record_tool_call(verb, args, body, True, started)
                return body, True

    def _record_tool_call(
        self,
        verb: str,
        args: dict[str, Any],
        body: str,
        is_error: bool,
        started: float,
        result_count: int | None = None,
        *,
        budget_fitted: bool = False,
        scope_verdict: Any = None,
        result_ids: list[int] | None = None,
    ) -> None:
        """Best-effort tool-call ledger write (migration 0133).

        ``budget_fitted`` marks an ``ok`` row whose body the result
        budget cut to head + outline (``error_type`` carries
        ``tool_ledger.BUDGET_FITTED`` — the roll-up's fit counter).

        ``scope_verdict`` marks an ``ok`` row whose slice-scope check
        returned a would-refuse verdict under ``mcp.slice_scope=observe``
        (``error_type`` carries ``principal.WOULD_REFUSE`` and
        ``error_head`` the verdict's k=v line; wins over BUDGET_FITTED —
        the security mark is what the arming readout mines).

        Fires after the verb has already fully run and its body is
        rendered — the one extra INSERT never gates the caller's
        result, and any failure here (missing table on a pre-0133 DB,
        a bad/absent store, a connection hiccup) is swallowed. A
        logging problem must never break the tool call it measures,
        mirroring :mod:`precis.route_log`'s dark-by-construction rule.

        ``args`` is read, never mutated — by the time this runs,
        ``_dispatch_inner`` has already consumed its own private copy
        (``dict(args)``), so the caller's original top-level kwarg
        names are still exactly what came in. Values reach the ledger
        only through :func:`~precis.tool_ledger.arg_sample`'s bounded,
        masked, credential-key-dropping render (migration 0209) — never
        raw.
        """
        store = self.store
        if store is None:
            return
        try:
            from precis import principal, serve_ledger
            from precis.agentlog import current_from_env, current_source_from_env
            from precis.tool_ledger import (
                BUDGET_FITTED,
                ToolCallRecord,
                _mint_session_key,
                arg_sample,
                current_client,
                error_head,
                next_call_summary,
                record_call,
            )

            error_type: str | None = None
            err_next: tuple[bool, str | None, str | None] = (False, None, None)
            if is_error:
                m = _ERROR_TYPE_RE.match(body)
                error_type = m.group(1) if m else "Unknown"
                # 0325 (gr613469): whether the rendered ack carried a
                # concrete corrected call — error_head only keeps the
                # first line, so this is the ledger's whole next: uptake
                # signal.
                err_next = next_call_summary(body)
            elif scope_verdict is not None:
                error_type = principal.WOULD_REFUSE
            elif budget_fitted:
                error_type = BUDGET_FITTED
            kind = args.get("kind")
            session_id, seq = _mint_session_key()
            # The raw wire arguments (CallToolRequest params.arguments,
            # bound by the wrapper via serve_ledger) say exactly which
            # keys the caller sent — including explicitly-null ones,
            # which the payload can't tell from a defaulted None
            # (gr504415). Without a live MCP request (CLI, tests) the
            # fallback keeps the old rule: None-valued keys are wrapper
            # defaults, not caller input — tools/core.py's put/edit/get
            # pass every declared kwarg defaulted to None, so recording
            # bare key presence would log the same static ~70-key list
            # for every put — useless for arg-shape mining.
            # The server's default, shared without importing the live server.
            from precis.utils.claude_agent import _DEFAULT_MCP_PROFILE

            raw = serve_ledger.current_raw_args()
            input_keys = (
                sorted(str(k) for k in raw)
                if raw is not None
                else sorted(str(k) for k, v in args.items() if v is not None)
            )
            body_bytes = len(body.encode("utf-8", errors="replace"))
            record_call(
                store,
                ToolCallRecord(
                    verb=verb,
                    kind=str(kind) if kind is not None else None,
                    input_keys=input_keys,
                    outcome="error" if is_error else "ok",
                    error_type=error_type,
                    result_count=result_count,
                    # 0304: which refs the body enumerated — the recall
                    # audit's "what did this search surface" answer.
                    result_ids=result_ids,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    agentlog_id=current_from_env(),
                    # The producing JOB ("dream", "plan_tick"), not the model
                    # tier (gr537773) — the tier lives on agentlog.model.
                    source=current_source_from_env(),
                    profile=os.environ.get("PRECIS_MCP_PROFILE", _DEFAULT_MCP_PROFILE),
                    session_id=session_id,
                    seq=seq,
                    result_bytes=body_bytes,
                    # 0297 (gr604903): the same estimate the mcp_call log
                    # line prints, recorded for every dispatch — not just
                    # MCP-surface ones — so tokens-to-first-gold reads off
                    # this table.
                    result_tokens_est=body_bytes // 4,
                    error_head=(
                        error_head(body)
                        if is_error
                        else (
                            f"slice-scope would-refuse {scope_verdict.line()}"
                            if scope_verdict is not None
                            else None
                        )
                    ),
                    arg_sample=arg_sample(args),
                    client=current_client(),
                    error_next_concrete=err_next[0] if is_error else None,
                    error_next_verb=err_next[1],
                    error_next_kind=err_next[2],
                ),
            )
        except Exception:
            log.debug("tool_ledger: _record_tool_call failed", exc_info=True)

    def _maybe_add_schema_drift_hint(self, err: PrecisError) -> None:
        """Append the schema-drift recovery hint to an already-typed error.

        Handlers (and :meth:`_invoke_handler`'s defaulted-kind wrap)
        sometimes re-raise a psycopg schema error inside a
        ``PrecisError`` — the drift note must ride on that envelope
        too, not only on the raw-exception fallback path.
        """
        note = self._schema_drift_note(err)
        if note is None:
            return
        if err.next is None:
            err.next = note
        elif isinstance(err.next, str):
            err.next = [err.next, note]
        else:
            err.next.append(note)

    def _schema_drift_note(self, exc: BaseException) -> str | None:
        """Actionable recovery hint when ``exc`` chains to a
        schema-shape DB error, else ``None``.

        The gr281493 outage family (dozens of duplicate gripes filed
        blind): a long-lived server keeps serving after a deploy
        migrates the DB under it, and every ref-backed verb then dies
        with an opaque ``[error:Internal] … UndefinedColumn (see server
        log)`` — agents can't tell a code bug from "the process is
        stale, restart it". When the exception chain carries
        ``psycopg.errors.UndefinedColumn``/``UndefinedTable``, compare
        the migration head captured at runtime construction
        (:data:`~precis.runtime.core.PrecisRuntime.boot_migration_head`)
        against the live ``_migrations`` ledger and name the real
        recovery. Best-effort: any probe failure (no store, ledger
        query fails, no boot head) returns ``None`` and the generic
        envelope stands.
        """
        try:
            from psycopg.errors import UndefinedColumn, UndefinedTable
        except Exception:  # pragma: no cover — psycopg always present
            return None
        seen: set[int] = set()
        cur: BaseException | None = exc
        found = False
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            if isinstance(cur, (UndefinedColumn, UndefinedTable)):
                found = True
                break
            cur = cur.__cause__ or cur.__context__
        if not found:
            return None

        boot = getattr(self, "boot_migration_head", None)
        store = self.store
        if boot is None or store is None:
            return None
        try:
            with store.pool.connection() as conn:
                row = conn.execute(
                    "SELECT max(version) FROM public._migrations "
                    "WHERE plugin = 'precis'"
                ).fetchone()
            db_head = row[0] if row else None
        except Exception:
            log.debug("schema-drift probe failed", exc_info=True)
            return None
        if db_head is None or db_head == boot:
            return None
        if db_head > boot:
            return (
                f"the database is at migration {db_head} but this server "
                f"process booted with migrations up to {boot} — the process "
                "predates a migration and is serving stale code. Restart "
                "the precis MCP server / worker; no retry will succeed "
                "until then."
            )
        return (
            f"this build ships migration {boot} but the database head is "
            f"{db_head} — the database is behind the code. Run `precis "
            "migrate` (scripts/deploy does this), then retry."
        )

    @staticmethod
    def _apply_bench_switches(args: dict[str, Any]) -> None:
        """Memory-ablation switches (``precis.bench.switches``) on a search.

        ``lexical-only`` / ``semantic-only`` rewrite a hybrid ``mode=`` to
        the existing single-leg mode, so every handler's own lexical /
        semantic path runs (and the lexical-only path never embeds the
        query). With the categorizer layer off a ``tags=`` /
        ``exclude_tags=`` entry naming a categorizer axis is refused — the
        filter would otherwise bring the layer back into the ranking. All-on
        touches nothing.
        """
        from precis.bench import switches as bench_switches

        sw = bench_switches.current()
        if sw.all_on:
            return
        mode = sw.search_mode(args.get("mode"))
        if mode != args.get("mode"):
            args["mode"] = mode
        if not sw.categorizer:
            from precis.categorizers import is_categorizer_tag

            for key in ("tags", "exclude_tags"):
                raw = args.get(key)
                entries = [raw] if isinstance(raw, str) else list(raw or ())
                bad = next((t for t in entries if is_categorizer_tag(t)), None)
                if bad is not None:
                    raise Unsupported(
                        f"{key}={bad!r} names a categorizer axis, and the "
                        "categorizer layer is switched off for this server "
                        f"({bench_switches.ENV_VAR})",
                        next=f"drop {bad!r} from {key}=",
                    )

    @staticmethod
    def _hoist_spray_args(args: dict[str, Any]) -> None:
        """``args={'angle':…,'like':…}`` → top-level ``angle=``/``like=``.

        The angle spray's knobs are verb-level ``search`` params, not a
        kind's ``args=`` keys — no handler's ``search`` accepts them, so
        nested they always died as ``keys ['angle'] not accepted by
        <kind>.search`` (gr501176, gr501177). A caller who nests them
        plainly wants the spray: hoist so the ``_dispatch_angle``
        intercept fires. ``n``/``top_k`` ride along only when a spray
        trigger is present; alone they're legitimately refused by the
        kind's extras gate. Runs before ``_resolve_under`` so the
        under=/angle= refusal sees the hoisted keys too.
        """
        extras = args.get(_EXTRAS_KEY)
        if not isinstance(extras, dict):
            return
        if "angle" not in extras and "like" not in extras:
            return
        for key in ("angle", "like", "n", "top_k"):
            if key in extras:
                args[key] = extras.pop(key)

    @staticmethod
    def _hoist_source_facet_args(args: dict[str, Any]) -> None:
        """``args={'uncited':…,'cited':…,'hubbed':…}`` → top-level.

        The cite facets are dispatcher-consumed search params (resolved
        into ``exclude_ref_ids``/``include_ref_ids`` by
        :meth:`_resolve_source_facets`), never a handler's ``args=``
        keys — nested, they died at the extras whitelist as
        ``keys ['uncited'] not accepted by paper.search`` (gr508686's
        7d ledger). Same hoist as ``under=``/``axis=``/``depth=``
        (:meth:`_resolve_under` pops them out of extras) and the spray
        knobs (:meth:`_hoist_spray_args`). A key present at both levels
        is ambiguous — refuse it rather than pick a winner."""
        extras = args.get(_EXTRAS_KEY)
        if not isinstance(extras, dict):
            return
        for key in ("uncited", "cited", "hubbed", "novel_for"):
            if extras.get(key) is None:
                continue
            if args.get(key) is not None:
                raise BadInput(
                    f"{key}= was passed twice — top-level and inside args=",
                    next=f"pass {key}= once, at the top level",
                )
            args[key] = extras.pop(key)

    @staticmethod
    def _hoist_sort_arg(args: dict[str, Any]) -> None:
        """``args={'sort': …}`` → top-level ``sort=``.

        ``sort=`` is a verb-level ``search`` param — the source-search
        trigger and the numeric browse knob — never a kind's ``args=``
        key (no ``ArgsSpec`` declares it). Nested, it is invisible to
        ``_routes_to_source_search`` and dies at the extras gate as
        ``keys ['sort'] not accepted by <kind>.search`` on every handler
        whose ``search`` doesn't redeclare the forwarded kwarg (job —
        gr593340's 24h ledger — todo, measure, taxon), while the same
        spelling flattens fine on kinds that do. Hoist it like the cite
        facets (:meth:`_hoist_source_facet_args`) so the nested call is
        the top-level call: ``'relevance'``/``'recency'`` fire the
        source-search route, browse sorts reach the handler's ``sort``
        kwarg, and kinds that refuse ``sort=`` refuse it with the same
        error the top-level spelling gets. A ``sort=`` at both levels is
        ambiguous — refuse it rather than pick a winner."""
        extras = args.get(_EXTRAS_KEY)
        if not isinstance(extras, dict) or extras.get("sort") is None:
            return
        if args.get("sort") is not None:
            raise BadInput(
                "sort= was passed twice — top-level and inside args=",
                next="pass sort= once, at the top level",
            )
        args["sort"] = extras.pop("sort")

    @staticmethod
    def _hoist_folder_arg(args: dict[str, Any]) -> None:
        """``args={'folder': …}`` → top-level ``folder=``.

        ``folder=`` is the verb-level ``search`` param the folder-scope
        route reads (``refs.parent_id`` subtree, cross-kind fan-out) —
        never a kind's ``args=`` key. Nested, it missed the route read
        and died at the extras gate as ``keys ['folder'] not accepted by
        <kind>.search`` — the documented
        ``search(kind='draft', q=…, folder='Hardware')`` refused outright
        (td658272). Same hoist as ``sort=`` (:meth:`_hoist_sort_arg`) and
        the cite facets; a ``folder=`` at both levels is ambiguous —
        refuse it rather than pick a winner."""
        extras = args.get(_EXTRAS_KEY)
        if not isinstance(extras, dict) or extras.get("folder") is None:
            return
        if args.get("folder") is not None:
            raise BadInput(
                "folder= was passed twice — top-level and inside args=",
                next="pass folder= once, at the top level",
            )
        args["folder"] = extras.pop("folder")

    def _hoist_memory_handle_scope(self, args: dict[str, Any]) -> None:
        """``search(kind='memory', scope='me123')`` → ``under='me123'``.

        ``scope=`` on memory only picks title vs body, but agents reach for
        it to narrow a search to a hub's subtree — the ``under=`` job (gr688476).
        A memory handle or numeric id in ``scope=`` (top-level or inside ``args=``)
        moves to ``under=`` so the call does what it plainly meant; any other
        value falls through to the handler's own scope check."""
        kind = args.get("kind")
        if (
            not isinstance(kind, str)
            or self._expand_kind_code(kind.strip()) != "memory"
        ):
            return
        extras = args.get(_EXTRAS_KEY)
        holder = args if args.get("scope") is not None else extras
        if not isinstance(holder, dict):
            return
        scope = holder.get("scope")
        if not isinstance(scope, str):
            return
        raw = scope.strip()
        parsed = handle_registry.parse(raw)
        if raw.isascii() and raw.isdecimal():
            scope_id = int(raw)
        elif parsed is not None and parsed[0] == "memory" and not parsed[1]:
            scope_id = parsed[2]
        else:
            return
        for source in (args, extras):
            if not isinstance(source, dict) or source.get("under") is None:
                continue
            under = str(source["under"]).strip()
            parsed_under = handle_registry.parse(under)
            same = (
                under.isascii() and under.isdecimal() and int(under) == scope_id
            ) or parsed_under == ("memory", False, scope_id)
            if not same:
                raise BadInput(
                    "scope= names a memory handle and under= names a different subtree",
                    next="pass the same hub in scope= and under=, or use under= alone",
                )
        holder.pop("scope")
        if isinstance(extras, dict):
            extras.pop("under", None)
        args["under"] = handle_registry.format_handle("memory", scope_id)

    @staticmethod
    def _hoist_fused_args(args: dict[str, Any]) -> None:
        """``args={'queries'/'answers'/'batch': …}`` → the top-level knob.

        ``queries=``/``answers=`` (paper's fused broad retrieval and the
        dated source search's legs) and ``batch=`` (memory's labelled
        multi-search) are verb-level ``search`` params — never a kind's
        ``args=`` key. Nested, ``queries`` died at the extras gate as
        ``keys ['queries'] not accepted by skill.search`` while the same
        spelling flattened fine on paper — three answers to "where does
        queries go" depending on which surface you read (gr568808).
        Hoist like ``sort=``/``folder=`` so the nested call IS the
        top-level call on every kind: kinds that support the knob apply
        it, the rest refuse ``not on <kind> yet``. A knob at both
        levels is ambiguous — refuse it rather than pick a winner."""
        extras = args.get(_EXTRAS_KEY)
        if not isinstance(extras, dict):
            return
        for key in ("queries", "answers", "batch"):
            if extras.get(key) is None:
                continue
            if args.get(key) is not None:
                raise BadInput(
                    f"{key}= was passed twice — top-level and inside args=",
                    next=f"pass {key}= once, at the top level",
                )
            args[key] = extras.pop(key)

    def _dispatch_inner(self, verb: str, args: dict[str, Any]) -> Response:
        """``search(uncited=/cited=/hubbed=...)`` resolution wrapper around
        :meth:`_dispatch_inner_core`.

        Resolves the source facets into merged ``args['exclude_ref_ids']``/
        ``args['include_ref_ids']`` BEFORE any search-shape interception
        branches off, so every retrieval path sees the same filter — then
        prepends the agent-facing note(s) to whatever ``Response`` the core
        method returns, regardless of which internal early-return branch
        produced it. Kept as a thin wrapper (not folded into the core
        method) precisely because there are so many early returns there:
        one wrapping call guarantees the footer is never forgotten on a
        future branch.

        The note is **prepended** so it leads the complete bounded result
        rather than appearing after all hits.
        """
        if verb == "search" and core_kind_for("memory"):
            extras = args.get(_EXTRAS_KEY)
            search_args = {**extras, **args} if isinstance(extras, dict) else args
            if (
                str(search_args.get("view") or "").strip() == "dreamable"
                or "angle" in search_args
                or "like" in search_args
            ):
                cast("AngleMixin", self)._angle_target_kinds(args.get("kind"))
        core_kind = core_kind_for(args.get("kind"), args.get("id"))
        if core_kind is not None:
            return self._dispatch_content(verb, args, kind=core_kind)
        if self.hub.copied_database:
            return self._dispatch_copied(verb, args)
        note: str | None = None
        listing_kinds: tuple[list[str] | None] | None = None
        canon_state = None
        if verb == "search":
            self._apply_bench_switches(args)
            self._hoist_spray_args(args)
            self._hoist_source_facet_args(args)
            self._hoist_sort_arg(args)
            self._hoist_folder_arg(args)
            self._hoist_memory_handle_scope(args)
            # gr568808: the promoted cross-kind knobs (``queries``/
            # ``answers``/``batch``) hoist out of ``args=`` so the
            # nested spelling IS the top-level call — then the batch
            # route itself reads the canonical ``args['batch']``.
            self._hoist_fused_args(args)
            if args.get("batch") is not None:
                from precis.runtime.memory_batch import dispatch_memory_batch

                return dispatch_memory_batch(
                    args,
                    lambda child: self._dispatch_status(
                        "search", child, batch_child=True
                    ),
                )
            # ``q='*'`` is the match-all spelling (gr538071): fold
            # before any routing decision (under= listing,
            # source-search gate) reads it as a real query. The
            # explicit-match-all marker is captured BEFORE the
            # bare-``queries=`` promotion runs: a ``'*'`` the promotion
            # picks from a query list is a query-list entry, folded to
            # no-query like any other leg — not the caller's explicit
            # match-all (gr799613 review).
            explicit_q_star = (
                isinstance(args.get("q"), str) and args["q"].strip() == "*"
            )
            # The promotion decision belongs to dispatch, taken or
            # declined: mark it so the handler's own promotion sites
            # stand down on every dispatched call instead of
            # re-deciding (an omitted kind= defaulted to paper must not
            # promote — the restriction is explicit-single-paper).
            args[_PAPER_QUERIES_DECIDED_KEY] = True
            self._promote_paper_queries(args)
            if explicit_q_star:
                args[_Q_STAR_FOLDED_KEY] = True
            args["q"] = fold_match_all_q(args.get("q"))
            note, listing_kinds = self._resolve_under(args)
            canon_state = self._resolve_canon(args)
        if verb == "search" and (
            args.get("uncited") is not None
            or args.get("cited") is not None
            or args.get("hubbed") is not None
            or args.get("novel_for") is not None
        ):
            self._reject_source_facet_unfiltered_shape(args)
            facet_note = self._resolve_source_facets(args)
            note = "\n".join(n for n in (note, facet_note) if n) or None
        canon_token = canon_bind(canon_state) if canon_state is not None else None
        try:
            if listing_kinds is not None:
                response = self._under_listing(args, listing_kinds[0])
            else:
                response = self._dispatch_inner_core(verb, args)
        finally:
            if canon_token is not None:
                canon_unbind(canon_token)
        if canon_state is not None:
            note = "\n".join(n for n in (note, canon_line(canon_state)) if n)
        if note is not None:
            from dataclasses import replace as _replace

            prefix = f"{note}\n\n"
            fit = response.budget_fit

            def fit_with_note(cap: int) -> str:
                assert fit is not None
                return prefix + fit(cap - len(prefix.encode("utf-8")))

            response = _replace(
                response,
                body=prefix + response.body,
                budget_fit=fit_with_note if fit else None,
            )
        return response

    def copied_cross_kind_kinds(self) -> tuple[str, ...]:
        """Configured core kinds with a registered handler for copied cross-kind search."""
        return tuple(sorted(k for k in core_kinds() if self.hub.handler_for(k)))

    def _dispatch_copied(self, verb: str, args: dict[str, Any]) -> Response:
        """Keep every untyped or unavailable door outside legacy resolution.

        Selected kinds use their native doors for searches as well as reads;
        this avoids legacy facet, tag-only, identifier and introspection probes.
        """
        kind = args.get("kind")
        named = (
            self._expand_kind_code(kind)
            if isinstance(kind, str)
            and "," not in kind
            and kind not in _CROSS_KIND_ALIASES
            else None
        )
        owner = self.hub.handler_for(named) if named is not None else None
        # A handler written for the old route whose get declares a list id
        # takes the list whole, as the old route hands it over: its own batch
        # door validates, dedups and pages it (skill's ``_get_batch``: empty,
        # over-cap, ``max_bytes``). Others are split per id below.
        batch_owner = (
            owner is not None
            and type(owner).legacy_arguments
            and _get_takes_id_list(type(owner))
        )
        if verb == "get" and isinstance(args.get("id"), list) and not batch_owner:
            bodies = []
            for ident in args["id"]:
                try:
                    child = self._resolve_content_address(verb, {**args, "id": ident})
                    child = _batch_member(child)
                    bodies.append(self._dispatch_inner(verb, child).body)
                except PrecisError as error:
                    bodies.append(self._render_failure(error))
            return Response(body="\n\n".join(bodies))
        if (
            isinstance(kind, str)
            and "," not in kind
            and kind not in _CROSS_KIND_ALIASES
        ):
            kind = self._expand_kind_code(kind)
        if verb == "search" and (
            kind is None
            or (isinstance(kind, str) and self._is_cross_kind_request(kind))
        ):
            enabled = self.copied_cross_kind_kinds()
            requested = (
                [self._expand_kind_code(k.strip()) for k in kind.split(",")]
                if isinstance(kind, str) and "," in kind
                else None
            )
            if (
                isinstance(kind, str)
                and kind.strip().lower() == CROSS_KIND_SOURCE_ALIAS
            ):
                requested = list(CROSS_KIND_SOURCE_KINDS)
            selected = [k for k in enabled if requested is None or k in requested]
            unavailable = sorted(
                k
                for k, verdict in self.hub.loadabilities.items()
                if verdict.reason == "not on the new layout yet"
                and (requested is None or k in requested)
            )
            if requested is not None:
                unavailable = sorted(set(requested) - set(enabled))
            if not selected:
                raise Unsupported(
                    f"{', '.join(unavailable) or 'content'}: not on the new layout yet",
                    next="use an available kind",
                )
            responses = [self._dispatch_content(verb, args, kind=k) for k in selected]
            note = (
                f"{', '.join(unavailable)}: not on the new layout yet\n"
                if unavailable
                else ""
            )
            if len(responses) == 1:
                return replace(responses[0], body=note + responses[0].body)
            return Response(body=note + "\n\n".join(r.body for r in responses))
        if kind is None:
            ident = args.get("id")
            parsed = handle_registry.parse(ident) if isinstance(ident, str) else None
            kind = parsed[0] if parsed else None
        handler = self.hub.handler_for(kind) if isinstance(kind, str) else None
        if handler is None or handler.spec.uses_legacy_content:
            raise Unsupported(
                f"{kind or 'content'}: not on the new layout yet",
                next="use an available kind and its handle",
            )
        return self._dispatch_content(verb, args, kind=str(kind))

    def _dispatch_content(
        self, verb: str, args: dict[str, Any], *, kind: str
    ) -> Response:
        """Use Content's vocabulary, resolution and transactional side effects.

        Only the transport's extras envelope is unpacked. In particular no
        legacy facet, view, paging, trust, mention or recall route runs here.
        Content's catch-alls refuse unsupported arguments, including nulls.
        """
        gate = _KIND_GATE.get()
        if gate is not None:
            gate(verb, {**args, "kind": kind})
        handler = self._resolve_handler(kind, verb, raw_id=args.get("id"))
        clean = {key: value for key, value in args.items() if key != "kind"}
        extras = clean.pop(_EXTRAS_KEY, None)
        if extras is not None:
            if not isinstance(extras, dict):
                raise BadInput(
                    "args must be an object", next="pass args as a JSON object"
                )
            duplicates = clean.keys() & extras.keys()
            if duplicates:
                names = ", ".join(sorted(duplicates))
                raise BadInput(f"{names} supplied twice", next=f"supply {names} once")
            clean.update(extras)
        legacy_arguments = type(handler).legacy_arguments
        retired = getattr(type(handler), "retired_call", None)
        found = (
            retired(verb, clean)
            if retired is not None and not legacy_arguments
            else None
        )
        if found is not None:
            # The same refusal the MCP host gives, for in-process and CLI
            # callers that reach the door without it (gr8887968).
            from precis.utils.callform import TOOL, render

            message, fixed = found
            # The corrected call may be on another path (retired_call).
            to = str(fixed.pop("path", f"{kind}/{verb}"))
            raise BadInput(
                f"{kind}/{verb}: {message}",
                next=render(TOOL.get(to.rsplit("/", 1)[-1], verb), to, **fixed),
            )
        if not (verb == "put" and _put_denied()):
            # A run that may not write files with its kind's declared tags
            # only; session default tags would read as the caller's own.
            self._apply_default_tags_policy(handler, verb, clean)
        legacy_eye = (
            legacy_arguments and verb == "get" and clean.get("extent") is not None
        )
        eye = legacy_eye or (
            verb == "get" and clean.get("view") == "fisheye" and core_kind_for(kind)
        )
        method = handler.eye if eye else getattr(handler, verb)
        if eye:
            clean.pop("view", None)
        if legacy_arguments:
            # File navigation is also served through the copied-layout door.
            # Preserve strict argument validation without legacy resolution.
            clean = {key: value for key, value in clean.items() if value is not None}
            method_name = "eye" if legacy_eye else verb
            accepted = _handler_accepted_kwargs(type(handler), method_name)
            declared = (
                handler.ARGS_KEYS.get(verb, frozenset())
                if not legacy_eye
                else frozenset()
            )
            unknown = sorted(
                set(clean)
                - accepted
                - declared
                - _WRAPPER_DEFAULTED_KWARGS.get(verb, frozenset())
            )
            if unknown:
                raise BadInput(
                    f"{kind}.{method_name} does not accept {unknown!r}",
                    options=sorted(accepted | declared),
                    next="drop the unsupported arguments and retry",
                )
            _alias_prose_field(type(handler), verb, kind, clean)
            self._validate_mode(handler, verb, kind, clean)
            args_only = {
                key: clean.pop(key)
                for key in list(clean)
                if key in declared and key not in accepted
            }
            if args_only:
                clean["args"] = {**clean.get("args", {}), **args_only}
        token = IN_FLIGHT_CALL.set((verb, kind, dict(clean)))
        try:
            return method(**clean)
        finally:
            IN_FLIGHT_CALL.reset(token)

    def _promote_paper_queries(self, args: dict[str, Any]) -> None:
        """A bare ``queries=`` on ``kind='paper'`` promotes its first
        usable phrasing to ``q`` (gr799613) — decided once, here, ahead
        of every branch that tests ``q`` (the ``q='*'`` fold, the
        ``under=`` listing, view validation, caps).

        Only the explicit single ``paper`` kind promotes: ``cfp``,
        ``datasheet``, ``paper,paper``, wildcards and an omitted ``kind=``
        (even one dispatch later defaults to paper) keep their queryless
        contract. Any non-blank ``q`` — ``'*'`` included — is never
        replaced (the fold records an explicit match-all in
        :data:`~precis.runtime._shared.Q_STAR_FOLDED_KEY` so the handler's
        own promotion site reads it back). A ``'*'`` *list entry* is not
        an explicit match-all: it is the match-all spelling folded to
        no-query (gr538071), so it can neither take the promoted slot
        nor ride as a leg — promotion skips it, and an all-``'*'`` list
        promotes nothing and keeps the queryless refusal. The leg cap
        binds the list as passed, before blanks and ``'*'`` drop.

        Routes that intercept before the handler and cannot fuse a
        ``queries=`` leg set keep their own contract: promoting there
        would turn a one-leg list into an ordinary ``q=`` the shape
        accepts while a two-leg list still refuses (gr799613 review).
        ``folder=`` runs the q-only cross-kind fan-out, ``view='stubs'``
        filters by metadata ``q=``, ``'chase-queue'``/``'dreamable'`` and
        the ``angle=``/``like=`` spray pick their own seed, the
        ``keywords``/``meta``/``tags``/``flow`` views don't take fused
        legs, ``view='count'`` and the ``title=``/``author=`` byline
        lookup can't express them, ``view='plan'`` only describes the
        route a single leg would take — each refuses a leftover
        ``queries=`` exactly as it refuses a caller-passed one, so it
        sees the list untouched. ``good=True`` joins them: the async
        deep-search campaign submit is not a ranked search, and
        precis-search-help limits this promotion to ranked search — a
        bare ``queries=`` there keeps the campaign's own ``q=``
        requirement (gr799613 review). ``mode='literal'``/
        ``'verbatim'`` join them too: those exact-term modes run one
        single-leg pass in ``search_chunks_multi`` and have nothing to
        fuse, so promoting would rank the first phrasing and silently
        drop the rest — the queryless refusal stands instead
        (gr799613 review).
        """
        kind = args.get("kind")
        k = kind.strip() if isinstance(kind, str) else ""
        if not k or "," in k or self._expand_kind_code(k) != "paper":
            return
        view = str(args.get("view") or "").strip()
        if view in ("status", "ingest"):
            from precis.handlers._paper_search import refuse_diagnostic_queries
            from precis.runtime.search import SearchMixin

            # Refuse before resolving under= or selecting a dated search route.
            refuse_diagnostic_queries(view, SearchMixin._str_list(args.get("queries")))
            return
        q = args.get("q")
        if q is not None and (not isinstance(q, str) or q.strip()):
            return
        extras = args.get(_EXTRAS_KEY)
        nested = extras if isinstance(extras, dict) else {}
        if (
            args.get("folder") is not None
            or "angle" in args
            or "like" in args
            or args.get("title") is not None
            or args.get("author") is not None
            # good=True is the async deep-search campaign submit, not a
            # ranked search — precis-search-help limits the bare-queries=
            # promotion to ranked search, so the campaign keeps its q=
            # requirement and refuses the list exactly as before.
            or bool(args.get("good"))
            or bool(nested.get("good"))
            # literal/verbatim run a single-leg pass with nothing to
            # fuse — promoting would silently drop every leg after the
            # first, so the queryless refusal stands (gr799613 review).
            or str(args.get("mode") or nested.get("mode") or "").strip().lower()
            in ("literal", "verbatim")
            or view
            in (
                "count",
                "stubs",
                "chase-queue",
                "dreamable",
                "keywords",
                "meta",
                "tags",
                "flow",
                # The plan renderer describes the route one leg would
                # take and runs no ranking — promoting a one-entry list
                # there would pass its unapplied-argument check while a
                # two-entry list still refused (gr799613 review).
                "plan",
            )
        ):
            return
        raw = args.get("queries")
        if raw is None:
            return
        from precis.handlers._paper_search import _BROAD_LEG_CAP
        from precis.runtime.search import SearchMixin

        # The leg cap binds the caller's raw list — count it before any
        # blank/'*' drop, so a list padded past the cap with blanks (or
        # star spellings) still trips it instead of slipping the bound
        # as a shorter usable list (gr799613 review).
        n = SearchMixin._raw_leg_count(raw)
        if n > _BROAD_LEG_CAP:
            raise BadInput(
                f"queries= has {n} entries, max {_BROAD_LEG_CAP}",
                next="pass up to 8 distinct rephrasings; merge the rest",
            )
        # A '*' entry is the match-all spelling, folded to no-query
        # (gr538071) — it can't carry a leg any more than a blank can.
        legs = [s for s in SearchMixin._str_list(raw) if s != "*"]
        if not legs:
            return
        args["q"] = legs[0]
        args["queries"] = legs[1:] or None

    def _resolve_canon(self, args: dict[str, Any]) -> CanonState | None:
        """``args={'canon': True}`` → the resolved pre-pass (gr548267), or
        ``None`` when canon is off. Pops the key either way so the kind's
        extras whitelist never sees it; refuses an exact-term ``mode=``."""
        if not pop_canon_flag(args):
            return None
        refuse_exact_mode(args.get("mode"))
        return resolve_canon(self.hub, args.get("q"))

    def _resolve_under(
        self, args: dict[str, Any]
    ) -> tuple[str | None, tuple[list[str] | None] | None]:
        """One ``under=`` on search; the target picks the tree.

        * a taxon (``tn42``, ``taxon:42``, a path like ``technique/afm``,
          or a list of them) → refs with an ``instance-of`` link into the
          node's subtree (a list intersects; ``axis=``/``depth=`` shape the
          walk; see :mod:`precis.runtime.under_facet`);
        * any other handle (``me5``, ``kind:id``) → the descendants of that
          ref on the ``part-of`` / ``contains`` tree (``depth=1`` = direct
          members). The folder scope (``folder=``) walks ``refs.parent_id``
          instead and is untouched.

        Both resolve into ``args['include_ref_ids']`` — the channel every
        retrieval path reads — by intersection with any earlier facet,
        exactly as ``cited=`` does. A kind whose handler sets
        ``owns_under`` (todo, taxon) keeps its own ``under=``; a cross-kind
        search with a non-taxon target leaves ``under=`` alone.

        Returns ``(note, listing)``: ``listing`` is ``(kinds,)`` when a
        taxon ``under=`` has no ``q=`` and the caller should list the set
        newest first (:meth:`_under_listing`), else ``None``."""
        kind = args.get("kind")
        k = kind.strip() if isinstance(kind, str) else ""
        cross = not k or k in ("*", "all") or "," in k
        if not cross:
            handler = self.hub.handler_for(self._expand_kind_code(k))
            if handler is not None and handler.owns_under:
                return None, None  # this kind defines its own under=/depth=
        extras = args.get(_EXTRAS_KEY)
        sources = [args, extras] if isinstance(extras, dict) else [args]

        def _peek(name: str) -> Any:
            for src in sources:
                if src.get(name) is not None:
                    return src[name]
            return None

        under = _peek("under")
        taxon = under is not None and self._under_is_taxon(under)
        if taxon:
            from precis.bench import switches as bench_switches

            if not bench_switches.current().categorizer:
                raise Unsupported(
                    "a taxon under= is a categorizer-layer match, and that "
                    f"layer is switched off for this server ({bench_switches.ENV_VAR})",
                    next="drop under=, or search with the layer on",
                )
        if cross and not taxon:
            return None, None  # each handler's own under= (if any) stays put
        if taxon and "," in k:
            owners = [
                x.strip()
                for x in k.split(",")
                if getattr(
                    self.hub.handler_for(self._expand_kind_code(x.strip())),
                    "owns_under",
                    False,
                )
            ]
            if owners:
                raise BadInput(
                    f"kind={owners[0]!r} has its own under=; a taxon under= "
                    "cannot share a kind list with it",
                    next=f"search kind={owners[0]!r} on its own, or drop it from kind=",
                )
        for src in sources:
            for key in ("under", "depth", "axis"):
                if src.get(key) is not None:
                    args[key] = src.pop(key)
        under = args.pop("under", None)
        depth = args.pop("depth", None)
        axis = args.pop("axis", None)
        if under is not None or depth is not None or axis is not None:
            self._note_channel_value(args, "include_ref_ids")
            for _k, _v in (("under", under), ("depth", depth), ("axis", axis)):
                if _v is not None:
                    self._note_facet_origin(args, "include_ref_ids", _k, _v)
        if under is None:
            if depth is not None or axis is not None:
                raise BadInput(
                    f"{'depth' if depth is not None else 'axis'}= needs under=",
                    next='search {"t": "memory", "q": "…", "under": "me5", "depth": 1}',
                )
            return None, None
        n_depth: int | None = None
        if depth is not None:
            try:
                n_depth = int(depth)
            except (TypeError, ValueError):
                n_depth = 0
            if isinstance(depth, bool) or n_depth < 1:
                raise BadInput(
                    f"depth= must be a positive integer, got {depth!r}",
                    next="depth=1 lists direct members; omit it for the whole subtree",
                )
        view = str(args.get("view") or "").strip()
        if (
            view in ("dreamable", "stubs", "chase-queue")
            or "angle" in args
            or "like" in args
        ):
            raise Unsupported(
                "under= is not supported with view=/angle=/like= — that search "
                "shape picks its own seed and target set",
                next='search {"t": "finding", "q": "...", "under": "technique/afm"}',
            )
        kinds = (
            None
            if k in ("", "*", "all")
            else [self._expand_kind_code(x.strip()) for x in k.split(",")]
        )
        bad_kinds = sorted(set(kinds or ()) & _UNCITED_UNSUPPORTED_KINDS)
        if bad_kinds:
            raise Unsupported(
                f"under= is not supported for kind={bad_kinds[0]!r} — its search "
                "has no include-by-ref_id wiring",
                next="drop that kind from kind=, or search a kind that has one",
            )
        store = self.store
        if store is None:
            raise Unsupported("under= needs a store-backed deployment")
        if taxon:
            return self._resolve_under_taxon(args, under, axis, n_depth, kinds)
        if axis is not None:
            raise BadInput(
                f"axis= applies only when under= is a taxon, not {under!r}",
                next="drop axis=, or under='tn42' to walk a taxon subtree",
            )
        from precis.utils import handle_registry

        raw = str(under).strip()
        resolved = store.resolve_handle(raw)
        ref_id = int(resolved.ref_id) if resolved is not None else None
        if ref_id is None:
            try:
                from precis.utils.link_target import (
                    canonical_python_target,
                    parse_link_target,
                )

                ref_id = parse_link_target(
                    canonical_python_target(raw, hub=self.hub), store=store
                ).ref_id
            except PrecisError:
                ref_id = None
        if ref_id is None:
            raise NotFound(
                f"under={raw!r} resolves to no live ref",
                next=UNDER_NEXT,
            )
        below = store.part_of_descendants(ref_id, depth=n_depth)
        self._intersect_include_ref_ids(args, below)
        # Re-hand the caller's under=/depth= spelling to a search handler
        # that declares them (memory's index listing) — the include filter
        # above already applied them; the handler only re-renders the
        # spelling in its next-page hint (gr538490).
        if kinds is not None and len(kinds) == 1:
            h = self.hub.handler_for(kinds[0])
            if h is not None:
                accepted = self._accepted_kwargs(h.search)
                if "under" in accepted:
                    args["under"] = under
                if "depth" in accepted and depth is not None:
                    args["depth"] = depth
        name = handle_registry.try_format(
            resolved.kind if resolved is not None else "memory", ref_id
        )
        n = len(below)
        scope = "direct members" if n_depth == 1 else "descendants"
        return f"_(under={name or raw}: restricted to {n} {scope} on part-of)_", None

    def _under_is_taxon(self, under: Any) -> bool:
        """Whether an ``under=`` target names a taxon node (→ instance-of
        members) rather than another ref (→ part-of descendants). A list
        is always taxa (it intersects; each entry is checked on resolve).
        A bare string that is no handle is a taxon path."""
        if isinstance(under, (list, tuple)):
            return True
        if self.hub.handler_for("taxon") is None:
            return False
        from precis.utils import handle_registry

        raw = str(under).strip()
        store = self.store
        resolved = store.resolve_handle(raw) if store is not None else None
        if resolved is not None:
            return bool(resolved.kind == "taxon")
        if ":" in raw:
            return raw.split(":", 1)[0] == "taxon"
        if raw.isdigit():
            return store is not None and (
                store.get_ref(kind="taxon", id=int(raw)) is not None
            )
        parsed = handle_registry.parse(raw)
        if parsed is not None:
            return bool(parsed[0] == "taxon")
        return True

    def _resolve_under_taxon(
        self,
        args: dict[str, Any],
        under: Any,
        axis: Any,
        depth: int | None,
        kinds: list[str] | None,
    ) -> tuple[str, tuple[list[str] | None] | None]:
        from precis.runtime.under_facet import resolve_under

        q = args.get("q")
        has_q = q is not None and bool(str(q).strip())
        extras = args.get(_EXTRAS_KEY)
        if not has_q:
            # The newest-first listing honours only include/exclude_ref_ids;
            # refuse the narrowing args it cannot apply rather than drop them.
            # ``queries=`` lands here only when nothing usable promoted (an
            # all-``'*'``/all-blank list) — a real phrasing took the ``q=``
            # slot upstream and ranks (gr799613 review: the listing used
            # to answer and silently drop the list). No-op values keep the
            # listing: ``good=False`` is the default, and an empty or
            # all-blank/all-``'*'`` leg list carries nothing to fuse, so
            # the listing honours it by ignoring it — same tolerance the
            # read-state listing door applies. A list with at least one
            # usable leg, and a real ``good=True`` submit, still refuse.
            for name in (
                "since",
                "until",
                "sort",
                "tag",
                "tags",
                "kinds",
                "status",
                "folder",
                "scope",
                "mode",
                "view",
                "queries",
                "answers",
                "good",
            ):
                value = args.get(name)
                nested_value = extras.get(name) if isinstance(extras, dict) else None
                if value is None and nested_value is None:
                    continue
                if name == "good":
                    if not value and not nested_value:
                        continue
                elif name in ("queries", "answers") and not (
                    _has_usable_leg(value) or _has_usable_leg(nested_value)
                ):
                    continue
                raise BadInput(
                    f"{name}= is not applied to an under= listing without q=",
                    next=f"add q= to use {name}=, or drop {name}=",
                )
        note, ids = resolve_under(self.hub, under, axis=axis, depth=depth)
        self._intersect_include_ref_ids(args, set(ids))
        return note, (None if has_q else (kinds,))

    def _under_listing(self, args: dict[str, Any], kinds: list[str] | None) -> Response:
        """Newest-first page of a taxon ``under=`` set when no ``q=`` ranks it."""
        from precis.utils import handle_registry

        store = self.store
        assert store is not None  # checked in _resolve_under
        ids = set(args.get("include_ref_ids") or ())
        exclude = args.get("exclude_ref_ids")
        if exclude:
            ids -= set(exclude)
        page_size = int(args.get("page_size") or 10)
        page = max(1, int(args.get("page") or 1))
        rows, total = store.list_refs_newest(
            sorted(ids), kinds=kinds, limit=page_size, offset=(page - 1) * page_size
        )
        lines = [f"{total} instance{'s' if total != 1 else ''}, newest first"]
        if total > page_size:
            lines[0] += f" (page {page}; add q= to rank, or narrow with status=/tags=)"
        for rid, kd, title in rows:
            lines.append(f"{handle_registry.format_handle(kd, rid)} {title}".rstrip())
        return Response(body="\n".join(lines))

    def _reject_source_facet_unfiltered_shape(self, args: dict[str, Any]) -> None:
        """Refuse ``uncited=``/``cited=``/``hubbed=``/``novel_for=`` on the
        search shapes that :meth:`_dispatch_inner_core` intercepts and
        returns from *before* any
        ``exclude_ref_ids``/``include_ref_ids`` is consulted.

        ``view='dreamable'``, ``view='chase-queue'`` and
        the ``angle=``/``like=`` spray each pick their own seed and target
        set and never read ``exclude_ref_ids``/``include_ref_ids`` — and
        their default target set includes ``paper``, the very kind these
        facets are built from. Left alone they would return fully
        unfiltered hits *underneath a note claiming a filter ran*, which is
        worse than no feature at all: the note actively attests that a
        filter ran. A caller cannot see the difference from the output, so
        this must fail loudly. Same stance as the ``UNCITED_UNSUPPORTED_KINDS``
        guard, for the same reason.
        """
        facets = [
            f
            for f in ("uncited", "cited", "hubbed", "novel_for")
            if args.get(f) is not None
        ]
        if not facets:
            return
        view = str(args.get("view") or "").strip()
        shape = (
            view
            if view in ("dreamable", "chase-queue")
            else "angle="
            if "angle" in args
            else "like="
            if "like" in args
            else None
        )
        if shape is None:
            return
        facet_desc = "/".join(f"{f}=" for f in facets)
        raise Unsupported(
            f"{facet_desc} is not supported with {shape} — that search "
            "shape picks its own seed and target set and has no "
            "exclude/include-by-ref_id wiring",
            next=(
                f"drop {facet_desc}, or use a plain "
                + render_verb("search", None, q="<q>", **{facets[0]: f"<{facets[0]}>"})
                + " which filters across every citeable kind"
            ),
        )

    @staticmethod
    def _note_facet_origin(
        args: dict[str, Any], channel: str, key: str, value: Any
    ) -> None:
        """Record that ``key=value`` was rewritten into ``channel``.

        ``uncited=``/``cited=``/``hubbed=``/``under=`` resolve into
        ``args['exclude_ref_ids']``/``args['include_ref_ids']`` and are
        popped — the record lets ``SearchMixin._search_call_text``
        re-render the caller's own keys in ``next=`` hints instead of
        leaking the resolved ref-id lists. A caller-supplied channel
        key (``exclude_ref_ids=``) is itself recorded as an origin the
        first time dispatch rewrites it, so the hint still names the
        value the caller actually passed.
        """
        origins = args.setdefault(_RESOLVED_FACETS_KEY, {})
        origins.setdefault(channel, []).append((key, value))

    def _note_channel_value(self, args: dict[str, Any], channel: str) -> None:
        origins = args.setdefault(_RESOLVED_FACETS_KEY, {})
        if channel not in origins and channel in args:
            origins[channel] = [(channel, args[channel])]

    def _resolve_source_facets(self, args: dict[str, Any]) -> str | None:
        """Resolve ``uncited=``/``cited=``/``hubbed=`` into
        ``args['exclude_ref_ids']``/``args['include_ref_ids']``, in that
        order, and return the combined agent-facing note (``None`` when no
        facet was present).

        ``cited=`` and ``uncited=`` are mutually exclusive (one asks for
        the closure excluded, the other for the closure alone) — raises
        ``BadInput`` when both are present. ``hubbed=`` composes with
        either: ``hubbed=True`` intersects into ``include_ref_ids`` (both
        restrictions must hold), ``hubbed=False`` unions into
        ``exclude_ref_ids`` (either exclusion drops the hit).
        """
        if args.get("cited") is not None and args.get("uncited") is not None:
            raise BadInput(
                "cited= and uncited= are mutually exclusive",
                next=(
                    "pass cited=<draft> to restrict to already-cited sources, "
                    "or uncited=<draft> to exclude them — not both"
                ),
            )
        notes: list[str] = []
        if args.get("uncited") is not None:
            notes.append(self._resolve_uncited_exclude(args))
        if args.get("cited") is not None:
            notes.append(self._resolve_cited_include(args))
        if args.get("hubbed") is not None:
            notes.append(self._resolve_hubbed_facet(args))
        if args.get("novel_for") is not None:
            notes.append(self._resolve_novel_for_exclude(args))
        return "\n".join(notes) if notes else None

    def _resolve_uncited_exclude(self, args: dict[str, Any]) -> str:
        """Resolve ``search(uncited=<draft>)`` into
        ``args['exclude_ref_ids']``.

        Pops the raw ``uncited=`` token, replaces it with a merged, sorted
        ``list[int]`` under ``exclude_ref_ids`` — the exact channel every
        retrieval path (source-search, cross-kind, single-kind) reads, so
        the filter can't drift between paths. The exclusion set is
        :func:`precis.backfill.candidates.draft_cited_ref_ids`: every
        source the draft directly cites, plus a cited claim hub's
        evidence-**supporter** papers (originators+corroborators; a
        contradicting paper keeps surfacing). Raises when ``uncited=``
        doesn't resolve to a live draft — must never silently degrade to
        an empty exclusion set, which would make every hit look "new".

        Returns the agent-facing note reporting how many refs were
        excluded.
        """
        from precis.backfill.candidates import draft_cited_ref_ids, resolve_draft_ref_id
        from precis.utils import handle_registry

        token = args.pop("uncited")
        store = self.store
        if store is None:
            raise Unsupported("uncited= needs a store-backed deployment")
        draft_ref_id = resolve_draft_ref_id(store, str(token))
        cited = draft_cited_ref_ids(store, draft_ref_id)
        self._note_channel_value(args, "exclude_ref_ids")
        self._note_facet_origin(args, "exclude_ref_ids", "uncited", token)
        merged: set[int] = set(args.get("exclude_ref_ids") or ())
        merged |= cited
        args["exclude_ref_ids"] = sorted(merged)
        handle = (
            handle_registry.try_format("draft", draft_ref_id) or f"draft:{draft_ref_id}"
        )
        n = len(cited)
        return (
            f"_(uncited={handle}: {n} already-cited source{'s' if n != 1 else ''} "
            "excluded)_"
        )

    def _resolve_cited_include(self, args: dict[str, Any]) -> str:
        """Resolve ``search(cited=<draft>)`` into ``args['include_ref_ids']``
        — the inclusion mirror of :meth:`_resolve_uncited_exclude`: same
        closure (:func:`~precis.backfill.candidates.draft_cited_ref_ids`),
        same non-draft/unresolvable rejection, but restricts hits to the
        closure instead of dropping it.

        Intersects into any ``include_ref_ids`` a prior facet in this same
        call already set (today only :meth:`_resolve_hubbed_facet` could
        run first, but it's resolved after ``cited=`` — see
        :meth:`_resolve_source_facets` — so this is future-proofing, not
        live behaviour): two inclusion restrictions must both hold, not
        either. An empty closure sets ``include_ref_ids = []`` — ANY(ARRAY[])
        matches nothing, which is correct: "restricted to 0 already-cited
        sources" must return zero hits, not fall through unfiltered.
        """
        from precis.backfill.candidates import draft_cited_ref_ids, resolve_draft_ref_id
        from precis.utils import handle_registry

        token = args.pop("cited")
        store = self.store
        if store is None:
            raise Unsupported("cited= needs a store-backed deployment")
        draft_ref_id = resolve_draft_ref_id(store, str(token))
        cited = draft_cited_ref_ids(store, draft_ref_id)
        self._note_channel_value(args, "include_ref_ids")
        self._note_facet_origin(args, "include_ref_ids", "cited", token)
        self._intersect_include_ref_ids(args, cited)
        handle = (
            handle_registry.try_format("draft", draft_ref_id) or f"draft:{draft_ref_id}"
        )
        n = len(cited)
        return (
            f"_(cited={handle}: restricted to {n} already-cited "
            f"source{'s' if n != 1 else ''})_"
        )

    def _resolve_hubbed_facet(self, args: dict[str, Any]) -> str:
        """Resolve ``search(kind='paper', hubbed=True|False)`` into
        ``args['include_ref_ids']``/``args['exclude_ref_ids']``.

        Paper-only (single ``kind='paper'`` — cross-kind fan-out is out of
        scope: the hubbed set is paper ref_ids only, so composing it into
        the shared exclude/include channel for every fanned-out kind would
        either be a harmless no-op (exclude) or silently zero out every
        non-paper kind's hits (include) — neither is what an agent asking
        for ``hubbed=`` on a mixed fan-out would expect). Raises
        ``BadInput`` naming the offending ``kind=`` otherwise.

        ``hubbed=True`` intersects the corpus-wide hubbed-paper set
        (:func:`~precis.backfill.candidates.hubbed_paper_ref_ids`, one
        query) into ``include_ref_ids``; ``hubbed=False`` unions it into
        ``exclude_ref_ids``.
        """
        hubbed = args.pop("hubbed")
        if not isinstance(hubbed, bool):
            raise BadInput(
                f"hubbed= must be a boolean, got {hubbed!r}",
                next='search {"t": "paper", "q": "...", "hubbed": true} or "hubbed": false',
            )
        kind = args.get("kind")
        resolved_kind = self._expand_kind_code(str(kind)) if kind is not None else None
        if (
            resolved_kind != "paper"
            and str(args.get("view") or "").strip() == "stubs"
            and (kind is None or str(kind).strip().lower() in _CROSS_KIND_ALIASES)
        ):
            # ``search(view='stubs')`` with no kind (or a wildcard
            # spelling) IS the paper stub backlog — the view resolves it
            # the same way — so ``hubbed=`` applies there too (gr608580).
            resolved_kind = "paper"
        if resolved_kind != "paper":
            raise BadInput(
                f"hubbed= is only supported on the paper kind, got {kind!r}",
                next='search {"t": "paper", "q": "...", "hubbed": true}',
            )
        store = self.store
        if store is None:
            raise Unsupported("hubbed= needs a store-backed deployment")
        from precis.backfill.candidates import hubbed_paper_ref_ids

        hubbed_ids = hubbed_paper_ref_ids(store)
        is_true = hubbed
        n = len(hubbed_ids)
        if is_true:
            self._note_channel_value(args, "include_ref_ids")
            self._note_facet_origin(args, "include_ref_ids", "hubbed", hubbed)
            self._intersect_include_ref_ids(args, hubbed_ids)
            return f"_(hubbed=true: restricted to {n} hubbed paper{'s' if n != 1 else ''})_"
        self._note_channel_value(args, "exclude_ref_ids")
        self._note_facet_origin(args, "exclude_ref_ids", "hubbed", hubbed)
        merged: set[int] = set(args.get("exclude_ref_ids") or ())
        merged |= hubbed_ids
        args["exclude_ref_ids"] = sorted(merged)
        return f"_(hubbed=false: {n} hubbed paper{'s' if n != 1 else ''} excluded)_"

    def _resolve_novel_for_exclude(self, args: dict[str, Any]) -> str:
        """Resolve ``search(args={'novel_for': <scope>})`` into
        ``args['exclude_ref_ids']`` — the novelty leg (gr662069,
        spec me626852).

        ``<scope>`` is a memory-or-question handle (any live ref — a quest
        works for the lit-search consumer, gr592951). Sources carrying a
        *valid* ``not-useful`` ``considered`` verdict for that scope are
        merged into the shared exclusion channel every retrieval leg
        reads, so a judged-out candidate never resurfaces for the same
        question while staying reachable for every other scope. Verdicts
        whose scope or source changed since judgment are NOT excluded —
        they are reported as reopened for reconsideration, as are
        ``edge-lost`` judgments whose ``considered`` edge died in a
        chunk-replacement cascade — and ``depth='none'`` rows are
        acquisition markers, never exclusions.
        Refuses (never silently unfiltered) when the scope doesn't
        resolve, so a typo can't make judged-out hits look "new".
        """
        from precis.store._consideration_ops import CONSIDERATION_LEDGER_KINDS
        from precis.utils import handle_registry
        from precis.utils.link_target import (
            canonical_python_target,
            parse_link_target,
        )

        token = args.pop("novel_for")
        store = self.store
        if store is None:
            raise Unsupported("novel_for= needs a store-backed deployment")
        try:
            scope = parse_link_target(
                canonical_python_target(str(token), hub=self.hub), store=store
            )
        except PrecisError as exc:
            raise BadInput(
                f"novel_for={token!r} does not resolve to a live scope ref ({exc})",
                next='pass a memory/question handle, e.g. "novel_for": "me<N>"',
            ) from exc
        found = store.consideration_exclusions(scope.ref_id)
        self._note_channel_value(args, "exclude_ref_ids")
        self._note_facet_origin(args, "exclude_ref_ids", "novel_for", token)
        merged: set[int] = set(args.get("exclude_ref_ids") or ())
        merged |= found.excluded
        args["exclude_ref_ids"] = sorted(merged)
        scope_handle = (
            handle_registry.try_format(scope.kind, scope.ref_id)
            or f"{scope.kind}:{scope.ref_id}"
        )
        parts = [
            f"{len(found.excluded)} considered-not-useful "
            f"source{'s' if len(found.excluded) != 1 else ''} excluded"
        ]
        shown = [
            handle_registry.try_format(v.dst_kind, v.dst_ref_id)
            or f"{v.dst_kind}:{v.dst_ref_id}"
            for v in found.verdicts
            if v.verdict == "not-useful" and v.valid
        ][:5]
        if shown:
            parts[0] += f" ({', '.join(shown)})"
        if found.stale:
            stale_handles = ", ".join(
                (
                    handle_registry.try_format(v.dst_kind, v.dst_ref_id)
                    or f"{v.dst_kind}:{v.dst_ref_id}"
                )
                + f" — {v.stale}"
                for v in found.stale[:3]
            )
            parts.append(
                f"{len(found.stale)} verdict"
                f"{'s' if len(found.stale) != 1 else ''} stale — "
                f"reconsider ({stale_handles})"
            )
        if found.needs_text:
            parts.append(
                f"{len(found.needs_text)} awaiting text (acquisition, not rejection)"
            )
        inspect_hint = (
            f"{render_verb('get', scope.kind, id=scope_handle, view='considerations')}"
            if scope.kind in CONSIDERATION_LEDGER_KINDS
            else f"{render_verb('get', scope.kind, id=scope_handle, view='links', rel='considered', direction='out')}"
        )
        return (
            f"_(novel_for={scope_handle}: {'; '.join(parts)} — "
            f"inspect: {inspect_hint})_"
        )

    @staticmethod
    def _intersect_include_ref_ids(args: dict[str, Any], ids: set[int]) -> None:
        """Merge ``ids`` into ``args['include_ref_ids']`` by intersection —
        two inclusion restrictions in the same call must both hold. Sets it
        fresh (sorted) when no prior facet touched the channel yet."""
        existing = args.get("include_ref_ids")
        merged = set(ids) if existing is None else set(existing) & set(ids)
        args["include_ref_ids"] = sorted(merged)

    def _refuse_superseded_delete(self, args: dict[str, Any]) -> None:
        """Require an explicit survivor address before any destructive redirect.

        Check every original address before normalization (and before a batch
        can write). Same-row kind conversions are not merges.
        """
        if self.store is None:
            return
        identifiers = args.get("id")
        for ident in (
            identifiers if isinstance(identifiers, (list, tuple)) else [identifiers]
        ):
            if not isinstance(ident, str):
                continue
            raw = ident.strip()
            prefix, sep, rest = raw.partition(":")
            if sep and prefix in self.hub.kinds:
                raw = rest
            if raw.startswith("§"):
                raw = raw[1:]
            base = handle_registry.normalize(re.split(r"[~/]", raw, maxsplit=1)[0])
            parsed = handle_registry.parse(base)
            if parsed is None or parsed[1]:
                continue
            resolved = self.store.resolve_handle(base)
            if resolved is not None:
                self._check_delete_redirect(base, resolved)

    @staticmethod
    def _check_delete_redirect(original: str, resolved: ResolvedHandle) -> None:
        """Check the exact resolution that would rewrite the delete target."""
        parsed = handle_registry.parse(original)
        if (
            parsed is not None
            and resolved.redirected_from is not None
            and resolved.ref_id != parsed[2]
        ):
            survivor = handle_registry.format_handle(resolved.kind, resolved.ref_id)
            raise BadInput(
                f"{original} was merged into {survivor}; delete requires the survivor's handle",
                next=f"{render_verb('delete', resolved.kind, id=survivor)}",
            )

    def _dispatch_inner_core(self, verb: str, args: dict[str, Any]) -> Response:
        """Orchestrate one verb call.

        Three responsibilities, each delegated to a helper:
          1. Cross-kind fan-out (``kind='*'`` / comma-list).
          2. Single-kind resolution including ``kind=`` defaulting
             for ``search`` calls that omit it.
          3. Handler invocation with extras whitelist + defaulted-kind
             error annotation.
        """
        if verb == "get" and args.get("kind") is None:
            mixed = self._dispatch_mixed_get(args)
            if mixed is not None:
                return mixed
        # D1: accept URI-style ``id='kind:slug[~sel]'`` on input. Extract
        # the kind prefix into ``args['kind']`` (if not already set) and
        # leave the unprefixed identifier in ``args['id']``. Validation
        # that any explicit ``kind=`` matches the prefix lives in the
        # helper. Output stays kind-explicit — this is an *input*
        # convenience that mirrors the canonical ``kind:identifier``
        # grammar already used by ``link=`` / ``unlink=``.
        if verb == "delete":
            self._refuse_superseded_delete(args)
        if verb == "get" and args.get("view") == "audit":
            kind = args.get("kind")
            if kind is None:
                address = str(args.get("id") or "")
                prefix, sep, _ = address.partition(":")
                parsed = handle_registry.parse(address)
                if sep and prefix.strip() == "memory":
                    kind = "memory"
                elif parsed is not None and not parsed[1]:
                    kind = parsed[0]
            if kind == "memory":
                # The tombstone must survive both numeric and handle routing.
                args["view"] = "retired"
        pre_kind = args.get("kind")
        self._maybe_split_prefixed_id(args, verb=verb)
        gate = _KIND_GATE.get()
        if gate is not None and pre_kind is not None and args.get("kind") != pre_kind:
            gate(verb, args)
        if verb == "get" and not _wants_retired_view(args):
            pre_redirect = (args.get("kind"), args.get("id"))
            self._redirect_retired_memory(args)
            # A tombstone's successor can live in another kind (md, python,
            # a converted handle): re-judge the capability allow-list on it.
            if gate is not None and (args.get("kind"), args.get("id")) != pre_redirect:
                gate(verb, args)
        redirect_note = args.pop("_memory_redirect_note", None)
        response = self._dispatch_resolved_kind(verb, args)
        if redirect_note is not None:
            response = replace(response, body=f"{redirect_note}\n{response.body}")
        return response

    def _dispatch_resolved_kind(self, verb: str, args: dict[str, Any]) -> Response:
        """Dispatch after address routing, keeping redirect receipts on every read."""
        kind = args.pop("kind", None)

        # Broad usability pass 2026-05-30 (#6): when an agent passes a
        # tag-shaped string as ``q=`` with no ``tags=`` filter, the
        # semantic search is statistically guaranteed to drown the
        # intended tagged refs in unrelated paper hits. Catch the
        # likely intent at the boundary and emit a deduplicated tip.
        if verb == "search":
            self._maybe_hint_tag_shaped_q(args)

        # Focus region: ``search(view='dreamable')`` is the salience
        # seed + its ANN ring (gr690614, §view='dreamable'),
        # not the lexical+RRF path. Intercept before kind resolution —
        # it picks its own seed and cross-kind target set.
        if verb == "search" and str(args.get("view") or "").strip() == "dreamable":
            return self._dispatch_dreamable(kind, dict(args))

        # Backlog view: ``search(view='stubs')`` is the "papers we still
        # need to get" list — paper refs with an external id but no PDF
        # yet (the stub surfaces). ``kind='datasheet'`` switches to the
        # manual-fill datasheet stub backlog (gr520099); ``q=`` /
        # ``since=`` / ``until=`` and the cite facets filter the listing
        # (gr608580). Intercept before kind resolution.
        if verb == "search" and str(args.get("view") or "").strip() == "stubs":
            return self._dispatch_stubs(kind, dict(args))

        # Chase-queue view: ``search(view='chase-queue')`` is the DOI-only,
        # never-tried-first slice of the same stub backlog — a tighter feed
        # for "what should I go find a DOI-resolvable PDF for right now"
        # (the stub surfaces). Paper-only; ignores ``q=``.
        # Intercept before kind resolution, same as ``view='stubs'``.
        if verb == "search" and str(args.get("view") or "").strip() == "chase-queue":
            return self._dispatch_chase_queue(kind, dict(args))

        # Count view: ``search(kind=K, view='count', group_by=...)`` is
        # the filtered total + facet counts on numeric-ref kinds
        # (gr472990). Intercepted here — before the angle/folder/
        # source-search branches — so args this shape can't honour fail
        # loudly instead of falling through to a hits-shaped response
        # that silently dropped ``view``. ``since=``/``until=`` are
        # *admitted* here (mcp-introspection gap closures 2026-10-14):
        # the shared count path bounds refs.created_at with them, so
        # they must not fall through to the source-search primitive,
        # which would answer a different question on a different table.
        if verb == "search" and str(args.get("view") or "").strip() == "count":
            _count_extras = args.get(_EXTRAS_KEY)
            bad_combo = next(
                (
                    a
                    for a in ("angle", "like", "sort")
                    if args.get(a) is not None
                    or (
                        isinstance(_count_extras, dict)
                        and _count_extras.get(a) is not None
                    )
                ),
                None,
            )
            if bad_combo is not None:
                raise BadInput(
                    f"{bad_combo}= is not supported with view='count'",
                    next=(
                        "view='count' filters with q=/tags=/status= and "
                        "args={'link'/'folder'/'since'/'until'}; facets with "
                        '"group_by": "<state|meta.<key>|tag:<axis>>"'
                    ),
                )
            if kind is None or self._is_cross_kind_request(str(kind)):
                raise BadInput(
                    "view='count' counts one kind at a time — pass kind=",
                    options=sorted(self.hub.kinds),
                    next=(
                        'search {"t": "job", "view": "count", "group_by": "meta.job_type,state"}'
                    ),
                )
            # ``folder=`` normally routes to the cross-kind fan-out for
            # post-filtering; for a count it folds into the same
            # include_ref_ids channel under=/uncited= already used.
            if args.get("folder") is not None:
                folder_scope, _ = self._resolve_folder_scope(args.pop("folder"))
                self._intersect_include_ref_ids(args, folder_scope)
            # Kinds whose handler owns no native count view — the
            # slug-addressed handlers (pres/structure/draft/conv/web/…)
            # search blocks, not refs, so their ``search`` never declared
            # ``view`` and the call died on "does not accept ['view']"
            # (gr593053). Serve the same question from the store's
            # ref-level count instead of falling through to that gate.
            kind_s = self._expand_kind_code(str(kind).strip())
            handler = None
            if kind_s in self.hub.kinds:
                try:
                    handler = self.hub.handler_for(kind_s)
                except Exception:  # pragma: no cover — defensive
                    handler = None
            search_fn = getattr(handler, "search", None)
            if search_fn is None or "view" not in self._accepted_kwargs(search_fn):
                return self._dispatch_generic_count(kind_s, dict(args))

        # Introspection views (mcp-introspection gap closures 2026-10-14):
        # ``view='meta'`` = per-kind meta-key inventory, ``view='tags'`` =
        # per-kind tag axis/value counts — the reads agents used to make
        # through raw refs/ref_tags SQL.
        # An id-less ``get(kind=K, view='meta'|'tags')`` is the same
        # question asked on the wrong verb (gr492452) — serve it here
        # instead of each numeric-ref handler rejecting the view.
        view_name = str(args.get("view") or "").strip()
        if view_name in ("meta", "tags", "flow") and (
            verb == "search"
            or (verb == "get" and self._is_idless_introspection_get(kind, args))
        ):
            # ``folder=`` folds into the include_ref_ids channel the
            # flow view reads — same trick as view='count' above,
            # otherwise it would route to the cross-kind fan-out.
            if view_name == "flow" and args.get("folder") is not None:
                folder_scope, _ = self._resolve_folder_scope(args.pop("folder"))
                self._intersect_include_ref_ids(args, folder_scope)
            return self._dispatch_introspect_view(view_name, kind, dict(args))

        # Plan view (gr503028): ``search(kind=K, q=…, view='plan')``
        # renders the route a kind-scoped search *would* take — mode,
        # embedder, ANN index + why, lexical path, candidate caps —
        # without running the ranking. Intercepted before kind
        # resolution like the other view= shapes; kind='*'/omitted
        # renders one block per fanned-out kind.
        if verb == "search" and str(args.get("view") or "").strip() == "plan":
            return self._dispatch_search_plan(kind, dict(args))

        # Angle spray: ``search`` with ``angle=`` or ``like=`` is the
        # diverse-cone semantic sampler (gr690614), not
        # the lexical+RRF path. Intercept before kind resolution — it
        # owns its own seed resolution and cross-kind target set.
        if verb == "search" and ("angle" in args or "like" in args):
            return self._dispatch_angle(kind, dict(args))

        # Compact keywords-only TOON: ``search(view='keywords', ...)``
        # — discovery shape that returns just the keyword arrays for
        # the top hits (no preview text). Cross-kind by default (so
        # ``view='keywords'`` alone works as "what topics span the
        # corpus"); a specific ``kind=`` narrows the fan-out the same
        # way the cross-kind path does.
        if verb == "search" and str(args.get("view") or "").strip() == "keywords":
            return self._dispatch_cross_kind(
                kind if kind is not None else _CROSS_KIND_WILDCARD,
                dict(args),
            )

        from precis.utils.browse_sort import gripe_export

        if (
            verb == "search"
            and gripe_export(kind, args)
            and args.get("folder") is not None
        ):
            self._note_channel_value(args, "include_ref_ids")
            folder = args.pop("folder")
            folder_scope, _ = self._resolve_folder_scope(folder)
            self._note_facet_origin(args, "include_ref_ids", "folder", folder)
            self._intersect_include_ref_ids(args, folder_scope)

        # ``folder=`` scope: any folder-scoped search runs
        # through the cross-kind fan-out — the structured SearchHit
        # stream is what makes subtree post-filtering possible — even
        # when a single ``kind=`` was named (it becomes a one-kind
        # "comma list").
        if verb == "search" and args.get("folder") is not None:
            self._refuse_folder_on_unmergeable_kind(kind)
            return self._dispatch_cross_kind(
                (
                    self._expand_kind_code(str(kind))
                    if kind is not None
                    else _CROSS_KIND_WILDCARD
                ),
                dict(args),
            )

        # Source search (the cross-kind primitive): a ``sort=`` /
        # ``since=`` / ``until=`` search routes to the chunk-level
        # cross-kind primitive — one store query over ``refs.kind =
        # ANY(...)`` that RRF-fuses lexical+semantic, collapses to one
        # best chunk per ref, bounds by ``refs.created_at``, and orders
        # by relevance (default) or recency. Distinct from the per-handler
        # fan-out below. Intercept before kind resolution so it composes
        # with a single kind, a comma-list, a wildcard, or an omitted kind.
        # ``_routes_to_source_search`` (SearchMixin) owns the full
        # condition — numeric_browse, view='count', kind-owned under= and
        # a queryless kind='job' since=/until= all keep their own path.
        if self._routes_to_source_search(verb, kind, args):
            return self._dispatch_source_search(kind, dict(args))

        # Cross-kind: ``kind='*'`` or comma-list. Other verbs keep the
        # single-kind contract — multi-kind get is meaningless and
        # multi-kind put would silently scatter writes.
        if verb == "search" and self._is_cross_kind_request(kind):
            return self._dispatch_cross_kind(kind, dict(args))

        # Resolve the kind. ``_resolve_kind`` may itself short-circuit
        # to a cross-kind merge when ``kind`` is None on a search call
        # and the corpus has >=2 search-supporting kinds.
        resolved_kind, kind_was_defaulted, cross_kind_resp = self._resolve_kind(
            verb, kind, args
        )
        if cross_kind_resp is not None:
            return cross_kind_resp

        # ``uncited=``/``cited=`` (resolved above into
        # ``args['exclude_ref_ids']``/``args['include_ref_ids']``) combined
        # with an EXPLICIT single-kind request for a citeable kind that has
        # no SQL-level exclude/include wiring (patent's local+OPS-remote
        # search, edgar's filing search — see
        # :data:`~precis.runtime._shared.UNCITED_UNSUPPORTED_KINDS`) must
        # fail loudly rather than silently return hits that might already
        # be (mis)cited. The default wildcard cross-kind fan-out handles
        # this kind pair differently (drops + footer-notes them, in
        # ``_dispatch_cross_kind``) since raising there would break the
        # common unscoped ``search(q=..., uncited=...)`` call entirely.
        if (
            verb == "search"
            and (
                args.get("exclude_ref_ids") is not None
                or args.get("include_ref_ids") is not None
            )
            and resolved_kind in _UNCITED_UNSUPPORTED_KINDS
        ):
            facet = "cited=" if args.get("include_ref_ids") is not None else "uncited="
            raise Unsupported(
                f"{facet} is not supported for kind={resolved_kind!r} — its "
                "search has no exclude/include-by-ref_id wiring yet",
                next=(
                    f"drop {facet} for this kind, or use "
                    f"{_SOURCE_SEARCH_TRIGGER_LABEL} (the cross-kind "
                    "source-search primitive) which excludes uniformly "
                    "across every kind"
                ),
            )

        if verb == "get":
            absent = self._absent_kind_get(resolved_kind, args)
            if absent is not None:
                return absent

        try:
            handler = self._resolve_handler(resolved_kind, verb, raw_id=args.get("id"))
            # gr514482: edit(id=[...]) is uniform across kinds — the
            # handler's ``edit_id_list`` picks native / repeat / refuse;
            # a list never silently edits only the first id.
            if verb == "edit" and isinstance(args.get("id"), list):
                response = self._dispatch_edit_id_list(
                    handler,
                    kind=resolved_kind,
                    kind_was_defaulted=kind_was_defaulted,
                    args=args,
                )
                if response is not None:
                    return response
            return self._invoke_handler(
                handler,
                verb,
                kind=resolved_kind,
                kind_was_defaulted=kind_was_defaulted,
                args=args,
            )
        except NotFound as exc:
            self._maybe_hint_lcsc(exc, resolved_kind, args)
            raise

    @staticmethod
    def _maybe_hint_lcsc(
        exc: NotFound, resolved_kind: str, args: dict[str, Any]
    ) -> None:
        """Append a ``kind='part'`` pointer when the failed call named a
        C-number (gr485250). An id like ``C2655145`` — or a pasted
        lcsc.com/jlcpcb.com product URL — is an LCSC part regardless of
        the kind it was looked up under; the part kind answers it live
        even on a catalog miss, so the suggestion is load-bearing, not
        decorative."""
        if resolved_kind == "part":
            return
        from precis.vendor.catalog import lcsc_id

        lcsc = next(
            (
                found
                for v in (args.get("id"), args.get("q"))
                if v is not None and (found := lcsc_id(v)) is not None
            ),
            None,
        )
        if lcsc is None:
            return
        hint = (
            f"{lcsc} looks like an LCSC/JLCPCB part number — "
            f"{render_verb('get', 'part', id=str(lcsc))} resolves it (live lookup on a "
            'catalog miss); search {"t": "part", "q": "<q>"} too'
        )
        if exc.next is None:
            exc.next = hint
        elif isinstance(exc.next, str):
            exc.next = [exc.next, hint]
        elif hint not in exc.next:
            exc.next.append(hint)

    def _is_idless_introspection_get(
        self, kind: str | None, args: dict[str, Any]
    ) -> bool:
        if args.get("id") is not None:
            return False
        # A taxon subtree selects rows for the handler's metadata table.
        extras = args.get(_EXTRAS_KEY)
        return not (
            args.get("view") == "meta"
            and self._expand_kind_code(kind or "") == "taxon"
            and (
                args.get("under") is not None
                or (isinstance(extras, dict) and extras.get("under") is not None)
            )
        )

    def _resolve_kind(
        self,
        verb: str,
        kind: Any,
        args: dict[str, Any],
    ) -> tuple[str, bool, Response | None]:
        """Pin ``kind`` to a single string, or short-circuit to cross-kind.

        Returns ``(kind, defaulted, cross_kind_response)``. When the
        third element is non-None, the caller must return it directly
        — the resolver decided to fan out across kinds because no
        single defensible default exists.

        Raises ``BadInput`` when ``kind`` is missing for a non-search
        verb, or when ``search`` has no usable default and no eligible
        cross-kind targets.
        """
        if kind is not None:
            return self._expand_kind_code(str(kind)), False, None

        if verb in ("get", "link") and (
            inferred := self._kind_of_bare_id(args.get("id"))
        ):
            # gr492997: ref ids are globally unique, so a bare numeric
            # get(id=N) names its kind unambiguously. gr518636 extends
            # the same inference to link — a bare int id= names its
            # (kind, ref) just as unambiguously, and a self-identifying
            # id= (handle or 'kind:id') already routed through
            # ``_maybe_split_prefixed_id`` before this point.
            return inferred, False, None

        if verb != "search":
            raise BadInput(
                "missing kind=",
                options=sorted(self.hub.kinds),
                next=self._missing_kind_hints(verb, args),
            )

        # ``search()`` without ``kind=`` defaults to cross-kind
        # fan-out across every search-hits-capable kind. Earlier
        # versions defaulted to the most-recently-touched single
        # kind as a 7B affordance, but a "what do I know about X"
        # query is the natural shape of an unscoped search and
        # the user should see hits from every corner of the corpus
        # — biasing toward the last-touched kind hid useful answers
        # in the other kinds. The MCP critic flagged the gap as a
        # design hole (gripe:3681 #2, 2026-05-01); this commit
        # closes it by reversing the precedence: cross-kind first,
        # single-kind fallback only when the hub has <2 eligible
        # kinds. (MCP critic MAJOR-C 2026-05-02.)
        search_kinds: list[str] = []
        for k in sorted(self.hub.kinds):
            handler = self.hub.handler_for(k)
            assert handler is not None  # every kind in hub.kinds has a handler
            if handler.spec.supports_search:
                search_kinds.append(k)
        cross_kind = self._cross_kind_kinds()
        if len(cross_kind) >= 2:
            return (
                _CROSS_KIND_WILDCARD,
                False,
                self._dispatch_cross_kind(_CROSS_KIND_WILDCARD, dict(args)),
            )

        # ≤1 search-hits-capable kind in this build: fall back to
        # the most-recently-touched kind so a single-kind deployment
        # still works without forcing the agent to spell ``kind=``.
        defaulted = self._default_search_kind(search_kinds)
        if defaulted is not None:
            return defaulted, True, None

        raise BadInput(
            "missing kind= and no defensible default available",
            options=search_kinds,
            next=(
                'pass "t": "<one of the listed kinds>", or use '
                '"t": "*" / "t": "all" / "t": "paper,memory" for cross-kind merge'
            ),
        )

    def _refuse_folder_on_unmergeable_kind(self, kind: Any) -> None:
        """A folder-scoped search naming one kind that cannot join the merge.

        The caller asked for a single kind, so the generic "kind(s) do not
        support cross-kind search" would name something they never asked
        for; the cause is ``folder=``. Comma-lists, wildcards and aliases
        keep the generic refusal.
        """
        if not isinstance(kind, str) or self._is_cross_kind_request(kind):
            return
        single = self._expand_kind_code(kind.strip())
        if single in self.hub.kinds and single not in self._cross_kind_kinds():
            raise BadInput(
                f"{render_verb('search', single)} has no folder scope: folder= does not "
                "apply to this kind",
                next=f"drop folder=: {render_verb('search', single, q='...')}",
            )

    def _expand_kind_code(self, kind: str) -> str:
        """Accept a 2-char handle code as ``kind=``.

        ``kind='dr'`` ≡ ``kind='draft'``, ``kind='pa'`` ≡ ``kind='paper'`` —
        the same registry that legends a handle now also resolves the code
        when it's passed as ``kind=``, so the ``kinds`` table is one legend
        for *reading* handles and *choosing* the kind.

        A literal that's already a registered kind always wins (never
        shadowed by a code), and only **record** codes expand: chunk codes
        (``dc``/``pc``) are address-only — you ``get``/``edit`` a chunk by
        its handle, never ``put(kind='dc', …)`` — so a code the registry
        flags ``is_chunk`` is left untouched (and falls through to the
        normal unknown-kind error). Anything that isn't a known code is
        returned verbatim."""
        if kind in self.hub.kinds:
            return kind
        try:
            resolved, is_chunk = handle_registry.kind_for_code(kind)
        except KeyError:
            return kind
        return resolved if not is_chunk else kind

    def _kind_of_bare_id(self, raw: Any) -> str | None:
        """Kind of the live ref a bare positive int ``id`` names, else None."""
        if isinstance(raw, bool):
            return None
        if isinstance(raw, str) and raw.strip().isdecimal():
            raw = int(raw)
        if not isinstance(raw, int) or raw <= 0:
            return None
        if self.store is None:
            return None
        ref = self.store.fetch_refs_by_ids([raw], include_deleted=False).get(raw)
        if ref is None or ref.kind not in self.hub.kinds:
            return None
        return str(ref.kind)

    def _generic_ref_hint(self, kind: str, raw_id: Any) -> str | None:
        """The ``next`` lead for ``kind='ref'`` (gr511442); None otherwise.

        ``'ref'`` is what agents reach for meaning "any ref" — ids share
        one global ref space, but there is no generic kind: a ref is
        addressed by its own kind name or its typed handle
        (``get(kind='paper', id='pa123')``). When the call's ``id=`` names
        a live ref the reply names the real kind outright; a well-formed
        handle already carries its kind, and a bare numeric ``get(id=N)``
        infers it (:meth:`_kind_of_bare_id`).
        """
        if kind != "ref":
            return None
        real = self._kind_of_bare_id(raw_id)
        if real is not None:
            number = int(str(raw_id).strip())
            handle = handle_registry.try_format(real, number)
            return (
                f"id={raw_id} is a live {real}: "
                + render_verb("get", real, id=number)
                + (
                    f" — or by handle: {render_verb('get', real, id=handle)}"
                    if handle
                    else ""
                )
            )
        if isinstance(raw_id, str):
            parsed = handle_registry.parse(raw_id.strip())
            if parsed is not None and not parsed[1]:
                return (
                    f"{raw_id!r} is a {parsed[0]} handle — "
                    f"{render_verb('get', parsed[0], id=raw_id.strip())} works, "
                    "the path names the kind"
                )
        return (
            "'ref' is a generic noun, not a kind — name the ref's own kind in "
            f"the path: {render_verb('get', 'paper', id='pa123')}, "
            f"{render_verb('get', 'todo', id=12)}"
        )

    def _missing_kind_hints(self, verb: str, args: dict[str, Any]) -> list[str]:
        """Recovery hints for a non-``search`` verb called without ``kind=``.

        Used to lead with :meth:`Store.most_recent_kind` — "you were
        last working on kind=X" — but that query is
        ``ORDER BY refs.updated_at DESC`` over the *whole corpus*, with
        no session/connection scoping column to filter on. On a
        single-tenant deployment that reads as "your session", but this
        MCP is multi-session (many concurrent agents against one prod
        DB — see any ``scripts/inflight`` table): the "most recently
        updated ref" is often another session's write, so the hint
        actively misdirects ("you were last working on kind='alert'" in
        a session that never touched ``alert``, gr311329). Without a
        real per-session touch log there is no session-accurate kind to
        offer, so this now falls straight back to the generic "pick
        one" — honest is better than a plausible-sounding guess. The
        per-verb help-skill pointer is still appended by
        :meth:`_maybe_add_skill_hint` after this.
        """
        if verb == "get" and self._is_id_empty(args.get("id")):
            return [
                "pass kind=<one of the listed options> and omit the blank id= "
                "to open that kind's landing page",
                'get {"path": "skill/get", "id": "precis-overview"} explains which kind to use',
            ]
        if verb == "link":
            # gr518636: link(mode='add', rel='…') with no kind=/id=/target=
            # bounced on bare "missing kind=" — the refusal must name the
            # whole call shape, with the caller's own rel= filled in.
            rel = args.get("rel")
            hints = [
                render_verb(
                    "link",
                    "<source kind>",
                    id="<source id>",
                    target="<kind>:<identifier>",
                    rel=rel if isinstance(rel, str) and rel.strip() else None,
                ),
                "a handle id carries the source kind: "
                + render_verb("link", None, id="td12", target="todo:34"),
            ]
        else:
            hints = ["pass kind=<one of the listed options>"]
        # gr661902: when the call DID carry an id= that self-identified
        # nothing, lead with why — the generic "pick a kind" alone gave
        # the caller no way to tell "not a ref" from "a tombstone" from
        # "a kind this build doesn't serve", and sessions retried the
        # identical call.
        specific = self._unresolved_id_hint(args.get("id"))
        if specific is not None:
            hints.insert(0, specific)
        return hints

    def _unresolved_id_hint(self, raw: Any) -> str | None:
        """Explain *why* a kindless ``id=`` self-identified nothing
        (gr661902 — the residual ``missing kind=`` cluster after
        gr648740's inference landed: bare ref-ids and file-shaped ids
        with nothing live behind them still bounced on the bare
        "pick a kind" line, which never mentioned the id itself).

        A bare positive int names a live ref unambiguously
        (:meth:`_kind_of_bare_id`), so reaching this refusal means the
        store disagrees — nothing there, a tombstone, or a kind this
        build doesn't serve; each case gets its own one-line diagnosis.
        A string id that parses as a prose-file address for at least
        one live file kind gets the analogous shape-level diagnosis via
        :meth:`_file_shape_hint` — ambiguous on-disk ownership and
        nothing-on-disk are different refusals, so the hint says which.
        Anything else returns ``None`` and the generic hints stand
        alone."""
        if isinstance(raw, bool):
            return None
        if isinstance(raw, str):
            stripped = raw.strip()
            if stripped.isdecimal():
                raw = int(stripped)
            else:
                return self._file_shape_hint(stripped)
        if not isinstance(raw, int) or raw <= 0:
            return None
        if self.store is None:
            return None
        try:
            ref = self.store.fetch_refs_by_ids([raw], include_deleted=True).get(raw)
        except Exception:  # pragma: no cover — store outage etc.
            log.debug("missing-kind id probe failed", exc_info=True)
            return None
        if ref is None:
            return (
                f"id={raw} names no ref — a bare id self-identifies "
                "only when it names a live ref"
            )
        if self.hub is None or ref.kind not in self.hub.kinds:
            return (
                f"id={raw} is a {ref.kind} ref, but kind={ref.kind!r} is "
                "not live in this build — "
                'get {"path": "skill/get", "id": "precis-kinds-disabled-help"}'
            )
        if ref.retired_at is not None:
            return (
                f"id={raw} is a deleted {ref.kind} ref — pass "
                f"kind={ref.kind!r} to reach its tombstone"
            )
        # Live ref reaching here means the verb (e.g. delete, edit)
        # deliberately skips bare-id inference — still name the kind
        # so the retry is mechanical, not a guess.
        return f"id={raw} is a live {ref.kind} ref — pass kind={ref.kind!r}"

    def _file_id_kinds(self, ident: str, probe_attr: str) -> list[str]:
        """Live kinds whose ``probe_attr`` file-id probe (``claims_file_id``
        or ``owns_existing_file``) answers True for ``ident``. Callers
        guard ``self.hub is None``."""
        kinds: list[str] = []
        for kind in sorted(self.hub.kinds):
            probe = getattr(self.hub.handler_for(kind), probe_attr, None)
            if probe is None:
                continue
            try:
                if probe(ident):
                    kinds.append(kind)
            except Exception:  # pragma: no cover — parse/disk probe outage etc.
                log.debug(
                    "file probe %s failed for %s", probe_attr, kind, exc_info=True
                )
        return kinds

    def _file_kinds_off(self) -> list[str]:
        """The file kinds this build gated out at boot (all of
        ``_FILE_KINDS`` on a host without ``PRECIS_ROOT``)."""
        loadabilities = getattr(self.hub, "loadabilities", {})
        return [
            kind
            for kind in _FILE_KINDS
            if (v := loadabilities.get(kind)) is not None and not v.loaded
        ]

    def _disabled_kind_hints(self, kind: str, reason: str) -> list[str]:
        """:func:`_disabled_kind_next` with this build's file-kind state."""
        return _disabled_kind_next(
            kind,
            reason,
            all_files_off=len(self._file_kinds_off()) == len(_FILE_KINDS),
        )

    def _file_shape_hint(self, ident: str) -> str | None:
        """The shape-level counterpart of :meth:`_maybe_infer_file_kind`
        for the refusal path: when ``ident`` carries a file signal
        (``--`` segment separator, ``/`` path separator, or a ``.ext``)
        and at least one live file kind's grammar parses it, say what the
        id actually addressed so the retry under an explicit ``kind=`` is
        mechanical. Three outcomes, distinguished because they are
        different refusals:

        - the stem names files under 2+ kinds (``meeting.md`` +
          ``meeting.tex``): an ambiguous stem, never guessed — the hint
          names the owning kinds, not a fiction about missing files
          (review on gr661902's fix);
        - the stem names a file under exactly one kind: inference pins
          it before this refusal is reached, but if we got here anyway
          the hint still names the owner;
        - the stem names nothing on disk: the hint hands off to each
          claimant's own not-found, which lists near-misses — something
          ``missing kind=`` cannot do.

        A bare single-token slug (``dft_methodology``) is *also* a
        valid file slug, but it's just as plausibly a paper/gripe
        slug, so it earns no file hint — the file signal gate keeps
        the diagnosis precise."""
        if self.hub is None or not any(c in ident for c in ("--", "/", ".")):
            return None
        claimants = self._file_id_kinds(ident, "claims_file_id")
        if not claimants:
            # No live file kind parsed it — but on a host with no
            # PRECIS_ROOT the file kinds are deferred outright, so the
            # id could be a file address this build can't even parse.
            # Say that instead of leaving the caller guessing.
            deferred = self._file_kinds_off()
            if deferred:
                # The generic "pass kind=" hint that follows invites the
                # one retry that cannot work, so say so here (gr649944).
                # "Cannot read workspace files" only when all of them
                # are off — a live sibling kind still reads its files.
                cannot = (
                    f"{_NO_WORKSPACE_FILES}; "
                    if len(deferred) == len(_FILE_KINDS)
                    else ""
                )
                return (
                    f"id={ident!r} looks like a file address, but the "
                    f"file kinds ({', '.join(deferred)}) are not live in "
                    f"this build — {cannot}do not retry under those kinds; "
                    'get {"path": "skill/get", "id": "precis-kinds-disabled-help"} '
                    "names what to do instead"
                )
            return None
        owners = self._file_id_kinds(ident, "owns_existing_file")
        if len(owners) > 1:
            return (
                f"id={ident!r} names existing files under more than one "
                f"kind ({', '.join(owners)}) — an ambiguous stem is never "
                "guessed; pass kind=<one of: "
                f"{', '.join(owners)}> to pick the file you mean"
            )
        if owners:
            # One owner: inference normally pins it before this refusal,
            # so reaching here means that probe did not run for this
            # verb — still name the kind so the retry is mechanical.
            return (
                f"id={ident!r} is an existing {owners[0]} file — "
                f"pass kind={owners[0]!r}"
            )
        return (
            f"id={ident!r} parses as a {'/'.join(claimants)} file address "
            "but no such file exists on disk — pass kind=<one of: "
            f"{', '.join(claimants)}> for that kind's own not-found "
            '(which suggests near-misses), or get {"path": "<kind>/get", "id": "/"} '
            "to list its files"
        )

    def _absent_kind_get(self, kind: str, args: dict[str, Any]) -> Response | None:
        """``get`` of a ref whose kind has no handler on this server because
        the plugin that serves it is not installed: the title plus a one-line
        notice, not an error (the split of pcb and se out of the core: their
        rows, tables and links stay in the database).

        ``None`` — fall through to the normal path — unless every condition
        holds: no live handler for ``kind``; the hub holds no verdict for it
        (a kind that is installed but gated off, or whose plugin failed to
        import, keeps its own, more specific, refusal); and ``id`` names a
        live ref of exactly that kind (slug, number or handle). A ref that
        is not there still raises the usual ``unknown kind``/not-found."""
        if self.hub.handler_for(kind) is not None or self.store is None:
            return None
        if getattr(self.hub, "loadabilities", {}).get(kind) is not None:
            return None
        raw = args.get("id")
        if isinstance(raw, bool) or not isinstance(raw, (int, str)):
            return None
        ident: int | str = raw
        if isinstance(raw, str):
            text = raw.strip()
            parsed = handle_registry.parse(text)
            if parsed is not None and parsed[0] == kind and not parsed[1]:
                ident = parsed[2]
            elif text.isdecimal():
                ident = int(text)
            else:
                ident = text
        try:
            ref = self.store.get_ref(kind=kind, id=ident)
        except (PrecisError, ValueError):  # an odd id shape: the normal refusal
            return None
        if ref is None:
            return None
        title = str(ref.title or ref.slug or ref.id).split("\n", 1)[0]
        handle = handle_registry.try_format(kind, int(ref.id), chunk=False)
        head = f"{kind}:{ref.slug or ref.id}" + (f" ({handle})" if handle else "")
        return Response(
            body=f"{head} — {title}\n\n{KIND_NOT_INSTALLED_NOTE}",
            result_count=1,
        )

    def _resolve_handler(self, kind: str, verb: str, *, raw_id: Any = None) -> Handler:
        """Look up the handler for ``kind`` and verify it supports ``verb``.

        Raises:
            NotFound: ``kind`` is not registered at all (unknown name).
                Options carries only the verb-supporting kinds so an
                agent retrying against a suggested kind doesn't
                cascade into a second error (MCP critic MAJOR #12).
            Unsupported: handler is registered-but-disabled for this
                build (missing env var, missing optional dep), OR
                handler exists but does not implement ``verb``. The
                first variant names the missing precondition so the
                agent can route to the operator instead of guessing
                — see broad usability pass 2026-05-30 (#8). The
                second variant enumerates the verbs this kind *does*
                support so the recovery hint is sharp.
            Unsupported: the kind is prohibited *for the duration of the
                active in-process tick* (the ContextVar gate, below).
        """
        # Per-tick prohibition (in-process agent loop only): a background pass
        # may disable a kind for one tick via the tick ContextVar — plan_tick
        # gates the draft's colliding prose-file kind so the planner writes into
        # the draft, not a freestanding file. This is the in-process twin of the
        # claude path's PRECIS_KINDS_DISABLED env entry (the spawned MCP server
        # honors *that* at construction; the in-process Hub is built once at
        # boot, so the per-tick prohibition has to be a per-call check). No-op
        # outside a tick — the ContextVar is unset for the MCP server / CLI /
        # tests, so this is byte-identical there.
        tick_hint = _tick_disabled_hint(kind)
        if tick_hint is not None:
            raise Unsupported(
                f"kind {kind!r} is disabled for this tick ({tick_hint})",
                next=tick_hint,
            )
        handler = self.hub.handler_for(kind)
        if handler is None:
            # Distinguish "registered-but-disabled in this build" from
            # "unknown kind". The hub records every gated-out kind in
            # ``loadabilities``; if ``kind`` is in there, the right
            # error class is ``Unsupported`` (the agent can't fix it
            # by retrying — the operator has to enable the kind),
            # and the breadcrumb should name the missing precondition.
            verdict = getattr(self.hub, "loadabilities", {}).get(kind)
            if verdict is not None and not verdict.loaded:
                reason = verdict.reason or "disabled"
                raise Unsupported(
                    f"kind {kind!r} is registered but disabled in this build "
                    f"({reason})",
                    next=self._disabled_kind_hints(kind, reason),
                )
            # Broad usability pass 2026-05-30 (#10): the previous
            # ``options:`` trailer silently filtered to kinds that
            # support the calling verb — agents reading the list
            # could conclude the omitted kinds didn't exist at all
            # (precis-help shows 17 total; the options here show
            # 12 for search). Name the filter in ``next:`` so a
            # reader knows the list is verb-scoped, not the full
            # registry.
            verb_kinds = self._kinds_for_verb(verb)
            # Round-2 picky N-2, 2026-05-30: when no kinds support
            # this verb in the current build (e.g. ``edit`` with no
            # file kinds wired — markdown/plaintext/tex/python all
            # need PRECIS_ROOT/PRECIS_PYTHON_ROOTS), the previous
            # breadcrumb said *"options above are kinds that support
            # verb='edit'"* — but no options were printed above, so
            # the agent was told to consult a list that wasn't there.
            # Distinguish the empty case explicitly.
            if verb_kinds:
                next_hint = (
                    f"options above are kinds that support verb={verb!r}; "
                    f'get {{"path": "skill/get", "id": "precis-help"}} for the complete '
                    f"kind table"
                )
            else:
                next_hint = (
                    f"no kinds in this build support verb={verb!r}; "
                    f'get {{"path": "skill/get", "id": "precis-help"}} lists every '
                    f"kind and the verbs each one accepts. The most "
                    f"likely cause is a missing env var "
                    f'(see get {{"path": "skill/get", "id": "precis-kinds-disabled-help"}}).'
                )
            # Federation hint: if any other process in the cluster
            # currently advertises this kind via ``kind_provider``,
            # name the serving node roles so the caller knows where to
            # route — never the hostnames themselves (gr681314, Reto
            # 2026-11-16: the agent-facing surface prints roles; the
            # role-suffix → hostname mapping lives only in gated
            # operator surfaces like the fleet view and job logs).
            # Pure informational — the local process still rejects the
            # call. Skipped on stateless boots (no store) and on any
            # query error (kind_provider may be absent on a fresh DB
            # that hasn't run migration 0022 yet).
            route_hint: str | None = None
            store = getattr(self.hub, "store", None)
            if store is not None:
                try:
                    routes = store.find_kind_provider_routes(kind)
                except Exception:  # pragma: no cover - missing table / DB error
                    routes = []
                labels = node_role_labels(routes)
                if labels:
                    route_hint = f"kind {kind!r} routes through the {', '.join(labels)}"
            if route_hint is not None:
                next_hint = f"{route_hint}; {next_hint}"
            # A RETIRED kind leads with its successor (:data:`_RETIRED_KINDS`)
            # — "unknown kind" is true but unhelpful when the capability
            # simply moved. The generic breadcrumb still trails it, so the
            # caller keeps the full kind table one call away. gr511442:
            # ``kind='ref'`` gets the same treatment — there is no generic
            # 'ref' kind, so the lead names the typed call shape (the real
            # kind when the numeric id resolves to a live ref).
            leads = [
                h
                for h in (
                    self._generic_ref_hint(kind, raw_id),
                    _RETIRED_KINDS.get(kind),
                    (
                        "tables are chunks of the draft kind: "
                        'get {"path": "skill/get", "id": "precis-table-help"}'
                        if kind in {"table", "spreadsheet", "sheet"}
                        else None
                    ),
                )
                if h is not None
            ]
            raise NotFound(
                f"unknown kind: {kind}",
                options=verb_kinds,
                next=[*leads, next_hint] if leads else next_hint,
            )

        if not handler.spec.supports(verb):
            verbs = [v for v in _VERBS if handler.spec.supports(v)]
            # ``options`` enumerates the supported verbs as the
            # recovery vocabulary; ``next`` gives a concrete
            # *callable* shape rather than re-listing the same
            # names so the LLM can copy-paste-execute. Pick ``get``
            # as the safest recovery suggestion when available —
            # every kind supports it and a minimum-arg ``get(kind=
            # X)`` either returns a list view (numeric/file kinds)
            # or fails with a kind-specific BadInput pointing at
            # the right next step (calc/math/web/etc. requiring
            # ``q=`` or ``id=``). Either way the LLM lands one
            # call closer to the answer.
            recovery = "get" if "get" in verbs else (verbs[0] if verbs else None)
            # A kind-specific redirect (e.g. how to "link" a draft) beats
            # the generic "try get(kind=…)" — it's the actual recovery the
            # agent needs, so lead with it.
            redirect = _VERB_REDIRECTS.get((kind, verb))
            if recovery is None and redirect is None:
                # Defensive: shouldn't happen — a kind with no
                # supported verbs would be useless. Drop the next:
                # trailer rather than render a meaningless one.
                raise Unsupported(
                    f"{kind} does not support {verb}",
                    options=verbs,
                    next=f"{render_verb('get', 'skill', q=kind)} lists what {kind} does",
                )
            next_hints: list[str] = []
            if redirect is not None:
                next_hints.append(redirect)
            if recovery is not None:
                next_hints.append(f"try {render_verb(recovery, kind)}")
            raise Unsupported(
                f"{kind} does not support {verb}",
                options=verbs,
                next=next_hints[0] if len(next_hints) == 1 else next_hints,
            )
        return handler

    def _dispatch_edit_id_list(
        self,
        handler: Handler,
        *,
        kind: str,
        kind_was_defaulted: bool,
        args: dict[str, Any],
    ) -> Response | None:
        """Route ``edit(id=[...])`` by the handler's ``edit_id_list``.

        ``'native'`` returns ``None`` so the caller falls through to
        :meth:`_invoke_handler` and the handler's own edit takes the
        list (the ``batch_ids`` numeric-ref kinds; paper's
        ``args={'clear_stamp': …}`` door). ``'repeat'`` replays the same
        edit once per id inside ``store.atomic()`` — the full per-id
        invocation path (reason=/trust/kwargs gates included), one
        transaction, the first error rolling every id back — for kinds
        whose edit is store-backed but scalar-id and cheap enough for
        one transaction. Anything else (``'refuse'``, or ``None`` for a
        kind that hasn't declared yet) refuses with a ``BadInput``
        naming the per-id call: file-backed kinds
        (plaintext/markdown/tex/python) can't honour the rollback claim,
        structure's per-design relax is too long for one transaction,
        and a list must never silently edit only the first id
        (gr514482).
        """
        if handler.edit_id_list == "native":
            return None
        ids: list[Any] = list(args["id"])
        first = next((i for i in ids if i is not None), "<id>")
        if handler.edit_id_list != "repeat":
            raise BadInput(
                f"{render_verb('edit', kind)} takes one id= at a time, not a list",
                next=(
                    "call it once per id: "
                    f"{render_verb('edit', kind, id=first)} (same other keys)"
                ),
            )
        if self.store is None:
            raise Unsupported(
                f"{render_verb('edit', kind)} with an id list needs a store for "
                "its one-transaction batch",
                next=(
                    "call it once per id: "
                    f"{render_verb('edit', kind, id=first)} (same other keys)"
                ),
            )
        from precis.handlers._numeric_ref import BATCH_ID_CAP, _id_batch_next

        if not ids:
            raise BadInput(
                "id=[] is empty",
                next=render_verb("edit", kind, id="<id>"),
            )
        if len(ids) > BATCH_ID_CAP:
            raise BadInput(
                f"id=[...] takes at most {BATCH_ID_CAP} ids, got {len(ids)}",
                next=_id_batch_next("edit", kind, ids) + " — same other args on each",
            )

        # De-dupe, order kept — ``_coerce_ids`` does the same for the
        # native batch kinds. The key is the resolved pk wherever one
        # decodes (int, decimal string, ``kind:N``, universal handle —
        # ``handle_registry.parse`` folds the prefix's case, so 'dc5' ==
        # 'DC5' and 'fo5' == 5): two spellings of one ref must collapse,
        # or the second pass re-edits it — a find-replace that already
        # applied fails and rolls the whole batch back.
        def _dedupe_key(raw: Any) -> tuple[str, Any]:
            if isinstance(raw, bool):
                return ("s", raw)
            if isinstance(raw, int):
                return ("pk", raw)
            if isinstance(raw, str):
                s = raw.strip()
                parsed = handle_registry.parse(s)
                if parsed is not None:
                    return ("pk", parsed[2])
                head, _, tail = s.partition(":")
                if head and tail.isdigit():
                    return ("pk", int(tail))
                if s.isdigit():
                    return ("pk", int(s))
            return ("s", raw)

        uniq: list[Any] = []
        seen: set[tuple[str, Any]] = set()
        for raw in ids:
            key = _dedupe_key(raw)
            if key in seen:
                continue
            seen.add(key)
            uniq.append(raw)
        lines: list[str] = []
        with self.store.atomic():
            for raw in uniq:
                label = (
                    handle_registry.try_format(kind, raw)
                    if isinstance(raw, int) and not isinstance(raw, bool)
                    else None
                ) or str(raw)
                per_args = copy.deepcopy(args)
                per_args["id"] = raw
                try:
                    resp = self._invoke_handler(
                        handler,
                        "edit",
                        kind=kind,
                        kind_was_defaulted=kind_was_defaulted,
                        args=per_args,
                    )
                except PrecisError as exc:
                    exc.cause = (
                        f"{label}: {exc.cause} — batch of {len(uniq)} "
                        "rolled back, nothing applied"
                    )
                    exc.args = (exc.cause,)
                    raise
                # Full per-id body, not just its first line: structure's
                # preflight caveats and a draft dry_run's diff live in
                # later lines (gripe:285774 — caveats are never dropped
                # silently).
                lines.append(f"{label}:\n{textwrap.indent(resp.body or 'done', '  ')}")
        head = f"edited {len(uniq)} {kind} in one transaction"
        return Response(body=head + "\n" + "\n".join(lines))

    def _invoke_handler(
        self,
        handler: Handler,
        verb: str,
        *,
        kind: str,
        kind_was_defaulted: bool,
        args: dict[str, Any],
    ) -> Response:
        """Call ``handler.<verb>`` with extras-whitelisted kwargs.

        ``args=`` extras forwarded by the MCP boundary are validated
        against the handler's signature *before* the call so
        ``**_kw`` doesn't swallow typos silently. The top-level kwargs in
        ``args`` get the same treatment via :func:`_handler_accepted_kwargs`
        (gr334695) — any kwarg that isn't an explicit parameter anywhere
        along the handler's cooperative-inheritance forwarding chain, and
        isn't opted out via ``@tolerates_extra_kwargs``, raises rather than
        landing in a dead ``**_kw``. Errors raised by the handler are
        annotated with ``(searched kind=…)`` when the caller omitted
        ``kind=`` and we defaulted, so failures stay traceable to the
        specific kind that was tried.
        """
        method = getattr(handler, verb)
        readings: list[str] = []

        # The eye ladder is one door on every kind (fisheye-everywhere
        # in-scope 2): a ``get`` carrying ``extent=`` — or a ladder label
        # in ``view=``, the deprecated spelling the ladder shipped on —
        # goes to ``Handler.eye`` instead of ``get``, so no handler has
        # to accept the kwarg and the kwargs gate below never sees it.
        if verb == "get":
            extent, reading = _eye_extent(args)
            if reading is not None:
                readings.append(reading)
            # A verbatim skill read with a query scans the served skill body.
            # Neighbor-group queries still use the eye ladder.
            skill_id = args.get("id")
            if (
                kind == "skill"
                and extent == "verbatim"
                and args.get("q") is not None
                and isinstance(skill_id, str)
                and skill_id.strip()
            ):
                extent = None
                args.pop("view", None)
            if extent is not None:
                # ``ring=`` narrows the rings a link/doc eye renders
                # (``fisheye-everywhere.md`` in-scope 1); popped like
                # ``extent=`` so the kwargs gate never sees it.
                ring = args.pop("ring", None)
                extras = args.get(_EXTRAS_KEY)
                if ring is None and isinstance(extras, dict):
                    ring = extras.pop("ring", None)
                python_eye_args: dict[str, Any] = {}
                if kind == "python":
                    snippet = args.pop("snippet", None)
                    if snippet is None and isinstance(extras, dict):
                        snippet = extras.pop("snippet", None)
                    if snippet is not None:
                        python_eye_args["snippet"] = snippet
                # gr524663: ``handler.eye`` takes only id/extent/q/ring —
                # any other payload or args= key (``kinds``, ``spec``,
                # ``tag``, ``project``, ``full``…) silently did nothing.
                # Refuse them the way find-in-ref refuses strays below.
                stray_eye = sorted(
                    k
                    for k, v in args.items()
                    if k not in ("id", "view", "q", _EXTRAS_KEY) and v is not None
                )
                if isinstance(extras, dict):
                    stray_eye += sorted(
                        f"args[{k!r}]" for k, v in extras.items() if v is not None
                    )
                if stray_eye:
                    raise BadInput(
                        f"{render_verb('get', kind)}: extent= (the fisheye ladder) "
                        f"doesn't combine with {stray_eye!r} — drop them, "
                        "or drop extent=",
                        next=f"{render_verb('get', kind, id='<ref>', extent=extent)}",
                    )
                try:
                    response = handler.eye(
                        id=args.get("id"),
                        extent=extent,
                        q=args.get("q"),
                        ring=ring,
                        **python_eye_args,
                    )
                    self._stamp_recalled(kind, args.get("id"))
                    self._bump_ref_read(kind, args.get("id"))
                    from precis.handlers._interpret import interpreted

                    return interpreted(response, readings)
                except PrecisError as exc:
                    if kind_was_defaulted:
                        exc.cause = f"(searched kind={kind!r}) {exc.cause}"
                    raise

        # gr486840 find-in-ref: ``get(kind=K, id=N, q='…')`` on a kind
        # that opts in (``Handler.supports_find_in_ref``) routes to
        # ``handler.find_in_ref`` here — before the extras/kwargs gates
        # and before any subclass ``view=`` interception — so ``q`` can
        # never be silently dropped the way it was when it rode into
        # ``get`` as a kwarg (the gripe's ``get(kind='memory', id, q=…)``
        # returning the whole body). Compute-style kinds (calc, the
        # cache-backed fetchers) don't opt in: their ``q`` still flows
        # to ``get`` unchanged. Kinds that neither opt in nor declare
        # ``q`` on ``get`` refuse it at the strictness gate below, so
        # every ``q`` either finds, computes, or errors — never vanishes.
        if (
            verb == "get"
            and args.get("q") is not None
            and getattr(handler, "supports_find_in_ref", False)
        ):
            # q + any other top-level kwarg (of_kind=, spec=, page=, …)
            # can't ride silently into a find that ignores them.
            stray = sorted(k for k in args if k not in ("id", "view", "q", _EXTRAS_KEY))
            if stray:
                raise BadInput(
                    f"{render_verb('get', kind)}: q= (find-in-ref) doesn't combine "
                    f"with {stray!r} — drop them, or drop q=",
                    next=(
                        f"{render_verb('get', kind, id='<ref>', q=str(args.get('q')).strip())}"
                    ),
                )
            extras = args.get(_EXTRAS_KEY)
            context = None
            queue = None
            if isinstance(extras, dict):
                # ``queue`` is paper's deliberate-resubmit flag
                # (gr740575 — the capped-DOI answer names
                # ``args={'queue': 'explicit'}``): only a find_in_ref
                # that declares the kwarg accepts the extras key —
                # anywhere else it refuses rather than dropping.
                accepted_extras = {"context"} | (
                    {"queue"} & _handler_accepted_kwargs(type(handler), "find_in_ref")
                )
                unknown = sorted(set(extras) - accepted_extras)
                if unknown:
                    raise BadInput(
                        f"keys {unknown!r} not accepted by {kind} find-in-ref; "
                        f"its args= keys are {sorted(accepted_extras)}",
                        next='"context": 5 widens the ±3-line window',
                    )
                context = extras.get("context")
                queue = extras.get("queue")
            try:
                response = handler.find_in_ref(
                    id=args.get("id"),
                    q=args["q"],
                    view=args.get("view"),
                    **({"context": context} if context is not None else {}),
                    **({"queue": queue} if queue is not None else {}),
                )
            except PrecisError as exc:
                if kind_was_defaulted:
                    exc.cause = f"(searched kind={kind!r}) {exc.cause}"
                raise
            self._stamp_recalled(kind, args.get("id"))
            self._bump_ref_read(kind, args.get("id"))
            if kind_was_defaulted:
                response = self._tag_defaulted_kind(response, kind)
            from precis.handlers._interpret import interpreted

            return interpreted(response, readings)

        # Creation identity is server-owned, including on edits and through
        # args={meta: ...}. Reject before any handler can merge caller data.
        if verb in _WRITE_VERBS:
            extras = args.get(_EXTRAS_KEY)
            for payload in (args, extras):
                meta = payload.get("meta") if isinstance(payload, dict) else None
                if isinstance(meta, dict) and "filed_by" in meta:
                    raise BadInput(
                        "meta.filed_by is server-owned filing provenance",
                        next="omit filed_by from meta; filing origin is recorded on create",
                    )

        # local-mesh-upkeep §2b: edit's reason= belongs to the revision
        # log, not the handler — consume it before the kwargs gate. put's
        # reason= is consumed the same way unless the handler's own put
        # declares it (paper/message put: an acquisition reason, not a
        # revision reason). delete/tag reason= is handler-declared
        # instead (gr503546 / gr504803: the numeric-ref handlers write
        # their own ref_events audit row), so neither verb pops here —
        # a kind whose handler doesn't declare it refuses reason= at the
        # kwargs gate below.
        reason = None
        if verb == "edit" or (
            verb == "put" and "reason" not in self._accepted_kwargs(method)
        ):
            reason = args.pop("reason", None)
            # A nested ``args={'reason': …}`` on put is the same consumed
            # reason — hoist it like ``sort=``/``folder=`` on search
            # (td658272) or it dies at the extras gate. Edit keeps it:
            # paper's retire/merge_into/restore doors read their own
            # ``args['reason']`` from the extras.
            extras = args.get(_EXTRAS_KEY)
            if verb == "put" and isinstance(extras, dict):
                nested_reason = extras.pop("reason", None)
                if nested_reason is not None:
                    if reason is not None:
                        raise BadInput(
                            "reason= was passed twice — top-level and inside args=",
                            next="pass reason= once, at the top level",
                        )
                    reason = nested_reason

        # graph-node-trust-state slice 1: the typed trust payload and the
        # trust-only edit are consumed before the handler's kwargs gate.
        trust_payload = (
            pop_trust_payload(args, _EXTRAS_KEY) if verb in TRUST_VERBS else None
        )
        writer_claim = (
            pop_writer_payload(args, _EXTRAS_KEY) if verb in WRITER_VERBS else None
        )
        if verb == "edit" and args.get("mode") == "trust":
            outer = current_revision_context()
            act_reason = (trust_payload or {}).get("reason")
            with _write_context(
                verb, kind, act_reason, store=self.store, claim=writer_claim
            ):
                return edit_trust(
                    self.store,
                    kind=kind,
                    ident=args.get("id"),
                    payload=trust_payload,
                    outer=outer,
                    actor=(outer.actor if outer is not None else None)
                    or current_background_actor()
                    or process_actor()
                    or "agent",
                )

        # The resolved-facets marker (``uncited=``/``under=`` origins
        # recorded for ``next=`` hint rendering) is dispatch-internal —
        # never let it reach a handler kwargs gate. The ``q='*'`` fold
        # marker is the same kind of channel: popped here and re-injected
        # only as the private ``_match_all_q`` kwarg, and only on
        # handlers that declare it (the paper family's bare-``queries=``
        # promotion gate, gr799613 review) — a caller-chosen query the
        # fold erased must not read as "no q=". The promotion-decision
        # marker travels the same channel as ``_paper_queries_decided``
        # so the handler stands down on dispatched calls instead of
        # re-deciding (an omitted kind= defaulted to paper never
        # promotes).
        origins = args.pop(_RESOLVED_FACETS_KEY, None)
        if args.pop(_Q_STAR_FOLDED_KEY, None) and "_match_all_q" in (
            _handler_accepted_kwargs(type(handler), verb)
        ):
            args["_match_all_q"] = True
        if args.pop(_PAPER_QUERIES_DECIDED_KEY, None) and "_paper_queries_decided" in (
            _handler_accepted_kwargs(type(handler), verb)
        ):
            args["_paper_queries_decided"] = True
        if (
            origins
            and verb == "search"
            and kind == "gripe"
            and args.get("view") in ("full", "body")
        ):
            args["_cohort_scope"] = {
                **{
                    k: args[k]
                    for k in ("include_ref_ids", "exclude_ref_ids")
                    if k in args and k not in origins
                },
                **{
                    key: value for entries in origins.values() for key, value in entries
                },
            }
        extras = args.pop(_EXTRAS_KEY, None)
        if verb == "get" and isinstance(extras, dict) and "retired" in extras:
            # ``args={'retired': True}`` spells ``view='retired'``
            # (gr548660). Normalise here, before the kwargs gate, so the
            # flag works uniformly on every kind's get() without each
            # handler declaring a `retired` kwarg — and the gate never
            # sees the alias key itself.
            extras = dict(extras)
            retired_flag = extras.pop("retired")
            if retired_flag:
                if args.get("view") not in (None, "retired"):
                    raise BadInput(
                        f'"retired": true conflicts with '
                        f"view={args['view']!r} — the tombstone read is "
                        "view='retired'",
                        next='get {"path": "<kind>/get", "id": "<handle>", "view": "retired"}',
                    )
                args["view"] = "retired"
        if verb == "get":
            extras, reading = _fold_get_full_flag(
                type(handler), method, kind, args, extras
            )
            if reading is not None:
                readings.append(reading)
            extras = _fold_get_dry_run(type(handler), method, kind, args, extras)
        skill_selector_hints = {"section", "heading", "lines", "offset"}
        if (
            verb == "get"
            and kind == "skill"
            and skill_selector_hints.intersection({*(extras or {}), *args})
        ):
            slug = str(args.get("id") or "<slug>").split("~", 1)[0]
            raise BadInput(
                "skill sections are addressed in id=, not section/heading/lines/offset",
                next=(
                    f"{render_verb('get', 'skill', id=f'{slug}~<heading>')} opens a section; "
                    f"{render_verb('get', 'skill', id=f'{slug}/toc')} lists headings"
                ),
            )
        if extras:
            accepted = self._accepted_kwargs(method)
            # Handlers that opt into an explicit ``args: dict``
            # parameter (today: ``random.get`` — slug minting takes
            # ``len`` / ``alphabet`` inside ``args=``) want the whole
            # extras dict passed through, NOT flattened into top-level
            # kwargs. Without this branch, ``get(kind='random',
            # view='slug', args={'len': 4})`` errored with
            # ``args= keys ['len'] not accepted by random.get`` and the
            # error breadcrumb confusingly suggested using ``args`` or
            # ``view`` as args-dict keys (round-2 picky F-1). Detect
            # the opt-in by signature membership and forward extras
            # via the ``args`` kwarg unchanged.
            if "args" in accepted:
                # gr475332: the passthrough used to skip key validation
                # entirely, so ``args={'bogus': 1}`` vanished. A handler
                # that declares ``ARGS_KEYS[verb]`` has every key it reads
                # out of ``args`` checked here; one with no declaration
                # stays lenient (a test pins that none in-repo do).
                declared = (getattr(type(handler), "ARGS_KEYS", None) or {}).get(verb)
                if declared is not None:
                    unknown = sorted(k for k in extras if k not in declared)
                    # gr484234: an args= key that actually names a real
                    # {kind}.{verb} kwarg is a misfiled top-level argument,
                    # not a bad args= key — promote it (an explicit
                    # top-level value wins the collision), the same lift
                    # mcp_slim applies to full-verb params one layer up.
                    # ``args`` itself is never promoted; what stays in
                    # ``unknown`` is genuinely unknown and rejected below.
                    # gr593341: "real kwarg" is the MRO-accepted set, not
                    # the override's own signature — a param the override
                    # forwards through its ``**_kw`` catch-all (todo.search
                    # → NumericRefHandler.search's ``sort=``) is real too;
                    # checking only the own signature refused
                    # ``search(kind='todo', args={'sort': 'recency'})``
                    # while gripe/quest take the same spelling.
                    promotable = [
                        k
                        for k in unknown
                        if k != "args"
                        and k in _handler_accepted_kwargs(type(handler), verb)
                    ]
                    # Snapshots for the corrected-call render (gr613469,
                    # review td680653): the hint replays the caller's own
                    # args={…} — a key the promotion lifts stays nested,
                    # never hoisted top-level where the verb's wire
                    # schema may not declare it.
                    caller_extras = dict(extras)
                    pre_promotion_args = dict(args)
                    if promotable:
                        promoted = _coerce_extras(
                            type(handler),
                            verb,
                            {k: extras.pop(k) for k in promotable},
                        )
                        # A top-level value the verb wrapper defaulted (not
                        # typed by this caller — search's ``page=1`` can't be
                        # passed at the top level over MCP at all) must not
                        # shadow the same key arriving explicitly through
                        # args=; otherwise the windowed views' advertised
                        # continuation ``args={'page': N}`` is silently
                        # dropped and the caller loops on page 1 (gr673370).
                        wrapper_defaulted = _WRAPPER_DEFAULTED_KWARGS.get(verb, ())
                        for k, v in promoted.items():
                            if (
                                k not in args
                                or args[k] is None
                                or k in wrapper_defaulted
                            ):
                                args[k] = v
                        unknown = sorted(set(unknown) - set(promotable))
                    if unknown:
                        swapped = _nearest_swapped(caller_extras, unknown, declared)
                        raise BadInput(
                            f"keys {unknown!r} not accepted by {kind}.{verb}; "
                            f"its args= keys are listed below",
                            options=_typed_kwargs(type(handler), verb, declared),
                            next=(
                                render_corrected_call(
                                    verb,
                                    {
                                        "kind": kind,
                                        **drop_wrapper_defaults(
                                            verb,
                                            {
                                                k: v
                                                for k, v in pre_promotion_args.items()
                                                if v is not None
                                            },
                                        ),
                                    },
                                    extras=swapped,
                                    top_level=verb_top_level(verb),
                                )
                                if swapped is not None
                                else None
                            ),
                        )
                # Keys that shadow a named parameter of the handler (python.get
                # folds them back in) get the same JSON-string coercion as the
                # flattened path.
                extras = _coerce_extras(type(handler), verb, extras)
                # Reads go through ``ArgsView``: a key the handler never
                # declared raises instead of reading back as None.
                args["args"] = (
                    ArgsView(extras, declared, f"{kind}.{verb} args=")
                    if declared is not None
                    else dict(extras)
                )
            else:
                # gr581237: ``args={'parent': N}`` is the near-miss
                # spelling of the parenting kwarg (``parent`` is the
                # todo link rel's name) — alias it before the gate.
                _alias_parent_id(accepted, verb, kind, extras, args)
                # gr635829: ``args={'title': …}`` is the same near-miss
                # one layer down — fold it onto text='s first line.
                _fold_title_kwarg(handler, verb, accepted, extras, args)
                # gr676945: the args= key gate must use the same MRO-aware
                # accepted set as the top-level strictness gate (gr593341) —
                # a key the override forwards through its **kw catch-all to
                # a base declaring it (memory.search → NumericRefHandler.
                # search's id_min=/id_max=) is a real kwarg, not an unknown
                # args= key. Own-signature-only checking refused the list
                # footer's advertised args={'id_min': N, 'id_max': M} on
                # every numeric-ref kind.
                mro_accepted = _handler_accepted_kwargs(
                    type(handler), verb
                ) | self._accepted_kwargs(method)
                unknown = self._unknown_extras(method, extras, mro_accepted)
                if unknown:
                    # Core params are top-level on the slim schema; list
                    # only what belongs inside args=.
                    core = set(CORE_PARAMS.get(verb, ())) | {"args"}
                    accepted_kwargs = _typed_kwargs(
                        type(handler), verb, {k for k in accepted if k not in core}
                    )
                    # gr530420: a legacy verb-level paging spelling nested
                    # in args= names no kind arg — say which canonical
                    # top-level kwarg to pass instead, not just that the
                    # args= key is unknown.
                    alias = next(
                        (k for k in unknown if k in _SEARCH_PAGING_SPELLINGS),
                        None,
                    )
                    # gr613469: lead with the corrected call — the same
                    # call, nearest accepted args= key swapped in — ahead
                    # of the shape-specific prose hint.
                    swapped = _nearest_swapped(extras, unknown, accepted)
                    corrected = (
                        render_corrected_call(
                            verb,
                            {
                                "kind": kind,
                                **drop_wrapper_defaults(
                                    verb,
                                    {k: v for k, v in args.items() if v is not None},
                                ),
                            },
                            extras=swapped,
                            top_level=verb_top_level(verb),
                        )
                        if swapped is not None
                        else None
                    )
                    # gr478557: gripe/todo comment via id= + text=, not args=.
                    shape_hint = (
                        f"to comment: {render_verb('put', kind, id='<N>', text='...')} with no args"
                        if verb == "put" and getattr(handler, "supports_comment", False)
                        else (
                            _search_paging_alias_next(alias, extras[alias])
                            if verb == "search" and alias is not None
                            else None
                        )
                    )
                    # gr813838: a status key on edit(kind='todo') is the
                    # tag door, not an edit kwarg — name the working
                    # call, not just the rejected keys. Todo-only: see
                    # _edit_status_tag_next.
                    status_hint = (
                        _edit_status_tag_next(kind, args, extras)
                        if verb == "edit" and "status" in unknown and kind == "todo"
                        else None
                    )
                    job_hints = []
                    if kind == "job" and verb == "search":
                        if {"executor", "state"}.intersection(unknown):
                            job_hints.append(
                                'search {"t": "job", "view": "count", "group_by": "meta.executor,state"}'
                            )
                        if "parent" in unknown:
                            job_hints.append(
                                f"{render_verb('search', 'job', under=extras['parent'])}"
                            )
                    raise BadInput(
                        f"keys {unknown!r} not accepted by {kind}.{verb}; "
                        f"its args= keys are listed below",
                        options=accepted_kwargs,
                        next=(
                            job_hints
                            + [h for h in (corrected, shape_hint, status_hint) if h]
                            or None
                        ),
                    )
                args.update(_coerce_extras(type(handler), verb, extras))

        self._apply_default_tags_policy(handler, verb, args)

        # Strip None args so handlers see absence as missing.
        clean = {k: v for k, v in args.items() if v is not None}

        # ``text=``/``body=`` near-miss (gr484230): one alias rewrite for
        # every kind, before the strictness gate below would refuse the
        # other spelling outright.
        _alias_prose_field(type(handler), verb, kind, clean)

        # ``title=`` near-miss (gr635829): on kinds whose title is the
        # first line of text=, fold it there before the strictness gate.
        _fold_title_kwarg(
            handler, verb, _handler_accepted_kwargs(type(handler), verb), clean
        )

        self._validate_mode(handler, verb, kind, clean)

        # gr334695: a caller kwarg that isn't one of this handler's own
        # explicit params, nor forwarded anywhere via its own **kwargs
        # catch-all (walking the cooperative-inheritance chain — see
        # :func:`_handler_accepted_kwargs`), would otherwise vanish into
        # a dead ``**_kw`` with no error and no effect — the exact shape
        # of gr333433 (todo put silently swallowed executor=/job_type=/
        # params=) and gr334153 (draft edit silently swallowed mode=/
        # where=, a data-loss bug). A verb method that deliberately wants
        # to ignore extras (a read-only stub that rejects the call
        # regardless of kwargs, or a kind that must stay lenient by
        # design) opts out with ``@tolerates_extra_kwargs``.
        if not getattr(method, TOLERATES_EXTRA_KWARGS_ATTR, False):
            accepted_top = _handler_accepted_kwargs(type(handler), verb)
            # Same near-miss at the top level (direct-dispatch payloads
            # only — no verb advertises ``parent`` to MCP clients).
            _alias_parent_id(accepted_top, verb, kind, clean)
            unknown_top = sorted(
                k
                for k in clean
                if k not in accepted_top
                and k not in _WRAPPER_DEFAULTED_KWARGS.get(verb, ())
            )
            if unknown_top:
                # Core params are top-level on the slim schema; the
                # options list names only what goes inside args=.
                core = set(CORE_PARAMS.get(verb, ())) | {"args"}
                accepted_list = _typed_kwargs(
                    type(handler),
                    verb,
                    {
                        k
                        for k in accepted_top
                        if k not in core and not k.startswith("_")
                    },
                )
                hint = (
                    f" — {kind}: the title is the first line of text="
                    if "title" in unknown_top and "text" in accepted_top
                    else ""
                )
                if not hint and verb == "search" and "scope" in unknown_top:
                    # gr632147: the slim schema advertises scope= on every
                    # kind, but only some searches implement it (with
                    # kind-specific meaning) — name the ones that do,
                    # computed from the live registry so the hint cannot
                    # drift from the handlers.
                    scope_takers = sorted(
                        k
                        for k, h in self.hub.handlers.items()
                        if "scope"
                        in _handler_accepted_kwargs(cast(type[Handler], type(h)), verb)
                    )
                    if scope_takers:
                        hint = " — kinds accepting scope=: " + ", ".join(scope_takers)
                if not hint and verb == "link" and "note" in unknown_top:
                    # gr676754: the schema advertises note= on every kind;
                    # name the ones whose link really takes it.
                    note_takers = sorted(
                        k
                        for k, h in self.hub.handlers.items()
                        if "note"
                        in _handler_accepted_kwargs(cast(type[Handler], type(h)), verb)
                    )
                    if note_takers:
                        hint = " — kinds accepting note=: " + ", ".join(note_takers)
                        from precis.store._consideration_ops import CONSIDER_RELATION

                        if _link_applies_reason(type(handler), clean):
                            # callerr:d1aeb3626a6e68cf: agents spell the
                            # edge's why note= on memory links; the
                            # helper gates on the kind and call shape.
                            if clean.get("rel") == CONSIDER_RELATION:
                                hint += (
                                    "; rel='considered' takes its why inside "
                                    "meta=: meta.verdict, meta.depth and meta.reason"
                                )
                            else:
                                hint += f"; on {kind} the edge's why is reason="
                if not hint and verb == "link" and "reason" in unknown_top:
                    # gr753970: reason= rides link's meta= door; name the
                    # kinds whose link really takes it for this call shape
                    # (rel='parent', mode='remove' and fan-in ids refuse it
                    # on every kind, so the hint stays silent there).
                    reason_takers = sorted(
                        k
                        for k, h in self.hub.handlers.items()
                        if _link_applies_reason(cast(type[Handler], type(h)), clean)
                    )
                    if reason_takers:
                        hint = " — kinds accepting reason=: " + ", ".join(reason_takers)
                if not hint and verb == "search":
                    # gr568808: a verb-level search knob on a kind that
                    # can't apply it refuses "not on <kind> yet" —
                    # never a silent drop, never a per-kind respelling.
                    not_yet = sorted(
                        k for k in unknown_top if k in _SEARCH_VERB_LEVEL_PARAMS
                    )
                    if not_yet:
                        hint = (
                            " — "
                            + " and ".join(f"{k}=" for k in not_yet)
                            + (" is" if len(not_yet) == 1 else " are")
                            + f" not on {kind} yet"
                        )
                dropped = [k for k in unknown_top if k in _DROPPABLE_TOP_LEVEL_KWARGS]
                # gr613469: lead with the corrected call — the same call,
                # each typo'd kwarg swapped for its nearest accepted
                # spelling — ahead of the drop-it prose.
                # ``scope=`` (find-in-ref) is not a typo of ``chunk_scope=``
                # (a title/body chunk filter that never scopes to a ref):
                # never offer that swap as the corrected call.
                swapped_top = (
                    None
                    if verb == "search" and "scope" in unknown_top
                    else _nearest_swapped(clean, unknown_top, accepted_top)
                )
                corrected = (
                    render_corrected_call(
                        verb,
                        {
                            "kind": kind,
                            **{
                                k: v
                                for k, v in drop_wrapper_defaults(
                                    verb, swapped_top
                                ).items()
                                if not k.startswith("_")
                            },
                        },
                        top_level=verb_top_level(verb),
                    )
                    if swapped_top is not None
                    else None
                )
                dropped_hint = (
                    f"{dropped} has no effect on {render_verb(verb, kind)} — "
                    "drop it (paging/mode belong to search and the verbs "
                    "that list them)"
                    if dropped
                    else None
                )
                raise BadInput(
                    f"{render_verb(verb, kind)} does not accept {unknown_top!r}"
                    f"{hint}; its args= keys are listed below",
                    options=accepted_list,
                    next=([h for h in (corrected, dropped_hint) if h] or None),
                )

        # F7: catch handler-signature-required kwargs that the caller
        # forgot, before ``method(**clean)`` raises a raw TypeError and
        # leaks Python signature internals through the [error:Internal]
        # envelope. Per-handler BadInput paths (e.g. NumericRefHandler.
        # link's "requires target=" check) still fire for *semantic*
        # requirements like "id must be paired with target"; this gate
        # only catches truly-missing keyword-only args with no default.
        missing = self._missing_required_kwargs(method, clean)
        if missing:
            accepted_kwargs = sorted(
                k for k in self._accepted_kwargs(method) if k != "args"
            )
            missing_str = ", ".join(f"{m}=" for m in missing)
            from precis.startup_skills import skill_kind_reason

            raise BadInput(
                f"{render_verb(verb, kind)} requires {missing_str}",
                options=accepted_kwargs,
                next=(
                    render_verb("get", "skill", id=f"precis-{verb}-help")
                    if skill_kind_reason(getattr(self.hub, "loadabilities", None))
                    is None
                    else f"supply {missing_str}; the accepted arguments are listed"
                    " as options"
                ),
            )

        try:
            with _write_context(
                verb,
                kind,
                reason,
                trust=producer_kwargs(
                    verb,
                    kind,
                    type(handler).trust_origin,
                    trust_payload,
                    current_revision_context(),
                )
                if verb in _WRITE_VERBS
                else None,
                store=self.store if verb in _WRITE_VERBS else None,
                claim=writer_claim,
            ) as wctx:
                # gr613469: record the call as dispatched so a refusal
                # raised inside the handler can re-render the caller's
                # own args (``corrected_call.retry_call`` / ``IN_FLIGHT_CALL``)
                # — a corrected call that dropped them would aim the
                # retry somewhere else.
                call_ctx = IN_FLIGHT_CALL.set((verb, kind, dict(clean)))
                try:
                    try:
                        prior_prose = None
                        if verb == "edit":
                            from precis.handlers.taxon import TaxonHandler

                            prior_prose = capture_prior_prose(
                                self.store,
                                kind,
                                clean,
                                resolve_node=(
                                    handler.resolve_node
                                    if isinstance(handler, TaxonHandler)
                                    else None
                                ),
                            )
                        response = method(**clean)
                        if verb in {"put", "edit"}:
                            response = sync_write_mentions(
                                self.store,
                                verb,
                                kind,
                                clean,
                                response,
                                previous=prior_prose,
                            )
                    except Upstream as exc:
                        # gr714744: an explicit mode='semantic' search
                        # whose embed leg failed gets one disclosed
                        # mode='hybrid' retry, not a bare refusal.
                        response = _semantic_hybrid_retry(
                            method, verb, kind, clean, exc
                        )
                finally:
                    IN_FLIGHT_CALL.reset(call_ctx)
            response = self._nudge_writer(kind, verb, wctx, response)
            act = getattr(wctx, "trust_act", None)
            if act is not None and act.target_id is None:
                response = replace(
                    response,
                    body=f"{response.body}\n{create_receipt(self.store, act)}",
                )
        except PrecisError as exc:
            if kind_was_defaulted:
                exc.cause = f"(searched kind={kind!r}) {exc.cause}"
            raise
        except Exception as exc:
            # A trust guard's refusal (migration 0214) is the caller's
            # input, not an internal error.
            if isinstance(exc, psycopg.errors.CheckViolation):
                refusal = trust_refusal(exc)
                if refusal is not None:
                    raise refusal from exc
            # Non-Precis exceptions get wrapped as ``Internal`` at
            # the dispatcher boundary; do the wrap here when the
            # kind was defaulted so the annotation lands on the
            # final rendered error rather than being lost in the
            # generic ``internal error: ...`` shape.
            if kind_was_defaulted:
                mapped = map_boundary_exception(exc)
                if mapped is not None:
                    mapped.cause = f"(searched kind={kind!r}) {mapped.cause}"
                    raise mapped from exc
                log.exception("internal error in defaulted-kind search")
                raise Internal(
                    f"(searched kind={kind!r}) internal error: "
                    f"{type(exc).__name__} (see server log)",
                    next="pass kind=<one kind> to search one kind; "
                    "file a gripe naming this call",
                ) from exc
            raise

        if verb == "get":
            # News URL/query reads report the concrete cache ref they served.
            read_id = args.get("id")
            if kind == "news" and response.ref_id is not None:
                read_id = response.ref_id
            self._bump_ref_read(kind, read_id)
            if args.get("view") is None or kind == "news":
                self._stamp_recalled(kind, read_id)
            if args.get("view") is None:
                response = self._append_trust_line(
                    handler, kind, args.get("id"), response
                )
        if kind_was_defaulted:
            response = self._tag_defaulted_kind(response, kind)
        if verb == "get" and self._is_id_empty(args.get("id")):
            response = self._maybe_append_kind_skill_footer(response, kind)
        from precis.handlers._interpret import interpreted

        return interpreted(response, readings)

    def _append_trust_line(
        self, handler: Handler, kind: str, ident: Any, response: Response
    ) -> Response:
        """Close a single-ref ``get`` of a converted kind with its trust
        stamp and content sha (graph-node-trust-state slice 1): the sha is
        what ``edit(mode='trust')`` names as ``expected_sha``. A memory also
        carries its claim-level grounding line (gr634490). Best-effort:
        a failed lookup never fails the read."""
        if (
            type(handler).trust_origin is None
            or ident is None
            or isinstance(ident, (list, tuple))
            or (isinstance(ident, str) and ident.strip().startswith("/"))
        ):
            return response
        store = self.store
        if store is None:
            return response
        try:
            footer = trust_footer(store, kind, ident)
            written = written_line(store, kind, ident) if footer is not None else None
            from precis.graph.garden.grounding import grounding_line

            grounding = (
                grounding_line(store, footer.ref_id)
                if footer is not None and kind == "memory"
                else None
            )
        except Exception:
            log.debug("trust line for %s %r failed", kind, ident, exc_info=True)
            return response
        if footer is None:
            return response
        # gr499041 (reopened): the runnable consider call is served once
        # per session across kinds, never in a read-scoped run — the
        # policy lives in served_line so view='trust' serves the same.
        line = served_line(footer)
        # The trust line stays last: the web lifts it off the end of the body.
        lead = f"{written}\n\n" if written else ""
        ground = f"{grounding}\n\n" if grounding is not None else ""
        return replace(
            response, body=f"{response.body.rstrip()}\n\n{ground}{lead}{line}"
        )

    @staticmethod
    def _nudge_writer(kind: str, verb: str, wctx: Any, response: Response) -> Response:
        """Tell an MCP session with no known model how to name itself, once
        per session and kind, on a memory or draft write
        (write-attribution; gr725421 for the draft side)."""
        writer = getattr(wctx, "writer", None)
        if (
            kind not in WRITER_NUDGE_KINDS
            or verb not in TRUST_VERBS
            or not writer
            or "session_id" not in writer
            or "model" in writer
        ):
            return response
        nudge = WRITER_NUDGE_DRAFT if kind == "draft" else WRITER_NUDGE
        from precis.utils.hint_ledger import was_shown

        if was_shown(nudge):
            return response
        return replace(response, body=f"{response.body.rstrip()}\n{nudge}")

    def _stamp_recalled(self, kind: str, ident: Any) -> None:
        """Record an agent read of one ref's own view (``refs.last_recalled_at``).

        Only a single concrete id of a ref-backed kind counts (``Handler.
        stamps_recall``) — not a batch, a ``/path`` list view, a search hit or
        a neighbour line. An in-process TTL cache absorbs repeat reads, and the
        stamp itself is ONE throttled UPDATE (no id lookup). Best-effort: a
        failed stamp never fails the read."""
        if not self.track_ref_reads:
            return
        try:
            if ident is None or isinstance(ident, (list, tuple)):
                return
            if isinstance(ident, str) and ident.strip().startswith("/"):
                return
            store = self.store
            handler = self.hub.handler_for(kind)
            if store is None or handler is None or not handler.stamps_recall:
                return
            key = (kind, str(ident).strip())
            cache = self.__dict__.setdefault("_recall_seen", OrderedDict())
            now = time.monotonic()
            seen = cache.get(key)
            if seen is not None and now - seen < _RECALL_TTL_S:
                cache.move_to_end(key)
                return
            store.touch_recalled_for(kind, key[1])
            cache[key] = now
            cache.move_to_end(key)
            while len(cache) > _RECALL_CACHE_MAX:
                cache.popitem(last=False)
        except Exception:
            log.debug("recall stamp skipped for %s %r", kind, ident, exc_info=True)

    def _bump_ref_read(self, kind: str, ident: Any) -> None:
        """Count one read of the focus ref in ``ref_reads`` (gr524009).

        Fires once per ``get`` that names a single concrete id — any
        view, any fisheye rung, a chunk or range get inside the ref —
        after the response is built, so the bump never breaks a read and
        a failed render never counts. Neighbour rows, 2hop counts,
        search hits and worker passes never reach here (the bump lives
        at the verb entry, never in a Store fetch helper). ``actor`` is
        ``human`` only when the call runs inside a browser write context
        (``human_write_context`` sets ``trust_origin='human'`` with the
        ``user:<abbrev>`` actor — the /eye route); every other caller is
        ``agent``, debounced on the acting user, the MCP session id or
        the declared client, in that order.

        Beyond the count, an agent read also writes an agent open to
        ``web_ref_views`` (Drive Return history) when the call carries a
        personal-MCP principal or a ``user:`` actor (revision context or
        process actor): the ref is resolved with ``drive_read_ref_id``
        and stamped by ``record_actor_open``. Browser reads return above
        and never count as agent opens."""
        if not self.track_ref_reads:
            return
        try:
            if ident is None or isinstance(ident, (list, tuple)):
                return
            if isinstance(ident, str) and ident.strip().startswith("/"):
                return
            store = self.store
            handler = self.hub.handler_for(kind)
            if store is None or handler is None or not handler.stamps_recall:
                return
            outer = current_revision_context()
            if outer is not None and outer.trust_origin == "human" and outer.actor:
                store.bump_ref_read_for(
                    kind, str(ident).strip(), actor="human", reader=outer.actor
                )
                return
            from precis.tool_ledger import _session_id, current_client

            reader = (
                (outer.actor if outer is not None else None)
                or current_background_actor()
                or process_actor()
                or _session_id()
                or current_client()
                or "agent"
            )
            store.bump_ref_read_for(
                kind, str(ident).strip(), actor="agent", reader=reader
            )
            from precis.acting_user import ACTOR_PREFIX
            from precis.user_context import current_principal

            account_actor = (
                outer.actor if outer is not None else None
            ) or process_actor()
            if current_principal() is not None or (
                account_actor is not None and account_actor.startswith(ACTOR_PREFIX)
            ):
                ref_id = store.drive_read_ref_id(kind, str(ident))
                if ref_id is not None:
                    store.record_actor_open(ref_id)
        except Exception:
            log.debug("ref_read bump skipped for %s %r", kind, ident, exc_info=True)

    @staticmethod
    def _validate_mode(
        handler: Handler, verb: str, kind: str, clean: dict[str, Any]
    ) -> None:
        """Validate a supplied ``mode=`` against ``KindSpec.modes``/
        ``edit_modes`` before the handler ever sees it (gr343755).

        Only ``put``/``edit`` carry a ``mode=`` vocabulary; other verbs
        are untouched. A no-op when ``mode=`` wasn't supplied (``clean``
        already has ``None`` values stripped, so "supplied" here means
        "the caller passed a non-``None`` value").

        Reads the three-way sentinel on the relevant ``KindSpec`` field
        (``modes`` for ``put``, ``edit_modes`` for ``edit``):

        - ``None`` (no ``mode=`` concept declared): leaves the current
          behaviour untouched — a handler that parses ``mode=`` itself
          (or ignores it) keeps doing so; this gate doesn't second-guess
          a kind that hasn't opted into the declared vocabulary.
        - ``()`` (declared but rejects every value): raises, naming the
          kind — the same "not accepted" shape as an unrecognised
          top-level kwarg.
        - non-empty tuple: membership check; raises listing the allowed
          values when ``mode`` isn't one of them.

        ``edit`` additionally exempts
        :data:`_EDIT_MODE_WRAPPER_DEFAULT` — see its docstring for why
        that specific value can never be trusted as caller intent.
        """
        if verb not in ("put", "edit"):
            return
        mode = clean.get("mode")
        if mode is None:
            return
        if verb == "edit" and mode == _EDIT_MODE_WRAPPER_DEFAULT:
            return
        allowed = handler.spec.edit_modes if verb == "edit" else handler.spec.modes
        if allowed is None:
            return
        if mode in allowed:
            return
        if allowed:
            options_str = " | ".join(repr(m) for m in allowed)
            raise BadInput(
                f"{render_verb(verb, kind)} only supports mode={options_str}, "
                f"got {mode!r}",
                options=list(allowed),
                next=render_verb(verb, kind, mode=allowed[0]),
            )
        raise BadInput(
            f"mode= is not accepted on {verb} for kind={kind!r}, got {mode!r}",
            next=f"omit mode= — {render_verb(verb, kind)} doesn't take one",
        )

    @staticmethod
    def _is_id_empty(id_val: Any) -> bool:
        """Whether a ``get()`` call's ``id=`` is effectively absent —
        the shape every kind's handler treats as "render the kind's own
        list/help landing surface" (``se``'s ``_render_list``, ``paper``'s
        ``_render_list_papers``, etc.), rather than reaching for a
        specific ref."""
        return id_val is None or (
            isinstance(id_val, str) and id_val.strip() in ("", "/")
        )

    def _maybe_append_kind_skill_footer(
        self, response: Response, kind: str
    ) -> Response:
        """Append the kind's skill-graph breadcrumb to a no-``id=``
        ``get()`` read (docs/backlog/skill-graph.md slice 4 — the kind's
        help/landing surface, whatever shape a specific handler gives it).

        Best-effort: :func:`~precis.skill_index.kind_skills.kind_skill_hint`
        already degrades to ``None`` on its own build failure, but the
        import + call is wrapped again here so a future refactor of that
        module can't turn "no hint" into "no response" for every kind's
        landing read.
        """
        try:
            from precis.skill_index.kind_skills import kind_skill_hint

            hint = kind_skill_hint(kind)
        except Exception:
            hint = None
        if hint is None:
            return response
        from dataclasses import replace as _replace

        return _replace(response, body=f"{response.body}\n\n{hint}")

    def _apply_default_tags_policy(
        self,
        handler: Handler,
        verb: str,
        args: dict[str, Any],
    ) -> None:
        """Apply ``PRECIS_DEFAULT_TAGS`` policy at the dispatch boundary.

        No-op if ``defaults`` is empty (env unset) or
        ``handler.spec.note_like`` is False (ingested kinds, fetched
        caches, generators don't accumulate session-context tags).
        Verb ``put`` on a note-like kind: merges defaults into
        ``args['tags']`` (caller's explicit-first ordering preserved, no
        dupes) and emits an info hint. Verb ``tag``: emits a suggestion
        hint for defaults missing from ``args.get('add')`` — **not**
        mutated, since ``tag`` is the agent's explicit op and silent
        mutation would surprise both agent and operator. Any other verb
        (get/search/edit/delete/link): no-op.

        Mutates ``args`` in place (``put`` only); returns ``None``.
        """
        defaults = self.default_tags_resolved
        if not defaults:
            return
        spec = handler.spec
        if not getattr(spec, "note_like", False):
            return
        # Processing an existing memory schedules derived work; it is not
        # a note write and must not acquire the session's creation tags.
        if verb == "put" and spec.kind == "memory" and args.get("mode") == "process":
            return

        from precis import default_tags as _dt
        from precis.hints import Hint

        if verb == "put":
            added = _dt.apply_to_put_args(args, defaults)
            if added:
                self.hub.emit_hint(
                    Hint(
                        text=("Added PRECIS_DEFAULT_TAGS to put: " + ", ".join(added)),
                        topic="default_tags.merged",
                    )
                )
        elif verb == "tag":
            missing = _dt.suggest_missing(args.get("add"), defaults)
            if missing:
                self.hub.emit_hint(
                    Hint(
                        text=(
                            "PRECIS_DEFAULT_TAGS suggested for tag add: "
                            + ", ".join(missing)
                        ),
                        topic="default_tags.suggested",
                    )
                )

    @staticmethod
    def _accepted_kwargs(method: Any) -> set[str]:
        """Return the set of explicit keyword names accepted by ``method``.

        ``self`` and any VAR_KEYWORD (``**kw``) catch-all are excluded
        — the catch-all is what we're working around. Used for the
        args= validation gate so ``**_kw`` no longer swallows typos.
        """
        sig = inspect.signature(method)
        return {
            name
            for name, p in sig.parameters.items()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
            and name != "self"
        }

    @classmethod
    def _unknown_extras(
        cls,
        method: Any,
        extras: dict[str, Any],
        accepted: set[str] | frozenset[str] | None = None,
    ) -> list[str]:
        """Return the args= keys the handler verb doesn't accept.

        ``accepted`` defaults to the resolved method's own explicit names;
        pass the MRO-aware set (gr676945) to also admit keys a ``**kw``
        catch-all forwards up the cooperative-inheritance chain.
        """
        if accepted is None:
            accepted = cls._accepted_kwargs(method)
        return sorted(k for k in extras if k not in accepted)

    @staticmethod
    def _missing_required_kwargs(method: Any, clean: dict[str, Any]) -> list[str]:
        """Return required kwargs of ``method`` missing from ``clean``.

        A parameter is required when it has no default value AND is
        keyword-accessible (``POSITIONAL_OR_KEYWORD`` or ``KEYWORD_ONLY``).
        ``self`` and the magic ``args`` extras-passthrough parameter
        are excluded; ``**kw`` catch-alls don't count as required.

        Used by :meth:`_invoke_handler` to convert what would have been
        a raw ``TypeError: ... missing 1 required keyword-only
        argument: 'id'`` into a clean ``BadInput`` envelope (F7).
        """
        sig = inspect.signature(method)
        missing: list[str] = []
        for name, p in sig.parameters.items():
            if name in ("self", "args"):
                continue
            if p.kind not in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            ):
                continue
            if p.default is not inspect.Parameter.empty:
                continue
            if name not in clean:
                missing.append(name)
        return missing

    def _render_failure(self, err: PrecisError) -> str:
        """Keep the error envelope first, then any required resolution receipts."""
        body = self.render_error(err)
        return body + "".join(
            f"\n[{h.level}] {h.text}" for h in self.hints.collect(required_only=True)
        )

    def _render(self, response: Response) -> str:
        out = [response.body]
        hints = self.hints.collect()
        for h in hints:
            out.append(f"\n[{h.level}] {h.text}")
        if response.cost:
            # Handlers return a fully-formatted cost string like
            # ``[cost: ~$0.0020 — cached]``. Don't prepend "— cost:" —
            # that produced the double-"cost:" trailer flagged by the
            # MCP critic ("— cost: [cost: ~$0.0020]").
            out.append(f"\n{response.cost}")
        return "".join(out)

    def _default_search_kind(self, search_kinds: list[str]) -> str | None:
        """Pick a sensible default kind for ``search()`` calls without one.

        Strategy:
          1. If the store has any live ref in a search-supporting
             kind, use the kind of the most recently updated one —
             this biases the default toward "what was the agent just
             working on?".
          2. Otherwise (no store, empty store), return None and let
             the caller raise the canonical missing-kind error.

        Returning None signals "I don't have a defensible default" so
        the dispatcher falls through to the explicit BadInput.
        """
        if self.store is None or not search_kinds:
            return None
        try:
            return self.store.most_recent_kind(kinds=search_kinds)
        except Exception:  # pragma: no cover — store outage etc.
            log.exception("most_recent_kind lookup failed")
            return None

    @staticmethod
    def _tag_defaulted_kind(response: Response, kind: str) -> Response:
        """Prepend a ``(searched kind=...)`` annotation to a response.

        Surfaced when the caller omitted ``kind=`` and the runtime
        defaulted to the most recently touched search-supporting
        kind. Naming it explicitly lets the caller see and steer
        the choice on retry.
        """
        from dataclasses import replace

        annotated = f"(searched kind={kind!r})\n{response.body}"
        return replace(response, body=annotated)

    def _kinds_for_verb(self, verb: str) -> list[str]:
        """Return the active kinds whose KindSpec supports ``verb``.

        Used by error paths so an "unknown kind" reply on a search
        request lists only kinds that *do* support search — agents
        that retry against the suggested options shouldn't cascade
        into a second error. (MCP critic MAJOR #12.)
        """
        out: list[str] = []
        for k in sorted(self.hub.kinds):
            handler = self.hub.handler_for(k)
            assert handler is not None  # every kind in hub.kinds has a handler
            if handler.spec.supports(verb):
                out.append(k)
        return out

    def _infer_sigil_kind(self, args: dict[str, Any], ident: str) -> None:
        """Pin ``kind`` from a leading address sigil (``¶`` → draft,
        ``§`` → paper). ``¶`` is kept in ``id`` (the draft handler matches
        on it); ``§`` is stripped to the bare ``slug~n`` paper resolves.

        Leaves ``id`` alone when the implied kind isn't in this build
        (fail downstream with a real "no such kind", not a silent
        mis-route). Raises on an explicit ``kind=`` that contradicts the
        sigil, mirroring the colon-prefix conflict check.
        """
        kind, keep_sigil = _SIGIL_KIND[ident[:1]]
        live_kinds = set(self.hub.kinds) if self.hub is not None else set()
        if kind not in live_kinds:
            return
        existing_kind = args.get("kind")
        if existing_kind is not None and existing_kind != kind:
            raise BadInput(
                f"id={ident!r} sigil implies kind={kind!r}, "
                f"conflicts with kind={existing_kind!r}",
                next=f"drop kind= — id={ident!r} already names the kind",
            )
        args["kind"] = kind
        if not keep_sigil:
            args["id"] = ident[1:]

    def _infer_slug_kind(self, args: dict[str, Any], ident: str) -> None:
        """Pin ``kind`` from a bare slug address (no ``kind:`` prefix, no
        sigil) when the slug uniquely identifies one live ref — e.g.
        ``wu22c~312`` → ``kind='paper'``. The ``~selector`` / ``/view``
        suffix stays on ``id`` for the handler to parse. No-op when the
        store is absent, ``kind=`` was already given, or the base slug is
        ambiguous / unknown (so a non-slug id falls through to the normal
        missing-kind error unchanged)."""
        if args.get("kind") is not None or self.store is None:
            return
        base = re.split(r"[~/?]", ident, maxsplit=1)[0].strip()
        if not base:
            return
        try:
            kind = self.store.kind_for_slug(base)
        except Exception:  # pragma: no cover — store outage etc.
            log.exception("kind_for_slug lookup failed")
            return
        live_kinds = set(self.hub.kinds) if self.hub is not None else set()
        if kind is not None and kind in live_kinds:
            args["kind"] = kind

    def _maybe_infer_python_kind(self, args: dict[str, Any], ident: str) -> bool:
        """Pin ``kind='python'`` on a ``<alias>::<qualname>`` id whose
        alias names a configured python root, so
        ``get(id='main::pkg.mod.sym', view='source')`` needs no
        ``kind=`` (gr648740 — a week of prod sessions burned on the
        "missing kind=" bounce for exactly this call shape). The id is
        left intact; the python handler's own errors (unknown symbol,
        gone worktree) stay reachable. No-op when ``kind=`` was already
        given, python is not live, or the alias is unknown."""
        if args.get("kind") is not None or self.hub is None:
            return False
        handler = self.hub.handler_for("python")
        owns_alias = getattr(handler, "owns_alias", None)
        if owns_alias is None:
            return False
        alias = ident.split("::", 1)[0].strip()
        try:
            if not owns_alias(alias):
                return False
        except Exception:  # pragma: no cover — registry probe outage etc.
            log.debug("python owns_alias probe failed", exc_info=True)
            return False
        args["kind"] = "python"
        return True

    def _maybe_infer_file_kind(self, args: dict[str, Any], ident: str) -> None:
        """Pin the owning file kind on a prose-file id (slug-form
        ``tex--graphene`` or path-form ``notes/meeting.md``) when
        exactly one live plaintext-family handler owns the addressed
        file on disk (gr648740 — ``get(id='tex--catalyst_landscape')``
        bounced on "missing kind=" although the slug named exactly one
        existing .tex file). Zero owners (unknown id) or 2+ owners (same
        stem under two extensions) fall through to the normal refusal:
        an ambiguous stem is never guessed."""
        if args.get("kind") is not None or self.hub is None:
            return
        owners = self._file_id_kinds(ident, "owns_existing_file")
        if len(owners) == 1:
            args["kind"] = owners[0]

    def _maybe_infer_get_address_kind(self, args: dict[str, Any], ident: str) -> None:
        """Pin ``kind`` for three kindless-``get`` id shapes (gr676949):
        a bare kind word, a served skill slug, a bare DOI.

        Runs in the no-``:`` branch of :meth:`_maybe_split_prefixed_id`
        after the ref-slug and file probes above, so a real ref slug or
        file that collides with one of these shapes still wins (refs
        checked first — a slug is an address; a kind word is not). Get
        only: ``put``/``edit``/… stay kind-required.
        """
        if self.hub is None:
            return
        live_kinds = set(self.hub.kinds)
        stripped = ident.strip()
        # ``id=`` that IS a live kind word — ``get(id='skill', q='gripe')``
        # reads as kind='skill'. The id moves to nothing (``q=``/``view=``
        # stay); a kind that needs an id gets its own refusal downstream.
        if stripped in live_kinds:
            args["kind"] = stripped
            args.pop("id", None)
            return
        # A served skill slug — ``get(id='precis-get-help')`` reads the
        # skill. The id stays whole (the handler parses a ``~N`` /
        # ``/view`` suffix itself).
        base = re.split(r"[~/?]", stripped, maxsplit=1)[0].strip()
        if base:
            from precis.taproot.notation import is_served_skill_slug

            if is_served_skill_slug(base):
                args["kind"] = "skill"
                return
        # A bare DOI — ``get(id='10.1021/x')`` reads the paper; the full
        # DOI stays on ``id=`` (never split on ``/`` for this shape).
        if "paper" in live_kinds and _BARE_DOI_RE.match(stripped):
            args["kind"] = "paper"

    def _maybe_route_draft_chunk(self, args: dict[str, Any], ident: str) -> bool:
        """Universal handles: route a draft chunk handle ``dc<id>`` (optionally with a
        relative operator ``^`` / ``+N`` / ``-lo..hi``) to the draft handler,
        which resolves it (drafts have no slug, so they can't go through the
        generic ``slug~ord`` chunk-handle rewrite). Confirms the base chunk
        exists so a bogus ``dc999`` falls through to a clean not-found.
        Returns ``True`` if it routed."""
        if self.store is None:
            return False
        m = _DRAFT_DC_RE.match(ident)
        if m is None:
            return False
        # A trailing operator must be a valid relative handle, else this is
        # not a draft address (``dc42garbage`` falls through). A ``~<sel>``
        # table selector (stable row/column ids — spreadsheet-tables 1a)
        # is a valid suffix too; the draft handler resolves it.
        suffix = m.group(2)
        if suffix:
            if suffix.startswith("~"):
                if not re.fullmatch(handle_registry.TABLE_SEL_PATTERN, suffix[1:]):
                    return False
            elif handle_registry.parse_relative(ident) is None:
                return False
        explicit = args.get("kind")
        if explicit is not None and explicit != "draft":
            return False
        try:
            if self.store.drafts.get_draft_chunk("dc" + m.group(1)) is None:
                return False
        except Exception:  # pragma: no cover — store outage etc.
            log.exception("draft chunk routing lookup failed")
            return False
        args["kind"] = "draft"
        args["id"] = ident
        return True

    def _maybe_route_plan_chunk(self, args: dict[str, Any], ident: str) -> bool:
        """Route a plan chunk handle ``pe<id>`` (optionally with a relative
        operator) to the plan handler, which parses the handle itself —
        same idea as ``_maybe_route_draft_chunk``: a plan node's handle IS
        its address, so the generic ``slug~ord`` rewrite must not see it
        (gr495745)."""
        if self.store is None:
            return False
        m = _PLAN_PE_RE.match(ident)
        if m is None:
            return False
        if m.group(2) and handle_registry.parse_relative(ident) is None:
            return False
        explicit = args.get("kind")
        if explicit is not None and explicit != "plan":
            return False
        try:
            if (
                self.store.drafts.get_draft_chunk(f"pe{m.group(1)}", kind="plan")
                is None
            ):
                return False
        except Exception:  # pragma: no cover — store outage etc.
            log.exception("plan chunk routing lookup failed")
            return False
        args["kind"] = "plan"
        args["id"] = ident
        return True

    def _maybe_infer_kind_from_relative(self, args: dict[str, Any], ident: str) -> bool:
        """Relative-handle navigation: route ``pc10+1`` / ``pc10-2..3``.

        Resolves the relative chunk handle to its kind + the per-kind chunk
        selector (e.g. ``slug~ord`` for a paper) and rewrites ``args`` so the
        existing per-kind ``get`` renders the target with no change. Returns
        ``True`` if it routed a relative handle, ``False`` otherwise (not a
        relative handle, unresolvable, out of range, or an explicit ``kind=``
        that disagrees) so the caller falls through untouched.
        """
        if self.store is None:
            return False
        try:
            resolved = self.store.chunks.resolve_relative(ident)
        except Exception:  # pragma: no cover — store outage etc.
            log.exception("resolve_relative lookup failed")
            return False
        if resolved is None:
            return False
        kind, selector = resolved
        explicit = args.get("kind")
        if explicit is not None and explicit != kind:
            return False
        args["kind"] = kind
        args["id"] = selector
        return True

    def _kind_supports_chunk_selectors(
        self, kind: str, public_id: str, ref_id: int
    ) -> bool:
        """Whether ``kind``'s ``get`` understands the ``slug~ord`` chunk
        selector this dispatcher synthesizes for a resolved chunk handle.

        Reads the explicit :attr:`KindSpec.supports_chunk_selectors` opt-in
        when the handler has declared it; falls back to the historical
        public_id-vs-ref_id numeric proxy (True for slug-addressed kinds,
        False for numeric-id kinds) when it hasn't. The fallback preserves
        existing routing for every hand-rolled slug-document handler
        (paper/patent/edgar/markdown/plaintext/tex/…) without requiring each
        one to declare the flag — but it's no longer the *only* signal: a
        kind that IS slug-addressed but whose ``get`` has zero ``~ord``
        grammar (gr311336: news, via ``CacheBackedHandler``) can now declare
        ``supports_chunk_selectors=False`` explicitly to opt out, and a
        kind that implements the grammar (news, once fixed) can declare
        ``True`` regardless of its id shape.
        """
        handler = self.hub.handler_for(kind) if self.hub is not None else None
        declared = (
            getattr(handler.spec, "supports_chunk_selectors", None) if handler else None
        )
        if declared is not None:
            return declared
        return public_id != str(ref_id)

    def _maybe_infer_kind_from_handle(
        self, args: dict[str, Any], ident: str, *, verb: str | None = None
    ) -> bool:
        """Universal-handle surface dispatch: route a universal handle.

        If ``ident`` is a well-formed, resolvable record handle, sets
        ``args['kind']`` from its 2-char type code and rewrites
        ``args['id']`` to the per-kind public id (slug or ``str(ref_id)``)
        so the existing handler resolves it unchanged. A trailing
        chunk/view selector (``pa123~0..5``, ``pa123/toc``) is reattached
        to the public id, parsed as on a slug.

        A soft-deleted/never-existed handle has nothing for
        ``resolve_handle`` (a live-row lookup) to return, but still
        *parses* — the syntactic fallback below routes those to the
        per-kind handler instead of bare-slug inference (gr192827: a
        soft-deleted gripe's own handle produced a misleading "id must be
        an integer" instead of ``Gone``).

        Returns ``True`` if routed, ``False`` otherwise (non-handle,
        unknown/chunk handle, or a disagreeing explicit ``kind=``), so
        the caller falls through to bare-slug inference untouched. One
        exception to a disagreeing ``kind=``: a convert redirect — the
        skills teach ``get(kind='paper', id='pa<id>')``, and that call
        keeps working after the ref became a datasheet (gr515477).
        """
        if self.store is None:
            return False
        # Split off a trailing ``~selector`` / ``/view`` so the base handle
        # parses; the suffix is reattached to the resolved public id below.
        mm = re.match(r"^([a-zA-Z]{2}\d+)([~/].*)$", ident.strip())
        base, suffix = (mm.group(1), mm.group(2)) if mm else (ident, "")
        normalized = handle_registry.normalize(base)
        if not handle_registry.is_well_formed(normalized):
            return False
        resolved = self.store.resolve_handle(normalized)
        if resolved is None:
            return self._maybe_route_unresolved_record_handle(args, normalized, suffix)
        if verb == "delete":
            # A merge can commit after preflight. Never rewrite a delete from
            # this exact resolution without checking it as well.
            self._check_delete_redirect(normalized, resolved)
        explicit = args.get("kind")
        if explicit is not None and explicit != resolved.kind:
            # A converted ref resolves under its NEW kind
            # (resolve_handle's converted_from_kind redirect, which
            # already emitted the nudge hint); when the caller's
            # explicit kind still names the handle's decoded —
            # pre-convert — kind, route it through instead of
            # NotFound-ing on the old handler. A merge redirect can't
            # reach this branch (merge keeps kind, so a disagreeing
            # explicit is a real mismatch there).
            parsed = handle_registry.parse(normalized)
            if (
                resolved.redirected_from is None
                or parsed is None
                or explicit != parsed[0]
            ):
                return False
        # The serving gate saw the caller's kind, before this redirect.
        # Recheck the resolved kind so a conversion cannot open a live-fetch
        # or paid handler through an otherwise allowed corpus handle.
        if resolved.redirected_from is not None:
            from precis.runtime.scope import current_scope

            if current_scope() == "read":
                from precis.workers.executors._sandbox_read_mcp import kind_refusal

                refusal = kind_refusal(verb or "get", resolved.kind)
                if refusal is not None:
                    raise BadInput(
                        refusal.splitlines()[0].removeprefix("[error:BadInput] "),
                        next="follow this converted handle outside the sandbox, "
                        "or read stored evidence of an allowed kind",
                    )
        if resolved.redirected_from is not None and _wants_retired_view(args):
            # A section successor still has to leave the tombstone reachable;
            # this check must precede the chunk-selector routing below.
            parsed = handle_registry.parse(normalized)
            args["kind"] = parsed[0] if parsed else resolved.kind
            args["id"] = (str(parsed[2]) if parsed else normalized) + suffix
            return True
        if resolved.chunk_id is not None:
            # Chunk handle → per-kind chunk selector. Slug-document kinds take
            # ``slug~ord`` (ChunkRow.ord == chunks.ord). A chunk handle takes
            # no further selector.
            if (
                suffix
                or resolved.chunk_ord is None
                or not self._kind_supports_chunk_selectors(
                    resolved.kind, resolved.public_id, resolved.ref_id
                )
            ):
                # A kind that explicitly opts out of chunk selectors wants
                # the raw handle at its own handler — pe<N> IS a plan
                # node's address (gr495745), so the slug~ord rewrite would
                # only produce a bogus slug.
                handler = self.hub.handler_for(resolved.kind) if self.hub else None
                if (
                    handler is not None
                    and getattr(handler.spec, "supports_chunk_selectors", None) is False
                ):
                    args["kind"] = resolved.kind
                    args["id"] = ident
                    return True
                # A numeric-chunk kind's ``jc<N>``/``gc<N>`` names exactly
                # one readable thing — the owning ref — so route it there
                # (gr593338) rather than falling through to a bare "id must
                # be an integer" that can't say WHICH ref owns the chunk.
                # Three carve-outs keep old behaviour: ``delete`` never
                # redirects a handle silently (see
                # ``_refuse_superseded_delete``), a selector suffix
                # (``jc<N>~2``) selects nothing on a chunk, and an eye
                # get (``extent=``) keeps the raw handle — the eye
                # focuses the chunk itself (a quest ``ql<N>`` entry's
                # text, not the quest's gist).
                if (
                    verb != "delete"
                    and resolved.chunk_ord is not None
                    and _asks_for_eye(args)
                ):
                    args["kind"] = resolved.kind
                    args["id"] = ident
                    return True
                if not suffix and resolved.chunk_ord is not None and verb != "delete":
                    from precis.hints import chunk_owner_hint

                    args["kind"] = resolved.kind
                    args["id"] = resolved.public_id
                    owner = (
                        handle_registry.try_format(resolved.kind, resolved.ref_id)
                        or f"{resolved.kind}:{resolved.ref_id}"
                    )
                    self.store.emit_hint(chunk_owner_hint(ident, owner))
                    return True
                # A view path on a chunk handle (``pc512/sentences``) is a
                # chunk-scoped read of the OWNING kind, not a further
                # selector on the chunk — route it as
                # ``<public_id>~<ord>/view`` so the handler's combined
                # form renders it (gr716229). Without this the kindless
                # single and batch reads of that shape declined here and
                # died in bare-slug inference. Kinds that don't understand
                # ``~ord`` grammar never reach this branch (the supports
                # check above); an unsupported view still refuses
                # honestly in the handler with its options list.
                if (
                    suffix.startswith("/")
                    and resolved.chunk_ord is not None
                    and verb != "delete"
                    and self._kind_supports_chunk_selectors(
                        resolved.kind, resolved.public_id, resolved.ref_id
                    )
                ):
                    args["kind"] = resolved.kind
                    args["id"] = f"{resolved.public_id}~{resolved.chunk_ord}{suffix}"
                    return True
                return False
            args["kind"] = resolved.kind
            args["id"] = f"{resolved.public_id}~{resolved.chunk_ord}"
            return True
        # resolve_handle already emitted the merge-redirect hint (via the
        # store's wired hint bus) if it followed a supersede; nothing to do here.
        door_extras = args.get(_EXTRAS_KEY)
        ref_door = isinstance(door_extras, dict) and (
            "redirect_to" in door_extras
            or "retire" in door_extras
            or "merge_into" in door_extras
            or "move_body_to" in door_extras
        )
        if resolved.redirected_from is not None and ref_door:
            # The paper redirect_to, retire, merge_into and move_body_to
            # doors operate ON the merged tombstone: rewriting id= to the
            # survivor (the transparent redirect below) would land the
            # re-point / un-retire / merge / body-carry on the wrong ref —
            # a merge_into aimed at a tombstone would fold the *survivor*
            # instead of refusing "already merged", and the gr548654
            # tombstone carry would read donor == survivor. Route the
            # decoded tombstone ref_id through instead so the handler can
            # resolve it with include_deleted (gr501446, gr509441,
            # gr509659).
            parsed = handle_registry.parse(normalized)
            # kind is the tombstone's own — decoded from the handle, not
            # resolved.kind: the survivor may have been converted to a
            # different kind, and the door still edits the dead ref.
            args["kind"] = parsed[0] if parsed else resolved.kind
            args["id"] = (str(parsed[2]) if parsed else normalized) + suffix
            return True
        args["kind"] = resolved.kind
        if ref_door:
            # The paper retire / redirect_to / merge_into / move_body_to
            # doors resolve the ref themselves
            # (``_resolve_ref_incl_retired``), so route
            # the decoded ref_id: a ``pa<id>`` handle must resolve by ref
            # id, never re-resolve through the cite_key — which can spell
            # like another kind's handle (``dr00``, gr524004).
            args["id"] = str(resolved.ref_id) + suffix
            return True
        handler = self.hub.handler_for(resolved.kind) if self.hub else None
        if getattr(handler, "handle_routes_by_ref_id", False) is True:
            if verb == "get":
                # The rewrite below turns the handle into bare ref-id
                # digits — to the cache handler a query-shaped string.
                # Under ``args={'literal': True}`` its stored-row guard
                # steps aside and those digits go upstream as a fresh
                # (possibly PAID) query — reject the contradictory pair
                # before it can spend (review td707055, gr702962).
                extras = args.get(_EXTRAS_KEY)
                if bool(args.get("literal")) or (
                    isinstance(extras, dict) and extras.get("literal")
                ):
                    raise BadInput(
                        f'"literal": true contradicts the resolved '
                        f"handle {normalized!r} — it names stored ref "
                        f"{resolved.ref_id}, but as a literal query its "
                        "digits would go upstream as a fresh call",
                        next=(
                            f"drop literal to read {normalized}, or pass the "
                            'query text itself with "literal": true'
                        ),
                    )
            # A query-derived slug (wikipedia's) reads as a fresh query on
            # the cache handler; the ref id is the exact stored row (gr702974).
            # Keep handle selectors distinct from legacy numeric slugs.
            args["id"] = (
                f"{resolved.kind}:{resolved.ref_id}{suffix}"
                if suffix.startswith("~") and verb == "get"
                else str(resolved.ref_id) + suffix
            )
        else:
            args["id"] = resolved.public_id + suffix
        parsed = handle_registry.parse(normalized)
        if (
            verb == "get"
            and resolved.redirected_from is not None
            and parsed is not None
            and parsed[0] == "memory"
            and resolved.kind != "memory"
        ):
            self._drop_memory_read_options(args)
        return True

    def _drop_memory_read_options(self, args: dict[str, Any]) -> None:
        """Memory read options cannot be interpreted by a different successor kind."""
        dropped = [
            key for key in ("view", "extent", "q") if args.pop(key, None) is not None
        ]
        if dropped:
            # Keep this in the response body: HintBus advice can be capped.
            args["_memory_redirect_note"] = (
                f"Dropped memory read options {', '.join(dropped)} "
                f"when redirecting to {args['kind']}."
            )

    def _redirect_retired_memory(self, args: dict[str, Any]) -> None:
        """Route memory tombstones to record or file/index successor addresses.

        ``resolve_handle`` owns stored-record redirects. This small bridge also
        covers numeric ids and non-ref successors (md sections, python
        symbols), which have no refs row to resolve.
        It runs before normal kind routing, so target visibility gates still run.
        """
        if self.store is None or args.get("kind") not in (None, "memory"):
            return
        raw = str(args.get("id") or "")
        parsed = handle_registry.parse(raw)
        if parsed is not None and parsed[0] == "memory" and not parsed[1]:
            ref_id = parsed[2]
        elif args.get("kind") == "memory" and raw.isascii() and raw.isdigit():
            ref_id = int(raw)
        else:
            return
        ref = self.store.get_ref(kind="memory", id=ref_id, include_deleted=True)
        if ref is None or ref.retired_at is None:
            return
        target = self.store.follow_supersede_address(ref_id)
        if target is None:
            return
        if target.startswith(("md:", "python:")):
            from precis.hints import merged_redirect_hint

            # File/index targets cannot enter resolve_handle's sandbox recheck.
            from precis.runtime.scope import current_scope

            kind, _, address = target.partition(":")
            if current_scope() == "read":
                from precis.workers.executors._sandbox_read_mcp import kind_refusal

                refusal = kind_refusal("get", kind)
                if refusal is not None:
                    raise BadInput(
                        refusal.splitlines()[0].removeprefix("[error:BadInput] "),
                        next="read this successor outside the sandbox",
                    )
            args["kind"], args["id"] = kind, address
            self._drop_memory_read_options(args)
            self.store.emit_hint(merged_redirect_hint(f"me{ref_id}", target))
        else:
            # Handle routing already ran for this call. Re-enter it with the
            # original handle so numeric ids follow cross-kind successors and
            # retain the redirected_from marker for the visibility gate.
            self._maybe_infer_kind_from_handle(args, f"me{ref_id}", verb="get")

    def _maybe_route_unresolved_record_handle(
        self, args: dict[str, Any], normalized: str, suffix: str
    ) -> bool:
        """Syntactic fallback for a well-formed record handle whose row
        ``resolve_handle`` can't find (soft-deleted or never existed).

        ``resolve_handle`` is a DB lookup, so it returns ``None`` for both
        a soft-deleted ref and a never-existed ref_id. Without this
        fallback both fell through to bare-slug inference, landing on
        ``_coerce_id``'s "id must be an integer" instead of the accurate
        ``Gone``/``NotFound`` the per-kind handler would raise given the
        bare integer id (gr192827).

        :func:`handle_registry.parse` needs no DB row — decodes the
        2-char code + decimal body from the string alone — so it still
        yields ``(kind, is_chunk, pk)``. Routed only for non-chunk
        handles (a chunk has no per-kind selector to synthesize without
        the row). Kinds where ``KindSpec.is_numeric`` (memory, todo,
        gripe, …) have a public id that IS ``str(ref_id)``, so
        ``str(pk)`` works as ``id=`` the same way a live handle's
        ``public_id`` would — routed through to the per-kind handler so
        it can still tell a soft-deleted row (``Gone``) from a
        never-existed one (``NotFound``). Slug-addressed kinds (e.g.
        paper) have no live row to read a slug from, so there's nothing
        to hand the per-kind handler — raise the honest ``NotFound``
        directly instead of falling through to bare-slug inference
        (which also finds nothing) and on to a "missing kind=" ``
        BadInput`` a caller can't act on by adding ``kind=`` (gr311329:
        a nonexistent ``pa5`` misdirected the caller to spell out a
        kind= that was never the problem). Slug kinds have no
        Gone-detection today regardless of routing (``get_ref`` already
        filters out soft-deleted rows before any handler sees them), so
        raising here loses nothing.
        """
        parsed = handle_registry.parse(normalized)
        if parsed is None:
            return False
        kind, is_chunk, pk = parsed
        explicit = args.get("kind")
        if explicit is not None and explicit != kind:
            return False
        if is_chunk:
            # gr534656: a ``pc<N>``-style handle that resolve_handle
            # missed fell through to the slug path, producing "paper
            # slug 'pc617977' not found" — misleading, since the input
            # was a *chunk* handle, not a slug. Name the three real
            # causes (never existed / another kind's chunk space / a
            # soft-deleted owner) off one indexed chunks lookup.
            raise self._unresolved_chunk_handle_error(normalized + suffix, kind, pk)
        handler = self.hub.handler_for(kind) if self.hub is not None else None
        if handler is None:
            return False
        extras = args.get(_EXTRAS_KEY)
        if isinstance(extras, dict) and (
            "retire" in extras or "merge_into" in extras or "redirect_to" in extras
        ):
            # The paper retire, merge_into and redirect_to doors resolve
            # tombstones themselves (_resolve_ref_incl_retired), so a
            # soft-deleted ``pa<id>`` still routes: without this,
            # ``args={'retire': False}`` — the undo —,
            # ``args={'merge_into': …}`` on a retired loser and
            # ``args={'redirect_to': …}`` on a half-tombstone (retired
            # with no superseded_by, gr524021) died on the NotFound below
            # before the handler could see them (gr509441, gr509659).
            args["kind"] = kind
            args["id"] = str(pk) + suffix
            return True
        if _wants_retired_view(args):
            # A retired handle with no live supersede target (a plain
            # retire, or a merge loser resolve_handle didn't follow)
            # still has a row to read under view='retired' (gr548660).
            # Route the decoded pk for slug kinds too — a tombstone has
            # no live slug, but its ref_id addresses it.
            args["kind"] = kind
            args["id"] = str(pk) + suffix
            return True
        if not handler.spec.is_numeric:
            raise self._unresolved_record_handle_error(kind, normalized + suffix, pk)
        args["kind"] = kind
        args["id"] = str(pk) + suffix
        return True

    def _kind_searches(self, kind: Any) -> bool:
        """Whether a recovery hint may name ``search`` for this ``kind=``.

        False only for one named kind whose spec has no search; an absent,
        comma-joined or ``*`` kind reaches the cross-kind search. A handler
        without a ``spec`` (a delegating or stand-in handler) is not known to
        lack search, so the hint keeps its search line, as before this check:
        a budget fit must never turn a served read into an internal error."""
        if not isinstance(kind, str):
            return True
        spec = getattr(self.hub.handler_for(kind), "spec", None)
        return spec is None or bool(spec.supports_search)

    def _search_hint(self, kind: str, tail: str) -> str | None:
        """``<a search of kind> <tail>``, or ``None`` for a kind with no search.

        A kind whose spec does not support ``search`` has no search wrapper
        (figure, plan, ...), so the call would not resolve: a recovery hint
        never names it.
        """
        handler = self.hub.handler_for(kind)
        if handler is None or not handler.spec.supports_search:
            return None
        return f"{render_verb('search', kind, q='...')} {tail}"

    def _unresolved_record_handle_error(
        self, kind: str, handle: str, pk: int
    ) -> PrecisError:
        """The error for a record handle ``resolve_handle`` missed.

        gr534656: the decimal body is one global sequence across kinds,
        so ``pa513234`` can name a live memory — the recovery then is
        the other kind's handle, not a blind search. One indexed
        ``refs`` lookup (the gripe's "keep it cheap" budget) tells the
        three cases apart: another kind's id space (name it + the real
        handle), a soft-deleted ref of the *same* kind (``Gone`` — slug
        kinds had no Gone-detection before this lookup), or a
        never-existed id (the plain search hint).
        """
        other = None
        if self.store is not None:
            try:
                other = self.store.fetch_refs_by_ids([pk], include_deleted=True).get(pk)
            except Exception:  # pragma: no cover — advisory lookup
                log.exception("unresolved-handle id-space lookup failed")
        if other is not None and other.kind != kind:
            real = handle_registry.try_format(other.kind, pk)
            state = "live" if other.retired_at is None else "deleted"
            return NotFound(
                f"{kind} {handle!r} not found — ref {pk} is a {state} "
                f"{other.kind!r} ref, not a {kind!r}"
                + (f" (its handle is {real})" if real else ""),
                next=(
                    f"{render_verb('get', other.kind, id=real)} for the "
                    f"{other.kind} that id actually names"
                    + (
                        f", or {search}"
                        if (search := self._search_hint(kind, f"to find a {kind}"))
                        else ""
                    )
                ),
            )
        if other is not None and other.retired_at is not None:
            return Gone(
                f"{kind} {handle!r} was soft-deleted",
                next=self._search_hint(kind, "to find existing"),
            )
        from precis.utils.slug_ref import nearest_handles

        return NotFound(
            f"{kind} {handle!r} not found",
            next=self._search_hint(kind, "to find existing"),
            options=(
                nearest_handles(self.store, kind, pk)
                if self.store is not None
                else None
            )
            or None,
        )

    def _unresolved_chunk_handle_error(
        self, handle: str, kind: str, chunk_id: int
    ) -> PrecisError:
        """The error for a chunk handle ``resolve_handle`` missed.

        gr534656: ``pc617977`` reads like a slug to the fallback below,
        which is how agents got "paper slug 'pc617977' not found" and
        kept re-issuing the same call. The input was a chunk handle, so
        name the space. One indexed ``chunks`` lookup
        (``chunk_owner_kind``, which includes retired owners) splits
        the cases: another kind's chunk space (``dc<N>`` on a paper
        chunk — mint the right code), a chunk whose owner was deleted
        (``Gone``), or a chunk that never existed."""
        owner = None
        if self.store is not None:
            try:
                owner = self.store.chunks.chunk_owner_kind(chunk_id)
            except Exception:  # pragma: no cover — advisory lookup
                log.exception("unresolved-chunk owner lookup failed")
        if owner is not None and owner != kind:
            real = handle_registry.try_format(owner, chunk_id, chunk=True)
            return NotFound(
                f"{handle!r} is a {kind}-chunk handle, but chunk "
                f"{chunk_id} belongs to a {owner!r}"
                + (f" — its handle is {real}" if real else ""),
                next=(
                    render_verb("get", owner, id=real)
                    if real
                    else render_verb("search", owner, q="...")
                ),
            )
        if owner is not None:
            return Gone(
                f"{handle!r} is a {kind}-chunk handle; chunk {chunk_id} "
                "exists but its owning ref was deleted",
                next=self._search_hint(kind, f"for a live {kind}"),
            )
        return NotFound(
            f"{handle!r} is a {kind}-chunk handle; no chunk {chunk_id} exists",
            next=(
                f"for the {kind} itself pass its slug or record handle"
                + (
                    f", or {search}"
                    if (search := self._search_hint(kind, "to find one"))
                    else ""
                )
            ),
        )

    def _dispatch_mixed_get(self, args: dict[str, Any]) -> Response | None:
        """Read heterogeneous self-identifying addresses through scalar routing."""
        idents = args.get("id")
        if not isinstance(idents, (list, tuple)) or not idents:
            return None
        kinds: list[str] = []
        for ident in idents:
            if not isinstance(ident, str):
                return None
            probe = {"id": ident}
            core_kind = core_kind_for(None, ident)
            if core_kind is not None:
                probe["kind"] = core_kind
            else:
                self._maybe_split_prefixed_id(probe, verb="get")
            if probe.get("kind") is None:
                return None
            kinds.append(probe["kind"])
        # The common kindless batch is same-kind — it falls through to
        # ``_infer_batch_kind`` for the handler's native batch path, so
        # probe first and only build per-address calls on a real mix.
        if len(set(kinds)) < 2:
            return None
        from precis.handlers._numeric_ref import COMPACT_BATCH_ID_CAP

        if len(idents) > COMPACT_BATCH_ID_CAP:
            raise BadInput(
                f"mixed-kind get accepts at most {COMPACT_BATCH_ID_CAP} IDs",
                next=f"split id= into batches of at most {COMPACT_BATCH_ID_CAP} handles",
            )
        children: list[dict[str, Any]] = []
        for ident, kind in zip(idents, kinds, strict=True):
            child = copy.deepcopy(args)
            child["id"] = ident
            # Scalar dispatch must resolve the original address exactly once:
            # a public slug may itself look like another live handle.
            child["kind"] = kind
            children.append(_batch_member(child))
        gate = _KIND_GATE.get()
        if gate is not None:
            for child in children:
                gate("get", child)
        responses = [self._dispatch_inner("get", child) for child in children]
        return Response(
            body="\n\n".join(
                f"{ident}\n{self._render(response)}"
                for ident, response in zip(idents, responses, strict=True)
            ),
            result_count=len(responses),
            result_ids=[
                ref_id
                for response in responses
                for ref_id in (
                    response.result_ids
                    if response.result_ids is not None
                    else [response.ref_id]
                    if response.ref_id is not None
                    else []
                )
            ],
            transient=any(response.transient for response in responses),
            images=tuple(image for response in responses for image in response.images),
        )

    def _infer_batch_kind(
        self, args: dict[str, Any], idents: Any, *, verb: str | None = None
    ) -> None:
        """``get(id=['pc1', 'pc2'])`` with no ``kind=``: infer the kind per
        handle via the single-id path. One shared kind → that kind's batch
        get with the rewritten public ids. Mixed reads fan out before this
        path; mixed writes refuse. Items that don't self-identify leave
        the call as is."""
        if args.get("kind") is not None or not idents:
            return
        if not all(isinstance(i, str) for i in idents):
            return
        kinds: list[str] = []
        rewritten: list[str] = []
        for ident in idents:
            sub: dict[str, Any] = {"id": ident}
            self._maybe_split_prefixed_id(sub, verb=verb)
            if sub.get("kind") is None:
                return
            kinds.append(sub["kind"])
            rewritten.append(sub["id"])
        distinct = sorted(set(kinds))
        if len(distinct) > 1:
            raise BadInput(
                f"id= list mixes kinds {distinct!r}; one batch needs one kind",
                next="split into one call per kind, e.g. "
                + ", ".join(f"{render_verb('get', k, id=[])}" for k in distinct),
            )
        args["kind"] = distinct[0]
        args["id"] = rewritten

    def _strip_id_junk(self, args: dict[str, Any]) -> list[tuple[str, str, str]]:
        """Trim pasted list-row tails off the address kwargs.

        Sized list/outline rows carry size cells and annotations
        (``pa259454~4..11\\t8kB``, ``gr537833 · 8kB``, ``me474312 ·
        3kB``, ``pc1232 (5k)``) that agents copy back wholesale as
        ``id=`` / ``target=``. Runs at the one boundary every verb
        passes through, so get/edit/tag/link/delete and batch
        ``id=[...]`` all get the same treatment per element. Returns
        ``(kwarg, original, cleaned)`` per rewrite so the caller can
        note what was actually read.
        """
        kind = args.get("kind")
        kind_s = str(kind).strip() if kind is not None else None
        rewrites: list[tuple[str, str, str]] = []
        slots: list[tuple[dict[str, Any], str, str | None]] = [
            (args, key, kind_s) for key in _ID_JUNK_ID_KEYS
        ] + [(args, key, None) for key in _ID_JUNK_TARGET_KEYS]
        extras = args.get(_EXTRAS_KEY)
        if isinstance(extras, dict):
            slots += [
                (extras, key, kind_s if key in _ID_JUNK_ID_KEYS else None)
                for key in _ID_JUNK_EXTRAS_KEYS
            ]
        for slot_args, key, slot_kind in slots:
            value = slot_args.get(key)
            if isinstance(value, str):
                if (cleaned := self._id_junk_stripped(value, slot_kind)) is not None:
                    slot_args[key] = cleaned
                    label = key if slot_args is args else f"args[{key}]"
                    rewrites.append((label, value, cleaned))
            elif isinstance(value, (list, tuple)):
                rewritten: list[Any] = []
                changed = False
                for item in value:
                    if (
                        isinstance(item, str)
                        and (cleaned := self._id_junk_stripped(item, slot_kind))
                        is not None
                    ):
                        rewritten.append(cleaned)
                        label = key if slot_args is args else f"args[{key}]"
                        rewrites.append((label, item, cleaned))
                        changed = True
                    else:
                        rewritten.append(item)
                if changed:
                    slot_args[key] = rewritten
        return rewrites

    def _id_junk_stripped(self, raw: str, kind: str | None) -> str | None:
        """``'pc1232 (5k)'`` → ``'pc1232'`` when the head self-identifies;
        ``None`` when nothing safe trims.

        The head must still name an address after the cut — a universal
        handle, a ``kind:id`` prefix, ref-id digits, or a resolvable slug
        — so a tail that leaves garbage (``'me1 extra words'``) and
        free-text ids (URLs, paths, queries, expressions) pass through
        untouched.
        """
        if kind is not None and any(
            k.strip() in _ID_JUNK_KEEP_KINDS for k in kind.split(",")
        ):
            return None
        s = raw.strip()
        if not s:
            return None

        def strip_punctuation(ident: str) -> str:
            head = ident.strip(_ID_PUNCT_TAIL)
            # Two trailing dots are part of an open-ended sentence window.
            if ident.rstrip(_ID_PUNCT_TAIL.replace(".", "")).endswith(
                ".."
            ) and re.search(r"/sentences/s[0-9]+$", head):
                return head + ".."
            return head

        m = re.search(r"\s", s)
        if m is not None:
            head = strip_punctuation(s[: m.start()])
            if (
                head
                and self._id_junk_tail(s[m.start() :])
                and self._id_junk_head_ok(head, kind)
            ):
                return head
            return None
        head = strip_punctuation(s)
        if head and head != s and self._id_junk_head_ok(head, kind):
            return head
        return None

    @staticmethod
    def _id_junk_tail(tail: str) -> bool:
        """Whether ``tail`` — which starts on whitespace — is a pasted
        size/annotation tail rather than part of the id."""
        sep_end = len(tail) - len(tail.lstrip())
        if "\t" in tail[:sep_end]:
            return True  # a pasted TSV row — the tab ends the id
        rest = tail[sep_end:]
        if rest[:1] in ("·", "—", "–"):
            return True  # the '· 3kB' size column / '— title' annotation
        # A bare '-' never counts: '42 - x' could be arithmetic text, and
        # the spaced relative op 'pc12 -1' must fall through to its own
        # (currently unresolvable) error rather than silently reading pc12.
        return bool(_ID_SIZE.fullmatch(rest) or _ID_SIZE_WRAPPED.fullmatch(rest))

    def _id_junk_head_ok(self, head: str, kind: str | None) -> bool:
        """Whether ``head`` alone still names an address — the gate
        keeping free-text ids (which legitimately contain spaces) whole."""
        sigil = head[:1]
        if sigil in _SIGIL_KIND:
            return self._id_junk_inner_ok(head[1:], _SIGIL_KIND[sigil][0])
        if ":" in head:
            prefix, _, rest = head.partition(":")
            live = set(self.hub.kinds) if self.hub is not None else set()
            return (
                prefix in live
                and prefix not in _ID_JUNK_KEEP_KINDS
                and bool(rest)
                and self._id_junk_inner_ok(rest, prefix)
            )
        return self._id_junk_inner_ok(head, kind)

    def _id_junk_inner_ok(self, ident: str, kind: str | None) -> bool:
        """The per-kind check behind :meth:`_id_junk_head_ok`: a
        universal handle, bare ref-id digits, or a slug that resolves
        to ``kind`` (or to any kind when ``kind`` is unset — the
        self-identifying shape ``_infer_slug_kind`` consumes)."""
        m = _ID_HANDLE_HEAD.match(ident)
        if m:
            try:
                handle_registry.kind_for_code(m.group(1))
            except KeyError:
                pass
            else:
                tail = m.group(3)
                if not tail or tail.startswith(("~", "/")):
                    return True
                if handle_registry.parse_relative(ident) is not None:
                    return True
                # 'pc10garbage' — fall through, may still slug-resolve
        if ident.isdigit():
            # A bare ref-id only means something for a kind that has a
            # handle code — the refs-backed kinds (paper, memory, …).
            # A codeless kind's numeric-looking arg (a calc expression's
            # leading term, …) stays whole. kind=None self-infers the
            # kind from the resolved row, which is coded by definition.
            return kind is None or any(
                _kind_has_handle_code(k.strip()) for k in kind.split(",") if k.strip()
            )
        if self.store is None:
            return False
        base = re.split(r"[~/?]", ident, maxsplit=1)[0].strip()
        if not base:
            return False
        try:
            found = self.store.kind_for_slug(base)
        except Exception:  # pragma: no cover — store outage etc.
            log.debug("kind_for_slug probe failed", exc_info=True)
            return False
        if found is None:
            return False
        return kind is None or found in {k.strip() for k in kind.split(",")}

    def _refuse_disabled_kind_prefix(self, prefix: str) -> None:
        """Raise ``Unsupported`` for a ``kind:id`` whose kind this build
        disabled at boot (gr676949 slice 3).

        ``get(id='tex:chapters/intro')`` on a host without ``PRECIS_ROOT``
        used to fall through to the bare ``missing kind=`` refusal, which
        named neither the id's kind nor the way out. The cause says the
        kind is disabled on this host (with the boot-time reason); the
        breadcrumb is :func:`_disabled_kind_next` (the disabled-kinds
        skill, plus a worker's two actions for a file kind, or the
        do-not-retry Python guidance for ``python`` without
        ``PRECIS_PYTHON_ROOTS``), or — when
        the deployment serves the kind from another node — that node's
        role (never its hostname, gr681314)
        and the skill, without the worker's actions: the role is the
        read-only fallback ``precis-get-help`` documents for a kind this
        process lacks. No-op when the prefix is not a registered kind.
        """
        if self.hub is None:
            return
        verdict = getattr(self.hub, "loadabilities", {}).get(prefix)
        if verdict is None or verdict.loaded:
            return
        reason = verdict.reason or "disabled"
        routes: list[tuple[str, str]] = []
        store = getattr(self.hub, "store", None)
        if store is not None:
            try:
                routes = store.find_kind_provider_routes(prefix)
            except Exception:  # pragma: no cover - missing table / DB error
                routes = []
        # A node role that serves the kind is the way on: "read it
        # there" and the worker lines ("do not retry", park the todo)
        # contradict. The label names the role, never the hostname
        # (gr681314); the role-suffix → hostname mapping lives only in
        # gated operator surfaces (fleet view, job logs).
        labels = node_role_labels(routes)
        hints = (
            [
                f"kind {prefix!r} routes through the {', '.join(labels)} "
                "— read it there (read-only here)",
                _KINDS_DISABLED_POINTER,
            ]
            if labels
            else self._disabled_kind_hints(prefix, reason)
        )
        raise Unsupported(
            f"kind {prefix!r} is disabled on this host ({reason})",
            next=hints,
        )

    def _maybe_split_prefixed_id(
        self, args: dict[str, Any], *, verb: str | None = None
    ) -> None:
        """D1: extract a self-identifying kind from ``id=`` into
        ``args['kind']``.

        Two grammars: ``kind:identifier[~selector]`` colon prefix (same
        grammar ``link=``/``unlink=`` use — ``id='paper:chung19~4'`` →
        ``kind='paper', id='chung19~4'``; ``id='chung19~4'`` unchanged, no
        colon) or a leading **address sigil**, which *is* the kind tag
        (``id='¶YP377G'`` → ``kind='draft'``, sigil kept;
        ``id='§chung19~4'`` → ``kind='paper'``, sigil stripped).

        Fires only when ``id`` is a string with exactly one ``:`` before
        any ``/``/``~``/``?``, the prefix is a live kind, and any
        already-set ``kind=`` matches the prefix (else ``BadInput``, never
        silent override). Path views (``id='/recent'``) are skipped.
        Anything else passes through unchanged.
        """
        ident = args.get("id")
        if isinstance(ident, (list, tuple)):
            self._infer_batch_kind(args, ident, verb=verb)
            return
        if not isinstance(ident, str):
            return
        # Address sigil (``¶`` draft chunk, ``§`` paper citation) is
        # self-identifying — route it before the colon logic. The draft
        # skill documents ``get(id='¶handle')`` with no ``kind=``.
        if ident[:1] in _SIGIL_KIND:
            self._infer_sigil_kind(args, ident)
            return
        # Leading slash → path view (/recent etc.). Don't extract.
        if ident.startswith("/"):
            return
        if ":" not in ident:
            # a draft chunk handle ``dc<id>`` (optionally with a
            # ``-B+A`` reading window) routes to the draft handler, which
            # parses the window. Drafts have no slug, so the generic
            # chunk-handle path below can't rewrite them to ``slug~ord``.
            if self._maybe_route_draft_chunk(args, ident):
                return
            # Same for a plan chunk handle ``pe<id>`` — its own grammar.
            if self._maybe_route_plan_chunk(args, ident):
                return
            # Universal handles relative navigation: ``pc10+1`` / ``pc10-2..3`` /
            # ``pc10^`` resolves against current structure to a per-kind
            # chunk selector. Try this before the absolute-handle path
            # (a relative handle is not a well-formed absolute one).
            if self._maybe_infer_kind_from_relative(args, ident):
                return
            # a universal handle (``<2-char code><decimal id>``)
            # self-identifies — resolve it to (kind, public_id) before the
            # bare-slug fallback, so it isn't mis-read as a slug.
            if self._maybe_infer_kind_from_handle(args, ident, verb=verb):
                return
            # No ``kind:`` prefix and no sigil — try resolving a bare
            # slug (optionally with a ``~selector`` / ``/view``) to its
            # owning kind, so ``get(id='wu22c~312')`` self-identifies as
            # the paper that owns ``wu22c``.
            self._infer_slug_kind(args, ident)
            # A prose-file id (``tex--graphene``, ``notes/meeting.md``)
            # names its kind via the extension of the file it addresses
            # (gr648740).
            self._maybe_infer_file_kind(args, ident)
            # gr676949: a bare kind word (``get(id='skill', q='gripe')``),
            # a served skill slug, or a bare DOI self-identifies too.
            if verb == "get" and args.get("kind") is None:
                self._maybe_infer_get_address_kind(args, ident)
            return
        # Only honour a colon that comes before any selector / view
        # path separator. ``markdown:notes/a.md`` is fine; ``foo/bar:x``
        # is not — the colon there isn't a kind prefix.
        for sep in ("/", "?"):
            if sep in ident and ident.find(sep) < ident.find(":"):
                return
        prefix, _, rest = ident.partition(":")
        prefix = prefix.strip()
        if not prefix or not rest:
            return
        live_kinds = set(self.hub.kinds) if self.hub is not None else set()
        if prefix not in live_kinds:
            # A prefix naming a registered-but-disabled kind is not an
            # unknown id — name the disabled kind instead of bouncing on
            # the bare "missing kind=" (gr676949: ``get(id='tex:<slug>')``
            # on a host without PRECIS_ROOT).
            self._refuse_disabled_kind_prefix(prefix)
            # Not a recognised kind prefix — but ``<alias>::<qualname>``
            # is the python kind's address grammar and no other live
            # kind uses ``::``, so when the alias names a configured
            # python root the id self-identifies (gr648740: prod
            # get(id='main::pkg.mod.sym', view='source') calls bounced
            # on "missing kind=" for a week). Anything else passes
            # through unchanged — better to surface a "no such kind"
            # error downstream than eat a legitimate identifier that
            # happens to contain ":".
            self._maybe_infer_python_kind(args, ident)
            return

        existing_kind = args.get("kind")
        if existing_kind is not None and existing_kind != prefix:
            raise BadInput(
                f"id={ident!r} prefix kind={prefix!r} conflicts with "
                f"kind={existing_kind!r}",
                next=(
                    f"drop one: either pass id={rest!r} with "
                    f"kind={prefix!r}, or pass id={ident!r} without kind="
                ),
            )
        args["kind"] = prefix
        base, selector, _ = rest.partition("~")
        handler = self.hub.handler_for(prefix) if self.hub else None
        if (
            verb == "get"
            and selector
            and base.isascii()
            and base.isdecimal()
            and getattr(handler, "handle_routes_by_ref_id", False) is True
        ):
            # An explicit ref selector must not become a bare numeric slug.
            return
        args["id"] = rest
        # Only memory reads need nested handles (memory:meN). Other
        # kinds and writes retain literal identifiers, including conv:co123.
        if verb == "get" and prefix == "memory":
            self._maybe_infer_kind_from_handle(args, rest, verb=verb)
