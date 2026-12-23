"""Identify the current caller from the request context."""

from __future__ import annotations

from typing import Any, ClassVar

from precis import whoami
from precis.dispatch import Hub
from precis.errors import BadInput
from precis.protocol import ArgsSpec, Handler, KindSpec
from precis.response import Response


class ProfileHandler(Handler):
    """The one session diagnostic shared by personal and installation clients."""

    ARGS: ClassVar[dict[str, ArgsSpec]] = {"get": ArgsSpec(set())}
    spec: ClassVar[KindSpec] = KindSpec(
        kind="profile",
        title="Current session",
        description='Show the current user, client and scope with get {"path": "profile/get", "id": "me"}.',
        supports_get=True,
        is_numeric=False,
        placement="system",
        uses_legacy_content=False,
    )

    def __init__(self, *, hub: Hub) -> None:
        self.store = hub.store

    def get(self, *, id: str | None = None, **kwargs: Any) -> Response:
        if id != "me" or kwargs:
            raise BadInput(
                "Only the current session can be identified.",
                next='get {"path": "profile/get", "id": "me"}',
            )
        return Response(body=whoami.render(self.store))
