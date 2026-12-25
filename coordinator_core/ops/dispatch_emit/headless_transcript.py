"""Read worker evidence from a repository-local headless workflow fire."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import stat
from coordinator_core.rag_servers import (
    RAG_SERVER, SERVERS, SPELLING_PATTERN, SPLIT_SERVERS, STRUCTURAL_CALLS, is_engine_reference, split_tool)
from coordinator_core.session import record_homes
from coordinator_core.session_hub_path import hub_for_common

from coordinator_core.usage.agent_usage import _failure_kind, _is_grep_call, _names_engine_band


_FIRE_ID = re.compile(r"[0-9a-f]{32}")
_REQUEST_ID = re.compile(r"[0-9]+")
_REGISTRY_ENTRIES = 512
_RECORD_BYTES = 128 * 1024
_REGISTRY_BYTES = 4 * 1024**2
_OWNERS = "owners"
_OWNER_ENTRY_BYTES = 4 * 1024
EXPLICIT = "explicit"
STAGE_BINDING = "stage_binding"
UNIQUE_RECORD = "unique_record"
_WORKER_LIMIT = 64
_FILE_BYTES = 2 * 1024**2
_FIRE_BYTES = 8 * 1024**2
_VIBE_EVENTS = frozenset({"effect", "message", "notice", "reasoning"})
_VIBE_RAG_TOOL = re.compile(r"mcp_project_rag\.(project_[a-zA-Z0-9_]+)")
_VIBE_SPLIT_GROUPS = {f"mcp_{server.replace('-', '_')}": server for server in SPLIT_SERVERS}
_CODEX_TOOL_ITEMS = frozenset({
    "command_execution", "file_change", "mcp_tool_call", "dynamic_tool_call", "web_search",
    "collab_tool_call", "image_view", "image_generation",
})
_CODEX_OTHER_ITEMS = frozenset({"agent_message", "reasoning", "todo_list", "error", "tool_call"})


class _Unreadable(ValueError):
    pass


@dataclass(frozen=True)
class HeadlessEvidence:
    """Matched fire, its worker rows, and any run-level uncertainty."""

    fire_id: str | None = None
    backend: str | None = None
    rows: tuple[dict, ...] = ()
    reason: str | None = None
    binding: str | None = None


class _ReadBudget:
    def __init__(self, remaining: int):
        self.remaining = remaining

    def read(self, path: Path, limit: int) -> bytes:
        """Bytes of `path` within `limit`. A file that changes during the read is re-read exactly once, then refused."""
        raw = self._read_once(path, limit)
        if raw is None:
            raw = self._read_once(path, limit)
        if raw is None:
            raise _Unreadable(f"{path.name} changed during the read")
        return raw

    def _read_once(self, path: Path, limit: int) -> bytes | None:
        """The bytes read, or None when the file changed under the read (the byte budget is restored)."""
        if path.resolve(strict=True) != path:
            raise _Unreadable(f"unsafe {path.name} path")
        expected = path.stat()
        if not stat.S_ISREG(expected.st_mode):
            raise _Unreadable(f"{path.name} is not a regular file")
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if not os.path.samestat(expected, before):
                raise _Unreadable(f"{path.name} changed before the read")
            if before.st_size > limit or before.st_size > self.remaining:
                raise _Unreadable(f"{path.name} exceeds the evidence byte bound")
            raw = stream.read(before.st_size)
            self.remaining -= len(raw)
            after = os.fstat(stream.fileno())
        if (len(raw) != before.st_size or not os.path.samestat(before, after)
                or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
            self.remaining += len(raw)
            return None
        return raw


def _object(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise _Unreadable("malformed JSON evidence") from exc
    if not isinstance(value, dict):
        raise _Unreadable("JSON evidence is not an object")
    return value


def _events(raw: bytes):
    if not raw.endswith(b"\n"):
        raise _Unreadable("missing or incomplete JSONL evidence")
    return map(_object, raw.splitlines())


def _epoch(value: object) -> float | None:
    if type(value) in (int, float) and math.isfinite(value):
        return value
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            return stamp.timestamp() if stamp.tzinfo is not None else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _stage_hint(registry: Path, run_id: str) -> tuple[str | None, float | None]:
    """`(fire id, epoch the run's current generation began)` from the run's stage record; `(None, None)` if unbound."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id) or ".." in run_id:
        return None, None
    repo = registry.parents[2]
    for base in (Path(record_homes.home_dir(str(repo), "warp")), repo / "scratch" / "warp"):
        try:
            data = _object(_ReadBudget(_RECORD_BYTES).read(base / run_id / "run-stage.json", _RECORD_BYTES))
        except (OSError, _Unreadable):
            continue
        hint = data.get("fire_id")
        if isinstance(hint, str) and _FIRE_ID.fullmatch(hint):
            return hint, _epoch(data.get("wall_started_at")) or _epoch(data.get("started_at"))
    return None, None


