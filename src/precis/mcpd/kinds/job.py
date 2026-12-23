"""precis.handlers.job.JobHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "job"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Job(Plugin):
    """Offline units of work claimed and run by worker executors."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: str | None = None,
        max_bytes: int | str | None = None,
    ) -> str:
        """Read a job, its outputs and recent events.

        Args:
            id: A job handle, number, list of jobs, or "/recent", e.g. "jo101".
            view: Omit for a job card. The "result" view includes the same outputs, e.g. "result".
            max_bytes: Optional read bound for a batch. Each card is already bounded, e.g. 2048.

        Returns:
            The visible state and history of the requested run, or a list of recent runs.

        Example:
            get {"path": "job/get", "id": "jo101"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        view: str | None = None,
        q: str | None = None,
        mode: str | None = None,
        under: str | int | None = None,
        status: str | None = None,
        page_size: int | None = None,
        page: int | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        job_type: str | None = None,
        tags: list[str] | None = None,
        id_min: int | str | None = None,
        id_max: int | str | None = None,
    ) -> str:
        """Find jobs by words, type, status, tags or creation window.

        Args:
            view: Omit to see matching job rows. Special views are unavailable, e.g. "parked".
            q: Words to find, e.g. "build".
            mode: "words", "both" or "lexical". Omit to use the default, e.g. "words".
            under: Tree filters are unavailable on job search, e.g. "td7".
            status: One or more states separated by commas, e.g. "failed".
            page_size: How many rows to show per page, default 10, e.g. 10.
            page: Page number starting at 1, e.g. 1.
            since: Start time or time span, e.g. "24h".
            until: End time or time span, e.g. "2h".
            job_type: The registered job name, e.g. "report".
            tags: A list of tags to match, e.g. ["project:example"].
            id_min: Minimum job number, e.g. 10.
            id_max: Maximum job number, e.g. 100.

        Returns:
            Matching jobs the caller can read, newest first.

        Example:
            search {"t": "job", "status": "failed", "since": "24h"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        text: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        rel: str | None = None,
        job_type: str | None = None,
        executor: str | None = None,
        params: dict[str, Any] | None = None,
        idem_key: str | None = None,
        requires: dict[str, int] | None = None,
        parent_id: int | str | None = None,
        prio: int | None = None,
        origin: str | None = None,
    ) -> str:
        """Queue a job provided by an installed service.

        Submit Factory work through its controller. Each job requires a parent.

        Args:
            text: Description to keep with the job, e.g. "Prepare a report".
            tags: Plain tags to add. The worker manages status, e.g. ["project:example"].
            link: Optional record to link to when submitting, e.g. "td7".
            rel: Relation to the link target, e.g. "related-to".
            job_type: The installed service name, e.g. "report".
            executor: A compatible execution method. Omit for the provider default, e.g. "job_inproc".
            params: Arguments declared by the job provider, e.g. {"topic":"updates"}.
            idem_key: Reuse the same active request if it already exists, e.g. "report-42".
            requires: Resource names mapped to positive integer units, e.g. {"cpu":1}.
            parent_id: Numeric id of the parent todo or other eligible record, e.g. 123.
            prio: Priority from 1 to 10. Lower numbers run first within a class, e.g. 3.
            origin: Work class. Omit to derive it from the caller, e.g. "background".

        Returns:
            The new job number, or the existing one for a repeated request.

        Example:
            create {"path": "job/put", "job_type": "<registered name>", "parent_id": 123}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        reason: str | None = None,
        dry_run: bool | None = None,
    ) -> str:
        """Job history is retained. Use job/tag to request cancellation.

        Args:
            id: The job number or handle, e.g. "jo101".
            reason: An optional explanation, e.g. "newer request".
            dry_run: A preview is also refused.

        Returns:
            A refusal with a cancellation hint.

        Example:
            destroy {"path": "job/delete", "id": "jo101", "dry_run": true}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        prio: int | None = None,
        reason: str | None = None,
    ) -> str:
        """Edit descriptive tags or request cancellation of a job.

        A queued job can stop immediately. A running job needs its worker to confirm.

        Args:
            id: One job handle or number, e.g. "jo101".
            add: Tags to attach. Use ["STATUS:cancel_requested"] to stop a job, e.g. ["STATUS:cancel_requested"].
            remove: Descriptive tags to remove, e.g. ["project:old"].
            prio: Changing the priority of an existing job is unavailable, e.g. 3.
            reason: An optional explanation to include in the job history, e.g. "newer request".

        Returns:
            The tags that changed.

        Example:
            create {"path": "job/tag", "id": "jo101", "add": ["STATUS:cancel_requested"]}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["add", "remove"] | None = None,
        target: str | None = None,
        rel: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> str:
        """Link a subject at submission time using job/put. Later changes are refused.

        Args:
            id: The job number or handle, e.g. "jo101".
            mode: The requested link change.
            target: The other record, e.g. "td7".
            rel: The requested relation, e.g. "related-to".
            meta: Optional link data, e.g. {"source":"user"}.
            reason: Optional reason for the change, e.g. "newer request".

        Returns:
            A refusal without changing the link.

        Example:
            create {"path": "job/link", "id": "jo101", "target": "td7", "mode": "add"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
