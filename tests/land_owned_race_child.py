"""The second (and third) PROCESS of the land_owned race tests (7a-3p round 6).

Run as ``python tests/land_owned_race_child.py '<json>'``; prints one JSON
line with the answer. Not a test module (no ``test_`` prefix): the races in
``tests/test_land_owned.py`` start two of these at once.

``hold`` (optional) names a journal line type: the child's FIRST
``os.write`` carrying ``"type": "<hold>"`` waits (bounded) until the other
child reached the same point, so on a head where the journal transition is
a read followed by an unlocked append both children pass their check before
either writes. Under the journal's exclusive lock the second child is still
waiting for the lock when the first one's bound runs out — it then reads
the first one's line.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

HOLD_SECONDS = 3.0


def _barrier(spec: dict[str, Any]) -> None:
    here = Path(spec["sync"])
    (here / spec["me"]).touch()
    deadline = time.monotonic() + spec.get("wait", HOLD_SECONDS)
    while time.monotonic() < deadline:
        if (here / spec["other"]).exists():
            return
        time.sleep(0.005)


def _hold(spec: dict[str, Any]) -> None:
    hold = spec.get("hold")
    if not hold:
        return
    real = os.write
    mark = f'"type": "{hold}"'.encode()
    fired = [False]

    def write(fd: int, data: Any) -> int:
        if not fired[0] and mark in bytes(data):
            fired[0] = True
            _barrier(spec)
        return real(fd, data)

    setattr(os, "write", write)  # patch the module attribute for this child


class _Docker:
    """A docker port answering from a fixed object table (no daemon)."""

    def __init__(
        self,
        endpoint: str,
        objects: dict[str, dict[str, dict[str, str]]],
        ls_delay: float = 0.0,
    ):
        self.endpoint = endpoint
        self.objects = objects
        self.ls_delay = ls_delay

    def ls(self, kind: str, filters: Sequence[str]) -> list[str] | None:
        out = self._ls(kind, filters)
        if self.ls_delay:
            # the answer is in hand; the caller is slow to act on it
            time.sleep(self.ls_delay)
            self.ls_delay = 0.0
        return out

    def _ls(self, kind: str, filters: Sequence[str]) -> list[str]:
        out = []
        for ident, labels in self.objects.get(kind, {}).items():
            ok = True
            for f in filters:
                key, _, val = f.partition("=")
                if key in ("id", "name"):
                    ok &= ident == val
                elif key == "label":
                    lk, _, lv = val.partition("=")
                    ok &= labels.get(lk) == lv
            if ok:
                out.append(ident)
        return out

    def rm(self, kind: str, ident: str) -> bool:
        return self.objects.get(kind, {}).pop(ident, None) is not None


class _Git:
    """A git port with no refs at all (a ref already gone)."""

    def run(self, git_dir: str, args: Sequence[str], timeout: float) -> Any:
        from precis.workers import land_owned as lo

        if args[0] == "for-each-ref":
            return lo.GitResult(0, "")
        return lo.GitResult(1)


class _DbCtx:
    """A job context over the REAL test database (job.run layout): the
    compare-and-set port, the committed re-read, and — for an old head —
    the unconditional ``set_meta``."""

    def __init__(self, address: str, run: int, todo: int) -> None:
        self.address = address
        self.ref_id = run
        self.meta: dict[str, Any] = {"params": {"todo_id": todo}}

    def _conn(self) -> Any:
        import psycopg

        return psycopg.connect(self.address, connect_timeout=5)

    def cas_meta(self, key: str, expected: Any, new: Any) -> bool:
        from precis import jobrun

        with self._conn() as conn:
            got = jobrun.data_cas(conn, self.ref_id, key, expected, new)
            conn.commit()
            return got

    def meta_now(self) -> dict[str, Any] | None:
        from precis import jobrun

        with self._conn() as conn:
            run = jobrun.get(conn, self.ref_id)
        if run is None:
            return None
        return {**self.meta, **(run.data or {})}

    def set_meta(self, **fields: Any) -> None:
        from precis import jobrun

        with self._conn() as conn:
            jobrun.data_put(conn, self.ref_id, fields)
            conn.commit()


def _open(path: str) -> Any:
    """The test's ops root, opened as the configured ops root (the
    ``ops_root`` keyword exists from the rule-C closing round on)."""
    import inspect

    from precis.workers import land_owned as lo

    params = inspect.signature(lo.VerifiedDir.open_root).parameters
    kw = {"ops_root": True} if "ops_root" in params else {}
    got = lo.VerifiedDir.open_root(path, **kw)
    assert got.value is not None, got.why
    return got.value


class _MemCtx:
    """A job context whose committed record lives in this process (enough
    for an adopter: the submit intent, then one compare-and-set)."""

    def __init__(self, job: int, todo: int, meta: dict[str, Any]) -> None:
        self.ref_id = job
        self.meta: dict[str, Any] = {"params": {"todo_id": todo}, **meta}
        self.db = dict(self.meta)

    def cas_meta(self, key: str, expected: Any, new: Any) -> bool:
        if self.db.get(key) != expected:
            return False
        self.db[key] = new
        return True

    def meta_now(self) -> dict[str, Any]:
        return dict(self.db)

    def set_meta(self, **fields: Any) -> None:
        self.db.update(fields)


def _owned(kind: str, obj: dict[str, Any]) -> Any:
    from precis.workers import land_owned as lo

    return {
        "path": lo.OwnedPath,
        "ref": lo.OwnedRef,
        "docker": lo.OwnedDocker,
        "worktree": lo.OwnedWorktree,
    }[kind](**obj)


def main(spec: dict[str, Any]) -> Any:
    from precis.workers import land_owned as lo

    if spec.get("start"):
        _barrier(
            {**spec, "me": spec["me"] + ".start", "other": spec["other"] + ".start"}
        )
    _hold(spec)
    op = spec["op"]
    if op == "swap":
        # another process replaces an ancestor of the hub once the fetch
        # has started (a trigger file), then says so
        deadline = time.monotonic() + spec["wait"]
        while not Path(spec["trigger"]).exists():
            if time.monotonic() > deadline:
                return "idle"
            time.sleep(0.005)
        os.rename(spec["anc"], spec["anc"] + ".real")
        os.symlink(spec["decoy"], spec["anc"])
        Path(spec["done"]).touch()
        return "swapped"
    if op in ("new_attempt_dir", "job_run"):
        ctx = _DbCtx(spec["db"], spec["run"], spec["todo"])
        if op == "job_run":
            run = lo.job_run(ctx, spec["todo"], spec["run"], spec["kind"], start=True)
            return run.value
        made = lo.new_attempt_dir(ctx, spec["todo"], spec["run"], root=spec["root"])
        if made.value is None:
            return None
        made.value[1].close()
        return made.value[0].nonce
    vd = _open(spec["dir"])
    if spec.get("sub"):
        # a directory BELOW the root, opened from the root handle (only
        # open_root makes a root handle)
        sub = vd.open_dir(spec["sub"])
        assert sub.value is not None, sub.why
        vd = sub.value
    if "lock_seconds" in spec:
        lo.LOCK_SECONDS = spec["lock_seconds"]
    if spec.get("delay"):
        time.sleep(spec["delay"])
    attempt = lo.Attempt(spec["todo"], spec["job"], spec["nonce"])
    journal = lo.Journal(vd, attempt)
    if op == "remove_path":
        return lo.remove_path(journal, vd, _owned("path", spec["obj"])).value
    if op == "delete_git_ref":
        return lo.delete_git_ref(journal, _Git(), _owned("ref", spec["obj"])).value
    if op == "remove_docker":
        docker = _Docker(spec["endpoint"], spec.get("objects", {}))
        return lo.remove_docker(journal, docker, _owned("docker", spec["obj"])).value
    if op == "claim_compose":
        docker = _Docker(spec["endpoint"], spec.get("objects", {}))
        return lo.claim_compose(journal, docker, spec["project"]).state.value
    if op == "claim_docker":
        docker = _Docker(
            spec["endpoint"], spec.get("objects", {}), spec.get("ls_delay", 0.0)
        )
        claimed = lo.claim_docker(journal, docker, spec["kind"], spec["ident"])
        return claimed is not None
    if op == "begin":
        return journal._begin()
    if op == "write_record":
        return lo.write_record(vd, spec["name"], spec["data"])
    if op == "adopt":
        from precis.workers import admission

        mem = _MemCtx(
            spec["job"],
            spec["todo"],
            {
                "submit_attempt": spec["nonce"],
                "submit_host": admission.local_host(),
                "submit_started_at": "2026-12-11T16:00:00Z",
            },
        )
        adopted = lo.adopt_attempt(
            mem, spec["todo"], spec["job"], root=spec["dir"], journal_dir=vd
        )
        return adopted.state.value
    if op == "make_dir":
        made_dir = lo.make_dir(journal, vd, spec["name"])
        return None if made_dir is None else made_dir.ino
    if op == "run_dir":
        # the attempt's run dir: made, or (EEXIST) taken by the adopt rule
        run_dir = lo._run_dir(journal, vd, attempt)
        if run_dir.value is None:
            return None
        run_dir.value[1].close()
        return run_dir.value[1].ino
    if op == "remove_worktree":
        admin = _open(spec["admin"])
        return lo.remove_worktree(
            journal, vd, admin, _owned("worktree", spec["obj"])
        ).value
    if op == "ensure_dir":
        kept = lo.ensure_dir(vd, spec["name"])
        if kept.value is not None:
            kept.value.close()
        return kept.state.value
    raise ValueError(op)


if __name__ == "__main__":
    print(json.dumps(main(json.loads(sys.argv[1]))))
