"""PostToolUse / PostToolUseFailure on a code-index server's tools: gap banner when a lookup gives no data.

Port of the DoE plugin's `*_abort_banner` hook script and its two ledger leaves. A failed or empty
retrieval call gets one advisory; every call is recorded in the rag-call ledger. Never blocks.

Session facts (CLAUDE_CONFIG_DIR, CLAUDE_HOME, COORDINATOR_SETTINGS_HOME) come from the payload's
`env`, never os.environ: the engine's environment belongs to no session.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core._hook_envelope import context_only, no_advisory, payload_of
from coordinator_core._settings_home import classify_override, default_settings_home, settings_home
from coordinator_core.hooks._repo_root_walk import repo_root as walk_repo_root
from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit.plugin_review_overlay import _plugin_name, installed_plugin_roots
from coordinator_core.rag_servers import (
    INDEX_BUILDER,
    RAG_SERVER,
    SPLIT_SEARCH_CALLS,
    is_engine_reference,
    split_registered_tool,
)

# Writes only machine-local files outside the repo: <settings home>/state/rag-call-ledger.jsonl,
# <settings home>/state/corpus-first-ledger.jsonl and <claude home>/example-retrieval-repo-banner-timeouts.json.
GENERATES: list = []
GENERATES_EXTERNAL = True

METAHUMAN_SOURCE = "unreal_5.8_plugin"
_STANDDOWN_MARKER = "_abort_banner"
_OWN_PLUGIN = "coordinator"
_RAG_EVENTS = ("PostToolUse", "PostToolUseFailure")

_NON_RETRIEVAL = frozenset({
    "project_health", "project_staleness_check", "project_rag_instructions",
    "example_retrieval_repo_status", "project_index_status",
})
_SPLIT_NON_RETRIEVAL = frozenset({"status", "doc_check"})
SEMANTIC_CALLS = SPLIT_SEARCH_CALLS | {(RAG_SERVER, "project_semantic_search")}
_STRUCTURAL_MARKERS = ("symbol", "referencer", "caller", "reference", "type_hierarchy", "graph",
                       "trace", "dependenc", "scip", "lsp")
_SEMANTIC_WORDS = ("embed", "semantic")
_LIST_KEYS = frozenset({
    "results", "matches", "hits", "items", "symbols", "references", "referencers", "callers",
    "files", "chunks", "documents", "nodes", "edges", "examples", "modules", "rows",
})
_COUNT_KEYS = ("count", "total", "total_count", "result_count", "n_results")
_UE_WORDS = ("unreal", "metahuman", "engine", "ue_addon", "ue-addon")
_UE_TYPE_NAME = re.compile(r"\b[AUFEI][A-Z][a-z]{2,}[A-Za-z]*\b")

BANNER = (
    "EXAMPLE-RETRIEVAL-REPO GAP: example-retrieval-repo returned no data: {tool} {outcome}.\n"
    "Call: {call}\n"
    "Output: {output}\n"
    "This call counts as an attempt and does not end your task; the engine alone decides any abort. "
    "Cite this exact call and output in your report as a gap. For an Unreal Engine fact do not answer "
    "from memory or training data: retry once, use another example-retrieval-repo layer or tool, and mark the "
    "claim UNVERIFIED if none answers. (A MetaHuman lookup needs source={source}; a "
    "source=engine miss is a wrong-source error, retry with the right source.)"
)
ADVISORY = (
    "example-retrieval-repo semantic search is unavailable: {tool} {outcome} ({output}). This does NOT abort the "
    "task: use the structural lookups (project_symbol, project_referencers, project_symbol_callers, "
    "type hierarchy), Grep for literal text, and name the semantic-search gap in your report."
)
TIMEOUT_BANNER = (
    "TIMEOUT UNDER LOAD: example-retrieval-repo is up and loaded but {tool} timed out (stage: {stage}; source: {source}). "
    "This is NOT an outage and NOT warming. Back off {wait} and retry this exact call ONCE: "
    "Call: {call}\n"
    "Output: {output}\n"
    "If the retry also times out, cite the call and output in your report as a gap and continue "
    "with another example-retrieval-repo layer or tool; never answer an Unreal Engine fact from memory or training data."
)
MISS_ADVISORY = (
    "example-retrieval-repo returned no data for a non-Unreal lookup: {tool} {outcome} ({output}). This does NOT "
    "abort the task: retry the call once (pass repo=<the repo's registry key> if it was omitted), "
    "then Grep for literal text, and report the fallback to example-retrieval-repo as a gap."
)

_TIMEOUT_TTL_SECONDS = 600
_TIMEOUT_STATE_FILE = "example-retrieval-repo-banner-timeouts.json"

_LEDGER_REL = ("state", "rag-call-ledger.jsonl")
_CORPUS_LEDGER_REL = ("state", "corpus-first-ledger.jsonl")
_MAX_LEDGER_BYTES = 1_048_576
_CORPUS_DECLARATION = (".claude", "corpus-first.json")
_CORPUS_CALLS = SPLIT_SEARCH_CALLS | {
    (RAG_SERVER, tool) for tool in ("project_semantic_search", "project_rag_blended_query", "project_band_search")}
_DEFAULT_BAND_PARAMS = ("source", "bands")
_MAX_QUERY_CHARS = 200


def _env(payload: dict) -> dict:
    env = payload.get("env")
    return env if isinstance(env, dict) else {}


def _user_home(env: dict) -> Path:
    named = env.get("CLAUDE_HOME")
    return Path(named) if named else Path.home()


def _claude_home(env: dict) -> Path:
    config = env.get("CLAUDE_CONFIG_DIR")
    return Path(config) if config else _user_home(env) / ".claude"


def _settings_root(env: dict) -> Path:
    override = env.get("COORDINATOR_SETTINGS_HOME")
    if override:
        return classify_override(override)[0] or Path(override)
    if env.get("CLAUDE_HOME"):
        return default_settings_home(Path(env["CLAUDE_HOME"]))
    return settings_home()


def _short(value, limit: int = 400) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _response_text(response) -> str:
    """Flattened text of a tool response: a string, an MCP `content` list, or a dict."""
    if response is None:
        return ""
    if isinstance(response, str):
        return response
    if isinstance(response, list):
        return "\n".join(_response_text(r) for r in response)
    if isinstance(response, dict):
        if isinstance(response.get("content"), list):
            return "\n".join(_response_text(c) for c in response["content"])
        if isinstance(response.get("text"), str):
            return response["text"]
        return json.dumps(response, ensure_ascii=False, default=str)
    return str(response)


def _timeout_envelope(output) -> Optional[dict]:
    """The `verdict == "timeout"` envelope inside a tool response or failure text, else None."""
    text = _response_text(output).strip()
    candidates = [text]
    brace = text.find("{")
    if brace > 0:
        candidates.append(text[brace:])
    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            if parsed.get("verdict") == "timeout":
                return parsed
            for value in parsed.values():
                if isinstance(value, dict) and value.get("verdict") == "timeout":
                    return value
    return None


def _empty_value(value) -> bool:
    return value is None or value == "" or value == [] or value == {} or value == 0


def _is_empty(response) -> bool:
    """True when the response carries no retrieval data."""
    if isinstance(response, dict) and response.get("isError"):
        return True
    text = _response_text(response).strip()
    if not text or text in ("null", "[]", "{}"):
        return True
    try:
        parsed = json.loads(text)
    except ValueError:
        return False
    if isinstance(parsed, list):
        return not parsed
    if not isinstance(parsed, dict):
        return False
    if parsed.get("verdict") == "not_found" and "data" in parsed and _empty_value(parsed["data"]):
        return True
    if parsed.get("error") and not any(not _empty_value(parsed.get(k)) for k in _LIST_KEYS):
        return True
    lists = [parsed[k] for k in _LIST_KEYS if k in parsed]
    if lists:
        return all(_empty_value(v) for v in lists)
    counts = [parsed[k] for k in _COUNT_KEYS if isinstance(parsed.get(k), int)]
    return bool(counts) and all(c == 0 for c in counts)


def _input_source(tool_input) -> Optional[str]:
    if isinstance(tool_input, dict):
        for key in ("source", "sources"):
            value = tool_input.get(key)
            if isinstance(value, str):
                return value
            if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
                return ",".join(value)
    return None


def _is_metahuman_wrong_source(tool_input, response_text: str) -> bool:
    if _input_source(tool_input) == METAHUMAN_SOURCE:
        return False
    if "metahuman" in _short(tool_input, 4000).lower():
        return True
    return METAHUMAN_SOURCE in response_text


def _is_ue_miss(call: tuple[str, str], tool_input) -> bool:
    """True when the call targets Unreal Engine or MetaHuman content."""
    if call[1].startswith("project_engine_") or is_engine_reference(call, tool_input):
        return True
    parts: list[str] = []
    if isinstance(tool_input, dict):
        for key in ("source", "sources", "repo", "repos"):
            value = tool_input.get(key)
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, list):
                parts.extend(v for v in value if isinstance(v, str))
    scope = " ".join(parts).lower()
    if any(w in scope for w in _UE_WORDS):
        return True
    text = _short(tool_input, 4000)
    return "metahuman" in text.lower() or bool(_UE_TYPE_NAME.search(text))


def _is_semantic_only(call: tuple[str, str], output) -> bool:
    if call in SEMANTIC_CALLS:
        return True
    if call[1] == "relations" or any(m in call[1] for m in _STRUCTURAL_MARKERS):
        return False
    text = _response_text(output).lower()
    return any(w in text for w in _SEMANTIC_WORDS) and not any(m in text for m in _STRUCTURAL_MARKERS)


def _is_repeat_timeout(key: str, env: dict) -> bool:
    """Record this timeout; True when the same call already timed out within the TTL.

    Trap: the read-modify-write is not atomic; a lost update costs one extra retry message."""
    path = _claude_home(env) / _TIMEOUT_STATE_FILE
    now = time.time()
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(seen, dict):
            seen = {}
    except (OSError, ValueError):
        seen = {}
    seen = {k: t for k, t in seen.items() if isinstance(t, (int, float)) and now - t < _TIMEOUT_TTL_SECONDS}
    repeat = key in seen
    if repeat:
        del seen[key]
    else:
        seen[key] = now
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(seen), encoding="utf-8")
    except OSError:
        return False
    return repeat


def _timeout_text(tool_name: str, tool_input, envelope: dict, output) -> str:
    retry_after = envelope.get("retry_after")
    wait = (f"{retry_after:g} seconds" if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool)
            and retry_after > 0 else "a few seconds (no retry_after given; it is advisory)")
    source = envelope.get("backpressure_source") or _input_source(tool_input) or "unknown"
    return TIMEOUT_BANNER.format(
        tool=tool_name, stage=envelope.get("stalled_stage") or "unknown", source=source, wait=wait,
        call=f"{tool_name}({_short(tool_input)})", output=_short(output))


def _load_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _registers_banner(path: Path, foreign_only: bool) -> bool:
    """True when the hooks file registers an `*_abort_banner` hook on a post-tool event. With
    `foreign_only`, a registration naming this coordinator's own copy does not count."""
    data = _load_json(path)
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    for event in _RAG_EVENTS:
        groups = hooks.get(event)
        for group in groups if isinstance(groups, list) else []:
            entries = group.get("hooks") if isinstance(group, dict) else None
            for entry in entries if isinstance(entries, list) else [group]:
                text = json.dumps(entry)
                if _STANDDOWN_MARKER in text and not (foreign_only and _OWN_PLUGIN in text):
                    return True
    return False


