"""Store ops for the ``structure`` kind.

Storage splits by what is a search target (the `cad`/`pcb` pattern):

- the **design** is a slug-addressed ``refs`` row (``kind='structure'``); the
  cell (lattice 3×3, pbc, version, per-element label high-water) lives on
  ``refs.meta``;
- it keeps **one** ``card_combined`` chunk (composition + intent) so
  ``search(kind='structure', q=…)`` works on intent — one vector per design;
- the **graph** lives in the dedicated ``struct_atoms`` / ``struct_bonds``
  tables — never embedded.

v1 save is retire-all-then-insert (the `cad` model): the graph is small, so a
rewrite is cheap; version-stamped *incremental* soft-delete is a later
refinement. Bonds reference atoms by ``id`` (FK integrity), so atoms insert
first and bonds map through a ``{label: id}`` lookup.

Mixin assumes the concrete Store provides ``self.pool`` / ``self.tx`` /
``self.insert_ref`` / ``self.get_ref``.

``structure_positions_snapshot`` reads identity/version/cell/live fractions
in one SQL statement for S1. Importers can rewrite at the same caller version,
so a version bracket around separate cell/atom reads is not a snapshot.

``structure_completion_geometry_snapshot`` is the raw, lossless database seam
for later completion readers: one statement returns the current ref metadata
and independently ordered live atom/bond rows. Metadata JSON numbers decode
as ``Decimal``; floating database columns use binary send values so their exact
binary ratios survive JSON aggregation and PostgreSQL text-output settings.
"""

from __future__ import annotations

import json
import logging
import re
import struct
from contextlib import nullcontext
from decimal import Decimal
from typing import TYPE_CHECKING, Any, TypedDict, cast

import numpy as np
import psycopg
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from precis.store._measures_ops import MeasureSpec
from precis.structure.cell import Cell, as_image3
from precis.structure.importers import ExternalId, ExternalRun
from precis.structure.measures import evaluate as _evaluate_measure
from precis.structure.scene import Atom, Bond, Measure, Scene
from precis.taxonomy.nodes import (
    initial_taxon_meta,
    taxon_card_text,
    validate_taxon_meta,
)

if TYPE_CHECKING:
    from precis.structure.completion_types import CompletionSnapshot, DisplaySelector

log = logging.getLogger(__name__)


class StructurePositionsSnapshot(TypedDict):
    """One statement's live structure identity, cell and fractional positions."""

    ref_id: int
    version: Any
    lattice: Any
    fractional: list[list[float]]
    atom_ids: list[int]
    elements: list[str]
    pbc: Any
    has_lattice: bool
    generated: Any


class StructureCompletionGeometrySnapshot(TypedDict):
    """Raw current structure state, with database numerics kept exact."""

    ref_id: int
    version: Any
    meta: dict[str, Any]
    lattice: Any
    pbc: Any
    atoms: list[dict[str, Any]]
    bonds: list[dict[str, Any]]


class StructRunRow(TypedDict):
    """One ``struct_runs`` row — the fidelity-level compute history
    (``structure_runs``)."""

    id: int
    fidelity: str
    status: str
    model: str | None
    on_version: int
    converged: bool
    n_steps: int
    energy: float | None
    max_force: float | None
    max_disp: float | None
    created_at: Any
    forces: dict[str, Any] | None
    charges: dict[str, Any] | None


class StructCachedRunRow(TypedDict):
    """A run-cube cache hit (``structure_find_cached_run``): the scalar
    envelope of the newest ``succeeded`` computed run for a cache key, plus
    its relaxed geometry and per-step convergence curve."""

    id: int
    fidelity: str
    model: str | None
    converged: bool
    n_steps: int
    energy: float | None
    max_force: float | None
    max_disp: float | None
    final_geometry: dict[str, Any] | None
    structure_sha: str | None
    forces: dict[str, Any] | None
    curve: list[float]


class StructForcesRow(TypedDict):
    id: int
    fidelity: str
    forces: dict[str, Any] | None


class StructForcesPayload(TypedDict):
    """``structure_run_forces``'s return shape — a per-atom force estimate
    for one run, unpacked from that run's raw ``forces`` jsonb blob."""

    run_id: int
    fidelity: str
    vectors: list[list[float]] | None
    labels: list[str] | None
    approx: bool
    source: str | None


_LABEL_RE = re.compile(r"^a([A-Z][a-z]?)(\d+)$")
_SLUG_UNSAFE_RE = re.compile(r"[^a-z0-9]+")

#: ``refs.meta`` keys ``structure_save`` itself computes fresh every call —
#: anything else (e.g. ``barrier``/``span``/``quest_harvested_upto``/
#: ``quest_autocatpath_harvested_upto``/``params`` stamped externally via
#: ``stamp_ref_meta``) must survive an edit, not be wholesale-replaced.
_STRUCTURE_OWNED_META_KEYS = frozenset(
    {
        "lattice",
        "pbc",
        "version",
        "label_hi",
        "atom_numbers",
        "composition",
        "description",
        "last_relax",
        "site_intent",
    }
)


def _import_slug(dataset: str, config_id: str) -> str:
    """A deterministic, human-legible design slug for a first-time import.

    Cosmetic only — the *identity* a ``structure_import`` re-import collapses
    on is the ``ref_identifiers`` row (``id_kind=dataset``, ``id_value=
    config_id``), not this slug. Non-alnum runs collapse to a single ``-``.
    """
    raw = f"{dataset}-{config_id}".strip().lower()
    return _SLUG_UNSAFE_RE.sub("-", raw).strip("-") or "ext"


def _label_hi(scene: Scene) -> dict[str, int]:
    """Per-element LABEL high-water mark over live atoms, merged with the seed.

    This is label-minting bookkeeping (``Scene.next_label`` never reissues a
    label after a vacancy), keyed by the label *prefix* — which is stable
    across ``set_element`` by design. It is NOT the composition: a Pd slab
    with ``aPd19`` transmuted to Ag still reads ``{"Pd": 36}`` here. The
    live-element rollup is ``meta["composition"]`` (gr345340).
    """
    hi = dict(scene.label_hi)
    for label in scene.atoms:
        m = _LABEL_RE.match(label)
        if m:
            el, n = m.group(1), int(m.group(2))
            hi[el] = max(hi.get(el, 0), n)
    return hi


