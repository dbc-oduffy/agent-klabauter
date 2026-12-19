"""`dispatch.stage_rag_gate`: did the workers of one run's stage use example-retrieval-repo.

Reads every non-relay agent transcript of the Workflow run whose agent heads name `run_id`
(no subprocess, one pass per transcript) and returns `rag_use.stage_rag_verdict`. A verdict is a
stage outcome the caller turns into a halt-with-next-action, never a deny.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit import rag_use

OP_NAME = "dispatch.stage_rag_gate"
_HEAD_BYTES = 65536
_TAIL_BYTES = 262144
_RELAY_AGENT_TYPE = "coordinator:op-relay"
_CLOSE_LABEL = "research-close"
HALT_UE_PHASE_RETRIEVAL_MISSING = rag_use.HALT_UE_PHASE_RETRIEVAL_MISSING
_STAGE_PHASE = {"sizing": "sizing", "plan": "planning", "review": "review"}
_STRUCTURAL_TOOLS = frozenset(
    f"mcp__project-rag__{n}" for n in ("project_code_outline", "project_symbol", "project_referencers", "project_trace"))
_CODEX_WORKER_TYPE = "research-scout"  # a rollout with no recorded agent role is judged as a gated worker
_HEALTH_UNJUDGED = ("health_unreadable", "health_unknown_repo")


def _head(path: Path, nbytes: int) -> str:
    try:
        with open(path, "rb") as handle:
            return handle.read(nbytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _run_dirs(session_dir: Path, run_id: str) -> list[Path]:
    """Workflow `wf_` dirs of the session with an agent transcript head naming `run_id`."""
    from coordinator_core.usage import agent_usage, run_locate

    wf_root = session_dir / "subagents" / "workflows"
    try:
        wf_dirs = [Path(e.path) for e in os.scandir(wf_root) if e.name.startswith("wf_") and e.is_dir()]
    except OSError:
        return []
    floor = run_locate._run_floor(run_id)
    hits: list[Path] = []
    for wf in wf_dirs:
        if floor is not None and run_locate._mtime(wf / "journal.jsonl") < floor:
            continue
        agents = agent_usage.started_agents(str(wf / "journal.jsonl"))
        if any(run_id in _head(wf / f"agent-{aid}.jsonl", _HEAD_BYTES) for aid, _ in agents):
            hits.append(wf)
    return hits


def _has_closing_message(transcript: Any) -> bool:
    """True when the transcript's last assistant message, read from its final `_TAIL_BYTES` bytes, holds non-blank text and no tool call."""
    try:
        size = os.path.getsize(transcript)
        with open(transcript, "rb") as handle:
            start = max(size - _TAIL_BYTES, 0)
            handle.seek(start)
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
            if start and lines:
                lines = lines[1:]
    except OSError:
        return False
    for line in reversed(lines):
        try:
            msg = json.loads(line).get("message")
        except (ValueError, AttributeError):
            continue
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(blocks, list) or any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks):
            return False
        return any(isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip() for b in blocks)
    return False


def _worker_rows(wf: Path, labels: Optional[set]) -> list[dict]:
    """Usage rows of the run's worker agents: op-relay and research-close agents are excluded."""
    from coordinator_core.usage import agent_usage
    from coordinator_core.workflow_watch.stall import _transcript_path

    rows: list[dict] = []
    for agent_id, label in agent_usage.started_agents(str(wf / "journal.jsonl")):
        if label == _CLOSE_LABEL or (labels and label not in labels):
            continue
        transcript = _transcript_path(str(wf), agent_id)
        if agent_usage.agent_meta(str(wf), agent_id, transcript).get("agentType") == _RELAY_AGENT_TYPE:
            continue
        if transcript is None or os.path.getsize(transcript) == 0:
            continue
        rows.append({**agent_usage._agent_row(str(wf), agent_id, label), "has_output": _has_closing_message(transcript)})
    return rows


EXCUSED_HALTED_SEGMENT = "halted_segment"
EXCUSED_RESCOUT = "rescout"
_RESCOUT_STAGE = "rescout"
_SCOUT_PREFIX = "scout"


def _launch_text(head: str) -> str:
    """The first user message of a transcript head, else the head itself, with every backslash a slash."""
    text = head
    for line in head.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("type") == "user":
            content = (rec.get("message") or {}).get("content")
            if isinstance(content, list):
                content = " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
            if isinstance(content, str) and content:
                text = content
            break
    return text.replace("\\\\", "/").replace("\\", "/")


