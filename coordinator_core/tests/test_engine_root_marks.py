"""Engine marks on folders made directly under a configured root: who gets one, and that no sweep acts on it."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from coordinator_core import owner_mark, run_scratch, temp_layout

_OLD = time.time() - 90 * 86400


def _dead_pid() -> int:
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    proc.wait()
    return proc.pid


def _pin(monkeypatch, scratch: Path, build: Path, durable: Path | None = None) -> None:
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    monkeypatch.setenv(run_scratch.BUILD_PIN_ENV, str(build))
    monkeypatch.setenv(run_scratch.env_name("paths.durable_root"), str(durable or scratch.parent / "durable"))


@pytest.fixture
def roots(tmp_path, monkeypatch):
    scratch, build, durable = tmp_path / "scratch", tmp_path / "build", tmp_path / "durable"
    _pin(monkeypatch, scratch, build, durable)
    return scratch, build, durable


def _mark(folder: Path) -> dict | None:
    return owner_mark.read_mark(folder)


def _age(path: Path) -> None:
    for p in [*path.rglob("*"), path]:
        os.utime(p, (_OLD, _OLD))


def test_only_the_new_direct_child_of_each_root_is_marked(roots):
    for root in roots:
        made = run_scratch.ensure_root_entry(root / "repo" / "kind", "test")
        assert made.is_dir()
        assert _mark(root / "repo")["owner_kind"] == "engine"
        assert _mark(made) is None and _mark(root) is None


def test_an_existing_folder_is_not_marked(roots):
    scratch = roots[0]
    (scratch / "old").mkdir(parents=True)
    run_scratch.ensure_root_entry(scratch / "old" / "kind", "test")
    assert not (scratch / "old" / run_scratch.MARK_FILE).exists()


def test_a_folder_outside_every_root_is_only_created(roots, tmp_path):
    made = run_scratch.ensure_root_entry(tmp_path / "elsewhere" / "x", "test")
    assert made.is_dir()
    assert not list((tmp_path / "elsewhere").rglob(run_scratch.MARK_FILE))


def test_the_unconfigured_temp_fallback_is_not_marked(tmp_path, monkeypatch):
    monkeypatch.setattr(run_scratch, "configured", lambda _key: None)
    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV, raising=False)
    monkeypatch.delenv(run_scratch.BUILD_PIN_ENV, raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    run_scratch.claim("repo", "kind", "slug")
    assert not (run_scratch.scratch_root() / "repo" / run_scratch.MARK_FILE).exists()


def test_a_failed_mark_never_fails_the_creation(roots, monkeypatch):
    def boom(*_a):
        raise OSError("disk full")

    monkeypatch.setattr(run_scratch, "_write_mark", boom)
    assert run_scratch.ensure_root_entry(roots[0] / "r" / "k", "test").is_dir()


def test_claim_and_ensure_claim_mark_the_repo_folder(roots):
    scratch = roots[0]
    claim = run_scratch.claim("repo", "kind", "slug")
    assert _mark(scratch / "repo")["process_bound"] is False
    other = scratch / "again" / "kind" / claim.name
    run_scratch.ensure_claim(other)
    assert _mark(scratch / "again")["owner_kind"] == "engine"
    assert run_scratch.read_mark(other)["complete"] is False


def test_mkdtemp_in_marks_only_directly_under_a_root(roots):
    scratch = roots[0]
    scratch.mkdir()
    direct = temp_layout.mkdtemp_in("drill-", scratch)
    nested = temp_layout.mkdtemp_in("drill-", direct)
    assert _mark(direct)["process_bound"] is True and _mark(direct)["pid"] == os.getpid()
    assert _mark(nested) is None


def test_mkdtemp_in_still_reaps_dead_owner_folders_marked_or_not(roots):
    scratch = roots[0]
    dead = _dead_pid()
    marked, bare = scratch / f"drill-{dead}-aaaaaa", scratch / f"drill-{dead}-bbbbbb"
    run_scratch.ensure_root_entry(marked, "test", process_bound=True)
    bare.mkdir()
    temp_layout.mkdtemp_in("drill-", scratch)
    assert not marked.exists() and not bare.exists()


def test_engine_mark_states(roots):
    scratch = roots[0]
    standing = run_scratch.ensure_root_entry(scratch / "standing", "w")
    bound = run_scratch.ensure_root_entry(scratch / "bound", "w", process_bound=True)
    for folder in (standing, bound):
        assert owner_mark.owner_alive(_mark(folder)) is None
    assert owner_mark.engine_owner_state(_mark(standing)) is True
    assert owner_mark.engine_owner_state(_mark(bound)) is (True if run_scratch.proc_start(os.getpid()) else None)
    assert run_scratch.bind_root_mark(bound, _dead_pid()) is True
    assert owner_mark.engine_owner_state(_mark(bound)) is False
    assert owner_mark.owner_alive(_mark(bound)) is None
    doubt = {**_mark(bound), "pid": os.getpid(), "procStartScheme": "other-clock"}
    assert owner_mark.engine_owner_state(doubt) is None
    assert owner_mark.engine_owner_state({**doubt, "process_bound": None}) is None
    assert owner_mark.engine_owner_state({"owner_kind": "pid", "owner_id": "1"}) is None


def test_bind_root_mark_refuses_a_folder_without_an_engine_mark(tmp_path):
    assert run_scratch.bind_root_mark(tmp_path, os.getpid()) is False


def test_write_mark_refuses_the_engine_kind(tmp_path):
    with pytest.raises(ValueError):
        owner_mark.write_mark(tmp_path, "engine", "w")


def _marked_pair(parent: Path) -> list[Path]:
    """A standing and a dead process-bound folder under the root ``parent``, both 90 days old."""
    standing = run_scratch.ensure_root_entry(parent / "shared", "w")
    dead = run_scratch.ensure_root_entry(parent / "drill", "w", process_bound=True)
    assert run_scratch.bind_root_mark(dead, _dead_pid())
    for folder in (standing, dead):
        (folder / "work").write_text("x")
        _age(folder)
    return [standing, dead]


def test_owner_dead_scratch_sweep_keeps_engine_marks(tmp_path, monkeypatch):
    from coordinator_core.ops import cruft_sweep

    repo = tmp_path / "repo"
    _pin(monkeypatch, repo / "scratch", tmp_path / "build")
    folders = _marked_pair(repo / "scratch")
    cruft_sweep.sweep_owner_dead_scratch(repo, now=time.time(), apply=True, quiet=True)
    assert all((f / "work").exists() for f in folders)


def test_may_reap_and_the_temp_pruner_keep_engine_marks(roots):
    from coordinator_core.ops import prune_claude_temp

    for folder in _marked_pair(roots[0]):
        assert owner_mark.may_reap(folder) is False
        state = prune_claude_temp._unit_owner_state(str(folder), folder.name, str(roots[0]), False)
        assert state == prune_claude_temp._ALIVE


def test_claim_sweep_keeps_engine_marks_at_every_level(roots):
    scratch = roots[0]
    folders = _marked_pair(scratch)
    claim_named = scratch / "repo" / "kind" / "x.20000101T000000Z.1"
    claim_named.mkdir(parents=True)
    run_scratch._write_mark(claim_named, run_scratch._engine_mark("w", True, _dead_pid()))
    _age(claim_named)
    run_scratch.sweep(scratch, keep=0)
    assert all(f.exists() for f in [*folders, claim_named])


def test_basetemp_sweeps_keep_engine_marks_under_a_root_inside_temp(tmp_path, monkeypatch):
    from coordinator_core.warm import pytest_basetemp_sweep as sweep

    root = tmp_path / "coordinator"
    _pin(monkeypatch, root, tmp_path / "build")
    folders = _marked_pair(root)
    sweep.sweep_once(temp_root=str(tmp_path), sleep=lambda _s: None)
    sweep.sweep_coordinator_roots(temp_root=str(tmp_path), sleep=lambda _s: None, size_budget_bytes=0)
    assert all((f / "work").exists() for f in folders)


def _load_publish():
    path = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "publish.py"
    spec = importlib.util.spec_from_file_location("engine_root_marks_publish", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_publish_prunes_a_marked_sha_folder_and_keeps_the_mark_when_it_cannot(roots, monkeypatch):
    publish = _load_publish()
    sha_dir = roots[0] / ("a" * 40)
    round_root = run_scratch.ensure_root_entry(sha_dir / "publish-round", "w")
    publish._prune_sha_round_root(round_root)
    assert not sha_dir.exists()

    round_root = run_scratch.ensure_root_entry(sha_dir / "publish-round", "w")
    real_rmdir = Path.rmdir

    def peer_holds(self):
        if self == sha_dir:
            raise OSError("a peer round appeared")
        real_rmdir(self)

    monkeypatch.setattr(Path, "rmdir", peer_holds)
    publish._prune_sha_round_root(round_root)
    assert _mark(sha_dir)["owner_kind"] == "engine"


def test_publish_still_reports_a_sha_folder_holding_only_our_mark(roots, capsys):
    publish = _load_publish()
    sha_dir = run_scratch.ensure_root_entry(roots[0] / ("b" * 40), "w")
    publish._reap_sha_round_roots()
    assert sha_dir.is_dir() and str(sha_dir) in capsys.readouterr().err
