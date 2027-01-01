"""The per-row staging-seed leg shares parsed git tree objects across a round's rows.

Every row of a round walks the same pinned commit's top trees to find each staged file's source blob.
Parsing them once per row made the tree reads grow with the row count; one shared parse cache keeps
them to a constant for the shared directories plus one per row, with an identical seed manifest.

Run: python -m pytest coordinator/bin/tests/test_publish_row_staging_cut.py -q
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinator_core.testing import git_setup

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_ROWS = 8


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_row_staging_cut_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()
publish._bootstrap_engine()


def _git(repo: Path, *args: str) -> str:
    result = git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        capture_output=True, check=True, text=True, creationflags=_NO_WINDOW,
    )
    return result.stdout.strip()


def _write(root: Path, files: "dict[str, str]") -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))


@pytest.fixture(autouse=True)
def _fresh_cache():
    publish._ROW_TREE_PARSE_CACHE.clear()
    yield
    publish._ROW_TREE_PARSE_CACHE.clear()


def _build_world(tmp_path, monkeypatch, per_row: int) -> SimpleNamespace:
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q")
    row_files = {f"pkg/row{i}/f{j}.py": f"v = {i}.{j}\n" for i in range(_ROWS) for j in range(per_row)}
    _write(src, row_files)
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "one")
    sha = _git(src, "rev-parse", "HEAD")
    dest = tmp_path / "dest"
    dest.mkdir()
    _git(dest, "init", "-q")
    monkeypatch.setattr(publish, "_dest_repo_root", lambda _d: dest)
    monkeypatch.setattr(publish, "_resolve_show_toplevel", lambda _p: str(src))
    monkeypatch.setattr(publish, "_round_pin_source_sha", lambda *a, **k: sha)
    monkeypatch.setattr(publish, "_gate_state_dir", lambda _git_dir: tmp_path / "gate-state")
    return SimpleNamespace(src=src, dest=dest, tmp=tmp_path, sha=sha, per_row=per_row)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return _build_world(tmp_path, monkeypatch, 3)


def _target(w, i: int) -> SimpleNamespace:
    return SimpleNamespace(
        name=f"row{i}", dest_dir=w.dest / f"row{i}", source_dir=w.src / "pkg" / f"row{i}",
        mode="mirror", source_map="", allowlist="",
    )


def _stage_row(w, i: int) -> Path:
    staging = w.tmp / "staging" / f"row{i}"
    _write(staging, {f"f{j}.py": f"v = {i}.{j}\n" for j in range(w.per_row)})
    return staging


def _snapshot_all(w) -> "list[dict]":
    manifests = []
    for i in range(_ROWS):
        manifest, why = publish._snapshot_staging_seed(
            _target(w, i), _stage_row(w, i), signature="sig", round_pinned_shas={}, carry=None,
            renamed_dsts=frozenset(),
        )
        assert why == "" and manifest is not None
        manifests.append(manifest)
    return manifests


def _count_tree_reads(monkeypatch) -> "list[str]":
    from coordinator_core.git import git_objects

    reads: "list[str]" = []
    real = git_objects.read_object

    def counting(common, sha):
        reads.append(sha)
        return real(common, sha)

    monkeypatch.setattr(git_objects, "read_object", counting)
    return reads


def test_tree_reads_over_n_rows_stay_below_the_unshared_per_row_count(world, monkeypatch):
    reads = _count_tree_reads(monkeypatch)
    shared = _snapshot_all(world)
    shared_reads = len(reads)

    publish._ROW_TREE_PARSE_CACHE.clear()
    monkeypatch.setattr(publish, "_row_tree_lookup", lambda: publish._cached_tree_lookup())
    reads.clear()
    unshared = _snapshot_all(world)
    unshared_reads = len(reads)

    def _no_mtime(manifests):
        return [{rel: [e[0], *e[2:]] for rel, e in m.items()} for m in manifests]

    assert _no_mtime(shared) == _no_mtime(unshared)
    assert all(e[4] for m in shared for e in m.values())
    assert unshared_reads >= 3 * _ROWS
    assert shared_reads <= unshared_reads - 2 * (_ROWS - 1)
    assert shared_reads <= _ROWS + 3


def test_the_shared_cache_is_dropped_whole_past_its_cap(monkeypatch):
    monkeypatch.setattr(publish, "_ROW_TREE_PARSE_CACHE_MAX", 2)
    for n in range(3):
        publish._ROW_TREE_PARSE_CACHE[("c", str(n))] = None
    publish._row_tree_lookup()
    assert publish._ROW_TREE_PARSE_CACHE == {}


def test_a_staged_symlink_still_refuses_the_snapshot(world):
    staging = _stage_row(world, 0)
    try:
        os.symlink(staging / "f0.py", staging / "link.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    manifest, why = publish._snapshot_staging_seed(
        _target(world, 0), staging, signature="sig", round_pinned_shas={}, carry=None, renamed_dsts=frozenset()
    )
    assert manifest is None and why == "staging holds a symlink"


def _count_round(tmp_path, monkeypatch, name: str, per_row: int) -> "tuple[dict, int]":
    root = tmp_path / name
    root.mkdir()
    w = _build_world(root, monkeypatch, per_row)
    spawns: "list[object]" = []
    mkdirs: "list[object]" = []
    real_popen = subprocess.Popen
    real_mkdir = Path.mkdir

    def counting_popen(*a, **k):
        spawns.append(a[0] if a else k.get("args"))
        return real_popen(*a, **k)

    def counting_mkdir(self, *a, **k):
        mkdirs.append(self)
        return real_mkdir(self, *a, **k)

    stagings = [_stage_row(w, i) for i in range(_ROWS)]
    reads = _count_tree_reads(monkeypatch)
    publish._ROW_TREE_PARSE_CACHE.clear()
    manifests = []
    with monkeypatch.context() as ctx:
        ctx.setattr(subprocess, "Popen", counting_popen)
        ctx.setattr(Path, "mkdir", counting_mkdir)
        for i in range(_ROWS):
            manifest, why = publish._snapshot_staging_seed(
                _target(w, i), stagings[i], signature="sig", round_pinned_shas={}, carry=None,
                renamed_dsts=frozenset(),
            )
            assert why == "" and manifest is not None
            manifests.append(manifest)
    return {"spawns": len(spawns), "mkdirs": len(mkdirs), "reads": len(reads)}, sum(len(m) for m in manifests)


def test_per_file_cost_does_not_grow_with_the_files_per_row(tmp_path, monkeypatch):
    small, small_files = _count_round(tmp_path, monkeypatch, "small", 4)
    large, large_files = _count_round(tmp_path, monkeypatch, "large", 64)

    assert large_files == 16 * small_files
    assert small["spawns"] == 0 and large["spawns"] == 0
    assert large["mkdirs"] - small["mkdirs"] <= _ROWS
    assert large["reads"] <= small["reads"]


def test_the_seed_tree_holds_the_staged_bytes(world):
    staging = _stage_row(world, 0)
    manifest, why = publish._snapshot_staging_seed(
        _target(world, 0), staging, signature="sig", round_pinned_shas={}, carry=None, renamed_dsts=frozenset()
    )
    assert why == "" and manifest is not None
    row_dir = publish._staging_seed_row_dir(_target(world, 0), world.dest)
    tree = row_dir / world.sha / "tree"
    assert {p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()} == set(manifest)
    assert all((tree / rel).read_bytes() == (staging / rel).read_bytes() for rel in manifest)


def test_the_sweep_timing_line_carries_cpu_total_and_spawns(tmp_path, monkeypatch, capsys):
    engine = SimpleNamespace(
        resolve_target=lambda _store, _name: {},
        run_percolate=lambda *a, **k: {"visited_files": ["a", "b", "c"], "guard_results": [], "changed_files": None},
    )
    ctx = SimpleNamespace(engine_agent_klabauter=engine, store=object())
    monkeypatch.setattr(publish, "_compute_effective_source_count", lambda *a, **k: 0)
    monkeypatch.setattr(publish, "_dest_prefix_for", lambda _d: "")
    target = SimpleNamespace(name="row0", dest_dir=tmp_path)
    publish.dispatch_percolate_post_rsync(ctx, tmp_path / "store.yaml", target, tmp_path)
    line = next(ln for ln in capsys.readouterr().out.splitlines() if "content_transform_sweep" in ln)
    assert "cpu_total=" in line and "spawns=" in line and "files=" in line
    assert "parent=dispatch_percolate_post_rsync" in line


def _stored_shadow(tmp_path, pathspec):
    from coordinator_core.percolate.shadow_store import COMPLETE_MARKER

    store_root = tmp_path / "store"
    entry = store_root / "prev"
    entry.mkdir(parents=True)
    (entry / COMPLETE_MARKER).write_text("", encoding="utf-8")
    (entry / publish._SHADOW_SOURCE_NAME).write_text(
        '{"sha": "' + "a" * 40 + '", "pathspec": ' + json.dumps(pathspec) + "}", encoding="utf-8"
    )
    return SimpleNamespace(root=store_root), entry


def test_shadow_seed_filters_the_diff_to_the_pathspec_in_python(tmp_path, monkeypatch):
    store, _entry = _stored_shadow(tmp_path, ["keep"])
    outside = [f"M\0other/f{i}\0" for i in range(publish._SHADOW_SEED_MAX_CHANGES + 5)]
    stdout = ("M\0keep/a.txt\0" + "".join(outside)).encode()
    seen = {}
    monkeypatch.setattr(
        publish.subprocess, "run",
        lambda argv, **kw: seen.update(argv=argv) or SimpleNamespace(returncode=0, stdout=stdout),
    )
    claimed = []
    monkeypatch.setattr(publish, "_claim_unheld_tree", lambda src, dest: claimed.append(src) or False)
    assert publish._seed_shadow_from_store(store, tmp_path, "b" * 40, ["keep"]) is None
    assert "keep" not in seen["argv"]
    assert len(claimed) == 1, "out-of-pathspec changes must not count toward the seed cap"


def test_shadow_seed_refuses_past_the_cap_and_on_spawn_failure(tmp_path, monkeypatch):
    store, entry = _stored_shadow(tmp_path, ["keep"])
    many = "".join(f"M\0keep/f{i}\0" for i in range(publish._SHADOW_SEED_MAX_CHANGES + 1)).encode()
    monkeypatch.setattr(publish.subprocess, "run", lambda argv, **kw: SimpleNamespace(returncode=0, stdout=many))
    claimed = []
    monkeypatch.setattr(publish, "_claim_unheld_tree", lambda src, dest: claimed.append(src) or False)
    assert publish._seed_shadow_from_store(store, tmp_path, "b" * 40, ["keep"]) is None
    assert claimed == []

    def boom(argv, **kw):
        raise OSError("spawn failed")

    monkeypatch.setattr(publish.subprocess, "run", boom)
    assert publish._seed_shadow_from_store(store, tmp_path, "b" * 40, ["keep"]) is None
    assert entry.is_dir() and claimed == []


def _hash_blob(data: bytes) -> str:
    return publish._blob_sha1(data)


def _sha_world(tmp_path, monkeypatch) -> SimpleNamespace:
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q")
    files = {
        "pkg/row/a.py": "a = 1\n",
        "pkg/row/sub/b.txt": "b\n",
        "pkg/row/plain.md": "# plain\n",
        "pkg/row/fenced.md": "x\n<!-- coordinator:fleet-only:start -->\nsecret\n<!-- coordinator:fleet-only:end -->\n",
        "pkg/row/eol.cfg": "k = v\r\n",
        "pkg/.gitattributes": "*.cfg text eol=crlf\n",
    }
    _write(src, files)
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "one")
    sha = _git(src, "rev-parse", "HEAD")
    monkeypatch.setattr(publish, "_resolve_show_toplevel", lambda _p: str(src))
    monkeypatch.setattr(publish, "_round_pin_source_sha", lambda *a, **k: sha)
    target = SimpleNamespace(
        name="row", dest_dir=tmp_path / "dest", source_dir=src / "pkg" / "row",
        mode="mirror", source_map="", allowlist="",
    )
    return SimpleNamespace(src=src, sha=sha, target=target, files=files)


def test_row_src_blob_shas_name_the_staged_bytes_and_omit_rewritten_files(tmp_path, monkeypatch):
    w = _sha_world(tmp_path, monkeypatch)
    shas = publish._row_src_blob_shas(w.target, {})
    assert shas == {
        "a.py": _hash_blob(w.files["pkg/row/a.py"].encode()),
        "sub/b.txt": _hash_blob(w.files["pkg/row/sub/b.txt"].encode()),
        "plain.md": _hash_blob(w.files["pkg/row/plain.md"].encode()),
    }


def test_row_src_blob_shas_refuse_a_row_whose_source_is_not_the_pinned_tree(tmp_path, monkeypatch):
    w = _sha_world(tmp_path, monkeypatch)
    assert publish._row_src_blob_shas(w.target, None) is None
    w.target.allowlist = "a.py"
    assert publish._row_src_blob_shas(w.target, {}) is None
    w.target.allowlist = ""
    w.target.source_map = "x=y"
    assert publish._row_src_blob_shas(w.target, {}) is None


class _FakeSync:
    def __init__(self, *, accepts: bool) -> None:
        self.calls: "list[dict]" = []
        outer = self

        def sync_mirror(src, dst, ignore, dry_run, *, copy_file=None, **kw):
            outer.calls.append(kw)
            return 0, 0

        def sync_mirror_with(src, dst, ignore, dry_run, *, copy_file=None, src_blob_shas=None, dest_cache_id=None, **kw):
            outer.calls.append({"src_blob_shas": src_blob_shas, "dest_cache_id": dest_cache_id})
            return 0, 0

        fn = sync_mirror_with if accepts else sync_mirror
        self.sync_mirror = fn
        self.sync_flat_mirror = fn
        self.load_ignore = lambda _p: None


def test_the_signature_probe_requires_both_entry_points_to_declare_both_names():
    assert publish._module_accepts_src_blob_shas(_FakeSync(accepts=True)) is True
    assert publish._module_accepts_src_blob_shas(_FakeSync(accepts=False)) is False
    assert publish._module_accepts_src_blob_shas(SimpleNamespace()) is False


def _dispatch(fake, w, **kw):
    publish.dispatch_mirror_like(
        fake, w.target, w.src / "pkg" / "row", publish.RunTotals(), dry_run=True, out=__import__("io").StringIO(), **kw
    )


def test_a_row_with_a_tree_lookup_sends_src_blob_shas_to_the_sync(tmp_path, monkeypatch):
    w = _sha_world(tmp_path, monkeypatch)
    shas = publish._row_src_blob_shas(w.target, {})
    fake = _FakeSync(accepts=True)
    _dispatch(fake, w, src_blob_shas=shas, dest_cache_id="dest-x", module_accepts_src_blob_shas=True)
    assert fake.calls == [{"src_blob_shas": shas, "dest_cache_id": "dest-x"}]


def test_the_shas_are_withheld_from_a_copy_that_does_not_declare_them(tmp_path, monkeypatch):
    w = _sha_world(tmp_path, monkeypatch)
    shas = publish._row_src_blob_shas(w.target, {})
    fake = _FakeSync(accepts=False)
    _dispatch(fake, w, src_blob_shas=shas, dest_cache_id="dest-x", module_accepts_src_blob_shas=False)
    assert all("src_blob_shas" not in c and "dest_cache_id" not in c for c in fake.calls) and fake.calls
    fake2 = _FakeSync(accepts=True)
    _dispatch(fake2, w, src_blob_shas=None, dest_cache_id="dest-x", module_accepts_src_blob_shas=True)
    assert fake2.calls == [{"src_blob_shas": None, "dest_cache_id": None}]


def test_needs_copy_stats_each_side_once(tmp_path, monkeypatch):
    sys.path.insert(0, str(_BIN_DIR.parent / "lib"))
    from percolate import publish_sync

    src, dst = tmp_path / "s.txt", tmp_path / "d.txt"
    src.write_text("aaaa", encoding="utf-8")
    dst.write_text("bbbb", encoding="utf-8")
    calls: "list[Path]" = []
    real = Path.stat

    def counting(self, *a, **kw):
        calls.append(self)
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "stat", counting)
    assert publish_sync._needs_copy(src, dst) is True
    assert calls.count(src) == 1 and calls.count(dst) == 1
    assert publish_sync._needs_copy(src, tmp_path / "missing") is True
    assert publish_sync._needs_copy(src, tmp_path) is True


def test_hardlink_write_skips_unlink_and_write_when_text_unchanged(tmp_path, monkeypatch):
    from coordinator_core.percolate import engine

    seed, linked = tmp_path / "seed.txt", tmp_path / "linked.txt"
    seed.write_text("same\n", encoding="utf-8")
    os.link(seed, linked)
    unlinks: "list[Path]" = []
    real_unlink = Path.unlink
    monkeypatch.setattr(Path, "unlink", lambda self, *a, **kw: (unlinks.append(self), real_unlink(self, *a, **kw))[1])
    engine._write_replacing_hardlink(linked, "same\n")
    assert unlinks == [] and os.stat(linked).st_nlink == 2
    engine._write_replacing_hardlink(linked, "diff\n")
    assert unlinks == [linked] and seed.read_text(encoding="utf-8") == "same\n"
    assert linked.read_text(encoding="utf-8") == "diff\n"



class _RemovalsSync:
    def __init__(self, *, accepts: bool) -> None:
        self.calls: "list[dict]" = []
        outer = self

        def plain(src, dst, ignore, dry_run, *, copy_file=None, **kw):
            outer.calls.append(kw)
            return 0, 0

        def with_removals(src, dst, ignore, dry_run, *, copy_file=None, removals_only=False, **kw):
            outer.calls.append({"removals_only": removals_only})
            return 0, 0

        fn = with_removals if accepts else plain
        self.sync_mirror = fn
        self.sync_flat_mirror = fn
        self.load_ignore = lambda _p: None


def test_the_removals_only_probe_requires_both_entry_points():
    assert publish._module_accepts_removals_only(_RemovalsSync(accepts=True)) is True
    assert publish._module_accepts_removals_only(_RemovalsSync(accepts=False)) is False
    assert publish._module_accepts_removals_only(SimpleNamespace()) is False


def test_the_removal_probe_passes_removals_only_to_a_module_that_declares_it(tmp_path, monkeypatch):
    w = _sha_world(tmp_path, monkeypatch)
    fake = _RemovalsSync(accepts=True)
    _dispatch(fake, w, removals_only=True, module_accepts_removals_only=True)
    assert fake.calls == [{"removals_only": True}]
    fake2 = _RemovalsSync(accepts=True)
    _dispatch(fake2, w)
    assert fake2.calls == [{"removals_only": False}]


def test_the_removal_probe_keeps_todays_call_for_an_older_module(tmp_path, monkeypatch):
    w = _sha_world(tmp_path, monkeypatch)
    fake = _RemovalsSync(accepts=False)
    _dispatch(fake, w, removals_only=True, module_accepts_removals_only=False)
    assert fake.calls and all("removals_only" not in c for c in fake.calls)


def test_a_cold_row_probe_removals_match_with_and_without_removals_only(tmp_path):
    from percolate import publish_sync as mod

    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src, {"keep.txt": "same\n", "new.txt": "n\n"})
    _write(dst, {"keep.txt": "stale\n", "gone.txt": "g\n"})
    matcher = mod.load_ignore(None)
    _, full = mod.sync_mirror(src, dst, matcher, True, sweep_top_level_orphans=True)
    _, probe = mod.sync_mirror(src, dst, matcher, True, sweep_top_level_orphans=True, removals_only=True)
    assert probe == full == 1
    with pytest.raises(ValueError):
        mod.sync_mirror(src, dst, matcher, False, removals_only=True)
