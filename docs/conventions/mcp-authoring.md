# MCP authoring — the call contract

**A call either does exactly what its ack says or refuses with a next
step. Misuse that would succeed silently is a bug.**

Applies to every handler behind `get/search/put/edit/delete/tag/link`.
Origin: the 2026-10-17 misuse audit and gr494831 (umbrella), gr494725.

## The rules

1. **The ack is the effect.** Say what happened, including what it
   replaced or removed: `STATUS:queued -> STATUS:cancelled`, `deleted
   memory id=N 'title'`. If the effect is wider than the call looks
   (whole draft, a displaced closed-axis tag, dropped rels), the ack
   names it.
2. **A refusal names the fix.** Every `raise <PrecisError>` in a handler
   carries `next=` (one copy-pasteable call) or `options=` (the closed
   vocabulary), or its message already points at `get {"path": "skill/get"}`.
   `next=` is a call that works, not prose ("try again" is not a next).
3. **Scope by kind.** Ids share one global ref space. A verb on
   `kind=X` never touches a ref of another kind: resolve it through the
   kind-scoped lookup first, so a foreign id is `NotFound`/`Gone` with
   options, not a success message about the wrong object.
4. **Wider blast radius, explicit door.** Anything that retires a whole
   document or ends a lifecycle needs its own confirm (`"confirm": "<confirm>"`) or lifecycle door, not a default path.
5. **Validate before writing.** Parse tags/args and check preconditions
   before the first write; a call that raises changed nothing.
6. **No silent drops.** An accepted kwarg is read; an unread one is
   refused (dispatcher gate), not ignored.
7. **Unsupported is typed.** An unsupported (verb, kind) pair is
   `Unsupported` with `options=` (the supported verbs) and a `next=`.
8. **Library faults are `Upstream` with a retry hint; library text never
   reaches the agent.** The dispatcher maps them (below); handlers do not
   interpolate `{exc}` of a driver or HTTP exception into a message. A
   `VendorError` (`utils/http.py`) is not library text: its service,
   status, reason, vendor code and trace id reach the agent, secret-masked;
   never the response body or the url.
9. **One reading: do it and say so. Two readings: refuse.** An alias, a
   near-miss enum value or an obvious wrong key runs as the canonical
   call, and the reply's first line names the reading
   (`handlers/_interpret.py`: `interpreted: view='full' read as
   view='comments'`). The write is exactly the announced call, nothing
   wider. Any input with a second plausible reading (`PRIO:3`,
   `STATUS:closed`) still refuses with `options=`. A call that can spend
   (a paid API, a rate-limited fetch) is never run on the caller's
   behalf: the refusal names the exact call and the cost.

## Errors are results, never protocol errors

A handler fault reaches the wire as a `CallToolResult(isError=True)` whose
text is the refusal (rule 2), never as a JSON-RPC error: the agent keeps the
turn and the `next=` (`tools/core.py`, the `_ToolReturn` note). Verb
functions stay annotated `-> str`; the dual shape is a runtime contract.

## Bounded replies, no cursors

A read that would overflow returns a fitted head, an outline of what was
cut and a footer naming the narrowing call (`narrow q or lower page_size`),
never a cursor to page through (`src/precis/_result_budget.py`,
`tests/test_result_budget.py`). Byte caps: `PRECIS_MAX_BODY_BYTES`,
`PRECIS_TOOL_RESULT_CONTEXT_BYTES`. A handler that wants paging exposes
`page_size=`/`offset=` and says `N of M` in its header.

A `get` with an ID list is an explicit read and bypasses the context cap.
Batch block readers page at `PRECIS_MAX_BODY_BYTES` by default. Dispatch
checks the allowlist for `"max_bytes": "<N>"` before routing. Batch
handlers pass their validated cap through `Response.stated_max_bytes`.

Every row requires an explicit `kind`. Batch rows require a nonempty ID
list and omit `q`, `reason`, `extent` and deprecated `full=True`.
Memory, gripe and job batches take whole-reference IDs. Memory also
accepts a bracketed list string.

| Kind | ID shape | View |
|---|---|---|
| `memory` | Batch | `body`, `smells`, `links`, `index` |
| `gripe` | Batch | `body`, `full` |
| `job` | Batch | `full`, `result`, `transcript`, `run-files`, `geometry` |
| `md` | Batch | omitted, `outline`, `source` |
| `part` | Batch | omitted, `brief`, `categories`, `facts`, `footprint`, `pinmap` |
| `skill` | Batch | omitted, `full`, `toc`, `rulings` |
| `websearch`, `perplexity-reasoning`, `perplexity-research` | One whole answer by query or cached ID | omitted, `body` for a cached answer |

