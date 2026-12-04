"""The literal model of a Python string expression, and writing it back.

A string expression (one literal, or several joined by implicit concatenation)
is read into :class:`Part` objects. A part is a list of items: :class:`Lit` (one
decoded character with its source spelling), :class:`Unit` (an f-string
replacement field, kept verbatim) and :class:`Code` (a replacement field the
codemod adds). :func:`emit_part` writes a modified part back as source.

Only parts the codemod modified are re-emitted; every other part keeps its
source text byte for byte.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field

_SIMPLE = {
    "\\": "\\",
    "'": "'",
    '"': '"',
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}
_OCTAL = "01234567"
_HEX = "0123456789abcdefABCDEF"
_PREFIX = re.compile(r"([A-Za-z]*)('''|\"\"\"|'|\")")


@dataclass(frozen=True)
class Lit:
    """One decoded character. ``raw`` is its source spelling ('' if synthesized)."""

    ch: str
    raw: str = ""


@dataclass(frozen=True)
class Unit:
    """An f-string replacement field as written, braces included."""

    text: str


@dataclass(frozen=True)
class Code:
    """A replacement field the codemod writes; ``variants`` maps an inner quote
    character to the expression text spelled with that quote."""

    variants: Mapping[str, str]

    def expr(self, quote: str) -> str:
        return self.variants.get(quote) or next(iter(self.variants.values()))


Item = Lit | Unit | Code


@dataclass
class Part:
    """One string token of an expression."""

    start: int
    end: int
    prefix: str
    quote: str
    items: list[Item]
    is_f: bool
    raw: bool
    continuation: bool = False
    text: str = ""
    units: list[tuple[int, int]] = field(default_factory=list)

    @property
    def triple(self) -> bool:
        return len(self.quote) == 3


def split_token(text: str) -> tuple[str, str, str]:
    """``(prefix, quote, body)`` of the source of one string token."""
    m = _PREFIX.match(text)
    if m is None:
        raise ValueError(f"not a string token: {text[:20]!r}")
    quote = m.group(2)
    return m.group(1), quote, text[m.end() : len(text) - len(quote)]


def split_start(text: str) -> tuple[str, str]:
    """``(prefix, quote)`` of an opening token such as ``rf\"\"\"``."""
    m = _PREFIX.match(text)
    if m is None:
        raise ValueError(f"not a string start: {text[:20]!r}")
    return m.group(1), m.group(2)


def decode(body: str, *, raw: bool, fstring: bool) -> tuple[list[Lit], bool]:
    """Decode the literal text of a string body into :class:`Lit` items.

    Returns the items and whether a backslash-newline continuation was seen
    (it decodes to nothing: a :class:`Lit` with no character). With ``fstring``, ``{{`` and
    ``}}`` are one brace each. Newlines are normalized to ``\\n`` like the
    tokenizer does.
    """
    out: list[Lit] = []
    continuation = False
    i = 0
    n = len(body)
    while i < n:
        c = body[i]
        if c == "\r":
            width = 2 if body[i + 1 : i + 2] == "\n" else 1
            out.append(Lit("\n", body[i : i + width]))
            i += width
            continue
        if fstring and c in "{}":
            if body[i + 1 : i + 2] == c:
                out.append(Lit(c, c + c))
                i += 2
            else:  # a lone brace cannot be literal text; keep it visible
                out.append(Lit(c, c))
                i += 1
            continue
        if c != "\\" or raw:
            out.append(Lit(c, c))
            i += 1
            continue
        if i + 1 >= n:
            out.append(Lit("\\", "\\"))
            i += 1
            continue
        e = body[i + 1]
        if e == "\n" or e == "\r":
            width = 3 if body[i + 1 : i + 3] == "\r\n" else 2
            continuation = True
            out.append(Lit("", body[i : i + width]))
            i += width
            continue
        if e in _SIMPLE:
            out.append(Lit(_SIMPLE[e], body[i : i + 2]))
            i += 2
            continue
        if e in _OCTAL:
            j = i + 1
            while j < n and j < i + 4 and body[j] in _OCTAL:
                j += 1
            out.append(Lit(chr(int(body[i + 1 : j], 8)), body[i:j]))
            i = j
            continue
        if e in "xuU":
            width = {"x": 2, "u": 4, "U": 8}[e]
            digits = body[i + 2 : i + 2 + width]
            if len(digits) == width and all(d in _HEX for d in digits):
                out.append(Lit(chr(int(digits, 16)), body[i : i + 2 + width]))
                i += 2 + width
                continue
        if e == "N" and body[i + 2 : i + 3] == "{":
            close = body.find("}", i + 3)
            if close != -1:
                try:
                    char = unicodedata.lookup(body[i + 3 : close])
                except KeyError:
                    char = ""
                if char:
                    out.append(Lit(char, body[i : close + 1]))
                    i = close + 1
                    continue
        # an unknown escape keeps its backslash
        out.append(Lit("\\", "\\"))
        i += 1
    return out, continuation


