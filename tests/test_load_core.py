"""``precis load`` on a copied database (me692970).

The old content tables are frozen once the kinds move, so the view must read
only the live ledgers (``claude_quota_snapshot``, ``host_heartbeat``,
``host_heartbeat_log``, ``external_rate_limits``) and, with ``--record``,
write only ``external_rate_limits``: every old Store door fails the test and
the old content tables are renamed away for its transaction. The write set is
read back from ``pg_stat_xact_user_tables``.
"""

from __future__ import annotations

import argparse
import json
import os
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest

from precis.cli import load as load_cli
from precis.load import view
from precis.load.agy import AgyProbe
from precis.load.claude import ClaudeProbe
from precis.load.codex import CodexProbe
from precis.load.devin import DevinProbe
from precis.load.kimi import KimiProbe
from precis.store import Store

pytestmark = pytest.mark.db

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")
POOLS = ("llm:claude-sub:5h", "llm:claude-sub:7d", "llm:codex:weekly")


class _Shared:
    """The fixture store, with a ``close`` the command may call safely."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def close(self) -> None:
        return None


def _writes(conn: psycopg.Connection[Any]) -> dict[str, int]:
    rows = conn.execute(
        "SELECT schemaname || '.' || relname, n_tup_ins + n_tup_upd + n_tup_del "
        "FROM pg_stat_xact_user_tables"
    ).fetchall()
    return {str(name): int(n) for name, n in rows}


@pytest.fixture
def copied(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> psycopg.Connection[Any]:
    now = datetime.now(UTC)
    for key in POOLS:
        content_db.execute(
            "INSERT INTO external_rate_limits (provider, capacity, refill_per_sec, "
            "tokens, \"class\", unit) VALUES (%s, 1, 1.0, 1, 'llm-api', 'percent') "
            "ON CONFLICT (provider) DO NOTHING",
            (key,),
        )
    snapshot = {
        "windows": {
            "five_hour": {
                "used_percentage": 40.0,
                "resets_at": (now + timedelta(hours=2)).isoformat(),
            },
            "seven_day": {
                "used_percentage": 20.0,
                "resets_at": (now + timedelta(days=4)).isoformat(),
            },
        }
    }
    store.record_claude_quota(scope="unified", data=snapshot, conn=content_db)
    content_db.execute(
        "INSERT INTO host_heartbeat (host, ts, load1, load5, load15, meta) "
        "VALUES ('mac1', now(), 2.5, 1.0, 0.5, %s::jsonb)",
        (json.dumps({"mem_used_pct": 61.0, "slices_running": 3}),),
    )
    content_db.execute(
        "INSERT INTO host_heartbeat_log (host, ts, serving_running, serving_queued, "
        "serving_kv_usage) VALUES ('gpu1', now(), 4, 1, 0.5)"
    )
    # A Codex rollout with a weekly limit, for the Codex probe.
    reset = int((now + timedelta(days=3)).timestamp())
    rollout = tmp_path / "sessions" / "2026" / "12" / "09" / "rollout-x.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": now.isoformat(),
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": 12.0,
                            "window_minutes": 10080,
                            "resets_at": reset,
                        },
                        "secondary": None,
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    shared = _Shared(store)
    monkeypatch.setattr(load_cli, "_open_store", lambda url: shared)
    monkeypatch.setattr(
        view,
        "default_probes",
        lambda s: [
            ClaudeProbe(s),
            CodexProbe(tmp_path),
            AgyProbe(which=lambda _: None),
            KimiProbe(),
            DevinProbe(),
        ],
    )
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    for name in (
        "tx",
        "get_ref",
        "insert_ref",
        "stamp_ref_meta",
        "retire_ref",
        "add_tag",
        "remove_tag",
        "add_link",
        "tags_for",
    ):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(
            insert_chunks=Mock(side_effect=AssertionError("old chunks")),
            list_chunks_for_ref=Mock(side_effect=AssertionError("old chunks")),
        ),
    )
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    return content_db


def _args(
    *, json: bool = False, record: bool = False, live: bool = False
) -> argparse.Namespace:
    return argparse.Namespace(
        json=json,
        record=record,
        live=live,
        include_all=False,
        billing=None,
        database_url=None,
    )


def test_load_prints_every_source_and_writes_nothing(
    copied: psycopg.Connection[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    before = _writes(copied)
    load_cli.run(_args())
    out = capsys.readouterr().out
    assert _writes(copied) == before
    # Default: the cached ledger only, no probe runs. No overlay is seeded
    # in this database, so the raw pools print under the banner.
    assert "MODEL AVAILABILITY" in out and "LIVE PROBES" not in out
    assert "showing raw pools" in out and "llm:codex:weekly" in out
    assert "gpu1" in out and "running   4" in out
    assert "mac1" in out and "slices   3" in out
    load_cli.run(_args(live=True))
    out = capsys.readouterr().out
    assert _writes(copied) == before
    probes = out.split("LIVE PROBES")[1]
    assert "claude  5h" in probes and "left  60%" in probes
    assert "codex   week" in probes and "left  88%" in probes
    assert "unknown (agy-not-found)" in probes
    assert "unknown (plan figure only in the Kimi TUI /usage (me848843))" in probes
    raw = next(x for x in out.splitlines() if x.startswith("llm:codex:weekly"))
    assert " 88% " in raw and "fresh" in raw
    assert "RECORDED" not in out


def test_record_writes_only_external_rate_limits(
    copied: psycopg.Connection[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    before = _writes(copied)
    pools_before = copied.execute(
        "SELECT count(*) FROM external_rate_limits"
    ).fetchone()
    load_cli.run(_args(json=True, record=True))
    data = json.loads(capsys.readouterr().out)
    after = _writes(copied)
    changed = {t for t in after if after[t] != before.get(t, 0)}
    assert changed == {"public.external_rate_limits"}
    assert {r["key"]: r["outcome"] for r in data["recorded"]} == {
        "llm:claude-sub:5h": "recorded",
        "llm:claude-sub:7d": "recorded",
        "llm:codex:weekly": "recorded",
    }
    used = dict(
        copied.execute(
            "SELECT provider, used_reported FROM external_rate_limits ORDER BY provider"
        ).fetchall()
    )
    assert float(used["llm:claude-sub:5h"]) == 40.0
    assert float(used["llm:codex:weekly"]) == 12.0
    # agy has no pool row: it is neither created nor recorded.
    pools_after = copied.execute("SELECT count(*) FROM external_rate_limits").fetchone()
    assert pools_before == pools_after
    # A second run re-reports the same measurements: never an error.
    load_cli.run(_args(json=True, record=True))
    second = json.loads(capsys.readouterr().out)
    assert {r["outcome"] for r in second["recorded"]} <= {
        "recorded",
        "ignored: older report",
    }


def test_record_preserves_newer_ledger_report_against_touched_older_and_undated_rollouts(
    copied: psycopg.Connection[Any],
    store: Store,
    tmp_path: Path,
) -> None:
    """Finding 3 against real Postgres: an 11:00 ledger row is not overwritten
    by a 09:00 rollout event touched at 12:00 or by an undated rollout event."""
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    nine_am = now - timedelta(hours=3)
    eleven_am = now - timedelta(hours=1)
    reset = int((now + timedelta(days=3)).timestamp())
    copied.execute(
        "UPDATE external_rate_limits SET used_reported = 45.0, "
        "remaining_reported = 55.0, limit_reported = 100.0, "
        "source = 'provider', reported_at = %s WHERE provider = 'llm:codex:weekly'",
        (eleven_am,),
    )
    home = tmp_path / "codex_ordering"
    rollout = home / "sessions" / "2026" / "12" / "09" / "rollout-old.jsonl"
    rollout.parent.mkdir(parents=True)

    # Case A: 09:00 token_count event whose file mtime is bumped to 12:00.
    rollout.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": nine_am.isoformat(),
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": 12.0,
                            "window_minutes": 10080,
                            "resets_at": reset,
                        },
                        "secondary": None,
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(rollout, (now.timestamp(), now.timestamp()))
    data = view.collect(store, now=now, probes=[CodexProbe(home)])
    done = view.record(store, data).recorded
    assert [(r.key, r.outcome, r.failed) for r in done] == [
        ("llm:codex:weekly", "ignored: older report", False)
    ]
    row = copied.execute(
        "SELECT used_reported, reported_at FROM external_rate_limits "
        "WHERE provider = 'llm:codex:weekly'"
    ).fetchone()
    assert row is not None
    assert float(row[0]) == 45.0 and row[1] == eleven_am

    # Case B: undated token_count event whose file mtime is 12:00.
    rollout.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": 12.0,
                            "window_minutes": 10080,
                            "resets_at": reset,
                        },
                        "secondary": None,
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(rollout, (now.timestamp(), now.timestamp()))
    data = view.collect(store, now=now, probes=[CodexProbe(home)])
    done = view.record(store, data).recorded
    assert [(r.key, r.outcome, r.failed) for r in done] == [
        ("llm:codex:weekly", "skipped: undated reading", False)
    ]
    row = copied.execute(
        "SELECT used_reported, reported_at FROM external_rate_limits "
        "WHERE provider = 'llm:codex:weekly'"
    ).fetchone()
    assert row is not None
    assert float(row[0]) == 45.0 and row[1] == eleven_am
