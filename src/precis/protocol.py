"""Handler ABC and KindSpec.

Every kind subclasses `Handler` and exposes a `KindSpec` ClassVar
declaring which verbs it supports, what views/modes it understands, and
any runtime-required env vars. The dispatcher uses KindSpec to validate
calls and to hide kinds whose env requirements aren't met.
"""

from __future__ import annotations

import os
from abc import ABC
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from precis.errors import BadInput, Gone, NotFound, Unsupported
from precis.mcpd.verbcall import render_verb
from precis.response import Response

if TYPE_CHECKING:
    from precis.dispatch import Hub
    from precis.utils.eye_batch import EyeFocus
    from precis.utils.search_merge import SearchHit
    from precis.utils.toc import ChunksForToc

Verb = Literal["get", "search", "put", "edit", "delete", "tag", "link"]

#: Attribute name :func:`tolerates_extra_kwargs` stamps on a verb method.
#: Read by :mod:`precis.runtime.dispatch`'s caller-kwarg strictness gate
#: (gr334695) via plain ``getattr`` — a bound method delegates unknown
#: attribute lookups to its ``__func__``, so this is readable straight off
#: ``getattr(handler, verb)`` with no extra unwrapping.
TOLERATES_EXTRA_KWARGS_ATTR = "__precis_tolerates_extra_kwargs__"


def tolerates_extra_kwargs(func: Any) -> Any:
    """Mark a handler verb method's bare ``**kwargs`` catch-all as a
    **deliberate** "accept and ignore" policy, opting it out of the
    dispatch-boundary strictness gate (:mod:`precis.runtime.dispatch`,
    gr334695).

    By default that gate treats a caller kwarg that isn't one of a
    method's explicit parameters — and isn't forwarded anywhere via the
    method's own ``**kwargs`` (walking the cooperative-inheritance
    ``super().<verb>(..., **kw)`` chain) — as a bug: silently dropping a
    kwarg the caller explicitly supplied is exactly the gr333433 /
    gr334153 incident shape (a handler-specific param the schema knew
    about but the handler's own signature never declared, so it vanished
    into a dead catch-all with no error and no effect).

    A handful of verb methods are genuinely meant to ignore extras
    instead — a read-only-kind stub that rejects the call regardless of
    what's in it (``PatentHandler.put`` / ``EdgarHandler.put``), or a
    kind that must stay lenient because agents habitually pass unrelated
    defaults through every call (``RandomHandler.get``). Decorate those
    explicitly with ``@tolerates_extra_kwargs`` rather than leaving the
    ambiguity implicit — the decorator IS the code review signal that
    the leniency was a choice, not an oversight. Default (undecorated)
    stays strict.
    """
    setattr(func, TOLERATES_EXTRA_KWARGS_ATTR, True)
    return func


#: The plugin contract this core provides: the surface a model package
#: (an entry-point plugin in ``precis.handlers``) is entitled to rely on —
#: ``Handler``/``KindSpec``, ``Hub``, the public ``Store`` ops, ``JobHandler``
#: and the entry-point groups. Bump it when that surface gains something a
#: plugin may come to need; raise :data:`PLUGIN_API_MIN` to the same value
#: when a change *breaks* plugins built against the older contract.
#:
#: A pip floor is not enough on its own: a model can be installed against a
#: core it was never built for (an old wheel in ``/opt/precis/wheels``, a
#: private repo pinned behind main), and the failure it then produces is an
#: ``AttributeError`` deep in a call, or a kind that silently is not there.
#: An agent copes with "this kind is not installed, here is why" and copes
#: badly with silence — it retries or invents. So a mismatch darks the kind
#: at boot with a reason the cold-start banner shows
#: (`me690684` step 5).
PLUGIN_API: int = 1
#: The oldest plugin contract this core still honours.
PLUGIN_API_MIN: int = 1


