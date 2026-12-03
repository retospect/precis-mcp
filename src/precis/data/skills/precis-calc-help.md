---
id: precis-calc-help
family: tools
title: precis — the calc kind (local SymPy CAS)
summary: an exact, free, local computer-algebra system — arithmetic, calculus (integrals/derivatives/limits/sums/ODEs), equation solving, algebra, linear algebra, number theory; trig with explicit angle units (sin(30 deg), sin(1.5 rad)); plus local unit conversion (3 ft to m; 1 ton to kg; 100 degC to degF) via pint
answers:
  - how do I do exact arithmetic or calculus without paying for Wolfram?
  - how do I convert units locally, like feet to meters?
  - how do I give calc an angle (degrees or radians)?
  - what should I do if calc returns an error?
applies-to: get (kind='calc')
kinds: [calc]
status: active
tags: [workflow]
---

# precis-calc-help — exact local math via SymPy

**Never convert units yourself — always through the tools.** Write each quantity in the unit you have (`"[3 0 0] nm"`, `12 lbf`) and let the tool convert; for a conversion you need, use `calc` (`3 ft to m`). A hand conversion is a silent-error site this policy exists to remove.

`calc` is a **local, free, exact** computer-algebra system (SymPy). Pass
an expression as `q=` (or `id=`) and the value comes back — no rounding,
no API, no cost. It is *not* a four-function calculator: it integrates,
solves, factors, and does linear algebra.

```python
get(kind="calc", q="2+3*4")  # → 14
get(kind="calc", q="sqrt(2)")  # → sqrt(2)   (exact, not 1.4142…)
get(kind="calc", q="Rational(1,3)+Rational(1,6)")  # → 1/2
```

`calc` vs `math`: `calc` is **local SymPy** — symbolic, exact, free. The
`math` kind is **Wolfram Alpha** — natural-language facts + world data,
*paid*. Reach for `math` for "population of Ireland"; reach for `calc`
for "integrate this".

## What it can do

| area | examples |
|------|----------|
| arithmetic & numerics | `2**64`, `(2+3*I)*(1-I)` (complex), `N(pi, 30)` (30-digit), exact fractions |
| roots & powers | `sqrt(2)`, `2**10`, `cbrt(27)` |
| **trigonometry** | `sin cos tan asin acos atan atan2`, `pi` — numeric angles need an explicit unit (see below) |
| **calculus** | **integrals** — indefinite `integrate(x**2, x)` → `x**3/3`, definite `integrate(exp(-x**2), (x, -oo, oo))` → `sqrt(pi)`; derivatives `diff(sin(x)*x**2, x)`; limits `limit(sin(x)/x, x, 0)` → `1`; Taylor series `series(cos(x), x, 0, 6)`; summations `Sum(1/n**2, (n, 1, oo)).doit()` → `pi**2/6`; ODEs `dsolve(Eq(f(x).diff(x), f(x)), f(x))` |
| equation solving | `solve(Eq(x**2-2, 0), x)` → `[-sqrt(2), sqrt(2)]`; `solveset(...)` for sets |
| algebra | `simplify(sin(x)**2 + cos(x)**2)` → `1`, `factor(x**3-1)`, `expand((x+1)**3)` |
| linear algebra | `Matrix([[1,2],[3,4]]).inv()`, `.det()`, `.eigenvals()` |
| number theory | `factorint(360)` → `{2:3, 3:2, 5:1}`, `gcd(48,36)`, `isprime(97)` |

Use `oo` for ∞, `I` for the imaginary unit, `pi`/`E` for the constants.
Wrap any exact result in `N(...)` for a decimal (`N(pi, 30)` sets the
precision). Symbols are free — `x`, `n`, `f` need no declaration.

## Angles: explicit units

Numeric trig arguments **name their unit**: `deg` / `°` / `\circ` for
degrees, `rad` for radians. A bare `sin(30)` is rejected with the
two-reading hint (`sin(30 deg)? sin(30 rad)?`). `pi` is already
unambiguous. Symbolic arguments stay sympy-native, so calculus is clean:

```python
get(kind="calc", q="sin(30 deg)")  # → 1/2
get(kind="calc", q="N(sin(1.5 rad))")  # → 0.997495
get(kind="calc", q="sin(pi/6)")  # → 1/2
get(kind="calc", q="integrate(sin(x), x)")  # → -cos(x)
```

Inverse functions return sympy's radians and add both forms, since you
named no unit:

```python
get(kind="calc", q="asin(1/2)")  # → pi/6   (angle: 30° (0.5236 rad))
```

`view='rad'` / `view='deg'` are obsolete and ignored.

## Convert units in a calculation

