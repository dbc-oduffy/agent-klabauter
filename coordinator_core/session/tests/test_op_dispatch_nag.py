"""op_dispatch_nag: over-bound non-Claude EM nagged; others silent; one git spawn, throttled."""

import json
import subprocess

import pytest

from coordinator_core import warp_fire
from coordinator_core.invoke import __main__ as invoke, dispatch
from coordinator_core.session import op_dispatch_nag as nag

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


_ALL3 = ("f0.txt", "f1.txt", "f2.txt")


def _env(family):
    return {"COORDINATOR_AGENT_PROVIDER": family}


def test_real_nag_text_names_size_and_bound(tmp_path):
    from coordinator_core.session import xs_lane_budget as b

    first = warp_fire.nag_text("s-size", state_dir=tmp_path, host="codex", edit_size=(7, 321))
    assert "7 files / 321 lines" in first
    assert f"{b.BUDGET_FILES} files / {b.BUDGET_LINES} lines" in first
    assert warp_fire.INVOKE_SUBMIT_COMMAND in first
    assert warp_fire.nag_text("s-size", state_dir=tmp_path, host="codex", edit_size=(7, 321)) == ""
    again = warp_fire.nag_text("s-size", state_dir=tmp_path, host="codex", edit_size=(7, 321), repeat=True)
    assert again.startswith(warp_fire.NAG_REPEAT_PREFIX) and "7 files / 321 lines" in again
    assert "files /" not in warp_fire.nag_text("s-none", state_dir=tmp_path, host="codex")


@pytest.mark.parametrize("env,family", [
    ({"CODEX_THREAD_ID": "x"}, "codex"),
    ({"ANTIGRAVITY_CONVERSATION_ID": "x"}, "agy"),
    ({"AGY_SESSION_ID": "x"}, "agy"),
    ({"COORDINATOR_AGENT_VENDOR": "grok"}, "grok"),
    ({"COORDINATOR_AGENT_VENDOR": "muse"}, "muse"),
    ({"COORDINATOR_AGENT_PROVIDER": "mistral"}, "mistral"),
])
def test_family_fallbacks(env, family):
    assert nag.caller_family(env) == family


def test_assignment_advisory_fires_for_muse_without_lane_and_never_for_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(nag.xs_lane_budget, "lane_path", lambda r, sid: tmp_path / "hub" / sid / "lane.json")
    monkeypatch.setattr(warp_fire, "nag_text", lambda *a, **k: "ASSIGN-NAG")
    assert nag.advisory_for_assignment(tmp_path, "s1", _env("muse")) == "ASSIGN-NAG"
    assert nag.advisory_for_assignment(tmp_path, "s1", {**_env("muse"), "COORDINATOR_AGENT_ROLE": "worker"}) is None
    assert nag.advisory_for_assignment(None, "s1", _env("muse")) is None
    assert nag.advisory_for_assignment(tmp_path, None, _env("muse")) is None
    nag.mark_nag_emitted(tmp_path, "s1")
    assert nag.advisory_for_assignment(tmp_path, "s1", _env("muse")) is None


def test_none_repo_or_sid_no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("spawned")
    monkeypatch.setattr(subprocess, "run", boom)
    assert nag.advisory_for_dispatch(None, "sid1", _env("codex")) is None
    assert nag.advisory_for_dispatch("x", None, _env("codex")) is None


def test_mark_nag_emitted_swallows_errors():
    nag.mark_nag_emitted(None, "sid")
    nag.mark_nag_emitted("x", None)
    nag.mark_nag_emitted(object(), "sid")


def test_real_nag_text_says_at_least_only_when_truncated(tmp_path):
    cut = warp_fire.nag_text("s-cut", state_dir=tmp_path, host="codex", edit_size=(3, 16), edit_size_truncated=True)
    assert "at least 3 files / 16 lines" in cut
    exact = warp_fire.nag_text("s-exact", state_dir=tmp_path, host="codex", edit_size=(3, 16))
    assert "3 files / 16 lines" in exact and "at least" not in exact


