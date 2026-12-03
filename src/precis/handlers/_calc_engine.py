"""Worker-side calculator evaluator — the light half of :mod:`precis.handlers.calc`.

The one-shot worker (:mod:`precis.handlers._calc_worker`) pays this
module's import on every ``calc`` call, so the module-level closure
stays light (gr837510): no ``precis.dispatch`` / ``precis.protocol``
handler surface, and no ``precis.utils.units`` — that pulls pint into
every worker start. ``sympy``, ``pint`` and the two units formatters
are imported lazily at their use sites instead.
"""

from __future__ import annotations

import re
import tokenize
from typing import Any

from precis.errors import BadInput
from precis.handlers._calc_expression import parse_expression
from precis.response import Response


def _complexity_error() -> BadInput:
    return BadInput(
        "calc exceeded its computation budget; try a smaller expression",
        next="get(kind='calc', q='2+3*4')",
    )


def _calculate(expr_str: str) -> Response:
    # A `to` / `in` / `->` clause means a unit conversion — hand it to
    # pint before sympy ever sees it (sympy would parse "3 ft to m" as
    # gibberish free symbols). Returns None when the query isn't a
    # conversion, so ordinary math falls straight through unchanged.
    unit_resp = _try_unit_conversion(expr_str)
    if unit_resp is not None:
        return unit_resp

    import sympy

    # Angles are explicit (gr336352): ``30 deg`` / ``1.5 rad`` literals
    # become unit-marker symbols, the trig wrappers resolve them and
    # reject a bare numeric argument; symbolic args stay sympy-native.
    # ``view='rad'`` (the old mode switch) is obsolete and ignored.
    used: dict[str, Any] = {"inv_value": None}
    local_dict = _angle_locals(sympy, used)
    marked = _mark_angle_units(expr_str)
    try:
        expr = parse_expression(sympy, marked, local_dict)
    except BadInput:
        raise
    except (SyntaxError, TypeError, ValueError, ArithmeticError, AttributeError) as e:
        # Hint uses ``q=`` to match the canonical example in
        # precis-overview / precis-help. The handler accepts
        # ``id=`` too, but teaching ``id=`` here trains agents to
        # mix kwargs across tool-kinds and trip over the q= vs
        # id= split elsewhere. (MCP critic MINOR — calc recovery
        # hint uses id= while canonical example uses q=.)
        if _is_unit_ish(expr_str):
            raise BadInput(
                f"could not parse expression: {expr_str!r}. That looks "
                "like a unit conversion — calc converts units when you "
                "give it a 'to' clause.",
                next="get(kind='calc', q='3 ft to m')",
            ) from e
        raise BadInput(
            f"could not parse expression: {expr_str!r}",
            next="get(kind='calc', q='2+3*4')",
        ) from e

    # Some sympy functions — notably ``solve`` and ``factor_list``
    # — run eagerly during parsing and return plain Python
    # containers (list / tuple / dict) rather than sympy objects.
    # The rest of the pipeline (``.is_number``, ``.doit()``,
    # ``.free_symbols``, ``simplify``) assumes a sympy Basic, so
    # without this short-circuit ``solve(Eq(x+1, 3), x)``
    # AttributeErrored with the cryptic ``'list' object has no
    # attribute 'is_number'`` that the next clause then masked as
    # "unsupported expression". sympy's own container kinds
    # (``FiniteSet``, ``ImmutableMatrix``, ``Tuple``) are Basic
    # subclasses and keep the fast path. (MCP critic round 2 —
    # calc solve unwired.)
    if isinstance(expr, (list, tuple, dict, set, frozenset, bool, int)):
        expr = _strip_collection(sympy, expr)
        return Response(body=f"{expr_str} = {_humanise(expr)}")

    try:
        result = _strip_angle_units(sympy, expr)
        result = result if getattr(result, "is_number", False) else result.doit()
    except (AttributeError, TypeError, ValueError, sympy.SympifyError) as e:
        raise BadInput(
            f"could not evaluate {expr_str!r} - unsupported expression. "
            "calc handles arithmetic, calculus, simplify, solve, and "
            "similar symbolic math; for Python builtins or I/O use a "
            "different tool.",
            next="get(kind='calc', q='integrate(sin(x), x)')",
        ) from e

    # The MCP critic flagged ``calc`` cheerfully echoing
    # ``malformed**broken = malformed**broken`` — sympy parses
    # arbitrary identifiers as free symbols, so an English
    # snippet like ``one plus two`` (or a typo'd op name) round-
    # trips through .doit() unchanged with no evaluation
    # actually happening. When the result is identical to the
    # input *and* contains free symbols rather than numeric
    # primitives, that's almost certainly the user mis-typing
    # rather than a deliberate symbolic expression.
    # (Critic MINOR m4.)
    try:
        simplified = (
            result if getattr(result, "is_number", False) else sympy.simplify(result)
        )
    except (MemoryError, RecursionError):
        raise
    except (ArithmeticError, AttributeError, TypeError, ValueError, sympy.SympifyError):
        simplified = result
    # ``getattr(..., set())`` would be the natural form here but
    # mypy's overload selection latches onto sympy's typed
    # ``free_symbols`` attribute and flags the default. Use the
    # ``hasattr`` + access pattern instead — same semantics.
    free_symbols = (
        simplified.free_symbols if hasattr(simplified, "free_symbols") else set()
    )
    if str(simplified).replace(" ", "") == expr_str.replace(" ", "") and free_symbols:
        # See the comment above the unsupported-expression raise
        # for the cause/next split rationale. Here ``next`` picks
        # ``solve(Eq(...))`` because it's the concrete shape the
        # cause text recommends (giving sympy "more structure").
        # (c4 cleanup.)
        if _is_unit_ish(expr_str):
            # A bare unit word (``hogshead``) or ``5 miles`` sympifies
            # to a lone/undecorated symbol — point at conversion, not
            # solve(Eq(...)).
            raise BadInput(
                f"{expr_str!r} names a unit but isn't a conversion. "
                "calc converts units when you give it a 'to' clause.",
                next="get(kind='calc', q='3 ft to m')",
            )
        raise BadInput(
            f"expression simplifies to itself: {expr_str!r}. "
            "calc evaluates expressions with operators; for bare "
            "symbolic identities give sympy more structure - wrap "
            "in solve(Eq(lhs, rhs), var) or similar.",
            next="get(kind='calc', q='solve(Eq(x+1, 3), x)')",
        )

    # A result that still carries free symbols named after units
    # (``3 feet`` → ``3*feet``) is a silent-garbage echo: the agent
    # meant a quantity, not a symbolic product. Append the conversion
    # nudge rather than let the echo read as success.
    unit_note = ""
    if free_symbols and _is_unit_ish(expr_str):
        unit_note = "\n(names a unit — for a conversion use 'to', e.g. q='3 ft to m')"
    return Response(
        body=f"{expr_str} = {_humanise(result)}"
        + _inverse_angle_note(sympy, result, used)
        + unit_note
    )


