"""The fake coding program: stands in for any vendor binary in the adapter kit.

:func:`precis.lane_adapters.testing.install_fake` puts a shim on PATH under
an adapter's declared ``program`` name that runs this file. It does what the
kit tells it through the environment, and nothing else:

- ``FAKE_AGENT_RECORD``: a path; the argv (without the program), stdin, the
  working directory and the sorted environment names are written there as
  JSON, so a test can see what the adapter launched.
- ``FAKE_AGENT_REPLAY``: a path; its bytes are written to stdout (a recorded
  vendor log, a probe's answer).
- ``FAKE_AGENT_SLEEP``: seconds to sleep before exiting (a hung program).
- ``FAKE_AGENT_EXIT``: the exit code (default 0).

No vendor binary, login or network is needed.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def main(argv: list[str]) -> int:
    """Record, replay, sleep and exit as the environment says."""
    stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    record = os.environ.get("FAKE_AGENT_RECORD")
    if record:
        Path(record).write_text(
            json.dumps(
                {
                    "argv": argv,
                    "stdin": stdin,
                    "cwd": os.getcwd(),
                    "env": sorted(os.environ),
                }
            ),
            encoding="utf-8",
        )
    replay = os.environ.get("FAKE_AGENT_REPLAY")
    if replay:
        sys.stdout.buffer.write(Path(replay).read_bytes())
        sys.stdout.flush()
    time.sleep(float(os.environ.get("FAKE_AGENT_SLEEP", "0")))
    return int(os.environ.get("FAKE_AGENT_EXIT", "0"))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
