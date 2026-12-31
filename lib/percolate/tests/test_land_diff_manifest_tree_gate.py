"""land_diff's expected_tree gate refuses a commit whose worktree bytes disagree with the manifest."""

from __future__ import annotations

import contextlib
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from percolate import diff_commit  # noqa: E402
from percolate.diff_commit import DestWrite, ManifestTreeMismatchError, land_diff  # noqa: E402
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
_STAMP = diff_commit._STAMP


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True, **_NO_CONSOLE
    ).stdout


def _dest(tmp_path):
    root = tmp_path / "dest"
    for rel, text in {_STAMP: "sha:old\n", "a.txt": "v0\n"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(text.encode())
    _git(root, "init", "-q", "-b", "work/z")
    _git(root, "config", "user.email", "t@local")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _writes():
    return [DestWrite(_STAMP, b"sha:new\n", 0o100644), DestWrite("a.txt", b"v1\n", 0o100644)]


def _expected():
    return {_STAMP: diff_commit._blob_sha(b"sha:new\n"), "a.txt": diff_commit._blob_sha(b"v1\n")}


def _stale_hold(root):
    @contextlib.contextmanager
    def hold():
        yield
        (root / _STAMP).write_bytes(b"sha:old\n")

    return hold


def test_stale_stamp_after_hold_refuses_restores_and_commits_nothing(tmp_path):
    root = _dest(tmp_path)
    head = _git(root, "rev-parse", "HEAD")
    with pytest.raises(ManifestTreeMismatchError) as exc:
        land_diff(root, _writes(), [], "m", commit=True, hold=_stale_hold(root), expected_tree=_expected())
    assert _STAMP in str(exc.value) and "a.txt" not in str(exc.value)
    assert _git(root, "rev-parse", "HEAD") == head
    assert (root / _STAMP).read_bytes() == b"sha:old\n"
    assert (root / "a.txt").read_bytes() == b"v0\n"


def test_matching_tree_commits(tmp_path):
    root = _dest(tmp_path)
    head = _git(root, "rev-parse", "HEAD")
    out = land_diff(root, _writes(), [], "m", commit=True, expected_tree=_expected())
    assert out.commit_sha and _git(root, "rev-parse", "HEAD").strip() == out.commit_sha
    assert _git(root, "rev-parse", "HEAD") != head


def test_stale_stamp_without_expected_tree_still_commits(tmp_path):
    root = _dest(tmp_path)
    out = land_diff(root, _writes(), [], "m", commit=True, hold=_stale_hold(root))
    assert out.commit_sha


def test_non_committing_call_is_not_gated(tmp_path):
    root = _dest(tmp_path)
    out = land_diff(
        root, _writes(), [], "m", commit=False, hold=_stale_hold(root), expected_tree=_expected()
    )
    assert out.commit_sha is None


def test_eol_crlf_write_lands_against_its_clean_filtered_blob(tmp_path):
    root = _dest(tmp_path)
    (root / ".gitattributes").write_bytes(b"*.cmd text eol=crlf\n")
    _git(root, "add", ".gitattributes")
    _git(root, "commit", "-q", "-m", "attrs")
    crlf = b"@echo off\r\nexit /b 0\r\n"
    lf_sha = diff_commit._blob_sha(crlf.replace(b"\r\n", b"\n"))

    out = land_diff(
        root, [DestWrite("x.cmd", crlf, 0o100644)], [], "m", commit=True, expected_tree={"x.cmd": lf_sha}
    )

    assert out.commit_sha is not None
    assert _git(root, "rev-parse", "HEAD:x.cmd").strip() == lf_sha
