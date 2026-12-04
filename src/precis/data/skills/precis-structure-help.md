---
id: precis-structure-help
family: science
title: precis — the structure kind (atomistic cells you can read as a graph)
summary: build a periodic cell + bond graph as typed ops, then probe it analytically (neighbours/coordination/line/plane/sphere/path/rings/fragments/diff/pov), relax it across fidelity levels (clean→ml→dft), and export POSCAR/extXYZ/CIF — no pixels; the graph + numbers are the interface
answers:
  - how do I build an atomistic cell and bond graph as typed ops?
  - how do I relax a structure through the fidelity levels (clean to ml to DFT)?
  - how do I probe coordination, rings, or fragments in a structure?
  - how do I export a structure to POSCAR or CIF?
  - how do I put a picture of a structure or se block into a draft figure?
  - does it matter where in the cell I put a dopant?
applies-to: structure/get, search with "t": "structure", structure/put, structure/edit, structure/delete
status: active
tags: design, verbs
kinds: structure
---

# precis-structure-help — atoms the LLM can *read*

**Never convert units yourself — always through the tools.** Write each quantity in the unit you have (`"[3 0 0] nm"`, `12 lbf`) and let the tool convert; for a conversion you need, use `calc` (`3 ft to m`). A hand conversion is a silent-error site this policy exists to remove.

A `structure` design is a **periodic cell filled with atoms + an explicit
bond graph** (ADR 0043) — the materials sibling of `cad` (0041) /
`pcb` (0042). You author it as **typed ops** and, instead of staring at a
render, **probe it as a graph + numbers**: "what's bonded to this atom?",
"what's under this adsorbate?", "which bonds cross the cleavage plane?",
"did that edit fragment the slab?". Postgres is canonical; the active design
is a small in-memory object, so every probe is exact and instant. Lengths
are **ångström**, positions are **fractional** (cell coordinates).

