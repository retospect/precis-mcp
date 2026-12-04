---
id: precis-structure-slab-help
family: science
title: precis — building a metal slab (the slab op, adsorbate sites, IS/FS endpoints)
summary: seed an fcc(111) metal slab with the slab op, place a dopant adatom, substitution or adsorbate on a named site (top/bridge/fcc/hcp, precis picks the anchors and coordinates) instead of a guessed z, and branch a label-matched IS/FS endpoint pair an NEB band can interpolate
answers:
  - how do I build a metal slab with the slab op, then put a dopant or adsorbate on it?
  - what does a 3×3 slab supercell mean for coverage?
  - how do I place an adsorbate on a real site (top/bridge/hollow) without guessing a z coordinate?
  - how do I place a dopant adatom on an fcc or hcp hollow without picking anchor labels?
  - how do I make an IS/FS endpoint pair an NEB band can use?
applies-to: structure/put, structure/edit, structure/get
status: active
tags: design, verbs
kinds: structure
---

# precis-structure-slab-help — surfaces, adsorbates and endpoints

The rest of the structure kind (ops table, probes, relax ladder, export)
is `precis-structure-help`; imports are `precis-structure-import-help`.

## Build a slab — the `slab` op

`slab` is the bulk template and the usual **first op**: it seeds a whole
fcc(111) metal slab — the same `ase.build.fcc111` call autocatpath uses,
so atom order and geometry are identical and the slab can be injected
straight into a NEB run. It **clears the scene** (atoms, bonds,
measures), sets the cell itself and forces `pbc (true,true,true)` — the
vacuum gap is geometric, not a pbc flag. Omit the top-level `cell`; run
through `structure/edit` it wipes whatever the design already held.

| arg | type | default | meaning |
|-----|------|---------|---------|
| `element` | str | required | slab metal, e.g. `"Cu"` |
| `size` | `[nx,ny,nz]` | required | in-plane repeats × layers |
| `vacuum` | Å | `10.0` | gap above the top layer |
| `fix_layers` | int | `0` | COUNT of bottom layers to freeze — **not** a list of layer indices |
| `a` | Å | ASE reference | lattice constant |

Atoms take numbers 1…36 in ASE order, displayed `Cu1…Cu36` — on a
`[3,3,4]` the **top layer is the last `nx·ny` atoms** (`Cu28…Cu36`), the
first `2·nx·ny` the frozen bottom. One substitution in a `3×3` top layer
is 1/9 ML coverage. (Ops also accept the stored `aCu…` keys; views print
the display names.)

### Worked example — an Ni adatom on Cu(111)

```python
create {"path": "structure/put", "id": "cu_ni_ad", "text": "{\"ops\":[{\"op\":\"slab\",\"element\":\"Cu\",\"size\":[3,3,4],\"vacuum\":10.0,\"fix_layers\":2},{\"op\":\"add_atom_site\",\"element\":\"Ni\",\"site\":{\"type\":\"top\",\"anchors\":[\"aCu28\"]}}]}"}
```

37 atoms: the Ni adatom — number 37, shown `Ni37` — lands on `Cu28` at
the default covalent-radius height (~2.6 Å above the surface). An adatom
is `add_atom_site`, never a hand-computed `frac`.

### Worked example — an Ni single-atom alloy + a bridging O

```python
create {"path": "structure/put", "id": "cu_ni_saa_o", "text": "{\"ops\":[{\"op\":\"slab\",\"element\":\"Cu\",\"size\":[3,3,4],\"fix_layers\":2},{\"op\":\"set_element\",\"atom\":\"aCu28\",\"element\":\"Ni\"},{\"op\":\"add_adsorbate\",\"species\":\"O\",\"site\":{\"type\":\"bridge\",\"anchors\":[\"aCu28\",\"aCu29\"]}}]}"}
```

`set_element` transmutes `Cu28` into the Ni dopant — it keeps **number
28** and now shows **`Ni28`** (the stored key `aCu28` still resolves it;
there is no stale `Cu28` left). The O lands over the Ni–Cu bridge
(`Ni28`–`Cu29` midpoint + ~1.9 Å default height): 37 atoms, an O*
bridging the dopant. A CH4 spectator is one more
`add_adsorbate` (`species:"CH4"`, `site:{"type":"top",…}`,
`height:2.5`).

### `slab` refusals

- `slab needs 'element' (host metal symbol; absent) and 'size' ([nx, ny,
  nz]; got …)` — names each missing or malformed field, plus any key the
  op ignores (`ignored key(s) ['metal']`). Every slab and site refusal
  starts with `valid form: <op>`, a working op to copy.
