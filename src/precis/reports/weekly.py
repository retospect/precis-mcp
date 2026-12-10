"""Weekly factory numbers from stored records and an optional main checkout.

Activity uses UTC half-open windows. Job state is current state of jobs
created in that window; releases and land outcomes use terminal-tag time.
Git reads only the configured checkout's main ref, never its working branch.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from precis import jobapi
from precis.jobrows.history import outside as job_history_outside

Rows = dict[str, list[dict[str, Any]]]


class FrozenLayout(RuntimeError):
    """The database was copied to the new layout; an old-table write is refused."""


class NoDraftHeading(ValueError):
    """The draft and section do not name a live heading: a parameter error."""


_decided: ContextVar[tuple[Any, bool] | None] = ContextVar(
    "weekly_report_layout", default=None
)


@contextmanager
def decided(store: Any, copied: bool) -> Iterator[bool]:
    """Answer every layout question about ``store`` with ``copied`` inside.

    The one owner of the layout decision. An operation (the weekly job) reads
    the copy ledger once and opens this scope; ``collect`` and ``write_tables``
    inside it ask :func:`layout_of` and get that answer without reading the
    ledger again. Outside the scope, or for any other store, nothing is
    vouched for: the decision belongs to the operation that read it, not to
    the rows it produced.
    """
    token = _decided.set((store, copied))
    try:
        yield copied
    finally:
        _decided.reset(token)


def layout_of(store: Any) -> bool:
    """Whether ``store``'s database is copied: the open decision, else its ledger."""
    open_ = _decided.get()
    if open_ is not None and open_[0] is store:
        return open_[1]
    from precis.content import is_copied

    return is_copied(store)


def stood_down(why: str) -> list[dict[str, Any]]:
    """The one row of a section that cannot read the current layout."""
    return [{"note": f"stood down: {why}"}]


def bound(value: str | datetime) -> datetime:
    """Parse a UTC report bound, accepting ISO dates and timestamps."""
    result = datetime.fromisoformat(value) if isinstance(value, str) else value
    return (
        result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)
    )


def window(since: str | datetime, until: str | datetime) -> tuple[datetime, datetime]:
    """Parse and check the report window; a bad one is a parameter error."""
    lo, hi = bound(since), bound(until)
    if lo >= hi:
        raise ValueError("since must be before until")
    return lo, hi


def git_rows(since: datetime, until: datetime) -> list[dict[str, Any]]:
    """Count main commits by type/scope; retain distinct mentioned gripe handles."""
    checkout = os.environ.get("PRECIS_WEEKLY_REPORT_CHECKOUT")
    if not checkout:
        return [{"note": "git unavailable"}]
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                checkout,
                "log",
                "main",
                f"--since-as-filter={since.isoformat()}",
                f"--until={until.isoformat()}",
                "--format=%ct%x00%s%x00%b%x1e",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return [{"note": "git unavailable"}]
    counts: Counter[tuple[str, str]] = Counter()
    gripes: dict[tuple[str, str], set[str]] = {}
    for record in result.stdout.split("\x1e"):
        parts = record.strip().split("\x00", 2)
        if (
            len(parts) != 3
            or not since.timestamp() <= int(parts[0]) < until.timestamp()
        ):
            continue
        match = re.match(r"([a-z]+)(?:\(([^)]+)\))?!?:", parts[1])
        key = (match[1], match[2] or "(none)") if match else ("other", "(none)")
        counts[key] += 1
        gripes.setdefault(key, set()).update(
            re.findall(r"\bgr\d+\b", " ".join(parts[1:]))
        )
    return [
        {
            "type": k[0],
            "scope": k[1],
            "commits": n,
            "gripes": ", ".join(sorted(gripes[k])),
        }
        for k, n in sorted(counts.items())
    ]


