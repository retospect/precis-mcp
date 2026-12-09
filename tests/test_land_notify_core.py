"""Land notes on a copied database, through the real CLI (gr8888574).

scripts/prod-precis named only ``memory`` in PRECIS_CORE_KINDS, so every
land note since the copy refused: the gripe put, the todo put/tag and the
``gripes --fix-open`` read all hit the frozen old layout, and the summary
line showed only the trailing ``next:`` hint. Here the kinds are what the
wrapper hands its child with PRECIS_CORE_KINDS unset, the database is
copied (ledger complete, old tables renamed away, old Store doors
poisoned), and land_notify's runner is the ``precis`` CLI run in-process:
the notes post on core, a second run writes nothing (the coordinator's
idempotency rule), and with ``memory`` alone the failure line carries the
cause.
"""

from __future__ import annotations

import importlib
import io
from collections.abc import Callable, Iterator
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.store import Store
from precis.testing.content import (
    ACTOR,
    RecordingConnection,
    assert_no_old_tables,
    copied_ledger,
    forbid_old_doors,
    old_tables_renamed,
    prepare_boot,
    register_kind_types,
)
from precis.todocore import comments, status
from tests._script import load_script
from tests.test_prod_precis_wrapper import WRAPPER_DEFAULT_KINDS, wrapper_core_kinds

REPO = Path(__file__).resolve().parents[1]
SHA = "0123456789abcdef0123456789abcdef01234567"

pytestmark = pytest.mark.db

Run = Callable[[list[str], float], Any]


@pytest.fixture(scope="module")
def ln() -> ModuleType:
    return load_script("land_notify", REPO / "scripts" / "lib" / "land_notify.py")


def _cli_runner(store: Store) -> Run:
    """land_notify's Runner, answered by the ``precis`` CLI in-process:
    argv past the base word is parsed and dispatched as ``main`` does."""
    import subprocess

    cli_main = importlib.import_module("precis.cli.main")
    from precis.cli.registry import commands

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        argv = cmd[1:]
        out, err = io.StringIO(), io.StringIO()
        rc = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                args = cli_main._build_parser(cli_main._command_path(argv)).parse_args(
                    argv
                )
                cli_main._call(cli_main._select(commands(), args.cmd), args)
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
        return subprocess.CompletedProcess(cmd, rc, out.getvalue(), err.getvalue())

    return run


def _copied(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    kinds: str,
) -> Iterator[tuple[Content, RecordingConnection]]:
    """A copied database serving ``kinds``, with the tools runtime and the
    ``gripes`` command's store pointed at the fixture transaction."""
    from precis import jobapi
    from precis.cli import gripe as cli_gripe
    from precis.config import PrecisConfig
    from precis.content import registry
    from precis.runtime import PrecisRuntime
    from precis.store.revision_context import revision_context
    from precis.testing.content import boot_hub
    from precis.testing.jobrun import seed_actor
    from precis.todocore import read
    from precis.tools import core as tools_core

    seed_actor(content_db, jobapi.WORKER_ACTOR)
    for kind in ("memory", "gripe", "todo"):
        register_kind_types(content_db, registry.handler_class(kind))
    # The lent connection keeps the test's one transaction: the CLI's own
    # commits (the tool-call ledger) must not make the renames permanent.
    recording = RecordingConnection(content_db)
    prepare_boot(monkeypatch, store, recording, enabled=kinds)
    copied_ledger(content_db)
    forbid_old_doors(store, monkeypatch)
    old_tables_renamed(content_db)
    hub = boot_hub(store)
    assert hub.copied_database
    monkeypatch.setattr(
        tools_core, "_runtime", PrecisRuntime(config=PrecisConfig(), hub=hub)
    )
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(cli_gripe, "resolve_dsn", lambda *a, **k: "fixture")
    monkeypatch.setattr(cli_gripe, "bind_process_store", lambda s: None)
    monkeypatch.setattr(Store, "connect", staticmethod(lambda *a, **k: store))
    monkeypatch.setattr(store, "close", lambda: None)
    with revision_context(actor=ACTOR):
        yield Content(content_db, actor=ACTOR), recording


@pytest.fixture
def unset_kinds(tmp_path: Path) -> str:
    """What prod-precis exports when its caller leaves the switch unset."""
    kinds = wrapper_core_kinds(tmp_path, None)
    assert kinds == WRAPPER_DEFAULT_KINDS
    return kinds


