"""The core batch door accepts the PCB package's plane section."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from precis import batch_door
from precis.ingest import pdf_upload


def test_batch_with_planes_passes_key_gate() -> None:
    batch = {
        "nets": [{"name": "GND"}],
        "planes": [{"layer": "In1.Cu", "net": "GND"}],
    }
    assert batch_door.key_refusal(batch) is None


def test_staged_batch_keeps_planes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox, staging = tmp_path / "inbox", tmp_path / "staging"
    inbox.mkdir()
    staging.mkdir()
    monkeypatch.setenv("PRECIS_WATCH_INBOX", str(inbox))
    monkeypatch.setenv("PRECIS_UPLOAD_STAGING", str(staging))
    batch = {
        "nets": [{"name": "GND"}],
        "planes": [{"layer": "In1.Cu", "net": "GND"}],
    }
    data = json.dumps(batch).encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    (staging / pdf_upload.staged_batch_name(7, sha)).write_bytes(data)

    assert batch_door.load_staged_batch(sha, ref_id=7, slug="board") == batch


def test_unknown_key_hint_keeps_planes_among_allowed_keys() -> None:
    refusal = batch_door.key_refusal({"planes", "op"}, slug="board")
    assert refusal is not None
    cause, hint = refusal
    assert "['op']" in cause
    assert "'planes'" in hint
    assert "drop 'planes'" not in hint
