"""Generate typed mcp-dispatch wrapper skeletons from the actual precis handlers."""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import keyword
import re
import sys
import tomllib
import types
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Union, cast, get_args, get_origin

from precis.content.handler import ContentHandler
from precis.mcpd import calls
from precis.mcpd._inventory import (
    RUNTIME_EDIT_MODES,
    STATIC_BASES,
    Arg,
    KindFacts,
    argument_differences,
    argument_set,
    content_handlers,
    content_kinds,
    kind_spec_facts,
    supported_verbs,
    wrapper_handlers,
)
from precis.mcpd.renames import for_kind
from precis.protocol import Handler
from precis.utils.callform import TOOL

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "src/precis/mcpd/kinds"
DATA = ROOT / "scripts/data"
MARKER = "TODO(mcpd)"
type Glossary = dict[str, dict[str, str]]
type SkillViews = dict[str, dict[str, list[str]]]


def scan_skill_views() -> SkillViews:
    found: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for directory in ("src/precis/data/skills", "src/precis_pathway/skills"):
        for path in (ROOT / directory).rglob("*.md"):
            text = path.read_text(encoding="utf-8")
            # Skills are written in the dispatch form: the kind is the path's
            # package (``t`` on a search) and the verb its action. A call
            # still in the old form is skill_audit's finding, not read here.
            for _span, tool, action_path, params in calls.extract(text):
                if tool == "search":
                    pkg, action = params.get("t"), "search"
                elif action_path is not None and "/" in action_path:
                    pkg, action = action_path.split("/", 1)
                else:
                    continue
                named_view = params.get("view")
                if isinstance(pkg, str) and isinstance(named_view, str):
                    found[pkg][action].add(named_view)
    return {
        k: {v: sorted(names) for v, names in verbs.items()}
        for k, verbs in found.items()
    }


def load_inputs() -> tuple[Glossary, SkillViews]:
    glossary = DATA / "mcpd_glossary.toml"
    views = DATA / "mcpd_skill_views.json"
    return (
        tomllib.loads(glossary.read_text(encoding="utf-8"))
        if glossary.exists()
        else {},
        json.loads(views.read_text(encoding="utf-8"))
        if views.exists()
        else scan_skill_views(),
    )


# Class names the vocabulary lint reserves (tests/test_vocab_lint.py): the `finding`
# ref kind owns the word, so its wrapper class takes another name.
CLASS_NAMES = {"finding": "FindingKind"}


def class_name(kind: str) -> str:
    if kind in CLASS_NAMES:
        return CLASS_NAMES[kind]
    return "".join(part.capitalize() for part in kind.replace("-", "_").split("_"))


def type_text(hint: Any) -> str:
    """Spell resolved types with imports that are valid in a standalone wrapper.

    ``float`` is spelled ``int | float``: a JSON number reaches the handler as
    written, ``min=20`` stays 20, where a bare ``float`` turns it into 20.0 in
    any message that echoes it.
    """
    origin = get_origin(hint)
    args = get_args(hint)
    if origin in (types.UnionType, Union):
        # ``float`` also spells ``int``, so ``int | float`` does not repeat it
        members = [
            text
            for item in args
            for text in (("int", "float") if item is float else (type_text(item),))
        ]
        return " | ".join(dict.fromkeys(members))
    if origin is Literal:
        return "Literal[" + ", ".join(repr(item) for item in args) + "]"
    if origin in (dict, list):
        return f"{origin.__name__}[{', '.join(type_text(item) for item in args)}]"
    if hint is Any:
        return "Any"
    if hint is type(None):
        return "None"
    if hint is float:
        return "int | float"
    if hint in (str, bool, int, list, dict, datetime):
        return str(hint.__name__)
    return "str"


def parameter_type(arg: Arg, verb: str, facts: KindFacts) -> str:
    if arg.name == "id" and verb != "search":
        return "str | int | None" if verb == "delete" else "Ids | None"
    if arg.name == "view":
        return "str | None"
    if arg.name == "mode":
        modes = {
            "put": facts.modes,
            # the runtime answers mode "trust" on every kind's edit
            "edit": (*facts.edit_modes, *RUNTIME_EDIT_MODES)
            if facts.edit_modes
            else (),
            "link": ("add", "remove"),
            "search": ("hybrid", "lexical", "semantic", "verbatim"),
        }.get(verb)
        if modes:
            return f"Literal[{', '.join(json.dumps(m) for m in modes)}] | None"
    hint = type_text(arg.annotation)
    return hint if hint.endswith(" | None") else hint + " | None"


