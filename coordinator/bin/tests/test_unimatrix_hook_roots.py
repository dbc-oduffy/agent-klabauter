"""Behavior pins for run-time settings-home and engine-root resolution in installed host hooks."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix import hook_roots  # noqa: E402

KEY = "repos.agent_klabauter"


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A fake box: HOME under tmp_path, an installed settings home with a machine-local dir, no ambient overrides."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for key in ("COORDINATOR_SETTINGS_HOME", "COORDINATOR_ENGINE_ROOT", "MACHINE_LOCAL_REGISTRY_DIR"):
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / ".agent-coordinator-settings"
    (home / "machine-local").mkdir(parents=True)
    (home / "unimatrix").mkdir()
    return home


def register(home, engine, nested=False):
    reg = home / "machine-local" / "registry.local.toml"
    reg.write_text(f'[repos]\nagent_klabauter = "{engine.as_posix()}"\n' if nested
                   else f'"{KEY}" = "{engine.as_posix()}"\n')


def installed(home, name="unimatrix-host-guard.py"):
    return str(home / "unimatrix" / name)


def test_settings_home_prefers_the_environment_key(box, tmp_path, monkeypatch):
    other = tmp_path / "elsewhere"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(other))
    assert hook_roots.hook_settings_home(installed(box)) == other


def test_settings_home_unset_comes_from_the_scripts_installed_location(box, tmp_path):
    moved = tmp_path / "moved-settings"
    (moved / "machine-local").mkdir(parents=True)
    assert hook_roots.hook_settings_home(installed(moved)) == moved


def test_settings_home_unset_and_not_installed_uses_the_resolver(box, tmp_path):
    assert hook_roots.hook_settings_home(str(BIN / "unimatrix-host-guard.py")) == box


def test_installed_location_needs_the_unimatrix_dir_and_a_machine_local(box, tmp_path):
    assert hook_roots.installed_settings_home(str(BIN / "unimatrix-host-guard.py")) is None
    bare = tmp_path / "bare"
    (bare / "unimatrix").mkdir(parents=True)
    assert hook_roots.installed_settings_home(installed(bare)) is None


@pytest.mark.parametrize("nested", [False, True])
def test_engine_root_is_read_from_the_registry_not_the_command(box, tmp_path, nested):
    engine = tmp_path / "engine"
    engine.mkdir()
    register(box, engine, nested)
    assert hook_roots.hook_engine_root(installed(box)) == engine


def test_moving_the_engine_follows_the_registry_alone(box, tmp_path):
    first, second = tmp_path / "engine-a", tmp_path / "engine-b"
    first.mkdir()
    second.mkdir()
    register(box, first)
    assert hook_roots.hook_engine_root(installed(box)) == first
    register(box, second)
    assert hook_roots.hook_engine_root(installed(box)) == second


def test_local_registry_outranks_the_baseline(box, tmp_path):
    base, local = tmp_path / "base", tmp_path / "local"
    base.mkdir()
    local.mkdir()
    (box / "machine-local" / "registry.toml").write_text(f'"{KEY}" = "{base.as_posix()}"\n')
    register(box, local)
    assert hook_roots.hook_engine_root(installed(box)) == local


def test_missing_engine_directory_raises_naming_key_and_path(box, tmp_path):
    gone = tmp_path / "deleted-engine"
    register(box, gone)
    with pytest.raises(hook_roots.HookRootsError) as err:
        hook_roots.hook_engine_root(installed(box))
    assert KEY in str(err.value) and gone.as_posix() in str(err.value)


def test_unset_registry_key_raises_naming_key_and_registry_dir(box):
    with pytest.raises(hook_roots.HookRootsError) as err:
        hook_roots.hook_engine_root(installed(box))
    assert KEY in str(err.value) and str(box / "machine-local") in str(err.value)


def test_engine_override_env_wins_only_while_it_exists(box, tmp_path, monkeypatch):
    engine, override = tmp_path / "engine", tmp_path / "override"
    engine.mkdir()
    override.mkdir()
    register(box, engine)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(override))
    assert hook_roots.hook_engine_root(installed(box)) == override
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(tmp_path / "nope"))
    assert hook_roots.hook_engine_root(installed(box)) == engine


def test_effective_root_keeps_an_existing_explicit_root_and_drops_a_removed_one(box, tmp_path):
    engine, old = tmp_path / "engine", tmp_path / "old-engine"
    engine.mkdir()
    old.mkdir()
    register(box, engine)
    assert hook_roots.effective_engine_root(installed(box), str(old)) == old
    old.rmdir()
    assert hook_roots.effective_engine_root(installed(box), str(old)) == engine
    assert hook_roots.effective_engine_root(installed(box), None) == engine


def test_roster_settings_home_works_unset_only_from_an_installed_location(box, tmp_path):
    def load(path):
        spec = importlib.util.spec_from_file_location("roster_copy", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    shutil.copy(BIN / "unimatrix-roster.py", box / "unimatrix" / "unimatrix-roster.py")
    assert load(box / "unimatrix" / "unimatrix-roster.py").settings_home() == box
    repo_copy = load(BIN / "unimatrix-roster.py")
    with pytest.raises(repo_copy.MissingSettingsError):
        repo_copy.settings_home()


@pytest.mark.spawns_process
def test_host_guard_runs_unset_from_its_installed_home_and_names_a_missing_engine(box, tmp_path):
    shutil.copy(BIN / "unimatrix-host-guard.py", box / "unimatrix" / "unimatrix-host-guard.py")
    shutil.copytree(BIN / "_unimatrix", box / "unimatrix" / "_unimatrix", ignore=shutil.ignore_patterns("__pycache__"))
    gone = tmp_path / "deleted-engine"
    register(box, gone)
    env = {k: v for k, v in os.environ.items()
           if k not in ("COORDINATOR_SETTINGS_HOME", "COORDINATOR_ENGINE_ROOT", "MACHINE_LOCAL_REGISTRY_DIR")}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                          "tool_input": {"command": "ls"}, "session_id": "s", "cwd": "/x"})
    done = subprocess.run([sys.executable, str(box / "unimatrix" / "unimatrix-host-guard.py"), "--host", "codex",
                           "--engine-root", str(tmp_path / "removed-old-root")],
                          input=payload, capture_output=True, text=True, env=env, timeout=60,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0 and json.loads(done.stdout) == {} and done.stderr.strip() == "degraded"
    records = [json.loads(line) for line in (box / "host-hooks" / "host-guard-degrades.jsonl").read_text().splitlines()]
    assert records[-1]["cause"] == "no_engine_root"
    assert KEY in records[-1]["engine_root_error"] and gone.as_posix() in records[-1]["engine_root_error"]


def test_placing_the_engine_root_moves_a_root_already_later_on_the_path_to_the_front(tmp_path, monkeypatch):
    root = str(tmp_path / "engine")
    monkeypatch.setattr(sys, "path", ["", "/lib", root, "/other"])
    assert hook_roots.place_engine_root_on_path(Path(root)) == root
    assert sys.path == [root, "", "/lib", "/other"]