@dataclass(frozen=True, slots=True)
class KindSpec:
    """Declarative metadata for a kind."""

    kind: str
    title: str
    description: str

    supports_get: bool = False
    supports_search: bool = False
    supports_put: bool = False
    #: Region-edit verb (``edit(mode='find-replace'|'append'|'insert'|...)``).
    #: Distinct from ``supports_put`` because file kinds want a clean
    #: split between "create new ref" (put) and "rewrite an existing
    #: one's content" (edit). Numeric-ref kinds (memory, todo, …) keep
    #: ``supports_edit=False`` — their text mutation is just put-with-id.
    supports_edit: bool = False
    #: Soft-delete or selector-delete (``delete(kind, id)``). True for
    #: numeric-ref kinds (soft-delete the ref) and for file kinds where
    #: a selector targets a block / symbol.
    supports_delete: bool = False
    #: Tag-ops verb (``tag(kind, id, add=[...], remove=[...])``).
    supports_tag: bool = False
    #: Link-ops verb (``link(kind, id, target='...', mode='add'|'remove',
    #: rel='...')``).
    supports_link: bool = False

    # Cross-kind search opt-in. When True, the handler's
    # ``search_hits`` method returns ``list[SearchHit]`` and
    # participates in fan-out merges (``kind='paper,memory'``,
    # ``kind='*'``). Independent of ``supports_search``: a handler
    # may serve a custom-shaped single-kind ``search()`` (skill,
    # python) without being eligible for the universal merge.
    supports_search_hits: bool = False

    is_numeric: bool = False  # public id is int (else str slug)
    id_required: bool = True  # False if get may omit id

    #: Explicit opt-in for whether this kind's ``get`` understands the
    #: ``slug~ord`` chunk-selector grammar that
    #: :meth:`~precis.runtime.dispatch.DispatchMixin._maybe_infer_kind_from_handle`
    #: synthesizes when it resolves a chunk handle (``pc<id>``, ``nc<id>``, …)
    #: to its owning ref. ``True``/``False`` are read directly; ``None``
    #: (the default) means "not yet declared" — the dispatcher falls back to
    #: the historical public_id-vs-ref_id numeric proxy (true for the
    #: hand-rolled slug-document kinds — paper/patent/edgar/… — that already
    #: implement the grammar without ever declaring this flag). Declared
    #: explicitly by :class:`~precis.handlers._cache_base.CacheBackedHandler`
    #: subclasses that opt in (gr311336: a news chunk handle rewrote to
    #: ``slug~0`` but ``CacheBackedHandler.get`` had zero selector grammar,
    #: so the numeric proxy alone was wrong — it conflated "slug-addressed"
    #: with "understands ``~ord``").
    supports_chunk_selectors: bool | None = None

    #: Corpus role for the document family (paper / patent / cfp / …).
    #: ``"evidence"`` — a citable source that participates in literature
    #: search (paper, patent). ``"spec"`` — a read-only requirements
    #: document (a call-for-proposal, a standard) that must **never** be
    #: cited as evidence and lives in its own reader namespace. The
    #: citation handler already resolves sources only against
    #: ``kind='paper'``, so a ``"spec"`` doc is non-citable by
    #: construction; this flag formalises the distinction for the planner
    #: prompt, the reader chrome, and any future cross-kind search.
    #: ``"none"`` for kinds outside the document family (the default for
    #: notes, jobs, todos — they are not ingested source documents).
    corpus_role: Literal["evidence", "spec", "none"] = "none"

    #: Organizational placement. ``"artifact"`` — an authored
    #: thing (draft, structure, cad, todo, folder): placeable in a
    #: ``kind='folder'`` container via the reserved virtual ``parent``
    #: relation, first-class in the Drive / one-list web surface.
    #: ``"corpus"`` — collected / ingested sources (paper, patent,
    #: cfp, pres): never placed — they have their own discovery layer
    #: (search / clusters / TOC / tags). ``"stream"`` — machine-emitted
    #: records arriving at machine rate (memory, alert, agentlog, job,
    #: news): never placed; stream content reaches a folder only by
    #: explicit promotion into an authored note. ``"system"`` —
    #: infrastructure kinds (skill, tag, cron, oracle). The default is
    #: ``"stream"``: the safe failure mode — a new kind stays out of
    #: folders until deliberately promoted. NB ``placement`` does *not*
    #: alter cross-kind search fan-out, which stays keyed on
    #: ``supports_search_hits``.
    placement: Literal["artifact", "corpus", "stream", "system"] = "stream"

    #: User-authored note-like kinds opt-in to ``PRECIS_DEFAULT_TAGS``
    #: merging on ``put`` (and tag-suggestion hints on ``tag``).
    #: Default ``False`` so ingested kinds (paper, patent), fetched
    #: caches (web, wolfram, youtube), and generators (oracle, random,
    #: skill) don't accidentally accumulate session-context tags they
    #: shouldn't carry. The flip-list is curated in
    #: ``docs/backlog/mcp-cold-start-token-budget.md`` Phase 5 step 2:
    #: memory, gripe, conversation, anki, todo (numeric
    #: refs) and markdown, plaintext, tex (file-rooted authored
    #: content).
    note_like: bool = False

    #: Compute-lane opt-in. When True, a ``kind='job'`` may
    #: parent on a ref of this kind — the artifact owns its derived,
    #: cache-fillable build job (relax / route / compile / a autocatpath
    #: pathway run). Lets a *plugin* kind join the compute lane without a
    #: core edit to ``JOB_PARENT_KINDS`` (the built-in owners —
    #: structure/cad/draft — predate this flag and stay in that set).
    can_own_jobs: bool = False

    views: tuple[str, ...] = ()  # supported view= values
    #: Supported ``mode=`` values for ``put``, or ``None``. Two
    #: sentinels, deliberately distinct (gr343755 ruling, replacing the
    #: ambiguous shared-``()`` default that used to mean either one):
    #:
    #: - ``None`` (the default): ``put`` has no ``mode=`` concept at
    #:   all for this kind — it doesn't take the parameter, or silently
    #:   ignores an unrecognised one via ``**_kw``. A caller-supplied
    #:   ``mode=`` is rejected at dispatch the same way any other kwarg
    #:   the handler doesn't accept would be.
    #: - ``()``: ``put`` *branches on* ``mode`` — actually recognises
    #:   the parameter — but explicitly rejects every value (e.g. a
    #:   kind whose ``put`` shape has no mode axis, but wants a clear
    #:   error rather than swallowing the kwarg). ``message`` is the
    #:   canonical example.
    #: - a non-empty tuple: the declared vocabulary; any other supplied
    #:   value is rejected.
    #:
    #: See ``edit_modes`` for the parallel declaration on ``edit``, and
    #: ``precis.handlers._mode_help.require_mode`` plus
    #: :mod:`precis.runtime.dispatch`'s mode gate for the enforcement
    #: that reads this field.
    modes: tuple[str, ...] | None = None
    #: Supported ``mode=`` values for ``edit``, or ``None``. Same
    #: three-way sentinel convention as ``modes`` above (``None`` = no
    #: concept, ``()`` = recognised but always rejected, non-empty =
    #: the vocabulary), but for the ``edit`` verb's ``mode=`` — a
    #: *distinct* vocabulary (region-rewrite ops like
    #: ``'find-replace'``/``'append'``/``'insert'``/``'replace'``, or a
    #: single-mode kind like ``todo``/``memory`` that only accepts
    #: ``'replace'``). Kept separate from ``modes`` rather than folded
    #: into one field because ``put`` and ``edit`` modes never overlap
    #: in practice (create/import vs. region-rewrite) and conflating
    #: them would make a kind that supports both verbs report the union
    #: as if either verb accepted every value in it.
    edit_modes: tuple[str, ...] | None = None

    requires_env: tuple[str, ...] = ()  # all must be set or kind is hidden
    #: Secrets that must resolve (env → DB vault → file) or the kind
    #: is hidden. Use this instead of ``requires_env`` for credentials that live
    #: in the secrets vault, so the kind stays available after the env var is
    #: pulled and the value lives only in the DB.
    requires_secret: tuple[str, ...] = ()
    #: Non-secret settings that must resolve to a usable value
    #: (:func:`precis.settings.is_available`) or the kind is hidden. Use this
    #: instead of ``requires_env`` for behavior flags / config that should be
    #: fleet-uniform: DB row → registry env var → compiled default, so
    #: availability doesn't depend on which launcher spawned this process
    #: (`gr690347` slice 3). A bool-typed key
    #: resolving ``False`` (or unset with no compiled default) counts as
    #: unavailable, same as an unset ``requires_env`` var.
    requires_setting: tuple[str, ...] = ()
    #: The :data:`PLUGIN_API` a plugin was built against. ``None`` for a
    #: built-in handler, which ships with its core and cannot drift from it.
    #: Every entry-point plugin declares it; :func:`precis.kind_gate.gate`
    #: darks the kind when it falls outside
    #: ``PLUGIN_API_MIN..PLUGIN_API``.
    plugin_api: int | None = None

    #: Reads or writes the old content tables, including optional caches and
    #: anchors. Default closed for undeclared handlers and plugins after copy.
    #: Private stores and file-only handlers may explicitly opt out.
    uses_legacy_content: bool = True

    def is_available(self) -> bool:
        """True iff every required env var is set, every required secret
        resolves (env / vault / file), and every required setting resolves
        (DB / env / compiled default)."""
        if not all(os.environ.get(v) for v in self.requires_env):
            return False
        if self.requires_secret:
            from precis import secrets as _secrets

            if not all(_secrets.is_available(n) for n in self.requires_secret):
                return False
        if self.requires_setting:
            from precis import settings as _settings

            return all(_settings.is_available(k) for k in self.requires_setting)
        return True

    def supports(self, verb: Verb) -> bool:
        return getattr(self, f"supports_{verb}")