def _owner_runs(registry: Path, budget: _ReadBudget) -> dict[str, str]:
    """fire id -> run id from the owner-index entries: small metadata files that only nominate candidates.

    An entry never binds a fire; it lets the scan skip a record another run owns and recognise an unreadable one as
    this run's. Bounded by the registry entry count and the shared byte budget; unreadable entries are ignored."""
    found: dict[str, str] = {}
    seen = 0
    try:
        with os.scandir(registry / _OWNERS) as sessions:
            tops = [entry.path for entry in sessions if entry.is_dir(follow_symlinks=False)]
        for top in tops:
            with os.scandir(top) as generations:
                lanes = [entry.path for entry in generations if entry.is_dir(follow_symlinks=False)]
            for lane in lanes:
                with os.scandir(lane) as files:
                    for entry in files:
                        seen += 1
                        if seen > _REGISTRY_ENTRIES:
                            return found
                        if not _FIRE_ID.fullmatch(entry.name):
                            continue
                        try:
                            named = _object(budget.read(Path(entry.path), _OWNER_ENTRY_BYTES)).get("run_id")
                        except (OSError, _Unreadable):
                            continue
                        if isinstance(named, str) and named:
                            found[entry.name] = named
    except OSError:
        pass
    return found


def _find_fire(registry: Path, run_id: str, fire_id: str | None) -> tuple[str, dict, str]:
    """`(fire_id, record, binding)` of the one fire that owns `run_id`; refuses rather than guesses.

    `binding` is EXPLICIT for a named fire, STAGE_BINDING when the run stage record names a fire whose record names
    the run (authoritative, so no registry scan), else UNIQUE_RECORD for the only matching record. Two readable
    matches are ambiguous; one readable match beside a same-run record that cannot be read is unproven, never
    selected. Candidates are chosen from owner-index metadata and the file name alone: a record the index gives to
    another run is never opened, nor is an unindexed one once an indexed candidate matched. Only when no indexed
    candidate matched are unindexed in-cap records read (legacy registries without owner entries)."""
    budget = _ReadBudget(_REGISTRY_BYTES)
    if fire_id is not None:
        if not isinstance(fire_id, str) or not _FIRE_ID.fullmatch(fire_id):
            raise _Unreadable("invalid headless fire ID")
        record = _object(budget.read(registry / f"{fire_id}.json", _RECORD_BYTES))
        if record.get("run_id") != run_id:
            raise _Unreadable("headless fire does not name the requested run")
        return fire_id, record, EXPLICIT
    hint, generation_start = _stage_hint(registry, run_id)
    if hint is not None:
        try:
            record = _object(budget.read(registry / f"{hint}.json", _RECORD_BYTES))
        except (OSError, _Unreadable) as exc:
            raise _Unreadable(f"no matching headless fire (the run stage's bound fire {hint[:8]} is unreadable: {exc})")
        if record.get("run_id") == run_id:
            born = _epoch(record.get("started_at"))
            if generation_start is not None and (born is None or born < generation_start):
                raise _Unreadable(
                    f"no matching headless fire (the run stage's bound fire {hint[:8]} predates this run generation)")
            return hint, record, STAGE_BINDING
    owners = _owner_runs(registry, budget)
    matches = []
    unattributed = same_run_unread = 0
    hinted: list[Path] = []
    unhinted: list[Path] = []
    with os.scandir(registry) as entries:
        for count, entry in enumerate(entries, start=1):
            if count > _REGISTRY_ENTRIES:
                raise _Unreadable("headless fire registry entry bound reached")
            path = registry / entry.name
            if path.suffix != ".json" or not _FIRE_ID.fullmatch(path.stem):
                continue
            named = owners.get(path.stem)
            if named is None:
                unhinted.append(path)
            elif named == run_id:
                hinted.append(path)

    def consider(path: Path, same_run: bool) -> None:
        nonlocal unattributed, same_run_unread
        try:
            size = path.stat().st_size
        except OSError:
            size = None
        if size is None or size > _RECORD_BYTES:
            if same_run:
                same_run_unread += 1
            else:
                unattributed += 1
            return
        if size > budget.remaining:
            raise _Unreadable(f"{path.name} exceeds the evidence byte bound")
        try:
            record = _object(budget.read(path, _RECORD_BYTES))
        except (OSError, _Unreadable):
            if same_run:
                same_run_unread += 1
            else:
                unattributed += 1
            return
        if record.get("run_id") == run_id:
            matches.append((path.stem, record))

    for path in hinted:
        consider(path, True)
    if not matches:
        for path in unhinted:
            consider(path, False)
    else:
        unattributed = len(unhinted)
    if len(matches) > 1:
        raise _Unreadable("multiple matching headless fires")
    if matches and same_run_unread:
        raise _Unreadable(
            f"headless fire ownership unproven: {same_run_unread} same-run registry record(s) could not be read")
    if not matches:
        note = f" ({unattributed} registry record(s) could not be attributed)" if unattributed else ""
        note += f" ({same_run_unread} same-run registry record(s) could not be read)" if same_run_unread else ""
        raise _Unreadable(f"no matching headless fire{note}")
    return (*matches[0], UNIQUE_RECORD)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _roster(events, fire_id: str) -> list[dict]:
    starts: Counter = Counter()
    completes: Counter = Counter()
    workers: dict[str, dict] = {}
    for event in events:
        if event.get("type") == "event" and event.get("event") == "agent-start":
            starts[_text(event.get("label")), _text(event.get("phase"))] += 1
            if starts.total() > _WORKER_LIMIT:
                raise _Unreadable("headless worker bound reached")
        elif event.get("type") == "event" and event.get("event") == "agent-complete":
            completes[_text(event.get("label")), _text(event.get("phase"))] += 1
        elif event.get("type") == "agent":
            worker_id, options = event.get("id"), event.get("options")
            if not isinstance(worker_id, str) or not _REQUEST_ID.fullmatch(worker_id):
                raise _Unreadable("invalid headless worker request ID")
            if worker_id in workers or not isinstance(options, dict):
                raise _Unreadable("ambiguous headless worker request")
            workers[worker_id] = dict(
                agent_id=f"{fire_id}:{worker_id}", request_id=worker_id, label=_text(options.get("label")),
                phase=_text(options.get("phase")), agent_type=_text(options.get("agentType")),
                rag_calls=None, tool_calls=None, tool_evidence_complete=False,
            )
            if len(workers) > _WORKER_LIMIT:
                raise _Unreadable("headless worker bound reached")
    counts = Counter((row["label"], row["phase"]) for row in workers.values())
    for row in workers.values():
        key = row["label"], row["phase"]
        if counts[key] != starts[key] or not all(key) or row["agent_type"] is None:
            row["reason"] = "headless worker identity, phase or role is incomplete"
        elif completes[key] != starts[key]:
            row["reason"] = _COMPLETION_UNVERIFIED
    rows = list(workers.values())
    for (label, phase), count in (starts - counts).items():
        for _ in range(count):
            rows.append(dict(agent_id=None, request_id=None, label=label, phase=phase, agent_type=None,
                             rag_calls=None, tool_calls=None, tool_evidence_complete=False,
                             reason="headless start has no matching request"))
    return rows


