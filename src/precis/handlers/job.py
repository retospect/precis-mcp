"""The job.run door for stored jobs and installed providers.

Reads use the run and its Content record. Submissions resolve their parent
and optional link under the current principal, then pass the write gate in
the enqueue transaction. Provider refusals run before any store lookup.
Cancellation and descriptive tags are the supported edits. Old rows remain
available through the preserved database and LEGACY checkout."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace as _dc_replace
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from mcp_dispatch_pg import Content, Record
from psycopg import Connection

from precis import jobapi, jobrun
from precis.content import _relations, bind, gate
from precis.content.user_secret import refuse_user_secret
from precis.dispatch import Hub, InitError, content_viewer
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers._numeric_ref import (
    _parse_window_bound,
    _tag_response_body,
)
from precis.handlers._prio_tag import prio_display, validate_prio
from precis.mcpd.verbcall import render_verb
from precis.protocol import Handler, KindSpec
from precis.response import Response
from precis.slice_reader_scope import RUN_CREDENTIAL_KIND
from precis.store import Tag
from precis.store._salience import current_background_actor
from precis.utils import handle_registry
from precis.utils.match_all import fold_match_all_q
from precis.utils.next_block import render_next_section
from precis.utils.relations import validate_relation
from precis.utils.secret_scan import mask_secrets
from precis.utils.time_span import SPAN_FORMS, span_ago
from precis.utils.timeutil import as_utc
from precis.workers import run_state
from precis.workers.executors import (
    DEFAULT_EXECUTOR,
    EXECUTOR_PROVIDES,
    is_known_executor,
)
from precis.workers.executors._common import (
    _DEFAULT_JOB_PRIO,
    CANCEL_REQUESTED,
    CANCELLED,
    QUEUED,
    RUNNING,
    YIELDED,
)
from precis.workers.job_types import get_job_type, known_job_types

_TERMINAL_STATUSES = ("succeeded", "failed", "cancelled", "timed-out")
_COUNT_HEAD_WS = re.compile(r"\s+")
_JOB_WINDOW_BARE_HOURS_MAX = 8760.0
_JOB_YEAR_LIKE = re.compile(r"(?:19|20|21)\d{2}")


def _fmt_utc(value: Any) -> str:
    """``YYYY-MM-DDTHH:MM:SSZ`` for a timestamp, ``-`` when absent."""
    dt = as_utc(value)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt is not None else "-"


JOB_PARENT_KINDS: frozenset[str] = frozenset(
    {
        "todo",
        "structure",
        "cad",
        "draft",
        "quest",
        "pcb",
        "part",
        "component",
        "pathway",
    }
)
_JOB_PARENT_KINDS_WITH_COORDINATOR: frozenset[str] = JOB_PARENT_KINDS | frozenset(
    {"job"}
)
_COPIED_NEEDS_RUN = "needs PRECIS_JOB_RUN=1 on a copied database"
_COPIED_TIMELINE = 20
_COPIED_OUTPUTS = 10
_COPIED_FIND_CAP = 200
_COPIED_SCAN_CAP = 1000
_COPIED_CARD_NEXT = 'get {"path": "job/get", "id": "<job>"}'
_COPIED_LIST_NEXT = (
    'search {"t": "job"} (filters: q, tags, job_type, status, since, until); '
    "the queue, throughput, lease, doctor and lane views come with p13b-job-views"
)
_COPIED_CANCEL_NEXT = (
    'submit with create {"path": "job/put", "job_type": "<type>", "parent_id": '
    '"<todo>"}; cancel with create {"path": "job/tag", "id": "<job>", "add": '
    '["STATUS:cancel_requested"]}'
)


def _event_note(payload: Any) -> str:
    """One line of a run event's payload: its text head, else its keys.

    The text is masked before its first line is taken: a claim failure
    copies the run's error into an event, and the card masks that error.
    """
    if isinstance(payload, dict) and isinstance(payload.get("text"), str):
        return ": " + _error_line(mask_secrets(payload["text"]).split("\n", 1)[0])
    if payload in (None, {}, []):
        return ""
    shown = json.dumps(payload, sort_keys=True, default=str)
    return ": " + _error_line(mask_secrets(shown))


def _copied_bound(value: Any, name: str) -> int | None:
    """An id_min/id_max value as a job number (a ``jo`` handle is accepted)."""
    if value is None or value == "":
        return None
    text = str(value).strip().removeprefix("jo")
    if not text.isdigit():
        raise BadInput(
            f"{name} takes a job number, got {value!r}",
            next=f'search {{"t": "job", "{name}": 1000}}',
        )
    return int(text)


_COPIED_PREVIEW = 600


def _output_lines(record: Any, *, full_text: bool = False) -> list[str]:
    """A summary or result record: its title, then a bounded body and data."""
    head = str(record.title or "").strip()
    text = mask_secrets(str(record.text or "")).strip()
    lines = [f"- {record.type} {record.handle}: {_error_line(head) if head else ''}"]
    if not head and text:
        lines[0] += _error_line(text.split("\n", 1)[0])
        text = text.split("\n", 1)[1].strip() if "\n" in text else ""
    if text:
        cut = text if full_text else text[:_COPIED_PREVIEW]
        more = " …" if len(text) > len(cut) else ""
        lines += ["  " + line for line in (cut + more).splitlines()]
    if record.data not in (None, {}, []):
        shown = mask_secrets(json.dumps(record.data, sort_keys=True, default=str))
        more = " …" if len(shown) > _COPIED_PREVIEW else ""
        lines.append(f"  data: {shown[:_COPIED_PREVIEW]}{more}")
    lines[0] = lines[0].rstrip(": ").rstrip()
    return lines


_JOB_VIEW_ALIASES: dict[str, str | None] = {
    "meta": "raw",
    "params": "raw",
    "full": "raw",
    "tail": "transcript",
    "events": "log",
    "status": None,
    "compute": None,
    "error": None,
    "body": None,
}
_CARD_ERROR_CHARS = 300
_JOB_OUTPUT_TYPES: tuple[str, ...] = ("job_summary", "job_result")
_RUN_GRANT_OUTPUTS = "outputs are not shown under a run grant yet"


def _judged_by_run(who: gate.Principal) -> bool:
    """Whether the caller's credential is a run-scoped grant.

    The request's credential says so itself (``by_run``, set by
    ``tools.core._credential_reads`` for a slice grant). One that does not
    say is taken as run-scoped: the card then withholds rather than shows.
    No credential at all is an unscoped caller.
    """
    if who.credential is None:
        return False
    return getattr(who.credential, "by_run", True) is not False


SCOPED_CARD_LABELS: tuple[str, ...] = (
    "# jo",
    "state",
    "job_type",
    "created",
    "started",
    "finished",
    "## timeline",
    "-",
    _RUN_GRANT_OUTPUTS,
)


def _scoped_card(run: jobapi.Run, history: Sequence[jobrun.Event]) -> str:
    """A job card for a caller judged by a run-scoped grant: an allow-list.

    Built on its own, not by subtracting from the full card, so a field the
    full card gains later reaches such a caller only when it is added here.
    Absent by construction: the attempt ordinal and "retry of" (they count
    and name other attempts), the parent, executor, origin and priority
    (origin and priority can come from the parent or the plan), the job
    record's title, text and tags (shared with every attempt), the summary,
    outputs, queue position or counts, event actors and payload notes, the
    error text (it can carry another record's identity or state), and every
    event filed on another record than the run's own. The newest
    events are counted after that filter, so a hidden event leaves no gap.
    ``history`` is every event of this run, oldest first.
    """
    own = [e for e in history if e.record is None or e.record == run.record]
    newest = own[-_COPIED_TIMELINE:]
    lines = [
        f"# jo{run.id}",
        f"state: {run.state}",
        f"job_type: {run.job_type}",
        f"created: {_fmt_utc(run.created_at)}",
        f"started: {_fmt_utc(run.started_at)}",
        f"finished: {_fmt_utc(run.finished_at)}",
    ]
    lines.append(f"## timeline (newest {_COPIED_TIMELINE} events on this run)")
    lines += [f"- {_fmt_utc(e.at)} {e.event}" for e in newest] or ["- none"]
    lines.append(_RUN_GRANT_OUTPUTS)
    return "\n".join(lines)


class _JobDoor:
    """The job kind's gates, as ``precis.content.gate`` reads them off a door.

    A job is not stored through ContentHandler, so the kind declares here
    what a Content kind declares on its class: a job record is not its
    owner's only, the one tag rule every kind carries (no user_secret tag
    while the new layout does not enforce it, gr8888969), no system tags of
    its own, and no filing channel for a run that may not write.
    """

    type: ClassVar[str] = "job"
    comment_type: ClassVar[str | None] = None
    owner_private: ClassVar[bool] = False
    tag_rules: ClassVar[tuple[gate.TagRule, ...]] = (refuse_user_secret,)
    system_tags: ClassVar[tuple[str, ...]] = ()
    read_only_put: ClassVar[gate.ReadOnlyPut | None] = None

    def __init__(self, content: Content | None = None) -> None:
        self._open = content

    @classmethod
    def kept_types(cls) -> tuple[str, ...]:
        """The job record, and the outputs a run files under it.

        A summary or a result is a piece of its job: the gate judges it by
        the job record it hangs under (``gate._judge_pieces``), so a card
        shows an output only to a caller who may read that job.
        """
        return (cls.type, *_JOB_OUTPUT_TYPES)

    def _content(self) -> Content:
        """The open request's Content, as ContentHandler._content answers it.

        The gate reads the roots of reached pieces through it. It is the
        Content the job write itself is bound to (the same connection and
        transaction, the request's actor), so the gate reads nothing the
        write could not.
        """
        if self._open is None:
            raise RuntimeError("judge reached records through JobHandler._door(conn)")
        return self._open

    def _advisory_lock(self, key: str) -> None:
        """Nothing to lock: only a read-only filing channel takes a count."""


_JOB_DOOR: gate.Door = _JobDoor()


class JobHandler(Handler):
    spec: ClassVar[KindSpec] = KindSpec(
        kind="job",
        title="Job",
        description=("A queued job with a parent, status, events and outputs."),
        supports_get=True,
        supports_search=True,
        supports_search_hits=False,
        supports_put=True,
        supports_delete=True,
        supports_tag=True,
        supports_link=True,
        is_numeric=True,
        id_required=False,
        note_like=True,
        modes=(),
        uses_legacy_content=False,
    )

    kind: ClassVar[str] = "job"
    sense: ClassVar[str] = "job"
    # ``get``/``tag``/``link`` take id=[...] like the other numeric kinds
    # (gr516881): the summary batch replaces runs of singleton gets.
    batch_ids: ClassVar[bool] = True
    # No default tag: the queued state is set after validation in put.
    default_tags_on_create: ClassVar[tuple[str, ...]] = ()
    owns_under: ClassVar[bool] = True
    facet_meta_key: ClassVar[str | None] = "job_type"

    def __init__(
        self, *, hub: Hub, check_parent: Callable[[Connection, int], None] | None = None
    ) -> None:
        # Only a worker-built handler carries a grant check. No submit argument
        # can supply it. Keep the parent locked through the child's insertion.
        self._check_parent = check_parent
        if not jobapi.on_run():
            raise InitError(f"job: {_COPIED_NEEDS_RUN}")
        if hub.store is None:
            raise InitError("job: store required")
        self.store = hub.store
        self.hub = hub

    @contextmanager
    def _run_tx(self) -> Iterator[Connection]:
        """One pooled transaction, as ``Store.tx`` opens it, without the
        old store's doors."""
        with self.store.pool.connection() as conn, conn.transaction():
            yield conn

    @staticmethod
    def _copied_refusal(what: str, next: str) -> Unsupported:
        return Unsupported(f"job: {what} is not on the new layout yet", next=next)

    @staticmethod
    def _copied_id(id: Any) -> int:
        """Accept a numeric run id, job:N or a job record handle."""
        if isinstance(id, int) and not isinstance(id, bool):
            return id
        if isinstance(id, str):
            value = id.strip()
            parsed = handle_registry.parse(value)
            if parsed is not None and parsed[0] == "job" and not parsed[1]:
                return int(parsed[2])
            try:
                return int(value.removeprefix("job:"))
            except ValueError:
                pass
        raise BadInput(
            f"job id must be an integer or a job handle, got {id!r}",
            next=f"find the job with {render_verb('search', 'job', q='...')}",
        )

    def _copied_get(
        self,
        *,
        id: Any,
        view: str | None,
        q: Any,
        extras: dict[str, Any],
        who: gate.Principal | None = None,
    ) -> Response:
        # The caller is read once, before any connection is taken: the
        # principal reads the users table on a pooled connection of its own.
        who = self._principal() if who is None else who
        stray = sorted(k for k, v in {**extras, "q": q}.items() if v is not None)
        if isinstance(id, str) and id.strip().startswith("/"):
            path, _, query = id.strip().partition("?")
            if path == "/workers" and os.environ.get("PRECIS_JOB_LLM_ONLY") == "1":
                if who.credential is not None or "job" in who.disabled:
                    raise self._copied_refusal("the worker list", _COPIED_CARD_NEXT)
                if query or view is not None or stray:
                    raise BadInput(
                        "/workers takes no filters",
                        next='get {"path":"job/get","id":"/workers"}',
                    )
                from precis.workers.fleet import report

                with self.store.pool.connection() as conn:
                    return Response(body=report(conn))
            if path == "/recent" and (query or view is not None or stray):
                # A selector here would be dropped: send it to search,
                # which applies status, job_type, since and until.
                raise BadInput(
                    "/recent takes no selectors on the new layout",
                    next='search {"t": "job", "status": "<state>", "job_type": "<type>"}',
                )
            if path == "/recent":
                return self._copied_list(
                    where=jobapi.Where(), page=1, page_size=10, who=who
                )
            raise self._copied_refusal(f"the {path} view", _COPIED_LIST_NEXT)
        if isinstance(id, list):
            return Response(
                body="\n\n".join(
                    self._copied_get(
                        id=one, view=view, q=q, extras=extras, who=who
                    ).body
                    for one in id
                )
            )
        # view="result" is the card: its outputs section carries the results.
        if view is not None and _JOB_VIEW_ALIASES.get(view, view) not in (
            None,
            "result",
        ):
            raise self._copied_refusal(f"view={view!r}", _COPIED_CARD_NEXT)
        if stray:
            raise BadInput(
                f"{stray} do not apply to a job card on the new layout",
                next=_COPIED_CARD_NEXT,
            )
        return Response(
            body=self._copied_card(self._copied_id(id), who, result=view == "result")
        )

    def _copied_card(
        self, number: int, who: gate.Principal, *, result: bool = False
    ) -> str:
        """State, request, timeline, outputs and error head of one run.

        The run is judged before anything about it is read or said: one the
        caller may not get answers exactly as a missing number. What the
        card reaches beyond the run (its parent, the run it retries, its
        outputs) is judged as reached and left out when the caller may not
        read it, so the card names nothing the caller could not get.
        """
        with self.store.pool.connection() as conn:
            run = jobapi.get(conn, number)
            if run is None or not self._visible_runs(conn, [run], who, named=True):
                raise NotFound(f"job id={number} not found", next=_COPIED_LIST_NEXT)
            if _judged_by_run(who):
                # Built from an allow-list, not by subtracting from the full
                # card (coordinator, round 4).
                return _scoped_card(run, jobapi.history(conn, [number]))
            door = self._door(conn)
            content = door._content()
            records = (
                content.get(run.record, follow=False) if run.record is not None else []
            )
            events = jobapi.history(conn, [number], newest=_COPIED_TIMELINE)
            # A caller judged by a run grant never reaches here (see
            # _scoped_card): an output does not say which run produced it.
            found = (
                content.find(
                    types=_JOB_OUTPUT_TYPES,
                    under=run.record,
                    # Core orders "created" newest first ("-created" oldest).
                    order="created",
                    limit=_COPIED_OUTPUTS,
                )
                if run.record is not None
                else []
            )
            outputs = list(found) if isinstance(found, list) else []
            outputs = [
                row
                for row, verdict in zip(
                    outputs, gate.check_read(who, outputs, door=door), strict=True
                )
                if verdict is None
            ]
            # An event may be filed on another record than the run's own (a
            # parent's halt assessment, a quest): it is shown only when
            # that record could be named, and judged before any part of it.
            reached = self._nameable_records(
                conn,
                [
                    *([run.parent] if run.parent is not None else []),
                    *(
                        e.record
                        for e in events
                        if e.record is not None and e.record != run.record
                    ),
                ],
                who,
            )
            parent = run.parent if run.parent in reached else None
            events = [
                e
                for e in events
                if e.record in (None, run.record) or e.record in reached
            ]
            retried = run.retry_of
            if retried is not None:
                earlier = jobapi.get(conn, retried)
                if earlier is None or not self._visible_runs(conn, [earlier], who):
                    retried = None
        # A scoped caller is shown no payload note: its free text and the
        # ids in it (todos, quests, hosts) are not records the gate can judge.
        scoped = who.credential is not None
        record = records[0] if records else None
        title = record.title if record is not None and record.title else run.job_type
        lines = [
            f"# jo{run.id} — {title}",
            f"STATUS:{run.state} · job_type={run.job_type} · executor={run.executor}"
            f" · origin={run.origin} · prio={prio_display(run.prio)}",
        ]
        family = [f"attempt {run.attempt}"]
        if retried is not None:
            family.append(f"retry of jo{retried}")
        if parent is not None:
            family.append(f"parent {parent}")
        lines.append(" · ".join(family))
        lines.append(
            f"created {_fmt_utc(run.created_at)} by {run.created_by} · "
            f"started {_fmt_utc(run.started_at)} · "
            f"finished {_fmt_utc(run.finished_at)}"
        )
        if not scoped and run.served_host:
            host = " ".join(mask_secrets(run.served_host).split())
            code = " ".join(mask_secrets(run.code or "unstamped").split())
            lines.append(f"ran_on: {host} (code {code})")
        if run.error and run.error.strip():
            head = _error_line(mask_secrets(run.error).split("\n", 1)[0])
            lines.append(f"error: {head}")
        if run.summary and run.summary.strip():
            lines.append(f"summary: {mask_secrets(run.summary).strip()}")
        if record is not None and record.tags:
            lines.append("tags: " + ", ".join(record.tags))
        if record is not None and record.text:
            lines += ["", str(record.text).strip()]
        lines += ["", f"## timeline (newest {_COPIED_TIMELINE} events)"]
        lines += [
            f"- {_fmt_utc(e.at)} {e.event} by {e.actor}"
            + ("" if scoped else _event_note(e.payload))
            for e in events
        ] or ["- none"]
        if outputs:
            lines += ["", f"## outputs (newest {_COPIED_OUTPUTS})"]
            for r in outputs:
                lines += _output_lines(
                    r,
                    full_text=result
                    and run.job_type == "llm_task"
                    and r.type == "job_result",
                )
        return "\n".join(lines)

    def _nameable_records(
        self, conn: Connection, ids: Sequence[int], who: gate.Principal
    ) -> frozenset[int]:
        """The ids among ``ids`` a card may name: each one's own get would answer.

        A record the card reaches (the parent, an event's record) is judged
        as reached (``gate.check_read``), then by the owning door's rules
        for a get of it (``ContentHandler._resolve``): a live record is
        named; a retired one only when it was replaced by a live successor
        of its own type that the caller may read too; a retired one with no
        successor answers Gone there, so it is not named here.
        """
        wanted = sorted(set(ids))
        if not wanted:
            return frozenset()
        door = self._door(conn)
        content = door._content()
        rows = content.get(wanted, view="keywords", follow=False)
        verdicts = gate.check_read(who, rows, door=door)
        named: set[int] = set()
        for row, verdict in zip(rows, verdicts, strict=True):
            if verdict is not None:
                continue
            if row.retired_at is None:
                named.add(row.id)
                continue
            if row.replaced_by is None:
                continue
            successors = content.get(row.id, view="keywords")
            if (
                successors
                and successors[0].id != row.id
                and successors[0].type == row.type
                and successors[0].retired_at is None
                and gate.readable(who, successors[0], door=door)
            ):
                named.add(row.id)
        return frozenset(named)

    def _visible_runs(
        self,
        conn: Connection,
        runs: Sequence[jobapi.Run],
        who: gate.Principal,
        *,
        named: bool = False,
    ) -> list[jobapi.Run]:
        """The runs the caller may read, in order; the others leave nothing.

        A run with a record is judged on that record as a Content door
        judges a record it reached (``gate.check_read``: the kind on this
        surface, the owner, the request's credential); ``named`` runs are
        also judged as asked, the way ``_admits_run`` judges an id the call
        gave. The records of the batch are read in one statement. A run
        without a record gives a credential nothing to judge: only a caller
        with no scoped credential reads it. A surface that gates the job
        kind off reads none.

        The credential is also asked about the run's NUMBER
        (``RUN_CREDENTIAL_KIND``): a retry keeps its predecessor's record
        under a new number, so a credential that admits one attempt must
        not reach another through the record they share.
        """
        if not runs or _JOB_DOOR.type in who.disabled:
            return []
        runs = [run for run in runs if who.admits(RUN_CREDENTIAL_KIND, run.id)]
        door = self._door(conn)
        wanted = sorted({run.record for run in runs if run.record is not None})
        found = (
            door._content().get(wanted, view="keywords", follow=False) if wanted else []
        )
        rows = [row for row in found if row.type == _JOB_DOOR.type]
        passed = {row.id for row in rows}
        for asked in (True, False) if named else (False,):
            for row, verdict in zip(
                rows, gate.check_read(who, rows, door=door, asked=asked), strict=True
            ):
                if verdict is not None:
                    passed.discard(row.id)
        return [
            run
            for run in runs
            if (run.record is None and who.credential is None)
            or (run.record is not None and run.record in passed)
        ]

    def _copied_search(
        self,
        *,
        q: Any,
        tags: Any,
        job_type: str | None,
        status: Any,
        since: Any,
        until: Any,
        page: int,
        page_size: int,
        mode: Any,
        id_min: Any = None,
        id_max: Any = None,
        extras: dict[str, Any],
    ) -> Response:
        view = extras.pop("view", None)
        if view is not None:
            raise self._copied_refusal(f"search view={view!r}", _COPIED_LIST_NEXT)
        stray = sorted(k for k, v in extras.items() if v is not None)
        if stray:
            raise self._copied_refusal(f"job search with {stray}", _COPIED_LIST_NEXT)
        if mode not in (None, "words", "both", "lexical"):
            raise self._copied_refusal(f"mode={mode!r}", _COPIED_LIST_NEXT)
        # Lifecycle state lives on the run: STATUS: tags filter its state,
        # the other tags the job record's descriptive tags.
        if isinstance(tags, str):
            tags = [tags]
        tags = [str(t) for t in tags or ()]
        lifecycle = [t for t in tags if t.startswith("STATUS:")]
        tags = [t for t in tags if not t.startswith("STATUS:")]
        raw: list[Any] = []
        if status is not None:
            raw = status.split(",") if isinstance(status, str) else list(status)
        wanted = [str(s).strip().removeprefix("STATUS:") for s in [*raw, *lifecycle]]
        wanted = [s for s in wanted if s and s != "*"]
        states = sorted(set(wanted)) if wanted else None
        unknown = sorted(set(wanted) - set(jobapi.LIVE + jobapi.TERMINAL))
        if unknown:
            raise BadInput(
                f"unknown job status {unknown}",
                options=sorted(jobapi.LIVE + jobapi.TERMINAL),
            )
        page, page_size = max(1, int(page)), max(1, min(int(page_size), 100))
        low, high = _copied_bound(id_min, "id_min"), _copied_bound(id_max, "id_max")
        where = jobapi.Where(
            job_type=str(job_type).strip() if job_type else None,
            states=states,
            since=_job_window_bound(since, "since"),
            until=_job_window_bound(until, "until"),
            after=None if low is None else low - 1,
            before=None if high is None else high + 1,
        )
        text = fold_match_all_q(q)
        # Read before any connection is taken (see _copied_get).
        who = self._principal()
        if not text and not tags:
            return self._copied_list(
                where=where, page=page, page_size=page_size, who=who
            )

        # Read ranked job records a page at a time and apply the run filters
        # and the caller's judgment to each page, until the requested rows
        # are filled or the matches run out: a cutoff before the filters
        # would hide later matches, and one before the judgment would let a
        # hidden run shorten the page or mark a gap.
        wanted_rows = page * page_size + 1
        runs: list[jobapi.Run] = []
        if _JOB_DOOR.type in who.disabled:
            # Nothing would pass: read nothing.
            return self._copied_rows(runs, page=page, page_size=page_size, matched=True)
        run_filtered = any(
            value is not None
            for value in (
                where.job_type,
                where.states,
                where.since,
                where.until,
                where.after,
                where.before,
            )
        )
        with self.store.pool.connection() as conn:
            content = self._door(conn)._content()
            # The run filters choose the candidate records before any ranking
            # is spent: a narrowing the page recommends always reaches a
            # match, however far down the unfiltered ranking it sits.
            among: list[int] | None = None
            if run_filtered:
                among = sorted(
                    {r.record for r in jobapi.runs(conn, where) if r.record is not None}
                )
            offset = 0
            # At most _COPIED_SCAN_CAP ranked records are read; the page says
            # how to narrow whenever it is not filled.
            while among != [] and len(runs) < wanted_rows and offset < _COPIED_SCAN_CAP:
                hits = content.find(
                    types="job",
                    q=text or None,
                    by="words",
                    tags=tags,
                    among=among,
                    limit=min(_COPIED_FIND_CAP, _COPIED_SCAN_CAP - offset),
                    offset=offset,
                )
                order = [r.id for r in hits] if isinstance(hits, list) else []
                if not order:
                    break
                offset += len(order)
                rank = {record: i for i, record in enumerate(order)}
                found = jobapi.runs(conn, _dc_replace(where, record=order))
                found.sort(key=lambda r: (rank.get(r.record or 0, len(rank)), -r.id))
                runs += self._visible_runs(conn, found, who)
                if len(order) < _COPIED_FIND_CAP:
                    break
        return self._copied_rows(runs, page=page, page_size=page_size, matched=True)

    def _copied_list(
        self,
        *,
        where: jobapi.Where,
        page: int,
        page_size: int,
        who: gate.Principal | None = None,
    ) -> Response:
        """Newest runs first, only those the caller may read.

        The rows are judged before the page is cut, so a run the caller may
        not read leaves no row, no count and no gap: the read widens until
        the page is filled from the runs that pass, the runs run out, or
        the scan budget is spent. ``where`` carries the id bounds itself.
        """
        who = self._principal() if who is None else who
        wanted = page * page_size + 1
        runs: list[jobapi.Run] = []
        if _JOB_DOOR.type in who.disabled:
            # Nothing would pass: read nothing.
            return self._copied_rows(
                runs, page=page, page_size=page_size, matched=False
            )
        with self.store.pool.connection() as conn:
            # At most _COPIED_SCAN_CAP runs are judged; the page says how to
            # narrow whenever it is not filled.
            scan = min(wanted, _COPIED_SCAN_CAP)
            while True:
                read = jobapi.runs(conn, where, limit=scan)
                runs = self._visible_runs(conn, read, who)
                if len(runs) >= wanted or len(read) < scan or scan >= _COPIED_SCAN_CAP:
                    break
                scan = min(scan * 2, _COPIED_SCAN_CAP)
        return self._copied_rows(
            runs[:wanted], page=page, page_size=page_size, matched=False
        )

    @staticmethod
    def _copied_rows(
        runs: list[jobapi.Run], *, page: int, page_size: int, matched: bool
    ) -> Response:
        start = (page - 1) * page_size
        shown = runs[start : start + page_size]
        more = len(runs) > start + page_size
        order = "best match first" if matched else "newest first"
        lines = [f"{len(shown)} job(s) ({order})"]
        for run in shown:
            row = (
                f"jo{run.id} · STATUS:{run.state} · {run.job_type} · {run.executor}"
                f" · created {_fmt_utc(run.created_at)}"
            )
            if run.error and run.error.strip():
                head = _error_line(mask_secrets(run.error).split("\n", 1)[0])
                row += f" · error: {head}"
            lines.append(row)
        nexts = [(_COPIED_CARD_NEXT, "read one job")]
        if more and shown and not matched:
            # The public search takes no page=; a newest-first listing
            # continues below its last row's number, exact under ties.
            nexts.append(
                (
                    f'the same search plus "id_max": {shown[-1].id - 1}',
                    "older jobs",
                )
            )
        elif more:
            nexts.append(
                (
                    'the same search plus "status", "job_type" or "since"',
                    "more matches than shown: narrow it",
                )
            )
        else:
            # Said whenever the page is not filled, for every caller alike:
            # whether the scan budget ran out, or runs were hidden, or there
            # were no more runs never changes the answer.
            nexts.append(
                (
                    'the same search plus "status", "job_type", "since" or "until"',
                    f"only the {_COPIED_SCAN_CAP} best-ranked matching jobs are read"
                    if matched
                    else f"only the newest {_COPIED_SCAN_CAP} matching runs are read",
                )
            )
        return Response(body="\n".join(lines) + render_next_section(nexts))

    def _copied_put(self, args: dict[str, Any]) -> None:
        """Admit only a plain submit; refuse every other put by name."""
        id, mode = args.get("id"), args.get("mode")
        if mode is not None:
            raise self._copied_refusal(f"put mode={mode!r}", _COPIED_CANCEL_NEXT)
        if id is not None:
            raise self._copied_refusal(f"put on job id={id!r}", _COPIED_CANCEL_NEXT)
        if (
            os.environ.get("PRECIS_JOB_LLM_ONLY") == "1"
            and args.get("job_type") != "llm_task"
        ):
            raise Unsupported(
                "This session submits only short LLM jobs",
                next='use job_type="llm_task" with parent_id and params.prompt',
            )
        spec = get_job_type(str(args.get("job_type") or ""))
        if spec is not None and (
            spec.validate is not None or spec.validate_submit is not None
        ):
            raise self._copied_refusal(
                f"submitting job_type={spec.name!r} (its submit check reads the "
                "old store)",
                "submit a job type without a submit check, or wait for its port",
            )

    def link(  # type: ignore[override]
        self,
        *,
        id: str | int | list[str | int],
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Refuse record links regardless of selector or batch size."""
        if meta is not None or reason is not None:
            raise BadInput(
                f"{render_verb('link', self.kind)} does not accept meta=/reason=",
                next="link without meta=/reason= (see precis-link-help)",
            )
        raise self._copied_refusal("job link", _COPIED_CANCEL_NEXT)

    def _plugin_owner_kinds(self) -> frozenset[str]:
        """Kinds that opted into owning compute-lane jobs via
        ``KindSpec.can_own_jobs`` (plugin extension). Lets a
        plugin kind (e.g. autocatpath's ``pathway``) own its derived build
        job without a core edit to :data:`JOB_PARENT_KINDS`. Empty when
        the hub isn't reachable (defensive — falls back to built-ins)."""
        hub = getattr(self, "hub", None)
        if hub is None:
            return frozenset()
        out: set[str] = set()
        for k in getattr(hub, "kinds", ()) or ():
            try:
                spec = hub.handler_for(k).spec
            except Exception:
                continue
            if getattr(spec, "can_own_jobs", False):
                out.add(k)
        return frozenset(out)

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        max_bytes: int | str | None = None,
        **_kw: Any,
    ) -> Response:
        """Read a run by number or handle, a batch or /recent."""
        return self._copied_get(id=id, view=view, q=None, extras=_kw)

    def put(
        self,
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
        **_kw: Any,
    ) -> Response:
        """Enqueue one installed job under an accessible parent."""
        typed = get_job_type(job_type) if isinstance(job_type, str) else None
        if typed is not None and typed.refuse_params is not None:
            typed.refuse_params(params if isinstance(params, dict) else {})
        self._copied_put(
            {"id": _kw.get("id"), "mode": _kw.get("mode"), "job_type": job_type}
        )
        if any(v is not None for v in _kw.values()):
            raise BadInput(
                "job put accepts submission fields only",
                next="pass provider arguments in params",
            )
        if job_type is None or not str(job_type).strip():
            raise BadInput(
                'create {"path": "job/put"} requires job_type=',
                next="choose an installed job type and supply its parent_id",
            )
        spec = get_job_type(str(job_type))
        if spec is None:
            raise BadInput(
                f"unknown job_type {job_type!r}; known: {known_job_types()}",
                options=known_job_types(),
            )
        resolved_executor = executor or _default_executor_for(spec)
        if not is_known_executor(resolved_executor):
            raise BadInput(
                f"unknown executor {resolved_executor!r}",
                options=list(EXECUTOR_PROVIDES.keys()),
            )
        if resolved_executor not in spec.compatible_executors:
            raise BadInput(
                f"job_type {spec.name!r} does not support executor "
                f"{resolved_executor!r}",
                next=(f"compatible executors: {sorted(spec.compatible_executors)}"),
            )
        missing = spec.requires - EXECUTOR_PROVIDES[resolved_executor]
        if missing:
            raise BadInput(
                f"executor {resolved_executor!r} does not provide "
                f"capabilities required by {spec.name!r}: "
                f"{sorted(missing)}",
                next=(
                    "this is an executor / job_type mismatch — file a "
                    "gripe if you think the capability should be added"
                ),
            )
        if params is not None and not isinstance(params, dict):
            raise BadInput(
                "params must be an object", next="pass a JSON object in params"
            )
        params = params or {}
        _validate_params(params, spec.params_schema, job_type=spec.name)
        if spec.name == "llm_task" and os.environ.get("PRECIS_JOB_LLM_ONLY") == "1":
            from precis.workers.fleet import require_offer

            with self.store.pool.connection() as conn:
                require_offer(conn, params.get("target_node"))
        if spec.name == "llm_task" and requires is not None:
            raise BadInput(
                "llm_task reserves its own model slot",
                next="omit requires and optionally select params.target_node",
            )
        prio = validate_prio(prio)
        if requires is not None:
            from precis_worker.budget import declared

            if declared({"requires": requires}) is None:
                raise BadInput(
                    "requires must map resource names to positive integer units",
                    next="omit requires or give a positive integer for each resource",
                )
        who = self._principal()
        if isinstance(parent_id, bool):
            raise BadInput(
                "parent_id must be an integer",
                next="give the numeric id of the parent todo or job",
            )
        if parent_id is None:
            raise BadInput(
                'create {"path": "job/put"} requires parent_id — the todo this job '
                "executes, or the artifact a derived job builds",
                next="use the id of the parent todo or coordinator job",
            )
        try:
            parent_int = parent_id if isinstance(parent_id, int) else int(parent_id)
        except (TypeError, ValueError) as exc:
            raise BadInput(
                f"parent_id must be an integer, got {parent_id!r}",
                next="parent_id=<int> (the parent todo or subject artifact id)",
            ) from exc
        with self._run_tx() as conn:
            reached: list[Record] = []
            target_id: int | None = None
            if link is not None:
                relation = validate_relation(rel)
                reached.append(self._reached(conn, link, who))
                target_id = reached[-1].id
            else:
                relation = validate_relation(rel) if rel is not None else "related-to"
            resolved_idem = idem_key or (link if link is not None else None)
            text, params = gate.masked((text, params))
            reached.append(self._reached(conn, parent_int, who))
            parent_kind = reached[-1].type
            allowed_kinds = (
                _JOB_PARENT_KINDS_WITH_COORDINATOR | self._plugin_owner_kinds()
            )
            if parent_kind not in allowed_kinds:
                raise BadInput(
                    f"parent_id={parent_int} is a {parent_kind!r} ref; a job parents on a "
                    "todo or a build subject",
                    next="parent_id must address a todo or the artifact the job builds",
                )
            parent_origin: str | None = None
            if parent_kind == "job":
                # Retries share the record, executor and origin. A scoped caller
                # may only be able to read an earlier attempt.
                parents = jobapi.runs(
                    conn,
                    jobapi.Where(record=parent_int),
                    limit=1 if who.credential is None else None,
                )
                visible = self._visible_runs(conn, parents, who, named=True)
                if not visible:
                    raise NotFound(
                        f"record {parent_int!r} not found",
                        next="choose a live parent or link target",
                    )
                parent_executor = visible[0].executor
                parent_origin = visible[0].origin
                if parent_executor != "coordinator":
                    raise BadInput(
                        f"parent_id={parent_int} is a job with executor="
                        f"{parent_executor!r}; a job may only parent on a "
                        "coordinator job (extension); ordinary jobs "
                        "don't own child trees",
                        next=(
                            "parent the child on the coordinator job that owns "
                            "the fan-out, or on a todo / build subject"
                        ),
                    )

            # Compose title + meta + queued tag.
            title = f"{spec.name} ({link or 'unlinked'})"
            meta: dict[str, Any] = {
                "job_type": spec.name,
                "executor": resolved_executor,
                "params": params,
            }
            from precis.store.revision_context import current_revision_context
            from precis.workers._mint import JOB_ORIGINS, job_mint_marks

            _ctx = current_revision_context()
            if origin is not None and origin not in JOB_ORIGINS:
                raise BadInput(
                    f"origin must be one of {list(JOB_ORIGINS)}, got {origin!r}",
                    options=list(JOB_ORIGINS),
                )
            if parent_kind == "job":
                child_origin = (
                    parent_origin if parent_origin in JOB_ORIGINS else "background"
                )
                if origin is not None and origin != child_origin:
                    # The 2026-10-23 ruling: a job parent fixes the child's
                    # class — a conflicting origin= is refused, not silently
                    # dropped.
                    raise BadInput(
                        f"origin={origin!r} conflicts with the parent job's class "
                        f"{child_origin!r} — a job-parented child inherits the "
                        "parent's class",
                        next="drop origin= (the child takes the parent job's class)",
                    )
                meta["origin"] = child_origin
            elif origin == "human" and not (
                _ctx is not None and _ctx.trust_actor_type == "human"
            ):
                raise BadInput(
                    "origin='human' is reserved for an authenticated web write "
                    "(an agent's put derives 'agent')",
                    next="use origin='background' to queue behind interactive work",
                )
            elif origin is not None:
                meta["origin"] = origin
            elif _ctx is not None and _ctx.trust_actor_type == "human":
                meta["origin"] = "human"
            elif current_background_actor() is not None:
                meta["origin"] = "background"
            elif _ctx is not None:
                meta["origin"] = "agent"
            else:
                meta["origin"] = "background"
            # The rest of the derived mint stamps (gr595539) — share_key /
            # task_kind / consequence / size / submitter — the same helper
            # the worker mint door runs, on a short read connection (the
            # insert tx hasn't opened yet).
            meta.update(
                job_mint_marks(
                    conn,
                    job_type=spec.name,
                    params=params,
                    parent_id=parent_int,
                )
            )
            if resolved_idem is not None:
                meta["idem_key"] = resolved_idem
            if requires:
                meta["requires"] = dict(requires)
            parsed_tags: list[Tag] = [Tag.parse_strict("STATUS:queued", kind=self.kind)]
            if tags is not None:
                parsed_tags.extend(Tag.parse_strict(t, kind=self.kind) for t in tags)

            from precis.runtime.dispatch import request_actor

            if any(t.prefix == "STATUS" for t in parsed_tags[1:]):
                raise BadInput(
                    "STATUS: tags are owned by the job lifecycle",
                    next="drop STATUS: tags; a new job starts queued",
                )
            actor = request_actor()
            # Callers that reach the door without the runtime's refusal
            # cannot rephrase: the job keeps its text with the credential
            # removed. text and params were masked before the mint stamps;
            # what the run stores besides them is masked here. The idem
            # key is text on the run (a bare int link= is its default). It
            # is a lookup key, not prose: two keys that differ only in a
            # credential would mask to one stored key and dedupe onto each
            # other, so a key carrying a credential is refused outright.
            title = gate.masked(title)
            run_idem = str(resolved_idem) if resolved_idem is not None else None
            if run_idem is not None and gate.masked(run_idem) != run_idem:
                raise BadInput(
                    "idem_key carries a credential; it is stored and compared "
                    "as written, so it may not hold one",
                    next="pass an idem_key without secrets (a handle or a name)",
                )
            share_key = meta.get("share_key")
            if share_key is not None:
                share_key = gate.masked(str(share_key))
            data = gate.masked(
                {
                    k: v
                    for k, v in meta.items()
                    if k
                    not in {
                        "job_type",
                        "executor",
                        "params",
                        "origin",
                        "idem_key",
                        "requires",
                        "share_key",
                    }
                }
            )
            plain = self._gate(
                conn,
                "put",
                who=who,
                records=reached,
                add=[str(t) for t in parsed_tags[1:]],
                text=text,
            )
            if self._check_parent is not None:
                self._check_parent(conn, parent_int)
            # Only admitted records may be locked. Hold the parent and any
            # link target in Content's stable lock order through insertion.
            # If a concurrent writer changed the snapshot we judged, retry
            # the request with fresh inputs instead of using stale authority.
            try:
                bind(conn, actor=actor).lock([r.id for r in reached], wait=True)
            except PermissionError:
                raise NotFound(
                    "job parent or link target not found",
                    next="choose a live parent or link target",
                ) from None
            for record in reached:
                if self._reached(conn, record.id, who) != record:
                    raise BadInput(
                        "job parent or link target changed during submission",
                        next="read the current record and retry",
                    )
            number, created = jobrun.put(
                conn,
                spec.name,
                resolved_executor,
                actor=actor,
                thing=True,
                title=title,
                text=text,
                origin=meta["origin"],
                parent=parent_int,
                prio=prio if prio is not None else _DEFAULT_JOB_PRIO,
                idem_key=run_idem,
                params=params,
                requires=meta.get("requires"),
                target_host=params.get("target_node"),
                share_key=share_key,
                data=data,
            )
            if not created:
                # The existing run is named only to a caller who may see
                # it; anyone else learns that the key is taken, not by
                # which job.
                reused = jobapi.get(conn, number)
                if (
                    reused is None
                    or reused.parent != parent_int
                    or not self._admits_run(conn, reused, who)
                ):
                    raise BadInput(
                        "idem_key is in use by an active job this call cannot reuse",
                        next="choose another idem_key",
                    )
                return Response(
                    body=(
                        f"existing job id={number} for idem_key={run_idem!r} "
                        "is still active (returning that id instead of creating a duplicate)"
                    ),
                    ref_id=number,
                    reused=True,
                )
            run = self._run_for_write(conn, number)
            assert run.record is not None
            content = bind(conn, actor=actor)
            content.tag(run.record, add=plain)
            if target_id is not None:
                content.link(run.record, relation, target_id)
        return Response(
            body=(
                f"created job id={number} (STATUS:queued, "
                f"job_type={spec.name!r}, executor={resolved_executor!r}, "
                f"origin={meta['origin']!r}"
                + (f", prio={prio_display(prio)}" if prio is not None else "")
                + f"). poll: {render_verb('get', 'job', id=number)}."
            ),
            ref_id=number,
            reused=False,
        )

    def delete(  # type: ignore[override]
        self,
        *,
        id: str | int,
        reason: str | None = None,
        dry_run: bool = False,
        **_kw: Any,
    ) -> Response:
        """Refuse record deletion and its preview, with the cancellation command."""
        raise self._copied_refusal("job delete", _COPIED_CANCEL_NEXT)

    @staticmethod
    def _content_record(conn: Connection, handle: int | str) -> Record:
        """Resolve a live record for a handler write without marking a read."""
        from precis.runtime.dispatch import request_actor

        expected, separator, number = str(handle).partition(":")
        lookup = int(number) if separator and number.isdigit() else handle
        records = bind(conn, actor=request_actor()).get(lookup, follow=False)
        record = records[0] if records else None
        if (
            record is None
            or record.retired_at is not None
            or (separator and number.isdigit() and record.type != expected)
        ):
            raise NotFound(
                f"record {handle!r} not found",
                next="choose a live parent or link target",
            )
        return record

    # ── the content gate: every core write of this kind passes _gate ──

    def _principal(self) -> gate.Principal:
        """The caller the content gate judges, read as a Content door reads it."""
        return gate.principal(viewer=content_viewer(self.store))

    @staticmethod
    def _door(conn: Connection) -> gate.Door:
        """The job door for one judgment on ``conn``.

        Its _content() is the Content this call's writes go through: bound
        to the same connection (and so the same transaction) under the
        request's actor, the object _gate hands check_write. The gate reads
        the roots of reached pieces through it, so a piece named as a parent
        or link target is judged by its root as a Content door judges it.
        """
        from precis.runtime.dispatch import request_actor

        return _JobDoor(bind(conn, actor=request_actor()))

    def _reached(
        self, conn: Connection, handle: int | str, who: gate.Principal
    ) -> Record:
        """A record the call names but does not own (a parent, a link target).

        It must be one this caller's own get would be given; any other
        answers exactly as a missing one, so a refusal names nothing.
        """
        record = self._content_record(conn, handle)
        if not gate.readable(who, record, door=self._door(conn)):
            raise NotFound(
                f"record {handle!r} not found",
                next="choose a live parent or link target",
            )
        return record

    def _gate(
        self,
        conn: Connection,
        verb: str,
        *,
        who: gate.Principal,
        jobs: Sequence[Record] = (),
        records: Sequence[Record] = (),
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
        text: str | None = None,
    ) -> list[str]:
        """Refuse one core write of this kind, or return the tags it adds.

        Runs inside the write's transaction, before anything is stored, in
        the order of a Content door: a run that may not write is refused
        (the job kind declares no filing channel, so every verb is); a
        surface that gates the job kind off refuses every write, a new job
        or a run without a record included; tag names pass the shared tag
        rules (system-owned names refused); each record the write changes
        is judged as the caller's own get would judge it (``jobs`` are this
        kind's records, ``records`` the ones it reached: a parent, a link
        target); then ``gate.check_write``. Text is masked by the caller
        before it reaches this call.

        ``who`` is resolved by the caller before its transaction opens:
        the principal reads the users table on a pooled connection of its
        own, and a second checkout inside the transaction can starve the
        pool.
        """
        if who.read_only:
            refusal = gate.read_only_refusal(
                verb, _JOB_DOOR.type, _JOB_DOOR.read_only_put, {}
            )
            if refusal is not None:
                raise refusal
        if _JOB_DOOR.type in who.disabled:
            raise NotFound(
                f"{_JOB_DOOR.type} (not available on this surface)",
                next="use a surface that serves the job kind",
            )
        additions = _relations._tags(list(add), "add")
        removals = _relations._tags(list(remove), "remove")
        # Each record is judged on its own id. A job is judged as named (its
        # kind, the surface, the owner) and also against the request's
        # credential: a door call does not pass the transport's judgment of
        # the id it was given, so a credential that admits some of the
        # records a call writes passes none on the strength of another.
        # One door for the whole judgment: its Content is the one the
        # write goes through, so the read checks and check_write see one
        # transaction.
        door = self._door(conn)
        for named, asked, rows in (
            (True, True, jobs),
            (True, False, jobs),
            (False, False, records),
        ):
            verdicts = gate.check_read(who, rows, door=door, asked=asked)
            for row, verdict in zip(rows, verdicts, strict=True):
                if verdict is not None:
                    # The refusal names nothing: a job's backing record is
                    # not the run number the caller gave, and a record the
                    # call only reached was never named.
                    raise NotFound(
                        "a job this call names was not found"
                        if named
                        else "a record this call reaches was not found",
                        next="choose a live job, parent or link target",
                    )
        return gate.check_write(
            who,
            gate.Write(
                verb,
                subjects=[*jobs, *records],
                add=additions,
                remove=removals,
                text=text,
            ),
            door=door,
            content=door._content(),
        ).add

    @staticmethod
    def _run_for_write(conn: Connection, number: int) -> jobapi.Run:
        """Require the selected run while preserving its transaction lock."""
        run = jobapi.hold(conn, number)
        if run is None:
            raise NotFound(
                f"job id={number} not found",
                next="check the job number and retry",
            )
        return run

    def _job_records(self, conn: Connection, run: jobapi.Run) -> list[Record]:
        """The run's own record, when it has one, as the subject of a write."""
        from precis.runtime.dispatch import request_actor

        if run.record is None:
            return []
        rows = bind(conn, actor=request_actor()).get(run.record, follow=False)
        return list(rows[:1])

    def _admits_run(
        self, conn: Connection, run: jobapi.Run, who: gate.Principal
    ) -> bool:
        """A write or an idempotency hit names the same attempt as a card read."""
        return bool(self._visible_runs(conn, [run], who, named=True))

    def _run_for_caller(
        self, conn: Connection, number: int, who: gate.Principal
    ) -> jobapi.Run:
        """Hold the run the caller named, judged before anything about it is said.

        A run the caller may not name answers exactly as a missing one, so
        neither its state nor its backing record leaks through a refusal.
        """
        run = jobapi.hold(conn, number)
        if run is None or not self._admits_run(conn, run, who):
            raise NotFound(
                f"job id={number} not found",
                next="check the job number and retry",
            )
        return run

    # A queued job has no active worker to complete its cancellation.
    _AGENT_TRANSITIONS: dict[str, frozenset[str]] = {
        "queued": frozenset({"cancelled", "cancel_requested"}),
        "yielded": frozenset({"cancelled", "cancel_requested"}),
        "submitted": frozenset({"cancel_requested"}),
        "running": frozenset({"cancel_requested"}),
        "waiting_children": frozenset({"cancel_requested"}),
        "waiting_time": frozenset({"cancel_requested"}),
        "waiting_ask_user": frozenset({"cancel_requested"}),
        "waiting_manual_kick": frozenset({"cancel_requested"}),
        "parked": frozenset({"cancel_requested"}),
        "cancel_requested": frozenset({"cancelled"}),
        "succeeded": frozenset(),
        "failed": frozenset(),
        "cancelled": frozenset(),
        "timed-out": frozenset(),
    }

    def _guard_tag_add(
        self, ref_id: int, added: list[Tag], pre_tags: set[Tag]
    ) -> list[Tag]:
        current = next(
            (
                t.value
                for t in pre_tags
                if t.namespace == "closed" and t.prefix == "STATUS"
            ),
            None,
        )
        out: list[Tag] = []
        for t in added:
            if t.namespace != "closed" or t.prefix != "STATUS" or t.value == current:
                out.append(t)
                continue
            allowed = self._AGENT_TRANSITIONS.get(current or "", None)
            if allowed is None:  # no status yet: nothing to protect
                out.append(t)
                continue
            if t.value not in allowed:
                raise BadInput(
                    f"job id={ref_id} is STATUS:{current}; an agent cannot set "
                    f"STATUS:{t.value} by hand",
                    options=sorted(allowed),
                    next=_COPIED_CANCEL_NEXT,
                )
            if current in ("queued", "yielded") and t.value == "cancel_requested":
                t = Tag.closed("STATUS", "cancelled")
            out.append(t)
        return out

    def _write_tag_add(
        self, ref_id: int, tag: Tag, pre_tags: set[Tag], *, conn: Any
    ) -> None:
        """Write job status changes through the named run transitions."""
        current = next(
            (
                t.value
                for t in pre_tags
                if t.namespace == "closed" and t.prefix == "STATUS"
            ),
            None,
        )
        if (
            tag.namespace == "closed"
            and tag.prefix == "STATUS"
            and current is not None
            and tag.value != current
        ):
            if tag.value == CANCEL_REQUESTED or (
                current in (QUEUED, YIELDED) and tag.value == CANCELLED
            ):
                run_state.cancel(self.store, ref_id, conn=conn)
                return
            if current == CANCEL_REQUESTED and tag.value == CANCELLED:
                run_state.close(self.store, ref_id, CANCELLED, conn=conn)
                return
        raise BadInput(
            "Only cancellation can change the job status",
            options=["STATUS:cancel_requested"],
        )

    def _tag_run(
        self,
        ref_id: int,
        *,
        add: list[str] | None,
        remove: list[str] | None,
        reason: str | None,
    ) -> Response:
        """Keep lifecycle changes on the run and descriptive tags on its thing."""
        from precis.runtime.dispatch import request_actor

        if not add and not remove:
            raise BadInput(
                f"{render_verb('tag', self.kind, id='<id>')} requires add= or remove=",
                next=render_verb("tag", self.kind, id="<id>", add=["topic-..."]),
            )
        added = [Tag.parse_strict(t, kind=self.kind) for t in add or []]
        removed = [Tag.parse_strict(t, kind=self.kind) for t in remove or []]
        if any(t.prefix == "STATUS" for t in removed):
            raise BadInput(
                f"job id={ref_id}: removing STATUS: tags is not supported",
                next="use a permitted STATUS: transition with add=",
            )
        reason_s = gate.masked((reason or "").strip())
        # Resolved before the transaction: the principal reads the users
        # table on a connection of its own.
        who = self._principal()
        with self._run_tx() as conn:
            # Judged before its status is read into a refusal.
            run = self._run_for_caller(conn, ref_id, who)
            content = bind(conn, actor=request_actor())
            jobs = self._job_records(conn, run)
            pre_tags = {Tag.closed("STATUS", run.state)}
            if run.record is not None:
                pre_tags.update(
                    t
                    for name in self._content_record(conn, run.record).tags
                    if (t := Tag.parse(name)).prefix != "STATUS"
                )
            added = self._guard_tag_add(ref_id, added, pre_tags)
            plain = [t for t in added if t.prefix != "STATUS"]
            if run.record is None and (plain or removed):
                raise BadInput(
                    f"job id={ref_id} has no thing to tag",
                    next="tag its parent record instead",
                )
            # Lifecycle moves are named transitions on the run; the gate
            # judges every name the call adds or removes.
            self._gate(
                conn,
                "tag",
                who=who,
                jobs=jobs,
                records=[],
                add=[str(t) for t in added],
                remove=[str(t) for t in removed],
                text=reason_s or None,
            )
            for index, tag in enumerate(added):
                if tag.prefix == "STATUS" and tag.value != run.state:
                    # The caller's run is still locked. A manual terminal tag
                    # cannot establish that the node stopped an invocation.
                    if (
                        run.state in (RUNNING, CANCEL_REQUESTED)
                        and tag.value == CANCELLED
                        and (
                            run.launch_outstanding
                            or (
                                isinstance(run.reserved, dict)
                                and "hold_ids" in run.reserved
                            )
                        )
                    ):
                        raise BadInput(
                            f"job id={ref_id} could not change STATUS:{run.state} to STATUS:{tag.value}",
                            next="request cancellation and let the owning worker confirm the stop",
                        )
                    self._write_tag_add(ref_id, tag, pre_tags, conn=conn)
                    changed = self._run_for_write(conn, ref_id)
                    if tag.value == CANCEL_REQUESTED and changed.state == CANCELLED:
                        added[index] = Tag.closed("STATUS", CANCELLED)
                    elif changed.state != tag.value:
                        raise BadInput(
                            f"job id={ref_id} could not change STATUS:{run.state} to STATUS:{tag.value}",
                            next="request cancellation, or wait for the worker to finish",
                        )
            after_add = set(pre_tags)
            if run.record is not None:
                if plain:
                    content.tag(run.record, add=[str(t) for t in plain])
                    after_add = {
                        Tag.parse(t)
                        for t in self._content_record(conn, run.record).tags
                    }
                if removed:
                    content.tag(run.record, remove=[str(t) for t in removed])
            if run.state != CANCELLED and any(
                t.prefix == "STATUS" and t.value == CANCELLED for t in added
            ):
                jobrun.event(
                    conn, ref_id, "cancelled", request_actor(), {"by": "agent tag"}
                )
            if reason_s:
                jobrun.event(
                    conn, ref_id, "retagged", request_actor(), {"reason": reason_s}
                )
        displaced = [
            (old, tag)
            for tag in added
            if tag.namespace == "closed"
            for old in sorted(pre_tags, key=str)
            if old.namespace == "closed" and old.prefix == tag.prefix and old != tag
        ]
        return Response(
            body=_tag_response_body(
                sense=self.sense,
                ref_id=ref_id,
                added=added,
                removed_ok=[t for t in removed if t in after_add],
                removed_subsumed=[
                    t for t in removed if t in pre_tags and t not in after_add
                ],
                removed_noop=[
                    t for t in removed if t not in pre_tags and t not in after_add
                ],
                displaced=displaced,
            )
        )

    def tag(  # type: ignore[override]
        self,
        *,
        id: str | int,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        prio: int | None = None,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        prio = validate_prio(prio)
        # Plain tags and cancel; other lifecycle moves come later.
        other = sorted(
            t
            for t in add or []
            if isinstance(t, str)
            and t.startswith("STATUS:")
            and t not in (f"STATUS:{CANCEL_REQUESTED}", f"STATUS:{CANCELLED}")
        )
        if isinstance(id, list):
            raise self._copied_refusal("tagging a batch of ids", _COPIED_CANCEL_NEXT)
        if prio is not None:
            raise self._copied_refusal("tag prio=", _COPIED_CANCEL_NEXT)
        if other:
            raise self._copied_refusal(f"tagging {other}", _COPIED_CANCEL_NEXT)
        return self._tag_run(self._copied_id(id), add=add, remove=remove, reason=reason)

    def search(
        self,
        *,
        under: str | int | None = None,
        q: str | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        view: str | None = None,
        status: str | None = None,
        page_size: int = 10,
        page: int = 1,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        job_type: str | None = None,
        **kw: Any,
    ) -> Response:
        limit = kw.pop("limit", None)
        return self._copied_search(
            q=q,
            tags=tags,
            job_type=job_type,
            status=status,
            since=since,
            until=until,
            page=page,
            page_size=int(limit) if limit is not None else page_size,
            mode=mode,
            id_min=id_min,
            id_max=id_max,
            extras={"under": under, "view": view, **kw},
        )


def _job_window_bound(value: Any, field: str) -> datetime | None:
    """``since=``/``until=`` on job search: an ISO timestamp OR a span —
    ``'30m'`` / ``'6h'`` / ``'7d'`` / ``'1w'`` mean "that long ago", and a
    bare ``'24'`` means 24 hours, the same shorthand ``/logs`` and
    ``/delta`` already take (gr536316: the diagnosis windows agents
    actually write; gr735229: minutes and weeks). Anything else defers to
    :func:`_parse_window_bound`, which now shares the span contract; a
    value matching neither gets a rejection naming both.

    A *bare* number is refused when it's year-shaped
    (:data:`_JOB_YEAR_LIKE`) or past
    :data:`_JOB_WINDOW_BARE_HOURS_MAX`: ``since='2026'`` is almost
    always a mistyped ISO year, not "2026 hours ago", and silently
    reading it as an age returns a wrong but plausible-looking window
    (gr536316 fix round 1). An explicit unit suffix stays unbounded —
    the unit says the caller meant a span.
    """
    if value is None or isinstance(value, datetime):
        return _parse_window_bound(value, field)
    text = str(value).strip()
    if (ago := span_ago(text)) is not None:
        return ago
    m = re.fullmatch(r"\d+(?:\.\d+)?", text)
    if m:
        hours = float(text)
        if hours > _JOB_WINDOW_BARE_HOURS_MAX or _JOB_YEAR_LIKE.fullmatch(text):
            iso = f"{text}-01-01" if _JOB_YEAR_LIKE.fullmatch(text) else "2026-01-01"
            raise BadInput(
                f"{field}={value!r} is ambiguous — a bare number reads "
                f"as {hours:g} hours ago; an ISO year needs a full date, "
                "an age needs a unit suffix",
                next=f"{field}='{text}h' (that many hours ago) · "
                f"{field}='{iso}' (an ISO date)",
            )
        return datetime.now(UTC) - timedelta(hours=hours)
    try:
        return _parse_window_bound(value, field)
    except BadInput:
        raise BadInput(
            f"{field}={value!r} must be {SPAN_FORMS}",
            next=f"{field}='30m' · {field}='7d' · {field}='2026-10-01T00:00:00Z'",
        ) from None


def _error_line(text: str) -> str:
    """One display line: whitespace collapsed, capped at
    :data:`_CARD_ERROR_CHARS`. Unlike ``_norm_error_head`` the digits
    stay — this names *this* job's attempts and quotas, not a folded
    failure family."""
    line = _COUNT_HEAD_WS.sub(" ", text).strip()
    if len(line) > _CARD_ERROR_CHARS:
        line = line[: _CARD_ERROR_CHARS - 1] + "…"
    return line


def _default_executor_for(spec: Any) -> str:
    """Pick a default executor for ``spec`` when caller omits one."""
    declared = getattr(spec, "default_executor", None)
    if declared is not None and declared in spec.compatible_executors:
        # The job_type named its own lane (gr592838): a non-LLM job_type
        # like draft_export routes off the agent lane by default —
        # ordinary puts and the web export button follow it.
        return declared
    if DEFAULT_EXECUTOR in spec.compatible_executors:
        return DEFAULT_EXECUTOR
    # The spec is locally inconsistent if it lists no executors,
    # but the dispatcher in put() catches the empty-set case and
    # surfaces a clear error.
    return next(iter(sorted(spec.compatible_executors)), DEFAULT_EXECUTOR)


def _integer_param(key: str, value: Any, declaration: dict[str, Any]) -> None:
    """Keep JSON booleans distinct from integers and honor both inclusive limits."""
    if type(value) is not int:
        raise BadInput(
            f"params.{key} must be an integer (got {type(value).__name__})",
            next=f"retry with params.{key} as a JSON integer (params={{{key!r}: 1}})",
        )
    lower = declaration.get("minimum")
    upper = declaration.get("maximum")
    if lower is not None and value < lower:
        raise BadInput(
            f"params.{key} must be at least {lower}",
            next=f"retry with params.{key} >= {lower}",
        )
    if upper is not None and value > upper:
        raise BadInput(
            f"params.{key} must be at most {upper}",
            next=f"retry with params.{key} <= {upper}",
        )


def _validate_params(
    params: dict[str, Any], schema: dict[str, Any], *, job_type: str
) -> None:
    """Tiny jsonschema-shaped validator.

    Implements only the bits v1 needs: ``required`` + per-property
    ``type`` (``integer`` with inclusive bounds / ``string`` / ``object``) +
    ``additionalProperties=False`` + string ``pattern`` (jsonschema
    ``re.search`` semantics — declared patterns are enforced, never
    decoration). Swap for ``jsonschema`` if a job_type's schema ever
    needs richer constraints.
    """
    if not isinstance(params, dict):
        raise BadInput(
            f"params must be a dict for job_type={job_type!r}",
            next="params={...}",
        )
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    for key in required:
        if key not in params:
            raise BadInput(
                f"job_type={job_type!r} requires params.{key}",
                next=f"params={{{key!r}: ...}}",
            )
    if schema.get("additionalProperties") is False:
        unknown = set(params) - set(properties)
        if unknown:
            raise BadInput(
                f"job_type={job_type!r} got unknown params: {sorted(unknown)}",
                next=f"allowed params: {sorted(properties)}",
            )
    for key, value in params.items():
        prop_schema = properties.get(key)
        if not isinstance(prop_schema, dict):
            continue
        expected = prop_schema.get("type")
        if expected == "integer":
            _integer_param(key, value, prop_schema)
        if expected == "string" and not isinstance(value, str):
            raise BadInput(
                f"params.{key} must be a string (got {type(value).__name__})",
                next=f"retry with params.{key} as a JSON string "
                f"(params={{{key!r}: 'value'}})",
            )
        if expected == "object" and not isinstance(value, dict):
            raise BadInput(
                f"params.{key} must be an object (got {type(value).__name__})",
                next=f"retry with params.{key} as a JSON object "
                f"(params={{{key!r}: {{'k': 'v'}}}})",
            )
        pattern = prop_schema.get("pattern")
        if pattern and isinstance(value, str) and re.search(pattern, value) is None:
            raise BadInput(
                f"params.{key} does not match pattern {pattern!r} (got {value!r})",
                next=f"retry with params.{key} matching {pattern!r}",
            )
