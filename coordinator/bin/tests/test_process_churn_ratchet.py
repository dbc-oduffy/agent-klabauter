"""Ratchet: the transient-process-churn cuts (quarantine gc pin, leaf-git DETACHED_PROCESS, fixture `git init` count) cannot regress."""
import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

import coordinator_core

REPO_ROOT = Path(__file__).resolve().parents[3]
QUARANTINE_CONFTEST = REPO_ROOT / "coordinator_core" / "conftest.py"
_SELF_REL = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()  # trap: this file names the pattern it counts

# Count of tracked test files whose text spawns `git init`; a `coordinator_core.testing.git_setup` call
# runs in process and is not one. It may only go down: lower it when a file migrates to that seam.
GIT_INIT_TEST_FILE_CEILING = 210

_TEST_PATH = re.compile(r"(^|/)(tests?/|test_[^/]*$|conftest\.py$)")
_GIT_INIT_ARGV = re.compile(
    r"""\bgit(?:\.exe)?["']?\s*,[^\n]{0,160}?["']init["']"""
    r"""|\bgit(?:\.exe)? (?:-\S+ )*init\b"""
)
_IN_PROCESS_SETUP = re.compile(r"""\bgit_setup\.\w+\(\s*\[\s*["']git["'][^\]]*\]""")


def _count_git_init_test_files() -> int:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.split("\0")
    count = 0
    for rel in listed:
        if not rel or not _TEST_PATH.search(rel) or rel == _SELF_REL:
            continue
        try:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _GIT_INIT_ARGV.search(_IN_PROCESS_SETUP.sub("", text)):
            count += 1
    return count


def _quarantine_gitconfig_text() -> str:
    tree = ast.parse(QUARANTINE_CONFTEST.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "[commit]\n\tgpgsign" in node.value:
            return node.value
    raise AssertionError("quarantine .gitconfig text not found in coordinator_core/conftest.py")


def test_quarantine_gitconfig_pins_gc_and_maintenance_off():
    text = _quarantine_gitconfig_text()
    assert "[gc]\n\tauto = 0\n" in text
    assert "[maintenance]\n\tauto = false\n" in text


def _spawn_kwargs(monkeypatch, argv, **popen_kwargs):
    seen = {}

    def recorder(self, *args, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", recorder)
    monkeypatch.setattr(coordinator_core, "_get_console_window", lambda: 0)
    coordinator_core._hide_child_consoles()
    subprocess.Popen(list(argv), **popen_kwargs)
    return seen


@pytest.mark.skipif(sys.platform != "win32", reason="DETACHED_PROCESS and conhost allocation are Windows-only")
def test_windowless_leaf_git_plumbing_is_detached(monkeypatch):
    kw = _spawn_kwargs(monkeypatch, ["git", "rev-parse", "HEAD"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert kw["creationflags"] & subprocess.DETACHED_PROCESS
    assert not kw["creationflags"] & subprocess.CREATE_NO_WINDOW


@pytest.mark.skipif(sys.platform != "win32", reason="DETACHED_PROCESS and conhost allocation are Windows-only")
def test_windowless_non_leaf_git_stays_no_window(monkeypatch):
    kw = _spawn_kwargs(monkeypatch, ["git", "status"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert kw["creationflags"] & subprocess.CREATE_NO_WINDOW
    assert not kw["creationflags"] & subprocess.DETACHED_PROCESS


def test_git_init_test_file_count_never_exceeds_the_ceiling():
    count = _count_git_init_test_files()
    assert count <= GIT_INIT_TEST_FILE_CEILING, (
        f"{count} tracked test files spawn `git init`, ceiling {GIT_INIT_TEST_FILE_CEILING}: "
        "use coordinator_core.testing.git_setup instead of a new per-test init"
    )