def _record(items: dict, key: str, value: dict) -> None:
    if key in items and items[key] != value:
        raise _Unreadable("conflicting headless tool attempt records")
    items[key] = value


_COMPLETION_UNVERIFIED = "headless worker completion is unverified"


def _journal_events(raw: bytes) -> list[dict]:
    """The journal's events; a trailing line with no newline (a fire still writing) is dropped, never read as complete."""
    cut = raw.rfind(b"\n")
    return [_object(line) for line in raw[:cut + 1].splitlines()] if cut >= 0 else []


def _is_engine_call(call: tuple[str, str], arguments: object) -> bool:
    """True for a call only the Unreal corpus answers; a repo tool's own engine band is judged by its caller."""
    server, tool = call
    if server == RAG_SERVER:
        return tool.startswith("project_engine_") or tool == "project_cpp_symbol"
    return is_engine_reference(call, arguments)


def _codex_partial(raw: bytes) -> dict | None:
    """Lower-bound usage of an unfinished Codex worker: its completed, error-free code-index calls; None when there are none.

    Unparseable lines (a half-written tail) are skipped. A count above zero proves use; zero proves nothing."""
    done: dict[str, tuple[tuple[str, str], dict]] = {}
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if (isinstance(event, dict) and event.get("type") == "item.completed" and isinstance(item, dict)
                and item.get("type") == "mcp_tool_call" and item.get("server") in SERVERS
                and item.get("status") == "completed" and _text(item.get("id"))):
            result = item.get("result")
            if isinstance(result, dict) and not (result.get("isError") or result.get("is_error")) and not item.get("error"):
                done[item["id"]] = ((item["server"], _text(item.get("tool")) or ""), item.get("arguments") or {})
    if not done:
        return None
    return dict(rag_calls=len(done), rag_failed=0, rag_errors=0, rag_timeouts=0, rag_refused=0, grep_calls=0,
                ue_calls=sum(_is_engine_call(call, arguments) for call, arguments in done.values()),
                structural_calls=sum(call in STRUCTURAL_CALLS for call, _ in done.values()),
                final_text=None, partial=True)


