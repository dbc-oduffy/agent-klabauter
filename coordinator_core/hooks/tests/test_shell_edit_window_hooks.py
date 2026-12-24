"""A shell call driven through event_dispatch lands its edit in the right run's journal, spawning nothing."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.bash_guards import dispatch as bash_dispatch
from coordinator_core.git import git_objects
from coordinator_core.hooks import event_dispatch
from coordinator_core.ops.dispatch_emit import hand_edit_record, own_edit_journal, run_token, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.write_guards import _repo_root

A, B = "runA", "runB"
BASE = b"one\ntwo\nthree\n"
EDITED = b"one\n2\nthree\n"
COMMAND = "sed -i s/two/2/ src/a.py"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    for sub in (".git/objects", ".git/refs", "src", "state"):
        (root / sub).mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / "src" / "a.py").write_bytes(BASE)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(_repo_root, "resolve_repo_root", lambda cwd=None: str(root))
    records = [{"run_id": A, "session_id": "S1"}, {"run_id": B, "session_id": "S1"}]
    monkeypatch.setattr(run_token, "live_records", lambda r: iter(records))
    run_write_prints.bind_leg(root, A, "agentA")
    run_write_prints.bind_leg(root, B, "agentB")

    def no_spawn(*args, **kwargs):
        raise AssertionError(f"subprocess started: {args[:1]}")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    monkeypatch.setattr(os, "system", no_spawn)
    return root


def _send(root: Path, event: str, call: str, command: str = COMMAND, tool: str = "Bash", **extra) -> None:
    payload = {
        "hook_event_name": event, "session_id": "S1", "agent_id": "agentA", "cwd": str(root),
        "tool_name": tool, "tool_use_id": call, "tool_input": {"command": command},
    }
    if event == "PostToolUse":
        payload["tool_response"] = {"stdout": "", "stderr": ""}
    if event == "SubagentStop":
        for key in ("tool_name", "tool_use_id", "tool_input"):
            del payload[key]
    payload.update(extra)
    event_dispatch.dispatch_event(payload)


def _replayed(root: Path, run: str = A) -> bytes:
    return own_edit_journal.replay(BASE, own_edit_journal.entries(record_dir(root, run)).get("src/a.py", []))


def _lines(root: Path, run: str = A) -> list:
    return own_edit_journal.entries(record_dir(root, run)).get("src/a.py", [])


@pytest.mark.parametrize("platform", ["win32", "linux"])
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_pre_and_post_journal_the_edit_in_the_agents_run_only(
    repo: Path, monkeypatch: pytest.MonkeyPatch, platform: str, tool: str
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    _send(repo, "PreToolUse", "t1", tool=tool)
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PostToolUse", "t1", tool=tool)

    assert len(_lines(repo)) == 1
    assert _replayed(repo) == EDITED
    assert _lines(repo, B) == []
    assert run_write_prints.read(repo, A)["src/a.py"] is not None


def test_a_failed_command_is_settled_once_at_the_next_shell_call(repo: Path) -> None:
    _send(repo, "PreToolUse", "t1")
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PreToolUse", "t2", command="cat src/a.py")

    assert _replayed(repo) == EDITED
    _send(repo, "PostToolUse", "t2", command="cat src/a.py")
    _send(repo, "SubagentStop", "")
    assert len(_lines(repo)) == 1


def test_a_failed_command_is_settled_at_subagent_stop(repo: Path) -> None:
    _send(repo, "PreToolUse", "t1")
    (repo / "src" / "a.py").write_bytes(EDITED)
    assert _lines(repo) == []

    _send(repo, "SubagentStop", "")

    assert _replayed(repo) == EDITED


def test_two_open_windows_journal_one_change_once(repo: Path) -> None:
    _send(repo, "PreToolUse", "t1")
    _send(repo, "PreToolUse", "t2")
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PostToolUse", "t2")
    _send(repo, "PostToolUse", "t1")

    assert len(_lines(repo)) == 1
    assert _replayed(repo) == EDITED


def test_a_change_two_runs_name_is_a_miss_with_its_hash_not_a_journal_line(repo: Path) -> None:
    _send(repo, "PreToolUse", "t1")
    _send(repo, "PreToolUse", "t2", agent_id="agentB")
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PostToolUse", "t1")

    assert _lines(repo) == [] and _lines(repo, B) == []
    misses = (record_dir(repo, A) / "own-edit-misses.jsonl").read_text(encoding="utf-8").splitlines()
    [miss] = [json.loads(line) for line in misses]
    assert miss["path"] == "src/a.py" and miss["sha"] == miss["blob"]


def test_a_background_call_stays_open_until_the_agent_stops(repo: Path) -> None:
    _send(repo, "PreToolUse", "t1")
    _send(repo, "PostToolUse", "t1", tool_response={"backgroundTaskId": "bg1abc"})
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "SubagentStop", "")

    assert _replayed(repo) == EDITED


def test_a_call_allowed_because_the_guard_chain_cannot_run_still_opens_a_window(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("chain defect")

    monkeypatch.setattr(bash_dispatch, "evaluate_payload_json", broken)
    _send(repo, "PreToolUse", "t1")
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PostToolUse", "t1")

    assert _replayed(repo) == EDITED


def test_an_agent_of_no_run_is_not_recorded(repo: Path) -> None:
    _send(repo, "PreToolUse", "t1", agent_id="stranger")
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PostToolUse", "t1", agent_id="stranger")
    _send(repo, "SubagentStop", "", agent_id="stranger")

    assert _lines(repo) == [] and _lines(repo, B) == []


def _index(root: Path, rel: str) -> None:
    """A version-2 index holding `rel` as it is on disk, so a swept file has a before image."""
    data, st = (root / rel).read_bytes(), os.stat(root / rel)
    sha = git_objects.write_object(root / ".git", b"blob", data)
    sec, nsec = divmod(st.st_mtime_ns, 1_000_000_000)
    name = rel.encode()
    entry = struct.pack(">10I", 0, 0, sec, nsec, 0, 0, 0o100644, 0, 0, len(data))
    entry += bytes.fromhex(sha) + struct.pack(">H", len(name)) + name
    entry += b"\0" * (8 - len(entry) % 8)
    (root / ".git" / "index").write_bytes(b"DIRC" + struct.pack(">II", 2, 1) + entry + b"\0" * 20)


def _misses(root: Path, run: str) -> list:
    log = record_dir(root, run) / "own-edit-misses.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


@pytest.mark.parametrize("first", [A, B])
@pytest.mark.parametrize("rel, again", [("src/a.py", False), ("docs/n.md", False), ("src/a.py", True)])
def test_an_unproven_change_under_overlapping_runs_is_a_miss_in_both_and_in_no_journal(
    repo: Path, monkeypatch: pytest.MonkeyPatch, first: str, rel: str, again: bool
) -> None:
    """A runs an opaque command that names nothing, B names `rel`; `docs/` is outside what A sweeps."""
    target = repo / rel
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(BASE)
    _index(repo, rel)
    calls = {
        A: {"call": "t1", "command": "python tool.py"},
        B: {"call": "t2", "command": f"sed -i s/two/2/ {rel}", "agent_id": "agentB"},
    }

    def broken(*args, **kwargs):
        raise RuntimeError("chain defect")

    # the guard chain starts git for an interpreter command; an unrunnable chain allows the call.
    monkeypatch.setattr(bash_dispatch, "evaluate_payload_json", broken)
    for run in (A, B):
        _send(repo, "PreToolUse", **calls[run])
    target.write_bytes(EDITED)

    _send(repo, "PostToolUse", **calls[first])
    if again:
        target.write_bytes(b"one\n2\n3\n")
    _send(repo, "PostToolUse", **calls[B if first == A else A])

    for run, other in ((A, B), (B, A)):
        assert own_edit_journal.entries(record_dir(repo, run)).get(rel, []) == []
        rows = _misses(repo, run)
        assert rows and all(row["path"] == rel and other in row["reason"] for row in rows)
        assert len({row["sha"] for row in rows}) == len(rows)
        if not again:
            assert len(rows) == 1


def test_an_agent_bound_to_several_runs_leaves_a_miss_in_each_and_no_journal_line(repo: Path) -> None:
    run_write_prints.bind_leg(repo, A, "torn")
    run_write_prints.bind_leg(repo, B, "torn")
    _send(repo, "PreToolUse", "t1", agent_id="torn")
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PostToolUse", "t1", agent_id="torn")
    _send(repo, "SubagentStop", "", agent_id="torn")

    assert _lines(repo) == [] and _lines(repo, B) == []
    for run in (A, B):
        misses = (record_dir(repo, run) / "own-edit-misses.jsonl").read_text(encoding="utf-8").splitlines()
        [miss] = [json.loads(line) for line in misses]
        assert (miss["path"], miss["reason"]) == ("src/a.py", "unattributed: run ambiguous")
        assert miss["sha"] == miss["blob"]


OPAQUE = "python tool.py"


@pytest.fixture
def unguarded(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    def broken(*args, **kwargs):
        raise RuntimeError("chain defect")

    # the guard chain starts git for an interpreter command; an unrunnable chain allows the call.
    monkeypatch.setattr(bash_dispatch, "evaluate_payload_json", broken)
    _index(repo, "src/a.py")
    return repo


@pytest.mark.parametrize("tool, command", [
    ("Bash", "rm src/a.py"), ("Bash", "git rm -q src/a.py"), ("PowerShell", "Remove-Item src/a.py"),
])
def test_a_file_a_shell_call_deletes_is_recorded_as_the_runs_deletion(unguarded: Path, tool: str, command: str) -> None:
    _send(unguarded, "PreToolUse", "t1", command, tool=tool)
    (unguarded / "src" / "a.py").unlink()
    _send(unguarded, "PostToolUse", "t1", command, tool=tool)

    assert hand_edit_record.deleted_paths(record_dir(unguarded, A)) == {"src/a.py"}
    assert hand_edit_record.deleted_paths(record_dir(unguarded, B)) == set()


def _edit(root: Path, event: str, call: str, new: str = "2", **extra) -> None:
    _send(
        root, event, call, tool="Edit",
        tool_input={"file_path": str(root / "src" / "a.py"), "old_string": "two", "new_string": new}, **extra,
    )


OTHERS = [
    {"session_id": "S1", "agent_id": ""}, {"session_id": "S9", "agent_id": ""}, {"session_id": "S9", "agent_id": "x"},
]


@pytest.mark.parametrize("other", OTHERS)
def test_an_edit_by_a_session_or_agent_outside_the_run_is_never_credited_to_an_opaque_call(
    unguarded: Path, other: dict
) -> None:
    repo = unguarded
    _send(repo, "PreToolUse", "t1", OPAQUE)
    _edit(repo, "PreToolUse", "h1", **other)
    (repo / "src" / "a.py").write_bytes(b"one\n2\nhand\n")
    _edit(repo, "PostToolUse", "h1", **other)
    _send(repo, "PostToolUse", "t1", OPAQUE)

    assert [e for e in _lines(repo) if e.get("agent_id") == "agentA"] == []
    assert any(row["path"] == "src/a.py" and "overlapping write of session" in row["reason"] for row in _misses(repo, A))


@pytest.mark.parametrize("other", OTHERS)
@pytest.mark.parametrize("closed", [False, True])
def test_a_shell_call_by_a_session_or_agent_outside_the_run_makes_the_change_ambiguous(
    unguarded: Path, other: dict, closed: bool
) -> None:
    repo = unguarded
    _send(repo, "PreToolUse", "h1", OPAQUE, **other)
    _send(repo, "PreToolUse", "t1", OPAQUE)
    (repo / "src" / "a.py").write_bytes(EDITED)
    if closed:
        _send(repo, "PostToolUse", "h1", OPAQUE, **other)
    _send(repo, "PostToolUse", "t1", OPAQUE)

    assert _lines(repo) == []
    assert [row["path"] for row in _misses(repo, A)] == ["src/a.py"]


def _declare(root: Path, run: str, *writes: str, under: tuple = ()) -> None:
    home = record_dir(root, run)
    home.mkdir(parents=True, exist_ok=True)
    rows = [{"writes": list(writes), "writes_under": list(under)}]
    (home / "manifest.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")


def _beside_run_b(root: Path, command: str, own: str = "") -> None:
    """agentB's call is open before and after agentA's call changes src/a.py."""
    _send(root, "PreToolUse", "t2", command, agent_id="agentB")
    _send(root, "PreToolUse", "t1", own or OPAQUE)
    (root / "src" / "a.py").write_bytes(EDITED)
    _send(root, "PostToolUse", "t1", own or OPAQUE)
    _send(root, "PostToolUse", "t2", command, agent_id="agentB")


def test_a_run_that_does_not_declare_the_path_does_not_contest_it_and_is_recorded(unguarded: Path) -> None:
    repo = unguarded
    _declare(repo, A, "src/a.py")
    _declare(repo, B, "src/b.py", under=("pkg/",))

    _beside_run_b(repo, OPAQUE)

    assert _replayed(repo) == EDITED and _lines(repo, B) == []
    assert hand_edit_record.overlap_notes(repo, A, ["src/a.py"]) == [
        f"src/a.py: overlapped by run {B}, not declared there"
    ]


@pytest.mark.parametrize("why", [
    "declared", "declared_folder", "declared_glob", "named", "no_manifest", "own_run_undeclared", "own_run_only_reads_it",
])
def test_a_run_that_may_have_written_the_path_still_makes_it_ambiguous(unguarded: Path, why: str) -> None:
    repo, command, own = unguarded, OPAQUE, OPAQUE
    _declare(repo, A, "src/b.py" if why.startswith("own_run") else "src/a.py")
    if why == "own_run_only_reads_it":
        own = "cat src/a.py && grep two src/a.py && " + OPAQUE
    declared = {"declared": "src/a.py", "declared_glob": "src/*.py"}.get(why, "src/b.py")
    if why == "named":
        command = "python tool.py src/a.py"
    if why != "no_manifest":
        _declare(repo, B, declared, under=("src",) if why == "declared_folder" else ())

    _beside_run_b(repo, command, own)

    assert _lines(repo) == [] and _lines(repo, B) == []
    assert [row["path"] for row in _misses(repo, A)] == ["src/a.py"]


@pytest.mark.parametrize("own", ["declared", "written_by_name"])
@pytest.mark.parametrize("other", OTHERS)
def test_an_opaque_call_of_no_run_contests_a_path_the_run_declares_or_writes_by_name(
    unguarded: Path, other: dict, own: str
) -> None:
    repo, command = unguarded, OPAQUE
    if own == "declared":
        _declare(repo, A, "src/*.py")
    else:
        command += " src/a.py"
    _send(repo, "PreToolUse", "h1", OPAQUE, **other)
    _send(repo, "PreToolUse", "t1", command)
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PostToolUse", "t1", command)

    assert _lines(repo) == []
    note = hand_edit_record.shell_edit_note(repo, A, ["src/a.py"])
    assert f"overlapping shell command of session {other['session_id']}" in note, note


@pytest.mark.parametrize("before", ["reader", "ended", "other_file"])
def test_a_call_that_cannot_have_made_the_change_does_not_contest_it(unguarded: Path, before: str) -> None:
    repo, other = unguarded, OTHERS[1]
    if before == "reader":
        _send(repo, "PreToolUse", "h1", "cat src/a.py", **other)
    elif before == "ended":
        _edit(repo, "PreToolUse", "h1", **other)
        _edit(repo, "PostToolUse", "h1", **other)
    else:
        _send(repo, "PreToolUse", "h1", "sed -i s/x/y/ src/b.py", **other)
    _send(repo, "PreToolUse", "t1")
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PostToolUse", "t1")

    assert _replayed(repo) == EDITED


@pytest.mark.parametrize("tool", ["Bash", "Edit"])
@pytest.mark.parametrize("background", [False, True])
def test_a_window_ends_at_its_agents_next_call(unguarded: Path, tool: str, background: bool) -> None:
    """t1 failed (no PostToolUse) or runs in the background; what changes after the next call is not t1's."""
    repo = unguarded
    _send(repo, "PreToolUse", "t1", OPAQUE)
    if background:
        _send(repo, "PostToolUse", "t1", OPAQUE, tool_response={"backgroundTaskId": "bg1abc"})
    if tool == "Bash":
        _send(repo, "PreToolUse", "t2", "cat src/a.py")
    else:
        other = {"file_path": str(repo / "src" / "n.py"), "content": "n\n"}
        _send(repo, "PreToolUse", "t2", tool="Write", tool_input=other)
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "SubagentStop", "")

    assert _lines(repo) == []


def test_an_edit_the_run_itself_journaled_is_explained_even_beside_another_writer(unguarded: Path) -> None:
    repo = unguarded
    run_write_prints.bind_leg(repo, A, "agentA2")
    _send(repo, "PreToolUse", "h1", OPAQUE, **OTHERS[1])
    _send(repo, "PreToolUse", "t1", OPAQUE)
    _edit(repo, "PreToolUse", "e1", agent_id="agentA2")
    (repo / "src" / "a.py").write_bytes(EDITED)
    _send(repo, "PostToolUse", "t1", OPAQUE)

    assert len(_lines(repo)) == 1 and _misses(repo, A) == []
