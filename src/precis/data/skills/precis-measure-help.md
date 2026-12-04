---
id: precis-measure-help
family: science
title: precis — measures (one sourced number per row, any subject)
summary: the measure record — literal-first, one canonical unit per measurand, tiers, reference states, runs with their input conditions, flags, and append-only rows
answers:
  - what is a measure and how does it differ from a material or component value?
  - why was a measure flagged instead of refused, and what does the flag mean?
  - why is a unit refused for a measurand, and how are mass rates converted to amount rates?
  - what does tier measured require, and why is a cited number never measured?
  - how do I correct a measure that is already stored?
  - how does a measure point at the paper chunk that prints it?
  - how do I find every measure of a property in a numeric range, in the unit I think in?
  - how do I filter measures by a run's conditions (quantisation, hardware, product, potential)?
  - how do I read the best value per measurand for a quest?
  - why does a value show as 140 pm or 95 % and what is stored?
  - how do I write a measure run (an output and its input conditions) with put?
  - how do I review a measure row, and why is a review with no model refused?
  - how is a batch of claims extracted into reviewed measures?
applies-to: measure/put and measure/edit; extraction passes that write measures; reading and searching measures
tags: design, external-sources
kinds: material, component, taxon, measure, quest
status: active
---

# precis-measure-help — measures

A **measure** is one sourced number about a subject ref: a paper, a material,
a component, a structure, a design. `material` and `component` values are
measures; their `material/put` and `component/put` verbs are unchanged and write the same record. Measures written for a
material or component subject appear in those value views only when the measurand
was seeded from the legacy registry.

## Cite a sourced number

`mx12` addresses a measures row only; `[mx12]` in prose is not a ref
citation and creates no graph link. To cite the number, read the measure
and cite its source ref or chunk handle, including the anchor scheme and
span shown in its detail. Keep `mx12` as plain text when naming the row.


## Find and read measures

Rows are not refs, so they have their own kind, `measure`, addressed by the row
id (`12`, or the handle `mx12` that search lines print).


```python
get {"path": "measure/get", "id": 12}  # one row, with everything a review needs
search {"t": "measure", "property": "measurand/faradaic-efficiency", "min": 90, "unit": "%", "q": "product=NH3 potential<-0.5 V"}
search {"t": "measure", "property": "tn42", "min": 1.4, "max": 2.0, "unit": "Å"}
search {"t": "measure", "q": "quant=Q4 decode", "property": "measurand/decode-speed"}
search {"t": "measure", "paper": "pa40"}  # rows printed in one paper
search {"t": "measure", "serves": "quest:500066"}  # papers serving a quest
search {"t": "measure", "property": "measurand/activation-barrier", "min": 50, "unit": "kJ/mol", "serves": "quest:500066"}  # filters compose
get {"path": "quest/get", "id": 7, "view": "measures"}  # best live value per measurand, one line per group
```

**`get {"path": "measure/get", "id": "<N>"}`** shows the literal (and its reported unit), the
value in the display unit with the SI value beside it, the measurand (taxon
handle, name and path), the subject (ref handle and title), its label and run
key, the run's **conditions** (its input rows, each in its own display unit),
tier / origin / attribution / measurand status / extraction status, the **anchor** (paper
handle, chunk handle, scheme and span), the ledger **reviews** newest first
(each `current`, or `STALE` when a fixed field changed since the review) and
the supersession chain. The fisheye ladder is `Unsupported`: a measure is a row,
not a node.

Table-derived anchors also show the logical table, cell row and column, and
header from `meta.table`. A transformed table value shows its transform and
printed value (for example, `transform: log10 (printed 13)`).

**`search {"t": "measure"}`** takes:

