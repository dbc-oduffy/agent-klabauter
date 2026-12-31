"""The POSIX door never answers a stalled or failed hooks.submit_bug_blitz with the generic "guard not evaluated" allow.

Both post-delivery routes are driven: the engine gives no answer inside the live bound, and the engine replies
-32004 (warm dispatch indeterminate). Each answers a named-cause advisory with the re-submit remedy, never a deny,
and never spools, whichever op carries the submission; another call on the same routes keeps the generic allow.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.warm.tests.test_door_read_deadline_posix import (  # noqa: F401 -- fixture
    _make_socket_dir,
    _make_stub_engine_root,
    _ReplyingServer,
    _socket_path_for,
    _WedgedServer,
    runtime_base,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.warm_tier,
    pytest.mark.skipif(os.name == "nt", reason="door_posix is a macOS/Linux binary"),
]

_DOOR_DIR = Path(__file__).resolve().parents[1]
_BUG_BLITZ = "hooks.submit_bug_blitz"
_GUARD = "hooks.preuse_bash_dispatch"
_INDETERMINATE = (
    b'{"jsonrpc":"2.0","id":1,"error":{"code":-32004,"message":"warm dispatch indeterminate"}}\n'
)


@pytest.fixture(scope="module")
def door(tmp_path_factory) -> Path:
    cc = shutil.which("cc") or shutil.which("clang")
    if cc is None:
        pytest.skip("no C compiler")
    out = tmp_path_factory.mktemp("door") / "coordinator-invoke"
    built = subprocess.run(
        [cc, "-O2", "-std=c11", '-DPYTHON_BIN="python3"',
         "-o", str(out), str(_DOOR_DIR / "door_posix.c"), str(_DOOR_DIR / "door_core.c")],
        capture_output=True, text=True, **no_console_creationflags(),
    )
    assert built.returncode == 0, f"door build failed ({cc}, exit {built.returncode}):\n{built.stderr}"
    return out


_SUBMISSION = {"tool_name": "Workflow", "tool_input": {"name": "bug-blitz", "args": {"target": "x"}}}
_COMMAND = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
_OTHER_WORKFLOW = {"tool_name": "Workflow", "tool_input": {"name": "review", "args": {"target": "x"}}}


def _payload(repo: Path, call: dict) -> bytes:
    body = {
        "hook_event_name": "PreToolUse",
        "session_id": "sess-1",
        "tool_use_id": "toolu_1",
        "cwd": str(repo),
        **call,
    }
    return json.dumps(body).encode("utf-8")


def _run(door: Path, root: Path, runtime_base: Path, tmp_path: Path, op: str, call: dict = _SUBMISSION):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    settings = tmp_path / "settings"
    settings.mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update(
        COORDINATOR_DOOR_ENGINE_ROOT=str(root),
        COORDINATOR_WARM_RUNTIME_BASE=str(runtime_base),
        COORDINATOR_SETTINGS_HOME=str(settings),
        COORDINATOR_DOOR_STDIN_MODE="hook",
    )
    started = time.monotonic()
    proc = subprocess.run(
        [str(door), op], input=_payload(repo, call), capture_output=True, env=env, cwd=str(repo), timeout=60,
        **no_console_creationflags(),
    )
    return proc, (time.monotonic() - started) * 1000.0, repo


def _assert_named_cause_advisory(proc, repo: Path) -> None:
    assert proc.returncode == 0, proc.stderr
    assert b"guard not evaluated" not in proc.stdout
    body = json.loads(proc.stdout.decode("utf-8"))
    assert "permissionDecision" not in json.dumps(body)
    for msg in (body["systemMessage"], body["hookSpecificOutput"]["additionalContext"]):
        assert "engine gave no answer in time" in msg
        assert "state/scratch/bug-blitz" in msg
        assert "re-submit the identical call" in msg
        assert "command allowed" not in msg
    assert not (repo / ".coordinator-local" / "ask-spool").exists()


def test_a_starved_engine_answers_the_named_cause_advisory_after_the_live_bound(door, tmp_path, runtime_base):
    root = _make_stub_engine_root(tmp_path)
    sock = _socket_path_for(runtime_base, root)
    _make_socket_dir(sock)
    server = _WedgedServer(sock)
    try:
        proc, elapsed_ms, repo = _run(door, root, runtime_base, tmp_path, _BUG_BLITZ)
    finally:
        server.close()
    _assert_named_cause_advisory(proc, repo)
    assert 7000 <= elapsed_ms < 10000


@pytest.mark.parametrize("op", [_BUG_BLITZ, "hooks.preuse_workflow_dispatch"])
def test_an_engine_replying_indeterminate_answers_the_named_cause_advisory(door, tmp_path, runtime_base, op):
    root = _make_stub_engine_root(tmp_path)
    sock = _socket_path_for(runtime_base, root)
    _make_socket_dir(sock)
    server = _ReplyingServer(sock, _INDETERMINATE)
    try:
        proc, _, repo = _run(door, root, runtime_base, tmp_path, op)
    finally:
        server.close()
    _assert_named_cause_advisory(proc, repo)


@pytest.mark.parametrize("call", [_COMMAND, _OTHER_WORKFLOW], ids=["command", "other-workflow"])
def test_a_guard_op_on_the_indeterminate_route_keeps_the_generic_allow(door, tmp_path, runtime_base, call):
    root = _make_stub_engine_root(tmp_path)
    sock = _socket_path_for(runtime_base, root)
    _make_socket_dir(sock)
    server = _ReplyingServer(sock, _INDETERMINATE)
    try:
        proc, _, _ = _run(door, root, runtime_base, tmp_path, _GUARD, call)
    finally:
        server.close()
    message = json.loads(proc.stdout.decode("utf-8"))["systemMessage"]
    assert "command allowed" in message
    assert "re-submit the identical call" not in message


def test_an_unreachable_engine_answers_the_named_cause_advisory_not_the_generic_allow(door, tmp_path, runtime_base):
    root = _make_stub_engine_root(tmp_path)
    proc, _, repo = _run(door, root, runtime_base, tmp_path, _BUG_BLITZ)
    _assert_named_cause_advisory(proc, repo)
