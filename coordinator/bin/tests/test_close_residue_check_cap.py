"""close-residue-check bounds its stdout JSON and names what it omitted."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.complete

_SCRIPT = Path(__file__).resolve().parents[1] / "close-residue-check.py"
_spec = importlib.util.spec_from_file_location("close_residue_check_under_test", _SCRIPT)
crc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = crc
_spec.loader.exec_module(crc)


def _git(repo: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def test_a_dirty_tree_over_the_cap_prints_the_cap_and_names_the_omitted_count(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    total = crc.STDOUT_LIST_CAP + 7
    for n in range(total):
        (repo / f"stray-{n:04d}.txt").write_text("x\n", encoding="utf-8")
    env = {**os.environ, "PATH": os.path.dirname(shutil.which("git"))}
    env.pop("CLAUDE_SESSION_ID", None)
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "--repo", str(repo), "--sole-em", "yes"],
        capture_output=True, text=True, env=env, encoding="utf-8",
    )
    assert proc.returncode == 1, proc.stderr
    verdict = json.loads(proc.stdout)
    assert len(verdict["residue"]) == crc.STDOUT_LIST_CAP
    assert len(verdict["dirty"]) == crc.STDOUT_LIST_CAP
    assert verdict["residue_omitted"] == 7
    assert verdict["dirty_omitted"] == 7
    Path(verdict["full_receipt_path"]).unlink()


def test_a_list_at_or_under_the_cap_is_untouched_and_names_no_omission() -> None:
    verdict = {"dirty": ["a", "b"], "residue": [], "groups": [{"paths": ["a"], "message": "m"}], "refuse": True}
    assert crc.bound_for_stdout(verdict) == verdict
    exact = {"dirty": [str(n) for n in range(crc.STDOUT_LIST_CAP)]}
    assert "dirty_omitted" not in crc.bound_for_stdout(exact)


def test_groups_and_group_paths_are_bounded_too() -> None:
    cap = 3
    verdict = {
        "groups": [{"paths": [str(n) for n in range(5)], "message": "m"}] + [{"paths": ["z"]}] * 4,
    }
    out = crc.bound_for_stdout(verdict, cap)
    assert len(out["groups"]) == cap
    assert out["groups_omitted"] == 2
    assert out["groups"][0]["paths"] == ["0", "1", "2"]
    assert out["groups"][0]["paths_omitted"] == 2
    assert len(verdict["groups"]) == 5 and len(verdict["groups"][0]["paths"]) == 5


def test_stdout_stays_under_the_byte_cap_and_names_a_full_receipt_holding_every_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    deep = repo / "coordinator_core" / "ops" / "dispatch_emit" / "tests" / "fixtures"
    deep.mkdir(parents=True)
    _git(repo, "init", "-q")
    total = crc.STDOUT_LIST_CAP + 7
    names = [f"test_a_long_realistic_fixture_name_for_close_residue_byte_cap_{n:04d}.txt" for n in range(total)]
    for name in names:
        (deep / name).write_text("x\n", encoding="utf-8")
    env = {**os.environ, "PATH": os.path.dirname(shutil.which("git"))}
    env.pop("CLAUDE_SESSION_ID", None)
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "--repo", str(repo), "--sole-em", "yes"],
        capture_output=True, text=True, env=env, encoding="utf-8",
    )
    assert proc.returncode == 1, proc.stderr
    assert len(proc.stdout.encode("utf-8")) <= crc.STDOUT_BYTE_CAP + 1  # + the trailing newline
    out = json.loads(proc.stdout)
    receipt = Path(out["full_receipt_path"])
    assert receipt.is_file()
    assert repo not in receipt.parents
    full = json.loads(receipt.read_text(encoding="utf-8"))
    assert len(full["dirty"]) == total
    assert out["dirty_omitted"] == total - len(out["dirty"])
    receipt.unlink()


def test_a_verdict_that_fits_prints_whole_with_no_receipt() -> None:
    verdict = {"dirty": ["a"], "residue": [], "groups": [], "refuse": False}
    text = crc.stdout_json(verdict)
    assert json.loads(text) == verdict
    assert "full_receipt_path" not in text


def test_short_paths_trimmed_under_the_byte_cap_still_write_the_receipt() -> None:
    total = crc.STDOUT_LIST_CAP + 7
    verdict = {"dirty": [f"a{n:03d}" for n in range(total)], "residue": [], "groups": [], "refuse": True}
    out = json.loads(crc.stdout_json(verdict))
    assert out["dirty_omitted"] == 7
    receipt = Path(out["full_receipt_path"])
    assert len(json.loads(receipt.read_text(encoding="utf-8"))["dirty"]) == total
    receipt.unlink()
