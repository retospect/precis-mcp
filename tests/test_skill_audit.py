"""The ``skill_audit`` docs-currency pass (gr690436).

Unit-level: :func:`precis.skill_audit.audit_doc_text` flags each
falsifiable claim class — a refused call (the call form, resolved on the
host's registry), a call left in the old form, a dead path, an env var
nothing reads, a citation handle that resolves nowhere, a phantom
tool/param/flag claim — and stays quiet on a clean doc. Pass-level:
the dark gate no-ops, a deliberately broken fixture skill lands
``AUDIT:stale`` on its anchor plus one ``fix:docs`` gripe, a clean doc
files nothing, a second fire bumps rather than re-files, a fixed doc
loses the tag on re-audit, sampled dispatch never moves ``ref_reads``,
and skill discovery keys on the live index's basename ids.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from precis import skill_audit as claims
from precis.dispatch import boot
from precis.store import Store
from precis.store.types import Tag
from precis.workers.service_config import set_service_prio
from precis.workers.skill_audit import (
    SERVICE_NAME,
    DocTarget,
    read_report,
    run_skill_audit_pass,
)


@pytest.fixture(autouse=True)
def _no_llm_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    """The prose-claim leg's real LLM route never runs in tests — the
    module extractor is stubbed off; prose-leg tests pass
    ``prose_extract=`` explicitly or re-stub the symbol."""
    from precis.workers import skill_audit as worker_mod

    monkeypatch.setattr(worker_mod, "_extract_prose_claims", lambda _t: [])


_BROKEN_DOC = """---
description: a deliberately stale skill
---

## Usage

```python
search {"t": "memory", "q": "x", "bogus_kwarg": 1}
```

Lives at `src/precis/no_such_module_xyz.py`, gated on
`PRECIS_NO_SUCH_VAR_XYZ`; see me999999.
"""

_CLEAN_DOC = """---
description: a current skill
---

## Usage

```python
search {"t": "memory", "q": "alpha"}
```
"""


def _light(store: Store) -> None:
    set_service_prio(store, "*", SERVICE_NAME, 1, actor="test")


def _skill_doc(tmp_path: Path, name: str, text: str) -> DocTarget:
    path = tmp_path / f"{name}.md"
    path.write_text(text, encoding="utf-8")
    return DocTarget(f"skill:{name}", path, name)


def _stale_gripes(store: Store) -> list[int]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id FROM refs WHERE kind='gripe' AND retired_at IS NULL "
            "AND meta ? 'skill_audit_doc' ORDER BY ref_id"
        ).fetchall()
    return [int(r[0]) for r in rows]


def test_filing_cap_defers_stale_doc_to_next_fire(store: Store, tmp_path: Path) -> None:
    from precis.workers.doctor_report import docs_currency_section

    _light(store)
    targets = [_skill_doc(tmp_path, f"broken-{i}", _BROKEN_DOC) for i in range(2)]
    hub = boot(store=store)
    now = datetime.now(UTC)
    for offset in range(2):
        result = run_skill_audit_pass(
            store,
            repo_root=tmp_path,
            targets=targets,
            max_new_gripes=1,
            hub=hub,
            now=now + timedelta(days=offset),
        )
        assert result.extra["gripes_filed"] == 1
    assert len(_stale_gripes(store)) == 2
    assert "Skills without an eligible sample: broken-0, broken-1." in (
        docs_currency_section(store)
    )


# ── claim-level checks ────────────────────────────────────────────────


def test_audit_doc_flags_each_claim_class() -> None:
    findings = claims.audit_doc_text(
        _BROKEN_DOC,
        repo_root=Path("/nonexistent-repo-root"),
        env_vocab=frozenset(),
        resolve_handle=lambda _kind, _id: False,
    )
    checks = {f.check for f in findings}
    assert {"call", "path", "env", "handle"} <= checks
    call = next(f for f in findings if f.check == "call")
    assert "bogus_kwarg" in call.detail


def test_audit_doc_clean_text_yields_nothing() -> None:
    findings = claims.audit_doc_text(
        _CLEAN_DOC,
        repo_root=Path("/nonexistent-repo-root"),
        env_vocab=frozenset(),
        resolve_handle=lambda _kind, _id: False,
    )
    assert findings == []


def _doc_findings(text: str) -> list[claims.DocFinding]:
    return claims.audit_doc_text(f"```python\n{text}\n```\n")


def test_audit_doc_flags_an_unknown_path() -> None:
    (finding,) = _doc_findings('get {"path": "memoryy/get", "id": "me1"}')
    assert (finding.line, finding.check) == (2, "call")
    assert finding.detail.startswith("[error:NotFound]") and "memoryy" in finding.detail
    assert finding.claim == 'get {"path": "memoryy/get", "id": "me1"}'


def test_audit_doc_flags_an_argument_the_wrapper_refuses() -> None:
    (finding,) = _doc_findings('get {"path": "memory/get", "id": 1, "bogus": true}')
    assert finding.check == "call" and "bogus" in finding.detail


def test_audit_doc_skips_a_placeholder_path_but_not_a_blank_value() -> None:
    assert _doc_findings('get {"path": "<kind>/get", "id": "<handle>"}') == []
    (finding,) = _doc_findings('get {"path": "memory/get", "id": "<h>", "bogus": 1}')
    assert "bogus" in finding.detail


def test_audit_doc_skips_negative_lines() -> None:
    assert _doc_findings('get {"path": "memoryy/get"}  # rejected') == []


def test_audit_doc_skips_a_multiline_counter_example_and_a_batch_template() -> None:
    assert (
        _doc_findings(
            'create {"path": "memoryy/put",\n        "text": "x"}  # rejected'
        )
        == []
    )
    assert _doc_findings('get {"calls": [{"path": "<kind>/get"}]}') == []
    assert _doc_findings('get {"path": "memoryy/get"}\n# rejected: no such kind') == []


def test_audit_doc_flags_an_old_call_form() -> None:
    (finding,) = _doc_findings("get(kind='memory', id='me1')")
    assert (finding.line, finding.check) == (2, "old-form")
    assert finding.detail == (
        'old call form: write get {"path": "memory/get", "id": "me1"}'
    )
    assert finding.claim == "get(kind='memory', id='me1')"
    # an old call that no rewrite can express says so
    (hand,) = _doc_findings("get(kind=kinds[0])")
    assert hand.check == "old-form" and "convert by hand" in hand.detail


def test_audit_doc_leaves_marked_old_form_alone() -> None:
    text = (
        "```python\n"
        "get(kind='memory', id='me1')  # old-form\n"
        "```\n"
        "```python old-form\n"
        "get(kind='memory', id='me2')\n"
        "```\n"
    )
    assert claims.audit_doc_text(text) == []


def test_audit_doc_reports_a_call_that_is_not_json() -> None:
    (finding,) = _doc_findings('get {"path": "memory/get", "id": 1,}')
    assert finding.check == "call" and "invalid call example" in finding.detail


def test_audit_doc_reads_inline_calls_and_blanks_nothing_in_prose() -> None:
    text = 'Run `get {"path": "memory/get", "id": 1, "bogus": 2}`. Not code: get {"x": 1}\n'
    (finding,) = claims.audit_doc_text(text)
    assert (finding.line, finding.check) == (1, "call")


def test_wire_names_flag_a_value_the_schema_declares_with_another_type() -> None:
    assert claims.wire_name_findings("get", {"path": "memory/get", "id": 1}) == []
    assert claims.wire_name_findings("get", {"path": 5}) == [
        'get wire schema: "path" is a string'
    ]
    assert claims.wire_name_findings("get", {"calls": "x"}) == [
        'get wire schema: "calls" is a array'
    ]


# ── the pass ──────────────────────────────────────────────────────────


def test_old_form_doc_is_stale_and_proposes_the_rewrite(
    store: Store, tmp_path: Path
) -> None:
    """A skill that still teaches the old call form lands AUDIT:stale and its
    gripe proposes the translator's text for the offending line."""
    _light(store)
    old = "get(kind='memory', id='me1')"
    new = 'get {"path": "memory/get", "id": "me1"}'
    doc = _skill_doc(
        tmp_path, "old-form-fixture", f"---\ndescription: d\n---\n\n{old}\n"
    )
    result = run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=boot(store=store)
    )
    assert result.extra["stale"] == 1
    (gid,) = _stale_gripes(store)
    body = "\n".join(c.text for c in store.chunks.list_chunks_for_ref(gid) if c.text)
    assert f"[old-form] old call form: write {new}" in body
    assert f"-{old}" in body and f"+{new}" in body


