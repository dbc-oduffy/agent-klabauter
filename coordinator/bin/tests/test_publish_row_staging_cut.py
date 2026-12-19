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
    result = subprocess.run(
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
