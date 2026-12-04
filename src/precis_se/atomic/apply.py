"""The op walker that knows about the store-aware ops.

``precis_se.ops.apply_ops`` is pure by design — it never reads or writes
the store — but a handful of ops need it: ``bind_structure``/
``unbind_structure``/``generate`` (the atomic mode's 3, the source
``structure`` design has to exist / a generated one has to be minted) and
``realize`` (se-print-implementer.md — mints a ``cad`` design, the first
non-atomic op to create another kind's ref). So they are intercepted
*here*, before ``apply_ops`` ever sees them, and ``put``/``edit`` walk
their ops list through this function instead: the ``import_fragment``
precedent (``precis.handlers.structure::_apply_ops_with_imports``),
transferred from ``precis_nm.handler._apply_ops_with_bindings`` by the
nm→se merge (docs/backlog/nm-se-merge.md) and reused by ``realize``
rather than duplicated, since the store-write-deferred shape
(:mod:`precis_se.atomic.generate`'s "orphan on partial failure" reasoning)
is identical for both.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from precis.errors import BadInput, Unsupported
from precis.utils.units import op_notes_scope
from precis_se.atomic.bind import bind_structure, unbind_structure
from precis_se.atomic.generate import (
    PendingGenerate,
    PendingRealizeChain,
    finish_generate,
    finish_realize_chain,
    prepare_generate,
    prepare_realize_chain,
)
from precis_se.atomic.join import PendingJoin, finish_join, prepare_join
from precis_se.atomic.vocab import check_dof_axis_ports
from precis_se.chain.fold import op_fold_layout
from precis_se.chain.protocol import op_make_steps
from precis_se.chain.relax import op_relax_chain
from precis_se.datums import snapshot_measure_datums, stamp_region_pins
from precis_se.enclosure.se_op import (
    PendingEnclosure,
    finish_enclosure_box,
    prepare_enclosure_box,
)
from precis_se.flatpack.se_op import (
    PendingFlatpack,
    finish_flatpack_box,
    prepare_flatpack_box,
)
from precis_se.manufacture import ManufactureRequest, prepare_manufacture
from precis_se.mold import PendingMold, finish_mold, prepare_mold
from precis_se.ops import OpError, SeTree, apply_ops, known_ops
from precis_se.persist import structure_scene_resolver, structure_version_resolver
from precis_se.pocket_realize import PocketRealizeRequest
from precis_se.properties import pocket_spec
from precis_se.properties.measurand import measurand_resolver
from precis_se.realize import PendingRealize, finish_realize, prepare_realize
from precis_se.simp_bridge import SimpRequest, prepare_simp
from precis_se.state_arg import resolve_state_arg

if TYPE_CHECKING:  # pragma: no cover - typing only
    from precis.store import Store

#: ``realize`` strategies. ``analytic`` (the default) is the envelope seed
#: (:mod:`precis_se.realize`); ``simp`` is the enqueued topology solve
#: (:mod:`precis_se.simp_bridge`); ``manufacture`` is the print-in-place
#: fuse of a manufacture print group (:mod:`precis_se.manufacture`) —
#: inline when small, enqueued otherwise.
REALIZE_STRATEGIES = ("analytic", "simp", "manufacture")

#: What ``pending_jobs`` carries: one entry per realize op the handler
#: runs or enqueues after its own save commits.
PendingJob = SimpRequest | ManufactureRequest | PocketRealizeRequest

#: The store-aware ops intercepted in :func:`apply_ops_with_atomic` — they
#: never reach :func:`precis_se.ops.apply_ops`, so
#: :func:`precis_se.ops.known_ops` (the pure ops table) can't see them on
#: its own. Named here, once, as the single source (with ``known_ops()``)
#: both the real dispatch below and the unknown-op error's roster read from
#: (gripe 334767: the roster used to come from ``known_ops()`` alone,
#: silently omitting these from what was actually accepted).
HANDLER_LEVEL_OPS = (
    "bind_structure",
    "unbind_structure",
    "generate",
    "join",
    "realize",
    # The nucleic-acid settle (:mod:`precis_se.chain`): handler-level
    # because it spends compute AND reads the store — a helix's hinge
    # stiffness comes from a ``material`` persistence-length row when the
    # design has one (:mod:`precis_se.chain.relax`).
    "relax_chain",
    # The ViennaRNA fold (same item): handler-level because it needs the
    # optional ``[chain]`` extra and spends O(n³) compute on scaffold-length
    # input (:mod:`precis_se.chain.fold`).
    "fold_layout",
    # Atoms for a region of a helix (:mod:`precis_se.chain.atoms`):
    # store-write-deferred like ``generate`` (it mints a ``structure`` and
    # binds the segment child), and store-read for the slug preflight.
    "realize_chain",
    # A state machine's transitions as an ordered ``make`` tree
    # (:mod:`precis_se.chain.protocol`): store-read (transitions) and a
    # write to another kind, never deferred.
    "make_steps",
    # The flat-pack box generator (:mod:`precis_se.flatpack.se_op`,
    # me694692 build 3): mints one
    # cad design per panel under ``<design>-<panel>`` slugs — store-write
    # deferred like ``realize`` — and hands its ``Flatpack.params`` back
    # through ``flatpack_params`` for the handler's ``meta['flatpack']``
    # home.
    "flatpack_box",
    # Two assembled CAD parts, deferred until the batch validates.
    "enclosure_box",
    # A molecule's painted surface inverted into a pocket spec
    # (:mod:`precis_se.properties.pocket_spec`, spec me629031
    # slice 2b): store-read for the bound structures, GFN2 for the ESP
    # — it emits add_pocket/add_measure through the pure paths.
    "pocket_from_molecule",
    # The realize loop's pick → join → check ranking
    # (:mod:`precis_se.pocket_realize`, spec me629033):
    # store-read for the candidate structures, GFN2 for the join — it
    # writes nothing, its answer is the echoed ranking.
    "pocket_realize",
    # The catpath TOF → wall-rate-constant binding
    # (:mod:`precis_se.wall_rate`, se-multiphysics.md slice 1): store-read
    # for the quest's trusted solve record, then an add/set_measure
    # through the pure path.
    "wall_rate",
    # The mold op (:mod:`precis_se.mold`, se-cylinder-wrap-mold slice 3):
    # cuts one cad mold piece per pull from a molded part — store-write
    # deferred like ``realize`` (it mints ``<design>-<part>-mold-<j>`` cad
    # designs), store-read for the part geometry, and refuses a layout
    # slice 2 finds undercut for.
    "mold",
)


def all_op_names() -> frozenset[str]:
    """Every op name ``put``/``edit`` accept — the pure table
    (:func:`precis_se.ops.known_ops`) unioned with
    :data:`HANDLER_LEVEL_OPS`. One source for both the real dispatch and
    every unknown-op error's roster, so the two can never drift."""
    return known_ops() | set(HANDLER_LEVEL_OPS)