def _job_counts(
    conn: Any, common: str, sims: list[str], lo: datetime, hi: datetime
) -> list[tuple[Any, ...]]:
    if jobapi.on_run():
        counts = jobapi.count(
            conn, jobapi.Where(since=lo, until=hi), by=["job_type", "state"]
        )
        return sorted(
            (
                "simulation" if group.key[0] in sims else "infrastructure",
                *group.key,
                group.n,
            )
            for group in counts
        )
    else:
        return job_history_outside.weekly_job_counts(
            conn, common_sql=common, simulation_types=sims, since=lo, until=hi
        )


def _releases(
    conn: Any, common: str, lo: datetime, hi: datetime
) -> list[tuple[Any, ...]]:
    if jobapi.on_run():
        runs = jobapi.runs(
            conn,
            jobapi.Where(
                job_type=["release_cut", "release_confirm"],
                states=["succeeded"],
                time="finished_at",
                since=lo,
                until=hi,
            ),
        )
        runs.sort(key=lambda run: (run.finished_at or run.created_at, run.id))
        rows = []
        for run in runs:
            data = run.data or {}
            cut = data.get("release_cut") or {}
            confirm = data.get("release_confirm") or {}
            rn = cut.get("rN")
            sha = cut.get("sha")
            if rn is None:
                rn = confirm.get("rN")
            if sha is None:
                sha = confirm.get("sha")
            rows.append(
                (
                    run.id,
                    run.job_type,
                    str(rn) if rn is not None else None,
                    str(sha) if sha is not None else None,
                    run.finished_at,
                )
            )
        return rows
    else:
        return job_history_outside.weekly_releases(
            conn, common_sql=common, since=lo, until=hi
        )


def _land_success(
    conn: Any, common: str, lo: datetime, hi: datetime
) -> list[tuple[Any, ...]]:
    if jobapi.on_run():
        counts = jobapi.count(
            conn,
            jobapi.Where(
                job_type="land_slice",
                states=jobapi.TERMINAL,
                time="finished_at",
                since=lo,
                until=hi,
            ),
            by=["state"],
        )
        succeeded = sum(group.n for group in counts if group.key == ("succeeded",))
        total = sum(group.n for group in counts)
        percent = (
            (Decimal(100) * succeeded / total).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if total
            else Decimal(0)
        )
        return [(succeeded, total, percent)]
    else:
        return job_history_outside.weekly_land_success(
            conn, common_sql=common, since=lo, until=hi
        )


