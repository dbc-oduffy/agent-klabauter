import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix.adapters import grok


@pytest.fixture(autouse=True)
def root_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)


def write_summary(home, cwd, sid, kind):
    path = grok.session_updates_path(home, cwd, sid).with_name("summary.json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"info": {"cwd": cwd, "id": sid}, "session_kind": kind,
                                "parent_session_id": "common-fork-ancestor"}))


@pytest.mark.parametrize("kind", ["subagent", "subagent_fork", "subagent_resume"])
def test_live_root_survives_discovery_and_child_cannot_receive_or_listen(tmp_path, monkeypatch, kind):
    cwd = str(tmp_path)
    monkeypatch.chdir(tmp_path)
    for sid, session_kind in (("user-fork", "headless"), ("child", kind)):
        write_summary(tmp_path, cwd, sid, session_kind)
    rows = [{"cwd": cwd, "pid": os.getpid(), "session_id": sid} for sid in ("user-fork", "child")]
    (tmp_path / "active_sessions.json").write_text(json.dumps(rows))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned during discovery or delivery"))
    assert [p["target"] for p in grok.discover_peers(tmp_path)] == ["user-fork"]
    assert grok.own_session(tmp_path, start=os.getpid())["target"] == "user-fork"
    assert "not handed off" in asyncio.run(grok.deliver("child", cwd, "hello", home=tmp_path))
    grok.serve_inbox("child", tmp_path)
    assert not (tmp_path / "unimatrix-inbox").exists()


@pytest.mark.parametrize("key,value", [("COORDINATOR_AGENT_WORKER", "1"),
                                       ("COORDINATOR_AGENT_ROLE", "reviewer"),
                                       ("COORDINATOR_PARENT_SESSION_ID", "parent")])
def test_worker_wrapper_runs_grok_without_a_listener_or_peer_state(tmp_path, monkeypatch, key, value):
    spec = importlib.util.spec_from_file_location("grok_worker_launch", BIN / "grok-coordinator.py")
    wrapper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wrapper)
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(wrapper, "grok_binary", lambda: "grok")
    monkeypatch.setattr(wrapper, "sweep_tmp_sessions", lambda *a: 0)
    monkeypatch.setattr(wrapper, "bind_kill_on_close", lambda pid: None)
    monkeypatch.setattr(wrapper.threading, "Thread", lambda *a, **kw: pytest.fail("worker created a watcher"))
    calls = []
    class Child:
        pid = os.getpid()
        def wait(self):
            return 7
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: calls.append(argv) or Child())
    assert wrapper.run_interactive([]) == 7 and len(calls) == 1
    assert grok.record_launch(tmp_path, '{"session_id":"worker"}', str(tmp_path)) is None
    assert list(tmp_path.iterdir()) == []


def test_coordinator_headless_workers_do_not_opt_into_the_grok_registry():
    from coordinator_core.codex_runner.identity_env import independent_child_env
    parent = {"GROK_TRACK_HEADLESS": "1"}
    assert "GROK_TRACK_HEADLESS" not in independent_child_env(parent, provider="xai", role="worker")
    assert parent["GROK_TRACK_HEADLESS"] == "1"


@pytest.mark.spawns_process
def test_tracked_live_worker_pid_without_summary_is_excluded(tmp_path, monkeypatch):
    pytest.importorskip("psutil")
    holder = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                              env={**os.environ, "COORDINATOR_AGENT_ROLE": "worker"},
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        cwd = str(tmp_path)
        write_summary(tmp_path, cwd, "root", "headless")
        rows = [{"session_id": "worker", "pid": holder.pid, "cwd": cwd},
                {"session_id": "root", "pid": os.getpid(), "cwd": cwd}]
        (tmp_path / "active_sessions.json").write_text(json.dumps(rows))
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned inspecting live holder"))
        assert [p["target"] for p in grok.discover_peers(tmp_path)] == ["root"]
        assert "not handed off" in asyncio.run(grok.deliver("worker", cwd, "hello", home=tmp_path))
        assert not (tmp_path / "unimatrix-inbox").exists()
    finally:
        holder.communicate(timeout=5)


_INSTALL_CMD = "python scripts/setup.py --i-am-agent"


def _load_install():
    spec = importlib.util.spec_from_file_location("unimatrix_install_grok_enroll", BIN / "unimatrix-install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _plugin_source(plugin):
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "coordinator"}', encoding="utf-8")
    (plugin / "skills" / "live-peers").mkdir(parents=True)
    (plugin / "skills" / "live-peers" / "SKILL.md").write_text("---\nname: live-peers\n---\n", encoding="utf-8")
    template = plugin / "templates" / "unimatrix" / "peer-doctrine.md"
    template.parent.mkdir(parents=True)
    template.write_text("peer {SEND} {INVOKE} {SKILLS_ROOT}\n", encoding="utf-8")
    doctrine = plugin / "templates" / "global-doctrine" / "CLAUDE.md"
    doctrine.parent.mkdir(parents=True)
    doctrine.write_text("doctrine\n", encoding="utf-8")


