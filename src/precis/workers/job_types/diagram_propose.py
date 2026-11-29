"""``diagram_propose`` job_type — one autonomous diagram draw-with-me turn.

Given a target diagram (a ``figure`` or ``mermaid`` ref), an instruction, and
optional seed handles, this runs one turn of the shared
:func:`precis.diagram.turn.run_turn` loop against the real model. Unlike
``cad_propose`` / ``structure_propose`` (propose-only — they write a proposal a
human applies later), the diagram turn loop **is** the apply mechanism: it
edits the diagram source in place, reconciles the node→chunk bindings, and
appends a turn chunk. So a ``diagram_propose`` job **builds or verifies the
diagram directly**, owned by the diagram artifact (compute lane, the intent-vs-compute job lanes —
figure/mermaid opt in via ``KindSpec.can_own_jobs``).

The two driving scenarios (design doc §"How a tick builds it"):

- **Build from scratch** — seeds are the reading material ("here's another
  view, a CAD cross-section, 5 chunks"); the model drafts the diagram and emits
  the bindings in one turn.
- **Verify as it stands** — no/updated seeds; the model checks the diagram
  against the linked sources (already in the turn's prepared context) and fixes
  drift.

The model call is injected into the turn loop's ``claude_fn`` seam. By default
this tick runs the **agentic** drawer (:func:`precis.diagram.agent.build_agentic_claude_fn`
— a tool-using ``claude -p`` session that ``search``/``get``s the corpus and
reaches external craft sources *before* it draws, then returns the loop's reply
JSON), so a figure commissioned by a document finds and binds its own sources
instead of relying on the (still-supported, optional) seed handles. It gates on
``PRECIS_MCP_CONFIG`` being present — where the precis MCP tools are unreachable
it degrades to the single-shot web fn (``_default_claude``) — and honours an
explicit ``PRECIS_DIAGRAM_AGENTIC=0/1`` override. Either way the call routes
through the LLM router, where the resolved model selects the wire and a
model failure degrades to a chat-only turn (the loop's ``_safe_call``), never a
crash.
"""

from __future__ import annotations

import json
import logging
import os
from math import isfinite
from typing import TYPE_CHECKING, Any

from precis.workers.job_types import JobTypeSpec

if TYPE_CHECKING:
    from precis.store.store import Store
    from precis.store.types import ResolvedHandle

log = logging.getLogger(__name__)

#: Cap on an inlined seed body — keep the prompt bounded.
_SEED_WORDS = 300

PARAMS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["figure", "mermaid"]},
        "ref_id": {"type": "integer"},
        "instruction": {"type": "string", "minLength": 1},
        "seeds": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["kind", "ref_id", "instruction"],
    "additionalProperties": True,
}
COMPATIBLE_EXECUTORS = frozenset({"claude_inproc"})
REQUIRES = frozenset({"claude_bin"})
DESCRIPTION = (
    "Run one figure/mermaid draw-with-me turn against the model — build or "
    "verify the diagram from seed chunks and reconcile node→chunk bindings."
)


def compose_message(store: Store, instruction: str, seeds: list[str]) -> str:
    """Inline one SVG or up to 300 words of cited text per seed."""
    instruction = instruction.strip()
    if not seeds:
        return instruction
    parts = [
        instruction,
        "",
        "## Reading material (build the diagram faithfully from these)",
    ]
    for h in seeds:
        h = h.strip()
        if not h:
            continue
        try:
            ref = store.resolve_handle(h)
            if ref is None:
                parts.append(f"### {h} (could not resolve)")
                continue
            if ref.kind in ("figure", "cad"):
                svg = _seed_svg(store, ref)
                parts.append(f"### {h} — {ref.kind}:{ref.public_id}\n{svg}")
                continue
            chunk = store.drafts.universal_chunk(h) if ref.chunk_id else None
            if chunk and chunk["text"].strip():
                excerpt = " ".join(chunk["text"].split()[:_SEED_WORDS])
                parts.append(f"### {h}\n{excerpt}")
            else:
                parts.append(f"### {h} — {ref.kind}:{ref.public_id}")
        except Exception:
            log.debug("diagram seed %s unavailable", h, exc_info=True)
            parts.append(f"### {h} (source unavailable)")
    return "\n".join(parts)


