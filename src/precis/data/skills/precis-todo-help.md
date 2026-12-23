---
id: precis-todo-help
family: work
title: "Track work and record an outcome"
summary: "Open a task, add a progress note and record completion or a blocker."
answers:
  - "how do I create a todo or task?"
  - "how do I add an update to a todo?"
  - "how do I mark a todo done?"
  - "how can I see open tasks?"
applies-to: "todo/get, todo/put, todo/tag and search"
tags: [workflow]
status: active
kinds: [todo]
---

# Track work and record an outcome

## How do I open a task?

Start with a short, concrete outcome. Add the scope and how the next person
can verify it. Use one root for the whole request.

```text
create {"path":"todo/put","text":"Measure the worker release\nVerify each installation from a clean environment."}
search {"t":"todo","tags":["STATUS:open"]}
```

## How do I add a progress note?

Read the source before writing. Supplying the existing `id` appends a
comment. A separate item of work can be an ordinary child, as described
in [[precis-todo-tree-help]].

```text
get {"id":"td123"}
create {"path":"todo/put","id":"td123","text":"Clean installation passed on both platforms."}
```

The default view shows the latest five comments. For older comments,
pass the earliest visible comment handle as `before`. Use `root` to search
the discussion for a phrase. To find open leaves, use `doable`. That
filter excludes issues awaiting triage and todos with open blockers.

```text
get {"id":"td123","before":"zdn456","limit":20,"mark":null}
search {"t":"todo","root":"td123","q":"installation"}
search {"t":"todo","doable":true}
```

## How do I report a blocker or completion?

Use a comment to explain what happened. Check the current `STATUS` before
changing it. The task can be `open`, `doing`, `paused`, `blocked` or `held`.
A held task can need a release by the person who placed the hold.
When the outcome is verified, record it on the task.

```text
create {"path":"todo/put","id":"td123","text":"Verified the result on a fresh install.","tags":["STATUS:done"]}
```

Both `done` and `won't-do` release claims. A historical
`auto-timeout` can hide a task from the open list while its claim
remains. Check the record before starting another attempt.

For issues see [[precis-gripe-help]]. For provider-managed work,
see [[precis-factory-submit-help]].
