"""A far router restart re-binds every live mirror to its new far pid in one sync, with real mirror records."""
import importlib.util
import json
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
SOCKS = [f"/tmp/cc-socks/face-{i}.sock" for i in range(3)]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, BIN / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeProc:
    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    roster = _load("unimatrix_roster_router_restart", "unimatrix-roster.py")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    killed = []
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill", killed.append)
    monkeypatch.setattr(roster, "proc_start", lambda p, platform=None: "1")
    monkeypatch.setattr(roster, "live_sessions", lambda: [])
    monkeypatch.setattr(roster, "remote_ip", lambda remote: "")
    cfg = roster.parse_args(["bridge.log", "--remote", "farbox", "--key", "k"])
    return roster, sessions, killed, cfg


def far_row(i, pid, sid, name=None):
    entry = {"pid": pid, "name": name or f"far-{i}", "messagingSocketPath": SOCKS[i], "sessionId": sid,
             "pidDomain": "dom-1", "procStart": f"ps-{pid}", "status": "idle", "updatedAt": 5,
             "cwd": "/work/x", "vendor": "claude"}
    if sid is None:
        entry.pop("sessionId")
    return {"entry": entry, "key": "K"}


def put_mirror(env, i, row):
    """A mirror record exactly as the roster writes it for `row`."""
    roster, sessions, _, cfg = env
    d = roster.mirror_record(row, cfg, [], roster.supervisor_fields(), "")
    d.update(pid=70 + i, procStart="1", pidDomain="local", messagingSocketPath=f"/tmp/local-{i}.sock")
    (sessions / f"{70 + i}.json").write_text(json.dumps(d))


def read(sessions, i):
    return json.loads((sessions / f"{70 + i}.json").read_text())


@pytest.mark.parametrize("new_sid", ["sid-new", None])
def test_a_router_restart_rebinds_every_mirror_in_one_sync(env, new_sid):
    old = {i: far_row(i, 100 + i, f"sid-old-{i}") for i in range(3)}
    for i, r in old.items():
        put_mirror(env, i, r)
    new = {SOCKS[i]: far_row(i, 900 + i, new_sid and f"{new_sid}-{i}") for i in range(3)}
    lines, bridges = [], {SOCKS[i]: FakeProc(70 + i) for i in range(3)}
    env[0].sync(bridges, new, env[3], lines.append)
    assert not any("MISROUTE" in m for m in lines) and env[2] == []
    for i in range(3):
        d = read(env[1], i)
        assert d["farPid"] == 900 + i
        if new_sid:
            assert d["sessionId"] == f"{new_sid}-{i}"
    assert env[0].crossed_mirrors(bridges, new) == []


@pytest.mark.parametrize("order", ["dead-first", "dead-last"])
def test_a_dead_pid_row_listed_beside_the_live_one_never_wins_the_socket(env, order):
    dead, live = far_row(0, 100, "sid-old-0"), far_row(0, 900, "sid-new-0")
    dead["entry"]["updatedAt"], live["entry"]["updatedAt"] = 5, 50
    fetched = [dead, live] if order == "dead-first" else [live, dead]
    rows = env[0].mirrorable(fetched, set(), set())
    assert rows[SOCKS[0]]["entry"]["pid"] == 900


def test_a_row_without_a_newer_stamp_keeps_the_last_listed_row(env):
    a, b = far_row(0, 100, "s1"), far_row(0, 900, "s2")
    assert env[0].mirrorable([a, b], set(), set())[SOCKS[0]]["entry"]["pid"] == 900


def test_one_failing_refresh_does_not_stop_the_other_mirrors_rebinding(env, monkeypatch):
    roster, sessions, _, cfg = env
    for i in range(3):
        put_mirror(env, i, far_row(i, 100 + i, f"sid-old-{i}"))
    real = roster.rename_live_mirror

    def flaky(pid, sock, row, *a, **k):
        if sock == SOCKS[0]:
            raise TypeError("unexpected far row shape")
        return real(pid, sock, row, *a, **k)

    monkeypatch.setattr(roster, "rename_live_mirror", flaky)
    new = {SOCKS[i]: far_row(i, 900 + i, f"sid-new-{i}") for i in range(3)}
    lines, bridges = [], {SOCKS[i]: FakeProc(70 + i) for i in range(3)}
    roster.sync(bridges, new, cfg, lines.append)
    assert read(sessions, 1)["farPid"] == 901 and read(sessions, 2)["farPid"] == 902
    assert any("refresh mirror" in m and "failed" in m for m in lines)


def _foreign(row, box):
    """`row` stamped with the box it belongs to, as a mirror record of another box's session carries it."""
    row["entry"]["unimatrixBox"] = box
    return row


