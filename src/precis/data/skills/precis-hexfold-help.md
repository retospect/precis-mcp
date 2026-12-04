---
id: precis-hexfold-help
family: se
title: precis — the hexfold generator (curved sp² carbon from a .hx spec)
summary: generate atomic se blocks — sheets, tubes, cones, fullerenes, holes, fused joints, nanobuds — from a topology-only .hx spec text via generator='hexfold'; coordinates are derived, the spec is the regeneration input; fidelity='check' returns the check report without minting; generator='hexfold_scene' tiles an authored smooth surface (sheet + fillet/tube/lid/sphere features) tethered to it
answers:
  - how do I generate a nanotube/cone/fullerene/nanobud block from a hexfold spec?
  - what does a .hx spec look like and which nanobud menus exist?
  - how do I check a hexfold spec without minting a block?
  - what do the hexfold check codes mean?
  - how do I tile an authored smooth surface (sheet with tube features) with carbon?
applies-to: se/put, se/edit (op='generate')
status: active
tags: verbs, design
kinds: se
---

# precis-hexfold-help — sp² carbon by topology, not coordinates

`hexfold` is a standalone notation/compiler: a `.hx` spec declares *where
defects sit on a hexagonal lattice* (which ring, which site, which
attachment), and the bond graph + coordinates are derived deterministically.
The `se` generator `hexfold` runs that compile inside `generate`.

## Call shape

```json
{"op": "generate", "generator": "hexfold",
 "params": {"spec": "<.hx text>"}, "name": "bud"}
```

Check-only (no block, nothing minted — the report comes back as the echo):

```json
{"params": {"spec": "...", "fidelity": "check", "geometry": true}}
```

`geometry` defaults true for `fidelity="check"`; the report covers
counting laws, ports, and (with `geometry`) the stick-preview bond/angle
deviations. `fidelity="stick"` (the default) builds and mints; `dry_run`
is a deprecated alias (`dry_run=True` ⇒ `fidelity="check"`).

## One spec, whole structure

```text
hexfold 0.2
lattice: element=C sigma=1.42

origin h
h: tube(10,10, len=14)
b: fullerene(C60)
b @ h/(7,0,A):0 [9-6]
```

`h: tube(...)` / `fullerene(C60)` are instances; `b @ h/(site):dir
[menu]` attaches. Remaining rims become block ports, named
`<instance>_<rim>` (hexfold's `h.out` is se port `h_out`; a
single-instance spec keeps bare `in`/`out`). Each carries its dangling
ring and the hexfold path (`hx`) in `topology.ports`.

## Joining parts: rims and `fuse`

Every primitive exposes named rims; a `fuse` glues two rims of equal
dangling count `N`, written **inside the arrow**:

```text
hexfold 0.2
lattice: element=C sigma=1.42

s: sheet(25A, 12)
t: tube(fit in {(5,5),(6,6)}, len=3)
c: cap(5,5)
t.out --fuse k=0--> c.in
```

| primitive | rims | notes |
|---|---|---|
| `tube(n,m,len=)` | `in`, `out` | `N = n+m`; a `- hexagon@…` hole adds `hole` |
| `cap(n,m)` | `in` | `cap(5,5)` N=10; `cap(6k,0)` lid N=6k; a hole adds `hole` |
| `sheet(W,H)` | `rim` | the outer boundary (mixed type, `rim.nonstandard` INFO) |
| `cone(P)` | `base` | the open frustum end; `fullerene(C60)` has no rim (it attaches via `@`) |

`k` is the rotational phase (`0..N-1`); `--bond-->` adds single covalent
edges instead of a seam; `seam <name>: A.r == B.r == C.r` is the k ≥ 3
form. The verb-first spelling `fuse P --> Q` is not a statement.

To seat a tube end in a sheet hole solved from the tube's own rim, write
the opening on the sheet instead of a `fuse`: `a: sheet(20,20) -
opening(port=t.in)@(10,10,A)` (the line is the join; one per tube end,
sheet|tube|sheet works). Armchair `tube(n,n)` ports only; zigzag
`tube(n,0)` or chiral ports are `opening.rim.unsupported` (ERROR); it
composes with fuse and `fuse{reducer}` lines (multi-radius tunnels) but
not bond/seam/terminate lines (`opening.combined`) or `fit` (`opening.fit`).

## Iterating: check, then edit

