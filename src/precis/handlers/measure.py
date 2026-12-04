"""MeasureHandler — read and search the ``measures`` table, one sourced number
per row (`me693370`, pilot Build B).

A measure is a row, not a ref, so this is a handler-searched kind like ``tag``
and ``skill``: addressed by ``measures.id`` (``12`` or the handle ``mx12``).
Rows are append-only (``Store.insert_measure`` writes a run); the two write
verbs are listed below.

* ``get(kind='measure', id=12)`` — the row with everything a review needs: the
  literal and its value in the display unit (SI beside it), the measurand and
  its path, the subject, the run's input conditions, tier / attribution /
  statuses, the anchor, the ledger reviews (each current or stale) and the
  supersession chain.
* ``search(kind='measure', property=<taxon>, min=, max=, unit=, q=, status=)``
  — range-and-conditions search. ``property`` is a taxon handle or path and
  covers its ``specialises`` descendants; ``min``/``max`` are numbers in
  ``unit`` (else the taxon's ``display_unit``, else SI) converted to SI before
  they meet the stored values by interval overlap — a bound in a currency
  compares only rows in that currency (an explicit ``unit='USD2020/t'``
  narrows to that price year, a NULL year its own group; without ``unit=``
  all years of the taxon's currency), and the footer counts the rest
  (gr510555 S1); ``q`` holds condition terms
  (``quant=Q4 potential<-0.5``) matched against the run's input rows, and any
  other word matches the subject label. One line per row.

* ``put(kind='measure', text=<output literal>, meta={measurand, subject, ...,
  anchor}, items=[<input rows>])`` — writes one run through ``insert_measure``
  and answers with the run's ``mx`` handles plus anything flagged
  (:mod:`precis.handlers._measure_write` lists the fields). ``reason=`` reaches
  the revision context in dispatch. ``dry_run=True`` (top-level or inside
  ``args=``) previews instead: the insert runs inside one transaction that
  rolls back, so the answer is the real write's rows and flags with nothing
  persisted (gr727037).
* ``edit(kind='measure', id=N, review='human'|'model', verdict='approved'|
  'rejected', text=<note>, meta={'model': ...})`` — one ledger review at the
  row's sha now. No other edit exists: a correction is a new ``put`` with
  ``meta.supersedes``.

A measure has no neighbourhood, so the fisheye ladder is ``Unsupported``.
"""

from __future__ import annotations

import json
import re
import shlex
from datetime import UTC, datetime
from typing import Any, ClassVar

from precis.dispatch import Hub, InitError
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers import _measure_render as render
from precis.handlers._eye import is_eye_view
from precis.handlers._measure_write import (
    ParsedRun,
    RunParser,
    coerce_measure_id,
    flag_lines,
)
from precis.handlers._put_preview import DRY_RUN_HEADER
from precis.mcpd.verbcall import render_verb
from precis.protocol import ArgsSpec, Handler, KindSpec, tolerates_extra_kwargs
from precis.response import Response
from precis.store._measures_ops import ANY_YEAR, ConditionFilter
from precis.store._salience import current_background_actor
from precis.store.revision_context import current_revision_context
from precis.taxonomy.measure_units import (
    MINUS_CHARS,
    MINUS_FOLD,
    NeedsMolarMass,
    format_number,
    is_unit,
    make_converter,
    to_canonical,
)
from precis.taxonomy.money import MoneyTables, row_currency, split_currency
from precis.utils import handle_registry
from precis.utils.edit_resolve import normalize_dry_run
from precis.utils.match_all import fold_match_all_q
from precis.utils.slug_ref import resolve_live_slug_ref

_DEFAULT_PAGE_SIZE = 20

_NUM = rf"[{re.escape(MINUS_CHARS)}+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][{re.escape(MINUS_CHARS)}+-]?\d+)?"
_TERM_RE = re.compile(r"^([^\s=<>]+)(<=|>=|=|<|>)(.+)$")
_NUMBER_RE = re.compile(rf"^({_NUM})\s*(\S.*)?$")


