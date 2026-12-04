"""precis.handlers.rxn.RxnHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "rxn"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Rxn(Plugin):
    """Literature reaction facts: transformations, conditions, yields, licences and thermochemistry."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: str | None = None,
        q: str | None = None,
        T: float | None = None,
        n_electrons: float | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a reaction page or registry, classify reaction SMILES, or compute equation energetics.

        Omit `id` and `view` to list reactions. Energetics needs `q`, or an `id` that kept its
        equation inputs.

        Args:
            id: The reaction slug or numeric ref id. With view "classify" and no q, classifies
                its stored SMILES; with view "energetics" and no q, uses its kept inputs, e.g. "fischer-etoac".
            view: "properties" is the property registry, "classify" classifies a reaction SMILES
                (read-only), "energetics" computes thermochemistry, "table" (or none) is the
                reaction page, e.g. "energetics".
            q: With view "classify", the reaction SMILES; with view "energetics", the equation
                or semicolon-joined pathway, e.g. "NO + 5/2 H2 -> NH3 + H2O".
            T: Temperature in kelvin for view "energetics", default 298.15; must be inside every
                species' fit range, e.g. 298.15.
            n_electrons: With view "energetics" on a single reaction, adds E° = -ΔG/nF without an
                electrode reference; refused for a pathway, e.g. 5.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood of the reaction instead of its page, e.g. "fisheye".

        Returns:
            The grouped reaction facts with sources and licences, the property registry,
            classifier outcome, or a species-by-species energetics ledger.

        Example:
            get {"path": "rxn/get", "view": "energetics", "q": "NO + 5/2 H2 -> NH3 + H2O", "T": 298.15, "n_electrons": 5}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        property: str | None = None,
        min: float | None = None,
        max: float | None = None,
        maturity: str | None = None,
        reaction_class: str | None = None,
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
        """Find reactions by words, or precedent values by property range and reaction class.

        Without `property` only `q` is used. min, max, maturity and reaction_class need `property`.

        Args:
            q: Matches reaction title, class and SMILES text, e.g. "amide coupling".
            property: The registered property whose values are listed and filtered; makes this a
                value search, e.g. "yield".
            min: Inclusive lower bound in the property's canonical unit, e.g. 70.
            max: Inclusive upper bound in the property's canonical unit, e.g. 95.
            maturity: Only values of this maturity: "commercial", "lab" or "speculative", e.g. "lab".
            reaction_class: Restrict a property search to one RXNO class, e.g. "RXNO:0000024".
            page_size: How many results at most, default 20, e.g. 20.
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
            Reaction rows with title, SMILES and class; a property search also shows value,
            conditions, source, method and licence.

        Example:
            search {"q": "amide coupling", "t": "rxn"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        rxn_smiles: str | None = None,
        reaction_class: str | None = None,
        property: str | None = None,
        value: Any = None,
        unit: str | None = None,
        conditions: dict[str, Any] | None = None,
        maturity: str | None = None,
        method: str | None = None,
        source_licence: str | None = None,
        source: str | None = None,
        chunk: str | None = None,
        as_of: str | None = None,
        value_type: str | None = None,
        allowed_values: list[Any] | None = None,
        value_low: float | None = None,
        value_high: float | None = None,
        title: str | None = None,
        meta: dict[str, Any] | None = None,
        link: str | None = None,
        rel: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create or update a reaction, append one sourced value, or keep validated equation inputs.

        Needs id. With `property` it appends a value to an existing reaction (rxn_smiles, title,
        reaction_class and meta are then ignored); without it, it writes the entity.

        Args:
            id: The reaction slug to create or update; required, e.g. "fischer-etoac".
            rxn_smiles: Reaction SMILES as reactants>>products or reactants>agents>products;
                required to create a reaction, e.g. "CC(=O)O.OCC>>CC(=O)OCC.O".
            reaction_class: Caller-supplied RXNO class id; it wins over automatic classification, e.g. "RXNO:0000140".
            property: The registered or proposed property whose value is appended, e.g. "yield".
            value: The reported value; required with property. Numeric for quantity and ratio
                properties, true/false for boolean, e.g. 83.
            unit: Must equal the property's canonical unit (no conversion); omit for a
                dimensionless property. Sets the unit of a new property, e.g. "%".
            conditions: Solvent, catalyst, temperature, scale, yield type and other measurement axes, e.g. {"solvent": "toluene", "catalyst": "H2SO4", "yield_type": "isolated"}.
            maturity: Maturity of this measurement: "commercial", "lab" or "speculative", e.g. "lab".
            method: Evidence kind: "measured", "patent-extracted", "literature-reported", "predicted", "estimated" or "computed", e.g. "measured".
            source_licence: Redistribution licence of the source value, such as CC0 or CC-BY-4.0, e.g. "CC-BY-4.0".
            source: A "paper:", "patent:" or "datasheet:" ref, or an http(s) URL, backing the
                value, e.g. "paper:my-paper".
            chunk: The exact source chunk; needs a ref source, not a URL, e.g. "pc67890".
            as_of: Measurement date as YYYY-MM-DD, e.g. "2026-07-01".
            value_type: Type for a new property: "quantity", "ratio", "boolean", "text" or
                "categorical"; must match an existing property's type, e.g. "quantity".
            allowed_values: Closed value set for a new categorical property; only with value_type
                "categorical", e.g. ["isolated", "crude"].
            value_low: Lower end of the uncertainty band around a numeric value; give with
                value_high, e.g. 80.
            value_high: Upper end of the band; give with value_low, e.g. 86.
            title: Display title for the reaction, e.g. "Fischer esterification → ethyl acetate".
            meta: Entity metadata; meta.energetics keeps validated equation inputs and must not be combined with reaction SMILES, e.g. {"energetics": {"q": "NO + H2 -> NH3 + H2O", "T": 300}}.
            link: A ref to link from this reaction in the same call, e.g. "paper:my-paper".
            rel: Relation for link, default "related-to"; needs link, e.g. "cites".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            An acknowledgement naming the reaction or measure id, classification outcome,
            duplicate-transform warning when present, and any link written.

        Example:
            create {"path": "rxn/put", "id": "fischer-etoac", "title": "Fischer esterification → ethyl acetate", "rxn_smiles": "CC(=O)O.OCC>>CC(=O)OCC.O"}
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
        """Add or remove a graph link from a reaction, such as the paper reporting it.

        Args:
            id: The reaction slug or numeric ref id, e.g. "fischer-etoac".
            mode: Add (default) or remove the link.
            target: The ref to link to, as a handle or kind:id, e.g. "paper:my-paper".
            rel: The link relation, default "related-to"; on remove, omit it to remove every
                link to the target, e.g. "cites".

        Returns:
            An acknowledgement naming the reaction, target and edge count changed.

        Example:
            create {"path": "rxn/link", "id": "fischer-etoac", "target": "paper:my-paper", "rel": "cites"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
