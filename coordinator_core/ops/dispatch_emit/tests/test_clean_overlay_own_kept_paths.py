"""A path the run's own `kept.json` records (chunk blob or post-checkpoint blob) is the run's own: it reaches the clean export and never raises `CoTenantDependency`; a peer-held dirty path still does."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "run1"
PEER_RUN = "peer-run"
MOD = "src/p.py"
TEST = "tests/test_p.py"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _record_dir(root, run_id):
    record = cov.measured_rev_record_path(root, run_id).parent
    record.mkdir(parents=True, exist_ok=True)
    return record


def _world(tmp_path):
    """A repo whose module `src/p.py` is dirty (adds `B`, absent at HEAD) and whose declared test imports it."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (root / MOD).write_bytes(b"A = 1\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / MOD).write_bytes(b"A = 1\nB = 2\n")
    (root / "tests").mkdir()
    (root / TEST).write_text("from src.p import B\n\n\ndef test_p():\n    assert B == 2\n", encoding="utf-8")
    _record_dir(root, RUN).joinpath("manifest.json").write_text(
        json.dumps({"review_declared_paths": [TEST]}), encoding="utf-8",
    )
    return root


def _blob(root, rel):
    from coordinator_core.ops.dispatch_emit import kept_work

    return kept_work.fingerprint(root, rel)


def _write_kept(root, run_id, doc):
    (_record_dir(root, run_id) / "kept.json").write_text(json.dumps(doc, sort_keys=True), encoding="utf-8")


def _main(root, *cmd):
    return cov.main(["--export-run", "--run-id", RUN, "--repo-root", str(root), "--", *cmd])


_PROBE = "import src.p as p; raise SystemExit(0 if p.B == 2 else 3)"


def test_a_kept_chunk_path_is_in_the_own_delta_and_the_import_check_raises_nothing(tmp_path):
    root = _world(tmp_path)
    _write_kept(root, RUN, {"chunks": {"C2": {"paths": {MOD: _blob(root, MOD)}}}, "plan_gate": None})

    paths, _ = cov.own_delta(root, RUN, [TEST])

    assert MOD in paths
    cov._check_overlay_imports(root, paths, run_id=RUN)


def test_a_kept_chunk_path_reaches_the_clean_export_through_the_production_entry(tmp_path):
    root = _world(tmp_path)
    _write_kept(root, RUN, {"chunks": {"C2": {"paths": {MOD: _blob(root, MOD)}}}, "plan_gate": None})

    assert _main(root, sys.executable, "-c", _PROBE) == 0


def test_a_post_checkpoint_only_path_is_in_the_own_delta_and_the_import_check_raises_nothing(tmp_path):
    root = _world(tmp_path)
    _write_kept(root, RUN, {"chunks": {}, "plan_gate": None, "post_checkpoint": {MOD: _blob(root, MOD)}})

    paths, _ = cov.own_delta(root, RUN, [TEST])

    assert MOD in paths
    cov._check_overlay_imports(root, paths, run_id=RUN)


def test_a_post_checkpoint_only_path_reaches_the_clean_export_through_the_production_entry(tmp_path):
    root = _world(tmp_path)
    _write_kept(root, RUN, {"chunks": {}, "plan_gate": None, "post_checkpoint": {MOD: _blob(root, MOD)}})

    assert _main(root, sys.executable, "-c", _PROBE) == 0


def test_a_dirty_path_only_a_peer_run_holds_stays_out_of_the_own_delta_and_still_raises_co_tenant_dependency(tmp_path):
    root = _world(tmp_path)
    _write_kept(root, PEER_RUN, {"chunks": {"C9": {"paths": {MOD: _blob(root, MOD)}}}, "plan_gate": None})

    paths, _ = cov.own_delta(root, RUN, [TEST])

    assert MOD not in paths
    with pytest.raises(cov.CoTenantDependency):
        cov._check_overlay_imports(root, paths, run_id=RUN)


def test_a_dirty_path_only_a_peer_run_holds_halts_the_export_with_the_co_tenant_line(tmp_path, capsys):
    """`clean_export` yields the live worktree, so the command sees the peer-held dirty bytes and the entry returns its rc."""
    root = _world(tmp_path)
    _write_kept(root, PEER_RUN, {"chunks": {"C9": {"paths": {MOD: _blob(root, MOD)}}}, "plan_gate": None})

    assert _main(root, sys.executable, "-c", _PROBE) == 0
    assert cov.CO_TENANT_LINE not in capsys.readouterr().err


PRED_RUN = "pred-run"
_OWN = b"A = 1\nB = 2\n"
_HEAD = b"A = 1\n"


