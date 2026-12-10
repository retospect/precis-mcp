# Config variables — the `PRECIS_*` catalog

Every `PRECIS_*` env var precis reads, what it controls, its **code
default**, and durable notes (design intent, gotchas, cross-refs).

- **Companion policy doc:** [`docs/conventions/env-vars.md`](../conventions/env-vars.md)
  is the *how-to-add* rule (the three-tier scheme). Threshold conventions:
  [`docs/conventions/thresholds.md`](../conventions/thresholds.md); kind
  gating: [`docs/conventions/kind-enablement.md`](../conventions/kind-enablement.md).
- **Authoritative sources.** Code defaults live in
  `src/precis/config.py` (Tier-1) and each subsystem's `from_env()` /
  `cli/worker.py` reader (Tier-2).
- **Truthiness.** Boolean toggles use `env_flag`/`env_truthy`
  (`src/precis/utils/env.py`): truthy = `1/true/yes/on`
  (case-insensitive). "unset" ⇒ the code default applies.

Cluster topology — which hosts exist, which daemons run where, what each
daemon's env carries: [`deploy/README.md`](../../deploy/README.md).

---

## 1. Feature toggles (dark switches)

The high-value switches — each gates a whole pass/kind.

| Var | Gates | Code default | Notes |
|-----|-------|--------------|-------|
| `PRECIS_ANKI_ENABLED` | Headless AnkiWeb sync pass | `False` | Single AnkiWeb writer (owns the OAuth + `.anki2` mirror) — must never run on two hosts. |
| `PRECIS_ANKI_FIX_ENABLED` | LLM precis-fix pass per sync | `False` | Needs the host's claude OAuth. |
| `PRECIS_ANKI_PROJECT_ENABLED` | Project all Anki cards → read-only PG refs | `False` | Read-only projection; a single host suffices. |
| `PRECIS_SUMMARIZE_LLM` | LLM two-part gloss (vs. extractive) | `False` | Designed as a single-host trickle, not a fleet-wide pass. |
| `PRECIS_STRUCTURAL_REVIEW` | Structural reviewer (opus, 6h) | off | LLM tier — needs the agent worker profile. |
| `PRECIS_DEEP_REVIEW` | Deep reviewer (opus, weekly) | off | LLM tier — agent profile. |
| `PRECIS_CHEM_ENABLED` | `route`/chem kind **surface** | off | Now the *fallback tier* of the `chem.enabled` DB setting (`precis settings set chem.enabled true` wins fleet-wide); surface gate only — compute routes to the node named by `PRECIS_CHEM_ROUTE_NODE` (§5). |
| `PRECIS_BIO_ENABLED` | `protein`/fold kind surface | off | Fallback tier of the `bio.enabled` DB setting (same scheme as chem); surface gate only — compute routes via `PRECIS_FOLD_NODE` (§5). |
| `PRECIS_BRIEFING_AUDIO_ENABLED` | Standalone daily briefing TTS pass (`news-<date>` episode) | off | Retired: the news wire is folded into the combined `morning_brief_<date>` reading-cast episode at narration time (`cast_audio._news_lead_in`); leave off to avoid double-publishing. |
| `PRECIS_CAST_AUDIO_ENABLED` | Podcast cast TTS pass | off | |
| `PRECIS_OA_FETCH` | Unpaywall/OA fetch leg | `0` | Single-fetcher design — two hosts fetching races the shared inbox (gripe history). Since 2026-10-21 `fetch` runs in its own `precis worker --only fetch` daemon (`com.precis.worker-fetch`) on the `oa_fetch` host — 20b renders `=1` there and pins `=0` on every other unit while `precis_worker_fetch_dedicated` holds (lane pacing: `PRECIS_OA_FETCH_PASS_WALL_S`/`_WORKERS`/`_INFLIGHT`, role defaults). |
| `PRECIS_GP_FETCH` | Google-Patents fetch leg | `0` | Same single-fetcher rationale. |
| `PRECIS_OPENALEX_MIN_CREDITS` | Low-balance alert floor for the paid OpenAlex leg (credit-equivalents over the key's daily + prepaid USD balance; content fetch = 100) | `2000` | Replaces the dropped `PRECIS_OPENALEX_CONTENT_AUTO` gate. `PRECIS_OPENALEX_CONTENT_KEY` (vault) is the sole spend opt-in; this floor drives the `fetch_oa:openalex_balance` alert. |
| `PRECIS_CLASSIFY_ENABLED` | Chunk-tag classify pass | off | Default-OFF by design; enable as a single-node trickle like `PRECIS_SUMMARIZE_LLM`. Activation: gr690306 (gr690306). |
| `PRECIS_PAPER_GLOSSARY_ENABLED` | Per-paper glossary pass | off | Slice built, dark by design. |
| `PRECIS_SANDBOX_ENABLED` | Deploy-time seed only for the `job_claude_docker` (`sandbox_run`) lane | off | Not a live gate for this lane: the deploy-time seed task reads it (`src/precis/workers/registry.py::ServiceSpec` `enable_env`), and the lane runs where a `service prio` row lights `job_claude_docker` (`src/precis/cli/_worker_passes.py`). Deploying the `code-sandbox` container alone is not enough. Activation: gr690306 (gr690306). |
| `PRECIS_QUEST_LOOP_ENABLED` | Autonomous quest research loop | off | Autonomous GPU/token spend — operator's call. `PRECIS_QUEST_WEEKLY_CHARS` must be set too (§9). Activation: me691359 (me691359). |
| `PRECIS_BACKLOG_GROOM_ENABLED` | Backlog groomer (auto repo-bug fixing) | off | Activation: gr690197 (gr690197). |
| `PRECIS_CHASE_LLM` | LLM finding-chase pass | `0` | The SQL chase covers the default path; LLM chase is opt-in. |
| `PRECIS_DREAM_AGENT` | Dream agent enable | off | Set on the agent-profile worker process (which also carries `PRECIS_MCP_CONFIG`) so that process is the `dream_agent` scheduler cadence's eligible claimant. |
| `PRECIS_ASK_SOUL_PATH` | Web "ask" persona | unset | System prompt for `precis_web/ask.py`. Opt-in and set by no deploy, so `/ask` reasons without a persona. The dreamer persona is packaged (`precis/data/prompts/dream-persona.md`) and takes no env override — the retired `PRECIS_DREAM_SOUL_PATH` used to point it at the operator's chat persona, which is written for a Discord/Slack turn loop, not corpus synthesis. |
| `PRECIS_FRICTION_REFLECT_SAMPLE_RATE` | Write-capable friction-reflection probability | 0.2 | Clamped to 0–1. Eligible runs have MCP tools and at least eight turns. |
| `PRECIS_ORACLE_AUTO_REINGEST` | Reingest on oracle sync | `1` (on) | |
| `PRECIS_BACKFILL_CITATION_RECALL` | Citation-recall backfill | `1` (on) | |
| `PRECIS_FETCH_MARKUP` | Markup-first fetch leg | `0` | Ships dark; flipping is gated on the PDF-race decision — gr690306 (gr690306). |
| `PRECIS_PATCH_PDFS` | Patch PDFs on ingest | `1` (on) | |
| `PRECIS_DIAGRAM_AGENTIC` | Agentic diagram-propose path | off | Explicit override; unset ⇒ auto (agentic when an MCP config is present). Activation: gr690306 (gr690306). |
| `PRECIS_PYTHON_ALLOW_EXEC` | Allow `python` kind to exec code | off (refuses) | Keep off unless a sandbox is guaranteed. |

**Kind gating** (a kind is hidden unless its gate is satisfied). Since the
capability-universalization (§L run-control cutover; see the ``precis.workers`` docstring), the *incidental* env gates
were dropped: `edgar` is available on **every** host (its raw-root +
User-Agent default via `precis.config`), and `patent` gates on the genuinely
scarce **EPO credentials** via `KindSpec.requires_secret` (vault) — **not**
`PRECIS_PATENT_RAW_ROOT`, which is now just a config-defaulted path. Still
gated by `KindSpec.requires_env`: `PRECIS_PYTHON_ROOTS`→`python` (a deliberate
filesystem-scoping choice) and `PRECIS_ROOT`→markdown/plaintext/tex.
`protein`/`route` moved off `requires_env` to `KindSpec.requires_setting`
(`bio.enabled`/`chem.enabled` — DB row → env fallback via `precis.settings`;
non-secret identity strings like the Crossref mailto live there too, see the
`precis.settings` module docstring).

---

## 2. Autonomy / mode selectors

| Var | Controls | Code default | Notes |
|-----|----------|--------------|-------|
| `PRECIS_CARD_FORGE_AUTONOMY` | Card-forge: `report` (observe) vs `act` | `report` | Observe-first is the intended safe default; flip to `act` once the forge is trusted (me690334 (me690334)). |
| `PRECIS_FIXER_AUTONOMY` | Fixer autonomy level | none | Fixer-side var — set where the fixer runs, not on cluster daemons. |
| `PRECIS_DREAM_LENS` | Dream lens list | `sci` | Matches the oracle-lens design. |
| `PRECIS_AGENT_TABLE_FORMAT` | Agent table render | `toon` | |

---

## 3. Budgets & guardrails

| Var | Controls | Code default | Notes |
|-----|----------|--------------|-------|
| `PRECIS_MAX_TICKS` | Planner max ticks | `10` | Test-scale default — raise deliberately for production use. |
| `PRECIS_MAX_TODO_USD` | Planner per-todo USD cap | `2.0` | |
| `PRECIS_DAILY_COST_CEILING` | Daily cost ceiling over *billed* LLM spend (`llm_call_log.billed_usd`, migration 0272) — gates the dispatcher at mint AND the scheduler's `spends=True` cadences at fire | `20.0` | Sums billed dollars, not the nominal `cost_usd`: a subscription `claude_p` call counts $0 (gr549279); pre-0272 NULL rows fall back to `cost_usd`. Set it with real headroom over a busy day (prod: `precis_daily_cost_ceiling` in `deploy/group_vars/all.yml`, 300.0 since 2026-11-01). Cadence work and zero-LLM compute mints are exempt (`workers/dispatch.py`). The per-todo/per-tree burn caps still sum nominal `cost_usd` — they bound discretionary burn, subscription quota included. |
| `PRECIS_CLAUDE_P_BILLED` | Whether this host's `claude -p` login is API-billed — decides `billed_usd` stamped on `transport='claude_p'` rows at log time (`route_log._billed_usd`) | `false` | Falsy (default) = OAuth subscription → `billed_usd = 0`; truthy → `billed_usd = cost_usd`. The `claude -p` json envelope cannot say how a call was paid, so the host declares it (deploy var `precis_claude_p_billed` in `deploy/group_vars/all.yml`, false since gr549279). Set true only where the claude login really bills per call. |
| `PRECIS_SUSPENDED_JOB_TYPES` | Operator hold: comma-separated job_types the claim path never claims (queued rows wait; in-flight rows finish) and the dispatcher/quest tick won't mint | *(empty)* | Deploy var `precis_suspended_job_types` (`deploy/group_vars/all.yml`); survives redeploys, resume = set `""` + redeploy. Used 2026-08-17 to suspend `autocatpath_seed,autocatpath_aggregate`. |
| `PRECIS_INCLUDE_JOB_TYPES` | Worker allowlist: comma-separated job_types this worker may claim fresh or reclaim when stale. A pass's own type list is intersected with it, and `PRECIS_SUSPENDED_JOB_TYPES` still subtracts. Rows the worker is already running keep polling | *(unset)*; unset, blank or commas-only means no restriction (it does not mean deny-all) | Set by hand in the worker's environment; no deploy variable renders it, so a redeploy of the unit does not carry it. Use it for a worker that should drain only the job types already ported to the copied database. |
| `PRECIS_BUDGET_DAILY_USD` | Global 24h **real-money** spend cap — call-site circuit breaker (`budget.breaker.gate_tier`, router.py) | `20.0` | Complementary, not competing: `budget.meter` deliberately excludes the OAuth transports (subscription quota, not a metered balance), so this cap sees only metered spend. It is the *money* cap; `PRECIS_DAILY_COST_CEILING` above is the *discretionary-burn* cap that includes subscription quota. Set it to the real intended dollar number. |
| `PRECIS_BUDGET_HOURLY_USD` | Global hourly cap (same breaker) | `5.0` | Set explicitly alongside the daily cap. |
| `PRECIS_BUDGET_CHEAP_MAX_USD` | Cheap/expensive band boundary | `0.02` | |
| `PRECIS_LOAD_CEILING` | Load-average gate for heavy passes | none (`cpu*1.5`) | Gates on *load-average* (CPU) — the wrong lever for RAM-driven (jetsam) pressure. |
| `PRECIS_STUCK_JOB_HOURS` | Sweeper stuck-job threshold — the lease-epoch reclaim work retired this for `ssh_node`/`claude_inproc`/`claude_docker` rows (they self-heal via lease/epoch/attempt-cap); it still backstops lease-less legacy rows and the `coordinator` executor (no reclaim path of its own). | `1.0` | |
| `PRECIS_MAX_JOB_ATTEMPTS` | Generalized crash-loop attempt cap (§H piece 3, `executors/_common.py`'s `poison_guard`) — shared by every `reclaim_stale_running` executor (`ssh_node`/`claude_inproc`/`claude_docker`). Only *expiry*-reason reclaims bump the counter; an *epoch* (redeploy-provably-replaced) reclaim never does. | `3` | |
| `PRECIS_WAKE_DEADLINE_HOURS` | Fallback child-deadlock deadline (§H piece 5, `executors/coordinator.py`) for a `children_done` park whose children declare NO `params.resources.wall_seconds` budget at all — `wake_runner` re-queues a past-deadline `waiting_children` parent "woken-degraded" instead of waiting on a wake condition an unschedulable child might never satisfy. | `6.0` | |
| `PRECIS_SUMMARIZE_CONCURRENCY` | LLM-summarize concurrency | `3` | Throttle down on a loaded host. |
| `PRECIS_SUMMARIZE_TIMEOUT` | LLM-summarize per-call timeout | `120.0` | |
| `PRECIS_MATERIALIZE_EMBED` | Cutover gate (`workers/materialize.py`) — the `materialize` cadence mints bounded `embed_batch` jobs above the backlog high-water mark. §F cycle b flipped this **default-ON**; `0` (or any non-truthy token) is the documented opt-out/rollback (pair with a manual `precis worker --only embed` on any node — the standing pass lost its rotation slot in `registry.py`). | **on** (unset ⇒ active) | The standing `embed` pass is manual-only — this IS the drain path. |
| `PRECIS_EMBED_BACKLOG_HIGH` | Unembedded-chunk backlog high-water mark above which `materialize` mints bounded `embed_batch` jobs; also the base of the 4× backlog-WARNING liveness line (`materialize.py`). | `500` | |
| `PRECIS_EMBED_BACKLOG_AGE_MINUTES` | Age trigger below the high-water (gr483036): when `0 < backlog <= PRECIS_EMBED_BACKLOG_HIGH` and the OLDEST eligible unembedded chunk has waited this long, `materialize` mints exactly one `embed_batch`. Bounds trickle-backlog wait without lowering the bulk threshold. `0` fires on any waiting backlog. | `30` | |
| `PRECIS_EMBED_BATCH_MAX_JOBS` | Max `embed_batch` jobs `materialize` mints in one tick (`min(ceil(backlog/limit), this)`). | `4` | |
| `PRECIS_EMBEDDER_SLOTS` | `embedder` `resource_slots` capacity override (`capability_probe.py`) — bypasses the `/readyz` probe entirely, same as `PRECIS_GPU_COUNT`/`PRECIS_PODMAN_SLOTS`. | `1` when `/readyz` answers, else `0` | Additive — advertises regardless of `PRECIS_MATERIALIZE_EMBED`; only consumed once a `requires={'embedder'}` job_type (`embed_batch`) actually claims. `/readyz` answers 200 both `loaded` and `idle`, so idle-unload never retracts the slot. |
| `PRECIS_EMBEDDER_IDLE_S` | Idle-unload window in seconds for a hand-run `precis serve-embeddings`. After this long with no `POST /embed`, the service releases the model weights and reloads them on the next request. `0` disables idle unloading. | `1800` | The deployed worker-owned embedder passes `--idle-s 0` and keeps the model resident. |
| `PRECIS_EMBEDDER_LOAD_DEADLINE_S` | Hard wall-clock deadline (seconds) on `BgeM3Embedder`'s model load (`embedder.py::_load_with_deadline`). A load that exceeds this deadline exits the process (`os._exit(1)`). | `600` | The worker restarts its embedder through admission after an exit. |
| `PRECIS_JOB_INPROC_LEASE_S` | Claim lease window (seconds) for the `job_inproc` executor (`workers/executors/job_inproc.py`) — must outlive the bounded work order. | `1800` | |
| `PRECIS_COORDINATOR_PASS_BUDGET_S` | Wall-clock budget (seconds) for one `job_coordinator` pass (`workers/executors/coordinator.py`) — the deadline rides each claimed job's `ctx.pass_deadline`; a cooperative dispatcher (`survey_extract` between chunks) checkpoints and Yields at the deadline, and the pass releases its un-started claims to `STATUS:yielded` so the next rotation resumes them (gr549215). | `120` | `<= 0` disables — the pre-gr549215 shape where one >70 min `survey_extract` held the whole rotation. |
| `PRECIS_INPROC_PASS_BUDGET_S` | Wall-clock refill budget (seconds) for one `job_claude_inproc` pass (`workers/executors/claude_inproc.py`) — the rolling pool keeps claiming into free slots until the queue is empty, the drain flag (`SIGTERM/SIGINT` → `liveness.drain_requested`) is set, or this deadline passes; then it stops claiming and joins the in-flight jobs (gr551639). | `120` | `<= 0` bounds the pass to its first fill (one pool's worth claimed, run, joined) — the pre-rolling one-batch shape. Default matches `PRECIS_COORDINATOR_PASS_BUDGET_S` — the pass holds the serial worker rotation, so a longer budget starves the other ref-passes. Deliberately no "unbounded": an unbounded refill loop can hold the worker rotation hostage for hours on a long queue. |
| `PRECIS_CHUNK_KEYWORDS_BATCH_SIZE` | Chunks claimed per `chunk_keywords` pass (`workers/chunk_keywords.py`) — the pass's own knob; the worker closure deliberately does NOT forward the shared `--batch-size` (default 32), which had made this knob dead code and capped a 1.6M-chunk backlog at ~43 chunks/h (gr549751). Same argparse-default trap as `PRECIS_TAPROOT_CHASE_TRIGGER_BATCH_SIZE` (gr454865). | `256` | Read live per pass, like the chase_trigger knob. |
| `PRECIS_CHUNK_KEYWORDS_MAX_SECONDS` | Wall-clock cap (seconds) inside the `chunk_keywords` single-runner advisory lock — the pass stops preparing/embedding new chunks past the deadline, so a big claim can't hold the fleet-wide lock for minutes; deferred chunks re-claim next pass. | `60` | `0` claims nothing — a parked drain that doesn't touch `service prio`. |

---

## 4. Models and LLM routing

Model IDs determine the default transport — a model bump is a
code change; env overrides exist for per-host divergence.

| Var | Controls | Code default | Notes |
|-----|----------|--------------|-------|
| `PRECIS_LLM_BASE_URL` / `PRECIS_LLM_API_KEY` | OSS endpoint + key (vault) | none | Used for hosted OpenAI-compatible rungs without a named profile. OpenRouter recipe: `PRECIS_LLM_BASE_URL=https://openrouter.ai/api/v1`; `PRECIS_LLM_API_KEY` is already vaulted — no seeding step needed. |
| `PRECIS_LLM_FAILOVER` | Wraps an OSS primary in the `FailoverProvider` claude-fallback ladder | `""` | Built (`router._failover_ladder`/`FailoverProvider`). Also covers a *saturated local slot*: a paused call does not fail outright: when rung 0 pins its own model and the chain has a next rung, the next rung runs with its own pinned model (stamped by where it ran; routed stays local) — intended capacity overflow, so a LOCAL-first chain's rung 1 will spend (breaker and window admission are re-checked for that rung); otherwise (single rung, or unpinned rung 0) it retries rung 0 at the hosted endpoint with the local-only alias remapped, but only when rung 0's transport actually has a hosted mode (`OPENAI_TOOLS`/`OPENAI_COMPAT` — reachable for `BIG`/`MEDIUM`/`FRONTIER` when their resolved model uses the OpenAI wire, or for any tier via an operator `llm.chain.<tier>` rung naming one explicitly); a tier with no such rung has no hosted escape and still backs off immediately. Off by default — real $ once a backend/base-url is configured. |
| `llm.op.<source>` (app_settings) | Per-operation override for an allow-listed source (`operations.LLM_OPERATIONS`): JSON `{"tier"?, "model"?, "chain"?, "quota_fallback"?}` | unset | Built. `chain` is a list of rung dicts in the exact `llm.chain.<tier>` grammar (same parser, same tools filter; optional per-rung `max_tokens` <int> lifts the local wire's 220 default for reasoning models; optional per-rung `timeout_s` <number>; optional per-rung `reasoning_effort` `low`/`medium`/`high`, sent on a `local` rung as the request body's `reasoning_effort`, e.g. to cut gpt-oss-120b's thinking tokens) that replaces the tier chain for that source only, e.g. a local-first `llm_summarize` (rung 0 `{"transport":"local","model":"glm-4.7-flash","placement":"local"}`, rung 1 the hosted cloud model) while the rest of `small` stays cloud. Malformed ⇒ warning + tier chain. Ignored for a non-allow-listed source. Op chains are not visible to `resolve_chain` consumers (the `/status` models panel, `planner_rung0_model`), which keep showing the tier chain. `quota_fallback` <bool> overrides the op's `OpDefault.quota_fallback` live: when the budget gate pauses a subscription-quota rung, the call lands on the chain's next non-subscription rung (re-gated on the resource it spends, capped per op per UTC day by `PRECIS_LLM_QUOTA_FALLBACK_DAILY_USD`) instead of pausing — the scheduled casts' escape. |
| `PRECIS_LLM_QUOTA_FALLBACK_DAILY_USD` | Per-op UTC-day USD cap on quota-fallback spend (`llm.quota_fallback_daily_usd`; `router._quota_fallback_capped`) | `5.0` | Bounds what one op's fallen-back calls may cost in a day — summed from `llm_call_log` rows stamped `features.quota_fallback`, excluding `placement='local'` (priced, not billed). At/over the cap the op stays quota-paused as before; `0` disables the fallback outright. **Soft cap:** spend is checked *before* each call, so two concurrent calls can each overshoot by about one call's cost. A served fallback row with NULL `cost_usd` still counts — at the `PRECIS_QUOTA_FALLBACK_UNPRICED_USD` estimate — so unmetered calls can't bypass the cap. Unreadable accounting (no store / failed query) also fails closed: the fallback stays disarmed. |
| `PRECIS_QUOTA_FALLBACK_UNPRICED_USD` | Per-call estimate charged to the quota-fallback UTC-day cap for a served fallback row whose `cost_usd` is NULL (`llm.quota_fallback_unpriced_usd`; `router._quota_fallback_spent_usd`) | `0.25` | Conservative, deliberately above a cheap OSS call so unmetered transports don't ride free. Refused/errored rows count nothing — a refused call spent nothing. |
| `PRECIS_IDEA_FEED_DAILY_USD` | Per-op UTC-day USD cap on the idea_feed novelty judge (`idea_feed.daily_usd`; `workers/idea_feed.py`) | `1.0` | One SMALL-tier batch call per lit fire; spend summed from `llm_call_log` rows with `source='idea_feed'` — the same accounting shape as the quota-fallback cap (`placement='local'` excluded, unpriced-served rows count the unpriced estimate, unreadable accounting fails closed). At/over the cap the pass skips the judge; `0` disables it outright. |
| `PRECIS_IDEA_FEED_ARXIV_CATEGORIES` | Comma-separated arXiv listing-RSS categories the daily `idea_feed` poll fetches (`idea_feed.arxiv_categories`) | `cs.AI,cs.CL,cs.IR,cs.LG,cond-mat.mes-hall,physics.chem-ph` | The picked source set matching the roadmap pillars (gr543714 spec). One feed GET per category per lit fire through the shared `arxiv` limiter row; `rss.arxiv.org/rss/<cat>`. |
| `PRECIS_LOCAL_SLOT_WAIT_S` | Bounded wait for a free local serving slot before `local_serving.acquire` returns `paused` (which the router turns into the next-rung/cloud overflow) | `10` | Each attempt also spills to every other LAN-routable `served_by` host for the model when the local row is full. `0` restores the pre-2026-10-14 immediate pause. |
| `PRECIS_MODEL_OPUS` | FRONTIER model id | `claude-opus-5-5` | |
| `PRECIS_MODEL_SONNET` | BIG model id | `claude-sonnet-5-5` | |
| `PRECIS_MODEL_HAIKU` | MEDIUM model id | `claude-haiku-5-5` | |
| `PRECIS_LOCAL_BIG_MODEL` | ~~LOCAL_BIG tier alias~~ **RETIRED** | `qwen-heavy` | ADR 0066 Phase C deleted the `LOCAL_BIG` tier and its `_TIER_MODEL` row — nothing in `src/` reads this var anymore. Safe to drop from any host env. |
| `PRECIS_SUMMARIZE_MODEL` | Summarize LLM alias | `summarizer` | |
| `PRECIS_SLULLAMA_ENDPOINT` / `_MODEL` / `_MODEL_ID` / `_HOST` / `_MAX_PARALLEL` | Static `llm` card for a Slurm-HPC cluster's Ollama endpoint, tunnelled to loopback (`llm_catalog.seed_slullama_card`; CLI `precis llm seed --slullama`) | endpoint `http://127.0.0.1:11435/v1`, model_id `qwen-hpc`, host: none (`--host`/`_HOST`, else the `cluster.gateway_host` setting, else `ValueError`), max_parallel `3` | `served_by` entry stamped `source="static"` — shielded from `workers/llm_serving.py::advertise_local_llm`'s per-heartbeat auto-discovery prune (never poll the tunnel; it'd keep the GPU node awake). Which chain rung (if any) routes here is a separate concern — me695656. |
| `PRECIS_GATEWAY_HOST` (setting `cluster.gateway_host`) | Name of the gateway host: the node running the agent-profile worker, the web/MCP gateway and the loopback SMALL model server | unset | The deploy sets it from the inventory `gateway_host` (precis_web migrate step). Unset fails closed: `sandbox_run` refuses every target, the SMALL drain bands do not mint, the `dream_agent`/`anki_sync` cadences run on no host, `seed_slullama_card` needs an explicit host. |
| `PRECIS_SMALL_DRAIN_TARGET_NODE` | `params.target_node` pin of the SMALL derived-drain jobs (`workers/materialize.py::_band_target_node`) | unset: `cluster.gateway_host` | Set but empty mints unpinned jobs; neither env nor setting: the SMALL bands skip minting and warn once per process. Must match that host's `PRECIS_NODE` claim identity. |
| Per-pass model overrides | `PRECIS_FIXER_CLAUDE_MODEL` (`claude-sonnet-5-5`), `PRECIS_FIX_CLAUDE_MODEL`, `PRECIS_{CLASSIFY,PAPER_GLOSSARY,STRUCTURAL,DEEP_REVIEW,STRUCTURE_PROPOSE,CAD_PROPOSE,CAD_DISCUSS,DREAM_AGENT,FIGURE,MERMAID,BRIEFING,MEDITATION,READING_BRIEF,CARD_FORGE,FOLLOWUP,STUB_RANK_LLM}_MODEL` | mostly none ⇒ tier resolver | Unset ⇒ each falls to its tier default. Set only to pin a specific pass. `PRECIS_STUB_RANK_LLM_MODEL` pins the `stub_rank` pass's Tier-2 band client (SMALL tier); see §9. |
| `PRECIS_EMBEDDER` | `mock`/`bge-m3`/`remote` | `mock` (config) / `bge-m3` (worker) | `remote` points at a `serve-embeddings` endpoint (`PRECIS_EMBEDDER_URL`, §8); workers can also pass this via CLI args. |
| `PRECIS_EMBEDDER_BACKEND` | serve-embeddings backend | `bge-m3` | |

---

## 5. Compute routing, nodes & container images

The compute-lane env (node identity, images, container commands, NFS
roots) lives with the node that owns the capability — topology:
[`deploy/README.md`](../../deploy/README.md).

| Var | Controls | Notes |
|-----|----------|-------|
| `PRECIS_NODE` | Worker node identity (SSH pinning) | Required for the derived-job SSH lane. |
| `PRECIS_DFT_NODE` / `PRECIS_DFT_IMAGE` / `PRECIS_DFT_CONTAINER_CMD` / `PRECIS_DFT_NFS_ROOT` | DFT relax lane | |
| `PRECIS_CHEM_ROUTE_NODE` / `PRECIS_CHEM_CONTAINER_CMD` / `PRECIS_CHEM_MODELS_DIR` / `PRECIS_CHEM_NFS_ROOT` | Chem route lane | Kind surface (`PRECIS_CHEM_ENABLED`, §1) and compute node are deliberately decoupled. |
| `PRECIS_FOLD_NODE` / `PRECIS_FOLD_IMAGE` / `PRECIS_FOLD_MODELS_DIR` / `PRECIS_FOLD_CONTAINER_CMD` / `PRECIS_FOLD_NFS_ROOT` / `PRECIS_FOLD_XLA_CACHE` / `PRECIS_FOLD_MEM_LIMIT` | AlphaFold3 lane | |
| `PRECIS_TTS_IMAGE` / `PRECIS_TTS_CONTAINER_CMD` / `PRECIS_TTS_SCRATCH` / `PRECIS_PODCAST_DIR` / `PRECIS_BRIEFING_AUDIO_VOICE` / `PRECIS_BRIEFING_AUDIO_LANG` | TTS render lane | Kokoro is baked into the TTS image; the image deploys separately from `scripts/deploy`. |
| `PRECIS_SANDBOX_HOSTS` / `PRECIS_SANDBOX_IMAGE` / `PRECIS_SANDBOX_*` limits | Sandbox-run resource caps | Set on the sandbox hosts when lighting the `job_claude_docker` lane (§1). |
| `PRECIS_SANDBOX_MEMORY_RESERVE` | Per-container memory ceiling for the sandbox lane (gr764816): the lane's `container_reserve` from the host memory budget, which the executor clamps every container at — including a memory-kill retry's bumped `meta.footprint_req` | Deploy-rendered: play 35 writes it from the host's memory plan (`host_memory_plan`), never set by hand. Applies to job and dependency staging containers, including explicit `PRECIS_SANDBOX_MEMORY` pins. When unset, the executor uses the operator pin or its 8g default with footprint-based retry sizing. |
| `PRECIS_SANDBOX_ARTIFACT_ROOT` | Sandbox-run harvest's content-addressed tarball store root (see `workers/executors/_sandbox_harvest.py`; default `~/work`, tarball lands under `<root>/sandbox-artifacts/<sha256>.tar.gz`) | Point at the shared NAS mount (mirrors `PRECIS_CORPUS_DIR`, ADR 0029) when activating the sandbox lane. | <!-- home-path: allow — literal default value -->
| `PRECIS_JOB_ARTIFACT_ROOT` | Compute-job artifact store root (see `store/job_artifacts.py`, gr543776; default `~/work`, files land under `<root>/job-artifacts/<job_id>/<name>`) | Point at the shared NAS mount on compute nodes. A root that does not exist or refuses the write falls back to the spool — an absent mountpoint is never mkdir'd over. | <!-- home-path: allow — literal default value -->
| `PRECIS_JOB_ARTIFACT_SPOOL` | Local spool for artifacts written while `PRECIS_JOB_ARTIFACT_ROOT` is unavailable (default `~/.cache/precis/job-artifacts-spool`); the job's cleanup step moves them to the root | | <!-- home-path: allow — literal default value -->
| `PRECIS_SANDBOX_READ_MCP` | Ops capability flag for `precis_access:read` — a `mode:script` job's per-run, token'd, read-only MCP on a unix socket. `sandbox_run.semantic_rejection` fails closed without it. | |
| `PRECIS_MCP_TOKEN` | Bearer token `precis serve --transport sse\|streamable-http` requires (or `--token`) when the `install` class is accepted (`PRECIS_MCP_CREDENTIAL_CLASSES`, default) — the network-transport gate `_install_token_auth` checks. Read by the shared session server `precis-mcp-http` (set by its ensure script) and by `precis.mcp_supervisor`, which resolves it from the environment or the mounted secrets directory. The default `--probe auto` sends the token when it resolves. With no token, `auto` deliberately falls back to the auth-free any-answer probe, including for container supervisors, so a silent HTTP listener can still be detected. An HTTP 401 counts as alive. With no token, only `--no-liveness` or an explicit `--probe token` leaves the probe off. `--transport stdio` never reads it. | The per-run `precis_access:read` child gets a fresh token per launch through this var in its own env; the daemon's value is stripped first. Client side (gr515184): the `~/.claude.json` entry's bearer header is the `${PRECIS_MCP_TOKEN}` env reference, so `claude` sessions need this var exported — `scripts/mcp-token-env` fills it from the token file at launch. |
| `PRECIS_MCP_CREDENTIAL_CLASSES` | Which bearer classes a network-transport MCP gate accepts: any of `install`, `slice`, `personal`, `capability`, `oauth`, separated by commas and/or whitespace, case-insensitive. Unset or blank means all five. A credential of a class that is not accepted gets the ordinary 401 with the OAuth challenge, identical to a wrong token, with no lookup for that class; without `oauth` the gate serves no OAuth discovery or challenge. The token (`PRECIS_MCP_TOKEN`) is read only when `install` is accepted. Startup raises `ValueError` for an unknown name, and when no accepted class can authenticate under the current configuration (install needs a token, slice the slice dir, oauth an OAuth configuration plus a store plus streamable-http, personal/capability a store plus streamable-http). The web app reads it too: where `personal` / `capability` is not accepted, `/account` does not mint those tokens (404) and hides the form; the podcast feed link is unaffected. Parser: `mcp_identity.credential_classes`. | The deploy role sets `oauth` on the public daemon and the web daemon (`precis_mcp_public_credential_classes`); the shared session server leaves it unset, and the per-run sandbox read MCP child is pinned to `install`. |
| `PRECIS_MCP_TOKEN_FILE` | Client-side bearer token file `scripts/mcp-token-env`, `scripts/mcp-token-check` and `wt-mcp claude` read (default `~/.config/precis/token`, mode 600, ansible-managed); falls back to `~/.secrets/pw/PRECIS_MCP_TOKEN` | |
| `PRECIS_CHECKOUT_WATCHDOG` | Path of a source checkout whose resolved HEAD the server watches every 5 s; on a move it drains in-flight calls and exits 0 so the next server runs the new code (`install_watchdog`). | Unset = off (every caller but the shared session server). Under `precis.mcp_supervisor` the exit replaces only the child process — the port stays bound. |
| `PRECIS_MCP_DRAIN_TIMEOUT_S` | Upper bound on how long a watchdog exit waits for in-flight tool calls | 120 s. The drain latches a high-water ticket, so a busy server still exits (gr457887). |
| `PRECIS_MCP_TOOL_CONCURRENCY` | Tool-dispatch worker threads, and so the DB-pool sizing, of one `precis serve` | Default 4; the shared session server runs 12. Bad input falls back to the default. |

---

## 6. Paths, roots & binaries

| Var | Controls | Notes |
|-----|----------|-------|
| `PRECIS_DATABASE_URL` | Postgres DSN | Pooled access goes through pgbouncer; LISTEN/NOTIFY needs a direct connection (`PRECIS_NOTIFY_DATABASE_URL`, used by asa-bot). |
| `PRECIS_CORPUS_DIR` | Ingested-PDF corpus root | Per-host corpus, resolved by `corpus_reconcile`. NAS paths differ by OS. |
| `PRECIS_WATCH_INBOX` | Inbox ingest dir | Multiple hosts watching one shared inbox is supported (race handled). |
| `PRECIS_PATENT_RAW_ROOT` | Patent raw store | Config-defaulted path — no longer the `patent` kind gate (see §1 kind-gating note). |
| `PRECIS_STRUCT_BUNDLE_DIR` | MOF bundle indexes (`<dir>/<source>.json`) that `get {"path": "structure/get", "source": "qmof", "config_id": "…"}` (or `"source": "core-mof"`) reads one record through | Default `~/.cache/precis/struct-bundles`. Point it at the NAS dir the bundle was downloaded to; `precis structure index-bundle <source> <bundle>` writes the index there. Missing index → the get refuses with that command. |
| `PRECIS_ROOT` | md/plaintext/tex root (gates trio) | Unset ⇒ the file-trio kinds are hidden. Set it for file-backed notes. |
| `PRECIS_PYTHON_ROOTS` | python-kind repos | Comma-separated `alias:/path` roots; overrides directory-discovered aliases. With no valid roots from either Python setting, the kind is hidden. |
| `PRECIS_PYTHON_REPOS_DIR` | Directory of Python repositories | Immediate children with a `.git` directory or file become roots under their directory names. Mount the directory and its repos into the server. Discovered repos skip eager boot indexing; navigation indexes them as needed. |
| `PRECIS_PODCAST_DIR` / `PRECIS_PODCAST_BASE_URL` | Podcast output + feed URL | |
| `PRECIS_CLAUDE_BIN` / `PRECIS_MCP_CONFIG` | claude CLI + MCP config for spawned agents | Agentic passes need them. |
| `PRECIS_CHAT_MCP_CONFIG` | Path to the rendered MCP config for Ask chat on the web host | The web startup preflight warns when the path is unset or does not name a file. |

---

## 7. Secrets / credentials

Per ADR 0055, API keys are **not** env vars on any daemon — they
resolve from the DB `vault.secrets` table (`get_secret()`). AnkiWeb
credentials are per web user (`precis.anki.creds`, set on `/account`,
colon-suffixed vault names — never an env var). The one still set as
env is `PRECIS_UNPAYWALL_EMAIL`.

| Var | Resolves via | Notes |
|-----|--------------|-------|
| `PRECIS_LLM_API_KEY`, `PRECIS_CORE_API_KEY`, `PRECIS_ELSEVIER_API_KEY`, `PRECIS_WILEY_TDM_TOKEN`, `PRECIS_OPENALEX_CONTENT_KEY`, `PRECIS_EPO_KEY`, `PRECIS_SUMMARIZE_LLM_KEY` | DB vault | Off-env is the ADR-0055 posture. |
| `PRECIS_MP_API_KEY` | DB vault (process env first) | Materials Project key for the `pourbaix_bulk` job's Pourbaix entry fetch and for `get {"path": "structure/get", "id": "mp-<n>", "source": "materials-project"}`. Unset → the job fails `failure_class=config`, the lookup refuses with `next=`; never a silent result. |
| `PRECIS_CATHUB_API_KEY` | DB vault (process env first) | Catalysis-Hub key, sent as `X-API-Key` on `structure` `source='catalysis-hub'` fetches. Optional: unset → keyless request; a 401/403 refuses with `next=`. |
| `PRECIS_SECRETS_FILE_DIR` | file fallback (`~/.secrets/pw`) | Local-dev fallback; the vault wins when both resolve. |
| `PRECIS_WEB_BASE_URL` | DB vault (env/file override) | Public precis_web origin minted file links (`page_image`/`pdf_link`/upload doors) are joined onto. Unset → `pdf_link`/`pdf_upload_link` refuse naming it (gr681313); `page_image` still answers path-only; a KNOWN_SECRETS entry tracks presence on /secrets. |
| `PRECIS_CROSSREF_MAILTO` / `PRECIS_UNPAYWALL_EMAIL` / `PRECIS_WIKIPEDIA_UA` | polite-pool identity | Low-risk. |

---

## 8. Endpoints, targets & ops

| Var | Controls | Notes |
|-----|----------|-------|
| `PRECIS_OPS_ALERT_TARGET` | Critical-alert Discord push target | Default-unset is **silent** — critical nursery/quota alerts merge dark without it (CLAUDE.md warns). Set it. |
| `PRECIS_DEADMAN_PING_URL` | §D external dead-man's-switch (`workers/health_digest.py`) — a healthchecks.io-style GET target, pinged hourly via `safe_fetch.safe_get` after every successful digest eval | The one signal that survives a *total* fleet/DB outage; everything else in the liveness net is DB-mediated and can't self-report that case. Provisioning: `docs/runbooks/dead-mans-switch.md`. |
| `PRECIS_DEADMAN_ALLOW_PRIVATE` | Opt-in to allow a private/loopback/LAN `PRECIS_DEADMAN_PING_URL` target (a self-hosted check) — the default SSRF guard blocks that range, since it's built for agent-supplied URLs, not this operator-set constant | Set to `"1"` only alongside a LAN `PRECIS_DEADMAN_PING_URL` — see `docs/runbooks/dead-mans-switch.md` § "LAN / self-hosted targets". |
| `PRECIS_FIXER_DISCORD_WEBHOOK` / `PRECIS_FIXER_READYZ_URL` | Fixer push + readiness | Fixer-side vars — set where the fixer runs, not on cluster daemons. |
| `PRECIS_EMBEDDER_URL` | Remote embedder endpoint | Pairs with `PRECIS_EMBEDDER=remote` (§4); typically a loopback `serve-embeddings`. |
| `PRECIS_ASKCOS_URL` | ASKCOS chem endpoint | Chem route uses the container lane by default; only needed for an ASKCOS HTTP instance. |
| `PRECIS_SCHEMA_GATE` | Startup schema-gate mode (`store/migrate.py::check_schema_at_startup`, setting `schema.gate`): `refuse` (default) exits non-zero while migrations are pending, `warn` logs one loud line and boots, `off` skips the check (same as `PRECIS_SKIP_SCHEMA_CHECK=1`) | `warn` is for read-mostly clients of a DB another host migrates — the session MCP (`deploy/mcp-http/`) sets it so a deploy window can't leave sessions without the MCP. `PRECIS_AUTO_MIGRATE=1` still wins over `warn`. `precis-status` shows the ledger drift as `schema_state`. Read before the settings store binds — effectively env-only. An invalid value is a boot error. |
| `PRECIS_AUTO_MIGRATE` | Startup self-migrate (setting `schema.auto_migrate`; `--migrate` on `serve`/`web`/`worker` wins outright) — daemons apply pending migrations at boot under advisory lock `AUTO_MIGRATE_LOCK_KEY` (300 s wait, then refuse) instead of the `refuse` gate exiting | Off by default except the docker image, which defaults it on for `precis …` argv (`docker/docker-entrypoint.sh`) — a `pip install -U`'d container has no orchestrator running `precis migrate`. The cluster deliberately leaves it off: `roles/precis_web` runs `precis migrate` before daemon restarts (the 0077/0078 db-thrash lesson). Effectively env-only, like `schema.gate`. |
| `PRECIS_SKIP_SCHEMA_CHECK` | Legacy spelling of `PRECIS_SCHEMA_GATE=off` — bypasses the startup check with a loud warning | Env-only by design: a DB-resident flag would be unreadable exactly when the DB is the problem. Emergency/read-only-diagnosis escape hatch, not for running services. |

---

## 9. Tuning knobs

Override only with a measured reason (see
[`thresholds.md`](../conventions/thresholds.md)).

`PRECIS_DB_CONNECT_RETRY_SECONDS` (30), `PRECIS_EMBEDDER_TIMEOUT` (300 —
raised from 30 2026-08-10, embedder-wedge-hardening.md §5: a CPU-host
embed batch can legitimately run past 30s, and a client timeout shorter
than that hangs up on a still-computing batch, amplifying retries),
`PRECIS_EMBEDDER_MAX_RETRIES` (5/3), `PRECIS_EMBEDDER_MAX_INFLIGHT` (4),
`PRECIS_EMBEDDER_INTERACTIVE_TIMEOUT` (15) /
`PRECIS_EMBEDDER_INTERACTIVE_MAX_RETRIES` (1) — the *request-path* pair,
used only by `runtime/factory.py::build_runtime` (MCP server, precis_web,
CLI tool paths); workers keep the patient pair above via
`cli/worker.py::_resolve_embedder`. Split in response to gripe 244419: the
patient budget's ~1800s worst case, taken on a thread FastMCP allocates
per sync verb call, exhausts anyio's default 40-thread limiter and wedges
the whole server. The 15s timeout allows for a cold lazy reload on a
hand-run embedder with idle unloading enabled (bge-m3 ~7s). A failed query
embed degrades to lexical-only by design (`utils/embed_query.py`).
`PRECIS_EMBEDDER_INTERACTIVE_MAX_CONCURRENCY` (4) — the bulkhead half of
the same fix (`embedder.py::BoundedConcurrencyEmbedder`): the timeout
bounds how *long* one embed parks an anyio thread, this bounds how *many*
park at once. Past the ceiling an embed is **shed**, not queued (queueing
would hold the thread the bulkhead protects), raising `Upstream` — which
every request-path site already degrades on, and which `runtime/search.py`
surfaces as a "degraded to lexical-only" hint so a shed call isn't misread
as "no matches". 4 of anyio's 40 leaves ~90% of the pool for verbs that
never touch the embedder, and matches the service's own
`PRECIS_EMBEDDER_MAX_INFLIGHT`. Workers are deliberately unwrapped, as
are bulk CLI passes via `build_runtime(interactive=False)`.
`PRECIS_INPROC_CONCURRENCY` (1),
`PRECIS_CLUSTER_INTERVAL_HOURS` (20), good-search knobs
(`PRECIS_GOOD_SEARCH_*` — heartbeat 180, deadline 1200, slices 30, pool
100, per-paper 3, max-children 4), quest allocator
(`PRECIS_QUEST_EWMA_ALPHA` 0.3, `PRECIS_QUEST_EXPLORE` 0.15,
`PRECIS_QUEST_COOL_AFTER_TICKS` 12, `PRECIS_QUEST_FRONTIER_REVIEW_EVERY`
5, `PRECIS_QUEST_STALL_TICKS` 4), reading/mastery
(`PRECIS_MASTERY_THRESHOLD`, `PRECIS_READING_CARDS_PER_DAY` 5,
`PRECIS_READING_DUE_REVIEW_LIMIT` 100 own due cards to pause intake,
`PRECIS_CARD_REWORK_MIN_DAYS`, `PRECIS_CARD_REWORK_STREAK_CAP` 3), figure
/ mermaid / cad limits (`PRECIS_FIGURE_MAX_TURNS` 20, `PRECIS_*_MAX_USD`,
`PRECIS_*_TIMEOUT_S`), sweeper retention
(`PRECIS_TRANSCRIPT_RETENTION_DAYS`, `PRECIS_AGENTLOG_RETENTION_DAYS`,
`PRECIS_LLM_LOG_RETENTION_DAYS`, `PRECIS_KIND_PROVIDER_RETENTION_DAYS`
30 — prunes `kind_provider` boot-roster rows a still-live process keeps
refreshing, so only genuinely-gone identities age out), autoskill
(`PRECIS_AUTOSKILL` on by default, `=off` stops the router injecting the
skills/memories similar past sessions used and restores the planner /
quest-tick bimodal skill call; `PRECIS_AUTOSKILL_HOLDOUT` 0.05 — fraction
of calls recorded with no block as the control group), reconcile refresh
windows
(`PRECIS_PAPER_RECONCILE_REFRESH_HOURS`,
`PRECIS_CORPUS_RECONCILE_REFRESH_HOURS`), the log-handler batching
(`PRECIS_LOG_MAX_BUFFER` 50, `PRECIS_LOG_MAX_INTERVAL_SECONDS` 5), and
`stub_rank`'s Tier-2 LLM band (`PRECIS_STUB_RANK_BAND_LO` 0.30 /
`PRECIS_STUB_RANK_BAND_HI` 0.70 — the "uncertain middle" percentile
window the LLM judges; `PRECIS_STUB_RANK_LLM_BATCH` 25 — max LLM calls
per pass, the cost guard; `0` disables step (d) entirely; model override
`PRECIS_STUB_RANK_LLM_MODEL`, §4).

Gotcha: `PRECIS_QUEST_WEEKLY_CHARS` (no default) **must** be set before
flipping `PRECIS_QUEST_LOOP_ENABLED` — the meter is character-count, not
dollars (gr162594: the quest lane never reports a $ cost).

---

Search traces: `PRECIS_SEARCH_TRACE_RETENTION_DAYS` (60) is the separate
positive-integer retention window for agentlog `meta.trace='search'`
rows; invalid values fall back to 60. The same sweeper GC physically
deletes expired traces, independently of ordinary logs' 30-day soft
retirement. `PRECIS_SEARCH_TRACES` defaults on;
`0`/`off`/`false`/`no` disables the best-effort single-INSERT trace on each
search. Traces keep at most 50 pre-cut candidates plus `candidates_total`,
and at most 500 query characters plus the original `q_len`. Pool acquisition
waits at most 50 ms; saturation skips the best-effort trace write.
Traces have no chunks, embeddings, summaries or keywords; default agentlog
listings and searches omit them.

Hybrid search cut (`store/_search_cut.py`): `PRECIS_SEARCH_GAP_CUT`
(default 0.15, provisional — see the module's calibration note) overrides
the shared gap delta; the keep boundary is best candidate distance plus
delta, capped at the 0.65 corpus floor. Non-numeric, non-finite or
negative values fall back to 0.15. `PRECIS_SEARCH_FIXED_FLOORS=1`
restores the old per-kind floors for one release (exactly `1` enables).

## 10. Tier-3 IPC & build stamps (not configuration)

- **Per-invocation IPC** (a parent sets them per child; never
  "configure" these): `PRECIS_CURRENT_TODO`, `PRECIS_WORKSPACE`,
  `PRECIS_CURRENT_MODEL`, `PRECIS_CURRENT_AGENTLOG`,
  `PRECIS_CURRENT_SOURCE` (producing job → `tool_calls.source`;
  see `docs/conventions/env-vars.md` for the container allowlist),
  `PRECIS_WRITER_MODEL` (calling agent's model label →
  `revisions.writer` `model_source='env'`, lowest precedence;
  `filing_origin.writer_stamp`), `PRECIS_SOURCE`
  (`precis-worker`/`web:reto`/…), `PRECIS_PROCESS`, `PRECIS_HOST_NAME`,
  `PRECIS_CONV_READ_SCOPE` (scoped-surface bridge → bound conv slug;
  read-scope for `kind='conv'`, enforced by `handlers/conversation.py`).
- **Build/provenance stamps** (baked into the image, surfaced in
  `/status`): `PRECIS_GIT_SHA`, `PRECIS_GIT_SHA_SHORT`,
  `PRECIS_GIT_BRANCH`, `PRECIS_GIT_DIRTY`, `PRECIS_GIT_LAST_TAG`,
  `PRECIS_GIT_DESCRIBE`, `PRECIS_BUILD_TIME`, `PRECIS_BUILD_HOST`,
  `PRECIS_BUILD_USER`. Not tunable.