# Sympy's special constants render with cryptic names (``zoo``, ``oo``,
# ``nan``) that 7B callers misread as typos. Translate the trio into
# plain English in the response so the meaning is unambiguous. (MCP
# critic MINOR — calc 1/0 returns ``zoo`` with no explanation.)
_SYMPY_HUMAN_NAMES: dict[str, str] = {
    "zoo": "complex infinity (e.g. division by zero)",
    "oo": "+infinity",
    "-oo": "-infinity",
    "nan": "undefined (NaN)",
}


def _humanise(result: Any) -> str:
    """Render a sympy result, replacing opaque constants with English."""
    rendered = str(result)
    return _SYMPY_HUMAN_NAMES.get(rendered, rendered)


# ── unit conversion (pint) ─────────────────────────────────────────
#
# calc's second job: local, offline, unambiguous unit conversion. A
# query carrying an explicit ``to`` / ``in`` / ``->`` clause is routed
# here *before* sympy — sympy would read ``3 ft to m`` as the product of
# free symbols and cheerfully echo it. pint is chosen over
# sympy.physics.units for the curated, disambiguating registry: it keeps
# ``ton`` (US short) distinct from ``metric_ton``/``long_ton``, US
# ``gallon`` from ``imperial_gallon``, mass ``oz`` from ``fluid_ounce``,
# and *raises* on an unknown unit rather than silently inventing a
# symbol — which is exactly the "unambiguous" property we want.


