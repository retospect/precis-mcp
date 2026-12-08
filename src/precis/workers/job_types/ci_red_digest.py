"""``ci_red_digest`` — the red run's digest as a ``brief:`` for the fixer.

The ``digest`` node of the ``release-fix`` loop body
(:func:`precis.plans.templates.mint_release_fix`, td573431). Mechanical,
no LLM; a detached submit/poll pair under ``ssh_node``, the same launcher
as ``release_cut`` — the script runs in the checkout the cut ran in,
pinned to that host the same way.

* Normal mode (``params.todo_id``, the digest node): the newest
  ``release.ci_verdicts`` row whose sha prefix-matches the plan's cut and
  whose verdict is ``red`` with a run id names the check.yml run
  (:func:`precis.plans.gates.read_ci_verdicts`); none fails the job and
  the plan tick's retry cap files the ask. ``scripts/ci-failed <run_id>``
  digests the failed jobs; on exit 0 the job posts one ``brief:``
  comment — the header line, the digest through
  :func:`precis.utils.secret_scan.mask_secrets` capped at
  :data:`_DIGEST_CAP`, the ranked changed-files table of
  :mod:`precis.plans.red_suspects` (gr595552 — every file changed since
  the last green build with its diff stat, range commits, ledger
  handles, the failure-path flag, and the range's changed symbols per
  the python kind's diff — every file row every time: the brief is the
  fixer's only copy of it, so the cap bounds the failure evidence,
  never the table; the symbol list gets :data:`_SYMBOL_ROOM`), and the
  fix-forward rule — on every live
  ``run_slice`` todo ``blocked-by`` the digest node (none found fails the
  job). The fixer's slice session reads it through
  ``run_slice._brief_parts``. **Clusters** (release-train T1): a digest
  is split by the failing ``src`` module an id's assertion line names
  (a ``src/…py`` path, or the module an ``ImportError`` /
  ``ModuleNotFoundError`` names — test files that fail on one module's
  import are one cluster), else by test file
  (:func:`cluster_failures`, at most :data:`_CLUSTER_CAP`); with more
  than one cluster each fix node gets one cluster's brief — the
  iteration's ``fix`` the first, one sibling minted per further cluster
  (``templates.mint_release_fix_clusters``, each also blocking the
  restamp node) — so the fixers run in parallel. A digest that could not
  parse every id (``red_waiver.parse_failures`` problems, gr681901)
  still clusters the ids it did parse and adds one catch-all cluster per
  flagged section (:func:`_clusters_of`, keyed ``job <name>``; ``run
  <id>`` for a problem no section owns), so every failing shard gets a
  fixer. With both kinds present their briefs split the unlisted
  failures one way (td730820): a section catch-all owns every failure
  its section's log shows, the run-wide one only failures no flagged
  section owns. A digest with no parsed id at all keeps one brief.
  **Owner mode** (setting ``release.fix_mode``, Reto 2026-11-20; read by
  :func:`precis.plans.release.fix_mode`): ``clusters`` (default, and what
  an unknown value or failed read falls back to) is the split above;
  ``owner`` gives every test-red iteration ONE fixer; ``escalate`` splits
  iteration 1 and gives iteration 2 and later the one fixer — the
  iteration is the digest todo's ``(iteration N)`` title suffix, none
  meaning 1 (:func:`_owner_mode`). The first fix node gets the whole
  brief (:func:`_owner_done`) — scope paragraph, a group index of the
  mechanical clusters it is not bound by, the digest, the suspects table
  and the owner rule (:data:`_OWNER_RULE`, which sends it to
  :data:`RELEASE_FIX_RUNBOOK` and asks for ``unfixed:`` / ``gripe:``
  lines) — without :data:`OTHER_CLUSTERS_MARKER`, since every id is its
  own; it is pinned to the ladder's top rung the way ``plan_dispatch``
  pins a deep review fix (``meta.op.params``, so the spend caps still
  apply) and stamped ``meta.release_fix_owner``; every other target
  closes ``no-op`` and no sibling is minted. A retried digest of the
  same run finds the stamp and posts nothing again. The digest
  reads the newest red run on ``meta.release.sha``: the cut, or — after
  a fix round's restamp (``ci_verdict_poll`` restamp mode) — the release
  head, so a second red digests the head's run, never the cut's. A fix
  node carrying ``meta.land_target`` gets the release-branch rule
  (:data:`_RELEASE_RULE`) instead of the main-land one. A run still in progress prints the ``no
  failed-job log lines yet`` marker instead: the job parks its handle on
  ``not_before`` (:func:`_park_for_run`, land_slice's deferral —
  ``ssh_node`` wires no ``ctx.defer``) and re-digests, so a brief always
  reflects a finished run; past :data:`_PARK_CAP` waits the job fails
  "still in progress" and the tick re-dispatches within the node's
  retries. A *completed* run it can digest nothing of — the marker
  without ``yet``: every job cancelled, skipped or infra-killed, or the
  run never started one (a startup failure, ``jobs=[]``) — is an
  INFRASTRUCTURE red, not a test red (gr611682, the coordinator ruling):
  the fix node never closes ``no-op`` on it — closing it let the loop
  re-cut and republish the same sha, so the same jobless run re-read as
  red in successive iterations. :func:`_infra_done` re-reads the
  run live instead: green now → record the green and close the fix
  nodes moot; the run's head not the current release head → superseded
  (gr685062), no rerun and no park — close the fix nodes moot and
  succeed, never firing a rerun that would cancel the live gate run on
  the current head through the branch concurrency group; still red →
  fire ``gh run rerun`` once per run
  (``--failed`` only when failed jobs exist — it cannot re-fire jobs
  that never concluded) and park on the rerun, so the loop waits
  without burning an iteration; a run that stays infra past
  :data:`_PARK_CAP` fails the job so the tick retries, then files the
  coordinator ask (:data:`COORDINATOR_ASK_KEY`). A digest whose
  ``== job ==`` sections are all blind (the
  ``(no signal lines`` tail — the shared stream carrying only step
  headers, gr587536) is never posted: the job first re-reads the failed
  jobs' own logs through ``gh api actions/jobs/<id>/logs``
  (:func:`_jobs_logs_rescue`) and appends the failure lines it finds —
  reserved the tail room under :data:`_DIGEST_CAP` so a long blind dump
  cannot push them off the brief; still blind, it posts a ``blocked:``
  note on the plan and each fix node and fails instead, so no session
  is claimed on an empty brief — the tick's retry cap files the ask.
  **The red-test waiver** (:mod:`precis.plans.red_waiver`, setting
  ``release.red_waiver``, Reto 2026-11-10) is tried on a real TEST red
  before the brief is posted — never on an infra red, ruled above: a
  complete run (completed — an in-progress one parks the digest via
  :func:`_park_for_run` and re-reads; every job success/failure/skipped;
  no failed-first or collection error, ids matching the pytest counts), 1-2 parsed failing ids, none
  and no cut-range path on the hard-stop lists, an attributable culprit
  commit, no id on a still-unfixed waiver gripe. Granted, the job files the
  ``broken-build`` gripe, records the cut's verdict as waived
  (green for the gate), closes the iteration's fix/restamp/poll nodes
  ``waived: gr<N>`` and succeeds — no brief, no fix session;
  every step of the decision lands in the job summary. Refused (the
  summary names the reason), the loop runs as before.
* Probe mode (``params.probe`` + ``params.run_id``; ``todo_id``
  optional): ``scripts/ci-failed <run_id> --probe`` prints one
  ``probe: status=<code> accepted-permissions=<value|absent> run=<id>``
  line — what the factory's GitHub credential (the ``gh`` env the shared
  launcher installs, ``release_cut._launch``) may read on the run's logs
  endpoint. The line lands in the job summary and ``meta.ci_probe``.
  Submitted by hand (the coordinator) against any recent run id, it
  names the permission line the token needs (td573240).

A non-zero exit in either mode fails the job with the log tail. Refused
while ``PRECIS_FACTORY=off``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from precis.plans import lanes as _lanes
from precis.plans import red_suspects as _suspects
from precis.plans import red_waiver as _waiver
from precis.plans import release as _release
from precis.utils.secret_scan import mask_secrets
from precis.workers import compute_launch
from precis.workers import factory_git as _factory_git
from precis.workers.job_types import ci_verdict_poll as _cvp
from precis.workers.job_types import release_cut as _rc
from precis.workers.job_types import run_slice as _rs

log = logging.getLogger(__name__)

NAME = "ci_red_digest"

#: Digesting a finished run's failed-job logs is a short read; the wall
#: only covers a stuck ``gh``.
_DEFAULT_WALL_S = 10 * 60
#: The brief's digest cap — a shard dump still lands as one comment.
_DIGEST_CAP = 12000
#: Room for the changed-symbol tail under the changed-files table. The
#: table's file rows always post whole (td655162); the symbol list is the
#: part that grows with the range — r340's was 57 kB of a 65 kB block,
#: read by every session of every fix node (gr738762).
_SYMBOL_ROOM = 6000

_RUN_ID_RE = re.compile(r"[0-9]+")
_PROBE_RE = re.compile(
    r"^probe: status=(\S+) accepted-permissions=(.*) run=([0-9]+)\s*$",
    re.MULTILINE,
)

#: ``scripts/ci-failed`` prints this (without ``yet``) when a *completed*
#: run left it nothing to digest — every job cancelled, skipped or
#: infra-killed, or the run never started one (a startup failure,
#: ``jobs=[]``). That is an infrastructure red, not a test red (gr611682,
#: the coordinator ruling): :func:`_infra_done` owns it — the fix node
#: never closes ``no-op`` and the loop never re-cuts the same sha on it.
#: The in-progress variant (:data:`_STILL_RUNNING`) shares this prefix
#: and is checked first.
_NO_LINES = "no failed-job log"

#: A run still in progress with nothing failed yet — a superset of
#: :data:`_NO_LINES`. It is a deferral, never a ruling: the digest
#: parks on ``not_before`` and re-reads the run until it carries a failed
#: job or completes (the completed marker then takes the infra ruling).
_STILL_RUNNING = "no failed-job log lines yet"

#: Wait between digests while the run is still in progress
#: (``ci_verdict_poll``'s poll interval), and how many parks one digest
#: may take before the job fails "still in progress" — the tick
#: re-dispatches within the node's retries.
_PARK_INTERVAL = timedelta(minutes=10)
_PARK_CAP = 6

#: ``not_before``'s timestamp shape in a parked handle (land_slice's).
_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"

#: ``gh run view --json`` fields the infra ruling reads live at decision
#: time — a rerun landing between the ``ci-failed`` read and this one
#: changes the answer: status/conclusion (green now?), the jobs list
#: (a jobless or skipped-only run is gr611682's startup failure) and the
#: attempt counter (``attempt`` ≥ 2 means a rerun was already fired — by
#: this node or by hand — so never fire another). ``headSha`` feeds the
#: superseded guard (gr685062): the rerun may only fire when the run's
#: head IS the current release head.
_RUN_STATE_JSON = "status,conclusion,jobs,attempt,headSha"

#: The digest node's once-per-run marker, ``meta.<key> = {run_id, at}``:
#: a node that already fired ``gh run rerun`` for a run never fires it
#: again — the marker on the node's meta survives a job re-dispatch
#: where the compute handle's fields do not.
_INFRA_RERUN_KEY = "ci_infra_rerun"

#: The job-meta stamp :func:`_infra_blocked` leaves on the job it fails
#: (``plan_dispatch`` reads the same key, restated): a run still infra
#: past the park cap, or a ``gh run rerun`` the credential refused, is a
#: persistent infrastructure failure — the retry-cap ask files on the
#: ``ask-coordinator`` channel, never to a lane retry.
COORDINATOR_ASK_KEY = "coordinator_ask"

#: A completed run whose conclusion is one of these is green — the same
#: set ``ci_verdict_poll`` records its green verdict on.
_OK_CONCLUSIONS = _cvp.OK_CONCLUSIONS

#: A GitHub auth refusal in the script's captured output — the factory
#: token cannot read the run's logs. The failure names the probe, which
#: reports the credential's permission line on the same endpoint.
_AUTH_RE = re.compile(
    r"HTTP (401|403)\b|Bad credentials|Resource not accessible",
    re.IGNORECASE,
)

#: The fixer's rule, the last line of every brief this job posts. The
#: ``moot:`` tail (gr597599) names the escape ``run_slice._fix_moot``
#: honors: a fix already on main needs no session diff.
_RULE = (
    "Fix forward on main; never skip, xfail or loosen a test. Land the "
    "fix with scripts/ship --quick. If the ids "
    "are already green on origin/main, finish with `moot: <sha>` and "
    "no commit."
)

#: The rule's release-train form (release-train T1): a fix node whose
#: ``meta.land_target`` names ``release/r<N>`` works on that branch and
#: lands on it, never main; its ``verified:`` escape names the branch
#: (``run_slice._FIX_VERIFIED_GREEN_RE``).
_RELEASE_RULE = (
    "Fix forward on {target}; never skip, xfail or loosen a test. Your "
    "worktree is cut from origin/{target}: commit the fix on the slice "
    "branch and the lander lands it onto {target}, never main. If your "
    "ids already pass on origin/{target}, finish with `verified: <ids> "
    "green on origin/{target}` and no commit."
)

#: The fixer's memory of the release-fix build process: the owner brief
#: sends the session to read it first and to add a trap line it hits.
RELEASE_FIX_RUNBOOK = "docs/runbooks/release-fix.md"

#: What the owner's rule adds to the cluster rules above: the owner reads
#: the runbook, and reports what it left red and what the pipeline got
#: wrong in lines the dispatcher files (the escape lines stay verbatim —
#: ``run_slice._fix_moot`` matches them).
_OWNER_TAIL = (
    f" Read {RELEASE_FIX_RUNBOOK} in your worktree first — it is the "
    "fixer's memory of the build process; add a line under Traps in the "
    "same commit if you hit one that is not listed. In your final message "
    "write `unfixed: <test id> — <why>` for any id you leave red, and "
    "`gripe: <what ran, what you expected, what happened>` on one line for "
    "each defect in the pipeline itself (lander, lint, digest, CI "
    "infrastructure, the runbook); the dispatcher files those."
)
#: The owner's rule, main and release forms (:data:`_RULE`,
#: :data:`_RELEASE_RULE` plus the tail).
_OWNER_RULE = _RULE + _OWNER_TAIL
_OWNER_RELEASE_RULE = _RELEASE_RULE + _OWNER_TAIL

#: A red splits into at most this many fix nodes; the smallest clusters
#: past the cap fold into the last one, so a wide red cannot launch a
#: fixer per file.
_CLUSTER_CAP = 8
#: A ``src`` module named by a failing id's assertion line, and the
#: module an import failure names — the clustering key that wins over
#: the test file (:func:`_cluster_key`).
_SRC_PATH = re.compile(r"\bsrc/[\w./-]+\.py\b")
_IMPORT_MOD = re.compile(
    r"(?:ImportError|ModuleNotFoundError)\b.*?['\"](precis(?:_\w+)?(?:\.\w+)*)['\"]"
)

#: ci-failed's per-job section head, and the marker it prints when the
#: (shared or per-job) log carried no signal lines — the step-header
#: tail of gr587536. A digest whose every section is blind is an empty
#: brief: it must never dispatch a fix session (td587533).
_SECTION = re.compile(r"^== (.+?) ==$", re.MULTILINE)
_BLIND = "(no signal lines"

#: The jobs-logs rescue's failure-line matcher — the coordinator's list
#: on gr587536: pytest's summary ids, the ``= N failed`` count and the
#: E-lines of the failure detail, after ANSI/timestamp stripping.
_JOBLOG_SIGNAL = re.compile(r"^(?:FAILED|ERROR|E\s)|=+ *\d+ failed\b")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z\s+")
_UNKNOWN_FLAG = re.compile(r"unknown (flag|shorthand)", re.IGNORECASE)

#: Per-job cap on the rescued failure lines; the brief's _DIGEST_CAP
#: bounds the whole comment either way.
_RESCUE_CAP = 40

PARAMS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        # The release-fix loop's digest node; the brief lands on each
        # run_slice todo blocked-by it. Optional in probe mode.
        "todo_id": {"type": "integer"},
        # ssh_node's host pin (the host holding the checkout + gh).
        "target_node": {"type": "string"},
        # Probe mode: report what the credential may read on the run's
        # logs endpoint instead of digesting it.
        "probe": {"type": "boolean"},
        # A check.yml run id, digits only. Required in probe mode; an
        # explicit override for the newest red verdict otherwise.
        "run_id": {"type": "string", "pattern": "^[0-9]+$"},
        "resources": {
            "type": "object",
            "properties": {"wall_seconds": {"type": "integer"}},
        },
    },
    "additionalProperties": False,
}

COMPATIBLE_EXECUTORS: frozenset[str] = frozenset({"ssh_node"})
REQUIRES: frozenset[str] = frozenset()

DESCRIPTION: str = (
    "Dark release pass, the release-fix loop's digest node: run "
    "scripts/ci-failed on the red check.yml run and post the digest as a "
    "brief: comment on the fix nodes blocked-by it. probe+run_id reports "
    "the credential's permission line instead. Refused while "
    "PRECIS_FACTORY=off."
)


def wall_seconds() -> float:
    return float(_DEFAULT_WALL_S)


def _mode_refusal(params: dict[str, Any]) -> str | None:
    """Probe mode needs ``run_id``; digest mode needs ``todo_id`` (and a
    numeric ``run_id`` when it is given as an override)."""
    if params.get("probe"):
        if not _RUN_ID_RE.fullmatch(str(params.get("run_id") or "")):
            return (
                f"{NAME}: probe mode needs params.run_id (a check.yml run id, digits)"
            )
        return None
    todo_id = params.get("todo_id")
    if not isinstance(todo_id, int) or isinstance(todo_id, bool) or todo_id <= 0:
        return (
            f"{NAME}: needs params.todo_id (the digest node) or "
            "params.probe + params.run_id (the credential probe)"
        )
    run_id = params.get("run_id")
    if run_id is not None and not _RUN_ID_RE.fullmatch(str(run_id)):
        return f"{NAME}: params.run_id must be digits (a check.yml run id)"
    return None


def _red_run_id(store: Any, sha: str) -> str | None:
    """The newest ``release.ci_verdicts`` row on ``sha`` (the tests-green
    gate's prefix match) that is red and carries a run id, else ``None``
    — :func:`precis.plans.release.newest_red_run`, shared with
    ``ci_rerun``'s run-id pick."""
    return _release.newest_red_run(store, sha)


def _fix_targets(store: Any, digest_id: int) -> list[int]:
    """Live todos ``blocked-by`` the digest node whose ``meta.op`` is
    ``run_slice`` — the fix nodes the brief lands on."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id FROM links l JOIN refs r ON r.ref_id = l.src_ref_id
             WHERE l.relation = 'blocked-by' AND l.dst_ref_id = %s
               AND r.kind = 'todo' AND r.retired_at IS NULL
               AND (r.meta ->> 'op' = 'run_slice'
                    OR r.meta -> 'op' ->> 'type' = 'run_slice')
             ORDER BY r.ref_id
            """,
            (digest_id,),
        ).fetchall()
    return [int(r[0]) for r in rows]


