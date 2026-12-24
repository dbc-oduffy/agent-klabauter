"""A live hook call, `hooks.dispatch_event`, whose pool worker died gets the guards' own verdict from the door.

Sessions send `hooks.dispatch_event`, not `hooks.preuse_bash_dispatch`. Every command below is question text on the
door's stdin; nothing runs it.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.warm import server
from coordinator_core.warm.door.tests import test_hook_post_delivery_reverdicts_cold as harness
from coordinator_core.warm.door.tests.test_hook_post_delivery_reverdicts_cold import (  # noqa: F401 -- fixtures
    built_door,
    repo,
    runtime_base,
)
from coordinator_core.warm.tests.test_guard_question_survives_worker_loss import _question
from coordinator_core.warm.tests.test_worker_loss_self_heals_without_hook_stall import (
    _boot_guard_workers,
    _ctx,
    _frame,
    _shutdown,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier, pytest.mark.cadence]

_OP = "hooks.dispatch_event"


def _ask(built_door, tmp_path, runtime_base, repo, monkeypatch, command="git reset --hard", **payload) -> dict:
    """The door's answer to one question, its engine having answered `harness._WORKER_DIED`."""
    body = {**json.loads(harness._payload(command, repo)), **payload}
    monkeypatch.setattr(harness, "_OP", _OP)
    monkeypatch.setattr(harness, "_payload", lambda _command, _cwd: json.dumps(body).encode())
    root = harness._engine_root(tmp_path)
    return harness._out(harness._run_door(built_door, root, runtime_base, "answers-32004", command, repo))


@pytest.mark.parametrize("command", ["rm -rf state", "git clean -fd", "git reset --hard", "git stash"])
def test_a_command_the_guards_deny_is_denied_after_a_dead_worker(
    built_door, tmp_path: Path, runtime_base: Path, repo: Path, monkeypatch, command: str
) -> None:
    hso = harness._hso(_ask(built_door, tmp_path, runtime_base, repo, monkeypatch, command))
    assert hso.get("permissionDecision") == "deny", hso
    assert (repo / "state" / "handoffs" / "unsaved-baton.md").exists()


def test_a_really_killed_worker_still_yields_a_deny(
    built_door, tmp_path: Path, runtime_base: Path, repo: Path, monkeypatch
) -> None:
    marker = tmp_path / "died"
    with pytest.MonkeyPatch.context() as pool_patch:
        ctx = _ctx(tmp_path, pool_patch)
        try:
            _boot_guard_workers(ctx)
            envelope = ctx._pool_dispatch(_frame([_OP], 1, die_marker=str(marker)))
        finally:
            _shutdown(ctx)
    assert marker.exists(), "the worker never died; the test measured nothing"
    assert envelope["error"]["code"] == server.WARM_DISPATCH_INDETERMINATE, envelope
    monkeypatch.setattr(harness, "_WORKER_DIED", json.dumps(envelope) + "\n")
    hso = harness._hso(_ask(built_door, tmp_path, runtime_base, repo, monkeypatch))
    assert hso.get("permissionDecision") == "deny", hso


def test_a_harmless_command_is_not_denied(built_door, tmp_path, runtime_base, repo, monkeypatch) -> None:
    harness._assert_loud_allow(_ask(built_door, tmp_path, runtime_base, repo, monkeypatch, "ls"))


@pytest.mark.parametrize(
    "payload",
    [
        {"hook_event_name": "PostToolUse"},
        {"tool_name": "Workflow", "tool_input": {"name": "x"}},
    ],
    ids=["post-tool-use", "workflow"],
)
def test_a_recording_call_is_never_asked_twice(
    built_door, tmp_path: Path, runtime_base: Path, repo: Path, monkeypatch, payload: dict
) -> None:
    ran = tmp_path / "cold-ran"
    monkeypatch.setattr(harness, "_COLD_ENTRYPOINT", f"open({str(ran)!r}, 'w').close()\n")
    _ask(built_door, tmp_path, runtime_base, repo, monkeypatch, **payload)
    assert not ran.exists()


@pytest.mark.parametrize("flags", [(), ("--stdin-hook",), ("--stdin-hook", "--advisory")], ids=["plain", "hook", "advisory"])
@pytest.mark.parametrize("command, denied", [("git reset --hard", True), ("ls -la", False)])
def test_the_engine_answers_the_frame_this_door_sends(
    built_door, tmp_path, runtime_base, repo, monkeypatch, flags, command, denied
) -> None:
    monkeypatch.setattr(harness, "_OP", _OP)
    proc = harness._run_door(built_door, harness._engine_root(tmp_path), runtime_base, "answers-32004", command, repo, *flags)

    engine = object.__new__(server._ServerContext)
    answer = engine._answer_question_here(json.loads(proc.request), None, None)

    assert "error" not in answer, answer
    assert ("deny" in answer["result"]["stdout"]) is denied, answer


