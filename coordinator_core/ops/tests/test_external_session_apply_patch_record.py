"""An apply_patch PostToolUse leaves one edit record per file, under the session that made the edit."""
import json
import subprocess

import pytest

from coordinator_core.host_hooks.codex_tools import patch_targets
from coordinator_core.ops import external_session as op
from coordinator_core.testing import git_setup

SID = "11111111-2222-3333-4444-555555555555"
# The three header kinds and a move, as Codex 0.180 sent them.
PATCH = ("*** Begin Patch\n*** Add File: new.txt\n+*** Add File: not-a-header.txt\n*** Update File: sub/old.txt\n@@\n-two\n+three\n"
         "*** Update File: mv.txt\n*** Move to: moved.txt\n@@\n-keep\n+kept\n*** Delete File: gone.txt\n*** End Patch")
FILES = ["new.txt", "sub/old.txt", "mv.txt", "moved.txt", "gone.txt"]


def _payload(cwd, command=PATCH):
    return {"session_id": SID, "cwd": str(cwd), "tool_name": "apply_patch", "tool_input": {"command": command},
            "tool_response": "Exit code: 0\nSuccess."}


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    git_setup.run(["git", "init", "-q", str(root)], check=True)
    for name in ("new.txt", "sub/old.txt", "moved.txt"):
        (root / name).write_text("x\n", encoding="utf-8")
    return root


def _records(root):
    rows = [json.loads(line) for path in root.rglob("touch-record.jsonl") for line in path.read_text(encoding="utf-8").splitlines()]
    return [(row["sid"], row["path"]) for row in rows]


def test_every_file_of_an_applied_patch_is_recorded_for_its_session(repo):
    reply = op.handle({"event": "PostToolUse", "payload": _payload(repo), "env": {}, "caller_pid": 4242})
    assert reply == {"output": {}, "notices": []}
    assert _records(repo) == [(SID, name) for name in FILES]


def test_a_failed_record_is_a_notice_not_an_error(repo, monkeypatch):
    from coordinator_core.hooks import track_touched_files

    async def broken(*_args, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(track_touched_files, "record_patched_file", broken)
    reply = op.handle({"event": "PostToolUse", "payload": _payload(repo), "env": {}, "caller_pid": 4242})
    assert reply == {"output": {}, "notices": ["apply_patch edit record unavailable: OSError: disk full"]}


def test_a_large_patch_names_all_its_files_and_a_relative_path_needs_a_cwd(tmp_path):
    many = "*** Begin Patch\n" + "".join(f"*** Add File: f{i}.txt\n+x\n" for i in range(40)) + "*** End Patch"
    assert patch_targets(_payload(tmp_path, many)) == [str(tmp_path / f"f{i}.txt") for i in range(40)]
    assert patch_targets({**_payload(tmp_path), "cwd": ""}) == []
    assert patch_targets({"tool_input": None}) == []


def test_a_patch_starts_no_process_for_files_that_are_gone_linked_or_not_ascii(repo, tmp_path, monkeypatch):
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(repo, target_is_directory=True)
        (repo / "link.txt").symlink_to(repo / "new.txt")
    except OSError as exc:  # external-constraint: Windows makes links only with a privilege
        pytest.skip(f"symlinks unavailable: {exc}")

    def started(*_args, **_kw):
        raise AssertionError("a process was started")

    monkeypatch.setattr(subprocess, "Popen", started)
    names = ["gone.txt", "caf\u00e9.md", "link.txt", "sub/old.txt"]
    patch = "*** Begin Patch\n" + "".join(f"*** Delete File: {name}\n" for name in names) + "*** End Patch"
    reply = op.handle({"event": "PostToolUse", "payload": _payload(linked, patch), "env": {}, "caller_pid": 4242})
    assert reply == {"output": {}, "notices": []}
    assert _records(repo) == [(SID, name) for name in names]
