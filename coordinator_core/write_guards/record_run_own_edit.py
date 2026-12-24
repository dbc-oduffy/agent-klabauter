"""coordinator_core.write_guards.record_run_own_edit -- advisory edit-time recorder, never a verdict.

Appends each Write/Edit/MultiEdit a subagent makes for a live warp run to that run's own-edit journal
(``ops.dispatch_emit.own_edit_journal``), so a halt can rebuild the run's own delta of a shared path
from the hunks the run wrote rather than from a worktree snapshot.

A payload with no agent_id (an edit made in the session itself) is credited to agent ``em``.
The run is decided by ``run_write_prints.attribute`` (session_id + agent_id + path, plus the payload's ``run_id``
run link, which credits a leg of a session that neither minted nor drives a live run); a payload with no session,
no run the evidence names, or a path outside the repo journals nothing. Each entry carries the
resolved ``run_id`` and the editing ``agent_id``. The guard always returns
None: it never denies and never adds context. A subagent's NotebookEdit opens a window over the notebook;
``close_notebook_window`` (PostToolUse) journals it as the call's own edit. A call with no successful
PostToolUse is settled at the agent's next shell call, notebook call or SubagentStop, and is then not proven.
A write ``run_write_prints.attribute`` cannot credit appends a named ``own-edit-miss`` line (run,
path, agent, reason, ``sha``, ``text`` or ``blob``) to each run it names; an agent of no run logs nothing.
Shell calls are covered by ``open_shell_window`` (PreToolUse), ``close_shell_window`` (PostToolUse) and
``settle_shell_windows`` (SubagentStop) over ``ops.dispatch_emit.shell_edit_window``. The session itself and an
agent of no run get no window; their edits and commands are logged there (``note_writer``), so no run is credited
with a change they may have made.
Trap: PreToolUse sees intent, not outcome -- an edit another guard denies, or the user
rejects, is still journaled, so a replay consumer must cross-check the worktree.

PRIORITY is below every other advisory: the advisory phase stops at the first guard that fires, and
this one must run before it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, NamedTuple, Optional, Tuple

CLASS = "advisory"
MATCHERS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]
PRIORITY = 1
MISS_FILE = "own-edit-misses.jsonl"
MISS_KIND = "own-edit-miss"
EM_AGENT = "em"
#: the window key of an agent whose run is not decided; its changes are only ever misses.
UNRESOLVED_RUN = "unattributed"
MISS_TEXT_MAX = 4096
#: how far back a window miss looks for its own earlier row.
MISS_TAIL_MAX = 256 * 1024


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


def _miss_payload(root: Path, text: Optional[str], blob: Optional[str], sha: Optional[str], rows: int) -> dict:
    """The ``sha`` and ``text``/``blob`` fields of a miss row. Text over ``MISS_TEXT_MAX`` bytes, or shared by
    several rows, is stored once in the object store and named by blob id."""
    fields: dict = {}
    if text is not None:
        data = text.encode("utf-8", "surrogateescape")
        from coordinator_core.ops.dispatch_emit import kept_work

        sha = sha or kept_work.blob_sha(data)
        if len(data) <= MISS_TEXT_MAX and rows <= 1:
            fields["text"] = text
        elif blob is None:
            try:
                from coordinator_core.git import git_objects
                from coordinator_core.git.git_dir import resolve_git_common_dir

                blob = git_objects.write_object(resolve_git_common_dir(root), b"blob", data)
            except Exception:  # noqa: BLE001 -- the row still carries the hash
                blob = None
    if sha is not None:
        fields["sha"] = sha
    if blob is not None:
        fields["blob"] = blob
    return fields


def log_miss(
    root: Path, session_id: str, agent_id: str, rel: str, link: Optional[str], payload: dict,
    *, reason: Optional[str] = None, runs: Optional[list] = None,
    sha: Optional[str] = None, text: Optional[str] = None, blob: Optional[str] = None,
) -> None:
    """Append one ``own-edit-miss`` line per run of `runs` (``[(run_id, why)]``, else the candidate runs) to that
    run's ``own-edit-misses.jsonl``; no run, no line. `reason` replaces the default text. `text` is the new text
    and `blob` an object-store id; the row carries ``sha`` and one of them. Never raises."""
    try:
        import json
        import time

        from coordinator_core.ops.dispatch_emit import run_write_prints
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        candidates = runs if runs is not None else run_write_prints.candidate_runs(root, session_id, agent_id, link)
        if not candidates:
            return None
        body = _miss_payload(root, text, blob, sha, len(candidates))
        for run_id, why in candidates:
            directory = record_dir(root, run_id)
            directory.mkdir(parents=True, exist_ok=True)
            line = {
                "miss": MISS_KIND, "run_id": run_id, "path": rel, "agent_id": agent_id,
                "tool": str(payload.get("tool_name") or ""), "reason": reason or f"unattributed: run {why}",
                "at": time.time(), **body,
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
        if payload.get("tool_name") == "NotebookEdit":
            _open_notebook_window(payload)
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
        link = link if isinstance(link, str) else None
        run_id, misses = run_write_prints.attribute(root, session_id, agent_id, rel, link)
        _note_edit(root, payload, session_id, agent_id, run_id, rel)
        if run_id is None:
            if misses:
                texts = [new for _, _, new, _ in _fragments(str(payload.get("tool_name") or ""), tool_input)]
                log_miss(root, session_id, agent_id, rel, link, payload, runs=misses, text="".join(texts))
            return None
        directory = record_dir(root, run_id)
        for kind, old, new, replace_all in _fragments(str(payload.get("tool_name") or ""), tool_input):
            steps = None
            if kind == own_edit_journal.KIND_WRITE:
                from coordinator_core.ops.dispatch_emit import shell_edit_window

                steps = shell_edit_window.whole_write_entries(root, run_id, rel, new)
            for entry in [{"kind": kind, "old": old, "new": new, "replace_all": replace_all}] if steps is None else steps:
                own_edit_journal.append(
                    directory, rel, entry["kind"], entry["old"], entry["new"], entry["replace_all"],
                    run_id=run_id, agent_id=agent_id,
                )
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the edit
        return None
    return None


def _call_id(payload: dict) -> str:
    value = payload.get("tool_use_id")
    return value if isinstance(value, str) else ""


def _note_edit(root: Path, payload: dict, session_id: str, agent_id: str, run_id: Optional[str], rel: str) -> None:
    """End the agent's open shell windows, then log this edit as a write other runs' windows must not claim. An
    edit made in the session itself is logged for no run: it is a hand edit even where it is journaled."""
    from coordinator_core.ops.dispatch_emit import shell_edit_window

    if run_id is not None and agent_id != EM_AGENT:
        link = payload.get("run_id")
        leg = _ShellLeg(root, session_id, agent_id, link if isinstance(link, str) else None, run_id, [])
        _apply(leg, payload, shell_edit_window.settle_windows(root, run_id, agent_id, final=True))
    shell_edit_window.note_writer(
        root, session_id, "" if agent_id == EM_AGENT else agent_id, _call_id(payload),
        run_id if run_id is not None and agent_id != EM_AGENT else "", [rel],
    )


def end_write(payload: dict) -> None:
    """PostToolUse(Write|Edit|MultiEdit): the call has written, so later windows need not fear it. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import shell_edit_window
        from coordinator_core.write_guards import _repo_root

        root, session_id = _repo_root.resolve_repo_root(payload.get("cwd")), payload.get("session_id")
        if root and session_id and _call_id(payload):
            shell_edit_window.end_writer(Path(root), session_id, payload.get("agent_id") or "", _call_id(payload))
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the edit
        return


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


