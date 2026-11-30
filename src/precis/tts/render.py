"""Render a voice-score to an mp3 — via the precis-tts container or in-process.

The producer (``briefing_audio`` / ``precis draft audio``) builds narration
segments, then calls :func:`render_episode`, which picks a backend:

- **container** (``image`` set) — stage ``segments.json``, one-shot ``podman run
  precis-tts``, read back the produced ``out.mp3``. The worker needs **no**
  ``[tts]`` extra; this is the cluster path (docker/tts/README.md).
- **in-process** (``synth`` given) — ``synthesize_text`` → WAV → ffmpeg mp3. The
  local / manual path on a host that has the ``[tts]`` extra (a kokoro-venv).

**MP3, not AAC/m4a** — mp3 is the one audio format that plays *everywhere*
(incl. Apple Podcasts / Safari / iOS), so a shared enclosure or a copied file
just works. The container read-back stays tolerant of an ``out.m4a`` (an older,
un-rebuilt precis-tts image) so a code deploy that outruns the image rebuild
(``playbooks/45-tts.yml``, separate from the main redeploy) keeps producing
episodes rather than failing — it just publishes them as m4a until the image
catches up.

Both return ``{"segments": int, "duration_s": float, "audio_path": str}`` —
``audio_path`` is the *actual* file written (its extension matches whatever the
backend produced), so the caller publishes the right bytes + mime.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from precis.tts.encode import encode_mp3
from precis.utils.container_limits import container_limit_flags

log = logging.getLogger(__name__)


#: Container exit codes that mean the render was **collaterally killed** — a
#: graceful signal from outside the render, not a broken draft: 143 = 128+SIGTERM
#: (15). A worker restart (a deploy, a jetsam cull, a manual bounce) SIGTERMs the
#: worker's cgroup, which reaches the in-flight ``docker/podman run`` child, so the
#: container exits 143 — this is the collateral case the cast_audio backoff must
#: not escalate on (see ``precis.workers.cast_audio._stamp_failure``). ``subprocess``
#: can also surface SIGTERM as the negative ``-15``, so accept both encodings.
#:
#: **SIGKILL (137 / -9) is deliberately excluded**: it is ambiguous — the
#: ``--memory`` cap's OOM-killer kills a genuinely-oversized render with the
#: *same* 137 a hard bounce produces (gr595537 bounds a single draft's
#: memory now, so 137 mostly reads as that cap firing). Since the observed
#: prod restart-kills are all 143 (SIGTERM, zero 137s), treating 137 as a
#: genuine failure is the safe default: an OOM-looping draft correctly
#: backs off to the hourly ceiling instead of respinning a
#: container every ~2 minutes for 48h.
SIGNAL_KILL_RETURNCODES = frozenset({143, -15})


class ContainerRenderError(RuntimeError):
    """A ``precis-tts`` container run exited non-zero.

    Carries the container's ``returncode`` so a caller can distinguish a *killed*
    render (:data:`SIGNAL_KILL_RETURNCODES`) from a genuine render failure (exit
    1 with a traceback in ``stderr``). The message keeps the historical
    ``precis-tts container exited N: <stderr>`` shape so existing log-greps and
    the captured container stderr are unchanged.
    """

    def __init__(self, returncode: int | None, stderr: str) -> None:
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"precis-tts container exited {returncode}: {stderr}")


def _segment_payload(segments: Sequence[Any], speed: float) -> str:
    payload = {
        "segments": [
            {
                "text": s.text,
                "voice": s.voice,
                "lang": s.lang,
                "kind": s.kind,
                "gap_after": s.gap_after,
            }
            for s in segments
        ],
        "speed": speed,
    }
    return json.dumps(payload)


def _stage_segments(segments: Sequence[Any], indir: Path, speed: float) -> None:
    (indir / "segments.json").write_text(
        _segment_payload(segments, speed), encoding="utf-8"
    )


def _same_payload(indir: Path, blob: str) -> bool:
    path = indir / "segments.json"
    return path.is_file() and path.read_text(encoding="utf-8") == blob


def _container_argv(
    container_cmd: str, indir: Path, outdir: Path, image: str
) -> list[str]:
    argv = [container_cmd, "run", "--rm"]
    argv += container_limit_flags()
    argv += [
        "-v",
        f"{indir}:/work/in:ro",
        "-v",
        f"{outdir}:/work/out",
        image,
    ]
    return argv


def _find_produced(outdir: Path) -> Path | None:
    """The audio file the image produced (mp3 preferred, legacy m4a), or None."""
    return next(
        (
            outdir / f"out{e}"
            for e in (".mp3", ".m4a")
            if (outdir / f"out{e}").is_file()
        ),
        None,
    )


def _collect_result(outdir: Path, out_audio: str | Path) -> dict[str, Any]:
    """Copy the produced audio to ``out_audio`` and read ``result.json``."""
    produced = _find_produced(outdir)
    if produced is None:
        raise RuntimeError(f"precis-tts produced no out.mp3/out.m4a in {outdir}")
    final = Path(out_audio).with_suffix(produced.suffix)
    shutil.copyfile(produced, final)
    result: dict[str, Any] = {}
    result_path = outdir / "result.json"
    if result_path.is_file():
        result = dict(json.loads(result_path.read_text(encoding="utf-8")))
    result["audio_path"] = str(final)
    return result


#: Env hatch for the detached render (gr690199 B): ``PRECIS_TTS_DETACH=0``
#: forces the synchronous container run. Docker workers detach through
#: the daemon. Other runtimes can use a systemd scope.
_DETACH_ENV = "PRECIS_TTS_DETACH"
#: The spec's deadline for a detached render: the worker polls for the
#: output file for at most this long (one ~10-minute render, plus headroom
#: for a slow cold start — not a retry loop). The clock binds the LAUNCH:
#: an attempt adopting a surviving render enforces the original launch's
#: deadline, not a fresh 30 minutes from adoption, and a backstop kills a
#: render nobody ever comes back to poll.
_DETACHED_DEADLINE_S = 1800.0
#: Grace past the polling deadline on the detached render's own kill
#: switch (the scope wrapper's ``timeout``, the abandoned-Docker sweep):
#: long enough that the *attended* poll always reaches its deadline and
#: stops the render first — the backstop only ever fires when no caller
#: remains to enforce the deadline itself.
_DETACHED_BACKSTOP_S = 300.0
_DETACHED_POLL_S = 5.0


def _detached_unit(out_audio: Path) -> str:
    """The transient scope name — stable across retries, so a post-restart
    attempt adopts (not relaunches) the still-running render."""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", out_audio.stem).strip("-_")[:48]
    return f"precis-tts-{stem or 'episode'}"


def _scope_launch_probe() -> bool:
    """Can THIS user start a transient scope on the **system** manager?

    Finding the ``systemd-run`` binary isn't enough: the scope launch targets
    the system manager, and under the worker's unprivileged ``User=`` account
    it needs polkit authorization. Probe with a throwaway scope before
    staging a real render so a denied launch surfaces as a configuration error.
    """
    try:
        res = subprocess.run(
            [
                "systemd-run",
                "--scope",
                "--collect",
                "--quiet",
                "--unit=precis-tts-probe",
                "true",
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except Exception:
        log.debug("tts: systemd scope probe failed", exc_info=True)
        return False
    return res.returncode == 0


def _detach_enabled(
    detach: bool | None,
    run: Callable[..., Any],
    probe: Callable[[], bool],
) -> bool:
    if detach is not None:
        return detach
    env = os.environ.get(_DETACH_ENV)
    if env is not None and env.strip().lower() not in ("1", "true", "yes", "on"):
        return False
    # An injected runner cannot drive a real scope launched through popen.
    if run is not subprocess.run:
        return False
    available = shutil.which("systemd-run") is not None
    if env is None and not available:
        return False
    if not available or not probe():
        raise RuntimeError(
            "precis-tts cannot start a systemd scope; configure detached Docker "
            "with a scratch directory or explicitly set PRECIS_TTS_DETACH=0"
        )
    return True


def _scope_active(unit: str, run: Callable[..., Any]) -> bool:
    """Is the transient scope still running? (adopt-vs-relaunch decision.)"""
    res = run(
        ["systemctl", "is-active", "--quiet", f"{unit}.scope"],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if res.returncode not in {0, 3, 4}:
        raise RuntimeError(f"cannot determine TTS scope state for {unit}: {res.stderr}")
    return bool(res.returncode == 0)


def _stop_scope(unit: str, run: Callable[..., Any]) -> None:
    """Best-effort teardown of a deadline-exhausted scope."""
    try:
        run(
            ["systemctl", "stop", f"{unit}.scope"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:
        log.debug("tts: systemctl stop %s failed", unit, exc_info=True)


def _log_tail(log_path: Path, chars: int = 2000) -> str:
    try:
        return log_path.read_text(encoding="utf-8", errors="replace")[-chars:]
    except OSError:
        return ""


#: The scope runs the container through a tiny shell wrapper that records
#: the container's exit code here when it finishes. Output-file appearance
#: is NOT completion (the encoder may still be writing it); this marker is,
#: and it survives a worker restart, so a render that finishes while the
#: worker is down is adopted instead of discarded.
_EXIT_MARKER = "exit.rc"
#: The launch's wall-clock stamp, written beside the marker when a scope is
#: launched: an *adopting* attempt enforces the original launch's deadline
#: from it rather than starting a fresh 30-minute clock.
_LAUNCH_STAMP = "launch.ts"
#: ``$0`` is the marker path, ``$1`` the wall-clock kill-switch in seconds —
#: the backstop for a render nobody ever comes back to poll (the attended
#: poll's deadline always fires first). ``timeout`` sends TERM to the
#: ``docker/podman run`` client, which stops the container it is attached
#: to, and reports 124.
_WRAPPER = (
    't="$1"; shift; timeout --kill-after=15 "$t" "$@"; rc=$?; echo $rc > "$0"; exit $rc'
)


def _launch_stamp(base: Path) -> float | None:
    """Epoch seconds the scope was launched (``launch.ts``), or ``None`` —
    absent on renders launched before the stamp existed."""
    try:
        return float((base / _LAUNCH_STAMP).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _container_state_ts(state: dict[str, Any], key: str) -> float | None:
    """Epoch seconds for a Docker ``State`` timestamp (``StartedAt`` /
    ``FinishedAt``), or ``None``. Docker emits RFC3339 with nanoseconds and
    a ``0001-`` zero time for a never-started container."""
    raw = str((state.get("State") or {}).get(key) or "")
    if not raw or raw.startswith("0001-"):
        return None
    raw = re.sub(r"(\.\d{6})\d+", r"\1", raw)
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _read_exit(marker: Path) -> int | None:
    try:
        return int(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _valid_output(outdir: Path) -> Path | None:
    """The produced audio when it is non-empty, else ``None``."""
    produced = _find_produced(outdir)
    if produced is not None and produced.stat().st_size > 0:
        return produced
    return None


def _poll_detached(
    marker: Path,
    *,
    unit: str,
    proc: Any | None,
    run: Callable[..., Any],
    deadline: float,
    poll_s: float = _DETACHED_POLL_S,
) -> tuple[str, int | None]:
    """Wait for the scope to FINISH → ``(status, rc)``.

    ``"ended"`` carries the container's exit code (from the owned
    ``systemd-run`` process, else the wrapper's exit marker); ``rc`` is
    ``None`` when an adopted scope vanished without recording one (killed
    mid-flight). ``"deadline"`` means the 30-minute cap hit with the scope
    still running. A file appearing in the out dir never ends the wait.
    """
    while True:
        if proc is not None:
            rc = proc.poll()
            if rc is not None:
                return "ended", rc
        else:
            rc = _read_exit(marker)
            if rc is not None:
                return "ended", rc
            if not _scope_active(unit, run):
                # Exit marker written between the two reads → still finished.
                return "ended", _read_exit(marker)
        if time.monotonic() >= deadline:
            return "deadline", None
        time.sleep(poll_s)


def _flock_until(lock: Any, deadline: float) -> None:
    """Take an exclusive flock, polling ``LOCK_NB`` until ``deadline``
    (a ``time.monotonic()`` stamp) — a bounded wait, never a hang."""
    import fcntl

    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "precis-tts render lock busy past the render deadline"
                ) from None
            time.sleep(0.2)


def _reclaim_abandoned_scopes(
    root: Path, *, own_unit: str, deadline_s: float, run: Callable[..., Any]
) -> None:
    """Reap per-unit staging dirs nobody will ever come back for — the
    abandoned case: the worker restarted, the scope's kill-switch already
    fired, and the draft aged out of selection. A dir whose scope is still
    active, or whose lock a live caller holds, is left alone; ``*-docker``
    dirs belong to the Docker path's own sweep. Best-effort."""
    try:
        for stale in root.glob("precis-tts-*"):
            if (
                stale.name == own_unit
                or stale.name.endswith("-docker")
                or not stale.is_dir()
            ):
                continue
            try:
                if time.time() - stale.stat().st_mtime <= deadline_s:
                    continue
                with (stale / "render.lock").open("ab") as lock:
                    import fcntl

                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue  # a live caller is mid-render on it
                    if _scope_active(stale.name, run):
                        continue
                    shutil.rmtree(stale, ignore_errors=True)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                log.debug("tts: abandoned-scope sweep skipped %s", stale, exc_info=True)
                continue  # one bad dir must not sink the rest of the sweep
    except Exception:
        log.debug("tts: abandoned-scope sweep failed", exc_info=True)


