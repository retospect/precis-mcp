---
id: precis-job-ops-help
family: work
title: "Request a job cancellation"
summary: "Stop a queued or running job and check whether the worker has finished stopping it."
answers:
  - "how do I cancel a job?"
  - "what is the difference between cancel_requested and cancelled?"
applies-to: "all"
tags: [workflow]
status: active
kinds: [job]
scope: write
---

# Request a job cancellation

## How do I request cancellation?

Read the exact attempt and confirm that it is the one you intend to stop.
For Factory work, check the source todo first. A cancelled step ends its
chain: the todo becomes blocked and keeps the state to resume from.

```text
get {"path":"job/get","id":"jo123"}
create {"path":"job/tag","id":"jo123","add":["STATUS:cancel_requested"],"reason":"Superseded by a new source revision"}
```

## How do I confirm the stop?

A queued attempt can move directly to `cancelled`. A running attempt
can remain `cancel_requested` while the assigned worker accounts for
its process. Read the new status and latest events. Preserve the outcome
if work completed before the request arrived.

The job writer and worker own state transitions. Requesting cancellation
does not transfer ownership to the caller. See [[precis-job-observe-help]]
and [[precis-factory-submit-help]].