def parse_query(q: str | None) -> tuple[list[ConditionFilter], str]:
    """Split ``q`` into condition filters and subject-label words.

    A term is ``name=value``, ``name<value``, ``name>value`` (also ``<=``,
    ``>=``); the value is a number, optionally with a unit (``-0.5V``, or the
    next word when pint reads it as a unit: ``temperature>300 K``), or text
    (``product=NH3``; quote a value with spaces: ``hardware="M2 Ultra"``).
    Every other word is part of the returned label text."""
    if not q or not q.strip():
        return [], ""
    try:
        tokens = shlex.split(q)
    except ValueError:
        tokens = q.split()
    conditions: list[ConditionFilter] = []
    words: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        m = _TERM_RE.match(tok)
        if m is None:
            words.append(tok)
            continue
        name, op, raw = m.group(1), m.group(2), m.group(3).strip()
        num = _NUMBER_RE.match(raw)
        if num is None:
            if op != "=":
                raise BadInput(
                    f"condition {tok!r}: < and > need a number, got {raw!r}",
                    next="q='potential<-0.5' (or = for a text value like product=NH3)",
                )
            conditions.append(ConditionFilter(name=name, op=op, text=raw))
            continue
        value = float(num.group(1).translate(MINUS_FOLD))
        unit = (num.group(2) or "").strip() or None
        if unit is None and i < len(tokens) and _TERM_RE.match(tokens[i]) is None:
            if is_unit(tokens[i]):
                unit, i = tokens[i], i + 1
        elif unit is not None and not is_unit(unit):
            if op != "=":
                raise BadInput(
                    f"condition {tok!r}: {unit!r} is not a unit",
                    next="q='potential<-0.5 V'",
                )
            conditions.append(ConditionFilter(name=name, op=op, text=raw))
            continue
        conditions.append(ConditionFilter(name=name, op=op, value=value, unit=unit))
    return conditions, " ".join(words)


def _utc(when: datetime | None) -> str:
    if when is None:
        return "?"
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")


class _DryRun(Exception):
    """Control-flow sentinel: aborts the preview transaction after its
    reads, so ``Store.atomic`` rolls the insert back."""


def _recheck_dry(value: Any) -> bool:
    """The recheck ``dry_run`` flag's truth: only an explicit boolean
    False or the string "false" applies — every other value (None, 0,
    "") keeps the dry run (subset-4b: ``bool(0)`` applied silently)."""
    if isinstance(value, str):
        return value.strip().lower() != "false"
    if not isinstance(value, bool):
        return True
    return value


def _write_dry(flag: Any, nested: Any) -> str | None:
    """``dry_run`` as one argument across the two spellings (gr727037).

    The slim verb folds a top-level ``dry_run=`` into ``args=``, so both
    reach the handler; a write used to read neither and silently wrote
    the run. Agreeing values collapse to the preview mode; a truth
    disagreement refuses, mirroring
    :func:`precis.runtime.dispatch._fold_get_dry_run`."""
    top = normalize_dry_run(flag)
    deep = normalize_dry_run(nested)
    if flag is not None and nested is not None and (top is None) != (deep is None):
        raise BadInput(
            f'dry_run={flag!r} and "dry_run": {json.dumps(nested, ensure_ascii=False, default=str)} disagree — '
            "the preview flag is one argument",
            next="pass dry_run=True once — top-level or inside args=",
        )
    return top if top is not None else deep


