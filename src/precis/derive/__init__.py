"""Compute Content's derived artifacts from the durable core work queue.

Policy controls results; queue order and leases belong to the drain loop.
Vectors use Content's title-plus-text input so synchronous and deferred
embedding agree. Keywords and LLM summaries reuse the legacy computation,
including its prompt contract, without its scans or persistence machinery.
Memory and todo use a body vector and, above 2048 bytes, a short
summary and a separate vector of that summary. The worker checks the
source hash before storing each artifact.

Dispatch's read API exposes no stored vectors, named summary variants or
record aliases. The loop therefore reuses only vectors stored during the
current round and falls back to title context with no linked identifiers.
The compute adapters accept complete document context independently.
"""
