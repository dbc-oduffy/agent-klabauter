"""A scoped mirror restores a lost file only among its closure with no whole-index `ls-files -d`; a full mirror keeps the whole-index restore."""
from __future__ import annotations

import subprocess
import tempfile
from contextlib import contextmanager

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

MOD_TEST = "tests/test_mod.py"
SCOPED = frozenset({"pkg/__init__.py", "pkg/mod.py", MOD_TEST})


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    out = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    )
    return out.stdout.strip()


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/mod.py", "VALUE = 1\n")
    _write(root, "pkg/other.py", "OTHER = 2\n")
    _write(root, MOD_TEST, "from pkg import mod\n")
    _write(root, "docs/unrelated.txt", "unrelated\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _leg_log():
    @contextmanager
    def leg(name):
        yield {}

    return leg


def _slot(tmp_path, closure):
    root = _repo(tmp_path)
    mroot = tmp_path / "m"
    sha = _git(root, "rev-parse", "HEAD")
    cov._prepare(root, mroot, sha, _leg_log(), closure=closure)
    return root, mroot, sha, mroot / root.resolve().name


@pytest.fixture
def spawns(monkeypatch):
    seen: list = []
    real = cov._run

    def spy(argv, cwd, timeout, *a, **k):
        seen.append(tuple(argv[1:]))
        return real(argv, cwd, timeout, *a, **k)

    monkeypatch.setattr(cov, "_run", spy)
    return seen


def test_a_scoped_advance_restores_a_deleted_closure_member_byte_exact_with_no_whole_index_listing(tmp_path, spawns):
    root, mroot, sha, dest = _slot(tmp_path, SCOPED)
    (dest / "pkg" / "mod.py").unlink()
    spawns.clear()
    cov._advance(dest, mroot, sha, SCOPED)
    assert (dest / "pkg" / "mod.py").read_bytes() == b"VALUE = 1\n"
    assert not [a for a in spawns if a[0] == "ls-files"]
    assert [a for a in spawns if a[0] == "checkout-index"]


def test_a_scoped_advance_with_nothing_missing_spawns_no_listing_and_no_checkout(tmp_path, spawns):
    root, mroot, sha, dest = _slot(tmp_path, SCOPED)
    spawns.clear()
    assert cov._restore_missing(dest, mroot, SCOPED) == 0
    assert not [a for a in spawns if a[0] in ("ls-files", "checkout-index")]


def test_a_scoped_restore_leaves_a_file_outside_the_closure_unwritten(tmp_path):
    root, mroot, sha, dest = _slot(tmp_path, SCOPED)
    assert not (dest / "pkg" / "other.py").exists()
    cov._restore_missing(dest, mroot, SCOPED)
    assert not (dest / "pkg" / "other.py").exists()


def test_a_closure_member_the_index_lacks_is_passed_over_not_an_error(tmp_path):
    root, mroot, sha, dest = _slot(tmp_path, SCOPED)
    assert cov._restore_missing(dest, mroot, SCOPED | {"pkg/not_in_the_index.py"}) == 0
    assert not (dest / "pkg" / "not_in_the_index.py").exists()


def test_a_full_mirror_still_restores_by_the_whole_index_listing(tmp_path, spawns):
    root, mroot, sha, dest = _slot(tmp_path, None)
    (dest / "docs" / "unrelated.txt").unlink()
    (dest / "pkg" / "other.py").unlink()
    spawns.clear()
    cov._advance(dest, mroot, sha, None)
    assert (dest / "docs" / "unrelated.txt").read_bytes() == b"unrelated\n"
    assert (dest / "pkg" / "other.py").read_bytes() == b"OTHER = 2\n"
    assert ("ls-files", "-d", "-z") in spawns


def test_a_timed_out_export_step_names_itself_as_export_unavailable_with_its_command():
    exc = subprocess.TimeoutExpired(["git", "ls-files", "-d", "-z"], 240.0)
    err = cov._timeout_error(exc, None, "advance")
    assert isinstance(err, cov.ExportError)
    assert err.export_unavailable["step"] == "advance"
    assert err.export_unavailable["command"] == "git ls-files -d -z"
    assert err.export_unavailable["timeout_s"] == 240.0