def _usage(attempts: dict, rag: dict, evidence: list[dict], grep_calls: int, final_text: str | None) -> dict:
    rag_positions = [position for position, key in enumerate(attempts) if key in rag]
    failures = Counter(failure for _, _, failure in rag.values() if failure is not None)
    failed = failures.total()
    return dict(
        tool_calls=len(attempts), grep_calls=grep_calls, rag_calls=len(rag), rag_failed=failed, rag_errors=failed,
        rag_timeouts=failures["timeout"], rag_refused=failures["refused"],
        rag_positions=rag_positions, final_text=final_text,
        ue_calls=sum(
            _is_engine_call(call, arguments) or _names_engine_band(arguments) for call, arguments, _ in rag.values()
        ),
        structural_calls=sum(call in STRUCTURAL_CALLS for call, _, _ in rag.values()),
        rag_evidence=tuple(
            {"tool": call[1], "arguments": arguments}
            for call, arguments, failure in rag.values() if failure is None
        ),
        tool_evidence=tuple(evidence), tool_evidence_complete=True,
    )


def _codex(events) -> dict:
    """Usage for one Codex transcript; item types outside the known sets are counted in `skipped_item_types`, never counted as tool calls."""
    starts, terminals, attempts, rag = {}, {}, {}, {}
    evidence = []
    skipped: Counter = Counter()
    last_type = final_text = None
    turn_started = False
    for event in events:
        last_type = _text(event.get("type"))
        if last_type == "turn.started":
            turn_started = True
        if last_type in {"thread.started", "turn.started", "turn.completed"}:
            continue
        if last_type not in {"item.started", "item.updated", "item.completed"}:
            raise _Unreadable("unsupported Codex transcript event")
        item = event.get("item")
        if not isinstance(item, dict):
            raise _Unreadable("malformed Codex item")
        kind, key = _text(item.get("type")), _text(item.get("id"))
        if not kind:
            raise _Unreadable("malformed Codex item")
        if kind not in _CODEX_OTHER_ITEMS and kind not in _CODEX_TOOL_ITEMS:
            skipped[kind] += 1
            continue
        if not key:
            raise _Unreadable("Codex item is missing its ID")
        if kind == "agent_message" and last_type == "item.completed":
            final_text = _text(item.get("text")) or final_text
        if kind in _CODEX_OTHER_ITEMS:
            continue
        if attempts.setdefault(key, kind) != kind:
            raise _Unreadable("conflicting Codex tool item types")
        if last_type == "item.started":
            _record(starts, key, item)
        elif last_type == "item.completed":
            _record(terminals, key, item)
    if not turn_started or last_type != "turn.completed" or attempts.keys() != terminals.keys():
        raise _Unreadable("Codex tool or turn completion is unverified")
    for key, item in terminals.items():
        if item.get("type") != "mcp_tool_call":
            continue
        start = starts.get(key)
        fields = ("server", "tool", "arguments")
        if (start is None or start.get("status") != "in_progress"
                or any(start.get(field) != item.get(field) for field in fields)):
            raise _Unreadable("Codex MCP terminal item has no matching start")
        server, tool, arguments = (item.get(field) for field in fields)
        status = item.get("status")
        if not _text(server) or not _text(tool) or not isinstance(arguments, dict):
            raise _Unreadable("malformed Codex MCP tool identity or arguments")
        if status not in ("completed", "failed"):
            raise _Unreadable("unsupported Codex MCP terminal status")
        result = item.get("result")
        if status == "completed" and not isinstance(result, dict):
            raise _Unreadable("Codex completed MCP result is missing")
        error = item.get("error")
        if status == "completed" and (result.get("isError") or result.get("is_error")):
            error = error or result.get("content") or "MCP error"
        failure = _failure_kind(error) if status == "failed" or error else None
        if failure is None:
            evidence.append({"tool": tool, "arguments": arguments})
        if server in SERVERS:
            rag[key] = ((server, tool), arguments, failure)
    grep_calls = sum(
        _is_grep_call("Bash", _text(item.get("command"))) for item in terminals.values()
        if item.get("type") == "command_execution"
    )
    usage = _usage(attempts, rag, evidence, grep_calls, final_text)
    if skipped:
        usage["skipped_item_types"] = dict(skipped)
    return usage


