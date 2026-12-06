"""`dispatch.live_measure`: non-blocking slot verbs, the stage's own wait, the restart-and-measure leg and its ask_compose stage."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, live_measure_stage as lms
from coordinator_core.ops.dispatch_emit.live_leg import LiveLeg

THRESHOLD = 2048


def _leg(peak=None) -> LiveLeg:
    return LiveLeg("C10", "serve restart", "probe --live", "acc", peak)


class _Restart:
    def __init__(self, outcome="restarted"):
        self.outcome = outcome

    def ok(self):
        return self.outcome in ("restarted", "no-engine-running")


def _never_sleep(_s):
    raise AssertionError("an op verb must not sleep")


def test_slot_post_skips_without_a_live_g_em() -> None:
    reply = lms.slot_post(_leg(), "sess-1", "run-1", box_holder=lambda: None, post=lambda *a, **k: pytest.fail("posted"))
    assert reply["admitted"] is True and reply["skipped"] is True and reply["posted"] is False
    assert reply["reason"] == "no_g_em"


def test_slot_post_declares_threshold_plus_one_when_the_row_declares_no_peak() -> None:
    seen = {}

    def post(phase, sid, **kw):
        seen.update(phase=phase, sid=sid, **kw)
        return {"posted": True}

    reply = lms.slot_post(_leg(), "sess-1", "run-1", box_holder=lambda: {"live": True}, post=post)
    assert reply["admitted"] is False and reply["posted"] is True
    assert seen["phase"] == "REQUEST" and seen["declared_peak_mb"] == THRESHOLD + 1 == reply["peak_mb"]


def test_slot_post_passes_the_rows_declared_peak() -> None:
    seen = {}
    lms.slot_post(
        _leg(8192), "sess-1", "run-1", box_holder=lambda: {"live": True},
        post=lambda phase, sid, **kw: seen.update(kw) or {"posted": True},
    )
    assert seen["declared_peak_mb"] == 8192


def test_slot_post_under_threshold_needs_no_request() -> None:
    reply = lms.slot_post(_leg(512), "sess-1", "run-1", box_holder=lambda: {"live": True}, post=lambda *a, **k: pytest.fail("posted"))
    assert reply == {"admitted": True, "posted": False, "reason": "under_threshold", "peak_mb": 512}


def test_slot_post_refused_post_is_not_admitted() -> None:
    reply = lms.slot_post(
        _leg(), "sess-1", "run-1", box_holder=lambda: {"live": True}, post=lambda *a, **k: {"posted": False, "reason": "bad_phase"}
    )
    assert reply["admitted"] is False and reply["reason"] == "post_failed:bad_phase"


def test_slot_post_rejects_an_unsafe_session_label() -> None:
    reply = lms.slot_post(_leg(), "../x", "run-1", box_holder=lambda: {"live": True}, post=lambda *a, **k: pytest.fail("posted"))
    assert reply["admitted"] is False and reply["reason"] == "bad_run"


def test_slot_poll_reads_the_grant_once() -> None:
    calls = []

    def check(sid, run, directory, peak_mb=None):
        calls.append((sid, run, peak_mb))
        return True, {}

    assert lms.slot_poll("s", "r", 2049.0, check=check) == {"granted": True, "peak_mb": 2049.0}
    assert calls == [("s", "r", 2049.0)]
    assert lms.slot_poll("s", "r", 2049.0, check=lambda *a, **k: (False, None))["granted"] is False


def _clock():
    now = [0.0]
    return now, (lambda: now[0]), (lambda s: now.__setitem__(0, now[0] + s))


def test_wait_for_slot_returns_none_once_granted() -> None:
    now, clock, sleep = _clock()
    polls = iter([False, False, True])
    out = lms.wait_for_slot(
        _leg(), "s", "r", timeout_s=60, poll_s=5, sleep=sleep, clock=clock,
        post=lambda *a: {"admitted": False, "posted": True, "peak_mb": 2049},
        poll=lambda *a: {"granted": next(polls)},
    )
    assert out is None and now[0] == 10.0


def test_wait_for_slot_admitted_without_a_grant_never_polls() -> None:
    out = lms.wait_for_slot(
        _leg(), "s", "r", sleep=_never_sleep, post=lambda *a: {"admitted": True}, poll=lambda *a: pytest.fail("polled")
    )
    assert out is None


def test_wait_for_slot_timeout_is_the_mechanical_halt_after_bounded_attempts() -> None:
    now, clock, sleep = _clock()
    posts = []
    halt = lms.wait_for_slot(
        _leg(), "s", "r", timeout_s=10, poll_s=5, sleep=sleep, clock=clock,
        post=lambda *a: posts.append(1) or {"admitted": False, "posted": True, "peak_mb": 2049},
        poll=lambda *a: {"granted": False},
    )
    assert halt["halted"] == lms.HALT_LIVE_LEG_SLOT_WAIT == ask_compose.HALT_LIVE_LEG_SLOT_WAIT
    assert halt["status"] == "slot_wait" and halt["next_action"] == "refire-after-slot-grant"
    assert len(posts) == 2 and halt["detail"].count("attempt") == 2


def test_wait_for_slot_refused_post_halts_not_decides() -> None:
    from coordinator_core.ops.dispatch_emit import halt_remedy_class as h

    assert h.is_mechanical(lms.HALT_LIVE_LEG_SLOT_WAIT)
    halt = lms.wait_for_slot(
        _leg(), "s", "r", sleep=_never_sleep, post=lambda *a: {"admitted": False, "posted": False, "reason": "post_failed:x"}
    )
    assert halt["halted"] == lms.HALT_LIVE_LEG_SLOT_WAIT and "post_failed:x" in halt["detail"]


def _tree(tmp_path: Path, agent_klabauter: bool) -> Path:
    if agent_klabauter:
        marker = tmp_path / "coordinator_core" / "warm" / "pair_stop.py"
        marker.parent.mkdir(parents=True)
        marker.write_text("", encoding="utf-8")
    return tmp_path


def _python(code: str) -> str:
    return f"{Path(sys.executable).as_posix()} -c \"{code}\""


def test_run_leg_non_agent_klabauter_root_runs_argv_in_the_run_tree(tmp_path: Path) -> None:
    tree = _tree(tmp_path, agent_klabauter=False)
    recorded = []
    leg = LiveLeg("C10", _python("open('restarted','w').write('x')"), _python("import os;print(os.path.exists('restarted'))"), "a", None)
    out = lms.run_leg(leg, "plan.md", "run-1", tree, record=lambda *a: recorded.append(a) or None, scratch_dir=tree / "s")
    assert out["status"] == "met" and (tree / "restarted").is_file()
    assert recorded[0][1] == "C10" and recorded[0][2].startswith("live-measure: met ")


def test_run_leg_non_zero_measure_records_not_met(tmp_path: Path) -> None:
    tree = _tree(tmp_path, agent_klabauter=False)
    recorded = []
    leg = LiveLeg("C10", _python("pass"), _python("import sys;print('slow');sys.exit(3)"), "a", None)
    out = lms.run_leg(leg, "plan.md", "run-1", tree, record=lambda *a: recorded.append(a) or None, scratch_dir=tree / "s")
    assert out["status"] == "not_met" and "exit 3" in out["detail"] and "slow" in out["detail"]
    assert recorded[0][2].startswith("live-measure: not_met exit 3")


def test_run_leg_failed_restart_never_measures(tmp_path: Path) -> None:
    tree = _tree(tmp_path, agent_klabauter=False)
    leg = LiveLeg("C10", "no-such-binary-xyz --go", _python("open('measured','w')"), "a", None)
    out = lms.run_leg(leg, "plan.md", "run-1", tree, record=lambda *a: None, scratch_dir=tree / "s")
    assert out["status"] == "not_met" and "restart exit 127" in out["detail"]
    assert not (tree / "measured").exists()


def test_run_leg_prose_only_restart_is_never_executed(tmp_path: Path) -> None:
    tree = _tree(tmp_path, agent_klabauter=False)
    leg = LiveLeg("C10", "", _python("open('measured','w')"), "a", None)
    out = lms.run_leg(leg, "plan.md", "run-1", tree, record=lambda *a: None, scratch_dir=tree / "s")
    assert out["status"] == "not_met" and "prose only" in out["detail"] and "exit 127" not in out["detail"]
    assert not (tree / "measured").exists()


def test_run_leg_agent_klabauter_root_restarts_through_the_warm_pair(tmp_path: Path) -> None:
    tree = _tree(tmp_path, agent_klabauter=True)
    restarted = []
    leg = LiveLeg("C10", "never run: serve restart", _python("pass"), "a", None)
    out = lms.run_leg(leg, "plan.md", "run-1", tree, restart_pair=lambda root: restarted.append(root) or _Restart(), record=lambda *a: None, scratch_dir=tree / "s")
    assert out["status"] == "met" and restarted == [tree]


def test_run_leg_agent_klabauter_root_refused_restart_is_not_met(tmp_path: Path) -> None:
    tree = _tree(tmp_path, agent_klabauter=True)
    leg = LiveLeg("C10", "serve restart", _python("pass"), "a", None)
    out = lms.run_leg(leg, "plan.md", "run-1", tree, restart_pair=lambda root: _Restart("successor-not-answering"), record=lambda *a: None, scratch_dir=tree / "s")
    assert out["status"] == "not_met" and "successor-not-answering" in out["detail"]


def test_run_leg_unrecorded_evidence_is_an_error(tmp_path: Path) -> None:
    leg = LiveLeg("C10", _python("pass"), _python("pass"), "a", None)
    out = lms.run_leg(leg, "plan.md", "run-1", _tree(tmp_path, False), record=lambda *a: "plan not found", scratch_dir=tmp_path / "s")
    assert out["status"] == "error" and "plan not found" in out["detail"]


_PLAN = """# plan

