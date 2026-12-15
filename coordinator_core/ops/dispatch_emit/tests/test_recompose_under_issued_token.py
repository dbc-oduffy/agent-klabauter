"""A recompose that rewrites the resume script while a run token is escrowed re-binds the token to the new script."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_resume_build as hrb, halted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

REL = "state/sizings/2026-12-14-recompose-token.yaml"
RUN = "warp-2026-12-14-recompose-token-20260101T000000-aaaaaa"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
BASE = "a" * 40
OTHER_SCRIPT = "scratch/warp/other/resume-script.workflow.mjs"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-14", "mode": "pm"}},
    }
    (root / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    halted_run.write_halt_marker(record_dir(root, RUN), halted="criterion", sizing_rel=REL, run_base_sha=BASE)
    return root


def _issue_for_other_script(root: Path) -> str:
    token = run_token.mint(root, RUN, OTHER_SCRIPT, sizing_rel=REL)
    assert run_token.escrow(root, RUN, token)
    return token


def _script_rel(root: Path) -> str:
    return (record_dir(root, RUN) / hrb.COMPOSED_SCRIPT_FILE).relative_to(root).as_posix()


def test_build_rebinds_an_escrowed_token_that_does_not_admit_the_new_script(repo: Path) -> None:
    issued = _issue_for_other_script(repo)
    record = hrb.build(repo, RUN)
    rel = record["composed_script_rel"]
    assert rel == _script_rel(repo)
    held = run_token.escrowed(repo, RUN)
    assert held is not None and held != issued
    assert run_token.admits(repo, RUN, held, rel)


def test_build_keeps_an_escrowed_token_that_already_admits_the_script(repo: Path) -> None:
    token = run_token.mint(repo, RUN, _script_rel(repo), sizing_rel=REL)
    assert run_token.escrow(repo, RUN, token)
    hrb.build(repo, RUN)
    assert run_token.escrowed(repo, RUN) == token


def test_build_with_no_escrow_mints_nothing(repo: Path) -> None:
    hrb.build(repo, RUN)
    assert run_token.escrowed(repo, RUN) is None


def test_recompose_script_rebinds_the_escrow_when_it_rewrites_the_script(repo: Path) -> None:
    hrb.build(repo, RUN)
    (record_dir(repo, RUN) / "resume.json").unlink()
    _issue_for_other_script(repo)
    text, reason = hrb.recompose_script(repo, RUN)
    assert text and not reason
    held = run_token.escrowed(repo, RUN)
    assert held is not None and run_token.admits(repo, RUN, held, _script_rel(repo))
