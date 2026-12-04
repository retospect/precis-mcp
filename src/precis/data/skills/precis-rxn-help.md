---
id: precis-rxn-help
family: science
title: precis — reaction facts (rxn)
summary: record what a transformation actually did — yields, conditions, catalyst — sourced to a paper or patent, and read the SPREAD across sources rather than one number
answers:
  - how do I record a reaction yield from a paper?
  - what yields do amide couplings actually give?
  - how do I find precedent for a step in a route I am proposing?
  - why does one reaction show five different yields?
  - how is `rxn` different from `route` and `pathway`?
applies-to: rxn/get, rxn/put, search t="rxn"
status: active
tags: orientation, verbs, external-sources
kinds: rxn
---

# precis-rxn-help — reaction facts

A `rxn` is **one transformation plus everything anyone has reported about it**.
Not a plan, not a network: a fact store. You write a reaction SMILES once, then
append sourced values — a yield from this paper, a different yield under
different conditions from that patent — and reading it back gives you *all of
them*, each with its conditions and its citation.

**The spread is the finding.** Three papers reporting 45 %, 71 % and 88 % is
more informative than any average of them, and the conditions explain the gap.
Nothing in this kind collapses that into a single number, and you should not
either.

## Three kinds, three different questions — do not confuse them

| kind | question | shape |
|---|---|---|
| **`rxn`** | *what has this transformation actually done?* | sourced facts, from the literature |
| `route` | *how do I get to this molecule?* | a planned retrosynthesis graph |
| `pathway` | *what happens on this catalyst surface?* | a computed reaction network |

`pathway` uses the word "reaction" for its own edges. That is why this kind is
`rxn`.

## Record a reaction, then add what sources report

```python
create {"path": "rxn/put", "id": "fischer-etoac", "title": "Fischer esterification → ethyl acetate", "rxn_smiles": "CC(=O)O.OCC>>CC(=O)OCC.O"}

create {"path": "rxn/put", "id": "fischer-etoac", "property": "yield", "value": 83, "unit": "%", "conditions": {"solvent": "toluene", "catalyst": "H2SO4", "yield_type": "isolated"}, "method": "measured", "source": "paper:my-paper", "chunk": "pc67890"}
```

The second call is the whole point: **one sourced fact, chunk-precise**. Run it
again from another paper and *both* rows persist.

Values are stated in the property's registry unit (`%` for a yield) and shown
back in it; underneath, reaction values are stored in SI as `measures` rows
(a yield of 83 % is stored as 0.83), and the `id=` a put returns is a
`measures` id. A **new** property may use any convertible unit (`%`, `MPa`,
`mm`, ...): you state and read values in the unit you gave, and they are stored
in SI.

`rxn_smiles` accepts `reactants>>products` or `reactants>agents>products`.
Agents (catalyst, solvent) are recorded but excluded from identity — the same
transformation with a different catalyst is the same transformation, and the
catalyst belongs in a value's `conditions` where it can be compared.

To get the SMILES of a named reagent, use `get {"path": "chem/get", "id": "<name or CAS>"}`
(`precis-chem-help`). Do not write it from memory.

## Reaction class

When you put `rxn_smiles=` without `reaction_class=`, the reaction is
classified automatically. The classifier holds about 30 reaction templates,
each tied to an RXNO id: amide coupling, esterification, Boc on and off,
Suzuki, Buchwald–Hartwig, SNAr, Sonogashira, Heck, reductive amination,
Williamson, nitro reduction, alcohol oxidation, carbonyl reduction,
Diels–Alder, Grignard, sulfonamide, ester hydrolysis and others. A class is
stored only when its template, run on your reactants, **reproduces your
product**.

- Confidence 0.9: exactly one class fits.
- Confidence 0.5: several unrelated classes fit. They are listed after
  "also fits".
- `unclassified`: no template reproduces the product. The classifier never
  guesses a class.

The page shows `class: RXNO:0000140 Suzuki-Miyaura coupling (confidence 0.9,
precis-templates-v1)`. A class you pass yourself always wins, and the page
marks it `(given by caller)`. The classifier needs rdkit. Without rdkit the
put says so and stores no class.

```python
get {"path": "rxn/get", "view": "classify", "q": "Brc1ccccc1.OB(O)c1ccccc1>>c1ccc(-c2ccccc2)cc1"}
get {"path": "rxn/get", "id": "fischer-etoac", "view": "classify"}   # re-check a stored one
```

