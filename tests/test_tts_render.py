"""The TTS render driver — container staging + backend dispatch. The container
path is pure (fake podman), so it runs without a TTS toolchain."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from precis.draft.narrate import NarrationSegment
from precis.tts.render import ContainerRenderError, render_episode, render_via_container


def _mount_src(cmd, suffix):
    """Host side of the `-v <host><suffix>` bind-mount arg. removesuffix,
    not split(':') — a Windows host path carries its own drive-letter colon
    ("C:\\...\\tmp:/work/out"), which a first-colon split would truncate to
    the bare drive letter."""
    return next(Path(a.removesuffix(suffix)) for a in cmd if a.endswith(suffix))


_SEGS = [
    NarrationSegment("Hello.", "af_heart", "en-us", "para"),
    NarrationSegment("你好", "zf_xiaoxiao", "cmn", "para"),
]

_SEGS_WITH_GAP = [
    NarrationSegment("Hello.", "af_heart", "en-us", "para", gap_after=1.5),
    NarrationSegment("你好", "zf_xiaoxiao", "cmn", "para"),
]


def _fake_podman(cmd, **kwargs):
    # find the -v <outdir>:/work/out mount, drop a render there
    outdir = _mount_src(cmd, ":/work/out")
    indir = _mount_src(cmd, ":/work/in:ro")
    # the worker staged the voice-score for the container to read
    payload = json.loads((indir / "segments.json").read_text(encoding="utf-8"))
    assert [s["lang"] for s in payload["segments"]] == ["en-us", "cmn"]
    (outdir / "out.mp3").write_bytes(b"mp3-bytes")
    (outdir / "result.json").write_text(
        json.dumps({"segments": 2, "duration_s": 3.2}), encoding="utf-8"
    )


def test_render_via_container_stages_runs_and_copies(tmp_path):
    out = tmp_path / "ep.mp3"
    result = render_via_container(_SEGS, out, image="precis-tts:test", run=_fake_podman)
    assert out.read_bytes() == b"mp3-bytes"
    assert result == {"segments": 2, "duration_s": 3.2, "audio_path": str(out)}


def test_render_via_container_tolerates_legacy_m4a_image(tmp_path):
    # An older, un-rebuilt precis-tts image still writes out.m4a. The read-back
    # must publish it as m4a (matching bytes/mime) rather than dark-holing it.
    def _old_image(cmd, **kw):
        outdir = _mount_src(cmd, ":/work/out")
        (outdir / "out.m4a").write_bytes(b"m4a-bytes")

    out = tmp_path / "ep.mp3"  # caller asked for mp3
    result = render_via_container(_SEGS, out, image="x", run=_old_image)
    written = Path(result["audio_path"])
    assert written == tmp_path / "ep.m4a"  # suffix follows what was produced
    assert written.read_bytes() == b"m4a-bytes"
    assert not out.exists()


def test_render_episode_dispatches_to_container(tmp_path):
    out = tmp_path / "ep.mp3"
    result = render_episode(_SEGS, out, image="precis-tts:test", run=_fake_podman)
    assert out.is_file() and result["segments"] == 2
    assert result["audio_path"] == str(out)


def test_render_via_container_serializes_gap_after_per_segment(tmp_path):
    captured_payload = {}

    def _capture_podman(cmd, **kwargs):
        indir = _mount_src(cmd, ":/work/in:ro")
        outdir = _mount_src(cmd, ":/work/out")
        captured_payload.update(
            json.loads((indir / "segments.json").read_text(encoding="utf-8"))
        )
        (outdir / "out.mp3").write_bytes(b"mp3-bytes")

    render_via_container(
        _SEGS_WITH_GAP,
        tmp_path / "ep.mp3",
        image="precis-tts:test",
        run=_capture_podman,
    )
    assert "pause_s" not in captured_payload  # no top-level scalar pause any more
    segs = captured_payload["segments"]
    assert segs[0]["gap_after"] == 1.5
    assert segs[1]["gap_after"] is None


def test_render_episode_forwards_gap_after_to_container(tmp_path):
    captured = {}

    def _run(cmd, **kw):
        indir = _mount_src(cmd, ":/work/in:ro")
        outdir = _mount_src(cmd, ":/work/out")
        captured.update(
            json.loads((indir / "segments.json").read_text(encoding="utf-8"))
        )
        (outdir / "out.mp3").write_bytes(b"mp3-bytes")

    render_episode(_SEGS_WITH_GAP, tmp_path / "ep.mp3", image="x", run=_run)
    assert "pause_s" not in captured
    assert captured["segments"][0]["gap_after"] == 1.5


def test_render_via_container_bounds_the_run_with_a_timeout(tmp_path):
    captured = {}

    def _run(cmd, **kw):
        captured.update(kw)
        outdir = _mount_src(cmd, ":/work/out")
        (outdir / "out.mp3").write_bytes(b"x")

    render_via_container(_SEGS, tmp_path / "e.mp3", image="x", timeout=42, run=_run)
    assert captured.get("timeout") == 42  # a hung render can't block forever


def test_render_episode_no_backend_raises(tmp_path):
    with pytest.raises(RuntimeError, match="no TTS backend"):
        render_episode(_SEGS, tmp_path / "ep.mp3")


def test_render_via_container_includes_stderr_tail_on_failure(tmp_path):
    # A container failure must surface the real traceback, not just "exit
    # status 1" — the process log otherwise strands it inside the (--rm'd)
    # container.
    def _boom(cmd, **kw):
        raise subprocess.CalledProcessError(
            1, cmd, output="stdout noise", stderr="x" * 3000 + "TAIL MARKER"
        )

    with pytest.raises(RuntimeError) as excinfo:
        render_via_container(_SEGS, tmp_path / "ep.mp3", image="x", run=_boom)
    msg = str(excinfo.value)
    assert "TAIL MARKER" in msg  # the tail, not the head, of stderr is kept
    assert "1" in msg  # return code


def test_render_via_container_raises_container_render_error_with_returncode(tmp_path):
    # gr204287: the raised error must be the typed ContainerRenderError (not a
    # bare RuntimeError) with .returncode threaded through, so a caller (e.g.
    # cast_audio) can tell a killed container (143) apart from a real failure.
    def _boom(cmd, **kw):
        raise subprocess.CalledProcessError(143, cmd, output="", stderr="killed")

    with pytest.raises(ContainerRenderError) as excinfo:
        render_via_container(_SEGS, tmp_path / "ep.mp3", image="x", run=_boom)
    assert excinfo.value.returncode == 143
    assert "143" in str(excinfo.value)


def test_render_via_container_falls_back_to_stdout_when_stderr_empty(tmp_path):
    def _boom(cmd, **kw):
        raise subprocess.CalledProcessError(
            1, cmd, output="stdout tail here", stderr=""
        )

    with pytest.raises(RuntimeError, match="stdout tail here"):
        render_via_container(_SEGS, tmp_path / "ep.mp3", image="x", run=_boom)


def test_render_via_container_missing_output_raises(tmp_path):
    def _noop(cmd, **kw):  # container "succeeds" but writes nothing
        return None

    with pytest.raises(RuntimeError, match="no out.mp3"):
        render_via_container(_SEGS, tmp_path / "ep.mp3", image="x", run=_noop)


def test_render_episode_in_process(tmp_path):
    # in-process path needs numpy/soundfile (the [tts] extra); skip where absent.
    pytest.importorskip("numpy")
    pytest.importorskip("soundfile")
    import numpy as np

    class _FakeSynth:
        def synthesize(self, text, *, voice, lang):
            return np.zeros(2400, dtype=np.float32), 24000

    def _fake_encode(wav, out):
        import shutil

        shutil.copyfile(wav, out)

    out = tmp_path / "ep.m4a"
    result = render_episode(_SEGS, out, synth=_FakeSynth(), encode=_fake_encode)
    assert out.is_file() and result["segments"] == 2


# ── gr690199 B: the detached systemd-scope render ─────────────────────────
#
# ``detach=True`` forces the scope path; ``popen`` fakes ``systemd-run`` and
# ``run`` fakes the ``systemctl is-active`` probes. Both are pure.


class _ScopeProc:
    """A fake ``systemd-run --scope`` child — ``poll()`` answers ``rc`` and,
    when ``produce`` is set, drops the container's output into the out dir
    the first time it is polled."""

    def __init__(self, argv, produce=True, rc=0):
        self.argv = argv
        self.rc = rc
        self._produce = produce
        self._done = False
        self.killed = False

    def _outdir(self):
        return next(
            Path(a.removesuffix(":/work/out"))
            for a in self.argv
            if a.endswith(":/work/out")
        )

    def poll(self):
        if self._done:
            return self.rc
        if self._produce:
            outdir = self._outdir()
            (outdir / "out.mp3").write_bytes(b"mp3-bytes")
            (outdir / "result.json").write_text(
                json.dumps({"segments": 2, "duration_s": 3.2}),
                encoding="utf-8",
            )
        # The shell wrapper's exit marker (the adopt-after-restart signal).
        (self._outdir().parent / "exit.rc").write_text(str(self.rc), encoding="utf-8")
        self._done = True
        return self.rc

    def wait(self):
        return self.rc

    def kill(self):
        self.killed = True


def _inactive_run(cmd, **kw):
    """``systemctl is-active`` answers 'not active' (rc 3)."""
    from types import SimpleNamespace

    return SimpleNamespace(returncode=3)


def test_detached_render_launches_a_scope_and_collects(tmp_path):
    procs: list[_ScopeProc] = []

    def _popen(argv, **kw):
        proc = _ScopeProc(argv)
        procs.append(proc)
        return proc

    out = tmp_path / "ep.mp3"
    result = render_via_container(
        _SEGS,
        out,
        image="precis-tts:test",
        detach=True,
        run=_inactive_run,
        popen=_popen,
    )

    assert len(procs) == 1
    argv = procs[0].argv
    assert argv[:4] == ["systemd-run", "--scope", "--collect", "--unit=precis-tts-ep"]
    assert "podman" in argv  # the container command rides inside the scope
    # The wrapper's unattended kill-switch: deadline + grace, passed as $1
    # right after the exit-marker path — a render nobody ever polls again
    # still dies instead of hanging its scope forever.
    import precis.tts.render as render_mod

    mark = next(i for i, a in enumerate(argv) if a.endswith("exit.rc"))
    assert argv[mark + 1] == str(
        int(render_mod._DETACHED_DEADLINE_S + render_mod._DETACHED_BACKSTOP_S)
    )
    assert out.read_bytes() == b"mp3-bytes"
    assert result["audio_path"] == str(out)
    assert result["duration_s"] == 3.2


def test_detached_render_adopts_a_surviving_scope(tmp_path):
    """The worker-restart case (gr690199 B): the scope is already active and
    its output is already on disk — the retry waits on it and never
    relaunches."""

    calls = {"n": 0}

    def _run(cmd, **kw):
        from types import SimpleNamespace

        calls["n"] += 1
        # First is-active: the scope survived → active. After the file is
        # found, the exit-grace probe sees it gone.
        return SimpleNamespace(returncode=0 if calls["n"] == 1 else 3)

    out = tmp_path / "ep.mp3"
    # Pre-stage the surviving scope's out dir + product. Staging is per
    # render identity: <scratch>/<unit>/ — the scratch ROOT is passed, the
    # unit names its own subdir.
    unit_out = tmp_path / "precis-tts-ep" / "out"
    from precis.tts.render import _stage_segments

    indir = unit_out.parent / "in"
    indir.mkdir(parents=True)
    _stage_segments(_SEGS, indir, 1.0)
    unit_out.mkdir(parents=True)
    (unit_out / "out.mp3").write_bytes(b"survived")
    (unit_out.parent / "exit.rc").write_text(
        "0", encoding="utf-8"
    )  # the scope finished cleanly

    popped = []

    def _popen(argv, **kw):
        popped.append(argv)
        return _ScopeProc(argv)

    result = render_via_container(
        _SEGS,
        out,
        image="x",
        detach=True,
        scratch_dir=tmp_path,
        run=_run,
        popen=_popen,
    )

    assert popped == []  # adopted — no twin launch
    assert out.read_bytes() == b"survived"
    assert result["audio_path"] == str(out)


def test_detached_render_stages_under_its_own_identity(tmp_path):
    """Two episodes under ONE PRECIS_TTS_SCRATCH root must not share in/,
    out/ or render.log: each unit gets its own subdir, a fresh launch wipes
    its own out/ first (a crashed previous run's product can never be
    adopted as this render's), and the other episode's files are untouched."""
    procs: list[_ScopeProc] = []

    def _popen(argv, **kw):
        proc = _ScopeProc(argv)
        procs.append(proc)
        return proc

    # A stale product from a crashed previous run of episode two.
    stale_out = tmp_path / "precis-tts-ep2" / "out"
    stale_out.mkdir(parents=True)
    (stale_out / "out.mp3").write_bytes(b"STALE-ep1")

    out1 = tmp_path / "ep1.mp3"
    result1 = render_via_container(
        _SEGS,
        out1,
        image="x",
        detach=True,
        scratch_dir=tmp_path,
        run=_inactive_run,
        popen=_popen,
    )
    out2 = tmp_path / "ep2.mp3"
    result2 = render_via_container(
        _SEGS,
        out2,
        image="x",
        detach=True,
        scratch_dir=tmp_path,
        run=_inactive_run,
        popen=_popen,
    )

    # Each render published ITS OWN bytes — the stale file was wiped, not
    # adopted, and episode one's product was not visible to episode two.
    assert result1["audio_path"] == str(out1)
    assert result2["audio_path"] == str(out2)
    assert out2.read_bytes() == b"mp3-bytes"
    # Staging dirs are per-identity: separate in/, out/ and logs.
    unit1 = tmp_path / "precis-tts-ep1"
    unit2 = tmp_path / "precis-tts-ep2"
    assert (unit1 / "in" / "segments.json").is_file()
    assert (unit2 / "in" / "segments.json").is_file()
    assert (unit1 / "out" / "out.mp3").is_file()
    assert (unit2 / "render.log").is_file()
    # The two scopes mounted different in/out dirs.
    argv1 = " ".join(procs[0].argv)
    argv2 = " ".join(procs[1].argv)
    assert "precis-tts-ep1/in:/work/in" in argv1
    assert "precis-tts-ep2/in:/work/in" in argv2


def test_auto_detach_verifies_the_scope_launch(monkeypatch):
    """An installed but unauthorized systemd path fails visibly."""
    import precis.tts.render as render_mod

    monkeypatch.delenv(render_mod._DETACH_ENV, raising=False)
    # No systemd-run on PATH at all → off.
    monkeypatch.setattr(render_mod.shutil, "which", lambda _bin: None)
    assert render_mod._detach_enabled(None, subprocess.run, lambda: True) is False
    # A denied scope should surface a configuration error.
    monkeypatch.setattr(render_mod.shutil, "which", lambda bin: "/usr/bin/systemd-run")
    with pytest.raises(RuntimeError, match="cannot start a systemd scope"):
        render_mod._detach_enabled(None, subprocess.run, lambda: False)
    # Binary present and a scope actually launches → on.
    assert render_mod._detach_enabled(None, subprocess.run, lambda: True) is True
    # An injected (faked) container run never auto-detaches — unchanged.
    assert render_mod._detach_enabled(None, lambda *a, **k: None, lambda: True) is False


def test_detached_render_rerenders_once_on_missing_output(tmp_path):
    """Scope exits cleanly but writes nothing → exactly one re-render
    (the spec's "one re-render on a missing file"); the second scope
    delivers."""
    procs: list[_ScopeProc] = []

    def _popen(argv, **kw):
        # First scope "runs" but produces no file; the second does.
        proc = _ScopeProc(argv, produce=(len(procs) >= 1))
        procs.append(proc)
        return proc

    out = tmp_path / "ep.mp3"
    result = render_via_container(
        _SEGS,
        out,
        image="x",
        detach=True,
        run=_inactive_run,
        popen=_popen,
        deadline_s=60,
    )
    assert len(procs) == 2
    assert out.read_bytes() == b"mp3-bytes"


def test_detached_render_gives_up_after_one_rerender(tmp_path):
    procs: list[_ScopeProc] = []

    def _popen(argv, **kw):
        proc = _ScopeProc(argv, produce=False)  # never writes output
        procs.append(proc)
        return proc

    with pytest.raises(RuntimeError, match="no out.mp3"):
        render_via_container(
            _SEGS,
            tmp_path / "ep.mp3",
            image="x",
            detach=True,
            run=_inactive_run,
            popen=_popen,
            deadline_s=60,
        )
    assert len(procs) == 2  # launch + the single re-render — no storm


def test_detached_render_raises_on_nonzero_scope_exit(tmp_path):
    procs: list[_ScopeProc] = []

    def _popen(argv, **kw):
        proc = _ScopeProc(argv, produce=False, rc=137)
        procs.append(proc)
        return proc

    with pytest.raises(ContainerRenderError) as excinfo:
        render_via_container(
            _SEGS,
            tmp_path / "ep.mp3",
            image="x",
            detach=True,
            run=_inactive_run,
            popen=_popen,
        )
    assert excinfo.value.returncode == 137
    assert len(procs) == 1  # nonzero exit → no re-render


def test_detached_render_deadline_stops_the_scope(tmp_path):
    """A render that never produces output hits the 30-minute deadline and
    the scope is stopped rather than polled forever."""
    stopped = []

    def _run(cmd, **kw):
        from types import SimpleNamespace

        if cmd[0] == "systemctl" and cmd[1] == "stop":
            stopped.append(cmd[-1])
        return SimpleNamespace(returncode=3)  # never "active"

    hanging = []

    class _Hang(_ScopeProc):
        def poll(self):
            return None  # never exits

    def _popen(argv, **kw):
        proc = _Hang(argv, produce=False)
        hanging.append(proc)
        return proc

    with pytest.raises(RuntimeError, match="produced no output"):
        render_via_container(
            _SEGS,
            tmp_path / "ep.mp3",
            image="x",
            detach=True,
            run=_run,
            popen=_popen,
            deadline_s=0,  # deadline already past on first poll
        )
    assert stopped == ["precis-tts-ep.scope"]
    assert hanging[0].killed


def _stage_finished(tmp_path, *, rc="0", segs=_SEGS):
    """A previous attempt's identity dir: staged payload + a product."""
    from precis.tts.render import _stage_segments

    base = tmp_path / "precis-tts-ep"
    (base / "in").mkdir(parents=True)
    (base / "out").mkdir()
    _stage_segments(segs, base / "in", 1.0)
    (base / "out" / "out.mp3").write_bytes(b"finished-while-down")
    (base / "exit.rc").write_text(rc, encoding="utf-8")


def test_detached_render_reuses_a_render_finished_while_worker_down(tmp_path):
    """Scope gone, exit 0, product present, same payload → confirmed
    complete: copy it, never wipe and re-render."""
    _stage_finished(tmp_path)
    popped = []
    out = tmp_path / "ep.mp3"
    render_via_container(
        _SEGS,
        out,
        image="x",
        speed=1.0,
        detach=True,
        scratch_dir=tmp_path,
        run=_inactive_run,
        popen=lambda argv, **kw: popped.append(argv),
    )
    assert popped == []
    assert out.read_bytes() == b"finished-while-down"


def test_detached_render_does_not_reuse_a_failed_or_foreign_product(tmp_path):
    """A nonzero recorded exit, or a payload that differs from this
    render's, is not trusted: the identity is wiped and re-rendered."""
    _stage_finished(tmp_path, rc="1")
    procs: list[_ScopeProc] = []

    def _popen(argv, **kw):
        procs.append(_ScopeProc(argv))
        return procs[-1]

    out = tmp_path / "ep.mp3"
    render_via_container(
        _SEGS,
        out,
        image="x",
        speed=1.0,
        detach=True,
        scratch_dir=tmp_path,
        run=_inactive_run,
        popen=_popen,
    )
    assert len(procs) == 1
    assert out.read_bytes() == b"mp3-bytes"


def test_adopted_scope_enforces_the_original_launch_deadline(tmp_path):
    """The deadline belongs to the LAUNCH, not the adopting call: a scope
    whose launch.ts stamp is 45 minutes old is already past the 30-minute
    cap — stop it and raise, never grant a fresh 30 minutes."""
    import time
    from types import SimpleNamespace

    unit = tmp_path / "precis-tts-ep"
    (unit / "out").mkdir(parents=True)
    (unit / "launch.ts").write_text(f"{time.time() - 45 * 60:.3f}", encoding="utf-8")
    stopped = []

    def _run(cmd, **kw):
        if cmd[:2] == ["systemctl", "stop"]:
            stopped.append(cmd[-1])
        return SimpleNamespace(returncode=0)  # scope still "active"

    out = tmp_path / "ep.mp3"
    with pytest.raises(RuntimeError, match="produced no output"):
        render_via_container(
            _SEGS,
            out,
            image="x",
            detach=True,
            scratch_dir=tmp_path,
            run=_run,
            popen=lambda argv, **kw: None,
        )
    assert stopped == ["precis-tts-ep.scope"]
    assert not out.exists()


def test_adopted_scope_with_a_fresh_stamp_collects_normally(tmp_path):
    """A stamp inside its deadline changes nothing — the surviving render
    is still waited on and its product adopted (never a twin launch)."""
    import time
    from types import SimpleNamespace

    calls = {"n": 0}

    def _run(cmd, **kw):
        calls["n"] += 1
        # First is-active: the scope survived → active; the exit-grace
        # probe then sees it gone.
        return SimpleNamespace(returncode=0 if calls["n"] == 1 else 3)

    unit = tmp_path / "precis-tts-ep"
    indir = unit / "in"
    indir.mkdir(parents=True)
    from precis.tts.render import _stage_segments

    _stage_segments(_SEGS, indir, 1.0)
    (unit / "out").mkdir()
    (unit / "out" / "out.mp3").write_bytes(b"survived")
    (unit / "exit.rc").write_text("0", encoding="utf-8")
    (unit / "launch.ts").write_text(f"{time.time():.3f}", encoding="utf-8")

    popped = []
    out = tmp_path / "ep.mp3"
    result = render_via_container(
        _SEGS,
        out,
        image="x",
        detach=True,
        scratch_dir=tmp_path,
        run=_run,
        popen=lambda argv, **kw: popped.append(argv),
    )
    assert popped == []  # adopted — no twin launch
    assert out.read_bytes() == b"survived"
    assert result["audio_path"] == str(out)


def test_detached_render_sweeps_abandoned_scope_dirs(tmp_path):
    """A staging dir outliving the deadline with no live scope and no lock
    holder is reaped; one whose scope is still active is left alone."""
    import os
    import time
    from types import SimpleNamespace

    old_dir = tmp_path / "precis-tts-old"
    old_dir.mkdir()
    live_dir = tmp_path / "precis-tts-live"
    live_dir.mkdir()
    ts = time.time() - 4000
    for d in (old_dir, live_dir):
        os.utime(d, (ts, ts))

    def _run(cmd, **kw):
        # is-active: only the "live" unit's scope still runs.
        return SimpleNamespace(returncode=0 if "precis-tts-live" in cmd[-1] else 3)

    out = tmp_path / "ep.mp3"
    render_via_container(
        _SEGS,
        out,
        image="x",
        detach=True,
        scratch_dir=tmp_path,
        run=_run,
        popen=lambda argv, **kw: _ScopeProc(argv),
    )
    assert not old_dir.exists()
    assert live_dir.is_dir()


def test_adopted_scope_file_appearance_is_not_completion(tmp_path):
    """The output file existing while the scope is still running (the
    encoder mid-write) must not be copied — completion is the scope's
    exit, so this waits out the deadline instead."""
    unit = tmp_path / "precis-tts-ep"
    (unit / "out").mkdir(parents=True)
    (unit / "out" / "out.mp3").write_bytes(b"half-writ")

    def _active(cmd, **kw):
        from types import SimpleNamespace

        return SimpleNamespace(returncode=0)  # scope still running

    out = tmp_path / "ep.mp3"
    with pytest.raises(RuntimeError, match="produced no output"):
        render_via_container(
            _SEGS,
            out,
            image="x",
            detach=True,
            scratch_dir=tmp_path,
            run=_active,
            popen=lambda argv, **kw: None,
            deadline_s=0,
        )
    assert not out.exists()


def test_active_scope_with_changed_payload_is_not_reused(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from typing import Any

    _stage_finished(tmp_path)
    basedir = tmp_path / "precis-tts-ep"
    staged = basedir / "in" / "segments.json"
    previous = staged.read_bytes()
    (basedir / "exit.rc").unlink()
    calls = 0

    def run(argv: list[str], **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls <= 2:
            assert staged.read_bytes() == previous
        if calls == 2:
            (basedir / "exit.rc").write_text("0", encoding="utf-8")
        return SimpleNamespace(returncode=0 if calls == 1 else 3)

    out = tmp_path / "ep.mp3"
    render_via_container(
        _SEGS_WITH_GAP,
        out,
        image="x",
        scratch_dir=tmp_path,
        detach=True,
        run=run,
        popen=lambda argv, **kwargs: _ScopeProc(argv),
    )
    assert staged.read_bytes() != previous
    assert out.read_bytes() == b"mp3-bytes"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_detached_docker_adopts_matching_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    from typing import Any

    from precis.tts import render

    monkeypatch.setattr(render.sys, "platform", platform)
    calls: list[list[str]] = []
    running = False
    launched = False
    label = ""

    def docker(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal launched, running, label
        calls.append(argv)
        if argv[1:3] == ["container", "inspect"]:
            if not launched:
                return subprocess.CompletedProcess(argv, 1, "", "No such container")
            inspection = {
                "State": {"Status": "running" if running else "exited", "ExitCode": 0},
                "Config": {"Labels": {"precis.tts.payload": label}},
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(inspection), "")
        if argv[1] == "run":
            _fake_podman(argv)
            label = argv[argv.index("--label") + 1].split("=", 1)[1]
            launched = True
            running = True
            raise InterruptedError("worker exited after Docker accepted the render")
        assert argv[1] == "rm"
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(render.subprocess, "run", docker)
    out = tmp_path / "ep.mp3"

    def render_fixture() -> None:
        render_via_container(
            _SEGS,
            out,
            image="precis-tts:test",
            scratch_dir=tmp_path,
            container_cmd="/opt/homebrew/bin/docker",
            run=docker,
        )

    with pytest.raises(InterruptedError):
        render_fixture()
    running = False
    render_fixture()
    assert sum(argv[1] == "run" for argv in calls) == 1
    assert out.read_bytes() == b"mp3-bytes"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only flock")
def test_detached_render_serializes_per_episode(tmp_path):
    """A second render of the same episode waits on the per-episode flock
    instead of staging over a render that is still launching."""
    import fcntl
    import threading
    import time

    scratch = tmp_path / "scratch"
    lock_dir = scratch / "precis-tts-ep"
    lock_dir.mkdir(parents=True)
    launched = threading.Event()

    def _popen(argv, **kw):
        launched.set()
        return _ScopeProc(argv)

    def _go():
        render_via_container(
            _SEGS,
            tmp_path / "ep.mp3",
            image="precis-tts:test",
            detach=True,
            scratch_dir=scratch,
            run=_inactive_run,
            popen=_popen,
        )

    with (lock_dir / "render.lock").open("ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        t = threading.Thread(target=_go)
        t.start()
        time.sleep(0.5)
        assert not launched.is_set()  # blocked behind the holder
        fcntl.flock(held, fcntl.LOCK_UN)
    t.join(timeout=10)
    assert launched.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only flock")
def test_scope_cleanup_preserves_lock_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.tts import render

    monkeypatch.setattr(render.tempfile, "gettempdir", lambda: str(tmp_path))
    base = tmp_path / "precis-tts-ep"
    base.mkdir()
    lock = base / "render.lock"
    with lock.open("ab") as held:
        inode = held.fileno()
        import os

        render_via_container(
            _SEGS,
            tmp_path / "ep.mp3",
            image="x",
            detach=True,
            run=_inactive_run,
            popen=lambda argv, **kwargs: _ScopeProc(argv),
        )

        assert lock.stat().st_ino == os.fstat(inode).st_ino
    assert list(base.iterdir()) == [lock]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only flock")
def test_detached_docker_enforces_the_original_launch_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ADOPTED container does not get a fresh 30 minutes: its
    ``StartedAt`` + deadline is already past → ``docker rm -f`` and a
    deadline error — never a silent relaunch of a hung render."""
    from precis.tts import render

    monkeypatch.setattr(render.sys, "platform", "linux")
    calls: list[list[str]] = []

    def docker(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if argv[1] == "ps":
            return subprocess.CompletedProcess(argv, 0, "precis-tts-ep-docker\n", "")
        if argv[1:3] == ["container", "inspect"]:
            inspection = {
                "State": {
                    "Status": "running",
                    "ExitCode": 0,
                    "StartedAt": "2000-01-01T00:00:00.000000000Z",
                },
                "Config": {"Labels": {"precis.tts.payload": "x"}},
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(inspection), "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(render.subprocess, "run", docker)
    with pytest.raises(RuntimeError, match="exceeded"):
        render_via_container(
            _SEGS,
            tmp_path / "ep.mp3",
            image="x",
            detach=True,
            scratch_dir=tmp_path,
            container_cmd="docker",
            run=docker,
        )
    assert any(argv[1:3] == ["rm", "-f"] for argv in calls)
    assert not any(argv[1] == "run" for argv in calls)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only flock")
def test_detached_docker_reclaims_abandoned_renders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep: a DIFFERENT unit's container past its launch deadline —
    nobody will ever come back for it (worker restarted, draft aged out) —
    is force-removed with its scratch dir; an orphan dir outlives the
    deadline goes too, while a just-created one (a render mid-launch) is
    left alone."""
    import os
    import time

    from precis.tts import render

    monkeypatch.setattr(render.sys, "platform", "linux")
    abandoned = tmp_path / "precis-tts-abandoned-docker"
    (abandoned / "in").mkdir(parents=True)
    orphan = tmp_path / "precis-tts-gone-docker"
    orphan.mkdir()
    old = time.time() - 4000
    os.utime(orphan, (old, old))
    fresh_orphan = tmp_path / "precis-tts-newborn-docker"
    fresh_orphan.mkdir()

    removed: list[str] = []
    launched = False
    label = ""

    def docker(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        nonlocal launched, label
        if argv[1] == "ps":
            return subprocess.CompletedProcess(
                argv, 0, "precis-tts-abandoned-docker\nprecis-tts-ep-docker\n", ""
            )
        if argv[1:3] == ["container", "inspect"]:
            if argv[-1] == "precis-tts-abandoned-docker":
                inspection = {
                    "State": {
                        "Status": "running",
                        "ExitCode": 0,
                        "StartedAt": "2000-01-01T00:00:00Z",
                    },
                    "Config": {"Labels": {"precis.tts.payload": "x"}},
                }
                return subprocess.CompletedProcess(argv, 0, json.dumps(inspection), "")
            if launched:
                inspection = {
                    "State": {
                        "Status": "exited",
                        "ExitCode": 0,
                        "StartedAt": "2026-01-01T00:00:00Z",
                    },
                    "Config": {"Labels": {"precis.tts.payload": label}},
                }
                return subprocess.CompletedProcess(argv, 0, json.dumps(inspection), "")
            return subprocess.CompletedProcess(argv, 1, "", "No such container")
        if argv[1:3] == ["rm", "-f"]:
            removed.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1] == "run":
            _fake_podman(argv)
            label = argv[argv.index("--label") + 1].split("=", 1)[1]
            launched = True
            return subprocess.CompletedProcess(argv, 0, "", "")
        assert argv[1] == "rm", argv  # the plain rm on successful collect
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(render.subprocess, "run", docker)
    out = tmp_path / "ep.mp3"
    result = render_via_container(
        _SEGS,
        out,
        image="x",
        detach=True,
        scratch_dir=tmp_path,
        container_cmd="docker",
        run=docker,
    )
    assert removed == ["precis-tts-abandoned-docker"]
    assert not abandoned.exists()
    assert not orphan.exists()  # past the deadline with no container at all
    assert fresh_orphan.exists()  # recent — never reaped mid-launch
    assert result["audio_path"] == str(out)
