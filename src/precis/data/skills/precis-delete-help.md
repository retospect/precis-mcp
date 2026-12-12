---
id: precis-delete-help
family: core
title: precis — soft-delete a ref or remove a region of a file
summary: the destroy tool, path <kind>/delete — soft-delete numeric refs, remove file regions via selectors
answers:
  - how do I soft-delete a memory or todo I no longer want?
  - how do I remove one section from a markdown or tex file without rewriting the whole thing?
  - how do I delete a Python function or class?
  - can I undo a delete if I removed the wrong thing?
  - why can't I delete a paper or a cached tool answer?
applies-to: the destroy tool, path <kind>/delete (every kind that supports it)
status: active
tags: [verbs]
scope: write
---

# precis-delete-help — remove a ref or a selector region

Project prose lives in the memory mesh: find the project hub with `search {"t": "memory", "tags": ["project:<slug>"]}`, then read its navigation links. Write linked memories or the bound draft; file kinds are import/export only. `meta.workspace` is the export home. Compile/export a draft only when requested. See [[precis-memory-help]] and [[precis-draft-help]].

`<kind>/delete`, sent through `destroy`, removes content two ways. Numeric-ref kinds soft-delete:
the row hides from list/search but is recoverable. File selectors
remove the addressed region. Markdown, plaintext and tex also allow
whole-file removal with explicit confirmation (see below).

## Soft-delete a memory, todo, or other numeric ref
## Remove a note I no longer want
## How do I drop a todo from the list?

```python
destroy {"path": "memory/delete", "id": 42}
destroy {"path": "todo/delete", "id": 122}
destroy {"path": "gripe/delete", "id": 9}
destroy {"path": "anki/delete", "id": 204}
destroy {"path": "citation/delete", "id": 18}
```

The examples above are the common cases, not the full set —
soft-delete is what `<kind>/delete` does for **every** store-backed numeric
kind (finding, quest, alert, job, taxon, concept, ...). Design kinds
delete through their own doors — a draft/plan heading retires with
`mode='cascade'` or `'promote'`; pcb/make/cad/structure delete the
design — and a kind with no delete door refuses: `Unsupported`, or
`NotFound` when it has no `delete` action at all (`<kind>/?` lists its actions).

Soft-delete only. The ref disappears from list views and search;
the row is retained for audit. Finding retirement also cleans up links and checks live memory
prose mentions. Findings accept
`dry_run=`, `superseded_by=` and `"force": true` options. For example,
`destroy {"path": "finding/delete", "id": "fi42", "dry_run": true, "superseded_by": "fi77"}`
previews retirement without writing; repeat without `dry_run` to retire and
record the successor redirect. This retires a duplicate finding; claim-hub
merging still uses the Taproot merge door. A claim hub past `candidate`
(reviewed, signed, published) refuses here and retires only with
`"retire_published": true` and a `reason=`, which keeps its publish
record: see `precis-taproot-hub-edit-help` "Retire a hub past candidate".

An anki card takes `superseded_by='ak<N>'` too, recorded as the successor
when a duplicate card is folded away.

On kinds declaring it, pass `reason=` to say why — it lands as an
`agent/deleted` row on the ref's `ref_events` log, the audit line a
mass cleanup otherwise lacks (`draft/delete` accepts it too: the same
row on a whole-draft delete, the chunk's `retired` event for one chunk;
`pcb/delete` likewise on the design delete):

```python
destroy {"path": "finding/delete", "id": "fi42", "reason": "claim replaced by fi77", "superseded_by": "fi77"}
```

## Check dependants before you delete

Read a memory's full text and incoming and outgoing links before retiring it.
Preserve still-true claims and repair references that should point elsewhere.

```python
get {"path": "memory/get", "id": "me42", "view": "full"}
get {"path": "memory/get", "id": "me42", "view": "links"}
destroy {"path": "memory/delete", "id": "me42", "replaced_by": "me77"}
```

`replaced_by` names a live memory successor. Reads of the old handle follow
that successor. Without a successor, a retired handle answers `Gone`.
Retirement preserves tags and edges; review them explicitly when replacing
a record. Restore the original with:

```python
destroy {"path": "memory/delete", "id": "me42", "restore": true}
```

## Correct a stale comment on a gripe or todo

```python
create {"path": "gripe/put", "id": "gr42", "text": "correction: the slug test was wrong; it fails on any slug"}
create {"path": "todo/put", "id": "td122", "text": "correction: step 2 is already done"}
```

