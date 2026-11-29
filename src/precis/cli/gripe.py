"""``precis gripes`` — DEPRECATED dump of filed gripes.

Was the v0 human-triage path when ``gripe`` was a write-only kind
on the MCP surface. As of migration 0005 gripe is a full
first-class kind — ``get(kind='gripe', id=N)`` reads the title card
(``view='body'`` / ``view='comments'`` go deeper), ``search(kind='gripe', q=...)`` finds matches
by text or tag, ``tag``/``link``/``delete`` work normally. This
CLI duplicates that surface from the terminal and will be
removed in a follow-up release.

The implementation is preserved verbatim so existing shell
scripts keep working; only the entry point prints a one-line
deprecation notice to stderr.

``--summary`` is not deprecated: it prints the one-line open-gripe
digest (``N open · M older than 3d · oldest grX (D days)``) that the
session-start hook shows, and nothing else. ``--note TEXT --ids N,M``
is not deprecated either: it comments TEXT on each listed gripe that
does not already carry it (scripts/gripe-note's one prod call after a
landing or deploy) and prints one summary line. ``--verify-list`` /
``--verify-done TEXT --ids N,M`` are scripts/gripe-validate's two prod
calls (gr541800): list the STATUS:verify gripes with their resolved sha,
then close the ones whose sha reached origin/prod.
``--fix-open --ids N,M`` is the pre-resolve read for
scripts/lib/land_notify.py (gr686283): one
JSON line per named gripe whose fix build is still in flight. ``--shorten-titles``
is the one-time short-title gardening pass (:func:`shorten_titles`); it
only lists unless ``--apply`` is given.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from typing import Any

import psycopg

from precis.cli._common import bind_process_store, resolve_dsn


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the ``gripes`` subparser on ``sub``."""
    dp = sub.add_parser(
        "gripes",
        help="Dump all filed gripes for human triage.",
        description=(
            "Dump every filed gripe. The gripe kind is write-only from "
            "the agent surface; this CLI is the human read/triage path."
        ),
    )
    dp.add_argument("--database-url", default=None)
    dp.add_argument(
        "--include-deleted",
        action="store_true",
        help=(
            "Also print soft-deleted gripes (tombstones retained for "
            "audit are normally hidden)."
        ),
    )
    dp.add_argument(
        "--only-deleted",
        action="store_true",
        help="Print only soft-deleted gripes (implies --include-deleted).",
    )
    dp.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
    )
    dp.add_argument(
        "--oldest-first",
        action="store_true",
        help="Walk the backlog in filed order (default: newest first).",
    )
    dp.add_argument(
        "--summary",
        action="store_true",
        help="Print only the one-line open-gripe digest (session-start hook).",
    )
    dp.add_argument(
        "--note",
        default=None,
        metavar="TEXT",
        help="Comment TEXT on each --ids gripe that lacks it (scripts/gripe-note).",
    )
    dp.add_argument(
        "--ids",
        default="",
        help=(
            "Comma-separated gripe ids for --note / --verify-done "
            "(or to scope --shorten-titles)."
        ),
    )
    dp.add_argument(
        "--verify-list",
        action="store_true",
        help=(
            "Print one JSON line {id, status, sha, held, check, check_why, "
            "dark} per live verify-state gripe (auto_verify, user_verify, "
            "legacy verify); sha is from its newest 'resolved: <sha>' / "
            "'fix-sha: <sha>' comment, held is the hold:no-autoclose tag, "
            "check flags a prod-check line the autoclose pass can evaluate "
            "(it owns the close), check_why names why a check line it "
            "cannot evaluate falls back to the sha close, dark names the "
            "service a live-when:<service> gripe waits on while it is lit "
            "nowhere (scripts/gripe-validate). Read-only."
        ),
    )
    dp.add_argument(
        "--verify-done",
        default=None,
        metavar="TEXT",
        help=(
            "Comment TEXT ({sha} = the gripe's own resolved sha) and tag "
            "STATUS:done on each --ids gripe still at an auto-verify status "
            "(scripts/gripe-validate)."
        ),
    )
    dp.add_argument(
        "--verify-ask",
        action="store_true",
        help=(
            "Sync the one ask-user todo for user_verify gripes: close "
            "covered gripes on an answered ask, mint/refresh the ask "
            "(scripts/gripe-validate, gripe_validate job)."
        ),
    )
    dp.add_argument(
        "--spec-list",
        action="store_true",
        help="Print one gripe id per line per live STATUS:needs_spec gripe.",
    )
    dp.add_argument(
        "--spec-done",
        default=None,
        metavar="TEXT",
        help=(
            "Comment TEXT and tag STATUS:done on each --ids gripe still at "
            "STATUS:needs_spec (scripts/gripe-validate spec check)."
        ),
    )
    dp.add_argument(
        "--fix-open",
        action="store_true",
        help=(
            'With --ids: print one JSON line {"id": N, "builds": [root...]} '
            "per named gripe whose fix build is still in flight (a live plan "
            "root related-to the gripe with a non-terminal build node — "
            "gripe_dispatch.open_build_roots). The pre-resolve read for "
            "scripts/lib/land_notify.py (gr686283). Read-only; gripes with no open "
            "build print nothing."
        ),
    )
    dp.add_argument(
        "--shorten-titles",
        action="store_true",
        help=(
            "List open gripes whose title is longer than the short-title cap "
            "with the derived title; writes nothing without --apply."
        ),
    )
    dp.add_argument(
        "--apply",
        action="store_true",
        help="With --shorten-titles: store each title, old title in a comment.",
    )
    dp.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Cap the number of gripes printed (default: no limit).",
    )
    return dp


