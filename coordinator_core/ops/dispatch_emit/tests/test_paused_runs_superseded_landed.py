"""dispatch.paused_runs never offers a superseded run, or one whose scope landed by owner commit, for wake."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE, record_dir

REL = "state/sizings/2026-12-14-superseded-c2.yaml"
RUN = "warp-2026-12-14-superseded-c2-20261214T000000-aaaaaa"
BASE = "a" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    _sizing(tmp_path, "sized")
    return tmp_path


def _sizing(repo: Path, status: str) -> None:
    doc = {"schema": "sizing-object", "intent": "x", "status": status}
    (repo / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _halt(repo: Path) -> Path:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE)
    return rd


def _runs(repo: Path) -> set:
    reply = halt_pauses.paused_runs(repo)
    assert reply["exit_code"] == 0
    return {p["run_id"] for p in reply["pauses"]}


def test_a_plain_halted_run_is_still_listed(repo: Path) -> None:
    _halt(repo)
    assert _runs(repo) == {RUN}


def test_a_run_whose_sizing_is_superseded_is_not_listed(repo: Path) -> None:
    _halt(repo)
    _sizing(repo, "superseded")
    assert _runs(repo) == set()


def test_a_run_whose_stage_reads_landed_is_not_listed(repo: Path) -> None:
    rd = _halt(repo)
    (rd / RUN_STAGE_FILE).write_text(json.dumps({"stage": "landed"}), encoding="utf-8")
    assert _runs(repo) == set()


def test_a_run_whose_stage_reads_halted_is_still_listed(repo: Path) -> None:
    rd = _halt(repo)
    (rd / RUN_STAGE_FILE).write_text(json.dumps({"stage": "halted"}), encoding="utf-8")
    assert _runs(repo) == {RUN}


def test_an_unreadable_stage_file_lists_the_run_as_before(repo: Path) -> None:
    rd = _halt(repo)
    (rd / RUN_STAGE_FILE).write_text("{not json", encoding="utf-8")
    assert _runs(repo) == {RUN}


def test_a_superseded_run_with_a_stale_refire_is_not_listed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo)
    _sizing(repo, "superseded")
    monkeypatch.setattr(halt_pauses, "_stale_refires", lambda base, state: {RUN: "failed-refire: stale"})
    assert _runs(repo) == set()
