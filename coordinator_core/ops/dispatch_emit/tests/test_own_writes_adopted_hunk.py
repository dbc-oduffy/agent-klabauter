"""`own_writes.paths` names an EM-admitted path and a declared-write path adopted unedited in the tree, never a live peer's, and the test leg subprocess passes a test that needs the adopted hunk."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, own_writes, review_edits, run_add_writes
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

RUN = "runAdoptedHunk"
ADOPTED = "pkg/adopted.py"
TEST = "pkg/tests/test_adopted.py"
REPO_CODE = Path(__file__).resolve().parents[4]


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, text):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _declare(root, writes, baselined=True):
    doc = {"review_declared_paths": writes}
    if baselined:
        doc["write_baseline"] = {p: None for p in writes}
    _put(root, f"state/warp/{RUN}/manifest.json", json.dumps(doc))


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
    _put(root, ADOPTED, "OLD = 1\n")
    _put(root, "pkg/unchanged.py", "SAME = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *a, **k: {})
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *a, **k: {"run_id": None, "state": None})
    return root


def test_an_admitted_add_writes_path_is_an_own_write(repo):
    run_add_writes.record(record_dir(repo, RUN), [{"chunk": "C1", "path": "docs\\admitted.md", "reason": "r"}], "witness")

    assert own_writes.paths(repo, RUN) == frozenset({"docs/admitted.md"})


def test_a_declared_write_adopted_unedited_in_the_tree_is_an_own_write(repo):
    _declare(repo, [ADOPTED, "pkg/unchanged.py"])
    _put(repo, ADOPTED, "OLD = 1\nADOPTED = 2\n")

    assert own_writes.paths(repo, RUN) == frozenset({ADOPTED})


def test_a_declared_write_a_live_sibling_declared_stays_out(repo, monkeypatch):
    _declare(repo, [ADOPTED])
    _put(repo, ADOPTED, "OLD = 1\nADOPTED = 2\n")
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *a, **k: {ADOPTED: "runPeer"})

    assert own_writes.paths(repo, RUN) == frozenset()


def test_a_declared_write_a_live_co_tenant_holds_stays_out(repo, monkeypatch):
    _declare(repo, [ADOPTED])
    _put(repo, ADOPTED, "OLD = 1\nADOPTED = 2\n")
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *a, **k: {"run_id": "runPeer", "state": "live"})

    assert own_writes.paths(repo, RUN) == frozenset()


def test_a_declared_write_with_no_baseline_record_is_not_adopted(repo):
    _declare(repo, [ADOPTED], baselined=False)
    _put(repo, ADOPTED, "OLD = 1\nADOPTED = 2\n")

    assert own_writes.paths(repo, RUN) == frozenset()


def test_an_undeclared_dirty_path_is_not_an_own_write(repo):
    _declare(repo, ["pkg/unchanged.py"])
    _put(repo, ADOPTED, "OLD = 1\nADOPTED = 2\n")

    assert own_writes.paths(repo, RUN) == frozenset()


def test_the_test_leg_subprocess_passes_a_test_that_needs_an_adopted_hunk(repo, tmp_path):
    _declare(repo, [ADOPTED, TEST])
    _put(repo, ADOPTED, "OLD = 1\nADOPTED = 2\n")
    _put(repo, TEST, "from pkg.adopted import ADOPTED\n\n\ndef test_adopted():\n    assert ADOPTED == 2\n")
    out = tmp_path / "out.json"

    subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.test_leg_run", "--repo-root", str(repo), "--run-id", RUN,
         "--base-sha", _git(repo, "rev-parse", "HEAD"), "--out", str(out), "--", TEST],
        cwd=str(REPO_CODE), capture_output=True, text=True, timeout=300, **no_console_creationflags(),
    )
    data = json.loads(out.read_text(encoding="utf-8"))

    assert (data["status_after"], data["tests_run"]) == ("pass", 1)
    # The leg runs in the live worktree: nothing is overlaid, the pass above is the adopted hunk reaching it.
    assert data["own_tree"]["overlaid"] == []
