"""Worker usage (codex, muse, grok, agy, mistral, headless claude) read from the codex-usage ledger in ``scan_run`` shape.

Pure read of ``settings_home()/state/codex-usage/<parent_session_id>.jsonl``; no writes, no index, no subprocess.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Union

from coordinator_core._settings_home import settings_home
from coordinator_core.usage.agent_usage import UNKNOWN, _add, _zero, roll_up
from coordinator_core.usage.price_table import TOKEN_FIELDS, estimate_usd

LEDGER_RECORD = "coordinator_usage"
_Moment = Union[datetime, str, None]


def _moment(value: _Moment) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _in_window(stamp: _Moment, window: Optional[tuple]) -> bool:
    if not window:
        return True
    start, end = (_moment(window[0]), _moment(window[1])) if len(window) == 2 else (None, None)
    when = _moment(stamp)
    if when is None:
        return start is None and end is None
    return (start is None or when >= start) and (end is None or when <= end)


def _tokens(usage: Any) -> Optional[dict]:
    if not isinstance(usage, dict):
        return None
    out = {}
    for field in TOKEN_FIELDS:
        value = usage.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        out[field] = value
    return out


def _records(path: Path) -> Iterable[dict]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for line in text.splitlines():
        if LEDGER_RECORD not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") == LEDGER_RECORD and isinstance(record.get("payload"), dict):
            yield record


def ledger_path(parent_session_id: str, ledger_dir: Optional[Path] = None) -> Optional[Path]:
    """The session's host ledger file, or None when the id is unusable or no file exists."""
    if not parent_session_id or Path(parent_session_id).name != parent_session_id:
        return None
    base = Path(ledger_dir) if ledger_dir is not None else settings_home() / "state" / "codex-usage"
    path = base / f"{parent_session_id}.jsonl"
    return path if path.is_file() else None


def ledger_scan(
    parent_session_id: str,
    run_id: str,
    window: Optional[tuple] = None,
    exclude_providers: Iterable[str] = (),
    ledger_dir: Optional[Path] = None,
) -> Optional[dict]:
    """``{agents, by_model, by_role, run_total, unattributed_agents, unattributed_ids}`` for the run's ledger records, or None.

    Only records whose payload ``run_id`` equals ``run_id`` are counted, within the parent session and
    ``window`` (``(start, end)``, each a datetime, ISO string or None, bounding the record timestamp).
    A child session with only unkeyed records is left out of the figures and counted in
    ``unattributed_agents``. One agent per child session. Token fields are the writer's normalized
    counters (``input_tokens`` already excludes cache reads for codex and muse), so
    ``input_tokens + cache_read_input_tokens`` is the backend's total prompt. A request id seen twice
    counts once. Providers in ``exclude_providers`` are skipped (the Claude transcript scan already
    counts them). None when the ledger is missing or yields neither an agent nor an unattributed one;
    never raises."""
    try:
        path = ledger_path(parent_session_id, ledger_dir)
        if path is None:
            return None
        skip = frozenset(exclude_providers)
        agents: dict[str, dict[str, Any]] = {}
        models: dict[str, dict[str, int]] = {}
        seen: set = set()
        unkeyed: set = set()
        for record in _records(path):
            payload = record["payload"]
            child = payload.get("session_id")
            tokens = _tokens(payload.get("usage"))
            provider = payload.get("provider")
            if not isinstance(child, str) or not child or tokens is None or provider in skip:
                continue
            if not _in_window(record.get("timestamp"), window):
                continue
            owner = payload.get("run_id")
            if not isinstance(owner, str) or not owner:
                unkeyed.add(child)
                continue
            if owner != run_id:
                continue
            key = (child, payload.get("request_id"))
            if payload.get("request_id") is not None and key in seen:
                continue
            seen.add(key)
            model = payload.get("model") if isinstance(payload.get("model"), str) and payload.get("model") else None
            usage = {**tokens}
            ttl = payload["usage"].get("ttl_12h_tokens")
            if isinstance(ttl, int) and not isinstance(ttl, bool):
                usage["ttl_12h_tokens"] = payload["usage"]["ttl_12h_tokens"]
            detail = payload["usage"].get("cache_creation")
            if isinstance(detail, dict):
                usage["cache_creation"] = detail
            usd = estimate_usd(model, usage, None) if model else None
            row = agents.get(child)
            if row is None:
                row = agents[child] = {
                    "agent_id": child, "label": provider if isinstance(provider, str) and provider else UNKNOWN,
                    "model": None, "speed": None, **_zero(), "unpriced": False, "unpriced_tokens": 0,
                }
                models[child] = {}
            _add(row, tokens, usd)
            if usd is None:
                row["unpriced"] = True
                row["unpriced_tokens"] += sum(tokens.values())
            if model:
                models[child][model] = models[child].get(model, 0) + sum(tokens.values())
        unattributed = sorted(unkeyed - agents.keys())
        if not agents and not unattributed:
            return None
        for child, row in agents.items():
            row["model"] = max(models[child], key=models[child].__getitem__) if models[child] else UNKNOWN
            if row["unpriced"] and row["unpriced_tokens"] == row["total_tokens"]:
                row["usd"] = None
        rows = list(agents.values())
        return {"agents": rows, **roll_up(rows), "unattributed_agents": len(unattributed),
                "unattributed_ids": unattributed}
    except Exception:  # noqa: BLE001 - telemetry reader never raises; the caller records the reason
        return None
