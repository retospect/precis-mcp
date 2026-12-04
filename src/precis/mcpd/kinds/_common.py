"""Types and texts that more than one wrapper uses."""

from __future__ import annotations

# one id, a handle, or a list of them (the batch form of get, tag, link)
Ids = str | int | list[str | int]
