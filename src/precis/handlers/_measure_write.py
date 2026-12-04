"""Write-side parsing for ``kind='measure'`` (pilot Build C,
`me693370`).

``put(kind='measure', text=<output literal>, meta={...}, items=[...])`` carries
a run as plain dicts; this module turns them into the
:class:`~precis.store._measures_ops.MeasureSpec` rows ``Store.insert_measure``
takes, naming the field of every refusal. No DB writes here: handles and
anchors are resolved (read-only) so a bad run fails before the transaction
opens.

A row dict (the output's ``meta``, or one entry of ``items``) holds:

* ``measurand`` (taxon handle, path or id; required), ``subject`` (ref handle or
  id; an input defaults to the output's);
* ``literal`` (inputs only; the output's literal is ``text=``), ``reported_unit``
  (a currency figure carries its ISO token, ``'EUR2015/t'``), ``price_year``
  (the year a currency figure is priced at, when it is not in the unit token);
* ``subject_label``, ``subject_group``, ``value_num`` / ``value_low`` /
  ``value_high`` / ``value_err`` (in the REPORTED unit, the unit of
  ``reported_unit`` and the literal; put converts them to the canonical unit) /
  ``value_text`` / ``value_bool`` / ``value_form``, ``reference``, ``normalization``, ``normalization_status``,
  ``tier``, ``origin`` (``experiment`` | ``computation`` | ``ml_prediction``
  | ``literature`` — where the number itself was produced, gr606464),
  ``source_attribution``, ``measurand_status``, ``role``,
  ``direction`` (inputs: ``input`` | ``covariate``), ``condition`` (an input's
  label, as ``meta.condition``), ``note`` (free text, <= 500 characters, as
  ``meta.note``; written at insert only, since ``meta`` is frozen after);
* ``anchor`` = ``{chunk, anchor_scheme, span}`` (an input inherits the
  output's), ``extra_anchors`` (a list of the same), ``supersedes`` (a measure
  id or ``mx`` handle), ``derived_from`` (a list of the same) —
  ``anchor_scheme`` is one of ``sentence`` / ``sentence_range`` /
  ``numeric_atom`` / ``offsets``; any other scheme, or a span the scheme's
  grammar cannot read, is refused naming the field (gr728422);
* ``computed_source`` — a computed-evidence contract dict
  (:mod:`precis.computed_sources`, gr564183) pinning the row's number to a
  producer's exact frozen output bytes, field selector, unit and method.
  Shape-validated here, and its pinned value/unit must agree with the row's
  own stated number (``value_num`` or a numeric literal) and
  ``reported_unit`` — unrelated numbers must not ride on someone else's
  valid evidence; standing is re-checked with the frozen producer evidence
  (:func:`precis.computed_sources.verify_source`). The row's own contract
  is unchanged — a computed row carries no paper ``anchor`` and must say
  ``origin='computation'``; the source rides in the row's frozen ``meta``.

The output's ``meta`` also takes ``run_key`` and ``model`` (the writing model).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from precis import computed_sources
from precis.errors import BadInput
from precis.store import Store
from precis.store._measures_ops import (
    ANCHOR_SCHEMES,
    MeasureAnchor,
    MeasureSpec,
    _span_claim,
)
from precis.taxonomy.measure_units import MINUS_FOLD
from precis.utils import handle_registry

_ROW_FIELDS = frozenset(
    {
        "measurand",
        "subject",
        "literal",
        "reported_unit",
        "price_year",
        "subject_label",
        "subject_group",
        "value_num",
        "value_low",
        "value_high",
        "value_err",
        "value_text",
        "value_bool",
        "value_form",
        "reference",
        "normalization",
        "normalization_status",
        "tier",
        "origin",
        "source_attribution",
        "measurand_status",
        "role",
        "direction",
        "condition",
        "note",
        "anchor",
        "extra_anchors",
        "supersedes",
        "derived_from",
        "computed_source",
    }
)
_OUTPUT_ONLY = frozenset({"run_key", "model"})
_NUMBERS = ("value_num", "value_low", "value_high", "value_err")
_STRINGS = (
    "reported_unit",
    "subject_label",
    "subject_group",
    "value_text",
    "value_form",
    "reference",
    "normalization",
    "normalization_status",
    "tier",
    "origin",
    "source_attribution",
    "measurand_status",
    "role",
    "direction",
    "condition",
)
_NOTE_MAX = 500
_PUT_NEXT = (
    'create {"path": "measure/put", "text": "95", "meta": {"measurand": "measurand/faradaic-efficiency", "subject": "pa12", "reported_unit": "%", "tier": "measured", "anchor": {"chunk": "pc345", "anchor_scheme": "sentence", "span": "s3"}}, "items": [{"measurand": "measurand/potential", "literal": "-0.5", "reported_unit": "V"}]}'
    " "
    '— get {"path": "skill/get", "id": "precis-measure-help"}'
)


@dataclass(frozen=True, slots=True)
class ParsedRun:
    output: MeasureSpec
    inputs: list[MeasureSpec]
    run_key: str | None
    model: str | None


def _where(index: int | None) -> str:
    return "meta" if index is None else f"items[{index}]"


def _bad(where: str, field: str, problem: str) -> BadInput:
    return BadInput(f"{where}.{field}: {problem}", next=_PUT_NEXT)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _literal_number(literal: str) -> float | None:
    """The literal as a finite float, or ``None`` when it is not a plain
    number (a text value like an extxyz dump, or an inequality)."""
    try:
        number = float(literal.strip().translate(MINUS_FOLD))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def coerce_measure_id(raw: Any) -> int | None:
    """Decode a measures-table address independently of refs-backed handles."""
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    text = str(raw).strip()
    if text[:2].lower() == "mx":
        text = text[2:]
    if text.isascii() and text.isdigit() and int(text) > 0:
        return int(text)
    return None


def _measure_id(raw: Any, where: str, field: str) -> int:
    """A measure id from an int, a digit string or an ``mx`` handle."""
    measure_id = coerce_measure_id(raw)
    if measure_id is not None:
        return measure_id
    raise _bad(where, field, f"{raw!r} is not a measure id or mx handle")


class RunParser:
    """Resolves one put's handles and builds its specs."""

    def __init__(self, store: Store, resolve_taxon: Callable[[str], int]) -> None:
        self.store = store
        self.resolve_taxon = resolve_taxon

    # -- handles ---------------------------------------------------------

    def _ref_id(self, raw: Any, where: str, field: str) -> int:
        if isinstance(raw, bool) or not isinstance(raw, (int, str)):
            raise _bad(where, field, f"{raw!r} is not a ref handle or id")
        text = str(raw).strip()
        if text.isdigit():
            with self.store.pool.connection() as conn:
                row = conn.execute(
                    "SELECT 1 FROM refs WHERE ref_id = %s AND retired_at IS NULL",
                    (int(text),),
                ).fetchone()
            if row is None:
                raise _bad(where, field, f"no live ref {text}")
            return int(text)
        resolved = self.store.resolve_handle(text)
        if resolved is None:
            raise _bad(where, field, f"{raw!r} is not a live ref handle (like pa12)")
        return int(resolved.ref_id)

    def _anchor(self, raw: Any, where: str, field: str) -> MeasureAnchor:
        if not isinstance(raw, dict):
            raise _bad(
                where,
                field,
                "must be {'chunk': <chunk handle or id>, 'anchor_scheme': ..., 'span': ...}",
            )
        unknown = sorted(set(raw) - {"chunk", "anchor_scheme", "span"})
        if unknown:
            raise _bad(
                where,
                field,
                f"unknown key(s) {unknown}; the keys are chunk, anchor_scheme, span",
            )
        for key in ("chunk", "anchor_scheme", "span"):
            if raw.get(key) in (None, ""):
                raise _bad(where, f"{field}.{key}", "is required")
        chunk = raw["chunk"]
        if isinstance(chunk, bool) or not isinstance(chunk, (int, str)):
            raise _bad(
                where, f"{field}.chunk", f"{chunk!r} is not a chunk handle or id"
            )
        text = str(chunk).strip()
        if text.isdigit():
            chunk_id = int(text)
            with self.store.pool.connection() as conn:
                row = conn.execute(
                    "SELECT ref_id FROM chunks WHERE chunk_id = %s", (chunk_id,)
                ).fetchone()
            if row is None:
                raise _bad(where, f"{field}.chunk", f"no chunk {chunk_id}")
            paper = int(row[0])
        else:
            resolved = self.store.resolve_handle(text)
            if resolved is None or resolved.chunk_id is None:
                raise _bad(
                    where,
                    f"{field}.chunk",
                    f"{chunk!r} is not a chunk handle (like pc345)",
                )
            chunk_id, paper = int(resolved.chunk_id), int(resolved.ref_id)
        scheme = raw["anchor_scheme"]
        if not isinstance(scheme, str):
            raise _bad(where, f"{field}.anchor_scheme", "must be a string")
        if scheme not in ANCHOR_SCHEMES:
            raise _bad(
                where,
                f"{field}.anchor_scheme",
                f"{scheme!r} is not one of {', '.join(ANCHOR_SCHEMES)}",
            )
        anchor = MeasureAnchor(paper, chunk_id, scheme, raw["span"])
        try:
            _span_claim(anchor)
        except BadInput as err:
            raise _bad(where, f"{field}.span", str(err)) from err
        return anchor

    def _source_agreement(
        self, raw: dict[str, Any], source: dict[str, Any], where: str, literal: str
    ) -> None:
        """The contract must pin THIS row's value, not merely some valid
        evidence: a row whose stated number or unit disagrees with the
        contract it carries would let an unrelated number ride on someone
        else's producer evidence."""
        value = source["value"]
        contract_number = value.get("number")
        contract_text = value.get("text")
        contract_unit = value["unit"]
        stated: list[tuple[str, float]] = []
        if _is_number(raw.get("value_num")):
            stated.append(("value_num", float(raw["value_num"])))
        literal_number = _literal_number(literal)
        if literal_number is not None:
            stated.append(("literal", literal_number))
        if contract_number is not None:
            for field, number in stated:
                if number != float(contract_number):
                    raise _bad(
                        where,
                        "computed_source",
                        f"the contract pins {float(contract_number):g} "
                        f"{contract_unit} but {field} states {number:g} — a "
                        "computed row must cite the value its own evidence "
                        "holds; re-derive the contract from this row's "
                        "number or fix the row",
                    )
            if (
                raw.get("value_text") not in (None, "")
                or raw.get("value_bool") is not None
            ):
                raise _bad(
                    where,
                    "computed_source",
                    f"the contract pins a number ({float(contract_number):g} "
                    f"{contract_unit}) but the row states a text/bool value — "
                    "the contract and the row describe different values",
                )
        else:
            if stated:
                raise _bad(
                    where,
                    "computed_source",
                    f"the contract pins text {contract_text!r} ({contract_unit}) "
                    "but the row states a number — the contract and the row "
                    "describe different values",
                )
            if raw.get("value_text") is not None and raw["value_text"] != contract_text:
                raise _bad(
                    where,
                    "computed_source",
                    f"the contract pins text {contract_text!r} but value_text "
                    f"is {raw['value_text']!r} — the row must cite the value "
                    "its own evidence holds",
                )
            bool_raw = raw.get("value_bool")
            if bool_raw is not None and ("true" if bool_raw else "false") != (
                contract_text or ""
            ):
                raise _bad(
                    where,
                    "computed_source",
                    f"the contract pins text {contract_text!r} but value_bool "
                    f"is {bool_raw} — the row must cite the value its own "
                    "evidence holds",
                )
        reported = raw.get("reported_unit")
        if reported is not None and reported.strip() != contract_unit:
            raise _bad(
                where,
                "computed_source",
                f"the contract freezes unit {contract_unit!r} but "
                f"reported_unit is {reported.strip()!r} — the literal and the "
                "contract must be printed in the same unit; restate one of them",
            )

    # -- rows ------------------------------------------------------------

    def row(
        self,
        raw: Any,
        *,
        index: int | None,
        literal: str | None,
        defaults: MeasureSpec | None = None,
    ) -> MeasureSpec:
        """One spec. ``defaults`` is the output when parsing an input: its
        subject, group and anchor are inherited."""
        where = _where(index)
        if not isinstance(raw, dict):
            raise BadInput(f"{where} must be an object", next=_PUT_NEXT)
        allowed = _ROW_FIELDS | (_OUTPUT_ONLY if index is None else frozenset({"text"}))
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise BadInput(
                f"{where}: unknown field(s) {unknown}",
                options=sorted(allowed),
                next=_PUT_NEXT,
            )
        if index is not None:
            lit = raw.get("literal", raw.get("text"))
            if "literal" in raw and "text" in raw and raw["literal"] != raw["text"]:
                raise _bad(where, "literal", "and text disagree; give one")
            literal = lit if isinstance(lit, str) else None
            if lit is not None and literal is None:
                raise _bad(where, "literal", "must be the printed string, as text")
        if literal is None or not literal.strip():
            raise BadInput(
                "a measure needs its literal: the exact printed string"
                + (" (put text=)" if index is None else f" ({where}.literal)"),
                next=_PUT_NEXT,
            )

        if raw.get("measurand") in (None, ""):
            raise _bad(where, "measurand", "is required (a taxon handle or path)")
        measurand = self.resolve_taxon(str(raw["measurand"]).strip())

        if raw.get("subject") not in (None, ""):
            subject = self._ref_id(raw["subject"], where, "subject")
        elif defaults is not None:
            subject = defaults.subject_ref_id
        else:
            raise _bad(where, "subject", "is required (the ref the number is about)")

        for name in _NUMBERS:
            if raw.get(name) is not None and not _is_number(raw[name]):
                raise _bad(where, name, f"{raw[name]!r} is not a number")
        for name in _STRINGS:
            if raw.get(name) is not None and not isinstance(raw[name], str):
                raise _bad(where, name, f"{raw[name]!r} is not a string")
        if raw.get("value_bool") is not None and not isinstance(
            raw["value_bool"], bool
        ):
            raise _bad(where, "value_bool", f"{raw['value_bool']!r} is not true/false")
        py_raw = raw.get("price_year")
        if isinstance(py_raw, str) and py_raw.strip().isdigit():
            py_raw = int(py_raw.strip())
        if py_raw is not None and (
            isinstance(py_raw, bool) or not isinstance(py_raw, int)
        ):
            raise _bad(
                where, "price_year", f"{raw['price_year']!r} is not a year (an int)"
            )

        anchor = (
            self._anchor(raw["anchor"], where, "anchor")
            if raw.get("anchor") is not None
            else (defaults.anchor if defaults is not None else None)
        )
        extras_raw = raw.get("extra_anchors")
        if extras_raw is not None and not isinstance(extras_raw, list):
            raise _bad(where, "extra_anchors", "must be a list of anchors")
        extras = [
            self._anchor(a, where, f"extra_anchors[{i}]")
            for i, a in enumerate(extras_raw or [])
        ]
        derived = raw.get("derived_from")
        if derived is not None and not isinstance(derived, list):
            raise _bad(where, "derived_from", "must be a list of measure ids")
        meta: dict[str, Any] = {}
        if raw.get("condition"):
            meta["condition"] = raw["condition"].strip()
        note = raw.get("note")
        if note is not None:
            if not isinstance(note, str):
                raise _bad(where, "note", f"{note!r} is not a string")
            if len(note) > _NOTE_MAX:
                raise _bad(
                    where,
                    "note",
                    f"is {len(note)} characters; the cap is {_NOTE_MAX}",
                )
            if note.strip():
                meta["note"] = note.strip()
        source = raw.get("computed_source")
        if source is not None:
            problems = computed_sources.validate_contract(source)
            if problems:
                raise _bad(where, "computed_source", "; ".join(problems))
            if raw.get("origin") != "computation":
                raise _bad(
                    where,
                    "origin",
                    "a computed_source pins a computed producer, so origin "
                    "must be 'computation' (where the number itself was "
                    "produced); a computed value filed as an experiment "
                    "misstates its provenance",
                )
            self._source_agreement(raw, source, where, literal)
            meta["computed_source"] = source
        group = raw.get("subject_group")
        if group is None and defaults is not None:
            group = defaults.subject_group
        return MeasureSpec(
            measurand_ref_id=measurand,
            literal=literal,
            subject_ref_id=subject,
            reported_unit=raw.get("reported_unit"),
            price_year=py_raw,
            subject=raw.get("subject_label"),
            subject_group=group,
            value_num=raw.get("value_num"),
            value_low=raw.get("value_low"),
            value_high=raw.get("value_high"),
            value_text=raw.get("value_text"),
            value_bool=raw.get("value_bool"),
            value_err=raw.get("value_err"),
            value_form=raw.get("value_form"),
            reference=raw.get("reference"),
            tier=raw.get("tier"),
            origin=raw.get("origin"),
            source_attribution=raw.get("source_attribution"),
            measurand_status=raw.get("measurand_status"),
            normalization=raw.get("normalization"),
            normalization_status=raw.get("normalization_status"),
            role=raw.get("role"),
            direction=raw.get("direction"),
            anchor=anchor,
            extra_anchors=extras,
            derived_from=(
                [_measure_id(d, where, "derived_from") for d in derived]
                if derived
                else None
            ),
            supersedes=(
                _measure_id(raw["supersedes"], where, "supersedes")
                if raw.get("supersedes") is not None
                else None
            ),
            meta=meta,
        )

    def run(
        self, text: Any, meta: dict[str, Any] | None, items: list[Any] | None
    ) -> ParsedRun:
        if not isinstance(text, str) or not text.strip():
            raise BadInput(
                'create {"path": "measure/put"} needs text=<the output\'s printed literal>',
                next=_PUT_NEXT,
            )
        if not isinstance(meta, dict) or not meta:
            raise BadInput(
                'create {"path": "measure/put"} needs meta={measurand, subject, ...}',
                next=_PUT_NEXT,
            )
        if items is not None and not isinstance(items, list):
            raise BadInput(
                "items= must be a list of input rows, each {measurand, literal, ...}",
                next=_PUT_NEXT,
            )
        output = self.row(meta, index=None, literal=text)
        inputs = [
            self.row(item, index=i, literal=None, defaults=output)
            for i, item in enumerate(items or [])
        ]
        run_key = meta.get("run_key")
        if run_key is not None and (
            not isinstance(run_key, str) or not run_key.strip()
        ):
            raise _bad("meta", "run_key", "must be a non-empty string")
        model = meta.get("model")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise _bad("meta", "model", "must be a non-empty string")
        return ParsedRun(output, inputs, run_key.strip() if run_key else None, model)


def flag_lines(
    rows: dict[int, dict[str, Any]], *, label: Callable[[int], str] | None = None
) -> list[str]:
    """One line per flagged row (id -> ``measure_detail`` dict): an escalation
    entry, or a literal not found in its anchored span. ``label`` formats
    the row's address — the ``mx`` handle on a real write, a placeholder
    on a dry-run preview whose ids are rolled back."""
    out: list[str] = []
    for mid, r in rows.items():
        mx = (
            label(mid)
            if label is not None
            else handle_registry.format_handle("measure", mid)
        )
        for entry in (r.get("meta") or {}).get("escalation") or []:
            rule = entry.get("rule", "flag") if isinstance(entry, dict) else str(entry)
            detail = (
                ", ".join(f"{k}={v}" for k, v in entry.items() if k != "rule")
                if isinstance(entry, dict)
                else ""
            )
            out.append(
                f"{mx} escalation {rule}"
                + (f" ({detail})" if detail else "")
                + " — excluded from best_measure until resolved"
            )
        if r.get("extraction_status") == "anchor_mismatch":
            out.append(
                f"{mx} anchor_mismatch — the literal {r['literal']!r} was not found "
                "in the anchored span; check the chunk and span"
            )
    return out
