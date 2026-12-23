"""Memory and Factory host, MCP transport and worker command line.

The configured Content kinds share the same record, revision and event
store. Job execution uses the copied queue and installed providers. Factory
is a separate package. Each worker reads the service names assigned to its
machine and starts only the corresponding passes and local services.

Use `precis status` for offline configuration, `precis doctor` for live
checks and `precis worker --show-services` to validate an explicit plan.
The installed distribution supplies the version reported by this package.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version

try:
    __version__ = _dist_version("precis-mcp")
except PackageNotFoundError:  # pragma: no cover — uninstalled source tree
    __version__ = "10.5.3"
