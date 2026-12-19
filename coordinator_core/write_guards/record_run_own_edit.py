"""coordinator_core.write_guards.record_run_own_edit -- advisory edit-time recorder, never a verdict.

Appends each Write/Edit/MultiEdit a subagent makes for a live warp run to that run's own-edit journal
(``ops.dispatch_emit.own_edit_journal``), so a halt can rebuild the run's own delta of a shared path
from the hunks the run wrote rather than from a worktree snapshot.

A payload with no agent_id (an edit made in the session itself) is credited to agent ``em``: it is journaled
when ``resolve_run`` finds the run, else logged as a miss for the session's candidate runs.
The run is resolved by ``run_write_prints.resolve_run`` (session_id + agent_id + path, or the payload's
``run_id`` run link, which credits a leg of a session that neither minted nor drives a live run); a payload with
no session, no unique live run, or a path outside the repo records nothing. Each entry carries the
resolved ``run_id`` and the editing ``agent_id``. The guard always returns
None: it never denies and never adds context. NotebookEdit is not matched, so a notebook path has no
journal entry. A write by an agent of a known run (a linked run, a live run the session owns, or a run whose
``agent_runs.json`` binds the agent) that resolves to no run appends a named ``own-edit-miss`` line (run, path,
agent, reason) to that run's ``own-edit-misses.jsonl``; an agent of no known run logs nothing.
``check_bash`` logs the same miss for a shell in-place edit (`sed -i`, `perl -pi`) and journals nothing, since no hook
sees both the old and the new bytes.
Trap: PreToolUse sees intent, not outcome -- an edit another guard denies, or the user
rejects, is still journaled, so a replay consumer must cross-check the worktree.

PRIORITY is below every other advisory: the advisory phase stops at the first guard that fires, and
this one must run before it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

CLASS = "advisory"
MATCHERS = ["Write", "Edit", "MultiEdit"]
PRIORITY = 1
MISS_FILE = "own-edit-misses.jsonl"
MISS_KIND = "own-edit-miss"
EM_AGENT = "em"


def _relative(root: Path, file_path: str) -> Optional[str]:
    """``file_path`` as a forward-slash path under ``root``; None when blank or outside it."""
    if not file_path:
        return None
    candidate = Path(file_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        return candidate.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _fragments(tool_name: str, tool_input: Dict[str, Any]) -> Iterator[Tuple[str, str, str, bool]]:
    """``(kind, old, new, replace_all)`` per edit the tool call makes, in order."""
    if tool_name == "Write":
        content = tool_input.get("content")
        if isinstance(content, str):
            yield ("write", "", content, False)
        return
    pieces = tool_input.get("edits") if tool_name == "MultiEdit" else [tool_input]
    for piece in pieces if isinstance(pieces, list) else []:
        if not isinstance(piece, dict):
            continue
        old, new = piece.get("old_string"), piece.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            continue
        if old == "":
            yield ("write", "", new, False)
        else:
            yield ("edit", old, new, bool(piece.get("replace_all")))


def _log_miss(
    root: Path, session_id: str, agent_id: str, rel: str, link: Optional[str], payload: dict,
    *, reason: Optional[str] = None, runs: Optional[list] = None,
) -> None:
    """Append one ``own-edit-miss`` line per candidate run to that run's ``own-edit-misses.jsonl`` when the write of
    an agent of a known run could not be attributed (no live run, or several); an agent of no known run logs
    nothing. `runs` (``[(run_id, why)]``) replaces the candidate lookup and `reason` the default text. Never raises."""
    try:
        import json
        import time

        from coordinator_core.ops.dispatch_emit import run_write_prints
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        candidates = runs if runs is not None else run_write_prints.candidate_runs(root, session_id, agent_id, link)
        for run_id, why in candidates:
            directory = record_dir(root, run_id)
            directory.mkdir(parents=True, exist_ok=True)
            line = {
                "miss": MISS_KIND, "run_id": run_id, "path": rel, "agent_id": agent_id,
                "tool": str(payload.get("tool_name") or ""), "reason": reason or f"unattributed: run {why}",
                "at": time.time(),
            }
            with open(directory / MISS_FILE, "ab") as handle:
                handle.write((json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
    except Exception:  # noqa: BLE001 -- a miss log never reaches the edit
        return None


def check(payload: dict) -> None:
    """Journal the call's edits for the live run the subagent writes for; always returns None."""
    try:
        session_id = payload.get("session_id") or ""
        agent_id = payload.get("agent_id") or EM_AGENT
        tool_input = payload.get("tool_input")
        if not (session_id and isinstance(tool_input, dict)):
            return None
        from coordinator_core.write_guards import _repo_root

        root_text = _repo_root.resolve_repo_root(payload.get("cwd"))
        if not root_text:
            return None
        root = Path(root_text)
        rel = _relative(root, str(tool_input.get("file_path") or ""))
        if rel is None:
            return None
        from coordinator_core.ops.dispatch_emit.run_write_set import has_git_part

        if has_git_part(rel):
            return None
        from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        link = payload.get("run_id")
        run_id = run_write_prints.resolve_run(root, session_id, agent_id, rel, link if isinstance(link, str) else None)
        if run_id is None:
            _log_miss(root, session_id, agent_id, rel, link if isinstance(link, str) else None, payload)
            return None
        directory = record_dir(root, run_id)
        for kind, old, new, replace_all in _fragments(str(payload.get("tool_name") or ""), tool_input):
            own_edit_journal.append(directory, rel, kind, old, new, replace_all, run_id=run_id, agent_id=agent_id)
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the edit
        return None
    return None