def test_dark_gate_noops(store: Store, tmp_path: Path) -> None:
    doc = _skill_doc(tmp_path, "broken-fixture", _BROKEN_DOC)
    result = run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=boot(store=store)
    )
    assert result.claimed == 0
    assert _stale_gripes(store) == []
    assert read_report(store) is None


def test_broken_fixture_skill_is_caught(store: Store, tmp_path: Path) -> None:
    """Acceptance: first lit run produces the stale list — the broken
    fixture lands AUDIT:stale on its anchor and one fix:docs gripe."""
    _light(store)
    doc = _skill_doc(tmp_path, "broken-fixture", _BROKEN_DOC)
    result = run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=boot(store=store)
    )
    assert result.claimed == 1
    assert result.failed == 0
    assert result.extra["stale"] == 1
    assert result.extra["gripes_filed"] == 1

    # The anchor carries AUDIT:stale — search(tag='AUDIT:stale') sees it.
    anchor = store.get_ref(kind="skill", id="broken-fixture")
    assert anchor is not None
    assert store.has_tag(int(anchor.id), "AUDIT", "stale")

    gripes = _stale_gripes(store)
    assert len(gripes) == 1
    gripe_id = gripes[0]
    assert store.has_tag(gripe_id, "STATUS", "open")
    assert store.has_tag(gripe_id, "OPEN", "fix:docs")
    assert store.has_tag(gripe_id, "AUDIT", "stale")
    body = "\n".join(
        c.text for c in store.chunks.list_chunks_for_ref(gripe_id) if c.text
    )
    assert "bogus_kwarg" in body
    assert "src/precis/no_such_module_xyz.py" in body
    assert "PRECIS_NO_SUCH_VAR_XYZ" in body
    assert "me999999" in body

    # The doctor's docs-currency section source: the report blob.
    report = read_report(store)
    assert report is not None
    assert report["audited"] == 1
    assert [d["doc"] for d in report["stale"]] == ["skill:broken-fixture"]


def test_clean_doc_files_nothing(store: Store, tmp_path: Path) -> None:
    _light(store)
    doc = _skill_doc(tmp_path, "clean-fixture", _CLEAN_DOC)
    result = run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=boot(store=store)
    )
    assert result.claimed == 1
    assert result.extra["stale"] == 0
    assert _stale_gripes(store) == []
    assert store.get_ref(kind="skill", id="clean-fixture") is None


