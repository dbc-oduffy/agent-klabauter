"""Finding a sizing's runs reads each run record once per process, and never answers from a stale one."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_unrouted_sizing as sizing_hook
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

ONE = "state/sizings/2026-12/2026-12-20-one-aaaaaa.yaml"
TWO = "state/sizings/2026-12/2026-12-20-two-bbbbbb.yaml"


@pytest.fixture(autouse=True)
def _cold(monkeypatch):
    monkeypatch.setattr(leaf, "_NAMED_SIZINGS", {})
    monkeypatch.setattr(sizing_hook, "_PARSED_SIZINGS", {})


@pytest.fixture
def reads(monkeypatch):
    seen = []
    for reader in ("_record_names", "_research_sizing"):
        real = getattr(leaf, reader)
        monkeypatch.setattr(leaf, reader, lambda path, real=real: seen.append(os.path.basename(os.path.dirname(path))) or real(path))
    return seen


def _run(root, name, rel, base=RECORD_DIR_ROOT, filename="run.json"):
    folder = root / base / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(json.dumps({"sizing_rel": rel} if rel else {}), encoding="utf-8")
    return folder


def test_other_runs_are_read_once_across_sizings_and_calls(tmp_path, reads):
    for i in range(20):
        _run(tmp_path, f"ask-20261220T0000{i:02d}-cccccc", "state/sizings/other.yaml")
    for _ in range(3):
        assert leaf._sizing_minted_run(str(tmp_path), ONE) is False
        assert leaf._sizing_minted_run(str(tmp_path), TWO) is False
    assert len(reads) == 20


def test_a_run_that_arrives_later_without_the_index_is_found(tmp_path):
    _run(tmp_path, "ask-20261220T000000-cccccc", "state/sizings/other.yaml")
    assert leaf._sizing_minted_run(str(tmp_path), ONE) is False
    _run(tmp_path, "ask-20261220T000001-dddddd", ONE.replace("/", "\\"))
    assert leaf._sizing_minted_run(str(tmp_path), ONE) is True
    assert leaf._sizing_run_names(str(tmp_path), ONE) == ["ask-20261220T000001-dddddd"]


def test_a_record_that_names_nothing_yet_is_read_again(tmp_path):
    name = "ask-20261220T000000-cccccc"
    (tmp_path / RECORD_DIR_ROOT / name).mkdir(parents=True)
    assert leaf._sizing_minted_run(str(tmp_path), ONE) is False
    _run(tmp_path, name, ONE)
    assert leaf._sizing_minted_run(str(tmp_path), ONE) is True


def test_a_run_rebound_after_being_read_counts_for_its_new_sizing_only(tmp_path):
    name = "ask-20261220T000000-cccccc"
    folder = _run(tmp_path, name, ONE)
    assert leaf._sizing_minted_run(str(tmp_path), ONE) is True
    _run(tmp_path, name, TWO)
    halted_run.track_run_binding(folder, TWO, was=ONE)
    halted_run.flush_deferred(5)
    assert leaf._sizing_run_names(str(tmp_path), TWO) == [name]
    assert leaf._sizing_run_names(str(tmp_path), ONE) == []


def test_an_index_entry_alone_is_not_a_run(tmp_path):
    name = "ask-20261220T000000-cccccc"
    folder = _run(tmp_path, name, ONE)
    halted_run.track_run_binding(folder, ONE)
    halted_run.flush_deferred(5)
    assert halted_run.indexed_run_names(tmp_path, ONE) == [name]
    assert leaf._sizing_run_names(str(tmp_path), ONE) == [name]
    (folder / "run.json").unlink()
    assert leaf._sizing_run_names(str(tmp_path), ONE) == []


@pytest.mark.parametrize("base", [RECORD_DIR_ROOT, "scratch/warp"])
def test_a_research_submission_counts_and_is_read_once_for_others(tmp_path, reads, base):
    _run(tmp_path, "pipeline-research-1", TWO, base=base, filename="submission.json")
    assert leaf._sizing_minted_run(str(tmp_path), ONE) is False
    assert leaf._sizing_minted_run(str(tmp_path), ONE) is False
    assert reads == ["pipeline-research-1"]
    assert leaf._sizing_minted_run(str(tmp_path), TWO) is True


def test_a_sizing_is_parsed_once_per_text_and_callers_cannot_change_it(tmp_path, monkeypatch):
    import yaml

    parses = []
    real = yaml.safe_load
    monkeypatch.setattr(yaml, "safe_load", lambda text: parses.append(1) or real(text))
    (tmp_path / "s.yaml").write_text("route: plan\ndetents: [a]\n", encoding="utf-8")
    first = sizing_hook._load_sizing_object(str(tmp_path), "s.yaml")
    first["detents"].append("b")
    assert sizing_hook._load_sizing_object(str(tmp_path), "s.yaml") == {"route": "plan", "detents": ["a"]}
    assert len(parses) == 1
    (tmp_path / "s.yaml").write_text("route: spec\ndetents: [a]\n", encoding="utf-8")
    assert sizing_hook._load_sizing_object(str(tmp_path), "s.yaml")["route"] == "spec"
    (tmp_path / "s.yaml").write_text("[unclosed", encoding="utf-8")
    assert sizing_hook._load_sizing_object(str(tmp_path), "s.yaml") is None