def _other_banner_registered(cwd, env: dict) -> bool:
    """True when another plugin or a settings file already registers its own banner hook."""
    try:
        extra = [p for p in str(env.get("COORDINATOR_PLUGIN_ROOTS") or "").split(os.pathsep) if p.strip()]
        for root in installed_plugin_roots(_user_home(env) / ".claude", extra):
            if _plugin_name(root) != _OWN_PLUGIN and _registers_banner(root / "hooks" / "hooks.json", False):
                return True
    except Exception:  # noqa: BLE001 -- an unreadable plugin registry reads as "not registered"
        pass
    home = _claude_home(env)
    candidates = [home / "settings.json", home / "settings.local.json"]
    if isinstance(cwd, str) and cwd:
        start = Path(cwd)
        for d in (start, *start.parents):
            candidates += [d / ".claude" / "settings.json", d / ".claude" / "settings.local.json"]
    return any(_registers_banner(p, True) for p in candidates)


def _is_lookup(call: tuple[str, str]) -> bool:
    """False for a call whose empty answer is no missing data: health, freshness, instructions, and any build."""
    server, tool = call
    if server == RAG_SERVER:
        return tool not in _NON_RETRIEVAL
    return server != INDEX_BUILDER and tool not in _SPLIT_NON_RETRIEVAL