def test_second_fire_bumps_not_duplicates(store: Store, tmp_path: Path) -> None:
    """Past the recheck window a still-stale doc bumps its live gripe —
    no second tracker."""
    _light(store)
    doc = _skill_doc(tmp_path, "broken-fixture", _BROKEN_DOC)
    t0 = datetime(2026, 11, 20, tzinfo=UTC)
    run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=boot(store=store), now=t0
    )
    run_skill_audit_pass(
        store,
        repo_root=tmp_path,
        targets=[doc],
        hub=boot(store=store),
        now=t0 + timedelta(days=8),
    )
    gripes = _stale_gripes(store)
    assert len(gripes) == 1
    chunks = store.chunks.list_chunks_for_ref(gripes[0])
    assert len(chunks) >= 2  # body + bump comment


def test_recheck_window_skips_fresh_audits(store: Store, tmp_path: Path) -> None:
    _light(store)
    doc = _skill_doc(tmp_path, "broken-fixture", _BROKEN_DOC)
    t0 = datetime(2026, 11, 20, tzinfo=UTC)
    run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=boot(store=store), now=t0
    )
    result = run_skill_audit_pass(
        store,
        repo_root=tmp_path,
        targets=[doc],
        hub=boot(store=store),
        now=t0 + timedelta(days=1),
    )
    assert result.claimed == 0  # inside RECHECK_S — not re-audited


def test_fixed_doc_loses_the_stale_tag(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _light(store)
    doc = _skill_doc(tmp_path, "broken-fixture", _BROKEN_DOC)
    t0 = datetime(2026, 11, 20, tzinfo=UTC)
    run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=boot(store=store), now=t0
    )
    anchor = store.get_ref(kind="skill", id="broken-fixture")
    assert anchor is not None
    assert store.has_tag(int(anchor.id), "AUDIT", "stale")

    assert doc.path is not None
    doc.path.write_text(_CLEAN_DOC, encoding="utf-8")
    from precis.workers import skill_audit as worker_mod

    monkeypatch.setattr(worker_mod, "_repo_root", lambda: None)
    for root, extract in ((tmp_path, lambda _t: None), (None, lambda _t: [])):
        result = run_skill_audit_pass(
            store,
            repo_root=root,
            targets=[doc],
            hub=boot(store=store),
            now=t0 + timedelta(days=8 if root else 16),
            prose_extract=extract,
        )
        assert result.extra["incomplete"] == 1
        assert store.has_tag(int(anchor.id), "AUDIT", "stale")
        report = read_report(store)
        assert report is not None
        assert report["stale"][0]["doc"] == doc.key
    run_skill_audit_pass(
        store,
        repo_root=tmp_path,
        targets=[doc],
        hub=boot(store=store),
        now=t0 + timedelta(days=24),
    )
    assert not store.has_tag(int(anchor.id), "AUDIT", "stale")
    (gripe,) = _stale_gripes(store)
    assert store.has_tag(gripe, "AUDIT", "stale")


def test_sample_literal_call_skips_negative_and_placeholder() -> None:
    """The sampled call is the doc's first *runnable* example:
    ``# rejected`` counter-examples and placeholder shapes are skipped."""
    text = (
        "```python\n"
        'create {"path": "memory/tag", "id": 1, "add": ["PRIO:high"]}  # rejected\n'
        'get {"path": "memory/get", "id": "<handle>"}\n'
        'search {"t": "memory", "q": "alpha"}\n'
        "```"
    )
    sampled = claims.sample_literal_call(text)
    assert sampled is not None
    tool, arguments, line, rendered = sampled
    assert tool == "search"
    assert arguments == {"t": "memory", "q": "alpha"}
    assert line == 4
    assert rendered == 'search {"t": "memory", "q": "alpha"}'


def test_worker_skips_samples_of_kinds_taught_as_proposed(store: Store) -> None:
    """quantum has no package (the skill teaches it as unbuilt): the static
    check exempts it, so the live sample must not report it either."""
    from precis.config import PrecisConfig
    from precis.runtime import PrecisRuntime
    from precis.workers import skill_audit as worker_mod

    hub = boot(store=store)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    text = (
        '```python\nget {"path": "quantum/get", "id": "x"}\n'
        'search {"t": "quantum", "q": "x"}\n```'
    )
    assert worker_mod._sample_live_call(rt, hub, text) == (False, None)
    assert claims.audit_doc_text(text) == []


def test_sampling_yields_calls_the_host_runs() -> None:
    """The worker's sample is the call as the host takes it: running its
    ``arguments`` through ``Host.execute`` is the call the doc teaches."""
    from precis.mcpd.host import get_host

    text = '```python\nsearch {"q": "alpha", "t": "calc"}\nget {"path": "calc/eval", "q": "1+1"}\n```'
    samples = list(claims.iter_sample_calls(text))
    assert [(tool, args.get("path")) for tool, args, *_ in samples] == [
        ("search", None),
        ("get", "calc/eval"),
    ]
    tool, arguments, _line, _rendered = samples[1]
    assert "2" in str(get_host().execute(tool, arguments))


