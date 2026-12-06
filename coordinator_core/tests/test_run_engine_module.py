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
                          env=_env(COORDINATOR_ENGINE_ROOT=str(root)))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)[0] == "__main__"


def test_dash_unresolved_refuses_with_machine_local_text(root, tmp_path):
    empty_bin = tmp_path / "emptybin"
    empty_bin.mkdir()
    code = (
        "import importlib.util as u,sys;u.find_spec=lambda n,*a:None;"
        f"sys.argv=['x','-','enginepkg.probe'];sys.path.insert(0,{str(SCRIPT.parent)!r});"
        "import run_engine_module as r;r.main(sys.argv[1:])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          env=_env(PATH=str(empty_bin)))
    assert done.returncode != 0
    assert "coordinator engine root unresolved for enginepkg.probe" in done.stderr
    assert "machine-local set repos.agent_klabauter" in done.stderr


def test_missing_args_usage():
    done = _run(["only-root"])
    assert done.returncode != 0
    assert "usage:" in done.stderr


@pytest.mark.parametrize("splits", [1, 2])
def test_command_invariant_under_extra_bash_split(root, splits):
    command = " ".join(shlex.quote(p) for p in [sys.executable, str(SCRIPT), str(root), "enginepkg.probe", "x"])
    for _ in range(splits - 1):
        command = " ".join(shlex.split(command))
    done = subprocess.run(["bash", "-lc", command], capture_output=True, text=True, env=_env())
    assert done.returncode == 0, done.stderr
    assert "NameError" not in done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1])[0] == "__main__"