_ROLLOUT_BYTES = 64 * 1024**2
_ROLLOUT_RAG_CALL = re.compile(rf"tools\.(mcp__(?:{SPELLING_PATTERN})__\w+)\s*\(")
_ROLLOUT_RAG_NAME = re.compile(rf"mcp__(?:{SPELLING_PATTERN})__\w+")
_ROLLOUT_FAILED = ('"iserror":true', '"is_error":true', '"status":"rejected"', '"status":"failed"')
_ROLLOUT_CALLS = {"function_call": "function_call_output", "custom_tool_call": "custom_tool_call_output"}


def _rollout_output_failed(output: object) -> str | None:
    """The `_failure_kind` of a rollout tool output that records an error, else None."""
    text = " ".join(str(b.get("text", "")) for b in output if isinstance(b, dict)) if isinstance(output, list) else str(output or "")
    squeezed = text.lower().replace("\\", "").replace(" ", "")
    return _failure_kind(text) if any(marker in squeezed for marker in _ROLLOUT_FAILED) else None


def _rollout_events(raw: bytes, session_id: str) -> list[dict]:
    """The rollout's JSONL events; `_Unreadable` unless the first is `session_meta` for `session_id`."""
    events = [_object(line) for line in raw.splitlines() if line.strip()]
    meta = events[0].get("payload") if events and events[0].get("type") == "session_meta" else None
    if not isinstance(meta, dict) or meta.get("id") != session_id:
        raise _Unreadable("Codex rollout does not open with its own session record")
    return events


