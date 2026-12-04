# Set up this repo like precis-mcp

Paste this into Claude Code on a fresh (or maturing) repo and say **"set it up
like that."** Establish the scaffolding below. Adapt names/tools to the stack,
but keep the **shapes**. Don't build all of it in one shot — propose the set,
then land it in small shipped increments. Prefer wiring an existing tool over
writing a new one.

---

## 0. Prime directive: everything terse, LLM-first

All docs, skills, hooks, and commit messages are **written to be acted on by an
agent, not read for narrative.** No filler, no executive summary, no
motivational preamble, no "note that". One sentence per concept; a table or an
inline `# comment` beats a paragraph; if a pointer carries the meaning, drop the
prose and just point. **Name internals** (files, functions, tables, flags) — the
internals are the payload. Codify this in a `docs/conventions/llm-facing-prose.md`
and point every doc-writer at it.

**Point, don't copy.** Every fact lives at exactly one altitude; elsewhere you
link. Duplication = N rot sites for one fact.

---

## 1. Doc architecture — the altitude ladder

| File | Altitude | Holds |
|---|---|---|
| `CLAUDE.md` | router (loaded every session) | what-before-first-tool-call + where everything is; changes only when the workflow/conventions/subsystem-set change |
| `docs/codebase.md` | orientation | invariants, lifecycle, subsystem map, seams — the shape that survives refactors |
| package `__init__.py` docstrings | present-state | per-subsystem truth + why (map: `docs/codebase.md`) |
| package `__init__.py` "why" lines | rationale | why a decision, what was rejected — lives beside the code it justifies; git is the history |
| the DB taxonomy (`taxon` kind, root `tn559460`, one node per term) | vocabulary | coined/overloaded term → best entry-point file; a tree gate keeps the old glossary file from coming back |
| `AGENTS.md` | conventions / workflow / Definition-of-Done | the rules that bite |
| `docs/backlog/*.md` | work items + specs | one per item; **delete-on-ship** (see §7) |

**No CHANGELOG** — history is `git log`. **Freshness contract:** update the doc
in the *same commit* that changes what it describes; a subsystem change updates
the owning package docstring (and codebase.md if the *shape* changed) in that commit.

If the repo has two audiences (e.g. a product runtime + the repo-dev surface),
say so loudly at the top of `CLAUDE.md` ("two surfaces — don't confuse them")
and give each its own cut-list.

---

## 2. Worktree → ship workflow (the CLI wrapper)

- **Start every task in a worktree:** a `claude -w <name>` wrapper creates
  `.claude/worktrees/<name>/` on branch `worktree-<name>`, isolated from `main`
  and siblings. Many run at once.
- **Finish with one command, not hand-rolled git:** `/qland` (quick ship)
  then `/go` (ship + deploy), or `/go` alone; `/land` (`ship --remote`) is
  for harness diffs only (`scripts/ship`, `scripts/test`, `scripts/lib/*`,
  `.github/*`). All are slash-commands that call **`scripts/ship`**, which
  refuses uncommitted changes outside `.claude/` (you commit your own work
  first) → sync (`fetch` main, squash the branch to one commit where needed,
  `rebase` onto `origin/main` — on a conflict resolve and
  `git add -A && GIT_EDITOR=true git rebase --continue`, or
  `git rebase --abort` to back out, then re-run ship. Ship refuses to start
  while a rebase is in progress) → **gate** →
  **squash-merge to main
  via `git commit-tree` + `--force-with-lease` CAS push** → reset the feature
  branch to shipped main → fast-forward local main. Idempotent: fix and re-run.
- **Why plumbing, not `merge --squash`:** concurrent worktrees share one
  `.git/index`; a plain squash co-mingles staged files. `commit-tree` + CAS push
  sidesteps the race.
- **Merge target is `main`.** No `master`.
- **The gate (authoritative, in-container):** auto-fix `ruff --fix` + format and
  amend, then run `ruff` · `format` · `mypy` · `pytest` against the worktree.
  Docs/config-only changes take a **light gate** (lint + a link/doc-pointer
  check; skip mypy/pytest). Never ship red.
