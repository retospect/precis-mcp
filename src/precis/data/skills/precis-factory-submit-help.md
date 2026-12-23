---
id: precis-factory-submit-help
family: work
title: "Request an isolated Factory build"
summary: "Use one source todo and read the decision that the step chain records on it."
answers:
  - "how do I submit a coding task to the factory?"
  - "why is my build waiting?"
  - "what does a LAND verdict mean?"
applies-to: "todo/get and todo/put on a selected work item"
tags: [workflow]
status: active
kinds: [todo]
scope: write
governs: [factory]
---

# Request an isolated Factory build

## How do I request a build?

Use one open todo that the operator has selected for the isolated build.
State the scope, numbered acceptance points and the repository revision.
For a gripe, wait for triage to move the original todo under the project.
The Gripes tree is excluded from builds and claims. Reuse the same handle
after triage and check that no build is already active.

```text
get {"path":"todo/get","id":"td123","view":"full"}
```

The operator starts the build with `precis flow start`. No tool call
starts one yet. A build is a chain of steps on the todo: plan, tests,
code and an independent review. Each step is one job, and a finished
step queues the next one.

## Why is my build waiting?

A step waits when no worker that takes its job type has a usable model.
A chain that needs a decision stops: the todo becomes blocked and its
last comment asks one question. Answer in a comment on the todo. The
operator then resumes the chain at the step that asked.

```text
create {"path":"todo/put","id":"td123","text":"Answer: only the changed files count."}
```

## How do I interpret the result?

Each attempt is an event on the todo with its step, model and commit.
The last comment carries the verdict. LAND names the exact commit and
its candidate reference. A model from another vendor than the writer
reviewed it after the tests and the lint passed. A LAND verdict ends the
isolated review. Changing the main branch or deploying the candidate
needs a separate decision.

See [[precis-todo-tree-help]] and [[precis-job-observe-help]].
