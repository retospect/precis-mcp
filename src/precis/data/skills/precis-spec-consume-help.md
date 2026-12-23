---
id: precis-spec-consume-help
family: work
title: precis — reading a spec and how its consumers use it
summary: how to read a specification in graph memory (index, fisheye, plan tree) and how the slicer, the ready agent and a builder each consume it; the format, writer procedure, prune pass and retirement stay in precis-spec-help
answers:
  - how do I read a spec, and how do the slicer, ready agent and builder each consume it?
  - how do I list every spec root in the graph?
  - what does the ready agent check before it offers a leaf to the factory?
applies-to: memory/get, search {"t": "memory", "tags": ["spec:*"], "view": "index"}, todo/get, todo/tag, todo/put
tags: [workflow]
kinds: [memory, todo]
status: active
---

# precis-spec-consume-help — reading a spec, and who consumes it

The spec-in-memory format (node shapes, size rules, transfer, prune,
retirement) is [[precis-spec-help]]; this file is how a spec is read and
how each consumer uses it.

## How do I read a spec?

1. Search for spec roots with `search {"t": "memory", "tags": ["spec:*"], "view": "index"}`.
2. Read the root with `get {"path": "memory/get", "id": "<spec root>", "view": "fisheye", "depth": 2}`.
   Inspect `view='links'` for its sections, then read the selected section handles in full.
   Use `search {"t": "memory", "under": "<spec root>", "view": "index", "limit": 100}`
   and follow pagination to list the subtree. See [[precis-fisheye-help]].
3. Read the plan todo named in the root body with `get {"path": "todo/get", "id": "<plan root>", "view": "tree"}`
   for slices, STATUS, leases and `blocked-by` sequence.

## How do the slicer, the ready agent and a builder each consume a spec?

- **Slicer** — reads the spec root plus its sections, then cuts slice
  todos under the plan root: one slice per section or feature, each
  naming its feature node in the body and pointing at the section's normative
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
- [[precis-fisheye-help]] — neighbourhood views for reading
- [[precis-todo-tree-help]] — plan roots, slices, blocked-by, leases
- [[precis-todo-tree-help]] — following work under one root task
- [[precis-todo-help]] — decisions that need a person's answer