def _render_detached(
    segments: Sequence[Any],
    out_audio: Path,
    *,
    image: str,
    speed: float,
    container_cmd: str,
    scratch_dir: str | Path | None,
    deadline_s: float,
    run: Callable[..., Any],
    popen: Callable[..., Any],
) -> dict[str, Any]:
    """Serialize :func:`_render_detached_locked` per episode.

    Concurrent renders of one episode share the unit, inputs and out dir;
    without a lock both could see an inactive scope and overwrite the
    staged inputs or clear the output before the scope registers. The
    flock covers staging, launch, polling and collection (as the Docker
    path does), so the second caller adopts the first's finished product.
    Each call first sweeps other units' abandoned staging dirs.
    """
    unit = _detached_unit(out_audio)
    lock_dir = (
        Path(scratch_dir) / unit if scratch_dir else Path(tempfile.gettempdir()) / unit
    )
    lock_dir.mkdir(parents=True, exist_ok=True)
    _reclaim_abandoned_scopes(
        lock_dir.parent, own_unit=unit, deadline_s=deadline_s, run=run
    )
    with (lock_dir / "render.lock").open("ab") as lock:
        _flock_until(lock, time.monotonic() + deadline_s)
        return _render_detached_locked(
            segments,
            out_audio,
            image=image,
            speed=speed,
            container_cmd=container_cmd,
            scratch_dir=scratch_dir,
            deadline_s=deadline_s,
            run=run,
            popen=popen,
        )


