---
id: precis-overview
family: core
title: "Memory and Factory with four tools"
summary: "Find the right kind, choose a tool, follow a todo and check a worker result."
answers:
  - "what tools and calls does precis have?"
  - "what verbs does precis support?"
  - "when do I use get vs search vs put?"
  - "where does my work live?"
  - "what's the difference between id and q?"
applies-to: "all"
tags: [orientation, verbs]
status: active
---

# Memory and Factory with four tools

## Which tool should I use?

Use `get` with a known record or guide, `search` with a question or filter,
`create` to write, edit, tag or link, and `destroy` to request deletion or
cancellation. Each call accepts a JSON object. For search, `t` picks a kind. For the other tools, `path` pairs the
kind and action. Give `id` for one item or `q` for search terms.

```text
get {"path":"memory/get","id":"me1","view":"summary"}
search {"t":"memory","q":"worker deployment","mode":"words","limit":5}
get {"path":"skill/get","id":"precis-memory-help"}
```

## Where does my work live?

| Kind | What to keep or inspect | Guide |
| --- | --- | --- |
| memory | Decisions, reusable facts and the reasons behind them | [[precis-memory-help]] |
| todo | Work, comments, dependencies and gripes tagged `gripe` | [[precis-todo-tree-help]], [[precis-gripe-help]] |
| seal | A witness to the reviewed revision of a memory | [[precis-memory-help]] |
| job | A queued or running attempt, its origin and result | [[precis-job-help]] |
| alert | A condition reported by a service | [[precis-alert-help]] |
| skill | Instructions and examples for the active installation | [[precis-startup-skills-help]] |
| schema | Information about stored fields visible to the caller | [[precis-get-help]] |
| handle | Spoken forms for a numeric identifier | [[precis-handle-help]] |
| profile | The current account, available through `profile/get` with `id=me` | [[precis-get-help]] |
| load | Model availability, quota headroom, local inference and host load | [[precis-load-help]] |

An installation can enable a subset. See [[precis-kinds-disabled-help]] for
a missing kind. Preserved historical records can belong to a retired service.

## How do I follow a build?

Start with the source todo. Read its children and the check and review
evidence for the same revision. A step chain on the todo owns the build.
See [[precis-factory-submit-help]] for requesting work and
[[precis-job-observe-help]] for following its result.

## How do I change a record?

Read the existing version first. Check [[precis-put-help]] or
[[precis-edit-help]] before writing. Use [[precis-tag-help]] for a classification
and [[precis-link-help]] for a relation. Check [[precis-delete-help]] before
retiring a record.
