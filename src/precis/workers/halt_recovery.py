"""Release audited halt parks and probe a shared infrastructure outage.

The alert is the durable breaker state; job halt receipts are its event
history. Maintenance and dispatch admission share a transaction advisory
lock, so multiple dispatch workers cannot admit simultaneous probes.
Unknown receipts never become automatic retries. Existing exclusion tags
remain authoritative after this module removes its own recovery park.
Dispatch releases audited parks explicitly: the older parked-child bypass
does not release a directly parked todo. A clean probe or owner resolution
releases the cohort, so a fleet outage does not poison many individual
tasks; owner holds and non-agent executor lanes stay independent. Legacy
halts are surfaced by nursery rather than automatically retried.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content, read
from psycopg.types.json import Jsonb

from precis import jobapi
from precis.alert_ids import RULES_BY_ID
from precis.alerts import _flip_resolved, raise_alert
from precis.jobrows import results as jobrow_results
from precis.store.types import Tag
from precis.workers.claim_gates import serialize
from precis.workers.executors._common import TERMINAL
from precis.workers.halt_retry import assess_halt_retry

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store import Store

SOURCE = RULES_BY_ID["breaker:infra-outage/infra"].rule
FINGERPRINT = "infra"
COOLDOWN_S = 15 * 60
MAX_COOLDOWN_S = 24 * 60 * 60
_LOCK_NAME = "precis:halt-recovery"
_UNCERTAIN = "ask-user:uncertain-halt-outcome"
#: Probe tick exhaustions that still prove the lane healthy: the tick ran a
#: full audited budget (max-turns, budget cap, wall-clock timeout) instead
#: of stopping on a still-broken environment or a quota window.
_CLEAN_EXHAUSTION = frozenset({"max_turns", "budget", "timeout"})


def _is_hold(tag: str) -> bool:
    return tag in ("halt", "ask-user") or tag.startswith(
        ("halt:", "ask-user:", "waiting-for:", "child-failed:")
    )


def _tags(
    store: Store,
    conn: Connection,
    parent: int,
    *,
    add: tuple[str, ...] | list[str] = (),
    remove: tuple[str, ...] | list[str] = (),
) -> None:
    if jobapi.on_run():
        Content(conn, actor=jobapi.WORKER_ACTOR).tag(parent, add=add, remove=remove)
    else:
        for tag in remove:
            store.remove_tag(parent, Tag.open(tag), conn=conn)
        for tag in add:
            store.add_tag(parent, Tag.open(tag), set_by="system", conn=conn)


def _run_probe(
    conn: Connection, parent: int, after: int, *, since: datetime | None = None
) -> tuple[dict[str, Any], str] | None:
    runs = jobapi.runs(
        conn,
        jobapi.Where(parent=parent, job_type="plan_tick", since=since),
        order="oldest",
    )
    run = next((run for run in runs if run.id > after), None)
    rows = Content(conn, actor=jobapi.WORKER_ACTOR).get(parent)
    probe = rows[0].state.get("job.halt_probe") if rows else None
    number = probe.get("run") if isinstance(probe, dict) else None
    if (
        isinstance(probe, dict)
        and isinstance(number, int)
        and number > after
        and (
            since is None
            or (
                (created := _time(probe.get("created_at"))) is not None
                and created >= since
            )
        )
        and (run is None or number < run.id)
    ):
        return dict(probe), str(probe.get("outcome", "queued"))
    if run is not None:
        return jobapi.run_meta(run), run.state
    return None


def _lock(conn: Connection) -> bool:
    return serialize(conn, _LOCK_NAME)


def _lock_parent(conn: Connection, parent: int, *, skip: bool = False) -> bool:
    """Serialize recovery decisions without locking content's storage rows."""
    return serialize(conn, f"halt-recovery:{parent}", wait=not skip)


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def _save_halt(conn: Connection, ref_id: int, halt: dict[str, Any]) -> None:
    if jobapi.on_run():
        Content(conn, actor=jobapi.WORKER_ACTOR).state(ref_id, "factory.halt", halt)
        return
    conn.execute(
        "UPDATE refs SET meta = jsonb_set(meta, '{halt}', %s), updated_at = now() "
        "WHERE ref_id = %s",
        (Jsonb(halt), ref_id),
    )


