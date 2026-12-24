"""coordinator_core.hooks.preuse_search_dispatch — PreToolUse(Read, Grep, Glob)
door: the pre-fire survey deny, then advisories steering structural questions
to example-retrieval-repo where it answers.

Grep scope leg: `guard_grep_tool_scope.evaluate` denies a Grep whose target is not scoped; it runs
right after the tool-name check, before the session-id checks, and any failure is silence.

Prefire leg: `guard_em_prefire_survey.evaluate` may return a deny envelope for
any of Read/Grep/Glob; it runs before the advisories so a denied call spends
none of them, and any failure in it is silence. Read gets no example-retrieval-repo
advice, only the turn-budget advisory.

Two kinds of advisory fire for Grep/Glob, both `context_only` (never a
permission decision), both fail open to `no_advisory()`:

  1. General — the first Grep/Glob per (session, agent) against a repo that
     example-retrieval-repo answers for names the structural tools once.
  2. Shape — a Grep whose pattern matches a `SHAPES` row (file outline,
     definition, config key, call site, bare identifier) names the exact
     tool for that shape, once per (session, agent, shape). The table is the
     extension point: add a row, not a branch.

"Answers for this repo" means a `.project-rag/graph.db` found walking up from
the search root (`tool_input.path`, else `cwd`), via the same walk
`example_retrieval_repo_detect` uses, or a `graph.db` under the settings home's
`project-rag/indexes/<repo-name>/root/` for the enclosing git repo. An MCP server
being configured is not enough; a repo without an index adds nothing to the call.

Hot path: fires on every Grep/Glob, so the budget is file stats only — no git
spawn, no staleness probe (the advisory names `project_staleness_check`
instead of computing it). Sentinels live in the indexed repo's git common dir
under `.coordinator-local/coordinator-sessions/<session_id>/`; when that cannot be resolved the
op stays silent rather than firing on every call.

Kill-switch: env COORDINATOR_HOOK_PREUSE_SEARCH_DISPATCH_DISABLED=1.

Op contract: `params` is the flat PreToolUse payload dict (`tool_name`,
`tool_input`, `session_id`, `cwd`, `agent_id`, …).

Spec backlink: state/cross-repo/inbox/2026-09-25-coordinator-content-repo-em-example-retrieval-repo-adoption-hooks.md
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from coordinator_core._hook_envelope import context_only, no_advisory, payload_of
from coordinator_core.bash_guards.leg_attribution import leg
from coordinator_core.hooks import guard_em_prefire_survey, guard_grep_tool_scope, nudge_em_turn_budget
from coordinator_core.hooks._preuse_phases import check_deadline, run_phased, told_unjudged
from coordinator_core.hooks.example_retrieval_repo_detect import find_example_retrieval_repo_dir
from coordinator_core.hooks.support.git_common_dir import resolve_git_common_dir
from coordinator_core.hooks.support.session_hub import (
    ensure_session_dir,
    session_id_is_real,
)
from coordinator_core.ipc import register_op
from coordinator_core.session_hub_path import session_dir_for
from coordinator_core import request_cwd

_KILL_SWITCH = "COORDINATOR_HOOK_PREUSE_SEARCH_DISPATCH_DISABLED"
_SEARCH_TOOLS = frozenset({"Read", "Grep", "Glob"})
_GENERAL_SENTINEL = "example-retrieval-repo-search-nudged"
_GREP_AFTER_NUDGE_COUNT = "example-retrieval-repo-grep-after-nudge-count"
_AGENT_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]")

_GENERAL_ADVICE = (
    "this repo has a code index: project_symbol, project_symbol_callers, "
    "project_semantic_search. Grep stays right for literal text."
)

_WB = r"(?:\\b)?"
_IDENT = r"([A-Za-z_][A-Za-z0-9_]*)"
_DEFINITION_RE = re.compile(
    r"^\^?" + _WB + r"(?:async\s+def|def|class|function|fn|struct|interface)"
    r"(?:\\s[+*]|\s+)" + _IDENT + _WB + r"(?:\\?\(.*)?$"
)
_CALL_SITE_RE = re.compile(r"^" + _WB + _IDENT + r"\\?\($")
_BARE_IDENT_RE = re.compile(r"^" + _WB + _IDENT + _WB + r"$")
# `timeout:`, `"plugin_root":`, `coordinator.dayBranch =` -- a key lookup, not prose.
_CONFIG_KEY_RE = re.compile(
    r'^\^?(?:\\s\*|\s*)"?([A-Za-z_][A-Za-z0-9_.-]{2,})"?(?:\\s\*|\s*)[:=]$'
)
_DECL_KEYWORDS = frozenset(
    {"def", "class", "function", "fn", "struct", "interface", "async", "enum", "trait", "impl"}
)
# Regex furniture stripped before an outline pattern is read as keywords.
_REGEX_NOISE_RE = re.compile(r"\\[sbwSdB][+*?]?|[\^$()|?+*\[\]\s.]")


def _looks_like_code_symbol(name: str) -> bool:
    if len(name) < 4:
        return False
    return "_" in name.strip("_") or re.search(r"[a-z][A-Z]", name) is not None


def _match_definition(pattern: str) -> Optional[str]:
    m = _DEFINITION_RE.match(pattern)
    return m.group(1) if m else None


def _match_call_site(pattern: str) -> Optional[str]:
    m = _CALL_SITE_RE.match(pattern)
    return m.group(1) if m else None


def _match_config_key(pattern: str) -> Optional[str]:
    """Key-shaped only: `TODO:` / `Note:` are prose markers, not keys."""
    m = _CONFIG_KEY_RE.match(pattern)
    if not m:
        return None
    key = m.group(1)
    if re.search(r"[_.-]", key) or re.search(r"[a-z][A-Z]", key) or (key.islower() and len(key) >= 4):
        return key
    return None


def _match_outline(pattern: str) -> Optional[str]:
    """Declaration keywords only (`^(def|class) `): a listing, not a lookup."""
    words = _REGEX_NOISE_RE.sub(" ", pattern).split()
    return "outline" if words and set(words) <= _DECL_KEYWORDS else None


def _match_bare_identifier(pattern: str) -> Optional[str]:
    m = _BARE_IDENT_RE.match(pattern)
    if m and _looks_like_code_symbol(m.group(1)):
        return m.group(1)
    return None


@dataclass(frozen=True)
class SearchShape:
    shape_id: str
    match: Callable[[str], Optional[str]]
    advice: str


SHAPES: Tuple[SearchShape, ...] = (
    SearchShape(
        "outline",
        _match_outline,
        "File outline: project_code_outline(path=...).{sidx}",
    ),
    SearchShape(
        "definition",
        _match_definition,
        "`{symbol}` definition: project_symbol(symbol_name=\"{symbol}\").{sidx}",
    ),
    SearchShape(
        "config-key",
        _match_config_key,
        "`{symbol}` config key: project_symbol(symbol_name=\"{symbol}\").{sidx}",
    ),
    SearchShape(
        "call-site",
        _match_call_site,
        "Callers of `{symbol}`: project_symbol_callers(symbol_name=\"{symbol}\").",
    ),
    SearchShape(
        "bare-identifier",
        _match_bare_identifier,
        "`{symbol}`: project_symbol(symbol_name=\"{symbol}\") for its "
        "definition, project_symbol_callers for callers.",
    ),
)


def _search_root(params: dict, tool_input: dict) -> Optional[str]:
    cwd = params.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        cwd = request_cwd.current()
    path = tool_input.get("path")
    if not isinstance(path, str) or not path:
        return cwd
    root = path if os.path.isabs(path) else os.path.join(cwd, path)
    if os.path.isfile(root):
        return os.path.dirname(root)
    return root if os.path.isdir(root) else cwd


_REPO_WALK_LEVELS = 8


def _settings_indexed_repo_root(search_root: str) -> Optional[str]:
    """Repo root whose index lives under the settings home
    (`project-rag/indexes/<repo-name, '-'->'_'>/root/graph.db`, the layout
    `symbol_knowledge.leg.index_graph_db` reads). Stats only: the walk stops at the
    first `.git` entry."""
    from coordinator_core._settings_home import settings_home

    try:
        indexes = settings_home() / "project-rag" / "indexes"
    except Exception:
        return None
    d = search_root
    for _ in range(_REPO_WALK_LEVELS):
        if os.path.exists(os.path.join(d, ".git")):
            slug = os.path.basename(d).replace("-", "_")
            if slug and os.path.isfile(indexes / slug / "root" / "graph.db"):
                return d
            return None
        parent = os.path.dirname(d)
        if not parent or parent == d:
            break
        d = parent
    return None


def _indexed_repo_root(search_root: str) -> Optional[str]:
    rag_dir = find_example_retrieval_repo_dir(search_root)
    if rag_dir and os.path.isfile(os.path.join(rag_dir, "graph.db")):
        return os.path.dirname(rag_dir)
    return _settings_indexed_repo_root(search_root)


_STRUCTURAL_INDEX = os.path.join(".structural-index", "symbols.ndjson")


def _structural_index_hint(indexed_root: str) -> str:
    """Names the offline symbol table when this repo has one; one stat."""
    if os.path.isfile(os.path.join(indexed_root, _STRUCTURAL_INDEX)):
        return " Offline: .structural-index/symbols.ndjson."
    return ""


def _claim_once(session_dir: Path, session_id: str, name: str) -> bool:
    sentinel = session_dir / name
    try:
        if sentinel.exists():
            return False
        if not ensure_session_dir(session_dir, session_id):
            return False
        sentinel.touch()
    except OSError:
        return False
    return True


def _count_grep_after_nudge(session_dir: Path, suffix: str) -> None:
    """Best-effort meter (concurrent Greps may undercount): bump the per-agent count of Greps
    made after the nudge fired. Never denies; any failure is silence. No in-repo reader of the
    count file yet (speculative: the DoE-side consumer is unnamed)."""
    try:
        counter = session_dir / (_GREP_AFTER_NUDGE_COUNT + suffix)
        try:
            current = int(counter.read_text().strip() or 0)
        except (OSError, ValueError):
            current = 0
        counter.write_text(str(current + 1))
    except OSError:
        pass


def _turn_budget_text(params: dict) -> str:
    """Turn-budget advisory; any failure is silence. A non-empty return is already recorded as delivered."""
    try:
        return nudge_em_turn_budget.advisory_text(params) or ""
    except Exception:
        return ""


def _prefire_deny(params: dict) -> Optional[dict]:
    """Pre-fire survey deny envelope, else None; any failure is None (fail open)."""
    try:
        return guard_em_prefire_survey.evaluate(params)
    except Exception:
        return None


def _grep_scope_deny(params: dict) -> Optional[dict]:
    """Grep scope deny envelope, else None; any failure is None (fail open)."""
    try:
        return guard_grep_tool_scope.evaluate(params)
    except Exception:
        return None


@register_op("hooks.preuse_search_dispatch")
def _handler(params: dict, repo_root=None) -> dict:
    params = payload_of(params)
    return run_phased("hooks.preuse_search_dispatch", params, _chain, told_unjudged)


def _chain(params: dict) -> dict:
    params = payload_of(params)
    if os.environ.get(_KILL_SWITCH) == "1":
        return no_advisory()
    tool_name = params.get("tool_name")
    if tool_name not in _SEARCH_TOOLS:
        return no_advisory()
    check_deadline("grep_tool_scope")
    with leg("grep_tool_scope"):
        scope_denied = _grep_scope_deny(params)
    if scope_denied:
        return scope_denied
    agent_id = params.get("agent_id")
    if tool_name == "Read" and isinstance(agent_id, str) and agent_id:
        return no_advisory()
    tool_input = params.get("tool_input")
    if not isinstance(tool_input, dict):
        return no_advisory()
    session_id = params.get("session_id")
    if not isinstance(session_id, str) or not session_id_is_real(session_id):
        return no_advisory()

    from coordinator_core import warp_live

    with warp_live.listing_scope():
        check_deadline("prefire_survey")
        with leg("prefire_survey"):
            denied = _prefire_deny(params)
        if denied:
            return denied

        check_deadline("turn_budget")
        with leg("turn_budget"):
            turn_text = _turn_budget_text(params)

    def _only_turn_text() -> dict:
        return context_only("PreToolUse", turn_text) if turn_text else no_advisory()

    if tool_name == "Read":
        return _only_turn_text()

    search_root = _search_root(params, tool_input)
    check_deadline("index_detect")
    with leg("index_detect"):
        indexed_root = _indexed_repo_root(search_root) if search_root else None
    if not indexed_root:
        return _only_turn_text()
    check_deadline("git_common_dir")
    with leg("git_common_dir"):
        common_dir = resolve_git_common_dir(indexed_root)
    if not common_dir:
        return _only_turn_text()
    session_dir = session_dir_for(Path(common_dir), session_id)

    suffix = ""
    if isinstance(agent_id, str) and agent_id:
        suffix = "." + _AGENT_ID_SAFE_RE.sub("_", agent_id)

    parts: List[str] = []
    check_deadline("sentinel_claim")
    with leg("sentinel_claim"):
        general_claimed = _claim_once(session_dir, session_id, _GENERAL_SENTINEL + suffix)
    if general_claimed:
        parts.append(_GENERAL_ADVICE)
    elif params.get("tool_name") == "Grep" and (session_dir / (_GENERAL_SENTINEL + suffix)).is_file():
        _count_grep_after_nudge(session_dir, suffix)

    pattern = tool_input.get("pattern")
    if params.get("tool_name") == "Grep" and isinstance(pattern, str):
        pattern = pattern.strip()
        for shape in SHAPES:
            symbol = shape.match(pattern)
            if symbol is None:
                continue
            check_deadline("sentinel_claim")
            with leg("sentinel_claim"):
                shape_claimed = _claim_once(
                    session_dir, session_id, f"example-retrieval-repo-shape-{shape.shape_id}{suffix}")
            if shape_claimed:
                parts.append(shape.advice.format(
                    symbol=symbol, sidx=_structural_index_hint(indexed_root)))
            break

    if turn_text:
        parts.append(turn_text)
    if not parts:
        return no_advisory()
    return context_only("PreToolUse", "\n".join(parts))
