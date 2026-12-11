"""``land_slice`` — the lander: land one finished slice branch (dark factory).

Spec: `me692430` § "Branches: who merges what, how"
(the builder commits on its branch only; the lander lands it with
``scripts/ship`` and drops its folder). Mechanical: no
LLM. :mod:`precis.workers.job_types.run_slice` mints one of these (idem key
``land_slice:td<id>``, a child of the slice todo, pinned to the host whose
hub holds the build) once a build session exited clean, its work was pushed
to the hub and its branch passed the deny-path check. The land re-checks the
resolved deny set before launching ship — the last gate (gr645524): a denied
diff is refused with the ``human_only_hit`` stamp, so the tick's ruling ask
opens on the frozen branch rather than a rebuild that can never land. One
named exception (td659522): the ``autocatpath_min_version`` line of
``deploy/group_vars/all.yml`` in a pin-bump node's own commit, proved by
:func:`pin_bump.land_refusal` (:func:`_pin_exempt`).

**The land's own folder** (gr741695, :mod:`._slice_ws`). The builder's
folder is gone by the time the lander runs, and the lander never enters a
folder another job made: :func:`submit` cuts a fresh clone,
``_slice_ws.attempt_dir(root, todo, <this job>, ROLE_LAND)`` (``slice-td<id>-
land-j<job>``), from the host's hub at ``params.head``, the commit to land,
which the hub holds under ``params.ref``
(:func:`_cut_land_folder`, :func:`_land_start`). The hub's copy of the land
target is synced from GitHub first (``sync_hub``); ``params.worktree`` is
ignored. ``head`` must be the ref's tip or an ancestor of it — the ref may
carry a ``wip:`` snapshot on top, and the land takes ``head``; a ref that no
longer holds it, a ref the host's hub lacks or an unreadable hub fails the
land attempt-free under ``infra-land`` with the workspace layer's message
(:func:`_fail_workspace`), nothing landed. A land minted before the switch
has no ``ref``: its work is looked for in the hub's own
``refs/factory/build/<id>/0`` (deleted and imported again when it does not
hold ``head``), then in the host checkout's local ``slice/<id>`` (fetched
into the hub from the checkout's path when it holds ``head``), then on
GitHub under ``refs/factory/slice/<id>`` (``import_legacy``); ``head`` falls
back to ``meta.pending_land.head``, else that ref's tip. What the cut
resolved (``{head, ref}``) goes on the job meta (:data:`LAND_START_KEY`) for
the conflict stamp. The clone's ``origin`` is
then set to the repository's GitHub url (what the mirror's url rewrite and
``scripts/ship`` expect; the cut pointed it at the hub) while the base's
tracking ref it fetched stays. A folder that already exists under the job's
own name is the job's when a ship was ever launched in it (the job's
``meta.compute_handle``, a proven launch, or the ship's log or exit file in
the folder; :func:`_launch_on_record`): a job resumed after an outage, or
adopting a ship it launched, re-enters it and cuts nothing. A folder with no
launch on record and no ship behind it is an unfinished cut (the worker died
between the cut's rename and its last step): it holds nothing of its own, so
it is dropped and cut again. Everything from there to the end
of the ship runs in the clone exactly as it did in the builder's worktree —
locks, ``index.lock`` handling, the release sync, the stack sweep, the
mirror populate, the drift preflight, the launch and the verify phases; only
the ``slice-main-td<id>`` probe tree stays a worktree of the host checkout.
The clone's git dir is ``<clone>/.git`` and is its own: nothing in it is
shared with another land or with the host checkout, so the land's ``precis-
land.lock`` for a clone lives in the host checkout's git common dir, one
file per todo (:func:`_land_lock_where`) — what it serialises was only ever
two ships of one slice (the old file sat in each slice's own worktree
gitdir), which share the todo's mirror. Its stamp names the folder
(``tree=``), and a ship of the same todo running in another job's folder is
a retryable busy, not an adoption. The lock file is removed when the land
that held it ends and nothing holds it (:func:`_unlink_land_lock`); a lock
counts only when the file locked is still the one at the path
(:func:`_try_land_lock`), which is what makes the removal safe. A PR land
(``params.pr``) keeps its worktree and the old per-gitdir lock. After a land
the task's ``meta.build_floor`` is this land job's id (stamped when the land
record starts and again by the cleanup): an attempt ref below it is never
continued from, whatever the cleanup could delete. The main probe syncs the
hub's main from GitHub before refreshing the host checkout's ``origin/main``
from it, and skips the refresh when the sync cannot say.

Detached submit/poll pair under ``ssh_node``, like ``run_slice``:

* :func:`submit` reads the squash subject (:func:`squash_subject`): the
  brief's stated ``subject:`` line (:func:`_node_subject` — the todo body,
  then the newest ``brief:``/``handoff:`` comment) when present, else the
  last non-test/wip commit; its trailing handle list is made to carry
  ``(td<id>)`` so ``scripts/lib/land_notify.py`` moves the todo, the
  whole capped at :data:`SUBJECT_CAP` characters cut at a word boundary
  (gr574383). Then it launches
  ``scripts/ship --quick "<subject>"`` detached in the land's clone
  (``PRECIS_SHIP_BIN`` overrides the
  path; ``PRECIS_SHIP_VERBOSE=1`` so the log holds the whole transcript;
  ``PRECIS_GATE_N`` caps the checked gate's xdist workers at
  :func:`test_nproc` — ``PRECIS_LAND_TEST_NPROC``, default 3 — because a
  static-wide selection on the agent host OOM-killed a worker twice, gr567471;
  ``PRECIS_TEST_NPROC`` carries the same count to any ``scripts/test``
  run inside the ship). Every child the lander spawns starts from
  :func:`land_env` — an allowlist env, never the worker's whole env, so
  no DB DSN or vault variable reaches a gate — and the launches that
  fetch, push or call ``gh`` additionally get the factory credential
  wiring (gr659929): the lander's own drift preflight and branch push
  (trusted code) get :func:`precis.workers.factory_git.git_auth_env`.
  The lander's own git calls go through :func:`_git`, which runs the
  same allowlist scrubbed of credential names with hooks off — never
  the worker's ambient env — and its authenticated transports (the
  mirror populate and sync, the branch push, the cleanup's
  origin-branch delete) run in the mirror's fresh ops gitdir so no
  branch-writable config or hook meets the token.
  Ship is different: its host-side steps run the *branch's* scripts, and
  no process-table rule can separate their git calls from ship's own
  (review td660513 on the broker that tried — depth-authorized asks
  still answered a gate child's ``git credential fill``, and the broker
  itself was branch-importable through a root ``precis/__init__.py``).
  So ship gets **no credential at all**: the lander keeps a bare mirror
  of the land refs in the main checkout's ``scratch/``
  (:mod:`precis.workers.factory_git_mirror`) — one directory per launch,
  so a sibling land's populate can never refresh away this launch's
  unsynced squash — refreshes it from GitHub under the token at launch,
  and gives ship env-config url-rewrite entries pointing every git
  transport contact with the real origin URL at the mirror — ship
  fetches, squashes and CAS-pushes exactly as before, against the
  mirror. Every credential-bearing call runs through the trusted
  boundary — a fresh ops gitdir, hooks off, no system/global/local
  config, no ``refs/replace`` substitution — because the mirror, the
  clone's gitdir and the host checkout's common dir are all
  branch-writable; and
  every GitHub answer is compared
  against an ``ls-remote`` oracle no on-disk config can redirect. The
  launch tips that CAS those pushes persist beside the mirror — never
  in the branch-writable tree — and mirror mode itself persists on the
  todo's meta (:data:`FACTORY_MIRROR_KEY`), out of every same-uid
  file's reach, so an adopted handle's sync still fails closed when
  the launch files are gone (review td660513, second pass: the pair
  was deletable by the very gate code the boundary exists for).
  Ship's green exit is not the land: the
  lander then pushes only the refs ship moved to the real origin, each
  leased on the tip GitHub held at launch, each required to equal the
  sha ship reported and to descend from its tip; a lost race or a
  mismatch defers the land (short backoff, then ship re-runs against a
  fresh mirror) and a sync failure never records a land origin does not
  hold — while the post-land effects ship already wrote or would write
  (``origin/*`` refs, a fast-forwarded local main, land_notify's
  todo/gripe marks) are repaired, refused or held until the push
  verifies: the notify marks ride ``PRECIS_LAND_NOTIFY=0``/
  ``PRECIS_GRIPE_NOTE=0`` and the lander posts them itself, the
  ``origin/*`` refs are reset to GitHub's real tips on a deferred sync,
  and the local-main advance is refused outright by a PATH-leading
  ``git`` shim in ship's env — the lander replays it with
  :func:`precis.workers.factory_git_mirror.advance_local_main` after
  the sync, because a best-effort rewind cannot cover a crashed worker
  or a blind GitHub (review td660513, second pass). The token reaches
  only the lander's own git calls — never argv, never a ship env name,
  never an fd — and the gates (the verify ``scripts/test``, the
  selector, the collect probe) run branch code on the host under the
  bare allowlist, credential-free.
  A branch carrying nothing at all — no commit
  ahead and no net diff, the fix already on main by another route —
  gets no ship: submit returns the ``no_land`` handle and the poll
  writes the same nothing-new record, done not red (gr648125).
* :func:`poll` waits for ship's exit. Green: the landed sha (ship's
  ``shipped — landed on main:`` line, else ``git rev-parse origin/main``)
  goes on the job (``meta.landed_sha``); a ``landed: <sha>`` comment and
  ``STATUS:done`` go on the todo only when land_notify did not already
  write them (its comment is the todo's newest) — a pin-bump node keeps
  its STATUS until its gate image carries the pin (td659522 F7: ship ran
  with land_notify held, the lander writes the subject's other handles,
  and ``pin_bump``'s image wait closes the node); the sha is written into
  the plan's pending ``sha-in-prod`` gate (:func:`pending_gate`). When ship
  took its nothing-new guard (:func:`nothing_new`: the branch's tree equals
  origin/main's, nothing squashed) no sha is the slice's: the todo closes
  with :data:`NO_DIFF_NOTE` and no PR is closed (gr561142: main's head is
  another land's commit); the gate stays pending — unless the todo's own
  ``landed:`` comment still names a sha, a reland after the first land's
  gate write died mid-job, which fills it from that comment (gr576154) —
  never one older than the ``handoff: review: REVERT`` a revert verdict
  leaves on the todo: that sha is the reverted commit (td626034).
  The land that fills a
  ``gripe-fix`` plan's gate also moves the plan's gripe to the verify rung
  (``resolved: <sha>`` + ``STATUS:verify``, :func:`_notify_gripe`;
  gr561932), so ``gripe_validate`` closes it once the sha is on prod. The
  land that fills a ``todo-build`` plan's gate (a root with
  ``meta.source_todo``) puts a ``landed: <sha>`` comment on that source
  todo and leaves it open (:func:`_note_source_landed`): the subject's
  handles skip it (:func:`_deferred_notify`, with ship's land_notify held,
  :func:`_holds_notify`) and the tick closes it once the sha is in prod
  (``plans.todo_chain.close_source``). Then
  cleanup (:func:`_cleanup`), keyed to THIS land's journal (rule iv as
  narrowed in round 7a-2: a land removes only what it recorded creating,
  by exact path or id, before creating it): the land's clone is dropped
  (:func:`_slice_ws.drop`: its ``precis-test-slice-*`` compose project
  down with ``-v``, then the directory), exactly the attempt ref it cut
  from is deleted from the hub while it still holds the recorded sha, and
  ``meta.build_ref`` is cleared on the task (a ref left behind would start
  a later attempt from commits already landed; the build floor makes any
  other ref unreadable). A PR land's worktree and branch go only when this
  land made them. An identically named directory, volume or ref the
  journal does not name is left alone, and so is the origin branch the
  builder pushed — no land creates it. A cleanup step that fails is
  reported in the summary, not a job failure: the land is real. A launch
  no longer sweeps the host's OTHER slice stacks (round 7a-2: enumerating
  siblings and judging them idle is pruning — the land-env-prune lane's
  job; :func:`_sweep_stacks` stays for that owner). Red (lint ✖, a
  forward-merge conflict, anything non-zero): the
  job fails with the ✖ line, a ``handoff:`` comment tells the next build
  session why, and the todo reopens with ``attempt:<n>`` (run_slice's
  :func:`~precis.workers.job_types.run_slice.release_todo`) — except a
  red outside the diff (a gate kill past its deferral cap, marked or a
  bare exit 137), which fails the job
  attempt-free (``meta.attempt_free = "infra-land"`` + ``red_class``, the
  lease back clean, no ``attempt:<n>``) with ``meta.land_again_cap``
  set: ``plan_dispatch`` goes to the re-land ask — never an automatic
  re-land (the same 137 can be the branch's own memory). The one
  exception is a plain ``index.lock`` wait (gr684320): the lander never
  force-reaps, so a lock still held past the brief wait fails
  attempt-free ``"index-lock"`` *verbatim* — the dispatcher re-mints the
  land without a builder and outside the re-land cap, backs off like any
  repeated free failure and asks once the same reason has run to its
  cap. Nothing is saved on a red: the lander adds no
  work of its own and the hub holds the commit that was to land, so the
  land's clone is dropped once no ship is behind it
  (:func:`_drop_land_folder`; a folder with a live ship is left for the
  host sweep). An ordinary red whose ship line is a rebase or merge conflict
  (:data:`CONFLICT_MARKS`) first stamps the task's ``meta.conflict``
  (:data:`CONFLICT_KEY`: ``{head, ref, base_tip, files, at, job}``, the
  conflicted paths as git reports them in the clone), which the dispatcher
  reads to mint a conflict-only attempt. A ✖ about *main* (:func:`is_main_refusal`:
  the drift guard's two refusals) is a deferral, not a red: poll counts it
  (``handle.main_refusals``), parks the handle for
  :func:`refusal_backoff_s` (``handle.not_before``, default 30 min), then
  relaunches ship; the todo is untouched. Each step renews ``meta.deadline``
  (park: backoff + wall; relaunch: wall), so a parked land is not killed at
  the 1 h wall while a running ship still is; the running phase's deadline
  rides the handle (``handle.deadline`` — ``started_at`` + wall + the gate
  waits already observed), so a worker restart's re-adoption resumes the
  job's own count instead of restarting the wall at the re-adopt poll
  (gr647913); past
  :data:`MAX_MAIN_REFUSALS` the job fails with a "land BLOCKED" handoff.
  Before every launch the lander runs the drift helper itself under its own
  identity (:func:`_drift_preflight`); when that cannot say how old main's
  verdict is (a blind token, GitHub unanswerable) the land parks the same
  way instead of riding ship's "unknown never refuses" (fail-closed,
  gr550941). Every main-side deferral event ends with the helper's
  ``--diag`` line. Ship's host-side refusals (:func:`is_host_refusal`: the
  docker VM disk preflight, exit 3, no ✖) defer the same way under the same
  counter and cap; the blocked handoff then names the node, not main
  (gr552214). A red log whose gate was killed by the host
  (:func:`gate_kill_line` over the whole log, non-zero exit: ship's ✖
  ``exited 137 (SIGKILL)`` line — the docker VM's OOM killer or the
  container's own mem_limit, gr570133 — or xdist's line-start
  ``worker 'gwN' crashed while running``; the anchored shapes keep a
  failure that QUOTES the literals an ordinary red) — and a bare exit
  137, ship SIGKILLed with no mark in its log — defers the same way
  but under its own ``handle.gate_kills`` counter and the shorter
  ``PRECIS_LAND_GATE_KILL_BACKOFF_S`` (default
  120 s): the VM, not the branch, ran out of memory, so no attempt is
  burned and the relaunch sweeps the idle stacks first. An exit-137 —
  marked or bare — past
  :data:`MAX_GATE_KILL_RETRIES` fails attempt-free with a handoff naming
  the docker VM's memory or the branch's own memory use (a branch memory
  hog can hit the same mem_limit, so the handoff does not clear the
  branch): ``meta.land_again_cap`` parks the run at the
  ``plan_dispatch`` ask — no auto re-land, no builder unless the human
  rewrites the brief. An xdist crash retries once, then falls to
  the ordinary red (a deterministic crash is a branch problem).
  Whatever the red's class, the failing lines — the gate's error lines,
  else the excerpt before the ✖ — ride the job summary and the
  ``handoff:`` comment, because the land log dies with the worktree
  (gr573347 a). And a ``checked selection is RED`` verdict whose failing
  test ids are ALL outside the diff does not charge the branch on sight
  (gr573347 b): a ``verify`` phase on the handle re-runs the ids detached
  — standalone in the tree first (a green is a flake or an order
  dependence: attempt-free, the re-land tick takes it), then, still red,
  on a throwaway ``origin/main`` worktree ``slice-main-td<id>`` (always
  removed afterwards, with its stack). Ids red on main too are not the
  branch's: when the checked selection is a subset, the land gates on it
  MINUS them. The ``deselect`` phase runs explicit targets from the
  checked transcript, including testmon node IDs collected before the
  map changed (gr824689), serial (``-n0``) so an all-deselected leg
  reports its deselection count — xdist hides it behind a bare ``no
  tests ran``. Ship relaunches ``--quick`` on its
  green — this run's lint already passed — with a ``handoff``-style note
  on the todo. A MIXED red — some failing ids inside the diff's files,
  some outside — probes only the outside subset the same way
  (``verify_partial``, gr823557): no outcome is attempt-free and no
  ``--quick`` relaunch runs, but the probe attributes the outside ids so
  the hand-off names the ones red on main as not the builder's to fix.
  The hand-off asks for fixes to in-diff or main-green ids and lists
  unverified ids separately for a main check. The lists are independent
  of the capped diagnostics. The failure hand-off lists only ids the builder
  can own under 'Fix these'; main's red ids and unverified ids get their own
  lists (gr823557). Attempt-free outcomes carry no fix ask
  (review td823623). The one attempt-free exception is a refused probe
  admission: capacity, not the branch's red, defers the land
  (``red_class = "admission"``).
  A red deselect reports its own failures and saves its
  verdict and IDs as a job event before cleanup (gr817271). New
  outside-diff failures go through standalone and main probes too.
  When the selection IS the suite (FULL) no minus-them gate
  runs at all (td602151 removed the 3 h full-gate budget: no land runs
  the suite); the ids are recorded as excluded on the todo and ship
  relaunches ``--quick`` on the 1 h wall the same way. An unreadable
  selector (timeout or error) counts as FULL (gr586292): ``scripts/test
  --selected`` would re-read it without a timeout and run the whole
  suite on a FULL answer; the deploy gate runs the suite. Only a
  main-green red burns an attempt; any launch, probe or
  exclusion-record failure falls back to the ordinary red.
* :func:`kill` SIGTERMs the live phase's process group (a running
  verify's during verify, ship's otherwise) and drops the main probe's
  worktree and stack; it pushes no branch (gr741695: the hub holds the
  commit to land) and leaves the clone for the host sweep. A
  WALL-DEADLINE kill additionally carries
  :data:`DEADLINE_KILL_META` — applied by ``ssh_node``'s terminalize write
  as :attr:`~precis.workers.job_types.JobTypeSpec.deadline_kill_meta`:
  the land reads as a distinct timed-out verdict (attempt-free,
  ``red_class="timed-out"``, ``land_again_cap``), so the plan tick parks
  the slice at the "land again (no builder)" ask instead of counting a
  gate failure or auto re-landing a ship that may already have merged
  (gr647914).

**Release fixes land on the release branch** (release-train T1,
`me692603`). A slice todo whose
``meta.land_target`` (or a ``land target: release/r<N>`` brief line,
:func:`land_target` → :func:`precis.plans.release.land_target_of`)
names a release branch lands with ``scripts/ship --quick --onto
release/r<N>``: ship applies the branch's change onto
``origin/release/r<N>`` and pushes that branch only — main never moves
(it gets the fix when the release merges back after its deploy, T3).
The target is read from the todo on every launch, not from the job
params, so each land mint path agrees. Such a land skips the spot
selection and main's drift preflight (ship's release lane does the
same), reads its squash subject and the already-landed proof against
``origin/release/r<N>``, and takes its sha from ship's ``shipped —
landed on release/r<N>:`` line. Before every such launch the land
reads the plan's release through :func:`_release_closed`: a deploy
already started or pinned (``precis.plans.release.deploy_started`` —
the deploy owner's own records; ship's round lock is only this host's
checkout), or a plan whose release is another branch, refuses
attempt-free with ``land_again_cap`` — nothing pushed, the coordinator
asked. Every such launch — first and relaunch — also merges
``origin/release/r<N>`` into the branch first (:func:`_sync_release`,
gr738762): ship lints the branch as cut and applies its diff onto the
release head only afterwards, and sibling fixes move that head in
parallel. A conflict fails the land as an ordinary red
(:data:`RELEASE_SYNC_CONFLICT_MARK`) whose handoff says to merge the
release, never ``origin/main``. A slice with no target lands on main
exactly as before — save one (gr754677): a todo stamped
``meta.merge_back_resolver`` is a release's merge-back resolver, whose
branch carries the release merge resolved against an older main, and
ship's squash-and-rebase would replay that resolution against the
moved main and re-conflict. Its launch first merges the launch
mirror's main tip into the branch (:func:`_sync_release` with
``onto="main"``), so ship's merge-base is main itself and the rebase
has nothing to replay. (``origin/main`` stands in when no factory
token resolves a mirror.) A conflict in that merge is an ordinary red
telling the builder to merge ``origin/main``; every non-conflict sync
failure is infra, refused attempt-free so the tick re-mints the land.

**Pull requests** (td543749). With ``params.pr = <n>`` (a ``pr-intake``
plan's land node) the branch is ``slice/pr-<n>`` and the worktree is
``params.worktree`` when ``dep_check`` pinned one (it must exist: it holds
the relock commit), else ``slice-pr-<n>``, cut here from ``git fetch origin
+pull/<n>/head`` and refused when the head is not the sha the intake
classified (``meta.pr.head_sha`` on the plan root). A PR land is not
touched by the clone cut (gr741695): it keeps its linked worktree of the
host checkout, the per-gitdir land lock and the worktree cleanup. The subject is the PR
title made lint-clean (:func:`precis.plans.pr_class.land_subject`) plus
``(td<id>)``. Every land ships ``--quick`` (:func:`ship_flag`; Reto
2026-11-05, gr570221 — lint plus, since gr817941, the test files the
diff adds or changes; the release gate on ``/go`` runs the
suite before deploy) unless a checked gate was asked for —
``params.checked`` (a pr-intake plan's land node) or an engine-path
diff (td574937 E1) — AND the selector's answer is a small spot
selection (:func:`spot_selection`). One class bypasses that bound
(gr579772): a diff touching a :data:`SHARED_WRITE_PATHS` module —
the write-path files every memory kind shares — is forced
``--checked`` outright, because its wide reverse-dependency selection
is exactly the set the lint-only quick lane kept missing (the
r236/r275/r289/r307/r309 release reds). Reto 2026-11-08 (gr599427): lands
run basic checks only — lint plus a spot check; GitHub CI at the
release gate runs the suite, so no land runs the wide or the full
local gate (E1's "an engine land never drops to lint" is superseded —
the engine review reads the landed diff, not a checked gate). Amended
2026-11-30 (gr817941, Reto's S33): the quick lane's basic checks now
include :func:`quick_test_step` — ``scripts/test`` on the diff's
added or changed test files before the ship, a red one failing the
land. A checked land the selector refuses with FULL (a migration or
harness diff: :data:`FULL_SELECTOR_MARK`) relaunches
once with :func:`full_fallback_flag` — ``--quick``, the same lane the
default already uses (me570388) — without consuming an attempt. A
checked land whose gate was green and whose mirror→origin push then lost
the launch tip's race relaunches with :func:`raced_fallback_flag` —
``--quick`` again — instead of re-running a gate that outlasts the gap
between two lands (gr813863); the todo's receipt says so.
After a green land — of a PR node, or of any slice whose todo carries
``meta.pr_close = <n>`` (the "land after fixes" slice) — the PR is closed
with a comment naming the squash sha (:func:`_gh`, the host's ``gh auth``:
the attribution gap of gr543694 applies). A failed close is reported in
the summary, not a job failure.

**Pre-launch hygiene** (gr650484). Before ship runs, :func:`_launch_ship`
serialises lands of one slice: the lander's ``precis-land.lock`` flock
(in a land's clone, the host checkout's per-todo file,
:func:`_land_lock_where`) is probed first because its stamp carries the
slice's identity —
held by a live pid behind this slice's stamp, the running ship is
adopted (this job polls its exit file and lands the record); held by a
foreign stamp, a dead stamp's orphaned descendants, or ship's own
``precis-ship-worktree.lock.d`` (a hand-run ship names no slice), the
land ends attempt-free — never ``succeeded`` without a land record.
The stamp names the ship's pid only once ship exists (td652194): the
pre-launch window stamps none, so a second land there defers as an
orphan rather than adopting — and later killing — the worker itself.
It carries the launch flag, so an adopted handle relaunches on a
FULL-selector refusal exactly as the owning job would. The fd is
passed into the launched ship so the lock outlives a worker that dies
mid-land (the window a retried ``land_slice`` used to launch
a duplicate in — jo650396, td649847). Then the cheap outs: when the
slice's work is already on ``origin/main`` — a tree-identical branch,
or the squash subject already on main with the slice's changed paths
verified identical (:func:`_already_landed`) — the land finishes green
without a ship (:func:`_landed_finish`, the same tail poll's green
runs); and every ``index.lock`` the ship would hit — the folder's and,
for a linked worktree (a PR land's; a clone's git dir is its own), the
primary checkout's its main-sync fast-forwards — is reaped when provably stale (:data:`INDEX_LOCK_STALE_S`
plus no live git in the checkout and no open handle — the reaper's
keep-on-doubt rule) or waited on briefly then failed retryable
(``attempt_free``, never the red path; :func:`_clear_index_locks`).

**The landing boundary** (gr8888659). A land runs main's harness, never
the branch's: :func:`submit` refuses a diff that touches a path on the
land boundary, ``precis/data/land-boundary.ere`` — the paths the host
executes, or that configure what it executes, at a land: ``scripts/``,
``docker/``, Dockerfiles and compose files, ``conftest.py``, the project
env, ``.venv``, ``*.pth``/``sitecustomize`` and tool configs; FACTORY's
pretest reads the same file. (A security boundary; ship's ``HARNESS_DIFF``
is a different, narrower routing rule — which diffs take ``--remote`` —
and is a subset of it.) —
(:func:`boundary_hits`, stamped like a deny hit; a verified pin bump's
``pyproject.toml``/``uv.lock`` is the one content-checked exception,
:data:`PIN_HARNESS_FILES`) before the first step that executes anything from the tree — the
checked lane's selector, the quick lane's test step, ship — and every
launch repeats the rule in the lander's own code (:func:`_harness_gate`),
whatever the branch's ship would say. A land runs only in a tree the
lander created at the admitted commit (a PR land never reuses one), and
that tree must be PRISTINE at submit and at every launch: ``git status
--porcelain --ignored`` names nothing at all (:func:`_unclean_refusal`) —
any untracked or ignored path, whatever its name, is in no commit, so no
review covered it. The boundary list judges tracked changes only.

**The land rules** (round 7, coordinator addendum 7) — the code follows
them, and a change that breaks one is a security regression:

(i)   ALL LANDER STATE OUTSIDE THE CANDIDATE TREE, never read back from
      it: the launch log, exit file and records (a run dir under
      ``ops_root``, :func:`run_slice._launch_attempt_dir`), the verify
      logs (``<ops>/verify-runs``), the drift helper copy
      (:func:`_drift_helper_home`), main's harness checkout
      (``<ops>/land-harness``), the environments (``<ops>/land-envs``),
      the land-notify journal. Nothing in a tree is launch evidence; a
      TRACKED file at a path that state used to live at
      (:data:`LEGACY_LANDER_PATHS`) refuses the land.
(ii)  A FIXED ENVIRONMENT BY ALLOWLIST for every host process the land
      starts (:func:`land_env`: named variables, never a prefix family;
      ``UV_NO_CONFIG=1``, the lander's ``UV_PYTHON``; git with system
      config off, the lander-written home config only, hooks, fsmonitor,
      global attributes and replace objects disabled —
      :data:`~precis.workers.factory_git_mirror.TRUSTED_ARGS`).
(iii) EXACT FULL-SHA EQUALITY at every launch and retry: the admission
      (:data:`LAND_START_KEY` — the cut's head, or the PR head recorded at
      submit) must be on record and HEAD must equal it, at the
      environment bind (:func:`_bind_land_env`), the PR tree
      (:func:`_pr_worktree`), every relaunch, the verify probes
      (:func:`_launch_verify`) and the poll-time selector; a missing
      admission or an abbreviation refuses.
(iv)  NO DELETION IN THE LAND PATH (as NARROWED by COORD, round 7a-2):
      the land path never deletes by name pattern, by age or by
      enumerating siblings, and never deletes anything it cannot prove it
      created. It MAY remove what this very land created, identified by
      an exact path or id recorded in its own journal at creation time
      (:func:`_journal_add`: its attempt folder, its compose project's
      volumes, the attempt ref it cut from, a PR worktree and branch it
      made, its main-probe tree) — that is cleanup of one's own work, not
      pruning. A failed land's folder, an unfinished folder, old homes,
      harness checkouts, environments and other lands' stacks are kept;
      everything periodic or pattern-based belongs to land-env-prune.
      Resumed state (logs, exit files, the journal, bindings) is read only
      from the lander's own run dirs, never through a symlink
      (:func:`_lander_owned`).
(v)   Every land runs in a tree the lander created (a clone with its own
      git dir; a PR land's tree is cut by the lander and never reused).
(vi)  No host-run tool on the candidate tree by default: the selector and
      the collection count run in the gate container (``scripts/test
      --select-stdin`` / ``--collect-only``); what still runs on the host
      is listed with its owning lane in the land-boundary hand-off.

Before each
of those steps the
tree's copy is pinned (:func:`_pin_harness`): the tracked harness files
restored from
HEAD and proved equal to the land base (the integrated test tree) or to
HEAD (ship, which forward-merges the base itself), and
``PRECIS_COMPOSE`` names the pinned compose file explicitly. The test
step and the verify probes go further: they run main's ``scripts/test``
from a checkout of its own, written from the launch base into the lander's
own storage (:func:`_materialize_main_harness`), against the tree through
``PRECIS_TEST_TREE`` — the tree's copy is used only when the base's
``scripts/test`` predates that knob. Such a diff
lands by hand: ``scripts/ship --remote`` for ship's harness list, else a
reviewed session land. The tree cannot change under the lander: every
gate launch sets ``PRECIS_TREE_RO=1`` — ``scripts/test`` then mounts the
tree read-only, ship's bind gate read-only with ``src/`` and ``tests/``
writable for ruff's fixes (what its warm gate syncs back) — so no test,
conftest or plugin can rewrite what ship runs host-side next; and after
the test step the lander proves HEAD, every tracked file and the
untracked set unchanged (:func:`_tree_drift`) before it runs anything
from the tree again, refusing the land otherwise. The mount is the
guard that also holds inside ship's own run, where the lander cannot
look; the check is the belt for a harness that predates the mount.
And every land child starts from a scrubbed environment
(:func:`land_env`): an empty ``HOME`` of its own, no ``SSH_AUTH_SOCK``,
``GH_CONFIG_DIR``, ``XDG_*``, ``DOCKER_CONFIG`` or ``DOCKER_CONTEXT``,
``PGPASSFILE=/dev/null``, no system git config and an ssh transport with
no keys — with uv's cache and interpreters, the docker endpoint and the
git identity passed by name from the worker's real home
(:func:`_host_tools_env`). A host that lands must therefore resolve the
factory token: with none, ship has no credential left to push with and
the drift helper's ``gh`` reads blind (the land parks). Every host-side
process that runs branch-tree code — the collect probe, the selector, the
land-tree venv probe, the test step, the verify probes, ship — starts
through one door, :func:`run_gate_as`, which refuses a credential-carrying
env and is where a separate land-run user takes over later
(``tests/test_land_gate_door.py`` fails on a spawn anywhere else). The
gate's containers start on ``PRECIS_GATE_DOCKER_HOST`` (main's harness
exports it over any inherited ``DOCKER_HOST``; :func:`land_env` sets it
from the resolved endpoint). Nothing touches the tree before the
refusal: :func:`submit` provisions and probes the land's environment
only after the deny, boundary and loose-path refusals and the pin — an
environment OUTSIDE the tree (:func:`_bind_land_env`, one per admitted commit under the
worker's ops dir, built from the host lockfile), which :func:`run_gate_as`
names as ``UV_PROJECT_ENVIRONMENT`` for every land child, so no child
ever uses or makes a ``.venv`` in the tree; and ship runs with
``PRECIS_SHIP_NO_AUTOFIX=1`` — the landed commit is the reviewed tree
byte for byte (gr8888664): a gate that would need a ruff fix, or that
changed the tree, refuses the land instead of amending it.

Guard: ``PRECIS_FACTORY=off`` refuses every submit. Git, launch, docker
and process probes go through module-level seams (:func:`_git`,
:func:`_launch`, :func:`_process_alive`, :func:`_pending_gates`,
:func:`_evict_stack`, :func:`_sweep_stacks`) so tests never run ship,
git, docker or SQL.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from precis import jobapi
from precis.plans import governs as _governs
from precis.plans import lanes as _lanes
from precis.plans import release as _release
from precis.plans.logbook import log_plan_event
from precis.plans.templates import (
    BUILD_FLOOR_KEY,
    BUILD_REF_KEY,
    PENDING_LAND_KEY,
    PENDING_SHA,
    PRELAND_DEFER_FAILED_KEY,
    PRELAND_FIX_ROUNDS_KEY,
    PRELAND_HELD_KEY,
    SLICE_REF_NS,
)
from precis.plans.todo_chain import has_landed_comment, source_of_root
from precis.store.types import ChunkInsert, Tag
from precis.todocore import comments as todocore_comments
from precis.todocore import plan as todocore_plan
from precis.todocore import read as todocore_read
from precis.todocore import slices as todocore_slices
from precis.todocore import status as todocore_status
from precis.todocore import write as todocore_write
from precis.todorows import data as todorows_data
from precis.todorows import locks as todorows_locks
from precis.todorows import queues as todorows_queues
from precis.todorows import tree as todorows_tree
from precis.utils.secret_scan import mask_secrets
from precis.workers import admission, compute_launch, release_test_fixes
from precis.workers import capability_probe as _capability_probe
from precis.workers import factory_git as _factory_git
from precis.workers import factory_git_mirror as _factory_git_mirror
from precis.workers import land_git as _land_git
from precis.workers import slice_stacks as _slice_stacks
from precis.workers.job_types import JobTypeSpec, Reconcile, _slice_ws
from precis.workers.job_types import run_slice as _rs

log = logging.getLogger(__name__)

NAME = "land_slice"

#: ``red_class`` of a land whose launch the worker host refused for
#: capacity (:class:`admission.Refused`): attempt-free, re-minted by the
#: tick; ``plan_dispatch`` keys its capacity wait on it.
ADMISSION_RED_CLASS = "admission"

#: ``scripts/ship``'s subject hard limit, in CHARACTERS
#: (``ship_subject_lint`` counts UTF-8 code points and refuses past 120;
#: 80 is only its "aim for <=80" note). This used to be a 72-BYTE cap, so
#: a subject that fit the real limit was shortened for the appended
#: handles — and cut mid-word (gr574383).
SUBJECT_CAP = 120
_DEFAULT_WALL_S = 3600
_TAIL_CAP = 2000

#: ``scripts/lib/land_notify.py``'s trailing handle list, including its
#: partial ``refs grN`` / ``part grN`` forms (gr659980: a list holding one
#: was not seen, so a second `` (tdN)`` list was appended and land-notify
#: read only that; gr686283 adds ``part``).
_HANDLE = r"(?:gr|td)\d+"
_ITEM = rf"(?:{_HANDLE}|(?:refs|part)\s+gr\d+)"
_HANDLES_RE = re.compile(rf"\(({_ITEM}(?:[,\s]+{_ITEM})*)\)\s*$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_STATUS_RE = re.compile(r"SHIP_STATUS:\s*(\S+)")
#: Ship's ``shipped — landed on main:`` report line, or the release
#: branch a release fix lands on (``scripts/ship --onto``, release-train T1).
_LANDED_RE = re.compile(r"shipped — landed on (?:main|release/r\d+):")
#: Ship's nothing-new guard: the branch's tree equals origin/main's, so no
#: squash commit was made (the ``landed on main:`` line that follows names
#: main's existing head, not the slice's work — gr561142).
_NOTHING_NEW_MARK = "nothing new to ship — tree identical to origin/main"
#: ``--onto``'s twin: the release head already carries the change.
_NOTHING_NEW_ONTO_RE = re.compile(
    r"nothing new to ship — origin/release/r\d+ already carries this change"
)
#: The ``landed:`` comment of a slice that landed no commit.
NO_DIFF_NOTE = (
    "landed: nothing — branch had no net diff against origin/main (already on main)"
)


def ship_flag(
    params: dict[str, Any],
    engine: bool = False,
    spot: bool = False,
    shared: bool = False,
) -> str:
    """``--checked`` when a checked gate was asked for AND the
    selector's answer is a small spot selection — or unconditionally
    for a shared-write-path diff — else ``--quick``.

    A land asks for the checked gate two ways: ``params.checked`` (a
    pr-intake plan's land node — r200 went red on a factory land for an
    ``args`` key only the dispatch contract test catches) or an
    engine-path diff (td574937 E1). It earns ``--checked`` only when
    ``spot`` — :func:`spot_selection`, read by the caller — is True.

    A ``shared`` diff (a :data:`SHARED_WRITE_PATHS` module, gr579772)
    earns ``--checked`` outright: the spot bound exists to keep an
    ordinary checked land cheap, but for these modules the wide
    reverse-dependency selection IS the ask — the r236-class release
    reds each rode one of them past a lint-only ``--quick``.

    Reto 2026-11-08 (gr599427): every factory land — engine diffs
    included — runs basic checks only; GitHub CI at the release gate
    runs the suite and a red release goes through the existing fix
    loop. Amended 2026-11-30 (gr817941, Reto's S33) in one bounded
    respect: a ``--quick`` land first runs the test files the diff adds
    or changes (:func:`quick_test_step`) and a red one fails the land —
    basic checks now include that pytest run. E1's "an engine land
    never drops to lint" is superseded: the
    engine review reads the landed diff, not a checked gate — and a
    wide selection was a 1 h wall death, not a safety net (11k ids on
    a stale coverage map, gr561463).
    """
    if shared:
        return "--checked"
    if engine or params.get("checked") is True:
        return "--checked" if spot else "--quick"
    return "--quick"


#: The write-path modules every memory kind shares (gr579772). A land
#: whose diff touches one is forced onto ``--checked`` — the
#: impacted-tests selection for these files is exactly the
#: reverse-dependency set the quick lane kept missing (r236, r275, r289,
#: r307, r309 all went red on a shared-module change that landed
#: lint-only). Their selections run ~150 target lines — far over the
#: :data:`SPOT_SELECTION_MAX_IDS` bound, which is why the force sits
#: outside :func:`spot_selection`: the spot rule only decides whether a
#: checked ASK is cheap, never whether this diff may skip the gate.
#: ship's ``--checked`` still refuses a FULL answer, so a diff the
#: selector cannot narrow falls back to ``--quick`` through
#: :func:`full_fallback_flag`.
SHARED_WRITE_PATHS: tuple[str, ...] = (
    "src/precis/filing_origin.py",
    "src/precis/principal.py",
    "src/precis/runtime/dispatch.py",
    "src/precis/store/_refs_ops.py",
    "src/precis/tools/core.py",
)

#: :data:`SHARED_WRITE_PATHS` lowercased — the match folds case like
#: :func:`precis.plans.lanes.engine_hits` does.
_SHARED_WRITE_LOWER = frozenset(p.lower() for p in SHARED_WRITE_PATHS)


def shared_write_hits(paths: Iterable[str]) -> list[str]:
    """The ``paths`` naming a :data:`SHARED_WRITE_PATHS` module, exact
    match under a case fold (the slice hosts' filesystems fold case)."""
    return sorted({p for p in paths if p.lower() in _SHARED_WRITE_LOWER})


#: The land boundary (gr8888659): a security boundary — POSIX extended
#: regexes, one per line, in ``precis/data/land-boundary.ere`` — of the
#: paths the host executes, or that configure what it executes, when a
#: land runs (not ship's ``HARNESS_DIFF`` routing rule, a subset of it):
#: ``scripts/``,
#: ``docker/``, any Dockerfile or compose file, ``conftest.py``,
#: ``pyproject.toml``/``uv.lock`` and the other tool configs. A land runs
#: main's copy of these and never the branch's: a diff touching one is
#: refused before any step executes branch code (:func:`boundary_hits`),
#: and the tree's copy is reset to the committed bytes around every step
#: that runs it (:func:`_pin_harness`). FACTORY's pretest reads the same
#: file; the copy read here is the worker's own (main's, as deployed),
#: never the branch's.
LAND_BOUNDARY_LIST = Path(__file__).resolve().parents[2] / "data" / "land-boundary.ere"

#: The harness directories :func:`_pin_harness` cleans of untracked and
#: ignored files wholesale (the rest of the list is single files).
HARNESS_DIRS: tuple[str, ...] = ("scripts", "docker")


def boundary_patterns() -> tuple[re.Pattern[str], ...]:
    """:data:`LAND_BOUNDARY_LIST`'s patterns, compiled case-insensitively (the
    slice hosts' filesystems fold case). An unreadable list raises: the
    rule fails closed, never empty."""
    lines = LAND_BOUNDARY_LIST.read_text(encoding="utf-8").splitlines()
    pats = tuple(
        re.compile(ln.strip(), re.IGNORECASE)
        for ln in lines
        if ln.strip() and not ln.lstrip().startswith("#")
    )
    if not pats:
        raise RuntimeError(f"{LAND_BOUNDARY_LIST} names no pattern")
    return pats


def boundary_hits(paths: Iterable[str]) -> list[str]:
    """The ``paths`` that cross the land boundary — any match of
    :func:`boundary_patterns` (a ``re.search``, as ``grep -E`` matches)."""
    pats = boundary_patterns()
    return sorted({p for p in paths if any(r.search(p.strip("/")) for r in pats)})


#: ``--checked`` earns its gate only when the impacted-tests selection's
#: answer IS a spot check: at most this many COLLECTED pytest items
#: (gr599427, comment 2's numbers). td602151: the td601534 code counted
#: selector target LINES — a file target carries every item in the file
#: plus its parametrizations, so ≤200 lines could run thousands of tests.
SPOT_SELECTION_MAX_IDS = 200
#: The whole spot decision — the selector answer AND the ``pytest
#: --collect-only`` count that bounds it — answers inside this many
#: seconds or counts as wide: deciding alone must not out-cost the gate.
SPOT_SELECTION_TIMEOUT_S = 180
#: Wall time of the quick land's test step (:func:`quick_test_step`): the
#: run of the test files the diff adds or changes. A run that outlasts it
#: fails the land with that reason — never a pass (gr817941).
QUICK_TEST_TIMEOUT_S = 900


#: The line ``pytest --collect-only -q`` ends with — ``N/M tests
#: collected`` when a ``-m`` filter deselected some; N is what the gate
#: would run.
_COLLECTED_RE = re.compile(r"(\d+)(?:/\d+)? tests? collected")


def _collected_count(tree: Path, targets: list[str], timeout_s: float) -> int | None:
    """Items the checked gate would run for ``targets`` — the
    ``pytest --collect-only -q -m 'not slow'`` count for ``tree``, run IN
    THE GATE CONTAINER through the harness's ``scripts/test --collect-only``
    (rule vi, round 7: collection imports the branch's tests and src/, so
    it never runs on the host; the tree is mounted read-only, no
    credential). ``None`` — collect errors, fails or outruns ``timeout_s``
    — counts as unbounded: the caller lands ``--quick``. Only a verified
    main harness checkout runs it (round 7a-2 d4)."""
    if _harness_home(tree) is None:
        return None
    script, harness_env = _test_harness(tree)
    try:
        cp = run_gate_as(
            "run",
            [
                str(script),
                "--collect-only",
                "-q",
                "-m",
                "not slow",
                *targets,
            ],
            cwd=str(tree),
            env=_container_probe_env(tree, harness_env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if cp.returncode != 0:
        return None
    counts = _COLLECTED_RE.findall(cp.stdout)
    return int(counts[-1]) if counts else None


def _container_probe_env(tree: Path, harness_env: dict[str, str]) -> dict[str, str]:
    """The env of a ``scripts/test`` probe the lander starts for ``tree``
    (the selector, the collection count): the scrubbed land env (no
    credential, gr659929), the host's gate slots, and the tree mounted
    read-only into the container."""
    return {
        **land_env(),
        **_host_state_env(tree),
        "UV_PYTHON": ship_python(),
        "PRECIS_TEST_NPROC": test_nproc(),
        "PRECIS_GATE_SLOTS": land_gate_slots(),
        **harness_env,
        "PRECIS_TREE_RO": "1",
    }


def spot_selection(tree: Path, admitted: str | None = None) -> bool:
    """True when the checked gate for this diff is a small spot check,
    decided inside :data:`SPOT_SELECTION_TIMEOUT_S` for both probes:
    the selector answers non-FULL with at least one target AND a real
    ``pytest --collect-only`` over those targets reports at most
    :data:`SPOT_SELECTION_MAX_IDS` items. Everything else — ``FULL``, an
    empty answer, ``testmon=1`` (``ship --checked`` then runs the map's
    whole impacted set on top of the static targets; bounding it means
    collecting the entire suite, which the host venv cannot do — missing
    extras error — and which alone would out-cost the spot gate), a
    failed/slow probe, or a wider count — lands ``--quick`` and GitHub
    CI is the gate (gr599427)."""
    budget = time.monotonic() + SPOT_SELECTION_TIMEOUT_S
    out = _selector_stdout(tree, SPOT_SELECTION_TIMEOUT_S, admitted=admitted)
    if out is None:
        return False
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if lines == ["FULL"]:
        return False
    # The worktree family prints line 1 ``testmon=0|1`` then one pytest
    # target per line; testmon=1 adds the map's impacted set on top.
    if lines and lines[0].startswith("testmon="):
        if lines[0] == "testmon=1":
            return False
        lines = lines[1:]
    remaining = budget - time.monotonic()
    if not lines or remaining <= 0:
        return False
    n = _collected_count(tree, lines, remaining)
    return n is not None and n <= SPOT_SELECTION_MAX_IDS


def _planned_flag(meta: dict[str, Any] | None, params: dict[str, Any]) -> str:
    """The flag submit picked for this job — the default when a handle
    carries none (the engine/spot/shared stamps ride the job meta)."""
    m = meta or {}
    return ship_flag(
        params,
        engine=bool(m.get("engine_paths")),
        spot=bool(m.get("spot_selection")),
        shared=bool(m.get("shared_paths")),
    )


#: The ✖ line ``scripts/ship --checked`` dies with when the impacted-tests
#: selector answers FULL for the diff (a migration or a harness file): the
#: checked lane cannot run a full selection by design, so the refusal names
#: the lane, not the branch (jo570215; a builder handed it as a fix request
#: "repaired" the migration instead, gr570221).
FULL_SELECTOR_MARK = "the selector answers FULL"


def full_fallback_flag() -> str | None:
    """The flag a FULL-selector refusal relaunches with: ``--quick`` (lint
    plus the diff's added or changed test files — :func:`quick_test_step`,
    gr817941; the release gate on ``/go`` runs the full suite before deploy —
    Reto 2026-11-05, me570388; engine lands included since gr599427 —
    no land relaunches ``--full``) unless ``PRECIS_LAND_FULL_FALLBACK``
    is ``off``, which keeps the refusal a red."""
    value = os.environ.get("PRECIS_LAND_FULL_FALLBACK", "quick").strip().lower()
    return None if value in ("off", "0", "no", "false") else "--quick"


def raced_fallback_flag() -> str | None:
    """The flag a ``--checked`` land relaunches with after its gate went
    green and only the mirror→origin push lost the launch tip's race:
    ``--quick`` unless ``PRECIS_LAND_RACED_FALLBACK`` is ``off``, which
    keeps the re-gate.

    A mirrored ship reads a frozen copy of origin, so it never sees main
    move and never takes its own lost-race exit (a spent re-gate budget
    lands by an in-lock forward merge, no second gate). Without this the
    lander re-ran the whole gate after every lost race: a forced-checked
    selection ran 52 minutes while main took a land every 13, so two
    lands held a builder's gate slots for hours and landed nothing
    (gr813863). The gate verdict stands for the branch's diff; what a
    relaunch adds is the commits main took meanwhile, which main's CI
    verdict and the release gate read — the same promise every
    ``--quick`` land makes."""
    value = os.environ.get("PRECIS_LAND_RACED_FALLBACK", "quick").strip().lower()
    return None if value in ("off", "0", "no", "false") else "--quick"


#: Substrings of ship's own refusal lines (``die`` in ``scripts/ship``'s
#: qland drift guard) that are about MAIN's state, not the branch's: the
#: land is deferred and ship relaunched, not the slice reopened.
MAIN_REFUSAL_MARKS: tuple[str, ...] = (
    "main has no all-green shard matrix",
    "main's last all-green shard matrix is",
)
#: Substrings of ship's host-side refusals (``docker_disk_preflight`` in
#: ``scripts/lib/docker-disk.sh``, exit 3, printed to stderr without a ✖):
#: the lander's own node cannot run a gate right now. Same deferral as a
#: main refusal (gr552214): nothing on the branch caused it, and a builder
#: cannot change it.
#: ``ship --onto``'s round lock is non-blocking: a release-fix land that
#: reaches its push while a sibling's (or the release's own cut or
#: deploy step) holds the lock dies on it with nothing pushed. The
#: holder is seconds from done, so this wait is its own short one
#: (:data:`RELEASE_BUSY_BACKOFF_S`, counted in ``handle.release_busy``
#: up to :data:`MAX_RELEASE_BUSY_WAITS`) — on the half-hour main-refusal
#: backoff the fixers of one red release, building side by side, landed
#: half an hour apart.
RELEASE_BUSY_MARK = "release lifecycle busy"

#: The red reason's stable first words when merging the moved release head
#: into a release fix's branch conflicts (gr738762):
#: ``plan_dispatch._MECHANICAL_REDS`` keys its "merge, never rebase on
#: main" brief on it.
RELEASE_SYNC_CONFLICT_MARK = "release sync conflict"
RELEASE_BUSY_BACKOFF_S = 60
MAX_RELEASE_BUSY_WAITS = 30
HOST_REFUSAL_MARKS: tuple[str, ...] = (
    # release-train T3 review F4: a wait on a sibling, not a red: defer.
    RELEASE_BUSY_MARK,
    "docker VM disk has",
    "disk probe failed:",
    # The docker CLI itself is broken for the lander's user (no compose
    # plugin: every `docker compose …` dies parsing its own flags; jo553514).
    # Ship's ✖ then misreads the dead gate as a lockfile problem, so the host
    # line wins over the ✖ in :func:`poll`.
    "unknown shorthand flag: 'f' in -f",
    "is not a docker command",
    "Cannot connect to the Docker daemon",
    # No gate image on the node: compose cannot pull `precis-dev` and the
    # fallback build has no local :premodels seed (jo553766). The node needs
    # `scripts/build-image precis-dev`, not a branch fix.
    "pull access denied for precis-dev",
    "load metadata for precis-mcp:premodels",
)
#: Deferrals tolerated per land; the next main refusal fails the job with a
#: "land BLOCKED" handoff (nothing wrong on the branch).
MAX_MAIN_REFUSALS = 8
#: Seconds a deferred land waits before ship runs again
#: (``PRECIS_LAND_REFUSAL_BACKOFF_S`` overrides): main's state changes on the
#: scale of a /go, not of a poll, so an immediate retry only burns the cap.
MAIN_REFUSAL_BACKOFF_S = 1800
#: The shapes naming a gate process the host killed, not a verdict on the
#: diff — ANCHORED to line start, because a genuinely red run whose
#: pytest failure output quotes the literals (this feature's own
#: KILL_LOG/XDIST_LOG constants printed in a failure report) must read
#: as an ordinary red. Ship's own OOM note is a line STARTING with its
#: ✖ mark (``gate_oom_note``, scripts/lib/gate-slot.sh; exit 137 — the
#: docker VM's OOM killer or the container's own mem_limit, gr570133)
#: and pytest-xdist's dead-worker report starts the line
#: ``worker 'gwN' crashed while running '<test>'``. A red log carrying
#: one defers like a host refusal, under ``handle.gate_kills``.
GATE_KILL_137_RE = re.compile(r"^✖ .*exited 137 \(SIGKILL\)")
GATE_KILL_XDIST_RE = re.compile(r"^worker 'gw\d+' crashed while running")
#: Exit-137 deferrals tolerated per land; the next one fails the job with a
#: host handoff naming the docker VM. An xdist "crashed while running" gets
#: ONE retry — a deterministic crash is a branch problem.
MAX_GATE_KILL_RETRIES = 2
#: Seconds a gate-killed land waits before ship runs again
#: (``PRECIS_LAND_GATE_KILL_BACKOFF_S`` overrides): the sweep on relaunch
#: may have freed the VM, so the retry is quick.
GATE_KILL_BACKOFF_S = 120
#: The cause a gate-kill deferral or blocked handoff names on the job.
GATE_KILL_CROSS = "gate killed (exit 137, VM memory) - infrastructure, not the branch"
_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"

#: The flock file in the worktree's gitdir (a PR land's worktree, a land
#: minted before gr741695). One land holds it for the ship's whole life —
#: the fd is passed to the launched ship process — so a second land on the
#: same worktree finds it held: its own stamp means adopt the running ship;
#: a foreign or orphaned holder means a retryable busy (gr650484). A land
#: that cut its own clone (gr741695) holds a per-todo file of this shape in
#: the host checkout's git common dir instead (:func:`_land_lock_where`):
#: every land job of one todo has a folder of its own, so a per-folder file
#: could no longer tell a second job that a ship of the same slice, left
#: running by a job that ended, still owns the todo's mirror.
LAND_LOCK_FILE = "precis-land.lock"
LAND_LOCK_TODO_FILE = "precis-land-td{todo}.lock"

#: scripts/ship's own per-worktree lock dir in the gitdir
#: (scripts/lib/ship-lock.sh). A live holder means a ship is already in
#: flight in this worktree — from a land or a hand run.
SHIP_LOCK_DIR = "precis-ship-worktree.lock.d"

#: An ``index.lock`` this old, with no live git in the checkout and no
#: process holding it open, is reaped before the ship — the same
#: keep-on-doubt rule as scripts/reap-index-locks' STALE_SECONDS.
INDEX_LOCK_STALE_S = 600

#: The host sweep's stale-lock line (gr657310): the periodic pass runs
#: with no job in hand and nobody watching, so it reaps only a 0-byte
#: lock older than one hour — stricter than the launch path's
#: :data:`INDEX_LOCK_STALE_S`, which a waiting job's own reaper backs.
SWEEP_INDEX_LOCK_STALE_S = 3600

#: How long a live ``index.lock`` is waited on before the job fails
#: retryable (``attempt_free`` — the tick re-mints the land; the red
#: path would charge the branch for infra that is not its fault).
INDEX_LOCK_WAIT_S = 30.0

#: How far down origin/main the already-landed subject scan reads. A
#: missed match costs one ship run, not a wrong record.
ALREADY_LANDED_WINDOW = 400

PARAMS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        # The slice todo.
        "todo_id": {"type": "integer"},
        # A pull request's pinned worktree (dep_check's relock). A slice
        # land cuts its own clone and ignores this (gr741695).
        "worktree": {"type": "string"},
        # The slice's branch, slice/<id>.
        "branch": {"type": "string"},
        # The commit to land: the builder's last real commit (gr741695;
        # also the build tip the overlap hold uses).
        "head": {"type": "string"},
        # Finding text mapped to the builder's reason, if it declined it.
        "review_followups": {
            "type": "object",
            "additionalProperties": {"type": "string"},
        },
        # The hub ref that holds ``head`` (``refs/factory/build/<todo>/<job>``);
        # absent on a land minted before gr741695 (``_slice_ws.import_legacy``).
        "ref": {"type": "string"},
        # The lane holding the lease (released on a red land).
        "lane": {"type": "string"},
        # ssh_node's host pin: the host whose hub holds the work.
        "target_node": {"type": "string"},
        # A pull request's land (worktree/branch then optional, see above).
        "pr": {"type": "integer"},
        # True asks for --checked — honoured only when the selector's
        # answer is a spot selection (:func:`ship_flag`); else --quick.
        "checked": {"type": "boolean"},
        # The repo the slice was built in (td659522); only the default
        # repo lands here, see :func:`_repo_refusal`.
        "repo": {"type": "string"},
    },
    "required": ["todo_id"],
    "additionalProperties": False,
}

COMPATIBLE_EXECUTORS: frozenset[str] = frozenset({"ssh_node"})
REQUIRES: frozenset[str] = frozenset()

DESCRIPTION: str = (
    "Land one finished slice: scripts/ship --quick with the squash subject "
    "(the brief's `subject:` line, else the last non-test commit's) in a "
    "fresh clone it cuts from the host's hub at params.head (held by "
    "params.ref), the landed sha on the todo and into the plan's "
    "pending sha-in-prod gate, then drop the clone, the todo's attempt refs "
    "in the hub and any legacy slice/<id> branch on origin. A red ship "
    "drops the clone too and reopens the todo with attempt:<n>; "
    "a refusal about main's state (drift guard) retries ship every 30 min, up to 8 times. "
    "Minted by run_slice; with params.pr it lands a pull request's head "
    "(slice/pr-<n>, --checked when the selection is a spot check) and "
    "closes the PR. Refused while "
    "PRECIS_FACTORY=off."
)


# ── Config ─────────────────────────────────────────────────────────


def wall_seconds() -> float:
    """Type cap for ssh_node's lease and kill deadline
    (``PRECIS_LAND_SLICE_WALL_S``, default 1 h)."""
    try:
        n = int(os.environ.get("PRECIS_LAND_SLICE_WALL_S", ""))
    except ValueError:
        return float(_DEFAULT_WALL_S)
    return float(n if n > 0 else _DEFAULT_WALL_S)


def refusal_backoff_s() -> int:
    """Deferral wait (``PRECIS_LAND_REFUSAL_BACKOFF_S``, default
    :data:`MAIN_REFUSAL_BACKOFF_S`; never negative)."""
    try:
        n = int(os.environ.get("PRECIS_LAND_REFUSAL_BACKOFF_S", MAIN_REFUSAL_BACKOFF_S))
    except ValueError:
        return MAIN_REFUSAL_BACKOFF_S
    return max(n, 0)


def gate_kill_backoff_s() -> int:
    """Deferral wait after a gate kill (``PRECIS_LAND_GATE_KILL_BACKOFF_S``,
    default :data:`GATE_KILL_BACKOFF_S`; never negative)."""
    try:
        n = int(os.environ.get("PRECIS_LAND_GATE_KILL_BACKOFF_S", GATE_KILL_BACKOFF_S))
    except ValueError:
        return GATE_KILL_BACKOFF_S
    return max(n, 0)


def index_lock_stale_s() -> float:
    """Age over which a git-less, unheld ``index.lock`` is reaped
    (``PRECIS_LAND_INDEX_LOCK_STALE_S``, default
    :data:`INDEX_LOCK_STALE_S`)."""
    try:
        return float(
            os.environ.get("PRECIS_LAND_INDEX_LOCK_STALE_S") or INDEX_LOCK_STALE_S
        )
    except ValueError:
        return INDEX_LOCK_STALE_S


def index_lock_wait_s() -> float:
    """The brief wait on a live ``index.lock`` before the retryable fail
    (``PRECIS_LAND_INDEX_LOCK_WAIT_S``, default :data:`INDEX_LOCK_WAIT_S`)."""
    try:
        return float(
            os.environ.get("PRECIS_LAND_INDEX_LOCK_WAIT_S") or INDEX_LOCK_WAIT_S
        )
    except ValueError:
        return INDEX_LOCK_WAIT_S


def land_compose(tree: Path) -> Path:
    """The compose file a land's gate runs (gr8888659): the tree's pinned
    ``docker/dev/compose.yaml`` (:func:`_pin_harness`), set explicitly as
    ``PRECIS_COMPOSE`` so an inherited override cannot swap it."""
    return tree / "docker" / "dev" / "compose.yaml"


def ship_bin(tree: Path) -> str:
    """``PRECIS_SHIP_BIN`` (the test seam), else the worktree's own
    ``scripts/ship``."""
    return os.environ.get("PRECIS_SHIP_BIN") or str(tree / "scripts" / "ship")


#: xdist workers for the lander's ``--checked`` pytest when
#: ``PRECIS_LAND_TEST_NPROC`` is unset: half of scripts/test's default six.
#: A 5k–8k static-wide selection OOM-killed a worker at -n6 on the agent host
#: twice (gr567471, Reto 2026-11-05 "ship it").
DEFAULT_TEST_NPROC = 3


def test_nproc() -> str:
    """The xdist worker count the lander hands the ship, as ``PRECIS_GATE_N``
    (what ``scripts/ship --checked`` expands into its ``pytest -n``) and
    ``PRECIS_TEST_NPROC`` (what ``scripts/test`` reads): ``PRECIS_LAND_TEST_NPROC``
    when it is a non-negative integer, else :data:`DEFAULT_TEST_NPROC`. A
    string, because it rides an env dict."""
    raw = os.environ.get("PRECIS_LAND_TEST_NPROC", "")
    try:
        n = int(raw)
    except ValueError:
        return str(DEFAULT_TEST_NPROC)
    return str(n if n >= 0 else DEFAULT_TEST_NPROC)


#: How many of the shared gate semaphore's slot dirs a land launch may
#: claim (``PRECIS_GATE_SLOTS`` on the ship/test env, td599058):
#: ``scripts/lib/gate-slot.sh`` derives the fleet cap from the docker VM —
#: 6 on the factory host's — and a wave of lands and their verify probes
#: must not take it all. Every land launch sees only this many slot dirs,
#: so factory gates queue among themselves on at most
#: :data:`DEFAULT_LAND_GATE_SLOTS` slots and the rest stay free for
#: interactive gates. ``PRECIS_LAND_GATE_SLOTS`` narrows to 1 (a small
#: VM); anything outside 1–2 falls back to the default.
DEFAULT_LAND_GATE_SLOTS = 2


def land_gate_slots() -> str:
    """The ``PRECIS_GATE_SLOTS`` the lander hands ship/test launches, a
    string for the env dict: ``PRECIS_LAND_GATE_SLOTS`` when it is 1 or 2,
    else :data:`DEFAULT_LAND_GATE_SLOTS`."""
    try:
        n = int(os.environ.get("PRECIS_LAND_GATE_SLOTS", ""))
    except ValueError:
        n = 0
    return str(n if 1 <= n <= 2 else DEFAULT_LAND_GATE_SLOTS)


#: Parent-env names every land-spawned child may inherit; everything else
#: is dropped. gr659929: ``_launch_ship`` handed ship the whole worker env
#: — the DB DSN, the vault variables, every token — and ship's host-side
#: steps run code out of the slice tree (the checked-lane selector, the
#: dotless drift helper), so any commit could read the no-expiry factory
#: token. The factory git token is not on the list: the lander's own
#: fetch/push/gh launches add it through
#: :func:`precis.workers.factory_git.git_auth_env` on top of
#: :func:`land_env`, and ship gets **no credential at all** — its origin
#: is the lander's local mirror
#: (:func:`~precis.workers.factory_git_mirror.mirror_ship_env`), and the
#: token reaches the real origin only in the lander's own mirror populate
#: and sync calls — never as an env name on a ship launch, never on an
#: inherited fd. The gate children — the verify ``scripts/test``, the
#: selector and the collect probe, all of which run branch code on the
#: host — get the bare list.
#:
#: gr8888659: the list held ``HOME``, ``SSH_AUTH_SOCK`` and
#: ``GH_CONFIG_DIR`` — the scrub removed credential env NAMES, while every
#: credential FILE under the lander's home (the gh login, ssh keys and
#: agent, ``~/.pgpass``, ``~/.secrets/pw``) stayed one lookup away. They
#: are gone: :func:`land_env` gives each child an empty home of its own
#: and passes, by name, only what the steps need from the real one
#: (:func:`_host_tools_env`).
LAND_ENV_NAMES: tuple[str, ...] = (
    "PATH",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "TMPDIR",
    "TZ",
    # The docker endpoint on the slice host (colima/OrbStack unix socket,
    # or a tcp endpoint the unit pins); resolved from the CLI's current
    # context when the unit sets none (:func:`_host_tools_env`).
    "DOCKER_HOST",
    # The squash commit's identity when the unit env carries it (else the
    # worker's own git config answers, by name: :func:`_host_tools_env`).
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_PAGER",
    "PAGER",
    # ship's bounded git-network retry knob (scripts/lib/git-network).
    "GIT_NETWORK_SHELL_TIMEOUT",
)

#: Rule (ii), round 7 — a FIXED ENVIRONMENT BY ALLOWLIST: the knobs a
#: land child inherits are NAMED, never a prefix family (a ``UV_*`` prefix
#: let ``UV_CONFIG_FILE`` through, overriding ``UV_NO_CONFIG``; a
#: ``COMPOSE_*`` one ``COMPOSE_ENV_FILES``; a ``PRECIS_*`` one the command
#: seams). An operator override not named here does not reach a land
#: child. Still subject to :data:`_LAND_ENV_SECRET_RE`.
LAND_ENV_KNOBS: tuple[str, ...] = (
    "LC_ALL",
    "LC_CTYPE",
    "UV_CACHE_DIR",
    "UV_OFFLINE",
    "UV_PYTHON_INSTALL_DIR",
    "COLIMA_HOME",
    "COLIMA_PROFILE",
    "PRECIS_GATE_DOCKER_HOST",
    "PRECIS_GATE_SLOTS",
    "PRECIS_TEST_NPROC",
    "PRECIS_SHIP_VERBOSE",
    "PRECIS_DOCKER_DISK_CHECK",
    "PRECIS_ROUND_STATE_ROOT",
    "PRECIS_SLICE_OPS_DIR",
)

#: Prefix-inherited names that point a child at the host user's own
#: stores (gr8888659): the docker CLI's config dir (registry logins, a
#: credential helper) and context name — :func:`land_env` writes a config
#: of its own and resolves the endpoint into ``DOCKER_HOST`` instead.
_LAND_ENV_DROPPED: frozenset[str] = frozenset(
    {
        "DOCKER_CONFIG",
        "DOCKER_CONTEXT",
        # review should-fix 9: a host ``bash -c`` seam (ship's test gate),
        # a container env forwarder and the tree-under-test pointer are the
        # lander's to set per launch, never an inherited unit value.
        "PRECIS_SHIP_TEST_GATE_CMD",
        "PRECIS_TEST_PASSENV",
        "PRECIS_TEST_TREE",
    }
)

#: ``GIT_SSH_COMMAND`` for every land child (gr8888659): ssh reads keys
#: from the passwd home whatever ``HOME`` says, so the transport itself is
#: told to use none — no config file, no agent, no default identity
#: (naming ``/dev/null`` suppresses the defaults) and no prompt.
LAND_SSH_COMMAND = (
    "ssh -F /dev/null -o IdentityAgent=none -o IdentitiesOnly=yes "
    "-o IdentityFile=/dev/null -o BatchMode=yes"
)

#: A name matching this is a credential, never a knob — dropped from the
#: prefix inheritance: ``PRECIS_FACTORY_GIT_TOKEN``, ``PRECIS_MCP_TOKEN``,
#: ``PRECIS_DATABASE_URL``/``PRECIS_TEST_PG_URL`` (a ``_URL`` can carry
#: userinfo), ``UV_INDEX_URL`` and friends.
_LAND_ENV_SECRET_RE = re.compile(
    r"TOKEN|SECRET|PASSW|CREDENTIAL|_KEY|_DSN|DATABASE|_URL|OAUTH|PRIVATE"
    r"|BEARER|COOKIE|_PEM|_CERT"
)


_CEILING_CACHE: dict[str, tuple[str, ...]] = {}


def _worktrees_ceiling(root_env: str) -> tuple[str, ...]:
    """The host checkout's worktrees directory, as ``GIT_CEILING_DIRECTORIES``
    entries (the path as named and, when different, resolved — git compares
    the literal text). The land clone and every other folder under it must
    be a repository of its own: a folder that lost its ``.git`` would
    otherwise resolve to the host checkout above it, and a ``reset``,
    ``checkout``, ``clean`` or lock removal would act on that
    (gr742505). Cached per ``PRECIS_SLICE_ROOT`` value (``root_env``): with
    none set, resolving the root runs git. A failure is not cached — it
    answers ``()`` for that call only."""
    cached = _CEILING_CACHE.get(root_env)
    if cached is not None:
        return cached
    try:
        folder = _rs.worktrees_dir(_rs.slice_root())
    except Exception:
        return ()
    entries = [str(folder)]
    try:
        real = str(folder.resolve())
    except OSError:
        real = str(folder)
    if real not in entries:
        entries.append(real)
    _CEILING_CACHE[root_env] = tuple(entries)
    return _CEILING_CACHE[root_env]


def _with_ceiling(env: dict[str, str], *extra: Path) -> dict[str, str]:
    """``env`` with ``GIT_CEILING_DIRECTORIES`` naming the host's worktrees
    directory (:func:`_worktrees_ceiling`) and each ``extra`` directory, after
    whatever the worker env already named. The ceiling stops git walking UP
    into those directories; a process whose cwd is the host checkout itself,
    or a folder that has its own ``.git`` (a clone, or a linked worktree's
    ``.git`` file), never reaches it."""
    entries = [e for e in env.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep) if e]
    entries += _worktrees_ceiling(os.environ.get("PRECIS_SLICE_ROOT", ""))
    for folder in extra:
        entries += [str(folder), os.path.realpath(folder)]
    deduped = list(dict.fromkeys(entries))
    if deduped:
        env["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(deduped)
    return env


def _host_probe(argv: list[str]) -> str | None:
    """``argv``'s stripped stdout under the WORKER's own environment (its
    real home: this is the lander reading its host's setup, never a land
    child), or ``None`` on any failure. ``Popen`` rather than ``run``, with
    a 10 s bound (killed past it); the seam tests replace. Only the two
    probes it exists for run — ``git config``/``git …`` and ``docker context
    inspect`` — each from a literal argv head (the launch-admission
    ratchet's probe rule)."""
    opts: dict[str, Any] = {
        "cwd": "/",
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
    }
    try:
        if argv[:1] == ["git"]:
            proc = subprocess.Popen(["git", *argv[1:]], **opts)
        elif argv[:3] == ["docker", "context", "inspect"]:
            proc = subprocess.Popen(["docker", "context", "inspect", *argv[3:]], **opts)
        else:
            return None
    except (OSError, ValueError):
        return None
    try:
        out, _ = proc.communicate(timeout=10)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        proc.kill()
        try:
            proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        return None
    if proc.returncode != 0 or not isinstance(out, str):
        return None
    return out.strip() or None


#: What :func:`_host_tools_env` resolved, per worker-env shape (the names
#: that decide the answer), so the probes run once per process.
_HOST_FACTS: dict[tuple[str, ...], dict[str, str]] = {}


def _host_tools_env() -> dict[str, str]:
    """What land children need from the worker's real home, by name
    (gr8888659) — resolved here, before :func:`land_env` swaps ``HOME``:

    * ``UV_CACHE_DIR`` — uv's warm cache (``$XDG_CACHE_HOME/uv``, else
      ``~/.cache/uv``): without it every land re-downloads the world into
      an empty home.
    * ``UV_PYTHON_INSTALL_DIR`` — uv's managed interpreters, when the
      worker has some, so ``UV_PYTHON`` still resolves offline.
    * ``DOCKER_HOST`` — the docker CLI's current-context endpoint, when the
      unit pins none: the context store lives in the real
      ``~/.docker``, which a land child no longer sees.
    * ``GIT_AUTHOR_*``/``GIT_COMMITTER_*`` — the worker's git identity from
      its global/system config, which the empty home and
      ``GIT_CONFIG_NOSYSTEM`` hide from ship's squash commit.

    A name the worker env already sets is left to :func:`land_env`'s
    inheritance; a probe that fails sets nothing."""
    env = os.environ
    key = tuple(
        env.get(k, "")
        for k in (
            "HOME",
            "XDG_CACHE_HOME",
            "XDG_DATA_HOME",
            "XDG_CONFIG_HOME",
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_NOSYSTEM",
            "DOCKER_CONFIG",
            "DOCKER_CONTEXT",
            "PATH",
        )
    )
    cached = _HOST_FACTS.get(key)
    if cached is not None:
        return dict(cached)
    home = Path.home()
    facts: dict[str, str] = {
        "UV_CACHE_DIR": str(Path(env.get("XDG_CACHE_HOME") or home / ".cache") / "uv")
    }
    pythons = Path(env.get("XDG_DATA_HOME") or home / ".local" / "share") / "uv"
    if (pythons / "python").is_dir():
        facts["UV_PYTHON_INSTALL_DIR"] = str(pythons / "python")
    if not env.get("DOCKER_HOST"):
        endpoint = _host_probe(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
        )
        if endpoint and "://" in endpoint and "\n" not in endpoint:
            facts["DOCKER_HOST"] = endpoint
    # The git identity is not an env name (review blocker 4: GIT_AUTHOR_*
    # would override a caller's ``-c user.*``, repo_land's squash author):
    # :func:`_fresh_land_home` writes it into the child's own .gitconfig.
    for field in ("user.name", "user.email"):
        value = _host_probe(["git", "config", "--get", field])
        if value and not set(value) & set('\n"\\'):
            facts[f"\0{field}"] = value
    _HOST_FACTS[key] = facts
    return dict(facts)


def _fresh_land_home(identity: dict[str, str] | None = None) -> Path:
    """A new, empty home for one land child (gr8888659): a ``home-*``
    directory under a per-user ``0700`` parent in the temp dir (refused and
    replaced by the bare temp dir when that parent is not this user's
    directory), with a docker config of its own — only the host's CLI
    plugin dir (``docker compose``), no registry login, no credential
    helper, no context store."""
    base = Path(tempfile.gettempdir())
    parent = base / f"precis-land-homes-{os.getuid()}"
    try:
        parent.mkdir(mode=0o700, exist_ok=True)
        st = parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise OSError(f"{parent} is not this user's directory")
        parent.chmod(0o700)
        # rule (iv), round 7: no deletion in the land path — old homes are
        # the land-env-prune lane's to remove, never this lander's
    except OSError:
        parent = base
    home = Path(tempfile.mkdtemp(prefix="home-", dir=parent))
    real_config = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
    plugins = real_config / "cli-plugins"
    docker = home / ".docker"
    docker.mkdir(mode=0o700)
    if identity:
        # Only the worker's git identity: no helper, no url rewrite, no
        # include — git var and ship's squash commit read it; the lander's
        # own git runs with GIT_CONFIG_GLOBAL=/dev/null and ignores it.
        lines = ["[user]\n"] + [
            f'\t{field.split(".", 1)[1]} = "{value}"\n'
            for field, value in sorted(identity.items())
        ]
        (home / ".gitconfig").write_text("".join(lines), encoding="utf-8")
    (docker / "config.json").write_text(
        json.dumps({"cliPluginsExtraDirs": [str(plugins)] if plugins.is_dir() else []}),
        encoding="utf-8",
    )
    return home


def land_env() -> dict[str, str]:
    """The fixed environment every land-spawned child starts from (rule
    ii, round 7: by allowlist): :data:`LAND_ENV_NAMES` plus the named
    :data:`LAND_ENV_KNOBS` that are not credential-shaped, with
    ``UV_NO_CONFIG=1`` (uv reads no ``uv.toml`` — the tree's, a parent's
    or the user's) and git's system and global config off. Callers add the factory credential on top:
    :func:`precis.workers.factory_git.git_auth_env` for the lander's own
    fetch/push/gh launches (trusted code). Ship gets no credential: its
    origin is the lander's local mirror
    (:func:`~precis.workers.factory_git_mirror.mirror_ship_env`), which
    the lander itself populates and syncs under the credential wiring.
    ``GIT_NO_REPLACE_OBJECTS=1`` is SET, not inherited: the mirror, the
    shared dir and the worktree gitdir are all same-uid writable, and a
    ``refs/replace/*`` planted for an oracle-verified sha must never
    substitute the object a child's trusted read resolves — ship's
    fetch/merge, the drift helper's own ``rev-list``, a gate child's
    git calls alike (review td660513, pre-land pass). ``PATH`` gains the
    worker user's ``~/.local/bin`` appended when ``uv`` is installed
    there but missing from the inherited PATH — a non-login coder
    service carries no shell-hook PATH (gr702644), and ship plus its
    nested ``/usr/bin/env uv`` helpers must still resolve it; the append
    preserves the operator's PATH precedence
    (:func:`~precis.workers.job_types.run_slice.path_with_user_uv`, the
    same rule ``slice_env`` gives the session itself). ``GIT_CEILING_DIRECTORIES``
    names the host checkout's worktrees directory (:func:`_with_ceiling`), so
    a land folder that lost its ``.git`` is an error for ship and everything
    under it, never the host checkout above (gr742505).

    gr8888659 — no credential reachable through the environment or a
    home-relative lookup: ``HOME`` is a fresh empty directory per call
    (:func:`_fresh_land_home`), ``SSH_AUTH_SOCK``, ``GH_CONFIG_DIR``,
    ``XDG_*``, ``DOCKER_CONFIG`` and ``DOCKER_CONTEXT`` are not passed,
    ``PGPASSFILE=/dev/null`` (libpq and the vault's own fallback),
    ``GIT_CONFIG_NOSYSTEM=1`` (a system credential helper such as the
    macOS keychain's) and :data:`LAND_SSH_COMMAND` (ssh's keys live in
    the passwd home, not ``$HOME``). The file-layer secret fallback
    (``~/.secrets/pw``) resolves under the empty home. What the steps
    still need from the real home is passed by name
    (:func:`_host_tools_env`: uv's cache and interpreters, the docker
    endpoint, the git identity). A same-user process can still open a
    file by absolute path; this closes the default lookups, and the
    branch's code no longer runs host-side in a quick land at all."""
    env = {k: os.environ[k] for k in LAND_ENV_NAMES if os.environ.get(k)}
    for name in LAND_ENV_KNOBS:
        value = os.environ.get(name)
        if (
            value
            and name not in env
            and name not in _LAND_ENV_DROPPED
            and not _LAND_ENV_SECRET_RE.search(name)
        ):
            env[name] = value
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["UV_NO_CONFIG"] = "1"
    patched = _rs.path_with_user_uv(env.get("PATH"))
    if patched != (env.get("PATH") or os.defpath):
        env["PATH"] = patched
    # round 7a-2 (d): a FIXED PATH — absolute, existing directories only; an
    # empty or ``.`` entry (the cwd: the candidate tree) never resolves a
    # tool a land child starts by name
    env["PATH"] = _land_git.fixed_path(env.get("PATH"))
    facts = _host_tools_env()
    identity = {k[1:]: v for k, v in facts.items() if k.startswith("\0")}
    for name, value in facts.items():
        if not name.startswith("\0"):
            env.setdefault(name, value)
    # The gate's daemon by its own name (addendum 2): main's harness starts
    # the gate's containers on PRECIS_GATE_DOCKER_HOST, never on whatever
    # DOCKER_HOST a child inherits. An operator's own value wins, and then
    # every land child talks to that daemon (review should-fix 9).
    if env.get("PRECIS_GATE_DOCKER_HOST"):
        env["DOCKER_HOST"] = env["PRECIS_GATE_DOCKER_HOST"]
    elif env.get("DOCKER_HOST"):
        env["PRECIS_GATE_DOCKER_HOST"] = env["DOCKER_HOST"]
    home = _fresh_land_home(identity)
    env.update(
        HOME=str(home),
        DOCKER_CONFIG=str(home / ".docker"),
        PGPASSFILE=os.devnull,
        GIT_SSH_COMMAND=LAND_SSH_COMMAND,
        # review blocker 5: with no credential helper left, git must fail
        # at once on an unauthenticated remote, never prompt on a tty
        GIT_TERMINAL_PROMPT="0",
        GCM_INTERACTIVE="never",
    )
    # rule (ii), round 7a-2: the ONE hardened git env (no system or global
    # config, no hooks/fsmonitor/attributes/ext transport); the git
    # identity rides it as command-scope config, which a caller's own
    # ``-c user.*`` still overrides (review blocker 4)
    env = _land_git.harden_env(env, extra=tuple(sorted(identity.items())))
    # round 7a-2 H4: ship's scrub-env reads THE LANDER'S trusted copy of the
    # git hardening list (this worker's own package), never the candidate's
    env["PRECIS_LAND_GIT_CONFIG"] = str(_land_git.LAND_GIT_CONFIG_FILE)
    return _with_ceiling(env)


# ── Seams (tests monkeypatch these) ────────────────────────────────


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run ``git <args>`` in ``cwd``; never raises on a non-zero exit.

    Never the worker's ambient env (review td660513, gr659929):
    ``run_slice._git`` inherits ``os.environ`` wholesale — the factory
    token and its ``GH_TOKEN`` shadow included — and the repos these
    calls touch are branch-writable, so a planted ``hooks/*``,
    ``core.fsmonitor``, filter or transport redirect would meet the
    token in a spawned child's env. The scrubbed local env drops the
    credential names and blinds system/global config, and hooks are
    off (:data:`~precis.workers.factory_git_mirror.TRUSTED_ARGS`). The
    transports that need the credential — the origin branch delete in
    :func:`_cleanup`, :func:`_push_branch` — ride the mirror's fresh
    ops gitdir instead.

    A ``cwd`` directly under a ``.claude/worktrees`` directory (a land's
    clone, a PR land's or a probe's worktree — in any repository, the
    second-repository lander included) also gets that directory as a git
    ceiling: if the folder lost its ``.git`` the call fails instead of
    running in the checkout above it (gr742505). The folder's own ``.git``
    file or directory is found first, so a worktree works as before."""
    folder = Path(cwd).parent
    extra = (
        (folder,)
        if folder.name == "worktrees" and folder.parent.name == ".claude"
        else ()
    )
    return subprocess.run(
        ["git", *_factory_git_mirror.TRUSTED_ARGS, *args],
        cwd=str(cwd),
        env=_factory_git_mirror.local_env(_with_ceiling(land_env(), *extra)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=300,
    )


def _launch(
    argv: list[str],
    *,
    cwd: Path,
    log: Path,
    exit_file: Path,
    env: dict[str, str],
    pass_fds: tuple[int, ...] = (),
    store: Any = None,
    work_class: str = "land",
    pid_file: Path | None = None,
    job_id: int | None = None,
) -> int:
    """Start ``argv`` detached (run_slice's launcher, stdin from
    ``/dev/null``). ``pass_fds`` are fds the child inherits — the land
    flock rides one so it is held for the ship's whole life (gr650484).
    With a real ``store`` the launch is admitted first
    (:func:`admission.spawn`); a full host raises
    :class:`admission.Refused`. ``job_id`` hands the holds to that job's
    poll (gr762788). Returns the pid (= the process group)."""
    compute_launch.check()
    return _rs._launch(
        argv,
        cwd=cwd,
        stdin=Path(os.devnull),
        log=log,
        exit_file=exit_file,
        env=env,
        pass_fds=pass_fds,
        store=store,
        work_class=work_class,
        pid_file=pid_file,
        job_id=job_id,
    )


#: Env names a gate child must never carry (gr8888659): the credential
#: names and the host user's credential stores. :func:`land_env` never
#: passes them; :func:`run_gate_as` refuses a launch that would.
_GATE_ENV_FORBIDDEN: frozenset[str] = frozenset(
    {
        "PRECIS_FACTORY_GIT_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "PRECIS_DATABASE_URL",
        "PRECIS_MCP_TOKEN",
        "SSH_AUTH_SOCK",
        "GH_CONFIG_DIR",
    }
)


#: Command-scope git config names (the mirror's url rewrite) are not
#: secrets though ``_KEY`` matches them.
_GIT_CONFIG_SCOPE_RE = re.compile(r"GIT_CONFIG_(?:KEY|VALUE)_\d+|GIT_CONFIG_COUNT")


def _worker_homes() -> set[str]:
    """The worker's own home, as ``HOME`` names it and as the passwd
    entry has it (what ssh and an empty ``HOME`` fall back to), resolved."""
    import pwd

    homes = {os.environ.get("HOME") or ""}
    try:
        homes.add(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        pass
    return {os.path.realpath(h) for h in homes if h}


def _gate_env_refusal(env: dict[str, str]) -> str | None:
    """Why ``env`` may not reach a gate child, else ``None``."""
    bad = sorted(
        name
        for name in env
        if name in _GATE_ENV_FORBIDDEN
        or name
        in ("DOCKER_CONTEXT", "PRECIS_SHIP_TEST_GATE_CMD", "PRECIS_TEST_PASSENV")
        or name.startswith("XDG_")
        or (
            _LAND_ENV_SECRET_RE.search(name)
            and not _GIT_CONFIG_SCOPE_RE.fullmatch(name)
        )
    )
    if bad:
        return f"gate env carries {', '.join(bad)}"
    home = env.get("HOME") or ""
    if not home:
        return "gate env names no HOME (an empty one falls back to the worker's)"
    if os.path.realpath(home) in _worker_homes():
        return "gate env carries the worker's own HOME"
    return None


def run_gate_as(
    how: str,
    argv: list[str],
    *,
    cwd: Path | str,
    env: dict[str, str],
    timeout: float | None = None,
    venv: Path | None = None,
    **kw: Any,
) -> Any:
    """THE door for every host-side process that executes branch-tree code,
    or main's harness against the branch tree (gr8888659, addendum 2): the
    checked lane's collect probe and selector, the land-tree venv probe,
    the test step, the verify probes and ship. ``how`` is ``"run"``
    (:func:`subprocess.run`), ``"popen"`` (:class:`subprocess.Popen`) or
    ``"launch"`` (the detached :func:`_launch`); ``kw`` goes to that call.

    Today it runs the child as the worker's own user, under ``env`` — which
    must be a :func:`land_env` derivative: a credential name or the
    worker's real ``HOME`` refuses the launch (``RuntimeError``). It is the
    one place a later land-run user or socket-activated runner takes over
    (a configuration change, not a rewrite), and
    ``tests/test_land_boundary.py`` fails when land_slice spawns such a
    process anywhere else. Until then the same-user reads the land-run
    user removes remain: the worker's environment and memory, and files
    under the worker's home opened by absolute path."""
    why = _gate_env_refusal(env)
    if why is not None:
        raise RuntimeError(f"{why}; refusing the launch")
    # Round 5 (addendum 5): every land child's Python environment is the
    # lander's, outside the tree — uv never looks for a ``.venv`` in it —
    # and no child writes bytecode into the tree.
    bound = venv or _bound_env_for(Path(cwd))
    if bound is None:
        raise RuntimeError("no land environment is bound; refusing the launch")
    root = land_envs_root().resolve()
    if not bound.is_absolute() or root not in bound.resolve().parents:
        raise RuntimeError(
            f"the land environment {bound} is not under {root}; refusing the launch"
        )
    # round 7: a land's environment launches nothing until its sync
    # finished (the ready marker for its sha); a verify probe's own
    # ``probe-*`` directory is never provisioned (its children are in
    # containers)
    if not bound.name.startswith("probe-") and not _ready(
        bound, bound.name.split(".", 1)[0]
    ):
        raise RuntimeError(
            f"the land environment {bound} never finished its sync; refusing the launch"
        )
    env = {
        **env,
        "UV_PROJECT_ENVIRONMENT": str(bound),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if how == "run":
        if timeout is None:
            raise ValueError("run_gate_as: a 'run' needs a timeout")
        return subprocess.run(argv, cwd=cwd, env=env, timeout=timeout, **kw)
    if how == "popen":
        return subprocess.Popen(argv, cwd=cwd, env=env, **kw)
    if how == "launch":
        return _launch(argv, cwd=Path(cwd), env=env, **kw)
    raise ValueError(f"run_gate_as: unknown mode {how!r}")


def _process_alive(pid: int) -> bool:
    return _rs._process_alive(pid)


def _evict_stack(project: str, *, volumes: bool) -> bool:
    """``docker compose -p <project> down`` on one slice stack
    (:mod:`precis.workers.slice_stacks`); never raises — docker trouble is
    a cleanup note, not a job failure."""
    try:
        return _slice_stacks.evict_project(project, volumes=volumes)
    except Exception:  # pragma: no cover — defensive; the land is real
        log.warning("land_slice: compose down of %s failed", project, exc_info=True)
        return False


def _sweep_stacks(*, keep: Path | None = None) -> list[str]:
    """The pre-launch sweep of gone/idle ``precis-test-slice-*`` stacks on
    this host (:func:`slice_stacks.sweep`); never raises."""
    try:
        return _slice_stacks.sweep(keep=keep)
    except Exception:  # pragma: no cover — defensive; a launch must go on
        log.warning("land_slice: slice-stack sweep failed", exc_info=True)
        return []


def _now() -> datetime:
    """The clock (UTC); a seam so tests move time."""
    return datetime.now(UTC)


def _gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run ``gh <args>`` (the PR close); never raises on a non-zero exit.
    Round 7a-2 (g, d): under :func:`land_env` plus the factory credential
    wiring — never the worker's ambient environment — with gh by its
    absolute path on the fixed PATH and the lander's ops dir as cwd."""
    env = _factory_git.git_auth_env(base=land_env())
    gh = os.environ.get("PRECIS_GH_BIN") or _land_git.trusted_exe("gh", env["PATH"])
    if not gh or not os.path.isabs(gh):
        return subprocess.CompletedProcess(
            ["gh", *args], 127, stdout="", stderr="gh not found on the fixed PATH"
        )
    from precis.workers.job_types import pr_action

    return pr_action._gh(args, env=env, cwd=str(_rs.ops_root()), exe=gh)


def _pending_gates(store: Any, plan_tag: str, todo_id: int) -> list[tuple[int, bool]]:
    """``(gate id, blocked-by todo_id)`` of every live ``sha-in-prod`` gate
    tagged ``plan_tag`` whose ``args.sha`` is still :data:`PENDING_SHA`."""
    with store.pool.connection() as conn:
        if todocore_read.on_core("todo"):
            rows = todocore_slices.pending_sha_gates(
                todocore_read.reader(conn),
                root=int(plan_tag[5:]),
                todo_id=todo_id,
                pending_sha=PENDING_SHA,
            )
        else:
            rows = todorows_queues.pending_sha_gates(
                conn, todo_id=todo_id, plan_tag=plan_tag, pending_sha=PENDING_SHA
            )
    return [(int(r[0]), bool(r[1])) for r in rows]


# ── Subject ────────────────────────────────────────────────────────


def with_handle(subject: str, todo_id: int) -> str:
    """``subject`` with ``td<todo_id>`` in its trailing handle list (added
    to an existing ``(grN)`` list, else appended as `` (td<id>)``), the
    text before the list trimmed so the whole fits :data:`SUBJECT_CAP`
    characters."""
    subject = " ".join(subject.split())
    handle = f"td{todo_id}"
    m = _HANDLES_RE.search(subject)
    if m is None:
        head, handles = subject, handle
    else:
        head, handles = subject[: m.start()], m.group(1)
        if handle not in re.findall(_HANDLE, handles):
            handles = f"{handles}, {handle}"
    tail = f" ({handles})"
    head = head.rstrip()
    if len(head + tail) > SUBJECT_CAP:
        head = _rs.cap_subject_chars(head, SUBJECT_CAP - len(tail))
    return head + tail


#: Commit subjects that never label the squash (gr574383): a
#: red-test-first ``test`` commit and ship's own ``wip(<branch>):``
#: snapshot. When every commit is one, the last stands in — a test
#: subject still lands.
_NO_LAND_RE = re.compile(r"^(?:test|wip)(?:\([^)]*\))?!?:")


def squash_subject(
    subjects: list[str], todo_id: int, node: str | None = None
) -> str | None:
    """The squash subject: ``node`` — the brief's stated ``subject:`` line
    (:func:`_node_subject`) — when given; else from the branch's commit
    subjects (oldest first), the LAST non-test/wip commit — never the
    first commit blindly and never an early commit just for naming
    ``td<todo_id>`` (gr574383: a red-test-first commit used to win, and
    the slice landed under its test subject; the td599723 review: an
    early ``feat`` still beat the fix-ups that came after it). Through
    :func:`with_handle`. ``None`` for no commits."""
    subjects = [s.strip() for s in subjects if s.strip()]
    if not subjects:
        return None
    if node and node.strip():
        return with_handle(node, todo_id)
    pool = [s for s in subjects if not _NO_LAND_RE.match(s)]
    if not pool:
        # Every commit is a test/wip: the last stands in — a test subject
        # still lands, and the newest is still not the first blindly.
        return with_handle(subjects[-1], todo_id)
    return with_handle(pool[-1], todo_id)


#: A ``subject:`` line's value is taken only when it already looks
#: conventional — the same type set ``scripts/ship``'s subject lint
#: enforces — so a prose "subject:" in a brief cannot poison the land.
_SUBJECT_LINE_RE = re.compile(
    r"^subject:\s*("
    r"(?:feat|fix|docs|test|chore|build|refactor|perf|ci|release|revert)"
    r"(?:\([^)]*\))?!?: \S.*)$"
)


def _node_subject(store: Any, todo_id: int) -> str | None:
    """The brief's stated squash subject: the first conventional
    ``subject:`` line on the todo — its body first, then the newest
    ``brief:``/``handoff:`` comment (the builder's final hand-off may
    carry one). ``None`` when the brief states none (gr574383)."""
    if store is None:
        return None
    body, latest, _latest_ord = _rs._brief_parts(store, todo_id)
    for text in (body, latest or ""):
        for line in text.splitlines():
            m = _SUBJECT_LINE_RE.match(line.strip())
            if m:
                return m.group(1).strip()
    return None


def _branch_subjects(tree: Path, onto: str | None = None) -> list[str] | None:
    """The branch's own commit subjects, oldest first — ahead of
    ``origin/main``, or of ``origin/<onto>`` for a release fix (its tree
    is cut from the release, whose own fixes are not the slice's).
    Merge commits are
    skipped (gr627889): the land squashes the branch, so a builder's
    ``Merge origin/main into slice/...`` resolving a collision is not a
    candidate squash subject (it failed ship's ``type(scope):`` lint three
    times a chain); ``scripts/ship`` resolves its own message the same way
    (``--no-merges``)."""
    proc = _git(
        [
            "log",
            "--reverse",
            "--no-merges",
            "--format=%s",
            f"origin/{onto or 'main'}..HEAD",
        ],
        tree,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.splitlines()


# ── Ship output ────────────────────────────────────────────────────


def _lines(log_text: str) -> list[str]:
    return [_ANSI_RE.sub("", ln).rstrip() for ln in log_text.splitlines()]


def ship_status(log_text: str) -> str | None:
    """The last ``SHIP_STATUS: <token>`` token in ship's output."""
    for line in reversed(_lines(log_text)):
        m = _STATUS_RE.search(line)
        if m:
            return m.group(1)
    return None


def cross_line(log_text: str) -> str | None:
    """The last ``✖`` line in ship's output (its failure verdict)."""
    for line in reversed(_lines(log_text)):
        if "✖" in line:
            return line.strip()
    return None


_GATE_ERROR_RE = re.compile(
    r"^(?:\S+\.py:\d+(?::\d+)?: (?:error|[A-Z]{1,4}\d{3,4})\b|FAILED |ERROR |E {3})"
)
#: Ruff's FULL format (the pinned ruff's default): a ``CODE [*] message``
#: header line, then `` --> path:L:C`` on a following line. Condensed to
#: the concise shape ``path:L:C CODE message`` so both ruff dialects read
#: alike on the handoff (gr573347: a full-format ruff red reached the todo
#: as the bare ✖ verdict).
_RUFF_HEAD_RE = re.compile(r"^([A-Z]{1,4}\d{3,4})(?:\s+\[\*\])?\s+(.+)$")
_RUFF_LOC_RE = re.compile(r"^-->\s*(\S+?):(\d+):(\d+)\s*$")
_GATE_ERROR_LINES = 20
_GATE_ERROR_CHARS = 2500


def gate_error_lines(log_text: str) -> str:
    """The lint gate's own error lines in ship's output — mypy
    (``path.py:N: error: …``), ruff concise (``path.py:N:M: F401 …``) and
    full (``F401 [*] msg`` + `` --> path:L:C``, condensed to the concise
    shape) and pytest (``FAILED …`` / ``E   …``) — joined, at most
    :data:`_GATE_ERROR_LINES` and :data:`_GATE_ERROR_CHARS`; ``''`` when
    there are none. The next session's brief starts from the ``handoff:``
    comment, so the red's reason has to ride it (td565331: six mypy errors
    reached the todo as the one ✖ verdict line and nothing else)."""
    lines = _lines(log_text)
    out: list[str] = []
    for i, line in enumerate(lines):
        s = line.strip()
        if _GATE_ERROR_RE.match(s):
            out.append(s)
        else:
            head = _RUFF_HEAD_RE.match(s)
            if head:
                for ahead in lines[i + 1 : i + 4]:
                    loc = _RUFF_LOC_RE.match(ahead.strip())
                    if loc:
                        out.append(
                            f"{loc.group(1)}:{loc.group(2)}:{loc.group(3)}: "
                            f"{head.group(1)} {head.group(2)}"
                        )
                        break
        if len(out) >= _GATE_ERROR_LINES:
            break
    text = "\n".join(out)
    if len(text) > _GATE_ERROR_CHARS:
        text = text[:_GATE_ERROR_CHARS].rstrip() + " …"
    return text


_GATE_EXCERPT_LINES = 40
_GATE_EXCERPT_CHARS = 3000


def gate_red_excerpt(log_text: str) -> str:
    """The last :data:`_GATE_EXCERPT_LINES` non-blank lines before the last
    ``✖`` line — the step banner plus the tool output leading to the
    verdict — capped at :data:`_GATE_EXCERPT_CHARS` (the tail kept: what
    died is nearest the ✖). ``''`` with no ``✖``. Fallback for
    :func:`gate_error_lines`: when no line parses, this is all the next
    session gets — the land log dies with the worktree (gr573347)."""
    lines = _lines(log_text)
    cross = max((i for i, ln in enumerate(lines) if "✖" in ln), default=None)
    if cross is None:
        return ""
    kept = [ln for ln in lines[:cross] if ln.strip()]
    text = "\n".join(kept[-_GATE_EXCERPT_LINES:])
    if len(text) > _GATE_EXCERPT_CHARS:
        text = "…\n" + text[-_GATE_EXCERPT_CHARS:]
    return text


#: Ship's verdict when the checked lane's pytest is red (``die`` in
#: ``scripts/ship``): only this cross triggers the outside-diff verify —
#: a lint or contract red is the branch's outright.
CHECKED_RED_MARK = "checked selection is RED"
#: The ``short test summary info`` banner; FAILED/ERROR lines count only
#: inside its block (which ends at the next ``===`` banner) — an
#: unindented captured-stdout line elsewhere cannot inject a fake id.
_SUMMARY_START_RE = re.compile(r"^=+\s*short test summary info\s*=+$")
_FAILED_ID_RE = re.compile(r"^(?:FAILED|ERROR)\s+(.+)$")


def _summary_id(rest: str) -> str | None:
    """The id half of a summary line: the text before the first `` - ``
    OUTSIDE square brackets — a parametrized id may itself contain
    `` - `` inside them (``t[a - b]``). ``None`` for unbalanced brackets
    or an empty id."""
    depth = 0
    for i, ch in enumerate(rest):
        if depth == 0 and rest.startswith(" - ", i):
            head = rest[:i].strip()
            return head or None
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth < 0:
                return None
    if depth != 0:
        return None
    head = rest.strip()
    return head or None


def _short_test_summary(log_text: str) -> Iterator[str]:
    """Yield the lines inside pytest's short summary."""
    in_summary = False
    for line in _lines(log_text):
        if _SUMMARY_START_RE.match(line):
            in_summary = True
            continue
        if not in_summary:
            continue
        if line.startswith("="):
            break
        yield line


def _test_failure_lines(log_text: str) -> Iterator[tuple[str | None, str]]:
    """Yield IDs and their error lines from pytest's short summary."""
    for line in _short_test_summary(log_text):
        if match := _FAILED_ID_RE.match(line):
            yield _summary_id(match.group(1)), line


def failed_test_ids(log_text: str) -> list[str]:
    """Pytest's summary IDs in order. A malformed ID invalidates the set."""
    out: list[str] = []
    for ident, _ in _test_failure_lines(log_text):
        if ident is None or "::" not in ident:
            return []
        if ident not in out:
            out.append(ident)
    return out


def _diff_names(tree: Path) -> set[str] | None:
    """``git diff --name-only origin/main...HEAD``'s file set in ``tree``;
    ``None`` when the read itself fails — the caller then cannot place a
    test id inside or outside the diff at all (``outside_diff_ids``'s
    ``[]`` cannot tell a failed read from all-inside, review td823623)."""
    proc = _git(["diff", "--name-only", "origin/main...HEAD"], tree)
    if proc.returncode != 0:
        return None
    return {ln.strip() for ln in proc.stdout.splitlines() if ln.strip()}


def outside_diff_ids(tree: Path, ids: list[str]) -> list[str]:
    """The ids whose test file ``git diff --name-only origin/main...HEAD``
    in ``tree`` does not name. An unanswerable diff returns ``[]`` — an
    unverifiable red stays an ordinary red, never attempt-free."""
    changed = _diff_names(tree)
    if changed is None:
        return []
    return [i for i in ids if i.split("::", 1)[0] not in changed]


def _selector_stdout(
    tree: Path, timeout_s: float, *, admitted: str | None
) -> str | None:
    """``scripts/impacted-tests --stdin``'s stdout on the branch diff, run
    IN THE GATE CONTAINER (rule vi, round 7: the selector imports the
    branch's src/, so it never runs on the host) through the harness's
    ``scripts/test --select-stdin`` — ``None`` when the diff or the
    selector cannot be read (no selector mode in the harness, non-zero
    exit, timeout, invalid UTF-8) — and, rule (iii), when the tree's HEAD
    is not EXACTLY ``admitted`` (a missing admission included)."""
    want = (admitted or "").strip().lower()
    if not _SHA.fullmatch(want) or _head_of(tree).lower() != want:
        return None
    # round 7a-2 (d4): only a VERIFIED main harness checkout runs it (bound
    # in memory or on disk, its ready marker checked) — never the
    # candidate's own scripts/test, whatever a restart forgot
    if _harness_home(tree) is None:
        return None
    diff = _git(["diff", "--name-only", "origin/main...HEAD"], tree)
    script, harness_env = _test_harness(tree)
    if (
        diff.returncode != 0
        or not script.is_file()
        or "--select-stdin" not in script.read_text(encoding="utf-8", errors="replace")
    ):
        return None
    try:
        cp = run_gate_as(
            "run",
            [str(script), "--select-stdin"],
            input=diff.stdout,
            cwd=str(tree),
            env=_container_probe_env(tree, harness_env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return None
    if cp.returncode != 0:
        return None
    return cp.stdout


# Bound the replay both by target count and by the OS argv budget. A cold
# testmon map (or a package change) can legitimately select the whole suite.
_CHECKED_TARGET_LIMIT = 1024
_CHECKED_ARG_BYTES = 64 * 1024
_CHECKED_TARGETS_PREFIX = "precis checked pytest targets: "


def _bounded_test_targets(raw: object) -> list[str] | None:
    if not isinstance(raw, list) or not 0 < len(raw) <= _CHECKED_TARGET_LIMIT:
        return None
    targets: list[str] = []
    for target in raw:
        if not isinstance(target, str) or not target.isprintable():
            return None
        file = Path(target.split("::", 1)[0])
        if (
            not file.is_relative_to("tests")
            or ".." in file.parts
            or file.suffix != ".py"
        ):
            return None
        targets.append(target)
    if sum(len(target.encode("utf-8")) + 1 for target in targets) > _CHECKED_ARG_BYTES:
        return None
    return targets


def _checked_selection_full(tree: Path, admitted: str | None) -> bool | None:
    """Read the legacy selector fallback for a checked run without a receipt
    (``None`` — unreadable, or HEAD is not the admitted commit)."""
    out = _selector_stdout(tree, 120, admitted=admitted)
    if out is None:
        return None
    return out.strip() == "FULL"


def _checked_target_receipt(
    handle: dict[str, Any],
) -> tuple[str, list[str] | None] | None:
    """Read the last receipt, distinguishing an absent receipt from an unbounded one."""
    for line in reversed(_lines(_rs._read_log(handle))):
        if line.startswith(_CHECKED_TARGETS_PREFIX):
            kind, _, payload = line.removeprefix(_CHECKED_TARGETS_PREFIX).partition(" ")
            try:
                return kind, _bounded_test_targets(json.loads(payload))
            except ValueError:
                return kind, None
    return None


def is_main_refusal(cross: str | None) -> bool:
    """True when ``cross`` (a :func:`cross_line` result) is ship refusing on
    main's state (:data:`MAIN_REFUSAL_MARKS`), not on the branch."""
    return bool(cross) and any(mark in str(cross) for mark in MAIN_REFUSAL_MARKS)


def is_host_refusal(cross: str | None) -> bool:
    """True when ``cross`` is ship refusing on the lander's own host
    (:data:`HOST_REFUSAL_MARKS`: the docker VM disk preflight)."""
    return bool(cross) and any(mark in str(cross) for mark in HOST_REFUSAL_MARKS)


def host_refusal_line(log_text: str) -> str | None:
    """The last host-side refusal line in ship's output, or ``None``. These
    carry no ✖ (jo552075: ``scripts/ship: docker VM disk has 4 GB free; …``),
    so :func:`cross_line` misses them."""
    for line in reversed(_lines(log_text)):
        if is_host_refusal(line):
            return line.strip()
    return None


def gate_kill_line(log_text: str, exit_code: int | None) -> str | None:
    """The last gate-kill line in ship's output, or ``None``. The WHOLE
    log is scanned — ship's later generic "gate is RED" ✖ at the tail
    must not hide an earlier kill line — but the marks stay anchored
    (:data:`GATE_KILL_137_RE`, :data:`GATE_KILL_XDIST_RE`): failure output
    quoting the literals is a mid-line match and an ordinary red. A clean
    exit cannot be a kill (``scripts/test`` retries a lone 137 itself, so
    a mark can sit in a successful log); ``None`` — a dead ship that left
    no exit file — stays eligible: it is itself a kill suspect."""
    if exit_code == 0:
        return None
    for line in reversed(_lines(log_text)):
        if GATE_KILL_137_RE.match(line) or GATE_KILL_XDIST_RE.match(line):
            return line.strip()
    return None


def refusal_side(cross: str | None) -> str | None:
    """``"main"`` / ``"host"`` for a refusal that is not about the branch,
    else ``None``."""
    if is_main_refusal(cross):
        return "main"
    if is_host_refusal(cross):
        return "host"
    return None


def nothing_new(log_text: str) -> bool:
    """True when ship took its nothing-new guard (:data:`_NOTHING_NEW_MARK`,
    or ``--onto``'s :data:`_NOTHING_NEW_ONTO_RE`): a green exit that
    squashed nothing, so no sha is the slice's."""
    return any(
        _NOTHING_NEW_MARK in line or _NOTHING_NEW_ONTO_RE.search(line)
        for line in _lines(log_text)
    )


#: Lines ship's ``gate_slot_acquire`` prints while it queues (the lib's
#: wait banner, the position re-announce and the per-slot holder dump).
#: While the newest log line is one of these the land is parked behind
#: sibling gates — the slot wait is real queueing, so it does not eat
#: the job's wall (gr598110 item 4: the wall clock starts when the gate
#: starts).
_GATE_SLOT_CHATTER_RE = re.compile(
    r"^(?:waiting for a gate slot|gate slot: (?:next up|waiting at position)"
    r"|\s+gate slot \d+(?: \(legacy\))?:|\(steals a slot immediately)"
)
#: Slot chatter that ends the wait — a steal means a slot was won, a
#: give-up or an access refusal means ship exits next.
_GATE_SLOT_DONE_RE = re.compile(
    r"^(?:stole gate slot|gate slot: (?:gave up|cannot|needs write access"
    r"|PRECIS_GATE_WAIT_MAX_S))"
)
#: ``scripts/test``'s queue ticker — its ``hb_start "gate-slot wait"``
#: prints ``scripts/test: gate-slot wait … Ns`` on stderr every 10 s
#: while the run queues inside ``gate_slot_acquire``. In a verify probe's
#: log the ticker displaces the holder dump as the newest line, so the
#: scan below skips it: it carries no queue state of its own and a LIVE
#: wait would otherwise read as working and stop re-arming the deadline
#: (td600305). Only this phase's ticker is transparent — the next
#: phase's (``test db up``, ``pytest``) proves the wait ended.
_GATE_SLOT_HEARTBEAT_RE = re.compile(r"^scripts/test: gate-slot wait\b")


def gate_slot_waiting(log_text: str) -> str | None:
    """The newest gate-slot wait line when the live ship is queued inside
    ``gate_slot_acquire``, else ``None``. Only slot chatter prints while
    it waits, so the wait lasts exactly as long as the newest non-blank
    line is chatter — any other line (the gate's own output, a steal, a
    give-up) means it left the queue. The holder dump is INDENTED
    (``  gate slot 0: …``), so the match runs on the unstripped line —
    stripping first made every real queue log read as working and the
    wait ate the deadline (td599058). ``scripts/test``'s
    ``gate-slot wait`` ticker lines (:data:`_GATE_SLOT_HEARTBEAT_RE`)
    ride the same log every 10 s and would otherwise displace the
    chatter as the newest line (td600305); skipped for the newest-line
    pick, a ticker still answers ``waiting`` on its own when it is all
    the log holds."""
    last = ""
    heartbeat = ""
    for line in _lines(log_text):
        if not line.strip():
            continue
        if _GATE_SLOT_HEARTBEAT_RE.match(line):
            heartbeat = line
        else:
            last = line
    if not last:
        return heartbeat.strip() or None
    if _GATE_SLOT_DONE_RE.match(last):
        return None
    return last.strip() if _GATE_SLOT_CHATTER_RE.match(last) else None


def _phase_started(phase: dict[str, Any]) -> float:
    """Epoch seconds of the phase's ``started_at`` — the deadline's
    anchor; this poll when the stamp is unreadable."""
    try:
        return (
            datetime.strptime(str(phase.get("started_at") or ""), _TS_FMT)
            .replace(tzinfo=UTC)
            .timestamp()
        )
    except ValueError:
        return _now().timestamp()


def _phase_seen(phase: dict[str, Any], now_ts: float) -> float:
    """Stamp ``polled_at`` for this live poll and return the instant the
    phase was last observed — the previous live poll, else its launch.
    The gap since is the current gate-slot wait's floor: nothing in it
    was seen working, so it counts as queue time, not wall."""
    seen = phase.get("polled_at")
    phase["polled_at"] = now_ts
    if isinstance(seen, (int, float)) and not isinstance(seen, bool):
        return float(seen)
    return _phase_started(phase)


def _wait_deadline(phase: dict[str, Any], seen: float, now_ts: float) -> float:
    """The phase's wall-clock deadline during a gate-slot wait, folded
    onto the handle: the stored ``deadline`` — ``started_at`` + wall +
    the waits already observed — grown by the gap since ``seen``.
    Anchoring the count in the handle keeps a re-adopted job on its own
    deadline instead of restarting the wall at the re-adopt poll
    (gr647913). A pre-fix handle carries no ``deadline``: anchored at
    its launch it folds to the old ``now + wall``."""
    deadline = phase.get("deadline")
    base = (
        float(deadline)
        if isinstance(deadline, (int, float)) and not isinstance(deadline, bool)
        else _phase_started(phase) + wall_seconds()
    )
    phase["deadline"] = base + max(now_ts - seen, 0.0)
    return float(phase["deadline"])


def infra_red(log_text: str, exit_code: int | None) -> str | None:
    """The red's class — ``"gate infrastructure"`` — when ship died on the
    gate's own machinery: a gate-kill line (:func:`gate_kill_line`'s
    anchored marks) or a bare exit 137 (128+SIGKILL with or without the
    mark, gr567471's OOM signature). ``None`` on a clean exit or an
    ordinary branch red. xdist's ``[gwN] node down:`` report is NOT a
    mark: it is the ordinary per-worker death line and rides the
    worker-crash rule — one retry, then a branch red. :func:`poll`
    routes every exit 137 — marked or bare — through the ``gate_kills``
    deferral itself, so it consults this only for the rest."""
    if exit_code == 0:
        return None
    if gate_kill_line(log_text, exit_code) is not None:
        return "gate infrastructure"
    if exit_code == 137:
        return "gate infrastructure"
    return None


def landed_short(log_text: str) -> str | None:
    """The sha on the line after ship's ``shipped — landed on main:`` (or
    ``… on release/r<N>:``, :data:`_LANDED_RE`)."""
    lines = _lines(log_text)
    for i in range(len(lines) - 1, -1, -1):
        if _LANDED_RE.search(lines[i]) and i + 1 < len(lines):
            token = (lines[i + 1].split() or [""])[0]
            if re.fullmatch(r"[0-9a-f]{7,40}", token):
                return token
    return None


def _landed_sha(log_text: str, tree: Path, onto: str | None = None) -> str | None:
    """The full landed sha: ship's report line resolved in ``tree``, else
    the land target's tip (``origin/main``, or ``origin/<onto>``)."""
    short = landed_short(log_text)
    tip = f"origin/{onto or 'main'}"
    for rev in ([f"{short}^{{commit}}"] if short else []) + [tip]:
        proc = _git(["rev-parse", "--verify", "--quiet", rev], tree)
        sha = proc.stdout.strip()
        if proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", sha):
            return sha
    return short


# ── Store writes ───────────────────────────────────────────────────


def _newest_comment(store: Any, todo_id: int) -> str | None:
    comments = [
        c for c in _rs._todo_chunks(store, todo_id) if c.chunk_kind == _rs._COMMENT_KIND
    ]
    if not comments:
        return None
    return str(max(comments, key=lambda c: c.ord).text or "")


def _close_todo(store: Any, todo_id: int) -> None:
    """``STATUS:done`` and every ``claimed-by:`` lease dropped (what the todo
    handler does on a terminal STATUS)."""
    if todocore_read.on_core("todo"):
        with store.pool.connection() as conn, conn.transaction():
            content = todocore_read.reader(conn)
            content.lock([todo_id], wait=True)
            row = todocore_read.one(content, todo_id)
            if row is not None:
                content.tag(
                    todo_id,
                    remove=[tag for tag in row.tags if tag.startswith("claimed-by:")],
                )
            todocore_write.put_status(
                content, todo_id, "done", connection=conn, event=False
            )
        return
    for value in _rs._open_tag_values(store, todo_id):
        if value.startswith("claimed-by:"):
            store.remove_tag(todo_id, Tag.open(value))
    store.add_tag(
        todo_id, Tag.closed("STATUS", "done"), set_by="system", replace_prefix=True
    )


def _record_land(store: Any, todo_id: int, sha: str | None, subject: str) -> list[str]:
    """The ``landed:`` comment + ``STATUS:done``, each only when land_notify
    did not write it. ``sha=None`` is the nothing-new land: the comment is
    :data:`NO_DIFF_NOTE`, so no reader of ``landed: <sha>`` finds a sha
    (gr561142). Returns what this wrote.

    A pin-bump node (``meta.pin_bump``, td659522 F7) gets the ``landed:``
    comment but stays open until its record says the gate image carries
    the new engine (``image.ready``): glue blocked by the node must not
    unblock on the land alone, and ``pin_bump``'s image wait closes it.

    The dedupe is keyed on the sha, not the newest comment: the
    skill-edit mint appends its own note after this record on some
    finishes, so a retried land tail would read a non-``landed:`` newest
    and stamp a duplicate. A sha-keyed check stays idempotent no matter
    what notes landed in between (and still writes a real land after a
    ``nothing new`` note, whose ``landed:`` line names no sha)."""
    wrote: list[str] = []
    if sha is not None:
        already = _landed_comment_sha(store, todo_id) == sha[:9].lower()
    else:
        already = (
            (_newest_comment(store, todo_id) or "")
            .lstrip()
            .lower()
            .startswith("landed:")
        )
    if not already:
        note = NO_DIFF_NOTE if sha is None else f"landed: {sha[:9]} — {subject}"
        _rs._append_comment(store, todo_id, note)
        wrote.append("landed comment")
    ref = _rs._todo_ref(store, todo_id)
    if ref is not None and (
        (ref.meta or {}).get(PENDING_LAND_KEY)
        or (ref.meta or {}).get(PRELAND_DEFER_FAILED_KEY)
        or (ref.meta or {}).get(PRELAND_HELD_KEY)
    ):
        # The pre-land hold (gr570506) is discharged: the landed: comment
        # is the record now, and the stamp must not read a post-land
        # review as pre-land. A stale preland_defer_failed (gr663738),
        # the FIX-round count (gr684815) and the preland_held stash
        # (gr681208) discharge with it.
        _rs._stamp_todo(
            store,
            todo_id,
            {
                PENDING_LAND_KEY: None,
                PRELAND_DEFER_FAILED_KEY: None,
                PRELAND_FIX_ROUNDS_KEY: None,
                PRELAND_HELD_KEY: None,
            },
        )
        wrote.append("pending_land cleared")
    if _pin_image_wait(ref):
        wrote.append("STATUS held: gate image wait (F7)")
    elif _rs._todo_status(store, todo_id) != "done":
        _close_todo(store, todo_id)
        wrote.append("STATUS:done")
    return wrote


def _pin_record(ref: Any) -> dict[str, Any] | None:
    """The ``meta.pin_bump`` record of a todo ref, or ``None``."""
    record = (getattr(ref, "meta", None) or {}).get("pin_bump") if ref else None
    return record if isinstance(record, dict) else None


def _pin_image_wait(ref: Any) -> bool:
    """A pin-bump node whose gate image does not carry the pin yet (its
    record's ``image.ready`` is not true): the land leaves it open."""
    record = _pin_record(ref)
    if record is None:
        return False
    image = record.get("image")
    return not (isinstance(image, dict) and image.get("ready") is True)


def _plan_tag(store: Any, todo_id: int) -> str | None:
    if todocore_read.on_core("todo"):
        with store.pool.connection() as conn:
            root = todocore_plan.plan_root(todocore_read.reader(conn), todo_id)
        return f"plan:{root}" if root is not None else None
    for value in _rs._open_tag_values(store, todo_id):
        if value.startswith("plan:") and value[5:].isdigit():
            return value
    return None


def pending_gate(store: Any, todo_id: int) -> int | None:
    """The plan's ``sha-in-prod`` gate this land fills: among the todo's
    plan's gates still at :data:`PENDING_SHA`, the one ``blocked-by`` the
    todo. ``None`` when the todo is in no plan or no pending gate is
    ``blocked-by`` it (so a revert task, which no gate waits on, never
    fills a gate that was reset after a REVERT verdict)."""
    plan = _plan_tag(store, todo_id)
    if plan is None:
        return None
    gates = _pending_gates(store, plan, todo_id)
    mine = [g for g, blocked_by_me in gates if blocked_by_me]
    return mine[0] if mine else None


def _write_gate(store: Any, gate_id: int, sha: str, todo_id: int) -> None:
    ref = _rs._todo_ref(store, gate_id)
    gate = dict((ref.meta or {}).get("gate") or {}) if ref is not None else {}
    args = dict(gate.get("args") or {})
    args["sha"] = sha
    _rs._stamp_todo(store, gate_id, {"gate": {**gate, "args": args}})
    _rs._append_comment(store, gate_id, f"sha: {sha} — landed by td{todo_id}")


#: ``landed: <sha>`` — the comment line whose sha a no-diff reland still
#: owes the pending gate (gr576154). ``landed: nothing``
#: (:data:`NO_DIFF_NOTE`) parses to no sha.
_LANDED_COMMENT_RE = re.compile(r"^landed:\s*([0-9a-f]{7,40})\b", re.IGNORECASE)

#: The reset/rearm boundary a review REVERT leaves on the requeued todo
#: (``plan_dispatch._review_revert``): its ``handoff: review: REVERT — …``
#: comment. A ``landed:`` comment OLDER than it names a sha the revert
#: took off main — recovering it would refill the gate with the reverted
#: commit (td626034). The ``(review td…; reverted by td…`` trailer is the
#: machine-written half, so a builder's own handoff quoting the verdict
#: never reads as the boundary.
_REVERT_HANDOFF_RE = re.compile(
    r"^handoff: review: REVERT\b[\s\S]*\(review td\d+; reverted by td\d+"
)


def _landed_comment_sha(store: Any, todo_id: int) -> str | None:
    """The sha the todo's newest ``landed: <sha>`` comment names. A reland
    after a land that pushed but died before its gate write finds no diff
    and no new sha — the earlier land's comment is the sha the plan's
    gate waits on (gr576154). ``None`` when no landed comment parses (a
    ``landed: nothing`` no-diff note, the todo never landed, or the only
    ``landed:`` comments predate the REVERT handoff — those name the
    reverted commit, td626034)."""
    comments = [
        c for c in _rs._todo_chunks(store, todo_id) if c.chunk_kind == _rs._COMMENT_KIND
    ]
    for c in sorted(comments, key=lambda c: c.ord, reverse=True):
        text = str(c.text).strip()
        if _REVERT_HANDOFF_RE.match(text):
            break
        for line in text.splitlines():
            m = _LANDED_COMMENT_RE.match(line.strip())
            if m is not None and m.group(1).lower() != PENDING_SHA:
                return m.group(1).lower()
    return None


# ── The gripe behind the plan ──────────────────────────────────────

#: The gripe comment chunk kind (``handlers.gripe._COMMENT_KIND``; restated:
#: workers never import handlers).
_GRIPE_COMMENT_KIND = "gripe_comment"

#: Gripe STATUS values a land leaves alone: terminal, or already on the
#: verify rung (``handlers.gripe.AUTO_VERIFY_STATUSES`` + the user rung).
_GRIPE_SETTLED = frozenset({"done", "wontfix", "verify", "auto_verify", "user_verify"})


def _gripe_comments(store: Any, gripe_id: int) -> list[str]:
    """The gripe's visible comments in document order, under its own gate."""
    if todocore_read.on_core("gripe"):
        with store.pool.connection() as conn:
            return [
                str(piece.text or "")
                for piece in todocore_comments.pieces(
                    todocore_read.reader(conn),
                    gripe_id,
                    _GRIPE_COMMENT_KIND,
                )
            ]
    return [
        str(chunk.text or "")
        for chunk in sorted(
            store.chunks.list_chunks_for_ref(gripe_id),
            key=lambda chunk: chunk.ord,
        )
        if chunk.chunk_kind == _GRIPE_COMMENT_KIND
    ]


def _append_gripe_comment(store: Any, gripe_id: int, text: str) -> None:
    """Append a land notice using the gripe's active layout."""
    if todocore_read.on_core("gripe"):
        with store.pool.connection() as conn, conn.transaction():
            todocore_write.append_comment(
                todocore_read.reader(conn), gripe_id, text, kind="gripe"
            )
        return
    chunks = store.chunks.list_chunks_for_ref(gripe_id)
    store.chunks.insert_chunks(
        gripe_id,
        [
            ChunkInsert(
                ord=max((int(chunk.ord) for chunk in chunks), default=0) + 1,
                text=text,
                meta={"chunk_kind": _GRIPE_COMMENT_KIND},
            )
        ],
    )


def _plan_gripe(store: Any, plan_tag: str) -> int | None:
    """The gripe the plan root is ``related-to`` (a ``gripe-fix`` plan), or
    ``None`` for any other plan."""
    root_id = int(plan_tag[5:])
    with store.pool.connection() as conn:
        if todocore_read.on_core("gripe"):
            row = todocore_plan.first_related_live_gripe(
                todocore_read.reader(conn), root_id
            )
        else:
            row = todorows_tree.first_related_live_gripe(conn, root_id=root_id)
    return int(row[0]) if row else None


def _file_review_followups(
    store: Any, todo_id: int, sha: str, findings: dict[str, str]
) -> int:
    """File approved findings once per landed SHA, with the source's live priority."""
    plan_tag = _plan_tag(store, todo_id)
    source_id = _plan_gripe(store, plan_tag) if plan_tag else None
    if todocore_read.on_core("gripe"):
        if not findings:
            return 0
        with store.pool.connection() as conn, conn.transaction():
            content = todocore_read.reader(conn)
            if todocore_read.on_core("todo"):
                content.lock([todo_id], wait=True)
            else:
                todorows_locks.lock_record_marker(conn, ref_id=todo_id)
            source_row = (
                todocore_read.one(content, source_id) if source_id is not None else None
            )
            existing = {
                row[0]
                for row in todocore_slices.review_findings_for_build(
                    content,
                    review_build=str(todo_id),
                    landed_sha=sha,
                )
            }
            filed = 0
            for finding, reason in findings.items():
                if finding in existing:
                    continue
                body = f"{finding}\n\nPre-land review of td{todo_id}, landed as {sha}."
                if reason:
                    body += f"\nBuilder declined: {reason}"
                priority = (
                    todocore_read.priority(source_row)
                    if source_row is not None
                    else None
                )
                row = content.put(
                    "gripe",
                    title=finding[:200],
                    text=body,
                    data={
                        "review_build": todo_id,
                        "landed_sha": sha,
                        "review_finding": finding,
                    },
                    tags=[
                        "STATUS:open",
                        "origin:pre-land-review",
                        *([f"PRIO:{priority}"] if priority is not None else []),
                    ],
                )
                content.link(
                    row.id,
                    "related-to",
                    source_id if source_id is not None else todo_id,
                    note={"landed_sha": sha},
                )
                filed += 1
        return filed
    source = store.get_ref(kind="gripe", id=source_id) if source_id else None
    filed = 0
    with store.atomic() as conn:
        # Serialize retries of the same land. Creation and provenance are atomic.
        if todocore_read.on_core("todo"):
            todocore_read.reader(conn).lock([todo_id], wait=True)
        else:
            todorows_locks.lock_record_marker(conn, ref_id=todo_id)
        rows = todorows_data.review_findings_for_build(
            conn, review_build=str(todo_id), landed_sha=sha
        )
        existing = {row[0] for row in rows}
        for finding, reason in findings.items():
            if finding in existing:
                continue
            body = f"{finding}\n\nPre-land review of td{todo_id}, landed as {sha}."
            if reason:
                body += f"\nBuilder declined: {reason}"
            ref = store.insert_ref(
                kind="gripe",
                slug=None,
                title=finding[:200],
                prio=source.prio if source is not None else None,
                meta={
                    "review_build": todo_id,
                    "landed_sha": sha,
                    "review_finding": finding,
                },
                conn=conn,
            )
            store.chunks.insert_chunks(
                ref.id,
                [ChunkInsert(ord=0, text=body, meta={"chunk_kind": "gripe_body"})],
                conn=conn,
            )
            store.add_tag(
                ref.id, Tag.closed("STATUS", "open"), set_by="system", conn=conn
            )
            store.add_tag(
                ref.id, Tag.open("origin:pre-land-review"), set_by="system", conn=conn
            )
            store.add_link(
                src_ref_id=ref.id,
                dst_ref_id=source_id if source_id is not None else todo_id,
                relation="related-to",
                meta={"landed_sha": sha},
                set_by="system",
                conn=conn,
            )
            filed += 1
    return filed


def _resolve_gripe(
    store: Any,
    gripe_id: int,
    sha: str,
    detail: str,
    *,
    status: str,
    settled_comment: bool = False,
) -> list[str]:
    """The one ``resolved:`` writer (td659522 step 4): ``resolved: <sha9>
    (main, release pending) — <detail>`` as the gripe's newest comment,
    unless the newest already is one naming the sha, then ``STATUS:<status>``.
    On core a gripe that moves gets the comment even then, so the comment
    is never older than the move the verifier measures from.
    A settled gripe (:data:`_GRIPE_SETTLED`) keeps its status and, unless
    ``settled_comment`` (land_notify's shape), gets no comment either.
    Returns what it did: ``resolved comment``, ``STATUS:<status>`` or
    ``left STATUS:<current>``."""
    if todocore_read.on_core("gripe"):
        with store.pool.connection() as conn, conn.transaction():
            content = todocore_read.reader(conn)
            content.lock([gripe_id], wait=True)
            row = todocore_read.one(content, gripe_id)
            current = todocore_status.status(row) if row is not None else None
            settled = current in _GRIPE_SETTLED
            core_did: list[str] = []
            if settled_comment or not settled:
                pieces = todocore_comments.pieces(
                    content, gripe_id, _GRIPE_COMMENT_KIND
                )
                newest = str(pieces[-1].text or "") if pieces else ""
                named = (
                    newest.lstrip().lower().startswith("resolved:")
                    and sha[:9] in newest
                )
                # A move into the verify cohort always gets its own comment:
                # the verifier counts only a sha written at or after the
                # gripe's latest move (precis.cli.gripe.core_verify_sha), so
                # an older comment naming the same sha would read as none.
                if not settled or not named:
                    todocore_write.append_comment(
                        content,
                        gripe_id,
                        f"resolved: {sha[:9]} (main, release pending) — {detail}",
                        kind="gripe",
                    )
                    core_did.append("resolved comment")
            if settled:
                core_did.append(f"left STATUS:{current}")
            else:
                todocore_write.put_status(
                    content, gripe_id, status, connection=conn, event=False
                )
                core_did.append(f"STATUS:{status}")
        return core_did
    current = next(
        (str(tag.value) for tag in store.tags_for(gripe_id) if tag.prefix == "STATUS"),
        None,
    )
    settled = current in _GRIPE_SETTLED
    did: list[str] = []
    if settled_comment or not settled:
        chunks = store.chunks.list_chunks_for_ref(gripe_id)
        comments = [c for c in chunks if c.chunk_kind == _GRIPE_COMMENT_KIND]
        newest = str(max(comments, key=lambda c: c.ord).text or "") if comments else ""
        if not (newest.lstrip().lower().startswith("resolved:") and sha[:9] in newest):
            store.chunks.insert_chunks(
                gripe_id,
                [
                    ChunkInsert(
                        ord=max((int(c.ord) for c in chunks), default=0) + 1,
                        text=f"resolved: {sha[:9]} (main, release pending) — {detail}",
                        meta={"chunk_kind": _GRIPE_COMMENT_KIND},
                    )
                ],
            )
            did.append("resolved comment")
    if settled:
        did.append(f"left STATUS:{current}")
    else:
        store.add_tag(
            gripe_id, Tag.closed("STATUS", status), set_by="system", replace_prefix=True
        )
        did.append(f"STATUS:{status}")
    return did


def _notify_gripe(
    store: Any, gripe_id: int, sha: str, subject: str, todo_id: int
) -> str:
    """What a session does after its own land (gr561932): ``resolved: <sha>``
    as the gripe's newest comment and ``STATUS:verify``; ``gripe_validate``
    closes it once the sha is on prod. Idempotent: a settled gripe is left
    alone, a comment already naming the sha is not repeated. Returns the
    summary line."""
    did = _resolve_gripe(
        store,
        gripe_id,
        sha,
        f"{subject} (landed by the factory, td{todo_id})",
        status="verify",
    )
    if "STATUS:verify" not in did:
        return f"gripe gr{gripe_id}: {did[-1]}"
    return f"gripe gr{gripe_id}: {', '.join(did)} written"


def _plan_source_todo(store: Any, plan_tag: str) -> int | None:
    """The source todo of a ``todo-build`` plan (its root's
    ``meta.source_todo``), or ``None`` for any other plan."""
    return source_of_root(store, int(plan_tag[5:]))


def _note_source_landed(
    store: Any, source_id: int, sha: str, subject: str, todo_id: int
) -> str:
    """The ``landed: <sha9> — <subject> (built by td<id>)`` comment on the
    source todo of a todo-build plan. Comment only: the source stays open
    until its sha is in prod (``plans.todo_chain.close_source``).
    Idempotent per sha, so a retried land tail writes no second one.
    Returns the summary line."""
    if has_landed_comment(store, source_id, sha):
        return f"source td{source_id}: landed note already posted"
    _rs._append_comment(
        store,
        source_id,
        f"landed: {sha[:9]} — {subject.strip()} (built by td{todo_id})",
    )
    return f"source td{source_id}: landed comment written, left open"


def _source_landed_first(store: Any, todo_id: int, sha: str, subject: str) -> list[str]:
    """The source's ``landed:`` comment, written BEFORE the gate fill that
    makes it unreachable: a retry skips a filled gate, so a comment that
    failed after the fill was never written (and the source sweep needs
    it). A failure here raises into the gate write, leaving the gate
    pending so the retry redoes both. Empty for any non-todo-build plan."""
    plan_tag = _plan_tag(store, todo_id)
    if plan_tag is None:
        return []
    source_id = _plan_source_todo(store, plan_tag)
    if source_id is None:
        return []
    return [_note_source_landed(store, source_id, sha, subject, todo_id)]


#: land_notify's ``_ITEM_RE`` — one ``((refs|part) )?(gr|td)N`` item;
#: group 1 marks the ``refs grN`` / ``part grN`` partial forms.
_ITEM_PARSE_RE = re.compile(r"((?:refs|part)\s+)?(gr|td)(\d+)")
_MAX_HANDLES = 8

#: scripts/gripe-note's ``fixed_gripe_ids`` source: the subject's
#: trailing gripe-only ``(grN[, grM])`` — a mixed ``(gr1, td2)`` tail is
#: land_notify's, not gripe-note's — and the body's ``Fixes: grN[, grM]``
#: trailer lines.
_GRIPE_NOTE_SUBJECT_RE = re.compile(r"\((gr\d+(?:[,\s]+gr\d+)*)\)\s*$")
_GRIPE_NOTE_TRAILER_RE = re.compile(
    r"^\s*fixes:\s*(gr\d+(?:[,\s]+gr\d+)*)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_GRIPE_NOTE_ID_RE = re.compile(r"gr(\d+)")


def _gripe_note_ids(message: str) -> list[int]:
    """``scripts/gripe-note``'s ``fixed_gripe_ids``: the subject line's
    trailing ``(grN…)`` plus every ``Fixes:`` trailer's ids, distinct, in
    order."""
    lines = message.splitlines()
    found: list[str] = []
    if lines and (m := _GRIPE_NOTE_SUBJECT_RE.search(lines[0])):
        found.append(m.group(1))
    found += [m.group(1) for m in _GRIPE_NOTE_TRAILER_RE.finditer("\n".join(lines[1:]))]
    seen: dict[int, None] = {}
    for group in found:
        for m in _GRIPE_NOTE_ID_RE.finditer(group):
            seen.setdefault(int(m.group(1)), None)
    return list(seen)


def _subject_handles(subject: str) -> list[tuple[str, int, bool]]:
    """The subject's trailing handles as ``(kind, id, partial)`` — what
    ship's land_notify would have walked had ``PRECIS_LAND_NOTIFY=0``
    not held it (review td660513 finding 4: the lander writes them only
    after the origin sync verified the sha)."""
    m = _HANDLES_RE.search(subject.strip())
    if m is None:
        return []
    out: list[tuple[str, int, bool]] = []
    seen: set[tuple[str, int]] = set()
    for item in _ITEM_PARSE_RE.finditer(m.group(1)):
        kind = "gripe" if item.group(2) == "gr" else "todo"
        key = (kind, int(item.group(3)))
        if key in seen:
            continue
        seen.add(key)
        out.append((kind, key[1], item.group(1) is not None))
        if len(out) >= _MAX_HANDLES:
            break
    return out


def _landed_elsewhere(store: Any, todo_id: int) -> str | None:
    """The second repo ``todo_id`` landed in (``meta.landed_repo``,
    stamped by ``repo_land``), or ``None`` for a precis todo."""
    ref = _rs._todo_ref(store, todo_id)
    repo = (getattr(ref, "meta", None) or {}).get(_lanes.LANDED_REPO_KEY)
    if isinstance(repo, str) and repo and repo != _lanes.DEFAULT_REPO:
        return repo
    return None


def _open_build_roots(store: Any, gripe_ids: list[int]) -> dict[int, list[int]]:
    """``{gripe_id: [chain root ids]}`` for the gripes whose fix build is
    still in flight (gr686283) — the lander-side twin of land_notify's
    ``gripes --fix-open`` read. The predicate is the factory's own
    (:func:`precis.workers.gripe_dispatch.open_build_roots`)."""
    from precis.workers import gripe_dispatch

    return gripe_dispatch.open_build_roots(store, gripe_ids)


def _deferred_notify(
    store: Any, subject: str, sha: str, todo_id: int, tree: Path
) -> list[str]:
    """What ship's post-land steps held back, written by the lander after
    the origin sync verified ``sha`` (review td660513 finding 4):

    * ``scripts/gripe-note`` first (``PRECIS_GRIPE_NOTE=0``): the
      ``landed <sha9> on main`` comment on every gripe the squash
      message names — subject-tail ``(grN…)`` and ``Fixes:`` trailers —
      skipped when the gripe already carries that comment;
    * then ``scripts/lib/land_notify.py`` (``PRECIS_LAND_NOTIFY=0``):
      other todos get the ``landed:`` comment + done (a todo that
      landed in a second repo is left alone, :func:`_landed_elsewhere`),
      a ``refs grN``/``part grN`` the partial comment alone, a gripe
      whose fix build is still in flight (an open chain
      :func:`_open_build_roots` reports — gr686283) the same partial
      comment alone, a plain gripe the resolved comment +
      ``STATUS:auto_verify``.

    gripe-note's comment lands before land_notify's so a ``resolved:``
    stays the newest — ship's own order. This land's own todo is written
    by :func:`_record_land` already."""
    notes: list[str] = []
    # The squash message ship committed: the subject plus any Fixes:
    # trailers it carried — read unauthenticated from the shared object
    # store, falling back to the subject alone.
    show = _git(["show", "-s", "--format=%B", sha], tree)
    message = (show.stdout or "") if show.returncode == 0 else ""
    text = f"landed {sha[:9]} on main"
    for gid in _gripe_note_ids(message or subject):
        comments = _gripe_comments(store, gid)
        if any(comment.strip() == text for comment in comments):
            notes.append(f"gripe gr{gid}: landed note already posted")
            continue
        _append_gripe_comment(store, gid, text)
        notes.append(f"gripe gr{gid}: landed note")
    source: int | None = None
    unknown = False
    try:
        plan_tag = _plan_tag(store, todo_id)
        if plan_tag is not None:
            source = _plan_source_todo(store, plan_tag)
    except Exception:
        # The source may be among the handles: none of them can be told
        # from it, so no todo handle is closed (gripe handles are not
        # todos and go on as ever).
        unknown = True
        log.warning(
            "land_slice: reading td%d's source todo failed; todo handles "
            "in the subject are left open",
            todo_id,
        )
    handles = _subject_handles(subject)
    for kind, n, _partial in handles:
        if kind != "todo":
            continue
        if n == todo_id:
            continue
        if unknown:
            notes.append(f"todo td{n}: left open (plan source unreadable)")
            continue
        if n == source:
            # The source of a todo-build plan is marked ``landed:`` by
            # :func:`_note_source_landed` and closed once the sha is in
            # prod, never at the land.
            log.info(
                "land_slice: td%d's subject names its source td%d; "
                "not closed at the land",
                todo_id,
                n,
            )
            notes.append(f"todo td{n}: left open (the plan's source todo)")
            continue
        elsewhere = _landed_elsewhere(store, n)
        if elsewhere is not None:
            # td659522: its ``landed:`` sha is that repo's (the
            # reviewer's target read); a precis sha there would lie.
            notes.append(f"todo td{n}: left alone (it landed in {elsewhere})")
            continue
        wrote = _record_land(store, n, sha, subject)
        notes.append(
            f"todo td{n}: "
            + (", ".join(wrote) + " written" if wrote else "already recorded")
        )
    # gr686283: the open-chain read runs AFTER the todo loop — a named
    # build node this land just closed must not count as in flight.
    # A fault fails safe like land_notify's unreadable read: every plain
    # gripe demotes to partial rather than a false ``resolved:``.
    plain = [n for kind, n, partial in handles if kind == "gripe" and not partial]
    open_roots: dict[int, list[int]] = {}
    if plain:
        try:
            open_roots = _open_build_roots(store, plain)
        except Exception:
            log.warning("land_slice: open-build read failed", exc_info=True)
            open_roots = {gid: [] for gid in plain}
    for kind, n, partial in handles:
        if kind != "gripe":
            continue
        why = ""
        if not partial:
            if n in open_roots:
                roots = ", ".join(f"td{r}" for r in open_roots[n])
                why = f"open build {roots}" if roots else "build state unreadable"
        if partial or why:
            # ``landed (partial):`` — touches the gripe, no status.
            text = f"landed (partial): {sha[:9]} — {subject.strip()}"
            comments = _gripe_comments(store, n)
            newest = comments[-1] if comments else ""
            if newest.lstrip().startswith("landed (partial):") and sha[:9] in newest:
                notes.append(f"gripe gr{n}: already noted")
                continue
            _append_gripe_comment(store, n, text)
            suffix = f" ({why})" if why else ""
            notes.append(f"gripe gr{n}: partial landed comment{suffix}")
        else:
            # land_notify's resolved path — ``resolved:`` comment +
            # ``STATUS:auto_verify`` (it auto-verifies; _notify_gripe's
            # ``STATUS:verify`` belongs to the plan's own gripe); it
            # comments on a settled gripe too.
            did = _resolve_gripe(
                store,
                n,
                sha,
                f"landed: {subject.strip()}",
                status="auto_verify",
                settled_comment=True,
            )
            notes.append(f"gripe gr{n}: {', '.join(did)}")
    return notes


# ── Cleanup ────────────────────────────────────────────────────────


def _land_clone(tree: Path) -> bool:
    """Whether ``tree`` is a clone this lander cut
    (:func:`_slice_ws.attempt_dir` with :data:`_slice_ws.ROLE_LAND`), as
    against a linked worktree of the host checkout (a PR land's, or a slice
    land minted before gr741695 and still running)."""
    parsed = _slice_ws.parse_attempt_dir(tree)
    return parsed is not None and parsed[2] == _slice_ws.ROLE_LAND


def _land_floor(tree: Path) -> int | None:
    """The land job's id, which names its clone: the task's
    ``meta.build_floor`` once this land has landed (an attempt ref of a job
    with a smaller id is never continued from). ``None`` for a folder that
    is not a land clone."""
    parsed = _slice_ws.parse_attempt_dir(tree)
    if parsed is None or parsed[2] != _slice_ws.ROLE_LAND:
        return None
    return parsed[1]


def _cleanup(
    tree: Path,
    branch: str,
    todo_id: int = 0,
    store: Any = None,
    journal: Path | None = None,
) -> list[str]:
    """After a land: remove the folder, the attempt refs and the origin
    branch (when pushed). One note per step; failures are reported, not
    raised.

    A land's own clone (:func:`_land_clone`) goes through
    :func:`_slice_ws.drop` (its Compose project, then the directory; the
    clone's branch goes with it), then :func:`_slice_ws.delete_builds`
    deletes the todo's attempt refs in the hub and the task's
    ``meta.build_ref`` is cleared: the work is on main now, and a ref left
    behind would start a later attempt of the same todo from commits that
    are already landed. ``meta.conflict`` (:data:`CONFLICT_KEY`) goes with
    it: the conflict an earlier land stamped is resolved. The same write
    stamps ``meta.build_floor`` with this land job's id, always — also
    stamped when the land record is written (:func:`_landed_finish`), so a
    crash between the record and this cleanup is covered. That write comes
    before the refs are deleted, and they are kept when it fails. A linked worktree
    (a PR land, a land minted before
    gr741695) is removed with its stack and its branch only when this land
    made them. The origin branch (``refs/factory/slice/<id>`` /
    ``refs/heads/slice/<id>`` on GitHub) is never deleted by a land.

    Rule (iv) NARROWED (round 7a-2): every removal here is of something
    THIS land recorded creating, by exact path or id, in its own journal
    (:func:`_journal_add`) — its folder and compose project, the exact
    attempt ref (at the sha) it cut from, a PR worktree and branch it made.
    Anything not in the journal — an identically named directory, volume
    or ref — is left alone (the land-env-prune lane's to judge), and the
    origin branch, which the builder pushed and no land creates, is never
    deleted here."""
    notes: list[str] = []
    try:
        root = _rs.slice_root()
    except RuntimeError as exc:
        return [f"cleanup skipped: {exc}"]

    if _land_clone(tree):
        if not (
            _journal_has(journal, "folder", str(tree))
            and _journal_has(journal, "compose", _slice_stacks.project_for_tree(tree))
        ):
            notes.append(
                f"folder drop: skipped ({tree.name} is not in this land's journal)"
            )
            gone = False
        else:
            drop_notes: list[str] = []
            try:
                gone = _slice_ws.drop(tree, notes=drop_notes)
            except Exception as exc:  # the land is real; a note, not a failure
                gone = False
                drop_notes.append(f"{type(exc).__name__}: {exc}")
            notes.append(
                "folder drop: ok"
                if gone
                else f"folder drop: FAILED ({'; '.join(drop_notes)[:200]})"
            )
        if todo_id > 0:
            # The stamp first, and the delete only when it took (repo_land's
            # rule): refs deleted under a ``build_ref`` that still names
            # them, with no floor in, refuse a reopened task at launch. With
            # the floor in, a ref left behind (a failed delete, a ref in
            # another host's hub) is never read.
            stamped = store is None
            if store is not None:
                stamps: dict[str, Any] = {BUILD_REF_KEY: None, CONFLICT_KEY: None}
                floor = _land_floor(tree)
                if floor is not None:
                    stamps[BUILD_FLOOR_KEY] = floor
                try:
                    _rs._stamp_todo(store, todo_id, stamps)
                    stamped = True
                    notes.append(
                        f"meta.{BUILD_REF_KEY}: cleared"
                        + (f", {BUILD_FLOOR_KEY} {floor}" if floor is not None else "")
                    )
                except Exception as exc:
                    notes.append(f"meta.{BUILD_REF_KEY}: clear FAILED ({exc})")
            if stamped:
                notes.extend(_delete_journaled_refs(journal, root))
            else:
                notes.append("attempt refs kept: the task's meta could not be stamped")
        _unlink_land_lock(tree, todo_id)
        notes.append("origin branch: left (not created by this land)")
        return notes

    def step(label: str, args: list[str]) -> bool:
        proc = _git(args, root)
        if proc.returncode == 0:
            notes.append(f"{label}: ok")
            return True
        notes.append(f"{label}: FAILED ({(proc.stderr or proc.stdout).strip()[:200]})")
        return False

    # The warm compose stack dies with the tree (gr570133): a
    # precis-test-slice-* project left up keeps a postgres and a sleep-
    # infinity gate on the 8 GiB docker VM, and the SessionStart reapers
    # never run on this host. -v: the tree is gone, nothing is kept. A
    # tree that names no slice project (a dep_check-pinned path) is a
    # designed skip — evict_project would refuse it anyway, and a FAILED
    # note misreads that as docker trouble.
    project = _slice_stacks.project_for_tree(tree)
    if not _journal_has(journal, "compose", project):
        notes.append(f"compose down: skipped ({project} is not in this land's journal)")
    elif not project.startswith(_slice_stacks.SLICE_PREFIX):
        notes.append(f"compose down: skipped (not a slice project: {project})")
    elif _evict_stack(project, volumes=True):
        notes.append("compose down: ok")
    else:
        notes.append(
            "compose down: FAILED "
            f"(docker compose -p {project} down --remove-orphans -v)"
        )
    if _journal_has(journal, "pr_tree", str(tree)):
        step("worktree remove", ["worktree", "remove", str(tree)])
    else:
        notes.append(
            f"worktree remove: skipped ({tree.name} is not in this land's journal)"
        )
    if _journal_has(journal, "pr_branch", branch):
        step("branch -D", ["branch", "-D", branch])
    else:
        notes.append(f"branch -D: skipped ({branch} is not in this land's journal)")
    notes.append("origin branch: left (not created by this land)")
    return notes


def _delete_journaled_refs(journal: Path | None, root: Path) -> list[str]:
    """Delete exactly the attempt ref(s) this land's journal recorded cutting
    from, each only while it still holds the recorded sha (``update-ref -d
    <ref> <sha>``) — never the todo's other refs (round 7a-2 e)."""
    entries = _journal_entries(journal, "ref")
    if not entries:
        return ["attempt refs: none in this land's journal (left)"]
    hub = _slice_ws.hub_path(root)
    notes: list[str] = []
    for entry in entries:
        ref, sha = entry.get("id", ""), entry.get("sha", "")
        if not ref.startswith("refs/factory/build/") or not _SHA.fullmatch(sha):
            notes.append(f"attempt ref {ref or '?'}: skipped (not exact)")
            continue
        try:
            done = _git(["update-ref", "-d", ref, sha], hub)
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"attempt ref {ref}: delete FAILED ({type(exc).__name__})")
            continue
        notes.append(
            f"attempt ref {ref}: "
            + ("deleted" if done.returncode == 0 else "kept (moved or gone)")
        )
    return notes


def _delete_remote_branch(root: Path, branch: str) -> list[str]:
    """``git push --delete`` of the landed slice branch — an
    authenticated transport, so it never runs in ``root``'s own
    gitdir: the shared config and ``hooks/`` are branch-writable, and
    a ``push origin`` there would hand a planted ``pre-push`` hook or
    a ``url.insteadOf`` redirect the factory token (review td660513).
    The "is it on origin" check is the
    :func:`~precis.workers.factory_git_mirror.ls_remote` oracle — a
    non-repo cwd no on-disk config can redirect — and the delete
    pushes from a fresh ops gitdir under the credential wiring,
    exactly like :func:`_push_branch`. Both homes are checked and
    deleted in one push: the hidden ``refs/factory/<branch>`` the factory
    pushes now, and a ``refs/heads/<branch>`` an older build left as a
    visible branch. Notes; never raises."""
    try:
        url = _github_url(root)
        if url is None:
            return ["origin branch: skipped (no trusted origin url)"]
        env = _factory_git.git_auth_env(base=land_env())
        gone = [
            f"{ns}{branch}"
            for ns in (SLICE_REF_NS, "refs/heads/")
            if (
                _factory_git_mirror.ls_remote(url, (branch,), env=env, namespace=ns)
                or {}
            ).get(branch)
        ]
        if not gone:
            return ["origin branch: not pushed"]
        ops = _factory_git_mirror._ops_repo(
            _factory_git_mirror.mirror_root(root),
            env=_factory_git_mirror.local_env(env),
        )
        if ops is None:
            return ["push --delete: FAILED (no ops repo)"]
        try:
            proc = _factory_git_mirror._run(
                [
                    "git",
                    *_factory_git_mirror.TRUSTED_ARGS,
                    "-C",
                    str(ops),
                    "push",
                    url,
                    "--delete",
                    *gone,
                ],
                cwd=ops,
                env=_factory_git_mirror.trusted_env(env),
                timeout=60.0,
            )
        finally:
            _factory_git_mirror._drop_ops(ops)
    except Exception as exc:
        return [f"origin branch: FAILED ({type(exc).__name__}: {exc})"]
    if proc.returncode == 0:
        return ["push --delete: ok"]
    err = (proc.stderr or proc.stdout or "").strip()[:200]
    return [f"push --delete: FAILED ({err})"]


# ── Submit gate ────────────────────────────────────────────────────


def _todo_rejection(store: Any, params: dict[str, Any]) -> str | None:
    """``_rs._todo_rejection`` plus the pre-land exception (gr570506): a
    build closed ``done`` with ``meta.pending_land`` stamped is the
    machine's own hold — the tick minted this job on the reviewer's LAND
    verdict, so that ``done`` is what the land expects, not a refusal.
    The exception ends at that hold (gr663909): a ``won't-do`` or
    ``auto-timeout`` on the stamped build is a ruling made while the
    land queued, and the queued land refuses like any terminal
    todo."""
    reason = _rs._todo_rejection(store, params.get("todo_id"))
    if reason is None or "is closed" not in reason:
        return reason
    todo_id = params.get("todo_id")
    if (
        store is not None
        and isinstance(todo_id, int)
        and _rs._terminal_ruling(store, todo_id) is None
    ):
        return None
    return reason


def _repo_refusal(store: Any, params: dict[str, Any]) -> str | None:
    """Why this job may not land (td659522), or ``None``. The default repo
    lands here through the tree's ``scripts/ship``. Another repo is admitted
    (and ``submit``/``poll``/``kill`` hand it to ``repo_land``) only when
    the job's own ``params.repo`` names it, its profile's ``lander`` is
    ``land_slice``, ``factory.open_repos`` lists it, and the todo's
    ``repo:`` tag agrees with the param. A job with no ``params.repo`` (a
    hand mint, a pre-profile job) whose todo is tagged for another repo
    stays refused: it must never run ``scripts/ship``."""
    todo_id = params.get("todo_id")
    names = [params["repo"]] if params.get("repo") is not None else []
    if store is not None and isinstance(todo_id, int):
        names += _rs.slice_repos(store, todo_id)
    other = [str(n) for n in names if n != _lanes.DEFAULT_REPO]
    if not other:
        return None
    lead = f"land_slice: repo {other[0]!r} cannot be landed here: "
    if jobapi.on_run():
        return (
            lead + "per-repo job leases have no job.run contract; "
            "next: land this repository by hand until its lease path is ported"
        )
    repo = params.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        return lead + "the job has no params.repo; next: land the slice by hand"
    repo = repo.strip()
    profile = _lanes.repo_profile(repo)
    if profile is None or profile.lander != "land_slice":
        return lead + "its profile has no lander yet; next: land the slice by hand"
    if repo not in _lanes.open_repos(store):
        return lead + "factory.open_repos does not list it; next: land it by hand"
    mismatch = _rs._repo_param_rejection(store, todo_id, repo)
    return mismatch.replace("run_slice:", "land_slice:", 1) if mismatch else None


def validate_submit(
    store: Any, *, gripe_id: int | None = None, params: dict[str, Any]
) -> str | None:
    """Refuses while ``PRECIS_FACTORY=off``, for any repo but the default,
    and on a missing/closed todo."""
    del gripe_id
    if _rs.factory_off():
        return (
            "land_slice: the factory is off (PRECIS_FACTORY=off); next: unset it "
            "on the worker host to land slices"
        )
    wrong_repo = _repo_refusal(store, params)
    if wrong_repo is not None:
        return wrong_repo
    reason = _todo_rejection(store, params)
    return reason.replace("run_slice:", "land_slice:", 1) if reason else None


# ── Pull requests ──────────────────────────────────────────────────


def _pr_param(params: dict[str, Any]) -> int | None:
    pr = params.get("pr")
    if isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0:
        return None
    return pr


def _plan_pr(store: Any, todo_id: int) -> dict[str, Any] | None:
    """The plan root's ``meta.pr`` (``None`` outside a pr-intake plan)."""
    from precis.plans import pr_class

    try:
        return pr_class.pr_of(store, todo_id)
    except Exception:  # pragma: no cover — a land never fails on this read
        log.warning("land_slice: meta.pr read for td%d failed", todo_id, exc_info=True)
        return None


#: The worktree this land job created (a PR land's ``slice-pr-<n>``), so a
#: resumed submit of the SAME job may use it again; any other existing
#: tree is a reuse and refused (round 6).
LAND_OWN_TREE_KEY = "land_own_tree"


def _reused_pr_tree(ctx: Any, params: dict[str, Any], number: int) -> str | None:
    """The worktree a PR land would reuse, else ``None``: a pinned
    ``params.worktree`` (always somebody else's), or an existing
    ``slice-pr-<n>`` this job did not create."""
    from precis.workers.job_types import dep_check as _dc

    given = str(params.get("worktree") or "")
    if given:
        return given
    try:
        tree = _dc.pr_tree(_rs.slice_root(), number)
    except RuntimeError:
        return None  # _pr_worktree reports the unreadable root
    own = (getattr(ctx, "meta", None) or {}).get(LAND_OWN_TREE_KEY)
    if os.path.lexists(tree) and own != str(tree):
        return str(tree)
    return None


def _pr_worktree(
    params: dict[str, Any], number: int, head: str
) -> tuple[Path | None, str]:
    """``(worktree, '')`` for a PR land, or ``(None, why)``: the pinned
    ``params.worktree`` (must exist), else ``slice-pr-<n>`` cut here from
    the PR head, which must be EXACTLY ``head`` (the classified full sha;
    rule iii: a missing or abbreviated admission refuses)."""
    from precis.workers.job_types import dep_check as _dc

    head = head.strip().lower()
    if not _SHA.fullmatch(head):
        return None, (
            f"PR #{number} has no full classified head sha on record "
            f"({head or 'none'}); a land is admitted at one exact commit"
        )

    given = str(params.get("worktree") or "")
    if given:
        tree = Path(given)
        if tree.is_dir():
            return tree, ""
        return None, (
            f"pinned worktree {tree} is missing on this host (it holds "
            "dep_check's relock); reopen the plan's check node to re-run dep_check"
        )
    try:
        root = _rs.slice_root()
    except RuntimeError as exc:
        return None, str(exc)
    tree, branch = _dc.pr_tree(root, number), _dc.pr_branch(number)
    if not tree.is_dir():
        fetch = _dc.fetch_pr_head(lambda args: _git(args, root), number, head, branch)
        if fetch.returncode != 0:
            return None, (
                f"git fetch of PR #{number}'s head into {branch} failed: "
                f"{fetch.stderr.strip()[:200]}"
            )
        add = _git(["worktree", "add", str(tree), branch], root)
        if add.returncode != 0:
            return None, f"git worktree add {tree} failed: {add.stderr.strip()[:200]}"
    rev = _git(["rev-parse", "HEAD"], tree).stdout.strip().lower()
    if rev != head:
        return None, (
            f"PR #{number}'s head is {rev[:9] or '?'}, not {head[:9]} (the sha "
            "the intake classified and the decision saw); a moved head needs "
            "a new intake"
        )
    return tree, ""


def land_target(store: Any, params: dict[str, Any], todo_id: int) -> str | None:
    """The release branch this land targets (release-train T1), else
    ``None`` for main: the slice todo's ``meta.land_target`` or a ``land
    target: release/r<N>`` line in its brief
    (:func:`precis.plans.release.land_target_of`). Read from the todo,
    not the job params, so every land mint path — run_slice's, the
    reviewer's LAND verdict, the re-land tick — lands the same place. A
    pull-request land is never a release fix."""
    if store is None or _pr_param(params) is not None:
        return None
    ref = _rs._todo_ref(store, todo_id)
    if ref is None:
        return None
    body, latest, _latest_ord = _rs._brief_parts(store, todo_id)
    return _release.land_target_of(ref.meta, body, latest)


def _release_closed(store: Any, todo_id: int, onto: str) -> str | None:
    """Why ``onto`` takes no more fixes, else ``None`` (release-train T1
    review): the plan's release has started or pinned its deploy
    (:func:`precis.plans.release.deploy_started` — the deploy owner's own
    records, read through the plan, since ship's round lock is this
    host's checkout), or the plan's release is not ``onto``. A todo in no
    release plan is not checked; an unreadable record fails closed."""
    try:
        rel = _release.release_of(store, todo_id)
        if rel is None:
            return None
        want = _release.release_branch(str(rel["rN"]))
        if want != onto:
            return f"the plan's release is {want}, not {onto}"
        return _release.deploy_started(store, todo_id)
    except Exception as exc:
        log.warning("land_slice: release state for td%d unreadable", todo_id)
        return f"the release's deploy state is unreadable ({type(exc).__name__})"


def _fetch_onto(tree: Path, onto: str) -> bool:
    """Refresh ``origin/<onto>`` in ``tree`` (best-effort: the subject and
    already-landed reads fall back to their failure paths on a miss);
    whether the fetch succeeded, for the release sync's skip."""
    return (
        _git(
            [
                "fetch",
                "--quiet",
                "origin",
                f"+refs/heads/{onto}:refs/remotes/origin/{onto}",
            ],
            tree,
        ).returncode
        == 0
    )


def _pushed_tip_ahead(
    root: Path | None, tree: Path, branch: str, base_ref: str
) -> tuple[bool, str | None]:
    """Whether the pushed ``<branch>`` still carries work ``base_ref``
    lacks — what a ``no_land`` record would abandon while ``_cleanup``'s
    ``push --delete`` removes the branch holding it (review td682306 on
    gr681208: a held land naming a recut or reset worktree reads empty
    while the reviewed commits sit on the pushed branch — recording
    done there deletes them unlanded). ``(True, tip)`` — origin's tip
    is ahead; ``(True, None)`` — verified: nothing is pushed, or the
    tip is not ahead; ``(False, None)`` — the pushed state could not be
    verified.

    The tip read is the ``ls_remote`` oracle — what GitHub actually
    serves, the same read ``_delete_remote_branch`` trusts — never the
    ``refs/remotes/origin/*`` ref a builder session can rewrite in the
    shared common dir. The fetch afterwards only materializes the tip's
    objects for the ancestry read, and its answer is trusted only when
    the tracking ref lands exactly on the oracle's sha — a config
    redirect cannot pass that check."""
    if root is None:
        return False, None
    url = _github_url(root)
    if url is None:
        return False, None
    env = _factory_git.git_auth_env(base=land_env())
    tip: str | None = None
    src: str | None = None
    for ns in (SLICE_REF_NS, "refs/heads/"):
        remote = _factory_git_mirror.ls_remote(url, (branch,), env=env, namespace=ns)
        if remote is None:
            return False, None
        tip = remote.get(branch)
        if tip is not None:
            src = f"{ns}{branch}"
            break
    if tip is None or src is None:
        return True, None
    remote_ref = f"refs/remotes/origin/{branch}"
    try:
        fetch = _git(
            ["fetch", "-q", "origin", f"+{src}:{remote_ref}"],
            tree,
        )
        got = (_git(["rev-parse", remote_ref], tree).stdout or "").strip()
        if fetch.returncode != 0 or got != tip:
            return False, None
        anc = _git(["merge-base", "--is-ancestor", tip, base_ref], tree).returncode
        if anc == 0:
            return True, None
        if anc != 1:
            # git could not run the ancestry read — not a verified
            # "nothing pushed ahead" answer.
            return False, None
    except (OSError, subprocess.TimeoutExpired):
        return False, None
    return True, tip


def _pr_to_close(store: Any, params: dict[str, Any], todo_id: int) -> int | None:
    """The PR a green land closes: ``params.pr``, else the todo's
    ``meta.pr_close`` (the 'land after fixes' slice)."""
    number = _pr_param(params)
    if number is not None:
        return number
    ref = _rs._todo_ref(store, todo_id)
    raw = (ref.meta or {}).get("pr_close") if ref is not None else None
    return (
        raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None
    )


def _close_pr(store: Any, number: int, todo_id: int, sha: str) -> str:
    """Close PR ``number`` with a comment naming the squash sha; one note."""
    from precis.plans import pr_class

    pr = _plan_pr(store, todo_id) or {}
    repo = pr_class.resolve_repo(store, pr.get("repo"))
    if not repo:
        return f"PR #{number}: not closed (no owner/repo; set release.repo)"
    text = (
        f"Landed on main as {sha[:12]} (squash, td{todo_id}) by the precis "
        "lander. Closing: the change is on main."
    )
    proc = _gh(["pr", "close", str(number), "--repo", repo, "--comment", text])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:200]
        return f"PR #{number}: close FAILED ({err})"
    return f"PR #{number}: closed with the landed sha"


# ── Detached protocol ──────────────────────────────────────────────


class _MirrorRefreshError(RuntimeError):
    """The factory git mirror could not be refreshed from origin — infra,
    so the land ends attempt-free (gr730461)."""


#: The task meta key a land red on a conflict leaves (gr741695):
#: ``{head, ref, base_tip, files, at, job}`` — the commit that was to land and
#: the hub ref that holds it, the base's tip it conflicted with, the
#: conflicted paths as git reports them, when, and the land job's id
#: (``job``, an int: the dispatcher compares job ids, not this host's clock
#: in ``at`` against the database's, which a few seconds of skew misread).
#: The dispatcher reads it
#: to mint the conflict-only attempt; a land clears it (:func:`_cleanup`).
CONFLICT_KEY = "conflict"

#: Job meta ``land_start`` (:func:`_cut_land_folder`): ``{head, ref}`` the cut
#: resolved — the commit the clone stands on and the hub ref that holds it.
LAND_START_KEY = "land_start"

#: Ship's two ``die`` lines for a branch that does not integrate with the
#: base (``scripts/ship``: ``_squash_and_rebase`` and the in-lock forward
#: merge), the ✖ line the poll reads.
CONFLICT_MARKS: tuple[str, ...] = (
    "rebase conflict onto origin/main",
    "merge conflict integrating origin/main",
)


#: :func:`_drop_land_folder` modes: look for a ship behind the folder first
#: (the default: a failure after a ship ran), the caller knows none is
#: (a failure before any launch, which holds the land lock itself and would
#: read as one), or the caller knows one is (it is left for the host sweep).
FOLDER_PROBE = "probe"
FOLDER_DROP = "drop"
FOLDER_KEEP = "keep"


def is_conflict_refusal(cross: str | None) -> bool:
    """True when ``cross`` (a :func:`cross_line` result) is ship's rebase or
    merge conflict against the base (:data:`CONFLICT_MARKS`)."""
    return bool(cross) and any(mark in str(cross) for mark in CONFLICT_MARKS)


def _stamp_conflict(
    ctx: Any, todo_id: int, tree: Path, params: dict[str, Any], *, onto: str | None
) -> None:
    """Stamp ``meta.conflict`` (:data:`CONFLICT_KEY`) on the task from the
    clone ship left mid-rebase or mid-merge: the conflicted paths
    (``git diff --diff-filter=U``, as git prints them), the base tip ship
    integrated (``origin/<onto or main>`` in the clone) and the commit that
    was to land and the hub ref that holds it: what the cut resolved and
    recorded on the job (:data:`LAND_START_KEY` — a legacy land has no
    ``params.ref``, and ship's squash moves the clone's branch off
    ``head``), else ``params.head``, the task's pending land, the clone's
    branch. Best-effort and before the folder is dropped; a read
    that fails stamps what is known, and nothing here fails the land."""
    try:
        names = _git(["diff", "--name-only", "--diff-filter=U"], tree)
        files = (
            [p for p in (names.stdout or "").splitlines() if p.strip()]
            if names.returncode == 0
            else []
        )
        base_tip = (
            _git(
                [
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"refs/remotes/origin/{onto or 'main'}",
                ],
                tree,
            ).stdout
            or ""
        ).strip()
        cut_at = (getattr(ctx, "meta", None) or {}).get(LAND_START_KEY)
        cut_at = cut_at if isinstance(cut_at, dict) else {}
        head = (
            str(cut_at.get("head") or "").strip()
            or str(params.get("head") or "").strip()
            or _pending_land_head(ctx.store, todo_id)
        )
        if not head:
            branch = str(params.get("branch") or _rs.slice_branch(todo_id))
            head = (
                _git(
                    ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], tree
                ).stdout
                or ""
            ).strip()
        stamp: dict[str, Any] = {
            "head": head,
            "ref": str(cut_at.get("ref") or params.get("ref") or ""),
            "base_tip": base_tip,
            "files": files,
            "at": _now().strftime(_TS_FMT),
        }
        # No id, no ``job``: the dispatcher then compares clocks, as it does
        # for a stamp from before the field.
        job = int(getattr(ctx, "ref_id", 0) or 0)
        if job > 0:
            stamp["job"] = job
        _rs._stamp_todo(ctx.store, todo_id, {CONFLICT_KEY: stamp})
        ctx.append_chunk(
            "job_event",
            f"land_slice: conflict stamped on td{todo_id}: "
            f"{len(files)} conflicted path(s) against {base_tip[:12] or 'the base'}",
        )
    except Exception:
        log.warning("land_slice: conflict stamp on td%d failed", todo_id, exc_info=True)


def _fail(
    ctx: Any,
    todo_id: int,
    lane: Any,
    reason: str,
    *,
    handoff: str,
    attempt_free: str | None = None,
    verbatim: bool = False,
    folder: str = FOLDER_PROBE,
) -> None:
    """The red path: a ``handoff:`` for the next build session, the lease
    released (``attempt:<n>``), the job failed with ``reason``. The comment
    carries run_slice's ``_LANDER_HANDOFF_PREFIX`` marker so the retried
    builder's brief keeps it over an older ``brief:`` — it is the
    instruction the reopened todo exists to act on.

    ``attempt_free`` (gr570187) is the red's class when it was outside the
    diff (gate infrastructure killed the land): the job is marked
    ``meta.attempt_free = "infra-land"`` + ``meta.red_class`` so
    ``plan_dispatch`` re-mints a land — never a builder — and the lease
    goes back clean (``unclaim_todo``, no ``attempt:<n>``). A caller that
    also stamped ``meta.land_again_cap`` (a capped exit-137) parks the run
    at the ask instead: the tick does not re-land it on its own.
    ``verbatim=True`` (gr684320: a plain index.lock wait) stamps
    ``meta.attempt_free`` with the given reason itself — the dispatcher
    keeps a plain lock wait outside the re-land cap — while the lease
    still goes back clean.

    The job's own clone is dropped last (:func:`_drop_land_folder`; the
    ``folder`` modes are its) unless a ship is still behind it; nothing is
    saved first, because the lander adds no work of its own and the hub
    holds the commit that was to land (gr741695: the old park-save pushed
    the branch tip to GitHub here)."""
    attempt = None
    try:
        _rs._append_comment(
            ctx.store, todo_id, f"{_rs._LANDER_HANDOFF_PREFIX} {handoff}"
        )
    except Exception:  # pragma: no cover — the job outcome still lands
        log.warning("land_slice: handoff comment on td%d failed", todo_id)
    if attempt_free is not None:
        if verbatim:
            ctx.set_meta(**{_rs.ATTEMPT_FREE_KEY: attempt_free})
            suffix = f"; todo td{todo_id} back to open (no attempt: {attempt_free})"
        else:
            ctx.set_meta(**{_rs.ATTEMPT_FREE_KEY: "infra-land"}, red_class=attempt_free)
            suffix = f"; todo td{todo_id} back to open (no attempt: {attempt_free})"
        try:
            _rs.unclaim_todo(ctx.store, todo_id, str(lane) if lane else None)
        except Exception:  # pragma: no cover — defensive; the job still fails
            log.warning(
                "land_slice: lease unclaim on td%d failed", todo_id, exc_info=True
            )
        if (standing := _rs._terminal_status(ctx.store, todo_id)) is not None:
            suffix = f"; todo td{todo_id} stays STATUS:{standing} (result discarded)"
    else:
        try:
            attempt = _rs.release_todo(ctx.store, todo_id, str(lane) if lane else None)
        except Exception:  # pragma: no cover — defensive; the job still fails
            log.warning(
                "land_slice: lease release on td%d failed", todo_id, exc_info=True
            )
        if attempt is not None:
            suffix = f"; todo td{todo_id} back to open, attempt:{attempt}"
        elif (standing := _rs._terminal_status(ctx.store, todo_id)) is not None:
            suffix = f"; todo td{todo_id} stays STATUS:{standing} (result discarded)"
        else:
            suffix = ""
        try:
            # The rebuild must clear the pre-land review again (gr570506).
            _rs.rearm_preland_review(ctx.store, todo_id)
        except Exception:  # pragma: no cover — defensive; the job still fails
            log.warning("land_slice: pre-land re-arm on td%d failed", todo_id)
    # The lander adds no work of its own, so nothing is saved: the hub
    # holds the commit that was to land (gr741695).
    _drop_land_folder(ctx, todo_id, folder=folder)
    ctx.record_failure(f"land_slice: {reason}{suffix}")


def _drop_land_folder(ctx: Any, todo_id: int, *, folder: str = FOLDER_PROBE) -> None:
    """Rule (iv), round 7: NO DELETION IN THE LAND PATH. A failed land's
    clone is never removed here — whatever the class, ship behind it or
    not; the host sweep (``run_slice``'s ``settle``) and the land-env-prune
    lane own removal, of marked, inactive folders only. This records that
    the folder was kept; ``folder`` (:data:`FOLDER_PROBE`,
    :data:`FOLDER_DROP`, :data:`FOLDER_KEEP`) only says whether to say so.
    Never raises: the land's verdict stands."""
    try:
        if folder == FOLDER_KEEP:
            return
        root = _rs.slice_root()
        job_id = int(getattr(ctx, "ref_id", 0) or 0)
        tree = _slice_ws.attempt_dir(root, todo_id, job_id, _slice_ws.ROLE_LAND)
        if job_id <= 0 or not tree.exists():
            return
        ctx.append_chunk(
            "job_event",
            f"land_slice: folder {tree.name} kept (a land deletes nothing; "
            "the host sweep settles it)",
        )
    except Exception:
        log.warning(
            "land_slice: td%d's land folder note failed", todo_id, exc_info=True
        )


def _pin_exempt(
    ctx: Any,
    todo_id: int,
    tree: Path,
    base_ref: str,
    paths: list[str],
    denied: list[str],
) -> tuple[list[str], str | None, bool]:
    """td659522 step 4, the one named exception to the deny gate (Reto,
    2026-11-15): a pin-bump node's own commit may carry the single
    ``autocatpath_min_version`` line of ``deploy/group_vars/all.yml``.
    Returns ``(denied, why, unreadable)``: ``denied`` without that one
    path when :func:`pin_bump.land_refusal` proves the branch is exactly
    that bump (the job event names it), else ``denied`` unchanged with
    the refusal. A todo carrying no pin record is not asked (``why`` is
    ``None``), and every other denied path stays denied.

    ``unreadable`` marks a check that could not run
    (:class:`pin_bump.LandUnreadable`, or it raised) when that path is
    the only one denied: no verdict on the branch, so the caller fails
    the attempt without the ``human_only_hit`` cap and the bump is built
    and checked again (the unreadable-diff rule, td645833)."""
    from precis.workers.job_types import pin_bump

    if pin_bump.GROUP_VARS_PATH not in denied:
        return denied, None, False
    only = denied == [pin_bump.GROUP_VARS_PATH]
    commit = ""
    try:
        ref = _rs._todo_ref(ctx.store, todo_id)
        record = (getattr(ref, "meta", None) or {}).get(pin_bump.RECORD_KEY)
        if not isinstance(record, dict):
            return denied, None, False
        if todocore_read.on_core("todo"):
            return (
                denied,
                "pin exemption: pin_bump's land contract is not on core yet",
                only,
            )
        commit = str(record.get("commit"))[:9]
        why = pin_bump.land_refusal(ctx.store, todo_id, tree, base_ref, paths)
    except pin_bump.LandUnreadable as exc:
        return denied, str(exc), only
    except Exception:
        log.warning("land_slice: pin exemption for td%d failed", todo_id, exc_info=True)
        return denied, "the check itself failed", only
    if why is not None:
        return denied, why, False
    rest = [p for p in denied if p != pin_bump.GROUP_VARS_PATH]
    if not rest:
        ctx.set_meta(pin_exempt=pin_bump.GROUP_VARS_PATH)
        ctx.append_chunk(
            "job_event",
            f"land_slice: `{pin_bump.GROUP_VARS_PATH}` admitted past the deny "
            f"gate: the branch is td{todo_id}'s pin bump (record commit {commit}) "
            f"and that file changes only its {pin_bump.GROUP_VARS_KEY} line",
        )
    return rest, None, False


def _launch_on_record(ctx: Any, tree: Path) -> bool:
    """Whether a ship was ever launched for this job in ``tree``: the job's
    ``meta.compute_handle`` (a launch, a parked deferral), a proven launch
    of the current submit attempt (:func:`run_slice._recover_launch`) —
    lander-owned records only. Rule (i), round 7: nothing in the tree is
    launch evidence (a branch can commit a ``scratch/land_slice.exit``).
    Doubt counts as a launch."""
    del tree  # never read for it (rule i)
    try:
        if (getattr(ctx, "meta", None) or {}).get("compute_handle"):
            return True
        return _rs._recover_launch(ctx) is not None
    except Exception:
        # round 7a-2 (c): unreadable launch evidence refuses the recovery
        # (the folder is then refused as unfinished, never reused)
        log.warning("land_slice: launch evidence unreadable", exc_info=True)
        return False


#: Rule (iv) as NARROWED (COORD, round 7a-2): the land path never deletes
#: by name pattern, by age or by enumerating siblings, and never deletes
#: anything it cannot prove it created. What THIS land creates is recorded
#: here, by exact path or id, BEFORE it is created — its attempt folder, its
#: compose project, the attempt ref it cut from, a PR worktree and branch it
#: made, its main-probe tree — and only what this journal names is removed
#: by its cleanup. ``<ops>/land-journal/td<todo>-j<job>.jsonl``, one JSON
#: object per line, append-only.
LAND_JOURNAL_DIR = "land-journal"


def _journal_path(todo_id: int, job_id: int) -> Path | None:
    """This land job's journal file, ``None`` without positive ids."""
    if todo_id <= 0 or job_id <= 0:
        return None
    return _rs.ops_root() / LAND_JOURNAL_DIR / f"td{todo_id}-j{job_id}.jsonl"


def _journal_of(ctx: Any) -> Path | None:
    params = (getattr(ctx, "meta", None) or {}).get("params") or {}
    try:
        return _journal_path(
            int(params.get("todo_id") or 0), int(getattr(ctx, "ref_id", 0) or 0)
        )
    except (TypeError, ValueError):
        return None


def _journal_add(journal: Path | None, kind: str, ident: str, **extra: str) -> bool:
    """Record that this land creates ``kind`` ``ident`` (before creating
    it). ``False`` when it could not be recorded — the caller then must not
    count on removing it later."""
    if journal is None or not ident:
        return False
    try:
        journal.parent.mkdir(parents=True, exist_ok=True)
        if journal.is_symlink():
            return False
        with journal.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": kind, "id": ident, **extra}) + "\n")
        return True
    except OSError:
        log.warning("land_slice: journal %s not written", journal, exc_info=True)
        return False


def _journal_entries(journal: Path | None, kind: str) -> list[dict[str, str]]:
    """Every ``kind`` entry of a lander-owned journal (round 7a-2 c: a path
    outside ops, or through a symlink, reads as empty)."""
    if journal is None or not _lander_owned(str(journal)) or not journal.is_file():
        return []
    out: list[dict[str, str]] = []
    try:
        lines = journal.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("kind") == kind:
            out.append({str(k): str(v) for k, v in entry.items()})
    return out


def _journal_has(journal: Path | None, kind: str, ident: str) -> bool:
    """This land's journal recorded creating ``kind`` ``ident`` exactly."""
    return bool(ident) and any(
        e.get("id") == ident for e in _journal_entries(journal, kind)
    )


def _lander_owned(name: str) -> bool:
    """Round 7a-2 (c): ``name`` is a path in the lander's own ops dir — an
    absolute path whose every component exists as itself (no symlink on
    the way: its resolved form is its literal form) under the resolved
    ``ops_root``. A missing final file is fine (an exit file not yet
    written); a missing or symlinked directory is not."""
    if not name:
        return False
    path = Path(name)
    if not path.is_absolute() or ".." in path.parts:
        return False
    try:
        ops = _rs.ops_root()
        for base in (ops, ops.resolve()):
            if path.is_relative_to(base) and path != base:
                rel = path.relative_to(base)
                break
        else:
            return False
        cur = base
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        return True
    except (OSError, RuntimeError, PermissionError, ValueError):
        return False


def _foreign_evidence(handle: dict[str, Any]) -> str:
    """The first log or exit path a saved handle (or its verify phase or
    deselect result) names that is NOT lander-owned (:func:`_lander_owned`),
    else ``""``. An empty name (a parked deferral that launched nothing)
    is no evidence and passes."""
    holders: list[dict[str, Any]] = [handle]
    for key in ("verify", "deselect_result"):
        if isinstance(handle.get(key), dict):
            holders.append(handle[key])
    for holder in holders:
        for key in ("log", "exit_file"):
            name = str(holder.get(key) or "")
            if name and not _lander_owned(name):
                return name
    return ""


def _drop_exit_file(handle: dict[str, Any]) -> None:
    """Remove a handle's stale exit file before a relaunch — only a regular
    file in the lander's own run dirs (rule i: lander state lives under
    ``ops_root``; nothing in a tree, and never a path a handle merely
    names, is removed)."""
    name = str(handle.get("exit_file") or "")
    if not name:
        return
    path = Path(name)
    try:
        ops = _rs.ops_root().resolve()
        if (
            path.is_file()
            and not path.is_symlink()
            and path.resolve().is_relative_to(ops)
        ):
            path.unlink()
    except (OSError, PermissionError):
        log.warning("land_slice: stale exit file %s not removed", name)


def _fail_workspace(ctx: Any, todo_id: int, lane: Any, why: str) -> None:
    """A land that could not get its folder (:class:`_slice_ws.WorkspaceError`,
    an unreadable checkout root) fails attempt-free under ``infra-land`` with
    the reason on the handoff: no attempt is burned and nothing was landed;
    the tick re-mints the land, or asks once its cap is spent."""
    _fail(
        ctx,
        todo_id,
        lane,
        why,
        handoff=(
            f"land DEFERRED (not red): the lander could not cut its folder: {why} "
            "Nothing was landed; the tick re-mints the land attempt-free."
        ),
        attempt_free="infra-land",
        folder=FOLDER_DROP,
    )


def _pending_land_head(store: Any, todo_id: int) -> str:
    """The task's ``meta.pending_land.head``, ``""`` when it holds none."""
    try:
        ref = _rs._todo_ref(store, todo_id)
    except Exception:
        return ""
    pending = ((getattr(ref, "meta", None) or {}).get(PENDING_LAND_KEY)) or {}
    head = pending.get("head") if isinstance(pending, dict) else None
    return head.strip() if isinstance(head, str) else ""


def _ref_holds(hub: Path, tip: str, head: str) -> bool | None:
    """Whether the commit ``head`` is ``tip`` or an ancestor of it in the
    hub: ``True``/``False``, ``None`` when git cannot say."""
    if head == tip:
        return True
    anc = _git(["merge-base", "--is-ancestor", head, tip], hub).returncode
    return True if anc == 0 else (False if anc == 1 else None)


def _import_local_slice_branch(
    root: Path, hub: Path, todo_id: int, head: str
) -> str | None:
    """A land minted by the engine before gr741695 may still have its
    branch in the host checkout (the builder's worktree shared its git
    dir): when ``refs/heads/slice/<todo>`` exists there and holds ``head``
    (tip or ancestor; any tip when no head is known), bring it into the hub
    as ``refs/factory/build/<todo>/0`` with a fetch from the checkout's
    path — local, no hook, no credential — and return its tip. ``None``
    when there is no such branch, it does not hold ``head`` or the fetch
    failed."""
    branch = _rs.slice_branch(todo_id)
    shown = _git(
        ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"], root
    )
    tip = (shown.stdout or "").strip()
    if shown.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", tip):
        return None
    if head:
        found = _git(["rev-parse", "--verify", "--quiet", f"{head}^{{commit}}"], root)
        full = (found.stdout or "").strip()
        if found.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", full):
            return None
        if full != tip and (
            _git(["merge-base", "--is-ancestor", full, tip], root).returncode != 0
        ):
            return None
    ref = _slice_ws.build_ref(todo_id, 0)
    got = _git(
        [
            "fetch",
            "--quiet",
            "--no-tags",
            "--",
            str(root),
            f"+refs/heads/{branch}:{ref}",
        ],
        hub,
    )
    if got.returncode != 0 or _slice_ws.hub_tip(hub, ref) != tip:
        return None
    return tip


def _land_start(
    ctx: Any, params: dict[str, Any], todo_id: int, hub: Path, url: str, root: Path
) -> tuple[_slice_ws.Start, str]:
    """``(start, head)``: where the cut starts (:class:`_slice_ws.Start`, the
    hub ref and the tip it holds) and the commit to land, both checked
    against the hub.

    ``params.ref`` names the attempt's ref. A land minted before gr741695
    has none, and its work is found in this order: the hub's own
    ``refs/factory/build/<todo>/0`` from an earlier import when it holds
    ``head`` (one that does not is deleted and the import runs again — it
    would fail every later land otherwise); the host checkout's local
    ``slice/<todo>`` (:func:`_import_local_slice_branch`); then what GitHub
    holds under ``refs/factory/slice/<todo>`` (:func:`_slice_ws.import_legacy`).
    The commit to land is ``params.head``, else the task's
    ``meta.pending_land.head`` — a FULL reviewed sha (round 7a-2): a
    missing or abbreviated one refuses, never the ref's tip. It must be the ref's
    tip or an ancestor of it: the ref may hold a ``wip:`` snapshot the
    worker made on top of the builder's last real commit, and the land
    takes the commit below it. The cut starts at the ref's tip, whatever
    ``head`` is (:func:`_slice_ws.cut` refuses a start commit its ref does
    not hold); the caller then puts the clone's branch on ``head``. A ref
    that no longer holds the commit, or a commit the hub does not have, is
    a :class:`_slice_ws.WorkspaceError` — nothing is cut and nothing
    lands."""
    ref = str(params.get("ref") or "").strip()
    head = str(params.get("head") or "").strip() or _pending_land_head(
        ctx.store, todo_id
    )
    # rule (iii), round 7a-2 (a): a factory cut needs the reviewed commit's
    # FULL sha — never the ref's moving tip, never an abbreviation git
    # would expand to whatever the hub holds
    head = head.lower()
    if not _SHA.fullmatch(head):
        raise _slice_ws.WorkspaceError(
            f"the land of td{todo_id} names no full reviewed sha "
            f"({head or 'none'}): a land is admitted at one exact commit; "
            "next: re-mint the land with the reviewed head"
        )
    if not ref:
        legacy = _slice_ws.build_ref(todo_id, 0)
        have = _slice_ws.hub_tip(hub, legacy)
        if have is not None and head:
            shown = _git(
                ["rev-parse", "--verify", "--quiet", f"{head}^{{commit}}"], hub
            )
            full = (shown.stdout or "").strip()
            if shown.returncode != 0 or _ref_holds(hub, have, full) is not True:
                # an import of an earlier, different state of the branch
                _git(["update-ref", "-d", legacy], hub)
                have = None
        if have is None:
            have = _import_local_slice_branch(root, hub, todo_id, head)
        if have is None:
            have = _slice_ws.import_legacy(hub, url, todo_id)
        if have is None:
            raise _slice_ws.WorkspaceError(
                f"the land of td{todo_id} names no hub ref, and neither the host "
                f"checkout's {_rs.slice_branch(todo_id)} (holding the commit to "
                f"land) nor GitHub's {_slice_ws.legacy_ref(todo_id)} has the work; "
                "next: rebuild the slice"
            )
        ref = legacy
    tip = _slice_ws.hub_tip(hub, ref)
    if tip is None:
        raise _slice_ws.WorkspaceError(
            f"this host's hub holds no {ref}; next: land on the host that built "
            f"td{todo_id}, or rebuild the slice"
        )
    start = _slice_ws.Start(sha=tip, ref=ref)
    # (round 7a-2: a missing head was refused above — never the ref's tip)
    shown = _git(["rev-parse", "--verify", "--quiet", f"{head}^{{commit}}"], hub)
    sha = (shown.stdout or "").strip().lower()
    if shown.returncode != 0 or sha != head:
        raise _slice_ws.WorkspaceError(
            f"{ref} no longer holds {head[:12]} (the hub does not have it); "
            f"next: rebuild the slice"
        )
    held = _ref_holds(hub, tip, sha)
    if held is False:
        raise _slice_ws.WorkspaceError(
            f"{ref} no longer holds {head[:12]} (it is at {tip[:12]}); "
            "next: rebuild the slice"
        )
    if held is None:
        raise _slice_ws.WorkspaceError(
            f"git could not say whether {ref} holds {head[:12]}; next: retry the land"
        )
    return start, sha


def _cut_land_folder(
    ctx: Any,
    params: dict[str, Any],
    todo_id: int,
    tree: Path,
    onto: str | None,
    branch: str,
) -> None:
    """Cut ``tree``, this land job's own clone (gr741695): the hub synced
    to GitHub's tip of the land target, the commit to land
    (:func:`_land_start`) checked out on ``branch``, the ``.venv`` seeded
    from the host checkout. Then the clone's ``origin`` is made GitHub's
    url — the cut points it at the hub, but ``scripts/ship``, the mirror's
    url rewrite (:func:`~precis.workers.factory_git_mirror.mirror_ship_env`)
    and the lander's own fetches all expect the real origin there; the
    base's tracking ref (``origin/main``, or the release branch) the cut
    fetched stays, so every read the lander makes before ship's own fetch
    finds it. Raises :class:`_slice_ws.WorkspaceError`; the caller
    (:func:`_fail_workspace`) drops a folder a later step left behind."""
    root = _rs.slice_root()
    url = _github_url(root)
    if url is None:
        raise _slice_ws.WorkspaceError(
            "the factory checkout names no trusted origin url; next: set "
            "remote.origin.url of the host checkout to its github.com https url"
        )
    base = onto or "main"
    hub = _slice_ws.ensure_hub(root)
    _slice_ws.sync_hub(root, url=url, base=base)
    start, head = _land_start(ctx, params, todo_id, hub, url, root)
    # rule (iv) narrowed: what this land creates is journaled BEFORE it is
    # created, by exact path / id — the only things its cleanup removes
    journal = _journal_of(ctx)
    _journal_add(journal, "folder", str(tree))
    _journal_add(journal, "compose", _slice_stacks.project_for_tree(tree))
    _journal_add(journal, "ref", start.ref or "", sha=start.sha, hub=str(hub))
    notes: list[str] = []
    _slice_ws.cut(
        hub,
        tree,
        base=base,
        branch=branch,
        start=start,
        # round 5: no .venv in the tree; the land's environment is built
        # outside it (_bind_land_env) after the refusals
        seed_from=None,
        notes=notes,
    )
    if _git(["rev-parse", "HEAD"], tree).stdout.strip() != head:
        # The ref holds a snapshot above the commit to land and the cut
        # checked the ref's tip out: the land takes the commit below it.
        back = _git(["checkout", "-q", "-B", branch, head], tree)
        if back.returncode != 0:
            raise _slice_ws.WorkspaceError(
                f"git could not check out {head[:12]} in {tree.name}: "
                f"{(back.stderr or back.stdout).strip()[:160]}; next: retry the land"
            )
    seturl = _git(["remote", "set-url", "origin", url], tree)
    if seturl.returncode != 0:
        raise _slice_ws.WorkspaceError(
            f"git could not set origin in {tree.name}: "
            f"{(seturl.stderr or seturl.stdout).strip()[:160]}; next: retry the land"
        )
    tracking = f"refs/remotes/origin/{base}"
    if _git(["rev-parse", "--verify", "--quiet", tracking], tree).returncode:
        raise _slice_ws.WorkspaceError(
            f"origin/{base} is missing in {tree.name} (the hub holds no {base}); "
            "next: retry the land once the hub has synced"
        )
    # What the cut resolved, for the conflict stamp: a legacy land has no
    # ``params.ref``, and ship's squash moves the clone's branch off ``head``.
    _record_admission(ctx, head, start.ref or "")
    ctx.append_chunk(
        "job_event",
        f"land_slice: cut {tree.name} at {head[:12]} from {start.ref}"
        + (f" ({'; '.join(notes)})" if notes else ""),
    )


def _land_host_lack() -> str | None:
    """Check the gate tools and the worker identity before cutting a land."""
    lack = _capability_probe.gate_host_lack(land=True)
    if lack is not None or _capability_probe.gate_preflight_off():
        return lack
    env = land_env()
    # The land's clone has its own local config. Confirm the identity that
    # will survive the clone, including an explicit identity in the unit
    # env: ask git from a non-repo cwd, so only env, global and system
    # config can answer.
    for var in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        try:
            git = subprocess.run(
                ["git", "-c", "user.useConfigOnly=true", "var", var],
                cwd="/",
                env=env,
                capture_output=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return f"usable Git identity ({var})"
        if git.returncode != 0:
            return f"configured Git identity ({var})"
    return None


def _land_tree_lack(ctx: Any, host: str, tree: Path) -> str | None:
    """What the land's own tree still lacks for ship's host-side steps —
    the web and paper extras its ``uv run pytest --collect-only`` (the
    checked selector) and ``uv run`` tools import — probed on the tree's
    own ``.venv``, the environment ship actually runs in, never the host
    checkout's (gr702380 review: probing ``slice_root()/.venv`` refused
    every land a provision pass had never reached — an unmanaged
    ``deploy`` builder's checkout has no such pass). ``None`` when the
    tree has them, or when the whole gate preflight is off."""
    if _capability_probe.gate_preflight_off():
        return None
    env_dir = _bound_env_for(tree)
    if env_dir is None or not (env_dir / LAND_ENV_READY).is_file():
        return "a provisioned land environment (its sync did not finish)"
    try:
        with admission.hold(
            ctx.store,
            host,
            admission.Footprint(mem_mb=128, wall_s=15),
            admission.job_holder(ctx.ref_id),
        ):
            extras = run_gate_as(
                "run",
                [
                    str(env_dir / "bin" / "python"),
                    "-I",
                    # gr8888659 (review blocker 1): -S skips site.py, so no
                    # .pth file, sitecustomize or usercustomize from the
                    # tree runs; the venv's site-packages go on the path by
                    # hand (they hold the host lockfile's wheels only).
                    "-S",
                    "-c",
                    "import glob, sys; "
                    "sys.path[:0] = glob.glob(sys.prefix + '/lib/python*/site-packages'); "
                    "import fastapi, marker, openai, anthropic",
                ],
                cwd=tree,
                env=land_env(),
                capture_output=True,
                check=False,
                timeout=15,
            )
    except (OSError, subprocess.TimeoutExpired):
        return "usable land-tree venv with the web and paper extras"
    if extras.returncode != 0:
        return "land tree venv imports for the web and paper extras"
    return None


def pin_bump_admitted(paths: list[str], denied: list[str]) -> bool:
    """True when the deny gate's pin-bump exemption admitted this branch:
    the diff names the group_vars file and it is no longer denied (only
    :func:`_pin_exempt`'s content check removes it)."""
    from precis.workers.job_types import pin_bump

    return pin_bump.GROUP_VARS_PATH in paths and pin_bump.GROUP_VARS_PATH not in denied


def _refuse_harness(
    ctx: Any, todo_id: int, lane: Any, hits: list[str], *, folder: str = FOLDER_PROBE
) -> None:
    """Fail the land for a diff that changes the landing harness
    (:func:`boundary_hits`, gr8888659). Stamped like a deny hit — no
    rebuild can make a harness change landable by the factory, so the
    tick's ruling ask opens on the frozen branch."""
    ctx.set_meta(**{_rs.HUMAN_ONLY_KEY: hits[:50]})
    _fail(
        ctx,
        todo_id,
        lane,
        "branch touches the landing harness: " + ", ".join(hits[:50]),
        handoff=(
            "land REFUSED: the branch changes the landing harness ("
            + ", ".join(f"`{p}`" for p in hits[:50])
            + "). A factory land runs main's scripts/, docker/dev/ and compose "
            "files, never the branch's, and refuses such a diff before any of "
            "its code runs (gr8888659). A harness change lands by hand: "
            "`scripts/ship --remote` for ship's harness list, otherwise a "
            "reviewed session land; a coordinator ruling decides."
        ),
        folder=folder,
    )


#: The harness files a pin-bump node's own commit changes (td659522):
#: :func:`precis.workers.job_types.pin_bump.land_refusal` proves the
#: change line by line, so a verified pin bump lands them — the one
#: content-checked exception to the harness rule, as for its deny hit.
PIN_HARNESS_FILES: frozenset[str] = frozenset({"pyproject.toml", "uv.lock"})

#: Harness paths admitted per land tree in this worker (a verified pin
#: bump's :data:`PIN_HARNESS_FILES`): :func:`_pin_harness` leaves them as
#: the branch has them. Set by :func:`submit` and :func:`_harness_gate`
#: before any pin, so a relaunch in a fresh worker re-proves it.
_HARNESS_ADMITTED: dict[str, frozenset[str]] = {}

#: The (tree, head, base) triples whose pin-bump admission was proved in
#: this worker (review blocker 7c): a moved head or base proves it again.
_HARNESS_PROVED: set[tuple[str, str, str]] = set()

#: Where every land child's Python environment lives (gr8888659, rounds 5
#: and 6, coordinator addenda 5 and 6): under the worker's own ops dir,
#: never inside a tree, one directory per ADMITTED commit —
#: ``<ops>/land-envs/<sha>``, or ``<sha>.<n>`` after a failed sync — bound
#: once per land (:func:`_bind_land_env`) and passed to every child by
#: :func:`run_gate_as` as ``UV_PROJECT_ENVIRONMENT``. ``sync_build_env``
#: builds it from the HOST lockfile; nothing here ever deletes one.
LAND_ENVS_DIR = "land-envs"

#: Written into a land environment only after its sync succeeded, holding
#: the admitted sha. A directory without it (a failed or interrupted sync)
#: is never used again.
LAND_ENV_READY = ".precis-land-ready"

_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

#: The land environment bound to each tree in this worker (tree path ->
#: environment), set by :func:`_bind_land_env` / :func:`_reserve_land_env`.
_LAND_ENVS: dict[str, Path] = {}

#: Rule (i), round 7: where lander state USED to live inside a tree — the
#: launch and verify logs and exit files, the drift helper, the
#: land-notify journal, the mirror tips. The lander never reads or writes
#: them now; a TRACKED file at any of them (``git add -f`` passes
#: ``.gitignore``) refuses the land (:func:`_unclean_paths`).
LEGACY_LANDER_PATHS = re.compile(
    r"scratch/("
    r"\.?land_slice\.(log|exit)([./].*)?"
    r"|land_verify_[^/]*"
    r"|lib/last_gated_main_sha\.py"
    r"|last-gated-main-sha"
    r"|land-notify-pending(/.*)?"
    r"|factory-mirror-tips\.json"
    r")",
    re.IGNORECASE,
)


def land_envs_root() -> Path:
    """The directory every land environment lives under (absolute)."""
    return (_rs.ops_root() / LAND_ENVS_DIR).absolute()


def _ready(env: Path, sha: str) -> bool:
    """``env`` finished its sync for ``sha`` (its marker says so)."""
    try:
        return (env / LAND_ENV_READY).read_text(encoding="utf-8").strip() == sha
    except OSError:
        return False


def _env_slot(sha: str) -> tuple[Path | None, Path | None]:
    """``(ready, fresh)`` for ``sha``: a finished environment to reuse, and
    the first directory name never used (a marker-less directory — a failed
    sync — is skipped, never reused, never deleted)."""
    root = land_envs_root()
    for k in range(100):
        cand = root / (sha if k == 0 else f"{sha}.{k}")
        if _ready(cand, sha):
            return cand, None
        if not os.path.lexists(cand):
            return None, cand
    return None, None


#: Rule (i) applied to the lander's memory (round 7a-2 f): every tree ->
#: environment / harness binding is ALSO lander-owned state on disk,
#: ``<ops>/land-bindings/<sha256 of the tree path>.json``, so a worker that
#: restarts still knows its land's environment and main-harness checkout
#: (and never falls back to the candidate's own ``scripts/test``).
LAND_BINDINGS_DIR = "land-bindings"


def _binding_file(tree: Path) -> Path:
    import hashlib

    key = hashlib.sha256(str(tree).encode("utf-8")).hexdigest()
    return _rs.ops_root() / LAND_BINDINGS_DIR / f"{key}.json"


def _bind(kind: str, tree: Path, target: Path | None) -> None:
    """Bind (or, with ``None``, unbind) ``tree``'s ``kind`` (``env`` or
    ``harness``): in memory and in its on-disk binding file."""
    table = _LAND_ENVS if kind == "env" else _LAND_HARNESS
    if target is None:
        table.pop(str(tree), None)
    else:
        table[str(tree)] = target
    try:
        path = _binding_file(tree)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = (
                json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            )
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.update(tree=str(tree), **{kind: str(target) if target else None})
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.warning("land_slice: binding of %s not saved", tree, exc_info=True)


def _bound(kind: str, where: Path) -> Path | None:
    """The ``kind`` bound to ``where`` or the nearest tree above it: this
    worker's memory first, then the on-disk binding a previous worker
    wrote — trusted only when it names a lander-owned target that is
    complete (an environment under the land-envs root with its ready
    marker, or a ``probe-*`` one; a harness under ``land-harness`` whose
    ready marker names its own commit)."""
    table = _LAND_ENVS if kind == "env" else _LAND_HARNESS
    for d in (where, *where.parents):
        mem = table.get(str(d))
        if mem is not None:
            return mem
    for d in (where, *where.parents):
        try:
            path = _binding_file(d)
            if path.is_symlink() or not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("tree") != str(d):
            continue
        name = data.get(kind)
        if not name:
            return None
        target = Path(str(name))
        if _trusted_binding(kind, target):
            table[str(d)] = target
            return target
        return None
    return None


def _trusted_binding(kind: str, target: Path) -> bool:
    """An on-disk binding's target is the lander's own and complete."""
    if not _lander_owned(str(target)) or target.is_symlink():
        return False
    if kind == "env":
        root = land_envs_root()
        if target.parent not in (root, root.resolve()):
            return False
        return target.name.startswith("probe-") or _ready(
            target, target.name.split(".", 1)[0]
        )
    root = _rs.ops_root() / LAND_HARNESS_DIR
    if target.parent not in (root, root.resolve()):
        return False
    try:
        mark = (target / LAND_HARNESS_READY).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return mark == target.name.split(".", 1)[0]


def _bound_env_for(where: Path) -> Path | None:
    """The environment bound to ``where`` or the nearest tree above it."""
    return _bound("env", where)


def _bind_land_env(
    ctx: Any,
    tree: Path,
    todo_id: int,
    lane: Any,
    admitted: str | None,
    *,
    announce: bool = False,
) -> Path | None:
    """Bind ``tree``'s land environment to the ADMITTED commit, once
    (round 6): rule (iii) — HEAD must be a readable full sha EXACTLY equal
    to ``admitted`` (the commit the land was cut at / the PR head); a
    missing admission or an abbreviation refuses the land. A finished
    environment for that sha is reused; otherwise a never-used directory
    is built by ``sync_build_env`` from the host lockfile, and the ready
    marker written only after it succeeded. A failed sync is neither
    bound nor returned (round 7): the land fails. ``None`` has failed the
    land."""
    head = _head_of(tree).lower()
    want = (admitted or "").strip().lower()
    if not _SHA.fullmatch(head) or not _SHA.fullmatch(want) or head != want:
        why = (
            f"HEAD of {tree.name} is {head[:12] or 'unreadable'}, not the "
            f"admitted commit {want[:12] or '?'}"
        )
        _fail(
            ctx,
            todo_id,
            lane,
            why,
            handoff=f"land REFUSED: {why} (gr8888659): nothing ran.",
            folder=FOLDER_KEEP,
        )
        return None
    bound = _LAND_ENVS.get(str(tree))
    if bound is None or not _ready(bound, head):
        bound, fresh = _env_slot(head)
    else:
        fresh = None
    if bound is not None:
        _bind("env", tree, bound)
        if announce:
            ctx.append_chunk(
                "job_event",
                f"land_slice: td{todo_id} the land environment for "
                f"{head[:12]} is ready (reused)",
            )
        return bound
    if fresh is None:
        why = f"no unused land environment directory left for {head[:12]}"
        _fail_workspace(ctx, todo_id, lane, why)
        return None
    try:
        note = _slice_ws.sync_build_env(
            _rs.slice_root(),
            tree,
            venv=fresh,
            # rule (ii): the land's fixed env (UV_NO_CONFIG=1, no worker
            # HOME, XDG_CONFIG_HOME or SSH agent), the lander's UV_PYTHON
            env={**land_env(), "UV_PYTHON": ship_python()},
        )
    except RuntimeError as exc:
        _fail_workspace(ctx, todo_id, lane, str(exc))
        return None
    ctx.append_chunk("job_event", f"land_slice: td{todo_id} {note}")
    if not note.startswith("synced"):
        # never bound, never returned: no child may start under it, and a
        # later bind takes the next never-used directory
        _bind("env", tree, None)
        _fail_workspace(
            ctx, todo_id, lane, f"the land environment did not sync: {note}"
        )
        return None
    fresh.mkdir(parents=True, exist_ok=True)
    (fresh / LAND_ENV_READY).write_text(head + "\n", encoding="utf-8")
    _bind("env", tree, fresh)
    return fresh


def _record_admission(ctx: Any, head: str, ref: str) -> None:
    """Record the commit this land is admitted at (:data:`LAND_START_KEY`)
    — on the job, and in this invocation's own view of the meta: the
    context's ``meta`` is the claim-time copy, which ``set_meta`` does not
    refresh, and the same submit binds to the admission right after."""
    value = {"head": head, "ref": ref}
    ctx.set_meta(**{LAND_START_KEY: value})
    meta = getattr(ctx, "meta", None)
    if isinstance(meta, dict):
        meta[LAND_START_KEY] = value


def _admitted_head(ctx: Any, pr: dict[str, Any] | None = None) -> str | None:
    """The commit this land was admitted at: :data:`LAND_START_KEY`'s
    ``head`` (the cut's, or a PR land's head recorded at submit), else a PR
    land's classified head; ``None`` when neither is on record — and every
    check then refuses (rule iii)."""
    start = (getattr(ctx, "meta", None) or {}).get(LAND_START_KEY)
    if isinstance(start, dict) and start.get("head"):
        return str(start["head"])
    if pr and pr.get("head_sha"):
        return str(pr["head_sha"])
    return None


def _reserve_land_env(tree: Path) -> Path | None:
    """For a tree no land bound (a verify probe's run tree): bind a
    never-used, unprovisioned directory of its own (``probe-<random>``) —
    its children run in containers, and uv must never fall back to a
    ``.venv`` in the tree; no other land ever picks that directory."""
    import uuid

    bound = _bound_env_for(tree)
    if bound is not None:
        return bound
    env = land_envs_root() / f"probe-{uuid.uuid4().hex}"
    _bind("env", tree, env)
    return env


def _unclean_paths(tree: Path) -> list[str] | None:
    """Every path ``git status --porcelain --ignored`` names in the tree —
    modified, staged, untracked or ignored, whatever its name, with no
    exemption (round 7: the lander keeps nothing in a tree) — plus every
    TRACKED file at a :data:`LEGACY_LANDER_PATHS` path. A land runs only
    in a PRISTINE tree (round 6): anything else is in no commit, so no
    review covered it. ``None`` when git cannot say (fail closed)."""
    st = _git(
        [
            "status",
            "--porcelain=v1",
            "-z",
            "--ignored=matching",
            "--untracked-files=all",
            "--no-renames",
        ],
        tree,
    )
    if st.returncode != 0:
        return None
    names = {e[3:] for e in st.stdout.split("\0") if len(e) > 3}
    tracked = _git(["ls-files", "-z", "--", ":(icase)scratch"], tree)
    if tracked.returncode != 0:
        return None
    names |= {
        f"{n} (tracked lander-state path)"
        for n in tracked.stdout.split("\0")
        if n and LEGACY_LANDER_PATHS.fullmatch(n)
    }
    return sorted(names)


def _unclean_refusal(ctx: Any, tree: Path, todo_id: int, lane: Any) -> bool:
    """Refuse the land unless the tree is pristine (:func:`_unclean_paths`).
    Nothing is removed — the tree is left as it was. ``True`` has failed
    the land."""
    dirt = _unclean_paths(tree)
    if dirt == []:
        return False
    named = ", ".join(f"`{n}`" for n in (dirt or [])[:20])
    _fail(
        ctx,
        todo_id,
        lane,
        (
            f"{tree.name} is not pristine: {named}"
            if dirt
            else f"git could not read {tree.name}'s status"
        ),
        handoff=(
            "land REFUSED: "
            + (
                f"the land tree is not pristine ({named})"
                if dirt
                else "git could not read the land tree's status"
            )
            + ". A land runs only in a tree the lander created at the admitted "
            "commit, where `git status --porcelain --ignored` prints nothing "
            "(gr8888659). Nothing was removed and nothing ran."
        ),
        folder=FOLDER_KEEP,
    )
    return True


def _head_of(tree: Path) -> str:
    cp = _git(["rev-parse", "HEAD"], tree)
    return cp.stdout.strip() if cp.returncode == 0 else ""


def _pin_harness_admits(
    ctx: Any, todo_id: int, tree: Path, base: str, paths: list[str], hits: list[str]
) -> bool:
    """True when every harness hit is a pin file and the branch is this
    node's verified pin bump (``pin_bump.land_refusal`` answers ``None``)."""
    if not hits or not set(hits) <= PIN_HARNESS_FILES:
        return False
    if todocore_read.on_core("todo"):
        # pin_bump's land contract is not on core yet (as :func:`_pin_exempt`)
        return False
    if not _carries_pin(ctx.store, todo_id):
        return False
    from precis.workers.job_types import pin_bump

    try:
        return (
            pin_bump.land_refusal(ctx.store, todo_id, tree, base, list(paths)) is None
        )
    except Exception:
        # fail closed: an unverifiable pin bump is a harness diff
        log.warning(
            "land_slice: pin-bump proof for td%d failed", todo_id, exc_info=True
        )
        return False


def _pin_harness(tree: Path, ref: str) -> str | None:
    """Make every landing-harness path in the tree exactly ``ref``'s
    committed bytes before a step runs it (gr8888659, FACTORY's pretest
    reset): fail when any untracked or ignored file matches the list (a
    planted ``conftest.py``, a ``.venv``: never removed — the callers
    refuse the land first, :func:`_unclean_refusal`), check out every
    harness path ``ref`` tracks from ``ref`` (the directories without
    overlay), then prove the working tree equals ``ref`` on those paths.
    ``None`` when pinned, else what failed (the caller fails closed).

    ``ref`` is the land base for the integrated test tree (HEAD merged with
    the base, so its harness IS the base's) and HEAD before ship starts:
    the branch did not change the harness (:func:`boundary_hits` refused
    it), so HEAD's copy is main's at the branch's fork point and ship's own
    forward-merge moves it to the base. The lander's :func:`_git` runs
    hooks off and blind to system/global config, so nothing in the tree
    takes part in the pin."""
    pats = boundary_patterns()

    def failed(cp: subprocess.CompletedProcess[str], what: str) -> str:
        detail = mask_secrets(cp.stderr or cp.stdout or "") or ""
        return f"could not {what} ({detail.strip()[-200:] or 'git failed'})"

    # Rounds 5-6: nothing is ever cleaned here; a tree that is not pristine
    # fails the pin, and the callers refuse the land before this
    # (_unclean_refusal).
    dirt = _unclean_paths(tree)
    if dirt is None:
        return "could not read the tree's status"
    if dirt:
        return "the tree is not pristine: " + ", ".join(dirt[:10])
    listed = _git(["ls-tree", "-r", "-z", "--name-only", ref], tree)
    if listed.returncode != 0:
        return failed(listed, f"list {ref[:12]}'s files")
    admitted = _HARNESS_ADMITTED.get(str(tree), frozenset())
    tracked = [
        n
        for n in listed.stdout.split("\0")
        if n and n not in admitted and any(r.search(n) for r in pats)
    ]
    dirs = sorted({d for d in HARNESS_DIRS for n in tracked if n.startswith(d + "/")})
    files = [n for n in tracked if not any(n.startswith(d + "/") for d in dirs)]
    paths = [*dirs, *files]
    if not paths:
        return None
    cp = _git(["checkout", "--no-overlay", "-q", ref, "--", *paths], tree)
    if cp.returncode != 0:
        return failed(cp, "restore the committed harness")
    # The checkout rewrote files, so the index's stat data is stale: refresh
    # it (exit 1 only says "needed refresh") before the content compare.
    _git(["update-index", "-q", "--refresh"], tree)
    same = _git(["diff-index", "--quiet", ref, "--", *paths], tree)
    if same.returncode != 0:
        return f"the tree's harness does not match {ref[:12]}"
    return None


def _harness_gate(
    ctx: Any, tree: Path, base: str, ref: str, todo_id: int, lane: Any
) -> bool:
    """The harness rule before a step runs the tree's harness: refuse a
    diff from ``base`` that touches it (:func:`boundary_hits`), else pin
    the tree's copy to ``ref`` (:func:`_pin_harness`). ``False`` has failed
    the land."""
    paths = _rs.changed_paths(tree, base, git=_git)
    if paths is None:
        _fail(
            ctx,
            todo_id,
            lane,
            f"changed-path enumeration failed in {tree} (git failed); failing closed",
            handoff=(
                "land FAILED: git could not enumerate the branch's changed "
                "paths, so the harness rule cannot run — the land refuses to "
                "run the tree's harness blind."
            ),
            folder=FOLDER_DROP,
        )
        return False
    hits = boundary_hits(paths)
    # A pin bump this worker already proved (submit, or an earlier gate of
    # this launch) is not asked again; a fresh worker re-proves it.
    proved = bool(hits) and (str(tree), _head_of(tree), base) in _HARNESS_PROVED
    if (
        hits
        and not proved
        and not _pin_harness_admits(ctx, todo_id, tree, base, paths, hits)
    ):
        _refuse_harness(ctx, todo_id, lane, hits, folder=FOLDER_DROP)
        return False
    _HARNESS_ADMITTED[str(tree)] = frozenset(hits)
    if hits:
        _HARNESS_PROVED.add((str(tree), _head_of(tree), base))
    if _unclean_refusal(ctx, tree, todo_id, lane):
        return False
    why = _pin_harness(tree, ref)
    if why is not None:
        _fail(
            ctx,
            todo_id,
            lane,
            f"main's harness could not be pinned in {tree.name}: {why}",
            handoff=(
                f"land DEFERRED (not red): the lander could not pin main's "
                f"harness in its clone ({why}). Nothing ran; the tick re-mints "
                "the land."
            ),
            attempt_free="harness-pin",
            folder=FOLDER_DROP,
        )
        return False
    return True


def _untracked(tree: Path) -> frozenset[str] | None:
    """The tree's untracked, non-ignored files outside ``scratch/`` (the
    lander's own: the land log, the drift helper copy — a branch's
    .gitignore must not decide whether they read as drift); ``None`` when
    git cannot list them."""
    cp = _git(
        ["ls-files", "-z", "--others", "--exclude-standard", "--", ".", ":!scratch"],
        tree,
    )
    if cp.returncode != 0:
        return None
    return frozenset(n for n in cp.stdout.split("\0") if n)


def _tree_drift(
    tree: Path, head: str, before: frozenset[str] | None = None
) -> str | None:
    """What changed in ``tree`` since the test step began at ``head``, or
    ``None`` (gr8888659, the lander's own check after the test step and
    before anything from the tree runs again): HEAD must still be
    ``head``, every tracked file must match it, and no untracked,
    non-ignored file may have appeared beyond ``before`` (the set the step
    began with; ``None``: none). The primary guard is the
    read-only mount (``PRECIS_TREE_RO``); this is what holds when the
    harness that ran lacks it, and it fails closed."""
    now = _git(["rev-parse", "HEAD"], tree)
    if now.returncode != 0 or now.stdout.strip() != head:
        return f"HEAD moved from {head[:12] or '?'} to {now.stdout.strip()[:12] or '?'}"
    # Exit 1 only says some stat data needed a refresh.
    _git(["update-index", "-q", "--refresh"], tree)
    changed = _git(["diff-index", "--name-only", "-z", "HEAD", "--"], tree)
    if changed.returncode != 0:
        return "git could not compare the tree with HEAD"
    names = [n for n in changed.stdout.split("\0") if n]
    if names:
        return "tracked files changed: " + ", ".join(names[:10])
    now_extra = _untracked(tree)
    if now_extra is None:
        return "git could not list untracked files"
    added = sorted(now_extra - (before or frozenset()))
    if added:
        return "untracked files appeared: " + ", ".join(added[:10])
    return None


def _tree_gate(
    ctx: Any,
    tree: Path,
    head: str,
    todo_id: int,
    lane: Any,
    before: frozenset[str] | None = None,
) -> bool:
    """Refuse the land when the test step changed the tree
    (:func:`_tree_drift`): nothing from a changed tree runs. ``False``
    has failed the land — the branch's own tests wrote it, so the red is
    the branch's."""
    why = _tree_drift(tree, head, before)
    if why is None:
        return True
    _fail(
        ctx,
        todo_id,
        lane,
        f"the test step changed the land's tree: {why}",
        handoff=(
            f"land REFUSED: the test step changed the land's tree ({why}). A "
            "test must not write the checkout — the land runs nothing from a "
            "tree that changed under it (gr8888659). Write under tmp_path and "
            "hand off again."
        ),
        folder=FOLDER_DROP,
    )
    return False


def quick_test_files(paths: Iterable[str], tree: Path) -> list[str]:
    """The test files the diff adds, changes or renames: ``tests/**/test_*.py``
    that still exist in ``tree`` (a deleted file, a rename's old path and
    ``conftest.py``/helpers do not count), sorted."""
    out = []
    for p in paths:
        pure = PurePosixPath(p)
        if (
            pure.parts[:1] == ("tests",)
            and pure.suffix == ".py"
            and pure.name.startswith("test_")
            and (tree / p).is_file()
        ):
            out.append(p)
    return sorted(set(out))


#: Where a land keeps main's harness checkouts (gr8888659, FACTORY's
#: advice: run the gate from a separate main checkout): rule (i), round 7
#: — in the lander's own storage, ``<ops>/land-harness/<base sha>``, never
#: inside a clone (or its git dir) the containers mount. Content-addressed
#: by the base commit: written once, marked ready last, reused, never
#: replaced or deleted by a land (rule iv).
LAND_HARNESS_DIR = "land-harness"
LAND_HARNESS_READY = ".precis-harness-ready"

#: The marker a harness's ``scripts/test`` carries when it can test a tree
#: other than its own checkout (``PRECIS_TEST_TREE``).
_TEST_TREE_KNOB = "PRECIS_TEST_TREE"

#: The harness checkout bound to each land tree in this worker.
_LAND_HARNESS: dict[str, Path] = {}


def _harness_home(tree: Path) -> Path | None:
    """The main harness checkout bound to ``tree`` (or the nearest tree
    above it) by :func:`_materialize_main_harness` — this worker's or, after
    a restart, the on-disk binding (round 7a-2 f) — else ``None``."""
    return _bound("harness", tree)


def _materialize_main_harness(tree: Path, base: str) -> Path | None:
    """Main's harness at ``base`` — ``scripts/`` and ``docker/dev/``,
    ``git archive``d from the land's object store (``base`` is the verified
    launch tip, content-addressed) — in the lander's own storage
    (:data:`LAND_HARNESS_DIR`), bound to ``tree``. A ready copy for that
    commit is reused; otherwise a never-used directory is written and
    marked ready last (an interrupted or failed write is never used, and
    nothing is removed). The test step and the verify probes then run THIS
    ``scripts/test`` against the tree (``PRECIS_TEST_TREE``), so no
    host-side harness byte comes from the branch's folder. ``None`` — git
    failed, or a base whose ``scripts/test`` predates the knob (an older
    release branch) — leaves the steps on the tree's own pinned copy."""
    _bind("harness", tree, None)
    sha = (
        (
            _git(
                ["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"], tree
            ).stdout
            or ""
        )
        .strip()
        .lower()
    )
    if not _SHA.fullmatch(sha):
        return None
    root = _rs.ops_root() / LAND_HARNESS_DIR
    fresh: Path | None = None
    for k in range(100):
        cand = root / (sha if k == 0 else f"{sha}.{k}")
        try:
            mark = (cand / LAND_HARNESS_READY).read_text(encoding="utf-8").strip()
        except OSError:
            mark = ""
        if mark == sha and not cand.is_symlink():
            _bind("harness", tree, cand)
            return cand
        if mark == f"{sha} no-knob":
            return None
        if not os.path.lexists(cand):
            fresh = cand
            break
    if fresh is None:
        return None
    try:
        cp = subprocess.run(
            [
                "git",
                *_factory_git_mirror.TRUSTED_ARGS,
                "archive",
                "--format=tar",
                sha,
                "--",
                "scripts",
                "docker/dev",
            ],
            cwd=str(tree),
            env=_factory_git_mirror.local_env(_with_ceiling(land_env())),
            capture_output=True,
            check=False,
            timeout=120,
        )
        if cp.returncode != 0 or not cp.stdout:
            return None
        fresh.mkdir(parents=True)
        with tarfile.open(fileobj=io.BytesIO(cp.stdout)) as tar:
            tar.extractall(fresh, filter="data")
        test = fresh / "scripts" / "test"
        if _TEST_TREE_KNOB not in test.read_text(encoding="utf-8"):
            (fresh / LAND_HARNESS_READY).write_text(
                f"{sha} no-knob\n", encoding="utf-8"
            )
            return None
        (fresh / LAND_HARNESS_READY).write_text(sha + "\n", encoding="utf-8")
    except (OSError, subprocess.SubprocessError, tarfile.TarError):
        log.warning("land_slice: main harness checkout failed", exc_info=True)
        return None
    _bind("harness", tree, fresh)
    return fresh


def _ship_compose(tree: Path) -> Path:
    """The compose file ship's gate runs (review follow-up 12): main's at
    the launch base when the launch wrote the harness checkout, else the
    tree's pinned copy."""
    harness = _harness_home(tree)
    if harness is not None and (harness / "docker").is_dir():
        return land_compose(harness)
    return land_compose(tree)


def _test_harness(run_tree: Path) -> tuple[Path, dict[str, str]]:
    """The ``scripts/test`` a gate run in ``run_tree`` executes, and the env
    names that point it at the tree: main's harness checkout when the
    launch wrote one (:func:`_materialize_main_harness`), with
    ``PRECIS_TEST_TREE`` and its own compose file; else the tree's own
    pinned copy and its compose file."""
    harness = _harness_home(run_tree)
    if harness is not None and (harness / "scripts" / "test").is_file():
        return harness / "scripts" / "test", {
            _TEST_TREE_KNOB: str(run_tree),
            "PRECIS_COMPOSE": str(land_compose(harness)),
        }
    return run_tree / "scripts" / "test", {
        "PRECIS_COMPOSE": str(land_compose(run_tree))
    }


def _run_scripts_test(
    ctx: Any, tree: Path, targets: list[str], timeout_s: float
) -> tuple[str, list[str], str]:
    """``scripts/test <targets>`` in ``tree`` -> ``(status, failed ids,
    detail)``. ``status`` is ``pass``, ``red`` (failed ids parsed),
    ``timeout``, ``missing`` (node ids absent from the checkout), or
    ``error`` (a run that gave no verdict: a collection failure, no
    container). A run that cannot even start raises instead —
    :class:`admission.Refused` (the host cannot fit the footprint) or
    ``OSError`` (fork/exec failed): the host's capacity, never the
    branch's, so the caller defers the land attempt-free (review
    td818312; :func:`_launch_verify`'s contract, td702053). The env is
    the verify probe's: the scrubbed allowlist, the host's gate-slot
    root for a land clone, ``UV_PYTHON``, and ``PRECIS_GATE_SLOTS`` so
    the run's share of the host's gate semaphore stays bounded
    (td599058)."""
    compute_launch.check()
    host = admission.local_host()
    footprint = _rs._launch_footprint(ctx.store, "land")
    script, harness_env = _test_harness(tree)
    with (
        admission.hold(
            ctx.store, host, footprint, admission.job_holder(ctx.ref_id)
        ) as adm,
        run_gate_as(
            "popen",
            [str(script), "-rfE", *targets],
            cwd=tree,
            env={
                **land_env(),
                # A land clone's gates queue on the host's slots, not
                # its own (:func:`_launch_verify`'s env).
                **_host_state_env(tree),
                "UV_PYTHON": ship_python(),
                "PRECIS_TEST_NPROC": test_nproc(),
                "PRECIS_GATE_SLOTS": land_gate_slots(),
                # gr8888659: main's harness checkout (or the pinned copy)
                # and its compose file, never an operator or branch
                # override, and the test container gets the tree read-only.
                **harness_env,
                "PRECIS_TREE_RO": "1",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        ) as proc,
    ):
        # The run leads its own session, so stamp its process group on
        # the holds (``admission.spawn``'s ``_name_child`` step): the
        # census attributes the group to this land, and the gone-child
        # reaper refunds on the run's exit instead of the hold TTL —
        # a bare ``job:<id>`` names no pid (gr822654 review).
        if adm is not None:
            admission._name_child(
                ctx.store,
                adm,
                admission.job_holder(ctx.ref_id, int(proc.pid), footprint.hold_ttl_s()),
            )
        try:
            stdout, _ = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            # Let scripts/test tear down its compose run. If its cleanup
            # hangs, kill the process group before releasing admission.
            proc.terminate()
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            return "timeout", [], f"no result inside {int(timeout_s)} s"
    if proc.returncode == 0:
        return "pass", [], ""
    out = mask_secrets(stdout) or ""
    if proc.returncode == 4:
        missing = {
            line.split(": ", 2)[-1].removeprefix("/app/")
            for line in _lines(out)
            if line.startswith(
                ("ERROR: not found: ", "ERROR: file or directory not found: ")
            )
        }
        absent = [target for target in targets if target in missing]
        if absent:
            return "missing", absent, "test ids not found"
    ids = failed_test_ids(out) if proc.returncode == 1 else []
    if ids:
        return "red", ids, ""
    detail = gate_red_excerpt(out) or out.strip()[-800:] or f"exit {proc.returncode}"
    return "error", [], detail


def _test_on_integrated_tree(
    ctx: Any, tree: Path, base_ref: str, files: list[str]
) -> tuple[str, list[str], str]:
    """Test the merge result under the land lock, preserving the branch for ship."""
    ancestor = _git(["merge-base", "--is-ancestor", base_ref, "HEAD"], tree).returncode
    if ancestor == 0:
        # gr8888659: the base is in HEAD and the branch left the harness
        # alone, so the tree's harness is the base's — pinned to it.
        why = _pin_harness(tree, base_ref)
        if why is not None:
            return "error", [], why
        return _run_scripts_test(ctx, tree, files, QUICK_TEST_TIMEOUT_S)
    if ancestor != 1:
        return "error", [], f"could not read ancestry for {base_ref}"

    head = _git(["rev-parse", "HEAD"], tree)
    branch = _git(["symbolic-ref", "-q", "--short", "HEAD"], tree)
    back = branch.stdout.strip() or head.stdout.strip()
    if head.returncode != 0 or not back:
        return "error", [], "could not read the land branch"
    if _git(["checkout", "-q", "--detach"], tree).returncode != 0:
        return "error", [], "could not detach the land branch"
    try:
        merged = _git([*_SYNC_IDENTITY, "merge", "--no-edit", base_ref], tree)
        why = _pin_harness(tree, base_ref) if merged.returncode == 0 else None
        result: tuple[str, list[str], str]
        if why is not None:
            result = "error", [], why
        elif merged.returncode == 0:
            result = _run_scripts_test(ctx, tree, files, QUICK_TEST_TIMEOUT_S)
        else:
            _git(["merge", "--abort"], tree)
            detail = mask_secrets(merged.stderr or merged.stdout) or ""
            result = "error", [], f"could not merge {base_ref}: {detail.strip()[-800:]}"
    finally:
        restored = _git(["checkout", "-q", back], tree).returncode == 0
    return result if restored else ("error", [], "could not restore the land branch")


def _red_on_launch_tip(
    ctx: Any, tree: Path, base_ref: str, ids: list[str]
) -> tuple[list[str], str]:
    """Retry at the launch tip, then restore the branch. Pytest stops
    before running any test if a requested node is absent. Drop only
    the absent nodes it names and retry within the same time budget."""
    head = _git(["rev-parse", "HEAD"], tree)
    branch = _git(["symbolic-ref", "-q", "--short", "HEAD"], tree)
    if head.returncode != 0:
        return [], "could not read the land branch"
    back = branch.stdout.strip() if branch.returncode == 0 else head.stdout.strip()
    if _git(["checkout", "-q", "--detach", base_ref], tree).returncode != 0:
        return [], f"could not check out {base_ref}"
    try:
        deadline = time.monotonic() + QUICK_TEST_TIMEOUT_S
        targets = ids
        red = []
        # gr8888659: the launch tip's own harness, pinned like the branch run's.
        detail = _pin_harness(tree, base_ref) or ""
        if detail:
            targets = []
        while targets:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                detail = f"no result inside {QUICK_TEST_TIMEOUT_S} s"
                break
            status, again, detail = _run_scripts_test(ctx, tree, targets, remaining)
            if status == "red":
                red = [node for node in targets if node in again]
                break
            if status != "missing":
                break
            targets = [node for node in targets if node not in again]
            detail = ""
    finally:
        restored = _git(["checkout", "-q", back], tree).returncode == 0
    return (red, detail) if restored else ([], "could not restore the land branch")


def quick_test_step(
    ctx: Any, tree: Path, base_ref: str, todo_id: int, lane: Any
) -> bool:
    """The quick land's test step (gr817941, Reto 2026-11-30): run the test
    files the diff adds or changes through ``scripts/test`` before the
    ``--quick`` ship. ``True`` — no such file, all green, or every red id
    also red on the launch tip — lets the land go on; ``False`` — a red
    id of the build's, a timeout, a run that cannot start — has failed
    the land (:func:`_fail`; the build goes back to its builder). Ids red
    on the launch tip too are named in a ``lander:`` comment, not
    charged. A run the host cannot start is never the branch's:
    :class:`admission.Refused` propagates to :func:`_launch_ship`'s
    attempt-free deferral and an ``OSError`` defers here the same way
    (review td818312). A checked land never gets here."""
    paths = _rs.changed_paths(tree, base_ref, git=_git)
    files = quick_test_files(paths or [], tree)
    if paths is not None and not files:
        return True
    ctx.append_chunk(
        "job_event", f"land_slice: quick land test step: scripts/test {' '.join(files)}"
    )
    on_tip: list[str] = []
    tip_error = ""
    try:
        status, ids, detail = (
            _test_on_integrated_tree(ctx, tree, base_ref, files)
            if paths is not None
            else ("error", [], f"could not read the diff from {base_ref}")
        )
        if status == "red":
            on_tip, tip_error = _red_on_launch_tip(ctx, tree, base_ref, ids)
    except OSError as exc:
        # The run never started (fork/exec failed): the host's capacity,
        # never the branch's — the ship launch's admission.Refused shape
        # (review td818312), deferred attempt-free under the land lock
        # with no ship behind the folder.
        _fail(
            ctx,
            todo_id,
            lane,
            f"quick land test step deferred: scripts/test did not start ({exc})",
            handoff=(
                "land DEFERRED (not red): the worker host could not start "
                f"the quick land's test run ({exc}). The tick re-mints the "
                "land attempt-free once capacity frees."
            ),
            attempt_free=ADMISSION_RED_CLASS,
            folder=FOLDER_DROP,
        )
        return False
    if status == "pass":
        return True
    if status != "red":
        why = (
            f"the test step did not finish: {detail}"
            if status == "timeout"
            else f"the test step could not run: {detail}"
        )
        _fail(
            ctx,
            todo_id,
            lane,
            why,
            handoff=(
                f"land FAILED: {why}. Files: {', '.join(files)}. Nothing merged; "
                "run them with scripts/test and fix the branch."
            ),
            # Pre-launch under this worker's own land lock: no ship is
            # behind the folder (the hub holds the commit).
            folder=FOLDER_DROP,
        )
        return False
    mine = [i for i in ids if i not in on_tip]
    if on_tip:
        note = (
            f"{', '.join(on_tip)} are red on {base_ref} too — not this "
            "branch's; the reds are main's to fix."
        )
        ctx.append_chunk("job_event", f"land_slice: {note}")
        try:
            _rs._append_comment(
                ctx.store, todo_id, f"{_rs._LANDER_HANDOFF_PREFIX} {note}"
            )
        except Exception:
            log.warning(
                "land_slice: main-red note on td%d failed", todo_id, exc_info=True
            )
    if not mine:
        return True
    _fail(
        ctx,
        todo_id,
        lane,
        f"the changed test files are red: {', '.join(mine[:10])}",
        handoff=(
            "land FAILED: the test files this branch adds or changes fail "
            f"under scripts/test: {', '.join(f'`{i}`' for i in mine)}. "
            + (
                f"The launch-tip rerun could not finish: {tip_error}. "
                if tip_error
                else ""
            )
            + "Nothing merged; fix them (or the code they test) and hand off again."
        ),
        # Pre-launch under this worker's own land lock: no ship is
        # behind the folder (the hub holds the commit).
        folder=FOLDER_DROP,
    )
    return False


def submit(ctx: Any, spec: Any) -> Any:
    """Detached submit half: cut this land's own clone from the hub at the
    commit to land (:func:`_cut_land_folder`; a PR land keeps its worktree),
    then launch ship in it. Returns the handle, or ``None`` after driving
    the job terminal."""
    params = dict((ctx.meta or {}).get("params") or {})
    todo_id = params.get("todo_id")
    if _rs.factory_off():
        ctx.record_failure("land_slice: the factory is off (PRECIS_FACTORY=off)")
        return None
    wrong_repo = _repo_refusal(ctx.store, params)
    if wrong_repo is not None:
        ctx.record_failure(wrong_repo)
        return None
    if _rs.job_repo(params) != _lanes.DEFAULT_REPO:
        from precis.workers import repo_land

        return repo_land.submit(ctx, spec)
    del spec
    reason = _todo_rejection(ctx.store, params)
    if reason is not None:
        ctx.record_failure(reason.replace("run_slice:", "land_slice:", 1))
        return None
    assert isinstance(todo_id, int)
    lane = params.get("lane")
    # gr701559 / gr702380: check the pinned host before cutting its clone.
    host = os.environ.get("PRECIS_HOST_NAME") or os.uname().nodename
    lack = _land_host_lack()
    if lack is not None:
        _fail(
            ctx,
            todo_id,
            lane,
            f"host {host} lacks {lack}",
            handoff=f"land refused: host {host} lacks {lack}. Provision the "
            "pinned build-ref host and retry the land using the existing build.",
            attempt_free="host-lacks-gate",
            folder=FOLDER_KEEP,
        )
        return None
    number = _pr_param(params)
    pr = _plan_pr(ctx.store, todo_id) if number is not None else None
    branch_hint = str(
        params.get("branch")
        or (
            f"slice/pr-{number}"
            if number is not None
            else _rs.slice_branch(int(todo_id))
        )
    )
    onto = land_target(ctx.store, params, todo_id)
    if number is not None:
        # Round 6 (addendum 6, item 7): a land never reuses a worktree —
        # it runs only in one the lander creates at the admitted commit.
        reused = _reused_pr_tree(ctx, params, number)
        if reused is not None:
            _fail(
                ctx,
                todo_id,
                lane,
                f"a land never reuses a worktree: {reused}",
                handoff=(
                    f"land REFUSED: {reused} is a worktree this land did not "
                    "create; a land runs only in a tree the lander creates at "
                    "the admitted commit (gr8888659). Nothing ran and nothing "
                    "was removed: drop the tree, then re-mint the land."
                ),
                folder=FOLDER_KEEP,
            )
            return None
        # rule (iv) narrowed: the PR worktree, its branch and its compose
        # project are journaled BEFORE this land creates them (they did not
        # exist: _reused_pr_tree refused an existing one above)
        try:
            from precis.workers.job_types import dep_check as _dc

            pr_root = _rs.slice_root()
            pr_tree_path = _dc.pr_tree(pr_root, number)
            if not os.path.lexists(pr_tree_path):
                journal = _journal_of(ctx)
                _journal_add(journal, "pr_tree", str(pr_tree_path))
                _journal_add(journal, "pr_branch", _dc.pr_branch(number))
                _journal_add(
                    journal, "compose", _slice_stacks.project_for_tree(pr_tree_path)
                )
        except RuntimeError:
            pass
        found, why = _pr_worktree(params, number, str((pr or {}).get("head_sha") or ""))
        if found is not None:
            # rule (iii): the PR head is this land's admission, recorded
            # once — every launch and relaunch binds to it
            ctx.set_meta(**{LAND_OWN_TREE_KEY: str(found)})
            _record_admission(
                ctx,
                str((pr or {}).get("head_sha") or "").strip().lower(),
                f"pull/{number}/head",
            )
        if found is None:
            _fail(ctx, todo_id, lane, why, handoff=f"land FAILED: {why}.")
            return None
        tree = found
    else:
        # gr741695: the land cuts its own clone — ``params.worktree`` (the
        # builder's folder, gone by now) is ignored. The name carries this
        # job's id, so a job resumed or re-submitted after an outage finds
        # its own folder again; a folder that is there is this job's.
        try:
            root = _rs.slice_root()
            job_id = int(getattr(ctx, "ref_id", 0) or 0)
            if job_id <= 0:
                raise _slice_ws.WorkspaceError(
                    "the land job has no id to name its folder; next: re-mint the land"
                )
            tree = _slice_ws.attempt_dir(root, todo_id, job_id, _slice_ws.ROLE_LAND)
        except (RuntimeError, _slice_ws.WorkspaceError) as exc:
            _fail_workspace(ctx, todo_id, lane, str(exc))
            return None
    # gr650484: a ship already running in this worktree owns the land —
    # resolve before the branch-subject/changed-path reads below, whose
    # git could bump into the running ship's index.lock. Ours (the land
    # lock's stamp names this slice/branch behind a live pid — and, for a
    # land's own clone, this job's folder) is adopted so its land record
    # still lands here; anything else — foreign stamp, orphaned flock,
    # hand-run ship — defers retryable. Before the cut: a land that must
    # defer cuts nothing. `_launch_ship` re-checks while actually acquiring
    # (the race window).
    busy = _ship_busy(tree, int(todo_id), branch_hint)
    if busy is not None:
        if busy["kind"] == "mine":
            return _adopt_ship(ctx, tree, int(todo_id), busy)
        _land_busy(ctx, int(todo_id), lane, busy["why"])
        return None
    if number is None and tree.exists() and not _launch_on_record(ctx, tree):
        # The folder is there but nothing was ever launched from it and no
        # ship is behind it (checked above): a worker that died mid-cut left
        # it. A land never reuses a folder and deletes nothing (rules i and
        # iv): refuse attempt-free; the re-minted land (a new job) cuts a
        # new folder, and the host sweep settles this one.
        _fail(
            ctx,
            todo_id,
            lane,
            f"the unfinished folder {tree.name} is never reused or removed by a land",
            handoff=(
                f"land REFUSED: {tree.name} was left unfinished by an earlier "
                "run (no launch on record). A land never reuses a folder and "
                "deletes nothing (gr8888659): the re-minted land cuts a new "
                "one; the host sweep settles this one."
            ),
            attempt_free="infra-land",
            folder=FOLDER_KEEP,
        )
        return None
    if number is None and not tree.exists():
        try:
            _cut_land_folder(ctx, params, todo_id, tree, onto, branch_hint)
        except _slice_ws.WorkspaceError as exc:
            _fail_workspace(ctx, todo_id, lane, str(exc))
            return None
    if onto is not None:
        _fetch_onto(tree, onto)
        ctx.set_meta(land_target=onto)
    subjects = _branch_subjects(tree, onto)
    subject = squash_subject(
        subjects or [], todo_id, node=_node_subject(ctx.store, todo_id)
    )
    if subject is not None and pr is not None and pr.get("title"):
        from precis.plans import pr_class

        subject = with_handle(
            pr_class.land_subject(str(pr["title"]), str(pr.get("class") or "")),
            todo_id,
        )
    # Stamp the engine-diff verdict on the job — always, so a land with
    # no stamp is a pre-E1 one the release gate reads as non-engine. A
    # diff git cannot read stamps ``<unreadable>`` (fail closed) and is
    # refused below, before the deny check it cannot feed.
    # A release fix's changes are read against its release branch: the
    # release's earlier fixes are not this slice's (T1 review). The base
    # is GitHub's verified tip when the oracle answers — the tracking
    # ref is branch-writable shared state (review td660513).
    base_ref = _land_base(tree, onto)
    paths = _rs.changed_paths(tree, base_ref, git=_git)
    hits = ["<unreadable>"] if paths is None else _lanes.engine_hits(paths)
    shared = [] if paths is None else shared_write_hits(paths)
    ctx.set_meta(engine_paths=hits[:50], shared_paths=shared[:50])
    if paths is None:
        # td645833: a diff git cannot enumerate cannot be deny-checked —
        # refuse rather than let an unverified branch past the last gate
        # (run_slice's ``_deny_reason`` fails closed the same way at the
        # first gate). An ordinary failed attempt, no human_only_hit
        # cap: a fresh worktree may read.
        _fail(
            ctx,
            todo_id,
            lane,
            f"changed-path enumeration failed in {tree} (git failed); failing closed",
            handoff=(
                "land FAILED: git could not enumerate the branch's "
                f"changed paths in {tree}, so the deny gate cannot run "
                "— the land refuses to ship blind. Check the worktree's "
                "git state; a coordinator ruling lands the branch by hand."
            ),
        )
        return None
    # gr645524: the land is the last deny gate — run_slice's poll
    # check is the first (td574960: the brief's deny text, the
    # post-check and this land check name the same resolved set in
    # every mode). A denied diff never reaches ship. The
    # human_only_hit stamp caps the node at once — no retry and no
    # rescue can write a path no lane may — so the tick's ruling ask
    # opens on the frozen branch instead of burning the ladder on
    # rebuilds that can never land. The stamp's name undersells: at
    # the land every resolved-deny hit is a "no lane may write" hit.
    # gr657066: governs:factory skills join the set at the land base —
    # the fence is the base's declaration, so a branch cannot un-tag
    # it, and the scan failing closes like the diff read above.
    # td659522: one content-checked exception, a pin-bump node's own
    # commit (:func:`_pin_exempt`).
    governed = _governs.governed_skill_paths_at_ref(tree, base_ref, git=_git)
    if governed is None:
        _fail(
            ctx,
            todo_id,
            lane,
            f"governed-skill scan failed at {base_ref} "
            f"in {tree} (git failed); failing closed",
            handoff=(
                "land FAILED: git could not enumerate the governs:factory "
                "skills at the land base, so the deny gate cannot run "
                "— the land refuses to ship blind. Check the worktree's "
                "git state; a coordinator ruling lands the branch by hand."
            ),
        )
        return None
    denied = _rs.deny_violations(paths, _lanes.deny_paths_for(ctx.store) + governed)
    allow_only = _rs._skill_allow_only(ctx.store, todo_id)
    if allow_only is not None:
        outside = sorted(
            p
            for p in paths
            if not any(_rs.fnmatch.fnmatchcase(p, g) for g in allow_only)
        )
        if outside:
            _fail(
                ctx,
                todo_id,
                lane,
                "skill-editor scope violated",
                handoff="land FAILED: paths outside skill-editor scope: "
                + ", ".join(outside),
            )
            return None
    pin_why, pin_unreadable = None, False
    if denied:
        denied, pin_why, pin_unreadable = _pin_exempt(
            ctx, todo_id, tree, base_ref, paths, denied
        )
    if denied and pin_unreadable:
        _fail(
            ctx,
            todo_id,
            lane,
            f"the pin bump's `{denied[0]}` change could not be checked "
            f"({pin_why}); failing closed",
            handoff=(
                f"land FAILED: the lander could not check the pin bump's "
                f"`{denied[0]}` change ({pin_why}), so the deny gate held "
                "and nothing landed; the pin bump is built again."
            ),
        )
        return None
    if denied:
        ctx.set_meta(**{_rs.HUMAN_ONLY_KEY: denied[:50]})
        pin_note = f" (pin-bump exemption refused: {pin_why})" if pin_why else ""
        _fail(
            ctx,
            todo_id,
            lane,
            "branch touches deny path(s): " + ", ".join(denied[:50]) + pin_note,
            handoff=(
                "land FAILED: the branch touches deny path(s): "
                + ", ".join(f"`{p}`" for p in denied[:50])
                + pin_note
                + " — no lane may write them; a coordinator ruling "
                "lands the branch by hand or rewrites the work."
            ),
        )
        return None
    # gr8888659: a land runs main's harness, never the branch's. A diff
    # touching it is refused here, before the first step that executes
    # anything from the tree (the checked lane's selector below, the
    # quick lane's test step and ship in _launch_ship), and the tree's
    # copy is pinned to its committed bytes for those steps.
    harness = boundary_hits(paths)
    pin_admitted = pin_bump_admitted(paths, denied)
    if harness and not (pin_admitted and set(harness) <= PIN_HARNESS_FILES):
        _refuse_harness(ctx, todo_id, lane, harness)
        return None
    _HARNESS_ADMITTED[str(tree)] = frozenset(harness)
    if harness:
        _HARNESS_PROVED.add((str(tree), _head_of(tree), base_ref))
    # Round 5: an untracked or ignored boundary path (a .venv, a nested
    # conftest.py) refuses the land before the pin; nothing is removed.
    if _unclean_refusal(ctx, tree, todo_id, lane):
        return None
    harness_why = _pin_harness(tree, "HEAD")
    if harness_why is not None:
        _fail(
            ctx,
            todo_id,
            lane,
            f"main's harness could not be pinned in {tree.name}: {harness_why}",
            handoff=(
                f"land DEFERRED (not red): the lander could not pin main's "
                f"harness in its clone ({harness_why}). Nothing ran; the tick "
                "re-mints the land."
            ),
            attempt_free="harness-pin",
        )
        return None
    # gr8888659 (review blocker 1; round 5): only now, past the deny,
    # harness and loose-path refusals and the pin, is the land's
    # environment bound — OUTSIDE the tree (:func:`_bind_land_env`, the admitted
    # HEAD), from the host checkout's lockfile with the gate extras
    # (gr702380), then required to hold them. Every land child runs under
    # it (:func:`run_gate_as`).
    if (
        _bind_land_env(ctx, tree, todo_id, lane, _admitted_head(ctx, pr), announce=True)
        is None
    ):
        return None
    try:
        lack = _land_tree_lack(ctx, host, tree)
    except admission.Refused as exc:
        _fail(
            ctx,
            todo_id,
            lane,
            f"land host preflight deferred on {host}: {exc}",
            handoff=f"land deferred: {host} lacks capacity for the gate preflight. "
            "Retry when capacity frees.",
            attempt_free=ADMISSION_RED_CLASS,
            folder=FOLDER_KEEP,
        )
        return None
    if lack is not None:
        _fail(
            ctx,
            todo_id,
            lane,
            f"host {host} lacks {lack}",
            handoff=f"land refused: host {host} lacks {lack}. Provision the "
            "pinned build-ref host and retry the land using the existing build.",
            attempt_free="host-lacks-gate",
            folder=FOLDER_KEEP,
        )
        return None
    if subject is None:
        if subjects == [] and not paths:
            # review td682306 (gr681208): an empty checkout is the done
            # record below only when the PUSHED branch is empty too — a
            # held land can name a recut or reset worktree while
            # ``origin/<branch>`` still carries the commits review
            # judged; recording done here writes a false "landed:
            # nothing", releases the dependants, and lets ``_cleanup``'s
            # ``push --delete`` remove the branch holding the unlanded
            # work. Refuse like the missing-worktree arm: the reopened
            # build's restore puts the pushed tip back (or reports that
            # nothing was pushed).
            try:
                pushed_root: Path | None = _rs.slice_root()
            except Exception:
                pushed_root = None
            verified, pushed = _pushed_tip_ahead(
                pushed_root, tree, branch_hint, base_ref
            )
            if pushed is not None:
                _fail(
                    ctx,
                    todo_id,
                    lane,
                    f"{branch_hint} reads empty in {tree} but "
                    f"origin/{branch_hint} is at {pushed[:12]} ahead of "
                    f"{base_ref}",
                    handoff=(
                        f"land FAILED: the worktree's {branch_hint} has no "
                        f"commit ahead of {base_ref}, but "
                        f"origin/{branch_hint} is at {pushed[:12]} — the "
                        "pushed tip the review judged. Restore it into the "
                        "worktree (`git fetch` + `checkout -B`) and land "
                        "that, or rebuild the slice."
                    ),
                )
                return None
            if not verified:
                _fail(
                    ctx,
                    todo_id,
                    lane,
                    f"origin/{branch_hint}'s tip could not be verified "
                    f"(no trusted read) — refusing the no-land record",
                    handoff=(
                        "land FAILED: the worktree reads empty and "
                        f"origin/{branch_hint}'s state could not be "
                        "verified — the land refuses to record a no-land "
                        "that could abandon pushed work. Retry when "
                        "origin is readable; a coordinator ruling lands "
                        "or drops the branch by hand."
                    ),
                )
                return None
            # gr648125: the land was minted over a branch carrying
            # nothing — no commit ahead of origin/main and no net diff
            # (the fix is already on main by another route). Nothing to
            # land is done, not red: the poll's ``no_land`` path writes
            # the same record ship's nothing-new guard does. No ship
            # runs, so this land is unmirrored: clear a crashed
            # predecessor's stamp AND its launch files — the mirror and
            # the tips record beside it — or the poll's sync still reads
            # the stale record, judges a mirror in play, and the
            # nothing-new job fails or defers on a dead CAS basis
            # instead of completing (review td660513, third pass).
            try:
                _rs._stamp_todo(ctx.store, todo_id, {FACTORY_MIRROR_KEY: None})
            except Exception:
                pass
            try:
                _factory_git_mirror.drop_launch(_rs.slice_root(), f"td{todo_id}")
            except Exception:
                pass
            return {"no_land": True, "worktree": str(tree)}
        what = "git log failed" if subjects is None else "no commit ahead"
        _fail(
            ctx,
            todo_id,
            lane,
            f"nothing to land on {params.get('branch')} ({what} of origin/main)",
            handoff=(
                f"land FAILED: {params.get('branch')} has no commit ahead of "
                "origin/main; commit the work on the branch."
            ),
        )
        return None
    # gr599427: --checked earns its gate only when the selector's answer
    # is a spot selection; the stamp rides the job so a flagless handle's
    # default (:func:`_planned_flag`) agrees. A release fix (``onto``)
    # lands lint-only: ship's release lane refuses --checked, and the
    # release push's own check.yml run is its gate. gr579772: a shared
    # write-path diff is forced --checked outright — its selection runs
    # far over the spot bound — so the spot probe (which could only ever
    # cost the launch up to SPOT_SELECTION_TIMEOUT_S here) is skipped.
    wants_spot = (
        onto is None and not shared and (bool(hits) or params.get("checked") is True)
    )
    # round 7a-2 (f, d4): the selector runs only through main's harness
    # checkout — materialized (and bound on disk) BEFORE it, never the
    # candidate's own scripts/test
    if wants_spot:
        _materialize_main_harness(tree, base_ref)
    spot = spot_selection(tree, _admitted_head(ctx, pr)) if wants_spot else False
    ctx.set_meta(spot_selection=spot)
    flag = (
        "--quick"
        if onto
        else ship_flag(params, engine=bool(hits), spot=spot, shared=bool(shared))
    )
    handle = _launch_ship(ctx, tree, flag, subject)
    if handle is None:
        return None
    # The ship may run from here on, so nothing below may lose its handle:
    # a raise would end the job while the ship goes on, and the sweep would
    # then stop that ship, possibly in the middle of its push.
    try:
        ctx.set_meta(land_subject=subject)
        # A handle parked before launch has no pid; its deferral event says why.
        if not handle.get("not_before"):
            target = f" --onto {onto}" if onto else ""
            ctx.append_chunk(
                "job_event",
                f"land_slice: scripts/ship {flag}{target} {subject!r} pid "
                f"{handle['pid']} in {tree} (gate_n={test_nproc()}, "
                f"slots={land_gate_slots()})",
            )
    except Exception:
        log.warning(
            "land_slice: bookkeeping after the launch of td%d failed",
            todo_id,
            exc_info=True,
        )
    return handle


def _worktree_gitdir(tree: Path) -> Path | None:
    """The folder's own git dir: a land's clone has ``<clone>/.git``, its
    own and shared with no other job (gr741695); a linked worktree (a PR
    land's) has ``<repo>/.git/worktrees/<name>``. ``None`` when git cannot
    answer — the locks below are skipped then and ship's own worktree lock
    is all that serialises."""
    proc = _git(["rev-parse", "--absolute-git-dir"], tree)
    raw = (proc.stdout or "").strip()
    return Path(raw) if proc.returncode == 0 and raw else None


def _git_common_dir(gitdir: Path, tree: Path) -> Path | None:
    """The shared ``.git`` behind a linked worktree's gitdir — its
    ``index.lock`` belongs to the primary checkout. ``None`` for a
    primary checkout, a land's clone (its git dir is its own common dir)
    or when git cannot answer."""
    proc = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], tree)
    raw = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw:
        return None
    common = Path(raw)
    return common if common != gitdir else None


def _ship_lock_holder(gitdir: Path) -> int | None:
    """The pid holding ship's own per-worktree lock
    (``<gitdir>/precis-ship-worktree.lock.d``, scripts/lib/ship-lock.sh)
    when that pid is alive — a ship in flight in this worktree, from a
    land or a hand run. ``None`` when no live holder answers."""
    try:
        holder = (gitdir / SHIP_LOCK_DIR / "holder").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"\bpid=(\d+)\b", holder)
    if m is None:
        return None
    pid = int(m.group(1))
    return pid if _process_alive(pid) else None


def _lock_holder_text(path: Path) -> str:
    try:
        return (path.read_text(encoding="utf-8") or "").strip()
    except OSError:
        return ""


def _stamp_lock_holder(
    fd: int | None,
    pid: int | None,
    todo_id: int = 0,
    branch: str = "",
    subject: str = "",
    flag: str = "",
    attempt: str = "",
    tree: str = "",
) -> None:
    """Record the holder in the lock file — ``pid=N td=M branch=B
    flag=F tree=T subject=S`` — so the next land can tell its own
    already-running ship (adopt it, keeping its flag) from a foreign or
    orphaned holder (retryable). ``pid`` is the ship's, never the
    worker's: ``None`` before ship exists stamps no pid, which a second
    land reads as an orphan and defers (td652194). ``tree`` is the folder
    the ship runs in: the lock of a land's own clone is per todo, so a
    later land job of the same todo reads a stamp naming another job's
    folder as foreign (:func:`_classify_land_lock`) — no job enters a
    folder another job made. Best-effort: a failed write never wedges the
    lock — the flock itself is the gate."""
    if fd is None:
        return
    parts = [f"pid={pid}"] if pid is not None else []
    if todo_id:
        parts.append(f"td={todo_id}")
    if branch:
        parts.append(f"branch={branch}")
    if flag:
        parts.append(f"flag={flag}")
    if attempt:
        parts.append(f"attempt={attempt}")
    if tree:
        parts.append(f"tree={tree}")
    if subject:
        parts.append(f"subject={subject.splitlines()[0]}")
    try:
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, (" ".join(parts) + "\n").encode())
    except OSError:
        pass


def _lock_holder_stamp(text: str) -> dict[str, str]:
    """Parse a ``_stamp_lock_holder`` line into a dict; absent fields
    are simply missing keys (an old ``pid=N``-only stamp reads as
    ``{"pid": ...}``). The subject runs to the line's end, so the other
    keys are read only ahead of it — a subject quoting ``flag=`` never
    poses as the stamp's."""
    stamp: dict[str, str] = {}
    head = re.split(r"\bsubject=", text, maxsplit=1)[0]
    for key, pat, where in (
        ("pid", r"\bpid=(\d+)\b", head),
        ("td", r"\btd=(\d+)\b", head),
        ("branch", r"\bbranch=(\S+)", head),
        ("flag", r"\bflag=(--\S+)", head),
        ("attempt", r"\battempt=([0-9a-f]{32})\b", head),
        ("tree", r"\btree=(\S+)", head),
        ("subject", r"\bsubject=([^\n]*)", text),
    ):
        m = re.search(pat, where)
        if m is not None:
            stamp[key] = m.group(1).strip()
    return stamp


def _classify_land_lock(
    gitdir: Path,
    todo_id: int,
    branch: str,
    holder_text: str,
    *,
    name: str = LAND_LOCK_FILE,
    tree: Path | None = None,
) -> dict[str, Any]:
    """Read a held land lock's stamp into a verdict (``gitdir / name`` is
    the lock file, :func:`_land_lock_where`).

    ``"mine"`` — the stamp names this same slice or branch and the
    stamped pid is alive: the caller adopts the running ship
    (:func:`_adopt_ship`). When ``tree`` is given and the stamp names a
    folder, it must be that folder: a ship of the same todo running in
    another land job's clone is ``"other"`` (gr741695: the adopter's
    folder holds none of that ship's work, and no job enters another's
    folder). ``"orphan"`` — the stamped pid is dead or unreadable while
    some descendant still pins the fd (:func:`_lock_holders` names them).
    ``"other"`` — a live pid behind a different slice's stamp. Anything
    but ``"mine"`` is a retryable busy for the caller."""
    stamp = _lock_holder_stamp(holder_text)
    pid = int(stamp["pid"]) if stamp.get("pid") else None
    if pid is not None and _process_alive(pid):
        if stamp.get("td") == str(todo_id) or (
            branch and stamp.get("branch") == branch
        ):
            foreign = stamp.get("tree")
            if tree is not None and foreign and foreign != str(tree):
                return {
                    "kind": "other",
                    "pid": pid,
                    "stamp": stamp,
                    "why": f"a ship of this slice is running in another land's "
                    f"folder (pid {pid}, {Path(foreign).name})",
                }
            return {
                "kind": "mine",
                "pid": pid,
                "stamp": stamp,
                "why": f"this slice's ship is already running (pid {pid})",
            }
        who = f"td={stamp.get('td') or '?'} branch={stamp.get('branch') or '?'}"
        return {
            "kind": "other",
            "pid": pid,
            "stamp": stamp,
            "why": f"the land lock is held by a live pid {pid} ({who})",
        }
    holders = _lock_holders(gitdir / name) or []
    holding = ", ".join(p for p, _c in holders) if holders else "no live holder listed"
    state = (
        f"stamped pid {pid} is dead"
        if pid is not None
        else "no ship pid stamped (a land still preparing its launch, or an orphan)"
    )
    return {
        "kind": "orphan",
        "pid": pid,
        "stamp": stamp,
        "why": f"the land lock is held by orphan(s) — {state}; holder pids: {holding}",
    }


#: The two variables that keep a clone's gate slots and release round state
#: in the host checkout's git common dir (``scripts/lib/gate-slot.sh``,
#: ``scripts/lib/round-lock.sh``): a clone's own git dir is its job's, so
#: without them its gates would queue on slots no sibling sees and a
#: release-fix land (``ship --onto``) would read an empty round journal
#: while the host's release deploys.
HOST_STATE_ENV_NAMES: tuple[str, ...] = (
    "PRECIS_GATE_SLOT_ROOT",
    "PRECIS_ROUND_STATE_ROOT",
)


def _host_state_env(tree: Path) -> dict[str, str]:
    """:data:`HOST_STATE_ENV_NAMES`, each the host checkout's git common
    dir (an absolute path; the hub's parent), for a land's own clone; ``{}``
    for any other folder, whose git dir already is that dir, and when the
    dir is not there (both scripts refuse a set-but-missing directory)."""
    if not _land_clone(tree):
        return {}
    try:
        common = _slice_ws.hub_path(_rs.slice_root()).parent.resolve()
    except Exception:
        return {}
    if not common.is_dir():
        return {}
    return {name: str(common) for name in HOST_STATE_ENV_NAMES}


def _land_lock_where(
    tree: Path, todo_id: int, gitdir: Path | None
) -> tuple[Path, str] | None:
    """``(directory, file name)`` of the land lock for ``tree``, or
    ``None`` when there is none to take.

    A land's own clone (:func:`_land_clone`) takes a per-todo file in the
    host checkout's git common dir — the hub's parent
    (:func:`_slice_ws.hub_path`): the clone's own git dir is its job's and
    a second land job of the todo never sees it. What the lock serialised
    was never two slices (the old file sat in each slice's own worktree
    gitdir) but two ships of one slice, which share the todo's mirror and
    launch tips (``mirror_dir(root, "td<id>")``). Any other tree (a PR
    land's worktree, a land minted before gr741695) keeps the file in its
    own gitdir."""
    if _land_clone(tree):
        try:
            hub = _slice_ws.hub_path(_rs.slice_root())
        except Exception:
            return None
        return hub.parent, LAND_LOCK_TODO_FILE.format(todo=todo_id)
    return (gitdir, LAND_LOCK_FILE) if gitdir is not None else None


def _try_land_lock(
    gitdir: Path, name: str = LAND_LOCK_FILE
) -> tuple[bool, int | None, str]:
    """One ``flock(LOCK_EX|LOCK_NB)`` attempt on
    ``<gitdir>/<name>`` (:func:`_land_lock_where`). ``(False, fd, "")`` —
    ours: the fd IS the lock, and :func:`_launch` passes it to the ship process so a
    second land finds it held for the run's whole life, not just this
    call's (a worker dying mid-land is exactly the window a retried
    land_slice would otherwise relaunch in — jo650396's duplicate
    ships). ``(True, None, <holder line>)`` — held: flocks release at
    process death, so a held lock means a live process owns it.
    ``(False, None, <why>)`` — the mechanism failed; the caller proceeds
    because ship's own ``precis-ship-worktree.lock.d`` still serialises
    a real overlap. The holder stamp is the caller's write —
    :func:`_launch_ship` stamps it once it owns the fd."""
    path = gitdir / name
    # A lock file may be unlinked by the land that held it last
    # (:func:`_unlink_land_lock`, while holding it), so a lock is ours only
    # when the file we locked is still the one at the path: otherwise
    # another process may have made a new file and locked that, and two
    # ships of one todo would each think they own it.
    for _attempt in range(3):
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            return False, None, f"{exc}"
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:
            os.close(fd)
            return False, None, "fcntl unavailable"
        except BlockingIOError:
            os.close(fd)
            return True, None, _lock_holder_text(path)
        except OSError as exc:
            os.close(fd)
            return False, None, f"{exc}"
        try:
            same = os.fstat(fd).st_ino == os.stat(path).st_ino
        except OSError:
            same = False
        if same:
            return False, fd, ""
        os.close(fd)
    return False, None, "the lock file was replaced under the lock three times"


def _unlink_land_lock(tree: Path, todo_id: int) -> None:
    """Remove a land clone's per-todo lock file from the host checkout's git
    common dir once the land that held it is over: one file per todo would
    pile up there for good. Only while holding the lock ourselves (so no
    ship or orphan of the todo is behind it) and only for a land's own
    clone; :func:`_try_land_lock` re-checks the file's identity after it
    locks, so a process that opened the file before this unlink can never
    take a lock on the removed one. A lock still held — by a ship, or by
    this very worker inside :func:`_launch_ship` — leaves the file. Never
    raises."""
    try:
        where = _land_lock_where(tree, todo_id, None)
        if where is None or not _land_clone(tree):
            return
        held, fd, _detail = _try_land_lock(*where)
        if held or fd is None:
            return
        try:
            (where[0] / where[1]).unlink(missing_ok=True)
        finally:
            os.close(fd)
    except Exception:
        log.warning("land_slice: land lock of td%d not removed", todo_id, exc_info=True)


def _land_busy(ctx: Any, todo_id: int, lane: Any, why: str) -> None:
    """The busy exit when a ship we cannot adopt owns this worktree —
    another slice's land lock, a hand-run ship, or an orphaned flock a
    dead land left pinned (gr650484: two ``scripts/ship --quick`` on
    slice-td649847 raced one worktree). It ends attempt-free, never
    ``succeeded``: a green exit could leave the land record, gate and
    cleanup unwritten if the original land job is gone; the tick
    re-mints under ``infra-land`` instead."""
    ctx.append_chunk(
        "job_summary",
        f"land_slice td{todo_id}: ship busy — {why}; deferred, no second ship launched",
    )
    _fail(
        ctx,
        todo_id,
        lane,
        f"ship busy: {why}",
        handoff=(
            "land DEFERRED (not red): a ship already owns this worktree "
            f"({why}). The tick re-mints the land attempt-free; the "
            "running ship's own land record — or a later pass's "
            "already-landed check — finishes the slice."
        ),
        attempt_free="ship-busy",
        folder=FOLDER_KEEP,
    )


def _adopt_ship(
    ctx: Any,
    tree: Path,
    todo_id: int,
    busy: dict[str, Any],
    subject: str | None = None,
    flag: str | None = None,
) -> dict[str, Any]:
    """Adopt the ship this slice's earlier land already launched: the
    land lock's stamp names this same slice/branch and a live pid, so
    this job polls its exit file the way a relaunched handle's poll
    does and drives :func:`_landed_finish` when it exits — the land
    record, gate and cleanup are written even if the original land job
    is gone (gr650484). The subject rides the stamp; a stamp without
    one (a pre-stamp land) falls back to the branch's squash subject —
    a ``git log`` read, never an index write the running ship could
    collide with. The flag rides it too (td652194: poll's FULL-selector
    relaunch compares it); a stamp without one takes the caller's, else
    submit's engine/spot meta is stamped here and the flag planned from
    it, so :func:`_planned_flag` agrees."""
    pid = int(busy["pid"])
    flag = busy["stamp"].get("flag") or flag
    if not flag:
        params = dict((ctx.meta or {}).get("params") or {})
        paths = _rs.changed_paths(tree, git=_git)
        hits = ["<unreadable>"] if paths is None else _lanes.engine_hits(paths)
        shared = [] if paths is None else shared_write_hits(paths)
        # gr8888659: an adopted ship's tree never passed this worker's
        # harness rule, so the selector (branch code) does not run here; a
        # pre-stamp land's relaunch plans --quick.
        spot = False
        ctx.set_meta(
            engine_paths=hits[:50], shared_paths=shared[:50], spot_selection=spot
        )
        # Same onto rule as submit: a release fix lands lint-only —
        # ship's release lane refuses --checked.
        flag = (
            "--quick"
            if land_target(ctx.store, params, todo_id) is not None
            else ship_flag(params, engine=bool(hits), spot=spot, shared=bool(shared))
        )
    subject = (
        subject
        or busy["stamp"].get("subject")
        or squash_subject(
            _branch_subjects(tree) or [],
            todo_id,
            node=_node_subject(ctx.store, todo_id),
        )
        or ""
    )
    attempt = busy["stamp"].get("attempt")
    launched_todo = busy["stamp"].get("td")
    # Rule (i): the adopted ship's log and exit file are read from the
    # lander's run dir only — a stamp without one (a pre-round-7 launch)
    # gets a fresh, empty run dir, never the tree's scratch/ files.
    attempt_dir = (
        _rs.ops_root() / f"td{launched_todo}" / attempt
        if re.fullmatch(r"[0-9a-f]{32}", str(attempt or ""))
        and re.fullmatch(r"[0-9]+", str(launched_todo or ""))
        else _rs._launch_attempt_dir(ctx, todo_id)
    )
    exit_file = attempt_dir / "exit"
    log_file = attempt_dir / "log"
    launched = _now()
    handle: dict[str, Any] = {
        "pid": pid,
        "pgid": pid,
        "worktree": str(tree),
        "log": str(log_file),
        "exit_file": str(exit_file),
        "subject": subject,
        "flag": flag,
        "adopted": True,
        "started_at": launched.strftime(_TS_FMT),
        "deadline": launched.timestamp() + wall_seconds(),
    }
    identity = _rs._process_identity(pid)
    if identity is not None:
        handle["boot_id"], handle["start_time"] = identity
    ps_identity = (
        _rs._darwin_process_identity(pid) if sys.platform == "darwin" else None
    )
    if ps_identity is not None:
        handle["ps_identity"] = ps_identity
    # As after a launch: the ship runs, so its handle is returned whatever
    # the bookkeeping does.
    try:
        ctx.set_meta(land_subject=subject)
        ctx.append_chunk(
            "job_event",
            f"land_slice: adopted the already-running ship pid {pid} in "
            f"{tree} — its exit file lands this job's record",
        )
    except Exception:
        log.warning(
            "land_slice: bookkeeping after adopting the ship pid %d failed",
            pid,
            exc_info=True,
        )
    return handle


def reconcile(ctx: Any) -> Reconcile | None:
    """Resume ship poll, including publication of a completed mirror squash.

    A free flock cannot establish whether ship already ran. Only this
    submit attempt's launch or exit record can resume poll.
    """
    return _rs._recover_launch(ctx)


def _index_lock_pairs(gitdir: Path, tree: Path) -> list[tuple[Path, Path]]:
    """``(index.lock, checkout it guards)`` this land must clear: the
    slice's own first, then the primary checkout's when ``tree`` is a
    linked worktree — ship's main-sync fast-forwards the primary's
    local main, and a lock there wedges the land just as surely
    (jo650356's red was the shared index, not the slice's). The guard
    tree is what :func:`_git_in_tree` scans for a live writer."""
    pairs = [(gitdir / "index.lock", tree)]
    common = _git_common_dir(gitdir, tree)
    if common is not None:
        pairs.append((common / "index.lock", common.parent))
    return pairs


def _index_lock_judge(
    lock: Path, checkout: Path
) -> tuple[str, os.stat_result | None, str, list[tuple[str, str]]]:
    """``(state, judged, why, ignored)`` — :func:`_index_lock_state` plus
    why a lock was kept: ``young | git-in-tree | held-by-git |
    lsof-missing | lsof-error | ps-error | git-cwd-unreadable`` (``""``
    when stale or absent). ``ignored`` lists the non-git ``(pid, command)``
    holders seen: recorded, never obeyed (D3 — the Colima VM's file share
    holds the handle of a lock no git owns)."""
    try:
        st = lock.stat()
    except OSError:
        return "absent", None, "", []
    if time.time() - st.st_mtime < index_lock_stale_s():
        return "live", st, "young", []
    tree_git = _git_in_tree(checkout)
    if tree_git is not False:
        return "live", st, "git-in-tree" if tree_git else _tree_doubt(), []
    holders = _lock_holders(lock)
    if holders is None:
        return "live", st, "lsof-missing" if _lsof_bin() is None else "lsof-error", []
    git = [h for h in holders if _is_git_comm(h[1])]
    other = [h for h in holders if not _is_git_comm(h[1])]
    if git:
        return "live", st, "held-by-git", other
    return "stale", st, "", other


def _tree_doubt() -> str:
    """Why :func:`_git_in_tree` answered ``None``: the ps scan failed, or
    a live git's cwd could not be read."""
    try:
        cp = subprocess.run(
            ["ps", "-U", str(os.getuid()), "-o", "pid=,comm="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "ps-error"
    return (
        "ps-error"
        if cp.returncode != 0 or not cp.stdout.strip()
        else ("git-cwd-unreadable")
    )


def _index_lock_state(
    lock: Path, checkout: Path, *, periodic: bool = False
) -> tuple[str, os.stat_result | None]:
    """``(state, judged)``: ``state`` is ``"absent" | "stale" | "live"``
    and ``judged`` the stat the judgement ran on (``None`` when absent).
    The removal path carries ``judged`` to the unlink so only the inode
    that was judged can ever be removed — never a replacement that
    raced in after it. ``"stale"`` only on positive evidence — the same
    keep-on-doubt rule scripts/reap-index-locks runs: mtime older than
    :func:`index_lock_stale_s`, no *git* process holds the file open
    (:func:`_held_open` answered ``False``), and no live git has its cwd
    inside ``checkout`` (:func:`_git_in_tree` answered ``False``). A
    young lock, one lsof or ps cannot judge, or one with a live git in
    the tree is ``"live"`` — waited on, never removed. The reason a lock
    is kept is :func:`_index_lock_judge`'s third field. The periodic sweep
    also checks for an empty lock older than an hour before probing processes."""
    try:
        st = lock.stat()
    except OSError:
        return "absent", None
    age = time.time() - st.st_mtime
    if age < index_lock_stale_s():
        return "live", st
    if periodic and (st.st_size != 0 or age <= SWEEP_INDEX_LOCK_STALE_S):
        return "live", st
    if _git_in_tree(checkout) is not False:
        return "live", st
    if _held_open(lock) is not False:
        return "live", st
    return "stale", st


def _lsof_bin() -> str | None:
    """lsof's path: ``PATH`` first, else the macOS/Linux system dirs — a
    worker's PATH often lacks ``/usr/sbin`` (gr684320)."""
    found = shutil.which("lsof")
    if found:
        return found
    for cand in _LSOF_FALLBACKS:
        if os.path.exists(cand):
            return cand
    return None


_LSOF_FALLBACKS = ("/usr/sbin/lsof", "/usr/bin/lsof")


def _is_git_comm(comm: str) -> bool:
    base = os.path.basename(comm.strip())
    return base == "git" or base.startswith("git-")


def _lock_holders(lock: Path) -> list[tuple[str, str]] | None:
    """The ``(pid, command)`` pairs holding ``lock`` open (lsof), or
    ``None`` when lsof cannot answer — missing, dead, timed out, or
    stderr. lsof exits 1 on an ordinary "nothing holds it": that is
    ``[]``, not a failure."""
    lsof = _lsof_bin()
    if lsof is None:
        return None
    try:
        cp = subprocess.run(
            ["lsof", "-F", "pc", "--", str(lock)],
            executable=lsof,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if cp.stderr.strip():
        return None
    out: list[tuple[str, str]] = []
    pid = ""
    for ln in cp.stdout.splitlines():
        if ln.startswith("p"):
            pid = ln[1:]
            out.append((pid, ""))
        elif ln.startswith("c") and out:
            out[-1] = (out[-1][0], ln[1:])
    return out


def _held_open(lock: Path) -> bool | None:
    """``True``/``False``/``None`` for "a live *git* has ``lock`` open" —
    :func:`_lock_holders` filtered to git processes (D3: a non-git holder
    never keeps a lock). ``None`` keeps the lock on doubt."""
    holders = _lock_holders(lock)
    if holders is None:
        return None
    return any(_is_git_comm(c) for _p, c in holders)


def _proc_cwd(pid: str) -> str | None:
    """A process's cwd: ``/proc`` where it exists, else lsof."""
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        pass
    lsof = _lsof_bin()
    if lsof is None:
        return None
    try:
        cp = subprocess.run(
            ["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"],
            executable=lsof,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    for ln in cp.stdout.splitlines():
        if ln.startswith("n"):
            return ln[1:]
    return None


def _is_zombie(pid: str) -> bool:
    """A zombie's cwd reads back empty — it is dead for staleness
    purposes. Linux ``/proc`` first, ``ps`` fallback."""
    try:
        with Path(f"/proc/{pid}/stat").open(encoding="utf-8") as fh:
            return fh.read().rsplit(")", 1)[-1].split()[0] == "Z"
    except OSError:
        pass
    try:
        cp = subprocess.run(
            ["ps", "-o", "stat=", "-p", pid],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return cp.stdout.strip().startswith("Z")


def _proc_dead(pid: str) -> bool:
    """Positive evidence only: the pid is gone or a zombie."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except (OSError, ValueError):
        return False
    return _is_zombie(pid)


def _git_in_tree(checkout: Path) -> bool | None:
    """``True``/``False``/``None`` for "a live git/git-* of this user has
    its cwd inside ``checkout``" — the writer a lock is meant to stop.
    ``None`` (the process table or a live git's cwd is unreadable) keeps
    the lock: a lock whose holder cannot be disproven is live."""
    try:
        cp = subprocess.run(
            ["ps", "-U", str(os.getuid()), "-o", "pid=,comm="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if cp.returncode != 0:
        return None
    root = os.path.realpath(checkout)
    saw_proc = False
    for line in cp.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        saw_proc = True
        pid, comm = parts[0].strip(), parts[1].strip()
        base = os.path.basename(comm)
        if base != "git" and not base.startswith("git-"):
            continue
        cwd = _proc_cwd(pid)
        if cwd is None:
            if _proc_dead(pid):
                continue
            return None
        real = os.path.realpath(cwd)
        if real == root or real.startswith(root + os.sep):
            return True
    # A ps that parsed nothing at all did not answer — a user's process
    # table is never empty — so the empty/garbage scan cannot disprove
    # a live writer either.
    return False if saw_proc else None


def _reap_index_lock(
    ctx: Any | None, lock: Path, judged: os.stat_result, *, who: str = NAME
) -> bool:
    """Remove the ``index.lock`` the keep-on-doubt judge called stale —
    identified by ``judged``, the stat :func:`_index_lock_state` saw.
    The single re-stat right before the unlink must match its
    ``st_dev``/``st_ino``/``st_mtime_ns``: a lock replaced between
    judgement and unlink is a live writer's, never ours to remove
    (gr650484). ``False`` when the identity no longer matches or the
    unlink lost a race (another reaper got there first — fine either
    way). ``who`` prefixes the job_event line (run_slice reuses this
    reap); ``ctx=None`` (the host sweep, no job in hand) skips it."""
    try:
        now = lock.stat()
    except OSError:
        return False
    if (
        now.st_dev != judged.st_dev
        or now.st_ino != judged.st_ino
        or now.st_mtime_ns != judged.st_mtime_ns
    ):
        return False
    try:
        lock.unlink()
    except OSError:
        return False
    if ctx is not None:
        ctx.append_chunk(
            "job_event",
            f"{who}: reaped stale index.lock {lock} "
            f"(age {int(time.time() - judged.st_mtime)}s; no live git in the "
            "tree held it)",
        )
    return True


def _sweep_index_lock(tree: Path) -> str | None:
    """Reap an empty index lock older than an hour in a recognized slice
    folder (gr657310). Parked slices may never reach the launch reapers.
    Use the same process checks and judged-inode unlink as those reapers,
    with a stricter age and size check. A note records a successful reap.
    Returns ``None`` on doubt or failure."""
    try:
        gitdir = _worktree_gitdir(tree) if (tree / ".git").exists() else None
        if gitdir is None:
            return None
        lock = gitdir / "index.lock"
        state, judged = _index_lock_state(lock, tree, periodic=True)
        if state != "stale" or judged is None:
            return None
        if _reap_index_lock(None, lock, judged, who=NAME):
            age = int(time.time() - judged.st_mtime)
            return f"reaped stale 0-byte index.lock {lock} (age {age}s)"
    except Exception:
        log.warning("%s: index.lock sweep of %s failed", NAME, tree, exc_info=True)
    return None


def _clear_index_locks(
    ctx: Any, gitdir: Path, tree: Path, todo_id: int, lane: Any
) -> bool:
    """gr650484 — ``False`` means ``_fail`` already ran, launch nothing.

    A stale ``index.lock`` (a killed git's remnant — jo650396's squash
    red, jo650356's main-sync red) wedges ship's first write and every
    retry after it; a live one is a git in flight ship must wait out,
    not collide with. Each pair of :func:`_index_lock_pairs` gets the
    same rule: provably dead → removed with a job_event line and
    :func:`run_slice._record_reap` (job meta ``index_lock_reaped`` + a
    todo comment — the dispatcher's re-formed-lock accounting counts
    land-side reaps too, gr684320); live or unjudgeable → the brief
    :func:`index_lock_wait_s` wait, then an explicit ``attempt_free =
    "index-lock"`` fail (verbatim, not ``infra-land`` — a plain wait
    clears itself, it must never hit the re-land cap or park the node)
    — never the red path, which would charge the branch for infra that
    is not its fault."""
    deadline = time.monotonic() + index_lock_wait_s()
    for lock, checkout in _index_lock_pairs(gitdir, tree):
        while True:
            state, judged = _index_lock_state(lock, checkout)
            if state == "absent":
                break
            if state == "stale" and judged is not None:
                _s, _j, _w, ignored = _index_lock_judge(lock, checkout)
                if _reap_index_lock(ctx, lock, judged):
                    _rs._record_reap(
                        ctx,
                        lock,
                        judged,
                        why="stale",
                        forced=False,
                        holders=[f"{pid} {cmd}" for pid, cmd in ignored],
                        todo_id=todo_id,
                    )
                    break
            if time.monotonic() >= deadline:
                _fail(
                    ctx,
                    todo_id,
                    lane,
                    f"index.lock {lock} was still held after "
                    f"{index_lock_wait_s():.0f}s — a live git owns the "
                    "checkout",
                    handoff=(
                        "land DEFERRED (not red): index.lock "
                        f"{lock} was held by a live git past the brief "
                        "wait — nothing on the branch to fix. The tick "
                        "re-mints the land attempt-free; if it keeps "
                        "recurring, find the git process running in "
                        "that checkout."
                    ),
                    attempt_free="index-lock",
                    folder=FOLDER_KEEP,
                    verbatim=True,
                )
                return False
            time.sleep(1.0)
    return True


def _land_base(tree: Path, onto: str | None) -> str:
    """The trusted base for the land's own reads: GitHub's tip of the land
    target, read through the mirror's :func:`ls_remote` oracle — a
    non-repo cwd, system/global config off — and fetched into the tree's
    object store. Never the remote-tracking ref alone: the shared git
    dir's ``refs/remotes/origin/*`` and the tree's config are writable by
    branch code, so an ``origin/main`` read could name a fabricated tip
    the deny gate then diffed (review td660513). Falls back to the
    tracking ref when GitHub cannot answer — a fast path's trust, not a
    gate: on doubt ship still runs and the sync's leases decide."""
    ref = onto or "main"
    try:
        root = _rs.slice_root()
        url = _github_url(root)
        if url:
            tip = (
                _factory_git_mirror.ls_remote(
                    url, (ref,), env=_factory_git.git_auth_env(base=land_env())
                )
                or {}
            ).get(ref)
            if tip:
                # Fetch the objects (unauthenticated — the sha came from
                # the oracle; a redirected fetch can only refuse), then
                # diff against the oracle's sha, not the tracking ref the
                # fetch may also have moved.
                _git(
                    [
                        "fetch",
                        "--quiet",
                        url,
                        f"+refs/heads/{ref}:refs/remotes/origin/{ref}",
                    ],
                    tree,
                )
                return tip
    except Exception:
        log.warning(
            "land_slice: verified land base failed — using the tracking ref",
            exc_info=True,
        )
    return f"origin/{ref}"


def _already_landed(
    tree: Path, subject: str, onto: str | None = None
) -> tuple[bool, str | None]:
    """``(True, sha|None)`` when the slice's work already sits on
    ``origin/main`` — or on ``origin/<onto>``, the release branch a
    release fix lands on (release-train T1; read the same way against
    that ref): the branch's tree identical to main's tip (ship's
    own nothing-new verdict — the sha is another land's, none returned;
    gr561142), or a commit on origin/main already carrying this land's
    squash subject AND its content — a ship that landed but died before
    its record wrote (gr650484: td649946's land ran a second ship on an
    already-landed slice). The subject match alone is never enough:
    one todo can land twice (td572037, td572552, td626856 did), so the
    proof is content — the paths the slice changed since
    ``merge-base origin/main HEAD`` must already be identical between
    ``origin/main`` and ``HEAD``. ``(False, None)`` otherwise — and
    whenever git cannot answer: this is a fast path, never a gate; on
    doubt ship still runs and its own nothing-new guard is the
    arbiter."""
    ref = _land_base(tree, onto)
    if ref.startswith("origin/"):
        # The oracle could not verify a tip: refresh the tracking ref
        # the legacy way and read against that.
        spec = f"+refs/heads/{onto}:refs/remotes/{ref}" if onto else "main"
        if _git(["fetch", "--quiet", "origin", spec], tree).returncode != 0:
            return False, None
    if _git(["diff", "--quiet", ref, "HEAD"], tree).returncode == 0:
        return True, None
    base = _git(["merge-base", ref, "HEAD"], tree)
    merge_base = (base.stdout or "").strip()
    if base.returncode != 0 or not merge_base:
        return False, None
    names = _git(["diff", "--name-only", merge_base, "HEAD"], tree)
    if names.returncode != 0:
        return False, None
    paths = [ln.strip() for ln in names.stdout.splitlines() if ln.strip()]
    proc = _git(
        [
            "log",
            f"--max-count={ALREADY_LANDED_WINDOW}",
            "--format=%H%x00%s",
            ref,
        ],
        tree,
    )
    if proc.returncode != 0:
        return False, None
    for line in proc.stdout.splitlines():
        sha, _, subj = line.partition("\x00")
        if subj.strip() != subject:
            continue
        # A same-subject commit on main is this land's only when the
        # slice's own changed paths are already identical there.
        if _git(["diff", "--quiet", ref, "HEAD", "--", *paths], tree).returncode == 0:
            return True, sha.strip()
        return False, None
    return False, None


def _ship_busy(tree: Path, todo_id: int, branch: str) -> dict[str, Any] | None:
    """A verdict when a ship already owns this worktree, else ``None``.

    The land flock is probed first because its stamp carries identity:
    ``"mine"`` (same slice/branch, live stamped pid) the caller adopts
    via :func:`_adopt_ship`; ``"other"``/``"orphan"`` it exits
    retryable via :func:`_land_busy`. A live holder in ship's own
    ``precis-ship-worktree.lock.d`` — a ship launched without our
    flock, e.g. by hand — names no slice, so it reads ``"ship"`` and is
    retryable too. Submit's early peek: a free flock is released at
    once; :func:`_launch_ship` makes the same checks while actually
    acquiring. Kept to lock files and ``rev-parse`` so the peek never
    collides with the running ship's ``index.lock``. ``tree`` need not
    exist yet (a land probes before it cuts its clone): the todo's lock
    in the host checkout's git common dir (:func:`_land_lock_where`) is
    probed either way, ship's own worktree lock only in a folder that is
    there."""
    gitdir = _worktree_gitdir(tree) if tree.is_dir() else None
    where = _land_lock_where(tree, todo_id, gitdir)
    if where is None:
        return None
    held, fd, detail = _try_land_lock(*where)
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    if held:
        return _classify_land_lock(
            where[0],
            todo_id,
            branch,
            detail,
            name=where[1],
            tree=tree if _land_clone(tree) else None,
        )
    holder = _ship_lock_holder(gitdir) if gitdir is not None else None
    if holder is not None:
        return {
            "kind": "ship",
            "pid": holder,
            "stamp": {},
            "why": (
                "a ship is already running in this worktree (its "
                f"lockdir names live pid {holder})"
            ),
        }
    return None


def _finish_if_landed(
    ctx: Any,
    tree: Path,
    params: dict[str, Any],
    subject: str,
    onto: str | None,
) -> bool:
    """Finish the job green without a ship when the slice's work is
    already on ``origin/<onto or main>`` (:func:`_already_landed`);
    ``True`` when it did."""
    landed, landed_sha = _already_landed(tree, subject, onto)
    if not landed:
        return False
    where = onto or "main"
    ctx.append_chunk(
        "job_event",
        f"land_slice: the slice's work is already on origin/{where}"
        + (
            f" (sha {landed_sha[:9]})"
            if landed_sha
            else f" (branch tree identical to {where}'s)"
        )
        + " — no scripts/ship run",
    )
    _landed_finish(
        ctx,
        {"worktree": str(tree), "subject": subject},
        params,
        sha=landed_sha,
        exit_code=None,
        status="already-landed",
        notify_deferred=todocore_read.on_core("todo") or todocore_read.on_core("gripe"),
    )
    return True


#: :func:`_sync_release` outcomes: the land failed on a conflict, the head
#: was merged in, or the branch was left as it was.
SYNC_FAILED = "failed"
SYNC_MERGED = "merged"
SYNC_LEFT = "left"

#: The merge commit's identity (it never lands — ship writes its own
#: commit). The lander's git env blinds global and system config, so a
#: host whose identity lives only there would otherwise fail the merge.
_SYNC_IDENTITY = (
    "-c",
    "user.name=precis land_slice",
    "-c",
    "user.email=land-slice@precis.invalid",
)


def _sync_release(
    ctx: Any,
    tree: Path,
    onto: str,
    todo_id: int,
    lane: Any,
    *,
    mirror: Path | None = None,
    main_tip: str | None = None,
) -> str:
    """Merge ``origin/<onto>`` into a release fix's branch before ship
    lints it (gr738762). ``scripts/ship --onto`` lints the branch as cut
    and only then applies its diff onto the release head with
    ``git merge-tree``; sibling fixes land on the same release branch in
    parallel, so the lint judged a stale tree — a red a sibling had
    already fixed failed this land, and a real conflict surfaced only
    after the whole gate ran. With the head merged in first, the lint
    sees the fix on top of the current release and a conflict is the
    builder's to resolve, briefed with the right base. Ship takes the
    landed commit's diff from the newer merge-base, so the land is still
    only the fix.

    ``onto == "main"`` is the merge-back resolver mode (gr754677, the
    todo's ``meta.merge_back_resolver``). Ship squashes the branch at
    its merge-base with main and rebases that squash onto
    ``origin/main``; a branch that carries a merge resolution made
    against an older main replays it as a diff vs the old base and
    re-conflicts wherever main moved. Merging current main in first
    makes main the merge-base, so the squash's diff is exactly the
    resolution still needed and the rebase applies it onto its own
    base. ``mirror``/``main_tip`` point the sync at the same main
    snapshot ship will fetch: the launch's own mirror dir (a ``git
    fetch`` of ``refs/heads/main`` from a local path instead of
    ``_fetch_onto``) and its recorded tip sha, which replaces
    ``origin/<onto>`` as the ref merged. In resolver mode a skip cannot
    launch — ship's rebase would re-conflict the resolution — so a
    conflict fails as an ordinary red re-briefing the builder to merge
    ``origin/main``, while every non-conflict skip (fetch failed, git
    unanswered, unreadable ancestry, a dirty tree, a non-conflict merge
    failure) is infra: the land fails attempt-free (``red_class``
    ``"resolver-sync"``) and the tick re-mints it. ``"already current"``
    counts as :data:`SYNC_MERGED`: an up-to-date resolver squashes with
    main as its merge-base either way.

    Skips — launching as before, for a release fix — when the fetch
    fails (ship reports the network itself), the tree is dirty, git
    cannot answer, or the merge fails without a conflict (an identity
    or an untracked-file refusal; aborted; a merge that timed out is
    aborted too, so ship never gets a half-merged tree).
    :data:`SYNC_FAILED` after failing the land on a conflict (tree
    restored by ``merge --abort``), :data:`SYNC_MERGED` when the head
    was merged in, else :data:`SYNC_LEFT`. What happened lands on the
    job's ``meta.release_sync`` and a job event."""
    # For a merge-back resolver, integrate against the same snapshot ship
    # will fetch. With main already an ancestor, ship's squash uses main
    # as its parent and its initial rebase has no commits to replay.
    resolver = onto == "main"
    note = ""
    outcome = SYNC_LEFT
    merging = False
    try:
        fetched = (
            _git(["fetch", "--quiet", str(mirror), "refs/heads/main"], tree).returncode
            == 0
            if mirror is not None
            else _fetch_onto(tree, onto)
        )
        if not fetched:
            note = "skipped: fetch failed"
        else:
            ref = main_tip or f"origin/{onto}"
            anc = _git(["merge-base", "--is-ancestor", ref, "HEAD"], tree).returncode
            dirty = _git(["status", "--porcelain", "--untracked-files=no"], tree)
            if anc == 0:
                note = "already current"
                if resolver:
                    outcome = SYNC_MERGED
            elif anc != 1:
                note = "skipped: ancestry unreadable"
            elif dirty.returncode != 0 or dirty.stdout.strip():
                note = "skipped: dirty tree"
            else:
                tip = (
                    (_git(["rev-parse", "--verify", "--quiet", ref], tree).stdout or "")
                    .strip()
                    .lower()
                )
                want = (_admitted_head(ctx) or "").strip().lower()
                # round 7a-2 (a): merge only a VERIFIED tip — the launch's
                # mirror tip, else what GitHub's oracle serves for <onto> —
                # into a HEAD that is exactly the admitted commit
                verified = (
                    tip == (main_tip or "").lower()
                    if main_tip
                    else _oracle_tip(onto) == tip
                )
                if not _SHA.fullmatch(tip) or not verified:
                    note = f"skipped: {onto}'s tip {tip[:12] or '?'} is not verified"
                    raise _SyncSkip(note)
                if not _SHA.fullmatch(want) or _head_of(tree).lower() != want:
                    note = "skipped: HEAD is not the admitted commit"
                    raise _SyncSkip(note)
                merging = True
                merge = _git([*_SYNC_IDENTITY, "merge", "--no-edit", tip], tree)
                merging = False
                if merge.returncode == 0:
                    note = f"synced onto {tip[:12]}"
                    outcome = SYNC_MERGED
                    # rule (iii): the lander's own merge commit is the new
                    # admission ONLY when its parents are exactly the
                    # admitted commit and the tip it merged
                    if not _readmit_lander_merge(ctx, tree, tip):
                        note += "; the merge is not the admitted commit + that tip"
                        outcome = SYNC_LEFT
                else:
                    names = _git(["diff", "--name-only", "--diff-filter=U"], tree)
                    paths = [p.strip() for p in names.stdout.splitlines() if p.strip()]
                    _git(["merge", "--abort"], tree)
                    if paths:
                        _release_sync_conflict(ctx, todo_id, lane, onto, paths)
                        return SYNC_FAILED
                    detail = (merge.stderr or merge.stdout or "").strip()
                    note = f"skipped: merge failed ({detail[:120]})"
    except _SyncSkip as skip:
        note = str(skip)
    except (OSError, subprocess.TimeoutExpired) as exc:
        note = f"skipped: git did not answer ({type(exc).__name__})"
        if merging:
            try:
                _git(["merge", "--abort"], tree)
            except (OSError, subprocess.TimeoutExpired):
                note += "; merge --abort did not answer either"
    ctx.set_meta(release_sync=note)
    ctx.append_chunk("job_event", f"land_slice: release sync onto {onto}: {note}")
    if resolver and outcome == SYNC_LEFT:
        _fail(
            ctx,
            todo_id,
            lane,
            f"could not sync merge-back resolver onto main ({note})",
            handoff=(f"land FAILED: could not sync the resolver onto main ({note})."),
            # A non-conflict sync failure is infra, not the work —
            # re-mint the land, never a builder (gr754677 review). Only
            # a real conflict (``_release_sync_conflict``) burns an
            # attempt.
            attempt_free="resolver-sync",
            folder=FOLDER_DROP,
        )
        return SYNC_FAILED
    return outcome


class _SyncSkip(Exception):
    """A release/resolver sync skip with its note (round 7a-2)."""


def _oracle_tip(onto: str) -> str:
    """What GitHub serves for ``refs/heads/<onto>`` (the
    :func:`~precis.workers.factory_git_mirror.ls_remote` oracle: a non-repo
    cwd no on-disk config can redirect), lowercase, else ``""``."""
    try:
        url = _github_url(_rs.slice_root())
        if url is None:
            return ""
        got = _factory_git_mirror.ls_remote(
            url, (onto,), env=_factory_git.git_auth_env(base=land_env())
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return ""
    return str((got or {}).get(onto) or "").strip().lower()


def _readmit_lander_merge(ctx: Any, tree: Path, tip: str) -> bool:
    """Rule (iii) for :func:`_sync_release`'s own merge (round 7a-2 a): the
    admission moves to the commit the LANDER just made only when ONE
    immutable read of it (``git show -s --format=%H %T %P``) proves it is
    exactly the integration of the admitted commit and the verified tip:
    its COMPLETE parent list is ``[admitted, tip]`` (an octopus merge, a
    third parent, refuses), and its tree is the tree ``git merge-tree
    --write-tree admitted tip`` computes. The result sha recorded is the
    one that read named; anything else keeps the old admission, and the
    bind then refuses the moved HEAD."""
    want = (_admitted_head(ctx) or "").strip().lower()
    tip = tip.strip().lower()
    if not (_SHA.fullmatch(want) and _SHA.fullmatch(tip)):
        return False
    shown = _git(["show", "-s", "--format=%H %T %P", "HEAD"], tree)
    fields = (shown.stdout or "").split() if shown.returncode == 0 else []
    if len(fields) < 3:
        return False
    result, tree_id, parents = fields[0].lower(), fields[1].lower(), fields[2:]
    if not _SHA.fullmatch(result) or [p.lower() for p in parents] != [want, tip]:
        return False
    expect = _git(["merge-tree", "--write-tree", want, tip], tree)
    expected_tree = (
        (expect.stdout or "").splitlines()[0].strip().lower()
        if expect.returncode == 0 and expect.stdout
        else ""
    )
    if not _SHA.fullmatch(expected_tree) or expected_tree != tree_id:
        return False
    _record_admission(ctx, result, f"lander merge of {tip} into {want}")
    return True


def _release_sync_conflict(
    ctx: Any, todo_id: int, lane: Any, onto: str, paths: list[str]
) -> None:
    """Fail the land for a conflict merging ``origin/<onto>`` into the
    branch: an ordinary red (an attempt), the handoff naming the paths
    and the right base. For a release fix that base is the release —
    never ``origin/main`` and never a rebase of pushed commits. For a
    merge-back resolver (``onto == "main"``, gr754677) a merge of
    ``origin/main`` is exactly what ran, so the handoff says to merge
    ``origin/main`` into the slice again, keeping both main's newer work
    and the release fixes."""
    listed = ", ".join(paths)
    ctx.set_meta(release_sync=f"conflict in {listed}")
    if onto == "main":
        _fail(
            ctx,
            todo_id,
            lane,
            f"merge-back resolver conflicts with moved main in {listed}",
            handoff=(
                f"land FAILED: merging origin/main into the resolver conflicts "
                f"in {listed}. Merge origin/main into the slice, preserve both "
                "main's newer changes and the release fixes, then commit "
                "the resolution and hand off again."
            ),
            folder=FOLDER_DROP,
        )
        return
    _fail(
        ctx,
        todo_id,
        lane,
        f"{RELEASE_SYNC_CONFLICT_MARK}: merging origin/{onto} into the branch "
        f"conflicts in {listed}",
        handoff=(
            f"land FAILED: {onto} moved since this branch was cut; merging "
            f"origin/{onto} into the branch conflicts in {listed}. Merge "
            f"origin/{onto} into the branch (never origin/main, never a "
            "rebase of pushed commits), resolve those paths keeping the "
            "release's side for anything this fix does not need to change, "
            "commit, and hand off again. Nothing was pushed."
        ),
        folder=FOLDER_DROP,
    )


def _release_test_land_disposition(
    store: Any, todo_id: int
) -> tuple[bool, release_test_fixes.Carried | None]:
    plan = _plan_tag(store, todo_id)
    if plan is None or getattr(store, "pool", None) is None:
        return False, None
    return release_test_fixes.plan_disposition(store, int(plan[5:]))


def _finish_release_test_land(
    ctx: Any,
    todo_id: int,
    lane: Any,
    pending: bool,
    fix: release_test_fixes.Carried | None,
) -> bool:
    if fix is not None:
        _rs._append_comment(ctx.store, todo_id, f"carried: {fix.note}")
        _rs._stamp_todo(ctx.store, todo_id, {PENDING_LAND_KEY: None})
        _close_todo(ctx.store, todo_id)
        _drop_land_folder(ctx, todo_id)
        ctx.append_chunk("job_summary", f"land_slice td{todo_id}: {fix.note}")
        ctx.set_status("succeeded")
        return True
    if pending:
        why = "release test fix is waiting for merge-back"
        _fail(
            ctx,
            todo_id,
            lane,
            why,
            handoff=f"land deferred: {why}.",
            attempt_free="release-test-fix",
            folder=FOLDER_KEEP,
        )
    return pending


def _launch_ship(
    ctx: Any,
    tree: Path,
    flag: str,
    subject: str,
    *,
    carry: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Launch ``scripts/ship <flag> <subject>`` detached in ``tree`` and
    return the fresh handle (``flag`` kept in it so :func:`poll` can relaunch;
    ``main_refusals`` / ``last_refusal`` copied from ``carry``). A live ship
    this same slice already launched returns an adopted handle instead —
    :func:`poll` then drives its exit file like a relaunch's. ``None`` after
    driving the job terminal: the launch itself failed, a foreign or
    orphaned holder owns the worktree (retryable), the branch's work is
    already on origin/main, or an ``index.lock`` never freed. A watch-only
    takeover returns a parked handle before any preflight or launch; it keeps
    the requested flag and the existing wall deadline for the next poll."""
    if compute_launch.blocked():
        watch_park = dict(carry or {})
        for key in ("pid", "pgid", "boot_id", "start_time", "ps_identity", "verify"):
            watch_park.pop(key, None)
        watch_park.update(
            worktree=str(tree),
            flag=flag,
            subject=subject,
            not_before=_now().strftime(_TS_FMT),
        )
        ctx.set_meta(compute_handle=watch_park, compute_handle_released=False)
        return watch_park
    params = (ctx.meta or {}).get("params") or {}
    todo_id = int(params.get("todo_id") or 0)
    lane = params.get("lane")
    number = _pr_param(params)
    branch = str(
        params.get("branch")
        or (f"slice/pr-{number}" if number is not None else _rs.slice_branch(todo_id))
    )
    # the parked/deferred handles name no files yet: a launch mints its own
    # run dir outside the tree (rule i)
    log_path: Path | str = ""
    exit_path: Path | str = ""
    # release-train T1: a release fix lands onto its release branch —
    # read from the todo on every launch, so a relaunch lands the same
    # place the first launch did.
    onto = land_target(ctx.store, params, todo_id)
    if onto is not None:
        closed = _release_closed(ctx.store, todo_id, onto)
        if closed is not None:
            # ship's own round lock is this host's checkout, not the deploy
            # owner's: the plan's record is the deploy's view (T1 review).
            ctx.set_meta(land_again_cap=True)
            _fail(
                ctx,
                todo_id,
                lane,
                f"{onto} takes no more fixes: {closed}",
                handoff=(
                    f"land REFUSED: {closed}, so a fix landing on {onto} now "
                    "would not ship with it. Nothing was pushed; the work stays "
                    "in the hub. A coordinator call: land it on main, or onto "
                    "the next release once it is cut."
                ),
                attempt_free="release-deployed",
                # before the land lock is taken: look for a ship as usual
                folder=FOLDER_PROBE,
            )
            return None
    # gr650484 — serialize ships before anything else touches the tree.
    # Our flock comes first because its stamp carries the slice's
    # identity: held by a live pid behind our own stamp means this
    # slice's ship is already running — adopt it so its land record is
    # still written; held by anything else (a foreign stamp, a dead
    # stamped pid whose orphan descendants pin the fd, a live ship's
    # lockdir) fails retryable, never succeeded-without-record. The fd
    # we hold rides into the launched ship so the lock outlives this
    # worker if it dies mid-land. Then the cheap outs: already-on-main
    # finishes green, a stale index.lock is reaped, a live one is
    # waited on and then fails retryable.
    gitdir = _worktree_gitdir(tree)
    lock_fd: int | None = None
    ship_fd: int | None = None
    try:
        if gitdir is None:
            ctx.append_chunk(
                "job_event",
                "land_slice: worktree gitdir unresolved — the land lock, "
                "already-landed and index.lock checks are skipped; "
                "ship's own worktree lock still serialises",
            )
        else:
            lock_dir, lock_name = _land_lock_where(tree, todo_id, gitdir) or (
                gitdir,
                LAND_LOCK_FILE,
            )
            held, lock_fd, detail = _try_land_lock(lock_dir, lock_name)
            if held:
                busy = _classify_land_lock(
                    lock_dir,
                    todo_id,
                    branch,
                    detail,
                    name=lock_name,
                    tree=tree if _land_clone(tree) else None,
                )
                if busy["kind"] == "mine":
                    return _adopt_ship(
                        ctx, tree, todo_id, busy, subject=subject, flag=flag
                    )
                _land_busy(ctx, todo_id, lane, busy["why"])
                return None
            if lock_fd is None:
                ctx.append_chunk(
                    "job_event",
                    f"land_slice: land lock unavailable ({detail}) — "
                    "proceeding; ship's own worktree lock still serialises",
                )
            else:
                # td652194: no pid until ship's exists — the worker's own
                # would read as "mine" to a second land in this window,
                # and its adopted handle's kill would signal the worker.
                _stamp_lock_holder(
                    lock_fd, None, todo_id, branch, subject, flag, tree=str(tree)
                )
            holder = _ship_lock_holder(gitdir)
            if holder is not None:
                _land_busy(
                    ctx,
                    todo_id,
                    lane,
                    "a ship is already running in this worktree (its "
                    f"lockdir names live pid {holder})",
                )
                return None
            if _finish_if_landed(ctx, tree, params, subject, onto):
                return None
            if not _clear_index_locks(ctx, gitdir, tree, todo_id, lane):
                return None
        if onto is None and number is None:
            pending, fix = _release_test_land_disposition(ctx.store, todo_id)
            if _finish_release_test_land(ctx, todo_id, lane, pending, fix):
                return None
        # gr738762: a release fix is merged up to the release head here,
        # under the land lock and past the index.lock reap, so the first
        # launch and every relaunch (all go through this function) lint
        # the fix on top of the current release.
        if onto is not None:
            synced = _sync_release(ctx, tree, onto, todo_id, lane)
            if synced == SYNC_FAILED:
                return None
            # A sibling may have landed this very change: the merge makes
            # the tree identical to the release head, which ship's
            # onto-preflight refuses as "nothing to release" (a red), so
            # the already-landed proof runs again on the merged tree.
            if synced == SYNC_MERGED and _finish_if_landed(
                ctx, tree, params, subject, onto
            ):
                return None
        # round 7a-2 (e), rule (iv): a land never sweeps OTHER lands' stacks
        # (enumerating siblings is pruning, the land-env-prune lane's job)
        # gr659929 (review td660513): ship's gates run the branch's own
        # scripts host-side, so ship's tree holds NO credential — not the
        # token in the env, not GH_TOKEN, not a token fd a gate child
        # could pread, and no helper it can make answer. The lander keeps
        # a bare mirror of the land refs in the main checkout's scratch
        # (:mod:`precis.workers.factory_git_mirror`), THIS launch's own
        # directory — a sibling land's populate can never refresh away
        # an unsynced squash. Populate runs BEFORE the drift probe: the
        # probe's helper is sourced from the verified main tip the
        # populate fetched and oracle-checked — never branch code under
        # the token (review finding 1). Every populate call goes through
        # the trusted boundary (fresh ops gitdir, hooks off, no
        # system/global config) because the mirror and the checkout are
        # adversary-writable (review finding 2).
        ship_env = {**land_env(), **_host_state_env(tree)}
        notify_held = _carries_pin(ctx.store, todo_id) or _holds_notify(
            ctx.store, todo_id
        )
        if notify_held:
            # td659522 F7: ship's land_notify would close a pin-bump node
            # on the land; it stays open for the gate image wait, so the
            # notify marks are held as for a mirrored land and the lander
            # writes them itself (``notify_deferred``, ``_record_land``).
            # The same for a todo-build plan, whose source todo must not
            # close at the land.
            ship_env["PRECIS_LAND_NOTIFY"] = "0"
            ship_env["PRECIS_GRIPE_NOTE"] = "0"
        token = _factory_git.factory_git_token()
        mirror: Path | None = None
        url: str | None = None
        mirror_tips: dict[str, str] | None = None
        if token:
            try:
                root = _rs.slice_root()
                mirror = _factory_git_mirror.mirror_dir(root, f"td{todo_id}")
                url = _github_url(root)
                if url is None:
                    raise RuntimeError(
                        "the factory checkout names no trusted origin url"
                    )
                populate_why: list[str] = []
                try:
                    mirror_tips = _factory_git_mirror.populate(
                        mirror,
                        _factory_git_mirror.cache_dir(root),
                        url,
                        onto,
                        env=_factory_git.git_auth_env(base=land_env()),
                        why=populate_why,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise _MirrorRefreshError(
                        "mirror refresh: " + _factory_git_mirror.refresh_error(exc)
                    ) from None
                if mirror_tips is None:
                    raise _MirrorRefreshError(
                        "the factory git mirror could not be refreshed from origin"
                        + (f" ({populate_why[-1]})" if populate_why else "")
                    )
            except Exception as exc:
                log.warning(
                    "land_slice: mirror populate for td%d failed",
                    todo_id,
                    exc_info=True,
                )
                _fail(
                    ctx,
                    todo_id,
                    params.get("lane"),
                    f"ship launch failed: {exc}",
                    handoff=f"land FAILED: scripts/ship did not start ({exc}).",
                    # A mirror refresh failure is infra (network), not the
                    # work: re-mint the land attempt-free (gr730461).
                    attempt_free=(
                        "mirror-refresh"
                        if isinstance(exc, _MirrorRefreshError)
                        else None
                    ),
                    folder=FOLDER_DROP,
                )
                return None
        else:
            # No credential resolves this launch — ship pushes origin
            # directly (and, under the gr8888659 scrub, with no host
            # credential, so the push is refused), and poll must not read it as
            # mirrored: drop every record an earlier token-bearing
            # attempt may have left — the launch files AND the durable
            # stamp on the todo (review td660513, second pass).
            try:
                _factory_git_mirror.drop_launch(_rs.slice_root(), f"td{todo_id}")
            except Exception:
                pass
            try:
                _rs._stamp_todo(ctx.store, todo_id, {FACTORY_MIRROR_KEY: None})
            except Exception:
                pass
        if onto is None and number is None and todo_id:
            todo = _rs._todo_ref(ctx.store, todo_id)
            if (
                todo is not None
                and (todo.meta or {}).get("merge_back_resolver")
                and _sync_release(
                    ctx,
                    tree,
                    "main",
                    todo_id,
                    lane,
                    mirror=mirror,
                    main_tip=(mirror_tips or {}).get("main"),
                )
                == SYNC_FAILED
            ):
                return None
        # A release fix skips main's drift probe: ship's release lane
        # skips its drift guard too — the release push runs its own CI.
        pre: dict[str, Any] = (
            {"ran": False, "rc": None, "age": "", "diag": ""}
            if onto
            else _drift_preflight(
                tree, mirror=mirror, main_tip=(mirror_tips or {}).get("main")
            )
        )
        if _gate_unknown(pre):
            # Fail closed: the lander's identity cannot see main's gate, so do not
            # let ship's "unknown never refuses" carry an unattended land. Park
            # under the same backoff and cap as a main-side refusal.
            parked: dict[str, Any] = {
                "worktree": str(tree),
                "log": str(log_path),
                "exit_file": str(exit_path),
                "subject": subject,
                "flag": flag,
            }
            for key in (
                "main_refusals",
                "last_refusal",
                "gate_kills",
                "release_busy",
                "raced_after_green",
            ):
                if carry is not None and key in carry:
                    parked[key] = carry[key]
            refusals = int(parked.get("main_refusals") or 0) + 1
            if refusals > MAX_MAIN_REFUSALS:
                branch = str(params.get("branch") or _rs.slice_branch(todo_id))
                reason, handoff = _blocked_handoff(branch, refusals, UNKNOWN_GATE_CROSS)
                ctx.append_chunk(
                    "job_summary",
                    f"land_slice td{todo_id}: BLOCKED — {UNKNOWN_GATE_CROSS}\n"
                    f"drift probe (lander identity): {pre['diag']}",
                )
                _fail(
                    ctx,
                    todo_id,
                    params.get("lane"),
                    reason,
                    handoff=handoff,
                    folder=FOLDER_DROP,
                )
                return None
            _defer_to_main(ctx, parked, UNKNOWN_GATE_CROSS, refusals, probe=pre["diag"])
            return parked
        if pre.get("ran"):
            # What the lander's identity saw before ship ran: a verdict's age or
            # the helper's own "none" — on the job even when the land goes on
            # (jo550940 launched nine times and never recorded which).
            ctx.append_chunk(
                "job_event",
                f"land_slice: drift preflight (lander identity): age="
                f"{pre.get('age') or '-'}; {pre.get('diag')}",
            )
        # Dup the lock fd to a high number for the child: a low fd is
        # what scripts and shells shuffle (scripts/lib/round-lock.sh
        # uses fd 9), and a descendant closing or reusing it would drop
        # the flock early. F_DUPFD floor 100, the plain fd as fallback.
        if lock_fd is not None:
            try:
                import fcntl

                ship_fd = fcntl.fcntl(lock_fd, fcntl.F_DUPFD, 100)
            except (ImportError, OSError):
                ship_fd = lock_fd
        # The credential broker the mirror replaced failed the review:
        # its depth-authorized socket asks could not tell ship's own git
        # calls from a gate child's ``git credential fill`` (same depth,
        # same env, forgeable argv), and the broker itself launched with
        # ``python -m`` from the slice tree, where a branch-added root
        # ``precis/__init__.py`` shadowed the trusted package and read the
        # token fd.
        try:
            if mirror_tips is not None and mirror is not None and url is not None:
                # The launch tips persist NEXT TO the mirror, under the
                # main checkout's scratch — never this tree's own
                # scratch/, which is branch-writable: a second land that
                # ADOPTS this running ship (gr650484) rebuilds its handle
                # from the lock stamp without them, and a missing
                # tree-side record once let poll read "no mirror" and
                # record the mirror-only squash as landed (review
                # td660513). A record that cannot be written fails the
                # launch instead.
                if not _factory_git_mirror.write_launch_tips(
                    root, f"td{todo_id}", mirror_tips
                ):
                    raise RuntimeError(
                        "the mirror launch record could not be persisted"
                    )
                # And its durable half — on the todo's meta, out of every
                # same-uid-writable file's reach: the launch record and
                # the mirror itself can both be deleted by the gate code
                # ship runs, and an adopted handle must still read this
                # launch as mirrored (review td660513, second pass). A
                # stamp that cannot be written fails the launch like the
                # launch record's.
                try:
                    _rs._stamp_todo(ctx.store, todo_id, {FACTORY_MIRROR_KEY: True})
                except Exception as exc:
                    raise RuntimeError(
                        "the mirror-mode record could not be persisted"
                    ) from exc
                ship_env = _factory_git_mirror.mirror_ship_env(mirror, ship_env, url)
                # Ship's post-land effects are premature before the origin
                # sync verifies the pushed sha (review finding 4): its
                # land_notify todo/gripe marks and gripe-note are held —
                # the lander posts them itself once the push lands —
                # the shared-dir refs it advanced are repaired on a
                # failed or deferred sync, and the local-main advance is
                # refused outright (second pass: a best-effort rewind
                # cannot cover a crashed worker or a blind GitHub, so the
                # effect may not happen until publication verifies): a
                # PATH-leading git shim turns ship's ``_sync_local_main``
                # shapes down, and the lander replays the fast-forward
                # itself after the sync.
                ship_env["PRECIS_LAND_NOTIFY"] = "0"
                ship_env["PRECIS_GRIPE_NOTE"] = "0"
                shim = _factory_git_mirror.ship_git_shim(mirror)
                if shim is None:
                    raise RuntimeError("the ship git shim could not be written")
                ship_env["PATH"] = (
                    str(shim) + os.pathsep + (ship_env.get("PATH") or os.defpath)
                )
            target = onto or "main"
            if mirror is not None and mirror_tips is not None:
                base = mirror_tips.get(target)
                if (
                    base
                    and _git(
                        ["fetch", "--quiet", str(mirror), f"refs/heads/{target}"],
                        tree,
                    ).returncode
                    != 0
                ):
                    raise RuntimeError(f"could not fetch the test base {base}")
            else:
                base = _land_base(tree, onto)
            if not base:
                raise RuntimeError(f"could not read the test base for {target}")
            # gr8888659: every relaunch passes the harness rule again —
            # refused when the diff touches it, else the tree's copy is
            # pinned before the test step and again before ship runs it.
            if not _harness_gate(ctx, tree, base, "HEAD", todo_id, lane):
                return None
            # Round 6: the environment is bound to the admitted commit (a
            # fresh worker re-binds: the ready one for that sha, or a new
            # sync) before any child starts.
            if _bind_land_env(ctx, tree, todo_id, lane, _admitted_head(ctx)) is None:
                return None
            if _materialize_main_harness(tree, base) is None and flag == "--quick":
                ctx.append_chunk(
                    "job_event",
                    "land_slice: no main harness checkout for this base — the "
                    "test step runs the tree's pinned copy",
                )
            if flag == "--quick":
                tested = _git(["rev-parse", "HEAD"], tree).stdout.strip()
                untracked = _untracked(tree) or frozenset()
                if not quick_test_step(ctx, tree, base, todo_id, lane):
                    return None
                if not _tree_gate(ctx, tree, tested, todo_id, lane, untracked):
                    return None
                if not _harness_gate(ctx, tree, base, "HEAD", todo_id, lane):
                    return None
            # A parked relaunch (``carry``) has no submit intent: it mints a run
            # dir of its own, so a ship whose handle was never saved can be
            # found by the host sweep like any other launch's.
            # Rule (i), round 7: EVERY launch's log, exit file and records
            # live in a run dir of the lander's own (``<ops>/td<id>/<run>``),
            # never in the tree — no in-tree log, symlink or exit file.
            attempt_dir = _rs._launch_attempt_dir(ctx, todo_id)
            exit_path = attempt_dir / "exit"
            log_path = (attempt_dir / "log").absolute()
            # The deadline rides the handle (gr647913): ``started_at`` + the wall
            # — the clock stamps share the ``_now()`` seam so a worker restart's
            # re-adoption resumes the job's own count instead of restarting the
            # wall at the re-adopt poll.
            launched = _now()
            handle: dict[str, Any] = {
                "worktree": str(tree),
                "log": str(log_path),
                "exit_file": str(exit_path),
                "subject": subject,
                "flag": flag,
                "started_at": launched.strftime(_TS_FMT),
                "deadline": launched.timestamp() + wall_seconds(),
            }
            if notify_held:
                # The launch's own decision, so poll defers the notify
                # marks whenever ship ran with them held — a store error
                # at launch must not be re-read as "not held" at poll.
                handle["notify_held"] = True
            if mirror_tips is not None:
                # The sync's CAS basis (GitHub's tips at launch). Adopted
                # handles rebuild without it; poll falls back to the launch
                # record beside the mirror
                # (:func:`factory_git_mirror.read_launch_tips`).
                handle["factory_mirror_tips"] = mirror_tips
            for key in (
                "main_refusals",
                "last_refusal",
                "gate_kills",
                "release_busy",
                "fell_back_full",
                "raced_after_green",
            ):
                if carry is not None and key in carry:
                    handle[key] = carry[key]
            if attempt_dir is not None:
                _rs._write_launch_record(attempt_dir / "baseline", handle)
            # ``subject`` is ship's explicit message, a subject alone: the
            # builder commits' trailers (attribution, and the Change-Set:/
            # Requires: pairings a release cut honours, gr687874) reach the
            # squash through ship's branch-trailer carriage
            # (scripts/lib/ship-subject.sh::ship_branch_attr_trailers).
            pid = run_gate_as(
                "launch",
                [ship_bin(tree), flag, *(("--onto", onto) if onto else ()), subject],
                cwd=tree,
                log=log_path,
                exit_file=exit_path,
                # The slice host's service account has no credential of
                # its own (td543734) — with a factory token resolvable the
                # factory token never reaches this env: ship's git traffic
                # to the real origin URL is rewritten to the lander's
                # mirror, populated and synced under the credential by
                # the lander alone. With no token resolvable the rewrite
                # is absent, and since gr8888659 the scrubbed env leaves
                # ship no host credential either: its push is refused.
                # UV_PYTHON pins ship's `uv run` steps to the
                # worker's Python line:
                # with no .venv in a slice tree uv takes the newest
                # interpreter satisfying
                # requires-python — Homebrew 3.15 on the agent host, for which
                # rdkit has no wheel, so the frozen sync fails and
                # gen-devin-hooks' check reads as "stale" (jo551780
                # event 6).
                env={
                    **ship_env,
                    "PRECIS_SHIP_VERBOSE": "1",
                    "UV_PYTHON": ship_python(),
                    # Cap the checked run's xdist workers (gr567471): ship's
                    # checked gate runs `pytest -n ${PRECIS_GATE_N:-6}` itself,
                    # not scripts/test, so both names carry the count.
                    "PRECIS_GATE_N": test_nproc(),
                    "PRECIS_TEST_NPROC": test_nproc(),
                    # Bound the land's share of the shared gate semaphore
                    # (td599058): without it gate-slot.sh derives up to 6
                    # slots and a land wave can take the whole VM.
                    "PRECIS_GATE_SLOTS": land_gate_slots(),
                    # gr8888659: ship's gate stack comes from the pinned
                    # harness copy (:func:`_pin_harness`), by name, and its
                    # bind gate mounts the tree read-only (src/, tests/
                    # writable for ruff's fixes) — set, not inherited.
                    "PRECIS_COMPOSE": str(_ship_compose(tree)),
                    "PRECIS_TREE_RO": "1",
                    # gr8888664: the landed commit is the reviewed tree byte
                    # for byte — a gate that would need a ruff fix refuses
                    # the land, nothing is amended.
                    "PRECIS_SHIP_NO_AUTOFIX": "1",
                },
                # The land flock rides into the ship process, so the lock
                # is held for the run's whole life — a second land_slice
                # finds it held even after this worker dies (gr650484).
                # Nothing else rides pass_fds: the credential never does.
                pass_fds=tuple(fd for fd in (ship_fd,) if fd is not None),
                # The claim measures the worker. Reserve the gate's own
                # footprint here so spawn names the ship's PGID on its holds.
                store=ctx.store,
                work_class="land",
                pid_file=attempt_dir / "pid" if attempt_dir is not None else None,
                job_id=ctx.ref_id,
            )
        except admission.Refused as exc:
            # The host cannot fit the gate right now — the wait shape of
            # _land_busy, not the red path: attempt-free, so the tick
            # re-mints the land when capacity returns (review td702053).
            ctx.append_chunk(
                "job_summary",
                f"land_slice td{todo_id}: ship launch deferred — host at "
                f"capacity ({exc}); no ship launched",
            )
            _fail(
                ctx,
                todo_id,
                params.get("lane"),
                f"ship launch deferred: {exc}",
                handoff=(
                    "land DEFERRED (not red): the worker host could not "
                    "admit the gate's footprint just now. The tick "
                    "re-mints the land attempt-free once capacity frees."
                ),
                attempt_free=ADMISSION_RED_CLASS,
                folder=FOLDER_DROP,
            )
            return None
        except Exception as exc:
            # A launch that raised may still have started a ship: the
            # folder is kept for the host sweep, which drops it once none is
            # behind it.
            log.warning("land_slice: launch for td%d failed", todo_id, exc_info=True)
            _fail(
                ctx,
                todo_id,
                params.get("lane"),
                f"ship launch failed: {exc}",
                handoff=f"land FAILED: scripts/ship did not start ({exc}).",
                folder=FOLDER_KEEP,
            )
            return None
        # The ship runs: nothing below may lose its handle.
        try:
            _stamp_lock_holder(
                lock_fd,
                pid,
                todo_id,
                branch,
                subject,
                flag,
                attempt_dir.name if attempt_dir is not None else "",
                str(tree),
            )
        except Exception:
            log.warning(
                "land_slice: lock stamp for td%d failed", todo_id, exc_info=True
            )
        _rs._record_launched_process(handle, pid, attempt_dir)
        return handle
    finally:
        # Our end of the land flock: the launched ship's inherited copy
        # of the dup'd fd keeps it held for the run's life; every
        # pre-launch return (busy, adopted, already-landed, deferred,
        # failed) releases it so the next land is not wedged by a dead
        # worker's lock. ``ship_fd`` must close here too — it shares the
        # flock's open file description, so a launch-time exception
        # leaving it open would pin the lock. No credential fd ever
        # reaches this close set: the token crossed to the mirror's git
        # calls as env wiring inside this worker only, and ship never
        # inherited any of it.
        for fd in {fd for fd in (lock_fd, ship_fd) if fd is not None}:
            try:
                os.close(fd)
            except OSError:
                pass


#: A pre-review launch's tips copy in the TREE's ``scratch/`` — kept as
#: a read-only fallback so a launch still running from before the record
#: moved beside the mirror can still sync. Branch-writable, so it is a
#: tips SOURCE only, never evidence a launch ran mirrored.
MIRROR_TIPS_FILE = "factory-mirror-tips.json"

#: Mirror mode's durable record — ``meta.factory_mirror`` on the todo,
#: stamped at a mirrored launch and cleared when the sync verifies its
#: squash on origin or a token-less launch supersedes it. The launch
#: tips file and the mirror's own directory under the main checkout's
#: ``scratch/`` are same-uid-writable by the gate code ship runs (see
#: :mod:`precis.workers.factory_git_mirror`), so deleting both must
#: never read as "no mirror": the todo's meta is the DB-resident
#: evidence an adopted handle's sync consults (review td660513, second
#: pass).
FACTORY_MIRROR_KEY = "factory_mirror"


def _read_mirror_tips(tree: Path) -> dict[str, str]:
    """The legacy in-tree launch-tips copy (:data:`MIRROR_TIPS_FILE`) is
    no longer read: rule (i), round 7 — lander state is never read back
    from a tree. Always ``{}``; the handle's tips and the mirror record
    beside the mirror are the sources."""
    del tree
    return {}


def _mirror_in_play(
    root: Path | None, todo_id: int, handle: dict[str, Any], store: Any
) -> bool:
    """Did this launch run mirrored — ship pushed the lander's mirror,
    not GitHub? The durable evidence is job-visible state gate code
    cannot reach: the handle's tips, or :data:`FACTORY_MIRROR_KEY` on
    the todo's meta — stamped at a mirrored launch, it survives the
    adoption that rebuilds a handle without them. The launch record and
    the mirror's own directory stay as evidence for a launch that
    predates the stamp, but they are same-uid-writable: their absence
    can no longer acquit a launch the durable record convicts (a
    deleted pair once read as "no mirror" and the adopted land recorded
    a mirror-only squash as landed — review td660513, second pass).
    Never the tree's scratch."""
    if isinstance(handle.get("factory_mirror_tips"), dict):
        return True
    if todo_id:
        ref = _rs._todo_ref(store, todo_id)
        if ref is not None and (ref.meta or {}).get(FACTORY_MIRROR_KEY):
            return True
    if root is None or not todo_id:
        return False
    launch_id = f"td{todo_id}"
    # read_launch_tips sets a corrupt record aside and answers None, so
    # the broken sibling it leaves is checked after it (gr762423).
    return (
        _factory_git_mirror.read_launch_tips(root, launch_id) is not None
        or _factory_git_mirror.mirror_dir(root, launch_id).exists()
        or _factory_git_mirror.has_broken_tips(root, launch_id)
    )


def _github_url(root: Path) -> str | None:
    """The real origin URL, read from the MAIN checkout (never a slice
    tree) — the mirror populate's fetch source and the sync's push
    destination."""
    return _factory_git_mirror.github_url(root, env=land_env())


def _github_repo_slug() -> str | None:
    """``owner/repo`` of the real origin (:func:`_github_url` of the main
    checkout), for ``GH_REPO`` — so gh never reads a tree's remotes; else
    ``None``."""
    try:
        url = _github_url(_rs.slice_root()) or ""
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
    m = re.search(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


#: Seconds a land defers after the mirror→origin sync loses the launch
#: tip's race (GitHub moved under the land): ship itself would have
#: retried in-lock immediately, so the backoff is minutes-short, not
#: main's 30 min verdict cadence (``PRECIS_LAND_MIRROR_SYNC_BACKOFF_S``
#: overrides).
MIRROR_SYNC_BACKOFF_S = 60


def mirror_sync_backoff_s() -> int:
    """The raced-sync deferral wait (never negative)."""
    try:
        n = int(
            os.environ.get("PRECIS_LAND_MIRROR_SYNC_BACKOFF_S", MIRROR_SYNC_BACKOFF_S)
        )
    except ValueError:
        return MIRROR_SYNC_BACKOFF_S
    return max(n, 0)


def _sync_to_origin(
    ctx: Any,
    handle: dict[str, Any],
    params: dict[str, Any],
    branch: str,
    *,
    expected_sha: str | None = None,
    onto: str | None = None,
) -> bool | None:
    """Ship pushed the mirror, not GitHub: place the refs it moved on the
    real origin before any land record is written. Every changed ref is
    pushed with a ``--force-with-lease`` on the tip GitHub held at launch
    (the ``factory_mirror_tips`` on the handle, else the launch record
    beside the mirror an adopted handle lacks), must equal
    ``expected_sha`` — the sha ship reported — and must descend from its
    launch tip, so a land that lost a race defers — ship re-runs against
    a fresh mirror — a "no land refs moved" mirror while ship claimed a
    sha is refused rather than recorded (review finding 3), and a land
    whose sync cannot reach GitHub defers too: the records may never
    name a sha origin does not hold. ``None`` = synced (or no mirror in
    play — no token at launch); ``False`` = deferred (the handle is
    parked, the meta set); ``True`` = the job is terminal (blocked past
    the cap, or failed)."""
    todo_id = int(params.get("todo_id") or 0)
    tree = Path(str(handle.get("worktree") or params.get("worktree") or ""))
    try:
        root: Path | None = _rs.slice_root()
    except Exception:
        root = None
    launch_id = f"td{todo_id}"
    raw_tips = handle.get("factory_mirror_tips")
    record = (
        _factory_git_mirror.read_launch_tips(root, launch_id)
        if root is not None
        else None
    )
    tips = raw_tips if isinstance(raw_tips, dict) and raw_tips else (record or {})
    if not tips:
        # No CAS basis. Either the launch was never mirrored — no token
        # resolved at launch, so ship pushed origin itself on the host's
        # credentials, as before — or its record is gone (a reap, a
        # deleted file). Mirror mode is judged on state the gate code
        # ship runs cannot touch (review td660513): the handle's tips,
        # FACTORY_MIRROR_KEY on the todo's meta — a green ship that ran
        # mirrored without a readable basis is refused, never recorded —
        # its squash lives only in the lander's mirror.
        if not _mirror_in_play(root, todo_id, handle, ctx.store):
            return None
        # A pre-review launch can still carry its basis in the tree's
        # scratch; a readable legacy copy recovers the sync, and an
        # absent or forged one is refused by the lease or the descent
        # check anyway.
        tips = _read_mirror_tips(tree)
        if not tips:
            ctx.record_failure(
                f"land_slice: ship of td{todo_id} exited green but the "
                "mirror launch record is unreadable; refusing to record "
                "a land that may not be on origin"
            )
            return True
    if onto is None and expected_sha and _pr_param(params) is None:
        # The release cut may have started since this main land launched.
        pending, fix = _release_test_land_disposition(ctx.store, todo_id)
        if pending or fix is not None:
            if not _land_clone(tree):
                repair_url = _github_url(root) if root is not None else None
                for note in _repair_origin_state(
                    ctx, tree, repair_url, tips, phantom_main=expected_sha
                ):
                    ctx.append_chunk("job_event", f"land_slice: {note}")
            return _finish_release_test_land(
                ctx, todo_id, params.get("lane"), pending, fix
            )
    outcome, detail = "error", "mirror state unreadable"
    mirror: Path | None = None
    url: str | None = None
    try:
        if root is None:
            raise RuntimeError("the factory checkout root is unreadable")
        mirror = _factory_git_mirror.mirror_dir(root, launch_id)
        url = _github_url(root)
        if url is None:
            raise RuntimeError("the factory checkout names no trusted origin url")
        # What ship claimed: the land target's pushed sha. A ref the
        # mirror saw moved without a claim — or a claimed land whose ref
        # never moved — is a refusal, not a record.
        expect = {onto or "main": expected_sha} if expected_sha else {}
        outcome, detail = _factory_git_mirror.sync(
            mirror,
            _factory_git_mirror.cache_dir(root),
            url,
            tips,
            expect=expect,
            env=_factory_git.git_auth_env(base=land_env()),
        )
    except Exception as exc:
        outcome, detail = "error", f"{type(exc).__name__}: {exc}"
    if outcome == "ok":
        ctx.append_chunk(
            "job_event", f"land_slice: factory mirror synced to origin ({detail})"
        )
        # The deferred local-main advance (review finding 4, second
        # pass): ship's own ``_sync_local_main`` was refused by the
        # launch's git shim; the lander replays it now that the push
        # verified, under the credential-free local env. Best-effort,
        # like ship's — never a land verdict.
        for note in _advance_local_main(tree, onto, expected_sha, tips):
            ctx.append_chunk("job_event", f"land_slice: {note}")
        if root is not None:
            # Verified on origin — the per-launch mirror and its launch
            # record are done (a relaunch repopulates both if one comes).
            _factory_git_mirror.drop_launch(root, launch_id)
        try:
            # And its durable half: the mirror-mode stamp on the todo.
            _rs._stamp_todo(ctx.store, todo_id, {FACTORY_MIRROR_KEY: None})
        except Exception:
            pass
        return None
    # Ship's post-land state already fanned out: the common git dir's
    # ``refs/remotes/origin/*`` show the mirror's refs and the primary's
    # local main may sit on the unpushed squash (review finding 4).
    # Repair both to what GitHub actually holds before the park.
    for note in _repair_origin_state(
        ctx,
        tree,
        url,
        tips,
        phantom_main=expected_sha if onto is None else None,
    ):
        ctx.append_chunk("job_event", f"land_slice: {note}")
    cross = (
        f"✖ factory mirror sync to origin refused: {detail}"
        if outcome == "raced"
        else f"✖ factory mirror sync to origin failed: {detail}"
    )
    refusals = int(handle.get("main_refusals") or 0) + 1
    if refusals <= MAX_MAIN_REFUSALS:
        rerun = "ship re-runs on a fresh mirror"
        fallback = raced_fallback_flag()
        if (
            fallback
            # "raced" only: the sync verified the ref ship moved against
            # the sha it reported and the launch tip, so the green gate is
            # read off state the branch's code cannot write. An "error"
            # outcome proves no such thing and keeps its flag.
            and outcome == "raced"
            and str(handle.get("flag") or _planned_flag(ctx.meta, params))
            == "--checked"
        ):
            # ``_relaunch_when_due`` reads the flag off the parked handle.
            handle["flag"] = fallback
            # Carried onto the fresh handle so the todo's receipt says the
            # land went quick after a green gate.
            handle["raced_after_green"] = True
            rerun = (
                "the checked gate was green, so ship re-runs --quick on a "
                "fresh mirror (the release gate runs the suite)"
            )
        ctx.append_chunk(
            "job_event",
            "land_slice: ship pushed the mirror but the origin sync did not "
            f"stick ({detail}) — deferring; {rerun}",
        )
        return _defer_to_main(
            ctx, handle, cross, refusals, backoff_s=mirror_sync_backoff_s()
        )
    reason, handoff = _blocked_handoff(branch, refusals, cross, "main")
    ctx.append_chunk("job_summary", f"land_slice td{todo_id}: RED — {cross}")
    _fail(ctx, todo_id, params.get("lane"), reason, handoff=handoff)
    return True


def _repair_origin_state(
    ctx: Any,
    tree: Path,
    url: str | None,
    tips: dict[str, str],
    *,
    phantom_main: str | None,
) -> list[str]:
    """Rollback notes for ship's post-land shared state after a sync that
    did NOT place it on origin (review td660513 finding 4): a linked
    worktree shares the main checkout's common git dir, so ship's pushes
    moved ``refs/remotes/origin/*`` for every worktree — and a ship that
    slipped its git shim (an adopted launch from before the shim, or a
    branch that called real git itself) may still have fast-forwarded
    the primary's ``main`` to a squash only the mirror holds.
    :func:`factory_git_mirror.repair_origin` resets the tracking refs to
    GitHub's real tips and rewinds the phantom main under the same
    trusted boundary as the sync. A land's clone (gr741695) has a git dir
    of its own (``<clone>/.git``): the repair runs there, which is what
    the relaunch in the same clone reads — nothing outside it was ever
    moved. Best-effort; never raises."""
    if url is None:
        return [
            "origin repair: no trusted origin url — shared refs left for the relaunch"
        ]
    try:
        gitdir = _worktree_gitdir(tree)
        common = _git_common_dir(gitdir, tree) if gitdir else None
    except Exception:
        gitdir = common = None
    if gitdir is None:
        return ["origin repair: could not resolve the shared git dir"]
    # A primary checkout's own gitdir IS the shared dir — the repair's
    # `git -C` calls resolve their common dir either way.
    common = common or gitdir
    try:
        return _factory_git_mirror.repair_origin(
            common,
            url,
            tuple(tips),
            phantom_main=phantom_main,
            env=_factory_git.git_auth_env(base=land_env()),
        )
    except Exception as exc:
        return [f"origin repair raised ({type(exc).__name__}: {exc})"]


def _advance_local_main(
    tree: Path,
    onto: str | None,
    expected_sha: str | None,
    tips: dict[str, str],
) -> list[str]:
    """Replay ship's ``_sync_local_main`` now that the mirror→origin
    sync verified (review td660513 finding 4, second pass): the launch's
    git shim refused ship's own advance — the shared main would have
    sat on a commit only the mirror holds — so the lander does it here,
    on the verified sha (the launch tip when ship squashed nothing), in
    the shared git dir and under a credential-free env. Main lands
    only: a release fix's ship never touched main. A land's clone
    (gr741695) shares no main with the host checkout and is dropped right
    after the land, so the advance is skipped there: moving the clone's own
    ``main`` would be a note and nothing else. (The host checkout's local
    ``main`` and ``origin/*`` no longer move with a land; the hub's copy
    of the base is what the next build and land start from.)
    Best-effort notes; never raises."""
    if onto is not None:
        return []
    if _land_clone(tree):
        return ["local main advance: skipped (the land's clone shares no main)"]
    target = expected_sha or tips.get("main")
    if not target or not re.fullmatch(r"[0-9a-f]{40}", target):
        return ["local main advance: no verified sha — left alone"]
    try:
        gitdir = _worktree_gitdir(tree)
        common = _git_common_dir(gitdir, tree) if gitdir else None
    except Exception:
        gitdir = common = None
    if gitdir is None:
        return ["local main advance: could not resolve the shared git dir"]
    # A primary checkout's own gitdir IS the shared dir.
    common = common or gitdir
    try:
        return [_factory_git_mirror.advance_local_main(common, target, env=land_env())]
    except Exception as exc:
        return [f"local main advance raised ({type(exc).__name__}: {exc})"]


#: Seconds the drift preflight may take before it counts as unanswered.
DRIFT_PROBE_TIMEOUT_S = 45

#: The cross line the lander writes when its own identity cannot read main's
#: gate; :data:`MAIN_REFUSAL_MARKS` matches it, so it defers like ship's own.
UNKNOWN_GATE_CROSS = (
    "✖ main has no all-green shard matrix the lander's identity can read "
    "(drift guard unknown: blind token or GitHub unanswerable; fail-closed, "
    "gr550941)"
)


def ship_python() -> str:
    """The Python line ship's ``uv run`` steps pin to (``UV_PYTHON``): the
    worker's own ``major.minor`` (a version, not the venv's interpreter path,
    so uv picks a matching base interpreter rather than a venv)."""
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def _drift_preflight(
    tree: Path, *, mirror: Path | None = None, main_tip: str | None = None
) -> dict[str, Any]:
    """What the lander's own GitHub identity sees of main's gate, before ship
    runs: ``scripts/last-gated-main-sha --age-hours --diag`` in ``tree`` under
    the factory token. ``{"ran": bool, "rc": int | None, "age": str, "diag":
    str}`` — ``age`` is the helper's stdout (hours, or empty for unknowable),
    ``diag`` its one stderr line with the exit code appended.

    gr549328/gr550941: ship refused the land on the agent host while the same main
    read green elsewhere. Ship treats an unknowable lookup as "do not refuse"
    (a GitHub outage must not stop the fleet); an *unattended* land must not
    ride that — :func:`_gate_unknown` parks it instead. ``ran`` is False when
    no helper could be read (then ship's own guard is all there is).

    Review td660513 (finding 1): under the token the helper is ``git show``n
    from the launch's *verified* mirror main tip
    (:func:`_mirror_preflight_helper`) — never from the branch's tree, whose
    helper (or a ``scratch/lib`` shadow of a stdlib import) would run branch
    code over the credential — and the interpreter starts isolated
    (``python -I``: no cwd on ``sys.path``, no user site). A live token with
    no verified helper source is a refusal, not a fall back to whatever the
    branch placed."""
    out: dict[str, Any] = {"ran": False, "rc": None, "age": "", "diag": ""}
    if mirror is not None:
        helper = _mirror_preflight_helper(tree, mirror, main_tip)
        if helper is None:
            out.update(
                ran=True,
                diag=(
                    "the verified mirror's main tip carried no readable "
                    "drift helper; the branch's own copy cannot run under "
                    "the token (refusing, not blind)"
                ),
            )
            return out
    elif _factory_git.factory_git_token():
        # The token resolves but no verified mirror source was supplied —
        # a branch-shaped helper under this env is the finding-1 hole.
        out.update(
            ran=True,
            diag=(
                "the token resolves but no verified mirror source was "
                "supplied; refusing to run a helper the branch can shape"
            ),
        )
        return out
    else:
        helper = _preflight_helper(tree)
        if helper is None:
            return out
    env = _factory_git.git_auth_env(base=land_env())
    # rule (i): the helper and its cwd are the lander's (the helper's ROOT is
    # its own home), and gh is told the repository instead of reading the
    # tree's remotes. Round 7a-2 (b): with a live token the helper's git
    # reads the lander's own verified MIRROR from the verified main tip —
    # never the land tree's git dir under the credential; only the
    # token-free path reads the land clone (GIT_DIR) from origin/main.
    start = "origin/main"
    if mirror is not None:
        if not main_tip or not _SHA.fullmatch(main_tip.lower()):
            out.update(ran=True, diag="no verified main tip for the mirror read")
            return out
        env["GIT_DIR"] = str(mirror)
        start = main_tip.lower()
    else:
        gitdir = (_git(["rev-parse", "--absolute-git-dir"], tree).stdout or "").strip()
        if not gitdir:
            out.update(ran=True, diag="the land tree's git dir is unreadable")
            return out
        env["GIT_DIR"] = gitdir
    repo = _github_repo_slug()
    if repo:
        env["GH_REPO"] = repo
    # gr702380: the helper's read is `gh api graphql`; when the land env's
    # PATH carries no gh at all the helper can only answer "page 1
    # unanswered" — name the real lack instead. (A PATH-less env — a
    # test's bare token dict — cannot be judged, so it skips the check.)
    path = env.get("PATH")
    if path is not None and shutil.which("gh", path=path) is None:
        out.update(
            ran=True,
            diag="gh not installed on the lander's PATH "
            "(the drift helper's `gh api graphql` cannot run)",
        )
        return out
    try:
        cp = subprocess.run(
            [
                # The worker's own interpreter, not the helper's `uv run`
                # shebang: on the agent host the deploy user's uv cache is
                # root-owned and uv exits 2 before the helper starts, which
                # ship's guard reads as "none green" (gr551238). The helper
                # is stdlib-only. ``-I`` isolates it: no script dir or cwd
                # on sys.path, no user site — nothing in the slice tree
                # decides its imports.
                sys.executable,
                "-I",
                str(helper),
                "--age-hours",
                "--start",
                start,
                "--hours",
                "48",
                "--diag",
            ],
            cwd=helper.parents[2] if helper.parent.name == "lib" else helper.parents[1],
            # The helper's `gh api` read is the lander's own GitHub call,
            # so the credential wiring — on the allowlist env, not the
            # worker's whole env (gr659929). The allowlist's
            # GIT_NO_REPLACE_OBJECTS also blinds planted refs/replace
            # for the helper's own `git rev-list` read of the tree.
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=DRIFT_PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        out.update(ran=True, diag=f"helper did not answer ({type(exc).__name__})")
        return out
    lines = [
        ln for ln in (cp.stderr or "").splitlines() if "last-gated-main-sha:" in ln
    ]
    if lines:
        diag = lines[-1].strip()[:400]
    else:
        # The helper never reached its diag: keep what the process said, so
        # an interpreter or shebang failure is not mistaken for a verdict.
        tail = " | ".join((cp.stderr or "").strip().splitlines()[-3:])[-300:]
        diag = f"(no diag line; stderr: {tail or '-'})"
    out.update(
        ran=True,
        rc=cp.returncode,
        age=(cp.stdout or "").strip(),
        diag=f"{diag} (exit {cp.returncode})",
    )
    return out


#: Where the preflight materialises main's copy of the drift helper,
#: relative to a fresh lander-owned home (:func:`_drift_helper_home`) —
#: rule (i), round 7: never in the tree (it used to be ``scratch/``, which
#: also made every non-release land refuse itself as not pristine). Since
#: gr550044 the logic lives in ``scripts/lib/last_gated_main_sha.py`` (the
#: dotless name is a shim that execs it), so the lib path is tried first;
#: its ``parents[2]`` (the helper's ``ROOT`` and cwd) is that home, and
#: the helper reads the tree's git through ``GIT_DIR``.
PREFLIGHT_HELPER_REL = Path("scripts") / "last-gated-main-sha"
PREFLIGHT_LIB_REL = Path("scripts") / "lib" / "last_gated_main_sha.py"


def _drift_helper_home() -> Path:
    """A new, empty lander-owned directory for one preflight's helper copy
    (``<ops>/drift-helper/<uuid>``) — outside every tree (rule i)."""
    home = _rs.ops_root() / "drift-helper" / uuid.uuid4().hex
    home.mkdir(parents=True)
    return home


def _mirror_preflight_helper(
    tree: Path, mirror: Path, main_tip: str | None
) -> Path | None:
    """The drift helper at the launch's *verified* main tip, ``git show``n
    from the per-launch mirror — the populate oracle compared this sha to
    what GitHub served, so the content is main's and never anything the
    branch shaped (review td660513 finding 1: the tree's own helper, or a
    ``scratch/lib`` import shadow, ran branch code over the token before
    this). Materialised into the tree's ``scratch/`` as before so the
    helper's ``parents[2]`` ``ROOT`` still resolves the tree. ``None``
    when the tip names neither the lib module nor the dotless shim.

    The read rides :data:`~precis.workers.factory_git_mirror.TRUSTED_ARGS`
    — ``--no-replace-objects`` in particular (review td660513, pre-land
    pass): the mirror is same-uid writable, so a ``refs/replace`` planted
    for the verified tip would otherwise let this ``git show`` hand the
    probe attacker-authored code to run under the token anyway."""
    if not main_tip or not re.fullmatch(r"[0-9a-f]{40}", main_tip):
        return None
    env = _factory_git_mirror.trusted_env(land_env())
    for src, rel in (
        ("scripts/lib/last_gated_main_sha.py", PREFLIGHT_LIB_REL),
        ("scripts/last-gated-main-sha", PREFLIGHT_HELPER_REL),
    ):
        cp = _factory_git_mirror._run(
            [
                "git",
                *_factory_git_mirror.TRUSTED_ARGS,
                "-C",
                str(mirror),
                "show",
                f"{main_tip}:{src}",
            ],
            cwd=mirror,
            env=env,
            timeout=30.0,
        )
        if cp.returncode == 0 and cp.stdout.strip():
            return _write_helper(rel, cp.stdout)
    return None


def _write_helper(rel: Path, text: str) -> Path | None:
    """Write one helper copy under a fresh :func:`_drift_helper_home`."""
    try:
        target = _drift_helper_home() / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        target.chmod(0o755)
        return target
    except OSError:
        log.warning("land_slice: could not write the drift helper", exc_info=True)
        return None


def _preflight_helper(tree: Path) -> Path | None:
    """The drift helper the preflight runs: ``origin/main``'s copy, written to
    ``scratch/`` in ``tree`` after a fetch (never the tree's own copy, gr8888659), else
    ``None``.

    The TOKEN-FREE path only — :func:`_drift_preflight` calls this only
    when no factory token resolves, so nothing the branch shaped meets a
    credential; with a mirror in play the verified
    :func:`_mirror_preflight_helper` supplies main's copy instead.

    A slice branch forks from an older main and ship only merges main in
    *after* the guard; the branch's helper can predate the rule and the flag
    the preflight relies on (jo550940 event 6: "(no diag line) (exit 2)" from
    a copy without ``--diag``). Main's copy is the one ship itself will run:
    the lib module when main has it, else the self-contained dotless script
    an older main still carries."""
    _git(["fetch", "--quiet", "origin", "main"], tree)
    for src, rel in (
        ("scripts/lib/last_gated_main_sha.py", PREFLIGHT_LIB_REL),
        ("scripts/last-gated-main-sha", PREFLIGHT_HELPER_REL),
    ):
        cp = _git(["show", f"origin/main:{src}"], tree)
        if cp.returncode == 0 and cp.stdout.strip():
            return _write_helper(rel, cp.stdout)
    # gr8888659 (review blocker 8): never the branch's own copy — with
    # main's unreadable the preflight has no helper, and ship's own guard
    # decides.
    return None


def _gate_unknown(pre: dict[str, Any]) -> bool:
    """True when the preflight ran and could not say how old main's verdict
    is: exit 0 with empty output (blind identity, GitHub unanswerable), no
    answer at all, or a process that died before the helper's diag line
    (whatever its exit code — a crashed interpreter is not a verdict). Exit 2
    *from the helper* (looked, none green) is ship's refusal to make."""
    if not pre.get("ran"):
        return False
    if str(pre.get("diag") or "").startswith("(no diag line"):
        return True
    return pre.get("rc") != 2 and not pre.get("age")


def _blocked_handoff(
    branch: str, refusals: int, cross: str, side: str = "main"
) -> tuple[str, str]:
    """``(reason, handoff)`` for a land parked past its deferral cap.
    ``side`` is :func:`refusal_side`, or ``"gate"`` for a land that kept
    being gate-killed: the handoff names what has to change."""
    if side == "host":
        return (
            f"land blocked by the lander's host for {refusals} refusals: {cross}",
            f"land BLOCKED on {branch}: the lander's host refused the land "
            f"{refusals} times ({cross}). Nothing is wrong on the branch; the "
            "node needs the ops action the refusal names (an operator, not a "
            "builder). Do not rebuild.",
        )
    if side == "gate":
        # Exit 137 is ALSO the container's own mem_limit (24 GiB,
        # docker/dev/compose.yaml) — a branch's memory hog can hit it, so
        # the handoff does not clear the branch ("Do not rebuild" would
        # be wrong for that half).
        return (
            f"land blocked by gate kills for {refusals} retries: {cross}",
            f"land BLOCKED on {branch}: the gate was killed {refusals} "
            f"times ({cross}). The cause is the docker VM's memory or the "
            "branch's own memory use — a memory hog on the branch is the "
            "builder's to fix; otherwise an operator frees the docker VM.",
        )
    return (
        f"land blocked by main for {refusals} refusals: {cross}",
        f"land BLOCKED on {branch}: main refused the land {refusals} times "
        f"({cross}). Nothing is wrong on the branch; it needs a /go (full "
        "gate) over main or a fixed red on main. Do not rebuild.",
    )


def _defer_to_main(
    ctx: Any,
    handle: dict[str, Any],
    cross: str,
    refusals: int,
    *,
    probe: str | None = None,
    side: str = "main",
    backoff_s: int | None = None,
    counter: str = "main_refusals",
) -> bool:
    """A main-side (or host-side, ``side="host"``) refusal is a deferral, not
    a red: count it in ``counter`` (``gate_kills`` for a gate kill — never
    ``main_refusals``, which is only about main's verdict), note it on the
    job and park the handle until ``not_before`` (now +
    :func:`refusal_backoff_s`, or ``backoff_s`` when given — the shorter
    gate-kill wait); :func:`_relaunch_when_due` runs ship again then. The
    dead ship's pid, identity and exit file are dropped so no poll re-reads
    its exit. The handle is mutated in place and persisted to
    ``meta.compute_handle`` (poll cannot hand one back). Always ``False``:
    the job stays running.

    A main-side event carries the lander identity's drift diag (``probe``,
    else a fresh :func:`_drift_preflight`) so a blind token and a red window
    read differently (gr550941); a host-side one has nothing to probe."""
    delay = refusal_backoff_s() if backoff_s is None else backoff_s
    due = _now() + timedelta(seconds=delay)
    for key in (
        "pid",
        "pgid",
        "boot_id",
        "start_time",
        "ps_identity",
        "gate_wait",
        "polled_at",
    ):
        handle.pop(key, None)
    _drop_exit_file(handle)
    handle.update(last_refusal=cross, not_before=due.strftime(_TS_FMT))
    handle[counter] = refusals
    if probe is None and side == "main":
        probe = _defer_probe(ctx, handle)
    ctx.append_chunk(
        "job_event",
        f"land_slice: deferred ({side}-side refusal #{refusals}): {cross} — "
        f"scripts/ship again after {due:%H:%M}Z"
        + (f"\ndrift probe (lander identity): {probe}" if probe else ""),
    )
    # Parked time must not eat the ssh_node wall deadline: it covers the
    # wait plus one fresh ship run (the 1 h wall), and rides the handle
    # the same way (gr647913).
    deadline = due.timestamp() + wall_seconds()
    handle["deadline"] = deadline
    ctx.set_meta(
        compute_handle=handle, compute_handle_released=False, deadline=deadline
    )
    return False


def _defer_probe(ctx: Any, handle: dict[str, Any]) -> str:
    """The drift diag a deferred main-side event carries: a fresh
    :func:`_drift_preflight` against this launch's mirror when the handle
    knows one — the verified-helper path, never a branch helper under
    the token."""
    tree = Path(str(handle.get("worktree") or ""))
    raw = handle.get("factory_mirror_tips")
    tips = raw if isinstance(raw, dict) and raw else {}
    mirror = None
    try:
        params = (ctx.meta or {}).get("params") or {}
        todo_id = int(params.get("todo_id") or 0)
        if todo_id:
            root = _rs.slice_root()
            launch_id = f"td{todo_id}"
            if not tips:
                # The adopted handle's fallback: the launch record
                # beside the mirror, not the branch-writable tree.
                tips = _factory_git_mirror.read_launch_tips(root, launch_id) or {}
            if tips:
                mirror = _factory_git_mirror.mirror_dir(root, launch_id)
    except Exception:
        mirror = None
    return _drift_preflight(tree, mirror=mirror, main_tip=tips.get("main"))["diag"]


def _relaunch_when_due(ctx: Any, handle: dict[str, Any]) -> bool:
    """Poll half of a parked deferral: ``False`` before ``not_before``; at or
    after it, drop the marker and launch ship again (same worktree, flag and
    subject, counters carried), persisting the new handle in place. ``True``
    only when the launch failed (the job is then already failed)."""
    try:
        due = datetime.strptime(str(handle["not_before"]), _TS_FMT).replace(tzinfo=UTC)
    except (KeyError, ValueError):
        due = _now()  # unreadable marker: do not park forever
    if _now() < due:
        return False
    params = (ctx.meta or {}).get("params") or {}
    handle.pop("not_before", None)
    tree = Path(str(handle.get("worktree") or params.get("worktree") or ""))
    flag = str(handle.get("flag") or _planned_flag(ctx.meta, params))
    fresh = _launch_ship(
        ctx, tree, flag, str(handle.get("subject") or ""), carry=handle
    )
    if fresh is None:
        return True
    handle.clear()
    handle.update(fresh)
    if fresh.get("not_before"):
        return False  # parked again by the preflight; its deferral set the meta
    ctx.set_meta(
        compute_handle=fresh,
        compute_handle_released=False,
        deadline=fresh["deadline"],
    )
    return False


def _launch_verify(
    slice_tree: Path,
    ids: list[str],
    *,
    phase: str,
    run_tree: Path,
    argv: list[str] | None = None,
    store: Any = None,
    job_id: int | None = None,
    admitted: str | None = None,
) -> dict[str, Any] | None:
    """Detached ``scripts/test <ids>`` in ``run_tree``, the log and exit
    file in a run dir of the lander's own (rule i: never in a tree), so
    they outlive a probe worktree. Rule (iii): ``run_tree``'s HEAD must be
    exactly ``admitted`` (the land's admitted commit, or the origin/main
    tip the main probe was cut at) — a missing admission or any other HEAD
    launches nothing. ``argv`` replaces the bare id list (the ``deselect``
    phase's ``<targets> -n0 -m "not slow" --deselect <id>…``) while ``ids`` keeps the
    failing ids the phase is about. ``None`` when the launch itself
    failed — the caller falls back to the ordinary red.
    :class:`admission.Refused` propagates: the host could not fit the
    probe's footprint, which defers the land attempt-free at the caller,
    never charging the branch for the host's capacity (review td702053).
    A watch-only poll returns a pending launch descriptor; ``_poll_verify``
    resumes it when unblocked without losing the completed phase's verdict."""
    if compute_launch.blocked():
        return {
            "phase": phase,
            "ids": list(ids),
            "run_tree": str(run_tree),
            "launch_pending": {"argv": argv},
            "admitted": admitted,
            "deadline": compute_launch.deadline()
            or _now().timestamp() + wall_seconds(),
        }
    del slice_tree  # rule (i): nothing of the lander's is written there
    want = (admitted or "").strip().lower()
    head = _head_of(run_tree).lower()
    if not _SHA.fullmatch(want) or head != want:
        log.warning(
            "land_slice: verify launch (%s) refused: HEAD %s is not the admitted "
            "commit %s",
            phase,
            head[:12] or "unreadable",
            want[:12] or "(none on record)",
        )
        return None
    runs = _rs.ops_root() / "verify-runs"
    runs.mkdir(parents=True, exist_ok=True)
    run_dir = runs / f"{phase}-{uuid.uuid4().hex}"
    run_dir.mkdir()
    log_path = run_dir / "log"
    exit_path = run_dir / "exit"
    # gr8888659: the probe runs the run tree's harness — pinned to its
    # committed bytes first, as for the test step and ship.
    pinned = _pin_harness(run_tree, "HEAD")
    if pinned is not None:
        log.warning("land_slice: verify launch (%s) not pinned: %s", phase, pinned)
        return None
    # round 6: a probe tree's children get an environment outside it too
    probe_env = _reserve_land_env(run_tree)
    if probe_env is None:
        log.warning("land_slice: verify launch (%s): HEAD unreadable", phase)
        return None
    try:
        script, harness_env = _test_harness(run_tree)
        pid = run_gate_as(
            "launch",
            [str(script), *(argv if argv is not None else ids)],
            cwd=run_tree,
            venv=probe_env,
            log=log_path,
            exit_file=exit_path,
            # A gate run of the branch's tests on the host: the scrubbed
            # env, and deliberately no credential — scripts/test makes no
            # fetch, push or `gh` call (gr659929).
            env={
                **land_env(),
                # a land clone's gates queue on the host's slots, not its own
                **_host_state_env(run_tree),
                "UV_PYTHON": ship_python(),
                "PRECIS_TEST_NPROC": test_nproc(),
                "PRECIS_GATE_SLOTS": land_gate_slots(),
                **harness_env,
                "PRECIS_TREE_RO": "1",
            },
            store=store,
            work_class="verify",
            job_id=job_id,
        )
    except admission.Refused:
        # The host is full, not the branch red: the caller defers
        # attempt-free (review td702053).
        raise
    except Exception as exc:
        log.warning(
            "land_slice: verify launch (%s) failed: %s", phase, exc, exc_info=True
        )
        return None
    launched = _now()
    verify: dict[str, Any] = {
        "phase": phase,
        "ids": list(ids),
        "pid": pid,
        "pgid": pid,
        "log": str(log_path),
        "exit_file": str(exit_path),
        "run_tree": str(run_tree),
        "admitted": want,
        "started_at": launched.strftime(_TS_FMT),
        # The phase's own deadline rides the handle the same way
        # (gr647913) — its wall counts from its own launch.
        "deadline": launched.timestamp() + wall_seconds(),
    }
    identity = _rs._process_identity(pid)
    if identity is not None:
        verify["boot_id"], verify["start_time"] = identity
    ps_identity = (
        _rs._darwin_process_identity(pid) if sys.platform == "darwin" else None
    )
    if ps_identity is not None:
        verify["ps_identity"] = ps_identity
    return verify


def _defer_admission_refused(
    ctx: Any, handle: dict[str, Any], what: str, exc: admission.Refused
) -> bool:
    """A verify launch refused for capacity — the wait shape of the ship
    launch's refusal (:func:`_launch_ship`), not the red path: the job
    fails attempt-free (``red_class = "admission"``) so the tick re-mints
    the land when the host frees, and the branch is never charged for the
    host's moment (review td702053). Preserve the completed gate's
    evidence in the todo handoff before the land folder is dropped
    (gr818488)."""
    params = (ctx.meta or {}).get("params") or {}
    todo_id = int(params.get("todo_id") or 0)
    deselect = handle.get("deselect_result")
    output = _rs._read_log(deselect or handle)
    gate = "Deselect gate" if deselect else "Checked selection"
    main_ids = set(handle.get("main_red_ids", []))
    ids = mask_secrets(
        ", ".join(i for i in failed_test_ids(output) if i not in main_ids)
    )
    evidence = f"\n\n{gate} failing test IDs: {ids}." if ids else ""
    evidence += _main_red_note(handle)
    handle.pop("verify", None)
    ctx.append_chunk(
        "job_summary",
        f"land_slice td{todo_id}: {what} launch deferred — host at capacity ({exc})"
        f"{evidence}",
    )
    _fail(
        ctx,
        todo_id,
        params.get("lane"),
        f"{what} launch deferred: {exc}",
        handoff=(
            "land DEFERRED (not red): the worker host could not admit the "
            f"{what} probe's footprint just now. The tick re-mints the land "
            f"attempt-free once capacity frees.{evidence}"
        ),
        attempt_free=ADMISSION_RED_CLASS,
    )
    return True


def _promote_verify(handle: dict[str, Any], verify: dict[str, Any]) -> None:
    """Make the running probe the handle's live process — ``pid``,
    ``pgid``, ``boot_id``, ``start_time`` and ``ps_identity`` copied to the
    TOP level, the same slot the ship relaunch fills. The executor's
    cancel, wall-clock and orphan-reap gates all validate the top-level
    identity before calling this job's ``kill``; while it still names the
    dead ship every gate fails closed and the kill hook never runs,
    leaking the probe and the ``slice-main-td<id>`` worktree."""
    previous = handle.get("verify")
    if "launch_pending" in verify:
        # The executor's cancel/deadline/readoption paths recognize a parked
        # top-level handle as having no process to signal.
        handle["not_before"] = _now().strftime(_TS_FMT)
    elif isinstance(previous, dict) and "launch_pending" in previous:
        handle.pop("not_before", None)
    handle["verify"] = verify
    for key in ("pid", "pgid", "boot_id", "start_time", "ps_identity"):
        if key in verify:
            handle[key] = verify[key]
        else:
            handle.pop(key, None)


def _ordinary_ship_red(ctx: Any, handle: dict[str, Any]) -> bool:
    """Back to the ship red's ordinary path once a verify phase is spent —
    or could not probe: ``verify_done`` keeps the outside-diff launch from
    refiring, so the branch is charged as today."""
    handle.pop("verify", None)
    handle["verify_done"] = True
    return poll(ctx, handle)


def _probe_failed_ids(log_text: str, ids: list[str]) -> set[str]:
    """Accept summary evidence only when every reported ID was probed."""
    failed = set(failed_test_ids(log_text))
    return failed if failed.issubset(ids) else set()


def _start_main_verify(ctx: Any, handle: dict[str, Any], v: dict[str, Any]) -> bool:
    """Phase ``main`` of the outside-diff verify: cut ``slice-main-td<id>``
    — a detached ``origin/main`` worktree under the worktrees dir
    (``slice_root()/.claude/worktrees``, where the attempt clones live:
    :func:`_slice_ws.attempt_dir`), so its
    compose project carries the slice prefix and the stack sweep reaps
    it — and run the ids there. The worktree is dropped on every later
    exit path (:func:`_drop_main_verify`), and on a launch refused for
    capacity too (the caller defers attempt-free; review td702053).
    ``False`` → the ordinary
    red."""
    compute_launch.check()
    params = (ctx.meta or {}).get("params") or {}
    todo_id = int(params.get("todo_id") or 0)
    if todo_id <= 0:
        ctx.append_chunk(
            "job_event",
            f"land_slice: main probe skipped (no positive todo id: {todo_id})",
        )
        return False
    tree = Path(str(handle.get("worktree") or params.get("worktree") or ""))
    try:
        root = _rs.slice_root()
    except RuntimeError as exc:
        ctx.append_chunk("job_event", f"land_slice: main probe skipped ({exc})")
        return False
    # round 7a-2 (e): the probe is named by THIS job too, and journaled
    # (with its compose project) BEFORE the add — its cleanup removes
    # exactly that, never a same-named leftover it did not make
    job_id = int(getattr(ctx, "ref_id", 0) or 0)
    main_tree = _rs.worktrees_dir(root) / f"slice-main-td{todo_id}-j{job_id}"
    project = _slice_stacks.project_for_tree(main_tree)
    journal = _journal_of(ctx)
    # What this job is about to make goes on the job meta BEFORE the add:
    # a kill (or a crash) after this point must be able to remove it.
    ctx.set_meta(main_probe={"tree": str(main_tree), "stack": project})
    if not _clear_stale_main_probe(ctx, root, main_tree, project, todo_id):
        return False
    if not (
        _journal_add(journal, "main_probe", str(main_tree))
        and _journal_add(journal, "compose", project)
    ):
        ctx.append_chunk(
            "job_event", "land_slice: main probe skipped (its journal is unwritable)"
        )
        ctx.set_meta(main_probe=None)
        return False
    # Lands run in their own clones, so nothing fetches in the host checkout
    # any more: its ``origin/main`` is refreshed here from the hub. The hub's
    # main dates from this land's submit (a PR land never synced it), so it
    # is synced from GitHub first — the forced fetch below must not move the
    # checkout's ``origin/main`` backwards. When the sync cannot say (no
    # trusted url, GitHub unreadable) the fetch is skipped and the probe
    # tests the tip the checkout last had; the job event says so.
    synced: str | None = None
    try:
        main_url = _github_url(root)
        if main_url is not None:
            synced = _slice_ws.sync_hub(root, url=main_url, base="main")
    except Exception:
        log.warning("land_slice: hub sync before the main probe failed", exc_info=True)
    if synced is None:
        ctx.append_chunk(
            "job_event",
            "land_slice: main probe: the hub could not be synced from GitHub — "
            "probing the tip the host checkout's origin/main already has",
        )
    else:
        _git(
            [
                "fetch",
                "--quiet",
                "--no-tags",
                str(_slice_ws.hub_path(root)),
                "+refs/heads/main:refs/remotes/origin/main",
            ],
            root,
        )
    # rule (iii): the probe is cut at ONE tip, read once, and must still be
    # it at launch
    main_tip = (
        (
            _git(
                ["rev-parse", "--verify", "--quiet", "origin/main^{commit}"], root
            ).stdout
            or ""
        )
        .strip()
        .lower()
    )
    add = _git(
        ["worktree", "add", "--detach", str(main_tree), main_tip or "origin/main"],
        root,
    )
    if add.returncode != 0:
        ctx.append_chunk(
            "job_event",
            "land_slice: main probe worktree add failed: "
            f"{(add.stderr or add.stdout).strip()[:200]}",
        )
        ctx.set_meta(main_probe=None)
        return False
    ids = [str(i) for i in (v.get("ids") or [])]
    try:
        verify = _launch_verify(
            tree,
            ids,
            phase="main",
            run_tree=main_tree,
            argv=["-rap", *ids],
            store=ctx.store,
            job_id=ctx.ref_id,
            admitted=main_tip,
        )
    except admission.Refused:
        # Capacity, not evidence: drop the throwaway tree (this job's own,
        # journaled above) and let the caller defer attempt-free.
        _git(["worktree", "remove", "--force", str(main_tree)], root)
        ctx.set_meta(main_probe=None)
        raise
    if verify is None:
        _git(["worktree", "remove", "--force", str(main_tree)], root)
        ctx.set_meta(main_probe=None)
        return False
    verify["main_tree"] = str(main_tree)
    verify["journal"] = str(journal) if journal is not None else ""
    _promote_verify(handle, verify)
    ctx.append_chunk(
        "job_event",
        "land_slice: ids still red standalone — probing "
        f"{', '.join(verify['ids'])} on origin/main ({main_tree.name})",
    )
    ctx.set_meta(
        compute_handle=handle,
        compute_handle_released=False,
        deadline=verify["deadline"],
    )
    return True


def _clear_stale_main_probe(
    ctx: Any, root: Path, main_tree: Path, project: str, todo_id: int
) -> bool:
    """Round 7a-2 (e), rule (iv) narrowed: the probe path is this job's own
    (``slice-main-td<id>-j<job>``); a tree already THERE is a leftover of
    this same job only when its journal recorded creating it — then it is
    removed by that exact path (a registered worktree through git). No
    ``worktree prune`` (enumerating siblings), no name-based deletion of
    anything the journal does not name: such a path is left alone and the
    probe does not run (``False`` → the ordinary red)."""
    del todo_id
    if not os.path.lexists(main_tree):
        return True
    journal = _journal_of(ctx)
    if not _journal_has(journal, "main_probe", str(main_tree)):
        ctx.append_chunk(
            "job_event",
            f"land_slice: {main_tree.name} is there and not in this land's "
            "journal — left alone, the main probe does not run",
        )
        return False
    listed = _git(["worktree", "list", "--porcelain"], root)
    registered = {
        ln.split(None, 1)[1].strip()
        for ln in (listed.stdout or "").splitlines()
        if listed.returncode == 0 and ln.startswith("worktree ")
    }
    if _journal_has(journal, "compose", project) and project.startswith(
        _slice_stacks.SLICE_PREFIX
    ):
        _evict_stack(project, volumes=True)
    if str(main_tree) in registered or os.path.realpath(main_tree) in registered:
        stale = _git(["worktree", "remove", "--force", str(main_tree)], root)
        if stale.returncode != 0:
            ctx.append_chunk(
                "job_event",
                "land_slice: this job's earlier main probe worktree remove failed: "
                f"{(stale.stderr or stale.stdout).strip()[:200]}",
            )
            return False
        return True
    try:
        if main_tree.is_symlink():
            return False
        shutil.rmtree(main_tree)
    except OSError as exc:
        ctx.append_chunk(
            "job_event",
            f"land_slice: this job's earlier main probe leftover remove failed: {exc}",
        )
        return False
    ctx.append_chunk(
        "job_event",
        f"land_slice: removed this job's earlier main probe {main_tree.name}",
    )
    return True


def _drop_main_verify(v: dict[str, Any]) -> list[str]:
    """Remove the ``slice-main-td<id>`` worktree and its compose stack —
    on EVERY exit path of phase ``main``. Notes, never raises."""
    notes: list[str] = []
    raw = str(v.get("main_tree") or "")
    if not raw:
        return notes
    main_tree = Path(raw)
    project = _slice_stacks.project_for_tree(main_tree)
    # round 7a-2 (e): only the probe this land's journal recorded creating
    journal = Path(str(v.get("journal") or "")) if v.get("journal") else None
    if not _journal_has(journal, "main_probe", raw):
        notes.append(f"main probe {main_tree.name}: left (not in this land's journal)")
        return notes
    if _journal_has(journal, "compose", project) and project.startswith(
        _slice_stacks.SLICE_PREFIX
    ):
        notes.append(
            f"main probe stack {project}: "
            + ("down" if _evict_stack(project, volumes=True) else "down FAILED")
        )
    try:
        root = _rs.slice_root()
    except RuntimeError as exc:
        notes.append(f"main probe worktree remove skipped ({exc})")
        return notes
    rm = _git(["worktree", "remove", "--force", str(main_tree)], root)
    if rm.returncode == 0:
        notes.append(f"main probe worktree {main_tree.name}: removed")
    else:
        notes.append(
            "main probe worktree remove FAILED "
            f"({(rm.stderr or rm.stdout).strip()[:200]})"
        )
    return notes


def _poll_verify(ctx: Any, handle: dict[str, Any]) -> bool:
    """Detached verify half (gr573347 b): a ``checked selection is RED``
    re-runs its outside-the-diff failing ids before the branch is charged
    — every id when ALL are outside the diff, only the outside subset of
    a mixed red (``verify_partial``, gr823557) — ``alone`` in the slice
    tree, then ``main`` on a throwaway ``origin/main`` worktree:

    * alone green → flaky or order-dependent: attempt-free
      (``red_class = "flaky outside the diff"``), the re-land tick takes
      it from there. Under ``verify_partial`` a green still charges the
      branch — the unprobed in-diff ids stay red — as the ordinary red;
    * alone red + main red → not the branch's: the land gates on the
      checked selection MINUS the red-on-main ids (the ``deselect``
      phase). Explicit targets come from the checked run, even if ship
      refreshed the testmon map. After a testmon red, the rebased tree
      supplies the static targets. A clean pytest summary can survive a
      wrapper failure. FULL selections use the exclusion path (td602151).
      Ship relaunches ``--quick`` and a
      ``handoff``-style note names the ids on the todo.
      Under ``verify_partial`` the relaunch is unreachable: a fully
      main-red probe lands on the ordinary red, its ids named in the
      hand-off as not the builder's to fix;
    * alone red + main green → the branch's red after all: the ordinary
      red, attempt burned;
    * alone red + a subset red on main → charge the branch for the
      remaining failures and preserve the attribution on the job;
    * any launch or probe failure → the ordinary red — except a launch
      refused for capacity, which defers the land attempt-free (the
      host's moment, not the branch's; review td702053). The ids it
      could not place ride the handle as ``unverified_ids`` so the
      hand-off keeps them visible without claiming they are green on
      main (review td823623)."""
    v = handle["verify"]
    if "launch_pending" in v:
        tree = Path(str(handle.get("worktree") or ""))
        try:
            fresh = _launch_verify(
                tree,
                v["ids"],
                phase=v["phase"],
                run_tree=Path(v["run_tree"]),
                argv=v["launch_pending"]["argv"],
                store=ctx.store,
                job_id=ctx.ref_id,
                admitted=v.get("admitted"),
            )
        except admission.Refused as exc:
            return _defer_admission_refused(ctx, handle, str(v["phase"]), exc)
        if fresh is None:
            return _ordinary_ship_red(ctx, handle)
        extra = {key: v[key] for key in ("main_tree", "deselect_rest") if key in v}
        fresh.update(extra)
        _promote_verify(handle, fresh)
        ctx.set_meta(
            compute_handle=handle,
            compute_handle_released=False,
            deadline=fresh["deadline"],
        )
        return False
    exit_code = _rs._read_exit(v)
    if exit_code is None and _process_alive(int(v.get("pid") or 0)):
        # The ship rule applies to a live probe too (td599058): every
        # phase runs ``scripts/test``, which queues inside
        # ``gate_slot_acquire`` — and the deselect phase IS a gate — so
        # a queued probe waits on the host, not on gate time. Fold the
        # new wait time into the phase's deadline — it rides the handle
        # (gr647913), counted from the probe's own launch — and
        # heartbeat the position.
        now_ts = _now().timestamp()
        seen = _phase_seen(v, now_ts)
        waiting = gate_slot_waiting(_rs._read_log(v))
        if waiting is not None:
            if v.get("gate_wait") != waiting:
                v["gate_wait"] = waiting
                ctx.append_chunk("job_event", f"land_slice: {waiting}")
            ctx.set_meta(
                compute_handle=handle,
                compute_handle_released=False,
                deadline=_wait_deadline(v, seen, now_ts),
            )
        else:
            v.pop("gate_wait", None)
            ctx.set_meta(compute_handle=handle, compute_handle_released=False)
        return False
    params = (ctx.meta or {}).get("params") or {}
    todo_id = int(params.get("todo_id") or 0)
    ids = [str(i) for i in (v.get("ids") or [])]
    phase = str(v.get("phase") or "")
    if phase in {"main", "deselect"}:
        # These transitions can start another gate. Keep their completed
        # evidence, probe tree and events untouched until the veto lifts.
        compute_launch.check()
    if phase == "alone":
        if exit_code == 0 and handle.get("verify_partial"):
            # The branch's own ids are still red: nothing attempt-free.
            # The probed ids passed standalone but never ran on main —
            # their main status stays unverified (review td823623).
            handle["unverified_ids"] = ids
            return _ordinary_ship_red(ctx, handle)
        if exit_code == 0:
            number = _pr_param(params)
            default_branch = (
                f"slice/pr-{number}"
                if number is not None
                else _rs.slice_branch(todo_id)
            )
            branch = str(params.get("branch") or default_branch)
            result = handle.get("deselect_result") or handle
            ship_log = _rs._read_log(result)
            deselect = result is not handle
            cross = (
                _deselect_verdict(ship_log, _rs._read_exit(result))
                if deselect
                else cross_line(ship_log) or CHECKED_RED_MARK
            )
            cross = mask_secrets(cross) or ""
            verdict = cross.partition(". Fix the failure above")[0]
            errors = (
                gate_error_lines(_mask_gate_output(ship_log, handle, ids))
                if deselect
                else ""
            )
            main_note = _main_red_note(handle)
            ctx.append_chunk(
                "job_summary",
                f"land_slice td{todo_id}: RED — {cross}\n"
                f"subject: {handle.get('subject')}\nlog: {result.get('log')}\n"
                f"verify: {', '.join(ids)} outside the diff, green "
                "standalone (flaky or order-dependent)",
            )
            _fail(
                ctx,
                todo_id,
                params.get("lane"),
                f"ship of td{todo_id} red: {cross} — outside-diff ids green standalone",
                handoff=(
                    f"land FAILED on {branch}: {verdict}. The failing ids "
                    f"({', '.join(ids)}) are outside the diff and passed "
                    "standalone — flaky or order-dependent. Nothing to "
                    f"rebuild; the lander re-lands.{main_note}"
                    + (
                        f"\n\nThe deselect gate's error lines:\n{errors}"
                        if errors
                        else ""
                    )
                ),
                attempt_free="flaky outside the diff",
            )
            return True
        # A non-zero exit is only "red alone" when the probe's own
        # summary shows the named ids failing — anything else is a probe
        # failure and stays the ordinary red.
        if (
            ids
            and exit_code is not None
            and _probe_failed_ids(_rs._read_log(v), ids) == set(ids)
        ):
            try:
                if _start_main_verify(ctx, handle, v):
                    return False
            except admission.Refused as exc:
                return _defer_admission_refused(ctx, handle, "main probe", exc)
        # The probe died or could not attribute its red to the named
        # ids: their main status stays unverified (review td823623).
        handle["unverified_ids"] = ids
        return _ordinary_ship_red(ctx, handle)
    if phase == "deselect":
        handle["main_red_ids"] = ids
        output = _rs._read_log(v) if exit_code != 0 else ""
        green_why = _deselect_green(output, exit_code) if exit_code != 0 else None
        if exit_code != 0 and green_why is None:
            # Keep this result as the source through any subsequent
            # standalone/main probes. Persist evidence before cleanup or
            # another deselect launch can remove the transcript.
            ctx.append_chunk(
                "job_event",
                mask_secrets(
                    f"land_slice: {_deselect_verdict(output, exit_code)}\n"
                    f"Failing ids: {', '.join(failed_test_ids(output)) or 'unavailable'}"
                    # The slice scratch log dies with the folder: keep its
                    # tail on the job (gr824689).
                    f"\nLog tail:\n{chr(10).join(_lines(output)[-40:])}"
                )
                or "",
            )
            handle["deselect_result"] = handle.pop("verify")
            handle.pop("verify_done", None)
            return poll(ctx, handle)
        if exit_code != 0:
            # A wrapper step after pytest failed (or a leg's whole
            # selection was the deselected ids): pytest's evidence is
            # green — record the anomaly and the tail; the log dies
            # with the folder (gr824689).
            ctx.append_chunk(
                "job_event",
                mask_secrets(
                    f"land_slice: {_deselect_verdict(output, exit_code)} — "
                    f"{green_why}\n"
                    f"Log tail:\n{chr(10).join(_lines(output)[-40:])}"
                )
                or "",
            )
        rest = list(v.get("deselect_rest") or [])
        if rest:
            # The checked run's other half — the same phase name (the
            # new leg's log/exit pair replaces the finished leg's, which
            # was green and has no reader).
            argv, rest = rest[0], rest[1:]
            tree = Path(str(handle.get("worktree") or params.get("worktree") or ""))
            try:
                verify = _launch_verify(
                    tree,
                    ids,
                    phase="deselect",
                    run_tree=tree,
                    argv=argv,
                    store=ctx.store,
                    job_id=ctx.ref_id,
                    admitted=_admitted_head(ctx),
                )
            except admission.Refused as exc:
                return _defer_admission_refused(ctx, handle, "deselect", exc)
            if verify is None:
                return _ordinary_ship_red(ctx, handle)
            verify["deselect_rest"] = rest
            _promote_verify(handle, verify)
            ctx.append_chunk(
                "job_event",
                f"land_slice: the deselect gate's next half — "
                f"{len(argv) - 2 - 2 * len(ids)} explicit targets",
            )
            ctx.set_meta(
                compute_handle=handle,
                compute_handle_released=False,
                deadline=verify["deadline"],
            )
            return False
        return _land_without_main_reds(
            ctx,
            handle,
            params,
            ids,
            why="the checked selection minus them is green — the land "
            "goes through --quick",
        )
    # Phase "main" finished (or the probe died): the throwaway worktree
    # and its stack go away on every exit path — and the job meta forgets
    # the probe, so a later kill does not remove a tree already gone.
    main_log = _rs._read_log(v) if phase == "main" and exit_code is not None else ""
    main_failed = _probe_failed_ids(main_log, ids)
    # -rap adds per-ID passes to the short summary. A zero exit also
    # covers skips and xfails; a nonzero exit can still include passes.
    main_passed = {
        line.removeprefix("PASSED ")
        for line in _short_test_summary(main_log)
        if line.startswith("PASSED ")
    }
    for note in _drop_main_verify(v):
        ctx.append_chunk("job_event", f"land_slice: {note}")
    ctx.set_meta(main_probe=None)
    if phase != "main" or exit_code is None:
        # The probe died before a verdict: unverified vs main.
        handle["unverified_ids"] = ids
        return _ordinary_ship_red(ctx, handle)
    passed_ids = [i for i in ids if i in main_passed and i not in main_failed]
    if passed_ids:
        handle["verify_note"] = (
            f"Outside-diff verify: {mask_secrets(', '.join(passed_ids))} passed on "
            "origin/main — the red is this branch's."
        )
    handle["unverified_ids"] = [
        i for i in ids if i not in main_failed and i not in main_passed
    ]
    if not main_failed:
        return _ordinary_ship_red(ctx, handle)
    main_ids = list(
        dict.fromkeys(
            [*handle.get("main_red_ids", []), *(i for i in ids if i in main_failed)]
        )
    )
    handle["main_red_ids"] = main_ids
    if exit_code == 0 or main_failed != set(ids) or handle.get("verify_partial"):
        return _ordinary_ship_red(ctx, handle)
    ids = main_ids
    # td602151: a whole-suite deselect cannot fit the land wall.
    tree = Path(str(handle.get("worktree") or params.get("worktree") or ""))
    if full_fallback_flag() is None:
        return _ordinary_ship_red(ctx, handle)
    receipt = _checked_target_receipt(handle)
    selections = None
    if receipt is None:
        full = _checked_selection_full(tree, _admitted_head(ctx))
        if full is False:
            return _ordinary_ship_red(ctx, handle)
        if full is None:
            ctx.append_chunk(
                "job_event",
                "land_slice: the selector was unreadable (timeout or error) — "
                "counted as FULL; the full suite is deferred to the deploy gate",
            )
    else:
        kind, targets = receipt
        if targets is not None and kind == "static":
            selections = [targets]
        elif targets is not None and kind == "testmon":
            # Ship had already rebased when it selected the static leg.
            out = _selector_stdout(tree, 120, admitted=_admitted_head(ctx))
            head, _, static = (out or "").partition("\n")
            if head in {"testmon=0", "testmon=1"}:
                static_targets = _bounded_test_targets(static.splitlines())
                if static_targets is not None:
                    selections = [targets, static_targets]
    if selections is None:
        return _land_without_main_reds(
            ctx,
            handle,
            params,
            ids,
            why="the checked selection falls under the FULL exclusion path, "
            "so they are excluded from the gate — the land goes through "
            "--quick and the release gate keeps the suite",
        )
    deselects = [a for i in ids for a in ("--deselect", i)]
    # -n0 pins the replay serial: under xdist a leg whose whole selection
    # is the deselected ids exits 5 over a bare "no tests ran" with no
    # deselection count — indistinguishable from a wrapper failure to
    # _deselect_green — while serial pytest reports the "N deselected"
    # evidence. scripts/test's auto-serial check cannot pick -n0 on its
    # own: the -m value is a non-file positional, which fails its
    # all-positional-args-are-files test (review td824732).
    legs = [[*targets, "-n0", "-m", "not slow", *deselects] for targets in selections]
    try:
        verify = _launch_verify(
            tree,
            ids,
            phase="deselect",
            run_tree=tree,
            argv=legs[0],
            store=ctx.store,
            job_id=ctx.ref_id,
            admitted=_admitted_head(ctx),
        )
    except admission.Refused as exc:
        return _defer_admission_refused(ctx, handle, "deselect", exc)
    if verify is None:
        return _ordinary_ship_red(ctx, handle)
    verify["deselect_rest"] = legs[1:]
    # The new run owns the deselect log path. Its result is installed
    # only on failure, so a green run cannot be mistaken for a green ship.
    handle.pop("deselect_result", None)
    _promote_verify(handle, verify)
    ctx.append_chunk(
        "job_event",
        f"land_slice: {', '.join(ids)} red on origin/main too — running "
        "the checked selection minus them "
        f"({sum(map(len, selections))} explicit targets); "
        "--quick lands on its green",
    )
    ctx.set_meta(
        compute_handle=handle,
        compute_handle_released=False,
        deadline=verify["deadline"],
    )
    return False


def _land_without_main_reds(
    ctx: Any,
    handle: dict[str, Any],
    params: dict[str, Any],
    ids: list[str],
    *,
    why: str,
) -> bool:
    """Relaunch ``scripts/ship --quick`` once the main-red ``ids`` are
    out of the land's way — proven by a green deselect gate, or excluded
    because the checked selection IS the suite (td602151: no land runs
    the suite). The todo gets a ``handoff:`` note naming them FIRST —
    the land log dies with the worktree — then the same 1 h relaunch
    the FULL-selector fallback uses; no attempt is charged. A failed
    write is the ordinary red: ``--quick`` may not land with the
    exclusion unrecorded (td602837). ``why`` completes "the ids are
    not this branch's — {why}"."""
    compute_launch.check()
    todo_id = int(params.get("todo_id") or 0)
    tree = Path(str(handle.get("worktree") or params.get("worktree") or ""))
    subject = str(handle.get("subject") or "")
    try:
        _rs._append_comment(
            ctx.store,
            todo_id,
            f"{_rs._LANDER_HANDOFF_PREFIX} {', '.join(ids)} are red on "
            f"origin/main too — not this branch's; {why}. "
            "The reds are main's to fix.",
        )
    except Exception:
        log.warning(
            "land_slice: main-red note on td%d failed — --quick not relaunched",
            todo_id,
            exc_info=True,
        )
        return _ordinary_ship_red(ctx, handle)
    ctx.append_chunk(
        "job_event",
        f"land_slice: {', '.join(ids)} red on origin/main too — {why}; "
        "relaunching scripts/ship --quick",
    )
    _drop_exit_file(handle)
    fresh = _launch_ship(ctx, tree, "--quick", subject, carry=handle)
    if fresh is None:
        return True
    handle.clear()
    handle.update(fresh)
    if fresh.get("not_before"):
        return False  # parked by the preflight; its deferral set the meta
    ctx.set_meta(
        compute_handle=fresh,
        compute_handle_released=False,
        deadline=fresh["deadline"],
    )
    return False


def _repo_handle(ctx: Any, handle: Any) -> bool:
    """Whether ``handle`` (or the job's params) belongs to ``repo_land``:
    its ``lander`` says so, or the handle's or the job's ``repo`` is not
    the default (the no-land handle carries ``repo`` but no ``lander``)."""
    if isinstance(handle, dict):
        if handle.get("lander") == "repo_land":
            return True
        if handle.get("repo") not in (None, _lanes.DEFAULT_REPO):
            return True
    meta = getattr(ctx, "meta", None) or {}
    return _rs.job_repo(meta) != _lanes.DEFAULT_REPO


def _main_red_note(handle: dict[str, Any]) -> str:
    """Attribution only — ``poll`` adds the fix ask on the handoffs that
    still hold branch-side failing ids (gr823557, review td823623): a
    deferred, flaky or all-main-red hand-off must not read as a rebuild
    request."""
    ids = mask_secrets(", ".join(handle.get("main_red_ids", [])))
    return f"\n\nRed on main — not yours, do not fix: {ids}" if ids else ""


def _deselect_verdict(output: str, exit_code: int | None) -> str:
    footer = next(
        (
            line
            for line in reversed(_lines(output))
            if line.startswith(
                (
                    "scripts/test: FAIL",
                    "scripts/test: INCOMPLETE",
                    "scripts/test: INTERRUPTED",
                )
            )
        ),
        f"exit {'unknown' if exit_code is None else exit_code}",
    )
    return f"Deselect gate: {footer}"


#: Pytest's end-of-run counts, with or without the quiet-mode delimiters.
_PYTEST_BANNER_RE = re.compile(
    r"^(?:=+ )?((?:\d+ [a-z]+, )*\d+ [a-z]+|no tests ran) in [\d.]+s"
    r"(?: \([^)]*\))?(?: =+)?$"
)
_PYTEST_BANNER_PART_RE = re.compile(r"(\d+) ([a-z]+)")
_PYTEST_INCOMPLETE_RE = re.compile(
    r"\b(?:Interrupted|INTERNALERROR|crashed)\b|!!!", re.IGNORECASE
)
_PYTEST_ALL_DESELECTED_RE = re.compile(
    r"^collected ([1-9]\d*) items? / \1 deselected(?: / 0 selected)?$"
)
_RED_BANNER_CATS = frozenset({"failed", "error", "errors"})


def _deselect_green(output: str, exit_code: int | None) -> str | None:
    """Recover a green result when pytest finished before a wrapper failure."""
    lines = _lines(output)
    if failed_test_ids(output) or any(
        _PYTEST_INCOMPLETE_RE.search(line) for line in lines
    ):
        return None
    summary = next(
        (
            match[1]
            for line in reversed(lines)
            if (match := _PYTEST_BANNER_RE.fullmatch(line))
        ),
        "",
    )
    counts = {
        category: int(count)
        for count, category in _PYTEST_BANNER_PART_RE.findall(summary)
    }
    if counts.keys() & _RED_BANNER_CATS:
        return None
    if exit_code == 5:
        if counts.get("deselected") or (
            summary == "no tests ran"
            and any(_PYTEST_ALL_DESELECTED_RE.fullmatch(line) for line in lines)
        ):
            return "pytest deselected the entire selection (exit 5); treated as green"
    elif counts.get("passed"):
        return "pytest's final summary is clean (gr824689); treated as green"
    return None


def _mask_gate_output(output: str, handle: dict[str, Any], ids: list[str]) -> str:
    """Keep attributable summary lines when the log contains main reds."""
    if set(handle.get("main_red_ids", [])).intersection(failed_test_ids(output)):
        # An xdist traceback line has no reliable node ID.
        output = "\n".join(
            line for ident, line in _test_failure_lines(output) if ident in ids
        )
    return mask_secrets(output) or ""


def poll(ctx: Any, handle: Any) -> bool:
    """Detached poll half: ``False`` while ship runs; then the land record
    and cleanup (green) or the red path."""
    if _repo_handle(ctx, handle):
        from precis.workers import repo_land

        return repo_land.poll(ctx, handle)
    if not isinstance(handle, dict):
        ctx.record_failure(f"land_slice: malformed handle {handle!r}")
        return True
    # round 7a-2 (c): resumed launch evidence is read only from the lander's
    # own run dirs — a log or exit path in a tree, outside ops, or through a
    # symlink refuses the recovery before anything reads it
    foreign = _foreign_evidence(handle)
    if foreign:
        params = (getattr(ctx, "meta", None) or {}).get("params") or {}
        _fail(
            ctx,
            int(params.get("todo_id") or 0),
            params.get("lane"),
            f"resumed launch evidence is not the lander's own: {foreign}",
            handoff=(
                "land REFUSED: the saved handle names launch evidence outside "
                f"the lander's own run dirs ({foreign}); nothing was read from "
                "it (gr8888659). The re-minted land starts a fresh launch."
            ),
            attempt_free="infra-land",
            folder=FOLDER_KEEP,
        )
        return True
    if isinstance(handle.get("verify"), dict) and "launch_pending" in handle["verify"]:
        return _poll_verify(ctx, handle)
    if handle.get("not_before"):
        return _relaunch_when_due(ctx, handle)
    if isinstance(handle.get("verify"), dict):
        return _poll_verify(ctx, handle)
    # submit's ``no_land`` sentinel (gr648125): the branch carried
    # nothing — no commit ahead, no net diff — so no ship ran; the
    # nothing-new record below closes the todo done the same way.
    no_land = bool(handle.get("no_land"))
    deselect = handle.get("deselect_result")
    result = deselect or handle
    exit_code = 0 if no_land else _rs._read_exit(result)
    if exit_code is None and _process_alive(int(handle.get("pid") or 0)):
        # gr598110 item 4: while ship queues inside gate_slot_acquire the
        # wait is real queueing on the host, not gate time — the wall
        # clock starts when the gate starts, so each poll that finds the
        # wait folds the new wait time into the deadline and heartbeats
        # the position line. The deadline rides the handle (gr647913):
        # a re-adopted job resumes its own count — started_at + wall +
        # the waits observed — instead of restarting the wall at the
        # re-adopt poll.
        now_ts = _now().timestamp()
        seen = _phase_seen(handle, now_ts)
        waiting = gate_slot_waiting(_rs._read_log(handle))
        if waiting is not None:
            if handle.get("gate_wait") != waiting:
                handle["gate_wait"] = waiting
                ctx.append_chunk("job_event", f"land_slice: {waiting}")
            ctx.set_meta(
                compute_handle=handle,
                compute_handle_released=False,
                deadline=_wait_deadline(handle, seen, now_ts),
            )
        else:
            handle.pop("gate_wait", None)
            # polled_at rides the handle on every live poll, so the
            # wait's start is bounded by the last seen instant, never by
            # a worker restart's re-adoption.
            ctx.set_meta(compute_handle=handle, compute_handle_released=False)
        return False
    ctx.set_meta(compute_handle_released=True)

    params = (ctx.meta or {}).get("params") or {}
    todo_id = int(params.get("todo_id") or 0)
    number = _pr_param(params)
    default_branch = (
        f"slice/pr-{number}" if number is not None else _rs.slice_branch(todo_id)
    )
    branch = str(params.get("branch") or default_branch)
    lane = params.get("lane")
    tree = Path(str(handle.get("worktree") or params.get("worktree") or ""))
    subject = str(handle.get("subject") or "")
    log_text = _rs._read_log(result)
    status = ship_status(log_text)
    green = exit_code == 0 and (status is None or status == "shipped")

    if not green:
        all_ids = failed_test_ids(log_text)
        main_ids = set(handle.get("main_red_ids", []))
        ids = [ident for ident in all_ids if ident not in main_ids]
        # A host-side line outranks the ✖: when docker itself is broken the ✖
        # that follows blames the branch's lockfile (jo553514).
        cross = (
            host_refusal_line(log_text)
            or (None if deselect else cross_line(log_text))
            or (
                _deselect_verdict(log_text, exit_code)
                if deselect
                else (
                    f"scripts/ship exit {'unknown' if exit_code is None else exit_code}"
                    f"{f', SHIP_STATUS {status}' if status else ''}"
                )
            )
        )
        cross = mask_secrets(cross) or ""
        reason = f"ship of td{todo_id} red: {cross}"
        verdict = cross.partition(". Fix the failure above")[0] if all_ids else cross
        handoff = f"land FAILED on {branch}: {verdict}."
        if not all_ids:
            handoff += (
                " Fix it on the branch, commit, leave the tree clean; "
                "the lander re-runs scripts/ship."
            )
        # Gate output can echo credentials (env dumps, request URLs): mask
        # FIRST, then cut — a secret spanning the cut boundary can
        # otherwise leak a fragment. What rides the todo comment and the
        # job summary is already masked.
        masked_log = _mask_gate_output(log_text, handle, ids)
        errors = gate_error_lines(masked_log)
        detail = errors or gate_red_excerpt(
            masked_log + "\n✖" if deselect and masked_log else masked_log
        )
        if main_ids and not ids:
            handoff = (
                f"land FAILED on {branch}: {cross if deselect else CHECKED_RED_MARK}."
            )
        if errors:
            handoff += f"\n\nThe gate's error lines:\n{errors}"
        elif detail:
            # Nothing parsed — the excerpt is all the next session gets;
            # the land log dies with the worktree (gr573347).
            handoff += f"\n\nThe gate's output before the verdict:\n{detail}"
        # gr599427 (Reto 2026-11-08): a checked land the selector refuses
        # with FULL relaunches through the same ``--quick`` lane every
        # land uses, engine diffs included — no land runs the full local
        # gate; the release gate on /go is GitHub CI.
        fallback = full_fallback_flag()
        if (
            fallback
            and FULL_SELECTOR_MARK in cross
            and str(handle.get("flag") or _planned_flag(ctx.meta, params)) != fallback
        ):
            compute_launch.check()
            # The lane is refused, not the branch: relaunch through the
            # fallback lane (Reto 2026-11-05, me570388). No attempt is
            # consumed and no builder is asked to fix what the ship said
            # about itself.
            _drop_exit_file(handle)
            ctx.append_chunk(
                "job_event",
                f"land_slice: {cross} — relaunching scripts/ship "
                "--quick (changed test files and lint; the release gate on /go "
                "runs the full suite)",
            )
            # Carried onto the fresh handle so the green path's todo
            # comment can say the checked land fell back (td573580).
            handle["fell_back_full"] = True
            fresh = _launch_ship(ctx, tree, fallback, subject, carry=handle)
            if fresh is None:
                return True
            handle.clear()
            handle.update(fresh)
            if fresh.get("not_before"):
                return False  # parked by the preflight; its deferral set the meta
            ctx.set_meta(
                compute_handle=fresh,
                compute_handle_released=False,
                deadline=fresh["deadline"],
            )
            return False
        note = handle.pop("verify_note", None)
        if note:
            handoff += f"\n\n{note}"
        # gr573347 b: a checked selection red on test ids the diff does
        # not touch may partly not be the branch's — verify the outside
        # ids standalone, then on origin/main, before charging an
        # attempt. Any launch or probe trouble falls through to the
        # ordinary red — and leaves the ids it could not place recorded
        # as ``unverified_ids`` for the fix ask (review td823623).
        if (
            handle.get("verify_done") is None
            and (deselect or CHECKED_RED_MARK in cross)
            and todo_id > 0
            and ids
        ):
            compute_launch.check()
            changed = _diff_names(tree)
            if changed is None:
                # The diff read failed: no id can be placed inside or
                # outside it, so the probe has no subset to aim at and
                # every failing id's main status stays unverified.
                handle["unverified_ids"] = list(ids)
            elif probe_ids := [i for i in ids if i.split("::", 1)[0] not in changed]:
                # A mixed red (some ids inside the diff's files, some
                # outside) probes only the outside ids: main's reds are
                # named in the hand-off as not the builder's, the rest
                # stays the branch's (gr823557). The subset is computed
                # once — a second Git read that failed or came back empty
                # after a ref update would launch scripts/test with no
                # ids (review td823623).
                handle["verify_partial"] = len(probe_ids) != len(ids)
                handle.pop("unverified_ids", None)
                try:
                    verify = _launch_verify(
                        tree,
                        probe_ids,
                        phase="alone",
                        run_tree=tree,
                        store=ctx.store,
                        job_id=ctx.ref_id,
                        admitted=_admitted_head(ctx),
                    )
                except admission.Refused as exc:
                    return _defer_admission_refused(ctx, handle, "verify", exc)
                if verify is not None:
                    _promote_verify(handle, verify)
                    ctx.append_chunk(
                        "job_event",
                        (
                            "land_slice: checked selection red on ids inside "
                            "and outside the diff — re-running the outside "
                            f"ids {', '.join(probe_ids)} standalone to name "
                            "main's reds"
                            if handle.get("verify_partial")
                            else "land_slice: checked selection red only on "
                            "ids outside the diff — re-running "
                            f"{', '.join(probe_ids)} standalone before "
                            "charging the branch"
                        ),
                    )
                    ctx.set_meta(
                        compute_handle=handle,
                        compute_handle_released=False,
                        deadline=verify["deadline"],
                    )
                    return False
                # The probe itself would not launch: the outside ids'
                # main status stays unverified.
                handle["unverified_ids"] = probe_ids
        elif handle.get("verify_done") is None and ids:
            # No probe ran for this verdict. Only ids in changed files
            # can be assigned to the builder.
            changed = _diff_names(tree) or set()
            handle["unverified_ids"] = [
                i for i in ids if i.split("::", 1)[0] not in changed
            ]
        side = refusal_side(cross)
        if side is not None and RELEASE_BUSY_MARK in str(cross):
            # Another release push holds ship's round lock: run again
            # in a minute, on this wait's own counter.
            waits = int(handle.get("release_busy") or 0) + 1
            if waits <= MAX_RELEASE_BUSY_WAITS:
                return _defer_to_main(
                    ctx,
                    handle,
                    cross,
                    waits,
                    side=side,
                    backoff_s=RELEASE_BUSY_BACKOFF_S,
                    counter="release_busy",
                )
            reason, handoff = _blocked_handoff(branch, waits, cross, side)
        elif side is not None:
            # Main's or the host's state, not the branch's: park and retry
            # later, up to the cap.
            refusals = int(handle.get("main_refusals") or 0) + 1
            if refusals <= MAX_MAIN_REFUSALS:
                return _defer_to_main(ctx, handle, cross, refusals, side=side)
            reason, handoff = _blocked_handoff(branch, refusals, cross, side)
        else:
            # A gate the VM killed is host-side too (gr570133): the land
            # defers and retries under `gate_kills` — its own counter, the
            # shorter kill backoff, and the sweep on relaunch — never an
            # attempt, never a handoff. A bare exit 137 (ship SIGKILLed,
            # no mark in its log) is the same kill and rides the same
            # counter. An exit-137 past the cap is still outside the
            # diff — no attempt is burned — but the container's own
            # mem_limit is also 137, so the branch's own memory may be at
            # fault: it does NOT re-land on its own
            # (``meta.land_again_cap`` sends the tick to the ask, keeping
            # the blocked handoff that names the VM's or the branch's
            # memory, gr570187). An xdist crash retries once, then falls
            # through to the ordinary red: a repeated crash is
            # deterministic — a branch problem — and the ``[gwN] node
            # down:`` line xdist emits for it is not an infra mark.
            kill_line = gate_kill_line(log_text, exit_code)
            red_class: str | None = None
            kills = int(handle.get("gate_kills") or 0) + 1
            if kill_line is not None and "exited 137 (SIGKILL)" not in kill_line:
                # A repeated worker crash is deterministic — a branch
                # problem — so ``red_class`` stays ``None`` and the
                # ordinary red below burns an attempt (main's rule).
                if kills <= 1:
                    return _defer_to_main(
                        ctx,
                        handle,
                        f"gate worker crashed mid-run (xdist): {kill_line}",
                        kills,
                        side="host",
                        backoff_s=gate_kill_backoff_s(),
                        counter="gate_kills",
                    )
            elif kill_line is not None or exit_code == 137:
                kill_cross = f"{GATE_KILL_CROSS}: {kill_line or cross}"
                if kills <= MAX_GATE_KILL_RETRIES:
                    return _defer_to_main(
                        ctx,
                        handle,
                        kill_cross,
                        kills,
                        side="host",
                        backoff_s=gate_kill_backoff_s(),
                        counter="gate_kills",
                    )
                reason, handoff = _blocked_handoff(branch, kills, kill_cross, "gate")
                red_class = "gate infrastructure"
            else:
                red_class = infra_red(log_text, exit_code)
                if deselect and not ids:
                    red_class = red_class or "deselect without attributable failures"
            if red_class is not None:
                # Outside the diff (no attempt), but spent — the tick
                # goes to the ask rather than re-landing (gr570187).
                ctx.set_meta(land_again_cap=True)
        ctx.set_meta(exit_code=exit_code, ship_status=status)
        if main_ids:
            ctx.set_meta(
                main_red_ids=[mask_secrets(i) for i in handle["main_red_ids"]],
                branch_red_ids=[mask_secrets(i) for i in ids],
            )
        ctx.append_chunk(
            "job_summary",
            f"land_slice td{todo_id}: RED — {cross}\nsubject: {subject}\nlog: "
            f"{result.get('log')}{_main_red_note(handle)}"
            + (f"\n{detail}" if detail else ""),
        )
        tail = masked_log[-_TAIL_CAP:].strip()
        if side is None and red_class is None and is_conflict_refusal(cross):
            # Before ``_fail`` drops the folder: the paths git names are
            # only in the clone's index (gr741695).
            _stamp_conflict(
                ctx, todo_id, tree, params, onto=land_target(ctx.store, params, todo_id)
            )
        elif side is None and red_class is None:
            # Red on the diff: the build's validated failure (gr761723).
            _stamp_land_signal(ctx, params, "red")
        main_note = _main_red_note(handle)
        if ids and side is None and red_class is None:
            # Keep the action lists disjoint even when the diagnostics
            # above are capped or the main probe only has a partial result.
            unverified = set(handle.get("unverified_ids") or ())
            fix_ids = [i for i in ids if i not in unverified]
            check_ids = [i for i in ids if i in unverified]
            if fix_ids:
                main_note += f"\n\nFix these: {mask_secrets(', '.join(fix_ids))}"
            if check_ids:
                main_note += (
                    f"\n\nCheck on main first: {mask_secrets(', '.join(check_ids))}"
                )
        _fail(
            ctx,
            todo_id,
            lane,
            reason + (f"\n--- log tail ---\n{tail}" if tail else ""),
            handoff=handoff + main_note,
            attempt_free=red_class if side is None else None,
        )
        return True

    # gr561142: ship's nothing-new guard squashes nothing and then names
    # main's existing head on its ``landed on main:`` line. That sha is
    # another land's; it must not reach the todo, the gate or the logbook.
    no_diff = no_land or nothing_new(log_text)
    onto = None if no_diff else land_target(ctx.store, params, todo_id)
    sha = None if no_diff else _landed_sha(log_text, tree, onto)
    if sha is None and not no_diff:
        ctx.record_failure(
            f"land_slice: ship of td{todo_id} exited 0 but no landed sha could "
            f"be read (log {handle.get('log')}); check git log origin/{onto or 'main'}"
        )
        return True
    # Ship pushed the launcher's private mirror, not GitHub: place the
    # refs ship moved onto the real origin under the launch-tip lease —
    # verified against the sha ship reported — before any land record
    # names their shas (gr659929).
    try:
        _root: Path | None = _rs.slice_root()
    except Exception:
        _root = None
    mirror_in_play = _mirror_in_play(_root, todo_id, handle, ctx.store)
    synced = _sync_to_origin(ctx, handle, params, branch, expected_sha=sha, onto=onto)
    if synced is not None:
        return synced
    return _landed_finish(
        ctx,
        handle,
        params,
        sha=sha,
        exit_code=exit_code,
        status=status,
        # A pin-bump land ran ship with land_notify held (td659522 F7).
        notify_deferred=mirror_in_play
        or handle.get("notify_held") is True
        or _carries_pin(ctx.store, todo_id)
        or _holds_notify(ctx.store, todo_id),
    )


def _carries_pin(store: Any, todo_id: int) -> bool:
    """Whether ``todo_id`` is a pin-bump node (its meta carries a
    ``pin_bump`` record). Fails closed — ``True`` when the store cannot
    say: this guards ship's land_notify close, and holding the notify for
    a plain slice only moves its marks to the lander's deferred write."""
    try:
        return _pin_record(_rs._todo_ref(store, todo_id)) is not None
    except Exception:
        log.warning("land_slice: reading td%d's pin record failed", todo_id)
        return True


def _holds_notify(store: Any, todo_id: int) -> bool:
    """Whether the lander must write the subject's notification marks.

    A core todo or gripe keeps ship's old-table notifiers disabled; the
    lander writes their effects through each kind's gate after the land.
    Otherwise, a todo-build plan holds ship's land_notify because it
    would close a source todo its subject names, so the notify marks are
    held as for a pin-bump node and :func:`_deferred_notify` writes them
    with the source skipped. Fails closed like :func:`_carries_pin` —
    ``True`` when the store cannot say, so launch and poll agree and ship's
    notifier never closes a source because of a read error; holding the
    notify for a plain slice only moves its marks to the deferred write."""
    if todocore_read.on_core("todo") or todocore_read.on_core("gripe"):
        return True
    try:
        plan_tag = _plan_tag(store, todo_id)
        return plan_tag is not None and _plan_source_todo(store, plan_tag) is not None
    except Exception:
        log.warning("land_slice: reading td%d's plan source failed", todo_id)
        return True


def _pin_finish(store: Any, todo_id: int, sha: str | None) -> str | None:
    """td659522 step 4: the ``land_slice`` a ``pin_bump`` mints lands the
    pin node's own branch — :func:`pin_bump.finish` is its closing tail,
    run right before this land's record: ``meta.pin_bump`` ``state:
    "landed"`` plus the batch's ``fixes`` gripe resolution (without it
    the record would sit ``handed`` forever and
    the ``pin_bump/stale-open:{todo}`` alert would fire). A plain slice
    carries no pin record and is skipped; a no-diff reland finishes at
    the record's own commit. Never raises — the land is real, the record
    is a report; ``finish``'s own ``landed`` stamp is idempotent. The
    node is not closed here or by :func:`_record_land`: the ``landed``
    record is what the dispatcher's next ``pin_bump`` resumes into the
    gate image wait (td659522 F7)."""
    try:
        ref = _rs._todo_ref(store, todo_id)
        record = (getattr(ref, "meta", None) or {}).get("pin_bump")
        if not isinstance(record, dict):
            return None
        if todocore_read.on_core("todo"):
            return "pin: finish refused; pin_bump's writes are not on core yet"
        landed_sha = sha
        if landed_sha is None:
            from precis.workers import repo_land

            landed_sha = repo_land._hex(record.get("commit")) or None
        if landed_sha is None:
            return "pin: record present but no sha to finish at"
        from precis.workers.job_types import pin_bump

        pin_bump.finish(store, todo_id, landed_sha)
        return f"pin: record landed at {landed_sha[:9]}"
    except Exception:  # pragma: no cover — reported, the land stands
        log.warning("land_slice: pin finish for td%d failed", todo_id, exc_info=True)
        return "pin: finish FAILED"


def _mint_skill_edit(store: Any, todo_id: int, sha: str) -> str:
    """Mint one follow-up per landed diff, atomically with the source receipt."""
    from precis.plans.nodes import finish_mint

    chunks = _rs._todo_chunks(store, todo_id)
    handoffs = [
        c.text
        for c in chunks
        if c.chunk_kind == "todo_comment" and c.text.startswith("handoff:")
    ]
    ids = _rs.skills_named(handoffs[-1] if handoffs else None)
    if ids is None:
        return "skills: not stated"
    if not ids:
        return "skills: none"
    body = (
        f"Read landed diff `git show {sha}` from td{todo_id}.\n"
        f"Named skills: {', '.join(ids)}.\nRun each example on the live tool and correct drift. "
        "Escalate governs:factory skills and missing rulings to Reto."
    )
    plan_tag = _plan_tag(store, todo_id)
    if todocore_read.on_core("todo"):
        with store.pool.connection() as conn, conn.transaction():
            content = todocore_read.reader(conn)
            content.lock([todo_id], wait=True)
            source = todocore_read.one(content, todo_id)
            if source is None:
                raise RuntimeError(f"skill-edit source td{todo_id} disappeared")
            receipts = dict(todocore_read.value(source, "skill_edit_jobs") or {})
            if sha in receipts:
                return f"skills: follow-up td{receipts[sha]} already minted"
            minted = content.put(
                "todo",
                title=f"Update skills after td{todo_id}",
                parent=todo_id,
                text=body,
                data={
                    "task_class": "skill",
                    "op": "run_slice",
                    "skill_ids": list(ids),
                    "landed_sha": sha,
                },
                tags=[
                    "STATUS:open",
                    "skill-edit",
                    *([] if plan_tag else ["plan-root"]),
                ],
            )
            receipts[sha] = minted.id
            todocore_write.stamp(content, todo_id, {"skill_edit_jobs": receipts})
            finish_mint(store, minted.id, conn=conn, content=content)
        return f"skills: minted td{minted.id} for {', '.join(ids)}"
    with store.tx() as conn:
        row = todorows_locks.metadata(conn, ref_id=todo_id)
        if row is None:
            raise RuntimeError(f"skill-edit source td{todo_id} disappeared")
        receipts = dict((row[0] or {}).get("skill_edit_jobs") or {})
        if sha in receipts:
            return f"skills: follow-up td{receipts[sha]} already minted"
        ref = store.insert_ref(
            kind="todo",
            slug=None,
            title=f"Update skills after td{todo_id}",
            parent_id=todo_id,
            meta={
                "task_class": "skill",
                "op": "run_slice",
                "skill_ids": list(ids),
                "landed_sha": sha,
            },
            conn=conn,
        )
        store.add_tag(ref.id, Tag.closed("STATUS", "open"), set_by="system", conn=conn)
        store.add_tag(ref.id, Tag.open("skill-edit"), set_by="system", conn=conn)
        store.add_tag(
            ref.id, Tag.open(plan_tag or f"plan:{ref.id}"), set_by="system", conn=conn
        )
        store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=0,
                    text=body,
                    meta={"chunk_kind": "todo_body"},
                )
            ],
            conn=conn,
        )
        receipts[sha] = ref.id
        store.stamp_ref_meta(todo_id, {"skill_edit_jobs": receipts}, conn=conn)
        finish_mint(store, ref.id, conn=conn)
    return f"skills: minted td{ref.id} for {', '.join(ids)}"


def _stamp_land_signal(ctx: Any, params: dict[str, Any], result: str) -> None:
    """Record this land's ``result`` (``landed`` / ``red``) on the build
    job whose attempt ref it shipped — ``params.ref`` is
    ``refs/factory/build/<todo>/<job>`` (gr761723) — as that run's
    validated signal for the suitability ledger. No ref (a land minted
    before gr741695, a PR land) records nothing; a failed write only
    logs."""
    from precis.plans import outcome as _outcome

    job = _outcome.build_job_of_ref(params.get("ref"))
    if job is None:
        return
    try:
        _outcome.record_build_signal(
            ctx.store, job, "land", result, by_job=getattr(ctx, "ref_id", None)
        )
    except Exception:
        log.warning("land_slice: land signal on job %d failed", job, exc_info=True)


def _landed_finish(
    ctx: Any,
    handle: dict[str, Any],
    params: dict[str, Any],
    *,
    sha: str | None,
    exit_code: int | None,
    status: str | None,
    notify_deferred: bool = False,
) -> bool:
    """The green tail — the pin finish, the land record, the plan gate,
    the gripe rung, the logbook, cleanup, the PR close — shared by
    :func:`poll`'s ship-green path and :func:`_launch_ship`'s pre-ship
    already-landed finish (gr650484: ``status="already-landed"``, no
    ship log exists, ``exit_code`` is None). ``handle`` only needs
    ``worktree`` and ``subject`` (plus ``fell_back_full`` on the relaunch
    path).

    ``notify_deferred`` is the mirror lands' contract (review td660513
    finding 4): ship ran with ``PRECIS_LAND_NOTIFY=0`` so its
    land_notify wrote nothing — here, AFTER the origin sync verified
    the sha, the lander writes every handle the subject names."""
    todo_id = int(params.get("todo_id") or 0)
    number = _pr_param(params)
    default_branch = (
        f"slice/pr-{number}" if number is not None else _rs.slice_branch(todo_id)
    )
    branch = str(params.get("branch") or default_branch)
    tree = Path(str(handle.get("worktree") or params.get("worktree") or ""))
    subject = str(handle.get("subject") or "")
    landed = f"landed {sha[:9]} — {subject}" if sha else NO_DIFF_NOTE
    summary = [f"land_slice td{todo_id}: {landed}"]
    store = ctx.store
    # Also covers recovered/pre-ship finishes whose caller has no ship
    # environment or mirror handle from which to recover the held marks.
    notify_deferred = (
        notify_deferred
        or todocore_read.on_core("todo")
        or todocore_read.on_core("gripe")
    )
    # The first write after the land: the task's build floor is this land's
    # job id, so the attempt refs below it are harmless from here on even if
    # the worker dies before the land record or the cleanup (the cleanup
    # stamps it again with the rest).
    floor = _land_floor(tree)
    if floor is not None:
        try:
            _rs._stamp_todo(store, todo_id, {BUILD_FLOOR_KEY: floor})
        except Exception as exc:  # pragma: no cover — the cleanup stamps it again
            log.warning(
                "land_slice: build floor of td%d failed", todo_id, exc_info=True
            )
            summary.append(f"build floor: stamp FAILED ({exc})")
    if sha is not None:
        # The build's validated success (gr761723), after the floor — the
        # first write after the land; a no-diff land says nothing about
        # the build's work.
        _stamp_land_signal(ctx, params, "landed")
        try:
            skill_note = _mint_skill_edit(store, todo_id, sha)
            summary.append(skill_note)
            if skill_note == "skills: not stated" and _newest_comment(
                store, todo_id
            ) != ("skills: not stated"):
                _rs._append_comment(store, todo_id, skill_note)
        except Exception as exc:
            log.warning(
                "land_slice: skill-edit mint for td%d failed", todo_id, exc_info=True
            )
            summary.append(f"skills: follow-up FAILED ({exc})")
    if sha is not None and (findings := params.get("review_followups")):
        try:
            count = _file_review_followups(store, todo_id, sha, findings)
            summary.append(f"review: {count} new follow-up gripes filed")
        except Exception as exc:
            log.warning(
                "land_slice: follow-ups for td%d failed", todo_id, exc_info=True
            )
            summary.append(f"review: follow-up filing FAILED ({exc})")
    try:
        pin_note = _pin_finish(store, todo_id, sha)
        if pin_note is not None:
            summary.append(pin_note)
        wrote = _record_land(store, todo_id, sha, subject)
        summary.append(
            "todo: "
            + (", ".join(wrote) + " written" if wrote else "land_notify did it")
        )
        if handle.get("fell_back_full"):
            # td573580 review: a checked land the FULL selector sent
            # through --quick says so in plain words on the todo.
            _rs._append_comment(
                store,
                todo_id,
                "checked wanted, selector FULL, landed --quick — the "
                "release gate runs the suite",
            )
            summary.append("todo: checked→quick fallback noted")
        if handle.get("raced_after_green"):
            # gr813863: the gate ran and was green; the land itself went
            # through --quick on the main that had moved meanwhile.
            _rs._append_comment(
                store,
                todo_id,
                "checked gate green, the push lost the race to main, landed "
                "--quick on the moved main — the release gate runs the suite",
            )
            summary.append("todo: raced checked→quick land noted")
    except Exception as exc:  # pragma: no cover — the land is real; report it
        log.warning("land_slice: land record on td%d failed", todo_id, exc_info=True)
        summary.append(f"todo: land record FAILED ({exc})")
    if notify_deferred and sha is not None:
        # Ship's land_notify and gripe-note were held
        # (PRECIS_LAND_NOTIFY=0 / PRECIS_GRIPE_NOTE=0): write the
        # subject's other handles now that origin holds the sha.
        try:
            summary += _deferred_notify(store, subject, sha, todo_id, tree)
        except Exception as exc:  # pragma: no cover — reported, land stands
            log.warning(
                "land_slice: deferred notify for td%d failed",
                todo_id,
                exc_info=True,
            )
            summary.append(f"deferred handles: notify FAILED ({exc})")
    gate_id = None
    # ``sha`` is what THIS land pushed; ``gate_sha`` is what the plan's
    # gate ends up holding — the recovered prior land's on a no-diff
    # reland (gr576154). The gripe verify comment and the PR close ride
    # ``gate_sha``: the work is on main under that sha whichever land
    # pushed it.
    gate_sha = sha
    try:
        gate_id = pending_gate(store, todo_id)
        if gate_id is None:
            summary.append("gate: no pending sha-in-prod gate blocked-by this todo")
        elif sha is None:
            # gr576154: a reland after a land that pushed but died before
            # its gate write squashes nothing — the todo's own landed:
            # comment still names the sha the gate waits on.
            prior = _landed_comment_sha(store, todo_id)
            if prior is not None:
                summary += _source_landed_first(store, todo_id, prior, subject)
                _write_gate(store, gate_id, prior, todo_id)
                gate_sha = prior
                summary.append(
                    f"gate td{gate_id}: sha-in-prod sha set to {prior[:9]} "
                    "(from the todo's landed comment — the reland squashed "
                    "nothing)"
                )
            else:
                summary.append(
                    f"gate td{gate_id}: left pending — no sha landed (the work "
                    "is already on main; the plan decides what the gate waits "
                    "for)"
                )
        else:
            summary += _source_landed_first(store, todo_id, sha, subject)
            _write_gate(store, gate_id, sha, todo_id)
            summary.append(f"gate td{gate_id}: sha-in-prod sha set to {sha[:9]}")
    except Exception as exc:  # pragma: no cover — reported, the land stands
        log.warning("land_slice: gate write for td%d failed", todo_id, exc_info=True)
        summary.append(f"gate: write FAILED ({exc})")
    plan_tag = _plan_tag(store, todo_id)
    try:
        # gr561932: the land that fills the plan's gate is the fix; it moves
        # the gripe the plan is about to the verify rung, as a session
        # would. A brief node's land (a spec test) fills no gate and leaves
        # the gripe alone.
        if gate_id is not None and gate_sha is not None and plan_tag is not None:
            gripe_id = _plan_gripe(store, plan_tag)
            if gripe_id is not None:
                summary.append(
                    _notify_gripe(store, gripe_id, gate_sha, subject, todo_id)
                )
    except Exception as exc:  # pragma: no cover — reported, the land stands
        log.warning("land_slice: gripe notify for td%d failed", todo_id, exc_info=True)
        summary.append(f"gripe: notify FAILED ({exc})")
    try:
        if plan_tag is not None:
            # gr548800: a landed slice is a quest-logbook milestone.
            root_id = int(plan_tag[5:])
            log_plan_event(
                store,
                todo_id,
                f"slice td{todo_id} {landed}",
                entry_type="milestone" if sha else "observation",
                root=root_id,
            )
    except Exception as exc:  # pragma: no cover — reported, the land stands
        log.warning("land_slice: logbook write for td%d failed", todo_id, exc_info=True)
        summary.append(f"logbook: write FAILED ({exc})")
    cleanup = _cleanup(tree, branch, todo_id, store, journal=_journal_of(ctx))
    summary += cleanup
    closed_pr = None
    try:
        closed_pr = _pr_to_close(store, dict(params), todo_id)
        if closed_pr is None:
            pass
        elif gate_sha is None:
            summary.append(f"PR #{closed_pr}: left open — nothing landed")
            closed_pr = None
        else:
            summary.append(_close_pr(store, closed_pr, todo_id, gate_sha))
    except Exception as exc:  # pragma: no cover — reported, the land stands
        log.warning("land_slice: PR close for td%d failed", todo_id, exc_info=True)
        summary.append(f"PR close FAILED ({exc})")
    ctx.set_meta(
        exit_code=exit_code,
        ship_status=status or "shipped",
        land_subject=subject,
        landed_sha=sha,
        gate_id=gate_id,
        cleanup=cleanup,
        closed_pr=closed_pr,
    )
    ctx.append_chunk("job_summary", "\n".join(summary))
    ctx.set_status("succeeded")
    return True


def _push_branch(tree: Path, branch: str, sha: str | None = None) -> str:
    """Push ``<branch>`` to origin's hidden ``refs/factory/<branch>``
    (:data:`~precis.plans.templates.SLICE_REF_NS`) under the factory
    credential — until then the branch lives only on this host, so a
    killed land's commit would die with a worktree reap (gr598110,
    jo595597). Never ``refs/heads/``: GitHub would list the branch and
    offer a "Compare & pull request" for it (Reto 2026-11-15). Never from
    ``tree``'s own gitdir: the tree's config and hooks are
    branch-written, so a planted ``hooks/pre-push`` or a
    ``url.insteadOf`` redirect would meet the token (review td660513
    finding 2) — the push runs in a fresh ops repo that borrows the
    object store by alternates. One note for the job event; never
    raises.

    The push is lease-guarded (gr665602, after gr658662): a slice branch
    is factory-owned with one writer, so a rebased re-push of a slice
    already on origin must overwrite our own earlier push — a plain push
    is rejected non-fast-forward and burned the whole retry ladder. No
    launch tip of ``slice/<id>`` is recorded anywhere (the mirror's launch
    tips cover the land refs, not the slice branch), so the lease names
    the tip ``ls-remote`` reads immediately before the push: an empty
    expectation when the branch is not on origin yet. A move between that
    read and the push is refused (``lease refused``) and still fails the
    caller; an unreadable origin falls back to the plain push. The note
    carries ``(replaced)`` when the push overwrote a tip origin already
    held (an amended/rebased build whose earlier push is stale,
    gr663738).

    ``sha`` pushes that commit instead of the local branch tip: the
    park-save's WIP snapshot (:mod:`precis.workers.slice_park`) rides the
    same ref without moving the local branch."""
    ops: Path | None = None
    remote: dict[str, str] | None = None
    try:
        root = _rs.slice_root()
        url = _github_url(root)
        if url is None:
            return f"branch push of {branch}: skipped (no trusted origin url)"
        if sha is None:
            sha = (
                _git(["rev-parse", f"refs/heads/{branch}"], tree).stdout or ""
            ).strip()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return f"branch push of {branch}: FAILED (no local sha)"
        env = _factory_git.git_auth_env(base=land_env())
        gitdir = _worktree_gitdir(tree)
        common = _git_common_dir(gitdir, tree) if gitdir else None
        dirs = [common / "objects"] if common else []
        ops = _factory_git_mirror._ops_repo(
            _factory_git_mirror.mirror_root(root), *dirs, env=env
        )
        if ops is None:
            return f"branch push of {branch}: FAILED (no ops repo)"
        remote = _factory_git_mirror.ls_remote(
            url, (branch,), env=env, namespace=SLICE_REF_NS
        )
        lease: list[str] = []
        if remote is not None:
            lease = [
                f"--force-with-lease={SLICE_REF_NS}{branch}:{remote.get(branch, '')}"
            ]
        proc = _factory_git_mirror._run(
            [
                "git",
                *_factory_git_mirror.TRUSTED_ARGS,
                "-C",
                str(ops),
                "push",
                url,
                f"{sha}:{SLICE_REF_NS}{branch}",
                *lease,
            ],
            cwd=ops,
            env=_factory_git_mirror.trusted_env(env),
            timeout=120.0,
        )
    except Exception as exc:
        return f"branch push of {branch}: FAILED ({exc})"
    finally:
        _factory_git_mirror._drop_ops(ops)
    if proc.returncode == 0:
        prior = (remote or {}).get(branch, "")
        replaced = " (replaced)" if prior and prior != sha else ""
        return f"branch push of {branch}: on origin{replaced}"
    err_full = (proc.stderr or proc.stdout or "").strip()
    err = err_full[:200]
    # The "(stale info)" marker trails the full ref line — check the
    # UNTRUNCATED stderr or a long origin url pushes it past 200 chars
    # (real-git coverage, review td676510).
    if "stale info" in err_full:
        seen = (remote or {}).get(branch, "absent")[:9]
        return (
            f"branch push of {branch}: FAILED (lease refused — {branch} moved "
            f"on origin since {seen}: {err})"
        )
    return f"branch push of {branch}: FAILED ({err})"


#: The wall-deadline kill's timed-out verdict (gr647914): ``ssh_node``
#: merges these into the ``swept:wall-timeout`` terminalize write
#: (``JobTypeSpec.deadline_kill_meta``). ``attempt_free == "infra-land"``
#: keeps the kill off the attempt count — the deadline, not the diff,
#: ended the land — and ``land_again_cap`` parks the run at the plan
#: tick's "land again (no builder)" ask: the SIGTERMed ship may already
#: have merged, so nothing may auto re-land the possibly half-landed
#: branch. ``red_class`` is the distinct verdict the ask's wording reads.
DEADLINE_KILL_META: dict[str, Any] = {
    _rs.ATTEMPT_FREE_KEY: "infra-land",
    "red_class": "timed-out",
    "land_again_cap": True,
}


def kill(ctx: Any, handle: Any) -> None:
    """Wall-clock / operator kill: SIGTERM the live phase's process group —
    a running verify's during verify, ship's otherwise (a ship that
    already exited must never be signaled: the pgid may have been
    reused) — then drop the main-probe worktree and stack the job meta
    recorded (:func:`_start_main_verify` writes them before the add), so a
    killed land leaves neither behind. The branch is not pushed any more
    (gr741695; it was, so a worktree reap could not lose the land's
    commit — gr598110): the commit to land lives in the hub, and the
    land's clone holds nothing else. The clone itself is left for the
    host sweep, which settles a terminal land's folder as holding nothing
    (``run_slice``'s ``settle``) and drops it once no ship is behind it.
    A handle naming the worker's own pid or
    process group is never signaled (td652194: a pre-launch stamp once
    carried the worker's pid into an adopted handle)."""
    if _repo_handle(ctx, handle):
        from precis.workers import repo_land

        return repo_land.kill(ctx, handle)
    if isinstance(handle, dict):
        verify = handle.get("verify")
        live = verify if isinstance(verify, dict) else handle
        pgid = int(live.get("pgid") or live.get("pid") or 0)
        own = {os.getpid(), os.getpgrp()}
        if pgid in own or int(live.get("pid") or 0) in own:
            log.warning("land_slice: kill refused — handle names the worker (%d)", pgid)
        elif pgid > 1:
            try:
                _rs._signal_group(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except PermissionError:
                # The pgid now belongs to another user's process (reused
                # after ship exited): not ours to signal, so skip it.
                log.warning("land_slice: kill skipped — pgid %d is not ours", pgid)
    probe = (getattr(ctx, "meta", None) or {}).get("main_probe") or {}
    tree = str(probe.get("tree") or "")
    if not tree:
        return
    # round 7a-2 (e): only the probe (and stack) this land's journal names
    journal = _journal_of(ctx)
    if not _journal_has(journal, "main_probe", tree):
        return
    stack = str(probe.get("stack") or "")
    if _journal_has(journal, "compose", stack) and stack.startswith(
        _slice_stacks.SLICE_PREFIX
    ):
        _evict_stack(stack, volumes=True)
    try:
        root = _rs.slice_root()
    except RuntimeError:
        return
    _git(["worktree", "remove", "--force", tree], root)


SPEC = JobTypeSpec(
    name=NAME,
    params_schema=PARAMS_SCHEMA,
    compatible_executors=COMPATIBLE_EXECUTORS,
    requires=REQUIRES,
    description=DESCRIPTION,
    validate_submit=validate_submit,
    validate_submit_core_ready=True,
    submit=submit,
    poll=poll,
    reconcile=reconcile,
    kill=kill,
    deadline_kill_meta=DEADLINE_KILL_META,
    wall_seconds=wall_seconds,
)


__all__ = [
    "ALREADY_LANDED_WINDOW",
    "BUILD_REF_KEY",
    "CHECKED_RED_MARK",
    "COMPATIBLE_EXECUTORS",
    "CONFLICT_KEY",
    "CONFLICT_MARKS",
    "DEADLINE_KILL_META",
    "DESCRIPTION",
    "DRIFT_PROBE_TIMEOUT_S",
    "GATE_KILL_137_RE",
    "GATE_KILL_BACKOFF_S",
    "GATE_KILL_CROSS",
    "GATE_KILL_XDIST_RE",
    "HOST_REFUSAL_MARKS",
    "HOST_STATE_ENV_NAMES",
    "INDEX_LOCK_STALE_S",
    "INDEX_LOCK_WAIT_S",
    "LAND_LOCK_FILE",
    "LAND_LOCK_TODO_FILE",
    "MAIN_REFUSAL_BACKOFF_S",
    "MAIN_REFUSAL_MARKS",
    "MAX_GATE_KILL_RETRIES",
    "MAX_MAIN_REFUSALS",
    "NAME",
    "PARAMS_SCHEMA",
    "PREFLIGHT_HELPER_REL",
    "PREFLIGHT_LIB_REL",
    "REQUIRES",
    "SHIP_LOCK_DIR",
    "SPEC",
    "SUBJECT_CAP",
    "SWEEP_INDEX_LOCK_STALE_S",
    "UNKNOWN_GATE_CROSS",
    "cross_line",
    "failed_test_ids",
    "gate_error_lines",
    "gate_kill_backoff_s",
    "gate_kill_line",
    "gate_red_excerpt",
    "host_refusal_line",
    "index_lock_stale_s",
    "index_lock_wait_s",
    "is_conflict_refusal",
    "is_host_refusal",
    "is_main_refusal",
    "kill",
    "land_target",
    "landed_short",
    "outside_diff_ids",
    "pending_gate",
    "poll",
    "reconcile",
    "refusal_backoff_s",
    "refusal_side",
    "ship_bin",
    "ship_python",
    "ship_status",
    "squash_subject",
    "submit",
    "validate_submit",
    "wall_seconds",
    "with_handle",
]
