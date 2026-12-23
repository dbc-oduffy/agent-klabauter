"""Guard questions answered at the same time in the server process each get their own verdict.

The commands are question text; nothing runs them.
"""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import threading

import pytest

from coordinator_core.warm import server
from coordinator_core.win_portability import no_console_creationflags

_ROUNDS, _AT_ONCE = 6, 12


def _question(shape: str, command: str, cwd: str) -> dict:
    payload = {
        "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
        "session_id": "parallel-verdicts", "cwd": cwd,
    }
    if shape == "direct":
        return {"jsonrpc": "2.0", "id": 1, "method": "hooks.dispatch_event", "params": payload}
    return {"jsonrpc": "2.0", "id": 1, "method": "invoke.from_argv", "params": {
        "entrypoint": "hook-run", "argv": ["hooks.dispatch_event"], "stdin": json.dumps(payload), "cwd": cwd,
    }}


def _answer(msg: dict) -> dict:
    here = getattr(server._ServerContext, "_answer_question_here", None)
    return here(None, msg, None, None) if here is not None else server._run_dispatch(msg)


@pytest.mark.spawns_process
@pytest.mark.parametrize("shape", ["door", "direct"])
def test_a_denial_reaches_the_question_that_asked(tmp_path, shape):
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True, capture_output=True, **no_console_creationflags())
    server._import_hook_chain()
    denied = lambda reply: "deny" in json.dumps(reply.get("result"))  # noqa: E731
    asks = [("git reset --hard", True), ("ls -la", False)]
    streams = (sys.stdout, sys.stderr)
    wrong: list = []
    try:
        for command, want in asks:
            alone = _answer(_question(shape, command, str(tmp_path)))
            assert denied(alone) is want, alone
        for _ in range(_ROUNDS):
            gate, replies = threading.Barrier(_AT_ONCE), {}

            def _ask(i: int) -> None:
                gate.wait()
                replies[i] = _answer(_question(shape, asks[i % 2][0], str(tmp_path)))

            threads = [threading.Thread(target=_ask, args=(i,)) for i in range(_AT_ONCE)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60.0)
            wrong += [(asks[i % 2][0], json.dumps(r)[:300]) for i, r in replies.items() if denied(r) is not asks[i % 2][1]]
    finally:
        sys.stdout, sys.stderr = streams
    assert not wrong, f"{len(wrong)} of {_ROUNDS * _AT_ONCE}: {wrong[:3]}"


@pytest.mark.spawns_process
def test_more_questions_than_places_wait_their_turn_and_none_goes_cold(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True, capture_output=True, **no_console_creationflags())
    server._import_hook_chain()
    monkeypatch.setattr(server, "_ANSWER_HERE_SECS", 45.0)  # the places are measured here, not the box's speed
    asks = [("git reset --hard", True), ("ls -la", False)] * 30
    gate = threading.Barrier(len(asks))

    def _ask(ask: tuple) -> dict:
        gate.wait(30)
        return _answer(_question("door", ask[0], str(tmp_path)))

    with concurrent.futures.ThreadPoolExecutor(len(asks)) as callers:
        replies = list(callers.map(_ask, asks))
    assert not [r for r in replies if "error" in r]
    assert ["deny" in json.dumps(r["result"]) for r in replies] == [want for _command, want in asks]
