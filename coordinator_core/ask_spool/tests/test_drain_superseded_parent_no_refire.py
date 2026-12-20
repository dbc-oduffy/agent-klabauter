"""drain.run at defaults never refires a minted run whose resumed_from parent is superseded; it closes it instead."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.group_em import gem_home
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at

NOW = 1_800_000_000.0
PARENT = "ask-20261218T144400-aaaaaa"
CHILD = "ask-20261218T144700-bbbbbb"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": "gem-sess", "live": True})


class Fire:
    def __init__(self):
        self.calls = []

    def __call__(self, root, run_id):
        self.calls.append(run_id)
        return {"fire_id": "f", "state": "running"}


def _child(root, parent_status, link="resumed_from", successor=None):
    parent_dir = root / RECORD_DIR_ROOT / PARENT
    parent_dir.mkdir(parents=True)
    marker = {"status": parent_status, "run_id": PARENT}
    if successor:
        marker["superseded_evidence"] = {"kind": "superseded-by-refire", "successor": successor}
    (parent_dir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    rd = root / RECORD_DIR_ROOT / CHILD
    rd.mkdir(parents=True)
    write_run_stage_at(rd, "minted", session_id="owner-sess")
    (rd / "run.json").write_text(json.dumps({link: PARENT}), encoding="utf-8")
    script = root / RUN_DIR_ROOT / f"{CHILD}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// script", encoding="utf-8")
    os.utime(rd, (NOW - 1000, NOW - 1000))
    return rd


@pytest.mark.parametrize("link", ["resumed_from", "chain_parent"])
@pytest.mark.parametrize("status", ["superseded", "closed"])
def test_a_minted_child_of_a_superseded_parent_is_closed_not_refired(tmp_path, status, link):
    rd = _child(tmp_path, status, link)
    fire = Fire()
    drain.run(str(tmp_path), now=NOW, fire=fire)
    drain.run(str(tmp_path), now=NOW + 1, fire=fire)
    assert fire.calls == []
    marker = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
    assert marker["halted"] == drain.MINTED_NEVER_LAUNCHED
    assert json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))["stage"] == "halted"


def test_a_minted_child_of_a_halted_parent_is_still_refired(tmp_path):
    _child(tmp_path, "halted")
    fire = Fire()
    drain.run(str(tmp_path), now=NOW, fire=fire)
    assert fire.calls == [CHILD]


def test_the_candidate_predicate_is_read_only(tmp_path):
    rd = _child(tmp_path, "superseded")
    stage = json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))
    assert drain._never_launched_candidate(tmp_path, CHILD, stage) is False
    assert not (rd / "halted.json").exists()


@pytest.mark.parametrize("link", ["resumed_from", "chain_parent"])
def test_the_successor_a_superseded_parent_names_is_fired_not_closed(tmp_path, link):
    rd = _child(tmp_path, "superseded", link, successor=CHILD)
    fire = Fire()
    drain.run(str(tmp_path), now=NOW, fire=fire)
    assert fire.calls == [CHILD]
    assert not (rd / "halted.json").exists()


def test_a_child_whose_parent_was_superseded_into_another_run_is_closed(tmp_path):
    rd = _child(tmp_path, "superseded", successor="ask-20261218T150000-cccccc")
    fire = Fire()
    drain.run(str(tmp_path), now=NOW, fire=fire)
    assert fire.calls == []
    assert json.loads((rd / "halted.json").read_text(encoding="utf-8"))["halted"] == drain.MINTED_NEVER_LAUNCHED
