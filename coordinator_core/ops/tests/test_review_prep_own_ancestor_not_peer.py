"""A run's own resumed_from ancestor is never a peer in review.prep's attribution evidence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "warp-2026-12-17-thing-aaaaaa-20261217T190000-19bb62"
ANCESTOR = "warp-2026-12-17-thing-aaaaaa-20261217T170000-ec131d"
STRANGER = "ask-20261217T170000-bbbbbb"
PATH = "setup/check_installed_codex_skills.py"


def _record(repo: Path, run: str, **run_json: object) -> None:
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": [PATH]}), encoding="utf-8")
    (rdir / "run.json").write_text(json.dumps({"run_id": run, **run_json}), encoding="utf-8")


@pytest.fixture
def evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(run_token, "is_live", lambda root, name: True)
    _record(tmp_path, RUN, resumed_from=ANCESTOR)
    _record(tmp_path, ANCESTOR)
    _record(tmp_path, STRANGER)
    return rp._peer_evidence(tmp_path, RUN, [PATH])


def test_only_the_stranger_is_a_peer(evidence) -> None:
    assert evidence == {PATH: (STRANGER,)}


def test_a_dead_peer_that_only_declares_the_path_names_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_token, "is_live", lambda root, name: False)
    _record(tmp_path, RUN)
    _record(tmp_path, STRANGER)
    assert rp._peer_evidence(tmp_path, RUN, [PATH]) == {}
