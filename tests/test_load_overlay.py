"""The model-availability display overlay: pure parser, adapter and named record (me8892396)."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.load.overlay import (
    FORBIDDEN_AUTHORITY_KEYS,
    OVERLAY_ALIAS,
    BenchmarkScore,
    adapt_coordinator_offerings,
    default_overlay_payload,
    load_overlay_safe,
    parse_overlay_json,
)
from precis.load.overlay_store import read_overlay, seed_overlay
from precis.testing.content import ACTOR


def _entry(**over: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "label": "Opus",
        "provider": "claude",
        "model": "claude-opus-5-5",
        "effort": None,
        "cleverness_rank": 3,
        "billing": "subscription",
        "pools": ["llm:claude-sub:5h", "llm:claude-sub:7d"],
    }
    entry.update(over)
    return entry


def _doc(offerings: dict[str, Any], **root: Any) -> str:
    return json.dumps({"version": 1, "offerings": offerings, **root})


KEY = "claude-opus-5-5@claude_p/claude-sub"


# --- pure parser -----------------------------------------------------------


def test_valid_payload_sorts_by_rank_then_key() -> None:
    raw = _doc(
        {
            KEY: _entry(),
            "b-model@local/local": _entry(
                model="b-model", cleverness_rank=1, billing="local", pools=[]
            ),
            "a-model@local/local": _entry(
                model="a-model", cleverness_rank=1, billing="local", pools=[]
            ),
        }
    )
    overlay = parse_overlay_json(raw)
    assert overlay.error is None and overlay.version == 1
    assert [o.key for o in overlay.offerings] == [
        "a-model@local/local",
        "b-model@local/local",
        KEY,
    ]
    opus = overlay.offerings[2]
    assert opus.pools == ("llm:claude-sub:5h", "llm:claude-sub:7d")
    assert opus.context_window is None
    assert opus.coding is None and opus.reasoning is None


def test_null_benchmarks_and_context_are_kept_null_never_zero() -> None:
    raw = _doc(
        {
            KEY: _entry(
                context_window=None,
                benchmarks={
                    "coding": {"score": None, "bench": "swe-bench", "scale": "pct"},
                    "reasoning": {"score": 71, "bench": "gpqa", "version": "d"},
                },
            )
        }
    )
    (opus,) = parse_overlay_json(raw).offerings
    assert opus.context_window is None
    assert opus.coding == BenchmarkScore(score=None, bench="swe-bench", scale="pct")
    assert opus.reasoning is not None and opus.reasoning.score == 71.0
    assert isinstance(opus.reasoning.score, float)


@pytest.mark.parametrize(
    ("entry", "needle"),
    [
        (_entry(billing="prepaid"), "billing"),
        (_entry(cleverness_rank=0), "cleverness_rank"),
        (_entry(cleverness_rank=True), "cleverness_rank"),
        (_entry(cleverness_rank=2.0), "cleverness_rank"),
        (_entry(pools=["claude-sub:5h"]), "llm:<account>:<window>"),
        (_entry(pools=[]), "subscription"),
        (_entry(pools=["llm:a:b", "llm:a:b"]), "repeats"),
        (_entry(context_window=0), "context_window"),
        (_entry(model="claude-sonnet-5-5"), "key's model"),
        (
            _entry(benchmarks={"coding": {"score": True, "bench": "x"}}),
            "score",
        ),
        (
            _entry(benchmarks={"coding": {"score": "1e999", "bench": "x"}}),
            "score",
        ),
    ],
)
def test_invalid_entries_are_refused(entry: dict[str, Any], needle: str) -> None:
    with pytest.raises(ValueError, match=needle.replace("(", r"\(")):
        parse_overlay_json(_doc({KEY: entry}))


def test_additive_display_metadata_does_not_change_the_report() -> None:
    score = {"bench": "x", "score": 17}
    original = _entry(benchmarks={"coding": score})
    extended = _entry(
        colour="red",
        benchmarks={"coding": {**score, "url": "example"}, "future": {"score": 80}},
    )
    raw = _doc({KEY: extended}, metadata={"revision": 2})
    assert parse_overlay_json(raw) == parse_overlay_json(_doc({KEY: original}))


def test_non_finite_benchmark_is_refused() -> None:
    raw = _doc({KEY: _entry(benchmarks={"coding": {"score": 1, "bench": "x"}})})
    raw = raw.replace('"score": 1', '"score": Infinity')
    with pytest.raises(ValueError, match="finite"):
        parse_overlay_json(raw)


def test_bad_keys_and_versions_are_refused() -> None:
    with pytest.raises(ValueError, match="model@adapter"):
        parse_overlay_json(_doc({"claude-opus-5-5": _entry()}))
    with pytest.raises(ValueError, match="version"):
        parse_overlay_json(json.dumps({"version": 2, "offerings": {}}))
    with pytest.raises(ValueError, match="version"):
        parse_overlay_json(json.dumps({"version": True, "offerings": {}}))
    with pytest.raises(ValueError, match="object keyed"):
        parse_overlay_json(json.dumps({"version": 1, "offerings": []}))


@pytest.mark.parametrize("key", sorted(FORBIDDEN_AUTHORITY_KEYS))
def test_authority_keys_are_refused_at_root_and_entry(key: str) -> None:
    with pytest.raises(ValueError, match=key):
        parse_overlay_json(_doc({}, **{key: 1}))
    with pytest.raises(ValueError, match=key):
        parse_overlay_json(_doc({KEY: _entry(**{key: 1})}))


@pytest.mark.parametrize("key", sorted(FORBIDDEN_AUTHORITY_KEYS))
def test_authority_keys_in_nested_metadata_fail_closed(key: str) -> None:
    policy = {key: 1}
    for raw in (
        _doc({}, metadata=[policy]),
        _doc({KEY: _entry(metadata={"extra": policy})}),
        _doc({KEY: _entry(benchmarks=policy)}),
        _doc({KEY: _entry(benchmarks={"coding": {"bench": "x", **policy}})}),
    ):
        result = load_overlay_safe(raw)
        assert not result.offerings and result.error and key in result.error


# --- fail-closed wrapper ---------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        (None, "overlay missing"),
        ("   ", "overlay missing"),
        ("{not json", "not JSON"),
        (_doc({KEY: _entry(billing="prepaid")}), "billing"),
        ("[1, 2]", "JSON object"),
    ],
)
def test_load_overlay_safe_fails_closed(raw: str | None, needle: str) -> None:
    overlay = load_overlay_safe(raw)
    assert overlay.offerings == ()
    assert overlay.error is not None and needle in overlay.error
    assert OVERLAY_ALIAS in overlay.error


# --- coordinator adapter ---------------------------------------------------


def test_adapter_reads_identity_and_drops_policy() -> None:
    data = {
        "version": 1,
        "ladders": [["a@x"]],
        "pools": {"llm:codex:weekly": {"reserve_pct": 10}},
        "offerings": [
            {
                "id": "gpt-6.2-sol@codex",
                "cli": "codex",
                "model": "gpt-6.2-sol",
                "aliases": ["sol"],
                "evidence": "gpt-6.2-sol",
                "class": "openai",
                "pool": "llm:codex:weekly",
                "lane_classes": ["fix"],
                "roles": ["build"],
                "effort": "",
                "use_pct": 2.0,
                "max_live": 1,
            }
        ],
    }
    out = adapt_coordinator_offerings(data)
    assert out == {
        "gpt-6.2-sol@codex": {
            "provider": "codex",
            "model": "gpt-6.2-sol",
            "effort": None,
            "pools": ("llm:codex:weekly",),
            "aliases": ("sol",),
            "evidence": "gpt-6.2-sol",
            "vendor_class": "openai",
        }
    }
    with pytest.raises(ValueError, match="version"):
        adapt_coordinator_offerings({"version": 2, "offerings": []})


# --- default seed ----------------------------------------------------------


def test_default_payload_round_trips_with_split_agy_pools() -> None:
    overlay = parse_overlay_json(json.dumps(default_overlay_payload()))
    assert overlay.error is None
    ranks = [o.cleverness_rank for o in overlay.offerings]
    assert ranks == sorted(ranks) and len(set(ranks)) == len(ranks)
    first = overlay.offerings[0]
    assert first.label.startswith("Astra") and first.effort == "xhigh"
    agy = {o.model: o.pools for o in overlay.offerings if o.provider == "agy"}
    assert agy["gemini-4-neon-high"] == ("llm:agy:gemini5h", "llm:agy:geminiweekly")
    assert agy["claude-opus-5-5-high"] == ("llm:agy:3p5h", "llm:agy:3pweekly")
    for o in overlay.offerings:
        assert o.coding is not None and o.coding.bench == "terminal-bench"
        assert o.reasoning is not None and o.reasoning.bench == "hle-diamond"
    by_key = {o.key: o for o in overlay.offerings}
    assert by_key["gpt-6.3-astra@codex_exec/codex/xhigh"].coding is not None
    assert by_key["gpt-6.3-astra@codex_exec/codex/xhigh"].coding.score == 68.2
    assert by_key["claude-fable-5-2@claude_p/claude-sub"].reasoning is not None
    assert by_key["claude-fable-5-2@claude_p/claude-sub"].reasoning.score == 72.4
    assert by_key["kimi@kimi_tree/kimi"].label == "Kimi K3.1 Pro"
    assert by_key["kimi@kimi_tree/kimi"].group == "code"
    assert "kimi-k3-1-pro-highspeed@kimi_tree/kimi" not in by_key
    assert by_key["gpt-6.3-astra@codex_exec/codex/xhigh"].group == "plan"
    assert by_key["gemini-4-carbon@agy/agy"].group == "exec"
    assert "deepseek-v4-1-flash-1214-max@devin_tree/devin" in by_key
    assert "nemotron-3-5-super-high@devin_tree/devin" in by_key
    assert "nemotron-3-5-lightning-high@devin_tree/devin" in by_key
    billing = {o.billing for o in overlay.offerings}
    assert billing == {"subscription", "free", "local", "metered"}
    devin = {o.model: o for o in overlay.offerings if o.provider == "devin"}
    assert devin["swe-2-1-max"].billing == "free"
    assert devin["swe-2-1-max"].pools == ("llm:devin:sessions",)
    assert devin["swe-2-1-max"].context_window == 262_144
    assert devin["claude-fable-5-2-max"].billing == "metered"
    assert devin["claude-fable-5-2-max"].pools == ("llm:devin:acu",)
    assert devin["claude-fable-5-2-max"].context_window == 1_000_000
    assert devin["claude-fable-5-2-max"].vendor_class == "claude"
    assert devin["claude-fable-5-2-max"].price_label == "$8/$40 per 1M"
    assert devin["claude-sonnet-5-5-high"].vendor_class == "claude"
    assert devin["gpt-6-3-astra-xhigh"].vendor_class == "openai"
    assert devin["gpt-6-3-astra-xhigh"].context_window == 1_050_000
    assert devin["adaptive"].context_window is None


def test_overlay_module_imports_no_store_psycopg_web_or_llm() -> None:
    code = (
        "import json, sys\n"
        "import precis.load.overlay\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    names = json.loads(out.stdout)
    roots = ("precis.store", "psycopg", "precis_web", "precis.utils.llm")
    assert [n for n in names if n.startswith(roots)] == []


# --- named record ----------------------------------------------------------


def _named_rows(conn: psycopg.Connection[Any]) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT record FROM core.alias WHERE scheme = 'config' "
        "AND value = 'model-availability'"
    ).fetchall()


@pytest.mark.db
def test_seed_then_read_round_trips(content_db: psycopg.Connection[Any]) -> None:
    rid = seed_overlay(content_db, actor=ACTOR)
    overlay = read_overlay(content_db)
    assert overlay.error is None, overlay.error
    assert len(overlay.offerings) == len(default_overlay_payload()["offerings"])
    row = content_db.execute(
        "SELECT type, title, data FROM core.record WHERE id = %s", (rid,)
    ).fetchone()
    assert row is not None and row[0] == "memory"
    assert row[1] == "Model availability display overlay"
    assert not row[2]


@pytest.mark.db
def test_reseed_edits_in_place(content_db: psycopg.Connection[Any]) -> None:
    first = seed_overlay(content_db, actor=ACTOR)
    payload = default_overlay_payload()
    payload["offerings"] = dict(list(payload["offerings"].items())[:2])
    second = seed_overlay(content_db, payload, actor=ACTOR)
    assert second == first
    assert _named_rows(content_db) == [(first,)]
    assert len(read_overlay(content_db).offerings) == 2


@pytest.mark.db
def test_seed_refuses_invalid_payload(content_db: psycopg.Connection[Any]) -> None:
    payload = default_overlay_payload()
    payload["ladders"] = []
    with pytest.raises(ValueError, match="ladders"):
        seed_overlay(content_db, payload, actor=ACTOR)
    assert _named_rows(content_db) == []


@pytest.mark.db
def test_read_follows_replacement(content_db: psycopg.Connection[Any]) -> None:
    old = seed_overlay(content_db, actor=ACTOR)
    payload = default_overlay_payload()
    payload["offerings"] = dict(list(payload["offerings"].items())[:1])
    content = Content(content_db, actor=ACTOR)
    new = content.put("memory", title="successor", text=json.dumps(payload)).id
    content.retire(old, replaced_by=new)
    overlay = read_overlay(content_db)
    assert overlay.error is None, overlay.error
    assert len(overlay.offerings) == 1


@pytest.mark.db
def test_read_fails_closed_on_missing_and_corrupt(
    content_db: psycopg.Connection[Any],
) -> None:
    missing = read_overlay(content_db)
    assert missing.offerings == () and missing.error is not None
    assert "missing" in missing.error
    rid = seed_overlay(content_db, actor=ACTOR)
    Content(content_db, actor=ACTOR).edit(rid, text="{broken")
    broken = read_overlay(content_db)
    assert broken.offerings == () and broken.error is not None
    assert "not JSON" in broken.error


def test_read_fails_closed_without_a_database() -> None:
    overlay = read_overlay(object())
    assert overlay.offerings == () and overlay.error is not None
    assert "unreadable" in overlay.error


@pytest.mark.db
def test_read_through_a_store_fails_closed_when_unseeded(store: Any) -> None:
    overlay = read_overlay(store)
    assert overlay.offerings == () and overlay.error is not None


def test_adapt_coordinator_rejects_scalar_string_for_pools_or_aliases() -> None:
    with pytest.raises(ValueError, match="pools"):
        adapt_coordinator_offerings(
            {"version": 1, "offerings": [{"id": "x@cli", "pools": "llm:a:5h"}]}
        )
    with pytest.raises(ValueError, match="aliases"):
        adapt_coordinator_offerings(
            {"version": 1, "offerings": [{"id": "x@cli", "aliases": "sonnet"}]}
        )
