"""Publish resource offers for the selected worker and its installed providers."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import PurePosixPath

from precis.embedder_wire import PATH_READY

log = logging.getLogger(__name__)
_HARD = "hard"
_SOFT = "soft"
_MEM_RESOURCE = "mem"
_MEM_CAP = 2
_CONTAINER_AGENT_RESOURCE = "container_agent"
_UPLOAD_STAGING_RESOURCE = "upload_staging"
_ANKI_SYNC_RESOURCE = "anki_sync"
_GATE_IMAGE_LOCK_RESOURCE = "gate_image_lock"
_SOFT_CAPS = {_MEM_RESOURCE: _MEM_CAP}
RETRACTABLE_SOFT_SIGNALS = frozenset(
    {
        _CONTAINER_AGENT_RESOURCE,
        _UPLOAD_STAGING_RESOURCE,
        _ANKI_SYNC_RESOURCE,
        _GATE_IMAGE_LOCK_RESOURCE,
    }
)
LOGIN_GATED_TOKENS: dict[str, str] = {
    "claude_bin": "a credential the claude CLI accepts (env token or login)",
    "codex_bin": "a `codex login` session",
}
PRECIS_MCP_RESOURCE = "precis_mcp"
MCP_LANE_RESOURCE = "mcp_lane"
_PROGRAM_TOOLS = frozenset({"git", "uv_bin", "claude_bin", "codex_bin"})


def resources_for(jobs: frozenset[str] | None) -> frozenset[str]:
    """Resources shared by a selection of job types, or by all installed jobs."""
    from precis.workers.job_types import get_job_type, known_job_types
    from precis.workers.registry import ServiceKind, all_services

    names = frozenset(known_job_types()) if jobs is None else jobs
    tokens: set[str] = set()
    for service in all_services():
        if service.kind is ServiceKind.JOB and service.name in names:
            tokens.update(service.requires)
            tokens.update(service.placement)
    for name in names:
        spec = get_job_type(name)
        if spec is None:
            continue
        # A provider may require a program without declaring a reservation
        # or a separate service row. Probe only known host programs here.
        tokens.update(spec.requires & _PROGRAM_TOOLS)
        if spec.conditional_requires is not None:
            # Possible advertised tools, never a request to run a job: the
            # provider still declares what each individual run needs.
            tokens.update(_PROGRAM_TOOLS)
    return frozenset(tokens)


def capability_vocabulary() -> frozenset[str]:
    """Include installed providers as well as the packaged job services."""
    return resources_for(None) | _PROGRAM_TOOLS | {"embedder"}


def _selected_resources() -> frozenset[str] | None:
    from precis.workers.executors import included_job_types, suspended_job_types
    from precis.workers.services import selected

    assignment = selected()
    if assignment is None:
        return None
    jobs = frozenset(included_job_types() or ()) - suspended_job_types()
    resources = resources_for(jobs)
    if assignment.embedder:
        resources |= {"embedder"}
    return resources


def _env_slots(name: str) -> int | None:
    """Parse a positive-int slot override from ``os.environ[name]``.

    Returns the int (clamped ``>= 0``) when set and parseable, else ``None``
    (fall through to the real probe / default).
    """
    raw = os.environ.get(name)
    if raw is None:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        log.warning("capability_probe: %s=%r is not an int", name, raw)
        return None


def _probe_gpu() -> int | None:
    """GPU slot count: ``PRECIS_GPU_COUNT`` override, else ``nvidia-smi -L``.

    No ``nvidia-smi`` on PATH → ``0`` (definitively no CUDA GPU — every Mac
    node). The binary present but erroring/timing out → ``None`` (unknown,
    keep whatever row exists). One row per physical GPU is the slot count,
    so GPU work auto-serialises at capacity.
    """
    override = _env_slots("PRECIS_GPU_COUNT")
    if override is not None:
        return override
    if shutil.which("nvidia-smi") is None:
        return 0
    try:
        res = subprocess.run(
            ["nvidia-smi", "-L"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        log.warning("capability_probe: nvidia-smi failed", exc_info=True)
        return None
    if res.returncode != 0:
        log.warning("capability_probe: nvidia-smi -L exited %d", res.returncode)
        return None
    return sum(1 for line in res.stdout.splitlines() if line.strip().startswith("GPU "))


_EMBEDDER_DEFAULT_SLOTS = 1
_EMBEDDER_PROBE_TIMEOUT_S = 3.0


def _embedder_ready(url: str) -> bool:
    """``GET <url>/readyz`` → ``True`` on HTTP 200, ``False`` otherwise
    (non-200, connection refused, timeout — anything that isn't a clean
    ready answer). Extracted so tests can monkeypatch this one seam
    instead of mocking ``urllib`` internals (mirrors ``shutil.which`` /
    ``find_spec`` being the other probes' injectable seam)."""
    req = urllib.request.Request(url.rstrip("/") + PATH_READY, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=_EMBEDDER_PROBE_TIMEOUT_S) as resp:
            return int(resp.status) == 200
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return False


def _probe_embedder() -> int | None:
    """Embedder slot count: ``PRECIS_EMBEDDER_SLOTS`` override, else 1 if
    this host's configured embedder (``PRECIS_EMBEDDER_URL``, the same
    endpoint :class:`precis.embedder.RemoteEmbedder` reads — the first
    endpoint when several are comma-listed) answers ``/readyz``.

    Mirrors the ``gpu``/``tts`` three-outcome discipline (module
    docstring), NOT a two-outcome present/absent probe: no
    ``PRECIS_EMBEDDER_URL`` configured at all is the definitive **absent**
    (``0``) — this host was never told to run an embedder, so there's
    nothing to advertise or retract. A URL IS configured but the probe
    ATTEMPT fails (timeout, connection refused, non-200 — anything
    :func:`_embedder_ready` returns ``False`` for) is **unknown**
    (``None``, leave the row) — a 3s ``/readyz`` timeout while the daemon
    is busy serving a large batch must not retract its last advertised slot.
    The heartbeat refreshes it when ``/readyz`` answers again. This probe
    covers ``precis serve-embeddings`` only.
    """
    override = _env_slots("PRECIS_EMBEDDER_SLOTS")
    if override is not None:
        return override
    # PRECIS_EMBEDDER_URL is a Tier-1 PrecisConfig field (embedder_url) —
    # read via load_config(), not raw os.environ (docs/conventions/
    # env-vars.md; tests/test_env_config_policy.py guards this).
    from precis.config import load_config

    url = load_config().embedder_url
    if not url:
        return 0
    endpoint = url.split(",", 1)[0].strip()
    if not endpoint:
        return 0
    return _EMBEDDER_DEFAULT_SLOTS if _embedder_ready(endpoint) else None


def _probe_git() -> int:
    """``git`` on PATH — 1/0, never unknown (``which`` can't error)."""
    return 1 if shutil.which("git") else 0


def _probe_claude_bin() -> int:
    """The ``claude`` CLI the agent lanes exec — ``PRECIS_CLAUDE_BIN`` (a
    name on PATH or an absolute path, the same override
    ``utils/claude_agent`` honors; a launchd daemon's PATH often misses
    it, so the full path is the escape hatch — mirrors
    :func:`container_runtime`), else ``claude`` on PATH. An explicit
    path must be an executable file — the same read
    :func:`_slice_adapters.adapter_bin_present` applies, so the
    advertised ``claude_bin`` token never outruns what a lane pick can
    exec (gr676054)."""
    configured = os.environ.get("PRECIS_CLAUDE_BIN") or "claude"
    if shutil.which(configured) or (
        os.path.isabs(configured)
        and os.path.isfile(configured)
        and os.access(configured, os.X_OK)
    ):
        return 1
    return 0


def _stored_claude_auth() -> bool:
    """The non-env auth arms a daemon-spawned ``claude -p`` can resolve:
    the vaulted OAuth token (``ensure_oauth_token``'s env → ``vault.reveal``
    → bootstrap-file order, via ``get_secret``) or an interactive
    credentials file/macOS keychain item. Extracted as the test seam (mirrors
    :func:`_embedder_ready`). ``get_secret`` is best-effort and never
    raises in practice; a raised import-time error degrades to the
    local credential check rather than failing the heartbeat."""
    try:
        from precis import secrets as _secrets
        from precis.utils.claude_oauth import ENV_VAR as _oauth_var

        if _secrets.get_secret(_oauth_var):
            return True
    except Exception:
        log.warning("capability_probe: claude oauth vault lookup raised", exc_info=True)
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    if os.path.isfile(os.path.join(config_dir, ".credentials.json")):
        return True
    if sys.platform != "darwin":
        return False
    # Query item metadata only: never extract the CLI's credential. A config
    # directory alone is created before login and proves nothing (gr701455).
    try:
        return (
            subprocess.run(
                ["security", "find-generic-password", "-s", "Claude Code-credentials"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _probe_claude_config() -> int:
    """Auth/config state for ``claude -p`` — the ``claude_config_mount``
    token: the ``CLAUDE_CODE_OAUTH_TOKEN`` env, the vault/bootstrap token,
    or an interactive credentials file/keychain item. Presence, not correctness: a
    stale keychain still advertises (the run path surfaces the 401)."""
    from precis.utils.claude_oauth import ENV_VAR

    if os.environ.get(ENV_VAR):
        return 1
    return 1 if _stored_claude_auth() else 0


def _probe_uv_bin() -> int:
    """Check the same environment that launches the selected worker."""
    return int(shutil.which("uv") is not None)


def claude_bin_present() -> bool:
    """Binary-only seam: whether THIS host can exec ``claude``
    (``PRECIS_CLAUDE_BIN`` or ``claude`` on PATH). The LLM router's rung
    gate uses it to skip transports without an executable. The advertised
    ``claude_bin`` token uses :func:`_probe_claude_lane` to require login too."""
    return _probe_claude_bin() == 1


def claude_auth_present() -> bool:
    """Public read of the ``claude_config_mount`` probe — whether a
    non-``--bare`` ``claude -p`` can resolve a credential here (env token,
    vault/bootstrap token, or a ``.credentials.json`` file in the Claude
    config directory or a macOS keychain item). Presence,
    not correctness: a stale login still reports True (the run path surfaces
    the 401)."""
    return _probe_claude_config() == 1


def codex_bin_present() -> bool:
    """Public read of the ``codex_exec`` lane's binary probe — whether THIS
    host can exec ``codex`` (``PRECIS_CODEX_BIN`` or ``codex`` on PATH).
    Delegates to :mod:`precis.utils.codex_exec` (the transport owns the
    binary/env names); the LLM router's rung gate reads it so a codex-less
    host skips the rung at dispatch (gr543830)."""
    from precis.utils.codex_exec import codex_bin_present as _probe

    return _probe()


def codex_login_present() -> bool:
    """Public read of the ``codex_exec`` lane's login probe — a ChatGPT
    subscription login per ``codex login status`` (TTL-cached in
    :mod:`precis.utils.codex_exec`). Presence, not correctness: a stale
    login still reports True — the run path surfaces the auth failure.

    Used by the ``codex_bin`` lane token as well as the router gate."""
    from precis.utils.codex_exec import codex_login_present as _probe

    return _probe()


def _probe_codex_bin() -> int:
    """Advertise ``codex_bin`` only with a binary and subscription login."""
    from precis.utils import codex_exec, run_as

    if run_as.run_as_account() is not None:
        return int(codex_exec.codex_login_present(vendor=True))
    return int(codex_bin_present() and codex_login_present())


def _probe_claude_lane() -> int:
    """Advertise ``claude_bin`` only with an executable and credentials.

    Installation precedes vendor login on new builders; advertising the
    executable alone spends slice retry budgets on unauthenticated launches.
    Keep the binary-only public seam for callers that check auth separately.
    """
    from precis.utils import run_as

    binary = os.environ.get("PRECIS_CLAUDE_BIN") or "claude"

    if run_as.run_as_account() is not None:
        if not run_as.binary_present(binary):
            return 0
        try:
            return int(run_as.probe_run([binary, "auth", "status"]).returncode == 0)
        except (OSError, subprocess.SubprocessError):
            return 0
    return int(claude_bin_present() and claude_auth_present())


def _probe_llm_task() -> int:
    from precis.workers.llm_task import ready

    return int(ready())


_PROBES: dict[str, Callable[[], int | None]] = {
    "llm_task": _probe_llm_task,
    "gpu": _probe_gpu,
    "embedder": _probe_embedder,
    "git": _probe_git,
    "claude_bin": _probe_claude_lane,
    "codex_bin": _probe_codex_bin,
    "uv_bin": _probe_uv_bin,
}
_WARNED_MISSING_PROBES: set[str] = set()


def probe_host_resources() -> dict[str, int | None]:
    """Evaluate every capability in the vocabulary on THIS host.

    Returns ``{resource: capacity|None}`` for each vocabulary token: a
    positive capacity to advertise, ``0`` to retract, or ``None`` to leave
    the existing row alone (the probe couldn't tell). A vocabulary token
    with no registered probe is treated as unknown (``None``) and logged
    once per process.
    Failed plugin checks withdraw their own slots. A broken probe never
    breaks the heartbeat.
    """
    from precis.workers.registry import SERVICES_BY_NAME

    out: dict[str, int | None] = {}
    active = _selected_resources()
    for token in sorted(capability_vocabulary()):
        if active is not None and token not in active:
            # Withdraw the old offer after reassignment. The store preserves
            # any outstanding debit until the job returns it.
            out[token] = 0
            continue
        # A plugin may count its own resource. Shared resources keep their
        # host probe, even when several selected jobs request the same slot.
        service = None if token in _PROBES else SERVICES_BY_NAME.get(token)
        probe = service.probe if service is not None else _PROBES.get(token)
        if probe is None:
            if token not in _WARNED_MISSING_PROBES:
                _WARNED_MISSING_PROBES.add(token)
                log.warning(
                    "capability_probe: no probe for required capability %r", token
                )
            out[token] = None
            continue
        try:
            units = probe()
            # One malformed provider must not abort publication of the
            # whole resource_slots batch. Its capacity column is int4.
            if service is not None and (
                type(units) is not int or not 0 <= units < 2**31
            ):
                units = 0
            out[token] = units
        except Exception:
            # A broken probe must never break the (liveness-critical) heartbeat.
            log.warning(
                "capability_probe: probe %r raised", token, exc_info=service is None
            )
            out[token] = 0 if service is not None else None
    return out


def resource_kind(resource: str) -> str:
    """Reservation discipline for a resource (``hard``/``soft``).

    The 6b capability probes are ``hard`` (counted, refuse-past-0); the
    memory-pressure signal is ``soft`` (advisory — a claim veto, not a slot).
    """
    return _SOFT if resource in _SOFT_CAPS else _HARD


def _mem_free_bucket() -> int | None:
    """Coarse free-memory headroom on THIS host: ``_MEM_CAP`` (plenty) … ``0``
    (under pressure), or ``None`` when it can't be measured (leave the row).

    Precedence: the ``PRECIS_MEM_PRESSURE_FREE`` override (tests / manual pin),
    then Linux ``/proc/meminfo`` (``MemAvailable / MemTotal``), then a best-
    effort macOS ``memory_pressure`` parse. Thresholds: ``< 10%`` free → 0
    (critical, veto heavy claims), ``< 25%`` → 1 (warn), else ``_MEM_CAP``.
    """
    override = _env_slots("PRECIS_MEM_PRESSURE_FREE")
    if override is not None:
        return min(_MEM_CAP, override)
    pct = _linux_mem_avail_pct()
    if pct is None:
        pct = _macos_mem_free_pct()
    if pct is None:
        return None
    if pct < 10.0:
        return 0
    if pct < 25.0:
        return 1
    return _MEM_CAP


def _linux_mem_avail_pct() -> float | None:
    """``MemAvailable / MemTotal`` as a percent from ``/proc/meminfo`` (Linux)."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            fields: dict[str, float] = {}
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    fields[key] = float(rest.strip().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    total = fields.get("MemTotal")
    avail = fields.get("MemAvailable")
    if not total or avail is None:
        return None
    return 100.0 * avail / total


def _macos_mem_free_pct() -> float | None:
    """Best-effort free-memory percent from macOS ``memory_pressure`` output."""
    if shutil.which("memory_pressure") is None:
        return None
    try:
        res = subprocess.run(
            ["memory_pressure", "-Q"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    m = re.search(r"free percentage:\s*([0-9]+)%", res.stdout)
    return float(m.group(1)) if m else None


def probe_soft_signals() -> dict[str, int | None]:
    """Report memory pressure. An unknown reading preserves the previous one."""
    try:
        return {_MEM_RESOURCE: _mem_free_bucket()}
    except Exception:
        log.warning("capability_probe: memory probe raised", exc_info=True)
        return {_MEM_RESOURCE: None}


def mem_used_pct() -> float | None:
    """This host's memory utilisation percent (0–100), or ``None``.

    The continuous complement of :func:`_mem_free_bucket`'s coarse gauge —
    the heartbeat logs it per beat into ``host_heartbeat_log.mem_used_pct``
    (gr592932's host utilisation sample; the footprint-admission headroom
    series). ``None`` on a platform the probe can't read. Deliberately
    ignores ``PRECIS_MEM_PRESSURE_FREE`` — that override pins the claim
    gauge, not the measurement.
    """
    pct = _linux_mem_avail_pct()
    if pct is None:
        pct = _macos_mem_free_pct()
    if pct is None:
        return None
    return round(max(0.0, 100.0 - pct), 1)


def _linux_mem_available_mb() -> int | None:
    """``MemAvailable`` from ``/proc/meminfo`` in MiB (Linux)."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key == "MemAvailable":
                    return int(rest.strip().split()[0]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def mem_free_mb() -> int | None:
    """This host's currently *admittable* free memory in MiB, or ``None``.

    The live headroom footprint admission cross-checks an RSS reservation
    against (td655172): the ``mem_mb`` capacity row is a static total minus
    the OS reserve, so workloads that never reserved through the ledger
    (LLM serving, interactive use) don't shrink it and the claim alone
    over-admits. The measurement nets the SAME reserve —
    ``MemAvailable`` minus :func:`mem_reserve_mb` — so live headroom can't
    spend what the ledger protects (td655171 review): an untracked
    consumer that eats into the reserve vetoes admissions instead of
    silently borrowing it. A real ``0`` (available at or under the
    reserve) is not dark: it refuses memory admissions. Linux reads
    ``MemAvailable`` directly; macOS multiplies the sysctl total by
    ``memory_pressure``'s free percentage. Same override discipline as
    :func:`mem_used_pct` — ``PRECIS_MEM_PRESSURE_FREE`` pins the claim
    gauge, never this measurement.
    """
    free = _linux_mem_available_mb()
    if free is None:
        if sys.platform != "darwin":
            return None
        pct = _macos_mem_free_pct()
        total = _darwin_mem_total_mb()
        if pct is None or total is None:
            return None
        free = int(total * pct / 100.0)
    return _minus(_memory_room_mb(free, live=True), mem_reserve_mb())


DEFAULT_MEM_RESERVE_MB = 10240


def _reserve(name: str, default: int = 0) -> int:
    """A host reserve from ``os.environ[name]``, else ``default``."""
    value = _env_slots(name)
    return default if value is None else value


def mem_reserve_mb() -> int:
    """The OS memory reserve kept off admittable capacity —
    ``PRECIS_HOST_MEM_RESERVE_MB`` else :data:`DEFAULT_MEM_RESERVE_MB`.
    The one subtraction both the static ``mem_mb`` row
    (:func:`probe_host_capacity`) and the live headroom
    (:func:`mem_free_mb`) apply."""
    return _reserve("PRECIS_HOST_MEM_RESERVE_MB", DEFAULT_MEM_RESERVE_MB)


def vram_reserve_mb() -> int:
    """The host-wide VRAM reserve kept off admittable capacity —
    ``PRECIS_HOST_VRAM_RESERVE_MB`` else ``0``. Same pairing as
    :func:`mem_reserve_mb`: the ``vram_mb`` row, the live
    :func:`vram_free_mb` scalar, and footprint admission's per-card pick
    all subtract it — the pick reads it off the beat's
    ``vram_reserve_mb`` stamp (THIS host's own value, carried so a
    remote ``target_node`` claimer doesn't subtract its own env's —
    td655172 review), never a claimer-side call."""
    return _reserve("PRECIS_HOST_VRAM_RESERVE_MB")


def _linux_mem_total_mb() -> int | None:
    """``MemTotal`` from ``/proc/meminfo`` in MiB (Linux)."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key == "MemTotal":
                    return int(rest.strip().split()[0]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _darwin_mem_total_mb() -> int | None:
    """Installed physical memory in MiB (macOS): ``sysctl -n hw.memsize``
    by absolute path, then by bare name, else ``os.sysconf`` page counts.

    A launchd unit's ``PATH`` may omit ``/usr/sbin``; the bare name is then
    not found, and an unknown total keeps the host's ``mem_mb`` row from
    ever being published. The two calls keep literal argv: they are the
    ``sysctl`` probe the launch-admission ratchet reads by its head."""
    for absolute in (True, False):
        try:
            res = (
                subprocess.run(
                    ["/usr/sbin/sysctl", "-n", "hw.memsize"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=10,
                    check=False,
                )
                if absolute
                else subprocess.run(
                    ["sysctl", "-n", "hw.memsize"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=10,
                    check=False,
                )
            )
            if res.returncode == 0:
                return int(res.stdout.strip()) // (1024 * 1024)
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError):
        return None
    if pages <= 0 or page_size <= 0:
        return None
    return pages * page_size // (1024 * 1024)


def _total_mem_mb() -> int | None:
    """This host's physical memory in MiB, or ``None`` if unreadable."""
    total = _linux_mem_total_mb()
    if total is None and sys.platform == "darwin":
        total = _darwin_mem_total_mb()
    return total


def _nvidia_smi_query(field: str) -> list[int] | None:
    """One ``nvidia-smi --query-gpu=<field>`` value per card, in MiB.

    ``None`` = the answer is unknown (call failed, unparseable — leave any
    existing row untouched); ``[]`` = definitively no NVIDIA cards (retract
    the row). The present/absent/unknown discipline the capacity rows sync
    with. One helper for both the static per-card totals and the live free
    probes below.
    """
    if shutil.which("nvidia-smi") is None:
        return []
    try:
        res = subprocess.run(
            [
                "nvidia-smi",
                f"--query-gpu={field}",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        log.warning(
            "capability_probe: nvidia-smi %s query failed", field, exc_info=True
        )
        return None
    if res.returncode != 0:
        return None
    try:
        return [int(line.strip()) for line in res.stdout.splitlines() if line.strip()]
    except ValueError:
        return None


def _total_vram_mb() -> int | None:
    """Summed ``memory.total`` of every NVIDIA card in MiB.

    No ``nvidia-smi`` → ``0`` (no VRAM, retract the row). A failing call or
    an unparseable answer (``[N/A]`` on unified-memory cards) → ``None``
    (unknown, leave the row)."""
    cards = _nvidia_smi_query("memory.total")
    if cards is None:
        return None
    return sum(cards)


def _max_card_vram_mb() -> int | None:
    """The largest single card's ``memory.total`` in MiB — the per-card VRAM
    ceiling (:data:`precis.workers.admission.VRAM_CARD_MB`) a model's
    footprint must fit (td655172: the host-wide sum admits models no single
    card can hold). Same three-way verdict as :func:`_total_vram_mb`."""
    cards = _nvidia_smi_query("memory.total")
    if cards is None:
        return None
    return max(cards) if cards else 0


def vram_free_per_card_mb() -> list[int] | None:
    """Per-card ``memory.free`` in MiB, in ``nvidia-smi`` index order.

    The card-level view footprint admission binds a claim to (td655172 card
    assignment): the scalar :func:`vram_free_mb` says SOME card has
    headroom; this list is what picks WHICH one and enforces that card's
    own headroom and concurrency cap. Stays RAW measured free — the
    pick nets :func:`vram_reserve_mb` off the card under test, read
    from the ``vram_reserve_mb`` stamp the heartbeat writes alongside
    this list (td655172 review), and the truthful per-card number is
    what the beat
    should record. ``None`` = unmeasurable or no cards —
    the heartbeat then leaves the key off and admission stays unbound (the
    pre-binding behaviour). A ``[0, …]`` entry is a real reading: that card
    is full and must fail eligibility.
    """
    cards = _nvidia_smi_query("memory.free")
    return cards or None


def vram_free_mb() -> int | None:
    """The largest single card's *admittable* ``memory.free`` in MiB.

    The live headroom footprint admission cross-checks a VRAM reservation
    against (td655172): the ``vram_mb`` capacity row is static, so untracked
    consumers (an LLM server, an interactive session) don't shrink it and
    the ledger alone over-admits. A model must fit ONE card, so this is the
    best single card's free, never the cross-card sum (two cards with 12 GiB
    free each can't hold a 20 GiB model) — less :func:`vram_reserve_mb`,
    the same host-wide reserve the ``vram_mb`` row subtracts from the
    summed total. Applying a host-wide reserve to the best card is
    conservative (it can only under-state headroom) and is ``0`` by
    default; the per-card list :func:`vram_free_per_card_mb` reports stays
    raw, so the card pick applies the same subtraction to the card under
    test from the beat's own ``vram_reserve_mb`` stamp (td655172 review).
    ``None`` = unmeasurable or no cards — the
    heartbeat then leaves the key untouched and admission reads as dark.
    A real ``0`` means every card is fully used (or the reserve is
    exhausted) and must veto GPU claims.
    """
    cards = vram_free_per_card_mb()
    if not cards:
        return None
    return max(0, max(cards) - vram_reserve_mb())


_PROC_SELF_CGROUP = "/proc/self/cgroup"
_CGROUP_ROOT = "/sys/fs/cgroup"


def _read_cpu_max(path: str) -> int | None:
    """A cgroup v2 ``cpu.max`` (``"<quota> <period>"``) as millicores;
    ``None`` when unreadable or unlimited (``max``)."""
    try:
        with open(path, encoding="utf-8") as fh:
            quota, period = fh.read().split()[:2]
        if quota == "max":
            return None
        return int(quota) * 1000 // int(period)
    except (OSError, ValueError, ZeroDivisionError):
        return None


def _cgroup_dirs() -> tuple[str, ...]:
    """Current cgroup v2 directory and every visible ancestor to the root."""
    try:
        with open(_PROC_SELF_CGROUP, encoding="utf-8") as fh:
            rel = next((ln.strip()[3:] for ln in fh if ln.startswith("0::")), None)
    except (OSError, UnicodeError):
        return ()
    if rel is None:
        return ()
    path = PurePosixPath(rel or "/")
    if not path.is_absolute() or ".." in path.parts:
        return (_CGROUP_ROOT,)
    return tuple(
        os.path.join(_CGROUP_ROOT, str(d).lstrip("/")) for d in (path, *path.parents)
    )


def _memory_bytes(directory: str, field: str) -> int | None:
    """Read one finite cgroup memory counter. The kernel uses max for unlimited."""
    try:
        with open(os.path.join(directory, field), encoding="utf-8") as fh:
            value = fh.read().strip()
        return int(value) if value.isdecimal() else None
    except (OSError, ValueError):
        return None


def _memory_room_mb(host: int | None, *, live: bool) -> int | None:
    """Apply each visible limit before subtracting the OS reserve once.

    Pair each limit with that group's own usage. An ancestor includes sibling
    charges. A missing usage sample can never increase the group's ceiling.
    """
    if host is None or sys.platform != "linux":
        return host
    for directory in _cgroup_dirs():
        limit = _memory_bytes(directory, "memory.max")
        if limit is None:
            continue
        if live:
            limit -= _memory_bytes(directory, "memory.current") or 0
        host = min(host, max(0, limit) // (1024 * 1024))
    return host


def _cgroup_cpu_quota_milli() -> int | None:
    """The tightest visible CPU quota in millicores, or None when unlimited."""
    quotas = [
        quota
        for directory in _cgroup_dirs()
        if (quota := _read_cpu_max(os.path.join(directory, "cpu.max"))) is not None
    ]
    return min(quotas, default=None)


def _available_cpu_milli() -> int | None:
    """CPUs this process may actually use, in millicores: its affinity set
    (``sched_getaffinity``, Linux) else ``os.cpu_count()``, capped by a
    readable cgroup v2 ``cpu.max`` quota."""
    affinity = getattr(os, "sched_getaffinity", None)
    try:
        n = len(affinity(0)) if affinity is not None else os.cpu_count()
    except OSError:
        n = os.cpu_count()
    cpus = None if n is None else n * 1000
    quota = _cgroup_cpu_quota_milli()
    if quota is None:
        return cpus
    return quota if cpus is None else min(cpus, quota)


def _minus(total: int | None, reserve: int) -> int | None:
    return None if total is None else max(0, total - reserve)


_CAPACITY_TTL_S = 600.0
_capacity_cache: tuple[float, dict[str, int | None]] | None = None


def reset_capacity_cache() -> None:
    """Drop the cached :func:`probe_host_capacity` verdict (tests)."""
    global _capacity_cache
    _capacity_cache = None


def probe_host_capacity() -> dict[str, int | None]:
    """Admittable host capacity as hard multi-unit rows (gr647996).

    ``{mem_mb, cpu_milli, vram_mb, vram_card_mb}``: the measured total minus
    this host's reserve, in the units :class:`precis.workers.admission.Footprint`
    reserves — plus ``vram_card_mb``, the largest single card's total, which
    is checked by footprint admission rather than reserved (td655172).
    Same three-way verdict as :func:`probe_host_resources`
    (``> 0`` present, ``0`` retract, ``None`` leave). Reserves:
    ``PRECIS_HOST_MEM_RESERVE_MB`` (default :data:`DEFAULT_MEM_RESERVE_MB`),
    ``PRECIS_HOST_CPU_RESERVE_MILLI`` and ``PRECIS_HOST_VRAM_RESERVE_MB``
    (default 0). Physical totals are cached for :data:`_CAPACITY_TTL_S`.
    A changed Linux memory limit applies immediately on the next reading."""
    from precis.workers.admission import MEM_MB

    out = _capacity_totals()
    out[MEM_MB] = _minus(_memory_room_mb(out[MEM_MB], live=False), mem_reserve_mb())
    return out


def _capacity_totals() -> dict[str, int | None]:
    """Copy cached host values before applying changing memory limits."""
    global _capacity_cache
    now = time.monotonic()
    if _capacity_cache is not None and now - _capacity_cache[0] < _CAPACITY_TTL_S:
        return dict(_capacity_cache[1])
    from precis.workers.admission import CPU_MILLI, MEM_MB, VRAM_CARD_MB, VRAM_MB

    out = {
        MEM_MB: _total_mem_mb(),
        CPU_MILLI: _minus(
            _available_cpu_milli(), _reserve("PRECIS_HOST_CPU_RESERVE_MILLI")
        ),
        VRAM_MB: _minus(_total_vram_mb(), vram_reserve_mb()),
        # Per-card ceiling, NOT a reserve target: the raw largest-card
        # total (the host-wide VRAM reserve above is about aggregate
        # headroom; per-card fit gets its own margin from the claim).
        VRAM_CARD_MB: _max_card_vram_mb(),
    }
    _capacity_cache = (now, out)
    return dict(out)


def mem_capacity() -> int:
    """Nominal capacity of the soft ``mem`` gauge (for the heartbeat writer)."""
    return _MEM_CAP


def soft_capacity(resource: str) -> int:
    """Nominal capacity of a soft gauge, for the heartbeat writer.

    Each soft resource carries its own capacity — ``mem`` is a multi-bucket
    headroom gauge, ``container_agent`` a 0/1 verified-capability flag — so the
    heartbeat must not stamp one capacity across every soft signal. Unknown
    resources default to ``1`` (a plain present/absent gauge)."""
    return _SOFT_CAPS.get(resource, 1)
