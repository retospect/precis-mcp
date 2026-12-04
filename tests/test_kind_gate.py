"""Tests for :mod:`precis.kind_gate` + the banner integration.

Phase 4 of the cold-start token budget design
(``docs/backlog/mcp-cold-start-token-budget.md``). Covers:

- :func:`precis.kind_gate.parse_disabled` parsing of the env value.
- :class:`precis.kind_gate.Loadability` invariants.
- :func:`precis.kind_gate.gate` prohibition + resources_present.
- :func:`precis.kind_gate.loadability_from_exception` translation.
- :func:`precis.kind_gate.format_unavailable` banner rendering.
- :func:`precis.server._kinds_unavailable_line` integration via a
  fake hub carrying explicit :class:`Loadability` verdicts.
- ``PatentHandler`` convergence: env-trio reading happens inside the
  handler, deferred to first OPS-touching use (gr343391) — missing
  envs surface as ``Upstream`` with the conventional
  ``"patent: missing ..."`` shape, not at construction.
"""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import patch

import pytest

from precis.kind_gate import (
    Loadability,
    format_unavailable,
    gate,
    loadability_from_exception,
    parse_disabled,
)
from precis.protocol import KindSpec

# ---------------------------------------------------------------------------
# parse_disabled()
# ---------------------------------------------------------------------------


def test_parse_disabled_handles_none() -> None:
    assert parse_disabled(None) == frozenset()


def test_parse_disabled_handles_empty_string() -> None:
    assert parse_disabled("") == frozenset()


def test_parse_disabled_handles_single_kind() -> None:
    assert parse_disabled("patent") == frozenset({"patent"})


def test_parse_disabled_handles_multiple_kinds() -> None:
    assert parse_disabled("patent,web,youtube") == frozenset(
        {"patent", "web", "youtube"}
    )


def test_parse_disabled_tolerates_whitespace() -> None:
    assert parse_disabled(" patent ,  web  ") == frozenset({"patent", "web"})


def test_parse_disabled_dedupes() -> None:
    assert parse_disabled("patent,web,patent") == frozenset({"patent", "web"})


def test_parse_disabled_drops_empty_entries() -> None:
    assert parse_disabled("patent,,web,") == frozenset({"patent", "web"})


def test_parse_disabled_strips_inline_reason() -> None:
    """``kind:reason`` entries contribute only the kind to the keyset."""
    assert parse_disabled("tex:write into the bound draft") == frozenset({"tex"})
    assert parse_disabled("patent,tex:do X instead") == frozenset({"patent", "tex"})


# ---------------------------------------------------------------------------
# parse_disabled_reasons()
# ---------------------------------------------------------------------------


def test_parse_disabled_reasons_empty() -> None:
    from precis.kind_gate import parse_disabled_reasons

    assert parse_disabled_reasons(None) == {}
    assert parse_disabled_reasons("") == {}
    assert parse_disabled_reasons("patent,web") == {}  # no inline reasons


def test_parse_disabled_reasons_extracts_hint() -> None:
    from precis.kind_gate import parse_disabled_reasons

    assert parse_disabled_reasons('tex:use create {"path": "draft/put"} here') == {
        "tex": 'use create {"path": "draft/put"} here'
    }


def test_parse_disabled_reasons_keeps_colons_in_reason() -> None:
    """Only the first colon splits kind from reason; later colons stay."""
    from precis.kind_gate import parse_disabled_reasons

    assert parse_disabled_reasons("tex:see this: do that") == {
        "tex": "see this: do that"
    }


def test_gate_uses_inline_reason_when_present() -> None:
    """A supplied reason replaces the bare ``prohibited`` tag."""
    v = gate(
        _spec("tex"),
        disabled=frozenset({"tex"}),
        reasons={"tex": "write into the bound draft"},
    )
    assert v.loaded is False
    assert v.reason == "write into the bound draft"


