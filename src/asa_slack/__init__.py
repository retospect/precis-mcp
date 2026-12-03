"""asa-slack — Slack bridge to Asa, routed through the LLM router.

Socket Mode daemon. A workspace and sender ID map to an enabled precis
account before the turn's MCP server can start. The bridge pins Claude
Agent to read-only stdio with no built-in tools and a research kind
allowlist. It writes the policy into the child config because Claude's
MCP launcher passes the configured env block to the server. Transcript
capture uses the bridge's separate connection.
Replies are thread-only (never a channel root) and addressed-only by
default (``slack.respond_only_when_addressed``): a real ``<@asa>`` hail
or a DM — everything else is listened to, not answered, including the
bare name and follow-ups in a thread asa replied in. Every message asa
sees is captured as a ``conv`` turn either way, not just the ones that
trigger a reply.
Per-person memory rides ``asa_bot.preamble.build()``'s ``user:<handle>``
memory notes, keyed on the resolved sender identity.
"""

__version__ = "0.1.0"