@dataclass(frozen=True)
class Parameter:
    name: str
    hint: str
    help: str
    handler_name: str

    def declaration(self) -> str:
        comment = f"  # {MARKER}: type" if "Any" in self.hint else ""
        return f"{self.name}: {self.hint} = None,{comment}"


def parameters(
    cls: type[Handler], verb: str, facts: KindFacts, glossary: Glossary
) -> list[Parameter]:
    args = argument_set(cls, verb)
    kind = cls.spec.kind
    renames = for_kind(kind).get(verb, {})
    public_names = {target: public for public, target in renames.items()}
    keys = dict.fromkeys(["id", "view", "q", "mode", *args])
    if verb == "get":
        keys.pop("extent")
        keys["extent"] = None
    result = []
    used: set[str] = set()
    for key in keys:
        if key not in args:
            continue
        name = public_names.get(key, key)
        if (
            name in {"path", "calls", "self", "call", "t", "kind"}
            or keyword.iskeyword(name)
            or not name.isidentifier()
            or name in used
        ):
            raise ValueError(
                f"{kind}/{verb}: supply a unique public name for {key!r} in RENAMES"
            )
        used.add(name)
        hint = parameter_type(args[key], verb, facts)
        entry = glossary.get(name, glossary.get(key, {}))
        help_text = entry.get("text", f"{MARKER} say what it does").rstrip(".")
        if hint != "bool | None" and not hint.startswith("Literal["):
            example = entry.get("example", '"<value>"')
            help_text += f", e.g. {example}"
        result.append(Parameter(name, hint, help_text + ".", key))
    return result


def render_method(
    kind: str,
    verb: str,
    facts: KindFacts,
    params: list[Parameter],
    skill_views: list[str],
) -> str:
    tool = TOOL[verb]
    decorator = (
        "searches(kinds=[KIND])"
        if verb == "search"
        else f"action({tool.upper()}, kinds=[KIND])"
    )
    lines = [
        f"    @{decorator}",
        f"    def {verb}(",
        "        self,",
        "        call: Any,",
    ]
    if params:
        lines.append("        *,")
    for p in params:
        if p.name == "view":
            lines.append(
                f"        # views: spec={list(facts.views)!r} accepted={list(facts.accepted_views)!r} skills={skill_views!r}"
            )
        lines.append("        " + p.declaration())
    lines.extend(
        ["    ) -> str:", f'        """{MARKER} {verb} a {facts.title.lower()}.', ""]
    )
    if params:
        lines.append("        Args:")
        lines.extend(f"            {p.name}: {p.help}" for p in params)
        lines.append("")
    example = {"t": kind} if verb == "search" else {"path": f"{kind}/{verb}"}
    lines.extend(
        [
            "        Returns:",
            f"            {MARKER} what comes back.",
            "",
            "        Example:",
            f"            {tool} {json.dumps(example)}",
            '        """',
            f'        return forward(call, "{verb}", KIND, locals(), RENAMES.get("{verb}"))',
        ]
    )
    return "\n".join(lines)


def render_module(
    kind: str, cls: type[Handler], glossary: Glossary, views: SkillViews
) -> str:
    facts = kind_spec_facts(cls)
    verbs = supported_verbs(cls)
    methods: list[str] = []
    hints: list[str] = []
    for verb in verbs:
        params = parameters(cls, verb, facts, glossary)
        methods.append(
            render_method(kind, verb, facts, params, views.get(kind, {}).get(verb, []))
        )
        hints.extend(p.hint for p in params)
    base = STATIC_BASES.get(kind)
    parent = "Plugin"
    if base:
        parent = "Static" + class_name(kind)
    elif kind == "oracle":
        parent = "OracleFiles"
    dispatch_imports = {TOOL[v].upper() for v in verbs if v != "search"}
    if dispatch_imports:
        dispatch_imports.add("action")
    if "search" in verbs:
        dispatch_imports.add("searches")
    if parent == "Plugin":
        dispatch_imports.add("Plugin")
    lines = [
        f'"""{cls.__module__}.{cls.__qualname__}"""',
        "",
        "from __future__ import annotations",
        "",
    ]
    if any("datetime" in hint for hint in hints):
        lines.append("from datetime import datetime")
    lines.extend(
        [
            "from typing import Any"
            + (", Literal" if any("Literal[" in h for h in hints) else ""),
            "",
            "from mcp_dispatch import " + ", ".join(sorted(dispatch_imports)),
        ]
    )
    if base:
        module, name = base.rsplit(".", 1)
        lines.append(f"from {module} import {name} as {parent}")
    lines.append("")
    if parent == "OracleFiles":
        lines.append("from precis.data.oracle import OracleFiles")
    if any("Ids" in hint for hint in hints):
        lines.append("from precis.mcpd.kinds._common import Ids")
    lines.extend(
        [
            "from precis.mcpd.kinds._forward import forward",
            "from precis.mcpd.renames import for_kind",
            "",
            f'KIND = "{kind}"',
            "RENAMES = for_kind(KIND)",
            "EXCLUDED: dict[str, dict[str, str]] = {}",
            "",
            "",
            f"class {class_name(kind)}({parent}):",
            f'    """{facts.title}."""',
            "",
            "\n\n".join(methods),
            "",
        ]
    )
    return "\n".join(lines)