def _park_evicted(root, run_id, data=_OWN, *, with_file=True):
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    record = _record_dir(root, run_id)
    sha = blob_sha(data)
    if with_file:
        (record / "withheld-blobs").mkdir(exist_ok=True)
        (record / "withheld-blobs" / sha).write_bytes(data)
    (record / "evicted.json").write_text(json.dumps({MOD: {"blob": sha, "head": sha}}), encoding="utf-8")
    return sha


def _reset_to_head(root):
    (root / MOD).write_bytes(_HEAD)


def _chain(monkeypatch, *preds):
    from coordinator_core.ops.dispatch_emit import landing_integrity

    monkeypatch.setattr(landing_integrity, "_resumed_chain", lambda _root, rid: list(preds) if rid == RUN else [])


def test_an_evicted_own_blob_reaches_the_export_when_the_worktree_is_back_at_head(tmp_path):
    root = _world(tmp_path)
    _park_evicted(root, RUN)
    _reset_to_head(root)

    paths, overrides = cov.own_delta(root, RUN, [TEST])

    assert MOD in paths
    assert overrides[MOD] == _OWN
    assert _main(root, sys.executable, "-c", _PROBE) == 1


def test_an_evicted_own_blob_is_not_applied_while_the_worktree_holds_other_bytes(tmp_path):
    root = _world(tmp_path)
    _park_evicted(root, RUN)
    (root / MOD).write_bytes(b"A = 1\nB = 2\nC = 3\n")

    _, overrides = cov.own_delta(root, RUN, [TEST])

    assert MOD not in overrides


def test_an_evicted_blob_with_no_bytes_anywhere_leaves_the_worktree_overlay(tmp_path):
    root = _world(tmp_path)
    _park_evicted(root, RUN, with_file=False)
    _reset_to_head(root)

    _, overrides = cov.own_delta(root, RUN, [TEST])

    assert MOD not in overrides


def test_a_predecessor_kept_blob_reaches_the_export_from_the_object_store(tmp_path, monkeypatch):
    root = _world(tmp_path)
    sha = _git(root, "hash-object", "-w", MOD)
    _write_kept(root, PRED_RUN, {"chunks": {"C1": {"paths": {MOD: sha}}}, "plan_gate": None})
    _reset_to_head(root)
    _chain(monkeypatch, PRED_RUN)

    paths, overrides = cov.own_delta(root, RUN, [TEST])

    assert MOD in paths
    assert overrides[MOD] == _OWN
    assert _main(root, sys.executable, "-c", _PROBE) == 1


def test_a_predecessor_evicted_blob_joins_the_own_delta(tmp_path, monkeypatch):
    root = _world(tmp_path)
    _park_evicted(root, PRED_RUN)
    _reset_to_head(root)
    _chain(monkeypatch, PRED_RUN)

    paths, overrides = cov.own_delta(root, RUN, [TEST])

    assert MOD in paths
    assert overrides[MOD] == _OWN


def test_a_run_outside_the_refire_chain_gets_no_predecessor_blob(tmp_path, monkeypatch):
    root = _world(tmp_path)
    _park_evicted(root, PRED_RUN)
    _reset_to_head(root)
    _chain(monkeypatch)

    paths, overrides = cov.own_delta(root, RUN, [TEST])

    assert MOD not in paths
    assert MOD not in overrides


def test_an_evicted_modified_tracked_file_and_untracked_test_both_reach_the_mirror(tmp_path):
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    root = _world(tmp_path)
    test_bytes = (root / TEST).read_bytes()
    record = _record_dir(root, RUN)
    (record / "withheld-blobs").mkdir(exist_ok=True)
    index = {}
    for rel, data in ((MOD, _OWN), (TEST, test_bytes)):
        sha = blob_sha(data)
        (record / "withheld-blobs" / sha).write_bytes(data)
        index[rel] = {"blob": sha, "head": sha}
    (record / "evicted.json").write_text(json.dumps(index), encoding="utf-8")
    (record / "manifest.json").write_text(json.dumps({"review_declared_paths": []}), encoding="utf-8")
    _reset_to_head(root)
    (root / TEST).unlink()

    paths, overrides = cov.own_delta(root, RUN, [])

    assert {MOD, TEST} <= set(paths)
    assert overrides[MOD] == _OWN
    assert overrides[TEST] == test_bytes


def test_an_unreadable_head_keeps_a_present_worktree_file_and_still_restores_an_absent_one(tmp_path, monkeypatch):
    from coordinator_core.git import git_state

    root = _world(tmp_path)
    _park_evicted(root, RUN)
    monkeypatch.setattr(git_state, "head_blobs", lambda *_a, **_k: (_ for _ in ()).throw(OSError("head unreadable")))

    _reset_to_head(root)
    assert MOD not in cov.own_recorded_overrides(root, RUN, {MOD})

    (root / MOD).unlink()
    assert cov.own_recorded_overrides(root, RUN, {MOD})[MOD] == _OWN


