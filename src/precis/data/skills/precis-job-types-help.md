---
id: precis-job-types-help
family: work
title: "Choose installed job providers on one machine"
summary: "Distinguish named jobs, worker passes, scheduling and service suspension."
answers:
  - "which job types are installed?"
  - "how do I choose which worker runs a service?"
  - "which services can I select?"
applies-to: "all"
tags: [workflow]
status: active
kinds: [job]
---

# Choose installed job providers on one machine

## How do I inspect an assignment?

Ask the operator to inspect the installed plan in the service environment.
The local check validates registration and
reports the selected passes, job names, inclusions and suspensions without
opening the queue. An explicit empty list starts only the heartbeat.

## How are services selected?

Choose an installed job by name. Its provider selects `job_inproc`,
`job_ssh_node` or `job_coordinator` automatically. The maintenance names
are `wake_runner`, `sweeper` and `derive`. The `embedder` service
requires a configured local runtime.

A step chain on a todo uses `llm_code` for a step that writes files and
`llm_ro` for a step that only reads. `precis flow start` puts the first
row. Each finished step puts the next one. The host list sets an upper
bound. A live priority of zero can stop new starts. It cannot add an
unassigned service.

## How do I change an assignment?

Drain work on the old assignment before changing it. Keep the prior
virtual environment and configuration available for reversal. See
[[precis-job-observe-help]] and [[precis-factory-submit-help]].