def render_content_module(kind: str, cls: type[ContentHandler]) -> str:
    """Generate a complete Content wrapper from its public declarations.

    No legacy renames, runtime keys or skill-view inventory apply to Content.
    The glossary describes the shared doors; kind data keys stay unrestricted
    because the handler checks their names, not their value types.
    """
    glossary = tomllib.loads(
        (DATA / "mcpd_content_glossary.toml").read_text(encoding="utf-8")
    )
    verbs = supported_verbs(cls)
    methods = []
    for verb in verbs:
        args = argument_set(cls, verb)
        choices = cls.door_choices(verb)
        decorator = (
            "searches(kinds=[KIND])"
            if verb == "search"
            else f"action({TOOL[verb].upper()}, kinds=[KIND])"
        )
        lines = [
            f"    @{decorator}",
            f"    def {verb}(",
            "        self,",
            "        call: Any,",
            "        *,",
        ]
        docs = []
        for name, arg in args.items():
            if not name.isidentifier() or keyword.iskeyword(name):
                raise ValueError(
                    f"{kind}/{verb}: Content argument {name!r} cannot be typed"
                )
            hint = type_text(arg.annotation)
            if name in choices and not (verb == "search" and name == "mode"):
                hint = f"Literal[{', '.join(repr(v) for v in choices[name])}]"
                if type(None) in get_args(arg.annotation):
                    hint += " | None"
            default = (
                "" if arg.default is inspect.Parameter.empty else f" = {arg.default!r}"
            )
            lines.append(f"        {name}: {hint}{default},")
            # A kind documents its own data keys; the glossary holds the doors.
            own = verb in ("put", "edit") and name in cls.data_keys
            help_text = cls.data_docs.get(name) if own else None
            if help_text is None:
                help_text = glossary.get(verb, {}).get(
                    name, glossary["common"].get(name)
                )
            if help_text is None:
                if name not in cls.data_keys:
                    raise ValueError(
                        f"{kind}/{verb}: document Content argument {name!r}"
                    )
                help_text = f"Writable {name} data value; any JSON value, e.g. null."
            if name in choices:
                help_text += " Accepted: " + ", ".join(choices[name]) + "."
            docs.append(f"            {name}: {help_text}")
        summary = "\n".join(
            f"        {line}" if line else ""
            for line in (inspect.getdoc(getattr(cls, verb)) or "").splitlines()
        ).lstrip()
        example = {"t": kind} if verb == "search" else {"path": f"{kind}/{verb}"}
        example.update(glossary["examples"][verb])
        lines.extend(
            [
                "    ) -> str:",
                f'        """{summary}',
                "",
                "        Args:",
                *docs,
                "",
                "        Returns:",
                f"            {glossary['returns'][verb]}",
                "",
                "        Example:",
                f"            {TOOL[verb]} {json.dumps(example)}",
                '        """',
                f'        return forward_content(call, "{verb}", KIND, locals())',
            ]
        )
        methods.append("\n".join(lines))
    imports = {TOOL[v].upper() for v in verbs if v != "search"}
    imports.add("Plugin")
    if any(v != "search" for v in verbs):
        imports.add("action")
    if "search" in verbs:
        imports.add("searches")
    dependencies = []
    if any("datetime" in method for method in methods):
        dependencies.append("from datetime import datetime")
    dependencies.append(
        "from typing import Any"
        + (", Literal" if any("Literal[" in method for method in methods) else "")
    )
    return "\n".join(
        [
            f'"""Generated Content wrapper for {cls.__module__}.{cls.__qualname__}.',
            "",
            "Regenerate with scripts/gen_mcpd_wrappers.py --core --kind " + kind + ".",
            '"""',
            "",
            "from __future__ import annotations",
            "",
            *dependencies,
            "",
            "from mcp_dispatch import " + ", ".join(sorted(imports)),
            "",
            "from precis.mcpd.kinds._forward import forward_content",
            "",
            f'KIND = "{kind}"',
            "RENAMES: dict[str, dict[str, str]] = {}",
            "EXCLUDED: dict[str, dict[str, str]] = {}",
            "",
            "",
            f"class {class_name(kind)}(Plugin):",
            f'    """{cls.spec.description}"""',
            "",
            "\n\n".join(methods),
            "",
            "",
            f"WRAPPER = {class_name(kind)}",
            "",
        ]
    )


