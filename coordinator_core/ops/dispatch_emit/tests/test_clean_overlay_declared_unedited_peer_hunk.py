"""A declared path the run never edited, dirty only with a peer's hunk, is held at HEAD bytes in the clean overlay: its peer-only import is no co_tenant_dependency; a declared path the run edited keeps its worktree bytes."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import co_tenant_owner, review_edits
from coordinator_core.ops.dispatch_emit import own_delta_index as odi
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runUnedited"
SEED = "tests/test_seed.py"
DECLARED = "pkg/declared.py"
PEER_MODULE = "pkg/peer_only.py"
HEAD_BYTES = b"VALUE = 1\n"
PEER_HUNK_BYTES = b"from pkg.peer_only import thing\n\nVALUE = 1\n"
OWN_EDIT_BYTES = b"VALUE = 2\n"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, data):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _read_expr(rel):
    return f"open(__import__('os').path.join(*{tuple(rel.split('/'))!r}), 'rb').read()"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """HEAD holds the declared module; the tree carries a peer's hunk in it importing an untracked peer-only module."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pkg/__init__.py", b"")
    _put(root, SEED, b"def test_seed(): pass\n")
    _put(root, DECLARED, HEAD_BYTES)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    _put(root, DECLARED, PEER_HUNK_BYTES)
    _put(root, PEER_MODULE, b"thing = 1\n")

    record = cov.measured_rev_record_path(root, RUN)
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"paths": [SEED]}), encoding="utf-8")
    record.with_name("manifest.json").write_text(json.dumps({"review_declared_paths": [DECLARED]}), encoding="utf-8")
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {DECLARED: "peer"})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda _r, p, *, exclude_run_id: ("peerRun",) if p == DECLARED else ())
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda _r, p, *, exclude_run_id: {"run_id": "peerRun"} if p == DECLARED else {})
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {DECLARED: "peer"})
    monkeypatch.setattr(odi, "live_named", lambda _r, _id, paths: {p: ["peer"] for p in paths if p == DECLARED})
    monkeypatch.setattr(odi, "peers", lambda _r, _id, paths: {p: ["peerRun"] for p in paths if p == DECLARED})
    monkeypatch.setattr(odi, "live_holders", lambda _r, _id, paths: {p: "peerRun" for p in paths if p == DECLARED})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    monkeypatch.setattr(cov, "_snapshot_scope", lambda *_a, **_k: [])
    return root


def test_a_declared_unedited_path_with_a_peer_hunk_is_held_at_head_and_no_dependency_raises(world):
    paths, overrides = cov.own_delta(world, RUN, [SEED])

    assert DECLARED in paths and overrides[DECLARED] == HEAD_BYTES
    cov._check_overlay_imports(world, cov._past_head_overrides(world, paths, overrides), run_id=RUN, overrides=overrides)


def test_the_export_tests_against_head_bytes_of_the_declared_unedited_path(world):
    probe = f"raise SystemExit(0 if {_read_expr(DECLARED)} == {HEAD_BYTES!r} else 3)"

    assert cov.main(["--export-run", "--run-id", RUN, "--repo-root", str(world), "--", sys.executable, "-c", probe]) == 0


def test_a_declared_path_the_run_edited_keeps_its_worktree_bytes_and_the_peer_import_still_halts(world, monkeypatch):
    _put(world, DECLARED, PEER_HUNK_BYTES + OWN_EDIT_BYTES)
    monkeypatch.setattr(cov, "_printed_writes", lambda *_a, **_k: [DECLARED])
    monkeypatch.setattr(cov, "own_hunk_overrides", lambda *_a, **_k: {})

    paths, overrides = cov.own_delta(world, RUN, [SEED])

    assert DECLARED in paths and DECLARED not in overrides
    with pytest.raises(cov.CoTenantDependency):
        cov._check_overlay_imports(world, cov._past_head_overrides(world, paths, overrides), run_id=RUN, overrides=overrides)


def test_a_declared_unedited_path_no_peer_names_keeps_its_worktree_bytes(world, monkeypatch):
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: ())
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *_a, **_k: {})
    monkeypatch.setattr(odi, "live_named", lambda *_a, **_k: {})
    monkeypatch.setattr(odi, "peers", lambda *_a, **_k: {})
    monkeypatch.setattr(odi, "live_holders", lambda *_a, **_k: {})

    _paths, overrides = cov.own_delta(world, RUN, [SEED])

    assert DECLARED not in overrides