_SEPARATORS = {";", "&&", "||", "|", "&", "\n"}


def _segments(command: str) -> Iterator[list]:
    """Argument lists of each simple command in `command`, split on shell separators; [] when unparsable."""
    import shlex

    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    try:
        tokens = list(lexer)
    except ValueError:
        return
    current: list = []
    for token in tokens:
        if token in _SEPARATORS or (token and set(token) <= set(";&|")):
            if current:
                yield current
            current = []
        else:
            current.append(token)
    if current:
        yield current


def inplace_edit_paths(command: str) -> list:
    """File arguments of every in-place edit in a shell `command`: `sed -i`/`--in-place` and `perl -i`/`-pi`.
    The first non-flag argument of `sed` is its script unless `-e`/`-f` supplied one. Static and best-effort."""
    found: list = []
    for argv in _segments(command):
        program = Path(argv[0]).name
        if program not in ("sed", "perl"):
            continue
        in_place = script_given = False
        files: list = []
        args = iter(argv[1:])
        for arg in args:
            if arg.startswith("--"):
                in_place = in_place or arg.startswith("--in-place")
                script_given = script_given or arg.startswith(("--expression", "--file"))
                if arg in ("--expression", "--file"):
                    next(args, None)
            elif arg.startswith("-") and len(arg) > 1:
                letters = arg[1:]
                flag_run = letters
                if program == "perl":
                    for index, char in enumerate(letters):
                        if char in "MmIeEdDxX":
                            flag_run = letters[:index]
                            break
                in_place = in_place or "i" in flag_run
                head = letters.split("i", 1)[0]
                if head.endswith(("e", "f")):
                    script_given = True
                    next(args, None)
            else:
                files.append(arg)
        if not in_place:
            continue
        if program == "sed" and not script_given and files:
            files = files[1:]
        found.extend(files)
    return found


def check_bash(payload: dict) -> None:
    """Log an ``own-edit-miss`` for each repo path a subagent edits in place from the shell (`sed -i`, `perl -pi`); always None.

    Nothing is journaled: a PreToolUse hook sees the command but not the post-edit bytes, a PostToolUse hook sees the
    new bytes but not the old, and a worktree replay of a co-hosted file would absorb a peer's hunks. The miss makes the
    checkpoint withhold the path. The miss goes to the run `resolve_run` finds, else to each candidate run.
    Not registered with the write-guard engine (it dispatches only Write/Edit/MultiEdit/NotebookEdit): a Bash
    dispatcher calls it."""
    try:
        session_id = payload.get("session_id") or ""
        agent_id = payload.get("agent_id") or ""
        tool_input = payload.get("tool_input")
        if not (session_id and agent_id and isinstance(tool_input, dict)):
            return None
        command = tool_input.get("command")
        if not isinstance(command, str) or not inplace_edit_paths(command):
            return None
        from coordinator_core.write_guards import _repo_root

        root_text = _repo_root.resolve_repo_root(payload.get("cwd"))
        if not root_text:
            return None
        root = Path(root_text)
        from coordinator_core.ops.dispatch_emit import run_write_prints
        from coordinator_core.ops.dispatch_emit.run_write_set import has_git_part

        link = payload.get("run_id")
        link = link if isinstance(link, str) else None
        for target in inplace_edit_paths(command):
            rel = _relative(root, target)
            if rel is None or has_git_part(rel):
                continue
            run_id = run_write_prints.resolve_run(root, session_id, agent_id, rel, link)
            _log_miss(
                root, session_id, agent_id, rel, link, payload,
                reason="in-place shell edit: bytes not journaled",
                runs=[(run_id, "live")] if run_id is not None else None,
            )
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the command
        return None
    return None
