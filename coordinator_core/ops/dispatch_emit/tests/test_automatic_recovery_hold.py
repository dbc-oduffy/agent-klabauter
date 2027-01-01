from pathlib import Path

from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import (
    automatic_recovery_held,
    repo_root_is_checkout,
)
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head


def _checkout(root):
    return write_checkout_head(root)


def test_hold_marker_present_and_removed(tmp_path):
    assert not automatic_recovery_held(tmp_path)
    marker = tmp_path / ".coordinator-local" / "automatic-recovery.hold"
    marker.parent.mkdir()
    marker.write_text("hold", encoding="utf-8")
    assert automatic_recovery_held(tmp_path)
    marker.unlink()
    assert not automatic_recovery_held(tmp_path)


def test_a_hold_marker_that_is_not_a_readable_file_still_holds(tmp_path, monkeypatch):
    (tmp_path / ".coordinator-local" / "automatic-recovery.hold").mkdir(parents=True)
    assert automatic_recovery_held(tmp_path)

    def denied(self, **kwargs):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "stat", denied)
    assert automatic_recovery_held(tmp_path / "elsewhere")


def test_real_checkout_is_a_checkout(tmp_path):
    assert repo_root_is_checkout(_checkout(tmp_path / "repo"))


def test_missing_root_is_not_a_checkout_and_is_not_created(tmp_path):
    missing = tmp_path / "gone" / "source"
    assert not repo_root_is_checkout(missing)
    assert not missing.exists()
    assert not missing.parent.exists()


def test_empty_and_relative_roots_are_never_a_checkout_even_when_the_cwd_is_one(tmp_path, monkeypatch):
    repo = _checkout(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert not repo_root_is_checkout("")
    assert not repo_root_is_checkout("   ")
    assert not repo_root_is_checkout(".")
    assert not repo_root_is_checkout("repo")
    assert repo_root_is_checkout(str(repo))
    assert sorted(p.name for p in repo.iterdir()) == [".git"]


def test_non_git_stub_root_is_not_a_checkout(tmp_path):
    stub = tmp_path / "stub"
    (stub / ".coordinator-local").mkdir(parents=True)
    assert not repo_root_is_checkout(stub)
    (stub / ".git").mkdir()
    assert not repo_root_is_checkout(stub)
    assert not (stub / ".git" / "HEAD").exists()


def test_hold_marker_in_the_cwd_is_not_a_hold_for_an_empty_or_relative_root(tmp_path, monkeypatch):
    (tmp_path / ".coordinator-local").mkdir()
    (tmp_path / ".coordinator-local" / "automatic-recovery.hold").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert not automatic_recovery_held("")
    assert not automatic_recovery_held(".")
    assert automatic_recovery_held(str(tmp_path))
