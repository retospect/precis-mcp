"""RxnHandler — the sourced reaction-fact store (``rxn`` kind).

Design-of-record: `me694355`.

The point of this kind is one property, inherited from ``material``: **many
rows per (reaction, property) is the feature.** Twelve reported yields for one
transformation across twelve papers IS the answer; nothing here collapses them
into an average, and the read shows the spread with each value's citation.

Two writes share one ``put``, discriminated by whether ``property=`` is
present:

* ``put(kind='rxn', id=<slug>, rxn_smiles='A.B>>C', reaction_class='RXNO:...')``
  — upsert the reaction **entity**. The reaction SMILES is canonicalised and
  both identity keys are derived (:mod:`precis.handlers._rxn_ids`).
* ``put(kind='rxn', id=<slug>, property='yield', value=83, unit='%',
  conditions={...}, source='paper:<slug>', chunk='pc123', method='measured')``
  — append a sourced **value** row. The entity must already exist.

``get`` renders the reaction page grouped by property (every reported value
with its conditions and citation), ``view='properties'`` the registry.
``search(property=..., min=, max=, reaction_class=)`` is the precedent read
this kind exists for: *"what yields do amide couplings actually give?"*

``view='energetics'`` computes thermochemistry (:mod:`precis.thermo`) from
``q=`` or kept ``meta.energetics`` inputs. Kept equation sets are rxn refs,
not catpath pathway runs: no SMILES identity or measured property is invented.
Their archival text snapshot preserves the write-time result; reads recompute
from pinned fits so the snapshot cannot silently become the current view.
Entity writes check merged metadata, including metadata-only updates: kept
equations cannot acquire SMILES or derived transformation identity fields.
NOT in this slice: scoring, route integration, bulk import. See the ship order
in the design doc.

Duplication note: the registry/value machinery is deliberately the ``material``
shape. Factoring the three copies (material, component, rxn) onto a shared core
is tracked in `me690495` — doing it
here would mean editing two shipped kinds to land a third.

See ``precis-rxn-help``.
"""

from __future__ import annotations

from typing import Any, ClassVar

from precis.dispatch import Hub, InitError
from precis.errors import BadInput, NotFound
from precis.format import render_agent_table
from precis.handlers._rxn_classify import (
    CLASSIFIER_VERSION,
    ClassifierUnavailable,
    class_name,
    classify,
)
from precis.handlers._rxn_energetics import render_energetics
from precis.handlers._rxn_ids import (
    RxnParseError,
    parse_reaction_smiles,
    rdkit_available,
)
from precis.mcpd.verbcall import render_verb
from precis.protocol import Handler, KindSpec
from precis.response import Response
from precis.utils import handle_registry
from precis.utils.link_tag_ops import (
    guard_add_link,
    guard_and_route_contradicts_disputes,
    reaudit_route_edge,
    require_link_target,
    validate_link_mode,
    validate_relation,
)
from precis.utils.link_target import (
    canonical_python_target,
    check_python_alias,
    mint_lazy_link_target,
    parse_link_target,
)
from precis.utils.match_all import fold_match_all_q
from precis.utils.slug_ref import resolve_live_slug_ref

_MATURITIES: tuple[str, ...] = ("commercial", "lab", "speculative")

#: ``measures.method`` of a reaction value — HOW the value was obtained. Wider than material's
#: vocabulary because a reaction store ingests bulk-extracted data: the whole
#: point of the axis is that a hand-curated measured yield must be
#: distinguishable from one text-mined out of a patent or predicted by a model.
_METHODS: tuple[str, ...] = (
    "measured",
    "patent-extracted",
    "literature-reported",
    "predicted",
    "estimated",
    "computed",
)

#: Kinds that may ground a value row. ``patent`` is included where material
#: omits it — patents are where the reaction literature actually lives.
_SOURCE_KINDS: tuple[str, ...] = ("paper", "patent", "datasheet")

_VIEWS: tuple[str, ...] = ("table", "properties", "energetics", "classify")
_VALUE_TYPES: tuple[str, ...] = ("quantity", "ratio", "categorical", "boolean", "text")
_SMILES_IDENTITY_KEYS = (
    "rxn_smiles_raw",
    "rxn_smiles",
    "uid_transform",
    "uid_strict",
    "desired_product",
)
_KEPT_INPUT_KEYS = frozenset({"q", "T", "n_electrons"})


def _kept_inputs(ref: Any) -> dict[str, Any] | None:
    """The kept ``meta.energetics`` inputs, or None when the ref keeps none.

    Public put validates these, but a row authored outside it can carry a
    malformed dict; refuse it with BadInput rather than a KeyError/TypeError.
    """
    inputs = (ref.meta or {}).get("energetics")
    if inputs is None:
        return None
    if (
        not isinstance(inputs, dict)
        or set(inputs) - _KEPT_INPUT_KEYS
        or not isinstance(inputs.get("q"), str)
        or not inputs["q"].strip()
    ):
        raise BadInput(
            f"rxn {ref.slug or ref.id!r} has malformed kept equation inputs; "
            "re-keep them or supply q=",
            next=(
                f"{render_verb('put', 'rxn', id=(ref.slug or ref.id), meta={'energetics': {'q': '<equations>', 'T': 298.15}})}"
            ),
        )
    return inputs


def _display_value(v: dict[str, Any]) -> str:
    if v.get("value_num") is not None:
        base = f"{v['value_num']:g}"
        low, high = v.get("value_low"), v.get("value_high")
        if low is not None and high is not None:
            return f"{base} ({low:g}–{high:g})"
        return base
    if v.get("value_bool") is not None:
        return str(v["value_bool"])
    if v.get("value_text") is not None:
        return str(v["value_text"])
    return "—"