def render_index(kinds: Sequence[str], existing: str = "") -> str:
    lines = ['"""Precis wrapper plugins by public package name."""', ""]
    for kind in sorted(kinds):
        lines.append(f"from .{kind.replace('-', '_')} import {class_name(kind)}")
    lines.extend(["", "KINDS = {"])
    lines.extend(f'    "{kind}": {class_name(kind)},' for kind in sorted(kinds))
    generated = "\n".join([*lines, "}", ""])
    if existing:
        # Only imports and KINDS are generated. Preserve the package docs and
        # entry-point/Content selection helpers in the maintained index.
        start = existing.index("from .")
        end = existing.index("\n}", start) + 2
        generated = (
            existing[:start] + generated.split("\n", 2)[2].rstrip() + existing[end:]
        )
    return generated


def read_tables(tree: ast.Module, cls: type[Handler]) -> dict[str, Any]:
    tables = {}
    for stmt in tree.body:
        target: ast.expr
        if isinstance(stmt, ast.AnnAssign):
            target, value = stmt.target, stmt.value
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        else:
            continue
        if (
            isinstance(target, ast.Name)
            and target.id in {"RENAMES", "EXCLUDED"}
            and value
        ):
            if target.id == "RENAMES" and ast.unparse(value) == "for_kind(KIND)":
                tables[target.id] = for_kind(cls.spec.kind)
            else:
                tables[target.id] = ast.literal_eval(value)
    return tables


def check_module(path: Path, kind: str, cls: type[Handler]) -> list[str]:
    if not path.exists():
        return [f"{kind}: missing {path.name}"]
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        tables = read_tables(tree, cls)
    except (SyntaxError, ValueError) as error:
        return [f"{kind}: invalid wrapper in {path.name}: {error}"]
    wrapper = next(
        (
            c
            for c in tree.body
            if isinstance(c, ast.ClassDef) and c.name == class_name(kind)
        ),
        None,
    )
    if wrapper is None:
        return [f"{kind}: missing wrapper class {class_name(kind)}"]
    methods = {
        m.name: m
        for m in wrapper.body
        if isinstance(m, ast.FunctionDef) and m.decorator_list
    }
    verbs = supported_verbs(cls)
    problems = []
    for verb in sorted(methods.keys() - verbs):
        problems.append(f"{kind}: unexpected action {verb}")
    for verb in verbs:
        if verb not in methods:
            problems.append(f"{kind}: missing action {verb}")
            continue
        method = methods[verb]
        doc = ast.get_docstring(method) or ""
        section = re.search(r"^Args:\s*\n(.*?)(?=^\S|\Z)", doc, re.M | re.S)
        docs = re.findall(r"^    (\w+):", section[1], re.M) if section else []
        problems.extend(
            argument_differences(
                cls,
                verb,
                [a.arg for a in method.args.kwonlyargs],
                docs,
                tables.get("RENAMES", {}).get(verb, {}),
                tables.get("EXCLUDED", {}).get(verb, {}),
            )
        )
    return problems


