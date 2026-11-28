"""llamacpp role: an inference host without the store still syncs (gripe 808677).

``sync.yml`` used to rsync from a path it assumed every inference host had
mounted. The store left NFS on 2026-11-28, so a host that is not the store
host has no such path and the rsync failed before build/config/service ran.
Now ``sync.yml`` looks for the path: with it, rsync as before; without it,
each single-file GGUF the cache lacks is relayed through the controller
(``relay.yml``), which already reaches every node with its own key.

Static checks on the two task files. The relay itself was run for real
against the second inference host on 2026-11-28.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_TASKS = Path(__file__).resolve().parents[1] / "deploy" / "roles" / "llamacpp" / "tasks"

Task = dict[str, Any]


def _load(name: str) -> list[Task]:
    tasks: list[Task] = yaml.safe_load((_TASKS / name).read_text(encoding="utf-8"))
    return tasks


def _named(tasks: list[Task], name: str) -> Task:
    found = [t for t in tasks if t.get("name") == name]
    assert len(found) == 1, f"{name!r}: {len(found)} task(s)"
    return found[0]


def _index(tasks: list[Task], name: str) -> int:
    return tasks.index(_named(tasks, name))


def _when(task: Task) -> list[str]:
    when = task.get("when", [])
    return [when] if isinstance(when, str) else [str(w) for w in when]


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_store_path_is_looked_for_not_assumed() -> None:
    tasks = _load("sync.yml")
    stat = _named(tasks, "Look for the store as a local path")
    decide = _named(tasks, "Decide how this host reaches the store")

    assert stat["ansible.builtin.stat"]["path"] == "{{ llamacpp_nfs_dir_client }}"
    assert stat["register"] == "llamacpp_store_stat"
    facts = decide["ansible.builtin.set_fact"]
    assert (
        "llamacpp_store_stat.stat.isdir | default(false)"
        in facts["llamacpp_store_is_local"]
    )
    assert facts["llamacpp_store_host"] == "{{ groups['gguf_store_hosts'] | first }}"


def test_every_rsync_runs_only_with_a_local_store_path() -> None:
    tasks = _load("sync.yml")
    rsyncs = [
        t
        for t in tasks
        if (t.get("ansible.builtin.command") or {}).get("argv", [""])[0] == "rsync"
    ]

    assert len(rsyncs) == 2
    decided = _index(tasks, "Decide how this host reaches the store")
    for task in rsyncs:
        assert _when(task) == ["llamacpp_store_is_local"], task["name"]
        assert tasks.index(task) > decided


def test_relay_branch_runs_only_without_one_and_keeps_the_sync_tag() -> None:
    tasks = _load("sync.yml")
    access = _named(tasks, "Work out the controller's ssh access for the relay")
    include = _named(tasks, "Relay the single-file GGUFs the local cache lacks")

    assert _when(access) == ["not llamacpp_store_is_local"]
    assert _when(include) == ["not llamacpp_store_is_local"]
    spec = include["ansible.builtin.include_tasks"]
    assert spec["file"] == "relay.yml"
    # Without `apply`, `--tags sync` skips every task inside the nested include.
    assert spec["apply"] == {"tags": ["sync"]}
    assert include["loop_control"]["loop_var"] == "llamacpp_entry"
    assert "rejectattr('hf_pattern', 'defined')" in include["loop"]
    assert tasks.index(access) < tasks.index(include)


def test_relay_uses_the_controllers_key_and_never_the_agent() -> None:
    access = _named(
        _load("sync.yml"), "Work out the controller's ssh access for the relay"
    )
    ssh = _flat(access["ansible.builtin.set_fact"]["llamacpp_relay_ssh"])
    key = _flat(access["vars"]["llamacpp_relay_key"])

    assert "'ssh -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none'" in ssh
    assert "'-i ' ~ (llamacpp_relay_key | quote)" in ssh
    # One expression: a folded scalar keeps the line break beside a
    # more-indented line, and a second expression put a newline in the command.
    assert (
        ssh.startswith("{{") and ssh.endswith("| join(' ') }}") and ssh.count("{{") == 1
    )
    assert "lookup('ansible.builtin.config', 'DEFAULT_PRIVATE_KEY_FILE')" in key
    # Host-key checking follows the controller's setting, not a choice made here.
    assert "lookup('ansible.builtin.config', 'HOST_KEY_CHECKING')" in ssh


def test_multi_part_gguf_without_a_store_path_is_refused_not_skipped() -> None:
    tasks = _load("sync.yml")
    refuse = _named(
        tasks, "Refuse a multi-part GGUF on a host without the store as a local path"
    )

    assert "ansible.builtin.fail" in refuse
    when = _when(refuse)
    assert when[0] == "not llamacpp_store_is_local"
    assert "selectattr('hf_pattern', 'defined')" in when[1]
    assert tasks.index(refuse) < _index(
        tasks, "Relay the single-file GGUFs the local cache lacks"
    )


def test_orphan_cleanup_stays_after_both_ways_of_filling_the_cache() -> None:
    """A failed rsync or relay must stop the host before anything is removed."""
    tasks = _load("sync.yml")
    remove = _index(tasks, "Remove orphaned single-file GGUFs")

    assert remove > _index(tasks, "Relay the single-file GGUFs the local cache lacks")
    assert remove > _index(tasks, "Rsync single-file GGUFs from NFS to local SSD")


def test_relay_reads_the_store_on_the_store_host_and_requires_the_file() -> None:
    tasks = _load("relay.yml")
    src = _named(tasks, "Stat the GGUF on the store host")
    require = _named(tasks, "Require the GGUF in the store")

    assert src["delegate_to"] == "{{ llamacpp_store_host }}"
    assert src["ansible.builtin.stat"]["path"].startswith(
        "{{ llamacpp_nfs_dir_server }}/"
    )
    assert src["ansible.builtin.stat"]["get_checksum"] is False
    assert require["ansible.builtin.assert"]["that"] == "llamacpp_relay_src.stat.exists"
    assert tasks.index(src) < tasks.index(require)


def test_relay_copies_only_a_missing_or_wrong_sized_file() -> None:
    block = _named(_load("relay.yml"), "Relay, check and place the GGUF")

    when = _flat(block["when"])
    assert when == (
        "not llamacpp_relay_dst.stat.exists"
        " or llamacpp_relay_dst.stat.size != llamacpp_relay_src.stat.size"
    )


def test_relay_copy_runs_on_the_controller_as_a_checked_pipe() -> None:
    block = _named(_load("relay.yml"), "Relay, check and place the GGUF")["block"]
    copy = _named(block, "Copy the GGUF through the controller")

    assert copy["delegate_to"] == "localhost"
    assert copy["become"] is False
    shell = copy["ansible.builtin.shell"]
    assert shell["executable"] == "/bin/bash"
    cmd = _flat(shell["cmd"])
    assert cmd.startswith("set -o pipefail;")
    assert cmd.count("{{ llamacpp_relay_ssh }}") == 2
    assert "llamacpp_relay_from | quote" in cmd and "llamacpp_relay_to | quote" in cmd
    assert "| {{ llamacpp_relay_ssh }}" in cmd


def test_relayed_file_is_placed_only_at_the_stores_size() -> None:
    block = _named(_load("relay.yml"), "Relay, check and place the GGUF")["block"]
    names = [t["name"] for t in block]
    check = _named(block, "Require the relayed copy at the store's size")
    move = _named(block, "Move the relayed copy into place")
    copy_cmd = _flat(
        _named(block, "Copy the GGUF through the controller")["ansible.builtin.shell"][
            "cmd"
        ]
    )

    assert names == [
        "Copy the GGUF through the controller",
        "Stat the relayed copy",
        "Require the relayed copy at the store's size",
        "Move the relayed copy into place",
    ]
    assert "llamacpp_relay_dst_path ~ '.part'" in copy_cmd
    assert (
        "llamacpp_relay_part.stat.size == llamacpp_relay_src.stat.size"
        in check["ansible.builtin.assert"]["that"]
    )
    assert move["ansible.builtin.command"]["argv"] == [
        "mv",
        "-f",
        "{{ llamacpp_relay_dst_path }}.part",
        "{{ llamacpp_relay_dst_path }}",
    ]
