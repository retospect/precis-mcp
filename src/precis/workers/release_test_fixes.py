"""The release pass owns inherited CI reds until its fixes reach main."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from precis import settings
from precis.plans import release
from precis.todo import TERMINAL_TODO_STATUSES
from precis.todocore import plan as todocore_plan
from precis.todocore import read as todocore_read
from precis.todorows import activity as todorows_activity
from precis.todorows import data as todorows_data
from precis.todorows import locks as todorows_locks

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from precis.store import Store

TESTS_KEY = "release_test_failures"
CARRIED_KEY = "release_tests_carried"
# The CI watcher also reports infra and collection failures. Only actual
# pytest test identities can be matched to the release digest.
TEST_GRIPE_SQL = """
    r.meta->'filed_by'->>'principal' = 'worker:ci_watch'
    AND r.meta->'ci'->>'wf' = 'nightly'
    AND starts_with(r.meta->'ci'->>'sig', 'ci:check.yml:tests/')
    AND strpos(r.meta->'ci'->>'sig', '::') > 0
"""


def note_failures(
    store: Store, todo_id: int, rn: str, ids: Iterable[str], *, complete: bool
) -> None:
    """Persist digest identities before the fixer briefs become runnable."""
    from precis.workers.job_types.ci_watch import _test_signature

    root = release.plan_root(store, todo_id)
    with store.atomic() as conn:
        row = todorows_locks.metadata(conn, ref_id=root)
        if not row or (row[0].get("release") or {}).get("rN") != rn:
            return
        previous = row[0].get(TESTS_KEY) or {}
        if previous.get("rN") != rn:
            previous = {}
        signatures = set(previous.get("signatures", ()))
        signatures.update(_test_signature(node) for node in ids if "::" in node)
        store.stamp_ref_meta(
            root,
            {
                TESTS_KEY: {
                    "rN": rn,
                    "signatures": sorted(signatures),
                    # A later digest cannot recover IDs missed by an earlier one.
                    "complete": complete and bool(previous.get("complete", True)),
                }
            },
            conn=conn,
        )


def carried_receipt(
    store: Store, meta: dict[str, Any], rel: dict[str, Any], head: str
) -> dict[str, Any] | None:
    """Only an actual post-cut head with an unwaived green verdict proves carry."""
    failures = meta.get(TESTS_KEY) or {}
    cut = str(rel.get("cut_sha") or rel.get("sha") or "").lower()
    if (
        not cut
        or head.startswith(cut)
        or failures.get("rN") != rel["rN"]
        or not failures.get("signatures")
    ):
        return None
    # The CI poll may run in another worker process. This write is the
    # handoff to main intake, so it needs the latest persisted verdict.
    settings.invalidate(release.CI_VERDICTS_KEY)
    verdict = release._newest_sha_verdict(store, head[: release.LANDED_SHA_LEN])
    if not verdict or verdict.get("verdict") != "green" or verdict.get("waived"):
        return None
    at = verdict.get("at")
    if not isinstance(at, str):
        return None
    try:
        if datetime.fromisoformat(at).tzinfo is None:
            return None
    except ValueError:
        return None
    return {**failures, "head": head, "green_at": at}


@dataclass(frozen=True)
class Carried:
    rn: str
    head: str
    green_at: datetime

    @property
    def note(self) -> str:
        return f"carried by release/{self.rn} into main at {self.head[:9]}"


@dataclass
class Ownership:
    pending_all: bool
    pending: set[str]
    carried: dict[str, Carried]

    def holds(self, sig: str) -> bool:
        return self.pending_all or sig in self.pending


def ownership(store: Store) -> Ownership:
    """Read active reservations and durable receipts together, across restarts."""
    with store.pool.connection() as conn:
        rows = (
            todocore_plan.release_test_ownership(
                todocore_read.reader(conn), TESTS_KEY, CARRIED_KEY
            )
            if todocore_read.on_core("todo")
            else todorows_data.release_test_ownership(
                conn, tests_key=TESTS_KEY, carried_key=CARRIED_KEY
            )
        )
    state = Ownership(False, set(), {})
    for rel, tests, receipt, status in rows:
        if receipt and receipt["rN"] == rel["rN"]:
            fix = Carried(
                receipt["rN"],
                receipt["head"],
                datetime.fromisoformat(receipt["green_at"]),
            )
            state.carried.update(dict.fromkeys(receipt["signatures"], fix))
        if status in TERMINAL_TODO_STATUSES or (rel.get("merge_back") or {}).get(
            "state"
        ) in {"merged", "noop"}:
            continue
        if tests and tests["rN"] == rel["rN"]:
            state.pending.update(tests["signatures"])
            state.pending_all |= not tests.get("complete", False)
        else:
            # Until the cut is judged green or its red is digested, any
            # nightly test may be one the release has inherited.
            sha = str(rel.get("sha") or "")[: release.LANDED_SHA_LEN].lower()
            verdict = release._newest_sha_verdict(store, sha)
            if (
                not verdict
                or verdict.get("verdict") != "green"
                or verdict.get("waived")
            ):
                state.pending_all = True
    return state


def _gripes(
    store: Store, *, root: int | None = None
) -> list[tuple[int, str, datetime]]:
    """The latest report time prevents an old carry closing a fresh regression."""
    with store.pool.connection() as conn:
        rows = (
            todocore_plan.nightly_test_gripe_report_times(
                todocore_read.reader(conn), root
            )
            if todocore_read.on_core("gripe")
            else todorows_activity.nightly_test_gripe_report_times(
                conn, test_gripe_sql=TEST_GRIPE_SQL, root=root
            )
        )
    return [(int(gid), sig, at) for gid, sig, at in rows]


def _matching_carry(state: Ownership, sig: str, at: datetime) -> Carried | None:
    fix = state.carried.get(sig)
    return fix if fix is not None and at <= fix.green_at else None


def plan_disposition(
    store: Store, root: int, state: Ownership | None = None
) -> tuple[bool, Carried | None]:
    """Whether the single-gripe plan waits, or can close as carried."""
    gripes = _gripes(store, root=root)
    if not gripes:
        return False, None
    _, sig, at = gripes[0]
    if state is None:
        state = ownership(store)
    return state.holds(sig), _matching_carry(state, sig, at)


def _gripe_statuses(store: Store, gripe_ids: list[int]) -> dict[int, str | None]:
    """Current STATUS value per gripe id across core and legacy layouts."""
    if not gripe_ids:
        return {}
    with store.pool.connection() as conn:
        if todocore_read.on_core("gripe"):
            from precis.todocore import status as todocore_status

            rows = todocore_read.live(
                todocore_read.reader(conn), gripe_ids, types=["gripe"]
            )
            return {gid: todocore_status.status(row) for gid, row in rows.items()}
        from precis.todorows import status as todorows_status

        pairs = todorows_status.status_pairs(conn, ref_ids=gripe_ids)
    return {int(ref_id): str(val) for ref_id, val in pairs}


def carried_gripes_to_resolve(
    store: Store,
    state: Ownership,
    *,
    already_settled: Collection[int] = (),
) -> list[tuple[int, Carried]]:
    """Unsettled nightly test gripes whose latest report is covered by a green
    release carry."""
    if not state.carried:
        return []
    from precis.workers.job_types.land_slice import _GRIPE_SETTLED

    excluded = set(already_settled)
    matched: list[tuple[int, Carried]] = []
    for gid, sig, at in _gripes(store):
        if gid in excluded:
            continue
        fix = _matching_carry(state, sig, at)
        if fix is not None:
            matched.append((gid, fix))
    if not matched:
        return []
    statuses = _gripe_statuses(store, [gid for gid, _ in matched])
    return [
        (gid, fix) for gid, fix in matched if statuses.get(gid) not in _GRIPE_SETTLED
    ]


def resolve_carried_gripes(store: Store, state: Ownership) -> None:
    from precis.workers.job_types.land_slice import _resolve_gripe

    for gid, fix in carried_gripes_to_resolve(store, state):
        _resolve_gripe(store, gid, fix.head, fix.note, status="auto_verify")
