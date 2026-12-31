"""hooks.guard_corpus_first: point a lookup at the repo's declared corpus before the web.

Port of the coordinator plugin's `guard-corpus-first.py` and the `_corpus_first.py` declaration
reader (contract: the plugin's `coordinator/contract/corpus-first-declaration.md`). Guidance only,
never a denial. Silent unless the repo holding the payload cwd has `.claude/corpus-first.json`.

State: reads the session record `<settings home>/state/corpus-first-ledger.jsonl` (and its `.old`
rotation); rows are {v, ts, session_id, tool, query, declared_band, empty}. Appends one
{ts, guard_id, event, deny_text, cwd} line to `<repo>/.coordinator-local/hook-friction.jsonl`.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from coordinator_core._hook_envelope import no_advisory, payload_of
from coordinator_core.ipc import register_op
from coordinator_core.rag_servers import SPLIT_SEARCH_CALLS, split_tool

#: Empty: the friction log is untracked state, which the generator census does not cover.
GENERATES: list = []

_GUARD_ID = "guard-corpus-first"
_WEB_AGENT_TYPES = frozenset({"lean-web", "research-scout", "web-fetch"})
_CORPUS_TOOLS = frozenset(
    {"project_semantic_search", "project_rag_blended_query", "project_band_search"}
)
_QUERY_KEYS = ("query", "question", "q", "text")
_CLIP = 120
_DEFAULT_BAND_PARAMS = ("source", "bands")
_MIN_TOKEN_LEN = 4
_MIN_SHARED_TOKENS = 2
_STOPWORDS = frozenset(
    "about after also been from have into just like more most only other over some such than that "
    "their them then there these they this those very what when where which while will with would "
    "your docs doc documentation guide how does".split()
)
_WEB_TARGET_RE = re.compile(r"\bweb\b|WebSearch|WebFetch|https?://", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _repo_root(cwd: Any) -> Optional[Path]:
    if not isinstance(cwd, str) or not cwd:
        return None
    start = Path(cwd).resolve()
    for d in (start, *start.parents):
        if (d / ".git").exists():
            return d
    return None


def _str_list(value: Any, lower: bool = True) -> Optional[list]:
    if not isinstance(value, list):
        return None
    out = []
    for item in value:
        if not isinstance(item, str):
            return None
        item = item.strip()
        if item:
            out.append(item.lower() if lower else item)
    return out


def _load_declaration(root: Path) -> Optional[dict]:
    """The validated declaration of the repo at `root`, or None."""
    try:
        raw = json.loads((root / ".claude" / "corpus-first.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("v") != 1:
        return None
    bands = _str_list(raw.get("bands"))
    if not bands:
        return None
    params = _str_list(raw.get("band_params", list(_DEFAULT_BAND_PARAMS)), lower=False)
    topics = _str_list(raw.get("topic_terms", []))
    hosts = _str_list(raw.get("doc_hosts", []))
    if params is None or topics is None or hosts is None:
        return None
    text = {k: raw.get(k, "") for k in ("remedy", "entry_point", "domain")}
    if not all(isinstance(x, str) for x in text.values()):
        return None
    return {
        "bands": bands,
        "band_params": params or list(_DEFAULT_BAND_PARAMS),
        "topic_terms": topics,
        "doc_hosts": hosts,
        **text,
    }


def _is_declared_topic(decl: dict, text: str) -> bool:
    if not text:
        return False
    for term in decl["topic_terms"]:
        if re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", text, re.IGNORECASE):
            return True
    if decl["doc_hosts"]:
        for url in _URL_RE.findall(text):
            host = (urlparse(url).hostname or "").lower()
            if any(host == h or host.endswith("." + h) for h in decl["doc_hosts"]):
                return True
    return False


def _names_declared_band(decl: dict, tool_input: dict) -> bool:
    prefixes = tuple(decl["bands"])
    for param in decl["band_params"]:
        value = tool_input.get(param)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and any(
                part.strip().lower().startswith(prefixes) for part in item.split(",")
            ):
                return True
    return False


def _content_tokens(text: Any) -> set:
    if not isinstance(text, str):
        return set()
    return {
        t for t in _TOKEN_RE.findall(text.lower())
        if len(t) >= _MIN_TOKEN_LEN and t not in _STOPWORDS
    }


def _ledger_path(env: dict) -> Path:
    home = env.get("COORDINATOR_SETTINGS_HOME")
    base = Path(home) if home else Path.home() / ".agent-coordinator-settings"
    return base / "state" / "corpus-first-ledger.jsonl"


def _empty_declared_query_for(path: Path, session_id: Any, text: str) -> bool:
    """True when this session recorded an empty declared-band query sharing content tokens."""
    want = _content_tokens(text)
    if not isinstance(session_id, str) or not session_id or not want:
        return False
    for p in (path.with_name(path.name + ".old"), path):
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("session_id") != session_id:
                continue
            if row.get("declared_band") is not True or row.get("empty") is not True:
                continue
            have = _content_tokens(row.get("query"))
            need = min(_MIN_SHARED_TOKENS, len(want), len(have))
            if need > 0 and len(want & have) >= need:
                return True
    return False


def _strings(value: Any, depth: int = 0) -> list:
    if depth > 4:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v, depth + 1)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v, depth + 1)]
    return []


def _corpus_tool(tool_name: str) -> bool:
    if split_tool(tool_name) in SPLIT_SEARCH_CALLS:
        return True
    parts = tool_name.split("__")
    return (
        len(parts) >= 3
        and parts[0] == "mcp"
        and parts[-1] in _CORPUS_TOOLS
        and any("project-rag" in p or "project_rag" in p for p in parts[1:-1])
    )


def _web_text(tool_name: str, tool_input: dict) -> Optional[str]:
    """The text a web-bound call looks up, or None when this call is not web retrieval."""
    if tool_name == "WebSearch":
        return " ".join(_strings(tool_input.get("query")))
    if tool_name == "WebFetch":
        return " ".join(_strings([tool_input.get("url"), tool_input.get("prompt")]))
    if tool_name == "Agent":
        agent = tool_input.get("subagent_type")
        if isinstance(agent, str) and agent.strip().split(":")[-1] in _WEB_AGENT_TYPES:
            return " ".join(_strings(tool_input.get("prompt")))
        return None
    if tool_name == "Workflow":
        name = tool_input.get("name") or tool_input.get("workflow") or ""
        if not isinstance(name, str) or not name.lower().endswith("research"):
            return None
        text = " ".join(_strings(tool_input.get("args")))
        return text if _WEB_TARGET_RE.search(text) else None
    return None


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _CLIP else text[: _CLIP - 3] + "..."


def _decide(payload: dict, root: Path, decl: dict, tool_name: str, tool_input: dict) -> Optional[str]:
    if _corpus_tool(tool_name):
        query = next(
            (tool_input[k] for k in _QUERY_KEYS if isinstance(tool_input.get(k), str)), ""
        )
        if not _is_declared_topic(decl, query) or _names_declared_band(decl, tool_input):
            return None
        return "CORPUS-FIRST: " + _clip(decl["remedy"])
    text = _web_text(tool_name, tool_input)
    if not text or not _is_declared_topic(decl, text):
        return None
    env = payload.get("env")
    ledger = _ledger_path(env if isinstance(env, dict) else {})
    if _empty_declared_query_for(ledger, payload.get("session_id"), text):
        return None
    return (
        "CORPUS-FIRST: search "
        + _clip(decl["entry_point"])
        + " first; an empty result on this topic ends this guidance."
    )


def _record_friction(root: Path, cwd: str, text: str) -> None:
    try:
        path = root / ".coordinator-local" / "hook-friction.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "guard_id": _GUARD_ID,
            "event": "PreToolUse",
            "deny_text": text,
            "cwd": cwd,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _evaluate(payload: dict) -> dict:
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return no_advisory()
    if tool_name not in ("WebSearch", "WebFetch", "Agent", "Workflow") and not _corpus_tool(tool_name):
        return no_advisory()
    root = _repo_root(payload.get("cwd"))
    decl = _load_declaration(root) if root else None
    if decl is None:
        return no_advisory()
    text = _decide(payload, root, decl, tool_name, tool_input)
    if not text:
        return no_advisory()
    _record_friction(root, payload["cwd"], text)
    # Built by hand: context_only() would add a stamp the script's text does not carry.
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text.strip()}}


@register_op("hooks.guard_corpus_first")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    try:
        return _evaluate(payload)
    except Exception:
        return no_advisory()
