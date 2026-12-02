from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.install import uninstall_hosts
from coordinator_core.install.engine_root_for_install import InstallEngineRoot

REPO_ROOT = Path(__file__).resolve().parents[3]

_STUB_INSTALLER = '''
import os
from pathlib import Path

CALLS = []


def main(argv=None, out=None, **kw):
    Path(os.environ["STUB_LOG"]).open("a").write("main " + " ".join(argv) + "\\n")
    if os.environ.get("STUB_REFUSE"):
        class HostInstallRefused(RuntimeError):
            pass
        raise HostInstallRefused("refusing to muse uninstall: COORDINATOR_DISABLE_MACHINE_MUTATION=1 is set")
    print("stub host unwired", file=out)
    return int(os.environ.get("STUB_RC", "0"))


def remove_login_agent(*a, **kw):
    Path(os.environ["STUB_LOG"]).open("a").write("remove_login_agent\\n")
    return "removed"
'''


@pytest.fixture
def stub_engine(tmp_path, monkeypatch):
    engine = tmp_path / "engine"
    script = engine / "coordinator" / "bin" / "unimatrix-install.py"
    script.parent.mkdir(parents=True)
    script.write_text(_STUB_INSTALLER, encoding="utf-8")
    log = tmp_path / "stub.log"
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(engine))
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.delenv("STUB_RC", raising=False)
    return log


def test_unwire_hosts_runs_the_uninstall_entry_for_all_hosts_then_removes_the_login_agent(stub_engine, capsys):
    assert uninstall_hosts.unwire_hosts(mode="full-remove") is True
    assert stub_engine.read_text().splitlines() == ["main --uninstall", "remove_login_agent"]
    out = capsys.readouterr().out
    assert "stub host unwired" in out and "login agent removed" in out


def test_unwire_hosts_names_the_command_when_the_engine_cannot_be_resolved(monkeypatch, capsys):
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.setattr(
        "coordinator_core.install.engine_root_for_install.resolve_engine_root_for_install",
        lambda: InstallEngineRoot(kind="none", root=None, remediation="engine_root_for_install: no published engine root"),
    )
    assert uninstall_hosts.unwire_hosts(mode="full-remove") is True
    captured = capsys.readouterr()
    assert "cannot-reverse-safely" in captured.out
    assert "`unimatrix-install.py --uninstall`" in captured.out
    assert "no published engine root" in captured.err


def test_unwire_hosts_names_the_command_when_the_installer_script_is_missing(tmp_path, monkeypatch, capsys):
    engine = tmp_path / "engine"
    engine.mkdir()
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(engine))
    assert uninstall_hosts.unwire_hosts(mode="full-remove") is True
    assert "cannot-reverse-safely: run `unimatrix-install.py --uninstall`" in capsys.readouterr().out


def test_unwire_hosts_fails_loud_on_a_nonzero_uninstall_exit_and_skips_the_login_agent(stub_engine, monkeypatch, capsys):
    monkeypatch.setenv("STUB_RC", "4")
    assert uninstall_hosts.unwire_hosts(mode="full-remove") is False
    assert stub_engine.read_text().splitlines() == ["main --uninstall"]
    assert "`unimatrix-install.py --uninstall`" in capsys.readouterr().err


def test_unwire_hosts_machine_mutation_refusal_is_cannot_reverse_safely_and_still_removes_the_login_agent(
    stub_engine, monkeypatch, capsys
):
    monkeypatch.setenv("STUB_REFUSE", "1")
    assert uninstall_hosts.unwire_hosts(mode="full-remove") is True
    assert stub_engine.read_text().splitlines() == ["main --uninstall", "remove_login_agent"]
    assert "cannot-reverse-safely: run `unimatrix-install.py --uninstall`" in capsys.readouterr().out


def test_unwire_hosts_leaves_a_preexisting_settings_home_env_alone(stub_engine, monkeypatch):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    uninstall_hosts.unwire_hosts(mode="full-remove")
    import os

    assert "COORDINATOR_SETTINGS_HOME" not in os.environ


def test_unwire_hosts_with_the_real_installer_removes_the_agy_plugin_tree(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    tree = home / ".gemini" / "config" / "plugins" / "coordinator"
    tree.mkdir(parents=True)
    (tree / "plugin.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(REPO_ROOT))
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    real_load = uninstall_hosts._load_installer

    def load_without_launchctl(script):
        installer = real_load(script)
        installer.run_launchctl = lambda *a: None
        return installer

    monkeypatch.setattr(uninstall_hosts, "_load_installer", load_without_launchctl)
    assert uninstall_hosts.unwire_hosts(mode="full-remove") is True
    assert not tree.exists()
    assert f"agy plugin tree removed {tree}" in capsys.readouterr().out