def write_changed(path: Path, text: str) -> None:
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--all", action="store_true", help="generate every wrapper (default)"
    )
    selection.add_argument(
        "--kind", action="append", help="generate or check one package, repeatable"
    )
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--core", action="store_true", help="generate Content wrappers")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument(
        "--check",
        action="store_true",
        help="report contract differences without writing",
    )
    operation.add_argument("--print-stub", nargs=3, metavar=("KIND", "VERB", "ARG"))
    operation.add_argument(
        "--skill-views-out",
        type=Path,
        help="write the literal skill view inventory only",
    )
    parser.add_argument(
        "--force", action="store_true", help="allow replacing a completed wrapper"
    )
    opts = parser.parse_args(argv)
    if opts.skill_views_out:
        write_changed(
            opts.skill_views_out,
            json.dumps(scan_skill_views(), sort_keys=True, indent=2) + "\n",
        )
        return 0
    handlers: dict[str, Any]
    if opts.core:
        # Named kinds are the only ones imported: generating or checking one
        # kind's wrapper must not fail because another kind's module does.
        known = content_kinds()
        if unknown := set(opts.kind or ()) - known:
            parser.error(f"unknown wrapper package(s): {', '.join(sorted(unknown))}")
        handlers = content_handlers(opts.kind or sorted(known))
    else:
        handlers = wrapper_handlers()
    selected = opts.kind or list(handlers)
    if opts.print_stub:
        selected = [opts.print_stub[0]]
    if unknown := set(selected) - handlers.keys():
        parser.error(f"unknown wrapper package(s): {', '.join(sorted(unknown))}")
    out: Path = opts.out
    suffix = "_core.py" if opts.core else ".py"
    paths = {k: out / (k.replace("-", "_") + suffix) for k in handlers}
    included = sorted(k for k in handlers if k in selected or paths[k].exists())
    index = out / "__init__.py"
    existing_index = index.read_text(encoding="utf-8") if index.exists() else ""
    if opts.core:
        # Ruff is part of generation, so --check compares the entire completed
        # artifact (including types and documentation), not only its names.
        import subprocess

        output = {}
        for kind in selected:
            formatted = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "ruff",
                    "format",
                    "--stdin-filename",
                    str(paths[kind]),
                    "-",
                ],
                input=render_content_module(
                    kind, cast("type[ContentHandler]", handlers[kind])
                ),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=60,
            ).stdout
            output[paths[kind]] = formatted
        if opts.check:
            stale = [
                p
                for p, text in output.items()
                if not p.exists() or p.read_text(encoding="utf-8") != text
            ]
            for path in stale:
                print(f"{path.name}: generated Content wrapper is stale")
            return int(bool(stale))
        out.mkdir(parents=True, exist_ok=True)
        for path, text in output.items():
            write_changed(path, text)
        return 0
    if opts.check:
        differences = []
        for kind in selected:
            differences.extend(check_module(paths[kind], kind, handlers[kind]))
        if not opts.kind:
            for path in sorted(out.glob("*.py")):
                if (
                    not path.name.startswith("_")
                    and path not in paths.values()
                    and path.stem.removesuffix("_core")
                    not in {kind.replace("-", "_") for kind in content_kinds()}
                ):
                    differences.append(f"unexpected wrapper {path.name}")
        if not index.exists() or existing_index != render_index(
            included, existing_index
        ):
            differences.append("KINDS registration differs from inventory")
        for diff in differences:
            print(diff)
        if not opts.kind:
            return int(
                bool(differences) or main(["--core", "--check", "--out", str(out)])
            )
        return int(bool(differences))
    glossary, views = load_inputs()
    if opts.print_stub:
        kind, verb, key = opts.print_stub
        cls = handlers[kind]
        if verb in supported_verbs(cls):
            for p in parameters(cls, verb, kind_spec_facts(cls), glossary):
                if key in (p.name, p.handler_name):
                    print(f"        {p.declaration()}\n            {p.name}: {p.help}")
                    return 0
        parser.error(f"unknown wrapper argument: {kind}/{verb} {key}")
    output = {}
    for kind in selected:
        path = paths[kind]
        if path.exists() and not opts.force:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            if not any(
                MARKER in (ast.get_docstring(n) or "")
                for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef)
            ):
                print(
                    f"{path}: kept completed wrapper (use --force to replace)",
                    file=sys.stderr,
                )
                if opts.kind:
                    return 1
                continue
        output[path] = render_module(kind, handlers[kind], glossary, views)
    out.mkdir(parents=True, exist_ok=True)
    for path, content in output.items():
        write_changed(path, content)
    write_changed(index, render_index(included, existing_index))
    if not opts.kind:
        return main(["--core", "--out", str(out)])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
