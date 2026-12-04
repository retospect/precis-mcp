"""Tree-aware view renderers for the todo handler (Slice 1).

Each public function in this module is the implementation of one
``search(kind='todo', view='<name>')`` or ``get(kind='todo', id=N,
view='tree')`` shape. Splitting them out of ``todo.py`` keeps the
handler readable; every renderer here returns a fully-rendered
:class:`Response` (including the ``Next:`` trailer).

The renderers share a few private helpers (``_status_of``,
``_level_of``, ``_ancestor_chain``) that hide the ``ref_tags`` /
``tags`` join shape and the recursive parent walks. The handler
delegates ``view='log'`` / ``view='links'`` to the base class — only
the tree-aware views live here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from precis._result_budget import size_cell
from precis.errors import BadInput
from precis.mcpd.verbcall import render_verb
from precis.response import Response
from precis.store._secret_scope import secret_fence, secret_fence_for
from precis.store._tag_filter import build_tag_filter
from precis.store._todo_sql import (  # noqa: F401  (re-export)
    _DOABLE_EXCLUSION_TAGS,
    _doable_exclusion_clause,
    direction_todo_sql,
    plan_control_node_sql,
)
from precis.todo import TERMINAL_TODO_STATUSES, blocker_terminal_sql
from precis.todo.guards import todo_root_sql
from precis.utils import handle_registry
from precis.utils.next_block import render_next_section
from precis.utils.ref_miss import raise_ref_miss

if TYPE_CHECKING:
    from precis.store import Store


def _h(ref_id: int | str, kind: str = "todo") -> str:
    """Universal handle for a todo/job row (e.g. ``td158``)."""
    return handle_registry.format_handle(kind, int(ref_id))


# ── doable / dispatch exclusion registry ──────────────────────────


#: Narrow subset of ``_DOABLE_EXCLUSION_TAGS`` that a planner-coroutine
#: parent is allowed to *bypass* (after a cooldown) when it's the only
#: thing keeping the parent from re-becoming a dispatch candidate — see
#: ``workers/dispatch.py``'s child-liveness ``NOT EXISTS`` blocks.
#: ``ask-user`` / ``waiting-for:`` mean "parked, would like an answer",
#: not "stop everything" — the planner can still judge there's other
#: useful work to do. Deliberately excludes ``halt`` / ``halt:`` (an
#: explicit, owner-only-to-lift "robot stay away") and
#: ``child-failed:`` (needs a retry/give-up decision, not "work
#: around it") — those keep their current absolute-block behaviour.
_REPLAN_BYPASS_TAGS: tuple[str, ...] = (
    "ask-user",
    "ask-user:",
    "waiting-for:",
)


def _replan_bypass_clause(tag_alias: str = "t") -> str:
    """Return the SQL OR clause matching the cooldown-bypassable tags.

    Same shape as :func:`_doable_exclusion_clause` but scoped to
    :data:`_REPLAN_BYPASS_TAGS` only — used to detect whether a
    parked child todo is a candidate for the planner-replan cooldown
    bypass (as opposed to a hard ``halt`` / ``child-failed:`` block).

    Callers MUST also check :func:`_hard_block_clause` is absent before
    treating a child as bypassable — a child can carry both an
    ``ask-user:`` tag and a ``halt:`` tag at once (e.g. the planner
    escalates an existing parked child by adding ``halt:`` without
    first removing ``ask-user:``), and the hard block must win.
    """
    parts: list[str] = []
    for t in _REPLAN_BYPASS_TAGS:
        if t.endswith(":"):
            parts.append(f"{tag_alias}.value LIKE '{t}%%'")
        else:
            parts.append(f"{tag_alias}.value = '{t}'")
    return "(" + " OR ".join(parts) + ")"


#: The complement of ``_REPLAN_BYPASS_TAGS`` within ``_DOABLE_EXCLUSION_TAGS``
#: — tags that must keep blocking a planner's re-candidacy unconditionally,
#: cooldown or not. Checked separately (not just "absence of a bypass tag")
#: because a single child can carry BOTH a bypass tag and a hard-block tag
#: at once (see ``_replan_bypass_clause``'s docstring) — presence of either
#: of these must always win over any bypass tag on the same child.
_HARD_BLOCK_TAGS: tuple[str, ...] = (
    "halt",
    "halt:",
    "child-failed:",
    "hold:no-dispatch",
)


def _hard_block_clause(tag_alias: str = "t") -> str:
    """Return the SQL OR clause matching the never-bypassable tags.

    Same shape as :func:`_doable_exclusion_clause` / :func:`_replan_bypass_clause`
    but scoped to :data:`_HARD_BLOCK_TAGS` — a child carrying one of
    these always blocks its parent's re-candidacy, regardless of any
    ``ask-user:``/``waiting-for:`` tag also present and regardless of
    the replan cooldown.
    """
    parts: list[str] = []
    for t in _HARD_BLOCK_TAGS:
        if t.endswith(":"):
            parts.append(f"{tag_alias}.value LIKE '{t}%%'")
        else:
            parts.append(f"{tag_alias}.value = '{t}'")
    return "(" + " OR ".join(parts) + ")"


# ── shared helpers ─────────────────────────────────────────────────


def _status_of_many(store: Store, ref_ids: list[int]) -> dict[int, str]:
    """Bulk-fetch STATUS tag values for a list of refs (default 'open').

    One query plus an in-Python dict so renderers that touch a few
    dozen refs don't fire N round-trips. STATUS lives in the unified
    ``tags`` table under ``namespace='STATUS'``; the closed-prefix
    invariant means at most one row per ref.
    """
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT rt.ref_id, t.value
              FROM ref_tags rt
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = ANY(%s)
               AND {secret_fence_for("rt.ref_id", path="todo_views")}
               AND t.namespace = 'STATUS'
            """,
            (ref_ids,),
        ).fetchall()
    out = {int(r[0]): str(r[1]) for r in rows}
    for ref_id in ref_ids:
        out.setdefault(ref_id, "open")
    return out


def _level_label(*, rotation_root: bool, worker_mintable: bool, recurring: bool) -> str:
    """Synthesize the human-readable level string from the §M facets.

    Replaces the old raw ``level:<tier>`` tag value with a label
    derived from ``meta.rotation_root`` / ``meta.worker_mintable`` /
    ``meta.schedule`` presence (migration 0102). Kept as one small
    function so every caller renders the same four-way vocabulary
    (``strategic`` / ``tactical`` / ``subtask`` / ``recurring``).
    """
    if recurring:
        return "recurring"
    if rotation_root:
        return "strategic"
    if not worker_mintable:
        return "tactical"
    return "subtask"


def _ancestor_chain(store: Store, ref_id: int) -> list[dict[str, Any]]:
    """Return ``[root, …, ref]`` as dicts ``{id, title, level}``.

    The walk includes the ref itself so the caller can use it for
    breadcrumbs or full-chain rendering without re-fetching. ``level``
    is synthesized from the §M facet fields on each ref — see
    :func:`_level_label`.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            WITH RECURSIVE chain(ref_id, parent_id, title, depth) AS (
                SELECT ref_id, parent_id, title, 0
                  FROM refs WHERE ref_id = %s AND retired_at IS NULL
                    AND {secret_fence("refs", path="todo_views")}
                UNION ALL
                SELECT r.ref_id, r.parent_id, r.title, c.depth + 1
                  FROM refs r
                  JOIN chain c ON r.ref_id = c.parent_id
                 WHERE r.retired_at IS NULL
                   AND {secret_fence("r", path="todo_views")}
            )
            SELECT c.ref_id, c.title, c.depth,
                   COALESCE((rf.meta->>'rotation_root')::boolean, false),
                   COALESCE((rf.meta->>'worker_mintable')::boolean, true),
                   (rf.meta ? 'schedule')
              FROM chain c
              JOIN refs rf ON rf.ref_id = c.ref_id
             ORDER BY c.depth DESC
            """,
            (ref_id,),
        ).fetchall()
    return [
        {
            "id": int(r[0]),
            "title": (r[1] or "").split("\n", 1)[0],
            "level": _level_label(
                rotation_root=bool(r[3]),
                worker_mintable=bool(r[4]),
                recurring=bool(r[5]),
            ),
        }
        for r in rows
    ]


def _picks_7d_by_strategic(store: Store) -> dict[int, int]:
    """Map ``strategic_root_id`` → count of ``status:done`` events in 7d.

    Implements the rolling-window accounting from the plan
    (Accounting section, "Picks-in-window per strategic"). Skips
    paused strategics so they don't sink the rotation.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            WITH RECURSIVE
              strat AS (
                SELECT r.ref_id
                  FROM refs r
                 WHERE r.kind = 'todo'
                   AND {secret_fence("r", path="todo_views")}
                   AND r.retired_at IS NULL
                   AND {todo_root_sql("r")}
                   AND COALESCE((r.meta->>'rotation_root')::boolean, false)
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt
                         JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id
                          AND t.namespace = 'STATUS'
                          AND t.value = 'paused'
                   )
              ),
              subtree AS (
                SELECT s.ref_id AS ref_id, s.ref_id AS strategic_id FROM strat s
                UNION ALL
                SELECT r.ref_id, st.strategic_id
                  FROM refs r
                  JOIN subtree st ON r.parent_id = st.ref_id
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND {secret_fence("r", path="todo_views")}
              )
            SELECT st.strategic_id, count(e.event_id) AS picks_7d
              FROM subtree st
              LEFT JOIN ref_events e ON e.ref_id = st.ref_id
                                    AND e.event = 'status:done'
                                    AND e.ts >= now() - interval '7 days'
             GROUP BY st.strategic_id
            """,
        ).fetchall()
    return {int(r[0]): int(r[1] or 0) for r in rows}


# ── view: roots ────────────────────────────────────────────────────


