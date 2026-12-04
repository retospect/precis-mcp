"""Stored kinetics census shared by the pathway plugin and the quest handler.

One query projects small fields, never result/graph blobs. Each axis is a
partition, so a poisoned chain fallback appears once in the failure table:
diagnosis first, then a classified TOF sign, non-positive TOF, chain fallback,
other failed MF, and finally none/unknown. Rung selection matches the readers'
KMC (>0), finite MF, finite chain precedence. No warning/reason prose is parsed.

The writers currently stamp ``kinetics_trusted`` on jobs, not pathways. A job
link alone cannot prove its verdict belongs to the current recomputed record;
absent a verdict on the pathway, report ``not recorded`` rather than borrowing
one or recalculating the trust gate from warnings. Environment basis is the
stored hash, never a hash inferred from config. Missing v2 records get their
own row on every axis, including pathways with only v1 kinetics.

Default tables show ten values plus the no-v2 row and exact remainder counts
so distinct basis hashes cannot exhaust the transport budget. Axis pages retain
full-value grouping and stable count/value ordering; only basis display is abbreviated.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any

from precis.errors import BadInput
from precis.format.table_lens import LENS_ARG_KEYS, lens_response, parse_lens_args
from precis.mcpd.verbcall import render_verb
from precis.response import Response
from precis.store import Store

_NO_V2 = "no v2 solve"
_MISSING = "not recorded"
_SUMMARY_VALUES = 10
_VALUES: dict[str, tuple[str, ...]] = {
    "kinetics_method": ("chain", "mean-field", "kMC", "none"),
    "failed_observables": ("yes", "no", _MISSING),
    "failure_class": (
        "none",
        "no positive steady state",
        "chain fallback",
        "mean-field failed",
        _MISSING,
    ),
    "bep_flux_share": ("0", "up to 0.1", "up to 0.5", "above 0.5", "none"),
    "kinetics_trusted": ("true", "false", _MISSING),
    "environment_basis": (_MISSING,),
}

# EXISTS avoids duplicate pathway rows when several candidates link one run.
# candidate_ref covers pre-harvest runs; related-to covers shared results.
_QUEST_SCOPE = """
AND (
    EXISTS (SELECT 1 FROM links direct
            WHERE direct.src_ref_id = p.ref_id
              AND direct.dst_ref_id = %(quest_id)s AND direct.relation = 'serves')
    OR EXISTS (
        SELECT 1 FROM links serves
        JOIN refs candidate ON candidate.ref_id = serves.src_ref_id
        WHERE serves.dst_ref_id = %(quest_id)s AND serves.relation = 'serves'
          AND candidate.kind = 'structure' AND candidate.retired_at IS NULL
          AND (
              p.meta->>'candidate_ref' = candidate.ref_id::text
              OR EXISTS (SELECT 1 FROM links related
                         WHERE related.relation = 'related-to'
                           AND ((related.src_ref_id = candidate.ref_id
                                 AND related.dst_ref_id = p.ref_id)
                                OR (related.dst_ref_id = candidate.ref_id
                                    AND related.src_ref_id = p.ref_id)))
          )
    )
)
"""

_PROJECTION = """
WITH records AS (
    SELECT p.ref_id,
           CASE WHEN jsonb_typeof(p.meta #> '{{results,kinetics_v2}}') = 'object'
                THEN p.meta #> '{{results,kinetics_v2}}'
                WHEN jsonb_typeof(p.meta->'kinetics_v2') = 'object'
                THEN p.meta->'kinetics_v2' END AS v2,
           p.meta->'kinetics_trusted' AS trusted,
           p.meta #>> '{{results,kinetics,environment_basis}}' AS basis
    FROM refs p
    WHERE p.kind = 'pathway' AND p.retired_at IS NULL
    {scope}
)
SELECT ref_id, v2 IS NOT NULL AND v2 <> '{{}}'::jsonb AS has_v2,
       v2 #> '{{tof_kmc,median}}' AS kmc,
       v2->'tof_mf' AS mf, v2->'tof_chain' AS chain,
       v2 #> '{{mf_status,ok}}' AS mf_ok,
       CASE WHEN jsonb_typeof(v2 #> '{{mf_status,failed_observables}}') = 'array'
            THEN jsonb_array_length(v2 #> '{{mf_status,failed_observables}}')
            END AS failed_observables,
       v2 #>> '{{mf_status,diagnosis,kind}}' AS diagnosis,
       v2 #> '{{mf_status,diagnosis,covering}}' AS covering,
       v2 #>> '{{mf_status,tof_sign,class}}' AS tof_sign,
       v2->'bep_flux_share' AS bep_flux_share,
       trusted, basis
FROM records ORDER BY ref_id
"""


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _classes(row: dict[str, Any]) -> dict[str, str]:
    if not row["has_v2"]:
        return dict.fromkeys(_VALUES, _NO_V2)
    kmc, mf, chain = (_number(row[k]) for k in ("kmc", "mf", "chain"))
    if kmc is not None and kmc > 0:
        method, tof = "kMC", kmc
    elif mf is not None:
        method, tof = "mean-field", mf
    elif chain is not None:
        method, tof = "chain", chain
    else:
        method, tof = "none", None

    diagnosis = row["diagnosis"]
    if diagnosis == "poisoned_surface":
        covering = row["covering"]
        species = (
            sorted({s for s in covering if isinstance(s, str) and s})
            if isinstance(covering, list)
            else []
        )
        failure = "poisoned surface: " + (", ".join(species) or _MISSING)
    elif diagnosis:
        failure = "diagnosis: " + diagnosis
    elif tof is not None and tof <= 0 and row["tof_sign"]:
        failure = "tof_sign: " + row["tof_sign"]
    elif tof is not None and tof <= 0:
        failure = "no positive steady state"
    elif row["mf_ok"] is False:
        failure = "chain fallback" if method == "chain" else "mean-field failed"
    else:
        failure = "none" if row["mf_ok"] is True else _MISSING

    share = _number(row["bep_flux_share"])
    band = "none"
    if share is not None and share >= 0:
        if share == 0:
            band = "0"
        elif share <= 0.1:
            band = "up to 0.1"
        elif share <= 0.5:
            band = "up to 0.5"
        else:
            band = "above 0.5"
    failed = row["failed_observables"]
    trusted = row["trusted"]
    return {
        "kinetics_method": method,
        "failed_observables": _MISSING if failed is None else "yes" if failed else "no",
        "failure_class": failure,
        "bep_flux_share": band,
        "kinetics_trusted": (
            "true" if trusted is True else "false" if trusted is False else _MISSING
        ),
        "environment_basis": row["basis"] or _MISSING,
    }


def _page_arg(args: dict[str, Any], name: str, default: int, maximum: int) -> int:
    value = args.get(name, default)
    minimum = 0 if name == "offset" else 1
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise BadInput(
            f"kinetics-summary {name} must be an integer from {minimum} to {maximum}",
            next=f"args={{{name!r}: {default}}}",
        )
    return value


def _expand_basis_prefix(
    args: dict[str, Any], classified: list[tuple[int, dict[str, str]]]
) -> dict[str, Any]:
    """Make the displayed environment-basis selector executable in ``where``.

    The axis/summary/class views display :func:`_label`'s 12-character
    prefix, but the row lens matches values verbatim against the FULL stored
    hash — copying the displayed prefix into ``where`` selected nothing
    (gr592637 review). Expand a string condition to the full stored hashes
    it prefixes: one match collapses to the scalar, several become a set
    (the lens' list semantics), none passes through so the refusal/footer
    machinery reports it. ``not recorded``/``no v2 solve`` are exact classes
    and never prefix-expand.
    """
    where = args.get("where")
    if not isinstance(where, dict):
        return args
    cond = where.get("environment_basis")
    if not isinstance(cond, str) or cond in {_MISSING, _NO_V2}:
        return args
    fulls = sorted(
        {
            classes["environment_basis"]
            for _, classes in classified
            if classes["environment_basis"] not in {_MISSING, _NO_V2}
        }
    )
    matches = [basis for basis in fulls if basis.startswith(cond)]
    if not matches:
        return args
    out = dict(args)
    out["where"] = {
        **where,
        "environment_basis": matches[0] if len(matches) == 1 else matches,
    }
    return out


def _label(axis: str, value: str) -> str:
    if axis == "environment_basis" and value not in {_MISSING, _NO_V2}:
        return value[:12]
    return value


def kinetics_summary(
    store: Store, *, quest_id: int | None = None, args: dict[str, Any] | None = None
) -> str:
    """Render kinetics summary text for in-process callers."""
    return kinetics_summary_response(store, quest_id=quest_id, args=args).body


def kinetics_summary_response(
    store: Store, *, quest_id: int | None = None, args: dict[str, Any] | None = None
) -> Response:
    """Count live pathways, page an axis's values, or list a selected class."""
    args = args or {}
    allowed = {"axis", "page_size", "offset"}
    allowed |= LENS_ARG_KEYS if quest_id is not None else {"class"}
    unknown = sorted(set(args) - allowed)
    if unknown:
        raise BadInput(
            f"kinetics-summary does not accept args keys: {', '.join(unknown)}",
            options=sorted(allowed),
            next='use "axis": "failed_observables", "page_size": 20, "offset": 0',
        )
    page_size = _page_arg(args, "page_size", 20, 100)
    offset = _page_arg(args, "offset", 0, 2**63 - 1)
    selector = args.get("class")
    axis_arg = args.get("axis")
    if "axis" in args:
        if not isinstance(axis_arg, str) or axis_arg not in _VALUES:
            raise BadInput(
                f"unknown kinetics-summary axis {axis_arg!r}",
                options=list(_VALUES),
                next='use "axis": "environment_basis", "offset": 0',
            )
        if "class" in args or LENS_ARG_KEYS.intersection(args):
            raise BadInput(
                "kinetics-summary axis and class are mutually exclusive",
                next='use "axis": "environment_basis", "offset": 0',
            )
    row_lens = quest_id is not None and bool(LENS_ARG_KEYS.intersection(args))
    if row_lens and {"page_size", "offset"}.intersection(args):
        raise BadInput(
            "kinetics-summary row queries use limit and cursor",
            next='use "where": {"failed_observables": "yes"}, "limit": 20',
        )
    with store.pool.connection() as conn:
        cursor = conn.execute(
            _PROJECTION.format(scope=_QUEST_SCOPE if quest_id is not None else ""),
            {"quest_id": quest_id},
        )
        columns = [column.name for column in cursor.description or ()]
        rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
    classified = [(row["ref_id"], _classes(row)) for row in rows]
    counts = {
        axis: Counter({_NO_V2: 0, **dict.fromkeys(values, 0)})
        for axis, values in _VALUES.items()
    }
    for _, classes in classified:
        for axis, value in classes.items():
            counts[axis][value] += 1
    valid = sorted(
        f"{axis}={value}" for axis, values in counts.items() for value in values
    )
    scope = f"quest qu{quest_id}" if quest_id is not None else "all live pathways"
    header = f"Kinetics summary: {len(rows)} pathways ({scope})"

    def call(call_args: dict[str, Any]) -> str:
        return render_verb(
            "get",
            "quest" if quest_id is not None else "pathway",
            id=f"qu{quest_id}" if quest_id is not None else None,
            view="kinetics-summary",
            args=call_args,
        )

    if row_lens:
        schema = ["pathway", *_VALUES]
        spec = parse_lens_args(_expand_basis_prefix(args, classified), columns=schema)
        return lens_response(
            [{"pathway": f"pw{ref_id}", **classes} for ref_id, classes in classified],
            spec,
            columns=schema,
            render=lambda page, cols: "\n".join(
                [
                    " | ".join(cols),
                    *(" | ".join(row[col] for col in cols) for row in page),
                ]
            ),
            call=call,
            header=f"{header}\n\n",
            row_unit="pathways",
        )
    if "class" in args:
        selected_values: set[str] = set()
        axis, value = "", ""
        if isinstance(selector, str):
            axis, _, value = selector.partition("=")
            if selector in valid:
                selected_values.add(value)
            elif axis == "environment_basis" and len(value) == 12:
                selected_values.update(
                    basis
                    for basis in counts[axis]
                    if basis not in {_MISSING, _NO_V2} and basis.startswith(value)
                )
        if not selected_values:
            raise BadInput(
                f"unknown kinetics-summary class {selector!r}; valid values: "
                + ", ".join(valid),
                options=valid,
                next=call({"class": valid[0]}),
            )
        matches = [
            ref_id for ref_id, classes in classified if classes[axis] in selected_values
        ]
        page = matches[offset : offset + page_size]
        lines = [
            header,
            f"{selector}: {len(matches)} total; {len(page)} shown; offset {offset}",
            "",
            "pathway",
        ]
        lines.extend(f"pw{ref_id}" for ref_id in page)
        if offset + len(page) < len(matches):
            next_args = {
                "class": selector,
                "page_size": page_size,
                "offset": offset + page_size,
            }
            lines += ["", f"next: {call(next_args)}"]
        return Response(body="\n".join(lines))

    if isinstance(axis_arg, str):
        ranked_values = sorted(
            counts[axis_arg].items(), key=lambda item: (-item[1], item[0])
        )
        page_values = ranked_values[offset : offset + page_size]
        lines = [
            header,
            f"{axis_arg}: {len(ranked_values)} values; {len(page_values)} shown; offset {offset}",
            "",
            f"## {axis_arg}",
            "class | count",
        ]
        lines.extend(
            f"{axis_arg}={_label(axis_arg, value)} | {count}"
            for value, count in page_values
        )
        if offset + len(page_values) < len(ranked_values):
            next_args = {
                "axis": axis_arg,
                "page_size": page_size,
                "offset": offset + page_size,
            }
            lines += ["", f"next: {call(next_args)}"]
        return Response(body="\n".join(lines))

    lines = [
        header,
        "Each axis totals the population; copy a value into "
        + (
            '"where": {"<axis>": "<value>"}.'
            if quest_id is not None
            else "args={'class': '<axis>=<value>'}."
        ),
    ]
    for axis, values in counts.items():
        ranked = sorted(values.items(), key=lambda item: (-item[1], item[0]))
        limited = [item for item in ranked if item[0] != _NO_V2]
        shown = {value for value, _ in limited[:_SUMMARY_VALUES]} | {_NO_V2}
        lines += ["", f"## {axis}", "class | count"]
        lines.extend(
            f"{axis}={_label(axis, value)} | {count}"
            for value, count in ranked
            if value in shown
        )
        remaining = limited[_SUMMARY_VALUES:]
        if remaining:
            axis_args = {"axis": axis, "offset": ranked.index(remaining[0])}
            lines.append(
                f"other: {len(remaining)} values, {sum(count for _, count in remaining)} pathways; "
                f"{call(axis_args)}"
            )
    lines += [
        "",
        "Failure precedence: stored diagnosis, TOF sign, non-positive TOF, chain fallback, other failed MF.",
        "Unresolved slow mode omitted: no structured class found; warning/reason prose is not parsed.",
        "kinetics_trusted reads the pathway's stored verdict only; job verdicts cannot be tied reliably to the current solve.",
        "Environment basis shows 12 characters of the stored v1 hash; "
        + (
            "where accepts that displayed prefix or a full stored hash "
            "(a prefix matches every hash sharing it; "
            "columns=['environment_basis'] recovers the full hashes)."
            if quest_id is not None
            else "class accepts the full hash or prefix (all matches)."
        ),
        "Absent hashes and observables are not recorded, not clean/default.",
    ]
    return Response(body="\n".join(lines))
