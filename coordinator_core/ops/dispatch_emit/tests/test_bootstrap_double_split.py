"""Regression: every emitted engine bootstrap command survives one extra shell re-split.

A Codex worker runs a command through `bash -lc`, and may run it through a second split
(`shlex.split` then space-join), which strips quotes a bootstrap carried inside a `-c` literal.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import worker_preamble

ENGINE_ROOT = Path(worker_preamble.__file__).resolve().parents[3]
RUNNER = ENGINE_ROOT / "coordinator_core" / "run_engine_module.py"
BASH = shutil.which("bash")
PWSH = shutil.which("pwsh")

needs_bash = pytest.mark.skipif(BASH is None or os.name == "nt", reason="no POSIX bash on this host")


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "COORDINATOR_ENGINE_ROOT")}
    env["COORDINATOR_SETTINGS_HOME"] = str(tmp_path / "settings")
    env.update(extra)
    return env


def _run_posix(cmd: str, env: dict[str, str], cwd: Path, *, double: bool) -> subprocess.CompletedProcess:
    line = " ".join(shlex.split(cmd)) if double else cmd
    return subprocess.run([BASH, "-lc", line], env=env, cwd=cwd, capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _ps_tokens(command: str) -> list[str]:
    """Tokenize a PowerShell command line of single-quoted and bare words, dropping a leading `& `."""
    tokens: list[str] = []
    cur, started, quoted, i = "", False, False, 0
    while i < len(command):
        ch = command[i]
        if quoted:
            if ch == "'" and command[i + 1 : i + 2] == "'":
                cur += "'"
                i += 1
            elif ch == "'":
                quoted = False
            else:
                cur += ch
        elif ch == "'":
            quoted, started = True, True
        elif ch.isspace():
            if started:
                tokens.append(cur)
            cur, started = "", False
        else:
            cur, started = cur + ch, True
        i += 1
    if started:
        tokens.append(cur)
    return tokens[1:] if tokens and tokens[0] == "&" else tokens


def _ps_requote(tokens: list[str]) -> str:
    return "& " + " ".join("'" + t.replace("'", "''") + "'" for t in tokens)


def _fake_engine(tmp_path: Path, name: str = "engine") -> Path:
    root = tmp_path / name
    package = root / "coordinator_core"
    (package / "install").mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "install" / "__init__.py").touch()
    (package / "install" / "engine_interpreter.py").write_text(
        "from pathlib import Path\n"
        "def engine_site_dir(home): return Path(home) / 'engine-site'\n"
        "def stamp(home): return (0, 0)\n"
    )
    (package / "run_engine_module.py").write_text(RUNNER.read_text())
    (package / "probe_env.py").write_text(
        "import os\n"
        "print('probe', __name__, os.environ['PYTHONPATH'], os.environ['COORDINATOR_ENGINE_ROOT'])\n"
    )
    return root


def _bind(monkeypatch, root: Path, tmp_path: Path, *, nt: bool = False) -> str:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(worker_preamble, "_engine_command_runtime", lambda: (sys.executable, root))
    if nt:
        monkeypatch.setattr(worker_preamble, "os", types.SimpleNamespace(name="nt", environ=os.environ))
    return worker_preamble.bind_engine_commands("python -m coordinator_core.probe_env")


@needs_bash
@pytest.mark.parametrize("double", (False, True), ids=("single_split", "codex_double_split"))
def test_bind_engine_commands_survives_the_split_and_the_child_sees_the_engine_env(tmp_path, monkeypatch, double):
    root = _fake_engine(tmp_path)
    cmd = _bind(monkeypatch, root, tmp_path)
    assert "run_engine_module.py" in cmd and " -c " not in cmd and "NameError" not in cmd
    result = _run_posix(cmd, _env(tmp_path), tmp_path, double=double)
    assert result.returncode == 0, result.stderr
    assert "NameError" not in result.stderr
    assert result.stdout.split() == ["probe", "__main__", str(root), str(root)]


@needs_bash
def test_bind_engine_commands_with_a_space_in_the_root_works_once_and_breaks_on_a_double_split(tmp_path, monkeypatch):
    root = _fake_engine(tmp_path, "engine with space")
    cmd = _bind(monkeypatch, root, tmp_path)
    once = _run_posix(cmd, _env(tmp_path), tmp_path, double=False)
    assert once.returncode == 0, once.stderr
    assert once.stdout.split(maxsplit=2)[:2] == ["probe", "__main__"]
    twice = _run_posix(cmd, _env(tmp_path), tmp_path, double=True)
    assert twice.returncode != 0, "a whitespace root is a documented residual of the double split"


@needs_bash
def test_the_script_path_form_with_root_dash_resolves_from_the_environment(tmp_path):
    root = _fake_engine(tmp_path)
    cmd = shlex.join([sys.executable, str(root / "coordinator_core/run_engine_module.py"), "-", "coordinator_core.probe_env"])
    for double in (False, True):
        result = _run_posix(cmd, _env(tmp_path, COORDINATOR_ENGINE_ROOT=str(root)), tmp_path, double=double)
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["probe", "__main__", str(root), str(root)]


@needs_bash
def test_the_script_path_form_with_root_dash_refuses_by_name_when_no_root_resolves(tmp_path):
    probe = subprocess.run(
        [sys.executable, "-c", "import importlib.util as u,sys;sys.exit(0 if u.find_spec('coordinator_core') else 1)"],
        cwd=tmp_path, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if probe.returncode == 0:
        pytest.skip("coordinator_core is importable from this interpreter, so no root needs resolving")
    root = _fake_engine(tmp_path)
    cmd = shlex.join([sys.executable, str(root / "coordinator_core/run_engine_module.py"), "-", "coordinator_core.probe_env"])
    env = _env(tmp_path, PATH=str(tmp_path / "empty"))
    result = _run_posix(cmd, env, tmp_path, double=False)
    assert result.returncode != 0
    assert "engine root unresolved for coordinator_core.probe_env" in result.stderr


@pytest.mark.parametrize("nt", (True,), ids=("powershell_form",))
def test_bind_engine_commands_powershell_form_tokenizes_to_the_same_argv_after_a_second_pass(tmp_path, monkeypatch, nt):
    root = _fake_engine(tmp_path)
    cmd = _bind(monkeypatch, root, tmp_path, nt=nt)
    argv = _ps_tokens(cmd)
    assert argv[:1] == [sys.executable] and argv[1].endswith("run_engine_module.py")
    assert "-c" not in argv
    assert _ps_tokens(" ".join(argv)) == argv
    assert _ps_tokens(_ps_requote(argv)) == argv
    result = subprocess.run(argv, env=_env(tmp_path), cwd=tmp_path, capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["probe", "__main__", str(root), str(root)]
    if PWSH is None:
        return
    for line in (cmd, " ".join(argv)):
        ps = subprocess.run([PWSH, "-NoProfile", "-Command", line], env=_env(tmp_path), cwd=tmp_path,
                            capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert ps.returncode == 0, ps.stderr
        assert ps.stdout.split() == ["probe", "__main__", str(root), str(root)]


def _engine_module_cmd(shell: str | None, portable: bool, repo: Path) -> str:
    from coordinator_core.ops.dispatch_emit.engine_command import engine_module_command

    return engine_module_command(
        "coordinator_core.workflow_watch.mailbox_line", str(repo), "--help", portable=portable, shell=shell
    )


@needs_bash
@pytest.mark.parametrize("double", (False, True), ids=("single_split", "codex_double_split"))
@pytest.mark.parametrize(
    "shell,portable", (("bash", False), ("bash", True), (None, True)), ids=("bash", "bash_portable", "portable_plain")
)
def test_engine_module_command_posix_forms_survive_the_double_split(tmp_path, shell, portable, double):
    cmd = _engine_module_cmd(shell, portable, tmp_path)
    env = _env(tmp_path, COORDINATOR_ENGINE_ROOT=str(ENGINE_ROOT))
    if portable:
        env["PYTHONPATH"] = str(ENGINE_ROOT)
    if shell is None:
        shim = tmp_path / "shim"
        shim.mkdir()
        (shim / "python").symlink_to(sys.executable)
        env["PATH"] = str(shim) + os.pathsep + env["PATH"]
    result = _run_posix(cmd, env, tmp_path, double=double)
    assert result.returncode == 0, result.stderr
    assert "NameError" not in result.stderr
    assert "usage: mailbox_line" in result.stdout


@pytest.mark.parametrize("portable", (False, True), ids=("powershell", "powershell_portable"))
def test_engine_module_command_powershell_forms_tokenize_stably_and_run(tmp_path, portable):
    cmd = _engine_module_cmd("powershell", portable, tmp_path)
    argv = _ps_tokens(cmd)
    assert _ps_tokens(" ".join(argv)) == argv
    assert _ps_tokens(_ps_requote(argv)) == argv
    env = _env(tmp_path, COORDINATOR_ENGINE_ROOT=str(ENGINE_ROOT))
    if portable:
        argv[0] = sys.executable
        env["PYTHONPATH"] = str(ENGINE_ROOT)
    result = subprocess.run(argv, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stderr
    assert "usage: mailbox_line" in result.stdout
    if PWSH is None or portable:
        return
    for line in (cmd, " ".join(argv)):
        ps = subprocess.run([PWSH, "-NoProfile", "-Command", line], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert ps.returncode == 0, ps.stderr
        assert "usage: mailbox_line" in ps.stdout


@needs_bash
@pytest.mark.parametrize("double", (False, True), ids=("single_split", "codex_double_split"))
@pytest.mark.parametrize("key", ("em_watch", "em_rewatch"))
def test_em_watch_runner_survives_the_double_split(tmp_path, key, double):
    from coordinator_core.ops.dispatch_emit import op

    commands = op._em_mailbox(tmp_path, "scratch/run")
    mailbox = Path(commands["em_mailbox"])
    assert "-c" not in shlex.split(commands[key])[:3]
    cmd = commands[key]
    if key == "em_rewatch":
        proc = subprocess.Popen([BASH, "-lc", " ".join(shlex.split(cmd)) if double else cmd], env=_env(tmp_path),
                                cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        import time

        time.sleep(3)
        with mailbox.open("a") as handle:
            handle.write("hello\n")
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
        assert "NameError" not in err and out.strip() == "hello"
        return
    mailbox.write_text("hello\n")
    result = _run_posix(cmd, _env(tmp_path), tmp_path, double=double)
    assert result.returncode == 0, result.stderr
    assert "NameError" not in result.stderr and result.stdout.strip() == "hello"
