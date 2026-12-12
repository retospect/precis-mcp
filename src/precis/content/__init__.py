"""Kind registries and request binding on dispatch's core content schema.

Register MODULE with mcp_dispatch_pg.Runner beside its built-in core module.
Registry conflicts refuse unequal definitions rather than silently changing a
copied installation. Memory and tag rows match precis.port's registry copy,
including NULL fields: today's store searches filter tags and record columns,
while ruling status is filtered in Python by memory_rulings._rows. Declaring
data fields for a future handler would change that copy contract.

bind borrows the caller's connection and transaction. The installation selects
the backend through PrecisConfig; core.embedder holds its model name and size.
An empty registry or an unconfigured backend means lexical-only Content.
The adapter preserves the registry's model name, not the backend name (remote
is a transport). No request caller adopts this package implicitly.

ContentHandler composes the shared read, put, edit and search doors in one borrowed
connection transaction. Kinds declare data keys and rendering only; scoped
identity resolvers come from the caller so this layer does not depend on the
legacy store's attribution machinery. PRECIS_CORE_KINDS opts individual kinds
into runtime dispatch; an empty setting preserves the legacy handlers. Boot
and lazy sibling construction share precis.content.registry, which finds the
core kinds as the modules of precis.content.kinds and the entry points of
precis.content_kinds; no list of them exists here. Core calls bypass
legacy address resolution, argument aliases and ref side effects because
Content owns their handles, attention and history. Account identity resolves
before borrowing the content connection, avoiding nested pool checkouts.
Kinds may declare a comment piece type and terminal statuses. The base appends
pieces, tags and links atomically, renders bounded comment previews, and lists
live nonterminal records through the same search paging path. Read doors accept
their declared pieces by handle; delete retires or restores the kind's own
comment, judged under its root (_comment_delete); other mutations still
require the owning thing type.
Kinds opting into log_puts record the full put payload before validation and
one outcome when the attempt ends, including comments and refused calls. Gripe
opts in so a failed write leaves its prose in the server log; memory does not.
Unexpected failures repeat the payload at ERROR and propagate unchanged.
Todo declares claim release for done and won't-do tag additions. The base drops
those namespace tags in the same transaction; auto-timeout only closes listings.
Session default tags still
merge at the runtime boundary on creation. Search delegates selection and scores to
Content.find, while kind hooks render its projections. Query counts refuse
because Content counts ignore q; missing meaning search is disclosed rather
than silently accepted. Shared tag, link and retirement doors retain
the caller's transaction. Retirement keeps tags and edges for restoration;
it does not scan prose or migrate edges to a successor. Link rendering uses
Content's public link registry reader.
Successors stay within the owning kind because its get door follows and
renders them through that kind's hooks.

Every door passes one gate pipeline, gate.py, and holds no check of its own:
a new door cannot drop a gate it never had. Kinds declare their gates on the
handler class, as they declare data keys. A record a door reached but was not
asked for (a neighbour, a link target, a successor, a search scope) is used
only when the caller's own get would be given it; otherwise it renders as a
placeholder or answers as absent, so a door is no way around another kind's
door. Content is still bound without groups: the pipeline sits beside
Content's viewer and group model, for the reasons gate.py gives.

Cross-kind search adapts the runtime's private fan-out arguments only at
search_hits; public search stays strict. Include IDs use Content.find's among
filter; exclusions overfetch before filtering. Hits carry complete tags and
link counts so merging never resolves them in the legacy store. Content cannot
reuse the fan-out's ready query vector, costing one extra embedding call for
each core kind's semantic leg. Bare numeric dispatch first probes Content's
record type without attention or replacement following. Mixed reads reuse the
runtime's existing ordered splitter. Cross-layout link targets refuse before
an edge can be written. Counts use Content; metadata, tag and event inventories
without an equivalent Content aggregate explicitly omit core kinds.

Outside runtime dispatch, index/hook reads and cross-kind helpers use records,
edges and find_records with the same request identity and kind checks as the
doors. Structured reads preserve exact stored prose and expose search notices
separately, so rendering can change without breaking callers. Record pages
display the get door's answer. put_system creates a separate
system-actor handler so trusted metadata cannot widen an agent request.
Legacy maintenance calls stood_down before reading or writing either layout.
Shared enrichment and garden queues pause as a whole: reclaim and cross-kind
edges can still contain pre-cutover memories, so filtering new candidates
alone would leave a stale write path. These queues return only after their
maintenance wrappers move to Content. The empty switch preserves old paths.

Boot reads the copy ledger once. A completed copy freezes the old content
tables: handlers using them stay unavailable until their core implementation
is selected. KindSpec defaults to requiring this gate because numeric and
codeless kinds can both persist content. Runtime uses the same boot verdict
to keep untyped requests out of legacy resolution and search helpers.
Namespace exemptions read current core tags; write scopes backed by old
task grants refuse before inspecting those grants.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Sequence
from importlib.resources import files
from typing import Any

from mcp_dispatch_pg import Content, Module
from psycopg import Connection

from precis.config import load_config
from precis.content import registry
from precis.embedder import (
    Embedder,
    EmbedderUnavailable,
    RemoteEmbedder,
    make_embedder_from_config,
)

MODULE = Module("precis_content", files(__package__).joinpath("migrations"))


def copied_layout_kinds() -> tuple[str, ...]:
    """Every kind a copied database serves once PRECIS_CORE_KINDS names it.

    That is the kind registry (precis.content.registry), which
    core_kinds() validates the setting against: on a copied database a kind without a core handler is not
    served at all. Skills, docs and their example checks teach the copied
    layout, so they are judged by these kinds' core wrappers, whatever this
    process enables; a kind keeps its legacy spelling until it has a core
    handler. Production's own setting lives outside the repository.
    """
    return tuple(sorted(registry.entries()))


def core_handler_class(kind: object) -> type[Any] | None:
    """The ContentHandler class serving ``kind`` on this process, else None."""
    selected = core_kind_for(kind) if isinstance(kind, str) else None
    if selected is None:
        return None
    cls: type[Any] = registry.handler_class(selected)
    return cls


def core_kinds() -> frozenset[str]:
    """Read and validate the explicit per-kind storage switch.

    A name with no registered core kind raises, at boot and on every request:
    a typo must not silently serve the old layout.
    """
    kinds = frozenset(
        value.strip()
        for value in os.environ.get("PRECIS_CORE_KINDS", "").split(",")
        if value.strip()
    )
    # An empty switch asks nothing of the registry, so it is never scanned.
    unknown = kinds - registry.entries().keys() if kinds else kinds
    if unknown:
        raise ValueError(
            f"No content handler for core kind(s): {', '.join(sorted(unknown))}"
        )
    return kinds


def core_kind_for(kind: object, id: object = None) -> str | None:
    """Select an opted-in kind by name, code or homogeneous coded handles.

    This is the runtime's sole core-kind predicate. Inference is syntactic:
    slugs require an explicit kind. The runtime probes bare numeric IDs once
    through Content and submits the returned type to this same predicate.
    """
    enabled = core_kinds()
    if not enabled:
        return None
    from precis.utils import handle_registry

    if isinstance(kind, str):
        if kind in enabled:
            return kind
        try:
            resolved, chunk = handle_registry.kind_for_code(kind)
        except KeyError:
            return None
        return resolved if not chunk and resolved in enabled else None
    if kind is not None:
        return None
    handles = id if isinstance(id, list) else [id]
    parsed = [handle_registry.parse(h) if isinstance(h, str) else None for h in handles]
    if parsed and all(p is not None and not p[1] for p in parsed):
        kinds = {p[0] for p in parsed if p is not None}
        if len(kinds) == 1:
            inferred = kinds.pop()
            if inferred in enabled:
                return inferred
    return None


def stood_down(kind: str, feature: str) -> str | None:
    """Explain why a legacy-layout feature cannot run for an opted-in kind."""
    if core_kind_for(kind):
        return f"{kind}: {feature} has not moved to the new layout; stood down."
    return None


def is_copied(store: Any) -> bool:
    """Read copy completion once for a hub, using the copy runner's ledger."""
    if store is None:
        return False
    from psycopg.errors import InsufficientPrivilege

    from precis.port.runner import Runner

    try:
        with store.pool.connection() as connection, connection.transaction():
            return Runner().copied(connection)
    except InsufficientPrivilege as error:
        # A ledger that exists but cannot be read must stop the boot: treating
        # it as absent would serve the old tables of a copied database.
        raise RuntimeError(
            "This role cannot read the copy ledger port.step. Run `precis migrate` "
            "as the owner of the tables; it grants the service roles that read."
        ) from error