def run(args: argparse.Namespace) -> None:
    """Implements ``precis gripes``."""
    from precis.config import load_config
    from precis.store import Store

    if args.summary:
        _print_summary(args)
        return
    if (
        args.verify_list
        or args.verify_done is not None
        or args.verify_ask
        or args.spec_list
        or args.spec_done is not None
        or getattr(args, "fix_open", False)
    ):
        store = Store.connect(resolve_dsn(args.database_url, cfg=load_config()))
        bind_process_store(store)
        try:
            ids = [int(i) for i in args.ids.replace(" ", "").split(",") if i]
            if getattr(args, "fix_open", False):
                if not ids:
                    print("--fix-open needs --ids N,M", file=sys.stderr)
                    sys.exit(2)
                for gid, roots in sorted(fix_open(store, ids).items()):
                    print(json.dumps({"id": gid, "builds": roots}))
            elif args.verify_list:
                vrows = verify_list(store)
                held = hold_set(store, [g for g, _st, _s in vrows])
                cmap = check_map(store, [g for g, _st, _s in vrows])
                dmap = dark_map(store, [g for g, _st, _s in vrows])
                for gid, status, sha in vrows:
                    print(
                        json.dumps(
                            {
                                "id": gid,
                                "status": status,
                                "sha": sha,
                                "held": gid in held,
                                "check": gid in cmap and cmap[gid] is None,
                                "check_why": cmap.get(gid),
                                "dark": dmap.get(gid),
                            }
                        )
                    )
            elif args.verify_done is not None:
                print(verify_done(store, args.verify_done, ids))
            elif args.verify_ask:
                print(user_verify_sync(store))
            elif args.spec_list:
                for gid in spec_list(store):
                    print(gid)
            else:
                print(
                    verify_done(
                        store,
                        args.spec_done,
                        ids,
                        statuses=(NEEDS_SPEC_STATUS,),
                    )
                )
        finally:
            store.close()
        return
    if args.note is not None:
        ids = [int(i) for i in args.ids.replace(" ", "").split(",") if i]
        store = Store.connect(resolve_dsn(args.database_url, cfg=load_config()))
        bind_process_store(store)
        try:
            print(note_gripes(store, args.note, ids))
        finally:
            store.close()
        return
    if args.shorten_titles:
        store = Store.connect(resolve_dsn(args.database_url, cfg=load_config()))
        bind_process_store(store)
        try:
            ids = [int(i) for i in args.ids.replace(" ", "").split(",") if i]
            for line in shorten_titles(
                store, apply=args.apply, limit=args.limit, ids=ids or None
            ):
                print(line)
        finally:
            store.close()
        return

    print(
        "precis gripes: DEPRECATED — gripe is now a full MCP kind. "
        "Use get(kind='gripe', id=N) / search(kind='gripe', q=...). "
        "This CLI will be removed in a follow-up release.",
        file=sys.stderr,
    )

    cfg = load_config()
    dsn = resolve_dsn(args.database_url, cfg=cfg)

    include_deleted = args.include_deleted or args.only_deleted

    clauses = ["kind = %s"]
    params: list[Any] = ["gripe"]
    if args.only_deleted:
        clauses.append("retired_at IS NOT NULL")
    elif not include_deleted:
        clauses.append("retired_at IS NULL")

    order = "ASC" if args.oldest_first else "DESC"
    sql = (
        "SELECT ref_id, title, created_at, updated_at, retired_at "
        "FROM refs WHERE " + " AND ".join(clauses) + f" ORDER BY ref_id {order}"
    )
    if args.limit is not None:
        if args.limit < 0:
            print("--limit must be >= 0", file=sys.stderr)
            sys.exit(2)
        sql += " LIMIT %s"
        params.append(args.limit)

    store = Store.connect(dsn)
    bind_process_store(store)
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()

        if args.format == "json":
            for row in rows:
                print(json.dumps(_row_to_json(row)))
            return

        # text format
        if not rows:
            scope = "gripes (incl. deleted)" if include_deleted else "live gripes"
            print(f"no {scope} on file")
            return

        total_live = sum(1 for r in rows if r[4] is None)
        total_deleted = len(rows) - total_live
        header_parts = [f"{len(rows)} gripe(s)"]
        if include_deleted:
            header_parts.append(f"live={total_live}")
            header_parts.append(f"deleted={total_deleted}")
        print(f"# {' '.join(header_parts)}")
        print()
        for row in rows:
            _print_text(row)
    finally:
        store.close()


