"""workflow.revise on an emitted research pipeline run delivers to its revisions file or refuses by name."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT as DIR
from coordinator_core.ops.dispatch_emit.pipeline_run import REVISIONS_MARKER as MARKER
from pathlib import Path

RID = "pipeline-research-20261024T000000-abc123"


def _emit(root, body, run_id=RID) -> None:
    d = root / DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{run_id}.workflow.mjs").write_text(body, encoding="utf-8")
    (d / f"{run_id}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _call(repo, **params):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    return rl._handler({"run_id": RID, **params}, repo_root=repo)


def test_note_only_revision_delivers(repo) -> None:
    _emit(repo, f"// {MARKER}\n")
    reply = _call(repo, note="narrow to cell A")
    assert reply["ok"] is True and reply["delivered"] is True
    assert "held" not in reply and reply["run_live"] is None and reply["item"] is None
    assert reply["revisions"] == f"{DIR}/{RID}/revisions.md"
    assert "narrow to cell A" in (repo / reply["revisions"]).read_text(encoding="utf-8")


def test_verbatim_revision_delivers_with_sender(repo) -> None:
    _emit(repo, f"// {MARKER}\n")
    reply = _call(repo, verbatim="also cover B", **{"from": "peer-1"})
    assert reply["delivered"] is True and "held" not in reply
    text = (repo / reply["revisions"]).read_text(encoding="utf-8")
    assert "also cover B" in text and "peer-1" in text


def test_pre_marker_script_refuses(repo) -> None:
    _emit(repo, "// old script\n")
    reply = _call(repo, note="x")
    assert "predates revision delivery" in reply["error"] and "held" not in reply
    assert not (repo / DIR / RID).exists()


@pytest.mark.parametrize("flag", [{"all_of_pm_ask": True}, {"build_only": True}, {"stop_after": "plan"}])
def test_ledger_flag_refuses_by_name(repo, flag) -> None:
    _emit(repo, f"// {MARKER}\n")
    reply = _call(repo, **flag)
    assert "research pipeline" in reply["error"] and "held" not in reply
    assert not (repo / DIR / RID).exists()


def test_oversize_note_refuses(repo) -> None:
    from coordinator_core.ops.dispatch_emit.requirements_ledger import VERBATIM_BYTE_CAP

    _emit(repo, f"// {MARKER}\n")
    reply = _call(repo, note="x" * (VERBATIM_BYTE_CAP + 1))
    assert "exceeds" in reply["error"] and "delivered" not in reply
    assert not (repo / DIR / RID).exists()


def test_finished_run_is_not_delivered(repo) -> None:
    _emit(repo, f"// {MARKER}\n")
    (repo / DIR / RID).mkdir(parents=True)
    (repo / DIR / RID / "finished.md").write_text("done", encoding="utf-8")
    reply = _call(repo, note="x")
    assert reply["ok"] is True and reply["delivered"] is False and reply["run_live"] is False
    assert "not delivered" in reply["note"] and "pipeline_kept_for_refire" not in reply and "held" not in reply
    assert not (repo / DIR / RID / "revisions.md").exists()


SIZING = "state/sizings/2026-12/x.yaml"
NEWER = "pipeline-research-20261201T000000-abc123"


def _emit_for(root, run_id, sizing, mtime) -> None:
    import os

    _emit(root, f'// {MARKER}\nresearch.close({{"sizing": {json.dumps(sizing)}}})\n', run_id)
    os.utime(root / DIR / f"{run_id}.workflow.mjs", (mtime, mtime))


def test_halted_run_keeps_note_for_refire(repo) -> None:
    _emit_for(repo, RID, SIZING, 1000)
    (repo / DIR / RID).mkdir(parents=True)
    (repo / DIR / RID / "halted.md").write_text("halted", encoding="utf-8")
    reply = _call(repo, note="halt diagnosis")
    assert reply["ok"] is True and reply["delivered"] is False and reply["run_live"] is False
    assert reply["pipeline_kept_for_refire"] is True and reply["next"]["kind"] == "refire"
    assert "halt diagnosis" in (repo / reply["revisions"]).read_text(encoding="utf-8")


def test_halted_run_mails_no_stage(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import pipeline_run

    _emit_for(repo, RID, SIZING, 1000)
    (repo / DIR / RID).mkdir(parents=True)
    (repo / DIR / RID / "halted.md").write_text("halted", encoding="utf-8")
    monkeypatch.setattr(pipeline_run, "mail_revision", lambda *a, **k: pytest.fail("mailed a halted run"))
    assert _call(repo, note="x")["pipeline_kept_for_refire"] is True


def test_live_run_reply_is_unchanged(repo) -> None:
    _emit_for(repo, RID, SIZING, 1000)
    reply = _call(repo, note="x")
    assert reply["delivered"] is True and reply["run_live"] is None and "pipeline_kept_for_refire" not in reply


def test_sizing_resolves_to_newest_pipeline_run(repo) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    _emit_for(repo, RID, SIZING, 1000)
    _emit_for(repo, NEWER, SIZING, 2000)
    (repo / DIR / NEWER).mkdir(parents=True)
    (repo / DIR / NEWER / "halted.md").write_text("halted", encoding="utf-8")
    reply = rl._handler({"sizing": SIZING, "note": "diag"}, repo_root=repo)
    assert reply["run_id"] == NEWER and reply["delivered"] is False and reply["run_live"] is False
    assert reply["pipeline_kept_for_refire"] is True
    assert not (repo / DIR / RID / "revisions.md").exists()


def test_sizing_without_pipeline_run_keeps_halted_run_resolution(repo) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    reply = rl._handler({"sizing": SIZING, "note": "x"}, repo_root=repo)
    assert reply == {"error": f"workflow.revise: no halted run for sizing {SIZING}"}


def test_unemitted_pipeline_id_is_not_delivered(repo) -> None:
    reply = _call(repo, note="x")
    assert "not delivered" in reply["error"]
    assert "delivered" not in reply and "revisions" not in reply and "held" not in reply
    assert not (repo / DIR / RID).exists()