def test_claim_loser_that_took_a_fresh_stamp_restores_it(tmp_path, monkeypatch):
    stamp = tmp_path / "stamp"
    stamp.write_text("1.0", encoding="ascii")
    verdicts = iter([False, True])
    monkeypatch.setattr(nag, "_within", lambda *_a, **_k: next(verdicts))
    assert nag._claim(stamp, 100.0, 10.0) is False
    assert stamp.exists()
    assert [p.name for p in tmp_path.iterdir()] == ["stamp"]


def test_claim_over_a_stale_stamp_wins(tmp_path):
    stamp = tmp_path / "stamp"
    stamp.write_text("1.0", encoding="ascii")
    assert nag._claim(stamp, 1000.0, 10.0) is True


def test_claim_third_caller_is_refused_after_a_loser_restored_the_stamp(tmp_path, monkeypatch):
    stamp = tmp_path / "stamp"
    stamp.write_text("95.0", encoding="ascii")
    real_within = nag._within
    calls = iter([False, True])
    monkeypatch.setattr(nag, "_within", lambda *a, **k: next(calls))
    assert nag._claim(stamp, 100.0, 10.0) is False
    monkeypatch.setattr(nag, "_within", real_within)
    assert nag._claim(stamp, 101.0, 10.0) is False
    assert [p.name for p in tmp_path.iterdir()] == ["stamp"]


@pytest.mark.parametrize("profile", ["ordinary", "issued", "worker", "issued-worker"])
def test_invoke_response_delivers_codex_advisory_once(tmp_path, monkeypatch, profile):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    monkeypatch.chdir(foreign)
    monkeypatch.setenv("COORDINATOR_AGENT_PROVIDER", "codex")
    monkeypatch.setattr(warp_fire, "_platform", "darwin")
    worker = profile.endswith("worker")
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "worker" if worker else "em")
    monkeypatch.delenv("COORDINATOR_HOST_SUBMIT_SOCKET", raising=False)
    if profile.startswith("issued"):
        monkeypatch.setenv("COORDINATOR_HOST_SUBMIT_SOCKET", str(tmp_path / "submit.sock"))
    monkeypatch.setattr(invoke, "_resolved_sid", lambda: "native-sid")
    monkeypatch.setattr(invoke, "_resolve_repo_root", lambda *args: tmp_path)
    monkeypatch.setattr(invoke, "_record_dispatch_process_time", lambda *args: None)
    monkeypatch.setattr(warp_fire, "_counter_dir", lambda: tmp_path / "counters")
    monkeypatch.setattr(nag.xs_lane_budget, "lane_path", lambda *args: tmp_path / "lane.json")
    monkeypatch.setattr(nag.xs_lane_budget, "read_lane", lambda *args: {"base_sha": "base", "paths": ["f"]})
    monkeypatch.setattr(nag.xs_lane_budget, "applied_changes", lambda *args: [("f", 500)])
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: spawns.append(args))

    async def mock_dispatch(message, **kwargs):
        return {"result": {"ok": True}}

    monkeypatch.setattr(dispatch, "dispatch_message", mock_dispatch)
    argv = ["workflow.fire_status", '{"fire_id":"test"}']
    stdout, stderr, code = invoke._dispatch_argv(argv, str(foreign), allow_warm=False)
    reply = json.loads(stdout)
    assert reply["result"] == {"ok": True}
    assert (stderr, code, spawns) == ("", 0, [])
    if worker:
        assert "advisory" not in reply
    elif profile == "ordinary":
        assert warp_fire.codex_ask_command("<verbatim PM ask>", "<CODEX_SESSION_ID>") in reply["advisory"]
        assert '"ask_source":"pm"' in reply["advisory"]
    else:
        assert "`coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json`" in reply["advisory"]
        assert '"ask_source":"pm"' not in reply["advisory"]

    stdout, stderr, code = invoke._dispatch_argv(argv, str(foreign), allow_warm=False)
    assert json.loads(stdout) == {"result": {"ok": True}}
    assert (stderr, code, spawns) == ("", 0, [])