def test_the_frames_the_server_tests_use_are_the_doors(built_door, tmp_path, runtime_base, repo, monkeypatch) -> None:
    """The unit tests build their question by hand; this is what fails when the door's own frame moves away from it."""
    monkeypatch.setattr(harness, "_OP", _OP)
    root = harness._engine_root(tmp_path)
    proc = harness._run_door(built_door, root, runtime_base, "answers-32004", "ls", repo, "--stdin-hook")
    sent, ours = json.loads(proc.request), _question("door", command="ls", cwd=repo)

    assert sent["method"] == ours["method"]
    assert set(ours["params"]) <= set(sent["params"])
    assert {k: sent["params"][k] for k in ("entrypoint", "argv")} == {k: ours["params"][k] for k in ("entrypoint", "argv")}
    assert Path(sent["params"]["cwd"]).samefile(ours["params"]["cwd"])
    assert set(json.loads(ours["params"]["stdin"])) == set(json.loads(sent["params"]["stdin"]))


@pytest.mark.parametrize("lost", [True, False], ids=["killed-workers", "held-workers"])
@pytest.mark.parametrize("tool, denied", [("Bash", True), ("Workflow", False)])
def test_a_real_doors_question_no_worker_can_take(
    built_door, tmp_path, runtime_base, repo, monkeypatch, tool, denied, lost
) -> None:
    """A Bash question is denied by the engine itself; a Workflow question, which can mint a run, starts nothing there."""
    body = {**json.loads(harness._payload("git reset --hard", repo)), "tool_name": tool}
    monkeypatch.setattr(harness, "_OP", _OP)
    monkeypatch.setattr(harness, "_payload", lambda _command, _cwd: json.dumps(body).encode())

    def _door() -> subprocess.CompletedProcess:
        root = tmp_path / f"run-{len(list(tmp_path.glob('run-*')))}"
        root.mkdir()
        return harness._run_door(
            built_door, harness._engine_root(root), runtime_base, "answers-32004", "", repo, "--stdin-hook"
        )

    frame, started = json.loads(_door().request), []
    real = server._run_dispatch
    monkeypatch.setattr(server, "_run_dispatch", lambda msg, **kw: (started.append(msg), real(msg, **kw))[1])
    with pytest.MonkeyPatch.context() as pool_patch:
        ctx = _ctx(tmp_path, pool_patch)
        try:
            _boot_guard_workers(ctx)
            pool = ctx._guard_pool
            if lost:
                for proc in list(pool._processes.values()):
                    proc.kill()
                deadline = time.monotonic() + 30
                while not pool._broken and time.monotonic() < deadline:
                    time.sleep(0.01)
            else:
                for i in range(server._guard_pool_workers()):
                    ctx._track_pool_task(pool.submit(time.sleep, 5), _OP, f"held{i}", guard=True)
            answer = ctx._pool_dispatch(frame)
        finally:
            _shutdown(ctx)

    if not denied:
        assert answer["error"]["code"] == -32007 and not started, answer
        return
    assert len(started) == 1 and "error" not in answer, answer
    monkeypatch.setattr(harness, "_WORKER_DIED", json.dumps(answer) + "\n")
    monkeypatch.setattr(harness, "_COLD_ENTRYPOINT", "raise SystemExit(1)\n")
    hso = harness._hso(harness._out(_door()))
    assert hso.get("permissionDecision") == "deny" and "git reset --hard" in hso["permissionDecisionReason"], hso


def _files(repo: Path) -> set:
    """Files under `repo`, without git's own and the op-timing log every engine call appends to."""
    return {p for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts and p.name != "op-latency.jsonl"}


def test_the_re_ask_writes_no_guard_bookkeeping(built_door, tmp_path, runtime_base, repo, monkeypatch) -> None:
    before = _files(repo)
    hso = harness._hso(_ask(built_door, tmp_path, runtime_base, repo, monkeypatch, "git clean -fd"))
    assert hso.get("permissionDecision") == "deny", hso
    assert _files(repo) == before
    # Control: the same question asked cold without the verdict-only env does write it.
    env = harness._hook_env(tmp_path / "engine-root")
    env.pop("COORDINATOR_GUARD_VERDICT_ONLY", None)
    subprocess.run(
        [sys.executable, "-c", harness._COLD_ENTRYPOINT, _OP], input=harness._payload("git clean -fd", repo),
        capture_output=True, env=env, cwd=str(repo), timeout=60, check=True, **no_console_creationflags(),
    )
    assert _files(repo) != before


def test_a_question_the_engine_sends_cold_is_judged_cold(
    built_door, tmp_path: Path, runtime_base: Path, repo: Path, monkeypatch
) -> None:
    """`server._ask_cold`'s refusal, which the engine gives for a question whose worker died answering it."""
    refusal = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32007, "message": "the worker died answering it; runs cold"}}
    monkeypatch.setattr(harness, "_WORKER_DIED", json.dumps(refusal) + "\n")
    hso = harness._hso(_ask(built_door, tmp_path, runtime_base, repo, monkeypatch))
    assert hso.get("permissionDecision") == "deny", hso
