---
id: precis-taxon-help
family: science
title: precis — taxon (term taxonomy nodes)
summary: put and read a taxon — a named term with a definition, an earned status and an optional dimension
answers:
  - how do I add a term to the taxonomy?
  - which meta keys can a taxon carry?
  - why is my taxon refused with status='systematic'?
  - how do I give a taxon an SI dimension?
  - how do I put a taxon under a parent, and what is an axis?
  - why is my taxon refused under a parent (cycle, missing key, wrong kind)?
  - how do I see the chain from a taxon up to its root?
  - how do I list the narrower terms under a node, on one axis?
  - why is my put refused as a duplicate, and how do I mint anyway?
  - how do I address a taxon by name path like measurand/temperature?
  - how do I search findings or papers classified under a taxon node?
  - how do I see what an AFM node's instances split into (facet counts)?
  - why is my put refused as too close to a sibling under the same parent?
  - how do I sharpen the definition or excludes of an existing taxon?
applies-to: taxon/get, taxon/put, taxon/edit, taxon/delete, taxon/tag, taxon/link, search (t="taxon")
status: active
tags: [workflow]
kinds: [taxon]
---

# precis-taxon-help — taxon

A `taxon` is a named term: a name, a one-sentence definition that states the
whole meaning on its own, and optional structure (dimension, aliases, a
required-key contract on root nodes). Handle `tn<id>`. Nodes form a hierarchy
(a node can have several parents). Which node to attach a ref to, when to
mint, and how to keep siblings from overlapping: `precis-classify-help`.

## Add a term

```python
create {"path": "taxon/put", "text": "turnover frequency — the number of catalytic cycles per active site per unit time", "meta": {"dimension_kind": "si", "si_vector": "0,0,-1,0,0,0,0", "canonical_unit": "1/s", "aliases": ["TOF"]}}
```

`text` is `<name> — <definition>`: an em-dash, a whitespace-surrounded
en-dash or a newline splits the two — an unspaced en-dash inside a name
(`Lennard–Jones`) stays in the name. The definition becomes the searchable
card, so write it to be matched by meaning, not by the name.

A put that looks like an existing node is refused, naming it (`tn12 turnover
frequency (rate/turnover-frequency)`) with the reason. Candidates are: same
name or alias as the new node's name or aliases, with case and separators
folded (`dedupe-turnover` == `dedupe turnover`) but symbols kept — a shared
slug alone is not a duplicate (`DimeNet` and `DimeNet++` both slug to
`dimenet` and stay distinct); then, when the
embedder is up, a node whose card is within cosine distance 0.25 (lexical
only when it is down). A candidate with a different dimension is never
offered: both nodes carry `dimension_kind` and the kinds differ, or both are
`si` with different `si_vector`. A node with no `dimension_kind` is never
ruled out this way. To mint anyway: `create {"path": "taxon/put", "dedup": false}` (with the same text and meta).

A node put under a parent (`link=<parent>, rel='specialises'`) is also compared
with that parent's existing children, and refused when its definition reads
like one of them: the refusal lists each sibling's handle, path and the reason
(`embedding similarity, cosine distance 0.12`, or `word overlap 0.60` when the
embedder is down). The create-time link carries no axis, so every child of the
parent is compared. A near sibling gets this refusal, not the duplicate one
above; only an exact name/alias match under the same parent reads as a
duplicate. To mint a distinct near match, name the existing node by its
whole handle, name or alias in a `meta.excludes` entry. For example,
`meta={"excludes": ["held-out test accuracy (tn711338)"]}` distinguishes
training-set accuracy. A named boundary in either node's `includes` or
`excludes` clears the near match. Exact identity checks still apply.

For a repo-dev vocabulary term, set `meta.pointer` to the start-here file
or code anchor, with the relevant skill if there is one. Link to the matching
topic hub so the term is found under the repo-dev vocabulary root `tn559460`.

```python
create {"path": "taxon/put", "text": "<term> — <gloss>", "meta": {"pointer": "src/path/file.py::Symbol · skill <name>", "aliases": ["<legacy name>"]}, "link": "taxon:<parent tn>", "rel": "specialises"}
```

Replace `<parent tn>` with the topic hub's handle and use an empty alias list
if the term has no synonyms. You can also supply the name and definition as
`title="<name>", body="<definition>"` in place of `text=`.

## meta keys

Only these are accepted; any other key is refused and the allowed set is listed.

