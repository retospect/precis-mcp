---
id: precis-todo-tree-help
family: work
title: "Keep work and evidence under one source todo"
summary: "Create an ordinary child, find its siblings and follow Factory review evidence."
answers:
  - "how do I create a child under an existing todo?"
  - "how do I inspect the task tree?"
  - "where is the audit trail for a build?"
applies-to: "all"
tags: [workflow]
status: active
kinds: [todo]
---

# Keep work and evidence under one source todo

## Which item is the root?

The source records the requested outcome. Keep each attempt and review
traceable to it. Read the source, then search for its direct children.

```text
get {"path":"todo/get","id":"td123"}
search {"t":"todo","parent":"td123"}
```

## How do I add a child under an existing todo?

For ordinary tasks use `parent_id` for a new child. Use `id` to append
a note to the existing item. A link can point at supporting evidence
without adding another parent.

```text
create {"path":"todo/put","parent_id":"td123","text":"Verify the clean installation"}
create {"path":"todo/put","id":"td123","text":"Recorded the installation result."}
```

## What if Factory owns the plan?

Direct placement under a managed plan is refused. Leave the plan markers
and execution fields to its writer. Keep observations on the source
and refer to a separate supporting record using [[precis-link-help]].
See [[precis-factory-submit-help]] for the intake process.

## How do I check that the work is finished?

Read the source, each open child and the outcome of the relevant run.
Check the revision named by the tests and the independent review.
A reviewed candidate can be ready for a decision while the installed
version stays unchanged. See [[precis-job-help]] and [[precis-todo-help]].
