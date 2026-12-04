---
id: precis-draft-rich-content-help
family: drafting
title: precis — figures, images, code blocks, and data tables in a draft
summary: figure chunks (blob/graph/canvas/structure-view media, clearance gate by origin), code chunks (verbatim payload, language tag, no hygiene inside), and table chunks (structured data, four edit forms, LaTeX-recovered grids)
answers:
  - how do I add a paragraph, figure, table, or code block to a draft?
  - how do I put an exact MCP call list or code listing in a draft, verbatim?
  - how do I attach an image to a draft chunk, and who owns clearance for a third-party figure?
  - how do I turn a data table into a rendered graph in a draft?
  - how do I render a structure or se block as a figure in a draft?
  - how do I embed a pathway energy profile with kinetics in a draft?
  - how do I edit one cell of a table chunk without rewriting the whole grid?
  - how do I add a calculated column, footer total, or column stats to a draft table?
applies-to: draft/put, draft/edit
status: active
tags: [drafting]
kinds: [draft]
---

# precis-draft-rich-content-help — figures, code blocks, and tables

## Figures & images

A **figure** is a chunk whose caption is `text` and whose image bytes are
stored separately (never in `text`): `chunk_kind='figure'`, image
**base64** in `image=`, plus `origin=`:

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "figure", "text": "Fig 1. Device cross-section.", "image": "<base64>", "origin": "original", "at": {"after": "dc12"}}  # our own diagram/schematic
```

`origin` ∈ `{original, own_graph, third_party}` drives a **clearance
gate**: a `third_party` figure needs a **granted, unexpired**
`permission={'publisher', 'permission_id', 'status', 'granted_at',
'source_paper'}` (also accepts `requested_at`/`scope`/`required_credit`;
`status` ∈ `requested|granted|denied`) or **export fails**. `mime=` is
sniffed when omitted. Set clearance later with `create {"path": "draft/edit", "id": "dc<id>", "origin": "third_party", "permission": {"publisher": "<publisher>", "permission_id": "<permission_id>", "status": "granted", "granted_at": "<granted_at>", "source_paper": "<source_paper>"}}` — caption/image
bytes stay put. The caption **is** the figure's `text`, so it edits like
any other prose: `create {"path": "draft/edit", "id": "dc<id>", "text": "…"}`.

A figure's **medium** is separate from `origin`: a static **blob**
(`image=` above), a data-driven **graph** (`own_graph` + a render recipe,
below), or an editable SVG canvas (`has-figure` edge). Clearance is
medium-aware — no blob and no canvas = **uncleared**. Raster blobs embed
directly. Static SVG blobs rasterise to PNG. An editable canvas supplies
its current PNG, rendered on demand after an edit. See
[[precis-figure-help]] to attach a canvas at a draft figure chunk.

**Graph** (`origin='own_graph'`): give it **`render=`** (the Python that
draws it) instead of `image=`, and **`plots=[dc<id>]`** (the data/table
chunks it reads):

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "figure", "text": "Fig 2. Band gap vs lattice constant.", "plots": ["dc42"], "render": "import matplotlib.pyplot as plt\nt = data[\"tables\"][0]\nplt.scatter([r[0] for r in t[\"rows\"]], [r[1] for r in t[\"rows\"]])", "at": {"last": true}}  # the data/table chunk(s) it renders; plotted chunks arrive as data["tables"]
```

The render code runs **sandboxed, lazily** (never at `draft/put` time): the first
export (docx/LaTeX) or reader view of the figure renders it, saves the PNG,
and later exports reuse it. It receives `data={'tables': [...]}` and `out`
(the PNG path). A render error shows up as an export warning (the figure
falls back to caption-only) and is retried on the next export. The image is
**deferred** — a placeholder until then. Each export or view compares the
plotted tables' current content to the key stamped at the last render and
re-renders on mismatch, so editing a plotted table refreshes the graph (the
`plots` edge is the one reactive recompute). A graph is otherwise an ordinary `figure` chunk — clearance,
caption, export all apply identically.

