"""A headless worker's unimatrix-send inherits its launching session binding or halts naming groupem.admission_post."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_hpb", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

REFUSAL = "no unique live sender binding: no live local session row carries native session id w"


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp) -> None:
        self.resp, self.reqs = resp, []

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req):
        self.reqs.append(req)
        return self.resp


NATIVE_IDENTITY_SLOTS = ("MUSE_SESSION_ID", "MUSE_THREAD_ID", "VIBE_SESSION_ID", "CODEX_THREAD_ID",
                         "ANTIGRAVITY_CONVERSATION_ID", "UNIMATRIX_GROK_SESSION_ID", "CLAUDE_SESSION_ID",
                         "CLAUDE_CODE_SESSION_ID", "GROK_SESSION_ID")


@pytest.fixture(params=["CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"])
def run(request, monkeypatch, tmp_path):
    for key, sub in (("CLAUDE_CONFIG_DIR", "claude"), ("VIBE_HOME", "vibe"), ("COORDINATOR_SETTINGS_HOME", "settings"),
                     ("XDG_DATA_HOME", "xdg")):
        monkeypatch.setenv(key, str(tmp_path / sub))
    for key in ("COORDINATOR_PARENT_SESSION_ID", *NATIVE_IDENTITY_SLOTS):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(request.param, "worker-own")
    monkeypatch.setattr(us, "_grok_target", lambda: "")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_muse_ancestor_root", lambda *a, **k: "")

    def go(resp, entries, parent=None):
        if parent:
            monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", parent)
        fake = _Router(resp)
        monkeypatch.setattr(us, "_router", lambda: fake)
        monkeypatch.setattr(us, "_session_entries", lambda: entries)
        return us.main(["--to", "G", "admit"]), fake
    return go


def test_inherits_the_launching_session_row(run):
    rc, fake = run({"ok": True, "msg_id": "m"}, [{"name": "L", "pid": 1, "sessionId": "P"}], parent="P")
    assert rc == 0
    assert fake.reqs[0]["as_session"] == "L" and fake.reqs[0]["as_target"] == "P"


def test_no_parent_row_halts_naming_the_admission_route(run, capsys):
    rc, fake = run({"ok": False, "error": REFUSAL}, [], parent="P")
    err = capsys.readouterr().err
    assert rc == 1 and "as_session" not in fake.reqs[0]
    assert "groupem.admission_post" in err and "next:" in err and '"session_id":"P"' in err and "declared_peak_mb" in err


def test_without_parent_id_the_refusal_is_unchanged(run, capsys):
    rc, _ = run({"ok": False, "error": REFUSAL}, [])
    err = capsys.readouterr().err
    assert rc == 1 and REFUSAL in err and "groupem.admission_post" not in err


def test_two_rows_with_the_parent_id_inherit_nothing(run):
    rows = [{"name": "L1", "pid": 1, "sessionId": "P"}, {"name": "L2", "pid": 2, "sessionId": "P"}]
    _, fake = run({"ok": True, "msg_id": "m"}, rows, parent="P")
    assert "as_session" not in fake.reqs[0] and fake.reqs[0]["as_target"] == "worker-own"


def test_parent_binding_unit():
    env = {"COORDINATOR_PARENT_SESSION_ID": "P"}
    assert us._parent_binding(env, [{"name": "L", "sessionId": "P"}]) == ("L", "P")
    assert us._parent_binding(env, []) == ("", "P")
    assert us._parent_binding({}, [{"name": "L", "sessionId": "P"}]) == ("", "")


def test_held_line_states_deliver_by_and_earlier_outcomes():
    plain = us.held_line("G", {"pending": 2, "oldest_age_s": 5})
    assert plain == "held for G: 2 pending, oldest 5s"
    rich = us.held_line("G", {"pending": 1, "oldest_age_s": 5, "deliver_by": 0, "outcomes": {"a": "expired"}})
    assert "hold ages out at" in rich and "delivers" not in rich and "1 earlier not handed off (expired)" in rich


def test_injected_reply_prints_injected_line(run, capsys):
    rc, _ = run({"ok": True, "injected": True, "msg_id": "m9"}, [])
    assert rc == 0 and "queued for G: m9" in capsys.readouterr().out


def _wr():
    return us._core_module("worker_records")


def test_worker_env_stamps_run_row_and_failed_send_records_refusal(run, monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_WORKFLOW_RUN_ID", "run-abc12345")
    monkeypatch.setenv("COORDINATOR_WORKFLOW_ROW_ID", "C9")
    (Path(us.os.environ["COORDINATOR_SETTINGS_HOME"])).mkdir(parents=True, exist_ok=True)
    rc, fake = run({"ok": False, "error": REFUSAL}, [])
    assert rc == 1 and REFUSAL in capsys.readouterr().err
    assert fake.reqs[0]["run"] == "run-abc12345" and fake.reqs[0]["row"] == "C9"
    assert _wr().read_refusal("run-abc12345", "C9") == REFUSAL


def test_successful_send_records_no_refusal(run, monkeypatch):
    monkeypatch.setenv("COORDINATOR_WORKFLOW_RUN_ID", "run-abc12345")
    monkeypatch.setenv("COORDINATOR_WORKFLOW_ROW_ID", "C9")
    Path(us.os.environ["COORDINATOR_SETTINGS_HOME"]).mkdir(parents=True, exist_ok=True)
    rc, fake = run({"ok": True, "msg_id": "m"}, [])
    assert rc == 0 and fake.reqs[0]["run"] == "run-abc12345"
    assert _wr().read_refusal("run-abc12345", "C9") is None


def test_without_worker_env_nothing_is_stamped_or_recorded(run, monkeypatch):
    monkeypatch.delenv("COORDINATOR_WORKFLOW_RUN_ID", raising=False)
    monkeypatch.delenv("COORDINATOR_WORKFLOW_ROW_ID", raising=False)
    Path(us.os.environ["COORDINATOR_SETTINGS_HOME"]).mkdir(parents=True, exist_ok=True)
    rc, fake = run({"ok": False, "error": REFUSAL}, [])
    assert rc == 1 and "run" not in fake.reqs[0] and "row" not in fake.reqs[0]


def test_failed_record_write_warns_and_keeps_exit_1(run, monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_WORKFLOW_RUN_ID", "run-abc12345")
    monkeypatch.setenv("COORDINATOR_WORKFLOW_ROW_ID", "C9")
    rc, _ = run({"ok": False, "error": REFUSAL}, [])
    err = capsys.readouterr().err
    assert rc == 1 and "warning: send refusal not recorded" in err and REFUSAL in err
