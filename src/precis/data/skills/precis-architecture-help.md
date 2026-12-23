---
id: precis-architecture-help
family: core
title: "How Memory and Factory share the host"
summary: "Find where a request is checked, stored, executed and reviewed."
answers:
  - "where is a memory stored?"
  - "what is the relationship between the host and a worker?"
  - "which component owns a Factory build?"
applies-to: "all"
tags: [design, orientation]
status: active
---

# How Memory and Factory share the host

## Where do records live?

The host serves records from the copied PostgreSQL layout. A handle
identifies an item. Tags classify it and links record relationships.
The handler applies the caller's access when reading or changing it.
See [[precis-memory-help]] and [[precis-relations]].

## How does a build reach a worker?

The operator starts a step chain on a selected source todo. Each step is
one job, and a finished step queues the next one. A machine
can claim a job when its assignment, local tools and resources allow it.
The worker owns the running attempt until it completes, yields or stops.

## Where is the evidence?

Read the source and child tasks, then the job's recent events and result.
Correlate the commit in the check with the one in the independent review.
See [[precis-todo-tree-help]], [[precis-job-help]] and
[[precis-factory-submit-help]].