class MeasureHandler(Handler):
    ARGS: ClassVar[dict[str, ArgsSpec]] = {
        "search": ArgsSpec({"paper", "serves"}),
        "put": ArgsSpec({"papers", "dry_run", "detail", "page", "page_size"}),
    }
    #: ``edit(id=[...])`` repeats the same edit per id in one transaction
    #: (gr514482); the method itself keeps its scalar-id signature.
    edit_id_list: ClassVar[str] = "repeat"

    spec: ClassVar[KindSpec] = KindSpec(
        kind="measure",
        title="Measure",
        description=(
            "One sourced number per row, about any subject (a paper, a material, a "
            "model...): the printed literal, the value stored in SI and shown in "
            "the measurand's display unit, its input conditions, tier, anchor "
            'and reviews. get {"path": "measure/get", "id": 12} reads one row; '
            'search {"t": "measure", "property": "measurand/faradaic-efficiency", "min": 90, "q": "product=NH3 potential<-0.5 V", "unit": "%"}'
            " filters by "
            "measurand, numeric range (in unit=) and the run's conditions. "
            "put writes one run (text=literal, meta={measurand, subject, anchor}, "
            'items=[inputs]); create {"path": "measure/edit", "review": "<review>", "verdict": "<verdict>"} records a ledger review; '
            "rows are append-only. See precis-measure-help."
        ),
        supports_get=True,
        supports_search=True,
        supports_put=True,
        supports_edit=True,
        supports_search_hits=False,
        is_numeric=True,
        id_required=True,
        placement="stream",
        modes=("recheck",),
    )

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError("measure: store required")
        self.store = hub.store
        self.hub = hub

    # ── helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _coerce_id(raw: str | int) -> int:
        measure_id = coerce_measure_id(raw)
        if measure_id is not None:
            return measure_id
        raise BadInput(
            f"measure id must be an integer or an mx handle, got {raw!r}",
            next='get {"path": "measure/get", "id": 12} — ids come from search {"t": "measure"}',
        )

    def _taxon(self, spec: str) -> tuple[int, dict[str, Any]]:
        """Resolve ``property=`` like a taxon address; returns ``(id, meta)``."""
        taxon_handler = self.hub.sibling("taxon")
        ref_id = taxon_handler.resolve_node(spec)
        ref = self.store.get_ref(kind="taxon", id=ref_id)
        if ref is None:
            raise NotFound(
                f"no taxon {spec!r}",
                next='search {"t": "taxon", "q": "..."} to find the measurand, then use its handle',
            )
        return ref_id, dict(ref.meta or {})

    # ── get ──────────────────────────────────────────────────────────

    def eye(
        self,
        *,
        id: Any = None,
        extent: Any = "fisheye",
        q: str | None = None,
        ring: Any = None,
    ) -> Response:
        raise Unsupported(
            "a measure is a row of a run, not a node: it has no neighbourhood "
            "to fish-eye",
            next='get {"path": "measure/get", "id": "<N>"} reads the row with its conditions '
            "and anchor; fish-eye the paper or the quest instead",
        )

    def get(
        self,
        *,
        id: str | int | None = None,
        view: str | None = None,
        **_kw: Any,
    ) -> Response:
        if view is not None:
            if is_eye_view(view):
                return self.eye(id=id, extent=view)
            raise BadInput(
                f"the measure kind has no view {view!r}",
                next='get {"path": "measure/get", "id": "<N>"} — the one view',
            )
        if id is None or (isinstance(id, str) and not id.strip()):
            raise BadInput(
                'get {"path": "measure/get"} needs id=<measures.id>',
                next='search {"t": "measure", "property": "<measurand>"} lists rows with their ids',
            )
        return Response(
            body=self._render_row(
                self.store.measure_detail(self._coerce_id(id)),
                money=self.store.money_tables(),
            )
        )

    def _render_row(self, r: dict[str, Any], *, money: MoneyTables) -> str:
        mx = handle_registry.format_handle("measure", int(r["id"]))
        out = [f"# {mx} — {render.subject_label(r)}: {r['measurand']}"]
        reported = (
            f" (reported unit: {r['reported_unit']})" if r["reported_unit"] else ""
        )
        out.append(f"literal: {r['literal']}{reported}")
        out.append(
            f"value: {render.value_text(r, money=money)}   SI: {self._si_text(r)}"
        )
        extras = []
        if r["reference"]:
            extras.append(f"reference {r['reference']}")
        if r["normalization"]:
            extras.append(
                f"normalization {r['normalization']} ({r['normalization_status'] or '—'})"
            )
        if extras:
            out.append("basis: " + ", ".join(extras))

        taxon = handle_registry.format_handle("taxon", int(r["measurand_ref_id"]))
        try:
            path = self.hub.sibling("taxon").node_path(int(r["measurand_ref_id"]))
        except Exception:  # a path is a convenience; never fail the read on it
            path = r["measurand_slug"] or ""
        out.append(f"measurand: {taxon} {r['measurand']} ({path})")
        subj = render.ref_handle(r["subject_kind"], r["subject_ref_id"])
        out.append(f"subject: {subj} {r['subject_title']}")
        if r["subject"]:
            out.append(f"subject label: {r['subject']}")
        out.append(
            f"run: {r['run_key']}"
            + (f"   group: {r['subject_group']}" if r["subject_group"] else "")
            + f"   direction: {r['direction']}"
        )

        out.append("conditions:")
        if r["conditions"]:
            for c in r["conditions"]:
                role = f", {c['role']}" if c["role"] else ""
                live = "" if c["superseded_by"] is None else ", superseded"
                out.append(
                    f"  - {render.one_condition(c, money=money)}   "
                    f"[{c['literal']}{role}{live}] "
                    f"{handle_registry.format_handle('measure', int(c['id']))}"
                )
        else:
            out.append("  (none)")

        out.append(
            f"tier: {r['tier'] or 'unknown'} · origin: {r.get('origin') or '—'} · "
            f"attribution: "
            f"{r['source_attribution'] or '—'} · measurand status: "
            f"{r['measurand_status'] or '—'} · extraction: {r['extraction_status']}"
            f" · trusted: {'unassessed' if r['trusted'] is None else r['trusted']}"
        )
        if flagged := render.flags(r):
            out.append("flags: " + "; ".join(flagged))
        for entry in (r["meta"] or {}).get("escalation") or []:
            out.append(f"  escalation: {entry}")

        if note := (r["meta"] or {}).get("note"):
            out.append(f"note: {note}")

        out.append(self._anchor_line(r))
        if isinstance((r.get("meta") or {}).get("computed_source"), dict):
            out.append(render.computed_source_line(r["meta"]["computed_source"]))
        out.append(
            f"written: {_utc(r['created_at'])} by {r['actor']}"
            + (f" ({r['model']})" if r["model"] else "")
        )

        out.append("reviews:")
        if r["reviews"]:
            for rv in r["reviews"]:
                who = rv.actor + (f" / {rv.model}" if rv.model else "")
                state = "current" if rv.current else "STALE (a fixed field changed)"
                note = f" — {rv.note}" if rv.note else ""
                out.append(
                    f"  - {rv.verdict} by {who}, version {rv.version}, {_utc(rv.at)} {state}{note}"
                )
        else:
            out.append("  (none)")

        if len(r["chain"]) > 1:
            parts = [
                (f"[{e['id']}]" if e["id"] == r["id"] else str(e["id"]))
                + ("" if e["live"] else " (superseded)")
                for e in r["chain"]
            ]
            out.append("supersession: " + " -> ".join(parts) + "  (oldest first)")
        else:
            out.append("supersession: none")
        return "\n".join(out)

    @staticmethod
    def _si_text(r: dict[str, Any]) -> str:
        form = r.get("value_form")
        num, low, high = (
            r.get("value_num"),
            r.get("value_low"),
            r.get("value_high"),
        )
        if num is None:
            if form == "upper_bound":
                num = high
            elif form == "lower_bound":
                num = low
        if low is not None and high is not None:
            text = f"{low:.6g}–{high:.6g}"
        elif num is not None:
            text = render.bound_sign(r) + f"{num:.6g}"
            if r.get("value_err") is not None:
                text += f" ± {r['value_err']:.6g}"
        else:
            return "—"
        unit = render.stored_unit(r)
        return text + (f" {unit}" if unit else "")

    def _anchor_line(self, r: dict[str, Any]) -> str:
        a = r["anchor"]
        if a is None:
            if r["tier"] == "measured":
                line = "anchor: LOST (the anchoring chunk or paper was deleted)"
            else:
                line = "anchor: none"
        else:
            paper = handle_registry.format_handle(a["kind"], a["paper_ref_id"])
            chunk = (
                handle_registry.try_format(a["kind"], a["chunk_id"], chunk=True)
                or f"chunk {a['chunk_id']}"
            )
            span = f" {r['anchor_scheme']}: {r['span']}" if r["anchor_scheme"] else ""
            title = f" {a['title']}" if a["title"] else ""
            line = f"anchor: {paper}{title} · {chunk} ·{span}"

        lines = [line]
        meta = r.get("meta") or {}
        table = meta.get("table")
        if isinstance(table, dict):
            chunk_id = table.get("chunk")
            table_chunk = (
                handle_registry.try_format(
                    a["kind"] if a else "paper", chunk_id, chunk=True
                )
                if isinstance(chunk_id, int)
                else None
            )
            lines.append(
                f"table: T{table.get('table') or '?'} · {table_chunk or '?'} "
                f"row {table.get('row')} col {table.get('col')} "
                f'"{table.get("header") or ""}"'
            )
        if transform := meta.get("transform"):
            printed = meta.get("printed_value")
            transform_line = f"transform: {transform}"
            if printed is not None:
                printed_text = (
                    format_number(printed)
                    if isinstance(printed, (int, float))
                    else str(printed)
                )
                transform_line += f" (printed {printed_text})"
            lines.append(transform_line)
        return "\n".join(lines)

    # ── put: one run ─────────────────────────────────────────────────

    def put(
        self,
        *,
        text: str | None = None,
        meta: dict[str, Any] | None = None,
        items: list[dict[str, Any]] | None = None,
        id: str | int | None = None,
        mode: str | None = None,
        args: dict[str, Any] | None = None,
        dry_run: bool | str | None = None,
        **_kw: Any,
    ) -> Response:
        """Write one run: the output (``text`` + ``meta``) and its input rows
        (``items``), tied by one ``run_key``, in one transaction.

        ``dry_run=True`` previews the write instead: the run inserts
        inside :meth:`Store.atomic` and the scope rolls back, so the
        answer is the real write's rows, extraction status and flags —
        nothing persists (gr727037). The slim verb folds a top-level
        ``dry_run=`` into ``args={'dry_run': True}``; both spellings
        preview, and disagreeing ones refuse.

        ``put(kind='measure', mode='recheck', args={'papers': [<id>…]})``
        is the extraction-guard recheck door (gr506762 subset-4): the
        current ``table_recipe`` refusals are re-run over the papers'
        live recipe rows and the rows that would now be refused are
        listed with their reasons. ``args.dry_run`` defaults to True —
        a list only; ``dry_run=False`` records a ``rejected`` ledger
        review per refused row (the measure kind's retraction) — a
        refused row whose newest current review already approves or
        rejects it is kept, not re-reviewed. The
        reply defaults to a compact summary (counts by reason × paper ×
        extraction_run, refused ids as ranges); ``args.detail=True``
        pages the per-row listing via ``args.page``/``args.page_size``.
        A hand-run command, never a cadence."""
        if mode == "recheck":
            extras = args or {}
            if (
                text is not None
                or meta is not None
                or items is not None
                or (id is not None and str(id).strip())
            ):
                raise BadInput(
                    "mode='recheck' writes nothing — it does not combine "
                    "with text/meta/items/id",
                    next='create {"path": "measure/put", "mode": "recheck", "papers": ["<id>"]}',
                )
            from precis.extract import recheck as _recheck

            # A top-level ``dry_run=`` is the same flag the args= spelling
            # carries (gr727037): fold it in, refusing a disagreement.
            if "dry_run" in extras:
                if dry_run is not None and _recheck_dry(dry_run) != _recheck_dry(
                    extras["dry_run"]
                ):
                    raise BadInput(
                        f'dry_run={dry_run!r} and "dry_run": {json.dumps(extras["dry_run"], ensure_ascii=False, default=str)}'
                        f" disagree — the preview flag "
                        "is one argument",
                        next="pass dry_run= once, top-level or inside args=",
                    )
            elif dry_run is not None:
                extras = {**extras, "dry_run": dry_run}
            raw_papers = extras.get("papers")
            if not isinstance(raw_papers, (list, tuple)) or not raw_papers:
                raise BadInput(
                    "measure recheck needs args={'papers': [<paper id or pa<id>>, …]}",
                    next='create {"path": "measure/put", "mode": "recheck", "papers": ["pa452964"]}',
                )
            dry = _recheck_dry(extras.get("dry_run", True))
            detail = extras.get("detail", False)
            if isinstance(detail, str):
                detail = detail.strip().lower() in {"true", "1", "yes"}
            elif not isinstance(detail, bool):
                detail = False

            def _page_arg(raw: Any, default: int) -> int:
                if isinstance(raw, bool):
                    return default
                try:
                    v = int(str(raw).strip())
                except (TypeError, ValueError):
                    return default
                return v if v > 0 else default

            result = _recheck.measure_recheck(self.store, list(raw_papers), dry_run=dry)
            lines = _recheck.recheck_lines(
                result,
                detail=bool(detail),
                page=_page_arg(extras.get("page"), 1),
                page_size=_page_arg(extras.get("page_size"), 50),
            )
            if result["refused"] and dry:
                lines.append(
                    "dry run — nothing changed; re-run with "
                    '"dry_run": false to record rejected reviews'
                )
            return Response(body="\n".join(lines))
        if mode is not None:
            raise BadInput(
                f'create {{"path": "measure/put"}} has no mode {mode!r}',
                next="omit mode= for a write, or mode='recheck' for the "
                "extraction-guard recheck",
            )
        if id is not None and str(id).strip():
            raise BadInput(
                'create {"path": "measure/put"} writes a new run; it takes no id=. Rows are '
                "append-only",
                next="to correct a row, put the corrected number with "
                "meta={'supersedes': <mx id>, ...} (same measurand, subject and label)",
            )
        extras = args or {}
        preview = _write_dry(dry_run, extras.get("dry_run"))
        rest = sorted(set(extras) - {"dry_run"})
        if rest:
            raise BadInput(
                f"args= keys {rest} belong to mode='recheck'; a run write "
                'takes only "dry_run": "<dry_run>"',
                next='create {"path": "measure/put", "mode": "recheck", "papers": ["<id>"]}'
                " for the recheck door",
            )
        parsed = RunParser(self.store, lambda spec: self._taxon(spec)[0]).run(
            text, meta, items
        )
        ctx = current_revision_context()
        actor = (ctx.actor if ctx else None) or current_background_actor() or "agent"
        model = parsed.model or (ctx.model if ctx else None)
        if preview is not None:
            return self._put_dry_run(parsed, actor=actor, model=model)
        run = self.store.insert_measure(
            parsed.output,
            parsed.inputs,
            actor=actor,
            model=model,
            run_key=parsed.run_key,
        )
        details = {
            mid: self.store.measure_detail(mid)
            for mid in (run.output_id, *run.input_ids)
        }
        lines = [f"run {run.run_key}: {len(details)} measure(s) written"]
        for mid, r in details.items():
            mx = handle_registry.format_handle("measure", mid)
            lines.append(
                f"{mx} {r['direction']} {render.subject_label(r)}: {r['measurand']} "
                f"{render.value_text(r)} [{r['literal']}] {r['extraction_status']}"
            )
        flagged = flag_lines(details)
        if flagged:
            lines.append("flagged:")
            lines.extend(f"  {line}" for line in flagged)
        no_year = [
            handle_registry.format_handle("measure", mid)
            for mid, r in details.items()
            if (cur := row_currency(r))[0] is not None and cur[1] is None
        ]
        if no_year:
            lines.append(
                f"no price year on {', '.join(no_year)}: shown as reported, "
                "not converted; pass price_year= when the source states it"
            )
        return Response(body="\n".join(lines))

    def _put_dry_run(
        self, parsed: ParsedRun, *, actor: str, model: str | None
    ) -> Response:
        """The ``dry_run`` preview: the run inserts inside
        :meth:`Store.atomic` — whose pinned connection lets the detail
        reads see the uncommitted rows — then the sentinel exception
        rolls the whole scope back. Every refusal and flag of the real
        write shows; no row persists (they are un-removable, so a
        preview must leave none — gr727037)."""
        details: dict[int, dict[str, Any]] = {}
        try:
            with self.store.atomic():
                run = self.store.insert_measure(
                    parsed.output,
                    parsed.inputs,
                    actor=actor,
                    model=model,
                    run_key=parsed.run_key,
                )
                details = {
                    mid: self.store.measure_detail(mid)
                    for mid in (run.output_id, *run.input_ids)
                }
                raise _DryRun
        except _DryRun:
            pass
        lines = [
            DRY_RUN_HEADER,
            f"run {parsed.run_key or 'run:<new>'}: {len(details)} measure(s) "
            "would be written",
        ]
        for r in details.values():
            lines.append(
                f"(new) {r['direction']} {render.subject_label(r)}: "
                f"{r['measurand']} {render.value_text(r)} [{r['literal']}] "
                f"{r['extraction_status']}"
            )
        flagged = flag_lines(details, label=lambda _mid: "(new)")
        if flagged:
            lines.append("flagged:")
            lines.extend(f"  {line}" for line in flagged)
        no_year = sum(
            1
            for r in details.values()
            if (cur := row_currency(r))[0] is not None and cur[1] is None
        )
        if no_year:
            lines.append(
                f"no price year on {no_year} row(s): shown as reported, "
                "not converted; pass price_year= when the source states it"
            )
        lines.append("re-run without dry_run to write")
        return Response(body="\n".join(lines))

    # ── edit: one ledger review ──────────────────────────────────────

    @tolerates_extra_kwargs
    def edit(
        self,
        *,
        id: str | int | None = None,
        review: str | None = None,
        verdict: str | None = None,
        text: str | None = None,
        meta: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        """Record one review of a row at its sha now. The only edit a measure
        has: rows are append-only."""
        # mode= is the verb's wrapper default; anything else supplied is an
        # attempt to change the row (the dispatch gate would otherwise name it
        # as an unknown kwarg without saying why).
        touched = sorted(k for k in _kw if k != "mode")
        if review is None or touched:
            if review is None:
                touched = sorted(
                    {*touched, *(k for k, v in (("text", text), ("meta", meta)) if v)}
                )
            raise BadInput(
                'a measure row is append-only: create {"path": "measure/edit"} records a '
                "review and changes nothing else"
                + (f" (got {', '.join(touched)})" if touched else ""),
                next="to correct a number put the corrected run with "
                'meta={\'supersedes\': <mx id>, ...}; to review: create {"path": "measure/edit", "id": "<N>", "review": "model", "verdict": "<approved|rejected>", "meta": {"model": "<model id>"}, "text": "<why>"}',
            )
        if id is None or (isinstance(id, str) and not id.strip()):
            raise BadInput(
                'create {"path": "measure/edit", "review": "<review>"} needs id=<measure id or mx handle>',
                next='search {"t": "measure", "property": "<measurand>"} lists rows with ids',
            )
        if review not in ("human", "model"):
            raise BadInput(
                f"review= names the reviewer's kind, 'human' or 'model', got {review!r}",
                next='create {"path": "measure/edit", "id": "<N>", "review": "model", "verdict": "approved", "meta": {"model": "<model id>"}}',
            )
        if verdict is None:
            raise BadInput(
                "a review needs verdict='approved' or verdict='rejected'; it has "
                "no default",
                next='create {"path": "measure/edit", "id": "<N>", "review": "model", "verdict": "approved", "meta": {"model": "<model id>"}}',
            )
        if verdict not in ("approved", "rejected"):
            raise BadInput(
                f"verdict {verdict!r} is not approved or rejected",
                next='create {"path": "measure/edit", "id": "<N>", "review": "model", "verdict": "rejected", "text": "the literal is not in the chunk"}',
            )
        extra = sorted(set(meta or {}) - {"model", "version", "actor"})
        if extra:
            raise BadInput(
                f"meta keys {extra} are not review fields; a review takes "
                "meta={'model': ..., 'version': ..., 'actor': ...}",
                next="to change the row, put a corrected run with meta.supersedes",
            )
        model = (meta or {}).get("model")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise BadInput(
                "meta.model must be a non-empty model id string",
                next="meta={'model': '<model id>'}",
            )
        version = (meta or {}).get("version", "0")
        named = (meta or {}).get("actor")
        if named is not None and (not isinstance(named, str) or not named.strip()):
            raise BadInput(
                "meta.actor must be a non-empty name, e.g. 'reto'",
                next="meta={'actor': 'reto'} with review='human'",
            )

        ctx = current_revision_context()
        actor = (ctx.actor if ctx else None) or current_background_actor() or "agent"
        if review == "human":
            # Like draft's review='human': a sign-off the session relays. The
            # ledger's actor is plain text, so this records a claim, not proof.
            if model is not None:
                raise BadInput(
                    f"a human review has no model (got meta.model={model!r}); "
                    "a model review is review='model'",
                    next='create {"path": "measure/edit", "id": "<N>", "review": "model", '
                    '"verdict": "<verdict>", "meta": {"model": "<model id>"}}',
                )
            if named is not None:
                actor = named.strip()
            elif actor == "agent":  # the dispatch default, not a caller's choice
                actor = "human"
        else:
            if model is None:
                raise BadInput(
                    "a model review must name its model",
                    next='create {"path": "measure/edit", "id": "<N>", "review": "model", "verdict": "approved", "meta": {"model": "<your model id>"}}',
                )
            if named is not None:
                raise BadInput(
                    "meta.actor names the person for review='human'; a model "
                    "review's actor is the calling session",
                    next='create {"path": "measure/edit", "id": "<N>", "review": "human", "meta": {"actor": "reto"}}',
                )

        measure_id = self._coerce_id(id)
        self.store.measure_detail(measure_id)  # NotFound with a hint when absent
        rv = self.store.record_target_review(
            "measure",
            measure_id,
            actor=actor,
            verdict=verdict,
            model=model,
            version=str(version),
            note=text.strip() if isinstance(text, str) and text.strip() else None,
        )
        who = actor + (f" / {model}" if model else "")
        return Response(
            body=(
                f"reviewed {handle_registry.format_handle('measure', measure_id)}: "
                f"review {rv.review_id} {rv.verdict} by {who} @ {rv.content_sha[:12]}"
            )
        )

    # ── search ───────────────────────────────────────────────────────

    def _scope_ref(self, raw: Any, kind: str) -> int:
        """Resolve a scope without letting a foreign kind widen the search."""
        key = "paper" if kind == "paper" else "serves"
        hint = f"{render_verb('search', 'measure', **{str(key): f'{kind}:<id>'})}"
        if isinstance(raw, bool) or not isinstance(raw, (str, int)):
            raise BadInput(f"{kind} scope needs a handle or id", next=hint)
        text = str(raw).strip()
        if text.startswith(f"{kind}:"):
            text = text[len(kind) + 1 :]
        if text.isdigit():
            ref = self.store.get_ref(kind=kind, id=int(text))
            if ref is not None:
                return ref.id
        else:
            resolved = self.store.resolve_handle(text)
            if (
                resolved is not None
                and resolved.kind == kind
                and resolved.chunk_id is None
            ):
                return resolved.ref_id
            if kind == "paper" and handle_registry.parse(text) is None:
                return resolve_live_slug_ref(
                    self.store, kind=kind, id=text, next_hint=hint
                ).id
        raise NotFound(f"no live {kind} for scope {raw!r}", next=hint)

    def search(
        self,
        *,
        q: str | None = None,
        property: str | None = None,
        min: float | None = None,
        max: float | None = None,
        unit: str | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = _DEFAULT_PAGE_SIZE,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        q = fold_match_all_q(q)
        if status not in (None, "all", "live"):
            raise BadInput(
                f"status {status!r} is not 'all' or 'live'",
                next="use status='live' for live rows only or status='all' to include "
                "superseded, escalated, ambiguous and anchor-lost rows",
            )
        taxon_id: int | None = None
        taxon_meta: dict[str, Any] = {}
        if property is not None and str(property).strip():
            taxon_id, taxon_meta = self._taxon(str(property).strip())
        if (min is not None or max is not None) and taxon_id is None:
            raise BadInput(
                "min=/max= need property=: a bound is a number in the measurand's unit",
                next='search {"t": "measure", "property": "measurand/bond-length", "min": 1.4, "unit": "Å"}',
            )
        if min is not None and max is not None and min > max:
            raise BadInput(
                f"min={min} is above max={max}",
                next="swap min=/max=, or drop one bound",
            )
        conditions, text = parse_query(q)
        scopes = args or {}
        paper = self._scope_ref(scopes["paper"], "paper") if "paper" in scopes else None
        serving = (
            self._scope_ref(scopes["serves"], "quest") if "serves" in scopes else None
        )
        if (
            taxon_id is None
            and not conditions
            and not text
            and paper is None
            and serving is None
        ):
            raise BadInput(
                'search {"t": "measure"} needs property=, or q= with condition terms '
                'or subject words, or "paper": "<paper>" / {\'serves\': ...}',
                next='search {"t": "measure", "property": "measurand/faradaic-efficiency", "min": 90, "unit": "%", "q": "product=NH3"}',
            )
        min_si = self._to_si(min, unit, taxon_meta)
        max_si = self._to_si(max, unit, taxon_meta)
        include_escalated = paper is not None and status is None
        found = self.store.search_measures(
            taxon_id,
            min_si=min_si,
            max_si=max_si,
            conditions=conditions,
            text=text or None,
            paper_ref_id=paper,
            serving_ref_id=serving,
            include_all=status == "all",
            include_escalated=include_escalated,
            bound_currency=self._bound_currency(unit, taxon_meta),
        )
        rows = found.rows
        size = page_size if page_size > 0 else _DEFAULT_PAGE_SIZE
        page = page if page >= 1 else 1
        shown = rows[(page - 1) * size : page * size]
        head = self._header(
            len(rows),
            taxon_meta,
            min,
            max,
            unit,
            q,
            status,
            include_escalated=include_escalated,
        )
        if paper is not None:
            head += f" · paper: {handle_registry.format_handle('paper', paper)}"
        if serving is not None:
            head += f" · serves: {handle_registry.format_handle('quest', serving)}"
        if not rows:
            return Response(body=head)
        money = self.store.money_tables()
        lines = [head, *(render.result_line(r, unit=unit, money=money) for r in shown)]
        if len(rows) > page * size:
            lines.append(f"… {len(rows) - page * size} more: page={page + 1}")
        if found.other_currency:
            lines.append(
                f"({found.other_currency} row(s) in another currency or price "
                "year left out of the range: a range compares within one "
                "currency-year group until conversion lands)"
            )
        if found.truncated:
            lines.append(
                "(candidate scan stopped at its cap: narrow with property=, min=/max= or q=)"
            )
        return Response(body="\n".join(lines))

    @staticmethod
    def _bound_currency(
        unit: str | None, taxon_meta: dict[str, Any]
    ) -> tuple[str, int | None] | None:
        """The ``(currency, price_year)`` group the range bounds are stated
        in. An explicit ``unit=`` token is exact — ``unit='USD2020/t'``
        compares only 2020 dollars, and a yearless token only yearless
        rows. With no ``unit=`` the taxon's currency (its display unit,
        else canonical) bounds across *every* price year
        (:data:`ANY_YEAR`) — each returned row still labels its own —
        until conversion lands (gr510555 S1)."""
        text = (unit or "").strip()
        if text:
            try:
                cur = split_currency(text)
            except BadInput:
                return None
            return (cur.currency, cur.price_year) if cur.currency else None
        for taxon_unit in (
            taxon_meta.get("display_unit"),
            taxon_meta.get("canonical_unit"),
        ):
            try:
                cur = split_currency(taxon_unit)
            except BadInput:
                continue
            if cur.currency is not None:
                return cur.currency, ANY_YEAR
        return None

    @staticmethod
    def _to_si(
        bound: float | None, unit: str | None, taxon_meta: dict[str, Any]
    ) -> float | None:
        """A bound as SI: in ``unit``, else the taxon's display unit, else SI.

        A measurand with no canonical unit stores unitless numbers (a
        fraction, a count), so a bound in its display unit converts from
        dimensionless — mirroring the display path's scaling (gr728612):
        ``min=0.1`` with ``unit='%'`` (or display ``%``) reaches stored
        fractions as ``0.001``."""
        if bound is None:
            return None
        use = (unit or "").strip() or taxon_meta.get("display_unit")
        if not use:
            return float(bound)
        canon = (taxon_meta.get("canonical_unit") or "").strip()
        if not canon:
            try:
                return make_converter(use, "1").value(float(bound))
            except (BadInput, NeedsMolarMass) as exc:
                raise BadInput(
                    f"unit {use!r} cannot be applied: this measurand has no "
                    "canonical unit and the stored numbers are unitless, so "
                    "the unit does not scale them",
                    next="drop the unit=, or set the taxon's canonical_unit",
                ) from exc
        return to_canonical(float(bound), use, canon)

    @staticmethod
    def _header(
        n: int,
        taxon_meta: dict[str, Any],
        lo: float | None,
        hi: float | None,
        unit: str | None,
        q: str | None,
        status: str | None,
        *,
        include_escalated: bool = False,
    ) -> str:
        bits = []
        if taxon_meta:
            bits.append(str(taxon_meta.get("name") or "measurand"))
        if lo is not None or hi is not None:
            use = unit or taxon_meta.get("display_unit") or "SI"
            lo_s = "" if lo is None else format_number(lo)
            hi_s = "" if hi is None else format_number(hi)
            bits.append(f"{lo_s}..{hi_s} {use}")
        if q and q.strip():
            bits.append(f"q={q.strip()!r}")
        if status == "all":
            bits.append("including superseded/escalated/anchor-lost")
        elif include_escalated:
            bits.append("including escalated")
        what = ", ".join(bits) or "all"
        if n == 0:
            return f"no measures match ({what})"
        return f"# {n} measure(s) ({what})"
