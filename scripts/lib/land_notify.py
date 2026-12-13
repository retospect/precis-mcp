#!/usr/bin/env -S uv run --no-project --python >=3.12 python
"""scripts/lib/land_notify.py — after a land, move the refs the subject names.

    python3 scripts/lib/land_notify.py --sha SHA --subject 'feat(x): y (gr1, td2)'
    python3 scripts/lib/land_notify.py --replay [--pending-dir DIR]

scripts/ship calls this once its CAS push to main succeeded (gr541800,
td541978). It reads the parenthesised handle list ending the squash
subject — ``(gr123)``, ``(gr1, td2)``, ``(td9 gr8)``, ``(gr1, refs
gr2)``, ``(gr1, part gr2)`` — and, per handle:

- gripe ``grN``: comment ``resolved: <sha9> (main, release pending) —
  landed: <subject>`` with ``STATUS:auto_verify`` in the same put
  (comment first, so the handler's ``resolved:`` guard sees it). The
  gripe now waits for scripts/gripe-validate to flip it done once the
  sha is on origin/prod. ``--verify-kind user`` (or
  ``PRECIS_VERIFY_KIND=user``) writes ``STATUS:user_verify`` instead —
  the lander picks which of the two verify states the check needs
  (gr543584): code can check ``auto_verify``, a human checks
  ``user_verify``.
- gripe ``refs grN`` / ``part grN`` (gr547015): the partial form — the commit touches
  the gripe without finishing it. Comment ``landed (partial): <sha9>
  — <subject>``, no STATUS write: no ``resolved:`` comment, so
  gripe-validate never sees a sha to auto-close on.
- an open-build gripe (gr686283): a plain ``grN`` whose factory gripe-fix
  build is still in flight is skipped — the build's own land resolves
  it. Before any write, ``precis gripes --fix-open --ids N,M`` (via
  prod-precis, read-only) names those gripes. Fault-tolerant: a failed
  or timed-out read logs one line to stderr and resolves as before.
- todo ``tdN``: comment ``landed: <sha9> — <subject>``, then
  ``STATUS:done`` (the todo handler releases every ``claimed-by:`` lease
  on a terminal STATUS).

Idempotent (coordinator ruling, 9 Dec 2026): before any write, one
read-only ``precis gripes --comments-naming <sha9> --ids …`` names the
handles whose note for this sha is already on the record (a comment
starting ``resolved: <sha9>`` / ``landed (partial): <sha9>`` / ``landed:
<sha9>``); those are left unchanged and the summary says ``already noted,
unchanged``. A todo's note is two calls (comment, then ``STATUS:done``):
it counts as noted only when the record is also at that status; with the
comment alone a rerun runs just the tag, labelled ``(resumed)``. A second run, a replay or a hand rerun for the same sha
writes nothing twice. The read fails CLOSED: if it fails nothing is
posted, every handle stays journaled and the line carries the cause.
``--dry-run`` runs both reads (open builds, already noted) and prints what
a real run would move, so a replay can be previewed.

The kinds: production is on the new layout, so scripts/prod-precis names
``memory,gripe,todo`` by default (gr8888574: it named memory only, and
every gripe write refused). A failed call's summary shows its
``[error:…]`` cause, not the trailing ``next:`` hint.

Each write is one ``scripts/prod-precis tools put|tag`` call, run from the
first tree that contains origin/prod (scripts/gripe-note's ``write_tree``;
prod-precis refuses writes from a stale tree). Best-effort by contract: it
always exits 0 and prints ONE line naming what moved and what failed; a
missing DSN, a refusal or a crash is reported. A call faulting past
TIMEOUT_S (or on another transient error) is retried ONCE at double the
timeout (gr543833 — a momentarily dead prod used to lose the note
outright). Skips when PRECIS_LAND_NOTIFY=0 or nothing is named.

The notes are journaled, at-least-once: each handle's exact calls are
written to ``PENDING_DIR/<sha9>-<handle>.json`` (lander-owned, outside
every tree: ``~/.local/state/precis/land-notify-pending`` unless
``PRECIS_LAND_NOTIFY_PENDING`` names another)
BEFORE they run and deleted only once the handle posted — a notify that
fails, crashes or is killed mid-run leaves its unsent notes replayable.
``--replay`` posts every file in the dir and deletes it on success;
``scripts/ship --replay-notes`` is the same thing from the ship driver.
A failed call also stamps ``failure`` onto its note — the argv tail,
the exit and the FULL stderr (gr544215: the console's one ``_tail``
line hid the resolve-put refusal's cause).

Test seams: PRECIS_LAND_NOTIFY_CLI replaces the prod-precis command (and
skips the DSN check); PRECIS_LAND_NOTIFY_TIMEOUT overrides TIMEOUT_S.
"""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Collection
from pathlib import Path
from types import ModuleType
from typing import Any

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
DSN_FILE = Path.home() / ".secrets" / "pw" / "PRECIS_DATABASE_URL"
#: One prod call's ceiling (`uv run` start + one handler call).
TIMEOUT_S = 60.0
#: A subject names a handful of refs; past this the tail is reported only.
MAX_HANDLES = 8
#: Journal for unsent notes: one ``<sha9>-<handle>.json`` per handle,
#: drained by ``--replay`` / ``scripts/ship --replay-notes``. Lander state,
#: so OUTSIDE every tree (gr8888659 rule i: a branch could commit a
#: ``scratch/land-notify-pending/*.json`` whose arguments a replay would
#: post to production): ``$PRECIS_LAND_NOTIFY_PENDING``, else the
#: operator's ``~/.local/state/precis/land-notify-pending``.
_PENDING_DEFAULT = Path.home() / ".local" / "state" / "precis" / "land-notify-pending"


