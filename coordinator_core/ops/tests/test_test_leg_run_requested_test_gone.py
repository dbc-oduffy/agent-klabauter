"""A requested test id that no longer exists in the tree is named red by a real leg: pytest folds `T::gone T` into
`T` and answers green, so a removed or renamed red test would otherwise read as fixed."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

T = "pkg/tests/test_mod.py"
OTHER = "pkg/tests/test_other.py"
RUN = "run-requested-gone"
BODY = '''import pytest


def test_kept():
    assert True


@pytest.mark.parametrize("n", [1, 2])
def test_many(n):
    assert n


class TestGroup:
    def test_inner(self):
        assert True


@pytest.mark.skip(reason="not here")
def test_skipped():
    assert False
'''


def _put(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    root.mkdir()
    git_setup.run(["git", "-C", str(root), "init", "-q"], check=True, capture_output=True,
                   **no_console_creationflags())
    _put(root, "pytest.ini", "[pytest]\n")
    _put(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _put(root, T, BODY)
    _put(root, OTHER, "def test_other():\n    assert True\n")
    git_setup.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True, **no_console_creationflags())
    git_setup.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one"],
                   check=True, capture_output=True, **no_console_creationflags())
    return root


def _leg(root: Path, *targets: str, flags=()) -> dict:
    out = root.parent / "verdict.json"
    tlr.main(["--repo-root", str(root), *flags, "--out", str(out), "--", *targets])
    return json.loads(out.read_text(encoding="utf-8"))


def _names(result: dict, node: str) -> bool:
    return node in result["failing"] and f"ERROR: not found: {node}" in [
        d["message"] for d in result["failing_detail"] if d["node_id"] == node]


@pytest.mark.parametrize("order", [(f"{T}::test_gone", T), (T, f"{T}::test_gone"), (f"{T}::test_gone", OTHER, T)])
def test_a_removed_test_requested_beside_its_file_fails_by_name(repo, order):
    result = _leg(repo, *order)

    assert _names(result, f"{T}::test_gone")
    assert (result["status_after"], result["status"]) == ("fail", "fail")
    assert result["failing"] == [f"{T}::test_gone"] and result["tests_run"] >= 4


@pytest.mark.parametrize("name", ["test_kept", "test_many", "test_many[1]", "TestGroup", "TestGroup::test_inner",
                                  "test_skipped", "test_many[1"])
def test_an_id_that_still_names_a_test_is_not_missing(repo, name):
    result = _leg(repo, f"{T}::{name}", T)

    assert result["status_after"] == "pass" and result["failing"] == []
    assert tlr.NOT_FOUND_KEY not in result


def test_a_removed_parameter_case_fails_by_name(repo):
    assert _leg(repo, f"{T}::test_many[3]", T)["failing"] == [f"{T}::test_many[3]"]


@pytest.mark.parametrize("beside", [(), (f"{T}::test_kept",), (OTHER,)])
def test_an_id_pytest_refuses_is_the_only_one_named(repo, beside):
    result = _leg(repo, f"{T}::test_gone", *beside)

    assert _names(result, f"{T}::test_gone")
    assert result["status_after"] == "fail" and result["failing"] == [f"{T}::test_gone"]


def test_an_id_the_leg_reselects_past_is_still_named(repo):
    record = repo / "state" / "warp" / RUN
    record.mkdir(parents=True)
    (record / "manifest.json").write_text(json.dumps({"declared_test_targets": [OTHER]}), encoding="utf-8")
    result = _leg(repo, f"{T}::test_gone", flags=("--run-id", RUN))

    assert result[tlr.RESELECTED_KEY] == [OTHER] and result["tests_run"] == 1
    assert _names(result, f"{T}::test_gone") and result["status_after"] == "fail"


@pytest.mark.parametrize("flags", [(), ("--run-id", RUN)])
def test_an_id_whose_whole_file_is_gone_fails_by_name(repo, flags):
    if flags:
        record = repo / "state" / "warp" / RUN
        record.mkdir(parents=True)
        (record / "manifest.json").write_text("{}", encoding="utf-8")
    (repo / T).unlink()
    result = _leg(repo, f"{T}::test_kept", OTHER, flags=flags)

    assert _names(result, f"{T}::test_kept") and result["status_after"] == "fail"


@pytest.mark.parametrize("body,status", [
    ('import pytest\npytest.skip("whole file", allow_module_level=True)\n', "pass"),
    ("import module_that_is_not_there\n", "fail"),
])
def test_a_file_pytest_could_not_read_names_none_of_its_ids_missing(repo, body, status):
    _put(repo, T, body)
    result = _leg(repo, f"{T}::test_kept", T, OTHER)

    assert tlr.NOT_FOUND_KEY not in result and f"{T}::test_kept" not in result["failing"]
    assert result["status_after"] == status


def test_a_test_a_conftest_drops_is_not_missing(repo):
    _put(repo, "pkg/tests/conftest.py",
         "def pytest_collection_modifyitems(items):\n    items[:] = [i for i in items if i.name != 'test_kept']\n")
    result = _leg(repo, f"{T}::test_kept", T)

    assert result["status_after"] == "pass" and tlr.NOT_FOUND_KEY not in result


def test_an_id_under_a_subproject_rootdir_keeps_its_repo_path(repo):
    _put(repo, "sub/pytest.ini", "[pytest]\n")
    _put(repo, "sub/tests/test_s.py", "def test_s():\n    assert True\n")
    result = _leg(repo, "sub/tests/test_s.py::test_gone", "sub/tests/test_s.py", OTHER)

    assert result["failing"] == ["sub/tests/test_s.py::test_gone"]


@pytest.fixture
def measured(repo):
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
                         **no_console_creationflags()).stdout.strip()
    record = repo / "state" / "warp" / RUN
    record.mkdir(parents=True)
    (record / "manifest.json").write_text("{}", encoding="utf-8")
    (record / "measured-rev.json").write_text(json.dumps({"sha": sha, "removed": []}), encoding="utf-8")
    return ("--measured", "--run-id", RUN)


def test_the_measured_leg_records_a_missing_plan_target_without_failing(repo, measured):
    result = _leg(repo, f"{T}::test_gone", T, flags=measured)

    assert result[tlr.NOT_FOUND_KEY] == [f"{T}::test_gone"]
    assert result["status_after"] == "pass" and result["failing"] == []


def test_a_stored_measured_verdict_replayed_to_a_later_leg_names_the_missing_id(repo, measured, monkeypatch):
    from coordinator_core.ops.dispatch_emit import test_result_reuse

    held = {"status": "pass", "status_after": "pass", "failing": [], "failing_detail": [], "tests_run": 4,
            "over_budget": False, tlr.NOT_FOUND_KEY: [f"{T}::test_gone"]}
    monkeypatch.setattr(test_result_reuse, "lookup", lambda *a, **k: dict(held))

    assert _leg(repo, f"{T}::test_gone", T, flags=measured)["status_after"] == "pass"
    assert _names(_leg(repo, f"{T}::test_gone", T, flags=measured[1:]), f"{T}::test_gone")


def test_a_new_uncommitted_test_is_not_missing(repo):
    new = "pkg/tests/test_new.py"
    _put(repo, new, "def test_fresh():\n    assert True\n")
    _put(repo, T, BODY + "\n\ndef test_added():\n    assert True\n")
    result = _leg(repo, f"{new}::test_fresh", new, f"{T}::test_added", T)

    assert result["status_after"] == "pass" and tlr.NOT_FOUND_KEY not in result


def test_a_file_only_the_tested_tree_lacks_is_not_called_gone(repo):
    gone, held = "pkg/tests/test_never.py::test_x", f"{T}::test_kept"

    assert tlr._requested_gone({"missing_targets": [gone, held]}, repo) == [gone]


def test_a_leg_with_parallel_workers_says_the_ids_were_not_checked(repo):
    pytest.importorskip("xdist")
    _put(repo, "pytest.ini", "[pytest]\naddopts = -n 1\n")
    result = _leg(repo, f"{T}::test_gone", T)

    assert result[tlr.NOT_FOUND_UNCHECKED_KEY] == [f"{T}::test_gone"]
    assert tlr.NOT_FOUND_KEY not in result and result["tests_run"] >= 4


def test_an_ordinary_leg_carries_no_unchecked_key(repo):
    assert tlr.NOT_FOUND_UNCHECKED_KEY not in _leg(repo, f"{T}::test_kept", T)
