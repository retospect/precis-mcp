"""The delete door retires and restores the kind's own comment (U26, S14).

Rule: a piece is written only through the kind that owns it. The write is
judged under the comment's root, as a comment put is; a comment the caller
may not read, or one another kind owns, answers exactly as a missing handle.
On gripe and todo the workflow decides from live comments
(``comments_are_evidence``): only the system writer retires or restores one,
under a lock on the piece and its root; an ordinary caller adds a correction.

Fixture and helpers: ``tests/test_core_gate_pipeline.py``.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from mcp.types import CallToolResult, TextContent
from mcp_dispatch_pg import Content

from precis.content import copied_layout_kinds, gate, registry
from precis.content.handler import ContentHandler
from precis.content.kinds.gripe import GripeHandler
from precis.content.kinds.todo import TodoHandler
from precis.errors import BadInput, Denied, Gone, NotFound
from precis.mcpd.host import get_host
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.testing.db import connection_dsn
from precis.todocore import plan
from precis.utils.db import with_tcp_keepalive
from precis.workers.job_types import land_slice, plan_dispatch, run_slice
from tests.test_core_gate_pipeline import (
    HIDDEN,
    LedgerHandler,
    _call,
    _ledger,
    core,
    read_only,
)

pytestmark = pytest.mark.db

__all__ = ["core", "read_only"]

KINDS = ["gripe", "todo"]


def _thread(core: SimpleNamespace, kind: str) -> tuple[Any, Any, Any]:
    root = core.content.put(kind, title=f"A {kind}", text="body")
    kept = core.content.put(f"{kind}_comment", text="kept remark", under=root.id)
    gone = core.content.put(f"{kind}_comment", text=f"{HIDDEN} remark", under=root.id)
    return root, kept, gone


def _live(core: SimpleNamespace, piece: Any) -> bool:
    return core.content.get(piece.id, follow=False)[0].retired_at is None


def _system(door: ContentHandler) -> ContentHandler:
    """The door as the trusted system writer, as ``put_system`` makes it."""
    writer = type(door)(door._pool, actor="system")
    writer._system = True
    return writer


def _evidence(kind: str) -> str:
    return (
        f"comments on a {kind} are part of its record; add a comment that corrects it"
    )


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("by", ["handle", "id"])
def test_the_system_writer_retires_and_restores_a_comment(
    core: SimpleNamespace, kind: str, by: str
) -> None:
    writer = _system(core.handlers[kind])
    root, kept, gone = _thread(core, kind)
    named = gone.handle if by == "handle" else gone.id
    body = writer.delete(id=named).body
    assert gone.handle in body and root.handle in body and "restore" in body, body
    assert not _live(core, gone) and _live(core, kept) and _live(core, root)
    shown, _ = _call(core, "get", {"kind": kind, "id": root.id, "view": "full"})
    assert HIDDEN not in shown and kept.handle in shown, shown

    assert "Restored" in writer.delete(id=named, restore=True).body
    assert _live(core, gone)
    shown, _ = _call(core, "get", {"kind": kind, "id": root.id, "view": "full"})
    assert HIDDEN in shown, shown


@pytest.mark.parametrize("kind", KINDS)
def test_an_ordinary_caller_retires_not_even_its_own_comment(
    core: SimpleNamespace, kind: str
) -> None:
    """The workflow reads a gripe's or todo's live comments, so hiding one,
    the caller's own included, is refused; a correction is added instead."""
    root = core.content.put(kind, title=f"A {kind}", text="body")
    body, failed = _call(core, "put", {"kind": kind, "id": root.id, "text": "mine"})
    assert not failed, body
    (own,) = core.content.find(types=f"{kind}_comment", under=root.id)
    for args in ({}, {"restore": True}):
        body, failed = _call(core, "delete", {"kind": kind, "id": own.handle, **args})
        assert failed and _evidence(kind) in body, body
        assert f"{kind}/put" in body and root.handle in body, body
    with pytest.raises(Denied, match="part of its record"):
        core.handlers[kind].delete(id=own.id)
    assert _live(core, own)
    # Hidden by the system writer, it stays hidden for the ordinary caller.
    _system(core.handlers[kind]).delete(id=own.handle)
    with pytest.raises(Denied, match="part of its record"):
        core.handlers[kind].delete(id=own.handle, restore=True)
    assert not _live(core, own)


