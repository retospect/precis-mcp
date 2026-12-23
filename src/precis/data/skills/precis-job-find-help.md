---
id: precis-job-find-help
family: work
title: "Find a job by status, type or time"
summary: "Search the copied queue, page through visible runs and locate failed attempts."
answers:
  - "how do I list running or queued jobs?"
  - "how do I find failed jobs since yesterday?"
applies-to: "all"
tags: [workflow]
status: active
kinds: [job]
---

# Find a job by status, type or time

## How can I filter the queue?

Use a comma-separated status list, or `*` for any status.
A time bound accepts an ISO timestamp or a span such as `30m`, `6h`
or `7d`. A job type must match its registered name.

```text
search {"t":"job","status":"failed","since":"24h"}
search {"t":"job","job_type":"llm_code","status":"queued,running"}
search {"t":"job","status":"*","id_max":900,"page_size":10}
```

## What if the page is full?

A plain listing starts with the newest runs. Search terms and tags can
change the order. The default page holds ten results. Keep `page_size`
between 1 and 100. Narrow a large listing by dates or id bounds.
Use [[precis-job-help]] for the detail view.
