"""precis.handlers.component.ComponentHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "component"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Component(Plugin):
    """Procurable engineering parts: entities, sourced specs, series, stock and assemblies."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: Literal[
            "table",
            "specs",
            "categories",
            "tree",
            "bom",
            "series",
            "stock",
            "supplier-categories",
            "stored",
            "supplier-live",
        ]
        | None = None,
        q: str | None = None,
        spec: str | None = None,
        category_id: int | None = None,
        parameters: dict[str, list[str]] | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one component, a registry, its assembly, stock or supplier category tree.

        With no `id` and no registry `view`, this lists components. The stock and supplier views need supplier credentials.

        Args:
            id: The component slug; for view "series" a series id, and for view "supplier-categories" a numeric supplier category; omit it to list components, e.g. "m6-a2-bolt".
            view: "table" the values table, "specs" the spec registry (the component's category when id is given), "categories" the category registry, "tree" the assembly tree, "bom" the flattened BOM with cost and mass rollup, "series" the standards series (one series' sizes with id), "stock" the availability tier plus a live supplier quote, "supplier-categories" live Digi-Key categories, "stored" the page without live supplier lines, "supplier-live" only those lines, e.g. "bom".
            q: With view "series", ranks series and sizes; with view "supplier-categories", narrows category or value names, e.g. "M6x30 socket cap".
            spec: With view "bom", the spec whose cross-leaf consistency is summarised, e.g. "coating".
            category_id: With view "stock", the positive supplier category id for parametric filtering, e.g. 572.
            parameters: With view "stock" and category_id, supplier parameter ids to nonempty value-id lists, e.g. {"204": ["309565"]}.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the component graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            The component page grouped by spec, the selected registry or assembly table,
            or live supplier information.

        Example:
            get {"path": "component/get", "id": "m6-a2-bolt", "view": "bom"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        spec: str | None = None,
        category: str | None = None,
        min: int | float | None = None,
        max: int | float | None = None,
        maturity: str | None = None,
        page_size: int | None = None,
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
        """Find components by words, or by an inclusive canonical-unit spec range.

        A range search needs `spec`; banded values match when their interval overlaps the bounds.

        Args:
            q: Required without spec: matches component name, manufacturer part number, manufacturer and category, e.g. "M6".
            spec: The registered spec id whose values are filtered, e.g. "max_working_pressure".
            category: With spec, only components of this category; ignored without spec, e.g. "hose".
            min: With spec (numeric specs only), inclusive lower bound in the spec's canonical unit, e.g. 20.
            max: With spec (numeric specs only), inclusive upper bound in the spec's canonical unit, e.g. 0.5.
            maturity: With spec, only values of this maturity: "commercial", "lab" or "speculative", e.g. "commercial".
            page_size: How many results at most on one page, up to 100, e.g. 20.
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
            Matching component rows; a spec search also carries the matching value and its source.

        Example:
            search {"q": "M6 socket cap", "t": "component"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: str | None = None,
        spec: str | None = None,
        value: Any = None,
        unit: str | None = None,
        conditions: dict[str, Any] | None = None,
        maturity: str | None = None,
        method: str | None = None,
        source: str | None = None,
        chunk: str | None = None,
        as_of: str | None = None,
        value_type: str | None = None,
        allowed_values: list[Any] | None = None,
        value_low: float | None = None,
        value_high: float | None = None,
        title: str | None = None,
        category: str | None = None,
        uom: str | None = None,
        made_of: str | None = None,
        contains: str | None = None,
        qty: int | None = None,
        ref_designator: str | None = None,
        meta: dict[str, Any] | None = None,
        series: str | None = None,
        size: str | None = None,
        supplier_part_number: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create or update a component, append a sourced spec value, mint a series size, or link a supplier.

        Omit `spec`, `series` and `size` for an entity write; `spec` makes it a value write on an existing component.

        Args:
            id: The component slug to create or update; optional for a series mint, whose slug is derived, e.g. "m6-a2-bolt".
            mode: "supplier-link" records a supplier identity for an existing component (source digikey, farnell or mouser; no spec, series or size); omit it otherwise, e.g. "supplier-link".
            spec: The registered spec id whose value is appended, e.g. "thread_pitch".
            value: The measured or stated value in the spec's canonical representation; an unknown spec is minted as proposed from it, e.g. 1.0.
            unit: The spec's canonical unit exactly; omit it for a dimensionless, boolean, text or categorical spec, e.g. "mm".
            conditions: Distinguishing sample conditions for this value as an object, e.g. {"qty_break": 100}.
            maturity: Maturity of this measurement: "commercial", "lab" (the default) or "speculative", e.g. "lab".
            method: How the value was obtained: "measured", "datasheet", "estimated" or "standard", e.g. "datasheet".
            source: Where a value came from: a paper or datasheet ref, or a bare http(s) URL; with mode "supplier-link" instead "digikey", "farnell" or "mouser", e.g. "datasheet:acme-scs-catalog".
            chunk: The exact source chunk; needs a ref source (not a URL) and must belong to it, e.g. "acme-scs-catalog~4".
            as_of: Measurement date as YYYY-MM-DD, important for time-varying costs, e.g. "2026-07-01".
            value_type: Explicit type for a new spec: "quantity", "ratio", "boolean", "text" or "categorical", e.g. "categorical".
            allowed_values: Closed value set for a new categorical spec; only with value_type "categorical", e.g. ["black", "silver"].
            value_low: Lower end of the uncertainty band around value, e.g. 20.
            value_high: Upper end of the uncertainty band around value, e.g. 30.
            title: Display title for an entity write or series mint, e.g. "M6x20 A2 socket cap".
            category: Category registry id for an entity write; required on creation and minted as proposed if unknown, e.g. "fastener".
            uom: Unit in which the component itself is counted or sold, e.g. "each".
            made_of: Material ref the existing component is made of, e.g. "material:6061-t6".
            contains: Child component ref for an assembly edge from the existing component id; a cycle is refused, e.g. "component:m6-bolt".
            qty: Quantity on the contains edge; 0 removes it, omission keeps an existing quantity (1 on a new edge), e.g. 4.
            ref_designator: Optional designator stored on the contains edge, e.g. "J3".
            meta: Entity metadata such as mpn, manufacturer or aliases; shallow-merged on update, e.g. {"mpn": "SCS-M6-20-A2"}.
            series: Standards series id to mint from; size selects the row, e.g. "iso-4762".
            size: Series size designation, including length where the family has one, e.g. "M6x30".
            supplier_part_number: With mode "supplier-link", the confirmed supplier SKU; required unless the component records an MPN, e.g. "296-11613-ND".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            An acknowledgement naming the component, the values written or skipped,
            composition edges changed, or the supplier link and datasheet queue state.

        Example:
            create {"path": "component/put", "id": "m6-a2-bolt", "title": "M6x20 A2 socket cap", "category": "fastener"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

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
        """Add or remove a graph link from a component, commonly to its catalog part.

        `made-of` and `contains` are written through put because they carry component semantics.

        Args:
            id: The component slug, e.g. "m6-a2-bolt".
            mode: Whether the link is added or removed.
            target: The ref to link to, as a handle or kind:id, e.g. "part:C25804".
            rel: The link relation slug; "realized-by" names the catalog part that builds this component, e.g. "realized-by".

        Returns:
            An acknowledgement of links added or removed, plus any link proposals.

        Example:
            create {"path": "component/link", "id": "m6-a2-bolt", "target": "part:C25804", "rel": "realized-by"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
