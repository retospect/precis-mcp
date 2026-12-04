---
id: precis-table-help
family: core
title: precis — spreadsheet tables in drafts (TOON view, patch, structure ops)
summary: Excel, xlsx, CSV, sheet, grid, formula, calculated column, total, sum a column, bill of materials, budget — create, read and edit a draft's chunk_kind='table' chunk as an id-addressed TOON grid — view='toon', patch=, toon=, base=, structure ops
answers:
  - how do I edit an Excel file, add a column and a formula?
  - can I import or export xlsx or CSV files?
  - how do I create a budget sheet with rows, columns and totals?
  - how do I make a bill of materials table with formulas and sum a column?
  - how do I read a draft table as TOON with row/column ids?
  - how do I patch cells in a table without resending the whole grid?
  - how do I add, drop, move or rename table rows and columns?
  - how do I avoid clobbering a concurrent table edit (base=)?
applies-to: draft/put, draft/get, draft/edit on a chunk_kind='table' chunk
tags: [drafting, verbs, addressing]
status: active
---

# precis-table-help — tables as id-addressed grids

A `chunk_kind='table'` draft chunk holds `meta.table` =
`{header, rows, columns, rowmeta}` — every row and column carries a
stable 4-char id (never reused after delete). The toon view is the
read/edit surface for agents; ids come from meta, never the stored text.

Excel/xlsx and CSV file import and export are not supported. Tables live
inside drafts; there is no standalone `table`, `sheet` or `spreadsheet` kind.

## First table in three calls

On connectors, pass draft-specific fields as flat arguments of the call. This
includes table creation, read filters and edit options throughout this skill.

Create the owning project todo, create its draft, then add the table:

```python
create {"path": "todo/put", "title": "Budget"}  # save the returned todo id
create {"path": "draft/put", "id": "budget", "title": "Budget", "project": "<todo_id>"}
create {"path": "draft/put", "id": "budget", "chunk_kind": "table", "columns": [{"name": "item", "key": true}, {"name": "qty"}, {"name": "unit_price"}, {"name": "cost", "formula": "qty*unit_price"}], "rows": [["Bolts", 4, 0.5], ["Brackets", 2, 3]], "footer": {"cost": "sum"}}  # save the returned dc<id> chunk handle
```

Set `todo_id` to the numeric id returned by the first call. Reuse an
existing project or draft to skip its creation call. With an existing
draft, add the table in one call using its slug. Subsequent table reads
and edits address the returned `dc<id>`.

`columns[].key=true` declares the key column: its values identify rows for
patch/upsert when no row id matches. Choose unique, non-empty values.
Formula columns calculate per row from column names; rows above omit their
calculated cells. A column total uses `footer={'cost': 'sum'}`, not
`formula='sum(cost)'`. Footer functions: `sum mean median std min max count`.
Read aggregates under the grid; `view='stats'` reports column statistics.
For the full formula grammar, error markers and footer rules see
[[precis-draft-rich-content-help]] §Formulas, footer aggregates & stats.

## view='toon' — the agent-facing grid

```python
get {"path": "draft/get", "id": "dc<id>", "view": "toon"}
# filters:
get {"path": "draft/get", "id": "dc<id>", "view": "toon", "cols": ["qty", "k5f9..m3qa"], "rows": ["r2k7", "h8n3..x9aa"], "where": "stock < 1000"}
```

```text
{#	k5f9:vendor	m3qa:part	x7d2:qty	t6ne:line_cost =unit_price*qty}
r2k7	jlcpcb	C19077769	100	1.23
h8n3	jlcpcb	C25804	50	0.04
hash: 3e287c51a935
```

- `#` = the row-id column. Header cells are `<id>:<name>` plus optional
  ` [unit]` and ` =formula` suffixes (in that order).
- `cols=`/`rows=` take ids, column names, or `a..b` ranges in current
  order. `where=` is a Python-flavoured predicate over column names —
  comparisons, `and`/`or`/`not`, `in`; a non-comparable row just fails.
