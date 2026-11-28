"""The postgres role prunes the server's daily log files (gripe 750240).

The server writes one ``postgresql-<date>.log`` a day and removes none; they
were 12 GiB of the data volume when it ran full on 2026-11-28. The role
schedules a daily ``find … -delete`` as the server user, 7 days by default.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

_ROLE = Path(__file__).resolve().parents[1] / "deploy" / "roles" / "postgres"


def _prune_cron() -> dict[str, Any]:
    tasks = yaml.safe_load((_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8"))
    found = [t for t in tasks if "ansible.builtin.cron" in t]
    assert len(found) == 1, [t.get("name") for t in found]
    task = found[0]
    assert task.get("become") is True
    cron: dict[str, Any] = task["ansible.builtin.cron"]
    return cron


def test_prune_runs_daily_as_the_server_user_in_its_log_dir() -> None:
    cron = _prune_cron()
    job = " ".join(cron["job"].split())

    assert cron["user"] == "{{ pg_user }}"
    assert job.startswith("find {{ postgres_data_dir }}/log ")
    assert job.endswith(" -delete")
    assert {"minute", "hour"} <= set(cron)
    assert not {"weekday", "day", "month", "special_time"} & set(cron)


def test_retention_defaults_to_seven_days() -> None:
    job = " ".join(_prune_cron()["job"].split())

    assert "-mtime +{{ postgres_log_retention_days | default(7) }}" in job


def test_prune_glob_matches_the_configured_log_filename() -> None:
    """A renamed ``log_filename`` must not leave the prune matching nothing."""
    conf = (_ROLE / "templates" / "postgresql.conf.j2").read_text(encoding="utf-8")
    name = re.search(r"^log_filename = '([^']+)'", conf, re.M)
    glob = re.search(r"-name '([^']+)'", _prune_cron()["job"])
    assert name and glob

    prefix, suffix = glob.group(1).split("*")
    assert prefix and name.group(1).startswith(prefix)
    assert name.group(1).endswith(suffix)


def test_job_has_no_percent_sign() -> None:
    """cron turns an unescaped ``%`` into a newline."""
    assert "%" not in _prune_cron()["job"]
