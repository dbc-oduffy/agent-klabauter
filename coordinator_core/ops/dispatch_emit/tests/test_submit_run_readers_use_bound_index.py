"""The readers that find a sizing's runs for a submit answer from `halted_run.bound_runs` and list `state/warp` zero times."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, halted_run as hr, requirements_ledger as rl, run_lineage, run_order
from coordinator_core.ops.dispatch_emit.ask_contract import BASE_REF_FILE, RECORD_DIR_ROOT, RUN_DIR_ROOT, run_base_ref

SIZING = "state/sizings/2026-11-18-target.yaml"
OTHER = "state/sizings/2026-11-18-other.yaml"
UNDATED = "state/sizings/undated.yaml"
WARP = f"warp-2026-11-18-target-20261120T010000-aaaaaa"
ASK = "ask-20261120T020000-bbbbbb"
FOREIGN = "ask-20261120T030000-cccccc"


def _run(root: Path, name: str, sizing: str, **extra: object) -> Path:
    d = root / RECORD_DIR_ROOT / name
    rl._write_run(d, {"sizing_rel": sizing, **extra})
    return d


def _fill(root: Path) -> None:
    for sizing in (SIZING, OTHER):
        hr.bound_runs(root, sizing)
        hr.earlier_runs(root, sizing, {"target", "bbbbbb"})
    hr.flush_deferred(5.0)


class _Listings:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.base, self.seen = root / RECORD_DIR_ROOT, []
        real_scandir, real_listdir, real_iterdir = os.scandir, os.listdir, Path.iterdir

        def hit(path: object) -> None:
            if isinstance(path, (str, os.PathLike)) and Path(path) == self.base:
                self.seen.append(str(path))

        monkeypatch.setattr(os, "scandir", lambda path=".", *a, **k: (hit(path), real_scandir(path, *a, **k))[1])
        monkeypatch.setattr(os, "listdir", lambda path=".", *a, **k: (hit(path), real_listdir(path, *a, **k))[1])
        monkeypatch.setattr(Path, "iterdir", lambda self: (hit(self), real_iterdir(self))[1])


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    for n in range(20):
        _run(tmp_path, f"ask-20261120T05{n:02d}00-{n:06x}", OTHER)
    _run(tmp_path, FOREIGN, OTHER)
    return tmp_path


def test_run_base_ref_answers_from_the_index(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = _run(repo, ASK, SIZING)
    (d / BASE_REF_FILE).write_text(json.dumps({"base_ref": "release"}), encoding="utf-8")
    _fill(repo)
    seen = _Listings(monkeypatch, repo)
    assert run_base_ref(repo, SIZING) == "release"
    assert run_base_ref(repo, OTHER) is None
    assert run_base_ref(repo, UNDATED) is None
    assert seen.seen == []


def test_read_entry_for_sizing_answers_from_the_index(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_order.record(_run(repo, WARP, SIZING), ["C1", "C2"], "t1")
    _fill(repo)
    seen = _Listings(monkeypatch, repo)
    assert run_order.read_entry_for_sizing(repo, "ask-20261121T000000-dddddd", SIZING) == (["C1", "C2"], "t1")
    assert run_order.read_entry_for_sizing(repo, "ask-20261121T000000-dddddd", OTHER) == ([], "")
    assert run_order.read_entry_for_sizing(repo, "ask-20261121T000000-dddddd", UNDATED) == ([], "")
    assert seen.seen == []


def test_newest_run_binding_answers_from_the_index_and_checks_scratch_by_exact_path(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(repo, ASK, SIZING)
    scratch_only = "warp-2026-11-18-target-20261125T010000-eeeeee"
    _run(repo, scratch_only, SIZING)
    (repo / RUN_DIR_ROOT / scratch_only).mkdir(parents=True)
    _fill(repo)
    seen = _Listings(monkeypatch, repo)
    assert ask_gate._newest_run_binding(repo, SIZING, None) == scratch_only
    assert ask_gate._newest_run_binding(repo, SIZING, scratch_only) == ASK
    assert ask_gate._newest_run_binding(repo, OTHER, FOREIGN) != FOREIGN
    assert seen.seen == []


def test_an_undated_sizing_keeps_its_scan(repo: Path) -> None:
    name = "warp-undated-20261120T010000-aaaaaa"
    (repo / RECORD_DIR_ROOT / name).mkdir(parents=True)
    assert ask_gate._newest_run_binding(repo, UNDATED, None) == name


def test_abandoned_successor_original_reads_the_earlier_sizing_index(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    held = _run(repo, WARP, SIZING)
    hr.write_halt_marker(held, halted="x", sizing_rel=SIZING)
    gone = _run(repo, "ask-20261121T010000-bbbbbb", OTHER, **{rl.EARLIER_SIZINGS_FIELD: [SIZING]})
    hr.write_halt_marker(gone, halted="abandoned", sizing_rel=OTHER)
    _fill(repo)
    assert gone.name in hr.earlier_runs(repo, SIZING, {"bbbbbb", "target"})
    assert gone.name not in hr.bound_runs(repo, SIZING)
    seen = _Listings(monkeypatch, repo)
    run_lineage.abandoned_successor_original(repo, SIZING)
    run_lineage.abandoned_successor_original(repo, OTHER)
    assert seen.seen == []
