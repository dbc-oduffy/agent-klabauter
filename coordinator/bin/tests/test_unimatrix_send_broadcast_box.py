"""unimatrix-send --broadcast-box: EM-gated same-box broadcast through the per-peer send path."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_bcast", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

LOCAL = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_bcast").local_box()
ME = "me-session"

_ROWS = [
    {"name": "live-a", "box": LOCAL, "this_box": True, "vendor": "codex"},
    {"name": "live-b", "box": LOCAL, "this_box": True, "vendor": "codex"},
    {"name": "live-c", "box": LOCAL, "this_box": True, "vendor": "codex"},
    {"name": "unk", "box": LOCAL, "this_box": True, "vendor": "codex", "fake_alive": "unknown"},
    {"name": "stale-x", "box": LOCAL, "this_box": True, "vendor": "codex", "stale": True},
    {"name": "dead-x", "box": LOCAL, "this_box": True, "vendor": "codex", "fake_alive": "no"},
    {"name": "far-x", "box": "some-other-box", "this_box": False, "vendor": "codex"},
    {"name": ME, "box": LOCAL, "this_box": True, "vendor": "codex"},
]


class _FakeRouter:
    ROUTER_ENDPOINT_SEED = "router"

    def __init__(self, rows):
        self.rows = rows
        self.sends = []

    def endpoint_path(self, seed, endpoint_dir=None):
        return "ctl"

    def request_line(self, ctl, req):
        if req["op"] == "list":
            return {"ok": True, "reachable": [r["name"] for r in self.rows], "agents": self.rows, "peers": []}
        self.sends.append(req)
        return {"ok": True, "written": True, "msg_id": "m-" + req["to"]}


@pytest.fixture
def router(monkeypatch, tmp_path):
    for key in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
                "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE",
                "UNIMATRIX_BROADCAST_WINDOW_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    fake = _FakeRouter(_ROWS)
    relay_calls = []
    monkeypatch.setattr(us, "_router", lambda: fake)
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: ME)
    monkeypatch.setattr(us, "own_target", lambda *a, **k: "target")
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    monkeypatch.setattr(us, "_mirror_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_clear_send_miss", lambda name: None)
    monkeypatch.setattr(us, "_alive_cell", lambda row: row.get("fake_alive", "yes"))
    monkeypatch.setattr(us, "relay_outcome", lambda *a, **k: relay_calls.append(a))
    fake.relay_calls = relay_calls
    return fake


def _em(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "em-sid")


def test_em_broadcast_reaches_live_same_box_rows_only(router, monkeypatch, capsys):
    _em(monkeypatch)
    assert us.main(["--broadcast-box", "hi"]) == 0
    out = capsys.readouterr().out
    assert sorted(s["to"] for s in router.sends) == ["live-a", "live-b", "live-c", "unk"]
    assert all(s["op"] == "send" and s["text"] == "hi" for s in router.sends)
    assert len([ln for ln in out.splitlines() if ln.startswith("sent to ")]) == 4
    for skipped in ("far-x", "stale-x", "dead-x", ME):
        assert skipped not in out
    assert router.relay_calls == []


@pytest.mark.parametrize("mark", [
    {"COORDINATOR_PARENT_SESSION_ID": "parent-sid"},
    {"COORDINATOR_AGENT_WORKER": "1"},
    {"COORDINATOR_AGENT_ROLE": "executor"},
])
def test_worker_marked_caller_is_refused(router, monkeypatch, capsys, mark):
    _em(monkeypatch)
    for k, v in mark.items():
        monkeypatch.setenv(k, v)
    assert us.main(["--broadcast-box", "hi"]) != 0
    assert "refused: --broadcast-box is EM-only" in capsys.readouterr().err
    assert router.sends == []


def test_caller_without_a_session_id_is_refused(router, capsys):
    assert us.main(["--broadcast-box", "hi"]) != 0
    assert "refused: --broadcast-box is EM-only" in capsys.readouterr().err
    assert router.sends == []


def test_second_broadcast_inside_window_is_refused_with_next_allowed_time(router, monkeypatch, capsys):
    _em(monkeypatch)
    assert us.main(["--broadcast-box", "one"]) == 0
    capsys.readouterr()
    sent = len(router.sends)
    assert us.main(["--broadcast-box", "two"]) != 0
    assert "next allowed at 20" in capsys.readouterr().err
    assert len(router.sends) == sent


def test_unreachable_router_does_not_spend_the_window(router, monkeypatch, capsys):
    _em(monkeypatch)
    real = router.request_line

    def down(ctl, req):
        raise ConnectionRefusedError("down")

    router.request_line = down
    assert us.main(["--broadcast-box", "hi"]) == 1
    router.request_line = real
    capsys.readouterr()
    assert us.main(["--broadcast-box", "hi"]) == 0


def test_help_lists_the_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        us.main(["--help"])
    assert exc.value.code == 0
    assert "--broadcast-box" in capsys.readouterr().out


def test_flag_clashes_with_to(router, monkeypatch):
    _em(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        us.main(["--broadcast-box", "hi", "--to", "live-a"])
    assert exc.value.code == 2
    assert router.sends == []


def test_broadcast_after_the_window_elapses_is_allowed(router, monkeypatch, capsys):
    _em(monkeypatch)
    monkeypatch.setenv("UNIMATRIX_BROADCAST_WINDOW_SECONDS", "1")
    real_time = us.time.time
    assert us.main(["--broadcast-box", "one"]) == 0
    monkeypatch.setattr(us.time, "time", lambda: real_time() + 5)
    capsys.readouterr()
    assert us.main(["--broadcast-box", "two"]) == 0


def test_corrupt_rate_state_reads_as_no_prior_broadcast(router, monkeypatch, tmp_path, capsys):
    _em(monkeypatch)
    assert us.main(["--broadcast-box", "one"]) == 0
    for f in (tmp_path / "settings").rglob("broadcast/*.json"):
        f.write_text("{not json", encoding="utf-8")
    capsys.readouterr()
    assert us.main(["--broadcast-box", "two"]) == 0
    assert "rate state unreadable" in capsys.readouterr().err
