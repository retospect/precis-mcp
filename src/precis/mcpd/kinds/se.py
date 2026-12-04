"""precis_se.handler.SeHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "se"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "edit": {
        "turn": "workbench chat turn stamped on the revision row; only the web workbench sends it",
    }
}

_VEC = list[float] | str


class Se(Plugin):
    """Structural/mechanical design: a block tree in metres with ports, joints and checks."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: str | None = None,
        a: str | None = None,
        against: str | None = None,
        alpha: float | None = None,
        arg: str | None = None,
        atom: str | int | None = None,
        atoms: list[str] | str | None = None,
        axis: _VEC | None = None,
        b: str | None = None,
        bistable: dict[str, Any] | None = None,
        block: str | None = None,
        bundle: dict[str, Any] | None = None,
        cargo_A3: float | str | None = None,
        charge: float | str | None = None,
        cursor: str | None = None,
        density: float | str | None = None,
        direction: _VEC | None = None,
        dp: float | str | None = None,
        dv: float | None = None,
        events: list[str] | str | None = None,
        exposure_A: float | str | None = None,
        face: str | None = None,
        fields: list[str] | str | None = None,
        fmt: str | None = None,
        format: str | None = None,
        frame: str | None = None,
        frames: int | None = None,
        from_: float | str | None = None,
        grid: int | None = None,
        inlet: str | None = None,
        node_kind: str | None = None,
        length: float | str | None = None,
        limit: int | None = None,
        lining: dict[str, Any] | None = None,
        load_cases: list[dict[str, Any]] | None = None,
        margin: bool | None = None,
        max_steps: int | None = None,
        mean_free_path: float | str | None = None,
        method: str | None = None,
        molecular_d: float | str | None = None,
        mu: float | str | None = None,
        multiplicity: int | None = None,
        n: int | None = None,
        name: str | None = None,
        nominal: float | str | None = None,
        normal: _VEC | None = None,
        nx: int | None = None,
        offset: int | None = None,
        origin: _VEC | None = None,
        outlet: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        particle_d: float | str | None = None,
        file_path: str | None = None,
        pitch: float | str | None = None,
        pocket_gap_A: float | str | None = None,
        prefunits: str | dict[str, str] | None = None,
        previous: list[str] | str | None = None,
        probe: str | None = None,
        profile: str | None = None,
        profile_samples: int | None = None,
        radii: dict[str, Any] | None = None,
        radius: float | str | None = None,
        ratio: float | str | None = None,
        reach: float | str | None = None,
        recompute: bool | None = None,
        rho: float | str | None = None,
        rho_p: float | str | None = None,
        scale: float | str | None = None,
        seed: int | None = None,
        seed_z: _VEC | None = None,
        shown_design_token: str | None = None,
        state: dict[str, str] | str | None = None,
        step: float | str | None = None,
        sweep: dict[str, Any] | None = None,
        target: str | dict[str, Any] | None = None,
        token: str | None = None,
        touched: bool | None = None,
        u0: float | str | None = None,
        walker: str | None = None,
        with_: str | None = None,
        z_offset_A: float | str | None = None,
        zplane: float | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one se design — the block tree, or a check/geometry view over it.

        The view decides which other arguments are accepted; a key the view
        does not read is rejected. No id lists the designs; view "joints"
        serves the joint vocabulary without an id.

        Args:
            id: The design to read: its handle, slug or id. "<slug>~<focus>" is the spatial fisheye, e.g. "st337119".
            view: The view; omit for the tree. Structure: block, report, catalogue, ports, connects, topology, chain, measures, revisions, branches, diff, contracts, datums, pockets, links, ops, export, cut. Checks: validate, drc, clearance, sites, sweep, stability, fasten, fit, freedom, assembly_check, mechanics, kinematics, joints, bom, order, print, fab, fret, interview, suggest_checks, provenance, literature. Spatial: ray, rays, inspect, flow, surface, surface_deviation, stations, pick, trace, parameterize, completion, completion_digest, e.g. "validate".
            a: With view "clearance" or "sites", the first block of the pair, a label or #uid, e.g. "housing".
            against: With view "diff", the other design's slug; with view "trace", the ref id of a run job to diff against; with view "ray", "last", a digest index or "v<N>" (a revision) to diff the ray against, e.g. "wheelchair-2".
            alpha: With view "flow" on a structure-bound lumen block (required there), the wall accommodation, 0 specular to 1 diffuse, e.g. 0.5.
            arg: With view "parameterize" (required), the name of the call argument to turn into a parameter, e.g. "pitch".
            atom: With view "trace", one atom as "<block>/<atom>" (or an atom with block); with view "pick", a 0-based ordinal or scene label with block, e.g. "plate/3".
            atoms: With view "trace", the atom set whose LCA frame and coverage to show, e.g. ["plate/3"].
            axis: With view "inspect" probe "ray" or "overlap", the probe ray direction as a vector, e.g. [0, 0, 1].
            b: With view "clearance" or "sites", the second block of the pair, a label or #uid, e.g. "lid".
            bistable: With view "stability", probe two free lengths as stable states: {"member": "a.p—b.p", "trans": m, "cis": m}, e.g. {"member": "tie.ab", "trans": 0.1, "cis": 0.09}.
            block: Which block a per-block view reads, a label or "#<uid>"; needed by block, report, surface, inspect, flow, pick and a transient ray, e.g. "frame".
            bundle: With view "ray" on a transient ray, n rays on a circle around the axis: {"radius": length, "count": 3 or more}, e.g. {"radius": "1 mm", "count": 6}.
            cargo_A3: With view "clearance", the cargo volume in cubic ångström the pocket must fit, e.g. 100.0.
            charge: With view "surface", the total charge of the surface calculation, e.g. 0.
            cursor: With view "links", where the last page ended, e.g. "<cursor from the answer>"; with view "stations", the walker's cursor port (default "cursor"), e.g. "tip".
            density: With view "surface", the surface point density per Å² (0 to 20), e.g. 4.0.
            direction: With view "ray", the ray direction vector in the block frame, e.g. [0, 0, 1].
            dp: With view "flow", the pressure drop in Pa; give dp or u0, not both, with mu and rho, e.g. 1000.0.
            dv: With view "flow" on a thin chamber (required there), the reduced vertical dispersion, e.g. 6.0.
            events: With view "inspect" probe "ray", the ray fields to merge (pass, charge, pi, frame, relax, region; default pi and frame), e.g. ["pi", "frame"].
            exposure_A: With view "sites", the exposure threshold in ångström, 0.5 to 20 (default 3.0), e.g. 3.0.
            face: With view "sites", which face to read: "in", "out", "axial" or "both" (default), e.g. "both".
            fields: With view "ray", the fields the ray reports: pass, charge, pi, frame, relax or region, e.g. ["pi", "frame"].
            fmt: With view "print" and block, write the file as "stl" or "3mf" (a print group takes "3mf" only), e.g. "stl".
            format: With view "export", "cut", "flow" or "surface", the output format, e.g. "scadnano".
            frame: With view "trace" or "parameterize", a trace frame, "frame:<key>" or "<key>"; with view "ray", the ray's frame: "world" or "port:<name>" (omit for the block), e.g. "frame:tube".
            frames: With view "flow", how many animation frames of the tracer paths to record (default 0), e.g. 20.
            from_: With view "ray", the distance along the ray from which hits are listed, metres or with a unit, e.g. "2 nm".
            grid: With view "inspect" probe "overlap", the sampling grid resolution, 8 through 128 (default 48), e.g. 48.
            inlet: With view "flow", the inlet patch selector, e.g. "patch:cell.side3@0,0+0.006x0.001".
            node_kind: With view "ray" on a transient ray, its kind: "probe", "bolt_axis", "tool_access", "load_path" or "manufacturability", e.g. "probe".
            length: With view "ray" (required on a transient ray) or inspect probe "ray", the ray length, metres or with a unit, e.g. "8 nm".
            limit: With view "links" or "sites", how many rows at most; on "ops" a deprecated form of page_size, e.g. 20.
            lining: With view "clearance", groups lining each block's pocket, block -> [{"site", "group"}], e.g. {"shell6": [{"site": 137, "group": "OH"}]}.
            load_cases: With view "validate", "drc" or "stability", the load cases to check, e.g. [{"name": "service", "loads": {"beam": [0, 0, -40]}}].
            margin: With view "provenance", show the margin audit instead of the claims list, e.g. true.
            max_steps: With view "inspect" probe "ray", the march budget (default 4096, capped 65536), e.g. 8192.
            mean_free_path: With view "flow", the gas mean free path in m, e.g. 6.8e-8.
            method: With view "inspect" probe "thickness", the column method: "ray" (default) or "ball", e.g. "ray".
            molecular_d: With view "flow", the molecular diameter in m, e.g. 3.7e-10.
            mu: With view "flow", the fluid dynamic viscosity in Pa·s, e.g. 0.001.
            multiplicity: With view "surface", the spin multiplicity, e.g. 2.
            n: With view "flow", the tracer count (default 400), e.g. 200.
            name: With view "ray", the stored ray's name; on views "block" and "surface_deviation" an alias of block, e.g. "up".
            nominal: With view "inspect" probe "thickness", the nominal wall thickness (metres or with a unit) used to mark thick samples, e.g. "0.5 nm".
            normal: With view "inspect" probe "section", the cutting plane normal, e.g. [0, 0, 1].
            nx: With view "flow", the horizontal grid resolution, e.g. 64.
            offset: With view "ops", the 0-based op index to start at (deprecated; use page and page_size), e.g. 0.
            origin: With view "inspect" or "ray", the probe or ray start point as a vector, metres or with units, e.g. "[0 0 -1] nm".
            outlet: With view "flow", the outlet patch selector, e.g. "patch:cell.side1@0,0+0.006x0.001".
            page: With view "ops" or "sites", which page of the results, counting from 1, e.g. 1.
            page_size: With view "ops" or "sites", how many rows on one page; 0 means everything from the window start, e.g. 5.
            particle_d: With view "flow", the particle diameter in m, e.g. 1e-6.
            file_path: With view "print", where to write the export file, e.g. "out/frame.stl".
            pitch: With view "inspect" probe "section" or "thickness", the grid spacing, metres or with a unit, e.g. "0.5 nm".
            pocket_gap_A: With view "clearance" or "sites", the pocket wall gap in ångström, e.g. 1.5.
            prefunits: Force display units for this call, a comma list or per-dimension map, e.g. "nm,deg".
            previous: With view "validate", "drc" or "clearance", finding ids of an earlier report to diff against, e.g. "ab12cd34ef56".
            probe: With view "inspect", the probe family: "ray", "section", "overlap" or "thickness", e.g. "ray".
            profile: With view "flow" on a thin chamber, the velocity profile: "plug" or "parabolic" (default), e.g. "parabolic".
            profile_samples: With view "inspect" probe "ray", sample count for the free-radius profile, e.g. 200.
            radii: With view "inspect", per-element van der Waals radius overrides in ångström, e.g. {"C": 0.9}.
            radius: With view "inspect" probe "ray" (beam radius) or "overlap" (probe cylinder), metres or with a unit, e.g. "0.4 nm".
            ratio: With view "inspect" probe "thickness", samples thicker than ratio times nominal count as thick (default 1.5), e.g. 1.5.
            reach: With view "ray", the reach in ångström as a bare number above 0, e.g. 4.0.
            recompute: With view "fit", recompute rather than read the stored fit result, e.g. true.
            rho: With view "flow", the fluid density in kg/m³, e.g. 1000.0.
            rho_p: With view "flow", the particle density in kg/m³, e.g. 1050.0.
            scale: With view "surface", the van der Waals radius scale (0.5 to 3.0); with view "print" and block, the print scale, e.g. 1.0.
            seed: With view "flow", the random seed of the tracer walk (default 0), e.g. 42.
            seed_z: With view "flow", the vertical seeding band as [low, high] fractions of the gap (default [0.0, 0.5]), e.g. [0.0, 0.5].
            shown_design_token: With view "completion", the token of the design already shown, e.g. "<token>".
            state: Pose declared block states for this read, block label to state name; only on the tree, block, chain, clearance and drc views, e.g. {"arm": "folded"}.
            step: With view "ray", the march step in ångström as a bare number above 0, e.g. 0.5.
            sweep: With view "clearance", rotate b about an axis: {"axis": "a"|"b"|[point, direction], "step", "range"}, e.g. {"axis": "b", "step": "15 deg"}.
            target: With view "inspect", the atoms to probe: atom labels, "frame:<key>", "find:element=<El>" or "pi:<id>"; with view "surface_deviation", an explicit target map {"features": [...]}; with view "stations", a target port "<block>.<port>", e.g. "frame:tube".
            token: With view "pick" (instead of block and atom), a token from an earlier pick, e.g. "<se:12#3>".
            touched: With view "trace" and atom, also list the modifier frames that changed the atom.
            u0: With view "flow", the inlet velocity in m/s; give u0 or dp, not both, with mu and rho, e.g. 0.01.
            walker: With view "stations", which walker block to read the stations of, e.g. "w".
            with_: With view "inspect" probe "overlap", the other selector to intersect with, e.g. "frame:guest".
            z_offset_A: With view "surface_deviation", a rigid z offset in ångström of an explicit target; needs target, e.g. 0.5.
            zplane: With view "flow" on a thin chamber, the tracking plane as a fraction of the gap (default 0.99), e.g. 0.99.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: How far around the design to read: a rung of the fisheye ladder, optionally with +recall, e.g. "fisheye".

        Returns:
            The rendered view as text: the tree with validate tallies, or the
            check view's findings (rows carry 12-hex ids), with the design's slug.

        Example:
            get {"path": "se/get", "id": "st337119", "view": "validate"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        page_size: int | None = None,
        wants: dict[str, Any] | None = None,
        compose: dict[str, Any] | str | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        folder: str | int | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Search se designs; wants= ranks library blocks by declared capabilities.

        Args:
            q: What to look for, in plain words, e.g. "spoke wheel".
            mode: How the search matches: hybrid, lexical, semantic or verbatim.
            page_size: How many results at most on one page, up to 100, e.g. 20.
            wants: Capability requirements a library block must declare, ranked best-first, e.g. {"joint": "revolute", "port": "click"}.
            compose: A composition ask (rotary unit plus arms, the lever family) meeting a delta or span, e.g. {"delta": "90 deg"}.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            The matching designs or, with wants/compose, the ranked library blocks
            or a composition proposal, each with its slug.

        Example:
            search {"q": "spoke wheel", "t": "se"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        ops: list[dict[str, Any]] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        description: str | None = None,
        prefunits: str | dict[str, str] | None = None,
        scenario: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create an se design or REPLACE one wholesale; ops go in text as JSON.

        put is a full replace, not a patch — incremental changes belong on
        edit. Its only payload keys are description, ops, scenario and
        prefunits; an empty put is refused while the design has blocks.

        Args:
            id: The design to create or replace: its handle, slug or id; omit it to derive the slug from title, e.g. "wheelchair-2".
            text: The whole design as JSON: {"ops": [{"op": "add_block", ...}], "scenario"?, "description"?}, e.g. a JSON object with an "ops" list. Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: The short header of the design, one line; without id the slug is derived from it, and a derived slug that already names a design is refused, e.g. "Wheelchair frame".
            ops: The op batch as a parameter instead of inside text, e.g. [{"op": "add_block", "name": "frame", "envelope": "box:w0.1d0.1h0.01"}].
            tags: Tags to put on, each a plain tag or AXIS:value, e.g. ["project:mobility"].
            untags: Tags to take off, e.g. ["STATUS:open"].
            description: What the design is, stored in its meta, e.g. "Folding wheelchair frame, second iteration".
            prefunits: Sticky display-unit preference stored on the design, e.g. "mm,deg".
            scenario: The production context: "prototype", "small_batch" or "mass_production", e.g. "prototype".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created or replaced design with its slug, ending in a validate
            digest of what the check views report.

        Example:
            create {"path": "se/put", "title": "Wheelchair frame", "ops": [{"op": "add_block", "name": "frame", "envelope": "box:w0.1d0.1h0.01"}]}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        ops: list[dict[str, Any]] | None = None,
        text: str | dict[str, str] | None = None,
        prefunits: str | dict[str, str] | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Apply an atomic op batch to an se design — the incremental write path.

        Ops: add_block/connect/set_pose/set_envelope/add_port/set_load and
        many more; one bad op rolls the whole batch back. Blocks are
        addressed by label or "#<uid>".

        Args:
            id: The design to edit: its handle, slug or id, e.g. "wheelchair-2".
            ops: The op batch, each op a JSON object with an "op" key, e.g. [{"op": "set_pose", "block": "frame", "pose": "[0 0 4] mm"}].
            text: The op batch as JSON text instead of the ops parameter, e.g. a JSON object with an "ops" list. Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            prefunits: Sticky display-unit preference stored on the design, e.g. "mm,deg".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The edit echo with what each op understood (canonical units), ending
            in a validate digest.

        Example:
            create {"path": "se/edit", "id": "wheelchair-2", "ops": [{"op": "set_pose", "block": "frame", "pose": "[0 0 4] mm"}]}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Delete an se design; bound structure refs retire unless still live elsewhere.

        Args:
            id: The design to delete: its handle, slug or id, e.g. "wheelchair-2".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation of the deletion.

        Example:
            destroy {"path": "se/delete", "id": "wheelchair-2"}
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
        """Add or remove tags on an se design.

        Args:
            id: The design to tag: its handle, slug or id, e.g. "wheelchair-2".
            add: Tags to add, e.g. ["STATUS:open"].
            remove: Tags to remove, e.g. ["STATUS:open"].

        Returns:
            The design's tags after the change.

        Example:
            create {"path": "se/tag", "id": "wheelchair-2", "add": ["STATUS:open"]}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["add", "remove"] | None = None,
        target: str | None = None,
        rel: str | None = None,
    ) -> str:
        """Link an se design to another ref, or remove the edge with mode "remove".

        Args:
            id: The design to link from: its handle, slug or id, e.g. "wheelchair-2".
            mode: "add" the edge or "remove" it.
            target: The thing to link to, as a handle or kind:id; "folder:N" files the design into a folder, e.g. "quest:mobility".
            rel: The link relation, a slug: "serves" for the quest the design serves, default "related-to", e.g. "serves".

        Returns:
            Confirmation of the edge, visible in view "links".

        Example:
            create {"path": "se/link", "id": "wheelchair-2", "target": "folder:3", "rel": "parent"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
