# Context catalog

Which contexts the audit samples and why each matters. Moved here from the
closed backlog item `context-quality-eval` (2026-10-21); the rubric is
`RUBRIC.md`, the procedure `PROCEDURE.md`, the sampler `capture.py`.
Most server work is spent assembling a **context** for an LLM: a rendered
`get`/`search` response for a cluster agent, or a system+user prompt pair a
worker builds and dispatches itself; this catalog is what keeps those
checked.

Two axes. **Axis A** — a context rendered synchronously inside a read-verb
call, consumed by whatever agent issued the call. **Axis B** — a context the
server assembles into a prompt and dispatches to an LLM itself (a worker
pass); the "consumer" is that dispatched call, not the caller who triggered
the job.

## Axis A — interactive (read-verb) contexts

### Cross-kind search render

| context | producer | how to poke | what it ought to do |
|---|---|---|---|
| Merged/ranked hit list (any `search`, single- or cross-kind) | `src/precis/utils/search_merge.py::merge_and_render` (shape helpers: `_render_hit` markdown default, `_render_toon_table`, `_render_keywords_table`) | `search {"t": "paper", "q": "…"}`, `search {"q": "…"}`, `search {"view": "keywords", "q": "…"}` | Rank + dedupe hits, render the cheapest shape that answers the query; every hit carries a resolvable handle (`SearchHit.handle`/`uhandle`) so the agent can `get` it next. |
| Search headline (`# N of K … for 'q'`) | `src/precis/utils/search_header.py::format_search_headline` (+`detect_score_cliff`) | any `search` call — first line of the body | Tell the agent whether it saw everything (`N`) or is paginated (`N of K`), and flag a score cliff (`(N strong)`) so it doesn't waste turns paging low-confidence tail hits. |

### Special search views (`src/precis/runtime/dispatch.py::DispatchMixin._dispatch_inner`)

| context | producer | how to poke | what it ought to do |
|---|---|---|---|
| `view='dreamable'` — salience seed + ANN ring | `src/precis/runtime/angle.py::AngleMixin._dispatch_dreamable` | `search {"t": "memory", "view": "dreamable"}` | Surface the highest-salience unread neighborhood for a dream/reflection pass — see gr690614. |
| `view='stubs'` — paper backlog | `src/precis/runtime/search.py::SearchMixin._dispatch_stubs` | `search {"t": "paper", "view": "stubs"}` | List papers with an external id but no PDF yet — the acquire backlog (the stub surfaces). |
| `angle=`/`like=` spray | `src/precis/runtime/angle.py::AngleMixin._dispatch_angle` | `search {"angle": 0.3, "like": "kind:slug"}` | Diverse-cone semantic sampler for exploration, not top-K relevance. |
| `view='keywords'` — keyword-only TOON | `src/precis/utils/search_merge.py::_render_keywords_table` (routed via `_dispatch_cross_kind`) | `search {"view": "keywords", "q": "…"}` | Cheap "what topics span the corpus" scan — no preview text, just per-hit keyword arrays from `chunks.keywords`. |
| `folder=` scope | `_dispatch_inner` → `_dispatch_cross_kind` (ADR 0045) | `search {"folder": "…", "q": "…"}` | Restrict the cross-kind fan-out to a folder subtree. |
| Source search (`sort=`/`since=`/`until=`) | `src/precis/runtime/search.py::SearchMixin._dispatch_source_search` (gate: `_is_source_search_request`) | `search {"t": "paper,memory", "since": "2026-07-01"}` | One best-chunk-per-ref cross-kind primitive ordered by recency or relevance — the unified-item-view Slice 2 shape. |
| `title=`/`author=` byline lookup | `src/precis/handlers/paper.py::PaperHandler.search` | `search {"t": "paper", "title": "…"}` / `search {"t": "paper", "author": "Vaswani"}` | Return paper *records* (handle + citation), not block hits — the targeted alternative when you know the title/author and don't want a semantic scan. |