A query with an explicit **`to`**, **`in`**, or **`->`** clause is a unit
conversion — handled locally by `pint`, exact and offline, before SymPy
ever sees it. No Wolfram, no API, no cost.

```python
get(kind="calc", q="3 ft to m")  # → 3 ft = 0.9144 m
get(kind="calc", q="100 km -> mi")  # → 100 km = 62.1371 mi
get(kind="calc", q="5 km in miles")  # → 5 km = 3.10686 mi
get(kind="calc", q="ft to m")  # → ft = 0.3048 m   (bare factor, no magnitude)
get(kind="calc", q="3 ft + 2 in to cm")  # → 3 ft + 2 in = 96.52 cm   (unit arithmetic)
get(kind="calc", q="100 degC to degF")  # → 100 degC = 212 °F   (temperature)
```

**Disambiguation is the point.** Bare names resolve to a documented
default; use the explicit name when you mean the other one. `pint`
*raises* on an unknown unit rather than guessing — so a conversion is
never silently wrong.

| you write | you get | the other one |
|-----------|---------|---------------|
| `1 ton to kg` | `907.185 kg` (US short ton) | `1 metric_ton`/`1 tonne` → `1000 kg`; `1 long_ton` → `1016.05 kg` |
| `1 gallon to L` | `3.78541 l` (US) | `1 imperial_gallon to L` → `4.54609 l` |
| `1 oz to g` | `28.3495 g` (mass) | `1 fluid_ounce to mL` → `29.5735 ml` |

(Units render with pint's abbreviated symbols — liter as `l`/`ml`,
temperature as `°C`/`°F`. You may *write* `L` either way; pint accepts it.)

Errors are actionable: `3 ft to kg` (incompatible dimensions) and
`3 blorp to m` (unknown unit) both refuse with a copy-pasteable `next=`.
For a **conversion factor** with math attached, both sides can carry
units and arithmetic (`3 ft + 2 in to cm`); for pure symbolic math with
no units, it's the plain SymPy path above.

> `calc` conversions vs `math` (Wolfram): reach for `calc` for any
> ordinary unit conversion — it's local, exact, and free. `math`
> stays for the natural-language / world-data long tail.

## Supported expression syntax

Use explicit multiplication (`2*x`) and `**` or `^` for powers. Bare
identifiers are symbols. Use `f(x)`, `g(x)`, or `h(x)` for unknown
functions in differential equations. Constants include `pi`, `E`, `I`,
`oo`, `zoo`, `nan`, `EulerGamma`, `GoldenRatio`, and `Catalan`.

| area | accepted function calls |
|------|-------------------------|
| arithmetic and relations | `Abs Eq Ne Lt Le Gt Ge Min Max N Rational Integer sqrt cbrt root exp log re im conjugate arg floor ceiling sign` |
| trigonometry | `sin cos tan cot sec csc asin acos atan acot asec acsc atan2 sinh cosh tanh asinh acosh atanh` |
| calculus | `integrate Integral diff Derivative limit Limit series summation Sum product Product` |
| solving and algebra | `solve solveset linsolve nonlinsolve dsolve simplify factor factor_list expand cancel apart together collect trigsimp` |
| matrices | `Matrix ImmutableMatrix diag eye ones zeros det transpose` |
| number theory and special functions | `factorial binomial gcd lcm isprime factorint divisors totient gamma erf erfc zeta` |
| sets | `FiniteSet Interval Union Intersection` |

Use `.diff()`, `.doit()`, `.evalf()`, and `.subs()` on SymPy values.
Matrices also accept `.det()`, `.inv()`, `.eigenvals()`, `.transpose()`,
`.rref()`, and `.rank()`. Keyword arguments are limited to boolean
`dict`, `set`, and `check` on `solve` and boolean `evaluate` on `Eq`.
Methods take positional arguments.

Earlier SymPy spellings such as `Symbol('x')`, `Function('f')(x)`, and
`Integer('1')` are refused. Write `x`, `f(x)`, and `1`. String literals,
attribute reads such as `M.T`, and calls outside the allowlist are
refused. Use `M.transpose()` for a transpose.

## Errors are actionable

- `expression is too long` means the input exceeds 4096 characters.
  Split it into smaller calculations.
- `calc is busy; retry shortly` means both worker slots are occupied.
  Retry the same expression shortly.
- `exceeded its computation budget` means the calculation hit a
  resource limit. Each worker has five seconds and up to 512 MiB of
  address space. Split the work or simplify the expression.
- `calc worker failed; retry shortly` means the worker exited before
  returning a result. Retry the same expression shortly.
- If an expression simplifies to itself, give it more structure, for
  example `solve(Eq(lhs, rhs), var)`.

Errors include a copy-pasteable `next=` example.
