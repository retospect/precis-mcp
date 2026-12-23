"""Bare reads of retained records whose old write doors are gone."""

from collections.abc import Callable, Sequence

from precis.content.gate import Principal
from precis.content.handler import ConnectionSource, _request_session
from precis.content.types import Record
from precis.errors import BadInput, NotFound
from precis.protocol import Response

ARCHIVED = frozenset({"gripe", "finding", "citation"})


def admits(who: Principal, root: Record) -> bool:
    """Apply the archive's credential and surface checks to a readable root."""
    return (
        root.type in ARCHIVED
        and root.retired_at is None
        and root.type not in who.disabled
        and who.admits(root.type, root.id)
    )


def read(
    pool: ConnectionSource,
    id: str | int,
    *,
    actor: str | Callable[[], str],
    viewer: str | Callable[[], str | None] | None = None,
    groups: Sequence[int] | Callable[[], Sequence[int] | None] | None = None,
    mark: str | None = "read",
) -> Response:
    """Resolve the actual stored type and check the root of retained pieces."""
    if mark not in ("read", None):
        raise BadInput("Invalid attention mark", next="use mark=null or read")
    missing = NotFound(f"{id} is absent", next="check the original record handle")
    with _request_session(pool, actor=actor, viewer=viewer, groups=groups) as (
        content,
        who,
        _,
    ):
        rows = content.get(id, follow=False, mark=None)
        if not rows or rows[0].retired_at is not None:
            raise missing
        row = rows[0]
        if row.root is not None:
            rows = content.get(row.root, follow=False, mark=None)
        if not rows or not admits(who, rows[0]):
            raise missing
        if mark:
            content.get(row.id, follow=False, view="keywords", mark=mark)
        return Response(
            body=f"# {row.handle} — {row.title or ''}\n\n{row.text or ''}",
            ref_id=row.id,
        )