class UndeclaredArgsKey(BadInput, KeyError):
    """A handler read an ``args=`` key its :class:`ArgsSpec` does not declare.

    A declaration gap is a handler bug, but the envelope a caller sees
    was ``[error:Internal]`` — a dead end that read as a server fault and
    invited the identical retry (gr531204). Surfacing as
    :class:`BadInput` with the declared keys in ``options`` names the
    vocabulary that *is* accepted. ``KeyError`` stays in the MRO for the
    tests and callers that already catch it."""


class ArgsSpec:
    """The ``args=`` keys one verb reads, declared once.

    ``Handler.ARGS[verb]`` holds one spec; the class's ``ARGS_KEYS`` (what
    dispatch gates on and what error messages list) is derived from it, so
    the two cannot drift. Dispatch hands the handler an :class:`ArgsView`
    over the caller's dict, so a handler that reads a key it never declared
    raises instead of silently seeing ``None``.

    Build from names (``ArgsSpec({"a", "b"})``) or from ``{name: type}``;
    the types document the key and are not enforced.
    """

    __slots__ = ("keys", "types")

    def __init__(self, keys: Iterable[str] | Mapping[str, Any] = ()) -> None:
        self.keys: frozenset[str] = frozenset(keys)
        self.types: Mapping[str, Any] = dict(keys) if isinstance(keys, Mapping) else {}

    def view(self, args: Mapping[str, Any], label: str = "args") -> ArgsView:
        return ArgsView(args, self.keys, label)


