"""``precis.testing`` — pytest plugin with precis's database fixtures.

Use it from the top ``conftest.py`` of a test tree (a plugin package's
repository, or precis-mcp's own ``tests/``)::

    pytest_plugins = ["precis.testing"]

The implementation is :mod:`precis.testing.db`; read its docstring for what
the plugin provides (``store``, ``hub``, ``hub_no_embedder``,
``runtime_with_store``, ``fresh_db``, ``drop_public_objects``, the session
clone of the ``precis_test`` template database, and the environment pins) and
which environment variables it reads (``PRECIS_TEST_PG_URL``,
``PRECIS_TEST_ROOT``, ``PRECIS_TEST_LEAKCHECK``).

``document_store`` yields ``(make, api)`` for memory, directory and, when
a test server is reachable, core record documents. ``docstore_connection``
creates an independent scratch core database; it never migrates today's
store. Core design tests construct DesignDocuments with RecordThings on
the same connection as their RecordStore.
``check_store(make, api)`` from ``mcp_dispatch_store.testing`` runs the shared
document contract; the fixture's ``api`` is ``mcp_dispatch_store``.

``content_db`` opts into core beside the legacy schema in the existing clone;
``content`` adds a deterministic eight-dimensional embedder. These fixtures
are imported only when requested, so ordinary tests need no Content facade.

Every name of :mod:`precis.testing.db` is mirrored into this module's
namespace, private ones included, because pytest registers fixtures and hooks
by scanning the namespace of the module named in ``pytest_plugins`` and the
session fixtures (``_initialise_test_db``) are underscore-named: a plain
``import *`` would leave them out. Functions keep ``precis.testing.db`` as
their globals, so module state (the active clone's DSN) is single-sourced
there: read and patch it on ``precis.testing.db``.

Importing this package needs a database driver and the precis runtime, but
opens no connection; a test tree without a reachable Postgres still runs its
no-DB tests (the ``db`` marker gates the clone).
"""

from __future__ import annotations

from mcp_dispatch_store.testing import check_store as check_store

from precis.testing import db as _db
from precis.testing.docstore import (
    docstore_connection as docstore_connection,
)
from precis.testing.docstore import (
    document_store as document_store,
)

globals().update({k: v for k, v in vars(_db).items() if not k.startswith("__")})