def _print_summary(args: argparse.Namespace) -> None:
    from precis.config import load_config
    from precis.handlers.gripe import _OPEN_EXCLUDED_TAGS, age_summary
    from precis.store import Store

    store = Store.connect(resolve_dsn(args.database_url, cfg=load_config()))
    bind_process_store(store)
    try:
        # "open" is the live cohort — every non-terminal STATUS, the
        # same set get(kind='gripe', id='/open') lists (gr530682).
        line = age_summary(store, [], exclude_tags=sorted(_OPEN_EXCLUDED_TAGS))
        print(f"gripes: {line} — get(kind='gripe', id='/open')")
    finally:
        store.close()


def note_gripes(store: Any, text: str, ids: list[int]) -> str:
    """Comment ``text`` on each gripe in ``ids`` unless it already has it.

    Returns ``commented grA grB · already had it: grC · not found: grD``
    (empty groups omitted). A soft-deleted or unknown id is "not found";
    a refused comment is reported under "failed", never raised.
    """
    from precis.dispatch import Hub
    from precis.errors import PrecisError
    from precis.handlers.gripe import GripeHandler

    handler = GripeHandler(hub=Hub(store=store))
    groups: dict[str, list[str]] = {
        "commented": [],
        "already had it:": [],
        "not found:": [],
        "failed:": [],
    }
    for gid in ids:
        if store.get_ref(kind="gripe", id=gid) is None:
            groups["not found:"].append(f"gr{gid}")
            continue
        existing = {
            c.text.strip()
            for c in store.chunks.list_chunks_for_ref(gid)
            if c.chunk_kind == "gripe_comment"
        }
        if text.strip() in existing:
            groups["already had it:"].append(f"gr{gid}")
            continue
        try:
            handler.put(id=gid, text=text)
        except PrecisError as e:
            groups["failed:"].append(f"gr{gid} ({type(e).__name__})")
            continue
        groups["commented"].append(f"gr{gid}")
    return " · ".join(
        f"{label} {' '.join(items)}" for label, items in groups.items() if items
    )


#: The sha a verify gripe waits on: ``resolved: <sha>`` (scripts/ship's
#: land note, a builder's close) or ``fix-sha: <sha>`` (the triage worker).
_VERIFY_SHA_RE = re.compile(r"^\s*(?:resolved|fix-sha):\s*([0-9a-f]{7,40})\b")

#: The verify cohort (gr543584): ``auto_verify`` is checked by the
#: deploy-time validator, ``user_verify`` waits on a human check;
#: ``verify`` is the legacy spelling of ``auto_verify``.
AUTO_VERIFY_STATUSES: tuple[str, ...] = ("auto_verify", "verify")
USER_VERIFY_STATUS = "user_verify"
NEEDS_SPEC_STATUS = "needs_spec"
#: Every status ``--verify-list`` reports, in query order.
VERIFY_STATUSES: tuple[str, ...] = (*AUTO_VERIFY_STATUSES, USER_VERIFY_STATUS)


def verify_sha(store: Any, gid: int) -> str | None:
    """The sha in the newest comment of ``gid`` that names one, else None."""
    comments = sorted(
        (
            c
            for c in store.chunks.list_chunks_for_ref(gid)
            if c.chunk_kind == "gripe_comment"
        ),
        key=lambda c: c.ord,
        reverse=True,
    )
    for c in comments:
        if m := _VERIFY_SHA_RE.match(c.text):
            return m.group(1)
    return None


def _status_list(store: Any, statuses: tuple[str, ...]) -> list[tuple[int, str]]:
    """Live gripe ``(id, status)`` rows for any of ``statuses``."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, t.value FROM refs r "
            "JOIN ref_tags rt ON rt.ref_id = r.ref_id "
            "JOIN tags t ON t.tag_id = rt.tag_id "
            "AND t.namespace = 'STATUS' AND t.value = ANY(%s) "
            "WHERE r.kind = 'gripe' AND r.retired_at IS NULL "
            "ORDER BY r.ref_id",
            (list(statuses),),
        ).fetchall()
    return [(int(r[0]), str(r[1])) for r in rows]


def verify_list(store: Any) -> list[tuple[int, str, str | None]]:
    """Every live verify-state gripe: ``(id, status, sha)`` (gr543584).

    ``status`` is ``auto_verify``, ``user_verify`` or the legacy
    ``verify`` (the auto cohort); ``sha`` is from its newest
    ``resolved:`` / ``fix-sha:`` comment.
    """
    return [
        (gid, status, verify_sha(store, gid))
        for gid, status in _status_list(store, VERIFY_STATUSES)
    ]


def spec_list(store: Any) -> list[int]:
    """Every live ``STATUS:needs_spec`` gripe id (gr543698)."""
    return [gid for gid, _ in _status_list(store, (NEEDS_SPEC_STATUS,))]


def fix_open(store: Any, ids: list[int]) -> dict[int, list[int]]:
    """Named gripes whose fix build is still in flight: ``{gid: [chain
    root ids]}`` (gr686283 — the pre-resolve read for
    scripts/lib/land_notify.py). The predicate is the factory's own
    :func:`precis.workers.gripe_dispatch.open_build_roots`, so "in
    flight" means exactly what dispatch means by it."""
    # Lazy: cli sits above workers in the import order (see check_map).
    from precis.workers.gripe_dispatch import open_build_roots

    return open_build_roots(store, ids)


