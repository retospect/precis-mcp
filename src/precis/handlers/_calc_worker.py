"""One-shot calculator process with a disposable SymPy and Pint heap."""

from __future__ import annotations

import json
import os
import sys

_MAX_RESULT = 32_768


def main() -> None:
    if sys.platform == "win32":
        raise SystemExit("calc requires POSIX process resource limits")

    import resource

    memory_limit = 512 * 1024 * 1024
    for limit in resource.getrlimit(resource.RLIMIT_AS):
        if limit != resource.RLIM_INFINITY:
            memory_limit = min(memory_limit, limit)
    resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))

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
