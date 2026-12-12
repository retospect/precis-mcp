"""What a lane adapter module declares: the spec and the shapes its functions return.

Standard library only, by contract: every vendor module imports this and
nothing else first-party at module level, and ``plans/`` reads the specs.

:class:`LaneAdapterSpec` is the data half of an adapter. It refuses itself
when a field is missing or holds a value outside its vocabulary (an unknown
``mcp`` capability, a ``budget`` mode, a ``model_check`` rule, a
``headless`` term), so a spec that constructs is a valid one, whether the
registry built it from source text or the module built it on import.

:data:`FUNCTIONS` names the function half: :data:`REQUIRED_FUNCTIONS` every
adapter defines, the rest only when the program has the behaviour. The
shapes they return (:class:`SessionResult`, :class:`Failure`) are here so a
vendor module needs no worker import to build them.

The rules outside-vendor builders run under today (a scrubbed environment,
a sandbox, the network off, no private data) are fleet-tool rules; the
factory must obey the same ones from each adapter's own ``confinement``
and ``private_data`` declarations.
"""

from __future__ import annotations

import re
import string
from dataclasses import dataclass

#: The precis MCP an adapter's session can reach: none at all, a per-session
#: scoped grant (reads plus the triage write set), or the write-capable MCP.
MCP_LEVELS = ("none", "read_scoped", "write")
#: Who bounds a capped launch's spend: the vendor itself (claude's
#: ``--max-budget-usd``), run_slice's own watch over the usage channel, or
#: nobody (a capped launch is refused).
BUDGETS = ("vendor", "watch", "none")
#: ``headless`` terms without a reference; ``ruled:<ref>`` is the third form.
HEADLESS = ("allowed", "forbidden")
#: ``model_check`` rules without an argument; ``prefix:<p>`` is the third form.
MODEL_CHECKS = ("allowlist", "free")
#: The one placeholder a pool template may carry.
POOL_PLACEHOLDER = "account"
#: The vendor class of the factory's own vendor; every other class names an
#: outside vendor, whose spec is refused without ``env_scrubbed`` or with
#: private data.
FIRST_PARTY_CLASS = "claude"
#: How a session on an adapter is confined: the environment holds only
#: ``env_allow`` and ``env_secrets``, the files outside the tree are
#: sandboxed off, the network is off. Declared here; step 2 enforces it.
CONFINEMENT = ("env_scrubbed", "fs_sandbox", "network_off")

#: Functions every adapter module defines.
REQUIRED_FUNCTIONS = ("argv", "result", "failure", "login_present", "health")
#: Every function an adapter module may define, required ones first.
FUNCTIONS = (
    *REQUIRED_FUNCTIONS,
    "stdin",
    "prepare",
    "preflight",
    "brief_rules",
    "session_id",
    "usage",
    "default_model",
    "quota",
)
#: What ``health()`` may answer, as the first element of its pair: the
#: vocabulary of ``workers/job_types/lane_health.py``, which parks a lane on
#: anything but ``ok`` and ``unprobed``. A probe that could not run (binary
#: missing, hung) is ``unprobed`` with a key saying why (``cli-missing``,
#: ``timeout``), never a park.
HEALTH_OUTCOMES = ("ok", "auth", "outage", "unprobed")
#: What ``failure()`` may name as its class: run_slice's lane-outage
#: classes (``auth``, ``rate``, ``quota``, ``vendor``, ``outage``) plus a
#: wall-clock ``timeout`` and a ``host`` error that burns no attempt.
FAILURE_CLASSES = ("auth", "rate", "quota", "vendor", "outage", "timeout", "host")

_IDENT = re.compile(r"[a-z][a-z0-9_]*\Z")
_ENV = re.compile(r"[A-Z_][A-Z0-9_]*\Z")
_PROGRAM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\Z")


class SpecError(ValueError):
    """A lane adapter declaration that is not valid, with the field it fails on."""


def _strings(
    owner: str, value: object, *, pattern: re.Pattern[str] | None = None
) -> None:
    """Refuse anything but a tuple of non-empty strings (matching ``pattern``)."""
    if not isinstance(value, tuple):
        raise SpecError(f"{owner} must be a tuple, not {type(value).__name__}")
    for item in value:
        if not isinstance(item, str) or not item:
            raise SpecError(f"{owner} holds {item!r}, not a non-empty string")
        if pattern is not None and not pattern.match(item):
            raise SpecError(f"{owner} holds {item!r}, which is not well formed")


def _text(owner: str, value: object, *, pattern: re.Pattern[str] | None = None) -> None:
    """Refuse anything but a non-empty string (matching ``pattern``)."""
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{owner} must be a non-empty string, not {value!r}")
    if pattern is not None and not pattern.match(value):
        raise SpecError(f"{owner} {value!r} is not well formed")