`view='classify'` only reads. It never relabels a stored reaction. Route steps
(`route` refs) are classified the same way after planning.

## Read it

```python
get {"path": "rxn/get", "id": "fischer-etoac"}          # the page, grouped by property
get {"path": "rxn/get", "view": "properties"}           # the registry
```

Each property block says `sourced: N of M` — how much of what you are reading
is actually grounded. A block where that reads `0 of 3` is three numbers
nobody can check.

## Find precedent — the read this kind exists for

```python
search {"t": "rxn", "q": "amide coupling"}
search {"t": "rxn", "property": "yield", "min": 70, "reaction_class": "RXNO:0000024"}
```

The second form is the one that matters when you are **proposing a route to a
molecule nobody has made**. An exact-reaction lookup will never hit — that
molecule does not exist. But the *transformation* is known, so ask what that
class of step actually yields, and on what substrates.

## Two identity keys, and why

Every reaction carries both, derived from the canonicalised SMILES:

- **`uid_transform`** — over `(reactants, desired product)`, **ignoring
  byproducts**. This is what converges precedent, because the literature
  records byproducts inconsistently: `A.B>>C` and `A.B>>C.NaBr` are the same
  chemistry and share this key.
- **`uid_strict`** — over the whole balanced equation. Exact identity, used to
  collapse re-imports of the same record.

Writing a reaction whose `uid_transform` already exists prints a note pointing
at the sibling — usually you want to add values *there* rather than create a
near-duplicate.

## `method=` is not optional decoration

`measured` · `patent-extracted` · `literature-reported` · `predicted` ·
`estimated` · `computed`.

This is the axis that keeps a hand-curated yield distinguishable from one
text-mined out of a patent at scale. Without it the coverage line lies: a
`sourced: 5 of 5` built from five bulk-extracted rows is not the same evidence
as five read papers.

## `source_licence=` before you publish anything

A value from a non-commercial or non-redistributable source must never reach a
nanopub. Record the licence on the row (`CC0`, `CC-BY-4.0`, `CC-BY-NC-SA-4.0`,
…) so the constraint travels with the number instead of living in someone's
memory. Unrecorded means **treat as unpublishable**.

It is rendered, not just stored: both the reaction page and the range-filter
search carry a `licence` column, so you can see what you are allowed to do with
a number at the moment you read it. A `—` there is not "no restriction", it is
"nobody recorded one".

## Sourcing rules

`source=` takes `paper:<slug>`, `patent:<slug>`, `datasheet:<slug>`, or a bare
URL. `chunk=` needs `source=`. Patents count here where they do not for
`material` — patents are where the reaction literature actually lives.

A `rxn` ref does **not** ground a claim by itself. Claims still cite the paper
chunk through the normal hub path; the reaction carries the numbers. That is
deliberate — it keeps one citation ladder.

## SMILES survive the round trip — but watch two boundaries

**Passing them in is safe.** MCP arguments are JSON, and every real SMILES
round-trips intact, including the backslash in `C/C=C\C`. You do not need to
escape anything on the way in. Pass the SMILES exactly as written.

**Reading them back, they arrive in code spans.** `rxn/get` and `search` wrap every
SMILES and every condition value in backticks. That is not decoration: a
stereocentre followed by a branch — `C[C@H](N)C(=O)O`, alanine, and much of
drug-like space — matches markdown's inline-link grammar `[text](target)` and
would otherwise render as a **link**, silently deleting the structure from what
you read. Ligand notation does it too (`Pd[P(t-Bu)3](OAc)2`). Strip the
backticks before feeding a SMILES to anything that parses it; what is stored is
always the bare canonical string.

**Two places it can still bite you, both outside this kind:**

- **A shell.** Nearly every SMILES contains a shell metacharacter, and a
  reaction SMILES contains `>>` — which redirects. Single-quote it, always.
- **YAML.** A bare atom symbol is not a string: `NO` parses as *false*, `ON` as
  *true*. Quote every chemical label in a YAML config. (`pathway` configs hit
  this constantly — see `precis-pathway-help`.)

## The discipline

- **Never invent a yield.** Absent renders `—`. The coverage line exists so
  that a confident total built from two numbers and five guesses is impossible
  to state.
- **Conditions are part of the claim.** "78 %" without solvent, temperature and
  scale is false by omission. A yield at 1 mmol and at 1 mol are different
  claims.
- **Do not average.** If you need a central value for a calculation, say which
  rows you used and why.
- **Ground the lever before proposing it.** Search the corpus for the
  transformation, cite what you lean on, then record the value.