def _failing_module(reason: str) -> str | None:
    """The ``src`` module a failure's assertion line blames: a
    ``src/...py`` path it names, else the ``precis…`` module of an
    ``ImportError``/``ModuleNotFoundError`` (as ``src/<pkg path>.py``).
    ``None`` when the line names neither."""
    m = _SRC_PATH.search(reason or "")
    if m is not None:
        return m.group(0)
    m = _IMPORT_MOD.search(reason or "")
    if m is not None:
        return "src/" + m.group(1).replace(".", "/") + ".py"
    return None


def _cluster_key(test_id: str, reason: str) -> str:
    """One failing id's cluster: the ``src`` module its assertion line
    blames when the parse has one (:func:`_failing_module` — several test
    files failing on one module's import are one fix), else its test
    file, else the id itself."""
    module = _failing_module(reason)
    if module is not None:
        return module
    path = _waiver.file_of_test(test_id)
    return path or test_id


def cluster_failures(
    failures: dict[str, str], cap: int = _CLUSTER_CAP
) -> list[tuple[str, list[str]]]:
    """``[(key, ids)]`` of the parsed failing ids (``red_waiver.
    parse_failures``), grouped by test file, then by failing ``src``
    module (:func:`_cluster_key`), largest cluster first. Past ``cap``
    (:data:`_CLUSTER_CAP`; less the catch-alls of a partly parsed
    digest, :func:`_clusters_of`) the smallest clusters fold into the
    last kept one, keyed ``<key> +<n> more``. No ids, no clusters: the
    caller briefs every fix node with the whole digest, as before."""
    groups: dict[str, list[str]] = {}
    for tid, reason in failures.items():
        groups.setdefault(_cluster_key(tid, reason), []).append(tid)
    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    if len(ranked) <= cap:
        return ranked
    kept, rest = ranked[: cap - 1], ranked[cap - 1 :]
    folded = [tid for _key, ids in rest for tid in ids]
    return [*kept, (f"{rest[0][0]} +{len(rest) - 1} more", folded)]


