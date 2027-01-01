"""A shadow seeded from a stored shadow of an earlier commit equals a full `git archive`.

Run: python -m pytest coordinator/bin/tests/test_publish_export_seed.py -q
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

pytestmark = [pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_PATHS = ("coordinator_core", "coordinator/lib", "coordinator/bin/lib")
_WIN_CMDLINE_MAX = 32767  # external-constraint: CreateProcess's lpCommandLine cap


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_export_seed_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _run(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, creationflags=_NO_WINDOW)
    return out.stdout.decode().strip()


def _commit(repo: Path, files: dict[str, str | None], msg: str) -> str:
    for rel, body in files.items():
        p = repo / rel
        if body is None:
            p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8", newline="\n")
    _run(repo, "add", "-A")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return _run(repo, "rev-parse", "HEAD")


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _archive(repo: Path, sha: str, dest: Path) -> None:
    arc = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", sha, "--", *_PATHS],
                         capture_output=True, check=True, creationflags=_NO_WINDOW)
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(arc.stdout)) as tar:
        tar.extractall(path=dest, filter="tar")


@contextlib.contextmanager
def _no_tree_walk():
    """os.walk/os.link are refused only inside the block: pytest's own teardown walks."""
    def _refuse(*_a, **_k):
        raise AssertionError("a seed must not walk or link the stored tree")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(publish.os, "walk", _refuse)
        mp.setattr(publish.os, "link", _refuse)
        yield


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=_NO_WINDOW)
    proc.wait()
    return proc.pid


def test_shadow_seeded_from_the_store_matches_a_full_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    publish._bootstrap_engine()
    from coordinator_core import temp_layout
    from coordinator_core.percolate.shadow_store import COMPLETE_MARKER

    monkeypatch.setattr(temp_layout, "managed_tempdir", lambda: tmp_path / "managed")
    (tmp_path / "managed").mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(repo, "init", "-q")
    sha1 = _commit(repo, {"coordinator_core/a.py": "A1\n", "coordinator_core/gone.py": "x\n", "coordinator/lib/c.py": "C\n", "coordinator/bin/lib/f.py": "F\n"}, "one")
    sha2 = _commit(repo, {"coordinator_core/a.py": "A2\n", "coordinator_core/gone.py": None, "coordinator_core/n.py": "N\n"}, "two")
    pathspec = list(_PATHS)

    store_root = tmp_path / "store"
    prev = store_root / "entry1"
    _archive(repo, sha1, prev)
    (prev / COMPLETE_MARKER).write_text("k1", encoding="utf-8")
    (prev / publish._SHADOW_SOURCE_NAME).write_text(
        publish.json.dumps({"sha": sha1, "pathspec": pathspec, "withheld": False}), encoding="utf-8")
    class _Store:
        root = store_root

    # A different pathspec, or a withheld-overlay entry, never seeds and is never claimed.
    assert publish._seed_shadow_from_store(_Store(), repo, sha2, ["coordinator_core"]) is None
    (prev / publish._SHADOW_SOURCE_NAME).write_text(
        publish.json.dumps({"sha": sha1, "pathspec": pathspec, "withheld": True}), encoding="utf-8")
    assert publish._seed_shadow_from_store(_Store(), repo, sha2, pathspec) is None
    assert prev.is_dir()
    (prev / publish._SHADOW_SOURCE_NAME).write_text(
        publish.json.dumps({"sha": sha1, "pathspec": pathspec, "withheld": False}), encoding="utf-8")

    with _no_tree_walk():
        seeded = publish._seed_shadow_from_store(_Store(), repo, sha2, pathspec)
    assert seeded is not None
    expected = tmp_path / "expected"
    _archive(repo, sha2, expected)
    assert _tree(seeded) == _tree(expected)
    assert not prev.exists()
    assert seeded.parent == tmp_path / "managed"