Comments on a gripe or todo are part of its record: the workflow reads them
(reports, verdicts, briefs, answers), so a comment there is not deleted or
hidden, yours included. `gripe/delete` or `todo/delete` naming a comment is
refused with "comments on a gripe are part of its record; add a comment that
corrects it" (and `comment=<number>` the same way). Add a new comment that
says what was wrong.

## Delete a chunk or section from a markdown / tex file
## Remove one part of a file without rewriting the whole thing
## How do I drop section X from this file?

```python
destroy {"path": "markdown/delete", "id": "notes/foo.md~intro"}  # named chunk
destroy {"path": "markdown/delete", "id": "notes/foo.md~3..5"}  # chunk range
destroy {"path": "tex/delete", "id": "chapters/intro.tex~background"}  # tex section
```

The file is rewritten without the addressed region. The selector
grammar is the same one `get` uses — see `precis-files-help`.

## Delete a line range from a plaintext or log file
## Cut lines 40–60 of this file

```python
destroy {"path": "plaintext/delete", "id": "captures/log~L40-60"}
destroy {"path": "plaintext/delete", "id": "captures/log~L12"}
```

`~L<n>` is a single line; `~L<n>-<m>` is an inclusive range.

## Delete a Python symbol
## Remove a function or class from a module

```python
destroy {"path": "python/delete", "id": "r::pkg.module.deprecated_func"}
destroy {"path": "python/delete", "id": "r::pkg.module.OldClass"}
```

The symbol's source span is removed; the rest of the module stays.
`r::` is the repo prefix — see `precis-python-help`. Line-range
deletes (`~L<a>-<b>`) accept `base_sha=` — the `sha=` of the read's
`range:` line. The delete refuses if the lines changed, but a run that
merely *moved* still lands: the guard accepts a relocated exact-hash
run, same as `edit`.

## Clear an entire file
## I want to empty this file, not delete a region

```python
create {"path": "markdown/edit", "id": "notes/foo.md", "mode": "find-replace", "find": "# Title\n\nBody.\n", "text": ""}
```

Read `get {"path": "markdown/get", "id": "notes/foo.md/raw"}` and pass the complete
source, including any final newline, as `find=`. The example assumes the
file contains exactly the source shown. Skip the edit if it is already empty.

To remove a markdown, plaintext or tex file and retire its ref:

```python
destroy {"path": "markdown/delete", "id": "<slug>", "confirm": "delete-file-<slug>"}
```

Add `dry_run=True` to preview without changing disk or the ref;
`reason='...'` records why on the retired ref's `deleted` event — a
file that was never ingested has no ref to record it on, and the ack
says so. Without confirmation, a whole-file delete refuses. The
empty-body edit above keeps the file.

## Delete a single matched span (one citation, one line)
## Cut one occurrence of a string from a file

For the supported `<kind>/delete` selectors, see [[precis-edit-help]].
For a span in a `markdown`, `plaintext`, `tex`, or `python` file, use
`create {"path": "markdown/edit", "id": "<file>", "mode": "find-replace", "find": "<span>", "text": ""}`
(`plaintext/edit`, `tex/edit` and `python/edit` likewise).
See [[precis-edit-help]] for the modes each kind accepts.

Gripe bodies and comments are append-only. To correct the record, append a
comment with `create {"path": "gripe/put", "id": "<N>", "text": "Correction: …"}`.

## Why can't I delete a paper or a cached tool answer?

`destroy {"path": "paper/delete", "id": "<slug>"}` with no `comment` refuses as `BadInput` —
the paper itself is never deleted, but two doors exist. Retire a
phantom stub with
`create {"path": "paper/edit", "id": "<slug>", "retire": true, "args_reason": "<why>"}`,
and hide one of its notes with
`destroy {"path": "paper/delete", "id": "<slug>", "comment": 7}` (see
[[precis-paper-help]]). Patents have no `delete` action, and
neither do the cache-backed kinds (`calc`, `math`, `web`,
`youtube`, `websearch`, `perplexity-reasoning`, `perplexity-research`):
the call is refused as `NotFound`.
Cache entries expire on TTL; to re-fetch one now, pass
`"refresh": true` on the `get` ([[precis-cache]]).

## Undo a delete
## I deleted the wrong thing — can I get it back?

For memory, pass `restore=true` to `memory/delete`. For other numeric
refs, use their documented restoration door or ask the owner to restore
the record in the browser. Selector deletes rewrite the file; recover
from version control or your editor’s undo.

## See also

- [[precis-edit-help]] — span-delete, find-replace, whole-file clear.
- [[precis-files-help]] — selector grammar for file kinds.
- [[precis-overview]] — tools, paths and kinds.
- [[precis-memory-help]] — what a soft-deleted memory looks like.
- [[precis-todo-help]] — closing vs deleting a todo.