def test_sample_live_call_flags_send_side_refusal(store: Store) -> None:
    """A sampled call whose spelling the live surface refuses is a
    finding; value-level refusals and clean calls are not."""
    from precis.config import PrecisConfig
    from precis.runtime import PrecisRuntime
    from precis.workers import skill_audit as worker_mod

    hub = boot(store=store)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    _, drift = worker_mod._sample_live_call(
        rt,
        hub,
        '```python\nsearch {"t": "memory", "q": "x", "bogus_kwarg": 1}\n```',
    )
    assert drift is not None
    assert drift[0] == 2 and "refused by the call form" in drift[1]
    assert "bogus_kwarg" in drift[1]
    clean = worker_mod._sample_live_call(
        rt, hub, '```python\nsearch {"t": "memory", "q": "alpha"}\n```'
    )
    assert clean == (False, None)


# ── review follow-ups (td775745) ──────────────────────────────────────


def test_fenced_call_lines_are_exact_past_negative_lines() -> None:
    text = (
        "intro\n"  # 1
        "```python\n"  # 2
        'create {"path": "memory/tag", "id": 1, "add": ["PRIO:high"]}  # rejected\n'  # 3
        'search {"t": "memory", "q": "a"}\n'  # 4
        "```\n"
    )
    assert [line for _t, _a, line in claims.iter_calls(text)] == [4]
    assert [e[2] for e in claims.iter_calls_live(text)] == [3, 4]
    assert (
        claims.check_paths("x\n```\nsrc/nope_zz.py\n```\n", Path("/nonexistent"))[0][0]
        == 3
    )


def test_env_vocab_ignores_prose(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        '"""Old knob: PRECIS_OLD_DOCSTRING."""\n'
        "# Previously read PRECIS_OLD_COMMENT\n"
        "parser.add_argument('--legacy', help='PRECIS_OLD_HELP')\n"
        "os.environ['PRECIS_LIVE_ONE']\n"
        "os.getenv('PRECIS_LIVE_TWO')\n"
        "LIMIT_ENV = 'PRECIS_LIVE_FIVE'\n"
        "_env_int('PRECIS_LIVE_SIX', 1)\n",
        encoding="utf-8",
    )
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "entry").write_text(
        "#!/bin/sh\n"
        "cat <<'HELP'\n"
        "PRECIS_OLD_EXAMPLE=0\n"
        "HELP\n"
        "echo 'Try ${PRECIS_OLD_SHELL_HELP}'\n"
        'echo "${PRECIS_LIVE_THREE:-}" # $PRECIS_OLD_INLINE\n'
        "export PRECIS_LIVE_FOUR=1\n",
        encoding="utf-8",
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "x.md").write_text(
        "PRECIS_REMOVED_ONE documented\n", encoding="utf-8"
    )
    (tmp_path / "src" / "note.md").write_text("PRECIS_REMOVED_TWO\n", encoding="utf-8")
    vocab = claims.collect_env_vocab(tmp_path)
    assert vocab == {
        "PRECIS_LIVE_ONE",
        "PRECIS_LIVE_TWO",
        "PRECIS_LIVE_THREE",
        "PRECIS_LIVE_FOUR",
        "PRECIS_LIVE_FIVE",
        "PRECIS_LIVE_SIX",
    }


def test_ship_flag_inventory_includes_early_argument_checks() -> None:
    root = Path(__file__).resolve().parents[1]
    flags = claims._command_flags(root, "scripts/ship")
    assert flags is not None
    assert {"--await", "--factory-review", "--quick"} <= flags
    assert "--bogus" not in flags


def test_batch_audits_every_doc_before_any_recheck() -> None:
    from precis.workers.skill_audit import _ordered_targets, _select_batch

    now = datetime(2026, 12, 1, tzinfo=UTC)
    targets = [DocTarget(f"skill:s{i}", Path(f"s{i}.md"), f"s{i}") for i in range(6)]
    ordered = _ordered_targets(targets, {"s0": 50, "s1": 9})
    assert [t.key for t in ordered[:2]] == ["skill:s0", "skill:s1"]  # read count
    # s0/s1 are overdue for a recheck; the four never-audited docs still go first.
    state = {
        "skill:s0": (now - timedelta(days=30)).isoformat(),
        "skill:s1": (now - timedelta(days=9)).isoformat(),
    }
    batch = _select_batch(ordered, state, now, 4)
    assert {t.key for t in batch} == {f"skill:s{i}" for i in range(2, 6)}
    batch = _select_batch(ordered, state, now, 5)
    assert batch[-1].key == "skill:s0"  # oldest audit first


