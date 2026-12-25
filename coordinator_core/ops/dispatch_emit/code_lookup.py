"""Code-lookup policy: which mode governs a run, what its workers are told, and which example-retrieval-repo calls are withheld."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from coordinator_core.git.run import run_git
from coordinator_core.rag_servers import (
    RAG_SERVER,
    REFERENCE_LIBRARY,
    SPLIT_TOOLS,
    is_engine_source,
    split_tool,
)

_RAG = RAG_SERVER
_RAG_MODULE = "project_rag"
EXAMPLE_RETRIEVAL_REPO_FIRST = f"{_RAG_MODULE}_first"
ENGINE_CORPUS_ONLY = "engine_corpus_only"
_MODES = (EXAMPLE_RETRIEVAL_REPO_FIRST, ENGINE_CORPUS_ONLY)

CODE_LOOKUP_MARK = "Code lookup: engine corpus only."

_LOCAL_MD = "coordinator.local.md"
_MODE_KEY = "code_lookup"
_COMMIT_KEY = "code_lookup_commit"
_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


@dataclass(frozen=True)
class CodeLookup:
    """The resolved policy. `commit` is a full sha, or None for an unpinned `example_retrieval_repo_first`.
    `source` is "param", "repo" or "default"."""

    mode: str
    commit: Optional[str]
    source: str


def _check_mode(value: Any, where: str) -> str:
    if value not in _MODES:
        raise ValueError(f"{where}: unknown code_lookup mode {value!r}; expected one of {', '.join(_MODES)}")
    return value


def _full_sha(repo_root: Path, rev: str, where: str) -> str:
    try:
        proc = run_git(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"], cwd=str(repo_root))
    except OSError as exc:
        raise ValueError(f"{where}: cannot resolve commit {rev!r}: {exc}") from exc
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not _FULL_SHA.fullmatch(sha):
        raise ValueError(f"{where}: cannot resolve commit {rev!r}")
    return sha


def _frontmatter_value(text: str, key: str) -> str:
    """The top-level frontmatter value of `key`, "" when absent. A comment or a longer key does not match."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith(f"{key}:"):
            value = re.sub(r"(?:^|\s+)#.*$", "", line[len(key) + 1:].strip())
            return value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value
    return ""


def _repo_setting(repo_root: Path) -> tuple[str, str]:
    """`(mode, commit)` from the repo's local settings; "" for an absent key."""
    local_md = repo_root / _LOCAL_MD
    try:
        if not local_md.exists():
            return "", ""
        text = local_md.read_bytes().decode("utf-8", errors="replace")
    except OSError as exc:
        raise ValueError(f"{_LOCAL_MD} exists but cannot be read: {exc}") from exc
    # A BOM hides the opening `---` from the key reader, which would silently drop the setting.
    if text.startswith("\ufeff") and _MODE_KEY in text:
        raise ValueError(f"{_LOCAL_MD} starts with a byte-order mark; save it without one so {_MODE_KEY} is read")
    mode = _frontmatter_value(text, _MODE_KEY)
    if mode:
        _check_mode(mode, _LOCAL_MD)
    return mode, _frontmatter_value(text, _COMMIT_KEY)


def resolve(repo_root: Path | str, param: str | Mapping[str, Any] | None) -> CodeLookup:
    """The policy governing a run: `param` (a mode string or `{mode, commit}`), else the repo setting, else the
    default. The repo setting is a floor. Raises ValueError on an unreadable, unknown, loosening or
    unresolvable value."""
    root = Path(repo_root)
    param_mode: Optional[str] = None
    param_commit: Any = None
    if isinstance(param, Mapping):
        extra = sorted(set(param) - {"mode", "commit"})
        if extra:
            raise ValueError(f"code_lookup: unknown key(s) {', '.join(map(str, extra))}")
        param_mode = _check_mode(param.get("mode"), "code_lookup param")
        param_commit = param.get("commit")
        if param_commit is not None and not (isinstance(param_commit, str) and param_commit):
            raise ValueError("code_lookup param: commit must be a non-empty string")
    elif param is not None:
        param_mode = _check_mode(param, "code_lookup param")

    repo_mode, repo_commit = _repo_setting(root)
    if repo_mode == ENGINE_CORPUS_ONLY and param_mode == EXAMPLE_RETRIEVAL_REPO_FIRST:
        raise ValueError(f"code_lookup: {_LOCAL_MD} sets {ENGINE_CORPUS_ONLY}; a run cannot loosen it")

    mode = param_mode or repo_mode or EXAMPLE_RETRIEVAL_REPO_FIRST
    source = "param" if param_mode else "repo" if repo_mode else "default"

    pinned = _full_sha(root, repo_commit, _LOCAL_MD) if repo_commit else None
    commit = _full_sha(root, param_commit, "code_lookup param") if param_commit else None
    if commit and pinned and commit != pinned:
        raise ValueError(f"code_lookup: param commit {commit} differs from the repo's {_COMMIT_KEY} {pinned}")
    commit = commit or pinned
    if commit is None and mode == ENGINE_CORPUS_ONLY:
        commit = _full_sha(root, "HEAD", "code_lookup")
    return CodeLookup(mode=mode, commit=commit, source=source)