### Per-kind `get` views

| context | producer | how to poke | what it ought to do |
|---|---|---|---|
| Numeric-ref default render | `src/precis/handlers/_numeric_ref.py::NumericRefHandler._render_one` | `get {"path": "todo/get", "id": "<N>"}` (also `gripe`/`memory`/`finding`/`alert`/`quest`) | One-screen summary of the ref: title, body, tags, breadcrumb. |
| `view='links'` | `src/precis/handlers/_numeric_ref.py` (§"Render `view='links'`") | `get {"path": "todo/get", "id": "<N>", "view": "links"}` | Outbound + inbound link graph for the ref. |
| `view='log'` | `src/precis/handlers/_numeric_ref.py` (§"Subsystem to filter `view='log'`") | `get {"path": "todo/get", "id": "<N>", "view": "log"}` | Event/audit trail, optionally filtered to one subsystem. |
| `view='raw'` | `src/precis/handlers/_numeric_ref.py` (§"`view='raw'` — the verbatim record") | `get {"path": "todo/get", "id": "<N>", "view": "raw"}` | Verbatim scalar columns + full body — escape hatch when the rendered view hides a field. |
| List views (`id='/<view>'`) | `src/precis/handlers/_numeric_ref.py::NumericRefHandler` | `get {"path": "memory/get", "id": "/sticky"}`, `get {"path": "gripe/get", "id": "/open"}`, `get {"path": "gripe/get", "id": "/wontfix"}` | Corpus-wide filtered list for the kind (pinned memories, open/wontfix gripes). |
| Paper default overview | `src/precis/handlers/paper.py::PaperHandler._render_overview` | `get {"path": "paper/get", "id": "<slug>"}` | Title/authors/abstract/identifiers + a `Next:` into `toc`/`abstract`. |
| `view='abstract'` | `paper.py::PaperHandler.get` (abstract branch) | `get {"path": "paper/get", "id": "<slug>", "view": "abstract"}` | Abstract text without paying for the full TOC. |
| `view='toc'` | `src/precis/handlers/_paper_toc.py::render_toc` | `get {"path": "paper/get", "id": "<slug>", "view": "toc"}` | Section/heading skeleton with chunk ranges — the drill-in map into the body. |
| `view='summaries'` | `paper.py::PaperHandler.get` (§"`view='summaries'` — per-chunk gloss list") | `get {"path": "paper/get", "id": "<slug>", "view": "summaries"}` | Per-chunk gloss for the whole body — a cheaper read than the full text. |
| `view='bibtex'`/`'ris'`/`'endnote'` | `paper.py::PaperHandler.get` (bibtex/ris/endnote branch) | `get {"path": "paper/get", "id": "<slug>", "view": "bibtex"}` | Citation-manager-ready export in the requested format. |
| `view='health'` | `paper.py::PaperHandler._render_health` | `get {"path": "paper/get", "id": "<slug>", "view": "health"}` | Identifier/metadata completeness check for the ref. |
| `view='abbrevs'` | `paper.py::PaperHandler.get` (abbrevs branch, reads `ref.meta['abbrevs']`) | `get {"path": "paper/get", "id": "<slug>", "view": "abbrevs"}` | Abbreviation-expansion table lazily populated for the paper. |
| `view='bibliography'` | `paper.py::PaperHandler._render_bibliography` | `get {"path": "paper/get", "id": "<slug>", "view": "bibliography"}` | Citations referencing this paper. |
| `view='log'` | `paper.py::PaperHandler.get` (log branch) | `get {"path": "paper/get", "id": "<slug>", "view": "log"}` | Ingest/edit audit trail for the paper. |
| `view='links'` | `paper.py::PaperHandler.get` (links branch) | `get {"path": "paper/get", "id": "<slug>", "view": "links"}` | Outbound + inbound link graph for the paper ref. |
| Chunk-range read | `paper.py::PaperHandler._render_chunks` | `get {"path": "paper/get", "id": "<slug>~lo..hi"}` | Verbatim body text for a chunk range — the actual source text, not a summary. |
| Todo search-side views | `src/precis/todo/views.py::render_roots` / `render_projects` / `render_strategic` / `render_doable` / `render_waiting` / `render_blocked` / `render_ask_user` / `render_attention` (dispatch table keyed on `src/precis/handlers/todo.py::TodoView` enum) | `search {"t": "todo", "view": "roots"}` (also `projects`, `strategic`, `doable`, `waiting`, `blocked`, `ask-user`, `attention`) | Each is a different cut of the todo tree — strategic dashboard, project rollup, unblocked-work queue, parked-on-a-human queue, etc. `doable` is the one an autonomous planner should be able to act on with zero round-trips. |
| Todo `view='tree'` | `src/precis/todo/views.py::render_tree` (dispatched from `todo.py::TodoHandler.get`) | `get {"path": "todo/get", "id": "<N>", "view": "tree"}` | Full subtree rollup under one root — children + status. |
| Quest `view='tree'`/`'gaps'`/`'dossier'`/`'frontier'`/`'leaderboard'` | `src/precis/handlers/quest.py::QuestHandler.get` (per-view branches) | `get {"path": "quest/get", "id": "<N>", "view": "tree"}` (also `gaps`, `dossier`, `frontier`, `leaderboard`) | Servers+deed-ledger+health rollup; the focused exploration queue; the living research synthesis; the Pareto-frontier summary; the same frontier as a TOON design table. |
| Quest list views `id='/gaps'`/`'/active'`/`'/dormant'`/`'/abandoned'` | `src/precis/handlers/quest.py::QuestHandler.get` (path-view branch) | `get {"path": "quest/get", "id": "/gaps"}` | Corpus-wide exploration queue / lifecycle-filtered quest list. |
| Draft `view='toc'`/`'wordcount'`/`'backfill'`/`'links'` | `src/precis/handlers/draft.py::DraftHandler.get` | `get {"path": "draft/get", "id": "<slug>", "view": "toc"}` (also `wordcount`, `backfill`, `links`) | Heading skeleton; per-section word counts vs. targets; source-backfill workspace for one heading; link graph. |
| Draft default node view | `src/precis/handlers/draft.py::DraftHandler.get` (default branch) | `get {"path": "draft/get", "id": "dc123"}` | One heading node's rendered content. |
| Draft search render | `src/precis/handlers/draft.py::DraftHandler._render_search` | `search {"t": "draft", "q": "…"}` | Block-level hits inside draft prose, headings-only mode included. |
| Skill default card+body | `src/precis/handlers/skill.py::SkillHandler.get` | `get {"path": "skill/get", "id": "precis-overview"}` | Full skill body — the agent-facing reference/procedure text. |
| Skill `view='toc'` (per-skill) | `skill.py::SkillHandler.get` (`effective_view == 'toc'` branch) | `get {"path": "skill/get", "id": "precis-overview", "view": "toc"}` | Section skeleton of one skill file. |
| Skill corpus index | `skill.py::SkillHandler._render_toc` | `get {"path": "skill/get", "id": "toc"}` | Every skill, one line each — the entry point for "which skill do I need." |