**Check the render before export.** `get {"path": "draft/get", "id": "dc<figure>", "view": "render"}` executes the render NOW: on success the PNG comes back
in the result itself (an image block on the MCP surface — you see the
rendered figure, not just its byte count; the reader also serves it at
`/drafts/blob/<dc>`, exports embed it as-is), on failure the error tag
plus the sandbox's stderr — the traceback. `get {"path": "draft/get", "id": "<slug>", "view": "render"}` is the same
check across every figure in the draft (pending/stale figures render;
fresh and known-failed ones just report their stamp) — run it before
`draft_export` so a broken recipe surfaces there, not mid-job. The
hygiene report (`view='hygiene'`, and the outline's hygiene footer)
flags render-pending, stale and recorded-failed figures read-only —
no render executes until a `view='render'` call or export asks.

## Picture a structure or se block — a view figure

A **structure view** figure (`origin='original'`) is a ball-and-stick
picture of a `structure` design, rendered server-side (no image bytes
needed). Pass the recipe in `meta={'view': {...}}`:

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "figure", "text": "Fig 3. (8,8) nanobud, bud22.", "meta": {"view": {"source": "structure:nanobud-review-figs-bud22", "camera": {"azimuth_deg": 30, "elevation_deg": 15}, "refine": 2}}, "at": {"last": true}}  # refine 0 wire | 1 shaded | 2 gradients
```

`camera` takes `azimuth_deg`, `elevation_deg`, `twist_deg`, `projection`
(`ortho`|`persp`), `zoom`; a periodic structure with no camera keys gets an
oblique perspective default (azimuth 35, elevation 25, `projection:
persp`) — a bare `Camera()` would stare straight down a lattice axis.
`style` takes `stick_radius`,
`ball_scale`, `color` (`cpk`|`mono`|`layer` — `layer` darkens each element
colour by the atom's z so a slab's layer stack and a dopant inside it read
at a glance), plus the render knobs `halo`/`fog` (booleans; `fog` is the
depth cue) and `scalebar` (`"auto"`, `false`, or `{"length": Å}`). A
structure with no stored bonds — metal slabs never record any — renders
its nearest-neighbour coordination detected by distance (MIC, covalent
cutoff), not floating balls. Rendering is lazy like a graph: first export/view
renders, and a later geometry edit to the structure re-renders on the next
export. Limits: values are validated at `draft/put` (zoom 0.1-20, `stick_radius`
0.01-2 Å, `ball_scale` 0.05-3, `refine` an int); structures over 20000
atoms are refused, and large ones render at reduced `refine`. **Bonds that
cross a periodic cell wall are not drawn** (a periodic sheet shows missing
bonds at the edges). It pins the live slug.

From an `se` design, name the block instead of the structure:
`meta={'view': {'source': 'se:nanobud-review-figs', 'block': 'bud22', ...}}`.
The block's bound structure is resolved at `draft/put` and pinned (`block` may
be omitted when exactly one block is bound; the error lists the bound
blocks otherwise). A generated block's structure is `<design>-<block>`;
re-generating it (delete that structure, then `generate`) re-mints the
same slug, and the figure re-renders on the next export. Rebinding the
block to a structure with a different slug does not move the figure — put
a new one. The `draft/put` reply names the provenance (`se:<design> block '<b>' ->
structure:<slug> v<N>, generator <g>`); copy what the reader needs into
the caption, nothing is added to it for you. One block per figure; a
composite of several posed blocks is not supported.

**Editing a recipe in place.** `create {"path": "draft/edit", "id": "dc<figure>"}`
rewrites a computed figure's recipe on the live chunk — the `dc<id>`
handle (and every cross-ref into it) is kept:
`"view": {"source": "structure:<slug>", …}` for a structure view
(the put-side `meta={'view': …}` spelling works too),
`"render": "…", "plots": ["dc<id>", …]` for a graph — `render=`
alone re-codes, `plots=` alone re-targets the data (the edge set is
replaced wholesale). A rewrite marks the figure render-pending, so the
next export/view re-rasterises; `view=` doesn't combine with
`render=`/`plots=`, and a caption still rewrites with `text=`.

**Numbering and cross-references.** The exporters auto-number every
figure and table in document order and prepend the assigned label to its
caption — "Figure 3: …", "Table 2: …" — so the chunk text is the caption
ONLY: never write your own "Figure 1b."/"Table 0." lead (it prints
doubled — "Figure 3: Figure 1b. …" — and trips the caption hint on
write plus the hygiene report). Reference a float from prose by its
chunk handle — `[dc<id>]` renders as the target's label+number
("fig. 2", "table 1", capitalised at a sentence start) — never hard-code
a number: the assigned one shifts when a sibling figure/table is added,
moved or removed.

## Figure from a pathway

Use a stored pathway directly; no copied energies or Python recipe needed:

```python
create {"path": "draft/put", "id": "report", "chunk_kind": "figure", "text": "Main-route energy profile and stored kinetics.", "meta": {"view": {"source": "pathway:<slug>#profile", "route_only": true, "hide_supply": true, "kinetics": true, "size": [8, 5]}}}
```

`pathway:<slug>` defaults to `#profile`; `#graph` draws the network.
The PNG renders lazily on export or first image read. Source edits invalidate
the cache; Refresh uses the stored recipe, including its graph/profile choice.
The figure carries a frozen data package and a `derived-from` source link.

