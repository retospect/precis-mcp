"""gr465126: nothing evaluated the Prometheus alert rules or routed them.

The rendered Prometheus config must load the rule file and name an
Alertmanager, Alertmanager must have one route to the precis receiver, and the
Linux tasks must be wired so a deploy ends with those facts true. No promtool
binary is assumed: the rules file is parsed as YAML and its shape checked.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml

_ROLE = Path(__file__).resolve().parent.parent / "deploy" / "roles" / "monitoring"
_DEPLOY = _ROLE.parent.parent

_VARS = {
    "ansible_managed": "x",
    "os_family": "linux",
    "group_names": ["monitoring"],
    "ansible_host": "203.0.113.11",
    "nas_restic_textfile_dir": "/var/lib/prometheus/node-exporter",
    "postgres_host": "pg",
    "groups": {"all": ["pg", "n1"]},
    "hostvars": {
        "pg": {"ansible_host": "203.0.113.10"},
        "n1": {"ansible_host": "203.0.113.11"},
    },
    "monitoring_alertmanager_enabled": True,
    "monitoring_db_exporters": True,
    "monitoring_alertmanager_port": 9093,
    "monitoring_alertmanager_group_by": ["alertname", "instance"],
    "monitoring_alertmanager_group_wait": "30s",
    "monitoring_alertmanager_group_interval": "5m",
    "monitoring_alertmanager_repeat_interval": "12h",
    "monitoring_receiver_host": "127.0.0.1",
    "monitoring_receiver_port": 9095,
    "monitoring_receiver_venv": "/opt/precis/venv",
    "monitoring_receiver_user": "deploy",
    "monitoring_receiver_pgpass": "/home/deploy/.pgpass",
    "monitoring_receiver_dsn": "postgresql://u@h/db",
    "precis_shared_env": {"PRECIS_OPS_ALERT_TARGET": "discord/1/2"},
}


def _render(name: str, **over: object) -> str:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    # Ansible-only filters the templates use.
    env.filters["bool"] = bool
    env.filters["combine"] = lambda a, *rest: {
        **a,
        **{k: v for r in rest for k, v in r.items()},
    }
    src = (_ROLE / "templates" / name).read_text(encoding="utf-8")
    return env.from_string(src).render(**{**_VARS, **over})


def test_prometheus_loads_rules_and_names_alertmanager() -> None:
    doc = yaml.safe_load(_render("prometheus.yml.j2"))
    assert doc["rule_files"] == ["alert_rules.yml"]
    targets = doc["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"]
    assert targets == ["127.0.0.1:9093"]


def test_prometheus_without_alertmanager_has_no_alerting_block() -> None:
    doc = yaml.safe_load(
        _render("prometheus.yml.j2", monitoring_alertmanager_enabled=False)
    )
    assert "alerting" not in doc and doc["rule_files"] == ["alert_rules.yml"]


def test_node_targets_carry_the_inventory_host_name() -> None:
    # gr738880: `instance` is a bare address; `host` is what the receiver prints.
    doc = yaml.safe_load(_render("prometheus.yml.j2"))
    (node,) = [j for j in doc["scrape_configs"] if j["job_name"] == "node"]
    got = {
        t: sc["labels"]["host"] for sc in node["static_configs"] for t in sc["targets"]
    }
    assert got == {"203.0.113.10:9100": "pg", "203.0.113.11:9100": "n1"}


def test_rules_that_join_on_instance_are_not_disturbed_by_the_host_label() -> None:
    # The extra target label rides along on every series of the job. Joins name
    # their key (`on(instance)`) and selectors match `instance`, never the whole
    # label set, so a new label cannot break them.
    doc = yaml.safe_load(_render("alert_rules.yml.j2"))
    exprs = [r["expr"] for g in doc["groups"] for r in g["rules"]]
    joins = [e for e in exprs if " unless " in e or " and " in e or " or " in e]
    assert joins
    for e in joins:
        assert "on(instance)" in e and "ignoring" not in e


def test_deploy_overlay_is_expected_only_on_gateway_targets() -> None:
    doc = yaml.safe_load(
        _render("prometheus.yml.j2", groups={"all": ["pg", "n1"], "gateway": ["n1"]})
    )
    (node,) = [job for job in doc["scrape_configs"] if job["job_name"] == "node"]
    assert node["static_configs"][0]["labels"] == {"host": "pg"}
    assert node["static_configs"][1]["labels"] == {
        "host": "n1",
        "deploy_overlay_expected": "true",
    }


def test_alertmanager_routes_everything_to_the_precis_receiver() -> None:
    doc = yaml.safe_load(_render("alertmanager.yml.j2"))
    assert doc["route"]["receiver"] == "precis"
    assert "routes" not in doc["route"], "one route: nothing can fall outside it"
    assert doc["route"]["group_by"] == ["alertname", "instance"]
    (recv,) = doc["receivers"]
    assert recv["name"] == "precis"
    (hook,) = recv["webhook_configs"]
    assert hook["url"] == "http://127.0.0.1:9095/alerts"
    assert hook["send_resolved"] is True


def test_critical_disk_alert_inhibits_the_warning_for_the_same_volume() -> None:
    # Below 7% free both rules fire; one message per volume is enough.
    doc = yaml.safe_load(_render("alertmanager.yml.j2"))
    (rule,) = doc["inhibit_rules"]
    assert rule["source_match"] == {"alertname": "DiskNearlyFull"}
    assert rule["target_match"] == {"alertname": "HighDiskUsage"}
    assert sorted(rule["equal"]) == ["instance", "mountpoint"]
    # the distro Alertmanager is unpinned: the matchers syntax that needs 0.22+
    # must not be used
    assert "source_matchers" not in rule and "target_matchers" not in rule
    names = {
        r["alert"]
        for g in yaml.safe_load(_render("alert_rules.yml.j2"))["groups"]
        for r in g["rules"]
    }
    assert {"DiskNearlyFull", "HighDiskUsage"} <= names


def test_rules_template_parses_into_nonempty_valid_rules() -> None:
    doc = yaml.safe_load(_render("alert_rules.yml.j2"))
    rules = [r for g in doc["groups"] for r in g["rules"]]
    assert rules, "rule file is empty: nothing could fire"
    for r in rules:
        assert r["alert"] and r["expr"]
        assert r["labels"]["severity"] in {"critical", "warning"}


def test_restic_alert_uses_eight_day_success_marker_and_detects_probe_loss() -> None:
    rules = {
        r["alert"]: r
        for g in yaml.safe_load(_render("alert_rules.yml.j2"))["groups"]
        for r in g["rules"]
    }
    assert (
        rules["NASResticHeartbeatOld"]["expr"]
        == "time() - precis_nas_restic_last_ok_timestamp_seconds > 691200"
    )
    assert rules["NASResticHeartbeatOld"]["for"] == "5m"
    assert (
        "node_textfile_mtime_seconds" in rules["NASResticHeartbeatMetricStale"]["expr"]
    )
    assert "> 7200" in rules["NASResticHeartbeatMetricStale"]["expr"]
    assert (
        'instance="203.0.113.11:9100"'
        in rules["NASResticHeartbeatMetricAbsent"]["expr"]
    )
    assert (
        "precis_nas_restic_last_ok_timestamp_seconds"
        in rules["NASResticHeartbeatMetricAbsent"]["expr"]
    )
    assert "NASResticHeartbeatOld" not in _render("alert_rules.yml.j2", group_names=[])
    # beside it, the off-site leg's own database stamp (30 h)
    assert (
        rules["NASResticDbOld"]["expr"]
        == "time() - precis_nas_restic_db_last_ok_timestamp_seconds > 108000"
    )
    assert rules["NASResticDbOld"]["for"] == "5m"
    assert "NASResticDbOld" not in _render("alert_rules.yml.j2", group_names=[])
    # the papers rule exists only when the overlay turns the papers set on
    assert "NASResticPapersOld" not in rules
    on = {
        r["alert"]: r
        for g in yaml.safe_load(
            _render("alert_rules.yml.j2", monitoring_restic_papers=True)
        )["groups"]
        for r in g["rules"]
    }
    assert (
        on["NASResticPapersOld"]["expr"]
        == "time() - precis_nas_restic_papers_last_ok_timestamp_seconds > 108000"
    )


def _gnu_tool_env(tmp_path: Path) -> dict[str, str]:
    """PATH for the rendered probe: the script is a Linux deploy artifact and
    assumes GNU coreutils — ``timeout`` and ``stat -c %Y``. macOS has neither
    (BSD stat, no timeout), so the probe's ``|| stamp=0`` turns a tool
    failure into a fake "missing marker" reading. Supply shims for exactly
    the tools the host lacks; on GNU hosts the real binaries run."""
    shims: dict[str, str] = {}
    if shutil.which("timeout") is None:
        shims["timeout"] = '#!/bin/sh\nshift\nexec "$@"\n'
    if subprocess.run(["stat", "-c", "%Y", "/"], capture_output=True).returncode != 0:
        # BSD stat: translate the one flag the probe uses.
        shims["stat"] = (
            "#!/bin/sh\n"
            'if [ "$1" = "-c" ] && [ "$2" = "%Y" ]; then\n'
            "  shift 2\n"
            '  exec /usr/bin/stat -f %m "$@"\n'
            "fi\n"
            'exec /usr/bin/stat "$@"\n'
        )
    env = dict(os.environ)
    if not shims:
        return env
    bindir = tmp_path / "gnu-tools"
    bindir.mkdir()
    for name, body in shims.items():
        tool = bindir / name
        tool.write_text(body, encoding="utf-8")
        tool.chmod(0o755)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    return env


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only shell probe")
def test_restic_probe_reports_marker_mtime_or_zero_when_missing(
    tmp_path: Path,
) -> None:
    heartbeat = tmp_path / "restic-last-ok"
    db_stamp = tmp_path / "precis-offsite-db-ok"
    papers_stamp = tmp_path / "precis-offsite-papers-ok"
    metric = tmp_path / "nas_restic.prom"
    script = tmp_path / "probe.sh"
    script.write_text(
        _render(
            "nas-restic-heartbeat-metrics.sh.j2",
            nas_restic_textfile_dir=str(tmp_path),
            monitoring_restic_heartbeat_file=str(heartbeat),
            monitoring_restic_db_file=str(db_stamp),
            monitoring_restic_papers_file=str(papers_stamp),
        ),
        encoding="utf-8",
    )
    env = _gnu_tool_env(tmp_path)
    for expected in (0, 1_700_000_000, 0):
        if expected:
            heartbeat.write_text("ok", encoding="utf-8")
            os.utime(heartbeat, (expected, expected))
        else:
            heartbeat.unlink(missing_ok=True)
        subprocess.run(["sh", str(script)], check=True, env=env)
        assert metric.read_text(encoding="utf-8") == (
            f"precis_nas_restic_last_ok_timestamp_seconds {expected}\n"
            "precis_nas_restic_db_last_ok_timestamp_seconds 0\n"
            "precis_nas_restic_papers_last_ok_timestamp_seconds 0\n"
        )
    # each stamp is its own marker: present, it carries its own mtime
    heartbeat.write_text("ok", encoding="utf-8")
    os.utime(heartbeat, (1_700_000_000, 1_700_000_000))
    db_stamp.write_text("ok", encoding="utf-8")
    os.utime(db_stamp, (1_700_000_500, 1_700_000_500))
    papers_stamp.write_text("ok", encoding="utf-8")
    os.utime(papers_stamp, (1_700_000_900, 1_700_000_900))
    subprocess.run(["sh", str(script)], check=True, env=env)
    assert metric.read_text(encoding="utf-8") == (
        "precis_nas_restic_last_ok_timestamp_seconds 1700000000\n"
        "precis_nas_restic_db_last_ok_timestamp_seconds 1700000500\n"
        "precis_nas_restic_papers_last_ok_timestamp_seconds 1700000900\n"
    )
    assert list(tmp_path.glob("nas_restic.prom.*")) == []


def test_node_exporter_collects_restic_metric_on_monitoring_host_only() -> None:
    template = (
        _ROLE.parent / "node_exporter/templates/prometheus-node-exporter.default.j2"
    ).read_text(encoding="utf-8")
    env = jinja2.Environment()
    settings = {
        "node_exporter_extra_args": [],
        "node_exporter_fs_mount_exclude": "^/(dev|proc)($|/)",
        "nas_restic_textfile_dir": _VARS["nas_restic_textfile_dir"],
    }
    rendered = env.from_string(template)
    assert "--collector.textfile.directory=/var/lib/prometheus/node-exporter" in (
        rendered.render(**settings, group_names=["monitoring"])
    )
    assert "--collector.textfile.directory" not in rendered.render(
        **settings, group_names=[]
    )


def test_pg_backup_leg_failed_rule_backstops_the_in_db_condition() -> None:
    # gr814304: the nightly legs drop pg_backup_<leg>.prom into node_exporter's
    # textfile dir on failure — the same-morning alert that survives the DB
    # being unwritable. Ungated: a host that never writes the file simply has
    # no series, like the deploy-overlay rules.
    rules = {
        r["alert"]: r
        for g in yaml.safe_load(_render("alert_rules.yml.j2"))["groups"]
        for r in g["rules"]
    }
    rule = rules["PgBackupLegFailed"]
    assert rule["expr"] == "precis_pg_backup_failed == 1"
    assert rule["labels"]["severity"] == "warning"
    assert "{{ $labels.leg }}" in rule["annotations"]["summary"]


def test_pg_backup_archive_age_rules_are_scheduler_independent() -> None:
    # gr8888390: two nights without a dump raised nothing. The age rule reads
    # the last-success timestamp node_exporter serves, and absence also alerts.
    # Rendered with and without the monitoring group: both ungated.
    for groups in ([], ["monitoring"]):
        rules = {
            r["alert"]: r
            for g in yaml.safe_load(_render("alert_rules.yml.j2", group_names=groups))[
                "groups"
            ]
            for r in g["rules"]
        }
        old = rules["PgBackupArchiveOld"]
        assert old["expr"] == (
            "time() - precis_pg_backup_last_success_timestamp_seconds"
            '{leg="pg-dump-tar-zst"} > 108000'  # 30 hours
        )
        absent = rules["PgBackupArchiveAbsent"]
        assert absent["expr"].startswith("absent(")
        assert "precis_pg_backup_last_success_timestamp_seconds" in absent["expr"]
        assert "{{ $labels.instance }}" in old["annotations"]["summary"]


def test_ops_spool_dir_is_provisioned_and_wired_on_both_ends() -> None:
    # gr814304 review: the receiver's DB-free fallback is a shared dir the
    # monitoring role provisions (receiver drops, asa_bot's drain posts) —
    # the same path must reach both ends. linux.yml makes it; asa_common's
    # plist env carries PRECIS_OPS_SPOOL_DIR to the bridge with the same
    # papers-parent formula the receiver derives from PRECIS_UPLOAD_STAGING.
    linux = (_ROLE / "tasks" / "linux.yml").read_text(encoding="utf-8")
    (spool_task,) = [
        task
        for task in yaml.safe_load(linux)
        if task["name"] == "Ensure the shared ops-alert spool dir"
    ]
    directory = spool_task["ansible.builtin.file"]
    assert directory["path"].endswith("/ops-alert-spool")
    assert directory["owner"] == "{{ monitoring_receiver_user }}"
    assert "system_users" in directory["group"] and "'hermes'" in directory["group"]
    assert directory["mode"] == "2770"
    common = yaml.safe_load(
        (_DEPLOY / "roles" / "asa_common" / "defaults" / "main.yml").read_text(
            encoding="utf-8"
        )
    )
    spool = common["asa_common_env"]["PRECIS_OPS_SPOOL_DIR"]
    assert "papers_inbox_path" in spool and "dirname" in spool
    assert spool.endswith("/ops-alert-spool")
    target = common["asa_common_env"]["PRECIS_OPS_ALERT_TARGET"]
    assert "precis_shared_env" in target and "precis_identity_env" in target


def test_receiver_unit_is_loopback_and_carries_the_ops_target() -> None:
    text = _render("precis-alertmanager-receiver.service.j2")
    assert "alertmanager-receiver \\\n  --host 127.0.0.1 --port 9095" in text
    assert 'Environment="PRECIS_OPS_ALERT_TARGET=discord/1/2"' in text
    assert 'Environment="PGPASSFILE=/home/deploy/.pgpass"' in text


def test_linux_tasks_deploy_every_piece_and_verify() -> None:
    main = (_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8")
    linux = (_ROLE / "tasks" / "linux.yml").read_text(encoding="utf-8")
    verify = (_ROLE / "tasks" / "linux_verify.yml").read_text(encoding="utf-8")
    for doc in (main, linux, verify):
        yaml.safe_load(doc)
    assert "include_tasks: linux.yml" in main
    assert "linux_verify.yml" in main
    assert "validate: \"{{ 'promtool check rules %s'" in main
    assert "promtool check config" in main
    assert "src: alertmanager.yml.j2" in linux
    assert "validate: amtool check-config %s" in linux
    assert "precis-alertmanager-receiver.service.j2" in linux
    assert "nas-restic-heartbeat-metrics.sh.j2" in linux
    assert "Seed NAS restic heartbeat metric" in linux
    assert "Schedule NAS restic heartbeat probe" in linux
    assert "/api/v1/alertmanagers" in verify and "/api/v1/rules" in verify
    # WAL replay makes Prometheus 503 (no JSON) after a restart: wait on
    # /-/ready first, and never dereference .json unconditionally (gr495696).
    assert "/-/ready" in verify
    assert verify.count("is defined") >= 2
    # macOS-only work stays macOS-only (Grafana has no Linux path here).
    assert main.count('when: os_family == "darwin"') >= 5


def test_playbook_targets_the_monitoring_group_and_inventory_defines_it() -> None:
    play = yaml.safe_load(
        (_DEPLOY / "playbooks" / "08-monitoring.yml").read_text(encoding="utf-8")
    )
    assert play[0]["hosts"] == "monitoring"
    inv = yaml.safe_load(
        (_DEPLOY / "inventory.example" / "hosts.example.yml").read_text(
            encoding="utf-8"
        )
    )
    assert "monitoring" in inv["all"]["children"]


def test_restart_handlers_exist_for_each_linux_service() -> None:
    names = set()
    for h in yaml.safe_load(
        (_ROLE / "handlers" / "main.yml").read_text(encoding="utf-8")
    ):
        names |= {h["name"], h.get("listen", h["name"])}
    assert {
        "restart prometheus (linux)",
        "restart alertmanager",
        "restart alertmanager receiver",
    } <= names


# ── gr514256: the redeploy bounces a stale receiver on the monitoring host ──


def test_redeploy_bounces_a_stale_receiver_on_monitoring_hosts() -> None:
    """The receiver runs /opt/precis/venv but belongs to the monitoring role —
    no install notify covers it, and monitoring hosts sit outside step-2's
    bounce groups. redeploy-precis.yml restarts it only when the running
    process predates the installed wheel (process-vs-files staleness, so a
    resumed deploy still catches it and a fresh unit is never bounced)."""
    redeploy = yaml.safe_load(
        (_DEPLOY / "redeploy-precis.yml").read_text(encoding="utf-8")
    )
    names = [p["name"] for p in redeploy]
    tag = "Bounce a stale alertmanager receiver on the monitoring host (gr514256)"
    assert tag in names
    # After the bounce/sweep plays, before the convergence assert — restarts
    # land while the run is still mid-flight, same as every other daemon.
    at = names.index(tag)
    assert (
        names.index(
            "Bounce + flag orphaned precis worker lanes (no play owns them here)"
        )
        < at
    )
    assert (
        names.index("Verify every managed precis venv is on the deployed commit") > at
    )
    play = redeploy[at]
    hosts = play["hosts"] if isinstance(play["hosts"], list) else [play["hosts"]]
    assert "monitoring" in hosts and "gateway" in hosts
    assert play["pre_tasks"][0]["ansible.builtin.meta"] == "end_host"
    text = yaml.safe_dump(play)
    assert "direct_url.json" in text
    # gr514256/r101: ActiveEnterTimestampUSec does not exist on systemd 255.
    assert "TimestampUSec" not in text
    script = next(
        t["ansible.builtin.shell"]
        for t in play["tasks"]
        if t["name"].startswith("Classify the receiver process")
    )
    assert "-p ActiveState --value" in script
    assert "-p ActiveEnterTimestamp --value" in script
    assert "date -d" in script
    # an active unit with an unparseable start time must restart, not skip
    assert "echo stale; exit 0" in script
    assert "precis-alertmanager-receiver" in text


# ── gr513894: the NAS host-key pin probe is dark unless enabled ──────────────


def _rule_names(**over: object) -> set[str]:
    return {
        r["alert"]
        for g in yaml.safe_load(_render("alert_rules.yml.j2", **over))["groups"]
        for r in g["rules"]
    }


def test_nas_hostkey_rules_dark_by_default_and_scoped_to_monitoring() -> None:
    assert "NASHostKeyMismatch" not in _rule_names()
    assert "NASHostKeyMismatch" not in _rule_names(
        group_names=[], monitoring_nas_hostkey=True
    )
    on = _rule_names(monitoring_nas_hostkey=True)
    assert {
        "NASHostKeyMismatch",
        "NASHostKeyMetricStale",
        "NASHostKeyMetricAbsent",
    } <= on


def test_nas_hostkey_rule_exprs() -> None:
    rules = {
        r["alert"]: r
        for g in yaml.safe_load(
            _render("alert_rules.yml.j2", monitoring_nas_hostkey=True)
        )["groups"]
        for r in g["rules"]
    }
    assert rules["NASHostKeyMismatch"]["expr"] == "precis_nas_hostkey_match == 0"
    assert rules["NASHostKeyMismatch"]["labels"]["severity"] == "critical"
    assert "nas_hostkey.prom" in rules["NASHostKeyMetricStale"]["expr"]
    assert "precis_nas_hostkey_match" in rules["NASHostKeyMetricAbsent"]["expr"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only shell probe")
def test_nas_hostkey_probe_marks_match_mismatch_and_unreachable(
    tmp_path: Path,
) -> None:
    # The gate image has no openssh-client: stub both ssh-keyscan and
    # ssh-keygen -lf (reprints "<host> <type> <blob>" lines in real -lf shape
    # with fp = "SHA256:" + blob, so a pin is just that string).
    blob = "AAAfixtureED25519hostkey"
    fp = "SHA256:" + blob
    scanbin = tmp_path / "scanbin"
    scanbin.mkdir()
    stub = scanbin / "ssh-keyscan"
    stub.write_text(
        f"#!/bin/sh\necho 'nas.test ssh-ed25519 {blob}'\n", encoding="utf-8"
    )
    keygen = scanbin / "ssh-keygen"
    keygen.write_text(
        "#!/bin/sh\n"
        "while [ $# -gt 1 ]; do shift; done\n"
        'awk \'$2 == "ssh-ed25519" {print "256 SHA256:" $3, $1, "(ED25519)"}\''
        ' "$1"\n',
        encoding="utf-8",
    )
    for s in scanbin.iterdir():
        s.chmod(0o755)

    script = tmp_path / "probe.sh"

    def render(pin: str) -> None:
        script.write_text(
            _render(
                "nas-hostkey-metrics.sh.j2",
                nas_restic_textfile_dir=str(tmp_path),
                nas_host="nas.test",
                nas_ssh_port="2222",
                nas_hostkey_sha256_ed25519=pin,
            ),
            encoding="utf-8",
        )

    env = _gnu_tool_env(tmp_path)
    env["PATH"] = f"{scanbin}:{env['PATH']}"
    metric = tmp_path / "nas_hostkey.prom"

    render(fp)
    subprocess.run(["sh", str(script)], check=True, env=env)
    assert metric.read_text(encoding="utf-8") == (
        'precis_nas_hostkey_match{keytype="ed25519"} 1\n'
    )

    # A pin the NAS doesn't offer reads 0 — that is what the alert fires on.
    render("SHA256:" + "0" * 43)
    subprocess.run(["sh", str(script)], check=True, env=env)
    assert metric.read_text(encoding="utf-8").endswith("} 0\n")

    # Unreachable NAS: no emit, the stale rule — not a false mismatch — fires.
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    render(fp)
    before = metric.read_text(encoding="utf-8")
    subprocess.run(["sh", str(script)], check=True, env=env)
    assert metric.read_text(encoding="utf-8") == before


def test_linux_tasks_gate_the_hostkey_probe_on_the_flag() -> None:
    defaults = yaml.safe_load(
        (_ROLE / "defaults" / "main.yml").read_text(encoding="utf-8")
    )
    assert defaults["monitoring_nas_hostkey"] is False
    tasks = yaml.safe_load((_ROLE / "tasks" / "linux.yml").read_text(encoding="utf-8"))
    gated = [t for t in tasks if "host-key" in t["name"]]
    assert len(gated) == 3
    for t in gated:
        assert t["when"] == "monitoring_nas_hostkey | bool"
    src = (_ROLE / "tasks" / "linux.yml").read_text(encoding="utf-8")
    assert "nas-hostkey-metrics.sh.j2" in src


def _near_window_end_rule(**over: object) -> dict[str, Any]:
    rules = {
        r["alert"]: r
        for g in yaml.safe_load(_render("alert_rules.yml.j2", **over))["groups"]
        for r in g["rules"]
    }
    return rules["PgBackupNearWindowEnd"]


def test_backup_near_window_end_rule_reads_the_finish_time_and_the_window() -> None:
    # gr8888390: the 2026-12-09 dump finished 13 min before the old 04:00 end.
    # The completed run rewrites its .prom with 0 last, so the file's mtime is
    # the finish; alert from 20 min before the end to 4 h past it.
    defaults = yaml.safe_load(
        (_ROLE / "defaults" / "main.yml").read_text(encoding="utf-8")
    )
    backups = yaml.safe_load(
        (_ROLE.parent / "backups" / "defaults" / "main.yml").read_text(encoding="utf-8")
    )
    end = defaults["monitoring_backup_window_end_utc"]
    assert end == backups["backup_window_end_utc"] == "04:30"
    rule = _near_window_end_rule(monitoring_backup_window_end_utc=end)
    mtime = 'node_textfile_mtime_seconds{file=~".*pg_backup_pg-dump-tar-zst.prom"}'
    assert rule["expr"] == (
        f"(hour({mtime}) * 60 + minute({mtime})) >= 250 < 510"
        ' and on(instance) precis_pg_backup_failed{leg="pg-dump-tar-zst"} == 0'
    )
    assert rule["labels"]["severity"] == "warning"
    assert "04:30 UTC" in rule["annotations"]["summary"]
    assert "{{ $labels.instance }}" in rule["annotations"]["summary"]
    moved = _near_window_end_rule(monitoring_backup_window_end_utc="05:10")
    assert ">= 290 < 550" in moved["expr"]
