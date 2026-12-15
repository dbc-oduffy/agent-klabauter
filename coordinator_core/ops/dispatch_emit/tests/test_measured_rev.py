"""measured_rev: candidate tree equals HEAD plus the write set, refs untouched, zero spawns."""

import json
import os
import subprocess
import time

import pytest

from coordinator_core.git import commit
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit.ask_contract import MEASURED_REV_KEYS, measured_rev_record_path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "keep.txt").write_text("keep\n")
    (tmp_path / "edit.txt").write_text("old\n")
    (tmp_path / "gone.txt").write_text("gone\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "deep.txt").write_text("deep\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _tree(root, rev):
    out = _git(root, "ls-tree", "-r", rev)
    return {line.split("\t")[1]: line.split()[2] for line in out.splitlines()}


def _no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)


def test_tree_overlay_refs_untouched_zero_spawns(repo, monkeypatch):
    (repo / "edit.txt").write_bytes(b"new\n")
    (repo / "gone.txt").unlink()
    (repo / "fresh").mkdir()
    (repo / "fresh" / "n.txt").write_bytes(b"n\n")
    head_before = _git(repo, "rev-parse", "HEAD")
    ref_before = (repo / ".git" / "refs" / "heads" / "main").read_bytes()
    index_before = (repo / ".git" / "index").read_bytes()
    before_tree = _tree(repo, "HEAD")

    _no_spawn(monkeypatch)
    out = mr.measured_rev("run-1", ["edit.txt", "gone.txt", "fresh/n.txt"], repo_root=repo)
    monkeypatch.undo()

    assert tuple(out) == MEASURED_REV_KEYS + ("reach_dirt",)
    assert out["base_sha"] == head_before
    assert out["removed"] == ["gone.txt"]
    assert out["paths"] == ["edit.txt", "fresh/n.txt"]
    expected = dict(before_tree)
    expected.pop("gone.txt")
    expected["edit.txt"] = commit._checkin_blob_sha_read(repo, "edit.txt")
    expected["fresh/n.txt"] = commit._checkin_blob_sha_read(repo, "fresh/n.txt")
    assert _tree(repo, out["sha"]) == expected
    assert _git(repo, "rev-parse", out["sha"] + "^") == head_before

    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert (repo / ".git" / "refs" / "heads" / "main").read_bytes() == ref_before
    assert (repo / ".git" / "index").read_bytes() == index_before
    rec = json.loads(measured_rev_record_path(repo, "run-1").read_text())
    assert rec == out


def test_crlf_checkin_parity(repo):
    _git(repo, "config", "core.autocrlf", "true")
    (repo / "crlf.txt").write_bytes(b"a\r\nb\r\n")
    out = mr.measured_rev("run-2", ["crlf.txt"], repo_root=repo)
    assert out["blobs"]["crlf.txt"] == commit._checkin_blob_sha_read(repo, "crlf.txt")
    assert _tree(repo, out["sha"])["crlf.txt"] == out["blobs"]["crlf.txt"]
    assert _git(repo, "cat-file", "blob", out["blobs"]["crlf.txt"]) == "a\nb"


def test_new_dir_under_missing_parent(repo):
    (repo / "x" / "y").mkdir(parents=True)
    (repo / "x" / "y" / "z.txt").write_bytes(b"z\n")
    out = mr.measured_rev("run-3", ["x/y/z.txt"], repo_root=repo)
    assert "x/y/z.txt" in _tree(repo, out["sha"])
    assert "sub/deep.txt" in _tree(repo, out["sha"])


@pytest.mark.parametrize(
    "bad",
    ["sub", "../outside.txt", "/abs.txt", "*.txt", "nope/*.txt"],
)
def test_refuses_non_file_paths(repo, bad):
    with pytest.raises(mr.MeasuredRevRefused):
        mr.measured_rev("run-4", [bad], repo_root=repo)


def test_refuses_traversal_run_id_before_writing_objects(repo):
    with pytest.raises(ValueError):
        mr.measured_rev("../escape", ["edit.txt"], repo_root=repo)


def test_handler_replies_typed_refusal_and_result(repo):
    bad = mr._handler({"run_id": "run-h", "paths": "edit.txt"}, repo)
    assert bad["refused"] == "measured-rev"
    refused = mr._handler({"run_id": "run-h", "paths": ["../x"]}, repo)
    assert refused["refused"] == "measured-rev"
    (repo / "edit.txt").write_bytes(b"new\n")
    ok = mr._handler({"run_id": "run-h", "paths": ["edit.txt"]}, repo)
    assert tuple(ok) == MEASURED_REV_KEYS + ("reach_dirt",)