def _clusters_of(
    log_text: str,
    failures: dict[str, str],
    problems: list[str],
    run_id: str,
) -> tuple[list[tuple[str, list[str]]], dict[str, str]]:
    """``(clusters, catch_alls)`` for one digest (gr681901). ``catch_alls``
    maps a catch-all cluster's key to the problem lines behind it; its
    clusters carry no ids. A digest that parsed every id is only the id
    clusters. When ``problems`` is non-empty the parsed ids still
    cluster, and each section a problem names (``job <name>: ...``, the
    shape :func:`red_waiver.parse_failures` writes) gets one catch-all
    keyed ``job <name>`` so its fixer reads the run for what the id list
    missed; a problem no section owns (a collection error, the skipped
    matrix) folds into one catch-all keyed ``run <id>``. Nothing parsed
    at all keeps ``([], {})``: the caller's single whole-digest brief.
    The total stays within :data:`_CLUSTER_CAP`: catch-alls past
    ``cap - 2`` fold into one keyed ``<key> +<n> more``, the id clusters
    take what is left."""
    if not problems or not failures:
        return cluster_failures(failures), {}
    names = sorted((n for n, _ in _sections(log_text)), key=len, reverse=True)
    owned: dict[str, list[str]] = {}
    for problem in problems:
        owner = next((n for n in names if problem.startswith(f"job {n}: ")), None)
        key = f"job {owner}" if owner is not None else f"run {run_id}".strip()
        owned.setdefault(key, []).append(problem)
    # Section order, then the run-level one: a stable order across retries.
    order = {f"job {n}": i for i, n in enumerate(n for n, _ in _sections(log_text))}
    keys = sorted(owned, key=lambda k: (order.get(k, len(order)), k))
    catch = [(k, "; ".join(owned[k])) for k in keys]
    if len(catch) > _CLUSTER_CAP - 1:
        kept, rest = catch[: _CLUSTER_CAP - 2], catch[_CLUSTER_CAP - 2 :]
        catch = [
            *kept,
            (f"{rest[0][0]} +{len(rest) - 1} more", "; ".join(p for _, p in rest)),
        ]
    clusters = cluster_failures(failures, _CLUSTER_CAP - len(catch))
    clusters += [(key, []) for key, _ in catch]
    return clusters, dict(catch)


def _fix_rule(store: Any, fix_id: int, *, owner: bool = False) -> str:
    """The brief's last line: :data:`_RELEASE_RULE` for a fix node that
    lands on a release branch, else the main-land :data:`_RULE`; with
    ``owner`` the owner forms (:data:`_OWNER_RELEASE_RULE`,
    :data:`_OWNER_RULE`)."""
    ref = store.get_ref(kind="todo", id=fix_id)
    target = _release.land_target_of(ref.meta if ref is not None else None)
    if owner:
        return _OWNER_RELEASE_RULE.format(target=target) if target else _OWNER_RULE
    return _RELEASE_RULE.format(target=target) if target else _RULE


def _sections(text: str) -> list[tuple[str, bool]]:
    """``[(job name, blind)]`` per ``== job ==`` section of a ci-failed
    digest — blind when the section carries the no-signal tail marker."""
    marks = list(_SECTION.finditer(text))
    out: list[tuple[str, bool]] = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(1), _BLIND in text[m.end() : end]))
    return out


