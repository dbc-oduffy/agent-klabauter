"""A failed research.close halts its run with a resumable record; a corrected close clears it."""
from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, run_token
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.halt_remedy_class import HALT_REMEDY
from coordinator_core.ops.dispatch_emit.research_close_halt import HALT_RESEARCH_CLOSE_FAILED
from coordinator_core.ops import research_close
from coordinator_core.ops.research_close import _handler

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SIZING = "state/sizings/2026-12-19-close-failed.yaml"
_SIZING_TEXT = "size: S\nresearch:\n  class: corpus\nnote: keep\n"
_PARENT = "ask-20261219T120000-abc123"
_SECRET = "api_key = 'abcdefghijklmnopqrstuvwxyz0123456789'\n"


def _git(repo: Path, *args: str) -> str:
    r = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    )
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / ".git" / "info" / "exclude").write_text(".coordinator-local/\n")
    (r / "seed.txt").write_text("seed\n")
    sizing = r / _SIZING
    sizing.parent.mkdir(parents=True)
    sizing.write_text(_SIZING_TEXT, encoding="utf-8")
    _git(r, "add", "seed.txt", _SIZING)
    _git(r, "commit", "-q", "-m", "seed")
    return r


def _parent(repo: Path, stage: str = "minted") -> Path:
    """A held ask parent bound to the sizing, at run-stage ``stage``."""
    record = repo / ask_contract.RECORD_DIR_ROOT / _PARENT
    record.mkdir(parents=True)
    (record / "run.json").write_text(json.dumps({"sizing_rel": _SIZING}), encoding="utf-8")
    ask_contract.write_run_stage_at(record, stage)
    run_token.mint(repo, _PARENT, "scripts/x.js", sizing_rel=_SIZING)
    return record


def _params(tmp_path: Path, body: str, run_id: str = "rr", **extra) -> dict:
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    (scratch / "synthesis.md").write_text(body, encoding="utf-8")
    return {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": run_id, "topic_slug": "topic",
        "outputs": ["synthesis.md"], "sizing": _SIZING, **extra,
    }


def _close(repo: Path, params: dict) -> dict:
    return asyncio.run(_handler(params, repo / ".git"))


