# Codebase orientation — the shape of precis

> **Altitude: orientation.** Read this *first* to build the mental model,
> then drop to reference. This file holds **invariants and seams** — the
> shape that survives refactors — NOT present-state status (that's
> the owning package's `__init__.py` docstring) and NOT rationale (also the
> owning package's docstring too). If a line here reads like "the current status of X,"
> it's in the wrong file. **Keep true:** update in the same commit that
> changes the *shape*; terse per `docs/conventions/llm-facing-prose.md`.
>
> **Reader:** an agent (or human) about to *edit this repo*. Internals —
> table names, worker names, ADR numbers — are the payload here; name them.
> Freshness is `git log docs/codebase.md` — no stamp to bump.

## What precis is

A **dark factory for research**: it ingests literature (papers, patents,
books), builds a queryable knowledge substrate, and runs perpetual
agent-driven work over it across a small Mac/Linux cluster. The repo *is*
an MCP server — `precis serve` exposes four tools (`get`, `search`, `create`,
`destroy`) over ~50 content kinds, each operation a `<kind>/<verb>` path;
cluster agents operate the product through those tools. (That product
surface is **not** a dev aid for this repo — see the "Two surfaces" note in
`CLAUDE.md`.)

## The data model in one picture

Everything is one Postgres DB (pgvector). Two ideas carry the whole model:

- **`refs` — one row per thing, discriminated by `kind`.** `todo`, `paper`,
  `patent`, `draft`, `quest`, `llm`, `gripe`, `concept`, `machine`, …
  (~50 kinds). A
  kind is a *handler* (`src/precis/handlers/`), not a table. The primary
  key is **`ref_id`** (`bigint`); every satellite table FKs to it, so
  grepping `ref_id` floods — the concept's home is this bullet and
  `docs/reference/schema.md`, not the hit list. Relations
  between refs are typed **links** (`link` verb; e.g. reparenting via a
  reserved `parent` relation; `requested`→job) — not
  raw foreign-key columns. An edge's *why* rides `links.meta.reason`; a
  `considered` edge (scope memory/quest → a judged candidate source)
  carries a verdict block instead, and every judgment also lands an
  append-only `considerations` row (`store/_consideration_ops.py`) — the
  edge shows the latest verdict, the table keeps them all. The links table
  refuses cycles across `blocked-by` and inverse `blocks` edges, including
  dependencies between different kinds.
- **Identifier storage** adds registered alias namespaces and optional
  unique codes to the ref model. Registration and backfill are separate
  from the schema migration.
- **Anchors** record immutable text, code or structured-ref observations with
  a separate current resolution. Measures and finding evidence link to text
  anchors. The Python kind resolves code anchors across indexed files and
  keeps earlier `an<N>` citations readable through the alias ledger.
  See [anchors](reference/anchors.md).
- **`chunks` — the body text, append-only.** Body rows (`ord >= 0`) are
  **never mutated in place**; only `ord < 0` card variants may be
  DELETE+INSERTed by a registered synthesis pass. Derived data cascades off
  chunks and must stay consistent with them: `chunk_embeddings` (bge-m3,
  **NULL at ingest** — worker-filled), `chunk_summaries`, and
  `chunks.keywords` (KeyBERT, F20). To "update" a chunk's text you DELETE +
  INSERT so that cascade re-runs — an in-place UPDATE strands the derived
  rows. This is the single most load-bearing invariant in the codebase.
  A merge's body move re-mints every `chunk_id`, so it writes
  `chunk_supersede` (old → new) for `resolve_handle`/`fetch_chunks` to
  follow — a pinned `pc<old>` redirects like a merged record handle
  (gr690836). (Body-less stubs have no chunks to cascade from; the
  `stub_rank` pass embeds title+abstract into `ref_embeddings`, keyed on
  `refs`, to rank the acquisition queue via `refs.prio` — 1=hottest.)

Web, Wikipedia, YouTube and all Sonar tiers use versioned cache refs.
Query lookups resolve the current result. Each snapshot keeps its own ref,
slug and chunk addresses so repeat fetches preserve existing citations.

Schema evolves **forward-only** (dual-track baseline; see `store/migrate.py`): new
`migrations/NNNN_<slug>.sql`, never edit a sealed file; a fresh DB loads the
`migrations/baseline/schema.sql` snapshot then applies the tail.
`store/migrate.py::check_schema_at_startup` gates every long-running
entrypoint (serve/web/worker/ingest-watch/alertmanager). The Alertmanager
receiver checks on first database use so HTTP and the shared spool remain
available during a database outage.
`PRECIS_SCHEMA_GATE` picks the mode: `refuse` on pending migrations
(default), `warn` for read-mostly clients of a DB another host migrates
(the session MCP sets it), `off`; warn-and-continue when the DB is
*ahead*, self-heal under `PRECIS_AUTO_MIGRATE` (advisory lock
`AUTO_MIGRATE_LOCK_KEY`), `PRECIS_SKIP_SCHEMA_CHECK` is the emergency
bypass.

`precis.port` copies a stopped 9.0 installation into dispatch `core` tables.
`precis port check|run|status` drives numbered, checksummed SQL transactions;
the `port` schema records progress and maps old piece, link and tag ids.
The source tables stay untouched. Subsequent service boots read the copy ledger
and serve content only through selected core handlers; other content kinds
are unavailable until their handler uses core.
Later steps attach logs and blobs, then copy derived results and module
state without scheduling work; vector index calls are reported for later use.
Column dispositions and copy checks are in [port copy](reference/port-copy.md).
Once `core.record` exists, `precis migrate` advances dispatch and host modules
after the old migrations. Both paths refresh the service grants on `core` and `job`.

`precis.content` registers memory and its graph vocabulary with dispatch's
migration runner, and binds request identities and the installation embedder to
`Content`. Existing handlers still use the store. Tests opt into both layouts
on the existing disposable clone with `content_db` or `content`; helpers live
in `precis.testing.content`.

`precis.content.handler.ContentHandler` composes transactional read, put and
edit doors through `Content`, with shared rendering at full, summary, keyword
and fisheye levels. Kind subclasses declare their type and writable data keys;
the caller supplies a connection pool and trusted request identity resolvers.
`precis.content.registry` finds the core kinds as the modules of
`precis.content.kinds` and the `precis.content_kinds` entry points; no file
lists them (`docs/conventions/kind-enablement.md`, "Core kinds are discovered").
`PRECIS_CORE_KINDS=memory` selects `precis.content.kinds.memory.MemoryHandler` at boot
and lazy sibling construction. On an uncopied database the default empty
setting keeps the old handler. After a completed copy it leaves memory
unavailable, and `KindSpec.uses_legacy_content` closes other old-table handlers.
Typed MCP registration uses the same predicate to select generated Content
wrappers beside the legacy wrappers; each exposes only its handler's arguments.
Opted-in calls keep Content's handles and argument vocabulary and skip legacy
ref resolution, read stamps, mentions and trust footers. Actor attribution
shares the runtime's request resolver; the reading login maps to its account's
actor slug, with no runtime group-membership scope. Session default tags still
merge on creation. Cross-kind search merges Content hits with legacy hits using
producer-owned tag and link projections. Bare numeric IDs first probe Content
without attention. The MCP host normalizes registered handle prefixes and
schemes before scoped authorization. Mixed gets preserve caller order and
share a visited set. The default fisheye reserves full foci, then includes one
hop of unique neighbors and the readable log window. A full read returns the
focus alone. Mounted modules can participate in mixed searches, with explicit
opt-in for conversations. External document acquisition uses the fetch action
and an identified owner with PRECIS_ALLOW_FETCH=1. Paid sources also require
PRECIS_ALLOW_SPEND=1. A mounted Python navigator can link a visible note or
task to a code observation via the handler transaction. On a copied database untyped reads and searches use only selected
core handlers, before any legacy normalization or fallback. Cross-layout
links refuse. Runtime counts use Content for opted-in
kinds; unavailable aggregate inventories name their omission. The memory
index/hook and cross-kind helpers use the handler's structured records, edges
and search pages with the same request identity; record readers display the
get door and system digests use put_system.
The doors hold no access check of their own: `precis.content.gate` is the one
pipeline they and the runtime's routing ask. It decides which dispatcher owns a
call (a private kind named anywhere in it wins over every layout branch), what
a run that may not write still files, which records a door may use or render
beside the one asked for (each judged as its own get would be, from rows
already read), and which tag changes a kind's declared rules refuse. A kind
declares its gates on its handler class. Until the new layout enforces
`user_secret:<handle>`, `check_write` refuses adding it for every caller,
the system writer included, and every kind's tag rules carry the refusal
(`precis.content.user_secret`, gr8888969).
`precis.content.stood_down` gates legacy maintenance before either layout is
accessed; shared garden and enrichment queues pause while memory uses core.

`get {"path": "schema/get"}` browses the deployed public catalog. Relation definitions
link both directions of foreign keys. Separate views report aggregate
statistics and count top-level keys for a selected JSONB column.

## The lifecycle, end to end

Private study activity is a non-ref exception to the corpus model:
`precis.learning` stores owner-keyed settings, append-only self-reports,
study answers and synced Anki review timestamps in dedicated tables, outside chunks, embeddings and public graph
search. `user_context` binds stable authenticated account IDs; `mcp_identity`
stores revocable per-user bearer digests. Each `web_users` account points
(via `web_user_key_memory`) to one key-memory ref shared by its MCP grants and
tokens. The authenticated `/settings` editor uses the same ref, startup
instruction and audited body-write path. The `learning` handler and web page
share the study activity store. `runtime.private` routes the kinds in the `private_kinds`
registry (learning and gtd today) around shared payload ledgers and continuation
caches; learning events record engagement, never concept mastery.

`eye_visits` stores each authenticated `/eye/<handle>` focus with the web
user ID, handle, kind, previous handle and UTC timestamp. The owner alone
can see the latest steps on `/learning`, which shows a 90-day window. Each
append prunes expired rows for that owner. `POST /learning/walk/clear`
deletes the owner's entire walk. The daily `walk_cards` scheduler cadence
(`src/precis/workers/walk_cards.py`) reads every enabled login's retained
walk and queues the concepts they focused or met one graph hop out via
`queue_asked_term` (`source="walk"` — never a new term, never a carded or
mastered concept, idempotent per live walk submission); the forge mints
them under its usual daily cap and stamps the cards `meta.source="walk"`
+ `meta.walk_date` when the walk drives the mint. The `/anki` and
`/learning` reviews badge auto-made cards and retire displayed batches by
source and UTC mint day. An explicit card drop records a `dropped_at`
marker in the retirement transaction, and automatic re-intake — walk
re-queue and the forge's cardless re-mint — reads the owner's recent
marked tombstones, so a dropped question stays out of study and Anki
until an explicit re-ask. The tombstone is matched by the concept's
effective owner — the sole configured Anki login for an unowned concept,
since sync claims its cards without stamping the concept — and a pending
highlight lifts it only when queued after the drop; the suppression
expires with the walk retention window.

`precis.oauth` adds independently revocable user/app grants backed by the same
account IDs. Web routes own consent and token exchange; `oauth_transport`
publishes MCP resource discovery. Request identity and dispatch revalidation
keep OAuth grants separate from personal-token IDs and infrastructure callers.
Capabilities distinguish explicit full MCP access (including writes and shared
services) from private-kind-scoped connections. Refs are shared by default.
The store uses authenticated user identity to gate reads of refs carrying
an active `user_secret:<handle>` tag. See [user-secret tags](conventions/user-secret-tag.md).

`mcp_identity` also stores the third bearer class (gr595554): client
capability tokens (`precis_cap_`), per-consumer credentials on
`web_user_capability_tokens` — digest-only, labelled, minted and revoked at
`/account`. A presented token stamps a `CapabilityIdentity` (a consumer, never
a personal `Principal`) gated at the request boundary and again in dispatch by
its own scopes: `read` (the whole get/search surface), `read:<kind>`,
`write:<kind>`, and `feed`. The podcast `?t=` credential folded into the
class: feed mints are `feed`-scoped rows (`precis_feed_` prefix on new tokens,
legacy bare digests still authenticate), so `/podcast/*` keeps URL carriage
while MCP keeps `Authorization: Bearer` only. Dispatch re-judges the allow-list
on the final kind after every rewrite: converted `pa<id>` handles and a
retired memory's successor (`md`, `python`, another kind) alike.

A network MCP gate accepts five bearer classes: `install`, `slice`,
`personal`, `capability` and `oauth`. `PRECIS_MCP_CREDENTIAL_CLASSES`
(`mcp_identity.credential_classes`) narrows them per deployment; unset means
all. A refused class gets the same 401 as a wrong token with no lookup, and the
web account page stops offering to mint the personal and capability classes the
deployment would refuse.

Exact-handle write substitution uses one-hour ``read_receipts`` keyed on the
authenticated credential, surviving transport restarts. Unauthenticated MCP
receipts and hint suppression remain in process memory. Opt-in
``PRECIS_MCP_STATELESS_HTTP`` authenticates every request and groups ledger
calls by credential/hour; persisted ordinals are allocated under a database
lock so restart cannot reorder recall routes. Public rollout is separate.
The word-handle switch uses the live session where available. Stateless
HTTP uses a bounded process-local cache keyed by the authenticated
connector credential. Claude OAuth connections default to spoken handles
because the connector registration identifies the app across requests.


```
  precis add <input>
        │  ingest/{marker,pipeline,text_chunker,db_writer}.py
        ▼
   refs row + chunks (embedding IS NULL)
        │  derived queue — workers pick up work by SQL, no blocking jobs
        ▼
   embed:bge-m3 fills chunk_embeddings ─┬─► discovery: chunks.keywords, view='toc'
                                        ├─► synthesis: cards (ord<0), findings, casts (audio)
                                        └─► search: hybrid lexical+semantic, rank-fused
        │
        ▼
   review tiers watch the whole thing (nursery SQL · structural · deep_review)
```

On the new layout, `precis derive run` computes derived data from `core.work`.
It stores body vectors, keyword terms and quantities, and `llm-v1` summaries;
the legacy workers stand down after the copy.

Autonomous work rides the **todo tree**: `kind='todo'` is a hierarchical
todo graph (strategic/tactical gradient, `auto_check` leaves, `recurring`
watches, planner coroutines) with **jobs** hanging off owner refs in two
lanes — *intent* (parent is a `todo`) and *compute* (parent is a build
artifact: derived, idempotent, content-addressed). This is "the factory."
Job-row writes, claim/transition locking SQL and queue, agent-side and ops
reads live in `precis.jobrows`, below workers, domains and store. Callers
retain transaction ownership and pass named values; jobrows builds SQL
parameters. Job reads use `precis.jobapi`, whose old-row implementation is
`precis.jobrows.names`; it exposes the eight reads and shared jobrun types.
Changing its implementation import switches those reads to `job.run`.
`precis llm-task` uses the job handler to submit a short prompt under a todo.
`precis.workers.llm_task` checks the local model catalogue on each heartbeat
and stages the answer for atomic completion by the in-process executor.
`precis.workers.task_log` stores masked task exchanges on the claimed run.
`precis.flow.transcript` reads visible provider events only for a verified
task. Unrelated sessions retain their original CLI output format.
`precis.workers.claim_order` supplies application policy to `precis_worker.order`, which ranks candidates with per-pass lane accounting.
`precis.workers.claim_runs` delegates to `precis_worker.claims` with admission, pause, refund and serialization callbacks in the caller's transaction.
`precis_worker.windows` passes a `precis_jobrun.Restart` request directly to `precis_jobrun.reclaimable`. The library filters pending launches and excluded runs before bounding the restart window.
`precis.workers.claim_gates.Gates` supplies per-pass admission, reservation refunds, serialization and successful-claim bookkeeping for locked runs.
`precis.workers.claim_pause` returns run ids paused by their records or parents through the shared exclusion clause and one `precis.jobrows.pause` read per decision.
`precis.workers.run_state` exposes worker-held run transitions as `finish`, `give_back` and `park` over the shared status and metadata helpers.
`precis.workers.reclaim_guard` counts run reclaims less re-adoptions, records each re-adoption once per reclaim, and returns crash-loop failure reasons without failing runs.
`precis_jobrun` owns the SQL resources and connection-first operations for
`job.run`, attachments and footprint samples. `precis.jobrun` supplies the
application wrappers and exposes the same `MODULE` to `mcp_dispatch_pg.Runner`.
The application registers the `job`, `job_summary` and `job_result` record types.
Existing statement-level callers still use `precis.jobrows`.
Its reads are `get`, `hold`, `try_hold`, `runs`, `pick`, `count`, `history`
and `footprints`; a `Where` of fixed fields selects runs, and no caller passes
SQL text. The application and worker share the same library definitions.
Headless slice jobs delegate vendor launch/output protocols to
`workers/job_types/_slice_adapters.py`; `run_slice` owns leases, credentials
and the branch check before handing work to the lander.
With `PRECIS_RUN_AS`, vendor commands and Codex login probes run under
the dedicated vendor account. The worker exchanges Git bundles with
vendor clones, including the recorded release head for merge-back resolvers.
The detached executor records a submit intent before launching either job.
Recovery uses launch evidence from that attempt and host to resume poll,
including a ship that finished before publishing its mirror squash.
Plan dispatch queues every doable node with its score and release band.
When a failed slice identifies a required edit on its launch deny list,
plan dispatch opens a human ask before trying another lane.
Each red release CI verdict starts another fix iteration on the release
branch. Its digest carries prior fixer handoffs into the new briefs. A
stopped CI attempt stays verdict-less. The pass settles after deploy,
runtime confirmation and merge-back even if a root ask is open.
The gateway's `20d-precis-worker-drain.yml` provisions a release-only
`job_inproc` claimant so bulk jobs cannot consume its worker slot.
`release_confirm` attests the workers' heartbeat sha and, from the
`release.mcp_served.<host:pid>` stamps each session MCP writes itself
(`mcp_served_stamp.py`; store only, no token), the sha every live instance
serves: no live stamp is a note, a lagging instance parks the probe and then
files an ask naming it; an answered ask for the same instances is not re-minted
(a `won't-do`/`auto-timeout` close is a decline — the failure stands, never
a park that would auto-confirm).
A pre-land review job's and every `land_slice` job's score floors at
`FINISH_FIRST_SCORE`, so the review and the land of a finished build are
claimed ahead of fresh builds; at the host claim an already-queued land
without the stamp floors at the same value, so pre-rollout lands keep
their place. Pre-land review can approve with classified follow-ups.
The dispatcher carries them and any builder-declined follow-ups to
`land_slice`, which files one gripe per finding once the SHA lands.
Host executor claims enforce capacity and skip file overlaps with started,
unlanded builds; gripe intake bounds minting by queued builds per free
executor slot (`factory.gripe_dispatch.queue_depth`, default 2).
Before launching MCP-backed validation, the slice worker verifies that
the MCP endpoint the session will use serves the deployed revision or a
descendant. An unverified endpoint delays validation without spending an attempt.
A todo tagged `factory:build` is the factory's second source of work:
`workers/todo_dispatch.py` (switch `factory.todo_dispatch.enabled`, off by
default; runs after the gripe pass in its scheduler fire) mints its chain
through `plans/templates.py::mint_todo_build`; `plans/todo_chain.py` holds
the tags, brief and refusal parsing and the source todo's close.
`reports.weekly` collects factory tables for the deterministic `weekly_report`
job. It shares gripe closure clocks with the flow view. On copied databases
it reads gripe records and tags through Content and logs when it skips a
configured draft write, since drafts still use the legacy layout. On legacy
databases it replaces direct draft-section table children atomically,
preserving authored prose. Its weekly
scheduler cadence is on by default (`PRECIS_WEEKLY_REPORT_ENABLED=0` opts
out); Git history requires a configured checkout.

Builder drift reports schedule ``task_class='skill'`` children after land;
their live-tool checks run on MCP lanes with writes confined to skills and
skill evals. Skill ``rulings:`` metadata exposes provenance through the
skill handler's ``rulings`` view.
Devin builds leave worktree edits for the worker to commit. Available
acceptance tests supplied before launch gate that commit; absent tests
fall back to the checked land. Worker commits always retain the lander's
impacted-test gate. Sandboxing is opt-in until its write scopes are verified.
Planner-declared halts carry a reason class and a full-stream retry receipt; dispatch
releases audited parks and probes shared infra outages through one alert
cohort (`workers/halt_policy.py`, `workers/halt_recovery.py`).

Memory capture (`precis-make-memory`) and graph-gardener judgments share the
packaged memory-help reconciliation policy. The interactive agent resolves new
claims before writing; the gardener evaluates existing maintenance candidates
through its reviewed apply paths. The `memory-change` pass selects the two
recorded-change detectors independently of the full `memory-review` pass
(`graph/garden/candidates.py`). The opt-in gardener grounding pass records
claim classifications, evidence judgments and premise lineage in SHA-pinned
review rows (target, cited sources, consulted passages and premise
judgments) outside the apply queue. The pass
sends repair proposals through the existing garden ledger. It tracks
unresolved checks in bounded research or human-review todos and reads
pinned returns as candidate input on re-audit; reads fold the latest row
into claim-level coverage — the `get` footer, the fisheye header, index
bullets and `view='grounding'` — where a claim stays supported only while
its pins still match (`graph/garden/grounding.py`). Labelled memory search batches
reuse ordinary search dispatch and preserve each query's results and errors
separately.

Skill discovery fuses up to five phrasings into attributed section matches.
Planner and quest prompts use the same ranking and table after matching task
sentences against question and heading embeddings. They include the selected
section bodies. See `skill_index/__init__.py` for the index and prompt assembly.
The quest `view='tick-dryrun'` preview is the one exception: it skips
semantic skill matching, which embeds text and can write cache files.

Explicit memory processing pins current body/header chunks in a bounded
`embed_batch` job (`handlers/_memory_process.py::process_memory`). Its
opt-in worker claim path shares chunk leases with bulk embedding; default
queue order and model routes stay unchanged. Readiness requires matching
artifacts. Other enrichment stages refuse targeted requests where the worker
cannot provide a revision-specific receipt.

Paper ingest checks extracted page addresses against the canonical PDF.
The same metadata-only check can flag the existing corpus. A flagged
paper's explicit re-extraction can pair the replacement body with
independent page-image readings of its tables.

Paper cards draw on the publisher abstract, a labelled generated abstract,
or leading body prose. New nanopub approvals use chunk-anchored passages.
RDF and LaTeX preserve context literals already frozen into publish rows.

Learning and Anki review share `precis.reading.known` for card dismissal and
undo. `anki_known_undo` records the owner's retirement set and the prior
shared mastery fields. Undo restores the original card refs and queues their
notes for the next sync.
Page selections queue through `precis.reading.asked`. The selected text lives
in `anki_highlight_context` for the requesting login. Forge publication and
Undo acquire the same concept row lock.
The forge counts new Anki cards by cloze ordinal and reduces intake using
each owner's due-review count from Anki sync.

Anki card creation can snapshot a public image with the ref. The per-owner
Anki sync worker adds the snapshot to the mirror's media collection, embeds
its filename in the cloze note, and waits for incremental media sync.
An authenticated caller can queue the same sync for their own cards through
the `anki_sync` job type. The worker claim gate requires a configured Anki
mirror, and the job shares the 6h03m cadence's exponential failure backoff.

The jobs settings surface reports effective allowlisted flags. Flag updates
and reverts take a per-key transaction lock before reading the predecessor,
and commit the override and audit together. Inbound chase uses this setting
for both paper-read activation and worker admission.

Saved EDGAR FTS watches checkpoint each successfully processed accession.
The watch runner records downloads over a rolling seven-day window and
feeds notable filings to the news store used by the morning briefing. Each
material section delta uses the finding handler with generated trust and
links to both filings. See `src/precis/jobs/edgar_watch.py`.

The daily memory thread sweep retires empty, finished and superseded
threads. Stale threads with open work or thinking stay in recall and get
a decision in the todo review queue. The same worker raises decisions and
applies answers. The scratch sweep has its own retirement clock.
See `src/precis/workers/memory_thread_sweep.py`.

Friction footer filings stay searchable under `STATUS:held`. The
`gripe_triage` sweep groups them by tool or skill and body similarity,
releases groups after three separate runs within 30 days, and closes
groups that age out. See `src/precis/workers/gripe_triage.py::_friction_sweep`.

Nightly test repairs wait for the active release's merge-back when its CI
digest names the same failure. After an unwaived green release head reaches
main, its receipt closes matching factory work as carried. See
`src/precis/workers/release_test_fixes.py`.

The daily, opt-in `skill_audit` cadence checks shipped skills, runbooks and
reference docs against the served MCP interface and source checkout. It
starts with the most-read skills, extracts prose claims on the local model
tier, and samples reviewed local reads and previews. The doctor report lists
stale docs and skills without an eligible sample. Skill anchors carry
`AUDIT:stale` until a complete clean recheck, and one live `fix:docs` gripe
per doc tracks proposed fixes. The worker rechecks docs deferred by the
filing cap on the next fire.
See `src/precis/workers/skill_audit.py::run_skill_audit_pass`.

## Subsystems (where the code lives)

SIMP realizations retain a density grid alongside the bound CAD field.
The CAD `density-3mf` view uses `src/precis/cad/density_export.py` to
package the body with OrcaSlicer sparse-infill modifier volumes.

Checklist definitions retain their registry names and allocate a graph ref
on first link. Provenance edges use the shared link graph, so paper and
memory reads expose backlinks to the checklist definition. Current item,
note and verdict-evidence prose drives generated mention edges on that
endpoint. For other ref-backed tool writes, runtime dispatch reconciles
mentions from stored prose unless the handler owns its own mention sync.
Historical rows and writes that bypass dispatch can have gaps. Run
`uv run precis backfill-mention-links` to count missing outgoing endpoint
pairs by source kind. Use `--kind` to restrict the scan and `--apply` to
insert the missing rows. It scans live ref titles, hooks, definitions and
body prose, and the current prose of checklist definitions. Draft body
links retain their source chunk. The scan uses the shared mention grammar,
which suppresses low-signal `tag:` and `link:` tokens and excludes private
`email`, `learning` and `gtd` stores.

| Box | Code | One-line |
|---|---|---|
| **Ingest** | `src/precis/ingest/` | input → refs + chunks |
| **Calculator** | `precis-static` (a separate wheel) | The `calc` and `time` actions are mcp-dispatch plugins of the precis-static package; precis has no calc handler and no calc worker. |
| **Oracle** | `precis-oracle` (a separate wheel) | `oracle/get` is the one action of the precis-oracle plugin: the catalogue, a tradition's index, a uniform draw and a read by address (`stoic~3`). It reads twelve tradition files out of its own wheel; precis has no oracle handler, table or job. The host finds it in the `precis.mcpd_kinds` entry-point group and installs it from `vendor/` until an index serves it. |
| **Storage / model** | `Store`, handlers, `migrations/` | refs + chunks + derived cascade |
| **Named documents** | `src/precis/docstore/` | [Core record stores and design descriptions](reference/document-store.md), using the document contract and memory/directory stores from `mcp-dispatch-store`. |
| **Supplier stock / sources** | `src/precis/supply/`, `component` handler | identity-only supplier links; single-component MCP reads live, bulk/stored reads offline; manufacturer datasheet evidence acquired by guarded worker |
| **Workers** | `src/precis/workers/` | derived-queue passes; `system` profile (every node) + `agent` profile (the agent host only, `claude_inproc`) |
| **Local services** | `src/precis/workers/local_services.py` | the system worker supervises deployment-configured service jobs with renewable host admission, liveness probes, and a nursery downtime alert |
| **Inbound grounding backfill** | `src/precis/workers/inbound_ground_backfill.py` | opt-in claims-first pass for older embedded papers with durable per-pair verdicts and a shared UTC-day grounding budget |
| **DFT relax projections** | `src/precis/workers/job_types/struct_relax.py::_record_run` | a converged container result with a `written` projection envelope is eligible for job artifact storage; `struct_runs.params.projections.artifact` links the retained dump to its run and records its byte count and hash. Dispatch stages files by job and clears prior outputs on retry. Older images without the envelope still record their run. |
| **Discovery / search** | search verbs, F20 layer | keywords, `toc`, hybrid retrieval |
| **Todo tree / factory** | `todo` handler, planner, jobs | intent vs compute lanes, dispatch |
| **LLM routing** | `src/precis/utils/llm/operations.py`, `router.py` | live operation chains override operation defaults, with the tier chain as the fallback |
| **Review tiers** | nursery / structural / deep | `nursery` = SQL/min, only `critical` alerts |
| **Document export** | `src/precis/export/` | draft → LaTeX/PDF and docx: `walker.py` owns cite numbering/grouping, abbreviation first use, xref numbers, back-matter selection and the chunk walk; `_retraction_marks.py` renders notice decisions scoped to a citing block revision; `audience.py` owns collaborator links, external record numbering and the private-URL guard, with stored evidence packaged by `supplement.py`; `latex.py` and `docx.py` format the shared decisions, checked by `tests/test_export_golden.py` and `tests/test_export_decisions.py` |
| **Nanopub publication** | `src/precis/nanopub/`, `nanopub_*` tables (0128) | reviewed claims → signed, OTS-anchored artifacts; append-only proof store; the ladder runs **both ways** — a `contradicts` edge demotes below the freeze line, alerts above it; finding edits can reopen a pre-anchor review or stage an unpublished anchored successor with a transactional audit |
| **Flow kernel** | `src/precis_flow/` | dimension-free Hele-Shaw solve + Lagrangian tracer + regime card (me695207); numpy/scipy only, no first-party imports — se bindings stay outside. The DB-free cad → `Domain` adapter (`precis_geom.flow`) and `precis_geom.physics.evaluate(['flow'])` live in `precis_geom` (the precis-geom wheel must add `src/precis_flow` when its packaging lands); `precis_se.flow` keeps the tree-bound half (`patch:` ports, the `flow:` token, `view='flow'`) and its `FLOW_COMPUTERS` call `evaluate` |
| **Figure digitiser** | `src/precis/figdigit/` | raster crop → calibrated numbers: `axis.py` (spine/tick detection + pixel↔value fit, numpy only), `series.py` (colour-mask extraction, sub-pixel peak + sigma), `page.py` (image/PDF raster in), `propose.py` (checked vision-proposal seam + offline mode); a model only proposes, geometry verifies (me695362) |
| **Diagnostics core** | `src/precis_diag/` | domain-free `Diag`/`RunResult`/`Anchor`/`FrameSite`/`Status` + `render` (shared-core-layers S1a): the structured failure/check record every domain adapter emits — stdlib-only, ships in both the server and precis-geom wheels, supplying the external hexfold dependency's `diag`/`probe` host API; `precis_geom.run_diag` anchors CAD failures at the user-facing op and script call site, retaining inner frames in `anchor.chain`; a report-carrying exception (hexfold `BuildError`) yields one Diag per finding instead of the single `cad.run-failed`; `hexfold.diag` owns the reverse Finding conversion |
| **Geom workspace kernel** | `src/precis_geom/` | DB-free builder for 3D-design workspace scripts (me693174, me693071); today hosts `precis_geom.trace`/`trace_schema` (the structure slice-2 construction tracer), `precis_geom.pcb` (the pcb builder, slice 0: `Board`/`Net`/`Part`/`Pin`/`Footprint`/`module`, `to_batch()` is the `pcb_apply`-shaped payload), `precis_geom.pcb_region` (lazy `Region` geometry-ref expressions resolved against a pose snapshot, me692695), `precis_geom.pcb_shape` (slice 0b: the board's 3-D shape + fit check — the ONE mechanical derivation, which `precis.pcb.export.mechanical_profile` and `precis_se.board` delegate to) and `precis_geom.flow`/`physics` (flow 4a — the Flow kernel row); trace/pcb/pcb_shape are pure stdlib (`pcb_region` imports shapely only to resolve), flow/physics pull numpy + `precis_flow` + the wheel's carved `precis` subset — the trusted-side importer and place/route services are later slices |
| **Chain geometry** | `src/precis_chain/`, `src/precis_se/chain/` | helix paths, frames and swept envelopes for DNA/RNA designs and imported protein C-alpha traces. The se dispatcher can read the original fold CIF via the converged structure link. |

Editable geometry feature graphs live in `precis_geom.design.Recipe`, with
stable feature IDs and isolated edit, snapshot and restore boundaries;
`precis_geom.design.build` turns one into a cached `SceneSpec` (`Built`,
`steps.shape_sha`, `Built.solid()` for `evaluate`).
`precis_flow.slip` supplies Navier-slip gap profiles and Taylor dispersion
coefficients through the species solver and tracer hooks.

Thin-gap extensions declare their token keys, evaluate keys, input measures
and outputs in `src/precis_flow/physics.py::PHYSICS`; `TESTED` gates declared
combinations before evaluation. Card builders register through
`src/precis_flow/regime.py::REGIME_GROUPS`. The se kind's computer import
targets and species computations live in the precis-se package.


PCB selection binds raw board snapshots and instance IDs to optional Gerber
SVG targets. The shared web design-chat engine stores proposals in conversations;
PCB Apply reuses the handler and design history on one guarded connection.
The script-side ``Board.check()`` runs the stdlib ``precis_geom.pcb_motifs``
registry on declared netlist topology; motif checks share ``CheckFinding``
with the builder's pin checks and require no server or copper geometry.

Surfaces on top: the **MCP server** (`precis serve`, the four-tool `dispatch`
surface; `typed`, the seven verb tools, stays selectable for one more release — the
product; network transports gate on `PRECIS_MCP_TOKEN`; `PRECIS_MCP_PROFILE=command`
swaps the typed surface for one `precis(command, text=)` tool over the same
dispatcher — `tools/command_parser.py`; on this dev machine every Claude Code
session shares one streamable-http server whose PID 1 is
`mcp_supervisor.py`, which holds the port across restarts and runs
`precis serve --fd` as a child, with `mcp_liveness.py` killing a wedged one
and the supervisor itself answering `503 backend unavailable` from the
backlog during a crash or failed-prepare backoff (gr814722).
The macOS public MCP daemon also uses that supervisor to retain its socket
across code deploys. See the [MCP OAuth runbook](runbooks/mcp-oauth.md#public-mcp-deploy-restarts)), the **CLI**
(`precis …`), the standalone **web UI** (`precis-web`, with browser sign-in,
per-application tabs and self-service at `/user/password`), the
**Discord bridge** (`src/asa_bot/`, `[asa]` extra, stdio to the server), and
the **Slack bridge** (`src/asa_slack/`, `[asa-slack]` extra) — a sibling that
routes mapped authors' turns through the ADR-0046 router seam at `Tier.BIG`.
Slack pins Claude Agent to a per-turn read-only stdio server with a research
kind allowlist and disables Claude's built-in tools. The router infers its default transport
from the resolved model and the call’s tool requirement. Explicit operation
and tier chains carry their own transports. Both bridges route through
the router seam: Discord's `claude_invoke.invoke()` has two lanes picked by
the effective `--model` — the `local` sentinel (deployed default) walks the
BIG placement chain via sync `dispatch()` in a worker thread (no event
stream, reply off the aggregated `LlmResult`), while a concrete claude id
(`/model opus`) streams via `dispatch_async` (`Tier.FRONTIER`, `on_event`
driving the live Discord progress indicator). Slack uses one blocking
`route()` call per addressed message from a mapped author.

The public browser server owns the Précis frame and the `precis.web`
plugin registry. The host supplies the LLMs projection in `precis.web.load`
and the read-only, account-checked content projection in
`precis.content.reader`. A login valid for LLMs alone cannot open records.
`precis.web.common` provides the portal's scope policy, secret reader and
store factory. The LLMs routes, CLI and MCP actions use one snapshot from
`precis.load.view.PgLoadSource` per request. The `precis-load` wheel owns the
evaluator and renderers. It never opens a database. The host chooses its
own load kind and keeps the worker module path for existing sudoers rules.
`config:model-availability` remains the live overlay. A catalogue change
needs an explicit seed or merge.
`precis.content.activity` combines visible todo and gripe events, tool
actions and job attempts. The browser renders model text only on a
specific record's log. It renders Markdown on record pages and preserves
literal text in model exchanges.
The Jobs plugin reads `precis.content.job_reader` through the same account
and transaction boundary. `precis.workers.fleet` supplies the heartbeat,
assignment and slot view to the plugin, CLI and private session MCP.
The web reader and `precis read` use the same content handlers and ranking
as MCP. The framework and browser session code stay outside the core.

Personal Drive lists attributed ref creations and recent opens for the
signed-in account. Web reader routes record browser opens. Runtime reads
record agent opens for personal MCP sessions and account-bound stdio
servers. Legacy opens and explicitly owned refs without creation
attribution appear under Unattributed. Refs made by raw
`INSERT INTO refs` (pcb snapshot, agentlog, checklist graph refs) record
no creation and never appear in the owned lists. See
`src/precis/store/_drive_state_ops.py`.

Shared context lives in `src/precis/chat/context.py::build`, behind a
`ToolCaller` protocol and section/budget profiles. The bridge adapter
`src/asa_bot/preamble.py::build` preserves its existing prompt; `WEB_CHAT`
omits soul and inner life and bounds hot turns and the complete prompt.
Core imports neither frontend, so web callers can reuse context independently.
`src/precis_web/chat_turns.py::start_turn` appends the human turn and starts a
web-owned streaming task on an API-key-only Claude Agent rung. Progress lives
in memory. Answers and reported spend persist to the conversation, which
supplies the UTC day admission check. Stop and lifespan shutdown signal the
CLI process group.
The owner-only Ask tab lists conversations at `/chat` and polls live progress
from `src/precis_web/routes/chat.py`. Saved turns supply the transcript and
the read-only review list of requested deletes.

The `/rxn` web form dispatches the rxn energetics handler and renders its
tables through the shared reader. Explicit keep stores equation inputs and
an archival ledger in an `rxn` ref; `/refs/rxn/<id>` derives the live ledger
from pinned sources. Catalyst `pathway` run records remain a separate kind.
Pathway environment points cross MCP reads, explicit re-solves and web links
through `src/precis_pathway/environment.py::Environment`; stored-result lookup
reuses `src/precis/quest/environment_basis.py::environment_basis` without
loading the compute engine or scheduling work.
Editable figures keep their canonical SVG and top-level element handles on
the figure ref. The in-process `figure_render` job stores a PNG on the source
chunk. LaTeX and docx reuse or materialize that asset at the linked draft
figure chunk.
Draft pathway figures store a lazy recipe in `meta.render`; export and web
refresh share `src/precis/render/figure.py::render_figure_chunk`. Selection
options live in `precis.utils.pathway_figure`, and the quest renderer freezes
stored energies and kinetics alongside the PNG without running a solve.
Draft quest-frontier figures use the same lazy dispatch. Their cache key
includes the serving candidates' frontier data, and the renderer uses the
same frontier result for the PNG and its frozen snapshot.
Quest ticks raise hypothesis findings through
`src/precis/quest/hypotheses.py::mint_tick_hypotheses`. Incoming evidence
edges and settlement on the finding feed tick context and gap detection.
The quest logbook records a dated finding handle.
The quest `view='tick-dryrun'` (`QuestHandler._render_tick_dryrun`) previews
the next tick with no model call and no write: roadmap bodies go through
`roadmap_tick(..., dry_run=True)`, others through
`src/precis/quest/tick.py::build_tick_prompt(dry_run=True)`. It reads the
ledger with `read_ledger_nodes(heal=False)` (live node chunks plus any
leftover legacy text, merged in memory), computes missing frontier geometry
hashes in memory, and omits skill injection. `view='status'` carries a
`loop:` line from the `quest_loop_reconcile` switch; armed needs the switch
lit and an explicit `STATUS:active` tag.
The quest writer's `view='synthesis'` reads the graph and attaches live
Pareto, slab and pathway renders as MCP images in caption order
(`src/precis/quest/synthesis.py::render_synthesis`).

Cross-kind search reserves worker capacity for finding, memory, todo, gripe,
quest and paper. Both tiers share a per-pool admission limit to leave database
capacity for other requests. Priority kinds have a five-second window.
Wildcard best-effort kinds can queue until the 12-second call deadline.
After admission, the initial attempt and any lexical retry each get up to
two seconds within the time remaining. The result header identifies missed
deadlines, errors and skipped semantic legs. The release database post-check
tracks the draft and quest partial HNSW indexes — revived from the gr575086 drop
(gr698809: their zero-scan window was the fan-out skipping their ANN legs,
not dead weight) — until the embedding-kind backfill rebuilds them
concurrently; the check warns by name and never gates a deploy. Skill search
stays on its dedicated in-process file index: no skill rows exist in
`chunk_embeddings`, so no partial index is built or expected for it
(`src/precis/store/_chunks_ops.py::_ANN_PARTIAL_KINDS`).

## Repository file growth

Run `scripts/file-growth-report --summary` for line-count distributions and
`scripts/file-growth-report` for path-level sizes, Python outlines, and
30-day Git churn. The `oversized` list includes cold files and sorts by
commit count, changed lines, then size. The checkout supplies size and
HEAD supplies churn. Binary files and symlinks have no line count.

`file-growth.toml` holds the per-type limits from the initial measured
90th percentiles and the reason for each path exemption. New types use
the measured extensionless limit. `scripts/file-growth-report --ratchet`
and the full test suite report files that newly exceed a limit or grow
beyond the reviewed baseline in `tests/data/file_growth_baseline.json`.
They also report baseline entries that can shrink or be removed.
`scripts/file-growth-report --baseline` prints a candidate baseline for
review. Growth is advisory during rollout.

When landing a pure split, include one `File-Split: repo/relative/path`
commit trailer for the original path and each new sibling. Churn skips
the whole split commit and resets the marked paths at that point.
Keep these trailers on the commit that reaches main.

The factory computes overlap paths during claim. The dispatch hold stamp
tracks the current hold and failure handoffs describe individual conflicts
in prose. The report leaves contention unavailable until a durable
path-level event history exists.

## Package map

Subsystem architecture lives in each package's `__init__.py` module
docstring (docs/README.md); the index — import path + the docstring's
first line — is [`docs/codebase-map.md`](./codebase-map.md). Generated
locally and gitignored; if the link target is missing or stale, run
`scripts/docs-index` (stdlib-only, regenerated automatically at
session start).

## Seams — where changes concentrate

Search domains resolve through `runtime.scope.current_domain`. For
streamable HTTP, set `PRECIS_MCP_TOKEN_DOMAINS` to a JSON object mapping
lowercase SHA-256 digests of existing bearer tokens to registered domain
names. Hash the token bytes without the `Bearer ` prefix or a trailing
newline. The binding is applied after authentication. Unmapped callers use
`PRECIS_DOMAIN` or the unrestricted `all` default. Jobs may supply
`params.domain` for their process overlay.

Structure atom addresses use model-wide numbers. The atoms and validation
views derive names from the live element and number. Saved recipes, graph
operands and run evidence can still resolve their older atom aliases.

Bulk paper puts accept up to 50 DOIs and queue `paper_ingest` jobs.
Workers verify those DOIs before pinning stubs for `fetch_oa`, so resolver
backoff stays off the MCP request path.

When `PRECIS_ROOT` and `PRECIS_MD_ROOTS` are unset, boot uses the
registered `python` checkout paths and aliases for read-only `md`
navigation. Both indexes read those checkouts directly. Python can augment
explicit aliases with git repositories under `PRECIS_PYTHON_REPOS_DIR`;
directory-discovered roots index on demand. Repo/file/symbol IDs and in-memory
source fingerprints support navigation across enabled repositories. On copied
databases Python omits legacy note anchors and refuses anchor operations.

Handlers return `Response`; runtime appends hints and applies result budgets.
Dispatch admits `max_bytes` only for the bounded get shapes listed in
[MCP authoring](conventions/mcp-authoring.md). Batch block readers pass the
validated cap on the response so paging and final fitting use the same bound.
Indivisible content such as slides supplies `Response.budget_fit`, allowing
the final fitter to reserve runtime suffix bytes before choosing boundaries.
`Response.images` carries binary payloads (the figure render check's PNG);
the tool surface emits them as MCP `ImageContent` blocks via the per-call
`_RESPONSE_IMAGES` sink in `runtime/dispatch.py` — text-only surfaces keep
just `body`.

The ingest watcher takes completed photo batches from
``talk-photos/<talk>/.ready`` under the inbox. Copy the pre-rectified
images into the talk folder before creating the marker. The assembled
PDF stays with the batch, and the presentation reader shows the OCR text.
If Crossref is unavailable, the watcher keeps the marker so startup
backfill can retry the reference harvest from the stored slides.
From an interactive session, attach a source talk to its draft section
with `create {"path": "draft/link", "id": "dc123", "target": "pres:pr456", "rel": "derived-from"}`.
Use the section's live chunk handle from the draft's TOC and the talk's
presentation handle.

SE spring parts carry their constitutive law in a connect's
`joint.params.spring`. The precis-se package validates the part against
its kinematic class. The axial load-path solve couples
compression and extension springs to other axial members. The single-axis
joint solve reads declared connect forces or torques for flexures and torsion
springs. Both report equilibrium outside declared travel as an invalid
operating point.

Most work lands at one of these. Each has a convention that bites:

- **Add a kind** → handler in `src/precis/handlers/` + forward migration +
  a `precis-*-help` skill + a row in the `precis-overview` kinds table.
- **Change schema** → forward migration only; regen the baseline snapshot
  at release time (`scripts/bump`), never hand-edit it.
- **Add a worker pass** → register on the derived queue; don't call
  `fill_embeddings` from the ingest path (workers own it).
- **Dispatch friction** → `workers/call_patterns.py` mines the trailing week
  of the dispatch ledger. Findings accrue on fingerprinted gripes, with a
  weekly digest memory tagged `origin:call-patterns`.
- **Journal names** → `ingest/journal_record.py` caches Crossref journal
  records by ISSN in `app_state`; metadata enrichment materializes the title
  in `meta.journal`. The worker repairs old papers and refreshes every 30 days;
  substantive name disagreements create deduplicated review todos. Citation
  exporters prefer that journal over a provider's raw `meta.venue`.
- **Upgrade a cited preprint** → `ingest/preprint_upgrade.py` verifies the
  Crossref publication and writes a `supersedes` link and
  `STATUS:superseded` tag. `taproot/cite.py` resolves the bibliography through
  the link while draft and claim evidence stays on the held preprint.
  `export/retraction.py` checks the publication and supplies the upgrade
  count from original draft citations.
- **Clerical paper review** → `ingest/paper_review.py` maintains one open
  table todo per review type. The paper reconcile pass folds older open
  title and stub-identity todos into those tables.
- **Change a diagram turn** → the language port in `precis.diagram.lang`
  handles source validation and rendering. The shared turn assembles owning
  draft context for the web drawer and the `diagram_propose` job.
- **Mutate chunk text** → DELETE + INSERT, never UPDATE (cascade).
- **Retire a ref** → the database queues the handle in the retirement
  transaction. `src/precis/workers/memory_retirement.py::run_memory_retirement_pass`
  backfills prior retirements and files a memory rewrite todo with the
  successor context and lexical query to replay at pickup.
- **Qualify a proposed claim** → `create {"path": "finding/put", "mode": "directed_mint"}`
  previews qualification and placement against a live evidence chunk.
  See `src/precis/taproot/directed.py::directed_mint`.
- **Ingest needs worker-side follow-up** → `precis.ingest` may not
  import `precis.workers` (import-linter contract), so an ingest path
  that must trigger a worker pass stamps a flag on `refs.meta` in the
  same transaction and a worker ref pass drains it — the pattern
  `db_writer.py`'s `markup_refetch` body REPLACE uses for
  `meta.survey_requeue_pending` → `workers/survey_requeue.py`
  (re-running `survey_extract` after a body swap, gr632959: a live pass
  gets a durable `meta.survey_revision_request` its next slice
  atomically swaps for a `coordinator_state.restart` checkpoint — a
  checkpoint clear would race the in-flight slice's persist, a bare
  request delete would strand the stale checkpoint on a crash; a `Done`
  return discharges the marker —
  and the same pass sweeps either marker on a terminal job — an
  unconsumed request (`Done` raced the stamp) or a restart checkpoint
  whose slice never returned — into an idem-keyed re-mint, or
  transfers the request to a live sibling whose state cannot see
  the swap — parked at `await_accept` over the outgoing body, or a
  `running` slice already past its `body_mark` check that can still
  finish into `await_accept`/`Done` without re-checking; the sibling's
  coverage is judged on `meta` + STATUS read under its `refs` row lock
  so a concurrent `_persist_dispatch_result` can't tear the pair).
- **Fetch an agent-supplied URL** → `safe_get`/`safe_stream`
  (`src/precis/utils/safe_fetch.py`); raw redirected `httpx` is an SSRF.

## Where to go deeper

- Present-state + why per subsystem → the owning package's `__init__.py` docstring (map above)
- Coined/overloaded terms → the repo-dev vocabulary taxonomy, `search {"t": "taxon", "q": "<term>", "under": "tn559460"}`
- Why a decision is the way it is → the owning package docstring's "why" lines (history: `git log`)
- Schema → `docs/reference/schema.md` (generated from the live DB by
  `scripts/gen-schema`, whose `--check` counts the migrations it lags;
  conceptual sketch: `docs/reference/schema-v2.svg`)
- Conventions / workflow / DoD → `AGENTS.md`; ship workflow → `docs/conventions/shipping.md` (short form in `CLAUDE.md`)