Options: `route_only` selects the shortest productive route (supply bridges
participate before pruning); `hide_supply` removes supply edges and isolated
states; `top_n_barriers=N` retains the N largest selected reaction barriers.
`label_threshold_eV` suppresses smaller barrier labels. `U` shifts states with
recorded `n_H` at V vs RHE; missing `n_H` remains unshifted. `size=[width,height]`
uses inches, each 1–24. Boolean options default false except `kinetics=True`.

Profile peaks show Ea and stored uncertainty, highlighting the largest route
barrier. The annotation reads stored log10 TOF, method, trust, temperature and
gas pressures; absent solves say "kinetics not solved". Rendering never runs
the solver. Kinetics stays at its recorded environment when `U` shifts the
profile; the two condition tables can differ. See `precis-pathway-help` for
decluttered text views and kinetics reads.

## Figure from a quest frontier

```python
create {"path": "draft/put", "id": "<draft>", "chunk_kind": "figure", "text": "Candidate frontier across two objectives.", "meta": {"view": {"source": "quest:<id>#frontier", "x": "barrier", "y": "energy", "trusted_only": false, "top_n": 12, "label": "handles"}}}
```

Use the quest handle for `<id>`. Give `x` and `y` together as two distinct
rubric objective keys, or omit both to use the quest's default axes.
`trusted_only=True` hides provisional candidates. `top_n` is an optional
positive integer that keeps the points closest to the frontier.
`label` accepts `handles`, `names`, or `none` (default).

The first export or figure view renders the PNG and freezes its plotted
data for export. The draft figure links back to the quest and refreshes
when its frontier inputs change.

## Code blocks

A `chunk_kind='code'` chunk holds a **verbatim code payload** — an exact
MCP call list, a shell snippet, a config blob — rendered as a listing on
export (`lstlisting` in the PDF, monospace in docx). Pass the source as
`text=` and tag its language in `meta`:

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "code", "text": "<the exact call list, one call per line>", "meta": {"language": "python"}, "at": {"after": "dc12"}}
```

The payload is **verbatim, one chunk**: no blank-line split, no
dangling-handle gate, and no hygiene checks inside — a `[dc…]`/`[pc…]`
token in the source is literal text (it mints no link and feeds no
citation report), and the prose lint scans (abbreviations, citations,
house style) never look inside. `meta.language` is the `listings`
language name (`python`, `bash`, `sql`, `c++`, …) the PDF export passes
to `lstlisting` for highlighting; an unrecognised name still renders,
just unhighlighted. Edit the payload in place like any chunk —
`create {"path": "draft/edit", "id": "dc<id>", "text": "…"}` or `find=`/`insert` — under
the same verbatim rules.

`chunk_kind='listing'` (migration 0031) is the older sibling: same export
block and `meta.language` tag, but legacy write semantics — a
multi-paragraph payload splits into separate chunks and the prose scans
still apply. Prefer `code` for new verbatim blocks.

## Data / table chunks

A `chunk_kind='table'` chunk holds **structured data, not prose** — pass
it as `table={header, rows}` (or a markdown grid in `text=`, below); the
markdown you read back is *derived* (regenerated on every write), so the
numbers stay the source of truth and numerics-indexable.

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "table", "table": {"header": ["element", "gap_eV"], "rows": [["Si", 1.12], ["Ge", 0.67]]}, "caption": "Measured band gaps", "regen": {"source": "dft", "cmd": "vasp relax"}, "at": {"last": true}}  # the legend (optional); rides in the derived text; inert provenance metadata
```

