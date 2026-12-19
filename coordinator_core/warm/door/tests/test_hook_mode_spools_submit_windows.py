"""The Windows door.exe spools a `hooks.submit_engine_ask` payload when the engine cannot take it.

Windows twin of `test_hook_mode_spools_submit.py`. Pins both sides of the decision on
the engine-unreachable hook path: an ask is kept as one spool entry and the deny reason
opens `coordinator: SPOOLED as <id>`; when the spool cannot be written the deny opens
`coordinator: NOT SPOOLED`; any other op on the same path is passed loudly and writes
nothing. Skips off Windows.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.warm.tests.door_test_support import (
    WINDOWS_ONLY,
    door_under_default_name,
    make_stub_engine_root,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.warm_tier,
    WINDOWS_ONLY,
]

_ASK = "hooks.submit_engine_ask"
_OTHER = "hooks.preuse_bash_dispatch"
_SILENT_COLD = "import sys\nsys.stdin.read()\nsys.exit(1)\n"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    return repo


def _payload(repo: Path, tool_use_id: str | None = "toolu_1", said: str = "the PM said") -> bytes:
    body = {
        "hook_event_name": "PreToolUse",
        "session_id": "sess-1",
        "cwd": str(repo / "sub"),
        "tool_name": "Bash",
        "tool_input": {"command": f'engine-ask submit "{said} hi"'},
    }
    if tool_use_id:
        body["tool_use_id"] = tool_use_id
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _run(root: Path, repo: Path, payload: bytes, op: str = _ASK):
    door = door_under_default_name(root)
    (root / "coordinator" / "bin" / "coordinator-invoke.py").write_text(_SILENT_COLD, encoding="utf-8")
    env = dict(os.environ)
    env.update(COORDINATOR_DOOR_ENGINE_ROOT=str(root), COORDINATOR_DOOR_STDIN_MODE="hook")
    return subprocess.run(
        [str(door), op], input=payload, capture_output=True, env=env, cwd=str(repo), timeout=60,
        **no_console_creationflags(),
    )


def _spool_files(repo: Path) -> list[Path]:
    spool = repo / ".coordinator-local" / "ask-spool"
    return sorted(spool.iterdir()) if spool.is_dir() else []


def _assert_spooled(proc, repo: Path, payload: bytes) -> str:
    assert proc.returncode == 0, proc.stderr
    files = _spool_files(repo)
    assert len(files) == 1
    entry = files[0]
    header_line, _, raw = entry.read_bytes().partition(b"\n")
    assert raw == payload
    header = json.loads(header_line)
    assert header["op"] == _ASK
    assert header["session_id"] == "sess-1"
    assert re.fullmatch(r"[0-9a-f]{16}", header["spool_id"])
    assert entry.name == header["spool_id"] + ".json"
    body = json.loads(proc.stdout.decode("utf-8"))
    hso = body["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert hso["permissionDecisionReason"].startswith(f"coordinator: SPOOLED as {header['spool_id']}")
    assert "updatedInput" not in hso
    for text in (body["systemMessage"], hso["additionalContext"]):
        assert f"SPOOLED as {header['spool_id']}" in text
        assert "ask_spool.withdraw" in text
    return header["spool_id"]


def test_an_unreachable_engine_spools_the_ask(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    repo = _repo(tmp_path)
    payload = _payload(repo)
    _assert_spooled(_run(root, repo, payload), repo, payload)


def test_the_same_ask_twice_is_one_entry(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    repo = _repo(tmp_path)
    payload = _payload(repo)
    spool_id = _assert_spooled(_run(root, repo, payload), repo, payload)
    second = _run(root, repo, payload)
    assert second.returncode == 0
    assert [p.name for p in _spool_files(repo)] == [spool_id + ".json"]
    assert f"SPOOLED as {spool_id}" in json.loads(second.stdout)["systemMessage"]


def test_two_asks_without_a_tool_use_id_get_distinct_entries(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    repo = _repo(tmp_path)
    _run(root, repo, _payload(repo, tool_use_id=None))
    _run(root, repo, _payload(repo, tool_use_id=None, said="the PM then said"))
    assert len(_spool_files(repo)) == 2


def test_another_op_on_the_same_failure_path_is_passed_loudly_and_not_spooled(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    repo = _repo(tmp_path)
    proc = _run(root, repo, _payload(repo), op=_OTHER)
    assert proc.returncode == 0
    assert "guard did not run" in json.loads(proc.stdout)["systemMessage"]
    assert _spool_files(repo) == []


def _blocked_spool(repo: Path) -> None:
    (repo / ".coordinator-local").write_text("a file where the spool dir should be", encoding="utf-8")


def test_a_failed_spool_write_answers_a_not_spooled_deny_with_a_remedy(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    repo = _repo(tmp_path)
    _blocked_spool(repo)
    proc = _run(root, repo, _payload(repo))
    assert proc.returncode == 0
    body = json.loads(proc.stdout.decode("utf-8"))
    hso = body["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "updatedInput" not in hso
    assert hso["permissionDecisionReason"].startswith("coordinator: NOT SPOOLED")
    for msg in (body["systemMessage"], hso["permissionDecisionReason"]):
        assert "could not be spooled" in msg and "nothing was minted" in msg
        assert "re-submit" in msg and "state/warp" in msg


def test_a_failed_spool_write_on_another_op_is_still_passed_loudly(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    repo = _repo(tmp_path)
    _blocked_spool(repo)
    body = json.loads(_run(root, repo, _payload(repo), op=_OTHER).stdout.decode("utf-8"))
    assert "guard did not run" in body["systemMessage"]
    assert "permissionDecision" not in json.dumps(body)
