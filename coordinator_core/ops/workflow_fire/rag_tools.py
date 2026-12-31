"""The read-only example-retrieval-repo lookup tools every engine-launched claude session may call."""

from __future__ import annotations

import re
import warnings
from pathlib import Path

from coordinator_core.rag_servers import RAG_SERVER, REFERENCE_LIBRARY, SPELLING_PATTERN, SPELLINGS, THIS_REPO

# trap: the publish scrub renames this name inside a longer string; only a string that is the bare name survives.
_RAG_MODULE = "project_rag"

# external-constraint: `claude -p` refuses an MCP tool absent from --allowedTools; codex takes no such grant.
# invariant: lookups only; a tool that starts, cancels or changes an index never joins this list.
CLAUDE_WORKER_RAG_TOOLS: tuple[str, ...] = tuple(
    f"mcp__project-rag__{name}" for name in (
        "project_symbol", "project_semantic_search", "project_file", "project_code_outline",
        "project_referencers", "project_trace", "project_symbol_callers", "project_symbol_references",
        "project_symbol_source", "project_symbol_brief", "project_dependencies",
        "project_subsystem_profile", "project_staleness_check",
        "project_engine_document_symbols", "project_engine_examples", "project_engine_list_modules",
        "project_engine_symbol_graph", "project_engine_type_hierarchy", "project_engine_session_primer",
        "engine_domain_status",
        "project_cpp_symbol", "project_band_enumerate", "project_band_fetch",
        "project_rag_blended_query", "project_rag_instructions", "project_lsp_definition", "project_lsp_hover",
    )
)

#: The same grant on the servers example-retrieval-repo is split into.
CLAUDE_WORKER_SPLIT_TOOLS: tuple[str, ...] = (
    *(f"mcp__{THIS_REPO}__{name}" for name in (
        "search", "symbol", "relations", "outline", "read", "doc_check", "status")),
    *(f"mcp__{REFERENCE_LIBRARY}__{name}" for name in (
        "search", "symbol", "relations", "outline", "read", "status")),
)

SETTING = f"workflow_{_RAG_MODULE}"
WITHHELD = f"this repo withholds {RAG_SERVER} from workers"
_LOCAL_MD = "coordinator.local.md"
# invariant: fails closed. The key counts wherever it opens a line, however spaced or quoted; only a comment is skipped.
_SETTING_LINE = re.compile(r"^[\s>*`-]*[\"']?" + SETTING + r"\b[\"'`]?[\s:=]*(.*)$", re.IGNORECASE)

#: Deny rules for a repo that opts out. A permissive permission mode lets an ungranted tool through, so each
#: server spelling is denied whole. A shell rule matches the start of a command only.
RAG_DENY_RULES: tuple[str, ...] = tuple(f"mcp__{name}" for name in SPELLINGS) + tuple(
    f"{tool}({command})"
    for tool in ("Bash", "PowerShell")
    for command in (f"{RAG_SERVER}:*", f"{RAG_SERVER}-cli:*", f"python -m {_RAG_MODULE}*", f"python3 -m {_RAG_MODULE}*")
)


#: Files in a repo from which a worker CLI loads MCP servers beside its own home config.
_REPO_MCP_FILES = (".codex/config.toml", ".agents/mcp_config.json", ".gemini/settings.json", ".gemini/mcp_config.json",
                   ".gemini/config/mcp_config.json")


def _up_to_checkout(start: Path) -> list[Path]:
    """`start` and its parents, ending at the first that holds `.git`; `start` alone outside a checkout."""
    chain = [start, *start.parents]
    top = next((i for i, d in enumerate(chain) if (d / ".git").exists()), 0)
    return chain[:top + 1]


def repo_mcp_file_with_rag(repo_root: Path | str) -> Path | None:
    """The first repo-level MCP config a worker started in `repo_root` would load that names a code-index server.
    One that cannot be read counts as naming it."""
    for folder in _up_to_checkout(Path(repo_root).resolve()):
        for rel in _REPO_MCP_FILES:
            path = folder / rel
            try:
                if path.exists() and re.search(SPELLING_PATTERN, path.read_text(encoding="utf-8"), re.IGNORECASE):
                    return path
            except (OSError, ValueError):
                return path
    return None


def _setting_roots(repo_root: Path) -> list[Path]:
    """`repo_root` up to its checkout, plus the main checkout of a linked worktree: an untracked settings file is
    only there."""
    roots = _up_to_checkout(repo_root.resolve())
    repo_root = roots[-1]
    marker = repo_root / ".git"
    if marker.is_file():
        gitdir = Path(marker.read_text(encoding="utf-8").partition("gitdir:")[2].strip())
        gitdir = gitdir if gitdir.is_absolute() else repo_root / gitdir
        if gitdir.parent.name == "worktrees":
            roots.append(gitdir.parent.parent.parent)
    return roots


def repo_opts_out(repo_root: Path | str | None) -> bool:
    """True when the repo's `coordinator.local.md` frontmatter sets `workflow_project_rag` to anything but on.
    A line outside the frontmatter counts too, so a slip in the file never restores the grant. A settings file
    that cannot be read, or an unknown value, counts as opted out and warns in one line."""
    if repo_root is None:
        return False
    try:
        for root in _setting_roots(Path(repo_root)):
            path = root / _LOCAL_MD
            if not path.exists():
                continue
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                if found := _SETTING_LINE.match(line):
                    value = re.sub(r"(?:^|\s+)#.*$", "", found.group(1).strip()).strip("\"'`").lower()
                    if value in ("on", "true", "yes"):
                        continue
                    if value not in ("off", "false", "no"):
                        warnings.warn(f"{path}: {SETTING} is {value!r}, not on or off; workers get no {RAG_SERVER}",
                                      stacklevel=2)
                    return True
    except (OSError, ValueError) as exc:
        warnings.warn(f"{_LOCAL_MD} cannot be read ({exc}); workers get no {RAG_SERVER}", stacklevel=2)
        return True
    return False