`fidelity="check"` on an `se/put` still creates the (empty) design row, and
a second `se/put` on the same id is a **full replace** that drops the minted
block. Iterate with `create {"path": "se/edit", "id": "<id>", "ops": []}` once the design
exists. A refused spec comes back as `line:col: message` (ParseError —
including `unknown parameter 'length' for tube — known: hand, len, m, n`
for an unknown keyword) or as the rendered report (ERROR findings);
`hexfold internal error …` is a compiler bug — file a gripe with the
spec.

After minting, the build report (`extent.snap`, `fit.propagated`,
`seam.rings`, …) is under `get {"path": "se/get", "id": "<id>", "view": "block", "block": "<block>"}` → "## generated". It is build-time evidence —
the bound structure's CURRENT validator read shows beside it (`validator:`
in the se tree, `view='block'`, `/se/<slug>`); a clean report does not
certify the geometry. Before minting, run the same spec with
`fidelity="check"`.

## Nanobud menus (attachments)

| menu | construction | citation |
|---|---|---|
| `[2+2]` | two authored bonds, C60 6-6 bond → host bond | Nasibulin 2007 (pa2069, doi:10.1038/nnano.2007.37) |
| `[4+4]` | two bonds, para atoms of a C60 hexagon → para atoms of the host hexagon holding `site`'s neighbours `dir`, `dir+1`; DFT finds it unstable or marginal | Nasibulin 2007 (pa2069, doi:10.1038/nnano.2007.37) |
| `9-6` | six bonds, C54 (C60 − hexagon) onto intact host; seam {9:3, 6:3} | Zhu & Su 2009, Phys. Rev. B 79, 165401, doi:10.1103/PhysRevB.79.165401 (pa543) |
| `8-7` | the other C3 registration onto the same six one-sublattice host atoms; seam {8:3, 7:3} | Zhu & Su 2009, Phys. Rev. B 79, 165401, doi:10.1103/PhysRevB.79.165401 (pa543) |
| `DA-neck` | C60 − pentagon → (5,0) neck ({7:5}) → host `path3` opening | Baowan, Cox & Hill 2010 (pa679, doi:10.1080/15363830903586625) |
| `DB-neck` | C60 − 3 pentagons → (6,0) neck → hexagon hole + {7×3} collar (needs `k \| gcd(n,m)`) | Baowan, Cox & Hill 2010 (pa679, doi:10.1080/15363830903586625) |

Any other menu name is refused (`menu.unknown` ERROR).

**Tube reducer.** `wide.out --fuse{reducer}--> narrow.in` joins two coaxial
tube ends of different size through a flat `cap(6k,0) - hex(r)` washer: a
ring of pentagons at the wide seam, heptagons split over both seams,
equal counts (Euler), checked as `reducer.rings` (ERROR if P5 ≠ P7 or a 4/8 ring
appears). Ends: both armchair `(n,n)` with n % 6 == 0, or both zigzag
`(n,0)` with n % 6 == 0; the wide rim at least 12 atoms more than the narrow one,
e.g. `(12,12)→(6,6)` (12 + 12), `(18,18)→(6,6)`. Anything else is
`reducer.ends` ERROR.

**Rail-tube radius step.** A stepped rail tube in the `tunnel-reservoirs`
scene (`tube: {rail: [[16,4],[8,4]], rails: 3, rows: 2, pores: [],
step: cone}`) joins its segments through a solver-stitched `step: washer`
(flat annulus, default) or `step: cone` (truncated cone, p = rails
pentagons). `rails >= 6` with `cone` is refused `step.cone.symmetry`;
an unknown step kind is refused by name.
`junction.strain` reads per step as `reducer:seg<w>->seg<n>:outer|inner`
(`step.overstrained` WARN over 3.0 Å seam bond or 45° face angle), and
`geom.clash` / `geom.nearest_not_bonded` carry `zone:
reducer:seg<w>->seg<n>` or `none`; `geom.summary` `zones` counts every
pair per zone (`{"clash": pairs, "nnb": atoms}`), past the ten-finding
cap. The cone does not clear the washer-zone clashes after relax — read
the zone findings before trusting a cone step.

## Check codes (hexfold spec §13, terse)