- **Commit messages:** conventional-commit style, terse subject; add a co-author
  and a session-permalink trailer if you want provenance.

---

## 3. Scripts — the canonical verbs (don't reinvent)

Establish thin, idempotent scripts and **always reach for them** instead of
hand-rolling. Admonish this in `CLAUDE.md`/`AGENTS.md`:

| Script | Does | Rule |
|---|---|---|
| `scripts/test` | runs the suite in the **dev container** against YOUR worktree (bind-mount), test DB wired, terse output | canonical inner loop; don't hand-roll `uv run pytest` on the host (missing extras → spurious failures) |
| `scripts/test --impacted` | only tests a change touches (testmon map) | tightest loop |
| `scripts/ship` / `scripts/deploy` | the full pre-merge gate / the deploy | never hand-roll the git dance or the deploy |
| `scripts/db` | psql to the LOCAL dev DB | container-first |
| `scripts/prod-psql "SELECT …"` | read prod through a bastion hop | prefer read-only; local `db` never reaches prod |
| `scripts/docs-index` | regenerate the gitignored backlog/runbook indexes + codebase package map | SessionStart hook, per-worktree; never committed |
| `scripts/migration-check` | flag duplicate migration **numbers** across main (worktree + `refs/heads/main` + `origin/main`) + all worktrees and branchless branches; `--taken` lists claimed numbers and the next free | advisory in ship when the diff touches migrations; fleet view in `/whatneedsdoing`; `--taken` for builder briefs |
| `scripts/memory-lint` | broken-link/unindexed + landed-thread scan (a `## Threads` bullet whose cited commits are all in main) + over-budget + reconsolidation-due signal; `--currency` audits each memory claim against git/fs anchors (kept repo-local by decision, 2026-09-30); in graph mode a cached-export diagnostic — the gardening pass itself runs live over MCP calls | advisory; `/whatneedsdoing` |
| `scripts/backlog-lint` | flag done-marked items still sitting in `docs/backlog/` | advisory in ship when the diff touches it; `/whatneedsdoing` |
| `scripts/token-review` | 7-day cadence nudge for a session-tightness / token-waste review pass (clock: `~/.cache/precis/token-review.log`, written by `--stamp`) | advisory cadence-check only (tier-1 script); the review it triggers is a judgment session; `/whatneedsdoing` |
| `scripts/nightly` | LOCAL full-suite build; records dated green/red so `--check` surfaces main's health without re-running (catches upstream dep drift the ship gate can't) | run mode + read-only `--check`; result in gitignored `.nightly-status.md`; on `DUE`, `/whatneedsdoing` refreshes it via a background `test-runner` agent (no daemon) |

Package manager: pick one (`uv`, etc.) and forbid bare `pip`/`pytest`/`mypy`
("not reproducible"). Container-first for ops.

---

## 4. Hooks (`.claude/settings.json`)

Small, single-purpose, never-block-unless-guarding:

- **`guard-commit-on-main`** (PreToolUse, Bash) — deny `git commit` on
  main/master. The drift-onto-main backstop.
- **`guard-worktree-path`** — catch edits whose absolute path points at MAIN
  instead of the current worktree.
- **`guard-secret-read`** (PreToolUse, Read + Bash) — the one hook that *denies*
  rather than warns. A wholesale read (`cat`/`head`/`xxd`/Read) of a
  secret-by-convention path (`.claude/mcp.json`, `.vault-pass`, `.pgpass`,
  `~/.secrets/`, `.env*`, private keys) is refused; redacting readers
  (`sed`/`jq`/`grep`) pass. Rationale: a secret read into an agent context can't
  be un-read — it persists in the transcript, its summaries, and any subagent
  inheriting them — so a post-hoc warning protects nothing.
  `ALLOW_SECRET_READ=1` for a deliberate rotation.
- **`map-staleness-reminder`** (PostToolUse, Write) — on a Write to a
  handler/migration/other-usually-drifts path, print a one-line nudge to update
  the maps. Silent otherwise.