def test_gate_falls_back_to_prohibited_without_reason() -> None:
    v = gate(_spec("tex"), disabled=frozenset({"tex"}), reasons={"other": "x"})
    assert v.loaded is False
    assert v.reason == "prohibited"


# ---------------------------------------------------------------------------
# Loadability invariants
# ---------------------------------------------------------------------------


def test_loadability_loaded_true_rejects_reason() -> None:
    with pytest.raises(ValueError, match="must not carry a reason"):
        Loadability(kind="foo", loaded=True, reason="oops")


def test_loadability_loaded_false_requires_reason() -> None:
    with pytest.raises(ValueError, match="must carry a non-empty reason"):
        Loadability(kind="foo", loaded=False, reason=None)


def test_loadability_loaded_true_no_reason() -> None:
    v = Loadability(kind="foo", loaded=True)
    assert v.loaded is True
    assert v.reason is None


def test_loadability_loaded_false_with_reason() -> None:
    v = Loadability(kind="foo", loaded=False, reason="prohibited")
    assert v.loaded is False
    assert v.reason == "prohibited"


# ---------------------------------------------------------------------------
# gate()
# ---------------------------------------------------------------------------


def _spec(kind: str, requires_env: tuple[str, ...] = ()) -> KindSpec:
    return KindSpec(
        kind=kind,
        title=kind.title(),
        description=f"{kind} kind for tests",
        requires_env=requires_env,
    )


def test_gate_passes_clean_spec() -> None:
    """No prohibition, no env requirements → loaded=True."""
    v = gate(_spec("foo"), disabled=frozenset())
    assert v.loaded is True
    assert v.reason is None


def test_gate_prohibits_listed_kind() -> None:
    v = gate(_spec("foo"), disabled=frozenset({"foo"}))
    assert v.loaded is False
    assert v.reason == "prohibited"


def test_gate_prohibition_wins_over_missing_envs() -> None:
    """Operator intent (prohibition) wins over resource availability."""
    v = gate(
        _spec("foo", requires_env=("FOO_KEY",)),
        disabled=frozenset({"foo"}),
    )
    assert v.loaded is False
    assert v.reason == "prohibited"


def test_gate_reports_single_missing_env() -> None:
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FOO_KEY", None)
        v = gate(_spec("foo", requires_env=("FOO_KEY",)), disabled=frozenset())
    assert v.loaded is False
    assert v.reason == "missing FOO_KEY"


def test_gate_reports_multiple_missing_envs() -> None:
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FOO_KEY", None)
        os.environ.pop("BAR_TOKEN", None)
        v = gate(
            _spec("foo", requires_env=("FOO_KEY", "BAR_TOKEN")),
            disabled=frozenset(),
        )
    assert v.loaded is False
    assert v.reason == "missing FOO_KEY, BAR_TOKEN"


def test_gate_treats_empty_env_value_as_missing() -> None:
    """``FOO_KEY=`` (set but empty) counts as missing — pydantic-
    settings does the same, and `os.environ.get(name)` returning
    ``''`` is the canonical "not configured" signal.
    """
    with patch.dict(os.environ, {"FOO_KEY": ""}, clear=False):
        v = gate(_spec("foo", requires_env=("FOO_KEY",)), disabled=frozenset())
    assert v.loaded is False
    assert v.reason == "missing FOO_KEY"


def test_gate_passes_when_envs_present() -> None:
    with patch.dict(os.environ, {"FOO_KEY": "x", "BAR_TOKEN": "y"}, clear=False):
        v = gate(
            _spec("foo", requires_env=("FOO_KEY", "BAR_TOKEN")),
            disabled=frozenset(),
        )
    assert v.loaded is True


# ---------------------------------------------------------------------------
# loadability_from_exception()
# ---------------------------------------------------------------------------


