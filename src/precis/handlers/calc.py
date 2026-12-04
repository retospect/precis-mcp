"""Local sympy-backed calculator. Stateless. No DB.

Pass an expression as `id=` (or `q=`); the result is the value. The SymPy
interpreter supports an allowlist of functions and methods for calculus,
equation solving, algebra, linear algebra, and number theory.
Trig takes **explicit angle units** on numeric arguments: ``sin(30 deg)``
→ ``1/2``, ``sin(1.5 rad)``; ``deg`` / ``°`` / ``\\circ`` and ``rad`` are
accepted, ``pi`` is already unambiguous (``sin(pi/6)``). A bare numeric
(``sin(30)``) is rejected with the two-reading hint. A *symbolic* argument
(``sin(x)`` inside ``integrate``/``diff``) stays sympy-native (unitless
symbol). Inverse trig (``asin(1/2)``) answers in sympy radians and appends
both forms (``30° (0.5236 rad)``). ``view='rad'`` is obsolete and ignored.

A query with an explicit ``to`` / ``in`` / ``->`` clause (``3 ft to m``,
``1 ton to kg``, ``100 degC to degF``) is a **unit conversion** — routed
to ``pint`` (curated, disambiguating unit registry) before sympy ever
sees it, so an agent gets local, offline, unambiguous conversions at no
API cost. Capability catalogue + examples live in the ``precis-calc-help``
skill, not here (handler stays token-light).

The interpreter constructs only allowlisted math values. A disposable worker
limits the resources consumed by expensive symbolic operations and rendering.
Inputs are capped at 4096 characters. Two local worker slots keep this
stateless kind independent of the database. Each worker has a five-second
deadline and a 512 MiB address-space budget. On macOS the budget starts
above the interpreter's initial VM mappings because the kernel rejects
limits below the existing map size.
Each conversion pays the cost of constructing a Pint registry because
the registry lives only for the lifetime of the worker.

The serve image installs precis and its dependencies into the virtual
environment. The handler launches its absolute interpreter path, so it
needs no PATH lookup. Python's isolated mode still loads the environment's
site-packages, where the wheel installs the worker alongside this handler.
SymPy evaluates in process, and Pint loads bundled unit definitions with
disk caching disabled. Neither evaluation path needs HOME or PYTHONPATH.

The evaluation half (`_calculate` and its helpers) lives in
:mod:`precis.handlers._calc_engine` so the one-shot worker imports a light
module: this module's ``precis.dispatch`` / ``precis.protocol`` handler
surface and ``precis.utils.units``' module-level pint would otherwise tax
every worker start (gr837510).
"""

from __future__ import annotations

import json
import subprocess
import sys
from threading import BoundedSemaphore
from typing import Any, ClassVar

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers._calc_engine import _complexity_error
from precis.protocol import Handler, KindSpec
from precis.response import Response

_MAX_EXPRESSION = 4096
_TIMEOUT_SECONDS = 5.0
_CALC_SLOTS = BoundedSemaphore(2)


class CalcHandler(Handler):
    #: computes expressions; stores nothing: the agent-write secret gate (dispatch) skips this kind.
    stores_opaque_text: ClassVar[bool] = True
    spec: ClassVar[KindSpec] = KindSpec(
        kind="calc",
        title="Calculator",
        description=(
            "Local symbolic and numeric computation via sympy: arithmetic, "
            "roots, trigonometry (sin/cos/tan/atan2, pi), calculus, linear "
            "algebra. Pass an expression as `id` (or `q`); the result is the "
            "value. Numeric trig angles need an explicit unit (sin(30 deg), "
            "sin(1.5 rad), sin(pi/6)); bare sin(30) is rejected. Symbolic "
            "args (sin(x) in a calculus op) stay sympy-native. "
            "A `to`/`in`/`->` clause is a local unit conversion via pint "
            "(3 ft to m; 1 ton to kg; 100 degC to degF) — offline, exact, "
            "disambiguating (metric_ton vs long_ton, US vs imperial_gallon)."
        ),
        supports_get=True,
        is_numeric=False,
        id_required=True,
        placement="system",
    )

    def __init__(self, *, hub: Hub) -> None:
        # Keep the dependency check at registration, even though calculations
        # import SymPy in the worker.
        import sympy  # noqa: F401

        _ = hub

    def get(
        self,
        *,
        id: str | int | None = None,
        view: str | None = None,
        q: str | None = None,
        **_kw: Any,
    ) -> Response:
        return _run_calculation(self._coerce_expr(id, q))

    @staticmethod
    def _coerce_expr(id: str | int | None, q: str | None) -> str:
        if isinstance(id, str) and id:
            return id
        if isinstance(id, int):
            return str(id)
        if isinstance(q, str) and q:
            return q
        raise BadInput(
            "calc requires an expression as `q` (or `id`)",
            next="get(kind='calc', q='2+3*4')",
        )


def _run_calculation(expr_str: str) -> Response:
    if len(expr_str) > _MAX_EXPRESSION:
        raise BadInput(
            "calc expression is too long",
            next="get(kind='calc', q='2+3*4')",
        )
    if not _CALC_SLOTS.acquire(blocking=False):
        raise BadInput(
            "calc is busy; retry shortly",
            next="get(kind='calc', q='2+3*4')",
        )
    try:
        # The deadline covers parsing, eager operations, simplification,
        # unit conversion and rendering. run() kills and reaps on timeout.
        proc = subprocess.run(
            [sys.executable, "-I", "-m", "precis.handlers._calc_worker"],
            input=json.dumps(expr_str),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            # The interpreter path is absolute. Isolated mode loads installed
            # packages from its site-packages, and Pint's default registry
            # reads bundled definitions without configuring a disk cache.
            env={"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise _complexity_error() from e
    except OSError as e:
        raise BadInput(
            "calc worker is unavailable",
            next="get(kind='calc', q='2+3*4')",
        ) from e
    finally:
        _CALC_SLOTS.release()
    if proc.returncode:
        raise BadInput(
            "calc worker failed; retry shortly",
            next="get(kind='calc', q='2+3*4')",
        )
    try:
        payload = json.loads(proc.stdout)
    except ValueError as e:
        raise BadInput(
            "calc worker returned an invalid response",
            next="get(kind='calc', q='2+3*4')",
        ) from e
    if "cause" in payload:
        raise BadInput(payload["cause"], next=payload["next"])
    return Response(body=payload["body"])