def test_an_evicted_blob_outranks_a_kept_blob_for_its_path(tmp_path):
    root = _world(tmp_path)
    _write_kept(root, RUN, {"chunks": {"C1": {"paths": {MOD: "1" * 40}}}, "plan_gate": None})
    sha = _park_evicted(root, RUN)

    assert cov._run_landed_blobs(_record_dir(root, RUN))[MOD] == sha


def test_the_own_recorded_set_is_the_export_side_owned_set(tmp_path, monkeypatch):
    root = _world(tmp_path)
    _park_evicted(root, PRED_RUN)
    _chain(monkeypatch, PRED_RUN)
    output = "ImportError: cannot import name 'B' from 'src.p' (src/p.py)"
    mirror = tmp_path / "mirror"
    (mirror / "src").mkdir(parents=True)
    (mirror / MOD).write_bytes(_HEAD)

    assert MOD in cov._own_recorded(root, RUN)
    assert cov.foreign_import_source(output, root, mirror, set()) == MOD
    assert cov.foreign_import_source(output, root, mirror, set(cov._own_recorded(root, RUN))) == ""


def test_a_predecessor_path_is_credited_own_only_while_its_live_bytes_match_equal_head_or_are_absent(tmp_path, monkeypatch):
    root = _world(tmp_path)
    _park_evicted(root, PRED_RUN)
    _chain(monkeypatch, PRED_RUN)

    assert MOD in cov._chain_own_paths(root, RUN)
    _reset_to_head(root)
    assert MOD in cov._chain_own_paths(root, RUN)
    (root / MOD).unlink()
    assert MOD in cov._chain_own_paths(root, RUN)
    (root / MOD).write_bytes(b"A = 1\nB = 2\nC = 3\n")
    assert MOD not in cov._chain_own_paths(root, RUN)


def test_a_foreign_rewrite_of_a_predecessor_path_is_a_co_tenant_dependency_not_own_delta_missing(tmp_path, monkeypatch):
    root = _world(tmp_path)
    (root / MOD).write_bytes(b"A = 1\nB = 2\nC = 3\n")
    _park_evicted(root, PRED_RUN)
    _chain(monkeypatch, PRED_RUN)
    (root / TEST).write_text("from src.p import C\n\n\ndef test_p():\n    assert C == 3\n", encoding="utf-8")

    with pytest.raises(cov.CoTenantDependency):
        cov._check_overlay_imports(root, [TEST], run_id=RUN)


def test_an_unreadable_predecessor_record_is_an_advisory_and_no_own_path(tmp_path, monkeypatch, capsys):
    root = _world(tmp_path)
    (_record_dir(root, PRED_RUN) / "evicted.json").write_text("{not json", encoding="utf-8")
    _chain(monkeypatch, PRED_RUN)

    with pytest.raises(OSError, match="unreadable chain record"):
        cov._own_recorded(root, RUN)
    assert cov._chain_own_paths(root, RUN) == frozenset()
    assert cov.own_recorded_overrides(root, RUN, {MOD}) == {}
    assert "evicted.json" in capsys.readouterr().err


def test_an_unreadable_chain_record_is_named_by_own_delta_and_holds_no_path_at_head(tmp_path, monkeypatch, capsys):
    root = _world(tmp_path)
    (_record_dir(root, PRED_RUN) / "kept.json").write_text("[1, 2", encoding="utf-8")
    _chain(monkeypatch, PRED_RUN)

    paths, overrides = cov.own_delta(root, RUN, [TEST])

    err = capsys.readouterr().err
    assert "chain kept/evicted blobs" in err and "kept.json" in err
    assert MOD not in overrides and TEST in paths


def test_a_peer_shared_tracked_path_never_takes_the_raw_recorded_blob(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner
    from coordinator_core.ops.dispatch_emit import own_delta_index as odi

    root = _world(tmp_path)
    _park_evicted(root, RUN, b"A = 1\nB = 2\nPEER = 9\n")
    _reset_to_head(root)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: {PEER_RUN})
    monkeypatch.setattr(odi, "peers", lambda _r, _id, paths: {p: [PEER_RUN] for p in paths})
    monkeypatch.setattr(cov, "own_hunk_overrides", lambda *_a, **_k: {MOD: _OWN})

    _, overrides = cov.own_delta(root, RUN, [TEST])

    assert overrides[MOD] == _OWN

    monkeypatch.setattr(cov, "own_hunk_overrides", lambda *_a, **_k: {})
    _, overrides = cov.own_delta(root, RUN, [TEST])

    assert MOD not in overrides


