"""Typed queue records, identity, filter vocabulary and aggregate rows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from mcp_dispatch_pg import Holder


@dataclass(frozen=True, slots=True)
class Claim:
    """Proof captured by one worker dispatch on a successful take."""

    run: int
    holder: Holder
    generation: int


@dataclass(frozen=True)
class Run:
    """One queue attempt, including retained identity and detached artifacts."""

    id: int
    record: int | None
    attempt: int
    retry_of: int | None
    parent: int | None
    job_type: str
    executor: str
    target_host: str | None
    params: Any
    requires: Any
    origin: str
    share_key: str | None
    prio: int
    score: float | None
    idem_key: str | None
    state: str
    queued_at: datetime
    due_at: datetime
    wake: Any
    claimed_by: Holder | None
    claimed_at: datetime | None
    lease_until: datetime | None
    code: str | None
    reclaims: int
    reserved: Any
    handle: Any
    handle_open: bool
    deadline: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    error: str | None
    footprint: Any
    summary: str | None
    data: Any
    created_at: datetime
    created_by: str
    served_host: str | None = None
    served_until: datetime | None = None
    apply: str | None = None
    apply_why: str | None = None
    applied_at: datetime | None = None
    claim_generation: int = 0

    @property
    def missing_launch_data(self) -> bool:
        """A charged node launch has lost the object holding its launch proof.

        A renewable reservation implies a structured footprint at take.
        Losing that object also loses proof of whether a child was started.
        Keep this test aligned with the pre-limit filter in reclaimable.
        """
        return (
            self.executor == "ssh_node"
            and isinstance(self.reserved, Mapping)
            and "hold_ids" in self.reserved
            and not (
                isinstance(self.data, Mapping)
                and isinstance(self.data.get("footprint_req"), Mapping)
            )
        )

    @property
    def launch_outstanding(self) -> bool:
        """A child may be running after submission, even before its handle arrives."""
        data = self.data if isinstance(self.data, dict) else {}
        return (
            self.missing_launch_data
            or self.handle_open
            or any(
                data.get(key) is not None
                for key in ("submit_attempt", "submit_started_at")
            )
        )

    @property
    def child_outstanding(self) -> bool:
        """A claim-backed spawn has not yet been proved absent or released."""
        if self.missing_launch_data:
            return True
        data = self.data if isinstance(self.data, dict) else {}
        attempt = data.get("spawn_attempt")
        return (
            isinstance(attempt, str)
            and bool(attempt)
            and isinstance(self.reserved, dict)
            and "hold_ids" in self.reserved
            and data.get("spawn_failed") != attempt
            and (self.handle_open or data.get("submit_attempt") == attempt)
        )

    @property
    def claim(self) -> Claim:
        """Capture a grant for this exact held snapshot, never a later take."""
        if self.claimed_by is None or self.claim_generation < 1:
            raise ValueError("A claim needs a holder and a positive generation")
        return Claim(self.id, self.claimed_by, self.claim_generation)


LIVE: tuple[str, ...] = (
    "queued",
    "yielded",
    "running",
    "cancel_requested",
    "waiting_children",
    "waiting_time",
    "waiting_ask_user",
    "waiting_manual_kick",
    "parked",
)
TERMINAL: tuple[str, ...] = ("succeeded", "failed", "cancelled", "timed-out")
Order = Literal["newest", "oldest", "queue", "finished"]
By = Literal[
    "executor",
    "job_type",
    "state",
    "origin",
    "target_host",
    "share_key",
    "parent",
    "record",
    "holder_host",
    "holder_process",
    "code",
]
Time = Literal[
    "created_at", "queued_at", "due_at", "claimed_at", "started_at", "finished_at"
]


@dataclass(frozen=True)
class Where:
    """AND-combined run predicates; None omits a field, empty sequences match none."""

    ids: Sequence[int] | None = None
    record: int | Sequence[int] | None = None
    parent: int | Sequence[int] | None = None
    job_type: str | Sequence[str] | None = None
    executor: str | None = None
    target_host: str | None = None
    for_host: str | None = None  # Unpinned runs or runs pinned to this host.
    states: Sequence[str] | None = None
    idem_key: str | None = None
    idem_prefix: str | None = None
    origin: str | None = None
    share_key: str | None = None
    holder_host: str | Sequence[str] | None = None
    holder_process: str | None = None
    lease: Literal["live", "dead"] | None = None
    handle_open: bool | None = None
    reserved_host: str | None = None
    wake_kind: str | None = None
    params: Mapping[str, Any] | None = None
    data: Mapping[str, Any] | None = None
    time: Time = "created_at"
    since: datetime | None = None
    until: datetime | None = None
    after: int | None = None
    #: Runs numbered below this one only (the upper twin of ``after``).
    before: int | None = None
    #: Conditional exclusion for refused programs and idle restart candidates.
    skip_inactive: Sequence[int] = ()


@dataclass(frozen=True, kw_only=True)
class Window(Where):
    """Filter held-out or pinned work before limiting the candidate set."""

    exclude_ids: Sequence[int] = ()
    unpinned_only: bool = False


@dataclass(frozen=True)
class Count:
    """One group, including the ungrouped empty result with key () and n zero."""

    key: tuple[Any, ...]
    n: int
    oldest_queued: datetime | None
    newest_claimed: datetime | None
    newest_finished: datetime | None


@dataclass(frozen=True)
class Event:
    """One core event attributed to a run and optionally its thing."""

    id: int
    run: int
    record: int | None
    event: str
    actor: str
    at: datetime
    payload: Any


@dataclass(frozen=True)
class Footprint:
    """Observation count and percentiles of the retained RSS samples."""

    job_type: str
    size: str
    n: int
    kept: int
    p50: float | None
    p95: float | None
