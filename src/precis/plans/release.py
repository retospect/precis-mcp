"""Release-pass plumbing for the dark release ops (td543733).

Spec: `me692430` § "4. Release pass, event-driven".
The ``release-pass`` template (:func:`precis.plans.templates.mint_release_pass`)
mints cut -> poll -> gate ``tests-green`` -> optional approval ask -> deploy; the three
mechanical ops (``release_cut``, ``ci_verdict_poll``, ``release_deploy``) share
what lives here:

- **The cut's facts flow through the plan root.** ``release_cut`` parses
  ``RELEASE_CUT: r<N> <sha>`` / ``RELEASE_RANGE: <prev>..<sha>`` from
  ``scripts/release --cut-only`` and calls :func:`record_cut`, which stamps
  ``meta.release = {rN, sha, range, repo, host, checkout, cut_at}`` on the plan root and
  reports a stand-down for child updates on core. On the old layout it
  rewrites the plan's open ``tests-green`` gates and loop ``until`` specs
  from the :data:`PENDING_RANGE` placeholder to the real range, and the
  approval ask's options to ``['deploy r<N>', 'hold']``, title and body —
  the ask names the cut it gates, never the ``r<N>`` placeholder a human
  answer would have to guess (gr595272). The later ops read
  :func:`release_of` with their own ``todo_id``. The ``release-fix`` loop's
  re-cut is a second ``release_cut`` (td543855): the same call overwrites
  ``meta.release`` whole, rewrites the still-open gate / loop / ask to the
  new range and r<N>, and reopens a ``tests-green`` gate an earlier cut's
  range had opened -- that verdict does not cover the new cut. Since
  release-train T1 the loop no longer re-cuts: its ``restamp`` node calls
  :func:`record_head`, which moves ``meta.release`` onto the release
  branch's head after a fix round (same gate/loop/ask writes, keeping
  ``cut_sha``/``cut_range``), and ``release_deploy`` stamps
  ``deploy_started_at`` (:func:`mark_deploy_started`) so a later
  release-fix land refuses (:func:`deploy_started`).
- **CI verdict and prod head writers**, store-side twins of
  ``scripts/release``'s ``record_ci_verdict`` / ``record_prod_head`` (the
  script cannot import this package; the row shapes are the same, so the
  gates in :mod:`precis.plans.gates` read either writer's rows). On
  either side a red verdict never replaces a ``waived`` row on the same
  sha — the red-test waiver is a standing decision only a fresh green
  supersedes (:func:`ci_verdict_rows`).
- **The shared round record** (:func:`record_round` / :func:`read_round`),
  store-side twins of ``scripts/round``'s publish: ``release.round`` holds
  the active release's row (``{n, branch, base, state, owner, cut_at,
  deploy?}``) so a second clone and the release loop read the same
  lifecycle state the coordinator's ``round.json`` tracks.
  :func:`update_round` is the release job types' write path (gr575362):
  ``release_cut`` creates the row (stamping just ``pass`` on a same-n
  ``cut`` row the script published first), ``release_deploy`` merges it
  forward to ``deployed``, and ``release_poll``'s dropped-pass abandon
  takes the same merge — a rank-ordered move that never lowers a state,
  lets a job-side terminal write take a rank-0 row only, never touches
  a higher ``n`` and never overwrites an unreadable row.
  :func:`pinned_deploy_sha` resolves the sha the runtime must serve (the
  round row's ``deploy.sha`` for this release, else the prod head);
  :func:`record_confirm` merges the runtime confirmation into the row
  (stamping ``state_at``) and
  ``meta.release.confirmed``, deferring to the script's own publish where
  it wrote first (td573432). ``release_cut`` also reads the row before
  cutting: :func:`round_confirmed` is the proof prod moved past the
  clone's own stale local record (``confirmed`` at its number or later —
  only ``confirmed`` means the release actually rolled out), and
  :func:`live_deploy_job` is the store-wide live ``release_deploy``
  check that blocks the local supersede.
- **One release gate** (:func:`may_release`) owns the clock, other open
  passes/rounds, prod/main ancestry, and deploy review/CI checks. The cut
  fails closed on malformed windows; deploy leaves those to the script's
  guard. Deploy excludes its own pass, round and branch from in-flight
  checks. The poll supplies its pinned comparison so a moving main cannot
  change the cut's scope.
- **The approval check** (:func:`approval`): manual passes require the
  blocking ask's ``deploy r<N>`` answer. With ``release.auto_deploy`` on at
  mint there is no approval node; the deploy depends on the CI gate and
  rechecks :func:`may_release` at dispatch and launch. Turning the setting
  off holds an unattended pass. Existing asks still respect a human hold;
  :func:`auto_answer_approval` supports passes minted before this change.

"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from precis import content as content_api
from precis import jobapi
from precis.jobrows.history import factory as jobrow_history
from precis.jobrows.live import factory as jobrow_live
from precis.jobrows.live.factory import _LIVE_DEPLOY_JOB_SQL as _LIVE_DEPLOY_JOB_SQL
from precis.mcpd.verbcall import render_verb
from precis.plans.gates import (
    CI_VERDICTS_KEY,
    PROD_HEAD_KEY,
    _prefix_match,
    read_ci_verdicts,
    read_prod_head,
)
from precis.principal import worker_comment_meta
from precis.store.types import TODO_BODY_KIND, ChunkInsert, Tag
from precis.todocore import comments as todocore_comments
from precis.todocore import links as todocore_links
from precis.todocore import plan as todocore_plan
from precis.todocore import read as todocore_read
from precis.todocore import write as todocore_write
from precis.todorows import locks as lockrow
from precis.todorows import tree as treerow
from precis.utils import handle_registry

if TYPE_CHECKING:
    from mcp_dispatch_pg import Content

    from precis.store import Store

log = logging.getLogger(__name__)

#: ``tests-green`` range of a release-pass gate minted before its cut (a
#: valid sha shape that matches no commit: the gate stays closed).
PENDING_RANGE = "0000000"
#: The approval ask's options; ``r<N>`` is filled in at the cut.
APPROVE_OPTION = "deploy {rn}"
HOLD_OPTION = "hold"
#: Abbreviation length of recorded shas (``scripts/release.LANDED_SHA_LEN``).
LANDED_SHA_LEN = 12
#: Caps, the same as ``scripts/release``'s.
MAX_CI_VERDICTS = 500
MAX_LANDED = 2000

#: The todo's comment chunk kind (``handlers.todo._COMMENT_KIND``; restated).
_COMMENT_KIND = "todo_comment"
_CLOSED = frozenset({"done", "won't-do", "cancelled"})

CUT_RE = re.compile(r"^RELEASE_CUT: (r\d+) ([0-9a-f]{7,40})\s*$", re.MULTILINE)
RANGE_RE = re.compile(r"^RELEASE_RANGE: (\S+)\s*$", re.MULTILINE)
DEPLOYED_RE = re.compile(
    r"^RELEASE_DEPLOYED: (r\d+) ([0-9a-f]{7,40}) ([0-9a-f]{7,40}|-)\s*$",
    re.MULTILINE,
)
_RN_RE = re.compile(r"^r\d+$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REMOTE_RE = re.compile(
    r"github\.com[:/]+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def _stamp(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def repo_from_remote(url: str) -> str | None:
    """``owner/repo`` from a GitHub remote url (ssh or https), else ``None``."""
    m = _REMOTE_RE.search(url.strip())
    return m.group(1) if m else None


def valid_repo(repo: object) -> str | None:
    """``repo`` when it is an ``owner/repo`` slug, else ``None``."""
    if isinstance(repo, str) and _REPO_RE.fullmatch(repo.strip()):
        return repo.strip()
    return None


# ── parse the script's result lines ────────────────────────────────


def parse_cut(text: str) -> tuple[str, str, str] | None:
    """``(rN, sha, range)`` from ``scripts/release --cut-only`` output; the
    range defaults to the sha when the script printed none."""
    m = CUT_RE.search(text)
    if m is None:
        return None
    rn, sha = m.group(1), m.group(2)
    r = RANGE_RE.search(text)
    return rn, sha, r.group(1) if r else sha


def parse_deployed(text: str) -> tuple[str, str, str] | None:
    """``(rN, head, prev)`` from ``--deploy-only`` output (``prev`` is ''
    when prod had no head)."""
    m = DEPLOYED_RE.search(text)
    if m is None:
        return None
    prev = m.group(3)
    return m.group(1), m.group(2), "" if prev == "-" else prev


# ── plan reads and writes ──────────────────────────────────────────


class ReleaseLayoutError(RuntimeError):
    """The operation requires release data in a layout it cannot use."""


def _is_copied(store: Store) -> bool:
    """Only database-backed stores have a copy ledger."""
    return getattr(store, "pool", None) is not None and content_api.is_copied(store)


def on_core(store: Store) -> bool:
    """Use the selected todo layout and refuse a frozen legacy fallback."""
    if todocore_read.on_core("todo"):
        return True
    if _is_copied(store):
        raise ReleaseLayoutError(
            "release records on a copied database require todo in PRECIS_CORE_KINDS"
        )
    return False


def stood_down(store: Store, operation: str, *, uses_jobs: bool = True) -> str | None:
    """Why a legacy release operation must stand down, including after a copy."""
    if (
        todocore_read.on_core("todo")
        or (uses_jobs and jobapi.on_run())
        or _is_copied(store)
    ):
        return f"{operation} stood down: it requires the old release layout"
    return None


def require_layout(store: Store, operation: str, *, uses_jobs: bool = True) -> None:
    if reason := stood_down(store, operation, uses_jobs=uses_jobs):
        raise ReleaseLayoutError(reason)


def plan_root(store: Store, todo_id: int) -> int:
    """The id in ``todo_id``'s ``plan:<id>`` tag; a todo without one is its
    own root."""
    if on_core(store):
        with store.pool.connection() as conn:
            return (
                todocore_plan.plan_root(todocore_read.reader(conn), todo_id) or todo_id
            )
    for tag in store.tags_for(todo_id):
        value = str(tag.value)
        if value.startswith("plan:") and value[5:].isdigit():
            return int(value[5:])
    return todo_id


def release_of(store: Store, todo_id: int) -> dict[str, Any] | None:
    """The plan root's ``meta.release`` for a node of the plan, or ``None``
    before the cut has recorded one."""
    root = plan_root(store, todo_id)
    if todocore_read.on_core("todo"):
        with store.pool.connection() as conn:
            row = todocore_read.live(
                todocore_read.reader(conn), [root], types=["todo"]
            ).get(root)
        rel = todocore_read.value(row, "release") if row is not None else None
    else:
        ref = store.get_ref(kind="todo", id=root)
        rel = (ref.meta or {}).get("release") if ref is not None else None
    return _valid_release(rel)


def _valid_release(rel: Any) -> dict[str, Any] | None:
    if not isinstance(rel, dict) or not _RN_RE.match(str(rel.get("rN") or "")):
        return None
    return rel


@contextmanager
def _edit_release(store: Store, todo_id: int) -> Iterator[tuple[int, dict[str, Any]]]:
    """Lock the plan root, then read its release and save changed keys as one value."""
    root = plan_root(store, todo_id)
    with store.atomic() as conn:
        content: Content | None
        if todocore_read.on_core("todo"):
            content = todocore_read.reader(conn)
            content.lock([root], wait=True)
            row = todocore_read.live(content, [root], types=["todo"]).get(root)
            if row is None:
                raise ValueError(f"td{root} is not a live todo")
            previous = _valid_release(todocore_read.value(row, "release"))
        else:
            content = None
            lockrow.lock_record_marker(conn, ref_id=root)
            ref = store.get_ref(kind="todo", id=root)
            previous = _valid_release((ref.meta or {}).get("release") if ref else None)
        release = dict(previous or {})
        yield root, release
        if release != (previous or {}):
            if content is None:
                store.stamp_ref_meta(root, {"release": release})
            else:
                todocore_write.stamp(content, root, {"release": release})


def pinned_host(store: Store, todo_id: int) -> str | None:
    """The node the plan's cut ran on (``meta.release.host``), else ``None``."""
    rel = release_of(store, todo_id)
    host = str((rel or {}).get("host") or "").strip()
    return host or None


