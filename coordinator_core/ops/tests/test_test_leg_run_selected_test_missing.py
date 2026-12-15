"""test_leg_run prunes derived targets removed at the measured tree and reports a missing selected test as indeterminate."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

RUN = "run-sel-missing"
KEPT = "tests/test_kept.py"
GONE = "tests/test_gone.py"
GONE_TWO = "tests/test_gone_two.py"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / KEPT).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (root / GONE).write_text("def test_gone():\n    assert True\n", encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def _manifest(root: Path, declared) -> None:
    held = root / "state" / "warp" / RUN
    held.mkdir(parents=True)
    doc = {} if declared is None else {"declared_test_targets": list(declared)}
    (held / "manifest.json").write_text(json.dumps(doc), encoding="utf-8")


def _leg(root: Path, monkeypatch, targets, *, removed=(), run_id=RUN):
    ran: list[list[str]] = []

    def fake(handed, cwd, remaining):
        ran.append(list(handed))
        return 0, ["1 passed in 0.01s"]

    monkeypatch.setattr(tlr, "_pytest", fake)
    result = tlr.run(list(targets), base_sha=None, head_sha=None, base_export_out=None, budget_s=60.0,
                     cwd=str(root), run_id=run_id, removed=removed)
    return result, ran


def test_a_derived_target_removed_at_the_measured_rev_is_pruned_and_recorded(repo, monkeypatch):
    _manifest(repo, None)
    result, ran = _leg(repo, monkeypatch, [KEPT, GONE], removed=[GONE])
    assert ran == [[KEPT]]
    assert result["pruned_targets"] == [{"path": GONE, "reason": "removed-at-measured-rev"}]
    assert (result["status_after"], result["tests_run"]) == ("pass", 1)
    assert result.get("zero_run_cause") is None


def test_a_derived_target_absent_at_the_measured_tree_is_pruned_with_its_reason(repo, monkeypatch):
    _manifest(repo, [])
    result, ran = _leg(repo, monkeypatch, [KEPT, "tests/test_vanished.py"])
    assert ran == [[KEPT]]
    assert result["pruned_targets"] == [{"path": "tests/test_vanished.py", "reason": "absent-at-measured-tree"}]
    assert result["status_after"] == "pass"


def test_a_declared_target_that_is_missing_is_indeterminate_and_never_pruned_silently(repo, monkeypatch):
    _manifest(repo, [GONE])
    result, ran = _leg(repo, monkeypatch, [KEPT, GONE], removed=[GONE])
    assert ran == [[KEPT]]
    assert "pruned_targets" not in result
    assert result["status_after"] == "indeterminate"
    assert result["zero_run_cause"] == "overlay_incomplete"
    assert f"undeclared run write: {GONE}" in [d["message"] for d in result["failing_detail"]]
    assert result["status"] != "pass"


def test_cli_names_an_undeclared_selected_node_id_when_no_test_can_run(repo, monkeypatch, capsys):
    _manifest(repo, [r".\tests\test_gone_two.py::test_missing"])
    (repo / ".git").mkdir()
    monkeypatch.setattr(tlr, "_own_tree", lambda *a, **k: str(repo))
    monkeypatch.setattr(tlr, "_pytest", lambda *a, **k: pytest.fail("missing target reached pytest"))
    out = repo / "verdict.json"

    tlr.main(["--repo-root", str(repo), "--run-id", RUN, "--out", str(out), "--", GONE_TWO])

    result = json.loads(out.read_bytes())
    assert json.loads(capsys.readouterr().out)["summary"] == result["summary"]
    assert result["zero_run_cause"] == "overlay_incomplete"
    assert result["tests_run"] == result["tests_failed"] == 0
    assert result["summary"] == f"undeclared run write: {GONE_TWO}"


def test_a_declared_target_a_row_writes_stays_selected_test_missing(repo, monkeypatch):
    held = repo / "state" / "warp" / RUN
    held.mkdir(parents=True)
    (held / "manifest.json").write_text(json.dumps({
        "declared_test_targets": [GONE],
        "rows": [{"id": "C0", "writes": [GONE]}],
    }), encoding="utf-8")
    result, _ran = _leg(repo, monkeypatch, [KEPT, GONE], removed=[GONE])
    messages = [d["message"] for d in result["failing_detail"]]
    assert f"selected-test-missing: {GONE}" in messages
    assert not any(m.startswith("undeclared run write") for m in messages)


def test_a_selection_pruned_to_nothing_is_indeterminate_and_spawns_no_pytest(repo, monkeypatch):
    _manifest(repo, None)
    result, ran = _leg(repo, monkeypatch, [GONE, GONE_TWO], removed=[GONE])
    assert ran == []
    assert result["status_after"] == "indeterminate" and result["tests_run"] == 0
    assert result["zero_run_cause"] == ltt.ZERO_RUN_SELECTED_TEST_MISSING
    assert {d["path"] for d in result["pruned_targets"]} == {GONE, GONE_TWO}
    messages = [d["message"] for d in result["failing_detail"]]
    assert f"selected-test-missing: {GONE}" in messages and f"selected-test-missing: {GONE_TWO}" in messages


def test_without_a_run_id_an_absent_target_keeps_the_missing_target_failure(repo, monkeypatch):
    result, ran = _leg(repo, monkeypatch, [GONE_TWO], run_id=None)
    assert ran == []
    assert result["status_after"] == "fail" and result["zero_run_cause"] == ltt.ZERO_RUN_MISSING_TARGET
    assert "pruned_targets" not in result


def test_no_target_is_dropped_when_every_selected_test_exists(repo, monkeypatch):
    _manifest(repo, [KEPT])
    result, ran = _leg(repo, monkeypatch, [KEPT, GONE])
    assert ran == [[KEPT, GONE]]
    assert "pruned_targets" not in result and result["status_after"] == "pass"


def test_main_hands_the_measured_record_removed_list_to_the_run(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(tlr, "run", lambda *_a, **k: seen.update(k) or {
        "status": "pass", "status_after": "pass", "tests_run": 1, "over_budget": False})
    sha = "a" * 40
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    record = root / "state" / "warp" / RUN
    record.mkdir(parents=True)
    (record / "measured-rev.json").write_text(json.dumps({"sha": sha, "removed": [GONE]}), encoding="utf-8")
    tlr.main(["--repo-root", str(root), "--measured", "--run-id", RUN, "--out", str(tmp_path / "o.json"), "--", KEPT])
    assert seen["removed"] == [GONE]