### Composite blobs (server assembles the LLM prompt AND persists the rendered result)

These differ from the rows above: each makes its own LLM call (not a
lexical/semantic render) and the "poke" is a two-step trigger-then-read, not
a single read-verb round-trip. Cataloged here because the *result* is
inspected the same way (`get` on the persisted ref), but flagged: they are
really Axis-B-shaped pipelines with an Axis-A-shaped output.

| context | producer | how to poke | what it ought to do |
|---|---|---|---|
| Morning reading-brief | `src/precis/reading/briefing_cast.py::build_reading_briefing` (lane gather: `_gather_lanes`; one LLM call: `_compose`) | `precis cast run reading` (CLI, `src/precis/cli/cast.py`), then `get {"path": "draft/get", "id": "<returned id>"}` | Union news/system/reading/recall/quest lanes into one spoken-length morning script; idempotent per day; degrade any lane to `""` rather than fail the whole brief. |
| News digest | `src/precis/workers/briefing.py::run_briefing` (context block: `_format_context`; prompt modules: `_BRIEFING_MODULES`) | triggered by the `news_poll`/briefing watch; inspect via `get {"path": "news/get", "id": "briefing-<date>"}` | Editorial digest over overnight `news` refs — separate "the loud story" from "what government actually did"; delivered as a `message` ref when `deliver_to` is set. |
| Evening meditation (nidra) | `src/precis/reading/meditation.py::compose_script` (long-form: `_compose_long`) | `precis cast run nidra` (CLI), then `get {"path": "draft/get", "id": "<returned id>"}` | Calm walk through recently-touched concepts in adjacency order, word-budgeted to the target runtime. |
| Skill index toc | (see above — `skill.py::SkillHandler._render_toc`) | `get {"path": "skill/get", "id": "toc"}` | — |

