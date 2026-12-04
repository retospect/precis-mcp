---
id: precis-se-print-help
family: se
title: precis — turning a block into a printed part (realize, build orientation, process DRC, STL/3MF)
summary: mint a block's first cad implementation (realize — the envelope seed, or strategy='simp' for an enqueued topology solve bound back as a field leaf), let view='print' pick and pin a build orientation, read the process-DRC findings (overhang, bridge, bed contact, undersize hole, thin feature, load vs layer), write the STL/3MF a slicer opens, print a whole assembly as a fit-test model (a print group with intent='model' — one frame, one 3MF, bought parts as catalog stand-ins) or as the real print-in-place part (intent='manufacture' + realize(strategy='manufacture') — rigid members fused, DOF joints gapped, bought parts as cavities with a pause height, fasteners elided), and read view='fab' for the whole design's fabrication plan across every source
answers:
  - how do I print a block I've designed in se?
  - how do I turn an abstract requirements block into something I can export?
  - how do I let a topology solver (SIMP) shape a printed member from its loads?
  - which way up should this part print, and can I pick it myself?
  - why does view='print' say a block is unrealized?
  - what does abstract_joint mean, and how do I clear it?
  - how do I get an STL or 3MF out of an se design?
  - how do I see everything a design needs to be fabricated, not just the printed parts?
  - how do I print a whole assembly as one fit-test model, screws and bearings included?
  - what is a print group, and where does intent='model' go?
  - how do I print a hinge or a linkage in place, as one job, with the pin already inside?
  - what do gap=, fit= and blend= mean on realize(strategy='manufacture'), and why is a fastener missing from the export?
applies-to: se/get, se/edit; read precis-se-help first for the op grammar; precis-se-fasten-help for the screw stack a printed member's holes come from
status: active
tags: workflow, design
kinds: se
---

# precis-se-print-help — realize → print → fab

An `se` block as authored is an **abstract requirements block** — an
envelope, ports, joints as class × mechanism. Printing needs its
**implementation**: a bound `cad` design plus real hardware where a joint
names one. `realize` mints the cad half; `view='print'` runs the process
check and writes the file; `view='fab'` is the whole design's index, not
just the printed parts.

Read `precis-se-help` first for the op grammar. Everything below is
`create {"path": "se/edit", "id": "<id>", "ops": []}` unless it says otherwise.

## 1 — realize the block

```python
create {"path": "se/edit", "id": "switch1", "ops": [{"op": "realize", "block": "hub", "mode": "fdm/pla"}]}
```

Mints a stored `cad` design seeded from the block's own effective
envelope as its one solid (the block's local frame, identity pose), named
`<design>-<block>` (a name collision takes a numeric suffix, reported
back), then `set_binding(kind='cad', ...)` + `set_mode(mode)` on the
block. Deterministic — no LLM guessing, the seed only; refine the geometry
afterward through the normal `cad` edit path.

Refused on a block that is already bound (`set_binding(clear=true)`
first) or has no envelope (`set_envelope` first). An array/template
member realizes through its own template — one implementation per
template, the same way instancing already works. **`realize` never mints
fasteners** — a `screw`/`bearing`/`magnet`/`adhesive`/`rivet`/`pin`/
`cable`/`tensioner` connect naming
no real hardware yet stays an `abstract_joint` finding (below); which
screw to buy is a design decision, not something this op guesses.

## 1b — `realize(strategy='simp')`: solve the material instead of seeding it

```python
create {"path": "se/edit", "id": "switch1", "ops": [{"op": "add_block", "name": "fork", "envelope": "box:w0.03d0.03h0.15"}, {"op": "add_port", "block": "fork", "name": "axle", "pose": [0, 0, 0]}, {"op": "set_mode", "block": "fork", "mode": "fdm/pla"}, {"op": "set_load", "block": "fork", "force": [0, 0, -40], "fixed": true}, {"op": "realize", "block": "fork", "mode": "fdm/pla", "strategy": "simp", "pitch": 0.001, "volfrac": 0.35, "load_at": "z+", "fixed_at": "axle", "build_dir": "z+", "close": 0.002, "max_iter": 80}]}
```

A SIMP topology solve over the block's envelope (its keep-in, voxelised
in the block frame at `pitch=` metres): `objectives.force` becomes the
load, `objectives.fixed` the support, and the density comes back as a
NEW cad design rooted at a sampled-field leaf (`field:<sha>`), which the
block is bound to — from there it is ordinary geometry (`cut` bores,
`add` seats, export). The op only **validates and enqueues** an
`se_simp` job (the response carries the job handle; the block reads
`unrealized` until it lands, minutes at a real pitch). Args:

