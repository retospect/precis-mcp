"""Host heartbeat CRUD against the ``host_heartbeat`` table.

Mixin on :class:`precis.store.Store`. Backs the per-host liveness +
sensor snapshot the web Status tab renders (CPU temperature, load
average, last-seen). Migration ``0017_host_heartbeat.sql`` defines
the table as latest-snapshot-per-host (``host`` primary key); the
reporter (``precis heartbeat``) UPSERTs.

Helpers:

- :meth:`record_heartbeat` — UPSERT one host's snapshot into
  ``host_heartbeat``.
- :meth:`record_nas_attestation` — UPDATE-only per-process NAS attestation.
- :meth:`recent_heartbeats` — read all snapshots, ordered by host.
  Used by db-backed tests and any future ``precis status`` CLI; the
  web layer reads the same table via raw SQL so its fake-store tests
  need no method.
- :meth:`record_heartbeat_history` / :meth:`heartbeat_history` — the
  append-only time-series companion (``host_heartbeat_log``, migration
  0113): one narrow row per beat, pruned to a retention window in the
  same transaction, read back as hourly per-host rollups by
  ``precis stats --utilization``.
- :meth:`heartbeat_mem_peak_pct` — one host's peak ``mem_used_pct``
  over the retained window, the machine memory view's host-level
  "at peak" (gr813107).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb


@dataclass(frozen=True, slots=True)
class HostHeartbeat:
    """One row from ``host_heartbeat``.

    ``temp_c`` and the ``load*`` fields are ``None`` when the
    reporting host couldn't read them (macOS without a temp command,
    a platform without ``getloadavg``). ``meta`` is the parsed JSONB
    dict (empty dict when NULL — readers don't special-case).
    """

    host: str
    ts: datetime
    temp_c: float | None
    load1: float | None
    load5: float | None
    load15: float | None
    meta: dict[str, Any]


def _row_to_heartbeat(row: tuple[Any, ...]) -> HostHeartbeat:
    return HostHeartbeat(
        host=str(row[0]),
        ts=row[1],
        temp_c=float(row[2]) if row[2] is not None else None,
        load1=float(row[3]) if row[3] is not None else None,
        load5=float(row[4]) if row[4] is not None else None,
        load15=float(row[5]) if row[5] is not None else None,
        meta=dict(row[6] or {}),
    )


_HEARTBEAT_COLS = "host, ts, temp_c, load1, load5, load15, meta"


class HeartbeatMixin:
    """Mixin: assumes the concrete Store provides ``self.pool``."""

    pool: Any

    def record_heartbeat(
        self,
        host: str,
        *,
        temp_c: float | None = None,
        load1: float | None = None,
        load5: float | None = None,
        load15: float | None = None,
        meta: dict[str, Any] | None = None,
        conn: Connection | None = None,
    ) -> None:
        """UPSERT one host's snapshot, stamping ``ts = now()``.

        Re-running for the same ``host`` overwrites the previous row
        (latest-snapshot semantics) and bumps ``ts`` so staleness is
        always measured from the most recent report — EXCEPT the
        per-process keys that are nested-merged instead of replaced,
        because a host can run more than one worker process (the agent host
        runs both ``system`` and ``agent``), each advertising its own
        per-process entry under the SAME ``host_heartbeat`` row (PK is
        ``host``, not ``(host, process)``), so a full ``meta`` replace
        by process A's beat would silently wipe process B's entry:

        - ``meta.boot_ids`` (§H boot epoch, compute-lane-lease-epoch.md) —
          each process's minted boot_id.
        - ``meta.activity`` (:mod:`precis.workers.activity`) — each
          process's live pass/idle snapshot, published by the ``Now``
          Status sub-tab.
        - ``meta.nas_ok_by_process`` (gr248866) — each process's own NAS
          readability attestation.
        - ``meta.code_sha_by_process`` (td649547) — each process's own
          ``{"sha", "at"}`` served-commit advertisement; the host-wide
          ``meta.code_sha`` is last-writer-wins and would hide a
          mixed-version host.

        All merge new-wins-per-process-key (old ∪ new, new overrides on a
        shared key), keeping every live process's own entry visible
        regardless of write order. A stopped process's key persists —
        consumers must read each entry's own timestamp, never the key's
        presence, as liveness.
        """
        sql = (
            "INSERT INTO host_heartbeat "
            "(host, ts, temp_c, load1, load5, load15, meta) "
            "VALUES (%s, now(), %s, %s, %s, %s, %s) "
            "ON CONFLICT (host) DO UPDATE SET "
            "ts = now(), temp_c = EXCLUDED.temp_c, load1 = EXCLUDED.load1, "
            "load5 = EXCLUDED.load5, load15 = EXCLUDED.load15, "
            "meta = EXCLUDED.meta || jsonb_build_object("
            "  'boot_ids',"
            "  COALESCE(host_heartbeat.meta->'boot_ids', '{}'::jsonb)"
            "    || COALESCE(EXCLUDED.meta->'boot_ids', '{}'::jsonb),"
            "  'activity',"
            "  COALESCE(host_heartbeat.meta->'activity', '{}'::jsonb)"
            "    || COALESCE(EXCLUDED.meta->'activity', '{}'::jsonb),"
            "  'nas_ok_by_process',"
            "  COALESCE(host_heartbeat.meta->'nas_ok_by_process', '{}'::jsonb)"
            "    || COALESCE(EXCLUDED.meta->'nas_ok_by_process', '{}'::jsonb),"
            "  'code_sha_by_process',"
            "  COALESCE(host_heartbeat.meta->'code_sha_by_process', '{}'::jsonb)"
            "    || COALESCE(EXCLUDED.meta->'code_sha_by_process', '{}'::jsonb)"
            ")"
        )
        params = (
            host,
            temp_c,
            load1,
            load5,
            load15,
            Jsonb(meta) if meta is not None else None,
        )
        if conn is not None:
            conn.execute(sql, params)
        else:
            with self.pool.connection() as c:
                with c.transaction():
                    c.execute(sql, params)

    def record_nas_attestation(
        self, host: str, process: str, entry: dict[str, Any]
    ) -> bool:
        """Merge one process's NAS attestation into
        ``meta.nas_ok_by_process[process]`` (gr248866).

        UPDATE-only and does NOT bump ``ts``: this is not a liveness beat,
        and a process must never mint a heartbeat row (that would fake
        liveness and make host-dark track a host by accident). Returns
        whether a row was updated (False = this host has no heartbeat row).
        """
        sql = (
            "UPDATE host_heartbeat SET meta = COALESCE(meta, '{}'::jsonb) "
            "|| jsonb_build_object('nas_ok_by_process', "
            "  COALESCE(meta->'nas_ok_by_process', '{}'::jsonb) "
            "  || jsonb_build_object(%s::text, %s::jsonb)) "
            "WHERE host = %s"
        )
        with self.pool.connection() as conn:
            with conn.transaction():
                cur = conn.execute(sql, (process, Jsonb(entry), host))
                return bool(cur.rowcount)

    def recent_heartbeats(self) -> list[HostHeartbeat]:
        """Return every host's latest snapshot, ordered by host name."""
        sql = f"SELECT {_HEARTBEAT_COLS} FROM host_heartbeat ORDER BY host"
        with self.pool.connection() as conn:
            rows = conn.execute(sql).fetchall()
        return [_row_to_heartbeat(r) for r in rows]

    def record_heartbeat_history(
        self,
        host: str,
        *,
        temp_c: float | None = None,
        load1: float | None = None,
        load5: float | None = None,
        load15: float | None = None,
        serving_running: float | None = None,
        serving_queued: float | None = None,
        serving_kv_usage: float | None = None,
        serving_retractions_total: float | None = None,
        swap_in_pages_total: float | None = None,
        mem_used_pct: float | None = None,
        slices_running: float | None = None,
        compressor_mb: float | None = None,
        retention_days: float = 14.0,
    ) -> None:
        """Append one beat to ``host_heartbeat_log`` and prune the window.

        The INSERT + retention DELETE share one transaction so the table
        stays self-maintaining without a separate prune pass — at one beat
        per host per minute the DELETE (index on ``ts``) is trivially
        cheap. ``retention_days <= 0`` disables history entirely (no row
        written, nothing pruned).

        The ``serving_*``/``swap_in_pages_total`` columns (llm-lane-scheduler
        S0) are the local-serving pressure signals: NULL when the host has
        no serving endpoint answering or isn't on Linux — a host that never
        serves writes them absent every beat. ``mem_used_pct`` (gr592932,
        migration 0295) is the host memory-utilisation sample: NULL on a
        platform the probe can't read. ``slices_running`` and
        ``compressor_mb`` (gr634242, migration 0377_host_heartbeat_log_slice_corr) are the
        spike-correlation samples — ``run_slice`` concurrency across the
        host and its ``<host>-<user>`` builder identities, and the macOS
        compressor's MiB — the load1 series gets plotted against; NULL
        when their probes couldn't measure.
        """
        if retention_days <= 0:
            return
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO host_heartbeat_log "
                    "(host, ts, temp_c, load1, load5, load15, "
                    "serving_running, serving_queued, serving_kv_usage, "
                    "serving_retractions_total, swap_in_pages_total, "
                    "mem_used_pct, slices_running, compressor_mb) "
                    "VALUES (%s, now(), %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                    "%s, %s, %s)",
                    (
                        host,
                        temp_c,
                        load1,
                        load5,
                        load15,
                        serving_running,
                        serving_queued,
                        serving_kv_usage,
                        serving_retractions_total,
                        swap_in_pages_total,
                        mem_used_pct,
                        slices_running,
                        compressor_mb,
                    ),
                )
                conn.execute(
                    "DELETE FROM host_heartbeat_log "
                    "WHERE ts < now() - (%s || ' days')::interval",
                    (str(retention_days),),
                )

    def set_host_retired(self, host: str, *, retired: bool) -> bool:
        """Stamp or clear ``host_heartbeat.meta.retired``; True if a row changed.

        A retired host is excluded from nursery's ``host-dark`` detector. That
        exclusion used to happen by itself — the detector required a recent
        ``worker_logs`` row and the sweeper pruned that table on the same
        30-day horizon — which meant a host that broke and stayed broke became
        undetectable for the same reason a host that was decommissioned did
        (``docs/backlog/host-dark-ages-out-with-worker-logs-retention.md``).
        Retirement is now recorded, so the two are distinguishable.

        The stamp is an ISO-8601 UTC timestamp rather than ``true``: "when"
        answers the only question anyone asks of a retired row later.

        Not merge-protected in :meth:`record_heartbeat`'s UPSERT, deliberately:
        that UPSERT replaces ``meta`` wholesale apart from the nested-merged
        per-process keys, so a retired host that comes BACK clears its own marker
        on its first beat and resumes being monitored. Retiring a host that is
        still beating would therefore not stick — which is why
        ``precis heartbeat --retire`` refuses a host whose heartbeat is fresh
        instead of silently doing nothing.
        """
        if retired:
            sql = (
                "UPDATE host_heartbeat "
                "SET meta = COALESCE(meta, '{}'::jsonb) "
                "  || jsonb_build_object('retired', to_char(now() at time zone 'UTC', "
                '                        \'YYYY-MM-DD"T"HH24:MI:SS"Z"\')) '
                "WHERE host = %s"
            )
        else:
            sql = "UPDATE host_heartbeat SET meta = meta - 'retired' WHERE host = %s"
        with self.pool.connection() as conn:
            with conn.transaction():
                cur = conn.execute(sql, (host,))
                return bool(cur.rowcount)

    def heartbeat_mem_peak_pct(
        self, host: str, *, hours: float = 336.0
    ) -> float | None:
        """Peak ``mem_used_pct`` for one host over the trailing window.

        The machine memory view's host-level "at peak" (gr813107): the
        max of the retained ``host_heartbeat_log`` series (default
        window = the 14-day retention). ``None`` when the window holds
        no memory sample for the host.
        """
        sql = (
            "SELECT max(mem_used_pct) FROM host_heartbeat_log "
            "WHERE host = %s AND ts > now() - (%s || ' hours')::interval"
        )
        with self.pool.connection() as conn:
            row = conn.execute(sql, (host, str(hours))).fetchone()
        return float(row[0]) if row is not None and row[0] is not None else None

    def heartbeat_history(self, *, hours: float = 24.0) -> list[dict[str, Any]]:
        """Hourly per-host rollup of ``host_heartbeat_log``.

        One dict per (hour, host) in the trailing ``hours`` window:
        ``{"hr", "host", "beats", "load1_avg", "load1_max", "temp_max",
        "mem_avg", "mem_max", "slices_avg", "slices_max",
        "compressor_avg", "compressor_max", "slices_at_peak",
        "compressor_at_peak"}``, ordered by hour then
        host — the CPU and memory halves of ``precis stats
        --utilization``. ``mem_*`` are NULL until migration 0295's
        column has been populated by a beat; ``slices_*`` /
        ``compressor_*`` (gr634242, migration 0377_host_heartbeat_log_slice_corr) are the documented
        read path for correlating the load1 series with slice-build
        concurrency and the macOS compressor — NULL until a beat on the
        new columns lands (always NULL off Darwin for ``compressor_*``).
        ``slices_at_peak`` / ``compressor_at_peak`` are the readings on
        the very beat that set ``load1_max`` — the timestamp-aligned
        read; the independent ``*_max`` columns may come from different
        beats and must not be paired with ``load1_max``. The peak
        aggregates skip beats with no measured ``load1`` (``FILTER``):
        with every ``load1`` in the hour NULL there is no peak beat, so
        both columns are NULL rather than the latest beat's values.
        """
        sql = (
            "SELECT date_trunc('hour', ts) AS hr, host, "
            "       count(*)::int AS beats, "
            "       avg(load1) AS load1_avg, "
            "       max(load1) AS load1_max, "
            "       max(temp_c) AS temp_max, "
            "       avg(mem_used_pct) AS mem_avg, "
            "       max(mem_used_pct) AS mem_max, "
            "       avg(slices_running) AS slices_avg, "
            "       max(slices_running) AS slices_max, "
            "       avg(compressor_mb) AS compressor_avg, "
            "       max(compressor_mb) AS compressor_max, "
            "       (array_agg(slices_running "
            "          ORDER BY load1 DESC NULLS LAST, ts DESC) "
            "          FILTER (WHERE load1 IS NOT NULL))[1] "
            "         AS slices_at_peak, "
            "       (array_agg(compressor_mb "
            "          ORDER BY load1 DESC NULLS LAST, ts DESC) "
            "          FILTER (WHERE load1 IS NOT NULL))[1] "
            "         AS compressor_at_peak "
            "FROM host_heartbeat_log "
            "WHERE ts > now() - (%s || ' hours')::interval "
            "GROUP BY 1, 2 ORDER BY 1, 2"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (str(hours),)).fetchall()
        return [
            {
                "hr": r[0],
                "host": r[1],
                "beats": int(r[2]),
                "load1_avg": float(r[3]) if r[3] is not None else None,
                "load1_max": float(r[4]) if r[4] is not None else None,
                "temp_max": float(r[5]) if r[5] is not None else None,
                "mem_avg": float(r[6]) if r[6] is not None else None,
                "mem_max": float(r[7]) if r[7] is not None else None,
                "slices_avg": float(r[8]) if r[8] is not None else None,
                "slices_max": float(r[9]) if r[9] is not None else None,
                "compressor_avg": float(r[10]) if r[10] is not None else None,
                "compressor_max": float(r[11]) if r[11] is not None else None,
                "slices_at_peak": float(r[12]) if r[12] is not None else None,
                "compressor_at_peak": float(r[13]) if r[13] is not None else None,
            }
            for r in rows
        ]


__all__ = ["HeartbeatMixin", "HostHeartbeat"]