#: The never-close mark (gr547015): a gripe carrying this (open) tag is
#: held out of the auto-verify close — the validator notes the ship
#: instead.
HOLD_NO_AUTOCLOSE_TAG = "hold:no-autoclose"


def hold_set(store: Any, ids: list[int]) -> set[int]:
    """Which of ``ids`` carry ``hold:no-autoclose`` (gr547015)."""
    if not ids:
        return set()
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT rt.ref_id FROM ref_tags rt "
            "JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE rt.ref_id = ANY(%s) AND t.value = %s",
            (list(ids), HOLD_NO_AUTOCLOSE_TAG),
        ).fetchall()
    return {int(r[0]) for r in rows}


#: The live-when prefix: a gripe tagged ``live-when:<service>`` stays out
#: of the auto-verify close while no ``service_config`` row lights the
#: service anywhere (the validator's dark-service hold).
LIVE_WHEN_PREFIX = "live-when:"


def live_when_map(store: Any, ids: list[int]) -> dict[int, str]:
    """The ``live-when:<service>`` tagged gripes among ``ids``:
    ``{gid: service}`` with the prefix stripped."""
    if not ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT rt.ref_id, t.value FROM ref_tags rt "
            "JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE rt.ref_id = ANY(%s) AND t.value LIKE %s",
            (list(ids), LIVE_WHEN_PREFIX + "%"),
        ).fetchall()
    return {int(r[0]): str(r[1]).removeprefix(LIVE_WHEN_PREFIX) for r in rows}


def dark_map(store: Any, ids: list[int]) -> dict[int, str]:
    """The dark-held subset of ``ids``: ``{gid: service}`` for every
    ``live-when:<service>`` gripe whose service no ``service_config``
    row lights anywhere (``prio > 0``). ``verify_done`` refuses those
    and ``--verify-list`` marks them ``dark``. Read errors abort validation
    so a close always requires a successful positive-priority lookup."""
    tagged = live_when_map(store, ids)
    if not tagged:
        return {}
    # Lazy: cli sits above workers in the import order; the predicate
    # module loads at call time (--verify-list / verify_done only).
    from precis.workers.service_config import service_lit_anywhere

    dark = {s for s in set(tagged.values()) if not service_lit_anywhere(store, s)}
    return {g: s for g, s in tagged.items() if s in dark}


def check_map(store: Any, ids: list[int]) -> dict[int, str | None]:
    """The check-lined gripes among ``ids``: ``{gid: None}`` when the
    ``gripe_autoclose`` pass can evaluate the line (autoclose-owned),
    ``{gid: why}`` when a check line exists but cannot be evaluated —
    that gripe is validate's to close on the sha, and ``why`` is the
    reason to name (td570413 r2). Empty while the pass is dark
    (td570413 r3: the mechanism is wholly inert). One evaluator lives
    in :func:`precis.workers.gripe_autoclose.check_lined_ids`."""
    if not ids:
        return {}
    # Lazy: cli sits above workers in the import order; the predicate
    # module loads at call time (--verify-list / verify_done only).
    from precis.workers.gripe_autoclose import check_lined_ids

    return check_lined_ids(store, ids)


def check_set(store: Any, ids: list[int]) -> set[int]:
    """The evaluable — autoclose-owned — subset of :func:`check_map`:
    the ids ``verify_done`` refuses and ``--verify-list`` marks
    ``check: true``."""
    return {g for g, why in check_map(store, ids).items() if why is None}


