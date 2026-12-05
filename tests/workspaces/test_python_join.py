"""Structure-workspaces slice 2p acceptance — the python-kind join
(docs/backlog/structure-workspaces.md §Join with the python kind):

- ``get(kind='python', id='ws-hcol::main.bundle', view='placed')``
  lists the design, 3 occurrences and counts;
- ``frame:qual=main.bundle`` resolves to the union of the three
  ``main.bundle`` frames' atoms;
- an unrun workspace has no root;
- ``extent='fisheye+1hop'`` on that id shows ``Placed:`` with the same
  numbers and the selector, and on ``main::…`` shows none;
- the block eye's ``made-by:`` id resolves with ``get(kind='python')``;
- user-frame trace lines carry the ``ws-<slug>::`` python id.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from precis.dispatch import Hub
from precis.errors import NotFound
from precis.handlers._python_ws import WorkspaceRoots
from precis.handlers.python import PythonHandler
from precis.store import Store
from precis.store.types import ChunkInsert

MAIN_PY = (
    "def build(n):\n"
    "    for i in range(n):\n"
    "        bundle(i)\n"
    "\n"
    "\n"
    "def bundle(i):\n"
    "    cell(i)\n"
    "    out.block('p')\n"
    "\n"
    "\n"
    "def cell(i):\n"
    "    return i\n"
)


def _folder(store: Store, slug: str = "hcol", design: str = "hcol-array-1") -> None:
    """The workspace's code folder as slice 1 will mint it: a ``folder``
    ref (numeric) with ``meta.workspace``, ``plaintext`` children
    carrying ``harvest_orig_path`` + chunk bodies."""
    folder = store.insert_ref(
        kind="folder",
        slug=None,
        title=f"workspace {slug}",
        meta={
            "workspace": {
                "slug": slug,
                "design": design,
                "created_by": "test",
            }
        },
    )
    child = store.insert_ref(
        kind="plaintext",
        slug=f"ws-{slug}--main-py",
        title="main.py",
        parent_id=int(folder.id),
        meta={"harvest_orig_path": "main.py"},
    )
    store.chunks.insert_chunks(int(child.id), [ChunkInsert(ord=0, text=MAIN_PY)])


def _py(store: Store, tmp_path: Path, roots: dict | None = None) -> PythonHandler:
    return PythonHandler(
        hub=Hub(store=store),
        roots=roots or {},
        workspaces=WorkspaceRoots(store, stage_dir=tmp_path / "wsroots"),
    )


def test_unrun_workspace_has_no_root(store: Store, tmp_path: Path) -> None:
    _folder(store)  # folder exists, but no import ever ran
    py = _py(store, tmp_path)
    with pytest.raises(NotFound, match="no run"):
        py.get(id="ws-hcol::main.bundle")


def test_unknown_workspace_alias(store: Store, tmp_path: Path) -> None:
    py = _py(store, tmp_path)
    with pytest.raises(NotFound, match="unknown workspace root"):
        py.get(id="ws-nope::main.bundle")
