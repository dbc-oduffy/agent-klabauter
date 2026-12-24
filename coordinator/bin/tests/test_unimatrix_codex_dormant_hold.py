"""A reply to a dormant Codex thread is held in the spool, returned to it, or expired; driven through Router._dispatch with the real peer_stale."""
import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_dormant_hold")
pcx = _load("unimatrix-peer-codex.py", "unimatrix_peer_codex_dormant_hold")
status = pr._core_module("message_status")

THR = "01234567-89ab-4def-8123-456789abcde1"
NAME = "agent-klabauter-codex-test-201"


class Rig:
    """One router over `tmp_path` with a registered Codex thread whose holder is `self.live`."""

    def __init__(self, tmp_path, monkeypatch, **binding):
        self.tmp, self.live, self.daemon, self.sent = tmp_path, False, None, []
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
        monkeypatch.setattr(pr.socket, "gethostname", lambda: "test")
        monkeypatch.setattr(pr, "codex_thread_metadata", lambda *_: {THR: {"source": "cli"}})
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "HOOK_CLAIM_POLL_S", 0.02)
        monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
        proc = pr._liveness()
        monkeypatch.setattr(proc, "codex_holder_live", lambda _: self.live)
        monkeypatch.setattr(proc, "codex_holders_live", lambda rows: {n: self.live for n in rows})
        monkeypatch.setattr(proc, "codex_writer_daemon", lambda *_: self.daemon, raising=False)
        sibling = pr._sibling
        monkeypatch.setattr(pr, "_sibling", lambda f, m: pcx if f == "unimatrix-peer-codex.py" else sibling(f, m))
        self.peer = {"name": NAME, "target": THR, "vendor": "codex", "provider": "codex", "schema_version": 1,
                     "address_version": 1, "session_id": THR, "box": "test", "codexPid": 10,
                     "codexProcStart": "start", "aliases": ["legacy"]}
        self.binding = tmp_path / "host-sessions" / "codex" / f"{THR}.json"
        self.binding.parent.mkdir(parents=True)
        self.binding.write_text(json.dumps({**self.peer, "role": "em", "pid": 10, **binding}), encoding="utf-8")
        self.build()

    def build(self):
        async def codex(peer, text):
            self.sent.append(text)
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            peer["on_echoed"]()
            return "reply"

        async def running(_):
            return False

        self.r = pr.Router([dict(self.peer)], sessions_dir=self.tmp, state_dir=self.tmp, endpoint_dir=self.tmp,
                           codex_locks_dir=self.tmp / "thread-writer-locks",
                           adapters={"codex": codex, "codex_running": running})

        async def spawn(_):
            return None

        self.r._spawn_face = spawn
        self.r._reconcile_held_backlog()

    async def restart(self):
        await self.stop()
        self.build()

    async def stop(self):
        await self.r._journal_flush()
        pending = [*self.r.tasks, *self.r.age_tasks]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def send(self, to=NAME, text="hello"):
        return await self.r._dispatch({"op": "send", "to": to, "as": "cli", "text": text})

    async def refresh(self):
        await self.r._drop_dead_holders()
        await self.r._journal_flush()

    def row(self, mid, suffix=".json"):
        return self.r._held_spool_path(mid).with_suffix(suffix)

    def journal(self, mid):
        path = status.codex_outcomes_path()
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [r for r in rows if r.get("msg_id") == mid]

    def outcomes(self, mid):
        return [(r["event"], r.get("outcome")) for r in self.journal(mid)]

    def age(self, mid):
        """Move the held message past its expiry, in memory and on disk."""
        past = time.time() - 1
        for m in self.r.outbox[NAME]["held"]:
            if m["id"] == mid:
                m["expires_at"] = past
        row = self.row(mid)
        row.write_text(json.dumps({**json.loads(row.read_text(encoding="utf-8")), "expires_at": past}), encoding="utf-8")


def _run(coro_factory):
    async def go():
        await asyncio.wait_for(coro_factory(), 20)

    asyncio.run(go())


@pytest.mark.parametrize("to", [NAME, "legacy"])
def test_a_reply_to_a_dormant_thread_is_held_on_disk(tmp_path, monkeypatch, to):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        before = time.time()
        reply = await rig.send(to)
        assert reply["ok"] and reply["held"] and reply["dormant"], reply
        assert reply["hold_expires_at"] >= before + pr.DORMANT_HOLD_S
        row = json.loads(rig.row(reply["msg_id"]).read_text(encoding="utf-8"))
        assert row["expires_at"] == reply["hold_expires_at"] and row["thread_id"] == THR
        [held] = rig.journal(reply["msg_id"])
        assert (held["event"], held["outcome"]) == ("held", pr.HOLDER_GONE_OUTCOME) and held["since"]
        assert rig.sent == [] and "deliver_by" not in rig.r.outbox[NAME]["held"][0]
        await rig.stop()

    _run(go)