def verify_done(
    store: Any,
    text: str,
    ids: list[int],
    *,
    statuses: tuple[str, ...] = AUTO_VERIFY_STATUSES,
) -> str:
    """Close each ``ids`` gripe still at one of ``statuses``: comment
    ``text`` (``{sha}`` → its own verify sha) then STATUS:done, through
    the handler so the ``resolved:`` guard and the close cascade both
    run.

    Returns ``done grA grB · held: … · autoclose-owned: … · held
    (service dark): … · not verify: grC · not found: grD · failed: …``
    (empty groups omitted). A gripe that left the cohort since the list
    was read is skipped, never re-closed; a ``hold:no-autoclose``,
    autoclose-owned or dark ``live-when:<service>`` gripe is refused the
    same way — the holds live here, at the shared close boundary, so a
    stale caller's id list cannot override them.
    """
    from precis.dispatch import Hub
    from precis.errors import PrecisError
    from precis.handlers.gripe import GripeHandler

    handler = GripeHandler(hub=Hub(store=store))
    wanted = {f"STATUS:{s}" for s in statuses}
    # A ``hold:no-autoclose`` gripe is never closed by this verb
    # (gr547015) — a stale caller's id list cannot override the hold.
    # Same for a check-lined gripe (td570413): the gripe_autoclose pass
    # owns that close, so ``verify_done`` refuses it too. A
    # ``live-when:<service>`` gripe whose service is dark fleet-wide
    # waits for the light — the hold lives at this shared boundary so
    # scripts/gripe-validate's release-time call cannot close one
    # either.
    held = hold_set(store, ids) if statuses == AUTO_VERIFY_STATUSES else set()
    checked = check_set(store, ids) if statuses == AUTO_VERIFY_STATUSES else set()
    dark = dark_map(store, ids) if statuses == AUTO_VERIFY_STATUSES else {}
    groups: dict[str, list[str]] = {
        "done": [],
        "held:": [],
        "autoclose-owned:": [],
        "held (service dark):": [],
        "not verify:": [],
        "not found:": [],
        "failed:": [],
    }
    for gid in ids:
        if gid in held:
            groups["held:"].append(f"gr{gid}")
            continue
        if gid in checked:
            groups["autoclose-owned:"].append(f"gr{gid}")
            continue
        if gid in dark:
            groups["held (service dark):"].append(f"gr{gid}@{dark[gid]}")
            continue
        if store.get_ref(kind="gripe", id=gid) is None:
            groups["not found:"].append(f"gr{gid}")
            continue
        if not {str(t) for t in store.tags_for(gid)} & wanted:
            groups["not verify:"].append(f"gr{gid}")
            continue
        sha = verify_sha(store, gid) or "?"
        try:
            handler.put(id=gid, text=text.replace("{sha}", sha), tags=["STATUS:done"])
        except PrecisError as e:
            groups["failed:"].append(f"gr{gid} ({type(e).__name__})")
            continue
        groups["done"].append(f"gr{gid}")
    line = " · ".join(
        f"{label} {' '.join(items)}" for label, items in groups.items() if items
    )
    if groups["autoclose-owned:"]:
        # The refusal names the next step, not just the block (r2):
        # the check line owns the close; clearing it returns the gripe
        # to the sha path.
        line += (
            " — closes when its prod check passes after deploy; "
            "clear meta.fix.check to close on the sha alone"
        )
    return line or "nothing to do"


def resolve_gripe(store: Any, gid: int, text: str) -> bool:
    """Close one live gripe: comment ``text`` + STATUS:done through the
    handler — the ``resolved:``-newest-comment guard and the close
    cascade both run (gr519676's auto-close leg uses this; unlike
    ``verify_done`` it does not check a status cohort). Returns False
    when the put refused."""
    from precis.dispatch import Hub
    from precis.errors import PrecisError
    from precis.handlers.gripe import GripeHandler

    handler = GripeHandler(hub=Hub(store=store))
    try:
        handler.put(id=gid, text=text, tags=["STATUS:done"])
    except PrecisError:
        return False
    return True


#: ``id=N`` in a gripe create ack (``conftest.id_of``'s shape — the
#: handler's create Response carries no structured ref_id).
_CREATED_ID_RE = re.compile(r"\bid=(\d+)\b")


def comment_gripe(store: Any, gid: int, text: str) -> bool:
    """Append a comment to a gripe through the handler (no tags) —
    gr519676's auto-close uses it for the "refiled as gr<N>" pointer on
    an already-closed gripe. Returns False when the put refused."""
    from precis.dispatch import Hub
    from precis.errors import PrecisError
    from precis.handlers.gripe import GripeHandler

    handler = GripeHandler(hub=Hub(store=store))
    try:
        handler.put(id=gid, text=text)
    except PrecisError:
        return False
    return True


def file_gripe(
    store: Any,
    text: str,
    *,
    tags: list[str] | None = None,
    link: str | None = None,
    rel: str | None = None,
) -> int | None:
    """File a new gripe through the handler (``args={'new': True}`` — the
    filing is its own item, never a theme ``+1``); return its ref id,
    or ``None`` when the put refused."""
    from precis.dispatch import Hub
    from precis.errors import PrecisError
    from precis.handlers.gripe import GripeHandler

    handler = GripeHandler(hub=Hub(store=store))
    try:
        resp = handler.put(text=text, tags=tags, link=link, rel=rel, new=True)
    except PrecisError:
        return None
    m = _CREATED_ID_RE.search(resp.body)
    return int(m.group(1)) if m else None


def unpark_gripe(store: Any, gid: int, text: str) -> bool:
    """Wake a parked gripe (gr543711): comment ``text`` and flip it back
    to ``STATUS:open`` through the handler (the tag leg clears
    ``meta.until``). The comment is stamped ``unpark_notice`` so the
    ``resolved:`` close gate reads it as a system wake line, not the
    referrer's own word (gr673558). Returns False when the put
    refused."""
    from precis.dispatch import Hub
    from precis.errors import PrecisError
    from precis.handlers.gripe import (
        _PUT_COMMENT_META,
        _UNPARK_NOTICE_META,
        GripeHandler,
    )

    handler = GripeHandler(hub=Hub(store=store))
    try:
        with _PUT_COMMENT_META.bind({_UNPARK_NOTICE_META: True}):
            handler.put(id=gid, text=text, tags=["STATUS:open"])
    except PrecisError:
        return False
    return True