def _save_breaker(conn: Connection, ref_id: int, state: dict[str, Any]) -> None:
    if jobapi.on_run() and state.get("breaker_state") == "closed":
        Content(conn, actor=jobapi.WORKER_ACTOR).state(
            None,
            "job.halt_watermark",
            {
                "run": state.get("halt_watermark", 0),
                "at": datetime.now(UTC).isoformat(),
            },
        )
    conn.execute(
        "UPDATE refs SET meta = meta || %s, updated_at = now() WHERE ref_id = %s",
        (Jsonb(state), ref_id),
    )


def _receipt_safe(conn: Connection, parent_id: int, halt: dict[str, Any]) -> bool:
    job_ref = halt.get("job_ref")
    if halt.get("retry_safe") is not True or not isinstance(job_ref, int):
        return False
    if jobapi.on_run():
        rows = Content(conn, actor=jobapi.WORKER_ACTOR).get(parent_id)
        receipt = rows[0].state.get("factory.halt") if rows else None
        return (
            isinstance(receipt, dict)
            and receipt.get("retry_safe") is True
            and receipt.get("job_ref") == job_ref
        )
    row = jobrow_results.halt_receipt(conn, job_id=job_ref, parent_id=parent_id)
    return bool(
        row
        and isinstance(row[0], dict)
        and row[0].get("retry_safe") is True
        and row[0].get("job_ref") == job_ref
    )


def _park_rows(conn: Connection, *, probe: bool = False) -> list[Any]:
    """Lock only recovery parks; skip an in-flight tick's locked parent."""
    if jobapi.on_run():
        content = Content(conn, actor=jobapi.WORKER_ACTOR)
        rows = []
        offset = 0
        while True:
            parents = content.find(types="todo", limit=1000, offset=offset)
            assert isinstance(parents, list)
            for parent in parents:
                halt = parent.state.get("factory.halt")
                if not isinstance(halt, dict) or any(
                    t.startswith("STATUS:") and t not in ("STATUS:open", "STATUS:doing")
                    for t in parent.tags
                ):
                    continue
                for tag in parent.tags:
                    if not (
                        (
                            (
                                tag == "waiting-for:infra"
                                or tag.startswith("waiting-for:outage-")
                            )
                            and halt.get("class") == "infra"
                        )
                        or (
                            tag == "waiting-for:plan-repair"
                            and halt.get("class") == "misconceived"
                        )
                    ):
                        continue
                    if probe and any(
                        _is_hold(other) and other != tag for other in parent.tags
                    ):
                        continue
                    rows.append((parent.id, halt, tag))
            if len(parents) < 1000:
                break
            offset += len(parents)
        rows.sort(
            key=lambda row: (
                0
                if row[2] == "waiting-for:infra"
                else 1
                if row[2] == "waiting-for:plan-repair"
                else 2,
                row[1].get("retry_at") or "~",
                row[0],
            )
        )
        locked: list[tuple[Any, Any, Any]] = []
        for parent_id, _, tag in rows:
            if len(locked) >= 200:
                break
            if not _lock_parent(conn, parent_id, skip=True):
                continue
            # Re-read after the advisory lock: a tick may have replaced
            # the receipt or park while this pass was enumerating.
            fresh = content.get(parent_id)
            if not fresh or fresh[0].type != "todo" or fresh[0].retired_at is not None:
                continue
            parent = fresh[0]
            halt = parent.state.get("factory.halt")
            if (
                tag not in parent.tags
                or not isinstance(halt, dict)
                or halt.get("class")
                != ("misconceived" if tag == "waiting-for:plan-repair" else "infra")
                or any(
                    t.startswith("STATUS:") and t not in ("STATUS:open", "STATUS:doing")
                    for t in parent.tags
                )
                or (probe and any(_is_hold(t) and t != tag for t in parent.tags))
            ):
                continue
            locked.append((parent_id, halt, tag))
        return locked
    probe_filter = ""
    if probe:
        probe_filter = """
           AND NOT EXISTS (
               SELECT 1 FROM ref_tags ht JOIN tags h ON h.tag_id = ht.tag_id
                WHERE ht.ref_id = r.ref_id AND h.namespace = 'OPEN'
                  AND h.value <> t.value
                  AND (h.value = 'halt' OR h.value LIKE 'halt:%%'
                       OR h.value = 'ask-user' OR h.value LIKE 'ask-user:%%'
                       OR h.value LIKE 'waiting-for:%%' OR h.value LIKE 'child-failed:%%')
           )
        """
    return conn.execute(
        """
        SELECT r.ref_id, r.meta->'halt', t.value
          FROM refs r JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND t.namespace = 'OPEN'
           AND ((t.value = 'waiting-for:infra' AND r.meta->'halt'->>'class' = 'infra')
                OR (t.value = 'waiting-for:plan-repair'
                    AND r.meta->'halt'->>'class' = 'misconceived')
                OR (t.value LIKE 'waiting-for:outage-%%'
                    AND r.meta->'halt'->>'class' = 'infra'))
           AND NOT EXISTS (
               SELECT 1 FROM ref_tags st JOIN tags s ON s.tag_id = st.tag_id
                WHERE st.ref_id = r.ref_id AND s.namespace = 'STATUS'
                  AND s.value NOT IN ('open', 'doing')
           )
        """
        + probe_filter
        + """
         ORDER BY CASE WHEN t.value = 'waiting-for:infra' THEN 0
                       WHEN t.value = 'waiting-for:plan-repair' THEN 1 ELSE 2 END,
                  r.meta->'halt'->>'retry_at' NULLS LAST, r.ref_id
         LIMIT 200
         FOR UPDATE OF r SKIP LOCKED
        """
    ).fetchall()


