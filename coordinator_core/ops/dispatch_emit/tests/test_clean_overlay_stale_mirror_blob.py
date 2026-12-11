"""A warm mirror whose bytes differ from the measured tree is rebuilt once, then refused naming the path."""
from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEST = "tests/test_mod.py"
MOD = "pkg/mod.py"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, "pkg/__init__.py", "")
    _write(root, MOD, "VALUE = 1\n")
    _write(root, TEST, "from pkg import mod\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "one")
    first = _git(root, "rev-parse", "HEAD")
    _write(root, MOD, "VALUE = 2\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "two")
    return root, first


def _stale(dest, first):
    _git(dest, "checkout", first, "--", MOD)
    assert (dest / MOD).read_text(encoding="utf-8").strip() == "VALUE = 1"


@pytest.mark.parametrize("argv", [[TEST], []], ids=["scoped", "full"])
def test_a_stale_blob_in_a_warm_mirror_is_rebuilt_to_the_measured_bytes(tmp_path, argv):
    root, first = _repo(tmp_path)
    with cov.clean_export(root, "run1", [], argv=argv) as dest:
        warm = dest
    _stale(warm, first)

    with cov.clean_export(root, "run2", [], argv=argv) as dest:
        assert (dest / MOD).read_text(encoding="utf-8").strip() == "VALUE = 2"
        assert _git(dest, "diff", "--name-only", _git(root, "rev-parse", "HEAD")) == ""


def test_a_blob_that_stays_stale_after_the_rebuild_is_refused_naming_the_path(tmp_path, monkeypatch):
    root, first = _repo(tmp_path)
    with cov.clean_export(root, "run1", [], argv=[TEST]) as dest:
        warm = dest
    _stale(warm, first)
    real = cov._fill

    def stale_fill(dest, mroot, sha, closure):
        written = real(dest, mroot, sha, closure)
        _stale(dest, first)
        return written

    monkeypatch.setattr(cov, "_fill", stale_fill)
    with pytest.raises(cov.ExportError) as caught:
        with cov.clean_export(root, "run2", [], argv=[TEST]):
            raise AssertionError("the test leg must never start on a stale mirror")
    assert f"stale_mirror_blob: {MOD}" in str(caught.value)


def test_a_matching_warm_mirror_adds_exactly_one_diff_spawn_and_stays_warm(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    with cov.clean_export(root, "run1", [], argv=[TEST]):
        pass
    seen = []
    real_git = cov.run_git
    monkeypatch.setattr(cov, "run_git", lambda args, *a, **k: seen.append(["git", *args]) or real_git(args, *a, **k))
    fills = []
    real_fill = cov._fill
    monkeypatch.setattr(cov, "_fill", lambda *a, **k: fills.append(a) or real_fill(*a, **k))

    with cov.clean_export(root, "run2", [], argv=[TEST]):
        pass

    diffs = [argv for argv in seen if "diff" in argv and "--name-only" in argv and "-z" in argv]
    assert len(diffs) == 1
    assert fills == []
