"""A touched leg whose mirror collection ends `import-error` reruns in place and keeps the import error text."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

NO_MODULE = "E   ModuleNotFoundError: No module named 'sibling_added'"


def _repo(tmp_path: Path, body: str) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "coordinator.local.md").write_text(
        f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")
    (repo / "tests" / "test_touched.py").write_text(body, encoding="utf-8")
    return repo


def _mirror_verdict(cause: str) -> dict:
    return {"status": "error", "status_after": "fail", "failing": [], "failing_detail": [], "tests_run": 0,
            ltt.ZERO_RUN_CAUSE_KEY: cause, "import_error_text": NO_MODULE, "new_red": [],
            "importer_targets": [], "targets_run": []}


def _run(repo: Path, monkeypatch, cause: str = ltt.ZERO_RUN_IMPORT_ERROR) -> dict:
    mirror_calls: list = []

    def fake_clone(*args, **kwargs):
        mirror_calls.append(args)
        return _mirror_verdict(cause)

    monkeypatch.setattr(tlr, "_clone_leg", fake_clone)
    out = tlr.run(["tests/test_touched.py"], base_sha=None, head_sha=None, base_export_out=None,
                  budget_s=120.0, cwd=str(repo), touched=["tests/test_touched.py"])
    out["_mirror_calls"] = len(mirror_calls)
    return out


def test_a_touched_import_error_reruns_in_place_and_keeps_the_text(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "def test_passes():\n    assert True\n")
    out = _run(repo, monkeypatch)
    assert out["_mirror_calls"] == 1
    assert out["tests_run"] > 0
    assert out["status_after"] == "pass"
    assert out[tlr.LEG_RETRIED_KEY] == {"first_cause": ltt.ZERO_RUN_IMPORT_ERROR, "in_place": True}
    assert out["import_error_text"] == NO_MODULE
    assert out["new_red"] == [] and out["importer_targets"] == []
    assert out["targets_run"] == ["tests/test_touched.py"]


def test_a_red_in_place_rerun_stays_red(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "def test_fails():\n    assert False\n")
    out = _run(repo, monkeypatch)
    assert out["status_after"] == "fail"
    assert out["new_red"] and out["new_red"] == out["failing"]


def test_an_in_place_rerun_that_also_collects_nothing_keeps_the_text(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "import not_a_real_module_xyz\n\ndef test_x():\n    pass\n")
    out = _run(repo, monkeypatch)
    assert out[tlr.LEG_RETRIED_KEY]["first_cause"] == ltt.ZERO_RUN_IMPORT_ERROR
    assert not out.get("tests_run")
    assert out["import_error_text"]


@pytest.mark.parametrize("cause", [ltt.ZERO_RUN_EMPTY, ltt.ZERO_RUN_COLLECTION, ltt.ZERO_RUN_PROCESS_ERROR])
def test_a_touched_leg_with_another_zero_run_cause_is_not_rerun(tmp_path, monkeypatch, cause):
    repo = _repo(tmp_path, "def test_passes():\n    assert True\n")
    out = _run(repo, monkeypatch, cause)
    assert tlr.LEG_RETRIED_KEY not in out
    assert out[ltt.ZERO_RUN_CAUSE_KEY] == cause


def test_a_touched_leg_with_a_real_red_is_not_rerun():
    verdict = {**_mirror_verdict(ltt.ZERO_RUN_IMPORT_ERROR), "failing": ["t::x"]}
    assert not tlr._retry_in_place(verdict, ["t.py"], False)
    assert tlr._retry_in_place(_mirror_verdict(ltt.ZERO_RUN_IMPORT_ERROR), ["t.py"], False)
    assert not tlr._retry_in_place(_mirror_verdict(ltt.ZERO_RUN_IMPORT_ERROR), ["t.py"], True)
