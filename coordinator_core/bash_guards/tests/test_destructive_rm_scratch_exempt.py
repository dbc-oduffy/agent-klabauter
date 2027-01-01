"""check_destructive_rm passes targets resolving under <repo>/scratch and keeps
guarding the same rm outside it, via a `..` escape, or via a symlink escape."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.bash_guards.dispatch_checks import check_destructive_rm
from coordinator_core.testing import git_setup
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(*args: str, cwd: str) -> None:
    git_setup.run(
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

    # Never created, and outside tmp_path: every tmp_path already lies below a temp ancestor.
    top = Path(tmp_path.anchor) / "rmx-absent-root" / "plain" / "tmp"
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


def _subagent_check(cmd: str, cwd: str):
    """Run `cmd` through the subagent guard's hook entry as a dispatched executor."""
    from coordinator_core.bash_guards import block_subagent_destructive_action as guard

    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "session_id": "sess-scratch-var",
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
        "cwd": cwd,
    }
    return envelope_of(guard.check(payload))


@pytest.mark.parametrize(
    "cmd",
    [
        'T=$(mktemp -d); touch "$T/a"; rm -rf "$T"',
        "T=$(mktemp -d) && rm -rf $T",
        'T=`mktemp -d`; rm -rf "${T}"',
        'T="$(mktemp -d)"; rm -rf "$T/sub"',
        'T=$(mktemp -d -p {tmp}); touch "$T/a"; rm -rf "$T"',
        'S={tmp}/work; rm -rf "$S/x"',
        'S={tmp}; T=$(mktemp -d -p "$S"); rm -rf "$T"',
        "rm -rf {tmp}/x",
    ],
)
def test_subagent_rm_rf_of_own_scratch_variable_is_admitted(repo, cmd):
    import tempfile

    # Bash reads an unquoted backslash as an escape, so the temp dir is spelled with `/`.
    cmd = cmd.replace("{tmp}", Path(tempfile.gettempdir()).as_posix())
    assert _subagent_check(cmd, str(repo)) is None


def test_subagent_rm_rf_of_machine_scratch_root_is_admitted(repo, monkeypatch):
    from coordinator_core import machine_resolver

    # Never created, and outside the temp dir, so only the registry key can admit it.
    root = Path(repo.anchor) / "rmx-absent-root" / "machine-scratch-root"
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: str(root) if key == "paths.scratch_root" else None)
    spelled = root.as_posix()
    assert _subagent_check(f"rm -rf {spelled}/x", str(repo)) is None
    assert _subagent_check(f'R={spelled}; rm -rf "$R/x"', str(repo)) is None
    assert _subagent_check(f"rm -rf {spelled}", str(repo)) is not None
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: None)
    assert _subagent_check(f"rm -rf {spelled}/x", str(repo)) is not None


@pytest.mark.parametrize(
    "cmd",
    [
        'rm -rf "$HOME/x"',
        'rm -rf "$U"',
        "rm -rf ./src",
        'T=/etc; rm -rf "$T"',
        'T=$(mktemp -d); T=/etc; rm -rf "$T"',
        'rm -rf "$T"; T=$(mktemp -d)',
        'T=/etc || T=$(mktemp -d); rm -rf "$T"',
        'T=$(mktemp -d); read T; rm -rf "$T"',
        'T=$(mktemp -d); export T=/etc; rm -rf "$T"',
        'T=$(mktemp -d); T+=/../../etc; rm -rf "$T"',
        'T=$(mktemp -d -p /etc); rm -rf "$T"',
        'T=$(mktemp -d foo.XXXX); rm -rf "$T"',
        # Enough `..` to leave the temp dir however deeply a session nests it.
        'T=$(mktemp -d); rm -rf "$T/' + "../" * 32 + 'etc"',
        'T=$(mktemp -d); rm -rf "$T" "$U"',
        'T=$(mktemp -d); cd /; rm -rf "$T"',
        'T=$(mktemp -d); rm -rf "$TMPDIR_OTHER"',
        'T=$(mktemp -d); for T in /etc; do rm -rf "$T"; done',
    ],
)
def test_subagent_rm_rf_of_non_scratch_variable_stays_denied(repo, cmd):
    out = _subagent_check(cmd, str(repo))
    assert out is not None
    assert "rm -r/-f" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_subagent_deny_text_names_the_admitted_scratch_locations(repo):
    out = _subagent_check('rm -rf "$U"', str(repo))
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "paths.scratch_root" in reason
    assert "any other exception" not in reason
