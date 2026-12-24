"""The repository and nested pytest entry points must isolate inherited host settings."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


_KEYS = ("CLAUDE_CONFIG_DIR", "CLAUDE_HOME", "CODEX_HOME", "GROK_HOME")
_PROBE = r'''import os
import subprocess
import sys
from pathlib import Path

import pytest

keys = sys.argv[2:6]
inherited = {key: os.environ[key] for key in keys}
seen = set()
expected = {"isolated", "opt-in"}
default_home = Path.home()
if Path(sys.argv[1]).name == "pyproject.toml":
    expected.update(("non-core", "bin", "bin-opt-in"))

class Probe:
    def pytest_collection_modifyitems(self, config, items):
        assert config.inipath == Path(sys.argv[1])
        assert all(key not in os.environ for key in keys)
        assert len(items) == len(expected)
        for item in items:
            if item.name in ("test_live_engine_passes", "test_strip_removes_keys_and_tables_but_keeps_the_rest"):
                item.add_marker(pytest.mark.real_home)

    def pytest_runtest_call(self, item):
        from coordinator_core import _settings_home as settings

        in_bin = item.path.parent.parent.name == "bin"
        if item.get_closest_marker("real_home"):
            assert {key: os.environ[key] for key in keys} == inherited
            assert settings.claude_config_dir() == Path(inherited["CLAUDE_CONFIG_DIR"])
            seen.add("bin-opt-in" if in_bin else "opt-in")
            return
        assert "COORDINATOR_SESSION_ID" not in os.environ
        if "coordinator_core" not in item.path.parts:
            assert Path.home() == default_home
            iso = Path(os.environ["COORDINATOR_SETTINGS_HOME"])
            for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GROK_HOME"):
                assert Path(os.environ[key]).parent == iso
                assert os.environ[key] != inherited[key]
            seen.add("bin" if in_bin else "non-core")
            return
        assert all(key not in os.environ for key in keys)
        assert settings.claude_config_dir() == Path.home() / ".claude"
        assert {"_real_home_tripwire", "file_manager_spawns"} <= set(item.fixturenames)
        assert os.environ["MACHINE_LOCAL_SLOT_DIR"]
        subprocess.run(
            [sys.executable, "-c", "import os, sys; assert not set(sys.argv[1:]).intersection(os.environ)",
             *keys, "COORDINATOR_SESSION_ID"],
            check=True, timeout=10,
        )
        local = Path.home() / "explicit"
        item.funcargs["monkeypatch"].setenv("CLAUDE_CONFIG_DIR", str(local))
        assert settings.claude_config_dir() == local
        seen.add("isolated")

result = pytest.main(sys.argv[6:], plugins=[Probe()])
assert result == 0 and seen == expected, (result, seen)
'''


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.parametrize("config", ["pyproject.toml", "coordinator_core/pytest.ini"], ids=["root", "nested"])
def test_inherited_host_homes_do_not_reach_tests_or_children(tmp_path: Path, config: str) -> None:
    root = Path(__file__).resolve().parents[2]
    host = tmp_path / "operator"
    host.mkdir()
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", COORDINATOR_SESSION_ID="inherited")
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("MACHINE_LOCAL_SLOT_DIR", None)
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), COORDINATOR_SETTINGS_HOME=str(tmp_path / "settings"))
    env.update({key: str(host / key) for key in _KEYS})
    nodes = []
    if config == "pyproject.toml":
        nodes.append(str(root / "coordinator/tests/test_conftest_git_env_does_not_leak.py")
                     + "::test_environ_carries_no_git_config_injection")
        bin_tests = str(root / "coordinator/bin/tests/test_unimatrix_test_home.py")
        nodes.extend([
            bin_tests + "::test_default_isolation_is_a_test_home",
            bin_tests + "::test_strip_removes_keys_and_tables_but_keeps_the_rest",
        ])
    result = subprocess.run(
        [
            sys.executable, "-c", _PROBE, str(root / config), *_KEYS,
            "-c", str(root / config), "-q", "-p", "no:cacheprovider", "--basetemp", str(tmp_path / "child"),
            str(root / "coordinator_core/tests/test_conftest_git_env_does_not_leak.py")
            + "::test_environ_carries_no_injected_git_config",
            str(root / "coordinator_core/tests/test_conftest_engine_root_assertion.py") + "::test_live_engine_passes",
            *nodes,
        ],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not list(host.iterdir())
