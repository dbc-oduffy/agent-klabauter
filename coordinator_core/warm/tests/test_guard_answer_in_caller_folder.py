"""A guard question answered in the server process is judged in its caller's folder, not the server's."""

from __future__ import annotations

import ast
import json
import subprocess
import threading
from pathlib import Path

import pytest

from coordinator_core import request_cwd
from coordinator_core.testing import git_setup
from coordinator_core.warm import server
from coordinator_core.win_portability import no_console_creationflags

_WAIT_SECS = 60.0


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    git_setup.run(["git", *identity, *args], cwd=repo, check=True, capture_output=True, **no_console_creationflags())


def _repo(root: Path, *, dirty: bool) -> Path:
    root.mkdir()
    _git(root, "init", "-q")
    for text in ("one", "two"):
        (root / "kept.md").write_text(text, encoding="utf-8")
        _git(root, "add", "kept.md")
        _git(root, "commit", "-q", "--no-verify", "-m", text)
    if dirty:
        (root / "kept.md").write_text("not committed", encoding="utf-8")
    return root


def _ask(cwd: Path, command: str, *, in_payload: bool) -> str:
    event = {"hook_event_name": "PreToolUse", "session_id": "s-cwd", "tool_name": "Bash", "tool_input": {"command": command}}
    if in_payload:
        event["cwd"] = str(cwd)
    params = {"argv": ["hooks.dispatch_event"], "entrypoint": "hook-run", "stdin": json.dumps(event), "cwd": str(cwd)}
    ctx = server._ServerContext.__new__(server._ServerContext)
    reply = ctx._answer_question_here({"jsonrpc": "2.0", "id": 1, "method": "invoke.from_argv", "params": params}, None, None)
    assert "error" not in reply, reply
    out = json.loads(reply["result"]["stdout"] or "{}")
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision") or "none"


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.parametrize("in_payload", [True, False], ids=["event-names-folder", "only-frame-names-folder"])
@pytest.mark.parametrize("command", ["git reset --hard HEAD~1", "git clean -fd", "rm -rf state"])
def test_two_questions_at_once_are_each_judged_in_their_own_repo(tmp_path, monkeypatch, command, in_payload) -> None:
    dirty, clean = _repo(tmp_path / "dirty", dirty=True), _repo(tmp_path / "clean", dirty=False)
    (dirty / "state").mkdir()
    (dirty / "state" / "loose.md").write_text("not committed", encoding="utf-8")
    third = tmp_path / "third"
    third.mkdir()

    alone = {}
    for repo in (dirty, clean):
        monkeypatch.chdir(repo)
        alone[repo] = _ask(repo, command, in_payload=in_payload)

    monkeypatch.chdir(third)
    got: dict = {dirty: [], clean: []}
    gate = threading.Barrier(8)

    def _one(repo: Path) -> None:
        gate.wait(_WAIT_SECS)
        got[repo].append(_ask(repo, command, in_payload=in_payload))

    threads = [threading.Thread(target=_one, args=(repo,)) for repo in (dirty, clean) * 4]
    for t in threads:
        t.start()
    for t in threads:
        t.join(_WAIT_SECS)
    assert alone[dirty] == "deny"
    assert alone[clean] == ("deny" if command.endswith("~1") else "none")
    assert got == {dirty: [alone[dirty]] * 4, clean: [alone[clean]] * 4}


def test_the_folder_is_bound_for_one_call_only(tmp_path) -> None:
    before = request_cwd.current()
    with request_cwd.bind(str(tmp_path)):
        assert request_cwd.current() == str(tmp_path)
        assert request_cwd.or_bound(None) == str(tmp_path)
        assert request_cwd.or_bound("sub") == str(tmp_path / "sub")
    assert request_cwd.current() == before
    assert request_cwd.or_bound(None) is None


_CORE = Path(server.__file__).resolve().parents[1]
#: Run by git or a console in the caller's own folder, never by the engine.
_OWN_PROCESS = {
    "hooks/commit_resolution.py", "hooks/guard_doctrine_surface_ratio_precommit.py",
    "hooks/guard_phantom_staged_deletion_precommit.py", "hooks/session_start_repair_prepare_commit_msg_hook.py",
}

#: Their programs are fixed probes of the box, not of the caller's repo.
_BOX_PROBES = {"bash_guards/_alternative_liveness.py", "bash_guards/_dialect.py"}


def _process_folder_uses(source: str, *, programs: bool = True) -> list:
    """Lines in functions that read the process's folder or, with `programs`, start one in a folder not bound to the call."""
    found = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for call in (n for n in ast.walk(function) if isinstance(n, ast.Call)):
            name = ast.unparse(call.func)
            if name in ("os.getcwd", "Path.cwd", "pathlib.Path.cwd", "os.chdir"):
                found.append((call.lineno, name))
            elif programs and name in ("subprocess.run", "subprocess.Popen", "subprocess.check_output"):
                cwd = next((ast.unparse(k.value) for k in call.keywords if k.arg == "cwd"), "")
                if "request_cwd." not in cwd and "'-C'" not in ast.unparse(call):
                    found.append((call.lineno, f"{name}(cwd={cwd or 'missing'})"))
    return sorted(set(found))


def test_the_check_sees_each_way_around_the_bound_folder() -> None:
    source = "def f(cwd):\n    os.getcwd()\n    subprocess.run(['git', 'status'], cwd=cwd)\n    subprocess.run(['git', '-C', cwd])\n"
    assert [line for line, _what in _process_folder_uses(source)] == [2, 3]


def test_guard_code_never_reads_the_process_folder() -> None:
    seams = [_CORE / "git" / name for name in ("run.py", "divergence.py", "repo_root.py")]
    found = {}
    for path in [*(_CORE / "bash_guards").glob("*.py"), *(_CORE / "hooks").rglob("*.py"), *seams]:
        name = path.relative_to(_CORE).as_posix()
        if "/tests/" in name or path.name.startswith("test_") or name in _OWN_PROCESS:
            continue
        programs = not name.startswith("hooks/") and name not in _BOX_PROBES  # hooks start theirs at session events
        uses = _process_folder_uses(path.read_text(encoding="utf-8"), programs=programs)
        if uses:
            found[name] = uses
    assert not found, found
