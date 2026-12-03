# Convention — running tests via `scripts/test`

**Always run tests through `scripts/test`, never a bare `pytest`/`uv run
pytest`/`scripts/dev pytest`.** It's the only invocation that reproduces the
gate `scripts/ship` runs before a squash-merge, so it's the canonical inner
loop. There is no host pytest (the host venv is torch-free): every
test, including POSIX-only script tests, runs in the container via
`scripts/test`. The one carve-out is the pure-script test cluster run on
a macOS host to exercise the Darwin/bash-3.2 legs for real — see
"macOS-only paths the container can't reach" below.

## Why not a bare invocation

Tests must inject fake transports rather than contact external services.
The autouse socket guard in `tests/_network.py` blocks remote TCP, UDP and
DNS through Python sockets, while allowing loopback test servers and Unix
sockets. An integration test must explicitly use `@pytest.mark.allow_network`
to opt in. Native-library connections (including the isolated PostgreSQL
test database) and subprocesses are outside this Python guard. Nanopub
registry defaults are always blocked separately: inject `post=` / `fetch=`.

- **`uv run pytest` (host).** The host Python is torch-free, so it reports
  spurious `ModuleNotFoundError` for `marker`, `sentence_transformers`, … —
  not real bugs, just a missing extra the dev container bakes in. See the
  `host_pytest_paper_extra` gotcha for the specific symptom (ingest/paper/
  triage tests fail on host, pass in the container gate/CI).
- **A fresh worktree has no `.venv` at all.** Session start does not sync
  one — the first `uv run` builds it lazily (fast: uv shares its cache
  across trees). The plain sync is also missing the optional extras, so
  the autocatpath engine sources a pathway task needs to read (or its
  EMT-only tests need to run on host) don't exist until
  `uv sync --extra catalyst` — or any one-shot
  `uv run --extra catalyst …` — materialises them under
  `.venv/lib/python*/site-packages/autocatpath/` (gr514396).
- **`scripts/dev pytest`.** `scripts/dev` bind-mounts **MAIN**, not your
  worktree — you'd be testing someone else's tree. Use `scripts/test`
  instead, which mounts *your* worktree.
- **The dev image bakes all extras** (marker, sentence_transformers, torch,
  …), so no `--with`/`--extra` flag is ever needed inside it.

## What `scripts/test` actually does

Runs pytest in the dev container against your worktree (bind-mount) with
the RAM-backed test DB wired up, terse output, `-n6` parallelism by
default.

Each worktree gets its **own** Compose project (`precis-test-<worktree>`,
derived in `scripts/lib/compose-project.sh`), so its `precis-test-db` is
isolated from every sibling's `scripts/test`/`scripts/ship` gate rather than
all colliding on one shared instance — a sibling's `-n6` run can no longer
crash your gate into recovery mode (gr176375). The per-worktree project is torn
down (`docker compose -p … down -v`) when the worktree is reaped
(`scripts/hooks/session-end-reap.sh`, backstopped by `scripts/reap-worktrees`).

Both of those are coupled to a removal path, so a tree removed any other way
(the `ExitWorktree` tool, the housekeeper agent, a hand-run `git worktree
remove`, a transient `docker compose down` failure) strands its Postgres
forever. `scripts/reap-test-dbs` (SessionStart, after `reap-worktrees`) is the
state-based backstop: it walks every `precis-test-*` project, reads the
worktree path off compose's own `project.config_files` label — the project
name can't be inverted, `compose_project_for` is not injective — and tears
down the ones whose tree is gone. A tree that still exists is never touched,
so it can't race a parked session or an in-flight gate. First run reaped 13.

`scripts/ship` leaves its warm `precis-gate` container running, and
`reap-test-dbs` skips any project with a running gate, so a dead session's
gate/db pair used to stay up for days, pinning its image on the VM disk.
`scripts/reap-idle-gates` (SessionStart, after `reap-test-dbs`) removes the
pair, its `gate-cache` volume and its network when the tree is registered,
sessionless per `scripts/inflight`, has no fresh `.claude/purpose`, has no
exec attached, and has been idle 24 h (2 h for `agent-*`). It also removes a
`gate-cache` volume no registered worktree mints, and every dangling precis
image (untagged, carrying docker/Dockerfile's `PRECIS_GIT_SHA` env, used by no
container) that a rebuild left behind; tagged and non-precis images are never
touched. `--dry-run` lists every project with its verdict and each image it
would remove. The next gate in a reaped tree rebuilds its caches.

`safe_remove` also needs a **clean** tree, so a scratch ignore can work
against the reaper: a `.gitignore` written inside a test worktree is
itself an uncommitted change, the tree goes dirty and survives
SessionEnd (gr514908). To keep a tree-local path out of `git status`
without editing a tracked file, use `.git/info/exclude` — same syntax as
`.gitignore`, lives under `.git/` so it never dirties the checkout — or
put scratch under the already-ignored `scratch/`, `.scratch/` /
`.scratch_*` names, or `.claude/`.

The remote side leaks the same way. `scripts/ship --remote` pushes the tree to
a throwaway `ci/<branch>` for check.yml, and deletes it again only on a
completed ship — a red gate you then `/qland`, or a ship killed mid-run, leaves
the ref on GitHub forever (12 had accumulated before anyone looked).
`sweep_ci_refs` in `scripts/reap-worktrees` deletes a `ci/<X>` once no local
branch `<X>` exists *and* the ref is older than `PRECIS_CI_REF_MAX_AGE_SECONDS`
(default 24h). The age floor is the safety property, not politeness: a tree
whose work a sibling qlanded can be reaped while its own gate is still running,
and deleting that ref kills the run. Escape hatch `PRECIS_NO_CI_REF_REAP=1`
(remote untouched, worktrees still reaped); offline or unauthenticated is a
silent skip, never a hook failure.

