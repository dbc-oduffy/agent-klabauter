"""Falsifier for a Machine-b send to a live Mac session: case-insensitive box label, stale-mirror re-pull, untruncated undelivered line.

No spawn, no network, no real settings home: the router resolves over a tmp sessions registry, and the send CLI runs
`main` against a stub router whose `request_line` records every request.
"""
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "machine_b_mirror_resolve_router")
roster = _load("unimatrix-roster.py", "machine_b_mirror_resolve_roster")
send = _load("unimatrix-send.py", "machine_b_mirror_resolve_send")

MAC_NAME = "coordinator-content-repo-d3.Mac-mini"
MAC_BOX = "example-operator@Mac-mini.local"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(router._contract(), "local_box", lambda: "machine-b")
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)


def _mac_mirror() -> dict:
    """A relay-pushed Mac session mirror whose box field keeps the host's mixed-case spelling."""
    return {"pid": os.getpid(), "name": MAC_NAME, "vendor": "claude", "sessionId": "sid-coordinator-content-repo-d3",
            "startedAt": 1, "unimatrixBox": MAC_BOX, "box": MAC_BOX,
            "messagingSocketPath": "/tmp/cc-socks/mirror-coordinator-content-repo-d3.sock",
            "unimatrixMirror": True, "unimatrixClient": "far-relay", "unimatrixFarLiveAt": time.time()}


def _router_over(tmp_path: Path, row: dict):
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / f"{row['name']}.json").write_text(json.dumps(row), encoding="utf-8")
    return router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")


def test_the_mirror_fixture_resolves_under_its_own_spelling(tmp_path):
    got = _router_over(tmp_path, _mac_mirror()).resolve_send_target(MAC_NAME)
    assert got["ok"], got


def test_a_name_whose_box_label_differs_only_in_case_resolves_to_the_mac_mirror(tmp_path):
    got = _router_over(tmp_path, _mac_mirror()).resolve_send_target("coordinator-content-repo-d3.mac-mini")
    assert got["ok"], got


class _StubRouter:
    ROUTER_ENDPOINT_SEED = "seed"

    def __init__(self, replies) -> None:
        self.replies, self.reqs = list(replies), []

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req, *args):
        self.reqs.append(req)
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def _main(monkeypatch, replies, argv):
    stub = _StubRouter(replies)
    repulls = []
    monkeypatch.setattr(send, "_router", lambda: stub)
    monkeypatch.setattr(send, "own_target", lambda *a, **k: "origin")
    monkeypatch.setattr(send, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(send, "_session_entries", lambda: [])
    monkeypatch.setattr(send, "_mirror_name", lambda n: "")
    monkeypatch.setattr(roster, "_mirror_control", lambda req: repulls.append(req) or {"ok": True})
    monkeypatch.setattr(send, "_sibling", lambda f, m: roster if f == "unimatrix-roster.py" else _load(f, m))
    return send.main(argv), stub, repulls


def _repull_ops(stub, repulls) -> list:
    """Every non-send, non-list op the send path issued through the stub router."""
    return [r.get("op") for r in stub.reqs if r.get("op") not in ("send", "list")]


def test_a_first_miss_re_pulls_the_roster_mirror_once_and_retries_before_any_undelivered_line(monkeypatch, capsys):
    miss = {"ok": False, "miss": True, "error": "no session is registered under the name coordinator-content-repo-d3.mac-mini"}
    hit = {"ok": True, "msg_id": "m1", "written": True, "reached": MAC_NAME, "reached_box": MAC_BOX}
    rc, stub, repulls = _main(monkeypatch, [miss, hit], ["--to", "coordinator-content-repo-d3.mac-mini", "hi"])
    cap = capsys.readouterr()
    sends = [r for r in stub.reqs if r.get("op") == "send"]
    assert len(sends) == 2, stub.reqs
    assert _repull_ops(stub, repulls) == ["sync-mirrors"], (stub.reqs, repulls)
    assert rc == 0 and "undelivered:" not in cap.err


def test_a_miss_that_the_re_pull_does_not_cure_is_retried_once_and_then_undelivered(monkeypatch, capsys):
    miss = {"ok": False, "miss": True, "error": "no session is registered under the name gone"}
    rc, stub, repulls = _main(monkeypatch, [miss], ["--to", "gone", "hi"])
    cap = capsys.readouterr()
    assert len([r for r in stub.reqs if r.get("op") == "send"]) == 2, stub.reqs
    assert _repull_ops(stub, repulls) == ["sync-mirrors"]
    assert rc == 1 and "undelivered: gone: no session is registered under the name gone" in cap.err


def test_the_undelivered_line_carries_a_long_router_error_whole(monkeypatch, capsys):
    error = "no session is registered under the name x; " + " ".join(f"candidate-{i:03d}.Mac-mini" for i in range(40))
    assert len(error) > 400
    refusal = {"ok": False, "error": error}
    rc, _, _ = _main(monkeypatch, [refusal], ["--to", "x", "hi"])
    err = capsys.readouterr().err
    assert rc == 1 and f"undelivered: x: {error}" in err


class _FakeRoute:
    def __init__(self, owner) -> None:
        self.owner = owner


class _FakeLiveness:
    def __init__(self, live) -> None:
        self.live = live

    def supervisor_live(self, row) -> bool:
        return row["pid"] in self.live


class _FakeRoster:
    """Records request_repull; `acks` is how many repull_pending polls stay True per pid before the request vanishes."""

    def __init__(self, live, acks) -> None:
        self.live, self.acks, self.requested, self.polls = live, dict(acks), [], {}

    def _liveness(self):
        return _FakeLiveness(self.live)

    def request_repull(self, pid, birth) -> None:
        self.requested.append((pid, birth))

    def repull_pending(self, pid, birth) -> bool:
        self.polls[pid] = self.polls.get(pid, 0) + 1
        return self.polls[pid] <= self.acks.get(pid, 0)


def _repull(monkeypatch, tmp_path, fake, wait=None):
    r = _router_over(tmp_path, _mac_mirror())
    r.mirror_routes = {("far", f"sock{pid}"): _FakeRoute(("mirror", pid, f"b{pid}")) for pid in (1, 2, 3)}
    r.mirror_routes[("far", "plain")] = _FakeRoute("not-a-tuple")
    monkeypatch.setattr(router, "_roster", lambda: fake)
    monkeypatch.setattr(r, "REPULL_POLL_SECONDS", 0.0)
    if wait is not None:
        monkeypatch.setattr(r, "REPULL_WAIT_SECONDS", wait)
    import asyncio
    return asyncio.run(r._repull_mirrors())


def test_repull_asks_only_live_supervisors_and_reports_those_that_acknowledged(monkeypatch, tmp_path):
    fake = _FakeRoster(live={1, 2}, acks={1: 2})
    got = _repull(monkeypatch, tmp_path, fake)
    assert sorted(fake.requested) == [(1, "b1"), (2, "b2")]
    assert got == {"ok": True, "asked": 2, "repulled": 2}


def test_repull_gives_up_on_a_supervisor_that_never_acknowledges_within_the_cap(monkeypatch, tmp_path):
    fake = _FakeRoster(live={1, 2}, acks={2: 10 ** 9})
    got = _repull(monkeypatch, tmp_path, fake, wait=0.05)
    assert got == {"ok": True, "asked": 2, "repulled": 1}
