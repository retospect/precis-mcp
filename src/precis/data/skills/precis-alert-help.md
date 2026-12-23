---
id: precis-alert-help
family: work
title: "Inspect and acknowledge worker alerts"
summary: "Read open conditions, check prior occurrences and silence a known condition temporarily."
answers:
  - "what alerts are open?"
  - "how do I acknowledge an alert?"
  - "which worker raised an alert?"
applies-to: "all"
tags: [troubleshooting]
status: active
kinds: [alert]
---

# Inspect and acknowledge worker alerts

## How do I find open alerts?

```text
get {"path":"alert/get","id":"/open"}
get {"path":"alert/get","id":"al123","view":"meta"}
```

The open list excludes acknowledged alerts. Check the source, fingerprint,
severity, rule and subject before acting. Read a source and fingerprint
together as the id to see visible occurrences. Workers raise alerts.
Their title and detail describe the condition at the time of detection.

## How do I interpret old alerts?

The original producer may have moved. `hosts_alive` means a heartbeat
went missing. `embed-lane-stalled` refers to a previous embedding queue.
`proxy-missing` refers to a configured model absent from a served list.
`claude-oauth` indicates a host credential problem. Route it to the
service owner without including private values in a ticket.

| Source or fingerprint | What to check |
| --- | --- |
| `scheduler`, `unschedulable`, `off-lane-pin` | Compare the required tools and target with the available workers. |
| `jobstarve`, `control` | Check whether a queue of coordinating jobs has gone without service. |
| `admit`, `oversize`, `quota` | Compare the request with its resource and budget limits. |
| `infra`, `watchdog`, `nursery` | Check the original producer and time of the host observation. |
| `lane_health`, `slice-host-fault` | A historical build host reported a fault. Verify its current assignment. |
| `llm_reconcile` | Compare the configured model with the available service. |
| `secret_check`, `quota_check`, `auth` | Ask the service owner to check the affected configuration. |

## How do I acknowledge an alert? {write}

Acknowledge an open alert for a bounded duration. Use minutes, hours or
days, from one minute through 90 days. Remove the acknowledgement early
when work resumes.

```text
create {"path":"alert/tag","id":"al123","add":["ack:6h"]}
create {"path":"alert/tag","id":"al123","remove":["ack"]}
```

Acknowledgement leaves `alert-state:open` in place.

## Why did a resolved alert come back? {write}

Resolving an alert records the resolution. It does not fix the cause.
If the next check still finds the problem, the detector opens a new
alert with a new ID. The original stays resolved. Check that the cause
is gone before applying `alert-state:resolved`. Use a timed acknowledgement
while you investigate. See [[precis-status-help]] and [[precis-job-observe-help]].
