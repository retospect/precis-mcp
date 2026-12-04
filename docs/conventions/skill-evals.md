# Convention — per-skill evals (`scripts/skill-eval`)

**Advisory, never a gate.** `scripts/ship` does not run it and must not
(`tests/test_skill_eval.py::test_skill_eval_is_not_a_ship_gate_stage`).
Same standing as `scripts/mutate-diff`: a red result is a to-do for the
skill author, not a blocked land. The discovery condition and the
paired run below are advisory in exactly the same way — a red paired
report is a repair brief, never a blocked land.

## What it checks

A skill edit ships on prose review; this is the one pre-ship check that an
agent *given* the skill plans the verb path the skill teaches. One YAML per
skill under `src/precis/data/skill-evals/<skill>.yaml`; each case is a task
prompt plus a criterion over the calls the agent makes:

- `expect.calls` — verb/kind/args patterns, each must match at least one
  call (args are a subset match; `re:<pattern>` values full-match a regex).
- `expect.record` — subset match on the one record the agent produced.
- `forbid.calls` / `forbid.text` — detours: a call pattern that must not
  appear, substrings the answer must not contain (`SELECT `, `psql`).
- `fake` — the transcript the fake runner replays. Required, so the corpus
  is self-checking: `scripts/skill-eval` with no flags is green by
  construction and a case whose fake does not satisfy its own criterion is
  a corpus bug. Schema and matching rules: `src/precis/skill_eval/cases.py`.

## Runners

| runner | what runs | where | cost |
|--------|-----------|-------|------|
| `fake` (default) | replays `fake:`; records the prompt | anywhere, CI | 0 |
| `live` | tool-free `claude -p` reads the injected skill(s) + task and declares the calls it would make as JSON | host only | capped |
| `executed` | `claude -p` with a precis MCP bound to a scratch DSN; the transcript is reconstructed from stream-json `tool_use` events and `expect.record` is judged on the row that landed | host + test stack | capped |

The live runner is a planned-call dry run: nothing executes, no database
is touched, so a write-path criterion is judged on the declared record.
The executed runner is the MDCrow-style suite (gr608716): the model
*actually calls* the tools against a test stack, so a skill that misleads
at execution time (right plan, wrong kwargs under a real tool surface, a
record that never lands) goes red here where live stays green. `--execute`
is a shortcut for `--runner executed`.

Executed-run specifics:

- **DSN**: `--dsn` / `PRECIS_SKILL_EVAL_DSN`; default is `scripts/dev`'s
  `postgresql://postgres@precis-test-db:5432/precis_dev`. Nothing in the
  spawn path resolves prod coordinates — the ambient `PRECIS_DATABASE_URL`
  never reaches the spawned `precis serve` (the `--mcp-config` `env` block
  pins the eval DSN). Records the run mints carry a
  `eval-run-<run_id>` default tag so they can't masquerade as real data on
  the shared dev DB.
- **Serve**: `--serve-cmd` / `PRECIS_SKILL_EVAL_SERVE_CMD` (default
  `precis serve`, i.e. inside the dev container); `PRECIS_MCP_PROFILE` is
  pinned `dispatch` and `PRECIS_BIO_ENABLED=1` for the protein corpus.
- **Run namespacing**: a case that creates a record names it
  `<slug>-{run}` in the prompt; the runner expands `{run}` to its
  per-run `<pid>-<epoch>` token (`0-0` in dry runs) so repeat passes and
  per-model comparisons can't collide or read each other's rows on the
  shared dev DB. Criteria match the minted slug with
  `re:<slug>-\d+-\d+` and the fake declares a `<slug>-0-0` literal.
- **Landed records**: `expect.record` is judged on the row
  `fetch_record` reads back from the eval DSN — its `id` is the ref's
  cite_key (the slug the case minted) when it has one, the decimal
  handle under `handle`.
- **Errored calls**: a precis call whose `tool_result` is `is_error` or
  an `[error:…]` envelope counts as a failed call — it can't satisfy an
  `expect.calls` pattern and fails the case with a `call errored:`
  reason. A call-only case whose every call errored is a fail.
- **Models**: repeat `--model` — one corpus pass per model; the report's
  *accuracy by subtask count* table and `accuracy_by_depth` JSON block
  split by model (the llm-scorecard shape). A case declares its depth via
  `subtasks: N` (default 1).
