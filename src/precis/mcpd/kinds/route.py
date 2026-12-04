"""precis_chem.route.RouteHandler"""

from __future__ import annotations

from typing import Any

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "route"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Route(Plugin):
    """Retrosynthesis route graphs planned off the request path by a chemistry engine."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: str | None = None,
        q: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one retrosynthesis route graph, its descriptors, or a cached strategy rerank.

        Without id it lists routes. A get never plans or reranks; a route with no plan yet reports
        its status, so poll again.

        Args:
            id: The route slug; omit it to list routes, e.g. "aspirin".
            view: "metrics" (also "descriptors", "score") gives route descriptors; "steer"
                reads a cached rerank and needs q; "route", "graph" or "tree" (or none)
                give the route graph. Only once a plan has landed, e.g. "steer".
            q: Required with view "steer": the strategy whose cached rerank is read, up to
                500 characters, e.g. "avoid protecting groups".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood of the route instead of its page, e.g. "fisheye".

        Returns:
            The route list, status, step graph with buyable leaves and advisory constraint flags,
            descriptor table, or cached strategy ranking with rationales.

        Example:
            get {"path": "route/get", "id": "aspirin"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        target: str | None = None,
        engine: str | None = None,
        title: str | None = None,
        requested_by: int | str | None = None,
        max_steps: int | None = None,
        max_routes: int | None = None,
        constraints: list[str] | str | None = None,
        strategy: str | None = None,
        refresh: bool | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Plan a retrosynthesis route for a target molecule, or rank an existing plan by strategy.

        Needs id and target. Re-putting a slug with the same target, engine, max_steps,
        max_routes and constraints is a cache hit; strategy is not part of that address.

        Args:
            id: The route slug to create or replan; required, e.g. "aspirin".
            target: Required. Product SMILES to plan toward; take it from a sourced
                structure, not memory, e.g. "CC(=O)Oc1ccccc1C(=O)O".
            engine: "stub" (default, in-process), "aizynth" or "askcos"; the last two need
                the compute node and are refused when none is configured, e.g. "aizynth".
            title: Display title, default the slug, e.g. "Aspirin synthesis".
            requested_by: Numeric id of a todo to block on the queued job (a non-numeric
                value is ignored), e.g. 123.
            max_steps: Maximum retrosynthesis depth, default 6, e.g. 6.
            max_routes: Candidate routes kept, 1 or more; container engines only, e.g. 10.
            constraints: Platform constraint names, one comma-separated string or a list;
                only "ewod-oil" exists, e.g. ["ewod-oil"].
            strategy: Plain-language ranking strategy, up to 500 characters; recorded and
                scored by a model off the request path, e.g. "avoid protecting groups".
            refresh: With strategy on an already-ranked plan, ask the model again; the new
                ranking replaces the old only if it scores a route.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            A cache-hit route rendering, or an acknowledgement that planning was run or queued,
            naming the route ref and any steer-only rerank job.

        Example:
            create {"path": "route/put", "id": "aspirin", "target": "CC(=O)Oc1ccccc1C(=O)O", "engine": "aizynth"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-retire a retrosynthesis route.

        Args:
            id: The route slug, e.g. "aspirin".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            An acknowledgement naming the retired route; the row remains recoverable at the storage layer.

        Example:
            destroy {"path": "route/delete", "id": "aspirin"}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))
