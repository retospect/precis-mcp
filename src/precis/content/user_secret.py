"""Interim: no new-layout kind takes a ``user_secret:<handle>`` tag (gr8888969).

On the legacy store a ``user_secret:<handle>`` tag hides its record from
everyone but that handle (store/_secret_scope.py). The new layout has no such
fence yet: core keeps the tag as a plain name, no door reads it, and the gate
(precis.content.gate) never hides a record for it. A record tagged there would
look private and be readable by every caller.

Until the fence lands (lane core-user-secret-fence), every kind stored through
Content refuses to ADD the tag. It is refused in these places:

- :func:`refuse_tags`, the first line of ``gate.check_write``: every door's
  tag additions pass there (``tag``, a record or comment ``put``, a document
  body, the job door's judge), and it runs before the system writer's early
  return, so a system principal is refused like any caller.
- :func:`refuse_user_secret`, a tag rule: the base declaration of
  :attr:`ContentHandler.tag_rules` (a kind that declares its own rules lists
  it first; the job door declares it too). It states the interim refusal on
  each kind; the guard test checks it is there.
- :func:`refuse_tags` again at the top of ``ContentHandler.put``: a kind that
  logs its puts logs the payload before the gate, so a refused put is
  refused before that and logs nothing of the caller's prose.

A name is a secret tag in any spelling a reader could take for one: the
namespace is compared with case folded, outer whitespace stripped and runs of
whitespace, ``-`` and ``_`` read as one ``_``; a leading ``OPEN:`` segment (the
legacy store's open namespace) is looked through. Removing a tag stays
allowed; production held none when this went in, and existing data is not
touched. tests/test_content_user_secret.py fails for a registered kind that
does not carry the rule. The fence lane removes this module and that guard.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING

from precis.errors import BadInput

if TYPE_CHECKING:
    from mcp_dispatch_pg import Content

    from precis.content.gate import Door, Principal, Write

#: The namespace the legacy fence reads (``_secret_scope.SECRET_PREFIX``).
NAMESPACE = "user_secret"
#: The legacy store's open namespace, looked through when it leads a name.
_OPEN = "open"
_SEPARATORS = re.compile(r"[\s_-]+")


def _segment(text: str) -> str:
    return _SEPARATORS.sub("_", text.strip().casefold())


def is_user_secret(name: object) -> bool:
    """Whether a tag name is a ``user_secret:<handle>`` tag in any spelling."""
    if not isinstance(name, str):
        return False
    rest = name
    while True:
        prefix, colon, rest = rest.partition(":")
        if not colon:
            return False
        namespace = _segment(prefix)
        if namespace == NAMESPACE:
            return True
        if namespace != _OPEN:
            return False


def secret_tags(names: object) -> list[str]:
    """The ``user_secret`` tags among ``names``, in order; none for a non-list."""
    if not isinstance(names, Sequence) or isinstance(names, str):
        return []
    return [name for name in names if isinstance(name, str) and is_user_secret(name)]


def refuse_tags(names: object, *, kind: str) -> None:
    """Refuse a write that would add a ``user_secret`` tag to a ``kind`` record."""
    found = secret_tags(names)
    if found:
        raise BadInput(
            f"{', '.join(map(repr, found))}: the user_secret tag is not enforced "
            f"on the new layout yet; a {kind} record tagged so would be readable "
            "by every caller, so it is refused",
            next=(
                "leave the user_secret tag off; keep a private record out of "
                "this kind until the user_secret fence is deployed (gr8888969)"
            ),
        )


def refuse_user_secret(
    who: Principal, content: Content, write: Write, door: Door
) -> None:
    """A tag rule (``gate.TagRule``): refuse adding a ``user_secret`` tag."""
    refuse_tags(write.add, kind=door.type)


__all__ = [
    "NAMESPACE",
    "is_user_secret",
    "refuse_tags",
    "refuse_user_secret",
    "secret_tags",
]
