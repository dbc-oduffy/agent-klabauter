"""grok.wake op: wraps adapters.grok.wake, registered and mapped for lazy dispatch."""
import json

from coordinator_core.ops import _registry_map, grok_wake


def test_registered_and_mapped():
    assert _registry_map.OP_MODULE_MAP["grok.wake"] == "coordinator_core.ops.grok_wake"
    assert grok_wake.PARAMS_SCHEMA["required"] == ["session_id"]


def test_unknown_session_refuses_without_raising(tmp_path):
    result = grok_wake.wake({"session_id": "no-such-session", "home": str(tmp_path)})
    assert result["woke"] is False
    assert result["reason"]


def test_wake_launches_through_injected_seams(tmp_path, monkeypatch):
    grok_wake.wake_session("x", tmp_path)  # primes sys.path for the adapter import
    from _unimatrix.adapters import grok

    monkeypatch.setattr(grok, "inbox_root", lambda home, sid: tmp_path / "inbox" / sid)
    monkeypatch.setattr(grok, "listening_root", lambda home, sid: None)
    monkeypatch.setattr(grok, "_process_live", lambda home, sid, alive: False)
    monkeypatch.setattr(grok, "_wake_cwd", lambda home, sid: str(tmp_path))
    launched = []

    def launcher(argv, log):
        launched.append(argv)
        return 4242

    result = grok_wake.wake_session(
        "sess-1", tmp_path, launcher=launcher, which=lambda name: "/bin/grok", alive=lambda pid: False
    )
    assert result == {"woke": True, "pid": 4242}
    assert launched and "sess-1" in launched[0]
    assert json.loads((tmp_path / "inbox" / "sess-1.wake.json").read_text())["pid"] == 4242


def test_live_session_is_not_woken(tmp_path, monkeypatch):
    grok_wake.wake_session("x", tmp_path)
    from _unimatrix.adapters import grok

    monkeypatch.setattr(grok, "inbox_root", lambda home, sid: tmp_path / "inbox" / sid)
    monkeypatch.setattr(grok, "listening_root", lambda home, sid: tmp_path)
    result = grok_wake.wake_session("sess-1", tmp_path, launcher=lambda a, l: 1)
    assert result["woke"] is False and result["live"] is True
