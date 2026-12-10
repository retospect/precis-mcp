"""``diagnose_gripe`` — read-only root-cause diagnosis appended to a gripe.

Every runtime failure surfaces as a gripe, but a raw gripe says "something
in the retrieval layer broke," not "the embedder lib added in the latest
manifest bump isn't installed." The expensive rails — ``fix_gripe``
(FRONTIER, clone+build+push) and the human gripe-sweep — both start from
that raw state. This pass upgrades the gripe *in place* with a pinned root
cause + evidence anchors + a proposed-fix sketch, so whichever rail picks
it up next starts from a one-line cause instead of a blank slate. It is
the per-gripe sibling of the self-healing spine's Layer-3 doctor
(`me691477` §doctor), at its report rung. The
fix_gripe lane its ``auto-fix`` tag once fed was dropped 2026-10-02 (Reto,
td460703); the diagnosis now serves the session that fixes the gripe.

**Read-only by construction, unlike ``fix_gripe``.** The repo clone is a
throwaway scratch copy (reusing ``fix_gripe.load_config_from_env`` /
``resolve_repo_for_gripe`` for repo resolution, but with none of
``fix_gripe``'s branch/prepush-hook/push machinery — see
:func:`_git_clone_readonly`), bind-mounted **read-only** into the
container (``Mount(mode="ro")``, tighter than ``fix_gripe``'s ``rw``), and
deleted the moment the agent call returns. The model gets full
Bash/Read/Grep tool access to *browse* the clone for evidence, but can't
write to it, commit, branch, or push — the only write-back is one
``gripe_comment`` chunk on the gripe (never a fix, never a status flip).

The agent here still runs on VERBATIM, agent-filable gripe text with a
full-tool box (same threat shape as ``fix_gripe``'s gr179498 concern), so
this module reuses ``fix_gripe``'s fail-closed container-required gate
(``PRECIS_FIX_GRIPE_UNSANDBOXED_ACK``) and its check that the configured
model is a Claude model.

**Auto-promotion bridge, shipped dark.** When ``PRECIS_DIAGNOSE_AUTOPROMOTE=1``
and the model's self-reported confidence is >= 0.8, the gripe gets tagged
``OPEN:auto-fix`` — the key ``workers.backlog_groom``'s selection filter
reads to mint a dispatchable ``fix_gripe`` todo. Unset (the default),
diagnosis never tags anything.

Registered as a dispatch-protocol plugin (``spec.dispatch``) under
``claude_inproc`` — see ``precis.workers.job_types`` for the protocol.
The minting half (select undiagnosed open gripes, cap the fan-out, dedup
by idem_key) is :mod:`precis.workers.diagnose_scan`, dark until its
``service_config`` priority is raised (its one switch; no env var).

**On core** (``gripe`` in ``PRECIS_CORE_KINDS`` and ``PRECIS_JOB_RUN=1``,
see :func:`layout`) the job reads the gripe and writes its result on core
content and never touches the frozen tables. It writes before it spends:
before the clone and before the model call it checks that ``gripe_ops`` has a
core writer and that the gripe is a live, open core gripe with no diagnosis
yet, and otherwise finishes ``cancelled`` with the reason in a ``job_event``
and no model call. The model's text is masked once, then written as a
``job_result`` under the gripe before any comment is tried; every later step
(the comment, a reclaim, a deferred retry, an explicit retry with fresh
scratch data) reads that result before checking the model or the sandbox, so
none pays twice. The comment and tag go through ``gripe_ops`` (see
``_WRITER``), which checks under the gripe's lock that it is still open and
undiagnosed; this module has no gripe writer of its own.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from precis.utils.claude_agent import (
    AgentResult,
    ClaudeAgentError,
    ContainerRequiredError,
)
from precis.utils.llm.router import Tier, is_claude_model, resolve_model
from precis.utils.secret_scan import mask_secrets
from precis.workers.executors._common import append_chunk as _append_chunk
from precis.workers.job_types import JobTypeSpec
from precis.workers.job_types.fix_gripe import (
    _UNSANDBOXED_ACK_ENV,
    _restricted_env,
    _unsandboxed_ack,
    load_config_from_env,
    resolve_repo_for_gripe,
)

log = logging.getLogger(__name__)

# ── Declared metadata (read by the dispatcher and the runner) ──────

PARAMS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"gripe_id": {"type": "integer"}},
    "required": ["gripe_id"],
    "additionalProperties": False,
}

COMPATIBLE_EXECUTORS: frozenset[str] = frozenset({"claude_inproc"})

#: Same host capabilities fix_gripe needs — a clone dir, git, the claude
#: binary, and the mounted claude config (§13 container path).
REQUIRES: frozenset[str] = frozenset(
    {"claude_bin", "git", "clones_dir", "claude_config_mount"}
)

DESCRIPTION: str = (
    "Clone the repo read-only, ask claude for a structured root-cause "
    "diagnosis of a gripe, and append it as a gripe_comment. Never "
    "fixes, branches, pushes, or flips the gripe's STATUS."
)

_GRIPE_COMMENT_KIND = "gripe_comment"
_DIAGNOSIS_PREFIX = "DIAGNOSIS (auto, job {job_id}):"
#: The literal head of the comment a live diagnosis leaves, up to the job id:
#: what "this gripe is diagnosed" means on the old tables and on core alike
#: (diagnoses from before the copy exist only as such comments).
DIAGNOSIS_MARKER = _DIAGNOSIS_PREFIX.split("{", 1)[0].strip()
#: The ``job_result`` kind of a saved diagnosis, written under the gripe.
_RESULT_KIND = "gripe.diagnosis"
#: Wait before a run whose comment write failed after the model call tries
#: again; the retry reads the saved result and makes no second call.
_WRITE_RETRY = timedelta(minutes=5)
_CONFIDENCE_RE = re.compile(r"Confidence:\s*([01](?:\.\d+)?)", re.IGNORECASE)

#: Iff PRECIS_DIAGNOSE_AUTOPROMOTE=1 AND confidence >= this threshold, the
#: gripe gets tagged OPEN:auto-fix (backlog_groom's selection-filter key).
_AUTOPROMOTE_ENV = "PRECIS_DIAGNOSE_AUTOPROMOTE"
_AUTOPROMOTE_THRESHOLD = 0.8
#: Public — backlog_groom imports this to build its OPEN:auto-fix selection
#: filter, so the tag string has exactly one owner.
AUTOFIX_TAG = "auto-fix"


class LayoutRefused(RuntimeError):
    """The scan or the job runs against a mix of old and core layouts."""


def layout(store: Any) -> str:
    """``"core"`` or ``"old"``: where the scan and the job read and write.

    The one check at the top of the scan and of the job, and the one refusal
    text. Core needs both switches, ``gripe`` in ``PRECIS_CORE_KINDS`` (the
    gripe, its comments and tags) and ``PRECIS_JOB_RUN=1`` (the mint and the
    run); one without the other would read one layout and write the other,
    and neither switch on a copied database would use frozen tables.
    """
    from precis import jobapi
    from precis.todocore import read as todocore_read

    gripe = todocore_read.on_core("gripe")
    runs = jobapi.on_run()
    if gripe and runs:
        return "core"
    if gripe or runs:
        raise LayoutRefused(
            "diagnose_gripe needs both gripe in PRECIS_CORE_KINDS and "
            f"PRECIS_JOB_RUN=1; this process has gripe {'on' if gripe else 'off'} "
            f"core and job.run {'on' if runs else 'off'}"
        )
    from precis.content import is_copied

    if is_copied(store):
        raise LayoutRefused(
            "diagnose_gripe: this database was copied to the new layout but "
            "neither gripe in PRECIS_CORE_KINDS nor PRECIS_JOB_RUN=1 is set; "
            "the old tables are frozen"
        )
    return "old"


def _autopromote_enabled() -> bool:
    """Whether an operator opted into confidence-gated auto-fix tagging.

    Default off — diagnosis is a report-only pass until this is set;
    mirrors fix_gripe's ``_unsandboxed_ack``-style boolean env parse.
    """
    return os.environ.get(_AUTOPROMOTE_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _parse_confidence(text: str) -> float | None:
    """Pull ``Confidence: 0.NN`` out of the model's reply, or ``None``.

    Accepts the first match in range ``[0, 1]``; anything else (missing,
    malformed, out of range) degrades to ``None`` rather than raising —
    a diagnosis that forgot the confidence line is still worth keeping.
    """
    m = _CONFIDENCE_RE.search(text)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    return val if 0.0 <= val <= 1.0 else None


# ── Prompt composition ────────────────────────────────────────────


def _compose_prompt(*, ref_title: str, blocks: list[Any]) -> str:
    """Build the prompt fed to ``claude -p`` from the gripe timeline.

    Shape mirrors ``fix_gripe._compose_prompt`` (BODY + numbered COMMENTs,
    timeline order) but asks for a structured ``DIAGNOSIS:`` block instead
    of a fix, and is explicit that the clone is read-only scratch space,
    not a workspace to edit.
    """
    lines: list[str] = []
    lines.append(
        "You are diagnosing a bug report in the precis-mcp repository. "
        "You have a disposable, READ-ONLY clone to investigate — do NOT "
        "edit, commit, branch, or push anything. Your job is to pin down "
        "the root cause, not to fix it."
    )
    lines.append("")
    lines.append("BUG REPORT (gripe body + comments, in timeline order):")
    lines.append("")
    for i, block in enumerate(blocks):
        if i == 0:
            lines.append(f"BODY: {block.text}")
        else:
            lines.append(f"COMMENT {i}: {block.text}")
    lines.append("")
    lines.append("TASK:")
    lines.append(
        "- Investigate the cloned repo (Read/Grep/Bash for inspection only) "
        "to find the actual cause — don't guess from the bug report alone."
    )
    lines.append("- Reply with EXACTLY one block in this shape, nothing else:")
    lines.append("")
    lines.append("DIAGNOSIS:")
    lines.append("Root cause: <one or two sentences>")
    lines.append(
        "Evidence: <durable file anchors (path + symbol/anchor, not just a "
        "line number) that support the cause>"
    )
    lines.append("Proposed fix: <a short sketch — no diff, no patch>")
    lines.append("Confidence: 0.NN")
    lines.append("")
    lines.append(
        "Confidence is your calibrated probability (0.00-1.00) that the "
        "root cause above is correct."
    )
    return "\n".join(lines)


# ── Subprocess + git plumbing (read-only subset of fix_gripe's) ────


def _git_clone_readonly(repo_dir: Path, dest: Path) -> None:
    """Clone ``repo_dir`` into ``dest`` — no branch, no hooks, no push.

    Same ``--local --no-hardlinks`` shape as
    ``fix_gripe._git_clone_and_branch`` (protects the source repo's
    working tree from a concurrent-modification race), minus the
    ``checkout -b`` — diagnose_gripe never commits, so there is nothing
    to branch for. The clone is discarded by the caller once the agent
    call returns (see :func:`_dispatch`).
    """
    subprocess.run(
        ["git", "clone", "--local", "--no-hardlinks", str(repo_dir), str(dest)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


#: Ambient project config ``claude -p`` auto-loads from its cwd when
#: ``--bare`` is absent: the project brief (memory) and the ``.claude``
#: directory (settings, hooks, agents, skills).
_AMBIENT_PROJECT_CONFIG = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude")


def _strip_ambient_project_config(clone_dir: Path) -> None:
    """Delete the auto-discovered project config from a throwaway clone.

    ``--bare`` bundles two unrelated behaviours: it forces
    ``ANTHROPIC_API_KEY`` auth **and** it skips "hooks, LSP, plugin sync,
    attribution, auto-memory, keychain reads, and CLAUDE.md auto-discovery"
    (``claude --help``). Authing off the subscription OAuth token means
    dropping the flag, which would switch that discovery back on — and this
    agent's cwd is a clone of *this very repo*, so it would auto-load
    precis-mcp's own project brief as memory and its ``.claude`` hooks as
    executable PreToolUse/SessionStart shims, inside the container. Neither
    belongs in an isolated read-only diagnosis run; both are ambient context
    the ``--bare`` era never had.

    Deleting them from the clone (throwaway, ``--local``, discarded by
    ``_dispatch``, never committed, mounted ``ro``) restores the old
    contract on the only axis that matters. The clone's ``git status`` shows
    the deletions — harmless for a run that never commits.
    """
    for name in _AMBIENT_PROJECT_CONFIG:
        target = clone_dir / name
        try:
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        except OSError:  # pragma: no cover — best-effort hygiene
            log.warning("diagnose_gripe: could not strip %s from clone", name)


def _spawn_claude(
    *, model: str, clone_dir: Path, prompt: str, timeout_s: float
) -> AgentResult:
    """Run the diagnosis agent through the ``call_claude_agent`` chokepoint.

    Mirrors ``fix_gripe._spawn_claude``'s isolation shape —
    ``env_base=_restricted_env(...)`` (no DB creds), ``egress='api-only'``
    — and its ``require_container=not _unsandboxed_ack()`` fail-closed gate
    (gr179498): this agent also gets full Bash/Read tool access on VERBATIM,
    agent-filable gripe text, so it reuses the same operator ack rather than
    a bespoke one. The one difference: the clone mount is ``mode="ro"``
    (fix_gripe's is ``"rw"``, since it needs to commit) — diagnose_gripe
    never writes to its clone, so the container structurally can't either.

    **Auth** prefers the subscription OAuth token and falls back to the
    metered API key. ``bare`` tracks that choice because it *is* the choice:
    ``--bare`` auth is "strictly ANTHROPIC_API_KEY … OAuth and keychain are
    never read" (``claude --help``), and upstream
    ``call_claude_agent`` derives the container's secret-by-key channel from
    it (``container_mode = "api" if bare else agent_run_mode()``). So a
    token-authed run must drop the flag — and with it ``--bare``'s
    suppression of CLAUDE.md/hook discovery, which
    :func:`_strip_ambient_project_config` restores by hand.
    """
    from precis.utils.claude_agent import call_claude_agent
    from precis.utils.claude_oauth import ENV_VAR as OAUTH_ENV_VAR
    from precis.workers.envelope import Envelope
    from precis.workers.executors.agent_container import Mount

    env_base = _restricted_env(clone_dir, prefer_oauth=True)
    oauth = bool(env_base.get(OAUTH_ENV_VAR))
    if not oauth and "ANTHROPIC_API_KEY" not in env_base:
        raise RuntimeError(
            "diagnose_gripe: no usable credential — set CLAUDE_CODE_OAUTH_TOKEN "
            "(subscription auth, preferred) or ANTHROPIC_API_KEY in the secrets "
            "vault. The container reaches neither the keychain nor an "
            "interactive login, so one of the two must be passed in by key."
        )
    if oauth:
        _strip_ambient_project_config(clone_dir)
    # write axis is moot (mcp_config=None below — no MCP server, so no DB
    # reachable regardless); egress must stay reachable for the LLM call
    # itself. Mirrors fix_gripe._spawn_claude's envelope rationale.
    envelope = Envelope(egress="api-only", write="full", return_="full")
    mounts = (
        Mount(host_path=str(clone_dir), container_path=str(clone_dir), mode="ro"),
    )
    return call_claude_agent(
        prompt,
        model=model,
        bare=not oauth,
        env_base=env_base,
        cwd=clone_dir,
        mounts=mounts,
        workdir=str(clone_dir),
        envelope=envelope,
        require_container=not _unsandboxed_ack(),
        timeout_s=timeout_s,
        # No MCP server — diagnose_gripe never reaches the precis DB; its
        # only output channel is the returned text.
        mcp_config=None,
        # Cost, turns and tokens come only from stream-json's result event;
        # the text default left _record_agent_cost writing nulls (job
        # 464075, the first post-deploy run, 2026-10-03).
        output_format="stream-json",
    )


def _record_agent_cost(
    ctx: Any, result: Any, *, model: str, prompt: str, gripe_id: int
) -> None:
    """Keep one agent run's spend: ``cost_usd``/``turns_used``/``duration_s``
    on the job meta, plus one ``llm_call_log`` row (``source='diagnose_gripe'``).

    ``call_claude_agent`` bypasses the router, so nothing else ledgers this
    run — before this, ~30 runs/day spent OAuth quota no table could see
    (monitors-that-go-quiet, 2026-10-02). Best-effort: a ledger hiccup must
    never fail a diagnosis whose comment is about to land.
    """
    from precis import route_log
    from precis.utils.llm.router import Transport

    text = (result.final_text or "").strip()
    try:
        ctx.set_meta(
            cost_usd=result.cost_usd,
            turns_used=result.turns_used,
            duration_s=round(result.duration_s, 1),
        )
    except Exception:
        log.debug("diagnose_gripe: cost meta write failed", exc_info=True)
    route_log.record_call(
        route_log.LlmCallRecord(
            source="diagnose_gripe",
            tier=Tier.BIG.value,
            transport=Transport.CLAUDE_AGENT.value,
            model=model,
            tools_needed=True,
            request_text=prompt,
            response_text=text,
            cost_usd=result.cost_usd,
            turns_used=result.turns_used,
            duration_ms=int(result.duration_s * 1000),
            errored=not text,
            error=None if text else "empty diagnosis",
            data_parsed=None,
            ref_id=gripe_id,
            placement="cloud",
            features={"job_id": ctx.ref_id},
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cache_read_tokens=result.cache_read_tokens,
            cache_creation_tokens=result.cache_creation_tokens,
        ),
        store=ctx.store,
    )


# ── Core layout: check, write, finish ───────────────────────────────


def _refuse(ctx: Any, reason: str) -> None:
    """Finish ``cancelled`` with the named reason and no spend."""
    log.warning("diagnose_gripe: refused: %s", reason)
    ctx.append_chunk("job_event", f"diagnose_gripe refused: {reason}.")
    ctx.set_status("cancelled")


def _core_target(store: Any, gripe_id: int) -> tuple[Any, list[Any]] | str:
    """The live open core gripe and its timeline blocks, or why it cannot be
    written: the check the job makes before it clones or calls the model."""
    from precis.todocore import comments, read, status

    with store.pool.connection() as conn:
        content = read.reader(conn)
        row = read.one(content, gripe_id)
        if row is None or row.type != "gripe":
            return f"gripe gr{gripe_id} not found on core"
        if row.retired_at is not None:
            return f"gripe gr{gripe_id} is retired on core"
        state = status.status_or_open(row)
        if state != "open":
            return f"gripe gr{gripe_id} is not open on core (status {state})"
        pieces = comments.pieces(content, gripe_id, _GRIPE_COMMENT_KIND)
    texts = [str(piece.text or "") for piece in pieces]
    if any(text.startswith(DIAGNOSIS_MARKER) for text in texts):
        return f"gripe gr{gripe_id} already carries a diagnosis"
    body = SimpleNamespace(text=str(row.text or ""))
    return row, [body, *(SimpleNamespace(text=text) for text in texts)]


#: ``gripe_ops``' core writer the job needs (gr8887901 is making the gripe
#: operations work on core; this module adds no writer of its own)::
#:
#:     comment_open_gripe(store, gid, text, *, tag=None, unless_startswith=None) -> str
#:
#: Under the gripe's lock on core it returns ``gone`` (missing or retired),
#: ``not open`` (STATUS is not open), ``already`` (a comment with exactly this
#: text is there, the replay case: it still adds ``tag`` while the gripe is
#: open), ``diagnosed`` (another comment starts with ``unless_startswith``)
#: or, after writing the comment and then ``tag`` if given, ``written``.
_WRITER = "comment_open_gripe"
_NO_WRITER = (
    f"gripe_ops has no core writer for a diagnosis yet ({_WRITER}, gr8887901); "
    "a second gripe writer here is ruled out"
)


def _core_writer() -> Callable[..., str] | None:
    """``gripe_ops``' core diagnosis writer, or None while it does not exist."""
    from precis.utils import gripe_ops

    writer = getattr(gripe_ops, _WRITER, None)
    return writer if callable(writer) else None


def has_core_writer() -> bool:
    """Whether a core run could write its diagnosis; the scan's dry run reads it."""
    return _core_writer() is not None


def _saved_result(store: Any, gripe_id: int) -> tuple[str, int | None] | None:
    """The newest saved diagnosis of this gripe, ``(text, run)``, or None.

    The ``job_result`` record under the gripe outlives the run that paid for
    it: a reclaim, a deferred retry and an explicit retry (fresh scratch
    data) all find it here before any spend."""
    from precis.todocore import read

    with store.pool.connection() as conn:
        rows = read.reader(conn).find(
            types="job_result",
            under=gripe_id,
            where={"kind": _RESULT_KIND},
            order="-created",
            limit=1,
            mark=None,
        )
    assert isinstance(rows, list)
    for row in rows:
        text = str(row.text or "").strip()
        run = row.data.get("run") if isinstance(row.data, dict) else None
        if text:
            return text, run if isinstance(run, int) else None
    return None


def _save_result(ctx: Any, gripe_id: int, text: str, model: str) -> bool:
    """Write the paid ``text`` as a ``job_result`` under the gripe, now, in its
    own transaction (``ctx.result`` only lands with the success transition,
    so a crash before it would lose the spend)."""
    from precis import jobapi, jobrun
    from precis.workers import run_state

    try:
        with ctx.store.pool.connection() as conn, conn.transaction():
            made = jobrun.result(
                conn,
                ctx.ref_id,
                run_state._holder(),
                "job_result",
                jobapi.WORKER_ACTOR,
                title=f"diagnosis of gr{gripe_id}",
                text=text,
                data={
                    "kind": _RESULT_KIND,
                    "run": ctx.ref_id,
                    "gripe_id": gripe_id,
                    "model": model,
                },
                under=gripe_id,
            )
    except Exception:
        log.warning("diagnose_gripe: result save failed", exc_info=True)
        return False
    return made is not None


def _finish_core(ctx: Any, gripe_id: int, text: str, *, run: int) -> None:
    """Write the saved diagnosis ``text`` (job ``run``'s) through
    ``gripe_ops`` and end this run.

    A write that fails after the paid call parks the run to try again; the
    text is already a ``job_result`` under the gripe, so no retry spends."""
    writer = _core_writer()
    if writer is None:
        _refuse(ctx, _NO_WRITER)
        return
    confidence = _parse_confidence(text)
    comment = f"{_DIAGNOSIS_PREFIX.format(job_id=run)}\n{text}"
    tag = (
        AUTOFIX_TAG
        if confidence is not None
        and confidence >= _AUTOPROMOTE_THRESHOLD
        and _autopromote_enabled()
        else None
    )
    try:
        outcome = writer(
            ctx.store,
            gripe_id,
            comment,
            tag=tag,
            unless_startswith=DIAGNOSIS_MARKER,
        )
    except Exception as exc:
        note = f"diagnose_gripe: diagnosis saved under gr{gripe_id}, comment write failed: {exc}"
        log.warning("%s", note, exc_info=True)
        if not ctx.defer(datetime.now(UTC) + _WRITE_RETRY, note):
            ctx.record_failure(note)
        return
    if confidence is not None:
        ctx.set_meta(confidence=confidence)
    if outcome in ("written", "already"):
        ctx.append_chunk(
            "job_summary",
            f"Diagnosed gripe:{gripe_id} (confidence="
            f"{confidence if confidence is not None else 'unknown'}).",
        )
    else:
        # The gripe closed, was retired or was diagnosed meanwhile: nothing
        # is written to it, the paid text stays as its job_result.
        ctx.append_chunk(
            "job_summary",
            f"Diagnosis of gripe:{gripe_id} kept as a job_result, not commented: "
            f"{outcome}.",
        )
    ctx.set_status("succeeded")


# ── Dispatch (plugin protocol, claude_inproc) ───────────────────────


def _dispatch(ctx: Any, spec: Any) -> None:
    """Plugin dispatcher: clone read-only, diagnose, write back, done.

    Terminal outcomes:

    * malformed params / gripe not found / no repo config / empty body /
      clone failure / agent failure / empty reply → ``ctx.record_failure``
      (``STATUS:failed``).
    * a non-Claude model selected for the Claude harness or the
      gr179498 fail-closed container gate → ``STATUS:cancelled`` (a clean
      skip, not a failure — same disposition ``fix_gripe.run`` uses for
      both).
    * a written diagnosis → ``ctx.set_status("succeeded")`` (the gripe
      comment always lands before this).
    """
    params = (ctx.meta or {}).get("params") or {}
    try:
        gripe_id = int(params["gripe_id"])
    except (KeyError, TypeError, ValueError) as exc:
        ctx.record_failure(f"diagnose_gripe: malformed params ({exc})")
        return

    try:
        on_core = layout(ctx.store) == "core"
    except LayoutRefused as exc:
        _refuse(ctx, str(exc))
        return

    if on_core:
        if _core_writer() is None:
            _refuse(ctx, _NO_WRITER)
            return
        saved = _saved_result(ctx.store, gripe_id)
        if saved is not None:
            # An earlier run already paid (a reclaim, a deferred or an explicit
            # retry): write that text, never call the model again.
            _finish_core(ctx, gripe_id, saved[0], run=saved[1] or ctx.ref_id)
            return

    model = os.environ.get("PRECIS_DIAGNOSE_CLAUDE_MODEL") or resolve_model(Tier.BIG)
    if not is_claude_model(model):
        ctx.append_chunk(
            "job_event",
            f"diagnose_gripe skipped: Claude harness requires a Claude model, got {model!r}",
        )
        ctx.set_status("cancelled")
        return

    if on_core:
        target = _core_target(ctx.store, gripe_id)
        if isinstance(target, str):
            _refuse(ctx, target)
            return
        row, blocks = target
        ref_title = str(row.title or "")
        # resolve_repo_for_gripe reads repo: tags through ``tags_for``.
        repo_store: Any = SimpleNamespace(tags_for=lambda _id: list(row.tags))
    else:
        ref = ctx.store.get_ref(kind="gripe", id=gripe_id)
        if ref is None:
            ctx.record_failure(f"diagnose_gripe: gripe id={gripe_id} not found")
            return
        ref_title = ref.title
        repo_store = ctx.store

    try:
        cfg = load_config_from_env()
    except RuntimeError as exc:
        ctx.record_failure(f"diagnose_gripe: {exc}")
        return
    try:
        repo_dir = resolve_repo_for_gripe(repo_store, gripe_id, cfg)
    except ValueError as exc:
        ctx.record_failure(f"diagnose_gripe: {exc}")
        return

    # gr179498 fail-closed gate, reused verbatim from fix_gripe: this agent
    # also gets full Bash/Read tool access on VERBATIM, agent-filable
    # gripe text, so a host with no containerized agent path refuses
    # unless an operator has explicitly acked running unsandboxed.
    from precis.workers.executors import agent_container as _agent_container

    container_ready = (
        _agent_container.container_agent_enabled()
        and _agent_container.container_capability_ok()
    )
    if not container_ready and not _unsandboxed_ack():
        log.warning(
            "diagnose_gripe: refusing gripe:%d — no containerized agent path "
            "available and unsandboxed run not acked (gr179498)",
            gripe_id,
        )
        # Name the failing leg (token / daemon / image / timeout / latch): a
        # uniform skip text hid an 8-day 90% skip rate on the agent host (gr346813).
        why = _agent_container.container_unavailable_reason()
        ctx.append_chunk(
            "job_event",
            "diagnose_gripe skipped: no containerized agent path available "
            f"and {_UNSANDBOXED_ACK_ENV} is unset (gr179498 fail-closed)"
            + (f" — {why}" if why else "")
            + ".",
        )
        ctx.set_status("cancelled")
        return

    if not on_core:
        blocks = ctx.store.chunks.list_chunks_for_ref(gripe_id)
    if not blocks:
        ctx.record_failure(f"diagnose_gripe: gripe id={gripe_id} has no body chunk")
        return
    prompt = _compose_prompt(ref_title=ref_title, blocks=blocks)

    clone_dir = cfg.work_dir / "diagnose_clones" / f"gripe_{gripe_id}"
    if clone_dir.exists():
        shutil.rmtree(clone_dir)
    clone_dir.parent.mkdir(parents=True, exist_ok=True)

    try:
        _git_clone_readonly(repo_dir, clone_dir)
    except subprocess.CalledProcessError as exc:
        ctx.record_failure(f"diagnose_gripe: clone failed: {exc.stderr or exc}")
        return

    timeout_s = float(os.environ.get("PRECIS_DIAGNOSE_TIMEOUT_SECONDS", "900"))

    try:
        result = _spawn_claude(
            model=model, clone_dir=clone_dir, prompt=prompt, timeout_s=timeout_s
        )
    except (ValueError, ContainerRequiredError, ClaudeAgentError, RuntimeError) as exc:
        if getattr(exc, "host_at_capacity", False):
            # ``admission.hold`` refused the launch — the host's wait, not
            # the gripe's fault: park this job to the capacity horizon
            # instead of recording a failure bubble (gr746113).
            from precis.utils.llm import failure as _failure

            if ctx.defer(
                datetime.now(UTC) + _failure.DEFAULT_HORIZON["rate"],
                f"diagnose_gripe: deferred, host at capacity: {exc}",
            ):
                return
        ctx.record_failure(f"diagnose_gripe: agent failed: {exc}")
        return
    finally:
        # Disposable — the clone is never needed again once the agent
        # call returns (success or failure alike).
        shutil.rmtree(clone_dir, ignore_errors=True)

    # Masked once: the saved result, the comment and every replay carry the
    # same text, so a credential the model quotes is written nowhere and a
    # replay's comment is identical to the first.
    text = mask_secrets((result.final_text or "").strip())
    _record_agent_cost(ctx, result, model=model, prompt=prompt, gripe_id=gripe_id)
    if not text:
        ctx.record_failure("diagnose_gripe: empty diagnosis")
        return

    if on_core:
        # The paid text is saved under the gripe before any write is tried.
        if not _save_result(ctx, gripe_id, text, model):
            ctx.append_chunk("job_event", f"diagnosis could not be saved:\n{text}")
            ctx.record_failure("diagnose_gripe: diagnosis could not be saved")
            return
        _finish_core(ctx, gripe_id, text, run=ctx.ref_id)
        return

    confidence = _parse_confidence(text)
    comment = f"{_DIAGNOSIS_PREFIX.format(job_id=ctx.ref_id)}\n{text}"
    with ctx.store.pool.connection() as conn:
        _append_chunk(ctx.store, gripe_id, _GRIPE_COMMENT_KIND, comment, conn=conn)
        conn.commit()

    if confidence is not None:
        ctx.set_meta(confidence=confidence)
        if confidence >= _AUTOPROMOTE_THRESHOLD and _autopromote_enabled():
            from precis.store.types import Tag

            ctx.store.add_tag(gripe_id, Tag.open(AUTOFIX_TAG), set_by="system")

    ctx.append_chunk(
        "job_summary",
        f"Diagnosed gripe:{gripe_id} (confidence="
        f"{confidence if confidence is not None else 'unknown'}).",
    )
    ctx.set_status("succeeded")


SPEC = JobTypeSpec(
    name="diagnose_gripe",
    params_schema=PARAMS_SCHEMA,
    compatible_executors=COMPATIBLE_EXECUTORS,
    requires=REQUIRES,
    description=DESCRIPTION,
    dispatch=_dispatch,
)


def load() -> JobTypeSpec:
    return SPEC


__all__ = [
    "COMPATIBLE_EXECUTORS",
    "DESCRIPTION",
    "PARAMS_SCHEMA",
    "REQUIRES",
    "SPEC",
    "load",
]
