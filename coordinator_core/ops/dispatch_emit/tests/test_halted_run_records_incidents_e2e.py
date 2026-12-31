"""Incident replays for a halted run's records: each test drives the public entry an incident went through
and asserts the record the incident showed wrong."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks.tests.test_submit_engine_ask import _Emit, _hso, _payload, _repo
from coordinator_core.ops.dispatch_emit import ask_compose, ask_contract, halt_pauses, halt_resume_build, halted_run, land_run
from coordinator_core.ops.dispatch_emit import halted_run_landed, run_token, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, StageManifest, record_dir
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_own_checkpoint_not_peer_held import (  # noqa: F401
    SELF,
    _git,
    _record,
    _write,
    repo as git_repo,
)
from coordinator_core.session import scope as session_scope

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SIZING = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20261219T100000-aaaaaa"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
PLAN = "docs/plans/own-plan.md"
PRODUCT = "src/p.py"
NOTE = f"docs/delivery/2026-12/{RUN}.md"
HALT_SUBJECT = f"halted: land the verified code writes of {RUN}"
CALLER = "5e1f0000-0000-4000-8000-0000000000c3"


def _sizing_doc() -> str:
    return yaml.safe_dump(
        {
            "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
            "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
            "premise": {"provenance": "not-applicable", "evidence": "fixture"},
            "pm_verbatims": [{"turn": 1, "text": "build the op"}],
            "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
            "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
        },
        sort_keys=False,
    )


@pytest.fixture
def scratch_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A bare tmp repo shaped enough for the record writers and `resume_paused` (no git history)."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / SIZING).write_text(_sizing_doc(), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    return tmp_path


def _stub_resume_build(monkeypatch: pytest.MonkeyPatch, rd: Path, after_write=None) -> None:
    def compose(root, run_id):
        (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        if after_write is not None:
            after_write()
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda *a: {"native": False})


def test_bug64_resume_is_not_refused_by_its_own_run_stage_write(scratch_repo, monkeypatch) -> None:
    rd = record_dir(scratch_repo, RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=SIZING, run_base_sha="a" * 40)
    stage = {"fire_id": "a" * 32, "session_id": "7f8efcbc-1111-4222-8333-444455556666", "stage": "halted"}
    (rd / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    _stub_resume_build(monkeypatch, rd, lambda: ask_contract.record_driver_session_at(rd, CALLER))

    reply = halt_pauses.resume_paused({"run_id": RUN, "session_id": CALLER}, scratch_repo)

    assert reply["exit_code"] == 0, reply
    assert reply["fire_args"]["runToken"] == run_token.escrowed(scratch_repo, RUN)


_BLOCKING = ("R1",)


def test_bug43_dependents_unstarted_rewrite_keeps_history_plan_and_blocking(scratch_repo) -> None:
    rd = record_dir(scratch_repo, RUN)
    halted_run.write_halt_marker(
        rd, halted="ledger-check", sizing_rel=SIZING, plan_rel=PLAN, blocking=_BLOCKING, run_base_sha="a" * 40,
    )
    assert halted_run.mark_resumed(rd)

    halted_run.write_halt_marker(rd, halted="dependents_unstarted", sizing_rel=SIZING, run_base_sha="a" * 40)

    marker = halted_run.read_strict(rd)
    assert marker["status"] == halted_run.STATUS_HALTED and marker["halted"] == "dependents_unstarted"
    assert [(h["halted"], h["status"]) for h in marker.get("history", [])] == [("ledger-check", halted_run.STATUS_RESUMED)]
    assert marker.get(ask_contract.HALT_PLAN_FIELD) == PLAN
    assert marker.get(ask_contract.HALT_BLOCKING_FIELD) == list(_BLOCKING)


_SPENT_RUN = "warp-2026-10-01-gate-20261027T142436-989a2d"
_SPENT_SIZING = "state/sizings/2026-10-01-gate.yaml"
_MINTED = "ask-20261013T000000-abcdef"


@pytest.fixture(autouse=True)
def _hook_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID", "CLAUDE_CODE_ENTRYPOINT",
                 "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(hook, "_is_first_turn", lambda _payload: True)


def test_bug45_refire_of_a_staged_unmarked_run_settles_the_old_run(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_gate import TOKEN_SPENT_FILE, _mark_token_spent

    root = _repo(tmp_path)
    rd = root / "state" / "warp" / _SPENT_RUN
    rd.mkdir(parents=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": _SPENT_SIZING}), encoding="utf-8")
    (rd / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    _mark_token_spent(root, _SPENT_RUN)
    assert (rd / TOKEN_SPENT_FILE).is_file() and not (rd / halted_run.HALTED_FILE).exists()
    emit = _Emit()

    out = hook.evaluate(_payload(root, {"sizing": _SPENT_SIZING}), emit=emit)

    assert _hso(out)["permissionDecision"] == "allow" and len(emit.calls) == 1
    assert run_token.is_live(root, _MINTED)
    old = halted_run.read_strict(rd)
    assert old is not None and old["status"] == halted_run.STATUS_SUPERSEDED, old
    evidence = old[halted_run.SUPERSEDED_EVIDENCE_FIELD]
    assert evidence["kind"] == halted_run.SUPERSEDED_BY_REFIRE and evidence["successor"] == _MINTED


_EM_PLAN = """---
title: p
status: executing
plan_id: pln-x-123456
prime_exit_criterion:
  text: a.py exists