#: The DB-only setting naming the host the first cut of a pass runs on
#: (``precis.settings.REGISTRY``, gr713351).
_CUT_HOST_KEY = "release.cut_host"


def cut_host(store: Store) -> str | None:
    """``release.cut_host`` resolved fresh, stripped; ``None`` when unset,
    blank or unreadable. The first cut has no ``meta.release.host`` to pin
    to (:func:`pinned_host`), and the cut's checkout is the deploy's — a
    host with no private deploy overlay cannot deploy from it (gr713351).
    A read fault answers ``None`` so the caller holds the cut."""
    from precis import settings

    try:
        settings.invalidate(_CUT_HOST_KEY)
        host = (settings.get_str(_CUT_HOST_KEY, store=store) or "").strip()
    except Exception:
        return None
    return host or None


# ── the release-fix mode (release.fix_mode) ──────────────────────

#: The DB-only setting choosing how a test red is fixed
#: (``precis.settings.REGISTRY``): ``clusters`` (the digest splits the red
#: into one cheap fixer per cluster), ``owner`` (one top-rung fixer owns
#: the whole red, every iteration), ``escalate`` (clusters on iteration 1,
#: the owner from iteration 2).
FIX_MODE_KEY = "release.fix_mode"
FIX_MODES = ("clusters", "owner", "escalate")
FIX_MODE_DEFAULT = "clusters"

#: ``meta.release_fix_owner`` on the fix node ``ci_red_digest`` made the
#: owner of a whole red: ``{mode, iteration, run_id}``. Written last, so
#: it doubles as the once-per-run marker a retried digest honours.
RELEASE_FIX_OWNER_KEY = "release_fix_owner"


def fix_mode(store: Store) -> str:
    """``release.fix_mode`` read strictly (a failed read is not "unset"),
    one of :data:`FIX_MODES`. A failed read and an unrecognised value both
    answer ``clusters`` — today's behaviour, never the pricier owner
    session — with a logged warning."""
    from precis import settings

    try:
        raw = settings._db_read_strict(store, FIX_MODE_KEY)
    except Exception:
        log.warning(
            "%s: settings read failed; using %s",
            FIX_MODE_KEY,
            FIX_MODE_DEFAULT,
            exc_info=True,
        )
        return FIX_MODE_DEFAULT
    if raw is None:
        raw = str(settings.REGISTRY[FIX_MODE_KEY].default)
    mode = raw.strip().lower()
    if mode not in FIX_MODES:
        log.warning(
            "%s: unrecognised value %r; using %s", FIX_MODE_KEY, raw, FIX_MODE_DEFAULT
        )
        return FIX_MODE_DEFAULT
    return mode


def release_target_of(store: Store, todo_id: int) -> dict[str, Any] | None:
    """The pass's recorded cut — ``{sha, upto}`` on the plan root's
    ``meta.release_target``, stamped by ``release_poll`` at mint
    (gr592271): ``sha`` the newest fully-reviewed head the poll
    computed, ``upto`` the sha12s on main at-or-before it and ahead of
    prod. ``release_cut`` gates the first cut on exactly the lands in
    ``upto`` — a newer land's open review does not hold it — and passes
    ``sha`` to ``scripts/release --sha``. ``None`` when the pass was
    minted without one (a hand mint, or pre-gr592271): the cut falls
    back to the whole-gate tip."""
    require_layout(store, "release_target_of", uses_jobs=False)
    ref = store.get_ref(kind="todo", id=plan_root(store, todo_id))
    t = (ref.meta or {}).get("release_target") if ref is not None else None
    if not isinstance(t, dict):
        return None
    sha = str(t.get("sha") or "").strip().lower()
    upto = t.get("upto")
    if not sha or not isinstance(upto, list):
        return None
    return {"sha": sha, "upto": [str(s).lower() for s in upto]}


def pin_refusal(
    rel: dict[str, Any] | None, *, host: str | None, checkout: str | None = None
) -> str | None:
    """Why the deploy may not run on ``host`` / ``checkout``, or ``None``.

    ``cut`` and ``deploy`` share one checkout (the ``.release-owner``
    marker ``scripts/release`` leaves there makes it the release's owner),
    so a deploy off the recorded host or checkout is refused. A cut that
    recorded neither (older plans) pins nothing; ``checkout`` ``None``
    skips the checkout check (the tick that mints the job is not the
    worker that runs it)."""
    if not rel:
        return None
    want_host = str(rel.get("host") or "").strip()
    if want_host and host != want_host:
        return (
            f"the cut ran on {want_host!r}, not {host or 'an unpinned worker'!r}; "
            f"next: run the deploy on {want_host!r} (params.target_node={want_host!r})"
        )
    want_checkout = str(rel.get("checkout") or "").strip()
    if want_checkout and checkout is not None and checkout != want_checkout:
        return (
            f"the cut ran in checkout {want_checkout!r}, not {checkout!r}; "
            f"next: point PRECIS_SLICE_ROOT at {want_checkout!r} on "
            f"{want_host or 'the cut host'!r}"
        )
    return None


# ── the release-fix land target (release-train T1) ─────────────────

#: ``meta.land_target`` on a slice todo: the release branch the slice's
#: worktree is cut from and its land targets — ``release/r<N>``, never
#: main (release-train.md T1). ``run_slice`` cuts the tree from
#: ``origin/<target>``; ``land_slice`` ships it ``--onto <target>``.
LAND_TARGET_KEY = "land_target"
#: The same target stated in a brief: a ``land target: release/r<N>``
#: line in the todo body or its newest ``brief:`` comment.
_LAND_TARGET_LINE = re.compile(
    r"^\s*land target\s*:\s*(release/r\d+)\s*\.?\s*$", re.IGNORECASE | re.MULTILINE
)
_RELEASE_BRANCH_RE = re.compile(r"^release/r\d+$")


def release_branch(rn: str) -> str:
    """``release/r<N>`` for ``rN`` (``scripts/round cut``'s branch name)."""
    return f"release/{rn}"


def land_target_of(meta: dict[str, Any] | None, *texts: str | None) -> str | None:
    """The release branch a slice lands on, else ``None`` (main).
    ``meta.land_target`` wins; else the first ``land target:`` line in
    ``texts`` (the brief). Anything not shaped ``release/r<N>`` is
    ignored: a malformed target must never redirect a land."""
    raw = str((meta or {}).get(LAND_TARGET_KEY) or "").strip()
    if _RELEASE_BRANCH_RE.fullmatch(raw):
        return raw
    for text in texts:
        m = _LAND_TARGET_LINE.search(text or "")
        if m is not None:
            return m.group(1)
    return None