For the three answer kinds, pass the query as `id` or use `q` alone with
the view omitted. Their own whole-answer budget applies. The 1 MiB
ceiling applies to batch pages. Batch `next:` calls carry the same bound.

## Tool annotations

MCP publishes `ToolAnnotations` once per tool, before the caller chooses
a kind or mode. Clients use the hints in their permission UI; the
dispatcher enforces principals, slice scope and confirmations.

On the default surface (`dispatch`) the four tools take their annotations
from mcp-dispatch (`src/precis/mcpd/tools.py`, `mcp_tools.tool_annotations`):
`get` and `search` read only, `create` writes and is not destructive,
`destroy` is destructive. The rest of this section is the `typed` surface,
whose seven verbs are set in `server.py::_VERB_ANNOTATIONS`; the reasoning
per verb holds for the tool that now carries it (`put`, `edit`, `tag` and
`link` are `create`; `delete` is `destroy`).

`get` and `search` advertise `readOnlyHint=true`. The server already
serves exactly these two verbs and no others on a `--read-only` serve
(`server.py::READ_ONLY_VERBS`), which is the strongest evidence the
hint is real. The writes behind a lookup are incidental: identifier
lookups fetch and refresh an expired cached result, and `get` can incur
a paid Perplexity charge or meter spend — caching and metering do not
change the read-only classification. The one heavier effect, minting a
`paper_ingest` job on a DOI miss, fires on a viewless paper `get` and
itself refuses under a read-only scope
(`src/precis/handlers/paper.py::_queue_doi_ingest`).

`put`, `edit`, `tag` and `link` advertise `readOnlyHint=false` and
`destructiveHint=false`. Their supported updates are additive — mint
refs, append body chunks, add tags, add edges. Targeted replacements
exist (`untags`/`unlink` on a ref, a file-content rewrite), but they
replace one field of an existing ref and leave the ref itself intact.

`delete` advertises `readOnlyHint=false` and `destructiveHint=true`.
Numeric-ref retirement is a recoverable soft delete, but the same tool
removes a stored file in its file-removal mode, so the verb keeps the
destructive hint.

## Declaring `args=` keys: `ARGS` → `ARGS_KEYS`

A handler whose verb takes `args: dict` declares `ARGS` (`verb ->
ArgsSpec`, `src/precis/protocol.py`); `__init_subclass__` derives
`ARGS_KEYS` (`verb -> frozenset` of key names) from it — the two names
are one declaration, so they cannot drift. Dispatch gates the caller's
dict on `ARGS_KEYS` (rule 6) and error messages list it; tests read
`Handler.ARGS_KEYS[verb]` (e.g. `tests/test_pcb_handler.py`). Declare
`ARGS`, never write `ARGS_KEYS` directly — a class without `ARGS`
inherits its parent's.

## Enforced by

| rule | gate |
|---|---|
| 2 | `tests/test_mcp_raise_next_ratchet.py`: one-way floor of hint-less raises, keyed `file::function::Class` in `tests/data/mcp_raise_next_baseline.json`. New raise without `next=`/`options=` fails; a fix that lowers the count fails until the baseline is lowered (`--write`, which refuses to raise). |
| 7 | `tests/test_unsupported_verb_matrix.py`: enumerates every unsupported (verb, kind) over the live hub. |
| 8 | `runtime/dispatch.py::_boundary_rows` (psycopg lock/pool/timeout/operational, httpx timeout/status/transport, `TimeoutError`, `ConnectionError`) and `scrub_upstream`; `tests/test_dispatch_boundary_map.py` has a case per row. A new row needs a case or `test_every_row_has_a_case` fails. |
| 1, 3–6 | per-handler tests; reviewers check the ack against the effect. |
| 9 | per-pattern tests, each with an ambiguous input that still refuses (`tests/test_forgiving_inputs.py`). |
| annotations | `tests/test_tool_annotations.py`: the typed tool hints serialized for `tools/list`. |

Whether an agent *plans* the right calls from a skill is a separate,
advisory check: `skill-evals.md` (`scripts/skill-eval`).

## Adding a hint to a pinned raise

Add `next=`/`options=` at the raise, run the ratchet, then
`uv run python tests/test_mcp_raise_next_ratchet.py --write` and commit the
lowered baseline in the same commit. A raise that is truly
self-describing (`chunk not found` with the id in the message) still
takes a `next=`: the cheapest honest one is the listing call.

### `# no-next:` pragma (approved exemption)

Only a raise with no useful hint may skip `next=`: put `# no-next:
<category> — <reason>` on its first line or the line directly above.
`terminal` = no caller action changes the outcome (clock read, a hard
invariant the caller cannot influence); `internal` = server bug or broken
invariant, already reads as Internal. Reason >= 4 words; other categories
fail. Exempt counts are a ceiling in `tests/data/mcp_raise_next_exempt.json`:
adding a pragma fails until that file is bumped in the same diff, removing one
until it is lowered. Burn-down builders add pragmas only for genuine terminal
or internal cases and list each one in the commit body.