`euler.chi` INFO · `euler.residual` INFO/WARN (curvature budget; both
per sheet, `data.sheet`) · `euler.closed_unreachable` ERROR ·
`valence.over`/`under` ERROR/WARN · `cut.overlap` ERROR (opening spans
the circumference — wider tube) · `cut.crosses` ERROR (authored defects
whose cuts meet in every order; the message names a re-cut of the same
ring along another ray that composes) · `build.defect` ERROR (wedge
defects on a tube wall or a closed cap — not built) · `ring.size.unusual` WARN (outside
4..8; seam faces exempt) · `port.mismatch`/`port.symmetry` ERROR ·
`fit.unsolvable` ERROR · `fit.alternatives` INFO (the ranked rest of a
`fit` family) · `fit.propagated` INFO (a roll-up domain before/after
chain propagation) · `extent.snap` INFO (an Å sheet extent snapped to
cells, `data.delta_A`) · `seam.rings` INFO (ring census along a fuse or `seam`,
`data.k`) · `registry.closure` WARN (a part-graph cycle closes with a
phase residual, `data.residual` of `data.period`) · `gen.stale` WARN
(`.hx.json` generated block behind its authored hash) · `op.dangling`
ERROR (a `bond`/`terminate` names an atom or port that no longer exists)
· `frag.unrealized` INFO ·
`geom.summary`/`geom.bond.*`/`geom.angle.dev`/`geom.join.*` INFO/WARN
(`geom.summary` also counts every bond/corner past tolerance, `bond_n_over`
/`angle_n_over`, beside rms and max: the findings list stays capped at ten, and
the stored report text carries the count; geometry
reports from before hexfold 0.3.1 list at most 10 entries per code and carry no
`n_over` totals) ·
`geom.clash` ERROR under 1.0 Å (overlapping atoms), WARN from 1.0 to
1.8 Å (two non-bonded atoms in the stick geometry, both instances and
elements named with the pair's bar; H–H has its own 1.5 Å bar, set when a
terminated armchair bay held its two H at 1.87–1.89 Å (stick's stronger
repulsion now opens it to about 2.0 Å); a clean check without it is not a
clean geometry). `geom.nearest_not_bonded` ERROR: an atom whose nearest
non-bonded atom (1-3 included) is no farther than its nearest bond — the bond
list disagrees with the spatial neighbours; `geom.summary` adds `nnb_count`,
`nnb_margin` and the stricter longest-bond counts `nnb_longest_*`. Nanobud menus
(`[9-6]`, `[8-7]`, `[2+2]`) seed the C60 outside its host; on a flat host
(sheet, lid) a trailing `face=up|down` on the menu line (or inside a
`--bond face=down-->` arrow) picks the face, per bud, so a sheet can
carry one on each side (`place.face_authored` INFO; on a tube it is
ignored with `place.face_ignored` WARN). `[9-6]` and
`[8-7]` junction necks open to no pair under 1.8 Å (stick's repulsion cutoff
is 2.0 Å; the pairs settle at 1.9–2.0 Å) at the price of a few stretched
junction bonds (worst bond +0.4 Å on [9-6], +0.5 Å on [8-7],
`geom.bond.long` WARN). A fused
part whose seed winds against its fuses is reflected before placement
(`place.mirrored` INFO; a chiral tube is refused, `place.mirror_refused`
WARN). On hexfold 0.3.5, `flanged_doughnut` and `_oh` have no relaxed
clash; their rigid washer seeds still carry a `seam.cycle` strain
warning (gr462075). `tube_ring_closure` remains overlapping:
106 relaxed pairs under 1.8 Å, minimum 1.39 Å (gr462074).
`geom.seed_overlap` ERROR: atoms under 0.7 Å in the placed seed, before
stick — a clean relaxed geometry does not clear it. Of the shipped
examples on 0.3.5, only `tube_ring_closure` raises it (coincident seed
atoms); `sheet_sw`, both flanged doughnuts and `sheet_pill_bump` have
no seed-overlap ERROR. ·
`annot.sublattice`/`annot.host_sublattices` INFO.

## Rim types (spec §10)

A rim's type is `(kind, N)` from its dangling pattern: `tube(n,0)` ends
are zigzag `z<n>`, `tube(n,n)` ends armchair `a<2n>`, chiral ends and
cap/hole rims are mixed. Fuse needs equal `N` only; zigzag onto
armchair at equal `N` is the 30° grain-boundary adapter (5-7 seam
rings). Prefer zigzag `N` in multiples of 6 so caps, washers and lids
interoperate; `rim.nonstandard` INFO marks the rest. se ports carry it
as `lattice="sp2-hex"`, `payload={kind: rim, word, N, type}`.

