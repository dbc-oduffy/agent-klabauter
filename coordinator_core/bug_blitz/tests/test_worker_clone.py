"""worker_clone: provision/clone_root/reap against a real throwaway repo."""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from coordinator_core.bug_blitz import worker_clone
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, capture_output=True, text=True, check=True, **no_console_creationflags(),
    )
    return out.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core import machine_resolver

    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(tmp_path / "scratch") if key == "paths.scratch_root" else None
    )
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.txt").write_bytes(b"alpha\r\n")
    (root / "sub").mkdir()
    (root / "sub" / "b.txt").write_bytes(b"beta\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _dead(_root: Path, _run_id: str) -> bool:
    return False


def _tap_git(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    """Route both git lanes (`run_git`, `_bulk_git`) through `handler(lane, argv, kwargs)`; a non-None return
    replaces the real call's result."""
    real = {"git": worker_clone.run_git, "bulk": worker_clone._bulk_git}

    def lane(name: str):
        def call(argv, **kw):
            override = handler(name, list(argv), kw)
            return override if override is not None else real[name](argv, **kw)

        return call

    monkeypatch.setattr(worker_clone, "run_git", lane("git"))
    monkeypatch.setattr(worker_clone, "_bulk_git", lane("bulk"))


def _result(returncode: int, stderr: str = ""):
    return type("R", (), {"returncode": returncode, "timed_out": False, "stderr": stderr, "stdout": ""})()


def test_provision_clones_head_and_records_base(repo: Path) -> None:
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert clone.is_dir() and clone != repo
    assert (clone / "a.txt").read_bytes() == b"alpha\r\n"
    assert (clone / "sub" / "b.txt").read_bytes().replace(b"\r\n", b"\n") == b"beta\n"
    head = _git(repo, "rev-parse", "HEAD")
    assert (clone / ".git" / "blitz-base").read_text().strip() == head
    assert worker_clone.base_sha(clone) == head
    assert worker_clone.clone_root(repo, "run-1") == clone
    assert clone.parent.name == "bug-blitz-clones"


def test_main_checkout_untouched_by_clone_edits(repo: Path) -> None:
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    (clone / "a.txt").write_bytes(b"edited\n")
    assert (repo / "a.txt").read_bytes() == b"alpha\r\n"
    assert _git(repo, "status", "--porcelain") == ""


def test_provision_idempotent_keeps_edits(repo: Path) -> None:
    first = worker_clone.provision(repo, "run-1", is_live=_dead)
    (first / "a.txt").write_bytes(b"edited\n")
    second = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert second == first
    assert (second / "a.txt").read_bytes() == b"edited\n"


def test_provision_rebuilds_a_partial_clone(repo: Path) -> None:
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    (clone / ".git" / "blitz-base").unlink()
    assert worker_clone.clone_root(repo, "run-1") is None
    again = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert worker_clone.clone_root(repo, "run-1") == again


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b", "x y", "../escape", "a:b"])
def test_unsafe_run_id_is_a_typed_refusal_and_creates_nothing(repo: Path, bad: str) -> None:
    with pytest.raises(worker_clone.InvalidRunId) as exc:
        worker_clone.provision(repo, bad, is_live=_dead)
    assert repr(bad) in str(exc.value)
    assert not worker_clone._clones_dir(repo).exists()
    assert worker_clone.clone_root(repo, bad) is None
    with pytest.raises(worker_clone.InvalidRunId):
        worker_clone.reap(repo, bad)


def test_reap_removes_the_clone_and_is_idempotent(repo: Path) -> None:
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert worker_clone.reap(repo, "run-1") is True
    assert not clone.exists()
    assert worker_clone.clone_root(repo, "run-1") is None
    assert worker_clone.reap(repo, "run-1") is False


def _age(path: Path, seconds: float) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t))


