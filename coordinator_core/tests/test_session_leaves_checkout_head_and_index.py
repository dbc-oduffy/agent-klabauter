"""The repo-root conftest fails a pytest session that moved HEAD or the index of its rootdir checkout.

A same-branch fast-forward that changes no tested file is reported and passes.

Each case runs a real child pytest session inside a throwaway git repo whose conftest
re-exports the root conftest's session hooks, so the guard is driven through its
production hooks rather than a hand-built stand-in.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

from coordinator_core.testing import spawn_depth

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

ROOT_CONFTEST = Path(__file__).resolve().parents[2] / "conftest.py"

_CONFTEST = '''
import importlib.util
spec = importlib.util.spec_from_file_location("root_conftest_under_test", {root!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
pytest_sessionstart = mod.pytest_sessionstart
pytest_sessionfinish = mod.pytest_sessionfinish
_attribute_checkout_move = mod._attribute_checkout_move
'''


@pytest.fixture(autouse=True)
def _guard_opt_out_unset(monkeypatch):
    monkeypatch.delenv("COORDINATOR_ALLOW_CHECKOUT_MOVE", raising=False)


_COMMITTING_TEST = '''
import subprocess

def test_moves_head():
    subprocess.run(["git", "commit", "--allow-empty", "-m", "leak"], check=True)
'''

_STAGING_TEST = '''
import subprocess

def test_moves_index():
    open("leak.txt", "w").write("x")
    subprocess.run(["git", "add", "leak.txt"], check=True)
'''

_CLEAN_TEST = '''
def test_noop():
    assert True
'''


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _session(tmp_path: Path, test_body: str, *, init_git: bool = True):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "conftest.py").write_text(_CONFTEST.format(root=str(ROOT_CONFTEST)), encoding="utf-8")
    (repo / "test_case.py").write_text(test_body, encoding="utf-8")
    if init_git:
        _git(repo, "init", "-q")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(repo), str(repo)],
        cwd=repo, capture_output=True, text=True, timeout=300,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_clean_session_passes(tmp_path):
    proc = _session(tmp_path, _CLEAN_TEST)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[checkout-guard]" not in proc.stderr


def test_session_that_commits_fails_naming_head(tmp_path):
    proc = _session(tmp_path, _COMMITTING_TEST)
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "[checkout-guard]" in proc.stderr and "HEAD " in proc.stderr


def test_session_that_stages_fails_naming_index(tmp_path):
    proc = _session(tmp_path, _STAGING_TEST)
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "[checkout-guard]" in proc.stderr and "index " in proc.stderr
    assert "HEAD " not in proc.stderr.split("[checkout-guard]", 1)[1]


_TWO_TESTS = '''
import subprocess

def test_innocent():
    assert True

def test_the_leaker():
    subprocess.run(["git", "commit", "--allow-empty", "-m", "leak"], check=True)

def test_also_innocent():
    assert True
'''


def test_the_moving_test_is_named_and_innocent_ones_are_not(tmp_path):
    proc = _session(tmp_path, _TWO_TESTS)
    assert proc.returncode != 0, proc.stdout + proc.stderr
    out = proc.stdout + proc.stderr
    assert "test_case.py::test_the_leaker" in out.split("suspect", 1)[0].rsplit("[checkout-guard]", 1)[-1]
    assert "test_case.py::test_innocent " not in out and "test_case.py::test_also_innocent " not in out


def test_clean_session_names_no_suspect(tmp_path):
    proc = _session(tmp_path, _TWO_TESTS.replace('"commit", "--allow-empty", "-m", "leak"', '"status"'))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "suspect" not in proc.stdout + proc.stderr


def test_non_git_rootdir_skips_cleanly(tmp_path):
    proc = _session(tmp_path, _CLEAN_TEST, init_git=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[checkout-guard] skipped" in proc.stderr
    assert "moved the checkout" not in proc.stderr


def _peer_move_test(*git_steps: list[str]) -> str:
    steps = "\n".join(f"    subprocess.run({s!r}, check=True)" for s in git_steps)
    return f"import subprocess\n\ndef test_peer_move():\n{steps}\n"


_PEER_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
}


@pytest.fixture
def peer_identity(monkeypatch):
    for key, value in _PEER_ENV.items():
        monkeypatch.setenv(key, value)


def test_same_branch_fast_forward_touching_no_tested_path_passes(tmp_path, peer_identity):
    body = (
        "import subprocess\n\ndef test_peer_move():\n"
        "    open('peer.txt', 'w').write('x')\n"
        "    subprocess.run(['git', 'add', 'peer.txt'], check=True)\n"
        "    subprocess.run(['git', 'commit', '-q', '-m', 'peer'], check=True)\n"
    )
    proc = _session(tmp_path, body)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "fast-forwarded" in proc.stderr and "advisory only" in proc.stderr
    assert "moved the checkout" not in proc.stderr


def test_fast_forward_touching_a_tested_path_still_fails(tmp_path, peer_identity):
    body = (
        "import subprocess\n\ndef test_peer_move():\n"
        "    open('test_case.py', 'a').write('# touched\\n')\n"
        "    subprocess.run(['git', 'commit', '-q', '-am', 'peer'], check=True)\n"
    )
    proc = _session(tmp_path, body)
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "changed tested file(s): test_case.py" in proc.stderr


def test_branch_switch_with_a_new_commit_still_fails(tmp_path, peer_identity):
    body = (
        "import subprocess\n\ndef test_peer_move():\n"
        "    subprocess.run(['git', 'switch', '-q', '-c', 'other'], check=True)\n"
        "    open('peer.txt', 'w').write('x')\n"
        "    subprocess.run(['git', 'add', 'peer.txt'], check=True)\n"
        "    subprocess.run(['git', 'commit', '-q', '-m', 'peer'], check=True)\n"
    )
    proc = _session(tmp_path, body)
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "moved the checkout" in proc.stderr


def test_non_ancestor_head_move_still_fails(tmp_path, peer_identity):
    body = _peer_move_test(["git", "commit", "-q", "--amend", "-m", "rewritten"])
    proc = _session(tmp_path, body)
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "moved the checkout" in proc.stderr


def _xdist_session(tmp_path: Path, changed: str):
    """Run `pytest -n 2 suite` in a throwaway repo where one test lands a same-branch commit changing `changed`."""
    repo = tmp_path / "repo"
    suite = repo / "suite"
    suite.mkdir(parents=True)
    files = {
        "conftest.py": _CONFTEST.format(root=str(ROOT_CONFTEST)),
        "suite/conftest.py": "import via_conftest\n",
        "suite/via_conftest.py": "VALUE = 1\n",
        "suite/helper.py": "from deep import VALUE\n",
        "suite/deep.py": "VALUE = 1\n",
        "suite/by_path.py": "VALUE = 1\n",
        "suite/test_loader.py": (
            "import importlib.util\nfrom pathlib import Path\n\ndef test_load():\n"
            "    spec = importlib.util.spec_from_file_location('loaded', Path(__file__).parent / 'by_path.py')\n"
            "    spec.loader.exec_module(importlib.util.module_from_spec(spec))\n"
        ),
        "suite/unused.py": "VALUE = 1\n",
        "suite/test_other.py": "import helper\n\ndef test_other():\n    assert helper.VALUE == 1\n",
        "suite/test_peer.py": (
            "import subprocess\n\ndef test_peer_move():\n"
            f"    open({changed!r}, 'a').write('# peer\\n')\n"
            f"    subprocess.run(['git', 'commit', '-q', '-m', 'peer', '--', {changed!r}], check=True)\n"
        ),
        "wip.txt": "base\n",
    }
    for rel, text in files.items():
        (repo / rel).write_bytes(text.encode("utf-8"))
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    old = _head(repo)
    wip = b"another run's uncommitted edit\n"
    (repo / "wip.txt").write_bytes(wip)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n", "2", "-p", "no:cacheprovider", "--rootdir", str(repo), str(suite)],
        cwd=repo, capture_output=True, text=True, timeout=300,
        # xdist workers would otherwise count the PYTEST_CURRENT_TEST hop a second time and be refused.
        env=spawn_depth.child_env(os.environ),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    new = _head(repo)
    assert old != new, proc.stdout + proc.stderr
    assert (repo / "wip.txt").read_bytes() == wip
    return proc, old[:10], new[:10]


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def test_xdist_commit_to_a_file_neither_run_nor_imported_passes_and_reports_head(tmp_path, peer_identity):
    proc, old, new = _xdist_session(tmp_path, "suite/unused.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    line = next(ln for ln in proc.stderr.splitlines() if ln.startswith("[checkout-guard]"))
    assert old in line and new in line
    assert "files the session ran are unknown" not in proc.stderr


@pytest.mark.parametrize("changed", [
    "suite/test_other.py", "suite/helper.py", "suite/deep.py", "suite/by_path.py", "suite/via_conftest.py",
], ids=["ran", "imported", "transitive", "path-loaded", "conftest-imported"])
def test_xdist_commit_to_a_tested_file_fails_naming_head_and_file(tmp_path, peer_identity, changed):
    proc, old, new = _xdist_session(tmp_path, changed)
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "3 passed" in proc.stdout, proc.stdout + proc.stderr
    for line in (
        next(ln for ln in proc.stderr.splitlines() if ln.startswith("[checkout-guard]")),
        next(ln for ln in proc.stderr.splitlines() if ln.startswith("[forced-exit]")),
    ):
        assert old in line and new in line and changed in line
    assert "test failed" not in proc.stderr and "committed" not in proc.stderr


def test_fast_forward_with_a_staged_entry_on_an_untested_path_passes(tmp_path, peer_identity):
    body = (
        "import subprocess\n\ndef test_peer_move():\n"
        "    open('peer.txt', 'w').write('x')\n"
        "    subprocess.run(['git', 'add', 'peer.txt'], check=True)\n"
        "    subprocess.run(['git', 'commit', '-q', '-m', 'peer'], check=True)\n"
        "    open('leak.txt', 'w').write('x')\n"
        "    subprocess.run(['git', 'add', 'leak.txt'], check=True)\n"
    )
    proc = _session(tmp_path, body)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "advisory only" in proc.stderr


def test_opt_out_keeps_the_move_advisory_only(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_ALLOW_CHECKOUT_MOVE", "1")
    proc = _session(tmp_path, _COMMITTING_TEST)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "advisory only" in proc.stderr
