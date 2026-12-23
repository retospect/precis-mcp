"""Limit historical profile records to their owners when resolving stored links."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from precis.store.revision_context import (
    current_revision_context,
    process_actor,
)

if TYPE_CHECKING:
    from precis.store import Store
    from precis.store.types import Ref

log = logging.getLogger(__name__)

KIND = "profile"


def acting_login(store: Store) -> str | None:
    """The calling identity's ``web_users.login``, or ``None``.

    Reads the revision actor (``user:<abbrev>``) of the enclosing write
    context, else the process actor a stdio ``precis serve`` installed
    from ``PRECIS_ACTING_USER``. ``agent``/absent → ``None``.
    """
    ctx = current_revision_context()
    actor = (ctx.actor if ctx else None) or process_actor() or ""
    if not actor.startswith("user:"):
        return None
    try:
        user = store.get_web_user_by_abbrev(actor[len("user:") :])
    except Exception:  # pragma: no cover - store hiccup; treat as unidentified
        log.debug("profiles: acting-user lookup failed", exc_info=True)
        return None
    return user.login if user is not None else None


def visible_to(ref: Ref, login: str | None) -> bool:
    """Owner-only read for callers outside the handler (gr490266): a
    profile row owned by someone other than an identified ``login`` is
    invisible. Non-profile refs and unidentified callers pass — the same
    rule as ``ProfileHandler._check_read``."""
    if ref.kind != KIND:
        return True
    return not (ref.owner_login and login and login != ref.owner_login)


#: ``viewer=`` default for listing helpers: resolve :func:`acting_login`.
ACTING: Any = object()

#: The web login a request reads as — set by the web auth middleware for
#: the whole request, since web reads carry no revision context.
_VIEWER: ContextVar[str | None] = ContextVar("precis_profile_viewer", default=None)


@contextmanager
def viewing_as(login: str | None) -> Iterator[None]:
    """Scope every :data:`ACTING` viewer resolution inside to ``login``."""
    token = _VIEWER.set(login)
    try:
        yield
    finally:
        _VIEWER.reset(token)


def resolve_viewer(store: Store, viewer: object) -> str | None:
    """A ``viewer=`` argument as a login: a str or ``None`` is taken as
    given (``None`` = unidentified); anything else (:data:`ACTING` or a
    caller's own sentinel) resolves the request's :func:`viewing_as`
    login, else the acting identity."""
    if viewer is None or isinstance(viewer, str):
        return viewer
    return _VIEWER.get() or acting_login(store)


def visible_sql(alias: str, login: str | None) -> tuple[str, list[Any]]:
    """SQL twin of :func:`visible_to` for listing queries (gr490266):
    ``(fragment, params)`` over the ``refs`` alias ``alias``. Another
    owner's profile is filtered for an identified ``login``, and a
    soft-deleted profile never lists for anyone — the trash and tag
    views have no profile surface; owners manage theirs under
    ``/account``."""
    a = alias
    if login is None:
        return f"({a}.kind <> 'profile' OR {a}.retired_at IS NULL)", []
    return (
        f"({a}.kind <> 'profile' OR ({a}.retired_at IS NULL"
        f" AND ({a}.owner_login IS NULL OR {a}.owner_login = %s)))",
        [login],
    )


def hidden_ids(store: Store, refs: Iterable[Ref], viewer: object = ACTING) -> set[int]:
    """Ids among ``refs`` a link-table renderer must drop (gr490266):
    profiles :func:`visible_to` hides from ``viewer`` (default the acting
    identity), plus soft-deleted profiles. Resolves the viewer only when a
    profile is present, so the common no-profile case costs nothing."""
    profs = [r for r in refs if r is not None and r.kind == KIND]
    if not profs:
        return set()
    login = resolve_viewer(store, viewer)
    return {
        int(r.id) for r in profs if r.retired_at is not None or not visible_to(r, login)
    }
