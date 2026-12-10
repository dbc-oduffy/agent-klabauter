from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.ops.dispatch_emit.tests._git_fixture import register_basetemp, write_checkout_head
from coordinator_core.warm import recovery_roots, server


@pytest.fixture(autouse=True)
def _checkout_fixture_knows_the_basetemp(tmp_path_factory):
    register_basetemp(tmp_path_factory.getbasetemp())


@pytest.mark.parametrize("bad", ["", "relative/root", str(Path(__file__).resolve().parents[2])])
def test_checkout_head_writer_refuses_a_root_outside_the_pytest_temp_tree(bad):
    real_head = Path(__file__).resolve().parents[2].parent / ".git" / "HEAD"
    before = real_head.read_bytes() if real_head.exists() else None
    with pytest.raises(AssertionError):
        write_checkout_head(Path(bad))
    assert (real_head.read_bytes() if real_head.exists() else None) == before


def test_checkout_head_writer_accepts_a_root_under_the_pytest_temp_tree(tmp_path):
    root = write_checkout_head(tmp_path / "ok")
    assert (root / ".git" / "HEAD").is_file()


def _checkout(root: Path, head: str) -> Path:
    write_checkout_head(root)
    (root / ".git" / "HEAD").write_text(head + "\n", encoding="ascii")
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
    root = write_checkout_head(tmp_path / "linked")
    (root / ".git" / "HEAD").unlink()
    (root / ".git").rmdir()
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


def test_scratch_and_build_roots_are_excluded_from_recovery(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    build = tmp_path / "build"
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(scratch))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", str(build))
    inside = _checkout(scratch / "x", "ref: refs/heads/main")
    built = _checkout(build / "y", "ref: refs/heads/main")
    sibling = _checkout(tmp_path / "scratch-sibling", "ref: refs/heads/main")
    registered = frozenset({inside, built, sibling})
    assert recovery_roots.served_root_excluded(inside)
    assert recovery_roots.served_root_excluded(built)
    assert recovery_roots.served_root_excluded(scratch)
    assert not recovery_roots.served_root_excluded(sibling)
    assert not recovery_roots.eligible(inside, registered)
    assert not recovery_roots.eligible(built, registered)
    assert recovery_roots.eligible(sibling, registered)


def test_missing_and_stub_roots_are_ineligible_and_nothing_is_created(tmp_path):
    missing = tmp_path / "gone" / "source"
    stub = tmp_path / "stub"
    stub.mkdir()
    registered = frozenset({missing, stub})
    assert not recovery_roots.eligible(missing, registered)
    assert not recovery_roots.eligible(stub, registered)
    assert not missing.exists()
    assert not missing.parent.exists()
    assert sorted(p.name for p in stub.iterdir()) == []


def test_unset_scratch_and_build_roots_exclude_nothing(tmp_path, monkeypatch):
    from coordinator_core import run_scratch

    monkeypatch.delenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", raising=False)
    monkeypatch.setattr(run_scratch, "configured", lambda key: None)
    root = _checkout(tmp_path / "project", "ref: refs/heads/main")
    assert not recovery_roots.served_root_excluded(root)
    assert recovery_roots.eligible(root, frozenset({root}))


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