def _render_detached_locked(
    segments: Sequence[Any],
    out_audio: Path,
    *,
    image: str,
    speed: float,
    container_cmd: str,
    scratch_dir: str | Path | None,
    deadline_s: float,
    run: Callable[..., Any],
    popen: Callable[..., Any],
) -> dict[str, Any]:
    """Launch the container under ``systemd-run --scope`` and poll for its
    completion (gr690199 B).

    The scope cgroup sits OUTSIDE ``precis-worker.service``'s, so a worker
    restart can no longer SIGTERM a ~10-minute render mid-flight. The
    container keeps rendering into a *stable* per-identity out dir and a
    shell wrapper records its exit code in ``exit.rc``. The next attempt
    (same unit, same dir) then:

    * finds the scope still ``active`` → waits for it to finish (never a
      twin launch), enforcing the *original* launch's deadline read from
      the ``launch.ts`` stamp — a restart must not hand a slow render a
      fresh 30 minutes;
    * finds it finished while the worker was down (``exit.rc`` = 0, a
      non-empty product, and the staged ``segments.json`` byte-identical
      to this render's) → **reuses** that product, no re-render;
    * otherwise launches fresh, first clearing the identity's ``out/`` and
      marker so no stale product can be published as this render's.

    Completion means the scope *exited* — the file merely appearing is not
    success (the encoder may still be writing it). Container output goes
    to ``render.log`` (a ``PIPE`` nobody drains could deadlock) and is
    tailed into :class:`ContainerRenderError` on failure.

    One re-render when the scope exits 0 (or dies unrecorded) without a
    product — the spec's "one re-render on a missing file"; a nonzero exit
    raises immediately, no retry storm. The wrapper also carries a
    ``timeout`` kill-switch at the deadline + ``_DETACHED_BACKSTOP_S``, so
    a render abandoned by every caller (worker down, the draft aged out of
    selection) still dies instead of hanging its scope forever.
    """
    unit = _detached_unit(out_audio)
    base = (
        Path(scratch_dir) / unit if scratch_dir else Path(tempfile.gettempdir()) / unit
    )
    indir, outdir = base / "in", base / "out"
    indir.mkdir(parents=True, exist_ok=True)
    outdir.mkdir(parents=True, exist_ok=True)
    payload = _segment_payload(segments, speed)
    marker = base / _EXIT_MARKER
    argv = _container_argv(container_cmd, indir, outdir, image)
    log_path = base / "render.log"
    scope_argv = [
        "systemd-run",
        "--scope",
        "--collect",
        f"--unit={unit}",
        f"--description=precis TTS render {out_audio.stem}",
        "sh",
        "-c",
        _WRAPPER,
        str(marker),
        str(int(deadline_s + _DETACHED_BACKSTOP_S)),
        *argv,
    ]
    stamp_path = base / _LAUNCH_STAMP
    launched = 0
    try:
        while True:
            deadline = time.monotonic() + deadline_s
            proc = None
            if _scope_active(unit, run):
                # A surviving scope from before a restart (or our own
                # relaunch): attach by polling — never start a twin. The
                # deadline stays the original launch's, read off the
                # stamp; an unstamped (pre-stamp) scope falls back to the
                # fresh clock.
                stamp = _launch_stamp(base)
                if stamp is not None:
                    deadline = min(
                        deadline,
                        time.monotonic() + max(0.0, stamp + deadline_s - time.time()),
                    )
                log.info("tts: scope %s already active — waiting on its end", unit)
            else:
                if (
                    not launched
                    and _same_payload(indir, payload)
                    and _read_exit(marker) == 0
                    and _valid_output(outdir) is not None
                ):
                    # Finished while the worker was down: confirmed complete
                    # (scope gone, exit 0, product present, same payload).
                    log.info("tts: reusing the completed render of %s", unit)
                    return _collect_result(outdir, out_audio)
                if launched:
                    log.warning(
                        "tts: scope %s ended with no output — re-rendering once",
                        unit,
                    )
                # A fresh launch owns this identity's out dir: clear any
                # stale product from a crashed or different previous run.
                marker.unlink(missing_ok=True)
                stamp_path.unlink(missing_ok=True)
                _stage_segments(segments, indir, speed)
                for stale in outdir.iterdir():
                    if stale.is_file() or stale.is_symlink():
                        stale.unlink()
                    else:
                        shutil.rmtree(stale, ignore_errors=True)
                stamp_path.write_text(f"{time.time():.3f}", encoding="utf-8")
                with open(log_path, "ab") as log_fh:
                    proc = popen(scope_argv, stdout=log_fh, stderr=subprocess.STDOUT)
                launched += 1
                log.info("tts: detached render launched as scope %s", unit)

            status, rc = _poll_detached(
                marker, unit=unit, proc=proc, run=run, deadline=deadline
            )
            if status == "deadline":
                _stop_scope(unit, run)
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait()
                raise RuntimeError(
                    f"precis-tts detached render {unit} produced no output "
                    f"within {deadline_s:.0f}s"
                )
            if not _same_payload(indir, payload):
                continue  # A surviving render used an earlier narration payload.
            if rc:
                raise ContainerRenderError(rc, _log_tail(log_path))
            if rc == 0 and _valid_output(outdir) is not None:
                return _collect_result(outdir, out_audio)
            # Exited 0 (or died unrecorded) with no usable product.
            if launched >= 2:
                raise RuntimeError(
                    f"precis-tts produced no out.mp3/out.m4a in {outdir}"
                )
    finally:
        if scratch_dir is None:
            # Keep the inode shared by existing and future flock callers.
            shutil.rmtree(indir, ignore_errors=True)
            shutil.rmtree(outdir, ignore_errors=True)
            marker.unlink(missing_ok=True)
            stamp_path.unlink(missing_ok=True)
            log_path.unlink(missing_ok=True)


