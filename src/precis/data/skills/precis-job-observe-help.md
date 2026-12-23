---
id: precis-job-observe-help
family: work
title: "Diagnose a queued or running job"
summary: "Check the current state, recent events, service assignment and available resources."
answers:
  - "why is a job still queued?"
  - "what happened to a running job after a restart?"
  - "how can I tell whether work failed?"
applies-to: "all"
tags: [troubleshooting]
status: active
kinds: [job]
---

# Diagnose a queued or running job

## Why has a job not started?

Check the job type and executor on the card. Ask the operator to compare
the worker's selected services, heartbeat, host tools, suspension and
priority with the job's requirements. A matching worker still needs
sufficient available resources. Check [[precis-alert-help]] for open
conditions and [[precis-job-types-help]] for assignment names.

Check build and database health with `get {"path": "skill/get", "id": "precis-status"}`.

## What do the states mean?

| States | What to check |
| --- | --- |
| `queued`, `submitted`, `running` | Read the attempt, current owner and latest event |
| `yielded`, `parked`, `waiting_time` | Check the next wake and saved progress |
| `waiting_children`, `waiting_ask_user`, `waiting_manual_kick` | Read the blocking child or outstanding question |
| `cancel_requested`, `cancelled` | Check whether stopping has completed |
| `failed`, `timed-out`, `succeeded` | Read the final evidence and any subsequent attempt |

## How do I check an outcome?

Read the result on the job and compare it with the original todo and
revision. A quiet interval alone cannot tell you whether the process
finished. Follow [[precis-job-help]] and [[precis-status-help]].