class ArgsView(dict[str, Any]):
    """The caller's ``args=`` dict, readable only through declared keys.

    Reading (``[]``, ``get``, ``in``, ``pop``) an undeclared key raises
    :class:`UndeclaredArgsKey`; iteration, ``len`` and ``dict(view)`` see
    the real contents.
    """

    def __init__(
        self, data: Mapping[str, Any], declared: frozenset[str], label: str = "args"
    ) -> None:
        super().__init__(data)
        self._declared = declared
        self._label = label

    def _check(self, key: object) -> None:
        if key not in self._declared:
            raise UndeclaredArgsKey(
                f"{self._label} read of undeclared key {key!r} — the "
                "handler's ARGS spec does not declare it",
                options=sorted(self._declared),
                next=(
                    f"retry without relying on {key!r} (accepted keys are "
                    "listed), and gripe the spec gap — the key the handler "
                    "read must be declared"
                ),
            )

    def __getitem__(self, key: str) -> Any:
        self._check(key)
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self._check(key)
        return super().get(key, default)

    def __contains__(self, key: object) -> bool:
        self._check(key)
        return super().__contains__(key)

    def pop(self, key: str, *default: Any) -> Any:
        self._check(key)
        return super().pop(key, *default)

    def setdefault(self, key: str, default: Any = None) -> Any:
        self._check(key)
        return super().setdefault(key, default)


