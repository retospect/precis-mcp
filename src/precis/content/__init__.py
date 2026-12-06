"""Memory's registries and request binding on dispatch's core content schema.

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
legacy store's attribution machinery. MemoryHandler is opt-in and is not
registered with runtime dispatch. Search delegates selection and scores to
Content.find, while kind hooks render its projections. Query counts refuse
because Content counts ignore q; missing meaning search is disclosed rather
than silently accepted. Shared tag, link and retirement doors retain
the caller's transaction. Retirement keeps tags and edges for restoration;
it does not scan prose or migrate edges to a successor. Link rendering reads
the installation registry here because Content has no registry-list method.
Successors stay within the owning kind because its get door follows and
renders them through that kind's hooks.
"""

from __future__ import annotations

from collections.abc import Sequence
from importlib.resources import files
from typing import Any

from mcp_dispatch_pg import Content, Module
from psycopg import Connection

from precis.config import load_config
from precis.embedder import Embedder, RemoteEmbedder, make_embedder_from_config

MODULE = Module("precis_content", files(__package__).joinpath("migrations"))


def link_types(content: Content) -> dict[str, tuple[str | None, bool]]:
    """Read inverse names and symmetry until Content offers registry discovery.

    Keep the sole private connection access here, on the request's borrowed
    connection, so handlers contain no SQL and see the installation's registry.
    """
    rows = content._connection.execute(
        "SELECT slug, inverse, symmetrical FROM core.link_type ORDER BY slug"
    ).fetchall()
    return {slug: (inverse, symmetrical) for slug, inverse, symmetrical in rows}


class EmbedderAdapter:
    """Expose precis's batch embedder through Content's callable contract."""

    def __init__(self, embedder: Embedder) -> None:
        self._embedder = embedder

    @property
    def name(self) -> str:
        return self._embedder.model

    def __call__(self, texts: list[str]) -> list[list[float]]:
        return self._embedder.embed(texts)


def _configured_embedder(connection: Connection[Any]) -> EmbedderAdapter | None:
    rows = dict(connection.execute("SELECT name, dim FROM core.embedder").fetchall())
    if not rows:
        return None
    config = load_config()
    if config.embedder == "remote":
        if not config.embedder_url:
            return None
        backend: Embedder = RemoteEmbedder(
            config.embedder_url,
            timeout=config.embedder_interactive_timeout,
            max_retries=config.embedder_interactive_max_retries,
        )
    else:
        if config.embedder not in rows:
            return None
        backend = make_embedder_from_config(config, dim=rows[config.embedder])
    if backend.model not in rows or backend.dim != rows[backend.model]:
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