---

# Plan

## Tasks

```yaml plan-tasks
- id: C3
  title: delivered code
  change_kind: code-edit
  surface: a.py
  disposition: open
- id: C4
  title: measure on the box
  change_kind: verification
  surface: the box
  em_run: true
  disposition: open
```
"""


def test_bug39_em_row_owed_at_commit_leaves_a_halted_marker_that_resumes(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "docs" / "plan.md").write_text(_EM_PLAN, encoding="utf-8")
    (root / SIZING).parent.mkdir(parents=True)
    (root / SIZING).write_text(_sizing_doc(), encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "plan"], root)
    monkeypatch.chdir(root)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda r, run_id: None)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    run_id = "ask-20261219T100000-bbbbbb"
    rd = record_dir(root, run_id)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=SIZING, plan_rel="docs/plan.md", run_base_sha="a" * 40)
    assert halted_run.mark_resumed(rd)

    journaled_write(root, run_id, "a.py", "a\n")
    run_dir = root / RUN_DIR_ROOT / run_id
    run_dir.mkdir(parents=True)
    request = CommitRequest(chunks=(ChunkCommit(id="C3", title="delivered code", paths=("a.py",)),), plan_path="docs/plan.md")
    (run_dir / "commit-request.txt").write_text(render_marker(request) + "\n", encoding="utf-8")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{run_id}", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{run_id}/commit-request.txt",
    )
    (run_dir / "manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    (root / "run.mjs").write_text(f"{ask_contract.ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{run_id}/manifest.json\n", encoding="utf-8")
    inline_review = {
        **reviewed(), "plan_id": "pln-x-123456", "prep_sidecar": None, "wave_sidecar_paths": [],
        "prep": {"run_base_sha": "a" * 40, "product_files": 1, "foreign_claims": [], "slice_files": ["a.py"]},
        "delivery": {"verdict": "PASS", "product_files": 1, "claims_unbacked": 0},
        "tests": {"status": "pass", "run": 1, "failed": 0, "sidecar": "t.md"},
        "criterion": {"status": "met", "observation": "a.py exists", "sidecar": "j.md"},
    }

    out = terminal_commit._handler(
        {"script_path": "run.mjs", "incomplete_chunks": ["C4"], "inline_review": inline_review,
         "session_id": "11111111-2222-3333-4444-555555555555"},
        repo_root=root / ".git",
    )

    assert out["committed"] is True, out
    marker = halted_run.read_strict(rd)
    assert marker["status"] == halted_run.STATUS_HALTED, (marker["status"], out.get("completion_gate"), out.get("plan_status_reason"))
    _stub_resume_build(monkeypatch, rd)
    reply = halt_pauses.resume_paused({"run_id": run_id}, root)
    assert reply["exit_code"] == 0, reply


def _delivery_note(version: int) -> str:
    """Version 1 is the halt commit's note; version 2 is the landing's, which drops three of its four lines."""
    return "".join(f"line {i}\n" for i in range(4 if version == 1 else 1))


def _halt_with_delivery_record(root: Path) -> str:
    """The run's base, then its own code-write halt commit carrying the delivery note, and its halt marker."""
    base = _git(["rev-parse", "HEAD"], root).strip()
    _write(root, NOTE, _delivery_note(1))
    _git(["add", NOTE], root)
    _git(["commit", "-q", "-m", HALT_SUBJECT], root)
    _write(root, SIZING, _sizing_doc())
    _write(root, f"{RECORD_DIR_ROOT}/{RUN}/run.json", json.dumps({"run_id": RUN, "sizing_rel": SIZING}))
    halted_run.write_halt_marker(
        record_dir(root, RUN), halted="criterion_not_met", sizing_rel=SIZING, run_base_sha=base,
    )
    return base


