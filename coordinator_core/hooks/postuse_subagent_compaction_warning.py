"""coordinator_core.hooks.postuse_subagent_compaction_warning —
PostToolUse warm-engine op.

Port of: coordinator-content-repo coordinator/hooks/scripts/postuse-subagent-compaction-warning.py.
Warns a subagent (payload carries `agent_id`) once per band when its own transcript-tail
context size nears the auto-compaction threshold, and appends an `ok` row to the WebSearch
spend ledger on every WebSearch call. Any failure returns no advisory. The answer is
unstamped, matching the script's.

Divergence from DoE: the compaction threshold inputs
(CLAUDE_CODE_AUTO_COMPACT_WINDOW, CLAUDE_AUTOCOMPACT_PCT_OVERRIDE) are read from
`payload["env"]`, then the `env` block of the user settings.json
(`payload["env"]["CLAUDE_CONFIG_DIR"]`, else `<CLAUDE_HOME>/.claude`, else `~/.claude`).
`os.environ` is never read for them: the engine's process env belongs to no session.
The executor context ceiling message is engine-only.

The marker path is identical to DoE's on purpose: while both copies are live, a
warning from either suppresses the other.

No module-level mutable state.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from coordinator_core._hook_envelope import no_advisory, payload_of
from coordinator_core._settings_home import settings_home
from coordinator_core.hooks._payload import field
from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit.executor_economy import CONTEXT_CEILING_TOKENS, ceiling_message
from coordinator_core.usage.agent_usage import agent_meta

# Writes warned-band marker files under settings home state, outside the tracked tree.
GENERATES = []

WARN_BANDS = (0.75, 0.90)
_TAIL_BYTES = 262144
_WINDOW_DEFAULT = 200000
_WINDOW_1M = 1000000
_BUFFER_TOKENS = 33000
_PCT_ENV = "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"
_WINDOW_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"

MESSAGE = (
    "Compaction near (~{pct}%, ~{tokens} tokens). Write your forward log now: "
    "decisions, files touched, what remains."
)


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    return None


def _env_blocks(payload: dict) -> tuple[dict, dict, dict]:
    """(payload env, settings.json env, settings.json), each {} when absent or malformed."""
    penv = payload.get("env")
    if not isinstance(penv, dict):
        penv = {}
    home = penv.get("CLAUDE_HOME")
    config_dir = penv.get("CLAUDE_CONFIG_DIR")
    if isinstance(config_dir, str) and config_dir:
        config = Path(config_dir)
    else:
        config = (Path(home) if isinstance(home, str) and home else Path.home()) / ".claude"
    try:
        settings = json.loads((config / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = None
    settings = settings if isinstance(settings, dict) else {}
    block = settings.get("env")
    return penv, block if isinstance(block, dict) else {}, settings


def _canonical_model(model: object) -> str:
    """The model id without a `[1m]`-style suffix or a trailing `-YYYYMMDD` / `@YYYYMMDD` date."""
    text = re.sub(r"\[[^\]]*\]$", "", str(model or "").strip().lower())
    return re.sub(r"[@-]\d{8}(-v\d+:\d+)?$", "", text)


def _model_window_setting(settings: dict, model: str | None) -> object:
    block = settings.get("modelSettings")
    key = _canonical_model(model)
    if not isinstance(block, dict) or not key:
        return None
    for name, entry in block.items():
        if isinstance(entry, dict) and _canonical_model(name) == key and "autoCompactWindow" in entry:
            return entry["autoCompactWindow"]
    return None


def _threshold_tokens(model_window: float, payload: dict, model: str | None = None) -> float:
    penv, senv, settings = _env_blocks(payload)

    def configured(name: str) -> float | None:
        value = _number(penv.get(name))
        return value if value is not None else _number(senv.get(name))

    window_setting = configured(_WINDOW_ENV)
    if window_setting is None:
        per_model = _model_window_setting(settings, model)
        if isinstance(per_model, str) and per_model.strip().lower() == "auto":
            window_setting = model_window
        else:
            window_setting = _number(per_model)
    if window_setting is None:
        window_setting = _number(settings.get("autoCompactWindow"))
    window = min(window_setting or model_window, model_window)
    budget = window - _BUFFER_TOKENS
    pct = configured(_PCT_ENV)
    if pct is not None:
        budget = min(budget, window * pct / 100.0)
    return budget


def _safe(value: str) -> str:
    return "".join(c for c in value if c.isalnum() or c in "-_")


def _context_tokens(transcript: Path) -> tuple[int | None, str | None]:
    """(tokens, model) from the last non-zero usage row in the transcript tail."""
    try:
        with transcript.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _TAIL_BYTES))
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None, None
    for line in reversed(lines):
        try:
            message = json.loads(line).get("message")
        except (ValueError, AttributeError):
            continue
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict):
            continue
        total = sum(
            v
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            if isinstance(v := usage.get(k), (int, float)) and not isinstance(v, bool)
        )
        if total > 1:
            model = message.get("model")
            return int(total), model if isinstance(model, str) else None
    return None, None


def _window(model: str | None, tokens: int) -> int:
    if (model and "1m" in model.lower()) or tokens > _WINDOW_DEFAULT:
        return _WINDOW_1M
    return _WINDOW_DEFAULT


def _reap_old_markers(directory: Path, max_age_s: float = 86400.0) -> None:
    cutoff = time.time() - max_age_s
    for entry in directory.iterdir():
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError:
            continue


def _write_marker(agent_id: str, band: str) -> bool:
    """Create the once-only marker; False when it already exists or cannot be written."""
    marker = settings_home() / "state" / "compaction-warned" / f"{_safe(agent_id)}.{band}"
    if marker.exists():
        return False
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        _reap_old_markers(marker.parent)
        marker.write_text("1", encoding="utf-8", newline="\n")
    except OSError:
        return False
    return True


def _ceiling_advisory(payload: dict, agent_id: str, transcript: str, tokens: int) -> str | None:
    """CEILING_MESSAGE once for a coordinator:executor at or past the absolute ceiling."""
    if tokens < CONTEXT_CEILING_TOKENS:
        return None
    meta = agent_meta(str(Path(transcript).parent), agent_id, transcript)
    if meta.get("agentType") != "coordinator:executor":
        return None
    if not _write_marker(agent_id, "ceiling"):
        return None
    return ceiling_message(tokens)


def _agent_transcript(parent: object, agent_id: str) -> str | None:
    """The subagent's own transcript under `<parent stem>/subagents/`; a subagent payload's
    `transcript_path` is the parent session's, so it is never read itself."""
    if not isinstance(parent, str) or not parent:
        return None
    root = Path(parent).with_suffix("") / "subagents"
    name = f"agent-{_safe(agent_id)}.jsonl"
    direct = root / name
    if direct.is_file():
        return str(direct)
    try:
        return next((str(p) for p in root.glob(f"*/*/{name}")), None)
    except OSError:
        return None


