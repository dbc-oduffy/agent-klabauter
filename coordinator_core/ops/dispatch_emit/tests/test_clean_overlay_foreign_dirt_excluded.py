"""The test leg runs in the working tree: it sees the run's own edits and never restores or rewrites a foreign uncommitted edit or deletion."""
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

RUN = "runOwnDelta"
OWNED_TEST = "pkg/tests/test_owned_new.py"
EDITED = "pkg/edited.py"
DELETED = "pkg/deleted.py"
OWN_NEW = "pkg/own_new.py"
SHEBANG = "#!/usr/bin/env python\n"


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
def repo(tmp_path, monkeypatch):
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
    _put(root, EDITED, SHEBANG + "KEEP = 1\n")
    _put(root, DELETED, "DEP = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _leg(root, tmp_path, writes):
    _put(root, f"state/warp/{RUN}/manifest.json", json.dumps({"review_declared_paths": writes}))
    out = tmp_path / "out.json"
    tlr.main(["--repo-root", str(root), "--run-id", RUN, "--base-sha", _git(root, "rev-parse", "HEAD"),
              "--out", str(out), "--", OWNED_TEST])
    return json.loads(out.read_text(encoding="utf-8"))


def _owned_test(root):
    _put(root, OWN_NEW, "OWN = 3\n")
    _put(root, OWNED_TEST,
         "from pkg.edited import KEEP\nfrom pkg.deleted import DEP\nfrom pkg.own_new import OWN\n\n\n"
         "def test_owned():\n    assert (KEEP, DEP, OWN) == (1, 1, 3)\n")


def test_a_foreign_tracked_edit_and_deletion_are_left_as_the_tree_holds_them(repo, tmp_path):
    _owned_test(repo)
    _put(repo, EDITED, "KEEP = 1\n")
    (repo / DELETED).unlink()
    data = _leg(repo, tmp_path, [OWNED_TEST, OWN_NEW])
    assert data["own_tree"]["overlaid"] == []
    assert data["status_after"] == "fail" and "pkg.deleted" in data["failing_detail"][0]["message"]
    assert not (repo / DELETED).exists()
    assert (repo / EDITED).read_text(encoding="utf-8") == "KEEP = 1\n"


def test_the_runs_own_tracked_edit_still_travels_in_the_overlay(repo, tmp_path):
    _owned_test(repo)
    _put(repo, EDITED, SHEBANG + "KEEP = 1\nMORE = 2\n")
    _put(repo, "pkg/tests/test_owned_new.py", "from pkg.edited import MORE\n\n\ndef test_owned():\n    assert MORE == 2\n")
    data = _leg(repo, tmp_path, [OWNED_TEST, OWN_NEW, EDITED])
    assert (data["status_after"], data["tests_run"]) == ("pass", 1)


def test_the_overlay_lists_no_foreign_tracked_path_even_when_the_run_imports_it(repo, tmp_path):
    _owned_test(repo)
    _put(repo, EDITED, "KEEP = 1\n")
    data = _leg(repo, tmp_path, [OWNED_TEST, OWN_NEW])
    assert EDITED not in data["own_tree"]["overlaid"]