def _gh(args: list[str]) -> subprocess.CompletedProcess[str] | None:
    """One ``gh`` call in the checkout with the factory credential — the
    same env :func:`release_cut.launch_script` hands ``ci-failed`` —
    ``cwd`` the checkout so ``{owner}/{repo}`` resolves. ``None`` when
    ``gh`` or the checkout is unavailable; callers read it as no read."""
    try:
        root = _rs.slice_root()
    except RuntimeError:
        return None
    try:
        return subprocess.run(
            ["gh", *args],
            cwd=root,
            env=_factory_git.git_auth_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _gh_api(args: list[str]) -> subprocess.CompletedProcess[str] | None:
    """``gh api --allow-escape-sequences <args>``, retried once without
    the flag on a gh that predates it (scripts/ci-failed's ``_gh_api``)."""
    cp = _gh(["api", "--allow-escape-sequences", *args])
    if (
        cp is not None
        and cp.returncode != 0
        and _UNKNOWN_FLAG.search(cp.stderr or cp.stdout)
    ):
        cp = _gh(["api", *args])
    return cp


def _jobs_logs_rescue(
    run_id: str, blind: list[str]
) -> tuple[list[tuple[str, list[str]]], str]:
    """Re-read the blind jobs through ``actions/jobs/<id>/logs`` and pull
    their pytest failure lines (gr587536, coordinator addition): the
    shared ``--log-failed`` stream can carry only the step header where
    the job's own log has the FAILED ids. ``[(name, deduped lines)]``
    for the jobs that yielded any, and the reason when none did."""
    cp = _gh_api([f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/jobs?per_page=100"])
    if cp is None or cp.returncode != 0:
        return [], "the run's jobs list is unreadable"
    try:
        jobs = json.loads(cp.stdout).get("jobs") or []
    except ValueError:
        return [], "the run's jobs list is unreadable"
    ids = {
        str(j.get("name") or ""): j.get("id")
        for j in jobs
        if isinstance(j, dict) and j.get("conclusion") == "failure"
    }
    out: list[tuple[str, list[str]]] = []
    for name in blind:
        jid = ids.get(name)
        if jid is None:
            continue
        cp = _gh_api([f"repos/{{owner}}/{{repo}}/actions/jobs/{jid}/logs"])
        if cp is None or cp.returncode != 0:
            continue
        lines: list[str] = []
        for raw in cp.stdout.splitlines():
            line = _TS.sub("", _ANSI.sub("", raw), count=1)
            if _JOBLOG_SIGNAL.search(line) and line not in lines:
                lines.append(line)
        if lines:
            kept = lines[:_RESCUE_CAP]
            if len(lines) > _RESCUE_CAP:
                # Mark the cut: the red-test waiver must not trust a
                # partial id list (``red_waiver.parse_failures``).
                kept.append(_waiver.RESCUE_TRUNCATED)
            out.append((name, kept))
    if not out:
        return [], "the jobs-logs read found no FAILED lines either"
    return out, ""


def _blocked_posted(store: Any, todo_id: int, run_id: str) -> bool:
    """``True`` when the todo already carries this run's ``blocked:``
    note — a retried digest must not spam one per attempt."""
    for c in _rs._todo_chunks(store, todo_id):
        if c.chunk_kind != "todo_comment":
            continue
        text = str(c.text or "").lstrip()
        if text.startswith("blocked:") and f"run {run_id}" in text:
            return True
    return False


# ── the infra ruling (gr611682) ────────────────────────────────────


def _run_state(run_id: str) -> dict[str, Any] | None:
    """The run's live ``{status, conclusion, jobs, attempt}`` —
    ``gh run view --json`` read at ruling time, not from the digest's
    snapshot: a rerun landing between the ``ci-failed`` read and this
    one changes the answer. ``None`` when gh or the read fails — callers
    treat an unreadable state as still-infra, never as green."""
    cp = _gh(["run", "view", run_id, "--json", _RUN_STATE_JSON])
    if cp is None or cp.returncode != 0:
        return None
    try:
        data = json.loads(cp.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _state_attempt(state: dict[str, Any]) -> int:
    """The run's ``attempt`` counter from the live read; 0 when absent
    or unreadable — an unproven rerun, so a first fire stays allowed."""
    try:
        return int(state.get("attempt") or 0)
    except (TypeError, ValueError):
        return 0


def _infra_why(state: dict[str, Any] | None) -> str:
    """The one-line infra classification for comments and the job
    summary — jobless (gr611682's startup failure), skipped/cancelled
    only, or failed jobs whose logs are unreadable: each is 'no failing
    test in the logs', never a test red."""
    if state is None:
        return "the run is unreadable"
    jobs = [j for j in state.get("jobs") or [] if isinstance(j, dict)]
    if not jobs:
        return "the run never started a job (jobs=[])"
    if any(j.get("conclusion") == "failure" for j in jobs):
        return "the failed jobs' logs are unreadable"
    counts: dict[str, int] = {}
    for j in jobs:
        key = str(j.get("conclusion") or j.get("status") or "?")
        counts[key] = counts.get(key, 0) + 1
    seen = ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
    return f"no job concluded failure ({seen})"


def _rerun_argv(run_id: str, state: dict[str, Any]) -> list[str]:
    """``gh run rerun`` args for an infra red: ``--failed`` re-fires the
    failed legs only when the run HAS failed jobs — on a jobless or
    skipped-only run it errors 'no failed jobs', and it can never
    re-fire jobs that did not conclude
    (``scripts/lib/ci_run.rerun_hint``)."""
    argv = ["run", "rerun", run_id]
    jobs = state.get("jobs") or []
    if any(isinstance(j, dict) and j.get("conclusion") == "failure" for j in jobs):
        argv.append("--failed")
    return argv


def _infra_rerun_marked(store: Any, todo_id: int, run_id: str) -> bool:
    """``True`` once this digest node fired ``gh run rerun`` for
    ``run_id`` — the :data:`_INFRA_RERUN_KEY` marker on the node's meta
    survives a job re-dispatch where the compute handle does not."""
    try:
        ref = store.get_ref(kind="todo", id=todo_id)
    except Exception:
        return False
    marker = (ref.meta or {}).get(_INFRA_RERUN_KEY) if ref is not None else None
    return isinstance(marker, dict) and str(marker.get("run_id") or "") == run_id


def _infra_blocked(
    ctx: Any,
    todo_id: int,
    run_id: str,
    targets: list[int],
    note: str,
    fail: str,
    log_text: str,
) -> bool:
    """The infra ruling's terminal exit: post ``note`` — deduped per
    run by :func:`_blocked_posted` — on the plan root and each fix node,
    then fail the job with ``fail`` and the masked log tail, stamped
    :data:`COORDINATOR_ASK_KEY` so the plan tick — after re-dispatching
    within the node's retries — files the cap ask on the
    ``ask-coordinator`` channel."""
    root = _release.plan_root(ctx.store, todo_id)
    for tid in dict.fromkeys([root, *targets]):
        if not _blocked_posted(ctx.store, tid, run_id):
            _rs._append_comment(ctx.store, tid, note)
    ctx.append_chunk("job_summary", f"{NAME}: {note}")
    ctx.set_meta(**{COORDINATOR_ASK_KEY: fail})
    _rc.fail_with_tail(ctx, fail, mask_secrets(log_text))
    return True


def _infra_done(
    ctx: Any,
    handle: dict[str, Any],
    todo_id: int,
    run_id: str,
    targets: list[int],
    rel: dict[str, Any],
    log_text: str,
) -> bool:
    """The ``_NO_LINES`` ruling (gr611682, the coordinator's): a
    completed red run with no failing test in the logs is an
    INFRASTRUCTURE red — jobless (a startup failure), skipped-only, or
    cancelled — never a test red. The fix node never closes ``no-op``
    on it: closing it let the loop re-cut and republish the same sha,
    so the same jobless run re-read as red every iteration until the
    cap. The digest asks for the rerun once — ``gh run rerun``;
    ``--failed`` only when failed jobs exist but their logs are
    unreadable — and parks on it, so the loop waits without burning an
    iteration, and only when the run's head IS the current release head:
    a superseded run (the branch moved) gets no rerun and no park — the
    fix nodes close ``moot`` and the job succeeds (gr685062 — a rerun of
    a superseded run cancels the live gate run through the branch
    concurrency group); an unreadable release head parks, firing
    nothing. A run green now is recorded and the fix nodes close
    moot; a run that stays infra past :data:`_PARK_CAP` fails the job —
    the tick retries within the node's retries, then files the
    coordinator ask."""
    compute_launch.check()
    rn = str(rel.get("rN") or "r?")
    sha = str(rel.get("sha") or "")
    sha9 = sha[:9] or "unknown"
    rng = str(rel.get("range") or sha)
    state = _run_state(run_id)
    why = _infra_why(state)
    if (
        state is not None
        and str(state.get("status") or "") == "completed"
        and str(state.get("conclusion") or "") in _OK_CONCLUSIONS
    ):
        # The rerun landed green: the recorded red is stale. Record the
        # green so the tests-green gate and the loop's ``until`` open,
        # then close the fix nodes — nothing ever needed fixing.
        line = _release.record_ci_verdict(ctx.store, sha, rng, "green", run_id)
        for tid in targets:
            _rs._append_comment(
                ctx.store,
                tid,
                f"no-op: release {rn} red at {sha9} (run {run_id}) was an "
                f"infra red ({why}); the run is green now — nothing to fix.",
            )
            _rs.close_todo(ctx.store, tid, None)
        ctx.append_chunk(
            "job_summary",
            f"{NAME}: {rn} at {sha9} (run {run_id}) was an infra red and is "
            f"green now ({line}); fix node(s) closed no-op",
        )
        ctx.set_status("succeeded")
        return True
    run_head = str((state or {}).get("headSha") or "").lower()
    if run_head:
        # gr685062: the rerun may only fire on the current release head.
        # A superseded run (the release branch moved after this run
        # started) gets no rerun — rerunning it cancels the live gate run
        # on the current head through the branch concurrency group — and
        # no park: the fix nodes close moot, the job succeeds.
        head = _cvp.release_branch_head(ctx.store, rel)
        if head is None:
            return _park_for_run(
                ctx,
                handle,
                run_id,
                log_text,
                waiting="the release head is unreadable for the superseded check",
                stuck="the release head still unreadable for the superseded check",
            )
        if not (run_head.startswith(head) or head.startswith(run_head)):
            old9, new9 = run_head[:9], head[:9]
            for tid in targets:
                _rs._append_comment(
                    ctx.store,
                    tid,
                    f"moot: run {run_id} is at {old9}, release head is "
                    f"{new9}; superseded",
                )
                _rs.close_todo(ctx.store, tid, None)
            ctx.append_chunk(
                "job_summary",
                f"{NAME}: {rn} red at {sha9} (run {run_id}) is an infra red "
                f"but the run's head {old9} is not the release head "
                f"{new9} — superseded; no rerun, fix node(s) closed moot",
            )
            ctx.set_status("succeeded")
            return True
    if int(handle.get("parks") or 0) >= _PARK_CAP:
        # Still nothing to digest after the whole wait: the infra
        # ruling is terminal.
        note = (
            f"blocked: release {rn} is red at {sha9} (run {run_id}) — "
            f"{why}; an infra red, not a test red, and still red after "
            f"{_PARK_CAP} re-reads waiting on a rerun's verdict. A hand "
            "rerun or a push unblocks the loop; the digest job failed "
            "so the plan tick retries, then files the coordinator ask."
        )
        return _infra_blocked(
            ctx,
            todo_id,
            run_id,
            targets,
            note,
            f"{NAME}: run {run_id} is still an infra red ({why}) after "
            f"{_PARK_CAP} parks",
            log_text,
        )
    if state is None or str(state.get("status") or "") != "completed":
        # A rerun already in flight — or GitHub unreadable: the next
        # digest re-reads the run, like the still-running marker.
        status = str(state.get("status")) if state is not None else "unreadable"
        return _park_for_run(
            ctx,
            handle,
            run_id,
            log_text,
            waiting=f"{status} — the rerun's verdict has not landed",
            stuck=f"{status} past the rerun",
        )
    # A completed non-green run with nothing to digest — the infra red
    # proper. Ask for the rerun once, then wait on it.
    if _state_attempt(state) <= 1 and not _infra_rerun_marked(
        ctx.store, todo_id, run_id
    ):
        compute_launch.check()
        argv = _rerun_argv(run_id, state)
        cp = _gh(argv)
        if cp is not None and cp.returncode == 0:
            ctx.store.stamp_ref_meta(
                todo_id,
                {
                    _INFRA_RERUN_KEY: {
                        "run_id": run_id,
                        "at": datetime.now(UTC).strftime(_TS_FMT),
                    }
                },
            )
            shown = f"gh {' '.join(argv)}"
            root = _release.plan_root(ctx.store, todo_id)
            note = (
                f"note: release {rn} is red at {sha9} (run {run_id}) — "
                f"{why}; an infra red, not a test red. The digest fired "
                f"`{shown}` and waits on the rerun's verdict instead of "
                "re-cutting the same sha; the fix node stays open."
            )
            for tid in dict.fromkeys([root, *targets]):
                _rs._append_comment(ctx.store, tid, note)
            ctx.append_chunk(
                "job_event",
                f"{NAME}: {rn} red at {sha9} (run {run_id}) is infra "
                f"({why}) — `{shown}` fired; the loop waits",
            )
            return _park_for_run(
                ctx,
                handle,
                run_id,
                log_text,
                waiting=f"the rerun of run {run_id} landing",
                stuck="still an infra red after the fired rerun",
            )
        if cp is None:
            # A local fault (no checkout or gh), not a refusal — wait.
            return _park_for_run(
                ctx,
                handle,
                run_id,
                log_text,
                waiting=f"gh unreadable for the rerun of run {run_id}",
                stuck="still an infra red with gh unreadable",
            )
        lines = (cp.stderr or cp.stdout or "").strip().splitlines()
        detail = lines[-1][:160] if lines else f"exit {cp.returncode}"
        note = (
            f"blocked: release {rn} is red at {sha9} (run {run_id}) — "
            f"{why}; an infra red, not a test red, but "
            f"`gh {' '.join(argv)}` was refused ({detail}); the "
            "credential may lack Actions write. A hand rerun or a push "
            "unblocks the loop; the digest job failed so the plan tick "
            "retries, then files the coordinator ask."
        )
        return _infra_blocked(
            ctx,
            todo_id,
            run_id,
            targets,
            note,
            f"{NAME}: run {run_id} is an infra red ({why}) and its rerun "
            f"was refused ({detail})",
            log_text,
        )
    # A rerun was already asked for — by this node (the marker) or by
    # hand (attempt >= 2) — and the run is still an infra red: wait on
    # it, never fire another.
    return _park_for_run(
        ctx,
        handle,
        run_id,
        log_text,
        waiting=f"the asked-for rerun of run {run_id} producing a verdict",
        stuck=f"still an infra red ({why}) after the rerun",
    )


def _refusal(store: Any, params: dict[str, Any]) -> str | None:
    return (
        _rc.factory_refusal(NAME)
        or _rc.todo_refusal(store, NAME, params.get("todo_id"), required=False)
        or _mode_refusal(params)
    )


def validate_submit(
    store: Any, *, gripe_id: int | None = None, params: dict[str, Any]
) -> str | None:
    del gripe_id
    reason = _refusal(store, params)
    if reason is not None or store is None:
        return reason
    todo_id = params.get("todo_id")
    if not isinstance(todo_id, int):
        return None
    # The digest reads the run with the same env the cut pushed with; it
    # runs where the cut ran (the tick pins params.target_node).
    pin = _release.pin_refusal(
        _release.release_of(store, todo_id),
        host=str(params.get("target_node") or "").strip() or None,
    )
    return f"{NAME}: {pin}" if pin is not None else None


def submit(ctx: Any, spec: Any) -> Any:
    del spec
    params = dict((ctx.meta or {}).get("params") or {})
    reason = _refusal(ctx.store, params)
    if reason is not None:
        ctx.record_failure(reason)
        return None
    if params.get("probe"):
        return _rc.launch_script(
            ctx, NAME, [str(params["run_id"]), "--probe"], script="ci-failed"
        )
    todo_id = params["todo_id"]
    rel = _release.release_of(ctx.store, todo_id)
    if rel is not None:
        try:
            target = _cvp.resolve_target(ctx.store, {"todo_id": todo_id})
        except _cvp.PollError as exc:
            ctx.record_failure(str(exc))
            return None
        head = _cvp.fetch_head(target["repo"], target["branch"])
        if head is None or head != target["sha"]:
            reason = (
                f"superseded by {head[:9]}"
                if head is not None
                else "release head unreadable"
            )
            ctx.record_failure(
                f"{NAME}: {reason}; next: poll the current release head before digesting"
            )
            return None
    run_id = str(params.get("run_id") or "")
    if not run_id:
        rel = _release.release_of(ctx.store, todo_id)
        if rel is None:
            ctx.record_failure(
                f"{NAME}: td{todo_id}'s plan has no recorded cut (meta.release)"
            )
            return None
        run_id = _red_run_id(ctx.store, str(rel.get("sha") or "")) or ""
        if not run_id:
            ctx.record_failure(f"{NAME}: no red verdict with a run id for {rel['rN']}")
            return None
    handle = _rc.launch_script(ctx, NAME, [run_id], script="ci-failed")
    if isinstance(handle, dict):
        handle["run_id"] = run_id
    return handle


def _probe_done(ctx: Any, log_text: str) -> bool:
    m = _PROBE_RE.search(log_text)
    if m is None:
        _rc.fail_with_tail(
            ctx,
            f"{NAME}: scripts/ci-failed --probe exit 0 but no probe: line",
            mask_secrets(log_text),
        )
        return True
    ctx.append_chunk("job_summary", m.group(0).strip())
    ctx.set_meta(
        ci_probe={
            "status": m.group(1),
            "accepted_permissions": m.group(2).strip(),
            "run": m.group(3),
        }
    )
    ctx.set_status("succeeded")
    return True


def _compose_digest(log_text: str, rescue: str, room: int = _DIGEST_CAP) -> str:
    """The masked digest inside ``room`` chars, the rescued lines
    reserved the tail: they are the brief's only real signal, so a blind
    dump past the cap loses the head room, never them. The caller takes
    the suspects table's and the rule's room off the budget BEFORE
    composing — trimming the composed text afterwards cuts the rescue
    tail it exists to protect (td655162)."""
    tail = mask_secrets(rescue)
    head = mask_secrets(log_text)[: max(0, room - len(tail))]
    return head + tail


class _WaiverPark(Exception):
    """The run is still in progress: :func:`_digest_done` parks the digest
    (``_park_for_run``) and re-reads later instead of ruling on a partial
    picture."""


def _try_waiver(
    ctx: Any,
    todo_id: int,
    rel: dict[str, Any],
    run_id: str,
    log_text: str,
    rescued: dict[str, list[str]],
) -> tuple[bool, list[str]]:
    """The red-test waiver (:mod:`precis.plans.red_waiver`) on a real test
    red. ``(True, steps)`` when it was granted AND carried out — the
    verdict recorded waived, the iteration's nodes closed, the job
    succeeded (or failed after the gripe was filed, so the tick retries
    and the retry converges on the same gripe); ``(False, steps)`` when it
    was off or refused, ``steps`` naming every check and the reason. A
    fault before the gripe is filed (git unreadable, filing raised)
    refuses the waiver: the fix loop runs as before."""
    steps: list[str] = []
    store = ctx.store
    if not _waiver.waiver_enabled(store):
        steps.append(f"waiver: {_waiver.SETTING_KEY} is off; the fix loop runs")
        return False, steps
    steps.append(f"waiver: {_waiver.SETTING_KEY} is on")
    rn = str(rel.get("rN") or "r?")
    sha = str(rel.get("sha") or "")
    rng = str(rel.get("range") or "")
    failures, problems = _waiver.parse_failures(log_text, rescued)
    shown = ", ".join(failures) or "none"
    steps.append(f"waiver: {len(failures)} failing test id(s) parsed: {shown}")
    if problems:
        steps.append("waiver: digest problems: " + "; ".join(problems))
        steps.append("waiver: REFUSED — the digest does not show every failing test")
        return False, steps
    # The run must be a complete picture: every job reported success or
    # failure (a cancelled / skipped / timed-out shard may hold more reds).
    state = _run_state(run_id)
    if _waiver.run_in_progress(state):
        # Not a verdict yet: the waiver must see the whole run, so the
        # digest parks and re-reads instead of refusing for good.
        raise _WaiverPark(str((state or {}).get("status") or "in progress"))
    partial = _waiver.partial_run_problem(state)
    if partial is not None:
        steps.append(f"waiver: REFUSED — the run is not complete: {partial}")
        return False, steps
    attempt = _state_attempt(state or {})
    if attempt < 1:
        steps.append("waiver: REFUSED — the run's attempt is unreadable (unbindable)")
        return False, steps
    steps.append(
        f"waiver: run {run_id}#{attempt} completed, every job success/failure/skipped"
    )
    try:
        root = _rs.slice_root()
    except RuntimeError:
        steps.append("waiver: REFUSED — no repo checkout to read the cut range in")
        return False, steps
    paths = _waiver.range_paths(root, rng, env=_factory_git.git_auth_env())
    if paths is None:
        steps.append(f"waiver: cut range {rng!r} unreadable in the checkout")
        steps.append("waiver: REFUSED — the cut range could not be read")
        return False, steps
    steps.append(f"waiver: cut range {rng} touches {len(paths)} path(s)")
    try:
        prior = _waiver.open_waived_tests(store, rn)
    except Exception as exc:
        steps.append(f"waiver: REFUSED — earlier waivers unreadable ({exc})")
        return False, steps
    steps.append(
        f"waiver: ids on still-unfixed waiver gripes: {sorted(prior) or 'none'}"
    )
    ok, why = _waiver.waiver_decision(list(failures), paths, prior)
    steps.append(f"waiver: {'rules passed' if ok else 'REFUSED'} — {why}")
    if not ok:
        return False, steps
    try:
        culprits = _waiver.culprit_commits(root, rng, failures)
        if not culprits:
            steps.append("waiver: REFUSED — no attributable culprit")
            return False, steps
        gid = _waiver.file_waiver_gripe(
            store,
            rn=rn,
            sha=sha,
            rng=rng,
            run_id=run_id,
            failures=failures,
            culprits=culprits,
            plan_root=_release.plan_root(store, todo_id),
        )
    except Exception as exc:
        log.warning("%s: waiver gripe for %s failed", NAME, rn, exc_info=True)
        steps.append(f"waiver: gripe not filed ({exc}); the fix loop runs")
        return False, steps
    steps.append(
        f"waiver: GRANTED — filed gr{gid} (prio 1, broken-build, release-waiver:{rn}); "
        f"{len(culprits)} culprit commit(s)"
    )
    ids = list(failures)
    status = _waiver.record_waived_verdict(
        store,
        sha=sha,
        rng=rng,
        run_id=run_id,
        attempt=attempt,
        gripe_id=gid,
        tests=ids,
    )
    steps.append(f"waiver: {status}")
    if not status.startswith("ci verdict recorded"):
        ctx.append_chunk("job_summary", mask_secrets("\n".join(steps)))
        ctx.record_failure(
            f"{NAME}: waiver gr{gid} filed but the verdict was not recorded "
            f"({status}); the tick retries and reuses gr{gid}"
        )
        return True, steps
    sha9 = sha[:9] or "unknown"
    closed: list[int] = []
    for tid in _waiver.iteration_nodes(store, todo_id):
        _rs._append_comment(
            store,
            tid,
            f"waived: gr{gid} — release {rn} at {sha9} (run {run_id}) "
            f"deploys past known-red test(s) {', '.join(ids)}; no fix "
            "session for this iteration.",
        )
        _rs.close_todo(store, tid, None)
        closed.append(tid)
    steps.append(
        "waiver: closed iteration node(s) "
        + (", ".join(f"td{t}" for t in closed) or "none")
        + f" (waived: gr{gid})"
    )
    ctx.append_chunk(
        "job_summary",
        mask_secrets(
            f"{NAME}: {rn} red at {sha9} (run {run_id}) WAIVED by gr{gid}\n"
            + "\n".join(steps)
        ),
    )
    ctx.set_meta(
        red_waiver={"rN": rn, "gripe": gid, "tests": ids, "run_id": run_id},
    )
    ctx.set_status("succeeded")
    return True, steps


def _suspects_block(
    ctx: Any,
    rel: dict[str, Any],
    log_text: str,
    rescued: dict[str, list[str]],
) -> str:
    """The ranked changed-files table of gr595552: every file the
    ``last-green..this-build`` diff touched, its diff stat, range
    commits, ledger gripes and the failure-path flag — the view the
    ci-failed digest alone never gave the fixer. Every file row is
    rendered: the brief is the fixer's only copy of the table, so no
    budget drops one (td655162). The changed-symbol tail under it gets
    :data:`_SYMBOL_ROOM`. Best-effort: no checkout, an unreadable range
    or a ledger fault degrades to ``""`` and the brief posts without it."""
    try:
        root = _rs.slice_root()
    except Exception:
        log.warning("%s: suspects table: no slice root", NAME, exc_info=True)
        return ""
    try:
        return _suspects.suspects_block(
            ctx.store,
            root,
            sha=str(rel.get("sha") or ""),
            rng=str(rel.get("range") or ""),
            log_text=log_text,
            rescued=rescued,
            env=_factory_git.git_auth_env(),
            sym_room=_SYMBOL_ROOM,
        )
    except Exception:
        log.warning("%s: suspects table failed", NAME, exc_info=True)
        return ""


def _previous_findings(store: Any, digest_id: int) -> str:
    """Quote earlier fixer handoffs, newest first, within a fixed brief budget."""
    digest = store.get_ref(kind="todo", id=digest_id)
    if digest is None or digest.parent_id is None:
        return ""
    loop = int(digest.parent_id)
    with store.pool.connection() as conn:
        earlier = conn.execute(
            """
            SELECT ref_id FROM refs
             WHERE parent_id = %s AND ref_id < %s AND kind = 'todo'
               AND retired_at IS NULL AND meta ->> 'op' = 'ci_red_digest'
             ORDER BY ref_id DESC
            """,
            (loop, digest_id),
        ).fetchall()
    if not earlier:
        return ""
    lines = [
        f"### Previous fix findings under td{loop} (newest first)",
        "Use these observations when diagnosing the current run. Read the "
        "earlier fix todos under the loop for full handoffs and land outcomes.",
    ]
    room = 3000
    for (prior_digest,) in earlier:
        for tid in _fix_targets(store, int(prior_digest)):
            comments = _cvp._fix_comments(store, tid)
            handoff = next(
                (c for c in comments if c.lower().startswith("handoff:")), ""
            )
            landed = next((c for c in comments if c.startswith("landed:")), "")
            filed = next(
                (c for c in comments if c.startswith("filed from this hand-off")), ""
            )
            evidence = mask_secrets(
                "\n".join(part for part in (landed, filed, handoff) if part)
            )
            if not evidence:
                continue
            excerpt = evidence[:700]
            entry = f"- td{tid}: " + "\n  ".join(excerpt.splitlines())
            if len(evidence) > len(excerpt):
                entry += " …"
            if len(entry) > room:
                return "\n".join(lines)
            lines.append(entry)
            room -= len(entry)
    return "\n".join(lines)


def _standing_brief(store: Any, digest_id: int) -> str:
    """Read the latest brief at each scope when the digest is ready to post."""
    root = _release.plan_root(store, digest_id)
    if root == digest_id or "release-pass" not in _rs._open_tag_values(store, root):
        return ""
    digest = store.get_ref(kind="todo", id=digest_id)
    loop = digest.parent_id if digest is not None else None
    briefs = []
    for source in dict.fromkeys((root, loop)):
        if source is None:
            continue
        comments = [
            c
            for c in store.chunks.list_chunks_for_ref(source)
            if c.chunk_kind == _rs._COMMENT_KIND
            and (c.text or "").lstrip().lower().startswith("brief:")
        ]
        latest = max(comments, key=lambda c: (c.ord, c.id), default=None)
        if latest is not None:
            body = latest.text.lstrip()[len("brief:") :].strip()
            if body:
                quoted = "\n".join(
                    f"> {line}" for line in mask_secrets(body).splitlines()
                )
                briefs.append(
                    f"### Standing brief from the release owner (td{source})\n{quoted}"
                )
    if not briefs:
        return ""
    return "\n\n".join(
        [
            *briefs,
            "Follow the release owner's brief within your assigned scope. In your final "
            "handoff, before the tests line, report `steer: followed` or "
            "`steer: not followed because ...` with the reason.",
        ]
    )


def _digest_done(
    ctx: Any, handle: dict[str, Any], params: dict[str, Any], log_text: str
) -> bool:
    if _NO_LINES in log_text and _STILL_RUNNING not in log_text:
        compute_launch.check()
    todo_id = params["todo_id"]
    run_id = str(handle.get("run_id") or params.get("run_id") or "")
    if _STILL_RUNNING in log_text:
        return _park_for_run(ctx, handle, run_id, log_text)
    rel = _release.release_of(ctx.store, todo_id) or {}
    rn = str(rel.get("rN") or "r?")
    sha9 = str(rel.get("sha") or "")[:9] or "unknown"
    rng = str(rel.get("range") or "")
    targets = _fix_targets(ctx.store, todo_id)
    if _NO_LINES in log_text:
        return _infra_done(ctx, handle, todo_id, run_id, targets, rel, log_text)
    sections = _sections(log_text)
    blind = [name for name, is_blind in sections if is_blind]
    rescue = ""
    rescued: list[tuple[str, list[str]]] = []
    if blind:
        rescued, why = _jobs_logs_rescue(run_id, blind)
        if rescued:
            parts = [
                "jobs-logs read (gh api actions/jobs/<id>/logs — the "
                "shared log carried only the step headers):"
            ]
            for name, lines in rescued:
                parts.append(f"== {name} ==")
                parts.extend(f"  {line}" for line in lines)
            rescue = "\n" + "\n".join(parts)
        elif len(blind) == len(sections):
            # A fully blind digest is an empty brief: no fix session is
            # dispatched on it (gr587536 — td587533 was claimed on one).
            # The plan and the fix nodes get the blocked: note; the job
            # fails so the plan tick retries, then files the ask.
            note = (
                f"blocked: release {rn} is red at {sha9} (run {run_id}) "
                "but its logs carry no failure lines the digest can read "
                f"— {why}. No fix session is dispatched on an empty "
                "brief; the digest job failed so the plan tick retries, "
                "then files the ask."
            )
            root = _release.plan_root(ctx.store, todo_id)
            for tid in dict.fromkeys([root, *targets]):
                if not _blocked_posted(ctx.store, tid, run_id):
                    _rs._append_comment(ctx.store, tid, note)
            ctx.append_chunk("job_summary", f"{NAME}: {note}")
            ctx.record_failure(
                f"{NAME}: run {run_id} digest is blind ({why}); no brief "
                "posted — blocked: notes on the plan and the fix nodes"
            )
            return True
    try:
        granted, waiver_lines = _try_waiver(
            ctx, todo_id, rel, run_id, log_text or "", dict(rescued)
        )
    except _WaiverPark as park:
        return _park_for_run(
            ctx,
            handle,
            run_id,
            log_text,
            waiting=f"{park} — the red-test waiver needs the whole run",
            stuck=f"{park} past the waiver's wait",
        )
    if granted:
        return True
    if not targets:
        ctx.record_failure(
            f"{NAME}: no run_slice todo is blocked-by td{todo_id}; the "
            "brief has nowhere to land"
        )
        return True
    # The complete table is the fixer's only copy of it (td655162
    # review) — its file rows post unbudgeted (only the symbol tail is
    # bounded, :data:`_SYMBOL_ROOM`); the failure evidence keeps its
    # room instead: at least half the cap when the table is long,
    # everything it leaves when it is short. The digest composes AFTER
    # the table for the same reason the rescue tail is reserved:
    # trimming a composed digest would cut the failure lines the room
    # exists to keep. The room reserves the longer of the two fix rules
    # (a release-branch fix node gets :data:`_RELEASE_RULE`).
    # A digest that could not parse everything still splits (gr681901):
    # the parsed ids cluster as usual and each flagged section gets a
    # catch-all fixer that reads the run itself. Only a digest with no
    # parsed id at all keeps one brief with the whole digest.
    failures, problems = _waiver.parse_failures(log_text or "", dict(rescued))
    from precis.workers import release_test_fixes

    release_test_fixes.note_failures(
        ctx.store, todo_id, rn, failures, complete=not problems
    )
    clusters, catch_alls = _clusters_of(log_text or "", failures, problems, run_id)
    # release.fix_mode (Reto 2026-11-20): one top-rung fixer owns the whole
    # red instead of one cheap fixer per cluster — every iteration
    # ('owner') or from the second on ('escalate').
    mode, iteration = _owner_mode(ctx.store, todo_id)
    owner_scope = (
        _owner_scope(run_id, mode, iteration, clusters, problems, failures)
        if _wants_owner(mode, iteration)
        else ""
    )
    suspects = mask_secrets(_suspects_block(ctx, rel, log_text or "", dict(rescued)))
    rule_room = max(len(_RULE), len(_RELEASE_RULE.format(target="release/r9999")))
    if owner_scope:
        rule_room = len(owner_scope) + max(
            len(_OWNER_RULE), len(_OWNER_RELEASE_RULE.format(target="release/r9999"))
        )
    digest = _compose_digest(
        log_text or "",
        rescue,
        room=max(
            _DIGEST_CAP // 2,
            _DIGEST_CAP - len(suspects) - rule_room,
        ),
    )
    head = f"brief: release {rn} is red at {sha9} (range {rng}), check.yml run {run_id}"
    standing = _standing_brief(ctx.store, todo_id)
    if standing:
        head += f"\n\n{standing}\n"
    if previous := _previous_findings(ctx.store, todo_id):
        head += f"\n\n{previous}\n"
    if owner_scope:
        return _owner_done(
            ctx,
            targets,
            run_id,
            (mode, iteration),
            f"{NAME}: {rn} red at {sha9} (run {run_id}); ",
            [head, owner_scope, digest, suspects],
            waiver_lines,
        )
    if len(clusters) <= 1:
        posted = [
            (
                tid,
                "\n".join(
                    part
                    for part in [head, digest, suspects, _fix_rule(ctx.store, tid)]
                    if part
                ),
            )
            for tid in targets
        ]
    else:
        posted = _cluster_briefs(
            ctx, todo_id, targets, clusters, head, digest, suspects, catch_alls
        )
    for tid, text in posted:
        _rs._append_comment(ctx.store, tid, text)
    shown = ", ".join(f"td{t}" for t, _ in posted)
    ctx.append_chunk(
        "job_summary",
        f"{NAME}: {rn} red at {sha9} (run {run_id}); "
        + (f"{len(clusters)} clusters; " if len(clusters) > 1 else "")
        + f"brief posted on {shown}\n"
        + "\n".join(mask_secrets(line) for line in waiver_lines)
        + "\n"
        + "\n\n".join(text for _, text in posted),
    )
    ctx.set_status("succeeded")
    return True


def _owner_mode(store: Any, digest_id: int) -> tuple[str, int]:
    """``(release.fix_mode, iteration)`` for the digest node. The iteration
    is the digest todo's own title suffix (``... (iteration N)``,
    :func:`precis.plans.templates.iteration_of`; none is iteration 1): the
    loop mints the body with ``iteration=`` and titles every node with it,
    so it is stable across a retried digest and an old iteration's node."""
    from precis.plans import templates as _templates

    ref = store.get_ref(kind="todo", id=digest_id)
    iteration = _templates.iteration_of(ref.title if ref is not None else None)
    return _release.fix_mode(store), iteration


def _wants_owner(mode: str, iteration: int) -> bool:
    """``owner``: always; ``escalate``: from the second iteration on."""
    return mode == "owner" or (mode == "escalate" and iteration >= 2)


def _owner_scope(
    run_id: str,
    mode: str,
    iteration: int,
    clusters: list[tuple[str, list[str]]],
    problems: list[str],
    failures: dict[str, str],
) -> str:
    """The owner brief's scope paragraph and group index: this session owns
    every failure of the run, the mechanical grouping is a hint it is not
    bound by, and an id list the digest could not complete sends it to the
    run itself. Never carries :data:`OTHER_CLUSTERS_MARKER` — every id is
    this node's own, so run_slice's acceptance harvest reads all of it."""
    scope = (
        f"owner: this session owns every failure of check.yml run {run_id} "
        f"(release.fix_mode={mode}, iteration {iteration}) — no other fix "
        "node works this red, so nothing in the digest is someone else's. "
        "Group the failures by cause before fixing any. For each cause find "
        "the introducing commit in the changed-files table below and "
        "decide: a code bug (fix the code; a test must fail without the "
        "fix) or a stale test (update the test to assert the new behaviour "
        "at least as strictly, and name the commit in your commit body). "
        "Reproduce each id with scripts/test on the touched files. Make one "
        "commit for the whole digest."
    )
    if problems or not failures:
        why = "; ".join(problems) or "no failing test id parsed"
        scope += (
            f" The digest could not list every failing id ({why}), so its "
            f"id list is incomplete: read the check.yml run {run_id} "
            f"(scripts/ci-failed {run_id}) for failures no listed id names "
            "— they are yours too."
        )
    lines = [scope]
    if clusters:
        lines.append(
            "Mechanical grouping the digest found (a hint, not a boundary — "
            "regroup by cause):"
        )
        for key, ids in clusters:
            shown = ", ".join(ids) if ids else "(ids the digest could not list)"
            lines.append(f"  {key}: {shown}")
    return mask_secrets("\n".join(lines))


def _owner_done(
    ctx: Any,
    targets: list[int],
    run_id: str,
    owner_mode: tuple[str, int],
    lead: str,
    parts: list[str],
    waiver_lines: list[str],
) -> bool:
    """The owner path of :func:`_digest_done`: the first fix node gets the
    whole brief and is pinned to the ladder's top rung (the pin
    ``plan_dispatch`` gives a FIX_ESCALATE_DEPTH fix: ``meta.op.params``
    ``model`` or ``lane``, so ``_escalate`` leaves it and the dispatch
    spend caps still count its jobs); every other target closes ``no-op``
    and no sibling is minted. ``meta.release_fix_owner`` is stamped last
    with the run id: a retried digest of the same run finds it and posts
    nothing again."""
    store = ctx.store
    mode, iteration = owner_mode
    owner = targets[0]
    ref = store.get_ref(kind="todo", id=owner)
    meta = ref.meta if ref is not None and isinstance(ref.meta, dict) else {}
    marked = meta.get(_release.RELEASE_FIX_OWNER_KEY)
    if isinstance(marked, dict) and str(marked.get("run_id")) == run_id:
        ctx.append_chunk(
            "job_summary",
            f"{lead}owner mode: the brief is already on td{owner} (run "
            f"{run_id}); nothing re-posted\n" + "\n".join(waiver_lines),
        )
        ctx.set_status("succeeded")
        return True
    # The pin is read before any write: a lane-table fault fails the job
    # with nothing posted, and the retry starts clean.
    task_class = str(meta.get("task_class") or _rs._DEFAULT_TASK_CLASS)
    top = _lanes.top_rung(task_class, lanes=_lanes.load_lanes(store))
    for tid in targets[1:]:
        _rs._append_comment(
            store,
            tid,
            f"no-op: one owner fixer (td{owner}) owns the whole red "
            "(release.fix_mode); none is left for this one.",
        )
        _rs.close_todo(store, tid, None)
    brief = "\n".join(
        part for part in [*parts, _fix_rule(store, owner, owner=True)] if part
    )
    _rs._append_comment(store, owner, brief)
    stamp: dict[str, Any] = {
        _release.RELEASE_FIX_OWNER_KEY: {
            "mode": mode,
            "iteration": iteration,
            "run_id": run_id,
        }
    }
    if top is not None:
        stamp["op"] = {"type": _rs.NAME, "params": _lanes.pin_params(top)}
    store.stamp_ref_meta(owner, stamp)
    pin = (
        f"pinned {_lanes.pin_label(top)}" if top is not None else _lanes.pin_label(top)
    )
    _rs._append_comment(
        store,
        owner,
        f"{NAME}: owner: one fixer owns the whole red "
        f"(release.fix_mode={mode}, iteration {iteration}) — {pin}",
    )
    closed = ", ".join(f"td{t}" for t in targets[1:])
    ctx.append_chunk(
        "job_summary",
        f"{lead}owner mode (release.fix_mode={mode}, iteration {iteration}): "
        f"one fixer td{owner}, {pin}; brief posted on td{owner}"
        + (f"; closed no-op: {closed}" if closed else "")
        + "\n"
        + "\n".join(mask_secrets(line) for line in waiver_lines)
        + "\n"
        + brief,
    )
    ctx.set_status("succeeded")
    return True


#: Opens a cluster brief's sibling list (gr661597): everything after it
#: names clusters other fix nodes own, so run_slice's acceptance-test
#: harvest (:func:`run_slice._acceptance_paths`) stops at it. One per
#: scope line, after the node's own ids.
OTHER_CLUSTERS_MARKER = "leave them alone:"


def _cluster_briefs(
    ctx: Any,
    digest_id: int,
    targets: list[int],
    clusters: list[tuple[str, list[str]]],
    head: str,
    digest: str,
    suspects: str = "",
    catch_alls: dict[str, str] | None = None,
) -> list[tuple[int, str]]:
    """One ``(fix node, brief)`` per cluster (release-train T1): the
    iteration's own fix nodes take the first clusters, and one sibling is
    minted per cluster beyond them
    (:func:`precis.plans.templates.mint_release_fix_clusters`) so the
    fixers run in parallel. A retried digest finds the nodes its first
    run minted among ``targets`` and mints none again; a surplus target
    (a re-digest that found fewer clusters) closes ``no-op``. A cluster
    named in ``catch_alls`` (:func:`_clusters_of`) has no ids: its brief
    names the problem lines and sends the fixer to the run itself. With
    a run-wide catch-all next to section catch-alls, the unlisted
    failures are partitioned between them (td730820): a section
    catch-all owns every failure its section's log shows, the run-wide
    one only failures no flagged section owns — a fixer each, never
    both."""
    from precis.plans import templates as _templates

    catch_alls = catch_alls or {}
    nodes = list(targets[: len(clusters)])
    if len(clusters) > len(nodes):
        nodes += _templates.mint_release_fix_clusters(
            ctx.store,
            digest_id,
            targets[0],
            [key for key, _ids in clusters[len(nodes) :]],
        )
    for tid in targets[len(clusters) :]:
        _rs._append_comment(
            ctx.store,
            tid,
            f"no-op: the digest split this red into {len(clusters)} "
            "cluster(s), each on its own fix node; none is left for this one.",
        )
        _rs.close_todo(ctx.store, tid, None)
    out: list[tuple[int, str]] = []
    for i, (tid, (key, ids)) in enumerate(zip(nodes, clusters, strict=True), start=1):
        others = ", ".join(
            f"{k} (td{t})"
            for t, (k, _) in zip(nodes, clusters, strict=True)
            if t != tid
        )
        if key in catch_alls:
            if key.startswith("run ") and any(k.startswith("job ") for k in catch_alls):
                # td730820: the run-wide catch-all and the section
                # catch-alls both read the run for what the id list
                # missed — without an explicit split, one unlisted
                # failure in a flagged section's shard is fixable by
                # both. The section fixers own their sections' unlisted
                # failures; the run-wide fixer takes only what no
                # flagged section owns.
                section_fixers = ", ".join(
                    f"{k} (td{t})"
                    for t, (k, _ids) in zip(nodes, clusters, strict=True)
                    if k in catch_alls and k.startswith("job ")
                )
                scope = (
                    f"cluster {i}/{len(clusters)}: {key} — the digest could "
                    f"not list every failing id ({catch_alls[key]}), so its "
                    "id list is incomplete: read the check.yml run for "
                    "failures no listed id names, but fix only failures "
                    "no flagged section owns — every failure a flagged "
                    "section's log shows is that section's own fixer's "
                    f"({section_fixers}), even when the id list missed "
                    "it; yours is only what no section's log claims. The "
                    "other clusters are fixed in parallel by their own "
                    f"nodes — {OTHER_CLUSTERS_MARKER} {others}."
                )
            else:
                scope = (
                    f"cluster {i}/{len(clusters)}: {key} — the digest could "
                    f"not list every failing id of this part "
                    f"({catch_alls[key]}), so its id list is incomplete: "
                    "read this section's log in the check.yml run and fix "
                    "every failure it shows, including ones the id list "
                    "missed, but none another cluster lists or another "
                    "section's log shows. The other clusters are fixed "
                    "in parallel by their own nodes — "
                    f"{OTHER_CLUSTERS_MARKER} {others}."
                )
        else:
            scope = (
                f"cluster {i}/{len(clusters)}: {key} — fix only these failing "
                f"ids: {', '.join(ids)}. The other clusters are fixed in "
                f"parallel by their own nodes — {OTHER_CLUSTERS_MARKER} {others}."
            )
        out.append(
            (
                tid,
                "\n".join(
                    part
                    for part in [
                        head,
                        mask_secrets(scope),
                        digest,
                        suspects,
                        _fix_rule(ctx.store, tid),
                    ]
                    if part
                ),
            )
        )
    return out


def _park_for_run(
    ctx: Any,
    handle: dict[str, Any],
    run_id: str,
    log_text: str,
    *,
    waiting: str = "still in progress, nothing failed yet",
    stuck: str = "still in progress",
) -> bool:
    """Park the handle until ``not_before`` (land_slice's handle
    deferral — poll cannot hand a handle back, so it is mutated in place
    and persisted to ``meta.compute_handle``) and re-digest then.
    ``waiting``/``stuck`` name what the park is for in the event line and
    the cap failure — a run still in progress, or an infra red waiting
    on its rerun (:func:`_infra_done`). Past :data:`_PARK_CAP` the job
    fails. ``False`` keeps the job running."""
    parks = int(handle.get("parks") or 0) + 1
    if parks > _PARK_CAP:
        _rc.fail_with_tail(
            ctx,
            f"{NAME}: run {run_id} {stuck} after {_PARK_CAP} "
            "parks; the plan tick re-dispatches within the node's retries",
            mask_secrets(log_text),
        )
        return True
    due = datetime.now(UTC) + _PARK_INTERVAL
    for key in ("pid", "pgid", "boot_id", "start_time"):
        handle.pop(key, None)
    Path(str(handle.get("exit_file") or os.devnull)).unlink(missing_ok=True)
    handle.update(not_before=due.strftime(_TS_FMT), parks=parks)
    ctx.append_chunk(
        "job_event",
        f"{NAME}: run {run_id} {waiting} — "
        f"re-digest after {due:%H:%M}Z (park {parks}/{_PARK_CAP})",
    )
    # Parked time must not eat the ssh_node wall deadline: it covers the
    # wait plus one fresh ci-failed run.
    ctx.set_meta(
        compute_handle=handle,
        compute_handle_released=False,
        deadline=time.time() + _PARK_INTERVAL.total_seconds() + wall_seconds(),
    )
    return False


def _relaunch_when_due(ctx: Any, handle: dict[str, Any]) -> bool:
    """Poll half of a park: ``False`` before ``not_before``; at or after
    it, drop the marker and run scripts/ci-failed on the same run again
    (the parked fields — ``run_id``, ``parks`` — carry onto the fresh
    handle). ``True`` only when the relaunch failed the job."""
    try:
        due = datetime.strptime(str(handle["not_before"]), _TS_FMT).replace(tzinfo=UTC)
    except (KeyError, ValueError):
        due = datetime.now(UTC)  # unreadable marker: do not park forever
    if datetime.now(UTC) < due:
        return False
    compute_launch.check()
    handle.pop("not_before", None)
    run_id = str(handle.get("run_id") or "")
    parks = int(handle.get("parks") or 0)
    if not run_id:
        ctx.record_failure(f"{NAME}: parked handle has no run_id to re-digest")
        return True
    fresh = _rc.launch_script(ctx, NAME, [run_id], script="ci-failed")
    if fresh is None:
        return True
    handle.clear()
    handle.update(fresh)
    handle["run_id"], handle["parks"] = run_id, parks
    ctx.set_meta(
        compute_handle=handle,
        compute_handle_released=False,
        deadline=time.time() + wall_seconds(),
    )
    return False


def poll(ctx: Any, handle: Any) -> bool:
    if isinstance(handle, dict) and handle.get("not_before"):
        return _relaunch_when_due(ctx, handle)
    done = _rc.finish_run(ctx, handle, NAME)
    if done is None:
        return not isinstance(handle, dict)
    exit_code, log_text = done
    params = dict((ctx.meta or {}).get("params") or {})
    if exit_code != 0:
        masked = mask_secrets(log_text)
        # The refusal pattern reads the script's own ``ci-failed:`` stderr
        # lines only — a partial digest (exit 1 past the metadata read)
        # can carry 'HTTP 403' as log content.
        err_lines = "\n".join(
            line for line in masked.splitlines() if line.startswith("ci-failed:")
        )
        auth = _AUTH_RE.search(err_lines)
        if auth is not None:
            run_id = str(handle.get("run_id") or params.get("run_id") or "")
            _rc.fail_with_tail(
                ctx,
                f"{NAME}: scripts/ci-failed got a GitHub auth refusal "
                f"({auth.group(0)}); next: run the token probe — submit "
                f"{NAME} with params.probe=true, params.run_id="
                f"{run_id or '<run-id>'} for the credential's permission line",
                masked,
            )
            return True
        _rc.fail_with_tail(
            ctx,
            f"{NAME}: scripts/ci-failed exit {exit_code}",
            masked,
        )
        return True
    if params.get("probe"):
        return _probe_done(ctx, log_text)
    return _digest_done(ctx, handle, params, log_text)


kill = _rc.kill

__all__ = [
    "COMPATIBLE_EXECUTORS",
    "DESCRIPTION",
    "NAME",
    "PARAMS_SCHEMA",
    "REQUIRES",
    "kill",
    "poll",
    "submit",
    "validate_submit",
    "wall_seconds",
]