- `pitch=` m — required while the house `simp_pitch` capability is null
  (it is, in every fdm row; a `set_process_override(field='simp_pitch',
  value=<mm>)` on the block also satisfies it). Elements ≈ volume /
  pitch³; more than 500 000 is refused with the count.
- `volfrac=` — required, strictly inside (0, 1): the material fraction.
- `load_at=` / `fixed_at=` — required: WHERE on the block the load acts
  and the support holds. `set_load`'s vector carries no position, so name
  an envelope face (`x+`,`x-`,`y+`,`y-`,`z+`,`z-` — the force is shared
  over that face's nodes) or a port that has a pose in the block frame
  (a port without one is refused). The elements under both are passive
  solid, so a loaded face never thins to a skin.
- `annotations={'boss': <thickness>}` on a `load_at`/`fixed_at` **port**
  pins a passive solid slab that thick at the port's declared flat face
  (O5): a number in metres or a length string (`'2 mm'`). The face is
  the port's `direction`, must be exactly `±x`/`±y`/`±z`, and is a
  contract — morphology that would thin it is reverted (and reported);
  a missing or tilted direction refuses with the fix named.
- `build_dir=` — one of the six axis tokens; the AM overhang filter bakes
  it into the solve. Default: the envelope box's largest face down
  (`z+` on a tie), and the echo says which it chose.
- `round=` | `open=`/`close=` m — grid morphology after the solve
  (`open` rounds convex edges and reports every strut thinner than 2r it
  erased; `close` fills necks; `round` = both at one radius). At least
  half a pitch.
- `min_member=` m — thinnest strut: filter radius `min_member/(2·pitch)`
  elements (≥ 1.5), `pitch` above `min_member/3` refused, `round=`
  defaults to `min_member/3` (`round=0` opts out). Boundary rule: at
  `pitch == min_member/3` exactly, the filter radius is the bare
  1.5-element floor, so the solve may leave members one voxel wide; the
  default `round` then clamps to half a pitch (the largest radius a
  one-voxel member survives an `open` at), and an explicit `round=` or
  `open=` above half a pitch is refused at enqueue with that safe value
  named — before the solve, not after. Else the house
  `min_member` capability (null in fdm rows); without either, finer
  pitch gives thinner struts, not smoother ones.
- `max_iter=` — 1..300, default 60; about 150 lets an overhang-filtered
  run converge. An unconverged run is a snapshot, and its notes say so.
  A real-pitch solve is tens of minutes: the running job's `job_event`
  chunks report `iteration k/max_iter` with the compliance (bounded to
  ~20 events), so `get {"path": "job/get", "id": "<id>"}` shows whether it descends
  and an ETA is readable off the event timestamps.

## 1c — `strategy='simp'`: when the job lands

The block is bound (`kind='cad'`) and moded, its
`build_frame` is pinned with `origin: simp`, and the run summary sits on
the design's `meta.simp` (`last` + `runs`: inputs hash incl. pitch/
build_dir/volfrac/engine version, compliance first→last, achieved
volume fraction, iterations, converged, overhang count, notes). A block
with no `force` **and** `fixed` is refused pointing at `set_load`; a
block bound to a `component` is refused (unbind first). **Re-realize
mints a sibling**: a new cad design (`-2`, `-3`… suffix), the binding
switches to it, the previous design is left in place — named in
`meta.simp.runs[*].cad` and linked `derived-from` the se design.

