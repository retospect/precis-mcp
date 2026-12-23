---
id: precis-tag-help
family: core
title: "Add and remove tags in one change"
summary: "Change labels together and inspect the outcome of a workflow transition."
answers:
  - "how do I add remove tags on refs?"
  - "can I change a todo status?"
  - "how do I remove a tag?"
applies-to: "all"
tags: [verbs]
status: active
scope: write
---

# Add and remove tags in one change

## How do I add tags?

Use the `create` tool. A tag call can name the labels to add and remove
together. Leave out the list you do not need.

```text
create {"path":"memory/tag","id":"me123","add":["topic:worker"],"remove":["topic:queue"]}
```

## Can I update a workflow status?

Read the current record first. Check the rules for the specific change.
Changing a task status can affect a claim or require a comment with the
outcome. Use [[precis-todo-help]] or [[precis-gripe-help]] for closing work.
See [[precis-job-ops-help]] for cancellation. For priorities and space names,
see [[precis-tags]].