def _release(
    store: Store, conn: Connection, parent_id: int, halt: dict[str, Any], tag: str
) -> bool:
    if not _receipt_safe(conn, parent_id, halt):
        _tags(store, conn, parent_id, add=[_UNCERTAIN], remove=[tag])
        return False
    _tags(store, conn, parent_id, remove=[tag])
    halt = {**halt, "retry_released": True}
    halt.pop("retry_at", None)
    _save_halt(conn, parent_id, halt)
    return True


def _open_breaker(conn: Connection) -> tuple[int, dict[str, Any]] | None:
    row = conn.execute(
        "SELECT ref_id, meta FROM refs WHERE kind = 'alert' AND retired_at IS NULL "
        "AND alert_source = %s AND fingerprint = %s AND resolved_at IS NULL "
        "ORDER BY ref_id DESC LIMIT 1",
        (SOURCE, FINGERPRINT),
    ).fetchone()
    return (int(row[0]), dict(row[1])) if row else None


def _trip(
    store: Store, conn: Connection, now: datetime
) -> tuple[int, dict[str, Any]] | None:
    # A resolved episode's receipts must not immediately reopen it. The
    # watermark includes every halt seen before close, including probes.
    previous = conn.execute(
        "SELECT meta->>'halt_watermark', resolved_at FROM refs WHERE kind = 'alert' "
        "AND alert_source = %s AND fingerprint = %s AND resolved_at IS NOT NULL "
        "ORDER BY ref_id DESC LIMIT 1",
        (SOURCE, FINGERPRINT),
    ).fetchone()
    if jobapi.on_run():
        watermark = (
            Content(conn, actor=jobapi.WORKER_ACTOR)
            .states("job.halt_watermark")
            .get("job.halt_watermark")
        )
        closed_at = _time(watermark.get("at")) if isinstance(watermark, dict) else None
        previous = (None, closed_at) if closed_at else previous
        rows = []
        for run in jobapi.runs(
            conn,
            jobapi.Where(
                job_type="plan_tick",
                states=jobapi.TERMINAL,
                time="finished_at",
                since=now - timedelta(minutes=30),
                data={"halt_class": "infra"},
            ),
        ):
            receipt = (run.data or {}).get("halt")
            rows.append(
                (
                    run.id,
                    run.parent,
                    receipt.get("at") if isinstance(receipt, dict) else None,
                )
            )
    else:
        rows = jobrow_results.infra_halts_since(conn, since=now - timedelta(minutes=30))
    # Metadata edits must not turn historical receipts into fresh events.
    events = [
        row
        for row in rows
        if (at := _time(row[2])) is not None
        and now - timedelta(minutes=30) <= at <= now
        and (not previous or at > previous[1])
    ]
    if len(events) < 3 or len({row[1] for row in events}) < 2:
        return None
    state = {
        "breaker_state": "open",
        "cooldown_s": COOLDOWN_S,
        "next_probe_at": (now + timedelta(seconds=COOLDOWN_S)).isoformat(),
        "halt_watermark": max(int(row[0]) for row in events),
    }
    alert_id, _ = raise_alert(
        store,
        source=SOURCE,
        fingerprint=FINGERPRINT,
        title="Agent todo lane paused: repeated infrastructure halts",
        detail="Three infrastructure halts across at least two todos within 30 minutes. "
        "One audited cohort member will probe after cooldown; resolving this alert "
        "releases audited cohort parks on the next dispatch pass.",
        severity="critical",
        extra_meta=state,
    )
    return alert_id, state


