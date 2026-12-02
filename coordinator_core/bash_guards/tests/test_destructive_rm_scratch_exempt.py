"""check_destructive_rm passes targets resolving under <repo>/scratch and keeps
guarding the same rm outside it, via a `..` escape, or via a symlink escape."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.bash_guards.dispatch_checks import check_destructive_rm
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(*args: str, cwd: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
        **no_console_creationflags(),
    )


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git("init", "-q", cwd=str(root))
    _git("config", "user.email", "t@t.invalid", cwd=str(root))
    _git("config", "user.name", "t", cwd=str(root))
    (root / "tracked.txt").write_text("committed\n")
    _git("add", "tracked.txt", cwd=str(root))
    _git("commit", "-qm", "init", cwd=str(root))
    (root / "scratch").mkdir()
    return root


def _dirty_dir(path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "untracked.txt").write_text("uncommitted\n")


def _check(cmd: str):
    return envelope_of(check_destructive_rm(cmd))


def test_untracked_dir_in_scratch_passes_with_no_advisory(repo):
    _dirty_dir(repo / "scratch" / "Saved")
    assert _check(f"rm -rf {repo / 'scratch' / 'Saved'}") is None


def test_same_untracked_dir_outside_scratch_stays_denied(repo):
    _dirty_dir(repo / "control" / "Saved")
    out = _check(f"rm -rf {repo / 'control' / 'Saved'}")
    assert out is not None
    assert "uncommitted" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_dotdot_escape_out_of_scratch_stays_denied(repo):
    _dirty_dir(repo / "control" / "Saved")
    assert _check(f"rm -rf {repo / 'scratch' / '..' / 'control' / 'Saved'}") is not None


def test_symlink_escape_out_of_scratch_stays_denied(repo):
    _dirty_dir(repo / "control" / "Saved")
    link = repo / "scratch" / "link"
    try:
        os.symlink(str(repo / "control"), str(link), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable (Windows without developer mode)")
    assert _check(f"rm -rf {link / 'Saved'}") is not None
    assert _check(f"rm -rf {link}/") is not None
    assert _check(f"rm -rf {link}") is None
    assert (repo / "control" / "Saved").exists()


def test_symlink_inside_tmp_component_pointing_outside_is_judged_by_realpath(tmp_path):
    from coordinator_core.bash_guards.destructive_rm_support import _resolves_under_temp_or_scratch_dir

    outside = tmp_path / "plain" / "outside"
    _mk(outside / "Saved")
    _git("init", "-q", cwd=str(outside))
    link = tmp_path / "plain" / "tmp" / "link"
    link.parent.mkdir(parents=True)
    try:
        os.symlink(str(outside), str(link), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable (Windows without developer mode)")
    assert _resolves_under_temp_or_scratch_dir(str(link / "Saved")) is False
    assert _check(f"rm -rf {link}/") is not None
    assert (outside / "Saved").exists()


def test_nested_repo_root_with_a_commit_in_scratch_passes(repo):
    probe = repo / "scratch" / "probe"
    probe.mkdir()
    _git("init", "-q", cwd=str(probe))
    _git("config", "user.email", "t@t.invalid", cwd=str(probe))
    _git("config", "user.name", "t", cwd=str(probe))
    (probe / "f.txt").write_text("x\n")
    _git("add", "f.txt", cwd=str(probe))
    _git("commit", "-qm", "c", cwd=str(probe))
    assert _check(f"rm -rf {probe}") is None


def _ps_check(cmd: str):
    return envelope_of(check_destructive_rm(cmd))


def _mk(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "f.txt").write_text("x\n")
    return path


@pytest.mark.parametrize("name", ["scratch", "temp", "tmp", "TMP"])
def test_component_named_scratch_temp_tmp_is_exempt_in_both_dialects(tmp_path, name):
    target = _mk(tmp_path / "plain" / name / "claude" / "h" / "s" / "scratchpad")
    assert _check(f"rm -rf {target}") is None
    assert _ps_check(f"Remove-Item -Recurse -Force {target}") is None


def test_os_temp_dir_descendant_is_exempt_in_both_dialects(tmp_path):
    import tempfile

    base = tempfile.mkdtemp(prefix="rmx-")
    try:
        target = _mk(Path(base) / "claude" / "h" / "s" / "scratchpad")
        assert _check(f"rm -rf {target}") is None
        assert _ps_check(f"Remove-Item -Recurse -Force {target}") is None
    finally:
        import shutil

        shutil.rmtree(base, ignore_errors=True)


def test_name_that_merely_contains_tmp_is_not_exempt(tmp_path):
    base = tmp_path / "plain"
    inner = _mk(base / "mytmp" / "Saved")
    _git("init", "-q", cwd=str(base / "mytmp"))
    assert _check(f"rm -rf {base / 'mytmp'}") is not None
    assert inner.exists()


def test_scratch_component_ancestor_itself_is_not_exempt(tmp_path):
    from coordinator_core.bash_guards.destructive_rm_support import _resolves_under_temp_or_scratch_dir

    top = tmp_path / "plain" / "tmp"
    top.mkdir(parents=True)
    assert _resolves_under_temp_or_scratch_dir(str(top)) is False
    assert _resolves_under_temp_or_scratch_dir(str(top / "x")) is True


def test_repo_inside_tmp_component_stays_denied(tmp_path):
    repo = tmp_path / "plain" / "tmp" / "repo"
    repo.mkdir(parents=True)
    _git("init", "-q", cwd=str(repo))
    assert _check(f"rm -rf {repo}") is not None
    assert _check(f"rm -rf {repo / '.git'}") is not None
    assert _ps_check(f"Remove-Item -Recurse -Force {repo / '.git'}") is not None


def test_dirty_dir_inside_repo_under_temp_stays_denied(repo):
    _dirty_dir(repo / "control" / "Saved")
    assert _check(f"rm -rf {repo / 'control' / 'Saved'}") is not None


def test_system_path_stays_denied_for_ps_and_bash():
    from coordinator_core.bash_guards.destructive_rm_support import _resolves_under_temp_or_scratch_dir

    for p in ("/usr", "/usr/lib", "/"):
        assert _resolves_under_temp_or_scratch_dir(p) is False