# --- writing ------------------------------------------------------------------


def _escape(ch: str, quote: str, triple: bool) -> str:
    if ch == "\\":
        return "\\\\"
    if ch == quote and not triple:
        return "\\" + ch
    if ch == "\n":
        return "\n" if triple else "\\n"
    if ch == "\r":
        return "\\r"
    if ch == "\t":
        return "\\t"
    if ch.isprintable() or ch == quote:
        return ch
    code = ord(ch)
    if code < 0x100:
        return f"\\x{code:02x}"
    if code < 0x10000:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def seal_triple(body: str, quote: str) -> str:
    """Escape quote characters that would end a triple-quoted literal early."""
    out: list[str] = []
    run = 0
    backslashes = 0
    ends_bare = False
    for ch in body:
        ends_bare = ch == quote and backslashes % 2 == 0
        if ends_bare:
            run += 1
            if run == 3:
                out.append("\\")
                run = 1
        else:
            run = 0
        backslashes = backslashes + 1 if ch == "\\" else 0
        out.append(ch)
    if ends_bare:
        out.insert(len(out) - 1, "\\")
    return "".join(out)


def choose_quote(items: list[Item], original: str) -> str:
    """Keep a triple quote; for one line pick the quote that needs fewer escapes
    (ties: the double quote, as ruff format prefers)."""
    if len(original) == 3:
        return original
    singles = sum(isinstance(i, Lit) and i.ch == "'" for i in items)
    doubles = sum(isinstance(i, Lit) and i.ch == '"' for i in items)
    return "'" if singles < doubles else '"'


def emit_part(part: Part) -> str:
    """Source text of a modified part (prefix, quotes, body)."""
    needs_f = part.is_f or any(isinstance(i, (Unit, Code)) for i in part.items)
    quote = choose_quote(part.items, part.quote)
    triple = len(quote) == 3
    q = quote[0]
    inner = '"' if q == "'" else "'"
    same = quote == part.quote
    out: list[str] = []
    for item in part.items:
        if isinstance(item, Unit):
            out.append(item.text)
        elif isinstance(item, Code):
            out.append("{" + item.expr(inner) + "}")
        elif needs_f and item.ch and item.ch in "{}":
            out.append(item.ch * 2)
        elif item.raw and same and not part.raw:
            out.append(item.raw)
        else:
            out.append(_escape(item.ch, q, triple))
    body = "".join(out)
    if triple:
        body = seal_triple(body, q)
    letters = part.prefix.replace("u", "").replace("U", "") if needs_f else part.prefix
    if needs_f and "f" not in letters.lower():
        letters += "f"
    return f"{letters}{quote}{body}{quote}"


# --- code literals --------------------------------------------------------------


def py_str(value: str, prefer: str = '"') -> str:
    """A Python string literal for ``value``, one line, ``prefer`` quote unless
    the other needs fewer escapes."""
    other = "'" if prefer == '"' else '"'
    quote = other if value.count(prefer) > value.count(other) else prefer
    return quote + "".join(_escape(c, quote, False) for c in value) + quote


def py_fstring(pieces: list[str | Unit], prefer: str = '"') -> str:
    """An f-string literal from literal text pieces and verbatim units."""
    text = "".join(p for p in pieces if isinstance(p, str))
    other = "'" if prefer == '"' else '"'
    quote = other if text.count(prefer) > text.count(other) else prefer
    out = []
    for piece in pieces:
        if isinstance(piece, Unit):
            out.append(piece.text)
        else:
            out.append(
                "".join(c * 2 if c in "{}" else _escape(c, quote, False) for c in piece)
            )
    return "f" + quote + "".join(out) + quote


def py_value(value: object, prefer: str = '"') -> str:
    """Python source for a JSON-like value (str, int, float, bool, None, list, dict)."""
    if value is None or isinstance(value, bool):
        return repr(value)
    if isinstance(value, str):
        return py_str(value, prefer)
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(py_value(v, prefer) for v in value) + "]"
    if isinstance(value, dict):
        return (
            "{"
            + ", ".join(
                f"{py_value(str(k), prefer)}: {py_value(v, prefer)}"
                for k, v in value.items()
            )
            + "}"
        )
    raise TypeError(f"no Python spelling for {type(value).__name__}")