def _is_failure(payload: dict) -> bool:
    return payload.get("hook_event_name") == "PostToolUseFailure" or (
        "error" in payload and "tool_response" not in payload)


def _banner_for(payload: dict, call: tuple[str, str]) -> str:
    """The banner text for this payload, or "" when nothing should fire."""
    tool_name = payload["tool_name"]
    if not _is_lookup(call):
        return ""
    tool_input = payload.get("tool_input")
    if _is_failure(payload):
        output = payload.get("error")
        outcome = "FAILED"
    else:
        response = payload.get("tool_response")
        if not _is_empty(response) and _timeout_envelope(response) is None:
            return ""
        output = _response_text(response).strip() or "<empty result>"
        outcome = "returned an EMPTY result"
    if _is_metahuman_wrong_source(tool_input, _response_text(output)):
        return ""
    env = _env(payload)
    if _other_banner_registered(payload.get("cwd"), env):
        return ""
    shown = _short(output if output not in (None, "") else "<no output>")
    if _is_semantic_only(call, output):
        return ADVISORY.format(tool=tool_name, outcome=outcome, output=shown)
    envelope = _timeout_envelope(output)
    if envelope is not None and not _is_repeat_timeout(
            f"{tool_name}|{json.dumps(tool_input, sort_keys=True, default=str)}", env):
        return _timeout_text(tool_name, tool_input, envelope, output)
    if not _is_ue_miss(call, tool_input):
        return MISS_ADVISORY.format(tool=tool_name, outcome=outcome, output=shown)
    return BANNER.format(
        tool=tool_name, outcome=outcome, call=f"{tool_name}({_short(tool_input)})",
        output=shown, source=METAHUMAN_SOURCE)


