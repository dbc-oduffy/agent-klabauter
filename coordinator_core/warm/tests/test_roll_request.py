"""The SSH engine-roll handoff: request, claim and result files, the caller's wait and the desktop side's serve."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import engine_converge, engine_roll, roll_request


class _Clock:
    """A fake clock whose sleep advances it, optionally running a hook at each sleep."""

    def __init__(self, hook=None, step=10.0):
        self.t = 1000.0
        self.hook = hook
        self.step = step

    def now(self):
        return self.t

    def sleep(self, _secs):
        self.t += self.step
        if self.hook:
            self.hook(self)


def _ok(clone, now):
    return {"clone": clone, "outcome": "rolled", "ok": True, "reason": ""}


def _hand(directory, clone="/abs/clone", clock=None, **kw):
    clock = clock or _Clock()
    return roll_request.hand_over(
        Path(clone), kw.pop("now", False), directory=directory, clock=clock.now, sleep=clock.sleep,
        launchctl=kw.pop("launchctl", lambda label: None), **kw,
    )


def _serve_when_present(directory, perform=_ok, clock=None):
    def hook(c):
        if list(directory.glob("*.request")):
            roll_request.serve(perform, directory=directory, clock=c.now, refused=lambda: False)

    return hook


def test_the_desktop_result_is_returned_with_who_performed_it(tmp_path):
    clock = _Clock()
    clock.hook = _serve_when_present(tmp_path, clock=clock)
    out = _hand(tmp_path, clock=clock)
    assert out["outcome"] == "rolled" and out["ok"] is True and out["performed_by"] == "desktop-session"
    assert list(tmp_path.iterdir()) == []


def test_nothing_took_it_reports_that_and_leaves_no_request(tmp_path):
    out = _hand(tmp_path, take_bound=30.0)
    assert out["outcome"] == "roll_needs_desktop_session" and out["ok"] is False
    assert "nothing" in out["reason"] and "performed_by" not in out
    assert list(tmp_path.iterdir()) == []


def test_taken_but_unfinished_names_the_result_path(tmp_path):
    def take(c):
        for req in tmp_path.glob("*.request"):
            os.rename(req, tmp_path / f"{req.stem}.taken")

    out = _hand(tmp_path, clock=_Clock(hook=take), result_bound=50.0)
    assert out["outcome"] == "roll_unfinished" and out["ok"] is False
    assert ".result" in out["reason"] and str(tmp_path) in out["reason"]
    assert len(list(tmp_path.glob("*.taken"))) == 1


def test_a_claim_that_beats_the_withdrawal_keeps_the_caller_waiting_for_the_result(tmp_path, monkeypatch):
    def claim_then_lose(directory, request_id):
        os.rename(directory / f"{request_id}.request", directory / f"{request_id}.taken")
        (directory / f"{request_id}.result").write_text(json.dumps({"outcome": "rolled", "ok": True}))
        return False

    monkeypatch.setattr(roll_request, "_withdraw", claim_then_lose)
    out = _hand(tmp_path, take_bound=30.0)
    assert out["outcome"] == "rolled" and out["ok"] is True


def test_a_claim_and_a_withdrawal_racing_have_exactly_one_winner(tmp_path):
    for i in range(40):
        rid = f"r{i}"
        (tmp_path / f"{rid}.request").write_text("{}")
        gate = threading.Barrier(2)
        wins = []

        def claim():
            gate.wait()
            try:
                os.rename(tmp_path / f"{rid}.request", tmp_path / f"{rid}.taken")
                wins.append("claim")
            except OSError:
                pass

        def withdraw():
            gate.wait()
            if roll_request._withdraw(tmp_path, rid):
                wins.append("withdraw")

        threads = [threading.Thread(target=claim), threading.Thread(target=withdraw)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(wins) == 1, wins
        assert (tmp_path / f"{rid}.taken").exists() is (wins == ["claim"])


def test_an_expired_request_is_never_rolled(tmp_path):
    performed = []
    (tmp_path / "old.request").write_text(
        json.dumps({"id": "old", "clone": "/c", "now": False, "requested_at": 0.0, "expires_at": 10.0})
    )
    out = roll_request.serve(lambda c, n: performed.append(c) or {}, directory=tmp_path, clock=lambda: 11.0, refused=lambda: False)
    assert out["outcome"] == "no_requests" and performed == []
    assert not (tmp_path / "old.request").exists() and not list(tmp_path.glob("*.taken"))


def test_an_unreadable_request_is_discarded(tmp_path):
    (tmp_path / "bad.request").write_text("not json")
    out = roll_request.serve(lambda c, n: {}, directory=tmp_path, refused=lambda: False)
    assert out["outcome"] == "no_requests" and not (tmp_path / "bad.request").exists()


def test_a_caller_whose_request_was_discarded_as_expired_says_nothing_took_it(tmp_path):
    performed = []

    def hook(c):
        # the clock has passed expiry: the desktop side's pass discards the request before the caller withdraws
        if c.t >= 1000.0 + 30.0:
            roll_request.serve(lambda cl, n: performed.append(cl) or {}, directory=tmp_path, clock=c.now, refused=lambda: False)

    out = _hand(tmp_path, clock=_Clock(hook=hook, step=40.0), take_bound=30.0)
    assert out["outcome"] == "roll_needs_desktop_session" and out["ok"] is False
    assert performed == []


def test_a_relative_clone_arrives_absolute(tmp_path):
    seen = []
    clock = _Clock()
    clock.hook = _serve_when_present(tmp_path, perform=lambda c, n: seen.append(c) or _ok(c, n), clock=clock)
    _hand(tmp_path, clone="rel/engine", clock=clock)
    assert seen == [os.path.abspath("rel/engine")] and os.path.isabs(seen[0])


def test_now_reaches_perform(tmp_path):
    seen = []
    clock = _Clock()
    clock.hook = _serve_when_present(tmp_path, perform=lambda c, n: seen.append(n) or _ok(c, n), clock=clock)
    _hand(tmp_path, now=True, clock=clock)
    assert seen == [True]


def test_two_servers_claim_one_request_once(tmp_path):
    (tmp_path / "a.request").write_text(
        json.dumps({"id": "a", "clone": "/c", "now": False, "requested_at": time.time(), "expires_at": time.time() + 100})
    )
    performed = []
    gate = threading.Barrier(2)

    def run():
        gate.wait()
        roll_request.serve(lambda c, n: performed.append(c) or _ok(c, n), directory=tmp_path, refused=lambda: False)

    threads = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert performed == ["/c"]
    assert len(list(tmp_path.glob("*.result"))) == 1


def test_a_refused_session_claims_nothing(tmp_path):
    (tmp_path / "a.request").write_text(
        json.dumps({"id": "a", "clone": "/c", "now": False, "requested_at": 0, "expires_at": time.time() + 100})
    )
    out = roll_request.serve(lambda c, n: pytest.fail("performed"), directory=tmp_path, refused=lambda: True)
    assert out["outcome"] == "roll_needs_desktop_session" and out["ok"] is False
    assert (tmp_path / "a.request").exists() and not list(tmp_path.glob("*.taken"))


def test_an_exception_from_perform_becomes_an_error_result(tmp_path):
    (tmp_path / "a.request").write_text(
        json.dumps({"id": "a", "clone": "/c", "now": False, "requested_at": 0, "expires_at": time.time() + 100})
    )

    def boom(c, n):
        raise RuntimeError("no disk")

    roll_request.serve(boom, directory=tmp_path, refused=lambda: False)
    state, payload = roll_request.read_state(tmp_path, "a")
    assert state == "done" and payload["outcome"] == "error" and "no disk" in payload["reason"]


def test_a_reader_sees_taken_with_no_result_then_the_whole_result(tmp_path):
    (tmp_path / "a.request").write_text(
        json.dumps({"id": "a", "clone": "/c", "now": False, "requested_at": 0, "expires_at": time.time() + 100})
    )
    claimed, release = threading.Event(), threading.Event()

    def perform(c, n):
        claimed.set()
        assert release.wait(10)
        return {"clone": c, "outcome": "rolled", "ok": True, "reason": "", "installs": {"unimatrix": "current"}}

    t = threading.Thread(target=lambda: roll_request.serve(perform, directory=tmp_path, refused=lambda: False))
    t.start()
    assert claimed.wait(10)
    assert roll_request.read_state(tmp_path, "a") == ("taken", None)
    release.set()
    t.join(10)
    state, payload = roll_request.read_state(tmp_path, "a")
    assert state == "done" and payload["installs"] == {"unimatrix": "current"} and payload["performed_by"] == "desktop-session"


def test_old_taken_result_and_withdrawn_files_are_swept(tmp_path):
    old, fresh = tmp_path / "o.result", tmp_path / "f.result"
    for path in (old, fresh, tmp_path / "o.taken", tmp_path / "o.withdrawn"):
        path.write_text("{}")
    long_ago = time.time() - 2 * 86400
    for path in (old, tmp_path / "o.taken", tmp_path / "o.withdrawn"):
        os.utime(path, (long_ago, long_ago))
    roll_request.serve(lambda c, n: {}, directory=tmp_path, refused=lambda: False)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["f.result"]


@pytest.fixture
def wired(tmp_path, monkeypatch):
    monkeypatch.setattr(roll_request, "requests_dir", lambda: tmp_path / "reqs")
    monkeypatch.setattr(engine_converge, "record_path", lambda: tmp_path / "engine-converge.json")
    monkeypatch.setattr(roll_request, "TAKE_BOUND_SECS", 0.4)
    monkeypatch.setattr(roll_request, "RESULT_BOUND_SECS", 5.0)
    monkeypatch.setattr(roll_request, "POLL_SECS", 0.02)
    monkeypatch.setattr(roll_request, "_launchctl_kickstart", lambda label: None)
    clone = tmp_path / "clone"
    (clone / "coordinator_core").mkdir(parents=True)
    return clone


def _refusing_roll(clone, **kw):
    return {"clone": str(clone), "outcome": "roll_needs_desktop_session", "ok": False, "reason": "ssh"}


def test_main_prints_the_desktop_result_and_exits_by_its_ok(wired, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(engine_roll, "roll", _refusing_roll)
    for ok, code in ((True, 0), (False, 1)):
        stop = threading.Event()

        def desktop():
            while not stop.is_set():
                if (tmp_path / "reqs").is_dir():
                    roll_request.serve(
                        lambda c, n: {"clone": c, "outcome": "rolled" if ok else "roll_waiting", "ok": ok},
                        directory=tmp_path / "reqs", refused=lambda: False,
                    )
                time.sleep(0.02)

        t = threading.Thread(target=desktop)
        t.start()
        try:
            rc = engine_roll.main(["--clone", str(wired)])
        finally:
            stop.set()
            t.join()
        out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert rc == code and out["ok"] is ok and out["performed_by"] == "desktop-session"
    assert not list((tmp_path / "reqs").glob("*.request"))


def test_main_says_nothing_took_it_and_exits_one(wired, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(engine_roll, "roll", _refusing_roll)
    assert engine_roll.main(["--clone", str(wired)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "roll_needs_desktop_session" and "performed_by" not in out
    assert not list((tmp_path / "reqs").glob("*"))


def test_serve_requests_with_nothing_pending_prints_no_requests(wired, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("coordinator_core.ops.ceremony.detached_spawn.desktop_session_refused", lambda: False)
    assert engine_roll.main(["--serve-requests"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "no_requests" and out["ok"] is True


def test_serve_requests_in_a_refused_session_exits_zero_with_the_refusal(wired, monkeypatch, capsys):
    monkeypatch.setattr("coordinator_core.ops.ceremony.detached_spawn.desktop_session_refused", lambda: True)
    assert engine_roll.main(["--serve-requests"]) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "roll_needs_desktop_session"
