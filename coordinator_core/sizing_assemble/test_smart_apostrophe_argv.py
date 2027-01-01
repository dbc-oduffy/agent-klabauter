"""The sizing scout's composed command, run unmodified in real pwsh and sh, delivers an exit criterion to sizing-assemble intact."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_engine_assemble import _FULL, _compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_engine_assemble import _SMART as _REPORTED
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_PREFIX = "tests covering touched files pass"
_CRITERIA = {
    "reported-smart": _REPORTED,
    "straight": f"{_PREFIX} for example-operator's choice.",
    "odd-smart": f"{_PREFIX} for the PM\u2019s choice.",
}
_COMMAND_LINES = ("  const _q = ", "  const _qps = ", "  const _psWord = ", "  const _reassembleCmdOf = ")
_REPO = Path(__file__).resolve().parents[2]
_DRIVER = "import sys\nsys.path.insert(0, {root!r})\nfrom coordinator_core.sizing_assemble import main\nsys.exit(main(sys.argv[1:]))\n"
_PWSH = shutil.which("pwsh")
_SH = shutil.which("sh")


@pytest.fixture(autouse=True)
def _readable_script(monkeypatch: pytest.MonkeyPatch) -> None:
    """The composed script is read by line, so it is kept unhoisted and unminified."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit, prompt_fragments

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


def _commands(fields: dict, path: Path, tmp_path: Path) -> tuple[str, str]:
    """The (Bash, PowerShell) command the composed script builds for `fields`, taken from its own `_reassembleCmdOf` run under node."""
    if not shutil.which("node"):
        pytest.skip("node not installed")
    lines = _compose().splitlines()
    decls = [next(line for line in lines if line.startswith(head)) for head in _COMMAND_LINES]
    prog = (
        "const _runId = 'run-1';\n"
        "const _deliverable_js = null;\n"
        + "\n".join(decls)
        + f"\nconst _f = {json.dumps(fields)}; const _p = {json.dumps(path.as_posix())};\n"
        "console.log(JSON.stringify({ bash: _reassembleCmdOf(_f, _p), ps: _reassembleCmdOf(_f, _p, _qps, _psWord) }));\n"
    )
    js = tmp_path / "cmd.js"
    js.write_text(prog, encoding="utf-8")
    out = subprocess.run(
        ["node", str(js)], capture_output=True, text=True, encoding="utf-8", check=True, creationflags=_NO_WINDOW
    ).stdout
    both = json.loads(out.strip().splitlines()[-1])
    return both["bash"], both["ps"]


def _home(tmp_path: Path) -> Path:
    """A settings home whose bin/sizing-assemble hands its arguments to `sizing_assemble.main` under this interpreter, with the home variable unset.

    The repo's coordinator/bin/sizing-assemble.py is not the target: its `_floor_gate` imports a name `entry_point_shim` lacks.
    """
    home = tmp_path / "settings-home"
    (home / "bin").mkdir(parents=True)
    driver = home / "driver.py"
    driver.write_text(_DRIVER.format(root=str(_REPO)), encoding="utf-8")
    if sys.platform == "win32":
        (home / "bin" / "sizing-assemble.ps1").write_text(
            "Remove-Item Env:COORDINATOR_SETTINGS_HOME -ErrorAction SilentlyContinue\n"
            f"& '{sys.executable}' '{driver}' @args\n"
            "exit $LASTEXITCODE\n",
            encoding="utf-8",
        )
    else:
        stub = home / "bin" / "sizing-assemble"
        stub.write_text(
            f'#!/bin/sh\nunset COORDINATOR_SETTINGS_HOME\nexec "{sys.executable}" "{driver}" "$@"\n',
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return home


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_repo_from_template(repo)
    return repo


def _run(argv: list[str], repo: Path, home: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home), "PYTHONIOENCODING": "utf-8"}
    env.pop("COORDINATOR_SESSION_ID", None)
    return subprocess.run(
        argv, cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120, creationflags=_NO_WINDOW
    )


def _write_and_check(shell: str, criterion: str, tmp_path: Path) -> None:
    repo, home = _repo(tmp_path), _home(tmp_path)
    path = repo / "state" / "sizings" / "2026-12" / "2026-12-20-apostrophe.yaml"
    path.parent.mkdir(parents=True)
    fields = {**_FULL, "exit_criterion": criterion}
    bash, ps = _commands(fields, path, tmp_path)
    argv = ["sh", "-c", bash] if shell == "sh" else [_PWSH, "-NoProfile", "-Command", ps]
    proc = _run(argv, repo, home)
    assert proc.returncode == 0, f"{shell} command: {bash if shell == 'sh' else ps}\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    statement = doc["exit_criterion"]["statement"]
    assert statement.startswith(criterion.rstrip("."))
    tail = statement[len(criterion.rstrip(".")) :]
    assert tail in ("", ".") or tail.startswith("; "), f"the engine appended more than a clause to the criterion: {tail!r}"


@pytest.mark.skipif(_PWSH is None, reason="pwsh not on PATH")
@pytest.mark.parametrize("label", sorted(_CRITERIA))
def test_the_composed_powershell_command_delivers_the_criterion_intact(label: str, tmp_path: Path) -> None:
    _write_and_check("pwsh", _CRITERIA[label], tmp_path)


@pytest.mark.skipif(_SH is None or sys.platform == "win32", reason="the POSIX form runs in sh, not on Windows")
@pytest.mark.parametrize("label", sorted(_CRITERIA))
def test_the_composed_posix_command_delivers_the_criterion_intact(label: str, tmp_path: Path) -> None:
    _write_and_check("sh", _CRITERIA[label], tmp_path)


def _undoubled_odd_count(tmp_path: Path, how: str) -> subprocess.CompletedProcess:
    repo, home = _repo(tmp_path), _home(tmp_path)
    source = f"& '{home / 'bin' / 'sizing-assemble'}' --exit-criterion '{_CRITERIA['odd-smart']}' --json\n"
    if how == "file":
        script = tmp_path / "undoubled.ps1"
        script.write_text(source, encoding="utf-8-sig")
        return _run([_PWSH, "-NoProfile", "-File", str(script)], repo, home)
    return _run([_PWSH, "-NoProfile", "-Command", source], repo, home)


@pytest.mark.skipif(_PWSH is None, reason="pwsh not on PATH")
def test_an_undoubled_odd_count_phrase_run_as_a_file_fails_with_the_terminator_text_the_recovery_clause_matches(tmp_path: Path) -> None:
    proc = _undoubled_odd_count(tmp_path, "file")
    assert proc.returncode != 0
    assert "string is missing the terminator" in proc.stdout + "\n" + proc.stderr


@pytest.mark.skipif(_PWSH is None, reason="pwsh not on PATH")
def test_an_undoubled_odd_count_phrase_run_as_a_command_fails_blank_or_with_the_terminator_text(tmp_path: Path) -> None:
    proc = _undoubled_odd_count(tmp_path, "command")
    assert proc.returncode != 0
    seen = proc.stdout + "\n" + proc.stderr
    assert seen.strip() == "" or "string is missing the terminator" in seen