def test_provision_reaps_dead_sibling_clone_but_keeps_live_and_fresh(repo: Path) -> None:
    dead = worker_clone.provision(repo, "run-dead", is_live=_dead)
    live = worker_clone.provision(repo, "run-live", is_live=_dead)
    fresh = worker_clone.provision(repo, "run-fresh", is_live=_dead)
    _age(dead, 7200)
    _age(live, 7200)
    own = worker_clone.provision(repo, "run-own", is_live=lambda _r, rid: rid == "run-live")
    assert not dead.exists()
    assert live.is_dir()
    assert fresh.is_dir()
    assert own.is_dir()


def _stage_record(repo: Path, run_id: str, stage: str, session_id: str = "s1") -> None:
    import json

    from coordinator_core.session import record_homes

    rec = Path(record_homes.home_dir(str(repo), "warp")) / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run-stage.json").write_text(json.dumps({"stage": stage, "session_id": session_id}), encoding="utf-8")


def test_default_liveness_keeps_an_old_clone_with_no_stage_record_and_reaps_ended_or_orphaned(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: sid == "alive")
    clones = {rid: worker_clone.provision(repo, rid, is_live=_dead) for rid in ("no-rec", "ended", "orphan", "running")}
    _stage_record(repo, "ended", "halted", "alive")
    _stage_record(repo, "orphan", "staged", "gone")
    _stage_record(repo, "running", "staged", "alive")
    for c in clones.values():
        _age(c, 7200)
    worker_clone.provision(repo, "run-own")
    assert clones["no-rec"].is_dir()
    assert clones["running"].is_dir()
    assert not clones["ended"].exists()
    assert not clones["orphan"].exists()


