"""run_engine_module.py runs a module as __main__ from argv alone, and survives an extra shell split."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "run_engine_module.py"
PROBE = "import json,os,sys;print(json.dumps([__name__,sys.argv,os.environ.get('PYTHONPATH'),os.environ.get('COORDINATOR_ENGINE_ROOT')]))\n"
KEY = "repos.agent_klabauter"


@pytest.fixture()
def root(tmp_path):
    (tmp_path / "enginepkg").mkdir()
    (tmp_path / "enginepkg" / "__init__.py").write_text("")
    (tmp_path / "enginepkg" / "probe.py").write_text(PROBE)
    return tmp_path


def _env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "COORDINATOR_ENGINE_ROOT")}
    env.update(extra)
    return env


def _env_without_registry(tmp_path):
    """An environment whose settings home holds no registry, so no engine installed on this box is found."""
    home = tmp_path / "emptyhome"
    home.mkdir()
    env = _env(COORDINATOR_SETTINGS_HOME=str(home), CLAUDE_HOME=str(home))
    for name in ("MACHINE_LOCAL_IMPL", "MACHINE_LOCAL_REGISTRY_DIR", "CLAUDE_CONFIG_DIR", "REPO_" + KEY.partition(".")[2].upper()):
        env.pop(name, None)
    return env


def _run(argv, **kw):
    return subprocess.run([sys.executable, str(SCRIPT), *argv], capture_output=True, text=True, env=_env(), **kw)


def test_runs_module_as_main_with_args_and_env(root):
    done = _run([str(root), "enginepkg.probe", "a", "--b"])
    assert done.returncode == 0, done.stderr
    name, argv, pypath, eroot = json.loads(done.stdout)
    assert name == "__main__"
    assert argv[1:] == ["a", "--b"]
    assert pypath == eroot == str(root)


def test_invalid_root_refused(root):
    done = _run([str(root / "nowhere"), "enginepkg.probe"])
    assert done.returncode != 0
    assert "Invalid COORDINATOR_ENGINE_ROOT for enginepkg.probe" in done.stderr


def test_dash_resolves_from_env_root(root):
    done = subprocess.run([sys.executable, str(SCRIPT), "-", "enginepkg.probe"], capture_output=True, text=True,
                          env=_env(COORDINATOR_ENGINE_ROOT=str(root)), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)[0] == "__main__"


def test_dash_unresolved_refuses_with_machine_local_text(root, tmp_path):
    code = (
        "import importlib.util as u,sys;u.find_spec=lambda n,*a:None;"
        f"sys.argv=['x','-','enginepkg.probe'];sys.path.insert(0,{str(SCRIPT.parent)!r});"
        "import run_engine_module as r;r.main(sys.argv[1:])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=_env_without_registry(tmp_path), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode != 0
    assert "coordinator engine root unresolved for enginepkg.probe" in done.stderr
    assert f"machine-local set {KEY}" in done.stderr


def test_dash_refuses_when_the_launcher_ships_without_the_registry_helper(tmp_path):
    lone = tmp_path / "lone" / "run_engine_module.py"
    lone.parent.mkdir()
    lone.write_bytes(SCRIPT.read_bytes())
    code = (
        "import importlib.util as u,sys;u.find_spec=lambda n,*a:None;"
        f"sys.path.insert(0,{str(lone.parent)!r});"
        "import run_engine_module as r;r.main(['-','enginepkg.probe'])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=_env_without_registry(tmp_path), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode != 0
    assert "coordinator engine root unresolved for enginepkg.probe" in done.stderr


def test_missing_args_usage():
    done = _run(["only-root"])
    assert done.returncode != 0
    assert "usage:" in done.stderr


@pytest.mark.parametrize("splits", [1, 2])
def test_command_invariant_under_extra_bash_split(root, splits):
    paths = [Path(p).as_posix() for p in (sys.executable, SCRIPT, root)]
    command = " ".join(shlex.quote(p) for p in [*paths, "enginepkg.probe", "x"])
    for _ in range(splits - 1):
        command = " ".join(shlex.split(command))
    done = subprocess.run(["bash", "-lc", command], capture_output=True, text=True, env=_env(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    assert "NameError" not in done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1])[0] == "__main__"


@pytest.mark.parametrize("reader", [None, "raise SystemExit(2)\n"])
def test_an_unusable_reader_beside_machine_local_starts_the_program(reader, tmp_path, monkeypatch):
    import subprocess
    import types

    from coordinator_core import run_engine_module as rem

    if reader:
        (tmp_path / "_machine_local.py").write_text(reader, encoding="utf-8")
    monkeypatch.setattr(rem.shutil, "which", lambda _name: str(tmp_path / "machine-local"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "no-settings-home"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="from-program\n"))
    assert rem._registered_root() == "from-program"


def test_a_hung_machine_local_is_refused_by_name(tmp_path, monkeypatch):
    import subprocess

    from coordinator_core import run_engine_module as rem

    monkeypatch.setattr(rem.shutil, "which", lambda _name: str(tmp_path / "machine-local"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "no-settings-home"))

    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(SystemExit, match="gave no answer"):
        rem._registered_root()