- `hash:` on the last line is the content hash — feed it back as
  `base=` to guard a `patch=`/`toon=`/structure write.
- `view='table'` renders the same selection as GFM (humans/export) and
  is the paged read for a table too big for one result: it takes
  `"offset": "<N>", "limit": "<M>"` over the selected rows, and a
  truncated page ends in a `next:` line carrying the continuation call.
  `cols=`/`where=` still apply; page through without changing them.

## patch= — subset edit by ids

```python
create {"path": "draft/edit", "id": "dc<id>", "patch": "{#\tvendor\tqty}\nr2k7\tjlcpcb\t120\n", "base": "3e287c51a935", "dry_run": true}  # dry_run previews
```

- Columns resolve by `id:name`, bare id, or bare name — unknown →
  refused listing valid ones. Declared unit/formula must match
  the stored spec; calculated (`formula`) columns are refused —
  they re-derive.
- Rows match by row id, else by the declared `key` column's value.
  **'' = unchanged**, **`null` = clear**, other values are type-inferred
  (a `type='text'` column stays verbatim).
- `mode='update'` (default) refuses the whole patch on any unmatched
  row; `mode='upsert'` appends them (needs a `key` column — the `#`
  cell supplies its value).
- Reply: changed-cell count, the changed/appended rows in toon form, new
  `hash:`.

## toon= — full replace

`create {"path": "draft/edit", "id": "dc<id>", "toon": "<toon>"}` replaces
the whole grid. Ids in the header and `#` cells are kept (a
`view='toon'` → `toon=` round-trip is
identity); an empty `#` mints. Omitted calculated columns
persist. Dropped ids retire — they never reappear.

## Structure ops — by stable id

`add_column={'name':'note','type':'text'}` · `drop_column=<id|name>` ·
`rename_column={'from':<ref>,'to':'memo'}` · `move_column=<ref>` ·
`move_row=<id>` · `rows=[[…]]` (cell lists in column order) ·
`drop_rows=[<id>, 'a..b']` · `sort='qty desc'`. (`add_column` also takes
a `'formula'` key — that is how a formula column is added to an
existing table; a `'from'` pull spec refuses — pulled columns aren't
shipped yet. `drop_column` takes the column's footer aggregate with
it.)

`at=` positions inserts/moves: `'end'` (default) | `'start'` |
`{'after': '<id>'}` | `{'before': '<id>'}` — a column anchor may
also be the column's name; a row anchor stays row-id-only. One op per
edit — passing two selectors refuses. Each reply carries the new grid
(filtered to the touched part past 200 rows) and the new `hash:`.

## base= — don't clobber a concurrent write

Pass the default read's `table-hash:` or the `view='toon'` read's `hash:` as
`base=<hash>`. The default read's `sha:` is the chunk-text hash for
`base_sha=`. A legacy stored grid with columns but no row IDs still shows
`hash:` in `view='toon'` and `view='table'` for whole-grid replacement, but
both structured views omit the stored rows. Read the row data from the plain
read before building the replacement. Patching requires stored row IDs. Use
the plain read for a recovered LaTeX table without a stored grid. Setting `caption=` replaces the caption and converts
recovered LaTeX to Markdown, dropping layout such as multicolumn spans.
The default read's record header identifies the parent draft, and the
`dc` line identifies the selected table.

If the table changed since the base and the
change overlaps this edit's touched cells, the write refuses — re-read
(`view='toon'`) and redo. A bounded `meta.table.recent` journal makes
the overlap check work; a base older than the journal refuses
conservatively.

## See also

- [[precis-draft-rich-content-help]] — creation, formula grammar, footer aggregates, stats, table= whole-grid replace, cell=, find=/sub=, LaTeX-sourced tables.
- [[precis-toon]] — the toon wire format itself.
- [[precis-draft-help]] — the draft kind and verb surface.
