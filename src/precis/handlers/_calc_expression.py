"""Interpret calculator syntax by constructing SymPy values directly."""

from __future__ import annotations

import ast
import operator
from typing import Any

from precis.errors import BadInput

_CONSTANTS = [
    "pi",
    "E",
    "I",
    "oo",
    "zoo",
    "nan",
    "EulerGamma",
    "GoldenRatio",
    "Catalan",
]
_FUNCTIONS = [
    "Abs",
    "Eq",
    "Ne",
    "Lt",
    "Le",
    "Gt",
    "Ge",
    "Min",
    "Max",
    "N",
    "Rational",
    "Integer",
    "sqrt",
    "cbrt",
    "root",
    "exp",
    "log",
    "sinh",
    "cosh",
    "tanh",
    "asinh",
    "acosh",
    "atanh",
    "re",
    "im",
    "conjugate",
    "arg",
    "floor",
    "ceiling",
    "sign",
    "integrate",
    "Integral",
    "diff",
    "Derivative",
    "limit",
    "Limit",
    "series",
    "summation",
    "Sum",
    "product",
    "Product",
    "solve",
    "solveset",
    "linsolve",
    "nonlinsolve",
    "dsolve",
    "simplify",
    "factor",
    "factor_list",
    "expand",
    "cancel",
    "apart",
    "together",
    "collect",
    "trigsimp",
    "Matrix",
    "ImmutableMatrix",
    "diag",
    "eye",
    "ones",
    "zeros",
    "det",
    "transpose",
    "factorial",
    "binomial",
    "gcd",
    "lcm",
    "isprime",
    "factorint",
    "divisors",
    "totient",
    "gamma",
    "erf",
    "erfc",
    "zeta",
    "FiniteSet",
    "Interval",
    "Union",
    "Intersection",
]
_BINARY = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_BASIC_METHODS = frozenset({"diff", "doit", "evalf", "subs"})
_MATRIX_METHODS = frozenset({"det", "inv", "eigenvals", "transpose", "rref", "rank"})
_BOOLEAN_OPTIONS = {"solve": {"dict", "set", "check"}, "Eq": {"evaluate"}}


def parse_expression(sympy: Any, source: str, angle_names: dict[str, Any]) -> Any:
    # Strings are outside this grammar. Convert caret before parsing so
    # exponentiation gets its usual right associativity and precedence.
    source = source.strip().replace("^", "**")
    tree = ast.parse(source, mode="eval")
    if sum(1 for _ in ast.walk(tree)) > 512:
        raise ValueError("too many expression nodes")
    constants = {name: getattr(sympy, name) for name in _CONSTANTS}
    functions = {name: getattr(sympy, name) for name in _FUNCTIONS}
    for name, value in angle_names.items():
        (functions if callable(value) else constants)[name] = value
    # Keep the conventional unknown functions used in ODE expressions.
    functions.update({name: sympy.Function(name) for name in ("f", "g", "h")})

    def evaluate(node: ast.AST) -> Any:
        match node:
            case ast.Constant(value=value) if type(value) is int:
                return sympy.Integer(value)
            case ast.Constant(value=value) if type(value) is float:
                literal = ast.get_source_segment(source, node)
                assert literal is not None
                return sympy.Float(literal.replace("_", ""))
            case ast.Constant(value=value) if type(value) is complex:
                literal = ast.get_source_segment(source, node)
                assert literal is not None
                return sympy.Float(literal[:-1].replace("_", "")) * sympy.I
            case ast.Name(id=name) if not name.startswith("_"):
                if name in constants:
                    return constants[name]
                return sympy.Symbol(name)
            case ast.UnaryOp(op=ast.UAdd(), operand=operand):
                return +evaluate(operand)
            case ast.UnaryOp(op=ast.USub(), operand=operand):
                return -evaluate(operand)
            case ast.BinOp(left=left, op=op, right=right) if type(op) in _BINARY:
                return _BINARY[type(op)](evaluate(left), evaluate(right))
            case ast.List(elts=items):
                return [evaluate(item) for item in items]
            case ast.Tuple(elts=items):
                return tuple(evaluate(item) for item in items)
            case ast.Set(elts=items):
                return {evaluate(item) for item in items}
            case ast.Dict(keys=keys, values=values) if None not in keys:
                return {
                    evaluate(key): evaluate(value)
                    for key, value in zip(keys, values, strict=True)
                    if key is not None
                }
            case ast.Call(func=ast.Name(id=name), args=args, keywords=keywords):
                if name not in functions:
                    raise BadInput(
                        f"unknown function in calc expression: {name!r}",
                        next="get(kind='calc', q='solve(Eq(x+1, 3), x)')",
                    )
                options = {}
                for keyword in keywords:
                    if (
                        keyword.arg is None
                        or keyword.arg not in _BOOLEAN_OPTIONS.get(name, ())
                        or keyword.arg in options
                        or not isinstance(keyword.value, ast.Constant)
                        or type(keyword.value.value) is not bool
                    ):
                        raise ValueError("unsupported function option")
                    options[keyword.arg] = keyword.value.value
                return functions[name](*(evaluate(arg) for arg in args), **options)
            case ast.Call(
                func=ast.Attribute(value=receiver, attr=name), args=args, keywords=[]
            ) if name in _BASIC_METHODS | _MATRIX_METHODS:
                value = evaluate(receiver)
                if (name in _BASIC_METHODS and isinstance(value, sympy.Basic)) or (
                    isinstance(value, sympy.MatrixBase)
                    and name in _MATRIX_METHODS | _BASIC_METHODS
                ):
                    return getattr(value, name)(*(evaluate(arg) for arg in args))
        raise ValueError("unsupported calculator syntax")

    return evaluate(tree.body)