def _plan_nodes(store: Store, root: int) -> list[tuple[int, dict[str, Any], str]]:
    """``(id, meta, status)`` of every live todo tagged ``plan:<root>``."""
    require_layout(store, "release plan node scan", uses_jobs=False)
    with store.pool.connection() as conn:
        rows = treerow.live_todos_with_plan_tag(conn, plan_tag=f"plan:{root}")
    return [(int(i), dict(m or {}), str(s or "open")) for i, m, s in rows]


def _tests_green(spec: object) -> bool:
    return isinstance(spec, dict) and spec.get("kind") == "tests-green"


def approval_options(rn: str) -> list[str]:
    return [APPROVE_OPTION.format(rn=rn), HOLD_OPTION]


def approval_title(rn: str) -> str:
    """The approval ask's title — ``"r<N>"`` at mint, the cut's release
    once :func:`record_cut` fills it."""
    return f"Deploy the release? (answer 'deploy {rn}' or 'hold')"


def approval_body(rn: str) -> str:
    """The approval ask's body — ``"r<N>"`` at mint, the cut's release
    once :func:`record_cut` fills it."""
    return (
        "Deploy this plan's release only if its CI verdict is green; this "
        "ask is blocked until the verdict gate passes, so do not answer "
        "while it is open. Then answer with "
        f"{render_verb('put', 'todo', id='<this>', text=f'answer: deploy {rn}')} and close "
        "this todo; 'hold' (or any other answer) deploys nothing."
    )