def render_roots(store: Store) -> Response:
    """Strategic-root dashboard: one row per top-level strategic.

    Renders the past-tense 7d accounting (picks count). The "next
    pick" indicator is the lowest-picks strategic with at least one
    open leaf — same rule the doable view uses.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.title,
                   (SELECT t.value FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = r.ref_id
                       AND t.namespace = 'STATUS'
                     LIMIT 1) AS status
              FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND {todo_root_sql("r")}
               AND COALESCE((r.meta->>'rotation_root')::boolean, false)
             ORDER BY r.ref_id
            """,
        ).fetchall()
    if not rows:
        body = "no strategic todos yet"
        body += render_next_section(
            [
                (
                    'create {"path": "todo/put", "text": "Strategic intent", "meta": {"rotation_root": true}}',
                    "mint a strategic root (owner-only)",
                ),
            ]
        )
        return Response(body=body)

    picks = _picks_7d_by_strategic(store)
    active_ids = _active_strategic_ids(store)
    # Quest reweighting (slice 2): discount a strategic's picks by the striving
    # weight it serves, so the "next pick" tilts toward hot-quest work. No-op
    # (empty map) when nothing is active.
    from precis.quest.reweight import server_weights_for_active_quests

    strat_weights = server_weights_for_active_quests(store)
    lines = [f"# {len(rows)} strategic root{'' if len(rows) == 1 else 's'}"]
    lines.append("")
    # Pick the lowest reweighted-picks active strategic; tie broken by ref_id.
    next_pick: int | None = None
    if active_ids:
        ordered = sorted(
            active_ids,
            key=lambda i: (
                (picks.get(i, 0) + 1) / (1 + strat_weights.get(i, 0.0)),
                i,
            ),
        )
        next_pick = ordered[0]
    for ref_id, title, status in rows:
        ref_id = int(ref_id)
        first_line = (title or "").split("\n", 1)[0]
        if len(first_line) > 60:
            first_line = first_line[:60].rstrip() + "…"
        n_picks = picks.get(ref_id, 0)
        marker = " ← next pick" if ref_id == next_pick else ""
        suffix = ""
        if status == "paused":
            suffix = " [paused]"
        lines.append(
            f"{_h(ref_id):<6} {first_line:<60}  7d: {n_picks:>2} picks{suffix}{marker}"
        )
    if active_ids:
        total_picks = sum(picks.get(i, 0) for i in active_ids)
        expected = total_picks / len(active_ids) if active_ids else 0
        lines.append("")
        lines.append(
            f"Active strategics: {len(active_ids)}    "
            f"Total picks (7d): {total_picks}    "
            f"Expected share: {expected:.1f} each"
        )
    # Slice-4: second panel — recurring roots (Watches). Orthogonal to
    # the picks-7d rotation; recurring is the schedule tier, not the
    # 1/N share, so a noisy cron can't crowd a strategic out.
    watches = _watches_panel_rows(store)
    if watches:
        lines.append("")
        lines.append("")
        lines.append(f"## Watches ({len(watches)} recurring)")
        lines.append("")
        for w in watches:
            first_line = (w["title"] or "").split("\n", 1)[0]
            if len(first_line) > 50:
                first_line = first_line[:50].rstrip() + "…"
            cron = w["cron"] or "(folder)"
            last = w["last_tick"] or "never"
            deliver_suffix = f"  → {w['deliver']}" if w.get("deliver") else ""
            lines.append(
                f"{_h(w['id']):<6} {first_line:<50}  cron: {cron:<14}  "
                f"last: {last}{deliver_suffix}"
            )
    body = "\n".join(lines)
    body += render_next_section(
        [
            (
                'search {"t": "todo", "view": "strategic"}',
                "drill in: strategic + tactical layer",
            ),
            (
                'search {"t": "todo", "view": "doable"}',
                "the doable leaves across all strategics",
            ),
        ]
    )
    return Response(body=body)