**Unit enclave.** `structure` is Å/eV-native — it
sits on ASE (`Atoms`, EMT, FIRE), whose own convention is Å/eV, and every
other kind that talks to it (`se`'s atomic-mode design↔atomistic boundary,
`precis_bio`'s fold-to-Scene projection) converts at *its own* seam, never
inside `structure`. Every length here — op args, `frac`/Cartesian
coordinates, `radius`/`reach`/`thickness`, `add_atom_site`'s `height` — is Å
unless a view's payload says otherwise; forces are eV/Å, energies eV. Never
pass a metre-scale or SI-derived number here expecting silent conversion.

No new verbs: `structure/put` (create/replace), `structure/edit` (apply ops / relax),
`structure/get` (list / TOC / probe / nav / runs / export), `search` with `t` = `structure` (by **intent**),
`structure/delete` (soft-retire), plus `structure/tag`/`structure/link`.

A `pathway` run (`precis-pathway-help`) doesn't have its own atom-graph
kind — each relaxed/NEB intermediate along the reaction network is written
here, as a `structure` design, and drilled into with the probes/views this
skill documents (`get {"path": "structure/get", "id": "<handle>", "view": "<atom|runs>"}`).

## Handles & atom names

- A design has an `st<id>` handle (shown in the TOC).
- Each atom's identity is a **model-wide number** — minted in creation
  order and **never recycled** (a vacancy doesn't free its number). Display
  shows the number under the atom's live element: `Pd1`, `O37`, `Al12`.
- Design-scoped address: `st7#28` (`st7#Pd28`, the displayed name, resolves
  the same atom). Atoms in different designs are unrelated even with the
  same number.
- **`set_element` changes the displayed name.** Transmuting `Pd28` → Cu
  shows **`Cu28`** — the number is the identity and the letter follows the
  live element, so no stale element can ride a name.
- An op's atom arg also accepts the atom's **stored key** `a<El><n>`
  (minted per element at creation, kept forever as an alias — `Cu28`'s key
  stays `aPd28` after the swap) and the bare number `"28"`. Views, findings,
  eyes and measures print display names.
- A bond crossing a cell wall carries a **periodic image offset** `[i,j,k]`:
  `Pd1 — Pd2[−1,0,0]` bonds Pd1 to Pd2's image one cell back along **a**.

## The spatial eye — `extent=...` on `~<focus>`

`get {"path": "structure/get", "id": "st<id>~<focus>", "extent": "<rung>"}` — the same
fisheye ladder as every kind (`kwd | summary | verbatim | fisheye |
fisheye+1hop | fisheye+2hop`), focused on the bond graph instead of the
link graph. `st<id>#<n>` is an accepted alias for `st<id>~<n>` (a number,
display name or stored key all resolve the atom).
Focus forms: `<atom>` / `#<atom>` (one atom), `find:element=<El>` or
`find:undercoordinated`, `pi:<id>[/rings|/aromatic]` (a perceived π
system — `pi:` also works as a region selector on an se block that binds
the structure, `precis-se-regions-help`). `fisheye` shows the graduated
bonded shell (bond lines at hop 1, element groups at 2–3, counts at
4–6) and the π line (`rings <sizes> · sys st<id>~pi:<id>`). `+recall`
refuses — an atom has no embedding. A stored observation ray
(`{'op':'ray', name, origin, direction, length}`, Å) reads with
`view='ray'`/`'rays'` and `st<id>~ray:<name>` — `precis-se-regions-help` §Observation rays.
`view='inspect'` (`probe=ray|section|overlap|thickness`, Å, nothing stored):
same skill §Ad hoc probes.

## Author a design — `structure/put` with `text` as JSON

The payload is JSON: a **cell** + a list of **ops**. Atoms wrap into the
cell, so you can place one *outside* `[0,1)` and it folds back in.

```python
create {"path": "structure/put", "id": "pd111", "text": "{\n  \"cell\": {\"a\": 8.4, \"b\": 8.4, \"c\": 24.0, \"pbc\": [true, true, false]},\n  \"description\": \"Pd(111) 3-layer slab for OH adsorption screening\",\n  \"ops\": [\n    {\"op\": \"add_atom\", \"element\": \"Pd\", \"frac\": [0.0, 0.0, 0.20]},\n    {\"op\": \"add_atom\", \"element\": \"Pd\", \"frac\": [0.33, 0.33, 0.30]},\n    {\"op\": \"add_atom_site\", \"element\": \"O\", \"site\": {\"type\": \"top\", \"anchors\": [\"aPd2\"]}},\n    {\"op\": \"add_atom_site\", \"element\": \"H\", \"site\": {\"type\": \"top\", \"anchors\": [\"aO1\"]}, \"height\": 0.97},\n    {\"op\": \"add_bond\", \"i\": \"aO1\", \"j\": \"aH1\", \"order\": 1},\n    {\"op\": \"constrain\", \"atoms\": [\"aPd1\"], \"kind\": \"fixed-all\"}\n  ]\n}"}
```

- **`cell`**: `{a,b,c,alpha?,beta?,gamma?,pbc}` (lengths/angles, °) **or**
  `{lattice: [[…],[…],[…]], pbc}` (explicit 3×3, Å). `pbc` is per-axis
  `[bool,bool,bool]` — a hand-authored vacuum-gap cell is `[true,true,false]`;
  the **`slab` op** ignores it and emits `(true,true,true)` (ASE convention —
  the vacuum gap is geometric, not a pbc flag).
- **A periodic cell tiles — a lone defect has no absolute position.**
  Placements that differ only by a lattice translation (or an in-plane
  rotation/mirror) are the same crystal; only the relative offset between
  species is physical, capped by the cell size. Quest candidate structures
  are stored canonicalized into one reference frame
  (`precis.structure.canonical`).
- **`description`** makes the design findable by purpose (folded into the
  one search card). Optional, recommended.
- `structure/put` applies the ops eagerly and echoes the TOC, so a bad op surfaces
  immediately. Re-`put`ting a slug **replaces** it (old atoms/bonds
  soft-retired, recoverable). Atom numbers mint in creation order.

## Import a CIF or a database record

`create {"path": "structure/put", "id": "<slug>", "cif": "<text>"}` (or `'cif_url'`)
builds a design from a CIF; `get {"path": "structure/get", "source": "<qmof|core-mof|catalysis-hub>", "config_id": "<config_id>"}` pulls one database
record as a read-only design. Caps, refusals and provenance:
`precis-structure-import-help`.

## Clone a design — `structure/put` with `derive_from`

Branch a NEW design off an existing one instead of retyping the whole
`text=` payload — the dopant-variant / endpoint-pair door. `derive_from`
names the parent (slug or `st<id>`); `id=` is the new slug (an existing
one refuses); `ops` ride their own argument (never `text=`) and are the same table
as `structure/put`/`structure/edit`, minus `relax` — relax is a compute step on the result,
not part of a clone. The parent's atoms, numbers, cell, constraints and
site markers carry over untouched, and the child is auto-linked
`derived-from` its parent. The ack ends with a pairability line —
"atoms preserved … NEB-pairable with <parent>" when the atom set
survived (an NEB endpoint pair needs it — precis-structure-slab-help),
"atom set changed" when an op added or removed atoms.

```python
# A Mn-doped twin of an existing Ni/Co slab — one set_element on a host
# site, no from-scratch rebuild:
create {"path": "structure/put", "id": "ni_co_mn", "derive_from": "ni_co", "ops": [{"op": "set_element", "atom": "aNi14", "element": "Mn"}]}
```

The parent is untouched, so a before/after `view='diff'` reads cleanly.

## Author a design — the ops table

### The ops (also used by `structure/edit`)

| op | args | effect |
|----|------|--------|
| `set_cell` | `lattice` or `a,b,c,…` + `pbc` | redefine the cell |
| `slab` | `element`, `size:[nx,ny,nz]`, `vacuum?`, `fix_layers?`, `a?` | **bulk template** — build an fcc(111) metal slab; **clears the scene** and sets the cell + `pbc (true,true,true)` (ASE-exact atom order, so autocatpath can inject it). Omit the top-level `cell`. `size` is `nx×ny` in-plane repeats × `nz` layers — the cell tiles, so one substitution = 1/(nx·ny) ML coverage. `fix_layers` is an **integer count** of *bottom* layers to freeze (`2` = bottom two layers), **not** a list of layer indices. |
| `add_atom` | `element`, `frac:[fa,fb,fc]`, `site?`, `charge?` | place an atom at a raw fractional coordinate (wraps into the cell) — an escape hatch; on a slab reach for `add_atom_site` first (a hand-typed z buries the adatom inside the metal — preflight rejects an unmarked atom below the top layer). `site` is **declared intent only**, exactly `"subsurface"` or `"interstitial"` — the one legal raw-coordinate below-surface placement: preflight waives the buried verdict for a marked atom (reported as a note) but still fails a hard overlap. `charge` is the declared formal/net charge (integer, default 0 — e.g. a quaternary N `+1`, a carboxylate O `-1`); feeds the charge-aware valence budget |
| `add_atom_site` | `element`, `site:{type:"top"\|"bridge"\|"hollow"\|"fcc"\|"hcp", anchors?:[atoms], near?:atom\|element}`, `height?` | place an atom by **naming** a site (1/2/3/3/3 anchors) instead of guessing coordinates — `xy` = the anchors' centroid, `z` = the anchors' top + `height` (Å; default the covalent-radius sum of anchor + placed element). **Omit `anchors`** and precis picks a free site of that type on the slab's top layer (nearest `near`, else the cell centre) — no atoms to guess (`precis-structure-slab-help`) |
| `add_adsorbate` | `species:"H"\|"O"\|"N"\|"OH"\|"H2O"\|"NH"\|"NH2"\|"NH3"\|"C"\|"CH"\|"CH2"\|"CH3"\|"CH4"`, `site:{…}` (as above), `height?`, `rotate?` (angle with unit, `"30deg"` or `"0.5 rad"`, about the surface normal; bare nonzero is rejected) | place a whole adsorbate **group** on a named site — binding atom placed like `add_atom_site`, the rest at the species' gas-phase internal geometry, intra-group bonds minted. The upright orientation is a **pre-relaxation starting guess**, not an adsorbed equilibrium — relax after placing. The CHₓ species bind through C (CH₄ sits one H down, a physisorption guess; CH₃/CH₂/CH have the H's up) |
| `transfer` | `atom`\|`from`, `to`, `distance?`, `order?`, `direction?` | move ONE atom onto an acceptor along the acceptor's open coordination direction (default distance = covalent-radius sum) — the bond-swap step of a reaction endpoint. The moved atom's declared bonds drop and `atom`–`to` is minted. `from` picks the atom bonded to it nearest `to`; a tie refuses, naming the candidates — pick with `atom` |
| `move_group` | `atom`, `site:{…}` (as above), `height?` | rigidly move the whole declared-bond fragment containing `atom` so `atom` lands on the site; refuses when the fragment holds a fixed atom or a slab atom (slab = the largest connected metal cluster, so a dopant inside it counts as slab) |
| `move_atom` | `atom`, ONE of `site:{…}` (as above) \| `frac:[fa,fb,fc]` \| `onto:"<atom>"`; `height?` (site only) | reposition ONE atom, number/element/declared bonds kept — the NEB-pairable single-atom move (`vacancy`+`add_atom` re-numbers): `site` for a displaced adsorbate, `frac`/`onto` (another atom's position) for a lattice hop. Refuses a fixed atom; never re-bonds — `transfer` re-bonds, `move_group` carries a fragment |
| `set_element` | `atom` or `site:{type:"top"\|"subsurface", near?}`, `element` | transmute — **number & position kept; the shown letter follows the new element** (see below); `site` picks a host of that slab layer |

## Author a design — the edit, bond and marker ops

The rest of the op vocabulary, also used by `structure/edit`:

| op | args | effect |
|----|------|--------|
| `vacancy` | `atom` \| `atoms:[…]` \| `site:{type:"top"\|"subsurface"\|"bottom", element?, near?, count?\|fraction?}` | remove atom(s) — numbers not recycled; `site` picks from the named z-layer of `element`'s own sublattice (an anion like N resolves too) or the slab's majority host, and `count`/`fraction`>1 removes an **ordered** vacancy set by greedy farthest-point selection — the seed nearest `near`, each next pick the atom farthest from those already chosen (the boridene/defect-ordered derivative off a relaxed parent) |
| `displace` | `atom`, `vector:[dx,dy,dz]`, `cartesian?` | move one atom, **number preserved** (Cartesian Å by default; `cartesian:false` for a fractional delta) — use it, not `vacancy`+`add_atom` (new number), to build an atom-matched NEB final state |
| `add_bond` | `i`, `j`, `order?`, `image?:[i,j,k]` | declare a bond (intent) |
| `remove_bond` | `i`, `j` | drop a declared bond |
| `constrain` | `atoms:[…]`, `kind` | `fixed-x|y|z|all` — freeze axes (use sparingly) |
| `eye` | `name`, `atoms:[…]`, `reach?`, `for?` | drop/replace a named eye — see Eyes & measures |
| `measure` | `kind`, `atoms:[…]`, `direction?`, `goal?`, `strength?`, `for?` | pin a measurement with an optional graded goal |
| `unmark` | `name` | retire an eye by name |
| `remove_measure` | `kind`, `atoms:[…]` | retire a measure |

## Assemble rings and fragments, then relax the structure

| op | args | effect |
|----|------|--------|
| `ring` | `element`, `n:3-12`, `aromatic?`, `center?:[x,y,z]`, `normal?:[nx,ny,nz]`, `bond_length?` | mint a regular n-gon ring (Cartesian plane through `center` ⟂ `normal`); `aromatic:true` → order-1.5 aromatic bonds + `hybridization:sp2` on each atom, else order-1 pairwise bonds |
| `attach` | `from`, `to`, `order?`, `distance?`, `direction?:[x,y,z]`, `from_direction?:[x,y,z]` | rigidly move the whole fragment containing `from` so it bonds to `to` (aligned to `to`'s open coordination direction); `from`/`to` already in the same fragment is rejected — use `add_bond` for a ring closure |
| `import_fragment` | `design`, `offset?:[x,y,z]` | copy another design's atoms + declared bonds in as a positioned fragment (handler-level; response echoes the old→new key mapping so a follow-up `attach` can reference the new atoms) |
| `from_smiles` | `smiles`, `offset?:[x,y,z]`, `seed?` | mint a whole organic fragment from a SMILES via rdkit ETKDG (needs `precis-mcp[chem]`); deterministic per `(smiles, seed)`; aromatic atoms get `sp2` + order-1.5 `aromatic` bonds; declared formal charge carries in (`[N+](C)(C)(C)C` → `charge:+1`); best-effort MMFF cleanup never fails; v1: geometry + charge only |
| `relax` | `fidelity?`, `steps?`, `model?`, `cell?`, `fmax?`, `dispersion?` | terminal op — see the ladder below |

**Bonds are intent, not a DFT input.** Declare the bonds you mean; the
geometry gets fixed by `relax`, and DFT consumes positions + cell (bonds are
dropped on export). Auto-detected bonds from geometry show up in
probes tagged `inferred` — you always see the best picture of reality.
A design whose stored graph is empty (rejected or never relaxed — atoms
and a cell only) still reads back its inferred adjacency: `view='bonds'`,
the `bonds_*`/`path`/`rings`/`fragments`/`diff` nav views and the TOC
bond/fragment counts all use it.

## Build a slab — `precis-structure-slab-help`

The `slab` op walkthrough, adsorbate site placement and the
IS/FS endpoint-pair workflow moved to `precis-structure-slab-help`.

## Edit — `structure/edit` with `ops`

```python
create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "add_atom_site", "element": "O", "site": {"type": "top", "anchors": ["aPd2"]}}, {"op": "add_bond", "i": "aO2", "j": "aPd2"}]}
```

Each saved edit bumps the design version; a dispatched relax defers saving to its job. A graph edit invalidates any prior relax.

`create {"path": "structure/edit", "id": "<slug>", "ops": [], "dry_run": true}` applies graph ops
in memory and returns the resulting TOC. It leaves the saved design and
version intact. If the ops include a relax, preview checks the relax options
and reports its route without running relax or creating a job. The preview
omits the saved relax summary, geometry tier and per-atom forces.

## Read the TOC — `structure/get` with an `id`

```python
get {"path": "structure/get"}  # list all designs
get {"path": "structure/get", "id": "pd111"}  # the TOC head: formula · natoms · pbc · bonds · bbox · validate counts
get {"path": "structure/get", "id": "pd111", "view": "atoms"}  # the per-atom table
```

The TOC is the **one round-trip overview**: the structure's title, cell
summary, composition, pbc, bond count, bounding box, validator
error/warning counts and the last relax envelope (if any). The per-atom
rows (element · fractional position · coordination · fixed) always live
behind `view='atoms'` — the head itself is the whole default read.
`structure/put`/`structure/edit` echo the same head. A symmetry-
reduced (Wyckoff-orbit) collapse is a later increment.

`view='stats'` is the geometry digest: bond lengths per element pair
(count · mean ± std · min..max Å with the extreme labels), bond angles
per centre element split by ring size, and POAV1 θp per 3-coordinated
atom beside references (sp2 C–C 1.42 Å; θp graphene 0, C60 11.6, sp3
19.47), stamped with the geometry tier measured (`relax[…]` or
`unknown`). The TOC head carries a one-line digest of the same numbers.

## Probe it — `structure/get` with `view`

All probes are exact, in-memory reads over the graph + geometry. Distances
and angles are **minimum-image** (MIC) — they see across cell walls.

### Graph & coordination

```python
get {"path": "structure/get", "id": "pd111", "view": "atom", "atom": "aPd2"}  # config + neighbour shell + coordination + fixed + per-atom |F| (if a run has forces)
get {"path": "structure/get", "id": "pd111", "view": "atom", "atom": "aPd2", "run": 7}  # pin a specific run's per-atom force (else: current-version run, else a cheap EMT estimate)
get {"path": "structure/get", "id": "pd111", "view": "neighborhood", "atom": "aPd2", "radius": 3.0}  # the coordination shell within R Å (`center` also accepted)
get {"path": "structure/get", "id": "pd111", "view": "bonds"}  # the whole bond list (order · kind · provenance · image)
get {"path": "structure/get", "id": "pd111", "view": "find", "element": "Pd", "undercoordinated": true}  # select atoms by predicate
get {"path": "structure/get", "id": "pd111", "view": "validate"}  # leads with a count-by-(severity, rule) table; DRC, two tiers: errors (overlaps/valence/bond length — these gate a
#    cloud relax; the valence budget is charge-aware, so a declared N+/O-/etc.
#    is judged against ITS state, not luck) + advisory warnings (VSEPR angle
#    strain, twisted π bond, 3-/4-ring, hybridization conflict, an
#    out-of-typical-range metal coordination number, an unmodeled charge
#    state — never block anything)
#    The overlap error's floor is 0.6 × (r_a + r_b) Å, per pair, from these
#    single-bond covalent radii (Å; Cordero 2008): H 0.31, He 0.28, B 0.84,
#    C 0.76, N 0.71, O 0.66, F 0.57, Si 1.11, P 1.07, S 1.05, Cl 1.02,
#    Br 1.20, I 1.39, Ni 1.24, Cu 1.32, Pd 1.39, Pt 1.36, Au 1.36.
#    Any other element uses 1.50 Å. The finding reports the floor as
#    `expected` (rounded to three decimals). The largest floor for two
#    listed elements is 1.668 Å (e.g. Pd–Pd). Two fallback radii give 1.80 Å.
```

## Probe it — space, topology and point of view

The same exact, minimum-image reads, by region, by graph shape and from one
atom or fragment's point of view.

### Spatial — the CAD ray / plane, retargeted to atoms

Geometry args are **Cartesian** (Å); accept a list `[x,y,z]` or a
comma-string `"0,0,5"`.

```python
# 1D — a ray: atoms within `radius` of the line, ordered along it (channels, columns)
get {"path": "structure/get", "id": "pd111", "view": "line", "origin": [0, 0, 0], "direction": [0, 0, 1], "radius": 1.5}

# 2D — a layer slice: atoms within `thickness` of a plane, as labelled in-plane (u,v) coords
get {"path": "structure/get", "id": "pd111", "view": "plane", "point": [0, 0, 5], "normal": [0, 0, 1], "thickness": 1.0}

# bonds that cross a plane — what stitches two layers (cleavage reasoning), image-aware
get {"path": "structure/get", "id": "pd111", "view": "bonds_through_plane", "point": [0, 0, 5], "normal": [0, 0, 1]}

# bonds inside/crossing a sphere — the local bonding environment around a point
get {"path": "structure/get", "id": "pd111", "view": "bonds_in_sphere", "center": [4.2, 4.2, 6.0], "radius": 3.0}
```

### Graph topology & diff

```python
get {"path": "structure/get", "id": "pd111", "view": "path", "a": "aO1", "b": "aPd2"}  # shortest bond path (or "disconnected")
get {"path": "structure/get", "id": "pd111", "view": "rings", "max_size": 8}  # smallest cycles — find sp² 6-rings
get {"path": "structure/get", "id": "pd111", "view": "fragments"}  # connected components: "slab + 3 adsorbates"
get {"path": "structure/get", "id": "pd111", "view": "diff", "other": "pd111_v0"}  # vs another design: RMSD · per-atom move · bonds/atoms broken/formed
```

`fragments` answers "did this edit break the structure apart?"; `diff` is
the single most insightful view of what a relax (or an edit) actually did.

### Point of view — the embodiment readout

One uniform readout whatever you focus on — an atom, or a fragment (a ring
from `rings`, a molecule from `fragments`):

```python
get {"path": "structure/get", "id": "pd111", "view": "pov", "support": "aO1", "reach": 3.0}  # i_am=atom
get {"path": "structure/get", "id": "pd111", "view": "pov", "support": ["aC1", "aC2", "aC3", "aC4", "aC5", "aC6"], "reach": 3.0}  # i_am=fragment
```

Returns **`i_am`** · **`i_include`** (the support) · **`i_touch`**
(within reach, nearest-first). `pov` is the *stateless* readout; an **eye**
is the persisted, named form — see below.

## Eyes & measures — persisted, re-evaluated markers

Unlike a `pov` (recomputed each call), an **eye** or **measure** is *saved*
on the design and **re-evaluated after every edit/relax**, so its value +
verdict stay live. Anchors are atom **keys** (stable identity — a display
name resolves the same atom), so a marker
survives an edit.

```python
# a named navigation handle over a support set
create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "eye", "name": "active_site", "atoms": ["aPd12"], "reach": 3.0, "for": "the reactive Pd"}]}

# a pinned measurement with a graded goal
create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "measure", "kind": "distance", "atoms": ["aH1", "aPd12"], "direction": "target", "goal": {"target": 2.4, "tol": 0.1}, "strength": "soft", "for": "keep the H bound"}]}

get {"path": "structure/get", "id": "pd111", "view": "markers"}  # eyes + measures, live
```

- **measure `kind`**: `distance`/`bond_length` (2 atoms) · `angle` (3) ·
  `coordination` (1). **`direction`**: `min|max|target`. **`goal`**:
  `{target,tol}` or `{min}`/`{max}`. **`strength`**: `hard|soft|gauge` —
  `soft` downgrades a failure to a warning, `gauge` has no verdict. Retire
  with `unmark`/`remove_measure`.
- A marker whose atoms are later removed reads **`dangling`** (legible, not an
  error).

## Lineage — `structure/link` (relate designs)

```python
# a derived design points back to its parent
create {"path": "structure/link", "id": "pd111_h", "target": "structure:pd111", "rel": "derived-from"}
```

`derived-from` (⇄ `derived-into`) records that one design came from another
— e.g. an LLM-proposed edit branched to a new slug. Read both directions
with the store's link queries; the web viewer renders the lineage.

**Design provenance — link a design to the paper(s) that motivated it**,
with a one-line rationale:

```python
create {"path": "structure/link", "id": "pd111_cu", "target": "paper:yaghi-2023", "rel": "cites", "note": "Cu-doped this facet because Yaghi 2023 showed it lowers the N–O scission barrier"}
```

The TOC and web detail page surface these links (paper, DOI, your `note`);
re-linking the same edge updates the note. To *find* the papers, use the
literature view below.

## Relax — the fidelity levels (`{"op":"relax", …}`)

One verb, a `fidelity` rung from fast-and-rough to slow-and-correct. Run it
as a terminal op in `structure/put`/`structure/edit`. The relaxed geometry is written back onto
the design and **every run is recorded** (see `view='runs'`).

| fidelity | backend | needs | when |
|----------|---------|-------|------|
| `clean` (default) | pure geometry repair (ours) | nothing | fix overlaps / sub-covalent bonds — "make the stupid geometry sane" |
| `emt` | ASE EMT + FIRE (ours) | nothing | cheap approximate energy/forces on `{Al,Ni,Cu,Pd,Ag,Pt,Au,H,C,N,O}`; never dispatches |
| `xtb` | tblite GFN2-xTB + FIRE | `[estimate]`; aarch64 nodes use a wheelhouse build | hexfold's relaxer of record; light elements, atoms-only; always dispatches like `ml` — never runs in-request (gr496562) |
| `ml` | ASE + MACE-MP-0 / CHGNet | `[dft-ml]` | cheap, physical pre-relax before any DFT |
| `ff` · `dft-fast` · `dft-tight` | rented | later | progressively more correct |

`emt` and `xtb` have no variable-cell mode; an element outside `emt`'s set
raises `Unsupported` with a "use fidelity='ml'" hint. `converged` is the
optimiser's own verdict: a run stopped at the step cap is *attempted,
non-converged*, never "converged at the last step".

```python
create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "relax", "fidelity": "clean"}]}
create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "relax", "fidelity": "ml", "steps": 200}]}
```

`clean` is always available and **has no energy** — asking for its energy
gives a defined "undefined" (shown as `—`), not a fake `0`. `ml` and up
return real energy + forces. A rung whose backend isn't installed **on this
host** doesn't crash — it dispatches to the GPU node as a `struct_relax` job
(see "Energy rungs run on the GPU node" below), never a bare error. `relax`
honours `fixed` constraints — a frozen atom never moves.

**`dispersion=True` on the `ml` rung** adds a DFT-D3 correction — turn it
on for anything held together by **van der Waals contact** (host–guest,
interlocked mechanical bonds, stacked aromatics); the MLIP's receptive
field reads those as barely bound otherwise. Part of the calculator's
identity (run-cube keys on it; `view='runs'` shows it). Local-only;
`model='chgnet'` has no D3 and rejects the flag.

```python
create {"path": "structure/edit", "id": "rotaxane", "ops": [{"op": "relax", "fidelity": "ml", "dispersion": true}]}
```

```python
get {"path": "structure/get", "id": "pd111", "view": "runs"}  # the compute history: fidelity · converged · steps · energy · max_force
```

## Completion reads

`get {"path": "structure/get", "id": "<design>", "view": "completion"}` returns the shared
v1 completion envelope; `completion_digest` gives a human-readable summary —
one geometry/run/request snapshot, read-only (`next.can_submit` always
false). Optional args (`requested_display`, `shown_geometry_token`,
`selected_run_id`, `history_limit`/`request_limit`) take lossless number
tags (`{"$int":"12"}`); a missing/foreign run never selects another.

## Relax — the GPU dispatch path

### Energy rungs run on the GPU node — no todo needed (ADR 0044)

A rung with no local backend (a real `dft`/`ml` relax on a worker without
the kernel) is **derived compute**: `structure/edit`/`structure/put` dispatches a `struct_relax`
job to the GPU node and returns immediately. The job parents on the
**structure itself** — you do *not* need to create a todo first (that
requirement is gone). The relaxed geometry lands in the run-cube on
completion; poll `view='runs'`. An identical relax — same geometry, same
rung — can be a **zero-compute cache hit**. Dispatched rungs (always `xtb`)
look up the cache inside the job; locally available rungs can hit inline.

**Preflight before the GPU spend.** A dispatched edit runs `validate` as a
hard reject (overlap / over-valence / impossible bond, naming the pair),
then queues its input snapshot and returns the job id without saving a
structure revision. A queued preflight run makes it visible immediately;
it has no computed forces or convergence claim. The worker completes that
same run. An existing `last_relax` result stays visible while work waits.
The cache-hit path closes the preflight as `skipped`; a refusal closes it as `failed`.
Inside the job: cache lookup, `clean` pre-relax
(`preflight='emt'` for EMT), cache re-check, MLIP gate and save/perception.
A repair that adds validator errors is discarded: the job uses the input
geometry and records a warning on the run. If the design changed while the
job waited, it refuses the stale save; request relax again. A plain local
`clean`/`emt` to fix a clash is never gated by the dispatch validator.

```python
create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "relax", "fidelity": "dft"}]}  # dispatches, then poll view='runs'
```

**Want an intentful task to block on the build?** `requested_by=<todo_id>`
on the relax op links the todo to the job and arms `derived_job_succeeded`,
so it closes when the relax converges (`child-failed` bubble otherwise);
two tasks requesting the same relax share one job.

```python
create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "relax", "fidelity": "dft", "requested_by": 4821}]}
```

## Molecular dynamics — `mode='md'` (`struct_md`)

An MD run is a **job**, never an edit: `structure/put` with `mode='md'` mints a
`struct_md_runs` row plus a `struct_md` job on the GPU node and returns
immediately — the trajectory lands on the row on completion (gr606465).
Thermostat: **NVT Langevin** (Maxwell–Boltzmann init, COM drift removed);
calculator: `fidelity='ml'` = MACE-MP-0 / CHGNet (the `model=` knob),
`fidelity='emt'` = the always-on ASE smoke rung — no GPU spend for a
setup check. Held atoms (`fixed`, e.g. `fix_layers` on a slab) stay
pinned; a design with *every* atom held refuses.

```python
create {"path": "structure/put", "id": "pd111_o", "mode": "md", "fidelity": "ml", "model": "mace_mp", "temperature_k": 300, "timestep_fs": 1.0, "steps": 1000}
# 1000 × 1 fs = a 1 ps NVT run; knobs: friction_per_fs, traj_every,
# rdf_rmax_A, rdf_nbins, seed. Poll:
get {"path": "structure/get", "id": "pd111_o", "view": "md"}                 # run list
get {"path": "structure/get", "id": "pd111_o", "view": "md", "run": "<N>"}
# scalars + MSD series + RDF first peaks
get {"path": "structure/get", "id": "pd111_o", "view": "md", "run": "<N>", "trajectory": true}                       # extXYZ frames
```

Requests are content-addressed (geometry · fidelity · model · params ·
code version): an identical succeeded run is a zero-compute cache hit, an
in-flight one collapses onto it. Mints are capped per UTC day
(`PRECIS_STRUCT_MD_DAILY`, default 20); `requested_by=<todo>` blocks on
the job like a relax.

## Electronic descriptors — `mode='analyze'` (`electronic_analysis`)

Screening gives energetics, never mechanism — the ML potential has no
charge response. `structure/put` with `mode='analyze'` mints one `electronic_analysis`
job: a DFT **single point on the stored geometry** (same GPAW container
lane as the relax, no relaxation) that stamps orbital-level descriptors
onto the design (gr592999):

- **Bader charges** per atom (dopant + neighbours) → `struct_runs.charges`;
- **d-band centre and width** of the dopant set and the surface set;
- **projected d-DOS at the dopant** (the curve rides the run's params);
- **pCOHP + ICOHP(E_F)** for each named bond (e.g. `Pd-N`, `Pd-O`, `M-N`), in eV, from the LCAO Hamiltonian and k-weighted occupations (LCAO mode only).

```python
create {"path": "structure/put", "id": "ta_fcc1", "mode": "analyze", "dopant": ["a3"], "surface": ["el:Pd"], "bonds": [{"name": "Pd-N", "a": "el:Pd", "b": "el:N"}], "bond_cutoff": 1.3}
# dopant: label, or 'el:Ta'; surface default: most common el; bond_cutoff optional
get {"path": "structure/get", "id": "ta_fcc1", "view": "electronic"}          # the table
get {"path": "structure/get", "id": "ta_fcc1", "view": "electronic", "other": "pd111_clean"}               # side-by-side compare
```

Every descriptor is honest `computed`/`unavailable` + reason (e.g. no
`bader` binary in the image) — a partial result still lands. Dedupe
keys the whole request — spec + `dft` block, atom-label map the
selectors resolve against, and design version: an identical request
reads the completed run, an in-flight one collapses onto its job,
but a re-`put`/`edit` (which bumps the version even on identical
geometry) mints a fresh single point. `requested_by=<todo>` blocks on
it like a relax. The frontier summary reports `mechanism evidence:
present|absent` per candidate — present only when a run computed ≥1
descriptor on the *current* geometry.

## Cheap-tier Tc — `mode='tc'` (gr709908)

Superconductivity quests rank candidates on a mechanism/Tc rubric that
total energy cannot answer. `structure/put` with `mode='tc'` is the approved cheap tier:
**Hopfield–McMillan λ + Allen–Dynes T_c**, computed synchronously (no
job) from caller-supplied inputs and stamped as `meta.last_tc` — the
frontier row then carries `lambda_ep`/`tc_k`/`omega_log_k` measures,
`mechanism evidence: present`, and a `· tc: <verdict>` trailer.

```python
create {"path": "structure/put", "id": "nbn_slab", "mode": "tc", "n_ef": 1.0, "theta_d": 275, "note": "n_ef from electronic run r45"}
# n_ef: DOS at E_F, states/eV/atom (both spins), from the DFT run — required
# theta_d: Debye temperature, K — elastic constants via Anderson
#   average-velocity, or Γ-point phonons; required unless omega_log is given
# note: optional provenance
```

`omega_log` (K) overrides the ω_log ≈ 0.75·θ_D shortcut;
`"i2": {"Nb": [lo, hi]}` overrides a per-element ⟨I²⟩ table entry
(eV/Å²). The receipt is one row: λ, ω_log, T_c at μ* = 0.10 and 0.13,
the ⟨I²⟩-table lo→hi band (≈ factor 2), and the verdict —
`phonon-mediated plausible | weak | absent`. Like `last_electronic`,
the stamp is versioned: an edit retires it with the geometry. It is a
hypothesis-generator, not a DFPT measurement — real λ is the deferred
tier-2 lane (QE ph.x/EPW on top candidates).

## Search, don't guess — `struct_search`

A `struct_search` job runs an AGOX/GOFEE surrogate search — in-process
on the GPU node, MACE as the oracle — over a confined box on a seed
slab, instead of a hand-placed adatom. It returns the lowest-energy
distinct configurations it found, not the one you guessed. Submit it
as an ad-hoc job parented on the seed (see `precis-job-help`):

```python
create {"path": "job/put", "job_type": "struct_search", "executor": "ssh_node", "parent_id": "<seed structure ref id>", "params": {"seed_ref_id": "<seed structure ref id>", "on_version": "<seed's current version>", "box": [[0.0, 1.0], [0.0, 1.0], [0.5, 0.65]], "add": {"Pd": 2, "N": 1, "O": 1}, "algo": "gofee", "budget": 200, "top_k": 10, "timeout_s": 7200}}
# box: fractional bounds; add: stoichiometry placed in the box
# algo: "gofee", or "basin_hopping" / "random"
# budget: oracle evaluations, capped at 1000
```

The **whole seed slab is frozen** — only the `add` atoms move. Relax a
returned candidate (the ladder above); the search never relaxes itself.
`box`/`add` need a seed periodic in both in-plane axes — a free cluster
is rejected. Returns up to `top_k` new `structure` rows, `derived-from`
the seed, tagged `search:agox` with `meta.search` (`algo`, `budget_used`,
`oracle_energy_eV`, `rank`, …); the `ml` energy is on the run-cube —
oracle calls never hit the relax cache.

## Find a design — `search`

```python
search {"t": "structure", "q": "OH on Pd(111)"}  # by intent (hybrid)
search {"t": "structure", "q": "catalyst surface", "mode": "semantic"}
search {"t": "structure", "q": "palladium", "mode": "lexical"}  # keyword
```

Each design carries **one** embeddable card (title + composition + your
`description`), so search lands on **intent**, not coordinates — and joins
the cross-kind fan-out `search {"q": "…"}`. Hits are design-level
(`st<id>`); open one with `get {"path": "structure/get", "id": "<slug>"}`. The `gen` column names the
generator that built a hit plus its key params
(`hexfold_scene rows=6 periods=8 …`, `—` for a hand-authored design).

### From a structure to the literature — `structure/get` with `view='literature'`

```python
get {"path": "structure/get", "id": "pd111_cu", "view": "literature"}
```

Assembles a query from the design itself — its `description` + host metal(s),
adsorbate, and facet read off the composition (every metal of an alloy is
kept) — and runs it against the **paper** corpus, returning the generated
query (so you can refine it) plus the ranked hits. Deterministic: same design
→ same query, no model call. Pair it with a paper-provenance `structure/link` (above) to
record which of the hits actually motivated the design.

### The surface-Pourbaix validity map — `structure/get` with `view='pourbaix'`

```python
get {"path": "structure/get", "id": "pd111", "view": "pourbaix"}
```

The resting-state termination map over (U_RHE, pH) folded from the
design's `surface_coverage_scan` jobs: validity regions per U interval,
boundaries with propagated and model-form bands kept apart, the bulk
Pourbaix verdict as a labelled overlay. `no anchors` until a scan lands;
SVG at `/pourbaix/<handle>`.

### The reaction staircase — `structure/get` with `view='staircase'`

```python
get {"path": "structure/get", "id": "pd111", "view": "staircase", "U": -0.3}
```

The best linked pathway's staircase at `U` (default: the quest's
operating point): each rung's ΔG(U), the limiting rung, per-route
U_L/U_opt, the HER margin. `no staircase` until a ready pathway is
linked; `pH` (or `point='U,pH'`) for a state per rung
(`precis-quest-help`).

### The pathways that ran on it — `structure/get` with `view='pathways'`

```python
get {"path": "structure/get", "id": "pd111", "view": "pathways"}
```

Every live pathway that names this design as its candidate
(`meta.candidate_ref`, stamped by the quest harvest at dispatch): handle +
slug, status, tier, updated — plus a results-keys summary per run, so
"which ready pathways of stN carry `che_affine` and `her`" is a one-call
read. `no pathway names this structure` until a harvest dispatches one.

### The generator record — `structure/get` with `view='generator'`

```python
get {"path": "structure/get", "id": "hexfold_prism", "view": "generator"}
```

The stored `meta['generated']` build record for a design a `generate` op
(or a workspace import) minted: the generator name, the key facts, the
authored params (`scene`/`params`/`spec` — the regeneration input) as
JSON, per-atom record keys elided. Refuses for a hand-authored design;
search rows carry its digest in the `gen` column.

## Export — `structure/get` with `view='poscar'`, `'extxyz'` or `'cif'`

The output side; bonds are dropped (DFT consumes positions + cell).

```python
get {"path": "structure/get", "id": "pd111", "view": "poscar"}  # VASP POSCAR (pure; Selective dynamics iff any atom is fixed)
get {"path": "structure/get", "id": "pd111", "view": "extxyz"}  # extended XYZ (pure; carries cell + pbc + our labels — lossless round-trip)
# NB: the served extxyz drops the `fixed` mask (no FixAtoms) — a scan
# resolves the frozen layers server-side via params.structure_ref.
get {"path": "structure/get", "id": "pd111", "view": "cif"}  # CIF via ASE (core dep)
```

POSCAR/extXYZ are pure; CIF goes through ASE (a core dep).

## Picture in a paper — a draft view figure

No structure view returns pixels. To put a structure (or the structure an
`se` block is bound to) into a draft as a ball-and-stick figure, add a
figure chunk whose recipe names it; the PNG renders server-side at export:

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "figure", "text": "Fig 3. (8,8) nanobud.", "meta": {"view": {"source": "structure:pd111", "camera": {"azimuth_deg": 30, "elevation_deg": 15}}}}  # or 'se:<design>' + 'block'
```

Camera/style keys, limits and the `se:` form: precis-draft-rich-content-help
§"Picture a structure or se block".

## Retire a design

```python
destroy {"path": "structure/delete", "id": "pd111"}  # soft-retire the whole design (atoms/bonds retired, recoverable)
```

## Correct a harvested trust stamp — `structure/put` with `mode='trust'`

The quest harvest stamps bool trust verdicts onto a candidate's meta
(`barrier_trusted`, `selectivity_trusted`, `kinetics_trusted`) and the
frontier re-reads them every pass. When a stamp is wrong — e.g. a barrier
shows trusted while its pathway gate says FAIL — correct it through
this audited door (gr592893); `structure/edit` ops, `structure/tag` and unrestricted meta
writes cannot touch these keys:

```python
create {"path": "structure/put", "id": "st337119", "mode": "trust", "stamp": {"barrier_trusted": false, "reason": "pathway gate FAIL despite trusted stamp", "evidence": "pw339066"}}  # one *_trusted key per call: bool, or null to unset; optional handle/citation, verbatim
```

The call stamps the key (no geometry write, no version bump), appends a
`{key, from, to, reason, evidence, at}` record to the structure's
append-only `meta.trust_stamp_log`, and writes one `decision` entry to
each serving quest's logbook. The read/append/stamp is one row-locked
operation: concurrent corrections serialize instead of overwriting each
other's audit entries from stale snapshots. The ack prints the exact
reverse call — re-stamping the old value with a reason is the reversal.

Passing `null` as the value performs an **audited unset** — the only way
to restore a stamp to absence:

```python
create {"path": "structure/put", "id": "st337119", "mode": "trust", "stamp": {"barrier_trusted": null, "reason": "harvest misfire"}}
```

The key is removed from meta and the log records `to: null`; an unset on
a key that isn't currently stamped refuses. A later harvest with new
evidence may legitimately re-stamp the key; the audit log keeps the
history.