All gate/test containers still share **one Docker VM**, so
`scripts/test` and the `scripts/ship` gate take a fleet-wide **gate slot**
(`scripts/lib/gate-slot.sh`) before the heavyweight work — before the
test-db container too, so a queued run waits empty-handed with a message
instead of holding a live db or OOM-killing a sibling's run at random
(exit 137 / silent pytest death mid-run, gr202193). The cap derives from
the VM itself (gr514466): `min(floor((MemTotal - 16 GiB) / 4.5 GiB),
NCPU / 2)`, min 1 — probed via `docker info`, with host sysctl/nproc as
fallback; 6 on the 47 GiB / 12-CPU OrbStack VM (a run peaks ~4.5 GiB).
`PRECIS_GATE_SLOTS` overrides. The slot dirs, the queue and the hold-time
stats live in the `precis-gate/` subdirectory of the git common dir
(gr742453), so every worktree of a checkout shares one
semaphore; a standalone clone (a factory attempt) has a common dir of its
own, and `PRECIS_GATE_SLOT_ROOT=<dir>` points it at the host checkout's
instead (the directory must exist, else the run refuses). Unset, an
attempt clone (`<host>/.claude/worktrees/slice-td<N>[-land]-j<M>`)
derives the host checkout's common dir from its own path, or refuses. A `--fast` run selects only no-DB tests, so
it starts no Postgres and takes no slot. Each gate/dev container also
carries a 24 GiB `mem_limit` (`docker/dev/compose.yaml`), so a runaway
OOMs alone and the kill is reported as OOM rather than a silent death.
`tests/conftest.py` also caps xdist at `limit / 5 GiB` workers (4 in the
24 GiB gate; `PRECIS_GATE_WORKER_MB` overrides) whatever `-n` asks for, and
a worker past its RSS alarm line — 3 GiB on Linux, 1536 MiB on macOS,
where the ~7 GB hosted runners share three workers and 3 GiB would never
fire before jetsam does (`PRECIS_TEST_RSS_ALARM_MB` overrides either, 0
disables) — records its worker ID, RSS, and test node ID in
`.test-hang-stacks/rss-<session>-<worker>-<pid>.log`
under the test checkout (gr788515). On Linux the reading is live RSS; on
macOS it is the process peak (`ru_maxrss`), which never falls, so the
logged node is the first test whose teardown observed the crossing — not
necessarily the test that allocated. The file survives a worker kill. In a
warm ship gate, retrieve it from `/app/.test-hang-stacks/` before the next
ship sync replaces `/app`. After the first report, each subsequent report
requires another 1 GiB of RSS growth. The controller prints the current
session's full alarm history and includes it in JUnit suite properties
when XML reporting is enabled. A worker can die before teardown samples
its RSS, and readings below the reporting thresholds leave no record.
The alarm history can therefore leave a crash unexplained.
At startup, the controller or serial session prunes RSS logs last modified
more than seven days ago.
Abandoned slots are stolen when the holder pid dies or after 45 min.

```
scripts/test                         # full suite (-n6)
scripts/test tests/test_x.py -k …    # subset; args pass through to pytest
scripts/test --fast                  # fast set (-m 'not db and not slow'), no Postgres
scripts/test --skills                # every tests/test_skill*.py — the
                                     # skill-only change's selector (gr514383)
scripts/test -m 'not slow'           # full-minus-glacial (skips the heavy cluster)
scripts/test --impacted              # ONLY tests your change affects (testmon)
scripts/test --selected              # the `ship --checked` selection via
                                     # scripts/impacted-tests: contract +
                                     # corpus/map + index (testmon if a map)
scripts/test --random tests/…        # shuffled order (pytest-randomly, seed
                                     # printed); PRECIS_RANDOM_SEED=N reproduces
scripts/test --durations=25 …        # profile: pytest prints the 25 slowest
scripts/test --shard 2/10            # bucket 2 of a 10-way split (what CI runs per job)
```

**Small selections run serial.** When every positional arg is a test file or
node id, the runner counts the collected items and uses `-n0` at ≤500 —
xdist worker bring-up (~5 s no-DB, ~24 s DB) outweighs the tests at that
size. Directories, bare `-k`/`-m` and the full suite keep `-n6`; your own
`-nN` always wins. A session that collects no `db`-marked item skips
template maintenance and the per-worker `CREATE DATABASE` entirely.

**Test-DB isolation.** Every pytest process (the session at `-n0`, each
xdist worker) clones the maintained `precis_test` template into a private
`precis_test_<uuid>` — the cross-process boundary — and within a process a
per-test `TRUNCATE … CASCADE` resets data. No test may fail because of the
order it runs in or a resource another test shares; `--random` is the
standing probe for order dependence, and a test that only passes in
declaration order is a bug to fix, not to pin. Details: the `tests/conftest.py`
docstring.

Host env vars do not cross the container boundary implicitly. `scripts/test`
forwards a fixed allowlist plus `PRECIS_TEST_ENV="NAME=value …"` pairs, and
every forward uses compose's explicit `-e NAME=value` form — never the bare
`-e NAME`, which would copy whatever value the host happens to have set
(the silent-passthrough trap behind gr513868; the one deliberate exception is
`PRECIS_TEST_PASSENV=FOO,BAR`, gr514238, which inherits named secrets by value; an unforwarded
`NANO_*`/`ESP32C3_*`/`PRECIS_PCB_*` var warns once on stderr). The full knob
list lives in `scripts/test --help`'s Env block.

The PASSENV exception relies on compose's bare-name form, pinned here
(gr514428, verified against a real container): `run -e NAME` copies the
host's current value for NAME into the container — the value never
touches argv or a log — and a NAME the host never exported is absent
inside the container (compose prints no warning). `scripts/test` warns
itself for a named-but-unset var; `tests/test_scripts_test_passenv.py`
asserts only the argv shape against a fake docker, so a compose change
to bare-name semantics would slip that test silently — this paragraph is
the contract.

`--shard K/N` (tests/conftest.py) hashes every test FILE into one of N
buckets (crc32 on the path, so every process agrees): a file's tests stay
together, so module/class fixtures build once per gate instead of once per
shard (me580555). The N shards partition the suite
exactly; check.yml runs the Linux legs as 10 parallel shard jobs (fixed since 2026-10-23; scripts/ci-shard-plan emits the count) so the gate's
wall-clock is one shard, not the suite. The `plan` job also emits the
partition as a `shard_files` map, so each shard collects only its own
~250 files rather than every xdist worker collecting the whole suite —
`--shard` stays on the command line as the safety net. Locally it is only for reproducing a
red CI shard — run the same `K/N` the failing job name shows.
Files are pinned to shards by measured time in `tests/shard_weights.json`
(files with no measurement — new or nightly-only — keep hashing, so the
partition stays exact); regenerate with
`scripts/shard-weights --run-id <run> <junit-dir-or-files>...` from the CI
shard junit artifacts (`junit-<N>-<K>`, e.g. `gh run download <run> -p
'junit-*' --dir scratch/junit`) when one shard drifts past ~30 min.
Its `seconds` map feeds `tests/test_ci_shards.py`'s balance check (each
table's predicted max within 5% of the mean) and per-file cap (a file
fatter than a shard's fair share is split per module, not pinned whole).