Advisory tier: the compliance is an estimate from a voxel model under
one linear-elastic load case (the engine's notes spell out what was and
was not checked); it screens layouts against each other, never
certifies one. `view='print'` on a SIMP-realized block **verifies** the
declared `build_dir` (the 45° voxel rule on the stored field) and skips
the orientation search, saying so; `set_build_frame` overrides the pin
and brings the search back.

For OrcaSlicer sparse infill driven by a new SIMP run, call
`get {"path": "cad/get", "id": "<run CAD slug>", "view": "density-3mf", "file_path": "<output>.3mf"}`.
The 3MF contains the realized CAD body and modifier volumes that round the
printed density to 10 percentage points. OrcaSlicer clips the modifiers to
the body. Geometry stays in the CAD block frame, and the density controls
sparse infill only. Inspect the sliced result with your print settings.
If an older run has no stored density grid, re-realize it first.

## 2a — read `view='print'`: the report

```python
get {"path": "se/get", "id": "switch1", "view": "print"}                       # every fdm block, one section each
get {"path": "se/get", "id": "switch1", "view": "print", "block": "hub"} # one block, full candidate table
```

With no `block`, one section per block whose resolved mode family is
`fdm`: mode, realized/`unrealized`, the proposed (or pinned) build frame
with its score terms, and findings — then a pointer to `view='fab'` for
everything else in the tree. A design with no `fdm` block says so
honestly; nothing is invented.

**`unrealized`** (info) means exactly what `realize` fixes: the block
says `fdm` but has no bound cad design yet — there is nothing to print.
An unbound `screw`/`bearing`/`magnet`/`adhesive`/`rivet`/`pin`/`cable`/
`tensioner` connect touching the
block is **`abstract_joint`** (warn): the requirements say a joint
exists, nothing real realizes it. Fix it the `precis-se-fasten-help` way
— mint the fastener from the series registry, bind it
(`set_binding(kind='component', ...)`), then re-issue the connect naming
it.

### the build orientation

Every `fdm` block gets an orientation search over its printed solid — the
6 axis-aligned "down" directions plus a 30° sweep, scored by overhang
area, bed contact, height and (when the block declares a `force` load)
how much of that load runs across layers rather than in-plane. **It is a
proposal, not a verdict**: the view recomputes and reports the best
candidate on every read.

Pin one yourself when you know better than the search (a known-good
orientation from a prior print, a cosmetic face that must face up):

```python
create {"path": "se/edit", "id": "switch1", "ops": [{"op": "set_build_frame", "block": "hub", "down": [0, 0, -1]}]}
```

The search still runs on every read — it just reports **how much worse**
the pin scores than the best candidate instead of silently switching to
it. `clear_build_frame block=` removes the pin; the search resumes
proposing. **A pin survives a later `set_envelope`** — the block's own
choice is a contract, the slice-4 `origin` rule.

## 2b — the print-DRC findings