_LINE_HEAD = f"{CODE_LOOKUP_MARK} There is no {_RAG} for this repo's code; use git grep and git show at "
_MARKED_LINE = re.compile("^" + re.escape(_LINE_HEAD) + r"([0-9a-f]{40}(?:[0-9a-f]{24})?)\b", re.MULTILINE)


def marked_commit(prompt: str) -> Optional[str]:
    """The pinned commit when `prompt` carries the `brief_line` as a line of its own, else None. Prose that
    quotes only the mark does not count."""
    found = _MARKED_LINE.search(prompt)
    return found.group(1) if found else None


def brief_line(policy: CodeLookup) -> str:
    """The prompt line for an `engine_corpus_only` policy; it opens with `CODE_LOOKUP_MARK`."""
    return (
        f"{_LINE_HEAD}{policy.commit}. {_RAG} is allowed only for Unreal source and documentation "
        '(search_scope="unreal" or an engine source=). This line outranks any other lookup instruction '
        "in this prompt."
    )


#: Permission deny rules for the shell commands that run example-retrieval-repo, for a worker launched with a tool grant.
#: They match the start of a command only.
SHELL_DENY_RULES: tuple[str, ...] = tuple(
    f"{tool}({command})"
    for tool in ("Bash", "PowerShell")
    for command in (f"{_RAG}:*", f"{_RAG}-cli:*", f"python -m {_RAG_MODULE}*", f"python3 -m {_RAG_MODULE}*")
)

#: Bare example-retrieval-repo tool names (no `mcp__<server>__` prefix) that are safe with any argument.
ENGINE_ONLY_TOOLS: tuple[str, ...] = (
    "project_engine_deprecations",
    "project_engine_document_symbols",
    "project_engine_examples",
    "project_engine_list_modules",
    "project_engine_member_signature",
    "project_engine_pattern_check",
    "project_engine_session_primer",
    "project_engine_symbol_graph",
    "project_engine_type_hierarchy",
    f"{_RAG_MODULE}_instructions",
)

# Allowed only when the call itself names an engine scope.
_SOURCE_SCOPED_TOOLS = frozenset({
    "project_semantic_search",
    "project_symbol",
    "project_symbol_brief",
    "project_code_outline",
    "project_cpp_symbol",
    "project_band_enumerate",
    "project_band_fetch",
    "project_band_search",
})

#: Every other bare tool name the example-retrieval-repo server and its UE addon register, plus the names of the servers it is
#: split into: a server still registered as example-retrieval-repo that answers one reads this repo.
REPO_REACHING_TOOLS: tuple[str, ...] = tuple(sorted(_SOURCE_SCOPED_TOOLS)) + SPLIT_TOOLS + (
    "check_cook_compatibility",
    "check_cpp_structure_live",
    "check_gas_setup",
    "check_project_ue_upgrade",
    "engine_domain_status",
    "find_violations",
    "query_type_hierarchy",
    "validate_cpp_file",
    "validate_specifiers",
    "validate_ue_api",
    "get_ast_node",
    "get_replication_audit",
    "project_actor_composition",
    "project_architecture_graph",
    "project_asset_locate",
    "project_asset_registry",
    "project_blueprint_graph",
    "project_blueprint_trace",
    "project_body_facts",
    "project_capability_report",
    "project_changelog_resolve",
    "project_cpp_check",
    "project_cvar",
    "project_data_outline",
    "project_datatable_catalog",
    "project_datatable_rows",
    "project_dependencies",
    "project_diagnostics_guard",
    "project_discover",
    "project_doc_changelog_touches",
    "project_doc_cluster",
    "project_doc_corpus_digest",
    "project_doc_delta",
    "project_doc_fates",
    "project_doc_links",
    "project_doc_links_cross_repo_census",
    "project_doc_outline",
    "project_doc_ripeness",
    "project_doc_topic_groups",
    "project_doc_type_join",
    "project_duplicate_blocks",
    "project_er_suggest",
    "project_file",
    "project_fleet_frontmatter_query",
    "project_health",
    "project_lifecycle",
    "project_list_sources",
    "project_lsp_definition",
    "project_lsp_hover",
    "project_markdown_outline",
    "project_metric_runs",
    "project_overrides",
    "project_paths_to_docs",
    "project_plan_footprint",
    "project_plan_preview",
    "project_plans_completed",
    f"{_RAG_MODULE}_blended_query",
    f"{_RAG_MODULE}_chunk",
    f"{_RAG_MODULE}_diff",
    f"{_RAG_MODULE}_doctor",
    f"{_RAG_MODULE}_doctor_cells",
    f"{_RAG_MODULE}_index_cancel",
    f"{_RAG_MODULE}_index_start",
    f"{_RAG_MODULE}_index_status",
    f"{_RAG_MODULE}_parse",
    f"{_RAG_MODULE}_show_index",
    f"{_RAG_MODULE}_staleness_survey",
    "project_records_query",
    "project_referencers",
    "project_staleness_check",
    "project_strategic_profile",
    "project_structure_map",
    "project_subsystem_profile",
    "project_symbol_callers",
    "project_symbol_references",
    "project_symbol_source",
    "project_tag_graph",
    "project_test_coverage",
    "project_token_sweep",
    "project_trace",
    "project_workstate_query",
)