**Read `type`, not `word`, for the rim family.** `word` is the rim's
*turn* word (one symbol per edge, `a` only at a genuine 120° corner such
as a flake's), and a hex-lattice rim turns ±60° everywhere — so a zigzag
and an armchair rim of the same `N` both read `z<2N>` (`z12` and `a12`
rims alike carry `word: "z24"`). The families differ in the turn signs'
*phase*, which the word discards. Spec §10's erratum says the same.

## Joining resolved blocks (spec §22.2)

`join` composes two already-**generated** blocks (each its own `generate`
call, independently minted) into a new composite block over a matched
port pair — a block-level equivalent of `fuse`, for when the two parts
were never in the same spec:

```json
{"op": "join", "name": "composite", "a": "tube_a.out", "b": "tube_b.in",
 "seam": "auto", "k": 0, "seam_radius": {"a": 8, "b": 2}, "rung": "auto"}
```

`a`/`b` are `<block>.<port>` — either side may itself be an earlier
join's composite (a composite is a resolved block too, so a chain of
joins works). `seam` is `auto` (default; `fuse` for equal rim types,
`adapter` for a zigzag↔armchair grain boundary — an explicit value that
disagrees is `seam.mismatch`), `k` a phase (`0..N-1`, or `"fit"` — ranked
the same way `fuse`'s `k=fit` is, surfacing `fit.alternatives`).
`seam_radius` overrides the per-side shell radius the re-relax touches
(table default by rim type, zigzag 8 / armchair 2 shells); dispatch is by
the two ports' `lattice` tag *pair* (a sorted 2-tuple, `join.lattice` if
either is absent or the pair has no registered joiner — today only
`("sp2-hex", "sp2-hex")`, two hexfold rims, is wired).

**Probe without minting:** add `"dry_run": true` to the join and send it
alone in an `se/edit` call. It resolves, composes and reports exactly as the
real join would, then writes nothing — no composite, no structure, no
revision, the design byte-identical. The reply carries the build-report
table and the per-side catalogue resolution in the same form
`get {"path": "se/get", "id": "<id>", "view": "report"}` /
`get {"path": "se/get", "id": "<id>", "view": "catalogue"}` show for the minted block,
so a green dry run predicts what those views will say. Errors
(`join.lattice`, `seam.mismatch`, an ERROR finding) raise as for a real
join.

## What a join mints (spec §22.2)

