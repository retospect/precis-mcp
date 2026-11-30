"""Smoke tests for the /settings editor route (:mod:`precis_web.routes.settings`).

Fake-store route tests via the shared ``client`` fixture, mirroring
``test_secrets_route.py``/``test_budget_route.py``'s shape. Unlike the
resolver-layer tests in ``tests/test_settings.py``, the shared
``FakeStore``'s ``pool.connection()`` doesn't parse SQL (every read is a
no-op empty cursor) — so wherever a test needs a write to be visible to a
following read, ``precis.settings.{set_setting,clear_setting,list_settings}``
are monkeypatched onto a small in-memory dict standing in for
``app_settings``. That asserts the *route wiring* (refusal / validation /
redirect / re-render), not the SQL — covered by ``tests/test_settings.py``.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from markupsafe import escape

from precis import settings as psettings
from precis.key_memory import instructions
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.users import hash_password
from precis_web.app import create_app
from precis_web.config import WebConfig


def test_settings_page_renders_registry(client: TestClient) -> None:
    """No monkeypatching needed: the real resolver against the FakeStore's
    empty-cursor pool degrades cleanly to compiled defaults."""
    r = client.get("/settings")
    assert r.status_code == 200
    for key in psettings.REGISTRY:
        assert key in r.text
    assert 'action="/settings/set"' in r.text


def test_settings_set_unregistered_key_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(
        psettings, "set_setting", lambda key, value, *, store: calls.append(key)
    )
    r = client.post(
        "/settings/set",
        data={"key": "not.a.registered.key", "value": "x"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=unregistered" in r.headers["location"]
    assert calls == []


def test_settings_set_validates_type(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(
        psettings, "set_setting", lambda key, value, *, store: calls.append(key)
    )
    r = client.post(
        "/settings/set",
        data={"key": "budget.hourly_usd", "value": "not-a-float"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "not+a+valid+float" in r.headers["location"]
    assert calls == []  # rejected before the write


def test_settings_set_recorded_value_resolves_at_db_layer_on_next_get(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    db: dict[str, str] = {}

    def _set(key: str, value: object, *, store: Any) -> None:
        db[key] = str(value)

    def _list(*, store: Any) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for key in sorted(psettings.REGISTRY):
            entry = psettings.REGISTRY[key]
            if key in db:
                rows.append(
                    {
                        "key": key,
                        "value": db[key],
                        "layer": "db",
                        "type": entry.type,
                        "doc": entry.doc,
                        "env_var": entry.env_var,
                        "updated_at": None,
                        "updated_by": None,
                    }
                )
            else:
                rows.append(
                    {
                        "key": key,
                        "value": entry.default,
                        "layer": "default",
                        "type": entry.type,
                        "doc": entry.doc,
                        "env_var": entry.env_var,
                        "updated_at": None,
                        "updated_by": None,
                    }
                )
        return rows

    monkeypatch.setattr(psettings, "set_setting", _set)
    monkeypatch.setattr(psettings, "list_settings", _list)

    r = client.post(
        "/settings/set",
        data={"key": "budget.hourly_usd", "value": "7.5"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/settings"
    assert db["budget.hourly_usd"] == "7.5"

    page = client.get("/settings")
    assert page.status_code == 200
    assert "7.5" in page.text


def test_settings_clear_reverts(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        psettings, "clear_setting", lambda key, *, store: calls.append(key)
    )
    r = client.post(
        "/settings/clear", data={"key": "budget.hourly_usd"}, follow_redirects=False
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/settings"
    assert calls == ["budget.hourly_usd"]


_GATE_KEY = "trust.gate.min_independent_seeds"


def test_settings_set_ruling_gated_key_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr593140: a trust-gate write is a method ruling — it must carry
    reason + motivating_ref, which only the audited CLI door takes."""
    calls: list[Any] = []
    monkeypatch.setattr(
        psettings, "set_setting", lambda key, value, *, store: calls.append(key)
    )
    r = client.post(
        "/settings/set",
        data={"key": _GATE_KEY, "value": "3"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "ruling-gated" in r.headers["location"]
    assert calls == []


def test_settings_clear_ruling_gated_key_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        psettings, "clear_setting", lambda key, *, store: calls.append(key)
    )
    r = client.post("/settings/clear", data={"key": _GATE_KEY}, follow_redirects=False)
    assert r.status_code == 303
    assert "ruling-gated" in r.headers["location"]
    assert calls == []


def _revision(html: str) -> str:
    match = re.search(r'name="revision" value="([a-f0-9]{64})"', html)
    assert match is not None
    return match[1]


def test_key_memory_requires_an_authenticated_account(client: TestClient) -> None:
    assert 'id="key-memory"' not in client.get("/settings").text
    assert (
        client.post("/settings/key-memory", data={"revision": "guess"}).status_code
        == 403
    )


def test_key_memory_edits_shared_body_and_restores_history(
    store: Store, runtime_with_store: PrecisRuntime
) -> None:
    alice = store.create_web_user(
        login="alice", abbrev="al", password=hash_password("pw")
    )
    bob = store.create_web_user(login="bob", abbrev="bo", password=hash_password("pw"))
    assert alice.key_memory_id is not None
    assert bob.key_memory_id is not None
    app = create_app(
        runtime=runtime_with_store,
        web_config=WebConfig(corpus_dir=None, auth_required=True),
    )
    route = "/settings/key-memory"
    with TestClient(app) as client:
        client.auth = ("alice", "pw")
        page = client.get("/settings")
        assert page.headers["cache-control"] == "no-store"
        assert escape(instructions(alice)) in page.text
        assert f"me{bob.key_memory_id}" not in page.text
        saved = client.post(
            route,
            data={
                "revision": _revision(page.text),
                "text": "Keep <notes> concise.\r\n\r\nUse UTC.",
                "ref_id": str(bob.key_memory_id),
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        args = {"kind": "memory", "id": alice.key_memory_id}
        body, failed = runtime_with_store.dispatch_with_status("get", args)
        assert not failed and "Keep <notes> concise.\n\nUse UTC." in body
        assert not store.events_for(bob.key_memory_id, event="body_replaced")
        history = store.events_for(alice.key_memory_id, event="body_replaced")
        assert len(history) == 1
        assert history[0].source == "user:al"
        assert history[0].payload["old_text"] is None

        page = client.get("/settings")
        assert "Keep &lt;notes&gt; concise." in page.text
        _, failed = runtime_with_store.dispatch_with_status(
            "edit", {**args, "mode": "replace", "text": "A new external edit."}
        )
        assert not failed
        stale = client.post(
            route, data={"revision": _revision(page.text), "text": "Stale"}
        )
        assert stale.status_code == 409
        assert "A new external edit." in stale.text
        assert "agent" in stale.text

        foreign = client.post(
            route,
            data={
                "revision": _revision(stale.text),
                "restore": str(history[0].event_id),
            },
            auth=("bob", "pw"),
        )
        assert foreign.status_code == 404
        restored = client.post(
            route,
            data={
                "revision": _revision(stale.text),
                "restore": str(history[0].event_id),
            },
        )
        assert restored.status_code == 200
        assert re.search(r'name="text"[^>]*>\s*</textarea>', restored.text)
        latest = store.events_for(alice.key_memory_id, event="body_replaced")[0]
        assert latest.source == "user:al"
        assert latest.payload["new_text"] == ""
