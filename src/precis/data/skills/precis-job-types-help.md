---
id: precis-job-types-help
family: work
title: precis — the job_type registry (agent + internal lanes)
summary: registered job_type table for job/put — fix_gripe, diagnose_gripe, plan_tick, news/briefing, draft_export, conflict_sweep, quest/doctor ticks, remarkable sends, paper_ingest, embed_batch/derived_drain — plus memory processing via mode='process'
answers:
  - what job types are available / which job_type do I pick?
  - what does a given job_type do and which executor runs it?
  - how do I process a memory's embeddings before testing recall?
  - which enrichment stages can I request on a selected memory?
  - which job type runs a paper ingest / draft export / briefing?
applies-to: put (kind='job', args={'job_type': …}); get/search (kind='job')
tags: workflow, verbs
kinds: job
status: active
---

# precis-job-types-help — the job_type registry

Every `job_type` a `job/put` submit may name, minus the two
families with their own skills: the dark-factory / PR
lanes live in [[precis-job-factory-help]], the release lanes in
[[precis-job-release-help]], the compute and code
lanes (`struct_relax`, `pourbaix_bulk`, `surface_coverage_scan`,
`sandbox_run`, pathway/pcb/retrosynth) in
[[precis-job-observe-help]]. The submit shape — `parent_id`,
idempotency, rejection reasons — is
[[precis-job-help]]; a `job_type` here submits the same way.

## What job types are available?
## List the registered job_types

Agent and internal job types; the compute and sandbox types are in
[[precis-job-observe-help]], the factory lanes in
[[precis-job-factory-help]].

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `fix_gripe`         | `claude_inproc` | Fix a gripe and land it. **Lane OFF since 2026-10-02**: nothing auto-mints it; a hand-submit skips at the push preflight without a credential |
| `diagnose_gripe`    | `claude_inproc` | Read-only root-cause diagnosis of a gripe — clones the repo (never branches/commits/pushes), asks claude for a structured `DIAGNOSIS:` block (root cause + evidence + a proposed-fix sketch + `Confidence: 0.NN`), and appends it as one `DIAGNOSIS (auto, job <id>):` `gripe_comment`. Never flips the gripe's `STATUS`. Params: `gripe_id`. **Off on prod** (the `diagnose_scan` minter pass is switched off by ruling, 2026-10-02); a hand-`put` diagnose job runs regardless. `PRECIS_DIAGNOSE_CLAUDE_MODEL` overrides the model (default: `Tier.BIG`, cheaper than `fix_gripe`'s FRONTIER). When auto-promote is enabled and confidence ≥ 0.8, the gripe is tagged `auto-fix`, now inert (the `fix_gripe` lane is off) — default off. |
| `plan_tick`         | `claude_inproc` | One planner-coroutine tick of a `meta.llm_tier`-set todo. Params: `model` (required), `timeout_s`, `decompose`, `select`, `envelope` — a named box (`'scout'`: WebSearch only, no MCP at all; the worker assembles its prompt and files its JSON reply); declared means required — an unknown name fails closed and a fenced tick is pinned to `claude_agent` — and `scout` (`{folder, quest}`, required with `envelope='scout'`) (see `precis-recurring-help` §Restricted tick) |
| `news_poll` / `briefing` | `claude_inproc` | News ingestion / daily briefing          |
| `money_refresh`     | `claude_inproc` | Refresh the `fx_rates` / `price_index` caches from the ECB and World Bank (deterministic; driven by a weekly recurring todo — minted by ops, never by hand) |
| `draft_export`      | `job_inproc` (default; `claude_inproc` opt-in) | Compile a draft to PDF/DOCX — deterministic, no LLM; claims only on hosts advertising `latexmk`, and serializes per draft slug on a pg advisory lock |
| `weekly_report` | `job_inproc` | Deterministic factory tables: jobs, gripe flow and origin/goal, releases, land outcomes, active quest ticks/sims, current open-gripe ages, and main commits. Params: `since`, `until` (UTC, half-open; defaults to the last seven days), optional paired `draft` slug and `section` heading handle (`dc<id>`). Returns tables as the job summary; with a destination replaces only direct table children, preserving prose and nested sections. |
| `elsevier_abstract_backfill` | `claude_inproc` | Re-arm an operator-confirmed Elsevier preview cohort for re-fetch (stamps the existing `markup_refetch`/`oa_requeued` pins; bodies, hashes and events stay until a validated replacement ingests). Params: explicit `ref_ids`, `expected_count` (must equal `len(ref_ids)`), `dry_run` (default `true`). No provider or model call; never derives the cohort from body length. |