def render_projects(store: Store) -> Response:
    """Dashboard of projects — todos that own a workspace.

    A *project* is the existing ``meta.workspace`` concept surfaced as
    a first-class list. There is no ``kind='project'``: a project is a
    todo where a workspace *originates* — it carries
    ``meta.workspace.path`` and its parent does not carry the same path
    (so descendants that merely inherited the cascade aren't listed as
    separate projects). One row per project with its slug, on-disk
    path + format, the count of open todos across its subtree, the
    file count on disk, and the first line of its ``extra.brief``.
    """
    import os

    precis_root = os.environ.get("PRECIS_ROOT", "")
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.title,
                   r.meta->'workspace'->>'path'    AS path,
                   r.meta->'workspace'->>'format'  AS format,
                   r.meta->'workspace'->>'brief'   AS brief
              FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND r.meta->'workspace'->>'path' IS NOT NULL
               AND (
                   r.parent_id IS NULL
                   OR (SELECT p.meta->'workspace'->>'path' FROM refs p
                         WHERE p.ref_id = r.parent_id AND {secret_fence("p", path="todo_views")})
                      IS DISTINCT FROM r.meta->'workspace'->>'path'
               )
             ORDER BY r.ref_id
            """,
        ).fetchall()
        projects: list[dict[str, Any]] = []
        for ref_id, title, path, fmt, brief in rows:
            ref_id = int(ref_id)
            open_count_row = conn.execute(
                f"""
                WITH RECURSIVE sub(ref_id) AS (
                    SELECT %s::bigint
                    UNION ALL
                    SELECT c.ref_id FROM refs c
                      JOIN sub ON c.parent_id = sub.ref_id
                     WHERE c.retired_at IS NULL
                       AND {secret_fence("c", path="todo_views")}
                )
                SELECT count(*)
                  FROM sub s
                  JOIN refs r ON r.ref_id = s.ref_id AND r.kind = 'todo'
                 WHERE NOT EXISTS (
                    SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = s.ref_id
                       AND t.namespace = 'STATUS'
                       AND t.value IN ('done', 'won''t-do')
                 )
                """,
                (ref_id,),
            ).fetchone()
            assert open_count_row is not None  # count(*) always returns one row
            open_count = open_count_row[0]
            projects.append(
                {
                    "id": ref_id,
                    "title": title,
                    "path": path,
                    "format": fmt or "tex",
                    "brief": brief,
                    "open": int(open_count),
                    "files": _count_workspace_files(precis_root, path),
                }
            )

    if not projects:
        body = "no projects yet"
        body += render_next_section(
            [
                (
                    'create {"path": "todo/put", "text": "Project goal", "meta": {"rotation_root": true, "workspace": {"path": "projects/<slug>", "format": "tex", "entrypoint": "main.tex", "brief": "<standing guidance>"}}}',
                    "mint a project root (owner-only)",
                ),
            ]
        )
        return Response(body=body)

    lines = [f"# {len(projects)} project{'' if len(projects) == 1 else 's'}", ""]
    for p in projects:
        slug = p["path"].rstrip("/").split("/")[-1]
        first_line = (p["title"] or "").split("\n", 1)[0]
        if len(first_line) > 48:
            first_line = first_line[:48].rstrip() + "…"
        files = "?" if p["files"] is None else str(p["files"])
        lines.append(
            f"{_h(p['id']):<6} {slug:<20} {first_line:<48}  "
            f"open: {p['open']:>3}  files: {files:>3}  ({p['format']})"
        )
        lines.append(f"       {p['path']}")
        if p["brief"]:
            brief_line = p["brief"].split("\n", 1)[0]
            if len(brief_line) > 72:
                brief_line = brief_line[:72].rstrip() + "…"
            lines.append(f"       ↳ {brief_line}")
    body = "\n".join(lines)
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'todo', id=projects[0]['id'], view='tree')}",
                "drill into a project's todo tree",
            ),
            (
                'search {"tags": ["project:<slug>"]}',
                "the full cross-kind project surface",
            ),
        ]
    )
    return Response(body=body)


def _count_workspace_files(precis_root: str, path: str | None) -> int | None:
    """Count non-dotfiles under a workspace dir, or None if unresolvable.

    Best-effort: returns ``None`` (rendered as ``?``) when ``PRECIS_ROOT``
    is unset or the workspace dir doesn't exist on this host yet (init
    hasn't fired). Walks one level into the known layout subdirs rather
    than a full recursive walk — enough for an at-a-glance count.
    """
    if not precis_root or not path:
        return None
    if path.startswith("/") or ".." in path.split("/"):
        return None
    from pathlib import Path

    root = (Path(precis_root) / path).resolve()
    if not root.is_dir():
        return None
    count = 0
    for sub in ("", "tex", "sections", "pics", "data"):
        sub_root = root / sub if sub else root
        if not sub_root.is_dir():
            continue
        for entry in sub_root.iterdir():
            if entry.is_file() and not entry.name.startswith("."):
                count += 1
    return count


def _watches_panel_rows(store: Store) -> list[dict[str, Any]]:
    """Return one row per non-umbrella recurring with its last tick.

    The umbrella folder (``meta.builtin='watches-root'``) is excluded
    from the listing — it's the parent, not a watch. Each row carries:

    * ``id`` — the recurring's ref id
    * ``title`` — for display
    * ``cron`` — the canonical cron string, or ``at:<iso>`` for a
      one-shot, or ``None`` when folder
    * ``deliver`` — the push-delivery target (``meta.deliver.target``),
      or ``None`` for a queue-mode recurring
    * ``last_tick`` — ISO timestamp of the most recent ``spawn`` OR
      ``deliver`` event on this recurring, or ``None`` when it hasn't
      fired
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.title,
                   COALESCE(r.meta->'schedule'->>'cron',
                            'at:' || (r.meta->'schedule'->>'at')) AS cron,
                   r.meta->'deliver'->>'target' AS deliver,
                   (SELECT max(e.ts)::text FROM ref_events e
                     WHERE e.ref_id = r.ref_id
                       AND e.source = 'schedule'
                       AND e.event IN ('spawn', 'deliver')) AS last_tick
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND (r.meta ? 'schedule')
               AND (r.meta->>'builtin') IS NULL
             ORDER BY r.ref_id
            """,
        ).fetchall()
    return [
        {
            "id": int(r[0]),
            "title": r[1],
            "cron": r[2],
            "deliver": r[3],
            "last_tick": r[4],
        }
        for r in rows
    ]


def _active_strategic_ids(store: Store) -> list[int]:
    """Strategic roots that have at least one open leaf (= eligible for picks)."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            WITH RECURSIVE
              strat AS (
                SELECT r.ref_id
                  FROM refs r
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND {secret_fence("r", path="todo_views")}
                   AND {todo_root_sql("r")}
                   AND COALESCE((r.meta->>'rotation_root')::boolean, false)
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt
                         JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id
                          AND t.namespace = 'STATUS'
                          AND t.value = 'paused'
                   )
              ),
              subtree AS (
                SELECT s.ref_id AS ref_id, s.ref_id AS strategic_id FROM strat s
                UNION ALL
                SELECT r.ref_id, st.strategic_id
                  FROM refs r
                  JOIN subtree st ON r.parent_id = st.ref_id
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND {secret_fence("r", path="todo_views")}
              )
            SELECT DISTINCT st.strategic_id
              FROM subtree st
              JOIN refs r ON r.ref_id = st.ref_id
             WHERE NOT EXISTS (
                 SELECT 1 FROM refs c
                  WHERE c.parent_id = r.ref_id
                    AND c.retired_at IS NULL
                    AND {secret_fence("c", path="todo_views")}
             )
               AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt
                   JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS'
                    AND t.value IN ('done', 'won''t-do')
             )
            """,
        ).fetchall()
    return [int(r[0]) for r in rows]


# ── view: strategic ────────────────────────────────────────────────


def render_strategic(store: Store) -> Response:
    """Strategic + tactical layer with leaf counts under each tactical.

    For each strategic root, list its direct children (the tactical
    tier) along with a ``[open/total]`` count of leaves anywhere in
    that tactical's subtree. ``open`` = status not in (done, won't-do).
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            WITH RECURSIVE
              tac AS (
                SELECT t.ref_id AS tactical_id, t.title AS tactical_title,
                       t.parent_id AS strategic_id
                  FROM refs t
                 WHERE t.kind = 'todo' AND t.retired_at IS NULL
                   AND {secret_fence("t", path="todo_views")}
                   AND EXISTS (
                       SELECT 1 FROM refs s
                        WHERE s.ref_id = t.parent_id
                          AND s.kind = 'todo' AND s.retired_at IS NULL
                          AND {secret_fence("s", path="todo_views")}
                          AND {todo_root_sql("s")}
                          AND COALESCE((s.meta->>'rotation_root')::boolean, false)
                   )
              ),
              tac_subtree AS (
                SELECT tac.tactical_id, tac.tactical_id AS desc_id FROM tac
                UNION ALL
                SELECT ts.tactical_id, r.ref_id
                  FROM tac_subtree ts
                  JOIN refs r ON r.parent_id = ts.desc_id
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND {secret_fence("r", path="todo_views")}
              ),
              leaves AS (
                SELECT ts.tactical_id, ts.desc_id AS leaf_id,
                       COALESCE(
                         (SELECT t.value FROM ref_tags rt
                            JOIN tags t ON t.tag_id = rt.tag_id
                           WHERE rt.ref_id = ts.desc_id
                             AND t.namespace = 'STATUS'
                           LIMIT 1),
                         'open'
                       ) AS status
                  FROM tac_subtree ts
                 WHERE NOT EXISTS (
                     SELECT 1 FROM refs c
                      WHERE c.parent_id = ts.desc_id
                        AND c.kind = 'todo'
                        AND c.retired_at IS NULL
                        AND {secret_fence("c", path="todo_views")}
                 )
              )
            SELECT s.ref_id AS strategic_id, s.title AS strategic_title,
                   tac.tactical_id, tac.tactical_title,
                   COUNT(l.leaf_id) FILTER (
                       WHERE l.status NOT IN ('done', 'won''t-do')
                   ) AS open_count,
                   COUNT(l.leaf_id) AS total_count
              FROM refs s
              LEFT JOIN tac ON tac.strategic_id = s.ref_id
              LEFT JOIN leaves l ON l.tactical_id = tac.tactical_id
             WHERE s.kind = 'todo' AND s.retired_at IS NULL
               AND {secret_fence("s", path="todo_views")}
               AND {todo_root_sql("s")}
               AND COALESCE((s.meta->>'rotation_root')::boolean, false)
             GROUP BY s.ref_id, s.title, tac.tactical_id, tac.tactical_title
             ORDER BY s.ref_id, tac.tactical_id NULLS FIRST
            """,
        ).fetchall()
    if not rows:
        return Response(body="no strategic todos yet")
    lines = ["# strategic + tactical layer"]
    last_strategic: int | None = None
    for (
        strategic_id,
        strat_title,
        tactical_id,
        tac_title,
        open_count,
        total_count,
    ) in rows:
        strategic_id = int(strategic_id)
        if strategic_id != last_strategic:
            lines.append("")
            first_line = (strat_title or "").split("\n", 1)[0]
            lines.append(f"{_h(strategic_id)} {first_line}")
            last_strategic = strategic_id
        if tactical_id is None:
            continue
        tac_first = (tac_title or "").split("\n", 1)[0]
        if len(tac_first) > 60:
            tac_first = tac_first[:60].rstrip() + "…"
        lines.append(
            f"  └─ {_h(tactical_id):<6} {tac_first:<60} "
            f"[{int(open_count or 0)}/{int(total_count or 0)} open]"
        )
    body = "\n".join(lines)
    first_strategic_id = int(rows[0][0])
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'todo', id=first_strategic_id, view='tree')}",
                "drill into a subtree",
            ),
            (
                'search {"t": "todo", "view": "doable"}',
                "doable leaves across all strategics",
            ),
        ]
    )
    return Response(body=body)


# ── view: tree (subtree under a given root) ────────────────────────


def render_tree(store: Store, root_id: int) -> Response:
    """Render the subtree rooted at ``root_id`` as ASCII-ish markdown.

    Walks ``root_id`` and every descendant down to ``MAX_DEPTH``,
    then renders depth-first with box-drawing prefixes. Status icons
    follow the plan's render: ◀ claimed, ⏸ waiting, ○ doable, ✓ done.
    """
    rows = _fetch_subtree(store, root_id)
    if not rows:
        # Same miss family as the base get (gr593339): a foreign or
        # tombstoned id names what it actually is, an absent one gets
        # the /recent + search doors.
        raise_ref_miss(store, kind="todo", ref_id=root_id, list_view="recent")
    # Tag bundles for each ref so we can mark claimed / waiting / level.
    ref_ids = [r["id"] for r in rows]
    statuses = _status_of_many(store, ref_ids)
    tags_by_ref = _all_open_tags(store, ref_ids)
    by_parent: dict[int | None, list[dict[str, Any]]] = {}
    for r in rows:
        by_parent.setdefault(r["parent_id"], []).append(r)
    # The root may sit anywhere — find it explicitly.
    root_row = next((r for r in rows if r["id"] == root_id), None)
    assert root_row is not None  # contract: _fetch_subtree returns the root
    lines: list[str] = []
    _render_node(
        root_row,
        depth=0,
        prefix="",
        is_last=True,
        by_parent=by_parent,
        statuses=statuses,
        tags_by_ref=tags_by_ref,
        out=lines,
    )
    body = "\n".join(lines)
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'todo', id=root_id)}",
                "read this todo + tags + ancestry",
            ),
            (
                f"{render_verb('search', 'todo', view='doable', under=root_id)}",
                "doable leaves in this subtree",
            ),
        ]
    )
    return Response(body=body)


def _fetch_subtree(store: Store, root_id: int) -> list[dict[str, Any]]:
    """Return ``[{id, parent_id, title, depth, kind}]`` for the subtree at root.

    The walk widens to ``kind IN ('todo', 'job')`` so child jobs (Slice
    5) surface under their parent todo in ``view='tree'``. The root
    itself must still be a ``kind='todo'`` — a job is execution detail,
    not a tree anchor — so the seed row carries the kind filter.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            WITH RECURSIVE walk(ref_id, parent_id, title, depth, kind) AS (
                SELECT ref_id, parent_id, title, 0, kind
                  FROM refs WHERE ref_id = %s
                              AND kind = 'todo'
                              AND retired_at IS NULL
                              AND {secret_fence("refs", path="todo_views")}
                UNION ALL
                SELECT r.ref_id, r.parent_id, r.title, w.depth + 1, r.kind
                  FROM refs r
                  JOIN walk w ON r.parent_id = w.ref_id
                 WHERE r.kind IN ('todo', 'job')
                   AND r.retired_at IS NULL
                   AND {secret_fence("r", path="todo_views")}
                   AND w.depth < 10
            )
            SELECT ref_id, parent_id, title, depth, kind FROM walk
             ORDER BY depth, ref_id
            """,
            (root_id,),
        ).fetchall()
    return [
        {
            "id": int(r[0]),
            "parent_id": r[1],
            "title": r[2],
            "depth": int(r[3]),
            "kind": r[4],
        }
        for r in rows
    ]


def _all_open_tags(store: Store, ref_ids: list[int]) -> dict[int, list[str]]:
    """Bulk open-tag fetch for the level / claimed-by / waiting / etc. markers."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT rt.ref_id, t.value
              FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = ANY(%s)
               AND {secret_fence_for("rt.ref_id", path="todo_views")}
               AND t.namespace = 'OPEN'
            """,
            (ref_ids,),
        ).fetchall()
    out: dict[int, list[str]] = {}
    for ref_id, value in rows:
        out.setdefault(int(ref_id), []).append(str(value))
    return out


def _render_node(
    node: dict[str, Any],
    *,
    depth: int,
    prefix: str,
    is_last: bool,
    by_parent: dict[int | None, list[dict[str, Any]]],
    statuses: dict[int, str],
    tags_by_ref: dict[int, list[str]],
    out: list[str],
) -> None:
    """Recursive tree render. Mutates ``out`` in place."""
    branch = "" if depth == 0 else ("└─ " if is_last else "├─ ")
    line = prefix + branch
    first_line = (node["title"] or "").split("\n", 1)[0]
    status = statuses.get(node["id"], "open")
    tags = tags_by_ref.get(node["id"], [])
    claimed = next((t for t in tags if t.startswith("claimed-by:")), None)
    waiting = next((t for t in tags if t.startswith("waiting-for:")), None)
    asking = any(t == "ask-user" or t.startswith("ask-user:") for t in tags)
    # Slice-5: distinguish kind='job' rows so the operator sees
    # execution attempts as different from intent nodes. ⚙ is the
    # gear glyph the Watches panel already uses for scheduler-y
    # things; we reuse it for jobs.
    kind_marker = "⚙ " if node.get("kind") == "job" else ""
    icon = _status_icon(status, claimed=claimed, waiting=waiting, asking=asking)
    line += (
        f"{_h(node['id'], node.get('kind') or 'todo')} {kind_marker}{icon} {first_line}"
    )
    out.append(line)
    children = by_parent.get(node["id"], [])
    if not children:
        return
    child_prefix = prefix + ("" if depth == 0 else ("    " if is_last else "│   "))
    for i, c in enumerate(children):
        _render_node(
            c,
            depth=depth + 1,
            prefix=child_prefix,
            is_last=(i == len(children) - 1),
            by_parent=by_parent,
            statuses=statuses,
            tags_by_ref=tags_by_ref,
            out=out,
        )


def _status_icon(
    status: str,
    *,
    claimed: str | None = None,
    waiting: str | None = None,
    asking: bool = False,
) -> str:
    """Render a one-glance status marker matching the plan's tree view."""
    if status == "done":
        return "✓"
    if status == "won't-do":
        return "✗"
    if status == "paused":
        return "⏸"
    if status == "auto-timeout":
        return "!"
    if claimed:
        return f"◀ {claimed}"
    if waiting:
        return f"⏸ {waiting}"
    if asking:
        return "⏸ ask-user"
    if status == "blocked":
        return "⏸ blocked"
    if status == "doing":
        return "▶"
    return "○"  # open / unknown — doable candidate


