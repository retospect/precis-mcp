"""precis.handlers.material.MaterialHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "material"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Material(Plugin):
    """Engineering materials and sourced property measurements in canonical units."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: Literal["table", "properties"] | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one material's property page or table, list materials, or read the property registry.

        Omit `id` and `view` to list materials; omit only `view` for the grouped handbook page.
        View "table" needs an id; "properties" ignores it.

        Args:
            id: The material slug, e.g. "6061-t6".
            view: "table" is one row per sourced value; "properties" is the registry of property ids with canonical unit.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the material graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            The material page or tidy value table with sources, or registry rows naming
            canonical unit, dimension, value type and core/proposed status.

        Example:
            get {"path": "material/get", "id": "6061-t6"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        property: str | None = None,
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
        """Find materials by words, or by an inclusive canonical-unit property range.

        With `property`, this is a range search and `q` is ignored; without it, `q` is required. Banded values
        match when their interval overlaps the bounds.

        Args:
            q: Matches material name, aliases and material class, e.g. "aluminum".
            property: A registered property id; returns the matching values, e.g. "thermal_conductivity".
            min: With property, inclusive lower bound in its canonical unit; numeric properties only, e.g. 100.
            max: With property, inclusive upper bound in its canonical unit; numeric properties only, e.g. 0.05.
            maturity: With property, only values of this maturity: "commercial", "lab" or "speculative", e.g. "commercial".
            page_size: How many results at most, default 20, e.g. 50.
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
            Matching material rows; a property search also carries the matching value and its source.

        Example:
            search {"t": "material", "property": "thermal_conductivity", "max": 0.05}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        property: str | None = None,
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
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create or update a material entity, or append one sourced property value.

        `property` selects a value write; without it the call writes only the entity. A value write needs
        the material to exist already, and `unit` must be the property's canonical unit (omit it for a
        dimensionless one).

        Args:
            id: The material slug; required, e.g. "6061-t6".
            property: The property id whose value is appended; an unknown id mints a new proposed property, e.g. "density".
            value: The value in the property's canonical unit; required for a value write unless value_low and value_high are both given, e.g. 2700.
            unit: The property's canonical unit, matched exactly, e.g. "kg/m3".
            conditions: Sample conditions distinguishing this measurement as an object, e.g. {"temper": "T6", "temperature": 298}.
            maturity: Maturity of this value: "commercial", "lab" or "speculative"; default "lab", e.g. "commercial".
            method: How the value was obtained: "measured", "datasheet", "dft" or "estimated", e.g. "datasheet".
            source: A paper or datasheet ref, or an http(s) URL, backing the value, e.g. "paper:matweb-alu-2020".
            chunk: The exact chunk of the source; needs a ref source, and a chunk handle must belong to it, e.g. "matweb-alu-2020~12".
            as_of: Measurement date as YYYY-MM-DD, e.g. "2026-07-01".
            value_type: Type for a new property: "quantity", "ratio", "boolean", "text" or "categorical"; a conflict with a registered property is refused, e.g. "categorical".
            allowed_values: Closed value set for a new categorical property; only with value_type "categorical", e.g. ["red", "green", "blue"].
            value_low: Lower end of the band around value; with value_high instead of value, the midpoint is stored; numeric properties only, e.g. 270.
            value_high: Upper end of the band around value; numeric properties only, e.g. 290.
            title: Display title for an entity write; default is the current title or the slug, e.g. "Aluminum 6061-T6".
            meta: Entity metadata such as material_class, aliases (a list) and composition; shallow-merged on update, e.g. {"material_class": "metal", "aliases": ["AA6061-T6"]}.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            An acknowledgement naming the material and the entity update or value written,
            including a proposed-property mint when `property` was unknown.

        Example:
            create {"path": "material/put", "id": "6061-t6", "title": "Aluminum 6061-T6", "meta": {"material_class": "metal"}}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))