def fmt_smiles(smiles: Any) -> str:
    """Wrap a SMILES in a code span before it reaches a markdown renderer.

    Not cosmetic. A stereocentre followed by a branch — ``C[C@H](N)C(=O)O``,
    i.e. alanine, and a large share of drug-like molecules — matches GFM's
    inline-link grammar ``[text](target)`` and renders as a **link** with text
    ``C@H`` pointing at ``N``. The SMILES silently disappears from the output.
    (The same grammar collision reddened this repo's own doc-link test on a
    pentavalent-nitrogen example.) ``*`` and ``_`` in other SMILES would
    likewise be read as emphasis.

    A code span neutralises all of it, and is safe unconditionally: SMILES
    have no backtick in their grammar, so there is nothing to escape.

    Only for **display**. Never wrap on the way into the store or into rdkit —
    what we persist stays the bare canonical string.
    """
    s = str(smiles).strip()
    return f"`{s}`" if s else "—"


def fmt_class(meta: dict[str, Any]) -> str:
    """``class:`` line — id, name, and who assigned it (caller, or the
    classifier with its confidence and any equally-fitting alternatives)."""
    cid = meta.get("reaction_class") or ""
    name = meta.get("class_name") or class_name(cid)
    line = f"class: {cid}" + (f" {name}" if name else "")
    source = meta.get("class_source")
    conf = meta.get("class_confidence")
    if source and source != "caller" and conf is not None:
        line += f" (confidence {float(conf):.1f}, {source})"
        alts = meta.get("class_alternatives") or []
        if alts:
            line += "; also fits: " + ", ".join(
                f"{a} {class_name(a)}".strip() for a in alts
            )
    elif source == "caller":
        line += " (given by caller)"
    return line


def _fmt_conditions(conditions: Any) -> str:
    """``k=`v``` pairs, values in code spans.

    Values are source-supplied and routinely chemistry: the ligand notation
    ``Pd[P(t-Bu)3](OAc)2`` matches markdown's inline-link grammar exactly as a
    SMILES stereocentre does, and would render as a link, dropping the catalyst
    from the page. Keys are ours (plain identifiers) and stay bare.
    """
    if not isinstance(conditions, dict) or not conditions:
        return ""
    return ", ".join(f"{k}=`{v}`" for k, v in sorted(conditions.items()))