@pytest.fixture()
def enroll_box(tmp_path, monkeypatch):
    from coordinator_core.install import host_install_grok
    ui = _load_install()
    home = tmp_path / "grok"
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("GROK_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    plugin = tmp_path / "plugin"
    _plugin_source(plugin)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setattr(host_install_grok, "default_checkouts", lambda *a, **k: [tmp_path / "engine"])
    monkeypatch.setattr(ui, "host_present", lambda host: True)
    monkeypatch.setattr(ui, "external_session_capability", lambda root: (True, "ready"))
    monkeypatch.setattr(ui, "install_scripts", lambda *a: [])
    monkeypatch.setattr(ui, "_seed_standing_doctrine", lambda *a: [])
    monkeypatch.setattr(ui, "render_peer_doctrine", lambda *a, **k: f"{ui.DOCTRINE_BEGIN}\npeer\n{ui.DOCTRINE_END}\n")
    return ui, tmp_path / "engine", home


def test_windows_shaped_grok_enrols_with_crlf_config_and_quoted_path(enroll_box, monkeypatch, tmp_path):
    ui, root, home = enroll_box
    import io
    bindir = tmp_path / "Program Files" / "grok"
    bindir.mkdir(parents=True)
    (bindir / "grok.exe").write_bytes(b"")
    monkeypatch.setenv("PATH", f'"{bindir}"{os.pathsep}{tmp_path / "nowhere"}')
    assert ui.grok_present()
    home.mkdir()
    (home / "config.toml").write_bytes(b'model = "operator-choice"\r\n')
    from coordinator_core.install import host_install_grok
    registered = host_install_grok.PluginApply(host_install_grok.PLUGIN_REGISTERED, "coordinator", ())
    monkeypatch.setattr(host_install_grok, "reconcile_plugin", lambda *a, **k: registered)
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 0, out.getvalue()
    assert "Grok runtime ready" in out.getvalue()


def test_failed_plugin_remedy_never_installs_from_the_live_root(enroll_box, monkeypatch):
    import io
    ui, root, _ = enroll_box
    from coordinator_core.install import host_install_grok
    failed = host_install_grok.PluginApply(host_install_grok.PLUGIN_FAILED, "coordinator", ())
    monkeypatch.setattr(host_install_grok, "reconcile_plugin", lambda *a, **k: failed)
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 7
    text = out.getvalue()
    assert "grok plugin uninstall coordinator --confirm" in text and _INSTALL_CMD in text
    assert "grok plugin install" not in text


def test_absent_cli_names_precondition_and_install_command(enroll_box, monkeypatch):
    import io
    ui, root, _ = enroll_box
    monkeypatch.setattr(ui, "host_present", lambda host: False)
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 7
    text = out.getvalue()
    assert "precondition missing: grok CLI absent" in text and f"install: install the Grok CLI" in text and _INSTALL_CMD in text


def test_lifecycle_unavailable_names_precondition_and_install_command(enroll_box, monkeypatch):
    import io
    ui, root, _ = enroll_box
    monkeypatch.setattr(ui, "external_session_capability", lambda r: (False, "published engine stamp is empty"))
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 7
    text = out.getvalue()
    assert "precondition missing: lifecycle unavailable: published engine stamp is empty" in text
    assert "install: update the published engine (machine-local set repos.agent_klabauter" in text


def test_malformed_trust_file_names_precondition_notes_and_install_command(enroll_box):
    import io
    ui, root, home = enroll_box
    home.mkdir()
    (home / "trusted_folders.toml").write_text("{ not valid", encoding="utf-8")
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 7
    text = out.getvalue()
    assert "precondition missing: folder trust malformed:" in text and "not valid TOML" in text
    assert "install: repair or remove" in text and _INSTALL_CMD in text


def test_unreadable_operator_file_names_the_error_and_the_repair(enroll_box):
    import io
    ui, root, home = enroll_box
    home.mkdir()
    (home / "config.toml").write_text("{ not valid", encoding="utf-8")
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 7
    text = out.getvalue()
    assert "precondition missing: TOMLDecodeError" in text and "install: repair the file named above" in text


def test_incomplete_doctrine_names_precondition_and_install_command(enroll_box, monkeypatch):
    import io
    ui, root, _ = enroll_box
    monkeypatch.setattr(ui, "_seed_standing_doctrine", lambda *a: ["host skills"])
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 7
    text = out.getvalue()
    assert "precondition missing: incomplete: host skills" in text and f"install: rerun: {_INSTALL_CMD}" in text


def test_unresolved_plugin_source_names_precondition_and_install_command(enroll_box, monkeypatch):
    import io
    ui, root, _ = enroll_box

    def unresolved(*a, **k):
        raise ui.EnrollSourceUnresolved("no source")

    monkeypatch.setattr(ui, "_enroll_source", unresolved)
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 7
    text = out.getvalue()
    assert "precondition missing: plugin source unresolved" in text and "install: pass --plugin-root" in text