## Tasks

```yaml plan-tasks
- id: C5
  title: live
  em_run: true
  needs_slot: true
  body: |
    Restart the serve with `serve --restart`. Then measure the latency with `probe --live`.
- id: C6
  title: plain
  body: edit a file
```
"""


def test_load_leg_classifies_only_a_live_row(tmp_path: Path) -> None:
    (tmp_path / "p.md").write_text(_PLAN, encoding="utf-8")
    leg = lms.load_leg("p.md", "C5", tmp_path)
    assert leg is not None and leg.measure_command == "probe --live"
    assert lms.load_leg("p.md", "C6", tmp_path) is None
    assert lms.load_leg("p.md", "C9", tmp_path) is None
    assert lms.load_leg("missing.md", "C5", tmp_path) is None


def test_run_stage_slot_halt_runs_nothing(tmp_path: Path) -> None:
    (tmp_path / "p.md").write_text(_PLAN, encoding="utf-8")
    halt = {"status": "slot_wait", "halted": lms.HALT_LIVE_LEG_SLOT_WAIT, "detail": "d"}
    out = lms.run_stage("p.md", "C5", "run-1", "s", tmp_path, wait=lambda *a, **k: halt, run=lambda *a, **k: pytest.fail("ran"))
    assert out["status"] == "slot_wait" and out["row"] == "C5"


def test_run_stage_non_live_row_is_an_error_not_a_halt(tmp_path: Path) -> None:
    (tmp_path / "p.md").write_text(_PLAN, encoding="utf-8")
    out = lms.run_stage("p.md", "C6", "run-1", "s", tmp_path, wait=lambda *a, **k: pytest.fail("waited"))
    assert out["status"] == "error"


def test_handler_verbs(tmp_path: Path) -> None:
    (tmp_path / "p.md").write_text(_PLAN, encoding="utf-8")
    assert "unknown verb" in lms._handler({"verb": "wait"})["error"]
    assert lms._handler({"verb": "slot-poll", "session_id": "s", "run_id": "r"})["exit_code"] == 1
    assert lms._handler({"verb": "slot-post", "plan_path": "p.md", "row_id": "C6"}, tmp_path)["exit_code"] == 1


def test_compose_stage_runs_each_live_owed_row_before_the_closeable_read() -> None:
    lines: list = []
    ask_compose._append_live_measure_stage(lines, head="h", anchor="a", repo_root="/r", run_id="run-1")
    js = "\n".join(lines)
    assert "o.reason === 'live-measure'" in js
    assert "coordinator_core.ops.dispatch_emit.live_measure_stage" in js
    assert "label: 'live-measure'" in js
    assert "'live-leg-slot-wait'" in js.replace('"', "'") and "_incompleteChunks.push(_lm.id)" in js
    assert "python -m" not in js and "live_measure_stage" in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_compose_stage_is_valid_javascript(tmp_path: Path) -> None:
    lines: list = []
    ask_compose._append_live_measure_stage(lines, head="h", anchor="a", repo_root="/r", run_id="run-1")
    script = tmp_path / "stage.js"
    script.write_text("async function f() {\n" + "\n".join(lines) + "\n}\n", encoding="utf-8")
    done = subprocess.run(["node", "--check", str(script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr



def test_worst_case_leg_is_the_sum_of_its_bounded_steps() -> None:
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import MAX_IN_RUN_REMEDY_ATTEMPTS

    assert lms.worst_case_leg_s() == MAX_IN_RUN_REMEDY_ATTEMPTS * lms.SLOT_WAIT_TIMEOUT_S + 2 * lms.STEP_TIMEOUT_S
    assert lms.worst_case_leg_s() <= 2 * 60 * 60


def test_run_leg_agent_klabauter_root_detail_names_the_warm_pair_restart(tmp_path: Path) -> None:
    tree = _tree(tmp_path, agent_klabauter=True)
    leg = LiveLeg("C10", "other restart step", _python("print('ok')"), "a", None)
    out = lms.run_leg(leg, "plan.md", "run-1", tree, restart_pair=lambda root: _Restart(), record=lambda *a: None, scratch_dir=tree / "s")
    assert out["status"] == "met" and "restarted via warm pair" in out["detail"]


def test_compose_stage_refuses_a_row_id_outside_the_allowlist_instead_of_rewriting_it() -> None:
    src = ask_compose._live_measure_call(head="h", anchor="a", repo_root="/r", run_id="run-1")
    assert ".replace(/[^A-Za-z0-9_.-]/g" not in src
    b: list[str] = []
    ask_compose._append_live_measure_stage(b, head="h", anchor="a", repo_root="/r", run_id="run-1")
    assert "live-measure refused" in "".join(b)