def _seed_svg(store: Store, ref: ResolvedHandle) -> str:
    if ref.kind == "figure":
        from precis.figure.svg import SVG_LANG

        source = next(
            c.text
            for c in store.drafts.reading_order(ref.ref_id, kind="figure")
            if c.chunk_kind == SVG_LANG.source_kind
        )
        return SVG_LANG.sanitize(source)

    from precis.cad.inspect import cad_field, section_field
    from precis.cad.scene import build_design
    from precis.cad_resolve import design_resolver

    spec, _ = store.cad_load(ref.ref_id)
    design = build_design(spec, resolve=design_resolver(store))
    field = cad_field(design, design.whole())
    lo, hi = field.aabb
    mid_z = (lo[2] + hi[2]) / 2
    width, height = hi[0] - lo[0], hi[1] - lo[1]
    coarse = max(width, height) / 256
    if coarse <= 0:
        raise ValueError("CAD section has no extent")

    # Section planes come from the geometry: one through the middle of each
    # solid's own z extent, so a thin or separated body is cut where it is
    # rather than wherever a fixed pitch happens to land. The assembly itself
    # is sectioned (not the bodies alone) so cuts and booleans still apply.
    heights: list[float] = []
    thinnest = float("inf")
    for instance in design.instances.values():
        lower, upper = instance.placed.aabb()
        if not all(isfinite(v) for v in (*lower, *upper)):
            continue
        for axis in range(3):
            if upper[axis] > lower[axis]:
                thinnest = min(thinnest, upper[axis] - lower[axis])
        bottom, top = max(lo[2], lower[2]), min(hi[2], upper[2])
        if bottom < top:
            z = (bottom + top) / 2
            if all(abs(z - seen) > coarse / 8 for seen in heights):
                heights.append(z)
    # Resolve the thinnest body with a few samples, within a bounded grid.
    pitch = max(min(coarse, thinnest / 4), coarse / 2)
    planes: list[tuple[float, Any]] = []
    for z in sorted(heights) or [mid_z]:
        section = section_field(
            field, origin_m=(0, 0, z), normal_m=(0, 0, 1), pitch_m=pitch
        )
        if section.loops:
            planes.append((z, section))
    if not planes:
        raise ValueError("CAD section does not intersect sampled material")
    # Lay the planes out side by side: sections share the assembly's XY frame,
    # so drawn at one origin same-footprint bodies would cover each other.
    gap = max(width, height) / 10
    groups = "".join(
        f'<g transform="translate({i * (width + gap):.8g} 0)">'
        f"<title>CAD cross-section at z={z:.6g} m</title>"
        '<path fill-rule="evenodd" d="'
        + " ".join(
            "M " + " L ".join(f"{x:.8g} {-y:.8g}" for x, y, _ in loop.points_m) + " Z"
            for loop in section.loops
        )
        + '"/></g>'
        for i, (z, section) in enumerate(planes)
    )
    total = len(planes) * width + (len(planes) - 1) * gap
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="{lo[0]:.8g} {-hi[1]:.8g} {total:.8g} {height:.8g}">'
        f"{groups}</svg>"
    )


def _agentic_enabled() -> bool:
    """Whether this tick should run the **agentic** drawer (L3 — a tool-using
    ``claude -p`` session that reads/binds its own sources) rather than the
    single-shot web fn.

    ``PRECIS_DIAGRAM_AGENTIC`` is an explicit override (``1``/``0``); unset, it
    auto-enables whenever ``PRECIS_MCP_CONFIG`` names an existing file, since the
    agentic fn is only useful when the precis MCP tools are actually reachable.
    So it lights up wherever the agent-profile worker runs (which sets
    ``PRECIS_MCP_CONFIG``) and stays dark — degrading to single-shot — elsewhere.
    """
    raw = os.environ.get("PRECIS_DIAGRAM_AGENTIC")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in ("1", "true", "yes", "on")
    from precis.diagram.agent import _mcp_config_path

    return _mcp_config_path() is not None


