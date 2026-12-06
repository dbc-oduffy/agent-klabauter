"""ANTIGRAVITY_APP_DATA_DIR is the agy app-data root at the four Unimatrix sites."""
import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), BIN / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


install = load("unimatrix-install")
sessionstart = load("unimatrix-agy-hook-sessionstart")
from _unimatrix import proc  # noqa: E402
from _unimatrix.adapters import agy  # noqa: E402


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("AGY_BRAIN_DIR", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
    return home


def test_env_set_every_site_resolves_under_it(fake_home, tmp_path, monkeypatch):
    root = tmp_path / "appdata"
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(root))
    assert install.agy_settings_path() == root / "settings.json"
    assert sessionstart._agy_settings_path() == root / "settings.json"
    assert agy.brain_dir() == root / "brain"
    assert proc.agy_presence_dir() == root / "presence"


def test_env_unset_every_site_keeps_the_home_default(fake_home):
    default = Path.home() / ".gemini" / "antigravity-cli"
    assert install.agy_settings_path() == default / "settings.json"
    assert sessionstart._agy_settings_path() == default / "settings.json"
    assert agy.brain_dir() == default / "brain"
    assert proc.agy_presence_dir() == default / "presence"


def test_brain_dir_env_still_wins_over_app_data_dir(fake_home, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(tmp_path / "appdata"))
    brain = tmp_path / "other" / "brain"
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain))
    assert agy.brain_dir() == brain
    assert proc.agy_presence_dir() == brain.parent / "presence"
