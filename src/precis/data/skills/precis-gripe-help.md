---
id: precis-gripe-help
family: work
title: "Report, investigate and close a gripe"
summary: "Keep the reproduction, work item and verified resolution with the issue."
answers:
  - "how do I file a gripe or bug?"
  - "how do I report a broken call?"
  - "how do I close or reopen a gripe?"
  - "why did a status change fail?"
applies-to: "todo/get, todo/put, todo/tag and search"
tags: [workflow, troubleshooting]
status: active
kinds: [todo]
---

# Report, investigate and close a gripe

## File a bug I just noticed

Search existing todos first. To report a new issue, add the `gripe` tag
and omit `id` and `parent_id`. Describe the symptom, steps to reproduce,
expected result and version. Remove private details. In a read-only run,
the filing exception accepts just `text` and `"tags":["gripe"]`.

```text
search {"t":"todo","q":"worker selection","mode":"words"}
create {"path":"todo/put","tags":["gripe"],"text":"Worker selects an unassigned service\nStart with one provider enabled. The second provider should stay queued."}
```

Keep the returned `td` handle. For conflicting memory records, see
[[precis-fix-memory-gripe-help]]. Read an older `gr` report with
`get {"id":"gr123"}`. Historical reports are read-only.

## Who fixes a gripe?

New reports go under `todo-root:gripes`. The triage worker checks for
duplicates and verifies the cause against the code. While a report is in
that tree, the report and its children are excluded from claims, doable
work and Factory builds.

For a confirmed bug, triage moves the same todo under its project. Its
comments and links stay with it. The inherited triage instructions then
drop away. A duplicate can close with `STATUS:won't-do`. When triage
cannot verify the cause, add the missing evidence on the original todo.

## How do I add evidence or close a report?

Use the `td` handle to read the report and add a comment. After verifying
a fix, record the revision and the check alongside `STATUS:done`.

```text
get {"id":"td123"}
create {"path":"todo/put","id":"td123","text":"Also reproduces on cancellation after restart."}
create {"path":"todo/put","id":"td123","text":"Verified revision 123 on restart. The second provider stayed queued.","tags":["STATUS:done"]}
```

If the problem returns, append the new reproduction with
`"tags":["STATUS:open"]`. See [[precis-todo-help]] for the discussion
and [[precis-factory-submit-help]] for work selected for a build.
