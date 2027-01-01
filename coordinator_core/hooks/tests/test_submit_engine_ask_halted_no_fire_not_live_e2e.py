"""A halted run with a minted token, a `minted_without_dispatch` marker and no fire is not live: the submit hook
resumes or recomposes it, a deny leaves its marker `halted`, revise reads it not live and `paused_runs` lists only
runs `resume_gate_refusal` accepts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.testing import git_setup
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run, run_token
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_plan_phase
from coordinator_core.win_portability import no_console_creationflags

TAG = "nofire"
SIZING = f"state/sizings/2026-12-15-{TAG}.yaml"
PLAN = f"docs/plans/2026-12-15-{TAG}.md"
HALTED = f"warp-2026-12-15-{TAG}-20261215T010101-aaaaaa"
OTHER = f"warp-2026-12-15-{TAG}-20261215T020202-bbbbbb"
ASK_RUN = "ask-20261215T030303-cccccc"
SESSION = "11111111-2222-3333-4444-555555555555"
NOW = 1_800_000_000.0


def _git(repo: Path, *argv: str) -> None:
    git_setup.run(["git", *argv], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags())


def _stage(repo: Path, run_id: str, stage: str = "minted") -> None:
    rd = record_dir(repo, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": stage, "session_id": SESSION}), encoding="utf-8")


def _marker(repo: Path, run_id: str = HALTED) -> dict:
    return json.loads((record_dir(repo, run_id) / "halted.json").read_text(encoding="utf-8"))


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    """The 1102d5 shape: a minted token for the sizing, a `minted_without_dispatch` halt, stage minted, no fire."""
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: False)
    monkeypatch.setattr(warp_live, "MINTED_RUNNER_GRACE_SECONDS", -1)
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda root, run_id: False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    (repo / PLAN).parent.mkdir(parents=True)
    body = "- id: C1\n  title: TC1\n  disposition: open\n  writes:\n    - some/C1.py\n"
    (repo / PLAN).write_text(f"---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n", encoding="utf-8", newline="\n")
    (repo / "some").mkdir()
    (repo / "some" / "C1.py").write_text("x = 1\n", encoding="utf-8")
    doc = {
        "schema": "sizing-object", "name": TAG, "intent": "exercise a halted no-fire run",
        "estimate": {"tshirt": "S", "provisional": True}, "route": "spec-dispatch", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized", "plan": PLAN,
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": f"dlv-{TAG}-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-15", "mode": "pm"}},
    }
    (repo / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (repo / SIZING).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    run_token.mint(repo, HALTED, f"scratch/warp/{HALTED}.workflow.mjs", session_id=SESSION, sizing_rel=SIZING)
    halted_run.write_halt_marker(record_dir(repo, HALTED), halted="minted_without_dispatch", sizing_rel=SIZING, plan_rel=PLAN)
    _stage(repo, HALTED)
    return repo


def _payload(repo: Path) -> dict:
    return {
        "hook_event_name": "PreToolUse", "tool_name": "Workflow", "cwd": str(repo), "session_id": SESSION,
        "transcript_path": str(repo / "t.jsonl"), "tool_use_id": "toolu_submit",
        "tool_input": {"name": hook.SUBMIT_WORKFLOW_NAME, "args": {"sizing": SIZING}},
    }


def _evaluate(repo: Path) -> dict:
    def emit(params, root):
        return {"path": str(Path(root) / "run.js"), "run_id": "r-new", "fire_args": {}}

    return hook.evaluate(_payload(repo), emit=emit, launch=lambda *a, **k: repo / "scratch" / "launcher.mjs")


def _says_already_working(env: dict) -> bool:
    return "already working" in json.dumps(env)


def test_a_halted_no_fire_run_is_not_live_to_the_sizing(repo) -> None:
    assert warp_live.run_has_no_runner(repo, HALTED) is True
    assert warp_live.live_run_for_sizing(repo, SIZING, session_id=SESSION) is None


def test_default_submit_of_the_halted_no_fire_run_is_not_answered_already_working(repo) -> None:
    env = _evaluate(repo)
    assert not _says_already_working(env), env
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env


def test_a_phantom_resumed_marker_with_no_fire_is_not_answered_already_working(repo) -> None:
    assert halted_run.mark_resumed(record_dir(repo, HALTED))
    assert _marker(repo)["status"] == "resumed"
    assert warp_live.live_run_for_sizing(repo, SIZING, session_id=SESSION) is None
    env = _evaluate(repo)
    assert not _says_already_working(env), env
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env


def test_a_second_live_run_of_the_sizing_denies_and_the_halted_marker_still_reads_halted(repo, monkeypatch) -> None:
    run_token.mint(repo, OTHER, f"scratch/warp/{OTHER}.workflow.mjs", session_id=SESSION, sizing_rel=SIZING)
    _stage(repo, OTHER, "staged")
    warp_live.record_submission(
        repo, OTHER, session_id=SESSION, transcript_path=None,
        script_path=f"scratch/warp/{OTHER}.workflow.mjs", sizing_rel=SIZING, tool_use_id="toolu_other",
    )
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda root, run_id: run_id == OTHER)
    env = _evaluate(repo)
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny", env
    assert _says_already_working(env), env
    assert _marker(repo)["status"] == "halted"


def test_a_denied_submit_rolls_back_the_resumed_flip_of_the_halted_run(repo, monkeypatch) -> None:
    """The deny follows a flip this call made: the marker is `halted` again after the deny."""
    def flip_then_deny(root, sizing_rel, payload, params, session_id, launch, **kw):
        assert halted_run.mark_resumed(record_dir(root, HALTED))
        hook._note_flip(root, HALTED)
        return hook.deny("PreToolUse", f"Run {OTHER} is already working {sizing_rel}; its completion is your one wake."), None

    monkeypatch.setattr(hook, "_resume_route", flip_then_deny)
    env = _evaluate(repo)
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny", env
    assert _marker(repo)["status"] == "halted"


def _revise_repo(repo: Path) -> Path:
    rl.start(repo, ASK_RUN)
    rl.bind(repo, ASK_RUN, SIZING, ask_text="a raw ask")
    stamp_plan_phase(repo, ASK_RUN)
    return repo


def test_revise_reads_the_halted_no_fire_run_not_live_and_a_fire_keeps_it_live(repo, monkeypatch) -> None:
    root = _revise_repo(repo)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda _r, _id: True)
    reply = rl._handler({"run_id": ASK_RUN, "verbatim": "also cover Windows"}, repo_root=root)
    assert reply["run_live"] is False, reply
    run_token.mint(root, OTHER, f"scratch/warp/{OTHER}.workflow.mjs", session_id=SESSION, sizing_rel=SIZING)
    _stage(root, OTHER, "staged")
    warp_live.record_submission(
        root, OTHER, session_id=SESSION, transcript_path=None,
        script_path=f"scratch/warp/{OTHER}.workflow.mjs", sizing_rel=SIZING, tool_use_id="toolu_other",
    )
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda _r, run_id: run_id == OTHER)  # a fire hosts a second run
    reply = rl._handler({"run_id": ASK_RUN, "verbatim": "and macOS"}, repo_root=root)
    assert reply["run_live"] is True, reply


def test_paused_runs_lists_exactly_the_runs_the_resume_gate_accepts(repo) -> None:
    no_sizing = f"warp-2026-12-15-{TAG}-20261215T040404-dddddd"
    halted_run.write_halt_marker(record_dir(repo, no_sizing), halted="ledger-check", sizing_rel=None, plan_rel=PLAN)
    listed = {row["run_id"] for row in halt_pauses.paused_runs(repo)["pauses"]}
    accepted = {
        run_id for run_id in (HALTED, no_sizing)
        if halt_pauses.resume_gate_refusal(repo, run_id) is None
    }
    assert HALTED in accepted
    assert no_sizing not in accepted
    assert listed == accepted
    refusal = halt_pauses.resume_paused({"run_id": no_sizing}, repo)
    assert refusal.get("error") == halt_pauses.resume_gate_refusal(repo, no_sizing)


def test_the_launcher_admits_only_scratch_warp_or_the_runs_own_resume_script() -> None:
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit.halt_resume_build import COMPOSED_SCRIPT_FILE

    child = SimpleNamespace(run_id=HALTED)
    reply = {"run_id": "r-new"}
    assert hook._launcher_admits_reply_path(child, reply, "scratch/warp/x/run.js")
    assert hook._launcher_admits_reply_path(child, reply, f"state/warp/{HALTED}/{COMPOSED_SCRIPT_FILE}")
    assert not hook._launcher_admits_reply_path(child, reply, f"state/warp/{OTHER}/{COMPOSED_SCRIPT_FILE}")
    assert not hook._launcher_admits_reply_path(child, reply, "scratch/warp/../../etc/run.js")
    assert not hook._launcher_admits_reply_path(child, reply, "elsewhere/run.js")
