---
id: precis-load-help
family: work
title: precis — Model availability, quota headroom, local inference and host load
summary: inspect or search LLM quota headroom, unified burn urgency, capability tiers (plan/exec/code), cross-vendor model selection, local inference gauges and cluster host heartbeats via load/get and search t="load"
answers:
  - which LLM model has the most available quota or urgency right now?
  - how do I search for a longterm planner, coder, or reasoning model with quota?
  - how do I pick a cross-vendor reviewer or coder with remaining credits?
  - what are the current quota reset times, local inference load and host heartbeats?
  - how do I check model availability over MCP?
applies-to: load/get, search t="load"; precis load
tags: workflow, troubleshooting
kinds: [llm]
status: active
---

# precis-load-help — model availability, quota headroom and host load

`load` is the read-only standard-furniture surface for choosing an LLM offering
by capability tier, reasoning/coding strength, and quota headroom, plus
inspecting local inference and host heartbeats.

## Search by role or capability

- Long-term planner / architect (`group="plan"`, sorted by unified urgency):
  `search {"t": "load", "q": "need longterm planner"}`
- Coder (`group="code"`, sorted by unified urgency):
  `search {"t": "load", "q": "need coder"}`
- Reasoning strength (all owned tiers sorted by reasoning benchmark):
  `search {"t": "load", "q": "need reasoning magic"}`
- Cross-vendor reviewer for an OpenAI producer:
  `search {"t": "load", "q": "need longterm planner", "exclude_vendor": "openai"}`
- Specific model or provider family (e.g. `opus`, `kimi`, `local`):
  `search {"t": "load", "q": "kimi"}`

## Direct availability readout (`load/get`)

- Best available offering per tier (default `sort="pick"`, compact tab-separated tables):
  `get {"path": "load/get"}`
- Narrow to a tier or sort mode explicitly:
  `get {"path": "load/get", "group": "code", "sort": "coding"}`
- Include metered offerings too, or render human-readable text / JSON:
  `get {"path": "load/get", "billing": "all", "format": "text"}`
- Fold fresh local vendor CLI probes in without writing to the database:
  `get {"path": "load/get", "live": true}`

## When quota readings are old or missing

Each hosted report uses a single snapshot. The saved
`config:model-availability` overlay controls which offerings appear.
Updating the packaged defaults leaves that record alone. The separate
`precis-load show` command uses only the local machine and packaged
catalogue. Use the hosted `precis load` command for the cluster ledger.

The page and `load/get` read the shared ledger. The worker's `quota_probe`
pass records Kimi usage and Codex rollout events. An idle Codex session
keeps its last measurement time until a new event arrives. The separate
`quota_check` pass spends one Claude turn per check, normally every ten
minutes. If readings stay unknown, ask a human operator to check the
worker assignment and provider access. An unknown reading gives no
evidence of available quota.

## Unified urgency

Each offering gets one unified urgency score:
- Behind pace (`> 0`, `use quickly`): credits left exceed window time left.
- On pace (`~ 0`): credits and time are roughly aligned.
- Ahead of pace (`< 0`, `use sparingly`): burning faster than window pace.
- When a short window (e.g. 5h) goes ahead of pace while its longer sibling (weekly/monthly) is healthy, unified urgency smoothly damps by `long + min(0, short)` and flips to `throttled` if the short window hits zero.
- Open zero-marginal-cost offerings (`free`, `local`) carry a mild `+0.20` urgency.

## See also

- [[precis-overview]] for the kinds an installation serves.
- [[precis-status-help]] for the build and the database a host runs.
