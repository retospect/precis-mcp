"""TOON (Token-Oriented Object Notation) serialiser / deserialiser.

.. deprecated::
    Canonical implementation moved to :mod:`mcp_dispatch.toon`. When a version
    of ``mcp-dispatch`` carrying :mod:`mcp_dispatch.toon` is installed, this
    module transparently delegates to it; new code should import from
    ``mcp_dispatch.toon`` directly. This compatibility shim is scheduled for
    removal once ``precis-mcp`` bumps its ``mcp-dispatch`` floor.

The format we emit is the flat homogeneous-rows shape from
``b10-toon-output`` (git-only) §"Format spec":

    col1<TAB>col2<TAB>col3
    val1<TAB>val2<TAB>val3
    val1<TAB>val2<TAB>val3

That's TOON's tabular-section form, the part that gives the
~40 % token saving over JSON on lists of homogeneous records.
We deliberately do *not* implement TOON's hierarchical syntax
(nested objects, length-prefixed sub-arrays); those route
through JSON instead.

The audience is an LLM, not a parser. The dump rules are tuned
for token frugality and human-/agent-readability rather than
strict RFC 4180 round-trippability:

* A cell never carries a tab or a line break (gr740128). Each is
  written as a visible escape — ``\\t``, ``\\n``, ``\\r``, ``\\v``,
  ``\\f`` and ``\\uXXXX`` for the rest (:data:`_CELL_ESCAPES`) — so a
  title holding one cannot fake a row, shift a column or read as the
  end of the table. Quoting such a cell kept the raw character on
  the wire, which a line-based reader still saw as a broken row.
* A backslash already in the cell is **not** doubled: a call recipe
  (``text='a\\nb'``) or a LaTeX command (``\\nu``) reaches the reader
  exactly as stored. The price is that ``load`` reads a stored
  backslash-``n`` as a line break — one more shape that does not
  round-trip, below.
* A cell is wrapped in ``"..."`` **only** when it contains the
  separator, which after the escape step can only be a non-tab
  ``sep``.
* Bare double quotes inside cells are passed through verbatim.
  An LLM reads ``The "Bayes Factor" Revisited`` as a single cell
  far more readily than the RFC 4180 escape ``"The ""Bayes
  Factor"" Revisited"``, and pure-`"` content does not break
  the columnar shape so the wrapper is unjustified token cost.
* All-empty rows are emitted as the empty string — they aren't
  force-quoted to ``""`` to "preserve" the row across a
  ``load(dump(rows))`` round-trip. We don't parse our own output
  in production.

``None`` renders as the empty string; booleans as ``true``/
``false``; floats via ``repr`` to keep precision when displayed.

``load()`` retains the full RFC 4180 grammar (it understands
``""``-escaped quotes inside wrapped cells) so any well-formed
TOON input parses; it just won't see the unnecessary escapes
from our own dumps, and it reverses the cell escapes. Round-trip
is best-effort for cells we control. Two shapes ``load`` cannot
reverse: a cell starting with a literal ``"`` (the leading quote is
indistinguishable from a wrapper open) and a cell holding a literal
backslash escape such as ``\\n`` (indistinguishable from an escaped
line break). Both trades are intentional — see ``b10-toon-output``
(git-only) and gr740128.

The draft-table grid (:mod:`precis.utils.table_toon`) is the one
caller that opts out (``_encode_cell(..., escape=False)``): its TOON
is also the write channel, and reading a typed ``\\nu`` back as a
line break would corrupt LaTeX cells. It keeps the quoted raw form
until that grammar is ruled.

The implementation is pure Python with no external dependency.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

# Cells containing any of these characters need wrapping; without
# the wrapper a bare line break or tab would split the row mid-
# cell and an LLM would mis-count columns. The separator itself is
# added to the trigger set at runtime via the ``sep`` argument.
# Note: ``"`` is *not* a trigger — see the module docstring for
# the LLM-audience reasoning. Only the ``escape=False`` path can
# still reach these: the escape step removes them first.
_QUOTE_TRIGGERS_FIXED = ("\n", "\r")

#: Tab plus every line break ``str.splitlines`` honours → the visible
#: escape a cell carries instead (gr740128).
_CELL_ESCAPES = {
    "\t": "\\t",
    "\n": "\\n",
    "\r": "\\r",
    "\v": "\\v",
    "\f": "\\f",
    "\x1c": "\\u001c",
    "\x1d": "\\u001d",
    "\x1e": "\\u001e",
    "\x85": "\\u0085",
    "\u2028": "\\u2028",
    "\u2029": "\\u2029",
}
_CELL_ESCAPE_TABLE = str.maketrans(_CELL_ESCAPES)
_CELL_UNESCAPES = {v: k for k, v in _CELL_ESCAPES.items()}
_CELL_UNESCAPE_RE = re.compile("|".join(re.escape(e) for e in _CELL_UNESCAPES))


def escape_cell(text: str) -> str:
    """Replace every row- or column-breaking character in *text* with
    its visible escape. The one escape step for every table renderer."""
    return text.translate(_CELL_ESCAPE_TABLE)


def unescape_cell(text: str) -> str:
    """Reverse :func:`escape_cell`. A stored literal backslash escape
    comes back as the control character (module docstring)."""
    return _CELL_UNESCAPE_RE.sub(lambda m: _CELL_UNESCAPES[m.group()], text)


def dump(
    data: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    sep: str = "\t",
    schema: list[str] | None = None,
) -> str:
    """Serialise *data* as a TOON document.

    Parameters
    ----------
    data
        Either a list of row mappings or a single mapping (treated
        as a 1-row table). Each value must be one of the supported
        scalar types (``None``, ``bool``, ``int``, ``float``,
        ``str``) or convertible via ``str()``.
    sep
        Column delimiter. Defaults to ``"\\t"``.
    schema
        Optional explicit column order. When supplied:

        * Columns are emitted in this order.
        * Keys present in rows but absent from *schema* are dropped.
        * Columns listed in *schema* but missing from a row render
          as empty cells.

    Returns
    -------
    str
        The serialised document. No trailing newline.

    Notes
    -----
    Heterogeneous keys across rows union in first-seen order when
    no *schema* is given; that keeps the column ordering stable
    across reruns even if individual rows omit some columns.
    """
    # Normalise to a list of mappings up front. The bare-dict case
    # is a convenience so callers don't have to wrap single records
    # in `[...]`.
    if isinstance(data, Mapping):
        rows: list[Mapping[str, Any]] = [data]
    elif isinstance(data, list):
        for i, row in enumerate(data):
            if not isinstance(row, Mapping):
                raise TypeError(
                    f"toon.dump: rows must be mappings; "
                    f"got {type(row).__name__} at index {i}"
                )
        rows = data
    else:
        raise TypeError(
            f"toon.dump: expected list of mappings or a single mapping; "
            f"got {type(data).__name__}"
        )

    columns = _resolve_columns(rows, schema)

    # Special case: empty list with a pinned schema still emits a
    # header so downstream callers see the column shape.
    if not rows:
        if columns:
            return _braced_header(columns, sep)
        return ""

    header_line = _braced_header(columns, sep)
    body_lines = [
        sep.join(_encode_cell(row.get(c), sep) for c in columns) for row in rows
    ]
    # All-empty rows render as the empty string; we deliberately do
    # not force-quote them to ``""`` to preserve a load round-trip.
    # The LLM consumer doesn't care, and ``""`` would just spend
    # tokens on shape the wire format does not need to carry.
    return "\n".join([header_line, *body_lines])


# Header form: the line is wrapped in ``{...}`` so an agent (or a
# diff) can find the header without context. Per spec — round-2 picky
# 2026-05-30 — the braces are *visible markers*, not delimiters; the
# tokeniser strips them on load.
_HEADER_OPEN = "{"
_HEADER_CLOSE = "}"


def _braced_header(columns: list[str], sep: str) -> str:
    return (
        _HEADER_OPEN + sep.join(_encode_cell(c, sep) for c in columns) + _HEADER_CLOSE
    )


def load(text: str, *, sep: str = "\t") -> list[dict[str, str]]:
    """Parse a TOON document back to a list of dicts.

    Cells always come back as ``str`` — TOON is a transport, not
    a schema language. ``None``-typed empties round-trip as the
    empty string.

    Tolerates ``\\r\\n`` line endings and trailing blank lines (the
    common shape when piping output through `cat` or similar).
    Returns ``[]`` for empty/whitespace-only input. A header-only
    document also returns ``[]`` (no concrete rows to surface).
    """
    if not text or not text.strip():
        return []

    # Token-by-token scan over the raw string. We can't use `str.split`
    # because quoted fields may contain embedded newlines. The parser
    # walks character-by-character, tracking whether we're inside a
    # `"..."` quoted field and whether the current quote is being
    # escaped by a following `"`.
    records = [[unescape_cell(c) for c in rec] for rec in _tokenise(text, sep=sep)]
    if not records:
        return []

    header = list(records[0])
    # Strip the brace markers if present — they're visible header
    # indicators, not part of the column names. Tolerate the bare form
    # too so older snapshots / hand-typed docs keep loading.
    if header:
        if header[0].startswith(_HEADER_OPEN):
            header[0] = header[0][len(_HEADER_OPEN) :]
        if header[-1].endswith(_HEADER_CLOSE):
            header[-1] = header[-1][: -len(_HEADER_CLOSE)]
    rows = records[1:]

    # Header-only docs are valid but produce no data rows.
    if not rows:
        return []

    return [
        {header[i]: row[i] if i < len(row) else "" for i in range(len(header))}
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _resolve_columns(
    rows: list[Mapping[str, Any]],
    schema: list[str] | None,
) -> list[str]:
    """Resolve the column order for serialisation.

    Pinned ``schema`` wins; otherwise we union the keys across all
    rows in first-seen order (Python's dict preserves insertion
    order since 3.7, so the union is deterministic).
    """
    if schema is not None:
        return list(schema)
    seen: dict[str, None] = {}
    for row in rows:
        for k in row:
            if k not in seen:
                seen[k] = None
    return list(seen)


def _encode_cell(value: Any, sep: str, *, escape: bool = True) -> str:
    """Render a single cell value to its serialised string form.

    ``escape=False`` keeps the pre-gr740128 quoted raw form; only the
    draft-table grid uses it (module docstring).
    """
    if value is None:
        return ""
    if type(value).__module__ == "numpy" and hasattr(value, "item"):
        # A numpy scalar (np.float64 subclasses float, so its numpy-2 repr
        # ``np.float64(0.2)`` would reach the cell; gr491375).
        value = value.item()
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float):
        text = repr(value)
    elif isinstance(value, str):
        text = value
    else:
        text = str(value)

    if escape:
        text = escape_cell(text)
    if any(t in text for t in _QUOTE_TRIGGERS_FIXED) or sep in text:
        escaped = text.replace('"', '""')
        return f'"{escaped}"'
    return text


def _tokenise(text: str, *, sep: str) -> list[list[str]]:
    """Scan *text* into a list of records, each a list of cell strings.

    A record is a top-level (i.e. not inside a quoted field) line.
    Quoted fields may contain the separator, newlines, and `""`-
    escaped double quotes.

    Two rules govern record termination:

    * **Trailing newline tolerance** — a document ending in `\\n`
      does not gain a phantom empty row. Internally tracked via
      ``cell_started``: only flush a record when the current cell
      has been touched (any character, separator, or opening
      quote).
    * **Blank line tolerance** — a literal `\\n\\n` mid-document is
      treated as a single record break, not "row + empty row".
      ``dump`` never emits truly-blank rows (an all-empty row in a
      single-column table is force-quoted to ``""``), so this rule
      is purely defensive against handwritten input.
    """
    records: list[list[str]] = []
    fields: list[str] = []
    cell: list[str] = []
    in_quotes = False
    # ``cell_started`` flips to True the moment we touch the
    # current cell — a non-special character, an opening quote, or
    # the end of the previous cell (which begins the next one).
    # We use it to distinguish "just hit a sep then EOF" (legit
    # trailing empty cell) from "blank trailing line" (skip).
    cell_started = False
    i = 0
    n = len(text)
    sep_len = len(sep)

    def _commit_cell() -> None:
        nonlocal cell_started
        fields.append("".join(cell))
        cell.clear()
        cell_started = False

    def _commit_record() -> None:
        records.append(list(fields))
        fields.clear()

    while i < n:
        ch = text[i]
        if in_quotes:
            if ch == '"':
                # Doubled-quote inside a quoted field is an escape;
                # otherwise the quote closes the field.
                if i + 1 < n and text[i + 1] == '"':
                    cell.append('"')
                    i += 2
                    continue
                in_quotes = False
                i += 1
                continue
            cell.append(ch)
            i += 1
            continue

        # Not in quotes — normal mode.
        if ch == '"' and not cell:
            # A quote at the very start of a cell opens a quoted
            # field. Quotes mid-cell are treated as literals (no
            # standard says otherwise; our `dump` never emits one).
            in_quotes = True
            cell_started = True
            i += 1
            continue
        if text.startswith(sep, i):
            _commit_cell()
            # The next cell is now in progress (even if it ends up
            # empty), so a subsequent newline must still flush it.
            cell_started = True
            i += sep_len
            continue
        if ch == "\r":
            # `\r\n` collapses to a record break; lone `\r` does too.
            if cell_started or fields:
                _commit_cell()
                _commit_record()
            i += 1
            if i < n and text[i] == "\n":
                i += 1
            continue
        if ch == "\n":
            if cell_started or fields:
                _commit_cell()
                _commit_record()
            i += 1
            continue
        cell.append(ch)
        cell_started = True
        i += 1

    # Flush any trailing cell / record. The ``cell_started`` guard
    # keeps us from emitting a phantom row when the document ends
    # with a newline.
    if cell_started or fields:
        _commit_cell()
        _commit_record()

    return records


try:
    from importlib import import_module as _import_module

    _upstream = _import_module("mcp_dispatch.toon")
except ModuleNotFoundError:
    pass
else:
    # Delegate to the canonical stdlib implementation in mcp-dispatch once a
    # release carrying ``mcp_dispatch.toon`` is installed.
    _CELL_ESCAPES = _upstream._CELL_ESCAPES
    _QUOTE_TRIGGERS_FIXED = _upstream._QUOTE_TRIGGERS_FIXED
    _braced_header = _upstream._braced_header
    _encode_cell = _upstream._encode_cell
    _tokenise = _upstream._tokenise
    dump = _upstream.dump
    escape_cell = _upstream.escape_cell
    load = _upstream.load
    unescape_cell = _upstream.unescape_cell


__all__ = ["dump", "escape_cell", "load", "unescape_cell"]