- `slab 'fix_layers' is an integer COUNT of bottom layers to freeze …` —
  it is not a list of layer indices.
- `slab numeric params must be numbers — got …` — a non-coercible
  `size`/`vacuum`/`fix_layers`/`a`.
- `slab can't build fcc(111) 'Ru' …` — a metal that is not fcc in ASE's
  reference table needs `a` (its lattice constant, Å).
- `slab op needs ASE (the [dft] extra)` — the runtime lacks ASE.

The follow-up ops refuse in kind: an unknown `site.type` (only
`top`/`bridge`/`hollow`/`fcc`/`hcp` — no interstitials), the wrong anchor
count (1/2/3/3/3 anchors), a repeated or missing anchor label, anchors
naming the other hollow (`form an hcp hollow, not fcc`), a site key
other than `type`/`anchors`/`near` (`anchor` asks `did you mean
'anchors'?`), `anchors` and `near` together, `set_element` given both
`atom` and `site`, `add_atom 'site'` outside
`"subsurface"`/`"interstitial"`, and `add_adsorbate 'species' must be
one of […]` outside the catalogue.

## Place an adsorbate on a real site, not a guessed z

```python
create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "add_atom_site", "element": "H", "site": {"type": "hollow", "anchors": ["aPd10", "aPd11", "aPd12"]}}]}
```

`z` comes from the anchors' own geometry, never a remembered constant — a
`frac` copied from another cell doesn't transfer. Raw `add_atom` still
builds the slab atoms of a hand-made cell and is the one way to place a
DELIBERATE subsurface or interstitial atom — declared on the op:
`{"op":"add_atom","element":"B","frac":[…],"site":"subsurface"}`
(`"interstitial"` is the other accepted value). Preflight rejects an
unmarked atom buried below the top layer, and a marked one still fails
a hard overlap — for anything meant to sit ON the surface, a guessed z
either buries the atom or floats it in the vacuum: preflight fails or
the relax finishes in 0 steps at a subsurface-degenerate energy.

## Let precis pick the site — no anchors

Omit `anchors` and precis picks the site itself on the slab's top layer:
`top`, `bridge`, `fcc` or `hcp` (`hollow` = either hollow). An hcp
hollow sits over an atom of the second layer, an fcc hollow over a gap
in it. The pick is the free site nearest `near` (an atom label, or an
element meaning any atom of it), else nearest the cell centre. A site is
free when no placed atom lands within bonding range of an existing atom
other than the site's own anchors. `set_element` takes the same form
for a substitution: `site:{"type":"top"}` (or `"subsurface"`) picks a
host atom of that layer and keeps its label.

```python
create {"path": "structure/put", "id": "cu_co_ad_o_ch4", "text": "{\"ops\":[\n  {\"op\":\"slab\",\"element\":\"Cu\",\"size\":[3,3,4],\"fix_layers\":2},\n  {\"op\":\"add_atom_site\",\"element\":\"Co\",\"site\":{\"type\":\"fcc\"}},\n  {\"op\":\"add_adsorbate\",\"species\":\"O\",\"site\":{\"type\":\"bridge\",\"near\":\"aCo1\"}},\n  {\"op\":\"add_adsorbate\",\"species\":\"CH4\",\"site\":{\"type\":\"top\",\"near\":\"aO1\"},\"height\":2.5}]}"}
```

`Co` is a syntax example. The O lands on the free bridge beside the
adatom and the CH4 on the free top site beside the O. Neither needs a
label you had to work out, and the result validates and passes preflight
as built. To bind the O to the adatom itself, anchor it on the adatom's
label (next section). Anchors given with `fcc`/`hcp` are checked: a
triangle over the other hollow refuses and names it.

## Adsorbates on a dopant adatom

A dopant adatom (`add_atom_site`, any element) is itself an anchor:
name its label in the next op's `anchors` to bind an adsorbate to it.
Preflight treats an atom as anchored when it sits within 3.5 Å of the
slab or of an atom already anchored, so an O 2.5 Å from the adatom
passes even though it sits over 3.5 Å from every host atom (gr544002).

```python
create {"path": "structure/put", "id": "cu_rh_ad_o_ch4", "text": "{\"ops\":[\n  {\"op\":\"slab\",\"element\":\"Cu\",\"size\":[3,3,4],\"fix_layers\":2},\n  {\"op\":\"add_atom_site\",\"element\":\"Rh\",\"site\":{\"type\":\"hollow\",\"anchors\":[\"aCu28\",\"aCu29\",\"aCu31\"]}},\n  {\"op\":\"add_adsorbate\",\"species\":\"O\",\"site\":{\"type\":\"bridge\",\"anchors\":[\"aRh1\",\"aCu33\"]}},\n  {\"op\":\"add_adsorbate\",\"species\":\"CH4\",\"site\":{\"type\":\"top\",\"anchors\":[\"aCu30\"]},\"height\":2.5}]}"}
```

