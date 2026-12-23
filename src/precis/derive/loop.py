"""Bounded claims, transaction-free computation and guarded acknowledgements."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event, Thread
from typing import Any

from mcp_dispatch_pg import Content, Pool, Record, read
from mcp_dispatch_pg.derived import derive
from mcp_dispatch_pg.work import Work, work_claim, work_done, work_fail, work_renew

from precis.config import load_config
from precis.derive import compute
from precis.derive.compute import Context, ModelClient, Source
from precis.derive.policy import for_type
from precis.derive.summary_generate import SummaryInterrupted
from precis.embedder import (
    Embedder,
    EmbedderNotConfigured,
    EmbedderUnavailable,
    make_embedder_from_config,
)
from precis.errors import Upstream
from precis.utils.abbreviations import find as find_abbreviations
from precis.utils.llm.router import DispatchClient, DispatchError
from precis.utils.numerics import extract_numerics_wide

log = logging.getLogger(__name__)
ARTIFACTS = ("vector", "keyword", "summary", "summary_vector")
LEASE = timedelta(minutes=5)
Counts = dict[str, dict[str, int]]


def _validate(artifacts: Sequence[str], batch: int, lease: timedelta) -> None:
    if not artifacts or set(artifacts) - set(ARTIFACTS):
        raise ValueError("Choose vector, keyword, summary or summary_vector")
    if batch < 1 or lease.total_seconds() <= 0:
        raise ValueError("Pass a positive batch size and lease")


def _context(content: Content, row: Record) -> Context:
    """Read document context without legacy stores, attention or model calls."""
    root = content.get(row.root or row.id, follow=False)[0]
    data = root.data if isinstance(root.data, dict) else {}
    own = row.data if isinstance(row.data, dict) else {}
    cached = data.get("abbrevs")
    abbrevs = {}
    if isinstance(cached, dict):
        for short, value in cached.items():
            if isinstance(value, str):
                abbrevs[short] = value
            elif isinstance(value, dict) and "long" in value:
                abbrevs[short] = str(value["long"])
    else:
        body = read.body(content._connection, roots=[root.id])
        abbrevs = find_abbreviations(
            "\n\n".join(
                piece.record.text or ""
                for piece in body
                if for_type(piece.record.type).keyword
            )
            or root.text
            or ""
        )
    sections = own.get("section_path")
    keywords = content.get(row.id, view="keywords", follow=False)[0].keywords
    return Context(
        doc_card=f"Title: {root.title or ''}".strip(),
        abbrevs=abbrevs,
        section_path=[str(s) for s in sections] if isinstance(sections, list) else [],
        keywords=keywords,
        numerics=extract_numerics_wide(row.text or ""),
    )


def _no_index(row: Record) -> bool:
    data = row.data if isinstance(row.data, dict) else {}
    flags = [data.get("no_index")]
    flags.extend(
        value
        for key, value in row.state.items()
        if key == "search.no_index" or key.startswith("search.legacy_no_index.")
    )
    return any(value is True or str(value).lower() == "true" for value in flags)


@contextmanager
def _heartbeat(pool: Pool, claims: list[Work], lease: timedelta) -> Iterator[None]:
    """Renew the entire bounded batch, including while a single call is slow."""
    stopped = Event()

    def renew() -> None:
        while not stopped.wait(max(0.01, lease.total_seconds() / 3)):
            try:
                with pool.own() as connection:
                    for claim in claims:
                        work_renew(
                            connection, claim.record, claim.artifact, pool.holder, lease
                        )
            except Exception:
                # Final ownership verification still refuses any stolen claim.
                log.warning("derive: lease renewal failed", exc_info=True)

    thread = Thread(target=renew, name="derive-renew", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join(timeout=5)


def _retry_at(error: Exception) -> datetime | None:
    if isinstance(error, SummaryInterrupted):
        return datetime.now(UTC)
    if isinstance(error, EmbedderUnavailable | EmbedderNotConfigured):
        return datetime.now(UTC) + timedelta(seconds=60)
    if isinstance(error, DispatchError) and (
        error.paused or error.reason_class == "budget"
    ):
        return error.retry_at or datetime.now(UTC) + timedelta(minutes=15)
    return None


def configured_embedder() -> Embedder:
    # The backend owns truncation, normalization, transport retries and capacity.
    return make_embedder_from_config(load_config(), dim=1024)


def drain_once(
    pool: Pool,
    *,
    artifacts: Sequence[str] = ARTIFACTS,
    batch: int = 32,
    lease: timedelta = LEASE,
    stop: Event | None = None,
    expired: Callable[[], bool] | None = None,
    embed: Embedder | None = None,
    model: ModelClient | None = None,
) -> Counts:
    """Drain one bounded round per artifact; injected clients never use a network."""
    _validate(artifacts, batch, lease)
    stop = stop if stop is not None else Event()

    def stopping() -> bool:
        if expired and expired():
            stop.set()
        return stop.is_set()

    counts: Counts = {}
    vectors: dict[tuple[int, bytes, str], list[float]] = {}
    for artifact in dict.fromkeys(artifacts):
        outcomes = dict.fromkeys(
            ("claimed", "ok", "skipped", "stale", "retry", "parked", "lost"), 0
        )
        counts[artifact] = outcomes
        if stopping():
            continue
        with pool.own() as connection:
            claims = work_claim(connection, artifact, pool.holder, batch, lease)
        outcomes["claimed"] = len(claims)
        with _heartbeat(pool, claims, lease):
            for claim in claims:
                if stopping():
                    break
                try:
                    with pool.own() as connection:
                        content = Content(connection, actor="derive")
                        rows = content.get(claim.record, follow=False)
                        row = rows[0] if rows else None
                        policy = for_type(row.type) if row else None
                        eligible = (
                            row is not None
                            and policy is not None
                            and row.retired_at is None
                            and not _no_index(row)
                            and policy.eligible(artifact, row.text or "")
                        )
                        summary_text = None
                        if (
                            eligible
                            and row is not None
                            and artifact == "summary_vector"
                        ):
                            from precis.docstore.core import current_summary

                            summary_text = current_summary(content, row)
                            eligible = bool(summary_text)
                        context = (
                            _context(content, row)
                            if eligible
                            and row is not None
                            and artifact not in ("vector", "summary_vector")
                            else Context()
                        )
                    values: dict[str, Any] = {}
                    cache_key: tuple[int, bytes, str] | None = None
                    if eligible:
                        assert row is not None and policy is not None
                        source = Source(
                            row.title or "", row.text or "", row.type, row.hash
                        )
                        if artifact == "summary_vector":
                            assert summary_text
                            if embed is None:
                                embed = configured_embedder()
                            result_vector = compute.vector(
                                Source("", summary_text, row.type, row.hash),
                                policy,
                                embed,
                            )
                            values.update(
                                vector=result_vector,
                                embedder=embed.model,
                                part="summary",
                            )
                        elif artifact in ("vector", "keyword"):
                            if embed is None:
                                embed = configured_embedder()
                            backend = embed
                            cache_key = (row.id, row.hash, backend.model)
                            body = vectors.get(cache_key)
                            if body is None:
                                try:
                                    body = compute.vector(
                                        source, replace(policy, vector=True), backend
                                    )
                                except Upstream as error:
                                    raise EmbedderUnavailable(str(error)) from error
                                assert body is not None
                                values.update(
                                    vector=body, embedder=backend.model, part="body"
                                )
                            if artifact == "keyword":
                                try:
                                    result = compute.keyword(
                                        source, body, policy, backend, context=context
                                    )
                                except Upstream as error:
                                    raise EmbedderUnavailable(str(error)) from error
                                assert result is not None
                                values.update(
                                    terms=result.terms, numbers=result.numbers
                                )
                        else:
                            from precis.derive.summary_generate import (
                                SUMMARIZE_DISPATCH_MAX_TOKENS,
                            )

                            client = (
                                model
                                if model is not None
                                else DispatchClient(
                                    tier=policy.model_tier,
                                    source="llm_summarize",
                                    log_call=True,
                                    log_blobs=False,
                                    max_tokens=SUMMARIZE_DISPATCH_MAX_TOKENS,
                                )
                            )
                            result_summary = compute.summary(
                                source, context, policy, client, stopped=stopping
                            )
                            values.update(
                                summary=result_summary,
                                kind="short" if policy.summary_bytes else "llm-v1",
                            )
                    with pool.own() as connection:
                        # Follow Content's record-before-work lock order so edits
                        # cannot invalidate ownership between derive and done.
                        current = read._content_lock(
                            connection, ids=[claim.record], viewer=None, groups=None
                        )
                        if not work_renew(
                            connection, claim.record, artifact, pool.holder, lease
                        ):
                            outcome = (
                                "stale"
                                if row is not None
                                and current
                                and current[0].hash != row.hash
                                else "lost"
                            )
                        else:
                            stored = not values or derive(
                                connection,
                                record=claim.record,
                                of_hash=row.hash if row is not None else b"",
                                actor="derive",
                                **values,
                            )
                            work_done(connection, claim.record, artifact, pool.holder)
                            outcome = (
                                "skipped"
                                if not eligible
                                else "ok"
                                if stored
                                else "stale"
                            )
                    if outcome == "ok" and cache_key is not None and "vector" in values:
                        vectors[cache_key] = values["vector"]
                    outcomes[outcome] += 1
                except Exception as error:
                    if isinstance(error, SummaryInterrupted):
                        stop.set()
                        log.info(
                            "derive: stopped before repairing record %s", claim.record
                        )
                    else:
                        log.warning(
                            "derive: %s failed for record %s",
                            artifact,
                            claim.record,
                            exc_info=True,
                        )
                    retry = _retry_at(error)
                    with pool.own() as connection:
                        failed = work_fail(
                            connection,
                            claim.record,
                            artifact,
                            pool.holder,
                            str(error),
                            retry,
                        )
                    outcomes[
                        "lost" if not failed else "retry" if retry else "parked"
                    ] += 1
    return counts


def drain(
    pool: Pool, *, artifacts: Sequence[str], batch: int, lease: timedelta, stop: Event
) -> Iterator[Counts]:
    """Yield one report per round until stopped, pausing between idle rounds."""
    _validate(artifacts, batch, lease)
    while not stop.is_set():
        counts = drain_once(
            pool, artifacts=artifacts, batch=batch, lease=lease, stop=stop
        )
        yield counts
        if not any(row["claimed"] for row in counts.values()):
            stop.wait(1)
