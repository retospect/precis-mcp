---
id: precis-toon
family: core
title: precis — TOON tabular output format
summary: tabular output format — header in braces, tab-separated rows, used across search and TOC views
answers:
  - what does a TOON-formatted tool response look like?
  - how do I parse a TOON table programmatically?
  - when does a TOON cell get quoted?
applies-to: tabular responses from search, view="toc" reads, and list views
tags: [addressing, verbs]
status: active
---

# precis-toon — Token-Oriented Object Notation

Tabular `precis` responses (search hits, TOCs, list views) come back
as TOON: a header line wrapped in `{…}` followed by tab-separated
data rows. Column keys appear once, in the header.

## Read the shape of a TOON table
## What does TOON output look like?
## How is a tabular precis response structured?

```text
{handle	chunk_keywords}
pc14	z-scheme, heterojunction, photocatalysis
pc38	cocatalyst, oxygen evolution, water splitting
pc207	noxrr, copper, faradaic efficiency
```

- First non-blank line is the header: column names wrapped in literal
  `{` and `}`, tab-separated. The braces are markers so the table is
  locatable inside a larger response (preamble + table + `Next:`
  trailer). They are not part of the column names.
- Each later line is a row: tab-separated cells in header order.
- No trailing newline; tolerate one anyway.

## Search hit shape

```text
{handle	chunk_keywords}
pc22	mof, linker design, photocatalytic
pc14	z-scheme, heterojunction, photocatalysis
```

One row per hit. The `handle` column now carries the universal handle
(`pc<chunk_id>`, e.g. `pc14`) — paste it straight into `get {"path": "paper/get", "id": "<handle>"}`
(the `pc` prefix names the kind, `paper`, in the path). Order is the relevance signal.

## TOC shape

```text
# wang2020state TOC — 187 chunks, 9 clusters

{handle	keywords}
wang2020state~0..14	introduction, photocatalysis, motivation
wang2020state~15..38	z-scheme, heterojunction, band alignment
wang2020state~39..62	cocatalyst, oxygen evolution
…
```

One row per cluster. The TOC `handle` column is a **cluster range**
rendered in the legacy `slug~A..B` selector form — a TOC-specific
shorthand for a span of chunks, not a universal chunk handle (those
are the `pc<chunk_id>` handles search hits carry, above). Pass the
range to `get` to read the span, or to `get {"path": "paper/get", "id": "<range>", "view": "toc"}` to drill
further.

## Recovering an oversized table

A response returns whole up to the 24 kB transport cap. Over it you get
the leading rows that fit and a `next:` line naming a targeted TOC,
section, or more-specific search call. Use that call to retrieve only
the rows you need; there is no `more()` continuation.

## Cell-escape rules — tabs and line breaks never reach a cell

One line is one row and one tab is one column boundary, always. A tab
or line break in the source text is written as a visible escape:

| In the source | In the cell |
|---|---|
| tab | `\t` |
| newline, carriage return | `\n`, `\r` |
| vertical tab, form feed | `\v`, `\f` |
| U+001C to U+001E, NEL U+0085, U+2028, U+2029 | `\u001c` … `\u2029` |

So `\n` in a cell means the source had a line break there, or held the
two characters `\n` already: a backslash is never doubled, and a call
recipe or LaTeX command reads exactly as stored.

Cells are not quoted. Bare `"` characters pass through verbatim — a
cell like `He said "hi"` is a single unquoted cell. The exception is
the draft-table grid ([[precis-table-help]]), which still wraps a cell
holding a tab, newline or carriage return in `"…"` (inner `"` doubled)
and keeps the raw character.

Empty cells render as the empty string. `None` → empty;
`True`/`False` → `true`/`false`.

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-search-help]] — search response shape
- [[precis-toc-help]] — TOC machinery + drill-in
- [[precis-table-help]] — draft tables' id-addressed TOON variant (`{#}` row ids, `<id>:<name>` header cells) and its patch/replace write path