def _render_docker_detached(
    segments: Sequence[Any],
    out_audio: Path,
    *,
    image: str,
    speed: float,
    container_cmd: str,
    scratch_dir: str | Path,
    deadline_s: float,
    run: Callable[..., Any],
) -> dict[str, Any]:
    """Let the Docker daemon own the render across worker restarts.

    Inputs are keyed by payload and image. A retry can collect the same
    container's completed output even if the launching worker disappeared.
    The deadline binds the launch, not this caller: an adopted container
    keeps the clock its ``StartedAt`` started (a restart must not hand a
    hung render a fresh 30 minutes), and each call first reaps *other*
    units' renders that outlived their launch deadline with no caller left
    to stop them — the abandoned case, e.g. the draft aged out of the
    48-hour selection window mid-render.
    """
    payload = _segment_payload(segments, speed)
    identity = hashlib.sha256(json.dumps([image, payload]).encode("utf-8")).hexdigest()
    label = "precis.tts.payload"
    name = f"{_detached_unit(out_audio)}-docker"
    base = Path(scratch_dir) / name
    indir, outdir = base / "in", base / "out"
    indir.mkdir(parents=True, exist_ok=True)

    def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return run(
            [container_cmd, *args],
            check=check,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )

    def state(which: str | None = None) -> dict[str, Any] | None:
        res = docker(
            "container", "inspect", "--format", "{{json .}}", which or name, check=False
        )
        if res.returncode:
            if "No such container" in res.stderr or "No such object" in res.stderr:
                return None
            raise ContainerRenderError(res.returncode, res.stderr)
        return dict(json.loads(res.stdout))

    def reclaim_abandoned() -> None:
        """Reap this daemon's renders nobody will ever come back for:
        a labelled container past ITS launch deadline, plus the scratch
        dirs of containers already gone. Best-effort — a sweep failure
        must not fail the real render."""
        try:
            res = docker(
                "ps",
                "-a",
                "--filter",
                f"label={label}",
                "--format",
                "{{.Names}}",
                check=False,
            )
            if res.returncode:
                return
            live: set[str] = set()
            for other in res.stdout.split():
                if other == name:
                    # Ours is handled in the poll loop below, where a
                    # breached launch deadline raises instead of silently
                    # relaunching.
                    continue
                st = state(other)
                if st is None:
                    continue
                live.add(other)
                status = str((st.get("State") or {}).get("Status") or "")
                if status in {"created", "running", "restarting"}:
                    stamp = _container_state_ts(st, "StartedAt")
                else:
                    stamp = _container_state_ts(
                        st, "FinishedAt"
                    ) or _container_state_ts(st, "StartedAt")
                if stamp is not None and time.time() > stamp + deadline_s:
                    docker("rm", "-f", other, check=False)
                    shutil.rmtree(Path(scratch_dir) / other, ignore_errors=True)
            for orphan in Path(scratch_dir).glob("precis-tts-*-docker"):
                if orphan.name in live or orphan.name == name or not orphan.is_dir():
                    continue
                try:
                    if time.time() - orphan.stat().st_mtime > deadline_s:
                        shutil.rmtree(orphan, ignore_errors=True)
                except OSError:
                    pass
        except Exception:
            log.debug("tts: abandoned-render sweep failed", exc_info=True)

    reclaim_abandoned()
    deadline = time.monotonic() + deadline_s
    with (base / "render.lock").open("ab") as lock:
        _flock_until(lock, deadline)
        current = state()
        launched = 0
        while True:
            if current is None:
                if launched >= 2:
                    break
                if time.monotonic() >= deadline:
                    break
                if outdir.exists():
                    shutil.rmtree(outdir)
                outdir.mkdir()
                _stage_segments(segments, indir, speed)
                argv = _container_argv(container_cmd, indir, outdir, image)
                docker(
                    "run",
                    "--detach",
                    "--name",
                    name,
                    "--label",
                    f"{label}={identity}",
                    *argv[3:],
                )
                launched += 1
                current = state()
            while current and current["State"]["Status"] in {
                "created",
                "running",
                "restarting",
            }:
                # The clock belongs to the launch, not this caller: an
                # adopted render keeps the deadline its StartedAt started.
                ends = deadline
                started = _container_state_ts(current, "StartedAt")
                if started is not None:
                    ends = min(
                        ends,
                        time.monotonic() + max(0.0, started + deadline_s - time.time()),
                    )
                if time.monotonic() >= ends:
                    docker("rm", "-f", name)
                    raise RuntimeError(
                        f"precis-tts render {name} exceeded {deadline_s:.0f}s"
                    )
                time.sleep(min(_DETACHED_POLL_S, max(0, ends - time.monotonic())))
                current = state()
            if current:
                labels = current["Config"]["Labels"] or {}
                matches = labels.get(label) == identity and _same_payload(
                    indir, payload
                )
                rc = int(current["State"]["ExitCode"])
                if matches and (rc or current["State"]["Status"] != "exited"):
                    logs = docker("logs", "--tail", "20", name, check=False)
                    docker("rm", "-f", name)
                    raise ContainerRenderError(rc, (logs.stderr or logs.stdout)[-2000:])
                if matches and _valid_output(outdir) is not None:
                    result = _collect_result(outdir, out_audio)
                    docker("rm", name)
                    shutil.rmtree(outdir)
                    return result
                docker("rm", name)
            current = None
    raise RuntimeError(f"precis-tts produced no usable audio for {name}")


