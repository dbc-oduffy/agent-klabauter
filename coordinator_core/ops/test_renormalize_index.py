"""Tests for coordinator_core.ops.renormalize_index.

Port-parity coverage for coordinator/bin/coordinator-renormalize-index (DOE-PORT
bin-entrypoint variant). Mined from
test-coordinator-renormalize-index.sh (DoE 432e3285, 2026-07-22):

  - Section A (platform-independent safety filters): real edits, worktree deletions,
    and sibling-staged changes are excluded from the phantom set and never staged;
    --check never writes the index; a clean tree is a no-op.
  - Section B (phantom-specific): the EOL phantom-dirty entry itself only manifests on
    Git-for-Windows/NTFS (git there uses a raw stat-size shortcut for `ls-files -m`
    that a `text=auto` clean-filter normalization can desync from the worktree, while
    `git diff` renormalizes and reports equal). On macOS/Linux git resolves the
    size-vs-content difference correctly at the `ls-files -m` layer too, so the fixture
    cannot be manufactured there; the oracle's own test skip-guards this section, and
    this port mirrors that skip-guard rather than asserting a platform behavior that
    does not exist here.
"""
from __future__ import annotations

import contextlib
import io
import subprocess

import pytest

from coordinator_core.ops import renormalize_index as rni
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _git(cwd, *args, **kwargs):
    run_kwargs = {**no_console_creationflags(), **kwargs}
    return git_setup.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
        **run_kwargs,
    )


