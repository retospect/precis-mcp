---
id: precis-llm-ops-help
family: work
title: precis — LLM ops: call failures, deferred calls, the budget breaker, provider accounts and profiles
summary: why an LLM call failed (quota / budget / rate / transport / content / unparseable / subscription_* reason_class + retry horizon), the deferred_llm_call job that re-runs a failed call, the budget breaker's alerts, pool pacing, and the owner door for a hosted provider account or profile (add, enable, list)
answers:
  - why did an LLM call fail, and will retrying help (quota, rate limit, budget)?
  - what is deferred_llm_call?
  - where do I see a tripped LLM budget or quota window?
  - which model chain is stored for an operation, and when was it set?
  - how do I add a hosted provider account or profile, and enable it?
  - how do I list llm accounts?
  - which model would the router choose for a task kind, without making a call?
applies-to: llm/get, search t="llm"; reason_class; deferred_llm_call job; /budget
tags: troubleshooting, workflow
kinds: llm
status: active
---

# precis-llm-ops-help — failures, deferred calls, the budget breaker, provider accounts and profiles

The ops side of the `llm` kind — what happens when a call fails, plus
the owner door for provider accounts and profiles below. Choosing a model is [[precis-llm-help]].

## Read an operation's stored model route

`get {"path": "llm/get", "id": "/ops"}` lists registered operations and stored
`llm.op.*` overrides, including unregistered rows marked inert.
`get {"path": "llm/get", "id": "graph_garden:propose"}` (or `id='llm_summarize'`)
shows the code default, stored primary/fallback rungs in order, model
ids, max_tokens, reasoning knobs, quota_fallback and the UTC last-set
time. Without an override it says so; this is stored configuration,
not a claim about the effective route after request pins and runtime
gates. Endpoint/auth fields are omitted. Both reads make no LLM calls.
Per-op call telemetry stays at `id='op:<source>', view='stats'`.

## Why did an LLM call fail? Quota, rate limit, retry

Every LLM call goes through one router, which stamps each failure with a
`reason_class` and a `retry_at` time. The class says whether waiting helps:

| class | meaning | retry horizon |
|---|---|---|
| `quota` | Claude subscription window used up | the reset time in the notice (2 h if none) |
| `budget` | spend cap, credit balance, HTTP 402, or the dollar breaker | 2 h |
| `rate` | bare 429 / overloaded / 529 | 15 min |
| `transport` | timeout, connection failure, 5xx | 30 min |
| `content` | the model refused or a filter fired | none: another model gets the same answer |
| `unparseable` | the call completed but the reply carried no parseable JSON block — `claude -p`'s output contract broke (prose answer, truncated object, a non-string envelope `result`) | none: a fresh sample from the next rung can still parse — it is not `content` |
| `subscription_cap` | a named provider profile's subscription window/pool is exhausted | the profile window's own expiry |
| `subscription_bulk_refused` | a subscription-profile rung refused bulk (SMALL-tier) work | none: the call's shape can't change |
| `subscription_op_refused` | a subscription-profile rung refused the op (`source` not in its `ops` allowlist) | none: another rung must take it |
| `subscription_worker_refused` | legacy Kimi-subscription refusal of worker calls, retired 2026-11-07 | none — kept so stored rows still classify |

Unrecognised wording stays unclassified and keeps the generic cool-down.
A failover chain falls through to the next model on every class except
`content` — including `unparseable`: it is a
per-sample format flake, so another rung's fresh sample may parse even
though it is the same model on a different wire.

## What is deferred_llm_call? The budget breaker's alerts

**`deferred_llm_call`** is the job a synchronous surface (a web follow-up)
queues when its call fails with `quota` or `budget`. The human's turn stays
as the resume point, the job sleeps until `retry_at`, re-runs the saved
request and appends the real answer to the thread. A repeat `quota` or
`budget` failure defers again, up to 6 times; any other failure, or the
bound, appends a `system` turn naming the failure and fails the job. A
failure is never stored as the assistant's answer.

