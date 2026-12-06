# Document stores

`mcp_dispatch_store.DocumentStore` keeps named JSON values and byte documents.
The contract, memory/directory stores and `copy_documents` come from
`mcp-dispatch-store`; `precis.docstore` owns core record stores and design descriptions.
Names are relative lower-case paths; `.json` selects JSON. A revision is
the SHA-256 of canonical JSON bytes or of the byte document. Every write,
delete and restore supplies `expect=None` (absent), a revision, or `ANY`.
`apply` validates a group before changing it; `copy_documents` copies a
prefix in one destination apply without removing other destination names.

| Store | Storage | History | Atomic across process death |
|---|---|---|---|
| `MemoryStore` | Process memory | Yes | Yes, for the process lifetime |
| `DirectoryStore` | Readable JSON and ordinary files | Current state | No |
| `RecordStore` | Named `core` file records and immutable blobs | Yes | Yes |

A host constructs a store and gives it to a kind through dependency
injection. For records, it supplies the caller's connection, an exclusive
prefix and a registered actor. The `file` type must have history enabled.
Record writes open savepoints and leave the outer transaction to the caller,
including when the connection was initially idle. The caller must commit or
roll back that transaction. Existing handlers do not use this package yet.
A record writer waits for a writer of the same name and of any path above or
below it, so the name-versus-directory rule is checked under the lock; writers
of other names do not wait. `DesignDocuments` makes two writers of one design
wait for each other.

A kind supplies a `Namespace`: `design_of(name)` identifies the design,
and `describe(slug, read)` describes the completed unit or returns None to
retire it. `DesignDocuments(documents, namespace, things)` maintains these
descriptions for `RecordStore` with `RecordThings` on the same connection.
Design numbers live only in the database. A placeholder
exists before files are written; description fills it afterward. A different
identity gets a new number, the alias moves, and all current file rows
(including deleted names) move before the old thing retires. Historical
versions retain their original placement. None matches only None.

`RecordThings` reserves the data key `_docstore` for identity metadata;
plugins put their facts beside it. Retirement retains the slug alias; an
old number stops resolving to the slug when that alias moves. Documents
outside a design have no root.

Description and keeper failures roll back the documents and descriptions
together in one database savepoint.

For plugin tests, load `pytest_plugins = ["precis.testing"]` and request
`document_store`, which supplies `(make, api)` for all three backends.
`api` is `mcp_dispatch_store`; `precis.testing.check_store(make, api)` runs
that package's shared contract against the selected backend.
The record case creates a disposable database using `Runner().migrate`
and skips when the test server is unreachable. Set `MCP_DISPATCH_PG_TEST_URL`
or `PRECIS_TEST_PG_URL`; the role needs database and extension creation
privileges. For design tests, construct `DesignDocuments`
with `RecordThings` on the fixture connection.

Code: `src/precis/docstore/__init__.py`, `RecordStore.apply`,
`DesignDocuments.apply`, `RecordThings.keep`.