def _watermark(conn: Connection) -> int:
    if jobapi.on_run():
        rows = jobapi.runs(
            conn,
            jobapi.Where(
                job_type="plan_tick",
                states=jobapi.TERMINAL,
                data={"halt_class": "infra"},
            ),
            limit=1,
        )
        previous = (
            Content(conn, actor=jobapi.WORKER_ACTOR)
            .states("job.halt_watermark")
            .get("job.halt_watermark")
        )
        number = previous.get("run") if isinstance(previous, dict) else None
        return max(rows[0].id if rows else 0, number if isinstance(number, int) else 0)
    row = jobrow_results.infra_halt_watermark(conn)
    return int(row[0]) if row else 0


def _probe_result(
    conn: Connection, state: dict[str, Any], now: datetime
) -> bool | None:
    parent = state.get("probe_parent")
    after = state.get("probe_after_job", 0)
    if not isinstance(parent, int) or not isinstance(after, int):
        return False
    row: Any
    if jobapi.on_run():
        row = _run_probe(
            conn, parent, after, since=_time(state.get("probe_started_at"))
        )
    else:
        row = jobrow_results.halt_probe_result(
            conn, parent_id=parent, after_job_id=after
        )
    if row is not None:
        meta, status = row
        if status not in TERMINAL:
            return None
        if (
            status != "succeeded"
            or meta.get("halt")
            or meta.get("recovery_retry_blocked")
        ):
            return False
        # A routine resumable exhaustion is a healthy tick cut off mid-work
        # — common on this path, not a probe failure. An environment or
        # window stop (``no-precis-tools``, ``paused``, an unknown reason)
        # proves nothing either way and stays inconclusive.
        reason = meta.get("resumed_reason")
        return reason is None or reason in _CLEAN_EXHAUSTION
    started = _time(state.get("probe_started_at"))
    return False if started and now >= started + timedelta(minutes=15) else None


def _probe_available(conn: Connection, parent_id: int, cohort_tag: str) -> bool:
    """A separate hold or live child must not monopolize cohort sampling."""
    if jobapi.on_run():
        tags = read.tags_of(conn, ids=[parent_id])
        if any(_is_hold(tag.value) and tag.value != cohort_tag for tag in tags):
            return False
        content = Content(conn, actor=jobapi.WORKER_ACTOR)
        offset = 0
        while True:
            children = content.find(
                types="todo", parent=parent_id, limit=1000, offset=offset
            )
            assert isinstance(children, list)
            if any(
                tag.startswith("STATUS:")
                and tag not in {"STATUS:done", "STATUS:won't-do", "STATUS:auto-timeout"}
                for child in children
                for tag in child.tags
            ):
                return False
            if len(children) < 1000:
                break
            offset += len(children)
        return (
            jobapi.count(conn, jobapi.Where(parent=parent_id, states=jobapi.LIVE))[0].n
            == 0
        )
    return (
        jobrow_results.halt_probe_available(
            conn,
            parent_id=parent_id,
            cohort_tag=cohort_tag,
            child_parent_id=parent_id,
            terminal_statuses=list(TERMINAL),
        )
        is not None
    )


