"""The land tail reads and writes core with every old store door poisoned."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from mcp_dispatch_pg import Record

from precis.plans import pr_class, todo_chain
from precis.plans.templates import PENDING_SHA
from precis.store.types import Tag
from precis.todocore import read, slices
from precis.workers.job_types import land_slice as land
from precis.workers.job_types import plan_dispatch as tick
from tests.test_todocore_claim_path import Core
from tests.test_todocore_load import _record
from tests.test_todocore_tick_writes import _node


class LandCore(Core):
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.content.put.side_effect = self.put
        self.content.tag.side_effect = self.tag
        self.content.edit.side_effect = self.edit
        self.content.state.side_effect = self.state
        self.content.link.side_effect = self.link

    def put(self, kind: str, **kwargs: Any) -> Record:
        id = max(self.rows, default=0) + 1
        under = kwargs.get("under")
        row = _record(
            id,
            kwargs.get("parent"),
            type=kind,
            root=under,
            pos=id / 10,
            text=kwargs.get("text"),
            title=kwargs.get("title"),
            data=kwargs.get("data", {}),
            tags=kwargs.get("tags", []),
        )
        self.rows[id] = row
        return row

    def tag(self, id: int, **kwargs: Any) -> None:
        tags = [
            tag for tag in self.rows[id].tags if tag not in kwargs.get("remove", [])
        ]
        for tag in kwargs.get("add", []):
            if tag.startswith("STATUS:"):
                tags = [old for old in tags if not old.startswith("STATUS:")]
            if tag not in tags:
                tags.append(tag)
        self.rows[id] = replace(self.rows[id], tags=tags)

    def edit(self, id: int, *, data: dict[str, Any]) -> None:
        merged = {**read.meta(self.rows[id]), **data}
        self.rows[id] = replace(
            self.rows[id],
            data={key: value for key, value in merged.items() if value is not None},
        )

    def state(self, id: int, key: str, value: Any) -> None:
        self.rows[id] = replace(
            self.rows[id], state={**self.rows[id].state, key: value}
        )

    def link(self, src: int, relation: str, dst: int, **kwargs: Any) -> None:
        self.edges.append((src, relation, dst))


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> LandCore:
    return LandCore(monkeypatch)


def test_core_land_validator_and_pending_land_exception(core: LandCore) -> None:
    core.rows[1] = _record(1, tags=["STATUS:open"])
    assert land.validate_submit(core.store, params={"todo_id": 1}) is None
    core.rows[1] = replace(
        core.rows[1], tags=["STATUS:done"], data={"pending_land": {"ref": "branch"}}
    )
    assert land.validate_submit(core.store, params={"todo_id": 1}) is None
    core.rows[1] = replace(core.rows[1], tags=["STATUS:won't-do"])
    assert "is closed" in str(land.validate_submit(core.store, params={"todo_id": 1}))
    assert land.SPEC.validate_submit_core_ready


@pytest.mark.parametrize("ready", [True, False])
def test_core_tick_dispatches_land_with_ready_validator(
    core: LandCore, monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    core.rows[1] = _record(1, tags=["STATUS:open"])
    node = _node(1)
    node.meta = {"op": "land_slice"}
    plan = tick._Plan([1], {1: node}, {})
    spec = replace(land.SPEC, validate_submit_core_ready=ready)
    monkeypatch.setattr(tick, "_resolve_op", lambda n: ("land_slice", {"todo_id": 1}))
    monkeypatch.setattr(tick, "_dispatchable", lambda p, n: True)
    monkeypatch.setattr(tick, "_excluded", lambda p, n: False)
    monkeypatch.setattr(tick, "_started_slices", lambda *a, **kw: {})
    monkeypatch.setattr(tick, "_hub_pin", lambda *a: None)
    monkeypatch.setattr(tick, "get_job_type", lambda name: spec)
    mint = Mock(return_value=4)
    monkeypatch.setattr(tick, "_mint_job", mint)
    monkeypatch.setattr(tick._lanes, "deny_paths_for", lambda store: ())
    monkeypatch.setattr(tick._lanes, "repo_refusal", lambda *a: None)
    monkeypatch.setattr(tick._governs, "governed_skill_paths", lambda: ())
    result = tick.PassResult(dry_run=False)
    writer = tick._Writer(core.store, False)
    if ready:
        tick._step_dispatch(plan, writer, result, (), now=node.created_at)
        assert result.dispatched == 1
        assert mint.call_args.args[2] == "land_slice"
    else:
        with pytest.raises(RuntimeError, match="submit validator has no core contract"):
            tick._step_dispatch(plan, writer, result, (), now=node.created_at)
        mint.assert_not_called()


def test_core_record_land_clears_pending_and_releases_leases(core: LandCore) -> None:
    core.rows[1] = _record(
        1,
        tags=["STATUS:doing", "claimed-by:lane-build"],
        data={"pending_land": {"ref": "branch"}, "preland_held": {"job": 3}},
    )
    sha = "a" * 40
    assert land._record_land(core.store, 1, sha, "fix: widget") == [
        "landed comment",
        "pending_land cleared",
        "STATUS:done",
    ]
    assert core.rows[1].tags == ["STATUS:done"]
    assert not core.rows[1].data
    assert land._landed_comment_sha(core.store, 1) == sha[:9]
    assert land._record_land(core.store, 1, sha, "fix: widget") == []


def test_core_plan_gates_and_gripe_source_read_either_related_end(
    core: LandCore,
) -> None:
    core.rows[1] = _record(1, tags=["plan-root"])
    core.rows[2] = _record(2, 1)
    core.rows[3] = _record(
        3, 1, data={"gate": {"kind": "sha-in-prod", "args": {"sha": PENDING_SHA}}}
    )
    core.rows[4] = _record(4, type="gripe")
    core.edges.extend([(3, "blocked-by", 2), (4, "related-to", 1)])
    assert land.pending_gate(core.store, 2) == 3
    assert land._plan_gripe(core.store, "plan:1") == 4
    land._write_gate(core.store, 3, "b" * 40, 2)
    assert land.pending_gate(core.store, 2) is None
    assert read.meta(core.rows[3])["gate"]["args"]["sha"] == "b" * 40


@pytest.mark.parametrize("status", ["open", "verify", "done"])
def test_core_gripe_resolution_is_idempotent_and_preserves_settled_status(
    core: LandCore, status: str
) -> None:
    core.rows[1] = _record(1, type="gripe", tags=[f"STATUS:{status}"])
    first = land._resolve_gripe(core.store, 1, "c" * 40, "repair", status="verify")
    if status == "open":
        assert first == ["resolved comment", "STATUS:verify"]
    else:
        assert first == [f"left STATUS:{status}"]
    assert land._resolve_gripe(core.store, 1, "c" * 40, "repair", status="verify") == [
        f"left STATUS:{'verify' if status == 'open' else status}"
    ]
    assert core.rows[1].tags == [f"STATUS:{'verify' if status == 'open' else status}"]


def test_core_gripe_comments_and_settled_land_notice(core: LandCore) -> None:
    core.rows[1] = _record(1, type="gripe", tags=["STATUS:done"])
    land._append_gripe_comment(core.store, 1, "landed note")
    assert land._gripe_comments(core.store, 1) == ["landed note"]
    assert land._resolve_gripe(
        core.store, 1, "d" * 40, "repair", status="auto_verify", settled_comment=True
    ) == ["resolved comment", "left STATUS:done"]
    assert land._gripe_comments(core.store, 1)[-1].startswith("resolved: ddddddddd")


def test_gripe_gate_is_independent_of_todo_gate(
    core: LandCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "todo")
    core.store.tags_for.side_effect = None
    core.store.tags_for.return_value = [Tag.closed("STATUS", "done")]
    core.rows[1] = _record(1, type="gripe", tags=["STATUS:open"])
    assert land._resolve_gripe(core.store, 1, "c" * 40, "repair", status="verify") == [
        "left STATUS:done"
    ]
    core.store.tags_for.assert_called_once_with(1)
    core.content.get.assert_not_called()


def test_core_review_followup_mints_once_with_source_priority(core: LandCore) -> None:
    core.rows[1] = _record(1, tags=["plan-root"])
    core.rows[2] = _record(2, 1)
    core.rows[3] = _record(3, type="gripe", tags=["PRIO:4"])
    core.edges.append((1, "related-to", 3))
    assert (
        land._file_review_followups(core.store, 2, "f" * 40, {"repair": "because"}) == 1
    )
    created = core.rows[4]
    assert (
        created.type == "gripe"
        and created.text
        == "repair\n\nPre-land review of td2, landed as "
        + "f" * 40
        + ".\nBuilder declined: because"
    )
    assert "PRIO:4" in created.tags
    assert (4, "related-to", 3) in core.edges
    assert (
        land._file_review_followups(core.store, 2, "f" * 40, {"repair": "because"}) == 0
    )


def test_core_source_and_pr_metadata_reads_and_landed_matching(core: LandCore) -> None:
    core.rows[1] = _record(
        1, tags=["plan-root"], data={"source_todo": 3, "pr": {"number": 7}}
    )
    core.rows[2] = _record(2, 1)
    core.rows[3] = _record(3)
    land._rs._append_comment(core.store, 3, "landed: abcdef012 — fix")
    assert todo_chain.source_of_root(core.store, 1) == 3
    assert todo_chain.has_landed_comment(core.store, 3, "abcdef012" + "0" * 31)
    assert pr_class.pr_of(core.store, 2) == {"number": 7}


def test_core_skill_edit_noop_and_atomic_mint(core: LandCore) -> None:
    core.rows[1] = _record(1, tags=["plan-root"])
    assert land._mint_skill_edit(core.store, 1, "e" * 40) == "skills: not stated"
    land._rs._append_comment(
        core.store, 1, "handoff: done\nskills: precis-example-help"
    )
    note = land._mint_skill_edit(core.store, 1, "e" * 40)
    assert "minted" in note
    receipt = read.meta(core.rows[1])["skill_edit_jobs"]["e" * 40]
    assert isinstance(receipt, int)
    assert core.rows[receipt].parent == 1
    assert read.meta(core.rows[receipt])["skill_ids"] == ["precis-example-help"]
    assert "already minted" in land._mint_skill_edit(core.store, 1, "e" * 40)


def test_core_pin_finish_preserves_plain_slice_noop(core: LandCore) -> None:
    core.rows[1] = _record(1)
    assert land._pin_finish(core.store, 1, "f" * 40) is None
    core.rows[1] = replace(core.rows[1], data={"pin_bump": {"commit": "f" * 40}})
    assert "refused" in str(land._pin_finish(core.store, 1, "f" * 40))


def test_core_review_findings_include_retired_and_stringify_build(
    core: LandCore,
) -> None:
    core.rows[1] = _record(
        1,
        type="gripe",
        data={"review_build": 2, "landed_sha": "sha", "review_finding": "repair"},
        retired_at=core.conn,
    )
    assert slices.review_findings_for_build(
        core.content, review_build="2", landed_sha="sha"
    ) == [("repair",)]
    assert read.on_core("gripe")


def test_core_generated_reviewers_filter_data_without_declared_where_keys(
    core: LandCore,
) -> None:
    core.rows[1] = _record(
        1,
        data={"generate": {"role": "reviewer", "from": "td7"}, "preland_review": True},
    )
    core.rows[2] = _record(
        2,
        data={"generate": {"role": "reviewer", "from": "td8"}, "preland_review": True},
    )
    core.rows[3] = _record(
        3, data={"generate": {"role": "reviewer", "from": "td7"}, "preland_review": 1}
    )
    assert slices.generated_preland_reviewers(
        core.content, source_handle="td7", preland_review_key="preland_review"
    ) == [(1,)]
    assert all("where" not in call.kwargs for call in core.content.find.call_args_list)


@pytest.mark.parametrize("kind", ["todo", "gripe"])
def test_core_layout_holds_ship_notifiers_without_reading_old_content(
    core: LandCore, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(read, "on_core", lambda candidate: candidate == kind)
    assert land._holds_notify(core.store, 1)
    core.content.get.assert_not_called()


def test_core_already_landed_finish_requests_deferred_notices(
    core: LandCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(land, "_already_landed", lambda *a: (True, "a" * 40))
    finish = Mock()
    monkeypatch.setattr(land, "_landed_finish", finish)
    ctx = SimpleNamespace(append_chunk=Mock())
    assert land._finish_if_landed(ctx, Path("."), {"todo_id": 1}, "fix: widget", None)
    assert finish.call_args.kwargs["notify_deferred"] is True


def test_core_land_tail_always_writes_deferred_subject_notices(
    core: LandCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    core.rows[1] = _record(1, tags=["STATUS:doing"])
    core.rows[2] = _record(2, type="gripe", tags=["STATUS:open"])
    subject = "fix: widget (td1, gr2)"
    monkeypatch.setattr(
        land, "_git", lambda *a: SimpleNamespace(returncode=0, stdout=subject)
    )
    monkeypatch.setattr(land, "_cleanup", lambda *a, **kw: [])
    monkeypatch.setattr(land, "_land_floor", lambda tree: None)
    ctx = SimpleNamespace(
        store=core.store, set_meta=Mock(), append_chunk=Mock(), set_status=Mock()
    )
    assert land._landed_finish(
        ctx,
        {"worktree": ".", "subject": subject},
        {"todo_id": 1},
        sha="a" * 40,
        exit_code=0,
        status="shipped",
    )
    assert core.rows[1].tags == ["STATUS:done"]
    assert core.rows[2].tags == ["STATUS:auto_verify"]
    assert land._gripe_comments(core.store, 2)[-1].startswith("resolved: aaaaaaaaa")
    ctx.set_status.assert_called_once_with("succeeded")