@pytest.mark.parametrize("case", ["never-registered", "ended", "stale-registration", "no-row"])
def test_what_is_not_dormant_is_still_refused(tmp_path, monkeypatch, case):
    async def go():
        rig = Rig(tmp_path, monkeypatch, **({"ended_at": 1} if case == "ended" else {}))
        if case == "stale-registration":
            old = time.time() - pr.DORMANT_HOLD_S - 60
            os.utime(rig.binding, (old, old))
        if case == "no-row":
            def fail(*_a, **_k):
                raise OSError("disk full")

            monkeypatch.setattr(pr._roster(), "write_json_atomic", fail)
        reply = await rig.send("agent-klabauter-codex-test-999" if case == "never-registered" else NAME)
        assert reply["ok"] is False and not reply.get("held"), reply
        assert not (rig.r.outbox.get(NAME) or {}).get("held")
        await rig.stop()

    _run(go)


@pytest.mark.parametrize("case", ["superseded", "unsendable-root"])
def test_a_superseded_or_unsendable_peer_is_not_dormant(tmp_path, monkeypatch, case):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        assert rig.r._dormant_peer(NAME)
        if case == "superseded":
            rig.r.superseded[NAME] = "agent-klabauter-codex-test-202"
        else:
            monkeypatch.setattr(pr, "codex_thread_metadata", lambda *_: {})
        assert not rig.r._dormant_peer(NAME)
        await rig.stop()

    _run(go)


@pytest.mark.parametrize("recorded", [True, False])
def test_an_unread_hold_expires_once(tmp_path, monkeypatch, recorded):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        if not recorded:
            rig.live = None
        mid = (await rig.send())["msg_id"]
        await rig.refresh()
        assert (NAME in rig.r.dead_holders) is recorded
        rig.age(mid)
        await rig.refresh()
        await rig.refresh()
        assert rig.outcomes(mid).count(("failed", pr.HELD_EXPIRED_DORMANT)) == 1
        assert not rig.r.outbox[NAME]["held"] and not list((tmp_path / "held-spool").glob(f"{mid}.*"))
        assert rig.r.undelivered[mid]["outcome"] == pr.HELD_EXPIRED_DORMANT and rig.sent == []
        await rig.stop()

    _run(go)


