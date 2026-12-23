---
id: precis-fix-gripe-help
family: work
title: "Read a historical fix_gripe job"
summary: "Find the attempt, inspect its outcome and follow up on a current todo."
answers:
  - "how do I check whether a fix_gripe job is done?"
  - "how do I review what a fix_gripe job landed?"
  - "how do I cancel a fix_gripe job that's stuck?"
applies-to: job/get, search t="job"
tags: [workflow, troubleshooting]
kinds: [job, todo]
status: active
scope: write
---

# Read a historical fix_gripe job

## How do I check the result?

Use the recorded job handle to inspect the attempt. The `fix_gripe` job
type is retired. For new reports, follow [[precis-gripe-help]].

```text
get {"path":"job/get","id":"jo123"}
get {"id":"gr42"}
```

Compare the recorded revision with the installed build and replay the
original reproduction. A successful attempt can mean the agent found
that the issue was already fixed. Check its evidence. For an attempt
that still appears active, see [[precis-job-ops-help]].

## How do I interpret an old report?

Historical reports may show `triaged`, `needs_spec` or `ready_for_fix`
for intake, `fixing` or `in_review` for an attempt, and `auto_verify`
or `user_verify` while awaiting confirmation. These describe the old
workflow. Check the current todo and its comments for today's status.

## What if I need to follow up?

Preserve the historical report. Search current todos for the symptom and
append the outcome to the matching `td` record. Include the old handle in
the comment so the next reader can recover the original evidence.

```text
search {"t":"todo","q":"worker selection","tags":["gripe"]}
create {"path":"todo/put","id":"td123","text":"Replayed gr42 on the installed build. The second provider still starts after a restart."}
```

If the issue persists and no current todo tracks it, file a new gripe.
See [[precis-todo-help]] for verification and closure.