**CI shapes (check.yml, decided by its `plan` job).** The single source for
gate shape and duration: the ship gate's blocking verdict is the
~5-minute `gate-fast` leg (the old full-matrix blocking gate took ~90
min under fleet load, 2026-10-06); a docs-only diff takes ~5 min;
`scripts/ship --quick` lint takes ~3 min. Other docs link here instead of quoting
numbers. The ship gate
(`ci/**` and `release/**` pushes, PRs) is lint + mypy + a blocking
~5-minute `gate-fast` leg — 10 shards of the impacted/history/contract
selection on 3.13, 12 jobs (me580555) — then the whole non-nightly
suite as a non-blocking `soak` (the renamed test-linux job, 10 shards
at ≤5 parallel; a red leg is `release.soak_red` debt `round cut`
refuses on, never a veto). Ordinary `gate-fast` selections have a
25-minute job cap. When selection falls back to `FULL`
(`gate_fast_full=true`), `gate-fast` runs the whole non-nightly suite
with the existing Linux/soak 40-minute cap and skips the duplicate soak.
The FULL exception changes the time budget; test coverage and the blocking
verdict stay intact. Under the
release train `ci/**` is the harness gate: `scripts/ship --remote` pushes
there only for diffs the `scripts/ship` harness classifier counts
(`scripts/ship`, `scripts/test`, `scripts/lib/*`, `.github/*` — the
`HARNESS_DIFF` case is the canonical list) — every other diff lands
`--quick` and meets the blocking `gate-fast` selection at the release
cut, with the whole non-nightly suite behind it as the non-blocking
soak. A **push to
`main` runs the slim lane instead** (gr495187, Reto 2026-10-23 — "only
release branch gets ci"): `plan` + `lint` only, no shard matrix. A main
sha's shard verdict comes from the release cut made on it, the nightly, or
a `full` dispatch — the qland drift guard counts those. A diff
that touches only `docs/` and root `*.md` gets the **docs lane** instead of
the shards: one job of the fast set (`-m 'not db and not slow'`, no
Postgres), which holds the doc-reading tests (doc pointers, the secrets
sweep, backlog front-matter). Skills, `scripts/` and `.claude/` are not docs
for this purpose — tests execute them. The **full** shape (adds 3.12 and
macOS) runs nightly and on `workflow_dispatch` with `full: true` — trigger
one on demand with `gh workflow run check.yml -f full=true` (gr514905);
`scripts/nightly` is the local equivalent. A
platform-only break therefore surfaces the next morning, off the ship that
caused it. Windows is not supported or tested: its nightly leg was dropped
2026-10-17 (Reto: "nothing but trouble"). The `skipif(win32)` markers and
the `tests/test_posix_only_guards.py` walk remain until a separate cleanup
removes them.

The nightly coverage job sets `PRECIS_COVERAGE_RUN=1`, which caps xdist at
two workers in `tests/conftest.py`. Hosted runners lost communication
with six workers (gr564777), four (gr647528), and three (gr829660). Three
workers at the observed peak of about 5.4 GB RSS each leave no headroom
for PostgreSQL and the OS on the 16 GB runner. The job logs memory
snapshots and test names to diagnose runner losses.

The job pins coverage's `ctrace` tracing core (`core` in
`[tool.coverage.run]`) for `--cov-context=test`, so an upgrade of coverage
or Python cannot change it (gr831476). Coverage 7.15.2's sysmon core can omit hits when a later test executes a
site already measured on the same worker. The job deselects `nightly` and
`no_cov`. A timeout in the traced nightly cluster ends the coverage run
because worker restart is off. The job measures eligible `slow` tests
because gate-fast's measured tier can select them.

macOS splits the complete suite across two shards per Python version
(td568389): the unsharded run expired
at 67% after 72 minutes of tests plus 13 minutes of setup. The job cap is
180 minutes: shard 1 finished in 49–86 minutes and shard 2 was cancelled at
the old 90-minute cap on 17 legs between 2026-11-08 and 11-18. In run
44322386479, the nano board still occupied one of three workers when the
cap hit. The long-board cases now run in their own nightly job. The 2-way
split uses `tests/shard_weights.json`'s `"2"` table, initially estimated
from the existing Linux timing snapshot. Use the `macos-diagnostics-*`
artifacts to measure the split on macOS (gr647529).
The full shape is 28 jobs; one gate's blocking leg
beside it (12) fills the 40 slots exactly, and two concurrent gates
with both soaks live fit at 34. Named test output, durations, JUnit and hang-stack
artifacts expose failures and the slow tail.

`tests/conftest.py` defaults OpenMP and BLAS to two threads on macOS before
imports can load the native runtimes. This reduces potential memory pressure
from thread stacks and scratch space across xdist workers. The cause of gr829798
remains unconfirmed pending macOS diagnostics. The xdist message
`worker 'gwN' crashed while running` also occurs with OpenMP library-load
crashes (gr778235). Set both `OMP_NUM_THREADS` and `OMP_THREAD_LIMIT` before
starting pytest to raise the effective OpenMP cap above two. Set the
backend's own thread variable to override a BLAS default.

**A re-run-to-green hides the failed attempt's job logs (gr582947).**
Release-r241's full-shape run 42385833948 (2026-11-07) flaked a
`test-linux` leg on the `Dc1647` decimal-handle collision and was then
re-run; the random mint almost never collides twice, so the second
attempt went green and the run page now reads "Re-run triggered" +
`Status: Success`. From that point the failure existed only in JUnit —
in none of the output the usual tools read:

- **Logs are attempt-scoped.** `actions/runs/<id>/logs`,
  `gh run view --log`/`--log-failed` and the web UI's default view all
  serve only the LATEST attempt — green here. `scripts/ci-failed`
  inherits the blind spot: it reads `--log-failed` and the per-job logs
  endpoint, both latest-attempt, so a re-run-to-green run digests to
  "no failed-job log lines". The failed attempt's console output is not
  gone, it is one level down: `gh run view <id> --attempt <n>
  --log-failed` / `gh api
  repos/{owner}/{repo}/actions/runs/<id>/attempts/<n>/logs`, or the web
  UI's "Latest" attempt dropdown. `gh run view <id> --json attempt`
  reports the attempt count.