def _shadow_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    publish._bootstrap_engine()
    from coordinator_core import temp_layout
    from coordinator_core.percolate.shadow_store import COMPLETE_MARKER

    monkeypatch.setattr(temp_layout, "managed_tempdir", lambda: tmp_path / "managed")
    (tmp_path / "managed").mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(repo, "init", "-q")
    sha1 = _commit(repo, {"coordinator_core/a.py": "A1\n", "coordinator_core/sub/gone.py": "x\n", "coordinator/lib/c.py": "C\n", "coordinator/bin/lib/f.py": "F\n"}, "one")
    sha2 = _commit(repo, {"coordinator_core/a.py": "A2\n", "coordinator_core/sub/gone.py": None, "coordinator_core/n.py": "N\n"}, "two")
    pathspec = list(_PATHS)
    store_root = tmp_path / "store"
    prev = store_root / "entry1"
    _archive(repo, sha1, prev)
    (prev / COMPLETE_MARKER).write_text("k1", encoding="utf-8")
    (prev / publish._SHADOW_SOURCE_NAME).write_text(
        publish.json.dumps({"sha": sha1, "pathspec": pathspec, "withheld": False}), encoding="utf-8")

    class _Store:
        root = store_root

    return repo, sha2, pathspec, prev, _Store()


def test_shadow_held_by_a_live_process_is_never_claimed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, sha2, pathspec, prev, store = _shadow_fixture(tmp_path, monkeypatch)
    publish._hold_tree(prev)
    before = _tree(prev)

    assert publish._seed_shadow_from_store(store, repo, sha2, pathspec) is None
    assert _tree(prev) == before

    publish._release_tree(prev)
    (prev / f"{publish._HOLD_PREFIX}{_dead_pid()}").write_bytes(b"")
    seeded = publish._seed_shadow_from_store(store, repo, sha2, pathspec)
    assert seeded is not None
    assert not [p for p in seeded.iterdir() if p.name.startswith(publish._HOLD_PREFIX)]


def test_shadow_hold_taken_between_check_and_claim_returns_the_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, sha2, pathspec, prev, store = _shadow_fixture(tmp_path, monkeypatch)
    real_claim = publish._claim_tree
    calls = []

    def _claim_then_reader_holds(src: Path, dest: Path) -> bool:
        ok = real_claim(src, dest)
        if not calls:
            publish._hold_tree(dest)
        calls.append((src, dest))
        return ok

    monkeypatch.setattr(publish, "_claim_tree", _claim_then_reader_holds)

    assert publish._seed_shadow_from_store(store, repo, sha2, pathspec) is None
    assert (prev / publish._SHADOW_SOURCE_NAME).is_file()
    assert list((tmp_path / "managed").iterdir()) == []


def test_shadow_seed_prunes_emptied_directories_like_a_full_extraction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, sha2, pathspec, _prev, store = _shadow_fixture(tmp_path, monkeypatch)

    seeded = publish._seed_shadow_from_store(store, repo, sha2, pathspec)
    assert seeded is not None
    assert not (seeded / "coordinator_core" / "sub").exists()


def test_shadow_seed_failure_after_the_claim_leaves_nothing_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, sha2, pathspec, prev, store = _shadow_fixture(tmp_path, monkeypatch)

    def _boom(*_a, **_k):
        raise publish.GitMaterializeError("boom")

    monkeypatch.setattr(publish, "_materialize_tree_paths", _boom)

    assert publish._seed_shadow_from_store(store, repo, sha2, pathspec) is None
    assert not prev.exists()
    assert list((tmp_path / "managed").iterdir()) == []


def test_the_adopted_seed_is_the_next_rounds_seed_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.percolate.shadow_store import ShadowStore

    repo, sha2, pathspec, prev, _unused = _shadow_fixture(tmp_path, monkeypatch)
    store = ShadowStore(repo, root=prev.parent)
    sha3 = _commit(repo, {"coordinator_core/n.py": "N3\n"}, "three")

    seeded = publish._seed_shadow_from_store(store, repo, sha2, pathspec)
    assert seeded is not None and not prev.exists()
    (seeded / publish._SHADOW_SOURCE_NAME).write_text(
        publish.json.dumps({"sha": sha2, "pathspec": pathspec, "withheld": False}), encoding="utf-8")
    key = store.key(repo, sha2, pathspec)
    entry = store.adopt(key, seeded)
    assert store.lookup(key) == entry and not seeded.exists()

    again = publish._seed_shadow_from_store(store, repo, sha3, pathspec)
    expected = tmp_path / "expected3"
    _archive(repo, sha3, expected)
    assert again is not None and _tree(again) == _tree(expected)
    assert not entry.exists()