class StructureMixin:
    pool: Any
    tx: Any
    insert_ref: Any
    get_ref: Any
    chunks: Any  # ChunkStore sub-store — the shared card_combined write
    find_ref_by_identifier: Any  # IdentifiersMixin — external-id collapse
    insert_ref_identifiers: Any  # IdentifiersMixin — external-id collapse
    insert_measure: Any  # MeasuresMixin — reference-measure rows
    add_link: Any  # LinksMixin — measurand taxon's specialises edge

    def structure_save(
        self,
        *,
        slug: str,
        title: str,
        scene: Scene,
        version: int,
        card_text: str,
        description: str = "",
        relax_summary: dict[str, Any] | None = None,
        conn: Connection | None = None,
        meta_extra: dict[str, Any] | None = None,
    ) -> tuple[Any, bool]:
        """Create-or-replace a design from a Scene. Returns ``(ref, created)``.

        ``conn`` joins an outer transaction (the handler's, which records
        the design revision alongside — :func:`precis.design.history.
        record_revision`) so the new version and its record commit or roll
        back as one; without it the save is its own transaction, as
        before.

        ``meta_extra`` — caller-owned ``refs.meta`` keys written alongside
        the structure-owned ones (``_STRUCTURE_OWNED_META_KEYS``): a
        generator's build record (``generated``), for instance. They are
        NOT in the owned set, so a later plain save (a relax, an edit)
        preserves them like any other foreign key; a later save that
        passes the same key replaces it.
        """
        existing = self.get_ref(kind="structure", id=slug)
        created = existing is None
        if existing is not None:
            prior_numbers = (existing.meta or {}).get("atom_numbers")
            if prior_numbers is None:
                prior, _ = self.structure_load(existing.id)
                prior_numbers = prior.atom_numbers
            # A replacement put can arrive with a fresh Scene. Existing
            # aliases retain their numbers and additions follow the old mark.
            staged = sorted(scene.atom_numbers, key=scene.atom_numbers.__getitem__)
            scene.atom_numbers = dict(prior_numbers)
            scene.number_atoms(staged)
        scene.number_atoms()
        meta: dict[str, Any] = {
            "lattice": [list(map(float, row)) for row in scene.cell.lattice],
            "pbc": list(scene.cell.pbc),
            "version": version,
            "label_hi": _label_hi(scene),
            "atom_numbers": dict(scene.atom_numbers),
            # Live-element counts (what a doped slab actually is); label_hi
            # above is label bookkeeping and keeps the pre-dopant prefix.
            "composition": scene.composition(),
        }
        # Declared below-surface intent (gr549760, ``add_atom``'s ``site``
        # marker): ``struct_atoms`` has no intent column, so the label→intent
        # map rides refs.meta — labels are the stable, never-recycled atom
        # identity, so a later vacancy just orphans its entry (the map is
        # recomputed from the live scene on every save, never preserved).
        site_intent = {
            label: atom.site for label, atom in scene.atoms.items() if atom.site
        }
        if site_intent:
            meta["site_intent"] = site_intent
        if description:
            meta["description"] = description
        if relax_summary is not None:
            meta["last_relax"] = relax_summary
        if meta_extra:
            clash = set(meta_extra) & _STRUCTURE_OWNED_META_KEYS
            if clash:
                raise ValueError(
                    f"meta_extra may not set structure-owned key(s): {sorted(clash)}"
                )
            meta.update(meta_extra)
        with nullcontext(conn) if conn is not None else self.tx() as conn:
            if created:
                ref = self.insert_ref(
                    kind="structure", slug=slug, title=title, meta=meta, conn=conn
                )
            else:
                ref = existing
                preserved = {
                    k: v
                    for k, v in (existing.meta or {}).items()
                    if k not in _STRUCTURE_OWNED_META_KEYS
                }
                meta = {**preserved, **meta}
                conn.execute(
                    "UPDATE struct_atoms SET retired_version = %s "
                    "WHERE ref_id = %s AND retired_version IS NULL",
                    (version, ref.id),
                )
                conn.execute(
                    "UPDATE struct_bonds SET retired_version = %s "
                    "WHERE ref_id = %s AND retired_version IS NULL",
                    (version, ref.id),
                )
                # Markers persist across edits (no added_version — they are
                # re-evaluated, §6.8), so retire-and-reinsert the whole set to
                # refresh value_derived / verdict against the new geometry.
                conn.execute(
                    "UPDATE struct_measures SET retired_version = %s "
                    "WHERE ref_id = %s AND retired_version IS NULL",
                    (version, ref.id),
                )
                conn.execute(
                    "UPDATE refs SET title = %s, meta = %s WHERE ref_id = %s",
                    (title, Jsonb(meta), ref.id),
                )
            idmap: dict[str, int] = {}
            for atom in scene.atoms.values():
                row = conn.execute(
                    "INSERT INTO struct_atoms "
                    "(ref_id, label, element, fa, fb, fc, fixed, magmom, "
                    " oxidation, charge, hybridization, maker, added_version) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (
                        ref.id,
                        atom.label,
                        atom.element,
                        float(atom.frac[0]),
                        float(atom.frac[1]),
                        float(atom.frac[2]),
                        atom.fixed,
                        atom.magmom,
                        atom.oxidation,
                        atom.charge,
                        atom.hybridization,
                        atom.maker,
                        version,
                    ),
                ).fetchone()
                assert row is not None
                idmap[atom.label] = int(row[0])
            for bond in scene.bonds:
                conn.execute(
                    "INSERT INTO struct_bonds "
                    "(ref_id, kind, bond_order, provenance, i, j, image, maker, "
                    " added_version) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        ref.id,
                        bond.kind,
                        bond.order,
                        bond.provenance,
                        idmap.get(bond.i),
                        idmap.get(bond.j),
                        list(bond.image),
                        bond.maker,
                        version,
                    ),
                )
            self._write_measures(conn, ref_id=ref.id, scene=scene)
            self._write_structure_pi(conn, ref_id=ref.id, scene=scene)
            self.chunks._replace_card_combined(conn, ref_id=ref.id, card_text=card_text)
        return ref, created

    def _write_structure_pi(
        self, conn: Connection, *, ref_id: int, scene: Scene
    ) -> None:
        """Perceive + store the π-system record for this save
        (structure-workspaces 2e, ``structure_pi``). Pure over
        (geometry, bonds), keyed by :func:`precis.structure.cache.pi_key`
        — an identical (geometry, bonds) pair is a ``ON CONFLICT`` no-op,
        so a relax write-back recomputes on its new ``structure_sha``
        while a re-save of identical content stores nothing twice. The
        RDKit cross-check rides the same row (``data.check``); a
        difference is recorded as ``pi.perception_differs`` — named,
        never a silent override. Perception never blocks the save: a
        failure lands as ``{'skipped': …}``."""
        from precis.structure import cache as _cache
        from precis.structure import probe as _probe
        from precis.structure.relax_dispatch import phase

        with phase(ref_id, "pi_cache_key"):
            key = _cache.pi_key(scene)
        try:
            with phase(ref_id, "pi_perceive"):
                data = _probe.pi_perceive(scene)
            if "skipped" not in data:
                with phase(ref_id, "pi_crosscheck"):
                    data["check"] = _probe.pi_crosscheck(scene, data)
        except Exception as exc:
            # Perception is advisory — log it and store the skip reason
            # rather than failing the save.
            log.warning("structure_pi perception failed for ref %s: %s", ref_id, exc)
            data = {"skipped": f"perception failed: {exc}"}
        try:
            # conn.transaction() is a SAVEPOINT inside the save's
            # transaction: a DB not yet migrated to 0238 (no
            # structure_pi table) aborts just this statement — saves
            # keep working pre-migration, and the eye/selector read a
            # missing row as "no perception", never a failure.
            with conn.transaction():
                conn.execute(
                    "INSERT INTO structure_pi (ref_id, pi_key, data) "
                    "VALUES (%s, %s, %s) ON CONFLICT (ref_id, pi_key) DO NOTHING",
                    (ref_id, key, Jsonb(data)),
                )
        except psycopg.errors.UndefinedTable:
            log.debug("structure_pi table absent (pre-0238 DB) — save proceeds")

    def _write_measures(self, conn: Connection, *, ref_id: int, scene: Scene) -> None:
        """Insert the live eye/measure set, snapshotting each marker's derived
        value + verdict against the final geometry. Anchors are atom **labels**
        in the jsonb (stable identity), never row ids that an edit would orphan.
        """
        for m in scene.measures:
            value, verdict = _evaluate_measure(scene, m)
            conn.execute(
                "INSERT INTO struct_measures "
                "(ref_id, kind, direction, goal, strength, operands, embodiment, "
                ' "for", value_derived, verdict) '
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    ref_id,
                    m.kind,
                    m.direction,
                    Jsonb(m.goal) if m.goal is not None else None,
                    m.strength,
                    Jsonb({"atoms": m.operands}),
                    Jsonb(
                        {"name": m.name, "reach": m.reach}
                        | ({"spec": m.spec} if m.spec is not None else {})
                    ),
                    m.for_,
                    Jsonb(value),
                    verdict,
                ),
            )

    # -- external import -----------------------------------
    def structure_import(
        self,
        scene: Scene,
        run: ExternalRun,
        external_id: ExternalId,
    ) -> int:
        """The single write path all three external DFT library import ingest modes funnel
        through (on-demand hydrate, batch mirror, derivative anchor) —
        idempotent on ``external_id``, exactly the ``ref_identifiers``
        "an external ID collapses to one ref" discipline (AGENTS.md).

        Collapse key: a ``ref_identifiers`` row with ``id_kind=
        external_id.dataset``, ``id_value=external_id.config_id``. **First**
        import mints a fresh ``structure`` design (:meth:`structure_save`)
        under a deterministic-but-cosmetic slug, registers that identifier
        row, then inserts one ``struct_runs`` row (``provenance='external'``,
        §5). A **re-import** of the same ``(dataset, config_id)`` reuses that
        ref — the Scene is rewritten, not duplicated — and *updates* its one
        external run row in place rather than inserting a second one. All
        three writes (design, identifier, run) commit in one transaction,
        so a mid-import failure leaves nothing half-persisted behind.

        External and computed rows for one design coexist as distinct rows:
        migration 0084 narrows ``struct_runs_cache_idx`` to
        ``provenance='computed'``, so this row can never answer — or be
        answered by — the compute-cache-fill path in ``structure_find_cached_run``.

        Returns the structure ref's ``ref_id``.
        """
        dataset = external_id.dataset.strip().lower()
        config_id = external_id.config_id.strip()
        if not dataset or not config_id:
            raise ValueError(
                "structure_import needs a non-empty ExternalId(dataset, config_id)"
            )
        existing_ref_id = self.find_ref_by_identifier(
            dataset, config_id, kind="structure"
        )
        if existing_ref_id is not None:
            existing = self.get_ref(kind="structure", id=existing_ref_id)
            assert existing is not None
            slug = str(existing.slug)
            title = existing.title or slug
            version = int((existing.meta or {}).get("version", 0)) + 1
        else:
            slug = _import_slug(dataset, config_id)
            title = f"{dataset}:{config_id}"
            version = 1
        card_text = (
            f"{title} (imported structure). Composition: "
            f"{''.join(f'{el}{n}' for el, n in sorted(scene.composition().items()))}; "
            f"source: {dataset} {config_id}."
        )
        # One transaction for design + identifier + external run. They used
        # to split across two (structure_save committed its own, then this
        # block ran a second): a failure between them left a ref whose
        # (dataset, config_id) identifier was never written — and since a
        # retry finds the orphan by slug (created=False), the guarded
        # identifier insert never fired again, so the collapse lookup missed
        # permanently.
        with self.tx() as conn:
            ref, created = self.structure_save(
                slug=slug,
                title=title,
                scene=scene,
                version=version,
                card_text=card_text,
                description=f"imported from {dataset} (config {config_id})",
                conn=conn,
            )
            if created:
                self.insert_ref_identifiers(
                    ref.id, [(dataset, config_id, "import")], conn=conn
                )
            self._import_run_upsert(
                conn,
                ref_id=ref.id,
                run=run,
                on_version=version,
                dataset=dataset,
                config_id=config_id,
            )
            self._import_reference_measures(
                conn,
                ref_id=ref.id,
                run=run,
                dataset=dataset,
                config_id=config_id,
            )
        return int(ref.id)

    def _import_run_upsert(
        self,
        conn: Connection,
        *,
        ref_id: int,
        run: ExternalRun,
        on_version: int,
        dataset: str,
        config_id: str,
    ) -> int:
        """Insert-or-update the *one* external ``struct_runs`` row for
        ``ref_id`` — never a second one for a re-import of the same design.
        ``model``/``cache_key`` are labelled distinctly from a computed run
        (``external:<dataset>``) purely for legibility; the compute cache-fill
        path is already structurally excluded from ever matching an external
        row via the ``struct_runs_cache_idx`` provenance predicate (0084)."""
        model = f"external:{dataset}"
        cache_key = f"external:{dataset}:{config_id}"
        geometry = Jsonb(run.final_geometry) if run.final_geometry is not None else None
        method = Jsonb(run.method)
        descriptor = Jsonb(run.descriptor) if run.descriptor else None
        row = conn.execute(
            "SELECT id FROM struct_runs "
            "WHERE ref_id = %s AND provenance = 'external' "
            "ORDER BY id DESC LIMIT 1",
            (ref_id,),
        ).fetchone()
        if row is not None:
            run_id = int(row[0])
            conn.execute(
                "UPDATE struct_runs SET "
                "on_version = %s, energy = %s, max_force = %s, "
                "final_geometry = %s, method = %s, descriptor = %s, "
                "model = %s, cache_key = %s, "
                "status = 'succeeded', converged = TRUE "
                "WHERE id = %s",
                (
                    on_version,
                    run.energy,
                    run.max_force,
                    geometry,
                    method,
                    descriptor,
                    model,
                    cache_key,
                    run_id,
                ),
            )
            return run_id
        inserted = conn.execute(
            "INSERT INTO struct_runs "
            "(ref_id, fidelity, status, model, on_version, converged, n_steps, "
            " energy, max_force, max_disp, params, cache_key, final_geometry, "
            " provenance, method, descriptor) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (
                ref_id,
                "external",
                "succeeded",
                model,
                on_version,
                True,
                0,
                run.energy,
                run.max_force,
                None,
                Jsonb({}),
                cache_key,
                geometry,
                run.provenance,
                method,
                descriptor,
            ),
        ).fetchone()
        assert inserted is not None
        return int(inserted[0])

    # -- typed references → measures (catalyst-library tie-in, slice A1) --

    #: Reference ``quantity`` -> ``(taxon slug, taxon name, definition)``.
    #: Canonical unit is coherent SI ('J') with ``display_unit`` 'eV' — the
    #: Store-SI ruling; the source's stated value is written in
    #: ``reported_unit`` 'eV' and converted on the way in.
    _REFERENCE_MEASURANDS = {
        "adsorption_energy": (
            "adsorption-energy",
            "adsorption energy",
            "the energy change when an adsorbate binds to a surface site, "
            "as stated by an external dataset record",
        ),
        "reaction_energy": (
            "reaction-energy",
            "reaction energy",
            "the energy change of a surface reaction as stated by an "
            "external dataset record",
        ),
        "activation_energy": (
            "activation-energy",
            "activation energy",
            "the activation barrier of a surface reaction as stated by an "
            "external dataset record",
        ),
    }

    #: SI exponents of an energy (J = kg·m²·s⁻²), in
    #: :data:`precis.taxonomy.types.SI_BASE_ORDER`.
    _ENERGY_SI_VECTOR = "2,1,-2,0,0,0,0"

    @staticmethod
    def _taxon_id_by_slug(conn: Connection, slug: str) -> int | None:
        row = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'taxon' "
            "AND meta ->> 'slug' = %s AND retired_at IS NULL "
            "ORDER BY ref_id LIMIT 1",
            (slug,),
        ).fetchone()
        return int(row[0]) if row is not None else None

    def _measurand_parent_id(self, conn: Connection) -> int | None:
        """The parent a minted measurand specialises — the parent
        ``adsorption-energy`` itself uses when one is linked, else the
        ``measurand`` start node (migration 0174's measurand root). Read on
        ``conn`` so a just-minted ``adsorption-energy`` in this transaction
        is already visible."""
        ads_id = self._taxon_id_by_slug(conn, "adsorption-energy")
        if ads_id is not None:
            row = conn.execute(
                "SELECT parent FROM ("
                "  SELECT dst_ref_id AS parent FROM links "
                "  WHERE src_ref_id = %s AND relation = 'specialises' "
                "  AND src_chunk_id IS NULL AND dst_chunk_id IS NULL "
                "  UNION ALL "
                "  SELECT src_ref_id AS parent FROM links "
                "  WHERE dst_ref_id = %s AND relation = 'generalises' "
                "  AND src_chunk_id IS NULL AND dst_chunk_id IS NULL"
                ") e ORDER BY parent LIMIT 1",
                (ads_id, ads_id),
            ).fetchone()
            if row is not None:
                return int(row[0])
        return self._taxon_id_by_slug(conn, "measurand")

    def _mint_measurand_taxon(
        self, conn: Connection, *, slug: str, name: str, definition: str
    ) -> int:
        """Mint a measurand taxon the handler's way: ``initial_taxon_meta``
        + ``validate_taxon_meta`` (SI energy — J canonical, eV display), the
        embeddable ``card_combined``, and a ``specialises`` edge under the
        same parent ``adsorption-energy`` uses — so the node is dimensioned,
        rooted and indexed like a hand-put one."""
        meta = initial_taxon_meta(
            name,
            definition,
            extra={
                "dimension_kind": "si",
                "si_vector": self._ENERGY_SI_VECTOR,
                "canonical_unit": "J",
                "display_unit": "eV",
                "higher_is_better": False,
            },
        )
        meta = validate_taxon_meta(meta, check_si_unit=True)
        if meta["slug"] != slug:
            raise ValueError(
                f"measurand name {name!r} slugifies to {meta['slug']!r}, "
                f"expected {slug!r} — the slug is the mint-or-reuse key"
            )
        ref = self.insert_ref(kind="taxon", slug=None, title=name, meta=meta, conn=conn)
        self.chunks.upsert_card_combined(
            ref.id,
            taxon_card_text(meta["name"], meta["definition"], meta["aliases"]),
            conn=conn,
        )
        parent_id = self._measurand_parent_id(conn)
        if parent_id is not None and parent_id != ref.id:
            self.add_link(
                src_ref_id=ref.id,
                dst_ref_id=parent_id,
                relation="specialises",
                conn=conn,
            )
        return int(ref.id)

    def _reference_measurand_id(self, conn: Connection, quantity: str) -> int:
        """The measurand taxon ref for one reference ``quantity``, minted
        on first use as a ``kind='taxon'`` node keyed on its slug. On prod
        the ``adsorption-energy`` node already exists and is reused;
        ``reaction-energy`` / ``activation-energy`` (and a fresh database's
        ``adsorption-energy``) mint through :meth:`_mint_measurand_taxon`."""
        try:
            slug, name, definition = self._REFERENCE_MEASURANDS[quantity]
        except KeyError:
            raise ValueError(
                f"unknown reference quantity {quantity!r}; known: "
                f"{sorted(self._REFERENCE_MEASURANDS)}"
            ) from None
        found = self._taxon_id_by_slug(conn, slug)
        if found is not None:
            return found
        return self._mint_measurand_taxon(
            conn, slug=slug, name=name, definition=definition
        )

    @staticmethod
    def _equation_label(equation: dict[str, Any]) -> str:
        """``star + NOgas -> NOstar`` — the reference's compact subject."""

        def side(terms: Any) -> str:
            return " + ".join(
                f"{t['stoich']}·{t['name']}"
                if t.get("stoich") not in (None, 1)
                else t["name"]
                for t in terms or []
            )

        return f"{side(equation.get('reactants'))} -> {side(equation.get('products'))}"

    def _import_reference_measures(
        self,
        conn: Connection,
        *,
        ref_id: int,
        run: ExternalRun,
        dataset: str,
        config_id: str,
    ) -> None:
        """Persist each typed :class:`Reference` on the run as a
        ``measures`` row on the imported ref: subject = the structure,
        measurand = the quantity's taxon, value = the stated eV converted
        to SI on write. The equation, member config_ids and the record's
        descriptor ride in ``meta`` (frozen, like every measure field).

        Idempotent on the import's own collapse key: a live row for the
        same (subject, measurand, dataset, config_id, quantity, equation)
        carrying the same ``value_eV`` is left alone; a changed value
        supersedes it — never two live rows for one reference. The
        equation rides in the key because one system can be the product
        of several reactions sharing a quantity (a merged batch record).
        """
        for reference in run.references:
            measurand_id = self._reference_measurand_id(conn, reference.quantity)
            ref_key = (
                f"{dataset}:{config_id}:{reference.quantity}:"
                f"{self._equation_label(reference.equation)}"
            )
            existing = conn.execute(
                "SELECT id, meta ->> 'value_eV' FROM measures "
                "WHERE subject_ref_id = %s AND measurand_ref_id = %s "
                "AND direction = 'output' AND superseded_by IS NULL "
                "AND meta ->> 'reference_id' = %s",
                (ref_id, measurand_id, ref_key),
            ).fetchone()
            if existing is not None and existing[1] is not None:
                if float(existing[1]) == reference.value_eV:
                    continue
            method_label = "/".join(
                str(run.method[k]) for k in ("functional", "code") if run.method.get(k)
            )
            spec = MeasureSpec(
                measurand_ref_id=measurand_id,
                literal=str(reference.value_eV),
                subject_ref_id=ref_id,
                subject=self._equation_label(reference.equation),
                reported_unit="eV",
                value_num=reference.value_eV,
                tier="computed",
                source_attribution="cited_work",
                measurand_status="explicit",
                method=method_label or None,
                supersedes=int(existing[0]) if existing is not None else None,
                meta={
                    "reference_id": ref_key,
                    "quantity": reference.quantity,
                    "value_eV": reference.value_eV,
                    "equation": reference.equation,
                    "members": list(reference.members),
                    "descriptor": run.descriptor,
                    "dataset": dataset,
                    "config_id": config_id,
                    "dataset_doi": run.method.get("dataset_doi"),
                },
            )
            self.insert_measure(spec, actor=f"import:{dataset}", conn=conn)

    # -- read ------------------------------------------------------------
    def structure_positions_snapshot(
        self, ref_id: int, *, conn: Connection | None = None
    ) -> StructurePositionsSnapshot | None:
        """Read S1's inputs from one PostgreSQL statement snapshot, no writes.

        An equal-version re-import may replace lattice and atoms together.
        Joining their rows within one statement sees one committed geometry,
        regardless of the caller-assigned version. This intentionally omits
        bonds/measures and does not change structure_load or pool isolation.
        """
        with (
            nullcontext(conn) if conn is not None else self.pool.connection() as c,
            c.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute(
                "SELECT r.ref_id, r.meta, "
                "COALESCE(jsonb_agg(jsonb_build_array(a.id, a.fa, a.fb, a.fc, a.element) "
                "ORDER BY a.id) FILTER (WHERE a.id IS NOT NULL), '[]'::jsonb) "
                "AS fractional FROM refs r "
                "LEFT JOIN struct_atoms a ON a.ref_id = r.ref_id "
                "AND a.retired_version IS NULL "
                "WHERE r.ref_id = %s AND r.kind = 'structure' AND r.retired_at IS NULL "
                "GROUP BY r.ref_id",
                (ref_id,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        meta = row["meta"] or {}
        return {
            "ref_id": int(row["ref_id"]),
            "version": meta.get("version"),
            "lattice": meta.get("lattice", (np.eye(3) * 10).tolist()),
            "fractional": [a[1:4] for a in row["fractional"]],
            "elements": [a[4] for a in row["fractional"]],
            "atom_ids": [int(a[0]) for a in row["fractional"]],
            "pbc": meta.get("pbc"),
            "has_lattice": "lattice" in meta,
            "generated": meta.get("generated"),
        }

    def structure_completion_snapshot(
        self,
        ref_id: int,
        *,
        conn: Connection | None = None,
        requested_display: DisplaySelector | None = None,
        selected_run_id: int | None = None,
        history_limit: int = 64,
        request_limit: int = 64,
    ) -> CompletionSnapshot | None:
        """Read one bounded coherent completion snapshot without writes."""
        from precis.store._structure_completion import read_completion_snapshot

        return read_completion_snapshot(
            self,
            ref_id,
            conn=conn,
            requested_display=requested_display,
            selected_run_id=selected_run_id,
            history_limit=history_limit,
            request_limit=request_limit,
        )

    def structure_completion_geometry_snapshot(
        self, ref_id: int, *, conn: Connection | None = None
    ) -> StructureCompletionGeometrySnapshot | None:
        """Return exact current metadata and ordered live graph rows in one read.

        Atom and bond aggregates are separate correlated subqueries, so the
        result cannot multiply either row set by the size of the other. JSONB
        metadata is fetched as text and decoded with ``Decimal`` for JSON
        numbers. Float columns travel as float8send hex (real promotes exactly
        to double); otherwise decimal JSON would change their binary ratios or
        depend on extra_float_digits. Missing metadata
        stays missing/``None`` for that codec to reject or interpret. This
        helper does not hydrate a ``Scene``, supply defaults, or write rows.

        A caller-provided connection remains caller-owned. Without one, this
        method borrows and closes a connection from the store pool.
        """
        with (
            nullcontext(conn) if conn is not None else self.pool.connection() as c,
            c.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute(
                "SELECT r.ref_id, r.meta::text AS meta_json, "
                "(r.meta -> 'version')::text AS version_json, "
                "(r.meta -> 'lattice')::text AS lattice_json, "
                "(r.meta -> 'pbc')::text AS pbc_json, "
                "COALESCE((SELECT jsonb_agg(jsonb_build_object("
                "'id', a.id, 'ref_id', a.ref_id, 'label', a.label, "
                "'element', a.element, 'fa', encode(float8send(a.fa), 'hex'), "
                "'fb', encode(float8send(a.fb), 'hex'), "
                "'fc', encode(float8send(a.fc), 'hex'), "
                "'fixed', a.fixed, 'magmom', encode(float8send(a.magmom), 'hex'), "
                "'oxidation', a.oxidation, 'charge', a.charge, "
                "'hybridization', a.hybridization, "
                "'added_version', a.added_version, "
                "'retired_version', a.retired_version, "
                "'created_at', a.created_at) ORDER BY a.id)::text "
                "FROM struct_atoms a WHERE a.ref_id = r.ref_id "
                "AND a.retired_version IS NULL), '[]') AS atoms_json, "
                "COALESCE((SELECT jsonb_agg(jsonb_build_object("
                "'id', b.id, 'ref_id', b.ref_id, 'kind', b.kind, "
                "'bond_order', encode(float8send(b.bond_order::double precision), 'hex'), "
                "'provenance', b.provenance, "
                "'i', b.i, 'j', b.j, 'image', b.image, "
                "'added_version', b.added_version, "
                "'retired_version', b.retired_version, "
                "'created_at', b.created_at) ORDER BY b.id)::text "
                "FROM struct_bonds b WHERE b.ref_id = r.ref_id "
                "AND b.retired_version IS NULL), '[]') AS bonds_json "
                "FROM refs r WHERE r.ref_id = %s AND r.kind = 'structure' "
                "AND r.retired_at IS NULL",
                (ref_id,),
            )
            row = cur.fetchone()
        if row is None:
            return None

        def decode_json(value: str | None) -> Any:
            return (
                json.loads(value, parse_float=Decimal, parse_int=int)
                if value is not None
                else None
            )

        meta = decode_json(row["meta_json"])
        atoms = decode_json(row["atoms_json"])
        bonds = decode_json(row["bonds_json"])
        for atom in atoms:
            for field in ("fa", "fb", "fc", "magmom"):
                if atom[field] is not None:
                    atom[field] = struct.unpack("!d", bytes.fromhex(atom[field]))[0]
        for bond in bonds:
            bond["bond_order"] = struct.unpack("!d", bytes.fromhex(bond["bond_order"]))[
                0
            ]
        return {
            "ref_id": int(row["ref_id"]),
            "version": decode_json(row["version_json"]),
            "meta": meta,
            "lattice": decode_json(row["lattice_json"]),
            "pbc": decode_json(row["pbc_json"]),
            "atoms": atoms,
            "bonds": bonds,
        }

    def structure_load(
        self, ref_id: int, *, version: int | None = None
    ) -> tuple[Scene, dict[str, int]]:
        """Reconstruct the in-memory Scene + a ``{label: atom_id}`` map.

        ``version=None`` is the live design. ``version=N`` is the scene as
        of save N — the row filter ``added_version <= N AND
        (retired_version IS NULL OR retired_version > N)`` over atoms and
        bonds (every save stamps ``added_version`` on what it inserts and
        ``retired_version`` on what it replaces, so the two columns are a
        complete interval per row). Measures come back live-only in BOTH
        cases: ``struct_measures`` has no ``added_version`` — markers are
        re-evaluated against each new geometry (§6.8) rather than
        versioned with it — so there is no honest "measures as of N" to
        reconstruct. The cell/lattice comes from ``refs.meta``, which holds
        only the current one; a scene-at-N therefore carries today's cell,
        which is exact as long as no op has changed it since N. The
        ``site_intent`` label map (``add_atom``'s declared subsurface/
        interstitial marker, gr549760) rehydrates the same way — applied to
        whichever live labels still carry it.
        """
        ref = self.get_ref(kind="structure", id=ref_id)
        meta = dict(ref.meta) if (ref is not None and ref.meta) else {}
        lattice = np.array(meta.get("lattice", np.eye(3) * 10.0), dtype=float)
        pbc = tuple(meta.get("pbc", (True, True, True)))
        scene = Scene(
            cell=Cell(lattice, pbc),
            label_hi=dict(meta.get("label_hi", {})),
            atom_numbers=dict(meta.get("atom_numbers", {})),
        )
        if version is None:
            live = "retired_version IS NULL"
            params: tuple[Any, ...] = (ref_id,)
        else:
            live = (
                "added_version <= %s "
                "AND (retired_version IS NULL OR retired_version > %s)"
            )
            params = (ref_id, int(version), int(version))
        with self.pool.connection() as conn:
            arows = conn.execute(
                "SELECT id, label, element, fa, fb, fc, fixed, magmom, oxidation, "
                "charge, hybridization, maker FROM struct_atoms "
                f"WHERE ref_id = %s AND {live} ORDER BY id ASC",
                params,
            ).fetchall()
            if "atom_numbers" not in meta:
                # Use the first appearance across all revisions so even
                # legacy vacancies and historical reads agree on the numbers.
                history = conn.execute(
                    "SELECT label FROM struct_atoms WHERE ref_id = %s "
                    "GROUP BY label ORDER BY min(id)",
                    (ref_id,),
                ).fetchall()
                scene.number_atoms(str(label) for (label,) in history)
            brows = conn.execute(
                "SELECT kind, bond_order, provenance, i, j, image, maker FROM struct_bonds "
                f"WHERE ref_id = %s AND {live} ORDER BY id ASC",
                params,
            ).fetchall()
            mrows = conn.execute(
                'SELECT kind, direction, goal, strength, operands, embodiment, "for" '
                "FROM struct_measures "
                "WHERE ref_id = %s AND retired_version IS NULL ORDER BY id ASC",
                (ref_id,),
            ).fetchall()
        handles: dict[str, int] = {}
        id_to_label: dict[int, str] = {}
        for (
            aid,
            label,
            element,
            fa,
            fb,
            fc,
            fixed,
            magmom,
            oxi,
            charge,
            hyb,
            maker,
        ) in arows:
            scene.atoms[str(label)] = Atom(
                label=str(label),
                element=str(element),
                frac=np.array([float(fa), float(fb), float(fc)]),
                fixed=int(fixed),
                magmom=magmom,
                oxidation=oxi,
                # NOT NULL DEFAULT 0 (0150) backfilled every pre-existing row,
                # but coalesce defensively so an old in-memory row shape can
                # never surface as a phantom None charge.
                charge=int(charge) if charge is not None else 0,
                hybridization=hyb,
                maker=int(maker) if maker is not None else None,
            )
            handles[str(label)] = int(aid)
            id_to_label[int(aid)] = str(label)
        scene.number_atoms()
        # Re-apply the declared below-surface intent saved on refs.meta
        # (gr549760): labels are stable identity, so a marker lands back on
        # its atom; an entry whose label was since removed is skipped.
        from precis.structure.ops import _SUBSURFACE_SITE_INTENT

        for label, site in (meta.get("site_intent") or {}).items():
            if label in scene.atoms and site in _SUBSURFACE_SITE_INTENT:
                scene.atoms[str(label)].site = str(site)
        for kind, order, prov, i, j, image, maker in brows:
            li, lj = id_to_label.get(i), id_to_label.get(j)
            if li is None or lj is None:
                continue
            scene.bonds.append(
                Bond(
                    i=li,
                    j=lj,
                    order=float(order),
                    kind=str(kind),
                    provenance=str(prov),
                    image=as_image3(image),
                    maker=int(maker) if maker is not None else None,
                )
            )
        for mkind, direction, goal, strength, operands, embodiment, for_ in mrows:
            emb = embodiment or {}
            reach = emb.get("reach")
            scene.measures.append(
                Measure(
                    kind=str(mkind),
                    operands=list((operands or {}).get("atoms", [])),
                    name=emb.get("name"),
                    reach=float(reach) if reach is not None else None,
                    direction=direction,
                    goal=goal,
                    strength=str(strength or "gauge"),
                    for_=for_,
                    spec=dict(emb["spec"]) if emb.get("spec") is not None else None,
                )
            )
        return scene, handles

    def structure_version(self, ref_id: int) -> int:
        """Current design version (0 if absent)."""
        ref = self.get_ref(kind="structure", id=ref_id)
        if ref is None or not ref.meta:
            return 0
        return int(ref.meta.get("version", 0))

    # -- compute runs ----------------------------------
    def structure_queue_preflight(
        self, ref_id: int, *, on_version: int, request_key: str, fidelity: str = "clean"
    ) -> int:
        """Expose deferred preparation without claiming it has computed.

        Lock the owner so request and worker can both ensure the pending row
        without duplicating it. The uncached pending row is completed in the
        worker's preparation transaction; completed cache evidence is untouched.
        """
        with self.tx() as conn:
            conn.execute(
                "SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE", (ref_id,)
            )
            row = conn.execute(
                "SELECT id FROM struct_runs WHERE ref_id = %s "
                "AND params->>'preflight_request' = %s ORDER BY id DESC LIMIT 1",
                (ref_id, request_key),
            ).fetchone()
            if row is not None:
                return int(row[0])
            run_id = self.structure_record_run(
                ref_id,
                fidelity=fidelity,
                on_version=on_version,
                converged=False,
                n_steps=0,
                max_disp=0.0,
                status="queued",
                params={"preflight_request": request_key},
                conn=conn,
            )
            # Keep a previous actual result visible while another job waits.
            summary = {
                "rung": fidelity,
                "status": "queued",
                "converged": False,
                "n_steps": 0,
                "max_disp": 0.0,
                "note": "preflight queued; geometry has not been relaxed",
                "preflight_request": request_key,
            }
            conn.execute(
                "UPDATE refs SET meta = meta || jsonb_build_object('last_relax', %s::jsonb) "
                "WHERE ref_id = %s AND (meta->>'version')::int = %s "
                "AND NOT (meta ? 'last_relax')",
                (Jsonb(summary), ref_id, on_version),
            )
        return run_id

    def structure_fail_preflight(
        self, ref_id: int, request_key: str, reason: str
    ) -> None:
        """Close queued preparation after refusal without inventing evidence."""
        with self.tx() as conn:
            conn.execute(
                "UPDATE struct_runs SET status = 'failed', params = params || %s "
                "WHERE ref_id = %s AND params->>'preflight_request' = %s "
                "AND status = 'queued'",
                (Jsonb({"warning": reason}), ref_id, request_key),
            )
            conn.execute(
                "UPDATE refs SET meta = jsonb_set(meta, '{last_relax}', "
                "(meta->'last_relax') || %s::jsonb) WHERE ref_id = %s "
                "AND meta->'last_relax'->>'status' = 'queued' "
                "AND meta->'last_relax'->>'preflight_request' = %s",
                (Jsonb({"status": "failed", "note": reason}), ref_id, request_key),
            )

    def structure_stamp_last_relax(
        self,
        ref_id: int,
        *,
        on_version: int,
        summary: dict[str, Any],
        conn: Connection | None = None,
    ) -> None:
        """A worker result describes only the version it actually computed."""
        with nullcontext(conn) if conn is not None else self.tx() as conn:
            conn.execute(
                "UPDATE refs SET meta = meta || jsonb_build_object('last_relax', %s::jsonb) "
                "WHERE ref_id = %s AND (meta->>'version')::int = %s",
                (Jsonb(summary), ref_id, on_version),
            )

    def structure_stamp_electronic(
        self,
        ref_id: int,
        *,
        on_version: int,
        summary: dict[str, Any],
        conn: Connection | None = None,
    ) -> None:
        """``meta['last_electronic']`` — the same versioned-stamp contract as
        :meth:`structure_stamp_last_relax`, for the ``electronic_analysis``
        descriptor run (gr592999): {run_id, on_version, structure_sha,
        request_sha, present, absent, functional}. ``request_sha`` is the
        mint's request identity (spec + dft + label map + version) — the
        handler's completed-run dedupe reuses only a stamp whose identity
        matches the live request. A stale-version write is a no-op, so a
        slow analysis landing after an edit never overwrites what a newer
        version would say."""
        with nullcontext(conn) if conn is not None else self.tx() as conn:
            conn.execute(
                "UPDATE refs SET meta = meta || "
                "jsonb_build_object('last_electronic', %s::jsonb) "
                "WHERE ref_id = %s AND (meta->>'version')::int = %s",
                (Jsonb(summary), ref_id, on_version),
            )

    def structure_stamp_tc(
        self,
        ref_id: int,
        *,
        on_version: int,
        summary: dict[str, Any],
        conn: Connection | None = None,
    ) -> int:
        """``meta['last_tc']`` — the same versioned-stamp contract as
        :meth:`structure_stamp_electronic`, for the cheap-tier
        Hopfield–McMillan/Allen–Dynes estimate (gr709908): {on_version,
        lambda_ep, lambda_band, omega_log_k, tc_k, tc_k_mu013, tc_band_k,
        verdict, n_ef, theta_d_k, note, i2_fallback, at}. Returns the
        rowcount — 0 means the version raced a concurrent edit and the
        stamp was refused rather than written onto superseded geometry."""
        with nullcontext(conn) if conn is not None else self.tx() as conn:
            cur = conn.execute(
                "UPDATE refs SET meta = meta || "
                "jsonb_build_object('last_tc', %s::jsonb) "
                "WHERE ref_id = %s AND (meta->>'version')::int = %s",
                (Jsonb(summary), ref_id, on_version),
            )
            return int(cur.rowcount)

    def structure_record_run(
        self,
        ref_id: int,
        *,
        fidelity: str,
        on_version: int,
        converged: bool,
        n_steps: int,
        max_disp: float,
        energy: float | None = None,
        max_force: float | None = None,
        model: str | None = None,
        curve: list[float] | None = None,
        status: str = "succeeded",
        params: dict[str, Any] | None = None,
        cache_key: str | None = None,
        structure_sha: str | None = None,
        final_geometry: dict[str, Any] | None = None,
        forces: dict[str, Any] | None = None,
        charges: dict[str, Any] | None = None,
        conn: Connection | None = None,
        pending_run_id: int | None = None,
    ) -> int:
        """Record one compute pass + its per-step convergence curve. The curve
        is stored as ``struct_frames`` (energy/force per step); geometry frames
        are MD/NEB-only (§6.9). ``cache_key`` / ``structure_sha`` /
        ``final_geometry`` populate the §23.16 run-cube cache (NULL for the
        uncached ``clean`` rung). ``forces`` (gripe 161576) is the caller-built
        ``{"vectors": [[fx,fy,fz], ...], "approx": bool, "source": str}``
        payload, canonical-rank-indexed like ``final_geometry`` — NULL when no
        force estimate was available. ``charges`` carries the
        ``electronic_analysis`` rung's Bader map (``{"bader": {label:
        net_e}, "note"?}`` — gr592999); NULL for rungs that produce no
        per-atom charges.
        ``conn`` joins the preparation save/revision transaction so a job
        retry cannot recover prepared geometry without its run evidence.
        ``pending_run_id`` completes only an uncached queued preparation row;
        a retry reuses an already closed row without rewriting its evidence
        or duplicating frames. It never rewrites successful cache evidence.
        Returns the recorded ``struct_runs.id``."""
        with nullcontext(conn) if conn is not None else self.tx() as conn:
            values = (
                fidelity,
                status,
                model,
                on_version,
                converged,
                n_steps,
                energy,
                max_force,
                max_disp,
                Jsonb(params or {}),
                cache_key,
                structure_sha,
                Jsonb(final_geometry) if final_geometry is not None else None,
                Jsonb(forces) if forces is not None else None,
                Jsonb(charges) if charges is not None else None,
            )
            if pending_run_id is None:
                row = conn.execute(
                    "INSERT INTO struct_runs "
                    "(ref_id, fidelity, status, model, on_version, converged, "
                    " n_steps, energy, max_force, max_disp, params, "
                    " cache_key, structure_sha, final_geometry, forces, charges) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (ref_id, *values),
                ).fetchone()
            else:
                existing = conn.execute(
                    "SELECT id, status FROM struct_runs WHERE id=%s AND ref_id=%s "
                    "AND cache_key IS NULL FOR UPDATE",
                    (pending_run_id, ref_id),
                ).fetchone()
                if existing is not None and existing[1] != "queued":
                    # A no-save preparation can commit without advancing the
                    # structure version. After a metadata-write crash the
                    # retry reaches here again: its preflight is already
                    # recorded, including any warning and convergence curve.
                    return int(existing[0])
                # Only a pending, uncached preparation can be completed in
                # place. Successful run-cube entries remain append-only.
                row = conn.execute(
                    "UPDATE struct_runs SET fidelity=%s, status=%s, model=%s, "
                    "on_version=%s, converged=%s, n_steps=%s, energy=%s, "
                    "max_force=%s, max_disp=%s, params=params || %s, "
                    "cache_key=%s, structure_sha=%s, final_geometry=%s, "
                    "forces=%s, charges=%s WHERE id=%s AND ref_id=%s "
                    "AND status='queued' AND cache_key IS NULL RETURNING id",
                    (*values, pending_run_id, ref_id),
                ).fetchone()
            if row is None:
                raise ValueError("structure_record_run write returned no run id")
            run_id = int(row[0])
            # the per-step curve is max_force (ml) or the max atomic move (clean);
            # either way a force-proxy, stored in max_force. Per-step energy is not
            # tracked for a plain relax (§6.9 — curve + final state, not every frame).
            for step, fval in enumerate(curve or [], start=1):
                conn.execute(
                    "INSERT INTO struct_frames (run_id, step, energy, max_force) "
                    "VALUES (%s,%s,%s,%s)",
                    (run_id, step, None, float(fval)),
                )
        return run_id

    def structure_electronic_runs(
        self, ref_id: int, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """A design's ``fidelity='electronic'`` descriptor runs, newest
        first — the ``electronic_analysis`` job's write-back (gr592999).
        Returns the run id, version, status, the ``params`` payload
        (descriptors + audit scalars) and the ``charges`` column (Bader
        map) so ``view='electronic'`` and its compare render without a
        second query."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT id, fidelity, status, model, on_version, converged, "
                    "created_at, params, charges FROM struct_runs "
                    "WHERE ref_id = %s AND fidelity = 'electronic' "
                    "ORDER BY id DESC LIMIT %s",
                    (ref_id, limit),
                )
                rows = cur.fetchall()
        return [cast(dict[str, Any], r) for r in rows]

    def structure_runs(self, ref_id: int, *, limit: int = 20) -> list[StructRunRow]:
        """A design's compute history, most-recent first (the fidelity levels).
        ``forces``/``charges`` (gripe 161576) ride along raw (jsonb-decoded
        dict/``None``) so a renderer can flag which runs carry a per-atom force
        estimate without a second query."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT id, fidelity, status, model, on_version, converged, "
                    "n_steps, energy, max_force, max_disp, created_at, forces, "
                    "charges FROM struct_runs "
                    "WHERE ref_id = %s ORDER BY id DESC LIMIT %s",
                    (ref_id, limit),
                )
                rows = cur.fetchall()
        return [cast(StructRunRow, r) for r in rows]

    def structure_runs_many(
        self, ref_ids: list[int], *, limit: int = 20
    ) -> dict[int, list[StructRunRow]]:
        """:meth:`structure_runs` for many designs in one query — the N+1
        avoidance for a quest-wide read (the frontier over hundreds of
        candidates, gr488208). Same rows, columns and order per design;
        a design with no runs maps to ``[]``."""
        out: dict[int, list[StructRunRow]] = {int(i): [] for i in ref_ids}
        if not out:
            return out
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT ref_id AS _ref_id, id, fidelity, status, model, "
                    "on_version, converged, n_steps, energy, max_force, "
                    "max_disp, created_at, forces, charges FROM ("
                    "  SELECT *, row_number() OVER ("
                    "    PARTITION BY ref_id ORDER BY id DESC) AS _rn "
                    "  FROM struct_runs WHERE ref_id = ANY(%s)) q "
                    "WHERE _rn <= %s ORDER BY ref_id, id DESC",
                    (list(out), limit),
                )
                rows = cur.fetchall()
        for r in rows:
            out[int(r.pop("_ref_id"))].append(cast(StructRunRow, r))
        return out

    def structure_find_cached_run(self, cache_key: str) -> StructCachedRunRow | None:
        """Look a relax request up in the run-cube cache.

        Returns the newest ``succeeded`` run for ``cache_key`` — its scalar
        envelope, the relaxed ``final_geometry`` (so the caller can write it
        back with zero compute), and the per-step ``curve`` — or ``None`` on a
        miss. The partial index ``struct_runs_cache_idx`` makes this a single
        index probe. ``provenance = 'computed'`` is explicit here (not just
        implied by the index predicate, 0084) — an index predicate only
        changes *how* a query is planned, never *what* it returns, so a
        compute-cache probe must filter it itself or an imported
        ``provenance='external'`` row (a different method
        fingerprint) could silently serve as a false hit for a computed
        relax request."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT id, fidelity, model, converged, n_steps, energy, "
                    "max_force, max_disp, final_geometry, structure_sha, forces "
                    "FROM struct_runs "
                    "WHERE cache_key = %s AND status = 'succeeded' "
                    "AND provenance = 'computed' "
                    "ORDER BY id DESC LIMIT 1",
                    (cache_key,),
                )
                row = cur.fetchone()
            if row is None:
                return None
            run_id = int(row["id"])
            curve = [
                float(c[0])
                for c in conn.execute(
                    "SELECT max_force FROM struct_frames "
                    "WHERE run_id = %s AND max_force IS NOT NULL ORDER BY step",
                    (run_id,),
                ).fetchall()
            ]
        out = cast(dict[str, Any], row)
        out["curve"] = curve
        return cast(StructCachedRunRow, out)

    def structure_run_forces(
        self,
        ref_id: int,
        *,
        run_id: int | None = None,
        on_version: int | None = None,
    ) -> StructForcesPayload | None:
        """The stored per-atom force payload for one run (gripe 161576) —
        ``run_id`` pins a specific run (returned regardless of design
        version — an explicit pin always answers with *that* run's forces);
        omitted, the *latest* run carrying a non-null ``forces`` column wins
        (any fidelity, converged or not — a non-converged run's forces are
        still an informative strain signal), optionally restricted to
        ``on_version`` (FIX 2: a superseded design version's forces must
        never surface as if they were current — the caller passes the design's
        *current* version here for the no-``run_id`` "latest" lookup;
        ``on_version`` is ignored when ``run_id`` is given).

        Returns ``{"run_id", "fidelity", "vectors", "labels", "approx",
        "source"}`` (``vectors``/``labels`` may themselves be ``None`` when a
        *pinned* run recorded none), or ``None`` when ``run_id`` doesn't name
        a run on this design, or (with no ``run_id``) no matching run has
        ever recorded forces."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                if run_id is not None:
                    cur.execute(
                        "SELECT id, fidelity, forces FROM struct_runs "
                        "WHERE id = %s AND ref_id = %s",
                        (run_id, ref_id),
                    )
                elif on_version is not None:
                    cur.execute(
                        "SELECT id, fidelity, forces FROM struct_runs "
                        "WHERE ref_id = %s AND forces IS NOT NULL AND on_version = %s "
                        "ORDER BY id DESC LIMIT 1",
                        (ref_id, on_version),
                    )
                else:
                    cur.execute(
                        "SELECT id, fidelity, forces FROM struct_runs "
                        "WHERE ref_id = %s AND forces IS NOT NULL "
                        "ORDER BY id DESC LIMIT 1",
                        (ref_id,),
                    )
                row = cast(StructForcesRow, cur.fetchone())
        if row is None:
            return None
        blob = row["forces"] or {}
        return {
            "run_id": int(row["id"]),
            "fidelity": str(row["fidelity"]),
            "vectors": blob.get("vectors"),
            "labels": blob.get("labels"),
            "approx": bool(blob.get("approx", False)),
            "source": blob.get("source"),
        }

    # -- NEB edge runs (gr512126, slice 3) -------------------------------
    #
    # `struct_neb_runs` / `struct_neb_images` (migration 0250) are the
    # compute record for one CI-NEB edge between two agent-authored
    # endpoints — deliberately NOT `struct_runs`, whose readers treat
    # `energy` as a relaxed minimum. See me689902
    # §Data model.

    def struct_neb_record_run(
        self,
        *,
        is_ref_id: int,
        fs_ref_id: int,
        fidelity: str,
        model: str | None,
        params: dict[str, Any] | None,
        cache_key: str,
        job_ref_id: int | None,
        status: str = "queued",
        is_run_id: int | None = None,
        fs_run_id: int | None = None,
        is_version: int | None = None,
        fs_version: int | None = None,
        engine: str | None = None,
        conn: Connection | None = None,
    ) -> int:
        """Open a ``struct_neb_runs`` row at mint time (status ``queued``,
        scalars NULL) and return its id. The job flips it through
        ``running`` → ``succeeded``/``failed`` via
        :meth:`struct_neb_update_run`. Rows are written at mint — not at
        job start — so ``view='neb'`` shows the queued edge and
        :meth:`struct_neb_inflight` can serve the one-in-flight cap.
        ``is_version``/``fs_version`` pin the design versions the band was
        computed on (the view loads those, not the live geometries);
        ``engine`` is the precis-side engine token folded into
        ``cache_key`` — a run stamped with another token renders "stale,
        rerun on current"."""
        with self.tx() if conn is None else nullcontext(conn) as c:
            row = c.execute(
                "INSERT INTO struct_neb_runs "
                "(is_ref_id, fs_ref_id, is_run_id, fs_run_id, is_version, "
                " fs_version, fidelity, model, params, status, cache_key, "
                " engine, job_ref_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (
                    is_ref_id,
                    fs_ref_id,
                    is_run_id,
                    fs_run_id,
                    is_version,
                    fs_version,
                    fidelity,
                    model,
                    Jsonb(params or {}),
                    status,
                    cache_key,
                    engine,
                    job_ref_id,
                ),
            ).fetchone()
        assert row is not None  # INSERT … RETURNING always yields a row
        return int(row[0])

    def struct_neb_update_run(
        self,
        run_id: int,
        *,
        status: str | None = None,
        converged: bool | None = None,
        barrier_fwd_ev: float | None = None,
        barrier_rev_ev: float | None = None,
        delta_e_ev: float | None = None,
        ts_index: int | None = None,
        ts_fmax: float | None = None,
        n_imag: int | None = None,
        imag_cm1: float | None = None,
        trust: list[dict[str, Any]] | None = None,
        trusted: bool | None = None,
        multistart: dict[str, Any] | None = None,
        wall_s: float | None = None,
        ts_ref_id: int | None = None,
        job_ref_id: int | None = None,
        conn: Connection | None = None,
    ) -> None:
        """The job-side result write: flip status and stamp the priced
        scalars, trust records and TS design in one update. ``None`` leaves
        a column untouched — except the priced-scalar columns, which the
        caller either always fills (priced run) or always leaves NULL
        (unpriced/collapsed), so ``None``-means-untouched is safe here."""
        sets: list[str] = []
        vals: list[Any] = []
        for col, val in (
            ("status", status),
            ("converged", converged),
            ("barrier_fwd_ev", barrier_fwd_ev),
            ("barrier_rev_ev", barrier_rev_ev),
            ("delta_e_ev", delta_e_ev),
            ("ts_index", ts_index),
            ("ts_fmax", ts_fmax),
            ("n_imag", n_imag),
            ("imag_cm1", imag_cm1),
            ("trusted", trusted),
            ("wall_s", wall_s),
            ("ts_ref_id", ts_ref_id),
            ("job_ref_id", job_ref_id),
        ):
            if val is not None:
                sets.append(f"{col} = %s")
                vals.append(val)
        if trust is not None:
            sets.append("trust = %s")
            vals.append(Jsonb(trust))
        if multistart is not None:
            sets.append("multistart = %s")
            vals.append(Jsonb(multistart))
        if not sets:
            return
        vals.append(run_id)
        with self.tx() if conn is None else nullcontext(conn) as c:
            c.execute(
                f"UPDATE struct_neb_runs SET {', '.join(sets)} WHERE id = %s",
                tuple(vals),
            )

    def struct_neb_record_images(
        self,
        run_id: int,
        images: list[dict[str, Any]],
        *,
        conn: Connection | None = None,
    ) -> int:
        """Store the relaxed band: one ``struct_neb_images`` row per image,
        ``idx`` 0 = IS … n+1 = FS, ``positions`` canonical-rank-indexed like
        ``struct_runs.final_geometry``. Re-writes replace (the job may
        retry); returns the row count."""
        with self.tx() if conn is None else nullcontext(conn) as c:
            c.execute("DELETE FROM struct_neb_images WHERE run_id = %s", (run_id,))
            for img in images:
                c.execute(
                    "INSERT INTO struct_neb_images "
                    "(run_id, idx, energy_ev, max_force, positions) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (
                        run_id,
                        int(img["idx"]),
                        img.get("energy_ev"),
                        img.get("max_force"),
                        Jsonb(img["positions"])
                        if img.get("positions") is not None
                        else None,
                    ),
                )
        return len(images)

    def struct_neb_images(self, run_id: int) -> list[dict[str, Any]]:
        """One run's band, ordered by image index."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT idx, energy_ev, max_force, positions "
                    "FROM struct_neb_images WHERE run_id = %s ORDER BY idx",
                    (run_id,),
                )
                return [dict(r) for r in cur.fetchall()]

    def struct_neb_get(self, run_id: int) -> dict[str, Any] | None:
        """One ``struct_neb_runs`` row by id, or ``None``."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM struct_neb_runs WHERE id = %s", (run_id,))
                row = cur.fetchone()
        return dict(row) if row is not None else None

    def struct_neb_runs_for(
        self, ref_id: int, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Every NEB run touching a design — as IS, FS or minted TS —
        newest first (``view='neb'``'s list read)."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT * FROM struct_neb_runs "
                    "WHERE is_ref_id = %s OR fs_ref_id = %s OR ts_ref_id = %s "
                    "ORDER BY id DESC LIMIT %s",
                    (ref_id, ref_id, ref_id, limit),
                )
                return [dict(r) for r in cur.fetchall()]

    def struct_neb_cached(
        self, cache_key: str, *, conn: Connection | None = None
    ) -> dict[str, Any] | None:
        """The newest ``succeeded`` run for a content address — the
        zero-compute hit an identical ``mode='neb'`` serves (the partial
        unique index ``struct_neb_runs_key_succeeded`` makes this a probe).
        ``conn`` runs the probe inside the caller's transaction (the mint
        lock's re-check)."""
        with self.pool.connection() if conn is None else nullcontext(conn) as c:
            with c.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT * FROM struct_neb_runs "
                    "WHERE cache_key = %s AND status = 'succeeded' "
                    "ORDER BY id DESC LIMIT 1",
                    (cache_key,),
                )
                row = cur.fetchone()
        return dict(row) if row is not None else None

    def struct_neb_inflight(
        self, cache_key: str, *, conn: Connection | None = None
    ) -> dict[str, Any] | None:
        """The newest live row for a content address — the one-in-flight
        cap on top of the job's own ``idem_key`` dedupe.

        A row counts as in flight only while its job is active: the row
        status alone is written by the job itself, so a worker kill, OOM
        or lease expiry would otherwise leave a ``running`` row blocking
        the edge forever. ``job_ref_id IS NULL`` (mint crash before the
        backfill) is in flight — the mint transaction owns it. A job ref
        that no longer resolves (retired or deleted outright) is dead the
        same as a terminal one."""
        with self.pool.connection() if conn is None else nullcontext(conn) as c:
            with c.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT r.* FROM struct_neb_runs r "
                    "WHERE r.cache_key = %s AND r.status IN ('queued','running') "
                    "AND (r.job_ref_id IS NULL OR ("
                    "  EXISTS (SELECT 1 FROM refs j "
                    "    WHERE j.ref_id = r.job_ref_id "
                    "    AND j.retired_at IS NULL) "
                    "  AND NOT EXISTS ("
                    "  SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
                    "  WHERE rt.ref_id = r.job_ref_id "
                    "    AND t.namespace = 'STATUS' "
                    "    AND t.value = ANY(%s) "
                    "    AND (rt.expires_at IS NULL OR rt.expires_at > now())"
                    "))) "
                    "ORDER BY r.id DESC LIMIT 1",
                    (cache_key, ["succeeded", "failed", "cancelled"]),
                )
                row = cur.fetchone()
        return dict(row) if row is not None else None

    def struct_neb_attempted(
        self, cache_key: str, *, conn: Connection | None = None
    ) -> dict[str, Any] | None:
        """The newest run row for ``cache_key`` that counts as a consumed
        attempt — the stale-edge rerun's at-most-once probe (gr518351
        ruling, 2026-10-26): any TERMINAL status, or a genuinely-live
        ``queued``/``running`` row under :meth:`struct_neb_inflight`'s
        job-liveness join. A dead-job live-status row is a zombie and
        does NOT count — the mint's :meth:`struct_neb_reap_dead` clears
        it, so a crashed rerun never wedges the edge the way a failed
        one must (a failed rerun IS the one attempt: it must stop the
        daily re-mint loop the succeeded/inflight probes can't see)."""
        with self.pool.connection() if conn is None else nullcontext(conn) as c:
            with c.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT r.* FROM struct_neb_runs r "
                    "WHERE r.cache_key = %s AND ("
                    "  r.status NOT IN ('queued','running') "
                    "  OR r.job_ref_id IS NULL "
                    "  OR ("
                    "    EXISTS (SELECT 1 FROM refs j "
                    "      WHERE j.ref_id = r.job_ref_id "
                    "      AND j.retired_at IS NULL) "
                    "    AND NOT EXISTS ("
                    "    SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
                    "    WHERE rt.ref_id = r.job_ref_id "
                    "      AND t.namespace = 'STATUS' "
                    "      AND t.value = ANY(%s) "
                    "      AND (rt.expires_at IS NULL OR rt.expires_at > now())"
                    "    ))) "
                    "ORDER BY r.id DESC LIMIT 1",
                    (cache_key, ["succeeded", "failed", "cancelled"]),
                )
                row = cur.fetchone()
        return dict(row) if row is not None else None

    def struct_neb_reap_dead(
        self, cache_key: str, *, conn: Connection | None = None
    ) -> list[int]:
        """Fail ``queued``/``running`` rows for ``cache_key`` whose job went
        terminal — the crash path :meth:`struct_neb_inflight`'s join
        exposes: the row's own status is job-written, so a dead job leaves
        it lying ``running`` forever. A job ref that no longer resolves
        (retired or deleted outright) counts as dead the same way. Called
        under the mint lock before a fresh mint and by the quest harvest
        when it steps over a zombie, so the reap is per-edge:
        ``view='neb'`` stops listing a zombie for *this* edge once a
        re-mint or a harvest touches it (an edge never re-requested keeps
        its stale row — reaping on view would make ``get`` a writer).
        Returns the reaped run ids."""
        with self.tx() if conn is None else nullcontext(conn) as c:
            rows = c.execute(
                "UPDATE struct_neb_runs r SET status = 'failed' "
                "WHERE r.cache_key = %s AND r.status IN ('queued','running') "
                "AND r.job_ref_id IS NOT NULL AND ("
                "  NOT EXISTS (SELECT 1 FROM refs j "
                "    WHERE j.ref_id = r.job_ref_id "
                "    AND j.retired_at IS NULL) "
                "  OR EXISTS ("
                "  SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
                "  WHERE rt.ref_id = r.job_ref_id "
                "    AND t.namespace = 'STATUS' "
                "    AND t.value = ANY(%s) "
                "    AND (rt.expires_at IS NULL OR rt.expires_at > now())"
                ")) RETURNING r.id",
                (cache_key, ["succeeded", "failed", "cancelled"]),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def struct_neb_edge_pool(
        self,
        is_ref_id: int,
        fs_ref_id: int,
        engine: str,
        *,
        exclude_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Succeeded runs on one edge (IS→FS) at one engine token — the
        union-seed pool the quest harvest's multistart ruling reads
        (gr517804: trust needs ≥ 2 independent same-version seeds over
        the union, agreeing within 0.05 eV; an old-engine run never
        pools with current). ``exclude_id`` drops the harvesting run
        itself — its own seeds are counted separately."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT id, multistart FROM struct_neb_runs "
                    "WHERE is_ref_id = %s AND fs_ref_id = %s AND engine = %s "
                    "AND status = 'succeeded' AND id != %s ORDER BY id",
                    (is_ref_id, fs_ref_id, engine, exclude_id or -1),
                )
                return [dict(r) for r in cur.fetchall()]

    def struct_neb_stamp_harvest(
        self,
        is_ref_id: int,
        edges: dict[str, Any],
        *,
        harvested_upto: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """One atomic meta write for the quest's struct_neb harvest.

        ``edges`` merges into ``meta.neb_edges`` KEY-BY-KEY (a jsonb
        ``||`` at the ``neb_edges`` level — never a whole-object
        replace), while the ``quest_neb_harvested_upto`` watermark and
        the candidate-level selection keys (``extra``) land in the same
        UPDATE. Two failure modes this rules out (neb-s5 review):

        * a crash between a separate watermark stamp and the edge-table
          stamp advancing the bookmark past runs whose edges were never
          written — those barriers would be lost for good;
        * a second harvest of the same IS (overlapping ticks, or one
          structure serving two quests) whole-object-replacing
          ``neb_edges`` from a stale snapshot and wiping edges a
          concurrent writer just landed — the per-key merge makes
          concurrent writes additive.

        The watermark is MONOTONIC — ``GREATEST`` in SQL, not a plain
        overwrite (neb-s6 note C): two overlapping harvests can still
        race the bookmark backwards (the slower one's older upto lands
        last), which would re-read and re-journal runs already seen.
        """
        top: dict[str, Any] = dict(extra or {})
        with self.pool.connection() as c:
            if harvested_upto is None:
                c.execute(
                    "UPDATE refs SET meta = jsonb_set("
                    "  meta || %(top)s::jsonb, '{neb_edges}',"
                    "  COALESCE(meta->'neb_edges', '{}'::jsonb) || %(edges)s::jsonb"
                    "), updated_at = now() WHERE ref_id = %(rid)s",
                    {"top": Jsonb(top), "edges": Jsonb(edges), "rid": is_ref_id},
                )
            else:
                c.execute(
                    "UPDATE refs SET meta = jsonb_set("
                    "  jsonb_set(meta || %(top)s::jsonb, '{neb_edges}',"
                    "    COALESCE(meta->'neb_edges', '{}'::jsonb) || %(edges)s::jsonb"
                    "  ), '{quest_neb_harvested_upto}',"
                    "  to_jsonb(GREATEST("
                    "    COALESCE((meta->>'quest_neb_harvested_upto')::bigint, 0),"
                    "    %(upto)s))"
                    "), updated_at = now() WHERE ref_id = %(rid)s",
                    {
                        "top": Jsonb(top),
                        "edges": Jsonb(edges),
                        "upto": harvested_upto,
                        "rid": is_ref_id,
                    },
                )

    def struct_neb_quest_mints_24h(
        self, quest_ref_id: int, *, conn: Connection | None = None
    ) -> int:
        """``struct_neb`` mints stamped to ``quest_ref_id`` in the rolling
        24 h — the ``PRECIS_STRUCT_NEB_QUEST_DAILY`` cap's count. Any status
        counts (a minted-then-failed run still spent the cap) — except a
        dedupe-collapsed row (``trust`` holds a ``check='dedupe'`` record):
        that mint never queued compute, so it must not spend the quest's
        cap. ``conn`` runs the count inside the caller's mint-lock
        transaction so the check and the insert serialize."""
        with self.pool.connection() if conn is None else nullcontext(conn) as c:
            row = c.execute(
                "SELECT count(*) FROM struct_neb_runs "
                "WHERE params->>'quest_ref_id' = %s "
                "AND created_at > now() - interval '24 hours' "
                'AND NOT (trust @> \'[{"check":"dedupe"}]\'::jsonb)',
                (str(quest_ref_id),),
            ).fetchone()
        return int(row[0]) if row else 0

    def struct_neb_nonquest_mints_today(self, *, conn: Connection | None = None) -> int:
        """``struct_neb`` mints no quest can be charged for, since UTC
        midnight — the ``PRECIS_STRUCT_NEB_GLOBAL_DAILY`` cap's count for
        calls without ``requested_by=`` (or whose todo serves no quest).
        Dedupe-collapsed rows (``trust`` carries ``check='dedupe'``) are
        excluded — they never queued compute. ``conn`` runs the count
        inside the caller's mint-lock transaction."""
        with self.pool.connection() if conn is None else nullcontext(conn) as c:
            row = c.execute(
                "SELECT count(*) FROM struct_neb_runs "
                "WHERE params->>'quest_ref_id' IS NULL "
                "AND created_at >= "
                "  date_trunc('day', now() AT TIME ZONE 'UTC') "
                "  AT TIME ZONE 'UTC' "
                'AND NOT (trust @> \'[{"check":"dedupe"}]\'::jsonb)',
            ).fetchone()
        return int(row[0]) if row else 0

    # -- MD runs (gr606465) ------------------------------------------------
    #
    # `struct_md_runs` (migration 0290) is the compute record for one NVT
    # Langevin trajectory on a structure design — deliberately NOT
    # `struct_runs`, whose readers treat `energy` as a relaxed minimum.
    # Same lifecycle contract as `struct_neb_runs`: rows are written at
    # mint (status `queued`) so `view='md'` shows in-flight work and the
    # inflight dedupe fires; the job flips running → succeeded/failed.

    def struct_md_record_run(
        self,
        *,
        structure_ref_id: int,
        on_version: int | None,
        fidelity: str,
        model: str | None,
        params: dict[str, Any] | None,
        cache_key: str,
        job_ref_id: int | None,
        status: str = "queued",
        conn: Connection | None = None,
    ) -> int:
        """Open a ``struct_md_runs`` row at mint time (status ``queued``,
        scalars NULL) and return its id. The job flips it through
        ``running`` → ``succeeded``/``failed`` via
        :meth:`struct_md_update_run`. ``on_version`` pins the design
        version the trajectory was minted against (the job re-reads
        geometry at claim time — the drift contract)."""
        with self.tx() if conn is None else nullcontext(conn) as c:
            row = c.execute(
                "INSERT INTO struct_md_runs "
                "(structure_ref_id, on_version, fidelity, model, params, "
                " status, cache_key, job_ref_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (
                    structure_ref_id,
                    on_version,
                    fidelity,
                    model,
                    Jsonb(params or {}),
                    status,
                    cache_key,
                    job_ref_id,
                ),
            ).fetchone()
        assert row is not None  # INSERT … RETURNING always yields a row
        return int(row[0])

    def struct_md_update_run(
        self,
        run_id: int,
        *,
        status: str | None = None,
        n_steps: int | None = None,
        n_frames: int | None = None,
        temperature_k: float | None = None,
        temp_mean_k: float | None = None,
        e_pot_mean_ev: float | None = None,
        e_pot_std_ev: float | None = None,
        msd: dict[str, Any] | None = None,
        rdf: dict[str, Any] | None = None,
        trajectory: str | None = None,
        wall_s: float | None = None,
        job_ref_id: int | None = None,
        dedupe: str | None = None,
        conn: Connection | None = None,
    ) -> None:
        """The job-side result write: flip status and stamp the measured
        scalars, the MSD/RDF summaries and the extXYZ trajectory in one
        update. ``None`` leaves a column untouched — except the summary
        columns, which the caller either always fills (a finished run) or
        always leaves NULL (a failed one), so ``None``-means-untouched is
        safe here. ``dedupe=<reason>`` merges a marker into ``params`` —
        the daily-cap count excludes rows stamped that way (a mint that
        collapsed onto a live job never queued compute)."""
        sets: list[str] = []
        vals: list[Any] = []
        for col, val in (
            ("status", status),
            ("n_steps", n_steps),
            ("n_frames", n_frames),
            ("temperature_k", temperature_k),
            ("temp_mean_k", temp_mean_k),
            ("e_pot_mean_ev", e_pot_mean_ev),
            ("e_pot_std_ev", e_pot_std_ev),
            ("trajectory", trajectory),
            ("wall_s", wall_s),
            ("job_ref_id", job_ref_id),
        ):
            if val is not None:
                sets.append(f"{col} = %s")
                vals.append(val)
        if msd is not None:
            sets.append("msd = %s")
            vals.append(Jsonb(msd))
        if rdf is not None:
            sets.append("rdf = %s")
            vals.append(Jsonb(rdf))
        if dedupe is not None:
            sets.append("params = params || jsonb_build_object('dedupe', %s::text)")
            vals.append(dedupe)
        if not sets:
            return
        vals.append(run_id)
        with self.tx() if conn is None else nullcontext(conn) as c:
            c.execute(
                f"UPDATE struct_md_runs SET {', '.join(sets)} WHERE id = %s",
                tuple(vals),
            )

    def struct_md_get(self, run_id: int) -> dict[str, Any] | None:
        """One ``struct_md_runs`` row by id, or ``None``."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM struct_md_runs WHERE id = %s", (run_id,))
                row = cur.fetchone()
        return dict(row) if row is not None else None

    def struct_md_runs_for(
        self, ref_id: int, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Every MD run on a design, newest first (``view='md'``'s list
        read)."""
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT * FROM struct_md_runs "
                    "WHERE structure_ref_id = %s ORDER BY id DESC LIMIT %s",
                    (ref_id, limit),
                )
                return [dict(r) for r in cur.fetchall()]

    def struct_md_cached(
        self, cache_key: str, *, conn: Connection | None = None
    ) -> dict[str, Any] | None:
        """The newest ``succeeded`` run for a content address — the
        zero-compute hit an identical ``mode='md'`` serves (the partial
        unique index ``struct_md_runs_key_succeeded`` makes this a
        probe). ``conn`` runs the probe inside the caller's transaction
        (the mint lock's re-check)."""
        with self.pool.connection() if conn is None else nullcontext(conn) as c:
            with c.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT * FROM struct_md_runs "
                    "WHERE cache_key = %s AND status = 'succeeded' "
                    "ORDER BY id DESC LIMIT 1",
                    (cache_key,),
                )
                row = cur.fetchone()
        return dict(row) if row is not None else None

    def struct_md_inflight(
        self, cache_key: str, *, conn: Connection | None = None
    ) -> dict[str, Any] | None:
        """The newest live row for a content address — the one-in-flight
        cap on top of the job's own ``idem_key`` dedupe.

        A row counts as in flight only while its job is active: the row
        status alone is written by the job itself, so a worker kill, OOM
        or lease expiry would otherwise leave a ``running`` row blocking
        the request forever. ``job_ref_id IS NULL`` (mint crash before
        the backfill) is in flight — the mint transaction owns it. A job
        ref that no longer resolves (retired or deleted outright) is dead
        the same as a terminal one. Same contract as
        :meth:`struct_neb_inflight`."""
        with self.pool.connection() if conn is None else nullcontext(conn) as c:
            with c.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT r.* FROM struct_md_runs r "
                    "WHERE r.cache_key = %s AND r.status IN ('queued','running') "
                    "AND (r.job_ref_id IS NULL OR ("
                    "  EXISTS (SELECT 1 FROM refs j "
                    "    WHERE j.ref_id = r.job_ref_id "
                    "    AND j.retired_at IS NULL) "
                    "  AND NOT EXISTS ("
                    "  SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
                    "  WHERE rt.ref_id = r.job_ref_id "
                    "    AND t.namespace = 'STATUS' "
                    "    AND t.value = ANY(%s) "
                    "    AND (rt.expires_at IS NULL OR rt.expires_at > now())"
                    "))) "
                    "ORDER BY r.id DESC LIMIT 1",
                    (cache_key, ["succeeded", "failed", "cancelled"]),
                )
                row = cur.fetchone()
        return dict(row) if row is not None else None

    def struct_md_reap_dead(
        self, cache_key: str, *, conn: Connection | None = None
    ) -> list[int]:
        """Fail ``queued``/``running`` rows for ``cache_key`` whose job went
        terminal — the crash path :meth:`struct_md_inflight`'s join
        exposes. Called under the mint lock before a fresh mint, so the
        reap is per-request; ``get`` stays read-only (same contract as
        :meth:`struct_neb_reap_dead`). Returns the reaped run ids."""
        with self.tx() if conn is None else nullcontext(conn) as c:
            rows = c.execute(
                "UPDATE struct_md_runs r SET status = 'failed' "
                "WHERE r.cache_key = %s AND r.status IN ('queued','running') "
                "AND r.job_ref_id IS NOT NULL AND ("
                "  NOT EXISTS (SELECT 1 FROM refs j "
                "    WHERE j.ref_id = r.job_ref_id "
                "    AND j.retired_at IS NULL) "
                "  OR EXISTS ("
                "  SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
                "  WHERE rt.ref_id = r.job_ref_id "
                "    AND t.namespace = 'STATUS' "
                "    AND t.value = ANY(%s) "
                "    AND (rt.expires_at IS NULL OR rt.expires_at > now())"
                ")) RETURNING r.id",
                (cache_key, ["succeeded", "failed", "cancelled"]),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def struct_md_mints_today(self, *, conn: Connection | None = None) -> int:
        """``struct_md`` mints since UTC midnight — the
        ``PRECIS_STRUCT_MD_DAILY`` cap's count. Dedupe-collapsed rows
        (``params->>'dedupe'`` set) are excluded — they never queued
        compute. ``conn`` runs the count inside the caller's mint-lock
        transaction."""
        with self.pool.connection() if conn is None else nullcontext(conn) as c:
            row = c.execute(
                "SELECT count(*) FROM struct_md_runs "
                "WHERE created_at >= "
                "  date_trunc('day', now() AT TIME ZONE 'UTC') "
                "  AT TIME ZONE 'UTC' "
                "AND params->>'dedupe' IS NULL",
            ).fetchone()
        return int(row[0]) if row else 0

    # -- delete ----------------------------------------------------------
    def structure_delete(self, ref_id: int) -> int:
        """Soft-delete a design: ref deleted, atoms/bonds retired, card dropped."""
        ver = self.structure_version(ref_id) + 1
        with self.tx() as conn:
            conn.execute(
                "UPDATE refs SET retired_at = now() "
                "WHERE ref_id = %s AND kind = 'structure' AND retired_at IS NULL",
                (ref_id,),
            )
            n = conn.execute(
                "UPDATE struct_atoms SET retired_version = %s "
                "WHERE ref_id = %s AND retired_version IS NULL",
                (ver, ref_id),
            ).rowcount
            conn.execute(
                "UPDATE struct_bonds SET retired_version = %s "
                "WHERE ref_id = %s AND retired_version IS NULL",
                (ver, ref_id),
            )
            conn.execute(
                "DELETE FROM chunks WHERE ref_id = %s AND chunk_kind = 'card_combined'",
                (ref_id,),
            )
        return int(n)