def test_a_peer_shared_untracked_path_takes_the_recorded_blob_when_its_hunks_cannot_be_split(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner
    from coordinator_core.ops.dispatch_emit import own_delta_index as odi
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    root = _world(tmp_path)
    new_rel, new_bytes = "src/new_mod.py", b"N = 1\n"
    record = _record_dir(root, RUN)
    (record / "withheld-blobs").mkdir(exist_ok=True)
    (record / "withheld-blobs" / blob_sha(new_bytes)).write_bytes(new_bytes)
    (record / "evicted.json").write_text(
        json.dumps({new_rel: {"blob": blob_sha(new_bytes), "head": blob_sha(new_bytes)}}), encoding="utf-8",
    )
    (root / new_rel).write_bytes(b"N = 1\nPEER = 2\n")
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: {PEER_RUN})
    monkeypatch.setattr(odi, "peers", lambda _r, _id, paths: {p: [PEER_RUN] for p in paths})
    monkeypatch.setattr(cov, "own_hunk_overrides", lambda *_a, **_k: {})

    paths, overrides = cov.own_delta(root, RUN, [TEST])

    assert new_rel in paths
    assert overrides[new_rel] == new_bytes


def _peer_dirty_package(tmp_path, head_init: bytes, dirty_init: bytes):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "__init__.py").write_bytes(head_init)
    (root / "src" / "sub.py").write_bytes(b"A = 1\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / "src" / "__init__.py").write_bytes(dirty_init)
    (root / "tests").mkdir()
    return root


def test_a_declared_own_submodule_under_a_peer_dirty_package_init_raises_nothing(tmp_path):
    root = _peer_dirty_package(tmp_path, b"", b"PEER = 1\n")
    (root / "src" / "sub.py").write_bytes(b"A = 1\nB = 2\n")
    (root / TEST).write_text("from src import sub\n\n\ndef test_p():\n    assert sub.B == 2\n", encoding="utf-8")

    cov._check_overlay_imports(root, [TEST, "src/sub.py"], run_id=RUN)


def test_a_name_served_by_a_module_getattr_at_head_raises_nothing(tmp_path):
    head = b"def __getattr__(name):\n    if name == 'DYN':\n        return 1\n    raise AttributeError(name)\n"
    root = _peer_dirty_package(tmp_path, head, head + b"PEER = 1\n")
    (root / TEST).write_text("from src import DYN\n\n\ndef test_p():\n    assert DYN == 1\n", encoding="utf-8")

    cov._check_overlay_imports(root, [TEST], run_id=RUN)


def test_a_name_missing_at_head_from_a_peer_dirty_package_init_still_raises(tmp_path):
    root = _peer_dirty_package(tmp_path, b"", b"PEER = 1\n")
    (root / TEST).write_text("from src import PEER\n\n\ndef test_p():\n    assert PEER == 1\n", encoding="utf-8")

    with pytest.raises(cov.CoTenantDependency):
        cov._check_overlay_imports(root, [TEST], run_id=RUN)


_NEWER_HEAD = b"A = 1\nC = 3\n"


def _land_newer_head(root):
    (root / MOD).write_bytes(_NEWER_HEAD)
    _git(root, "add", MOD)
    _git(root, "commit", "-q", "-m", "newer bytes land")


def _age_record(record, seconds):
    import os
    import time

    then = time.time() - seconds
    for entry in [record / "evicted.json", *(record / "withheld-blobs").iterdir()]:
        os.utime(entry, (then, then))


def test_a_recorded_blob_withheld_before_head_moved_past_it_is_not_overlaid(tmp_path):
    root = _world(tmp_path)
    _park_evicted(root, RUN)
    _age_record(_record_dir(root, RUN), 3600)
    _land_newer_head(root)

    assert cov.own_recorded_overrides(root, RUN, {MOD}) == {}
    _, overrides = cov.own_delta(root, RUN, [TEST])
    assert MOD not in overrides


def test_a_recorded_blob_withheld_after_the_head_it_was_cut_against_is_still_overlaid(tmp_path):
    root = _world(tmp_path)
    _land_newer_head(root)
    _park_evicted(root, RUN)
    _age_record(_record_dir(root, RUN), -3600)

    assert cov.own_recorded_overrides(root, RUN, {MOD}) == {MOD: _OWN}


def test_a_stale_check_that_cannot_read_git_log_never_raises(tmp_path, monkeypatch):
    root = _world(tmp_path)
    _park_evicted(root, RUN)
    _age_record(_record_dir(root, RUN), 3600)
    _land_newer_head(root)
    monkeypatch.setattr(cov, "run_git", lambda *_a, **_k: (_ for _ in ()).throw(OSError("git gone")))

    assert cov.own_recorded_overrides(root, RUN, {MOD}) == {}