def test_sample_skips_external_reads_and_searches(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from precis.config import PrecisConfig
    from precis.runtime import PrecisRuntime
    from precis.workers import skill_audit as worker_mod

    hub = boot(store=store)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    dispatch = Mock()
    monkeypatch.setattr(type(rt), "_dispatch_with_retry", dispatch)
    text = (
        "```python\n"
        'get {"path": "email/get", "id": "inbox"}\n'
        'get {"path": "web/get", "id": "https://example.com/x"}\n'
        'search {"t": "memory", "q": "x"}\n'
        'get {"path": "tag/get", "id": "STATUS:done", "page": 2}\n'
        "```"
    )
    assert worker_mod._sample_live_call(rt, hub, text) == (True, None)
    dispatch.assert_called_once_with(
        "get", {"kind": "tag", "id": "STATUS:done", "__extras__": {"page": 2}}
    )
    dispatch.reset_mock()
    _, invalid = worker_mod._sample_live_call(
        rt, hub, '`get {"path": "tag/get", "id": {"bad": 1}}`'
    )
    assert invalid is not None and "refused by the call form" in invalid[1]
    dispatch.assert_not_called()


def test_sample_forces_memory_edit_preview(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from precis.config import PrecisConfig
    from precis.runtime import PrecisRuntime
    from precis.workers import skill_audit as worker_mod

    hub = boot(store=store)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    dispatch = Mock()
    monkeypatch.setattr(type(rt), "_dispatch_with_retry", dispatch)
    text = (
        '`create {"path": "memory/edit", "id": 42, "title": "new", "dry_run": false}`'
    )
    assert worker_mod._sample_live_call(rt, hub, text) == (True, None)
    dispatch.assert_called_once_with(
        "edit", {"kind": "memory", "id": 42, "title": "new", "dry_run": True}
    )


def test_sample_plaintext_delete_preview(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    from precis.config import PrecisConfig
    from precis.response import Response
    from precis.runtime import PrecisRuntime
    from precis.workers import skill_audit as worker_mod

    path = tmp_path / "doc.txt"
    contents = "one\ntwo\nthree\n"
    path.write_text(contents, encoding="utf-8")
    hub = boot(store=store, precis_root=str(tmp_path))
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub, track_ref_reads=False)
    dispatch = rt._dispatch_with_retry
    previews: list[str] = []

    def record_preview(verb: str, payload: dict[str, Any]) -> Response:
        response = dispatch(verb, payload)
        previews.append(response.body)
        return response

    monkeypatch.setattr(rt, "_dispatch_with_retry", record_preview)
    text = '`destroy {"path": "plaintext/delete", "id": "doc~L1-3", "dry_run": true}`'
    assert worker_mod._sample_live_call(rt, hub, text) == (True, None)
    assert len(previews) == 1 and "Would delete region doc" in previews[0]
    assert path.read_text(encoding="utf-8") == contents


@pytest.mark.parametrize(
    ("kind", "body"),
    [("memory", "Sample draft"), ("concept", "activity — effective concentration")],
)
def test_sample_put_dispatches_create_preview(
    store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, body: str
) -> None:
    from typing import Any

    from precis.response import Response
    from precis.runtime import PrecisRuntime

    _light(store)
    dispatch = PrecisRuntime._dispatch_with_retry
    previews: list[str] = []

    def record_preview(
        runtime: PrecisRuntime, verb: str, payload: dict[str, Any]
    ) -> Response:
        assert payload["dry_run"] is True
        assert "id" not in payload
        response = dispatch(runtime, verb, payload)
        previews.append(response.body)
        return response

    monkeypatch.setattr(PrecisRuntime, "_dispatch_with_retry", record_preview)
    doc = _skill_doc(
        tmp_path,
        "put-sample",
        '`create {"path": "memory/put", "id": 42, "dry_run": true}`\n'
        + "`create "
        + json.dumps({"path": f"{kind}/put", "text": body, "dry_run": False})
        + "`\n",
    )
    result = run_skill_audit_pass(store, repo_root=tmp_path, targets=[doc])
    assert result.claimed == result.ok == 1
    assert result.extra["stale"] == 0
    assert len(previews) == 1 and "dry run — nothing written" in previews[0]


def test_report_is_cumulative_and_carries_a_proposed_diff(
    store: Store, tmp_path: Path
) -> None:
    _light(store)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ship").write_text("#!/bin/sh\n", encoding="utf-8")
    broken = _skill_doc(
        tmp_path, "broken-fixture", "---\ndescription: d\n---\n\nRun `scripts/shipp`.\n"
    )
    clean = _skill_doc(tmp_path, "clean-fixture", _CLEAN_DOC)
    t0 = datetime(2026, 11, 20, tzinfo=UTC)
    run_skill_audit_pass(
        store,
        repo_root=tmp_path,
        targets=[broken],
        hub=boot(store=store),
        now=t0,
    )
    # A later batch that audits only a clean doc must not hide the stale one.
    run_skill_audit_pass(
        store,
        repo_root=tmp_path,
        targets=[broken, clean],
        hub=boot(store=store),
        now=t0 + timedelta(days=1),
    )
    report = read_report(store)
    assert report is not None
    assert [d["doc"] for d in report["stale"]] == ["skill:broken-fixture"]
    assert report["skills_total"] == 2 and report["audited"] == 2

    from precis.workers.doctor_report import docs_currency_section

    assert (
        "docs: 1 stale of 2 skills, 0 stale of 0 runbooks/reference"
        in docs_currency_section(store)
    )

    (gid,) = _stale_gripes(store)
    body = "\n".join(c.text for c in store.chunks.list_chunks_for_ref(gid) if c.text)
    assert "```diff" in body and "-Run `scripts/shipp`." in body
    assert "+Run `scripts/ship`." in body


def test_skill_search_filters_on_audit_stale(store: Store, tmp_path: Path) -> None:
    from precis.handlers.skill import _axis_filter_set

    assert _axis_filter_set(
        tag=None, tags=["AUDIT:stale"], kinds=None, stale_slugs=frozenset({"a"})
    ) == frozenset({"a"})
    assert _axis_filter_set(tag=None, tags=["AUDIT:stale"], kinds=None) == frozenset()


def test_search_kind_skill_surfaces_stale_anchor(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end through the MCP tool: the mark the pass writes is
    findable through ``search(kind='skill', tag='AUDIT:stale')``, and the
    plural ``tags=`` spelling is refused with a pointer to ``tag=``."""
    from precis.config import PrecisConfig
    from precis.runtime import PrecisRuntime
    from precis.tools import core

    _light(store)
    doc = _skill_doc(tmp_path, "precis-tags", _BROKEN_DOC)  # a shipped slug
    hub = boot(store=store)
    run_skill_audit_pass(store, repo_root=tmp_path, targets=[doc], hub=hub)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_get_runtime", lambda: rt)
    body = core.search(kind="skill", q="tags", tag="AUDIT:stale")
    assert "precis-tags" in str(body)
    refused = core.search(kind="skill", q="tags", tags=["AUDIT:stale"])
    assert "tag=" in str(refused)


def test_repeated_stale_claim_on_two_lines_is_reported_per_line(
    tmp_path: Path,
) -> None:
    from precis.skill_audit import check_prose_claims

    found = check_prose_claims(
        [
            claims.ProseClaim("tool", "frobnicate", "", 3),
            claims.ProseClaim("tool", "frobnicate", "", 7),
        ],
        tools=frozenset({"search"}),
        repo_root=tmp_path,
    )
    assert [f[0] for f in found] == [3, 7]


# ── review td775746 follow-ups ────────────────────────────────────────


def test_check_handles_probes_citation_ids_only() -> None:
    """Pedagogical handles are never probed — the corpus's kind-table
    and shape examples mint tiny or synthetic ids (``td122``, ``pa5``,
    ``gr12345``) that teach the form rather than name a ref (review
    td775746: ``precis-overview.md``'s ``| `todo` | `td122` |`` row
    false-flagged). Only production-scale ids reach the resolver."""
    probed: list[int] = []

    def probe(_k: str, i: int) -> bool:
        probed.append(i)
        return False

    doc = (
        "| `todo` | `td122` | a node |\n"
        "see `pa5`, `me42`, `gr9`, `fl123`, `gr12345`, `gr01234`\n"
        "live citations: `me999999`, `td540848`\n"
    )
    findings = claims.check_handles(doc, probe)
    assert sorted(probed) == [540848, 999999]
    assert {t for _line, t in findings} == {"me999999", "td540848"}


def test_skill_doc_targets_use_the_live_index_stems() -> None:
    """Nested files index by basename — ``personas/precis-citation-
    reviewer.md`` audits as ``precis-citation-reviewer`` — so a
    finding's anchor is one ``search(kind='skill')`` can surface
    (review td775746)."""
    from precis.workers.skill_audit import _skill_doc_targets

    targets = _skill_doc_targets(Path(__file__).resolve().parents[1])
    assert targets
    for t in targets:
        assert t.skill_slug is not None and "/" not in t.skill_slug
        assert t.key == f"skill:{t.skill_slug}"
        assert t.text
    persona = next(t for t in targets if t.key == "skill:precis-citation-reviewer")
    assert persona.path is not None
    assert persona.path.as_posix().endswith("personas/precis-citation-reviewer.md")


def test_doctor_section_counts_stale_per_corpus(store: Store) -> None:
    """Stale runbooks/reference pages count against their own corpus —
    never inside the stale-skills numerator (review td775746)."""
    from precis.budget import settings as app_settings
    from precis.workers.doctor_report import docs_currency_section
    from precis.workers.skill_audit import REPORT_KEY

    app_settings.set_setting(
        store,
        REPORT_KEY,
        json.dumps(
            {
                "at": "2026-11-30T00:00:00+00:00",
                "audited": 10,
                "skills_total": 4,
                "docs_total": 3,
                "checkout": "/repo",
                "stale": [
                    {
                        "doc": "skill:a",
                        "findings": [{"line": 1, "check": "call", "detail": "x"}],
                    },
                    {
                        "doc": "doc:docs/runbooks/r.md",
                        "findings": [{"line": 2, "check": "path", "detail": "y"}],
                    },
                ],
            }
        ),
    )
    assert (
        "docs: 1 stale of 4 skills, 1 stale of 3 runbooks/reference"
        in docs_currency_section(store)
    )


def test_doctor_section_notes_a_checkoutless_fire(store: Store) -> None:
    """A wheel-installed worker's fire is visible as checkoutless —
    never silently reads as "0 runbooks audited" (review td775746)."""
    from precis.budget import settings as app_settings
    from precis.workers.doctor_report import docs_currency_section
    from precis.workers.skill_audit import REPORT_KEY

    app_settings.set_setting(
        store,
        REPORT_KEY,
        json.dumps(
            {
                "at": "2026-11-30T00:00:00+00:00",
                "audited": 5,
                "skills_total": 4,
                "docs_total": 0,
                "checkout": None,
                "stale": [],
            }
        ),
    )
    assert "No checkout was discoverable" in docs_currency_section(store)


def test_sampled_call_never_bumps_ref_reads(store: Store, tmp_path: Path) -> None:
    """The audit's sampled dispatch runs ``track_ref_reads=False`` — a
    doc's own audit must not move the ``ref_reads`` counts /
    ``last_recalled_at`` stamps that drive its priority (review
    td775746)."""
    _light(store)
    memo = store.insert_ref(kind="memory", slug=None, title="audit-read", meta={})
    ref_id = int(memo.id)
    doc = _skill_doc(
        tmp_path,
        "sample-fixture",
        "---\ndescription: d\n---\n\n```python\n"
        f'get {{"path": "memory/get", "id": {ref_id}}}\n```\n',
    )
    result = run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=boot(store=store)
    )
    assert result.claimed == 1 and result.failed == 0
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM ref_reads WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    assert row is None


def test_prose_leg_flags_only_falsifiable_claims(store: Store, tmp_path: Path) -> None:
    """The local-model leg surfaces claims the deterministic checks
    can't see — a phantom tool, a param no handler accepts, a flag no
    script parses — and stays quiet on real ones."""
    _light(store)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ship").write_text(
        '#!/bin/sh\ncase "$1" in\n--quick) shift ;;\nesac\n', encoding="utf-8"
    )
    doc = _skill_doc(
        tmp_path,
        "prose-fixture",
        "---\ndescription: d\n---\n\n"
        "Use `frobnicate` or `serch`; search takes `page_siz` or `limit`; "
        "ship runs `scripts/ship --quik`.\n",
    )

    def extract(_t: str) -> list[claims.ProseClaim]:
        return [
            claims.ProseClaim("tool", "frobnicate", "", 5),
            claims.ProseClaim("tool", "serch", "", 5),
            claims.ProseClaim("param", "page_siz", "search", 5),
            claims.ProseClaim("param", "limit", "search", 5),
            claims.ProseClaim("flag", "--quik", "scripts/ship", 5),
            claims.ProseClaim("tool", "invented_tool", "", 5),
            claims.ProseClaim("tool", "out_of_range_tool", "", 99),
        ]

    result = run_skill_audit_pass(
        store,
        repo_root=tmp_path,
        targets=[doc],
        hub=boot(store=store),
        prose_extract=extract,
    )
    assert result.extra["stale"] == 1
    (gid,) = _stale_gripes(store)
    body = "\n".join(c.text for c in store.chunks.list_chunks_for_ref(gid) if c.text)
    assert "no patch: no close match for 'frobnicate'" in body
    assert "no patch: no close match for 'limit'" in body
    assert (
        "+Use `frobnicate` or `search`; search takes `page_size` or `limit`; "
        "ship runs `scripts/ship --quick`."
    ) in body
    assert "invented_tool" not in body
    report = read_report(store)
    assert report is not None
    assert len(report["stale"][0]["findings"]) == 5


def test_prose_leg_outage_keeps_the_doc_auditable(store: Store, tmp_path: Path) -> None:
    """An extractor that errs or returns nothing never fails the doc —
    the leg is advisory beside the deterministic checks."""
    _light(store)
    doc = _skill_doc(tmp_path, "clean-fixture", _CLEAN_DOC)
    result = run_skill_audit_pass(
        store,
        repo_root=tmp_path,
        targets=[doc],
        hub=boot(store=store),
        prose_extract=lambda _t: None,
    )
    assert result.claimed == 1
    assert result.failed == 0
    assert result.extra["stale"] == 0


def test_parse_extraction_shapes() -> None:
    raw = (
        'noise {"tools":[{"name":"get","line":3}],'
        '"params":[{"verb":"search","name":"q","line":4}],'
        '"flags":[{"cmd":"scripts/ship","flag":"--quick","line":5}]} tail'
    )
    out = claims.parse_extraction(raw)
    assert out is not None
    assert {(c.check, c.name, c.subject, c.line) for c in out} == {
        ("tool", "get", "", 3),
        ("param", "q", "search", 4),
        ("flag", "--quick", "scripts/ship", 5),
    }
    assert claims.parse_extraction("no json here") is None
    assert claims.parse_extraction("[1, 2]") is None
    assert claims.parse_extraction('{"tools": "bogus"}') is None
    assert claims.parse_extraction("{}") == []


def test_check_prose_claims_rules(tmp_path: Path) -> None:
    tools = frozenset({"get", "search", "destroy", "precis"})
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/ship").write_text(
        '#!/bin/sh\n# --bogus\ncase "$1" in\n--quick) shift ;;\nesac\n',
        encoding="utf-8",
    )
    found = claims.check_prose_claims(
        [
            claims.ProseClaim("tool", "frobnicate", "", 1),
            claims.ProseClaim("tool", "get", "", 2),
            claims.ProseClaim("param", "bogus", "search", 3),
            claims.ProseClaim("param", "q", "search", 4),
            claims.ProseClaim("param", "x", "noverb", 5),
            claims.ProseClaim("flag", "--bogus", "scripts/ship", 6),
            claims.ProseClaim("flag", "--quick", "scripts/ship", 6),
            claims.ProseClaim("flag", "--bogus", "pytest", 7),
            # the call form is flat: email/get takes `account`, whether the
            # claim says it is nested or not; memory/get does not
            claims.ProseClaim("param", "account", "get", 8, "email"),
            claims.ProseClaim("param", "account", "get", 9, "email", nested=True),
            claims.ProseClaim("param", "account", "get", 10, "memory", nested=True),
            claims.ProseClaim("param", "q", "search", 14, "memory"),
            claims.ProseClaim("param", "nosuch", "get", 15, "nokind"),
            claims.ProseClaim("param", "id", "destroy", 16, "memory"),
            claims.ProseClaim("param", "q", "destroy", 16, "memory"),
            claims.ProseClaim("param", "id", "get", 17, "memory"),
            claims.ProseClaim("flag", "--transport", "uv run precis serve", 11),
            claims.ProseClaim("flag", "--transport", "uv run precis email", 12),
        ],
        tools=tools,
        repo_root=tmp_path,
    )
    assert [(c, n) for _l, c, _d, n in found] == [
        ("tool", "frobnicate"),
        ("param", "search bogus"),
        ("tool", "noverb"),
        ("flag", "scripts/ship --bogus"),
        ("param", "get account"),
        ("param", "get nosuch"),
        ("param", "destroy q"),
        ("flag", "uv run precis email --transport"),
    ]
    assert (
        claims.check_prose_claims(
            [claims.ProseClaim("flag", "--bogus", "scripts/ship", 1)],
            tools=tools,
            repo_root=None,
        )
        == []
    )


def test_report_records_checkout_state(store: Store, tmp_path: Path) -> None:
    _light(store)
    doc = _skill_doc(tmp_path, "clean-fixture", _CLEAN_DOC)
    run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=boot(store=store)
    )
    report = read_report(store)
    assert report is not None
    assert report["checkout"] == str(tmp_path)


def test_skill_audit_prefers_slice_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers.skill_audit import _repo_root

    (tmp_path / "pyproject.toml").touch()
    monkeypatch.setenv("PRECIS_SLICE_ROOT", str(tmp_path))
    assert _repo_root() == tmp_path


def test_checkoutless_skill_audit_leaves_lease_unclaimed(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers import skill_audit as worker_mod
    from precis.workers.scheduler import CADENCES, run_scheduler_pass

    monkeypatch.setattr(worker_mod, "_repo_root", lambda: None)
    cadence = next(cad for cad in CADENCES if cad.name == SERVICE_NAME)
    result = run_scheduler_pass(store, host="worker", cadences=(cadence,))
    assert result.claimed == 0
    lease = next(
        lease for lease in store.scheduler_leases() if lease.name == cadence.name
    )
    assert lease.last_fired_at is None
    assert lease.last_host is None


@pytest.mark.parametrize("partial", [False, True])
def test_long_doc_reports_last_section_at_document_line(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    from precis.workers import skill_audit as worker_mod

    _light(store)
    monkeypatch.setattr(worker_mod, "_EXTRACT_DOC_CAP", 40)
    padding = "A line of introductory prose."
    doc = _skill_doc(tmp_path, "long-doc", f"{padding}\n\nUse `frobnicate`.\n")

    def extract(section: str) -> list[claims.ProseClaim] | None:
        assert len(section) <= 40
        if "frobnicate" in section:
            return [claims.ProseClaim("tool", "frobnicate", "", 1)]
        return claims.parse_extraction('{"tools":[') if partial else []

    result = run_skill_audit_pass(
        store,
        repo_root=tmp_path,
        targets=[doc],
        hub=boot(store=store),
        prose_extract=extract,
    )
    assert result.extra["incomplete"] == int(partial)
    report = read_report(store)
    assert report is not None
    (finding,) = report["stale"][0]["findings"]
    assert finding["line"] == 3
    assert "frobnicate" in finding["detail"]


def test_fire_budgets_sections_before_extracting_a_doc(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers import skill_audit as worker_mod

    _light(store)
    monkeypatch.setattr(worker_mod, "_EXTRACT_DOC_CAP", 24)
    cap = worker_mod.MAX_DOCS_PER_FIRE
    targets = [DocTarget(f"doc:{i}", text=f"Document {i}\n") for i in range(cap - 1)]
    targets.extend(
        [
            DocTarget(
                "doc:oversize", text="Defer this first line.\nAnd this second line.\n"
            ),
            DocTarget("doc:last", text="Last document\n"),
            DocTarget("doc:extra", text="Extra document\n"),
        ]
    )
    calls: list[str] = []

    def extract(section: str) -> list[claims.ProseClaim]:
        calls.append(section)
        return []

    result = run_skill_audit_pass(
        store,
        repo_root=tmp_path,
        targets=targets,
        hub=boot(store=store),
        max_docs=cap + 1,
        prose_extract=extract,
    )
    assert result.claimed == len(calls) == cap
    assert calls[-1] == "Last document\n"
    assert not any("Defer" in section or "second line" in section for section in calls)


def test_closed_gripe_suppresses_unchanged_evidence(
    store: Store, tmp_path: Path
) -> None:
    _light(store)
    doc = _skill_doc(tmp_path, "broken-fixture", _BROKEN_DOC)
    hub = boot(store=store)
    t0 = datetime(2026, 11, 20, tzinfo=UTC)
    run_skill_audit_pass(store, repo_root=tmp_path, targets=[doc], hub=hub, now=t0)
    (gid,) = _stale_gripes(store)
    store.add_tag(gid, Tag.closed("STATUS", "done"), set_by="user", replace_prefix=True)

    repeat = run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=hub, now=t0 + timedelta(days=8)
    )
    assert repeat.extra["stale"] == 1
    assert repeat.extra["gripes_filed"] == 0
    assert _stale_gripes(store) == [gid]

    assert doc.path is not None
    doc.path.write_text(_BROKEN_DOC + "\nUpdated prose.\n", encoding="utf-8")
    changed = run_skill_audit_pass(
        store, repo_root=tmp_path, targets=[doc], hub=hub, now=t0 + timedelta(days=16)
    )
    assert changed.extra["gripes_filed"] == 1


def test_proposed_diff_keeps_correction_sharing_a_line_with_a_stale_call(
    tmp_path: Path,
) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ship").write_text("#!/bin/sh\n", encoding="utf-8")
    from precis.workers import skill_audit as worker_mod

    doc = _skill_doc(tmp_path, "x", "")
    call = 'get {"path": "nope/get"}'
    text = f"Run `scripts/shipp` (see `{call}`)\n{call}\n"
    findings = [
        claims.DocFinding(1, "call", "bad", call),
        claims.DocFinding(1, "path", "dead", "scripts/shipp"),
        claims.DocFinding(2, "call", "bad", call),
    ]
    diff = worker_mod._proposed_diff(
        doc,
        text,
        findings,
        tmp_path,
        None,
        ["scripts/ship"],
    )
    assert f"+Run `scripts/ship` (see `{call}`)" in diff
    assert f"-{call}" in diff
    assert "needs a human edit" in diff
