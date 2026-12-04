"""scripts/hooks/guard-prod-write.py — PROD-write warnings for both MCP call forms."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_HOOK = (
    Path(__file__).resolve().parents[1] / "scripts" / "hooks" / "guard-prod-write.py"
)


def _hook() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_prod_write", _HOOK)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def prod_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRECIS_DATABASE_URL", raising=False)


def test_create_gripe_put_is_silent() -> None:
    assert _hook().evaluate("mcp__precis__create", {"path": "gripe/put"}) is None


def test_create_memory_edit_warns() -> None:
    reason = _hook().evaluate("mcp__precis__create", {"path": "memory/edit"})
    assert reason is not None
    assert "create(path='memory/edit')" in reason
    assert "**PROD**" in reason


def test_destroy_warns() -> None:
    reason = _hook().evaluate("mcp__precis__destroy", {"path": "memory/delete"})
    assert reason is not None
    assert "destroy(path='memory/delete')" in reason


def test_create_without_path_warns() -> None:
    reason = _hook().evaluate("mcp__precis__create", {})
    assert reason is not None
    assert "missing or malformed path" in reason


@pytest.mark.parametrize("path", ["memory", "/put", "memory/", None, 7])
def test_create_malformed_path_warns(path: object) -> None:
    assert _hook().evaluate("mcp__precis__create", {"path": path}) is not None


@pytest.mark.parametrize("kind", ["markdown", "plaintext", "tex"])
def test_create_file_kinds_are_silent(kind: str) -> None:
    assert _hook().evaluate("mcp__precis__create", {"path": f"{kind}/put"}) is None


@pytest.mark.parametrize("kind", ["markdown", "plaintext", "tex"])
def test_destroy_file_kinds_are_silent(kind: str) -> None:
    assert _hook().evaluate("mcp__precis__destroy", {"path": f"{kind}/delete"}) is None


def test_create_link_is_unwarned() -> None:
    assert _hook().evaluate("mcp__precis__create", {"path": "memory/link"}) is None


@pytest.mark.parametrize("path", ["memory/get", "memory/unknown"])
def test_create_unrecognised_verb_warns(path: str) -> None:
    assert _hook().evaluate("mcp__precis__create", {"path": path}) is not None


def test_legacy_put_behaves_as_before() -> None:
    evaluate = _hook().evaluate
    assert evaluate("mcp__precis__put", {"kind": "gripe"}) is None
    assert evaluate("mcp__precis__put", {"kind": "markdown"}) is None
    assert evaluate("mcp__precis__link", {"kind": "memory"}) is None
    reason = evaluate("mcp__precis__put", {"kind": "memory"})
    assert reason is not None
    # The hook names a legacy-tool call the way the caller spelled it; the
    # f-string keeps that old-form text out of the call-form rewrite.
    assert f"{'put'}(kind={'memory'!r})" in reason


def test_dev_dsn_silences_both_call_forms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_DATABASE_URL", "postgres://localhost/precis_test")
    evaluate = _hook().evaluate
    assert evaluate("mcp__precis__create", {"path": "memory/edit"}) is None
    assert evaluate("mcp__precis__put", {"kind": "memory"}) is None