def _marker(record: Path) -> dict:
    return json.loads((record / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def _stage(repo: Path, run_id: str) -> str:
    return ask_contract.read_run_stage(repo, run_id)["stage"]


def test_refused_close_halts_the_held_parent_with_a_resumable_call(repo, tmp_path):
    parent = _parent(repo)
    params = _params(tmp_path, _SECRET)
    out = _close(repo, params)
    assert out["exit_code"] == 1 and out["secret_hits"], out
    marker = _marker(parent)
    assert marker["status"] == "halted" and marker["halted"] == HALT_RESEARCH_CLOSE_FAILED
    assert "secret-shaped" in marker["reason"] and marker["failed_close"]["step"] == "secrets"
    assert marker["failed_close"]["prior_stage"] == "minted" and marker["failed_close"]["run_id"] == "rr"
    assert _stage(repo, _PARENT) == "halted"
    assert out["halt_record"] == [f"{ask_contract.RECORD_DIR_ROOT}/{_PARENT}/halted.json"]
    action = marker["next_action"]
    assert action["route"] == "resume"
    argv = shlex.split(action["call"])
    assert argv[:2] == ["coordinator-invoke", "research.close"] and len(argv) == 3
    assert json.loads(argv[2]) == params
    assert halted_run.halted_run_to_resume(repo, _SIZING) == _PARENT


def test_corrected_reclose_commits_closes_the_marker_and_lands_the_parent(repo, tmp_path):
    parent = _parent(repo)
    params = _params(tmp_path, _SECRET)
    assert _close(repo, params)["exit_code"] == 1
    fixed = _params(tmp_path, "clean synthesis\n")
    out = _close(repo, json.loads(shlex.split(_marker(parent)["next_action"]["call"])[2]) | {"outputs": fixed["outputs"]})
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert _marker(parent)["status"] == "closed"
    assert _stage(repo, _PARENT) == "landed"
    assert out["halt_record_cleared"] == [f"{ask_contract.RECORD_DIR_ROOT}/{_PARENT}/halted.json"]


def test_a_parent_with_open_group_siblings_is_retracted_not_closed(repo, tmp_path):
    parent = _parent(repo)
    params = _params(tmp_path, _SECRET, group_runs=["rr", "rs"])
    assert _close(repo, params)["exit_code"] == 1
    out = _close(repo, _params(tmp_path, "clean synthesis\n", group_runs=["rr", "rs"]))
    assert out["exit_code"] == 0, out
    assert _marker(parent)["status"] == "resumed" and "retracted_at" in _marker(parent)
    assert _stage(repo, _PARENT) == "staged"


def test_close_with_no_resolvable_run_dir_writes_nothing(repo, tmp_path):
    out = _close(repo, _params(tmp_path, _SECRET))
    assert out["exit_code"] == 1 and out["halt_record"] is None and out["halt_record_reason"]
    assert not (repo / ask_contract.RECORD_DIR_ROOT).exists()


def test_the_runs_own_record_dir_is_halted(repo, tmp_path):
    own = repo / ask_contract.RECORD_DIR_ROOT / "rr"
    own.mkdir(parents=True)
    ask_contract.write_run_stage_at(own, "staged")
    out = _close(repo, _params(tmp_path, _SECRET))
    assert out["halt_record"] == [f"{ask_contract.RECORD_DIR_ROOT}/rr/halted.json"]
    assert _marker(own)["status"] == "halted" and _stage(repo, "rr") == "halted"


def test_a_landed_run_is_not_halted_again(repo, tmp_path):
    parent = _parent(repo, stage="landed")
    out = _close(repo, _params(tmp_path, _SECRET))
    assert out["halt_record"] is None
    assert not (parent / halted_run.HALTED_FILE).exists() and _stage(repo, _PARENT) == "landed"


def test_a_run_halted_for_another_cause_is_left_alone(repo, tmp_path):
    parent = _parent(repo)
    halted_run.write_halt_marker(parent, halted="room", sizing_rel=_SIZING, reason="needs a human", marker_only=True)
    out = _close(repo, _params(tmp_path, _SECRET))
    assert out["halt_record"] is None
    assert _marker(parent)["halted"] == "room"


def test_a_repeated_failure_keeps_the_first_prior_stage(repo, tmp_path):
    parent = _parent(repo)
    params = _params(tmp_path, _SECRET)
    _close(repo, params)
    _close(repo, params)
    assert _marker(parent)["failed_close"]["prior_stage"] == "minted"


def test_params_with_workflow_and_an_apostrophe_keep_a_one_argument_call(repo, tmp_path):
    parent = _parent(repo)
    params = _params(tmp_path, _SECRET, value_class="corpus", topic="Workflow it's")
    out = _close(repo, params)
    assert out["exit_code"] == 1
    action = _marker(parent).get("next_action")
    assert action and "Workflow" not in action["call"]
    argv = shlex.split(action["call"])
    assert len(argv) == 3 and json.loads(argv[2]) == params


def test_a_raised_close_writes_the_record_and_still_raises(repo, tmp_path, monkeypatch):
    parent = _parent(repo)

    def boom(worktree, params):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(research_close, "_close_sync", boom)
    with pytest.raises(RuntimeError, match="disk gone"):
        _close(repo, _params(tmp_path, "body\n"))
    marker = _marker(parent)
    assert marker["failed_close"]["step"] == "exception" and "RuntimeError: disk gone" in marker["reason"]


def test_a_failure_writing_the_record_never_replaces_the_reply(repo, tmp_path, monkeypatch):
    _parent(repo)

    def boom(*a, **k):
        raise OSError("marker unwritable")

    monkeypatch.setattr(halted_run, "write_halt_marker", boom)
    out = _close(repo, _params(tmp_path, _SECRET))
    assert out["exit_code"] == 1 and out["secret_hits"]
    assert out["halt_record_error"] == "OSError: marker unwritable"


def test_the_kind_is_a_registered_mechanical_remedy():
    assert HALT_REMEDY[HALT_RESEARCH_CLOSE_FAILED] == ("mechanical", "halt-record-carries-close-call")


def test_a_failure_after_the_commit_replies_with_the_landed_sha_and_still_halts(repo, tmp_path, monkeypatch):
    parent = _parent(repo)

    def boom(*a, **k):
        raise OSError("status file unwritable")

    monkeypatch.setattr(research_close, "_release_build_sibling", boom)
    out = _close(repo, _params(tmp_path, "clean synthesis\n"))
    head = _git(repo, "rev-parse", "HEAD")
    assert out["exit_code"] == 1 and out["committed"] is True and out["sha"] == head, out
    assert _git(repo, "rev-list", "--count", "HEAD") == "2"
    assert "status file unwritable" in out["error"] and head in out["error"]
    assert out["halt_record"] == [f"{ask_contract.RECORD_DIR_ROOT}/{_PARENT}/halted.json"]
    assert _marker(parent)["halted"] == HALT_RESEARCH_CLOSE_FAILED


def test_a_failure_before_the_commit_still_raises(repo, tmp_path, monkeypatch):
    _parent(repo)

    def boom(*a, **k):
        raise RuntimeError("index gone")

    monkeypatch.setattr(research_close, "commit_paths", boom)
    with pytest.raises(RuntimeError, match="index gone"):
        _close(repo, _params(tmp_path, "clean synthesis\n"))
    assert _git(repo, "rev-list", "--count", "HEAD") == "1"
