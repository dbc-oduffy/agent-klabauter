"""The peer-doctrine block renders the pinned machine interpreter, so a check from another python reads current."""
import io
import sys
import types
from pathlib import Path

import pytest

from test_unimatrix_install import ui, runtime_box  # noqa: F401  (fixture)

pytestmark = pytest.mark.complete

_REAL_RENDER_PEER = ui.render_peer_doctrine


def _fwd(text):
    return str(text).replace("\\", "/")


def _fake_pythons(tmp_path):
    names = []
    for name in ("seed", "check", "pin"):
        (tmp_path / name).mkdir()
        path = tmp_path / name / "python3"
        path.write_text("x")
        names.append(str(path))
    return names


@pytest.fixture()
def pinned(tmp_path, monkeypatch):
    first, second, pin = _fake_pythons(tmp_path)
    monkeypatch.setattr(ui, "_pin_value", lambda: pin)
    monkeypatch.setattr(ui, "_pin_raw", lambda: pin)
    return first, second, pin


def test_send_renders_pin_not_caller(tmp_path, monkeypatch, pinned):
    first, second, pin = pinned
    blocks = []
    for exe in (first, second):
        monkeypatch.setattr(sys, "executable", exe)
        blocks.append(ui.render_peer_doctrine(tmp_path))
    assert blocks[0] == blocks[1]
    assert _fwd(pin) in _fwd(blocks[0])
    assert _fwd(first) not in _fwd(blocks[0]) and _fwd(second) not in _fwd(blocks[0])


def test_changed_pin_changes_the_block(tmp_path, monkeypatch, pinned):
    first, second, pin = pinned
    before = ui.render_peer_doctrine(tmp_path)
    monkeypatch.setattr(ui, "_pin_value", lambda: second)
    assert ui.render_peer_doctrine(tmp_path) != before


def test_codex_check_is_current_under_another_interpreter(runtime_box, monkeypatch, pinned):
    first, second, _ = pinned
    root, _hp = runtime_box
    monkeypatch.setattr(ui, "render_peer_doctrine", _REAL_RENDER_PEER)
    monkeypatch.setattr(ui, "_hook_interpreter", lambda check=False: pinned[2])
    monkeypatch.setattr(sys, "executable", first)
    seed_out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=seed_out) == 0, seed_out.getvalue()
    dest = ui.settings_home() / "unimatrix"
    for script in ui._dead_hook_scripts(ui.codex_hook_events(dest), dest):
        Path(script).parent.mkdir(parents=True, exist_ok=True)
        Path(script).write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", second)
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, check=True, out=out) == 0
    assert "peer_doctrine=current" in out.getvalue()
    assert "hooks=current" in out.getvalue()


def test_grok_codex_agy_commands_ignore_the_caller(tmp_path, monkeypatch, pinned):
    first, second, pin = pinned
    dest = tmp_path / "dest"
    seen = []
    for exe in (first, second):
        monkeypatch.setattr(sys, "executable", exe)
        monkeypatch.setattr(ui, "_console_python", lambda exe=exe: exe)
        seen.append((str(ui.grok_hook_entry(dest)), str(ui._grok_sessionstart_entry()),
                     ui.render_codex_exec_rule(dest), str(ui.agy_absolute_allow_rules(dest))))
    assert seen[0] == seen[1]
    assert _fwd(pin) in _fwd(seen[0][0]) and _fwd(pin) in _fwd(seen[0][2])
    assert _fwd(first) not in _fwd("".join(seen[0]))


@pytest.mark.parametrize("host", ["grok", "agy", "vibe"])
def test_other_hosts_seed_reads_current_under_another_interpreter(tmp_path, monkeypatch, pinned, host):
    first, second, _ = pinned
    rules = tmp_path / host / "AGENTS.md"
    dest = tmp_path / "dest"
    monkeypatch.setattr(sys, "executable", first)
    source = types.SimpleNamespace(template=_skills(tmp_path).parent / "templates" / "unimatrix" / "peer-doctrine.md",
                                   skills=_skills(tmp_path))
    if host == "vibe":
        rules, block = ui._enrollment_peer_rules("mistral", dest, source)
        rules = tmp_path / "vibe-AGENTS.md"
    else:
        block = ui.render_peer_doctrine(dest)
    assert ui.seed_peer_doctrine(rules, block) in ("created", "added")
    monkeypatch.setattr(sys, "executable", second)
    if host == "vibe":
        _, block = ui._enrollment_peer_rules("mistral", dest, source)
    else:
        block = ui.render_peer_doctrine(dest)
    assert ui._seed().seed_block(rules, block, ui.DOCTRINE_BEGIN, ui.DOCTRINE_END, check=True) == "present"


def _skills(tmp_path):
    skills = tmp_path / "plugin" / "skills"
    (skills / "live-peers").mkdir(parents=True, exist_ok=True)
    (skills / "live-peers" / "SKILL.md").write_text("x")
    template = skills.parent / "templates" / "unimatrix" / "peer-doctrine.md"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text("send: {SEND}\ninvoke: {INVOKE}\nskills: {SKILLS_ROOT}\n")
    return skills


def test_grok_sessionstart_without_a_pin_ignores_the_caller(tmp_path, monkeypatch):
    stable = "/stable/python3"
    scripts = tmp_path / "plugin" / "hooks" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "grok-session-start.py").write_text("x")
    (scripts / "grok-session-context.py").write_text("x")
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "plugin")
    monkeypatch.setattr(ui, "_pin_value", lambda: None)
    monkeypatch.setattr(ui, "forced_command_interpreter", lambda *a, **k: stable)
    seen = []
    for exe in ("/caller/one/python3", "/caller/two/python3"):
        monkeypatch.setattr(sys, "executable", exe)
        monkeypatch.setattr(ui, "_console_python", lambda exe=exe: exe)
        entry = ui._grok_sessionstart_entry()
        assert entry is not None
        seen.append(entry["hooks"][0]["command"])
    assert seen[0] == seen[1]
    assert stable in seen[0] and "/caller/" not in seen[0]


def test_vibe_generated_hooks_ignore_the_caller(tmp_path, monkeypatch, pinned):
    pin = pinned[2]
    monkeypatch.setattr(ui, "_hook_interpreter", lambda check=False: pin)
    seen = []
    for exe in pinned[:2]:
        monkeypatch.setattr(sys, "executable", exe)
        monkeypatch.setattr(ui, "_console_python", lambda exe=exe: exe)
        seen.append(ui._vibe_generated_hooks(tmp_path / "dest"))
    assert seen[0] == seen[1]
    assert _fwd(pin) in _fwd(seen[0]) and _fwd(pinned[0]) not in _fwd(seen[0])


def test_codex_hook_events_ignore_the_caller(tmp_path, monkeypatch, pinned):
    pin = pinned[2]
    seen = []
    for exe in pinned[:2]:
        monkeypatch.setattr(sys, "executable", exe)
        monkeypatch.setattr(ui, "_console_python", lambda exe=exe: exe)
        seen.append(str(ui.codex_hook_events(tmp_path / "dest", None, pin)))
    assert seen[0] == seen[1]
    assert _fwd(pin) in _fwd(seen[0]) and _fwd(pinned[0]) not in _fwd(seen[0])