- **In-flight counts line** (SessionStart) — one line: N trees, live/dirty/
  ahead counts, plus the `scripts/inflight` pointer for the on-demand
  overlap table (session, dirty, ahead/behind, PURPOSE, last commit).
  Hook output is injected once and carried every later turn, so
  SessionStart hooks stay near-silent: counts and pointers, not rosters,
  and a reaper that found nothing prints nothing (gr499042).
- **`.claude/purpose`** (gitignored, self-cleaning) — once the task is clear,
  write one line; git derives the rest.

Per-hook table (event, matcher, behaviour, payload fields read) and the
hook-payload field reference: `docs/reference/hooks.md`.

---

## 4a. Custom commands, subagents & skills (`.claude/`)

`.claude/` is the repeatable-work surface — build it out so procedures aren't
re-driven from memory each session:
- **Commands** (`.claude/commands/*.md`) — slash-commands for multi-step
  routines: `/qland` (quick ship), `/go` (ship+deploy), a `/whatneedsdoing`
  backlog survey. A routine done twice becomes a command.
- **Subagents** (`.claude/agents/*.md`; frontmatter = model + tool allowlist) —
  task-scoped, usually **read-only + cheap-model**, so heavy work doesn't burn
  main context: a `navigator` (codebase orientation), an explore/search agent.
- **Skills** (`.claude/skills/<name>/SKILL.md`) — a packaged procedure + a
  trigger description; loaded when the trigger matches. E.g. `docs-triage`
  (the backlog delete-on-ship verdict), an output-discipline skill.
- **`settings.json`** — wires the hooks (§4) and permissions.

---

## 5. Workspace aids

- **Structural code search** — the product's own `python` kind
  (`search {"t": "python", "mode": "pattern", "q": "<q>"}`, `get {"path": "python/get", "id": "main::<qualname>"}` for signature, callers and callees) indexes the
  **MAIN checkout**, so one index serves every worktree; a worktree queries
  its own tree as `wt-<name>::<qualname>`. `rg` (Bash) is truth for uncommitted
  edits. A separate vector-store stack (Milvus + a `claude-context` MCP) was
  tried first and retired in 2026-10: a second index to keep up and a node
  stack to boot per session, for discovery the product kind already does.
- **A read-only `navigator` subagent** — orientation specialist ("where is X",
  "how does Y flow", "what calls Z") that reads the orientation docs + runs code
  search and returns `file:line` answers, so navigation doesn't burn main
  context. Cheap model.
- **`rtk`** (or any output-compressor) — prefix noisy commands
  (`rtk git …`, `rtk psql …`, `rtk err -- <cmd>`) to filter firehoses to signal
  and tee the full log to disk. Run it manually (the explicit `rtk` is the
  signal a filter is in play); never wrap already-terse or interactive commands.
- **A `docs-triage` skill + `backlog-lint` detector** — keep the backlog
  live: the detector flags done-marked items, the skill packages the
  per-item shipped/stale/snoozed verdict (see §7).

---

## 5a. Named tools & token-efficiency (exemplars — "a tool such as X", swap freely)

Name the *need*; the tool is an example, not a mandate.

| Need | A tool such as |
|---|---|
| Compress noisy cmd output → signal (token saver) | **`rtk`** — CLI proxy: `rtk git/psql/rg …`, `rtk err -- <cmd>`; shows a filtered digest, tees the full log to disk |
| Compact tabular output for an LLM reader | **TOON** — token-lean table serialization, far terser than JSON rows (header once, values aligned); the format a verb *returns* |
| Structural code search over the repo | the product's own `python` kind over the MAIN checkout (signature, callers, callees), plus `scripts/coderef` for exact anchors — no separate vector store |
| Reproducible env / package mgr | **`uv`** (forbid bare `pip`/`pytest`/`mypy` — not reproducible) |
| Containerized dev + ops | **Docker** + **Compose** |
| Lint + format (auto-fixed inside the gate) | **`ruff`** |
| Static type gate | **`mypy`** |
| Test runner: parallel + impact-select | **`pytest`** + **`pytest-xdist`** (`-n`) + **`pytest-testmon`** (`--impacted`) |
| Relational store (+ vectors) | **Postgres** (+ **`pgvector`**) |
| Deploy | **`ansible`** playbooks |
| Service supervision | **launchd** (macOS) / **systemd** (Linux) |
| Private host networking | **Tailscale** |
| Secrets | a **vault** (1Password / env-injected) — never in repo or transcript |
| GitHub ops | **`gh`** CLI |