def test_the_link_pool_is_gone() -> None:
    assert not hasattr(publish, "_SHADOW_SEED_LINK_WORKERS")


def test_a_kept_closure_pathspec_at_its_real_size_never_rides_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Witness: Machine-a round 20261219T030013Z, WinError 206 in _seed_shadow_from_store's git diff, with the
    # ~17k-path kept closure from 27d0564d09 on the command line.
    publish._bootstrap_engine()
    from coordinator_core import temp_layout
    from coordinator_core.percolate.shadow_store import COMPLETE_MARKER

    monkeypatch.setattr(temp_layout, "managed_tempdir", lambda: tmp_path / "managed")
    (tmp_path / "managed").mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(repo, "init", "-q")
    sha1 = _commit(repo, {"keep/a.py": "A1\n", "keep/gone.py": "x\n", "other/o.py": "O1\n"}, "one")
    sha2 = _commit(repo, {"keep/a.py": "A2\n", "keep/gone.py": None, "keep/n.py": "N\n", "other/o.py": "O2\n"}, "two")
    pathspec = sorted(["keep/a.py", "keep/gone.py", "keep/n.py"] + [f"pkg/m{i:05d}/mod.py" for i in range(17000)])
    assert sum(len(p) + 1 for p in pathspec) > _WIN_CMDLINE_MAX

    store_root = tmp_path / "store"
    prev = store_root / "entry1"
    prev.mkdir(parents=True)
    (prev / "keep").mkdir()
    (prev / "keep" / "a.py").write_text("A1\n", encoding="utf-8")
    (prev / "keep" / "gone.py").write_text("x\n", encoding="utf-8")
    (prev / COMPLETE_MARKER).write_text("k1", encoding="utf-8")
    (prev / publish._SHADOW_SOURCE_NAME).write_text(
        publish.json.dumps({"sha": sha1, "pathspec": pathspec, "withheld": False}), encoding="utf-8")

    class _Store:
        root = store_root

    real_run = subprocess.run

    def windows_run(argv, *a, **k):
        if sum(len(str(x)) + 1 for x in argv) > _WIN_CMDLINE_MAX:
            raise FileNotFoundError(206, "The filename or extension is too long")
        return real_run(argv, *a, **k)

    monkeypatch.setattr(publish.subprocess, "run", windows_run)
    seeded = publish._seed_shadow_from_store(_Store(), repo, sha2, pathspec)
    assert seeded is not None
    assert _tree(seeded) == {"keep/a.py": b"A2\n", "keep/n.py": b"N\n"}


def test_a_seed_diff_that_cannot_spawn_falls_back_to_full_extraction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    publish._bootstrap_engine()
    from coordinator_core.percolate.shadow_store import COMPLETE_MARKER

    repo = tmp_path / "repo"
    repo.mkdir()
    _run(repo, "init", "-q")
    sha1 = _commit(repo, {"keep/a.py": "A1\n"}, "one")
    sha2 = _commit(repo, {"keep/a.py": "A2\n"}, "two")
    prev = tmp_path / "store" / "entry1"
    (prev / "keep").mkdir(parents=True)
    (prev / COMPLETE_MARKER).write_text("k1", encoding="utf-8")
    (prev / publish._SHADOW_SOURCE_NAME).write_text(
        publish.json.dumps({"sha": sha1, "pathspec": ["keep"], "withheld": False}), encoding="utf-8")

    class _Store:
        root = tmp_path / "store"

    def no_spawn(*a, **k):
        raise FileNotFoundError(206, "The filename or extension is too long")

    monkeypatch.setattr(publish.subprocess, "run", no_spawn)
    assert publish._seed_shadow_from_store(_Store(), repo, sha2, ["keep"]) is None
    assert prev.is_dir()