def _segments_named(text: str, base: str, segment_dirs: list[str]) -> Optional[tuple[str, ...]]:
    """Segments whose `<base>/<seg>/` path the launch text names; `()` is the root segment; None when it names `<base>/` not at all."""
    stem = re.escape(base)
    if not re.search(rf"(?<![\w.-]){stem}/", text):
        return None
    return tuple(sorted(s for s in segment_dirs if re.search(rf"(?<![\w.-]){stem}/{re.escape(s)}/", text)))


def _halted_ids(rows: list[dict], wf_dirs: list[Path], halted_segments: list[str], segment_dirs: list[str],
                scratch_dir: str) -> tuple[set, dict]:
    """`(halted agent ids, {agent_id: segment key})` from each agent's launch prompt; ({}, {}) when segment data is absent.

    A row is halted when the segments it names are non-empty and all halted; one naming `<scratch>/`
    and no segment is the root segment, halted when a halted name is absent from `segment_dirs`.
    """
    base = scratch_dir.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if not (base and segment_dirs and scratch_dir):
        return set(), {}
    halted = set(halted_segments)
    root_halted = bool(halted - set(segment_dirs))
    ids: set = set()
    keys: dict = {}
    for r in rows:
        agent_id = str(r.get("agent_id") or "")
        if not agent_id:
            continue
        head = next((_head(wf / f"agent-{agent_id}.jsonl", _HEAD_BYTES) for wf in wf_dirs
                     if (wf / f"agent-{agent_id}.jsonl").is_file()), "")
        named = _segments_named(_launch_text(head), base, segment_dirs)
        if named is None:
            continue
        keys[agent_id] = named
        if (named and set(named) <= halted) or (not named and root_halted):
            ids.add(agent_id)
    return ids, keys


def _label_parts(label: str) -> tuple[str, str]:
    """`(subject, stage)` of a `[<subject>:]<stage>[:<n>][:fallback]` agent label."""
    parts = label.split(":")
    if parts and parts[-1] == "fallback":
        parts.pop()
    if len(parts) > 1 and parts[-1].isdigit():
        parts.pop()
    return ":".join(parts[:-1]), (parts[-1] if parts else "")


def excused_rows(rows: list[dict], roles: dict, halted_ids: set, segment_of: dict) -> dict:
    """`{agent_id: reason}` of gated rows excused from the rag gate.

    A gated row in `halted_ids` is `halted_segment` (checked first). A silent gated scout stage row
    is `rescout` when its subject and segment hold at least one `rescout` row and every such row
    made example-retrieval-repo calls. A row with unknown calls (None) is never excused.
    """
    live = [r for r in rows if isinstance(r, dict) and r.get("rag_calls") is not None
            and r.get("agent_id") and rag_use.is_gated(r.get("agent_type"), roles)]
    groups: dict = {}
    for r in rows:
        subject, stage = _label_parts(str(r.get("label") or ""))
        if stage == _RESCOUT_STAGE and r.get("rag_calls") is not None:
            groups.setdefault((subject, segment_of.get(str(r.get("agent_id") or ""), ())), []).append(
                int(r.get("rag_calls") or 0) > 0)
    out: dict = {}
    for r in live:
        agent_id = str(r["agent_id"])
        if agent_id in halted_ids:
            out[agent_id] = EXCUSED_HALTED_SEGMENT
            continue
        subject, stage = _label_parts(str(r.get("label") or ""))
        if stage.startswith(_SCOUT_PREFIX) and int(r.get("rag_calls") or 0) <= 0:
            passes = groups.get((subject, segment_of.get(agent_id, ())))
            if passes and all(passes):
                out[agent_id] = EXCUSED_RESCOUT
    return out


def _str_list(value: Any) -> list[str]:
    return [str(x) for x in value if x] if isinstance(value, list) else []


def _unreadable(reason: str) -> dict:
    return {"verdict": rag_use.TRANSCRIPT_UNREADABLE, "rag_calls": 0, "per_worker": [], "reason": reason}


FIRE_UNAVAILABLE = "headless_fire_unavailable"
GATE_UNVERIFIED = "unverified"  # gate_verdict of a transcript_unreadable reply