| arg | meaning |
|---|---|
| `property=` | the measurand: a taxon handle (`tn42`, `taxon:42`) or path (`measurand/faradaic-efficiency`); covers the taxon and every `specialises` descendant |
| `min=` / `max=` | numbers, in `unit=` (else the taxon's `display_unit`, else SI); converted to SI, then matched by **interval overlap** on low/high (a point is a one-value interval, `<x` reaches down from x, `>x` up). Need `property=` |
| `unit=` | the unit of `min`/`max` **and of the output**; a unit of another kind than the measurand is refused, naming both. A currency unit (`unit='EUR/t'`, `unit='USD2015/t'`) bounds within that one currency **and price year** only — no year is its own group. With **no** `unit=` the taxon's currency bounds across *every* price year and each row labels its own (`USD(2010)/t`); either way rows in another currency are left out of the range and counted in a footer line |
| `q=` | condition terms and subject words (below) |
| `"paper": "<paper>"` | subject or anchor chunk belongs to this paper; handle, id or cite-key slug |
| `"serves": "quest:<id>"` | subject or anchor paper serves the quest, directly or through sub-quests |
| `status=` | `'live'` limits results to live rows. `'all'` also includes superseded, ambiguous, escalated and anchor-lost rows, each marked. Omit for live rows plus escalated rows in paper-scoped searches, marked `escalated: <rule>` |

These scope args work without `property=` or `q=` and intersect with each
other, measurand, range and condition filters.

`get {"path": "paper/get", "id": "<id>", "view": "measures"}` also lists escalated rows with
their flag reasons.

## Filter by conditions and subject text

`q=` terms are `name=value`, `name<value`, `name>value` (also `<=`, `>=`),
matched against the run's input rows by condition name (the row's own
condition label, or its taxon's name, slug or alias). A numeric value may carry
a unit (`potential<-0.5V`, `temperature>300 K`); a bare number is read in that
input's display unit, else SI. A text value compares by slug (`hardware=M2-Ultra`
equals `M2 Ultra`); quote one with spaces: `hardware="M2 Ultra"`. Every other
word must occur in the subject label, the measurand name, the literal,
or the quantified-by anchor chunk text. Results are output rows only, one line
each: `mx12 | subject | measurand: value | conditions | tier | paper handle`.

## Rank measures for a quest

`get {"path": "quest/get", "id": "<Q>", "view": "measures"}` lists, for everything that serves
the quest at any depth, the best live value per `(measurand, reference,
normalization, currency, price_year)` group — a NULL year is its own group —
further partitioned by the measurand's
*categorical*
required conditions — a Faradaic efficiency ranks per product, so a line reads
"FE vs RHE · product=NH3" — with its conditions, tier, paper and current
review state
(`approved`, `proposed` or `unreviewed`). The direction comes
from the taxon's `higher_is_better`; a group without it shows its row count and
no best. Per-area and per-mass yields, RHE and SHE potentials, or EUR and USD
costs, are separate
lines: groups are never compared. Quest rankings exclude ambiguous
measurands, flagged rows (`meta.escalation`), anchor-lost `measured` rows,
`trusted = false`, rows whose newest current review is `rejected`,
`origin='ml_prediction'` rows (a predicted value never outranks an
experimental one), and anything
that is not a single number (an interval, a bound, a category).
A potential stated against SHE does not stand in for an RHE
one: conversion between references is not built.
Only reviews matching the row's current content hash count, newest first
(review id breaks timestamp ties). A later current approval restores
eligibility; approval does not outrank a better proposed or unreviewed value.

## Display: SI stored, your unit shown

Every value is stored in its measurand's canonical unit, which is the coherent
SI unit with no prefix (eV is stored as J, % as a fraction, Å as m, °C as K,
mA cm⁻² as A m⁻²). It is shown in, in order: the `unit=` you pass; the taxon's
`display_unit` (`Å`, `eV`, `%`, `µmol h⁻¹ cm⁻²`); else SI with an automatic
prefix, so 1.4e-10 m reads `140 pm`, never `0.00000000014 m`.

- A fraction (canonical unit `1`) shows bare (`0.95`); `95 %` appears only when
  the taxon's `display_unit` is `%` (or you pass `unit='%'`).
