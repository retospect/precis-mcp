"""Gripe operations for headless callers: file, comment, close, wake,
send back.

Each function runs one ``GripeHandler.put`` on a store, so the handler's
own guards (the ``resolved:`` close gate, the close cascade, the theme
fold) apply exactly as they do on the MCP surface, and reports a refusal
as a return value instead of raising. The workers that close, refile and
wake gripes (``precis.workers.gripe_autoclose``,
``precis.workers.gripe_parked``, ``precis.workers.job_types.gripe_validate``)
call these; ``precis.cli.gripe`` re-exports them under the old names.

They live here, beside :mod:`precis.utils.gripe_summary` (the same
pipeline-writer seam for the summary fold), rather than in the
command-line module they started in: a worker should not need CLI
internals, and :func:`file_gripe` is the one filing entry a later
log-first filing door wraps. The handler imports stay inside the
functions, like every other ``utils`` module that reaches ``handlers``.
"""

from __future__ import annotations

import re
from typing import Any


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


#: The statuses a verify failure sends back from (``precis.cli.gripe``'s
#: ``VERIFY_STATUSES``, repeated here because utils sits below cli).
VERIFY_COHORT: tuple[str, ...] = ("auto_verify", "verify", "user_verify")


def verify_back(store: Any, text: str, ids: list[int]) -> str:
    """Send each ``ids`` gripe back to ``STATUS:triaged`` with comment
    ``text`` — the verify-failure path (a red release gate, gr519676).
    Returns the gripe handles moved, or '' when every put refused.

    On core only a gripe still in the verify cohort moves, checked under
    its lock: a gripe closed or bounced since it was listed is left alone,
    and a repeat call adds no second comment."""
    from precis.todocore import read as todocore_read

    if todocore_read.on_core("gripe"):
        from precis.todocore import verify as core_verify

        moved: list[str] = []
        for gid in ids:
            with store.pool.connection() as conn:
                outcome = core_verify.move(
                    conn, gid, text, "triaged", only_from=VERIFY_COHORT
                )
            if outcome == "moved":
                moved.append(f"gr{gid}")
        return "triaged " + " ".join(moved) if moved else ""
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
