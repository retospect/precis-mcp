"""``precis_geom`` — the script-side geometry core of a structure workspace.

The ``precis-geom`` wheel (``packaging/geom``) is what a workspace script
imports inside the ``--network none`` sandbox: the external ``hexfold``
dependency (the atomic builder), ``precis.cad`` /
``precis.structsolve`` / ``precis.structure`` (the macro side), and this
package — the pieces that are *the script's own surface*:

- :mod:`precis_geom.trace` — the construction trace: ``@traced`` on every
  public primitive pushes a frame; ``precis_ws.out`` dumps it to
  ``out/trace.json`` (``precis_geom.trace_schema`` is the wire format both
  the writer and the importer share). Schema 3 retains schema 1/2 readers
  and adds inclusive frame timing, bounded return digests joinable to input
  digests, and folded argument/return summaries. Timing stays out of semantic
  diffs; sampled user frames measure only their observed interval because
  tracing every Python return would impose a profiling hook on all calls.
  Arguments and returns share a 256-value, depth-16, 4096-byte digest budget;
  stored content hashes bypass traversal. Capped samples are marked explicitly
  because they cannot prove equality of unseen content. This bounds repeated
  capture of nested geometry without breaking producer/consumer joins.
  PCB parts/nets carry run-local maker stamps and primitive creation counts;
  stamps stay outside the authored batch so tracing cannot change its bytes.
- :mod:`precis_geom.pcb` — the PCB workspace builder. Routing-layer/net
  assignments use ``Board.plane_assignment`` and serialize as ``planes``;
  keeping them separate from ``Board.plane`` pour features prevents a
  batch-to-script round trip from inventing copper geometry.
- :mod:`precis_geom.out` — the dev-loop ``out/`` writer: a scratch script
  on the host records blocks/instances/connects and gets the same
  ``manifest.json`` + ``trace.json`` + ``blocks/…`` tree the importer
  reads (dev-loop-scratch spec D0). Its extxyz / ``.bonds.json`` bytes
  come from :mod:`precis_geom.extxyz` — the canonical write side of the
  importer's geometry format, duck-typed on the scene protocol so this
  package never imports ``precis``.
- ``precis_geom.assembly`` (``pga``) — the one assembly implementation
  scripts and MCP ops share (slice 2a). Transforms record touches while
  retaining creator stamps, so frame selection still reaches the source.
  Fusion retains source/placement makers; coincident atoms and duplicate
  bonds use the earliest copy's representative rather than a tile stamp.
- :mod:`precis_geom.steps` — the build-step cache (molecular-workspace-code
  slice 0): ``@steps.step`` memoises a pure function returning a ``Geom``,
  a cad ``SceneSpec`` or a pcb ``Board`` under ``sha256(name, params,
  parent step keys, version, function source)``; ``scratch/cache/`` on the
  host (LRU, 2 GB), in-process on the sandbox lane. A hit grafts the
  stored trace subtree under the live step frame and remaps every
  ``maker``; ``steps.load/ls/recipe/clear`` read it back;
  ``steps.report`` and ``steps.next_build`` read the run's log.
- :mod:`precis_geom.inspect` (``pg.inspect``) — ``ray`` / ``section`` /
  ``overlap`` / ``thickness`` of a :class:`Geom` at either scale (vdW
  spheres for atomic, the folded SDF for macro), SI metres, plain-data
  results a script can assert on (molecular-workspace-code slice 6).
- :mod:`precis_geom.pcb_motifs` — the stdlib netlist motif registry called
  by ``Board.check()``. Each ``Motif`` declares eligibility and a check
  returning the existing ``CheckFinding`` shape: LED current limiting,
  buck SW/inductor/output and FB divider, and LDO input/output capacitors.
  Pin functions override semantic pin labels; unclassified parts are
  ineligible. The buck divider identifies its output independently of the
  inductor, so moving the inductor to another power rail is detectable.
  Fixed-output bucks may sense the inductor's output net directly at FB.
  Passive roles or conventional R/C/L designators identify bridges; every
  distinct-net terminal pair is a bridge for multi-terminal passives because
  the builder has no internal winding/network map. No catalog, server,
  placement or copper is needed.
- :mod:`precis_geom.flow` — the DB-free cad solid → thin-gap ``Domain``
  adapter, and :mod:`precis_geom.physics` — ``evaluate(shape, physics,
  spec, *, seed, cells)``, the toolkit's one physics call (flow first;
  se-flow-kernel slice 4a). Both are numpy/``precis_flow`` code.
- :mod:`precis_geom.optimize` — stdlib Metropolis annealing over caller-owned
  moves, snapshots, energy, schedule and RNG; domain-specific proposals stay
  with the script (se-flow-kernel slice 4b).
- :mod:`precis_geom.design` — the editable design *recipe*: a ``Recipe`` is a
  feature graph (``Feature`` nodes with stable, never-reused ids over a DAG)
  the optimiser edits, snapshots and restores. Nested parameter values are
  copied at edit, read and transaction boundaries so aliases cannot bypass
  pinning or corrupt rollback. Built geometry is a pure function of the recipe
  (se-flow-kernel slice 4b §Design representation item 1).
  ``build(recipe) -> Built`` runs each feature as a ``FEATURE_OPS`` step over
  :mod:`precis_geom.steps` (group members as leaves under one ``combine``),
  giving the ``SceneSpec``, its ``steps.shape_sha`` and ``Built.solid()`` for
  ``evaluate``; the region-change report is still to come.
- :mod:`precis_geom.params` — named, bounded parameters (``Space`` of
  ``Continuous``/``Integer``/``Boolean`` dims) for continuous optimisers: a
  ``Space`` samples/clips/validates a frozen ``Params`` point and applies its
  ``bindings`` to a recipe through ``recipe.modify`` (se-flow-kernel slice 4b
  §Design representation item 3). ``Params`` is keyed as a step argument by
  :func:`precis_geom.steps._pcanon`.

hexfold's source belongs to its own distribution. This wheel supplies
``precis_diag`` for its explicit ``diag``/``probe`` host imports and
``precis_geom.trace`` for optional construction traces. An offline sandbox
needs the dependency wheels staged before installation; see the install
requirements in ``packaging/geom/README.md``.

The runnable dev-loop recipe — the PCB path and the ``hexfold
prism_tube`` → ``pga.geom`` → ``out.block`` atomic path — is
``packaging/geom/README.md`` (§"Build an atomic structure (hexfold)"
for the atomic side).

Stdlib only in this ``__init__``: anything heavier lives in submodules
or the wheel's other packages.
Import alias convention (spec §Core design): ``import precis_geom as pg``.

The package path is extended (:func:`pkgutil.extend_path`) so a separate
distribution can contribute modules to it: ``precis-pcb`` ships
``precis_geom/pcb.py`` (the ``Board`` builder), ``pcb_motifs``,
``pcb_region`` and ``pcb_shape`` this way, since the pcb kind left
precis-mcp. :mod:`precis_geom._board` is the only code here that reaches for
them, through ``sys.modules`` or a named import.
"""

from pkgutil import extend_path

__path__ = extend_path(__path__, __name__)

__version__ = "0.1.0"