class Handler(ABC):
    """Base for all handlers.

    Subclasses override the verbs they support and declare a `KindSpec`
    ClassVar. The default implementations raise `Unsupported` so a
    handler that lies about its KindSpec is detectable.

    Construction: :func:`precis.dispatch._try` builds the instance,
    then calls :meth:`_register_with` to publish it to the
    :class:`~precis.dispatch.Hub`.

    Subclassing ``ABC`` (rather than a plain class) is what makes
    ``@abstractmethod`` bind on descendants like
    :class:`~precis.handlers._cache_base.CacheBackedHandler` — a
    handler that declares an abstract hook but never overrides it now
    fails at construction time instead of silently inheriting the
    unimplemented method.
    """

    spec: ClassVar[KindSpec]

    #: ``get`` of one of this kind's ids stamps ``refs.last_recalled_at`` (the
    #: agent-access record). True only for handlers whose public id names a
    #: ``refs`` row; file / path / computed kinds leave it False and are never
    #: looked up.
    stamps_recall: ClassVar[bool] = False

    #: The kind legitimately stores opaque / credential-shaped strings (source
    #: code, SMILES, coordinates, third-party ingests, computed values) and is
    #: skipped by the agent-write secret gate at the dispatch boundary
    #: (:func:`precis.runtime.dispatch._refuse_agent_secrets`). Default False:
    #: a new kind is gated until it argues otherwise.
    stores_opaque_text: ClassVar[bool] = False

    #: True for fetch-cache kinds (:class:`CacheBackedHandler` subclasses):
    #: their fetches DO land as live refs + chunks, but the kind is
    #: query/URL-addressed and carries no universal handle — so the eye
    #: refusal on them must say "stored refs, no handle" rather than the
    #: generic "not a stored ref" (gr498108 — a cached youtube transcript
    #: told the caller it wasn't a stored ref while sitting in ``refs``).
    stores_cached_refs: ClassVar[bool] = False

    #: The handler defines its own ``under=`` / ``depth=`` search arguments, so
    #: the dispatcher's generic part-of ``under`` facet leaves them alone.
    owns_under: ClassVar[bool] = False

    #: How ``edit(kind=K, id=[...])`` behaves on this kind (gr514482 —
    #: list-id handling is uniform at the dispatch layer, like
    #: get/tag/link already were). Every edit-capable kind declares one
    #: of the three values explicitly — the registry parity test fails a
    #: kind that exposes ``edit`` and leaves this unset:
    #:   ``'native'`` — the handler's own ``edit`` takes the list (the
    #:     ``batch_ids`` numeric-ref kinds, paper's clear_stamp door);
    #:     the dispatcher passes it through untouched.
    #:   ``'repeat'`` — the dispatcher applies the same edit once per id
    #:     inside ``store.atomic()`` (one transaction, first error rolls
    #:     every id back). Only for kinds whose edit writes through the
    #:     store AND whose per-id edit is cheap enough for one
    #:     transaction.
    #:   ``'refuse'`` — the dispatcher refuses the list with a
    #:     ``BadInput`` naming the per-id call: file-backed kinds
    #:     (plaintext/markdown/tex/python) can't honour the rollback
    #:     claim, and structure's per-design in-process relax is too
    #:     long for one transaction.
    #:   ``None`` — undeclared: refused like ``'refuse'`` at runtime (a
    #:     list is never silently applied to only the first id), but the
    #:     parity test flags it — a kind that exposes ``edit`` must pick
    #:     a policy.
    edit_id_list: ClassVar[str | None] = None

    #: ``get(kind=K, id=N, q='…')`` is find-in-ref on this kind (gr486840):
    #: the dispatcher routes ``q`` to :meth:`find_in_ref` before ``get``
    #: runs, so it can't be silently dropped by a subclass's ``view=``
    #: interception. True only on text-bearing kinds whose ids resolve to a
    #: chunk-bearing ref or a file body; kinds where ``q`` is the
    #: compute/fetch query (calc, the cache-backed fetchers) keep it False
    #: and receive ``q`` in ``get`` unchanged.
    supports_find_in_ref: ClassVar[bool] = False

    #: The trust origin of what this kind's write verbs produce when an
    #: agent calls them (graph-node-trust-state slice 1, migration 0214):
    #: ``generated`` for agent-authored assertions, ``extracted`` for
    #: acquisitions, ``computed`` for deterministic results. ``None`` = not
    #: yet converted: its writes land unknown/unknown version 0, and the
    #: dispatcher sends no trust context (``trust_compat_report`` counts them).
    #: Only the dispatcher reads it: code calling a handler method directly
    #: (quest steps, the memory mirror/import CLIs, tests) is an unconverted
    #: writer until it runs inside its own trust context.
    trust_origin: ClassVar[str | None] = None

    #: The kind's title IS the first line of ``text=`` even though the
    #: handler declares ``title`` as its own kwarg (taxon reads it to
    #: compose ``title=`` + ``body=`` into ``text='<name> — <def>'``).
    #: :func:`precis.runtime.dispatch._fold_title_kwarg` still folds a
    #: ``title=`` + ``text=`` pair — a declared title would otherwise
    #: reach the handler and die on its own ambiguity check — while a
    #: lone ``title`` keeps going to the handler that composes it. Kinds
    #: whose ``title`` is a field of its own (memory, gripe, finding)
    #: keep the default and their kwarg untouched.
    title_is_first_line: ClassVar[bool] = False

    #: Populated by :meth:`_register_with` so handlers that need
    #: hub introspection (e.g. SkillHandler rendering
    #: ``precis-help``, or any handler that wants the embedder /
    #: hint bus) can read it without a separate late-bind hook.
    #: Typed ``Any`` to avoid a hard import of
    #: ``precis.dispatch.Hub`` in every handler module.
    hub: Any = None

    #: ``verb -> args= keys`` for handlers whose verb method declares an
    #: ``args: dict`` parameter (the dispatcher forwards the whole dict
    #: instead of flattening it into kwargs). Lists every key the verb
    #: reads out of ``args``; dispatch rejects anything else with a
    #: ``BadInput`` naming these (gr475332). A verb absent here is not
    #: validated.
    #:
    #: Derived: a subclass declares ``ARGS`` (verb -> :class:`ArgsSpec`) and
    #: ``__init_subclass__`` fills ``ARGS_KEYS`` from it; one without
    #: ``ARGS`` inherits its parent's.
    ARGS_KEYS: ClassVar[dict[str, frozenset[str]]] = {}
    ARGS: ClassVar[dict[str, ArgsSpec]] = {}

    #: Takes the old call's arguments when called through the content route
    #: of a copied database (``PrecisRuntime._dispatch_content``): unset
    #: values dropped, unknown keys refused against the verb's signature and
    #: ``ARGS_KEYS``, args-only keys folded into ``args=``, ``extent=`` on a
    #: get sent to :meth:`eye`. Set by the content-free handlers written
    #: for the old route (python, skill); a core handler leaves it off.
    legacy_arguments: ClassVar[bool] = False

    def __init_subclass__(cls, **kw: Any) -> None:
        super().__init_subclass__(**kw)
        if "ARGS" in cls.__dict__:
            cls.ARGS_KEYS = {verb: spec.keys for verb, spec in cls.ARGS.items()}

    #: Extra ``search(sort=…)`` values this handler accepts beyond the
    #: generic vocabulary. The surface check in ``tools/core.py`` unions
    #: this with ``recency``/``prio``/``relevance`` before dispatch, so a
    #: handler-owned sort (cfp ``deadline``) is not rejected up front
    #: (gr481617).
    EXTRA_SORTS: ClassVar[frozenset[str]] = frozenset()

    def _register_with(self, hub: Hub) -> None:
        """Register every verb declared supported in ``self.spec``.

        Invoked by :func:`precis.dispatch._try` immediately after
        successful construction. Reads ``self.spec`` and populates
        the flat dispatch table with bound methods, and stashes
        ``hub`` on ``self.hub`` so the handler can reach shared
        infrastructure (``embed_one``, ``emit_hint``, the live
        registry of sibling kinds, …) at request time.

        ``mode`` on every ability is ``None`` under the v1 shape —
        ``put`` was polymorphic over a mode-string. The seven-verb
        cutover splits ``put`` into ``put / edit / delete / tag /
        link``; mode strings are still ``None`` at this layer because
        each new verb has its own dedicated method on the handler.
        Per-verb mode discrimination (e.g. ``edit(mode='replace')``)
        happens inside the handler, not at the dispatch table layer.
        """
        self.hub = hub
        spec = self.spec
        hub.register_handler(spec.kind, self)
        for verb in _ALL_VERBS:
            if spec.supports(verb):
                hub.register_ability(spec.kind, verb, None, getattr(self, verb))
        hub.register_overview(spec.kind, spec.description)

    def get(self, **kw: Any) -> Response:
        raise Unsupported(f"{self.spec.kind} does not support get")

    def find_in_ref(
        self,
        *,
        id: Any = None,
        q: Any = None,
        view: Any = None,
        context: Any = None,
    ) -> Response:
        """``get(kind=K, id=N, q='…')`` on a find-in-ref kind.

        The dispatcher only calls this when
        :attr:`supports_find_in_ref` is set; the base implementation is
        the honest refusal for every other kind (reached only by a
        direct in-process call — the strictness gate has already
        refused ``q`` on kinds whose ``get`` never declared it).
        """
        raise Unsupported(
            f"{self.spec.kind} does not support q= on get — no find-in-ref"
        )

    def search(self, **kw: Any) -> Response:
        raise Unsupported(f"{self.spec.kind} does not support search")

    def search_hits(self, **kw: Any) -> list[SearchHit]:
        """Structured search for cross-kind merge.

        Returns a list of ``SearchHit`` already sorted best-first.
        Used by the runtime when ``kind`` is a comma-list / ``'*'``
        / ``None``-with-cross-kind-default to fan out across every
        kind whose ``KindSpec.supports_search_hits`` is True.

        Default raises ``Unsupported``; concrete handlers override.
        Single-kind ``search()`` text rendering stays the canonical
        agent surface — this method is the structured input to the
        merge primitive, not a replacement.
        """
        raise Unsupported(f"{self.spec.kind} does not support cross-kind search")

    def eye(
        self,
        *,
        id: Any = None,
        extent: Any = "fisheye",
        q: str | None = None,
        ring: Any = None,
    ) -> Response:
        """The fisheye ladder on one node of this kind — ``get(kind=K,
        id=…, extent=<rung>)``, where ``extent`` is ``kwd`` / ``summary``
        / ``verbatim`` / ``fisheye`` / ``fisheye+1hop`` / ``fisheye+2hop``,
        any of them ``+recall``-suffixed; ``q='<kind>:<label>'`` expands one
        second-hop group. ``ring={'kinds': <csv|list>, 'space': <csv|list>,
        'tags': <csv|list>}`` narrows a link or doc eye's rings by neighbour
        kind, the ``SPACE:`` tag axis and/or arbitrary tags
        (``fisheye-everywhere.md`` in-scope 1, gr605669).

        Not a dispatch-table verb: the dispatcher routes a ``get`` carrying
        ``extent=`` (or a ladder label in ``view=``) here, so every kind has
        the ladder without threading the kwarg through sixty ``get``
        signatures (``docs/backlog/fisheye-everywhere.md`` in-scope 2). The
        default resolves ``(kind, id)`` to the node's handle and renders it
        with :func:`precis.utils.eye_render.render_eye`; a kind with no
        graph node gets ``Unsupported`` with the reason in one sentence.
        The id → handle step is :meth:`eye_focus`: override that to resolve
        the way the kind's ``get`` does (numeric-ref live checks, pub-id
        slugs) or to add a lead (``finding``'s trust posture), and the
        single and the batch eye both get it. Override ``eye`` itself to
        accept a legacy address (``draft``'s ``¶`` anchors) or refuse
        (``measure``). A list of ids is ONE combined render
        (:meth:`_eye_combined`); ``memory`` keeps its own paged batch.
        """
        if isinstance(id, (list, tuple)):
            return self._eye_combined(list(id), extent=extent, q=q, ring=ring)
        from precis.handlers._eye import eye_body

        focus = self.eye_focus(id=id)
        store = self._eye_store()
        body = eye_body(store, focus.handle, extent, q=q, ring=ring)
        # gr739333: a fisheye read frames as the focus's record — the
        # closed/retired banners ride the same channel.
        from precis.utils import record_frame

        return Response(
            body=record_frame.frame_eye_read(store, focus.handle, focus.header + body)
        )

    def _eye_store(self) -> Any:
        """The store the eye renders from, or ``Unsupported``."""
        store = getattr(self, "store", None) or getattr(self.hub, "store", None)
        if store is None:
            raise Unsupported(
                f"no eye on kind={self.spec.kind!r}: this process has no store bound"
            )
        return store

    def eye_focus(self, *, id: Any) -> EyeFocus:
        """One id → the :class:`~precis.utils.eye_batch.EyeFocus` the eye
        renders: the handle (:func:`precis.handlers._eye.eye_handle`) and
        the kind's lead text (none by default). ``NotFound``/``Gone`` for a
        dead id, ``BadInput``/``Unsupported`` for one the eye can't focus."""
        from precis.handlers._eye import eye_handle
        from precis.utils.eye_batch import EyeFocus

        return EyeFocus(
            eye_handle(
                self._eye_store(),
                kind=self.spec.kind,
                id=id,
                stores_cache=self.stores_cached_refs,
            )
        )

    def _eye_combined(
        self,
        ids: list[Any],
        *,
        extent: Any,
        q: str | None,
        ring: Any,
    ) -> Response:
        """``get(kind=K, id=[...], extent=<rung>)``: ONE combined render
        (:func:`precis.utils.eye_batch.render_eye_batch`, gr659493 comment
        7) — requested items on one ref grouped under it, each neighbour
        shown once naming the requested items that reach it.

        Each id resolves through :meth:`eye_focus`; a missing or deleted id
        is a one-line entry, any other refusal (a window selector, a kind
        with no graph node) fails the whole call. The id count is capped
        like the plain batch get. A one-id list is the single eye exactly;
        ``q=`` expands one group of one focus, so a batch refuses it.
        """
        from precis.handlers._eye import EYE_NEXT
        from precis.handlers._numeric_ref import BATCH_ID_CAP, _id_batch_next
        from precis.utils import handle_registry
        from precis.utils.eye_batch import render_eye_batch

        kind = self.spec.kind
        if not ids:
            raise BadInput(
                "id=[] is empty",
                next=render_verb("get", kind, id=["<id>", "<id>"], extent=extent),
            )
        if len(ids) > BATCH_ID_CAP:
            raise BadInput(
                f"id=[...] takes at most {BATCH_ID_CAP} ids, got {len(ids)}",
                next=_id_batch_next("get", kind, ids, extent=extent),
            )
        for pos, ident in enumerate(ids):
            if isinstance(ident, bool) or not isinstance(ident, (str, int)):
                raise BadInput(
                    f"id[{pos}] must be one id or handle, got {type(ident).__name__}",
                    next=render_verb("get", kind, id=["<id>", "<id>"], extent=extent),
                )
        if len(ids) == 1:
            return self.eye(id=ids[0], extent=extent, q=q, ring=ring)
        if q is not None:
            raise BadInput(
                "q= expands one group of one eye; a batch eye takes no q=",
                next=render_verb("get", kind, id=ids[0], extent=extent, q=q),
            )
        store = self._eye_store()
        items: list[EyeFocus | str] = []
        for ident in ids:
            label = (
                handle_registry.try_format(kind, ident) or str(ident)
                if isinstance(ident, int)
                else str(ident)
            )
            try:
                items.append(self.eye_focus(id=ident))
            except NotFound:
                items.append(f"{label}  not found")
            except Gone:
                items.append(f"{label}  deleted")
        try:
            body = render_eye_batch(store, items, extent, ring=ring)
        except BadInput:
            raise
        except ValueError as e:
            raise BadInput(str(e), next=EYE_NEXT) from e
        header = f"# {len(ids)} {kind} (batch, extent={extent!r})\n\n"
        return Response(body=header + body, result_count=len(ids))

    def accepted_views(self, *, id: Any = None) -> list[str]:
        """Per-kind list of accepted ``view=`` values.

        Returned in display order — first entry is the conventional
        default. Empty list signals "this kind has no view enum"
        (the dispatcher then treats any non-default view as a
        regular ``BadInput`` without listing alternatives).

        ``id=`` is optional context — most kinds return the same
        view list regardless of which ref is being viewed, but kinds
        that vary their accepted views by ref shape (e.g. paper has
        ``cite`` only when DOI is present) can branch on it.

        Used by the runtime to wrap CLI / handler ``view=``
        validation in a per-kind ``BadInput`` envelope: when the
        caller passes an unknown view, the error lists what's
        actually accepted for *this* kind, not a generic placeholder.
        Phase F 2026-05-31.
        """
        return []

    def chunks_for_toc(self, ref: Any) -> ChunksForToc | None:
        """Return ``(chunks, embeddings, h2_boundaries)`` for ``ref``.

        Opt-in contract for the generic TOC renderer
        (:mod:`precis.utils.toc`). Kinds that implement this method
        get a smart-TOC view for free; kinds that don't are
        ignored. Returning ``None`` is also an opt-out signal
        (e.g. cache-only kinds with no chunk structure).

        Implementations should:

        * Return chunk bodies in reading order (full text per chunk
          — the renderer feeds them to RAKE for per-segment keyword
          extraction).
        * Provide per-chunk embeddings *only* if the kind has them.
          ``None`` is acceptable; the renderer falls back to H2
          structure or a flat listing.
        * Provide ``h2_boundaries`` as ``[(start, end, heading), ...]``
          when the source has explicit section structure (markdown
          H2s, paper section headings). Empty / None when no
          structure is present.

        Stable / cacheable: the TOC renderer caches outputs keyed on
        ``(ref.id, chunker_version, embedder_name, SEGMENTATION_VERSION)``,
        so implementations should return the same shape across calls
        for a given ref unless the underlying chunks change.
        """
        raise Unsupported(f"{self.spec.kind} does not support TOC")

    def put(self, **kw: Any) -> Response:
        raise Unsupported(f"{self.spec.kind} does not support put")

    def edit(self, **kw: Any) -> Response:
        raise Unsupported(f"{self.spec.kind} does not support edit")

    def delete(self, **kw: Any) -> Response:
        raise Unsupported(f"{self.spec.kind} does not support delete")

    def tag(
        self,
        *,
        id: Any = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        """The one ref-level tag op, as the verb's default.

        Declaring ``supports_tag=True`` on a refs-backed kind is the
        whole enablement: the id resolves through
        :func:`precis.utils.slug_ref.resolve_live_slug_ref` (slug, record
        handle, or a bare ref_id) and the ops land through the same
        :func:`~precis.utils.link_tag_ops.apply_tag_ops` /
        ``format_link_tag_ack`` door every hand-written ``tag`` used —
        this method is that boilerplate, so kinds like ``pcb``/``se``
        don't each grow a copy (gr495292/gr495400). Handlers with
        kind-specific tag semantics (numeric-ref batch ids, per-kind
        axes, extra verbs inside the same call) override it as before;
        ``spec.supports('tag')`` stays the gate, so a kind that leaves
        the flag off never reaches here.
        """
        from precis.utils.link_tag_ops import (
            apply_tag_ops,
            format_link_tag_ack,
            require_tag_ops,
        )
        from precis.utils.slug_ref import resolve_live_slug_ref

        kind = self.spec.kind
        if not self.spec.supports("tag"):
            raise Unsupported(f"{kind} does not support tag")
        if id is None or isinstance(id, (list, tuple)):
            raise BadInput(
                f"{render_verb('tag', kind, id='<id>')} requires a single ref id",
                next=render_verb("tag", kind, id="<slug>", add=["topic-..."]),
            )
        require_tag_ops(kind, add, remove)
        store = getattr(self, "store", None) or getattr(self.hub, "store", None)
        if store is None:
            raise Unsupported(f"{kind} does not support tag — no store bound")
        ref = resolve_live_slug_ref(
            store, kind=kind, id=id, searchable=self.spec.supports_search
        )
        n_added, n_removed = apply_tag_ops(store, kind, ref.id, tags=add, untags=remove)
        return Response(
            body=format_link_tag_ack(
                kind=kind,
                ref_label=str(ref.slug or ref.id),
                n_links_added=0,
                n_links_removed=0,
                n_tags_added=n_added,
                n_tags_removed=n_removed,
            )
        )

    def link(self, **kw: Any) -> Response:
        raise Unsupported(f"{self.spec.kind} does not support link")


# Verb iteration order. ``_register_with`` walks this list to populate
# the dispatch table; the runtime walks it for "what does this kind
# support?" answers in error messages. Reads top-down match the agent-
# facing mental model: read verbs first, then write verbs.
_ALL_VERBS: tuple[Verb, ...] = (
    "get",
    "search",
    "put",
    "edit",
    "delete",
    "tag",
    "link",
)


class KindHooks:
    """The optional methods a plugin's handler may provide for core code that
    has to ask "the kind that owns X" without importing it.

    Core modules reach these through :func:`precis.dispatch.kind_hook` (one
    kind) or :func:`precis.dispatch.iter_kind_hooks` (every kind that offers
    one) — never by importing the plugin. A hook is a ``staticmethod`` (or
    ``classmethod``) on the handler class, so it can be called with no
    :class:`~precis.dispatch.Hub`: the callers are an auto-check evaluator, a
    checklist status derivation, a plan gate, a sandbox harvest, the quest
    page — code that holds a store, not a hub. Absence is a supported answer:
    the kind is not installed on this server and the core says so or skips
    the feature. This class is documentation and a typing aid; nothing
    inherits from it.

    The hooks the core calls today (all by the ``pcb`` kind):

    - ``checklist_bridge() -> KindBridge`` — the checklist bridge for the
      kind's targets (fingerprint, live tool checks):
      :func:`precis.checklist.status.bridge_for`.
    - ``checklist_default_applies(store, checklist, ref_id) -> bool`` — refines
      "this checklist is a default for the kind" per target (``pcb-mech-env``
      applies only to boards that declare flex/fab/environment):
      :func:`precis.checklist.status.default_applies`.
    - ``drc_clean_verdict(store, ref_id, *, board) -> (bool, str)`` — the
      ``drc-clean`` plan gate: open or closed, and why:
      :func:`precis.plans.gates._drc_clean`.
    - ``quest_board_panel(store, live_servers) -> dict | None`` and
      ``quest_board_declares_objectives(quest_meta) -> bool`` — the board panel
      on a quest page: ``precis_web.routes.refs``.
    - ``import_sandbox_run(store, out_dir, *, run_job) -> Response`` — import
      the design a harvested sandbox run produced, selected by the run
      manifest's ``kind``: ``precis.workers.executors._sandbox_harvest``.
    - ``auto_check_evaluators() -> {type: evaluator}`` — ``meta.auto_check``
      evaluators the kind contributes (``placement_legal``, ``route_complete``,
      ``netlist_drc_clean``):
      :func:`precis.workers.auto_check_evaluators.evaluators`.

    Store operations are not hooks: a plugin attaches its own with
    :meth:`precis.store.Store.attach_ops`, and core code that wants one
    checks ``hasattr(store, "pcb_apply")`` (or goes through a hook above).
    """