def _refusal(core: SimpleNamespace, kind: str, handle: Any) -> str:
    body, failed = _call(core, "delete", {"kind": kind, "id": handle})
    assert failed, body
    return body.replace(str(handle), "<id>")


@pytest.mark.parametrize("kind", KINDS)
def test_another_kind_s_comment_answers_as_a_missing_handle(
    core: SimpleNamespace, kind: str
) -> None:
    """No door touches another kind's piece, nor its own type under another
    kind's root, and the refusal says no more than a missing handle's."""
    other = next(k for k in KINDS if k != kind)
    _, _, foreign = _thread(core, other)
    stranger = core.content.put(other, title="Other root", text="body")
    planted = core.content.put(f"{kind}_comment", text=HIDDEN, under=stranger.id)
    missing = _refusal(core, kind, 999_999_999)
    for piece in (foreign, planted):
        for handle in (piece.id, piece.handle):
            assert _refusal(core, kind, handle) == missing, (piece.type, handle)
        assert _live(core, piece)


def test_a_comment_under_a_record_the_caller_may_not_read_is_absent(
    core: SimpleNamespace,
) -> None:
    door = core.handlers["gripe"]
    root, _, gone = _thread(core, "gripe")
    with gate.credential(lambda kind, id: id != root.id):
        with pytest.raises(NotFound) as refused:
            door.delete(id=gone.id)
        with pytest.raises(NotFound) as missing:
            door.delete(id=999_999_999)
    assert str(refused.value).replace(str(gone.id), "<id>") == str(
        missing.value
    ).replace("999999999", "<id>")
    assert _live(core, gone)


def test_an_owned_kind_s_comment_under_someone_else_s_record_is_absent(
    core: SimpleNamespace,
) -> None:
    door, book, comments = _ledger(core)
    theirs = core.content.put(
        LedgerHandler.type, title="Theirs", text="theirs", owner="someone-else"
    )
    planted = core.content.put(
        f"{LedgerHandler.type}_comment", text=HIDDEN, under=theirs.id, owner="reader"
    )
    with pytest.raises(NotFound):
        door.delete(id=planted.handle)
    assert _live(core, planted)
    # The owner's own thread: any comment under it, whoever wrote it.
    door.delete(id=comments[1].handle)
    assert not _live(core, comments[1]) and _live(core, book)