The composite is a new atomic block, envelope a bounding cylinder in
`a`'s own frame (`a`'s atoms untouched; `b`'s are rigidly placed), bound
to a fresh `structure` design holding `a`'s atoms then `b`'s. `a`/`b`
become its children (re-parented, `b` gets a `set_pose`) and keep their
own refs — a regenerate never patches a composite, it names the parts'
block/structure/version in the build record instead. The consumed
ports (`a`'s `pa`, `b`'s `pb`) get one `connect kind='bond'` recording
the seam; every OTHER port on `a`/`b` becomes a composite port
(`<block>_<port>`, `b`'s carried over with its direction rotated).

## Join findings (spec §22.2)

Findings land in the build record (`view='block'` → "## generated
(join)"): `seam.sigma` WARN (`a`/`b` built at different bond-length
`sigma` — the seam places and re-relaxes with `a`'s sigma only, straining
`b`'s bonds; regenerate one side onto a shared sigma), `seam.element`
WARN (the two rims carry different elements, `data.a_elements`/
`b_elements` — the seam bonds them as one material; regenerate one side
onto a shared element, or accept the heterojunction), `seam.rings`
(census), `seam.adapter`/`seam.strain` INFO, `seam.leak` WARN (re-relax
perturbed geometry past the seam radius, naming which of `|dl|`/
`|dtheta|` breached and its threshold — raise `seam_radius` or resolve a
longer block), `seam.terminated` INFO (a non-carbon atom inside the
re-relaxed sub-graph), `port.mismatch` ERROR (rim sizes differ — nothing
minted), `join.part_addressed` ERROR (an endpoint names a block already
claimed as a *part* of another composite — a part may not belong to two
composites; the message redirects to the owning composite's own
already-exposed port, e.g. `chain3.tube_c_out` instead of `tube_c.out`,
walking the full nested prefix when the part sits several joins deep;
raised before anything else, even lattice checks), `join.lattice` ERROR
(a port has no `lattice` annotation — minted only when a block is
generated, so regenerate it through its own `generate` op; or no
`JOINERS` entry for the pair, which also covers a genuine mismatch
naming both values), `join.stale` ERROR (the block's stored atoms no
longer agree with a rebuild of its own generator record — regenerate
first), `join.rung` ERROR (the two parts' relax rungs disagree and
`rung` wasn't forced) or WARN (`rung` forced `geo` over a stick-rung
part), `join.pose_dropped` INFO (`b` carried a pose/rot before the join;
a join places `b` by the seam transform, so it is discarded) and
`join.reparented` INFO (`b` was authored under an ordinary layout parent
and moves into the composite, discarding that parent — `a`'s parent
survives, inherited by the composite; the two-composite case is the
`join.part_addressed` ERROR above, not this).

## Join relax rungs (spec §22.2)

Both the **stick** and **geo** relax rungs are wired. `rung` picks which
(default `auto`: both parts' own `meta['last_relax']['rung']` must agree
— absent means stick, the generator's untouched preview geometry — or
it's `join.rung` ERROR before anything is minted; `"stick"`/`"geo"`
forces one, and forcing `geo` over a still-stick-rung part is allowed but logs `join.rung` WARN — 1.42 vs 1.52 Å rest lengths
strain the frozen boundary). The geo rung's `seam.leak` checks its own
thresholds (0.002 Å / 0.15°, uniform across rim type).
`meta['generated']['relaxer']` records which rung ran. Joint placement
across a part-graph *cycle* is a later slice (joins chain linearly).

## Relax a block — `fidelity='xtb'`

GFN2-xTB, the relaxer of record: `create {"path": "structure/edit", "id": "<design>-<block>", "ops": [{"op": "relax", "fidelity": "xtb"}]}` on the bound
structure (the block's `realization:` slug); `view='block'` then reports
the rung, not `fidelity=stick`. The rung never runs inside the call: it
always mints a `struct_relax` job on the compute group and returns its id
(gr496562); `view='runs'` shows it. A job
failing `infra` with "no backend" means the node lacks the tblite wheel.

An **assembled** block (tunnel-reservoirs, fuse/opening builds) instead
takes the `hexfold_relax` job (plugin spec, `ssh_node`): mint it with
`create {"path": "job/put", "job_type": "hexfold_relax", "parent_id": "<structure ref>", "params": {"structure_ref_id": "<id>"}}` — it polishes the whole block
(`polish`, `ml` default), relaxes each junction as an H-capped fragment
with a frozen buffer (`fragment`, `xtb` default — GFN2 only where the
physics matters), writes the geometry as
the next design version, and stores `junction.strain`/`seam.strain`
before/after on `meta.generated.relax`. The relax runs in a child
process named on the job's `meta.compute_child` (pid, `kill_verified`);
a cap overrun, cancel or operator kill stops it before the job turns
terminal. `meta.ml_device` says where the MLIP ran; a `warning` there
means it fell back to CPU.

## Options (spec §25.3)

`hexfold.options.options(spec, handle, wish)` / `hexfold options FILE
HANDLE`: state a wish at one fit site and get the realisable values
near it. Handles `t.len` (periods; `target_A`/`band_A` in Å) and
`a.out.k` (phase steps, modular). Wish = target + band, or nothing for
the plain fit family. Returns `options` (clean, ranked by distance then
seam ring, residual, index), `rejected` (in band but does not build,
with the ERROR codes) and `applied` (what a plain build picks). One call
per wish; it does not search across sites.

## Domains and chains (spec §12.1, §22.3)

A roll-up may be a domain: `tube(fit in {(5,5),(6,6)}, len=3)`,
`cap(fit)` (catalogue: `(5,5)` and the `(6k,0)` lids; `tube(fit)` is the
64 pure zigzag/armchair roll-ups). Pin either end of a chain and
propagation resolves the middle: every fuse equates its rims' `N`
(`n+m` for a tube end), arc consistency prunes each domain, the
survivors are built and ranked (all-hexagon seam beats the 5-7
adapter). Read `fit.propagated` for what pruned what; an emptied domain
is `fit.unsolvable` with `needs`/`offers`/`constraint`. Domains resolve
before `len=fit`.

## Chains of parts (spec §22.3, §28.4)

Above the spec text, `hexfold.chain.solve(parts, bottom=, top=, wish_A=)`
composes *parts* — abstract records, not instances: `Part(name, kind,
value=|domain=|<don't-care>, periods=|periods_range=)`, `Part(name,
"spacer", length_A=(min, max))`, and a resolved block via
`part_from_payloads(name, in_payload, out_payload, length_A)` from its
ports' `payload` and its `<inst>_len` measure. Every adjacency equates
rim `N`; pin either end (`bottom=Rim(12,"z")`) and the middle resolves
(`chain.propagated` / `chain.unsolvable`); then free periods and spacers
land the total nearest `wish_A=(target, band)` (`chain.length` when
nothing can). `ChainResult.best` is the ranked winner: deviation, then
fewest 30° adapters (`chain.adapter`), then periods. Geometry comes from
a backend; the stub answers from tables, no build — the same solver
later runs over smooth collars and sp³ blocks. No se op yet.

## Å extents and se measures (spec §7)

`sheet(25A, 12)` snaps to whole cells along the lattice vector
(`a = 2.46 Å`) and reports `extent.snap` with the delta. The generated
se block declares its lengths as measures — `<inst>_W`, `<inst>_H`,
`<inst>_len` (value = realised length, `min`/`max` = the snap cell: the
requests that land on the same integer) and `<inst>_R` (a point). Relate
your own measures to them (`relation.source = "<block>.<inst>_W"`,
grammar in [[precis-se-help]] `add_measure`) and `view='measures'` stacks
the tolerance up: the `status` column says `ok`, or that the declared
value disagrees with the derived one beyond the accumulated tolerance;
`view='drc'` reports the same as a `tolerance_mismatch` warning. A `tol`
tighter than the snap delta is exactly that case.

## Authored-surface scenes — `generator='hexfold_scene'`

Tiles a *drawn* smooth surface with carbon: the surface is fixed, the
atoms follow it. A flat sheet carries features; each is a fillet of
`radius` Å into an `(n,0)` zigzag tube of `tube_len` periods, then a
`top`. Plain `hexfold` is unchanged and relaxes untethered.

```json
{"op": "generate", "generator": "hexfold_scene", "name": "scene",
 "params": {"sheet": [30, 24],
  "features": [
   {"name": "t", "at": [13, 15], "n": 6,  "radius": 3.0, "tube_len": 5, "top": "lid"},
   {"name": "q", "at": [20, 6],  "n": 12, "radius": 5.0, "tube_len": 1, "top": "lid"}]}}
```

- `sheet` `[w, h]`; `at` `[i, j]` = the sheet cell of the feature's hole;
  `n` the tube's `(n,0)`; `top` = `open` | `lid` (flat `cap(n,0)`, `n` a
  multiple of 6) | `ball` (C60 fused through a hexagon hole, `(6,0)` only) |
  `sphere` (an authored round top, below).
- Instances: `name` is the tube, `<name>f` the frustum, `<name>c` the top;
  the sheet is `s`. `extra` (optional) = verbatim `.hx` lines, e.g. buds:
  `"extra": "d: fullerene(C60)\nd @ s/(32,22,A):0 [2+2]"`.
- `k_tether` (default 1.0): normal-tether stiffness to the surface.
- Each foot is a 3+3 heptagon foot; the planner measures the frustum
  width `k` (narrowest that meets the bars), then relaxes under the tether.
- One synchronous call, ~35 s for 3 features / ~2.9k atoms: one scene per
  call.

Read in the result: `plan` (ks, per-feature rows, tops), `scene` (the
params — the regeneration input), `geom.summary.relax = "tethered"`.
Judged per feature: fillet-zone deviation (mean <= 0.10 Å, max <= 0.3 Å),
bonds 1.36–1.50 Å, ring-ideal angles, pyramidalisation. **Read bonds,
angles and pyramidalisation first** — deviation is small by construction
(tether and judge target the same surface), not independent evidence. A
missed bar mints with WARN `scene.bar` naming the feature; ERROR
`geom.clash`/`geom.seed_overlap` stay ERROR.

## Seams, fins and rails — see precis-hexfold-seams-help

The seam-family scene entries — the straight Y, the seam tube, the
closed rail tube and the sp3 graft fin — moved to
[[precis-hexfold-seams-help]]. The prism tube (`prism-k3-120-z`) is the
rail tube's flat-wall sibling: the feature carries `rows`, `periods`,
`strip_rows` and a signed `seams` string (`+` fin, `−`/`-` rib; closure
needs `#plus − #minus = 6` plus a simple polygon), no `tube` key.

## Open edges are H-terminated by default

Every `hexfold` / `hexfold_scene` generate caps each carbon short of its
valence (3 for sp2, 4 for sp3) with an H at 1.09 Å along the missing
bond, as the last step after the relax and the geometry judgement, so a
render, an se report or a DFT handoff sees closed-shell edges. The block
records `terminated: {element: H, mode, count, hosts}` and the structure
carries the tag `terminated:h`; the findings still describe the carbon
net, and ports, regions and finding ordinals are unchanged (H atoms are
appended). `params.terminate` is `"H"` (default), `"ports-open"` (the
join ports' rim atoms stay bare so a later fuse can use them) or
`"none"`. A spec's own `terminate: inst.port = H` lines still work and
are not doubled: a capped atom is no longer short. Where open rims
converge (a Y's seam end), independently placed caps collide — the
terminator resolves that instead of minting overlapping H: hosts within
bonding reach are bond-closed (`terminate.closed` INFO) unless the bond
would make a 3- or 4-ring, dangling rim atoms out of reach (and one-bond
corners poking into the seam end) are trimmed and re-capped
(`terminate.trimmed` INFO). A 3-/4-ring is never closed: when both
hosts sit on an authored interface (port rim, seam, `bond` endpoint) and
cannot be trimmed, the deeper-clashing host stays uncapped
(`terminate.bare` WARN, `topology.terminated.bare`); the validator's
`small_ring_strain` is an ERROR (it fails the design rollup and se `propose`)
for any 3-/4-ring whose angles a ring that size cannot carry. A clash that can't be resolved (e.g. on an authored interface) fails
the build with `terminate.clash`. Parts built to be joined
should use `"ports-open"`: a join trims the caps off the ports it
consumes, but a part relaxed with capped rims before the join keeps that
rim geometry elsewhere. A join's own composite is not re-capped yet.

## Round tops — `top: "sphere"` and a rounded `top: "lid"`

The tube's
surface carries on past the tube as an authored fillet and a sphere (or a
hemisphere) and every top atom is held to it, like the foot.

```json
{"name": "q", "at": [15, 15], "n": 12, "radius": 5.0, "tube_len": 3,
 "top": "sphere", "top_R": 10.0, "top_fillet": 4.0}
{"name": "q", "at": [15, 15], "n": 12, "radius": 5.0, "tube_len": 3,
 "top": "lid", "top_fillet": 4.69}
```

- `sphere`: `n` a multiple of 6, `n >= 12`; any other `n` is refused with the
  reason. `top_R` (Å) and `top_fillet` (Å) are optional. A washer
  (`cap(6k,0) - hex(n/6-1)`, six heptagons), a `(6k,0)` bulge of `L`
  periods and a `cap(6k,0)` lid sit on the tube.
- `lid` + `top_fillet` rounds today's flat lid toward a hemisphere of the
  tube's radius `r`; `top_fillet` is at most `r`. Without `top_fillet` the lid
  is the flat lid, byte for byte. `top_R` belongs to `sphere` only.
- The planner (`plan_top`) builds each candidate (`k` in `r+3..r+5` with
  `r = n/6 - 1`, `L` in 1..3; a lid's candidates are how many tube atom rows
  the dome takes in) and keeps one that meets **five bars**: 0 ERROR, no
  non-bonded pair under 1.34 Å, tethered deviation p95 <= 0.3 Å, top bonds
  < 1.7 Å, θp max <= 12° (C60 is 11.6°). Among those it prefers the smallest
  relaxed p95 (below), then the narrowest `k`, then the shortest `L`. `L = 0`
  is never a candidate (it tears the net).
- `top_R` is a request: R is area-matched to the chosen build's atoms, and an
  authored `top_R` picks the `(k, L)` whose area-matched R is nearest.
  `top_fillet` default = `min(1.5 × R_min, R − r)` and at least 2 Å, where
  `R_min` is a conservative heuristic from the 12° bar and both shoulder
  curvatures (hoop `1/r` plus `1/R_t`), not a physical stability bound. At
  `n = 12`: `R_min` 2.70 Å, default 4.05 Å, under the room cap `R − r`
  (4.3 Å at R 9.0). An authored `top_fillet` above that room is refused.
- `open_pole: true` on a `sphere` (refused elsewhere) drops the `cap(6k,0)`
  lid: the bulge `out` rim stays open and the default H cap rings the apex
  with `6k` H, the instrument ring (closed top's plan row; pole numbers
  n/a). INFO `scene.top.open` gives rim C/H, mean z and radius;
  `topology.sites.ring` lists `{host, h, z_A, theta_deg, normal}` in the
  scene frame.

## Check sphere fillets and read stored top diagnostics

- Explicit sphere `top_fillet` below finite `R_min` is newly refused before
  planning as a **conservative authored-fillet input policy**. Equality
  clears only this check; other room/geometry limits remain. Input must be
  a positive finite number. Omitted room-capped
  defaults may fall below the heuristic and remain unchanged; lids keep their
  existing behavior. No clamp or physical stability verdict.
- `view='block'` adds stored top diagnostics: dedicated
  `scene.top.theta_p_band`, actual/limit in degrees and pass/miss/unknown
  from recorded tethered **scene** measurements, with analytic `R_min` in Å
  separately labelled. This read never regenerates or relaxes; missing,
  nonfinite or failed-build rows are unknown, never trial/grid zero passes.
  Existing saved report/findings remain unchanged. New generated reports
  also carry the dedicated finding (INFO pass/unknown, WARN miss).
- `plan["top_plans"][name]` stores `k`, `L`, the realised `R` and `fillet`,
  the tethered deviation p95 and θp max, `bars_met`, the relaxed p95, and the
  whole candidate grid. WARNs: `scene.top.R_mismatch` (realised R more than
  0.5 Å from the authored `top_R`), `scene.top.bar` (a bar missed on the
  scene), `scene.top.relaxed_shape`.
- **The stored shape is the tethered one.** `plan_top` also relaxes each
  candidate once with the tether off and measures its p95 distance from the
  authored surface; over 0.5 Å (the washer sphere on `n = 12` measures ~0.9 Å
  and drops the pole ~0.9 Å under the stick relax; MACE-MP small shows ~2 Å)
  the block carries `scene.top.relaxed_shape`: "tethered geometry stored;
  relaxes ~X Å flatter at the pole". It is judged on the planner's bare
  trial tube (no sheet); `scene.top.bar` uses the scene re-measurement.
  The stick number is a lower bound and does not rank tops: MACE separates
  tops the stick relax scores alike.
- Cost: **tabled tops are free** — a sphere with the default fillet at
  `n` = 12/18/24/30/36, and a lid with `top_fillet` = r rounded down to
  0.01 Å (4.69 at `n = 12`, 7.04 at 18, 9.39 at 24) come from the plan table
  (`planned: "table"`). Any other top plans live: a sphere ~35 s at
  `n = 12` (9 candidates); a lid ~20 s (4). The scene relax is not tabled:
  a scene with one `n = 12` sphere takes ~55 s. Refused before planning:
  more than one `sphere` per scene op or one with `n > 12`, tabled or not
  (spheres at 12 and 24 in one op relaxed 476 s); or live candidates over
  16 (sphere 9, each distinct `(n, top_fillet)` lid 4). Limits are per
  scene op: put **one round-top scene op per put**.
- Grammar (the CAD-style spec layer maps 1:1): `ball_on(R)` ↔ `top: sphere,
  top_R`; `round(r)` ↔ `top_fillet`; `lid_on` + `round(r)` ↔ `top: lid,
  top_fillet`.

## Scene refusals and limits

Refused (`GeneratorError`): a hole cell whose sheet seam is not the planned
three heptagons (hexfold fuse-phase fault, gr464341 — move the hole one
cell, esp. away from the 9→10 index boundary); features whose discs
overlap (reach = tube radius + `radius` + 1.5 Å); build errors.

Limits:

- `top="ball"` always carries WARN `scene.top.joint`: the fused (6,0)→C60
  neck is stick geometry in the scene. Isolated and seeded unmirrored it
  is a bonded GFN2-xTB minimum (six seam bonds 1.403 Å, 2026-10-11,
  gr464391 closed); the earlier opening was a mirrored seed. The sidewall
  `[2+2]` bud alternative (`extra`: `"b: fullerene(C60)\nb @
  <name>/(4,-7,A):0 [2+2]"`, site for `tube_len=4`) still opens inside a
  tethered scene (MACE-MP 2.6/3.6 Å), so it is not a scene recipe yet.
- `(18,0)` feet crumple (an open row).
- Fillet `radius` reaches ~3–8 Å at the narrowest frustum; beyond ~12 Å
  bonds stretch past 1.50.

Probe a selector at script time (`sites:`/`atoms:`/`frame:` against a
built object, no build) — [[precis-hexfold-probe-help]].

## Rules

- Counting is a diagnostic, not a gate; `geom.*` describes the stick
  preview, not matter.
- Coordinates are derived; the spec string (`topology.spec`) is the
  regeneration input.
- Bond-mode attachment sites come out `sp3` — bonds touching them get
  order 1; sp²–sp² bonds get the Pauling 4/3 aromatic order.

## See also

- [[precis-hexfold-seams-help]] — the equal-120 seam family: Y, seam tube, rail tube, fin
- [[precis-hexfold-probe-help]] — probe a sites:/atoms:/frame: selector at script time
- [[precis-se-atomic-help]] — the atomic generate op and its verbs
