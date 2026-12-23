"""`hand_write_deny` reads a minted run's real liveness: a halted or landed run is not live, so its own
record edit is admitted, while a write a live run declares is advised against, naming the run (never denied:
the guard's `deny_registry` row)."""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core.bash_guards import guard_xs_lane_shell_write as shell_guard
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as hook
from coordinator_core.host_hooks import cold_chain
from coordinator_core.lifecycle import git_common_dir
from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for

SID = "sess-halted-not-live"
TODAY = "2026-12-08"
OWN = f"state/sizings/2026-12/{TODAY}-own-aaaaaa.yaml"
RUN = "ask-20261208T000000-abcdef"
RECORD = f"state/warp/{RUN}/own-edits.jsonl"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    monkeypatch.setattr(hook, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    monkeypatch.setattr(_em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: False)
    (repo / OWN).parent.mkdir(parents=True)
    (repo / OWN).write_text("route: s\n")
    y, m, d = (int(p) for p in TODAY.split("-"))
    stamp = dt.datetime(y, m, d, 12, tzinfo=dt.timezone.utc).timestamp()
    sink = session_dir_for(git_common_dir(repo), SID) / touch_record.RECORD_FILENAME
    touch_record.append_event(
        sink, session_id=SID, agent_id=None, verb=touch_record.VERB_TOUCH, path=OWN, timestamp=stamp, name=None
    )
    run = repo / "state" / "warp" / RUN
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"sizing_rel": OWN}))
    return repo


def _halt(root: Path, status: str = "halted") -> None:
    (root / "state" / "warp" / RUN / HALTED_FILE).write_text(json.dumps({"status": status, "sizing_rel": OWN}))


def _deny(root: Path, rel: str):
    return hook.hand_write_deny({"session_id": SID, "cwd": str(root)}, SID, str(root / rel))


def test_a_halted_run_record_edit_is_not_denied(root: Path) -> None:
    _halt(root)
    assert _deny(root, RECORD) is None


def test_a_halted_run_product_write_is_advised_never_denied_and_not_called_live(root: Path) -> None:
    _halt(root)
    envelope = _deny(root, "src/mod.py")
    inner = envelope["hookSpecificOutput"]
    assert set(inner) == {"hookEventName", "additionalContext"}
    assert inner["hookEventName"] == "PreToolUse"
    text = inner["additionalContext"]
    assert "halted" in text and "engine run is live" not in text
    assert "workflow.revise" in text


@pytest.mark.parametrize("agent_id", [None, "agent-1"], ids=["em", "agent"])
def test_the_shell_guard_forwards_the_halted_run_advisory(root: Path, agent_id: str | None) -> None:
    _halt(root)
    cmd = "printf x > src/mod.py"
    payload = {
        "session_id": SID,
        "cwd": str(root),
        "agent_id": agent_id,
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
    }
    expected = _deny(root, "src/mod.py") if agent_id is None else None
    assert cold_chain.shell_write_advisory(payload) == expected
    assert shell_guard.check(cmd, SID, str(root), payload) is None


@pytest.mark.parametrize("sep", ["/", "\\"])
@pytest.mark.parametrize("rel", ["$run/probe.py", "${run}/probe.py", "state/warp/some-run/logs/probe.py"])
def test_an_unexpanded_var_or_run_logs_target_is_scratch_and_never_judged(root: Path, rel: str, sep: str) -> None:
    _halt(root)
    assert _deny(root, rel.replace("/", sep)) is None
    assert hook.is_coordination_artifact(str(root / rel.replace("/", sep)))


@pytest.mark.parametrize("rel", ["pkg/logs/mod.py", "pkg/warp/example/logs/mod.py", "pkg/$-helper.py"])
def test_a_product_path_with_similar_components_is_still_judged(root: Path, rel: str) -> None:
    _halt(root)
    assert not hook.is_coordination_artifact(str(root / rel))
    assert "Judged write:" in _deny(root, rel)["hookSpecificOutput"]["additionalContext"]


