---
id: precis-job-help
family: work
title: "Follow a job from its source to the result"
summary: "Inspect a job, its executor, attempt, owner, status and visible output."
answers:
  - "how do I check a job?"
  - "how can I read the last failed attempt?"
  - "how do I see the latest jobs?"
  - "how do I queue a small LLM task on a cluster worker?"
applies-to: "all"
tags: [workflow]
status: active
kinds: [job]
---

# Follow a job from its source to the result

## How do I run one short prompt?

On the cluster session MCP, substitute a visible todo ID and read the returned
job number. The job and its result are stored. Keep secrets out of the prompt.

```text
get {"path":"job/get","id":"/workers"}
create {"path":"job/put","job_type":"llm_task","parent_id":123,"params":{"prompt":"What is 23 plus 19? Answer with the number."}}
get {"path":"job/get","id":"jo456","view":"result"}
```

Use up to 8192 characters. Optional `params.max_tokens` sets a budget of
1 to 1024 tokens including reasoning. Leave `params.target_node` unset for
any eligible machine. A pinned job waits for that host. The worker uses its
configured local model without tools or paid fallback. The normal card
previews long answers. The result view includes the complete answer.

## How do I read one attempt?

A `jo` handle identifies one run. Read the status, provider name,
executor, origin, parent and timestamps together. The visible card includes
recent events and available result summaries. A restricted reader may
receive fewer fields.

```text
get {"path":"job/get","id":"jo123"}
get {"path":"job/get","id":"/recent"}
```

Use [[precis-job-find-help]] to find an attempt by provider, time or state.
Follow [[precis-job-observe-help]] when work appears stuck.

## How do I request a build?

Follow [[precis-factory-submit-help]] on the selected source todo.
The step chain owns its jobs. Do not submit its job types yourself.
See [[precis-job-types-help]] to check the assignment
and [[precis-job-ops-help]] for a cancellation.
