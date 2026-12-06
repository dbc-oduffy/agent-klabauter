"""Through the POSIX door in hook mode, an indeterminate first bug-blitz submit is followed by a retry that fires the first mint.

The engine stub runs the real `submit_bug_blitz.evaluate` on each call. The first call mints and then answers -32004
(warm dispatch indeterminate); the door answers the named-cause advisory. The identical second call is answered
normally and returns the first mint's script path, with exactly one run directory under state/scratch/bug-blitz.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import pytest

from coordinator_core.bug_blitz.contract import FailingTest, ParseResult, TargetSpec
from coordinator_core.hooks import submit_bug_blitz as mod
from coordinator_core.warm.tests.test_door_read_deadline_posix import (  # noqa: F401 -- fixture
    _make_socket_dir,
    _make_stub_engine_root,
    _socket_path_for,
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
_FIRST = "20261201T153422Z"
_SECOND = "20261201T153428Z"
_TESTS = (FailingTest(file="pkg/a.test.ts", name="a one", package="pkg", message="boom"),)
_FIXTURE_PROFILE = (
    Path(__file__).resolve().parents[3] / "ops" / "dispatch_emit" / "tests" / "fixtures" / "queue-profiles" / "fixture.yaml"
)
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


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    from coordinator_core import machine_resolver

    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(tmp_path / "scratch") if key == "paths.scratch_root" else None
    )
    root = tmp_path / "repo"
    (root / "state" / "bug-backlog").mkdir(parents=True)
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/work/box/2026-12-01\n", encoding="utf-8")
    profiles = tmp_path / "queue-profiles"
    profiles.mkdir()
    (profiles / "bug.yaml").write_text(_FIXTURE_PROFILE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(mod, "_profile_dir", lambda: str(profiles))
    return root


class _EvaluatingServer:
    """A Unix socket engine stub answering one connection per door call by running the real op.

    Each call runs `submit_bug_blitz.evaluate` on the request's stdin payload with a counting mint, then answers
    with the next scripted outcome: `"indeterminate"` replies -32004 after the mint landed, `"result"` replies the
    op's envelope as a normal invoke result."""

    def __init__(self, sock_path: Path, outcomes: list[str], run_ids: list[str]) -> None:
        assert len(outcomes) == len(run_ids)
        self._path = sock_path
        self._outcomes = outcomes
        self._run_ids = run_ids
        self.mint_calls: list[str] = []
        self.envelopes: list[dict] = []
        self.errors: list[BaseException] = []
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(sock_path))
        self._sock.listen(4)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _mint(self, root: Path, run_id: str, tests: tuple, *, target_ref: str) -> list[str]:
        self.mint_calls.append(run_id)
        return [f"TF-{len(self.mint_calls)}"]

    def _serve(self) -> None:
        for outcome, run_id in zip(self._outcomes, self._run_ids):
            conn = None
            try:
                conn, _ = self._sock.accept()
                request = b""
                while b"\n" not in request:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    request += chunk
                payload = json.loads(json.loads(request.decode("utf-8"))["params"]["stdin"])
                envelope = mod.evaluate(
                    payload,
                    resolve=lambda raw, r: TargetSpec(kind="dir", path=raw),
                    parse=lambda spec: ParseResult(tests=_TESTS),
                    mint=self._mint,
                    run_id=run_id,
                )
                self.envelopes.append(envelope)
                if outcome == "indeterminate":
                    conn.sendall(_INDETERMINATE)
                else:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {"stdout": json.dumps(envelope), "stderr": "", "exit_code": 0},
                    }
                    conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
            except BaseException as exc:
                self.errors.append(exc)
                return
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

    def close(self) -> None:
        self._thread.join(timeout=30)
        try:
            self._sock.close()
        except OSError:
            pass
        self._path.unlink(missing_ok=True)


def _payload(repo: Path) -> bytes:
    body = {
        "hook_event_name": "PreToolUse",
        "session_id": "sess-1",
        "tool_use_id": "toolu_1",
        "cwd": str(repo),
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:bug-blitz", "args": {"targets": "red-set"}},
    }
    return json.dumps(body).encode("utf-8")


def _door_call(door: Path, root: Path, runtime_base: Path, tmp_path: Path, repo: Path):
    settings = tmp_path / "settings"
    settings.mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update(
        COORDINATOR_DOOR_ENGINE_ROOT=str(root),
        COORDINATOR_WARM_RUNTIME_BASE=str(runtime_base),
        COORDINATOR_SETTINGS_HOME=str(settings),
        COORDINATOR_DOOR_STDIN_MODE="hook",
    )
    return subprocess.run(
        [str(door), _BUG_BLITZ], input=_payload(repo), capture_output=True, env=env, cwd=str(repo), timeout=60,
        **no_console_creationflags(),
    )


def _run_dirs(repo: Path) -> list[str]:
    base = repo / "state" / "scratch" / "bug-blitz"
    return sorted(p.name for p in base.iterdir() if p.is_dir()) if base.is_dir() else []


def test_an_indeterminate_first_submit_then_an_identical_retry_fires_the_first_mint(
    door, repo, tmp_path, runtime_base
):
    root = _make_stub_engine_root(tmp_path)
    sock = _socket_path_for(runtime_base, root)
    _make_socket_dir(sock)
    server = _EvaluatingServer(sock, ["indeterminate", "result"], [_FIRST, _SECOND])
    try:
        first = _door_call(door, root, runtime_base, tmp_path, repo)
        second = _door_call(door, root, runtime_base, tmp_path, repo)
    finally:
        server.close()
    assert server.errors == []

    assert first.returncode == 0, first.stderr
    assert b"guard not evaluated" not in first.stdout
    advisory = json.loads(first.stdout.decode("utf-8"))
    assert "permissionDecision" not in json.dumps(advisory)
    for msg in (advisory["systemMessage"], advisory["hookSpecificOutput"]["additionalContext"]):
        assert "engine gave no answer in time" in msg
        assert "state/scratch/bug-blitz" in msg
        assert "re-submit the identical call" in msg
    assert server.mint_calls == [_FIRST]
    assert _run_dirs(repo) == [_FIRST]

    assert second.returncode == 0, second.stderr
    fired = json.loads(second.stdout.decode("utf-8"))["hookSpecificOutput"]
    assert fired["permissionDecision"] == "allow"
    updated = fired["updatedInput"]
    first_script = server.envelopes[0]["hookSpecificOutput"]["updatedInput"]["scriptPath"]
    assert updated["scriptPath"] == first_script
    assert updated["args"]["run_stamp"] == _FIRST
    assert updated["args"]["run_token"]
    assert Path(updated["scriptPath"]).is_file()
    assert f"reused run {_FIRST}" in fired["permissionDecisionReason"]

    assert server.mint_calls == [_FIRST]
    assert _run_dirs(repo) == [_FIRST]
