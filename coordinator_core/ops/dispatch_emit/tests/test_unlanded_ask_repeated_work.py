"""The unlanded-ask tick does not repeat work whose inputs are unchanged, and acts on an input that changed."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, unlanded_ask

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-11/2026-11-30-thing-aaaaaa.yaml"


@pytest.fixture(autouse=True)
def fresh() -> None:
    unlanded_ask.reset()
    yield
    unlanded_ask.reset()


def _receipt(root: Path, stamp: str, sizing: str) -> None:
    base = root / ask_contract.RUN_DIR_ROOT
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"pipeline-research-{stamp}.workflow.mjs.emitted.json"
    path.write_text(json.dumps({"sizing": sizing}), encoding="utf-8")
    old = time.time() - 60
    os.utime(path, (old, old))
    os.utime(base, (old, old))


def test_each_receipt_is_read_once_across_every_sizing_asked_about(tmp_path: Path, monkeypatch) -> None:
    sizings = [f"state/sizings/2026-11/s{i}.yaml" for i in range(5)]
    for i, sizing in enumerate(sizings):
        _receipt(tmp_path, f"20261201T0000{i:02d}-aaaaaa", sizing)
    reads: list = []
    real = ask_contract._read_json_object
    monkeypatch.setattr(ask_contract, "_read_json_object", lambda p: reads.append(p) or real(p))
    found = [ask_contract._ask_research_run(tmp_path, "20261201T000000", s) for s in sizings * 3]
    assert found[:5] == [f"pipeline-research-20261201T0000{i:02d}-aaaaaa" for i in range(5)]
    assert len(reads) == 5


def test_a_research_run_stamped_before_the_ask_does_not_match(tmp_path: Path) -> None:
    _receipt(tmp_path, "20261201T000000-aaaaaa", SIZING)
    assert ask_contract._ask_research_run(tmp_path, "20261201T000001", SIZING) is None
    assert ask_contract._ask_research_run(tmp_path, "20261201T000000", SIZING) == "pipeline-research-20261201T000000-aaaaaa"


def test_a_receipt_that_appears_is_found_on_the_next_call(tmp_path: Path) -> None:
    _receipt(tmp_path, "20261201T000000-aaaaaa", "state/sizings/other.yaml")
    assert ask_contract._ask_research_run(tmp_path, "20261201T000000", SIZING) is None
    _receipt(tmp_path, "20261201T000100-bbbbbb", f"/abs/repo/{SIZING}")
    base = tmp_path / ask_contract.RUN_DIR_ROOT
    os.utime(base, (time.time() - 30, time.time() - 30))
    assert ask_contract._ask_research_run(tmp_path, "20261201T000000", SIZING) == "pipeline-research-20261201T000100-bbbbbb"


def test_a_receipt_written_this_second_is_not_trusted_until_it_settles(tmp_path: Path) -> None:
    base = tmp_path / ask_contract.RUN_DIR_ROOT
    base.mkdir(parents=True)
    path = base / "pipeline-research-20261201T000000-aaaaaa.workflow.mjs.emitted.json"
    path.write_text("", encoding="utf-8")
    assert ask_contract._ask_research_run(tmp_path, "20261201T000000", SIZING) is None
    path.write_text(json.dumps({"sizing": SIZING}), encoding="utf-8")
    assert ask_contract._ask_research_run(tmp_path, "20261201T000000", SIZING) == "pipeline-research-20261201T000000-aaaaaa"


def test_a_sizing_is_read_once_per_tick_and_afresh_on_the_next(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / SIZING).parent.mkdir(parents=True)
    (tmp_path / SIZING).write_text("status: routed\n", encoding="utf-8")
    reads: list = []
    real = unlanded_ask._read_sizing_info
    monkeypatch.setattr(unlanded_ask, "_read_sizing_info", lambda r, s: reads.append(s) or real(r, s))
    unlanded_ask._tick_open.append(True)
    try:
        assert [unlanded_ask._sizing_info(tmp_path, SIZING)["status"] for _ in range(4)] == ["routed"] * 4
    finally:
        unlanded_ask._tick_open.clear()
        unlanded_ask._sizing_tick.clear()
    assert len(reads) == 1
    (tmp_path / SIZING).write_text("status: shipped  # now\n", encoding="utf-8")
    assert unlanded_ask._sizing_info(tmp_path, SIZING)["status"] == "shipped"
    assert unlanded_ask._sizing_info(tmp_path, SIZING)["status"] == "shipped"
    assert len(reads) == 3


def test_grouping_is_kept_until_the_runs_change(tmp_path: Path) -> None:
    repo = unlanded_ask._Repo(tmp_path)
    repo.runs = {"ask-20261201T000000-aaaaaa": {"sz": SIZING}}
    repo.touch_runs()
    first = unlanded_ask._group(repo)
    assert unlanded_ask._group(repo) is first
    repo.runs["ask-20261202T000000-bbbbbb"] = {"sz": SIZING}
    repo.touch_runs()
    newest, earlier = unlanded_ask._group(repo)
    assert newest[SIZING] == "ask-20261202T000000-bbbbbb" and earlier[SIZING] == 1
