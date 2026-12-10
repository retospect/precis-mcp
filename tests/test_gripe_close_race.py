"""Two closes clearing a todo's last two blockers at once (gr8887631 review).

Each close runs on its own connection. If both read the other gripe as
open before either commits, both post ``re-evaluate`` and the todo stays
blocked. The cascade locks the todo before reading, so the second close
waits for the first, sees it committed and unblocks the todo. Today core's
own STATUS write already serializes them (``core._tag_id`` takes a
transaction advisory lock per tag namespace), so this guards the outcome
rather than reproducing the interleaving; it fails if both closes ever
read uncommitted state. The data is committed so both connections see it;
the store fixture truncates it.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

from precis.testing.content import ACTOR, register_type, registry_rows
from precis.testing.db import connection_dsn
from precis.todocore import comments, links, read, status
from precis.todocore import verify as core_verify
from precis.utils.db import with_tcp_keepalive

pytestmark = pytest.mark.db


def test_two_closes_of_the_last_two_blockers_unblock_the_todo(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    types = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    if "blocked-by" not in registry_rows(content_db, links=True):
        link_type_put(content_db, slug="blocked-by")
    gripes = [
        content.put("gripe", title=f"g{n}", text="g", tags=["STATUS:verify"]).id
        for n in range(2)
    ]
    tid = content.put("todo", title="t", text="t", tags=["STATUS:blocked"]).id
    for gid in gripes:
        content.link(tid, "blocked-by", gid)
    content_db.commit()

    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    # Hold each close at its blocker read until both got there, or 3 s.
    barrier = threading.Barrier(2)
    original = links.blockers

    def held(*args: Any, **kwargs: Any) -> Any:
        try:
            barrier.wait(timeout=3)
        except threading.BrokenBarrierError:
            pass
        return original(*args, **kwargs)

    monkeypatch.setattr(links, "blockers", held)

    # Different statuses: two adds of the same tag name already serialize
    # on the tag record, which would hide the race.
    targets = dict(zip(gripes, ["done", "wontfix"], strict=True))

    def close(gid: int) -> str:
        with psycopg.connect(
            with_tcp_keepalive(connection_dsn(content_db)),
            connect_timeout=5,
            options="-clock_timeout=10000 -cstatement_timeout=15000",
        ) as conn:
            return core_verify.move(conn, gid, "resolved: abc (r1)", targets[gid])

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(close, gripes))
    assert results == ["moved", "moved"]

    content_db.rollback()
    row = content.get(tid)[0]
    notes = sorted(
        str(r.text).rsplit("next: ", 1)[1]
        for r in comments.pieces(content, tid, "todo_comment")
    )
    assert notes == ["re-evaluate", "unblocked"]
    assert status.status(row) == "open"
