"""Gripe writes for workers, agents and the CLI.

Filing and discussion use the selected gripe kind's put door. Core status
moves share the verifier's lock and comment transaction. A completed copy
freezes legacy writes even when the gripe kind has not yet been enabled.
"""

from __future__ import annotations

import re
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from precis.errors import PrecisError
from precis.utils.secret_scan import mask_secrets

if TYPE_CHECKING:
    from precis.content.kinds.gripe import GripeHandler as CoreGripe
    from precis.handlers.gripe import GripeHandler as LegacyGripe


class OldLayoutFrozen(RuntimeError):
    """The completed copy freezes the old tables, but core gripes are disabled."""


def on_core(store: Any) -> bool:
    """Select the live layout or refuse a frozen legacy fallback."""
    from precis.content import core_kind_for, is_copied

    if core_kind_for("gripe"):
        return True
    if is_copied(store):
        raise OldLayoutFrozen(
            "this database was copied to the new layout but "
            "PRECIS_CORE_KINDS does not include gripe; set it to include "
            "gripe (and todo for the user-verify ask) and run again"
        )
    return False


def _handler(store: Any) -> CoreGripe | LegacyGripe:
    if on_core(store):
        from precis.content.kinds.gripe import GripeHandler as CoreGripe
        from precis.jobapi import WORKER_ACTOR

        return CoreGripe(store.pool, actor=WORKER_ACTOR)
    from precis.dispatch import Hub
    from precis.handlers.gripe import GripeHandler

    return GripeHandler(hub=Hub(store=store))


def comment_gripe(store: Any, gid: int, text: str) -> bool:
    """Append one comment, including on an already closed gripe."""
    try:
        _handler(store).put(id=gid, text=mask_secrets(text))
    except PrecisError:
        return False
    return True


# The legacy create acknowledgement carries its ID in the body.
_CREATED_ID_RE = re.compile(r"\bid=(\d+)\b")


def file_gripe(
    store: Any,
    text: str,
    *,
    tags: list[str] | None = None,
    link: str | None = None,
    rel: str | None = None,
) -> int | None:
    """File a distinct gripe and return its ID, or None on refusal."""
    from precis.content.kinds.gripe import GripeHandler as CoreGripe
    from precis.utils.handle_registry import try_format

    handler = _handler(store)
    try:
        if isinstance(handler, CoreGripe):
            # The autocloser passes kind:id. Core resolves coded handles and aliases.
            if link:
                kind, _, target = link.partition(":")
                if target.isdecimal():
                    link = try_format(kind, int(target)) or link
            return handler.put(
                text=mask_secrets(text), tags=tags, link=link, rel=rel
            ).ref_id
        response = handler.put(text=text, tags=tags, link=link, rel=rel, new=True)
    except PrecisError:
        return None
    match = _CREATED_ID_RE.search(response.body)
    return int(match.group(1)) if match else None


def _move(
    store: Any,
    handler: CoreGripe | LegacyGripe,
    gid: int,
    text: str,
    to: str,
    *,
    only_from: tuple[str, ...] | None = None,
    guard_old: bool = False,
) -> bool:
    """Move one gripe. The old layout checks ``only_from`` only with ``guard_old``."""
    from precis.content.kinds.gripe import GripeHandler as CoreGripe

    try:
        if isinstance(handler, CoreGripe):
            from precis.todocore import verify

            with store.pool.connection() as conn:
                return (
                    verify.move(conn, gid, mask_secrets(text), to, only_from=only_from)
                    == "moved"
                )
        from precis.handlers.gripe import _PUT_COMMENT_META, _UNPARK_NOTICE_META

        # One pinned transaction: the status is re-read where the write lands.
        with store.atomic() as conn:
            if guard_old and only_from is not None:
                # Re-read on the write's connection; no lock (frozen layout).
                if store.get_ref(kind="gripe", id=gid, conn=conn) is None:
                    return False
                tags = [str(t) for t in store.tags_for(gid, conn=conn)]
                if not any(f"STATUS:{s}" in tags for s in only_from):
                    return False
            with (
                _PUT_COMMENT_META.bind({_UNPARK_NOTICE_META: True})
                if to == "open"
                else nullcontext()
            ):
                handler.put(id=gid, text=text, tags=[f"STATUS:{to}"])
    except PrecisError:
        return False
    return True


def resolve_gripe(store: Any, gid: int, text: str) -> bool:
    """Comment and close one live gripe, returning False on refusal."""
    return _move(store, _handler(store), gid, text, "done")


def unpark_gripe(store: Any, gid: int, text: str) -> bool:
    """Reopen a parked gripe, clear its condition and mark the wake notice."""
    return _move(store, _handler(store), gid, text, "open", only_from=("parked",))


VERIFY_COHORT: tuple[str, ...] = ("auto_verify", "verify", "user_verify")


def verify_back(
    store: Any,
    text: str,
    ids: list[int],
    *,
    statuses: tuple[str, ...] = VERIFY_COHORT,
) -> str:
    """Send ``ids`` back to triage, each only while still at one of ``statuses``.

    Pass the statuses the caller selected on: a gripe that left them since
    (a human's user_verify, a close) is skipped on both layouts and not
    reported as moved.
    """
    handler = _handler(store)
    moved = [
        f"gr{gid}"
        for gid in ids
        if _move(
            store, handler, gid, text, "triaged", only_from=statuses, guard_old=True
        )
    ]
    return "triaged " + " ".join(moved) if moved else ""