def verify_back(store: Any, text: str, ids: list[int]) -> str:
    """Send each ``ids`` gripe back to ``STATUS:triaged`` with comment
    ``text`` — the verify-failure path (a red release gate, gr519676).
    Returns the gripe handles moved, or '' when every put refused."""
    from precis.dispatch import Hub
    from precis.errors import PrecisError
    from precis.handlers.gripe import GripeHandler

    handler = GripeHandler(hub=Hub(store=store))
    done: list[str] = []
    for gid in ids:
        try:
            handler.put(id=gid, text=text, tags=["STATUS:triaged"])
        except PrecisError:
            continue
        done.append(f"gr{gid}")
    return "triaged " + " ".join(done) if done else ""


# ── user_verify: the one ask-user todo per deploy (gr519676) ─────────

#: ``meta.digest`` marker on the live user-verify ask todo — at most one
#: at a time (the gripe_triage ``reto:ask`` digest's shape, td541979).
_UV_DIGEST_META = "gripe_validate:user_verify"
#: ``meta.verify_gripes`` — the gripe ids the ask currently covers; a
#: pass closes the still-``user_verify`` ones once the todo is answered.
_UV_ASK_OPTIONS: tuple[str, ...] = (
    "checked — the fixes are live, close them",
    "found a problem — see my comments on the gripes",
)


def _uv_digest_rows(conn: Any) -> list[tuple[int, dict[str, Any], str]]:
    """``(todo_id, meta, status)`` for every ``meta.digest``-marked todo,
    newest first. ``status`` is its STATUS value ('' when untagged)."""
    rows = conn.execute(
        """
        SELECT r.ref_id, r.meta,
               COALESCE((SELECT t.value FROM ref_tags rt
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                 LIMIT 1), '') AS status
          FROM refs r
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND r.meta->>'digest' = %s
         ORDER BY r.ref_id DESC
        """,
        (_UV_DIGEST_META,),
    ).fetchall()
    return [(int(r[0]), dict(r[1] or {}), str(r[2])) for r in rows]


def _uv_answered(store: Any, todo_id: int, status: str) -> bool:
    """Whether the ask todo is answered: STATUS:done or a newest
    ``answer:`` comment (the ``answer`` gate's convention, plans/gates)."""
    if status == "done":
        return True
    comments = [
        c
        for c in store.chunks.list_chunks_for_ref(todo_id)
        if c.chunk_kind == "todo_comment"
    ]
    newest = max(comments, key=lambda c: (c.ord, c.id)).text if comments else ""
    return newest.lstrip().lower().startswith("answer:")


def _uv_covered(meta: dict[str, Any]) -> list[int]:
    ids = meta.get("verify_gripes")
    if not isinstance(ids, list):
        return []
    return [int(i) for i in ids if isinstance(i, int)]


