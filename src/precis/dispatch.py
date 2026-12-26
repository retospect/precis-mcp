"""Handler registration + flat dispatch table + service hub (seven-verb surface).

Replaces the v1 ``precis.registry`` module. The live server goes
through this module exclusively; ``precis.registry`` is gone.

The :class:`Hub` is both the **registration table** (``(kind, verb,
mode) -> callable``) and the **service hub** that hands out shared
infrastructure to handlers: the store (DB pool), embedder, and the
hint bus. Handlers receive the Hub via :meth:`Handler._register_with`
and stash it on ``self.hub``; from there they can call
``self.hub.embed_one(...)``, ``self.hub.emit_hint(...)``, etc. The
underlying objects stay swappable behind the service methods.

## Handler-author contract

Handler ``__init__`` must do all validation before its first
``register_ability`` / ``register_skill`` / ``register_overview``
call. If any validation fails, raise :class:`InitError` with a short
actionable message. :func:`boot` catches ``InitError``, logs WARN,
and leaves the kind absent from the dispatch surface. Any other
exception propagates — it's a bug, not a missing dep, and should
crash boot so it gets noticed. Register as the last block of
``__init__``; once any ``register_*`` call has run, the instance is
committed to the hub.

## Failure-mode semantics

A handler's ``__init__`` has exactly two exit paths:

- *Returns normally.* Instance exists, fully wired, every ability
  in the dispatch table points at a working bound method. Kind is
  live on the LLM surface.
- *Raises ``InitError``.* No instance created (Python never binds a
  name on a raising ``__init__``). Hub state untouched because
  registration is the last block. Kind invisible: absent from
  ``tools/list`` dispatch, from ``precis-help``, from search
  suggestions. Operator sees one WARN line naming the reason.

See D7 in the migration doc for the rationale and rejected
alternatives.
"""

from __future__ import annotations

import functools
import importlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib.metadata import entry_points as _entry_points
from typing import TYPE_CHECKING, Any, ClassVar

import psycopg

from precis.hints import Hint, HintBus

if TYPE_CHECKING:
    from precis.embedder import Embedder
    from precis.store import Store

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

# Dispatch key: (kind, verb, mode). ``mode`` is ``None`` when the verb
# takes a single shape for the kind (e.g. ``delete``, ``tag``, ``link``).
AbilityKey = tuple[str, str, str | None]

# An ability is any callable; handler methods bind self via ``self.method``,
# so the signature is homogenised to ``**kwargs`` at the dispatch boundary.
# Each tool function in server.py knows the concrete call shape for its verb.
Ability = Callable[..., Any]


class InitError(RuntimeError):
    """Raised by a handler's ``__init__`` when it can't be usefully constructed.

    The boot loop catches this, logs WARN, and leaves the kind
    unregistered. See module docstring for the full contract.
    """


class DuplicateRegistration(RuntimeError):
    """Two handlers tried to register the same ``(kind, verb, mode)``.

    This is always a programming error — one handler is stepping on
    another's namespace. Fail loud at boot so the operator notices,
    rather than silently shadowing abilities at dispatch time.
    """


# ---------------------------------------------------------------------------
# Hub
# ---------------------------------------------------------------------------