def _declare(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    monkeypatch.setattr(warp_live, "live_run_for_sizing", lambda repo, rel, **kw: RUN if rel == OWN else None)
    run = root / "scratch" / "warp" / RUN
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text(json.dumps({"rows": [{"writes": [RECORD, "src/mod.py"]}]}))


def test_a_run_with_no_halt_marker_is_named_live_and_the_write_is_never_denied(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare(root, monkeypatch)
    for path in (RECORD, "src/mod.py"):
        inner = _deny(root, path)["hookSpecificOutput"]
        assert inner.get("permissionDecision") != "deny"
        assert "Its engine run is live" in inner["additionalContext"]


def test_a_resumed_run_is_live_again(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _declare(root, monkeypatch)
    _halt(root, "resumed")
    assert "Its engine run is live" in str(_deny(root, RECORD))


def _stage(root: Path) -> None:
    (root / "state" / "warp" / RUN / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "last_activity_at": "2026-12-08T00:00:00Z", "session_id": "gone"})
    )


def test_a_resumed_run_whose_workflow_stopped_executing_is_not_live(root: Path) -> None:
    _halt(root, "resumed")
    _stage(root)
    assert _deny(root, RECORD) is None
    assert "engine run is live" not in str(_deny(root, "src/mod.py"))


def _predecessor(root: Path, status: str) -> None:
    pred = root / "state" / "warp" / "ask-20261208T000000-000001"
    pred.mkdir(parents=True)
    (pred / "run.json").write_text(json.dumps({"sizing_rel": OWN}))
    (pred / HALTED_FILE).write_text(json.dumps({"status": status, "sizing_rel": OWN}))


def test_a_superseded_predecessor_and_a_stopped_resumed_run_are_all_terminal(root: Path) -> None:
    _predecessor(root, "superseded")
    _halt(root, "resumed")
    _stage(root)
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is True


def test_a_closed_run_is_terminal(root: Path) -> None:
    _halt(root, "closed")
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is True


def test_a_superseded_predecessor_does_not_free_a_live_resumed_run(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import live_runs

    _predecessor(root, "superseded")
    _halt(root, "resumed")
    _stage(root)
    monkeypatch.setattr(live_runs, "run_is_live", lambda repo_root, run_id, **kw: True)
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is False


def test_a_run_with_no_marker_is_not_terminal(root: Path) -> None:
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is False


def test_a_resumed_run_still_executing_is_live(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import live_runs

    _declare(root, monkeypatch)
    _halt(root, "resumed")
    _stage(root)
    monkeypatch.setattr(live_runs, "run_is_live", lambda repo_root, run_id, **kw: True)
    assert "Its engine run is live" in str(_deny(root, RECORD))


RESEARCH = "pipeline-research-20261208T001000-e70330"


def _research(root: Path, *, home: str = "scratch/warp", age: float = 60, halted: bool = False) -> None:
    run = root / home / RESEARCH
    run.mkdir(parents=True)
    (run / "submission.json").write_text(json.dumps({"run_id": RESEARCH, "sizing_rel": OWN}))
    if halted:
        record = root / "state" / "warp" / RESEARCH
        record.mkdir(parents=True, exist_ok=True)
        (record / HALTED_FILE).write_text(json.dumps({"status": "halted", "sizing_rel": OWN}))
    when = dt.datetime.now().timestamp() - age
    for entry in (run / "submission.json", run):
        os.utime(entry, (when, when))


@pytest.mark.parametrize("home", ["scratch/warp", "state/warp"])
def test_an_ask_halted_for_its_live_research_run_is_not_called_halted(root: Path, home: str) -> None:
    _halt(root)
    _research(root, home=home)
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is False
    text = _deny(root, "src/mod.py")["hookSpecificOutput"]["additionalContext"]
    assert RESEARCH in text and "refire it" not in text and "the hand write is allowed" in text


@pytest.mark.parametrize("ended", ["halted", "silent", "finished"])
def test_an_ended_research_run_leaves_the_ask_halted(root: Path, monkeypatch: pytest.MonkeyPatch, ended: str) -> None:
    from coordinator_core.ops.dispatch_emit import pipeline_run

    _halt(root)
    _research(root, halted=ended == "halted", age=7200 if ended == "silent" else 60)
    if ended == "finished":
        monkeypatch.setattr(pipeline_run, "research_finished", lambda root, run_id: run_id == RESEARCH)
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is True
    assert "halted; refire it" in _deny(root, "src/mod.py")["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("broken", ["submission", "halt marker"])
def test_a_research_record_that_does_not_read_counts_as_live_while_its_trace_is_fresh(root: Path, broken: str) -> None:
    _halt(root)
    _research(root, home="state/warp")
    run = root / "state" / "warp" / RESEARCH
    (run / ("submission.json" if broken == "submission" else HALTED_FILE)).write_text("{")
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is False
    assert "refire it" not in _deny(root, "src/mod.py")["hookSpecificOutput"]["additionalContext"]
    old = dt.datetime.now().timestamp() - 7200
    for entry in (*run.iterdir(), run):
        os.utime(entry, (old, old))
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is True


def test_a_record_root_that_cannot_be_listed_counts_as_live(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(root)
    real = os.listdir

    def listdir(path="."):
        if str(path) == str(root / "scratch" / "warp"):
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is False


def test_one_hand_write_lists_the_research_roots_once(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(root)
    _research(root)
    seen = []
    real = os.listdir
    monkeypatch.setattr(os, "listdir", lambda path=".": seen.append(str(path)) or real(path))
    _deny(root, "src/mod.py")
    assert seen.count(str(root / "scratch" / "warp")) == 1
