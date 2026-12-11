"""A test leg whose budget is spent while every clean-mirror slot stays held is a `mirror_busy` zero-run, never zero-collected."""
import subprocess

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          creationflags=_NO_WINDOW).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_mod.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def busy(monkeypatch):
    def _busy(*_a, **_k):
        raise cov.MirrorBusy("all 4 clean-mirror slots held by pid 1")

    monkeypatch.setattr(cov, "_mirror_lock", _busy)


def _leg(repo, **kwargs):
    return tlr.run(["tests/test_mod.py"], base_sha=None, head_sha=None, base_export_out=None, budget_s=0.0,
                   cwd=str(repo), **kwargs)


@pytest.mark.parametrize("touched, measured", [
    ((), False),
    ((), True),
    (("tests/test_mod.py",), False),
    (("tests/test_mod.py",), True),
])
def test_budget_spent_while_mirror_busy_stamps_mirror_busy(repo, busy, touched, measured):
    verdict = _leg(repo, touched=touched, measured=measured)
    assert verdict["tests_run"] == 0
    assert verdict[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_MIRROR_BUSY == "mirror_busy"
    assert "clean mirror busy" in verdict["summary"]
    assert "own_tree_skipped" not in verdict
    assert ltt.is_zero_collected(verdict) is False


def test_mirror_busy_is_not_a_zero_collected_cause():
    assert ltt.ZERO_RUN_MIRROR_BUSY not in ltt.ZERO_COLLECTED_CAUSES
    assert ltt.is_zero_collected({"tests_run": 0, ltt.ZERO_RUN_CAUSE_KEY: ltt.ZERO_RUN_ZERO_COLLECTED}) is True