def collect(store: Any, since: str | datetime, until: str | datetime) -> Rows:
    """Collect named row lists without generating prose or mutating records.

    Every section follows :func:`layout_of` (the caller's open
    :func:`decided` scope, else the copy ledger, read once here): a section
    that cannot read the current layout prints a stated stand-down row, never
    numbers from frozen rows.
    """
    lo, hi = window(since, until)
    copied = layout_of(store)
    data: Rows = {}
    # One status row per ref prevents tag joins multiplying the counts.
    common = """
        WITH status AS (
          SELECT DISTINCT ON (rt.ref_id) rt.ref_id, t.value, rt.created_at
          FROM ref_tags rt JOIN tags t USING (tag_id)
          WHERE t.namespace = 'STATUS'
            AND (rt.expires_at IS NULL OR rt.expires_at > now())
          ORDER BY rt.ref_id, rt.created_at DESC, t.value
        ), live AS (
          SELECT r.*, s.value AS state, s.created_at AS state_at
          FROM refs r LEFT JOIN status s USING (ref_id)
          WHERE r.retired_at IS NULL
        )
    """

    def query(name: str, columns: str, sql: str, params: tuple[Any, ...] = ()) -> None:
        with store.pool.connection() as conn:
            rows = conn.execute(common + sql, params).fetchall()
        data[name] = [dict(zip(columns.split(), row, strict=True)) for row in rows]

    # GPU compute and catalyst-engine jobs are simulations, including CPU
    # aggregation. Pourbaix is a deterministic chemistry job without a GPU.
    from precis.workers.registry import SERVICES, ServiceKind

    sims = [
        s.name
        for s in SERVICES
        if s.kind == ServiceKind.COMPUTE or "autocatpath" in s.placement
    ] + ["pourbaix_bulk"]
    # Job rows live in job.run once it is selected; on a copied database the
    # old job rows are frozen, so without it the job sections cannot be read.
    jobs_readable = jobapi.on_run() or not copied
    no_runs = (
        "this database was copied to the new layout and the job.run reads are "
        "off (PRECIS_JOB_RUN); the old job rows are frozen"
    )
    if jobs_readable:
        with store.pool.connection() as conn:
            rows = _job_counts(conn, common, sims, lo, hi)
        data["Jobs"] = [
            dict(zip(["class", "job_type", "state", "count"], row, strict=True))
            for row in rows
        ]
    else:
        data["Jobs"] = stood_down(no_runs)
    if copied:
        from precis.reports import gripes

        with store.pool.connection() as conn, conn.transaction():
            # Keep offset pages and their tags on the same snapshot.
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            core_gripes = gripes.tables(conn, lo, hi)
        data["Gripes filed and closed"] = core_gripes["Gripes filed and closed"]
        data["Gripes by origin and goal"] = core_gripes["Gripes by origin and goal"]
    else:
        from precis.reports.activity import flow_buckets

        with store.pool.connection() as conn:
            opens, closes = flow_buckets(
                conn,
                bucket="week",
                where="r.kind = 'gripe' AND r.retired_at IS NULL",
                params=[],
                closed=["done", "wontfix"],
                opens_window=" AND r.created_at >= %s AND r.created_at < %s",
                closes_window=" AND rt.created_at >= %s AND rt.created_at < %s",
                window_params=[lo, hi],
            )
        data["Gripes filed and closed"] = [
            {"event": "filed", "count": sum(n for _, n in opens)},
            {"event": "closed", "count": sum(n for _, n in closes)},
        ]
        query(
            "Gripes by origin and goal",
            "event axis value count",
            """
            SELECT event, split_part(t.value, ':', 1),
                   substr(t.value, strpos(t.value, ':') + 1), count(DISTINCT r.ref_id)
            FROM live r JOIN ref_tags rt USING (ref_id) JOIN tags t USING (tag_id)
            CROSS JOIN (VALUES ('filed'), ('closed')) AS events(event)
            -- ``origin-class:<v>`` / ``goal:<v>`` are OPEN tags (the axis rides
            -- in the value), as the gripe filer and triage stamp them
            WHERE r.kind = 'gripe' AND t.namespace = 'OPEN'
              AND (t.value LIKE 'origin-class:%%' OR t.value LIKE 'goal:%%')
              AND (rt.expires_at IS NULL OR rt.expires_at > now())
              AND ((event = 'filed' AND r.created_at >= %s AND r.created_at < %s)
                OR (event = 'closed' AND state IN ('done','wontfix')
                    AND state_at >= %s AND state_at < %s))
            GROUP BY 1,2,3 ORDER BY 1,2,3
        """,
            (lo, hi, lo, hi),
        )
    if not data["Gripes by origin and goal"]:
        data["Gripes by origin and goal"] = [{"note": "origin/goal not stamped yet"}]
    if jobs_readable:
        with store.pool.connection() as conn:
            rows = _releases(conn, common, lo, hi)
        data["Releases"] = [
            dict(zip(["job", "event", "release", "sha", "date_UTC"], row, strict=True))
            for row in rows
        ]
        with store.pool.connection() as conn:
            rows = _land_success(conn, common, lo, hi)
        data["Land slice success"] = [
            dict(zip(["succeeded", "terminal", "success_percent"], row, strict=True))
            for row in rows
        ]
    else:
        data["Releases"] = stood_down(no_runs)
        data["Land slice success"] = stood_down(no_runs)
    if copied or jobapi.on_run():
        # The statement below reads quests, their job refs and tick chunks,
        # all old layout. It is right only when quests and job data are both
        # old: a copied database froze them, and with job.run selected the
        # ticks and simulations are there. precis.jobapi has no read that
        # lists the active quests or counts a quest's ticks and simulations,
        # so the section says so rather than print zeros.
        data["Active quests"] = stood_down(
            "quests are not on the new layout yet, and precis.jobapi has no "
            "read of a quest's ticks and simulations"
            if copied
            else "quests are on the old layout and job rows are in job.run; "
            "precis.jobapi has no read of a quest's ticks and simulations"
        )
    else:
        with store.pool.connection() as conn:
            rows = job_history_outside.weekly_active_quests(
                conn,
                common_sql=common,
                tick_since=lo,
                tick_until=hi,
                simulation_types=sims,
                simulation_since=lo,
                simulation_until=hi,
            )
        data["Active quests"] = [
            dict(zip(["quest", "ticks", "simulations"], row, strict=True))
            for row in rows
        ]
    if copied:
        data["Open gripes"] = core_gripes["Open gripes"]
    else:
        query(
            "Open gripes",
            "gripe created_UTC age_days",
            """
            SELECT ref_id, created_at, floor(extract(epoch FROM now()-created_at)/86400)
            FROM live WHERE kind = 'gripe' AND coalesce(state,'') NOT IN ('done','wontfix')
            ORDER BY created_at, ref_id
        """,
        )
    ages = Counter({"0-1d": 0, "1-7d": 0, "7-30d": 0, "30d+": 0})
    for row in data["Open gripes"]:
        age = row["age_days"]
        ages[
            "0-1d"
            if age < 1
            else "1-7d"
            if age < 7
            else "7-30d"
            if age < 30
            else "30d+"
        ] += 1
    data["Open gripe ages (current snapshot)"] = [
        {"age": k, "count": v} for k, v in ages.items()
    ]
    data["Commits on main"] = git_rows(lo, hi)
    return data


