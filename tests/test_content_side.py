"""The side-channel seam: event lines on core and run attribution."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis import agentlog
from precis.content import side
from precis.testing.content import ACTOR, data_counts


@pytest.mark.db
def test_event_appends_one_line_through_a_connection_or_content(
    content_db: psycopg.Connection[Any],
) -> None:
    content = Content(content_db, actor=ACTOR)
    record = content.put("memory", title="subject")
    before = data_counts(content_db)["event"]
    first = side.event(content_db, record.id, "probe:one", {"n": 1}, actor=ACTOR)
    second = side.event(content, record.id, "probe:two", actor=ACTOR)
    assert second > first
    assert data_counts(content_db)["event"] == before + 2


@pytest.fixture
def touched(monkeypatch: pytest.MonkeyPatch) -> Mock:
    touch = Mock()
    monkeypatch.setattr(agentlog, "touch_from_env", touch)
    return touch


def test_attribute_run_without_a_run_does_nothing(
    monkeypatch: pytest.MonkeyPatch, touched: Mock
) -> None:
    monkeypatch.setattr(agentlog, "current_from_env", lambda: None)
    monkeypatch.setattr(
        api, "is_copied", Mock(side_effect=AssertionError("ledger read"))
    )
    assert not side.attribute_run(object(), records=[1], chunk_ids=[2])
    touched.assert_not_called()


@pytest.mark.parametrize(("copied", "credited"), [(True, False), (False, True)])
def test_attribute_run_is_a_no_op_on_a_copied_database(
    monkeypatch: pytest.MonkeyPatch, touched: Mock, copied: bool, credited: bool
) -> None:
    store = object()
    monkeypatch.setattr(agentlog, "current_from_env", lambda: 7)
    monkeypatch.setattr(api, "is_copied", lambda s: copied)
    assert side.attribute_run(store, records=[1], chunk_ids=[2, 3]) is credited
    if credited:
        touched.assert_called_once_with(store, chunk_ids=[2, 3])
    else:
        touched.assert_not_called()


def test_attribute_run_never_fails_on_an_unreadable_ledger(
    monkeypatch: pytest.MonkeyPatch, touched: Mock
) -> None:
    monkeypatch.setattr(agentlog, "current_from_env", lambda: 7)
    monkeypatch.setattr(api, "is_copied", Mock(side_effect=RuntimeError("denied")))
    assert not side.attribute_run(object(), chunk_ids=[2])
    touched.assert_not_called()
