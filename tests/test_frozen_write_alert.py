"""``frozen_write`` (gr8888550): a write the database refused raises an alert,
one per table and logger, from the first logged occurrence."""

from __future__ import annotations

import json
from typing import Any

from precis import alert_ids
from precis.workers.health_digest import _frozen_write_checks, check_fingerprint

_DENIED = "permission denied for table refs"


def _log(
    store: Any,
    *,
    logger: str,
    message: str,
    error_msg: str | None = None,
    level: str = "WARNING",
    age_min: int = 1,
    host: str = "test-host",
) -> None:
    payload = (
        json.dumps({"error_class": "InsufficientPrivilege", "error_msg": error_msg})
        if error_msg
        else None
    )
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (ts, host, process, pass, level, logger, "
            "message, payload) VALUES (now() - make_interval(mins => %s), %s, "
            "'precis-worker', NULL, %s, %s, %s, %s::jsonb)",
            (age_min, host, level, logger, message, payload),
        )
        conn.commit()


def _checks(store: Any) -> list[Any]:
    with store.pool.connection() as conn:
        return _frozen_write_checks(conn)


def test_one_refused_write_is_a_finding_per_table_and_logger(store: Any) -> None:
    hb = "precis.workers.heartbeat"
    _log(
        store,
        logger=hb,
        message="heartbeat: local-llm advertise failed",
        error_msg=_DENIED,
    )
    _log(store, logger=hb, message="again", error_msg=_DENIED, host="other-host")
    _log(store, logger="precis.cli.x", message=f"failed: {_DENIED} (x)", level="ERROR")
    _log(store, logger=hb, message="unrelated warning")
    found = [c for c in _checks(store) if c.is_finding]
    assert sorted(check_fingerprint(c) for c in found) == [
        "frozen_write/refs/precis.cli.x",
        f"frozen_write/refs/{hb}",
    ]
    by_fp = {check_fingerprint(c): c for c in found}
    detail = by_fp[f"frozen_write/refs/{hb}"].detail
    assert "2 write(s) to table refs" in detail
    assert "other-host, test-host" in detail
    for c in found:
        rule = alert_ids.resolve("watchdog:infra", check_fingerprint(c))
        assert rule is not None
        assert rule.id == "watchdog:infra/frozen_write/{table}/{logger}"


def test_no_refused_write_is_ok_and_old_ones_age_out(store: Any) -> None:
    _log(
        store,
        logger="precis.workers.heartbeat",
        message="x",
        error_msg=_DENIED,
        age_min=180,
    )
    checks = _checks(store)
    assert [c.status for c in checks] == ["ok"]
    assert check_fingerprint(checks[0]) == "frozen_write"