**Token-efficiency is a first-class concern** — the biggest avoidable context
sinks are raw output and re-derived navigation. Patterns:
- **Compress noisy commands** (`rtk`) — never let a 1000-line firehose hit context.
- **Offload navigation** to a cheap read-only navigator subagent → it returns
  `file:line`, not file dumps.
- **One shared** code index, not a per-worktree re-index.
- **Run fewer tests** — `--impacted` (testmon) in the inner loop; full suite only at the gate.
- **Terse docs + terse script output** — the gate prints signal, not logs.
- **Fan out** heavy read/verify work to background subagents; keep the conclusion, not the transcript.

## 6. Memory (cross-session knowledge)

A file-based memory dir with:
- **Topic files** — one fact each; frontmatter is exactly `type` + `description`
  (identity = the filename; `[[slug]]` = filename stem). `type` ∈ `thread`
  (in-flight — delete on ship) · `runbook` · `gotcha` · `workflow` ·
  `reference`. Link related ones with `[[slug]]`; convert relative dates to
  absolute; for guidance/threads add **Why** + **How to apply**.
- **`MEMORY.md`** — always-loaded index, **hand-edited** (the harness manages
  this dir and expects it edited in place, not generated). One bullet per memory
  under a bare-noun section: **Threads** (in-flight — delete on ship) · Runbooks
  · Gotchas · Workflow · Reference. Keep it under a byte budget.
- **No `ARCHIVE.md`.** Landed work is deleted — the repo git log + package
  docstrings are its record. Memory keeps only live threads + durable
  knowledge; `memory-lint` flags a `## Threads` bullet whose cited commits
  all landed in `main`.

**Compaction relocates; it does not shrink by deletion.** Cutting the
always-loaded index means moving a bullet's detail *down* into its permanent
topic file — or graduating a matured, stable memory into a permanent home (a
durable topic file, or a repo doc / docstring / runbook: **make it permanent**) —
keeping only pointer + live status in the index. Delete a bullet only when it's
**landed transient work** (git log is its record); never drop a durable fact to
save bytes, and reach for trimming filler words *last*, not first.

Discipline: before saving, check for an existing file to update (no dupes);
delete memories proven wrong; don't save what the repo already records
(structure, past fixes, git history). Save the *non-obvious*.

**Reconsolidate ≤ once/day.** A full pass (re-verify claims vs code, compact the
topic files, **delete landed threads**, regenerate the index) is a **circadian**
chore, not per-session — re-auditing constantly churns without benefit, like
sleep-time consolidation. Keep a dated `memory-consolidation-log`; a `memory-lint`
reads its top date and only flags a full pass when the last was an earlier day (the cheap
broken-link/unindexed/size checks still run every time). Once memory lives in the
graph (MEMORY.md is a pointer) the same cadence line fires but the pass itself runs
live over MCP calls; the cached export that `memory-lint` reads is a diagnostic,
not the pass.

---

## 7. Git & repo conventions (the rules that bite)

- **Forward-only migrations.** Never edit a sealed `*.sql`; ship a new forward
  migration to fix bugs. A fresh DB loads a `baseline/schema.sql` snapshot then
  applies the tail; regenerate the snapshot at release time only, never
  hand-edit it. (A doc path-link inside a sealed migration means
  you **can't de-ref it → can't delete that doc** — keep it.)
- **Rationale lives in the owning package docstring.** The "why it's this
  way" paragraphs (including rejected alternatives) update in the same commit
  as the subsystem change; condense freely, never strip them in a refactor.