@dataclass
class Hub:
    """Composition root: dispatch table + shared infrastructure.

    Two roles in one object:

    1. **Registration table** — ``(kind, verb, mode) -> callable``.
       Owned by :func:`boot`. Handlers mutate it via the
       ``register_*`` methods during their own ``__init__``. After
       boot it is read-only from the server's perspective; the MCP
       tool functions in ``server.py`` consult ``self.abilities`` on
       every call.
    2. **Service hub** — holds ``store`` (DB pool wrapper),
       ``embedder`` (vector backend), and ``hints`` (per-request
       hint collector). Handlers reach these through service methods
       (``embed_one``, ``emit_hint``, …) so the underlying
       implementations stay swappable.

    No decorator magic, no reflection on method names — every entry
    is placed here by an explicit ``register_ability(...)`` call, which
    makes ``rg register_ability`` the authoritative "who handles X?"
    query.

    Lifecycle: the ``store`` field is set by :func:`boot` from the
    composition root that opened the connection pool. The Hub itself
    does **not** own the store's close — that stays with whoever
    opened it (``PrecisRuntime`` in production). The Hub is otherwise
    self-contained: ``HintBus`` is constructed in-place, and the
    embedder is either passed in or left ``None`` for stateless
    deployments.
    """

    abilities: dict[AbilityKey, Ability] = field(default_factory=dict)
    skills: dict[str, str] = field(default_factory=dict)
    overview: dict[str, str] = field(default_factory=dict)
    #: Handler instances keyed by kind. Holds the object that owns
    #: the bound methods in ``abilities``. Runtime reads these for
    #: per-kind metadata (``KindSpec`` today; dropped once everything
    #: is driven from ``abilities`` + ``overview``).
    handlers: dict[str, Any] = field(default_factory=dict)

    #: Database-backed store. ``None`` for stateless deployments —
    #: store-backed handlers (memory, paper, todo, …) won't be
    #: registered in that case. Set once at boot; read freely.
    store: Store | None = None
    #: Vector embedder. ``None`` when no embedder is configured —
    #: handlers that need vectors should call :meth:`embed_one`,
    #: which raises a clean error in that case rather than crashing
    #: deep inside the call.
    embedder: Embedder | None = None
    #: Per-request hint collector. Always present; emit hints via
    #: :meth:`emit_hint`. Handlers don't need to know about the
    #: contextvar plumbing.
    hints: HintBus = field(default_factory=HintBus)

    #: Per-kind boot-time verdicts. Populated by :func:`_try` for
    #: every kind it considered — loaded or skipped. Kinds skipped
    #: because their outer if-guard short-circuits in :func:`boot`
    #: (e.g. file kinds when ``PRECIS_ROOT`` is unset) do not appear.
    #: a free-form :class:`precis.kind_gate.Loadability` so handlers
    #: that aren't ``KindSpec``-shaped (plugin entry-points, etc.)
    #: can also surface verdicts without dragging the protocol layer
    #: into ``dispatch``.
    loadabilities: dict[str, Any] = field(default_factory=dict)

    #: Verbatim ``python_roots`` setting the hub was booted with
    #: (:func:`boot`). The live ``PythonHandler`` drops aliases whose
    #: checkouts are missing; keeping the raw string lets link-target
    #: canonicalisation refuse such a configured dotted alias instead
    #: of re-reading the process config and misreading it as a module
    #: path (gr743290). A booted hub retains ``None`` when no roots were
    #: supplied. Hand-built hubs may fall back to the process config.
    python_roots: str | None = None
    python_roots_from_boot: bool = False
    #: Completed copy, read once at boot; shared by eager and lazy gates.
    #: A hand-built hub has not read it: :meth:`copied` reads it on first use.
    copied_database: bool = False
    #: True once ``copied_database`` came from the copy ledger (boot sets it).
    layout_read: bool = False
    #: Kinds whose spec passed the copied-database layout gate at boot; a
    #: construction refusal of one of them keeps its own reason.
    layout_admitted: set[str] = field(default_factory=set)
    #: Successfully mounted MCP wrappers without Hub abilities. Only skill
    #: discovery uses this set. Dispatch and permissions use their own tables.
    dispatch_plugins: frozenset[str] = frozenset()

    def copied(self) -> bool:
        """The copy verdict, read from the ledger once for a hand-built hub.

        A worker or handler that builds ``Hub(store=...)`` itself must get
        the same answer as the booted hub: defaulting to "not copied" would
        send its handlers to the frozen tables.
        """
        if not self.copied_database and not self.layout_read:
            from precis.content import is_copied

            self.copied_database = is_copied(self.store)
            self.layout_read = True
        return self.copied_database

    def __post_init__(self) -> None:
        # Wire the store's back-reference to this hub's hint bus so low-level
        # store ops (the merged-handle redirect in ``resolve_handle``, the
        # bare-numeric admonish in ``resolve_live_slug_ref``) can emit a
        # non-breaking agent hint without every caller threading a ``hub``.
        # Single wiring point for prod (via ``boot``) and tests (the ``hub``
        # fixture builds ``Hub(store=...)`` directly).
        if self.store is not None:
            self.store.hint_bus = self.hints

    # ----- registration primitives (called from handler __init__) -----

    def register_ability(
        self,
        kind: str,
        verb: str,
        mode: str | None,
        fn: Ability,
    ) -> None:
        """Record one dispatch entry. Raises on duplicate key.

        ``mode`` is ``None`` when the verb is single-shaped for the
        kind. ``put`` is the only verb with multiple modes after the
        seven-verb migration (``create`` and ``replace``).
        """
        key: AbilityKey = (kind, verb, mode)
        if key in self.abilities:
            raise DuplicateRegistration(f"duplicate ability: {key!r}")
        self.abilities[key] = fn

    def register_skill(self, slug: str, text: str) -> None:
        """Publish a skill document under ``slug``. Raises on duplicate."""
        if slug in self.skills:
            raise DuplicateRegistration(f"duplicate skill: {slug!r}")
        self.skills[slug] = text

    def register_overview(self, kind: str, blurb: str) -> None:
        """Publish a one-line overview of ``kind``.

        Later-registered blurbs for the same kind overwrite silently —
        this is intentional: a composite handler that hosts multiple
        kinds can set an aggregate blurb after its per-kind calls.
        """
        self.overview[kind] = blurb

    def register_handler(self, kind: str, handler: Any) -> None:
        """Record the handler instance that owns ``kind``.

        The runtime reads ``handlers[kind]`` for per-kind metadata
        (``KindSpec``, ``search_hits`` method, etc.). Raises on
        duplicate — two handlers owning the same kind is a boot-time
        bug.
        """
        if kind in self.handlers:
            raise DuplicateRegistration(f"duplicate handler for kind: {kind!r}")
        self.handlers[kind] = handler

    # ----- read views (for the server and for internal introspection) -----

    @property
    def kinds(self) -> set[str]:
        """All kinds with at least one registered ability."""
        return {k for (k, _v, _m) in self.abilities}

    def handler_for(self, kind: str) -> Any | None:
        """Return the handler instance for ``kind``, or ``None``."""
        return self.handlers.get(kind)

    #: Kinds a lazily-constructed :meth:`sibling` knows how to build.
    #: Keyed by kind, mapping to ``(module, class name)`` so the import
    #: happens function-locally (avoids an import cycle with the
    #: handler modules, which import ``Hub`` themselves). ``ClassVar``
    #: — a plain shared constant, not a per-instance dataclass field.
    _SIBLING_HANDLERS: ClassVar[dict[str, tuple[str, str]]] = {
        "job": ("precis.handlers.job", "JobHandler"),
        "skill": ("precis.handlers.skill", "SkillHandler"),
        "profile": ("precis.handlers.profile", "ProfileHandler"),
        "schema": ("precis.handlers.schema", "SchemaHandler"),
        "handle": ("precis.handlers.handle", "HandleHandler"),
    }

    def sibling(self, kind: str) -> Any:
        """Return the live handler instance for ``kind``, wired or lazy.

        Replaces the hand-built throwaway ``Hub(store=...)`` idiom
        that several call sites used to reach a sibling handler's
        ``put()`` — that idiom silently bypasses boot wiring (the
        embedder, hint bus, and any other infra a fully-booted hub
        carries), and every duplicate construction of the handler
        pays its ``__init__`` cost again.

        On a booted hub (``kind`` already in :attr:`handlers`) this
        just returns that instance — the fully wired one. On a bare
        hub (e.g. a test fixture, or a call site that only ever had
        ``store=``) it lazily constructs the handler with ``hub=self``,
        caches it in :attr:`handlers` so a repeat call is free, and
        returns it. Core kinds come from :attr:`_SIBLING_HANDLERS`; a
        kind not listed there is looked up by name in the
        :data:`PLUGIN_GROUP` entry points, the same registration
        :func:`_load_plugins` reads at boot — so a worker's bare hub
        reaches an *installed* plugin (``sibling('se')``) without core
        ever naming the plugin's module (gr459054). Raises
        :class:`KeyError` when neither knows the kind (a plugin that is
        not installed here). Extend :attr:`_SIBLING_HANDLERS` for a core
        kind rather than hand-rolling the construction at the call site;
        never add a plugin there — the entry point is its registration.
        """
        existing = self.handlers.get(kind)
        if existing is not None:
            return existing
        from precis.content import core_handler_class

        target = self._SIBLING_HANDLERS.get(kind)
        cls = core_handler_class(kind)
        if cls is None and target is not None:
            module_name, class_name = target
            cls = getattr(importlib.import_module(module_name), class_name)
        if cls is None:
            try:
                eps = [
                    ep for ep in _entry_points(group=PLUGIN_GROUP) if ep.name == kind
                ]
            except Exception as exc:  # defensive — importlib surface is stable
                raise KeyError(f"Hub.sibling: plugin discovery failed: {exc}") from exc
            if not eps:
                raise KeyError(
                    f"Hub.sibling: no lazy-construction mapping for kind={kind!r}; "
                    f"known: {sorted(self._SIBLING_HANDLERS)}, and no "
                    f"{PLUGIN_GROUP!r} entry point of that name is installed"
                )
            cls = eps[0].load()
        inst = _construct_handler(cls, hub=self)
        # what _register_with stashes at boot: a handler whose __init__
        # does not keep the hub itself (pathway) still reaches it
        inst.hub = self
        self.handlers[kind] = inst
        return inst

    def verbs_for(self, kind: str) -> set[str]:
        """Set of verbs the given kind supports. Empty if kind unknown."""
        return {v for (k, v, _m) in self.abilities if k == kind}

    def modes_for(self, kind: str, verb: str) -> set[str | None]:
        """Modes registered for ``(kind, verb)``. Empty if none."""
        return {m for (k, v, m) in self.abilities if k == kind and v == verb}

    def kinds_supporting(self, verb: str) -> set[str]:
        """All kinds that have at least one ``(kind, verb, *)`` entry."""
        return {k for (k, v, _m) in self.abilities if v == verb}

    def kind_specs(self) -> list[Any]:
        """Return the :class:`KindSpec` for every registered handler.

        Used by the boot-time kinds-table upsert (see :func:`boot`):
        each process exports its hub's enabled kinds, the store does
        ``INSERT ... ON CONFLICT (slug) DO UPDATE`` for each, and the
        ``kinds`` table stays the union of every-kind-anyone-has-ever-
        registered. The runtime's per-call validator (numeric-vs-slug
        on insert_ref) keeps querying the table; the table is now a
        denormalised cache fed by code rather than a separate registry
        kept in sync by hand.

        Returned in deterministic slug order so the boot log is stable
        across runs.
        """
        out: list[Any] = []
        seen: set[str] = set()
        for kind in sorted(self.handlers):
            handler = self.handlers[kind]
            spec = getattr(handler, "spec", None)
            if spec is None or spec.kind in seen:
                continue
            seen.add(spec.kind)
            out.append(spec)
        return out

    def get(self, kind: str, verb: str, mode: str | None = None) -> Ability | None:
        """Look up one ability. Returns ``None`` on miss.

        The server's tool functions use this; miss-handling (building
        the typed error + hint from D8) lives in the dispatch layer,
        not here.
        """
        return self.abilities.get((kind, verb, mode))

    def __contains__(self, kind: object) -> bool:
        """Allow ``kind in hub`` to mean "kind is registered"."""
        return kind in self.kinds

    def __len__(self) -> int:
        """Number of live kinds."""
        return len(self.kinds)

    # ----- service methods (the "hub" half of the Hub) -----

    @property
    def live_store(self) -> Store:
        """The store, narrowed to non-``None``.

        For call sites whose existence already implies a store-backed
        build (store-backed handlers, tests on the ``hub`` /
        ``runtime_with_store`` fixtures) — reaching this on a stateless
        boot is a wiring bug, so it raises :class:`RuntimeError` rather
        than returning ``None``. Code that legitimately runs on both
        build shapes keeps checking ``self.store is None`` explicitly.
        """
        if self.store is None:
            raise RuntimeError(
                "hub has no store configured; "
                "this call path should not be reachable on a stateless build"
            )
        return self.store

    def embed_one(self, text: str) -> list[float]:
        """Embed a single text into the configured vector space.

        Raises :class:`RuntimeError` when no embedder is wired — a
        handler that reached for the embedder on a stateless build
        is mis-registered, since :func:`boot` skips embedder-needing
        handlers when ``embedder is None``. Hitting this means a
        handler optional-dep guard is missing.
        """
        if self.embedder is None:
            raise RuntimeError(
                "hub has no embedder configured; "
                "this handler should have raised InitError at boot"
            )
        return self.embedder.embed_one(text)

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts. See :meth:`embed_one` for failure mode."""
        if self.embedder is None:
            raise RuntimeError(
                "hub has no embedder configured; "
                "this handler should have raised InitError at boot"
            )
        return self.embedder.embed(texts)

    def emit_hint(self, hint: Hint) -> None:
        """Append a hint to the current request's collector.

        No-op outside a request scope (so module-import-time and
        boot-time emissions don't leak into the next request). The
        runtime opens the scope around every dispatch call.
        """
        self.hints.emit(hint)

    def request_scope(self, *, verb: str | None = None) -> Any:
        """Open a hint-collection request scope. Use as a context manager.

        ``with hub.request_scope(): ...`` — hints emitted inside the
        block are collected for that request and rendered after the
        verb result. The runtime owns this; handlers shouldn't need
        to call it directly.
        """
        return self.hints.request(verb=verb)


# ---------------------------------------------------------------------------
# Boot helpers
# ---------------------------------------------------------------------------


def _read_only_env_override() -> bool:
    """True when ``PRECIS_MCP_READ_ONLY`` is set to an on-ish value.

    Explicit escape hatch for the DSN-probe below: an operator who
    already knows the process is pointed at a read replica can skip
    the probe round-trip entirely. Off by default — mirrors the
    on/off vocabulary of ``PRECIS_ORACLE_AUTO_REINGEST``
    (``jobs/oracle_sync.is_disabled_by_env``).
    """
    return os.environ.get("PRECIS_MCP_READ_ONLY", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _probe_read_only(store: Store) -> bool:
    """One-shot read-only check against the pool: ``SHOW
    transaction_read_only`` OR the role lacking INSERT on ``kinds``.

    The GUC alone misses a grants-based read-only role (``agent_ro``):
    its sessions are not ``transaction_read_only``, so boot attempted
    the upsert (gr461387). The privilege check catches it.

    Used at boot to decide whether the non-idempotent kinds-upsert /
    oracle_sync writes are safe to attempt. A probe that itself fails
    (network hiccup, unexpected server response, …) must not become a
    new boot failure mode — fall back to ``False`` (assume writable,
    today's behaviour) and let the write attempt below surface its own
    error if the DSN really is read-only.
    """
    try:
        with store.pool.connection() as conn:
            row = conn.execute("SHOW transaction_read_only").fetchone()
            if row is not None and str(row[0]).strip().lower() == "on":
                return True
            priv = conn.execute(
                "SELECT has_table_privilege(current_user, 'kinds', 'INSERT')"
            ).fetchone()
        return priv is not None and priv[0] is False
    except Exception:
        log.warning(
            "precis dispatch boot: read-only probe failed; assuming writable",
            exc_info=True,
        )
        return False


def _boot_is_read_only(store: Store) -> bool:
    """Whether boot's non-idempotent writes (kinds upsert, oracle_sync)
    should be skipped for this process.

    Checks the explicit env override first (cheap, no I/O), then falls
    back to the DSN probe. See :func:`_read_only_env_override` and
    :func:`_probe_read_only`.
    """
    if _read_only_env_override():
        return True
    return _probe_read_only(store)


def _registry_write_env_override() -> bool:
    """True when ``PRECIS_REGISTRY_WRITE`` is set to an on-ish value.

    Explicit opt-in letting a non-fleet-identity process (``PRECIS_PROCESS``
    unset — a dev host or a chore CLI) write the boot-time ``kinds``
    registry on a fleet DB. Same on/off vocabulary as
    ``PRECIS_MCP_READ_ONLY`` (:func:`_read_only_env_override`).
    """
    return os.environ.get("PRECIS_REGISTRY_WRITE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _fleet_db(store: Store) -> bool:
    """Whether a live fleet heartbeats into this DB.

    Prod — and dev DBs seeded from prod (``scripts/_seed_prod_shaped.py``
    copies ``host_heartbeat``) — carry a non-ephemeral ``host_heartbeat``
    row; a private single-machine DB never does. A probe that itself
    fails falls back to non-fleet (permissive — same rule as
    :func:`_probe_read_only`): a wobble must not become a new boot
    failure mode.
    """
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM host_heartbeat "
                "WHERE (meta->>'ephemeral') IS DISTINCT FROM 'true')"
            ).fetchone()
    except Exception:
        log.debug(
            "precis dispatch boot: fleet-DB probe failed; assuming private DB",
            exc_info=True,
        )
        return False
    return bool(row and row[0])


def _registry_write_permitted(store: Store, *, process: str) -> bool:
    """Whether this boot may write the ``kinds`` registry on ``store``.

    On a fleet DB the registry belongs to fleet-identity processes —
    ``PRECIS_PROCESS`` set (every plist sets it; see
    ``boot_process_identity``) or the explicit ``PRECIS_REGISTRY_WRITE``
    opt-in. A dev-host CLI or chore run pointed at prod has neither and
    must not stamp the prod registry (gr508690). A private DB has no
    fleet registry to protect: any boot writes — which is also what
    populates ``kinds`` on a fresh single-machine install.
    """
    if process != "unknown" or _registry_write_env_override():
        return True
    return not _fleet_db(store)


def _gate_spec(spec: Any) -> Any:
    """The spec the kind gate reads: the core handler's, where one is selected.

    Boot still lists a kind by its old handler class. Once the switch selects
    the kind's core handler, that old class is never constructed, so its
    ``requires_env`` and ``requires_secret`` say nothing about what will run:
    an old class's missing key would dark a core kind that needs none, and a
    core kind's own requirement would go unchecked. A core handler that cannot
    be imported keeps the old spec here; construction then reports the import.
    """
    from precis.content import core_kind_for, registry

    kind = core_kind_for(getattr(spec, "kind", None))
    if kind is None:
        return spec
    try:
        return registry.handler_class(kind).spec
    except ImportError:
        return spec


def _construct_handler(cls: Callable[..., Any], *, hub: Hub, **kw: Any) -> Any:
    """Compose either storage implementation for eager and lazy construction."""
    from precis.content import core_kind_for, registry

    spec = getattr(cls, "spec", None)
    kind = core_kind_for(spec.kind if spec is not None else None)
    if kind is None:
        if hub.copied() and (spec is None or spec.uses_legacy_content):
            from precis.errors import Unsupported

            raise Unsupported(
                f"{getattr(spec, 'kind', 'handler')}: not on the new layout yet",
                next="use an available kind",
            )
        return cls(hub=hub, **kw)
    from functools import partial

    from precis.runtime.dispatch import request_actor

    store = hub.live_store
    content_cls = registry.handler_class(kind)
    inst = content_cls(
        store.pool,
        actor=request_actor,
        viewer=partial(content_viewer, store),
        groups=None,
    )
    inst.hub = hub
    return inst


def content_viewer(store: Any) -> str | None:
    """The request's reading identity, as core records name their owner.

    Web requests can bind a reading login separately from the actor. Every
    door that judges core records (a Content kind, the job kind) reads it
    here, so an owner is the same identity on each.
    """
    from precis.acting_user import actor_for
    from precis.profiles import ACTING, resolve_viewer

    login = resolve_viewer(store, ACTING)
    user = store.get_web_user(login) if login is not None else None
    return actor_for(user.abbrev) if user is not None else None


def _try(
    cls: Callable[..., Any],
    *,
    hub: Hub,
    disabled: frozenset[str] = frozenset(),
    reasons: dict[str, str] | None = None,
    failed_imports: dict[str, str] | None = None,
    **kw: Any,
) -> Any | None:
    """Construct a handler, auto-register it, swallow missing-dep errors.

    Pre-construction the kind-enablement gate
    (:func:`precis.kind_gate.gate`) runs against ``cls.spec`` to:

    - **Skip prohibited kinds** (listed in ``PRECIS_KINDS_DISABLED``,
      parsed into ``disabled``). The handler module is not imported.
    - **Skip kinds with missing declared envs** (every name in
      ``cls.spec.requires_env`` must be set non-empty). Today only
      ``math`` (``WOLFRAM_APP_ID``) declares envs this way; Phase-4
      convergence moves the patent's inline boot-site env check into
      its ``KindSpec.requires_env`` too.

    For both skip paths we record a :class:`precis.kind_gate.Loadability`
    on ``hub.loadabilities`` and return ``None`` without importing
    or constructing the handler.

    Caught construction-time exceptions:

    - :class:`InitError` — the handler's own ``__init__`` decided it
      can't usefully run. The canonical path for store / embedder /
      file-root unavailability.
    - ``ImportError`` — optional-dep handlers (math/sympy,
      patent/epo_ops) surface here when their module-level imports
      blow up.
    - ``ValueError`` — file-root handlers (markdown/plaintext/python)
      raise this from their existing ``__init__`` for malformed /
      non-existent roots. Legacy behaviour, preserved for now;
      eventually those paths convert to :class:`InitError`.
    - ``OSError`` / ``psycopg.OperationalError`` — a handler whose
      ``__init__`` touches a down network or DB dependency (a bounced
      embedder, a vault reveal on a cache miss). See the inline
      comment at the ``except`` clause for the two observed incidents
      (gr341576, gr343391).

    Anything else propagates — a stray ``KeyError`` /
    ``AttributeError`` is a programmer bug and should crash boot so
    it gets noticed.

    On successful construction, calls ``inst._register_with(hub)`` to
    populate the dispatch table. This is the seam that makes
    construction and registration atomic from the caller's
    perspective: :func:`_try` returns either a fully registered
    handler or ``None``; it never returns a constructed-but-
    unregistered instance.

    ``hub`` is threaded into the constructor as a kwarg — every
    handler ``__init__`` takes ``*, hub: Hub`` (plus optional handler-
    specific extras like ``root=`` / ``ops=``). Boot sites pass only
    ``hub=hub`` plus those extras; the rest comes off the hub itself.
    """
    from precis.kind_gate import Loadability, gate, loadability_from_exception

    spec = getattr(cls, "spec", None)
    if spec is not None:
        verdict = gate(
            _gate_spec(spec),
            disabled=disabled,
            reasons=reasons,
            copied_database=hub.copied_database,
        )
        if hub.copied_database and verdict.loaded:
            hub.layout_admitted.add(spec.kind)
        if not verdict.loaded:
            hub.loadabilities[spec.kind] = verdict
            log.info(
                "precis dispatch boot: skipped kind=%s (%s)",
                spec.kind,
                verdict.reason,
            )
            return None

    try:
        inst = _construct_handler(cls, hub=hub, **kw)
    except (
        InitError,
        ImportError,
        ValueError,
        OSError,
        psycopg.OperationalError,
    ) as exc:
        # ``OSError`` covers a handler whose __init__ touches a NETWORK
        # dependency that happens to be down — the whole point of this
        # seam is that one unavailable kind is skipped, never fatal, and
        # a refused socket is no different from a missing import.
        # Observed: MdHandler.__init__ builds its vector cache from
        # ``embedder.model``, which is an HTTP call to the embedder
        # service; during a deploy's embedder bounce that raises
        # ``urllib.error.URLError`` (an OSError), which used to escape
        # boot() → build_runtime() → serve() and killed the ENTIRE MCP
        # server at startup. The session then could not reconnect at all
        # until the embedder came back — a transient dependency outage
        # presenting as a permanently dead MCP.
        #
        # ``psycopg.OperationalError`` is NOT an ``OSError`` subclass, so
        # it needs its own slot here: a handler whose __init__ resolves a
        # secret through the vault (``precis.secrets.get_secret`` →
        # ``_reveal``) on a cache miss makes a DB round trip, and a DB
        # hiccup there raises this instead. Same "one dependency outage,
        # one skipped kind" story as the OSError case above — added as a
        # defensive net alongside making patent/orcid resolve their
        # credentials lazily (gr343391), so a handler that gains a new
        # eager DB touch in the future degrades here too rather than
        # taking the whole server down.
        log.warning("%s init failed: %s", getattr(cls, "__name__", cls), exc)
        if spec is not None:
            hub.loadabilities[spec.kind] = loadability_from_exception(spec, exc)
        if failed_imports is not None and isinstance(exc, ImportError):
            # Only the ImportError branch — a missing/broken dependency
            # (the gr451358 "missing wheel package" incident) — feeds the
            # boot-summary WARN escalation below. InitError (store not
            # wired, env not set) and the network/DB hiccups are routine
            # degrade modes on plenty of healthy deployments and would
            # make that line cry wolf on every stateless boot.
            failed_imports[
                spec.kind if spec is not None else getattr(cls, "__name__", str(cls))
            ] = str(exc)
        return None
    if spec is not None:
        hub.loadabilities[spec.kind] = Loadability(kind=spec.kind, loaded=True)
    inst._register_with(hub)
    return inst


# ---------------------------------------------------------------------------
# Plugin loading (third-party kinds via entry-points)
# ---------------------------------------------------------------------------


PLUGIN_GROUP = "precis.handlers"


def _load_plugins(
    hub: Hub,
    failed_imports: dict[str, str] | None = None,
    *,
    disabled: frozenset[str] = frozenset(),
    reasons: dict[str, str] | None = None,
) -> None:
    """Discover and register third-party handlers via entry-points.

    A plugin package advertises a handler class in its own
    ``pyproject.toml``::

        [project.entry-points."precis.handlers"]
        wikipedia = "precis_wikipedia:WikipediaHandler"

    The class must follow the same contract as a built-in handler:
    subclass :class:`~precis.protocol.Handler`, declare a
    :class:`~precis.protocol.KindSpec` ClassVar, accept
    ``*, hub: Hub`` in ``__init__``, and raise
    :class:`InitError` from ``__init__`` when it can't usefully run.
    A stateless example is :class:`precis.handlers.handle.HandleHandler`;
    the richest first-party example is the
    ``precis_chem`` plugin package (entry points in ``pyproject.toml``).

    Failure semantics are deliberately **wider** than :func:`_try`:
    built-in handlers are trusted code, so a stray ``RuntimeError``
    in one of them crashes boot to surface the bug. Plugin code is
    third-party — one buggy plugin must not brick the MCP server.
    Every ``Exception`` raised during plugin load / init /
    registration is caught and logged. Only ``BaseException``
    subclasses (``KeyboardInterrupt``, ``SystemExit``) propagate.

    Plugins load **after** built-ins, so a plugin attempting to
    claim a built-in kind hits
    :class:`DuplicateRegistration` and is logged; the built-in
    wins.

    ``failed_imports``, when passed, collects ``{name: error}`` for the
    two failure points that are genuinely an import problem (``ep.load()``
    failing outright, or construction raising ``ImportError``) — the
    gr451358 "missing wheel package silently dropped a kind fleet-wide"
    incident. :func:`boot` uses it to escalate its final kind-count log
    line to WARN. Deliberate ``InitError`` / registration-collision /
    other-exception failures are excluded — those are routine outcomes
    (a plugin that can't run here, a name collision) and would make that
    line cry wolf on every boot that has one.

    **Plugins pass the same kind gate as built-ins** (plugin-split step 5).
    Until 2026-10-01 they did not: ``PRECIS_KINDS_DISABLED`` never reached
    a plugin (so the Slack agent policy, which computes its disable list
    from *discovered* kinds precisely to cover plugins, did not apply to
    them), ``requires_env``/``requires_secret``/``requires_setting`` were
    ignored, and a plugin that failed left no ``Loadability`` — so the
    cold-start banner never told an agent the kind was missing or why.
    Now every outcome records a verdict on ``hub.loadabilities``, keyed by
    the entry-point name, which is the kind name by convention
    (``pyproject.toml``). The gate also checks ``spec.plugin_api`` against
    :data:`precis.protocol.PLUGIN_API`, so a model built for another core
    darks with a reason instead of failing mid-call.
    """
    from precis.kind_gate import Loadability, gate, loadability_from_exception
    from precis.protocol import KindSpec

    try:
        eps = _entry_points(group=PLUGIN_GROUP)
    except Exception as exc:  # defensive — importlib surface is stable
        log.warning("precis plugin discovery failed: %s", exc)
        return

    for ep in eps:
        name = getattr(ep, "name", "<unknown>")
        try:
            cls = ep.load()
        except Exception as exc:
            log.warning(
                "precis plugin %r failed to load (%s): %s",
                name,
                type(exc).__name__,
                exc,
            )
            if failed_imports is not None:
                failed_imports[name] = f"{type(exc).__name__}: {exc}"
            hub.loadabilities.setdefault(
                name,
                Loadability(kind=name, loaded=False, reason=_plugin_import_reason(exc)),
            )
            continue

        cls_name = getattr(cls, "__name__", repr(cls))
        spec = getattr(cls, "spec", None)
        if not isinstance(spec, KindSpec):
            spec = None
        if spec is None and hub.copied_database:
            spec = KindSpec(kind=name, title=name, description="")
        if spec is not None:
            verdict = gate(
                _gate_spec(spec),
                disabled=disabled,
                reasons=reasons,
                copied_database=hub.copied_database,
            )
            if not verdict.loaded:
                # setdefault: a built-in that already owns this kind keeps
                # its own verdict — the plugin was never going to win it.
                hub.loadabilities.setdefault(spec.kind, verdict)
                log.info(
                    "precis plugin %r: skipped kind=%s (%s)",
                    name,
                    spec.kind,
                    verdict.reason,
                )
                continue

        try:
            inst = _construct_handler(cls, hub=hub)
        except (InitError, ImportError, ValueError) as exc:
            log.warning(
                "precis plugin %r (%s) init failed: %s",
                name,
                cls_name,
                exc,
            )
            if failed_imports is not None and isinstance(exc, ImportError):
                failed_imports[name] = str(exc)
            if spec is not None:
                hub.loadabilities.setdefault(
                    spec.kind, loadability_from_exception(spec, exc)
                )
            continue
        except Exception as exc:
            log.warning(
                "precis plugin %r (%s) raised %s during __init__: %s",
                name,
                cls_name,
                type(exc).__name__,
                exc,
            )
            if spec is not None:
                hub.loadabilities.setdefault(
                    spec.kind,
                    Loadability(
                        kind=spec.kind,
                        loaded=False,
                        reason=f"plugin raised {type(exc).__name__} at init",
                    ),
                )
            continue

        try:
            inst._register_with(hub)
        except DuplicateRegistration as exc:
            log.warning(
                "precis plugin %r (%s) could not register: %s",
                name,
                cls_name,
                exc,
            )
        except Exception as exc:
            log.warning(
                "precis plugin %r (%s) raised %s during registration: %s",
                name,
                cls_name,
                type(exc).__name__,
                exc,
            )
        else:
            if spec is not None:
                hub.loadabilities[spec.kind] = Loadability(kind=spec.kind, loaded=True)


#: What listing or loading an entry point can raise; a plugin that fails to
#: load is logged and skipped, never fatal to the server.
_EP_ERRORS = (OSError, ValueError, TypeError)
_PLUGIN_LOAD_ERRORS = (
    ImportError,
    AttributeError,
    LookupError,
    TypeError,
    ValueError,
    RuntimeError,
    OSError,
)


@functools.cache
def plugin_handler_class(kind: str) -> type | None:
    """The handler class a plugin registers for ``kind``, or ``None``.

    Looks ``kind`` up by entry-point name in the :data:`PLUGIN_GROUP` group
    and loads the class, with no :class:`Hub` and no instance: for the callers
    that hold only a store (an auto-check evaluator, a checklist status
    derivation, a plain worker) and still have to ask a kind's handler for
    something. ``None`` when no plugin of that name is installed, or when it
    fails to import (logged). Cached for the process; tests that install an
    entry point call ``plugin_handler_class.cache_clear()``.
    """
    try:
        eps = [ep for ep in _entry_points(group=PLUGIN_GROUP) if ep.name == kind]
    except _EP_ERRORS as exc:  # defensive — importlib surface is stable
        log.warning("precis plugin discovery failed: %s", exc)
        return None
    for ep in eps:
        try:
            cls = ep.load()
        except _PLUGIN_LOAD_ERRORS as exc:
            log.warning("precis plugin %r failed to load: %s", kind, exc)
            return None
        return cls if isinstance(cls, type) else None
    return None


def kind_hook(kind: str, name: str, *, hub: Hub | None = None) -> Any | None:
    """An optional method of the handler that owns ``kind``, or ``None``.

    The seam for core code that used to import a kind's module directly
    (``precis.checklist.status`` reaching for the pcb checklist bridge, the
    plan gates asking for a board's DRC verdict). The core never names the
    plugin: it asks the registry for the kind's handler and for a method by
    name, and treats absence as "this server does not serve that kind".

    With ``hub`` the live handler instance wins (:attr:`Hub.handlers`, so the
    returned method is bound); otherwise the class registered under the
    entry-point name (:func:`plugin_handler_class`) is searched and the hook
    must be a ``staticmethod`` or ``classmethod`` on it. A plain function
    attribute found on a class is returned unbound; callers pass what the
    hook's documentation says. Hooks a handler may provide are listed in
    :class:`precis.protocol.KindHooks`.
    """
    if hub is not None:
        inst = hub.handlers.get(kind)
        if inst is not None:
            return getattr(inst, name, None)
    cls = plugin_handler_class(kind)
    return getattr(cls, name, None) if cls is not None else None


def iter_kind_hooks(name: str, *, hub: Hub | None = None) -> list[tuple[str, Any]]:
    """Every ``(kind, hook)`` for which a handler offers the optional method
    ``name``: the live handlers of ``hub`` first, then the classes of every
    :data:`PLUGIN_GROUP` entry point not already seen. For contributions that
    are keyed by something other than a kind (an auto-check evaluator type),
    where the caller cannot name the kind that owns them. Order is stable:
    hub handlers in registration order, then entry points by name."""
    seen: set[str] = set()
    out: list[tuple[str, Any]] = []
    if hub is not None:
        for kind, inst in hub.handlers.items():
            seen.add(kind)
            fn = getattr(inst, name, None)
            if fn is not None:
                out.append((kind, fn))
    try:
        eps = sorted(_entry_points(group=PLUGIN_GROUP), key=lambda e: e.name)
    except _EP_ERRORS as exc:  # defensive — importlib surface is stable
        log.warning("precis plugin discovery failed: %s", exc)
        return out
    for ep in eps:
        if ep.name in seen:
            continue
        cls = plugin_handler_class(ep.name)
        fn = getattr(cls, name, None) if cls is not None else None
        if fn is not None:
            out.append((ep.name, fn))
    return out


def _plugin_import_reason(exc: BaseException) -> str:
    """Banner reason for a plugin whose module failed to import.

    The case worth naming is a plugin reaching for a core symbol that is
    not there — ``cannot import name 'X' from 'precis.y'`` — because that
    is a model built against a different precis, and the fix is an upgrade
    on one side, not a missing optional dependency.
    """
    missing = getattr(exc, "name", None)
    if isinstance(exc, ImportError) and (
        missing == "precis" or (missing or "").startswith("precis.")
    ):
        reason = f"built against a different precis: {exc}"
    else:
        reason = f"plugin failed to import: {type(exc).__name__}: {exc}"
    return reason if len(reason) <= 120 else reason[:117] + "..."


# ---------------------------------------------------------------------------
# Composition root
# ---------------------------------------------------------------------------

#: Built-ins that require a database even when their storage is disabled.
_STORE_DEFERRED_KINDS = (
    "alert",
    "job",
    "memory",
    "profile",
    "schema",
    "seal",
    "skill",
    "todo",
)


def boot(
    *,
    store: Store | None = None,
    embedder: Embedder | None = None,
    precis_root: str | None = None,
    precis_roots: str | None = None,
    python_roots: str | None = None,
    python_repos_dir: str | None = None,
    md_roots: str | None = None,
    kinds_disabled: frozenset[str] = frozenset(),
    kinds_disabled_reasons: dict[str, str] | None = None,
    boot_writes: bool = True,
) -> Hub:
    """Boot the configured content kinds and their supporting handlers.

    Resolve the storage selection before importing any handler. Installed
    plugins still go through the same gate as the built-in handlers.
    """
    from precis.content import core_kinds, is_copied, registry

    selected = core_kinds()
    if store is not None and embedder is None:
        from precis.embedder import MockEmbedder

        embedder = MockEmbedder(dim=store.embedding_dim())

    hub = Hub(
        store=store,
        copied_database=is_copied(store),
        layout_read=True,
        embedder=embedder,
        python_roots=python_roots,
        python_roots_from_boot=True,
    )

    # Boot performs a handful of non-idempotent writes below (the
    # kinds-table upsert, the oracle_sync reconcile thread) that exist
    # to keep code-driven state in sync with the DB. Against a
    # read-only DSN (a replica, or a deliberately locked-down role)
    # those writes just fail on every process start — logged as
    # exceptions while the process otherwise serves fine. Detect once,
    # up front, and skip both write sites; see ``_boot_is_read_only``.
    # ``boot_writes=False`` skips them outright (and skips the probe —
    # with no writes to gate it answers nothing).
    writes_store = store if boot_writes and not hub.copied_database else None
    # Record the verdict for runtime.scope.current_scope() — the probe is
    # the expensive half of "read", so the scope caches its boot verdict
    # rather than re-probing per recipe serve (gr512233,
    # read-scope-skill-fencing.md slice 1). Recorded unconditionally so a
    # re-boot on a writable store clears a stale mark.
    from precis.runtime.scope import note_boot_read_only

    detected_ro = writes_store is not None and _boot_is_read_only(writes_store)
    note_boot_read_only(detected_ro)
    if detected_ro:
        log.info("precis dispatch boot: read-only DSN — skipping boot writes")
        writes_store = None

    # {kind_or_plugin_name: error} for the ImportError-flavored failures
    # only (see ``_try`` / ``_load_plugins`` docstrings) — feeds the
    # boot-summary WARN escalation at the end of this function.
    failed_imports: dict[str, str] = {}

    def _gated(cls: Callable[..., Any], **kw: Any) -> Any | None:
        """Local _try alias capturing ``hub`` + the parsed prohibition
        set. Each call site keeps only its handler-specific kwargs."""
        return _try(
            cls,
            hub=hub,
            disabled=kinds_disabled,
            reasons=kinds_disabled_reasons,
            failed_imports=failed_imports,
            **kw,
        )

    # --- Stateless handlers (no store) ---------------------------------

    # Handle — numeric id <-> spoken word handle converter. No deps.
    from precis.handlers.handle import HandleHandler

    _gated(HandleHandler)

    if store is not None:
        from precis.handlers.job import JobHandler
        from precis.handlers.profile import ProfileHandler
        from precis.handlers.schema import SchemaHandler
        from precis.handlers.skill import SkillHandler

        for kind in sorted(selected & registry.BUILTINS):
            _gated(registry.handler_class(kind))
        _gated(JobHandler)
        _gated(ProfileHandler)
        _gated(SkillHandler)
        _gated(SchemaHandler)
    else:
        from precis.kind_gate import Loadability, gate
        from precis.protocol import KindSpec

        for kind in _STORE_DEFERRED_KINDS:
            verdict = gate(
                KindSpec(kind=kind, title=kind, description=""),
                disabled=kinds_disabled,
                reasons=kinds_disabled_reasons,
                copied_database=hub.copied_database,
            )
            hub.loadabilities[kind] = (
                Loadability(kind=kind, loaded=False, reason="store required")
                if verdict.loaded
                else verdict
            )

    # Third-party plugins load last. See :func:`_load_plugins` for the
    # contract and failure modes.
    # Built-ins win on kind-name collisions because they register
    # first; a plugin attempting to claim an already-registered kind
    # is logged and skipped.
    _load_plugins(
        hub,
        failed_imports,
        disabled=kinds_disabled,
        reasons=kinds_disabled_reasons,
    )

    # Boot-time auto-upsert: every enabled hub kind lands in the
    # ``kinds`` table so the FK target stays in sync with the code
    # registry without a hand-maintained migration. See
    # ``store/_kinds_ops.py`` for the design note. Skipped on stateless
    # boots (no store: nothing to upsert against), on a read-only
    # DSN, and for ``boot_writes=False`` callers — all computed above.
    # Two more refuses below (gr508690): a non-fleet-identity process
    # on a fleet DB, and a boot with any failed handler import — a
    # partial spec set must never reach the registry.
    if writes_store is not None:
        try:
            from precis.store._kinds_ops import boot_process_identity

            specs = hub.kind_specs()
            host, process = boot_process_identity()
            if not _registry_write_permitted(writes_store, process=process):
                log.info(
                    "precis dispatch boot: registry writes refused — "
                    "non-fleet process=%r on a fleet DB (host=%s); "
                    "PRECIS_REGISTRY_WRITE=1 overrides",
                    process,
                    host,
                )
            else:
                if failed_imports:
                    # Never write a partial registry: a boot whose
                    # handler imports failed would stamp a degraded
                    # spec set into ``kinds``. The provider roster below
                    # still records the real (reduced) set — the
                    # kind-shrinkage detector needs it.
                    log.warning(
                        "precis dispatch boot: %d handler import(s) failed — "
                        "skipping kinds upsert (never write a partial registry)",
                        len(failed_imports),
                    )
                else:
                    n = writes_store.upsert_kinds(specs)
                    log.info(
                        "precis dispatch boot: upserted %d kind row(s) into "
                        "kinds table (host=%s process=%s)",
                        n,
                        host,
                        process,
                    )
                writes_store.upsert_kind_providers(specs, host=host, process=process)
        except Exception:
            # Boot-time upsert failure is non-fatal — a process can
            # still serve already-registered kinds; the operator sees
            # the error in logs and can ship a fix without the cluster
            # going dark.
            log.exception("precis dispatch boot: kinds upsert failed (non-fatal)")

    if hub.copied_database:
        from precis.kind_gate import gate
        from precis.protocol import KindSpec

        # Include kinds skipped by root and optional-dependency guards, so
        # the banner and explicit requests share the same layout verdict.
        # A kind whose own spec passed the layout gate keeps the reason its
        # construction gave: "not on the new layout yet" would be wrong. A
        # legacy kind skipped earlier (a missing root) still gets the layout
        # reason, since configuring the root would not serve it.
        for kind in (*_STORE_DEFERRED_KINDS, "handle"):
            if kind in hub.layout_admitted and kind in hub.loadabilities:
                continue
            handler = hub.handler_for(kind)
            spec = handler.spec if handler else KindSpec(kind, kind, "")
            verdict = gate(
                spec,
                disabled=kinds_disabled,
                reasons=kinds_disabled_reasons,
                copied_database=True,
            )
            if not verdict.loaded:
                hub.loadabilities[kind] = verdict

    if failed_imports:
        # gr451358: a missing wheel package (or any other genuine import
        # break) dropped a kind fleet-wide with only a per-handler WARN
        # buried mid-boot — nothing paged, and the outage surfaced only
        # via a web 502. Naming the casualties on the one line every
        # boot already emits makes it grep/alertable without reading the
        # full boot log.
        log.warning(
            "precis dispatch boot: %d kinds live: %s — %d handler import(s) FAILED: %s",
            len(hub.kinds),
            sorted(hub.kinds),
            len(failed_imports),
            {k: failed_imports[k] for k in sorted(failed_imports)},
        )
    else:
        log.info(
            "precis dispatch boot: %d kinds live: %s",
            len(hub.kinds),
            sorted(hub.kinds),
        )
    return hub


__all__ = [
    "PLUGIN_GROUP",
    "Ability",
    "AbilityKey",
    "DuplicateRegistration",
    "Hub",
    "InitError",
    "boot",
]
