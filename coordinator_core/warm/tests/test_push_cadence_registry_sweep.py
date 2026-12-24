"""Registry-union sweep and the one-row-per-sweep telemetry (plan 2026-10-10-push-cadence-sweeps-registry-repos, C2).

Real tmp_path git repos with a local bare remote; the registry reader and the telemetry
directory are faked, and the detached push job runs inline: a sweep launches it and reports the
repo `ahead` and not yet `pushed`, and a later sweep reads the job's recorded result.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.fleet._memo_resolver import RegistryReadError
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.testing import git_setup
from coordinator_core.warm import push_background, push_cadence, telemetry

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    push_cadence.reset_cadence_for_test()
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "author")
    svc = tmp_path / "svc"
    monkeypatch.setattr(telemetry, "svc_dir", lambda engine_root=None: svc)
    monkeypatch.setattr(push_background, "_sleep", lambda _secs: None)

    def _run_inline(_engine_root, _script, args, **_kwargs):
        push_background.main(args)
        return True

    monkeypatch.setattr(detached_spawn, "spawn_detached", _run_inline)
    yield
    push_cadence.reset_cadence_for_test()


def _git(args, cwd) -> None:
    git_setup.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _repo_ahead(tmp_path: Path, name: str, *, remote: "Path | None" = None) -> Path:
    """A repo on a day branch, one commit ahead of its upstream. A `remote`
    that does not exist makes the later push fail."""
    bare = tmp_path / f"{name}-bare.git"
    bare.mkdir()
    _git(["init", "-q", "--bare", str(bare)], tmp_path)
    repo = tmp_path / name
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "t@t.example"], repo)
    _git(["config", "user.name", "t"], repo)
    (repo / "a.txt").write_text("seed", encoding="utf-8")
    _git(["add", "--", "a.txt"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    _git(["branch", "-m", "work/day"], repo)
    _git(["remote", "add", "origin", str(bare)], repo)
    _git(["push", "-q", "-u", "origin", "work/day"], repo)
    (repo / "b.txt").write_text("more", encoding="utf-8")
    _git(["add", "--", "b.txt"], repo)
    _git(["commit", "-q", "-m", "unpushed"], repo)
    if remote is not None:
        _git(["remote", "set-url", "origin", str(remote)], repo)
    return repo


def _remote_head(repo: Path) -> str:
    url = git_setup.run(
        ["git", "remote", "get-url", "origin"], cwd=str(repo), capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()
    return subprocess.run(
        ["git", "rev-parse", "work/day"], cwd=url, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _local_head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _registry(monkeypatch, repos: dict) -> None:
    monkeypatch.setattr(push_cadence, "read_registry_repos", lambda: {k: str(v) for k, v in repos.items()})


def _rows() -> list:
    path = telemetry.push_sweep_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_idle_tick_with_empty_served_set_pushes_registry_repo(tmp_path, monkeypatch):
    repo = _repo_ahead(tmp_path, "reg")
    _registry(monkeypatch, {"reg": repo})
    assert _remote_head(repo) != _local_head(repo)

    assert push_cadence.on_idle_tick(
        served_repos=lambda: push_cadence.registry_sweep_repos([]), clock=lambda: 0.0
    ) is False
    ran = push_cadence.on_idle_tick(
        served_repos=lambda: push_cadence.registry_sweep_repos([]),
        clock=lambda: push_cadence.PUSH_CADENCE_INTERVAL_SECS,
    )

    assert ran is True
    assert _remote_head(repo) == _local_head(repo)
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["ahead"] == [str(repo)]
    assert rows[0]["failed"] == []


def test_clean_repos_spend_no_ceiling_so_the_dirty_tail_is_reached(tmp_path, monkeypatch):
    clean = [_repo_ahead(tmp_path, f"clean{i}") for i in range(3)]
    for root in clean:
        push_cadence.sweep_repos([root], clock=lambda: 0.0)
    dirty = _repo_ahead(tmp_path, "dirty")
    ticks = iter([0.0, 0.0, 0.5, 1.0, 1.5, 2.0])
    clock = lambda: next(ticks, 100.0)  # noqa: E731

    push_cadence.sweep_repos(
        [*clean, dirty], total_ceiling_secs=6.0, per_repo_budget_secs=5.0, clock=clock
    )

    assert _remote_head(dirty) == _local_head(dirty)
    row = _rows()[-1]
    assert row["ahead"] == [str(dirty)]
    assert row["failed"] == []
    assert row["not_reached"] == []


def test_registry_union_orders_served_first_and_dedups(tmp_path, monkeypatch):
    served = tmp_path / "served"
    other = tmp_path / "other"
    served.mkdir()
    other.mkdir()
    _registry(monkeypatch, {"a": other, "b": served})

    assert push_cadence.registry_sweep_repos([served]) == [served, other]


def test_missing_registry_path_is_dropped(tmp_path, monkeypatch):
    live = tmp_path / "live"
    live.mkdir()
    _registry(monkeypatch, {"gone": tmp_path / "nope", "live": live})

    assert push_cadence.registry_sweep_repos([]) == [live]


def test_registry_read_error_leaves_served_set(tmp_path, monkeypatch):
    served = tmp_path / "served"
    served.mkdir()

    def _boom():
        raise RegistryReadError("unreadable")

    monkeypatch.setattr(push_cadence, "read_registry_repos", _boom)

    assert push_cadence.registry_sweep_repos([served]) == [served]


def test_each_sweep_appends_one_row_and_a_rejected_push_is_named_by_the_next(tmp_path, monkeypatch):
    good = _repo_ahead(tmp_path, "good")
    bad = _repo_ahead(tmp_path, "bad", remote=tmp_path / "missing-remote.git")
    clean = _repo_ahead(tmp_path, "clean")
    _git(["push", "-q", "origin", "work/day"], clean)

    push_cadence.sweep_repos([good, bad, clean], clock=lambda: 0.0)
    rows = _rows()

    assert len(rows) == 1
    assert sorted(rows[0]["ahead"]) == sorted([str(good), str(bad)])
    assert rows[0]["failed"] == []
    assert _remote_head(good) == _local_head(good)

    push_cadence.sweep_repos([good, bad, clean], clock=lambda: 0.0)
    rows = _rows()
    assert len(rows) == 2
    assert rows[1]["ahead"] == [str(bad)]
    assert rows[1]["failed"] == [str(bad)]


def test_every_ahead_repo_is_pushed_in_one_sweep_and_the_row_names_them(tmp_path, monkeypatch):
    first = _repo_ahead(tmp_path, "first")
    second = _repo_ahead(tmp_path, "second")
    clean = _repo_ahead(tmp_path, "clean")
    _git(["push", "-q", "origin", "work/day"], clean)
    ticks = iter([0.0, 100.0])
    clock = lambda: next(ticks, 100.0)  # noqa: E731

    push_cadence.sweep_repos([clean, first, second], clock=clock)

    rows = _rows()
    assert len(rows) == 1
    assert sorted(rows[0]["ahead"]) == sorted([str(first), str(second)])
    assert rows[0]["not_reached"] == []
    assert str(clean) in rows[0]["skipped"]
    assert rows[0]["failed"] == []
    assert rows[0]["elapsed_secs"] == 100.0
    assert _remote_head(first) == _local_head(first)
    assert _remote_head(second) == _local_head(second)


def test_not_reached_lists_only_ahead_repos(tmp_path, monkeypatch):
    first = _repo_ahead(tmp_path, "first")
    slow = _repo_ahead(tmp_path, "slow")
    slower = _repo_ahead(tmp_path, "slower")
    clean = _repo_ahead(tmp_path, "clean")
    _git(["push", "-q", "origin", "work/day"], clean)
    monkeypatch.setattr(
        push_cadence,
        "resolve_push_ceiling",
        lambda root, *, default_secs: 100.0 if root.name.startswith("slow") else default_secs,
    )

    push_cadence.sweep_repos([clean, first, slow, slower], allow_extended_first=True)

    row = _rows()[0]
    assert len(row["not_reached"]) == 1
    assert set(row["not_reached"]) <= set(row["ahead"])
    assert str(clean) not in row["not_reached"]
    assert str(clean) in row["skipped"]
    assert str(clean) not in row["ahead"]


def test_idle_tick_given_a_swept_list_does_not_read_the_registry_again(tmp_path, monkeypatch):
    repo = _repo_ahead(tmp_path, "reg")
    reads = []

    def _read():
        reads.append(1)
        return {"reg": str(repo)}

    monkeypatch.setattr(push_cadence, "read_registry_repos", _read)
    swept = push_cadence.registry_sweep_repos([])
    assert len(reads) == 1
    marked = []
    monkeypatch.setattr(push_cadence, "mark_due_markers", lambda repos: marked.append(list(repos)) or [])

    push_cadence.on_idle_tick(served_repos=lambda: swept, swept_repos=swept, clock=lambda: 0.0)

    assert len(reads) == 1
    assert marked == [swept]


def test_idle_tick_without_a_swept_list_still_sweeps_the_registry(tmp_path, monkeypatch):
    repo = _repo_ahead(tmp_path, "reg")
    _registry(monkeypatch, {"reg": repo})
    marked = []
    monkeypatch.setattr(push_cadence, "mark_due_markers", lambda repos: marked.append(list(repos)) or [])

    push_cadence.on_idle_tick(served_repos=lambda: [], clock=lambda: 0.0)

    assert marked == [[repo]]