## How much energy does a reaction release?

Source-backed standard-state thermochemistry for the equation in `q=`;
this read is stateless. The web form is `/rxn` (temperature defaults to
298.15 K). It renders the same ledger and source/licence notes, with an
explicit **Keep reaction record** action opening `/refs/rxn/<id>`.

```python
get {"path": "rxn/get", "view": "energetics", "q": "NO + 5/2 H2 -> NH3 + H2O", "T": 298.15, "n_electrons": 5}
```

You get resolved name/CAS (or unavailable identity), neutral charge, NASA-7
source ID/note/hash, H(T), Cp(T), ΔHf°, S° and ΔGf° per species, then
ΔH, ΔS, ΔG = ΔH − TΔS and, if you give `n_electrons`, E° = −ΔG/nF.
Separate `->` or `=`; coefficients may be `2`, `2.5` or `5/2`; `(l)` after a
formula picks an approved liquid fit (default gas). Loose equations auto-balance
with exact fractions: `NO + H2 -> NH3 + H2O` becomes
`NO + 5/2 H2 -> NH3 + H2O`. Auto-balance normalizes the first reactant to one;
already balanced scaling is preserved. Energies and supplied n refer to that
displayed extent. Impossible and nonunique balances are refused; include actual
partners rather than a bare chemically impossible arrow. E=-ΔG/(nF) supplies
no electrode reference. Several equations joined by `;` give a pathway: per-step
and cumulative ΔH/ΔG, with each ΔG > 0 step flagged uphill.

The pathway includes every step's species/source rows. `n_electrons` is supported
only on single-reaction calls; use separate calls for step-specific E values.
T and n must be finite and positive; each species' fit range is enforced.

**Sources and gaps.** Stable species and N/H/O/OH/NH/N2O use pinned NASA-TM-4513
fits. H2NO/HNOH/NH2OH/HNO/NH2 use five published Glarborg-2018 fits for cited
academic use, with no explicit author licence grant. HNOH is exactly the
source's "trans & Equ" record, not a separate pure-trans/cis assignment.
NH2 supports 200..3000 K; the other four support 200..6000 K. Source H/S/Cp
are evaluated with a 1 bar convention; the mechanism file does not explicitly
encode reference pressure. `NO+1/2 H2->HNO; HNO+1/2 H2->H2NO;
H2NO+1/2 H2->NH2OH; NH2OH+H2->NH3+H2O` returns a complete ledger within
the common fit range; substitute HNOH for H2NO for the alternate source path.
Unknown formulas (including ambiguous C2H6O)
cannot silently select an isomer. No group-contribution, xTB or extrapolation
fills a gap. An explicit liquid fit may extend into metastability; phase
equilibrium is not inferred. Full sources and permissions: `precis.thermo/NOTICE`.

## Keep a tabulated equation set

Keep validated inputs and an archival computed ledger without inventing
reaction SMILES, measured values or a catalyst run:

```python
create {"path": "rxn/put", "id": "no-nh3-ledger-300k", "title": "NO → NH3 ledger at 300 K", "meta": {"energetics": {"q": "NO + 1/2 H2 -> HNO; HNO + 1/2 H2 -> H2NO; H2NO + 1/2 H2 -> NH2OH; NH2OH + H2 -> NH3 + H2O", "T": 300}}}
get {"path": "rxn/get", "id": "no-nh3-ledger-300k"}
get {"path": "rxn/get", "id": "no-nh3-ledger-300k", "view": "energetics", "T": 400}
```

The reader recomputes from pinned sources; `meta.energetics_snapshot` is
archival text, not a current measured result. Reads take the slug or the
numeric ref id that put's reply prints. Optional `n_electrons` belongs
inside `meta.energetics` for a single equation only. Invalid inputs are
refused before storage. The web keep action reuses identical submitted
inputs. Use a separate record for a SMILES reaction. This is `rxn`, whereas
`pathway` stores catpath runs to which future station records attach.
Gas-phase NASA-7 fits at 1 bar are the default; the existing phase/range,
licence and original-pressure caveats above remain. No barriers or electrode
reference are supplied by this ledger.

## Not in this slice

Route scoring, cost vectors, stock termination, and bulk import are later
rungs — see me694355. Today `rxn` is
the fact store those will read from.

## See also

- [[precis-material-help]] — the same star schema, for substances
- [[precis-lab-help]] — chaining route/protein/structure
- [[precis-search-help]] — grounding in the paper corpus