# ``->`` is unambiguous; for the word separators we take the RIGHTMOST
# ``to``/``in`` (greedy ``.+``) so ``3 ft + 2 in to cm`` splits at
# `` to ``, leaving the inch in the source expression intact. ``to`` is
# tried before ``in`` because ``in`` collides with the inch unit.
_TO_RE = re.compile(r"^(?P<src>.+)\s+to\s+(?P<dst>\S.*)$", re.IGNORECASE)
_IN_RE = re.compile(r"^(?P<src>.+)\s+in\s+(?P<dst>\S.*)$", re.IGNORECASE)

# Split ``"100 degC"`` → magnitude ``100`` + unit ``degC`` for the offset-
# unit (temperature) path, where the magnitude and unit must be handed to
# pint's Quantity() separately (see _parse_quantity).
_MAGNITUDE_UNIT_RE = re.compile(
    r"^\s*(?P<mag>[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+(?P<unit>.+?)\s*$"
)

# Unit tokens for the "you named a unit but didn't ask to convert it"
# near-miss nudge (``3 feet``, ``hogshead``). Only ≥2-char, low-collision
# abbreviations + full names — bare ``m``/``g``/``l``/``in`` are omitted
# because they clash with ordinary symbolic variables and the English word
# "in". A number glued to one of these (``\d\s*<unit>``) is the strong
# signal; a few unambiguous nouns (``hogshead``, ``gallon``) also fire on
# their own. See _is_unit_ish — this only ever runs on already-degenerate
# input (parse-fail / bare-symbol echo), never on valid math.
_UNIT_TOKENS = (
    "cm|mm|km|nm|um|ft|yd|inch|inches|foot|feet|meter|meters|metre|metres|"
    "kilometer|kilometers|mile|miles|yard|yards|micron|microns|furlong|furlongs|"
    "kg|mg|lb|lbs|oz|gram|grams|kilogram|kilograms|pound|pounds|ounce|ounces|"
    "ton|tons|tonne|tonnes|stone|"
    "ml|cl|dl|gal|liter|liters|litre|litres|gallon|gallons|pint|pints|"
    "quart|quarts|cup|cups|hogshead|hogsheads|barrel|barrels|acre|acres|"
    "celsius|fahrenheit|kelvin|degC|degF|degK|"
    "joule|joules|calorie|calories|cal|kwh|watt|watts|psi|bar|atm|mph|kph|knot|knots"
)
_NUM_UNIT_RE = re.compile(rf"\d\s*(?:{_UNIT_TOKENS})\b", re.IGNORECASE)
_STANDALONE_UNIT_RE = re.compile(
    r"\b(?:hogshead|gallon|fahrenheit|celsius|kelvin|ounce|furlong|acre|"
    r"tonne|litre|liter|kilometer|kilogram|fluid_ounce)s?\b",
    re.IGNORECASE,
)


def _split_conversion(expr_str: str) -> tuple[str, str] | None:
    """Split ``"3 ft to m"`` → ``("3 ft", "m")`` when the query is a
    conversion, else ``None`` so ordinary math falls through to sympy."""
    if "->" in expr_str:
        src, _, dst = expr_str.partition("->")
        src, dst = src.strip(), dst.strip()
        return (src, dst) if src and dst else None
    for pattern in (_TO_RE, _IN_RE):
        m = pattern.match(expr_str)
        if m:
            src, dst = m.group("src").strip(), m.group("dst").strip()
            if src and dst:
                return src, dst
    return None


def _is_unit_ish(expr_str: str) -> bool:
    """True when the expression names a physical unit but *isn't* a
    conversion — the ``3 feet`` / ``hogshead`` near-miss where an agent
    reached for calc with a unit in hand but didn't use a ``to`` clause.

    Returns False for a real conversion (already routed to pint) so we
    never double-nudge. Callers gate this behind an already-degenerate
    result (parse failure or a bare-symbol echo), so it never fires on
    valid math — ``3 kg`` there is far more likely a unit than a stray
    ``kg`` symbol worth echoing.
    """
    if _split_conversion(expr_str) is not None:
        return False
    return bool(_NUM_UNIT_RE.search(expr_str) or _STANDALONE_UNIT_RE.search(expr_str))


