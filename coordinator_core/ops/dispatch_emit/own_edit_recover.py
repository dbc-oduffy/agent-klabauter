"""Put edits the recorder could not attribute back into the journal of the run whose workflow made them.

A write made while several runs of one session were live is logged as an ``own-edit-miss`` (path and agent, no
text) to every candidate run. The agent's own transcript still holds the text and whether the call succeeded, and
its workflow names the run. Spawns no process.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple


def _missed_agents(root: Path, run_id: str, paths: Sequence[str]) -> Dict[str, float]:
    """``{agent id: first miss time}`` of unattributed writes to ``paths`` logged to this run or a recent one."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import stranded_sibling
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
    from coordinator_core.write_guards.record_run_own_edit import MISS_FILE

    base = Path(root) / RECORD_DIR_ROOT
    recent = call_io_scope.memo(
        "review-prep-peer-dirs", f"{base}\0{run_id}", lambda: stranded_sibling.recent_run_dirs(base, run_id)
    )
    wanted = set(paths)
    agents: Dict[str, float] = {}
    for rdir in [record_dir(root, run_id), *(d for _name, d in recent)]:
        raw = call_io_scope.read_bytes(rdir / MISS_FILE)
        for line in (raw or b"").splitlines():
            if b"unattributed" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("path") not in wanted:
                continue
            agent, at = row.get("agent_id"), row.get("at")
            if isinstance(agent, str) and isinstance(at, (int, float)):
                agents[agent] = min(at, agents.get(agent, at))
    return agents


def _transcript_edits(root: Path, transcript: Path, paths: Sequence[str]) -> List[Tuple[str, str, str, str, bool]]:
    """``(path, kind, old, new, replace_all)`` of each Write/Edit/MultiEdit of ``paths`` that succeeded, in order."""
    from coordinator_core.write_guards.record_run_own_edit import MATCHERS, _fragments, _relative

    wanted = set(paths)
    calls: Dict[str, tuple] = {}
    landed: set = set()
    with open(transcript, "rb") as handle:
        for line in handle:
            if b'"tool_use' not in line and b'"tool_result' not in line:
                continue
            try:
                content = (json.loads(line).get("message") or {}).get("content")
            except (ValueError, AttributeError):
                continue
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("name") in MATCHERS:
                    given = block.get("input")
                    rel = _relative(root, str(given.get("file_path") or "")) if isinstance(given, dict) else None
                    if rel in wanted:
                        calls[str(block.get("id"))] = (rel, block["name"], given)
                elif block.get("type") == "tool_result" and not block.get("is_error"):
                    landed.add(str(block.get("tool_use_id")))
    return [
        (rel, *piece) for call, (rel, tool, given) in calls.items() if call in landed for piece in _fragments(tool, given)
    ]


def recover(root: Path, run_id: str, paths: Sequence[str]) -> Dict[str, int]:
    """Journal the missed edits of ``paths`` under the run each agent worked for; ``{run id: lines added}``.

    Looks only at agents of the sessions owning ``run_id``. An agent whose workflow names no single run, or with no
    transcript, adds nothing. Lines a journal already holds are not added again. Never raises."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import own_edit_journal as journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
    from coordinator_core.ops.dispatch_emit.resume_gate import _owners

    added: Counter = Counter()
    try:
        agents = _missed_agents(root, run_id, paths)
        sessions = sorted(_owners(read_run_stage(root, run_id) or {})) if agents else []
        for agent in sorted(agents, key=lambda a: (agents[a], a)):
            found: Optional[Tuple[str, Path]] = next(
                (hit for sid in sessions if (hit := run_write_prints.workflow_owner(root, sid, agent))), None
            )
            if found is None:
                continue
            owner, transcript = found
            directory = record_dir(root, owner)
            held = Counter(
                (path, e["kind"], e["old"], e["new"], bool(e.get("replace_all")))
                for path, rows in journal.entries(directory).items()
                for e in rows
                if e.get("agent_id") == agent
            )
            for edit in _transcript_edits(root, transcript, paths):
                if held[edit] > 0:
                    held[edit] -= 1
                    continue
                path, kind, old, new, replace_all = edit
                journal.append(directory, path, kind, old, new, replace_all, run_id=owner, agent_id=agent)
                call_io_scope.invalidate(path=journal.journal_path(directory))
                added[owner] += 1
    except Exception:  # noqa: BLE001 -- recovery adds evidence; without it attribution refuses as before
        pass
    return dict(added)