def _landing_request(root: Path) -> str:
    """Rewrite the delivery note, add the product, declare both as one chunk; return the script's rel path."""
    for rel, text in ((NOTE, _delivery_note(2)), (PRODUCT, "p = 1\n")):
        _write(root, rel, text)
        session_scope.touch(SELF, rel, cwd=str(root))
        _record(root, rel)
    script = f"{RECORD_DIR_ROOT}/{RUN}/{halt_resume_build.COMPOSED_SCRIPT_FILE}"
    request = CommitRequest(chunks=(ChunkCommit(id="C4", title="t", paths=(PRODUCT, NOTE)),), plan_path=PLAN)
    _write(root, script, "// emitted\n" + render_marker(request) + "\n")
    return script


def _land(root: Path, base: str, script: str, **extra) -> dict:
    review = {**reviewed(), "prep": {"run_base_sha": base}}
    return land_run._handler(
        {"script_path": script, "incomplete_chunks": [], "inline_review": review, "session_id": SELF,
         "run_id": RUN, "run_base_sha": base, **extra},
        repo_root=root / ".git",
    )


def test_own_delivery_record_halt_commit_is_not_since_base_overlap(git_repo) -> None:
    base = _halt_with_delivery_record(git_repo)
    script = _landing_request(git_repo)

    out = _land(git_repo, base, script)

    assert out.get("refused") != "since-base-overlap", out
    assert out["committed"] is True, out
    assert NOTE in _git(["show", "--name-only", "--format=", "HEAD"], git_repo).split()


def test_halted_run_resumes_and_lands(git_repo, monkeypatch) -> None:
    base = _halt_with_delivery_record(git_repo)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda *a: {"native": False})
    rd = record_dir(git_repo, RUN)
    script = _landing_request(git_repo)
    composed = (git_repo / script).read_text(encoding="utf-8")
    monkeypatch.setattr(
        halt_resume_build, "recompose_script",
        lambda root, run_id: ((rd / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text(composed, encoding="utf-8"), (composed, ""))[1],
    )
    monkeypatch.chdir(git_repo)

    reply = halt_pauses.resume_paused({"run_id": RUN}, git_repo)
    assert reply["exit_code"] == 0, reply
    token = reply["fire_args"]["runToken"]

    out = _land(git_repo, base, script, run_token=token)

    assert out["committed"] is True, out
    recorded = halted_run_landed._handler({"run_id": RUN, "sha": out["sha"], "session_id": SELF}, git_repo)
    assert recorded.get("ok"), recorded
    marker = halted_run.read_strict(rd)
    assert marker["status"] == halted_run.STATUS_LANDED, marker
    assert PRODUCT in _git(["ls-tree", "-r", "--name-only", "HEAD"], git_repo).split()