Already holding the grid as **markdown**? `text=` accepts it — an
optional `**…**` caption line, then the pipe grid:

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "table", "text": "**Band gaps**\n| element | gap_eV |\n|---|---|\n| Si | 1.12 |"}
```

Cells get Excel-style typing (`1.12` lands a number, `true` a bool), so
stats and formulas work the same. Three rules: the whole `text=` must
be the table (a stray prose line refuses — put prose in its own
paragraph chunk), `text=` never rides with `table=`/`columns=`/`rows=`/
`footer=` (one data source per write; the legend is `caption=`), and
`text=` is a *create* input only — on `draft/edit` it's still rejected, use
the edit forms below. The create reply names the cells whose stored
value no longer prints back as the literal sent (up to five) —
`row 1 zip: '02134' stored as 2134` — so a silent coercion is visible
at write time; send `table=` rows as JSON strings to keep a literal
verbatim.

Editing: change the data, not the rendered text (`text=` is rejected on a
table chunk); the four forms are `table={'header':…, 'rows':…}` (whole
grid), `cell='<row-id>.<col-id>'` + `text=` (one cell — every row and
column carries a stable 4-char id minted at creation; `draft/get` prints them
on an `ids:` line under the grid, and `id='dc<id>~<rowid>.<colid>'`
reads the one cell; the column side may
also be the column's name; `text=` carries the new value — or write the
whole edit as one dict `cell={'row': '<row-id>', 'col': '<col-id>', 'value': …}`),
`find=` + `text=` (find-replace across
string cells, literal), `sub='s/a/b/'` (regex across cells, commits
immediately, no dry-run); plus `caption=`/`regen=` for metadata only.
`cell=` is type-inferred
Excel-style (int → finite float → bool → else string): `text='1.523'`
lands as a JSON number; a
non-finite `NaN`/`inf` stays a string. Excel-eager inference turns a
leading-zero code like `007` into int `7` — send the full `table=`
payload to force a type. An id that names no live row/column is refused
listing the table's ids (a deleted id never reappears); a zero-match
find-replace is refused too (chunk untouched); only one selector per
edit. Column renames go through the column schema (`rename_column=`),
not `cell=` — the header row carries no id.

For anything beyond single-cell edits use the **toon surface**
(precis-table-help): `get {"path": "draft/get", "id": "dc<id>", "view": "toon"}` renders the grid
with `#` row ids and `<id>:<name>` header cells plus a `hash:` line;
`patch=` edits a subset (`''`=unchanged, `null`=clear,
`mode='update'|'upsert'`), `toon=` replaces the whole grid, `base=<hash>`
guards against clobbering a concurrent write, and `add_column=`/
`drop_column=`/`rename_column=`/`move_column=`/`move_row=`/`rows=`+`at=`/
`drop_rows=`/`sort=` reshape by stable id — all as plain arguments.

## LaTeX-imported tables

A LaTeX-imported table flagged `needs-table-review` recovers its grid by
re-parsing the chunk's own raw LaTeX, so it's editable (and citable) like any
other — cells recovered this way stay **strings** (raw LaTeX carries no type
information). A chunk whose `tabular` genuinely isn't in its text refuses with
"no stored data"; don't hand-type a `table=` grid to defeat that, it risks
mangling live content.

For a LaTeX-sourced chunk the recovered grid has **no ids** — `find=`/`sub=`
patch the matched span *inside the raw LaTeX*, leaving the rest
byte-for-byte intact (no grid persisted, flag stays put), while `cell=`
needs ids it doesn't have. So the first `cell=` edit **converts** the
chunk to the canonical id-addressed grid — the raw LaTeX layout is
dropped (`\multicolumn` spans flatten, rules and `\,` spacing go), the
`\caption{}` legend survives in the derived text's lead line and the
`\label{}` anchor in `meta.label` — and then refuses, naming
the just-minted ids you couldn't have known; the retry with a real
`'<row-id>.<col-id>'` lands. Until that conversion, prefer `find=`/`sub=`
if the raw LaTeX must keep its layout. `caption=`/`regen=` can't ride
along with a `cell=`/`find=`/`sub=` edit on such a chunk: caption is
re-derived from `\caption{}` in the text, so patching metadata wouldn't
be read back. Passing both is a `BadInput`.

`table=` is unchanged — a declared wholesale replacement, so it still re-derives
from the grid you hand it. (A pre-schema table with no ids mints them on
its first write touch — cell=, find=, even a caption-only edit — and a
refusing cell= names the just-minted ids so the retry lands.)

