"""Both live-hub guards attribute a new entry to its real writer, using real processes."""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import conftest as cc_conftest
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.testing import hub_witness

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REPO = Path(__file__).resolve().parents[2]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_PEER = """
import json, os, sys
spec = json.loads(sys.stdin.readline())
os.mkdir(spec["path"])
if spec["stable_pid"]:
    with open(os.path.join(spec["path"], "meta.json"), "w") as fh:
        json.dump({"stable_pid": spec["stable_pid"]}, fh)
print("done", flush=True)
"""


def _start_peer() -> subprocess.Popen:
    """A process without the witness variables, waiting to be told what to create."""
    witness = (hub_witness.FILE_ENV, hub_witness.HUB_ENV, hub_witness.TRACE_ENV)
    env = {k: v for k, v in os.environ.items() if k not in witness}
    return subprocess.Popen(
        [sys.executable, "-c", _PEER],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        creationflags=_NO_WINDOW,
    )


def _peer_creates(peer: subprocess.Popen, path: Path, stable_pid: "str | None" = None) -> None:
    peer.stdin.write(json.dumps({"path": str(path), "stable_pid": stable_pid}) + "\n")
    peer.stdin.flush()
    assert peer.stdout.readline().strip() == "done"
    peer.communicate(timeout=60)


_WRITE = "import os; os.mkdir(os.environ['TARGET'])"
_ENGINE = "import coordinator_core.session_hub_path; " + _WRITE
_PARENT = (
    "import os, subprocess, sys, coordinator_core.session_hub_path; "
    "subprocess.run([sys.executable, '-c', os.environ['CODE']], check=True, "
    "creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))"
)


def _run(args, env) -> None:
    subprocess.run(args, cwd=REPO, env=env, check=True, timeout=120, creationflags=_NO_WINDOW)


def _python(code: str, target: Path, **extra) -> None:
    _run([sys.executable, "-c", code], {**os.environ, "TARGET": str(target), **extra})


def _shell(target: Path) -> None:
    args = ["cmd", "/c", "mkdir", "%TARGET%"] if os.name == "nt" else ["sh", "-c", 'mkdir "$TARGET"']
    _run(args, {**os.environ, "TARGET": str(target)})


def _scrubbed(target: Path) -> None:
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}
    _run([sys.executable, "-c", _WRITE], {**env, "TARGET": str(target)})


def _test_process(target: Path) -> None:
    target.mkdir()


def _engine_child(target: Path) -> None:
    _python(_ENGINE, target)


def _grandchild(target: Path) -> None:
    _python(_PARENT, target, CODE=_ENGINE)


def _no_resolver_child(target: Path) -> None:
    _python(_WRITE, target)


def _spawned(target, *args) -> None:
    child = multiprocessing.get_context("spawn").Process(target=target, args=args)
    child.start()
    child.join(120)
    assert child.exitcode == 0


def _multiprocessing_engine_child(target: Path) -> None:
    _spawned(exec, f"import os, coordinator_core.session_hub_path; os.mkdir({str(target)!r})")


def _multiprocessing_no_resolver_child(target: Path) -> None:
    _spawned(os.mkdir, str(target))


