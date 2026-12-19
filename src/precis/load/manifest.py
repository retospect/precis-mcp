"""Host requirements of the per-host quota probe, as an mcp-dispatch-jobs manifest.

me8892397 layer 2. Imports only the standard library and
``mcp_dispatch_jobs.declare`` so ``mcp_dispatch_jobs.testing.check_manifest``
accepts it; it is a declaration for dispatch tooling, not imported by the
worker (``mcp-dispatch-jobs`` is not a runtime dependency yet). One capability
per vendor, so a host with only one CLI installed qualifies for that one.
``PARAMS`` mirrors ``precis.workers.job_types.quota_probe.PARAMS_SCHEMA``
(a test holds them equal).
"""

from mcp_dispatch_jobs.declare import Capability, Tool

_HANDLER = "precis.workers.job_types.quota_probe:SPEC"
_ACCOUNT = {"type": "string", "pattern": "^[a-z0-9-]+$", "maxLength": 64}

PARAMS = {
    "type": "object",
    "properties": {
        "vendors": {
            "type": "array",
            "items": {"enum": ["agy", "codex", "kimi"]},
            "minItems": 1,
            "uniqueItems": True,
        },
        "account_map": {
            "type": "object",
            "properties": {"agy": _ACCOUNT, "codex": _ACCOUNT, "kimi": _ACCOUNT},
            "additionalProperties": False,
        },
        "expected_host": {"type": "string", "minLength": 1, "maxLength": 253},
        "grant_principal": {"type": "string", "minLength": 1, "maxLength": 200},
    },
    "required": ["vendors", "account_map", "expected_host", "grant_principal"],
    "additionalProperties": False,
}

CAPABILITIES = (
    Capability(
        name="quota_probe_agy",
        summary="Read this host's agy usage windows into the pool ledger.",
        handler=_HANDLER,
        params=PARAMS,
        needs=(Tool("agy"),),
    ),
    Capability(
        name="quota_probe_codex",
        summary="Read this host's newest Codex rollout windows into the pool ledger.",
        handler=_HANDLER,
        params=PARAMS,
        needs=(Tool("codex"),),
    ),
    Capability(
        name="quota_probe_kimi",
        summary="Read this host's Kimi Code quota windows into the pool ledger.",
        handler=_HANDLER,
        params=PARAMS,
        needs=(Tool("kimi"),),
    ),
)