def _pending_dir() -> Path:
    """The journal dir: ``$PRECIS_LAND_NOTIFY_PENDING`` only when it is an
    ABSOLUTE path with no git checkout on the way up (round 7a-2 c: never a
    relative or in-tree directory a branch could fill), else the default."""
    given = os.environ.get("PRECIS_LAND_NOTIFY_PENDING", "")
    if not given:
        return _PENDING_DEFAULT
    path = Path(given)
    if not path.is_absolute() or ".." in path.parts:
        return _PENDING_DEFAULT
    if any((d / ".git").exists() for d in (path, *path.parents)):
        return _PENDING_DEFAULT
    return path


PENDING_DIR = _pending_dir()
#: The old in-tree journal: a TRACKED file there refuses a land.
LEGACY_PENDING_REL = "scratch/land-notify-pending"
REPLAY_HINT = "replay: scripts/ship --replay-notes"

_HANDLE = r"(?:gr|td)\d+"
#: ``refs grN`` / ``part grN`` — the partial form (gr547015, gr686283):
#: the commit touches the gripe without finishing it; land-notify
#: comments, no verify tag.
_PARTIAL = r"(?:refs|part)\s+gr\d+"
_SUBJECT_RE = re.compile(
    rf"\(((?:{_HANDLE}|{_PARTIAL})(?:[,\s]+(?:{_HANDLE}|{_PARTIAL}))*)\)\s*$"
)
_ITEM_RE = re.compile(r"((?:refs|part)\s+)?(gr|td)(\d+)")

Runner = Callable[[list[str], float], subprocess.CompletedProcess[str]]


def parse_handles(subject: str) -> list[tuple[str, int]]:
    """``[('gripe', N) | ('todo', N), ...]`` from the subject's trailing
    parenthesised list, distinct, in order. Any other mention is context."""
    m = _SUBJECT_RE.search(subject.strip())
    if m is None:
        return []
    seen: dict[tuple[str, int], None] = {}
    for item in _ITEM_RE.finditer(m.group(1)):
        kind = "gripe" if item.group(2) == "gr" else "todo"
        seen.setdefault((kind, int(item.group(3))), None)
    return list(seen)


def partial_gripes(subject: str) -> set[int]:
    """The ``refs grN`` / ``part grN`` ids in the subject's trailing list — partial
    work: a landed comment, no ``resolved:`` and no STATUS write."""
    m = _SUBJECT_RE.search(subject.strip())
    if m is None:
        return set()
    return {
        int(item.group(3))
        for item in _ITEM_RE.finditer(m.group(1))
        if item.group(1) is not None
    }


