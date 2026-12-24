"""Put edits the recorder could not attribute back into the journal of the run whose workflow made them.

A write made while several runs of one session were live is logged as an ``own-edit-miss`` (path and agent, no
text) to every candidate run. The agent's own transcript still holds the text and whether the call succeeded, and
its workflow names the run. ``shell_writes`` reads the same transcripts for writes made from the shell, which no
hook journals: it names files and journals nothing. Spawns no process.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple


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
                call_io_scope.invalidate("own-hunk-journal")
                added[owner] += 1
    except Exception:  # noqa: BLE001 -- recovery adds evidence; without it attribution refuses as before
        pass
    return dict(added)


_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1")
_INTERPRETER_RE = re.compile(r"(?:^|[;&|(\s/])(?:python[\d.]*|node|ruby|perl)(?:\s|$)")
_SHELL_RE = re.compile(r"(?:^|[;&|(\s/])(?:bash|sh|zsh)(?:\s|$)")
_CODE_WRITES_RE = re.compile(
    r"""\.write|write_(?:text|bytes)|writeFile|appendFile|\bopen\([^)\n]*['"][rbt]*[wax+]|shutil\.|fileinput|inplace"""
    r"""|os\.(?:replace|rename|remove|unlink)|\.(?:rename|unlink)\("""
)
_CD_RE = re.compile(r"""(?:^|[;&|(\n])[ \t]*cd[ \t]+("[^"\n]*"|'[^'\n]*'|[^\s;&|)]+)""")


def _heredocs(command: str) -> Tuple[str, List[Tuple[str, str]]]:
    """``(shell text without heredoc bodies, [(opening line, body)])``."""
    shell: List[str] = []
    docs: List[Tuple[str, str]] = []
    lines = iter(command.split("\n"))
    for line in lines:
        shell.append(line)
        for _quote, end in _HEREDOC_RE.findall(line):
            body: List[str] = []
            for inner in lines:
                if inner.strip() == end:
                    break
                body.append(inner)
            docs.append((line, "\n".join(body)))
    return "\n".join(shell), docs


def _named(rel: str, root: Path, cwds: Sequence[str]) -> "re.Pattern[str]":
    """Matches ``rel`` as written from the root or from any of ``cwds``."""
    target = os.path.join(str(root), rel)
    names = {rel, target, target.replace("\\", "/")}
    for cwd in cwds:
        try:
            names.add(os.path.relpath(target, cwd).replace("\\", "/"))
        except ValueError:  # Windows: cwd is on another drive
            continue
    alternatives = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![\w./-])(?:\./)?(?:{alternatives})(?![\w/-])(?!\.\w)")


def _writes(command: str, name: "re.Pattern[str]") -> bool:
    """True when ``command`` may have written a file ``name`` matches. A plain read does not."""
    from coordinator_core.write_guards.record_run_own_edit import inplace_edit_paths

    shell, docs = _heredocs(command)
    if any(name.search(p) for p in inplace_edit_paths(shell)):
        return True
    for target in re.findall(r"""(?<![<>=-])>{1,2}\|?[ \t]*("[^"\n]*"|'[^'\n]*'|[^\s;&|<>()]+)""", shell):
        if name.search(target.strip("\"'")):
            return True
    for segment in re.split(r"[;&|\n]+", shell):
        words = [w.strip("\"'") for w in segment.split()]
        if not words:
            continue
        program = os.path.basename(words[0])
        rest = words[1:]
        if program in ("tee", "rm", "mv", "truncate", "patch") and any(name.search(w) for w in rest):
            return True
        if program in ("cp", "install") and rest and name.search(rest[-1]):
            return True
        if program == "git" and rest[:1] and rest[0] in ("apply", "checkout", "restore") and name.search(segment):
            return True
    mentioned = bool(name.search(command))
    for opening, body in docs:
        if _INTERPRETER_RE.search(opening):
            if mentioned and _CODE_WRITES_RE.search(body):
                return True
        elif _SHELL_RE.search(opening) and _writes(body, name):
            return True
        elif re.search(r"\b(?:git[ \t]+apply|patch)\b", opening) and name.search(body):
            return True
    return mentioned and bool(_INTERPRETER_RE.search(shell)) and bool(re.search(r"[ \t]-[ce]\b", shell)) and bool(
        _CODE_WRITES_RE.search(shell)
    )


def _shell_calls(transcript: Path) -> List[Tuple[str, str]]:
    """``(command, cwd)`` of each Bash call in ``transcript``."""
    calls: List[Tuple[str, str]] = []
    with open(transcript, "rb") as handle:
        for line in handle:
            if b'"tool_use"' not in line or b'"Bash"' not in line:
                continue
            try:
                row = json.loads(line)
                content = (row.get("message") or {}).get("content")
            except (ValueError, AttributeError):
                continue
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Bash":
                    command = (block.get("input") or {}).get("command")
                    if isinstance(command, str):
                        calls.append((command, str(row.get("cwd") or "")))
    return calls


def shell_writes(root: Path, run_id: str, paths: Sequence[str]) -> Set[str]:
    """The ``paths`` a shell command of one of the run's agents (row executor or fix leg) may have written.

    The agents are those bound to the run's lineage or logged as a miss for it; only their transcripts are read.
    Naming a path claims no hunk of it. Never raises."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
    from coordinator_core.ops.dispatch_emit.resume_gate import _owners

    found: Set[str] = set()
    try:
        lineage = sorted(own_hunk_candidate._lineage_ids(root, run_id))
        agents: Set[str] = set(_missed_agents(root, run_id, paths))
        sessions: Set[str] = set()
        for member in lineage:
            agents |= run_write_prints._bound_agents(root, member)
            sessions |= _owners(read_run_stage(root, member) or {})
    except Exception:  # noqa: BLE001 -- no run record to read names nothing
        return found
    for agent in sorted(agents):
        try:
            hit = next(
                (h for sid in sorted(sessions) if (h := run_write_prints.workflow_owner(root, sid, agent, lineage))),
                None,
            )
            if hit is None or (hit[0] not in lineage and agent not in run_write_prints._bound_agents(root, run_id)):
                continue
            for command, cwd in _shell_calls(hit[1]):
                cwds = [cwd or str(root)]
                for target in _CD_RE.findall(command):
                    cwds.append(os.path.normpath(os.path.join(cwds[-1], os.path.expanduser(target.strip("\"'")))))
                found.update(p for p in paths if p not in found and _writes(command, _named(p, root, cwds)))
        except Exception:  # noqa: BLE001 -- one unreadable transcript names nothing
            continue
    return found