def _ledger_outcome(payload: dict, call: tuple[str, str]) -> str:
    """`ok` for a successful call that returned data (any success of a non-retrieval tool), else `down`."""
    if _is_failure(payload):
        return "down"
    if not _is_lookup(call):
        return "ok"
    response = payload.get("tool_response")
    return "down" if _is_empty(response) or _timeout_envelope(response) is not None else "ok"


def _append_row(path: Path, row: dict) -> None:
    line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.stat().st_size > _MAX_LEDGER_BYTES:
            os.replace(path, path.with_name(path.name + ".old"))
    except OSError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record_ledger(payload: dict, call: tuple[str, str]) -> None:
    """Append this call to the rag-call ledger; the stand-down never silences it. Never raises."""
    try:
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return
        row = {"v": 1, "ts": _now(), "session_id": session_id, "agent_id": payload.get("agent_id"),
               "tool": payload["tool_name"], "outcome": _ledger_outcome(payload, call)}
        _append_row(_settings_root(_env(payload)).joinpath(*_LEDGER_REL), row)
    except Exception:  # noqa: BLE001 -- a ledger fault never touches the banner
        return


def _str_list(value, lower: bool = True) -> Optional[list]:
    if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
        return None
    items = [i.strip() for i in value if i.strip()]
    return [i.lower() for i in items] if lower else items


