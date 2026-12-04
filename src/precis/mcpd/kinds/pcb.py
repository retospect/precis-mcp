"""precis.handlers.pcb.PcbHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "pcb"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "put": {
        "cleanup": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
        "corridor": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
        "escape": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
        "layer_cost": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
        "loop": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
        "negotiate": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
        "off_axis": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
        "place": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
        "router": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
        "warm_start": (
            "legacy router option the topological placer never reads; the handler accepts and drops it"
        ),
    }
}


class Pcb(Plugin):
    """Circuit-board designs: netlist, placement, checks, fabrication exports."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: Literal[
            "crossings",
            "ratsnest",
            "drc",
            "check",
            "trace",
            "proximity",
            "measures",
            "feasibility",
            "bom",
            "cpl",
            "netlist",
            "dsn",
            "mechanical",
            "gerber",
            "epro",
            "fab",
            "route-status",
            "congestion",
            "planes",
            "stackup",
            "channel-map",
            "topo",
            "frames",
            "wire",
            "part",
            "layer",
            "snippet",
            "svg",
            "schematic",
            "capability",
            "links",
            "raw",
            "log",
            "footprints",
            "footprint",
            "pinout",
            "pinout-preview",
            "notes",
            "availability",
            "placement",
        ]
        | None = None,
        a: str | None = None,
        against: str | int | None = None,
        allow_synthesized: bool | None = None,
        b: str | None = None,
        bbox: list[float] | None = None,
        cursor: str | None = None,
        dir: str | None = None,
        flip: bool | None = None,
        focus: str | None = None,
        format: str | None = None,
        frame: str | None = None,
        fresh: bool | None = None,
        include: list[str] | None = None,
        layer: str | None = None,
        layers: list[str] | None = None,
        level: str | None = None,
        limit: int | None = None,
        margin: int | float | None = None,
        meta_key: str | None = None,
        min_length: int | float | None = None,
        name: str | None = None,
        net: str | None = None,
        net_class: str | None = None,
        nets: list[str] | None = None,
        offset: int | None = None,
        only: bool | None = None,
        part: str | None = None,
        phase: str | None = None,
        pin: str | None = None,
        pins: list[dict[str, object]] | None = None,
        refdes: str | list[str] | None = None,
        rule: str | None = None,
        run: str | int | None = None,
        severity: str | None = None,
        sheet: str | None = None,
        side: str | None = None,
        verify: bool | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a board as a netlist, geometry report, check table or export.

        Omit `view` for the table of contents; use board#REFDES or board@NET in `id` for one hop.
        With no id, lists the boards.

        Args:
            id: The board, its slug or numeric id; append #REFDES for one part or @NET for one net, e.g. "sensor-node#U1".
            view: The board read or export to produce; omit it for the netlist table of contents. "pinout", "pinout-preview" and "footprint" need id as board#REFDES.
            a: With view "proximity", the first reference designator, e.g. "U1".
            against: With view "topo", the other run to diff against: a job ref id or "latest", e.g. "latest".
            allow_synthesized: Allow export views to use guessed pad geometry; otherwise they refuse it.
            b: With view "proximity", the second reference designator, e.g. "C1".
            bbox: A millimetre region [x0, y0, x1, y1] for svg or inspection views, e.g. [0, 0, 20, 10].
            cursor: With view "links", where the last page ended, e.g. "<cursor from the answer>".
            dir: For file-export views, the output directory inside the export area, e.g. "exports/sensor-node".
            flip: With view "svg" at level "fab", mirror the render as seen from the bottom.
            focus: With view "schematic", the net or part to emphasise, e.g. "I2C_SCL".
            format: The output form for views that offer one: "json" for footprints, "svg" or "ledger" for capability, e.g. "json".
            frame: With view "frames", the frame key or id to read, e.g. "board.part:12".
            fresh: With view "check" or "drc", recompute instead of reusing the latest equivalent run.
            include: With view "svg" at level "board", the element kinds to include, e.g. ["copper", "outline"].
            layer: The copper or silk layer to inspect or filter, e.g. "F.Cu".
            layers: With view "svg" at level "board", the layer names to draw, e.g. ["F.Cu", "B.Cu"].
            level: With view "svg", which render to produce: "board", "sketch" or "fab", e.g. "fab".
            limit: With view "links", how many links at most, e.g. 20.
            margin: Millimetres of context around refdes-selected geometry, e.g. 2.
            meta_key: With view "raw", show only this one meta field whole, e.g. "generated".
            min_length: With view "wire", hide segment rows shorter than this many mm, e.g. 0.5.
            name: With view "capability", the generator name to read when the board has several, e.g. "ARR1".
            net: A net name or glob used by trace, wire, frames and inspection views, e.g. "I2C_SCL".
            net_class: A net-class glob filter for wire, layer and snippet views, e.g. "power".
            nets: With view "svg" at level "fab", net names to highlight, e.g. ["GND"].
            offset: Where an inspection view continues; the previous answer gives it, e.g. 0.
            only: With view "schematic" and focus, omit non-focus geometry instead of dimming it.
            part: With view "topo", which part of the run to read: "summary", "pairs", "elites", "svg" or "route", e.g. "pairs".
            phase: With view "check" or "drc", the design phase whose rules apply: "netlist", "placed", "routed" or "fab", e.g. "fab".
            pin: A pad number or pin name as REFDES.PIN for view "wire", e.g. "U1.3".
            pins: With view "pinout-preview", proposed pin-to-pad assignments, e.g. [{"name": "CLK", "pad": "2"}].
            refdes: A reference designator, glob, or list of them for inspection, frames and fab scoping, e.g. "U1".
            rule: With view "check" or "drc", only this rule or comma-separated rules, e.g. "unrouted".
            run: With view "topo", the run to read: a job ref id or "latest", e.g. "latest".
            severity: With view "check" or "drc", only findings of this severity: "error" or "warn", e.g. "error".
            sheet: With view "schematic", one sheet to render, e.g. "power".
            side: With view "part", only parts on this side: "top" or "bottom", e.g. "top".
            verify: With view "epro", re-read the export and report what the round trip loses.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the board graph neighbourhood instead of its page, e.g. "fisheye+1hop".

        Returns:
            The board summary, one selected part or net, the requested analysis,
            or the export text/path. Board handles appear as pb ids where a ref is shown.

        Example:
            get {"path": "pcb/get", "id": "sensor-node"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        mode: str | None = None,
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
        """Find board designs by their names, parts, nets and intent.

        Args:
            q: Required. Plain words describing the board or its circuit, e.g. "I2C sensor node".
            mode: Retrieval mode; "lexical" disables the meaning-based leg, e.g. "lexical".
            page_size: How many results at most (default 20), e.g. 20.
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
            Matching board rows with pb handle, design slug and title.

        Example:
            search {"q": "I2C sensor node", "t": "pcb"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        a: str | None = None,
        achieve_date: int | None = None,
        add: bool | dict[str, object] | None = None,
        autoplace: dict[str, object] | None = None,
        b: str | None = None,
        batch_ref: str | None = None,
        billing_address: dict[str, object] | None = None,
        billing_address_flag: int | None = None,
        body_dia_mm: int | float | None = None,
        city: str | None = None,
        clearance_mm: int | float | None = None,
        components: list[dict[str, object]] | None = None,
        confirm: str | None = None,
        connections: list[dict[str, object]] | None = None,
        country: str | None = None,
        drill: int | float | None = None,
        dry_run: bool | None = None,
        dx: int | float | None = None,
        dy: int | float | None = None,
        features: list[dict[str, object]] | None = None,
        field_polish: bool | None = None,
        fixed: str | None = None,
        fixed_side: bool | None = None,
        footprint: dict[str, object] | None = None,
        footprints: list[dict[str, object]] | None = None,
        force: bool | None = None,
        fresh: bool | None = None,
        from_: str | None = None,
        generators: list[dict[str, object]] | None = None,
        ground: str | None = None,
        group_fixed: bool | None = None,
        groups: bool | None = None,
        h: int | float | None = None,
        hole: str | int | None = None,
        hole_dia_mm: int | float | None = None,
        item: str | None = None,
        iters: int | None = None,
        label: str | None = None,
        label_spot: str | None = None,
        layer: str | None = None,
        layers: list[dict[str, object]] | None = None,
        limit: int | None = None,
        mask: str | None = None,
        max_travel_mm: int | float | None = None,
        measures: list[dict[str, object]] | None = None,
        args_meta: dict[str, object] | None = None,
        missing: bool | None = None,
        moves: list[dict[str, object]] | None = None,
        name: str | None = None,
        net: str | None = None,
        net_classes: dict[str, object] | None = None,
        nets: list[dict[str, object]] | None = None,
        offset: int | None = None,
        op: str | None = None,
        order_type: int | None = None,
        pad: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        part: str | None = None,
        parts: list[str] | None = None,
        paste: str | None = None,
        pcb_param: dict[str, object] | None = None,
        phase: str | None = None,
        pin: str | None = None,
        pins: list[dict[str, object]] | None = None,
        placer: str | None = None,
        poly: list[list[float]] | None = None,
        postcode: str | None = None,
        preset: str | None = None,
        priority: int | None = None,
        profile: str | None = None,
        qty: int | None = None,
        radius_mm: int | float | None = None,
        refdes: str | None = None,
        remove: bool | None = None,
        reorder: bool | None = None,
        report: bool | None = None,
        restore_hole: int | None = None,
        revert: bool | None = None,
        ring_dia_mm: int | float | None = None,
        role: str | None = None,
        roles: dict[str, object] | None = None,
        room_id: int | None = None,
        rot: int | float | str | None = None,
        rot_deg: int | float | str | None = None,
        route: bool | None = None,
        rules: dict[str, object] | None = None,
        run: dict[str, str] | None = None,
        run_job: int | None = None,
        seed: int | None = None,
        shape: str | None = None,
        shipping_address: dict[str, object] | None = None,
        shipping_method: str | None = None,
        side: str | int | None = None,
        slot: list[float] | None = None,
        smt_stencil: dict[str, object] | None = None,
        snap: bool | None = None,
        source: str | None = None,
        tax_or_vat: str | None = None,
        thickness_mm: int | float | None = None,
        to: str | None = None,
        trace: dict[str, object] | None = None,
        value: str | None = None,
        w: int | float | None = None,
        x: int | float | None = None,
        y: int | float | None = None,
        meta: dict[str, object] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create or extend a board batch, or run one board operation.

        Batch fields belong together; `op` operations do not mix with netlist-authoring fields.

        Args:
            id: The design slug to create or extend; op "footprint" may omit it, e.g. "sensor-node".
            title: The design title on create or fork, one line, e.g. "I2C sensor node".
            tags: Tags to add to the board, each plain or AXIS:value, e.g. ["SPACE:design"].
            untags: Tags to remove from the board, e.g. ["STATUS:draft"].
            a: With op "pin_side", the first endpoint as REFDES.PIN, e.g. "U1.SCL".
            achieve_date: With op "order", the requested delivery timestamp JLCPCB expects, e.g. 1767225600.
            add: With op "pad", true authors a pad; a dict supplies extra pad fields, e.g. {"shape":
                    "rect"}.
            autoplace: Deprecated alias for op "place"; same placement options, e.g. {"iters": 2000}.
            b: With op "pin_side", the second endpoint as REFDES.PIN, e.g. "R1.1".
            batch_ref: Sha256 of a batch staged through the upload door; reads that batch instead of inline fields, e.g. "9f4c2a".
            billing_address: With op "order", JLCPCB billing-address fields as an object, e.g. {"firstName": "Ada", "country": "DE"}.
            billing_address_flag: With op "order", JLCPCB's billing-address selector integer, e.g. 1.
            body_dia_mm: With op "corner_nuts", outside diameter of each nut body in mm, e.g. 5.0.
            city: With op "order", the destination city used for the quote, e.g. "Berlin".
            clearance_mm: With op "corner_nuts", keep-out clearance around each nut in mm, e.g. 0.5.
            components: Batch components: refdes, pins, optional label/part/footprint/pose, e.g. [{"refdes":"U1","pins":[{"name":"SCL"}]}].
            confirm: The exact token "add-to-cart" required with op "order" and dry_run false, e.g. "add-to-cart".
            connections: Batch net connections, each net/refdes/pin plus optional note, e.g. [{"net":
                    "I2C_SCL", "refdes": "U1", "pin": "SCL"}].
            country: With op "order", the destination country used for the quote, e.g. "DE".
            drill: With op "pad", plated drill diameter in mm; with hole add, the hole diameter, e.g. 0.8.
            dry_run: Report what op "order" or "fork" would do without writing or ordering.
            dx: With op "pad", rightward shift of the pad centre in footprint-local mm, e.g. 0.2.
            dy: With op "pad", upward shift of the pad centre in footprint-local mm, e.g. 0.1.
            features: Batch board features such as outline, holes, rooms and enclosure dimensions, e.g. [{"ftype":"outline","polygon":[[0,0],[20,0],[0,10]]}].
            field_polish: Deprecated placement flag ignored by the current placer.
            fixed: With op "move" or a component row, placement lock: "xy" or "both", e.g. "xy".
            fixed_side: With op "move", lock or unlock the part's current board side.
            footprint: Footprint op document authored under one part C-number, e.g. {"pads":[{"number":"1","x":0,"y":0,"w":0.6,"h":0.6}]}.
            footprints: Batch design-local footprint definitions, each with a name and pad rows, e.g. [{"name": "TP", "pads": []}].
            force: Re-fetch a cached footprint, re-queue failed datasheets, or override a placement-gate refusal where accepted.
            fresh: With op "check", record a fresh check rather than reusing an equivalent run.
            from_: With op "fork", the source board slug or handle, e.g. "sensor-node".
            generators: Batch computed-component generators and parameters, e.g. [{"name":"ARR1","generator":"ewod_pad_array","params":{"grid":[9,9]}}].
            ground: With op "stackup" and preset, the ground net name to substitute, e.g. "VSS".
            group_fixed: With op "move", lock or unlock every member of the part's rigid group.
            groups: With op "place", organise recognised support-passive groups after annealing.
            h: With op "pad", absolute pad height in mm, e.g. 0.6.
            hole: With op "pad", "add" authors a non-plated hole or a hole index selects one, e.g. "add".
            hole_dia_mm: With op "corner_nuts", drill diameter in mm, e.g. 2.2.
            item: With op "review", only this checklist item name, e.g. "pcb-tapeout".
            iters: With op "place", how many annealing iterations the worker runs, e.g. 2000.
            label: With op "part", replacement display label for the bound component, e.g. "10k 0402".
            label_spot: With op "move", where the reference label goes, such as "top-right"; null clears it, e.g. "top-right".
            layer: With op "plane_net", the stackup layer assigned to the net; with pad add, its layer, e.g. "In1.Cu".
            layers: With op "stackup", ordered layers with names, roles and optional plane data, e.g. [{"name":"F.Cu","role":"signal"}].
            limit: With op "review", how many unchecked items at most, e.g. 20.
            mask: With op "pad" add, solder-mask opening shape or expansion, e.g. "full".
            max_travel_mm: With op "move", soft-pin travel limit in mm; null clears it, e.g. 0.5.
            measures: Batch design-intent measures: metric, operands, goal and reason, e.g. [{"metric":"separation","operands":["U1","C1"],"goal":2}].
            args_meta: Design metadata stored on the board by a batch put, as an object, e.g. {"revision":
                    "A"}.
            missing: With op "footprint", fetch footprints for every uncached catalog part placed on the board.
            moves: Bulk rows for op "move" or "part", each refdes plus fields to change, e.g. [{"refdes":"U1","x":10,"y":5}].
            name: With op "class_rules", the net class whose rules are being set, e.g. "power".
            net: The net an op edits: rip, pin_side or plane_net, e.g. "I2C_SCL".
            net_classes: Batch per-class routing and clearance rules keyed by class name, e.g. {"power":{"clearance_mm":0.3}}.
            nets: Batch net rows; name required, with class/current/electrical limits, e.g. [{"name":"GND","class":"gnd","current":0.5}].
            offset: Paging offset accepted by list-like ops that use one, e.g. 0.
            op: Board operation to run instead of batch authoring, e.g. "place".
            order_type: With op "order", JLCPCB's order-type integer; default 1, e.g. 1.
            pad: With op "pad", the pad number to patch, add, remove or revert, e.g. "3".
            page: For a paginated op response, which page counting from 1, e.g. 2.
            page_size: With op "review", how many items at most, 1 through 60, e.g. 20.
            part: With op "part", the catalog C-number to bind; with op "footprint", the C-number to fetch or author, e.g. "C25741".
            parts: With op "footprint", several catalog C-numbers to fetch, e.g. ["C25741", "C1525"].
            paste: With op "pad" add, paste coverage: "full" or "none", e.g. "full".
            pcb_param: With op "order", JLCPCB pcbParam craft-code overrides as an object, e.g. {"pcbColor": 2}.
            phase: With op "phase", the design phase to claim: "netlist", "placed", "routed" or "fab", e.g. "fab".
            pin: With op "pin_rename" or "pin_remove", the pad number or pin name, e.g. "8".
            pins: With op "pins", pin semantics rows for one component, e.g. [{"name": "VDD", "etype":
                    "power_in"}].
            placer: With op "place", the placer implementation; only "topo" is accepted, e.g. "topo".
            poly: With op "pad" add, polygon pad vertices in footprint-local mm, e.g. [[0, 0], [1, 0], [0, 1]].
            postcode: With op "order", destination postal code used for the quote, e.g. "10115".
            preset: With op "stackup", a named stackup preset; with op "place" plus topo, a placement preset, e.g. "4l-two-sided".
            priority: With op "plane_net", integer pour priority for overlapping regions, e.g. 10.
            profile: The board manufacturing profile: "prod" or "prototype", e.g. "prototype".
            qty: With op "order", number of boards to quote or order, e.g. 5.
            radius_mm: With op "corner_nuts", corner radius in mm, e.g. 3.0.
            refdes: The component reference designator an inline op edits, e.g. "U1".
            remove: With op "pad", suppress the selected catalog pad or footprint hole.
            reorder: With op "order", allow another order on a board that already has one.
            report: With op "import_epro", return the dry-run intake census instead of copying.
            restore_hole: With op "pad", positive catalog hole index to un-suppress, e.g. 1.
            revert: With op "pad", drop one pad or hole override, or the whole override map without pad.
            ring_dia_mm: With op "corner_nuts", copper ring diameter in mm, e.g. 4.0.
            role: With op "pad" add, the pad role such as "electrode" or "tape_land", e.g. "electrode".
            roles: Batch role definitions or assignments for measures and placement, e.g. {"sensitive":["U1"]}.
            room_id: With op "move", integer feature id of the room to assign; null unassigns, e.g. 3.
            rot: Rotation clockwise from north in degrees, or a unit string, e.g. 90.
            rot_deg: Alias of rot, rotation clockwise from north in degrees, e.g. 90.
            route: With op "place" and placer "topo", also run the in-job routing stage.
            rules: With op "class_rules", the rule object for the named net class, e.g. {"clearance_mm":
                    0.3}.
            run: Workspace run as manifest.json and trace.json text keyed by filename, e.g. {"manifest.json":"{}","trace.json":"{}"}.
            run_job: The job ref id a workspace trace belongs to; omit it to bind the board itself, e.g. 421.
            seed: With op "place", deterministic annealing seed, e.g. 0.
            shape: With op "pad" add, pad shape such as "rect", "circle" or "polygon", e.g. "rect".
            shipping_address: Order op shipping-address fields for JLCPCB, e.g. {"firstName":"Ada","country":"DE"}.
            shipping_method: With op "order", the shipping method name or code to quote, e.g. "DHL".
            side: Board side "top"/"bottom" for moves, or the integer topology side for pin_side, e.g. "bottom".
            slot: With op "pad" add, slot geometry as its numeric fields, e.g. [0, 0, 1, 0.5].
            smt_stencil: With op "order", JLCPCB stencil options as an object, e.g. {"type": "frame"}.
            snap: With op "place", snap movable parts to their placement grid after annealing.
            source: With op "import_epro", the export source spelling "export:<board slug>", e.g. "export:sensor-node".
            tax_or_vat: With op "order", the customer tax or VAT identifier, e.g. "DE123456789".
            thickness_mm: With op "order", board thickness in mm, e.g. 1.6.
            to: With op "pin_rename", the new pin or net name for the selected pin, e.g. "GND".
            trace: A workspace run's parsed trace document for frame provenance, e.g. {"version": 1, "frames": []}.
            value: With op "part", replacement component value, e.g. "10k".
            w: With op "pad", absolute pad width in mm, e.g. 0.6.
            x: Board or footprint-local x coordinate in mm, e.g. 10.0.
            y: Board or footprint-local y coordinate in mm, e.g. 5.0.
            meta: Generic ref metadata accepted but not read for board data; use args_meta, e.g. {"note":"reviewed"}.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The creation or extension summary and board table of contents, or the
            operation result. Placement returns a job ref id immediately.

        Example:
            create {"path": "pcb/put", "id": "sensor-node", "components": [{"refdes": "U1", "label": "ESP32-C3", "pins": [{"name": "SCL"}]}], "nets": [{"name": "I2C_SCL", "class": "i2c", "current": 0.001}], "connections": [{"net": "I2C_SCL", "refdes": "U1", "pin": "SCL"}]}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        reason: str | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-retire a board design and its design-owned rows.

        Args:
            id: The board design slug or numeric ref id, e.g. "sensor-node".
            reason: Why the design is retired, kept in the audit record, e.g. "superseded by sensor-node-b".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation with the design slug and how many instances were retired.

        Example:
            destroy {"path": "pcb/delete", "id": "sensor-node"}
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
        """Add or remove tags on a board design.

        Args:
            id: One board design: slug or numeric ref id; a list is refused, e.g. "sensor-node".
            add: Tags to add, each plain or AXIS:value, e.g. ["SPACE:design"].
            remove: Tags to remove, e.g. ["STATUS:draft"].

        Returns:
            How many tags were added and removed.

        Example:
            create {"path": "pcb/tag", "id": "sensor-node", "add": ["SPACE:design"]}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["add", "remove"] | None = None,
        target: str | None = None,
        rel: str | None = None,
    ) -> str:
        """Link a board design to another ref, or remove that link.

        Args:
            id: The board design slug or numeric ref id, e.g. "sensor-node".
            mode: "add" makes the link (the default); "remove" takes it away.
            target: What to link to, as a handle or kind:id, e.g. "quest:qu7".
            rel: The link relation, e.g. "serves".

        Returns:
            How many links were added and removed.

        Example:
            create {"path": "pcb/link", "id": "sensor-node", "target": "quest:qu7", "rel": "serves"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
