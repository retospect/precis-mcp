"""Worktree-relative cutover scopes shared by the codemod and its ratchet."""

from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path

SKILL_ROOTS = (Path("src/precis/data/skills"), Path("src/precis_pathway/skills"))
TEXT_SUFFIXES = {".md", ".yaml", ".yml", ".txt", ".j2"}
ASSISTANT_DIRS = (
    ".claude/agents",
    ".claude/commands",
    ".claude/skills",
    ".claude/fleet",
    ".devin/workflows",
    ".kimi-code",
)
DOC_DIRS = ("docs/conventions", "docs/reference", "docs/runbooks")
ROOT_DOCS = ("AGENTS.md", "CLAUDE.md", "README.md", "examples/hexfold/README.md")
# Gitignored output of scripts/docs-index, regenerated at session start from
# sources the codemod converts; a stale copy in a worktree is not repo content.
GENERATED_DOCS = frozenset(
    {
        Path("docs/runbooks/INDEX.md"),
        Path("docs/backlog/INDEX.md"),
        Path("docs/codebase-map.md"),
        Path("docs/repo-dev-start-page.md"),
    }
)

# Legacy input parsers, typed-profile adapters, and tests which exercise them.
# Keep patterns worktree-relative so the same exclusions work on scratch copies.
LEGACY_INPUT_FILES = (
    "src/precis/tools/command_parser.py",
    "src/precis/cli/eval_cmd.py",
    "src/precis/cli/repl.py",
    "src/precis/cli/tools.py",
    "src/precis/skill_audit.py",
    "src/precis/corrected_call.py",
    "src/precis/errors.py",
    "src/precis/workers/executors/_sandbox_read_mcp.py",
    "src/asa_bot/precis_client.py",
    "src/precis/mcpd/legacy.py",
    "src/precis/mcpd/wire.py",
    "src/precis/mcpd/translate.py",
    "src/precis/mcpd/verbcall.py",
    "scripts/codemod_calls/*",
    "scripts/codemod-calls",
    "tests/test_command_parser.py",
    "tests/test_cli_eval_json.py",
    "tests/hintcheck.py",
    "tests/test_skills_examples.py",
    # the web console's argument parser: its tests feed it args={...} text
    "tests/precis_web/test_routes.py",
    "tests/test_skill_example_drift.py",
    "tests/test_skill_audit.py",
    "tests/test_mcpd_equivalence.py",
    "tests/test_mcpd_translate.py",
    "tests/test_mcpd_verbcall.py",
    "tests/test_codemod_calls_*.py",
    "tests/test_old_call_form_ratchet.py",
    "tests/test_mcp_slim_*.py",
    "tests/test_token_budget*.py",
)
DOCSTRING_SCANNED = frozenset(
    {
        "src/precis/tools/core.py",
        "src/precis/tools/mcp_slim.py",
        "src/precis/mcp_modalities.py",
        "src/precis/server.py",
    }
)


def legacy_input(path: Path) -> bool:
    return any(fnmatchcase(path.as_posix(), pattern) for pattern in LEGACY_INPUT_FILES)


def is_skill(path: Path) -> bool:
    return path.suffix == ".md" and any(
        path.is_relative_to(root) for root in SKILL_ROOTS
    )


def text_tier(path: Path) -> str | None:
    """Tier A is assistant data in src. Tier B is operational documentation."""
    if path == Path("docs/roadmap.md") or path in GENERATED_DOCS:
        return None
    if path.is_relative_to("src") and path.suffix in TEXT_SUFFIXES:
        return "A"
    if path.as_posix() in ROOT_DOCS or (
        path.parent == Path("docs") and path.suffix == ".md"
    ):
        return "B"
    if path.is_relative_to("deploy/roles") and path.suffix == ".j2":
        return "B"
    if path.suffix in TEXT_SUFFIXES and any(path.is_relative_to(d) for d in DOC_DIRS):
        return "B"
    if (path.suffix in TEXT_SUFFIXES or not path.suffix) and any(
        path.is_relative_to(d) for d in ASSISTANT_DIRS
    ):
        return "B"
    return None


