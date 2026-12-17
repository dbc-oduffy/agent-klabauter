"""Local same-box send to a ready Codex leg: PENDING stays non-zero while the leg's inflight item is unechoed.

The stuck state is `box["inflight"]` never echoed: `Router.turn` parks every later send in `box["held"]`, and only
`_on_echo` or `_age_out` releases the slot. The strict xfails pin the interface the fix rows build on: the held reply
names the message id, and an aged id stays pending (never failed) until its echo.
"""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_local_drop")
from _unimatrix import message_status  # noqa: E402

THR = "01a1b6aa-0000-7000-8000-0000000000ee"
NAME = "codex-a"


class FakeLeg:
    """A ready local Codex leg: `codex queue` items start only when the test simulates the leg's next turn."""

    def __init__(self):
        self.queue = []
        self.turns = []

    async def adapter(self, peer, text):
        started = asyncio.get_running_loop().create_future()
        self.queue.append((text, started))
        if peer.get("on_queued"):
            peer["on_queued"]()
        await started
        peer["on_echoed"]()
        return "reply"

    async def next_turn(self):
        text, started = self.queue.pop(0)
        self.turns.append(text)
        started.set_result(None)
        await _settle()


async def _settle():
    for _ in range(50):
        await asyncio.sleep(0)


def _router(leg, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": leg.adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r, home


def _send(r, text):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": "g-em"})


def _events(home, msg_id):
    path = message_status.codex_outcomes_path(home)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [row["event"] for row in rows if row["msg_id"] == msg_id]


def test_ready_leg_keeps_pending_nonzero_until_its_next_turn_then_drains(tmp_path, monkeypatch):
    """Stuck state: inflight never echoed, so the later send is held and never flushed until the leg takes a turn."""
    async def go():
        leg = FakeLeg()
        r, _ = _router(leg, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "first"))
        await _settle()
        held = await _send(r, "second")
        assert held["held"] is True and held["pending"] == 2
        box = r.outbox[NAME]
        assert box["inflight"] is not None and not box["inflight"]["echoed"] and len(box["held"]) == 1
        assert len(leg.queue) == 1  # the held message never reached the leg
        await asyncio.sleep(0.05)
        assert r.codex_pending(NAME)["pending"] == 2  # nothing drains without a turn

        await leg.next_turn()
        assert len(leg.queue) == 1 and "second" in leg.queue[0][0]  # echo flushed the held message
        await leg.next_turn()
        await first
        assert r.codex_pending(NAME)["pending"] == 0 and len(leg.turns) == 2

    asyncio.run(go())


def test_held_reply_names_the_message_id_the_outcome_journal_records(tmp_path, monkeypatch):
    async def go():
        leg = FakeLeg()
        r, home = _router(leg, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "first"))
        await _settle()
        held = await _send(r, "second")
        [held_id] = [m["id"] for m in r.outbox[NAME]["held"]]
        assert held.get("msg_id") == held_id
        assert _events(home, held_id) == ["enqueued", "held"]
        await leg.next_turn()
        await leg.next_turn()
        await first

    asyncio.run(go())


def test_an_aged_out_message_is_pending_not_failed_until_its_echo(tmp_path, monkeypatch):
    async def go():
        leg = FakeLeg()
        r, _ = _router(leg, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "first"))
        await _settle()
        while r.outbox.get(NAME, {}).get("inflight") is None:  # the enqueue journals on a worker thread
            await asyncio.sleep(0.01)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)  # after the first send, so only the hold bound ages it out
        [inflight_id] = [m["id"] for m in r.outbox[NAME]["inflight"]["msgs"]]
        assert (await _send(r, "second"))["held"] is True  # its hold bound ages out the unechoed inflight item
        await asyncio.sleep(0.3)
        assert inflight_id not in r.codex_pending(NAME)["failed"]
        await leg.next_turn()
        await leg.next_turn()
        await first

    asyncio.run(go())
