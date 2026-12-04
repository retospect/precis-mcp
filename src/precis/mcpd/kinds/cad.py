"""precis.handlers.cad.CadHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "cad"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}

_POS = list[float | str] | str
_DIR = list[float]


class Cad(Plugin):
    """Parametric solid-model design; analytic probes, exports, no meshing in the loop."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: str | None = None,
        a: str | None = None,
        alpha: float | str | None = None,
        axis: _DIR | None = None,
        b: str | None = None,
        c: _POS | None = None,
        component: str | None = None,
        cursor: str | None = None,
        d: _DIR | None = None,
        down: _DIR | None = None,
        fixed: str | None = None,
        joint: str | None = None,
        layer_height: float | str | None = None,
        layout: str | None = None,
        limit: int | None = None,
        max_bridge: float | str | None = None,
        max_overhang: float | str | None = None,
        meta_key: str | None = None,
        min_bed_contact: float | str | None = None,
        moving: str | None = None,
        n: int | None = None,
        o: _POS | None = None,
        of: str | None = None,
        p: _POS | None = None,
        file_path: str | None = None,
        phi: float | str | None = None,
        pitch: float | str | None = None,
        prefunits: str | dict[str, str] | None = None,
        r: float | str | None = None,
        relief_fit: str | None = None,
        state: dict[str, Any] | None = None,
        sweep_deg: float | str | None = None,
        tol: float | str | None = None,
        z: float | str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a cad design — the node tree, one node, an analytic probe or an export.

        Positions carry an explicit unit per component (p, o, c, z, r);
        directions are bare numbers (d, axis).

        Args:
            id: The design to read: its handle, slug or id; a node handle "ca<id>" reads one node. Omit it to list the designs, e.g. "flange".
            view: Which view: ray, point, arc, section, clearance, connectivity, dof, volume, mass, mold, scad, stl, 3mf, density-3mf, step, sweep, bom, printability, links, raw, log; none for the node tree. Ignored on a node id, e.g. "point".
            a: With view "connectivity" or "clearance", the first component name of the pair, e.g. "bracket".
            alpha: With view "mold", the draft angle with an explicit unit, e.g. "2deg".
            axis: With view "arc", the axis the arc turns around, bare numbers, default [0, 0, 1], e.g. [0, 0, 1].
            b: With view "connectivity" or "clearance", the second component name of the pair, e.g. "wheel".
            c: With view "arc" (required there), the arc centre with an explicit unit per component, e.g. ["0mm", "0mm", "4mm"].
            component: Scope a probe to one part instead of the whole design, e.g. "housing".
            cursor: With view "links", where the last page ended, as the previous answer's next line gives it, e.g. "<cursor from the answer>".
            d: With view "ray" (required there, with o), the ray direction, bare numbers, e.g. [1, 0, 0].
            down: With view "printability", the build direction to test, e.g. [0, 0, -1].
            fixed: With view "dof" (required there, with moving), the fixed component the moving part is measured against, e.g. "frame".
            joint: With view "sweep", sweep only this joint instead of every independent one, e.g. "arm".
            layer_height: With view "printability", the print layer height with an explicit unit, e.g. "0.2mm".
            layout: With view "mold", the slide layout: "k2" or "k3" (default each leaf's recorded pull), e.g. "k3".
            limit: With view "links", how many rows at most, e.g. 20.
            max_bridge: With view "printability", the longest unsupported bridge, with unit, e.g. "5mm".
            max_overhang: With view "printability", the steepest overhang angle allowed, e.g. "45deg".
            meta_key: With view "raw", show only this one field of the ref's meta, whole, e.g. "job_type".
            min_bed_contact: With view "printability", the smallest acceptable bed contact, a bare ratio with no unit, e.g. 0.2.
            moving: With view "dof" (required there, with fixed), the moving component, e.g. "slide".
            n: With view "sweep", cap on exact gap calls per pair (default 512, up to 1000000), e.g. 1024.
            o: With view "ray" (required there, with d), the ray origin with an explicit unit per component, e.g. ["-30mm", "0mm", "4mm"].
            of: With view "connectivity", the part whose neighbours to list, e.g. "bracket".
            p: With view "point" (required there), the point to classify with an explicit unit per component, e.g. ["0mm", "0mm", "4mm"].
            file_path: With an export view (stl, 3mf, density-3mf, step) or "mold", where to write the file or image instead of a temporary path, e.g. "/tmp/flange.stl".
            phi: With view "mold" and layout, the parting angle with an explicit unit, e.g. "30deg".
            pitch: With view stl, 3mf or printability, the mesh sample spacing for a design with rd or blend leaves, with an explicit unit, e.g. "0.2mm".
            prefunits: Force display units for this call, a comma list or per-dimension map, e.g. "mm,deg".
            r: With view "arc", the arc radius with an explicit unit, default 0, e.g. "18mm".
            relief_fit: With view "mold", "clip" lowers only the overhung relief, e.g. "clip".
            state: Pose joints for the probe: joint name to an explicit-unit angle (revolute/screw) or length (prismatic), e.g. {"arm": "45deg"}.
            sweep_deg: With view "printability", the orientation search sweep as a bare number of degrees, default 30, e.g. 15.
            tol: With view "connectivity", the contact distance override, explicit unit required, e.g. "0.1mm".
            z: With view "section", the section plane height with an explicit unit, default 0, e.g. "4mm".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: How far around the design to read: a rung of the fisheye ladder, optionally with +recall, e.g. "fisheye".

        Returns:
            The node tree, the probe's answer (classifications attribute material
            and void to the nodes responsible), or the export path, with the
            design's slug.

        Example:
            get {"path": "cad/get", "id": "flange", "view": "point", "p": ["0mm", "0mm", "4mm"]}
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
        """Search cad designs by intent — hits are whole designs, never nodes.

        Args:
            q: Required: what to look for, in plain words, e.g. "6-bolt flange".
            mode: How the search matches: hybrid, lexical, semantic or verbatim.
            page_size: How many results at most on one page, up to 100, e.g. 20.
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
            The matching designs, each with its handle, slug and title.

        Example:
            search {"q": "sensor bracket", "t": "cad"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create or replace a cad design from its text source, one node per line.

        id and text are required; an existing design with that id is replaced.

        Source grammar: "<name> <add|cut|intersect> <config> [@x,y,z] [rot:..]",
        every length with an explicit unit (cyl:r3mmh12mm, box:w40mmd20mmh10mm);
        "use <slug> as <name>" instances a sub-assembly; "part"/"port"/"mate"/"joint"
        assemble and articulate.

        Args:
            id: The design to create or replace, as a slug, e.g. "flange".
            text: The design source, e.g. "hub add cyl:r18mmh10mm". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: The short header of the design, one line, default the id, e.g. "6-bolt flange".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The design's slug, part and node counts, and its node tree.

        Example:
            create {"path": "cad/put", "id": "flange", "title": "6-bolt flange", "text": "hub add cyl:r18mmh10mm"}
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
        """Retire a cad design (soft delete).

        Args:
            id: The design to delete, as a slug, e.g. "flange".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation naming the design and its chunk count.

        Example:
            destroy {"path": "cad/delete", "id": "flange"}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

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
        """Link a cad design: folder placement, analysis, make-tree or part realization.

        rel is required and decides what target may be.

        Args:
            id: The design to link from: its handle, slug or id, e.g. "flange".
            mode: "add" the edge or "remove" it.
            target: The thing to link to, as a handle or kind:id, e.g. "folder:3".
            rel: Required: "parent" (target a folder), "analyzed-by" (target a finding or estimate; pins the design version), "made-by" (target make:<slug> or one step mk<id>) or "realized-by" (target component:<slug>), e.g. "parent".

        Returns:
            Confirmation of the edge; an analyzed-by attachment pins the content
            sha so later edits flag the analysis as stale.

        Example:
            create {"path": "cad/link", "id": "flange", "target": "folder:3", "rel": "parent"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