# reference-library tools allowed only when the call itself names an engine source.
_REFERENCE_SCOPED_TOOLS = frozenset({"search", "symbol", "relations", "outline", "read"})
_SOURCE_NAME = re.compile(r"[\w.-]+")
_ENGINE_SCOPES = ("domain", "unreal")
_REMEDY = (
    f"This run reads this repo's code with git grep and git show at the pinned commit; {_RAG} is allowed "
    'only for Unreal source and documentation (search_scope="unreal" or an engine source=).'
)


def withheld_reason(tool_name: str, tool_input: Any) -> Optional[str]:
    """Why an engine-corpus-only worker may not make this code-index call, or None when it may.
    Anything not recognised is withheld. `tool_name` is bare or server-prefixed."""
    server, name = split_tool(tool_name) or (RAG_SERVER, tool_name)
    if server == REFERENCE_LIBRARY:
        return _reference_withheld_reason(name, tool_input)
    if server != RAG_SERVER:
        return f"{server} {name} can reach this repo's code. {_REMEDY}"
    if name.startswith("project_engine_") or name == f"{_RAG_MODULE}_instructions":
        return None
    if name not in _SOURCE_SCOPED_TOOLS:
        return f"{name} can reach this repo's code. {_REMEDY}"
    return _unscoped_reason(name, tool_input)


def _reference_withheld_reason(tool: str, tool_input: Any) -> Optional[str]:
    """`withheld_reason` for a reference-library call. `status` with only `help=` is the server's manual."""
    name = f"{REFERENCE_LIBRARY} {tool}"
    args = tool_input if isinstance(tool_input, Mapping) else {}
    if tool == "status" and set(args) == {"help"} and isinstance(args["help"], str) and args["help"].strip():
        return None
    if tool not in _REFERENCE_SCOPED_TOOLS:
        return f"{name} can reach this repo's code. {_REMEDY}"
    if tool == "symbol" and args.get("file"):
        return f"{name} with file can read this repo's code. {_REMEDY}"
    source = args.get("source")
    if not (isinstance(source, str) and _SOURCE_NAME.fullmatch(source)):
        return f"{name} names no engine source. {_REMEDY}"
    return _unscoped_reason(name, tool_input)


def _unscoped_reason(name: str, tool_input: Any) -> Optional[str]:
    """Why the arguments of a source-scoped call do not hold it to the engine corpus, or None when they do."""
    if not isinstance(tool_input, Mapping):
        return f"{name} names no engine scope. {_REMEDY}"
    for key in ("repo", "project_root", "own_repo_only"):
        if tool_input.get(key):
            return f"{name} with {key} reads a repo. {_REMEDY}"

    scope = tool_input.get("search_scope")
    source = tool_input.get("source")
    bands = tool_input.get("bands")
    if scope is not None and scope not in _ENGINE_SCOPES:
        return f"{name} search_scope={scope!r} is not engine-only. {_REMEDY}"
    if source is not None and not is_engine_source(source):
        return f"{name} source={source!r} is not an engine source. {_REMEDY}"
    if bands is not None and not (isinstance(bands, list) and all(is_engine_source(b) for b in bands)):
        return f"{name} bands={bands!r} are not all engine bands. {_REMEDY}"
    if scope is None and source is None and not bands:
        return f"{name} names no engine scope. {_REMEDY}"
    return None