def _run_turn(
    kind: str,
    store: Store,
    ref: Any,
    message: str,
    *,
    instruction: str,
    agentic: bool = False,
) -> Any:
    """Dispatch to the right turn shim. When ``agentic``, inject the tool-using
    drawer (:func:`precis.diagram.agent.build_agentic_claude_fn`) so the turn
    can ``search``/``get`` the corpus and reach external craft sources before it
    draws; otherwise the shim's single-shot ``_default_claude`` runs."""
    if kind == "figure":
        from precis.figure.turn import run_turn
    else:
        from precis.mermaid.turn import run_turn
    claude_fn = None
    if agentic:
        from precis.diagram.agent import build_agentic_claude_fn

        claude_fn = build_agentic_claude_fn(source=f"diagram_propose:{kind}")
    return run_turn(
        store, ref, message, claude_fn=claude_fn, context_instruction=instruction
    )


def _dispatch(ctx: Any, spec: Any) -> None:
    """Plugin dispatcher (claude_inproc): resolve the diagram, compose the
    seed-augmented message, run one turn (which mutates the diagram + bindings),
    and record the outcome."""
    params = (ctx.meta or {}).get("params") or {}
    try:
        kind = str(params["kind"]).strip()
        ref_id = int(params["ref_id"])
        instruction = str(params["instruction"]).strip()
    except (KeyError, TypeError, ValueError) as exc:
        ctx.record_failure(f"diagram_propose: malformed params ({exc})")
        return
    if kind not in ("figure", "mermaid"):
        ctx.record_failure(f"diagram_propose: unsupported kind {kind!r}")
        return
    if not instruction:
        ctx.record_failure("diagram_propose: empty instruction")
        return
    seeds = [str(s) for s in (params.get("seeds") or [])]

    ref = ctx.store.get_ref(kind=kind, id=ref_id)
    if ref is None:
        ctx.record_failure(f"diagram_propose: {kind} id={ref_id} not found")
        return

    message = compose_message(ctx.store, instruction, seeds)
    agentic = _agentic_enabled()
    ctx.append_chunk(
        "job_event",
        f"diagram_propose[{kind}] {getattr(ref, 'slug', ref_id)}: "
        f"{instruction[:200]}"
        + (f" (+{len(seeds)} seed(s))" if seeds else "")
        + (" [agentic]" if agentic else ""),
    )

    try:
        result = _run_turn(
            kind, ctx.store, ref, message, instruction=instruction, agentic=agentic
        )
    except Exception as exc:  # the turn loop degrades internally; this is belt
        ctx.record_failure(f"diagram_propose: turn failed: {exc}")
        return

    findings = [
        {"kind": f.kind, "node": f.node, "message": f.message} for f in result.findings
    ]
    out = {
        "kind": kind,
        "ref_id": ref_id,
        "instruction": instruction,
        "reply": result.reply,
        "changed": result.changed,
        "healed": result.healed,
        "findings": findings,
        "bindings": [
            {"element": b["element"], "handle": b["handle"]} for b in result.bindings
        ],
    }
    ctx.append_chunk("job_result", json.dumps(out))
    verb = "edited" if result.changed else "left unchanged"
    ctx.append_chunk(
        "job_summary",
        f"{verb} {kind} {getattr(ref, 'slug', ref_id)}: {result.reply[:200]} "
        f"({len(out['bindings'])} binding(s), {len(findings)} lint(s))",
    )
    ctx.set_meta(changed=result.changed, findings=len(findings), agentic=agentic)
    ctx.set_status("succeeded")


def _run(*_a: Any, **_k: Any) -> Any:
    raise NotImplementedError("diagram_propose runs via dispatch(), not run()")


SPEC = JobTypeSpec(
    name="diagram_propose",
    params_schema=PARAMS_SCHEMA,
    compatible_executors=COMPATIBLE_EXECUTORS,
    requires=REQUIRES,
    description=DESCRIPTION,
    run=_run,
    dispatch=_dispatch,
)


def load() -> JobTypeSpec:
    return SPEC


__all__ = ["SPEC", "compose_message", "load"]