def table_data(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Use the draft table's canonical data and shared renderer."""
    from precis.utils.table_data import normalize_table

    if not rows:
        rows = [{"count": 0}]
    columns = list(rows[0])

    def cell(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.astimezone(UTC).isoformat()
        if isinstance(value, Decimal):
            return float(value)
        return value

    return normalize_table(
        {"header": columns, "rows": [[cell(row[c]) for c in columns] for row in rows]}
    )


def render_table(rows: list[dict[str, Any]]) -> str:
    """Render via the shared draft-table projection."""
    from precis.utils.table_data import table_to_markdown

    return table_to_markdown(table_data(rows))


def render_markdown(data: Rows) -> str:
    """One heading and table for every collected section."""
    return "\n\n".join(
        f"## {name}\n\n{render_table(rows)}" for name, rows in data.items()
    )


def write_tables(store: Any, draft: str, section: str, data: Rows) -> None:
    """Replace direct table children, keeping prose and nested sections intact.

    A section lock serializes retries; the outer transaction makes the draft
    store's nested writes atomic on its thread-bound connection. A copied
    database is refused by name before any statement: its draft tables are
    frozen. The layout is this store's (:func:`layout_of`), never the rows':
    rows say nothing about where they are written.
    """
    if layout_of(store):
        raise FrozenLayout(
            "weekly_report write_tables: this database was copied to the new "
            "layout, its draft tables are frozen and the draft kind is not on "
            "it; nothing was written"
        )
    ref = store.get_ref(kind="draft", id=draft)
    heading = store.drafts.get_draft_chunk(section)
    if (
        ref is None
        or heading is None
        or heading.retired
        or heading.ref_id != ref.id
        or heading.chunk_kind != "heading"
    ):
        raise NoDraftHeading("draft and section must identify a live draft heading")
    from precis.utils.table_data import table_to_markdown

    with store.atomic() as conn:
        store.drafts._lock_sections(conn, ref.id, heading.chunk_id)
        old = [
            c
            for c in store.drafts.reading_order(ref.id)
            if c.parent_chunk_id == heading.chunk_id and c.chunk_kind == "table"
        ]
        for chunk in old:
            store.drafts.retire_chunk(chunk.dc, mode="cascade")
        for name, rows in data.items():
            table = table_data(rows)
            store.drafts.add_chunks(
                ref_id=ref.id,
                chunk_kind="table",
                text=table_to_markdown(table, caption=name),
                at={"into": heading.dc},
                split=False,
                meta={"table": table, "caption": name, "source": "weekly_report"},
            )