For a cell holding raw LaTeX (`$\sim$` and friends), prefer `cell=`/
`text=`/find-replace over the whole `table=` **dict**: a value nested in
a `table=` dict doubles its backslashes on the wire, while
`text=` round-trips one correctly. For a whole grid with backslashes,
pass `table=` as a JSON **string**, not a dict:
`table='{"header": [...], "rows": [["$\\sim$3 aJ"]]}'` — decoded once
server-side, the same reliable channel `caption=` uses.

## Formulas, footer aggregates & stats

A column can carry a **formula** — declare it in `columns=` (the split-arg
form of `table=`):

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "table", "columns": [{"name": "qty"}, {"name": "unit_price"}, {"name": "line_cost", "formula": "qty*unit_price"}], "rows": [[2, 0.5], [4, 1.25]], "footer": {"line_cost": "sum"}}
```

Rows may omit all formula columns on create, whole-table replacement, and
`rows=` append; values then follow data-column order. Full-width rows also
work: use `null` for formula cells. Supplied non-null formula cells are
discarded and the reply reports their count.

Formulas reference **column names** (`qty*unit_price`), evaluate per row,
and are stored internally by column id — renames rewrite nothing.
Operators: `+ - * / // % **`, comparisons, `and/or/not`, and
`x if cond else y`. Functions:
`abs round min max sum avg sqrt log exp if_(cond, a, b)`. `min`/`max`/
`sum`/`avg` fold two-or-more columns of the SAME row —
`sum(qty, shipping)` is each row's qty+shipping — never down a column:
a one-column call like `sum(qty)` reads as a column total, so a new or
changed formula spelling it is refused. The column total is a `footer=`
aggregate (below), which a formula cannot reference — there is no
share-of-total spelling. Names are the
only references — attribute access, subscripts, f-strings, comprehensions
and imports are refused at write time. So is a formula that names a
column the table doesn't have: a new/changed formula must resolve every
name, and refuses with the valid column names/ids — a typo can't land.
A column a *stored* formula uses being dropped LATER is the `#REF`
case: the edit lands, the reply warns, and the dependent cells store
`#REF`. Any other per-row fault stores an error
marker cell and the write still lands — `#DIV/0`, `#REF`, `#VALUE` (a
type error — `*`/`+` on a text cell, or `%` with text as the LEFT
operand), `#NUM` (over-cap number), `#CYCLE` (a formula-dependency
loop, whose columns are never evaluated), `#ERROR`. An error-marker
operand propagates to dependents — the first error operand wins, so
`#REF` stays `#REF`. The reply's warning names the faulting cells, and
for a cycle names the loop's columns with the way out.

On an **existing** table, `draft/edit` has no `columns=` kwarg:
`add_column={'name': 'total', 'formula': 'a*2'}` adds a formula column;
`table={'columns': [...], 'rows': [...]}` (the whole schema) changes or
removes one. `toon=` can't write a formula either — a header
re-declaring the stored formula round-trips, any other refuses.

**Footer aggregates** pin a summary function to a column:
`footer={'line_cost': 'sum'}` — functions
`sum mean median std min max count` (`std` is the SAMPLE std, like
spreadsheet STDEV; `count` counts non-empty cells). Every write recomputes
them; the
reply notes how many rows a footer skipped as empty/non-numeric. `draft/edit`
accepts `footer=` by itself to set or replace the spec (`footer={}`
clears it) — it still counts as the edit's one selector, so it can't ride
with `table=`/`cell=`/`find=`/`sub=`. The write reply shows the footer
line before → after — `before: sum(line_cost)=17.0` /
`after: mean(line_cost)=5.67; count(item)=3` — with the `hash:` and the
table grid; `dry_run=True` previews exactly that reply (never a "no
change") and writes nothing. Read the results on the `footer:`
line under the grid, next to `ids:`.

**`view='stats'`**: `get {"path": "draft/get", "id": "dc<id>", "view": "stats"}` reports
per-column `n` (numeric cells), `nonempty`, `empty`, mean, sample std and
range — computed on read, never stored.

## See also

- [[precis-draft-help]] — the draft kind, addressing, and the full verb/param quick reference.
- [[precis-figure-help]] — the standalone `figure` kind: an interactive SVG canvas, distinct from a draft's figure chunks.