def _flag(owner: str, value: object) -> None:
    """Refuse anything but a bool (``1`` and ``"yes"`` are not booleans)."""
    if not isinstance(value, bool):
        raise SpecError(f"{owner} must be True or False, not {value!r}")


def pool_fields(template: str) -> tuple[str, ...]:
    """The placeholder names a pool template uses, in order; raises on bad syntax."""
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as error:
        raise SpecError(f"pool template {template!r}: {error}") from error
    for _, name, spec, conversion in parsed:
        if name is not None and (spec or conversion):
            raise SpecError(
                f"pool template {template!r}: a placeholder takes no format spec "
                "or conversion"
            )
    return tuple(name for _, name, _, _ in parsed if name is not None)


def _suffixed(value: object, prefix: str) -> bool:
    """Whether ``value`` is ``<prefix><something not blank>``."""
    return (
        isinstance(value, str)
        and value.startswith(prefix)
        and bool(value[len(prefix) :].strip())
    )


@dataclass(frozen=True)
class Terms:
    """The vendor's terms for driving its program unattended.

    ``headless`` is ``allowed``, ``forbidden``, or ``ruled:<ref>`` when a
    person ruled it for the factory (kimi's ``-p``, td573681). ``forbid_flags``
    are flags no argv may carry; ``note`` is what an operator must know;
    ``source`` is where the terms were read (a URL, a ruling, a doc).
    """

    headless: str
    forbid_flags: tuple[str, ...] = ()
    note: str = ""
    source: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.headless, str) or not (
            self.headless in HEADLESS or _suffixed(self.headless, "ruled:")
        ):
            raise SpecError(
                f"terms.headless {self.headless!r} is not one of "
                f"{', '.join(HEADLESS)} or ruled:<ref>"
            )
        _strings("terms.forbid_flags", self.forbid_flags)
        for flag in self.forbid_flags:
            if not flag.startswith("-"):
                raise SpecError(f"terms.forbid_flags holds {flag!r}, not a flag")
        if not isinstance(self.note, str) or not isinstance(self.source, str):
            raise SpecError("terms.note and terms.source must be strings")