- **JUnit artifacts are kept per attempt.** Each shard leg uploads
  `junit-<N>-<K>` `if: always()` (check.yml); v4 artifacts are immutable
  and same-named copies from different attempts coexist under one run
  (a name lookup resolves to the newest, the artifacts API lists both),
  so the failed attempt's `junit-10-4` — the `<failure>` carrying the
  `Dc1647` NotFound — stayed downloadable after the green attempt
  uploaded its own. `gh run download <id> -p 'junit-*'` fetches every
  attempt's copy. `retention-days: 7` applies: after a week even the
  artifact copy is gone.

A random flake plus one re-run therefore yields a run whose visible
output is uniformly green while the failure survives only in a
downloaded artifact. When `ci-failed` shows nothing on a run reported
red, read the attempt count before concluding the log is missing — the
output isn't missing, it belongs to a superseded attempt.

**`--log-failed` waits on the whole run (gr728791).** `gh run view <id>
--log-failed` refuses a run still in progress — it yields nothing until
every job has completed, so a failed shard in a still-running matrix
cannot be read through the shared stream. Read the failed job's own log
instead (`gh api repos/{owner}/{repo}/actions/jobs/<id>/logs`, with
`--allow-escape-sequences` on gh ≥2.97), or just run
`scripts/ci-failed <id>` — it detects the in-progress run and takes the
per-job path itself.

**Pending main runs are replaced (gr479090).** Main's group never cancels a
*running* run (`cancel-in-progress` is false), but GitHub keeps at most one
*pending* run per group: a push that queues behind a running run replaces the
older pending one, which ends `cancelled` with zero jobs. Under a busy
fleet most main shas therefore never get even a lint verdict; a displaced
run's cancelled check-runs do not disqualify the sha either
(scripts/last-gated-main-sha drops them — a release gate or nightly verdict
on the same sha still counts). Don't expect a
specific main sha to be gated; to gate a fixed sha, cut `release/r<N>`
(`scripts/round cut --sha S`) — a release branch gets one group per ref with
`cancel-in-progress` on, so a fix push to the same `release/r<N>` cancels the
older run (only the newest head can deploy). Keying main by sha would give every push a verdict but cost a full
run per push (see the check.yml concurrency note).

Tiers, fastest to most complete — pick by what you changed:

- **`--impacted`** is the tightest inner loop: `pytest-testmon` maps
  test↔code and runs just the tests a working-tree change touches (the first
  run builds the map; later runs are sub-second when nothing relevant
  changed). Use it while iterating on a specific edit. It also deselects
  `slow` by default (gr261537) — testmon's map doesn't know the marker, so a
  central-module diff could otherwise pull the heavy cluster into a selection
  that is *also* forced to `-n0`, making impacted mode slower than a plain
  full run. Pass your own `-m` to override.
- **`--skills`** expands to every `tests/test_skill*.py` file — the quick
  selector for a change that only touches `src/precis/data/skills/` or the
  skill machinery (gr514383: an agent used to pick from 22 files by hand).
  It is a plain file selection — extra pytest args still pass through, and
  it gets the same small-selection auto `-n0` count as a hand-typed list.

- **`--fast`** runs the **fast set** — `-m 'not db and not slow'`: skips every
  test that touches a `store`/`hub` fixture (auto-marked `db` in
  `tests/conftest.py`) *and* the heavy `slow` compute cluster. Both exclusions
  matter — the two slowest tests in the whole suite are no-DB compute tests in
  the `slow` file, so `not db` alone would let them leak in. No Postgres is
  started, so it's Docker-DB-independent and finishes in seconds. It's the
  right gate for a change that can't touch a DB path — pure logic, formatting,
  docs, config, a CLI-arg parser. It is a *coverage subset by construction*: a
  change to any SQL/store path is exactly what it can't see, so it never
  substitutes for the full run there.

- **`-m 'not slow'`** keeps the DB suite but drops the `slow`-marked heavy
  cluster (real materials/chemistry/pcb compute — see the marker in
  `tests/conftest.py`). That one cluster dominates the suite's wall-clock, so
  this is a big cut while still exercising almost every code path. As of this
  change it is also the local ship gate's default lane — so all three local
  lanes (`--impacted`, `--fast`, the gate) now agree on deselecting `slow`,
  and CI is the only place that runs it. See below.

Neither of the first two substitutes for a broad run before shipping —
testmon's map can miss an indirect dependency, and `--fast` deselects the
entire DB suite.

`scripts/ship` (via `/land`, `/go`) runs the **authoritative** pre-merge gate
(`ruff` + `mypy` + `pytest`, in-container). Everything above is the fast loop
that gets you to a green gate cheaply — the gate is what actually decides
mergeability.

The typecheck has the same split. `scripts/test --typecheck` runs
`mypy src tests` in the dev container, where every extra is baked (torch,
fastapi, autocatpath, …) — that is the gate. A host
`uv run --frozen mypy <files>` now returns the same verdict for import
resolution: every first-party wheel package ships `py.typed`, `mypy_path`
includes `src` (so a stale/absent editable install can't phantom-fail a
first-party import), and the extras a bare host `uv sync` skips are on the
`ignore_missing_imports` override list in `pyproject.toml` — the overrides
only bite where the dep is missing, so container checking is unchanged.
Host mypy is an honest fast-loop check; the container run is still the
verdict (gr514869, gr514401, gr514976, gr515001). Extensionless scripts
ride `scripts_are_modules` (`[tool.mypy]`), so `mypy scripts/ship-wait
scripts/board` checks both in one call — before it, every extensionless
argument took module name `__main__` and a multi-script call died on
"Duplicate module named __main__" (gr515187).

**The local gate's default lane is `-m 'not slow'`.** The `slow` cluster is a
handful of tests holding a large share of wall-clock: on 2026-09-25 a full
local gate took 2h08m and spent 90+ of those minutes on the last ~5% of the
run, five of six xdist workers idle. At that duration `/go` could not win a
CAS race against a `/qland` burst — main moved underneath two consecutive
gates before either reached its squash-merge. So the local gate deselects the
cluster and `/go` gets its verdict in minutes.

What still covers it, so nothing is actually ungated:

- **check.yml's gate shape deselects only `nightly`** — the blocking leg
  is the ~5-minute `gate-fast` selection; every `ci/**` gate and
  `release/**` push then re-runs the whole non-nightly suite (the `slow`
  cluster included) as the non-blocking `soak`, whose red is
  `release.soak_red` debt `round cut`/`open` read and refuse on.
- The nightly full matrix runs the `nightly`-marked ids on 3.12 and
  macOS too.

Every test carries a 300 s pytest-timeout (`[tool.pytest.ini_options]`).
Known-long tests carry `@pytest.mark.timeout(N)` sized from CI worst times,
so a hang fails by name instead of the shard being cancelled (gr503084).

The trade, taken deliberately: a `slow`-cluster regression can reach the
cluster via `/go` and be caught by CI minutes later, rather than being
blocked before deploy. `scripts/ship --slow` (or `PRECIS_GATE_SLOW=1`)
restores the authoritative full set — use it when the change *is* in the slow
cluster's subsystem.

One interaction to know about: the full gate's diff-coverage check measures
only what the gate run executed, so deselecting the slow cluster removes
exactly the tests that cover the pcb/se/hexfold `src/` lines. A genuinely
well-tested change there can therefore fail diff-cover at 90%. `scripts/ship`
says so in the failure text; re-run with `--slow` before writing new tests.

**`nightly`: off the ship gate, on the full matrix.** Tests that take
≥30 s CI (the bar was >240 s before me580555's 5-minute gate-fast leg
made it moot) carry `@pytest.mark.nightly(reason=...)`: the gate shape
(`ci/**`, `release/**`, PRs) deselects them with `-m "not nightly"` in
BOTH legs — the gate-fast selection and the soak shards; the
full shape (nightly schedule, or on demand via `gh workflow run check.yml
-f full=true`) and local
`scripts/test` / `scripts/nightly` carry no filter, so the tests still run
there. Items are auto-tagged `slow` (tests/conftest.py), so every
`-m 'not slow'` lane skips them too — the marker lifts a test out of the
CI gate only, never out of a full run.

**A test longer than its job's cap gets its own nightly job.** A shard is
cancelled at its cap (Linux: 40 minutes on a gate, 60 on the nightly) with
no verdict for anything
still queued behind the long test, so a test whose own `timeout` mark
exceeds the cap can never report there. The three nano boards of
`tests/test_pcb_examples_route.py` (25–90 minutes each) are skipped unless
`PRECIS_PCB_LONG_BOARDS=1`; check.yml's nightly `long-boards` job sets it
and runs exactly them, one xdist worker per board, under a cap sized from
the longest board's timeout mark. Locally:
`PRECIS_TEST_ENV="PRECIS_PCB_LONG_BOARDS=1" scripts/test
tests/test_pcb_examples_route.py`.

## Stale image: lock-pin skew refuses the run (gr564507)

`scripts/test` runs pytest against the venv **baked into** the precis-dev
image — fast, but stale the moment `uv.lock` moves past the last
`scripts/build-image precis-dev`. The in-container preflight
(`scripts/lib/check-lock-pins.py`) compares every installed runtime dist's
version — and git commit, for git-sourced deps — against the lock. It only
*warns*: in the gr564507 incident an image carrying autocatpath 0.43.0
against a 0.48.0 pin warned, then ran a 31-minute full suite that failed
on an engine-versioned fixture — the environment, not the change.

For `scripts/test`, `tests/conftest.py`'s `pytest_configure` imports the
**same** `check-lock-pins.py` and exits with a usage error
naming each skewed package — marked as a *version* skew or a *revision*
skew at the locked version — plus the repair. The refusal lands before
collection and before any fixture touches the database; note that
`scripts/test` has already started the throwaway `precis-test-db`
container by then — that step belongs to the runner, not to pytest, so
the refusal saves the suite, not the DB start. A check that cannot run
(missing lock, malformed metadata, a checker error) refuses too: an
unverified environment is not a clean one. A skewed image can therefore
warn at preflight and then stop before producing a test verdict. The hook
identifies `scripts/test` by the runner's always-exported
`PRECIS_TEST_AUTOBRIDGE` setting, including when bridging is disabled.
Direct pytest invocations use their own environment setup. This lets
pre-qland run its source-only lint checks before the next test image is built.

A builder whose `scripts/test` stack will not start reports
`tests: NOT RUN` and starts nothing itself: the brief forbids an ad-hoc
`docker run` test database, and results from a database no admission
controlled are not counted (gr824711).

On a fleet builder, the lock-skew refusal supplies the final handoff line
`tests: NOT RUN — builder image stale: coordinator task` (gr815620).
`run_slice` can release the lease without charging an attempt when an
otherwise normally completed session ends with that receipt, or when
worker-run acceptance tests exit with the lock-skew diagnostic. The
heartbeat withdraws `gate_image` when the image's
`precis.uv_lock_sha256` label differs from the deployed checkout's lock.
Its `gate_image_lock` metadata carries both checksums.

**The repair is `scripts/build-image precis-dev`.** For a git-pinned dep
the check accepts only an install that records the locked commit in
`direct_url.json`; a rebuild bakes exactly that, running with the
credential the setup already has — the private catpath fetch reads the
host's `GH_TOKEN` (`gh auth token`) as a BuildKit build secret, which
never lands in an image layer or the test container's env. If the
credential is missing (`gh auth token` empty), run `gh auth login` — or
export `GH_TOKEN` directly — and rebuild. The dev rebuild requires a full
autocatpath Git commit from `uv.lock` before starting Docker. If it refuses,
restore the lockfile from the revision being tested and retry.

The **local-wheel UV_WITH overlay** from the gr564507 postmortem stays a
diagnostic only: a wheel's `direct_url.json` records no git commit, so
the check still reads the env as skewed and the suite refuses. It runs
solely under the explicit override — `PRECIS_TEST_ENV="PRECIS_LOCK_SKEW_ALLOW=1"
scripts/test …` — and any verdict it produces is **not authoritative**.

Never repin an expected fixture hash to the image: the fixture pins the
locked engine, and skew is an environment fault.

## macOS-only paths the container can't reach (gr514906)