def render_via_container(
    segments: Sequence[Any],
    out_audio: str | Path,
    *,
    image: str,
    speed: float = 1.0,
    container_cmd: str = "podman",
    scratch_dir: str | Path | None = None,
    timeout: float | None = 600,
    detach: bool | None = None,
    deadline_s: float = _DETACHED_DEADLINE_S,
    run: Callable[..., Any] = subprocess.run,
    popen: Callable[..., Any] = subprocess.Popen,
    probe: Callable[[], bool] = _scope_launch_probe,
) -> dict[str, Any]:
    """Render ``segments`` to ``out_audio`` via a one-shot ``podman run`` of the
    precis-tts image. Stages ``segments.json`` in a scratch ``in/`` dir, mounts it
    read-only + an ``out/`` dir, and copies the produced audio (``out.mp3``, or
    ``out.m4a`` from an older image) to ``out_audio`` — rewriting the suffix to
    match what the image actually produced, and returning that real path under
    ``audio_path``. ``run`` is injectable for tests. ``timeout`` bounds the
    container (a hung render — e.g. a stalled model/dict fetch — must not block
    the worker tick forever; on expiry ``subprocess.TimeoutExpired`` propagates
    and the caller backs the job off). Raises on a non-zero run or missing
    output. Each segment's own ``gap_after`` (a content/markup property, not a
    synth knob) rides along in the payload so the stitch — which runs *inside*
    the container — can honour a per-segment silence override; there is no
    top-level scalar pause any more (an older, un-rebuilt image just sees
    ``gap_after: null`` and keeps its own kind-based default).

    ``detach`` (gr690199 B) runs the container under a ``systemd-run --scope``
    unit that survives a worker restart, polling the out dir for up to
    ``deadline_s`` (the spec's 30 minutes) — see :func:`_render_detached`.
    The deadline binds the launch: an attempt that adopts a surviving
    render enforces the original launch's clock (the ``launch.ts`` stamp /
    the container's ``StartedAt``), and renders nobody ever polls again —
    the worker restarted and the draft aged out — are killed by the
    wrapper's ``timeout`` backstop or the Docker sweep in
    :func:`_render_docker_detached`. Docker with a configured scratch
    directory uses the daemon for
    detachment on Linux and macOS. Other runtimes default to a systemd
    scope when systemd-run is installed and the container runner is not
    injected. A failed scope probe raises. The probe is injectable for tests."""
    detach_requested = detach
    if detach_requested is None:
        detach_requested = os.environ.get(_DETACH_ENV, "1").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
    if (
        detach_requested
        and sys.platform in ("darwin", "linux")
        and scratch_dir
        and Path(container_cmd).name == "docker"
        and (detach is True or run is subprocess.run)
    ):
        return _render_docker_detached(
            segments,
            Path(out_audio),
            image=image,
            speed=speed,
            container_cmd=container_cmd,
            scratch_dir=scratch_dir,
            deadline_s=deadline_s,
            run=run,
        )
    if _detach_enabled(detach, run, probe):
        return _render_detached(
            segments,
            Path(out_audio),
            image=image,
            speed=speed,
            container_cmd=container_cmd,
            scratch_dir=scratch_dir,
            deadline_s=deadline_s,
            run=run,
            popen=popen,
        )
    base = (
        Path(scratch_dir)
        if scratch_dir
        else Path(tempfile.mkdtemp(prefix="precis-tts-"))
    )
    indir, outdir = base / "in", base / "out"
    indir.mkdir(parents=True, exist_ok=True)
    outdir.mkdir(parents=True, exist_ok=True)
    _stage_segments(segments, indir, speed)
    argv = _container_argv(container_cmd, indir, outdir, image)
    try:
        try:
            run(
                argv,
                check=True,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.CalledProcessError as exc:
            # Capture what the container printed — without this the daemon
            # log only ever shows "exit status 1" and the real traceback is
            # stranded inside the (already-removed, --rm) container.
            stderr = (getattr(exc, "stderr", "") or "")[-2000:]
            if not stderr:
                stderr = (getattr(exc, "stdout", "") or "")[-2000:]
            raise ContainerRenderError(exc.returncode, stderr) from exc
        # Prefer the mp3 the current image writes; fall back to an m4a from an
        # older, un-rebuilt image so a code deploy never dark-holes episodes.
        return _collect_result(outdir, out_audio)
    finally:
        if scratch_dir is None:
            shutil.rmtree(base, ignore_errors=True)


def render_episode(
    segments: Sequence[Any],
    out_audio: str | Path,
    *,
    image: str | None = None,
    synth: Any | None = None,
    speed: float = 1.0,
    scratch_dir: str | Path | None = None,
    container_cmd: str = "podman",
    timeout: float | None = 600,
    detach: bool | None = None,
    deadline_s: float = _DETACHED_DEADLINE_S,
    encode: Callable[[Path, Path], None] = encode_mp3,
    run: Callable[..., Any] = subprocess.run,
    popen: Callable[..., Any] = subprocess.Popen,
    probe: Callable[[], bool] = _scope_launch_probe,
) -> dict[str, Any]:
    """Render ``segments`` to ``out_audio`` (an mp3), container-first.

    ``image`` set → container path (worker, no ``[tts]`` needed). Else ``synth``
    given → in-process ``synthesize_text`` + ``encode`` (WAV→mp3). Neither → a
    ``RuntimeError`` (no backend). ``encode`` is injectable so a test can skip
    ffmpeg. The returned ``audio_path`` is the file actually written — publish
    that, not the requested path (the container path may have produced m4a).
    Inter-segment silence is a per-segment ``NarrationSegment.gap_after``
    (a content property, not a synth knob) — this driver carries no scalar
    pause of its own; it just forwards ``segments`` unchanged to whichever
    backend stitches."""
    out = Path(out_audio)
    out.parent.mkdir(parents=True, exist_ok=True)
    if image:
        return render_via_container(
            segments,
            out,
            image=image,
            speed=speed,
            container_cmd=container_cmd,
            scratch_dir=scratch_dir,
            timeout=timeout,
            detach=detach,
            deadline_s=deadline_s,
            run=run,
            popen=popen,
            probe=probe,
        )
    if synth is None:
        raise RuntimeError(
            "no TTS backend: set PRECIS_TTS_IMAGE (container) or pass a synth"
        )
    from precis.export.audio import synthesize_text

    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "narration.wav"
        res = synthesize_text(segments, wav, synth=synth)
        encode(wav, out)
    return {
        "segments": res.segments,
        "duration_s": res.duration_s,
        "audio_path": str(out),
    }


__all__ = [
    "SIGNAL_KILL_RETURNCODES",
    "ContainerRenderError",
    "render_episode",
    "render_via_container",
]
