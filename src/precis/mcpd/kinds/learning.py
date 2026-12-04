"""precis.handlers.learning.LearningHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "learning"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Learning(Plugin):
    """Private study activity, check-ins and pacing settings."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        days: int | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read study activity, pacing settings or one recorded learning event.

        No id reads "/activity"; a bare number is not an event id: write the le<N> form.

        Args:
            id: "/activity" for the study grid, "/settings" for pacing, or one event as le<N>, e.g. "le42". Omitted means "/activity".
            days: Only with "/activity" (refused with any other id): how many local days back, 1 to 90, default 84, e.g. 30.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Always refused here: study records have no graph node. Omit it, e.g. "fisheye".

        Returns:
            The activity grid (timezone, today, last recorded study, one row per date); settings as JSON; or one event as JSON.

        Example:
            get {"path": "learning/get", "id": "/activity", "days": 30}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        date: str | None = None,
        idempotency_key: str | None = None,
        minutes: int | None = None,
        note: str | None = None,
        status: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Record one self-reported study or rest check-in.

        Every new check-in needs a fresh idempotency_key; an exact retry reuses it. A later check-in
        for the same day replaces the one shown for that day.

        Args:
            id: Must be "/checkin" when given; omission also records a check-in, e.g. "/checkin".
            date: The local study date as YYYY-MM-DD, not in the future; omitted means the owner's local today, e.g. "2026-02-17".
            idempotency_key: Required retry key, 1 to 128 characters, nonblank. Reusing it with different content is refused, e.g. "study-2026-02-17-algebra".
            minutes: Self-reported duration, an integer from 0 to 1440; forbidden when status is "rest", e.g. 45.
            note: A short self-report note of at most 500 characters, e.g. "reviewed thermochemistry flashcards".
            status: "studied" (the default) or "rest", e.g. "studied".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation of the recorded date and status plus the event's le<N> id. This records engagement, not mastery.

        Example:
            create {"path": "learning/put", "id": "/checkin", "status": "studied", "minutes": 45, "idempotency_key": "study-2026-02-17-algebra"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["replace", "trust"] | None = None,
        timezone: str | None = None,
        typical_session_minutes: int | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Replace the owner's learning timezone or suggested session length.

        Use id "/settings"; pass timezone, typical_session_minutes, or both (neither is refused).

        Args:
            id: Must be "/settings" when given, e.g. "/settings".
            mode: "replace", the only mode and the default. "trust" records a trust act (see trust) instead of an edit.
            timezone: An IANA timezone name for local study-day boundaries; omitted keeps the current one, e.g. "Europe/Dublin".
            typical_session_minutes: Suggested session length, an integer from 1 to 1440; omitted keeps the current one, e.g. 30.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The replacement settings as JSON: timezone and typical_session_minutes.

        Example:
            create {"path": "learning/edit", "id": "/settings", "mode": "replace", "typical_session_minutes": 30}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))
