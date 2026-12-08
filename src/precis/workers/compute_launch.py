"""Poll-scoped veto on new compute, independent of capacity admission.

A dead-holder takeover must still harvest and settle while reserved or paused.
Launch branches check this scope before preflights, leases, events, signals
or launch artifacts: restoring a handle cannot undo their side effects. The control
signal bypasses plugins' broad Exception handlers: a veto is a pending poll,
never a failed launch. Only the executor consumes it and renews the lease.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_blocked: ContextVar[bool] = ContextVar("compute_launch_blocked", default=False)
_deadline: ContextVar[float | None] = ContextVar(
    "compute_launch_deadline", default=None
)


class Blocked(BaseException):
    """Return to the executor without failing or starting compute."""


def check() -> None:
    """Refuse new compute inside a watch-only poll; otherwise do nothing."""
    if _blocked.get():
        raise Blocked


def blocked() -> bool:
    """Whether the current poll may only observe existing compute."""
    return _blocked.get()


def deadline() -> float | None:
    """Keep the existing wall deadline when a launch parks under a veto."""
    return _deadline.get()


@contextmanager
def watch_only(blocked: bool, deadline: float | None = None) -> Iterator[None]:
    """Apply the executor's decision through nested launch helpers."""
    token = _blocked.set(blocked)
    deadline_token = _deadline.set(deadline)
    try:
        yield
    finally:
        _blocked.reset(token)
        _deadline.reset(deadline_token)