- **Backlog items = delete-on-ship.** A work item/spec is a point-in-time
  doc; when it ships the truth moves to code + the owning docstring, so
  delete the item file in the shipping commit (**delete-default**, "rest in
  git for the archaeologists"). Never delete a doc referenced by live code
  without fixing that reference in the same commit.
- **Never ship red; never commit on main; never bare `git stash`** in a shared
  worktree (use a WIP commit, or `git stash push -u -m <tag>` + `apply <sha>`).
- **Secrets never in the repo or the transcript** — inject from a vault/env.
- Outbound HTTP from agent-supplied URLs goes through one SSRF-guarded fetch
  helper, not raw redirect-following.

---

## 8. Agent sizing & observability

- **Sizing:** start cheap (search/format/lint, single-file edits); escalate to a
  frontier model only for multi-file/architecture/deep-reasoning work.
- **Observability:** know the log locations. **Mine the persisted run
  transcript** — the record each agent/job leaves (e.g. a `meta.transcript`
  field on the job row, or the CLI session log) — for recurring tool-call
  confusion (`[error:*]`) → fix the skill/tooling, not just the symptom. Verify
  DEPLOYED code by the installed artifact's commit id, not the checkout's
  `.git/HEAD`.

---

## 8a. Active backlog & review

- **`docs/backlog/` — one file per item** = the current to-do/backlog
  (distinct from memory, which is durable cross-session knowledge — backlog
  is *now*). Generated index; delete-on-ship (§7).
- **A `/whatneedsdoing`-style command** surveys open threads (backlog + unshipped
  branches + in-flight worktrees + open issues) and, as one step, mines run
  transcripts (§8) for latent tool-friction bugs.
- **Post-green-ship residual harvest:** bugs the session surfaced but didn't fix →
  persist to `docs/backlog/`/tracker, fix the in-reach ones, file the rest; never
  spin on an unbounded chase.

---

## 9. Definition-of-done (put in AGENTS.md)

A change is done when: the gate is green via `scripts/test`; the touched-
subsystem docs (package docstrings, codebase.md stamp, affected skills) are updated in the
same commit; any shipped backlog item is deleted + its refs fixed; residuals persisted
per §8a and either fixed-in-reach or filed — never spun on.

---

## 10. If the repo exposes an MCP / agent-facing API (optional)

Design the surface so an LLM drives it with minimal priming:
- **A tiny closed verb set over many kinds.** A handful of verbs
  (`get`/`search`/`put`/`edit`/`delete`/`tag`/`link`/`more`) × N resource `kind`s,
  discriminated by a `kind=` arg — one handler per kind, not a bespoke tool per
  resource. Fewer tools = less schema to load, less to confuse.
- **Universal short-code handles.** Every resource gets a terse, type-prefixed,
  copy-pasteable id (`pc324`, `dc149`, `td158` = 2-char type + decimal PK). The id
  verbs accept a handle with **no `kind=`** (prefix → table → row); search/get
  output *emit* handles. The LLM round-trips ids it sees; it never constructs them.
- **Discoverable skills via embeddings.** Ship runtime how-to docs as a searchable
  `skill` kind — `search {"t": "skill", "q": "<goal>"}` + a `toc`/overview entry
  point + per-kind `*-help` skills + one call-sequence "toolpath" skill. The agent
  finds the procedure by semantic search, not by reading a manual up front.
- **Skills ARE the docs.** Editing the skill files is the agent-facing channel —
  the server serves them live; no separate doc site to drift.
- **Terse tabular output** (a TOON-style compact format), not verbose JSON — the
  reader is an LLM; every token counts.
- **Typed links between resources** (a `link` verb + a relations vocabulary), not
  raw FK columns — relations are queryable and reversible.
- **Graceful degrade** — a read embeds the query but falls back to lexical if the
  embedder is down; never hard-fail a read.
- **Self-describing status** — `get {"path": "skill/get", "id": "precis-status"}` returns
  build/sha/DB so the agent can orient itself.
