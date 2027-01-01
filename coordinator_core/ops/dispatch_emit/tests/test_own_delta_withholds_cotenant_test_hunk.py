"""own_delta overlays a path the run never wrote at its HEAD bytes, so a co-tenant's uncommitted hunk never reaches the review export."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import co_tenant_owner, review_edits, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runR"
OWN = "pkg/a.py"
OWN_BYTES = b"A = 2\n"
TEST_B = "tests/test_b.py"
TEST_B_HEAD = b"def test_b_head():\n    assert True\n"
TEST_B_DIRTY = TEST_B_HEAD + b"\n\ndef test_cache_is_empty():\n    from pkg import b\n\n    assert b._CACHE == {}\n"
CODE_B = "pkg/b.py"
CODE_B_DIRTY = b"B = 1\n_CACHE = {}\n"
CODE_C = "pkg/c.py"
CODE_C_HEAD = b"C = 1\n"
CODE_C_DIRTY = b"from pkg import ghost\n\nC = 1\n"
GHOST = "pkg/ghost.py"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, **no_console_creationflags(),
    ).stdout.decode("utf-8")


def _put(root, rel, data):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    for rel, data in {
        "conftest.py": b"", "pkg/__init__.py": b"", OWN: b"A = 1\n", CODE_B: b"B = 1\n", CODE_C: CODE_C_HEAD, TEST_B: TEST_B_HEAD,
    }.items():
        _put(root, rel, data)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    record = root / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    (record / "manifest.json").write_text(json.dumps({"review_declared_paths": [OWN]}), encoding="utf-8")
    _put(root, OWN, OWN_BYTES)
    run_write_prints.record(root, RUN, [OWN])
    _put(root, CODE_B, CODE_B_DIRTY)
    _put(root, TEST_B, TEST_B_DIRTY)
    _put(root, CODE_C, CODE_C_DIRTY)
    _put(root, GHOST, b"G = 1\n")
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    monkeypatch.setattr(cov, "_snapshot_scope", lambda *_a, **_k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: [])
    return root


def _carried(root, overrides, rel):
    return overrides[rel] if rel in overrides else (root / rel).read_bytes()


def test_a_covering_test_the_run_never_wrote_is_overlaid_at_its_head_bytes(repo):
    paths, overrides = cov.own_delta(repo, RUN, [TEST_B, OWN])

    assert OWN in paths
    assert _carried(repo, overrides, OWN) == OWN_BYTES
    assert overrides.get(TEST_B) == TEST_B_HEAD


def test_a_clean_seed_path_the_run_never_wrote_needs_no_override(repo):
    _put(repo, TEST_B, TEST_B_HEAD)

    _paths, overrides = cov.own_delta(repo, RUN, [TEST_B, OWN])

    assert TEST_B not in overrides
    assert _carried(repo, overrides, TEST_B) == TEST_B_HEAD


def test_an_unread_own_write_source_keeps_the_seed_path_at_worktree_bytes(repo, monkeypatch):
    def unreadable(*_a, **_k):
        raise OSError("write prints unreadable")

    monkeypatch.setattr(cov, "_printed_writes", unreadable)

    _paths, overrides = cov.own_delta(repo, RUN, [TEST_B, OWN])

    assert TEST_B not in overrides


def test_an_empty_own_write_set_keeps_the_seed_path_at_worktree_bytes(repo, monkeypatch):
    record = repo / RECORD_DIR_ROOT / RUN
    for entry in record.iterdir():
        if entry.is_file():
            entry.unlink()
    (record / "manifest.json").write_text(json.dumps({"review_declared_paths": []}), encoding="utf-8")
    monkeypatch.setattr(cov, "_printed_writes", lambda *_a, **_k: [])

    _paths, overrides = cov.own_delta(repo, RUN, [TEST_B])

    assert TEST_B not in overrides


def test_a_cotenant_import_of_an_untracked_module_never_reaches_the_overlay(repo):
    paths, overrides = cov.own_delta(repo, RUN, [CODE_C])

    assert overrides.get(CODE_C) == CODE_C_HEAD
    assert GHOST not in paths

    ran = cov.run_in_export(repo, RUN, paths, [sys.executable, "-c", "import pkg.a, pkg.c"], overrides)

    assert ran.returncode == 0, ran.stderr