class _ShellLeg(NamedTuple):
    root: Path
    session_id: str
    agent_id: str
    link: Optional[str]
    run_id: str
    misses: list


def _shell_leg(payload: dict) -> Optional[_ShellLeg]:
    """The run a subagent's shell call writes for, or the runs it owes a miss; None for the session itself and
    an agent of no run."""
    session_id = payload.get("session_id") or ""
    agent_id = payload.get("agent_id") or ""
    if not (session_id and agent_id):
        return None
    from coordinator_core.write_guards import _repo_root

    root_text = _repo_root.resolve_repo_root(payload.get("cwd"))
    if not root_text:
        return None
    from coordinator_core.ops.dispatch_emit import run_write_prints

    link = payload.get("run_id")
    link = link if isinstance(link, str) else None
    run_id, misses = run_write_prints.attribute(Path(root_text), session_id, agent_id, "", link)
    if run_id is None and not misses:
        return None
    return _ShellLeg(Path(root_text), session_id, agent_id, link, run_id or UNRESOLVED_RUN, misses)


def _has_miss(root: Path, run_id: str, rel: str, sha: Optional[str]) -> bool:
    """Whether the tail of the run's miss file already holds a row for `rel` at `sha`."""
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if sha is None:
        return False
    try:
        with open(record_dir(root, run_id) / MISS_FILE, "rb") as handle:
            handle.seek(max(0, handle.seek(0, 2) - MISS_TAIL_MAX))
            lines = handle.read().splitlines()
    except OSError:
        return False
    for line in lines:
        if sha.encode("ascii") in line:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("path") == rel and row.get("sha") == sha:
                return True
    return False


