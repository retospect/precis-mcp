---
id: precis-link-help
family: core
title: "Link two visible records"
summary: "Add, inspect or remove a typed link between a source and its target."
answers:
  - "how do I record that one ref cites another?"
  - "how do I remove a link?"
  - "can I add a relation while saving a note?"
applies-to: "all"
tags: [verbs]
status: active
scope: write
---

# Link two visible records

## How do I link existing records?

Choose a source and check both handles. Use `relation` with the type and
`target` with the destination. A short note helps the next reader.

```text
create {"path":"memory/link","id":"me123","relation":"cites","target":"me456","note":"Contains the measured time"}
get {"path":"memory/get","id":"me123","view":"links"}
```

## How do I undo a link?

Use the same source, destination and direction with `remove` set to true.

```text
create {"path":"memory/link","id":"me123","relation":"cites","target":"me456","remove":true}
```

A new memory can carry a link using `link` and `rel` in the put call.
See [[precis-relations]], [[precis-put-help]] and [[precis-link-reason-help]].
