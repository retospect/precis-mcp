"""The value types and exceptions of core storage, without the storage.

Everything a caller needs to name in an annotation, an ``isinstance`` or an
``except`` clause, re-exported from ``mcp_dispatch_pg`` unchanged (the same
objects, so identity and ``except`` behave as before). A later
import-linter ``protected`` contract lets only the storage owners import
``mcp_dispatch_pg`` itself (gate-grant design §4, gr8888533); every other
module takes its types from here, so no ``TYPE_CHECKING`` import of the raw
package has to stay behind.

Deliberately absent, because each one reaches the database: ``Content`` (raw
storage; callers will hold a gated view of it), ``Pool`` (the live connection
pool), ``Call`` (one live connection) and ``Runner`` (the migration machinery).
The storage owners import those from ``mcp_dispatch_pg`` directly. Nothing
here reads or writes a row; importing this module changes no behaviour.
"""

from __future__ import annotations

from mcp_dispatch_pg import (
    KEEP,
    Change,
    Conflict,
    Embed,
    EmbedFailed,
    Holder,
    Link,
    LinkType,
    MigrationError,
    Module,
    Record,
    Tagging,
    TreeHop,
    Vector,
)
from mcp_dispatch_pg.attention import Attention
from mcp_dispatch_pg.content._types import Cursor
from mcp_dispatch_pg.record import JSON, Data
from mcp_dispatch_pg.work import Work

__all__ = [
    "JSON",
    "KEEP",
    "Attention",
    "Change",
    "Conflict",
    "Cursor",
    "Data",
    "Embed",
    "EmbedFailed",
    "Holder",
    "Link",
    "LinkType",
    "MigrationError",
    "Module",
    "Record",
    "Tagging",
    "TreeHop",
    "Vector",
    "Work",
]
