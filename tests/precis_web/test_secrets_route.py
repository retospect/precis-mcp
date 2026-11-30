"""Smoke tests for the /secrets vault editor route.

Fake-store route tests via the shared ``client`` fixture: the masked inventory
renders, the write-only set form wires through, and a blank submit is a no-op
(never touches the vault). The vault SQL itself is monkeypatched — the fake
store can't parse ``vault.list()`` — so these assert the *route wiring*, not the
crypto (covered by the vault unit tests). Previously the route was only exercised
by app-boot import.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, NoReturn

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis import secrets as vault


def test_secrets_page_renders_masked_inventory(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        vault,
        "list_secrets",
        lambda *, store: [
            {
                "name": "PRECIS_CORE_API_KEY",
                "hint": "sk-…9f2",
                "updated_at": datetime(2026, 7, 1, 12, 0, tzinfo=UTC),
            }
        ],
    )
    r = client.get("/secrets")
    assert r.status_code == 200
    assert "PRECIS_CORE_API_KEY" in r.text
    assert "sk-…9f2" in r.text  # masked hint shown, never a plaintext
    assert 'action="/secrets/set"' in r.text
    # Counts begin empty even beside an existing masked hint; no stored length claim.
    assert "data-secret-entry-count" in r.text
    assert "Entered: 0 chars · 0 lines" in r.text
    assert "not the saved value or its validity" in r.text
    assert "Anthropic API key for usage-billed API calls" in r.text
    assert "Claude Code subscription OAuth token for headless" in r.text


def test_secrets_set_writes_and_redirects(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        vault, "set_secret", lambda name, value, *, store: calls.append((name, value))
    )
    r = client.post(
        "/secrets/set",
        data={"name": "PRECIS_CORE_API_KEY", "value": "sk-secret"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/secrets"
    assert calls == [("PRECIS_CORE_API_KEY", "sk-secret")]


def test_secrets_set_blank_value_is_noop(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(
        vault, "set_secret", lambda name, value, *, store: calls.append((name, value))
    )
    # Write-only guard: a blank value must never round-trip an existing secret.
    r = client.post(
        "/secrets/set",
        data={"name": "PRECIS_CORE_API_KEY", "value": ""},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert calls == []


@pytest.mark.parametrize(
    ("name", "prefix", "expected", "supplied"),
    [
        (
            "ANTHROPIC_API_KEY",
            "sk-ant-oat",
            "Anthropic API key",
            "Claude Code subscription OAuth token",
        ),
        (
            "CLAUDE_CODE_OAUTH_TOKEN",
            "sk-ant-api",
            "Claude Code subscription OAuth token",
            "Anthropic API key",
        ),
        (
            "CLAUDE_CODE_OAUTH_TOKEN",
            "arbitrary",
            "Claude Code subscription OAuth token",
            "unrecognized or malformed credential",
        ),
    ],
)
def test_secrets_set_rejects_wrong_claude_credential(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    prefix: str,
    expected: str,
    supplied: str,
) -> None:
    from precis_web.routes import secrets

    class UnwritableStore:
        @property
        def pool(self) -> NoReturn:
            pytest.fail("invalid credentials must be rejected before opening the vault")

    monkeypatch.setattr(secrets, "get_store", lambda request: UnwritableStore())
    value = f"{prefix}-synthetic-sentinel"
    r = client.post("/secrets/set", data={"name": name, "value": value})
    assert r.status_code == 400
    assert f"{name} expects {expected}" in r.text
    assert f"Received: {supplied}" in r.text
    assert value not in r.text


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_secrets_multiline_is_write_only(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, newline: str
) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        vault, "set_secret", lambda name, value, *, store: calls.append((name, value))
    )
    value = newline.join(["BEGIN", "SYNTHETIC_PRIVATE_SENTINEL", "", "END", ""])
    response = client.post(
        "/secrets/set",
        data={"name": "TEST_SSH", "value": value},
        follow_redirects=False,
    )
    assert response.status_code == 303 and calls == [("TEST_SSH", value)]
    monkeypatch.setattr(
        vault,
        "list_secrets",
        lambda *, store: [{"name": "TEST_SSH", "hint": "masked", "updated_at": None}],
    )
    response = client.get("/secrets")
    assert '<textarea name="value"' in response.text
    assert 'x-bind:disabled="!multiline"' in response.text
    assert "SYNTHETIC_PRIVATE_SENTINEL" not in response.text