# ── view: scratch (task-owned scratch index on a todo get) ──────────


def render_scratch(store: Store, ref_id: int) -> Response:
    """``get(kind='todo', id=N, view='scratch')`` — the task's scratch
    index (gr605672).

    One line per live ``SPACE:scratch`` memory the todo owns through the
    ``scratch-for:td<N>`` tag: handle + the body's first line. This is
    the single read the closing agent makes before posting ``harvest:``
    on the todo — the promote-or-dissolve decision needs every probe,
    dead end and draft visible at a glance, not a paged search. The
    owner tag is the partition: ownerless scratch and other tasks'
    scratch stay out.
    """
    owner_tag = f"scratch-for:{_h(ref_id)}"
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.title
              FROM refs r
             WHERE r.kind = 'memory'
               AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = 'SPACE' AND t.value = 'scratch')
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = 'OPEN' AND t.value = %s)
             ORDER BY r.ref_id
            """,
            (owner_tag,),
        ).fetchall()
    owner = _h(ref_id)
    if not rows:
        body = f"{owner} owns no scratch"
        body += render_next_section(
            [
                (
                    f"{render_verb('put', 'memory', text='probe: …', scratch_for=str(owner))}",
                    "write scratch owned by this task",
                ),
                (
                    'get {"path": "skill/get", "id": "precis-memory-help"}',
                    "the scratch space + owner-tag contract",
                ),
            ]
        )
        return Response(body=body)
    ids = [int(r[0]) for r in rows]
    # First line of the body is the note's claim; the title is the same
    # line when the writer didn't pass an explicit header, so the body
    # read wins and the title is only the fallback (one bulk query).
    from precis.utils.eye_render import _first_body_lines

    firsts = _first_body_lines(store, ids)
    sizes = store.chunks.body_byte_counts(ids)
    n = len(ids)
    lines = [f"# {n} scratch {'node' if n == 1 else 'nodes'} owned by {owner}", ""]
    for rid, title in rows:
        rid = int(rid)
        lead = firsts.get(rid) or (title or "").split("\n", 1)[0]
        if len(lead) > 100:
            lead = lead[:100].rstrip() + "…"
        cell = size_cell(sizes.get(rid, 0))
        sz = f" · {cell}" if cell else ""
        lines.append(f"  me{rid}  {lead}{sz}")
    body = "\n".join(lines)
    body += render_next_section(
        [
            (f"{render_verb('get', 'memory', id=ids[0])}", "read one whole"),
            (
                f"{render_verb('search', 'memory', tags=['SPACE:scratch', str(owner_tag)])}",
                "the same set through search",
            ),
        ]
    )
    return Response(body=body, result_count=n)


# ── view: doable ───────────────────────────────────────────────────


def render_doable(
    store: Store,
    *,
    under: int | list[int] | None = None,
    limit: int = 20,
    tags: list[str] | None = None,
) -> Response:
    """Flat list of doable leaves with inline ancestry.

    "Doable" means: leaf (no live children), STATUS open / doing,
    no live blocked-by edges, no ``waiting-for:`` or ``ask-user``
    tag, no paused ancestor. Ordering follows the plan: least-picked
    strategic first, then per-leaf priority, then sibling order.
    ``tags`` (already canonicalised by the handler) narrows the leaf
    set through the shared tag filter — positive entries AND,
    ``'!<tag>'`` entries exclude (gr568264). ``under`` scopes to the
    union of the given todo subtrees — one id, or several when the
    handler resolved a memory root's ``plan-of`` bindings.
    """
    leaves = _fetch_doable(store, under=under, limit=limit, tags=tags)
    if not leaves:
        body = "no doable leaves"
        body += render_next_section(
            [
                ('search {"t": "todo", "view": "waiting"}', "see what's waiting"),
                ('search {"t": "todo", "view": "blocked"}', "see what's blocked"),
                ('search {"t": "todo", "view": "roots"}', "see strategic dashboard"),
            ]
        )
        return Response(body=body)
    lines = [f"# {len(leaves)} doable {'leaf' if len(leaves) == 1 else 'leaves'}"]
    for leaf in leaves:
        first_line = (leaf["title"] or "").split("\n", 1)[0]
        if len(first_line) > 76:
            first_line = first_line[:76].rstrip() + "…"
        lines.append("")
        lines.append(f"{_h(leaf['id']):<6} {first_line}")
        chain = leaf["ancestry"]
        if chain:
            crumb = " / ".join(a["title"][:30] for a in chain)
            lines.append(f"      ↳ {crumb}")
    totals = _doable_counters(store)
    lines.append("")
    lines.append(
        f"Waiting: {totals['waiting']} | Blocked: {totals['blocked']} | "
        f"Asking: {totals['asking']} | Open: {totals['open']}"
    )
    body = "\n".join(lines)
    first_leaf_id = leaves[0]["id"]
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'todo', id=first_leaf_id, view='tree')}",
                "see the subtree above a leaf (any id above)",
            ),
            (
                f"{render_verb('tag', 'todo', id=first_leaf_id, add=['claimed-by:<self>'])}",
                "claim a leaf — replace <self> with your own agent name",
            ),
            (
                f"{render_verb('tag', 'todo', id=first_leaf_id, add=['STATUS:done'])}",
                "mark a leaf done (any id above)",
            ),
        ]
    )
    return Response(body=body)


def _doable_rows(
    store: Store,
    *,
    under: int | list[int] | None,
    limit: int,
    tags: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Doable-leaf rows (``id`` + ``title``) ordered per the plan.

    The bare SQL pass — no per-leaf ancestry walk — so callers that only
    need the leaf set (``work_model``'s run-state, td573295) pay one
    query. ``_fetch_doable`` adds the ancestry chain on top for the
    ``view='doable'`` render.
    """
    # Quest reweighting (slice 2): a strategic root that `serves` an active
    # quest gets its 7-day pick count discounted by the striving weight, so it
    # surfaces earlier in the least-picked-first rotation. No-op when no quest
    # is active (empty map → COALESCE(sv.w,0)=0 → identical ordering).
    from precis.quest.reweight import server_weights_for_active_quests

    strat_weights = server_weights_for_active_quests(store)
    weight_sids = list(strat_weights)
    weight_vals = [strat_weights[s] for s in weight_sids]

    under_clause = ""
    under_params: tuple[Any, ...] = ()
    if under is not None:
        # A resolved-but-empty list stays scoped: ANY('{}') matches no
        # row, never degrades to an unscoped list.
        under_ids = [under] if isinstance(under, int) else [int(u) for u in under]
        under_clause = (
            "AND EXISTS ("
            "  WITH RECURSIVE up(ref_id, parent_id) AS ("
            "    SELECT ref_id, parent_id FROM refs WHERE ref_id = r.ref_id"
            "    UNION ALL"
            "    SELECT p.ref_id, p.parent_id FROM refs p"
            "      JOIN up ON p.ref_id = up.parent_id"
            f"    WHERE {secret_fence('p', path='todo_views')}"
            "  )"
            "  SELECT 1 FROM up WHERE ref_id = ANY(%s)"
            ")"
        )
        under_params = (under_ids,)
    # gr568264: the caller's tags= applies to the leaf itself — a leaf
    # must carry every positive tag and none of the ``'!'`` exclusions.
    tag_fragment, tag_params = build_tag_filter(tags, ref_alias="r")
    tag_clause = f"AND {tag_fragment}" if tag_fragment else ""
    exclusion_clause = _doable_exclusion_clause()
    sql = f"""
        WITH RECURSIVE
          strat AS (
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND {todo_root_sql("r")}
               AND COALESCE((r.meta->>'rotation_root')::boolean, false)
          ),
          subtree AS (
            SELECT s.ref_id AS ref_id, s.ref_id AS strategic_id FROM strat s
            UNION ALL
            SELECT r.ref_id, st.strategic_id
              FROM refs r JOIN subtree st ON r.parent_id = st.ref_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
          ),
          picks AS (
            SELECT st.strategic_id, count(e.event_id) AS picks_7d
              FROM subtree st
              LEFT JOIN ref_events e ON e.ref_id = st.ref_id
                                    AND e.event = 'status:done'
                                    AND e.ts >= now() - interval '7 days'
             GROUP BY st.strategic_id
          ),
          ancestry_paused AS (
            -- ref_ids whose ancestor chain contains a paused branch.
            SELECT DISTINCT r.ref_id
              FROM refs r
             WHERE {secret_fence("r", path="todo_views")}
               AND EXISTS (
                 WITH RECURSIVE up(ref_id, parent_id) AS (
                     SELECT ref_id, parent_id FROM refs WHERE ref_id = r.ref_id
                     UNION ALL
                     SELECT p.ref_id, p.parent_id FROM refs p
                       JOIN up ON p.ref_id = up.parent_id
                      WHERE {secret_fence("p", path="todo_views")}
                 )
                 SELECT 1 FROM up u
                   JOIN ref_tags rt ON rt.ref_id = u.ref_id
                   JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE t.namespace = 'STATUS' AND t.value = 'paused'
             )
          ),
          sv(strategic_id, w) AS (
            -- quest striving weight per strategic root (slice 2 reweighting).
            SELECT s, w FROM unnest(%s::bigint[], %s::float8[]) AS x(s, w)
          )
        SELECT
          r.ref_id, r.title, COALESCE(st.strategic_id, 0) AS strategic_id,
          COALESCE(p.picks_7d, 0) AS picks_7d,
          COALESCE(r.prio, 5) AS prio
          FROM refs r
          LEFT JOIN subtree st ON st.ref_id = r.ref_id
          LEFT JOIN picks p ON p.strategic_id = st.strategic_id
          LEFT JOIN sv ON sv.strategic_id = st.strategic_id
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND {secret_fence("r", path="todo_views")}
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                 'open'
               ) IN ('open', 'doing')
           AND NOT EXISTS (
               SELECT 1 FROM refs c WHERE c.parent_id = r.ref_id
                                      AND c.retired_at IS NULL
                                      AND {secret_fence("c", path="todo_views")}
           )
           AND NOT EXISTS (
               SELECT 1 FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
                WHERE l.src_ref_id = r.ref_id
                  AND l.relation = 'blocked-by'
                  AND b.retired_at IS NULL
                  AND {secret_fence("b", path="todo_views")}
                  AND COALESCE(
                        (SELECT t.value FROM ref_tags rt2 JOIN tags t ON t.tag_id = rt2.tag_id
                          WHERE rt2.ref_id = b.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                        'open'
                      ) NOT IN {blocker_terminal_sql()}
           )
           AND NOT EXISTS (
               -- ``_DOABLE_EXCLUSION_TAGS`` registry: every "robot
               -- stay away" reason in one place — waiting-for / ask-
               -- user / child-failed (Slice 5 bubble) / halt (explicit
               -- owner-applied marker). Adding a new exclusion form
               -- means appending to the registry above, no SQL edits
               -- needed here or in dispatch.
               SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                WHERE rt.ref_id = r.ref_id
                  AND t.namespace = 'OPEN'
                  AND {exclusion_clause}
           )
           AND NOT EXISTS (
               SELECT 1 FROM ancestry_paused ap WHERE ap.ref_id = r.ref_id
           )
           -- Rotation fence (retire-dossier): a quest's direction todos
           -- are its attempt tree, not work — never doable.
           AND NOT {direction_todo_sql("r")}
           -- Slice 4: the recurring umbrella itself (``meta.schedule``
           -- set) is a folder, not an action; its spawned children are
           -- normal worker-mintable subtasks (no ``meta.schedule`` of
           -- their own) and pass through untouched.
           AND NOT (r.meta ? 'schedule')
           -- Plan control nodes (gate / loop / generator / phase) are the
           -- tick's to evaluate, never a leaf to work (gr559623).
           AND NOT {plan_control_node_sql("r")}
           {under_clause}
           {tag_clause}
         ORDER BY prio ASC,
                  ((picks_7d + 1) / (1 + COALESCE(sv.w, 0))) ASC,
                  r.ref_id ASC
         LIMIT %s
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            sql,
            (weight_sids, weight_vals) + under_params + tuple(tag_params) + (limit,),
        ).fetchall()
    return [{"id": int(r[0]), "title": r[1]} for r in rows]


def _fetch_doable(
    store: Store,
    *,
    under: int | list[int] | None,
    limit: int,
    tags: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return doable leaves (with ancestry chain) ordered per the plan."""
    out: list[dict[str, Any]] = []
    for leaf in _doable_rows(store, under=under, limit=limit, tags=tags):
        chain = _ancestor_chain(store, leaf["id"])
        # Trim leaf itself from breadcrumb (rendered separately).
        crumbs = chain[:-1] if chain else []
        out.append(
            {
                "id": leaf["id"],
                "title": leaf["title"],
                "ancestry": crumbs,
            }
        )
    return out