def _log_window_miss(leg: _ShellLeg, payload: dict, out, run_id: str, reason: str) -> None:
    """One miss row per run, path and hash."""
    if not _has_miss(leg.root, run_id, out.path, out.after_sha):
        log_miss(
            leg.root, leg.session_id, leg.agent_id, out.path, leg.link, payload,
            reason=reason, runs=[(run_id, "live")], sha=out.after_sha, blob=out.after_sha,
        )


def _apply(leg: _ShellLeg, payload: dict, outcomes: list) -> None:
    """Journal and print each credited path once; log every other change as a miss, for the contending run
    too when its own windows will not."""
    from coordinator_core.ops.dispatch_emit import hand_edit_record, own_edit_journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if leg.misses:
        for path, sha in dict.fromkeys((out.path, out.after_sha) for out in outcomes):
            log_miss(
                leg.root, leg.session_id, leg.agent_id, path, leg.link, payload,
                runs=leg.misses, sha=sha, blob=sha,
            )
        return
    directory = record_dir(leg.root, leg.run_id)
    credited: list = []
    for out in outcomes:
        if not out.credited:
            _log_window_miss(leg, payload, out, leg.run_id, out.reason)
            if out.contender_owed and out.contender != UNRESOLVED_RUN:
                _log_window_miss(leg, payload, out, out.contender, f"overlapping window of run {leg.run_id}")
            continue
        # two open windows of one agent both report a change; the older one comes first and covers it.
        if out.path in credited:
            continue
        credited.append(out.path)
        if out.beside and out.reason != "already journaled":
            hand_edit_record.record_overlap(directory, out.path, out.beside)
        if out.after_sha is None and out.reason == "deleted":
            hand_edit_record.record_deletion(directory, out.path, agent_id=leg.agent_id, session_id=leg.session_id)
        for entry in out.entries:
            own_edit_journal.append(
                directory, out.path, entry["kind"], entry["old"], entry["new"], entry["replace_all"],
                run_id=leg.run_id, agent_id=leg.agent_id,
            )
    if credited:
        run_write_prints.record(leg.root, leg.run_id, credited)


def _open_notebook_window(payload: dict) -> None:
    """The harness serializes the notebook, so its new bytes are only known after the call: keep the before
    image for ``close_notebook_window``, else the next settle."""
    tool_use_id = payload.get("tool_use_id")
    if not (isinstance(tool_use_id, str) and tool_use_id):
        return
    from coordinator_core.ops.dispatch_emit.run_write_set import has_git_part
    from coordinator_core.write_guards import _repo_root

    leg = _shell_leg(payload)
    root_text = str(leg.root) if leg is not None else _repo_root.resolve_repo_root(payload.get("cwd"))
    rel = _relative(Path(root_text), str(payload["tool_input"].get("notebook_path") or "")) if root_text else None
    if rel is None or has_git_part(rel):
        return
    if leg is None:
        agent_id = payload.get("agent_id") or EM_AGENT
        _note_edit(Path(root_text), payload, str(payload.get("session_id")), agent_id, None, rel)
        return
    from coordinator_core.ops.dispatch_emit import shell_edit_window

    _apply(leg, payload, shell_edit_window.settle_windows(leg.root, leg.run_id, leg.agent_id, final=True))
    shell_edit_window.open_window(
        leg.root, leg.run_id, leg.agent_id, tool_use_id, "", str(leg.root),
        timeout_ms=int(shell_edit_window.BACKGROUND_TTL_S * 1000), files=[rel],
    )