`scripts/test` runs everything in a Linux container: bash ≥4, GNU
coreutils, `timeout(1)`/`flock(1)` present, `uname -s` = Linux. The same
`scripts/*` also run on macOS hosts (ship, fleet, hooks, the cluster's
launchd nodes) under stock `/bin/bash` 3.2 and the BSD userland — and the
legs that only exist there never execute in the gate:

- **bash 3.2 dialect itself.** A construct bash 3.2 mis-parses can't be
  caught by executing it in the container; `tests/test_bash32_gotchas.py`
  is a *static* ratchet (scans `scripts/` for banned bash≥4 syntax), not
  an execution test.
- **`scripts/lib/gate-slot.sh`.** `_gate_mtime`'s BSD `stat -f %m` leg —
  GNU `stat -c` runs first because GNU `stat -f` dumps the filesystem
  table before failing, so the order is load-bearing — and
  `_gate_slot_capacity`'s Darwin fallback (`sysctl -n hw.memsize` /
  `hw.ncpu`, reached only when `docker info` is absent).
- **`scripts/lib/docker-disk.sh` `_docker_disk_bounded` and
  `scripts/ship` `_locked_net`.** The perl-alarm deadline exists because
  macOS ships no `timeout(1)`; perl happens to exist on Linux too, so the
  same code runs both sides, but it is the *only* bound on macOS — a
  Linux-only alternative (`timeout`, `flock`) would silently regress to
  unbounded.
- **Locks.** `scripts/ship`'s ship lock and `gate-slot.sh`'s counting
  mutex are `mkdir` atomics precisely because macOS has no `flock(1)`.
- **`uname` branches.** `scripts/cluster-ping` (`uname -s` = Darwin),
  `scripts/ship`'s `GATE_SYNC_EXTRAS` (`uname -m` arm64 drops the
  struct-search extra).

How they're covered anyway: the staged-script tests shadow the platform
probes as bash functions on PATH (`tests/test_gate_slot_fairness.py`
stubs `uname`, `sysctl`, `docker info`, `nproc`), so both legs of a
branch run on Linux — at the cost of a stub that can drift from real BSD
behaviour. The only ground-truth coverage is the full shape's macOS leg
(nightly, `workflow_dispatch full=true`), which surfaces a platform-only
break the next morning.

To exercise a path for real before shipping it, run the script tests on
the macOS host: `uv run --frozen pytest tests/test_<file>.py` — the
staged scripts exec under `/bin/bash` 3.2 with the real BSD userland, so
a bash-4-ism or a GNU-only flag fails for real instead of passing under
container bash. Keep it to the pure-script test files (staged `scripts/*`
plus fake PATH bins — the `tests/test_scripts_test_*`,
`test_gate_slot_*`, `test_docker_disk_*`, `test_cluster_ping`,
`test_bash32_gotchas` cluster); the wider suite still needs the
container (the host venv is torch-free and has no test DB).

## The gate container's git can't see the checkout (gr581556)

`scripts/test` and `scripts/ship` run pytest where `git` cannot see the
repo under test: the warm precis-gate gets `git archive HEAD` (no `.git`
at all) and the bind fallback mounts a worktree whose `.git` file names
a gitdir outside the mount. A test that shells `git` at the checkout —
`rev-parse`, `ls-files`, `status` with no `-C`/`cwd`, or either pointing
at the repo root — exits 128 there while CI (a real checkout) stays
green, which is how seven selected tests reddened every
`scripts/ship --checked` on 2026-11-07. Declare such a test with
`@needs_repo_git` (from `tests/_repo_git.py`; skip where
`rev-parse --git-dir` fails, fail under `CI=true`) or give the call a
no-checkout fallback like `test_ruff_scripts_excludes`' walk;
`tests/test_repo_git_guard.py` (in the checked CONTRACT set) flags any
unmarked repo-targeting spawn. Git calls against a `tmp_path` repo or a
stub `git` on PATH need nothing — the container has the binary, just not
the metadata.

## Long runs: `--bg` then `--await`, never a hand-rolled log poll

A gate-length run outlives a foreground tool call. `scripts/test --bg` detaches
and prints a run id; `scripts/test --await <run-id>` blocks in bounded chunks
until it finishes. Don't invent a `tail`/`grep` over the run log to decide
pass/fail — a `grep` that matches nothing returns the same silence whether the
suite passed, is still running, or died.

(Mined 2026-09-29: 22 of 23 sessions that touched a backgrounded run already
used `--await` correctly, because the detach message echoes the exact poll
command — the affordance teaches itself. This section exists only because
this doc, the canonical "how to run tests" page, never mentioned the
mechanism at all.)

## Raw SQL ⇒ a real-PG test — FakeStore is blind to SQL

**Any route or handler that builds/executes raw SQL must have at least one
test that runs that SQL against real Postgres.** The FakeStore doubles in
`tests/_fakes.py` return canned rows without parsing SQL, so they pass
happily over a broken query — wrong paramstyle, a literal `%` in a
parameterized `LIKE` (500s on real psycopg, invisible to FakeStore — the
`psycopg_percent_like_fakestore_gap` gotcha), a column renamed out from
under a string literal.

The shape: a `tests/precis_web/test_<module>_sql.py` companion using the
real store fixture — `test_status_sql.py`, `test_tags_sql.py`,
`test_smartdraft_sql.py` are the precedent. It doesn't need to re-test the
route's logic (FakeStore tests keep doing that cheaply); it needs to
*execute every raw query at least once*, including with adversarial input
(`%`, `_`, quotes) anywhere user text reaches a pattern.

When review or a new route adds raw SQL with FakeStore-only coverage,
that's a gap to fix in the same change, not a follow-up.

See also the `test_leak_hardfail` / `docker_wedge_test_creds` /
`test_db_shared_singleton` gotchas for specific failure modes this harness
guards against or can trip on.

## `monkeypatch.undo()` drops the autouse stubs too

`monkeypatch.undo()` inside a test restores **every** stub the shared
monkeypatch instance applied — including autouse fixtures such as a
shared rate-limiter grant — not just the test's own `setattr` calls. A
test that undoes must re-stub whatever the autouse fixtures provided
afterwards (`tests/workers/test_fetch_oa.py::_shared_limiter_grants`
documents the shape, gr514128). To drop only one stub, scope it on a
local `pytest.MonkeyPatch()` context instead of the shared fixture.

## Monkeypatch the call site, not the definition