def payloads(
    sha: str,
    subject: str,
    *,
    verify_kind: str = "auto",
    open_builds: Collection[int] = (),
) -> list[tuple[str, list[list[str]]]]:
    """Per handle: its label and the ``prod-precis`` argv tails to run, in
    order. ``verify_kind`` is ``auto`` (``STATUS:auto_verify``) or
    ``user`` (``STATUS:user_verify``) — the lander's pick. A plain gripe
    in ``open_builds`` (its fix build is in flight, gr686283) gets no
    payload. Pure — the unit under test."""
    short = sha[:9]
    title = subject.strip()
    status = "auto_verify" if verify_kind == "auto" else "user_verify"
    partials = partial_gripes(subject)
    out: list[tuple[str, list[list[str]]]] = []
    for kind, n in parse_handles(subject)[:MAX_HANDLES]:
        if kind == "gripe":
            if n in open_builds and n not in partials:
                continue
            if n in partials:
                text = f"landed (partial): {short} — {title}"
                calls = [
                    [
                        "tools", "put", "--kind", "gripe", "--id", str(n),
                        "--text", text,
                    ]
                ]  # fmt: skip
                out.append((f"gr{n} partial", calls))
                continue
            text = f"resolved: {short} (main, release pending) — landed: {title}"
            calls = [
                [
                    "tools", "put", "--kind", "gripe", "--id", str(n),
                    "--text", text, "--tags", json.dumps([f"STATUS:{status}"]),
                ]
            ]  # fmt: skip
            out.append((f"gr{n} {status}", calls))
        else:
            text = f"landed: {short} — {title}"
            calls = [
                ["tools", "put", "--kind", "todo", "--id", str(n), "--text", text],
                [
                    "tools", "tag", "--kind", "todo", "--id", str(n),
                    "--add", json.dumps(["STATUS:done"]),
                ],
            ]  # fmt: skip
            out.append((f"td{n} done", calls))
    return out


def _gripe_note() -> ModuleType:
    """scripts/gripe-note as a module — its ``write_tree`` / ``run_capped``."""
    path = SCRIPTS / "gripe-note"
    loader = importlib.machinery.SourceFileLoader("_gripe_note", str(path))
    spec = importlib.util.spec_from_loader("_gripe_note", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), mod.__dict__)
    return mod


def _tail(text: str) -> str:
    """The failed call's CAUSE, on one line (gr8888574).

    A refusal renders ``[error:Kind] cause`` then indented ``next:`` /
    ``options:`` hint lines, and the CLI logs to the same stderr, so the
    last line is a hint or a log line, never the cause: every land note
    since the copy failed showing only ``next: …``. Prefer the newest
    ``[error:`` line, else the newest line that is not a hint."""
    lines = [s.strip() for s in text.strip().splitlines() if s.strip()]
    errors = [s for s in lines if s.startswith("[error:")]
    if errors:
        pick = errors[-1]
    else:
        body = [s for s in lines if not s.startswith(("next:", "options:"))]
        pick = (body or lines or [""])[-1]
    return re.sub(r"[a-z]+://\S+", "<url>", pick)[:240]


