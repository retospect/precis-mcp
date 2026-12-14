"""Original Oracle YAML, one file per tradition.

Only `traditions/` is public. Package code and import caches stay outside
the directory exposed by the Oracle plugin. The host reads each source
verbatim. Ingestion owns entry parsing, handles and search, so each
tradition is embedded once. Edit the source and rerun
``precis jobs ingest-oracles --overwrite`` to update a checkout.
"""

from pathlib import Path

from mcp_dispatch import PackageFiles, Plugin

TRADITIONS = Path(__file__).with_name("traditions")


class OracleFiles(Plugin):
    """Share the declaration with the importer without loading the MCP host."""

    package_files = PackageFiles(root=TRADITIONS)
