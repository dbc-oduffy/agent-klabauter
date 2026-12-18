"""`unimatrix-send --from NAME` gives an anonymous cli sender a replyable name; the held line states the 900s tracking bound."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_from", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)


class _Router:
    ROUTER_ENDPOINT_SEED = "x"
    INFLIGHT_AGE_BOUND_S = 900

    def __init__(self) -> None:
        self.reqs = []

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req):
        self.reqs.append(req)
        return {"ok": True, "msg_id": "m"}


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_vibe_route", lambda *a, **k: "")
    monkeypatch.setattr(us, "_muse_route", lambda *a, **k: "")
    monkeypatch.setattr(us, "_session_entries", lambda: [])

    def go(argv, own=""):
        monkeypatch.setattr(us, "own_session_name", lambda *a, **k: own)
        fake = _Router()
        monkeypatch.setattr(us, "_router", lambda: fake)
        return us.main(argv), fake
    return go


def test_from_binds_an_explicit_replyable_name(run):
    rc, fake = run(["--from", "reviewer-x", "--to", "peer", "hello"])
    assert rc == 0
    assert fake.reqs[0]["as_session"] == "reviewer-x" and fake.reqs[0]["as_session_explicit"] is True


def test_no_from_sends_no_as_session(run):
    rc, fake = run(["--to", "peer", "hello"])
    assert rc == 0 and "as_session" not in fake.reqs[0] and "as_session_explicit" not in fake.reqs[0]


def test_a_resolved_own_name_wins_when_from_matches(run):
    rc, fake = run(["--from", "me", "--to", "peer", "hello"], own="me")
    assert rc == 0 and fake.reqs[0]["as_session"] == "me" and "as_session_explicit" not in fake.reqs[0]


def test_a_resolved_name_differing_from_from_is_refused(run, capsys):
    rc, fake = run(["--from", "other", "--to", "peer", "hello"], own="me")
    assert rc == 1 and fake.reqs == []
    assert "--from other" in capsys.readouterr().err


def test_the_parent_binding_stays_ahead_of_from(run, monkeypatch):
    monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", "P")
    monkeypatch.setattr(us, "_parent_binding", lambda env, entries: ("L", "P"))
    rc, fake = run(["--from", "L", "--to", "peer", "hello"])
    assert rc == 0 and fake.reqs[0]["as_session"] == "L" and "as_session_explicit" not in fake.reqs[0]


def test_engine_notice_uses_only_the_fixed_sender_under_inherited_identity(run, monkeypatch):
    monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", "parent-native-id")
    monkeypatch.setenv("CODEX_THREAD_ID", "runner-native-id")
    monkeypatch.setenv("COORDINATOR_WORKFLOW_RUN_ID", "inherited-run")
    monkeypatch.setenv("COORDINATOR_WORKFLOW_ROW_ID", "inherited-row")
    rc, fake = run(["--engine-notice", "--to", "peer", "hello"], own="runner")
    assert rc == 0
    assert fake.reqs == [
        {"op": "send", "to": "peer", "text": "hello", "as": "agent-klabauter-engine", "engine_notice": True}
    ]


def test_engine_notice_cannot_override_the_from_contract(run, capsys):
    with pytest.raises(SystemExit) as exc:
        run(["--engine-notice", "--from", "other", "--to", "peer", "hello"], own="runner")
    assert exc.value.code == 2
    assert "--engine-notice" in capsys.readouterr().err


def test_held_line_states_the_900s_tracking_bound():
    line = us.held_line("codex-a", {"pending": 1, "oldest_age_s": 0, "deliver_by": 1.0})
    assert "900s inflight bound" in line and "late echo reads delivered" in line