| rule | severity | what it means |
|---|---|---|
| `overhang` | warn | a down-facing face steeper than `max_overhang` (40° house, fdm/pla — `se_capabilities.json` `fdm/pla.max_overhang`) |
| `bridge` | warn | an unsupported span longer than `max_bridge` (10 mm house, fdm/pla and fdm/asa; 5 mm for fdm/tpu — `max_bridge`) |
| `bed_contact` | warn | too little of the footprint actually touches the bed (needs `min_bed_contact`, uncharacterized in the shipped rows today — the rule is silent until a shop measures one) |
| `build_volume` | error | the part is bigger than a named printer's bed (needs `max_build`, `null` in every generic row on purpose — printer-specific, a later data-only addition) |
| `min_feature` | warn | a box/cylinder/frustum primitive in the solid's own node set is thinner than `min_wall`/`min_feature` |
| `hole_undersize` | warn | a stamped hole (from `precis-se-fasten-help`'s pass) is smaller than `min_hole` |
| `hole_shrink_absorbed` | info | the printed-hole compensation already folded into every stamped hole's diameter (`hole_diameter_compensation` — e.g. +0.20 mm for fdm/pla, +0.25 mm for fdm/petg/abs/asa, +0.35 mm for fdm/tpu) — a receipt, not a new number |
| `layer_vs_load` | warn | the block declares a load with some component along the chosen build-z (the weak, layer-normal direction); `strength_z_ratio` (uncharacterized today) is the tensile-across-layers ÷ in-plane figure to weigh it against |
| `floating_island` | error | the exported mesh, sliced at the house `layer_height`, has a layer polygon that overlaps neither of the two layers below it — the slicer's SharpTail test, i.e. Bambu's "floating regions". Runs on every block (a SIMP block too, beside its voxel rule) on the very mesh the file carries; up to 10 are listed, the total is stated. Sub-voxel tails are lifted before export (a vertex or flat floor shallower than half a layer below everything around it; for a field-rooted block such as SIMP, shallower than half the field's solve pitch if that is larger — a voxel mesh cannot carry a real feature smaller than that). The lift never moves a vertex more than that, skips thin walls and any lift that would flip a face, and is abandoned (welded mesh shipped as is, said in a `mesh_cleanup` line) if it would change the volume by more than 0.1%, so what remains is a real overhang |
| `slicer_cantilever` | error / warn | Bambu Studio's own "floating cantilever" test on the exported mesh: features narrower than one line width (0.42 mm) are dropped, then a layer region reaching more than 6 mm past what supports it is flagged. `error` when the layer is one tree support cannot reach (the first layers off the bed — supports=on adds nothing), `warn` higher up (supports can fix it). A field-rooted block (SIMP) is first given flat bed contact in field space so a 1-voxel wall does not stand on a rounded knife-edge foot; if the build-down is not an axis of the field, that step is skipped and a `mesh_cleanup` line says so |
| `mesh_cleanup` | info | before export: degenerate triangles dropped on welding, zero-area slivers remaining, sub-layer tail vertices lifted (silent when all are 0) |
| `unrealized` | info | see above |
| `abstract_joint` | warn | see above |

`floating_island` and `slicer_cantilever` judge the built mesh, so the
no-`block` summary skips them and says so; `"view": "print", "block": "<name>"`
runs them and states both counts on one line, even when 0.

Every threshold above comes from `se_capabilities.json` through
`capabilities.resolve()` — a block override
(`set_process_override(block=, field=, value=)`) beats the house figure,
clamped to the physical floor/ceiling either way. A field nobody has
characterized for a material (most of the `min_*`/`strength_z_ratio` rows
today) means that rule is silently **not run** for it — never a guessed
number standing in.

## 2c — exporting

```python
get {"path": "se/get", "id": "switch1", "view": "print", "block": "hub", "fmt": "stl"}                  # temp path
get {"path": "se/get", "id": "switch1", "view": "print", "block": "hub", "fmt": "3mf", "file_path": "/tmp/hub.3mf"}
```

Writes the file rotated so the build-down direction is `-z`, bed at
`z = 0`, in millimetres — `stl` for one part, `3mf` when the block's
implementation has more than one component. `path` defaults to a temp
file named `<design>-<block>.<fmt>`. Needs the `manifold3d` backend (a
core dependency — a missing one is the same `Unsupported` + install hint
every mesh export in this repo raises). **The body echoes the path, size,
build frame, and every error-severity finding** — a file never leaves
without its warnings; an `abstract_joint` or other warn-tier finding does
not block the write. The same checked file is a browser download:
the se reader page's "Print files" section links
`/se/<design>/print/<block>.3mf` for each printable block (error/finding
counts in the `X-Precis-Print-Errors`/`-Findings` response headers).

**Scaled files.** A nanometre or micrometre block exports sub-micron at
1:1. `"scale": 2e7` (web: `?scale=2e7`) multiplies the geometry,
records `precis:scale_factor` in the 3MF and names the file
`<design>-<block>-x2e7.3mf`. Every check (floating regions, slicer
cantilever, cleanup, `min_feature`, hole size, `mode_scale_mismatch`) runs on
the mesh at its **printed** size; layer height and line width stay physical.
`GET /se/<design>/print/<block>.json` returns `real_size_mm`,
`suggested_scale` (longest side fit to 100 mm, rounded down to 1-2-5; 1 for
1 mm up to the bed), `min_scale` (`null` for a solid) and `models`. A scale
below the floor is refused with `{"min_scale": f}`; atomic blocks answer 409
"not printable yet" until printable atomic models ship.

## 2d — print groups: `intent='model'` on an ancestor block

A group root is any ancestor block that carries a print `intent`; its
**members** are the blocks below it — `parent` edges, no schema, no
membership list. Sketch of a two-member group next to a block that stays
outside it (`assy` ⊃ `clamp` fdm + `bolt` purchase, bound to a minted
screw; `rail` sits beside `assy`, not under it):

```python
create {"path": "se/edit", "id": "switch1", "ops": [{"op": "add_block", "name": "assy"}, {"op": "add_block", "name": "rail", "envelope": "box:w0.03d0.02h0.004", "pose": "[0 0 0.004] m"}, {"op": "set_mode", "block": "rail", "mode": "fdm/asa"}, {"op": "add_block", "name": "clamp", "parent": "assy", "envelope": "box:w0.03d0.02h0.012", "pose": "[0 0 0.008] m"}, {"op": "set_mode", "block": "clamp", "mode": "fdm/asa"}, {"op": "add_block", "name": "bolt", "parent": "assy", "pose": "[0 0 0.004] m"}, {"op": "set_mode", "block": "bolt", "mode": "purchase"}, {"op": "set_binding", "block": "bolt", "kind": "component", "design": "iso-10642-m4x12"}, {"op": "add_port", "block": "bolt", "name": "thread"}, {"op": "add_port", "block": "clamp", "name": "boss"}, {"op": "connect", "a": "bolt.thread", "b": "clamp.boss", "joint": {"class": "rigid", "mechanism": "screw", "params": {"thread_strategy": "nut-trap"}}}, {"op": "set_mode", "block": "assy", "mode": "fdm/pla", "intent": "model"}]}
get {"path": "se/get", "id": "switch1", "view": "print", "block": "assy"}
get {"path": "se/get", "id": "switch1", "view": "print", "block": "assy", "fmt": "3mf", "file_path": "/tmp/assy.3mf"}
```

A group root with no descendants has no members — the intent op above
still succeeds, but there is nothing below it to print. **A group ends
where the next group root begins**: a descendant that is itself an
intent root (a fork group and a wheel group under one assembly root)
owns its own subtree — the outer group lists it as `nested group
'<name>' — printed separately, see its own row`, never places or exports
it, and every block belongs to its nearest root. `intent` is a `set_mode`
parameter and lives
on the block's `build_frame` record next to a pin (`set_build_frame` /
`clear_build_frame` leave it alone; `set_mode(mode=null)` clears it —
no mode, no group). Values: `model` (this section) and `manufacture`
(§2e — the real print-in-place part). A non-fdm mode with an intent is
refused.

## 2d.1 — model groups: what prints, the group frame, the 3MF

Rules for a `model` group (§2d); `manufacture` groups differ from §2e on.
Stand-in sourcing, frame precedence and the shared membership walk are
owned by the module docstring of `precis/src/precis_se/printgroup.py`
(`get {"path": "python/get", "id": "<id>"}`).

**`model` = a fit-test model, any scale.** Every fdm member prints its
realized solid (stamped holes included, compensation kept). Every
**purchase** member prints as a **stand-in** — the catalog solid, else a
solid from its spec dims; fasteners print too, the fit is the point. DOF
and rigid joints alike stay separate parts. A purchase member with nothing
to draw is a `no_stand_in` finding (warn) naming what it needs, never a
silent skip. Instances/arrays and non-fdm/non-purchase members are
`member_skipped` (info). Loads are never scaled: a 1:6 toy gets its own
`set_load`.

**One build frame for the group**: the orientation search on the **union**
of the member meshes in world pose; `set_build_frame` on the root pins it;
a SIMP-realized member pins it to its baked `build_dir` (search skipped,
the report names the member), and two that disagree are a
`simp_frame_conflict` finding (error). Every member's frame findings are
judged at the group frame.

**Output**: `fmt='3mf'` only — one 3MF, one object per member (stand-ins
are objects too, a multi-component member contributes `<member>/<part>`
objects), every member in world pose, one rotation and one shared bed
offset. `view='print'` with no `block` renders one `## <root> — print group`
section per group (members do not repeat below it); `view='fab'`
collapses the group to **one row** naming the intent, member count,
stand-in count and the 3MF handle. A group root with no intent is not a
group — everything below it reads exactly as before.

## 2e — print groups: `intent='manufacture'` — the real part, print-in-place

Sketch of a pin-in-knuckle hinge (`hinge` ⊃ `knuckle` fdm box + `pin` fdm
cylinder, joined by a `revolute` connect):

```python
create {"path": "se/edit", "id": "switch1", "ops": [{"op": "add_block", "name": "hinge"}, {"op": "add_block", "name": "knuckle", "parent": "hinge", "envelope": "box:w0.02d0.02h0.012"}, {"op": "set_mode", "block": "knuckle", "mode": "fdm/pla"}, {"op": "add_block", "name": "pin", "parent": "hinge", "envelope": "cyl:r0.004h0.03", "pose": "[-0.015 0 0.006] m", "rot": "[0 1.5707963267948966 0] rad"}, {"op": "set_mode", "block": "pin", "mode": "fdm/pla"}, {"op": "add_port", "block": "knuckle", "name": "bore"}, {"op": "add_port", "block": "pin", "name": "axis"}, {"op": "connect", "a": "pin.axis", "b": "knuckle.bore", "joint": {"class": "revolute", "axis": [1, 0, 0]}}, {"op": "set_mode", "block": "hinge", "mode": "fdm/pla", "intent": "manufacture"}, {"op": "set_build_frame", "block": "hinge", "down": [0, 0, -1]}]}
create {"path": "se/edit", "id": "switch1", "ops": [{"op": "realize", "block": "knuckle", "mode": "fdm/pla"}]}
create {"path": "se/edit", "id": "switch1", "ops": [{"op": "realize", "block": "pin", "mode": "fdm/pla"}]}
create {"path": "se/edit", "id": "switch1", "ops": [{"op": "realize", "block": "hinge", "strategy": "manufacture", "pitch": 0.0005, "gap": 0.0004, "fit": 0.0002, "blend": 0.002}]}
get {"path": "se/get", "id": "switch1", "view": "print", "block": "hinge"}
get {"path": "se/get", "id": "switch1", "view": "print", "block": "hinge", "fmt": "3mf", "file_path": "/tmp/hinge.3mf"}
```

(A member must be `realize`d before the group can be fused — that is why
`knuckle` and `pin` each get their own `se/edit` call ahead of the
`strategy='manufacture'` one.)

Same group rules as `model` (§2d); the construction (mixed analytic +
field expression, seam-local gaps, export lattice) is owned by the module
docstring of `precis/src/precis_se/manufacture.py`.
`realize(strategy='manufacture')` on the **root** composes the members
into ONE cad design in the root's frame — placed analytic member trees,
a `field:` leaf only where a field op is required, never a mesh. Bound to
the root as `<design>-<root>-mfg` (re-run: `-2`, `-3`… sibling; the root
must not carry a solid of its own). Every render lists each member/
cavity as `analytic` | `field (gap)` | `field (cavity fit)` | `field
(cavity shape)`. Every connect between two members is **rigid**
(`rigid`/`captive`/`axial`, or undeclared — fused, `joint_undeclared`
note) or **DOF** (revolute, prismatic, …); §2e.1 says what each
class becomes.

## 2e.1 — manufacture groups: fuse, gap, cavity, elision

How `realize(strategy='manufacture')` (§2e) treats each connect class
and each bought member:

- **rigid pairs fuse**: `blend=0` (default) keeps each member its own
  component — the whole is their hard min-union, cuts included. `blend=`
  (m) > 0 is the smooth-min seam width (the DSL's `blend:`, fillet-like,
  not an exact radius) and chains a fused component's members into one
  cad component `<a>+<b>`, blend on each later member's base node; in a
  chain a later member's cuts also cut earlier members where they overlap
  (`blend_chain` info).
- **DOF pairs get the in-place gap, seam-locally**: each printed side is
  carved back from its partner, so face-to-face and pin-in-bore come out
  at `gap` (a floor — the report quotes the **measured** separation per
  joint; a re-entrant corner's worst case is `gap/2`). The eroded member
  becomes ONE `field:` leaf; nothing else moves, so a rigid seam with a
  third member stays exact. A DOF pair a rigid path joins anyway is
  `dof_bridged` (error, export refused). `gap=` (m) is required unless
  the house `min_clearance` capability resolves (null in every fdm row
  today — `set_process_override(block=<root>, field='min_clearance',
  value=<mm>)` supplies it and is then the default). Below the floor →
  `in_place_clearance` **error**; null floor → info "uncalibrated, taken
  as declared". A pair still touching after erosion is `in_place_fused`
  (error).
- **bought members become cavities**, cut from every component their
  box meets: `fit=` (m, required whenever there is a cavity, no default)
  is the radial clearance — `fit=0` on an add-only stand-in cuts the
  analytic stand-in directly; `fit>0` (or a stand-in with cuts of its own,
  a bearing's bore) is one `field:` leaf, the stand-in dilated by `fit` (+
  half a pitch). No insertion path is searched: the
  report names each cavity's **top layer above the bed** as the mid-print
  pause height (the `bambuuzle` rung). No stand-in → `cavity_missing`.
- **fasteners are elided** when their grip stack (`view='fasten'`) is two
  or more printed members of one fused body: `joint fused, <bolt> not
  needed` (info), no cavity, nuts/washers in the stack go with it, the
  screw's clearance holes are left uncut, and a bare `screw`-mechanism
  connect between fused members is no longer an `abstract_joint` — for
  `manufacture` only; `model` prints every fastener and its holes. A
  fastener across a DOF joint stays a cavity.

## 2f — `manufacture`: what the run stores, what the views show

**Horizontal bores**: a DOF axis-class joint whose axis lies within 45°
of the build plate is an `overhang` finding naming the bore — no
teardrop primitive yet, so reported, not fixed; an undeclared axis says
the check could not run.

`pitch=` (m) defaults to the house `layer_height`. Cells = the export
grid (the one group-wide grid: the printed members' box at the pitch —
analytic members cost export cells only) + every per-member/per-cavity
field grid. The op runs **inline** when the group has no SIMP-realized
member and that total is under 500 000; otherwise it enqueues an
`se_manufacture` job (the root keeps its previous binding until it
lands); an export grid above 8 000 000 cells is refused with the count
and the pitch that fits. The run summary sits on `meta.manufacture`
(`last` + `runs`: parts with their form, fused components, joints,
cavities, elisions, objects, measured gaps, findings) and on the cad
design's `meta.se_manufacture`. `view='print'` on the root reports the
frame (root pin > SIMP member's `build_dir` > search on the fused mesh),
the per-part form lines, the objects, the gaps, the cavities with pause
heights and the elisions; `fmt='3mf'` writes **one object per connected
component** of the root — a DOF-separated pair comes out as two objects,
a fused pair as one; an analytic member's mesh
interpolates its exact distances, so a compensated hole survives a pitch
coarser than the compensation. The split lives on the design
(`meta.export_objects`): exporting the `-mfg` cad design itself
(`get {"path": "cad/get", "view": "3mf"}`) writes the same objects; its STL export
refuses more than one object.
`view='fab'` says `intent manufacture, N objects, K cavities, E elided`.
A member moved after the fuse → `manufacture_stale` (warn) until you
re-realize. `realize(strategy='simp')` on a manufacture root solves the
**fused group as one body** (keep-in = the members' envelopes minus the
cavities, optional `fit=`; loads/supports on the root); a DOF joint
inside the group is refused there.

## 3 — read `view='fab'` for the whole plan

```python
get {"path": "se/get", "id": "switch1", "view": "fab"}
```

One row per implementation-bearing block, **any source** — not just
`fdm`: `block` / `qty` (through the array multiplicities, same arithmetic
`view='bom'` runs) / `source` (the resolved mode, or `—` when unset) /
`status` / `handle` — what to call next to get the thing:

| source | status | handle |
|---|---|---|
| `purchase` | the bound component/part, or `no item` | the slug + `view='bom'` |
| `fdm` | `unrealized` \| `realized, abstract joints: N` \| `realized, print-checked: N finding(s)` \| `realized, pinned`/`proposed` | `realize(block=, mode=)` when unrealized, else `"view": "print", "block": "<block>", "fmt": "stl"` |
| `fdm` with `intent` (a print group) | `print group (intent model), N member(s), M stand-in(s)` or `print group (intent manufacture), N member(s), intent manufacture, N objects, K cavities, E elided` (`not fused yet` before the realize) + finding count or frame origin — its members have no rows of their own | `"view": "print", "block": "<root>", "fmt": "3mf"` |
| `atomic` | bound structure design, or `unbound` | `bind_structure` / `generate` |
| an unimplemented family (`sla`/`cnc-2.5ax`/`laser`/`stock-cut`) | `planned, not checked` | the family name — no implementer yet |
| unset | `—` | `set_mode` |

The footer totals one line per source and, when anything is bought, the
same unit-cost/mass line `view='bom'` renders — one BOM total, never two
truths. **`view='fab'` never exports anything itself** — it is an index;
every row's handle is the export route. A family's handle only appears
once its implementer actually ships, so the table never advertises an
export that doesn't run.

The bought lines also carry a process cost the `view='bom'`
`## Consolidation` footer watches: every extra drive type is a driver,
every thread size a tap, every package a reflow pass
([[precis-component-help]]). Preferring the house sizes keeps a design's
tool set to one of each.

A part to be molded rather than printed — the `mold` op cutting `sla`
halves from a cad-bound part — is [[precis-se-mold-help]]'s domain.

## What this does not do yet

Support-structure generation, slicing, g-code — the deliverable stops at
the file a slicer opens. Plate nesting / multi-part layout / cost-time
estimates (`se-feasibility-and-cost.md`'s domain). Mesh thin-wall
(medial-axis) analysis — `min_feature` is primitive-level, cheap and
honest about what it covers, not a general wall-thickness solver. Curved-
ceiling bridge detection reads as overhang (the conservative reading).
In `manufacture` groups: a nested union under `blend>0` (today the
members of a blended component chain, so a later member's cuts reach
earlier members — `blend_chain` says so); an insertion-path search for
cavities (today a pause height); a teardrop/diamond bore primitive
(today an `overhang` finding); array/instance members (today
`member_skipped`); and the calibration figures every fdm row still
carries as null (`min_clearance`, `simp_pitch`, `strength_z_ratio`).
Process-skill rewrites (e.g. `bridge-closing-a-bored-ceiling`) are filed
follow-on items, not built here.