def user_verify_sync(store: Any, *, head: str | None = None) -> str:
    """Sync the user-verify ask todo after a deploy (gr519676).

    Two halves, both idempotent:

    1. An answered ask (STATUS:done or a newest ``answer:`` comment)
       closes every gripe it covered that's still at ``user_verify`` —
       "they close when he answers". A superseded duplicate digest row
       is retired.
    2. One live ask todo lists the whole current ``user_verify`` cohort
       — minted when none exists, refreshed in place when the cohort or
       head changed, retired when nothing is left to check.

    Returns one summary line; writes never raise past the caller's own
    error handling (a single bad gripe skips to the report line).
    """
    from precis.errors import PrecisError
    from precis.store.types import TODO_BODY_KIND, ChunkInsert, Tag
    from precis.todo.guards import check_ask_meta

    open_ids = {gid for gid, st in _status_list(store, (USER_VERIFY_STATUS,))}
    parts: list[str] = []
    with store.tx() as conn:
        digests = _uv_digest_rows(conn)
    from precis.todo import TERMINAL_TODO_STATUSES

    live_td: tuple[int, dict[str, Any]] | None = None
    for tid, meta, status in digests:
        if _uv_answered(store, tid, status):
            covered = [g for g in _uv_covered(meta) if g in open_ids]
            if covered:
                from precis.dispatch import Hub
                from precis.handlers.gripe import GripeHandler

                handler = GripeHandler(hub=Hub(store=store))
                for gid in covered:
                    sha = verify_sha(store, gid) or "user check"
                    try:
                        handler.put(
                            id=gid,
                            text=(
                                f"resolved: {sha} — user-verified after "
                                f"deploy (td{tid} answered)"
                            ),
                            tags=["STATUS:done"],
                        )
                        open_ids.discard(gid)
                    except PrecisError:
                        continue
                parts.append(
                    f"answered td{tid}: closed " + " ".join(f"gr{g}" for g in covered)
                )
            continue
        if status in TERMINAL_TODO_STATUSES:
            # Answered-no (won't-do/auto-timeout): not an answer and not a
            # live ask — the cohort goes into a fresh mint below.
            continue
        if live_td is None:
            live_td = (tid, meta)
        else:
            with store.tx() as conn:
                store.stamp_ref_meta(tid, {"superseded_by": live_td[0]}, conn=conn)
                store.retire_ref(tid, conn=conn)
    ids = sorted(open_ids)
    head9 = (head or "")[:9]
    title = f"gripe validate: {len(ids)} user_verify gripe(s) to check after deploy"
    body_lines = [
        "Deploy-time validation parked these gripes at `STATUS:user_verify` —",
        "a human has to check each fix in prod. Answer + close this todo",
        "when checked; the still-`user_verify` gripes close `done` on the",
        "next validate pass. Retag a failed one `STATUS:triaged` first.",
        "",
    ]
    body_lines += [f"- gr{g}" for g in ids]
    body = "\n".join(body_lines) + "\n"
    ask = {
        "kind": "ruling",
        "options": list(_UV_ASK_OPTIONS),
        "blocks": "nothing",
        "context": f"{len(ids)} user_verify after deploy {head9 or '(no prod head)'}"[
            :600
        ],
    }
    check_ask_meta({"ask": ask})
    if not ids:
        if live_td is not None:
            with store.tx() as conn:
                store.stamp_ref_meta(
                    live_td[0], {"superseded_by": "empty cohort"}, conn=conn
                )
                store.retire_ref(live_td[0], conn=conn)
            parts.append(f"ask td{live_td[0]} retired (no user_verify gripes left)")
        return " · ".join(parts) if parts else "no user_verify gripes"
    if live_td is not None:
        tid, meta = live_td
        if _uv_covered(meta) == ids and (meta.get("verify_head") or "") == head9:
            parts.append(f"ask td{tid} current")
        else:
            with store.tx() as conn:
                store.chunks.set_ref_title(tid, title, source="system", conn=conn)
                store.stamp_ref_meta(
                    tid,
                    {"ask": ask, "verify_gripes": ids, "verify_head": head9},
                    conn=conn,
                )
                store.chunks.replace_body_chunk(
                    tid, body, chunk_kind=TODO_BODY_KIND, source="system", conn=conn
                )
                store.add_tag(tid, Tag.open("ask-user"), set_by="system", conn=conn)
            parts.append(f"ask td{tid} refreshed ({len(ids)})")
        return " · ".join(parts)
    meta = {
        "digest": _UV_DIGEST_META,
        "ask": ask,
        "verify_gripes": ids,
        "verify_head": head9,
    }
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="todo", slug=None, title=title, meta=meta, conn=conn
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", "open"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        store.add_tag(ref.id, Tag.open("ask-user"), set_by="system", conn=conn)
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=body, meta={"chunk_kind": TODO_BODY_KIND})],
            conn=conn,
        )
    parts.append(f"ask td{int(ref.id)} minted ({len(ids)})")
    return " · ".join(parts)


def shorten_titles(
    store: Any,
    *,
    apply: bool,
    limit: int | None = None,
    ids: list[int] | None = None,
) -> list[str]:
    """The one-time title gardening pass (gripe system batch F slice 6).

    Lists every open gripe whose title has a shorter derived form
    (:func:`precis.handlers._gripe_title.short_title`), oldest first, as
    ``grN: "old" → "new"``. With ``apply`` it first comments
    ``title shortened from: <old>`` on the gripe, then stores the new
    title, so the old one stays readable on the timeline. The last line
    counts what it found and wrote. ``ids`` restricts the pass to those
    gripes (``--ids``).
    """
    from precis.dispatch import Hub
    from precis.errors import PrecisError
    from precis.handlers._gripe_title import short_title
    from precis.handlers.gripe import GripeHandler
    from precis.store.revision_context import revision_context

    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, coalesce(r.title, '') FROM refs r "
            "JOIN ref_tags rt ON rt.ref_id = r.ref_id "
            "JOIN tags t ON t.tag_id = rt.tag_id "
            "AND t.namespace = 'STATUS' AND t.value = 'open' "
            "WHERE r.kind = 'gripe' AND r.retired_at IS NULL "
            "AND (%s::bigint[] IS NULL OR r.ref_id = ANY(%s::bigint[])) "
            "ORDER BY r.created_at, r.ref_id",
            (ids, ids),
        ).fetchall()
    handler = GripeHandler(hub=Hub(store=store))
    out: list[str] = []
    found = written = 0
    skipped: list[str] = []
    for ref_id, title in rows:
        new = short_title(title)
        if new is None or new == title:
            continue
        if limit is not None and found >= limit:
            break
        found += 1
        old = " ".join(title.split())
        out.append(f'gr{ref_id}: "{old[:100]}" → "{new}"')
        if not apply:
            continue
        # The title is derived mechanically by this pass, so it declares
        # itself ``computed`` (an operator-run gardening pass), not a human
        # or reviewer. Title first: a refused row is skipped before it
        # gets a "shortened from" comment it would not honour.
        try:
            with revision_context(
                "gripe title gardening pass",
                actor="cli:gripes --shorten-titles",
                trust_origin="computed",
                trust_actor_type="operator",
            ):
                store.update_ref(int(ref_id), title=new)
                handler.put(id=int(ref_id), text=f"title shortened from: {old}")
        except (PrecisError, psycopg.Error) as e:
            out.append(f"  failed: {type(e).__name__}")
            skipped.append(f"gr{ref_id} ({type(e).__name__}: {_first_line(e)})")
            continue
        written += 1
    verb = f"shortened {written}" if apply else "dry run, nothing written"
    out.append(f"{found} open gripe title(s) to shorten; {verb}")
    if skipped:
        out.append(f"skipped {len(skipped)}: " + " · ".join(skipped))
    return out