def read_codex_rollout(path: Path, session_id: str) -> tuple[dict | None, str | None]:
    """`(worker row, None)` of one Codex rollout transcript (`rollout-*-<session_id>.jsonl`), else `(None, reason)`.

    Counts the code-index calls the rollout records (`tools.mcp__<server>__*` in an exec call, or an
    `mcp__<server>__*` function call). A rollout that cannot be read whole is unknown, never zero calls.
    """
    try:
        raw = _ReadBudget(_ROLLOUT_BYTES).read(path.resolve(strict=True), _ROLLOUT_BYTES)
        events = _rollout_events(raw, session_id)
        meta = events[0]["payload"]
        calls: list[tuple[str, str, int, str]] = []
        outputs: dict[str, str | None] = {}
        final_text = None
        for event in events[1:]:
            payload = event.get("payload")
            if event.get("type") != "response_item" or not isinstance(payload, dict):
                continue
            kind, call_id = payload.get("type"), _text(payload.get("call_id")) or ""
            if kind in _ROLLOUT_CALLS:
                tools = ([m.group(1) for m in _ROLLOUT_RAG_CALL.finditer(str(payload.get("input") or ""))]
                         if kind == "custom_tool_call" else
                         [m.group() for m in [_ROLLOUT_RAG_NAME.fullmatch(str(payload.get("name") or ""))] if m])
                calls.append((kind, call_id, len(calls), "\0".join(tools)))
            elif kind in _ROLLOUT_CALLS.values() and call_id:
                outputs[call_id] = _rollout_output_failed(payload.get("output"))
            elif kind == "message" and payload.get("role") == "assistant" and isinstance(payload.get("content"), list):
                final_text = "\n".join(b["text"] for b in payload["content"] if isinstance(b, dict)
                                       and isinstance(b.get("text"), str)) or final_text
    except (OSError, _Unreadable) as exc:
        return None, f"Codex rollout unreadable: {exc}"
    attempts, rag = {}, {}
    for kind, call_id, ordinal, joined in calls:
        key = call_id or f"call-{ordinal}"
        tools = joined.split("\0") if joined else []
        if not tools:
            attempts[key] = kind
        for index, tool in enumerate(tools):
            attempts[f"{key}#{index}"] = kind
            rag[f"{key}#{index}"] = (split_tool(tool), {}, outputs.get(call_id))
    source = meta.get("source")
    spawn = ((source.get("subagent") or {}).get("thread_spawn") or {}) if isinstance(source, dict) else {}
    row = dict(
        agent_id=session_id, request_id=None, phase=None,
        label=_text(spawn.get("agent_nickname")) or _text(meta.get("agent_nickname")) or "codex",
        agent_type=_text(spawn.get("agent_role")), **_usage(attempts, rag, [], 0, final_text),
    )
    return row, None


def _claude_events(raw: bytes) -> list[dict]:
    """A Claude worker's events: a stream-json file (one event per line), or one JSON document (an event list or one envelope)."""
    try:
        whole = json.loads(raw)
    except (ValueError, RecursionError):
        return list(_events(raw))
    if isinstance(whole, dict):
        return [whole]
    if isinstance(whole, list) and all(isinstance(event, dict) for event in whole):
        return whole
    raise _Unreadable("malformed Claude transcript")


def _claude(events: list[dict]) -> dict:
    """Usage of one Claude headless worker from its `assistant` tool_use and `user` tool_result events.

    A transcript with no assistant event (a bare `result` envelope) or no closing `result` event, or a tool_use with no
    tool_result, is unknown, never zero calls."""
    calls: dict[str, tuple[str, dict]] = {}
    outputs: dict[str, str | None] = {}
    final_text = None
    closed = seen_assistant = False
    for event in events:
        kind = _text(event.get("type"))
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if kind == "result":
            closed = True
            final_text = _text(event.get("result")) or final_text
        elif kind == "assistant" and isinstance(content, list):
            seen_assistant = True
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    key, name = _text(block.get("id")), _text(block.get("name"))
                    if not key or not name or not isinstance(block.get("input") or {}, dict):
                        raise _Unreadable("malformed Claude tool_use")
                    calls.setdefault(key, (name, block.get("input") or {}))
        elif kind == "user" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result" and _text(block.get("tool_use_id")):
                    outputs[block["tool_use_id"]] = _failure_kind(block.get("content")) if block.get("is_error") else None
    if not seen_assistant:
        raise _Unreadable("Claude headless transcript carries no assistant tool records")
    if not closed or calls.keys() - outputs.keys():
        raise _Unreadable("Claude tool or result completion is unverified")
    attempts = {key: name for key, (name, _) in calls.items()}
    rag, evidence = {}, []
    for key, (name, arguments) in calls.items():
        failure = outputs[key]
        call = split_tool(name) if _ROLLOUT_RAG_NAME.fullmatch(name) else None
        if failure is None:
            evidence.append({"tool": call[1] if call else name, "arguments": arguments})
        if call:
            rag[key] = (call, arguments, failure)
    grep_calls = sum(_is_grep_call("Bash", _text(arguments.get("command")))
                     for name, arguments in calls.values() if name == "Bash")
    return _usage(attempts, rag, evidence, grep_calls, final_text)