def test_loadability_from_exception_strips_kind_prefix() -> None:
    """InitError convention: ``"<kind>: <reason>"``. The kind prefix
    is redundant on the banner (the entry is already keyed by kind).
    """
    exc = RuntimeError("paper: store required")
    v = loadability_from_exception(_spec("paper"), exc)
    assert v.loaded is False
    assert v.reason == "store required"


def test_loadability_from_exception_keeps_non_prefixed_message() -> None:
    """A plain message without the kind-prefix passes through verbatim."""
    exc = ImportError("No module named 'sympy'")
    v = loadability_from_exception(_spec("calc"), exc)
    assert v.loaded is False
    assert v.reason == "No module named 'sympy'"


def test_loadability_from_exception_truncates_long_message() -> None:
    """Banner lines stay readable; long messages truncate to 60 chars."""
    very_long = "x" * 200
    exc = RuntimeError(very_long)
    v = loadability_from_exception(_spec("foo"), exc)
    assert v.reason is not None
    assert len(v.reason) <= 60
    assert v.reason.endswith("...")


def test_loadability_from_exception_falls_back_to_type_name() -> None:
    """An exception with an empty message still produces a useful
    reason via the type name."""
    exc = ValueError()
    v = loadability_from_exception(_spec("foo"), exc)
    assert v.reason == "ValueError"


# ---------------------------------------------------------------------------
# format_unavailable()
# ---------------------------------------------------------------------------


def test_format_unavailable_empty_when_all_loaded() -> None:
    """Every recorded verdict is loaded=True → no banner line."""
    verdicts = {
        "paper": Loadability("paper", True),
        "memory": Loadability("memory", True),
    }
    assert format_unavailable(verdicts) == ""


def test_format_unavailable_single_entry() -> None:
    verdicts = {"patent": Loadability("patent", False, "prohibited")}
    assert format_unavailable(verdicts) == "Kinds unavailable: patent (prohibited)."


def test_format_unavailable_sorts_alphabetically() -> None:
    """Stable ordering across boots so the banner doesn't churn."""
    verdicts = {
        "patent": Loadability("patent", False, "prohibited"),
        "math": Loadability("math", False, "missing WOLFRAM_APP_ID"),
        "paper": Loadability("paper", True),
    }
    out = format_unavailable(verdicts)
    assert (
        out == "Kinds unavailable: math (missing WOLFRAM_APP_ID), patent (prohibited)."
    )


def test_format_unavailable_omits_loaded_entries() -> None:
    verdicts = {
        "paper": Loadability("paper", True),
        "patent": Loadability("patent", False, "prohibited"),
    }
    assert "paper" not in format_unavailable(verdicts)
    assert "patent" in format_unavailable(verdicts)


# ---------------------------------------------------------------------------
# server integration: _kinds_unavailable_line
# ---------------------------------------------------------------------------


def _runtime_with_loadabilities(verdicts: dict[str, Loadability]):
    """PrecisRuntime with a fake hub carrying explicit verdicts.

    The runtime's PrecisConfig is constructed with no overrides so
    no env vars leak in.
    """
    from typing import cast

    from precis.config import PrecisConfig
    from precis.dispatch import Hub
    from precis.runtime import PrecisRuntime

    class _FakeHub:
        kinds: set[str] = set()

        def __init__(self, loadabilities: dict[str, Loadability]) -> None:
            self.loadabilities = loadabilities

    return PrecisRuntime(
        config=PrecisConfig(),
        hub=cast(Hub, _FakeHub(verdicts)),
    )


def test_server_kinds_unavailable_line_renders_verdicts() -> None:
    from precis.server import _kinds_unavailable_line

    rt = _runtime_with_loadabilities(
        {
            "patent": Loadability("patent", False, "prohibited"),
            "math": Loadability("math", False, "missing WOLFRAM_APP_ID"),
        }
    )
    out = _kinds_unavailable_line(rt)
    assert (
        out == "Kinds unavailable: math (missing WOLFRAM_APP_ID), patent (prohibited)."
    )