def pinned_fire(params: dict) -> Optional[str]:
    """The explicit ``headless_fire_id`` of `params`, or None when the call is unpinned."""
    value = params.get("headless_fire_id")
    return str(value) if value else None


def fire_unavailable(fire: str, reason: Optional[str]) -> dict:
    """Typed verdict fields for a named fire whose evidence cannot be read; shared by both RAG ops."""
    return {"unavailable_reason": FIRE_UNAVAILABLE, "headless_fire_id": fire,
            "reason": f"headless fire {fire} unavailable: {reason or 'no readable worker evidence'}"}


def _headless_gate(root: str, run_id: str, labels: Optional[set], params: dict, stamp: dict,
                   session_id: str, fallback: dict) -> dict:
    from coordinator_core.ops.dispatch_emit import headless_transcript

    evidence = headless_transcript.read_headless_evidence(root, run_id, expected_fire=params.get("headless_fire_id"))
    pinned = pinned_fire(params)
    if evidence.fire_id is None:
        return {**_unreadable(""), **stamp, **fire_unavailable(pinned, evidence.reason)} if pinned else fallback
    stamp = {**stamp, "fire_id": evidence.fire_id, "backend": evidence.backend}
    rows = [r for r in evidence.rows if r.get("agent_type") != _RELAY_AGENT_TYPE
            and r.get("label") != _CLOSE_LABEL
            and (not labels or not r.get("label") or r["label"] in labels)]
    segment_scope = bool(params.get("segment_dirs") and params.get("scratch_dir"))
    known, unknown = [], []
    for row in rows:
        if row.get("rag_calls") is None or (segment_scope and not row["rag_calls"]):
            unknown.append({
                "label": row.get("label"), "agent_id": row.get("agent_id"),
                "agent_type": row.get("agent_type"), "phase": row.get("phase"),
                "rag_calls": row.get("rag_calls"), "verdict": rag_use.TRANSCRIPT_UNREADABLE,
                "reason": row.get("reason") or "headless launch segment evidence unavailable",
            })
        else:
            known.append(row)
    tier = stamp["tier"]
    out = _judge(root, tier, known, params.get("plugin_root"), stamp, session_id=session_id) if known else {
        **_unreadable(evidence.reason or "no matching headless worker evidence"), **stamp,
    }
    if unknown or not known:
        out["rag_calls_partial"] = out["rag_calls"]
        out["rag_calls"] = None
        out["per_worker"].extend(unknown)
        if (out.get("halted_by") or {}).get("halted") == rag_use.HALT_UE_CORPUS_GAP:
            out.pop("halted_by")
        if out["verdict"] != rag_use.RAG_NOT_USED:
            out.update(verdict=rag_use.TRANSCRIPT_UNREADABLE,
                       reason=evidence.reason or "headless worker evidence incomplete")
            out.pop(rag_use.SEARCH_DEGRADED_KEY, None)
    if pinned and not known:
        out.update(fire_unavailable(pinned, evidence.reason))
    stage = stamp.get("stage")
    phase = _STAGE_PHASE.get(stage)
    if phase and rag_use.is_ue_repo(root):
        if unknown or not known:
            out["ue_phase"] = {"phase": phase, "agents": [], "error": "headless phase evidence incomplete"}
        else:
            try:
                _apply_ue_phase(out, root, run_id, phase, known, [], headless=True)
            except Exception as exc:
                out["ue_phase"] = {"phase": phase, "agents": [], "error": f"{type(exc).__name__}: {exc}"}
    return out


def _codex_gate(root: str, run_id: str, params: dict, stamp: dict, session_id: str, unread: dict) -> dict:
    """The gate of a Codex caller read from its own rollout transcript; `unread` (with the reason) when the rollout cannot be read whole."""
    from coordinator_core.ops.dispatch_emit import headless_transcript

    row, reason = headless_transcript.read_codex_rollout(Path(stamp["caller_session_file"]), session_id)
    if row is None:
        return {**unread, "reason": f"{unread.get('reason')}; {reason}"}
    row = {**row, "agent_type": row.get("agent_type") or _CODEX_WORKER_TYPE}
    out = _judge(root, stamp["tier"], [row], params.get("plugin_root"), stamp, session_id=session_id)
    phase = _STAGE_PHASE.get(stamp.get("stage"))
    if phase and rag_use.is_ue_repo(root):
        try:
            _apply_ue_phase(out, root, run_id, phase, [row], [], headless=True)
        except Exception as exc:  # noqa: BLE001 -- an unreadable phase check is reported, never a pass
            out["ue_phase"] = {"phase": phase, "agents": [], "error": f"{type(exc).__name__}: {exc}"}
    return out