def advance_halt_recovery(store: Store) -> None:
    """One bounded maintenance pass, before dispatch candidate enumeration."""
    now = datetime.now(UTC)
    with store.tx() as conn:
        if not _lock(conn):
            return
        active = _open_breaker(conn) or _trip(store, conn, now)
        rows = _park_rows(conn)
        if active is None:
            for parent_id, raw_halt, tag in rows:
                halt = dict(raw_halt) if isinstance(raw_halt, dict) else {}
                due = _time(halt.get("retry_at"))
                if tag.startswith("waiting-for:outage-"):
                    alert_id = tag.removeprefix("waiting-for:outage-")
                    resolved = conn.execute(
                        "SELECT 1 FROM refs WHERE kind = 'alert' AND ref_id::text = %s "
                        "AND alert_source = %s AND resolved_at IS NOT NULL",
                        (alert_id, SOURCE),
                    ).fetchone()
                    if resolved:
                        _release(store, conn, int(parent_id), halt, tag)
                elif due is not None and due <= now:
                    _release(store, conn, int(parent_id), halt, tag)
            return

        alert_id, state = active
        cohort_tag = f"waiting-for:outage-{alert_id}"
        # Enroll all waiting infra victims, including those that failed
        # before the trip; unrelated blocked/repair parks stay independent.
        for parent_id, raw_halt, tag in rows:
            halt = dict(raw_halt) if isinstance(raw_halt, dict) else {}
            if tag == "waiting-for:infra" and halt.get("class") == "infra":
                _tags(store, conn, int(parent_id), add=[cohort_tag], remove=[tag])
                halt["outage_alert"] = alert_id
                halt["tag"] = cohort_tag
                _save_halt(conn, int(parent_id), halt)
            elif tag == "waiting-for:plan-repair":
                due = _time(halt.get("retry_at"))
                if due is not None and due <= now:
                    _release(store, conn, int(parent_id), halt, tag)

        if state.get("breaker_state") == "half-open":
            result = _probe_result(conn, state, now)
            if result is None:
                return
            if result:
                # Cohort tags and alert resolution commit together. Rows
                # locked by an in-flight tick are swept after resolution.
                for parent_id, raw_halt, tag in _park_rows(conn):
                    if tag == cohort_tag:
                        _release(store, conn, int(parent_id), dict(raw_halt or {}), tag)
                state["halt_watermark"] = _watermark(conn)
                state["breaker_state"] = "closed"
                _save_breaker(conn, alert_id, state)
                _flip_resolved(store, conn, alert_id, resolved_by="infra-probe")
                return
            cooldown = min(int(state.get("cooldown_s", COOLDOWN_S)) * 2, MAX_COOLDOWN_S)
            probe = state.get("probe_parent")
            # The failed probe may have changed class or acquired an
            # uncertain-outcome hold; never replace that decision.
            if isinstance(probe, int):
                row: Any
                if jobapi.on_run():
                    parents = (
                        Content(conn, actor=jobapi.WORKER_ACTOR).get(probe)
                        if _lock_parent(conn, probe, skip=True)
                        else []
                    )
                    row = (parents[0].state.get("factory.halt"),) if parents else None
                else:
                    row = conn.execute(
                        "SELECT meta->'halt' FROM refs WHERE ref_id = %s "
                        "FOR UPDATE SKIP LOCKED",
                        (probe,),
                    ).fetchone()
                if row and isinstance(row[0], dict) and row[0].get("class") == "infra":
                    halt = dict(row[0])
                    after = state.get("probe_after_job", 0)
                    probe_job = (
                        _run_probe(
                            conn,
                            probe,
                            after,
                            since=_time(state.get("probe_started_at")),
                        )
                        if jobapi.on_run()
                        else jobrow_results.halt_probe_meta(
                            conn, parent_id=probe, after_job_id=after
                        )
                    )
                    fresh_receipt = (
                        isinstance(halt.get("job_ref"), int) and halt["job_ref"] > after
                    )
                    probe_meta = probe_job[0] if probe_job else None
                    receipt_ok = _receipt_safe(conn, probe, halt)
                    uncertain = probe_job is not None and (
                        not receipt_ok
                        or (
                            not fresh_receipt
                            and isinstance(probe_meta, dict)
                            and bool(probe_meta.get("recovery_retry_blocked"))
                        )
                    )
                    if uncertain:
                        # A probe whose own stream audit failed, or a receipt
                        # that can no longer be verified, still needs review.
                        _tags(store, conn, probe, add=[_UNCERTAIN])
                    elif receipt_ok:
                        # An inconclusive probe (env-broken resume, window
                        # pause, or a job that never minted) rejoins the
                        # cohort on its still-valid receipt instead of
                        # parking clean work for review.
                        _tags(
                            store,
                            conn,
                            probe,
                            add=[cohort_tag],
                            remove=["waiting-for:infra"],
                        )
            state.update(
                breaker_state="open",
                cooldown_s=cooldown,
                next_probe_at=(now + timedelta(seconds=cooldown)).isoformat(),
                probe_parent=None,
            )
            _save_breaker(conn, alert_id, state)
            return

        due = _time(state.get("next_probe_at"))
        if due is None or due > now:
            return
        for parent_id, raw_halt, tag in _park_rows(conn, probe=True):
            if tag != cohort_tag:
                continue
            if not _probe_available(conn, int(parent_id), cohort_tag):
                continue
            halt = dict(raw_halt or {})
            if not _release(store, conn, int(parent_id), halt, tag):
                continue
            latest: tuple[Any, ...] | None
            if jobapi.on_run():
                children = jobapi.runs(
                    conn, jobapi.Where(parent=parent_id), order="newest", limit=1
                )
                latest = (children[0].id,) if children else None
            else:
                latest = jobrow_results.latest_child_job_id(conn, parent_id=parent_id)
            state.update(
                breaker_state="half-open",
                probe_parent=int(parent_id),
                probe_after_job=int(latest[0]) if latest else 0,
                probe_started_at=now.isoformat(),
            )
            _save_breaker(conn, alert_id, state)
            return