def _post(
    run: Runner, cmd: list[str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """One prod call, retried once at double the timeout on a transient
    fault (gr543833). A non-zero rc is a refusal — returned, not retried;
    a second fault propagates."""
    try:
        return run(cmd, timeout)
    except (OSError, subprocess.SubprocessError):
        return run(cmd, timeout * 2)


def _record_failure(path: Path, failure: dict[str, Any] | None) -> None:
    """Stamp the failed call's detail onto its pending note.

    The console line carries one ``_tail`` line; the note keeps the
    call's argv tail, exit and FULL stderr for the postmortem
    (gr544215). Best-effort like the journal itself — a scratch-dir
    fault loses the detail, not the note.
    """
    if failure is None:
        return
    try:
        note = json.loads(path.read_text(encoding="utf-8"))
        note["failure"] = failure
        path.write_text(json.dumps(note, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, TypeError):
        pass


def _journal(
    pending_dir: Path, sha: str, subject: str, label: str, calls: list[list[str]]
) -> Path | None:
    """The at-least-once record: the handle's exact ``prod-precis`` argv
    tails, written BEFORE they run so a kill mid-notify still leaves the
    note replayable (gr543833). A scratch-dir fault costs the journal, not
    the notify."""
    path = pending_dir / f"{sha[:9]}-{label.split()[0]}.json"
    try:
        pending_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"sha": sha, "subject": subject, "label": label, "calls": calls},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    except OSError:
        return None
    return path


def open_build_gripes(
    subject: str, *, base: list[str], run: Runner, timeout: float
) -> set[int]:
    """The plain gripes the subject names whose factory fix build is still
    in flight (gr686283): ``precis gripes --fix-open --ids`` through
    prod-precis, one JSON line ``{"id": N, ...}`` per such gripe. Fails
    open: a failed, timed-out or unparseable read logs one line to stderr
    and returns ``set()`` — the gripes resolve as before."""
    partials = partial_gripes(subject)
    ids = sorted(
        n
        for kind, n in parse_handles(subject)[:MAX_HANDLES]
        if kind == "gripe" and n not in partials
    )
    if not ids:
        return set()
    cmd = [*base, "gripes", "--fix-open", "--ids", ",".join(map(str, ids))]
    try:
        cp = run(cmd, timeout)
        if cp.returncode != 0:
            raise RuntimeError(f"exit {cp.returncode}: {_tail(cp.stderr)}")
        found = {
            int(json.loads(line)["id"])
            for line in cp.stdout.splitlines()
            if line.strip().startswith("{")
        }
    except Exception as e:  # fail open — the guard must never block a note
        print(
            f"land-notify: open-build read failed ({type(e).__name__}: "
            f"{str(e)[:240]}) — resolving as before",
            file=sys.stderr,
        )
        return set()
    return found & set(ids)


class NotedReadFailed(RuntimeError):
    """The idempotency read failed: nothing may be posted (fail closed)."""


def note_prefix(sha: str, calls: list[list[str]]) -> str:
    """The head of the note a handle's calls write, through the sha9 —
    ``resolved: <sha9>``, ``landed (partial): <sha9>`` or ``landed:
    <sha9>``. A comment starting with it means the note is already posted.
    Derived from the call's own ``--text`` so a journaled note (replay)
    and a fresh plan match the same way."""
    short = sha[:9]
    text = calls[0][calls[0].index("--text") + 1]
    return text[: text.index(short) + len(short)]


def _target_status(call: list[str]) -> str | None:
    """The STATUS a follow-up ``tools tag --add`` call sets, else None."""
    if "--add" not in call:
        return None
    tags = json.loads(call[call.index("--add") + 1])
    found = [t.removeprefix("STATUS:") for t in tags if t.startswith("STATUS:")]
    return found[0] if found else None


Plan = list[tuple[str, list[list[str]]]]


def already_noted(
    sha: str,
    plan: Plan,
    *,
    base: list[str],
    run: Runner,
    timeout: float,
) -> tuple[dict[str, str], Plan]:
    """Split ``plan`` into the handles whose note for ``sha`` is complete
    on the record — ``{handle: comment handle}``, left unchanged (the
    coordinator's idempotency rule, 9 Dec 2026: a second run for the same
    sha changes nothing and says so) — and what is still to run.

    Complete means EVERY call of the handle took effect. A gripe's note and
    STATUS go in one put, so its comment is enough (its STATUS may have
    moved on since: auto_verify → done must not be undone). A todo is two
    calls, the comment then ``tag STATUS:done``: with the comment there but
    the record not at that status (a run that died between the two), only
    the tag call is left to run, labelled ``(resumed)``.

    One read-only ``precis gripes --comments-naming <sha9> --ids …`` call
    through prod-precis. Fails CLOSED: a failed or unparseable read raises
    :class:`NotedReadFailed` with the cause — posting blind could write a
    note twice, and an unposted note stays journaled for replay."""
    if not plan:
        return {}, []
    ids = {int(label.split()[0][2:]): label.split()[0] for label, _ in plan}
    cmd = [
        *base, "gripes", "--comments-naming", sha[:9],
        "--ids", ",".join(map(str, sorted(ids))),
    ]  # fmt: skip
    try:
        cp = _post(run, cmd, timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise NotedReadFailed(type(e).__name__) from e
    if cp.returncode != 0:
        raise NotedReadFailed(f"exit {cp.returncode}: {_tail(cp.stderr)}")
    heads: dict[int, list[tuple[str, str]]] = {}
    statuses: dict[int, str | None] = {}
    try:
        for line in cp.stdout.splitlines():
            if line.strip().startswith("{"):
                row = json.loads(line)
                rid = int(row["id"])
                heads.setdefault(rid, []).append(
                    (str(row["comment"]), str(row["text"]))
                )
                statuses[rid] = row.get("status")
    except (ValueError, KeyError, TypeError) as e:
        raise NotedReadFailed(f"unparseable read ({type(e).__name__})") from e
    noted: dict[str, str] = {}
    rest: Plan = []
    for label, calls in plan:
        handle = label.split()[0]
        rid = int(handle[2:])
        prefix = note_prefix(sha, calls)
        comment = next(
            (c for c, text in heads.get(rid, []) if text.startswith(prefix)), None
        )
        if comment is None:
            rest.append((label, calls))
            continue
        left = [c for c in calls[1:] if _target_status(c) != statuses.get(rid)]
        if left:
            rest.append((f"{label} (resumed)", left))
        else:
            noted[handle] = comment
    return noted, rest


def notify(
    sha: str,
    subject: str,
    *,
    base: list[str],
    run: Runner,
    timeout: float,
    verify_kind: str = "auto",
    pending_dir: Path | None = None,
) -> str:
    """Run every payload; return the one summary line. ``pending_dir``
    turns on the journal — every handle's file is written up front, deleted
    when it posts and left behind (named in the summary) when it fails."""
    held = open_build_gripes(subject, base=base, run=run, timeout=timeout)
    plan = payloads(sha, subject, verify_kind=verify_kind, open_builds=held)
    over = len(parse_handles(subject)) - len(plan) - len(held)
    blocked = ""
    noted: dict[str, str] = {}
    try:
        noted, plan = already_noted(sha, plan, base=base, run=run, timeout=timeout)
    except NotedReadFailed as e:
        blocked = str(e)
    # Journal EVERY handle before the first call runs — a kill mid-notify
    # then leaves each unposted handle's calls replayable (gr543833).
    pending = (
        {
            label.split()[0]: _journal(pending_dir, sha, subject, label, calls)
            for label, calls in plan
        }
        if pending_dir is not None
        else {}
    )
    ok: list[str] = []
    failed: list[str] = []
    saved: list[str] = []
    for label, calls in plan:
        handle = label.split()[0]
        why = ""
        failure: dict[str, Any] | None = None
        if blocked:
            why = f"{handle} (not posted: already-noted read failed: {blocked})"
            failure = {"error": f"already-noted read failed: {blocked}"}
        for call in [] if blocked else calls:
            try:
                cp = _post(run, [*base, *call], timeout)
            except (OSError, subprocess.SubprocessError) as e:
                why = f"{handle} ({type(e).__name__})"
                failure = {"call": call, "error": type(e).__name__}
                break
            if cp.returncode != 0:
                why = f"{handle} (exit {cp.returncode}: {_tail(cp.stderr)})"
                failure = {
                    "call": call,
                    "exit": cp.returncode,
                    "stderr": cp.stderr,
                }
                break
        p = pending.get(handle)
        if why:
            failed.append(why)
            if p is not None:
                _record_failure(p, failure)
                saved.append(p.name)
        else:
            ok.append(label)
            if p is not None:
                p.unlink(missing_ok=True)
    parts = []
    if ok:
        parts.append(" · ".join(ok))
    if failed:
        parts.append("failed: " + "; ".join(failed))
    if noted:
        parts.append(
            "already noted, unchanged: "
            + " ".join(f"{h} ({c})" for h, c in noted.items())
        )
    if held:
        parts.append(
            "skipped (open fix build): " + " ".join(f"gr{n}" for n in sorted(held))
        )
    if over > 0:
        parts.append(f"+{over} more not posted")
    if saved:
        parts.append(f"unsent: {', '.join(saved)} in {pending_dir} — {REPLAY_HINT}")
    return f"land-notify {sha[:9]}: " + (" · ".join(parts) or "nothing to do")


def replay(
    pending_dir: Path, *, base: list[str], run: Runner, timeout: float
) -> tuple[int, int]:
    """Post every journaled note under ``pending_dir``; a file is deleted
    only once its calls all succeeded, or when its note is already on the
    record (posted elsewhere: nothing is written twice). Returns ``(posted,
    left)``; an already-noted file counts in neither."""
    posted = left = 0
    for path in sorted(pending_dir.glob("*.json")):
        try:
            note = json.loads(path.read_text(encoding="utf-8"))
            calls = [list(c) for c in note["calls"]]
        except (OSError, ValueError, TypeError) as e:
            print(
                f"land-notify replay: {path.name} unreadable ({type(e).__name__}) — kept"
            )
            left += 1
            continue
        label = str(note.get("label") or path.stem)
        why = ""
        failure: dict[str, Any] | None = None
        try:
            noted, rest = already_noted(
                str(note["sha"]), [(label, calls)], base=base, run=run, timeout=timeout
            )
        except (NotedReadFailed, KeyError, ValueError, IndexError) as e:
            why = f"not posted: already-noted read failed: {e}"
            failure = {"error": why}
            calls = []
        else:
            if noted:
                path.unlink()
                print(
                    f"land-notify replay: {label} already noted "
                    f"({noted[label.split()[0]]}), unchanged — deleted {path.name}"
                )
                continue
            # A half-done todo runs only what is left (its tag).
            label, calls = rest[0]
        for call in calls:
            try:
                cp = _post(run, [*base, *call], timeout)
            except (OSError, subprocess.SubprocessError) as e:
                why = type(e).__name__
                failure = {"call": call, "error": why}
                break
            if cp.returncode != 0:
                why = f"exit {cp.returncode}: {_tail(cp.stderr)}"
                failure = {"call": call, "exit": cp.returncode, "stderr": cp.stderr}
                break
        if why:
            _record_failure(path, failure)
            print(f"land-notify replay: {label} failed ({why}) — kept {path.name}")
            left += 1
        else:
            path.unlink()
            posted += 1
            print(f"land-notify replay: {label} posted — deleted {path.name}")
    return posted, left


def _transport() -> tuple[list[str] | None, Runner]:
    """(prod-precis argv prefix, runner) — prefix ``None`` when this host
    cannot write prod (no CLI seam and no DSN)."""
    note = _gripe_note()
    cli = os.environ.get("PRECIS_LAND_NOTIFY_CLI", "").strip()
    if cli:
        return shlex.split(cli), note.run_capped
    if not DSN_FILE.is_file():
        return None, note.run_capped
    return [
        str(note.write_tree(SCRIPTS.parent) / "scripts" / "prod-precis")
    ], note.run_capped


def _preview(
    sha: str,
    subject: str,
    verify_kind: str,
    plan: list[tuple[str, list[list[str]]]],
    *,
    reads: bool,
) -> str:
    """``--dry-run``: what a run would move, writing nothing. With a
    transport it runs the two READ-ONLY prod reads a real run makes first
    (open builds, already-noted), so a replay can be previewed exactly;
    without one it lists the subject's plan."""
    if not reads:
        return f"land-notify: would move {' · '.join(lbl for lbl, _ in plan)}"
    base, run = _transport()
    if base is None:
        raise RuntimeError("no prod transport on this host")
    timeout = float(os.environ.get("PRECIS_LAND_NOTIFY_TIMEOUT") or TIMEOUT_S)
    held = open_build_gripes(subject, base=base, run=run, timeout=timeout)
    plan = payloads(sha, subject, verify_kind=verify_kind, open_builds=held)
    parts: list[str] = []
    try:
        noted, rest = already_noted(sha, plan, base=base, run=run, timeout=timeout)
    except NotedReadFailed as e:
        return (
            f"land-notify {sha[:9]} (dry run): already-noted read failed: {e} — "
            "a real run would post nothing"
        )
    move = [lbl for lbl, _ in rest]
    if move:
        parts.append("would move " + " · ".join(move))
    if noted:
        parts.append(
            "already noted, unchanged: "
            + " ".join(f"{h} ({c})" for h, c in noted.items())
        )
    if held:
        parts.append(
            "skipped (open fix build): " + " ".join(f"gr{n}" for n in sorted(held))
        )
    return f"land-notify {sha[:9]} (dry run): " + (" · ".join(parts) or "nothing to do")


def _replay(args: argparse.Namespace) -> int:
    """Preview the local journal, or drain it and exit 1 while notes remain."""
    if not args.dry_run and os.environ.get("PRECIS_LAND_NOTIFY", "1") == "0":
        print("land-notify replay: PRECIS_LAND_NOTIFY=0 — skipped")
        return 1
    files = sorted(args.pending_dir.glob("*.json"))
    if not files:
        print(f"land-notify replay: nothing pending in {args.pending_dir}")
        return 0
    if args.dry_run:
        for path in files:
            try:
                note = json.loads(path.read_text(encoding="utf-8"))
                label = note.get("label") or path.stem
            except (OSError, ValueError, AttributeError) as e:
                print(
                    f"land-notify replay: {path.name} unreadable ({type(e).__name__})"
                )
                continue
            print(f"land-notify replay: {path.name} would post {label}")
        return 0
    try:
        base, run = _transport()
    except Exception as e:
        print(f"land-notify replay: {type(e).__name__} — {len(files)} left pending")
        return 1
    if base is None:
        print(
            f"land-notify replay: no prod DSN on this host — {len(files)} left pending"
        )
        return 1
    timeout = float(os.environ.get("PRECIS_LAND_NOTIFY_TIMEOUT") or TIMEOUT_S)
    posted, left = replay(args.pending_dir, base=base, run=run, timeout=timeout)
    print(f"land-notify replay: {posted} posted, {left} pending")
    return 0 if left == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="scripts/lib/land_notify.py", description=__doc__)
    ap.add_argument("--sha", help="the landed squash sha")
    ap.add_argument("--subject", help="the squash subject line")
    ap.add_argument("--dry-run", action="store_true", help="print, do not post")
    ap.add_argument(
        "--verify-kind",
        choices=("auto", "user"),
        default="",
        help=(
            "verify state the named gripes take: 'auto' (STATUS:auto_verify, "
            "default) or 'user' (STATUS:user_verify). Env PRECIS_VERIFY_KIND."
        ),
    )
    ap.add_argument(
        "--replay",
        action="store_true",
        help="post every pending note under --pending-dir, deleting each on success",
    )
    ap.add_argument(
        "--pending-dir",
        type=Path,
        default=PENDING_DIR,
        help="journal dir for unsent notes (default %(default)s)",
    )
    args = ap.parse_args(argv)
    if args.replay:
        return _replay(args)
    if not args.sha or not args.subject:
        ap.error("needs --sha and --subject, or --replay")

    verify_kind = args.verify_kind or os.environ.get("PRECIS_VERIFY_KIND", "auto")
    if verify_kind not in ("auto", "user"):
        print(f"land-notify: bad verify kind {verify_kind!r} — using auto")
        verify_kind = "auto"
    plan = payloads(args.sha, args.subject, verify_kind=verify_kind)
    if not plan:
        return 0
    named = " ".join(label.split()[0] for label, _ in plan)
    cli = os.environ.get("PRECIS_LAND_NOTIFY_CLI", "").strip()
    if args.dry_run:
        try:
            print(
                _preview(
                    args.sha,
                    args.subject,
                    verify_kind,
                    plan,
                    reads=bool(cli) or DSN_FILE.is_file(),
                )
            )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
            # The faults a preview's transport and reads raise: a missing
            # or unreadable tree/CLI, a bad timeout, a failed prod call. Named,
            # not blind (the blind-except ratchet pins main at one).
            print(f"land-notify (dry run): {type(e).__name__}: {str(e)[:240]}")
        return 0
    if os.environ.get("PRECIS_LAND_NOTIFY", "1") == "0":
        print(f"land-notify: PRECIS_LAND_NOTIFY=0 — skipped {named}")
        return 0
    if not cli and not DSN_FILE.is_file():
        print(f"land-notify: no prod DSN on this host — skipped {named}")
        return 0
    try:
        base, run = _transport()
        assert base is not None  # cli set or DSN present — checked above
        timeout = float(os.environ.get("PRECIS_LAND_NOTIFY_TIMEOUT") or TIMEOUT_S)
        line = notify(
            args.sha,
            args.subject,
            base=base,
            run=run,
            timeout=timeout,
            verify_kind=verify_kind,
            pending_dir=args.pending_dir,
        )
        print(line)
    except Exception as e:  # best-effort: never fail the ship
        print(f"land-notify: {type(e).__name__} — {named} not moved")
    return 0


if __name__ == "__main__":
    sys.exit(main())
