"""The fixed per-round floor of a publish: warm-mirror seeding, cross-volume store adopt, one rev-parse per sha,
one toplevel probe per directory, one `ls-files` per row, and a logged door-rebuild skip."""
from __future__ import annotations

import errno
import os
import shutil
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinator_core.testing import git_setup

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_round_fixed_floor_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _git(*args: str, cwd: Path) -> str:
    return git_setup.run(
        ["git", "-c", "user.email=t@agent-klabauter.test", "-c", "user.name=T", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd), capture_output=True, text=True, check=True, creationflags=_NO_WINDOW,
    ).stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", "candidate", cwd=path)
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    _git("add", "-A", cwd=path)
    _git("commit", "-q", "-m", "one", cwd=path)
    return path


def _spy_spawns(monkeypatch) -> "list[list[str]]":
    calls: "list[list[str]]" = []
    real = subprocess.run

    def spy(cmd, *a, **k):
        calls.append([str(c) for c in cmd])
        return real(cmd, *a, **k)

    monkeypatch.setattr(publish.subprocess, "run", spy)
    return calls


def _registry(monkeypatch, tmp_path: Path, remote: str, warm: "Path | None") -> None:
    from coordinator_core import machine_resolver, publish_round

    values = {
        publish_round.SCRATCH_ROOT_KEY: str(tmp_path / "scratch"),
        "publish.mirrors.klab.remote": remote,
        "publish.mirrors.klab.track_ref": "origin/candidate",
    }
    if warm is not None:
        values["publish.mirrors.klab.path"] = str(warm)
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: values.get(key))
    monkeypatch.delenv(publish_round.ROUND_ENV, raising=False)


def _origin_with_warm_mirror(tmp_path: Path) -> "tuple[Path, Path, Path]":
    seed = _init_repo(tmp_path / "seed")
    bare = tmp_path / "origin.git"
    _git("clone", "-q", "--bare", "--no-local", str(seed), str(bare), cwd=tmp_path)
    warm = tmp_path / "warm"
    _git("clone", "-q", "-b", "candidate", str(bare), str(warm), cwd=tmp_path)
    return seed, bare, warm


def _record_streaming(monkeypatch) -> "list[tuple[str, ...]]":
    calls: "list[tuple[str, ...]]" = []
    real = publish._run_git_streaming

    def recording(*args, **kwargs):
        calls.append(tuple(args))
        return real(*args, **kwargs)

    monkeypatch.setattr(publish, "_run_git_streaming", recording)
    return calls


