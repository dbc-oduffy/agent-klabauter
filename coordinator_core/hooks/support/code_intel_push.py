"""The SubagentStart code-search duty, as the coordinator plugin's `push_text(include_nudge=False)` words it.

Its text must stay byte-equal to the plugin's `hooks/scripts/_example_retrieval_repo_guard.py`.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

_CODE_QUESTION_AGENTS = frozenset({
    "sizing-scout", "prior-art-checker", "premise-checker", "plan-author", "enricher",
    "repo-specialist", "research-specialist", "code-reviewer", "staff-eng",
    "research-scout", "research-synthesizer", "structured-synthesizer",
})
_CODE_INTEL_HINTS = (
    "serena", "lsp", "scip", "tree-sitter", "treesitter", "ctags", "sourcegraph",
    "ast-grep", "code-index", "codebase", "code-graph", "repomix",
)
_LEAD = "CODE INTELLIGENCE FIRST: YOU MUST CALL PROJECT-RAG BEFORE ANY GREP, GLOB OR FILE READ FOR A CODE QUESTION. "
_RAG_DUTY = (
    "ZERO PROJECT-RAG CALL ATTEMPTS IS FLAGGED AGAINST YOU IN THE RUN'S VERDICT; A FAILED CALL STILL COUNTS, SO REPORT IT AS A GAP AND CONTINUE."
)


def _is_code_question_agent(agent_type: Any) -> bool:
    if not isinstance(agent_type, str):
        return False
    name = agent_type.strip().rsplit(":", 1)[-1]
    return name in _CODE_QUESTION_AGENTS or (name.endswith("-reviewer") and len(name) > len("-reviewer"))


def _agent_file_cannot_reach_code_intel(agent_type: str, plugin_root: Path) -> bool:
    """True only when the agent file's `tools:` list holds no ToolSearch, LSP or project-rag tool."""
    try:
        name = agent_type.strip().rsplit(":", 1)[-1]
        if not name or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            return False
        path = plugin_root / "agents" / f"{name}.md"
        if not path.is_file():
            return False
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---"):
            return False
        match = re.search(r"^tools:[ \t]*(.*)$", text.split("\n---", 1)[0], re.MULTILINE)
        if not match:
            return False
        raw = match.group(1).strip()
        if raw.startswith("["):
            tools = json.loads(raw)
        elif raw:
            tools = [t.strip() for t in raw.split(",") if t.strip()]
        else:
            return False
        if not isinstance(tools, list):
            return False
        return not any(
            isinstance(t, str) and (t == "ToolSearch" or t == "LSP" or t.startswith("mcp__project-rag__"))
            for t in tools
        )
    except Exception:
        return False


# The plugin's rule: `example_retrieval_repo_detect` also demands an index file and does not stop at the git root or home.
def _rag_present(cwd: str) -> bool:
    if not cwd:
        return False
    try:
        here = Path(cwd)
        home = Path.home()
        for d in (here, *here.parents):
            if d == home:
                return False
            if (d / ".project-rag").is_dir():
                return True
            if (d / ".git").exists():
                return False
    except Exception:
        return False
    return False


# The plugin's rule: `ue_project_detection` does not climb to the repo root and matches `.uproject` in any case.
def _is_ue_repo(cwd: str) -> bool:
    try:
        from coordinator_core.ue_project_detection import declared_ue

        here = Path(cwd)
        root = next(
            (d for d in (here, *here.parents) if (d / ".git").exists() or (d / ".project-rag").is_dir()),
            here,
        )
        declared = declared_ue(root)
        if declared is not None:
            return declared
        with os.scandir(root) as it:
            return any(e.name.endswith(".uproject") and e.is_file() for e in it)
    except Exception:
        return False


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _mcp_names(doc: Any) -> list[str]:
    servers = doc.get("mcpServers") if isinstance(doc, dict) else None
    return [k for k in servers if isinstance(k, str)] if isinstance(servers, dict) else []