@dataclass(frozen=True)
class LaneAdapterSpec:
    """The data half of one lane adapter, readable without importing its module.

    ``name`` is the adapter id and equals its module's name. ``program`` is
    the binary on PATH and ``label`` how messages name it.
    ``placement_token`` is the ``resource_slots`` token a host advertises
    when the binary and its login probe pass; no two adapters share one.
    ``vendor_class`` maps a model-id prefix to the class the other-vendor
    review rule compares, as ``(prefix, class)`` pairs tried in order, the
    last one ``("*", default)``. ``model_check`` is ``allowlist`` (only the
    account row's ``models``), ``prefix:<p>`` or ``free``.
    ``default_model_off_host`` says another host can learn the account's
    default model; ``model_pin_env`` says ``PRECIS_RUN_SLICE_MODEL`` and the
    router's frontier tier apply. ``mcp`` is one of :data:`MCP_LEVELS`,
    ``budget`` one of :data:`BUDGETS`; ``pushes`` says the session itself
    publishes its commit. ``worker_verifies`` says the worker reruns the
    acceptance tests and distrusts a bare ``moot:``. ``instructions_file``
    is the file the program reads in a tree. ``pools`` are the pools it
    reports, as templates on ``{account}``. ``env_secrets`` are env names
    carrying a credential (scrubbed from logs and the handoff);
    ``env_allow`` are extra env names the session may see.
    ``confinement`` is how a session is confined, terms from
    :data:`CONFINEMENT`; ``private_data`` says a session may be handed
    private kinds (gtd, conv, mail, learning). A spec whose ``vendor_class``
    names any class but :data:`FIRST_PARTY_CLASS` is refused unless it
    declares ``env_scrubbed`` and no private data.
    """

    name: str
    program: str
    label: str
    placement_token: str
    vendor_class: tuple[tuple[str, str], ...]
    model_check: str
    mcp: str
    budget: str
    instructions_file: str
    terms: Terms
    default_model_off_host: bool = False
    model_pin_env: bool = False
    pushes: bool = True
    worker_verifies: bool = False
    pools: tuple[str, ...] = ()
    env_secrets: tuple[str, ...] = ()
    env_allow: tuple[str, ...] = ()
    confinement: tuple[str, ...] = ()
    private_data: bool = False

    def __post_init__(self) -> None:
        _text("name", self.name, pattern=_IDENT)
        _text("program", self.program, pattern=_PROGRAM)
        _text("label", self.label)
        _text("placement_token", self.placement_token, pattern=_IDENT)
        self._check_vendor_class()
        self._check_model_check()
        if self.mcp not in MCP_LEVELS:
            raise SpecError(
                f"mcp {self.mcp!r} is not a known capability "
                f"(one of {', '.join(MCP_LEVELS)})"
            )
        if self.budget not in BUDGETS:
            raise SpecError(
                f"budget {self.budget!r} is not one of {', '.join(BUDGETS)}"
            )
        _text("instructions_file", self.instructions_file)
        if self.instructions_file.startswith("/") or ".." in self.instructions_file:
            raise SpecError(
                f"instructions_file {self.instructions_file!r} must be a path "
                "inside the tree"
            )
        if not isinstance(self.terms, Terms):
            raise SpecError(f"terms must be a Terms(...), not {self.terms!r}")
        for owner in (
            "default_model_off_host",
            "model_pin_env",
            "pushes",
            "worker_verifies",
            "private_data",
        ):
            _flag(owner, getattr(self, owner))
        _strings("confinement", self.confinement)
        for term in self.confinement:
            if term not in CONFINEMENT:
                raise SpecError(
                    f"confinement {term!r} is not one of {', '.join(CONFINEMENT)}"
                )
        if len(set(self.confinement)) != len(self.confinement):
            raise SpecError(f"confinement {self.confinement!r} repeats a term")
        _strings("pools", self.pools)
        for template in self.pools:
            if pool_fields(template) != (POOL_PLACEHOLDER,):
                raise SpecError(
                    f"pool template {template!r} must name {{{POOL_PLACEHOLDER}}} "
                    "exactly once and nothing else"
                )
        if len(set(self.pools)) != len(self.pools):
            raise SpecError(f"pools {self.pools!r} repeat a template")
        _strings("env_secrets", self.env_secrets, pattern=_ENV)
        _strings("env_allow", self.env_allow, pattern=_ENV)
        # Last: every field is well formed before the rule that reads two of them.
        self._check_outside_vendor()

    def _check_outside_vendor(self) -> None:
        """An adapter naming any class but the first party's is an outside
        vendor: it runs in a scrubbed environment and never sees private data."""
        outside = sorted(
            {vendor for _, vendor in self.vendor_class} - {FIRST_PARTY_CLASS}
        )
        if not outside:
            return
        if "env_scrubbed" not in self.confinement:
            raise SpecError(
                f"confinement {self.confinement!r} lacks env_scrubbed, which an "
                f"outside vendor ({', '.join(outside)}) must declare"
            )
        if self.private_data:
            raise SpecError(
                f"private_data is True for an outside vendor ({', '.join(outside)}); "
                "it must be False"
            )

    def _check_vendor_class(self) -> None:
        pairs = self.vendor_class
        if not isinstance(pairs, tuple) or not pairs:
            raise SpecError("vendor_class must be a non-empty tuple of pairs")
        for index, pair in enumerate(pairs):
            if (
                not isinstance(pair, tuple)
                or len(pair) != 2
                or not all(isinstance(part, str) and part for part in pair)
            ):
                raise SpecError(
                    f"vendor_class holds {pair!r}, not a (prefix, class) pair"
                )
            last = index == len(pairs) - 1
            if (pair[0] == "*") != last:
                raise SpecError(
                    "vendor_class ends with exactly one ('*', <default class>) pair"
                )

    def _check_model_check(self) -> None:
        rule = self.model_check
        if isinstance(rule, str) and (
            rule in MODEL_CHECKS or _suffixed(rule, "prefix:")
        ):
            return
        raise SpecError(
            f"model_check {rule!r} is not one of "
            f"{', '.join(MODEL_CHECKS)} or prefix:<p>"
        )

    def class_of(self, model: str | None) -> str:
        """The vendor class of ``model`` on this adapter; the default when unknown."""
        for prefix, vendor in self.vendor_class:
            if prefix == "*" or (model is not None and model.startswith(prefix)):
                return vendor
        raise AssertionError("vendor_class always ends with a '*' pair")

    def pool_names(self, account: str) -> tuple[str, ...]:
        """The concrete pool names this adapter reports for ``account``."""
        return tuple(template.format(account=account) for template in self.pools)


@dataclass(frozen=True)
class SessionResult:
    """A finished session's final text as its adapter read it.

    ``ok`` is the adapter's verdict on the session (never the exit code
    alone: a program can exit 0 after it was denied and stopped).
    ``is_error`` is the vendor's own error bit. ``authored`` says ``text``
    is the session's own final message, not vendor or process error text:
    only authored text may carry a declaration, and an outage wording
    check must not read it (gr8888086).
    """

    ok: bool
    text: str | None
    is_error: bool
    authored: bool


@dataclass(frozen=True)
class Failure:
    """Why a session failed, as its log shows: ``cls`` is one of :data:`FAILURE_CLASSES`."""

    cls: str
    key: str
    note: str = ""

    def __post_init__(self) -> None:
        if self.cls not in FAILURE_CLASSES:
            raise SpecError(
                f"failure class {self.cls!r} is not one of {', '.join(FAILURE_CLASSES)}"
            )
