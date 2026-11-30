"""Deployment pins for the worker-owned embedder and standalone cutover."""

from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_EMBEDDER_ROLE = _REPO / "deploy" / "roles" / "precis_embedder"


def test_worker_definition_sets_offline_env() -> None:
    text = (_EMBEDDER_ROLE / "templates" / "worker-embedder.json.j2").read_text(
        encoding="utf-8"
    )
    assert "'HF_HUB_OFFLINE': '1'" in text
    assert "'TRANSFORMERS_OFFLINE': '1'" in text


def test_warm_task_is_gated_on_cache_absence() -> None:
    text = (_EMBEDDER_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert "models--BAAI--bge-m3" in text
    assert "huggingface-cli download BAAI/bge-m3" in text
    # The download task must be `when:`-gated on the stat result, not
    # unconditional — that's what makes a warm host's redeploy a no-op
    # stat check instead of a re-download every run.
    assert "not precis_embedder_hf_cache_stat.stat.exists" in text


def test_warm_task_precedes_worker_definition() -> None:
    text = (_EMBEDDER_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert text.index("Warm the bge-m3 HF cache") < text.index(
        "Provision the worker-owned embedder definition"
    )
    assert "precis-embedder.plist.j2" not in text
    assert "precis-embedder.service.j2" not in text


def test_hf_revision_default_exists_and_is_pinnable() -> None:
    text = (_EMBEDDER_ROLE / "defaults" / "main.yml").read_text(encoding="utf-8")
    assert "precis_embedder_hf_revision" in text


def test_cutover_retires_standalone_units() -> None:
    tasks = _EMBEDDER_ROLE.parent / "precis_embedder_watchdog" / "tasks" / "main.yml"
    text = tasks.read_text(encoding="utf-8")
    assert "launchctl bootout system/" in text
    assert "- com.precis.embedder-watchdog\n" in text
    assert "- com.precis.embedder\n" in text
    assert "- precis-embedder-watchdog.timer\n" in text
    assert "- precis-embedder-watchdog.service\n" in text
    assert "- precis-embedder.service\n" in text
    assert "enabled: false" in text
    assert "state: absent" in text
