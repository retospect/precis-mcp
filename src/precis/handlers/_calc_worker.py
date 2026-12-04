"""One-shot calculator process with a disposable SymPy and Pint heap."""

from __future__ import annotations

import json
import os
import sys

_MAX_RESULT = 32_768
_MIB = 1024 * 1024
_MEMORY_BUDGET = 512 * _MIB


def _darwin_memory_limit(inherited_limit: int, hard_limit: int) -> int:
    import resource

    # XNU rejects a soft limit below the current VM map size. Probe it
    # before loading either engine so the budget covers their allocations
    # without charging them for the interpreter's existing VM reservations.
    low = 0
    high = inherited_limit
    while high - low > _MIB:
        candidate = (low + high) // 2
        try:
            resource.setrlimit(resource.RLIMIT_AS, (candidate, hard_limit))
        except ValueError:
            low = candidate
        else:
            high = candidate
    return min(high + _MEMORY_BUDGET, inherited_limit)


def _limit_memory() -> None:
    import resource

    soft_limit, hard_limit = resource.getrlimit(resource.RLIMIT_AS)
    inherited_limit = min(
        (
            limit
            for limit in (soft_limit, hard_limit)
            if limit != resource.RLIM_INFINITY
        ),
        default=sys.maxsize,
    )
    if sys.platform == "darwin":
        memory_limit = _darwin_memory_limit(inherited_limit, hard_limit)
    else:
        memory_limit = min(_MEMORY_BUDGET, inherited_limit)
    resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))


def main() -> None:
    if sys.platform == "win32":
        raise SystemExit("calc requires POSIX process resource limits")

    _limit_memory()

    # Reserve the pipe for the bounded reply. Library diagnostics, including
    # native writes to stdout, follow stderr to the parent's null sink.
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as reply:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())

        from precis.errors import BadInput
        from precis.handlers._calc_engine import _calculate, _complexity_error

        try:
            body = _calculate(json.load(sys.stdin)).body
            if len(body) > _MAX_RESULT:
                raise _complexity_error()
        except (MemoryError, RecursionError):
            error = _complexity_error()
            payload = {"cause": error.cause, "next": error.next}
        except BadInput as error:
            if len(error.cause) > _MAX_RESULT or len(str(error.next)) > _MAX_RESULT:
                error = _complexity_error()
            payload = {"cause": error.cause, "next": error.next}
        else:
            payload = {"body": body}
        json.dump(payload, reply)


if __name__ == "__main__":
    main()
