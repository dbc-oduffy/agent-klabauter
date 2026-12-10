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
from coordinator_core.session import record_homes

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
_CODEX_TOOL_ITEMS = frozenset({
    "command_execution", "file_change", "mcp_tool_call", "dynamic_tool_call", "web_search",
    "collab_tool_call", "image_view", "image_generation",
})
_CODEX_OTHER_ITEMS = frozenset({"agent_message", "reasoning", "todo_list", "error"})
_STRUCTURAL_TOOLS = frozenset({
    "project_code_outline", "project_symbol", "project_referencers", "project_trace",
})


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
            raise _Unreadable(f"{path.name} changed during the read")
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
            row["reason"] = "headless worker completion is unverified"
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


def _usage(attempts: dict, rag: dict, evidence: list[dict], grep_calls: int, final_text: str | None) -> dict:
    rag_positions = [position for position, key in enumerate(attempts) if key in rag]
    failures = Counter(failure for _, _, failure in rag.values() if failure is not None)
    failed = failures.total()
    return dict(
        tool_calls=len(attempts), grep_calls=grep_calls, rag_calls=len(rag), rag_failed=failed, rag_errors=failed,
        rag_timeouts=failures["timeout"], rag_refused=failures["refused"],
        rag_positions=rag_positions, final_text=final_text,
        ue_calls=sum(
            tool.startswith("project_engine_") or tool == "project_cpp_symbol"
            or _names_engine_band(arguments) for tool, arguments, _ in rag.values()
        ),
        structural_calls=sum(tool in _STRUCTURAL_TOOLS for tool, _, _ in rag.values()),
        rag_evidence=tuple(
            {"tool": tool, "arguments": arguments}
            for tool, arguments, failure in rag.values() if failure is None
        ),
        tool_evidence=tuple(evidence), tool_evidence_complete=True,
    )


def _codex(events) -> dict:
    starts, terminals, attempts, rag = {}, {}, {}, {}
    evidence = []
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
        if not key:
            raise _Unreadable("Codex item is missing its ID")
        if kind == "agent_message" and last_type == "item.completed":
            final_text = _text(item.get("text")) or final_text
        if kind in _CODEX_OTHER_ITEMS:
            continue
        if kind not in _CODEX_TOOL_ITEMS:
            raise _Unreadable("unsupported Codex item type")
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
        if server == "project-rag":
            rag[key] = (tool, arguments, failure)
    grep_calls = sum(
        _is_grep_call("Bash", _text(item.get("command"))) for item in terminals.values()
        if item.get("type") == "command_execution"
    )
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
            _, _, tool = name.partition(".")
            if detail.get("kind") != "tool" or not tool or not isinstance(arguments, dict):
                raise _Unreadable("malformed Vibe MCP tool identity or arguments")
            if status == "completed":
                output = state.get("output")
                if not isinstance(output, dict) or output.get("type") != "success":
                    raise _Unreadable("Vibe completed MCP result is unverified")
                evidence.append({"tool": tool, "arguments": arguments})
        match = _VIBE_RAG_TOOL.fullmatch(name)
        if match:
            failure = _failure_kind(state.get("error")) if status != "completed" else None
            rag[key] = (match[1], arguments, failure)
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


def read_headless_evidence(repo_root: str | Path, run_id: str, *, expected_fire: str | None = None) -> HeadlessEvidence:
    """Return the bounded roster and explicit unknowns for an exact run ID."""
    if not run_id:
        return HeadlessEvidence(reason="run_id is required")
    fire_id = backend = None
    try:
        repo = Path(repo_root).resolve(strict=True)
        registry = repo / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
        if registry.resolve(strict=True) != registry:
            raise _Unreadable("unsafe headless fire registry path")
        fire_id, record, binding = _find_fire(registry, run_id, expected_fire)
        backend = _text(record.get("backend"))
        directory = registry / "headless" / fire_id
        artifact_dir = _text(record.get("artifact_dir"))
        if (artifact_dir is None or Path(artifact_dir) != directory
                or directory.resolve(strict=True) != directory
                or record.get("fire_id", fire_id) != fire_id):
            raise _Unreadable("headless artifact path does not match its fire")
        budget = _ReadBudget(_FIRE_BYTES)
        rows = _roster(_events(budget.read(directory / "journal.jsonl", _FILE_BYTES)), fire_id)
        if not rows:
            raise _Unreadable("headless journal contains no worker requests or starts")
        for row in rows:
            if "reason" in row:
                continue
            path = directory / "agents" / row["request_id"] / "stdout.jsonl"
            try:
                if backend == "mistral":
                    row.update(_vibe(_events(budget.read(path, _FILE_BYTES))))
                elif backend == "codex":
                    row.update(_codex(_events(budget.read(path, _FILE_BYTES))))
                else:
                    row["reason"] = "unsupported headless transcript backend"
            except FileNotFoundError:
                row["reason"] = "headless worker transcript is missing"
            except (OSError, ValueError, RuntimeError) as exc:
                row["reason"] = str(exc)
        return HeadlessEvidence(fire_id, backend, tuple(rows), binding=binding)
    except (OSError, ValueError, RuntimeError) as exc:
        return HeadlessEvidence(fire_id, backend, reason=str(exc))