def test_record_tree_is_candidate_tree(repo):
    (repo / "edit.txt").write_bytes(b"new\n")
    out = mr.measured_rev("run-t", ["edit.txt"], repo_root=repo)
    assert out["tree"] == _git(repo, "rev-parse", out["sha"] + "^{tree}")
    assert json.loads(measured_rev_record_path(repo, "run-t").read_text())["tree"] == out["tree"]


def test_no_whole_tree_export_surface():
    assert not hasattr(mr, "export_measured")
    assert not hasattr(mr, "run_git")


def test_handler_materialises_no_tree_and_spawns_nothing_even_with_export_param(repo, monkeypatch):
    (repo / "edit.txt").write_bytes(b"new\n")
    _no_spawn(monkeypatch)
    out = mr._handler({"run_id": "run-x", "paths": ["edit.txt"], "export": True}, repo)
    assert "export_dir" not in out and set(MEASURED_REV_KEYS) <= set(out)
    assert not (repo / "scratch" / "measured-rev").exists()


def test_drifted_write_set_blob_is_refused_by_the_drift_check(repo):
    (repo / "edit.txt").write_bytes(b"new\n")
    mr.measured_rev("run-d", ["edit.txt"], repo_root=repo)
    run_dir = measured_rev_record_path(repo, "run-d").parent
    assert mr.measured_rev_drift(run_dir, repo) == []
    (repo / "edit.txt").write_bytes(b"drifted\n")
    assert mr.measured_rev_drift(run_dir, repo) == ["edit.txt"]


