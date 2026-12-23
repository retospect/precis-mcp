---
id: precis-put-help
family: core
title: "Create a record or add a comment"
summary: "Write a decision, start a todo, report a gripe or append evidence."
answers:
  - "how do I save a note?"
  - "how do I add a comment rather than a new todo?"
  - "how do I create a child task?"
applies-to: "all"
tags: [verbs]
status: active
scope: write
---

# Create a record or add a comment

## How do I write a new record?

Choose the kind first. Put the point of the record on its first line.
Record a source or a reason on the following lines. Save the handle returned
by the write and use it to check the result.

```text
create {"path":"memory/put","text":"Build checks use a disposable database\nThis keeps the installed service running."}
create {"path":"todo/put","text":"Check the release on Linux and macOS"}
create {"path":"todo/put","tags":["gripe"],"text":"The service list contains a removed provider\nReproduces after a restart."}
```

## How do I choose a comment or a child?

Use `id` to append a comment to an existing todo, including a gripe. Use
`parent_id` for a new child with its own progress and outcome.

```text
create {"path":"todo/put","id":"td123","text":"The Linux checks passed."}
create {"path":"todo/put","parent_id":"td123","text":"Verify the macOS assignment"}
```

For a new gripe, omit `parent_id` so triage receives it. When writing a
new todo or memory you can add one `link` with `rel` or several `links`.
The whole write fails if a target is missing or unreadable.

```text
create {"path":"todo/put","tags":["gripe"],"text":"The guides give different release dates.","links":[{"target":"me123","rel":"related-to"},{"target":"me456","rel":"related-to"}]}
```

Use [[precis-edit-help]] for changing an existing body.
See [[precis-memory-help]], [[precis-todo-tree-help]] and
[[precis-gripe-help]] for the checks each kind applies.
