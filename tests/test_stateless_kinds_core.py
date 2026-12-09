"""``handle``, ``provenance`` and ``schema`` on a copied database.

These kinds store nothing of their own. A copied installation must still
answer them, without a single call through the old store doors and without a
statement against the frozen content tables, except where ``schema`` is asked
to describe one of them (introspection, with a line saying it is frozen).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis import word_handle_session
from precis.config import PrecisConfig
from precis.handle_words import to_words, to_words2
from precis.handlers.schema import COPIED_SCHEMAS, _Ctx, _rows_readable
from precis.mcpd.host import Host, build_dispatch
from precis.mcpd.kinds.handle import Handle
from precis.mcpd.kinds.provenance import Provenance
from precis.mcpd.kinds.schema import Schema
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR
from precis.tools import core
from tests.test_copied_database_gate import (
    RecordingConnection,
    _boot,
    _ledger,
    _prepare,
)

pytestmark = pytest.mark.db

DOI = "10.1234/held"
CROSSREF = {
    "title": ["A paper that Crossref knows"],
    "author": [{"family": "Wang", "given": "Wei"}],
    "published-print": {"date-parts": [[2020, 3, 15]]},
    "DOI": DOI,
    "type": "journal-article",
    "update-to": [
        {
            "DOI": "10.1234/held-r1",
            "type": "retraction",
            "label": "Retraction Notice",
            "updated": {"date-parts": [[2021, 1, 12]]},
        }
    ],
}
#: Store doors that read or write the frozen content tables.
OLD_DOORS = (
    "tx",
    "get_ref",
    "insert_ref",
    "insert_ref_identifiers",
    "stamp_ref_meta",
    "retire_ref",
    "add_tag",
    "remove_tag",
    "add_link",
    "tags_for",
    "resolve_handle",
    "find_ref_by_identifier",
    "fetch_refs_by_ids",
    "dois_for_refs",
    "identifiers_for_refs",
    "set_retraction_status",
    "touch_retraction_checked",
    "refs_sharing_id_residue",
    "count_refs_sharing_id_residue",
)
OLD_CHUNK_DOORS = (
    "body_byte_counts",
    "list_chunks_for_ref",
    "chunk_pages",
    "insert_chunks",
)


@pytest.fixture
def store(store: Store, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield store
    # The store fixture closes its pool after this one: give the real one back.
    monkeypatch.undo()


def _forbid_old(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in OLD_DOORS:
        monkeypatch.setattr(
            store,
            name,
            Mock(side_effect=AssertionError(f"old store call {name}")),
            raising=False,
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(
            **{
                name: Mock(side_effect=AssertionError(f"old chunks {name}"))
                for name in OLD_CHUNK_DOORS
            }
        ),
    )


@dataclass
class Copied:
    runtime: PrecisRuntime
    host: Host
    recording: RecordingConnection
    connection: psycopg.Connection[Any]
    paper_id: int
    memory_handle: str

    def get(self, **arguments: Any) -> tuple[str, bool]:
        return self.runtime.dispatch_with_status("get", arguments)

    def put(self, **arguments: Any) -> tuple[str, bool]:
        return self.runtime.dispatch_with_status("put", arguments)

    def typed(self, tool: str, arguments: dict[str, Any]) -> Any:
        return self.host.execute(tool, arguments)

    def old_statements(self) -> list[str]:
        return [
            s
            for s in self.recording.statements
            if re.search(r"\b(?:refs|chunks)\b", s, re.IGNORECASE)
        ]


@pytest.fixture
def copied(
    store: Store,
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Copied]:
    record = content.put("memory", title="Saffron", text="Saffron knowledge")
    recording = RecordingConnection(content_db)
    _prepare(monkeypatch, store, recording, enabled="memory")
    # A paper held on the old layout, in the transaction this test rolls back.
    paper = store.insert_ref(kind="paper", slug="held-2020", title="Held paper")
    store.insert_ref_identifiers(paper.id, [("doi", DOI, "test")])
    _ledger(content_db, complete=True)
    hub = _boot(store)
    assert hub.copied_database
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    host = Host(
        build_dispatch({"handle": Handle, "provenance": Provenance, "schema": Schema})
    )
    _forbid_old(store, monkeypatch)
    recording.statements.clear()
    with _acting():
        yield Copied(runtime, host, recording, content_db, paper.id, record.handle)


@contextmanager
def _acting() -> Iterator[None]:
    with revision_context(actor=ACTOR):
        yield


def _ok(answer: tuple[str, bool]) -> str:
    body, failed = answer
    assert not failed, body
    # the gate's refusal reads "<kind>: not on the new layout yet"
    assert ": not on the new layout yet" not in body, body
    return body


# ── handle ──────────────────────────────────────────────────────────────


def test_handle_converts_a_number_and_says_the_clash_check_is_missing(
    copied: Copied,
) -> None:
    body = _ok(copied.get(kind="handle", id=648264))
    assert f"648264 = {to_words(648264)}" in body
    assert "clash check is not available" in body
    assert not copied.old_statements()


def test_handle_converts_a_list_one_block_per_id(copied: Copied) -> None:
    body = _ok(copied.get(kind="handle", id=[648264, 7]))
    # The copied route splits the list before handle runs (runtime dispatch,
    # not this lane), so each id answers as a scalar: its full form and note,
    # one block per id. The one-line batch form is the xfail below.
    blocks = [b.strip() for b in body.split("\n\n") if b.strip()]
    assert len(blocks) == 2, body
    assert blocks[0].startswith(f"648264 = {to_words(648264)}"), body
    assert blocks[1].startswith(f"7 = {to_words(7)}"), body
    assert body.count("clash check is not available") == 2
    assert not copied.old_statements()


@pytest.mark.xfail(
    strict=True,
    reason="copied dispatch splits id lists before the handler; needs the "
    "shared copied-dispatch list routing (runtime/dispatch.py, not this lane)",
)
def test_handle_list_reaches_the_handler_intact(copied: Copied) -> None:
    body = _ok(copied.get(kind="handle", id=[648264, 7]))
    assert len([line for line in body.splitlines() if line.strip()]) == 2, body
    empty, failed = copied.get(kind="handle", id=[])
    assert failed and "empty" in empty, empty


def test_handle_converts_words_back_to_the_number(copied: Copied) -> None:
    body = _ok(copied.get(kind="handle", q=str(to_words(648264))))
    assert body.strip().endswith("= 648264")


def test_handle_says_a_pair_cannot_be_listed_here(copied: Copied) -> None:
    body, failed = copied.get(kind="handle", q=to_words2(648264))
    assert failed
    assert "cannot be matched" in body and "three-word form" in body
    assert ": not on the new layout yet" not in body
    assert not copied.old_statements()


def test_handle_spoken_name_search_reads_core_kinds_through_their_handler(
    copied: Copied,
) -> None:
    body = _ok(
        copied.get(kind="handle", q="saffron knowledge", args={"kind": "memory"})
    )
    assert copied.memory_handle in body
    assert not copied.old_statements()


def test_handle_spoken_name_for_a_kind_not_served_names_the_layout(
    copied: Copied,
) -> None:
    body, failed = copied.get(
        kind="handle", q="the Miller paper", args={"kind": "paper"}
    )
    assert failed
    assert "paper: not on the new layout yet" in body


def test_handle_switch_on_and_off(
    copied: Copied, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []

    def set_enabled(on: bool) -> str:
        seen.append(on)
        return "session"

    monkeypatch.setattr(word_handle_session, "set_enabled", set_enabled)
    assert "word handles on" in _ok(copied.put(kind="handle", text="on"))
    assert "word handles off" in _ok(copied.put(kind="handle", text="off"))
    assert seen == [True, False]


def test_handle_typed_tool_reaches_every_argument(
    copied: Copied, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = copied.typed("get", {"path": "handle/get", "id": 648264})
    assert f"648264 = {to_words(648264)}" in number
    spoken = copied.typed(
        "get",
        {
            "path": "handle/get",
            "q": "saffron knowledge",
            "candidate_kind": "memory",
        },
    )
    assert copied.memory_handle in spoken, spoken
    monkeypatch.setattr(word_handle_session, "set_enabled", lambda on: "session")
    assert "word handles on" in copied.typed(
        "create", {"path": "handle/put", "text": "on"}
    )
    assert not copied.old_statements()


def test_handle_put_refuses_a_reference_through_the_typed_tool(
    copied: Copied, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        word_handle_session,
        "set_enabled",
        Mock(side_effect=AssertionError("a reference flipped the switch")),
    )
    text = str(
        copied.typed(
            "create",
            {"path": "handle/put", "text": {"$ref": copied.memory_handle}},
        )
    )
    assert "not a reference" in text and "Internal" not in text, text
    body, failed = copied.put(kind="handle", text={"$ref": copied.memory_handle})
    assert failed and "not a reference" in body, body


# ── provenance ──────────────────────────────────────────────────────────


def _held(copied: Copied) -> tuple[Any, ...]:
    row = copied.connection.execute(
        "SELECT retraction_status, retraction_checked_at FROM public.refs "
        "WHERE ref_id = %s",
        (copied.paper_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_provenance_checks_a_doi_and_leaves_the_held_paper_alone(
    copied: Copied, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "precis.ingest.provenance._fetch_crossref_message",
        lambda doi, mailto: CROSSREF,
    )
    before = _held(copied)
    copied.recording.statements.clear()
    body = _ok(copied.get(kind="provenance", id=DOI))
    assert "retract" in body.lower()
    assert "paper is not on the new layout" in body
    assert "Persisted to local store" not in body
    assert not copied.old_statements()
    assert _held(copied) == before


def test_provenance_batch_and_typed_tool(
    copied: Copied, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "precis.ingest.provenance._fetch_crossref_message",
        lambda doi, mailto: CROSSREF,
    )
    before = _held(copied)
    copied.recording.statements.clear()
    body = _ok(copied.get(kind="provenance", q=f"{DOI}, 10.1234/other"))
    assert "paper is not on the new layout" in body
    typed = copied.typed("get", {"path": "provenance/get", "id": DOI})
    assert "paper is not on the new layout" in typed
    assert not copied.old_statements()
    assert _held(copied) == before


# ── schema ──────────────────────────────────────────────────────────────


def test_schema_lists_every_schema_of_a_copied_installation(copied: Copied) -> None:
    body = _ok(copied.get(kind="schema", page_size=100))
    assert body.startswith("Schemas: public, core, job, port")
    assert "core.record" in body
    assert not copied.old_statements()


def test_schema_describes_a_port_relation_through_the_typed_tool(
    copied: Copied,
) -> None:
    typed = copied.typed("get", {"path": "schema/get", "id": "port.step"})
    assert "port.step" in typed and "Columns" in typed, typed


def test_schema_describes_a_core_relation(copied: Copied) -> None:
    body = _ok(copied.get(kind="schema", id="core.record"))
    assert "core.record" in body
    assert "Columns" in body
    assert "frozen" not in body
    assert not copied.old_statements()


def test_schema_profile_of_an_old_table_says_it_is_frozen(copied: Copied) -> None:
    body = _ok(copied.get(kind="schema", id="refs", view="profile"))
    assert body.splitlines()[0].startswith("frozen since the copy")
    assert "Relation profile" in body


def test_schema_typed_profile_of_an_old_table_says_it_is_frozen(
    copied: Copied,
) -> None:
    typed = copied.typed(
        "get", {"path": "schema/get", "id": "public.refs", "view": "profile"}
    )
    assert "frozen since the copy" in typed, typed


def test_schema_profile_of_a_core_relation_is_not_frozen(copied: Copied) -> None:
    body = _ok(copied.get(kind="schema", id="core.record", view="profile"))
    assert "frozen since the copy" not in body
    assert "Relation profile" in body
    # a copied core relation offers no JSONB row scan either
    assert 'view": "jsonb"' not in body and "view=jsonb" not in body, body


# ── review fixes (review-1) ─────────────────────────────────────────────


def test_schema_jsonb_scan_refused_on_core_without_a_row_query(
    copied: Copied,
) -> None:
    body, failed = copied.get(
        kind="schema", id="core.record", view="jsonb", column="data"
    )
    assert failed and "only the frozen public tables" in body
    assert not [
        s
        for s in copied.recording.statements
        if re.search(r"jsonb_object_keys|LOCK TABLE", s, re.IGNORECASE)
    ]


def test_schema_jsonb_scan_of_a_frozen_public_table_still_runs(
    copied: Copied,
) -> None:
    body = _ok(copied.get(kind="schema", id="refs", view="jsonb", column="meta"))
    assert body.startswith("frozen since the copy")
    assert "Top-level JSONB keys" in body


def test_schema_frozen_list_covers_the_copy_sources(copied: Copied) -> None:
    body = _ok(copied.get(kind="schema", id="ref_identifiers", view="profile"))
    assert body.startswith("frozen since the copy")


def test_handle_tick_disabled_kind_is_refused_before_find_records(
    copied: Copied, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.utils.inproc_context import TickContext, tick_context

    handler = copied.runtime.hub.handler_for("memory")
    find = Mock(side_effect=AssertionError("find_records reached"))
    monkeypatch.setattr(handler, "find_records", find)
    ctx = TickContext(disabled_kinds=(("memory", "write to the draft instead"),))
    with tick_context(ctx):
        body, failed = copied.get(
            kind="handle", q="saffron knowledge", args={"kind": "memory"}
        )
    assert failed and "disabled for this tick" in body
    find.assert_not_called()


@pytest.mark.parametrize("spelling", ["id", "q"])
def test_handle_number_gives_the_full_form_for_either_spelling(
    copied: Copied, spelling: str
) -> None:
    for n in (648264, 2097152):
        body = _ok(copied.get(kind="handle", **{spelling: str(n)}))
        assert f"{n} = {to_words(n)}" in body
        assert "clash check is not available" in body


def test_handle_switch_on_says_the_column_is_not_shown_here(
    copied: Copied, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(word_handle_session, "set_enabled", lambda on: "session")
    body = _ok(copied.put(kind="handle", text="on"))
    assert "do not show the 'word' column" in body


@pytest.mark.parametrize(
    "arguments",
    [
        {"path": "handle/get", "id": 648264},
        {"path": "schema/get"},
        {"path": "provenance/get", "id": DOI},
    ],
)
def test_typed_extent_is_refused_before_any_work(
    copied: Copied, arguments: dict[str, Any]
) -> None:
    text = str(copied.typed("get", {**arguments, "extent": "fisheye"}))
    assert "extent and ring do not apply" in text, text


def test_provenance_note_reaches_malformed_and_exists_reports(
    copied: Copied,
) -> None:
    malformed = _ok(copied.get(kind="provenance", id="10.12"))
    assert "paper is not on the new layout" in malformed, malformed
    exists = _ok(copied.get(kind="provenance", id="10.12/x", view="exists"))
    assert "paper is not on the new layout" in exists, exists


def test_provenance_cli_never_stamps_a_copied_database(
    copied: Copied, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    import argparse

    from precis.cli import provenance as cli
    from precis.ingest.provenance import ProvenanceResult
    from precis.store import Store as RealStore

    seen: dict[str, Any] = {}

    def fake_check(dois: list[str], **kw: Any) -> list[Any]:
        seen.update(kw)
        return [ProvenanceResult(doi=DOI, status="unknown")]

    store = copied.runtime.hub.store
    monkeypatch.setattr(RealStore, "connect", classmethod(lambda cls, dsn: store))
    monkeypatch.setattr(store, "close", Mock())
    monkeypatch.setattr("precis.ingest.provenance.check_dois", fake_check)
    out = tmp_path / "report.md"
    cli.run(
        argparse.Namespace(
            doi=[DOI],
            refs=None,
            mailto=None,
            database_url="postgresql://unused/x",
            view="default",
            max_workers=1,
            out=out,
        )
    )
    assert seen["store"] is None
    assert "paper is not on the new layout" in out.read_text(encoding="utf-8")


def test_schema_dotted_public_name_stays_one_name_on_an_uncopied_database(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    with store.tx() as conn:
        conn.execute('CREATE TABLE public."dotted.probe" (id integer)')
    try:
        body = runtime_with_store.dispatch(
            "get", {"kind": "schema", "id": "dotted.probe"}
        )
        assert "dotted.probe" in body and "No visible" not in body
    finally:
        with store.tx() as conn:
            conn.execute('DROP TABLE public."dotted.probe"')


# ── review fixes (review-2): row readability is an allow-list ───────────


def _row_scans(copied: Copied) -> list[str]:
    return [
        s
        for s in copied.recording.statements
        if re.search(r"jsonb_object_keys|LOCK TABLE", s, re.IGNORECASE)
    ]


@pytest.mark.parametrize(
    ("relation", "column"),
    [
        # each class the allow-list denies on a copied installation
        pytest.param("core.record", "data", id="core"),
        pytest.param("port.step", "id", id="port"),
        pytest.param("public.tool_calls", "arg_sample", id="public-operational"),
    ],
)
def test_schema_jsonb_scan_denied_outside_the_frozen_tables(
    copied: Copied, relation: str, column: str
) -> None:
    body, failed = copied.get(kind="schema", id=relation, view="jsonb", column=column)
    assert failed and "only the frozen public tables" in body, body
    assert not _row_scans(copied)
    profile = _ok(copied.get(kind="schema", id=relation, view="profile"))
    assert "view=jsonb" not in profile and 'view": "jsonb"' not in profile, profile
    assert "frozen since the copy" not in profile


def test_schema_jsonb_scan_denied_through_the_typed_tool(copied: Copied) -> None:
    text = str(
        copied.typed(
            "get",
            {
                "path": "schema/get",
                "id": "public.tool_calls",
                "view": "jsonb",
                "column": "arg_sample",
            },
        )
    )
    assert "only the frozen public tables" in text, text
    assert not _row_scans(copied)


@pytest.mark.parametrize("table", ["revisions", "chunk_events", "refs"])
def test_schema_frozen_note_names_no_destination(copied: Copied, table: str) -> None:
    # revisions and chunk_events stay in the source archive, not core
    body = _ok(copied.get(kind="schema", id=table, view="profile"))
    first = body.splitlines()[0]
    assert first == f"frozen since the copy: public.{table} is no longer written"
    assert "lives in core" not in body


@pytest.mark.parametrize(
    ("schema", "relname", "readable"),
    [
        ("core", "record", False),
        ("job", "run", False),
        ("port", "step", False),
        ("public", "tool_calls", False),
        ("public", "sessions", False),
        ("pg_catalog", "pg_class", False),
        ("public", "refs", True),
        ("public", "revisions", True),
    ],
)
def test_schema_row_readability_is_an_allow_list(
    schema: str, relname: str, readable: bool
) -> None:
    relation = {"schema": schema, "relname": relname}
    assert _rows_readable(_Ctx(list(COPIED_SCHEMAS), True), relation) is readable
    # an uncopied installation shows public only and keeps its old behaviour
    assert _rows_readable(_Ctx(["public"], False), relation) is True
