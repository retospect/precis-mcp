#!/usr/bin/env -S uv run --no-project --python >=3.12 python
"""scripts/lib/factory_review.py — `scripts/ship --factory-review`.

    scripts/ship --factory-review ["feat(x): subject"] [--vendor anthropic] [--dry-run]

Hands a HAND session's branch to the factory's own pre-land review + land
path instead of squashing it onto main from here (Reto 2026-11-15). A hand
`scripts/ship --quick` lands first; the release engine-review gate then
mints a post-land reviewer whose FIX lands on main, not on the open release
branch, and stalls the release. Through this verb the other-vendor review
comes BEFORE the land and the release gate counts it.

What it does, in order, failing closed (a mint or push failure retires
whatever was minted and exits non-zero):

1. Refuses on main, on uncommitted files outside .claude/, on a branch with
   no commit ahead of origin/main, and on a subject that is not
   conventional (`type(scope): what`).
2. Mints the `hand-land` plan on prod (`create {"path": "todo/put", "mode": "plan"}`):
   a done build todo carrying `meta.hand_land`, `meta.builder_vendor` and a
   `meta.pending_land` pinned to HEAD's sha (no hub ref: the factory imports
   the branch from GitHub), plus a pre-land reviewer blocked by it. The plan root is minted PAUSED so no reviewer launches before the
   branch is on origin.
3. Pushes HEAD to origin's hidden `refs/factory/slice/<build id>` (the
   build's id names the branch, so the push follows the mint).
4. Resumes the plan root. The plan tick then dispatches the reviewer from
   another vendor's lane (its clone imports the hidden ref into the host's
   hub); on `review: LAND` it mints the held `land_slice`, which cuts its own
   clone at the pinned sha and squashes onto main with a
   `(td<build id>)` trailer in the subject — the handle the release gate
   links the land to this review by. `review: FIX` reopens the build and a
   `run_slice` rebuild starts from the pushed branch.

It returns once the plan is live; it never waits for the review, never
lands, and never touches main. Diffs that touch the factory deny set
(scripts/ship, scripts/test, scripts/lib/, .github/, ...) cannot land
through the factory lander: they keep `scripts/ship --remote`.

The prod write is `scripts/prod-precis` from the first tree that contains
origin/prod (scripts/gripe-note's `write_tree`), exactly like land-notify.

Test seams: PRECIS_FACTORY_REVIEW_CLI replaces the prod-precis command
(and skips the DSN check); PRECIS_FACTORY_REVIEW_TIMEOUT overrides the prod
call's ceiling; PRECIS_FACTORY_REVIEW_BASE names the base ref (default
origin/main).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
#: The hidden namespace the factory keeps slice branches in
#: (``precis.plans.templates.SLICE_REF_NS``, repeated: this script runs
#: without the package).
SLICE_REF_NS = "refs/factory/"
#: One prod call's ceiling (`uv run` start + a plan mint).
TIMEOUT_S = 120.0
#: The reviewer's brief carries this much of the branch's commit messages.
SUMMARY_CAP = 4000
#: Same type set as ``land_slice._SUBJECT_LINE_RE`` and ship's subject lint.
_SUBJECT_RE = re.compile(
    r"^(?:feat|fix|docs|test|chore|build|refactor|perf|ci|release|revert)"
    r"(?:\([^)]*\))?!?: \S.*$"
)
_NODES_RE = re.compile(r"^nodes:\s*(.+)$", re.MULTILINE)
_NODE_RE = re.compile(r"(\w+)=td(\d+)")


class Refuse(Exception):
    """A precondition or step failed; the message is the one-line reason."""


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


#: Local git reads only (status, rev-parse, log); network git goes through
#: git_network, which bounds its own calls.
GIT_TIMEOUT_S = 60


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=GIT_TIMEOUT_S,
    )


def _network(*args: str, cwd: Path, timeout: float = 120.0) -> tuple[int, str]:
    """One git network call through scripts/lib/git_network.py's bounded,
    reconciling ``run_git`` — ``(returncode, stderr text)``."""
    net = _load("_factory_review_git_network", HERE / "git_network.py")
    cp = net.run_git(list(args), cwd=cwd, timeout=timeout)
    return cp.returncode, net.redact(cp.stderr or cp.stdout or "")


def preflight(cwd: Path, subject: str | None, base: str) -> dict[str, str]:
    """The branch's facts, or ``Refuse``: ``branch``, ``sha``, ``subject``,
    ``summary`` (what the reviewer's brief opens with)."""
    branch = _git("branch", "--show-current", cwd=cwd).stdout.strip()
    if not branch:
        raise Refuse("detached HEAD: check out the branch to review")
    if branch in ("main", "master"):
        raise Refuse(f"on {branch}: run it from your feature branch")
    dirty = [
        line[3:]
        for line in _git("status", "--porcelain", cwd=cwd).stdout.splitlines()
        if not line[3:].startswith(".claude/")
    ]
    if dirty:
        raise Refuse(
            "uncommitted files outside .claude/ (commit them first): "
            + ", ".join(dirty[:8])
        )
    rc, err = _network("fetch", "--quiet", "origin", "main", cwd=cwd)
    if rc != 0:
        raise Refuse(f"git fetch origin main failed: {err.strip()[-200:]}")
    ahead = _git("rev-list", "--count", f"{base}..HEAD", cwd=cwd).stdout.strip()
    if not ahead.isdigit() or int(ahead) == 0:
        raise Refuse(f"no commit ahead of {base}: nothing to review")
    sha = _git("rev-parse", "HEAD", cwd=cwd).stdout.strip()
    line = " ".join(
        (subject or _git("log", "-1", "--format=%s", cwd=cwd).stdout).split()
    )
    if not _SUBJECT_RE.match(line):
        raise Refuse(
            f"subject {line!r} is not conventional (`type(scope): what`): "
            "pass one as the argument, or amend the newest commit"
        )
    log = _git(
        "log", "--reverse", "--format=%s%n%n%b%n---", f"{base}..HEAD", cwd=cwd
    ).stdout.strip()
    return {
        "branch": branch,
        "sha": sha,
        "subject": line,
        "summary": f"subject: {line}\n\n{log}"[:SUMMARY_CAP],
    }


def _transport() -> tuple[list[str] | None, Any]:
    """``(prod-precis argv prefix, runner)`` — prefix ``None`` when this
    host cannot write prod (no CLI seam and no DSN)."""
    notify = _load("_factory_review_land_notify", HERE / "land_notify.py")
    note = notify._gripe_note()
    cli = os.environ.get("PRECIS_FACTORY_REVIEW_CLI", "").strip()
    if cli:
        return shlex.split(cli), note.run_capped
    if not notify.DSN_FILE.is_file():
        return None, note.run_capped
    return [str(note.write_tree(REPO) / "scripts" / "prod-precis")], note.run_capped


#: The lane-table vendors a hand session can be, plus plan_dispatch's
#: aliases (``_VENDOR_ALIASES``). An unknown name would match no lane and
#: exclude nothing, so a same-vendor lane could review the diff.
HAND_VENDORS = ("anthropic", "openai", "claude", "codex")


def _call(
    base: list[str], run: Any, tail: list[str]
) -> subprocess.CompletedProcess[str]:
    timeout = float(os.environ.get("PRECIS_FACTORY_REVIEW_TIMEOUT") or TIMEOUT_S)
    try:
        return run([*base, *tail], timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(tail, 1, "", type(e).__name__)


def _tail(text: str) -> str:
    last = (text.strip().splitlines() or [""])[-1]
    return re.sub(r"[a-z]+://\S+", "<url>", last)[:200]


def mint(
    base: list[str], run: Any, facts: dict[str, str], vendor: str
) -> dict[str, int]:
    """Mint the ``hand-land`` plan; the ``key -> todo id`` map it reports."""
    args = {
        "template": "hand-land",
        "title": facts["subject"],
        "summary": facts["summary"],
        "vendor": vendor,
        "head": facts["sha"],
    }
    cp = _call(
        base,
        run,
        [
            "tools",
            "put",
            "--kind",
            "todo",
            "--mode",
            "plan",
            "--args",
            json.dumps(args),
        ],
    )
    if cp.returncode != 0:
        raise Refuse(
            f"the plan mint failed (exit {cp.returncode}): {_tail(cp.stderr)}; "
            "a timed-out mint may still have committed — check prod for a stray "
            "'Hand land:' plan and delete it (its build holds overlapping slices)"
        )
    m = _NODES_RE.search(cp.stdout or "")
    ids = {k: int(v) for k, v in _NODE_RE.findall(m.group(1))} if m else {}
    if not {"root", "build", "review"} <= set(ids):
        raise Refuse(
            "the plan mint answered without its node ids "
            f"({_tail(cp.stdout)!r}); check prod for a stray 'Hand land:' plan"
        )
    return ids


def retire(base: list[str], run: Any, root: int, why: str) -> str:
    """Soft-delete the minted plan (the whole subtree goes with its root)."""
    cp = _call(
        base,
        run,
        ["tools", "delete", "--kind", "todo", "--id", str(root), "--reason", why],
    )
    if cp.returncode == 0:
        return f"retired plan td{root}"
    return f"COULD NOT retire plan td{root} ({_tail(cp.stderr)}): delete it by hand"


def run_factory_review(
    argv: list[str] | None = None, *, cwd: Path | None = None
) -> int:
    ap = argparse.ArgumentParser(
        prog="scripts/ship --factory-review",
        description=(__doc__ or "").split("\n\n")[0],
    )
    ap.add_argument("subject", nargs="?", help="the conventional squash subject")
    ap.add_argument(
        "--vendor",
        default="anthropic",
        choices=HAND_VENDORS,
        help="the lane vendor of THIS session; the reviewer is picked from another",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="check and print, write nothing"
    )
    args = ap.parse_args(argv)
    cwd = cwd or Path.cwd()
    base_ref = os.environ.get("PRECIS_FACTORY_REVIEW_BASE", "origin/main")

    def die(msg: str) -> int:
        print(f"factory-review: {msg}", file=sys.stderr)
        return 1

    try:
        facts = preflight(cwd, args.subject, base_ref)
    except Refuse as e:
        return die(f"refused: {e}")
    if args.dry_run:
        print(
            f"factory-review: would mint a hand-land plan for {facts['branch']} "
            f"({facts['sha'][:9]}) as {facts['subject']!r} and push it to "
            f"{SLICE_REF_NS}slice/<build id>"
        )
        return 0
    base, run = _transport()
    if base is None:
        return die("refused: this host has no prod DSN, so it cannot mint the plan")

    try:
        ids = mint(base, run, facts, args.vendor)
    except Refuse as e:
        return die(f"refused: {e}")
    root, build, review = ids["root"], ids["build"], ids["review"]
    ref = f"{SLICE_REF_NS}slice/{build}"

    rc, err = _network("push", "--quiet", "origin", f"{facts['sha']}:{ref}", cwd=cwd)
    if rc != 0:
        note = retire(base, run, root, "factory-review: the branch push failed")
        return die(f"the push of {ref} failed ({err.strip()[-200:]}); {note}")

    cp = _call(
        base,
        run,
        ["tools", "tag", "--kind", "todo", "--id", str(root), "--add",
         json.dumps(["STATUS:open"])],
    )  # fmt: skip
    if cp.returncode != 0:
        note = retire(base, run, root, "factory-review: the resume failed")
        _network("push", "--quiet", "origin", "--delete", ref, cwd=cwd)
        return die(f"resuming plan td{root} failed ({_tail(cp.stderr)}); {note}")

    print(
        f"factory-review: td{build} minted (plan td{root}, pre-land reviewer "
        f"td{review}); {facts['sha'][:9]} is on origin as {ref}"
    )
    print(
        "  next: the reviewer (another vendor's lane) reads the branch; on "
        "`review: LAND` the plan tick mints land_slice, which squashes it onto "
        f"main as '{facts['subject']} (td{build})'. On FIX the build reopens "
        "and a rebuild starts from the pushed branch."
    )
    # The build is minted STATUS:done, so a wait on it returns at once; the
    # review todo is the one that turns terminal on the verdict.
    print(
        f'  wait: get {{"path": "todo/get", "id": {review}, "wait": 1800}} for the '
        f'verdict, then get {{"path": "todo/get", "id": {build}}}: a `landed:` comment '
        "means it is on main."
    )
    print("  Do not ship this branch yourself: the factory lands it.")
    return 0


if __name__ == "__main__":
    sys.exit(run_factory_review())
