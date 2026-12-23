---
id: precis-addressing-help
family: core
title: "Address a record, a guide or a job"
summary: "Choose a handle for a known record or a query for discovery."
answers:
  - "what does me or td mean?"
  - "how do I read something with its id?"
  - "can I pass a spoken handle?"
applies-to: "all"
tags: [addressing, orientation]
status: active
---

# Address a record, a guide or a job

## Which address do I need?

| Record | Example |
| --- | --- |
| Memory | `me123` |
| Todo, including a new gripe | `td123` |
| Historical gripe, read-only | `gr123` |
| Seal | `sl123` |
| Job | `jo123` |
| Alert | `al123` |
| Guide | `precis-overview` |

Keep the returned prefix when copying a handle into a call. A guide uses
its full slug. For a spoken name, consult [[precis-handle-help]].

```text
get {"id":"td123"}
get {"id":"gr123"}
get {"path":"skill/get","id":"precis-overview"}
```

## What if I have a title or a phrase?

Use [[precis-search-help]] to locate the item. Inspect the returned full
handle before making a change. Check [[precis-kinds-disabled-help]] when
the service cannot resolve a kind.