`Rh` is a syntax example; any dopant element works the same way. The
adatom takes the next number — 37, shown `Rh37` (numbers mint across
the whole model, not per element). A site's
height is taken from its HIGHEST anchor, so the O on the
`Rh37`–`Cu33` bridge sits above the adatom rather than down at the
host layer. The CH4 spectator takes a neighbouring host top site
(C···O ~3.7 Å). A CH4 on the adatom itself needs a taller `height`
(3.3 clears it for Rh): at 2.5 the validator infers a C–adatom bond
and C goes `over_valence`.
The relax that follows finds the real binding geometry.
Preflight's `detached` reason names the atom and its distance to the
nearest anchored atom. When that fires, re-anchor the atom on a real
site; never tweak its z.

## Reaction endpoints — a label-matched IS/FS pair

An NEB band interpolates between endpoints **by atom label** — a final
state re-`structure/put` from scratch gets fresh labels and can never pair. Branch
the FS off the IS instead (`"derive_from": "<derive_from>"` on `structure/put`), so labels,
elements, cell and the fixed set carry over:

```python
# IS: Cu(111) [3,3,4], bottom two layers frozen; O* on a bridge site,
# CH4 physisorbed on a neighbouring top site.
create {"path": "structure/put", "id": "cu_is", "text": "{\"ops\":[\n  {\"op\":\"slab\",\"element\":\"Cu\",\"size\":[3,3,4],\"fix_layers\":2},\n  {\"op\":\"add_adsorbate\",\"species\":\"O\",\"site\":{\"type\":\"bridge\",\"anchors\":[\"aCu28\",\"aCu29\"]},\"height\":1.9},\n  {\"op\":\"add_adsorbate\",\"species\":\"CH4\",\"site\":{\"type\":\"top\",\"anchors\":[\"aCu31\"]},\"height\":2.5}]}"}

# FS: CH4 + O* → CH3* + OH* — one transfer of an H from C onto O, then
# the remaining CH3 fragment moved to a fresh top site.
create {"path": "structure/put", "id": "cu_fs", "derive_from": "cu_is", "ops": [{"op": "transfer", "from": "aC1", "to": "aO1"}, {"op": "move_group", "atom": "aC1", "site": {"type": "top", "anchors": ["aCu34"]}, "height": 2.4}]}
```

## Worked example — bridging-O Cu(111) CH4 TS

The hand-build failure this recipe prevents (gr524426): endpoints typed
at guessed fractional z — the O sat ~1.9 Å inside the slab (Cu–O 0.75 Å
against a 1.19 Å floor, `atom_overlap` eight times) and the Ni dopant
was added on top of a Cu instead of substituting for it (Ni–Cu 1.50 Å).
Site ops carry the geometry; you never type a z.

1. Seed the slab, substitute the dopant, and place both adsorbates in
   ONE op list. `set_element` REPLACES a top-layer Cu with the Ni — it
   is not an adatom on one. `Cu31` is the top site beside the
   `Cu28`–`Cu29` bridge, so CH4 and the bridging O start as neighbours
   (C···O ~2.3 Å) and the reacting pair is adjacent before anything
   moves. The O takes its default height (the anchors' covalent-radius
   sum, ~1.9 Å) and NO declared bond to the slab — a surface contact is
   inferred, never declared; its first declared bond is the O–H the FS
   mints in step 3:

```python
create {"path": "structure/put", "id": "cu_ch4o_is", "text": "{\"ops\":[\n  {\"op\":\"slab\",\"element\":\"Cu\",\"size\":[3,3,4],\"fix_layers\":2},\n  {\"op\":\"set_element\",\"atom\":\"aCu28\",\"element\":\"Ni\"},\n  {\"op\":\"add_atom_site\",\"element\":\"O\",\"site\":{\"type\":\"bridge\",\"anchors\":[\"aCu28\",\"aCu29\"]}},\n  {\"op\":\"add_adsorbate\",\"species\":\"CH4\",\"site\":{\"type\":\"top\",\"anchors\":[\"aCu31\"]},\"height\":2.5}]}"}
```

