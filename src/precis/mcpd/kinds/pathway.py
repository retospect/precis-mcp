"""precis_pathway.handler.PathwayHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "pathway"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Pathway(Plugin):
    """Catalyst reaction-network exploration (autocatpath) with NEB barriers and kinetics."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: str | None = None,
        U: float | None = None,
        axis: str | None = None,
        class_: str | None = None,
        columns: list[str] | None = None,
        cursor: str | None = None,
        environment: dict[str, Any] | None = None,
        hide_supply: bool | None = None,
        job: int | None = None,
        kinetics: bool | None = None,
        label_threshold_eV: float | None = None,
        limit: int | None = None,
        offset: int | None = None,
        pH: float | None = None,
        page_size: int | None = None,
        point: str | None = None,
        route_only: bool | None = None,
        size: list[float] | None = None,
        sort: list[list[str]] | None = None,
        top_n_barriers: int | None = None,
        where: dict[str, Any] | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a reaction pathway — network, energy profile, kinetics, or a table view.

        No id lists existing pathways; view "kinetics-summary" reads the
        population across pathways.

        Args:
            id: The pathway to read: its handle, slug or id; a slug may end in ~<source>→<target> to read one step, e.g. "no-nh3-pd".
            view: Which view: analysis, compare, intermediates, steps, kinetics, kinetics-sweep, kinetics-summary, optimum, objective, tpd, manifest, trust, warnings, profile, mermaid, network, methods, config, staircase, bundle-plan, e.g. "profile". Any other name is refused.
            U: Applied potential in V vs RHE, with view analysis, profile, mermaid, compare or staircase; shifts energies using recorded n_H while kinetics stays at its stored environment, e.g. -0.3.
            axis: With view "kinetics-summary" and no id, page this axis's complete value list with exact counts; not with class_, e.g. "environment_basis".
            class_: With view "kinetics-summary" and no id, list the pathways of one class as an "axis=value" token, e.g. "failed_observables=yes".
            columns: With view "compare", which table columns to show, e.g. ["pathway"].
            cursor: With view "compare", where the last page ended, as the answer's next line gives it, e.g. "<cursor from the answer>".
            environment: A stored-environment point to look up (never computed) on analysis, staircase or kinetics: T, p_total, gases, optional electrochemical block; not with U, pH, point or a step, e.g. {"T": 350, "p_total": 10, "gases": {"inputs": {"NO": 0.1, "H2": 1}, "outputs": "far"}}.
            hide_supply: With view "profile" or "mermaid", remove supply-bridge edges and isolated states, e.g. true.
            job: With view "bundle-plan", the numeric ref id of the seed job to plan for; needed when several succeeded, e.g. 4812.
            kinetics: With view "profile" or "mermaid", overlay the stored kinetics (Ea and uncertainty) without solving again, e.g. true.
            label_threshold_eV: With view "profile" or "mermaid", suppress barrier labels smaller than this in eV, e.g. 0.5.
            limit: With view "compare", how many rows at most, e.g. 20.
            offset: With view "kinetics-summary" and axis or class_, where in the listing to continue, e.g. 0.
            pH: With view "staircase" and U, a legacy CHE override, e.g. 7.
            page_size: With view "kinetics-summary" and axis or class_, how many rows at most on one page, up to 100, e.g. 20.
            point: With view "staircase", a legacy CHE override as "<U>,<pH>", not with U or pH, e.g. "-0.3,7".
            route_only: With view "profile" or "mermaid", keep only the shortest productive route, e.g. true.
            size: With view "profile" or "mermaid", the figure size as [width, height] in inches, e.g. [8, 6].
            sort: With view "compare", row ordering as [column, direction] pairs, e.g. [["RATE", "asc"]].
            top_n_barriers: With view "profile" or "mermaid", keep the N largest reaction barriers, e.g. 5.
            where: With view "compare", filter rows by exact values, lists or inclusive numeric ranges, e.g. {"failed_observables": "yes"}.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: How far around the pathway to read: a rung of the fisheye ladder, optionally with +recall, e.g. "fisheye".

        Returns:
            The rendered view: energies with pooled uncertainty (low-confidence
            flagged), the network/profile text or graph, or the table page,
            led by the pathway's handle; with no id, the list of pathways.

        Example:
            get {"path": "pathway/get", "id": "no-nh3-pd", "view": "profile"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        page_size: int | None = None,
        candidate: str | None = None,
        engine: str | None = None,
        args_status: str | None = None,
        tier: str | None = None,
        status: str | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Find pathways by slug, title, body text or a linked structure/quest handle.

        Args:
            q: A reaction label, slug words, or a structure (st...) or quest (qu...) handle; optional when an args filter is given, e.g. "NO→NH3".
            page_size: How many results at most (default 10), e.g. 20.
            candidate: Only pathways minted for this candidate structure, as a handle, ref id or slug, e.g. "st123".
            engine: Only pathways whose engine version contains this text, e.g. "0.43".
            args_status: Only pathways whose stored run status matches, e.g. "ready".
            tier: Only pathways of this compute tier: "screening", "neb" or "verify", e.g. "neb".
            status: Only refs with this STATUS tag value (the stored run status is args_status), e.g. "open".
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            The matching pathways, each with its slug.

        Example:
            search {"q": "NO to NH3 on palladium", "t": "pathway"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal[
            "preview",
            "revalidate",
            "recompute_kinetics",
            "verify",
            "measure_modes",
            "export",
        ]
        | None = None,
        text: str | dict[str, str] | None = None,
        tags: list[str] | None = None,
        claims: list[dict[str, Any]] | None = None,
        dir: str | None = None,
        environment: dict[str, Any] | None = None,
        job: int | None = None,
        manifest: str | None = None,
        objective: dict[str, Any] | None = None,
        seeds: int | list[Any] | None = None,
        sweep: dict[str, Any] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Run a reaction-network exploration from a YAML config body, or act on one.

        The config names a surface environment, a substrate and a target;
        without a mode the run relaxes every intermediate and finds NEB
        barriers. mode "preview" builds the network cheaply with no compute.
        Every mode except preview acts on an existing pathway and needs id, not text.

        Args:
            id: Name (slug) of the pathway to create or re-run, or the existing pathway a mode acts on; a run without id takes the config's name, e.g. "no-nh3-pd".
            mode: "preview" (network only), "verify" (multi-seed check), "measure_modes" (measure missing vibrational modes), "recompute_kinetics", "revalidate" (reproducibility check against the manifest) or "export" (write the repro bundle).
            text: The YAML config body: substrate, target, surface; required for a run or preview and unused by the other modes, e.g. "substrate: 'NO'". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Tags to put on a run or preview, each a plain tag or AXIS:value, e.g. ["project:nox"].
            claims: With mode "export", pins to record in the bundle, each {"id", "file" (a staged outputs record), "pointer" (JSON pointer), "label"}, e.g. [{"id": "tof", "file": "results.json", "pointer": "/tof"}].
            dir: With mode "export", the directory the repro bundle is written to (required), e.g. "/tmp/no-nh3-bundle".
            environment: With a run, preview or mode "recompute_kinetics", the gas and temperature block, laid over the YAML (a different one there is refused); on recompute it replaces the stored block and must keep the run temperature, e.g. {"T": 298.15, "gases": {"inputs": {"NO": 0.1, "H2": 1.0}, "outputs": "far"}}.
            job: With mode "export", the numeric ref id of the succeeded seed job to export; needed when several exist, e.g. 4812.
            manifest: With mode "revalidate", the manifest id from view "manifest"; defaults to the pathway's own, e.g. "<manifest id>".
            objective: With a run, preview or mode "recompute_kinetics", the objective block (maximise plus competing species); like environment it is laid over the YAML or replaces the stored one, e.g. {"maximise": "selectivity.NH3", "competing": ["CO", "H"]}.
            seeds: With mode "verify", how many fresh seeds to dispatch (default 3, at least 2) or an explicit list of seed numbers, e.g. 3.
            sweep: With mode "recompute_kinetics", replaces kinetics.sweep; shape-checked at put, e.g. {"T": [350, 900], "p_total": [0.1, 100]}.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            A finished in-process run's summary or the queued job's acknowledgement, with the pathway's slug; a repeat of an unchanged config says nothing is recomputed.

        Example:
            create {"path": "pathway/put", "id": "no-nh3-pd", "mode": "preview", "text": "substrate: 'NO'"}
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
        """Retire (soft-delete) a reaction pathway.

        Args:
            id: The pathway to retire: its handle, slug or id, e.g. "no-nh3-pd".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            A confirmation naming the pathway.

        Example:
            destroy {"path": "pathway/delete", "id": "no-nh3-pd"}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> str:
        """Add or remove tags on a reaction pathway.

        Args:
            id: The pathway to tag: its handle, slug or id, e.g. "no-nh3-pd".
            add: Tags to add, e.g. ["repro:frozen"].
            remove: Tags to remove, e.g. ["project:nox"].

        Returns:
            A confirmation naming the pathway.

        Example:
            create {"path": "pathway/tag", "id": "no-nh3-pd", "add": ["repro:frozen"]}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))
