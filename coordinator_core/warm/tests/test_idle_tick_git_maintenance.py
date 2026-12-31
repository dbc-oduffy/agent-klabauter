"""The warm idle tick calls the git-maintenance trigger with the served repos, and a failure in it
never escapes the tick."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.git import maintenance_tick
from coordinator_core.warm import breadcrumb, idle, lifecycle, server


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return self.is_skewed(client_token)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "served"
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return path


@pytest.fixture
def ctx(tmp_path: Path, repo, monkeypatch: pytest.MonkeyPatch):
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root=None: tmp_path / "svc")
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [repo])
    yield server._ServerContext(
        name="pipe-maint", sid="sid-maint", version_state=_FakeVersionState(), engine_root=tmp_path
    )
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


def test_idle_tick_hands_served_repos_to_the_maintenance_trigger(ctx, repo, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []
    monkeypatch.setattr(maintenance_tick, "on_idle_tick", lambda repos: seen.append(list(repos)) or False)
    ctx._idle_tick()
    assert seen == [[repo]]


def test_a_launch_counts_as_engine_work(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    marked: list = []
    monkeypatch.setattr(maintenance_tick, "on_idle_tick", lambda repos: True)
    monkeypatch.setattr(idle, "mark_invocation", lambda: marked.append(1))
    ctx._idle_tick()
    assert marked


def test_idle_tick_offers_a_registered_non_served_store(ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_objects, pack_deletion_pause

    monkeypatch.setattr(pack_deletion_pause, "PACK_DELETION_PAUSED", False)
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [])
    registry = tmp_path / "engine-read-stores"
    registry.mkdir()
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    (registry / "e").write_text(str(other / ".git") + "\n", encoding="utf-8")
    monkeypatch.setattr(git_objects, "read_store_registry_dir", lambda: registry)
    monkeypatch.setattr(maintenance_tick, "_next_check", {})
    monkeypatch.setattr(maintenance_tick, "_registry_next", float("-inf"))
    monkeypatch.setattr(maintenance_tick, "_registry_cache", [])
    # tmp_path lives under the system temp dir, whose registry entries the tick unlinks.
    monkeypatch.setattr(maintenance_tick, "_temp_root", lambda: tmp_path / "system-temp")
    launched: list = []
    monkeypatch.setattr(maintenance_tick, "_spawn", lambda r, tiers: launched.append(r) or True)
    ctx._idle_tick()
    assert other.resolve() in launched


def test_trigger_failure_never_escapes_the_tick(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(repos):
        raise RuntimeError("maintenance broke")

    monkeypatch.setattr(maintenance_tick, "on_idle_tick", boom)
    ctx._idle_tick()
