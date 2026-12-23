---
id: precis-fisheye-help
family: core
title: "Explore related records with a fisheye view"
summary: "Change the depth of a neighbourhood and open an individual source."
answers:
  - "how do I read a record with its neighbours?"
  - "how can I see two hops of context?"
applies-to: "all"
tags: [addressing]
status: active
---

# Explore related records with a fisheye view

## How much context do I need?

For one record choose `view=summary` or `view=full`. A fisheye starts
with the focus record and gives shorter descriptions as the distance grows.
At one step it shows summaries. At greater distances it uses keywords.

```text
get {"path":"memory/get","id":"me123","view":"fisheye","depth":2,"limit":20}
```

## What if a record is omitted?

Read a visible neighbour by its own handle. When the type of connection
matters, inspect `view=links` and its direction. A bounded view can omit
items. It cannot establish that no other links exist. See [[precis-get-help]]
and [[precis-relations]].
