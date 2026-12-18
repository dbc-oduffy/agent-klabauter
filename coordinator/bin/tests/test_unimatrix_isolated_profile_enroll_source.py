"""An isolated profile's enroll source: the engine being enrolled counts, else the message names a remedy."""
import importlib.util
import io
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "unimatrix-install.py"
_spec = importlib.util.spec_from_file_location("unimatrix_install_isolated_enroll_source", _SRC)
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)


def _touch(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _published_engine(base):
    """Published engine layout: everything under <engine>/coordinator, doctrine in templates/global-doctrine."""
    root = base / "engine" / "coordinator"
    _touch(root / "skills" / "live-peers" / "SKILL.md")
    _touch(root / "templates" / "unimatrix" / "peer-doctrine.md")
    _touch(root / "templates" / "global-doctrine" / "AGENTS.md")
    return base / "engine"


@pytest.fixture(autouse=True)
def isolated_profile(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    elsewhere = tmp_path / "elsewhere" / "bin-parent"
    elsewhere.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home / "settings"))
    for var in ("CLAUDE_PLUGIN_ROOT", "COORDINATOR_CLONE_ROOT", "COORDINATOR_ENGINE_ROOT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", elsewhere)
    monkeypatch.setattr(ui, "SKILLS_ROOT", elsewhere / "skills")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", ["<no pointer>"]))


def test_engine_root_being_enrolled_is_a_source(tmp_path):
    engine = _published_engine(tmp_path)
    src = ui._enroll_source("agy", None, tmp_path / "dest", engine_root=engine)
    assert src.root == (engine / "coordinator").absolute()
    assert "engine install" in src.origin


def test_chosen_source_resolves_without_printing_unresolved(tmp_path):
    engine = _published_engine(tmp_path)
    out = io.StringIO()
    src = ui._chosen_enroll_source("Agy", "agy", None, tmp_path / "dest", out, engine_root=engine)
    assert src is not None
    assert "unresolved" not in out.getvalue()


def test_unresolvable_source_names_the_exact_remedy(tmp_path):
    bare = tmp_path / "bare-engine"
    bare.mkdir()
    out = io.StringIO()
    assert ui._chosen_enroll_source("Agy", "agy", None, tmp_path / "dest", out, engine_root=bare) is None
    text = out.getvalue()
    assert "plugin source unresolved" in text
    assert "CLAUDE_PLUGIN_ROOT=<root>" in text and "--plugin-root <root>" in text


def test_engine_root_without_the_payload_is_still_refused(tmp_path):
    engine = tmp_path / "engine"
    _touch(engine / "coordinator" / "skills" / "live-peers" / "SKILL.md")
    with pytest.raises(ui.EnrollSourceUnresolved):
        ui._enroll_source("agy", None, tmp_path / "dest", engine_root=engine)