`monkeypatch.setattr` replaces a **name binding**, so patch the module the
call site looks the name up in — which is not always the module that
defines it (gr515711). `precis.store._pcb_ops` used to define
`_validate_pin_declarations`; after the move it calls
`pcb_rows.validate_pin_declarations(...)`, so patching
`precis.store._pcb_ops._validate_pin_declarations` silently does nothing —
the module attribute gets set and nobody reads it. The rule: find the
actual call expression, patch the object *it* names
(`precis.pcb.rows.validate_pin_declarations` here). A stale patch is
silent: the test only surfaces it when the fake was expected to be called
and asserts so — a test that doesn't observe the patched effect can't tell
the patch never bit.

Two lazy seams behave the same way:

- **Plugin modules reached via `importlib.import_module`** (the
  `precis.quest` → `precis_pathway` boundary, e.g.
  `window_objectives._staircase_routes`): `import_module` reads
  `sys.modules` first, so `monkeypatch.setitem(sys.modules,
  "precis_pathway.staircase_routes", fake)` (or `None` for absent) is the
  supported seam — see `tests/test_window_objectives.py::_fake_routes`.
  Patching `window_objectives.staircase_routes` does nothing: the module
  never binds that name.
- **PEP 562 module `__getattr__` lazy names** (`precis.cli._parse_interval`,
  `precis_geom.pcb.local`, the `hexfold` verb modules): `__getattr__` fires
  on *attribute access* (`mod.name`, `getattr(mod, name)`, `from mod
  import name`) but **not** on a bare global read inside the module's own
  functions — `LOAD_GLOBAL` consults the module dict then builtins and
  never calls `__getattr__` (gr515806). So code inside the lazily
  exporting module that must stay patchable resolves the lazy name through
  `getattr(sys.modules[__name__], "name")`: the module dict is consulted
  first (a `monkeypatch.setattr(mod, "name", fake)` write wins), and the
  miss still falls through to `__getattr__` for the real lazy resolution.
  A function-local `from pkg import name` also takes a snapshot the
  tester's later `setattr(pkg, "name", …)` won't rewrite for code that
  already bound it — prefer the `sys.modules` lookup when the binding has
  to stay live.

## Lint/type traps in test and shim code

- **Intentional re-export: `# noqa: F401` + a reason** (gr515471). A
  private-name re-export for tests or a deliberate alias lints F401 unless
  marked: `from precis.pcb.rows import normalize_pad as
  _normalize_local_footprint_pad  # noqa: F401  re-exported for tests`
  (`src/precis/store/_pcb_ops.py`). Always carry the trailing reason —
  `(re-export)`, `(fixture)`, `re-exported for tests` — so the next reader
  doesn't "fix" the unused import.
- **Fake module objects need `Any`, not `# type: ignore`** (gr515807).
  `ModuleType` has no attribute for your injected callable, so
  `mod.call = f` is `attr-defined` — and the ratchet
  (`tests/test_type_ignore_ratchet.py`) counts every ignore. `setattr`
  dodges mypy but trips ruff B010. The working pattern annotates the fake
  itself: `mod: Any = ModuleType("fake_mod")` (or `cast(Any,
  ModuleType(...))`, `tests/test_pcb_rows.py::_fake_client`), then
  attribute assignment is unchecked. Injecting the fake into
  `sys.modules` via `monkeypatch.setitem` keeps the
  `import`-machinery-resolution honest for the code under test.
- **`ruff format` detaches a trailing `# type: ignore` on a wrapped
  lambda** (gr515508). `client.call = lambda *a, **k: f(...)  # type:
  ignore` reflows to multiple lines with the ignore stranded on the `)`
  line — mypy then reports both `attr-defined` (the now-unignored
  assignment) and `unused-ignore` (the stranded comment). Use a named
  `def` for the fake; it reflows cleanly and reads better anyway.
- **Narrowing `Store | None` in tests:** `hub.live_store` /
  `rt.live_store` return `Store` and raise on a stateless build — no
  `assert store is not None` and no second `store` fixture needed
  alongside `runtime_with_store` (gr515820).

## Per-kind `insert_ref` invariants — `tests/_refs.py`

Two invariants surface only as insert-time failures when a test hand-rolls
`insert_ref` (gr515818, gr515819):

- `kind='gripe'` needs a valid `STATUS:` tag in the **same transaction** —
  migration 0176's deferred `gripe_status_check` fires at COMMIT. Use
  `insert_gripe(store, title, status='open')`.
- Slug-addressed kinds (`kinds.is_numeric = false`, checked by
  `Store._validate_slug_for_kind`) refuse `slug=None` — draft, paper,
  skill, plan, figure, mermaid, make, structure, rxn, meeting, pres,
  book, edgar, patent, email, material, part, code, decision, design,
  markdown, plaintext, tex, tool, repo, project, conv, checklist,
  component, datasheet, math, news, oracle, orcid, cfp, issue, cad, chem,
  pcb, web, websearch, wikipedia, youtube, perplexity-reasoning,
  perplexity-research, research_report (`SELECT slug FROM kinds WHERE NOT
  is_numeric` for the live list). `insert_draft(store, slug, title)`
  covers the common one. Numeric kinds — gripe, todo, finding, job, … —
  take `slug=None`.

## Adding a kind (or changing its `placement`): the ratchet checklist

The pinning tests live in files the change never touches, so `--impacted`
misses some. Before shipping run
`scripts/test ./tests/test_kind_totality.py ./tests/precis_web/test_item_view.py`.

1. `tests/test_kind_totality.py::test_artifact_kind_fallback_matches_live_role_derivation`
   needs `precis_web/item_view.py::_ARTIFACT_KIND_FALLBACK` updated; then
2. `tests/precis_web/test_item_view.py::test_artifact_kinds_falls_back_when_hub_is_none` (and `…_on_hub_error`)
   (two tests) hardcode that list alphabetically. Fix both or each reds the
   other.
3. `tests/test_handle_registry.py` (`EXPECTED_PERSISTENT_KINDS`) and
   `tests/test_mcp_verb_kwarg_parity.py` (`_EXEMPT`).
4. A new `json`/`jsonb` column goes in
   `tests/test_schema_design.py::JSONB_COLUMNS` with a justification.
5. A migration-seeded registry table needs `tests/conftest.py`
   `_PRESERVE_TABLES` membership (a table outside `public` is listed as
   `schema.table`; the reset covers every user schema except `vault`) and
   an `_ensure_<kind>_seed` helper next to
   `_ensure_material_seed`. Missing the first is a silent false-green: the
   per-test TRUNCATE wipes the seed and writes mint "proposed" rows instead
   of resolving `core`. Pin it with a test that a known seeded row is still
   `status='core'`.

