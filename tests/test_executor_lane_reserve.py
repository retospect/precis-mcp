"""Worker pool limits and explicit per-host reservations."""

from __future__ import annotations

import pytest

from precis.store import Store
from precis.workers.executors._common import (
    _EXECUTOR_CAP_KEY_PREFIX,
    _RESERVE_KEY_PREFIX,
)


def test_only_configured_types_reserve_capacity(store: Store) -> None:
    from precis.workers.executors._common import executor_lane_limits

    with store.pool.connection() as conn:
        assert executor_lane_limits(conn, "ssh_node", host="h1") == (8, {})
    store.set_setting("claim.executor_cap.ssh_node", "3")
    store.set_setting("claim.reserve.ssh_node", '{"factory_run":1}')
    store.set_setting("claim.reserve.ssh_node.h1", "{}")
    with store.pool.connection() as conn:
        assert executor_lane_limits(conn, "ssh_node", host="h1") == (3, {})
        assert executor_lane_limits(conn, "ssh_node", host="h2") == (
            3,
            {"factory_run": 1},
        )


def test_malformed_override_warning_names_the_key_it_came_from(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    """The host-suffixed read falls back to the unsuffixed key, so a
    malformed value can come from EITHER — the warning must name the key
    that actually supplied it, not the suffix the caller passed."""
    import logging

    from precis.workers.executors._common import executor_lane_limits

    keys = [
        f"{_EXECUTOR_CAP_KEY_PREFIX}ssh_node",
        f"{_EXECUTOR_CAP_KEY_PREFIX}ssh_node.h1",
        f"{_RESERVE_KEY_PREFIX}ssh_node",
        f"{_RESERVE_KEY_PREFIX}ssh_node.h1",
    ]
    try:
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES (%s, 'bogus'), "
                "(%s, 'not-json') ON CONFLICT (key) DO UPDATE "
                "SET value = EXCLUDED.value",
                (keys[0], keys[2]),
            )
            conn.commit()
            with caplog.at_level(logging.WARNING):
                executor_lane_limits(conn, "ssh_node", host="h1")
            assert f"{keys[0]}='bogus'" in caplog.text
            assert f"{keys[2]}='not-json'" in caplog.text
            assert "ssh_node.h1" not in caplog.text
            # The suffixed keys win once present — and are named when
            # they are the malformed source.
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES (%s, 'host-bogus'), "
                "(%s, 'also-not-json') ON CONFLICT (key) DO UPDATE "
                "SET value = EXCLUDED.value",
                (keys[1], keys[3]),
            )
            conn.commit()
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                executor_lane_limits(conn, "ssh_node", host="h1")
            assert f"{keys[1]}='host-bogus'" in caplog.text
            assert f"{keys[3]}='also-not-json'" in caplog.text
    finally:
        with store.pool.connection() as conn:
            conn.execute("DELETE FROM app_state WHERE key = ANY(%s)", (keys,))
            conn.commit()
