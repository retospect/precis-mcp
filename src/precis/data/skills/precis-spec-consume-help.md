---
id: precis-spec-consume-help
family: work
title: precis — reading a spec and how its consumers use it
summary: how to read a specification in graph memory (toc, fisheye, plan tree) and how the slicer, the ready agent and a builder each consume it; the format, writer procedure, prune pass and retirement stay in precis-spec-help
answers:
  - how do I read a spec, and how do the slicer, ready agent and builder each consume it?
  - how do I list every spec root in the graph?
  - what does the ready agent check before it offers a leaf to the factory?
applies-to: memory/get, search {"t": "memory", "tags": ["spec:*"], "view": "toc"}, todo/get, todo/tag, todo/put
tags: [workflow]
kinds: [memory, todo]
status: active
---

# precis-spec-consume-help — reading a spec, and who consumes it

The spec-in-memory format (node shapes, size rules, transfer, prune,
retirement) is [[precis-spec-help]]; this file is how a spec is read and
how each consumer uses it.

## How do I read a spec?

1. `get {"path": "memory/get", "id": "<spec root>", "view": "toc"}` — the generated
   outline: the whole subtree as an indented tree with keywords,
   ordered by `meta.order` then handle-mention position in the body
   (`"depth": 2` collapses below a level with counts).
   `search {"t": "memory", "tags": ["spec:*"], "view": "toc"}` lists every
   spec root across the graph (gr631890).
2. `get {"path": "memory/get", "id": "<spec root>", "extent": "fisheye"}` for the root
   body, then `get` each section in the TOC's order. Use `fisheye+1hop`
   when you need a section's evidence and rulings ring; the extent
   ladder is [[precis-fisheye-help]].
3. For execution state, cross to the plan: `get {"path": "todo/get", "id": "<plan root>", "view": "tree"}` shows the slices, their STATUS, leases and
   `blocked-by` sequence.

## How do the slicer, the ready agent and a builder each consume a spec?

- **Slicer** — reads the spec root plus its sections, then cuts slice
  todos under the plan root: one slice per section or feature, each
  serving its feature node and pointing at the section's normative
  acceptance contract, sequenced with `blocked-by` edges
  (`precis-spec-help~6`). A slice whose diff adds a migration
  (`src/<pkg>/migrations/NNNN_*.sql`) also gets the squawk rules verbatim
  in its body — `IF NOT EXISTS` on CREATE/ADD, `bigint` never
  `smallint`, seeds `ON CONFLICT DO NOTHING`, the `uvx squawk` and
  `scripts/test` schema-design/docstring-lint acceptance lines — full
  text at `precis-gripe-loop-help` "Migration DDL in a brief" (gr570072).
- **Ready agent** — judges build-readiness against the section contract:
  a concrete trigger, expected result and acceptance evidence. Missing
  fixtures or thresholds must already be named decisions on the plan; if
  they are hidden assumptions, the spec is not ready and the ready agent
  says so instead of smoothing them over. Its verdict write also offers
  the plan's leaves to the factory: each leaf todo it judges buildable —
  code class, the body naming the scoped files and the test that proves
  the slice, and no open question on it — gets `factory:build` in the
  same write (`create {"path": "todo/tag", "id": "<leaf>", "add": ["factory:build"]}`), the
  tag `workers/todo_dispatch.py` picks up. A leaf it does not pass gets
  a one-line comment naming what is missing instead
  (`create {"path": "todo/put", "id": "<leaf>", "text": "not offered: <why>"}`). The plan
  root and its asks are never tagged, and neither is a leaf whose files
  touch a lane deny path or a `governs: factory` skill — the
  dispatcher's fenced-path refusal would spend an ask on it anyway.
- **Builder** — reads its slice todo, follows it to the section node for
  the acceptance contract, and works from a self-contained brief (a
  named-revision snapshot) when the graph is unreachable. It records
  status, lease and `landed:` sha on the todo. It never edits spec prose
  to say "done" — retirement (`precis-spec-help~10`) is a separate step.

## See also

- [[precis-spec-help]] — the spec-in-memory format
- [[precis-fisheye-help]] — the extent ladder for reading
- [[precis-todo-tree-help]] — plan roots, slices, blocked-by, leases
- [[precis-work-help]] — claiming slices, the work view
