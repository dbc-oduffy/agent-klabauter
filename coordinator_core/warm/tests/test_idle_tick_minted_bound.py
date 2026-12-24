"""Warm idle tick wiring for the minted-bound sweep."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ask_spool import minted_bound
from coordinator_core.warm import breadcrumb, idle, lifecycle, recovery_roots, server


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
    monkeypatch.setattr(recovery_roots, "registered_roots", lambda: frozenset({repo.resolve()}))
    yield server._ServerContext(
        name="pipe-mb",
        sid="sid-mb",
        version_state=_FakeVersionState(),
        engine_root=tmp_path,
        spawn_epoch=1234.5,
    )
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


def test_tick_passes_repos_and_boot_epoch(ctx, repo, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []

    def fake(repos, now=None, engine_boot_epoch=None):
        seen.append((list(repos), engine_boot_epoch))
        return True

    monkeypatch.setattr(minted_bound, "on_idle_tick", fake)
    marks: list = []
    monkeypatch.setattr(idle, "mark_invocation", lambda: marks.append(1))
    ctx._idle_tick()
    assert seen == [([repo], 1234.5)]
    assert marks


def test_tick_does_not_mark_when_sweep_did_not_run(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    monkeypatch.setattr(minted_bound, "on_idle_tick", lambda *a, **k: calls.append(1) or False)
    marks: list = []
    monkeypatch.setattr(idle, "mark_invocation", lambda: marks.append(1))
    ctx._idle_tick()
    assert calls == [1]
    assert not marks


def test_sweep_failure_never_escapes_the_tick(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("bound sweep exploded")

    monkeypatch.setattr(minted_bound, "on_idle_tick", boom)
    ctx._idle_tick()