## Axis B — server-built (agentic) contexts

The server assembles a system+user prompt and dispatches it to an LLM
itself; the caller who triggered the job never sees the prompt unless they
go looking. Most route through the ADR-0038 assembler:
`src/precis/utils/prompt/assembler.py::assemble(modules, ctx) -> list[Block]`,
rendered per-backend by an adapter (`ClaudeAgentAdapter.render` /
`LiteLLMAdapter.render`). The planner is the largest: modules + assembly in
`src/precis/workers/planner_prompt.py` — cached system layer built from
`_CACHED_MODULES` (`_build_system_prompt`), the per-tick user prompt from
`_build_user_prompt` and its per-section helpers (`_render_project_brief`,
`_render_workspace_status`, `_render_seeds`, `_render_glossary`, …).

| context | producer | how to poke | what it ought to do |
|---|---|---|---|
| Planner tick | `src/precis/workers/job_types/plan_tick.py::run` | `/env?agent=plan_tick` (static system/directive/MCP-config inspection) + `scripts/context-audit` (per-run capture, once built) | Give the planner enough of the todo tree + draft + glossary + prior-turn state to pick or execute one next action without a round-trip. |
| Quest tick | `src/precis/workers/job_types/quest_tick.py::_dispatch` | `/env?agent=quest_tick` | Drive one simulation/exploration step of a quest's frontier search. |
| Deep-search campaign | `src/precis/workers/job_types/good_search.py::_dispatch` (+ `_triage_dispatch`) | `/env?agent=good_search` | Plan a multi-leg broad search, then triage + merge child verdicts. |
| Gripe auto-fix | `src/precis/workers/job_types/fix_gripe.py::run` | `/env?agent=fix_gripe` | Reproduce + patch a filed gripe against the resolved repo path. |
| Morning briefing dispatch | `src/precis/workers/job_types/briefing.py::_dispatch` | `/env?agent=briefing` | Wrapper job around `workers/briefing.py::run_briefing` (see composite-blob row above). |
| Reading-brief dispatch | `src/precis/workers/job_types/reading_brief.py::_dispatch` | `/env?agent=reading_brief` | Wrapper job around `briefing_cast.py::build_reading_briefing`. |
| Meditation dispatch | `src/precis/workers/job_types/meditation.py::_dispatch` | `/env?agent=meditation` | Wrapper job around `meditation.py::compose_script`/`_compose_long`. |
| News poll | `src/precis/workers/job_types/news_poll.py::_dispatch` | `/env?agent=news_poll` | Fetch + classify incoming news items. |
| Card forge | `src/precis/workers/job_types/card_forge.py::_dispatch` | `/env?agent=card_forge` | Synthesize `ord<0` card variants for a ref. |
| Structure propose | `src/precis/workers/job_types/structure_propose.py::_dispatch` (prompt: `build_prompt`, parse: `parse_proposal`) | `/env?agent=structure_propose` | Propose a scene/structure edit as parseable ops, dry-runnable before commit. |
| Diagram propose | `src/precis/workers/job_types/diagram_propose.py::_dispatch` (message: `compose_message`) | `/env?agent=diagram_propose` | Propose a mermaid diagram edit from seeds + instruction. |
| CAD propose | `src/precis/workers/job_types/cad_propose.py::_dispatch` (prompt: `build_prompt`, parse: `parse_proposal`) | `/env?agent=cad_propose` | Propose a CAD-source edit, dry-runnable before commit. |
| CAD discuss | `src/precis/workers/job_types/cad_discuss.py::_dispatch` (prompt: `build_prompt`) | `/env?agent=cad_discuss` | Turn-based design discussion grounded in feature bounds + prior turns. |
| Structure relax | `src/precis/workers/job_types/struct_relax.py::build_run_argv` (dispatch is a container run, not an LLM prompt — no assembler module here) | `/env?agent=struct_relax` | Not an LLM context — flagged here only because it shares the job_types directory; a relaxation container invocation. |
| Sandbox run | `src/precis/workers/job_types/sandbox_run.py::validate_submit` | `/env?agent=sandbox_run` | Validate + gate a sandboxed compute job before it runs (ADR 0048). |
| Draft export | `src/precis/workers/job_types/draft_export.py::_dispatch` | `/env?agent=draft_export` | Render a draft to docx/pdf via the export path — mostly deterministic, may call an LLM for a cover/summary pass. |
| ReMarkable send | `src/precis/workers/job_types/remarkable_send.py::_dispatch` | `/env?agent=remarkable_send` | Push a rendered doc to a paired reMarkable device. |
| ReMarkable papers send | `src/precis/workers/job_types/remarkable_papers_send.py::_dispatch` | `/env?agent=remarkable_papers_send` | Not an LLM context — deterministic push of a draft's cited source PDFs to a paired reMarkable device. |
| ReMarkable reading send | `src/precis/workers/job_types/remarkable_reading_send.py::_dispatch` | `/env?agent=remarkable_reading_send` | Not an LLM context — deterministic per-source reading-edition typeset (`precis.export.reading_edition`) + compile + push to a paired reMarkable device. |
| Structural review digest | `src/precis/workers/structural.py::_structural_body` (context: `_structural_context`; modules: `_STRUCTURAL_MODULES`; driver: `src/precis/workers/review.py::run_review_pass`) | `/env?agent=structural` | Cheap SQL-scoped watch over the strategic layer + recent nursery excerpt; escalate to a `gripe`/digest memory only on a real finding. |
| Deep review digest | `src/precis/workers/deep_review.py::_deep_body` (context: `_deep_context`; driver: `review.py::run_review_pass`) | `/env?agent=deep_review` | Opus-tier deep pass over the strategic dashboard + recent review summary — the expensive tier, gated to avoid duplicate digests inside `min_interval_hours`. |

**`/env?agent=<name>`** (`src/precis_web/routes/env.py`) today shows the
*static* wiring for an agent profile — resolved system-prompt file,
directive-prompt file, MCP config, model, and which env vars are set — read
from the target LaunchDaemon's plist, not the web process's own env. It does
**not** yet render the *live per-run* assembled prompt (real ref data
substituted into the modules above) — that's the gap Part 3 (being built in
parallel, alongside `scripts/context-audit/`) closes.

**Coverage**: 2 cross-kind render primitives, 7 special search views, 19
per-kind `get` view rows, 4 composite blobs = **32 Axis A rows**. 17 Axis B
job-type/reviewer producers (one, `struct_relax`, is a non-LLM container
invocation, flagged rather than dropped so the catalog stays exhaustive over
`job_types/`).
