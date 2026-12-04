"""Old-form ``args={...}`` fragments in the text of a Python string.

A refusal message or a hint says ``pass args={'budget': N}``. Under the flat call
form there is no ``args`` dict: the same hint reads ``pass "budget": "<N>"``. The
call pass converts whole calls; this module finds the fragments that stay behind
in the decoded text of a string and gives their flat spelling, with the rules of
the text layer's inline prose (:func:`.textpass._prose_dict`): placeholders such as
``N``, ``…`` and ``<x>`` become ``"<N>"``; a nested call, a duplicate key, a
comment, a tuple or set, and a top-level key the call form renames or reserves
(``q``, ``title``, ``id``, ...) are refused.

An f-string field (a ``__FV<n>__`` sentinel of :mod:`.fstring`) in a value
position is kept bare: ``args={{'cursor': {cur!r}}}`` becomes
``"cursor": {cur!r}``. A field in a key position is refused.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from precis.mcpd.translate import Untranslatable, find_old_calls

from .textpass import _prose_dict

#: ``args={`` that opens an old-form dict (not ``kwargs={``, ``self.args={``)
ARGS = re.compile(r"(?<![\w.])args=\{")
#: the stand-ins a field takes in the codemod's template text
FIELD = re.compile(r"__FV\d+__")
#: the stand-in values the verifier evaluates a field to
PROBE = re.compile(r"__FV\d+__|v\d+|pa\d+")
_SHOWN = 160


@dataclass(frozen=True)
class Fragment:
    """``text[start:end]`` is ``args={...}``; ``new`` its flat pairs, or None with
    the ``reason`` it was refused."""

    start: int
    end: int
    new: str | None
    reason: str = ""

    def shown(self, text: str) -> str:
        return text[self.start : min(self.end, self.start + _SHOWN)]


def dict_end(text: str, start: int) -> int | None:
    """Offset just past the ``}`` that closes the ``{`` at ``start``, or None.

    Quotes are tracked so that a brace inside a string does not count.
    """
    depth = 0
    quote: str | None = None
    i = start
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _prefix(
    body: str, passthrough: re.Pattern[str], wrap: Callable[[str], str] | None
) -> str:
    """The flat spelling of an unclosed dict ``body`` such as ``{'block'`` or
    ``{'trace':``: what a test asserts of a message that holds the whole dict.

    The dict is closed with a stand-in value where it ends at a key or a colon,
    flattened, and the stand-in is cut off again. Raises ``ValueError`` (or
    ``SyntaxError``) where no such closing parses.
    """
    inner = body.rstrip()
    tail = body[len(inner) :]
    comma = inner.endswith(",")
    if comma:
        inner = inner[:-1]
    for close, cut in (("}", ""), (": 0}", ": 0"), (" 0}", " 0")):
        try:
            flat = _prose_dict(inner + close, passthrough, wrap)
        except (SyntaxError, ValueError, TypeError):
            continue
        if cut:
            if not flat.endswith(cut):
                continue
            flat = flat[: -len(cut)]
        return flat + ("," if comma else "") + tail
    raise ValueError


def find_fragments(
    text: str,
    passthrough: re.Pattern[str] = FIELD,
    wrap: Callable[[str], str] | None = None,
    *,
    partial: bool = False,
) -> list[Fragment]:
    """Every ``args={...}`` fragment of ``text`` that no old-form call owns.

    With ``partial`` a fragment that never closes (a test asserting the start of
    a message: ``"args={'block'"``) is flattened as far as it goes.
    """
    calls = [
        (s.start, s.end if s.balanced else len(text)) for s in find_old_calls(text)
    ]
    out: list[Fragment] = []
    last = 0
    for match in ARGS.finditer(text):
        start = match.start()
        if start < last or any(s <= start < e for s, e in calls):
            continue
        close = dict_end(text, match.end() - 1)
        if close is None:
            last = len(text)
            try:
                if not partial:
                    raise ValueError
                new = _prefix(text[match.end() - 1 :], passthrough, wrap)
            except (SyntaxError, ValueError, TypeError):
                out.append(Fragment(start, len(text), None, "prose-args"))
            except Untranslatable as exc:
                out.append(Fragment(start, len(text), None, exc.reason))
            else:
                out.append(Fragment(start, len(text), new))
            continue
        last = close
        body = text[match.end() - 1 : close]
        try:
            new = _prose_dict(body, passthrough, wrap)
        except (SyntaxError, ValueError, TypeError):
            out.append(Fragment(start, close, None, "prose-args"))
        except Untranslatable as exc:
            out.append(Fragment(start, close, None, exc.reason))
        else:
            out.append(Fragment(start, close, new))
    return out


def flatten_text(text: str, passthrough: re.Pattern[str] = PROBE) -> str:
    """``text`` with every flattenable fragment rewritten (the verifier's view)."""
    for frag in reversed(find_fragments(text, passthrough, partial=True)):
        if frag.new is not None:
            text = text[: frag.start] + frag.new + text[frag.end :]
    return text