def record_cut(
    store: Store,
    todo_id: int,
    rn: str,
    sha: str,
    rng: str,
    *,
    repo: str | None = None,
    host: str | None = None,
    checkout: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Stamp the cut on ``todo_id``'s plan (module docstring); returns one
    note per node written. ``host`` / ``checkout`` are the node and repo
    root the cut ran in; the deploy must run in the same pair
    (:func:`pin_refusal`)."""
    when = _stamp(now or datetime.now(UTC))
    rel: dict[str, Any] = {"rN": rn, "sha": sha, "range": rng, "cut_at": when}
    if valid_repo(repo):
        rel["repo"] = repo
    if host:
        rel["host"] = host
    if checkout:
        rel["checkout"] = checkout
    with _edit_release(store, todo_id) as (root, record):
        record.clear()
        record.update(rel)
        notes = [f"td{root}: meta.release = {rn} {sha[:9]} ({rng})"]
        return notes + _follow_release(store, root, rn, sha, rng)


def record_head(
    store: Store, todo_id: int, sha: str, *, now: datetime | None = None
) -> list[str]:
    """Restamp ``todo_id``'s plan onto ``sha`` — the release branch's head
    after a fix round landed on it (release-train T1) — with NO cut:
    ``meta.release`` keeps ``rN``/repo/host/checkout/``cut_at``, its
    ``sha`` and the range's end move to the head, and it gains
    ``cut_sha``/``cut_range`` (the first restamp keeps the cut's own) and
    ``head_at``. The open ``tests-green`` gate, the loop's ``until`` and
    the approval ask follow exactly as :func:`record_cut` writes them, so
    the poll, the digest and the gate all key on the head. Raises
    ``ValueError`` when the plan recorded no cut."""
    with _edit_release(store, todo_id) as (root, rel):
        if not rel:
            raise ValueError(f"td{root} has no recorded cut")
        rn, old = str(rel["rN"]), str(rel.get("range") or "")
        left = old.split("..", 1)[0] if ".." in old else ""
        rng = f"{left}..{sha[:LANDED_SHA_LEN]}" if left else sha[:LANDED_SHA_LEN]
        rel.update(
            sha=sha,
            range=rng,
            cut_sha=rel.get("cut_sha") or rel.get("sha"),
            cut_range=rel.get("cut_range") or old,
            head_at=_stamp(now or datetime.now(UTC)),
        )
        notes = [f"td{root}: meta.release head = {rn} {sha[:9]} ({rng})"]
        return notes + _follow_release(store, root, rn, sha, rng)


#: The row lock a read-modify-write of the plan root's ``meta.release``
#: takes (:func:`mark_deploy_started`, ``release_poll.follow_moved_head``).
_LOCK_ROOT_SQL = lockrow.record_lock_sql()


def mark_deploy_started(
    store: Store, todo_id: int, *, now: datetime | None = None
) -> str:
    """Stamp ``meta.release.deploy_started_at`` on the plan root — the
    moment ``release_deploy`` launches; from then on the release takes
    no more fixes (:func:`deploy_started`). One note.

    The stamp rewrites the whole ``release`` key, and so does a restamp
    (:func:`record_head`): the record is read under a row lock on the
    plan root, the lock ``release_poll.follow_moved_head`` holds while it
    restamps, so neither write drops the other's (gr741486)."""
    with _edit_release(store, todo_id) as (root, rel):
        if not rel:
            return "deploy start not recorded: no cut on the plan"
        when = _stamp(now or datetime.now(UTC))
        rel["deploy_started_at"] = when
    return f"td{root}: meta.release.deploy_started_at = {when}"


def clear_deploy_started(store: Store, todo_id: int) -> str:
    """Drop ``meta.release.deploy_started_at`` — the deploy refused
    before touching any host (release-train T3 review F5), so the
    release takes fixes again. One note. Read and written under the
    plan root's row lock like :func:`mark_deploy_started`."""
    with _edit_release(store, todo_id) as (root, rel):
        if "deploy_started_at" not in rel:
            return "deploy start: nothing to clear"
        del rel["deploy_started_at"]
    return f"td{root}: meta.release.deploy_started_at cleared (no host touched)"


def deploy_started(store: Store, todo_id: int) -> str | None:
    """Why the plan's release takes no more fixes, else ``None``: its
    deploy has started or pinned a sha — ``meta.release`` carries
    ``deploy_started_at``, a ``deploy_scope`` or a ``confirmed`` stamp, or
    the ``release.round`` row for its number is past the open states or
    names a ``deploy.sha``. The deploy owner writes both records, so a
    land on another host reads the deploy's own view here, not its local
    round lock (release-train T1). No cut on the plan: ``None``."""
    rel = release_of(store, todo_id)
    if rel is None:
        return None
    rn = str(rel["rN"])
    if rel.get("deploy_started_at"):
        return f"release {rn}'s deploy started at {rel['deploy_started_at']}"
    if rel.get("deploy_scope") or rel.get("confirmed"):
        return f"release {rn} is already deployed"
    row = read_round(store)
    if isinstance(row, dict) and row.get("n") == int(rn[1:]):
        state = row.get("state")
        if isinstance(state, str) and state and state not in _ROUND_OPEN_STATES:
            return f"{ROUND_KEY} records {rn} {state}"
        dep = row.get("deploy")
        if isinstance(dep, dict) and dep.get("sha"):
            return f"{ROUND_KEY} pins {rn}'s deploy at {str(dep['sha'])[:12]}"
    return None


def _follow_release(store: Store, root: int, rn: str, sha: str, rng: str) -> list[str]:
    """Point the plan's open ``tests-green`` gate, loop ``until`` and
    approval ask at ``rn``/``sha``/``rng`` (and reopen a gate an earlier
    range opened) — :func:`record_cut` and :func:`record_head`'s shared
    writes. One note per node written."""
    if reason := stood_down(
        store, "release gate, loop and approval updates", uses_jobs=False
    ):
        return [reason]
    notes: list[str] = []
    new_gate = {"kind": "tests-green", "args": {"range": rng}}
    for node_id, meta, status in _plan_nodes(store, root):
        if node_id == root:
            continue
        if status == "done" and _tests_green(meta.get("gate")):
            if meta["gate"] != new_gate:
                # Opened on an earlier cut's range: that verdict says nothing
                # about this cut, so the gate closes again over the new one.
                store.stamp_ref_meta(node_id, {"gate": new_gate, "gate_result": None})
                store.add_tag(
                    node_id,
                    Tag.closed("STATUS", "open"),
                    set_by="system",
                    replace_prefix=True,
                )
                notes.append(f"td{node_id}: gate reopened -> {rn}")
            continue
        if status in _CLOSED:
            continue
        updates: dict[str, Any] = {}
        if _tests_green(meta.get("gate")):
            updates["gate"] = new_gate
            updates["gate_result"] = None
        loop = meta.get("loop")
        if isinstance(loop, dict) and _tests_green(loop.get("until")):
            updates["loop"] = {**loop, "until": new_gate}
        ask = meta.get("ask")
        if isinstance(ask, dict) and ask.get("kind") == "approval":
            updates["ask"] = {
                **ask,
                "options": approval_options(rn),
                "context": f"release/{rn} at {sha[:9]} ({rng}); green CI gates this ask",
            }
            # The ask names its release once the cut exists — no 'r<N>'
            # placeholder left for a human answer to guess (gr595272).
            store.chunks.set_ref_title(node_id, approval_title(rn), source="system")
            store.chunks.replace_body_chunk(
                node_id,
                approval_body(rn),
                chunk_kind=TODO_BODY_KIND,
                source="system",
                reason=f"the {rn} cut is recorded; the ask names it",
            )
        if updates:
            store.stamp_ref_meta(node_id, updates)
            notes.append(f"td{node_id}: {', '.join(sorted(updates))} -> {rn}")
    return notes


def _newest_answer(store: Store, todo_id: int) -> str | None:
    if on_core(store):
        with store.pool.connection() as conn:
            pieces = todocore_comments.pieces(
                todocore_read.reader(conn), todo_id, _COMMENT_KIND
            )
        newest_piece = next(
            (
                row
                for row in reversed(pieces)
                if str(row.text or "").lstrip().lower().startswith("answer:")
            ),
            None,
        )
        return (
            str(newest_piece.text).lstrip()[len("answer:") :].strip()
            if newest_piece is not None
            else None
        )
    comments = [
        c
        for c in store.chunks.list_chunks_for_ref(todo_id)
        if c.chunk_kind == _COMMENT_KIND and str(c.text or "").strip()
    ]
    answers = [
        c for c in comments if str(c.text).lstrip().lower().startswith("answer:")
    ]
    if not answers:
        return None
    newest = max(answers, key=lambda c: (c.ord, c.id))
    return str(newest.text).lstrip()[len("answer:") :].strip()


def _approval_asks(store: Store, todo_id: int) -> list[int]:
    """The ``blocked-by`` targets of ``todo_id`` whose ``meta.ask.kind`` is
    ``approval``."""
    core = on_core(store)
    with store.pool.connection() as conn:
        if core:
            return [
                row.id
                for _, row in todocore_links.blockers(
                    todocore_read.reader(conn), [todo_id]
                )
                if row is not None
                and isinstance(ask := todocore_read.value(row, "ask"), dict)
                and ask.get("kind") == "approval"
            ]
        rows = treerow.approval_blocker_ids(conn, ref_id=todo_id)
    return [int(r[0]) for r in rows]


#: Engine-review blocker clauses share one refusal line. The deploy hold
#: watchdog uses the same separator to recover each clause's next step.
REVIEW_BLOCKER_SEPARATOR = "; "


def may_release(
    store: Store,
    stage: Literal["cut", "deploy"],
    *,
    todo_id: int | None = None,
    repo: str | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    notes: list[str] | None = None,
    compare: dict[str, Any] | None = None,
    checks: tuple[Literal["clock", "flight", "head", "branches", "deploy"], ...] = (
        "clock",
        "flight",
        "head",
        "branches",
        "deploy",
    ),
) -> tuple[bool, str]:
    """One release policy for cut and deploy; the deploy excludes its own pass.

    The poll supplies its pinned comparison and runs clock/flight before its
    scan, then head afterwards. Deploy reads main fresh. Malformed windows
    hold cuts but leave the deploy script's backup guard in charge. All
    other unreadable checks refuse, including CI on the exact release head.
    That head is the release branch's live one: a recorded sha the branch
    has moved past refuses until the pass restamped and polled the new
    head (gr741486).
    Reasons remain the poll's blocker lines; callers add their operation text.
    """
    from precis import settings
    from precis.plans import pr_class
    from precis.workers.job_types import release_poll as rp

    now = now or datetime.now(UTC)
    try:
        if reason := stood_down(store, "release cut/deploy gate"):
            return False, reason
        rel = release_of(store, todo_id) if todo_id is not None else None
        own = plan_root(store, todo_id) if stage == "deploy" and todo_id else None
        if "clock" in checks:
            windows = rp.parse_windows(
                settings.get_str(rp.WINDOWS_SETTING, store=store) or ""
            )
            if windows is None:
                if stage == "cut":
                    return False, f"{rp.WINDOWS_SETTING} is unparsable: nothing minted"
            else:
                hit = rp.in_window(now, windows)
                if hit is not None:
                    return False, f"inside the no-release window {hit}Z"
        if "flight" in checks:
            rid = rp._open_pass_id(store, exclude=own)
            if rid is not None:
                return False, f"release-pass td{rid} is open"
            blocked = rp._round_blocker(
                store,
                now,
                dry_run=dry_run,
                notes=notes if notes is not None else [],
                exclude_n=(
                    int(str(rel["rN"])[1:]) if stage == "deploy" and rel else None
                ),
            )
            if blocked is not None:
                return False, blocked
        if "head" in checks:
            repo = pr_class.resolve_repo(
                store, repo or str((rel or {}).get("repo") or "")
            )
            if not repo:
                return False, "no GitHub owner/repo; next: set release.repo"
            base = rp._API.format(repo=repo)
            cmp_ = (
                compare
                if compare is not None
                else pr_class._get_json(f"{base}/compare/prod...main", {})
            )
            if not isinstance(cmp_, dict):
                raise pr_class.GitHubUnreadable(
                    f"GET {base}/compare/prod...main: expected an object"
                )
            try:
                behind = int(cmp_["behind_by"])
            except (KeyError, TypeError, ValueError):
                raise pr_class.GitHubUnreadable(
                    f"GET {base}/compare/prod...main: no ahead_by/behind_by"
                ) from None
            status = str(cmp_.get("status") or "unknown")
            if behind > 0 or status == "diverged":
                return False, f"prod has commits main lacks ({status})"
        if "branches" in checks:
            repo = pr_class.resolve_repo(
                store, repo or str((rel or {}).get("repo") or "")
            )
            if not repo:
                return False, "no GitHub owner/repo; next: set release.repo"
            flying = (
                rp._in_flight(store, repo, exclude_n=int(str(rel["rN"])[1:]))
                if stage == "deploy" and rel
                else rp._in_flight(store, repo)
            )
            if flying is not None:
                return False, f"{flying} is in flight"
        if stage == "deploy" and "deploy" in checks:
            if rel is None or todo_id is None:
                return False, "no cut recorded (meta.release)"
            held = rp.deploy_review_blockers(store, todo_id)
            if held:
                return (
                    False,
                    f"{rel['rN']} waits on its engine reviews — "
                    f"{REVIEW_BLOCKER_SEPARATOR.join(held)}",
                )
            sha12 = str(rel.get("sha") or "").lower()[:LANDED_SHA_LEN]
            # gr741486: the verdict below is the recorded sha's. A push
            # after the loop closed (a carried corrective) leaves it green
            # on a head the release no longer has, so the branch's live
            # head must be the recorded one; ``release_poll`` restamps
            # and polls a moved head (``follow_moved_head``).
            head = rp.release_head(store, rel)
            if head is None:
                return (
                    False,
                    f"release/{rel['rN']} head unreadable; next tick retries",
                )
            if not sha12 or not head.lower().startswith(sha12):
                return (
                    False,
                    f"release/{rel['rN']} head {head[:9]} is not the recorded "
                    f"{sha12[:9] or 'sha'} — the pass polls the new head first",
                )
            verdict = _newest_sha_verdict(store, sha12)
            if not sha12 or verdict is None or verdict.get("verdict") != "green":
                return (
                    False,
                    f"CI verdict is not green on {sha12 or 'the release head'}",
                )
    except pr_class.GitHubUnreadable as exc:
        return False, f"GitHub unreadable ({exc}); nothing minted, next tick retries"
    except Exception as exc:
        # gr730612: carry the first line of the underlying error (the ref
        # and git's message) — a type-only line hid a missing release
        # branch for two days of ticks.
        text = str(exc).strip()
        detail = text.splitlines()[0].strip()[:200] if text else ""
        suffix = f": {detail}" if detail else ""
        return (
            False,
            f"release gate unreadable ({type(exc).__name__}){suffix}; "
            "next tick retries",
        )
    return True, ""


def approval(store: Store, todo_id: int) -> tuple[str | None, str]:
    """``(rN, why)``: ``rN`` is the release the deploy todo ``todo_id`` may
    deploy, or ``None`` with the reason it may not. Approved means: the
    plan recorded a cut and either standing auto-deploy is armed without
    an ask, or every blocking approval ask names ``deploy <rN>``. The
    caller must also enforce :func:`may_release`."""
    rel = release_of(store, todo_id)
    if rel is None:
        return None, f"no cut recorded on td{plan_root(store, todo_id)} (meta.release)"
    rn = str(rel["rN"])
    asks = _approval_asks(store, todo_id)
    if not asks and auto_deploy_armed(store):
        return rn, f"approved: {_AUTO_DEPLOY_KEY}"
    if not asks:
        return None, f"no approval ask blocks td{todo_id}; a deploy needs one"
    want = APPROVE_OPTION.format(rn=rn).lower()
    for ask_id in asks:
        answer = _newest_answer(store, ask_id)
        if answer is None:
            return None, f"approval td{ask_id} has no answer: comment yet"
        text = answer.lower()
        if want not in text or HOLD_OPTION in text.split():
            return None, (
                f"approval td{ask_id} answered {answer[:80]!r}, not {want!r}; "
                "nothing deploys"
            )
    return rn, f"approved: {want} (td{', td'.join(str(a) for a in asks)})"


# ── the standing approval (release.auto_deploy, td573809) ─────────

#: The DB-only setting arming the auto-answer (``precis.settings.REGISTRY``).
_AUTO_DEPLOY_KEY = "release.auto_deploy"

#: ``release.round`` states that let the tick answer for the deploy — the
#: open-release lifecycle (``scripts/lib/round_state.py::OPEN_STATES``,
#: ``scripts/round._OPEN_STATES``; a test pins them equal). A partial
#: rollout (``deploying``/``deployed``) and every terminal state refuse.
_ROUND_OPEN_STATES = frozenset({"cut", "gating", "fixing", "green"})


def auto_deploy_armed(store: Store) -> bool:
    """``release.auto_deploy`` resolved fresh; a read fault answers
    ``False`` — the ask then mints as the human item it always was."""
    from precis import settings

    try:
        settings.invalidate(_AUTO_DEPLOY_KEY)
        return settings.get_bool(_AUTO_DEPLOY_KEY, store=store) is True
    except Exception:
        return False


def _round_raw(store: Store) -> str | None:
    """The ``app_settings`` row for ``release.round`` — raises on a
    database error (``settings._db_read`` swallows one as ``None``, which
    here would read as "no round" and could arm a deploy)."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = %s",
            (ROUND_KEY,),
        ).fetchone()
    return None if row is None else str(row[0])


def _blocks_release_deploy(store: Store, blocks: object) -> bool:
    """``ask.blocks`` names a live todo whose ``meta.op`` is
    ``release_deploy`` — the auto-answer only ever speaks for that ask."""
    if not isinstance(blocks, str):
        return False
    parsed = handle_registry.parse(blocks)
    if parsed is None or parsed[0] != "todo" or parsed[1]:
        return False
    if on_core(store):
        with store.pool.connection() as conn:
            row = todocore_read.live(
                todocore_read.reader(conn), [parsed[2]], types=["todo"]
            ).get(parsed[2])
        return row is not None and todocore_read.value(row, "op") == "release_deploy"
    ref = store.get_ref(kind="todo", id=parsed[2])
    return ref is not None and (ref.meta or {}).get("op") == "release_deploy"


def _newest_sha_verdict(store: Store, sha12: str) -> dict[str, Any] | None:
    """The newest ``release.ci_verdicts`` row on ``sha12`` — the cut's
    exact sha only: no range equality and no prod-head fallback (the
    ``tests-green`` gate allows both; an unattended deploy needs the
    verdict recorded on the sha it will deploy)."""
    best: tuple[str, int] | None = None
    pick: dict[str, Any] | None = None
    for i, row in enumerate(read_ci_verdicts(store)):
        if str(row.get("sha") or "").lower()[:LANDED_SHA_LEN] != sha12:
            continue
        key = (str(row.get("at") or ""), i)
        if best is None or key >= best:
            best, pick = key, row
    return pick


def _open_round_record(
    store: Store, rn: str, sha12: str
) -> tuple[dict[str, Any] | None, str, bool]:
    """``(row, "", False)`` when ``release.round`` names an open round on
    ``sha12``, else ``(None, <refusal>, <final>)``. Unlike ``release_poll``
    — where absent means no round — an absent record refuses the deploy
    answer: at approval time a round must be open and name this release's
    head sha (me573231).

    ``final`` marks the refusals no later write can heal — the ask goes
    back to a human on them (gr595272): a row naming another release, a
    non-open state or another head sha, and a row no writer can repair
    (unparsable, non-dict or stateless — ``update_round`` never
    overwrites one). An absent row is not final: the cut skips the
    ``update_round`` write when its host is unknown, so a later
    ``scripts/round`` publish can still land it; a database fault
    retries."""
    try:
        raw = _round_raw(store)
    except Exception as exc:
        return None, f"{ROUND_KEY} unreadable ({type(exc).__name__})", False
    if not raw or not raw.strip():
        return None, f"no open round: {ROUND_KEY} is absent", False
    try:
        rec = json.loads(raw)
    except ValueError:
        return None, f"{ROUND_KEY} is unparsable", True
    if not isinstance(rec, dict):
        return None, f"{ROUND_KEY} is not a record", True
    state = rec.get("state")
    if not isinstance(state, str) or not state:
        return None, f"{ROUND_KEY} carries no state", True
    want_n = int(rn[1:])
    if rec.get("n") != want_n:
        return None, f"{ROUND_KEY} is r{rec.get('n', '?')}, not {rn}", True
    if state not in _ROUND_OPEN_STATES:
        return None, f"round r{want_n} is not open ({state})", True
    base = str(rec.get("base") or "").strip().lower()
    if base[:LANDED_SHA_LEN] != sha12:
        return (
            None,
            (
                f"round r{want_n} names {base[:LANDED_SHA_LEN] or 'no head sha'}, "
                f"not {sha12}"
            ),
            True,
        )
    return rec, "", False


def _resurface_approval_ask(
    store: Store, approval_id: int, why: str, *, now: datetime | None
) -> str:
    """Re-tag the armed-mint approval ask ``ask-user`` and say why, once.

    Minted under ``release.auto_deploy`` the ask carries no ``ask-user``
    tag (gr595272); a definitive auto-answer refusal puts it back on the
    human queue with one comment naming the same state the auto-answer
    itself writes — the cut's sha, r<N> and range, the CI verdict and the
    ``release.round`` record — so the human never guesses N. An ask that
    already carries the tag (minted while disarmed) is left alone and
    returns ``""``; a re-tag after an operator stripped it posts no
    second comment (the ``needs a human:`` line is the mark)."""
    core = on_core(store)
    if core:
        with store.pool.connection() as conn:
            approval_row = todocore_read.live(
                todocore_read.reader(conn), [approval_id], types=["todo"]
            ).get(approval_id)
        if approval_row is not None and "ask-user" in approval_row.tags:
            return ""
        with store.pool.connection() as conn, conn.transaction():
            todocore_read.reader(conn).tag(approval_id, add=["ask-user"])
    else:
        if store.has_tag(approval_id, "OPEN", "ask-user"):
            return ""
        store.add_tag(approval_id, Tag.open("ask-user"), set_by="system")
    rel = release_of(store, approval_id) or {}
    rn = str(rel.get("rN") or "r?")
    sha12 = str(rel.get("sha") or "")[:LANDED_SHA_LEN] or "unrecorded"
    rng = str(rel.get("range") or "")[:80] or "unrecorded"
    verdict = (
        _newest_sha_verdict(store, sha12) if len(sha12) == LANDED_SHA_LEN else None
    )
    vtext = (
        f"{verdict.get('verdict')} run {verdict.get('run_id') or 'unrecorded'} "
        f"at {verdict.get('at') or 'unknown time'}"
        if verdict is not None
        else "none recorded"
    )
    row = read_round(store)
    rtext = (
        f"r{row.get('n', '?')} {row.get('state') or 'no state'}"
        if isinstance(row, dict)
        else "none on record"
    )
    text = (
        f"needs a human: {_AUTO_DEPLOY_KEY} cannot answer this ask — {why}. "
        f"release {rn} sha {sha12} ({rng}); CI verdict {vtext}; "
        f"{ROUND_KEY} {rtext}; surfaced {_stamp(now or datetime.now(UTC))}. "
        f"Answer 'deploy {rn}' or 'hold'."
    )
    if core:
        with store.pool.connection() as conn:
            marked = any(
                str(piece.text or "").startswith("needs a human:")
                for piece in todocore_comments.pieces(
                    todocore_read.reader(conn), approval_id, _COMMENT_KIND
                )
            )
        if not marked:
            with store.pool.connection() as conn, conn.transaction():
                todocore_write.append_comment(
                    todocore_read.reader(conn), approval_id, text
                )
        return f"re-tagged td{approval_id} ask-user: {why}"
    existing = list(store.chunks.list_chunks_for_ref(approval_id))
    marked = any(
        c.chunk_kind == _COMMENT_KIND and str(c.text or "").startswith("needs a human:")
        for c in existing
    )
    if not marked:
        ord_ = max((int(c.ord) for c in existing), default=0) + 1
        store.chunks.insert_chunks(
            approval_id,
            [
                ChunkInsert(
                    ord=ord_,
                    text=text,
                    # worker-stamped — the G2 trust boundary (td575705).
                    meta={"chunk_kind": _COMMENT_KIND, **worker_comment_meta()},
                )
            ],
        )
    return f"re-tagged td{approval_id} ask-user: {why}"


def _auto_answer_approval(
    store: Store, approval_id: int, *, now: datetime | None
) -> tuple[bool, str]:
    from precis import settings

    core = on_core(store)
    if core:
        with store.pool.connection() as conn:
            row = todocore_read.live(
                todocore_read.reader(conn), [approval_id], types=["todo"]
            ).get(approval_id)
        ask = todocore_read.value(row, "ask") if row is not None else None
    else:
        ref = store.get_ref(kind="todo", id=approval_id)
        ask = (ref.meta or {}).get("ask") if ref is not None else None
    rel = release_of(store, approval_id)
    rn = str(rel["rN"]) if rel is not None else ""
    if (
        not isinstance(ask, dict)
        or ask.get("kind") != "approval"
        or rel is None
        or ask.get("options") != approval_options(rn)
        or not _blocks_release_deploy(store, ask.get("blocks"))
    ):
        return False, ""
    # The armed check is read fresh: the setting is the switch, a stale
    # cache must not answer a deploy after the owner turned it off.
    settings.invalidate(_AUTO_DEPLOY_KEY)
    if settings.get_bool(_AUTO_DEPLOY_KEY, store=store) is not True:
        # A pass minted while armed left the ask off the human queue
        # (gr595272); disarmed, the auto path can never answer it — hand
        # it back (a no-op for an ask minted with the tag).
        return False, _resurface_approval_ask(
            store, approval_id, f"{_AUTO_DEPLOY_KEY} is off", now=now
        )
    if _newest_answer(store, approval_id) is not None:
        return False, ""
    nope = f"{_AUTO_DEPLOY_KEY} is on but td{approval_id} is not auto-answered"
    sha = str(rel.get("sha") or "").strip().lower()
    if len(sha) < LANDED_SHA_LEN:
        return False, f"{nope}: the cut's sha is unrecorded ({sha or 'empty'})"
    sha12 = sha[:LANDED_SHA_LEN]
    settings.invalidate(CI_VERDICTS_KEY)
    verdict = _newest_sha_verdict(store, sha12)
    if verdict is None or verdict["verdict"] != "green":
        return False, f"{nope}: no recorded green CI verdict for {sha12}"
    # The round row names the CUT's sha (its ``base``); after a fix round
    # :func:`record_head` moved ``meta.release.sha`` to the release head
    # and kept the cut as ``cut_sha`` (release-train T1).
    base12 = str(rel.get("cut_sha") or sha).strip().lower()[:LANDED_SHA_LEN]
    rec, why, final = _open_round_record(store, rn, base12)
    if rec is None:
        note = f"{nope}: {why}"
        if final:
            resurfaced = _resurface_approval_ask(store, approval_id, why, now=now)
            if resurfaced:
                note = f"{note}; {resurfaced}"
        return False, note
    # The comment is the only write and it comes last, after every check.
    run = str(verdict.get("run_id") or "") or "unrecorded"
    text = (
        f"answer: deploy {rn} (auto-answered under {_AUTO_DEPLOY_KEY}; "
        f"sha {sha12}; range {str(rel.get('range') or '')[:80]}; "
        f"CI green run {run} at {verdict.get('at') or 'unknown time'}; "
        f"round record r{rec.get('n')} {rec.get('state')}; "
        f"answered {_stamp(now or datetime.now(UTC))})"
    )
    if core:
        with store.pool.connection() as conn, conn.transaction():
            todocore_write.append_comment(todocore_read.reader(conn), approval_id, text)
        with store.pool.connection() as conn, conn.transaction():
            todocore_read.reader(conn).tag(approval_id, remove=["ask-user"])
        return True, f"auto-answered td{approval_id}: deploy {rn} at {sha12}"
    existing = list(store.chunks.list_chunks_for_ref(approval_id))
    ord_ = max((int(c.ord) for c in existing), default=0) + 1
    store.chunks.insert_chunks(
        approval_id,
        [
            ChunkInsert(
                ord=ord_,
                text=text,
                meta={
                    "chunk_kind": _COMMENT_KIND,
                    # worker-stamped — the G2 trust boundary (td575705).
                    **worker_comment_meta(),
                },
            )
        ],
    )
    store.remove_tag(approval_id, Tag.open("ask-user"))
    return True, f"auto-answered td{approval_id}: deploy {rn} at {sha12}"


def auto_answer_approval(
    store: Store, approval_id: int, *, now: datetime | None = None
) -> tuple[bool, str]:
    """``(answered, note)`` — the standing approval's answer to the
    release-pass approval ask ``approval_id``, or why it stays open.

    Armed only while ``release.auto_deploy`` resolves ``True`` (DB-only,
    owner-set); a quiet ``(False, "")`` covers the switch being off and
    every non-release approval ask. Answers only a real release approval
    (``meta.ask.kind == 'approval'``, options rewritten to the cut's
    r<N>, ``blocks`` a live ``release_deploy`` todo) that has no answer
    yet — a human ``answer:`` (``hold`` included) is never overwritten —
    and only once the newest recorded CI verdict on the cut's exact sha
    is green *and* ``release.round`` names an open round on that head
    sha. Every other case returns ``(False, "<the refusal>")`` for the
    tick's notes and posts nothing: fail closed. Never raises — a fault
    answers ``(False, "... error: <ClassName>")``."""
    try:
        return _auto_answer_approval(store, approval_id, now=now)
    except ReleaseLayoutError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, (
            f"{_AUTO_DEPLOY_KEY} auto-answer on td{approval_id} "
            f"error: {type(exc).__name__}"
        )


# ── verdict and prod-head writers (store twins of scripts/release) ──


def ci_verdict_rows(
    sha: str,
    rng: str,
    verdict: str,
    run_id: str,
    previous: list[dict[str, Any]],
    now: datetime,
    waived: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """``previous`` plus ``{sha, range, verdict, run_id, at}``, deduped by
    sha keeping the newest, capped (``scripts/release.ci_verdict_rows``).
    ``waived`` (``{gripe, tests, run_id, attempt}``, ``plans/red_waiver``)
    marks a ``green`` row that is a red CI run the release gate deployed
    past. A red never replaces a ``waived`` row of the same run — the
    waiver is a standing decision on ONE run; a red from a different run
    on the head is that run's own verdict and replaces it, as does any
    green."""
    row: dict[str, Any] = {
        "sha": sha[:LANDED_SHA_LEN],
        "range": rng,
        "verdict": verdict,
        "run_id": str(run_id or ""),
        "at": _stamp(now),
    }
    if verdict == "red" and any(
        isinstance(r.get("waived"), dict)
        and str(r["waived"].get("run_id") or "") == row["run_id"] != ""
        for r in previous
        if str(r.get("sha", ""))[:LANDED_SHA_LEN] == row["sha"]
    ):
        # The red-test waiver (precis.plans.red_waiver) is a standing
        # decision on ONE run: a red read from that same run (a poll that
        # could not read the waiver, a retried poll) must not erase the row.
        return list(previous)
    if waived:
        row["waived"] = waived
    same = [r for r in previous if str(r.get("sha", ""))[:LANDED_SHA_LEN] == row["sha"]]
    if (
        verdict == "red"
        and not waived
        and row["run_id"]
        and any(
            isinstance(r.get("waived"), dict)
            and str(r["waived"].get("run_id") or "") == row["run_id"]
            for r in same
        )
    ):
        # A waived row survives a later red from the SAME run (a poll
        # retry, a wait_ci read of the red run): the waiver is the standing
        # decision on that run. A red from a different run on the head is
        # that run's own verdict and replaces it, as does any green.
        return list(previous)
    kept = [r for r in previous if str(r.get("sha", ""))[:LANDED_SHA_LEN] != row["sha"]]
    return [*kept, row][-MAX_CI_VERDICTS:]


def record_ci_verdict(
    store: Store,
    sha: str,
    rng: str,
    verdict: str,
    run_id: str = "",
    *,
    now: datetime | None = None,
    waived: dict[str, Any] | None = None,
) -> str:
    """Append a verdict row to ``release.ci_verdicts``; one status line."""
    from precis import settings

    if not sha:
        return "ci verdict not recorded: no sha"
    if verdict not in ("green", "red"):
        return f"ci verdict not recorded: verdict {verdict!r} is not green|red"
    settings.invalidate(CI_VERDICTS_KEY)  # read-modify-write: skip the cache
    rows = ci_verdict_rows(
        sha,
        rng,
        verdict,
        run_id,
        read_ci_verdicts(store),
        now or datetime.now(UTC),
        waived,
    )
    settings.set_setting(
        CI_VERDICTS_KEY, json.dumps(rows, separators=(",", ":")), store=store
    )
    return f"ci verdict recorded: {sha[:9]} {verdict}"


def newest_red_run_row(store: Store, sha: str) -> dict[str, Any] | None:
    """The newest ``release.ci_verdicts`` row on ``sha`` (the tests-green
    gate's prefix match) that is red and carries a run id, else ``None`` —
    the full row; ``row['sha']`` is the run's head at verdict time, which
    the rerun's superseded guard compares with the live release head
    (gr685062)."""
    best: tuple[str, int] | None = None
    best_row: dict[str, Any] | None = None
    for i, row in enumerate(read_ci_verdicts(store)):
        if row["verdict"] != "red":
            continue
        rid = str(row.get("run_id") or "").strip()
        if not rid or not _prefix_match(sha, row["sha"].lower()):
            continue
        key = (str(row.get("at") or ""), i)
        if best is None or key >= best:
            best, best_row = key, row
    return best_row


def newest_red_run(store: Store, sha: str) -> str | None:
    """The newest red verdict row's run id on ``sha``, else ``None``.
    Shared by ``ci_red_digest`` (the run to digest) and ``ci_rerun`` (the
    run whose failed legs a ``validated:`` non-repro re-fires once,
    gr588028)."""
    row = newest_red_run_row(store, sha)
    return str(row["run_id"]).strip() if row else None


def ci_rerun_fired(store: Store, run_id: str) -> bool:
    """``True`` once a ``ci_rerun`` job carrying ``ci_rerun:<run_id>`` as
    its idem key exists — any status, ever. The once-per-run-id rule
    (gr588028) outlives a job's active window, which ``mint_job_once``'s
    idem dedupe alone only covers."""
    runs = jobapi.on_run()
    if not runs and _is_copied(store):
        raise ReleaseLayoutError(
            "ci_rerun_fired stood down: copied job history requires PRECIS_JOB_RUN=1"
        )
    with store.pool.connection() as conn:
        if runs or todocore_read.on_core("todo"):
            return any(
                row.n
                for row in jobapi.count(
                    conn, jobapi.Where(idem_key=f"ci_rerun:{run_id}")
                )
            )
        row = jobrow_history.ci_rerun_fired(conn, idem_key=f"ci_rerun:{run_id}")
    return row is not None


def prod_head_record(
    head: str,
    landed: list[str],
    previous: dict[str, Any] | None,
    now: datetime,
) -> dict[str, Any]:
    """``{head, deployed_at, landed}`` (``scripts/release.prod_head_record``)."""
    merged: list[str] = []
    seen: set[str] = set()
    old = [str(previous["head"])[:LANDED_SHA_LEN]] if previous else []
    old += [str(s) for s in (previous or {}).get("landed") or []]
    for s in [*landed, *old]:
        key = s[:LANDED_SHA_LEN]
        if key and key not in seen:
            seen.add(key)
            merged.append(key)
    return {"head": head, "deployed_at": _stamp(now), "landed": merged[:MAX_LANDED]}


def record_prod_head(
    store: Store,
    head: str,
    landed: list[str],
    *,
    now: datetime | None = None,
) -> str:
    """Merge ``head`` + ``landed`` into ``release.prod_head``; one status line."""
    from precis import settings

    if not head:
        return "prod head not recorded: no head sha"
    settings.invalidate(PROD_HEAD_KEY)
    rec = prod_head_record(
        head, landed, read_prod_head(store), now or datetime.now(UTC)
    )
    settings.set_setting(
        PROD_HEAD_KEY, json.dumps(rec, separators=(",", ":")), store=store
    )
    return f"prod head recorded: {head[:9]} (+{len(landed)} landed)"


# ── the shared release.round record ───────────────────────────────

#: ``app_settings`` key ``scripts/round`` publishes the active release's
#: record to (same repeated-literal arrangement as ``PROD_HEAD_KEY``).
ROUND_KEY = "release.round"


def round_record(
    rel: dict[str, Any], *, n: int, owner: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """The ``release.round`` row for one ``round.json`` release record.

    ``deploy`` maps the rollout journal's ``sha`` / ``started_epoch`` /
    ``rollout_at`` / ``runtime_confirmed_at`` / ``runtime_evidence``;
    absent keys are omitted, never null, and ``deploy`` itself is
    omitted when the journal carries none of them
    (``scripts/round._round_record`` keeps the same literal). The row is
    a pure function of the record and owner: the settings row's own
    write time is the publish time, so an unchanged record dedupes
    against the last publish.
    """
    row: dict[str, Any] = {
        "n": n,
        "branch": rel["branch"],
        "base": rel["base"],
        "state": rel["state"],
        "owner": owner,
    }
    if rel.get("cut_at"):
        row["cut_at"] = rel["cut_at"]
    if rel.get("state_at"):
        row["state_at"] = rel["state_at"]
    dep = rel.get("deployment") or {}
    deploy = {
        dst: dep[src]
        for src, dst in (
            ("sha", "sha"),
            ("started_epoch", "started_epoch"),
            ("rollout_at", "rollout_at"),
            ("runtime_confirmed_at", "confirmed_at"),
            ("runtime_evidence", "evidence"),
        )
        if dep.get(src)
    }
    if deploy:
        row["deploy"] = deploy
    return row


def record_round(store: Store, row: dict[str, Any]) -> str:
    """Write ``row`` to ``release.round``; one status line."""
    from precis import settings

    settings.invalidate(ROUND_KEY)
    settings.set_setting(ROUND_KEY, json.dumps(row, separators=(",", ":")), store=store)
    return f"round record recorded: r{row.get('n', '?')} {row.get('state', '?')}"


def read_round(store: Store) -> dict[str, Any] | None:
    """The ``release.round`` row, or ``None`` when absent, unparsable or
    not a dict."""
    from precis import settings

    raw = settings.get_str(ROUND_KEY, store=store)
    if not raw:
        return None
    try:
        rec = json.loads(raw)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _rn_number(rn: object) -> int | None:
    """``7`` for ``"r7"``, else ``None``."""
    m = _RN_RE.match(str(rn or ""))
    return int(m.group(0)[1:]) if m else None


def pinned_deploy_sha(store: Store, rn: str) -> str | None:
    """The sha the deployed runtime must serve for ``rn`` (td573432).

    ``release.round`` wins when it names this release — ``scripts/round``
    records ``deploy.sha`` the moment the rollout lands, ahead of the
    ``release.prod_head`` write. The prod head is the fallback for a plan
    whose round record a host without the prod credential never
    published; ``None`` when neither names one.
    """
    row = read_round(store)
    n = _rn_number(rn)
    if row is not None and n is not None and row.get("n") == n:
        dep = row.get("deploy")
        if isinstance(dep, dict) and isinstance(dep.get("sha"), str):
            return dep["sha"]
    rec = read_prod_head(store)
    return str(rec["head"]) if rec is not None else None


#: Round ``state`` values ``record_confirm`` never moves back or over —
#: the release lifecycle's terminal states (``scripts/round`` §states).
_CONFIRM_TERMINAL = frozenset({"confirmed", "superseded", "abandoned", "failed"})


def is_terminal(row: dict[str, Any]) -> bool:
    """Whether a ``release.round`` row (or ``round.json`` record) is out of
    the pipeline — the same literal ``scripts/round._is_terminal`` and
    ``scripts/lib/round_state.py::is_terminal`` carry (gr593418 review):
    ``failed`` is terminal only while its journal shows ``scripts/deploy``
    never launched (no ``started_epoch``, no ``rollout_at``); a failed row
    whose rollout launched is a live partial rollout. The row maps the
    journal under ``deploy``, the record under ``deployment`` — read both.
    """
    state = str(row.get("state") or "")
    if state == "failed":
        dep = row.get("deployment") or row.get("deploy")
        return not (
            isinstance(dep, dict)
            and (dep.get("started_epoch") or dep.get("rollout_at"))
        )
    return state in _CONFIRM_TERMINAL


#: Terminal states that prove nothing rolled out: a cut by another pass
#: under the same number replaces such a row (:func:`update_round`,
#: gr714067). ``confirmed`` is never replaced — that release shipped.
_REUSABLE_TERMINAL = frozenset({"superseded", "abandoned", "failed"})

#: Lifecycle ``state`` order for a job-side :func:`update_round` write:
#: the open states rank 0, ``deploying`` 1, ``deployed`` 2, the terminal
#: states 3 — a job-side write never lowers the rank (gr575362).
_ROUND_STATE_RANK = {
    "cut": 0,
    "gating": 0,
    "fixing": 0,
    "green": 0,
    "deploying": 1,
    "deployed": 2,
    "confirmed": 3,
    "superseded": 3,
    "abandoned": 3,
    "failed": 3,
}


def record_confirm(
    store: Store,
    todo_id: int,
    sha: str,
    evidence: str,
    *,
    now: datetime | None = None,
) -> list[str]:
    """Record the runtime confirmation on ``release.round`` and the plan
    root (td573432); one note per write.

    Two writers can record the confirmation: ``scripts/round`` (it
    publishes ``deploy.confirmed_at`` and ``deploy.evidence`` from its
    journal at the end of the confirm verb, best-effort, only when its
    host has a prod credential) and this store-side call. The script's
    values win: only absent keys are filled, never an existing
    ``confirmed_at`` or ``evidence``. The row is skipped (with a note)
    when its ``n`` differs from the plan's release or its ``deploy.sha``
    differs from ``sha``; no row is ever written from nothing. ``state``
    moves to ``confirmed`` only when it is not already terminal. A row
    whose ``deploy`` carries no ``sha`` — a fallback deploy wrote none —
    takes ``sha`` from ``release.prod_head`` when the head names it, so
    the confirm does not skip forever (gr575362); a prod head on
    another sha keeps the skip. On the
    plan root ``meta.release.confirmed = {sha, at, evidence}`` is
    stamped, every other key kept, only while ``confirmed`` is absent or
    names a different sha — so the call is idempotent and a repeat call
    after the script's own publish returns ``[]``.
    """
    when = _stamp(now or datetime.now(UTC))
    with _edit_release(store, todo_id) as (root, rel):
        notes = _confirm_round(store, rel, sha, evidence, when)
        confirmed = rel.get("confirmed")
        if rel and not (isinstance(confirmed, dict) and confirmed.get("sha") == sha):
            rel["confirmed"] = {"sha": sha, "at": when, "evidence": evidence}
            notes.append(f"td{root}: meta.release.confirmed = {sha[:12]}")
        return notes


def _confirm_round(
    store: Store, rel: dict[str, Any], sha: str, evidence: str, when: str
) -> list[str]:
    from precis import settings

    notes: list[str] = []
    n = _rn_number(rel.get("rN"))
    settings.invalidate(ROUND_KEY)
    row = read_round(store)
    if row is None:
        notes.append("release.round: no row on record; nothing stamped")
    elif n is None or row.get("n") != n:
        notes.append(
            f"release.round: skipped — the row is r{row.get('n', '?')}, "
            f"this plan is {rel.get('rN') or 'r?'}"
        )
    else:
        dep = row.get("deploy")
        if not isinstance(dep, dict):
            dep = {}
        dep_sha = dep.get("sha")
        if dep_sha is None:
            # A fallback deploy (no RELEASE_DEPLOYED line) left the row
            # deployed with no deploy.sha: the prod head is the record of
            # what actually rolled out — when it names the confirmed sha,
            # fill it in and confirm.
            settings.invalidate(PROD_HEAD_KEY)
            head = read_prod_head(store)
            if (
                head is not None
                and str(head.get("head") or "").lower()[:LANDED_SHA_LEN]
                == sha.lower()[:LANDED_SHA_LEN]
            ):
                dep["sha"] = sha
                dep_sha = sha
        if dep_sha != sha:
            notes.append(
                f"release.round: skipped — deploy.sha "
                f"{str(dep_sha)[:12] if dep_sha else 'absent'} is not {sha[:12]}"
            )
        else:
            updates = {
                k: v
                for k, v in (("confirmed_at", when), ("evidence", evidence))
                if not dep.get(k)
            }
            if updates or not is_terminal(row):
                new_row = dict(row)
                new_row["deploy"] = {**dep, **updates}
                if not is_terminal(row):
                    new_row["state"] = "confirmed"
                    new_row["state_at"] = when
                settings.set_setting(
                    ROUND_KEY,
                    json.dumps(new_row, separators=(",", ":")),
                    store=store,
                )
                notes.append(f"release.round: r{n} confirmed at {when}")

    return notes


def round_confirmed(row: dict[str, Any] | None, n: int) -> bool:
    """The shared ``release.round`` row proves prod moved past a clone's
    local ``r<n>`` record: ``state`` is ``confirmed`` — the only state
    that means the release actually rolled out and was runtime-confirmed
    (``superseded`` and ``abandoned`` prove nothing about prod) — at
    ``n`` or a later number (a coordinator may have released r<n+1> by
    hand too). A smaller number or any other state answers ``False``."""
    if not isinstance(row, dict):
        return False
    have = row.get("n")
    return bool(
        type(have) is int
        and type(n) is int
        and have >= n
        and row.get("state") == "confirmed"
    )


def live_deploy_job(store: Store) -> bool:
    """A non-terminal ``release_deploy`` job anywhere in the store — its
    own ``deployed`` write may still land, so a stale local record must
    not be superseded out from under it (td575911).
    ``release_poll._live_deploy_job``'s check without the plan join; the
    newest 50 such jobs are enough."""
    from precis.workers._mint import JOB_TERMINAL_STATUSES

    require_layout(store, "live_deploy_job")
    with store.pool.connection() as conn:
        rows = jobrow_live.deploy_job_candidates(conn)
    for (jid,) in rows:
        status = next(
            (str(t.value) for t in store.tags_for(int(jid)) if t.prefix == "STATUS"),
            "open",
        )
        if status not in JOB_TERMINAL_STATUSES:
            return True
    return False


def update_round(
    store: Store,
    fields: dict[str, Any],
    *,
    create: bool = False,
    now: datetime | None = None,
) -> list[str]:
    """Write the shared ``release.round`` row from a job type (gr575362);
    one note per call, written or skipped.

    ``fields`` carries the row literal — ``n`` (int) required, plus
    ``branch`` / ``base`` / ``owner`` / ``pass`` for a create and
    ``state`` / ``deploy`` for an advance. ``create=True`` is the cut's write: it
    fills ``state_at`` and ``cut_at`` with ``now`` when the fields do not
    carry them, writes ``fields`` whole when no row exists or the row is
    a lower ``n`` (a re-cut r<N+1> moves the row), and leaves a row for
    the same or a higher ``n`` alone — a same-``n`` row is the script's
    own publish, which wins; two exceptions: a same-``n`` ``cut``
    row lacking ``pass``, where the field's ``pass`` is stamped in and
    nothing else changes, so ``release_poll``'s dropped-pass abandon can
    still fire on it, and a same-``n`` row dead without shipping
    (:data:`_REUSABLE_TERMINAL`) under another ``pass``, which the cut
    replaces whole (gr714067). ``create=False`` is the deploy's merge — and the
    dropped-pass abandon's: same ``n`` only, ``state`` must be a forward
    move under :data:`_ROUND_STATE_RANK`, a job-side terminal target
    (``confirmed`` / ``superseded`` / ``abandoned``) takes a rank-0 row
    only so a concurrent ``deploying`` / ``deployed`` write survives,
    ``state_at`` is stamped, and ``deploy`` plus any other non-reserved
    keys merge with the recorded keys winning. An unreadable,
    unparsable or non-dict row is never overwritten. Nothing is written
    on a missing ``n``; a database error answers one note, never a
    raise."""
    when = _stamp(now or datetime.now(UTC))
    n = fields.get("n")
    if not isinstance(n, int) or isinstance(n, bool):
        return ["release.round: the update carries no n; nothing written"]
    try:
        raw = _round_raw(store)
    except Exception as exc:
        return [f"release.round: unreadable ({type(exc).__name__}); nothing written"]
    row: dict[str, Any] | None = None
    if raw and raw.strip():
        try:
            rec = json.loads(raw)
        except ValueError:
            return ["release.round: unparsable; nothing written"]
        if not isinstance(rec, dict):
            return ["release.round: not a record; nothing written"]
        row = rec

    def _create() -> str:
        new_row = dict(fields)
        if "state" in fields:
            new_row.setdefault("state_at", when)
            new_row.setdefault("cut_at", when)
        record_round(store, new_row)
        return f"release.round: wrote r{n} {new_row.get('state', '?')}"

    if row is None:
        if not create:
            return ["release.round: no row on record; nothing written"]
        return [_create()]
    have_n = row.get("n")
    if have_n != n:
        if create and type(have_n) is int and have_n < n:
            return [_create()]
        label = f"r{have_n}" if isinstance(have_n, int) else repr(have_n)
        return [f"release.round: skipped — the row is {label}, not r{n}"]
    if create:
        stamped = fields.get("pass")
        if row.get("state") == "cut" and "pass" not in row and stamped:
            record_round(store, {**row, "pass": stamped})
            return [f"release.round: r{n} already on record (cut); stamped {stamped}"]
        if (
            row.get("state") in _REUSABLE_TERMINAL
            and is_terminal(row)
            and stamped
            and row.get("pass") != stamped
        ):
            # gr714067: the number of a release that never shipped was
            # minted again for another pass. No script publish is coming
            # for the dead row's sake — leaving it would keep the row
            # terminal through this release's whole deploy and confirm.
            was = f"{row.get('state')}, {row.get('pass') or 'no pass'}"
            return [f"{_create()} over the dead row ({was})"]
        return [
            f"release.round: r{n} already on record "
            f"({row.get('state', '?')}); the script's publish wins"
        ]
    want = str(fields.get("state") or "")
    have = str(row.get("state") or "")
    want_rank = _ROUND_STATE_RANK.get(want)
    # A `failed` row whose rollout launched is a live partial rollout
    # (is_terminal), not rank 3 — a resumed leg's `deployed` write must land.
    have_rank = (
        _ROUND_STATE_RANK["deploying"]
        if have == "failed" and not is_terminal(row)
        else _ROUND_STATE_RANK.get(have)
    )
    if want_rank is None or have_rank is None or want_rank <= have_rank:
        return [
            f"release.round: r{n} is {have or '?'}; {want or '?'} is not a move forward"
        ]
    if want in _CONFIRM_TERMINAL and have_rank != 0:
        # The dropped-pass abandon goes through here too: a row that
        # reads as rolled out must survive it — a concurrent deployed
        # write always wins.
        return [
            f"release.round: r{n} is {have}; a job-side terminal write "
            f"takes a rank-0 row only"
        ]
    new_row = dict(row)
    new_row["state"] = want
    new_row["state_at"] = when
    for key, value in fields.items():
        if key not in {"n", "state", "state_at", "deploy"}:
            new_row.setdefault(key, value)
    dep = row.get("deploy")
    merged = dict(dep) if isinstance(dep, dict) else {}
    add = fields.get("deploy")
    if isinstance(add, dict):
        for k, v in add.items():
            merged.setdefault(k, v)
    if merged:
        new_row["deploy"] = merged
    record_round(store, new_row)
    return [f"release.round: r{n} {have} -> {want}"]


__all__ = [
    "APPROVE_OPTION",
    "HOLD_OPTION",
    "PENDING_RANGE",
    "ROUND_KEY",
    "approval",
    "approval_body",
    "approval_options",
    "approval_title",
    "auto_answer_approval",
    "auto_deploy_armed",
    "ci_rerun_fired",
    "ci_verdict_rows",
    "is_terminal",
    "live_deploy_job",
    "may_release",
    "newest_red_run",
    "parse_cut",
    "parse_deployed",
    "pin_refusal",
    "pinned_deploy_sha",
    "pinned_host",
    "plan_root",
    "prod_head_record",
    "read_round",
    "record_ci_verdict",
    "record_confirm",
    "record_cut",
    "record_prod_head",
    "record_round",
    "release_of",
    "repo_from_remote",
    "round_confirmed",
    "round_record",
    "update_round",
    "valid_repo",
]
