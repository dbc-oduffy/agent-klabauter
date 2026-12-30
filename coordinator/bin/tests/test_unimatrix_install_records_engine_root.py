"""A first unimatrix-install records the running stamped engine as repos.agent_klabauter; an unstamped tree never is."""
import importlib.util
import io
import shutil
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_install_engine_root", _BIN / "unimatrix-install.py")
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)

_SCRUBBED = ("COORDINATOR_ENGINE_ROOT", "COORDINATOR_CLONE_ROOT", "CLAUDE_PLUGIN_ROOT", "MACHINE_LOCAL_REGISTRY_DIR",
             "CLAUDE_HOME", "USERPROFILE")


@pytest.fixture
def profile(monkeypatch, tmp_path):
    """Isolated HOME and settings home with every engine-naming env var scrubbed."""
    for name in _SCRUBBED:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    settings = home / ".agent-coordinator-settings"
    settings.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    return settings


def _fake_engine(tmp_path, stamped):
    root = tmp_path / "engine"
    (root / "coordinator" / "bin").mkdir(parents=True)
    (root / "coordinator_core").mkdir()
    (root / "coordinator" / "templates" / "bin").mkdir(parents=True)
    shutil.copy2(_BIN.parent / "templates" / "bin" / "_machine_local.py", root / "coordinator" / "templates" / "bin")
    shutil.copytree(_BIN / "lib", root / "coordinator" / "bin" / "lib", ignore=shutil.ignore_patterns("__pycache__", "tests"))
    shutil.copytree(_BIN.parent / "lib" / "resolve-agent-klabauter", root / "coordinator" / "lib" / "resolve-agent-klabauter",
                    ignore=shutil.ignore_patterns("__pycache__", "tests"))
    if stamped:
        (root / "coordinator_core" / "_engine_stamp").write_text("abc123\n", encoding="utf-8")
    return root


def _recorded(settings):
    path = settings / "machine-local" / "registry.local.toml"
    if not path.is_file():
        return None
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return data.get("repos.agent_klabauter") or data.get("repos", {}).get("agent_klabauter")


def _run_install(monkeypatch, tmp_path, root):
    monkeypatch.setattr(ui, "_BIN_DIR", root / "coordinator" / "bin")
    monkeypatch.setattr(ui, "PLUGIN_ROOT", root / "coordinator")
    out = io.StringIO()
    ui.main(["--install", "--hosts", "agy"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=out,
            hooks_path=tmp_path / "hooks.json")
    return out.getvalue()


def test_first_install_from_a_stamped_engine_records_its_root(monkeypatch, tmp_path, profile):
    root = _fake_engine(tmp_path, stamped=True)
    assert _recorded(profile) is None
    out = _run_install(monkeypatch, tmp_path, root)
    assert "REFUSE: engine root unresolved" not in out
    assert _recorded(profile) == str(root)
    assert f"recorded repos.agent_klabauter = {root}" in out


def test_first_install_from_an_unstamped_tree_still_refuses_and_records_nothing(monkeypatch, tmp_path, profile):
    root = _fake_engine(tmp_path, stamped=False)
    out = _run_install(monkeypatch, tmp_path, root)
    assert "REFUSE: engine root unresolved" in out
    assert _recorded(profile) is None


def test_a_recorded_engine_is_not_overwritten_by_the_running_one(monkeypatch, tmp_path, profile):
    running = _fake_engine(tmp_path, stamped=True)
    other = tmp_path / "other"
    (other / "coordinator_core").mkdir(parents=True)
    (other / "coordinator_core" / "_engine_stamp").write_text("def456\n", encoding="utf-8")
    (profile / "machine-local").mkdir()
    (profile / "machine-local" / "registry.local.toml").write_text(
        f'schema = 1\n"repos.agent_klabauter" = \'{other}\'\n', encoding="utf-8")
    _run_install(monkeypatch, tmp_path, running)
    assert _recorded(profile) == str(other)


def test_record_running_engine_reports_a_refused_write(monkeypatch, tmp_path, profile):
    root = _fake_engine(tmp_path / "it's", stamped=True)
    monkeypatch.setattr(ui, "_BIN_DIR", root / "coordinator" / "bin")
    out = io.StringIO()
    assert ui.record_running_engine(out) is None
    assert f"could not record repos.agent_klabauter = {root}:" in out.getvalue()
    assert "single quote" in out.getvalue()
    assert _recorded(profile) is None


def test_record_running_engine_is_none_for_an_unstamped_tree(monkeypatch, tmp_path, profile):
    root = _fake_engine(tmp_path, stamped=False)
    monkeypatch.setattr(ui, "_BIN_DIR", root / "coordinator" / "bin")
    assert ui.running_stamped_engine() is None
    assert ui.record_running_engine(io.StringIO()) is None
    assert _recorded(profile) is None
