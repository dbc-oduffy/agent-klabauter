"""engine_ask.submit from a headless codex caller refires a sizing whose warp run halted and was revised, while
the sizing's original ask root (headless-fired, no harness launch record) still holds a live minted token."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.testing import git_setup
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, halted_record_message
from coordinator_core.ops.dispatch_emit.halted_run import SUPERSEDED_BY_REFIRE, SUPERSEDED_EVIDENCE_FIELD, write_halt_marker
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.win_portability import no_console_creationflags

SESSION = "11111111-2222-3333-4444-555555555555"
TAG = "alpha"
SIZING_REL = f"state/sizings/2026-10-28-{TAG}.yaml"
PLAN_REL = f"docs/plans/2026-10-28-{TAG}.md"
HALTED_RUN = f"warp-2026-10-28-{TAG}-20261028T003011-aaaaaa"
ASK_ROOT = "ask-20261028T000100-bbbbbb"
REVISE_NOTE = "also cover the revise note"
_REGISTER = {
    "sources": [{"doc": "ask", "ref": "ask"}],
    "rows": [{"id": "R1", "source_text": "refuse met on an unchanged diff", "surface": "internal", "status": "open"}],
}


def _git(repo: Path, *argv: str) -> None:
    git_setup.run(["git", *argv], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags())


def _halted_repo(root: Path) -> Path:
    repo = root / "foreign"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    (repo / PLAN_REL).parent.mkdir(parents=True)
    body = "- id: C1\n  title: TC1\n  disposition: open\n  writes:\n    - some/C1.py\n"
    (repo / PLAN_REL).write_text(
        f"---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n", encoding="utf-8", newline="\n"
    )
    (repo / "some").mkdir()
    (repo / "some" / "C1.py").write_text("x = 1\n", encoding="utf-8")
    doc = {
        "schema": "sizing-object", "name": "refire", "intent": "exercise the halted refire",
        "estimate": {"tshirt": "S", "provisional": True}, "route": "spec-dispatch", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized", "plan": PLAN_REL,
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": f"dlv-{TAG}-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-28", "mode": "pm"}},
        "requirement_register": _REGISTER,
    }
    (repo / SIZING_REL).parent.mkdir(parents=True, exist_ok=True)
    (repo / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    rl.start(repo, HALTED_RUN)
    record = repo / RECORD_DIR_ROOT / HALTED_RUN
    write_halt_marker(
        record, halted="ledger-check", sizing_rel=SIZING_REL, plan_rel=PLAN_REL, blocking=("R1",),
        blocking_items=[{"id": "R1", "remaining": [], "evidence": "e"}],
    )
    (record / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": ["some/C1.py"]}]}), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", halted_record_message(HALTED_RUN, {"halted": "ledger-check", "plan": PLAN_REL}) + "\nLands-Chunks: C1\n")
    rl.bind(repo, HALTED_RUN, SIZING_REL)
    # An absent run script makes each staged-twin write recompose it (a nested compose per level, minutes in all);
    # a stand-in with the inline slot keeps the revise re-emit to one compose.
    script = repo / "scratch" / "warp" / f"{HALTED_RUN}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// run script stand-in\nconst _STAGED_INLINE = null;\n", encoding="utf-8", newline="\n")
    reply = rl._handler({"run_id": HALTED_RUN, "verbatim": REVISE_NOTE}, repo_root=repo)
    assert reply.get("ok") is True, reply
    return repo


def _started_ask_root(repo: Path, continued: bool = True) -> None:
    run_token.mint(repo, ASK_ROOT, f"scratch/warp/{ASK_ROOT}.workflow.mjs", session_id=SESSION, sizing_rel=SIZING_REL)
    record = repo / RECORD_DIR_ROOT / ASK_ROOT
    record.mkdir(parents=True)
    (record / "run-stage.json").write_text(json.dumps({"stage": "minted", "session_id": SESSION}), encoding="utf-8")
    named = {"sizing_rel": SIZING_REL, **({"continued_by": HALTED_RUN} if continued else {})}
    (record / "run.json").write_text(json.dumps(named), encoding="utf-8")


_EM = {"family": "codex"}  # the authenticated EM's provider


@pytest.fixture
def _caller(monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {}))
    monkeypatch.setattr(op, "_with_bound_identity", lambda params, root: {
        **params, "session_id": SESSION, "caller": f"{_EM['family']}-em", "cwd": str(root)})
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: False)
    monkeypatch.setattr(warp_live, "MINTED_RUNNER_GRACE_SECONDS", -1)


@pytest.fixture
def repo(tmp_path, _caller) -> Path:
    built = _halted_repo(tmp_path)
    _started_ask_root(built)
    return built


def _submit(repo: Path, caller: str = "codex-em") -> dict:
    _EM["family"] = caller.removesuffix("-em")
    return op._engine_ask_submit(
        {"sizing": SIZING_REL, "session_id": SESSION, "caller": caller, "cwd": str(repo), "fire": False}, repo
    )


def test_codex_sizing_refire_resumes_the_halted_run_not_the_started_ask_root(repo) -> None:
    reply = _submit(repo)
    assert "refused" not in reply, reply
    assert reply["run_id"] == HALTED_RUN
    assert Path(reply["script_path"]).name.startswith(f"resume-{HALTED_RUN}"), reply["script_path"]
    assert reply["fire_params"]["run_id"] == HALTED_RUN
    assert ASK_ROOT not in json.dumps(reply)


def test_only_the_codex_caller_takes_the_registered_launch_branch_and_both_resume_the_halted_run(repo, tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import headless_em_grant

    marker = {"registered": "launch-record"}
    monkeypatch.setattr(headless_em_grant, "registered_launch_observation", lambda *a, **k: marker)
    codex = _submit(repo, "codex-em")
    (tmp_path / "claude").mkdir()
    claude_repo = _halted_repo(tmp_path / "claude")  # a resumed run is live to a second submit, so each caller gets its own halted run
    _started_ask_root(claude_repo)
    claude = _submit(claude_repo, "claude-em")
    assert codex["fire_params"]["backend"] == "codex"
    assert claude["fire_params"]["backend"] == "claude"
    assert codex["launch_observation"] == marker
    assert "launch_observation" not in claude
    assert codex["run_id"] == claude["run_id"] == HALTED_RUN
    assert Path(codex["script_path"]).name.startswith(f"resume-{HALTED_RUN}")
    assert Path(claude["script_path"]).name.startswith(f"resume-{HALTED_RUN}")


def test_a_codex_root_with_no_launch_record_still_resumes_the_halted_run(repo, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import headless_em_grant

    monkeypatch.setattr(headless_em_grant, "registered_launch_observation", lambda *a, **k: None)
    reply = _submit(repo, "codex-em")
    assert "launch_observation" not in reply
    assert reply["run_id"] == HALTED_RUN


def test_continued_roots_skips_another_sessions_token_and_keeps_the_callers(repo) -> None:
    assert hook._continued_roots(repo, SIZING_REL, SESSION) == [ASK_ROOT]
    assert hook._continued_roots(repo, SIZING_REL, "some-other-session") == []


def test_an_uncontinued_runner_less_root_is_still_started_not_skipped(tmp_path, _caller) -> None:
    built = _halted_repo(tmp_path)
    _started_ask_root(built, continued=False)
    reply = _submit(built)
    assert reply.get("run_id") == ASK_ROOT, reply


def test_a_sessionless_continued_token_is_consumed_for_any_session(tmp_path, _caller) -> None:
    built = _halted_repo(tmp_path)
    run_token.mint(built, ASK_ROOT, f"scratch/warp/{ASK_ROOT}.workflow.mjs", session_id=None, sizing_rel=SIZING_REL)
    record = built / RECORD_DIR_ROOT / ASK_ROOT
    record.mkdir(parents=True)
    (record / "run.json").write_text(json.dumps({"sizing_rel": SIZING_REL, "continued_by": HALTED_RUN}), encoding="utf-8")
    assert hook._continued_roots(built, SIZING_REL, SESSION) == [ASK_ROOT]
    assert hook._continued_roots(built, SIZING_REL, "some-other-session") == [ASK_ROOT]


def test_a_failed_record_read_returns_the_roots_found_so_far(repo, monkeypatch) -> None:
    def _boom(*a, **k):
        raise OSError("stalled")

    monkeypatch.setattr(rl, "read_run", _boom)
    assert hook._continued_roots(repo, SIZING_REL, SESSION) == []


def _marker_status(repo: Path) -> str:
    return json.loads((repo / RECORD_DIR_ROOT / HALTED_RUN / "halted.json").read_text(encoding="utf-8"))["status"]


def _flipped_call(repo: Path) -> dict:
    from coordinator_core.ops.dispatch_emit.halted_run import mark_resumed

    assert mark_resumed(repo / RECORD_DIR_ROOT / HALTED_RUN)
    assert _marker_status(repo) == "resumed"
    token = hook._CALL.set({"flipped": []})
    try:
        hook._note_flip(repo, HALTED_RUN)
        return hook._CALL.get()
    finally:
        hook._CALL.reset(token)


def test_a_deny_after_this_calls_resumed_flip_leaves_the_halt_halted(repo) -> None:
    call = _flipped_call(repo)
    deny = hook.deny("PreToolUse", f"Run {ASK_ROOT} is already working {SIZING_REL}; its completion is your one wake.")
    assert hook._roll_back_denied_flips(call, {"tool_use_id": "toolu_x"}, deny) is deny
    assert _marker_status(repo) == "halted"


def test_an_allow_keeps_the_resumed_flip(repo) -> None:
    call = _flipped_call(repo)
    allow = hook.rewrite_input("PreToolUse", {"scriptPath": "x"}, "ok")
    assert hook._roll_back_denied_flips(call, {"tool_use_id": "toolu_x"}, allow) is allow
    assert _marker_status(repo) == "resumed"


def test_a_deny_rolls_back_only_flips_this_call_recorded(repo) -> None:
    from coordinator_core.ops.dispatch_emit.halted_run import mark_resumed

    assert mark_resumed(repo / RECORD_DIR_ROOT / HALTED_RUN)  # flipped by an earlier call, not recorded here
    deny = hook.deny("PreToolUse", "already working")
    assert hook._roll_back_denied_flips({"flipped": []}, {}, deny) is deny
    assert _marker_status(repo) == "resumed"


def _fresh_submit(repo: Path, **extra) -> dict:
    return op._engine_ask_submit(
        {"sizing": SIZING_REL, "session_id": SESSION, "caller": "codex-em", "cwd": str(repo), "fire": False, **extra}, repo
    )


def test_fresh_on_a_sizing_with_a_halted_run_mints_a_new_run_and_supersedes_the_halt(repo) -> None:
    reply = _fresh_submit(repo, fresh=True)
    assert "refused" not in reply, reply
    assert reply["run_id"] != HALTED_RUN
    assert "resumed_from" not in reply and "stop_after" not in reply, reply
    assert _marker_status(repo) == "superseded"
    marker = json.loads((repo / RECORD_DIR_ROOT / HALTED_RUN / "halted.json").read_text(encoding="utf-8"))
    evidence = marker[SUPERSEDED_EVIDENCE_FIELD]
    assert evidence["kind"] == SUPERSEDED_BY_REFIRE and evidence["kept_credit"] is False, evidence


def test_without_fresh_the_same_submit_still_resumes_the_halted_run(repo) -> None:
    assert _fresh_submit(repo, fresh=False)["run_id"] == HALTED_RUN


def test_fresh_naming_resume_run_id_is_refused_as_contradictory(repo) -> None:
    reply = _fresh_submit(repo, fresh=True, resume_run_id=HALTED_RUN)
    assert reply["refused"] == "gate-refused" and "contradict" in reply["reason"], reply