def test_server_kinds_unavailable_line_empty_for_clean_boot() -> None:
    from precis.server import _kinds_unavailable_line

    rt = _runtime_with_loadabilities({"paper": Loadability("paper", True)})
    assert _kinds_unavailable_line(rt) == ""


def test_build_instructions_includes_unavailable_line_when_relevant() -> None:
    """End-to-end: when the hub has at least one False verdict,
    the cold-start banner carries the Kinds unavailable: line.
    """
    from precis import server

    rt = _runtime_with_loadabilities(
        {
            "patent": Loadability("patent", False, "prohibited"),
        }
    )
    out = server._build_instructions(rt)
    assert "Kinds unavailable: patent (prohibited)." in out


def test_build_instructions_omits_unavailable_line_when_clean() -> None:
    """End-to-end: when every recorded verdict is loaded=True, the
    banner stays lean — no extra line, no extra bytes.
    """
    from precis import server

    rt = _runtime_with_loadabilities({"paper": Loadability("paper", True)})
    out = server._build_instructions(rt)
    assert "Kinds unavailable" not in out


# ---------------------------------------------------------------------------
# Patent convergence: env-trio reading moved into PatentHandler.__init__
# ---------------------------------------------------------------------------


def test_patent_handler_defers_missing_env_check_to_first_use() -> None:
    """Convergence: with no explicit ops/raw_root and no env vars,
    ``PatentHandler.__init__`` no longer probes credentials at all —
    that's deferred to first OPS-touching use (gr343391), so a
    vault/DB hiccup during construction can't escape past
    ``dispatch._try``. Construction succeeds; the conventional
    ``"patent: missing ..."`` message surfaces as ``Upstream`` from
    the ``ops`` property on first real use. (The kind_gate would
    normally skip registration before we reach here in production;
    this test exercises the handler's own defense-in-depth check.)
    """
    from precis.dispatch import Hub
    from precis.errors import Upstream
    from precis.handlers.patent import PatentHandler

    # A hub with a non-None store so the earlier "store required"
    # check passes; we want to land on the env-trio check.
    class _FakeStore:
        pass

    fake_store: Any = _FakeStore()
    hub = Hub(store=fake_store)

    with patch.dict(os.environ, {}, clear=False):
        for env in (
            "EPO_OPS_CLIENT_KEY",
            "EPO_OPS_CLIENT_SECRET",
            "PRECIS_PATENT_RAW_ROOT",
        ):
            os.environ.pop(env, None)
        handler = PatentHandler(hub=hub)  # construction never raises now
        with pytest.raises(Upstream, match="patent: missing"):
            _ = handler.ops


def test_patent_handler_test_path_unaffected_by_env() -> None:
    """The test path (explicit ops= and raw_root= kwargs) continues
    to construct without touching env vars, so existing fixtures
    in test_patent_handler.py keep working.
    """
    from pathlib import Path

    from precis.dispatch import Hub
    from precis.handlers.patent import PatentHandler

    class _FakeStore:
        pass

    class _FakeOps:
        pass

    fake_store: Any = _FakeStore()
    hub = Hub(store=fake_store)

    with patch.dict(os.environ, {}, clear=False):
        for env in (
            "EPO_OPS_CLIENT_KEY",
            "EPO_OPS_CLIENT_SECRET",
            "PRECIS_PATENT_RAW_ROOT",
        ):
            os.environ.pop(env, None)
        # Even with the env unset, explicit kwargs skip the env path.
        # _FakeOps is an empty identity placeholder (only ops is-not-None
        # matters here, never a real OPS call) — not a genuine
        # OpsClientProto implementation, so cast() would misrepresent it.
        h = PatentHandler(
            hub=hub,
            ops=_FakeOps(),  # type: ignore[arg-type]
            raw_root=Path("/tmp/patent-raw"),
        )
        assert h.ops is not None  # constructed without env
        assert h.raw_root == Path("/tmp/patent-raw")


