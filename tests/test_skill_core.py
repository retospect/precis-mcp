"""The skill kind answers on a copied database, from files only.

Skills are package files. On a copied database the old content tables are
frozen, so a skill read or search must neither read them (the stale-audit
tags, usage counts, open concerns) nor write them (the recall stamp). Each
test boots a hub on a copied database, poisons the old Store doors, renames
the old tables away inside the test's transaction and records every
statement, then calls through the dispatch route the server uses.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch import DispatchError

from precis.config import PrecisConfig
from precis.dispatch import Hub, boot
from precis.mcpd.host import Host, build_dispatch
from precis.mcpd.kinds.skill import Skill
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import (
    ACTOR,
    OLD_TABLES,
    RecordingConnection,
    copied_ledger,
    forbid_old_doors,
    prepare_boot,
)
from tests.test_copied_database_gate import (
    store as store,
)

pytestmark = pytest.mark.db

#: Every old content table a skill feature could read, renamed away.
RENAMED = (*OLD_TABLES, "ref_identifiers")

#: An unqualified (or ``public.``) reference to one of them.
OLD_TABLE = re.compile(
    r"(?<![\w.])(?:public\.)?(?:" + "|".join(RENAMED) + r")\b", re.IGNORECASE
)

#: The Store doors behind the skill's anchors and its recall stamp.
SKILL_DOORS = ("_touch_skill_recalled", "skill_usage", "skill_open_concerns")


def _copied_hub(
    store: Store,
    connection: psycopg.Connection[Any],
    recording: RecordingConnection,
    monkeypatch: pytest.MonkeyPatch,
    **boot_kwargs: Any,
) -> Hub:
    prepare_boot(monkeypatch, store, recording, enabled="memory")
    copied_ledger(connection)
    hub = boot(store=store, embedder=Mock(), boot_writes=False, **boot_kwargs)
    assert hub.copied_database
    return hub


def _close_old_layout(
    store: Store, connection: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    forbid_old_doors(store, monkeypatch)
    for name in SKILL_DOORS:
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    connection.execute("SET LOCAL lock_timeout = '5s'")
    for table in RENAMED:
        connection.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")


class Recording(RecordingConnection):
    """The recorder plus the poisoned Store doors: the skill's fail-soft
    anchor paths catch the doors' AssertionError, so a forbidden call is
    proven absent by the mock, not by the exception."""

    doors: list[Mock]


def _poisoned_doors(store: Store) -> list[Mock]:
    doors = [value for value in vars(store).values() if isinstance(value, Mock)]
    chunks = vars(store).get("chunks")
    doors += [value for value in vars(chunks).values() if isinstance(value, Mock)]
    return doors


@pytest.fixture
def copied(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[PrecisRuntime, Recording]]:
    recording = Recording(content_db)
    hub = _copied_hub(store, content_db, recording, monkeypatch)
    # Lexical ranking: the boot's embedder is a Mock, not a model.
    hub.embedder = None
    _close_old_layout(store, content_db, monkeypatch)
    recording.doors = _poisoned_doors(store)
    assert len(recording.doors) >= len(SKILL_DOORS) + 9
    # The dispatch's tool_calls ledger commits its row; a real commit would
    # keep the renames past the test's rollback.
    monkeypatch.setattr(recording, "commit", lambda: None, raising=False)
    recording.statements.clear()
    yield PrecisRuntime(config=PrecisConfig(), hub=hub), recording


def _no_old_tables(recording: Recording) -> None:
    named = [s for s in recording.statements if OLD_TABLE.search(s)]
    assert not named, named
    for door in recording.doors:
        door.assert_not_called()


@pytest.mark.parametrize(
    ("verb", "arguments", "expected"),
    [
        ("get", {"kind": "skill", "id": "precis-overview"}, "skill rev "),
        ("get", {"kind": "skill", "id": "precis-overview~1"}, "precis-overview~1"),
        ("get", {"kind": "skill", "id": "precis-overview/toc"}, "precis-overview"),
        ("get", {"kind": "skill", "id": "toc"}, "precis-overview"),
        ("get", {"kind": "skill"}, "precis-overview"),
        ("get", {"kind": "skill", "id": "precis-help"}, "memory"),
        ("get", {"kind": "skill", "id": "precis-toc"}, "precis-overview"),
        ("get", {"kind": "skill", "id": "precis-status-help"}, "skill rev "),
        ("search", {"kind": "skill", "q": "file a gripe"}, "precis-"),
        (
            "search",
            {"kind": "skill", "queries": ["file a gripe", "report a bug"]},
            "precis-",
        ),
        (
            "search",
            {"kind": "skill", "q": "gripe", "scope": "precis-overview"},
            "precis-overview",
        ),
        (
            "get",
            {"kind": "skill", "id": "precis-overview", "q": "gripe", "context": 1},
            "precis-overview",
        ),
        (
            "get",
            {"kind": "skill", "id": "precis-overview", "extent": "verbatim"},
            "precis-overview",
        ),
    ],
    ids=[
        "body",
        "section",
        "toc-view",
        "toc",
        "catalogue",
        "precis-help",
        "precis-toc",
        "status-help-file",
        "search",
        "queries",
        "scope",
        "find",
        "verbatim",
    ],
)
def test_skill_reads_answer_through_dispatch_on_a_copied_database(
    copied: tuple[PrecisRuntime, Recording],
    verb: str,
    arguments: dict[str, Any],
    expected: str,
) -> None:
    runtime, recording = copied
    with revision_context(actor=ACTOR):
        body, failed = runtime.dispatch_with_status(verb, arguments)
    assert not failed, body
    assert not body.startswith("[error"), body
    assert expected in body
    _no_old_tables(recording)


def test_typed_tool_reads_a_skill_on_a_copied_database(
    copied: tuple[PrecisRuntime, Recording],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.tools import core

    runtime, recording = copied
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    host = Host(build_dispatch({"skill": Skill}))
    with revision_context(actor=ACTOR):
        body = host.execute("get", {"path": "skill/get", "id": "precis-overview~1"})
        found = host.execute("search", {"t": "skill", "q": "file a gripe"})
    assert "precis-overview~1" in str(body), body
    assert "skill matches for" in str(found), found
    _no_old_tables(recording)


@pytest.mark.parametrize(
    "arguments",
    [
        {"kind": "skill", "view": "usage", "id": "precis-overview"},
        {"kind": "skill", "tag": "AUDIT:stale"},
        {"kind": "skill", "q": "gripe", "tags": ["AUDIT:stale"]},
    ],
    ids=["usage", "stale-catalogue", "stale-search"],
)
def test_old_row_features_refuse_by_name(
    copied: tuple[PrecisRuntime, Recording], arguments: dict[str, Any]
) -> None:
    runtime, recording = copied
    verb = "search" if "q" in arguments else "get"
    with revision_context(actor=ACTOR):
        body, failed = runtime.dispatch_with_status(verb, arguments)
    assert failed and "copied database" in body and "next" in body, body
    _no_old_tables(recording)


def test_status_names_the_copy_and_the_served_core_kinds(
    copied: tuple[PrecisRuntime, Recording],
) -> None:
    runtime, recording = copied
    with revision_context(actor=ACTOR):
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "skill", "id": "precis-status"}
        )
    assert not failed, body
    assert "**Build**" in body and "**Database**" in body
    assert "**Layout**" in body and "copied" in body
    assert "served core kinds: memory" in body
    assert "hnsw" not in body
    _no_old_tables(recording)


def test_status_renders_when_one_block_cannot_be_filled(
    copied: tuple[PrecisRuntime, Recording],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.handlers import skill

    runtime, recording = copied
    detail = "driver-detail-xyz session-detail-abc migration ledger unreadable"
    failing = Mock(side_effect=RuntimeError(detail))
    monkeypatch.setattr(skill, "_collect_database_info", failing)
    with revision_context(actor=ACTOR):
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "skill", "id": "precis-status"}
        )
    assert not failed, body
    failing.assert_called_once()
    assert "unavailable: the database facts could not be read" in body
    assert "retry in a minute" in body
    # The cause stays in the server log, never in the reply.
    assert "session-detail-abc" not in body and "driver-detail-xyz" not in body
    assert "RuntimeError" not in body
    assert "**Build**" in body and "**Layout**" in body
    _no_old_tables(recording)


def test_instructions_drop_skill_pointers_when_the_kind_is_gated(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis import server

    recording = RecordingConnection(content_db)
    hub = _copied_hub(
        store,
        content_db,
        recording,
        monkeypatch,
        kinds_disabled=frozenset({"skill"}),
    )
    verdict = hub.loadabilities["skill"]
    assert not verdict.loaded
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    for profile in ("dispatch", "typed"):
        monkeypatch.setenv("PRECIS_MCP_PROFILE", profile)
        text = server._build_instructions(runtime)
        assert "skill/get" not in text, text
        assert "kind='skill'" not in text and '"t": "skill"' not in text, text
        # The ``Kinds unavailable:`` line names the reason once, after the
        # kinds that share it; the skill kind is one of them.
        reason = re.escape(f"({verdict.reason})")
        assert len(re.findall(reason, text)) == 1, text
        assert re.search(rf"\bskill\b[^;(]*{reason}", text), text


# ------------------------------------------------- review-1: the batch door


def _host(runtime: PrecisRuntime, monkeypatch: pytest.MonkeyPatch) -> Host:
    from precis.tools import core

    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    return Host(build_dispatch({"skill": Skill}))


def _call(host: Host, tool: str, arguments: dict[str, Any]) -> str:
    """The reply text, a refusal included."""
    with revision_context(actor=ACTOR):
        try:
            return str(host.execute(tool, arguments))
        except DispatchError as exc:  # the Host raises a refusal as one
            return str(exc)


def test_typed_batch_keeps_the_skill_batch_door_on_a_copied_database(
    copied: tuple[PrecisRuntime, Recording], monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.handlers._numeric_ref import BATCH_ID_CAP

    runtime, recording = copied
    host = _host(runtime, monkeypatch)
    empty = _call(host, "get", {"path": "skill/get", "id": []})
    assert "id=[] is empty" in empty, empty
    over = _call(
        host,
        "get",
        {"path": "skill/get", "id": ["precis-overview"] * (BATCH_ID_CAP + 1)},
    )
    assert f"takes at most {BATCH_ID_CAP} ids" in over, over
    twice = _call(
        host, "get", {"path": "skill/get", "id": ["precis-overview", "precis-overview"]}
    )
    assert twice.startswith("# 1 skill ids (batch)"), twice
    heavy = ["precis-overview", "precis-python-help", "precis-memory-help"]
    first = _call(host, "get", {"path": "skill/get", "id": heavy[:1]})
    paged = _call(
        host,
        "get",
        {
            "path": "skill/get",
            "id": heavy,
            "max_bytes": len(first.encode()) + 256,
        },
    )
    assert paged.startswith("# 3 skill ids (batch)"), paged
    assert "more — next:" in paged and "max_bytes" in paged, paged
    _no_old_tables(recording)


# ------------------------------------------- review-1: scoped stale filter


def test_scoped_search_refuses_the_stale_filter_on_a_copied_database(
    copied: tuple[PrecisRuntime, Recording], monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, recording = copied
    host = _host(runtime, monkeypatch)
    body = _call(
        host,
        "search",
        {"t": "skill", "q": "gripe", "scope": "precis-overview", "tag": "AUDIT:stale"},
    )
    assert "copied database" in body and "drop the AUDIT:stale tag" in body, body
    assert 'get {"path": "skill/get", "id": "toc"}' in body, body
    _no_old_tables(recording)


def test_scoped_search_outside_the_axis_filter_finds_nothing(
    copied: tuple[PrecisRuntime, Recording],
) -> None:
    runtime, recording = copied
    with revision_context(actor=ACTOR):
        body, failed = runtime.dispatch_with_status(
            "search",
            {
                "kind": "skill",
                "q": "gripe",
                "scope": "precis-overview",
                "kinds": "python",
            },
        )
    assert not failed, body
    assert "outside the tag=/tags=/kinds=/family= filter" in body, body
    _no_old_tables(recording)


# ------------------------------------- review-1: the store-less skill verdict


def test_a_storeless_boot_drops_the_skill_pointers_and_names_why_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis import server

    hub = boot(store=None, embedder=None)
    verdict = hub.loadabilities["skill"]
    assert not verdict.loaded and verdict.reason == "store required"
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    for profile in ("dispatch", "typed"):
        monkeypatch.setenv("PRECIS_MCP_PROFILE", profile)
        text = server._build_instructions(runtime)
        assert "skill/get" not in text and "kind='skill'" not in text, text
        assert text.count("skill (store required)") == 1, text


def test_a_store_required_skill_verdict_drops_the_pointers_and_names_it_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from precis import server
    from precis.kind_gate import Loadability

    verdict = Loadability("skill", False, "store required")
    runtime: Any = SimpleNamespace(
        config=SimpleNamespace(root=None, startup_skills="precis-overview"),
        hub=SimpleNamespace(kinds={"memory"}, loadabilities={"skill": verdict}),
    )
    for profile in ("dispatch", "typed"):
        monkeypatch.setenv("PRECIS_MCP_PROFILE", profile)
        text = server._build_instructions(runtime)
        assert "skill/get" not in text and "kind='skill'" not in text, text
        assert text.count("skill (store required)") == 1, text
        assert "precis-overview" in text  # the pin, named as not served
        assert "Pinned skills:" not in text, text


# ---------------------------------- review-1: refusal hints while skill is off


def _prohibited_runtime(monkeypatch: pytest.MonkeyPatch) -> PrecisRuntime:
    """The served runtime, its skill kind prohibited: the server binds its
    verdicts at serve time (``server._SERVED_VERDICTS``)."""
    from precis import server
    from precis.kind_gate import Loadability
    from precis.tools import core

    hub = Hub()
    hub.loadabilities["skill"] = Loadability("skill", False, "prohibited")
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_runtime", runtime)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    monkeypatch.setattr(server, "_SERVED_VERDICTS", hub.loadabilities)
    return runtime


def _reply_text(result: Any) -> str:
    """The text of a tool result (a ``CallToolResult`` or a plain string)."""
    content = getattr(result, "content", None)
    if content is None:
        return str(result)
    return "\n".join(getattr(part, "text", "") for part in content)


def test_command_profile_syntax_hint_names_no_skill_while_prohibited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis import server

    _prohibited_runtime(monkeypatch)
    out = _reply_text(server.precis(command="get(kind='memory', id="))
    assert "call must look like" in out, out
    assert "kind='skill'" not in out and "skill/get" not in out, out
    assert "get(kind='memory', id='me1')" in out, out


def test_bad_argument_hint_names_no_skill_while_prohibited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis import server

    _prohibited_runtime(monkeypatch)
    out = _reply_text(server._verb_typeerror_result("get", TypeError("bad")))
    assert "kind='skill'" not in out and "skill/get" not in out, out
    assert "precis-get-help" not in out and "schema" in out, out


def test_missing_argument_hint_names_no_skill_while_prohibited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.protocol import Handler, KindSpec
    from precis.response import Response

    class Probe(Handler):
        spec = KindSpec(
            kind="probe",
            title="Probe",
            description="needs one argument",
            supports_get=True,
            uses_legacy_content=False,
        )

        def _get(self, *, id: Any = None, need: str) -> Response:
            return Response(body=f"{id} {need}")

        # Dispatch reads the real signature (a required keyword-only `need`),
        # which the base `get(**kw)` cannot express; the cast carries it.
        get = cast("Callable[..., Response]", _get)

    runtime = _prohibited_runtime(monkeypatch)
    Probe()._register_with(runtime.hub)
    body, failed = runtime.dispatch_with_status("get", {"kind": "probe", "id": "x"})
    assert failed and "requires need=" in body, body
    assert "precis-get-help" not in body and "supply need=" in body, body


def test_detached_write_log_names_no_skill_while_prohibited(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import anyio

    from precis import server

    _prohibited_runtime(monkeypatch)
    call = server._DetachedCall("put", "memory")

    async def abandon() -> None:
        call.abandon(anyio.get_cancelled_exc_class()())

    with caplog.at_level("WARNING", logger=server.log.name):
        anyio.run(abandon)
    assert "cancelled after dispatch" in caplog.text
    assert "skill" not in caplog.text