def _reach_repo(root):
    (root / "pkg" / "tests" / "fixtures").mkdir(parents=True)
    (root / "pkg" / "tests" / "test_a.py").write_bytes(b"def test_a():\n    pass\n")
    (root / "pkg" / "tests" / "fixtures" / "data.json").write_bytes(b"{}\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "reach")


def test_reach_dirt_names_dirty_fixture_outside_landing_set(repo, monkeypatch):
    _reach_repo(repo)
    (repo / "pkg" / "tests" / "test_a.py").write_bytes(b"def test_a():\n    assert True\n")
    (repo / "pkg" / "tests" / "fixtures" / "data.json").write_bytes(b'{"dirty": 1}\n')
    head_blob = _git(repo, "rev-parse", "HEAD:pkg/tests/fixtures/data.json")
    _no_spawn(monkeypatch)
    out = mr.measured_rev("run-rd", ["pkg/tests/test_a.py"], repo_root=repo)
    monkeypatch.undo()
    assert out["reach_dirt"] == {"pkg/tests/fixtures/data.json": head_blob}
    rec = json.loads(measured_rev_record_path(repo, "run-rd").read_text())
    assert rec["reach_dirt"] == out["reach_dirt"]


def test_reach_dirt_empty_when_fixture_clean_or_in_landing_set(repo):
    _reach_repo(repo)
    test = "pkg/tests/test_a.py"
    fixture = "pkg/tests/fixtures/data.json"
    (repo / test).write_bytes(b"def test_a():\n    assert True\n")
    assert mr.measured_rev("run-c", [test], repo_root=repo)["reach_dirt"] == {}
    (repo / fixture).write_bytes(b'{"dirty": 1}\n')
    assert mr.measured_rev("run-l", [test, fixture], repo_root=repo)["reach_dirt"] == {}


def test_reach_dirt_seeds_from_landed_module_sibling_test(repo):
    _reach_repo(repo)
    (repo / "pkg" / "mod.py").write_bytes(b"X = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "mod")
    (repo / "pkg" / "mod.py").write_bytes(b"X = 2\n")
    (repo / "pkg" / "tests" / "fixtures" / "data.json").write_bytes(b'{"dirty": 1}\n')
    out = mr.measured_rev("run-m", ["pkg/mod.py"], repo_root=repo)
    assert list(out["reach_dirt"]) == []
    (repo / "pkg" / "tests" / "test_mod.py").write_bytes(b"def test_m():\n    pass\n")
    _git(repo, "add", "pkg/tests/test_mod.py")
    _git(repo, "commit", "-q", "-m", "sibling")
    out = mr.measured_rev("run-m2", ["pkg/mod.py"], repo_root=repo)
    assert list(out["reach_dirt"]) == ["pkg/tests/fixtures/data.json"]


def test_refuses_when_no_head(tmp_path):
    _git(tmp_path, "init", "-q")
    with pytest.raises(mr.MeasuredRevRefused):
        mr.measured_rev("run-5", ["a.txt"], repo_root=tmp_path)


def test_refuses_unsupported_filter(repo):
    (repo / ".gitattributes").write_text("*.pin filter=unmodelled\n")
    (repo / "a.pin").write_bytes(b"x\r\n")
    with pytest.raises(mr.MeasuredRevRefused):
        mr.measured_rev("run-6", ["a.pin"], repo_root=repo)


@pytest.mark.parametrize("autocrlf", ["true", "false"])
def test_crlf_pinned_cmd_is_measured_to_the_blob_git_records(repo, autocrlf):
    (repo / ".gitattributes").write_text("*.cmd text eol=crlf\n")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-q", "-m", "pin")
    _git(repo, "config", "core.autocrlf", autocrlf)
    (repo / "claude-author.cmd").write_bytes(b"@echo off\r\nexit /b 0\r\n")
    out = mr.measured_rev("run-cmd", ["claude-author.cmd"], repo_root=repo)
    real = _git(repo, "hash-object", "--path=claude-author.cmd", "claude-author.cmd")
    assert out["blobs"]["claude-author.cmd"] == real
    assert _git(repo, "cat-file", "blob", real) == "@echo off\nexit /b 0"


def test_unparseable_py_is_refused_and_parseable_py_is_accepted(repo):
    (repo / "bad.py").write_bytes(b"def (:\n")
    (repo / "ok.py").write_bytes(b"x = 1\n")
    with pytest.raises(mr.MeasuredRevRefused, match="py-unparseable: bad.py"):
        mr.measured_rev("run-py", ["bad.py", "ok.py"], repo_root=repo)
    assert not measured_rev_record_path(repo, "run-py").exists()
    out = mr.measured_rev("run-py", ["ok.py"], repo_root=repo)
    assert out["paths"] == ["ok.py"]


def test_blob_equal_to_head_entry_is_not_rewritten_and_changed_blob_is(repo, monkeypatch):
    (repo / "same.txt").write_bytes(b"lf\n")
    _git(repo, "add", "same.txt")
    _git(repo, "commit", "-q", "-m", "same")
    (repo / "edit.txt").write_bytes(b"new\n")
    writes = []
    real = mr.write_object

    def spy(gitdir, kind, payload, **kw):
        writes.append((kind, payload))
        return real(gitdir, kind, payload, **kw)

    monkeypatch.setattr(mr, "write_object", spy)
    out = mr.measured_rev("run-same", ["same.txt", "edit.txt"], repo_root=repo)
    assert out["blobs"]["same.txt"] == _tree(repo, "HEAD")["same.txt"]
    blob_payloads = [p for k, p in writes if k == b"blob"]
    assert blob_payloads == [b"new\n"]


def test_unmeasurable_reach_is_a_typed_refusal_and_writes_no_record(repo, monkeypatch):
    (repo / "edit.txt").write_bytes(b"new\n")

    def boom(*a, **k):
        raise RuntimeError("status unreadable")

    monkeypatch.setattr(mr, "foreign_dirt", boom)
    with pytest.raises(mr.MeasuredRevRefused, match="test reach"):
        mr.measured_rev("run-reach", ["edit.txt"], repo_root=repo)
    assert not measured_rev_record_path(repo, "run-reach").exists()
    assert mr._handler({"run_id": "run-reach", "paths": ["edit.txt"]}, repo)["refused"] == "measured-rev"


def _stage_manifest(repo, run_id, declared, row_writes):
    run_dir = repo / "scratch" / "warp" / run_id
    run_dir.mkdir(parents=True)
    manifest = {"review_declared_paths": declared, "rows": [{"id": "C1", "writes": row_writes}]}
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_measure_unions_the_runs_own_manifest_writes_with_the_given_paths(repo, monkeypatch):
    """An empty `paths` re-measures the run's landing set: a row appended after the declared list was fixed
    is carried; a dirty path the run never wrote stays out of the record."""
    _stage_manifest(repo, "run-landing", ["edit.txt"], ["edit.txt", "sub/deep.txt", "scratch/warp/x.json"])
    (repo / "edit.txt").write_bytes(b"new\n")
    (repo / "sub" / "deep.txt").write_bytes(b"deeper\n")
    (repo / "keep.txt").write_bytes(b"foreign\n")

    _no_spawn(monkeypatch)
    out = mr.measured_rev("run-landing", [], repo_root=repo)
    monkeypatch.undo()

    assert out["paths"] == ["edit.txt", "sub/deep.txt"]
    assert "keep.txt" not in out["blobs"]


def test_a_run_without_a_record_measures_exactly_the_given_paths(repo):
    (repo / "edit.txt").write_bytes(b"new\n")

    assert mr.measured_rev("run-bare", ["edit.txt"], repo_root=repo)["paths"] == ["edit.txt"]


def test_handler_measures_the_worktree_when_ipc_passes_the_git_dir(repo):
    """IPC keys this common_dir op on `.git`; the handler must still find HEAD and measure the worktree."""
    (repo / "edit.txt").write_bytes(b"new\n")
    out = mr._handler({"run_id": "run-gitdir", "paths": ["edit.txt"]}, repo / ".git")
    assert "error" not in out, out
    assert out["base_sha"] == _git(repo, "rev-parse", "HEAD").strip()


def test_crlf_cmd_pin_matches_git_checkin(repo):
    (repo / ".gitattributes").write_text("*.cmd text eol=crlf\n")
    (repo / "a.cmd").write_bytes(b"echo hello\r\n")
    out = mr.measured_rev("run-crlf-cmd", ["a.cmd"], repo_root=repo)
    expected = _git(repo, "hash-object", "--path=a.cmd", "a.cmd").strip()
    assert out["blobs"]["a.cmd"] == expected


def _cr_pinned_repo(repo):
    (repo / ".gitignore").write_text("build/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "ignore build")


def test_cr_bearing_path_is_measured_to_gits_own_blob(repo):
    _cr_pinned_repo(repo)
    (repo / "edit.txt").write_bytes(b"new\n")
    (repo / "loose.bin").write_bytes(b"a\r\nb\x00\r\n")
    out = mr.measured_rev("run-cr0", ["edit.txt", "loose.bin"], repo_root=repo)
    assert out["blobs"]["loose.bin"] == _git(repo, "hash-object", "--", "loose.bin").strip()


def test_ignored_untracked_cr_binary_in_the_paths_is_never_measured(repo):
    _cr_pinned_repo(repo)
    (repo / "edit.txt").write_bytes(b"new\n")
    (repo / "build").mkdir()
    (repo / "build" / "door.bin").write_bytes(b"\x7fELF\r\n\x00\r\n")
    out = mr.measured_rev("run-cr1", ["edit.txt", "build/door.bin"], repo_root=repo)
    assert out["paths"] == ["edit.txt"]
    assert "build/door.bin" not in out["blobs"] and "build/door.bin" not in out["removed"]
    assert "build/door.bin" not in _tree(repo, out["sha"])


def test_ignored_untracked_binary_in_the_run_write_set_is_never_measured(repo, monkeypatch):
    _cr_pinned_repo(repo)
    (repo / "edit.txt").write_bytes(b"new\n")
    (repo / "build").mkdir()
    (repo / "build" / "door.bin").write_bytes(b"\x7fELF\r\n\x00\r\n")
    monkeypatch.setattr(mr, "_run_landing_paths", lambda root, run_id: ["build/door.bin", "edit.txt"])
    out = mr.measured_rev("run-cr2", [], repo_root=repo)
    assert out["paths"] == ["edit.txt"]


def test_tracked_path_stays_measured_even_if_gitignore_matches_it(repo):
    _cr_pinned_repo(repo)
    (repo / "build").mkdir()
    (repo / "build" / "t.txt").write_bytes(b"one\n")
    _git(repo, "add", "-f", "build/t.txt")
    _git(repo, "commit", "-q", "-m", "tracked-ignored")
    (repo / "build" / "t.txt").write_bytes(b"two\n")
    out = mr.measured_rev("run-cr3", ["build/t.txt"], repo_root=repo)
    assert out["paths"] == ["build/t.txt"]


def _drop_only(monkeypatch, victim):
    real = mr._drop_unmeasurable
    monkeypatch.setattr(
        mr, "_drop_unmeasurable",
        lambda root, run_id, rels, spine: [r for r in real(root, run_id, rels, spine) if r != victim],
    )


def test_changed_declared_path_dropped_from_the_measure_is_refused_naming_it(repo, monkeypatch):
    (repo / "edit.txt").write_bytes(b"new\n")
    (repo / "sub" / "deep.txt").write_bytes(b"deeper\n")
    monkeypatch.setattr(mr, "_run_landing_paths", lambda root, run_id: ["edit.txt", "sub/deep.txt"])
    _drop_only(monkeypatch, "sub/deep.txt")
    with pytest.raises(mr.MeasuredRevRefused, match="changed but excluded from the measured image: sub/deep.txt"):
        mr.measured_rev("run-excl", [], repo_root=repo)


def test_unchanged_declared_path_dropped_from_the_measure_is_not_refused(repo, monkeypatch):
    (repo / "edit.txt").write_bytes(b"new\n")
    monkeypatch.setattr(mr, "_run_landing_paths", lambda root, run_id: ["edit.txt", "keep.txt"])
    _drop_only(monkeypatch, "keep.txt")
    assert mr.measured_rev("run-excl2", [], repo_root=repo)["paths"] == ["edit.txt"]


def test_withheld_declared_changed_path_is_excluded_and_not_refused(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_withhold
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    (repo / "edit.txt").write_bytes(b"new\n")
    (repo / "sub" / "deep.txt").write_bytes(b"deeper\n")
    monkeypatch.setattr(mr, "_run_landing_paths", lambda root, run_id: ["edit.txt", "sub/deep.txt"])
    home = record_dir(repo, "run-excl3")
    home.mkdir(parents=True, exist_ok=True)
    run_withhold.record(home, [{"path": "sub/deep.txt", "reason": "peer"}], "2026-11-04T00:00:00Z")
    assert mr.measured_rev("run-excl3", [], repo_root=repo)["paths"] == ["edit.txt"]


def test_withheld_path_is_removed_from_every_input(repo):
    from coordinator_core.ops.dispatch_emit import run_withhold
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _cr_pinned_repo(repo)
    (repo / "edit.txt").write_bytes(b"new\n")
    (repo / "loose.bin").write_bytes(b"a\r\nb\x00\r\n")
    home = record_dir(repo, "run-cr4")
    home.mkdir(parents=True, exist_ok=True)
    run_withhold.record(home, [{"path": "loose.bin", "reason": "per-machine product"}], "2026-11-04T00:00:00Z")
    out = mr.measured_rev("run-cr4", ["edit.txt", "loose.bin"], repo_root=repo)
    assert out["paths"] == ["edit.txt"]
    assert "loose.bin" not in out["removed"]


def _hash_object(repo, data: bytes) -> str:
    return subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=data, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.decode().strip()


def test_peer_hunks_in_a_declared_file_yield_a_split_overlay_candidate(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import hunk_provenance as hp

    (repo / "edit.txt").write_bytes(b"old\nown\npeer\n")
    own_only = _hash_object(repo, b"old\nown\n")
    monkeypatch.setattr(
        hp, "peer_split",
        lambda root, run, paths, **k: ({"edit.txt": {"blob": own_only, "owner": "run-p", "lines": "3"}}, {}),
    )
    out = mr.measured_rev("run-peer", ["edit.txt"], repo_root=repo)
    assert _tree(repo, out["sha"])["edit.txt"] == out["blobs"]["edit.txt"] != own_only
    assert _tree(repo, out["overlay_sha"])["edit.txt"] == own_only
    assert _tree(repo, out["overlay_sha"])["keep.txt"] == _tree(repo, out["sha"])["keep.txt"]
    assert out["peer_hunks"] == {"edit.txt": {"owner": "run-p", "lines": "3", "split": True}}
    assert json.loads(measured_rev_record_path(repo, "run-peer").read_text())["overlay_sha"] == out["overlay_sha"]
    assert out["own_blobs"] == {"edit.txt": own_only}
    assert json.loads(measured_rev_record_path(repo, "run-peer").read_text())["own_blobs"] == out["own_blobs"]


def test_landing_key_covers_own_blobs_and_is_unchanged_without_them():
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    base = {"blobs": {"a": "1"}, "base_sha": "b", "sha": "s"}
    with_a = {**base, "own_blobs": {"a": "2"}}
    with_b = {**base, "own_blobs": {"a": "3"}}
    assert cov.landing_key(with_a) != cov.landing_key(with_b)
    assert cov.landing_key(with_a) != cov.landing_key(base)
    assert cov.landing_key({**base, "own_blobs": {}}) == cov.landing_key(base)


def test_unsplittable_peer_hunks_are_named_without_an_overlay_candidate(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import hunk_provenance as hp

    (repo / "edit.txt").write_bytes(b"new\n")
    monkeypatch.setattr(
        hp, "peer_split", lambda root, run, paths, **k: ({}, {"edit.txt": {"owner": "run-p", "lines": "1"}}),
    )
    out = mr.measured_rev("run-peer2", ["edit.txt"], repo_root=repo)
    assert "overlay_sha" not in out
    assert out["peer_hunks"] == {"edit.txt": {"owner": "run-p", "lines": "1", "split": False}}


def test_a_file_only_the_run_changed_adds_no_peer_keys(repo):
    (repo / "edit.txt").write_bytes(b"new\n")
    out = mr.measured_rev("run-own", ["edit.txt"], repo_root=repo)
    assert "peer_hunks" not in out and "overlay_sha" not in out


def test_peer_split_over_many_unchanged_paths_stays_inside_the_brightline(repo):
    import time

    from coordinator_core.ops.dispatch_emit import hunk_provenance as hp

    paths = [f"many/f{i}.txt" for i in range(40)]
    (repo / "many").mkdir()
    for p in paths:
        (repo / p).write_bytes(("line\n" * 200).encode())
    start = time.process_time()
    split, unsettled = hp.peer_split(repo, "run-perf", paths)
    elapsed = time.process_time() - start
    assert (split, unsettled) == ({}, {})
    assert elapsed < 0.5


ASSET = "Content/GM_Showcase.uasset"


@pytest.fixture
def lfs_repo(repo):
    """A tracked asset under a clean-filter driver git models nowhere (`tr` stands in for git-lfs): the
    stored blob is the upper-cased bytes, so the worktree bytes never hash to it."""
    _git(repo, "config", "filter.lfs.clean", "tr a-z A-Z")
    _git(repo, "config", "filter.lfs.smudge", "cat")
    (repo / ".gitattributes").write_text("*.uasset filter=lfs\n")
    (repo / "Content").mkdir()
    (repo / ASSET).write_bytes(b"showcase\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "lfs asset")
    return repo


def _record_write_set(repo, run_id, writes):
    """Record `writes` as the run's whole declared write set."""
    _stage_manifest(repo, run_id, writes, writes)


def test_unchanged_lfs_asset_in_the_recorded_write_set_is_not_measured(lfs_repo):
    _record_write_set(lfs_repo, "run-lfs-union", [ASSET, "edit.txt"])
    (lfs_repo / "edit.txt").write_bytes(b"new\n")
    out = mr.measured_rev("run-lfs-union", ["edit.txt"], repo_root=lfs_repo)
    assert out["paths"] == ["edit.txt"]
    assert ASSET not in out["blobs"]
    assert json.loads(mr.touched_record_path(lfs_repo, "run-lfs-union").read_text()) == ["edit.txt"]


def test_unchanged_lfs_asset_in_the_write_set_is_admitted_by_the_handler(lfs_repo):
    _record_write_set(lfs_repo, "run-lfs-handler", [ASSET])
    (lfs_repo / "edit.txt").write_bytes(b"new\n")
    out = mr._handler({"run_id": "run-lfs-handler", "paths": ["edit.txt"]}, lfs_repo)
    assert "error" not in out, out
    assert out["sha"] and ASSET not in out["paths"]


def test_unchanged_lfs_asset_in_the_reach_set_and_write_set_is_admitted_and_still_reach_scanned(lfs_repo, monkeypatch):
    _reach_repo(lfs_repo)
    asset = "pkg/tests/fixtures/big.uasset"
    (lfs_repo / asset).write_bytes(b"fixture\n")
    _git(lfs_repo, "add", "-A")
    _git(lfs_repo, "commit", "-q", "-m", "fixture asset")
    test = "pkg/tests/test_a.py"
    _record_write_set(lfs_repo, "run-lfs-reach", [test, asset])
    (lfs_repo / test).write_bytes(b"def test_a():\n    assert True\n")
    seen = {}
    real = mr.foreign_dirt

    def spy(root, reach, landing):
        seen["reach"], seen["landing"] = set(reach), set(landing)
        return real(root, reach, landing)

    monkeypatch.setattr(mr, "foreign_dirt", spy)
    out = mr.measured_rev("run-lfs-reach", [test], repo_root=lfs_repo)
    assert out["paths"] == [test]
    assert asset not in out["blobs"] and asset not in out["removed"]
    assert out["reach_dirt"] == {}
    assert asset in seen["reach"] and asset in seen["landing"]


def test_declared_modified_lfs_asset_is_snapshotted_through_the_clean_filter(lfs_repo):
    _record_write_set(lfs_repo, "run-lfs-touched", [ASSET])
    (lfs_repo / ASSET).write_bytes(b"edited showcase\n")
    (lfs_repo / "edit.txt").write_bytes(b"new\n")
    out = mr.measured_rev("run-lfs-touched", ["edit.txt"], repo_root=lfs_repo)
    cleaned = _git(lfs_repo, "hash-object", ASSET)
    assert _git(lfs_repo, "rev-parse", f"{out['sha']}:{ASSET}") == cleaned
    assert cleaned != _git(lfs_repo, "rev-parse", f"HEAD:{ASSET}")
    assert out["blobs"][ASSET] == cleaned
    assert "filtered_head" not in out
    assert out["filtered_worktree"] == {ASSET: mr._blob_sha(b"edited showcase\n")}
    reply = mr._handler({"run_id": "run-lfs-touched", "paths": ["edit.txt"]}, lfs_repo)
    assert "error" not in reply, reply


def test_undeclared_modified_lfs_asset_still_refuses(lfs_repo):
    _record_write_set(lfs_repo, "run-lfs-undeclared", ["edit.txt"])
    (lfs_repo / ASSET).write_bytes(b"edited showcase\n")
    (lfs_repo / "edit.txt").write_bytes(b"new\n")
    with pytest.raises(mr.MeasuredRevRefused, match="verified unchanged HEAD blob"):
        mr.measured_rev("run-lfs-undeclared", [ASSET, "edit.txt"], repo_root=lfs_repo)
    reply = mr._handler({"run_id": "run-lfs-undeclared", "paths": [ASSET, "edit.txt"]}, lfs_repo)
    assert reply["refused"] == "measured-rev"


def test_declared_modified_lfs_asset_drift_is_spawn_free(lfs_repo, monkeypatch):
    _record_write_set(lfs_repo, "run-lfs-drift", [ASSET])
    (lfs_repo / ASSET).write_bytes(b"edited showcase\n")
    recorded = mr.measured_rev("run-lfs-drift", [ASSET], repo_root=lfs_repo)
    assert recorded["blobs"][ASSET] == _git(lfs_repo, "hash-object", ASSET)
    run_dir = measured_rev_record_path(lfs_repo, "run-lfs-drift").parent
    _no_spawn(monkeypatch)
    assert mr.measured_rev_drift(run_dir, lfs_repo) == []
    (lfs_repo / ASSET).write_bytes(b"edited again\n")
    assert mr.measured_rev_drift(run_dir, lfs_repo) == [ASSET]
    (lfs_repo / ASSET).unlink()
    assert mr.measured_rev_drift(run_dir, lfs_repo) == [ASSET]


def test_declared_new_lfs_asset_without_head_entry_is_snapshotted(lfs_repo):
    fresh = "Content/New.uasset"
    _record_write_set(lfs_repo, "run-lfs-new", [fresh])
    (lfs_repo / fresh).write_bytes(b"brand new\n")
    out = mr.measured_rev("run-lfs-new", ["edit.txt"], repo_root=lfs_repo)
    assert _git(lfs_repo, "rev-parse", f"{out['sha']}:{fresh}") == _git(lfs_repo, "hash-object", fresh)
    assert out["filtered_worktree"] == {fresh: mr._blob_sha(b"brand new\n")}


def test_declared_modified_lfs_asset_is_hashed_when_head_advances_during_the_proof(lfs_repo, monkeypatch):
    _record_write_set(lfs_repo, "run-lfs-head-moved", [ASSET])
    (lfs_repo / ASSET).write_bytes(b"edited showcase\n")
    real = mr.head_sha
    seen = {"n": 0}

    def advance(root, fresh=False):
        seen["n"] += 1
        sha = real(root, fresh=fresh)
        if seen["n"] > 1:
            return "f" * 40
        return sha

    monkeypatch.setattr(mr, "head_sha", advance)
    out = mr.measured_rev("run-lfs-head-moved", [ASSET], repo_root=lfs_repo)
    assert out["blobs"][ASSET] == _git(lfs_repo, "hash-object", ASSET)
    assert "filtered_head" not in out


@pytest.fixture
def filtered_asset(repo):
    name = "asset.uasset"
    asset = repo / name
    (repo / ".gitattributes").write_bytes(b"*.uasset filter=lfs -text\n")
    _git(repo, "config", "filter.lfs.clean", "")
    _git(repo, "config", "filter.lfs.process", "")
    _git(repo, "config", "filter.lfs.required", "false")
    payload = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 123\n"
    asset.write_bytes(payload)
    older = time.time() - 2
    os.utime(asset, (older, older))
    _git(repo, "add", ".gitattributes", name)
    _git(repo, "commit", "-qm", "asset")
    return name


def test_clean_filtered_path_reuses_head_blob_through_drift(repo, filtered_asset, monkeypatch):
    name = filtered_asset
    expected = _git(repo, "rev-parse", f"HEAD:{name}")
    _no_spawn(monkeypatch)
    result = mr.measured_rev("filtered", [name], repo_root=repo)
    assert result["paths"] == [name]
    assert result["blobs"] == {name: expected}
    assert result["filtered_head"] == [name]
    assert mr.measured_rev_drift(measured_rev_record_path(repo, "filtered").parent, repo) == []
    monkeypatch.undo()
    assert _git(repo, "rev-parse", f'{result["sha"]}:{name}') == expected


@pytest.mark.parametrize("change", ["worktree", "staged"])
def test_dirty_filtered_path_refuses_measurement_and_blocks_drift(repo, filtered_asset, change):
    name = filtered_asset
    mr.measured_rev("clean", [name], repo_root=repo)
    asset = repo / name
    asset.write_bytes(asset.read_bytes().replace(b"size 123", b"size 456"))
    if change == "staged":
        _git(repo, "add", name)
    with pytest.raises(mr.MeasuredRevRefused, match="verified unchanged HEAD blob"):
        mr.measured_rev("dirty", [name], repo_root=repo)
    assert mr.measured_rev_drift(measured_rev_record_path(repo, "clean").parent, repo) == [name]


def test_drift_of_a_filtered_path_whose_head_moved_is_reported_without_spawning(repo, filtered_asset, monkeypatch):
    name = filtered_asset
    mr.measured_rev("moved", [name], repo_root=repo)
    (repo / "edit.txt").write_bytes(b"other\n")
    _git(repo, "commit", "-qam", "unrelated")
    asset = repo / name
    asset.write_bytes(asset.read_bytes().replace(b"size 123", b"size 456"))
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", "asset moved")
    _no_spawn(monkeypatch)
    assert mr.measured_rev_drift(measured_rev_record_path(repo, "moved").parent, repo) == [name]


def test_clean_filtered_path_without_a_head_entry_is_refused(repo, filtered_asset):
    fresh = "new.uasset"
    (repo / fresh).write_bytes(b"new asset\n")
    with pytest.raises(mr.MeasuredRevRefused, match="filter"):
        mr.measured_rev("no-head-entry", [fresh], repo_root=repo)


def test_a_skipped_unchanged_asset_is_neither_touched_nor_a_landing_set_mismatch(lfs_repo):
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    _record_write_set(lfs_repo, "run-lfs-verdict", [ASSET, "edit.txt"])
    (lfs_repo / "edit.txt").write_bytes(b"new\n")
    out = mr.measured_rev("run-lfs-verdict", ["edit.txt"], repo_root=lfs_repo)
    assert ASSET not in mr.touched_paths(lfs_repo, "run-lfs-verdict")
    assert cov._touched_left(lfs_repo, "run-lfs-verdict", out) == []
    assert cov.check_verdict(lfs_repo, "run-lfs-verdict", out).verdict == "missing"
    assert cov._touched_left(lfs_repo, "run-lfs-verdict", {**out, "touched": ["edit.txt", ASSET]}) == [ASSET]


def test_git_path_is_dropped_with_advisory_and_real_paths_measured(repo, capsys):
    (repo / "edit.txt").write_bytes(b"new\n")
    out = mr.measured_rev("run-git", [".git/HEAD", "edit.txt"], repo_root=repo)
    assert out["paths"] == ["edit.txt"]
    assert out["dropped_git_paths"] == [".git/HEAD"]
    assert "dropped_git_paths" not in mr.measured_rev("run-git0", ["edit.txt"], repo_root=repo)
    assert ".git/HEAD" in capsys.readouterr().err


def test_git_path_drop_is_case_insensitive_and_other_refusals_stay(repo):
    (repo / "edit.txt").write_bytes(b"new\n")
    out = mr.measured_rev("run-git2", ["sub/.GIT/config", "edit.txt"], repo_root=repo)
    assert out["dropped_git_paths"] == ["sub/.GIT/config"]
    with pytest.raises(mr.MeasuredRevRefused):
        mr.measured_rev("run-git3", [".git/HEAD", "../outside.txt"], repo_root=repo)


def _undetermined_peer_split(monkeypatch):
    from coordinator_core.ops.dispatch_emit import hunk_provenance as hp

    def fake(root, run_id, paths, **kw):
        kw["undetermined"].extend(paths)
        return {}, {}

    monkeypatch.setattr(hp, "peer_split", fake)


def test_unheld_undetermined_path_is_refused_never_mapped_to_the_head_blob(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import hunk_provenance as hp

    (repo / "edit.txt").write_bytes(b"new\n")
    _undetermined_peer_split(monkeypatch)
    monkeypatch.setattr(hp, "_other_writer", lambda *a, **k: True)
    with pytest.raises(mr.MeasuredRevRefused, match="edit.txt"):
        mr.measured_rev("run-unheld", ["edit.txt"], repo_root=repo)


def test_unheld_undetermined_path_no_other_writer_lands_the_worktree_blob(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import hunk_provenance as hp

    (repo / "edit.txt").write_bytes(b"new\n")
    _undetermined_peer_split(monkeypatch)
    monkeypatch.setattr(hp, "_other_writer", lambda *a, **k: False)
    out = mr.measured_rev("run-unheld", ["edit.txt"], repo_root=repo)
    assert out["blobs"]["edit.txt"] == commit._checkin_blob_sha_read(repo, "edit.txt")
    assert "unattributable_hunks" not in out


def test_unheld_undetermined_path_the_journal_records_lands_whole(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import own_delta_live

    (repo / "edit.txt").write_bytes(b"new\n")
    _undetermined_peer_split(monkeypatch)
    monkeypatch.setattr(own_delta_live, "own_blob", lambda root, run_id, p: None)
    monkeypatch.setattr(mr, "_journal_records_write", lambda root, run_id, p: True)
    out = mr.measured_rev("run-journaled", ["edit.txt"], repo_root=repo)
    assert out["blobs"]["edit.txt"] == commit._checkin_blob_sha_read(repo, "edit.txt")
    assert _tree(repo, out["sha"])["edit.txt"] == out["blobs"]["edit.txt"] != _tree(repo, "HEAD")["edit.txt"]