def _record_websearch(payload: dict) -> None:
    """Append one `ok` row to the WebSearch spend ledger; never raises."""
    try:
        session_id = payload.get("session_id")
        if payload.get("tool_name") != "WebSearch" or not isinstance(session_id, str) or not session_id:
            return
        row = {
            "v": 1,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": session_id,
            "agent_id": payload.get("agent_id"),
            "outcome": "ok",
            "cwd": payload.get("cwd"),
        }
        line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        path = settings_home() / "state" / "websearch-ledger.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        return


def _evaluate(payload: dict) -> str | None:
    agent_id = payload.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        return None
    transcript = payload.get("agent_transcript_path") or _agent_transcript(payload.get("transcript_path"), agent_id)
    if not isinstance(transcript, str):
        return None
    tokens, model = _context_tokens(Path(transcript))
    if tokens is None:
        return None
    ceiling = _ceiling_advisory(payload, agent_id, transcript, tokens)
    if ceiling:
        return ceiling
    threshold = _threshold_tokens(_window(model, tokens), payload, model)
    if not threshold or threshold <= 0:
        return None
    ratio = tokens / threshold
    band = max((i + 1 for i, edge in enumerate(WARN_BANDS) if ratio >= edge), default=0)
    if not band:
        return None
    if not _write_marker(agent_id, str(band)):
        return None
    return MESSAGE.format(pct=min(100, round(ratio * 100)), tokens=f"{tokens / 1000:.0f}k")


@register_op("hooks.postuse_subagent_compaction_warning")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    try:
        _record_websearch(payload)
        if not field(payload, "agent_id"):
            return no_advisory()
        text = _evaluate(payload)
    except Exception:
        return no_advisory()
    if not text:
        return no_advisory()
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}
