"""A claimed launch starts under its memory cap or does not start.

Real processes through admission.spawn against the claim's own committed
reservation. The children are the wrapper shell, ``true`` and one Python
interpreter that prints its own limits. No workload deliberately consumes memory.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from precis.utils import container_limits
from precis.workers import admission, claim_holds, state_runs
from precis.workers.executors import ssh_node
from tests import test_claim_launch_hold_protection as protection
from tests import test_claim_spawn as processes
from tests.test_claim_spawn import CHILD
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import CODE, HOST, _check

resource = pytest.importorskip("resource")

job_store_connection = processes.job_store_connection
node = processes.node
launch = processes.launch

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="the enforced data limit is Linux-only"
)

assert CHILD.mem_mb > 0, "every case here needs a positive memory footprint"
CAP = CHILD.mem_mb * 1024 * 1024
READ_LIMITS = """
import resource
print(*resource.getrlimit(resource.RLIMIT_DATA))
"""


class _Real:
    """The real Popen. Records the hook of every creation attempt."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(kwargs.get("preexec_fn"))
        return subprocess.Popen(argv, **kwargs)


def _reaped():
    for thread in threading.enumerate():
        if thread.name.startswith("admission-wait-"):
            thread.join(30)
            assert not thread.is_alive(), "a wrapper outlived its test"


@pytest.fixture(autouse=True)
def _no_operator_knob(monkeypatch):
    monkeypatch.delenv("PRECIS_JOB_MEM_LIMIT", raising=False)


@pytest.fixture
def real(launch, store, tmp_path):
    """The fixture's claimed chunk, launched for real with its own grant."""
    files = SimpleNamespace(
        pid=tmp_path / "real.pid",
        log=tmp_path / "real.log",
        exit=tmp_path / "real.exit",
    )
    popen = _Real()

    def spawn(argv=("true",), **extra):
        return admission.spawn(
            store,
            HOST,
            CHILD,
            f"{HOST}:node",
            list(argv),
            cwd=tmp_path,
            env={},
            log_path=files.log,
            exit_file=files.exit,
            pid_file=files.pid,
            popen=popen,
            job_id=launch.run.id,
            dispatch_meta=launch.meta,
            **extra,
        )

    yield SimpleNamespace(spawn=spawn, popen=popen, files=files)
    _reaped()  # also after a failed assertion


def _no_child_ran(real):
    made = [path.name for path in vars(real.files).values() if path.exists()]
    assert made == [], f"the wrapper ran and left {made}"


def _recorded_charged_then_settled(launch, *, consumed):
    """The refused start is on the run, the debit stays, settlement returns it."""
    c, n = launch.c, launch.run.id
    attempt = protection.INTENT["submit_attempt"]
    run = _get(c, n)
    data = run.data or {}
    assert data.get("spawn_attempt") == (attempt if consumed else None)
    assert data.get("spawn_failed") == (attempt if consumed else None)
    assert data.get("submit_attempt") == attempt
    assert not run.child_outstanding and not run.handle_open
    grant = claim_holds.captured(launch.meta)
    assert grant is not None and claim_holds.current(c, n, grant)
    c.commit()
    assert launch.ledger() == launch.before, "the launcher moved the debit"
    owner = launch.run.claim
    _check(c, owner.holder, (launch.peer.id, CODE), (n, CHILD))
    # What the pass does after a proven non-launch. Drop the intent, fail the run.
    ssh_node._set_meta(
        c, n, submit_started_at=None, submit_attempt=None, submit_host=None
    )
    assert state_runs.finish(c, n, owner, "failed")
    c.commit()
    _check(c, owner.holder, (launch.peer.id, CODE))


def _exit_code(path, timeout=30.0):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        text = path.read_text(encoding="utf-8").strip() if path.exists() else ""
        if text:
            return int(text)
        time.sleep(0.05)
    raise AssertionError("the child never reported an exit")


