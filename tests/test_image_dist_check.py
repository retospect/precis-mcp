"""scripts/image-dist-check — the distribution gate for builder images.

gr815620: a ``precis-dev`` image built from a checkout without the overlay
``.dockerignore`` baked the vault password and the live inventories into
``COPY . /app``; a refresh pipeline must refuse to distribute such an image.
The script checks (a) no ``.vault-pass`` and no ``inventory*`` but
``inventory.example`` under ``/app/deploy`` and (b) every file under ``/app``
is tracked by the commit the image labels itself built from. Docker and git
are mocked; nothing touches a real daemon or clone.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import ModuleType

import pytest

from tests._script import load_script

REPO_ROOT = Path(__file__).resolve().parent.parent
SHA = "a" * 40
IMAGE_ID = f"sha256:{'1' * 64}"


@pytest.fixture()
def mod(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = load_script("image_dist_check", REPO_ROOT / "scripts" / "image-dist-check")
    monkeypatch.setattr(module, "resolve_image", lambda image: IMAGE_ID)
    return module


def _cp(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, out, err)


def test_findings_names_vault_pass_and_inventories(mod: ModuleType) -> None:
    files = [
        "deploy/.vault-pass",
        "deploy/inventory/hosts.yml",
        "deploy/inventory.plain-20261123/group_vars/all/vault.yml",
        "deploy/inventory.example/hosts.yml",
        "src/precis/__init__.py",
    ]
    tracked = set(files)
    bad = mod.findings(files, tracked)
    assert any("vault password" in b and ".vault-pass" in b for b in bad)
    assert any("deploy/inventory" in b for b in bad)
    assert any("inventory.plain-20261123" in b for b in bad)
    assert not any(b.startswith("deploy/inventory.example") for b in bad)
    assert not any(b.startswith("src/precis") for b in bad)


def test_findings_names_files_the_commit_does_not_track(mod: ModuleType) -> None:
    files = ["uv.lock", ".precis-test-schema-1.sql", ".scratch/x"]
    bad = mod.findings(files, {"uv.lock"})
    assert bad == [
        ".precis-test-schema-1.sql: in the image but not tracked by the built commit",
        ".scratch/x: in the image but not tracked by the built commit",
    ]


def test_image_label_reads_one_label_narrowly(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    def run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return _cp(out=f"{SHA}\n")

    monkeypatch.setattr(mod.subprocess, "run", run)
    assert mod.image_label("precis-dev", "precis.git_sha") == SHA
    cmd = seen[0]
    assert cmd[:4] == ["docker", "image", "inspect", "--format"]
    assert "precis.git_sha" in cmd[4]
    assert cmd[5] == "precis-dev"


def test_image_label_none_when_unaskable_and_empty_when_unlabelled(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: _cp(1, err="x"))
    assert mod.image_label("precis-dev", "precis.git_sha") is None
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: _cp(out="<no value>\n"))
    assert mod.image_label("precis-dev", "precis.git_sha") == ""


def test_app_files_strips_the_app_prefix(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = "/app\0/app/uv.lock\0/app/deploy/roles/x/tasks/main.yml\0"
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: _cp(out=out))
    assert mod.app_files("precis-dev") == [
        "",
        "deploy/roles/x/tasks/main.yml",
        "uv.lock",
    ]
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: _cp(1, err="x"))
    assert mod.app_files("precis-dev") is None


def test_main_clean_image_passes(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        mod,
        "image_label",
        lambda image, key: SHA if key == "precis.git_sha" else "b" * 64,
    )
    monkeypatch.setattr(mod, "app_files", lambda image: ["uv.lock", "src/x.py"])
    monkeypatch.setattr(mod, "tracked_files", lambda repo, sha: {"uv.lock", "src/x.py"})
    assert mod.main(["precis-dev"]) == 0
    assert "clean:" in capsys.readouterr().out


def test_main_refuses_a_dirty_image(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mod, "image_label", lambda image, key: SHA)
    monkeypatch.setattr(
        mod, "app_files", lambda image: ["uv.lock", "deploy/.vault-pass"]
    )
    monkeypatch.setattr(mod, "tracked_files", lambda repo, sha: {"uv.lock"})
    assert mod.main(["precis-dev"]) == mod.EXIT_FINDINGS
    err = capsys.readouterr().err
    assert ".vault-pass" in err and "not tracked" in err


@pytest.mark.parametrize(
    "label,files,tracked",
    [
        (None, ["uv.lock"], {"uv.lock"}),  # label unaskable
        ("", ["uv.lock"], {"uv.lock"}),  # image carries no git_sha label
        (SHA, None, {"uv.lock"}),  # cannot list /app
        (SHA, ["uv.lock"], None),  # commit not in the clone
    ],
    ids=["no-label-read", "no-label", "no-find", "no-commit"],
)
def test_main_unknown_is_not_distributable(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    label: str | None,
    files: list[str] | None,
    tracked: set[str] | None,
) -> None:
    monkeypatch.setattr(mod, "image_label", lambda image, key: label)
    monkeypatch.setattr(mod, "app_files", lambda image: files)
    monkeypatch.setattr(mod, "tracked_files", lambda repo, sha: tracked)
    assert mod.main(["precis-dev"]) == mod.EXIT_UNKNOWN
    assert "REFUSE" in capsys.readouterr().err


def test_main_refuses_a_wrong_lock_before_listing_files(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[tuple[str, str]] = []

    def label(image: str, key: str) -> str:
        seen.append((image, key))
        return "b" * 64

    def unexpected_find(image: str) -> list[str]:
        pytest.fail(f"listed files in mismatched image {image}")

    monkeypatch.setattr(mod, "image_label", label)
    monkeypatch.setattr(mod, "app_files", unexpected_find)
    assert (
        mod.main(["--print-id", "--lock-sha256", "c" * 64, "precis-dev"])
        == mod.EXIT_FINDINGS
    )
    assert seen == [(IMAGE_ID, mod.LOCK_LABEL)]
    capture = capsys.readouterr()
    assert capture.out == ""
    assert "does not match deployed" in capture.err


def test_main_returns_only_the_verified_image_id(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def label(image: str, key: str) -> str:
        assert image == IMAGE_ID
        return SHA if key == mod.SHA_LABEL else "b" * 64

    def files(image: str) -> list[str]:
        assert image == IMAGE_ID
        return ["", "uv.lock"]

    monkeypatch.setattr(mod, "image_label", label)
    monkeypatch.setattr(mod, "app_files", files)
    monkeypatch.setattr(mod, "tracked_files", lambda repo, sha: {"uv.lock"})
    assert mod.main(["--print-id", "--lock-sha256", "b" * 64, "precis-dev"]) == 0
    assert capsys.readouterr().out == f"{IMAGE_ID}\n"


@pytest.mark.parametrize(
    ("entries", "label", "passes"),
    [
        ([], "1", True),
        ([], "", False),
        (["", "deploy/.vault-pass"], "1", False),
    ],
)
def test_premodels_requires_a_clean_app_or_known_model_stage(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    entries: list[str],
    label: str,
    passes: bool,
) -> None:
    monkeypatch.setattr(mod, "app_files", lambda image: entries)
    monkeypatch.setattr(
        mod, "image_label", lambda image, key: SHA if key == mod.SHA_LABEL else label
    )
    monkeypatch.setattr(mod, "tracked_files", lambda repo, sha: set())
    assert (mod.main(["--allow-model-cache", "precis-mcp:premodels"]) == 0) is passes
