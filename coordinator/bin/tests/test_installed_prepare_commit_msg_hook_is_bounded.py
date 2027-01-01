"""A real `git commit` through the installed prepare-commit-msg hook stays bounded when the hook stalls or fails."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REPO = Path(__file__).resolve().parents[3]
_BIN = _REPO / "coordinator" / "bin"
_INSTALLER = _BIN / "coordinator-ensure-prepare-commit-msg-hook.py"
_SID = "11111111-2222-4333-8444-555555555555"
_SPAWN_LIMIT_SECS = 90
_COMMIT_LIMIT_SECS = 40
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SCRUBBED_PREFIXES = ("GIT_", "COORDINATOR_", "CLAUDE", "CODEX_", "XDG_", "MACHINE_LOCAL")


def _kill_tree(proc: "subprocess.Popen") -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            creationflags=_NO_WINDOW,
        )
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _run(argv: list, cwd: Path, env: dict) -> "subprocess.CompletedProcess":
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=os.name != "nt",
        creationflags=_NO_WINDOW,
    )
    try:
        out, err = proc.communicate(timeout=_SPAWN_LIMIT_SECS)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        proc.communicate()
        pytest.fail(f"{argv} still running after {_SPAWN_LIMIT_SECS}s")
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _git(repo: "_Box", *args: str) -> str:
    done = _run(["git", *args], repo.repo, repo.env)
    assert done.returncode == 0, done.stderr
    return done.stdout


class _Box:
    """A throwaway repo with its own home and settings home, and the hook installed in it."""

    def __init__(self, root: Path) -> None:
        self.repo = root / "repo"
        home = root / "home"
        self.settings = root / "settings"
        for directory in (self.repo, home, self.settings / "machine-local"):
            directory.mkdir(parents=True)
        (self.settings / "machine-local" / ".coordinator-content-root").write_text(
            str(_REPO), encoding="utf-8"
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith(_SCRUBBED_PREFIXES)}
        env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            CLAUDE_HOME=str(home),
            COORDINATOR_SETTINGS_HOME=str(self.settings),
            COORDINATOR_SESSION_ID=_SID,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.invalid",
            PATH=os.pathsep.join([os.path.dirname(sys.executable), env.get("PATH", "")]),
        )
        self.env = env
        _git(self, "init", "-q")
        done = _run([sys.executable, str(_INSTALLER)], self.repo, env)
        assert done.returncode == 0, done.stderr
        hook = (self.repo / ".git" / "hooks" / "prepare-commit-msg").read_text(encoding="utf-8")
        assert _BIN.as_posix() in hook.replace("\\", "/"), "installed hook does not run this tree"

    def stage(self, name: str, text: str) -> None:
        (self.repo / name).write_text(text, encoding="utf-8")
        _git(self, "add", "--", name)

    def commit(self, *args: str) -> "subprocess.CompletedProcess":
        return _run(["git", "commit", "-m", "subject", *args], self.repo, self.env)

    def message(self) -> str:
        return _git(self, "log", "-1", "--format=%B")


def _artifact(deliverable_id: str) -> str:
    return f"---\ndeliverable_id: {deliverable_id}\n---\nbody\n"


@pytest.fixture
def box(tmp_path: Path) -> _Box:
    if not shutil.which("git") or not shutil.which("sh"):
        pytest.skip("git and sh are required")
    return _Box(tmp_path)


@pytest.mark.deliberate_wall_clock(reason="the hook reads a pipe that nobody writes; its limit must let the commit go")
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are POSIX only")
def test_commit_completes_when_a_staged_artifact_stalls_the_hook(box: _Box) -> None:
    box.stage("plan.md", _artifact("dlv-stall"))
    (box.repo / "plan.md").unlink()
    os.mkfifo(box.repo / "plan.md")

    started = time.monotonic()
    done = box.commit()
    elapsed = time.monotonic() - started

    assert done.returncode == 0, done.stderr
    assert elapsed < _COMMIT_LIMIT_SECS
    assert "did not finish in time" in done.stderr, "the stall never reached the hook"
    assert "Deliverable-Id:" not in box.message()


@pytest.mark.skipif(os.name == "nt", reason="the forwarder is a POSIX executable")
def test_commit_completes_when_the_forwarder_fails(box: _Box) -> None:
    forwarder = box.settings / "bin" / "coordinator-prepare-commit-msg"
    forwarder.parent.mkdir(parents=True)
    # No shebang: the hook's native probe runs it directly, as it would a door binary.
    forwarder.write_text("exit 7\n", encoding="utf-8")
    forwarder.chmod(0o755)
    box.stage("a.txt", "a\n")

    done = box.commit()

    assert done.returncode == 0, done.stderr
    assert "coordinator-prepare-commit-msg forwarder exited 7" in done.stderr
    assert f"Session-Id: {_SID}" in box.message()


def test_pathspec_commit_resolves_its_deliverable_from_the_committed_path_only(box: _Box) -> None:
    box.stage("one.md", _artifact("dlv-one"))
    box.stage("two.md", _artifact("dlv-two"))

    done = box.commit("--", "one.md")

    assert done.returncode == 0, done.stderr
    message = box.message()
    assert "Deliverable-Id: dlv-one" in message
    assert "dlv-two" not in message
    assert _git(box, "diff", "--cached", "--name-only").split() == ["two.md"]


def test_commit_without_a_session_id_is_still_refused_inside_claude_code(box: _Box) -> None:
    box.stage("a.txt", "a\n")
    del box.env["COORDINATOR_SESSION_ID"]
    box.env["CLAUDECODE"] = "1"

    done = box.commit()

    assert done.returncode != 0
    assert "refused: no session id" in done.stderr
    assert _run(["git", "rev-parse", "--verify", "-q", "HEAD"], box.repo, box.env).returncode != 0