def _load_declaration(cwd: str) -> Optional[dict]:
    """The repo's validated corpus-first declaration as `{bands, band_params}`, else None."""
    root = walk_repo_root({"cwd": cwd})
    if root is None:
        return None
    raw = _load_json(Path(root).joinpath(*_CORPUS_DECLARATION))
    if not isinstance(raw, dict) or raw.get("v") != 1:
        return None
    bands = _str_list(raw.get("bands"))
    params = _str_list(raw.get("band_params", list(_DEFAULT_BAND_PARAMS)), lower=False)
    if not bands or params is None:
        return None
    if _str_list(raw.get("topic_terms", [])) is None or _str_list(raw.get("doc_hosts", [])) is None:
        return None
    if not all(isinstance(raw.get(k, ""), str) for k in ("remedy", "entry_point", "domain")):
        return None
    return {"bands": bands, "band_params": params or list(_DEFAULT_BAND_PARAMS)}


def _names_declared_band(decl: dict, tool_input: dict) -> bool:
    prefixes = tuple(decl["bands"])
    for param in decl["band_params"]:
        value = tool_input.get(param)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and any(p.strip().lower().startswith(prefixes) for p in item.split(",")):
                return True
    return False


def _provenance_bands(response) -> list:
    try:
        parsed = json.loads(_response_text(response))
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    found = parsed.get("bands_queried")
    if not isinstance(found, list):
        bands = parsed.get("bands")
        found = bands.get("searched") if isinstance(bands, dict) else None
    return [b for b in found if isinstance(b, str)] if isinstance(found, list) else []


def _record_corpus_first(payload: dict, call: tuple[str, str]) -> None:
    """Record a corpus query outcome when the payload's repo declares a corpus. Never raises."""
    try:
        session_id = payload.get("session_id")
        cwd = payload.get("cwd")
        if call not in _CORPUS_CALLS or not isinstance(session_id, str) or not session_id:
            return
        if not isinstance(cwd, str) or not cwd:
            return
        decl = _load_declaration(cwd)
        if decl is None:
            return
        tool_input = payload.get("tool_input")
        tool_input = tool_input if isinstance(tool_input, dict) else {}
        declared = _names_declared_band(decl, tool_input) or any(
            b.strip().lower().startswith(tuple(decl["bands"]))
            for b in _provenance_bands(payload.get("tool_response")))
        query = tool_input.get("query")
        row = {"v": 1, "ts": _now(), "session_id": session_id, "tool": call[1],
               "query": (query if isinstance(query, str) else "")[:_MAX_QUERY_CHARS],
               "declared_band": bool(declared), "empty": _ledger_outcome(payload, call) == "down"}
        _append_row(_settings_root(_env(payload)).joinpath(*_CORPUS_LEDGER_REL), row)
    except Exception:  # noqa: BLE001 -- a recorder fault never touches the banner
        return


@register_op("hooks.example_retrieval_repo_abort_banner")
def _handler(params: dict, repo_root=None) -> dict:
    try:
        payload = payload_of(params)
        call = split_registered_tool(payload.get("tool_name"))
        if call is None:
            return no_advisory()
        _record_ledger(payload, call)
        _record_corpus_first(payload, call)
        text = _banner_for(payload, call)
        if not text:
            return no_advisory()
        return context_only("PostToolUseFailure" if _is_failure(payload) else "PostToolUse", text)
    except Exception:  # noqa: BLE001 -- fail open: a banner that cannot be built is no banner
        return no_advisory()
