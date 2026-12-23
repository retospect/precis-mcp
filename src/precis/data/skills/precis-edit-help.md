---
id: precis-edit-help
family: core
title: "Edit a record without overwriting a newer change"
summary: "Read the hash, apply a replacement and resolve conflicts."
answers:
  - "how do I edit memory?"
  - "how can I replace one phrase?"
  - "what does expect is stale mean?"
applies-to: "all"
tags: [verbs]
status: active
kinds: [memory, todo]
scope: write
---

# Edit a record without overwriting a newer change

## How do I update a known record?

Read the full text first. Use `view=meta` to retrieve its current hash.
Use the value of the first row's `hash` as `expect` on your edit.

```text
get {"path":"memory/get","id":"me123","view":"meta","mark":null}
create {"path":"memory/edit","id":"me123","mode":"find-replace","find":"two hosts","text":"three hosts","expect":"<current hash>"}
```

Use a unique match. For an entire replacement, use `mode=replace` and
the complete new `text`. Check the returned record after writing.

To delete one passage, match it exactly and send empty replacement text.
Include a trailing space in the match if removing it prevents a double space.

```text
create {"path":"memory/edit","id":"me123","mode":"find-replace","find":"temporary note ","text":"","expect":"<current hash>"}
```

## What if the revision changed?

A stale hash produces a conflict. Read the latest text, decide how to
combine the changes, and use that revision's hash. Preserve the intervening
work. Use [[precis-put-help]] for an additional todo comment and
[[precis-tag-help]] for labels.