2. TS: derive from the IS (`derive_from` keeps labels — the NEB
   interpolates by label) and walk CH4's down-H (`aH1`) toward the O
   with `displace` (Å Cartesian). Keep it outside ~1.16 Å of the O:
   closer and the validator infers an O–H bond, and H's valence budget
   is one (`over_valence` fires). About half-way along the transfer
   path is a clean starting guess:

```python
create {"path": "structure/put", "id": "cu_ch4o_ts", "derive_from": "cu_ch4o_is", "ops": [{"op": "displace", "atom": "aH1", "vector": [-0.24, -1.0, 0.6]}]}
```

3. FS: CH4 + O* → CH3* + OH*. `transfer` moves `aH1` onto `aO1`, drops
   the aC1–aH1 bond and mints aO1–aH1 at the covalent-radius sum,
   pointing along the O's open direction (away from its inferred slab
   neighbours — up and off the bridge), so no declared C–H remains to
   trip `bond_too_long`:

```python
create {"path": "structure/put", "id": "cu_ch4o_fs", "derive_from": "cu_ch4o_is", "ops": [{"op": "transfer", "atom": "aH1", "to": "aO1", "direction": [0.0, 0.0, 1.0]}]}
```

4. Run `view="validate"` on each endpoint BEFORE the NEB — the
   `atom_overlap` gate above is what rejected the original hand build:

```python
get {"path": "structure/get", "id": "cu_ch4o_ts", "view": "validate"}
```

A flagged distance far below its floor means a guessed position: redo
the placement with a site anchor, not a fractional-z tweak. Clean
endpoints → `view="pair"`, then `create {"path": "structure/put", "mode": "neb"}` as below.

## Check the endpoint pair, then read the NEB verdict

The derive ack reports the pair verdict: `labels preserved …
NEB-pairable` when the atom set survives, `atom set changed (+a/-r): not
NEB-pairable` when an op added or removed atoms. `transfer`'s `from:`
picks the declared-bonded atom nearest `to` (an equidistant tie refuses
naming both — pick with `atom:`); `move_group` carries the whole
declared-bond fragment rigidly and refuses when it holds a fixed or slab
atom (slab = the largest connected metal cluster — a dopant inside it
counts as slab); `move_atom` repositions ONE atom onto a named site with
its label kept — the laterally-displaced-adsorbate edit, where
`vacancy`+`add_atom` would remint the label and break the pairing — and
also takes `frac:[fa,fb,fc]` (absolute fractional coordinates) or
`onto:"<label>"` (copy another atom's position — the lattice-hop
endpoint where no named site exists) (it
refuses a fixed atom and leaves declared bonds as authored). Site labels
come from the design TOC. All land
starting-guess geometry — `relax` each endpoint at `fidelity:"ml"` first.

Then check the pair (read-only, no compute):

```python
get {"path": "structure/get", "id": "cu_is", "view": "pair", "other": "cu_fs"}
```

One row per gate — same atoms/cell/fixed set · slab anchored (≥1 fixed
slab atom) · validator-clean · a converged `ml` run at one model on
*both* current versions · distinct basins (max adsorbate move ≥ 0.3 Å)
· ≤2 bond changes · no >5 Å drag — each `fail` row's `next` is the
working fix; `warn` never blocks. `relaxed` fails until both endpoints
have relaxed at `ml`. A `warn` on `interpolation contacts` means the
straight IS→FS interpolation passes a sub-0.6 radii-sum contact — a
cheap screen against paying a serial NEB for a bad path; it is
indicative, not a verdict (the worker re-images each fragment before
interpolating, so its starting band can differ from the sampled path).

Clean pair → `create {"path": "structure/put", "mode": "neb", "final": "<slug>"}` queues a
`struct_neb` job (`ml` rung, deduped); `view="neb"` reads it.
`view="neb"` with `"run": "<N>"` renders one run's gate: the `trust:` table
is one row per check with `measured` (the values the check read), `tol`
(the stamped tolerance, else the check's rule), `where` (which image,
seed or endpoint failed) and `note`; a `## seeds` table prices each
init seed's barrier next to the pooled spread vs the multistart
tolerance. An `untrusted` verdict names the refusing check with its
measured value against its bound — a real disagreement reads different
from tolerance noise. The run's wall-clock deadline is checked only
between calculator calls, so one long or hung call can overrun by its
own length plus the lease's +1 h margin. A call that returns past the
deadline fails `timeout` and stamps `meta.deadline_overrun_s` /
`deadline_overrun_call` — seconds over and which evaluation ran late
(the in-process `struct_relax` cap records it the same way, checked
between optimiser steps). A hung call ends as a lease-expiry zombie —
dead job, still-`running` row — that `struct_neb_reap_dead` clears the
next time the edge is minted or harvested.
