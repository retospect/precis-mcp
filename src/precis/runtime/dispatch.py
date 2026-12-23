"""Dispatch core content and the handlers installed in this process."""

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
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import psycopg

from precis.content import core_kind_for, core_kinds
from precis.content import gate as content_gate
from precis.corrected_call import (
    IN_FLIGHT_CALL,
)
from precis.errors import (
    BadInput,
    Denied,
    Internal,
    NotFound,
    PrecisError,
    RateLimited,
    Unsupported,
    Upstream,
)
from precis.mcpd.verbcall import render_verb
from precis.protocol import (
    _ALL_VERBS,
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
from precis.store._salience import current_background_actor
from precis.store.pool_health import (
    UNREACHABLE_CAUSE,
    UNREACHABLE_NEXT,
    diagnose_pool,
)
from precis.store.revision_context import (
    current_revision_context,
    process_actor,
)
from precis.utils import handle_registry
from precis.utils.http import VendorError
from precis.utils.secret_scan import mask_secrets

if TYPE_CHECKING:
    pass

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

_WRAPPER_DEFAULTED_KWARGS: dict[str, frozenset[str]] = {
    "edit": frozenset({"mode", "verdict"}),
    "link": frozenset({"mode"}),
    "search": frozenset({"page"}),
}

_EXTRAS_KEY = "__extras__"
_EDIT_MODE_WRAPPER_DEFAULT = "find-replace"
_MAX_BYTES_VIEWS: dict[str, tuple[str | None, ...]] = {
    "job": (None, "full", "result"),
    "skill": (None, "full", "toc", "rulings"),
}
_ERROR_TYPE_RE = re.compile(r"^\[error:(\w+)\]")


def request_actor() -> str:
    """Resolve the same request attribution for legacy and Content writes."""
    outer = current_revision_context()
    if outer is not None and outer.actor is not None:
        return outer.actor
    return current_background_actor() or process_actor() or "agent"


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


def _asks_for_eye(args: dict[str, Any]) -> bool:
    """Check whether the requested view owns response sizing."""
    from precis.handlers._eye import is_eye_view

    extras = args.get(_EXTRAS_KEY)
    if args.get("extent") is not None or (
        isinstance(extras, dict) and extras.get("extent") is not None
    ):
        return True
    view = args.get("view")
    return view is not None and is_eye_view(str(view))


def _check_get_max_bytes(args: dict[str, Any]) -> dict[str, Any]:
    """Admit the dial before get can route around the bounded renderers."""
    raw_extras = args.get(_EXTRAS_KEY)
    extras = raw_extras if isinstance(raw_extras, dict) else {}
    if args.get("max_bytes") is None and extras.get("max_bytes") is None:
        return args

    kind, ident, view, q = (args.get(key) for key in ("kind", "id", "view", "q"))
    views = _MAX_BYTES_VIEWS.get(kind, ()) if isinstance(kind, str) else ()
    rerouted = (
        _asks_for_eye(args)
        or any(extras.get(key) is not None for key in ("id", "view", "q", "reason"))
        or args.get("reason") is not None
        or bool(extras.get("retired"))
        or any(_flag_truthy(p.get("full")) for p in (args, extras))
    )
    if (
        view in views
        and not rerouted
        and q is None
        and isinstance(ident, list)
        and ident
    ):
        return args
    raise BadInput(
        "max_bytes applies to an explicit id list without a query or extent",
        next="drop max_bytes or name a batch of jobs or skills",
    )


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

    def _resolve_content_address(
        self, verb: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        """Resolve codes and handles before applying the existing checks.

        The tool boundary also calls this inside its authenticated request scope,
        before removing wrapper defaults. A resolved kind prevents a second read.
        """
        raw_id = args.get("id")
        kind = args.get("kind")
        if kind is None and content_gate.route(args)[0] is not None:
            # The private-kind refusal owns this address. Do not probe a
            # public record to infer a kind before that refusal runs.
            return args
        if kind is None:
            kind = core_kind_for(None, raw_id)
        if isinstance(kind, str) and "," not in kind:
            kind = self._expand_kind_code(kind)
            verdict = self.hub.loadabilities.get(kind)
            if verdict is not None and not verdict.loaded:
                reason = verdict.reason or "disabled"
                raise Unsupported(
                    f"{kind}: {reason}", next=self._disabled_kind_hints(kind, reason)
                )
            if kind != args.get("kind"):
                return {**args, "kind": kind}
        if (
            kind is None
            and verb in {"get", "edit", "tag", "link", "delete"}
            and isinstance(raw_id, int | str)
            and not isinstance(raw_id, bool)
            and not self._is_id_empty(raw_id)
        ):
            from precis.content.handler import probe_record_type

            parsed = handle_registry.parse(raw_id) if isinstance(raw_id, str) else None
            if parsed is not None and not parsed[1]:
                owner = self.hub.handler_for(parsed[0])
                if owner is not None and not owner.spec.uses_legacy_content:
                    return {**args, "kind": parsed[0]}
            if parsed is not None:
                raise Unsupported(
                    f"{parsed[0]}: not on the new layout yet",
                    next="use an available kind and its handle",
                )

            handler = next(
                (
                    self.hub.handler_for(k)
                    for k in sorted(core_kinds())
                    if self.hub.handler_for(k) is not None
                ),
                None,
            )
            if handler is None and self.store is None:
                raise Unsupported(
                    "record: store required",
                    next="bind PRECIS_DATABASE_URL or use a store-backed host",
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
        private, _ = content_gate.route(args)
        if private is not None:
            return self._render_failure(
                Unsupported(
                    f"private {private} id or kind is unavailable in this host",
                    next="use only the requested public kind and its own identifiers",
                )
            ), True
        return self._dispatch_status(verb, args, fold=fold)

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
        from precis._result_budget import fit_result_body, read_shape

        shape = read_shape(verb, args)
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
                _refuse_envelope_denied_verb(verb, args, self.hub)
                _refuse_agent_secrets(verb, args, self.hub)
                if batch_child:
                    response = self._dispatch_with_retry(verb, args, batch_child=True)
                else:
                    response = self._dispatch_with_retry(verb, args)
                body = self._render(response)
                rendered = body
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

    def _dispatch_inner(self, verb: str, args: dict[str, Any]) -> Response:
        """Dispatch to a selected content kind or one of the registered support handlers."""
        if verb == "search" and core_kind_for("memory"):
            extras = args.get(_EXTRAS_KEY)
            search_args = {**extras, **args} if isinstance(extras, dict) else args
            if (
                str(search_args.get("view") or "").strip() == "dreamable"
                or "angle" in search_args
                or "like" in search_args
            ):
                kinds = str(args.get("kind") or "").split(",")
                if any(core_kind_for(k.strip()) == "memory" for k in kinds):
                    raise BadInput(
                        "memory's dreaming search has not moved to the new layout",
                        next='search {"t": "memory", "q": "..."}',
                    )
        core_kind = core_kind_for(args.get("kind"), args.get("id"))
        if core_kind is not None:
            return self._dispatch_content(verb, args, kind=core_kind)
        return self._dispatch_copied(verb, args)

    @staticmethod
    def _is_cross_kind_request(kind: str) -> bool:
        normalized = kind.strip().lower()
        return (
            normalized in _CROSS_KIND_ALIASES
            or normalized == CROSS_KIND_SOURCE_ALIAS
            or "," in kind
        )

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
        # Skills and spoken handles own batch formatting. Jobs resolve one
        # at a time so an inaccessible run cannot hide a readable sibling.
        batch_owner = (
            owner is not None
            and (
                type(owner).legacy_arguments
                or named == "handle"
                or core_kind_for(named) is not None
            )
            and _get_takes_id_list(type(owner))
        )
        if verb == "get" and not batch_owner and args.get("id") == []:
            raise BadInput("id list is empty", next="supply at least one id")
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
            opt_in = {"seal", "conv", "conv_turn"}
            defaults = set(enabled) - opt_in
            if requested is not None and "*" in requested:
                requested = sorted(defaults.union(requested) - {"*"})
            selected = [
                k
                for k in enabled
                if k in (defaults if requested is None else requested)
            ]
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
        if kind is None:
            raise BadInput(
                "missing kind",
                options=self._kinds_for_verb(verb),
                next=self._missing_kind_hints(verb, args),
            )
        if kind == "ref":
            raise BadInput(
                "name the record kind",
                next=self._generic_ref_hint(kind, args.get("id")),
            )
        handler = self.hub.handler_for(kind) if isinstance(kind, str) else None
        if (handler is not None and handler.spec.uses_legacy_content) or (
            handler is None
            and isinstance(kind, str)
            and handle_registry.is_known_kind(kind)
        ):
            raise Unsupported(
                f"{kind or 'content'}: not on the new layout yet",
                next="use an available kind and its handle",
            )
        # An unknown spelling reaches _resolve_handler and gets the live
        # options for this verb. A retired identifier stays unavailable.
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
        text = clean.get("text")
        if verb in {"put", "edit"} and isinstance(text, dict) and "$ref" in text:
            raise BadInput(
                "text does not support $ref substitution",
                next="read the source and supply the literal text",
            )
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
        if (
            kind == "skill"
            and verb == "get"
            and clean.keys() & {"section", "heading", "lines", "offset"}
        ):
            address = clean.get("id")
            slug = (
                address.split("~", 1)[0].removesuffix("/toc")
                if isinstance(address, str)
                else ""
            )
            slug = slug or "<slug>"
            raise BadInput(
                "Choose a skill section in the id.",
                next=(
                    f"{render_verb('get', 'skill', id=f'{slug}~<heading>')} opens a section. "
                    f"{render_verb('get', 'skill', id=f'{slug}/toc')} lists headings."
                ),
            )
        if (
            kind == "skill"
            and verb == "get"
            and clean.get("extent") == "verbatim"
            and clean.get("q") is not None
            and isinstance(clean.get("id"), str)
            and clean["id"].strip()
        ):
            clean.pop("extent")
            clean.pop("view", None)
        legacy_eye = (
            legacy_arguments and verb == "get" and clean.get("extent") is not None
        )
        eye = legacy_eye
        method = handler.eye if eye else getattr(handler, verb)
        if eye:
            clean.pop("view", None)
        if legacy_arguments or kind in {"handle", "profile", "schema"}:
            clean = {key: value for key, value in clean.items() if value is not None}
            method_name = "eye" if legacy_eye else verb
            accepted = _handler_accepted_kwargs(type(handler), method_name)
            declared = (
                handler.ARGS_KEYS.get(verb, frozenset())
                if not legacy_eye
                else frozenset()
            )
            if extras and declared:
                stray = sorted(extras.keys() - accepted - declared)
                if stray:
                    raise BadInput(
                        f"keys {stray!r} not accepted by {kind}.{verb}",
                        options=sorted(accepted | declared),
                        next="drop unsupported arguments and retry",
                    )
            unknown = sorted(
                set(clean)
                - accepted
                - declared
                - _WRAPPER_DEFAULTED_KWARGS.get(verb, frozenset())
            )
            if unknown:
                raise BadInput(
                    f"{render_verb(verb, kind)} does not accept {unknown!r}",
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
        token = IN_FLIGHT_CALL.set((verb, kind, dict(clean)))
        try:
            return method(**clean)
        finally:
            IN_FLIGHT_CALL.reset(token)

    def _expand_kind_code(self, kind: str) -> str:
        """Expand a record code only if it cannot shadow a registered kind."""
        if kind in self.hub.kinds:
            return kind
        try:
            resolved, is_chunk = handle_registry.kind_for_code(kind)
        except KeyError:
            return kind
        return resolved if not is_chunk else kind

    def _generic_ref_hint(self, kind: str, raw_id: Any) -> str | None:
        """Suggest an explicit path without consulting the old ref tables."""
        if kind != "ref":
            return None
        if isinstance(raw_id, str):
            parsed = handle_registry.parse(raw_id.strip())
            if parsed is not None and not parsed[1]:
                return (
                    f"{raw_id!r} is a {parsed[0]} handle — "
                    f"{render_verb('get', parsed[0], id=raw_id.strip())} works, "
                    "the path names the kind"
                )
        return (
            f"name the record kind in the path, for example "
            f"{render_verb('get', 'memory', id='me123')} or "
            f"{render_verb('get', 'todo', id=12)}"
        )

    def _missing_kind_hints(self, verb: str, args: dict[str, Any]) -> list[str]:
        """Explain how to name a kind or a source for a link."""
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
        return hints

    @staticmethod
    def _disabled_kind_hints(kind: str, reason: str) -> list[str]:
        """Keep the original boot reason and point to installed help."""
        pointer = 'get {"path": "skill/get", "id": "precis-kinds-disabled-help"}'
        if reason == "store required":
            return [
                f"kind {kind!r} needs a store and this process has none. "
                "Do not retry here. Bind the database (PRECIS_DATABASE_URL) "
                "and restart this process, or use a store-backed host.",
                pointer,
            ]
        return [pointer]

    def _resolve_handler(self, kind: str, verb: str, *, raw_id: Any = None) -> Handler:
        """Enforce the per-call switch and report available handler verbs."""
        tick_hint = _tick_disabled_hint(kind)
        if tick_hint is not None:
            raise Unsupported(
                f"kind {kind!r} is disabled for this tick ({tick_hint})",
                next=tick_hint,
            )
        handler = self.hub.handler_for(kind)
        if handler is None:
            verdict = getattr(self.hub, "loadabilities", {}).get(kind)
            if verdict is not None and not verdict.loaded:
                reason = verdict.reason or "disabled"
                raise Unsupported(
                    f"kind {kind!r} is registered but disabled in this build "
                    f"({reason})",
                    next=self._disabled_kind_hints(kind, reason),
                )
            raise NotFound(
                f"unknown kind {kind!r}",
                options=self._kinds_for_verb(verb),
                next="select an available kind for this operation",
            )
        if not handler.spec.supports(verb):
            verbs = [v for v in _VERBS if handler.spec.supports(v)]
            recovery = "get" if "get" in verbs else (verbs[0] if verbs else None)
            if recovery is None:
                raise Unsupported(f"{kind} does not support {verb}", options=verbs)
            raise Unsupported(
                f"{kind} does not support {verb}",
                options=verbs,
                next=f"try {render_verb(recovery, kind)}",
            )
        return handler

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

    @staticmethod
    def _missing_required_kwargs(method: Any, clean: dict[str, Any]) -> list[str]:
        """Return required kwargs of ``method`` missing from ``clean``.

        A parameter is required when it has no default value AND is
        keyword-accessible (``POSITIONAL_OR_KEYWORD`` or ``KEYWORD_ONLY``).
        ``self`` and the magic ``args`` extras-passthrough parameter
        are excluded; ``**kw`` catch-alls don't count as required.

        Convert what would have been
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
