"""Sync postgres-backed store (psycopg 3). One instance per server.

:class:`Store` is a facade over :class:`~precis.store.core.StoreCore`
(the stateful pool/tx/hint-bus lifecycle — see that module) composed
from domain mixins, each owning one slice of the persistence surface:

* :class:`precis.store._refs_ops.RefsMixin`               — ref CRUD + title search
* :class:`precis.store._tags_ops.TagsMixin`               — three tag tables
* :class:`precis.store._anchors_ops.AnchorsMixin`         — ``anchors`` / ``anchor_resolutions`` (relocatable anchors; migration 0360)
* :class:`precis.store._links_ops.LinksMixin`             — link graph
* :class:`precis.store._dependants.DependantsMixin`       — bounded rely-side walk (``dependants``)
* :class:`precis.store._taxon_ops.TaxonMixin`             — taxon hierarchy traversal (recursive CTEs)
* :class:`precis.store._cache_ops.CacheMixin`             — paid-tool cache state
* :class:`precis.store._identifiers_ops.IdentifiersMixin` — ``ref_identifiers`` alias lookup
* :class:`precis.store._users_ops.WebUsersMixin`          — ``web_users`` (precis-web Basic auth)
* :class:`precis.store._favorites_ops.FavoritesMixin`     — ``ref_favorites`` (per-user hearts)
* :class:`precis.store._drive_state_ops.DriveStateMixin`  — Drive Return history + Showcase (migration 0220)
* :class:`precis.store._review_ops.ReviewsMixin`           — ``reviews`` ledger + ``revisions`` log
* :class:`precis.store._measures_ops.MeasuresMixin`         — ``measures`` (sourced numbers, append-only runs; migration 0187)
* :class:`precis.store._venue_ops.VenueMixin`               — ``venue_metrics`` (per-ISSN SJR + OpenAlex venue stats; migration 0293)
* :class:`precis.store._jobs_ops.JobsMixin`                 — job observability (per-(job_type,size) ``meta.footprint`` rollup)
* :class:`precis.store._receipt_ops.ReceiptsMixin`          — durable owner-keyed exact-read receipts (migration 0325)

``drafts`` (:class:`precis.store._draft_ops.DraftStore`) is the first
domain carved *out* of the mixin stack into a composed sub-store —
reached **only** as ``store.drafts.*``; the flat delegations are gone
(see `me690468`). ``chunks``
(:class:`precis.store._chunks_ops.ChunkStore`) is the second —
reached **only** as ``store.chunks.*``. ``corrections``
(:class:`precis.store._corrections_ops.CorrectionStore`) is the third —
glyph-damage correction records (migration 0358, gr724751), reached
**only** as ``store.corrections.*``.

The public API is unchanged: callers that previously imported
``Store`` and called ``store.get_ref(...)`` / ``store.add_tag(...)``
still do exactly that. Splitting into mixins (and, for drafts, a
composed sub-store) is purely an implementation concern — no import
path breaks, no method signatures change. See ``_mappers.py`` for the
shared row-to-dataclass helpers and position sentinels used across
mixins.

Lifecycle + a handful of small cross-cutting ops (``system``
settings, ``corpus`` lookup/create, the slug-for-kind rule enforcer)
live in this module because they're either single-method domains
or pre-conditions used by multiple mixins.

All methods remain sync. Each method acquires a connection from the
pool for its work; callers needing multi-statement atomicity use
:meth:`Store.tx`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cached_property
from typing import TYPE_CHECKING, Any, NoReturn, Self

from psycopg import Connection
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from precis.errors import BadInput
from precis.hints import Hint, HintBus
from precis.store._anchors_ops import AnchorsMixin
from precis.store._argument_ops import ArgumentGraphMixin
from precis.store._cache_ops import CacheMixin
from precis.store._cad_ops import CadMixin
from precis.store._checklist_ops import ChecklistMixin
from precis.store._chunks_ops import ChunkStore
from precis.store._claude_quota_ops import ClaudeQuotaMixin
from precis.store._component_ops import ComponentMixin
from precis.store._consideration_ops import ConsiderationMixin
from precis.store._corrections_ops import CorrectionStore
from precis.store._dependants import DependantsMixin
from precis.store._draft_ops import DraftStore
from precis.store._drive_state_ops import DriveStateMixin
from precis.store._email_ops import EmailAccountMixin
from precis.store._favorites_ops import FavoritesMixin
from precis.store._grounding_ops import GroundingsMixin
from precis.store._heartbeat_ops import HeartbeatMixin
from precis.store._identifiers_ops import IdentifiersMixin
from precis.store._integration_ops import IntegrationLedgerMixin
from precis.store._jobs_ops import JobsMixin
from precis.store._kinds_ops import KindsMixin
from precis.store._links_ops import LinksMixin
from precis.store._mappers import (
    _AGENT_WRITABLE_PREFIXES,
    _MARKUP_ONLY_BLOCK,
    _MIN_BLOCK_CHARS,
    _REF_LEVEL_POS,
    _SYSTEM_WRITABLE_PREFIXES,
    SEMANTIC_DISTANCE_FLOOR,
    SEMANTIC_ONLY_DISTANCE_FLOOR,
    SEMANTIC_ONLY_FOLD_DISTANCE,
    _chunk_noise_clauses,
    _pos_to_db,
    _row_to_cache_entry,
    _row_to_chunk,
    _row_to_link,
    _row_to_ref,
)
from precis.store._material_ops import MaterialMixin
from precis.store._measures_ops import MeasuresMixin
from precis.store._nanopub_mirror_ops import NanopubMirrorMixin
from precis.store._nanopub_ops import NanopubMixin
from precis.store._parts_ops import PartsMixin
from precis.store._pdf_ops import PdfMixin
from precis.store._receipt_ops import ReceiptsMixin
from precis.store._refs_ops import RefsMixin
from precis.store._resource_slots_ops import ResourceSlotsMixin
from precis.store._retraction_ops import RetractionMixin
from precis.store._review_ops import ReviewsMixin
from precis.store._rxn_ops import RxnMixin
from precis.store._scheduler_ops import SchedulerLeasesMixin
from precis.store._structure_ops import StructureMixin
from precis.store._tags_ops import TagsMixin
from precis.store._taxon_ops import TaxonMixin
from precis.store._users_ops import WebUsersMixin
from precis.store._venue_ops import VenueMixin
from precis.store.core import StoreCore
from precis.store.pool import create_pool

if TYPE_CHECKING:
    pass  # type-only imports for downstream mixins live in their own files

log = logging.getLogger(__name__)


class Store(
    RefsMixin,
    AnchorsMixin,
    ArgumentGraphMixin,
    CadMixin,
    StructureMixin,
    PartsMixin,
    MaterialMixin,
    MeasuresMixin,
    RxnMixin,
    ChecklistMixin,
    NanopubMixin,
    NanopubMirrorMixin,
    ComponentMixin,
    TagsMixin,
    TaxonMixin,
    LinksMixin,
    DependantsMixin,
    ConsiderationMixin,
    CacheMixin,
    IdentifiersMixin,
    IntegrationLedgerMixin,
    ReviewsMixin,
    RetractionMixin,
    GroundingsMixin,
    HeartbeatMixin,
    ResourceSlotsMixin,
    SchedulerLeasesMixin,
    ClaudeQuotaMixin,
    EmailAccountMixin,
    WebUsersMixin,
    FavoritesMixin,
    DriveStateMixin,
    KindsMixin,
    PdfMixin,
    VenueMixin,
    JobsMixin,
    ReceiptsMixin,
):
    """High-level handle. Owns the psycopg connection pool (via
    :class:`~precis.store.core.StoreCore`, see ``self.core``).

    Composed from domain mixins — see module docstring. Mixin order
    is alphabetical by domain; Python's MRO resolves cleanly because
    none of them collide on method names. ``drafts`` and ``chunks``
    are composed rather than mixed in — see :attr:`drafts` /
    :attr:`chunks`.
    """

    def __init__(self, pool: ConnectionPool, *, dsn: str | None = None) -> None:
        self.core = StoreCore(pool, dsn=dsn)

    # -- plugin store ops ----------------------------------------------------

    @classmethod
    def attach_ops(cls, mixin: type, *, prefix: str | None = None) -> list[str]:
        """Attach a plugin's store operations to :class:`Store`.

        A plugin (``precis-pcb``) keeps the SQL for its own tables in a plain
        mixin class and calls this once at import time, from the package
        ``__init__`` that every one of its entry points imports first::

            from precis.store import Store
            Store.attach_ops(PcbMixin, prefix="pcb_")

        Every attribute defined directly on ``mixin`` (methods public or
        private, ``staticmethod``, ``classmethod``, ``property``, class
        constants) becomes an attribute of ``Store``. Attaching is idempotent for the
        same mixin and refuses a name the core or another plugin already
        owns (:class:`TypeError`), so a plugin cannot silently replace a core
        operation. ``prefix`` (when given) is the only way a plugin may name
        a public method: every public name must start with it, and a
        violation raises before anything is attached. Returns the attached
        names.

        Store has no import of any plugin, and a server without the plugin
        simply lacks these attributes: core callers that reach for them go
        through the kind's handler (``Handler`` optional methods), never
        through a bare ``store.pcb_*`` call.
        """
        owned = getattr(cls, "_attached_ops", None)
        if owned is None:
            owned = {}
            cls._attached_ops = owned  # type: ignore[attr-defined]
        members = {
            n: v
            for n, v in vars(mixin).items()
            if not (n.startswith("__") and n.endswith("__")) and n != "_abc_impl"
        }
        if prefix is not None:
            bad = [
                n for n in members if not n.startswith("_") and not n.startswith(prefix)
            ]
            if bad:
                raise TypeError(
                    f"{mixin.__name__}: public ops must start with {prefix!r}: {sorted(bad)}"
                )
        for name in members:
            if name in owned and owned[name] is mixin:
                continue
            if hasattr(cls, name) and owned.get(name) is not mixin:
                raise TypeError(
                    f"{mixin.__name__}.{name} clashes with an existing Store attribute"
                )
        for name, value in members.items():
            setattr(cls, name, value)
            owned[name] = mixin
        return sorted(members)

    # -- guessed-spelling hints (gr513891) ----------------------------------
    #
    # A builder reaching for ``store.refs.delete(rid)`` dead-ended on a
    # bare AttributeError with no pointer at ``retire_ref``; the same went
    # for ``delete_ref``-style spellings. These stubs raise naming the
    # real call instead of leaving the dead end — explicit stubs rather
    # than a ``__getattr__`` hint map so mypy still flags every other
    # typo'd attribute (``__getattr__`` returning ``Any`` would silence
    # attr-defined on the whole surface). ``refs`` is a property raising
    # AttributeError, so ``hasattr``/``getattr(..., default)`` still treat
    # it as absent.

    @property
    def refs(self) -> NoReturn:
        """There is no ``.refs`` namespace — ref ops live flat on Store."""
        raise AttributeError(
            "Store has no 'refs' namespace — ref ops live flat on Store "
            "(get_ref / insert_ref / tags_for / ...); "
            "soft delete is store.retire_ref(ref_id)"
        )

    def delete_ref(self, *_a: Any, **_k: Any) -> NoReturn:
        """Refs are soft-deleted — the real call is :meth:`retire_ref`."""
        raise BadInput(
            "Store has no delete_ref — refs are soft-deleted",
            next="store.retire_ref(ref_id)",
        )

    def remove_ref(self, *_a: Any, **_k: Any) -> NoReturn:
        """Refs are soft-deleted — the real call is :meth:`retire_ref`."""
        raise BadInput(
            "Store has no remove_ref — refs are soft-deleted",
            next="store.retire_ref(ref_id)",
        )

    def drop_ref(self, *_a: Any, **_k: Any) -> NoReturn:
        """Refs are soft-deleted — the real call is :meth:`retire_ref`."""
        raise BadInput(
            "Store has no drop_ref — refs are soft-deleted",
            next="store.retire_ref(ref_id)",
        )

    @property
    def pool(self) -> ConnectionPool:
        return self.core.pool

    @pool.setter
    def pool(self, value: ConnectionPool) -> None:
        self.core.pool = value

    @property
    def dsn(self) -> str | None:
        return self.core.dsn

    @dsn.setter
    def dsn(self, value: str | None) -> None:
        self.core.dsn = value

    @property
    def hint_bus(self) -> HintBus | None:
        return self.core.hint_bus

    @hint_bus.setter
    def hint_bus(self, value: HintBus | None) -> None:
        self.core.hint_bus = value

    @cached_property
    def drafts(self) -> DraftStore:
        """The drafts domain, composed rather than mixed in — see the
        module docstring and
        `me690468`. Cached so
        every access returns the same :class:`DraftStore` instance
        (it's stateless beyond the shared ``core``/``host``
        references, but a fresh instance per call would be wasteful)."""
        return DraftStore(self.core, host=self)

    @cached_property
    def chunks(self) -> ChunkStore:
        """The chunks domain, composed rather than mixed in —
        same carve pattern as :attr:`drafts`."""
        return ChunkStore(self.core, host=self)

    @cached_property
    def corrections(self) -> CorrectionStore:
        """The glyph-damage correction-record domain, composed rather
        than mixed in — same carve pattern as :attr:`chunks`
        (migration 0358, gr724751)."""
        return CorrectionStore(self.core, host=self)

    def emit_hint(self, hint: Hint) -> None:
        """Emit a non-breaking agent hint if a bus is wired and we're inside a
        request scope; a no-op otherwise (worker paths, no bus)."""
        self.core.emit_hint(hint)

    # -- lifecycle -----------------------------------------------------------

    @classmethod
    def connect(
        cls,
        dsn: str,
        *,
        min_size: int | None = None,
        max_size: int | None = None,
    ) -> Self:
        """Create a Store from a DSN, using the shared pool factory.

        Defaults fall through to :mod:`precis.store.pool` so
        ``Store.connect`` and direct ``create_pool`` calls agree on
        one source of truth (previously they diverged at 8 vs 10).
        ``None`` is forwarded as ``None`` rather than resolved to the
        module constant here — that is what lets ``create_pool`` apply
        the ``PRECIS_DB_POOL_*_SIZE`` env overrides, which substituting
        the constant at this seam would silently defeat.
        """
        pool = create_pool(dsn, min_size=min_size, max_size=max_size)
        return cls(pool, dsn=dsn)

    def close(self) -> None:
        """Close the underlying connection pool."""
        self.core.close()

    @contextmanager
    def tx(self) -> Iterator[Connection]:
        """Acquire a connection inside an explicit transaction.

        Auto-commits on clean exit; rolls back on exception. Used
        by handler ``put`` paths that bundle multiple writes so a
        downstream constraint violation rolls back the whole unit
        rather than leaving half-written state.
        """
        with self.core.tx() as conn:
            yield conn

    @contextmanager
    def atomic(self) -> Iterator[Connection]:
        """One transaction for every store op in the scope, including ops
        that open their own connection — see :meth:`StoreCore.atomic`."""
        with self.core.atomic() as conn:
            yield conn

    # -- app_state table -----------------------------------------------------
    #
    # Small key/value surface for cross-boot bookkeeping rows that don't
    # belong on a ref. Today's only caller is :mod:`precis.jobs.oracle_sync`
    # caching the bundled oracle YAML version so we don't re-embed the
    # whole oracle corpus on every boot. See ``app_state`` in
    # ``0001_initial.sql`` for the table definition and scoping rationale.

    def get_setting(self, key: str) -> str | None:
        """Return the value for ``key`` from ``app_state``, or ``None``.

        ``None`` means "no row" — not "row exists with empty value"; the
        ``value`` column is NOT NULL so the distinction is meaningful for
        callers that gate on first-boot vs. subsequent-boot.
        """
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT value FROM app_state WHERE key = %s",
                (key,),
            ).fetchone()
        return None if row is None else str(row[0])

    def set_setting(self, key: str, value: str) -> None:
        """Upsert ``(key, value)`` into ``app_state``.

        ``updated_at`` defaults to ``now()`` on insert and is bumped on
        every update so operators can see when a setting last changed
        without a separate audit table.
        """
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO app_state (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET "
                    "value = EXCLUDED.value, updated_at = now()",
                    (key, value),
                )

    def embedding_dim(self) -> int:
        """Return the configured embedding dimension as an ``int``.

        Source of truth: ``embedders.dim`` for the row with
        ``is_default = TRUE``. The migration seeds exactly one such
        row (``bge-m3, 1024``); when a second default-flagged row
        is added we will need a unique partial index, but until
        then ``LIMIT 1`` plus a stable ``ORDER BY name`` makes the
        query deterministic without a schema change.

        Raises :class:`RuntimeError` when no default embedder is
        registered — that indicates a botched migration, not a
        runtime condition the caller can recover from.
        """
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT dim FROM embedders WHERE is_default = TRUE "
                "ORDER BY name LIMIT 1"
            ).fetchone()
        if row is None:
            raise RuntimeError("no default embedder registered - did migrations run?")
        return int(row[0])

    # -- helpers -------------------------------------------------------------

    def _validate_slug_for_kind(
        self,
        kind: str,
        slug: str | None,
        *,
        conn: Connection | None = None,
    ) -> None:
        """Enforce the per-kind slug rule (numeric kinds: slug=None, slug kinds: slug!=None).

        Called from :meth:`RefsMixin.insert_ref` before the INSERT
        so the agent gets a ``BadInput`` with a recovery hint instead
        of a FK/CHECK violation out of psycopg.
        """
        sql = "SELECT is_numeric FROM kinds WHERE slug = %s"
        if conn is not None:
            row = conn.execute(sql, (kind,)).fetchone()
        else:
            with self.pool.connection() as c:
                row = c.execute(sql, (kind,)).fetchone()

        if row is None:
            raise BadInput(
                f"unknown kind: {kind!r}",
                next="check kinds: SELECT slug FROM kinds",
            )
        is_numeric = row[0]
        if is_numeric and slug is not None:
            raise BadInput(
                f"kind={kind!r} is numeric - slug must be None",
                next=f"insert_ref(kind={kind!r}, slug=None, ...)",
            )
        if not is_numeric and slug is None:
            raise BadInput(
                f"kind={kind!r} is slug-addressed - slug is required",
                next=f"insert_ref(kind={kind!r}, slug='...', ...)",
            )

    # ---------------------------------------------------------------------------
    # Backwards-compatible re-exports.
    #
    # Before the mixin split, ``_row_to_ref`` / ``_pos_to_db`` / etc.
    # lived at module level in ``precis.store.store``. Tests and
    # sibling modules imported them via ``from precis.store.store import
    # _row_to_ref``. Rather than rewriting those imports, we re-export
    # the same names here. New code should import from
    # :mod:`precis.store._mappers` directly; these aliases stay to avoid
    # a churny diff on the test suite.
    # ---------------------------------------------------------------------------


__all__ = [
    "SEMANTIC_DISTANCE_FLOOR",
    "SEMANTIC_ONLY_DISTANCE_FLOOR",
    "SEMANTIC_ONLY_FOLD_DISTANCE",
    "_AGENT_WRITABLE_PREFIXES",
    "_MARKUP_ONLY_BLOCK",
    "_MIN_BLOCK_CHARS",
    "_REF_LEVEL_POS",
    "_SYSTEM_WRITABLE_PREFIXES",
    # Type re-export — a few older tests import Any from here.
    "Any",
    # Psycopg re-export used by some tests that patch Jsonb coercion.
    "Jsonb",
    "Store",
    "_chunk_noise_clauses",
    "_pos_to_db",
    "_row_to_cache_entry",
    "_row_to_chunk",
    "_row_to_link",
    "_row_to_ref",
]
