"""The login agent's pass starts the box's `engine_roll.py --serve-requests` when an SSH engine roll left a request."""
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

BIN = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("unimatrix_autolink_engine_roll", BIN / "unimatrix-autolink.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _box(tmp_path, request=True):
    home = tmp_path / "home"
    (home / "machine-local" / "engine-roll-requests").mkdir(parents=True)
    if request:
        (home / "machine-local" / "engine-roll-requests" / "a.request").write_text("{}")
    clone = tmp_path / "clone"
    (clone / "coordinator" / "bin").mkdir(parents=True)
    (clone / "coordinator_core" / "warm").mkdir(parents=True)
    (clone / "coordinator_core" / "warm" / "engine_roll.py").write_text("")
    roster = SimpleNamespace(delivery_settings_home=lambda: home, settings_home=lambda: home)
    return home, clone, roster


class _Spawn:
    def __init__(self, raises=None):
        self.calls, self.raises = [], raises

    def __call__(self, cmd, env=None):
        if self.raises:
            raise self.raises
        self.calls.append((cmd, env))
        return SimpleNamespace(pid=4321)


def _wire(al, monkeypatch, python="/pinned/python", configured=""):
    monkeypatch.setattr(al, "pinned_python", lambda roster: python)
    monkeypatch.setattr(al, "machine_local_value", lambda roster, name, run=None: configured if name == "coordinator.python" else "")


def test_one_request_starts_exactly_one_serve_process(tmp_path, monkeypatch):
    al, (home, clone, roster) = _load(), _box(tmp_path)
    _wire(al, monkeypatch)
    spawn = _Spawn()
    assert al.serve_engine_rolls(roster, spawn, lambda h: clone / "coordinator" / "bin") is True
    [(cmd, _env)] = spawn.calls
    assert cmd == ["/pinned/python", str(clone / "coordinator_core" / "warm" / "engine_roll.py"), "--serve-requests"]
    assert "--serve-requests pid 4321" in (home / "unimatrix" / "autolink.log").read_text()


def test_no_request_starts_nothing_and_resolves_no_clone(tmp_path, monkeypatch):
    al, (home, clone, roster) = _load(), _box(tmp_path, request=False)
    _wire(al, monkeypatch)
    spawn, resolved = _Spawn(), []
    assert al.serve_engine_rolls(roster, spawn, lambda h: resolved.append(h)) is False
    assert spawn.calls == [] and resolved == [] and not (home / "unimatrix").exists()


def test_an_absent_request_directory_is_a_quiet_no_op(tmp_path):
    al = _load()
    home = tmp_path / "bare"
    roster = SimpleNamespace(delivery_settings_home=lambda: home, settings_home=lambda: home)
    spawn = _Spawn()
    assert al.serve_engine_rolls(roster, spawn, lambda h: None) is False and spawn.calls == []


def test_an_unresolvable_clone_logs_one_line_and_starts_nothing(tmp_path, monkeypatch):
    al, (home, clone, roster) = _load(), _box(tmp_path)
    _wire(al, monkeypatch)
    spawn = _Spawn()
    assert al.serve_engine_rolls(roster, spawn, lambda h: None) is False
    assert spawn.calls == []
    assert "start failed" in (home / "unimatrix" / "autolink.log").read_text()


def test_a_spawn_that_raises_is_logged_and_the_link_pass_still_runs(tmp_path, monkeypatch):
    al, (home, clone, roster) = _load(), _box(tmp_path)
    _wire(al, monkeypatch)
    assert al.serve_engine_rolls(roster, _Spawn(raises=OSError("no fork")), lambda h: clone / "coordinator" / "bin") is False
    assert "OSError: no fork" in (home / "unimatrix" / "autolink.log").read_text()

    order = []
    monkeypatch.setattr(al, "refresh_installed_copies", lambda r: order.append("refresh"))
    monkeypatch.setattr(al, "replay_deferred_hosts", lambda r, say=None: order.append("replay"))
    monkeypatch.setattr(al, "run", lambda **kw: SimpleNamespace(spawned=[], skipped=[], pending=[]))
    monkeypatch.setattr(al, "spawn_lines", lambda s: [])
    monkeypatch.setattr(al, "detached", _Spawn(raises=OSError("no fork")))
    monkeypatch.setattr(al, "_clone_bin", lambda h: clone / "coordinator" / "bin")
    assert al.link_pass(roster=roster) is not None and order == ["refresh", "replay"]


def test_the_child_env_carries_this_home_and_the_cli_path_not_the_agents_bare_one(tmp_path, monkeypatch):
    al, (home, clone, roster) = _load(), _box(tmp_path)
    _wire(al, monkeypatch)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    spawn = _Spawn()
    al.serve_engine_rolls(roster, spawn, lambda h: clone / "coordinator" / "bin")
    env = spawn.calls[0][1]
    assert env["COORDINATOR_SETTINGS_HOME"] == str(home)
    assert env["PATH"] == al._cli_search_path(Path.home()) and env["PATH"].startswith("/usr/bin:/bin:/usr/sbin:/sbin")
    assert len(env["PATH"]) > len("/usr/bin:/bin:/usr/sbin:/sbin")


def test_the_engines_interpreter_is_coordinator_python_when_it_names_a_file_else_the_pin(tmp_path, monkeypatch):
    al, (home, clone, roster) = _load(), _box(tmp_path)
    engine_python = tmp_path / "engine-python"
    engine_python.write_text("")
    pick = lambda: [c[0][0] for c in spawn.calls]  # noqa: E731
    for configured, expected in ((str(engine_python), str(engine_python)), ("", "/pinned/python"), (str(tmp_path / "gone"), "/pinned/python")):
        _wire(al, monkeypatch, configured=configured)
        spawn = _Spawn()
        al.serve_engine_rolls(roster, spawn, lambda h: clone / "coordinator" / "bin")
        assert pick() == [expected], (configured, pick())


def test_detached_still_takes_one_argument_and_applies_an_env(monkeypatch):
    al = _load()
    seen = {}

    class Proc:
        pid = 1

    def popen(cmd, **kw):
        seen.update(kw)
        return Proc()

    monkeypatch.setattr(al.subprocess, "Popen", popen)
    monkeypatch.setattr(al, "_nice_of", lambda pid: 0)
    al.detached(["x"])
    assert "env" not in seen
    al.detached(["x"], env={"A": "1"})
    assert seen["env"] == {"A": "1"}


def test_link_pass_serves_rolls_before_refreshing_copies(tmp_path, monkeypatch):
    al, (home, clone, roster) = _load(), _box(tmp_path)
    order = []
    monkeypatch.setattr(al, "serve_engine_rolls", lambda *a, **k: order.append("serve"))
    monkeypatch.setattr(al, "refresh_installed_copies", lambda r: order.append("refresh"))
    monkeypatch.setattr(al, "replay_deferred_hosts", lambda r, say=None: order.append("replay"))
    monkeypatch.setattr(al, "run", lambda **kw: SimpleNamespace(spawned=[], skipped=[], pending=[]))
    monkeypatch.setattr(al, "spawn_lines", lambda s: [])
    al.link_pass(roster=roster)
    assert order == ["serve", "refresh", "replay"]