def mark_gate_evaluation(out: dict) -> dict:
    """`out` (mutated in place and returned) with `gate_evaluated: False` when the reply is `transcript_unreadable` (no verdict was reached).

    The `transcript_unreadable` token stays so callers that switch on it keep working; the field is the
    distinct "gate not evaluated" signal, never a content verdict. A reply with a content verdict carries no `gate_evaluated` field."""
    if out.get("verdict") == rag_use.TRANSCRIPT_UNREADABLE or out.get("error") == rag_use.TRANSCRIPT_UNREADABLE:
        out["gate_evaluated"] = False
        out["gate_verdict"] = GATE_UNVERIFIED
        if out.get("rag_calls") == 0:
            out["rag_calls"] = None
    return out


_UUID_V7 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}")
_UTC_OFFSET_QUARTERS = range(-12 * 4, 14 * 4 + 1)  # quarter-hour UTC offsets, -12:00 to +14:00


def _rollout_names(session_id: str) -> list[str]:
    """Candidate `YYYY/MM/DD/rollout-<YYYY-MM-DDTHH-MM-SS>-<id>.jsonl` names for a UUIDv7 `session_id`, this process's local offset first.

    The id's first 48 bits are its start time in ms; the stamp in the name is local time, taken from seconds -1 to +2 of it."""
    start = int(session_id.replace("-", "")[:12], 16) // 1000
    names: list[str] = []
    for offset_s in [None, *(q * 900 for q in _UTC_OFFSET_QUARTERS)]:
        for delta in (0, 1, -1, 2):
            moment = start + delta
            if offset_s is None:
                stamp = datetime.fromtimestamp(moment)
            else:
                stamp = datetime.fromtimestamp(moment + offset_s, tz=timezone.utc)
            name = f"{stamp:%Y/%m/%d}/rollout-{stamp:%Y-%m-%dT%H-%M-%S}-{session_id}.jsonl"
            if name not in names:
                names.append(name)
    return names


def _codex_session_file(session_id: str) -> Optional[Path]:
    """The one rollout file of `session_id` under `$CODEX_HOME/sessions` (else `~/.codex/sessions`), found by name; None when absent or ambiguous.

    A session id that is not a version 7 UUID (every Claude session) returns None with no file access."""
    if not _UUID_V7.fullmatch(session_id):
        return None
    base = os.environ.get("CODEX_HOME")
    root = (Path(base) if base else Path.home() / ".codex") / "sessions"
    hits = []
    for name in _rollout_names(session_id):
        path = root / name
        try:
            if path.is_file():
                hits.append(path)
        except OSError:
            continue
    return hits[0] if len(hits) == 1 else None


def caller_store(session_id: str) -> dict:
    """`{caller_store: "codex", caller_session_file}` when the session is in the Codex store, else `{}`."""
    found = _codex_session_file(session_id) if session_id else None
    return {"caller_store": "codex", "caller_session_file": str(found)} if found else {}


