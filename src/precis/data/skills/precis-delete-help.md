---
id: precis-delete-help
family: core
title: "Retire or restore a record"
summary: "Review a record, retire it, name its successor or undo a retirement."
answers:
  - "how do I delete or restore a memory?"
  - "how do I replace an obsolete decision?"
applies-to: "all"
tags: [verbs]
status: active
scope: write
---

# Retire or restore a record

## How do I retire a record?

First inspect the actual record and its links. Keep a decision that others
still rely on. If a replacement exists, record its handle.

```text
get {"path":"memory/get","id":"me123","view":"links"}
destroy {"path":"memory/delete","id":"me123","replaced_by":"me456"}
```

Without a successor omit `replaced_by`. Use the original handle to
request restoration. Read the outcome and inspect the resulting record.

```text
destroy {"path":"memory/delete","id":"me123","restore":true}
```

## What if the work is still in progress?

Read [[precis-job-ops-help]] for cancellation. To complete a task,
record its outcome on the todo as described in [[precis-todo-help]].
For an outdated label, see [[precis-tag-help]].
