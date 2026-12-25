"""The code-index MCP servers by name, and the groups of their tools that guards, grants and counters share.

`example-retrieval-repo` is the server registered today; `this-repo`, `reference-library` and `index-builder` are the three it is
split into. A call is `(server, bare tool)`, the server as registered. Stdlib only: the hook event table imports this.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

# trap: the publish scrub renames this name inside a longer string; only a string that is the bare name survives.
RAG_SERVER = "project-rag"
THIS_REPO = "this-repo"
REFERENCE_LIBRARY = "reference-library"
INDEX_BUILDER = "index-builder"
SPLIT_SERVERS: tuple[str, ...] = (THIS_REPO, REFERENCE_LIBRARY, INDEX_BUILDER)
SERVERS: tuple[str, ...] = (RAG_SERVER, *SPLIT_SERVERS)

#: Every name, each followed by its underscore form: a host writes one or the other.
SPELLINGS: tuple[str, ...] = tuple(s for name in SERVERS for s in (name, name.replace("-", "_")))
#: Regex alternation of `SPELLINGS`.
SPELLING_PATTERN = "|".join(SPELLINGS)

#: `mcp__<server>__` in the registered spelling, the one Claude Code writes.
TOOL_PREFIXES: tuple[str, ...] = tuple(f"mcp__{name}__" for name in SERVERS)

#: Hook matchers, as the flat alternation a hooks.json row holds: any spelling, and the registered one only.
ANY_TOOL_MATCHER = "|".join(f"mcp__{name}__.*" for name in SPELLINGS)
REGISTERED_TOOL_MATCHER = "|".join(f"{prefix}.*" for prefix in TOOL_PREFIXES)

#: Every bare tool name of the three split servers, the Unreal ones included.
SPLIT_TOOLS: tuple[str, ...] = (
    "build", "check", "convert", "doc_check", "inspect", "job", "outline", "read", "records", "relations", "search",
    "status", "symbol", "unreal_asset", "unreal_blueprint", "unreal_datatable", "unreal_name_usage", "unreal_upgrade",
)

#: The split servers a client registers by default; `index-builder` is only ever added by hand.
LOOKUP_SERVERS: tuple[str, ...] = (THIS_REPO, REFERENCE_LIBRARY)
STRUCTURAL_CALLS: frozenset[tuple[str, str]] = frozenset({
    *((RAG_SERVER, tool) for tool in (
        "project_code_outline", "project_symbol", "project_referencers", "project_trace")),
    *((server, tool) for server in LOOKUP_SERVERS for tool in ("outline", "symbol", "relations")),
})
SPLIT_SEARCH_CALLS: frozenset[tuple[str, str]] = frozenset((server, "search") for server in LOOKUP_SERVERS)

_CALL = re.compile(rf"mcp__({SPELLING_PATTERN})__(.*)", re.DOTALL)


def split_tool(name: object) -> Optional[tuple[str, str]]:
    """The call a server-prefixed tool name makes, from either spelling; None for any other tool."""
    found = _CALL.fullmatch(name) if isinstance(name, str) else None
    return (found.group(1).replace("_", "-"), found.group(2)) if found else None


def split_registered_tool(name: object) -> Optional[tuple[str, str]]:
    """`split_tool`, for a name in the registered spelling only."""
    return split_tool(name) if isinstance(name, str) and name.startswith(TOOL_PREFIXES) else None


def is_engine_source(value: Any) -> bool:
    """True when a `source` value names an Unreal corpus."""
    return isinstance(value, str) and (value in ("unreal", "engine", "ue_docs") or value.startswith("unreal_"))


def is_engine_reference(call: Optional[tuple[str, str]], arguments: Any) -> bool:
    """True for a reference-library lookup whose `source` is an Unreal corpus or absent; `status` is no lookup."""
    if call is None or call[0] != REFERENCE_LIBRARY or call[1] == "status":
        return False
    source = arguments.get("source") if isinstance(arguments, Mapping) else None
    return source is None or is_engine_source(source)
