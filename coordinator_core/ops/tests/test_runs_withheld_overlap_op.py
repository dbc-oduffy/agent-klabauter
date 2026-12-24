"""
coordinator_core.ops.tests.test_runs_withheld_overlap_op -- tests for "runs.withheld_overlap":
registration quad, holders from the halted index and kept.json, dirty from one git status spawn.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.testing import git_setup
from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed
from coordinator_core.git import run as git_run
from coordinator_core.op_scopes import OP_KEY_SCOPE
from coordinator_core.ops import _registry_map
from coordinator_core.ops import runs_withheld_overlap as op
from coordinator_core.ops.dispatch_emit import halted_withheld_index


pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    for name in ("a.py", "b.py", "c.py"):
        (tmp_path / name).write_text("x\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    return tmp_path


def _kept(root: Path, run_id: str, rel: str) -> None:
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True)
    (d / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {rel: "ab" * 20}}}}))


def _rundir(root: Path, run_id: str) -> Path:
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_registration_quad() -> None:
    key = "runs.withheld_overlap"
    assert ipc._REGISTRY.get(key) is not None
    assert _registry_map.OP_MODULE_MAP[key] == "coordinator_core.ops.runs_withheld_overlap"
    assert OP_KEY_SCOPE[key] == "show_top"
    assert OP_CLASSIFICATION[key] is OpClass.COMPUTE_ONLY


def test_invalid_params() -> None:
    assert "error" in op._runs_withheld_overlap({})
    assert "error" in op._runs_withheld_overlap({"repo": "rel"})
    assert "error" in op._runs_withheld_overlap({"repo": str(Path.cwd().anchor)})


def test_clean_one_spawn(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    real = git_run.run_git
    monkeypatch.setattr(git_run, "run_git", lambda *a, **k: calls.append(a[0]) or real(*a, **k))
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py"]})
    assert out == {"overlaps": [], "clean": True}
    assert len(calls) == 1 and "status" in calls[0] and "-z" in calls[0]


def test_withheld_and_kept_holders_and_dirty(repo: Path) -> None:
    halted_withheld_index.add_run(repo, "run-halted", ["a.py"])
    _kept(repo, "run-halted", "a.py")
    halted_withheld_index.add_run(repo, "run-other", ["b.py"])
    _rundir(repo, "run-other")
    (repo / "c.py").write_text("dirty\n")
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py", "c.py"]})
    assert out["clean"] is False
    assert out["overlaps"] == [
        {"path": "a.py", "holder": "run-halted", "state": "kept"},
        {"path": "a.py", "holder": "run-halted", "state": "withheld"},
        {"path": "b.py", "holder": "run-other", "state": "withheld"},
        {"path": "c.py", "holder": "unattributed", "state": "dirty"},
    ]


def test_run_id_uses_manifest_writes_and_excludes_self(repo: Path) -> None:
    halted_withheld_index.add_run(repo, "run-peer", ["a.py"])
    _rundir(repo, "run-peer")
    halted_withheld_index.add_run(repo, "run-self", ["b.py"])
    d = repo / "state" / "warp" / "run-self"
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": ["a.py", "b.py"]}]}))
    out = op._runs_withheld_overlap({"repo": str(repo), "run_id": "run-self"})
    assert out["overlaps"] == [{"path": "a.py", "holder": "run-peer", "state": "withheld"}]


@pytest.mark.spawns_process
def test_clean_one_spawn_attributed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _count_spawns_attributed(monkeypatch) as spawns:
        out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py"]})
    assert out["clean"] is True
    assert len(spawns) == 1
    assert spawns[0].origin == "run_git"
    with _count_spawns_attributed(monkeypatch) as none:
        op._runs_withheld_overlap({"repo": str(repo), "paths": []})
    assert none == []


def test_halted_run_whose_halt_commit_failed_keeps_its_declared_paths(repo: Path) -> None:
    # Declared footprint recorded, nothing withheld: the halt-commit never landed its withheld paths.
    halted_withheld_index.record_declared(repo, "run-halted", ["a.py", "c.py"])
    _rundir(repo, "run-halted")
    (repo / "c.py").write_text("dirty\n")
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "c.py"]})
    assert out["overlaps"] == [
        {"path": "a.py", "holder": "run-halted", "state": "declared"},
        {"path": "c.py", "holder": "run-halted", "state": "declared"},
    ]


def test_closed_run_holds_nothing(repo: Path) -> None:
    # A closed run is terminal and no op can release its index entry: e6ed7b's declared paths blocked a28592 on the Mini.
    halted_withheld_index.add_run(repo, "run-closed", ["a.py"])
    halted_withheld_index.record_declared(repo, "run-closed", ["a.py", "b.py"])
    _kept(repo, "run-closed", "a.py")
    (repo / "state" / "warp" / "run-closed" / "halted.json").write_text(
        json.dumps({"status": "closed", "closed": {"reason": "t", "at": "t"}})
    )
    halted_withheld_index.add_run(repo, "run-halted", ["b.py"])
    _rundir(repo, "run-halted")
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py"]})
    assert out["overlaps"] == [{"path": "b.py", "holder": "run-halted", "state": "withheld"}]


def test_superseded_run_holds_nothing(repo: Path) -> None:
    # A halt marker reading superseded releases the run's claims, whatever the evidence kind.
    halted_withheld_index.add_run(repo, "run-sup", ["a.py"])
    halted_withheld_index.record_declared(repo, "run-sup", ["a.py", "b.py"])
    _kept(repo, "run-sup", "a.py")
    (repo / "state" / "warp" / "run-sup" / "halted.json").write_text(
        json.dumps({"status": "superseded", "superseded_evidence": {"kind": "superseded-by-refire"}})
    )
    halted_withheld_index.add_run(repo, "run-halted", ["b.py"])
    _rundir(repo, "run-halted")
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py"]})
    assert out["overlaps"] == [{"path": "b.py", "holder": "run-halted", "state": "withheld"}]


def test_indexed_run_with_no_record_dir_holds_nothing(repo: Path) -> None:
    # Indexed but the run directory is gone: nothing is held.
    halted_withheld_index.add_run(repo, "run-gone", ["a.py"])
    halted_withheld_index.record_declared(repo, "run-gone", ["a.py", "b.py"])
    assert not (repo / "state" / "warp" / "run-gone").exists()
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py"]})
    assert out == {"overlaps": [], "clean": True}


def test_superseded_run_with_empty_kept_and_no_prints_holds_nothing(repo: Path) -> None:
    # Chunks unexecuted, kept empty, no withheld prints, only a declared footprint.
    halted_withheld_index.record_declared(repo, "run-sup3", ["a.py", "b.py"])
    d = _rundir(repo, "run-sup3")
    (d / "kept.json").write_text(json.dumps({"chunks": {}}))
    (d / "halted.json").write_text(json.dumps({"status": "superseded"}))
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py"]})
    assert out == {"overlaps": [], "clean": True}


def test_superseded_run_is_not_a_holder_while_a_halted_peer_still_is(repo: Path) -> None:
    # Both sides: the superseded run drops out, the same-shape unsuperseded run keeps holding.
    for rid, status in (("run-sup4", "superseded"), ("run-live4", "halted")):
        halted_withheld_index.add_run(repo, rid, ["a.py"])
        _kept(repo, rid, "a.py")
        (repo / "state" / "warp" / rid / "halted.json").write_text(json.dumps({"status": status}))
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py"]})
    assert {r["holder"] for r in out["overlaps"]} == {"run-live4"}


def test_superseded_run_with_other_evidence_kind_holds_nothing(repo: Path) -> None:
    # Superseded with a different evidence kind still withholds nothing.
    halted_withheld_index.add_run(repo, "run-sup2", ["a.py"])
    _kept(repo, "run-sup2", "a.py")
    (repo / "state" / "warp" / "run-sup2" / "halted.json").write_text(
        json.dumps({"status": "superseded", "superseded_evidence": {"kind": "landed-elsewhere"}})
    )
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py"]})
    assert out == {"overlaps": [], "clean": True}


def _supersede(root: Path, run_id: str) -> None:
    (root / "state" / "warp" / run_id / "halted.json").write_text(
        json.dumps({"status": "superseded", "superseded_evidence": {"kind": "superseded-by-refire"}})
    )


def test_superseded_halted_run_with_kept_entries_lists_no_kept_row(repo: Path) -> None:
    # f0816e shape: superseded marker, kept blobs recorded in several chunks.
    halted_withheld_index.record_declared(repo, "run-f0816e", ["a.py", "b.py"])
    d = _rundir(repo, "run-f0816e")
    (d / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {"a.py": "ab" * 20}}, "C2": {"paths": {"b.py": "cd" * 20}}}})
    )
    _supersede(repo, "run-f0816e")
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py"]})
    assert out == {"overlaps": [], "clean": True}
    # other side: the same record unsuperseded still reports kept rows.
    (d / "halted.json").write_text(json.dumps({"status": "halted"}))
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py"]})
    assert {(r["path"], r["state"]) for r in out["overlaps"]} == {
        ("a.py", "kept"), ("b.py", "kept"), ("a.py", "declared"), ("b.py", "declared"),
    }


def test_superseded_run_with_matching_withheld_prints_and_kept_is_not_reported(repo: Path) -> None:
    # 4c63e6 shape: withheld prints and kept both match the queried footprint; marker says superseded.
    halted_withheld_index.add_run(repo, "run-4c63e6", ["a.py", "b.py"])
    halted_withheld_index.record_declared(repo, "run-4c63e6", ["a.py", "b.py", "c.py"])
    _kept(repo, "run-4c63e6", "a.py")
    _supersede(repo, "run-4c63e6")
    out = op._runs_withheld_overlap({"repo": str(repo), "paths": ["a.py", "b.py"]})
    assert out == {"overlaps": [], "clean": True}
    me = _rundir(repo, "run-ca1484")
    (me / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": ["a.py", "b.py"]}]}))
    out = op._runs_withheld_overlap({"repo": str(repo), "run_id": "run-ca1484"})
    assert out == {"overlaps": [], "clean": True}


def test_superseded_run_with_empty_kept_and_no_prints_is_not_reported_for_a_run_footprint(repo: Path) -> None:
    # 478d1a shape queried the way ca1484 queries: by run_id, footprint from its manifest.
    halted_withheld_index.record_declared(repo, "run-478d1a", ["a.py", "b.py"])
    d = _rundir(repo, "run-478d1a")
    (d / "kept.json").write_text(json.dumps({"chunks": {}}))
    _supersede(repo, "run-478d1a")
    me = _rundir(repo, "run-ca1484")
    (me / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": ["a.py", "b.py"]}]}))
    out = op._runs_withheld_overlap({"repo": str(repo), "run_id": "run-ca1484"})
    assert out == {"overlaps": [], "clean": True}


def _stale_leg(root: Path, run_id: str, rel: str, source: str = "def test_a():\n    pass\n") -> None:
    import os
    from datetime import datetime, timedelta, timezone

    from coordinator_core.ops.dispatch_emit import landing_integrity
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    src = root / rel
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(source, encoding="utf-8")
    when = (datetime.now(timezone.utc) - timedelta(minutes=5)).timestamp()
    os.utime(src, (when, when))
    leg = measured_rev_record_path(root, run_id).parent / landing_integrity.TEST_LEG_RECORD
    leg.parent.mkdir(parents=True, exist_ok=True)
    leg.write_text(json.dumps({"status_after": "pass", "tests_run": 3, "failing": [],
                               "measured_at": "2026-11-20T12:00:00+00:00"}), encoding="utf-8")


def _tier_empty_then_named(calls: list):
    green = {"status_after": "pass", "status": "pass", "tests_run": 4, "failing": [], "over_budget": False}

    def run(targets, **kwargs):
        calls.append((targets, kwargs))
        if kwargs.get("touched"):
            return {**green, "tests_run": 0, "zero_run_cause": "empty-selection"}
        return dict(green)
    return run


@pytest.fixture
def rerun_repo(repo: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    system_temp = tmp_path_factory.mktemp("r")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(system_temp))
    return repo


def test_stale_rerun_of_this_cadence_test_file_runs_it_by_name(rerun_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timezone

    from coordinator_core.ops import test_leg_run
    from coordinator_core.ops.dispatch_emit import ledger_stale_rerun
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import (
        STALE_RERUN_RECORD_NAME,
        STALE_TESTS_REASON,
        stale_tests_refusal,
    )

    repo = rerun_repo
    rel = "test_cadence.py"
    source = "import pytest\n\npytestmark = pytest.mark.cadence\n\ndef test_a():\n    pass\n"
    (repo / "pytest.ini").write_text("[pytest]\nmarkers = cadence: cadence tests\n", encoding="utf-8")
    (repo / rel).write_text(source, encoding="utf-8")
    _git(repo, "add", "pytest.ini", rel)
    _git(repo, "commit", "-qm", "cadence fixture")
    run_id = "run-x1"
    run_dir = _rundir(repo, run_id)
    (run_dir / "manifest.json").write_text(json.dumps({"review_declared_paths": [rel]}), encoding="utf-8")
    _stale_leg(repo, run_id, rel, source + "\ndef test_after_edit():\n    pass\n")
    assert stale_tests_refusal(repo, [rel], {}, run_id).startswith(STALE_TESTS_REASON)
    calls: list = []
    run_once = test_leg_run._run_once

    def observe(targets, **kwargs):
        result = run_once(targets, **kwargs)
        calls.append((targets, kwargs, result))
        return result

    monkeypatch.setattr(test_leg_run, "_run_once", observe)
    out = ledger_stale_rerun.rerun_stale_tests(repo, run_dir, run_id, [rel])
    assert out["green"] is True and out["tests_run"] == 2, (out, calls)
    assert len(calls) == 1 and calls[0][0] == [] and calls[0][1]["touched"] == [rel], calls
    assert calls[0][2]["tests_run"] == 2
    record = json.loads((run_dir / STALE_RERUN_RECORD_NAME).read_text(encoding="utf-8"))
    assert "peer_edits" not in record
    edited_at = datetime.fromtimestamp((repo / rel).stat().st_mtime, tz=timezone.utc)
    assert datetime.fromisoformat(record["tests_ran_at"]) > edited_at
    assert stale_tests_refusal(repo, [rel], {}, run_id) is None


def test_named_rerun_does_not_count_a_green_made_by_a_peers_edit(rerun_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import test_leg_run
    from coordinator_core.ops.dispatch_emit import landing_integrity, ledger_stale_rerun
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import stale_tests_refusal

    repo = rerun_repo
    rel, run_id = "test_cadence.py", "run-x1"
    peer = repo / "peer_dependency.py"
    peer.write_text("enabled = False\n", encoding="utf-8")
    _git(repo, "add", peer.name)
    _git(repo, "commit", "-qm", "mirror dependency")
    run_dir = _rundir(repo, run_id)
    (run_dir / "manifest.json").write_text(json.dumps({"review_declared_paths": [rel]}), encoding="utf-8")
    _stale_leg(repo, run_id, rel, "from peer_dependency import enabled\n\nif enabled:\n    def test_a():\n        pass\n")
    before = landing_integrity.test_leg_record(repo, run_id)
    run_once = test_leg_run._run_once
    attempts = []

    def observe(targets, **kwargs):
        if kwargs.get("touched"):
            return {"tests_run": 0, "status_after": "pass"}
        result = run_once(targets, **kwargs)
        attempts.append((kwargs, result))
        return result

    monkeypatch.setattr(test_leg_run, "_run_once", observe)
    out = ledger_stale_rerun.rerun_stale_tests(repo, run_dir, run_id, [rel])
    assert test_leg_run._retry_in_place(attempts[0][1], (), False), attempts
    assert len(attempts) == 1 and "own_tree" in attempts[0][1], attempts
    assert out["green"] is False, (out, attempts)
    assert landing_integrity.test_leg_record(repo, run_id) == before
    assert not (run_dir / "stale-rerun-leg.json").exists()
    assert stale_tests_refusal(repo, [rel], {}, run_id)


def test_stale_rerun_with_zero_tests_and_no_test_file_stays_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import test_leg_run
    from coordinator_core.ops.dispatch_emit import ledger_stale_rerun

    _stale_leg(tmp_path, "run-x1", "pkg/mod.py")
    calls: list = []
    monkeypatch.setattr(test_leg_run, "run", _tier_empty_then_named(calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, "run-x1", ["pkg/mod.py"])
    assert out["green"] is False and len(calls) == 1
