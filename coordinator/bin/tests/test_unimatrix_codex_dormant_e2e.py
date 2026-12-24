"""A reply to a gone Codex holder, end to end: held, told to the sender, drained once by the real hook, or expired.

Drives Router._dispatch with the real peer_stale, the real held-drain claim and the real `--status` script."""
import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename: str, name: str) -> object:
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_dormant_e2e")
drain_mod = _load("unimatrix-codex-held-drain.py", "unimatrix_codex_held_drain_dormant_e2e")
us = _load("unimatrix-send.py", "unimatrix_send_dormant_e2e")

THR = "01234567-89ab-4def-8123-456789abcde2"
NAME = "agent-klabauter-codex-test-202"
TOKEN = "tok-dormant-5b1e"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _exited_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", ""], creationflags=NO_WINDOW)
    child.wait(timeout=30)
    return child.pid


def _router(home: Path, monkeypatch: pytest.MonkeyPatch, sent: list) -> object:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("CODEX_THREAD_ID", THR)
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda *_: {THR: {"source": "cli"}})
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    peer = {"name": NAME, "target": THR, "vendor": "codex", "provider": "codex", "schema_version": 1,
            "address_version": 1, "session_id": THR, "box": socket.gethostname(), "codexPid": _exited_pid(),
            "codexProcStart": "x"}
    binding = home / "host-sessions" / "codex" / f"{THR}.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({**peer, "role": "em", "pid": peer["codexPid"]}), encoding="utf-8")

    async def codex(target, text):
        sent.append(text)
        if target["on_queued"] is not None:
            target["on_queued"]()
        target["on_echoed"]()
        return "reply"

    async def running(_):
        return False

    router = pr.Router([peer], sessions_dir=home, state_dir=home / "unimatrix" / "router", endpoint_dir=home,
                       codex_locks_dir=home / "thread-writer-locks",
                       adapters={"codex": codex, "codex_running": running})

    async def spawn(_):
        return None

    router._spawn_face = spawn
    (home / "unimatrix" / "router").mkdir(parents=True, exist_ok=True)
    router._reconcile_held_backlog()
    return router


async def _status(msg_id: str) -> str:
    done = await asyncio.to_thread(
        subprocess.run, [sys.executable, str(BIN / "unimatrix-send.py"), "--status", msg_id],
        capture_output=True, text=True, timeout=60, env=dict(os.environ), creationflags=NO_WINDOW)
    return done.stdout + done.stderr


async def _refresh(router: object) -> None:
    await router._drop_dead_holders()
    await router._journal_flush()


async def _stop(router: object) -> None:
    pending = [*router.tasks, *router.age_tasks]
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.parametrize("expired", [False, True])
def test_a_reply_to_a_gone_holder_is_read_once_or_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                         expired: bool) -> None:
    async def go() -> None:
        sent: list = []
        router = _router(tmp_path, monkeypatch, sent)
        reply = await router._dispatch({"op": "send", "to": NAME, "as": "cli", "text": TOKEN})
        assert reply["ok"] and reply["held"] and reply["dormant"], reply
        line = us.held_line(NAME, reply)
        assert "not yet read" in line and "dormant" in line
        await router._journal_flush()
        mid = reply["msg_id"]

        if expired:
            received = time.time() - pr.DORMANT_HOLD_S - 1
            aged = {"received": received, "expires_at": received + pr.DORMANT_HOLD_S}
            for msg in router.outbox[NAME]["held"]:
                msg.update(aged)
            row = router._held_spool_path(mid).with_suffix(".json")
            row.write_text(json.dumps({**json.loads(row.read_text(encoding="utf-8")), **aged}), encoding="utf-8")
            await _refresh(router)
            assert "expired" in await _status(mid)
            assert drain_mod.drain_for_response({"session_id": THR}) == ("", None)
        else:
            assert "expired" not in await _status(mid)
            text, claim = drain_mod.drain_for_response({"session_id": THR})
            assert text.count(TOKEN) == 1
            claim.settle()
            assert drain_mod.drain_for_response({"session_id": THR}) == ("", None)
            await _refresh(router)
            assert "delivered to" in await _status(mid)
        assert sent == []
        await _stop(router)

    asyncio.run(asyncio.wait_for(go(), 150))