def _doable_counters(store: Store) -> dict[str, int]:
    """Quick counts for the doable view's footer line. The rotation
    fence (retire-dossier) keeps a quest's direction todos out of every
    count — they are the attempt tree, not work."""
    with store.pool.connection() as conn:
        row = conn.execute(
            f"""
            SELECT
              count(*) FILTER (
                WHERE COALESCE(
                  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                  'open'
                ) IN ('open', 'doing')
              ) AS open,
              count(*) FILTER (
                WHERE EXISTS (
                  SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                     AND t.value LIKE 'waiting-for:%%'
                ) AND NOT EXISTS (
                  SELECT 1 FROM ref_tags st JOIN tags s ON s.tag_id = st.tag_id
                   WHERE st.ref_id = r.ref_id AND s.namespace = 'STATUS'
                     AND s.value = ANY(%s)
                )
              ) AS waiting,
              count(*) FILTER (
                WHERE EXISTS (
                  SELECT 1 FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
                   WHERE l.src_ref_id = r.ref_id AND l.relation = 'blocked-by'
                     AND b.retired_at IS NULL
                     AND {secret_fence("b", path="todo_views")}
                )
              ) AS blocked,
              count(*) FILTER (
                WHERE EXISTS (
                  SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                     AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')
                )
              ) AS asking
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND NOT {direction_todo_sql("r")}
            """,
            (sorted(TERMINAL_TODO_STATUSES),),
        ).fetchone()
    if row is None:
        return {"open": 0, "waiting": 0, "blocked": 0, "asking": 0}
    return {
        "open": int(row[0] or 0),
        "waiting": int(row[1] or 0),
        "blocked": int(row[2] or 0),
        "asking": int(row[3] or 0),
    }


# ── view: waiting / blocked / ask-user ───────────────────────────


#: Statuses that count as "open work" — the ``view='active'`` union
#: (formerly the ``id='/open'`` flat list; todo-surface-naming, approved
#: 2026-09-06: "open" was carrying three meanings — the STATUS value,
#: this union view, and the OPEN tag namespace — so the union is named
#: ``active`` and the paths stay as deprecated aliases).
ACTIVE_STATUSES: frozenset[str] = frozenset(
    {"open", "doing", "blocked", "paused", "auto-timeout"}
)


def _status_pinned(tags: list[str] | None) -> bool:
    """A ``tags=`` entry naming the STATUS axis, either polarity —
    ``'STATUS:done'`` pins it and ``'!STATUS:done'`` excludes on it;
    both suppress the listing's implicit live-status filter the same
    way a positive pin does (the ``_apply_status_default`` reading)."""
    for t in tags or []:
        s = t.strip()
        if s.startswith("!"):
            s = s[1:].lstrip()
        if s.startswith("STATUS:"):
            return True
    return False


def _q_terms_clause(q: str | None) -> tuple[list[str], list[str]]:
    """``q=`` → per-term title-substring WHERE fragments + params.

    Every whitespace-split term must appear in ``r.title`` — the
    every-term-must-match reading ``view='reto-queue'`` gives its
    ``q=`` (a todo's title IS its text). ``position()`` needs no
    LIKE-wildcard escaping."""
    clauses: list[str] = []
    params: list[str] = []
    for term in (q or "").split():
        clauses.append("position(lower(%s) in lower(r.title)) > 0")
        params.append(term)
    return clauses, params


def _filter_note(tags: list[str] | None, q: str | None) -> str:
    """The ``(tags=[…] · q='…')`` header/empty-message suffix — names
    the applied filters so a filtered listing can't be misread as the
    whole queue."""
    bits = []
    if tags:
        bits.append(f"tags={tags!r}")
    if q and q.strip():
        bits.append(f"q={q!r}")
    return f" ({' · '.join(bits)})" if bits else ""


