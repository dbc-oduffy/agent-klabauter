"""A touched test file whose worktree also carries a peer's uncommitted hunks still yields a non-zero measured test leg through the module entry point at default arguments: the verdict records a non-empty argv and at least one passed test."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import run_write_prints
from coordinator_core.ops.dispatch_emit.tests import test_clean_overlay_peer_hunk_import_own_hunks_only as peer_fx
from coordinator_core.ops.dispatch_emit.tests.test_clean_overlay_peer_hunk_import_own_hunks_only import (  # noqa: F401
    MOD, MOD_HEAD, MOD_OWN, PEER, RUN, TEST, _git, _isolated, _manifest, _put,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

FILLER = "".join(f"# filler {i:02d}\n" for i in range(10))
TEST_HEAD = "from A import base\n\n" + FILLER + "\n\ndef test_base():\n    assert base() == 1\n"
PEER_TEST = "\n\ndef test_peer_added():\n    assert True\n"
TEST_PEER_DIRT = TEST_HEAD.replace("\n\ndef test_base", PEER_TEST + "\n\ndef test_base", 1)
OWN_TEST = "\n\ndef test_own():\n    from A import own\n\n    assert own() == 2\n"
TEST_WORKTREE = TEST_PEER_DIRT + OWN_TEST


def _build(root, monkeypatch):
    """The touched test file carries a peer's uncommitted test from before the run started (the run's write baseline) and the run's own appended test."""
    peer_fx._live_peer(monkeypatch)
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pytest.ini", "[pytest]\n")
    _put(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _put(root, MOD, MOD_HEAD)
    _put(root, TEST, TEST_HEAD)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    mod_blob = _git(root, "rev-parse", f"HEAD:{MOD}")
    _put(root, TEST, TEST_PEER_DIRT)
    dirt_blob = subprocess.run(
        ["git", "-C", str(root), "hash-object", "-w", "--", TEST], check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()
    _manifest(root, RUN, write_baseline={MOD: mod_blob, TEST: dirt_blob}, review_declared_paths=[MOD, TEST], foreign_at_baseline={TEST: dirt_blob})
    _put(root, MOD, MOD_OWN)
    _put(root, TEST, TEST_WORKTREE)
    run_write_prints.record(root, RUN, [MOD, TEST])


def test_a_touched_test_file_carrying_peer_hunks_is_measured_with_a_nonempty_argv_and_a_passed_test(tmp_path, monkeypatch, capfd):
    root = tmp_path / "peer_dirty"
    _build(root, monkeypatch)

    code = cov.main(["--run-id", RUN, "--repo-root", str(root)])

    out = capfd.readouterr()
    verdict = json.loads(cov.verdict_path(root, RUN).read_text(encoding="utf-8"))
    assert verdict["argv"], (code, verdict, out.err)
    assert "passed" in verdict["detail"] or any("passed" in s for s in verdict.get("summaries", [])), (code, verdict, out.err)
    assert "ran zero tests" not in verdict["detail"], verdict
    assert "2 passed" in verdict["detail"], ("the run's own appended test and the file's base test both run at the run's own blob", verdict["argv"], verdict["detail"][:300])
    assert code == 0, (verdict, out.err)