- **Caps**: same flags/env as live — `--case-usd`/`--run-usd`/`--timeout-s`
  (defaults 1.00 / 10.00 / 600 s; an executed case is a multi-turn tool
  session, not a one-shot reply) plus `--max-turns` (30;
  `PRECIS_SKILL_EVAL_MAX_TURNS`). The MCP gate (`require_mcp`) means a
  test stack that can't serve marks the run `skipped`, exit 0 — same
  standing as a missing/unauthenticated `claude`.

## Paired conditions: can an agent *find* the skill? (gr634773)

The supplied condition above measures whether an agent *given* the skill
follows it. It says nothing about discoverability: whether an agent
starting from ordinary tool descriptions can find the necessary guidance
and still complete a realistic task. That is what the **discovery**
condition measures, and the two run **paired** so the difference is
attributable:

- `--condition supplied` (default) injects the skill text, as above.
- `--condition discovery` builds the executed prompt with **no skill
  text and no skill slug** — the model starts from the tool surface
  alone. Same task, same model, same environment, same budget.
- `--condition paired` (executed only) runs each case under both,
  one runner per condition with identical caps, and classifies every
  failed pair with `precis.skill_eval.report.classify_failure`:

  | class | meaning | repair points at |
  |-------|---------|------------------|
  | `retrieval` | passes when supplied — the agent never found the guidance | search bits / entry points for the skill |
  | `guidance` | fails even supplied, with clean tool calls | what the skill teaches |
  | `tool` | precis calls errored or the runner crashed | the handler / tool surface |
  | `unattributed` | contradictory or partial evidence | nowhere — rerun first |

  Neither condition failing alone proves a root cause, so the classes are
  conservative; a pair that passes both, skips, or contradicts itself
  stays `unattributed`.

Discovery rows carry two exploration metrics —
`discovery_calls` / `discovery_bytes`: the calls and tool-result bytes
spent before the first error-free call matching an `expect.calls`
pattern (the first correct domain action). A discovery pass that
eventually succeeds after 12 calls and 40 kB of reads is a worse
discovery outcome than one that succeeds on the first call, and the
metric says so.

```
scripts/skill-eval --execute --condition paired   # the corpus, both conditions
scripts/skill-eval --execute --condition discovery --cases src/precis/data/skill-evals/discovery
```

The task corpus for the discovery condition lives under
`src/precis/data/skill-evals/discovery/<family>.yaml`: one realistic
task per family (memory, gripe, todo, finding, quest, draft, paper,
patent, pcb, structure), each phrased **without skill names** and
carrying two wording `variants` — a slug in the prompt would leak the
answer into the discovery condition, and one phrasing would let a
sample overfit it. Each variant loads as its own case
(`<family>/<id>-v<N>`) so a paired run holds task *and* wording
constant. Criteria accept alternative valid paths: patterns stay broad
on purpose, and `forbid` clauses only pin decisive detours.

## The recurring sampler (`scripts/skill-discovery-review`)

`docs/runbooks/skill-discovery-review.md` owns the cadence pass; the
shape: a bounded selector (`precis.skill_eval.discovery_review.
select_review_cases`) picks at most N cases — changed skills first, then
previous failures from the retained reports, then the under-tested
families — runs them paired against the scratch DB, retains the full
report (model, skill and code revision, conditions, budgets, transcripts)
at `~/.cache/precis/skill-discovery/<ts>.json`, and prints one repair
brief per failure. `--rerun-nearby` reruns the failing case plus its
whole family. It is advisory like this harness itself: it proposes
repairs, never patches, and never gates a land.

## Running it

```
scripts/skill-eval                                  # corpus self-check
scripts/skill-eval --runner live --diff             # skills HEAD touched
scripts/skill-eval --runner live --skill precis-paper-help --out /tmp/r.json
```

Output: a table on stdout and a JSON report (`.skill-eval-report.json`,
gitignored; `--out` moves it). Exit 1 only when a case failed or errored.

## Adding a case

Write the prompt a prod agent would plausibly send, then the smallest
criterion that a misleading skill would fail — the spec's own test is
"make the skill wrong on one of its `answers:` questions, the eval goes
red; revert, green". Run the live runner once on the new case before
relying on the fake: the fake proves the criterion is satisfiable, the
live run proves the skill as written satisfies it.

Discovery and paired conditions default to the discovery task corpus. Use
`--corpus supplied` to evaluate the older corpus under either condition, or
`--corpus discovery --condition supplied` for its supplied-only baseline.
`--cases` overrides the directory for the selected corpus format.
