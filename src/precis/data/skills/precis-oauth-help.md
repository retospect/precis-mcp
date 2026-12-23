---
id: precis-oauth-help
family: core
title: precis — OAuth app connections
summary: connect Claude or another registered MCP app to a user, inspect permissions and revoke one connection
answers:
  - how do I connect Claude with OAuth?
  - can one user connect multiple MCP apps?
  - how do I revoke one OAuth connection?
applies-to: get/search/put/edit/delete/tag/link (authenticated OAuth MCP)
status: active
tags: [workflow]
---

# OAuth app connections

Each browser authorization belongs to one web account and one registered
client. One user can authorize several apps or authorize the same app more
than once. Each connection can be revoked independently at
**Account → Connected apps** (`/account/connections`).

Claude web: add the public MCP URL under **Customize → Connectors**, choose
OAuth **Sign in now → Use your own OAuth client**, enter `precis-claude`
with no client secret, then sign in to Precis and approve the requested
permissions. The older UI places client fields under Advanced settings.
Team/Enterprise administrators must first add the connector.

For supported tool names see [[precis-overview]].

## Permissions

`mcp:full` permits all seven MCP tools, including writes/deletions and shared
data/configured services, subject to the existing runtime restrictions. This
is the default requested capability when OAuth is enabled. It does not limit
access to the user's own documents. Owner-aware personal features still read
the authenticated account. Writes record the OAuth connection and live user
actor; an OAuth credential never becomes the install principal.

Each private kind carries a narrower same-named capability: `learning` for
private learning calls and `gtd` for private GTD calls. One may be offered
instead of full access.

This guide, `get {"path": "skill/get", "id": "precis-learning-help"}` with a learning
grant, and `get {"path": "profile/get", "id": "me"}` — the session's own user, key-memory
handle, connection label and permission scope — are available to OAuth callers
without extra view/args fields. So is one read of your own key memory,
`get {"path": "memory/get", "id": "me<N>"}`: the startup text (and the first tool
response on stateless HTTP) names the handle, and the call takes only `kind`
and `id`. A scoped token cannot elevate itself
by asking for another kind or supplying an owner. Scope refusals mean
reconnect with an available permission; do not retry with the infrastructure
token.

Connections expire after thirty days. Access tokens renew via refresh until
then; revoking a connection or disabling the account prevents further use.
Start a fresh MCP session for another app, connection or account. Legacy SSE
does not accept OAuth credentials. Existing personal API tokens remain
scoped to the private kinds and keep their separate revoke controls.

User guide: `/manual/mcp-connections`. Claude's supported flow:
https://claude.com/docs/connectors/building/authentication (2026-11-10 UTC).
