"""The per-host ``quota_probe`` job and its DB-free probe core (me8892397).

Covers: the probe core imports no store, psycopg or web module; the
manifest passes ``check_manifest`` with ``tool:agy`` / ``tool:codex`` needs;
params are strict; the job refuses a wrong host, principal or account and a
missing grant before probing, stops on cancel and on a grant lost before the
write; Codex 5h + weekly and the four agy windows land in the ledger; no
credential or raw stdout reaches meta, results, chunks or logs. Real PG for
the ledger.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg import sql

from precis.load import agy
from precis.load.agy import AgyProbe
from precis.load.codex import CodexProbe
from precis.load.collect import PROBE_RAISED, collect_probe_readings
from precis.load.readings import WindowReading
from precis.utils.llm.accounts import list_pools
from precis.workers.job_types import get_job_type
from precis.workers.job_types import quota_probe as qp

HOST = "probe-host-a"
PRINCIPAL = "install"
SECRET = "sk-live-0123456789abcdef"
NOW = datetime.now(UTC).replace(microsecond=0)
CORE = (
    "precis.load.readings",
    "precis.load.agy",
    "precis.load.codex",
    "precis.load.pools",
    "precis.load.collect",
)
LEDGER = (
    "llm:codex:5h",
    "llm:codex:weekly",
    "llm:agy:geminiweekly",
    "llm:agy:gemini5h",
    "llm:agy:3pweekly",
    "llm:agy:3p5h",
)


# ── the DB-free core ────────────────────────────────────────────────────


def _imported(modules: tuple[str, ...], extra_path: str | None = None) -> list[str]:
    code = (
        "import importlib, json, sys\n"
        f"for m in {list(modules)!r}: importlib.import_module(m)\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    env = dict(os.environ)
    if extra_path:
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (extra_path, env.get("PYTHONPATH")) if p
        )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env=env,
    )
    return json.loads(out.stdout)


def _forbidden(names: list[str]) -> list[str]:
    roots = ("precis.store", "psycopg", "precis_web", "precis.utils.llm")
    return [n for n in names if n.startswith(roots)]


def test_probe_core_imports_no_store_psycopg_or_web() -> None:
    names = _imported(CORE)
    assert _forbidden(names) == []
    first_party = {n for n in names if n.split(".")[0] == "precis"}
    assert first_party == {"precis", "precis.load", *CORE}


def test_manifest_passes_check_manifest_with_tool_needs() -> None:
    testing = pytest.importorskip("mcp_dispatch_jobs.testing")
    testing.check_manifest("precis.load.manifest")
    from precis.load import manifest

    keys = {
        c.name: [k for n in c.needs for k in n.keys()]  # noqa: SIM118
        for c in manifest.CAPABILITIES
    }
    assert keys == {
        "quota_probe_agy": ["tool:agy"],
        "quota_probe_codex": ["tool:codex"],
        "quota_probe_kimi": ["tool:kimi"],
    }
    assert all(c.params == qp.PARAMS_SCHEMA for c in manifest.CAPABILITIES)
    assert _forbidden(_imported(("precis.load.manifest",))) == []


def test_collect_returns_json_safe_utc_readings(tmp_path: Path) -> None:
    class Boom:
        vendor = "agy"

        def read(self, now: datetime) -> list[WindowReading]:
            raise RuntimeError(SECRET)

    out = collect_probe_readings(
        ["codex", "agy"],
        now=NOW,
        probes={"codex": CodexProbe(_codex_home(tmp_path)), "agy": Boom()},
    )
    text = json.dumps(out, allow_nan=False)
    assert SECRET not in text
    assert [(r["window"], r["percent_left"]) for r in out] == [
        ("5h", 70.0),
        ("week", 88.0),
        ("?", None),
    ]
    assert out[2]["reason"] == PROBE_RAISED
    assert out[0]["measured_at"].endswith("+00:00")
    with pytest.raises(ValueError):
        collect_probe_readings(["claude"], now=NOW, probes={})


# ── fixtures ────────────────────────────────────────────────────────────


def _codex_home(root: Path) -> Path:
    path = root / "codex" / "sessions" / "2026" / "12" / "09" / "rollout-x.jsonl"
    path.parent.mkdir(parents=True)
    at = (NOW - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    limits = {
        "primary": {
            "used_percent": 30.0,
            "window_minutes": 300,
            "resets_at": int((NOW + timedelta(hours=3)).timestamp()),
        },
        "secondary": {
            "used_percent": 12.0,
            "window_minutes": 10080,
            "resets_at": int((NOW + timedelta(days=4)).timestamp()),
        },
    }
    event = {
        "timestamp": at,
        "type": "event_msg",
        "payload": {"type": "token_count", "rate_limits": limits},
    }
    path.write_text(json.dumps(event) + "\n", encoding="utf-8")
    return root / "codex"


def _agy_stdout(*, poison: bool = False) -> bytes:
    reset = (NOW + timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    buckets: list[Any] = [
        {"id": bid, "window": w, "remaining_fraction": 0.6, "reset_time": reset}
        for bid, w in agy.BUCKETS.items()
    ]
    if poison:  # one bucket carries a secret where a number belongs
        buckets[3] = {"id": "3p-5h", "window": "5h", "remaining_fraction": SECRET}
    doc = {"command": {"data": {"groups": [{"name": SECRET, "buckets": buckets}]}}}
    return json.dumps(doc).encode()


@pytest.fixture
def probes(tmp_path: Path) -> dict[str, Any]:
    exe = tmp_path / "bin" / "agy"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)

    def run(argv: list[str], **kw: Any) -> tuple[int, bytes]:
        assert SECRET not in json.dumps(kw["env"])
        return 0, _agy_stdout(poison=True)

    return {
        "codex": CodexProbe(_codex_home(tmp_path)),
        "agy": AgyProbe(run, lambda _: str(exe)),
    }


@pytest.fixture
def restore_ledger(store: Any) -> Iterator[None]:
    with store.pool.connection() as conn:
        cursor = conn.execute(
            "SELECT * FROM external_rate_limits WHERE provider = ANY(%s)",
            (list(LEDGER),),
        )
        rows = cursor.fetchall()
        assert cursor.description is not None
        columns = [c.name for c in cursor.description]
    yield
    assignments = sql.SQL(", ").join(
        sql.SQL("{} = %s").format(sql.Identifier(c)) for c in columns
    )
    statement = sql.SQL(
        "UPDATE external_rate_limits SET {} WHERE provider = %s"
    ).format(assignments)
    with store.pool.connection() as conn:
        for row in rows:
            conn.execute(statement, (*row, row[columns.index("provider")]))


def _grant(store: Any, **entry: Any) -> None:
    body = {
        "principal": PRINCIPAL,
        "accounts": {"codex": "codex", "agy": "agy"},
        **entry,
    }
    store.set_setting(qp.GRANTS_KEY, json.dumps({HOST: body}))


def _params(**over: Any) -> dict[str, Any]:
    return {
        "vendors": ["codex", "agy"],
        "account_map": {"codex": "codex", "agy": "agy"},
        "expected_host": HOST,
        "grant_principal": PRINCIPAL,
        **over,
    }


class _Ctx(SimpleNamespace):
    def __init__(self, store: Any, params: Any, cancel: list[bool] | None = None):
        calls: dict[str, list[Any]] = {
            "failure": [],
            "status": [],
            "meta": [],
            "chunk": [],
            "result": [],
        }
        flags = iter(cancel or [])
        super().__init__(
            store=store,
            meta={"params": params},
            calls=calls,
            record_failure=lambda msg, **kw: calls["failure"].append(msg),
            set_status=calls["status"].append,
            set_meta=lambda **kw: calls["meta"].append(kw),
            append_chunk=lambda kind, text: calls["chunk"].append((kind, text)),
            is_cancel_requested=lambda: next(flags, False),
            result=lambda type, **kw: calls["result"].append((type, kw)),
        )


def _dispatch(ctx: _Ctx, probes: dict[str, Any], **kw: Any) -> None:
    kw.setdefault("here", lambda: HOST)
    qp._dispatch(ctx, qp.SPEC, probes=probes, now=NOW, **kw)


# ── registration and params ─────────────────────────────────────────────


def test_registered_as_a_job_inproc_dispatch_type() -> None:
    spec = get_job_type("quota_probe")
    assert spec is qp.SPEC
    assert spec.compatible_executors == frozenset({"job_inproc"})
    assert spec.dispatch is not None and spec.refuse_params is not None


@pytest.mark.parametrize(
    "bad",
    [
        {"vendors": []},
        {"vendors": ["claude"]},
        {"vendors": ["codex", "codex"]},
        {"vendors": "codex"},
        {"account_map": {"codex": "codex"}},
        {"account_map": {"codex": "codex", "agy": "AGY!"}},
        {"account_map": {"codex": "codex", "agy": "agy", "kimi": "kimi"}},
        {"expected_host": ""},
        {"grant_principal": 7},
        {"extra": 1},
    ],
)
def test_params_are_strict(bad: dict[str, Any]) -> None:
    from precis.errors import BadInput

    params = _params(**bad)
    assert qp.capture(params) is None
    with pytest.raises(BadInput):
        qp._refuse_params(params)
    assert qp.capture(_params()) is not None


# ── authority ───────────────────────────────────────────────────────────


@pytest.mark.usefixtures("restore_ledger")
@pytest.mark.parametrize(
    ("setup", "params", "here", "code"),
    [
        (None, {}, "probe-host-b", "wrong-host"),
        ("none", {}, HOST, "no-grant"),
        ("garbage", {}, HOST, "no-grant"),
        ({"principal": "user:rs"}, {}, HOST, "wrong-principal"),
        ({"accounts": {"codex": "codex-b", "agy": "agy"}}, {}, HOST, "wrong-account"),
        (
            None,
            {"account_map": {"codex": "codex-b", "agy": "agy"}},
            HOST,
            "wrong-account",
        ),
        (None, {"vendors": "codex"}, HOST, "bad-params"),
    ],
)
def test_refused_before_any_probe_runs(
    store: Any, setup: Any, params: dict[str, Any], here: str, code: str
) -> None:
    if setup == "none":
        store.set_setting(qp.GRANTS_KEY, "{}")
    elif setup == "garbage":
        store.set_setting(qp.GRANTS_KEY, "not json")
    else:
        _grant(store, **(setup or {}))

    class Untouchable:
        vendor = "codex"

        def read(self, now: datetime) -> list[WindowReading]:
            raise AssertionError("probe ran before the grant check")

    before = list_pools(store)
    ctx = _Ctx(store, _params(**params))
    _dispatch(ctx, {"codex": Untouchable(), "agy": Untouchable()}, here=lambda: here)
    assert ctx.calls["failure"] == [f"quota_probe: refused ({code})"]
    assert ctx.calls["result"] == [] and ctx.calls["meta"] == []
    assert list_pools(store) == before


@pytest.mark.usefixtures("restore_ledger")
@pytest.mark.parametrize("cancel", [[True], [False, True]], ids=["before", "after"])
def test_cancel_before_probing_or_before_writing_writes_nothing(
    store: Any, probes: dict[str, Any], cancel: list[bool]
) -> None:
    _grant(store)
    before = list_pools(store)
    ctx = _Ctx(store, _params(), cancel=cancel)
    _dispatch(ctx, probes)
    assert ctx.calls["status"] == ["cancelled"]
    assert ctx.calls["failure"] == [] and ctx.calls["result"] == []
    assert list_pools(store) == before


@pytest.mark.usefixtures("restore_ledger")
def test_grant_lost_between_probe_and_write_writes_nothing(
    store: Any, probes: dict[str, Any]
) -> None:
    _grant(store)
    before = list_pools(store)

    class Revoking:
        vendor = "codex"

        def read(self, now: datetime) -> list[WindowReading]:
            store.set_setting(qp.GRANTS_KEY, "{}")
            return probes["codex"].read(now)

    ctx = _Ctx(store, _params(vendors=["codex"], account_map={"codex": "codex"}))
    _dispatch(ctx, {"codex": Revoking()})
    assert ctx.calls["failure"] == ["quota_probe: grant lost (no-grant)"]
    assert list_pools(store) == before


# ── persistence and leakage ─────────────────────────────────────────────


@pytest.mark.usefixtures("restore_ledger")
def test_codex_and_agy_windows_land_in_their_pools(
    store: Any,
    probes: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    _grant(store)
    ctx = _Ctx(store, _params())
    _dispatch(ctx, probes)
    assert ctx.calls["failure"] == []
    assert ctx.calls["result"] == []  # job_inproc standalone runs never call ctx.result
    result = ctx.calls["meta"][0]["quota_probe"]
    assert result["host"] == HOST
    assert ctx.calls["chunk"] == [
        ("job_summary", f"quota_probe on {HOST}: 5 recorded, 1 skipped")
    ]
    assert sorted(result["recorded"]) == sorted(
        [
            "llm:codex:5h",
            "llm:codex:weekly",
            "llm:agy:geminiweekly",
            "llm:agy:gemini5h",
            "llm:agy:3pweekly",
        ]
    )
    assert result["skipped"] == [
        {"vendor": "agy", "window": "3p-5h", "reason": "no-reading"}
    ]
    pools = {p.provider: p for p in list_pools(store)}
    assert pools["llm:codex:5h"].used_reported == 30
    assert pools["llm:codex:weekly"].used_reported == 12
    assert pools["llm:codex:weekly"].reported_at == NOW - timedelta(minutes=5)
    for key in ("llm:agy:geminiweekly", "llm:agy:gemini5h", "llm:agy:3pweekly"):
        assert pools[key].used_reported == pytest.approx(40.0)
        assert pools[key].reported_at == NOW
    assert pools["llm:agy:3p5h"].reported_at is None
    # Nothing the probe saw verbatim leaves the job.
    staged = json.dumps([ctx.calls, caplog.text], default=str)
    assert SECRET not in staged
    # A replay of the same readings is ignored, not re-stamped.
    again = _Ctx(store, _params())
    _dispatch(again, probes)
    assert again.calls["meta"][0]["quota_probe"]["recorded"] == []
    assert again.calls["result"] == []


@pytest.mark.usefixtures("restore_ledger")
def test_a_granted_account_name_redirects_the_pool_key(
    store: Any, probes: dict[str, Any]
) -> None:
    """Another host's codex login writes under its own account; with no pool
    row for that account nothing is created."""
    _grant(store, accounts={"codex": "codex-b"})
    ctx = _Ctx(store, _params(vendors=["codex"], account_map={"codex": "codex-b"}))
    before = list_pools(store)
    _dispatch(ctx, probes)
    assert ctx.calls["result"] == []
    data = ctx.calls["meta"][0]["quota_probe"]
    assert data["recorded"] == []
    assert {s["reason"] for s in data["skipped"]} == {"not-recorded"}
    assert list_pools(store) == before


@pytest.mark.usefixtures("restore_ledger")
def test_persist_ignores_malformed_timestamps(store: Any) -> None:
    req = qp.capture(_params(vendors=["codex"], account_map={"codex": "codex"}))
    assert req is not None
    recorded, skipped = qp.persist(
        store,
        req,
        [
            {
                "vendor": "codex",
                "window": "5h",
                "percent_left": 50.0,
                "resets_at": "not-a-timestamp",
                "measured_at": "not-a-timestamp",
                "source": "codex rollout",
                "reason": None,
            }
        ],
    )
    assert recorded == []
    assert skipped == [{"vendor": "codex", "window": "5h", "reason": "undated"}]
