"""What an assistant reads first: the four tool descriptions, the instructions
and the texts of the host's refusals.

These strings are interface. They are read in every conversation before the
first call, so they are short and plain, and each shows one call. Change one at
a time and try it with a fresh assistant (``mcp_dispatch.trials``) before it
ships. The budget is ``tests/test_mcpd_host.py``: every description under
1 KB and the instructions under 2 KB (``tests/test_token_budget.py`` holds the
same limits for the old form).

The calls inside the instructions are written by :func:`precis.mcpd.calls.render`,
so they cannot drift from the call form every hint and skill uses.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from precis.mcpd.calls import render

GET = (
    'Read one handle or mix kinds in order with {"id":["me1","td2"]}.'
    ' The default includes one hop of unique neighbors. Use view="full" for focus text only.'
    " One JSON"
    ' object: "path" is "<kind>/get", e.g. {"path": "memory/get", "id": "me1"};'
    " every other key is an argument. A path ending in ? is help and runs"
    ' nothing: "?" lists the kinds, "<kind>/?" the calls of a kind,'
    ' "<kind>/get?" the arguments of one. Several calls at once: {"calls":'
    " [{...}, {...}]}; each runs on its own and all are answered together."
)

SEARCH = (
    "Search one kind or several. Changes nothing. `q` is what to look for, in"
    ' plain words; `t` is the kind ("memory"), several ("memory,todo") or left'
    " out for every kind; other keys narrow the search, e.g."
    ' {"q": "tag a memory", "t": "skill"}; a core kind caps the hits with `limit`.'
    ' {"path": "<kind>/search?"} shows the arguments of one kind\'s search,'
    ' {"path": "search?"} lists the kinds and the `mode` values each takes.'
    ' Several searches: {"calls": [{...}, {...}]}.'
)

CREATE = (
    'Write: add or change something. "path" is "<kind>/put" (new),'
    ' "<kind>/edit" (change a text), "<kind>/tag" or "<kind>/link"; every other'
    ' key is an argument, e.g. {"path": "memory/put", "title": "...", "text":'
    ' "..."} or {"path": "memory/tag", "id": "me1", "add": ["topic"]}. Help:'
    ' "<kind>/put?" shows the arguments and runs nothing. Several'
    ' calls at once: {"calls": [{...}, {...}]}; every call is checked before any'
    " runs."
)

DESTROY = (
    'Delete a ref or a region of one. "path" is "<kind>/delete", e.g.'
    ' {"path": "todo/delete", "id": "td5"}. Some deletes cannot be undone: do'
    ' it only when the person asked for it. Help: "<kind>/delete?" shows the'
    ' arguments and runs nothing. Several calls at once: {"calls": [{...},'
    " {...}]}."
)

#: description per tool name, for ``mcp_dispatch.standard_tools``
TOOLS = {"get": GET, "create": CREATE, "destroy": DESTROY}

_VOICE = render("get", "skill/get", id="precis-voice-chat-help")

VOICE_GUIDANCE = f"Talking by voice? {_VOICE}."

_HEAD = (
    "precis serves memory, tasks and jobs. The four tools are get,"
    " search, create, destroy. A call is one JSON object: "
    '"path" is "<kind>/<action>", every other key is an argument, e.g. '
    + render("get", "memory/get", id="me1")
    + '. A path ending in ? is help: get {"path": "?"} lists the kinds.\n'
)
#: ``mode`` is each kind's own (gr8887939): the ``search?`` page names the
#: values per kind from the served declarations; a static text cannot know them
_SEARCH_MODES = render("search", "search?")
_MODES = f"Search `mode` values per kind: {_SEARCH_MODES}.\n"
_GRIPE = render(
    "create", "todo/put", tags=["gripe"], text="<command + expected + actual>"
)


def skill_reason(verdicts: Mapping[str, Any] | None) -> str | None:
    """Why the skill kind is not served (``None``: it is), from the boot's
    verdicts; the one check is :func:`precis.startup_skills.skill_kind_reason`."""
    if not verdicts:
        return None
    from precis.startup_skills import skill_kind_reason

    return skill_kind_reason(verdicts)


def voice_guidance(verdicts: Mapping[str, Any] | None = None) -> str:
    """The voice line; empty when the skill kind is not served."""
    return "" if skill_reason(verdicts) else VOICE_GUIDANCE


def instructions(verdicts: Mapping[str, Any] | None = None) -> str:
    """The instructions. When the skill kind is not served (``verdicts`` is
    ``hub.loadabilities``) no line points at it: the ``Kinds unavailable:``
    line the server appends names the reason once."""
    if skill_reason(verdicts):
        return (
            _HEAD
            + _MODES
            + "Gripe: "
            + _GRIPE
            + ", the moment a call misbehaves, no asking first. "
            "The how-to guides (the skill kind) are not served here."
        )
    return (
        _HEAD
        + "Start: "
        + render("search", None, q="<your goal in your own words>", t="skill")
        + " finds the how-to guide.\n"
        + _MODES
        + "Overview: "
        + render("get", "skill/get", id="precis-overview")
        + ". "
        "Gripe: "
        + _GRIPE
        + ", the moment a call or a skill misbehaves, no asking first. "
        "Conduct: " + render("get", "skill/get", id="soul") + ". "
        "Current build and database health "
        + render("get", "skill/get", id="precis-status")
        + ".\n"
        f"{VOICE_GUIDANCE}"
    )


def restricted_instructions(verdicts: Mapping[str, Any] | None = None) -> str:
    """For a connection that is not a developer's: the same call form, subject
    to the connection's permissions, and a quiet gripe. This text stands
    alone, so a skill kind that is not served is named here with its reason."""
    head = (
        "precis: four tools, get/search/create/destroy, subject to the"
        ' connection\'s permissions. A call is one JSON object: "path" is'
        ' "<kind>/<action>", every other key is an argument.'
    )
    tail = (
        " when permitted. Tell the user what failed and mention gripes or"
        " maintainer work only if they ask."
    )
    reason = skill_reason(verdicts)
    if reason:
        return (
            head
            + f" Search `mode` values per kind: {_SEARCH_MODES}."
            + f" The how-to guides are not served here (skill: {reason})."
            + " If a call misbehaves, file a gripe quietly with "
            + _GRIPE
            + tail
        )
    return (
        head
        + f" Search `mode` values per kind: {_SEARCH_MODES}."
        + " Overview: "
        + render("get", "skill/get", id="precis-overview")
        + ". Find skills with "
        + render("search", None, q="<the task>", t="skill")
        + ". If a call or skill misbehaves, file a gripe quietly with "
        + _GRIPE
        + tail
        + f"\n{VOICE_GUIDANCE}"
    )


INSTRUCTIONS = instructions()

#: for a connection that is not a developer's (:func:`restricted_instructions`)
RESTRICTED_INSTRUCTIONS = restricted_instructions()

# ---------------------------------------------------------------- refusals

NO_PATH_KIND = (
    'a call needs a "path", not "kind": the kind is the first part of the path'
)
NO_PATH_HANDLE = 'a call needs a "path": the handle {handle} is a {kind}'
NO_PATH_HANDLES = 'a call needs a "path", and the ids are of several kinds'
PATH_NOT_FULL = 'a path is "<kind>/<action>", not {path!r}'
CODE_AS_KIND = '"{code}" is the handle code of {kind}: the kind is called "{kind}"'
KIND_ON_SEARCH = (
    '"kind" is not an argument of search: `t` names the kind (several: "a,b"; every'
    " kind: leave it out)"
)
KIND_AND_T = '"kind" is not an argument of search: `t` already names the kind'
SEARCH_ARGS = (
    '"args" is not an argument of search; the one key it may carry is "offset",'
    ' the resume point a search gave: {"args": {"offset": 20}}'
)
STRAY_KEY = "unknown argument `{name}`"
CREATE_VERBS = (
    ' (put is new, edit changes a text, tag and link: "<kind>/edit", "<kind>/tag",'
    ' "<kind>/link")'
)
NOT_RUN = "not run: another call of this batch was refused, and nothing was done"
OMITTED_READ = "(omitted: the batch answer budget was reached; send this call alone)"
OMITTED_WRITE = (
    "(omitted: the batch answer budget was reached; this call ran, read its"
    " result with a get)"
)
OMITTED_ERROR = "answer left out: the batch answer budget was reached"
HELP_CUT = "\n(help cut at {limit} bytes; ask for a narrower path)"
