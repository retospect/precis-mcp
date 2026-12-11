"""One bounded docker probe for tests that would reach the daemon (gr8888659).

``scripts/ship``'s gated lanes (``--checked``, the full gate) take a gate
slot, and ``scripts/lib/gate-slot.sh`` asks ``docker info`` for the VM's
size. On a host whose docker CLI points at a daemon that does not answer,
that call hangs, and a test run leaves hung landers behind. The probe runs
``docker info`` once per session under a 10 s bound (``subprocess.run``
kills it on timeout); a test that would reach the daemon skips with the
reason when it fails. With no docker CLI at all (the test container) every
docker call fails at once, nothing can hang, and nothing is skipped.
"""

from __future__ import annotations

import functools
import shutil
import subprocess

#: The probe's bound, seconds.
PROBE_TIMEOUT_S = 10


@functools.cache
def docker_hangs() -> str | None:
    """Why a docker call could hang on this host, or ``None``: the CLI is
    present and ``docker info`` failed or did not answer within
    :data:`PROBE_TIMEOUT_S`."""
    docker = shutil.which("docker")
    if docker is None:
        return None
    try:
        cp = subprocess.run(
            [docker, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=PROBE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"docker info did not answer within {PROBE_TIMEOUT_S} s"
    except OSError as exc:
        return f"docker info could not start ({exc})"
    if cp.returncode != 0:
        return f"docker info exited {cp.returncode}"
    return None


def ship_reaches_docker(flags: tuple[str, ...]) -> bool:
    """Whether ``scripts/ship <flags>`` takes a gate slot (and so asks the
    daemon): ``--checked`` and the full gate do; ``--quick`` and
    ``--remote`` do not."""
    return "--checked" in flags or not ({"--quick", "--remote"} & set(flags))
