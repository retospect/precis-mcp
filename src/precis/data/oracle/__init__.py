"""Original Oracle YAML, one file per tradition.

Only `traditions/` is public. Package code and import caches stay outside
the directory exposed by the Oracle plugin. The host reads each source
verbatim. Ingestion owns entry parsing, handles and search, so each
tradition is embedded once. Edit the source and rerun
``precis jobs ingest-oracles --overwrite`` to update a checkout.
"""

from pathlib import Path

import mcp_dispatch

TRADITIONS = Path(__file__).with_name("traditions")


class OracleFiles(mcp_dispatch.Plugin):
    """Share the declaration with the importer without loading the MCP host."""

    if hasattr(mcp_dispatch, "PackageFiles"):
        package_files = mcp_dispatch.PackageFiles(root=TRADITIONS)
