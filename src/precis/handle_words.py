"""Human-shaped word handles: a reversible number <-> spoken-words map (gr648264).

A ref id like ``648264`` is hard to say aloud. :func:`to_words` renders it as
three short common words (``colour adjective noun``, e.g. ``"amber brave
dog"``) and :func:`to_number` inverts it. The mapping is a plain base-128
positional code over three curated 128-word lists, so it is deterministic,
exactly reversible and collision-free for every id below 128**3 (2,097,152);
a larger id grows by leading words (alternating adjective / colour), so it
never collides either. Computed in code, no LLM, no store.

Word choice: common short words, no homophone pairs (no red/read, blue/blew,
sea/see), nothing offensive in any 3-word combination by construction (every
list is inoffensive on its own and the grammar is fixed). Lists are part of
the id <-> words contract. The ordered lists and encoder live in
precis-static. Précis owns the width, input grammar and collision policy.

Two-word handles (gr674040): :func:`to_words2` renders ``"<adjective> <noun>"``
— the last two words of the three-word form, i.e. ``n % 16384`` encoded on the
adjective + noun lists. Two words are easy on the ear but cover only 16384
values, so pairs are NOT unique: two live refs can share one. Collisions are
resolved at the handler layer (``precis.handlers.handle``): an ``id=`` whose
pair another live ref shares answers with the full three-word form, and a
``q=`` pair answers with a candidate list. :func:`pair_residue` inverts a pair
back to the ``n % 16384`` residue the lookup filters on.
"""

from __future__ import annotations

import re

from precis_static.words import ADJECTIVES as _ADJECTIVES
from precis_static.words import COLORS as _COLORS
from precis_static.words import NOUNS as _NOUNS
from precis_static.words import WORD_BITS
from precis_static.words import to_words as _encode

_BASE = 1 << WORD_BITS
_MIN_WORDS = 3
_LISTS = (_NOUNS, _ADJECTIVES, _COLORS)  # least-significant digit first
_WORD_RE = re.compile(r"[a-z]+")


def _list_at(pos: int) -> list[str]:
    """List for digit ``pos`` (0 = least significant); extras alternate."""
    if pos < len(_LISTS):
        return _LISTS[pos]
    return _ADJECTIVES if pos % 2 else _COLORS


def to_words(n: int) -> str:
    """Spoken form of non-negative ``n``: ``"<colour> <adjective> <noun>"``."""
    if n < 0:
        raise ValueError("id must be >= 0")
    # The static encoder keeps the requested low bits. A full reference
    # must grow past three words whenever the high bits would be lost.
    return _encode(n, max(_MIN_WORDS * WORD_BITS, n.bit_length()))


def to_number(words: str) -> int:
    """Inverse of :func:`to_words`; accepts spaces, hyphens, commas, any case.

    Raises ``ValueError`` naming the first problem (wrong word count, a word
    not on the expected list, or a non-canonical leading zero word).
    """
    toks = _WORD_RE.findall(words.lower())
    if len(toks) < _MIN_WORDS:
        raise ValueError(f"need at least {_MIN_WORDS} words, got {len(toks)}")
    n = 0
    top = len(toks) - 1
    for i, tok in enumerate(toks):
        pos = top - i
        lst = _list_at(pos)
        if tok not in lst:
            raise ValueError(f"{tok!r} is not a valid word at position {i + 1}")
        d = lst.index(tok)
        if i == 0 and d == 0 and len(toks) > _MIN_WORDS:
            raise ValueError("non-canonical handle (leading zero word)")
        n = n * _BASE + d
    return n


def to_words2(n: int) -> str:
    """Two-word spoken form of non-negative ``n``: ``"<adjective> <noun>"``.

    Encodes ``n % 16384`` — the last two words of :func:`to_words`, so
    neighbours differ (the gripe's evidence case: 674030 → ``gentle
    beacon``, 674040 → ``gentle lizard``). NOT unique across the id
    space: every 16384 ids reuse a pair.
    """
    if n < 0:
        raise ValueError("id must be >= 0")
    return _encode(n, 2 * WORD_BITS)


def pair_residue(words: str) -> int:
    """Inverse of :func:`to_words2` at residue level: returns ``n % 16384``.

    Accepts spaces, hyphens, commas and any case like :func:`to_number`.
    Raises ``ValueError`` when the input isn't exactly one adjective
    word plus one noun word — the caller then tries the full-word
    parser or reports a bad handle.
    """
    toks = _WORD_RE.findall(words.lower())
    if len(toks) != 2:
        raise ValueError(f"need exactly 2 words, got {len(toks)}")
    adj, noun = toks
    if adj not in _ADJECTIVES:
        raise ValueError(f"{adj!r} is not a valid adjective")
    if noun not in _NOUNS:
        raise ValueError(f"{noun!r} is not a valid noun")
    return _ADJECTIVES.index(adj) * _BASE + _NOUNS.index(noun)