**The breaker's alerts.** Two critical alerts surface the pause to the
alert surface: `budget/cap-<window>` (`cap-hourly`, `cap-daily`) when a
dollar spend-cap window trips, and `budget:quota/quota-<window>`
(`quota-five_hour`, `quota-seven_day`) when a Claude subscription
rate-limit window is exhausted. `get {"path": "llm/get", "id": "/pools"}` is the
live view; `get {"path": "llm/get", "id": "/breaker"}` says whether the dollar breaker
is tripped, the window, spend against cap, since when, and whether a resume
override is active. Paid work resumes when the window rolls off, a human
raises the cap, or a human resumes on the budget page; free local work
keeps running.
A related per-host check: `quota_check:auth/<host>:claude-oauth` fires
when a host's Claude Code subscription OAuth token (`sk-ant-oat…`) is
expired or unreadable; agent ticks on that host fail until an operator
replaces the vault token `CLAUDE_CODE_OAUTH_TOKEN` with a fresh
`claude setup-token` value (see the alert's triage line). An Anthropic
API key (`sk-ant-api…`, `ANTHROPIC_API_KEY`) is a different credential
and is refused in that slot.
Where the store refuses alert writes (read-only or insufficient privilege),
the pass logs a `quota_check: ... alert write refused` warning, raises no
alert, and still records the quota snapshot.

## Why is background Claude work paused? Pool pacing

`get {"path": "llm/get", "id": "/pools"}` shows each pool's `pacing`: `behind`,
`on-pace` (within one point under target), `ahead`, `exhausted` (used up,
or parked until its `retry_at`) or `unknown` (no usage report, or no reset
or expiry ahead). A pool may use 95 % of its limit until six hours before
it resets (or its credit expires), then 100 %. While `llm:claude-sub:5h`
or `llm:claude-sub:7d` reads `ahead` or `exhausted`, background Claude
calls pause with a `quota`-class `budget: claude pool <key> is <state>`
refusal whose `retry_at` is when the pool opens; deliverable and
interactive work keep running under the quota taper. A subscription
profile's window cap counts in its own pools, `llm:<profile>:calls` and
`llm:<profile>:tokens`, shared by every process and listed on `/pools`:
an exhausted row skips the profile's rung, an ahead one skips it for
background calls (`subscription_cap`).

`llm:devin:acu` meters Devin session ACUs and resets weekly;
`llm:openrouter:credits` accumulates per-call dollar cost and never
resets. Neither has a known limit and both are estimates, not
provider-reported balances, so both read `pacing=unknown` by design.

`llm:codex:5h`, `llm:codex:weekly`, the four Antigravity pools
(`llm:agy:geminiweekly`, `llm:agy:gemini5h`, `llm:agy:3pweekly`,
`llm:agy:3p5h`), and the Kimi Code pools (`llm:kimi:5h`, `llm:kimi:monthly`)
are filled by the per-host `quota_probe` job: it reads that host's newest
Codex rollout, `agy usage --json`, and Kimi (`KIMI_CODE_API_KEY` `/usages`
with `kimi` CLI `/status` fallback), and writes only while the owner's
`quota_probe:grants` setting names that host, the job's principal and its
accounts. The agy pools are observation-only, and `llm:claude-sub:fable` is a
park-only gate so a Fable refusal never parks Opus or Sonnet.

For the combined cleverness-and-urgency table backed by the
`config:model-availability` display overlay, use `precis load` (or `/llm/pools`
in the web UI): `--toon` prints compact tab-separated tables, `--all` includes metered
offerings, `--sort pick|urgency|coding|reasoning|cleverness` reorders rows
(`pick` sorts open offerings by `plan`/`exec`/`code` group then highest
urgency), and `--group` + `--exclude-vendor` filter for cross-vendor review.

## What would the router choose for a task kind? /preview

`get {"path": "llm/get", "id": "/preview", "task_kind": "claim.verify"}`
ranks the offerings for that kind the way the router does and places no
LLM call. It prints the demand it assumed, the decide mode in force for
the kind (in `legacy` and `shadow` the legacy ladder executes, in `on`
the marked choice does), then every candidate in the demanded tier: the
ranked ones in order with `*` on the choice and one word each (`healthy`,
`unhealthy`, `saturated`, `over-ceiling`), the rejected ones with the
filter that dropped them (`entitlement`, `privacy`, `capability`,
`availability`) and its reason, e.g. `availability: pool exhausted`.
The last lines give the legacy ladder for the same demand.

The kind's recipe names the source and the source's operation the tier.
`"source": "<source>"` picks one source when several share the
kind; `'tier'` (`small`, `medium`, `big`, `frontier`) is needed when no
source of the kind is a registered operation, and otherwise asks "what if
this ran at another tier". `'tools': true`, `'privacy': 'local-only'` and
`'work_class'` (default `background`) shape the demand. Request pins,
keyword rules and the gates a real call meets are not modelled.

## How healthy is each path? /health and /decide-modes

`get {"path": "llm/get", "id": "/health", "window_days": 7}` groups calls that
ran by executed path (`legacy` when no decision was stamped), model and
transport: calls, error share and p95 latency; default 7 days, at most 30,
top 30 rows. `get {"path": "llm/get", "id": "/decide-modes"}` shows the decide mode in
force for each recently logged task kind and the global default. The modes
are `legacy`, `shadow`, and `on`, plus `embedding` for `claim.dedup`.
That kind defaults to `embedding`: Taproot skips distant ANN pairs and
the chooser routes remaining LLM calls with legacy fallback. The exact
`llm.decide.kind.claim.dedup` setting controls this policy. Both views are read-only.

## What would the new router have chosen? /decisions

`get {"path": "llm/get", "id": "/decisions"}` groups calls by task kind —
agreement between the new chooser and the legacy ladder, legacy and
shadow Claude-window counts, actual and projected USD. Agreement compares
model, adapter family and account. It measures routing choices. Comparing
claim verdict quality requires judging outputs on the same pairs.

## Which offerings suit which task kinds? /suitability

`get {"path": "llm/get", "id": "/suitability"}` shows the suitability ledger — the
stored Beta posteriors over validated outcomes, rolled up nightly per `model@adapter` × task kind × difficulty
band (`low`/`mid`/`high` from the recipe's `difficulty_prior`, else
`any`). One line per bucket: label, `n`, the posterior's 90% lower bound
and its 80% interval. Labels: `unqualified` (under 5 outcomes with no
measured eval — unseen, not inadequate), `not good enough`, `marginal`,
`appropriate`, `vast overkill` (appropriate with headroom ≥ 2 over the
requirement). Only a call that ran and parsed counts as an outcome —
quota, rate, budget, transport and content rows carry no signal, and a
call logged `local-only` keeps no replay blob. `identity=observed` means
the wire reported what actually answered (the response's model field for
HTTP transports, `modelUsage` for agent transports) rather than just
what was requested; `drift=<date>` marks the last day the observed
fingerprint changed, and outcomes before it count half. The rollup
writes `meta.suitability` on each model card plus one
`observed-telemetry` review, both idempotent. decide() never
reads the ledger — it is reviewer-facing evidence, not routing input.

Factory builds count too: each build run adds one outcome for its
`model@adapter` — the newest of its review verdict (`LAND`
success, `FIX`/`REVERT` failure) and its land (landed success, red on
the diff failure), else a mechanical gate failure; an empty run is no
outcome. A build on a flat-rate lane listing several models runs,
with probability `factory.explore.share` (default 0.2; the job carries
`meta.explore`), the least-observed model other than its default —
cheaper ones included — while that model has under 5 outcomes and
fewer than 10 exploration tries for the task kind and band. Never
explored: metered lanes, model or lane pins (retry ladder, rescue, top
rung, conflict try), a `PRECIS_RUN_SLICE_MODEL` host pin, release-band
or release-branch builds, and a model the run's test session ran.
`precis llm suitability` ends with the lane-model table: builds,
exploration share and outcomes per task kind.

## Add a hosted OpenAI-compatible provider
## How do I add or enable an llm provider account or profile?

`create {"path": "llm/put", "account": {}}` is the owner door for a hosted
provider (Groq, OpenRouter, Cerebras). One put carries the whole ledger
entry: `endpoint={'base_url': 'https://<provider host>/v1'}` (the door
writes the matching `llm.profiles` entry itself — the endpoint host must
be the one bound to `api_key_ref`, and a bare `base_url` key still
refuses), `api_key_ref` naming the vault secret, `models`,
`entitlement.models.<id>` with `price_in`/`price_out` in USD per 1M
tokens, `privacy.training_use` (`no` / `yes` / `unknown`) and `limits` —
`{pool, unit, limit, reset_rule, source_url, verified_at}` objects whose
pool keys are `llm:<account>:<window>`. Every fact needs its `source_url`
(https) and `verified_at`; a limit's `reset_rule` is `rolling:<seconds>`
or a `calendar:` rule, never `expires:`.

The account lands **disabled**. A second put —
`{'name': '<account>', 'enabled': True}` — turns it on; enabling refuses
while its `llm.profiles` entry, the `training_use` stance or a non-empty
`models` list is missing. An enabled account adds one cloud offering per
model to `decide()` — priced from the entitlement entry, `free` at 0/0,
unpriced (never free) when the price is unknown — and a non-default
privacy class rejects its offerings unless `training_use` is `no`.

The recorded limits are evidence, not enforcement: nothing meters them
yet, so the pools read `pacing=unknown` until a usage report lands.
`get {"path": "llm/get", "id": "/accounts"}` lists the account names.

## See also

- [[precis-load-help]] — model availability, quota headroom and host load (`load/get`)
- [[precis-llm-help]] — the model catalog: choose, compare, review
- [[precis-minter-help]] — meta.llm_tier → minter worker → model