- A measurand with **no canonical unit** stores unitless numbers (a fraction,
  a count). A dimensionless `display_unit` or `unit=` scales the stored number:
  `0.001` shows as `0.1 %`, never unscaled as `0.001 %`; a display unit that
  does not scale a unitless number is dropped rather than printed unscaled,
  and an explicit `unit=` that does not fit is refused (or falls back to bare
  in the render path).
- `min=`/`max=` on `search` convert from the display unit to the stored
  number, so `unit='%' bounds reach stored fractions (`min=0.1` with `%` is
  `0.001` stored); a non-scaling unit refuses with a `next` step. A fraction
  measurand should carry `canonical_unit` `1` anyway — then `%` is accepted as
  a reported unit on write.
- pH (and pOH, pKa, dB) is a scale: never prefixed, never converted.
- Affine units convert as absolute values: 298.15 K with display `°C` is
  `25 °C`. A temperature difference is its own measurand.
- `display_unit` is a taxon meta key (see `precis-taxon-help`): a unit of the
  same dimension as `canonical_unit`.
- A **currency** row is the exception to "stored in SI": the number stays in
  the *reported* currency and only the remainder scales — `1 EUR2015/kg` on a
  `USD/t` measurand stores `1000` with `currency='EUR'`, `price_year=2015`,
  and shows as `1000 EUR(2015)/t`. On read it converts to EUR at the target
  year — the latest year with CPI in the `price_index` cache, capped at the
  current UTC year (the World Bank series lags; a missing current year is
  never extrapolated) — and shows as
  `1277 EUR(2026)/t (1300 USD/t, 2019, FX: ECB annual mean 2019)`: the
  converted value with its year, the original and the FX basis beside it.
  The FX rate is the ECB annual mean of the price year — a measure stores
  only `price_year`, not a date. A missing (or too thin, under 50 quote
  days) rate or index shows the original with a note naming it
  (`not converted: no ECB rate for GBP in 2020`); a rate is never guessed,
  and a row without a price year shows as reported with the note
  `price year unknown`.

## One measure, one run

A measure is written as a **run**: one *output* (the number a claim reports)
plus exactly its own *input* rows (set temperature, potential, product, ...)
sharing one run key. "95% at -0.5 V and 61% at -0.9 V" is two runs, each with
its own potential. An input row has a role: `context` (conditions of the
observation), `preparation` (how the sample was made) or `model` (an analytical
assumption). Only `context` rows satisfy a measurand's required conditions.

## Row shape

| field | meaning |
|---|---|
| `literal` | the exact printed string, always kept (`9.6 ± 1.7`, `<1`, `550–575`, `Cordierite`) |
| `value_num` / `value_low` / `value_high` / `value_err` / `value_text` / `value_bool` | the parsed reading. **Stored** in the measurand's canonical (SI) unit; **on a write** you give them in the REPORTED unit, the same unit as `reported_unit` and the `literal`, and put converts them (literal `500`, `reported_unit` `mV`, optional `value_num` 500 stores 0.5 V; `value_num` 0.5 with `mV` would store 0.0005 V) |
| `value_form` | `point`, `approximate_point`, `upper_bound`, `lower_bound`, `interval`, `categorical`, `boolean`, `not_established` |
| `reported_unit` | the unit as printed — a table's `10⁻⁵/°C` scale spelling included — stored verbatim; required for a number on a measurand with a canonical unit (a table-recipe row names the canonical unit), except a dimensionless measurand shown in its canonical `1` (a Pearson coefficient printed `0.80`) where a bare number is already canonical; NULL only for a unitless measurand, such a dimensionless one, and for older rows |
| `reference` | the reference state (RHE, SHE, Ag/AgCl, ...), never folded into the unit |
| `normalization` | the basis (per catalyst mass, per geometric area, per ECSA); never compare across different bases |
| `subject` / `subject_group` | the paper-local sample label ("Cu NWA") and its group (the claim handle) |
| `tier` | `measured`, `computed`, `derived`, `asserted`; NULL means it could not be established |
| `origin` | `experiment`, `computation`, `ml_prediction`, `literature` — where the number itself was produced; NULL means not recorded. Rankings exclude `ml_prediction` by default |
| `source_attribution` | `own_work`, `cited_work`, `not_established` |
| `measurand_status` | `explicit`, `interpreted`, `ambiguous` |
| `extraction_status` | `unverified`, `anchor_matched`, `anchor_mismatch`, `human_checked`; computed when written |
| `computed_source` | a computed-evidence contract pinning the number to a producer's frozen output bytes, exact field selector, unit and method; requires `origin='computation'` and no `anchor`, and the contract's pinned value/unit must agree with the row's stated number (`value_num` or a numeric literal) and `reported_unit` (the source rides in `meta`) |

The measurand is a `taxon` node. Each carries one canonical unit and values are
stored in it.

## Units

The reported unit is parsed (Unicode superscripts, `·`, `mg_cat⁻¹`) and
converted to the measurand's canonical unit.

- A unit with no dimension match is **refused**, naming both units.
- A number with a reported unit on a measurand that has no canonical unit is
  **refused**: values are stored normalised to one unit per measurand, so set the
  measurand's canonical unit first. A unitless number (a count, a ratio, a
  categorical or boolean value) lands on a measurand that has no canonical unit.
- A number with **no** reported unit on a measurand that has a canonical unit is
  **refused**, naming the canonical and the display unit: `95` is 95 % or 0.95,
  `5` is 5 mm or 5 m, and neither is guessed. Give the unit it is printed in, or
  the canonical unit when it already is in it. The refusal spares a dimensionless
  measurand shown in its canonical `1` (a Pearson coefficient printed `0.80`):
  with no scaled display unit in play the bare number is already canonical.
- A mass rate against an amount-rate measurand (`µg h⁻¹ cm⁻²` against
  `mol s⁻¹ m⁻²`) converts through the molar mass of the run's `product` input
  row (its formula, e.g. `NH3`). No formula: the row is stored with no parsed
  value and flagged `no_molar_mass`.
- An energy **per mole** against a per-particle canonical converts through
  Avogadro's number (96.485 kJ/mol = 1 eV per particle): a `J` canonical
  accepts `kcal mol⁻¹` and friends **by default** (`J` is the SI storage
  unit for energies, per-particle like `eV`); `eV`/`meV` canonicals take it
  only on the table path's opt-in. A scaled canonical (`kJ`) or a non-exact
  shape (`J/(mol K)`) stays refused.
- A subscript basis label on a denominator (`mg_cat⁻¹`, `mg_Fe⁻¹`) is moved into
  `normalization`. A per-atom divisor (`meV/atom`, `eV per atom`, or an
  `atom^-1` / `atom⁻¹` suffix) folds to the `atom` basis and fills
  `normalization` with `per atom` when unset.
- A **leading printed power of ten** is a scale the value is read through,
  folded into the conversion — `10⁻⁵/°C`, `x10^3 USD/t`, `10^-5 °C⁻¹` all
  read (the `10⁻⁵`, `×10⁻⁵`, `10^-5`, `10**-5` spellings after the
  normaliser's folds). The `literal` and `reported_unit` are stored
  verbatim and the value lands scaled in the canonical unit: `∼1.3` in
  `10⁻⁵/°C` stores `1.3e-5` on a `1/K` measurand. The same spelling on a
  taxon's `canonical_unit` (`10⁻⁵/K`) stores multiples of that scale. A
  scale that is not representable — `10^-400` underflows, or the
  reported/canonical scale ratio overflows — is **refused** rather than
  silently zeroing the value and its uncertainty.
- A **currency unit** carries an ISO 4217 code (`USD`, `EUR`, `GBP`, `JPY`,
  ... — every code the ECB euro reference rates quote, plus EUR) or one of
  the symbols `$`/`US$`/`€`/`£` (mapped to USD/USD/EUR/GBP; `¥`, `A$` and
  `C$` are refused as ambiguous — give the code; a `$...$` pair whose
  contents carry TeX, like `mA$^{-1}$`, is a math delimiter, never a
  dollar — `$/t (2015$)` is two dollars and reads as USD 2015). An optional
  4-digit price
  year sits next to the code: `EUR2015/t`, `EUR 2015`, `EUR(2015)`,
  `2015 EUR`; or pass `price_year=` in meta. Only 1900–2100 reads as a
  year — `1000 USD/yr` is a bare factor inside the unit and is refused;
  state the plain unit with the number already scaled. A printed power of
  ten is different: `x10^3 USD/t` (a table's `×10³ USD/t` header) is the
  scale the column reads through, accepted and folded into the value. A
  year in both places that
  disagrees is refused; a year on a non-currency figure is refused; a
  currency measurand whose `reported_unit` carries no token is refused with
  `reported_unit='EUR2015/t'` as the hint. No year is accepted — the answer
  reminds you the row is shown as reported, never converted, until a
  `price_year=` supersession lands.

## Evidence

A row names where its number is printed: `anchor_scheme` (`sentence`, a range, a
numeric atom, or raw offsets) and `span` (the string, or `[chunk, start, end]`).
It also points at a `quantifies` edge from the paper chunk to the measurand
node. Every measure on the same chunk and measurand shares that one edge and
keeps its own span on its row. More than one span per result: the extra edges
are listed in `meta.extra_anchors` as `{link_id, anchor_scheme, span}`.

- A `measured` row whose anchoring link is gone (the chunk or paper was
  deleted) is **anchor-lost**: it stays, shows as such when read, and ranking
  reads skip it until it is re-anchored (not built yet). Its review goes stale.
- `tier='measured'` is **refused** without an anchor on a paper chunk, and refused
  when `source_attribution='cited_work'` (a restated number is `asserted`).
- `extraction_status` is `anchor_matched` when the literal occurs in the span's
  text, `anchor_mismatch` when it does not or when the span names nothing in
  the chunk (flagged, never refused), `unverified` with no anchor. The span is
  resolved under its scheme — an offsets slice, the named sentence(s), or a
  numeric atom's containing sentence — so a wrong `s<N>` flags, not matches.
  An `anchor_scheme` outside `sentence` / `sentence_range` / `numeric_atom` /
  `offsets`, or a span that scheme's grammar cannot read, is refused.
  Positional sentence, range, and atom IDs must name the selected chunk.
  A sentence range with either endpoint outside the chunk flags `anchor_mismatch`.
- A sentence span is `s<N>` naming the chunk's N-th sentence under the anchor
  splitter, numbered from `s0`. Read a chunk's sentence ids before writing:
  `get {"path": "paper/get", "id": "pc<id>", "view": "sentences"}` (or
  `get {"path": "paper/get", "id": "<pa>~<ord>", "view": "sentences"}`) renders the block as numbered
  `s0: …`, `s1: …` lines — pick the `s<N>` whose text prints your literal,
  then write `anchor={'chunk': 'pc<id>', 'anchor_scheme': 'sentence',
  'span': 's<N>'}`. Follow a fitted page's
  `rest: get {"path": "paper/get", "id": "<pa>~<ord>/sentences/s<K>..<M>"}` to continue with the
  same numbering. If the response marks a sentence as an excerpt, verify
  any literal beyond the excerpt against the stored chunk text.

## Flags

A measure is never refused for a missing condition. A measurand lists
`required_conditions` (on itself or any ancestor along `specialises`); a run
whose context inputs lack one is stored with `meta.escalation` naming it, and
readers that rank values skip flagged rows.

## Corrections

Rows are append-only. Wrong or updated numbers are replaced by a new row that
points at the old one (`supersedes`); the old row stays as history and drops out
of live reads. The replacement must state the same number under the same
conditions: same subject, subject label, measurand, direction and condition
set — a row measured under different conditions is a new run, not a
replacement. The measure API allows changes to `trusted`, the first
`superseded_by` / `superseded_at` pair and `extraction_status` set to
`human_checked`. `meta.extra_anchors` is written when the row is written.

The database has an operator-only exception for gr727770. With the
transaction-local `precis.allow_writer_relabel` flag, `model` may change
from `gpt-6-astra` to `gpt-6.2-astra` on rows created on 2026-11-18 UTC.
The repair script requires verified measure IDs and refuses to invalidate a
review pinned to the current measure SHA.

A measurand's canonical unit, dimension kind and SI vector cannot be changed
while it has live measures. Measures are never deleted, and a ref with measures
about it (or measuring it) cannot be hard-deleted. Merging a ref that has
measures about it or anchored to it is refused, naming the count; re-pointing
measures onto the survivor is not built yet.

## Write a run

`create {"path": "measure/put"}` writes one run: the output's printed literal in `text=`,
its fields in `meta=`, the input rows in `items`. All in one transaction; a
refusal writes nothing. One more refusal: a live output row with the same
measurand, subject, anchor scheme, span, value **and input condition set** is
a **duplicate** — the same number under the same conditions is already
written; `get` it. The condition set is the run's canonical input rows plus
the output's own `conditions`, compared independent of order, reported unit
and label: one span reporting 12% FE at −1.35 V and again at −1.55 V is two
runs, and the second lands. `supersedes` replaces a row only under the same
conditions — a number measured under different conditions is a new run, not
a supersession.

```python
create {"path": "measure/put", "text": "95", "meta": {"measurand": "measurand/faradaic-efficiency", "subject": "pa12", "subject_label": "Cu NWA", "subject_group": "fi345", "reported_unit": "%", "reference": "RHE", "tier": "measured", "anchor": {"chunk": "pc678", "anchor_scheme": "sentence", "span": "s3"}}, "reason": "qu202467 pilot extraction", "items": [{"measurand": "measurand/potential", "literal": "-0.5", "reported_unit": "V", "reference": "RHE"}, {"measurand": "measurand/reaction-product", "literal": "NH3", "condition": "product"}]}
```

- **`meta`** (the output): `measurand` (taxon handle, path or id) and
  `subject` (ref handle or id) are required; optional `subject_label`,
  `subject_group`, `reported_unit`, `price_year` (the year a currency figure
  is priced at, when the unit token does not say it), `value_num` /
  `value_low` / `value_high` /
  `value_err` / `value_text` / `value_bool` / `value_form`, `reference`,
  `normalization`, `normalization_status`, `tier`, `origin`,
  `source_attribution`,
  `measurand_status`, `anchor`, `extra_anchors`, `supersedes` (a measure id or
  `mx` handle), `derived_from` (a list of them), `note` (free text, at most 500 characters;
  stored on the row, shown by `get`, fixed once written), `run_key`
  (else minted) and `model` (the writing model).
- **`anchor`** is `{chunk: <chunk handle or id>, anchor_scheme, span}`; the paper
  is the chunk's own. `tier='measured'` needs one.
- **`items`**: each input row takes the same fields plus its own `literal`
  (`text` is accepted as the same word) and `condition` (the label that
  satisfies a required condition, e.g. `product`). An input inherits the
  output's `subject`, `subject_group` and `anchor` unless it gives its own;
  `direction` is `input` (default) or `covariate`. Items take `note` too.
- **Errors** are `BadInput` naming the field (`items[1].measurand: ...`) with a
  `next:` example; an unknown field is refused with the accepted list.
- **`reason`** goes to the revision context like `measure/edit`'s.
- **Answer**: the run key, one line per written row (`mx12 output ...`), then
  `flagged:` lines for anything flagged, each with its reason: a
  `meta.escalation` entry — a missing required condition, no molar mass, an
  `implausible_value` (the canonical value is 3+ orders of magnitude from the
  median magnitude of at least three currently approved live values for the
  same measurand and effective currency and price year, where applicable) or
  `glyph_suspected` (the source paper's extracted text is flagged; a
  correction record on the paper whose span lies in the measure's anchored
  span and names its literal clears it, an unrelated one does not) — or
  `anchor_mismatch` (the literal is not in the anchored span: check the chunk).

A reading with no stated unit or the bare unit `1` skips the
`implausible_value` check. A printed scale such as `%` still gets checked.

## Recheck a batch

`measure_accept` samples a run's rows and has a frontier model verdict
each; `params.papers` re-scopes it to every live output row on the
named papers regardless of run token (a re-run's dup-skipped rows keep
their older token, so a token-scoped re-accept never reaches them):

```python
create {"path": "job/put", "job_type": "measure_accept", "executor": "coordinator", "params": {"papers": ["pa452964", "pa1820"], "sample_n": 60, "bar": 0.05}}
```

The paper-scoped verdict reviews rows but never counts as a token-batch
verdict. While a `survey_extract` job still carries the token a run-level
accept is refused.

`create {"path": "measure/put", "mode": "recheck", "papers": []}` is the
deterministic counterpart — a hand-run dry run, never a cadence: the
current `table_recipe` extraction guards (count-column, sub-header,
anchor-cell, label/correction/enumeration/unit refusals) are re-run over
the papers' live recipe rows, and each row that would now be refused is
listed with its reasons. `dry_run` defaults to True; with
`"dry_run": false` each refused row gets a `rejected` ledger
review — the measure kind's retraction, which drops it from rankings.
A refused row whose newest current review is an approval or already a
rejection is kept, not re-reviewed, and counted as `kept: approved` /
`kept: already rejected` — running the apply twice writes nothing the
second time.

```python
create {"path": "measure/put", "mode": "recheck", "papers": ["pa452964"]}
create {"path": "measure/put", "mode": "recheck", "papers": [452964], "dry_run": false}
```

## Review a row

```python
create {"path": "measure/edit", "id": "mx12", "text": "95 is printed in the anchor sentence", "review": "model", "verdict": "approved", "meta": {"model": "claude-opus-5-5"}}
```

- `"review": "<review>"` is the reviewer's kind, `human` or `model`; `'verdict'` is `approved`
  or `rejected` (required, no default); `text=` is the
  note; `"meta": {"model": "<model>"}` names the model (`version` optional).
- The review is taken at the row's sha now: a later change to a fixed field
  makes it `STALE` in `get`. Reviews append; a second one never replaces the first.
- **A model review must name its model** (`meta.model`), or it is refused.
- **A human review** is a sign-off the session relays, as with
  `create {"path": "draft/edit", "review": "human"}`: `create {"path": "measure/edit", "id": 12, "review": "human", "verdict": "approved", "meta": {"actor": "reto"}}`. The actor is
  `meta.actor`, else `human`; the model is always NULL, and a `meta.model` on a
  human review is refused ("a human review has no model").
- The ledger's actor is plain text, so an agent could claim to be a person.
  Relay a human sign-off only when the person gave it; the record is a claim,
  not proof.
- The answer is the review id, the verdict and the sha. `get {"path": "measure/get", "id": 12}` lists it under `reviews:`.
- **No other edit exists.** `create {"path": "measure/edit"}` without `"review": "<review>"` is
  refused: rows are append-only. Correct a number with a new `measure/put` carrying
  `meta.supersedes=<mx id>` (same measurand, subject, label).

The review ledger is the shared one (target kind `measure`) and covers the fixed
fields only, so setting `trusted` never makes a review stale.

## Extraction pass

How a corpus of claims becomes reviewed measures.

1. **Propose.** Read one finding with its anchored chunk text and write the
   runs you see: one run per claim and condition set ("95% at -0.5 V and 61%
   at -0.9 V" is two runs), each holding exactly the `measure/put` arguments above.
   The measurand is a taxon from `search {"t": "taxon"}`; one that is
   missing is minted first.
2. **Check.** Test every proposal before any write: the literal occurs in the
   chunk text on number boundaries, the measurand and subject resolve, the
   unit fits the taxon's `canonical_unit`, a `measured` run has its anchor.
   Failures go back to the proposer; nothing is written.
3. **Write.** `create {"path": "measure/put"}` each checked proposal with
   `"reason": "<quest id> pilot extraction"`, one call per run. Keep the
   returned `mx` ids and flags.
4. **Review.** A reviewer on a larger model reads each written row
   with `get {"path": "measure/get", "id": "<N>"}` and its chunk, then edits it (`measure/edit`) with
   `"review": "model", "verdict": "<verdict>"` and a one-line note. Rows it rejects are
   corrected by a new `measure/put` with `meta.supersedes`; anything it cannot decide
   goes to a person.

Report what was left out (claims with no anchor, no number) rather than
extracting them.

The same pass also runs as two jobs. `create {"path": "job/put", "job_type": "survey_extract", "params": {"paper": "<id>"}}` reads one paper's chunks, writes the checked runs
tagged with a batch token in `meta.extraction_run`, then spawns
`measure_accept`. `measure_accept` has a frontier model review a stratified
sample of that batch and accepts or fails the batch (default bar 5%); the
verdict lands in the accept job's `meta.acceptance`. Run `measure_accept` on
its own (`params={'paper': <id>, 'extraction_run': <token>, 'sample_n': N,
'bar': 0.05}`) to re-accept a batch without extracting again. `paper` may be
omitted — the batch is then the whole run token across papers and the sample
stratifies by paper × measurand. `params.papers=[<id>, …]` is the re-review
scope: it samples every live output row on those papers regardless of
`extraction_run`, so rows a re-run skipped as duplicates (they keep their
older token) are reviewable; the verdict is recorded under a synthetic
`papers:<ids>` token that grants nothing to batch acceptance.

The verdict is read, never written onto rows (a row's `meta` is frozen).
Each `meta.acceptance` records its coverage, frozen at the draw:
`papers` — the papers in the sampling frame — and `max_id`, the frame's
row-id high-water mark (rows minted under the token after the draw were
never in the frame). A run-level accept (`extraction_run` without
`paper`) is refused while `survey_extract` jobs still carry the token.
A verdict counts only with both coverage fields, `bar` at or under the
default 5%, and `z` at or above the default 1.645, so a loose-bar or
loose-z re-accept can neither grant nor overturn and a pre-coverage
verdict grants nothing.

## Table recipe

For parsed pipe tables, the pass makes one table-level recipe call and expands
its series into cell-anchored runs; an unparsed table or unusable recipe falls
back to per-cell reading. Table outputs and inputs carry `meta.table` cell
coordinates, header, column header, row label, header unit, orientation and
caption link. Log-scale series record `meta.transform` (`log10` or `ln`), store
the transformed value, and retain the printed exponent as `meta.printed_value`;
a label printing `log`/`lg`/`ln` sets it even when the recipe omits it. The
reviewed span is the column header cells plus the data row, with the caption
(or the chunk's own leading title) beside it; a value column that prints no
header drops as `no_header_in_span`. A continuation chunk's header lives in
the run head's text — it rides `meta.table.header_text` so the cited span
still shows it. Several columns naming one measurand emit one run each —
the run records the column it took as a condition — never a silent pick,
and each auto-matched column passes the same checks on its own label and
header unit (its own log token sets the transform, a printed unit that
can't convert drops as `unit_dimension_mismatch`). A label marking a
correction, difference or delta row (`correction`, `delta`, `diff`,
`error`, `Δ`/`δ` — but `ΔE_ads`/`ΔH_ads` is the measurand's own symbol —
`ZPE` — but `ZPE-corrected` is the corrected measurand) drops as
`correction_row`; an exact 0 on an energy measurand marked as the
reference/zero of the scale drops as `reference_zero`. Series
whose cells are a printed index run (`0..n`/`1..n` across the axis) drop as
`index_enumeration`; a label naming a different quantity than the measurand
(`formation energy`, `equilibrium constant`, `absorption energy`/`E_abs`)
drops as `label_measurand_mismatch`; an output subject no cited span names
drops as `subject_not_in_span`.