def _vibe(events) -> dict:
    attempts, rag = {}, {}
    evidence = []
    final_text = None
    for event in events:
        event_type = _text(event.get("type"))
        if event_type not in _VIBE_EVENTS:
            raise _Unreadable("unsupported Vibe transcript event")
        if event_type == "message" and event.get("role") == "assistant":
            if event.get("generationStatus") != "completed":
                raise _Unreadable("Vibe assistant message is incomplete")
            content = event.get("content")
            if not isinstance(content, list):
                raise _Unreadable("malformed Vibe assistant message")
            final_text = "\n".join(
                block["text"] for block in content
                if isinstance(block, dict) and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ) or final_text
        if event_type != "effect":
            continue
        detail, state = event.get("detail"), event.get("state")
        if not isinstance(detail, dict) or not isinstance(state, dict):
            raise _Unreadable("malformed Vibe effect")
        name = _text(detail.get("toolName"))
        key = _text(event.get("toolCallId"))
        if not key and detail.get("kind") == "skill":
            continue
        status = state.get("status")
        if (not key or not name or event.get("generationStatus") != "completed"
                or status not in ("completed", "failed", "skipped")):
            raise _Unreadable("Vibe tool identity or terminal state is unverified")
        _record(attempts, key, event)
    for key, event in attempts.items():
        detail, state = event["detail"], event["state"]
        name, arguments, status = detail["toolName"], detail.get("input"), state["status"]
        if name.startswith("mcp_"):
            group, _, tool = name.partition(".")
            if detail.get("kind") != "tool" or not tool or not isinstance(arguments, dict):
                raise _Unreadable("malformed Vibe MCP tool identity or arguments")
            if status == "completed":
                output = state.get("output")
                if not isinstance(output, dict) or output.get("type") != "success":
                    raise _Unreadable("Vibe completed MCP result is unverified")
                evidence.append({"tool": tool, "arguments": arguments})
        match = _VIBE_RAG_TOOL.fullmatch(name)
        call = (RAG_SERVER, match[1]) if match else None
        if name.startswith("mcp_") and group in _VIBE_SPLIT_GROUPS:
            call = (_VIBE_SPLIT_GROUPS[group], tool)
        if call:
            failure = _failure_kind(state.get("error")) if status != "completed" else None
            rag[key] = (call, arguments, failure)
        elif name.startswith("mcp_project_rag"):
            raise _Unreadable("unverified Vibe example-retrieval-repo tool group")
    if not rag:
        return {"final_text": final_text, "tool_evidence": tuple(evidence),
                "reason": "Vibe example-retrieval-repo attribution is unverified"}
    grep_calls = sum(
        _is_grep_call("Bash", _text(detail["input"].get("command")))
        for detail in (event["detail"] for event in attempts.values())
        if detail["toolName"] == "file_system.bash" and isinstance(detail.get("input"), dict)
    )
    return _usage(attempts, rag, evidence, grep_calls, final_text)


def _private_gitdir_checkout(git_dir: Path) -> Path | None:
    """Checkout named by a linked-worktree private git dir, else None.

    A private git dir is a directory that holds `HEAD` or `commondir` and a `gitdir` file
    whose target is `<checkout>/.git`. A directory that merely contains `gitdir` is not one.
    """
    if not git_dir.is_dir():
        return None
    if not (git_dir / "HEAD").is_file() and not (git_dir / "commondir").is_file():
        return None
    marker = git_dir / "gitdir"
    if not marker.is_file():
        return None
    try:
        text = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    pointed = Path(text)
    if not pointed.is_absolute():
        pointed = git_dir / pointed
    try:
        pointed = pointed.resolve(strict=True)
    except OSError:
        return None
    if pointed.name != ".git":
        return None
    return pointed.parent