def close_notebook_window(payload: dict) -> None:
    """PostToolUse(NotebookEdit): journal what this call changed, as the call's own edit. A response carrying
    an ``error`` wrote nothing, so its window is left for the unproven settle. Never raises."""
    try:
        tool_use_id = payload.get("tool_use_id")
        response = payload.get("tool_response")
        if not (isinstance(tool_use_id, str) and tool_use_id):
            return
        if isinstance(response, dict) and response.get("error"):
            return
        leg = _shell_leg(payload)
        if leg is None:
            return
        from coordinator_core.ops.dispatch_emit import shell_edit_window

        _apply(leg, payload, shell_edit_window.close_window(leg.root, leg.run_id, leg.agent_id, tool_use_id))
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the edit
        return


def open_shell_window(payload: dict) -> None:
    """PreToolUse(Bash|PowerShell), allowed calls only: settle the agent's older windows, then record the
    before image of this call. Never raises."""
    try:
        tool_input = payload.get("tool_input")
        tool_use_id = payload.get("tool_use_id")
        if not (isinstance(tool_input, dict) and isinstance(tool_use_id, str) and tool_use_id):
            return
        command = tool_input.get("command")
        if not isinstance(command, str) or not command:
            return
        from coordinator_core.ops.dispatch_emit import shell_edit_window

        timeout = tool_input.get("timeout")
        leg = _shell_leg(payload)
        if leg is None:
            from coordinator_core.write_guards import _repo_root

            root, session_id = _repo_root.resolve_repo_root(payload.get("cwd")), payload.get("session_id")
            if root and session_id:
                shell_edit_window.note_writer(
                    Path(root), session_id, payload.get("agent_id") or "", tool_use_id, command=command,
                    cwd=str(payload.get("cwd") or root), timeout_ms=timeout if isinstance(timeout, int) else None,
                )
            return
        _apply(leg, payload, shell_edit_window.settle_windows(leg.root, leg.run_id, leg.agent_id, final=True))
        shell_edit_window.open_window(
            leg.root, leg.run_id, leg.agent_id, tool_use_id, command, str(payload.get("cwd") or leg.root),
            timeout_ms=timeout if isinstance(timeout, int) else None,
        )
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the command
        return


def close_shell_window(payload: dict) -> None:
    """PostToolUse(Bash|PowerShell): settle the agent's older windows, then close this call's. A background
    or timed-out call keeps its window open. Never raises."""
    try:
        tool_use_id = payload.get("tool_use_id")
        if not (isinstance(tool_use_id, str) and tool_use_id):
            return
        from coordinator_core.ops.dispatch_emit import shell_edit_window

        tool_input, response = payload.get("tool_input"), payload.get("tool_response")
        still_running = bool(
            (isinstance(tool_input, dict) and tool_input.get("run_in_background") is True)
            or (isinstance(response, dict) and response.get("backgroundTaskId"))
        )
        leg = _shell_leg(payload)
        if leg is None:
            if not still_running:
                end_write(payload)
            return
        _apply(leg, payload, shell_edit_window.settle_windows(
            leg.root, leg.run_id, leg.agent_id, exclude_call=tool_use_id
        ))
        _apply(leg, payload, shell_edit_window.close_window(
            leg.root, leg.run_id, leg.agent_id, tool_use_id, still_running=still_running
        ))
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the command
        return


def settle_shell_windows(payload: dict) -> None:
    """SubagentStop: settle and end every window the agent left open. Never raises."""
    try:
        leg = _shell_leg(payload)
        if leg is None:
            return
        from coordinator_core.ops.dispatch_emit import shell_edit_window

        _apply(leg, payload, shell_edit_window.settle_windows(leg.root, leg.run_id, leg.agent_id, final=True))
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the agent
        return