class RxnHandler(Handler):
    #: SMILES / structured reaction data: the agent-write secret gate (dispatch) skips this kind.
    stores_opaque_text: ClassVar[bool] = True
    spec: ClassVar[KindSpec] = KindSpec(
        kind="rxn",
        title="Reaction",
        description=(
            "A sourced reaction-fact store — a transformation (reaction "
            "SMILES) plus per-property sourced values. "
            'create {"path": "rxn/put", "id": "<slug>", "rxn_smiles": "A.B>>C", '
            '"reaction_class": "RXNO:0000024"} upserts the entity (canonicalises '
            "the SMILES, derives both identity keys); "
            'create {"path": "rxn/put", "id": "<slug>", "property": "yield", '
            '"value": 83, "unit": "%", "conditions": {"<key>": "<value>"}, '
            '"method": "measured", "source": "paper:<slug>", "chunk": "pc123"} '
            "appends a sourced value. "
            "MANY rows per (reaction, property) is intended — the spread "
            "across sources IS the answer, never an average. "
            'get {"path": "rxn/get", "id": "<slug>"} '
            "is the reaction page grouped by property; view='properties' "
            "lists the registry; "
            'get {"path": "rxn/get", "view": "energetics", '
            '"q": "NO + 5/2 H2 -> NH3 + H2O", "T": 298.15, "n_electrons": 5} '
            "returns tabulated reaction dH/dG/E0. "
            'create {"path": "rxn/put", "id": "<slug>", '
            '"meta": {"energetics": {"q": "<equations>", "T": 298.15}}} keeps '
            "validated inputs and an archival ledger; "
            'get {"path": "rxn/get", "id": "<id>"} recomputes '
            "the derived view. "
            'search {"t": "rxn", "property": "<property>", "min": "<min>", '
            '"max": "<max>", "reaction_class": "<reaction_class>"} '
            "is the precedent read; plain q= matches "
            "title/SMILES/class. See precis-rxn-help."
        ),
        supports_get=True,
        supports_put=True,
        supports_search=True,
        supports_link=True,
        is_numeric=False,
        id_required=False,
        placement="artifact",
        corpus_role="none",
        views=_VIEWS,
    )

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError("rxn: store required")
        self.store = hub.store
        self.hub = hub

    # ── put ──────────────────────────────────────────────────────────

    def put(
        self,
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
        **_kw: Any,
    ) -> Response:
        if link is None and rel is not None:
            raise BadInput(
                "rel= needs link= on put",
                next='create {"path": "rxn/put", "id": "<slug>", "link": "pa<id>", "rel": "cites"}',
            )
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "rxn/put"} requires id=<slug>',
                next=(
                    'create {"path": "rxn/put", "id": "fischer-etoac", "title": "Fischer esterification -> ethyl acetate", "rxn_smiles": "CC(=O)O.OCC>>CC(=O)OCC.O"}'
                ),
            )
        slug = str(id).strip()
        if property is not None:
            resp = self._put_value(
                slug,
                property=str(property).strip(),
                value=value,
                unit=unit,
                conditions=conditions,
                maturity=maturity,
                method=method,
                source_licence=source_licence,
                source=source,
                chunk=chunk,
                as_of=as_of,
                value_type=value_type,
                allowed_values=allowed_values,
                value_low=value_low,
                value_high=value_high,
            )
        else:
            resp = self._put_entity(
                slug,
                title=title,
                rxn_smiles=rxn_smiles,
                reaction_class=reaction_class,
                meta=meta,
            )
        if link is not None:
            linked = self.link(id=slug, target=link, mode="add", rel=rel)
            resp = Response(body=resp.body + f"\nAlso {linked.body}")
        return resp

    def _put_entity(
        self,
        slug: str,
        *,
        title: str | None,
        rxn_smiles: str | None,
        reaction_class: str | None,
        meta: dict[str, Any] | None,
    ) -> Response:
        if meta is not None and not isinstance(meta, dict):
            raise BadInput(
                'create {"path": "rxn/put"} meta= must be a dict',
                next='create {"path": "rxn/put", "id": "<id>", "meta": {"notes": "..."}}',
            )
        existing = self.store.get_ref(kind="rxn", id=slug)
        patch: dict[str, Any] = dict(meta or {})
        if reaction_class is not None:
            cid = str(reaction_class).strip()
            patch["reaction_class"] = cid
            patch["class_name"] = class_name(cid)
            patch["class_source"] = "caller"
            patch["class_confidence"] = None
            patch["class_alternatives"] = []
        existing_meta = (existing.meta or {}) if existing is not None else {}
        effective = {**existing_meta, **patch}
        if "energetics" in effective and (
            rxn_smiles is not None
            or any(key in effective for key in _SMILES_IDENTITY_KEYS)
        ):
            raise BadInput(
                "keep an equation set separately from a SMILES reaction",
                next='create {"path": "rxn/put", "id": "<slug>", "meta": {"energetics": {"q": "<q>"}}} '
                'for the equation set, or create {"path": "rxn/put", "id": "<slug>", "rxn_smiles": "..."}'
                " for the reaction — not both",
            )
        if meta is not None and "energetics" in meta:
            inputs = meta["energetics"]
            if not isinstance(inputs, dict) or set(inputs) - {"q", "T", "n_electrons"}:
                raise BadInput(
                    "meta.energetics accepts only q, T and n_electrons",
                    next='create {"path": "rxn/put", "id": "<slug>", "meta": {"energetics": {"q": "<equations>", "T": 298.15, "n_electrons": 5}}}',
                )
            if not isinstance(inputs.get("q"), str):
                raise BadInput(
                    "meta.energetics needs q='<equation set>'",
                    next='create {"path": "rxn/put", "id": "<slug>", "meta": {"energetics": {"q": "NO + 5/2 H2 -> NH3 + H2O", "T": 298.15}}}',
                )
            result = render_energetics(**inputs)
            temperature = inputs.get("T")
            normalized = {
                "q": inputs["q"].strip(),
                "T": float(temperature if temperature is not None else 298.15),
                "n_electrons": (
                    float(inputs["n_electrons"])
                    if inputs.get("n_electrons") is not None
                    else None
                ),
            }
            ref, created = self.store.rxn_entity_upsert(
                slug=slug,
                title=title or (existing.title if existing is not None else slug),
                meta_patch={
                    **patch,
                    "energetics": normalized,
                    "energetics_snapshot": result.body,
                },
            )
            return Response(
                body=f"{'created' if created else 'updated'} rxn {slug}\n"
                f"kept equation inputs and archival NASA-7 ledger; reader: /refs/rxn/{ref.id}",
                ref_id=ref.id,
                reused=not created,
            )
        if existing is None and rxn_smiles is None:
            raise BadInput(
                f"creating rxn {slug!r} requires rxn_smiles=",
                next=(
                    f"{render_verb('put', 'rxn', id=slug, rxn_smiles='CC(=O)O.OCC>>CC(=O)OCC.O')}"
                ),
            )

        notes: list[str] = []
        if patch.get("class_source") == "caller" and not patch.get("class_name"):
            notes.append(
                f"note: reaction_class {patch['reaction_class']!r} is not an "
                "RXNO/MOP id in the vendored ontology; stored as given"
            )

        if rxn_smiles is not None:
            raw = str(rxn_smiles).strip()
            patch["rxn_smiles_raw"] = raw
            if rdkit_available():
                try:
                    ident = parse_reaction_smiles(raw)
                except RxnParseError as exc:
                    raise BadInput(
                        f"rxn_smiles is not a usable reaction SMILES: {exc}",
                        next=(
                            "expected 'reactants>>products' or "
                            "'reactants>agents>products', each a '.'-joined "
                            "list of parseable SMILES"
                        ),
                    ) from exc
                patch["rxn_smiles"] = ident.canonical_smiles
                patch["uid_strict"] = ident.uid_strict
                patch["uid_transform"] = ident.uid_transform
                patch["desired_product"] = ident.desired_product
                notes.extend(self._auto_classify(raw, existing_meta, patch))
                # Surface a same-chemistry sibling rather than silently
                # creating a duplicate: the transform key is what converges
                # sources that record byproducts differently.
                for ref_id, other_slug, other_title, _m in self.store.rxn_find_by_uid(
                    ident.uid_transform, axis="transform"
                ):
                    if other_slug != slug:
                        notes.append(
                            f"note: same transformation already recorded as "
                            f"{other_slug or ref_id} ({other_title}) — "
                            f"consider adding values there instead"
                        )
            else:
                # Degrade honestly: store the string, do not invent a key.
                notes.append(
                    "note: rdkit ([chem] extra) not installed — SMILES stored "
                    "verbatim, identity keys NOT derived; precedent lookup by "
                    "transformation will not find this row"
                )

        ttl = (title or (existing.title if existing is not None else slug)).strip()
        ref, created = self.store.rxn_entity_upsert(
            slug=slug, title=ttl or slug, meta_patch=patch
        )
        rmeta = ref.meta or {}
        lines = [f"{'created' if created else 'updated'} rxn {slug} ({ref.title})"]
        if rmeta.get("rxn_smiles"):
            lines.append(f"smiles: {fmt_smiles(rmeta['rxn_smiles'])}")
        if rmeta.get("reaction_class"):
            lines.append(fmt_class(rmeta))
        if rmeta.get("uid_transform"):
            lines.append(
                f"uid: transform={rmeta['uid_transform']} "
                f"strict={rmeta.get('uid_strict', '?')}"
            )
        lines.extend(notes)
        return Response(body="\n".join(lines))

    @staticmethod
    def _auto_classify(
        rxn_smiles: str, existing_meta: dict[str, Any], patch: dict[str, Any]
    ) -> list[str]:
        """Fill ``reaction_class`` from the template classifier.

        A caller-supplied class (this write or an earlier one) is never
        overwritten. A new SMILES drops an earlier *classifier* label even
        when the new reaction is unclassified, so a stale label cannot
        outlive the reaction it described."""
        if patch.get("class_source") == "caller" or (
            "reaction_class" not in patch
            and existing_meta.get("reaction_class")
            and existing_meta.get("class_source") != CLASSIFIER_VERSION
        ):
            return []
        try:
            result = classify(rxn_smiles)
        except ClassifierUnavailable:
            return ["note: reaction not classified (rdkit absent)"]
        except ValueError as exc:
            return [f"note: reaction not classified ({exc})"]
        if result.best is None:
            if existing_meta.get("class_source") == CLASSIFIER_VERSION:
                patch.update(
                    reaction_class=None,
                    class_name=None,
                    class_confidence=None,
                    class_source=None,
                    class_alternatives=[],
                )
            return [
                "note: unclassified — no template reproduced the product; "
                "pass reaction_class='RXNO:…' if you know it"
            ]
        patch.update(result.to_meta())
        return []

    def _put_value(
        self,
        slug: str,
        *,
        property: str,
        value: Any,
        unit: str | None,
        conditions: dict[str, Any] | None,
        maturity: str | None,
        method: str | None,
        source_licence: str | None,
        source: str | None,
        chunk: str | None,
        as_of: str | None,
        value_type: str | None,
        allowed_values: list[Any] | None,
        value_low: float | None,
        value_high: float | None,
    ) -> Response:
        if not property:
            raise BadInput(
                'create {"path": "rxn/put"} with property= needs a non-empty prop_id',
                next='get {"path": "rxn/get", "view": "properties"} to see the registry',
            )
        rxn_ref = self.store.get_ref(kind="rxn", id=slug)
        if rxn_ref is None:
            raise NotFound(
                f"rxn {slug!r} not found - create the entity first",
                next=(
                    f"{render_verb('put', 'rxn', id=slug, rxn_smiles='CC(=O)O.OCC>>CC(=O)OCC.O')}"
                ),
            )
        if conditions is not None and not isinstance(conditions, dict):
            raise BadInput(
                'create {"path": "rxn/put"} conditions= must be a dict',
                next=(
                    "conditions={'solvent': 'toluene', 'catalyst': 'H2SO4', "
                    "'yield_type': 'isolated'}"
                ),
            )
        if value_type is not None and value_type not in _VALUE_TYPES:
            raise BadInput(
                f"value_type={value_type!r} must be one of {list(_VALUE_TYPES)}",
                options=list(_VALUE_TYPES),
                next=f"{render_verb('put', 'rxn', id=slug, property=property, value='<value>', value_type='quantity')}",
            )
        if allowed_values is not None and value_type != "categorical":
            raise BadInput(
                "allowed_values= is only valid with value_type='categorical'",
                next=f"{render_verb('put', 'rxn', id=slug, property=property, value='<value>', value_type='categorical', allowed_values=['a', 'b'])}",
            )

        prop = self.store.rxn_property_get(property)
        if prop is None:
            prop = self._mint_property(
                property,
                value=value,
                unit=unit,
                value_type=value_type,
                allowed_values=allowed_values,
            )
        elif value_type is not None and value_type != prop["value_type"]:
            raise BadInput(
                f"{prop['prop_id']} is already registered as "
                f"value_type={prop['value_type']!r} - value_type={value_type!r} "
                "conflicts with the registered definition",
                next=f"drop value_type= (it is registered as "
                f'{prop["value_type"]!r}), or get {{"path": "rxn/get", "view": "properties"}} '
                "to pick a different property",
            )

        self._check_unit(prop, unit)
        value_kwargs = self._route_value(
            prop, value, value_low=value_low, value_high=value_high
        )

        if maturity is not None and maturity not in _MATURITIES:
            raise BadInput(
                f"maturity={maturity!r} must be one of {list(_MATURITIES)}",
                next=f"{render_verb('put', 'rxn', id=slug, property=property, value='<value>', maturity='lab')}",
            )
        if method is not None and method not in _METHODS:
            raise BadInput(
                f"method={method!r} must be one of {list(_METHODS)}",
                next=f"{render_verb('put', 'rxn', id=slug, property=property, value='<value>', method='measured')}",
            )

        source_ref_id, source_chunk, source_url = self._resolve_source(source, chunk)

        value_id = self.store.rxn_value_insert(
            rxn_ref_id=rxn_ref.id,
            property_id=prop["prop_id"],
            conditions=conditions,
            maturity=maturity or "lab",
            method=method,
            source_licence=source_licence,
            source_ref_id=source_ref_id,
            source_chunk=source_chunk,
            source_url=source_url,
            as_of=as_of,
            **value_kwargs,
        )
        shown = _display_value(value_kwargs)
        unit_note = f" {prop['canonical_unit']}" if prop.get("canonical_unit") else ""
        src = ""
        if source_ref_id is not None:
            src = f" (source={source!r})"
        elif source_url is not None:
            src = f" (source_url={source_url!r})"
        return Response(
            body=(
                f"recorded {slug}.{prop['prop_id']} = {shown}{unit_note} "
                f"(id={value_id}, maturity={maturity or 'lab'}"
                f"{', method=' + method if method else ''}){src}"
            )
        )

    # ── put helpers ──────────────────────────────────────────────────

    def _mint_property(
        self,
        prop_id: str,
        *,
        value: Any,
        unit: str | None,
        value_type: str | None,
        allowed_values: list[Any] | None,
    ) -> dict[str, Any]:
        """Mint a fresh ``proposed`` property for an unknown ``property=``.

        Never mints ``core`` — that tier is curated by migration only.
        """
        if value is None:
            raise NotFound(
                f"unknown property {prop_id!r}",
                next=(
                    'get {"path": "rxn/get", "view": "properties"} to see the registry, '
                    f"or mint a proposed one by writing a value: "
                    f"{render_verb('put', 'rxn', id='<slug>', property=prop_id, value='<value>', unit='<canonical unit or omit>')}"
                ),
            )
        canonical_unit = None if unit is None else (str(unit).strip() or None)
        name = prop_id.replace("_", " ").replace("-", " ").strip().title() or prop_id
        vt = value_type
        if vt is None:
            if isinstance(value, bool):
                vt = "boolean"
            elif isinstance(value, (int, float)):
                vt = "quantity"
            else:
                vt = "text"
        if vt == "categorical" and not allowed_values:
            raise BadInput(
                f"minting {prop_id!r} as categorical requires a non-empty "
                "allowed_values= list",
                next=f"{render_verb('put', 'rxn', id='<slug>', property=prop_id, value='<cat>', value_type='categorical', allowed_values=['a', 'b'])}",
            )
        if vt in ("categorical", "boolean", "text") and canonical_unit is not None:
            raise BadInput(
                f"cannot mint {prop_id!r} as {vt} with unit={unit!r} - "
                f"{vt} properties are dimensionless, drop unit=",
                next=f"{render_verb('put', 'rxn', id='<slug>', property=prop_id, value='<value>')}"
                "  # omit unit=, it is dimensionless",
            )
        dimension = (
            "categorical"
            if vt == "categorical"
            else (canonical_unit or "dimensionless")
        )
        return self.store.rxn_property_mint(
            prop_id=prop_id,
            name=name,
            canonical_unit=canonical_unit,
            dimension=dimension,
            value_type=vt,
            allowed_values=allowed_values,
            description=None,
        )

    @staticmethod
    def _check_unit(prop: dict[str, Any], unit: str | None) -> None:
        """v1 is canonical-unit-only: a non-canonical unit is rejected, naming
        the canonical one. No conversion (same contract as ``material``)."""
        canonical = prop.get("canonical_unit")
        if unit is None:
            return
        given = str(unit).strip()
        if canonical is None:
            raise BadInput(
                f"{prop['prop_id']} is dimensionless - drop unit= (got {given!r})",
                next=f"{render_verb('put', 'rxn', id='<slug>', property=prop['prop_id'], value='<value>')}"
                "  # omit unit=, it is dimensionless",
            )
        if given != canonical:
            raise BadInput(
                f"{prop['prop_id']} is stored in {canonical!r}, got {given!r} - "
                "v1 does no unit conversion",
                next=f"convert to {canonical!r} before writing",
            )

    @staticmethod
    def _route_value(
        prop: dict[str, Any],
        value: Any,
        *,
        value_low: float | None,
        value_high: float | None,
    ) -> dict[str, Any]:
        """Route ``value=`` into the right typed column for the property."""
        vt = prop["value_type"]
        prop_id = prop["prop_id"]
        if value is None:
            raise BadInput(
                f'create {{"path": "rxn/put"}} property={prop_id!r} requires value=',
                next=f"{render_verb('put', 'rxn', id='<slug>', property=prop_id, value='<value>', unit='<canonical unit or omit>')}",
            )
        if vt == "boolean":
            if not isinstance(value, bool):
                raise BadInput(
                    f"{prop_id} is boolean - value= must be true/false",
                    next=f"{render_verb('put', 'rxn', id='<slug>', property=prop_id, value='<true>')}",
                )
            return {"value_bool": value}
        if vt in ("categorical", "text"):
            text = str(value)
            allowed = prop.get("allowed_values")
            if vt == "categorical" and allowed and text not in allowed:
                raise BadInput(
                    f"{prop_id} value {text!r} is not in allowed_values={allowed!r}",
                    next=f"{render_verb('put', 'rxn', id='<slug>', property=prop_id, value=allowed[0])}"
                    f"  # one of {allowed!r}",
                )
            return {"value_text": text}
        # quantity / ratio
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            try:
                num = float(value)
            except (TypeError, ValueError) as exc:
                raise BadInput(
                    f"{prop_id} is {vt} - value= must be numeric, got {value!r}",
                    next=f"{render_verb('put', 'rxn', id='<slug>', property=prop_id, value='<number>')}",
                ) from exc
        else:
            num = float(value)
        out: dict[str, Any] = {"value_num": num}
        if (value_low is None) != (value_high is None):
            raise BadInput(
                "value_low= and value_high= must be given together (a band), "
                "or neither (a point value)",
                next=f"{render_verb('put', 'rxn', id='<slug>', property=prop_id, value='<point>')}"
                "  # or value_low=…, value_high=… together",
            )
        if value_low is not None and value_high is not None:
            if value_low > value_high:
                raise BadInput(
                    f"value_low={value_low} is above value_high={value_high}",
                    next=f"{render_verb('put', 'rxn', id='<slug>', property=prop_id, value_low='<lower>', value_high='<higher>')}",
                )
            out["value_low"] = float(value_low)
            out["value_high"] = float(value_high)
        return out

    def _resolve_source(
        self, source: str | None, chunk: str | None
    ) -> tuple[int | None, str | None, str | None]:
        """Resolve ``source=``/``chunk=`` to
        ``(source_ref_id, source_chunk, source_url)``."""
        if source is None or not str(source).strip():
            if chunk is not None:
                raise BadInput(
                    "chunk= requires source= (the ref the chunk belongs to)",
                    next=(
                        'create {"path": "rxn/put", "id": "<slug>", "property": "yield", "value": 83, "source": "paper:<slug>", "chunk": "pc123"}'
                    ),
                )
            return None, None, None
        s = str(source).strip()
        if s.lower().startswith(("http://", "https://")):
            if chunk is not None:
                raise BadInput(
                    "chunk= is only meaningful with a ref source=, not a URL",
                    next="drop chunk= for a URL source, or use source='paper:<slug>' "
                    "with chunk='pc123'",
                )
            return None, None, s
        if ":" not in s:
            raise BadInput(
                f"source={s!r} must be '<kind>:<slug>' or a URL",
                next="source='paper:<slug>'",
            )
        kind, _, ident = s.partition(":")
        kind = kind.strip()
        if kind not in _SOURCE_KINDS:
            raise BadInput(
                f"source kind {kind!r} cannot ground a reaction value - "
                f"one of {list(_SOURCE_KINDS)}",
                next="source='paper:<slug>' | 'patent:<slug>' | 'datasheet:<slug>'",
            )
        ref = self.store.get_ref(kind=kind, id=ident.strip())
        if ref is None:
            raise NotFound(
                f"source {s!r} not found",
                next=f"{render_verb('search', kind, q='…')} to find the {kind}, or "
                "drop source= for an ungrounded value",
            )
        return ref.id, (str(chunk).strip() if chunk is not None else None), None

    # ── get ──────────────────────────────────────────────────────────

    def get(
        self,
        *,
        id: str | int | None = None,
        view: str | None = None,
        q: str | None = None,
        T: float | None = None,
        n_electrons: float | None = None,
        **_kw: Any,
    ) -> Response:
        v = (view or "").strip().lower()
        if v == "energetics":
            if q is None and id is not None:
                inputs = _kept_inputs(self._read_ref(id))
                if inputs is None:
                    raise BadInput(
                        "this rxn has no kept equation inputs; supply q=",
                        next='get {"path": "rxn/get", "view": "energetics", "q": "NO + 5/2 H2 -> NH3 + H2O", "T": 298.15, "n_electrons": 5}',
                    )
                return render_energetics(
                    inputs["q"],
                    T=T if T is not None else inputs.get("T"),
                    n_electrons=(
                        n_electrons
                        if n_electrons is not None
                        else inputs.get("n_electrons")
                    ),
                )
            return render_energetics(q, T=T, n_electrons=n_electrons)
        if v in ("properties", "registry"):
            return self._render_registry()
        if v == "classify":
            return self._render_classify(id=id, q=q)
        if v and v not in ("table", "page"):
            raise BadInput(
                f"unknown rxn view {view!r}",
                next=(
                    "view='properties' (the registry) | view='energetics' "
                    "with q='<equation>' | view='classify' with q='A.B>>C' "
                    "or id= | omit for the page"
                ),
            )
        if id is None or (isinstance(id, str) and id.strip() in ("", "/")):
            return self._render_list()
        return self._render_page(self._read_ref(id))

    def _read_ref(self, id: Any) -> Any:
        """Resolve a read id: the slug first, then the numeric ref id that
        put's reply and the ``/refs/rxn/<id>`` reader print."""
        ident = str(id).strip()
        ref = self.store.get_ref(kind="rxn", id=ident)
        if ref is None and ident.isdigit():
            ref = self.store.get_ref(kind="rxn", id=int(ident))
        if ref is None:
            raise NotFound(
                f"rxn {ident!r} not found",
                next='search {"t": "rxn", "q": "…"} to find one, or get {"path": "rxn/get"} '
                "to list reactions",
            )
        return ref

    def _render_classify(self, *, id: Any, q: str | None) -> Response:
        """Run the classifier on ``q=`` (a reaction SMILES) or a stored
        rxn's SMILES. Read-only: a stored ref is not relabelled; ``put``
        with the same ``rxn_smiles`` does that."""
        stored: dict[str, Any] = {}
        if q is not None and str(q).strip():
            smiles = str(q).strip()
            head = f"# classify {fmt_smiles(smiles)}"
        elif id is not None and str(id).strip():
            ref = self._read_ref(id)
            stored = ref.meta or {}
            smiles = stored.get("rxn_smiles") or stored.get("rxn_smiles_raw") or ""
            if not smiles:
                raise BadInput(
                    f"rxn {id!r} has no reaction SMILES to classify",
                    next=f"{render_verb('put', 'rxn', id=id, rxn_smiles='A.B>>C')} to "
                    'store one, or get {"path": "rxn/get", "view": "classify", "q": "A.B>>C"}',
                )
            head = f"# classify rxn {ref.slug or ref.id} {fmt_smiles(smiles)}"
        else:
            raise BadInput(
                "view='classify' needs q='<reaction SMILES>' or id=<rxn>",
                next='get {"path": "rxn/get", "view": "classify", "q": "CC(=O)O.OCC>>CC(=O)OCC.O"}',
            )
        try:
            result = classify(smiles)
        except ClassifierUnavailable as exc:
            raise BadInput(
                str(exc),
                next="install the [chem] extra (rdkit) to classify reactions",
            ) from exc
        except ValueError as exc:
            raise BadInput(
                f"not a usable reaction SMILES: {exc}",
                next="expected 'reactants>>products' or "
                "'reactants>agents>products', each a '.'-joined list of "
                "parseable SMILES",
            ) from exc
        lines = [head, result.render()]
        if result.note and result.best is not None:
            lines.append(f"note: {result.note}")
        if stored.get("reaction_class"):
            lines.append(f"stored {fmt_class(stored)}")
        return Response(body="\n".join(lines))

    def _render_registry(self) -> Response:
        rows = self.store.rxn_properties_list()
        if not rows:
            return Response(body="no rxn properties registered")
        table = [
            {
                "property": r["prop_id"],
                "unit": r["canonical_unit"] or "—",
                "type": r["value_type"],
                "tier": r["status"],
                "description": (r["description"] or "")[:70],
            }
            for r in rows
        ]
        return Response(
            body=f"# rxn properties ({len(rows)})\n"
            + render_agent_table(
                table, schema=["property", "unit", "type", "tier", "description"]
            )
        )

    def _render_list(self) -> Response:
        refs = self.store.list_refs(kind="rxn", order_by="id_desc", limit=50)
        if not refs:
            return Response(
                body='no reactions yet\n\nNext: create {"path": "rxn/put", "id": "fischer-etoac", "rxn_smiles": "CC(=O)O.OCC>>CC(=O)OCC.O"}'
            )
        rows = []
        for r in refs:
            m = r.meta or {}
            rows.append(
                {
                    "rxn": r.slug or r.id,
                    "title": r.title,
                    "smiles": fmt_smiles(
                        m.get("rxn_smiles") or m.get("rxn_smiles_raw") or ""
                    ),
                    "class": (
                        " ".join(
                            filter(
                                None,
                                [
                                    m.get("reaction_class"),
                                    m.get("class_name")
                                    or class_name(m.get("reaction_class") or ""),
                                ],
                            )
                        )
                        or "—"
                    ),
                }
            )
        return Response(
            body=f"# {len(refs)} reaction(s)\n"
            + render_agent_table(rows, schema=["rxn", "title", "smiles", "class"])
        )

    def _render_page(self, ref: Any) -> Response:
        """The reaction page: every reported value, grouped by property, with
        its conditions and citation. **Never averaged** — the spread is the
        finding, and collapsing it would be the lie this schema prevents."""
        meta = ref.meta or {}
        head = [f"# rxn {ref.slug or ref.id} — {ref.title}"]
        kept = "energetics" in meta
        if kept:
            try:
                inputs = _kept_inputs(ref)
                assert inputs is not None
                derived = render_energetics(**inputs).body
            except BadInput as exc:
                # The sourced values below stay readable; only the ledger is refused.
                derived = f"⚠ derived ledger refused: {exc.cause}"
            head.append(
                "Derived ledger recomputed from pinned NASA-7 fits; "
                "the kept snapshot is archival. No barriers or electrode reference.\n"
                + derived
            )
        if meta.get("rxn_smiles") or meta.get("rxn_smiles_raw"):
            head.append(
                f"smiles: {fmt_smiles(meta.get('rxn_smiles') or meta['rxn_smiles_raw'])}"
            )
        if meta.get("reaction_class"):
            head.append(fmt_class(meta))
        if meta.get("uid_transform"):
            head.append(
                f"uid: transform={meta['uid_transform']} "
                f"strict={meta.get('uid_strict', '?')}"
            )
        if not kept and not meta.get("uid_transform"):
            head.append(
                "⚠ no identity keys — rdkit was unavailable at write time; "
                "this reaction will not be found by transformation lookup"
            )

        values = self.store.rxn_values_for_ref(ref.id)
        if not values:
            if kept:
                return Response(body="\n".join(head), ref_id=ref.id)
            return Response(
                body="\n".join(head)
                + f"\n\n(no values yet)\n\nNext: {render_verb('put', 'rxn', id=(ref.slug or ref.id), property='yield', value=83, unit='%', source='paper:<slug>', chunk='pc123')}"
            )

        by_prop: dict[str, list[dict[str, Any]]] = {}
        for row in values:
            by_prop.setdefault(row["property_id"], []).append(row)

        blocks: list[str] = []
        for prop_id in sorted(by_prop):
            rows = by_prop[prop_id]
            table = []
            for r in rows:
                src = "—"
                if r.get("source_ref_id") is not None:
                    src = f"{r.get('source_kind') or 'ref'}:{r['source_ref_id']}"
                    if r.get("source_chunk"):
                        src += f"~{r['source_chunk']}"
                elif r.get("source_url"):
                    src = str(r["source_url"])[:40]
                table.append(
                    {
                        "value": _display_value(r),
                        "conditions": _fmt_conditions(r.get("conditions")) or "—",
                        "maturity": r.get("maturity") or "—",
                        "method": r.get("method") or "—",
                        "source": src,
                        # Rendered, not merely stored: an agent deciding
                        # whether a number may be published has to be able to
                        # SEE the licence. Unrecorded shows '—', which the
                        # skill defines as "treat as unpublishable".
                        "licence": r.get("source_licence") or "—",
                        "as_of": str(r["as_of"]) if r.get("as_of") else "—",
                    }
                )
            n = len(rows)
            grounded = sum(
                1
                for r in rows
                if r.get("source_ref_id") is not None or r.get("source_url")
            )
            blocks.append(
                f"## {prop_id}  ({n} report{'s' if n != 1 else ''}, "
                f"sourced: {grounded} of {n})\n"
                + render_agent_table(
                    table,
                    schema=[
                        "value",
                        "conditions",
                        "maturity",
                        "method",
                        "source",
                        "licence",
                        "as_of",
                    ],
                )
            )
        return Response(body="\n".join(head) + "\n\n" + "\n\n".join(blocks))

    # ── link ─────────────────────────────────────────────────────────

    def _resolve_ref(self, id: Any) -> Any:
        """``id`` (slug, ``rx<N>`` handle, bare ref id or ``rxn:<slug>``)
        → the live rxn ref, with the same Gone/NotFound split the
        numeric-ref door gives."""
        s = str(id or "").strip()
        if s.startswith("rxn:"):
            s = s[4:]
        parsed = handle_registry.parse(s)
        if parsed is not None and parsed[0] == "rxn" and not parsed[1]:
            s = str(parsed[2])
        return resolve_live_slug_ref(
            self.store,
            kind="rxn",
            id=int(s) if s.isdigit() else s,
            next_hint='search {"t": "rxn", "q": "…"} to find one',
        )

    def link(
        self,
        *,
        id: str | int | None = None,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        **_kw: Any,
    ) -> Response:
        """The generic edge door other refs-backed kinds already expose
        (gr489578): ``link(kind='rxn', id=<slug>, target='pa<N>',
        rel='cites')`` lets a reaction cite the paper reporting it from
        its own side. Same guard chain as ``NumericRefHandler._link`` —
        relation vocabulary, lazy-target mint, constraint rows and the
        ``disputes`` write-door."""
        target = require_link_target(self.spec.kind, target)
        validate_link_mode(mode)
        ref = self._resolve_ref(id)
        target_err: Any = None
        rel_err: BadInput | None = None
        link_target = None
        relation = None
        try:
            relation = validate_relation(rel, store=self.store)
        except BadInput as exc:
            rel_err = exc
        try:
            target = canonical_python_target(
                target, hub=self.hub, store=self.store, remove=mode == "remove"
            )
            if mode == "add" and rel_err is None:
                mint_lazy_link_target(target, store=self.store, hub=self.hub)
            elif mode == "remove":
                check_python_alias(target, hub=self.hub)
            link_target = parse_link_target(
                target, store=self.store, include_retired=mode == "remove"
            )
        except (NotFound, BadInput) as exc:
            target_err = exc
        if target_err is not None and rel_err is not None:
            raise BadInput(
                "link validation failed: "
                f"(target) {target_err.cause}; (rel) {rel_err.cause}",
                options=rel_err.options,
                next=[
                    n
                    for n in (
                        target_err.next if isinstance(target_err.next, str) else None,
                        rel_err.next if isinstance(rel_err.next, str) else None,
                    )
                    if n
                ]
                or None,
            )
        if target_err is not None:
            raise target_err
        if rel_err is not None:
            raise rel_err
        assert link_target is not None and relation is not None
        sense = ref.slug or ref.id
        if mode == "add":
            guard_add_link(self.store, int(ref.id), link_target, relation)
            routed = guard_and_route_contradicts_disputes(
                self.store, int(ref.id), link_target, relation
            )
            if routed is None:
                self.store.add_link(
                    src_ref_id=int(ref.id),
                    dst_ref_id=link_target.ref_id,
                    dst_pos=link_target.pos,
                    relation=relation,
                )
                reaudit_route_edge(
                    self.store, self.hub, int(ref.id), link_target, relation
                )
            return Response(body=f"linked rxn {sense} → {target}")
        n_removed = self.store.remove_link(
            src_ref_id=int(ref.id),
            dst_ref_id=link_target.ref_id,
            dst_pos=link_target.pos,
            relation=relation if rel is not None else None,
        )
        if n_removed:
            reaudit_route_edge(
                self.store,
                self.hub,
                int(ref.id),
                link_target,
                relation if rel is not None else None,
            )
        return Response(
            body=(
                f"unlinked rxn {sense} ↛ {target} "
                f"({n_removed} edge{'s' if n_removed != 1 else ''} removed)"
            )
        )

    # ── search ───────────────────────────────────────────────────────

    def search(
        self,
        *,
        q: str | None = None,
        property: str | None = None,
        min: float | None = None,
        max: float | None = None,
        maturity: str | None = None,
        reaction_class: str | None = None,
        page_size: int = 20,
        **_kw: Any,
    ) -> Response:
        q = fold_match_all_q(q)
        if property is not None:
            return self._search_values(
                property_id=str(property).strip(),
                min_val=min,
                max_val=max,
                maturity=maturity,
                reaction_class=reaction_class,
                limit=page_size,
            )
        if q is None or not str(q).strip():
            raise BadInput(
                'search {"t": "rxn"} needs q= or property=',
                next=(
                    'search {"t": "rxn", "q": "amide coupling"} | '
                    'search {"t": "rxn", "property": "yield", "min": 80}'
                ),
            )
        hits = self.store.rxn_search_entities(str(q).strip(), limit=page_size)
        if not hits:
            return Response(body=f"no rxn matches for {q!r}")
        rows = [
            {
                "rxn": slug or ref_id,
                "title": title,
                "smiles": fmt_smiles(
                    m.get("rxn_smiles") or m.get("rxn_smiles_raw") or ""
                ),
                "class": m.get("reaction_class") or "—",
            }
            for ref_id, slug, title, m in hits
        ]
        return Response(
            body=f"# {len(rows)} rxn match(es) for {q!r}\n"
            + render_agent_table(rows, schema=["rxn", "title", "smiles", "class"])
        )

    def _search_values(
        self,
        *,
        property_id: str,
        min_val: float | None,
        max_val: float | None,
        maturity: str | None,
        reaction_class: str | None,
        limit: int,
    ) -> Response:
        prop = self.store.rxn_property_get(property_id)
        if prop is None:
            raise NotFound(
                f"unknown property {property_id!r}",
                next='get {"path": "rxn/get", "view": "properties"} to see the registry',
            )
        if maturity is not None and maturity not in _MATURITIES:
            raise BadInput(
                f"maturity={maturity!r} must be one of {list(_MATURITIES)}",
                options=list(_MATURITIES),
                next=f"{render_verb('search', 'rxn', property=property_id, maturity='lab')}",
            )
        rows = self.store.rxn_search_values(
            property_id=property_id,
            min_val=min_val,
            max_val=max_val,
            maturity=maturity,
            reaction_class=reaction_class,
            limit=limit,
        )
        if not rows:
            return Response(body=f"no {property_id} values match")
        unit = prop.get("canonical_unit") or ""
        table = [
            {
                "rxn": r.get("rxn_title") or r["rxn_ref_id"],
                "value": _display_value(r),
                "conditions": _fmt_conditions(r.get("conditions")) or "—",
                "method": r.get("method") or "—",
                "maturity": r.get("maturity") or "—",
                "licence": r.get("source_licence") or "—",
            }
            for r in rows
        ]
        head = f"# {property_id}"
        if unit:
            head += f" ({unit})"
        head += f" — {len(rows)} value(s)"
        if reaction_class:
            head += f" in class {reaction_class}"
        return Response(
            body=head
            + "\n"
            + render_agent_table(
                table,
                schema=["rxn", "value", "conditions", "method", "maturity", "licence"],
            )
            + "\n\nEvery reported value is shown — the spread is the finding, "
            "not an average."
        )
