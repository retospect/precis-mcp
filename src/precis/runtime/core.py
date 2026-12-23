"""Configuration, request handling and the shared store for the MCP server."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from precis.config import PrecisConfig
from precis.dispatch import Hub
from precis.runtime.dispatch import DispatchMixin
from precis.runtime.error import ErrorMixin
from precis.runtime.hints import HintsMixin

if TYPE_CHECKING:
    from precis.hints import HintBus
    from precis.store import Store


def _shipped_migration_head() -> str | None:
    """Highest in-tree precis migration version on disk right now.

    Captured once per runtime construction (process boot for the MCP
    server / worker) so :meth:`DispatchMixin._schema_drift_note` can
    later tell "the DB migrated under this long-lived process" apart
    from a genuine schema bug — re-globbing at error time would read
    the *new* files a vcs-install deploy just dropped and mask exactly
    the stale-process case the probe exists for. ``None`` when the
    directory can't be read (frozen installs, tests without the tree).
    """
    try:
        from precis.store.schema_dump import builtin_migrations_dir

        return max(
            (p.stem for p in builtin_migrations_dir().glob("*.sql")),
            default=None,
        )
    except Exception:
        return None


@dataclass
class PrecisRuntime(
    DispatchMixin,
    HintsMixin,
    ErrorMixin,
):
    """Server-wide singleton: config + hub + dispatch logic.

    The :class:`~precis.dispatch.Hub` carries the dispatch table, the
    store (or ``None`` for stateless deployments), the embedder, and
    the hint bus. Tests and external callers reach those through the
    runtime's delegating properties (``runtime.hints``,
    ``runtime.store``) so the rename of internal field names didn't
    cascade through every test fixture.
    """

    config: PrecisConfig
    hub: Hub

    #: Parsed ``PRECIS_DEFAULT_TAGS`` tuple, resolved once at runtime
    #: build. Empty tuple when the env var is unset; the dispatch
    #: hook short-circuits in that case so unconfigured deployments
    #: pay zero per-call cost. Populated by :func:`build_runtime`;
    #: tests that construct a ``PrecisRuntime`` directly use the
    #: empty default unless they need to exercise the merge path.
    default_tags_resolved: tuple[str, ...] = field(default_factory=tuple)

    #: In-tree migration head as of runtime construction (≈ process
    #: boot). The schema-drift probe compares this against the live
    #: ``_migrations`` ledger when a verb dies on
    #: UndefinedColumn/UndefinedTable, turning the opaque
    #: "[error:Internal] … UndefinedColumn" outage (gr281493 family)
    #: into "the DB migrated under this process — restart the server".
    boot_migration_head: str | None = field(default_factory=_shipped_migration_head)

    #: Synthetic worker replays do not count as agent reads.
    track_ref_reads: bool = True

    # ----- delegating properties ---------------------------------------

    @property
    def hints(self) -> HintBus:
        """Per-request hint collector. Delegates to ``self.hub.hints``."""
        return self.hub.hints

    @property
    def store(self) -> Store | None:
        """Connected store, or ``None`` for stateless deployments."""
        return self.hub.store

    @property
    def live_store(self) -> Store:
        """The store, narrowed to non-``None`` — delegates to
        :attr:`precis.dispatch.Hub.live_store`.

        For call sites whose existence already implies a store-backed
        build — handlers, and tests on the ``runtime_with_store``
        fixture, which can take ``rt.live_store`` instead of a second
        ``store`` fixture or an ``assert store is not None`` (gr515820).
        """
        return self.hub.live_store

    @property
    def registry(self) -> Hub:
        """Backwards-compat alias for ``self.hub``.

        Kept so test fixtures that still spell ``runtime.registry``
        continue to work; new code should use ``runtime.hub`` (or
        the typed delegators on this class).
        """
        return self.hub