def _new_repo(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    _git(d, "init", "-q")
    _git(d, "config", "user.email", "t@t")
    _git(d, "config", "user.name", "t")
    _git(d, "config", "core.autocrlf", "false")
    (d / ".gitattributes").write_text("* text=auto\n")
    _git(d, "add", ".gitattributes")
    _git(d, "commit", "-qm", "init")
    return d


def _lf(path, body: str = "alpha\nbeta\ngamma\n") -> None:
    path.write_text(body, newline="\n")


def _crlf(path, body: str = "alpha\r\nbeta\r\ngamma\r\n") -> None:
    with open(path, "wb") as fh:
        fh.write(body.encode("ascii"))


def _rev_parse(d, ref):
    res = _git(d, "rev-parse", ref)
    return res.stdout.strip()


def _staged_names(d):
    res = _git(d, "diff", "--cached", "--name-only")
    return set(res.stdout.splitlines())


def _worktree_diff_names(d):
    res = _git(d, "diff", "--name-only")
    return set(res.stdout.splitlines())


def test_not_a_git_repo(tmp_path: Path) -> None:
    d = tmp_path / "not-a-repo"
    d.mkdir()
    rc = rni.main([], cwd=str(d))
    assert rc == 1


def test_clean_tree_is_noop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d = _new_repo(tmp_path)
    rc = rni.main([], cwd=str(d))
    assert rc == 0
    assert _staged_names(d) == set()
    captured = capsys.readouterr()
    assert captured.out == ""


def test_real_edit_deletion_and_sibling_stage_excluded(tmp_path: Path) -> None:
    d = _new_repo(tmp_path)
    _lf(d / "real.txt")
    _lf(d / "gone.txt")
    _lf(d / "sib.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "fixtures")

    (d / "real.txt").write_text("alpha\nREAL-EDIT\ngamma\n", newline="\n")
    (d / "gone.txt").unlink()
    (d / "sib.txt").write_text("alpha\nSIB\ngamma\n", newline="\n")
    _git(d, "add", "sib.txt")

    sib_staged_before = _rev_parse(d, ":sib.txt")

    rc = rni.main([], cwd=str(d))
    assert rc == 0

    staged = _staged_names(d)
    assert "real.txt" not in staged
    assert "gone.txt" not in staged
    assert _rev_parse(d, ":sib.txt") == sib_staged_before
    assert "real.txt" in _worktree_diff_names(d)


def test_weird_named_real_edits_untouched(tmp_path: Path) -> None:
    d = _new_repo(tmp_path)
    _lf(d / "with space.txt")
    _lf(d / "uni_cafe.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "weird fixtures")

    (d / "with space.txt").write_text("alpha\nE1\ngamma\n", newline="\n")
    (d / "uni_cafe.txt").write_text("alpha\nE3\ngamma\n", newline="\n")

    rc = rni.main([], cwd=str(d))
    assert rc == 0
    diff_names = _worktree_diff_names(d)
    assert "with space.txt" in diff_names
    assert "uni_cafe.txt" in diff_names
    assert _staged_names(d) == set()


def test_check_only_never_writes_index(tmp_path: Path) -> None:
    d = _new_repo(tmp_path)
    _lf(d / "sib.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "fixtures")
    (d / "sib.txt").write_text("alpha\nSIB\ngamma\n", newline="\n")
    _git(d, "add", "sib.txt")

    staged_before = _rev_parse(d, ":sib.txt")
    rc = rni.main(["--check"], cwd=str(d))
    assert rc == 0
    assert _rev_parse(d, ":sib.txt") == staged_before


def test_bulk_real_edits_stay_excluded(tmp_path: Path) -> None:
    d = _new_repo(tmp_path)
    for i in range(60):
        _lf(d / f"f{i}.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "bulk")
    for i in range(60):
        (d / f"f{i}.txt").write_text(f"x\n{i}\n", newline="\n")

    rc = rni.main([], cwd=str(d))
    assert rc == 0
    assert _staged_names(d) == set()


def test_index_lock_present_defers(tmp_path: Path) -> None:
    d = _new_repo(tmp_path)
    _lf(d / "real.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "fixture")
    (d / "real.txt").write_text("alpha\nEDIT\ngamma\n", newline="\n")

    git_dir = d / ".git"
    lock = git_dir / "index.lock"
    lock.write_text("")
    try:
        rc = rni.main([], cwd=str(d))
        assert rc == 0
        assert _staged_names(d) == set()
    finally:
        lock.unlink()


def test_phantom_dirty_entry_cleared_or_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d = _new_repo(tmp_path)
    _lf(d / "phantom.txt")
    _lf(d / "realB.txt")
    _lf(d / "sibB.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "fixturesB")

    _crlf(d / "phantom.txt")
    (d / "realB.txt").write_text("alpha\nDELTA\ngamma\n", newline="\n")
    (d / "sibB.txt").write_text("alpha\nSIB\ngamma\n", newline="\n")
    _git(d, "add", "sibB.txt")
    _lf(d / "sibB.txt")

    status = _git(d, "status", "--porcelain", "--", "phantom.txt").stdout.strip()
    if not status:
        pytest.skip("platform does not exhibit EOL phantom-dirty status (not Git-for-Windows)")
    diff = _git(d, "diff", "--quiet", "--", "phantom.txt")
    if diff.returncode != 0:
        pytest.skip("phantom has a real content diff here — fixture not reproducible")

    sib_staged_before = _rev_parse(d, ":sibB.txt")

    rc = rni.main([], cwd=str(d))
    assert rc == 0

    status_after = _git(d, "status", "--porcelain", "--", "phantom.txt").stdout.strip()
    assert status_after == ""
    assert "phantom.txt" not in _staged_names(d)
    assert "realB.txt" in _worktree_diff_names(d)
    assert _rev_parse(d, ":sibB.txt") == sib_staged_before
    captured = capsys.readouterr()
    assert captured.out == ""


def test_leading_dash_filename_add_pathspec_safe(tmp_path: Path) -> None:
    d = _new_repo(tmp_path)
    _lf(d / "-rf.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "dash fixture")
    (d / "-rf.txt").write_text("alpha\nEDIT\ngamma\n", newline="\n")

    ok = rni._git_add_pathspec_from_stdin(["-rf.txt"], cwd=str(d))
    assert ok is True
    assert "-rf.txt" in _staged_names(d)


def test_git_add_refresh_failure_exits_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = _new_repo(tmp_path)
    _lf(d / "ghost.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "fixture")

    monkeypatch.setattr(rni, "_git_ls_files_modified", lambda cwd=None: ["ghost.txt"])
    monkeypatch.setattr(rni, "_git_add_pathspec_from_stdin", lambda paths, cwd=None: False)

    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        rc = rni.main([], cwd=str(d))
    err = buf.getvalue()

    assert rc == 1
    assert "WARNING" in err
    assert "git add refresh failed" in err


@pytest.mark.parametrize(
    "helper_name,expected_snippet",
    [
        ("_git_diff_name_only", "git diff"),
        ("_git_ls_files_modified", "git ls-files -m"),
    ],
)
def test_first_probe_failure_exits_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, helper_name, expected_snippet) -> None:
    d = _new_repo(tmp_path)

    monkeypatch.setattr(rni, helper_name, lambda cwd=None: None)
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        rc = rni.main([], cwd=str(d))
    err = buf.getvalue()

    assert rc == 1
    assert "ERROR" in err
    assert expected_snippet in err


def test_second_diff_probe_failure_exits_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = _new_repo(tmp_path)
    _lf(d / "phantom.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "fixture")
    monkeypatch.setattr(rni, "_git_ls_files_modified", lambda cwd=None: ["phantom.txt"])

    call_count = {"n": 0}
    real_diff = rni._git_diff_name_only

    def _flaky_diff(cwd=None):
        call_count["n"] += 1
        if call_count["n"] >= 2:
            return None
        return real_diff(cwd)

    monkeypatch.setattr(rni, "_git_diff_name_only", _flaky_diff)

    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        rc = rni.main([], cwd=str(d))
    err = buf.getvalue()

    assert rc == 1
    assert "ERROR" in err
    assert "git diff" in err