def test_requires_secret_gates_on_resolver(monkeypatch) -> None:
    """A kind gated on ``requires_secret`` is hidden when the secret resolves
    nowhere (env/vault/file) and loads once it resolves — the vault-aware
    parallel of ``requires_env``."""
    from precis import secrets as _secrets
    from precis.kind_gate import gate
    from precis.protocol import KindSpec

    _secrets.bind_store(None)
    _secrets.invalidate()
    monkeypatch.delenv("VAULT_ONLY_SECRET", raising=False)
    spec = KindSpec(
        kind="x", title="X", description="d", requires_secret=("VAULT_ONLY_SECRET",)
    )
    verdict = gate(spec, disabled=frozenset())
    assert verdict.loaded is False
    assert "missing secret VAULT_ONLY_SECRET" in (verdict.reason or "")

    monkeypatch.setenv("VAULT_ONLY_SECRET", "resolved")
    assert gate(spec, disabled=frozenset()).loaded is True


# ---------------------------------------------------------------------------
# requires_setting: DB-resident settings gate (docs/backlog/db-resident-settings.md
# slice 3), parallel to requires_secret above.
# ---------------------------------------------------------------------------


def test_requires_setting_gates_on_unregistered_key(monkeypatch) -> None:
    """An unregistered / absent setting key gates the kind off with the
    'missing setting: <key>' reason (no DB tier for an unregistered key —
    see precis.settings module docstring)."""
    from precis import settings as _settings
    from precis.kind_gate import gate
    from precis.protocol import KindSpec

    _settings.bind_store(None)
    _settings.invalidate()
    monkeypatch.delenv("SOME_UNREGISTERED_SETTING_KEY", raising=False)
    spec = KindSpec(
        kind="x",
        title="X",
        description="d",
        requires_setting=("some.unregistered.setting.key",),
    )
    verdict = gate(spec, disabled=frozenset())
    assert verdict.loaded is False
    assert verdict.reason == "missing setting: some.unregistered.setting.key"


def test_requires_setting_resolves_via_env_fallback(monkeypatch) -> None:
    """A registered key with no DB row still resolves through its
    registry env var — the fallback tier that keeps behaviour unchanged on
    hosts that already set the env var."""
    from precis import settings as _settings
    from precis.kind_gate import gate
    from precis.protocol import KindSpec

    _settings.bind_store(None)
    _settings.invalidate()
    _settings.register(
        _settings.SettingSpec(
            key="test.gate.str_flag",
            type="str",
            env_var="TEST_GATE_STR_FLAG",
            default=None,
            doc="test-only key for the requires_setting gate test.",
        )
    )
    spec = KindSpec(
        kind="y", title="Y", description="d", requires_setting=("test.gate.str_flag",)
    )
    monkeypatch.delenv("TEST_GATE_STR_FLAG", raising=False)
    assert gate(spec, disabled=frozenset()).loaded is False

    monkeypatch.setenv("TEST_GATE_STR_FLAG", "x")
    assert gate(spec, disabled=frozenset()).loaded is True


def test_requires_setting_bool_false_gates_off() -> None:
    """A bool-typed key resolving False (compiled default here) gates the
    kind off — an enable flag set false must not count as 'set'."""
    from precis import settings as _settings
    from precis.kind_gate import gate
    from precis.protocol import KindSpec

    _settings.bind_store(None)
    _settings.invalidate()
    _settings.register(
        _settings.SettingSpec(
            key="test.gate.bool_flag",
            type="bool",
            env_var=None,
            default=False,
            doc="test-only bool key for the requires_setting gate test.",
        )
    )
    spec = KindSpec(
        kind="z",
        title="Z",
        description="d",
        requires_setting=("test.gate.bool_flag",),
    )
    verdict = gate(spec, disabled=frozenset())
    assert verdict.loaded is False
    assert verdict.reason == "missing setting: test.gate.bool_flag"