## Write principals and the slice scope (td575705 G1)

Every write records its **principal** — a server-set string naming whose
call it was, bound in `tools.core._dispatch_as_user` from the ASGI scope's
trusted stamps, never caller input (`precis.principal`). The values:
`slice:<td..grant>:<role>` (a validated slice grant), `install` (the
install bearer), `user:<abbrev>` (a browser write under
`human_write_context`), `personal:<token id>` (a personal MCP token), and
`worker:<PRECIS_SOURCE>` for an in-process write with no bound request
(`cli` when no source is set). Worker-written comments stamp
`worker:<source>` explicitly via `worker_comment_meta()` — a bound slice
or install principal must not leak onto a record the workers sign.

Where the principal lands:

| write | column |
|---|---|
| comment chunk | `chunks.meta.principal` |
| create | `meta.filed_by.principal` + `revisions.writer.principal` |
| covered edit / link update | `revisions.writer.principal` |
| tag set | `ref_tags.principal` (migration 0287 — `set_by` is an FK to the closed `actors` table and cannot hold these strings) |

Tag removal and deletes leave no row: nothing is recorded there.

A slice principal's writes are also **scope-gated** in dispatch
(`principal.check`, before the verb table so an unknown verb is judged
too). Reads (`get`/`search`) always pass. The gate is armed by
`mcp.slice_scope` — DB-only, default `observe`, unknown values observe
with a warn-once: a security control never silently opens on a typo and
is never settable by the sessions it gates. A failed `app_settings`
read keeps the last good mode (an armed `enforce` cannot decay to
`observe` mid-outage); nothing good read yet fails closed on `enforce`.
A `slice:`-shaped principal that fails the grammar is refused
(`rule=principal-shape`), never allowed.

- `off` — the check is skipped.
- `observe` — the write runs; the call's `tool_calls` row is marked
  `error_type='SliceScopeWouldRefuse'` carrying the verdict's k=v line
  (`role= rule= verb= kind= target=`) in `error_head`, plus a
  `precis.slice_scope` log line. Same `Denied`-row shape under enforce,
  so `get {"path": "agentlog/get", "id": "/scope?…"}` reads both identically.
- `enforce` — the write refuses with `Denied` whose first line is the
  same k=v line; `next=` tells the slice to put it in its final message
  (the worker records it) and `options=` lists what the role may write
  (`role_write_options`).

The role→write table lives in the `precis.principal` docstring; the
observe→enforce arming ladder is `docs/runbooks/dark-factory-arming.md`.

## Boot path

Nothing before `mcp.run()` (`server.main()` → `_init_runtime`, instructions
preamble) may scale with a mounted tree. The dev-stdio launcher mounts all of
`~/work` as `PRECIS_ROOT`; an unbounded `os.walk` there pushed the <!-- home-path: allow — the launcher mount at incident time -->
`initialize` reply past Claude Code's 30 s CONNECT_TIMEOUT. Background-thread
it or budget it (`server.py::_FILE_COUNT_BUDGET_S`, 1 s, preamble shows `≥N`).
Diagnose by timing the handshake: pipe one `initialize` JSON-RPC line into
the launcher and timestamp the reply against the container's stderr.

## Observability

`workers/call_errors.py` clusters BadInput, Unsupported, NotFound, Gone
and Internal from the tool-call ledger (`tool_calls.error_head`) into
gripes; an Internal cluster is classed `bug` (a server fault or an unmapped
boundary). Upstream stays out: it is another system's outage.

`scripts/hint-followthrough [--days N]` reports, per (verb, kind, error
family), how often the same session's next call to that kind within 2 calls
succeeded (SQL and grouping: `workers/call_errors.py::hint_followthrough`).
Low ok% means the `next=` did not land.

## Transient retry

`dispatch` retries lock-not-available, pool-timeout, serialization and
deadlock faults up to 3 tries with jittered backoff, only for calls that
are safe to replay: `get`/`search` on local-database kinds (not kinds that
call a paid or outside service), and `create {"path": "job/put", "idem_key": "<idem_key>"}` (job
puts dedupe on an active key). `edit`/`delete`/`tag`/`link` and any other
`put` never replay, since a handler may have committed one step before the
fault.
A fault that persists surfaces as `Upstream` saying it was retried N times.
Handlers do not retry on their own for these faults.

Calls a handler makes to an outside HTTP service go through
`utils/http.py::with_backoff` / `call_with_backoff` (limiter, jitter,
`Retry-After`, breaker); a 429 is `RateLimited`, never "not found". See
[Outbound calls are polite](invariants.md#outbound-calls-are-polite).
