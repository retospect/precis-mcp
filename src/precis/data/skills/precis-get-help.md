---
id: precis-get-help
family: core
title: "Read a record by handle"
summary: "Choose a projection, check the hash or read the record history."
answers:
  - "how do I get a record by id?"
  - "how do I get the full text or just a summary?"
  - "how do I inspect metadata before editing?"
applies-to: "all"
tags: [verbs, addressing]
status: active
---

# Read a record by handle

## Which view should I choose?

For a known record, use its handle. The following views apply to
memory, todo and alert. A new gripe has a `td` handle. Read a historical
gripe with `get {"id":"gr123"}`.

| View | When to use it |
| --- | --- |
| `summary` | Check whether this is the item you want |
| `full` | Read the entire item before acting |
| `keywords` | Inspect available search terms |
| `meta` | Inspect metadata and the current hash |
| `links` | Check related records |
| `history` | Review recorded changes |
| `fisheye` | Read a neighbourhood around the item |

```text
get {"path":"memory/get","id":"me123","view":"full"}
get {"path":"memory/get","id":"me123","view":"meta","mark":null}
get {"path":"todo/get","id":"td123","view":"history"}
```

Use `mark` set to null when inspecting without marking the record read.
Only visible records are returned. Check [[precis-addressing-help]] for
handles and [[precis-fisheye-help]] for depth.

## How do I find a record without an id?

Use [[precis-search-help]]. For attempts and their outputs, see
[[precis-job-help]]. To inspect a guide, read its slug with `skill/get`.