def checkout_root(path: str | Path) -> Path:
    """The checkout root for `path`.

    `path` may be the checkout, a `.git` gitfile or directory (the Git common dir the
    dispatcher passes for a `common_dir`-scoped op), or a linked worktree's private git dir.
    Session records live under the checkout, never under the git dir. A missing path raises
    `FileNotFoundError`.
    """
    resolved = Path(path).resolve(strict=True)
    if resolved.name == ".git":
        return resolved.parent
    pointed = _private_gitdir_checkout(resolved)
    return pointed if pointed is not None else resolved


def checkout_text(path: str | Path) -> str:
    """`path` as text for repo-relative reads. A checkout keeps the caller's string; a git dir becomes its checkout."""
    given = Path(path)
    try:
        found = checkout_root(given)
    except OSError:
        return str(given)
    try:
        if found == given.resolve():
            return str(given)
    except OSError:
        pass
    return str(found)


def read_headless_evidence(repo_root: str | Path, run_id: str, *, expected_fire: str | None = None) -> HeadlessEvidence:
    """Return the bounded roster and explicit unknowns for an exact run ID.

    `repo_root` may be the checkout root or its Git common dir; session records live under the checkout root."""
    if not run_id:
        return HeadlessEvidence(reason="run_id is required")
    fire_id = backend = None
    try:
        repo = checkout_root(repo_root)
        registry = hub_for_common(repo / ".git") / "workflow-fires"
        if registry.resolve(strict=True) != registry:
            raise _Unreadable("unsafe headless fire registry path")
        fire_id, record, binding = _find_fire(registry, run_id, expected_fire)
        backend = _text(record.get("backend"))
        directory = registry / "headless" / fire_id
        artifact_dir = _text(record.get("artifact_dir"))
        if artifact_dir is None and record.get("executor") != "headless":
            raise _Unreadable(
                "headless artifact path does not match its fire: the fire record names no headless artifact_dir "
                "(a native driver fire; its workers run in the driver's own Claude session, which the record does not name)")
        if (artifact_dir is None or Path(artifact_dir) != directory
                or directory.resolve(strict=True) != directory
                or record.get("fire_id", fire_id) != fire_id):
            raise _Unreadable("headless artifact path does not match its fire")
        budget = _ReadBudget(_FIRE_BYTES)
        rows = _roster(_journal_events(budget.read(directory / "journal.jsonl", _FILE_BYTES)), fire_id)
        if not rows:
            raise _Unreadable("headless journal contains no worker requests or starts")
        for row in rows:
            if row.get("reason") == _COMPLETION_UNVERIFIED and backend == "codex":
                try:
                    partial = _codex_partial(budget.read(directory / "agents" / row["request_id"] / "stdout.jsonl", _FILE_BYTES))
                except (OSError, _Unreadable):
                    partial = None
                if partial is not None:
                    row.pop("reason")
                    row.update(partial)
                continue
            if "reason" in row:
                continue
            path = directory / "agents" / row["request_id"] / "stdout.jsonl"
            try:
                if backend == "mistral":
                    row.update(_vibe(_events(budget.read(path, _FILE_BYTES))))
                elif backend == "codex":
                    row.update(_codex(_events(budget.read(path, _FILE_BYTES))))
                elif backend == "claude":
                    row.update(_claude(_claude_events(budget.read(path, _FILE_BYTES))))
                else:
                    row["reason"] = "unsupported headless transcript backend"
            except FileNotFoundError:
                row["reason"] = "headless worker transcript is missing"
            except (OSError, ValueError, RuntimeError) as exc:
                row["reason"] = str(exc)
        return HeadlessEvidence(fire_id, backend, tuple(rows), binding=binding)
    except (OSError, ValueError, RuntimeError) as exc:
        return HeadlessEvidence(fire_id, backend, reason=str(exc))
