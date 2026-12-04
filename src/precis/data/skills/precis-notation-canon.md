---
id: precis-notation-canon
family: drafting
title: precis — notation canon for authored claim sentences and memory text
summary: unit, exponent, dash and approximation spelling for claim sentences, nanopub titles and memory text, plus ISO date formats and source lines for authored prose — claim notation is hashed into pub_id
answers:
  - how should I spell a unit, exponent, or dash in a taproot claim sentence?
  - why did my claim get blocked at approve for notation?
  - do I have to type the canonical symbols when searching?
  - how do I spell units and exponents in a memory title or body?
  - may a memory keep TeX math?
  - what date format do I use in memory, todo or gripe prose?
  - how do I format a source line?
applies-to: finding/put, finding/edit claim-hub title text; memory/put, memory/edit title and body (non-blocking AUDIT:notation warning); taproot/notation.py::lint_notation; nanopub mint-gate title checks; search with t="finding" query wording — see precis-search-help "Notation"
status: active
tags: [drafting, troubleshooting]
kinds: [finding, memory]
---

# precis-notation-canon — one spelling per quantity

The canon governs every authored claim sentence **and memory text** (title
and body; Reto ruling 2026-11-13): `sp²` not `$sp^2$`, `cm²` not `cm^2`,
`×`, `≈`, `−`, letter subscripts ASCII (`E_g`). A memory is not hashed, so
there the reasons below reduce to the second one: a machine reads it far
more often than its author does. `memory/put`/`memory/edit` run
`lint_notation` over the authored text and append a non-blocking
`AUDIT:notation` warning (the write always lands; a clean rewrite clears
the tag; a gardener pass normalizes flagged nodes by anchored edit).
Exceptions are listed under "Quotes are verbatim" below. If the canon does
not fit what you are writing, file `create {"path": "gripe/put", "link": "skill:precis-notation-canon", "rel": "raises-concern-about", "text": "<text>"}`
rather than improvising a spelling.

Claim sentences are hashed to derive `pub_id`
(`identity.py::normalize_text_for_hash` → NFKD-fold, lowercase,
whitespace-collapse). So notation is **load-bearing, not cosmetic**:
NFKD already forgives some spelling differences, and splits identity on
the rest.

**The second reason is reuse, and it settles the judgment calls.** A claim
sentence is read far more often by a machine than by a person: the first
read establishes that the claim and its citation are correct, every read
after that is an agent citing an already-verified hub. Normalize for *that*
reader — one spelling per quantity, no ambiguity to resolve, fewer tokens
to carry. `µS` beats `microsiemens` on both counts at once. This is the
test to apply when a rule is arguable: does it remove work for the second
reader? Kerning does not (`C₆₀` renders tightly and is still correct);
a bare `450C` does, because it could be Celsius, coulombs or carbon.

Forgiven (these converge for free): `cm²`≡`cm2`, `C₆₀`≡`C60`, `10⁵`≡`105`,
`µ` U+00B5 ≡ `μ` U+03BC.

**Not** forgiven — each of these mints a *second hub for the same claim*:
unit-internal spacing (`cm²V⁻¹s⁻¹` vs `cm² V⁻¹ s⁻¹`); solidus vs negative
exponent (`cm²/Vs` vs `cm² V⁻¹ s⁻¹`); superscript minus (`⁻` U+207B folds
to `−` U+2212, **not** to ASCII `-`); digit grouping (`4,600` vs `4600`).

## The notation table

