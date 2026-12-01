"""Opaque chunk handles for drafts — legacy, read-only (gr693825).

ADR 0033 minted a random 6-character base-58 string (Bitcoin alphabet,
dropping the ambiguous ``0 O l I``) into ``chunks.handle`` as a draft
chunk's opaque anchor; the bare-inline prose sigil was ``¶`` (e.g.
``[¶5BL5xQ]``). Reto's 2026-11-17 ruling withdrew the encoding from the
manuscript path: the universal ``dc<chunk_id>`` handle is the only
address *written* now and nothing mints here anymore — but the column
stays, and the stored ``¶<base58>`` / bare-base58 references it backs
keep resolving through it until ``precis migrate-refs`` converts them
(part one of the retirement; the column drop is a later change).

``is_handle`` is the shape check the read fallbacks use to recognise a
legacy anchor (``/c/<handle>``, ``/preview/chunk/<handle>``, the
``chunks.handle`` lookup in ``get_draft_chunk``); ``new_handle`` remains
for any row that must still mint (none in the write path today).

One collision the UNIQUE index cannot see is with the decimal-handle
grammar (``handle_registry``): a mint like ``Dc1647`` matches
``<code><digits>`` (``parse`` is case-insensitive on the code), so every
decimal-handle resolution path — ``get_draft_chunk`` and the ``at=``
anchor resolver behind it — would look up ``chunk_id`` 1647 instead of
this row's ``handle`` column: ``NotFound`` on a miss, the wrong chunk on
a hit (gr582947). ``new_handle`` therefore re-mints any candidate
:func:`handle_registry.parse` accepts, and the read fallbacks keep
decimal-first precedence.
"""

from __future__ import annotations

import secrets

from precis.utils import handle_registry

# base-58 (Bitcoin): no 0 O l I, so a hand-typed / read-aloud handle is
# not misread. Order is irrelevant (handles are opaque, not compared).
ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
HANDLE_LEN = 6


def new_handle() -> str:
    """A fresh random 6-char base-58 handle (unguessable). Callers insert
    under the global ``UNIQUE(handle)`` index and retry on violation.

    Rejects (and re-mints) any candidate that
    :func:`precis.utils.handle_registry.parse` decodes as a decimal
    handle — a ``<code><digits>`` mint is ambiguous between the
    ``chunks.handle`` column and a universal ``<code><pk>`` address
    (module docstring, gr582947).
    """
    while True:
        h = "".join(secrets.choice(ALPHABET) for _ in range(HANDLE_LEN))
        if handle_registry.parse(h) is None:
            return h


def is_handle(s: str) -> bool:
    """True if ``s`` is shaped like a minted handle (len + alphabet)."""
    return isinstance(s, str) and len(s) == HANDLE_LEN and all(c in ALPHABET for c in s)


def is_ambiguous_record_handle(token: str) -> bool:
    """Whether a token could name either a universal record or an opaque chunk."""
    if not is_handle(token):
        return False
    parsed = handle_registry.parse(token)
    return parsed is not None and not parsed[1]
