
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Generator
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return git_setup.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=GIT_ENV,
        timeout=15,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # popup-safe-env-suppressed
    )


def init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, "init")
    run_git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    run_git(repo, "add", "README.md")
    run_git(repo, "commit", "-m", "init")


def isolated_svc_root_impl(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Shared implementation for the _isolated_svc_root autouse fixture.

    Sets COORDINATOR_SVC_ROOT to a short per-test tmpdir so every test that exercises
    global_sentinel_dir() or global_socket_path() (directly or via SingletonLock /
    ServiceContext) targets an isolated path rather than the machine-global
    /tmp/coordinator-svc-<uid>/... path. Prevents full-suite global-singleton contention.

    Path is intentionally short (prefix ccsvc- under /tmp) to stay within the macOS
    AF_UNIX sun_path limit of 103 usable bytes:
        /tmp/ccsvc-XXXXXXXX/coordinator.sock  →  ~34 chars, always < 103.

    Teardown removes the tmp dir (ignore_errors=True — subprocess may still be writing).

    Negative-spec:
      - Do NOT use pytest's tmp_path here — it produces deep paths under
        /tmp/pytest-<N>/test_<name>/<N>/ that may approach or exceed 103 bytes.
    """
    # os.name guard: on Windows "/tmp" resolves to <drive>:\tmp, a drive-root write.
    _short_base = "/tmp" if os.name != "nt" and os.path.isdir("/tmp") else tempfile.gettempdir()
    tmpdir = tempfile.mkdtemp(prefix="ccsvc-", dir=_short_base)
    monkeypatch.setenv("COORDINATOR_SVC_ROOT", tmpdir)
    yield
    shutil.rmtree(tmpdir, ignore_errors=True)