def apply_ops_with_atomic(
    store: Store,
    tree: SeTree,
    ops: list[dict[str, Any]],
    *,
    design_slug: str,
    pending_jobs: list[PendingJob] | None = None,
    flatpack_params: list[dict[str, Any]] | None = None,
) -> str | None:
    """Walk ``ops`` in order, applying the store-aware ops here (the
    atomic mode's 3, ``realize``, ``relax_chain`` and ``fold_layout``) and
    everything else through the
    ordinary :func:`precis_se.ops.apply_ops`, one op at a time — so a
    ``bind_structure``/``generate``/``realize`` sharing a call with an
    earlier ``add_block``/``add_port`` sees exactly what that op already
    placed. ``design_slug`` (the se design's own slug) names every
    ``generate``-minted structure design and every ``realize``-minted cad
    design — threaded through rather than read off the handler because
    ``put`` knows it before the ref exists (a fresh design has no row to
    read it back from).

    **``generate``/``realize`` are store-write-deferred, everything else
    isn't.** ``bind_structure``/``unbind_structure`` only ever mutate the
    in-memory ``tree`` (their store use is read-only), so a later op's
    failure never strands a partial write from either — the caller's own
    ``persist.save_tree`` is the only commit either is part of.
    ``generate``/``realize`` are different: each mints a brand-new design
    of another kind (``structure`` / ``cad``) and its own
    ``structure_save``/``cad_save`` commits on its own, so both run in two
    halves (:mod:`precis_se.atomic.generate`'s module docstring,
    :mod:`precis_se.realize`'s) and every deferred write only happens in
    the loop below, after the entire ops list has validated with no
    exception.

    **Unknown-op roster** (gripe 334767): every op name is checked up
    front against :func:`all_op_names`, the same union the loop below
    dispatches through, so an op name matching neither group is rejected
    here, by name, with the FULL roster — rather than falling through to
    ``apply_ops``'s own ``OpError``, whose roster only ever sees the pure
    table.

    **``add_block``'s ``dof`` axis_ports check is deferred** (gripe
    334765): :func:`precis_se.ops._op_add_block` vets a ``dof``'s SHAPE
    eagerly and rolls the block back out on failure, but a just-minted
    block never has any ports of its own yet — any ``add_port`` for it
    necessarily comes *later* in the same list — so the PORT-existence
    half (:func:`precis_se.atomic.vocab.check_dof_axis_ports`) can only run
    once the whole list has been walked. The check after the main loop
    skips a block a *later* op already removed or ``clear_dof``'d (the same
    "never re-validate something a later op already undid" rule
    ``finish_generate`` follows for its own deferred half).

    **``realize(strategy='simp'|'manufacture')`` is validated here and
    run/enqueued by the caller** (me695531
    slice 4 bridge): :func:`precis_se.simp_bridge.prepare_simp` /
    :func:`precis_se.manufacture.prepare_manufacture` run the op's whole
    refusal set against the in-memory tree, and the resulting request
    (:data:`PendingJob`) is appended to ``pending_jobs`` — the handler
    enqueues one ``se_simp``/``se_manufacture`` job per entry (or, for a
    small manufacture group, fuses inline) *after* its own ``save_tree``
    commits, so the run's ``load_tree`` sees exactly the tree this call
    wrote (a job enqueued mid-walk could run against the previous save).
    The block itself is untouched until the run binds it. A caller that
    passes no ``pending_jobs`` list refuses the strategy rather than
    dropping the request on the floor.

    **``flatpack_box`` is store-write-deferred like ``realize``**
    (:mod:`precis_se.flatpack.se_op`): it mints/replaces one ``cad``
    design per panel under ``<design>-<panel>`` slugs in the finisher
    loop, and hands its ``Flatpack.params`` back through the
    ``flatpack_params`` out-list — the caller merges the last entry into
    ``refs.meta['flatpack']``, the params home ``view='cut'`` and the
    flat-pack checks regenerate from. A caller with no such list refuses
    the op rather than dropping the params on the floor.

    **``enclosure_box`` also defers its two CAD saves** until the ops and
    DOF checks pass. Its generator params live in each part's CAD metadata,
    so it needs no handler metadata out-list.

    Returns a compact echo of every atomic store-aware op (for the caller's
    response), or ``None`` when there were none."""
    roster = all_op_names()
    if tree.measurands is None:
        # ``measurand=`` on add_measure/set_measure/add_pocket resolves
        # through the taxonomy — the one store read the pure measure ops
        # need, wired the ``tree.foreign`` way.
        tree.measurands = measurand_resolver(store)
    if tree.structures is None:
        # Region resolution (atoms:/sites:/mpatch:) and the wall-side
        # computers read the bound structure through this resolver.
        tree.structures = structure_scene_resolver(store)
    if tree.materials is None:
        # The flow adapter's fluid= reads material property rows through
        # this resolver (se-multiphysics.md slice 1).
        from precis_se.persist import material_resolver

        tree.materials = material_resolver(store)
    # Baseline for the post-walk pin stamp: which atoms:/sites: measures
    # this call writes (:func:`precis_se.datums.stamp_region_pins`).
    datums_before = snapshot_measure_datums(tree)
    echoes: list[str] = []
    pending_generates: list[PendingGenerate] = []
    pending_joins: list[PendingJoin] = []
    pending_realizes: list[PendingRealize] = []
    pending_molds: list[PendingMold] = []
    pending_chain_realizes: list[PendingRealizeChain] = []
    pending_flatpacks: list[PendingFlatpack] = []
    pending_enclosures: list[PendingEnclosure] = []
    flatpack_last_ids: set[str] | None = None
    pending_dof_checks: list[str] = []
    # Echo on write: ``op_notes`` is bound for the whole walk, so a
    # store-aware op that fans out into pure ops (``generate``'s inner
    # ``apply_ops`` calls, ``prepare_join``'s port ops) echoes its
    # ingested quantities to the same list — the ``continue``-branch
    # pattern means each op's notes are flushed at the TOP of the next
    # iteration, which lands them right after that op's own echo lines.
    op_notes: list[str] = []
    with op_notes_scope(op_notes):
        for op in ops:
            if not isinstance(op, dict) or "op" not in op:
                raise BadInput(f"op missing 'op' key: {op!r}")
            echoes.extend(op_notes)
            op_notes.clear()
            name = op["op"]
            if name not in roster:
                raise BadInput(
                    f"unknown op: {name!r}; known: {', '.join(sorted(roster))}"
                )
            if name == "bind_structure":
                echoes.append(bind_structure(store, tree, op))
                continue
            if name == "unbind_structure":
                echoes.append(unbind_structure(tree, op))
                continue
            if name == "generate":
                echo, pending = prepare_generate(store, tree, op, design_slug)
                echoes.append(echo)
                if pending is not None:  # dry-run blocks mint nothing
                    pending_generates.append(pending)
                continue
            if name == "join":
                if op.get("dry_run"):
                    raise BadInput(
                        "join dry_run writes nothing, so it runs alone in its own "
                        'create {"path": "se/edit"} call — not mixed with other ops or in a put'
                    )
                echo, join_pending = prepare_join(
                    store, tree, op, design_slug, pending_joins=pending_joins
                )
                echoes.append(echo)
                if join_pending is not None:
                    pending_joins.append(join_pending)
                continue
            if name == "relax_chain":
                # Store-read but NOT store-write-deferred: the settle only ever
                # mutates the in-memory tree (poses + the domain rows' loop
                # curves), so the caller's own ``save_tree`` is the one commit it
                # is part of — one revision per call, like the pure ops.
                # ``state={block: state name}`` makes it a station settle
                # (se-walker-light-protocol): resolved here against the SAVED
                # design's declared states — the one place this dispatch has
                # the store and the slug — through the same resolver the
                # handler's ``args.state`` uses, so both refuse alike.
                resolved = None
                if op.get("state") is not None:
                    ref = store.get_ref(kind="se", id=design_slug)
                    if ref is None:
                        raise BadInput(
                            "relax_chain: state={...} needs a SAVED design with "
                            "declared states — put the design (and declare_states/"
                            "declare_stations) first, then edit it with the settle"
                        )
                    resolved = resolve_state_arg(
                        store, ref.id, tree, op["state"], what="relax_chain state"
                    )
                try:
                    echoes.append(op_relax_chain(store, tree, op, state=resolved))
                except OpError as exc:
                    raise BadInput(str(exc)) from exc
                continue
            if name == "make_steps":
                echoes.append(op_make_steps(store, tree, op, design_slug))
                continue
            if name == "fold_layout":
                # Store-free, but handler-level: it needs the optional ``[chain]``
                # extra (``Unsupported`` when absent — a missing dependency is not
                # a bad op, so that one passes straight through) and it spends
                # O(n³) compute, which is why it is never auto-applied.
                try:
                    echoes.append(op_fold_layout(tree, op))
                except OpError as exc:
                    raise BadInput(str(exc)) from exc
                continue
            if name == "realize":
                strategy = str(op.get("strategy") or "analytic").strip().lower()
                if strategy not in REALIZE_STRATEGIES:
                    raise BadInput(
                        f"realize: unknown strategy {strategy!r}; known: "
                        f"{', '.join(REALIZE_STRATEGIES)}"
                    )
                if strategy in ("simp", "manufacture"):
                    if pending_jobs is None:
                        raise BadInput(
                            f"realize(strategy={strategy!r}) needs a caller that can "
                            "run or enqueue the job (put/edit on the se kind: `se/put`, `se/edit`)"
                        )
                    request: PendingJob
                    try:
                        if strategy == "simp":
                            echo, request = prepare_simp(
                                tree, op, cad_store_reader=store
                            )
                        else:
                            echo, request = prepare_manufacture(
                                tree, op, cad_store_reader=store
                            )
                    except OpError as exc:
                        # SimpBridgeError's `next` (gr495400: the refusal
                        # names the round that stays connected) survives as
                        # the BadInput's next=; other refusals carry none.
                        raise BadInput(
                            str(exc), next=getattr(exc, "next", None)
                        ) from exc
                    echoes.append(echo)
                    pending_jobs.append(request)
                    continue
                try:
                    echo, realize_pending = prepare_realize(
                        store, tree, op, design_slug
                    )
                except OpError as exc:
                    raise BadInput(str(exc)) from exc
                echoes.append(echo)
                pending_realizes.append(realize_pending)
                continue
            if name == "mold":
                try:
                    echo, mold_pending = prepare_mold(store, tree, op, design_slug)
                except OpError as exc:
                    raise BadInput(str(exc), next=getattr(exc, "next", None)) from exc
                echoes.append(echo)
                pending_molds.append(mold_pending)
                continue
            if name == "realize_chain":
                # Pure over the tree here (frames, occupancy, placed loop
                # curves → atoms in the segment's frame); the structure mint
                # and the bind wait for ``finish_realize_chain`` below.
                echo, chain_pending = prepare_realize_chain(
                    store, tree, op, design_slug
                )
                echoes.append(echo)
                pending_chain_realizes.append(chain_pending)
                continue
            if name == "flatpack_box":
                if flatpack_params is None:
                    raise BadInput(
                        "flatpack_box needs a caller that records its params "
                        "home (put/edit on the se kind: `se/put`, `se/edit`)"
                    )
                try:
                    echo, flatpack_pending = prepare_flatpack_box(
                        store, tree, op, design_slug, carried_ids=flatpack_last_ids
                    )
                except OpError as exc:
                    raise BadInput(str(exc)) from exc
                echoes.append(echo)
                flatpack_params.append(dict(flatpack_pending.params))
                flatpack_last_ids = {p.block_name for p in flatpack_pending.panels}
                pending_flatpacks.append(flatpack_pending)
                continue
            if name == "enclosure_box":
                echo, enclosure_pending = prepare_enclosure_box(
                    store, tree, op, design_slug
                )
                echoes.append(echo)
                pending_enclosures.append(enclosure_pending)
                continue
            if name == "pocket_from_molecule":
                echoes.append(pocket_spec.op_pocket_from_molecule(store, tree, op))
                continue
            if name == "pocket_realize":
                from precis_se import pocket_realize as se_pocket_realize

                outcome = se_pocket_realize.op_pocket_realize(store, tree, op)
                if isinstance(outcome, PocketRealizeRequest):
                    # No GFN2 backend on this host (Q13): the relaxes go
                    # to an se_pocket_realize job on the compute lane —
                    # minted by the caller AFTER its save commits, like
                    # realize(strategy='simp'). No pending_jobs ⇒ the
                    # caller can't enqueue, so refuse rather than drop
                    # the request on the floor.
                    if pending_jobs is None:
                        raise Unsupported(
                            "pocket_realize needs GFN2 (tblite): absent "
                            "here, and this caller can't enqueue the "
                            "compute-lane job",
                            next="run it through put/edit on the se kind (`se/put`, `se/edit`)",
                        )
                    pending_jobs.append(outcome)
                    echoes.append(
                        "pocket_realize: no GFN2 backend here — the "
                        "candidate relaxes queue for the compute lane as "
                        "an se_pocket_realize job once this call commits."
                    )
                    continue
                echoes.append(outcome)
                continue
            if name == "wall_rate":
                from precis_se.wall_rate import op_wall_rate

                echoes.append(op_wall_rate(store, tree, op))
                continue
            try:
                if name == "import_trace":
                    from precis_se.chain.protein_source import resolve_trace_source

                    op = resolve_trace_source(store, op)
                apply_ops(tree, [op])
            except OpError as exc:
                raise BadInput(str(exc)) from exc
            if name == "add_block" and op.get("dof") is not None:
                block_name = str(op.get("name") or "").strip()
                if block_name:
                    pending_dof_checks.append(block_name)
    echoes.extend(op_notes)
    for pending in pending_generates:
        finish_generate(store, tree, pending)
    for join_pending in pending_joins:
        finish_join(store, tree, join_pending)
    for realize_pending in pending_realizes:
        finish_realize(store, tree, realize_pending)
    for mold_pending in pending_molds:
        finish_mold(store, tree, mold_pending)
    for chain_pending in pending_chain_realizes:
        finish_realize_chain(store, tree, chain_pending)
    for flatpack_pending in pending_flatpacks:
        finish_flatpack_box(store, tree, flatpack_pending)
    for block_name in pending_dof_checks:
        node = tree.blocks.get(block_name)
        if node is None or node.dof is None:
            continue  # a later op removed the block or cleared its dof
        try:
            check_dof_axis_ports(node, node.dof, block_name, what="add_block")
        except OpError as exc:
            raise BadInput(str(exc)) from exc
    for enclosure_pending in pending_enclosures:
        finish_enclosure_box(store, tree, enclosure_pending)
    # After the finishers: a ``generate`` in this call has bound (and saved)
    # its structure by now, so a region measure written beside it pins to
    # the version it will actually be read against. A fresh resolver — the
    # tree's own may have cached a version from before the save.
    stamp_region_pins(tree, datums_before, structure_version_resolver(store))
    return "\n".join(echoes) if echoes else None
