"""The registry of private kinds — the one owner of "which kinds are private".

Private kinds authenticate an owner and bypass the shared audit sample, the
result/continuation machinery and the search-feedback fold; a personal MCP
token or a non-full OAuth connection may reach nothing else. Every gate —
dispatch, the audit sample, the token allowlist, the OAuth scope table,
whoami's permission line — reads this one registry, so a kind cannot be
private at dispatch yet public in the audit sample or the token allowlist.
A second private kind is one entry here plus its handler.

Stdlib-only so ``tools``, ``runtime``, ``oauth`` and ``whoami`` can all
import it without cycles; the handler class resolves lazily so importing
the registry never pulls a handler (and its store deps) into a caller that
only needs the classifier.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from precis.protocol import Handler


@dataclass(frozen=True, slots=True)
class PrivateKind:
    """One private kind's declarations, consumed by every privacy gate."""

    kind: str
    #: The public skill document a scoped credential may read verbatim.
    help_skill: str
    #: The OAuth grant scope that admits this kind's calls (and its help
    #: read) on a connection without ``mcp:full``.
    oauth_scope: str
    #: ``"module:Class"`` of the handler, resolved lazily for its KindSpec.
    handler: str
    #: The recovery hint every private refusal carries.
    next_hint: str
    #: The call the personal-scope refusal names as this kind's permitted
    #: door; ``None`` advertises ``next_hint``. Differs from the recovery
    #: hint when the door is generic but the recovery must stay bounded —
    #: learning's door is ``get(kind='learning')`` while its recovery keeps
    #: the day-bounded activity read.
    permit_hint: str | None = None
    #: The rendered-response cap this kind's private dispatch enforces;
    #: the default keeps every private reply one small tool message.
    max_body_bytes: int = 3500
    #: Whether the registered guide has shipped and can be advertised.
    help_published: bool = True

    def handler_class(self) -> type[Handler]:
        """Resolve ``module:Class`` on first need, never at import."""
        module, _, name = self.handler.partition(":")
        cls: type[Handler] = getattr(importlib.import_module(module), name)
        return cls


#: Registered private kinds by name; learning and gtd.
PRIVATE_KINDS: dict[str, PrivateKind] = {
    "learning": PrivateKind(
        kind="learning",
        help_skill="precis-learning-help",
        oauth_scope="learning",
        handler="precis.handlers.learning:LearningHandler",
        next_hint='get {"path": "learning/get", "id": "/activity", "days": 14}',
        permit_hint='get {"path": "learning/get"}',
    ),
    "gtd": PrivateKind(
        kind="gtd",
        help_skill="precis-gtd-help",
        oauth_scope="gtd",
        handler="precis.handlers.gtd:GtdHandler",
        next_hint='create {"path": "gtd/put", "text": "<the thing to capture>"}',
        # A maximal item (4000-byte text + captured + frame) reads back
        # whole under this bound.
        max_body_bytes=16000,
        help_published=False,
    ),
}


def private_kind_of(payload: Mapping[str, Any]) -> str | None:
    """The private kind a payload addresses, or ``None``.

    Classifier of record for the private route: an explicit ``kind=``, one
    entry of a comma-combined kind list, or the canonical ``<kind>:`` id
    prefix, case- and whitespace-insensitive. Deliberately broader than
    accepted syntax so malformed private calls get the same payload
    redaction as valid ones; the private dispatcher refuses the malformed
    shapes itself.
    """
    kind = payload.get("kind")
    declared = (
        {part.strip().lower() for part in kind.split(",")}
        if isinstance(kind, str)
        else set()
    )
    ident = payload.get("id")
    ids = ident if isinstance(ident, (list, tuple)) else (ident,)
    spelled = [value.strip().lower() for value in ids if isinstance(value, str)]
    for name in PRIVATE_KINDS:
        if name in declared or any(value.startswith(f"{name}:") for value in spelled):
            return name
    return None