def _first_line(exc: BaseException) -> str:
    return (str(exc).strip().splitlines() or [""])[0][:160]


# ---------------------------------------------------------------------------
# Row formatters
# ---------------------------------------------------------------------------


def _row_to_json(row: tuple[Any, ...]) -> dict[str, Any]:
    ref_id, title, created_at, updated_at, retired_at = row
    out: dict[str, Any] = {
        "id": int(ref_id),
        "text": title,
        "created_at": _iso(created_at),
        "updated_at": _iso(updated_at),
    }
    if retired_at is not None:
        out["retired_at"] = _iso(retired_at)
    return out


def _print_text(row: tuple[Any, ...]) -> None:
    ref_id, title, created_at, _updated_at, retired_at = row
    marker = "  (deleted)" if retired_at is not None else ""
    print(f"## gripe {ref_id}  [{_iso(created_at)}]{marker}")
    print(title)
    print()


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


__all__ = ["add_parser", "run"]


def add_origin_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the non-deprecated provenance maintenance command."""
    parser = sub.add_parser(
        "gripe", help="Maintain gripe origin-class and goal tag classifications."
    )
    commands = parser.add_subparsers(dest="gripe_command", required=True)
    backfill = commands.add_parser(
        "origin-backfill",
        help="Backfill origin-class tags; --goal runs the goal: maintenance pass.",
    )
    backfill.add_argument("--apply", action="store_true")
    backfill.add_argument("--status", default="done")
    backfill.add_argument(
        "--goal",
        action="store_true",
        help="Stamp goal:<value> from thread:/cluster: tags instead of origin-class.",
    )
    backfill.add_argument("--database-url", default=None)
    return parser


def run_origin(args: argparse.Namespace) -> None:
    """Report a provenance backfill, writing only with --apply."""
    from precis.config import load_config
    from precis.store import Store

    store = Store.connect(resolve_dsn(args.database_url, cfg=load_config()))
    bind_process_store(store)
    try:
        print(
            origin_backfill(store, apply=args.apply, status=args.status, goal=args.goal)
        )
    finally:
        store.close()


def origin_backfill(
    store: Any, *, apply: bool = False, status: str = "done", goal: bool = False
) -> str:
    """Classify live unstamped gripes under row locks; dry-run writes nothing.

    ``goal=True`` runs the gr592749 pass instead: ``goal:<value>`` from
    the thread:/cluster: glob mapping (``goal_of``); every gripe gets a
    value — unmapped → ``other`` — so nothing is unclassifiable."""
    from precis.store.types import Tag
    from precis.utils.gripe_goal import GOALS, goal_of
    from precis.utils.gripe_origin_class import ORIGINS, classify_origin

    axis = "goal" if goal else "origin-class"
    counts = dict.fromkeys(GOALS if goal else ORIGINS, 0)
    unknown: list[str] = []
    with store.pool.connection() as conn, conn.transaction():
        rows = conn.execute(
            "SELECT r.ref_id, r.title, r.meta FROM refs r "
            "WHERE r.kind = %s AND r.retired_at IS NULL "
            "AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = %s AND t.value = %s) "
            "ORDER BY r.ref_id FOR UPDATE",
            ("gripe", "STATUS", status),
        ).fetchall()
        for gid, title, meta in rows:
            pairs = conn.execute(
                "SELECT t.namespace, t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
                "WHERE rt.ref_id = %s",
                (gid,),
            ).fetchall()
            tags = [
                value if ns in {"OPEN", "FLAG"} else f"{ns}:{value}"
                for ns, value in pairs
            ]
            if any(t.startswith(f"{axis}:") for t in tags):
                continue
            value = (
                goal_of(tags)
                if goal
                else classify_origin(tags, title or "", (meta or {}).get("filed_by"))
            )
            if value is None:
                unknown.append(f"gr{gid}")
                continue
            counts[value] += 1
            if apply:
                store.add_tag(
                    gid, Tag.open(f"{axis}:{value}"), set_by="system", conn=conn
                )
    mode = "applied" if apply else "dry-run"
    if goal:
        return f"{mode} goal: {counts}"
    return f"{mode}: {counts}; unclassified ({len(unknown)}): {chr(32).join(unknown)}"