| question | rule |
|---|---|
| exponents | UTF-8 superscript — `cm²`, `10⁻¹⁰`. Never `cm^2`, never TeX `$\mathrm{cm}^2$`. |
| compound units | negative exponents, space-separated: `cm² V⁻¹ s⁻¹`. |
| single denominator | solidus is fine and preferred: `mA/µm`, `mV/dec`, `S/cm`, `dI/dV`. Never a solidus with two denominators (`cm²/Vs` is ambiguous). Chemistry is not a unit: a formula or Miller-index facet after the slash (`PdH/Pd(111)`, `MoS2/Pt`, `Fe3O4/Au(110)`) never draws the warning. Neither do two all-caps named-method acronyms the slash merely joins (`CBMC/CFCMC`, `DFT/MD`) — a name pair, not a unit. |
| minus | `⁻` U+207B inside superscripts, `−` U+2212 standalone. Never ASCII hyphen as a minus. |
| digit grouping | **none** — `4600`, not `4,600`. Grouping is locale-dependent and is the single largest hash-splitter. |
| order of magnitude | SI prefix when one exists and the mantissa lands in 0.1–1000 (`4.6 nm`, `250 µm`); power of ten otherwise (`10¹¹ cm⁻²`, `1.0×10⁻⁶ S`). Never both (`10⁻⁶ µm`). |
| unit system | SI, except a field's own conventional unit where it is unambiguous (eV, Å, bar, °C, ppm, mol%, wt%). |
| multiplication | `×` U+00D7. Never `x`, never `*`. Spaced for arithmetic and dimensions (`3 × 10⁸`, `2 × 2 supercell`), unspaced for magnification and fold-change (`100×`, `3500×`). Every sense of `×` is multiplicative, so it never needs disambiguating — but see carve-out 3: a lowercase `x` in `Li_xCoO₂` or `Cu₂₋ₓS` is a composition variable, not a multiplier. |
| dashes | en dash `–`, unspaced, only for numeric ranges (`19–39°`) and compound method/element names (`DFT–NEGF`, `Cu–Zn`) — never as a clause separator. Em dash `—` (and ASCII stand-ins ` -- ` / spaced ` - `) is banned outright — see "Em-dash is never a claim separator" below. |
| negative-endpoint ranges | if either endpoint is negative, write the word: `−5 to 10 °C`, never `−5–10 °C`. An en dash abutting a minus sign is unreadable and genuinely ambiguous. |
| range with a typical value | typical value first, then the full range, joined by `across`: `≈9 GPa across 9–12 GPa`. Never state a bare midpoint on its own — a computed mean is an arithmetic artifact, not a measurement (authoring judgment for *when* to use this shape: [[precis-taproot-mint-help]]'s numeric-value policy). |
| unit placement in a range | one unit, stated once, after the second endpoint: `9–12 GPa`. Never repeat it (`9 GPa–12 GPa`) or attach it to the first endpoint only (`9GPa–12 GPa`). |
| approximation | `≈`, no space before a bare quantity (`≈1 Å`); space when it's a binary relation with a symbol or computed expression on the left (`n ≈ 10²²`, `exp(8.12) ≈ 3400×`). Only for a numeral — `~` between two expressions is proportionality (`E_g ~ 1/W`), not approximation, and stays `~`. |
| percent / degrees | `50%`, `85°` unspaced; `300 K`, `25 °C` spaced. |
| temperature scale | **keep the scale the authors used** — never convert °C to K (carve-out 2). `°K` is banned outright (abolished 1967); a bare `C` after a number becomes `°C`, since `450C` is ambiguous between Celsius, coulombs and carbon. |

## Dates and source lines

Dates: use ISO, YYYY-MM-DD (e.g. 2026-12-03); timestamps stay ISO with Z.
Apply this to authored prose and skills. Keep source lines terse, for example
`Source: rs, voice, 2026-10-20`. Normalize older dates when editing the
surrounding prose.

## ASCII → UTF-8 fallback

**Letter sub/superscripts stay ASCII.** `K_d`, `E_g`, `ΔG_aq`, `R_Q`, `2^N`
keep underscore/caret form — don't hunt for a subscript letter. Unicode has
no subscript glyph for most letters (`d`, `g`, …), and the modifier
superscripts that do exist (`ᴺ`, U+1D3A) are a different character class
that renders inconsistently across surfaces. Only digits and `+`/`−`
actually sub/superscript (`cm²`, `10⁻¹⁰`); a letter stays ASCII
underscore/caret.

**ASCII → UTF-8 fallback — closed list.** Apply these spelling
substitutions wherever ASCII notation reaches an extraction:

| ASCII | UTF-8 | condition |
|---|---|---|
| `+/-` | `±` | a numeral on **both** sides |
| `ug` | `µg` | none — symbol → symbol |
| `micro`+unit word | `µ`+symbol | a numeral on the left |
| `degrees C`, `degree C` | ` °C` | a numeral on the left |
| `micrometer`, `micron` | `µm` | a numeral on the left |
| `x`, `*` (multiplication) | `×` | none |
| `Ohm` | `Ω` (so `kOhm` → `kΩ`) | none |
| `Angstrom` | `Å` | none |

**The numeral condition is load-bearing, not pedantry.** SI writes a unit
*symbol* with a numerical value and the unit *name* in words, so
`50 micrometres` → `50 µm` but `micron-scale particles` stays spelled out
— there is no value for the symbol to qualify. Without the `±` condition
the rule eats an oxidation state: `Zn2+-sensing` → `Zn2±sensing`, a
different and meaningless string that would have been signed into an
artifact. A rule that rewrites *some* occurrences of a unit must rewrite
all of them in the sentence — two spellings of one unit is worse than
either input. (Canon v3.1, `src/precis/taproot/notation.py`; the guard is
`_NUMERAL_LEFT`.)

Closed — don't extrapolate a spelling that isn't on this list without
adding a row. **Symbol respelling is not unit conversion.** Carve-out 2
below ("never convert the paper's unit") blocks changing a quantity's
*unit*; it does not block writing that same unit's UTF-8 symbol instead of
its ASCII spelling — `ug` → `µg` stays micrograms, it is not a conversion
to milligrams. Apply the fallback table wherever its condition column is
met; carve-out 2 does not gate it.

## Em-dash and terseness

**Em-dash is never a claim separator.** ` — ` (and its ASCII stand-ins
` -- ` and spaced ` - ` used the same way) splits a citation from a topic
— `Landauer 1957/1970 — conductance as transmission`, `Yoon & Guo 2007 —
NEGF upper bounds on GNR-FET performance, APL 91`. Measured across the
live corpus: 90 hubs contain an em-dash and **all 90** are this label
shape — none is a legitimate parenthetical. If the material really is
subordinate, replace the dash with a comma; far more often the two sides
are a citation and a topic, which means [[precis-taproot-mint-help]]'s "Claim
admissibility" was failing outright and the ref should never have carried
`TAPROOT:claim`. This is the single most reliable *syntactic* marker of
the bibliography-stub failure mode — that's why it earns its own rule
instead of living under terseness. En dash stays legal for ranges and
compound names (table above); do not let this rule bleed into those 102
correct uses, 42 of them numeric ranges.

**Terseness is a rule, not a preference.** Prefer the shortest sentence
that stays falsifiable and self-contained (see [[precis-taproot-mint-help]]'s
"Claim admissibility"). A sentence joining two assertions with "and" is
two atoms — split it; a 506-character claim is not an atomic claim.
Shorter atoms also close a known failure: the SMALL-tier extractor
collapses a multi-clause claim into one truncated atom, and an atom that
can't be multi-clause can't collapse that way.

## Carve-outs — these outrank the table

Three carve-outs, all of which **outrank the table**:

1. **Quote-containment wins.** The nanopub mint gate requires a structured
   quantity to appear in the quoted passage. If the source writes
   `0.05 ps` and never writes `50 fs`, keep `0.05 ps` — normalizing the
   magnitude would strand the claim outside its own evidence.
2. **Never convert the paper's unit.** Report the quantity in the unit the
   authors used (psi, barg, mol%, wt%, Å). Converting a measurement into
   units nobody wrote is its own kind of misquotation; record the
   conversion in `scope` if it helps, never in the sentence. This does not
   cover symbol respelling — the ASCII→UTF-8 fallback above is spelling,
   not conversion, and always applies.
   Temperature is the case that tempts hardest, so state it plainly: a
   scale carries information the number does not. `77 K` means liquid
   nitrogen, `4.2 K` liquid helium, `25 °C` ambient, `298 K` the standard
   reference state — converting destroys the signal that the value was
   *chosen*. Converting would also strand the quantity outside its own
   quote and fail the mint gate, and it invites the classic slip that a
   temperature *difference* of 5 °C is 5 K while a temperature *of* 5 °C
   is 278.15 K. **The sentence keeps the authors' scale; `scope` may carry
   the SI equivalent** — scope is for machine filtering, the sentence is
   for fidelity.
3. **Nomenclature is not notation.** Hyphens inside a defect or phase name
   (`5-8-5`, `H₅,₆,₇`) are name separators, not minus signs — leave them.
   The same holds for digits after a letter: they are not always
   stoichiometry. Crown ethers and cryptands reuse `C` for "crown"
   (`DB18C6`, `15C5`), and `B3LYP`, `M06-2X`, `S22`, vitamin `B12`, point
   group `C4` and alkyl-chain labels (`C10-DNTT`) are all names. Measured
   over the live corpus, ~23% of naive element-plus-digit matches are
   nomenclature — which is why `formula-ascii-subscript` ships
   **detector-only** and is never auto-fixed. A lowercase `x` in a formula
   (`Li_xCoO₂`, `Cu₂₋ₓS`, `Ba₁₋ₓSrₓTiO₃`) is a composition variable and must
   never be rewritten to `×`. ASCII ionic charges (`Mg2+`, `Gd3+`) want a
   *superscript*, not a subscript.

**Quotes are verbatim and are never normalized.** The canon governs the
*authored* text only — a claim sentence, a memory title or body — never a
quoted span (text inside quotation marks, a `> ` blockquote, a fenced or
inline code span). Rewriting a quote to match it fails the mint gate, and
in a memory it falsifies the source. Treat a cited title in a DOI reference
entry as a verbatim quotation, even without quotation marks. Preserve the
published title, venue and author names for bibliographic matching.

**One exception for memory text: math that only works as math.** A
multi-line derivation may stay `$…$` / `$$…$$` KaTeX. A single-line
quantity never qualifies: write `sp²`, not `$sp^2$`. The memory writer's
lint skips `$$…$$` blocks and multi-line `$…$`, and flags single-line `$…$`.

## See also

- [[precis-taproot-mint-help]] — mint/reword doors, admissibility rubric
- [[precis-nanopub-help]] — mint gates
- [[precis-nanopub-claim-grammar-help]] — claim-sentence grammar