def _prior_attempt_audit(
    conn: Connection, parent_id: int, halt: dict[str, Any]
) -> tuple[bool, str]:
    """Diagnose the attempts an ``uncertain-halt-outcome`` park covers.

    The park exists because nobody proved the interrupted attempt did no
    writes — re-arming blind risks a duplicate the post-execution stream
    audit can only record, never prevent. Every ``plan_tick`` job at or
    after the receipt's ``job_ref`` must verify before release: its own
    halt receipt's ``retry_safe`` verdict stands (it audited the raw
    stream at halt time), a ``recovery_retry_blocked`` flag is an
    already-failed audit, and otherwise the stored ``meta.transcript``
    re-runs :func:`assess_halt_retry` — the same contract, fail-closed
    on a missing or capped stream. ``(True, note)`` releases;
    ``(False, note)`` holds the park and carries the diagnosis.
    """
    job_ref = halt.get("job_ref")
    if not isinstance(job_ref, int):
        return False, "halt receipt names no prior attempt to audit"
    if jobapi.on_run():
        content = Content(conn, actor=jobapi.WORKER_ACTOR)
        before = None
        audited: set[int] = set()
        for _ in range(10):
            page = content.history(parent_id, limit=100, before=before)
            for change in page:
                if change.event != "job.attempt" or not isinstance(
                    change.payload, dict
                ):
                    continue
                attempt = change.payload
                run = attempt.get("run")
                if not isinstance(run, int) or run < job_ref:
                    continue
                if attempt.get("retry_safe") is not True or attempt.get(
                    "recovery_retry_blocked"
                ):
                    return (
                        False,
                        f"job {run} audit: {attempt.get('audit_reason', 'unverified attempt')}",
                    )
                audited.add(run)
            if job_ref in audited:
                return True, f"{len(audited)} prior attempt(s) audit read-only"
            if len(page) < 100:
                return False, f"receipt's job {job_ref} is gone — nothing to audit"
            before = page[-1].cursor
        return False, "prior attempt audit exceeds ten history pages; review the park"
    rows = jobrow_results.prior_attempt_audit(
        conn, parent_id=parent_id, first_job_id=job_ref
    )
    if not rows:
        return False, f"receipt's job {job_ref} is gone — nothing to audit"
    for job_id, meta in rows:
        meta = meta if isinstance(meta, dict) else {}
        receipt = meta.get("halt")
        if isinstance(receipt, dict) and receipt.get("retry_safe") is True:
            continue
        if meta.get("recovery_retry_blocked"):
            return (
                False,
                f"job {job_id}'s own attempt audit already failed: "
                f"{meta['recovery_retry_blocked']}",
            )
        transcript = meta.get("transcript")
        if isinstance(transcript, str) and transcript.strip():
            safe, reason = assess_halt_retry(transcript)
            if safe:
                continue
            return False, f"job {job_id} audit: {reason}"
        return False, f"job {job_id} carries no receipt or stored stream to audit"
    return True, f"{len(rows)} prior attempt(s) audit read-only"