def _session_note(session_id: str, store: dict) -> str:
    if store:
        return f"caller session {session_id!r} is a Codex session (no Claude projects entry)"
    if session_id:
        return f"session dir not located for session {session_id!r} under the Claude projects root or the Codex session store"
    return "session dir not located"


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Per-agent example-retrieval-repo verdict for the workers of run `run_id`, armed by `rag_use.rag_tier`.

    Params: ``repo_root``, ``run_id``, optional ``session_id`` (else the caller's session),
    optional ``labels`` (only those agent labels count), ``plugin_root`` (gated-roles file home;
    default the installed plugin roots), ``stage`` (sizing|research|plan|review|build, echoed),
    optional ``halted_segments`` / ``segment_dirs`` / ``scratch_dir`` (research.close's segment params;
    a gated agent whose launch prompt names only halted segments under ``<scratch_dir>/``, and a silent
    gated ``scout*`` agent whose subject and segment hold passing ``rescout`` rows, is ``excused`` with
    ``excused_by`` halted_segment|rescout; empty ``segment_dirs`` excuses nothing by segment).
    ``web_only: true`` on a ``research`` stage (the caller found the run's sources web alone) sets the tier none.
    A non-empty ``headless_fire_id`` reads that headless fire alone and never the run's legacy workflow
    directories; an unreadable named fire is ``transcript_unreadable`` carrying ``unavailable_reason``
    (``FIRE_UNAVAILABLE``) and ``headless_fire_id``.
    Tier none is ``not_applicable``; tier rag or ue arms the gate even when the repo is stale or
    unserved. Returns ``{verdict: not_applicable|ok|degraded|rag_not_used|transcript_unreadable,
    tier, rag_calls, per_worker, roles_source, halted_by?, reason?}``; ``verdict`` is rag_not_used
    when any gated agent made zero calls (a flag: unused or under-cadence example-retrieval-repo never halts), and
    ``halted_by`` (from `rag_use.agent_rag_halt`) is set only for example_retrieval_repo_not_serving or
    ue_corpus_gap. Unknown (no session, run or transcript) is ``transcript_unreadable``,
    never zero, and never halts. A ``transcript_unreadable`` reply carries
    ``gate_evaluated: false`` (the gate did not run; never a content verdict). A caller
    session absent from the Claude projects root but present in the Codex session store is recorded as
    ``caller_store: codex`` and its gate is read from the run's headless fire record, else from its
    own Codex rollout transcript (one worker row, judged as ``research-scout`` unless the
    rollout records a role); an unreadable rollout stays ``transcript_unreadable``.
    """
    return mark_gate_evaluation(_gate(params, repo_root))


def _gate(params: dict, repo_root: Optional[Path]) -> dict:
    from coordinator_core.ops.dispatch_emit import headless_transcript

    root = headless_transcript.checkout_text(params.get("repo_root") or repo_root or Path.cwd())
    stage = params.get("stage")
    tier = rag_use.TIER_NONE if stage == "research" and params.get("web_only") is True else rag_use.rag_tier(root)
    stamp: dict[str, Any] = {"tier": tier}
    if isinstance(stage, str) and stage:
        stamp["stage"] = stage
    if tier == rag_use.TIER_NONE:
        return {**rag_use.stage_rag_verdict(served=False, rows=None), **stamp}
    run_id = str(params.get("run_id") or "")
    if not run_id:
        return {**_unreadable("run_id is required"), **stamp}
    raw_labels = params.get("labels")
    labels = {str(x) for x in raw_labels} if isinstance(raw_labels, list) and raw_labels else None
    try:
        from coordinator_core.session import core
        from coordinator_core.usage import run_locate

        session_id = str(params.get("session_id") or core.resolve_session_id(root) or "")
        session_dir = run_locate.session_dir_for(session_id) if session_id else None
        if pinned_fire(params) or session_dir is None:
            store = caller_store(session_id) if session_dir is None else {}
            stamp = {**stamp, **store}
            out = _headless_gate(root, run_id, labels, params, stamp, session_id,
                                 {**_unreadable(_session_note(session_id, store)), **stamp})
            if store and not pinned_fire(params) and "fire_id" not in out:
                return _codex_gate(root, run_id, params, stamp, session_id, out)
            return out
        rows: list[dict[str, Any]] = []
        wf_dirs = _run_dirs(session_dir, run_id)
        for wf in wf_dirs:
            rows.extend(_worker_rows(wf, labels))
    except Exception as exc:  # noqa: BLE001 -- unknown is never zero and never passes silently
        return {**_unreadable(f"transcript unreadable: {type(exc).__name__}: {exc}"), **stamp}
    if not rows:
        fallback = {**rag_use.stage_rag_verdict(served=True, rows=None), **stamp,
                    "reason": f"no worker transcript found in a run naming {run_id!r}"}
        return fallback if wf_dirs else _headless_gate(root, run_id, labels, params, stamp, session_id, fallback)
    halted_ids: set = set()
    segment_of: dict = {}
    halted_segments = _str_list(params.get("halted_segments"))
    segment_dirs = _str_list(params.get("segment_dirs"))
    scratch_dir = str(params.get("scratch_dir") or "")
    if segment_dirs and scratch_dir and (halted_segments or any(int(r.get("rag_calls") or 0) <= 0 for r in rows)):
        halted_ids, segment_of = _halted_ids(rows, wf_dirs, halted_segments, segment_dirs, scratch_dir)
    out = _judge(root, tier, rows, params.get("plugin_root"), stamp, halted_ids, segment_of, session_id)
    phase = _STAGE_PHASE.get(stage) if isinstance(stage, str) else None
    if phase and rag_use.is_ue_repo(root):
        try:
            _apply_ue_phase(out, root, run_id, phase, rows, wf_dirs)
        except Exception as exc:  # noqa: BLE001 -- an unreadable phase check is reported, never a pass
            out["ue_phase"] = {"phase": phase, "agents": [], "error": f"{type(exc).__name__}: {exc}"}
    return out


def _semantic_lane_down(root: str) -> bool:
    """True when project_health judges the repo's semantic lane down, partial or mid-recount; an unjudgeable health read and an ok-empty corpus are not down, so structural calls earn no retrieval credit there."""
    from coordinator_core.ops.dispatch_emit import rag_health

    entry = rag_health.repo_verdict(root)
    if rag_health.is_ok_empty(entry):
        return False
    return bool(entry) and (entry.get("verdict") not in _HEALTH_UNJUDGED or rag_health.is_mid_recount(entry))


def _structural_calls(wf_dirs: list[Path], agent_id: str) -> int:
    """Count of structural example-retrieval-repo tool calls in the agent's transcript."""
    if not agent_id:
        return 0
    for wf in wf_dirs:
        path = wf / f"agent-{agent_id}.jsonl"
        if not path.is_file():
            continue
        count = 0
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if "tool_use" not in line:
                    continue
                try:
                    content = (json.loads(line).get("message") or {}).get("content")
                except (ValueError, AttributeError):
                    continue
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in _STRUCTURAL_TOOLS:
                        count += 1
        return count
    return 0


def _apply_ue_phase(out: dict, root: str, run_id: str, phase: str, rows: list[dict], wf_dirs: list[Path],
                    *, headless: bool = False) -> None:
    """Join the stage's agents with example-game-repo metrics rows and set `out["ue_phase"]`.

    An outage report or a gate denial halts; a phase with no UE-corpus retrieval is `ue_phase["flag"]`, never a halt.
    """
    from coordinator_core.ops.dispatch_emit import run_rag_use_op, ue_phase_map

    metrics = ue_phase_map.read_gate_metrics(root, run_id)
    by_agent: dict[str, list[dict]] = {}
    for m in metrics:
        by_agent.setdefault(str(m.get("agent_id") or ""), []).append(m)
    friction = run_rag_use_op._friction_rows(root, rows, "")
    lane_down = _semantic_lane_down(root)
    agents: list[dict] = []
    in_phase: list[dict] = []
    for r in rows:
        agent_id = str(r.get("agent_id") or "")
        own = by_agent.get(agent_id, []) if agent_id else []
        types = [r.get("agent_type")] + [m.get("agent_type") for m in own]
        if phase not in {ue_phase_map.phase_of(t) for t in types}:
            continue
        in_phase.append(r)
        structural = r["structural_calls"] if headless else _structural_calls(wf_dirs, agent_id)
        retrievals = int(r.get("ue_calls") or 0) + sum(1 for m in own if m.get("decision") == "retrieval")
        if lane_down:
            retrievals += structural
        agents.append({
            "agent_id": agent_id, "agent_type": str(r.get("agent_type") or ""), "retrievals": retrievals,
            "structural_calls": structural,
            "denies": sum(1 for f in friction if agent_id and str(f.get("agent_id") or f.get("agentId") or "") == agent_id),
            "metrics_rows": len(own),
        })
    if headless:
        outage = [f"{r.get('label') or r.get('agent_id')}: {line.strip()[:240]}"
                  for r in in_phase for line in (r.get("final_text") or "").splitlines()
                  if run_rag_use_op._outage_asserted(line)]
    else:
        outage = run_rag_use_op._outage_reports(wf_dirs, in_phase)
    ue_phase: dict[str, Any] = {"phase": phase, "agents": agents, "semantic_lane_down": lane_down}
    out["ue_phase"] = ue_phase
    if outage:
        cause = rag_use.HALT_PROJECT_RAG_OUTAGE_REPORTED
        halt: dict[str, Any] = {"halted": cause, "cause": cause, "phase": phase, "agents": agents, "reports": outage}
    elif any(a["denies"] > 0 for a in agents):
        cause = rag_use.HALT_UE_RETRIEVAL_CHECK_FAILED
        halt = {"halted": cause, "cause": cause, "phase": phase, "agents": agents}
    elif headless and any(r.get("final_text") is None for r in in_phase):
        out["ue_phase"]["error"] = "headless phase reports unavailable"
        return
    else:
        if not any(a["retrievals"] > 0 for a in agents):
            ue_phase["flag"] = {"flag": HALT_UE_PHASE_RETRIEVAL_MISSING, "phase": phase, "agents": agents}
        return
    if out.get("halted_by"):
        out["rag_halted_by"] = out["halted_by"]
    out["halted_by"] = halt


def _judge(root: str, tier: str, rows: list[dict], plugin_root: Any, stamp: dict,
           halted_ids: Optional[set] = None, segment_of: Optional[dict] = None, session_id: str = "") -> dict:
    roles = rag_use.load_gated_roles(plugin_root or None, session_id or None)
    excused = excused_rows(rows, roles, halted_ids or set(), segment_of or {})
    halt_rows = [{**r, "agent_type": ""} if str(r.get("agent_id") or "") in excused else r for r in rows]
    serving: Any = None
    if tier == rag_use.TIER_UE:
        from coordinator_core.bash_guards._rag_serving import serving_state

        # invariant: a stale or absent serving verdict is unknown (None), never a not-serving halt.
        serving = serving_state(root)
    halted_by = rag_use.agent_rag_halt(halt_rows, tier=tier, roles=roles, serving=serving)
    failed_ids = {a.get("agent_id") for a in rag_use.agent_rag_flags(halt_rows, tier=tier, roles=roles)}
    per_worker: list[dict] = []
    calls = bad = 0
    silent_gated = False
    gated_all_errored = True
    gated_timeouts = 0
    for r in rows:
        n, errors = int(r.get("rag_calls") or 0), int(r.get("rag_errors") or 0)
        gated = rag_use.is_gated(r.get("agent_type"), roles)
        reason = excused.get(str(r.get("agent_id") or ""))
        live = gated and not reason
        silent_gated = silent_gated or (live and n <= 0)
        if live and n > 0:
            gated_all_errored = gated_all_errored and errors >= n
            gated_timeouts += int(r.get("rag_timeouts") or 0)
        calls += n
        bad += int(r.get("rag_failed") or 0)
        verdict = ("exempt" if not gated else "excused" if reason
                   else ("fail" if n <= 0 or r.get("agent_id") in failed_ids else "pass"))
        per_worker.append({
            "label": str(r.get("label") or ""), "agent_id": str(r.get("agent_id") or ""),
            "agent_type": str(r.get("agent_type") or ""), "gated": gated, "rag_calls": n,
            "rag_failed": int(r.get("rag_failed") or 0), "rag_errors": errors,
            "grep_calls": int(r.get("grep_calls") or 0), "verdict": verdict,
            **({"excused_by": reason} if reason else {}),
        })
    if silent_gated:
        verdict = rag_use.RAG_NOT_USED
    elif calls > 0 and bad >= calls:
        verdict = rag_use.DEGRADED
    else:
        verdict = "ok"
    out: dict[str, Any] = {"verdict": verdict, "rag_calls": calls, "per_worker": per_worker,
                           "roles_source": roles.get("source"), **stamp}
    if roles.get("source") == "fallback":
        out["roles_reason"] = roles.get("reason")
    if verdict == rag_use.DEGRADED and gated_all_errored and gated_timeouts > 0:
        out[rag_use.SEARCH_DEGRADED_KEY] = True
    if halted_by:
        out["halted_by"] = _with_segments(halted_by, segment_of or {})
    elif flag := rag_use.not_serving_flag(halt_rows, tier=tier, serving=serving):
        out["not_serving_flag"] = flag
    return out


def _with_segments(halted_by: dict, segment_of: dict) -> dict:
    """`halted_by` with each agent carrying `segment`: the one segment dir its launch prompt names, `""` for the root segment.

    An agent whose prompt names no segment data or several segments carries none: its segment is not known.
    """
    agents = []
    for agent in halted_by.get("agents") or ():
        named = segment_of.get(str(agent.get("agent_id") or "")) if isinstance(agent, dict) else None
        agents.append({**agent, "segment": named[0] if named else ""} if named is not None and len(named) <= 1 else agent)
    return {**halted_by, "agents": agents} if "agents" in halted_by else halted_by