def _parse_quantity(pint: Any, ureg: Any, text: str) -> Any:
    """Parse the source side into a pint Quantity.

    ``parse_expression`` handles unit arithmetic (``3 ft + 2 in``) but
    rejects offset units (temperature) with ``OffsetUnitCalculusError``:
    ``100 degC`` parses as ``100 * degC`` and multiplying a scalar by an
    offset unit is ambiguous. The string form ``Quantity("100 degC")``
    hits the same wall — the *only* form that works is magnitude and unit
    passed **separately** (``Quantity(100.0, "degC")``), which reads
    ``100 degC`` as a point on the scale, not a multiplication. So on the
    offset error we split the leading numeric magnitude from the unit and
    rebuild that way.

    A bare unit with no magnitude (``ft`` in ``ft to m``) can come back
    as a :class:`pint.Unit` rather than a Quantity on some pint versions;
    normalise it to ``1 <unit>`` so the caller always gets a Quantity
    with ``.magnitude`` / ``.to``.
    """
    try:
        parsed = ureg.parse_expression(text)
    except pint.OffsetUnitCalculusError:
        m = _MAGNITUDE_UNIT_RE.match(text)
        if m is None:
            raise
        parsed = ureg.Quantity(float(m.group("mag")), m.group("unit"))
    if isinstance(parsed, pint.Unit):
        return ureg.Quantity(1, parsed)
    return parsed


def _format_quantity(qty: Any) -> str:
    """Compact, low-token rendering: magnitude at 6 significant figures +
    the abbreviated unit symbol — ``0.9144 m``, ``96.52 cm``,
    ``907.185 kg``."""
    return f"{qty.magnitude:.6g} {qty.units:~}"


def _try_unit_conversion(expr_str: str) -> Response | None:
    """Return a converted-units :class:`Response`, or ``None`` when the
    query isn't a conversion (so ``get`` proceeds to sympy)."""
    split = _split_conversion(expr_str)
    if split is None:
        return None
    src, dst = split
    try:
        import pint
    except ImportError as e:
        # Detected a conversion but the optional dep is absent — say so
        # concretely rather than letting sympy mangle it downstream.
        raise BadInput(
            "unit conversion needs the optional 'pint' dependency; "
            "install precis-mcp[calc].",
            next="get(kind='calc', q='2+3*4')",
        ) from e

    ureg = pint.UnitRegistry()
    try:
        converted = _parse_quantity(pint, ureg, src).to(dst)
    except pint.UndefinedUnitError as e:
        raise BadInput(
            f"unknown unit in {expr_str!r}: {e}. Use a full, explicit unit "
            "name to disambiguate — metric_ton / long_ton, imperial_gallon, "
            "fluid_ounce.",
            next="get(kind='calc', q='1 ton to kg')",
        ) from e
    except pint.DimensionalityError as e:
        raise BadInput(
            f"incompatible units in {expr_str!r}: {e}",
            next="get(kind='calc', q='3 ft to m')",
        ) from e
    except (tokenize.TokenError, SyntaxError) as e:
        raise BadInput(
            f"could not parse expression: {expr_str!r}",
            next="get(kind='calc', q='3 ft to m')",
        ) from e
    except (pint.PintError, ValueError, TypeError, AssertionError) as e:
        # Everything else pint can throw (bad offset arithmetic, parse
        # gaps) — keep the agent-facing message short + structural.
        raise BadInput(
            f"could not convert {expr_str!r}: {e}",
            next="get(kind='calc', q='3 ft to m')",
        ) from e

    return Response(body=f"{src} = {_format_quantity(converted)}")


_ANGLE_LIT_RE = re.compile(
    r"(?<![\w.])(\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+)\s*\^?\s*\{?"
    r"(\\circ|°|degrees|degree|deg|radians|radian|rad)\}?(?![A-Za-z0-9_(])"
)

_DEG_MARK = "angleunit_deg__"
_RAD_MARK = "angleunit_rad__"


def _mark_angle_units(expr_str: str) -> str:
    """Rewrite ``30 deg`` / ``30°`` / ``30\\circ`` / ``1.5 rad`` literals
    to ``(30*angleunit_deg__)`` / ``(1.5*angleunit_rad__)`` marker products
    the trig wrappers resolve — so a bare numeric argument is
    distinguishable from a unit-tagged one."""

    def sub(m: re.Match[str]) -> str:
        mark = _RAD_MARK if m.group(2).startswith("rad") else _DEG_MARK
        return f"({m.group(1)}*{mark})"

    return _ANGLE_LIT_RE.sub(sub, expr_str)