def release_uncertain_park(
    store: Store, conn: Connection, parent_id: int
) -> tuple[bool, str] | None:
    """Lift the ``ask-user:uncertain-halt-outcome`` park on one todo —
    the ``asks_triage`` re-arm (gr652333), gated on the prior attempt's
    audit. The open tag itself is the dispatch exclusion, so removing
    it re-arms the row; the release stamps ``retry_released`` the same
    way :func:`_release` does, and :func:`_prior_attempt_audit` is the
    pre-release check the post-execution ``assess_halt_retry`` on the
    resume path cannot be (it runs after any duplicate write landed).
    When the todo's own receipt or stored stream verifies the attempts
    read-only, the release carries that proof in the diagnosis.

    Returns ``None`` when the row is not a live parked todo (the caller
    leaves it unstamped); ``(True, note)`` when the park lifted —
    ``note`` is the audit line for the caller's comment;
    ``(False, note)`` when the audit refuses — the tag stays and
    ``note`` is the failure the caller routes onward.
    """
    if jobapi.on_run():
        _lock_parent(conn, parent_id)
        content = Content(conn, actor=jobapi.WORKER_ACTOR)
        rows = content.get(parent_id)
        if (
            not rows
            or rows[0].type != "todo"
            or rows[0].retired_at is not None
            or _UNCERTAIN not in rows[0].tags
        ):
            return None
        receipt = rows[0].state.get("factory.halt")
        halt = dict(receipt) if isinstance(receipt, dict) else {}
        safe, note = _prior_attempt_audit(conn, parent_id, halt)
        if not safe:
            return False, note
        content.tag(parent_id, remove=[_UNCERTAIN])
        if isinstance(receipt, dict):
            halt["retry_released"] = True
            halt.pop("retry_at", None)
            _save_halt(conn, parent_id, halt)
        return True, note
    row = conn.execute(
        "SELECT meta->'halt' FROM refs WHERE ref_id = %s AND kind = 'todo' "
        "AND retired_at IS NULL FOR UPDATE",
        (parent_id,),
    ).fetchone()
    if row is None:
        return None
    parked = conn.execute(
        "SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = %s AND t.namespace = 'OPEN' AND t.value = %s",
        (parent_id, _UNCERTAIN),
    ).fetchone()
    if parked is None:
        return None
    halt = row[0] if isinstance(row[0], dict) else {}
    safe, note = _prior_attempt_audit(conn, parent_id, halt)
    if not safe:
        return False, note
    store.remove_tag(parent_id, Tag.open(_UNCERTAIN), conn=conn)
    if isinstance(row[0], dict):
        halt = dict(row[0])
        halt["retry_released"] = True
        halt.pop("retry_at", None)
        _save_halt(conn, parent_id, halt)
    return True, note


def infra_dispatch_allowed(conn: Connection, parent_id: int) -> bool:
    """Recheck global admission inside the locked parent's mint transaction."""
    if not _lock(conn):
        return False
    active = _open_breaker(conn)
    if active is None:
        return True
    _, state = active
    if (
        state.get("breaker_state") != "half-open"
        or state.get("probe_parent") != parent_id
    ):
        return False
    after = state.get("probe_after_job")
    if not isinstance(after, int):
        return False
    if jobapi.on_run():
        runs = jobapi.runs(
            conn,
            jobapi.Where(
                parent=parent_id,
                job_type="plan_tick",
                since=_time(state.get("probe_started_at")),
            ),
            limit=1,
        )
        if any(run.id > after for run in runs):
            return False
        return (
            _run_probe(
                conn, parent_id, after, since=_time(state.get("probe_started_at"))
            )
            is None
        )
    # Even if the first probe finishes between maintenance and claim,
    # never mint a second tick before that probe's result closes/reopens
    # the breaker. Admission and mint hold the same advisory lock.
    return (
        jobrow_results.tick_after_halt(conn, parent_id=parent_id, after_job_id=after)
        is None
    )