## Coverage posture: diff-gated, never %-tracked

A repo-wide coverage percentage is still not a merge criterion — a big
number on a mature tree proxies nothing. What **is** gated (since
2026-08-24): **changed `src/` lines must be executed by a test.** The
full-suite ship path (bare `scripts/ship`, `--full`; no longer `/go`, whose
gate is release CI — gr692382) runs pytest under
pytest-cov in the gate container, then `diff-cover` on the **host** (the
warm gate container has no `.git` — source arrives via `git archive`, so
the container can't compute the diff; `relative_files = true` in pyproject
makes one `coverage.xml` valid in both places). Under
`PRECIS_DIFF_COVER_MIN` (default 90) the ship dies with the untested
changed lines listed. `/land --impacted` is exempt — its testmon-narrowed
run would under-count by construction. `PRECIS_DIFF_COVER_MIN=0` is the
deliberate override; say why in the ship message. Defensive-only lines
(`TYPE_CHECKING`, `NotImplementedError`, `@overload`) are excluded via
`[tool.coverage.report] exclude_also` — extend that list rather than
sprinkling `# pragma: no cover`.

Execution is necessary, not sufficient: the real-PG-companion-test policy
above still stands (a covered line through FakeStore proves nothing about
its SQL), and the mutation pass below is what checks that covering tests
actually *assert*.

## Judging effectiveness (instead of a coverage %)

A big suite (~11k tests) earns its keep only if it *catches* things and
doesn't just *cost* things. Two cheap, honest signals — neither is a gate,
both are periodic:

**Time sink — profile, don't guess.** `--durations=N` is already wired
through (`scripts/test --durations=25`). Run it when the suite feels slow and
read the tail. The dominant cost is per-DB-test setup (template-clone +
per-test `TRUNCATE`), so the usual finding is a test that pulls a
`store`/`hub` fixture but only asserts pure logic — it pays for Postgres it
never uses. Fixing those is the highest-leverage runtime win: swap
`store`/`hub` → `hub_stateless`/`runtime_stateless` (no-DB fixtures in
`tests/conftest.py`). That both shrinks the slow suite *and* moves the test
into the `--fast` set. Don't delete tests to go faster; re-home the
mis-classified ones.

**Catch power — mutation, budgeted on the ship path + spot-checks on demand.**
Line coverage says a line *ran*, not that a test would *fail* if it broke —
and execute-but-barely-assert is the characteristic failure mode of
agent-written tests. Two tools:

*After a `scripts/ship --mutate` full-gate ship (advisory; `/go` no longer
runs it):* `scripts/mutate-diff` mutates only the
just-shipped commit's **covered** changed `src/` lines and runs each mutant
against just the tests that covered that line (per-test contexts recorded by
`scripts/ship --mutate`), capped by `PRECIS_MUTATE_MAX` (20) and
`PRECIS_MUTATE_BUDGET` (600s). A sampled survivor is escalated and re-run
against the full covering set before being reported, so a plain `SURVIVED`
line is a claim about all covering tests, not the 5-test sample — a change
your tests don't notice, harvested as a residual in `/go` step 10. Only a
note ending `UNVERIFIED, may be a false survivor` (the re-run hit its budget
or timeout) needs hand-checking before filing: apply the mutation and run
the module's tests yourself.
Diff-targeting is why it stays cheap: mutmut mutates whole files and can't
use the gate's coverage contexts for test selection.

*Whole-module spot-check (manual, periodic):* when you want a deep read on
one risk-dense module rather than a diff, run mutmut over it in a dev
shell:

```
# in a dev shell (scripts/dev); pick ONE hot module, not the tree.
# mutmut 3.x takes the path positionally (v2's --paths-to-mutate is gone).
uv run --with mutmut mutmut run src/precis/<module>.py
uv run --with mutmut mutmut results        # survivors = untested behaviour
```

Survivors are the honest to-do list: each is a code change your tests don't
notice. Target the risk-dense modules (review-tier logic, SQL builders,
routing/threshold math), not everything. A surviving-mutant report is a
sharper "are these tests effective?" answer than any coverage number — the
diff pass keeps new code honest per-ship; this spot-check is for auditing
stock.

**What caught a real bug — leave a one-line trace.** When a red gate (or a
`--fast`/`--impacted` run) actually stops a real defect from shipping, note
it in the fixing commit's subject (`fix(x): … caught by test_y`) or the
test's docstring. Over months `git log --grep 'caught by'` becomes the
ground-truth map of which tests earn their runtime — no separate tracker to
maintain and rot.

## Characterization budgets — assert what you measured, not what you hoped

For anything discretisation-dependent (mesh quality, solver iteration
counts, numerical residuals), the useful assertion is the number you
actually got plus headroom, not the number you wish were true. A test
asserting an aspiration fails on arrival and gets weakened until it
passes, which leaves a test that no longer means anything; a test
asserting measured behaviour with a stated budget fails only on *drift*,
which is the event worth knowing about.

Write the measured value into the message, so a future reader can tell
the budget from the observation:

```python
budget = 0.10 if n % 2 else 0.55       # measured: odd 0-5.6%, even 18-49%
assert sliver_frac < budget, (
    f"{name} n={n}: {sliver_frac:.1%} near-degenerate -- budget {budget:.0%}. "
    "A sharp rise means the sampling tie-break or wrap indexing regressed."
)
```

Two rules that fall out of it:

- **Never `== 0.0` on a computed float.** Enforced for the numeric suites
  by `tests/test_no_float_equality_in_numeric_tests.py`. Slice 1 of
  `precis_surface` shipped a degeneracy test asserting `area == 0.0`
  that passed vacuously against triangles of area 9e-23 — twenty orders
  of magnitude below the median, and never bit-exactly zero.
- **Know which of your invariants are combinatorial.** They hold
  regardless of the geometry and therefore cannot detect a geometry bug.
  The angle-defect total of a closed triangle mesh is `2*pi*chi` for
  *any* vertex positions, so it stayed correct to 1e-13 across a bug that
  made every per-vertex defect wrong by three orders of magnitude. An
  invariant that cannot fail is not a check; pair it with one that reads
  the distribution.