The `weekly_report` scheduler cadence is on by default — one minted job per
UTC week. It reports the previous complete UTC Monday-to-Monday week. Only
`main` history is counted; absent/unreadable Git reports `git unavailable`.
Gripe closures use current terminal tags, matching `flow`;
job counts show current state of jobs created in the window. Open gripe ages
are a current snapshot. Quest ticks count distinct numbered tick events,
including repeated coordinator resumes only once per tick.

## Campaign, deferred and external-agent job_types

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `good_search`       | `coordinator`   | Deep paper-search campaign — normally minted for you by `search {"t": "paper", "q": "<q>", "good": true}`, not submitted by hand (see `precis-search-help`) |
| `good_search_triage`| `claude_inproc` | A `good_search` triage batch (internal — the campaign spawns these itself) |
| `conflict_sweep`    | `claude_inproc` | One claim hub hunts its opposition: negated-paraphrase ANN over the corpus, `paper_rank`-budgeted LLM verify, `disputes` edge on a confirmed contradicts, `meta.conflict_search` coverage ledger stamped. Minted for you at claim mint and by the approve page's freshness check (dark unless the `conflict_search` service is lit); by hand: params `hub_id` (the `fi<id>` ref_id), optional `refresh` (sweep even if already current — covered passages are still skipped). See `precis-taproot-help`. |
| `deferred_llm_call` | `coordinator`   | A synchronous surface's LLM call run later, after a Claude quota or budget window (internal — the web follow-up mints it when the model is paused; it sleeps until `retry_at`, then appends the real answer to the conv) |
| `devin_task`        | `devin_api`     | Hand one task to a cloud Devin session via the official API v3 — the executor mints the session, polls, collects the result and any PR links. Params: `prompt` (required), optional `title`, `repos`, `tags`, `max_acu_limit`, `resources.wall_seconds`. Drained by the `job_devin_api` service, which ships **dark** — gated off every cycle until a human operator lights a `service_config` row; the job carries no prod-write credential, and a claimed result is evidence a consumer verifies by sha, not truth |

