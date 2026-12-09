"""Alert helpers for tests that need the alert row :func:`raise_alert` wrote.

:func:`precis.alerts.raise_alert` returns ``(None, is_new)`` when the alert
kind is stood down (the database was copied to the new layout and the old
alert tables are frozen): no row exists, so the id is honestly optional. A
test on the legacy schema expects a row; :func:`raise_alert_row` raises it
and fails loudly when none was written, so the id it returns is an ``int``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from precis import alerts

if TYPE_CHECKING:
    import psycopg

    from precis.store import Store


def raise_alert_row(
    store: Store,
    *,
    source: str,
    fingerprint: str,
    title: str,
    detail: str = "",
    severity: str = "warn",
    subject_ref_id: int | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> tuple[int, bool]:
    """:func:`precis.alerts.raise_alert` for a test that uses the row id.

    Same arguments and ``(alert_ref_id, is_new)`` return; raises
    ``AssertionError`` when the alert was stood down and wrote no row.
    """
    alert_id, is_new = alerts.raise_alert(
        store,
        source=source,
        fingerprint=fingerprint,
        title=title,
        detail=detail,
        severity=severity,
        subject_ref_id=subject_ref_id,
        extra_meta=extra_meta,
    )
    if alert_id is None:
        raise AssertionError(
            "raise_alert wrote no row: the alert kind is stood down "
            "(alerts.stood_down); this test needs the legacy alert tables"
        )
    return alert_id, is_new


def state_stamps(connection: psycopg.Connection[Any], record: int) -> dict[str, Any]:
    """A core record's state keys and the time each was last changed.

    Content reads state values only; a throttled sighting must not move
    the time either, which only this read shows.
    """
    rows = connection.execute(
        "SELECT key, updated_at FROM core.state WHERE record = %s", (record,)
    ).fetchall()
    return dict(rows)
