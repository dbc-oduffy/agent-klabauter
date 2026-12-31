"""A pending-oracle placed run bookkeeps under its placeholder label; garbage ids keep the refusal."""
from __future__ import annotations

import subprocess
import pytest

from coordinator_core.ops.dispatch_emit.land_run import bookkeeping_session, with_run_session
from coordinator_core.testing import git_setup
from coordinator_core.session import host_session_registry as registry

_UUID = "8f35005a-ac92-4936-b079-52ba82ec0454"


@pytest.mark.parametrize("label", ["pending-oracle", "stranded-wait", "unlanded-ask"])
def test_engine_placeholder_is_a_bookkeeping_label(label):
    assert bookkeeping_session(label, None) == label


def test_canonical_session_wins_over_raw():
    assert bookkeeping_session("pending-oracle", _UUID) == _UUID


@pytest.mark.parametrize("raw", ["garbage", "", None, 7, "not-a-uuid"])
def test_garbage_session_keeps_refusal(raw):
    assert bookkeeping_session(raw, None) is None


def test_with_run_session_fills_placeholder_from_receipt(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run

    monkeypatch.setattr(halted_run, "recorded_emitter", lambda root, run_id: "pending-oracle")
    filled = with_run_session(tmp_path, {"run_id": "r1"})
    assert filled["session_id"] == "pending-oracle"
    assert bookkeeping_session(filled["session_id"], None) == "pending-oracle"


def _stage(tmp_path, run_id, stage):
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    d = tmp_path / RECORD_DIR_ROOT / run_id
    d.mkdir(parents=True)
    (d / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")


def test_with_run_session_resolves_real_owner_for_placeholder_emitter(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run

    monkeypatch.setattr(halted_run, "recorded_emitter", lambda root, run_id: "pending-oracle")
    _stage(tmp_path, "r1", {"submitter_session_id": _UUID, "session_id": "pending-oracle"})
    assert with_run_session(tmp_path, {"run_id": "r1"})["session_id"] == _UUID


def test_with_run_session_keeps_placeholder_when_stage_names_no_uuid(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run

    monkeypatch.setattr(halted_run, "recorded_emitter", lambda root, run_id: "pending-oracle")
    _stage(tmp_path, "r2", {"session_id": "garbage", "driver_session_ids": ["pending-oracle"]})
    assert with_run_session(tmp_path, {"run_id": "r2"})["session_id"] == "pending-oracle"


def _terminal_fire(tmp_path, session_id):
    import subprocess

    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit import terminal_commit as tc
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

    def git(*a):
        return git_setup.run(["git", *a], cwd=str(tmp_path), check=True, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@t.example")
    git("config", "user.name", "t")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "keep.txt").write_text("k\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "seed")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    script_rel = "scratch/warp/ask-ph.workflow.mjs"
    script = tmp_path / script_rel
    script.parent.mkdir(parents=True)
    request = CommitRequest(chunks=(ChunkCommit(id="X1", title="t", paths=("a.txt",)),), plan_path=None, version=1)
    script.write_text(render_marker(request) + "\n", encoding="utf-8")
    prep = tmp_path / "prep.md"
    prep.write_text("prep\n", encoding="utf-8")
    review = {
        "integration_stem": "ask-ph.rw", "slices": 1, "fixes": 0, "wave_sidecar_paths": [], "wave_reviews": [],
        "prep": None, "delivery": None, "wave_not_run": [], "tests": {"status": "passed"},
        "plan_id": "p1", "prep_sidecar": "prep.md",
    }
    params = {
        "script_path": script_rel, "incomplete_chunks": [], "run_id": "ask-ph", "arm": "s",
        "run_token": run_token.mint(tmp_path / ".git", "ask-ph", script_rel),
        "run_base_sha": git("rev-parse", "HEAD"), "inline_review": review, "session_id": session_id,
    }
    return tc._terminal_commit(params, tmp_path / ".git", {}, {})


_REFUSAL = "not canonical-UUID-shaped"


def test_terminal_commit_placeholder_session_passes_the_bookkeeping_gate(tmp_path):
    assert _REFUSAL not in str(_terminal_fire(tmp_path, "pending-oracle").get("error", ""))


def test_terminal_commit_garbage_session_keeps_the_bookkeeping_refusal(tmp_path):
    assert _REFUSAL in str(_terminal_fire(tmp_path, "garbage").get("error", ""))


def test_terminal_receipt_dead_placeholder_is_quiet(capsys):
    assert registry.terminal_receipt_dead("pending-oracle") is False
    assert "failed open" not in capsys.readouterr().err


def test_host_gone_placeholder_is_quiet(capsys):
    assert registry.host_gone("pending-oracle") is False
    assert "failed open" not in capsys.readouterr().err


def test_bookkeep_wave_places_record_under_placeholder(tmp_path):
    from coordinator_core.ops.review_mint.wave_bookkeeping import bookkeep_wave

    share = tmp_path / ".coordinator-local" / "subagent-share" / "pending-oracle"
    share.mkdir(parents=True)
    record = bookkeep_wave(
        [], repo_root=tmp_path, session_id=bookkeeping_session("pending-oracle", None),
        plan_id="p1", prep_sidecar=None, record_stem="p1.review-wave-bookkeeping",
    )
    assert (share / "p1.review-wave-bookkeeping.md").is_file()
    assert record["sidecar_path"].endswith("p1.review-wave-bookkeeping.md")
