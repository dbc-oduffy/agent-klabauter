"""The review runner's verdict on a git-fixture test equals a plain pytest run on the same tree: the fixture repo
a test builds under its own tmp_path survives the runner's mirror and basetemp, a peer's dirt in a module the
target never imports never reaches the leg, and a setup error or junit-only red names its cause."""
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

HELPER = "pkg/helper.py"
UNRELATED = "pkg/unrelated.py"
TARGET = "pkg/tests/test_git_fixture.py"
GIT_FIXTURE_TEST = '''import subprocess

from pkg.helper import VALUE


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_fixture_repo_commits_under_its_own_tmp_path(tmp_path):
    repo = tmp_path / "fixture"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "f.txt").write_text(str(VALUE), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    assert _git(repo, "rev-list", "--count", "HEAD") == "1"


def test_second_fixture_repo_never_collides_with_the_first(tmp_path):
    repo = tmp_path / "fixture"
    repo.mkdir()
    _git(repo, "init", "-q")
    assert _git(repo, "status", "--porcelain") == ""
'''


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, text):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def plain_repo(tmp_path, monkeypatch):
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
    _put(root, HELPER, "VALUE = 1\n")
    _put(root, UNRELATED, "X = 1\n")
    _put(root, TARGET, GIT_FIXTURE_TEST)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.chdir(root)
    return root


def _leg(root, out):
    tlr.main(["--repo-root", str(root), "--out", str(out), "--", TARGET])
    return json.loads(out.read_text(encoding="utf-8"))


def _plain(root):
    return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", TARGET], cwd=root,
                          capture_output=True, text=True, **no_console_creationflags()).returncode


def test_a_git_fixture_test_that_passes_plainly_is_green_in_the_review_runner(plain_repo, tmp_path):
    assert _plain(plain_repo) == 0

    receipt = _leg(plain_repo, tmp_path / "o.json")

    assert receipt["status_after"] == "pass" and receipt["tests_run"] == 2, receipt
    assert not receipt["failing"], receipt


def test_a_peers_dirt_in_a_module_the_target_never_imports_stays_at_head(plain_repo, tmp_path):
    _put(plain_repo, UNRELATED, "X = 1\nPEER_DIRT = 2\n")
    assert _plain(plain_repo) == 0

    receipt = _leg(plain_repo, tmp_path / "o.json")

    assert receipt["status_after"] == "pass", receipt
    assert UNRELATED not in receipt["own_tree"]["overlaid"], receipt


def test_a_red_stays_red_and_never_reads_as_a_detail_less_failed(plain_repo, tmp_path):
    _put(plain_repo, TARGET, GIT_FIXTURE_TEST.replace('== "1"', '== "2"'))
    _git(plain_repo, "add", "-A")
    _git(plain_repo, "commit", "-q", "-m", "red")
    assert _plain(plain_repo) == 1

    receipt = _leg(plain_repo, tmp_path / "o.json")

    assert receipt["status_after"] == "fail" and receipt["failing"], receipt
    assert "pytest printed no exception" not in json.dumps(receipt["failing_detail"]), receipt


def test_a_setup_error_names_its_traceback_line_in_the_detail():
    text = (
        "=================================== ERRORS ====================================\n"
        "_ ERROR at setup of test_land_run[holder-orders-first] _\n"
        "\n"
        "    def repo(tmp_path):\n"
        ">       raise RuntimeError('fixture exploded')\n"
        "E       RuntimeError: fixture exploded\n"
        "=========================== short test summary info ============================\n"
        "ERROR pkg/tests/test_x.py::test_land_run[holder-orders-first] - RuntimeError: fixture exp...\n"
    )
    node = "pkg/tests/test_x.py::test_land_run[holder-orders-first]"

    assert tlr._detail(text, [node])[node] == "RuntimeError: fixture exploded"


def test_a_red_pytest_text_never_names_still_carries_its_junit_failure_message(tmp_path):
    (tmp_path / "pkg" / "tests").mkdir(parents=True)
    (tmp_path / "pkg" / "tests" / "test_x.py").write_text("", encoding="utf-8")
    holder = tmp_path / "holder"
    holder.mkdir()
    (holder / "junit-0.xml").write_text(
        '<testsuites><testsuite><testcase classname="pkg.tests.test_x" name="test_a">'
        '<failure message="AssertionError: left != right">trace</failure></testcase>'
        '<testcase classname="pkg.tests.test_x" name="test_ok"/></testsuite></testsuites>',
        encoding="utf-8",
    )
    node = "pkg/tests/test_x.py::test_a"

    msgs = tlr.junit_failure_messages(holder, tmp_path)

    assert msgs == {node: "AssertionError: left != right"}
    assert tlr._detail("", [node], msgs)[node] == "AssertionError: left != right"
    assert "pytest printed no exception" in tlr._detail("", [node])[node]