| key | value |
|---|---|
| `aliases` | list of strings |
| `dimension_kind` | `si`, `currency`, `count`, `dimensionless`, `scale` or `categorical`; omit if unknown |
| `si_vector` | seven comma-separated integers (SI base exponents), e.g. `"0,0,-1,0,0,0,0"`. Required with `dimension_kind='si'`, refused without it |
| `canonical_unit`, `value_type`, `allowed_values`, `standard_ref`, `higher_is_better` | descriptive, stored as given |
| `display_unit` | the unit people expect for a measurand (`Å`, `eV`, `%`, `µmol h⁻¹ cm⁻²`); measures are stored in SI (`canonical_unit`) and shown in this unit. A unit pint reads with the same dimension as `canonical_unit`; a named physical constant (`boltzmann_constant` — multiples of k_B, for a `J/K` canonical) is also accepted (gr721110); a `canonical_unit` pint cannot convert (`USD`, `pH`) allows only itself. See `precis-measure-help` |
| `includes`, `excludes` | lists of non-empty strings: boundary examples that belong, and near-misses that do not (each naming the node it belongs to). Shown on `get`, not searched. How to write them: `precis-classify-help` |
| `start`, `contract` | `start=true` marks a root; `contract={"required_keys": [...]}` only on a start node |
| `legacy_source`, `applies_to_ref` | provenance and a pointer to the subject node |
| `pointer` | a term's start-here anchor (`path/file.py::Sym`, a doc path or a skill name); every node under the repo-dev vocabulary root `tn559460` carries one (its contract requires it) |
| `file_mirror` | `{'path', 'namespace', 'line'}` source identity of a node mirrored from a file; dedup never crosses a namespace |
| `required_conditions` | list of condition names a measure of this term must have among its input rows (e.g. `["product", "potential"]`); allowed on any node, a descendant inherits its ancestors' names along `specialises`. A missing one flags the measure, never refuses it. Not the same as `contract.required_keys`, which binds taxon meta |

## Put a node under a parent

"Y specialises X" means Y is the narrower term and X the broader one. Link the
narrow node to the broad one; `rel='generalises'` written the other way round
is the same edge.

```python
create {"path": "taxon/put", "text": "faradaic efficiency — the fraction of charge that goes to the product", "meta": {"dimension_kind": "si", "si_vector": "0,0,0,0,0,0,0", "canonical_unit": "dimensionless"}, "link": "taxon:12", "rel": "specialises"}
create {"path": "taxon/link", "id": 40, "target": "taxon:12", "rel": "specialises", "meta": {"axis": "composition"}}
```

`meta={"axis": ...}` on `taxon/link` names the angle of the edge (any non-empty
string); a node may have parents on different axes. Re-linking the same pair
with a new axis replaces it. `meta=` on `taxon/link` is accepted for taxon only;
other kinds refuse it.

Reuse the parent's or campaign's existing axis labels. `composition`,
`periodic`, `termination` and `material-class` remain valid; the six
questions in `precis-classify-help` guide general classification without
requiring existing axes to be renamed.

A link is refused, writing nothing, when:

- either end is not a taxon (the refusal names the handle and kind; to attach
  another kind of ref to a taxon use `rel='instance-of'`);
- it would make a cycle, or links a node to itself (both ends are named);
- the target is a chunk (`~N`) rather than a whole node;
- a start node above the new parent requires a key the node lacks. Each start
  node's `contract.required_keys` binds every node beneath it, however many
  levels down, so give the key in `meta=` on put: `create {"path": "taxon/put", "meta": {"dimension_kind": "si", "si_vector": "<si_vector>"}, "link": "<link>"}`.

## Read the hierarchy

`get {"path": "taxon/get", "id": ["measurand/temperature", "tn12"]}` accepts mixed
paths, handles and numeric ids in caller order. The default gives summaries;
`view="list"` gives titles and `view="ids"` gives handles (up to 300 ids).
Per-node views such as `path` and `facets` read up to 50 ids;
facet `sort` and `cross` selectors apply to every node and continuation.

`get {"path": "taxon/get", "id": "tn12"}` adds one line of direct parents
(`specialises: tn3 rate [composition]`) and a child count.
`get {"path": "taxon/get", "id": "tn12", "view": "path"}` prints one chain per route up to a
start node, start node first, each hop as `<handle> <name> — <first sentence of
the definition>` with the edge's axis between hops. A node reaching no start
node says so and prints its partial chains; chains beyond 20 are counted, not
shown. `get {"path": "taxon/get", "id": "/unrooted"}` lists every node that reaches no
start node, or says none do. `get {"path": "taxon/get", "id": "/unmapped"}` lists the
nodes seeded from the legacy registries whose dimension could not be mapped
(`dimension_kind` empty), so a curator can set it.
`get {"path": "taxon/get", "id": "/coverage"}` reports review coverage by kind —
each kind's live refs, the share `considered` inside the last
`"days": "<N>"` (default 30) on their current content sha, broken
down by reviewing model (`kg-review:<model>:<date>:ok|fixed` stamps;
see `precis-edit-help` §Mark a node considered).

## Meta table over many nodes

`get {"path": "taxon/get", "view": "meta", "id": []}` or `under=` prints one row per
node — handle, name, slug, `display_unit`, `required_conditions`, axis —
the measurand fields `get` alone does not show:

```python
get {"path": "taxon/get", "view": "meta", "id": ["tn465823", "tn465824"]}
get {"path": "taxon/get", "view": "meta", "under": "measurand"}   # every descendant
get {"path": "taxon/get", "id": "measurand", "view": "children"}           # direct children only
```

An id list caps at 50; `under=` walks the same descendant set
`search` takes as `under` (the node itself excluded).

## Facet counts under a node

```python
get {"path": "taxon/get", "id": "technique/afm", "view": "facets"}
get {"path": "taxon/get", "id": "tn12", "view": "facets", "sort": "gap", "cross": ["method", "object"]}
```

Counts the instances (any kind) with an `instance-of` link into the node's
subtree, per value on every OTHER axis they carry: other `instance-of` links
to taxa outside the subtree, grouped by the axis label of the value's nearest
labelled `specialises` edge (a value is the linked node itself, no roll-up),
plus the machine-written categorizer facets (`DOMAIN`, `STUDYTYPE`, `SCALE`,
`MATERIAL`, `PROPERTY`, `TRANSPORT` and `topic:`), each marked with its pass
version and an `unclassified` row (`no value` = the pass ran and wrote none,
`not processed` = it has not seen the item). Treat categorizer values as a
filter hint, not curated truth. Every view states the instance total.

`"sort": "<sort>"`: `split` (default) orders axes by how evenly they split
the set, values by count; `recent` keeps instances created in the last 90 days;
`evidence` keeps only findings and measures; `name` is alphabetical; `gap`
with `"cross": ["<axisA>", "<axisB>"]` lists the cells of two axes thinnest
first, empty ones leading (values seen on each axis). At most 8 axes and 15
values per axis are shown, the rest as `+N values (M items)`. Narrow with
`search {"t": "finding", "under": "<value handle>"}` (any kind) instead of paging.

## Address a node

In `get`, the `under` of `search` and `create {"path": "taxon/link", "target": "taxon:..."}`:
`42`, `tn42`, `taxon:42`, or a path of names, slugs or aliases joined by `/`
and never starting with one: `measurand/temperature` means a node
`temperature` whose parent is `measurand`. A slug segment resolves even
when it drops the name's symbols (`dimenet` still addresses `DimeNet++` —
and becomes ambiguous once a `DimeNet` node shares the slug). A lone
`temperature` is a plain term lookup. Several matches are refused with each
candidate's handle and
path; no match lists near candidates. A leading `/` is a list view
(`/unrooted`, `/unmapped`, `/recent`, `/coverage`). A link from another kind
(`rel='instance-of'`) and the create-time `link` of `taxon/put` take the id only.

## Search

`search {"t": "taxon", "q": "<q>"}` matches the name and the definition, lexically
and by meaning; a word that appears only in the definition finds the node
even with the embedder down. A `q` equal to a node's name or alias leads the
page with `exact: tn12 …`; a slug-only hit (symbols dropped, as `DimeNet`
vs `DimeNet++`) ranks normally instead. When `q` names no node and nothing
matches lexically, the first line reads `no taxon named '<q>'; nearest by meaning:` and
at most 3 semantic hits follow (synonym queries still land).

```python
search {"t": "taxon", "under": "measurand/temperature", "axis": "method", "depth": 2}
search {"t": "taxon", "under": "tn12", "q": "calorimetry"}
```

`under=` returns the descendants of that node, never the node itself.
`axis=` keeps only edges whose axis equals it (every hop); `depth=N` means at
most N hops (default unbounded). Without `q=` the set is listed by depth,
then name, with each node's first definition sentence; with `q=` the ranked
hits are cut to that set. `axis=`/`depth=` without `under=` are refused.
Search accepts at most `page_size=100`. Use the children view above to
list direct children with their metadata.

On every other kind `under=` selects instances: `search {"t": "paper", "under": "technique/afm", "q": "tip radius"}` returns only papers with an
`instance-of` link into the AFM subtree (the node itself included), ranked by
`q=`, or newest first without it (finding takes no `q=` here: list it). A list intersects:
`under=["technique/afm", "method/dft"]`. A non-taxon handle (`me5`) walks the
`part-of` tree instead. See `precis-search-help`.

## Sharpen an existing node

```python
create {"path": "taxon/edit", "id": "tn12", "meta": {"definition": "...", "excludes": ["x (see tn7)"]}}
```

`taxon/edit` changes only `definition`, `aliases`, `includes` and `excludes`, with the
same validation as put, and re-cards the node so search and the embedding see
the new wording. Name, status, dimension and contract are not editable.

## Status is earned

A new taxon is `proposed`. `create {"path": "taxon/put", "meta": {"status": "systematic"}}` is refused;
`systematic` is reached by usage, not by asking.

## Read

`get {"path": "taxon/get", "id": "tn12"}` shows the name, definition, aliases, status,
dimension, start-node marker and tags. `search {"t": "taxon", "q": "how fast the catalyst cycles"}` matches on the definition.