def test_a_warm_mirror_seeds_the_round_mirror_without_a_network_clone(monkeypatch, tmp_path):
    from coordinator_core import publish_round

    seed, bare, warm = _origin_with_warm_mirror(tmp_path)
    (seed / "b.txt").write_text("b\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "two", cwd=seed)
    _git("push", "-q", str(bare), "candidate", cwd=seed)
    tip = _git("rev-parse", "HEAD", cwd=seed)
    _registry(monkeypatch, tmp_path, bare.as_uri(), warm)
    calls = _record_streaming(monkeypatch)

    with publish_round.round_dir():
        publish._clone_round_mirrors(["klab"], None)
        dest = publish_round.mirror_dest("klab")
        assert _git("rev-parse", "HEAD", cwd=dest) == tip
        assert (dest / "b.txt").is_file()
        assert _git("remote", "get-url", "origin", cwd=dest) == bare.as_uri()

    clones = [c for c in calls if c[0] == "clone"]
    assert [c[-2] for c in clones] == [str(warm)]
    assert not any(bare.as_uri() in c for c in clones)


def test_without_a_warm_mirror_the_round_mirror_clones_from_the_remote(monkeypatch, tmp_path):
    from coordinator_core import publish_round

    _seed, bare, _warm = _origin_with_warm_mirror(tmp_path)
    _registry(monkeypatch, tmp_path, bare.as_uri(), None)
    calls = _record_streaming(monkeypatch)

    with publish_round.round_dir():
        publish._clone_round_mirrors(["klab"], None)
        assert (publish_round.mirror_dest("klab") / "a.txt").is_file()

    assert [c[-2] for c in calls if c[0] == "clone"] == [bare.as_uri()]


def test_a_diverged_warm_mirror_is_forced_onto_the_remote_tip_by_one_warm_clone(monkeypatch, tmp_path):
    from coordinator_core import publish_round

    seed, bare, warm = _origin_with_warm_mirror(tmp_path)
    (warm / "local-only.txt").write_text("x\n", encoding="utf-8")
    _git("add", "-A", cwd=warm)
    _git("commit", "-q", "-m", "diverged", cwd=warm)
    (seed / "b.txt").write_text("b\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "two", cwd=seed)
    _git("push", "-q", str(bare), "candidate", cwd=seed)
    tip = _git("rev-parse", "HEAD", cwd=seed)
    _registry(monkeypatch, tmp_path, bare.as_uri(), warm)
    calls = _record_streaming(monkeypatch)

    with publish_round.round_dir():
        publish._clone_round_mirrors(["klab"], None)
        dest = publish_round.mirror_dest("klab")
        assert _git("rev-parse", "HEAD", cwd=dest) == tip
        assert not (dest / "local-only.txt").exists()

    assert [c[-2] for c in calls if c[0] == "clone"] == [str(warm)]


def test_an_unusable_warm_mirror_falls_back_to_the_remote_clone(monkeypatch, tmp_path):
    from coordinator_core import publish_round

    _seed, bare, warm = _origin_with_warm_mirror(tmp_path)
    shutil.rmtree(warm / ".git" / "objects")
    _registry(monkeypatch, tmp_path, bare.as_uri(), warm)
    calls = _record_streaming(monkeypatch)

    with publish_round.round_dir():
        publish._clone_round_mirrors(["klab"], None)
        assert (publish_round.mirror_dest("klab") / "a.txt").is_file()

    assert [c[-2] for c in calls if c[0] == "clone"] == [str(warm), bare.as_uri()]


def _cross_volume_replace(monkeypatch, store_root: Path) -> None:
    from coordinator_core.percolate import shadow_store

    real = shadow_store.os.replace

    def replace(src, dst, *a, **k):
        if Path(dst).parent == store_root and Path(src).parent != store_root:
            raise OSError(errno.EXDEV, "cannot move across disk drive")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(shadow_store.os, "replace", replace)


def _extracted_tree(tmp_path: Path) -> Path:
    tree = tmp_path / "round" / "shadow"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "f.txt").write_text("f\n", encoding="utf-8")
    return tree


def test_a_cross_volume_store_adopt_lands_by_copy_and_the_next_round_hits(monkeypatch, tmp_path):
    from coordinator_core.percolate.shadow_store import ShadowStore

    store = ShadowStore(tmp_path / "top", root=tmp_path / "store")
    key = store.key(tmp_path / "top", "a" * 40, ["x"])
    _cross_volume_replace(monkeypatch, store.root)

    extracted = _extracted_tree(tmp_path)

    entry = store.adopt(key, extracted)

    assert store.lookup(key) == entry
    assert (entry / "sub" / "f.txt").read_text(encoding="utf-8") == "f\n"
    assert not extracted.exists()
    assert not [p for p in store.root.iterdir() if p.name.startswith(".adopt-copy-")]


def test_a_non_volume_adopt_failure_is_still_refused(monkeypatch, tmp_path):
    from coordinator_core.percolate import shadow_store
    from coordinator_core.percolate.shadow_store import ShadowStore, ShadowStoreError

    store = ShadowStore(tmp_path / "top", root=tmp_path / "store")
    key = store.key(tmp_path / "top", "b" * 40, ["x"])

    def denied(src, dst, *a, **k):
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(shadow_store.os, "replace", denied)

    with pytest.raises(ShadowStoreError):
        store.adopt(key, _extracted_tree(tmp_path))
    assert store.lookup(key) is None


def test_n_rows_at_one_sha_spawn_one_rev_parse_and_each_dir_one_toplevel_probe(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    dirs = []
    for i in range(6):
        d = repo / f"row{i}"
        d.mkdir()
        dirs.append(d)
    sha = _git("rev-parse", "HEAD", cwd=repo)
    publish._ANCHOR_TOPLEVEL_CACHE.clear()
    publish._RESOLVED_FULL_SHAS.clear()
    calls = _spy_spawns(monkeypatch)

    for d in dirs:
        publish._resolve_ref_once(repo, sha)
        publish._git_toplevel_and_prefix(d)
        publish._scoped_engine_stamp_sha(d, sha, out=__import__("io").StringIO())
        publish._git_toplevel_and_prefix(d)

    rev_parse = [c for c in calls if "rev-parse" in c]
    assert sum(1 for c in rev_parse if c[-1] == sha) == 1
    assert sum(1 for c in rev_parse if "--show-toplevel" in c) == len(dirs)


def test_a_symbolic_ref_is_resolved_afresh_each_time(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    first = publish._resolve_ref_once(repo, "HEAD").stdout
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "two", cwd=repo)
    assert publish._resolve_ref_once(repo, "HEAD").stdout != first


def test_end_of_run_gates_list_each_row_once(monkeypatch, tmp_path):
    rows = []
    for name in ("row-a", "row-b"):
        src = _init_repo(tmp_path / name)
        rows.append(SimpleNamespace(source_dir=src, allowlist=""))
    calls: "list[tuple]" = []
    real = publish._git_capture

    def counting(root, *args):
        calls.append((str(root), *args))
        return real(root, *args)

    monkeypatch.setattr(publish, "_git_capture", counting)
    publish._tracked_listing_memo_begin()
    try:
        for _gate in ("private-name", "live-identifier", "repo-key"):
            for row in rows:
                publish._row_payload_files(row, None)
    finally:
        publish._tracked_listing_memo_end()

    assert [c for c in calls if "ls-files" in c].__len__() == len(rows)


def _door_union(tmp_path: Path, monkeypatch, *, current: bool):
    repo = tmp_path / "dest"
    union = tmp_path / "union"
    repo.mkdir()
    union.mkdir()
    monkeypatch.setattr(publish, "_seed_union_from_head", lambda *a, **k: [])
    door = union / publish._DOOR_DIR_REL
    door.mkdir(parents=True)
    (door / "door.c").write_text("c\n", encoding="utf-8")
    monkeypatch.setattr(publish, "_door_provenance_matches_sources", lambda *a: current)
    return repo, union


def test_a_door_current_at_head_is_not_rebuilt_and_a_stale_one_is(monkeypatch, tmp_path):
    repo, union = _door_union(tmp_path, monkeypatch, current=True)
    monkeypatch.setattr(publish, "_validate_door_artifact_stamps", lambda stamp, read: None)
    assert publish._door_current_at_head(repo, union, "sha:abc") is True
    assert publish._door_current_at_head(repo, union, None) is False

    monkeypatch.setattr(publish, "_door_provenance_matches_sources", lambda *a: False)
    assert publish._door_current_at_head(repo, union, "sha:abc") is False

    monkeypatch.setattr(publish, "_door_provenance_matches_sources", lambda *a: True)

    def stale(stamp, read):
        raise RuntimeError("does not attest engine stamp")

    monkeypatch.setattr(publish, "_validate_door_artifact_stamps", stale)
    assert publish._door_current_at_head(repo, union, "sha:abc") is False


@pytest.mark.parametrize("case", ["behind", "ahead", "diverged"])
def test_the_warm_seed_clone_writes_no_worktree_and_ends_clean_at_the_remote_tip(monkeypatch, tmp_path, case):
    from coordinator_core import publish_round

    seed, bare, warm = _origin_with_warm_mirror(tmp_path)
    if case in ("ahead", "diverged"):
        (warm / "local-only.txt").write_text("x\n", encoding="utf-8")
        _git("add", "-A", cwd=warm)
        _git("commit", "-q", "-m", "local", cwd=warm)
    if case in ("behind", "diverged"):
        (seed / "b.txt").write_text("b\n", encoding="utf-8")
        _git("add", "-A", cwd=seed)
        _git("commit", "-q", "-m", "two", cwd=seed)
        _git("push", "-q", str(bare), "candidate", cwd=seed)
    tip = _git("rev-parse", f"refs/heads/candidate", cwd=bare)
    _registry(monkeypatch, tmp_path, bare.as_uri(), warm)
    seen: "list[tuple[tuple[str, ...], dict]]" = []
    after_clone: "list[list[str]]" = []
    real = publish._run_git_streaming

    def recording(*args, **kwargs):
        seen.append((args, kwargs))
        proc = real(*args, **kwargs)
        if args[0] == "clone":
            dest_ = Path(args[-1])
            after_clone.append([p.name for p in dest_.iterdir() if p.name != ".git"])
        return proc

    monkeypatch.setattr(publish, "_run_git_streaming", recording)

    with publish_round.round_dir():
        publish._clone_round_mirrors(["klab"], None)
        dest = publish_round.mirror_dest("klab")
        assert _git("rev-parse", "HEAD", cwd=dest) == tip
        assert _git("status", "--porcelain", cwd=dest) == ""
        assert (dest / "a.txt").is_file() and not (dest / "local-only.txt").exists()
        assert _git("config", "checkout.workers", cwd=dest) == str(max(1, (os.cpu_count() or 2) // 2))

    assert after_clone == [[]]
    steps = [args for args, _kw in seen]
    assert "--no-checkout" in steps[0]
    assert [s[2] for s in steps[1:]] == ["remote", "fetch", "checkout"]
    assert not any("reset" in s for s in steps)
    assert all(kw.get("growth_root") == Path(args[-1] if args[0] == "clone" else args[1]) for args, kw in seen)