@pytest.mark.parametrize("kind", KINDS)
def test_a_read_only_run_retires_and_restores_no_comment(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The door refuses it without any envelope: a process declared
    read-only, for the runtime and for a direct caller."""
    root, kept, gone = _thread(core, kind)
    core.content.retire(kept.id)
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    with pytest.raises(Denied):
        core.handlers[kind].delete(id=gone.handle)
    with pytest.raises(Denied):
        core.handlers[kind].delete(id=kept.handle, restore=True)
    body, failed = _call(core, "delete", {"kind": kind, "id": gone.handle})
    assert failed and "Denied" in body, body
    assert _live(core, gone) and not _live(core, kept)


def test_a_read_only_envelope_retires_no_comment(
    core: SimpleNamespace, read_only: None
) -> None:
    _, _, gone = _thread(core, "gripe")
    body, failed = _call(core, "delete", {"kind": "gripe", "id": gone.handle})
    assert failed and "Denied" in body, body
    assert _live(core, gone)


def test_the_gate_refuses_a_read_only_write_to_a_piece(
    core: SimpleNamespace,
) -> None:
    door = core.handlers["gripe"]
    root, _, gone = _thread(core, "gripe")
    write = gate.Write("delete", subjects=[root], pieces=[gone])
    with pytest.raises(Denied):
        gate.check_write(
            gate.Principal(read_only=True), write, door=door, content=core.content
        )
    assert (
        gate.check_write(
            gate.Principal(read_only=True, system=True),
            write,
            door=door,
            content=core.content,
        ).add
        == []
    )
    assert (
        gate.check_write(gate.Principal(), write, door=door, content=core.content).add
        == []
    )


@pytest.mark.parametrize("kind", KINDS)
def test_the_legacy_comment_number_names_the_handle_call(
    core: SimpleNamespace, kind: str
) -> None:
    """Retrying without comment= would retire the whole record: the refusal
    names the call that deletes one comment instead."""
    root, _, gone = _thread(core, kind)
    for args in ({"comment": 2}, {"comment": 2, "restore": True}):
        body, failed = _call(core, "delete", {"kind": kind, "id": root.id, **args})
        assert failed and _evidence(kind) in body, body
        assert f'"path": "{kind}/put"' in body, body
        assert "retry without" not in body, body
        with pytest.raises(BadInput, match="part of its record"):
            core.handlers[kind].delete(id=root.id, **args)
    assert _live(core, root) and _live(core, gone)


@pytest.mark.parametrize("kind", KINDS)
def test_a_comment_has_no_successor_and_needs_a_live_root(
    core: SimpleNamespace, kind: str
) -> None:
    door = _system(core.handlers[kind])
    root, kept, gone = _thread(core, kind)
    with pytest.raises(BadInput, match="no successor"):
        door.delete(id=gone.handle, replaced_by=kept.handle)
    assert _live(core, gone)
    door.delete(id=gone.handle)
    with pytest.raises(Gone):
        door.delete(id=gone.handle)
    assert "unchanged" in door.delete(id=kept.handle, restore=True).body
    core.content.retire(root.id)
    for restore in (False, True):
        with pytest.raises(Gone, match="restore"):
            door.delete(id=kept.handle, restore=restore)
    assert not _live(core, kept)
    # Restoring the root brings back what it carried, not the hidden one.
    door.delete(id=root.handle, restore=True)
    assert _live(core, kept) and not _live(core, gone)


# --------------------------------------------- the workflow reads the same


def _attempt(core: SimpleNamespace, kind: str, piece: Any) -> list[str]:
    """The ordinary caller's retire, through the runtime and the door; what
    each said. The reader is compared first, the refusal after, so a door
    that lets it through fails on the changed answer."""
    body, failed = _call(core, "delete", {"kind": kind, "id": piece.handle})
    said = [body if failed else f"done: {body}"]
    try:
        said.append(f"done: {core.handlers[kind].delete(id=piece.id).body}")
    except (Denied, Gone) as refused:
        said.append(str(refused))
    return said


def _refused(kind: str, said: list[str]) -> None:
    assert all(_evidence(kind) in text for text in said), said


def test_a_refused_retire_leaves_the_nightly_report_time(
    core: SimpleNamespace,
) -> None:
    """codex B5/F2: hiding the newest ``seen again:`` moved the report time
    back before a green receipt, closing a fresh regression."""
    gripe = core.content.put(
        "gripe",
        title="nightly red",
        text="tests/test_x.py::test_y failed",
        data={
            "ci": {"sig": "ci:check.yml:tests/test_x.py::test_y", "wf": "nightly"},
            "filed_by": {"principal": "worker:ci_watch"},
        },
    )
    seen = core.content.put("gripe_comment", text="seen again: run 9", under=gripe.id)

    def report() -> list[Any]:
        return [
            hit
            for hit in plan.nightly_test_gripe_report_times(core.content, None)
            if hit[0] == gripe.id
        ]

    before = report()
    assert seen.created_at > gripe.created_at
    assert before and before[0][2] == seen.created_at, before
    said = _attempt(core, "gripe", seen)
    assert report() == before
    _refused("gripe", said)


def test_a_refused_retire_leaves_the_rewritten_brief(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """codex B5 (Gemini F3): hiding the post-ask ``brief:`` turned a builder
    rebuild back into a re-land of the old branch."""
    todo = core.content.put("todo", title="slice", text="build it")
    brief = core.content.put("todo_comment", text="brief: rebuild on X", under=todo.id)
    store = SimpleNamespace(pool=core.pool)
    since = brief.created_at - timedelta(seconds=1)
    assert plan_dispatch._brief_rewritten(store, todo.id, since) is True
    said = _attempt(core, "todo", brief)
    assert plan_dispatch._brief_rewritten(store, todo.id, since) is True
    _refused("todo", said)


@pytest.mark.parametrize("kind", KINDS)
def test_a_refused_retire_leaves_the_moot_verdict(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Gemini F2: hiding the comment, on the plan's gripe or on the slice's
    todo, that names a still-red test let the moot fallback certify the
    claim and close the slice."""
    gripe = core.content.put("gripe", title="red", text="tests/test_green.py fails")
    todo = core.content.put("todo", title="fix", text="make it green")
    red = core.content.put(
        f"{kind}_comment",
        text="and tests/test_red.py still fails",
        under=gripe.id if kind == "gripe" else todo.id,
    )
    monkeypatch.setattr(run_slice.compute_launch, "check", lambda: None)
    monkeypatch.setattr(run_slice, "_plan_root", lambda store, todo_id: todo.id)
    monkeypatch.setattr(land_slice, "_plan_gripe", lambda store, tag: gripe.id)
    monkeypatch.setattr(run_slice, "_plan_chain_ids", lambda *a: {todo.id})
    monkeypatch.setattr(run_slice, "_open_tag_values", lambda *a: [])
    monkeypatch.setattr(run_slice, "_fetch_main", lambda *a, **k: None)
    monkeypatch.setattr(
        run_slice,
        "_git",
        lambda args, cwd, **kw: subprocess.CompletedProcess(args, 0, "unrelated", ""),
    )
    monkeypatch.setattr(
        run_slice,
        "_tests_green_on_main",
        lambda tree, tests, base, *, store=None: "tests/test_red.py" not in tests,
    )
    store = SimpleNamespace(pool=core.pool)

    def verdict() -> Any:
        return run_slice._verified_moot(
            store, Path("."), "moot: abcdef1 fixed already", todo.id
        )

    assert verdict() is None
    said = _attempt(core, kind, red)
    assert verdict() is None
    _refused(kind, said)


# ------------------------------------------------ the race with the root


@pytest.fixture
def committed(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[SimpleNamespace]:
    """Committed rows, so two connections see them; the store fixture truncates."""
    types = registry_rows(content_db)
    for slug, code in (("gripe", "gr"), ("gripe_comment", "gcm")):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    root = content.put("gripe", title="race", text="body")
    piece = content.put("gripe_comment", text="hide me", under=root.id)
    content_db.commit()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_DEFAULT_TAGS", "")
    dsn = with_tcp_keepalive(connection_dsn(content_db))

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(
            dsn,
            connect_timeout=5,
            options="-clock_timeout=10000 -cstatement_timeout=15000",
        )

    # The system writer is the handler's flag, not its actor.
    writer = GripeHandler(SimpleNamespace(connection=connect), actor=ACTOR)
    writer._system = True
    with ThreadPoolExecutor(max_workers=1) as other:
        yield SimpleNamespace(
            root=root, piece=piece, writer=writer, connect=connect, other=other
        )
    content_db.rollback()


def _retired_at(race: SimpleNamespace, record: Any) -> Any:
    with race.connect() as connection:
        return (
            Content(connection, actor=ACTOR).get(record.id, follow=False)[0].retired_at
        )


def _restore_root(race: SimpleNamespace) -> None:
    with race.connect() as connection:
        Content(connection, actor=ACTOR).restore(race.root.id)


def _await_blocked_by(race: SimpleNamespace, holder: int) -> None:
    """Return once another backend waits on a lock backend ``holder`` holds.

    The contention is observed in the server, not assumed from a sleep: on a
    slow runner the competing call may not have started yet."""
    deadline = time.monotonic() + 10
    with race.connect() as watch:
        watch.autocommit = True
        while time.monotonic() < deadline:
            row = watch.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity"
                " WHERE %s = ANY(pg_blocking_pids(pid)))",
                (holder,),
            ).fetchone()
            if row is not None and row[0]:
                return
            time.sleep(0.02)
    pytest.fail(f"no backend waited on a lock of backend {holder}")


def test_a_hide_waits_for_a_root_retire_and_does_not_claim_it(
    committed: SimpleNamespace,
) -> None:
    """codex F1, root first: the hide read both rows live, then the root's
    retire committed; the hide must not answer Retired for a comment the
    root carried (a root restore would bring it back).

    This is the proof of the fix: it is RED on 48e09d2ba's implementation."""
    race = committed
    with race.connect() as holder:
        Content(holder, actor=ACTOR).retire(race.root.id)
        hide = race.other.submit(race.writer.delete, id=race.piece.handle)
        _await_blocked_by(race, holder.info.backend_pid)
        assert not hide.done(), "the hide did not wait for the root's lock"
        holder.commit()
    with pytest.raises(Gone, match="under retired"):
        hide.result(timeout=15)
    _restore_root(race)
    assert _retired_at(race, race.piece) is None


def test_a_root_retire_waits_for_a_hide_and_keeps_it(
    committed: SimpleNamespace,
) -> None:
    """codex F1, hide first: the root's retire waits for the hide's lock; the
    root restored later leaves the hidden comment hidden.

    A regression guard, not a fix test: 48e09d2ba's implementation already got
    this order right (its hide locked the piece row the retire waits on), so
    the test is green there too. The root-first test above is the proof."""
    race = committed

    def retire_root() -> None:
        with race.connect() as connection:
            Content(connection, actor=ACTOR).retire(race.root.id)

    with race.writer._request():
        assert "Retired" in race.writer.delete(id=race.piece.handle).body
        hider = race.writer._connection.get()
        assert hider is not None
        retiring = race.other.submit(retire_root)
        _await_blocked_by(race, hider.info.backend_pid)
        assert not retiring.done(), "the root retire did not wait for the hide"
    retiring.result(timeout=15)
    assert _retired_at(race, race.root) is not None
    _restore_root(race)
    assert _retired_at(race, race.root) is None
    assert _retired_at(race, race.piece) is not None


# ------------------------------------------- the public host and the ratchet


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("restore", [False, True])
def test_the_public_destroy_with_a_comment_number_names_the_correction(
    monkeypatch: pytest.MonkeyPatch, kind: str, restore: bool
) -> None:
    """codex F4: the served wrapper takes no comment=, so the host's
    retired-call hook answers it before binding, as the door would."""
    monkeypatch.setenv("PRECIS_CORE_KINDS", ",".join(copied_layout_kinds()))
    get_host.cache_clear()
    try:
        item: dict[str, Any] = {"path": f"{kind}/delete", "id": 470905, "comment": 7}
        if restore:
            item["restore"] = True
        result = get_host().execute("destroy", item)
    finally:
        get_host.cache_clear()
    assert isinstance(result, CallToolResult) and result.isError, result
    part = result.content[0]
    assert isinstance(part, TextContent)
    assert _evidence(kind) in part.text, part.text
    assert "unknown argument" not in part.text, part.text
    assert f'create {{"path": "{kind}/put", "id": 470905' in part.text, part.text


@pytest.mark.parametrize("cls", [GripeHandler, TodoHandler])
@pytest.mark.parametrize("restore", [False, True])
def test_the_direct_door_names_the_public_correction(
    monkeypatch: pytest.MonkeyPatch, cls: type[ContentHandler], restore: bool
) -> None:
    """codex S14 round 2: the door's correction keeps the id it was given,
    word for word the public host's hint (it said "<gripe id>")."""
    from precis.mcpd.host import retired_refusal

    monkeypatch.setenv("PRECIS_CORE_KINDS", ",".join(copied_layout_kinds()))
    extra: dict[str, Any] = {"restore": True} if restore else {}
    public = retired_refusal(
        "destroy", {"path": f"{cls.type}/delete", "id": 42, "comment": 7, **extra}
    )
    assert public is not None and public.hint is not None
    with pytest.raises(BadInput) as raised:
        cls(SimpleNamespace(), actor=ACTOR).delete(id=42, comment=7, **extra)
    assert raised.value.next == public.hint
    assert '"id": 42' in public.hint, public.hint


def test_every_kind_with_comments_says_whether_they_are_evidence() -> None:
    """A new kind with a comment type decides, in its own class body, whether
    its workflow reads its comments (then no ordinary caller hides one)."""
    undeclared = sorted(
        kind
        for kind in registry.entries()
        if (cls := registry.handler_class(kind)).comment_type is not None
        and "comments_are_evidence" not in vars(cls)
    )
    assert undeclared == []
    assert GripeHandler.comments_are_evidence and TodoHandler.comments_are_evidence