def _test_process_relative(target: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(target.parent)
        os.mkdir(target.name)


def _git_repo(target: Path) -> Path:
    repo = target.parents[2] / f"repo-{target.name}"
    _run(["git", "init", "-q", str(repo)], dict(os.environ))
    return repo


def _git(repo: Path, *args: str, **extra: str) -> None:
    config = ["user.name=w", "user.email=w@w", "commit.gpgsign=false", "core.hooksPath=.git/hooks"]
    options = [word for item in config for word in ("-c", item)]
    _run(["git", "-C", str(repo), *options, *args], {**os.environ, **extra})


def _git_alias_shell(target: Path) -> None:
    alias = 'alias.w=!git version && mkdir "$TARGET"'
    _git(_git_repo(target), "-c", alias, "w", TARGET=str(target))


def _git_hook_shell(target: Path) -> None:
    repo = _git_repo(target)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\nmkdir "$TARGET"\n', encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "m", TARGET=str(target))


_WITNESSED = "written by"
_UNSEEN = "unwitnessed child"

WRITERS = {
    "test-process": (_test_process, _WITNESSED),
    "engine-child": (_engine_child, _WITNESSED),
    "grandchild": (_grandchild, _WITNESSED),
    "scrubbed-env-child": (_scrubbed, _UNSEEN),
    "no-resolver-child": (_no_resolver_child, _UNSEEN),
    "shell-child": (_shell, _UNSEEN),
    "multiprocessing-engine-child": (_multiprocessing_engine_child, _WITNESSED),
    "multiprocessing-no-resolver-child": (_multiprocessing_no_resolver_child, _UNSEEN),
    "test-process-relative": (_test_process_relative, _WITNESSED),
    "git-alias-shell": (_git_alias_shell, _UNSEEN),
    "git-hook-shell": (_git_hook_shell, _UNSEEN),
}


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hub = hub_for_common(tmp_path)
    hub.mkdir()
    (tmp_path / "journal").mkdir()
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    monkeypatch.setenv(hub_witness.HUB_ENV, str(hub))
    monkeypatch.setenv(hub_witness.FILE_ENV, str(tmp_path / "journal" / "main"))
    monkeypatch.setenv(hub_witness.TRACE_ENV, str(tmp_path / "journal" / "main"))
    monkeypatch.setenv("CLAUDE_PID", "20204")
    return hub


def _window():
    gen = cc_conftest._no_new_live_session_hub_entries.__wrapped__()
    next(gen)
    return gen


def _passes(gen) -> None:
    with pytest.raises(StopIteration):
        next(gen)


def _failure(gen) -> str:
    with pytest.raises(AssertionError) as excinfo:
        next(gen)
    return str(excinfo.value)


@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_a_writer_under_the_test_fails_it(hub: Path, writer: str) -> None:
    create, reason = WRITERS[writer]
    gen = _window()
    create(hub / writer)
    message = _failure(gen)
    assert writer in message and reason in message


def test_a_stampless_peer_entry_passes(hub: Path) -> None:
    peer = _start_peer()
    gen = _window()
    _peer_creates(peer, hub / "peer-probe")
    _passes(gen)


def test_a_peer_sessions_dir_is_not_our_leak(hub: Path) -> None:
    peer = _start_peer()
    gen = _window()
    _peer_creates(peer, hub / "c7-cold-fwd-probe", "19100")
    _passes(gen)


def test_witnessed_and_git_children_do_not_claim_a_peer_entry(hub: Path) -> None:
    peer = _start_peer()
    gen = _window()
    _run([sys.executable, "-c", "import coordinator_core.session_hub_path"], dict(os.environ))
    _run(["git", "--version"], dict(os.environ))
    _spawned(exec, "import coordinator_core.session_hub_path")
    _peer_creates(peer, hub / "peer-probe")
    _passes(gen)


def test_a_child_started_from_inside_the_hub_is_unseen(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = _start_peer()
    gen = _window()
    monkeypatch.chdir(hub)
    subprocess.run(["git", "--version"], check=True, timeout=120, creationflags=_NO_WINDOW)
    _peer_creates(peer, hub / "peer-probe")
    assert _UNSEEN in _failure(gen)


def test_a_write_through_the_hubs_resolved_path_is_named(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    link = hub_for_common(tmp_path)
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot create symlinks")
    assert hub_witness._entry_of(real / "probe", str(link)) == "probe"
    assert hub_witness._entry_of(tmp_path / "probe", str(link)) is None


_NESTED = "import os, coordinator_core.conftest; os.mkdir(os.environ['TARGET'])"


@pytest.mark.parametrize(
    "outer",
    [{}, {"PYTEST_XDIST_WORKER": "gw0", "PYTEST_CURRENT_TEST": "t.py::test_outer (call)"}],
    ids=["no-worker", "nested-worker-under-a-test"],
)
def test_a_nested_run_journals_to_the_file_it_inherited(
    hub: Path, tmp_path: Path, outer: "dict[str, str]"
) -> None:
    journal = tmp_path / "inner" / "gw3"
    journal.parent.mkdir()
    dropped = ("PYTEST_XDIST_WORKER", "PYTEST_CURRENT_TEST")
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    env.update(outer)
    env.update({hub_witness.FILE_ENV: str(journal), hub_witness.TRACE_ENV: str(journal)})
    env["TARGET"] = str(hub / "nested-probe")
    _run([sys.executable, "-c", _NESTED], env)
    entries = [r.get("entry") for r in hub_witness.read_journal(str(journal))]
    assert "nested-probe" in entries
    assert [p.name for p in journal.parent.iterdir()] == ["gw3"]


def test_git_running_only_git_does_not_claim_a_peer_entry(hub: Path, tmp_path: Path) -> None:
    peer = _start_peer()
    gen = _window()
    repo = _git_repo(hub / "plumbing")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "m")
    _git(repo, "-c", "alias.s=status", "s", "--short")
    _run(["git", "init", "-q", "--bare", str(tmp_path / "bare.git")], dict(os.environ))
    _git(repo, "push", "-q", str(tmp_path / "bare.git"), "HEAD:refs/heads/x")
    _peer_creates(peer, hub / "peer-probe")
    _passes(gen)


def test_a_git_child_that_cannot_report_its_children_is_unseen(hub: Path) -> None:
    peer = _start_peer()
    gen = _window()
    env = {k: v for k, v in os.environ.items() if k != hub_witness.TRACE_ENV}
    _run(["git", "--version"], env)
    _peer_creates(peer, hub / "peer-probe")
    assert _UNSEEN in _failure(gen)


def test_a_relative_write_outside_the_hub_is_not_claimed(
    hub: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = _start_peer()
    gen = _window()
    monkeypatch.chdir(tmp_path)
    os.mkdir("peer-probe")
    _peer_creates(peer, hub / "peer-probe")
    _passes(gen)


def test_a_foreign_stamp_outranks_an_unseen_child(hub: Path, tmp_path: Path) -> None:
    peer = _start_peer()
    gen = _window()
    _shell(tmp_path / "elsewhere")
    _peer_creates(peer, hub / "peer-probe", "19100")
    _passes(gen)


def test_a_stampless_peer_entry_beside_an_unseen_child_fails(hub: Path, tmp_path: Path) -> None:
    peer = _start_peer()
    gen = _window()
    _shell(tmp_path / "elsewhere")
    _peer_creates(peer, hub / "peer-probe")
    assert _UNSEEN in _failure(gen)


def test_a_child_whose_command_line_names_the_hub_is_unseen(hub: Path) -> None:
    peer = _start_peer()
    gen = _window()
    _run(
        [sys.executable, "-c", "import coordinator_core.session_hub_path", str(hub)],
        dict(os.environ),
    )
    _peer_creates(peer, hub / "peer-probe")
    assert _UNSEEN in _failure(gen)


_ROOT_DRIVER = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("_root_conftest_under_test", "conftest.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
print(json.dumps(m._session_hub_leaks(frozenset(), sys.argv[1])))
"""


def test_the_run_level_guard_agrees_for_the_peer_and_the_witnessed_writers(hub: Path) -> None:
    peer = _start_peer()
    _peer_creates(peer, hub / "peer-probe")
    for name, (create, _) in sorted(WRITERS.items()):
        gen = _window()
        create(hub / name)
        _failure(gen)
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_XDIST_WORKER"}
    proc = subprocess.run(
        [sys.executable, "-c", _ROOT_DRIVER, str(hub)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == sorted(WRITERS)
