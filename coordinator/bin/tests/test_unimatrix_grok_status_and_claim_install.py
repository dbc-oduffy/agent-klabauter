"""Grok SessionStart seat claim: the hook body claims by the session's roster peer name and never fails."""
import importlib.util
import io
import json
import os
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix.adapters import grok

SID = "01a1c000-0000-7000-8000-000000000001"


@pytest.fixture(autouse=True)
def grok_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grokhome"))
    monkeypatch.setattr(grok, "native_session_kind", lambda *a, **k: "headless")


def register(home, cwd, sid=SID):
    home.mkdir(parents=True, exist_ok=True)
    (home / "active_sessions.json").write_text(json.dumps([{"cwd": str(cwd), "pid": os.getpid(), "session_id": sid}]))


def recorder(calls):
    def claim(name, sid, repo):
        calls.append((name, sid, repo))
        return {"claimed": name == "grok-group-em", "reason": "claimed" if name == "grok-group-em" else "not-seat-name"}
    return claim


def test_registered_seat_session_claims_with_bare_roster_name(tmp_path):
    cwd = tmp_path / "group-em"
    cwd.mkdir()
    home = tmp_path / "grokhome"
    register(home, cwd)
    calls = []
    result = grok.session_start_claim({"session_id": SID, "cwd": str(cwd)}, home=home, claim=recorder(calls))
    assert result == {"claimed": True, "reason": "claimed"}
    assert calls[0] == ("grok-group-em", SID, str(cwd))


def test_unregistered_session_falls_back_to_cwd_derived_name(tmp_path):
    cwd = tmp_path / "group-em"
    cwd.mkdir()
    calls = []
    result = grok.session_start_claim({"session_id": SID, "cwd": str(cwd)}, home=tmp_path / "none", claim=recorder(calls))
    assert result["claimed"] is True and calls == [("grok-group-em", SID, str(cwd))]


def test_non_seat_session_is_not_claimed(tmp_path):
    cwd = tmp_path / "myrepo"
    cwd.mkdir()
    register(tmp_path / "grokhome", cwd)
    calls = []
    result = grok.session_start_claim({"session_id": SID, "cwd": str(cwd)}, home=tmp_path / "grokhome",
                                      claim=recorder(calls))
    assert result["claimed"] is False and {c[0] for c in calls} == {"grok-myrepo", f"grok-myrepo.{grok._box_suffix()[1:]}"}


def test_payload_without_session_does_not_claim():
    calls = []
    assert grok.session_start_claim({}, claim=recorder(calls)) == {"claimed": False, "reason": "no-session"}
    assert calls == []


def test_real_engine_claim_loads_and_refuses_a_non_seat_name(tmp_path):
    cwd = tmp_path / "group-em"
    cwd.mkdir()
    claim = grok._engine_claim()
    assert claim is not None
    assert claim("grok-myrepo", SID, str(cwd), directory=tmp_path / "holder")["reason"] == "not-seat-name"


def test_main_never_raises_and_returns_zero(tmp_path):
    def boom(*a, **k):
        raise RuntimeError("engine fault")
    assert grok.session_start_main(io.StringIO("not json"), claim=boom) == 0
    assert grok.session_start_main(io.StringIO(json.dumps({"session_id": SID, "cwd": str(tmp_path)})), claim=boom) == 0
    assert grok.session_start_main(io.StringIO(""), claim=boom) == 0


def test_script_entry_runs_session_start_main(monkeypatch):
    spec = importlib.util.spec_from_file_location("grok_session_claim", BIN / "unimatrix-grok-session-claim.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(grok, "session_start_main", lambda: 0)
    assert mod.main([]) == 0
