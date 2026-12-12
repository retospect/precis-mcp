"""CLI for inspecting hand sites and rebuilding the mechanical layer."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

from precis.mcpd.calls import extract
from precis.mcpd.translate import find_old_calls

from .pypass import PyResult, apply_py
from .scan import FileScan, ScanResult, scan_file, write_file
from .scopes import SKILL_ROOTS, is_skill, py_files, text_files, text_tier
from .textpass import _contexts, apply_text
from .verify import verify_files

LAYERS = ("text", "py", "tests")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codemod-calls", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("run", "preview the mechanical edits, or apply them with --write"),
        ("check", "list refused sites and exit 1 if any are unknown"),
        ("plan", "show per-file counts and the sites that need a hand edit"),
        ("batches", "divide the remaining skill edits among the text batches"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument(
            "paths", type=Path, nargs="*", help="worktree files or directories"
        )
        command.add_argument(
            "--layers",
            default="text",
            help="comma-separated layers: text, py (src and scripts), tests",
        )
        command.add_argument(
            "--prose",
            action="store_true",
            help="flatten inline args dictionaries (in text and in Python strings)",
        )
        if name in {"check", "run"}:
            command.add_argument(
                "--known",
                type=Path,
                help="site lines from check, matched by path, reason, example and count",
            )
        if name == "run":
            command.add_argument(
                "--write", action="store_true", help="apply all mechanical edits"
            )
            command.add_argument(
                "--no-format",
                action="store_true",
                help="do not run ruff (import order, format) over rewritten Python",
            )
        if name == "batches":
            command.add_argument(
                "--exclude", type=Path, help="owned worktree paths, one per line"
            )
    retire = commands.add_parser(
        "retire-core",
        help="rewrite retired spellings (extent, ring) on kinds served from core",
    )
    retire.add_argument("paths", type=Path, nargs="+", help="text files to rewrite")
    retire.add_argument("--write", action="store_true", help="apply the rewrites")
    verify = commands.add_parser(
        "verify", help="prove rewritten Python differs from the original only in calls"
    )
    verify.add_argument("paths", type=Path, nargs="*", help="worktree files or dirs")
    verify.add_argument(
        "--layers", default="py,tests", help="comma-separated layers: py, tests"
    )
    verify.add_argument(
        "--base", type=Path, help="a pristine tree to compare with (default: git HEAD)"
    )
    verify.add_argument("--rev", default="HEAD", help="git revision of the originals")
    return parser


def _entries(path: Path | None) -> list[str]:
    if path is None:
        return []
    return [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _report(scans: list[FileScan], command: str, known: Counter[str]) -> int:
    groups: dict[str, Counter[str]] = defaultdict(Counter)
    reasons: Counter[str] = Counter()
    py_seen = any(isinstance(scan.result, PyResult) for scan in scans)
    unknown = 0
    for scan in scans:
        result = scan.result
        group = _group(scan.path)
        count = Counter(
            files=1,
            changed=int(scan.source != result.text),
            calls=result.calls,
            prose=result.prose,
            judgment=len(result.issues),
        )
        if isinstance(result, PyResult):
            count.update(
                dynamic=result.dynamic,
                fstrings=result.fstrings,
                prefixes=result.prefixes,
            )
        groups[group].update(count)
        groups["total"].update(count)
        if command == "plan":
            print(
                f"{scan.path}: mechanical: {result.calls + result.prose}, "
                f"calls: {result.calls}, prose: {result.prose}, judgment: {len(result.issues)}"
            )
        for line in scan.diagnostics():
            print(line)
            site = _site_key(line)
            if known[site]:
                known[site] -= 1
            else:
                unknown += 1
        reasons.update(i.reason.partition(":")[0] for i in result.issues)
    if reasons:
        print("reasons: " + ", ".join(f"{r}={n}" for r, n in sorted(reasons.items())))
    for group in [*sorted(groups.keys() - {"total"}), "total"]:
        counts = groups[group]
        fields = ["files", "changed", "calls", "prose", "judgment"]
        if group in {"py", "tests"} or (group == "total" and py_seen):
            fields[3:3] = ["dynamic", "fstrings", "prefixes"]
        print(f"{group}: " + ", ".join(f"{f}: {counts[f]}" for f in fields))
    print(f"unknown: {unknown}")
    return int(unknown > 0 and command in {"check", "run"})


def _group(path: Path) -> str:
    if _is_python_path(path):
        return "tests" if path.parts[0] == "tests" else "py"
    return "skills" if is_skill(path) else f"tier {text_tier(path)} other"


def _is_python_path(path: Path) -> bool:
    return path.suffix == ".py" or (not path.suffix and path.parts[0] == "scripts")


def _transform(path: Path, source: str, *, prose: bool) -> ScanResult:
    if _is_python_path(path):
        return apply_py(path, source, prose=prose)
    return apply_text(path, source, prose=prose)


def _format(paths: list[Path]) -> None:
    """Sort the new import and format what the rewrite touched."""
    if not paths:
        return
    ruff = shutil.which("ruff")
    command = [ruff] if ruff else [sys.executable, "-m", "ruff"]
    names = [str(p) for p in paths]
    for args in (
        # I001: the new verbcall import; UP034: the emitter's str((expr)).
        ("check", "--select", "I001,UP034", "--fix", "--quiet"),
        ("format", "--quiet"),
    ):
        done = subprocess.run([*command, *args, *names], check=False, timeout=600)
        if done.returncode and args[0] == "format":
            raise ValueError("ruff format failed on the rewritten files")


def _verify(options: argparse.Namespace) -> int:
    layers = set(options.layers.split(","))
    if not layers <= {"py", "tests"}:
        raise ValueError(f"verify reads the py and tests layers, not {options.layers}")
    root = Path.cwd()
    paths = py_files(root, options.paths, layers)
    lines, counts = verify_files(root, paths, options.base, options.rev)
    for line in lines:
        print(line)
    print(", ".join(f"{k}: {v}" for k, v in counts.items()))
    return int(counts["mismatches"] > 0)


def _site_key(line: str) -> str:
    # Collapsing a multiline call moves later sites. Keep the path, reason,
    # entire example and multiplicity stable through the generated run.
    return re.sub(r"^(.*?):[0-9]+: ", r"\1: ", line, count=1)


_CORE = {
    f"precis-{name}.md"
    for name in (
        "overview",
        "toolpath-help",
        "search-help",
        "get-help",
        "put-help",
        "edit-help",
        "delete-help",
        "tag-help",
        "link-help",
        "relations",
        "fisheye-help",
        "kinds-disabled-help",
    )
}
_PROSE = re.compile(r"\b(?:kind|args)\s*=|\bseven verbs\b", re.IGNORECASE)
_VERB = re.compile(r"`(?:put|edit|tag|link|delete)`")


def _hand_weight(scan: FileScan) -> float:
    """Appendix C weights prose outside calls, after any mechanical edits."""
    text = scan.result.text
    _, _, ranges = _contexts(text)
    ranges.extend((s.start, s.end) for s in find_old_calls(text))
    ranges.extend(span for span, _, _, _ in extract(text))
    masked = list(text)
    for start, end in ranges:
        masked[start:end] = ["\n" if c == "\n" else " " for c in masked[start:end]]
    prose = "".join(masked)
    return (
        2 * len(scan.result.issues)
        + sum(bool(_PROSE.search(line)) for line in prose.splitlines())
        + 0.5 * len(_VERB.findall(prose))
    )


def _batches(scans: list[FileScan]) -> None:
    # Keep the coordinator's core-skill assignment apart from the 12 fleet
    # batches. Allocate whole files, heaviest first, with stable path ties.
    batches: dict[int, list[tuple[Path, float]]] = defaultdict(list)
    weights: dict[int, float] = defaultdict(float)
    work = []
    for scan in scans:
        if not is_skill(scan.path):
            continue
        builtin = scan.path.parent == SKILL_ROOTS[0]
        weight = _hand_weight(scan)
        if weight:
            work.append((weight, scan.path, builtin and scan.path.name in _CORE))
    for weight, path, core in sorted(work, key=lambda row: (-row[0], row[1])):
        batch = 22
        if not core:
            batch = next(
                (n for n in range(23, 35) if weights[n] + weight <= 125),
                min(range(23, 35), key=lambda n: weights[n]),
            )
        batches[batch].append((path, weight))
        weights[batch] += weight
    for batch, rows in sorted(batches.items()):
        print(f"S3.{batch} (weight {weights[batch]:g}, files {len(rows)})")
        for path, weight in rows:
            print(f"  {path} (weight {weight:g})")


def _retire_core(paths: list[Path], *, write: bool) -> int:
    """Rewrite each retired core spelling to the served call its refusal names
    (``precis.skill_audit.retired_core_calls``); print one line per site.

    A site no single call serves (a batch whose corrected members need two
    tools) is left as written and reported on stderr, and so is a batch whose
    ``calls`` the public host refuses to read (unreadable: its members cannot
    be judged); the exit status is then 1, so a caller never takes an
    unusable or unchecked site for success."""
    from precis.skill_audit import retired_core_calls

    unserved = 0
    for path in paths:
        text = path.read_text(encoding="utf-8")
        sites = list(retired_core_calls(text))
        for example, served in reversed(sites):
            start, end = example.span
            if served is not None and not isinstance(served, str):
                unserved += 1
                print(
                    f"{path}:{example.line}: {text[start:end]} -> unreadable: the"
                    f" host refuses its calls ({served.message})",
                    file=sys.stderr,
                )
                continue
            if served is None:
                unserved += 1
                print(
                    f"{path}:{example.line}: {text[start:end]} -> no single call"
                    " serves it: split it into one call per tool by hand",
                    file=sys.stderr,
                )
                continue
            print(f"{path}:{example.line}: {text[start:end]} -> {served}")
            text = text[:start] + served + text[end:]
        if write and any(isinstance(served, str) for _, served in sites):
            path.write_text(text, encoding="utf-8")
    return 1 if unserved else 0


def main(argv: list[str] | None = None) -> int:
    options = _parser().parse_args(argv)
    if options.command == "retire-core":
        return _retire_core(options.paths, write=options.write)
    layers = options.layers.split(",")
    if not set(layers) <= set(LAYERS):
        print(
            f"unsupported --layers {options.layers}: use {','.join(LAYERS)}",
            file=sys.stderr,
        )
        return 2
    try:
        if options.command == "verify":
            return _verify(options)
        root = Path.cwd()
        explicit = [p for p in options.paths if p.suffix != ".py"]
        python = [p for p in options.paths if p.suffix == ".py"]
        wanted = set(layers) & {"py", "tests"}
        if python and not wanted:
            raise ValueError(f"{python[0]}: add --layers py or tests for Python files")
        paths: list[Path] = []
        if "text" in layers and (explicit or not options.paths):
            paths += text_files(root, explicit)
        if wanted:
            paths += py_files(root, options.paths if options.paths else [], wanted)
        excluded = set(map(Path, _entries(getattr(options, "exclude", None))))
        known = Counter(
            _site_key(line) for line in _entries(getattr(options, "known", None))
        )

        def transform(path: Path, source: str) -> ScanResult:
            return _transform(path, source, prose=options.prose)

        scans = [
            scan_file(p, transform)
            for p in paths
            if p not in excluded and (options.command != "batches" or is_skill(p))
        ]
        if options.command == "batches":
            _batches(scans)
            return 0
        if getattr(options, "write", False):
            for scan in scans:
                write_file(scan)
            if not options.no_format:
                _format(
                    [
                        s.path
                        for s in scans
                        if s.source != s.result.text and _is_python_path(s.path)
                    ]
                )
        return _report(scans, options.command, known)
    except (ValueError, OSError) as exc:
        print(f"codemod-calls: {exc}", file=sys.stderr)
        return 2
