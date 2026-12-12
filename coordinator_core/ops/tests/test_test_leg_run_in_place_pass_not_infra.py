"""A red that fails only in the exported mirror and passes on the live tree is reported passed (never leg_infra_fault); a red that fails in place, or whose pass in place foreign dirt voids, stays a failing test.

Run: python -m pytest coordinator_core/ops/tests/test_test_leg_run_in_place_pass_not_infra.py -q
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.win_portability import no_console_creationflags

RUN = "runInPlacePass"
OWNED = "pkg/tests/test_owned.py"
DATA = "pkg/tests/data.txt"
NODE = f"{OWNED}::test_reads_data"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True, text=True, **no_console_creationflags())


def _put(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def run_repo(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pytest.ini", "[pytest]\n")
    _put(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _put(root, "pkg/__init__.py", "")
    _put(root, "pkg/tests/__init__.py", "")
    _put(root, "pkg/tests/test_seed.py", "def test_seed():\n    assert True\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.chdir(root)
    return root


def _declare(root: Path, *paths: str) -> None:
    _put(root, f"state/warp/{RUN}/manifest.json", json.dumps({"doc_writes": list(paths)}))


def _leg(root: Path, out: Path) -> dict:
    tlr.main(["--repo-root", str(root), "--run-id", RUN, "--out", str(out), "--", OWNED])
    return json.loads(out.read_text(encoding="utf-8"))


def _data_missing_from_mirror(monkeypatch) -> None:
    real = cov._prepare

    def prepare(root, mroot, sha, leg, overlay=(), closure=None, overrides=None):
        dest = real(root, mroot, sha, leg, overlay, closure, overrides)
        (Path(dest) / DATA).unlink(missing_ok=True)
        return dest

    monkeypatch.setattr(cov, "_prepare", prepare)


def _reads_data(expected: str) -> str:
    return ("from pathlib import Path\n\n\ndef test_reads_data():\n"
            f"    assert (Path(__file__).parent / 'data.txt').read_text() == {expected!r}\n")


def test_a_run_written_data_file_missing_from_the_mirror_passes_in_place_and_the_leg_passes(
        run_repo, tmp_path, monkeypatch):
    root = run_repo
    _put(root, DATA, "x")
    _put(root, OWNED, _reads_data("x"))
    _declare(root, OWNED, DATA)
    _data_missing_from_mirror(monkeypatch)

    receipt = _leg(root, tmp_path / "o.json")

    assert receipt["mirror_disagreed"] == [NODE], receipt
    assert NODE not in receipt["failing"] and not receipt["failing_detail"], receipt
    assert "leg_infra_fault" not in receipt, receipt
    assert receipt["status"] == "pass" and receipt["status_after"] == "pass", receipt
    assert receipt.get("leg_type") != "test_infra", receipt


def test_a_red_that_fails_in_place_too_still_reports_failing(run_repo, tmp_path, monkeypatch):
    root = run_repo
    _put(root, DATA, "y")
    _put(root, OWNED, _reads_data("x"))
    _declare(root, OWNED, DATA)
    _data_missing_from_mirror(monkeypatch)

    receipt = _leg(root, tmp_path / "o.json")

    assert NODE in receipt["failing"], receipt
    assert "mirror_disagreed" not in receipt and "leg_infra_fault" not in receipt, receipt
    assert receipt["status_after"] == "fail", receipt


def _red_result() -> dict:
    return {"failing": [NODE], "failing_detail": [{"node_id": NODE, "message": "boom"}], "passed_alone": [],
            "own_tree": {"overlaid": [OWNED]}, "status_after": "fail"}


def _rerun(monkeypatch, failing: list[str]) -> None:
    monkeypatch.setattr(tlr, "_run_once", lambda *a, **k: {"tests_run": 1, "pytest_exit_code": 0 if not failing else 1,
                                                          "failing": failing, "over_budget": False})


def test_a_pass_in_place_under_foreign_dirt_proves_nothing_and_the_red_stays(tmp_path, monkeypatch):
    monkeypatch.setattr(tlr, "_foreign_dirt_reaches", lambda *a, **k: True)
    _rerun(monkeypatch, [])
    result = _red_result()

    tlr._recheck_in_place(result, tmp_path, RUN, RUN, 60.0)

    assert result["failing"] == [NODE] and result["status_after"] == "fail"
    assert "mirror_disagreed" not in result and "leg_infra_fault" not in result


def test_a_pass_in_place_without_foreign_dirt_clears_the_red_into_a_note(tmp_path, monkeypatch):
    monkeypatch.setattr(tlr, "_foreign_dirt_reaches", lambda *a, **k: False)
    _rerun(monkeypatch, [])
    result = _red_result()

    tlr._recheck_in_place(result, tmp_path, RUN, RUN, 60.0)

    assert result["failing"] == [] and result["failing_detail"] == []
    assert result["mirror_disagreed"] == [NODE] and result["status_after"] == "pass"
    assert "leg_infra_fault" not in result