## More registered job_types — the rest of the internal lanes

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `doctor_tick`       | `claude_inproc` | One LLM "doctor" pass over the fleet's own published health surfaces — the self-healing spine's Layer-3 judgment: gathers, classifies by ratio, diagnoses, authors the daily report, files/annotates gripes (internal; see `precis-health-digest-help`) |
| `halt_heal`         | `claude_inproc` | Read-only supervisor session for a halted cadence: code clears the halt on `CLEAR`, else raises the `halt_heal` alert |
| `quest_tick`        | `coordinator`   | One slice of a quest's perpetual catalyst loop (harvest → propose → dispatch → wait) — internal, minted by `quest_loop_reconcile` (see `precis-quest-help`) |
| `reground_claim`    | `claude_inproc` | Reground a taproot claim hub — audit/prune proxy evidence, re-discover deeper primaries, add-first apply (checkpointed); `mode='verify'` diffs intent vs committed; `mode='retire-prose'` rewords the draft sentences citing a retired hub from its `reground_verdict` proposal (no LLM; needs `authorize_retire` plus the per-hub vetting tag, a refused hub is an event not a failure, an ambiguous citation is skipped for the frontier pass); `mode='external-worklist'` is a read-only, scope-free list of mined unheld DOIs with citer demand, never a put (see `precis-taproot-help`) |
| `draft_refresh`     | `claude_inproc` | Bounded, section-scoped refresh of a living draft — critique + rewrite against corpus + research-arm evidence, growth-gated apply |
| `cad_discuss`       | `claude_inproc` | Discuss a cad design (tool-less claude, threaded, read-only) — answers questions, proposes nothing (see `precis-cad-help`) |
| `diagram_propose`   | `claude_inproc` | One figure/mermaid draw-with-me turn — builds or verifies the diagram from optional seeds and reconciles node→chunk bindings (see `precis-mermaid-help`) |
| `structure_propose` | `claude_inproc` | Turn an instruction into proposed structure ops (tool-less claude, propose-only — a human applies them) |
| `reading_brief`     | `claude_inproc` | Compose the morning reading-brief cast as a dated draft (see `precis-audio-help`) |
| `remarkable_send`   | `claude_inproc` | Export a draft in reMarkable mode and upload the PDF to the tablet — siblings `remarkable_papers_send` (cited-source PDFs) and `remarkable_reading_send` (per-source reading edition) |
| `paper_ingest`      | `job_inproc`    | Verifies a DOI (Semantic Scholar, then DOI registries), mints the stub and pins it to `fetch_oa`. Single and batch paper gets can mint for unheld DOIs only without a view. Any explicit view disables minting, including `meta`, `text`, `body`, and `full`. Bulk paper puts with `doi=[...]` queue per DOI and bypass the daily get cap. Idem key `paper_ingest:<doi>`. A repeat reuses the live job, and a terminal job inside 24h blocks a re-mint |

## Diagram proposal seeds

In `diagram_propose` params, pass optional `seeds` as a list of handles.
A figure handle (`fg<id>`) contributes its SVG. A CAD handle (`cd<id>`)
contributes a cross-section SVG. Each figure or CAD seed contributes one
image. A paper chunk handle (`pc<id>`) or another text chunk handle
contributes up to 300 words from that chunk.

## Skill review lane — skill_garden

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `skill_garden`      | `job_inproc`    | Monthly review of skill rules against their `rulings:` provenance — buckets every rule record ask-Reto (no ruling, `governs:factory`, Reto's say-so, or a section citing several rulings or none) vs check (a section citing exactly one incident-born `gr*` ruling; the judge sees only the blocks naming it), asks one `keep`/`simplify`/`drop` verdict per check item (`skill_garden:propose` op; `limit` bounds judge attempts, decided items skip free; a gripe that closes re-opens a kept item), writes `proposed` reviews rows only — a simplify/drop needs the gripe closed done with a Git SHA in `resolved:` plus an evidence quote traceable to the gripe or a successful read-only example replay (missing, skipped or failed examples supply no replay evidence); the quote is stored on the row. The report lists new proposals, approvals as 'edit not yet applied' or 'edit verified' (approved rule body gone from the skill) for 35 days, never as an edit by approval alone. Replays run flat `get`/`search` calls on a private runtime holding only side-effect-free kinds, with search telemetry, recall stamps and ref read counts suppressed. Params: `skills` (omitted scans all, `[]` scans none), `limit`, `dry_run`. Minted by an operator-seeded recurring todo; the run's report (proposed / approvals by state / kept with why / pending / needs Reto, with handles) comments on it, also for an empty run |

## On-demand sync job types — anki_sync

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `anki_sync`         | `job_inproc`    | Sync one user's anki cards to their own AnkiWeb account now (`params={'user': '<own login>'}` — binds to the caller's login, optional `dry_run`) — rate-limited to once per 10 min per user and refused while the cadence's failure backoff runs (see `precis-anki-help`) |

## Queue-drain job types — embed_batch and derived_drain

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `embed_batch`       | `job_inproc`    | Bounded embedding work; memory `mode='process'` creates a request pinned to the selected current body/header revision |
| `derived_drain`     | `job_inproc`    | Bounded work order draining a SMALL-tier derived LLM queue (summarize/classify) — cloud-only lane |

