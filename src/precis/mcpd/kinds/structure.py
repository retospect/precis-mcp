"""precis.handlers.structure.StructureHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "structure"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "edit": {
        "turn": "workbench chat turn stamped on the revision row; only the web workbench sends it",
    }
}


class Structure(Plugin):
    """Atomistic cells and bond graphs, with probes, compute runs and exports."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['atom', 'neighborhood', 'bonds', 'find', 'validate', 'stats', 'line', 'plane', 'bonds_through_plane', 'bonds_in_sphere', 'path', 'rings', 'fragments', 'diff', 'pov', 'atoms', 'runs', 'pair', 'neb', 'md', 'electronic', 'generator', 'completion', 'completion_digest', 'markers', 'ray', 'rays', 'inspect', 'links', 'raw', 'log', 'literature', 'pathways', 'pourbaix', 'staircase', 'poscar', 'extxyz', 'cif', 'pdb'] accepted=[] skills=['atoms', 'cif', 'completion', 'electronic', 'extxyz', 'generator', 'inspect', 'literature', 'markers', 'md', 'pair', 'pathways', 'poscar', 'pourbaix', 'runs', 'staircase', 'validate']
        view: str | None = None,
        q: str | None = None,
        source: str | None = None,
        U: int | float | None = None,
        a: str | int | None = None,
        atom: str | int | None = None,
        axis: list[float] | None = None,
        b: str | int | None = None,
        center: str | int | list[float] | None = None,
        config_id: str | int | None = None,
        cursor: str | None = None,
        dir: list[float] | str | None = None,
        direction: list[float] | str | None = None,
        element: str | None = None,
        events: list[str] | str | None = None,
        facet: str | None = None,
        first: int | None = None,
        from_: str | int | float | None = None,
        fs: str | None = None,
        grid: int | None = None,
        length: int | float | None = None,
        limit: int | None = None,
        max_size: int | None = None,
        meta_key: str | None = None,
        method: str | None = None,
        n: list[float] | str | None = None,
        name: str | None = None,
        nominal: int | float | None = None,
        normal: list[float] | str | None = None,
        origin: list[float] | str | None = None,
        other: str | None = None,
        pH: int | float | None = None,
        pitch: int | float | None = None,
        point: list[float] | str | None = None,
        probe: str | None = None,
        profile_samples: int | None = None,
        args_q: str | None = None,
        radii: dict[str, float] | None = None,
        radius: int | float | None = None,
        ratio: int | float | None = None,
        reach: int | float | None = None,
        run: int | str | None = None,
        support: str | int | list[str | int] | None = None,
        surface_composition: str | None = None,
        target: str | None = None,
        thickness: int | float | None = None,
        to: str | int | None = None,
        trajectory: bool | None = None,
        undercoordinated: bool | None = None,
        vs: str | None = None,
        with_: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a design, list designs, probe geometry or import a record.

        With no id and no source the answer is the design list; a probe view needs its named arguments.

        Args:
            id: The design slug or handle, e.g. "pd111"; omit it to list designs. With source, a record id such as "mp-1234".
            view: The read to make, e.g. "atoms": one of "atoms", "runs", "markers", "ray", "rays", "inspect", "validate", "stats", the probe views "atom", "neighborhood", "bonds", "find", "line", "plane", "bonds_through_plane", "bonds_in_sphere", "path", "rings", "fragments", "diff" and "pov", the compute views "pair", "neb", "md" and "electronic", "literature", "pathways", "pourbaix", "staircase", "generator", "completion", "completion_digest", "links", "raw", "log", or exports "poscar", "extxyz", "cif" and "pdb".
            q: With source "catalysis-hub", a record query such as an adsorbate-on-metal phrase, e.g. "NO on Pd(111)".
            source: Hydrate an external record instead of reading a stored design: "catalysis-hub", "qmof", "core-mof" or "materials-project", e.g. "catalysis-hub".
            U: With view "staircase", potential in V vs RHE, e.g. 0.9.
            a: With view "path", the first atom label, e.g. "aO1"; from_ is an alias.
            atom: With view "atom" or "neighborhood", the atom label or number, e.g. "aPd2"; with "pov", a one-atom support.
            axis: With view "inspect" and probe "ray", the ray direction as a 3-vector, e.g. [0, 0, 1].
            b: With view "path", the second atom label, e.g. "aPd2"; to is an alias.
            center: With "neighborhood", the central atom; with "bonds_in_sphere", the sphere centre as a Cartesian 3-vector, e.g. [4.2, 4.2, 6.0].
            config_id: With source, the external record id to hydrate or reuse, e.g. "mp-1234".
            cursor: With view "links", where the last page ended, e.g. "<cursor from the answer>".
            dir: With view "line", alias of direction, e.g. [0, 0, 1].
            direction: With view "line", the ray direction as a Cartesian 3-vector or comma string, e.g. [0, 0, 1].
            element: With view "find", select atoms of this element, e.g. "Pd".
            events: With inspect probe "ray", extra ray fields to merge; a list or one name, e.g. ["pi", "frame"].
            facet: With source "catalysis-hub", the surface facet filter, e.g. "111".
            first: With source "catalysis-hub", at most this many matching records, e.g. 5.
            from_: With view "path", alias of a; with view "ray", distance along the ray where the readout starts, e.g. 2.0.
            fs: With views "pair" or "diff", alias of other: the final-state design, e.g. "pd111_o_fs".
            grid: With view "inspect" probe "overlap", the sampling grid resolution, 8 through 128 (default 48), e.g. 48.
            length: With inspect probe "ray", how far to march in Å, e.g. 20.0.
            limit: With view "links", how many rows at most, e.g. 20.
            max_size: With view "rings", the largest ring size to report, e.g. 8.
            meta_key: With view "raw", show only this field of the design metadata, e.g. "last_tc".
            method: With inspect probe "thickness", the column method: "ray" or "ball", e.g. "ray".
            n: With plane views, alias of normal, e.g. [0, 0, 1].
            name: With view "ray", the stored ray's name, e.g. "axis".
            nominal: With inspect probe "thickness", nominal wall thickness in Å used to mark thick samples, e.g. 1.2.
            normal: With plane views or inspect probe "section", the plane normal as a 3-vector or comma string, e.g. [0, 0, 1].
            origin: With view "line" or inspect probe "ray", the ray origin in Cartesian Å, e.g. [0, 0, 0].
            other: With "diff" or "pair", the other design; with "electronic", the design to compare beside this one, e.g. "pd111_clean".
            pH: With view "staircase", the pH of the picked point, e.g. 7.0.
            pitch: With view "inspect", section or thickness grid pitch in Å, e.g. 0.05.
            point: With plane views, a point on the plane; with "bonds_in_sphere", alias of center; with "staircase", a "U,pH" pair, e.g. "0.9,7".
            probe: With view "inspect", which ad hoc probe to run: "ray", "section", "overlap" or "thickness", e.g. "section".
            profile_samples: With inspect probe "ray" and a beam radius, how many profile samples to take, e.g. 200.
            args_q: Legacy nested form of q for an external-source query; new calls can use q, e.g. "NO on Pd(111)".
            radii: With view "inspect", per-element van der Waals radii in Å overriding the defaults, e.g. {"C": 1.7, "H": 1.2}.
            radius: With "line", "neighborhood" or "bonds_in_sphere", the radius in Å; with inspect probe "ray", the beam radius, e.g. 3.0.
            ratio: With inspect probe "thickness", samples beyond ratio times nominal are thick, e.g. 1.5.
            reach: With view "pov", how far in Å the support reaches, e.g. 3.0.
            run: With "atom", "neb", "md" or "electronic", pin one run id; the displayed r<number> form works too, e.g. "r12".
            support: With view "pov", one atom label or a list of atom labels forming the fragment, e.g. ["aC1", "aC2"].
            surface_composition: With source "catalysis-hub", the surface metal filter, e.g. "Pd".
            target: With view "inspect", the atoms to inspect: comma-separated labels, "find:element=<El>", "pi:<id>" or a frame selector where available, e.g. "find:element=C".
            thickness: With view "plane", the slice thickness in Å, e.g. 1.0.
            to: With view "path", alias of b, e.g. "aPd2".
            trajectory: With view "md" and run, true returns the stored extXYZ frames instead of the summary.
            undercoordinated: With view "find", true selects only undercoordinated atoms.
            vs: With views "diff" or "pair", alias of other, e.g. "pd111_v0".
            with_: With inspect probe "overlap", the second atom selection to compare against target, e.g. "find:element=O".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the neighbourhood around the design instead of the page, e.g. "fisheye".

        Returns:
            The design list, one design's overview or atoms, the requested probe, run table, export text, or the hydrated record's id and citation.

        Example:
            get {"path": "structure/get", "id": "pd111", "view": "atoms"}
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
        """Find atomistic designs by the intent written on their summary cards.

        Args:
            q: Required intent or keyword text, e.g. "OH on Pd(111)".
            mode: Search mode: hybrid, lexical, semantic or verbatim.
            page_size: How many results at most, default 20, e.g. 10.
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
            Rows with the structure handle, design slug, title and generator summary.

        Example:
            search {"q": "OH on Pd(111)", "t": "structure"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["rerun", "neb", "md", "analyze", "trust", "tc"] | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        normalize: bool | None = None,
        bond_cutoff: int | float | None = None,
        bonds: list[dict[str, str]] | None = None,
        cell: dict[str, Any] | None = None,
        cif: str | None = None,
        cif_url: str | None = None,
        config_id: str | int | None = None,
        derive_from: str | int | None = None,
        description: str | None = None,
        dft: dict[str, Any] | None = None,
        dopant: list[str] | None = None,
        extxyz: str | None = None,
        fidelity: str | None = None,
        final: str | None = None,
        fmax: int | float | None = None,
        friction_per_fs: int | float | None = None,
        fs: str | None = None,
        i2: dict[str, Any] | None = None,
        images: int | None = None,
        max_steps: int | None = None,
        model: str | None = None,
        n_ef: int | float | None = None,
        note: str | None = None,
        omega_log: int | float | None = None,
        ops: list[dict[str, Any]] | None = None,
        optimizer: str | None = None,
        parent_id: str | int | None = None,
        path_seeds: int | None = None,
        rdf_nbins: int | None = None,
        rdf_rmax_A: int | float | None = None,
        requested_by: str | int | None = None,
        retries: int | None = None,
        seed: int | None = None,
        seeds: list[int] | None = None,
        source: str | None = None,
        stamp: dict[str, Any] | None = None,
        steps: int | None = None,
        surface: list[str] | None = None,
        temperature_k: int | float | None = None,
        tether: bool | None = None,
        theta_d: int | float | None = None,
        tier: str | None = None,
        timestep_fs: int | float | None = None,
        traj_every: int | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create, replace, import or branch a design, or start a compute mode.

        An ordinary create takes the cell and operations in text; mode chooses a compute or bookkeeping action instead.

        Args:
            id: The design slug to write, or the existing design a mode acts on, e.g. "pd111".
            mode: Compute/bookkeeping action: "rerun", "neb", "md", "analyze", "trust" or "tc"; omit it to create or replace geometry.
            text: JSON creation payload with cell and ops, e.g. "{\"cell\":{\"a\":8.4,\"b\":8.4,\"c\":24,\"pbc\":[true,true,false]},\"ops\":[]}". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: Human title for the design, e.g. "Pd(111) slab".
            normalize: True rewrites the geometry into the periodic canonical frame before saving.
            bond_cutoff: With mode "analyze", covalent-radius multiplier for bond detection, e.g. 1.3.
            bonds: With mode "analyze", named bonds for COHP, each with name, a and b selectors, e.g. [{"name": "Pd-N", "a": "el:Pd", "b": "el:N"}].
            cell: Cell object for a create when text is not used, e.g. {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]}.
            cif: CIF text to import as the design, e.g. "data_pd111; _cell_length_a 8.4".
            cif_url: URL of a CIF to import, fetched through the guarded fetch path, e.g. "https://example.invalid/pd111.cif".
            config_id: Provenance record id accompanying a CIF import, e.g. "qmof-1234".
            derive_from: Branch a new design from this parent slug or handle, e.g. "ni_co"; id must be new.
            description: Purpose text folded into the search card, e.g. "Pd(111) slab for OH adsorption screening".
            dft: With mode "analyze", DFT overrides such as functional, kpts, smearing, h or spin_polarized, e.g. {"functional": "PBE"}.
            dopant: With mode "analyze", atom selectors for the dopant set; a selector is an atom label or "el:<symbol>", e.g. ["el:Ta"].
            extxyz: Extended XYZ text to import, e.g. "2; comment; Pd 0 0 0; Pd 0 0 2".
            fidelity: With mode "md", the rung: "ml" for the machine-learned potential or "emt" for the smoke rung, e.g. "ml".
            final: With mode "neb" (required; fs is the alias), the final-state design slug or handle, e.g. "pd111_o_fs".
            fmax: With mode "neb", force convergence threshold in eV/Å, e.g. 0.05.
            friction_per_fs: With mode "md", Langevin friction per femtosecond, e.g. 0.02.
            fs: With mode "neb", alias of final, e.g. "pd111_o_fs".
            i2: With mode "tc", per-element I² overrides as one number or a [low, high] pair, e.g. {"Nb": [1.0, 2.0]}.
            images: With mode "neb", number of interior band images, e.g. 7.
            max_steps: With mode "neb", optimization steps per image at most, e.g. 300.
            model: With modes "neb" or "md", the machine-learned potential model, e.g. "mace_mp".
            n_ef: With mode "tc", density of states at the Fermi level in states/eV/atom, e.g. 1.0.
            note: With mode "tc", provenance for the inputs; also allowed by the mode-specific payload where documented, e.g. "n_ef from run r45".
            omega_log: With mode "tc", logarithmic phonon frequency in K, overriding the Debye shortcut, e.g. 210.0.
            ops: Operations for a create or derive, each an op object; not for the compute modes, e.g. [{"op": "add_atom", "element": "Pd", "frac": [0, 0, 0.2]}].
            optimizer: With mode "neb", the optimizer name, e.g. "bfgs".
            parent_id: Todo id that requested the compute; legacy alias of requested_by, e.g. 4821.
            path_seeds: With mode "neb", number of starting-path seeds, e.g. 2.
            rdf_nbins: With mode "md", number of radial-distribution bins, e.g. 60.
            rdf_rmax_A: With mode "md", radial-distribution maximum in Å, e.g. 6.0.
            requested_by: Live todo id to link and unblock when the compute finishes, e.g. 4821.
            retries: With mode "neb", retry count after the first attempt, e.g. 1.
            seed: With mode "md", velocity random seed, e.g. 42.
            seeds: With mode "rerun", seed ids this evaluation runs, e.g. [1, 2].
            source: Provenance source accompanying a CIF import, e.g. "core-mof".
            stamp: With mode "trust", one trust correction object with a bool or null value plus reason and optional evidence, e.g. {"barrier_trusted": False, "reason": "gate failed", "evidence": "pw339066"}.
            steps: With mode "md", number of integration steps, 1 through 50000, e.g. 1000.
            surface: With mode "analyze", atom selectors for the surface set, e.g. ["el:Pd"].
            temperature_k: With mode "md", thermostat temperature in K, above 0 through 2000, e.g. 300.
            tether: With mode "neb", whether the autocatpath tether is on.
            theta_d: With mode "tc", Debye temperature in K, e.g. 275.
            tier: With mode "rerun", rung override: "screening", "neb" or "verify", e.g. "screening".
            timestep_fs: With mode "md", integration timestep in fs, above 0 through 5, e.g. 1.0.
            traj_every: With mode "md", store one trajectory frame every this many steps, e.g. 10.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created or updated design overview, a queued job/run id for compute modes, or the correction receipt for trust and Tc.

        Example:
            create {"path": "structure/put", "id": "ni_co_mn", "derive_from": "ni_co", "ops": [{"op": "set_element", "atom": "aNi14", "element": "Mn"}]}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        ops: list[dict[str, Any]] | None = None,
        text: str | dict[str, str] | None = None,
        dry_run: bool | str | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Apply structure operations to one existing design.

        The operations are graph/geometry edits; a terminal relax operation can run inline or queue a compute job.

        Args:
            id: The design slug or handle; a list is refused because each design needs its own transaction, e.g. "pd111".
            ops: Operations to apply, each an op object, e.g. [{"op": "add_atom_site", "element": "O", "site": {"type": "top", "anchors": ["aPd2"]}}].
            text: JSON payload carrying ops when ops is not passed directly, e.g. "{\"ops\":[{\"op\":\"vacancy\",\"atom\":\"aO1\"}]}". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            dry_run: True previews the post-edit overview without saving or running a relax, e.g. true.
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The edited design overview, a dry-run preview, or a queued relax job id with the run to poll.

        Example:
            create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "add_atom_site", "element": "O", "site": {"type": "top", "anchors": ["aPd2"]}}]}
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
        """Soft-retire one structure design.

        Args:
            id: The design slug or handle, e.g. "pd111".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation naming the retired design and how many atoms it held.

        Example:
            destroy {"path": "structure/delete", "id": "pd111"}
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
        note: str | None = None,
    ) -> str:
        """Link a structure to another ref, or remove that link.

        Use rel "derived-from" for lineage, "cites" with a paper target for design provenance, or "parent" for folder placement.

        Args:
            id: The design slug or handle, e.g. "pd111_cu".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: Target as kind:id or a handle, e.g. "paper:yaghi-2023".
            rel: Registered relation slug, e.g. "cites".
            note: Add-only rationale stored on the link and shown in provenance, e.g. "Cu lowered the scission barrier in this paper".

        Returns:
            Counts of links added and removed, plus any relation proposal.

        Example:
            create {"path": "structure/link", "id": "pd111_cu", "target": "paper:yaghi-2023", "rel": "cites", "note": "motivated the Cu dopant"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