def put_system(hub: Any, text: str, **kwargs: Any) -> int:
    """Share system-writer selection between legacy and Content handlers."""
    handler = hub.sibling("memory")
    writer = getattr(handler, "put_system", None) or handler.write_system
    return int(writer(text=text, **kwargs))


def link_types(content: Content) -> dict[str, tuple[str | None, bool]]:
    """Read inverse names and symmetry through Content's public registry."""
    return {row.slug: (row.inverse, row.symmetrical) for row in content.link_types()}


_log = logging.getLogger(__name__)


class EmbedderAdapter:
    """Expose precis's batch embedder through Content's callable contract."""

    def __init__(self, embedder: Embedder) -> None:
        self._embedder = embedder

    @property
    def name(self) -> str:
        return self._embedder.model

    def __call__(self, texts: list[str]) -> list[list[float]]:
        return self._embedder.embed(texts)


#: Seconds an unreachable embedding service is left alone before the next ask.
EMBEDDER_RETRY_SECONDS = 30.0

_embedder_asked_again_at = 0.0


def _configured_embedder(connection: Connection[Any]) -> EmbedderAdapter | None:
    """Return the request's embedder, or None when there is none to use right now.

    An embedding service that cannot be reached is not an error here: reads, writes
    and searches by words carry on, and the service is asked again after
    :data:`EMBEDDER_RETRY_SECONDS`. A record written meanwhile has no vector.
    """
    global _embedder_asked_again_at
    rows = dict(connection.execute("SELECT name, dim FROM core.embedder").fetchall())
    if not rows:
        return None
    config = load_config()
    backend: Embedder
    if config.embedder == "remote":
        if not config.embedder_url:
            return None
        if time.monotonic() < _embedder_asked_again_at:
            return None
        backend = RemoteEmbedder(
            config.embedder_url,
            timeout=config.embedder_interactive_timeout,
            max_retries=config.embedder_interactive_max_retries,
        )
        try:
            # Asks the service for its model: this is also the reachability check.
            model, dim = backend.model, backend.dim
        except EmbedderUnavailable as error:
            _embedder_asked_again_at = time.monotonic() + EMBEDDER_RETRY_SECONDS
            _log.warning(
                "embedding service unreachable; serving by words only for %.0f s: %s",
                EMBEDDER_RETRY_SECONDS,
                error,
            )
            return None
    else:
        if config.embedder not in rows:
            return None
        backend = make_embedder_from_config(config, dim=rows[config.embedder])
        model, dim = backend.model, backend.dim
    if model not in rows or dim != rows[model]:
        raise ValueError("Register the configured model and dimension in core.embedder")
    return EmbedderAdapter(backend)


def bind(
    connection: Connection[Any],
    *,
    actor: str,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
) -> Content:
    """Bind one request to its identity, transaction and configured embedder."""
    return Content(
        connection,
        actor=actor,
        viewer=viewer,
        groups=groups,
        embed=_configured_embedder(connection),
    )