def test_a_hold_still_expires_after_its_peer_leaves_the_router(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        mid = (await rig.send())["msg_id"]
        rig.age(mid)
        rig.r.peers.pop(NAME)
        rig.r._sweep_dormant_holds()
        await rig.r._journal_flush()
        assert ("failed", status.HELD_EXPIRED_DORMANT) in rig.outcomes(mid)
        assert pr.HELD_EXPIRED_DORMANT == status.HELD_EXPIRED_DORMANT
        await rig.stop()

    _run(go)


def test_a_bound_check_hands_a_hold_back_to_the_sweep_when_the_holder_is_gone_again(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        mid = (await rig.send())["msg_id"]
        [msg] = rig.r.outbox[NAME]["held"]
        msg["deliver_by"] = time.time()
        await rig.r._bound_check(NAME, msg)
        assert "deliver_by" not in msg and rig.row(mid).exists() and rig.sent == []
        await rig.stop()

    _run(go)


def test_a_claimed_row_does_not_expire_and_a_message_without_expiry_never_does(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        mid = (await rig.send())["msg_id"]
        rig.age(mid)
        os.replace(rig.row(mid), rig.row(mid, ".claimed"))
        os.utime(rig.row(mid, ".claimed"))
        plain = {"id": "plain", "sender": "cli", "received": 1.0, "text": "x", "flushed": asyncio.Event()}
        rig.r.outbox[NAME]["held"].append(plain)
        rig.r._spool_held(NAME, plain)
        await rig.refresh()
        assert [m["id"] for m in rig.r.outbox[NAME]["held"]] == [mid, "plain"]
        assert ("failed", pr.HELD_EXPIRED_DORMANT) not in rig.outcomes(mid) + rig.outcomes("plain")
        await rig.stop()

    _run(go)


@pytest.mark.parametrize("restart", [False, True])
def test_a_hook_claim_on_a_gone_holder_is_journalled_by_the_next_refresh(tmp_path, monkeypatch, restart):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        reply = await rig.send()
        mid = reply["msg_id"]
        if restart:
            await rig.restart()
            await rig.refresh()
            [held] = rig.r.outbox[NAME]["held"]
            assert held["expires_at"] == reply["hold_expires_at"] and "deliver_by" not in held
        os.replace(rig.row(mid), rig.row(mid, ".hooked"))
        await rig.refresh()
        assert ("delivered-hook", None) in rig.outcomes(mid)
        assert not rig.r.outbox[NAME]["held"]
        await rig.stop()

    _run(go)


def test_the_holder_returning_flushes_the_held_message(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        mid = (await rig.send(text="dormant-token"))["msg_id"]
        await rig.refresh()
        assert rig.sent == []
        rig.live = True
        await rig.refresh()
        end = time.time() + 5
        while not rig.sent and time.time() < end:
            await asyncio.sleep(0.02)
        assert len(rig.sent) == 1 and "dormant-token" in rig.sent[0]
        await rig.r._journal_flush()
        assert ("injected", None) in rig.outcomes(mid)
        await rig.stop()

    _run(go)


@pytest.mark.parametrize("stage", ["before", "after"])
def test_a_daemon_failure_holds_only_before_submission(tmp_path, monkeypatch, stage):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        rig.daemon = 10
        rig.r.dead_holders.add(NAME)

        async def connect(*_a, **_k):
            class Ws:
                writer = type("W", (), {"close": lambda self: None})()

                async def call(self, method, params):
                    if method == "thread/queue/add":
                        raise OSError("connection lost")
                    if method == "mcpServerStatus/list":
                        return {"data": [{"name": "codex_tui", "runtimeStatus": "connected",
                                          "httpOrigin": "http://127.0.0.1:50717"}]}
                    return {}

                async def send(self, _):
                    pass

            return Ws()

        monkeypatch.setattr(pcx.WsClient, "connect", connect)
        monkeypatch.setattr(pcx, "_unix_peer_pid", lambda _: 10)
        monkeypatch.setattr(pr._liveness(), "codex_terminal_owns_listener", lambda *_a: stage == "after")
        reply = await rig.send()
        if stage == "before":
            assert reply["ok"] and reply["held"] and reply["dormant"], reply
        else:
            assert reply["ok"] is False and "uncertain" in reply["error"], reply
            assert not (rig.r.outbox.get(NAME) or {}).get("held")
        await rig.stop()

    _run(go)


def test_the_roster_reads_thread_metadata_once_for_several_dormant_peers(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        names, reads, metadata = [NAME], [], {THR: {"source": "cli"}}
        for n in (2, 3):
            target = THR[:-1] + str(n)
            row = {**rig.peer, "name": f"agent-klabauter-codex-test-20{n}", "target": target, "session_id": target,
                   "aliases": []}
            (rig.binding.parent / f"{target}.json").write_text(json.dumps({**row, "role": "em", "pid": 10}),
                                                               encoding="utf-8")
            rig.r.peers[row["name"]] = row
            metadata[target] = {"source": "cli"}
            names.append(row["name"])
        monkeypatch.setattr(pr, "codex_thread_metadata", lambda _home, targets=None: reads.append(targets) or metadata)
        monkeypatch.setattr(pr._liveness(), "codex_terminal_snapshot", lambda: ())
        roster = await rig.r._dispatch({"op": "daemon-roster"})
        assert [(p["name"], p.get("dormant")) for p in roster["peers"]] == [(n, True) for n in sorted(names)]
        assert len(reads) == 1 and len(reads[0]) == 3
        await rig.stop()

    _run(go)


def test_the_relay_roster_and_inbound_reach_a_dormant_thread(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch)
        rig.r.dead_holders.add(NAME)
        monkeypatch.setattr(pr._liveness(), "codex_terminal_snapshot", lambda: ())
        roster = await rig.r._dispatch({"op": "daemon-roster"})
        assert [(p["name"], p.get("dormant")) for p in roster["peers"]] == [(NAME, True)]
        frame = {"from": "uds:/tmp/relay", "message": {"content":
                 '<cross-session-message from="claude.machine-a" from-name="claude" from-box="machine-a">far hello</cross-session-message>'}}
        reply = await rig.r._dispatch({"op": "daemon-inbound", "name": NAME, "frame": frame, "session_id": THR,
                                       "router_pid": os.getpid()})
        assert reply == {"ok": True, "queued": True, "held": True, "msg_id": reply["msg_id"],
                         "hold_expires_at": reply["hold_expires_at"]}
        assert rig.row(reply["msg_id"]).exists()
        await rig.stop()

    _run(go)