def test_sibling_sweep_spawns_no_git(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dead = worker_clone.provision(repo, "run-dead", is_live=_dead)
    _age(dead, 7200)
    calls: list = []
    _tap_git(monkeypatch, lambda lane, argv, kw: calls.append(argv))
    swept = worker_clone._reap_dead_siblings(repo, "run-own", _dead, worker_clone.FRESH_S)
    assert swept == ["run-dead"] and calls == []


def test_provision_spawn_count_and_process_time(repo: Path, monkeypatch: pytest.MonkeyPatch, record_property) -> None:
    calls: list = []
    _tap_git(monkeypatch, lambda lane, argv, kw: calls.append(argv[0]))
    t0 = time.process_time()
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    record_property("provision_parent_process_s", round(time.process_time() - t0, 4))
    record_property("provision_git_spawns", len(calls))
    assert (clone / "a.txt").is_file()
    assert calls == ["rev-parse", "clone", "ls-tree", "checkout"]


def _write_cone(repo: Path, run_id: str, text: str) -> None:
    d = worker_clone.run_dir(repo, run_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / worker_clone.CONE_FILE).write_text(text, encoding="utf-8")


def test_read_cone_absent_is_empty_and_entries_are_normalised(tmp_path: Path) -> None:
    assert worker_clone.read_cone(tmp_path) == ()
    (tmp_path / worker_clone.CONE_FILE).write_text("\nsub/\r\n pkg\\inner \nsub\n\n", encoding="utf-8")
    assert worker_clone.read_cone(tmp_path) == ("sub", "pkg/inner")


@pytest.mark.parametrize("bad", ["../x", "a/../b", "-flag", "/abs", "a:b"])
def test_read_cone_refuses_an_entry_outside_the_repo(tmp_path: Path, bad: str) -> None:
    (tmp_path / worker_clone.CONE_FILE).write_text(f"sub\n{bad}\n", encoding="utf-8")
    with pytest.raises(worker_clone.WorkerCloneError, match="repo-relative"):
        worker_clone.read_cone(tmp_path)


def test_provision_with_a_cone_checks_out_only_the_cone_and_root_files(repo: Path) -> None:
    (repo / "other").mkdir()
    (repo / "other" / "c.txt").write_bytes(b"gamma\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "more")
    _write_cone(repo, "run-1", "sub\n")
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert (clone / "sub" / "b.txt").is_file()
    assert (clone / "a.txt").is_file()  # root files are always in a cone
    assert not (clone / "other").exists()
    assert worker_clone.base_sha(clone) == _git(repo, "rev-parse", "HEAD")


def test_provision_with_an_empty_cone_file_checks_out_a_small_tree_whole(repo: Path) -> None:
    _write_cone(repo, "run-1", "\n")
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert (clone / "sub" / "b.txt").is_file() and (clone / "a.txt").is_file()


def test_an_unresolved_cone_on_a_large_tree_narrows_to_root_files(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_clone, "FULL_CHECKOUT_MAX_FILES", 1)
    argvs: list = []
    _tap_git(monkeypatch, lambda lane, argv, kw: argvs.append(argv))
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert (clone / "a.txt").is_file()
    assert not (clone / "sub").exists()
    sparse = [a for a in argvs if a[0] == "sparse-checkout"]
    assert len(sparse) == 1 and sparse[0][-1] == "--sparse-index"
    assert worker_clone.base_sha(clone) == _git(repo, "rev-parse", "HEAD")


def test_a_failed_tree_listing_narrows_rather_than_checking_out_everything(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(lane, argv, kw):
        if argv[0] == "ls-tree":
            return type("R", (), {"returncode": -1, "timed_out": True, "stderr": "", "stdout": ""})()

    _tap_git(monkeypatch, slow)
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert (clone / "a.txt").is_file() and not (clone / "sub").exists()


def test_a_named_cone_never_lists_the_tree(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_cone(repo, "run-1", "sub\n")
    seen: list = []
    _tap_git(monkeypatch, lambda lane, argv, kw: seen.append(argv[0]))
    worker_clone.provision(repo, "run-1", is_live=_dead)
    assert "ls-tree" not in seen


def test_clones_land_under_the_machine_local_scratch_root_not_gettempdir(repo: Path, tmp_path: Path) -> None:
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    scratch = tmp_path / "scratch"
    assert clone.is_relative_to(scratch)
    assert clone == scratch / repo.name / worker_clone.CLONES_DIRNAME / "run-1"
    assert not (tmp_path / "tmp").exists() or not any((tmp_path / "tmp").rglob(worker_clone.CLONES_DIRNAME))
    assert worker_clone.reap(repo, "run-1") is True and not clone.exists()


def test_without_a_scratch_root_clones_fall_back_to_the_managed_temp_root(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core import machine_resolver, temp_layout

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    assert worker_clone._clones_dir(repo) == temp_layout.coordinator_temp_root(repo) / worker_clone.CLONES_DIRNAME


def test_provision_with_a_cone_adds_one_sparse_checkout_spawn_and_no_timeout(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_cone(repo, "run-1", "sub\n")
    calls: list = []
    _tap_git(monkeypatch, lambda lane, argv, kw: calls.append((argv[0], sorted(kw))))
    worker_clone.provision(repo, "run-1", is_live=_dead)
    assert [c[0] for c in calls] == ["rev-parse", "clone", "sparse-checkout", "checkout"]
    assert all("timeout" not in c[1] for c in calls)


def test_the_clone_sparse_checkout_and_checkout_legs_run_on_the_bulk_lane_and_rev_parse_stays_local(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_cone(repo, "run-1", "sub\n")
    lanes: list = []
    streams: list = []
    real_stream = worker_clone.run_git_stream

    def stream_spy(argv, **kw):
        streams.append((argv[0], kw.get("timeout", "absent"), kw.get("remote", False)))
        return real_stream(argv, **kw)

    monkeypatch.setattr(worker_clone, "run_git_stream", stream_spy)
    _tap_git(monkeypatch, lambda lane, argv, kw: lanes.append((argv[0], lane, bool(kw.get("remote", False)))))
    worker_clone.provision(repo, "run-1", is_live=_dead)
    assert [name for name, _, _ in lanes] == ["rev-parse", "clone", "sparse-checkout", "checkout"]
    by_leg = {name: (lane, remote) for name, lane, remote in lanes}
    assert by_leg["rev-parse"] == ("git", False)
    for leg in ("clone", "sparse-checkout", "checkout"):
        assert by_leg[leg] == ("bulk", False)
    assert streams == [(leg, None, False) for leg in ("clone", "sparse-checkout", "checkout")]


def test_the_plain_cone_fallback_leg_also_runs_on_the_bulk_lane(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_cone(repo, "run-1", "sub\n")
    sparse: list = []

    def old_git(lane, argv, kw):
        if argv[0] == "sparse-checkout":
            sparse.append(lane)
            if "--sparse-index" in argv:
                return _result(129, "unknown option")

    _tap_git(monkeypatch, old_git)
    worker_clone.provision(repo, "run-1", is_live=_dead)
    assert sparse == ["bulk", "bulk"]


def test_the_cone_is_set_with_a_sparse_index_so_the_checkout_never_builds_every_out_of_cone_entry(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_cone(repo, "run-1", "sub\n")
    argvs: list = []
    _tap_git(monkeypatch, lambda lane, argv, kw: argvs.append(argv))
    worker_clone.provision(repo, "run-1", is_live=_dead)
    sparse = [a for a in argvs if a[0] == "sparse-checkout"]
    assert len(sparse) == 1 and "--sparse-index" in sparse[0] and "--cone" in sparse[0]


def test_a_git_without_sparse_index_falls_back_to_a_plain_cone_and_still_checks_out_only_the_cone(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "other").mkdir()
    (repo / "other" / "c.txt").write_bytes(b"gamma\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "more")
    _write_cone(repo, "run-1", "sub\n")
    seen: list = []

    def old_git(lane, argv, kw):
        seen.append(argv)
        if argv[0] == "sparse-checkout" and "--sparse-index" in argv:
            return _result(129, "unknown option")

    _tap_git(monkeypatch, old_git)
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert [a[0] for a in seen].count("sparse-checkout") == 2
    assert (clone / "sub" / "b.txt").is_file() and not (clone / "other").exists()


def test_a_failed_sparse_checkout_leaves_no_clone(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_cone(repo, "run-1", "sub\n")
    seen: list = []

    def fail(lane, argv, kw):
        seen.append(argv)
        if argv[0] == "sparse-checkout":
            return _result(1, "boom")

    _tap_git(monkeypatch, fail)
    with pytest.raises(worker_clone.WorkerCloneError, match="sparse-checkout of sub failed: boom"):
        worker_clone.provision(repo, "run-1", is_live=_dead)
    assert [a[0] for a in seen].count("sparse-checkout") == 1
    assert not (worker_clone._clones_dir(repo) / "run-1").exists()


_ENGINE_DIRS = ("coordinator_core", "coordinator", "bin", "scripts")


def _commit_engine_dirs(repo: Path) -> None:
    for name in _ENGINE_DIRS:
        (repo / name).mkdir()
        (repo / name / "mod.py").write_bytes(f"# {name}\n".encode())
    (repo / "other").mkdir()
    (repo / "other" / "c.txt").write_bytes(b"gamma\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "engine dirs")


def _shrink_remote_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import run as git_run

    monkeypatch.setattr(git_run, "REMOTE_BUDGET_SECS", 0.001)
    monkeypatch.setattr(git_run, "_SPAWN_SCHEDULING_HEADROOM_SECS", 0)


def test_provision_succeeds_with_a_four_directory_cone_over_the_remote_ceiling(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_engine_dirs(repo)
    _write_cone(repo, "run-1", "\n".join(_ENGINE_DIRS) + "\n")
    _shrink_remote_ceiling(monkeypatch)
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert all((clone / name / "mod.py").is_file() for name in _ENGINE_DIRS)
    assert not (clone / "other").exists()
    assert worker_clone.base_sha(clone) == _git(repo, "rev-parse", "HEAD")


def test_a_failed_bulk_leg_leaves_no_clone_and_a_retry_provisions_the_same_cone(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_engine_dirs(repo)
    _write_cone(repo, "run-1", "\n".join(_ENGINE_DIRS) + "\n")
    real = worker_clone._bulk_git
    fail = {"on": True}

    def flaky(argv, **kw):
        if fail["on"] and argv[0] == "checkout":
            return type("R", (), {"returncode": 1, "timed_out": False, "stderr": "disk full", "stdout": ""})()
        return real(argv, **kw)

    monkeypatch.setattr(worker_clone, "_bulk_git", flaky)
    with pytest.raises(worker_clone.WorkerCloneError, match="checkout of .* failed: disk full"):
        worker_clone.provision(repo, "run-1", is_live=_dead)
    assert not (worker_clone._clones_dir(repo) / "run-1").exists()
    fail["on"] = False
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert all((clone / name / "mod.py").is_file() for name in _ENGINE_DIRS)
    assert worker_clone.base_sha(clone) == _git(repo, "rev-parse", "HEAD")


def test_git_failing_to_spawn_on_a_bulk_leg_is_a_worker_clone_error_naming_the_leg(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib

    @contextlib.contextmanager
    def cannot_spawn(*_a, **_k):
        raise OSError("git is not installed")
        yield

    monkeypatch.setattr(worker_clone, "run_git_stream", cannot_spawn)
    with pytest.raises(worker_clone.WorkerCloneError, match="clone failed: .*git is not installed"):
        worker_clone.provision(repo, "run-1", is_live=_dead)
    assert not (worker_clone._clones_dir(repo) / "run-1").exists()


def _commit_minted_rows(repo: Path, rows: dict[str, bytes]) -> str:
    from coordinator_core.ops.dispatch_emit import minted_records

    for rel, image in rows.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(image)
    minted_records.record(
        worker_clone.run_dir(repo, "run-1"), [{"path": rel, "created": True} for rel in rows],
    )
    _git(repo, "add", "--", *rows)
    _git(repo, "commit", "-qm", "bug-blitz run-1: mint TF rows")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def mint_repo(repo: Path) -> Path:
    (repo / ".gitattributes").write_bytes(b"*.yaml text eol=lf\n")
    _git(repo, "add", "--", ".gitattributes")
    _git(repo, "commit", "-qm", "pin minted YAML line endings")
    return repo


@pytest.mark.parametrize("sparse", [True, False])
def test_fresh_clone_carries_manifest_and_keeps_the_checkout_policy(mint_repo: Path, sparse: bool) -> None:
    repo = mint_repo
    rel = "state/bug-backlog/new.yaml"
    if sparse:
        _write_cone(repo, "run-1", "sub\n")
    _commit_minted_rows(repo, {rel: b"row: minted\n"})
    (repo / "state" / "unrelated").mkdir()
    (repo / "state" / "unrelated" / "private").write_bytes(b"outside the cone")
    _git(repo, "add", "state/unrelated/private")
    _git(repo, "commit", "-qm", "unrelated source update")

    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    assert (clone / rel).read_bytes() == b"row: minted\n"
    assert (clone / "sub" / "b.txt").is_file()
    assert (clone / "state" / "unrelated").exists() is not sparse
    assert worker_clone.unavailable_rows(clone) == set()


def test_a_mint_beyond_the_search_window_reads_as_absent_and_a_mint_inside_it_is_found(
    mint_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = mint_repo
    mint = _commit_minted_rows(repo, {"state/bug-backlog/new.yaml": b"row: minted\n"})
    mint_tree = _git(repo, "rev-parse", f"{mint}^{{tree}}")
    for i in range(3):
        (repo / f"later{i}.txt").write_text("x")
        _git(repo, "add", "--", f"later{i}.txt")
        _git(repo, "commit", "-qm", f"later {i}")
    head = _git(repo, "rev-parse", "HEAD")
    run_id = "run-1"

    monkeypatch.setattr(worker_clone, "MINT_SEARCH_COMMITS", 4)
    assert worker_clone._mint_tree(repo, head, run_id) == mint_tree
    monkeypatch.setattr(worker_clone, "MINT_SEARCH_COMMITS", 3)
    assert worker_clone._mint_tree(repo, head, run_id) is None


def test_unavailable_rows_is_empty_without_a_clone_record(tmp_path: Path) -> None:
    assert worker_clone.unavailable_rows(tmp_path) == set()


@pytest.mark.parametrize("content", [b"\xff\xfe\x80", None])
def test_unavailable_rows_degrades_to_empty_when_the_marker_is_unreadable(tmp_path: Path, content) -> None:
    marker = tmp_path / ".git" / worker_clone.UNAVAILABLE_FILE
    marker.parent.mkdir()
    if content is None:
        marker.mkdir()
    else:
        marker.write_bytes(content)
    assert worker_clone.unavailable_rows(tmp_path) == set()


def test_clean_stale_clone_advances_checkout_and_base_with_the_mint(mint_repo: Path) -> None:
    repo = mint_repo
    rel = "state/bug-backlog/new.yaml"
    _write_cone(repo, "run-1", "sub\n")
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    mint = _commit_minted_rows(repo, {rel: b"row: minted\n"})

    assert worker_clone.provision(repo, "run-1", is_live=_dead) == clone
    assert _git(clone, "rev-parse", "HEAD") == worker_clone.base_sha(clone) == mint
    assert (clone / rel).read_bytes() == b"row: minted\n"


def test_a_stale_clone_advances_to_head_under_the_shrunk_remote_ceiling(
    mint_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = mint_repo
    _write_cone(repo, "run-1", "sub\n")
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    mint = _commit_minted_rows(repo, {"state/bug-backlog/new.yaml": b"row: minted\n"})
    _shrink_remote_ceiling(monkeypatch)

    assert worker_clone.provision(repo, "run-1", is_live=_dead) == clone
    assert _git(clone, "rev-parse", "HEAD") == worker_clone.base_sha(clone) == mint


def test_marker_reuse_does_not_recreate_a_pending_tracked_deletion(mint_repo: Path) -> None:
    repo = mint_repo
    rel = "state/bug-backlog/deleted.yaml"
    _write_cone(repo, "run-1", "sub\n")
    _commit_minted_rows(repo, {rel: b"row: minted\n"})
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    (clone / rel).unlink()

    worker_clone.provision(repo, "run-1", is_live=_dead)
    assert not (clone / rel).exists()
    assert worker_clone.unavailable_rows(clone) == {Path(rel).stem}
    assert _git(clone, "status", "--porcelain", "--", rel) == f"D {rel}"


def test_marker_reuse_leaves_rows_open_when_clone_status_is_unavailable(
    mint_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.git.run import GitResult

    rel = "state/bug-backlog/row.yaml"
    image = b"row: minted\n"
    mint = _commit_minted_rows(mint_repo, {rel: image})
    clone = worker_clone.provision(mint_repo, "run-1", is_live=_dead)
    real_git = worker_clone.run_git

    def unavailable_status(argv, **kwargs):
        if argv[0] == "status":
            return GitResult(returncode=1, stdout="", stderr="index unavailable", timed_out=False)
        return real_git(argv, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(worker_clone, "run_git", unavailable_status)
        worker_clone.provision(mint_repo, "run-1", is_live=_dead)
        assert worker_clone.unavailable_rows(clone) == {Path(rel).stem}
        assert (clone / rel).read_bytes() == image
        assert worker_clone.base_sha(clone) == mint

    worker_clone.provision(mint_repo, "run-1", is_live=_dead)
    assert worker_clone.unavailable_rows(clone) == set()


@pytest.mark.parametrize("staged_delete", [True, False])
def test_marker_reuse_reports_staged_conflicts_even_when_mint_bytes_reappear(
    mint_repo: Path, staged_delete: bool,
) -> None:
    rel = "state/bug-backlog/conflicting.yaml"
    intact = "state/bug-backlog/intact.yaml"
    image = b"row: minted\n"
    _write_cone(mint_repo, "run-1", "sub\n")
    mint = _commit_minted_rows(mint_repo, {rel: image, intact: image})
    clone = worker_clone.provision(mint_repo, "run-1", is_live=_dead)
    if staged_delete:
        _git(clone, "rm", "--quiet", "--", rel)
    else:
        (clone / rel).write_bytes(b"row: staged edit\n")
        _git(clone, "add", "--", rel)
    (clone / rel).write_bytes(image)
    pending = _git(clone, "diff", "--cached", "--", rel)

    worker_clone.provision(mint_repo, "run-1", is_live=_dead)

    assert worker_clone.unavailable_rows(clone) == {Path(rel).stem}
    assert (clone / rel).read_bytes() == (clone / intact).read_bytes() == image
    assert pending and _git(clone, "diff", "--cached", "--", rel) == pending
    assert _git(clone, "rev-parse", "HEAD") == worker_clone.base_sha(clone) == mint


def test_dirty_stale_clone_preserves_a_staged_addition_matching_the_mint(mint_repo: Path) -> None:
    staged = "state/bug-backlog/staged.yaml"
    intact = "state/bug-backlog/intact.yaml"
    image = b"row: minted\n"
    clone = worker_clone.provision(mint_repo, "run-1", is_live=_dead)
    base = worker_clone.base_sha(clone)
    _commit_minted_rows(mint_repo, {staged: image, intact: image})
    (clone / staged).parent.mkdir(parents=True)
    (clone / staged).write_bytes(image)
    _git(clone, "add", "--", staged)

    worker_clone.provision(mint_repo, "run-1", is_live=_dead)

    assert worker_clone.unavailable_rows(clone) == {Path(staged).stem}
    assert (clone / staged).read_bytes() == (clone / intact).read_bytes() == image
    assert _git(clone, "diff", "--cached", "--name-only") == staged
    assert _git(clone, "rev-parse", "HEAD") == worker_clone.base_sha(clone) == base


def test_dirty_stale_clone_hydrates_absent_rows_and_reports_conflicts_in_one_batch(
    mint_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = mint_repo
    _write_cone(repo, "run-1", "sub\n")
    clone = worker_clone.provision(repo, "run-1", is_live=_dead)
    base = worker_clone.base_sha(clone)
    rows = {f"state/bug-backlog/row-{i}.yaml": f"row: {i}\n".encode() for i in range(146)}
    conflict, changed, gone, present, *missing = rows
    _commit_minted_rows(repo, rows)
    (repo / changed).write_bytes(b"changed after mint\n")
    _git(repo, "rm", "--quiet", "--", gone)
    _git(repo, "add", "--", changed)
    _git(repo, "commit", "-qm", "change two minted rows")
    (clone / conflict).parent.mkdir(parents=True)
    (clone / conflict).write_bytes(b"pending row edit\n")
    (clone / changed).write_bytes(b"changed after mint\n")
    (clone / present).write_bytes(rows[present])
    (clone / "sub" / "b.txt").write_bytes(b"pending test edit\n")
    _git(clone, "add", "--", "sub/b.txt")
    calls: list[str] = []
    _tap_git(monkeypatch, lambda lane, argv, kw: calls.append(argv[0]))
    assert worker_clone.provision(repo, "run-1", is_live=_dead) == clone
    assert _git(clone, "rev-parse", "HEAD") == worker_clone.base_sha(clone) == base
    assert _git(clone, "diff", "--cached", "--name-only") == "sub/b.txt"
    assert (clone / "sub" / "b.txt").read_bytes() == b"pending test edit\n"
    assert (clone / conflict).read_bytes() == b"pending row edit\n"
    assert (clone / changed).read_bytes() == b"changed after mint\n"
    assert (clone / present).read_bytes() == rows[present]
    assert not (clone / gone).exists()
    assert all((clone / rel).read_bytes() == rows[rel] for rel in missing)
    assert worker_clone.unavailable_rows(clone) == {Path(p).stem for p in (conflict, changed, gone)}
    assert len(calls) <= 5