## Memory-triage lane — memory_triage

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `memory_triage`     | `claude_inproc` | Internal, minted by the memory-kill policy (gr595538), never by hand: a job killed for memory twice is parked (`STATUS:parked`) and this independent job reads its run logs with one BIG-tier call, deciding too-big (the job is failed — the drop), bug/leak/runaway (a gripe is filed with the evidence) or unknown (an `ask-user` todo is minted; the job stays parked). Invalid replies and router errors that cannot defer fail the triage job and create the same deduplicated follow-up. Params: `job_id`. See `precis-job-ops-help` §"A job killed for memory" |

## Process one memory before testing recall

```python
# After the memory put/edit:
get {"path": "memory/get", "id": "<N>", "view": "processing"}
create {"path": "memory/put", "id": "<N>", "mode": "process", "stages": ["embeddings"], "action": "promote", "wait_s": 5}
get {"path": "job/get", "id": "<J>"}  # returned handle
get {"path": "memory/get", "id": "<N>", "view": "processing"}
# Test only after current body/header embeddings are ready.
search {"t": "memory", "q": "<future recall question>", "view": "index"}
```

Use the memory write to create the embedding request; a generic queue-drain
job does not attest that a selected memory was processed. One memory, at most
32 current body/header chunks, priority 1 without preemption; `wait_s` is
0–10 seconds. The receipt pins chunk IDs, fingerprints and embedder, reuses
active work, and reports `queued`, `running`, or artifact-backed `ready`.
Job success alone is insufficient. Edits require a request for the new revision.

`action='retry'` handles recorded failures; `action='recompute'` explicitly
invalidates completed embeddings. A repeated completed recompute reuses its
receipt for that revision. Exact calls and refusal recovery:
[[precis-memory-help]].

## Choose memory enrichment stages

Omitted `stages` requests all stages; each gets its own outcome. Names match
the processing view; `embeddings` also accepts `embed:<active embedder>`.

| Stage | Selected-memory control |
|---|---|
| `embeddings` | Supported for current body and title/hook card through an inspectable worker job. |
| `keywords` | Refused: the pending-work pass has no selected-memory queue control; it needs current body embeddings first. |
| `summary/summarize:rake-lemma` | Refused: the pending-work pass has no selected-memory queue control. |
| `summary/llm_summarize` | Refused: the drain cannot target this revision; reader salience also changes recall and is not a processing control. |
| `categorization` | Refused when applicable: dream move processing has no revision-attested job receipt. |

Ineligible stages report `not applicable`. For a refused stage, inspect the
processing view and ask the worker operator for targeted support.

Default scheduling is memory-first (gr563702): embeddings, keywords, RAKE
and LLM summaries all claim memory chunks in an interactive lane ahead of
the corpus backlog, and `axis:move` categorizes only memory refs. Every
claim batch reserves a floor of slots for bulk work, so papers keep bounded
progress — interactive work reorders, never starves. The processing view's
`lane=`/`phase=`/`queue_ahead≈` fields show where a pending stage sits; the
write paths nudge an `embed_batch` job so fresh memories embed within
seconds. Service priorities and model routes are unchanged.

## What does each job_type require to run?

Each `job_type` module declares `PARAMS_SCHEMA`,
`COMPATIBLE_EXECUTORS`, `REQUIRES`, and a `DESCRIPTION`. The
per-type recipe skills (`precis-fix-gripe-help`, …) document the
shapes for the LLM-facing call. An incompatible executor pairing
is rejected at submit, not silently coerced — the compatibility
rule and rejection list are in [[precis-job-help]].

## See also

- [[precis-job-help]] — submit shape, arguments, dispatch recipes
- [[precis-job-factory-help]] — run_slice / land_slice / plan ticks / release / PR lanes
- [[precis-job-observe-help]] — compute job types + the `/…` fleet views
- [[precis-job-ops-help]] — cancel / retry / reprioritise a minted job
- [[precis-memory-help]] — the `mode='process'` write in full