def test_three_box_a_far_row_stamped_for_a_third_box_is_never_mirrored(env):
    """Mac mirrors gipsy; gipsy re-lists a machine-a session it mirrors: Mac must not bind it under gipsy's label."""
    roster, _, _, cfg = env
    native, unstamped = far_row(0, 100, "s0"), far_row(1, 101, "s1")
    own_stamped = _foreign(far_row(2, 102, "s2"), roster._contract().box_id("farbox"))
    relisted = _foreign(far_row(0, 103, "s3", name="far-0"), "machine-a")
    relisted["entry"]["messagingSocketPath"] = "/tmp/cc-socks/far-0.machine-a.sock"
    wanted = roster.mirrorable([native, unstamped, own_stamped, relisted], set(), set(), (), cfg.remote)
    assert set(wanted) == {SOCKS[0], SOCKS[1], SOCKS[2]}
    assert roster.mirrorable([relisted], set(), set()) != {}  # no remote named: no origin judgement


def test_a_far_row_stamped_with_its_own_box_alias_spelling_stays_native(env):
    roster, _, _, cfg = env
    row = _foreign(far_row(0, 100, "s0"), "FARBOX-lan")
    assert SOCKS[0] in roster.mirrorable([row], set(), set(), (), cfg.remote)


def test_three_box_sync_drops_a_mirror_bound_to_a_row_the_far_box_re_exports(env):
    """A bridge made while gipsy re-listed a machine-a session is unmirrored once the row is stamped for a third box."""
    roster, sessions, killed, cfg = env
    native = far_row(0, 100, "s0")
    relisted = far_row(1, 101, "s1")
    put_mirror(env, 0, native)
    put_mirror(env, 1, relisted)
    _foreign(relisted, "machine-a")
    bridges = {SOCKS[0]: FakeProc(70), SOCKS[1]: FakeProc(71)}
    lines = []
    for _ in range(roster.ABSENT_POLLS_BEFORE_UNMIRROR):
        wanted = roster.mirrorable([native, relisted], set(), set(), (), cfg.remote)
        roster.sync(bridges, wanted, cfg, lines.append)
    assert set(bridges) == {SOCKS[0]} and killed == [71]
    assert not (sessions / "71.json").exists() and (sessions / "70.json").exists()


SID_A, SID_B = "11111111-aaaa-4000-8000-00000000000a", "22222222-bbbb-4000-8000-00000000000b"


def _router_with_two_carriers(tmp_path, monkeypatch):
    import os
    router = _load("restart_rebind_router", "unimatrix-peer-router.py")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    for i, sid in enumerate((SID_A, SID_B)):
        row = {"name": "twin-1a", "sessionId": sid, "vendor": "claude", "pid": os.getpid(),
               "messagingSocketPath": f"/near/twin-{i}.sock"}
        (sessions / f"{i}.json").write_text(json.dumps(row), encoding="utf-8")
    r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True, raising=False)
    return r


def test_every_form_the_ambiguity_error_offers_selects_one_session(tmp_path, monkeypatch):
    r = _router_with_two_carriers(tmp_path, monkeypatch)
    rows = r._session_rows()
    assert r.resolve_send_target("twin-1a", rows=rows).get("ok") is not True
    assert "ambiguous" in r.last_refusal
    for sock in ("/near/twin-0.sock", "/near/twin-1.sock"):
        got = r.resolve_send_target(f"twin-1a@{sock}", rows=rows)
        assert got.get("ok") is True and got["endpoint"] == sock
    assert r.resolve_send_target("twin-1a@/near/nowhere.sock", rows=rows).get("ok") is not True


def test_a_session_id_addresses_exactly_one_session(tmp_path, monkeypatch):
    r = _router_with_two_carriers(tmp_path, monkeypatch)
    rows = r._session_rows()
    assert r.resolve_send_target(f"sid:{SID_B}", rows=rows)["endpoint"] == "/near/twin-1.sock"
    assert r.resolve_send_target("sid:no-such-session", rows=rows).get("ok") is not True
    assert r.resolve_send_target("sid:", rows=rows).get("ok") is not True


def test_the_send_cli_takes_sid_and_refuses_it_beside_to(monkeypatch, capsys):
    send = _load("restart_rebind_send", "unimatrix-send.py")
    sent = []
    monkeypatch.setattr(send, "_router", lambda: type("R", (), {
        "endpoint_path": staticmethod(lambda *a: "ctl"), "ROUTER_ENDPOINT_SEED": 0})())
    monkeypatch.setattr(send, "_send_one", lambda r, ctl, to, text, *_: sent.append((to, text)) or 0)
    assert send.main(["--sid", SID_A, "hello"]) == 0 and sent == [(f"sid:{SID_A}", "hello")]
    with pytest.raises(SystemExit):
        send.main(["--sid", SID_A, "--to", "x", "hello"])
    assert "alternatives" in capsys.readouterr().err