# The plugin's rule: `rag_use` reads fewer sources, lower-cases the names and drops their order.
def _install_names(cwd: str) -> list[str]:
    try:
        home = Path.home()
        names: list[str] = []
        root = Path(cwd) if cwd else None
        if root is not None:
            for d in (root, *root.parents):
                if (d / ".mcp.json").is_file():
                    names += _mcp_names(_read_json(d / ".mcp.json"))
                if (d / ".git").exists():
                    break
        user = _read_json(home / ".claude.json")
        names += _mcp_names(user)
        projects = user.get("projects") if isinstance(user, dict) else None
        if root is not None and isinstance(projects, dict):
            for key, val in projects.items():
                if isinstance(key, str) and Path(key) in (root, *root.parents):
                    names += _mcp_names(val)
        plugins = (_read_json(home / ".claude" / "settings.json") or {}).get("enabledPlugins")
        if isinstance(plugins, dict):
            names += [k.split("@")[0] for k, v in plugins.items() if v and isinstance(k, str)]
        gemini_cfg = home / ".gemini" / "config"
        names += _mcp_names(_read_json(gemini_cfg / "mcp_config.json"))
        agy_plugins = gemini_cfg / "plugins"
        if agy_plugins.is_dir():
            for p in sorted(agy_plugins.iterdir()):
                if p.is_dir() and not p.name.startswith("."):
                    names.append(p.name)
                    names += _mcp_names(_read_json(p / "mcp_config.json"))
        return names
    except Exception:
        return []


def _installed_code_intel_tools(cwd: str) -> list[str]:
    out: list[str] = []
    for n in _install_names(cwd):
        low = n.lower()
        if "project-rag" in low or "project_rag" in low or n in out:
            continue
        if any(h in low for h in _CODE_INTEL_HINTS):
            out.append(n)
    return out


def _ue_duty(cwd: str, plugin_root: Path) -> str:
    """The contract's UE provider duty with its cadence numbers filled in; "" when absent or malformed."""
    doc = _read_json(plugin_root / "contract" / "project-rag-gated-roles.json")
    providers = doc.get("providers") if isinstance(doc, dict) else None
    if not isinstance(providers, list):
        return ""
    ue = [p for p in providers if isinstance(p, dict) and p.get("tier") == "ue"]
    if not ue:
        return ""
    names = [n.lower() for n in _install_names(cwd)]
    provider = ue[0]
    for p in ue:
        detect = p.get("detect")
        if isinstance(detect, list) and any(
            isinstance(d, str) and d.lower() in n for d in detect for n in names
        ):
            provider = p
            break
    cad = provider.get("ue_cadence")
    text = provider.get("duty_text")
    if not (isinstance(text, str) and isinstance(cad, dict)):
        return ""
    window, minimum = cad.get("window_tool_calls"), cad.get("min_rag_calls")
    if not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in (window, minimum)):
        return ""
    return text.replace("{window_tool_calls}", str(window)).replace("{min_rag_calls}", str(minimum))


def code_intel_push(cwd: str, agent_type: str, effective_type: str, plugin_root: str | None) -> str:
    """The code-search duty for a starting subagent; "" when none applies or anything fails.

    `agent_type` (the raw payload value) decides whether this is a code-question agent;
    `effective_type` decides only the tools-list check on `<plugin_root>/agents/<name>.md`.
    """
    try:
        if not plugin_root:
            return ""
        root = Path(plugin_root)
        if effective_type and _agent_file_cannot_reach_code_intel(effective_type, root):
            return ""
        if not _is_code_question_agent(agent_type):
            return ""
        if _rag_present(cwd):
            duty = _ue_duty(cwd, root) if _is_ue_repo(cwd) else ""
            return _LEAD + (duty or _RAG_DUTY)
        tools = _installed_code_intel_tools(cwd)
        if not tools:
            return ""
        return (
            "CODE INTELLIGENCE FIRST: YOU MUST USE THESE TOOLS BEFORE ANY GREP, GLOB OR FILE READ FOR CODE: "
            f"{', '.join(tools)}. "
            "GREP IS FOR LITERAL TEXT ONLY."
        )
    except Exception:
        return ""
