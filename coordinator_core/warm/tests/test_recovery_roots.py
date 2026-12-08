from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.warm import recovery_roots, server


def _checkout(root: Path, head: str) -> Path:
    git = root / ".git"
    git.mkdir(parents=True)
    (git / "HEAD").write_text(head + "\n", encoding="ascii")
    return root


def test_automatic_recovery_requires_an_exact_registered_git_checkout(tmp_path):
    attached = _checkout(tmp_path / "project", "ref: refs/heads/main")
    detached = _checkout(tmp_path / "project-freeze", "2" * 40)
    sibling = _checkout(tmp_path / "project-shadow", "ref: refs/heads/main")
    archive_export = tmp_path / "archive"
    archive_export.mkdir()
    registered = frozenset({attached, detached, archive_export})
    assert recovery_roots.eligible(attached, registered)
    assert not recovery_roots.eligible(detached, registered)
    assert not recovery_roots.eligible(sibling, registered)
    assert not recovery_roots.eligible(archive_export, registered)


@pytest.mark.parametrize("markers", recovery_roots._DETACHED_OPERATION_MARKERS)
def test_registered_linked_checkout_keeps_recovery_during_git_operation(tmp_path, markers):
    root = tmp_path / "linked"
    root.mkdir()
    git = tmp_path / "private-gitdir"
    git.mkdir()
    (root / ".git").write_text("gitdir: ../private-gitdir\n", encoding="ascii")
    head = git / "HEAD"
    head.write_text("ref: refs/heads/topic\n", encoding="ascii")
    registered = frozenset({root})
    assert recovery_roots.eligible(root, registered)
    head.write_text("2" * 40, encoding="ascii")
    assert not recovery_roots.eligible(root, registered)
    first, *remaining = markers
    state = git / first
    state.parent.mkdir(exist_ok=True)
    state.write_text("refs/heads/topic\n", encoding="ascii")
    assert not recovery_roots.eligible(root, registered)
    for name in remaining:
        (git / name).write_text("operation in progress\n", encoding="ascii")
    assert recovery_roots.eligible(root, registered)
    assert not recovery_roots.eligible(root, frozenset())


def test_symlink_to_unregistered_checkout_cannot_inherit_registration(tmp_path):
    approved = _checkout(tmp_path / "project", "ref: refs/heads/main")
    other = _checkout(tmp_path / "project-shadow", "ref: refs/heads/main")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable on this host")
    assert not recovery_roots.eligible(alias, frozenset({approved}))


def test_transient_registry_parse_failure_only_keeps_same_registry_snapshot_briefly(tmp_path, monkeypatch):
    monkeypatch.setattr(machine_resolver, "registry_dir", lambda: tmp_path)
    tick = [10.0]
    monkeypatch.setattr(recovery_roots, "monotonic", lambda: tick[0])
    root = tmp_path / "working"
    remote = tmp_path / "other-working"
    registry = tmp_path / "registry.toml"
    local = tmp_path / "registry.local.toml"
    registry.write_text(f'[repos]\nactive = "{root.as_posix()}"\n', encoding="utf-8")
    assert recovery_roots.registered_roots() == {root}
    local.write_text("[repos", encoding="utf-8")
    assert recovery_roots.registered_roots() == {root}
    tick[0] += recovery_roots._REGISTRY_READ_GRACE_SECONDS
    assert recovery_roots.registered_roots() == set()
    local.write_text(f'[repos]\nactive = "{remote.as_posix()}"\n', encoding="utf-8")
    assert recovery_roots.registered_roots() == {remote}


def test_warm_request_drains_but_forced_idle_drain_rechecks_at_start(tmp_path, monkeypatch):
    pending = []
    called = []
    allow = [False]
    monkeypatch.setattr(recovery_roots, "idle_eligible", lambda root: allow[0])
    monkeypatch.setattr(server, "_spawn_background", lambda func, *args: pending.append((func, args)))
    monkeypatch.setattr(server, "_run_ask_spool_drain", lambda repo: called.append(repo))
    trigger = server._DrainTrigger()
    trigger.maybe_drain(tmp_path, force=True)
    assert pending == []
    trigger.maybe_drain(tmp_path)
    func, args = pending.pop()
    func(*args)
    assert called == [tmp_path]
    allow[0] = True
    trigger.maybe_drain(tmp_path, force=True)
    func, args = pending.pop()
    allow[0] = False
    func(*args)
    assert called == [tmp_path]
    assert not trigger._running