@pytest.fixture
def served(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    unset_kinds: str,
) -> Iterator[tuple[Content, RecordingConnection]]:
    yield from _copied(store, content_db, monkeypatch, unset_kinds)


def _texts(content: Content, rid: int, kind: str) -> list[str]:
    return [str(r.text) for r in comments.pieces(content, rid, kind)]


def test_land_notes_post_on_a_copied_database_and_once_only(
    ln: ModuleType,
    store: Store,
    served: tuple[Content, RecordingConnection],
    tmp_path: Path,
) -> None:
    content, recording = served
    gid = content.put("gripe", title="probe", text="probe", tags=["STATUS:open"]).id
    tid = content.put("todo", text="probe todo").id
    run = _cli_runner(store)
    subject = f"fix(x): y (gr{gid}, td{tid})"

    # The two reads land_notify makes first succeed on the copied layout.
    fix_open = run(["cli", "gripes", "--fix-open", "--ids", str(gid)], 5.0)
    assert fix_open.returncode == 0, fix_open.stderr
    assert fix_open.stdout == ""

    line = ln.notify(
        SHA, subject, base=["cli"], run=run, timeout=5.0, pending_dir=tmp_path
    )
    assert line == f"land-notify {SHA[:9]}: gr{gid} auto_verify · td{tid} done"
    assert list(tmp_path.glob("*.json")) == []
    (resolved,) = _texts(content, gid, "gripe_comment")
    assert resolved.startswith(f"resolved: {SHA[:9]} (main, release pending)")
    assert status.status(content.get(gid)[0]) == "auto_verify"
    (landed,) = _texts(content, tid, "todo_comment")
    assert landed.startswith(f"landed: {SHA[:9]}")
    assert status.status(content.get(tid)[0]) == "done"

    # A second run for the same sha changes nothing and says so.
    again = ln.notify(
        SHA, subject, base=["cli"], run=run, timeout=5.0, pending_dir=tmp_path
    )
    assert again.startswith(f"land-notify {SHA[:9]}: already noted, unchanged: ")
    assert f"gr{gid} (" in again and f"td{tid} (" in again
    assert _texts(content, gid, "gripe_comment") == [resolved]
    assert _texts(content, tid, "todo_comment") == [landed]
    assert list(tmp_path.glob("*.json")) == []
    assert_no_old_tables(recording.statements)


def test_a_half_done_todo_note_is_completed_through_the_cli(
    ln: ModuleType,
    store: Store,
    served: tuple[Content, RecordingConnection],
) -> None:
    """Review round 1: a run that died between the todo's comment and its
    STATUS:done tag. The CLI read reports the record's STATUS, so the rerun
    runs the tag only: one comment, status done."""
    content, recording = served
    tid = content.put("todo", text="probe todo").id
    note = f"landed: {SHA[:9]} — fix(x): y (td{tid})"
    content.put("todo_comment", under=tid, text=note)
    line = ln.notify(
        SHA, f"fix(x): y (td{tid})", base=["cli"], run=_cli_runner(store), timeout=5.0
    )
    assert line == f"land-notify {SHA[:9]}: td{tid} done (resumed)"
    assert _texts(content, tid, "todo_comment") == [note]
    assert status.status(content.get(tid)[0]) == "done"
    assert_no_old_tables(recording.statements)


def test_memory_alone_refuses_and_the_line_names_the_cause(
    ln: ModuleType,
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The pre-fix default: nothing posts, the note stays journaled, and
    the summary carries the refusal's cause rather than a ``next:`` hint."""
    for content, _recording in _copied(store, content_db, monkeypatch, "memory"):
        gid = content.put("gripe", title="probe", text="probe", tags=["STATUS:open"]).id
        line = ln.notify(
            SHA,
            f"fix(x): y (gr{gid})",
            base=["cli"],
            run=_cli_runner(store),
            timeout=5.0,
            pending_dir=tmp_path,
        )
        assert (
            f"failed: gr{gid} (not posted: already-noted read failed: exit 2: " in line
        )
        assert "does not include gripe" in line
        assert "next:" not in line
        assert _texts(content, gid, "gripe_comment") == []
        assert [p.name for p in tmp_path.glob("*.json")] == [f"{SHA[:9]}-gr{gid}.json"]