def _strip_angle_units(sympy: Any, expr: Any) -> Any:
    """Resolve the unit markers: deg → pi/180, rad → 1."""
    atoms = getattr(expr, "free_symbols", None)
    if not atoms:
        return expr
    subs = {}
    for sym in atoms:
        if sym.name == _DEG_MARK:
            subs[sym] = sympy.pi / 180
        elif sym.name == _RAD_MARK:
            subs[sym] = 1
    return expr.subs(subs) if subs else expr


def _strip_collection(sympy: Any, obj: Any) -> Any:
    """Resolve unit markers inside list/tuple/set/dict results."""
    if isinstance(obj, dict):
        return {
            _strip_collection(sympy, k): _strip_collection(sympy, v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple, set, frozenset)):
        return type(obj)(_strip_collection(sympy, v) for v in obj)
    return _strip_angle_units(sympy, obj)


def _inverse_angle_note(sympy: Any, result: Any, used: dict[str, Any]) -> str:
    """Both forms of a numeric inverse-trig result (the caller named no
    unit, so respond with both: ``30° (0.5236 rad)``)."""
    if used.get("inv_value") is None or result != used["inv_value"]:
        return ""
    if not getattr(result, "is_number", False):
        return ""
    try:
        radians = float(result)
    except (TypeError, ValueError):
        return ""
    # Lazy: precis.utils.units imports pint at module level — too heavy
    # for every worker start (see the module docstring).
    from precis.utils.units import format_angle_both

    return f"\n(angle: {format_angle_both(radians)})"


def _angle_locals(sympy: Any, used: dict[str, Any]) -> dict[str, Any]:
    """Trig builtins with explicit angle units on **numeric** arguments.

    A forward function's numeric argument must carry a unit
    (``30 deg`` / ``1.5 rad`` markers) or be built from ``pi``
    (``pi/6`` is unambiguous radians); a bare numeric (``sin(30)``) is
    rejected with the shared two-reading hint. A *symbolic* argument
    (``sin(x)`` inside ``integrate``) passes to sympy untouched — the
    symbol is unitless, so there is no ambiguity and calculus stays
    clean. Inverse functions return sympy-native radians;
    ``used['inv_value']`` records the result so the answer gains the both-forms note.
    """
    deg_sym, rad_sym = sympy.Symbol(_DEG_MARK), sympy.Symbol(_RAD_MARK)
    out: dict[str, Any] = {_DEG_MARK: deg_sym, _RAD_MARK: rad_sym}
    markers = {deg_sym, rad_sym}

    def fwd(name: str, fn: Any) -> Any:
        def f(a: Any) -> Any:
            # Strict coercion accepts math values without a string parser.
            arg = sympy.sympify(a, strict=True)
            syms = set(getattr(arg, "free_symbols", set()))
            if syms - markers:
                return fn(arg)  # symbolic → sympy-native
            if syms or arg.has(sympy.pi) or arg == 0:
                return fn(_strip_angle_units(sympy, arg))
            if arg.is_finite:
                # Lazy: precis.utils.units imports pint at module level —
                # too heavy for every worker start (see the module docstring).
                from precis.utils.units import format_dsl_number

                shown = format_dsl_number(float(arg))
            else:
                shown = str(arg)
            raise BadInput(
                f"{name}({shown}): an angle argument needs an explicit unit",
                next=(
                    f"{name}({shown} deg)? {name}({shown} rad)? "
                    f"(or build from pi: {name}(pi/6))"
                ),
            )

        return f

    def inv(fn: Any) -> Any:
        def f(a: Any) -> Any:
            out_val = fn(a)
            if not getattr(sympy.sympify(a, strict=True), "free_symbols", set()):
                used["inv_value"] = out_val
            return out_val

        return f

    for name in ("sin", "cos", "tan", "sec", "csc", "cot"):
        out[name] = fwd(name, getattr(sympy, name))
    for name in ("asin", "acos", "atan", "acot", "asec", "acsc"):
        out[name] = inv(getattr(sympy, name))

    def _atan2(y: Any, x: Any) -> Any:
        if not (
            getattr(sympy.sympify(y, strict=True), "free_symbols", set())
            or getattr(sympy.sympify(x, strict=True), "free_symbols", set())
        ):
            used["inv_value"] = sympy.atan2(y, x)
        return sympy.atan2(y, x)

    out["atan2"] = _atan2
    return out