def render_status_flat(
    store: Store,
    *,
    statuses: frozenset[str],
    label: str,
    limit: int = 200,
    tags: list[str] | None = None,
    q: str | None = None,
) -> Response:
    """Flat status-filtered list — ``view='active'|'doing'|'done'``.

    One SQL pass (status resolved per-row, ``'open'`` when untagged),
    newest first. The tree-aware surfaces (``doable``/``blocked``/…)
    stay separate; this is the plain triage list. The rotation fence
    (retire-dossier) keeps a quest's direction todos out of every one of
    these status lists — they are the attempt tree, not work.

    ``tags=``/``q=`` narrow the set (gr781824): tags AND through the
    shared tag filter, ``q``'s terms must each appear in the title."""
    clauses = [
        "r.kind = 'todo'",
        "r.retired_at IS NULL",
        secret_fence("r", path="todo_views"),
        f"NOT {direction_todo_sql('r')}",
        "COALESCE("
        "(SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
        " WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),"
        " 'open') = ANY(%s)",
    ]
    params: list[Any] = [sorted(statuses)]
    tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
    if tag_frag:
        clauses.append(tag_frag)
        params.extend(tag_params)
    q_clauses, q_params = _q_terms_clause(q)
    clauses.extend(q_clauses)
    params.extend(q_params)
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id,
                   COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) AS status,
                   r.title
              FROM refs r
             WHERE {" AND ".join(clauses)}
             ORDER BY r.ref_id DESC
             LIMIT %s
            """,
            (*params, limit),
        ).fetchall()
    note = _filter_note(tags, q)
    if not rows:
        body = f"no todos with status in {sorted(statuses)}{note}"
        body += render_next_section(
            [
                ('search {"t": "todo", "view": "roots"}', "the strategic dashboard"),
                (
                    'create {"path": "todo/put", "text": "new task"}',
                    "create a new todo",
                ),
            ]
        )
        return Response(body=body)
    lines = [f"# {len(rows)} todo ({label}{note})"]
    sizes = store.chunks.body_byte_counts([r[0] for r in rows])
    for ref_id, status, title in rows:
        first_line = (title or "").split("\n", 1)[0]
        preview = (first_line[:80] + "…") if len(first_line) > 80 else first_line
        cell = size_cell(sizes.get(int(ref_id), 0))
        sz = f" · {cell}" if cell else ""
        lines.append(f"  {int(ref_id):>4}  [{status:<7}]  {preview}{sz}")
    body = "\n".join(lines)
    first_id = int(rows[0][0])
    body += render_next_section(
        [
            (f"{render_verb('get', 'todo', id=first_id)}", "read full todo + tags"),
            (
                f"{render_verb('tag', 'todo', id=first_id, add=['STATUS:done'])}",
                "mark a todo done (any id above)",
            ),
            ('create {"path": "todo/put", "text": "new task"}', "create a new todo"),
        ]
    )
    return Response(body=body)


def render_flat(
    store: Store,
    *,
    limit: int = 200,
    tags: list[str] | None = None,
    q: str | None = None,
    include_ref_ids: list[int] | None = None,
) -> Response:
    """``view='flat'`` / ``view='index'`` — the plain enumeration:
    every live todo, one row each with status + parent columns
    (gr489581 — finding "parentless open todos whose text starts
    with …" needed raw SQL because no flat listing existed).

    ``tags=``/``q=`` narrow the set (gr781824): tags AND through the
    shared tag filter, ``q``'s whitespace-split terms must each appear
    in the title — the every-term-must-match reading
    ``view='reto-queue'`` gives its ``q=``. A ``STATUS:`` pin (either
    polarity) lifts the implicit live-status exclusion the way it does
    the default search's. Scoped ref IDs restrict the rows before the limit."""
    clauses = [
        "r.kind = 'todo'",
        "r.retired_at IS NULL",
        secret_fence("r", path="todo_views"),
    ]
    params: list[Any] = []
    if include_ref_ids is not None:
        clauses.append("r.ref_id = ANY(%s)")
        params.append(include_ref_ids)
    if not _status_pinned(tags):
        clauses.append(
            "COALESCE("
            "(SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
            " WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),"
            " 'open') <> ALL(%s)"
        )
        params.append(sorted(views_terminal()))
    tag_frag, tag_params = build_tag_filter(tags, ref_alias="r")
    if tag_frag:
        clauses.append(tag_frag)
        params.extend(tag_params)
    q_clauses, q_params = _q_terms_clause(q)
    clauses.extend(q_clauses)
    params.extend(q_params)
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id,
                   COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) AS status,
                   CASE WHEN {secret_fence_for("r.parent_id", path="todo_views")} THEN r.parent_id END, r.title
              FROM refs r
             WHERE {" AND ".join(clauses)}
             ORDER BY r.ref_id DESC
             LIMIT %s
            """,
            (*params, limit),
        ).fetchall()
    note = _filter_note(tags, q)
    if not rows:
        return Response(body=f"no live todos{note}")
    lines = [
        f"# {len(rows)} todo (flat{note})",
        "",
        "  id | status | parent | title | size",
    ]
    sizes = store.chunks.body_byte_counts([r[0] for r in rows])
    for ref_id, status, parent_id, title in rows:
        first_line = (title or "").split("\n", 1)[0]
        preview = (first_line[:80] + "…") if len(first_line) > 80 else first_line
        cell = size_cell(sizes.get(int(ref_id), 0))
        # No trailing " | " on an empty size — the column only shows
        # when the row actually carries a ≥1 kB body.
        sz = f" | {cell}" if cell else ""
        lines.append(
            f"  {int(ref_id)} | {status} | {int(parent_id) if parent_id else '—'} "
            f"| {preview}{sz}"
        )
    return Response(body="\n".join(lines))


def views_terminal() -> frozenset[str]:
    """Terminal STATUS values hidden by the flat listing."""
    from precis.todo import TERMINAL_TODO_STATUSES

    return frozenset(str(s) for s in TERMINAL_TODO_STATUSES)


def render_waiting(store: Store) -> Response:
    """Leaves carrying any ``waiting-for:*`` tag that are still live — a
    done/won't-do/auto-timeout row keeps its tag as history, but listing it
    buried the 40 live asks in Reto's queue under 211 closed ones."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.title,
                   array_agg(t.value) AS waits
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND t.namespace = 'OPEN'
               AND t.value LIKE 'waiting-for:%%'
               AND NOT EXISTS (
                 SELECT 1 FROM ref_tags st JOIN tags s ON s.tag_id = st.tag_id
                  WHERE st.ref_id = r.ref_id AND s.namespace = 'STATUS'
                    AND s.value = ANY(%s)
               )
             GROUP BY r.ref_id, r.title
             ORDER BY r.ref_id DESC
             LIMIT 50
            """,
            (sorted(TERMINAL_TODO_STATUSES),),
        ).fetchall()
    if not rows:
        return Response(body="no waiting-for leaves")
    lines = [f"# {len(rows)} waiting"]
    sizes = store.chunks.body_byte_counts([r[0] for r in rows])
    for ref_id, title, waits in rows:
        first_line = (title or "").split("\n", 1)[0]
        wait_str = ", ".join(sorted(w for w in waits))
        cell = size_cell(sizes.get(int(ref_id), 0))
        sz = f" · {cell}" if cell else ""
        lines.append(f"{_h(ref_id):<6} {first_line:<60}  {wait_str}{sz}")
    return Response(body="\n".join(lines))


def render_blocked(store: Store) -> Response:
    """Leaves with a non-done ``blocked-by`` link, OR ``STATUS:blocked``.

    The union closes a triage hole: a leaf tagged ``STATUS:blocked``
    with no ``blocked-by`` link recorded is excluded from ``doable``
    (only open/doing pass) yet used to be invisible here too — parked
    on no surface at all, the worst state for a self-continuing tree.
    Such rows render with ``blocked-by (nothing recorded)`` so the
    missing edge is itself the visible defect to fix.

    gr656970: gripes are leaves too — a gripe with an open ``blocked-by``
    target (todo or gripe) renders here, named by the blocker handle.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.kind, r.title,
                   array_agg(l.dst_ref_id ORDER BY l.dst_ref_id)
                       FILTER (WHERE l.dst_ref_id IS NOT NULL) AS blockers,
                   array_agg(b.kind ORDER BY l.dst_ref_id)
                       FILTER (WHERE l.dst_ref_id IS NOT NULL) AS blocker_kinds
              FROM refs r
              LEFT JOIN links l
                     ON l.src_ref_id = r.ref_id AND l.relation = 'blocked-by'
                    AND EXISTS (
                        SELECT 1 FROM refs b
                         WHERE b.ref_id = l.dst_ref_id
                           AND b.retired_at IS NULL
                           AND {secret_fence("b", path="todo_views")}
                           AND COALESCE(
                                 (SELECT t.value FROM ref_tags rt
                                    JOIN tags t ON t.tag_id = rt.tag_id
                                   WHERE rt.ref_id = b.ref_id
                                     AND t.namespace = 'STATUS' LIMIT 1),
                                 'open'
                               ) NOT IN {blocker_terminal_sql()}
                    )
              LEFT JOIN refs b ON b.ref_id = l.dst_ref_id
             WHERE r.kind IN ('todo', 'gripe') AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               -- Defensive parity with render_ask_user: a terminal leaf
               -- can't normally also be STATUS:blocked (closed-prefix
               -- replace), but a direct-SQL backfill could violate that —
               -- keep finished leaves out of the triage view regardless.
               -- Terminal vocabularies differ per kind (gr520237).
               AND CASE WHEN r.kind = 'gripe' THEN
                     COALESCE(
                       (SELECT t2.value FROM ref_tags rt2
                          JOIN tags t2 ON t2.tag_id = rt2.tag_id
                         WHERE rt2.ref_id = r.ref_id
                           AND t2.namespace = 'STATUS' LIMIT 1),
                       'open'
                     ) NOT IN ('done', 'wontfix')
                   ELSE
                     COALESCE(
                       (SELECT t2.value FROM ref_tags rt2
                          JOIN tags t2 ON t2.tag_id = rt2.tag_id
                         WHERE rt2.ref_id = r.ref_id
                           AND t2.namespace = 'STATUS' LIMIT 1),
                       'open'
                     ) NOT IN ('done', 'won''t-do')
                   END
             GROUP BY r.ref_id, r.kind, r.title
            HAVING count(l.dst_ref_id) > 0
                OR (r.kind = 'todo' AND EXISTS (
                    SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = r.ref_id
                       AND t.namespace = 'STATUS' AND t.value = 'blocked'
                ))
             ORDER BY r.ref_id DESC
             LIMIT 50
            """,
        ).fetchall()
    if not rows:
        return Response(body="no blocked leaves")
    lines = [f"# {len(rows)} blocked"]
    sizes = store.chunks.body_byte_counts([r[0] for r in rows])
    for ref_id, kind, title, blockers, blocker_kinds in rows:
        first_line = (title or "").split("\n", 1)[0]
        blocker_ids = (
            ", ".join(
                # A blocker can be any kind — one with no registered
                # handle code (``se``…) falls back to ``kind:id`` like
                # the work board's ``after`` builder, never a KeyError.
                handle_registry.try_format(k, i) or f"{k}:{i}"
                for k, i in zip(blocker_kinds, blockers or (), strict=True)
            )
            if blockers
            else "(nothing recorded — add a blocked-by link)"
        )
        cell = size_cell(sizes.get(int(ref_id), 0))
        sz = f" · {cell}" if cell else ""
        lines.append(
            f"{_h(ref_id, kind=kind):<6} {first_line:<60}  blocked-by {blocker_ids}{sz}"
        )
    return Response(body="\n".join(lines))


def render_ask_user(store: Store) -> Response:
    """Leaves carrying the ``ask-user`` / ``ask-user:*`` open tag.

    The render is intentionally compact — chatter renders this into
    the preamble as a "Pending asks" block (slice 2).
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT DISTINCT r.ref_id, r.title, r.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND t.namespace = 'OPEN'
               AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) NOT IN ('done', 'won''t-do')
             ORDER BY r.created_at DESC
             LIMIT 50
            """,
        ).fetchall()
    if not rows:
        return Response(body="no pending asks")
    lines = [f"# {len(rows)} pending ask{'' if len(rows) == 1 else 's'}"]
    lines.append("")
    for ref_id, title, _created_at in rows:
        first_line = (title or "").split("\n", 1)[0]
        if len(first_line) > 70:
            first_line = first_line[:70].rstrip() + "…"
        lines.append(f"{_h(ref_id):<6} {first_line}")
    body = "\n".join(lines)
    first_ask_id = int(rows[0][0])
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'todo', id=first_ask_id)}",
                "read the ask + its ancestry",
            ),
            (
                f"{render_verb('tag', 'todo', id=first_ask_id, add=['STATUS:done'])}",
                "resolve the ask (any id above)",
            ),
        ]
    )
    return Response(body=body)


# ── view: rescue ───────────────────────────────────────────────


#: STATUS values that take a rescued node off the queue, todo and gripe
#: terminals in one set — a closed node leaves whatever its kind.
_RESCUE_TERMINAL = ("done", "won't-do", "abandoned", "wontfix", "auto-timeout")


def _sig_gripes_for(store: Store, ref_ids: list[int]) -> dict[int, int]:
    """todo id → the live signature gripe it is ``related-to``
    (``rescue-sig:*``-tagged), the lowest id winning."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT l.src_ref_id, l.dst_ref_id
              FROM links l
              JOIN refs g ON g.ref_id = l.dst_ref_id AND g.kind = 'gripe'
             WHERE l.src_ref_id = ANY(%s) AND l.relation = 'related-to'
               AND {secret_fence_for("l.src_ref_id", path="todo_views")}
               AND g.retired_at IS NULL
               AND {secret_fence("g", path="todo_views")}
               AND EXISTS (SELECT 1 FROM ref_tags rt
                             JOIN tags t ON t.tag_id = rt.tag_id
                            WHERE rt.ref_id = g.ref_id AND t.namespace = 'OPEN'
                              AND t.value LIKE 'rescue-sig:%%')
             ORDER BY l.dst_ref_id
            """,
            (ref_ids,),
        ).fetchall()
    out: dict[int, int] = {}
    for src, dst in rows:
        out.setdefault(int(src), int(dst))
    return out


def _rescue_rows(store: Store) -> list[dict[str, Any]]:
    """Every live todo or gripe carrying an open ``rescue:<class>`` tag,
    class then id order. ``cls`` is the tag's class; ``sig`` is the
    linked signature gripe for a todo (``None`` for a gripe — it is its
    own signature gripe, and for a plan root, which is never linked)."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.kind, r.title, min(t.value) AS rescue_tag
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind IN ('todo', 'gripe') AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND t.namespace = 'OPEN' AND t.value LIKE 'rescue:%%'
               AND COALESCE(
                     (SELECT s.value FROM ref_tags rs
                        JOIN tags s ON s.tag_id = rs.tag_id
                       WHERE rs.ref_id = r.ref_id AND s.namespace = 'STATUS'
                       LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             GROUP BY r.ref_id, r.kind, r.title
             ORDER BY rescue_tag, r.ref_id
            """,
            (list(_RESCUE_TERMINAL),),
        ).fetchall()
    out: list[dict[str, Any]] = [
        {
            "id": int(ref_id),
            "kind": str(kind),
            "cls": str(rescue_tag)[len("rescue:") :],
            "title": str(title or ""),
        }
        for ref_id, kind, title, rescue_tag in rows
    ]
    sigs = _sig_gripes_for(store, [r["id"] for r in out if r["kind"] == "todo"])
    for r in out:
        r["sig"] = sigs.get(r["id"])
    return out


def _rescue_line(r: dict[str, Any]) -> str:
    """``<handle> <class> — <title> · sig gr<id>`` (the sig cell only
    when the row is linked to a signature gripe)."""
    first = r["title"].split("\n", 1)[0]
    if len(first) > 56:
        first = first[:56].rstrip() + "…"
    sig = f" · sig {_h(r['sig'], 'gripe')}" if r.get("sig") else ""
    return f"{_h(r['id'], r['kind']):<6} {r['cls']:<14} — {first}{sig}"


def render_rescue(store: Store) -> Response:
    """``search(kind='todo', view='rescue')`` — the rescue queue
    (td574946 S1): every live node in rescue grouped by class, a todo's
    line naming the signature gripe it joined."""
    rows = _rescue_rows(store)
    if not rows:
        body = "no node in rescue"
        body += render_next_section(
            [
                ('search {"t": "todo", "view": "work"}', "the board these sit in"),
            ]
        )
        return Response(body=body)
    lines = [f"# rescue ({len(rows)})"]
    for cls in dict.fromkeys(r["cls"] for r in rows):
        group = [r for r in rows if r["cls"] == cls]
        lines.append("")
        lines.append(f"{cls} ({len(group)})")
        lines.extend(f"  {_rescue_line(r)}" for r in group)
    body = "\n".join(lines)
    first = rows[0]
    body += render_next_section(
        [
            (
                f"{render_verb('get', first['kind'], id=first['id'])}",
                "a rescued node with its evidence comment",
            ),
            (
                'get {"path": "gripe/get", "id": "<N>"}',
                "the signature gripe a row names",
            ),
        ]
    )
    return Response(body=body)


# ── view: attention (ask-user + child-failed parents) ──────────


def render_attention(store: Store) -> Response:
    """Union of every signal that needs the owner's attention.

    Signal sources (Slice 5+):

    * **ask-user** leaves — work parked on the owner's Discord reply
      (Slice 1; ``view='ask-user'`` covers this in isolation).
    * **child-failed parents** — todos carrying ``child-failed:<job_id>``
      open tags because a child ``kind='job'`` ref hit
      ``STATUS:failed``. The owner (asa-bot) decides next move:
      retry, switch executor, ask the user.
    * **halted leaves** — todos carrying the explicit ``halt`` open
      tag (owner-applied "robot stay away", or worker-applied
      escalation). The doable view skips them entirely so they'd
      otherwise vanish from the rotation; surfacing them here keeps
      them visible until the owner lifts the tag.
    * Future tags (``escalated:*``, ``human-review:*``) slot into the
      same renderer with one more ``LIKE`` clause.

    The chatter preamble renders this alongside the doable queue
    so the owner sees all of "what needs me" in one block. ``view='doable'``
    excludes all four signal classes via the
    ``_DOABLE_EXCLUSION_TAGS`` registry, so the two surfaces are
    disjoint by construction.
    """
    asks = _attention_ask_user(store)
    child_failed = _attention_child_failed(store)
    halted = _attention_halted(store)
    unminted = _attention_unminted(store)
    total = len(asks) + len(child_failed) + len(halted) + len(unminted)
    if total == 0:
        body = "no todos need attention"
        body += render_next_section(
            [
                ('search {"t": "todo", "view": "doable"}', "see the doable queue"),
                ('search {"t": "todo", "view": "roots"}', "see strategic dashboard"),
            ]
        )
        return Response(body=body)
    lines: list[str] = [f"# {total} todo{'' if total == 1 else 's'} need attention"]
    if asks:
        lines.append("")
        lines.append(f"## Ask user ({len(asks)})")
        lines.append("")
        for a in asks:
            first = (a["title"] or "").split("\n", 1)[0]
            if len(first) > 76:
                first = first[:76].rstrip() + "…"
            lines.append(f"{_h(a['id']):<6} {first}")
    if child_failed:
        lines.append("")
        lines.append(f"## Child-failed parents ({len(child_failed)})")
        lines.append("")
        for f in child_failed:
            first = (f["title"] or "").split("\n", 1)[0]
            if len(first) > 70:
                first = first[:70].rstrip() + "…"
            lines.append(f"{_h(f['id']):<6} {first}")
            for tag in f["child_failed_tags"]:
                # Strip ``child-failed:`` prefix → the bare job id.
                job_id = tag.removeprefix("child-failed:")
                lines.append(
                    f"      {_h(job_id, 'job')}: {f['reasons'].get(job_id, '(no event chunk yet)')}"
                )
    if halted:
        lines.append("")
        lines.append(f"## Halted ({len(halted)})")
        lines.append("")
        for h in halted:
            first = (h["title"] or "").split("\n", 1)[0]
            if len(first) > 76:
                first = first[:76].rstrip() + "…"
            lines.append(f"{_h(h['id']):<6} {first}")
            if h["reasons"]:
                lines.append(f"      reason: {', '.join(h['reasons'])}")
            if h.get("budget_usd") is not None:
                lines.append(f"      budget: ${h['budget_usd']:.2f} (granted)")
    if unminted:
        lines.append("")
        lines.append(f"## Executor todo, no job minted ({len(unminted)})")
        lines.append("")
        for u in unminted:
            first = (u["title"] or "").split("\n", 1)[0]
            if len(first) > 60:
                first = first[:60].rstrip() + "…"
            lines.append(f"{_h(u['id']):<6} {first}  (open {u['age_min']} min)")
    body = "\n".join(lines)
    # Pick a concrete id from whichever signal actually surfaced above —
    # ``total > 0`` guarantees at least one of the four lists is non-empty.
    first_id = (
        asks[0]["id"]
        if asks
        else (
            child_failed[0]["id"]
            if child_failed
            else (halted[0]["id"] if halted else unminted[0]["id"])
        )
    )
    nav: list[tuple[str, str]] = [
        (
            f"{render_verb('get', 'todo', id=first_id)}",
            "read the leaf + its ancestry chain to triage",
        ),
    ]
    if child_failed:
        # The real tag *value* — producers write the bare job id, not the
        # ``jb<id>`` handle rendered above, so substituting the printed
        # handle here would silently clear nothing.
        first_cf = child_failed[0]
        first_bubble_tag = first_cf["child_failed_tags"][0]
        nav.append(
            (
                f"{render_verb('tag', 'todo', id=first_cf['id'], remove=[first_bubble_tag])}",
                "after deciding to retry: clear the bubble flag",
            )
        )
    if halted:
        nav.append(
            (
                f"{render_verb('tag', 'todo', id=halted[0]['id'], remove=['halt'])}",
                "lift the halt (owner-only; resumes doable / dispatch)",
            )
        )
    body += render_next_section(nav)
    return Response(body=body)


#: Minutes an executor-bearing ``STATUS:open`` todo may sit with no live
#: child job before it counts as a stalled mint (gr453861). The minter pass
#: runs once per sequential SYS cycle, so 15-18 min of latency is normal on
#: a busy cluster; 30 min separates "has not come round yet" from "dispatch
#: is stalled".
UNMINTED_ALERT_MIN = 30

#: Job statuses that no longer count as a live child (mirrors
#: ``handlers.job._TERMINAL_STATUSES``).
_JOB_TERMINAL = ("succeeded", "failed", "cancelled", "timed-out")


def _attention_unminted(
    store: Store, *, threshold_min: int = UNMINTED_ALERT_MIN
) -> list[dict[str, Any]]:
    """Open todos with ``meta.executor`` and no non-terminal child job.

    Read-only detector for gr453861: "the minter has not passed yet" and
    "dispatch is stalled" look identical on the todo, so anything older
    than ``threshold_min`` minutes is surfaced with its age. Returns
    ``{id, title, age_min}`` dicts, oldest first.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.title,
                   (EXTRACT(EPOCH FROM (now() - r.created_at)) / 60)::int
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND COALESCE(r.meta->>'executor', '') <> ''
               -- A recurring todo has no live job between cron ticks by design.
               AND NOT (COALESCE(r.meta, '{{}}'::jsonb) ? 'schedule')
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) = 'open'
               AND r.created_at < now() - make_interval(mins => %s)
               AND NOT EXISTS (
                     SELECT 1 FROM refs c
                      WHERE c.parent_id = r.ref_id AND c.kind = 'job'
                        AND c.retired_at IS NULL
                        AND {secret_fence("c", path="todo_views")}
                        AND COALESCE(
                              (SELECT t3.value FROM ref_tags rt3
                                 JOIN tags t3 ON t3.tag_id = rt3.tag_id
                                WHERE rt3.ref_id = c.ref_id AND t3.namespace = 'STATUS' LIMIT 1),
                              'queued'
                            ) <> ALL(%s)
                   )
               -- A parent waiting on live child todos is not a stalled mint:
               -- dispatch withholds its job until they resolve (the
               -- autocatpath aggregate waits on its seed todos this way).
               AND NOT EXISTS (
                     SELECT 1 FROM refs ct
                      WHERE ct.parent_id = r.ref_id AND ct.kind = 'todo'
                        AND ct.retired_at IS NULL
                        AND {secret_fence("ct", path="todo_views")}
                        AND COALESCE(
                              (SELECT t4.value FROM ref_tags rt4
                                 JOIN tags t4 ON t4.tag_id = rt4.tag_id
                                WHERE rt4.ref_id = ct.ref_id
                                  AND t4.namespace = 'STATUS' LIMIT 1),
                              'open'
                            ) <> ALL(%s)
                   )
             ORDER BY r.created_at
             LIMIT 50
            """,
            (threshold_min, list(_JOB_TERMINAL), sorted(TERMINAL_TODO_STATUSES)),
        ).fetchall()
    return [{"id": int(r[0]), "title": r[1], "age_min": int(r[2])} for r in rows]


def _attention_ask_user(store: Store) -> list[dict[str, Any]]:
    """Same shape as ``render_ask_user`` data, but as dicts.

    Splitting the data side from the render side keeps
    ``render_attention`` from re-querying the same rows
    ``render_ask_user`` already knows how to fetch.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT DISTINCT r.ref_id, r.title, r.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND t.namespace = 'OPEN'
               AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) NOT IN ('done', 'won''t-do')
             ORDER BY r.created_at DESC
             LIMIT 50
            """,
        ).fetchall()
    return [{"id": int(r[0]), "title": r[1], "created_at": r[2]} for r in rows]


def _attention_halted(store: Store) -> list[dict[str, Any]]:
    """Open todos carrying ``halt`` or ``halt:<reason>``.

    Bare ``halt`` = owner-applied "robot stay away."
    ``halt:<reason>`` = system-applied self-halt with a reason
    (``halt:cost-cap``, ``halt:tick-cap``, ``halt:planner-stuck``).
    Both surface here; the reason (if present) is rendered alongside
    the title so the operator sees *why* without a follow-up lookup.

    Also carries ``meta.budget_usd`` (gr332026) when set — the
    per-todo cost-cap grant the owner used to lift a ``cost-cap``
    halt without touching the fleet-wide default, so the grant is
    visible right where the halt shows up rather than requiring a
    separate ``get()`` to discover.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.title, r.created_at, r.meta->>'budget_usd',
                   array_agg(t.value ORDER BY t.value) AS halt_tags
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND t.namespace = 'OPEN'
               AND (t.value = 'halt' OR t.value LIKE 'halt:%%')
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) NOT IN ('done', 'won''t-do')
             GROUP BY r.ref_id, r.title, r.created_at, r.meta
             ORDER BY r.created_at DESC
             LIMIT 50
            """,
        ).fetchall()
    out: list[dict[str, Any]] = []
    for ref_id, title, created_at, budget_usd_raw, halt_tags in rows:
        reasons: list[str] = []
        for t in halt_tags or []:
            t_str = str(t)
            if t_str.startswith("halt:"):
                reasons.append(t_str.removeprefix("halt:"))
        budget_usd: float | None
        try:
            budget_usd = float(budget_usd_raw) if budget_usd_raw is not None else None
        except (TypeError, ValueError):
            # Same defensive stance as the guardrail reader: a malformed
            # stored value is display-only here, so just hide it rather
            # than raising out of a search() call.
            budget_usd = None
        out.append(
            {
                "id": int(ref_id),
                "title": title,
                "created_at": created_at,
                "reasons": reasons,
                "budget_usd": budget_usd,
            }
        )
    return out


def _attention_child_failed(store: Store) -> list[dict[str, Any]]:
    """Parents tagged ``child-failed:<job_id>``. One row per parent.

    For each parent collects every ``child-failed:<job_id>`` tag,
    plus the most recent ``job_event`` chunk text on each named
    job (truncated) so the digest shows *why* without an extra
    round-trip.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.title,
                   array_agg(t.value ORDER BY t.value) AS bubble_tags
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {secret_fence("r", path="todo_views")}
               AND t.namespace = 'OPEN'
               AND t.value LIKE 'child-failed:%%'
               AND NOT EXISTS (
                   SELECT 1 FROM refs job
                    WHERE job.ref_id::text = split_part(t.value, ':', 2)
                      AND NOT {secret_fence("job", path="todo_views")}
               )
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) NOT IN ('done', 'won''t-do')
             GROUP BY r.ref_id, r.title
             ORDER BY r.ref_id DESC
             LIMIT 50
            """,
        ).fetchall()
    out: list[dict[str, Any]] = []
    for ref_id, title, bubble_tags in rows:
        tag_list = [str(t) for t in bubble_tags or []]
        job_ids: list[int] = []
        for t in tag_list:
            suffix = t.removeprefix("child-failed:")
            try:
                job_ids.append(int(suffix))
            except ValueError:
                continue
        reasons = _latest_job_event_reasons(store, job_ids) if job_ids else {}
        out.append(
            {
                "id": int(ref_id),
                "title": title,
                "child_failed_tags": tag_list,
                "reasons": reasons,
            }
        )
    return out


def _latest_job_event_reasons(store: Store, job_ids: list[int]) -> dict[str, str]:
    """Return ``{job_id_str: latest job_event text}`` for the given jobs.

    Truncated to ~120 chars per reason so the attention digest stays
    readable. Jobs without an event chunk silently drop out.
    """
    if not job_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT DISTINCT ON (c.ref_id) c.ref_id, c.text
              FROM chunks c
             WHERE c.ref_id = ANY(%s)
               AND {secret_fence_for("c.ref_id", path="todo_views")}
               AND c.chunk_kind = 'job_event'
             ORDER BY c.ref_id, c.ord DESC
            """,
            (job_ids,),
        ).fetchall()
    out: dict[str, str] = {}
    for ref_id, text in rows:
        s = (text or "").split("\n", 1)[0]
        if len(s) > 120:
            s = s[:120].rstrip() + "…"
        out[str(int(ref_id))] = s
    return out


# ── walk-on-read ancestry (used by handler.get) ────────────────────


def render_ancestry_section(store: Store, ref_id: int) -> str:
    """Render the breadcrumb section appended to ``get(kind='todo', id=N)``.

    Returns ``""`` when the ref is a root (nothing above to show).
    Otherwise prints the title chain root → leaf with a level marker
    on each level. The renderer keeps things short — depth-10 wall
    means a sane chain is ~5-6 lines of output.
    """
    chain = _ancestor_chain(store, ref_id)
    if len(chain) <= 1:
        return ""
    lines = ["", "Ancestry:"]
    for i, node in enumerate(chain):
        depth = i
        indent = "  " * depth
        level_tag = node["level"]
        title = node["title"] or ""
        marker = "→" if node["id"] == ref_id else "└─"
        lines.append(f"{indent}{marker} {_h(node['id'])} [{level_tag}] {title}")
    return "\n".join(lines)


__all__ = [
    "render_ancestry_section",
    "render_ask_user",
    "render_attention",
    "render_blocked",
    "render_doable",
    "render_rescue",
    "render_roots",
    "render_strategic",
    "render_tree",
    "render_waiting",
]


# Surface BadInput so static analyzers don't complain when the
# handler only re-uses it through this module.
_ = BadInput