@pytest.mark.parametrize(
    "absent", ["operator_disable", "no_limiter", "darwin", "unsupported"]
)
def test_absent_limiter_is_refused_before_dispatch(launch, real, monkeypatch, absent):
    """A missing memory limiter prevents launch and leaves the refund to settlement."""
    if absent == "operator_disable":
        monkeypatch.setenv("PRECIS_JOB_MEM_LIMIT", "off")  # real resolution, no cap
    elif absent == "darwin":
        monkeypatch.setattr(sys, "platform", "darwin")
    elif absent == "unsupported":
        monkeypatch.delattr(resource, "RLIMIT_DATA")
    else:
        monkeypatch.setattr(container_limits, "mem_limit_preexec", lambda *a, **k: None)
    with pytest.raises(admission.Refused):
        real.spawn()
    assert real.popen.calls == [], "an uncapped child was dispatched"
    _no_child_ran(real)
    _recorded_charged_then_settled(launch, consumed=False)


@pytest.mark.parametrize("refusal", ["kernel", "stub", "no_effect"])
def test_limiter_reporting_false_never_runs_the_child(
    launch, real, monkeypatch, refusal
):
    """A limiter that fails or has no effect aborts after one Popen and records the spawn as failed."""
    if refusal == "kernel":

        def refuse(_what, _limits):
            raise OSError("kernel refused the cap")

        # The forked child inherits this, so the real limiter returns False there.
        monkeypatch.setattr(resource, "setrlimit", refuse)
    elif refusal == "no_effect":
        monkeypatch.setattr(resource, "setrlimit", lambda *_: None)
    else:
        monkeypatch.setattr(
            container_limits, "mem_limit_preexec", lambda *a, **k: lambda: False
        )
    with pytest.raises((admission.Refused, subprocess.SubprocessError)):
        real.spawn()
    assert len(real.popen.calls) == 1
    _no_child_ran(real)
    _recorded_charged_then_settled(launch, consumed=True)


@pytest.mark.parametrize("supplied", ["no_op", "looser_cap"])
def test_launcher_hook_cannot_replace_the_claims_cap(launch, real, supplied):
    """A caller-supplied preexec hook, even a looser limiter, is refused before any Popen call."""
    if supplied == "no_op":

        def own():
            return None
    else:  # a launcher sizing its own cap above the claim's memory
        limiter = container_limits.mem_limit_preexec(mem_mb=4 * CHILD.mem_mb)
        assert limiter is not None
        own = limiter
    with pytest.raises(admission.Refused):
        real.spawn(preexec_fn=own)
    assert real.popen.calls == [], "the launcher's hook reached a child"
    _no_child_ran(real)
    _recorded_charged_then_settled(launch, consumed=False)


@pytest.mark.parametrize("ceiling_mb", [None, 256])
def test_claimed_child_reads_its_cap_and_its_exit_refunds_nothing(
    launch, real, monkeypatch, ceiling_mb
):
    """The child inherits both data limits at the tightest cap until settlement refunds."""
    if ceiling_mb:
        monkeypatch.setenv("PRECIS_JOB_MEM_LIMIT", f"{ceiling_mb}m")
    inherited = resource.getrlimit(resource.RLIMIT_DATA)
    cap = min(CAP, (ceiling_mb or CHILD.mem_mb) * 1024 * 1024)
    want = min(cap, *(n if n != resource.RLIM_INFINITY else cap for n in inherited))
    pgid = real.spawn([sys.executable, "-I", "-c", READ_LIMITS])
    assert _exit_code(real.files.exit) == 0, real.files.log.read_text(encoding="utf-8")
    _reaped()
    assert len(real.popen.calls) == 1 and callable(real.popen.calls[0])
    assert (
        int(real.files.pid.read_text(encoding="utf-8")) == pgid
    )  # the wrapper's own launch proof
    soft, hard = map(int, real.files.log.read_text(encoding="utf-8").split())
    assert soft == want, f"child soft RLIMIT_DATA is {soft}, the claim allows {want}"
    assert hard == want
    assert resource.getrlimit(resource.RLIMIT_DATA) == inherited
    c, n = launch.c, launch.run.id
    data = _get(c, n).data or {}
    assert data.get("spawn_attempt") == protection.INTENT["submit_attempt"]
    assert data.get("spawn_failed") is None, "a started child was recorded as failed"
    grant = claim_holds.captured(launch.meta)
    assert grant is not None and claim_holds.current(c, n, grant)
    c.commit()
    assert launch.ledger() == launch.before, "the child's exit moved the debit"
    protection._settle(c, n)  # settlement alone returns it
    _check(c, launch.run.claim.holder, (launch.peer.id, CODE))