def _check_root(root: Path) -> None:
    # A scratch checkout made with checkout-index has no .git of its own.
    # Recognize its project files before walking up to the enclosing worktree.
    for ancestor in (root, *root.parents):
        if (ancestor / ".git").exists() or (
            (ancestor / "pyproject.toml").is_file()
            and (ancestor / "src/precis/mcpd/translate.py").is_file()
        ):
            if ancestor != root:
                raise ValueError(f"run from the worktree root: {ancestor}")
            break


def _requested(root: Path, paths: list[Path]) -> list[Path]:
    """Worktree-relative paths that exist and stay inside the worktree."""
    requested = []
    for path in paths:
        absolute = root / path
        if not absolute.exists():
            raise ValueError(f"{path}: path does not exist")
        if absolute.resolve() != absolute.absolute() or not absolute.is_relative_to(
            root
        ):
            raise ValueError(
                f"{path}: use a path inside the worktree without symlinks or '..'"
            )
        requested.append(absolute.relative_to(root))
    return requested


def text_files(root: Path, paths: list[Path]) -> list[Path]:
    """Discover only scoped files, even for an explicit directory or file list."""
    _check_root(root)
    requested = _requested(root, paths)
    for path, relative in zip(paths, requested):
        if (root / relative).is_file() and text_tier(relative) is None:
            raise ValueError(f"{path}: outside the text layer")

    if requested and all((root / p).is_file() for p in requested):
        return sorted(set(requested))
    candidates = {Path(p) for p in ROOT_DOCS}
    candidates.update(p.relative_to(root) for p in (root / "docs").glob("*.md"))
    for directory in ("src", *ASSISTANT_DIRS, *DOC_DIRS, "deploy/roles"):
        base = root / directory
        if not base.is_dir() or base.resolve() != base:
            continue
        candidates.update(p.relative_to(root) for p in base.rglob("*") if p.is_file())
    return sorted(
        p
        for p in candidates
        if text_tier(p)
        and (not requested or any(p.is_relative_to(ancestor) for ancestor in requested))
        and (root / p).is_file()
        and (root / p).resolve() == root / p
    )


#: top-level directories each Python layer reads
PY_LAYERS = {"py": ("src", "scripts"), "tests": ("tests",)}
_SKIPPED_PARTS = frozenset({".venv", "__pycache__", "node_modules"})


def is_python(root: Path, path: Path) -> bool:
    """A ``.py`` file, or an extensionless script under ``scripts/`` with a python shebang."""
    if _SKIPPED_PARTS & set(path.parts):
        return False
    if path.suffix == ".py":
        return True
    if path.suffix or path.parent != Path("scripts"):
        return False
    with (root / path).open("rb") as handle:
        return b"python" in handle.readline(120)


def py_files(root: Path, paths: list[Path], layers: set[str]) -> list[Path]:
    """The Python files of the requested layers, minus the legacy-input exclusions."""
    _check_root(root)
    requested = _requested(root, paths)
    tops = tuple(d for layer in sorted(layers) for d in PY_LAYERS[layer])
    candidates: set[Path] = set()
    for top in tops:
        base = root / top
        if not base.is_dir() or base.resolve() != base:
            continue
        for found in base.rglob("*"):
            relative = found.relative_to(root)
            if (
                found.is_file()
                and not found.is_symlink()
                and is_python(root, relative)
                and not legacy_input(relative)
            ):
                candidates.add(relative)
    for path, relative in zip(paths, requested):
        if (root / relative).is_file() and relative not in candidates:
            raise ValueError(
                f"{path}: not a Python file of the {sorted(layers)} layers"
            )
    return sorted(
        p
        for p in candidates
        if not requested or any(p == r or p.is_relative_to(r) for r in requested)
    )
