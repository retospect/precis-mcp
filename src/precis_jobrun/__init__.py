"""PostgreSQL queue operations on a caller-owned connection and transaction.

Only the application registers MODULE with mcp_dispatch_pg.Runner.
The library has no application configuration or executor policy.
The first migration registers job, job_summary and job_result record types.

SQL functions own transitions. data_cas patches one key directly.
Wrappers borrow the connection,
open no transaction, commit nothing and retry nothing. Claim selection and take
belong in one caller-owned transaction; result and finish can likewise be atomic.
The unique live idempotency index arbitrates concurrent puts, rolling back a
losing thing creation before returning the winner. Retry preserves the job's
thing but starts with fresh scratch data and claimant state.
Concurrent put/retry arbitration uses READ COMMITTED snapshots. At stronger
isolation, an invisible conflict raises SQLSTATE 40001 with a retry instruction
instead of looping against the same snapshot; transaction retries belong to
the caller.

Candidates repeat the predicate of the live partial index; the shared
eligibility predicate also serves caller-ranked locking and take.
Duplicate ids in lock are returned once, in first occurrence order. Reclaim
events prefer lease-expired when both expiry and a changed boot apply. Holder
identity is retained on terminal runs, and reservations require explicit release.
Workers advertise their holder before claiming so a restart invalidates old
leases even when no fresh queued run is available to take.
Workers pass the claim captured at take to every grant-checked operation.
Only the application calls set_deadline across claim transitions.
Sweep leaves a thing and its runs until all its runs fit the selected batch.
It locks the thing before checking membership so a new retry cannot race purge.
Events may target a run's thing or its parent. Parent audit history survives
run retention, allowing recovery decisions after the queue attempt is swept.

Counts must be nonnegative and flags nonnull. RSS minimum counts are positive;
they apply to retained samples, while n counts all observations. Malformed size
metadata uses the empty size key. data_put requires existing data to be an
object or SQL NULL, and removes only keys explicitly patched to JSON null.
All timestamps use statement time; no wrapper changes the session search path.

Reads compose only fixed predicates and enumerated columns, binding every
value. An unfiltered listing needs a limit; unfiltered counts are intentional.
Row locks belong to the caller's transaction, including locks acquired by hold
and pick. History filters event names before taking the newest events per run.
Finished ordering puts missing finish times last; grouped counts sort keys with
nulls first. Read limits are nonnegative, with zero returning no rows.

Lane seconds aggregate every matching run without a listing limit. The last
served host and stop time survive holder release on yield and wait. A new take
retains the first start time, so resumed service includes the intervening gap
and attributes the whole span to the latest host.
"""

from importlib.resources import files

from mcp_dispatch_pg import Holder, Module

from . import lease, owner_hold, slots
from ._facts import EventWrite, event
from ._facts import attach as attach
from ._facts import data_cas as data_cas
from ._facts import data_put as data_put
from ._facts import footprints as footprints
from ._facts import history as history
from ._facts import lane_seconds as lane_seconds
from ._facts import rss_p95 as rss_p95
from ._lifecycle import adopt_cancel as adopt_cancel
from ._lifecycle import cancel as cancel
from ._lifecycle import deadline, handle_set, renew, set_deadline, yield_run
from ._lifecycle import handle_close as handle_close
from ._lifecycle import holder_beat as holder_beat
from ._lifecycle import holder_current as holder_current
from ._lifecycle import pin as pin
from ._lifecycle import prio as prio
from ._lifecycle import retry as retry
from ._lifecycle import sweep as sweep
from ._lifecycle import unreserve as unreserve
from ._lifecycle import wake as wake
from ._predicates import ReadColumns as ReadColumns
from ._predicates import _nonnegative as nonnegative
from ._projection import ReadProjection as ReadProjection
from ._queue import (
    InitialLease,
    Restart,
    Search,
    Selection,
    Submission,
    candidates,
    lock,
    put,
    reclaimable,
    take,
)
from ._sql import owns, valid_claim
from ._transitions import Closure, Completion, Output, Wait, close, finish, result, wait
from ._types import LIVE as LIVE
from ._types import TERMINAL as TERMINAL
from ._types import By as By
from ._types import Claim as Claim
from ._types import Count as Count
from ._types import Event as Event
from ._types import Footprint as Footprint
from ._types import Order as Order
from ._types import Run as Run
from ._types import Time as Time
from ._types import Where as Where
from ._types import Window as Window

__all__ = [
    "LIVE",
    "MODULE",
    "TERMINAL",
    "By",
    "Claim",
    "Closure",
    "Completion",
    "Count",
    "Event",
    "EventWrite",
    "Footprint",
    "Holder",
    "InitialLease",
    "Order",
    "Output",
    "ReadColumns",
    "ReadProjection",
    "Restart",
    "Run",
    "Search",
    "Selection",
    "Submission",
    "Time",
    "Wait",
    "Where",
    "Window",
    "adopt_cancel",
    "attach",
    "cancel",
    "candidates",
    "close",
    "count",
    "data_cas",
    "data_put",
    "deadline",
    "event",
    "finish",
    "footprints",
    "get",
    "handle_close",
    "handle_set",
    "history",
    "hold",
    "holder_beat",
    "holder_current",
    "lane_seconds",
    "lease",
    "lock",
    "nonnegative",
    "owner_hold",
    "owns",
    "pick",
    "pin",
    "prio",
    "put",
    "reclaimable",
    "renew",
    "result",
    "retry",
    "rss_p95",
    "runs",
    "set_deadline",
    "slots",
    "sweep",
    "take",
    "try_hold",
    "unreserve",
    "valid_claim",
    "wait",
    "wake",
    "yield_run",
]

MODULE = Module("job", files(__package__).joinpath("migrations"))


_QUEUE = ReadProjection("job.run AS r")

get = _QUEUE.get
hold = _QUEUE.hold
try_hold = _QUEUE.try_hold
runs = _QUEUE.runs
pick = _QUEUE.pick
count = _QUEUE.count
