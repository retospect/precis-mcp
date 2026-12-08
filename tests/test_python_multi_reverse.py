"""Enabled repositories resolve dotted imports and reverse edges together."""

from __future__ import annotations

from pathlib import Path

import pytest

from precis.handlers import _python_reverse as reverse
from precis.python_index import RepoIndex, index_repo


def _write(root: Path, file: str, source: str) -> None:
    path = root / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


@pytest.fixture
def repos(tmp_path: Path) -> dict[str, RepoIndex]:
    client = tmp_path / "client"
    service = tmp_path / "service"
    _write(client, "client/__init__.py", "")
    _write(
        client,
        "client/app.py",
        "from service.api import ping\n\ndef run():\n    return ping()\n",
    )
    _write(
        client,
        "client/local.py",
        "def run():\n    from service.api import ping\n    return ping()\n",
    )
    _write(service, "service/__init__.py", "")
    _write(service, "service/api.py", "def ping():\n    return 42\n")
    return {"client": index_repo(client), "service": index_repo(service)}


def test_callers_follow_cross_repo_imports(repos: dict[str, RepoIndex]) -> None:
    idx = repos["service"]
    sym = idx.symbol("service.api.ping")
    assert sym is not None
    body = reverse.render_callers("service", sym, idx, others=repos)
    assert "2 resolved" in body
    assert "client/client/app.py/run" in body
    assert "client/client/local.py/run" in body
    assert "# callers of service/service/api.py/ping" in body
    assert "reference: service/service/api.py/ping@" in body
    assert "client/client/app.py/run@" in body
    assert "def run():" in body
    assert "::" not in body


def test_importers_include_cross_repo_local_imports(
    repos: dict[str, RepoIndex],
) -> None:
    body = reverse.render_importers(
        "service", "service.api", repos["service"], others=repos
    )
    assert "2 modules" in body
    assert "client/client/app.py" in body
    assert "client/client/local.py" in body
    assert "ping (in run)" in body
    assert "client/client/local.py@" in body
    assert "::" not in body


def test_imports_link_enabled_package_repo(repos: dict[str, RepoIndex]) -> None:
    idx = repos["client"]
    mod = idx.module("client.app")
    assert mod is not None
    body = reverse.render_imports("client", mod, idx, others=repos)
    assert "service/service/api.py\tping" in body
    assert "1 in-repo modules, 0 external names" in body
    assert "service/service/api.py@" in body
    assert "::" not in body


def test_imports_prefer_origin_repo_for_duplicate_modules(
    tmp_path: Path, repos: dict[str, RepoIndex]
) -> None:
    client = tmp_path / "client"
    _write(client, "service/__init__.py", "")
    _write(client, "service/api.py", "def ping():\n    return -1\n")
    repos["client"] = index_repo(client)
    idx = repos["service"]
    sym = idx.symbol("service.api.ping")
    assert sym is not None
    callers = reverse.render_callers("service", sym, idx, others=repos)
    assert "0 resolved" in callers
    importers = reverse.render_importers("service", "service.api", idx, others=repos)
    assert "0 modules" in importers
    client_idx = repos["client"]
    mod = client_idx.module("client.app")
    assert mod is not None
    imports = reverse.render_imports("client", mod, client_idx, others=repos)
    assert "client/service/api.py\tping" in imports
    assert "service/service/api.py\tping" not in imports
