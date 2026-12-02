"""Server runtime — public surface.

``runtime.py`` used to be one 2400-line module; it's now a package split
by concern (``dispatch`` / ``search`` / ``angle`` / ``hints`` / ``error``,
plus ``core`` for the ``PrecisRuntime`` class itself and ``factory`` for
``build_runtime``). This module re-exports the same names every existing
``from precis.runtime import X`` call site (in this repo and any caller
outside it) already relies on — the split is invisible from here down.

Oversized responses refuse with targeted-read recovery rather than partial
content or continuation cursors. Exact-handle write substitution uses current
stored bytes and one-hour read receipts persisted by authenticated credential.
Without a bound principal, receipts remain session-local in process memory. The
tool ledger retains the caller's reference envelope, never expanded content.

Ref-backed puts and edits reconcile generated mention links from stored prose
after handler success. The written ref is found from the handler receipt's PK
or the caller's own id spelling — cite key, batch element or ``kind:``-prefixed
handle — so an address dispatch left unrewritten still reconciles. The
pre-edit snapshot uses the taxon handler's grammar for terms and paths.
Rewording keeps generated mention edges. The receipt gives an explicit
removal call for edges whose last mention this edit removed. A conversion
receipt points to the resulting ref even when its kind changes. Reading the
stored text keeps append and replacement edits consistent. Handlers with their
own text boundaries or edge semantics reconcile within their write transaction.
Checklist prose edits lock the definition before mutating rows, so the stored
text and generated edges reconcile in the same serialized transaction.

Writer labels go through the credential gate at payload validation because
attribution is persisted even for handlers that accept opaque text.

Link refusals suggest kinds for ``reason=`` only when their handlers can
store edge metadata for the requested operation. Forwarded signatures
alone cannot establish that capability.
Refusals for ``note=`` use the same check to suggest ``reason=``. Considered
edges require verdict, depth and reason together in ``meta=``.

A queried verbatim skill read uses find-in-ref so it searches the served
body even when the default read shows a section index. Fisheye queries
continue to select neighbor groups.

Table refusals select table help from explicit arguments or a best-effort chunk
lookup for ambiguous edits, so prose and table edits retain specific recovery.

An id-less taxon metadata get with a subtree selector goes to the taxon
handler, where the subtree selects individual rows. An unscoped get still
aliases the kind-wide metadata key inventory.

Licensed live responses opt out of pagination caching while retaining the
frame limit. The tool ledger already stores only call metadata, not content.

Sorted and dated source searches accept exact stored namespace filters for
Drive tag links. Unresolved bare-flag collisions still match legacy OPEN
and FLAG rows, while malformed filters retain their validation errors.

Paper search promotes the first usable query leg before resolving scope.
Ingest diagnostics refuse query legs before routing because their tables
cannot apply ranked retrieval or the cohort derived from a taxon scope.

Labelled memory search batches expand before shared subtree filters resolve.
Each child uses ordinary dispatch and keeps its own ranking and error envelope;
shared tags are ANDed with item tags so a batch cannot drop its SPACE scope.
The eight-item/ten-hit bounds limit context while sequential dispatch retains
normal request/user scope without sharing a connection across worker threads.
Each child gets one additional backed-off attempt for lock contention so a
short-lived lock can clear without rerunning successful sibling searches.
The aggregate JSON is indivisible: an oversized envelope refuses with a
smaller-batch recovery instead of passing through the prose truncation fitter.

Structured ``Response.budget_fit`` callbacks preserve indivisible units
such as slides: the final fitter reserves runtime hint/cost bytes before
asking the handler to fit content. The prose fitter reserves the matching
record closer after the continuation footer so a cut still has a boundary.
Runtime alone applies the optional
context cap, respecting ``fold=False`` and explicit part reads.
Dispatch checks the caller-stated byte cap against an allowlist of get
shapes before routing so an early-returning view cannot discard it.
Batch handlers pass the validated cap on the response so the pager and
final fitter share a bound.

Read-scope handle redirects recheck the resolved kind against the sandbox
allowlist before rewriting dispatch arguments: the server's earlier gate
only saw the caller's kind, which a conversion can change.
Capability kind gates also span SDK resource and prompt handlers because
these modalities call runtime dispatch without passing through the tools.
The binding resets on success and failure so it cannot leak to another call.
An unheld DOI error — the shared resolver also serves cfp/datasheet —
links to a skill only when the caller can run the actual link; the paper
miss's acquisition help also requires the ingest write it describes.
Retired memory redirects drop view, extent and q when the successor is
another kind, with a receipt: memory read options can break that reader.

Mixed-kind handle lists on get use scalar routing for each address in caller
order, checking each resolved kind before reading. Same-kind lists retain
their handler's native batch behavior; writes still require one shared kind.

Cross-kind search reserves workers for finding, memory, todo, gripe, quest
and paper so the slow cache-backed kinds cannot occupy those workers.
Both tiers share a worker admission limit per database pool. Fan-out uses
at most half the pool's configured capacity (one slot on a single-connection
pool), leaving headroom for other requests and handlers with nested checkouts.
Best-effort kinds leave one admission slot for priority kinds when possible.
File-backed skill search bypasses database admission.
Priority jobs have a five-second window. Wildcard best-effort jobs can
queue through the remaining call deadline so several waves can run with
the same bounded pool. Each best-effort attempt has a two-second execution
cap after admission. Both tiers run concurrently and report omissions in
the result header. Fusion normalizes each kind's scores and applies kind
priors on wildcard queries.
Default wildcard searches can salvage a kind after a statement cancellation,
pool checkout timeout or built-in timeout with one lexical retry. Capping
the first attempt's database budget at two seconds leaves both tiers time
for a fresh checkout and lexical query within their respective windows.
Explicit kind lists and modes preserve the selected search semantics.

Domains supply search defaults for kinds, skill families and memory spaces.
The shared HTTP server binds the authenticated bearer's configured domain
inside each SDK request, where worker threads inherit it. Spawned callers
can use the process overlay instead. Credential checks remain independent
of these defaults.

Single-kind dispatch retries an explicit semantic search once as hybrid
after a query embedding error so deduplication can still use lexical
candidates. The response reports query embedding recovery or discloses
lexical-only coverage so an empty fallback cannot establish absence.

Search traces reuse agentlog refs without tags or chunks: one best-effort
INSERT after dispatch, never an embedding/summarize/keywords work item.
Call-local stage evidence retains pre-cut candidates (50 plus the total),
so floor/fold/page misses remain attributable without extra retrieval queries.
Default agentlog listings omit traces; ``/traces`` is the explicit read door.
Followed/used feedback only consults a bounded process-local session cache:
32 searches per session, 128 sessions per store; Postgres alone checks the
30-minute window. Retrieval supplies chunk-owner aliases without extra queries.
No trace lookup is added to get; each matching row update has a 50 ms lock /
75 ms statement budget and only a confirmed committed update is cached.
Failures skip at debug level; losing feedback on process restart is intentional.
``precis traces export --jsonl`` reads a consistent read-only snapshot,
retaining unrendered candidates as unlabeled. Weak negatives exclude both
followed and used candidates; graph misses must postdate the trace.
"""

from __future__ import annotations

from precis.config import PrecisConfig
from precis.runtime.core import PrecisRuntime
from precis.runtime.factory import _connect_store_or_raise, build_runtime

__all__ = [
    "PrecisConfig",
    "PrecisRuntime",
    "_connect_store_or_raise",
    "build_runtime",
]
