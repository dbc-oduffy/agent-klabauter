"""Tests for unimatrix-install.py: version gate, install copy, hooks, peer doctrine, platform parity."""
import functools
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_SRC = Path(__file__).resolve().parents[1] / "unimatrix-install.py"
_spec = importlib.util.spec_from_file_location("unimatrix_install", _SRC)
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)

PLATFORMS = ["win32", "darwin", "linux"]
_REAL_RENDER_PEER = ui.render_peer_doctrine
_REAL_RESOLVE = ui.resolve_engine_root
_REAL_HOST_PRESENT = ui.host_present
_REAL_SEED_STANDING_DOCTRINE = ui._seed_standing_doctrine
_REAL_PWSH_ALIAS_REMEDY = ui.pwsh_alias_remedy
_REAL_POWERSHELL_HOST = ui.powershell_host
_REAL_OPENSSH_REPORT = ui.openssh_receive_report
_REAL_PWSH = shutil.which("pwsh")  # trap: captured before fixtures narrow PATH
_REAL_IS_SCRATCH_ROOT = ui._seed().is_scratch_root


def _template_skills_root_uses():
    return Path(ui.PEER_DOCTRINE_TEMPLATE).read_text(encoding="utf-8").count("{SKILLS_ROOT}")


@functools.cache
def _registry_file():
    """The real host_registry.py, resolved once before any test repoints the installer's lookup."""
    return Path(ui._load_host_registry().__file__)


def _ship_registry(engine_root):
    """Give a fixture engine the host declaration the installer reads from an engine tree."""
    target = Path(engine_root).joinpath(*ui.HOST_REGISTRY_REL)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_registry_file(), target)


class _OsNamed:
    """`os` with another `name`, for one module's binding; the process-global `os` is untouched."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __getattr__(self, attr: str) -> object:
        return getattr(os, attr)


@pytest.fixture(autouse=True)
def _engine(monkeypatch, tmp_path):
    root = tmp_path / "engine"
    root.mkdir()
    package = root / "coordinator_core" / "session"
    package.mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("test-stamp", encoding="utf-8")
    (package / "external_registry.py").write_text("# capability fixture", encoding="utf-8")
    (package.parent / "host_hooks").mkdir(exist_ok=True)
    (package.parent / "host_hooks" / "session_context.py").write_text("# capability fixture", encoding="utf-8")
    (package.parent / "host_hooks" / "codex_lifecycle.py").write_text("# capability fixture", encoding="utf-8")
    (package.parent / "codex_status").mkdir(exist_ok=True)
    (package.parent / "codex_status" / "hook.py").write_text("# capability fixture", encoding="utf-8")
    _ship_registry(root)
    _write_stubs(_engine_bin(tmp_path))
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(root), "published-target"))
    return root


@pytest.fixture(autouse=True)
def _doctrine_beside_plugin(monkeypatch, tmp_path):
    # agent-klabauter carries no global-doctrine/ tree: a minimal one beside a stand-in plugin root keeps installs complete.
    doc = tmp_path / "std-doctrine" / "global-doctrine"
    (doc / "rules").mkdir(parents=True)
    (doc / "AGENTS.md").write_text("# doctrine\n", encoding="utf-8", newline="")
    (doc / "rules" / "rules.md").write_text("- a rule\n", encoding="utf-8", newline="")
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "std-doctrine" / "coordinator")
    skills = tmp_path / "std-doctrine" / "skills"
    (skills / "required").mkdir(parents=True)
    (skills / "required" / "SKILL.md").write_text("# required\n", encoding="utf-8")
    (skills / "codex-core-skills.txt").write_text("required\n", encoding="utf-8")
    monkeypatch.setattr(ui, "SKILLS_ROOT", skills)


@pytest.fixture(autouse=True)
def _no_real_home_authorized_keys(monkeypatch, tmp_path):
    # --install rewrites ~/.ssh/authorized_keys by default: an unisolated test is redirected to a scratch file.
    real = (Path.home() / ".ssh" / "authorized_keys").resolve()
    scratch = tmp_path / "autouse-authorized_keys"
    original = ui.rewrite_forced_interpreters

    def guarded(path, interpreter):
        return original(scratch if Path(path).resolve() == real else path, interpreter)

    monkeypatch.setattr(ui, "rewrite_forced_interpreters", guarded)


@pytest.fixture(autouse=True)
def _startup_folder_under_tmp(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))


@pytest.fixture(autouse=True)
def _no_real_vibe_home(monkeypatch, tmp_path):
    # --uninstall walks VIBE_HOME/plugins: an unisolated test would read the box's real ~/.vibe.
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "autouse-vibe-home"))


@pytest.fixture(autouse=True)
def _no_real_scheduler(monkeypatch):
    monkeypatch.setattr(ui, "run_schtasks", lambda *a: None)
    fake = _FakeWinreg()
    monkeypatch.setattr(ui, "_winreg", lambda: fake)


@pytest.fixture(autouse=True)
def _hosts_present_and_no_real_powershell(monkeypatch):
    # Every host counts as installed and no PowerShell is spawned unless a test restores the real predicate.
    monkeypatch.setattr(ui, "host_present", lambda host: True)
    monkeypatch.setattr(ui, "pwsh_alias_remedy", lambda *a, **k: None)
    monkeypatch.setattr(ui, "powershell_host", lambda *a, **k: None)
    monkeypatch.setattr(ui, "openssh_receive_report", lambda *a, **k: 0)


@pytest.fixture(autouse=True)
def _pytest_tmp_roots_are_not_scratch(monkeypatch):
    # pytest's tmp_path sits under the system temp dir, which the seeder's scratch predicate refuses.
    monkeypatch.setattr(ui._seed(), "is_scratch_root", lambda path: False)


@pytest.fixture(autouse=True)
def _no_real_launchctl_ps_or_pin(monkeypatch):
    monkeypatch.setattr(ui, "run_launchctl", lambda *a: None)
    monkeypatch.setattr(ui._lib("unimatrix_relay_sessions"), "ps_snapshot", lambda *a, **k: "")
    monkeypatch.setattr(ui, "_pin_value", lambda: None)
    monkeypatch.setattr(ui, "_pin_raw", lambda: __file__)  # a live pin file: record_python_pin writes nothing
    monkeypatch.setattr(ui, "_write_pin", lambda interp: pytest.fail("machine-local write outside a pin test"))


_REAL_LINK_GROK = ui.link_grok_local_bin


@pytest.fixture(autouse=True)
def _no_real_grok_link(monkeypatch):
    monkeypatch.setattr(ui, "link_grok_local_bin", lambda *a, **k: "skipped")


@pytest.fixture(autouse=True)
def native_plugins(monkeypatch):
    """A fake native agy and grok CLI for every test: nothing spawns the real binaries on this box.

    `agy` holds the staged trees natively registered; the default is an absent CLI (status deferred) until a test
    sets `agy_status`. `grok_status` is what reconcile_plugin reports.
    """
    from coordinator_core.install import host_install_agy as hia
    from coordinator_core.install import host_install_grok as hig
    state = types.SimpleNamespace(agy=[], grok=[], registered=set(), agy_status=hia.PLUGIN_DEFERRED,
                                  grok_status=hig.PLUGIN_CURRENT, agy_cli=False)

    def register(tree=None, *, check=False, **kw):
        tree = Path(tree)
        state.agy.append((tree, check))
        if not state.agy_cli:
            return hia.PluginRegistration(state.agy_status, tree, ("agy CLI absent",) if state.agy_status == hia.PLUGIN_DEFERRED else ())
        if tree in state.registered:
            return hia.PluginRegistration(hia.PLUGIN_CURRENT, tree)
        if check:
            return hia.PluginRegistration(hia.PLUGIN_WOULD_REGISTER, tree)
        if state.agy_status == hia.PLUGIN_FAILED:
            return hia.PluginRegistration(hia.PLUGIN_FAILED, tree, ("native registration not effective: disabled",))
        state.registered.add(tree)
        return hia.PluginRegistration(hia.PLUGIN_REGISTERED, tree)

    def reconcile(source, *, check=False, **kw):
        state.grok.append((Path(source), check))
        return hig.PluginApply(state.grok_status, "coordinator", ("moved source",) if state.grok_status == hig.PLUGIN_FAILED else ())

    monkeypatch.setattr(hia, "register_plugin", register)
    monkeypatch.setattr(hig, "reconcile_plugin", reconcile)
    return state


_HOST_ROOT_VARIABLES = (("VIBE_HOME", "vibe"), ("CODEX_HOME", "codex"), ("GROK_HOME", "grok"),
                        ("CLAUDE_HOME", "claude"), ("XDG_CONFIG_HOME", "config"))


@pytest.fixture(autouse=True)
def _host_roots_are_disposable(monkeypatch, tmp_path):
    """Every host root names a disposable profile, so an install or uninstall that reaches a root never touches
    the account's real one whether the variable is inherited or unset by the test."""
    for variable, name in _HOST_ROOT_VARIABLES:
        monkeypatch.setenv(variable, str(tmp_path / "host-roots" / name))


@pytest.fixture(autouse=True)
def _no_real_process_table(monkeypatch):
    """A run that does not inject `daemon_ps`/`relay_ps` sees an empty process table, so a router or relay live on
    the host is never selected and signalled."""
    monkeypatch.setattr(ui, "ps_nice_snapshot", lambda *a, **k: "")


_REAL_MAIN = ui.main


@pytest.fixture(autouse=True)
def _full_install_unless_plain(monkeypatch, request):
    """Legacy tests exercise the full host and autolink install: a bare `--install` gets every host and --autolink
    spelled out. A test named `test_plain_install_*` drives the real defaults."""
    if request.node.name.startswith("test_plain_install_"):
        return

    def full(argv=None, *a, **k):
        argv = list(argv or [])
        if "--install" in argv:
            if "--hosts" not in argv:
                argv += ["--hosts", "codex,agy,grok"]
            if "--autolink" not in argv:
                argv.append("--autolink")
        return _REAL_MAIN(argv, *a, **k)

    monkeypatch.setattr(ui, "main", full)




def test_mistral_install_and_uninstall_preserve_user_hooks(tmp_path, monkeypatch):
    home = _home(monkeypatch, tmp_path)
    profile = home / "Vibe Profile"
    monkeypatch.setenv("VIBE_HOME", str(profile))
    profile.mkdir()
    user_hooks = profile / "hooks.toml"
    original = b'[[hooks]]\r\nname="mine"\r\ntype="pre_agent"\r\ncommand="true"\r\n'
    user_hooks.write_bytes(original)
    source = _engine_bin(tmp_path)
    for name in (ui.VIBE_DRAIN, ui.VIBE_BOOT):
        shutil.copy2(_SRC.with_name(name), source / name)
    dest = tmp_path / "installed scripts"
    args = ["--install", "--hosts", "mistral"]
    for expected in ("created", "present"):
        rc, out = _run(args, None, dest, tmp_path / "agy.json")
        assert rc == 0 and f"Vibe receive plugin {expected}" in out
    plugin = profile / "plugins" / "unimatrix-receive"
    manifest = json.loads((plugin / "plugin.json").read_bytes())
    assert manifest["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    hooks = tomllib.loads((plugin / "ai.mistral.vibe" / "hooks.toml").read_text())["hooks"]
    pin = ui.forced_command_interpreter()
    def booted(script, *args):
        return ui._hook_command(dest, ui.VIBE_BOOT, dest / script, *args, interpreter=pin)

    assert hooks == [{"name": "unimatrix-receive", "type": "pre_agent", "command": booted(ui.VIBE_DRAIN)},
                     {"name": "unimatrix-session-start", "type": "session_start",
                      "command": booted(ui.VIBE_SESSIONSTART_SCRIPT)},
                     {"name": "unimatrix-status", "type": "pre_agent",
                      "command": booted(ui.VIBE_SESSIONSTART_SCRIPT, "--status")},
                     {"name": "unimatrix-receive-tool", "type": "post_tool", "command": booted(ui.VIBE_DRAIN)},
                     {"name": "unimatrix-guard", "type": "pre_tool", "match": ui.VIBE_TOOL_MATCHER,
                      "command": booted(ui.GUARD_SCRIPT, "--host", "mistral")}]
    assert not any("--engine-root" in row["command"] for row in hooks)
    assert all("strict" not in row for row in hooks)
    assert (dest / "vibe-status-companion.py").is_file()
    assert (dest / ui.VIBE_DRAIN).read_bytes() == (source / ui.VIBE_DRAIN).read_bytes()
    assert (dest / ui.VIBE_SESSIONSTART_SCRIPT).is_file()
    rc, out = _run(["--uninstall", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    assert rc == 0 and "Vibe receive plugin removed" in out
    assert not plugin.exists()
    assert user_hooks.read_bytes() == original


@pytest.mark.parametrize("layout", ["checkout", "flat"])
def test_plain_install_muse_hooks_merge_and_uninstall(tmp_path, monkeypatch, layout):
    _bare_env(monkeypatch, tmp_path)
    settings = tmp_path / "coordinator private profile"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(ui, "reap_stale_relays", lambda *args, **kwargs: ([], [], []))
    path = tmp_path / "config" / "muse" / "settings.json"
    path.parent.mkdir(parents=True)
    foreign = {"matcher": "", "hooks": [{"type": "command", "command": "my-muse-hook"}]}
    original = {"schema_version": 1, "settings_extra": {"enabled": True}, "hooks": {"Stop": [foreign],
                "UserPromptSubmit": [foreign]}}
    path.write_text(json.dumps(original))
    src = _SRC.with_name(ui.MUSE_DRAIN)
    engine = src.parents[2]
    if layout == "flat":
        engine = tmp_path / "published"
        ui.install_scripts(src.parent, engine / "bin")
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(engine), "test-engine"))
    dest = tmp_path / "with spaces" / "unimatrix"
    args = ["--install", "--hosts", "muse"]

    def main(args):
        stdout = io.StringIO()
        rc = ui.main(args, dest_dir=dest, out=stdout, router_live=lambda *_: False)
        assert rc == 0, stdout.getvalue()

    main(args)
    installed = json.loads(path.read_text())
    def muse_hook_command(script, *words):
        if os.name == "nt":
            return subprocess.list2cmdline([str(ui.forced_command_interpreter()), str(dest / script), *words])
        return ui._hook_command(dest, script, *words, interpreter=ui.forced_command_interpreter())

    command = muse_hook_command(ui.MUSE_DRAIN, "--settings-home", settings.resolve())
    wanted = {"matcher": "", "hooks": [{"type": "command", "command": command}]}
    assert (dest / ui.MUSE_DRAIN).read_bytes() == src.read_bytes()
    sid = "aa001122-3344-4567-8abc-0123456789ab"
    native = tmp_path / "data" / "muse" / "runtime" / "muse" / "sessions"
    native.mkdir(parents=True)
    (native / f"{sid}.json").write_text(json.dumps({"schema_version": 1, "session_id": sid,
        "target_eligibility": "message_capable", "process_generation_hint": f"pid={os.getpid()}"}))
    bindir = tmp_path / "muse-bin"
    bindir.mkdir()
    listing = json.dumps({"sessions": [{"sessionId": sid, "openedBy": "tui"}]})
    if os.name == "nt":
        (bindir / "muse.cmd").write_text("@echo off\necho " + listing + "\n")
    else:
        muse = bindir / "muse"
        muse.write_text("#!/bin/sh\nprintf '%s\\n' '" + listing + "'\n")
        muse.chmod(0o700)
    env = {**os.environ, "MUSE_SESSION_ID": sid, "MUSE_THREAD_ID": sid,
           "XDG_DATA_HOME": str(tmp_path / "data"), "PATH": str(bindir)}
    for key in ("COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE"):
        env.pop(key, None)
    del env["COORDINATOR_SETTINGS_HOME"]

    # trap: the hook command is bash/pwsh-neutral (single-quoted words); cmd.exe, which shell=True runs on
    # Windows, splits it at every space.
    argv_shell = None
    if os.name == "nt":
        if not _REAL_PWSH:
            pytest.skip("pwsh not installed")
        argv_shell = [_REAL_PWSH, "-NoProfile", "-NonInteractive", "-Command"]

    def fire(event):
        handler = installed["hooks"][event][-1]["hooks"][0]["command"]
        if argv_shell:
            return subprocess.run([*argv_shell, handler], env=env, input=json.dumps(
                {"session_id": sid, "hook_event_name": event}), capture_output=True, text=True, check=True).stdout
        return subprocess.run(handler, shell=True, env=env, input=json.dumps(
            {"session_id": sid, "hook_event_name": event}), capture_output=True, text=True, check=True).stdout

    fire("SessionStart")
    owner = settings / "unimatrix" / "muse-legs" / f"{sid}.json"
    row = json.loads(owner.read_bytes())
    owner.with_suffix(".queue").write_text(json.dumps(
        {**row, "id": "bb001122-3344-4567-8abc-0123456789ab", "text": "private-nonce", "from": "test"}))
    assert "private-nonce" in json.loads(fire("UserPromptSubmit"))["hookSpecificOutput"]["additionalContext"]
    fire("SessionEnd")
    assert not owner.exists()
    guard_command = muse_hook_command(ui.GUARD_SCRIPT, "--host", "muse")
    guard = {"matcher": ui.MUSE_TOOL_MATCHER, "hooks": [{"type": "command", "command": guard_command}]}
    assert "--engine-root" not in guard_command and str(engine) not in guard_command
    assert installed["hooks"] == {"SessionStart": [wanted], "UserPromptSubmit": [foreign, wanted],
                                  "PostToolUse": [wanted], "PreLLMCall": [wanted], "SessionEnd": [wanted],
                                  "PreToolUse": [guard],
                                  "Stop": [foreign]}
    stamp = path.stat().st_mtime_ns
    main(args)
    assert path.stat().st_mtime_ns == stamp
    main(["--uninstall", "--hosts", "muse"])
    assert json.loads(path.read_text()) == original
    stamp = path.stat().st_mtime_ns
    main(["--uninstall", "--hosts", "muse"])
    assert path.stat().st_mtime_ns == stamp


def test_muse_guard_group_is_written_once_beside_the_workflow_handler_and_removed_on_uninstall(tmp_path):
    dest = tmp_path / "unimatrix"
    dest.mkdir()
    (dest / ui.MUSE_DRAIN).touch()
    path = tmp_path / "settings.json"
    workflow = {"matcher": "workflow", "hooks": [{"type": "command", "command": "muse-workflow-bind"}]}
    original = {"hooks": {"PreToolUse": [workflow]}}
    path.write_text(json.dumps(original))
    assert ui.seed_muse_hooks(path, dest) == "written"
    assert ui.seed_muse_hooks(path, dest) == "present"
    groups = json.loads(path.read_text())["hooks"]["PreToolUse"]
    owned = [g for g in groups if g != workflow]
    assert groups[0] == workflow and len(owned) == 1
    assert owned[0]["matcher"] == ui.MUSE_TOOL_MATCHER
    command = owned[0]["hooks"][0]["command"]
    assert ui.GUARD_SCRIPT in command and "--host muse" in command.replace("'", "")
    assert str(dest) in command and "--engine-root" not in command
    assert ui.seed_muse_hooks(path, dest, uninstall=True) == "removed"
    assert json.loads(path.read_text()) == original


def _aliased_settings(tmp_path):
    """The new settings home, the legacy name linked to it, and a folder of somebody else's."""
    home = tmp_path / "home"
    dest = home / ".agent-coordinator-settings" / "unimatrix"
    dest.mkdir(parents=True)
    alias = home / ui.LEGACY_SETTINGS_DIRNAME
    try:
        alias.symlink_to(dest.parent, target_is_directory=True)
    except OSError:
        pytest.skip("this account may not create links")
    separate = tmp_path / "other" / "settings" / "unimatrix"
    separate.mkdir(parents=True)
    return dest, alias / "unimatrix", separate


def test_muse_rows_written_under_the_legacy_settings_name_are_replaced_not_doubled(tmp_path):
    dest, legacy, separate = _aliased_settings(tmp_path)
    (dest / ui.MUSE_DRAIN).write_text("")
    path = tmp_path / "settings.json"

    def row(root, script, *args):
        return {"matcher": "", "hooks": [{"type": "command", "command": ui._hook_command(root, script, *args)}]}

    foreign = row(separate, ui.MUSE_DRAIN)
    path.write_text(json.dumps({"hooks": {
        "UserPromptSubmit": [foreign, row(legacy, ui.MUSE_DRAIN, "--settings-home", str(legacy.parent))],
        "PreToolUse": [row(legacy, ui.GUARD_SCRIPT, "--host", "muse")]}}))
    assert ui.seed_muse_hooks(path, dest) == "written"
    hooks = json.loads(path.read_text())["hooks"]
    assert ui.LEGACY_SETTINGS_DIRNAME not in json.dumps(hooks["PreToolUse"])
    assert [len(hooks[e]) for e in ("PreToolUse", "UserPromptSubmit", "PostToolUse")] == [1, 2, 1]
    assert foreign in hooks["UserPromptSubmit"]
    assert ui.seed_muse_hooks(path, dest) == "present"


def test_codex_owns_a_handler_written_under_the_legacy_settings_name(tmp_path):
    dest, legacy, separate = _aliased_settings(tmp_path)
    for root, owned in ((dest, True), (legacy, True), (separate, False)):
        for command in (ui._hook_command(root, ui.GUARD_SCRIPT, "--host", "codex"),
                        ui._neutral_command([sys.executable, root / ui.HOOK_RUNNER_SCRIPT, "--event", "PreToolUse",
                                             "--", root / ui.GUARD_SCRIPT, "--host", "codex"])):
            script = ui._codex_handler_script({"type": "command", "command": command}, dest)
            assert (script == ui.GUARD_SCRIPT) is owned, command


def test_muse_hooks_preserve_foreign_same_name_and_reject_malformed(tmp_path):
    dest = tmp_path / "unimatrix"
    dest.mkdir()
    (dest / ui.MUSE_DRAIN).touch()
    path = tmp_path / "settings.json"
    foreign = {"type": "command", "command": ui._hook_command(tmp_path / "foreign", ui.MUSE_DRAIN)}
    ours = {"type": "command", "command": ui._hook_command(dest, ui.MUSE_DRAIN)}
    path.write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "x", "hooks": [ours, foreign]}]}}))
    ui.seed_muse_hooks(path, dest)
    ui.seed_muse_hooks(path, dest, uninstall=True)
    assert json.loads(path.read_text()) == {"hooks": {"SessionStart": [{"matcher": "x", "hooks": [foreign]}]}}
    path.write_text('{"hooks":{"UserPromptSubmit":{}}}')
    before = path.read_bytes()
    with pytest.raises(ValueError, match="UserPromptSubmit"):
        ui.seed_muse_hooks(path, dest)
    assert path.read_bytes() == before


def _run(argv, text, dest=None, hooks=None):
    buf = io.StringIO()
    rc = ui.main(argv, version_text=text, dest_dir=dest, out=buf, hooks_path=hooks)
    return rc, buf.getvalue()


def _write_stubs(src, router_text="# stub PipeServer\n"):
    for n in ui.VENDORED_SCRIPTS:
        (src / n).write_text(router_text if n == ui.ROUTER_SCRIPT else "# stub\n", encoding="utf-8")


def _engine_bin(tmp_path, name="engine"):
    """The scripts directory of the fixture engine root (`tmp_path/<name>`): where --install sources from."""
    src = tmp_path / name / "coordinator" / "bin"
    src.mkdir(parents=True, exist_ok=True)
    return src


def _stub_src(monkeypatch, tmp_path):
    src = _engine_bin(tmp_path)
    _write_stubs(src)
    monkeypatch.setattr(ui, "__file__", str(src / "unimatrix-install.py"))
    return src


def test_range_constant_and_scripts():
    assert ui.VERIFIED_RANGE == ((2, 1, 300), (2, 2, 0))
    assert ui.VENDORED_SCRIPTS == (
        "unimatrix-bridge.py",
        "unimatrix-relay.py",
        "unimatrix-rekey.py",
        "unimatrix-inbox.py",
        "unimatrix-roster.py",
        "unimatrix-peer-contract.py",
        "unimatrix-local-transport.py",
        "unimatrix-peer-codex.py",
        "unimatrix-codex-launch.py",
        "unimatrix-peer-agy.py",
        "unimatrix-peer-grok.py",
        "unimatrix-grok-session-claim.py",
        "unimatrix-agy-leg.py",
        "unimatrix-agy-doorbell.py",
        "unimatrix-agy-sidecar.py",
        "unimatrix-peer-router.py",
        "unimatrix-agy-hook-pretool.py",
        "unimatrix-agy-hook-launch.py",
        "unimatrix-agy-hook-sessionstart.py",
        "unimatrix-codex-hook-sessionstart.py",
        "unimatrix-vibe-hook-sessionstart.py",
        "vibe-status-companion.py",
        "unimatrix-host-guard.py",
        "unimatrix-hook-run.py",
        "coordinator-external-session.py",
        "unimatrix-codex-hook-mcp.py",
        "unimatrix-doctrine-seed.py",
        "unimatrix-autolink.py",
        "unimatrix-inbound-gate.py",
        "unimatrix-liveness.py",
        "unimatrix-mirror-all.py",
        "unimatrix-reshape.py",
        "unimatrix-membership.py",
        "unimatrix-doctor.py",
        "unimatrix-pair.py",
        "unimatrix-install.py",
        "unimatrix-file.py",
        "unimatrix-file-relay.py",
        "unimatrix-passphrase.py",
        "unimatrix-control.py",
        "unimatrix-tui-status-launch.py",
        "headless-em-launch.py",
    )
    assert "session_detach.py" in ui.VENDORED_LIB


def test_publish_list_names_the_membership_scripts():
    targets = ui._BIN_DIR.parents[1] / "setup" / "publish-targets.portable"
    if not targets.exists():
        pytest.skip(f"{targets} absent: publish targets are not part of this tree")
    line = next((l for l in targets.read_text(encoding="utf-8").splitlines()
                 if l.startswith("agent-klabauter-coordinator-bin|")), None)
    if line is None:
        pytest.skip("publish-targets.portable has no agent-klabauter-coordinator-bin row")
    names = set(line.split("|")[6].split(","))
    assert {"unimatrix-membership.py", "unimatrix-doctor.py", "unimatrix-pair.py"} <= names


def test_vendored_scripts_cover_real_autolink_closure():
    closure = ui.script_closure(ui._BIN_DIR)
    assert ui.AUTOLINK_SCRIPT in closure
    assert {"unimatrix-roster.py", "unimatrix-mirror-all.py", "unimatrix-reshape.py"} <= closure
    assert closure <= set(ui.VENDORED_SCRIPTS) | set(ui.OPTIONAL_SCRIPTS)


def test_install_seeds_closure_script_outside_vendored_list(monkeypatch, tmp_path):
    src = _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    (src / "unimatrix-autolink.py").write_text("# runs unimatrix-newpiece.py\n", encoding="utf-8")
    assert _run(["--install"], "2.1.316", tmp_path / "d")[0] != 0
    (src / "unimatrix-newpiece.py").write_text("# new\n", encoding="utf-8")
    assert _run(["--install"], "2.1.316", tmp_path / "d")[0] == 0
    assert (tmp_path / "d" / "unimatrix-newpiece.py").is_file()


def test_parse_version():
    assert ui.parse_version("2.1.316 (Claude Code)") == (2, 1, 316)
    with pytest.raises(RuntimeError, match="no semver in `claude --version` output"):
        ui.parse_version("garbage")


@pytest.mark.parametrize(
    "text,status",
    [
        ("2.1.300 (Claude Code)", "ok"),
        ("2.1.316 (Claude Code)", "ok"),
        ("2.1.999 (Claude Code)", "ok"),
        ("2.1.299 (Claude Code)", "refuse"),
        ("2.2.0 (Claude Code)", "refuse"),
        ("3.0.0 (Claude Code)", "refuse"),
        ("1.9.9 (Claude Code)", "refuse"),
    ],
)
def test_check_version_boundaries(text, status):
    assert ui.check_version(text, False)[0] == status


def test_force_turns_refusal_into_warn():
    status, msg = ui.check_version("2.2.0", True)
    assert status == "warn" and msg.startswith("WARN")
    assert ui.check_version("2.1.316", True)[0] == "ok"


@pytest.mark.parametrize("plat", PLATFORMS)
def test_main_check_mode_per_platform(monkeypatch, plat):
    monkeypatch.setattr(sys, "platform", plat)
    rc, out = _run([], "2.1.316 (Claude Code)")
    assert rc == 0 and "in verified range" in out
    rc, out = _run([], "2.2.0 (Claude Code)")
    assert rc != 0 and "REFUSE" in out
    rc, out = _run(["--force"], "2.2.0 (Claude Code)")
    assert rc == 0 and "WARN" in out


def test_unparseable_version_refuses():
    rc, out = _run([], "nonsense")
    assert rc != 0 and "no semver" in out


@pytest.mark.parametrize("plat", PLATFORMS)
def test_install_copies_scripts_and_prints_rc_notice(monkeypatch, tmp_path, plat):
    monkeypatch.setattr(sys, "platform", plat)
    _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    rc, out = _run(["--install"], "2.1.316", dest, tmp_path / "gemini" / "hooks.json")
    assert rc == 0
    assert "/rc" in out and out.index("/rc") < out.index("installed")
    assert sorted(p.name for p in dest.iterdir() if p.is_file()) == sorted(ui.VENDORED_SCRIPTS)
    assert [p.name for p in (dest / "lib").iterdir()] == [ui.HOST_REGISTRY_REL[-1]]


def test_install_prints_authorized_keys_line_with_absolute_paths(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    rc, out = _run(["--install"], "2.1.316", dest, tmp_path / "gemini" / "hooks.json")
    assert rc == 0
    line = [l for l in out.splitlines() if "restrict,command=" in l][0]
    assert f"{ui.forced_command_interpreter()} {dest / 'unimatrix-relay.py'}\" ssh-ed25519" in line
    assert Path(ui.forced_command_interpreter()).is_absolute()


def test_authorized_keys_line_windows_form(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    line = ui.authorized_keys_line(r"\Users\me\unimatrix", interpreter=r"\Python312\python.exe")
    assert line.startswith(r'restrict,command="\Python312\python.exe \Users\me\unimatrix')
    assert line.endswith(r'unimatrix-relay.py" ssh-ed25519 <key-body> unimatrix')


def test_authorized_keys_line_escapes_quotes_for_paths_with_spaces():
    line = ui.authorized_keys_line("/home/a b/unimatrix", interpreter="/usr/bin/python3")  # abs-path-ok: synthetic unimatrix path with a space, never opened
    assert line.startswith('restrict,command="/usr/bin/python3 \\"')
    assert 'unimatrix-relay.py\\"" ssh-ed25519' in line


def test_macos_prefers_homebrew_python_over_stub(monkeypatch, tmp_path):
    brew = tmp_path / "brew-python3"
    brew.write_text("#!/bin/sh\n")
    brew.chmod(0o755)
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(tmp_path / "absent"), str(brew)))
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(ui._lib("python_interp"), "os", _OsNamed("posix"))
    assert ui.forced_command_interpreter() == str(brew)
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(tmp_path / "absent"),))
    assert ui.forced_command_interpreter() == sys.executable
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(brew),))
    monkeypatch.setattr(sys, "platform", "linux")
    assert ui.forced_command_interpreter() == sys.executable


def test_install_refuses_outside_range_without_copying(monkeypatch, tmp_path):
    dest = tmp_path / "unimatrix"
    rc, out = _run(["--install"], "2.2.0", dest)
    assert rc != 0 and not dest.exists()
    assert "/rc" not in out


def test_install_force_outside_range_proceeds(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "unimatrix"
    rc, out = _run(["--install", "--force"], "2.2.0", dest, tmp_path / "h" / "hooks.json")
    assert rc == 0 and "WARN" in out and dest.is_dir()


def _pipeless_src(monkeypatch, tmp_path):
    src = _engine_bin(tmp_path)
    _write_stubs(src, router_text="# stub without the transport\n")
    monkeypatch.setattr(ui, "__file__", str(src / "unimatrix-install.py"))
    return src


def test_win32_pipeless_source_router_refused_nothing_copied(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    _pipeless_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    rc, out = _run(["--install"], "2.1.316", dest, tmp_path / "h" / "hooks.json")
    assert rc != 0 and not dest.exists()
    assert out.count("REFUSE") == 1 and "named-pipe" in out and "klabauter published mirror" in out
    assert "installed" not in out


def test_win32_downgrade_of_installed_pipe_router_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    _pipeless_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    dest.mkdir(parents=True)
    installed = dest / ui.ROUTER_SCRIPT
    installed.write_text("# has PipeServer\n", encoding="utf-8")
    rc, out = _run(["--install"], "2.1.316", dest, tmp_path / "h" / "hooks.json")
    assert rc != 0 and "downgrade" in out and "named-pipe" in out
    assert [p.name for p in dest.iterdir()] == [ui.ROUTER_SCRIPT]
    assert installed.read_text(encoding="utf-8") == "# has PipeServer\n"


def test_win32_pipe_capable_source_copies(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    rc, _ = _run(["--install"], "2.1.316", dest, tmp_path / "h" / "hooks.json")
    assert rc == 0 and (dest / ui.ROUTER_SCRIPT).is_file()


@pytest.mark.parametrize("plat", ["darwin", "linux"])
def test_posix_pipeless_source_router_copies(monkeypatch, tmp_path, plat):
    monkeypatch.setattr(sys, "platform", plat)
    _pipeless_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    rc, _ = _run(["--install"], "2.1.316", dest, tmp_path / "h" / "hooks.json")
    assert rc == 0 and (dest / ui.ROUTER_SCRIPT).is_file()


def test_install_missing_sources_fails(monkeypatch, tmp_path):
    _engine_bin(tmp_path, "empty")
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(tmp_path / "empty"), "empty-target"))
    rc, out = _run(["--install"], "2.1.316", tmp_path / "d", tmp_path / "h" / "hooks.json")
    assert rc != 0 and "missing" in out
    assert not (tmp_path / "h").exists()


def _hook_cmd(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY]["PreToolUse"][0]["hooks"][0]["command"]


def test_install_seeds_hooks_json_when_absent(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    hp = tmp_path / "gemini" / "config" / "hooks.json"
    rc, out = _run(["--install"], "2.1.316", dest, hp)
    assert rc == 0 and "created" in out
    entry = json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY]["PreToolUse"][0]
    assert entry["matcher"] == ui.AGY_TOOL_MATCHER
    cmd = _hook_cmd(hp)
    assert _fwd(sys.executable) in cmd and _fwd(dest / ui.AGY_HOOK_SCRIPT) in _shown(cmd)
    assert _fwd(ui._BIN_DIR) not in cmd.replace("\\", "/")


@pytest.mark.skipif(os.name != "nt", reason="executes the installed Windows command line")
@pytest.mark.parametrize("initial", ["fresh", "legacy-current", "legacy-old-root"])
def test_windows_agy_install_repairs_legacy_command_quoting(monkeypatch, tmp_path, _engine, initial):
    source = _stub_src(monkeypatch, tmp_path)
    (source / ui.AGY_HOOK_SCRIPT).write_text(
        "import json, sys; print(json.dumps(sys.argv[1:]))\n", encoding="utf-8"
    )
    dest = tmp_path / "installed scripts"
    hooks = tmp_path / "hooks.json"
    personal = b'"personal": { "command": "my-hook" }'
    document = b"{" + personal
    if initial != "fresh":
        old_root = _engine if initial == "legacy-current" else _engine.with_name("previous engine")
        with monkeypatch.context() as legacy:
            legacy.setattr(ui, "os", _OsName("posix"))
            if initial == "legacy-old-root":
                legacy.setattr(ui, "_engine_args", lambda root: ("--engine-root", _fwd(root)))
            entry = ui.agy_hook_entry(dest, old_root, sys.executable)
        assert all("'" in command for command in _agy_commands(entry))
        document += b", " + json.dumps({ui.AGY_HOOK_KEY: entry}).encode("utf-8")[1:-1]
        monkeypatch.setattr(ui, "_console_python", lambda: "different-python.exe")
    hooks.write_bytes(document + b"}\n")

    args = ["--install", "--hosts", "agy"]
    rc, out = _run(args, "2.1.316", dest, hooks)
    assert rc == 0, out
    command = _hook_cmd(hooks)
    result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert json.loads(result.stdout) == []
    expected = "added" if initial == "fresh" else "updated"
    assert f"agy hook {expected}" in out
    installed = hooks.read_bytes()
    assert json.loads(installed)["personal"] == {"command": "my-hook"}
    commands = _agy_commands(json.loads(installed)[ui.AGY_HOOK_KEY])
    assert all("'" not in cmd and _fwd(sys.executable) in cmd for cmd in commands)

    rc, out = _run(args, "2.1.316", dest, hooks)
    assert rc == 0 and "agy hook present" in out, out
    assert hooks.read_bytes() == installed


def test_install_leaves_existing_key_byte_identical(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    hp = tmp_path / "hooks.json"
    raw = '{"x":1,  "unimatrix-agy-leg": {"custom": true}}'
    hp.write_text(raw, encoding="utf-8")
    rc, out = _run(["--install"], "2.1.316", tmp_path / "d", hp)
    assert rc == 0 and "present" in out
    assert hp.read_text(encoding="utf-8") == raw


def test_install_adds_only_our_key_to_existing(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    hp = tmp_path / "hooks.json"
    other = {"theirs": {"PreToolUse": [{"matcher": "a", "hooks": []}]}, "n": [1, 2, {"k": None}]}
    hp.write_text(json.dumps(other), encoding="utf-8")
    rc, out = _run(["--install"], "2.1.316", tmp_path / "d", hp)
    assert rc == 0 and "added" in out
    data = json.loads(hp.read_text(encoding="utf-8"))
    assert ui.AGY_HOOK_KEY in data
    del data[ui.AGY_HOOK_KEY]
    assert data == other


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]"])
def test_install_refuses_unreadable_hooks_json_untouched(monkeypatch, tmp_path, raw):
    _stub_src(monkeypatch, tmp_path)
    hp = tmp_path / "hooks.json"
    hp.write_text(raw, encoding="utf-8")
    rc, out = _run(["--install"], "2.1.316", tmp_path / "d", hp)
    assert rc != 0 and "REFUSE" in out
    assert hp.read_text(encoding="utf-8") == raw


def test_uninstall_removes_only_our_key(tmp_path):
    hp = tmp_path / "hooks.json"
    other = {"theirs": {"a": 1}}
    hp.write_text(json.dumps({**other, ui.AGY_HOOK_KEY: ui.agy_hook_entry(tmp_path)}), encoding="utf-8")
    rc, out = _run(["--uninstall"], None, None, hp)
    assert rc == 0 and "removed" in out
    assert json.loads(hp.read_text(encoding="utf-8")) == other
    assert (tmp_path).is_dir()


def test_uninstall_without_our_key_or_file_changes_nothing(tmp_path):
    hp = tmp_path / "hooks.json"
    rc, out = _run(["--uninstall"], None, None, hp)
    assert rc == 0 and "absent" in out and not hp.exists()
    raw = '{"theirs":   1}'
    hp.write_text(raw, encoding="utf-8")
    rc, out = _run(["--uninstall"], None, None, hp)
    assert rc == 0 and hp.read_text(encoding="utf-8") == raw


def test_uninstall_refuses_unparseable_untouched(tmp_path):
    hp = tmp_path / "hooks.json"
    hp.write_text("{bad", encoding="utf-8")
    rc, _ = _run(["--uninstall"], None, None, hp)
    assert rc != 0 and hp.read_text(encoding="utf-8") == "{bad"


def test_settings_home_derives_from_home(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setattr(ui.Path, "home", classmethod(lambda cls: tmp_path))
    assert ui.settings_home() == tmp_path / ".agent-coordinator-settings"


@pytest.mark.parametrize("plat,expect_flag", [("win32", True), ("darwin", False), ("linux", False)])
def test_probe_uses_which_and_windows_creationflags(monkeypatch, plat, expect_flag):
    monkeypatch.setattr(sys, "platform", plat)
    monkeypatch.setattr(ui.shutil, "which", lambda name: "/x/claude.cmd")
    seen = {}

    class R:
        stdout = "2.1.316 (Claude Code)\n"

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return R()

    monkeypatch.setattr(ui.subprocess, "run", fake_run)
    assert ui.probe_claude_version().startswith("2.1.316")
    assert seen["cmd"] == ["/x/claude.cmd", "--version"]
    assert ("creationflags" in seen["kw"]) is expect_flag


def test_probe_missing_claude(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(ui.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="claude not found"):
        ui.probe_claude_version()


@pytest.mark.parametrize("plat,name", [("linux", "claude"), ("darwin", "claude"), ("win32", "claude.exe")])
def test_probe_finds_claude_in_local_bin_when_path_lacks_it(monkeypatch, tmp_path, plat, name):
    home = _home(monkeypatch, tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(sys, "platform", plat)
    monkeypatch.setattr(ui.shutil, "which", lambda n: None)
    exe = home / ".local" / "bin" / name
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    seen = {}

    class R:
        stdout = "2.1.316 (Claude Code)\n"

    monkeypatch.setattr(ui.subprocess, "run", lambda cmd, **kw: seen.setdefault("cmd", cmd) and R())
    assert ui.probe_claude_version().startswith("2.1.316")
    assert seen["cmd"] == [str(exe), "--version"]


def test_path_hit_wins_over_local_bin(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "claude").write_text("x")
    monkeypatch.setattr(ui.shutil, "which", lambda n: "/on/path/claude")
    assert ui.resolve_claude() == "/on/path/claude"


def test_script_name_constants_are_pinned():
    assert ui.AGY_SESSIONSTART_SCRIPT == "unimatrix-agy-hook-sessionstart.py"
    assert ui.CODEX_SESSIONSTART_SCRIPT == "unimatrix-codex-hook-sessionstart.py"
    assert ui.AGY_SESSIONSTART_SCRIPT in ui.VENDORED_SCRIPTS
    assert ui.CODEX_SESSIONSTART_SCRIPT in ui.VENDORED_SCRIPTS


def test_agy_entry_carries_pretool_and_sessionstart(tmp_path):
    entry = ui.agy_hook_entry(tmp_path)
    assert entry["PreToolUse"][0]["matcher"] == ui.AGY_TOOL_MATCHER
    handler = entry["SessionStart"][0]
    # agy's SessionStart is flat: a grouped entry makes agy reject the whole hooks.json.
    assert handler["type"] == "command" and "hooks" not in handler and "matcher" not in handler
    assert _fwd(tmp_path / ui.AGY_SESSIONSTART_SCRIPT) in _shown(handler["command"])
    assert _fwd(sys.executable) in handler["command"]


def test_agy_entry_carries_a_flat_preinvocation_handler_running_the_pretool_script(tmp_path):
    handler = ui.agy_hook_entry(tmp_path)["PreInvocation"][0]
    assert handler["type"] == "command" and "hooks" not in handler and "matcher" not in handler
    assert _fwd(tmp_path / ui.AGY_HOOK_SCRIPT) in _shown(handler["command"])
    assert "--event PreInvocation" in _shown(handler["command"])


def test_agy_seed_upgrades_entry_lacking_sessionstart(tmp_path):
    hp = tmp_path / "hooks.json"
    old = ui.agy_hook_entry(tmp_path)
    del old["SessionStart"]
    hp.write_text(json.dumps({"x": 1, ui.AGY_HOOK_KEY: old}), encoding="utf-8")
    assert ui.seed_agy_hook(hp, tmp_path) == "updated"
    data = json.loads(hp.read_text(encoding="utf-8"))
    assert data["x"] == 1 and data[ui.AGY_HOOK_KEY] == ui.agy_hook_entry(tmp_path)
    assert ui.seed_agy_hook(hp, tmp_path) == "present"


_INTERP_A = "/opt/a/python3"
_INTERP_B = "/opt/b/python3"


@pytest.fixture(autouse=True)
def _synthetic_interpreters_are_live(monkeypatch):
    real = ui._interpreter_dead
    monkeypatch.setattr(ui, "_interpreter_dead", lambda w: w not in (_INTERP_A, _INTERP_B) and real(w))


def test_agy_seed_heals_an_entry_naming_a_deleted_interpreter_and_keeps_a_live_one(tmp_path, monkeypatch):
    live = tmp_path / "live-python"
    live.write_text("", encoding="utf-8")
    dead = (tmp_path / "gone" / "python").as_posix()
    monkeypatch.setattr(ui, "_console_python", lambda: live.as_posix())
    hp = tmp_path / "hooks.json"
    hp.write_text(json.dumps({ui.AGY_HOOK_KEY: ui.agy_hook_entry(tmp_path, "/e", dead)}), encoding="utf-8")
    assert ui.seed_agy_hook(hp, tmp_path, "/e") == "updated"
    commands = _agy_commands(json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY])
    assert commands and all(c.startswith(live.as_posix() + " ") for c in commands)
    assert ui.seed_agy_hook(hp, tmp_path, "/e") == "present"


def _agy_commands(entry):
    out = []

    def walk(v):
        if isinstance(v, dict):
            if isinstance(v.get("command"), str):
                out.append(v["command"])
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(entry)
    return out


def _double_quoted(entry):
    return json.loads(json.dumps(entry).replace("'", '\\"'))


def test_agy_seed_keeps_a_working_entry_byte_identical_when_the_process_resolves_another_interpreter(tmp_path, monkeypatch):
    hp = tmp_path / "hooks.json"
    hp.write_text(json.dumps({ui.AGY_HOOK_KEY: _double_quoted(ui.agy_hook_entry(tmp_path, "/e", _INTERP_A))}, indent=2) + "\n",
                  encoding="utf-8")
    before = hp.read_bytes()
    monkeypatch.setattr(ui, "_console_python", lambda: _INTERP_B)
    assert ui.seed_agy_hook(hp, tmp_path, "/e") == "present"
    assert hp.read_bytes() == before


def test_agy_seed_argv_change_keeps_existing_interpreter_and_quoting_form(tmp_path, monkeypatch):
    hp = tmp_path / "hooks.json"
    with monkeypatch.context() as legacy:
        legacy.setattr(ui, "os", _OsName("posix"))
        old = _double_quoted(ui.agy_hook_entry(tmp_path, "/e/old", _INTERP_A))

    def with_engine(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "command" and isinstance(value, str):
                    node[key] = value + ' "--engine-root" "/e/old"'
                else:
                    with_engine(value)
        elif isinstance(node, list):
            for value in node:
                with_engine(value)

    with_engine(old)
    hp.write_text(json.dumps({ui.AGY_HOOK_KEY: old}), encoding="utf-8")
    assert any("--engine-root" in c for c in _agy_commands(json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY]))
    monkeypatch.setattr(ui, "_console_python", lambda: _INTERP_B)
    assert ui.seed_agy_hook(hp, tmp_path, "/e/new") == "updated"
    commands = _agy_commands(json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY])
    assert commands and all(c.startswith(_INTERP_A + " ") for c in commands)
    assert not any("--engine-root" in c or "/e/old" in c or "/e/new" in c for c in commands)
    assert ui.seed_agy_hook(hp, tmp_path, "/e/new") == "present"


def test_agy_seed_rerender_keeps_the_existing_interpreter_over_a_pin_and_a_path_python(tmp_path, monkeypatch):
    path_dir = tmp_path / "pathbin"
    path_dir.mkdir()
    fake = path_dir / ("python3.exe" if os.name == "nt" else "python3")
    fake.write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", str(path_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(ui, "_console_python", lambda: shutil.which("python3") or fake.as_posix())
    monkeypatch.setattr(ui, "_pin_value", lambda: "/opt/pin/python3")  # abs-path-ok: synthetic pin, never opened
    hp = tmp_path / "hooks.json"
    old = ui.agy_hook_entry(tmp_path, "/e/old", _INTERP_A)
    old["PostToolUse"] = [ui._hook_group(tmp_path, ui.AGY_HOOK_SCRIPT, ui.AGY_TOOL_MATCHER,
                                        ("--event", "PostToolUse"), _INTERP_A)]
    hp.write_text(json.dumps({ui.AGY_HOOK_KEY: old}), encoding="utf-8")
    assert ui.seed_agy_hook(hp, tmp_path, "/e/old") == "updated"
    entry = json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY]
    assert "PostToolUse" not in entry
    commands = _agy_commands(entry)
    assert commands and all(c.startswith(_INTERP_A + " ") for c in commands)
    before = hp.read_bytes()
    assert ui.seed_agy_hook(hp, tmp_path, "/e/old") == "present" and hp.read_bytes() == before


def test_agy_seed_fresh_install_writes_the_running_interpreter_not_the_pin(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "_pin_value", lambda: "/opt/pin/python3")  # abs-path-ok: synthetic pin, never opened
    hp = tmp_path / "hooks.json"
    assert ui.seed_agy_hook(hp, tmp_path, "/e") == "created"
    commands = _agy_commands(json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY])
    assert commands and all(_fwd(sys.executable) in c and "/opt/pin" not in c for c in commands)


def test_agy_entry_currency_ignores_interpreter_and_quoting_but_not_a_missing_event(tmp_path):
    want = ui.agy_hook_entry(tmp_path, "/e", _INTERP_B)
    assert ui._agy_entry_current(_double_quoted(ui.agy_hook_entry(tmp_path, "/e", _INTERP_A)), want)
    old = ui.agy_hook_entry(tmp_path, "/e", _INTERP_A)
    del old["SessionStart"]
    assert not ui._agy_entry_current(old, want)
    assert not ui._agy_entry_current(None, want)


def _os_name(monkeypatch, name):
    """The installer's `os` reporting `name`, leaving pathlib's own os.name alone."""
    import types
    monkeypatch.setattr(ui, "os", types.SimpleNamespace(**{**vars(os), "name": name}))


def test_agy_entry_on_nt_is_cmd_safe_double_quoted(tmp_path, monkeypatch):
    _os_name(monkeypatch, "nt")
    entry = ui.agy_hook_entry(tmp_path, None, _INTERP_A)
    commands = _agy_commands(entry)
    assert len(commands) == 4
    for command in commands:
        assert "'" not in command
        words = shlex.split(command)
        assert words[0] == _INTERP_A
        assert words[1] in (_fwd(tmp_path / ui.AGY_HOOK_SCRIPT), _fwd(tmp_path / ui.AGY_SESSIONSTART_SCRIPT))
        assert command == f'{_INTERP_A} ' + " ".join(f'"{w}"' for w in words[1:])
    stop = entry["Stop"][0]["command"]
    assert shlex.split(stop)[2:] == ["--event", "Stop"]


def test_cmd_safe_command_wraps_a_quoted_interpreter_line_for_cmd_c(monkeypatch):
    monkeypatch.setattr(ui, "_neutral_exe", lambda exe: "C:/Program Files/Py/python.exe")
    line = ui._cmd_safe_command(["x", "C:/e/hook.py", "--event", "Stop"])
    assert line == '""C:/Program Files/Py/python.exe" "C:/e/hook.py" "--event" "Stop""'
    monkeypatch.setattr(ui, "_neutral_exe", lambda exe: "python")
    assert ui._cmd_safe_command(["x", "a b"]) == 'python "a b"'


def test_agy_entry_on_nt_names_the_console_python_by_default(tmp_path, monkeypatch):
    _os_name(monkeypatch, "nt")
    monkeypatch.setattr(ui, "_console_python", lambda: _INTERP_B)
    assert all(c.startswith(_INTERP_B + ' "') for c in _agy_commands(ui.agy_hook_entry(tmp_path)))


def test_agy_entry_on_posix_stays_single_quoted(tmp_path, monkeypatch):
    _os_name(monkeypatch, "posix")
    commands = _agy_commands(ui.agy_hook_entry(tmp_path, None, _INTERP_A))
    assert commands and all(c.startswith(_INTERP_A + " '") and '"' not in c for c in commands)


def test_agy_entry_currency_on_nt_flags_a_single_quoted_entry_stale(tmp_path, monkeypatch):
    _os_name(monkeypatch, "posix")
    old = ui.agy_hook_entry(tmp_path, None, _INTERP_A)
    _os_name(monkeypatch, "nt")
    want = ui.agy_hook_entry(tmp_path, None, _INTERP_A)
    assert not ui._agy_entry_current(old, want)
    assert ui._agy_entry_current(want, want)
    assert ui._agy_entry_current(_double_quoted(old), want)


def test_agy_seed_on_nt_rewrites_a_single_quoted_entry_cmd_safe(tmp_path, monkeypatch):
    interp = tmp_path / "python3"
    interp.write_text("", encoding="utf-8")
    _os_name(monkeypatch, "posix")
    hp = tmp_path / "hooks.json"
    hp.write_text(json.dumps({ui.AGY_HOOK_KEY: ui.agy_hook_entry(tmp_path, None, _fwd(interp))}), encoding="utf-8")
    _os_name(monkeypatch, "nt")
    assert ui.seed_agy_hook(hp, tmp_path) == "updated"
    commands = _agy_commands(json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY])
    assert commands and all("'" not in c and c.startswith(_fwd(interp) + ' "') for c in commands)
    assert ui.seed_agy_hook(hp, tmp_path) == "present"


def test_skills_root_resolves_the_pointers_coordinator_skills_dir(tmp_path, monkeypatch):
    pointer = tmp_path / "doe"
    (pointer / "coordinator" / "skills").mkdir(parents=True)
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(pointer), ["pointer-file"]))
    found, detail = ui.resolve_skills_root()
    assert found == pointer / "coordinator" / "skills" and detail == str(found)


def test_codex_hooks_path_honours_codex_home(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "ch"))
    assert ui.codex_hooks_path() == tmp_path / "ch" / "hooks.json"
    monkeypatch.delenv("CODEX_HOME")
    monkeypatch.setattr(ui.Path, "home", classmethod(lambda cls: tmp_path))
    assert ui.codex_hooks_path() == tmp_path / ".codex" / "hooks.json"


def _make_source(plugin: Path) -> Path:
    """A flat published plugin source: skills/live-peers, the peer-doctrine template and standing doctrine."""
    (plugin / "skills" / "live-peers").mkdir(parents=True, exist_ok=True)
    (plugin / "skills" / "live-peers" / "SKILL.md").write_text("---\nname: live-peers\n---\n", encoding="utf-8")
    core = plugin / "skills" / "codex-core-skills.txt"
    if not core.exists():
        core.write_text("live-peers\n", encoding="utf-8")
    template = plugin / "templates" / "unimatrix" / "peer-doctrine.md"
    template.parent.mkdir(parents=True, exist_ok=True)
    if not template.exists():
        template.write_text("peer {SEND} {INVOKE} {SKILLS_ROOT}\n", encoding="utf-8")
    doctrine = plugin / "templates" / "global-doctrine" / "CLAUDE.md"
    doctrine.parent.mkdir(parents=True, exist_ok=True)
    doctrine.write_text("doctrine\n", encoding="utf-8", newline="")
    (doctrine.parent / "rules").mkdir(exist_ok=True)
    (doctrine.parent / "rules" / "rules.md").write_text("- a rule\n", encoding="utf-8", newline="")
    return plugin


@pytest.fixture()
def runtime_box(tmp_path, monkeypatch):
    from coordinator_core.install import host_install_codex
    monkeypatch.setattr(ui, "PLUGIN_ROOT", _make_source(tmp_path / "beside" / "coordinator"))
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", []))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ui, "external_session_capability", lambda root: (True, "ready"))
    monkeypatch.setattr(ui, "install_scripts", lambda *a: [])
    monkeypatch.setattr(ui, "_seed_standing_doctrine", lambda *a: [])
    monkeypatch.setattr(ui, "render_peer_doctrine", lambda *a, **k: f"{ui.DOCTRINE_BEGIN}\npeer doctrine\n{ui.DOCTRINE_END}\n")
    monkeypatch.setattr(ui, "trust_codex_hook", lambda hp, **kw: (True, "verified"))
    return tmp_path / "engine", ui.codex_hooks_path()


@pytest.mark.parametrize("consent", [False, None, "true", 1])
def test_runtime_enrollment_refuses_without_literal_consent(runtime_box, monkeypatch, consent):
    root, hp = runtime_box
    monkeypatch.setattr(ui, "host_present", lambda *a: pytest.fail("must validate before work"))
    assert ui.enroll_codex_runtime(root, consent=consent) == 2
    assert not hp.parent.exists()


def test_strict_runtime_renders_selected_peer_template(runtime_box, monkeypatch):
    root, hooks = runtime_box
    plugin = root / "selected plugin"
    template = plugin / "templates" / "unimatrix" / "peer-doctrine.md"
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setattr(ui, "render_peer_doctrine", _REAL_RENDER_PEER)
    for check in (True, False):
        assert ui.enroll_codex_runtime(root, consent=True, check=check) == 7
        assert not hooks.exists()

    template.parent.mkdir(parents=True)
    template.write_text("Selected sizing instructions. Send {SEND}; invoke {INVOKE}.")
    _make_source(plugin)
    rules = ui.codex_rules_path()
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text("Operator paragraph.\n")
    assert ui.enroll_codex_runtime(root, consent=True) == 0
    expected = _REAL_RENDER_PEER(ui.settings_home() / "unimatrix", template)
    assert "Operator paragraph." in rules.read_text()
    assert expected.strip() in rules.read_text()
    assert "{SEND}" not in expected and "{INVOKE}" not in expected
    before = rules.read_bytes()
    assert ui.enroll_codex_runtime(root, consent=True) == 0
    assert rules.read_bytes() == before


def test_strict_runtime_renders_packaged_peer_template(runtime_box, monkeypatch):
    root, hooks = runtime_box
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(ui, "render_peer_doctrine", _REAL_RENDER_PEER)
    shutil.copyfile(ui.PEER_DOCTRINE_TEMPLATE, ui.PLUGIN_ROOT / "templates" / "unimatrix" / "peer-doctrine.md")
    rules = ui.codex_rules_path()
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text("Operator paragraph.\n")
    assert ui.enroll_codex_runtime(root, consent=True) == 0
    expected = _REAL_RENDER_PEER(ui.settings_home() / "unimatrix", None, ui.PLUGIN_ROOT / "skills", host="codex")
    assert expected.index("ask_source: pm") < expected.index("coordinator-invoke engine_ask.submit")
    assert "CODEX_SESSION_ID" in expected
    assert f"{ui.PLUGIN_ROOT / 'skills'}/live-peers/SKILL.md" in expected
    assert "Launching a non-Claude EM" not in expected
    assert "Operator paragraph." in rules.read_text()
    assert expected.strip() in rules.read_text()
    assert "{SEND}" not in expected and "{INVOKE}" not in expected
    before = rules.read_bytes()
    assert ui.enroll_codex_runtime(root, consent=True) == 0
    assert rules.read_bytes() == before


def test_runtime_enrollment_rerun_preserves_foreign_handlers(runtime_box):
    root, hp = runtime_box
    hp.parent.mkdir()
    foreign = {"hooks": [{"type": "command", "command": "foreign"}]}
    hp.write_text(json.dumps({"hooks": {"SessionStart": [foreign]}}), encoding="utf-8")
    config = hp.with_name("config.toml")
    config.write_text('model = "operator-choice"\n', encoding="utf-8")
    assert ui.enroll_codex_runtime(root, consent=True) == 0
    before = {p: p.read_bytes() for p in hp.parent.rglob("*") if p.is_file()}
    assert ui.enroll_codex_runtime(root, consent=True) == 0
    assert before == {p: p.read_bytes() for p in hp.parent.rglob("*") if p.is_file()}
    assert foreign in json.loads(hp.read_text())["hooks"]["SessionStart"]
    assert 'model = "operator-choice"\n' in config.read_text()


def _codex_toml_beside(hp):
    return hp.with_name("config.toml")


def test_runtime_status_names_the_servers_when_written_and_ready(runtime_box):
    root, hp = runtime_box
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    assert "Codex runtime: this-repo and reference-library MCP written" in out.getvalue()
    assert "Codex runtime ready" in out.getvalue()


def _codex_entries(base):
    return "".join(f'[mcp_servers.{n}]\nurl = "{base}/{n}"\n' for n in ("this-repo", "reference-library"))


def test_runtime_status_names_the_servers_when_entries_present(runtime_box):
    from coordinator_core.install import host_install_codex
    root, hp = runtime_box
    _codex_toml_beside(hp).parent.mkdir(parents=True, exist_ok=True)
    url = host_install_codex.expected_url(os.environ)
    _codex_toml_beside(hp).write_text(_codex_entries(url), encoding="utf-8")
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    assert "Codex runtime: this-repo and reference-library MCP present" in out.getvalue()


def test_runtime_status_names_the_servers_when_entries_are_operator_owned(runtime_box):
    root, hp = runtime_box
    _codex_toml_beside(hp).parent.mkdir(parents=True, exist_ok=True)
    foreign = _codex_entries("http://operator.invalid:1/mcp")
    _codex_toml_beside(hp).write_text(foreign, encoding="utf-8")
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    text = out.getvalue()
    assert "Codex runtime: this-repo and reference-library MCP drift" in text
    assert "Codex runtime: this-repo and reference-library MCP entries are operator-owned and left as found; confirm they reach example-retrieval-repo" in text
    assert "Codex runtime enrolled; this-repo and reference-library MCP entries unverified" in text
    config = _codex_toml_beside(hp).read_text(encoding="utf-8")
    assert foreign in config and "coordinator-managed mcp_servers.project-rag" not in config


def test_runtime_enrolled_config_bytes_are_the_managed_block_on_the_operator_text(runtime_box, monkeypatch):
    from coordinator_core.install import host_install_codex
    monkeypatch.delenv("PROJECT_RAG_HTTP_HOST", raising=False)
    monkeypatch.delenv("PROJECT_RAG_HTTP_PORT", raising=False)
    root, hp = runtime_box
    _codex_toml_beside(hp).parent.mkdir(parents=True, exist_ok=True)
    _codex_toml_beside(hp).write_text('model = "operator-choice"\n', encoding="utf-8")
    assert ui.enroll_codex_runtime(root, consent=True, out=io.StringIO()) == 0
    block = host_install_codex.render_block(host_install_codex.expected_url(os.environ))
    config = _codex_toml_beside(hp).read_text(encoding="utf-8")
    hook_server = config[config.index(ui.CODEX_HOOK_MCP_BEGIN):config.index(ui.CODEX_HOOK_MCP_END)]
    assert hook_server.count(f"[mcp_servers.{ui.CODEX_HOOK_MCP_SERVER}]") == 1
    assert config.replace(hook_server + ui.CODEX_HOOK_MCP_END + "\n", "") == (
        'tui.terminal_title = ["thread-name"]\ntui.status_line = ["thread-name"]\n'
        'model = "operator-choice"\n\n' + block
    )
    assert block == (
        "# >>> coordinator-managed mcp_servers.project-rag >>>\n"
        "[mcp_servers.this-repo]\n"
        'url = "http://127.0.0.1:8767/mcp/this-repo"\n'
        "[mcp_servers.reference-library]\n"
        'url = "http://127.0.0.1:8767/mcp/reference-library"\n'
        "# <<< coordinator-managed mcp_servers.project-rag <<<\n"
    )


def test_runtime_enrollment_names_each_drifted_hook_entry(runtime_box):
    root, hp = runtime_box
    assert ui.enroll_codex_runtime(root, consent=True) == 0
    data = json.loads(hp.read_text())
    data["hooks"]["SessionStart"] = [g for g in data["hooks"]["SessionStart"] if not ui._codex_ours(g, ui.settings_home() / "unimatrix")]
    hp.write_text(json.dumps(data), encoding="utf-8")

    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, check=True, out=out) == 0
    lines = [l for l in out.getvalue().splitlines() if "hook SessionStart drift" in l]
    assert len(lines) == 1 and str(hp) in lines[0] and "no managed entry" in lines[0]
    assert not any("hook PreToolUse drift" in l for l in out.getvalue().splitlines())

    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    assert "hook SessionStart drift" in out.getvalue()
    assert "Codex runtime ready" in out.getvalue()
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    assert "drift in" not in out.getvalue()


def test_runtime_check_compares_against_the_recorded_pin_not_the_running_python(runtime_box, monkeypatch, tmp_path):
    root, hp = runtime_box
    pin = tmp_path / "pinned" / "python3.13"
    pin.parent.mkdir()
    pin.write_text("")
    monkeypatch.setattr(ui, "_pin_value", lambda: str(pin))
    monkeypatch.setattr(ui, "_pin_raw", lambda: str(pin))
    monkeypatch.setattr(ui, "_console_python", lambda: "/usr/bin/other-python3")
    assert ui.enroll_codex_runtime(root, consent=True, out=io.StringIO()) == 0
    assert _fwd(pin) in hp.read_text()
    dest = ui.settings_home() / "unimatrix"
    for script in ui._dead_hook_scripts(ui.codex_hook_events(dest), dest):
        Path(script).parent.mkdir(parents=True, exist_ok=True)
        Path(script).write_text("", encoding="utf-8")
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, check=True, out=out) == 0
    assert "hooks=current" in out.getvalue() and "drift in" not in out.getvalue()


def test_runtime_check_still_reports_drift_when_the_recorded_pin_differs(runtime_box, monkeypatch, tmp_path):
    root, hp = runtime_box
    pin = tmp_path / "python3.13"
    pin.write_text("")
    monkeypatch.setattr(ui, "_pin_value", lambda: str(pin))
    monkeypatch.setattr(ui, "_pin_raw", lambda: str(pin))
    assert ui.enroll_codex_runtime(root, consent=True, out=io.StringIO()) == 0
    hp.write_text(hp.read_text().replace(_fwd(pin), "/old/python3"), encoding="utf-8")
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, check=True, out=out) == 0
    assert "hook SessionStart drift" in out.getvalue()


def test_runtime_check_with_an_unread_pin_prints_one_line_naming_the_engine_root(monkeypatch, tmp_path):
    root = tmp_path / "published-engine"
    root.mkdir()
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(root), "published-target"))
    monkeypatch.setattr(ui, "_pin_raw", lambda: None)
    monkeypatch.setattr(ui, "enroll_codex_runtime", lambda *a, **kw: pytest.fail("no per-hook comparison on an unread pin"))
    out = io.StringIO()
    assert ui.main(["--enroll-runtime", "--check"], out=out) == 7
    lines = out.getvalue().strip().splitlines()
    assert len(lines) == 1 and ui.PYTHON_PIN_KEY in lines[0] and str(root) in lines[0] and "drift" not in lines[0].replace("drift list", "")


def test_pin_file_present_is_false_for_a_pin_naming_a_missing_file_and_true_for_a_present_one(monkeypatch, tmp_path):
    missing = tmp_path / "gone" / "python3"
    monkeypatch.setattr(ui, "_pin_raw", lambda: str(missing))
    assert ui._pin_file_present() is False
    missing.parent.mkdir()
    missing.write_text("")
    assert ui._pin_file_present() is True


def test_runtime_check_names_the_resolver_when_the_engine_is_unresolved(monkeypatch):
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (None, "resolver failed: lib/resolve-agent-klabauter/_resolve_agent_klabauter.py not found"))
    out = io.StringIO()
    assert ui.main(["--enroll-runtime", "--check"], out=out) == 7
    text = out.getvalue()
    assert len(text.strip().splitlines()) == 1 and "repos.agent_klabauter" in text and "expected the published engine root" in text


def test_runtime_write_with_an_unread_pin_is_not_blocked_by_the_check_guard(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(tmp_path), "published-target"))
    monkeypatch.setattr(ui, "_pin_raw", lambda: None)
    monkeypatch.setattr(ui, "enroll_codex_runtime", lambda *a, **kw: seen.append(kw["check"]) or 0)
    assert ui.main(["--enroll-runtime"], out=io.StringIO()) == 0
    assert seen == [False]


def test_runtime_enrollment_converges_stale_hook_and_dead_mcp_with_backups_and_keeps_foreign(runtime_box):
    root, hp = runtime_box
    assert ui.enroll_codex_runtime(root, consent=True) == 0
    dest = ui.settings_home() / "unimatrix"
    data = json.loads(hp.read_text())
    foreign = {"matcher": "", "hooks": [{"type": "command", "command": "/opt/operator/own-hook.sh"}]}
    owned = [g for g in data["hooks"]["PreToolUse"] if ui._codex_ours(g, dest)]
    assert len(owned) == 1
    stale = json.loads(json.dumps(owned[0]))
    stale["hooks"][0]["timeout"] += 1
    data["hooks"]["PreToolUse"] = [foreign, stale]
    hp.write_text(json.dumps(data), encoding="utf-8")
    config = hp.with_name("config.toml")
    dead = str(root / "gone" / "project-rag-mcp")
    config.write_text(f'[mcp_servers."project-rag"]\ncommand = {json.dumps(dead)}\nargs = []\ntool_timeout_sec = 120\n', encoding="utf-8")

    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    text = out.getvalue()
    assert "Codex runtime: hooks=drift mcp=would-replace" in text
    assert any("hook PreToolUse drift" in l and "differs from the generated entry" in l and str(hp) in l for l in text.splitlines())
    assert any("missing launcher" in l and dead in l for l in text.splitlines())
    assert text.rstrip().endswith("Codex runtime ready")
    assert list(hp.parent.glob("hooks.json.bak-*")) and list(hp.parent.glob("config.toml.bak-*"))
    after = json.loads(hp.read_text())["hooks"]["PreToolUse"]
    assert foreign in after and stale not in after
    assert len([g for g in after if ui._codex_ours(g, dest)]) == 1
    assert "project-rag-mcp" not in config.read_text() and "url =" in config.read_text()


def test_runtime_enrollment_leaves_unprovable_foreign_hook_and_live_foreign_mcp_untouched(runtime_box):
    root, hp = runtime_box
    hp.parent.mkdir(parents=True, exist_ok=True)
    foreign = {"matcher": "", "hooks": [{"type": "command", "command": "/opt/operator/own-hook.sh"}]}
    hp.write_text(json.dumps({"hooks": {"SessionStart": [foreign]}}), encoding="utf-8")
    config = hp.with_name("config.toml")
    live = root / "live-launcher"
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_text("x")
    body = f'[mcp_servers."this-repo"]\ncommand = {json.dumps(str(live))}\nargs = []\n'
    config.write_text(body, encoding="utf-8")

    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    assert out.getvalue().rstrip().endswith("Codex runtime enrolled; this-repo and reference-library MCP entries unverified")
    assert "mcp=drift" in out.getvalue() and "not overwritten" in out.getvalue()
    assert foreign in json.loads(hp.read_text())["hooks"]["SessionStart"]
    assert body in config.read_text()
    assert not list(hp.parent.glob("config.toml.bak-*"))


def test_strict_host_reports_completed_operations_on_apply_repeat_and_failure(runtime_box, monkeypatch):
    root, hooks = runtime_box
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    assert hooks.exists()
    assert "hooks=created" in out.getvalue()
    assert "exec rule created" in out.getvalue()
    assert "this-repo and reference-library MCP written" in out.getvalue()

    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    assert "hooks=present" in out.getvalue()
    assert "exec rule present" in out.getvalue()
    assert "this-repo and reference-library MCP current" in out.getvalue()

    hooks.unlink()
    monkeypatch.setattr(ui, "trust_codex_hook", lambda *a, **kw: (False, "trust failed"))
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 5
    assert hooks.exists()
    assert "hooks=created; trust failed" in out.getvalue()
    assert "Codex runtime ready" not in out.getvalue()


def test_runtime_check_is_read_only(runtime_box, monkeypatch):
    root, hp = runtime_box
    monkeypatch.setattr(ui, "install_scripts", lambda *a: pytest.fail("must not copy"))
    monkeypatch.setattr(ui, "trust_codex_hook", lambda *a: pytest.fail("must not change trust"))
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, check=True, out=out) == 0
    assert "read-only" in out.getvalue()
    assert "runtime ready" not in out.getvalue()
    assert not hp.parent.exists()


@pytest.mark.parametrize(("doctrine", "hook_drift"), [
    ("current", False), ("stale", False), ("missing", False), ("current", True),
])
def test_codex_runtime_check_reports_managed_peer_doctrine(runtime_box, doctrine, hook_drift):
    root, hp = runtime_box
    dest = ui.settings_home() / "unimatrix"
    assert ui.enroll_codex_runtime(root, consent=True, out=io.StringIO()) == 0
    if hook_drift:
        data = json.loads(hp.read_text())
        del data["hooks"]["Stop"]
        hp.write_text(json.dumps(data))
    rules = ui.codex_rules_path()
    block = ui.render_peer_doctrine(dest)
    content = {"current": block, "stale": block.replace("peer doctrine", "old doctrine"), "missing": ""}[doctrine]
    rules.write_text(f"operator before\n{content}operator after\n")
    before = (rules.read_bytes(), hp.read_bytes())
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, check=True, out=out) == 0
    assert f"peer_doctrine={doctrine}" in out.getvalue()
    assert ("hook Stop drift" in out.getvalue()) is hook_drift
    assert (rules.read_bytes(), hp.read_bytes()) == before


@pytest.mark.parametrize("failure", ["conflict"])
def test_runtime_skill_failure_withholds_ready_and_allows_retry(runtime_box, monkeypatch, failure):
    root, hp = runtime_box
    monkeypatch.setattr(ui, "_seed_standing_doctrine", _REAL_SEED_STANDING_DOCTRINE)
    source = ui.PLUGIN_ROOT / "skills"
    dest = Path.home() / ".agents" / "skills"
    if failure == "conflict":
        (source / "one").mkdir()
        (source / "one" / "SKILL.md").write_text("required")
        (source / "codex-core-skills.txt").write_text("one\n")
        (dest / "one").mkdir(parents=True)
        (dest / "one" / "SKILL.md").write_text("foreign")
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 7
    assert "incomplete" in out.getvalue() and "Codex runtime ready" not in out.getvalue()
    if failure == "conflict":
        assert (dest / "one" / "SKILL.md").read_text() == "foreign"
        (dest / "one").rename(dest / "operator-one")
    else:
        (source / "one").mkdir(parents=True)
        (source / "one" / "SKILL.md").write_text("required")
        (source / "codex-core-skills.txt").write_text("one\n")
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    assert "Codex runtime ready" in out.getvalue()


def _klabauter_layout(tmp_path, monkeypatch, with_skills):
    """A klabauter-shaped engine: no <engine>/coordinator/skills; skills (when present) under templates/ beside it."""
    klab = tmp_path / "klab"
    monkeypatch.setattr(ui, "SKILLS_ROOT", klab / "coordinator" / "skills")
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (None, []))
    skills = klab / "templates" / "skills"
    if with_skills:
        (skills / "one").mkdir(parents=True)
        (skills / "one" / "SKILL.md").write_text("required")
        (skills / "codex-core-skills.txt").write_text("one\n")
    return skills


def test_codex_enrollment_without_plugin_root_finds_skills_beside_install(runtime_box, monkeypatch):
    root, _ = runtime_box
    monkeypatch.setattr(ui, "_seed_standing_doctrine", _REAL_SEED_STANDING_DOCTRINE)
    _klabauter_layout(runtime_box[0].parent, monkeypatch, with_skills=False)
    (ui.PLUGIN_ROOT / "skills" / "one").mkdir(parents=True)
    (ui.PLUGIN_ROOT / "skills" / "one" / "SKILL.md").write_text("required")
    (ui.PLUGIN_ROOT / "skills" / "codex-core-skills.txt").write_text("one\n")
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0, out.getvalue()
    assert (Path.home() / ".agents" / "skills" / "one" / "SKILL.md").exists()
    assert "Codex runtime ready" in out.getvalue()


def test_codex_enrollment_installs_skills_from_the_pointers_coordinator_skills_without_warn(runtime_box, monkeypatch):
    root, _ = runtime_box
    monkeypatch.setattr(ui, "_seed_standing_doctrine", _REAL_SEED_STANDING_DOCTRINE)
    _klabauter_layout(runtime_box[0].parent, monkeypatch, with_skills=False)
    doe = runtime_box[0].parent / "doe"
    (doe / "coordinator" / "skills" / "one").mkdir(parents=True)
    (doe / "coordinator" / "skills" / "one" / "SKILL.md").write_text("required")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(doe), ["pointer-file"]))
    monkeypatch.setattr(ui, "PLUGIN_ROOT", runtime_box[0].parent / "no-doctrine-beside-install")
    out = io.StringIO()
    assert ui._seed_standing_doctrine(out, True, False, root / "c-rules", root / "a-rules", Path.home() / ".agents" / "skills",
                                      root / "skills.json") == ["codex coordinator doctrine"]
    assert "skills not installed" not in out.getvalue()
    assert (Path.home() / ".agents" / "skills" / "one" / "SKILL.md").exists()


def test_codex_enrollment_from_a_published_layout_pointer_without_plugin_root_converges(runtime_box, monkeypatch):
    root, _ = runtime_box
    tmp = root.parent
    published = _make_source(tmp / "published-checkout")
    (published / "skills" / "one").mkdir()
    (published / "skills" / "one" / "SKILL.md").write_text("required")
    (published / "skills" / "codex-core-skills.txt").write_text("one\n")
    assert not (published / "global-doctrine").exists()
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(published), ["pointer-file"]))
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp / "no-source-beside-install")
    monkeypatch.setattr(ui, "SKILLS_ROOT", tmp / "no-source-beside-install" / "skills")
    monkeypatch.setattr(ui, "render_peer_doctrine", _REAL_RENDER_PEER)
    monkeypatch.setattr(ui, "_seed_standing_doctrine", _REAL_SEED_STANDING_DOCTRINE)
    rules = ui.codex_rules_path()

    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, check=True, out=out) == 0, out.getvalue()
    assert "peer_doctrine=missing" in out.getvalue()
    assert not rules.exists()

    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0, out.getvalue()
    assert "Codex runtime ready" in out.getvalue()
    assert "plugin source unresolved" not in out.getvalue()
    after_apply = rules.read_bytes()

    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, check=True, out=out) == 0, out.getvalue()
    assert "peer_doctrine=current" in out.getvalue()
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0, out.getvalue()
    assert rules.read_bytes() == after_apply


def test_skills_root_miss_names_every_candidate_and_a_named_plugin_root_is_unchanged(runtime_box, monkeypatch):
    root, _ = runtime_box
    skills = _klabauter_layout(runtime_box[0].parent, monkeypatch, with_skills=False)
    found, detail = ui.resolve_skills_root()
    assert found is None
    assert str(skills) in detail and str(ui.SKILLS_ROOT) in detail and "pointer" in detail
    monkeypatch.setattr(ui, "_seed_standing_doctrine", _REAL_SEED_STANDING_DOCTRINE)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", root.parent / "klab" / "coordinator")
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 7
    assert "plugin source unresolved" in out.getvalue() and str(ui.PLUGIN_ROOT) in out.getvalue()
    assert not ui.codex_rules_path().exists()
    named = root / "named" / "plugin"
    assert ui.resolve_skills_root(str(named)) == (named / "skills", f"--plugin-root {named}")


@pytest.mark.parametrize("command", [
    'echo "unimatrix-codex-hook-sessionstart.py"',
    '"/foreign tool/echo" "unimatrix-host-guard.py"',
    'python -c "print(123)" unimatrix-codex-hook-sessionstart.py',
    'python foreign.py unimatrix-codex-hook-sessionstart.py',
    'echo unimatrix-host-guard.py.backup',
])
def test_codex_hook_merge_and_uninstall_preserve_argument_mentions(tmp_path, command):
    hp = tmp_path / "hooks.json"
    foreign = {"matcher": "*", "operator": "retain", "hooks": [{"type": "command", "command": command}]}
    owned = ui.codex_hook_events(tmp_path / "new path", "old-engine")["SessionStart"]
    mixed = {**foreign, "hooks": foreign["hooks"] + owned["hooks"]}
    hp.write_text(json.dumps({"operator": True, "hooks": {"SessionStart": [foreign, mixed]}}))
    ui.seed_codex_hook(hp, tmp_path / "new path")
    assert json.loads(hp.read_text())["hooks"]["SessionStart"][:2] == [foreign, foreign]
    assert ui.seed_codex_hook(hp, tmp_path / "new path") == "present"
    ui.seed_codex_hook(hp, tmp_path / "new path", "new-engine")
    assert ui.unseed_codex_hook(hp, tmp_path / "new path") == "removed"
    assert json.loads(hp.read_text()) == {"operator": True, "hooks": {"SessionStart": [foreign, foreign]}}


@pytest.mark.parametrize("windows", [False, True])
def test_codex_hook_full_script_identity_preserves_foreign_groups(tmp_path, windows):
    hp = tmp_path / "hooks.json"
    dest = tmp_path / "installed path"
    script = ui.CODEX_SESSIONSTART_SCRIPT
    if windows:
        foreign_command = f'"C:\\Python Home\\python.exe" "C:\\foreign path\\{script}"'
    else:
        foreign_command = f'python "/foreign path/{script}"'
    foreign = {"matcher": "*", "operator": {"keep": True}, "hooks": [
        {"type": "command", "command": foreign_command}]}
    # Earlier installers emitted Windows backslashes and double-quoted script paths.
    legacy = {"type": "command", "command": f'python "{str(dest / script).replace(chr(47), chr(92))}"'}
    mixed = {**foreign, "hooks": [*foreign["hooks"], legacy]}
    hp.write_text(json.dumps({"hooks": {"SessionStart": [foreign, mixed]}}))
    ui.seed_codex_hook(hp, dest)
    assert _hooks_file(hp)["hooks"]["SessionStart"][:2] == [foreign, foreign]
    assert ui.seed_codex_hook(hp, dest) == "present"
    assert len(ui._codex_expected_handlers(hp, dest)) == 11
    assert ui.unseed_codex_hook(hp, dest) == "removed"
    assert _hooks_file(hp) == {"hooks": {"SessionStart": [foreign, foreign]}}


def test_codex_hook_windows_target_uses_full_case_insensitive_identity():
    dest = r'C:\Users\Operator\Settings Home\unimatrix'
    handler = {"command": r'"C:\Python Home\python.exe" -u "c:\users\operator\settings home\unimatrix\Unimatrix-Codex-Hook-SessionStart.PY"'}
    assert ui._codex_handler_script(handler, dest) == ui.CODEX_SESSIONSTART_SCRIPT
    handler["command"] = handler["command"].replace('settings home', 'foreign home')
    assert ui._codex_handler_script(handler, dest) is None


def test_codex_uninstall_unc_share_keeps_foreign_handler(tmp_path):
    hp = tmp_path / "hooks.json"
    dest = r"\\Fleet\Profiles\Settings Home\unimatrix"
    owned = {"command": rf'python.exe "{dest.upper()}\{ui.CODEX_SESSIONSTART_SCRIPT.upper()}"'}
    foreign = {"command": owned["command"].replace("PROFILES", "BACKUPS")}
    hp.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [owned, foreign]}]}}))
    assert ui.unseed_codex_hook(hp, dest) == "removed"
    assert _hooks_file(hp)["hooks"]["SessionStart"] == [{"hooks": [foreign]}]


@pytest.mark.skipif(os.name == "nt", reason="POSIX path identity")
def test_codex_double_slash_posix_destination_preserves_case():
    dest = "//fleet/Profiles"
    handler = {"command": f"python //fleet/profiles/{ui.CODEX_SESSIONSTART_SCRIPT}"}
    assert ui._codex_handler_script(handler, dest) is None


@pytest.mark.parametrize("uninstall", [False, True])
def test_codex_hooks_detect_intervening_foreign_edit(tmp_path, monkeypatch, uninstall):
    hp = tmp_path / "hooks.json"
    ui.seed_codex_hook(hp, tmp_path / "initial")
    original = ui._codex_ours
    foreign = {"hooks": {"SessionStart": [{"hooks": [{"command": "foreign edit"}]}]}}

    def edited(group, dest_dir=None):
        hp.write_text(json.dumps(foreign))
        return original(group, dest_dir)

    monkeypatch.setattr(ui, "_codex_ours", edited)
    with pytest.raises(ValueError, match="drift"):
        if uninstall:
            ui.unseed_codex_hook(hp, tmp_path / "initial")
        else:
            ui.seed_codex_hook(hp, tmp_path / "new")
    assert json.loads(hp.read_text()) == foreign


def test_runtime_enrollment_uses_selected_homes_and_leaves_defaults(runtime_box, monkeypatch):
    root, hp = runtime_box
    default = Path.home() / ".codex"
    default.mkdir()
    sentinel = default / "config.toml"
    sentinel.write_bytes(b'model = "default-home-sentinel"\n')
    default_settings = Path.home() / ".agent-coordinator-settings"
    default_settings.mkdir()
    settings_sentinel = default_settings / "sentinel"
    settings_sentinel.write_bytes(b"unchanged")
    copied = []
    monkeypatch.setattr(ui, "install_scripts", lambda src, dest, on_copy=None: copied.append(dest))

    assert ui.enroll_codex_runtime(root, check=True) == 0
    assert not hp.exists() and copied == []
    assert ui.enroll_codex_runtime(root, consent=True) == 0
    assert copied == [Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "unimatrix"]
    assert hp.is_file()
    assert "[mcp_servers.this-repo]" in hp.with_name("config.toml").read_text()
    assert sentinel.read_bytes() == b'model = "default-home-sentinel"\n'
    assert list(default.iterdir()) == [sentinel]
    assert settings_sentinel.read_bytes() == b"unchanged"
    assert list(default_settings.iterdir()) == [settings_sentinel]


@pytest.mark.parametrize("failure", ["absent", "lifecycle", "trust", "doctrine", "malformed"])
def test_runtime_readiness_failure_is_nonzero(runtime_box, monkeypatch, failure):
    root, hp = runtime_box
    if failure == "absent":
        monkeypatch.setattr(ui, "host_present", lambda *a: False)
    elif failure == "lifecycle":
        monkeypatch.setattr(ui, "external_session_capability", lambda *a: (False, "missing registration"))
    elif failure == "trust":
        monkeypatch.setattr(ui, "trust_codex_hook", lambda *a, **kw: (False, "untrusted"))
    elif failure == "doctrine":
        monkeypatch.setattr(ui, "_seed_standing_doctrine", lambda *a: ["doctrine"])
    else:
        hp.parent.mkdir()
        hp.with_name("config.toml").write_text("[broken", encoding="utf-8")
    assert ui.enroll_codex_runtime(root, consent=True) != 0
    if failure in ("absent", "lifecycle", "malformed"):
        assert not hp.exists()


@pytest.mark.parametrize(("hosts", "calls", "expected"), [
    ("agy,codex", ["agy", "codex"], 7),
    ("codex,agy,codex", ["codex", "agy"], 5),
    ("codex,unknown", [], 2),
    ("", [], 2),
])
def test_strict_runtime_attempts_each_selected_host(monkeypatch, hosts, calls, expected):
    seen = []
    monkeypatch.setattr(ui, "enroll_agy_runtime", lambda *a, **kw: seen.append("agy") or 7)
    monkeypatch.setattr(ui, "enroll_codex_runtime", lambda *a, **kw: seen.append("codex") or 5)
    assert ui.main(["--enroll-runtime", "--hosts", hosts], out=io.StringIO()) == expected
    assert seen == calls


def test_enrolled_update_uses_shared_runtime_callable(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(ui, "enroll_codex_runtime", lambda root, **kw: seen.append((root, kw)) or 7)
    assert ui.main(["--install", "--hosts", "codex", "--enroll-runtime"], out=io.StringIO()) == 7
    assert len(seen) == 1 and seen[0][1]["consent"] is True


def _assert_managed_skills_root(rules: str, expected: Path) -> None:
    _, begin, rest = rules.partition(ui.DOCTRINE_BEGIN)
    block, end, _ = rest.partition(ui.DOCTRINE_END)
    assert begin and end
    assert expected.is_absolute()
    assert f"`{expected}`" in block
    assert f"`{expected}/live-peers/SKILL.md`" in block
    assert not re.search(r"\{[A-Z_]+\}", block)


def test_strict_codex_cli_honors_relative_plugin_root_from_later_project(runtime_box, monkeypatch):
    root, _ = runtime_box
    plugin = _engine_tree_and_plugin(monkeypatch, root.parent)
    template = plugin / "templates" / "unimatrix" / "peer-doctrine.md"
    template.parent.mkdir(parents=True)
    shutil.copyfile(ui.PEER_DOCTRINE_TEMPLATE, template)
    plan = plugin / "skills" / "plan" / "SKILL.md"
    plan.parent.mkdir()
    plan.write_text("on-demand plan", encoding="utf-8")
    _make_source(plugin)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root / "other-plugin"))
    monkeypatch.setattr(ui, "render_peer_doctrine", _REAL_RENDER_PEER)
    monkeypatch.setattr(ui, "_seed_standing_doctrine", _REAL_SEED_STANDING_DOCTRINE)
    monkeypatch.chdir(plugin.parent)
    override = ui.codex_hooks_path().with_name("AGENTS.override.md")
    override.parent.mkdir(exist_ok=True)
    override.write_text("Operator override.\n", encoding="utf-8")
    out = io.StringIO()
    assert ui.main(["--install", "--hosts", "codex", "--enroll-runtime",
                    "--plugin-root", plugin.name], out=out) == 0, out.getvalue()

    project = root.parent / "downstream"
    project.mkdir()
    monkeypatch.chdir(project)
    rules = override.read_text(encoding="utf-8")
    assert "Operator override." in rules and ui._seed().DOCTRINE_BEGIN in rules
    assert not override.with_name("AGENTS.md").exists()
    assert ui.DOCTRINE_BEGIN in rules
    block = rules.split(ui.DOCTRINE_BEGIN, 1)[1].split(ui.DOCTRINE_END, 1)[0]
    catalog = plugin / "skills"
    assert catalog.is_absolute()
    assert block.count(str(catalog)) == _template_skills_root_uses() >= 1
    assert str(root / "other-plugin") not in rules
    _assert_managed_skills_root(rules, catalog)
    assert (catalog / "plan" / "SKILL.md").read_text(encoding="utf-8") == "on-demand plan"
    core_skill = Path.home() / ".agents" / "skills" / "one" / "SKILL.md"
    assert core_skill.read_text(encoding="utf-8") == "# one\n"


def test_codex_seed_is_idempotent_and_keeps_foreign_hooks(tmp_path):
    hp = tmp_path / "hooks.json"
    foreign = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "theirs"}]}], "Stop": []}}
    hp.write_text(json.dumps(foreign), encoding="utf-8")
    assert ui.seed_codex_hook(hp, tmp_path) == "added"
    once = hp.read_text(encoding="utf-8")
    assert ui.seed_codex_hook(hp, tmp_path) == "present"
    assert hp.read_text(encoding="utf-8") == once
    groups = json.loads(once)["hooks"]["SessionStart"]
    assert groups[0] == foreign["hooks"]["SessionStart"][0] and len(groups) == 2
    assert _fwd(tmp_path / ui.CODEX_SESSIONSTART_SCRIPT) in _shown(groups[1]["hooks"][0]["command"])


def test_codex_seed_creates_file_and_unseed_restores_foreign(tmp_path):
    hp = tmp_path / "codex" / "hooks.json"
    assert ui.seed_codex_hook(hp, tmp_path) == "created"
    assert ui.unseed_codex_hook(hp, tmp_path) == "removed"
    assert json.loads(hp.read_text(encoding="utf-8")) == {}
    assert ui.unseed_codex_hook(hp, tmp_path) == "absent"
    foreign = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "theirs"}]}]}}
    hp.write_text(json.dumps(foreign), encoding="utf-8")
    ui.seed_codex_hook(hp, tmp_path)
    assert ui.unseed_codex_hook(hp, tmp_path) == "removed"
    assert json.loads(hp.read_text(encoding="utf-8")) == foreign


@pytest.mark.parametrize("raw", ["{bad", "[1]", '{"hooks": [1]}', '{"hooks": {"SessionStart": 3}}'])
def test_codex_seed_refuses_unusable_file_untouched(tmp_path, raw):
    hp = tmp_path / "hooks.json"
    hp.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError):
        ui.seed_codex_hook(hp, tmp_path)
    assert hp.read_text(encoding="utf-8") == raw


def test_install_seeds_both_and_trusts_codex(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    hp, chp = tmp_path / "gemini" / "hooks.json", tmp_path / "codex" / "hooks.json"
    trusted = []
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=dest, out=buf, hooks_path=hp,
                 codex_hooks=chp, codex_trust=lambda p: trusted.append(p) or (True, "trusted 1 hook(s)"))
    assert rc == 0 and "codex hook created" in buf.getvalue() and "codex hook trust" in buf.getvalue()
    assert trusted == [chp]
    assert "SessionStart" in json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY]
    cmd = json.loads(chp.read_text(encoding="utf-8"))["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    assert _fwd(dest / ui.CODEX_SESSIONSTART_SCRIPT) in _shown(cmd)


def test_install_fails_nonzero_when_codex_trust_cannot_be_verified(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf,
                 hooks_path=tmp_path / "h.json", codex_hooks=tmp_path / "c.json",
                 codex_trust=lambda p: (False, "codex not on PATH"))
    assert rc != 0 and "governance verification FAILED: codex not on PATH" in buf.getvalue()


def test_install_with_only_agy_path_never_touches_real_codex(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "real-codex"))
    monkeypatch.setattr(ui, "trust_codex_hook", lambda p: pytest.fail("real trust must not run"))
    rc, _ = _run(["--install"], "2.1.316", tmp_path / "d", tmp_path / "gemini" / "hooks.json")
    assert rc == 0
    assert not (tmp_path / "real-codex").exists()
    assert (tmp_path / "gemini" / "codex-hooks.json").exists()


def test_install_refuses_unusable_codex_hooks(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    chp = tmp_path / "c.json"
    chp.write_text("{bad", encoding="utf-8")
    rc, out = _run_codex(tmp_path, chp)
    assert rc == 4 and "codex hook not installed" in out
    assert chp.read_text(encoding="utf-8") == "{bad"


def _run_codex(tmp_path, chp):
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf,
                 hooks_path=tmp_path / "h.json", codex_hooks=chp, codex_trust=lambda p: (True, "x"))
    return rc, buf.getvalue()


def test_uninstall_removes_codex_hook_only(tmp_path):
    chp = tmp_path / "c.json"
    foreign = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "theirs"}]}]}}
    chp.write_text(json.dumps(foreign), encoding="utf-8")
    ui.seed_codex_hook(chp, tmp_path)
    buf = io.StringIO()
    rc = ui.main(["--uninstall"], out=buf, hooks_path=tmp_path / "h.json", codex_hooks=chp, dest_dir=tmp_path)
    assert rc == 0 and "codex hook removed" in buf.getvalue()
    assert json.loads(chp.read_text(encoding="utf-8")) == foreign


def test_trust_codex_hook_without_codex_reports_not_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(ui.shutil, "which", lambda name: None)
    ok, note = ui.trust_codex_hook(tmp_path / "hooks.json")
    assert ok is False and "codex not on PATH" in note


@pytest.mark.skipif(not ui.shutil.which("codex"), reason="codex CLI not installed")
@pytest.mark.parametrize("home_name", ["plain", "space and \U0001f680"])
def test_trust_codex_hook_marks_hook_trusted_in_real_codex(tmp_path, home_name):
    tmp_path = tmp_path / home_name
    tmp_path.mkdir()
    hp = tmp_path / "hooks.json"
    ui.seed_codex_hook(hp, tmp_path)
    ok, note = ui.trust_codex_hook(hp, dest_dir=tmp_path)
    assert ok, note
    cfg = (tmp_path / "config.toml").read_text(encoding="utf-8")
    assert "trusted_hash" in cfg and "session_start" in cfg
    states = tomllib.loads(cfg)["hooks"]["state"]
    assert set(states) == {
        f"{hp}:pre_tool_use:0:0", f"{hp}:session_start:0:0",
        f"{hp}:session_start:0:1", f"{hp}:session_end:0:0", f"{hp}:subagent_start:0:0",
        *(f"{hp}:{event}:0:0" for event in (
            "user_prompt_submit", "post_tool_use", "stop", "subagent_stop", "pre_compact", "post_compact")),
    }
    assert all(row["trusted_hash"].startswith("sha256:") for row in states.values())


def _home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
    monkeypatch.setattr(ui, "trust_codex_hook", lambda p, **kw: (True, "x"))
    return home


def test_default_install_writes_doctrine_block_for_codex_and_agy(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    dest = tmp_path / "dest"
    rc, out = _run(["--install"], "2.1.316", dest)
    assert rc == 0 and "codex peer doctrine created" in out and "agy peer doctrine created" in out
    submit = {
        home / ".codex" / "AGENTS.md": "`coordinator-invoke engine_ask.submit \"$WARP_ASK_JSON\"`",
        home / ".gemini" / "GEMINI.md": "`coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json`",
    }
    for p, line in submit.items():
        text = p.read_text(encoding="utf-8")
        assert ui.DOCTRINE_BEGIN in text and ui.DOCTRINE_END in text
        assert _fwd(dest / ui.SEND_SCRIPT) in _shown(text) and "{SEND}" not in text
        assert "--to <sender>" in text and "--list" in text
        assert line in text and "{INVOKE}" not in text


def test_invoke_launcher_path_suffix_follows_platform(monkeypatch):
    monkeypatch.setattr(ui.sys, "platform", "win32")
    assert ui.invoke_launcher_path().endswith("coordinator-invoke.exe")
    monkeypatch.setattr(ui.sys, "platform", "linux")
    assert ui.invoke_launcher_path().endswith("coordinator-invoke") and not ui.invoke_launcher_path().endswith(".exe")


def test_codex_override_switch_and_uninstall(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    base = ui.codex_hooks_path().with_name("AGENTS.md")
    base.parent.mkdir()
    override = base.with_name("AGENTS.override.md")
    base.write_text("Default instructions.\n", encoding="utf-8")
    override.write_bytes(b"  \t\n")

    def run(action):
        out = io.StringIO()
        assert ui.main([action, "--hosts", "codex"], dest_dir=tmp_path / "dest", out=out) == 0, out.getvalue()

    run("--install")
    seeded = base.read_bytes()
    assert ui.DOCTRINE_BEGIN.encode() in seeded and ui._seed().DOCTRINE_BEGIN.encode() in seeded
    assert override.read_bytes() == b"  \t\n"
    override.write_text("Override instructions.\n", encoding="utf-8")
    run("--install")
    assert base.read_bytes() == seeded
    text = override.read_text(encoding="utf-8")
    assert ui.DOCTRINE_BEGIN in text and ui._seed().DOCTRINE_BEGIN in text
    run("--uninstall")
    assert base.read_text(encoding="utf-8").strip() == "Default instructions."
    assert override.read_text(encoding="utf-8").strip() == "Override instructions."


def test_codex_install_uninstall_keeps_operator_bytes_across_both_blocks(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    path = ui.codex_hooks_path().with_name("AGENTS.md")
    path.parent.mkdir()
    original = b"first rule  \r\n\r\nsecond rule\t"
    path.write_bytes(original)
    dest = tmp_path / "dest"
    out = io.StringIO()
    assert ui.main(["--install", "--hosts", "codex"], dest_dir=dest, out=out) == 0, out.getvalue()
    enrolled = path.read_bytes()
    assert ui.DOCTRINE_BEGIN.encode() in enrolled and ui._seed().DOCTRINE_BEGIN.encode() in enrolled
    appendix = b"\r\noperator appendix\r\n"
    path.write_bytes(enrolled + appendix)
    assert ui.main(["--uninstall", "--hosts", "codex"], dest_dir=dest, out=out) == 0, out.getvalue()
    assert path.read_bytes() == original + appendix


def test_doctrine_reinstall_is_idempotent_and_keeps_foreign_text(tmp_path):
    p = tmp_path / "AGENTS.md"
    p.write_text("# mine\nkeep me\n", encoding="utf-8")
    block = ui.render_peer_doctrine(tmp_path)
    assert ui.seed_peer_doctrine(p, block) == "added"
    first = p.read_text(encoding="utf-8")
    assert first.startswith("# mine\nkeep me\n\n") and first.count(ui.DOCTRINE_BEGIN) == 1
    assert ui.seed_peer_doctrine(p, block) == "present"
    assert p.read_text(encoding="utf-8") == first
    assert ui.seed_peer_doctrine(p, block.replace("colleague", "peer")) == "updated"
    assert p.read_text(encoding="utf-8").count(ui.DOCTRINE_BEGIN) == 1


def test_rendered_doctrine_binds_skills_root_to_the_named_skills_tree_and_leaves_no_token(tmp_path):
    skills = tmp_path / "plugin" / "skills"
    block = ui.render_peer_doctrine(tmp_path, skills_root=skills)
    assert block.count(str(skills)) == _template_skills_root_uses() >= 1
    _assert_managed_skills_root(block, skills)
    assert str(ui.SKILLS_ROOT) not in block
    assert not re.search(r"\{[A-Z_]+\}", block)


def test_rendered_doctrine_defaults_skills_root_to_the_installers_skills_tree(tmp_path):
    block = ui.render_peer_doctrine(tmp_path)
    assert block.count(str(ui.SKILLS_ROOT)) == _template_skills_root_uses() >= 1
    _assert_managed_skills_root(block, ui.SKILLS_ROOT)
    assert "{SKILLS_ROOT}" not in block


def test_doctrine_uninstall_removes_only_the_block(tmp_path):
    p = tmp_path / "AGENTS.md"
    p.write_text("before\n", encoding="utf-8")
    ui.seed_peer_doctrine(p, ui.render_peer_doctrine(tmp_path))
    assert ui.unseed_peer_doctrine(p) == "removed"
    assert p.read_text(encoding="utf-8") == "before\n"
    assert ui.unseed_peer_doctrine(p) == "absent"


def test_doctrine_uninstall_deletes_file_it_created(tmp_path):
    p = tmp_path / "sub" / "GEMINI.md"
    assert ui.seed_peer_doctrine(p, ui.render_peer_doctrine(tmp_path)) == "created"
    assert ui.unseed_peer_doctrine(p) == "removed"
    assert not p.exists()
    assert ui.unseed_peer_doctrine(p) == "absent"


def test_main_uninstall_strips_doctrine_from_default_files(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    (home / ".codex").mkdir()
    (home / ".codex" / "AGENTS.md").write_text("theirs\n", encoding="utf-8")
    assert _run(["--install"], "2.1.316", tmp_path / "d")[0] == 0
    buf = io.StringIO()
    assert ui.main(["--uninstall"], out=buf) == 0
    assert (home / ".codex" / "AGENTS.md").read_text(encoding="utf-8") == "theirs\n"
    assert not (home / ".gemini" / "GEMINI.md").exists()
    assert "codex peer doctrine removed" in buf.getvalue()


def test_grok_install_seeds_peer_doctrine_into_grok_home_rules_and_uninstall_removes_it(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grokhome"))
    rules = tmp_path / "grokhome" / "rules" / "unimatrix-peer-doctrine.md"
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0
    assert "grok peer doctrine created" in buf.getvalue()
    text = rules.read_text(encoding="utf-8")
    assert "engine_ask.submit" in text and ui.DOCTRINE_BEGIN in text and "{SEND}" not in text
    assert _fwd(tmp_path / "dest" / ui.SEND_SCRIPT) in _shown(text)
    assert "the absolute `coordinator-invoke engine_ask.submit --params-file <json>`" in text and "{INVOKE}" not in text
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0
    assert "grok peer doctrine present" in buf.getvalue() and rules.read_text(encoding="utf-8") == text
    buf = io.StringIO()
    assert ui.main(["--uninstall", "--hosts", "grok"], dest_dir=tmp_path / "dest", out=buf) == 0
    assert "grok peer doctrine removed" in buf.getvalue() and not rules.exists()


def test_default_install_seeds_grok_peer_doctrine_under_home_grok(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    monkeypatch.delenv("GROK_HOME", raising=False)
    rc, out = _run(["--install"], "2.1.316", tmp_path / "dest")
    assert rc == 0 and "grok peer doctrine created" in out
    assert "engine_ask.submit" in (home / ".grok" / "rules" / "unimatrix-peer-doctrine.md").read_text(encoding="utf-8")


def test_grok_install_seeds_core_skills_into_grok_home_skills_and_uninstall_removes_them(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grokhome"))
    skills = ui.SKILLS_ROOT
    for name in ("pickup", "sizing", "not-core"):
        (skills / name).mkdir()
        (skills / name / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
    (skills / "codex-core-skills.txt").write_text("pickup\nsizing\n", encoding="utf-8")
    dest = tmp_path / "grokhome" / "skills"
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0
    count = re.search(rf"grok skills available (\d+) in {re.escape(str(dest))}", buf.getvalue())
    assert count and int(count.group(1)) >= 3, buf.getvalue()
    assert (dest / "pickup" / "SKILL.md").is_file() and (dest / "sizing" / "SKILL.md").is_file()
    assert (dest / "not-core" / "SKILL.md").is_file()
    buf = io.StringIO()
    assert ui.main(["--uninstall", "--hosts", "grok"], dest_dir=tmp_path / "dest", out=buf) == 0
    assert "grok skills" in buf.getvalue()
    assert not (dest / "pickup").exists() and not (dest / "sizing").exists()


def _grok_plugin_box(monkeypatch, tmp_path, exposed):
    """A grok home whose registry lists the coordinator plugin; `exposed` gives its installed copy per-skill dirs."""
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    grok = tmp_path / "grokhome"
    monkeypatch.setenv("GROK_HOME", str(grok))
    skills = ui.SKILLS_ROOT
    (skills / "pickup").mkdir()
    (skills / "pickup" / "SKILL.md").write_text("# pickup\n", encoding="utf-8")
    (skills.parent / ".claude-plugin").mkdir(exist_ok=True)
    (skills.parent / ".claude-plugin" / "plugin.json").write_text('{"name": "coordinator"}', encoding="utf-8")
    installed = grok / "installed-plugins" / "coordinator-x"
    (installed / "skills" / "pickup").mkdir(parents=True, exist_ok=exposed)
    if exposed:
        (installed / "skills" / "pickup" / "SKILL.md").write_text("# pickup\n", encoding="utf-8")
    registry = {"version": 1, "repos": {"coordinator-x": {"path": str(installed), "plugins": {"coordinator": {}}}}}
    (grok / "installed-plugins" / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
    dest = grok / "skills"
    (dest / "pickup").mkdir(parents=True)
    (dest / "pickup.coordinator-managed").write_text(ui._seed()._MARKER_TEXT, encoding="utf-8")
    (dest / "mine").mkdir()
    (dest / "mine" / "SKILL.md").write_text("# mine\n", encoding="utf-8")
    return dest


def test_grok_install_prunes_seeded_skills_when_the_coordinator_plugin_exposes_them(monkeypatch, tmp_path):
    dest = _grok_plugin_box(monkeypatch, tmp_path, exposed=True)
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0, buf.getvalue()
    assert "grok skills exposed by the coordinator plugin" in buf.getvalue()
    assert not list(dest.glob("*.coordinator-managed")) and not (dest / "pickup").exists()
    assert (dest / "mine" / "SKILL.md").is_file()


def test_grok_install_still_seeds_when_the_plugin_copy_exposes_no_skills(monkeypatch, tmp_path):
    dest = _grok_plugin_box(monkeypatch, tmp_path, exposed=False)
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0, buf.getvalue()
    assert "grok skills available" in buf.getvalue()
    assert (dest / "pickup.coordinator-managed").is_file() and (dest / "pickup").resolve() == (ui.SKILLS_ROOT / "pickup").resolve()
    assert (dest / "mine" / "SKILL.md").is_file()


def test_grok_install_still_seeds_when_the_registry_is_unreadable(monkeypatch, tmp_path):
    dest = _grok_plugin_box(monkeypatch, tmp_path, exposed=True)
    (tmp_path / "grokhome" / "installed-plugins" / "registry.json").write_text("{not json", encoding="utf-8")
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0, buf.getvalue()
    assert "grok skills available" in buf.getvalue()
    assert (dest / "pickup.coordinator-managed").is_file()


def test_install_without_grok_host_seeds_no_grok_skills(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grokhome"))
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "codex"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0
    assert "grok skills" not in buf.getvalue() and not (tmp_path / "grokhome" / "skills").exists()


def test_grok_install_without_a_skills_source_flags_host_skills_partial(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grokhome"))
    monkeypatch.setattr(ui, "resolve_skills_root", lambda plugin_root=None: (None, "absent"))
    buf = io.StringIO()
    rc = ui.main(["--install", "--hosts", "grok"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf)
    assert rc == 7 and "not installed: host skills" in buf.getvalue()
    assert not (tmp_path / "grokhome" / "skills").exists()


def test_missing_peer_doctrine_template_flags_grok_partial(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "PEER_DOCTRINE_TEMPLATE", tmp_path / "absent-peer-doctrine.md")
    _home(monkeypatch, tmp_path)
    monkeypatch.delenv("GROK_HOME", raising=False)
    _stub_src(monkeypatch, tmp_path)
    buf = io.StringIO()
    rc = ui.main(["--install", "--hosts", "grok"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf)
    assert rc == 7 and "not installed: grok peer doctrine" in buf.getvalue()


def test_shipped_peer_doctrine_template_carries_the_off_box_line_without_naming_a_family():
    common = ui._filter_host_sections(ui.PEER_DOCTRINE_TEMPLATE.read_text(encoding="utf-8"), None)
    line = next((l for l in common.splitlines() if "off-box peers" in l.lower()), None)
    assert line is not None and "{SKILLS_ROOT}/live-peers/SKILL.md" in line
    assert not any(f in common.lower() for f in ("codex", "agy", "grok"))


def test_peer_doctrine_template_policy_strict_by_default_and_packaged_when_optional(tmp_path):
    root = tmp_path / "plugin-without-template"
    root.mkdir()
    assert ui._peer_doctrine_template(root) == root / "templates" / "unimatrix" / "peer-doctrine.md"
    assert ui._peer_doctrine_template(root, optional=True) is None
    shipped = root / "templates" / "unimatrix" / "peer-doctrine.md"
    shipped.parent.mkdir(parents=True)
    shipped.write_text("x", encoding="utf-8")
    assert ui._peer_doctrine_template(root, optional=True) == shipped


def test_install_copies_send_script_when_present(monkeypatch, tmp_path):
    src = _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    (src / "unimatrix-send.py").write_text("# send\n", encoding="utf-8")
    assert _run(["--install"], "2.1.316", tmp_path / "d")[0] == 0
    assert (tmp_path / "d" / "unimatrix-send.py").is_file()


def test_override_hooks_path_never_touches_real_home_doctrine(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    rc, _ = _run(["--install"], "2.1.316", tmp_path / "d", tmp_path / "g" / "hooks.json")
    assert rc == 0
    assert not (home / ".codex").exists() and not (home / ".gemini").exists()
    assert (tmp_path / "g" / "codex-AGENTS.md").exists() and (tmp_path / "g" / "agy-GEMINI.md").exists()


def test_agy_seed_repoints_a_stale_script_path(tmp_path):
    hp = tmp_path / "hooks.json"
    old = ui.agy_hook_entry(tmp_path / "old-install")
    hp.write_text(json.dumps({ui.AGY_HOOK_KEY: old}), encoding="utf-8")
    assert ui.seed_agy_hook(hp, tmp_path / "new") == "updated"
    assert json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY] == ui.agy_hook_entry(tmp_path / "new")


def test_codex_send_rule_allows_only_the_send_script_and_uninstalls(tmp_path):
    rule = ui.render_codex_exec_rule(tmp_path)
    assert "prefix_rule(pattern=" in rule and 'decision="allow"' in rule
    assert json.dumps(_fwd(tmp_path / ui.SEND_SCRIPT)) in rule and rule.count("prefix_rule") == 1
    p = tmp_path / "rules" / "unimatrix.rules"
    assert ui.seed_file(p, rule) == "created" and ui.seed_file(p, rule) == "present"
    assert ui.unseed_file(p) == "removed" and not p.exists() and ui.unseed_file(p) == "absent"


def _hooks_file(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _default_install(monkeypatch, tmp_path, argv=("--install",)):
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    buf = io.StringIO()
    rc = ui.main(list(argv), version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf)
    return home, rc, buf.getvalue()


def test_default_install_registers_guards_doctrine_and_skills(monkeypatch, tmp_path, _engine):
    # agent-klabauter carries no global-doctrine/ tree: a minimal one stands in for the doctrine source.
    doc = tmp_path / "doctrine-root" / "global-doctrine"
    (doc / "rules").mkdir(parents=True)
    (doc / "CLAUDE.md").write_text("# doctrine\n", encoding="utf-8")
    (doc / "rules" / "rules.md").write_text("- a rule\n", encoding="utf-8")
    monkeypatch.setattr(ui, "doctrine_root", lambda: tmp_path / "doctrine-root")
    (tmp_path / "skills" / "one").mkdir(parents=True)
    (tmp_path / "skills" / "one" / "SKILL.md").write_text("# one\n", encoding="utf-8")
    (tmp_path / "skills" / "codex-core-skills.txt").write_text("one\n", encoding="utf-8")
    monkeypatch.setattr(ui, "SKILLS_ROOT", tmp_path / "skills")
    home, rc, out = _default_install(monkeypatch, tmp_path)
    assert rc == 0 and "governance DEGRADED" not in out
    guard = _hooks_file(home / ".codex" / "hooks.json")["hooks"]["PreToolUse"][0]
    assert guard["matcher"] == ui.CODEX_SHELL_MATCHER
    assert guard["hooks"] == [ui._codex_mcp_handler("PreToolUse", 10)]
    server = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))["mcp_servers"][ui.CODEX_HOOK_MCP_SERVER]
    assert Path(server["args"][0]).name == ui.CODEX_HOOK_MCP_SCRIPT and _fwd(_engine) not in json.dumps(server)
    agy = _hooks_file(home / ".gemini" / "config" / "hooks.json")[ui.AGY_HOOK_KEY]
    assert len(agy["PreToolUse"]) == 1 and _fwd(_engine) not in _shown(agy["PreToolUse"][0]["hooks"][0]["command"])
    assert "hooks" not in agy["SessionStart"][0] and agy["SessionStart"][0]["type"] == "command"
    for rules in (home / ".codex" / "AGENTS.md", home / ".gemini" / "GEMINI.md"):
        text = rules.read_text(encoding="utf-8")
        assert ui.DOCTRINE_BEGIN in text and "<!-- BEGIN coordinator-doctrine" in text
    assert not (home / ".gemini" / "config" / "skills.json").exists()
    assert any((home / ".agents" / "skills").glob("*.coordinator-managed"))
    assert "governance scope: Codex local-tool PreToolUse" in out


def test_unresolved_engine_root_refuses_the_install_and_copies_nothing(monkeypatch, tmp_path):
    ui._seed()
    carried = tmp_path / "carried" / "bin"
    (carried / "lib").mkdir(parents=True)
    shutil.copy2(_registry_file(), carried / "lib" / ui.HOST_REGISTRY_REL[-1])
    monkeypatch.setattr(ui, "_BIN_DIR", carried)
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (None, "unresolved"))
    home, rc, out = _default_install(monkeypatch, tmp_path)
    assert rc == 7 and "REFUSE: engine root unresolved (unresolved)" in out
    assert "installed" not in out and not (tmp_path / "dest").exists()
    assert not (home / ".codex" / "hooks.json").exists()


def test_install_refreshes_a_stale_dest_from_the_engine_root_never_the_script_dir(monkeypatch, tmp_path):
    own = tmp_path / "settings-home-copy"
    own.mkdir()
    _write_stubs(own)
    (own / "unimatrix-relay.py").write_text("# stale script dir\n", encoding="utf-8")
    monkeypatch.setattr(ui, "__file__", str(own / "unimatrix-install.py"))
    dest = own
    _write_stubs(_engine_bin(tmp_path))
    (_engine_bin(tmp_path) / "unimatrix-relay.py").write_text("# newer engine root\n", encoding="utf-8")
    _home(monkeypatch, tmp_path)
    rc, out = _run(["--install"], "2.1.316", dest)
    assert rc == 0 and f"installed {len(ui.VENDORED_SCRIPTS)} scripts into {dest}" in out
    assert (dest / "unimatrix-relay.py").read_text(encoding="utf-8") == "# newer engine root\n"


def test_uninstall_removes_everything_and_keeps_foreign(monkeypatch, tmp_path):
    home, _, _ = _default_install(monkeypatch, tmp_path)
    chp = home / ".codex" / "hooks.json"
    data = _hooks_file(chp)
    data["hooks"]["PreToolUse"].append({"matcher": "Bash", "hooks": [{"type": "command", "command": "theirs"}]})
    chp.write_text(json.dumps(data), encoding="utf-8")
    rules = home / ".codex" / "AGENTS.md"
    rules.write_bytes(b"mine\n" + rules.read_bytes())
    buf = io.StringIO()
    assert ui.main(["--uninstall"], out=buf, dest_dir=tmp_path / "dest") == 0
    left = _hooks_file(chp)["hooks"]
    assert left == {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "theirs"}]}]}
    assert (home / ".codex" / "AGENTS.md").read_text(encoding="utf-8") == "mine\n"
    assert not (home / ".gemini" / "GEMINI.md").exists()
    assert not (home / ".gemini" / "config" / "skills.json").exists()
    assert not list((home / ".agents" / "skills").glob("*"))
    assert ui.AGY_HOOK_KEY not in _hooks_file(home / ".gemini" / "config" / "hooks.json")


def test_reinstall_with_changed_engine_root_updates_guard(monkeypatch, tmp_path):
    home, _, _ = _default_install(monkeypatch, tmp_path)
    other = tmp_path / "engine2"
    other.mkdir()
    package = other / "coordinator_core" / "session"
    package.mkdir(parents=True)
    (other / "coordinator_core" / "_engine_stamp").write_text("test-stamp", encoding="utf-8")
    (package / "external_registry.py").write_text("# capability fixture", encoding="utf-8")
    (package.parent / "host_hooks").mkdir(exist_ok=True)
    (package.parent / "host_hooks" / "session_context.py").write_text("# capability fixture", encoding="utf-8")
    (package.parent / "host_hooks" / "codex_lifecycle.py").write_text("# capability fixture", encoding="utf-8")
    (package.parent / "codex_status").mkdir(exist_ok=True)
    (package.parent / "codex_status" / "hook.py").write_text("# capability fixture", encoding="utf-8")
    _ship_registry(other)
    _write_stubs(_engine_bin(tmp_path, "engine2"))
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(other), "published-target"))
    buf = io.StringIO()
    assert ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0
    codex = _hooks_file(home / ".codex" / "hooks.json")["hooks"]
    assert len(codex["PreToolUse"]) == 1 and _fwd(other) not in _shown(codex["SessionStart"][0]["hooks"][1]["command"])
    assert "codex hook present" in buf.getvalue() and "governance engine root: " + str(other) in buf.getvalue()


def test_plain_install_no_claude_on_path_hosts_skip_gate_but_bare_install_refuses(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    monkeypatch.setattr(ui.shutil, "which", lambda name: None)
    buf = io.StringIO()
    assert ui.main(["--install"], dest_dir=tmp_path / "d", out=buf) == 2
    assert not (home / ".codex").exists()
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "codex,agy"], dest_dir=tmp_path / "d", out=buf) == 0
    assert "gate skipped" in buf.getvalue() and (home / ".codex" / "hooks.json").exists()
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "claude,codex"], dest_dir=tmp_path / "d", out=buf) == 2


def _fwd(path):
    return str(path).replace("\\", "/")


def _shown(command):
    """A hook command with its single and double quotes dropped, to assert on its words."""
    return command.replace("'", "").replace('"', "")


def _live_shell(name):
    exe = shutil.which(name)
    if not exe:
        pytest.skip(f"{name} not on PATH")
    flags = ["-NoProfile", "-NonInteractive", "-Command"] if name == "pwsh" else ["-c"]
    return exe, flags


def _run_in_shell(name, command, env):
    exe, flags = _live_shell(name)
    probe = subprocess.run([exe, *flags, "python -c pass"], env=env, capture_output=True, timeout=60)
    if probe.returncode != 0:
        pytest.skip(f"{name} cannot reach python on this box")
    done = subprocess.run([exe, *flags, command], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_hook_command_parses_to_one_argv_under_bash_and_pwsh(monkeypatch, tmp_path, shell):
    _live_shell(shell)
    dest = tmp_path / "dest dir"
    dest.mkdir()
    (dest / "echo_argv.py").write_text("import json,sys;print(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    py = Path(sys.executable)
    monkeypatch.setattr(ui, "_console_python", lambda: py.name)
    env = dict(os.environ, PATH=str(py.parent) + os.pathsep + os.environ.get("PATH", ""))
    engine = str(tmp_path / "engine root").replace("/", os.sep)
    command = ui._hook_command(dest, "echo_argv.py", "--host", "grok", "--engine-root", engine)
    assert "\\" not in command
    assert _run_in_shell(shell, command, env) == ["--host", "grok", "--engine-root", engine.replace("\\", "/")]
    assert ui._engine_args(engine) == ()


def test_interpreter_with_a_space_takes_its_short_form_and_is_quoted_only_without_one(monkeypatch):
    spaced = "\\opt\\Program Files\\py\\python.exe"
    monkeypatch.setattr(ui, "_short_path", lambda exe: "\\opt\\PROGRA~1\\py\\python.exe")
    assert ui._neutral_command([spaced, "x.py"]) == "/opt/PROGRA~1/py/python.exe 'x.py'"
    monkeypatch.setattr(ui, "_short_path", lambda exe: exe)
    assert ui._neutral_command([spaced, "x.py"]) == "\"/opt/Program Files/py/python.exe\" 'x.py'"


class _OsName:
    def __init__(self, name):
        self.name = name

    def __getattr__(self, attr):
        return getattr(os, attr)


def test_quote_argv_is_list2cmdline_on_nt_and_shlex_elsewhere_with_no_single_quote_on_nt(monkeypatch):
    argv = ["/opt/Program Files/py/python.exe", "/opt/a b/x.py", "--to", "it's"]
    monkeypatch.setattr(ui, "os", _OsName("nt"))
    nt = ui._quote_argv(argv)
    assert nt == subprocess.list2cmdline(argv)
    assert nt.startswith('"/opt/Program Files/py/python.exe" "/opt/a b/x.py" --to ') and "'" not in nt.replace("it's", "")
    monkeypatch.setattr(ui, "os", _OsName("posix"))
    assert ui._quote_argv(argv) == " ".join(shlex.quote(a) for a in argv)


def test_agy_hook_commands_carry_no_backslash_on_any_os(tmp_path):
    commands = _agy_commands(ui.agy_hook_entry(tmp_path, str(tmp_path / "eng")))
    assert len(commands) == 4 and all("\\" not in c for c in commands)


def test_tui_status_command_has_no_backslash_for_bash_to_strip(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "settings_home", lambda: Path("C:\\Users\\me\\.coordinator-claude-settings"))  # abs-path-ok: carve-out=coordinator-bin-tests-statusline-door-mirror-fixtures
    for host in ("grok", "agy"):
        cmd = ui._tui_status_command(host, platform="nt")
        assert "\\" not in cmd
        assert ui._status_command_ours({"command": cmd}, host)


def test_tui_status_command_quotes_short_and_spaced_arguments(monkeypatch):
    monkeypatch.setattr(ui, "settings_home", lambda: Path("C:\\Users\\Jo Do\\.coordinator-claude-settings"))  # abs-path-ok: carve-out=coordinator-bin-tests-statusline-door-mirror-fixtures
    monkeypatch.setattr(ui, "_short_path", lambda p: p.replace("Jo Do", "JODO~1"))
    assert shlex.split(ui._tui_status_command("agy", platform="nt")) == [
        "C:/Users/JODO~1/.coordinator-claude-settings/bin/statusline.exe", "agy"]  # abs-path-ok: carve-out=coordinator-bin-tests-statusline-door-mirror-fixtures
    monkeypatch.setattr(ui, "_short_path", lambda p: p)
    assert shlex.split(ui._tui_status_command("agy", platform="nt")) == [
        "C:/Users/Jo Do/.coordinator-claude-settings/bin/statusline.exe", "agy"]  # abs-path-ok: carve-out=coordinator-bin-tests-statusline-door-mirror-fixtures


def test_hook_command_is_forward_slash_quoted_and_old_forms_are_still_claimed(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "_console_python", lambda: "python.exe")
    command = ui._hook_command("u\\me\\.coord", ui.GUARD_SCRIPT, "--host", "grok", "--engine-root", "d\\e")
    assert command == "python.exe 'u/me/.coord/unimatrix-host-guard.py' '--host' 'grok' '--engine-root' 'd/e'"
    old = [r'python.exe u\me\.coord\unimatrix-host-guard.py --host grok --engine-root d\e',
           "python 'x/unimatrix-host-guard.py' --host grok"]
    for cmd in (command, *old):
        group = {"hooks": [{"type": "command", "command": cmd}]}
        assert ui._grok_group_ours(group)
        script_path = shlex.split(cmd, posix="\\" not in cmd)[1].strip("\"'").replace("\\", "/")
        assert ui._codex_ours({"hooks": [{"type": "command", "command": cmd.replace("grok", "codex")}]}, Path(script_path).parent)
    assert not ui._grok_group_ours({"hooks": [{"command": command.replace("grok", "codex")}]})


def _grok_guard_commands(hooks_file):
    groups = json.loads(hooks_file.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    return [(g.get("matcher"), h["command"]) for g in groups for h in g["hooks"]]


@pytest.mark.parametrize("scripts", [
    (),
    ("grok-session-start.py",),
    ("grok-session-context.py",),
    ("grok-session-start.py", "grok-session-context.py"),
])
def test_hosts_grok_ships_the_adapter_and_registers_available_hooks(monkeypatch, tmp_path, scripts):
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    monkeypatch.delenv("GROK_HOME", raising=False)
    monkeypatch.setattr(ui.shutil, "which", lambda name: None)
    script_dir = ui.PLUGIN_ROOT / "hooks" / "scripts"
    if scripts:
        script_dir.mkdir(parents=True)
    for name in scripts:
        (script_dir / name).touch()
    (home / ".grok").mkdir()
    dest = tmp_path / "d"
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], dest_dir=dest, out=buf) == 0
    assert (dest / "unimatrix-peer-grok.py").is_file()
    assert not (home / ".codex" / "hooks.json").exists()
    assert not (home / ".gemini" / "config" / "hooks.json").exists()
    assert not (home / ".gemini").exists()
    assert tomllib.loads((home / ".grok" / "config.toml").read_text())["ui"]["status_line"]["type"] == "command"
    assert not (home / ".grok" / "hooks.json").exists()
    hooks_file = home / ".grok" / "hooks" / "coordinator.json"
    ((matcher, command),) = _grok_guard_commands(hooks_file)
    assert "unimatrix-host-guard.py" in command and "--host grok" in _shown(command)
    events = json.loads(hooks_file.read_text(encoding="utf-8"))["hooks"]
    if len(scripts) == 2:
        group, = events["SessionStart"]
        assert set(group) == {"hooks"}
        handler, = group["hooks"]
        assert handler["type"] == "command" and handler["timeout"] == 15
        assert shlex.split(handler["command"])[1:] == [(script_dir / scripts[0]).as_posix()]
    else:
        assert "SessionStart" not in events
    for tool in ("Bash", "run_command", "Edit", "Write", "MultiEdit", "NotebookEdit", "edit_file", "write_file",
                 "spawn_subagent"):
        assert tool in matcher.split("|")
    assert "read_file" not in matcher.split("|")
    assert "grok hook created" in buf.getvalue()
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok,bogus"], dest_dir=dest, out=buf) == 2


def test_default_hosts_register_grok_hook_under_hooks_path_and_leave_grok_home_alone(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    grok_home = tmp_path / "grok-home"
    grok_home.mkdir()
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.setattr(ui.shutil, "which", lambda name: None)
    hp = tmp_path / "cfg" / "h.json"
    hp.parent.mkdir()
    chp = tmp_path / "cfg" / "c.json"
    dest = tmp_path / "d"
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=dest, out=buf, hooks_path=hp,
                 codex_hooks=chp, codex_trust=lambda p: (True, "x"))
    assert rc in (0, 7), buf.getvalue()
    assert list(grok_home.iterdir()) == []
    ((_, command),) = _grok_guard_commands(hp.with_name("grok-hooks.json"))
    assert "unimatrix-host-guard.py" in command and "--host grok" in _shown(command)
    # codex's own guard entry is a different host's and is not the grok one
    assert ui.CODEX_HOOK_MCP_SERVER in chp.read_text(encoding="utf-8")


def test_uninstall_removes_only_the_grok_hook_entry(tmp_path):
    ghp = tmp_path / "grok-hooks.json"
    foreign = {"theme": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": "theirs"}]}], "SessionStart": [{"hooks": [
            {"type": "command", "command": "theirs-too"}]}]}}
    ghp.write_text(json.dumps(foreign, indent=2) + "\n", encoding="utf-8")
    assert ui.seed_grok_hook(ghp, tmp_path) == "added"
    assert ui.seed_grok_hook(ghp, tmp_path) == "present"
    assert len(_grok_guard_commands(ghp)) == 2
    buf = io.StringIO()
    rc = ui.main(["--uninstall", "--hosts", "grok"], out=buf, hooks_path=tmp_path / "h.json")
    assert rc == 0 and "grok hook removed" in buf.getvalue()
    assert json.loads(ghp.read_text(encoding="utf-8")) == foreign


def test_grok_sessionstart_replaces_duplicates_and_uninstalls_only_owned_handlers(monkeypatch, tmp_path):
    plugin = tmp_path / "plugin with spaces"
    monkeypatch.setattr(ui, "PLUGIN_ROOT", plugin)
    script_dir = plugin / "hooks" / "scripts"
    script_dir.mkdir(parents=True)
    for name in ("grok-session-start.py", "grok-session-context.py"):
        (script_dir / name).touch()
    monkeypatch.setattr(ui, "forced_command_interpreter", lambda *a, **k: "python.exe")
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok-home"))
    ghp = ui.grok_hooks_path()
    ghp.parent.mkdir(parents=True)
    foreign ={"type": "command", "command": "python /foreign/grok-session-start.py.backup"}
    owned = {"type": "command", "command": "python /old/hooks/scripts/grok-session-start.py"}
    foreign_handler = {**owned, "type": "custom"}
    current = {"hooks": [{"type": "command", "timeout": 15,
                         "command": f"python.exe '{(script_dir / 'grok-session-start.py').as_posix()}'"}]}
    mixed = {"matcher": "new", "custom": True, "hooks": [foreign, foreign_handler, owned]}
    kept = {**mixed, "hooks": [foreign, foreign_handler]}
    unrelated = {"hooks": [foreign]}
    data = {"theme": "x", "hooks": {"SessionStart": [mixed, current, current], "Stop": [unrelated]}}
    ghp.write_text(json.dumps(data), encoding="utf-8")

    assert ui.seed_grok_hook(ghp, tmp_path) == "updated"
    once = ghp.read_bytes()
    assert json.loads(once)["hooks"]["SessionStart"] == [kept, current]
    assert ui.seed_grok_hook(ghp, tmp_path) == "present"
    assert ghp.read_bytes() == once

    (script_dir / "grok-session-context.py").unlink()
    assert ui.seed_grok_hook(ghp, tmp_path) == "updated"
    assert json.loads(ghp.read_bytes())["hooks"]["SessionStart"] == [kept]
    assert len(_grok_guard_commands(ghp)) == 1
    (script_dir / "grok-session-context.py").touch()
    assert ui.seed_grok_hook(ghp, tmp_path) == "updated"
    assert ui.main(["--uninstall", "--hosts", "grok"], dest_dir=tmp_path, out=io.StringIO()) == 0
    assert json.loads(ghp.read_bytes()) == {"theme": "x", "hooks": {
        "SessionStart": [kept], "Stop": [unrelated],
    }}


def test_grok_seed_preserves_non_list_sessionstart_and_installs_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path)
    scripts = tmp_path / "hooks" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("grok-session-start.py", "grok-session-context.py"):
        (scripts / name).touch()
    path = tmp_path / "coordinator.json"
    foreign = {"custom": True}
    path.write_text(json.dumps({"hooks": {"SessionStart": foreign}}), encoding="utf-8")

    assert ui.seed_grok_hook(path, tmp_path) == "added"
    assert len(_grok_guard_commands(path)) == 1
    assert json.loads(path.read_bytes())["hooks"]["SessionStart"] == foreign


def _stale_grok_file(path, foreign):
    old = ui.grok_hook_entry(path.parent, "/engine")
    old["matcher"] = old["matcher"].replace("|search_replace", "").replace("search_replace|", "")
    old["hooks"][0]["command"] = old["hooks"][0]["command"].replace('"', "").replace("/", "\\")
    assert old["matcher"] != ui.GROK_TOOL_MATCHER
    path.write_text(json.dumps({"hooks": {"PreToolUse": [foreign, old]}}, indent=2) + "\n", encoding="utf-8")


def test_refresh_grok_hook_rerenders_a_stale_group_keeps_foreign_and_leaves_a_current_file_alone(tmp_path):
    ghp = tmp_path / "hooks" / "coordinator.json"
    ghp.parent.mkdir()
    foreign = {"matcher": "Bash", "hooks": [{"type": "command", "command": "theirs"}]}
    _stale_grok_file(ghp, foreign)
    assert ui.refresh_grok_hook(ghp, tmp_path, "/engine") == "updated"
    assert json.loads(ghp.read_text(encoding="utf-8"))["hooks"]["PreToolUse"] == [
        foreign, ui.grok_hook_entry(tmp_path, "/engine")]
    mtime = ghp.stat().st_mtime_ns
    raw = ghp.read_bytes()
    assert ui.refresh_grok_hook(ghp, tmp_path, "/engine") == "present"
    assert ghp.read_bytes() == raw and ghp.stat().st_mtime_ns == mtime


def test_refresh_grok_hook_creates_nothing_and_skips_an_unresolved_engine(tmp_path):
    ghp = tmp_path / "hooks.json"
    assert ui.refresh_grok_hook(ghp, tmp_path, "/engine") == "absent" and not ghp.exists()
    theirs = json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "theirs"}]}]}}) + "\n"
    ghp.write_text(theirs, encoding="utf-8")
    assert ui.refresh_grok_hook(ghp, tmp_path, "/engine") == "absent" and ghp.read_text(encoding="utf-8") == theirs
    _stale_grok_file(ghp, {"hooks": []})
    raw = ghp.read_bytes()
    assert ui.refresh_grok_hook(ghp, tmp_path, None) == "absent" and ghp.read_bytes() == raw


def test_main_refresh_hooks_rerenders_a_stale_grok_file_without_install(tmp_path):
    hooks = tmp_path / "h.json"
    ghp = hooks.with_name("grok-hooks.json")
    _stale_grok_file(ghp, {"hooks": []})
    buf = io.StringIO()
    dest = tmp_path / "unimatrix"
    rc = ui.main(["--refresh-hooks"], out=buf, hooks_path=hooks, dest_dir=dest)
    assert rc == 0 and "grok hook updated" in buf.getvalue()
    engine = ui.resolve_engine_root()[0]
    assert json.loads(ghp.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][-1] == ui.grok_hook_entry(dest, engine)
    assert not dest.exists()


def test_seed_grok_hook_heals_a_stale_engine_root_and_uninstall_empties_it(tmp_path):
    ghp = tmp_path / "hooks.json"
    assert ui.seed_grok_hook(ghp, tmp_path, "/old") == "created"
    stale = json.loads(ghp.read_text(encoding="utf-8"))
    stale["hooks"]["PreToolUse"][-1]["hooks"][0]["command"] += " --engine-root /old"
    ghp.write_text(json.dumps(stale), encoding="utf-8")
    assert ui.seed_grok_hook(ghp, tmp_path, "/new") == "updated"
    ((_, command),) = _grok_guard_commands(ghp)
    assert "/new" not in command and "/old" not in command
    assert ui.unseed_grok_hook(ghp) == "removed"
    assert json.loads(ghp.read_text(encoding="utf-8")) == {}
    assert ui.unseed_grok_hook(ghp) == "absent"


def _listed_handler(identity):
    """A hooks/list row's handler fields as real Codex reports them: `command`, or server/tool for an mcp_tool."""
    if identity.startswith("mcp:"):
        server, tool = identity[4:].split("/", 1)
        return {"handlerType": "mcpTool", "server": server, "tool": tool}
    return {"handlerType": "command", "command": identity}


class _FakeCodex:
    """A codex app-server stand-in: hooks/list rows from `rows`, config/value/write marks them trusted."""

    def __init__(self, hooks_file, commands, trust_works=True, disabled=False, hide_guard=False,
                 hide_session=False, relist=None, rpc_error=None):
        self.out = []
        self.rows = []
        self.trust_works = trust_works
        self.relist = relist
        self.rpc_error = rpc_error
        self.lists = 0
        for i, (event, cmd) in enumerate(commands):
            if hide_guard and event == "preToolUse" and ("host-guard" in cmd or cmd.startswith("mcp:")):
                continue
            if hide_session and event == "sessionStart":
                continue
            self.rows.append({"key": f"k{i}", "eventName": event, **_listed_handler(cmd), "sourcePath": str(hooks_file),
                              "enabled": not (disabled and event == "preToolUse"), "currentHash": f"h{i}"})
        self.stdin = self
        self.stdout = self

    def write(self, line):
        msg = json.loads(line)
        if "id" not in msg:
            return
        if self.rpc_error and msg["method"] == self.rpc_error:
            self.out.append(json.dumps({"id": msg["id"], "error": {"message": "boom"}}) + "\n")
            return
        res = {}
        if msg["method"] == "hooks/list":
            self.lists += 1
            rows = [dict(r) for r in self.rows]
            if self.lists > 1 and self.relist:
                rows = self.relist(rows)
            res = {"data": [{"hooks": rows}]}
        elif msg["method"] == "config/value/write" and self.trust_works:
            key = msg["params"]["keyPath"].split('"')[1]
            for r in self.rows:
                if r["key"] == key:
                    r["trustedHash"] = msg["params"]["value"]
        self.out.append(json.dumps({"id": msg["id"], "result": res}) + "\n")

    def flush(self):
        pass

    def readline(self):
        return self.out.pop(0) if self.out else ""

    def kill(self):
        pass

    def wait(self):
        pass


def _trust_with(monkeypatch, tmp_path, **kw):
    chp = tmp_path / "hooks.json"
    ui.seed_codex_hook(chp, tmp_path, str(tmp_path))
    data = _hooks_file(chp)
    data["hooks"]["PreToolUse"].append({"matcher": "Bash", "hooks": [{"type": "command", "command": "theirs"}]})
    chp.write_text(json.dumps(data), encoding="utf-8")
    cmds = [(event[0].lower() + event[1:], ui._codex_handler_identity(handler))
            for event, groups in data["hooks"].items()
            for group in groups for handler in group.get("hooks", [])]
    fake = _FakeCodex(chp, cmds, **kw)
    monkeypatch.setattr(ui.shutil, "which", lambda n: "/bin/codex")
    monkeypatch.setattr(ui.subprocess, "Popen", lambda *a, **k: fake)
    return ui.trust_codex_hook(chp, dest_dir=tmp_path), fake


def test_trust_covers_guard_and_skips_foreign(monkeypatch, tmp_path):
    (ok, note), fake = _trust_with(monkeypatch, tmp_path)
    assert ok, note
    assert len([r for r in fake.rows if r.get("trustedHash")]) == 11
    assert all(r.get("trustedHash") == r["currentHash"] for r in fake.rows if r.get("command") != "theirs")
    assert next(r for r in fake.rows if r.get("command") == "theirs").get("trustedHash") is None


def test_native_trust_renews_only_changed_owned_hashes(monkeypatch, tmp_path):
    (ok, note), fake = _trust_with(monkeypatch, tmp_path)
    assert ok, note
    writes = []
    original = fake.write

    def write(line):
        msg = json.loads(line)
        if msg.get("method") == "config/value/write":
            writes.append(msg)
        return original(line)

    fake.write = write
    assert ui.trust_codex_hook(tmp_path / "hooks.json", dest_dir=tmp_path)[0] is True
    assert writes == []
    fake.rows[0]["currentHash"] = "owned-script-changed"
    assert ui.trust_codex_hook(tmp_path / "hooks.json", dest_dir=tmp_path)[0] is True
    assert len(writes) == 1 and writes[0]["params"]["value"] == "owned-script-changed"


def _drop(event):
    return lambda rows: [r for r in rows if r["eventName"] != event]


def _blank(field):
    def fn(rows):
        for r in rows:
            r.pop(field, None)
        return rows
    return fn


def _set(field, value):
    def fn(rows):
        for r in rows:
            r[field] = value
        return rows
    return fn


def _trust_status_only(rows):
    for r in rows:
        r.pop("trustedHash", None)
        r["trustStatus"] = "trusted"
    return rows


def _duplicate_guard(rows):
    return rows + [dict(r, key="dup") for r in rows if r["eventName"] == "preToolUse" and r.get("command") != "theirs"]


def _rehash(rows):
    for r in rows:
        r["currentHash"] = "changed"
    return rows


@pytest.mark.parametrize("kw", [
    {"disabled": True}, {"trust_works": False}, {"hide_guard": True}, {"hide_session": True},
    {"relist": lambda rows: []},
    {"relist": _drop("sessionStart")},
    {"relist": _drop("preToolUse")},
    {"relist": _blank("trustedHash")},
    {"relist": _blank("currentHash")},
    {"relist": _set("trustedHash", "")},
    {"relist": _set("enabled", None)},
    {"relist": _set("trustedHash", "stale")},
    {"relist": _duplicate_guard},
    {"relist": _rehash},
    {"rpc_error": "hooks/list"},
    {"rpc_error": "config/value/write"},
], ids=lambda v: None)
def test_unverifiable_trust_is_refused(monkeypatch, tmp_path, kw):
    (ok, note), _ = _trust_with(monkeypatch, tmp_path, **kw)
    assert ok is False and note


def test_trust_status_without_trusted_hash_is_accepted_as_real_codex_reports_it(monkeypatch, tmp_path):
    (ok, note), _ = _trust_with(monkeypatch, tmp_path, relist=_trust_status_only)
    assert ok, note


def test_second_discovery_empty_is_not_trusted(monkeypatch, tmp_path):
    (ok, note), _ = _trust_with(monkeypatch, tmp_path, relist=lambda rows: [])
    assert not ok and "did not discover" in note


def test_absent_hashes_on_verification_are_not_trusted(monkeypatch, tmp_path):
    (ok, _), _ = _trust_with(monkeypatch, tmp_path, relist=lambda rows: [
        {k: v for k, v in r.items() if k not in ("currentHash", "trustedHash")} for r in rows])
    assert not ok


def test_hashes_absent_before_write_are_refused(monkeypatch, tmp_path):
    (ok, note), fake = _trust_with(monkeypatch, tmp_path, hide_session=True)
    assert not ok and "sessionstart" in note
    assert all("trustedHash" not in r for r in fake.rows)


def test_trust_refuses_a_hooks_file_without_both_handlers(monkeypatch, tmp_path):
    chp = tmp_path / "hooks.json"
    chp.write_text(json.dumps({"hooks": {"SessionStart": []}}), encoding="utf-8")
    monkeypatch.setattr(ui.shutil, "which", lambda n: "/bin/codex")
    monkeypatch.setattr(ui.subprocess, "Popen", lambda *a, **k: _FakeCodex(chp, []))
    ok, note = ui.trust_codex_hook(chp)
    assert not ok and "exactly one" in note


_DAEMON_FORKING_CODEX = '''
import json, os, subprocess, sys
cfg = json.load(open(os.environ["STUB_CFG"]))
flags = {"creationflags": 0x8 | 0x200} if os.name == "nt" else {"start_new_session": True}
daemon = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)", "codex", "app-server", "--managed-daemon", os.environ["CODEX_HOME"]],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
open(cfg["pidfile"], "w").write(str(daemon.pid))
if cfg["mode"] == "die":
    sys.exit(0)
trusted = {}
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    res = {}
    if msg["method"] == "hooks/list":
        res = {"data": [{"hooks": [dict(r, trustedHash=trusted[r["key"]]) if r["key"] in trusted else r for r in cfg["rows"]]}]}
    elif msg["method"] == "config/value/write":
        trusted[msg["params"]["keyPath"].split('"')[1]] = msg["params"]["value"]
    print(json.dumps({"id": msg["id"], "result": res}), flush=True)
'''


def _daemon_pids_under(home):
    psutil = pytest.importorskip("psutil")
    found = []
    for p in psutil.process_iter():
        try:
            if str(home) in " ".join(p.cmdline()) or p.environ().get("CODEX_HOME") == str(home):
                found.append(p.pid)
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
            continue
    return found


@pytest.mark.parametrize("mode", ["ok", "die"])
def test_trust_reaps_the_codex_daemon_left_under_its_codex_home(monkeypatch, tmp_path, mode):
    psutil = pytest.importorskip("psutil")
    home = tmp_path / "codex-home"
    home.mkdir()
    chp = home / "hooks.json"
    ui.seed_codex_hook(chp, tmp_path, str(tmp_path))
    data = _hooks_file(chp)
    handlers = [(event, ui._codex_handler_identity(handler)) for event, groups in data["hooks"].items()
                for group in groups for handler in group.get("hooks", [])]
    rows = [{"key": f"k{i}", "eventName": event[0].lower() + event[1:], **_listed_handler(command),
             "sourcePath": str(chp), "enabled": True, "currentHash": f"h{i}"}
            for i, (event, command) in enumerate(handlers)]
    stub = tmp_path / "codex_stub.py"
    stub.write_text(_DAEMON_FORKING_CODEX, encoding="utf-8")
    pidfile = tmp_path / "daemon.pid"
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"pidfile": str(pidfile), "mode": mode, "rows": rows}), encoding="utf-8")
    monkeypatch.setenv("STUB_CFG", str(cfg))
    monkeypatch.setattr(ui.shutil, "which", lambda n: sys.executable)
    real_popen = ui.subprocess.Popen
    monkeypatch.setattr(ui.subprocess, "Popen", lambda argv, **k: real_popen([sys.executable, str(stub), *argv[1:]], **k))
    tripwire = sys.modules.get("coordinator_core.conftest")  # trap: absent where no coordinator_core tree sits beside bin/
    if tripwire is not None:
        own_tree = tripwire._is_own_process_tree
        monkeypatch.setattr(
            tripwire, "_is_own_process_tree",
            lambda pid: own_tree(pid) or (pidfile.exists() and pid == int(pidfile.read_text(encoding="utf-8"))))
    try:
        ok, note = ui.trust_codex_hook(chp, dest_dir=tmp_path)
        assert ok is (mode == "ok"), note
        assert pidfile.exists()
        daemon = int(pidfile.read_text(encoding="utf-8"))
        assert not psutil.pid_exists(daemon)
        assert _daemon_pids_under(home) == []
    finally:
        if pidfile.exists() and psutil.pid_exists(int(pidfile.read_text(encoding="utf-8"))):
            psutil.Process(int(pidfile.read_text(encoding="utf-8"))).kill()


def test_trust_reap_failure_never_raises_out(monkeypatch, tmp_path):
    calls = []

    def boom(root, since=None):
        calls.append((root, since))
        raise RuntimeError("enumeration failed")

    monkeypatch.setattr(ui, "reap_codex_home", boom)
    (ok, note), _ = _trust_with(monkeypatch, tmp_path)
    assert ok, note
    assert len(calls) == 1


def test_trust_reap_spares_daemons_older_than_the_call(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(ui, "reap_codex_home", lambda root, since=None: calls.append((root, since)) or [])
    before = time.time()
    (ok, note), _ = _trust_with(monkeypatch, tmp_path)
    assert ok, note
    assert len(calls) == 1
    root, since = calls[0]
    assert root == tmp_path and since is not None and before - 5 <= since <= time.time()


@pytest.mark.parametrize("trust_result", [
    (False, "codex not on PATH; hook stays untrusted until reviewed in /hooks"),
    (False, "codex did not discover the pretooluse handler (features.hooks disabled?)"),
    (False, "codex hook trust failed: boom"),
    (False, "codex app-server did not start: nope"),
])
def test_main_every_trust_failure_is_nonzero_and_keeps_doctrine(monkeypatch, tmp_path, trust_result):
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf,
                 codex_trust=lambda p: trust_result)
    out = buf.getvalue()
    assert rc != 0 and "governance verification FAILED" in out and "hook wiring/trust verified" not in out
    assert ui.DOCTRINE_BEGIN in (home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")


def test_main_reports_governance_verification_failed(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf,
                 hooks_path=tmp_path / "h.json", codex_hooks=tmp_path / "c.json",
                 codex_trust=lambda p: (False, "PreToolUse is disabled"))
    out = buf.getvalue()
    assert rc != 0 and "governance verification FAILED" in out and "governance verified" not in out


def test_main_success_says_wiring_verified_and_enforcement_unverified(monkeypatch, tmp_path, _engine):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf,
                 codex_trust=lambda p: (True, "trusted 2 hook(s)"))
    out = buf.getvalue()
    assert rc == 0 and "hook wiring/trust verified" in out
    assert "governance verified" not in out and "enforcement UNVERIFIED until the C6" in out


# Split so the publish rename (authoring key -> published key) cannot collapse the two
# registry keys into one: a repeated keyword is a SyntaxError in the published mirror.
_AUTHORING_KEY = "project_" + "agent-klabauter"


def _registry(monkeypatch, tmp_path, **repos):
    ml = tmp_path / "machine-local"
    ml.mkdir(exist_ok=True)
    body = "[repos]\n" + "".join(f'{k} = "{Path(v).as_posix()}"\n' for k, v in repos.items())
    (ml / "registry.local.toml").write_text(body, encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(ml))
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)


def _stamped_root(path):
    (path / "coordinator_core").mkdir(parents=True)
    (path / "coordinator_core" / "_engine_stamp").write_text("stamped\n", encoding="utf-8")
    return path


def test_resolver_returns_published_klabauter_never_the_authoring_checkout(monkeypatch, tmp_path):
    klabauter = _stamped_root(tmp_path / "klabauter")
    authoring = _stamped_root(tmp_path / "authoring")
    _registry(monkeypatch, tmp_path, **{"agent_klabauter": klabauter, _AUTHORING_KEY: authoring})
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "std-doctrine" / "coordinator")
    root, prov = _REAL_RESOLVE()
    assert root == str(klabauter) and "repos.agent_klabauter" in prov


@pytest.mark.parametrize("repos", ["none", "unstamped", "authoring-only"])
def test_resolver_refuses_naming_the_key_when_klabauter_is_not_published(monkeypatch, tmp_path, repos):
    authoring = _stamped_root(tmp_path / "authoring")
    kwargs = {"none": {}, "authoring-only": {_AUTHORING_KEY: authoring},
              "unstamped": {"agent_klabauter": tmp_path}}[repos]
    _registry(monkeypatch, tmp_path, **kwargs)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "std-doctrine" / "coordinator")
    root, prov = _REAL_RESOLVE()
    assert root is None and "repos.agent_klabauter" in prov


def test_default_install_resolves_engine_root_through_settings_home_door(monkeypatch, tmp_path):
    root = tmp_path / "door-root"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("stamped\n", encoding="utf-8")
    (root / "coordinator_core" / "session").mkdir()
    (root / "coordinator_core" / "session" / "external_registry.py").write_text("# capability fixture", encoding="utf-8")
    (root / "coordinator_core" / "host_hooks").mkdir(exist_ok=True)
    (root / "coordinator_core" / "host_hooks" / "session_context.py").write_text("# capability fixture", encoding="utf-8")
    (root / "coordinator_core" / "host_hooks" / "codex_lifecycle.py").write_text("# capability fixture", encoding="utf-8")
    (root / "coordinator_core" / "codex_status").mkdir(exist_ok=True)
    (root / "coordinator_core" / "codex_status" / "hook.py").write_text("# capability fixture", encoding="utf-8")
    _ship_registry(root)
    _write_stubs(_engine_bin(tmp_path, "door-root"))
    monkeypatch.setattr(ui, "resolve_engine_root", _REAL_RESOLVE)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "std-doctrine" / "coordinator")
    _registry(monkeypatch, tmp_path, agent_klabauter=root)
    home, rc, out = _default_install(monkeypatch, tmp_path)
    assert rc == 0 and f"governance engine root: {root} (published klabauter (repos.agent_klabauter))" in out
    assert "governance DEGRADED" not in out
    codex = _hooks_file(home / ".codex" / "hooks.json")["hooks"]["SessionStart"][0]["hooks"][1]["command"]
    agy = _hooks_file(home / ".gemini" / "config" / "hooks.json")[ui.AGY_HOOK_KEY]["PreToolUse"][0]["hooks"][0]["command"]
    assert "--engine-root" not in _shown(codex) and "--engine-root" not in _shown(agy)


def test_degraded_line_names_the_resolver_failure_reason(monkeypatch, tmp_path):
    bin_dir = tmp_path / "fakeplugin" / "bin"
    shim_dir = tmp_path / "fakeplugin" / "lib" / "resolve-agent-klabauter"
    shim_dir.mkdir(parents=True)
    bin_dir.mkdir(parents=True)
    (shim_dir / "_resolve_agent_klabauter.py").write_text(
        "def _resolve_published_engine(ml):\n    return None\n"
        "def _ml_dir():\n    raise RuntimeError('no engine root\\nfix it')\n", encoding="utf-8")
    monkeypatch.setattr(ui, "resolve_engine_root", _REAL_RESOLVE)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "std-doctrine" / "coordinator")
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    # _seed() caches the doctrine-seed module from _BIN_DIR; load the real one before _BIN_DIR points at
    # the fake plugin, or this test passes only when an earlier test happened to load it.
    ui._seed()
    # The full-install fixture spells out --hosts, which loads the host registry from beside the installer: an
    # installed plugin carries it in lib/.
    (bin_dir / "lib").mkdir()
    shutil.copy2(ui._load_host_registry().__file__, bin_dir / "lib" / ui.HOST_REGISTRY_REL[-1])
    monkeypatch.setattr(ui, "_BIN_DIR", bin_dir)
    home, rc, out = _default_install(monkeypatch, tmp_path)
    assert rc == 7 and "REFUSE: engine root unresolved (resolver failed: no engine root)" in out
    assert not (home / ".codex" / "hooks.json").exists()


class _Proc:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


def _scheduler(task_exists=True):
    calls = []

    def run(*args):
        calls.append(args)
        return _Proc(0 if args[0] != "/Query" or task_exists else 1)

    return run, calls


def test_macos_login_agent_reruns_autolink_on_an_interval_without_keepalive(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    dest, agents = tmp_path / "unimatrix", tmp_path / "LaunchAgents"
    assert ui.register_login_agent(dest, agents)[0] == "created"
    [plist] = list(agents.iterdir())
    import plistlib
    spec = plistlib.loads(plist.read_bytes())
    assert plist.name == f"{ui.LOGIN_AGENT_LABEL}.plist" and spec["Label"] == ui.LOGIN_AGENT_LABEL
    assert spec["RunAtLoad"] is True
    assert spec["StartInterval"] == 60 and spec["AbandonProcessGroup"] is True
    assert "KeepAlive" not in spec
    assert spec["ProgramArguments"] == [sys.executable, str(dest / ui.AUTOLINK_SCRIPT)]
    assert spec["ProgramArguments"][1].startswith(str(tmp_path))


def test_login_agent_runs_the_unimatrix_python_pin_whichever_python_reinstalls(monkeypatch, tmp_path):
    """A reinstall from a different interpreter leaves a pinned plist byte-identical: no reload, no grant loss."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(ui, "_pin_value", lambda: "/pinned/python3")  # abs-path-ok: synthetic pin, never opened
    dest, agents = tmp_path / "unimatrix", tmp_path / "LaunchAgents"
    assert ui.register_login_agent(dest, agents)[0] == "created"
    import plistlib
    [plist] = list(agents.iterdir())
    assert plistlib.loads(plist.read_bytes())["ProgramArguments"][0] == "/pinned/python3"
    monkeypatch.setattr(sys, "executable", "/other/python3.15")  # abs-path-ok: synthetic, never opened
    assert ui.register_login_agent(dest, agents)[0] == "present"


def test_first_install_pins_the_interpreter_the_login_agent_already_runs(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    granted = tmp_path / "granted-python3"
    granted.write_text("")
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setattr(ui, "_pin_value", lambda: str(granted))
    ui.register_login_agent(tmp_path / "unimatrix", agents)
    written = []
    monkeypatch.setattr(ui, "_pin_raw", lambda: None)
    monkeypatch.setattr(ui, "_write_pin", lambda interp: written.append(interp) or True)
    monkeypatch.setattr(sys, "executable", "/other/python3.15")  # abs-path-ok: synthetic, never opened
    assert ui.record_python_pin(agents) == str(granted) and written == [str(granted)]


def test_first_install_without_a_login_agent_pins_the_installing_python(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    written = []
    monkeypatch.setattr(ui, "_pin_raw", lambda: None)
    monkeypatch.setattr(ui, "_write_pin", lambda interp: written.append(interp) or True)
    assert ui.record_python_pin(tmp_path / "LaunchAgents") == sys.executable and written == [sys.executable]


def test_a_live_pin_is_never_overwritten(monkeypatch, tmp_path):
    live = tmp_path / "live-python3"
    live.write_text("")
    monkeypatch.setattr(ui, "_pin_raw", lambda: str(live))
    assert ui.record_python_pin(tmp_path) is None  # autouse _write_pin fails the test on any write


def test_a_pin_whose_file_is_absent_is_repinned_to_the_installing_python(monkeypatch, tmp_path):
    written = []
    monkeypatch.setattr(ui, "_pin_raw", lambda: str(tmp_path / "gone-python3"))
    monkeypatch.setattr(ui, "_write_pin", lambda interp: written.append(interp) or True)
    assert ui.record_python_pin(tmp_path) == sys.executable and written == [sys.executable]


def test_linux_login_unit_carries_no_interval_or_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    text = ui._login_agent_text(tmp_path / "unimatrix").decode("utf-8")
    assert "Type=oneshot" in text
    assert not any(k in text for k in ("StartInterval", "Restart=", "OnUnitActiveSec"))


def test_login_agent_reinstall_leaves_one_registration_and_heals_a_stale_one(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    agents = tmp_path / "LaunchAgents"
    ui.register_login_agent(tmp_path / "a", agents)
    assert ui.register_login_agent(tmp_path / "a", agents)[0] == "present"
    assert ui.register_login_agent(tmp_path / "b", agents)[0] == "updated"
    [plist] = list(agents.iterdir())
    assert str(tmp_path / "b") in plist.read_text(encoding="utf-8", errors="replace")


def test_login_agent_uninstall_removes_it_and_tolerates_absence(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    agents = tmp_path / "LaunchAgents"
    assert ui.unregister_login_agent(agents) == "absent"
    ui.register_login_agent(tmp_path / "a", agents)
    assert ui.unregister_login_agent(agents) == "removed"
    assert list(agents.iterdir()) == [] and ui.unregister_login_agent(agents) == "absent"


def _launchctl_log(loaded=True):
    calls = []

    def run(*args):
        calls.append(args)
        return _Proc(0 if loaded or args[0] != "print" else 113)

    return run, calls


def test_uninstall_agy_plugin_tree_removes_the_tree_and_says_so(tmp_path):
    tree = tmp_path / "plugins" / "coordinator"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "f.txt").write_text("x", encoding="utf-8")
    sibling = tmp_path / "plugins" / "other"
    sibling.mkdir()
    assert ui.uninstall_agy_plugin_tree(tmp_path) == f"removed {tree}"
    assert not tree.exists() and sibling.is_dir()
    assert ui.uninstall_agy_plugin_tree(tmp_path) == "absent"


def test_uninstall_command_removes_the_agy_plugin_tree_not_only_the_registration(tmp_path):
    hp = tmp_path / "h.json"
    tree = tmp_path / "plugins" / "coordinator"
    tree.mkdir(parents=True)
    (tree / "plugin.json").write_text("{}", encoding="utf-8")
    rc, out = _run(["--uninstall", "--hosts", "agy"], None, tmp_path / "dest", hp)
    assert rc == 0 and f"agy plugin tree removed {tree}" in out
    assert not tree.exists()


def test_remove_login_agent_boots_out_and_unlinks_the_plist(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    agents = tmp_path / "LaunchAgents"
    ui.register_login_agent(tmp_path / "a", agents)
    plist = agents / f"{ui.LOGIN_AGENT_LABEL}.plist"
    assert plist.exists()
    run, calls = _launchctl_log()
    assert ui.remove_login_agent(run, 501, agents) == "removed"
    assert ("bootout", f"gui/501/{ui.LOGIN_AGENT_LABEL}") in calls and not plist.exists()
    assert ui.remove_login_agent(_launchctl_log(loaded=False)[0], 501, agents) == "absent"


def test_remove_login_agent_refused_by_the_machine_mutation_switch_prints_the_command_and_unlinks(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    agents = tmp_path / "LaunchAgents"
    ui.register_login_agent(tmp_path / "a", agents)
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    run, calls = _launchctl_log()
    res = ui.remove_login_agent(run, 501, agents)
    assert res.startswith("cannot-reverse-safely") and f"launchctl bootout gui/501/{ui.LOGIN_AGENT_LABEL}" in res
    assert calls == [] and list(agents.iterdir()) == []


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_remove_login_agent_is_a_noop_off_darwin(monkeypatch, tmp_path, platform):
    monkeypatch.setattr(sys, "platform", platform)
    run, calls = _launchctl_log()
    assert ui.remove_login_agent(run, 501, tmp_path) == "absent" and calls == []


def test_uninstall_command_boots_the_login_agent_out(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    agents = tmp_path / "LaunchAgents"
    ui.register_login_agent(tmp_path / "a", agents)
    run, calls = _launchctl_log()
    buf = io.StringIO()
    rc = ui.main(["--uninstall"], out=buf, hooks_path=tmp_path / "h.json", dest_dir=tmp_path / "dest",
                 agent_dir=agents, launchctl=run)
    assert rc == 0 and "login agent removed" in buf.getvalue()
    assert any(c[0] == "bootout" and c[1].endswith(ui.LOGIN_AGENT_LABEL) for c in calls)
    assert list(agents.iterdir()) == []


def test_test_home_refuses_the_real_hkcu_run_write_and_touches_no_registry(monkeypatch, tmp_path):
    import types

    touched = []

    class _Real(types.ModuleType):
        def __getattr__(self, name):
            touched.append(name)
            raise AssertionError(name)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui, "_winreg", lambda: _Real("winreg"))
    with pytest.raises(RuntimeError, match="test home refuses real run_key"):
        ui.register_login_agent(tmp_path / "u", schtasks=_scheduler(task_exists=False)[0])
    with pytest.raises(RuntimeError, match="test home refuses real run_key"):
        ui.unregister_login_agent(schtasks=_scheduler(task_exists=False)[0])
    assert touched == []


def test_test_home_refuses_the_default_login_agent_dir_under_the_real_home(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    real_dir = ui.login_agent_dir()
    before = real_dir.exists()
    with pytest.raises(RuntimeError, match="test home refuses real login_agent_dir"):
        ui.register_login_agent(tmp_path / "u")
    assert real_dir.exists() == before


def test_a_default_login_agent_dir_under_the_test_home_still_resolves(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    home = Path(os.environ["COORDINATOR_SETTINGS_HOME"])
    monkeypatch.setattr(ui.Path, "home", classmethod(lambda cls: home))
    assert ui.register_login_agent(tmp_path / "u")[0] == "created"
    assert (home / "Library" / "LaunchAgents" / f"{ui.LOGIN_AGENT_LABEL}.plist").is_file()


def test_login_agent_guard_is_off_without_the_marker(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("UNIMATRIX_TEST_HOME")
    monkeypatch.setattr(ui.Path, "home", classmethod(lambda cls: tmp_path / "h"))
    assert ui.register_login_agent(tmp_path / "u")[0] == "created"


def test_linux_login_agent_is_a_oneshot_user_unit_enabled_by_symlink(monkeypatch, tmp_path):
    probe = tmp_path / "symlink-probe"
    try:
        probe.symlink_to(tmp_path)
    except OSError:
        pytest.skip("this host cannot create symlinks (Windows without Developer Mode); the Linux unit link needs one")
    monkeypatch.setattr(sys, "platform", "linux")
    units = tmp_path / "systemd" / "user"
    assert ui.register_login_agent(tmp_path / "u", units)[0] == "created"
    unit = (units / ui.LOGIN_UNIT).read_text(encoding="utf-8")
    assert "Type=oneshot" in unit and str(tmp_path / "u" / ui.AUTOLINK_SCRIPT) in unit
    assert "Restart" not in unit and "Timer" not in unit
    link = units / "default.target.wants" / ui.LOGIN_UNIT
    assert link.is_symlink() and link.resolve() == (units / ui.LOGIN_UNIT).resolve()
    timer_link = units / "timers.target.wants" / ui.LOGIN_TIMER
    assert timer_link.is_symlink() and timer_link.resolve() == (units / ui.LOGIN_TIMER).resolve()
    assert ui.register_login_agent(tmp_path / "u", units)[0] == "present"
    assert ui.unregister_login_agent(units) == "removed"
    assert not (units / ui.LOGIN_UNIT).exists() and not link.is_symlink()
    assert not (units / ui.LOGIN_TIMER).exists() and not timer_link.is_symlink()


def test_linux_login_unit_keeps_spawned_supervisors_alive_and_relinks(monkeypatch, tmp_path):
    # Symlink-free, so it runs on a Windows host too. KillMode=process: the default control-group mode
    # reaps the supervisors autolink spawned when the oneshot exits (Gipsy, live).
    monkeypatch.setattr(sys, "platform", "linux")
    unit = ui._login_agent_text(tmp_path / "u").decode("utf-8")
    assert "Type=oneshot" in unit and "KillMode=process" in unit
    assert "Wants=network-online.target" in unit and "After=network-online.target" in unit
    timer = ui._login_timer_text().decode("utf-8")
    assert f"OnUnitInactiveSec={ui.LOGIN_AGENT_INTERVAL_S}" in timer and f"Unit={ui.LOGIN_UNIT}" in timer
    assert "OnBootSec=30" in timer and "WantedBy=timers.target" in timer


class _FakeKey:
    def __init__(self, values):
        self.values = values

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeWinreg:
    """In-memory winreg: HKCU Run values only."""

    HKEY_CURRENT_USER = "HKCU"
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self, fail=False):
        self.values, self.fail, self.opened = {}, fail, []

    def CreateKeyEx(self, root, sub, reserved, access):
        if self.fail:
            raise PermissionError("denied")
        self.opened.append((root, sub))
        return _FakeKey(self.values)

    def OpenKey(self, root, sub, reserved=0, access=0):
        self.opened.append((root, sub))
        return _FakeKey(self.values)

    def QueryValueEx(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        return key.values[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, data):
        assert kind == self.REG_SZ
        key.values[name] = data

    def DeleteValue(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        del key.values[name]


@pytest.fixture
def winreg_fake(monkeypatch):
    fake = _FakeWinreg()
    monkeypatch.setattr(ui, "_winreg", lambda: fake)
    monkeypatch.setattr(sys, "platform", "win32")
    return fake


def test_windows_login_agent_is_an_hkcu_run_value_overwritten_in_place(winreg_fake, tmp_path):
    run, calls = _scheduler(task_exists=False)
    assert ui.register_login_agent(tmp_path / "u", schtasks=run)[0] == "registered"
    assert ui.register_login_agent(tmp_path / "u", schtasks=run)[0] == "registered"
    assert winreg_fake.opened[0] == ("HKCU", ui.RUN_KEY)
    assert list(winreg_fake.values) == [ui.LOGIN_TASK_NAME]
    cmd = winreg_fake.values[ui.LOGIN_TASK_NAME]
    assert ui.AUTOLINK_SCRIPT in cmd and str(tmp_path / "u") in cmd
    assert not any(c[0] == "/Create" for c in calls)


def test_windows_run_command_prefers_pythonw_beside_the_interpreter(monkeypatch, tmp_path):
    (tmp_path / "python.exe").write_text("", encoding="utf-8")
    (tmp_path / "pythonw.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    cmd = ui._windows_run_command(tmp_path / "u")
    assert "pythonw.exe" in cmd and ui.AUTOLINK_SCRIPT in cmd
    (tmp_path / "pythonw.exe").unlink()
    assert "pythonw.exe" not in ui._windows_run_command(tmp_path / "u")


def test_windows_registration_migrates_an_existing_scheduled_task(winreg_fake, tmp_path):
    run, calls = _scheduler(task_exists=True)
    assert ui.register_login_agent(tmp_path / "u", schtasks=run)[0] == "registered"
    assert calls[-1] == ("/Delete", "/TN", ui.LOGIN_TASK_NAME, "/F")
    assert ui.LOGIN_TASK_NAME in winreg_fake.values


def test_windows_login_agent_uninstall_deletes_value_and_task_and_tolerates_absence(winreg_fake, tmp_path):
    run, calls = _scheduler(task_exists=True)
    ui.register_login_agent(tmp_path, schtasks=_scheduler(task_exists=False)[0])
    assert ui.unregister_login_agent(schtasks=run) == "removed"
    assert winreg_fake.values == {} and calls[-1] == ("/Delete", "/TN", ui.LOGIN_TASK_NAME, "/F")
    run, calls = _scheduler(task_exists=False)
    assert ui.unregister_login_agent(schtasks=run) == "absent"
    ui.register_login_agent(tmp_path, schtasks=run)
    assert ui.unregister_login_agent(schtasks=run) == "removed" and winreg_fake.values == {}


def test_windows_registry_failure_is_a_skip_not_an_error(winreg_fake, tmp_path):
    winreg_fake.fail = True
    (tmp_path / "appdata").write_text("not a directory", encoding="utf-8")
    state, where = ui.register_login_agent(tmp_path, schtasks=_scheduler(task_exists=False)[0])
    assert state == "skipped" and "HKCU Run" in where and winreg_fake.values == {}


def _denied_scheduler():
    calls = []

    def run(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, "", "Access is denied")

    return run, calls


def _enroll(tmp_path, monkeypatch, schtasks):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    buf = io.StringIO()
    rc = ui.main(["--enroll-device"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf,
                 hooks_path=tmp_path / "g" / "hooks.json", schtasks=schtasks)
    return rc, buf.getvalue()


def test_enroll_device_registers_a_startup_launcher_when_run_key_and_schtasks_are_denied(winreg_fake, monkeypatch, tmp_path):
    winreg_fake.fail = True
    run, calls = _denied_scheduler()
    rc, text = _enroll(tmp_path, monkeypatch, run)
    startup = tmp_path / "g" / "login-agent"
    launcher = startup / f"{ui.LOGIN_TASK_NAME}.cmd"
    assert rc == 0 and "login agent registered: Startup-folder launcher" in text
    assert launcher.is_file() and ui.AUTOLINK_SCRIPT in launcher.read_text(encoding="utf-8")
    assert winreg_fake.values == {} and not any(c[0] == "/Create" for c in calls)
    assert ui.login_agent_state(tmp_path / "d", startup) == "current"
    assert ui.unregister_login_agent(startup, run) == "removed" and not launcher.exists()
    assert ui.login_agent_state(tmp_path / "d", startup) == "absent"


def test_enroll_device_names_the_hkcu_run_route_when_it_succeeds_despite_denied_schtasks(winreg_fake, monkeypatch, tmp_path):
    rc, text = _enroll(tmp_path, monkeypatch, _denied_scheduler()[0])
    assert rc == 0 and f"login agent registered: HKCU Run value {ui.LOGIN_TASK_NAME}" in text
    assert not (tmp_path / "g" / "login-agent" / f"{ui.LOGIN_TASK_NAME}.cmd").exists()


def test_hkcu_run_success_removes_a_stale_startup_launcher(winreg_fake, tmp_path):
    winreg_fake.fail = True
    ui.register_login_agent(tmp_path / "u", schtasks=_denied_scheduler()[0])
    winreg_fake.fail = False
    assert ui.register_login_agent(tmp_path / "u", schtasks=_denied_scheduler()[0])[0] == "registered"
    assert not (ui.login_startup_dir() / f"{ui.LOGIN_TASK_NAME}.cmd").exists()


def test_enroll_device_refuses_with_a_named_remedy_when_every_route_fails(winreg_fake, monkeypatch, tmp_path):
    winreg_fake.fail = True
    (tmp_path / "g").mkdir()
    (tmp_path / "g" / "login-agent").write_text("not a directory", encoding="utf-8")
    rc, text = _enroll(tmp_path, monkeypatch, _denied_scheduler()[0])
    assert rc == 7 and "WARN: login agent not registered:" in text and "remedy:" in text
    assert "HKCU Run" in text and "Startup-folder" in text


def test_main_install_registers_one_login_agent_and_uninstall_removes_it(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    hooks = tmp_path / "g" / "hooks.json"
    rc, out = _run(["--install"], "2.1.316", tmp_path / "d", hooks)
    assert rc == 0 and "login agent created" in out
    assert _run(["--install"], "2.1.316", tmp_path / "d", hooks)[1].count("login agent present") == 1
    [plist] = list((tmp_path / "g" / "login-agent").iterdir())
    assert plist.name == f"{ui.LOGIN_AGENT_LABEL}.plist"
    buf = io.StringIO()
    assert ui.main(["--uninstall"], out=buf, hooks_path=hooks) == 0
    assert "login agent removed" in buf.getvalue() and not plist.exists()


def test_main_default_install_writes_the_agent_under_home_and_never_the_real_one(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    home, rc, out = _default_install(monkeypatch, tmp_path)
    assert rc == 0 and (home / "Library" / "LaunchAgents" / f"{ui.LOGIN_AGENT_LABEL}.plist").is_file()


LEGACY = "com.coordinator.unimatrix-autolink"


def test_a_failed_bootout_is_not_reported_removed(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")

    def lc(*args):
        return subprocess.CompletedProcess(["launchctl", *args], 0 if args[0] == "print" else 5, "", "")

    assert ui.remove_legacy_login_agents(tmp_path / "LaunchAgents", lc, uid=7) == []


def test_the_doctors_label_pair_is_the_installers_current_and_legacy_labels():
    spec = importlib.util.spec_from_file_location("unimatrix_doctor_label_sync", Path(ui.__file__).parent / "unimatrix-doctor.py")
    dr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dr)
    assert dr.AUTOLINK_LABELS == (ui.LOGIN_AGENT_LABEL, *ui.LEGACY_LOGIN_AGENT_LABELS)


def _lstart(epoch):
    t = __import__("time").localtime(epoch)
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return f"Mon {months[t.tm_mon - 1]} {t.tm_mday:2d} {t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d} {t.tm_year}"


def _ps_row(pid, ppid, epoch, dest, script="unimatrix-relay.py"):
    return f"{pid} {ppid} {_lstart(epoch)} /usr/bin/python3 {dest / script}"


def test_reap_kills_orphaned_and_replaced_code_relays_and_keeps_the_live_one(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    dest = tmp_path / "unimatrix"
    dest.mkdir()
    (dest / "unimatrix-relay.py").write_text("# new\n", encoding="utf-8")
    stamp = (dest / "unimatrix-relay.py").stat().st_ctime
    ps = "\n".join([
        _ps_row(201, 1, stamp + 50, dest),
        _ps_row(202, 100, stamp - 5000, dest),
        _ps_row(203, 100, stamp + 50, dest),
        _ps_row(205, 1, stamp - 5000, tmp_path / "other-install"),
        _ps_row(206, 100, stamp - 5000, tmp_path / "other-install"),
        f"204 100 {_lstart(stamp - 5000)} /usr/sbin/sshd-session -R",
    ])
    monkeypatch.setattr(ui, "_pid_alive", lambda pid: pid == 100)
    killed = []
    stale, mismatched, failed = ui.reap_stale_relays(dest, lambda: ps, killed.append)
    assert (stale, mismatched, failed) == ([201], [202], [])
    assert sorted(killed) == [201, 202]


def test_reap_reports_a_pid_it_cannot_signal(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    dest = tmp_path / "u"
    dest.mkdir()
    (dest / "unimatrix-relay.py").write_text("#\n", encoding="utf-8")
    ps = _ps_row(301, 1, 1_000_000_000, dest)

    def deny(pid):
        raise PermissionError(pid)

    assert ui.reap_stale_relays(dest, lambda: ps, deny) == ([301], [], [301])


@pytest.mark.parametrize("marker, ppid, killed_pids", [
    ("current", 100, []),
    (None, 100, [401]),
    ("older", 100, [401]),
    ("current", 1, [401]),
])
def test_reap_keeps_only_a_marked_parented_relay_on_replaced_code(monkeypatch, tmp_path, marker, ppid, killed_pids):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ui, "_pid_alive", lambda pid: True)
    dest = tmp_path / "unimatrix"
    dest.mkdir()
    (dest / "unimatrix-relay.py").write_text("# new\n", encoding="utf-8")
    started = (dest / "unimatrix-relay.py").stat().st_ctime - 3600
    lstart = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(started))
    if marker:
        path = dest / "relay-handover" / "401"
        path.parent.mkdir()
        path.touch()
        if marker == "older":
            os.utime(path, (started - 60, started - 60))
    ps = f"401 {ppid} {lstart} /usr/bin/python3 {(dest / 'unimatrix-relay.py').resolve()}\n"
    killed = []
    ui.reap_stale_relays(dest, lambda: ps, killed.append)
    assert killed == killed_pids


def test_reap_is_skipped_on_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    assert ui.reap_stale_relays(tmp_path, lambda: pytest.fail("ps ran"), lambda p: pytest.fail("kill ran")) == ([], [], [])


def test_an_unchanged_script_is_not_recopied_so_its_ctime_marks_the_last_code_change(monkeypatch, tmp_path):
    src, dest = _stub_src(monkeypatch, tmp_path), tmp_path / "dest"
    ui.install_scripts(src, dest)
    copies = []
    real = ui.shutil.copy2
    monkeypatch.setattr(ui.shutil, "copy2", lambda a, b: (copies.append(b), real(a, b)))
    ui.install_scripts(src, dest)
    assert copies == []
    (src / "unimatrix-relay.py").write_text("# changed\n", encoding="utf-8")
    ui.install_scripts(src, dest)
    assert [Path(c).name for c in copies] == ["unimatrix-relay.py"]


def test_forced_command_interpreter_honours_the_pin_then_homebrew_then_console(monkeypatch, tmp_path):
    brew = tmp_path / "brew-python3"
    brew.write_text("#!/bin/sh\n")
    brew.chmod(0o755)
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(brew),))
    monkeypatch.setattr(sys, "platform", "darwin")
    assert ui.forced_command_interpreter("/pinned/python3") == "/pinned/python3"  # abs-path-ok: synthetic pin, never opened
    assert ui.forced_command_interpreter(None) == str(brew)
    monkeypatch.setattr(ui, "_pin_value", lambda: "/read/python3")  # abs-path-ok: synthetic pin, never opened
    assert ui.forced_command_interpreter() == "/read/python3"  # abs-path-ok: synthetic pin, never opened


def test_main_windows_install_registers_the_run_value_and_migrates_the_task(winreg_fake, monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    run, calls = _scheduler()
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf,
                 hooks_path=tmp_path / "g" / "hooks.json", schtasks=run)
    assert rc == 0 and "login agent registered" in buf.getvalue() and calls[0][0] == "/Query"
    assert ui.LOGIN_TASK_NAME in winreg_fake.values


def _pair_home(monkeypatch, tmp_path, reader=True):
    home = tmp_path / "sh"
    (home / "bin").mkdir(parents=True)
    if reader:
        (home / "bin" / "_machine_local.py").write_text("# stub\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def test_recorded_pair_keys_refuses_a_registry_read_exiting_other_than_0_or_1(monkeypatch, tmp_path):
    _pair_home(monkeypatch, tmp_path)
    done = lambda rc, err="": type("R", (), {"returncode": rc, "stdout": "", "stderr": err})()
    with pytest.raises(RuntimeError, match="unimatrix.far_boxes failed: boom"):
        ui.recorded_pair_keys(run=lambda argv, **kw: done(2, "boom"))
    assert ui.recorded_pair_keys(run=lambda argv, **kw: done(1)) == {}


def test_authorized_keys_line_key_body_with_posix_and_windows_interpreters():
    posix = ui.authorized_keys_line("/home/me/unimatrix", "/usr/bin/python3", "KB")
    win = ui.authorized_keys_line(r"\Users\me\unimatrix", r"\Python312\python.exe", "KB")
    assert posix.endswith(" ssh-ed25519 KB unimatrix") and win.endswith(" ssh-ed25519 KB unimatrix")
    assert "/usr/bin/python3 " in posix and "python.exe " in win
    assert "<key-body>" in ui.authorized_keys_line("/d", "/p")


def _engine_tree_and_plugin(monkeypatch, tmp_path):
    engine = tmp_path / "engine-tree" / "coordinator"
    engine.mkdir(parents=True)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", engine)
    monkeypatch.setattr(ui, "SKILLS_ROOT", engine / "skills")
    plugin = tmp_path / "doe" / "coordinator"
    doc = plugin.parent / "global-doctrine"
    (doc / "rules").mkdir(parents=True)
    (doc / "CLAUDE.md").write_text("# doctrine\n", encoding="utf-8", newline="")
    (doc / "rules" / "rules.md").write_text("- a rule\n", encoding="utf-8", newline="")
    (plugin / "skills" / "one").mkdir(parents=True)
    (plugin / "skills" / "one" / "SKILL.md").write_text("# one\n", encoding="utf-8")
    (plugin / "skills" / "codex-core-skills.txt").write_text("one\n", encoding="utf-8")
    return plugin


def test_plugin_root_seeds_doctrine_and_skills_from_outside_the_engine_tree(monkeypatch, tmp_path):
    plugin = _engine_tree_and_plugin(monkeypatch, tmp_path)
    home, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "codex,agy", "--plugin-root", str(plugin)))
    assert rc == 0 and "WARN" not in out
    for rules in (home / ".codex" / "AGENTS.md", home / ".gemini" / "GEMINI.md"):
        assert "<!-- BEGIN coordinator-doctrine" in rules.read_text(encoding="utf-8")
    assert not (home / ".gemini" / "config" / "skills.json").exists()
    assert any((home / ".agents" / "skills").glob("*.coordinator-managed"))


def test_install_renders_the_peer_block_from_the_plugin_root_template(monkeypatch, tmp_path):
    plugin = _engine_tree_and_plugin(monkeypatch, tmp_path)
    template = plugin / "templates" / "unimatrix" / "peer-doctrine.md"
    template.parent.mkdir(parents=True)
    template.write_text("Off-box peers: from the plugin root. Send {SEND}.\n", encoding="utf-8")
    home, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "codex,agy", "--plugin-root", str(plugin)))
    assert rc == 0 and "WARN" not in out
    for rules in (home / ".codex" / "AGENTS.md", home / ".gemini" / "GEMINI.md"):
        text = rules.read_text(encoding="utf-8")
        assert text.count("Off-box peers: from the plugin root.") == 1 and "{SEND}" not in text


def test_install_binds_skills_root_to_the_plugin_skills_tree_and_a_reinstall_is_byte_identical(monkeypatch, tmp_path):
    plugin = _engine_tree_and_plugin(monkeypatch, tmp_path)
    argv = ("--install", "--hosts", "codex,agy", "--plugin-root", str(plugin))
    home, rc, _ = _default_install(monkeypatch, tmp_path, argv)
    agents = home / ".codex" / "AGENTS.md"
    first = agents.read_text(encoding="utf-8")
    block = first.split(ui.DOCTRINE_BEGIN, 1)[1]
    assert rc == 0 and block.count(str(plugin / "skills")) == _template_skills_root_uses() >= 1
    assert str(ui.SKILLS_ROOT) not in block
    assert not re.search(r"\{[A-Z_]+\}", block)
    _assert_managed_skills_root(first, plugin / "skills")
    assert ui.main(list(argv), version_text="2.1.316", dest_dir=tmp_path / "dest", out=io.StringIO()) == 0
    assert agents.read_text(encoding="utf-8") == first


def test_plugin_root_doctrine_found_in_the_root_itself(monkeypatch, tmp_path):
    _engine_tree_and_plugin(monkeypatch, tmp_path)
    plugin = tmp_path / "flat"
    (plugin / "global-doctrine").mkdir(parents=True)
    (plugin / "global-doctrine" / "CLAUDE.md").write_text("x\n", encoding="utf-8")
    assert ui.doctrine_root(plugin) == plugin
    assert ui.doctrine_root(tmp_path / "elsewhere" / "none") is None


def test_without_plugin_root_the_engine_tree_warns_and_skips(monkeypatch, tmp_path):
    _engine_tree_and_plugin(monkeypatch, tmp_path)
    home, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "codex,agy"))
    assert rc == 7 and "WARN: codex coordinator doctrine not installed" in out
    assert ("PARTIAL INSTALL: not installed: agy plugin tree, codex coordinator doctrine, agy coordinator doctrine, "
            "host skills\n") in out
    assert "WARN: agy plugin tree not written: core skills list unreadable" in out and "repair the selected --plugin-root" in out
    assert not (home / ".codex" / "AGENTS.md").exists() or "coordinator-doctrine" not in (
        home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")


def test_plugin_root_uninstall_removes_what_install_seeded(monkeypatch, tmp_path):
    plugin = _engine_tree_and_plugin(monkeypatch, tmp_path)
    home, rc, _ = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "codex,agy", "--plugin-root", str(plugin)))
    assert rc == 0 and (home / ".gemini" / "config" / "plugins.json").exists()
    buf = io.StringIO()
    assert ui.main(["--uninstall", "--hosts", "codex,agy", "--plugin-root", str(plugin)], out=buf) == 0
    assert not (home / ".gemini" / "config" / "skills.json").exists()
    assert not (home / ".gemini" / "GEMINI.md").exists()
    assert not list((home / ".agents" / "skills").glob("*"))


def test_flat_checkout_templates_doctrine_seeds_codex_and_agy(monkeypatch, tmp_path):
    flat = tmp_path / "flat"
    (flat / "templates" / "global-doctrine" / "rules").mkdir(parents=True)
    (flat / "templates" / "global-doctrine" / "CLAUDE.md").write_text("# flat\n", encoding="utf-8")
    (flat / "templates" / "global-doctrine" / "rules" / "rules.md").write_text("- r\n", encoding="utf-8")
    (flat / "coordinator").mkdir()
    (flat / "coordinator" / "skills" / "required").mkdir(parents=True)
    (flat / "coordinator" / "skills" / "required" / "SKILL.md").write_text("# required\n")
    (flat / "coordinator" / "skills" / "codex-core-skills.txt").write_text("required\n")
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "none" / "coordinator")
    assert ui.doctrine_root(flat / "coordinator") == flat / "templates"
    assert ui.doctrine_root(flat) == flat / "templates"
    home, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "codex,agy", "--plugin-root", str(flat / "coordinator")))
    assert rc == 0 and "PARTIAL" not in out
    for rules in (home / ".codex" / "AGENTS.md", home / ".gemini" / "GEMINI.md"):
        assert "# flat" in rules.read_text(encoding="utf-8")


def test_missing_peer_doctrine_template_still_writes_send_rule_and_flags_partial(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "PEER_DOCTRINE_TEMPLATE", tmp_path / "absent-peer-doctrine.md")
    home, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "codex,agy"))
    assert rc == 7
    assert "PARTIAL INSTALL: not installed: codex peer doctrine, agy peer doctrine" in out
    assert "codex send rule" in out and "codex send rule not installed" not in out
    assert (home / ".codex" / "rules" / "unimatrix.rules").is_file()
    assert "coordinator-doctrine" in (home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")


def test_unwritable_send_rule_is_named_in_the_partial_line(monkeypatch, tmp_path):
    def boom(path, text):
        raise OSError("read-only rules dir")
    monkeypatch.setattr(ui, "seed_file", boom)
    _, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "codex"))
    assert rc == 7 and "PARTIAL INSTALL: not installed: codex send rule" in out


def test_complete_codex_and_agy_install_prints_no_partial_line(monkeypatch, tmp_path):
    _, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "codex,agy"))
    assert rc == 0 and "PARTIAL INSTALL" not in out


def test_codex_only_install_skips_claude_gate_even_with_claude_on_path(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    monkeypatch.setattr(ui.shutil, "which", lambda name: "/usr/bin/claude")

    def probe():
        raise AssertionError("the Claude gate must not run for --hosts codex")
    monkeypatch.setattr(ui, "probe_claude_version", probe)
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "codex"], dest_dir=tmp_path / "d", out=buf) == 0
    assert "gate skipped" in buf.getvalue()


def test_agy_config_seeded_empty_0600_only_when_absent(monkeypatch, tmp_path):
    home, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "agy"))
    cfg = home / ".gemini" / "config" / "config.json"
    assert rc == 0 and json.loads(cfg.read_text(encoding="utf-8")) == {"sidecars": {ui.AGY_SIDECAR_ID: {"enabled": True}}}
    if sys.platform != "win32":
        assert (cfg.stat().st_mode & 0o777) == 0o600
    cfg.write_text('{"mine": 1}', encoding="utf-8")
    rc = ui.main(["--install", "--hosts", "agy"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=io.StringIO())
    assert rc == 0 and json.loads(cfg.read_text(encoding="utf-8")) == {"mine": 1, "sidecars": {ui.AGY_SIDECAR_ID: {"enabled": True}}}


def test_seed_agy_sidecar_enabled_preserves_every_other_key_and_is_idempotent(tmp_path):
    cfg = tmp_path / "config.json"
    other = {"mine": [1, {"x": None}], "sidecars": {"theirs": {"enabled": True, "n": 2}}}
    cfg.write_text(json.dumps(other), encoding="utf-8")
    assert ui.seed_agy_sidecar_enabled(cfg) == "enabled"
    got = json.loads(cfg.read_text(encoding="utf-8"))
    assert got["mine"] == other["mine"] and got["sidecars"]["theirs"] == {"enabled": True, "n": 2}
    assert got["sidecars"][ui.AGY_SIDECAR_ID] == {"enabled": True}
    before = cfg.read_bytes()
    assert ui.seed_agy_sidecar_enabled(cfg) == "present" and cfg.read_bytes() == before
    cfg.write_text(json.dumps({"sidecars": {ui.AGY_SIDECAR_ID: {"enabled": False, "keep": 1}}}), encoding="utf-8")
    assert ui.seed_agy_sidecar_enabled(cfg) == "enabled"
    assert json.loads(cfg.read_text(encoding="utf-8"))["sidecars"][ui.AGY_SIDECAR_ID] == {"enabled": True, "keep": 1}
    assert ui.seed_agy_sidecar_enabled(tmp_path / "new" / "config.json") == "created"


def test_unseed_agy_sidecar_enabled_removes_only_our_key(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"mine": 1, "sidecars": {"theirs": {"enabled": True}, ui.AGY_SIDECAR_ID: {"enabled": True}}}), encoding="utf-8")
    assert ui.unseed_agy_sidecar_enabled(cfg) == "removed"
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"mine": 1, "sidecars": {"theirs": {"enabled": True}}}
    assert ui.unseed_agy_sidecar_enabled(cfg) == "absent"
    cfg.write_text(json.dumps({"mine": 1, "sidecars": {ui.AGY_SIDECAR_ID: {"enabled": True}}}), encoding="utf-8")
    assert ui.unseed_agy_sidecar_enabled(cfg) == "removed"
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"mine": 1}
    assert ui.unseed_agy_sidecar_enabled(tmp_path / "none.json") == "absent"


def test_agy_sidecar_enable_refuses_a_malformed_config_untouched(tmp_path):
    cfg = tmp_path / "config.json"
    for bad in ("{not json", "[1]", '{"sidecars": 3}'):
        cfg.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            ui.seed_agy_sidecar_enabled(cfg)
        assert cfg.read_text(encoding="utf-8") == bad


def test_agy_install_enables_the_sidecar_key_and_uninstall_removes_it(monkeypatch, tmp_path):
    plugin = _engine_tree_and_plugin(monkeypatch, tmp_path)
    dest = tmp_path / "dest"
    home, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "agy", "--plugin-root", str(plugin)))
    cfg = home / ".gemini" / "config" / "config.json"
    assert json.loads(cfg.read_text(encoding="utf-8"))["sidecars"][ui.AGY_SIDECAR_ID] == {"enabled": True}, out
    assert "agy sidecar enable key" in out
    assert ui.main(["--uninstall", "--hosts", "agy"], dest_dir=dest, out=io.StringIO()) == 0
    assert "sidecars" not in json.loads(cfg.read_text(encoding="utf-8"))


def test_seed_agy_plugin_is_idempotent_and_preserves_other_entries(tmp_path):
    pj = tmp_path / "home" / ".gemini" / "config" / "plugins.json"
    tree = tmp_path / "dest" / "agy-plugin"
    tree.mkdir(parents=True)
    assert ui.seed_agy_plugin(pj, tree) == "created"
    assert ui.seed_agy_plugin(pj, tree) == "present"
    data = json.loads(pj.read_text(encoding="utf-8"))
    assert data["entries"] == [{"path": str(tree.parent), "include_only": ["agy-plugin"]}]
    mine = tmp_path / "mine"
    mine.mkdir()
    data["entries"].insert(0, {"path": str(mine)})
    data["inherits"] = [{"path": "/shared.json"}]
    pj.write_text(json.dumps(data), encoding="utf-8")
    assert ui.seed_agy_plugin(pj, tree) == "present"
    assert ui.seed_agy_plugin(pj, tmp_path / "other" / "agy-plugin") == "added"
    after = json.loads(pj.read_text(encoding="utf-8"))
    assert after["entries"][0] == {"path": str(mine)} and after["inherits"] == [{"path": "/shared.json"}]
    assert len(after["entries"]) == 3
    assert ui.unseed_agy_plugin(pj, tree) == "removed"
    assert ui.unseed_agy_plugin(pj, tree) == "absent"
    assert len(json.loads(pj.read_text(encoding="utf-8"))["entries"]) == 2


def test_agy_sidecar_declaration_is_an_argv_that_needs_no_shell_quoting(tmp_path):
    dest = tmp_path / "dir with space" / "unimatrix"
    decl = ui.agy_sidecar_declaration(dest)
    assert decl["restart_policy"] == "always" and decl["display_name"] and decl["description"]
    assert decl["command"] == str(ui._console_python()) and os.path.isabs(decl["command"])
    assert decl["args"] == [str(dest / "unimatrix-agy-sidecar.py")]  # one argument, spaces and backslashes intact
    assert json.loads(json.dumps(decl)) == decl
    assert all(k == k.lower() for k in decl)  # snake_case only


def test_seed_agy_sidecar_is_idempotent_leaves_other_sidecars_and_uninstalls(tmp_path):
    root = tmp_path / "config" / "sidecars"
    other = root / "mine" / "sidecar.json"
    other.parent.mkdir(parents=True)
    other.write_text("{}", encoding="utf-8")
    dest = tmp_path / "dest"
    assert ui.seed_agy_sidecar(root, dest) == "created"
    assert ui.seed_agy_sidecar(root, dest) == "present"
    written = root / ui.AGY_SIDECAR_ID / "sidecar.json"
    assert json.loads(written.read_text(encoding="utf-8")) == ui.agy_sidecar_declaration(dest)
    assert ui.seed_agy_sidecar(root, tmp_path / "moved") == "updated"
    assert ui.unseed_agy_sidecar(root) == "removed" and ui.unseed_agy_sidecar(root) == "absent"
    assert not (root / ui.AGY_SIDECAR_ID).exists() and other.read_text(encoding="utf-8") == "{}"


def test_agy_install_writes_the_sidecar_and_uninstall_removes_it(monkeypatch, tmp_path):
    plugin = _engine_tree_and_plugin(monkeypatch, tmp_path)
    dest = tmp_path / "dest"
    home, rc, out = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "agy", "--plugin-root", str(plugin)))
    written = home / ".gemini" / "config" / "sidecars" / ui.AGY_SIDECAR_ID / "sidecar.json"
    assert json.loads(written.read_text(encoding="utf-8")) == ui.agy_sidecar_declaration(dest), out
    assert (dest / "unimatrix-agy-sidecar.py").is_file()
    assert ui.main(["--uninstall", "--hosts", "agy"], dest_dir=dest, out=io.StringIO()) == 0
    assert not written.exists()


def test_seed_agy_plugin_refuses_a_corrupt_file_untouched(tmp_path):
    pj = tmp_path / "plugins.json"
    pj.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        ui.seed_agy_plugin(pj, tmp_path / "agy-plugin")
    assert pj.read_text(encoding="utf-8") == "{not json"


def test_default_agy_install_registers_plugin_in_plugins_json(monkeypatch, tmp_path):
    plugin = _engine_tree_and_plugin(monkeypatch, tmp_path)
    tree = tmp_path / "dest" / "agy-plugin"
    argv = ("--install", "--hosts", "agy", "--plugin-root", str(plugin))
    home, rc, out = _default_install(monkeypatch, tmp_path, argv)
    pj = home / ".gemini" / "config" / "plugins.json"
    assert tree.is_dir(), out
    entries = json.loads(pj.read_text(encoding="utf-8"))["entries"]
    assert entries == [{"path": str(tree.parent), "include_only": ["agy-plugin"]}]
    ui.main(list(argv), version_text="2.1.316", dest_dir=tmp_path / "dest", out=io.StringIO())
    assert json.loads(pj.read_text(encoding="utf-8"))["entries"] == entries
    assert ui.main(["--uninstall", "--hosts", "agy"], dest_dir=tmp_path / "dest", out=io.StringIO()) == 0
    assert json.loads(pj.read_text(encoding="utf-8"))["entries"] == []


def test_host_map_agy_expands_plugin_root_not_plugin_dir():
    cfg = json.loads((Path(ui.__file__).parent / "unimatrix-host-map.json").read_text(encoding="utf-8"))
    assert cfg["agy"]["plugin_root_token"] == "${PLUGIN_ROOT}"


def test_hosts_writes_only_named_host_paths(monkeypatch, tmp_path):
    home, rc, _ = _default_install(monkeypatch, tmp_path, ("--install", "--hosts", "codex"))
    assert rc == 0 and (home / ".codex").exists()
    assert not (home / ".gemini").exists()
    home2 = tmp_path / "home2"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home2))
    rc = ui.main(["--install", "--hosts", "agy"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=io.StringIO())
    assert rc == 0 and (home2 / ".gemini").exists()
    assert not (home2 / ".codex").exists() and not (home2 / ".agents").exists()


def test_codex_lifecycle_hooks_have_short_timeout_and_keep_transport(tmp_path):
    events = ui.codex_hook_events(tmp_path, tmp_path / "published engine")
    start = events["SessionStart"]["hooks"]
    assert len(start) == 2
    assert ui.CODEX_SESSIONSTART_SCRIPT in start[0]["command"]
    assert ui.EXTERNAL_SESSION_SCRIPT in start[1]["command"]
    assert "--event SessionStart" in _shown(start[1]["command"])
    assert "--engine-root" not in _shown(start[0]["command"])
    assert _fwd(tmp_path / "published engine") not in _shown(start[0]["command"])
    end = events["SessionEnd"]["hooks"][0]
    assert "--event SessionEnd" in _shown(end["command"])
    assert end["timeout"] <= 3 and start[1]["timeout"] <= 3
    assert _fwd(tmp_path / "published engine") not in _shown(end["command"])


def test_codex_install_and_remove_preserve_foreign_handlers_inside_owned_group(tmp_path):
    hp = tmp_path / "hooks.json"
    foreign = {"type":"command", "command":"foreign-inside-group"}
    old = ui.codex_hook_events(tmp_path)["SessionStart"]
    old["hooks"].append(foreign)
    hp.write_text(json.dumps({"hooks":{"SessionStart":[old]}}), encoding="utf-8")
    ui.seed_codex_hook(hp, tmp_path)
    data = _hooks_file(hp)
    assert data["hooks"]["SessionStart"][0]["hooks"] == [foreign]
    assert len(ui._codex_expected_handlers(hp, tmp_path)) == 11
    assert ui.seed_codex_hook(hp, tmp_path) == "present"
    ui.unseed_codex_hook(hp, tmp_path)
    assert _hooks_file(hp) == {"hooks":{"SessionStart":[{"hooks":[foreign]}]}}


def test_every_codex_hook_command_runs_its_body_through_the_runner(tmp_path):
    for event, group in ui.codex_hook_events(tmp_path).items():
        for handler in group["hooks"]:
            if handler["type"] == "mcp_tool":
                assert handler == ui._codex_mcp_handler(event, handler["timeout"]), handler
                continue
            words = shlex.split(handler["command"])
            assert Path(words[1]).name == ui.HOOK_RUNNER_SCRIPT, handler
            assert words[2:6] == ["--event", event, "--source", "user"] and words[6] == "--", handler
            assert Path(words[7]).name in ui._CODEX_OWNED_SCRIPTS, handler
    assert ui.HOOK_RUNNER_SCRIPT in ui.VENDORED_SCRIPTS
    assert ui.HOOK_RUNNER_SCRIPT not in ui._CODEX_OWNED_SCRIPTS


def test_owned_identity_sees_through_the_runner_and_still_flags_the_wrong_event(tmp_path):
    hp = tmp_path / "hooks.json"
    ui.seed_codex_hook(hp, tmp_path)
    assert len(ui._codex_expected_handlers(hp, tmp_path)) == 11
    guard = next(h for h in ui.codex_hook_events(tmp_path)["PreToolUse"]["hooks"])
    assert ui._codex_handler_script(guard, tmp_path) == ui.CODEX_HOOK_MCP_SCRIPT
    data = _hooks_file(hp)
    data["hooks"]["SubagentStop"].append({"hooks": [guard]})
    hp.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="wrong event SubagentStop"):
        ui._codex_expected_handlers(hp, tmp_path)


def test_a_pre_runner_hooks_file_is_stale_and_reinstall_rewrites_it_then_retrusts(monkeypatch, tmp_path):
    hp = tmp_path / "hooks.json"
    old = {"SessionStart": {"hooks": [ui._hook_handler(tmp_path, ui.CODEX_SESSIONSTART_SCRIPT)]},
           "PreToolUse": ui._hook_group(tmp_path, ui.GUARD_SCRIPT, ui.CODEX_SHELL_MATCHER, ("--host", "codex"))}
    hp.write_text(json.dumps({"hooks": {e: [g] for e, g in old.items()}}), encoding="utf-8")
    assert ui._codex_handler_script(old["PreToolUse"]["hooks"][0], tmp_path) == ui.GUARD_SCRIPT
    assert ui.seed_codex_hook(hp, tmp_path) in ("updated", "added")
    assert ui.seed_codex_hook(hp, tmp_path) == "present"
    assert all(ui.HOOK_RUNNER_SCRIPT in h["command"] for g in _hooks_file(hp)["hooks"].values() for e in g for h in e["hooks"]
               if h["type"] == "command")
    (ok, note), fake = _trust_with(monkeypatch, tmp_path)
    assert ok, note
    assert all(r.get("trustedHash") == r["currentHash"] for r in fake.rows if r.get("command") != "theirs")


def test_duplicate_owned_lifecycle_discovery_is_refused(monkeypatch, tmp_path):
    def duplicate(rows):
        return rows + [dict(row, key="duplicate") for row in rows
                       if "coordinator-external-session.py" in row.get("command", "") and row["eventName"] == "sessionStart"]
    (ok, note), _ = _trust_with(monkeypatch, tmp_path, relist=duplicate)
    assert not ok and "duplicated" in note


def test_missing_session_end_discovery_is_refused(monkeypatch, tmp_path):
    (ok, note), _ = _trust_with(monkeypatch, tmp_path, relist=_drop("sessionEnd"))
    assert not ok and "sessionend" in note


LAUNCHER_CPU_BUDGET_S = 0.5
LAUNCHER_HANG_GUARD_S = 60


def _run_for_cpu_seconds(argv, stdin_text):
    """Run `argv` to completion; return (CompletedProcess, the child's kernel+user CPU seconds).

    Cost is process time, never wall clock: wall clock measures peer load, and a loaded box
    stretches a 100ms launcher past any fixed wall deadline. The wall timeout is only a hang guard."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        popen = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, creationflags=flags)
        out, err = popen.communicate(stdin_text, timeout=LAUNCHER_HANG_GUARD_S)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        times = [wintypes.FILETIME() for _ in range(4)]
        assert kernel32.GetProcessTimes(wintypes.HANDLE(int(popen._handle)), *map(ctypes.byref, times))
        cpu_s = sum((t.dwHighDateTime << 32) | t.dwLowDateTime for t in times[2:]) / 1e7
    else:
        import resource
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        popen = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = popen.communicate(stdin_text, timeout=LAUNCHER_HANG_GUARD_S)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu_s = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
    return subprocess.CompletedProcess(argv, popen.returncode, out, err), cpu_s


@pytest.mark.spawns_process
@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd", "SubagentStart", "UserPromptSubmit", "PostToolUse", "Stop", "SubagentStop", "PreCompact", "PostCompact"])
def test_external_lifecycle_launcher_is_bounded_and_never_imports_the_engine(tmp_path, event):
    """The bridge only dials the warm engine: with no server it answers the typed advisory under budget and never runs engine code in-process."""
    engine = tmp_path / "published engine"
    package = engine / "coordinator_core" / "session"
    package.mkdir(parents=True)
    core = package.parent
    (core / "_engine_stamp").write_text("test-stamp", encoding="utf-8")
    (core / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "external_registry.py").write_text(
        'import pathlib\ndef register_current(payload):\n pathlib.Path(__file__).with_name("registered").write_text(payload["session_id"])\ndef unregister(sid, payload=None):\n pathlib.Path(__file__).with_name("ended").write_text(sid)\n', encoding="utf-8")
    hooks = core / "host_hooks"
    hooks.mkdir()
    (hooks / "__init__.py").write_text("", encoding="utf-8")
    (hooks / "session_context.py").write_text('def context(payload, env):\n return {"event":payload["hook_event_name"]}\n', encoding="utf-8")
    (hooks / "codex_lifecycle.py").write_text('def handle(payload, env):\n return {"event":payload["hook_event_name"]}\n', encoding="utf-8")
    script = Path(ui.__file__).with_name(ui.EXTERNAL_SESSION_SCRIPT)
    proc, cpu_s = _run_for_cpu_seconds(
        [sys.executable, str(script), "--engine-root", str(engine), "--event", event],
        json.dumps({"session_id":"parent-session", **({"agent_id":"child"} if event == "SubagentStart" else {})}))
    assert proc.returncode == 0, proc.stderr
    assert cpu_s < LAUNCHER_CPU_BUDGET_S, f"{event} launcher cost {cpu_s:.3f}s process time"
    out = json.loads(proc.stdout)
    assert list(out) == ["systemMessage"] and out["systemMessage"].startswith("coordinator-external-session: degraded: ")
    assert not (package / "registered").exists() and not (package / "ended").exists()


def test_stale_published_engine_keeps_transport_but_reports_partial_lifecycle(monkeypatch, tmp_path, _engine):
    (_engine / "coordinator_core" / "session" / "external_registry.py").unlink()
    home, rc, output = _default_install(monkeypatch, tmp_path)
    assert rc == 7
    assert "session lifecycle DEGRADED" in output and "lacks session.external_registry" in output
    assert "transport hooks remain installed" in output
    assert "hook wiring/trust verified: Codex SessionStart, SessionEnd" not in output
    hooks = _hooks_file(home / ".codex" / "hooks.json")
    assert ui.CODEX_SESSIONSTART_SCRIPT in hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"]


@pytest.mark.parametrize("stamp", [None, ""])
def test_external_session_capability_rejects_unstamped_engine(tmp_path, stamp):
    package = tmp_path / "coordinator_core" / "session"
    package.mkdir(parents=True)
    (package / "external_registry.py").write_text("# present", encoding="utf-8")
    if stamp is not None:
        (package.parent / "_engine_stamp").write_text(stamp, encoding="utf-8")
    assert ui.external_session_capability(tmp_path)[0] is False


def test_codex_advisory_events_use_one_bounded_owned_handler(tmp_path):
    events = ui.codex_hook_events(tmp_path, tmp_path / 'engine')
    for event in ('UserPromptSubmit','PostToolUse','Stop','SubagentStop','PreCompact','PostCompact'):
        group = events[event]
        assert len(group['hooks']) == 1
        hook = group['hooks'][0]
        assert hook['timeout'] <= 3
        if event in ui.CODEX_MCP_EVENT_FIELDS:
            assert hook == ui._codex_mcp_handler(event, 3)
        else:
            assert '--event '+event in _shown(hook['command'])
    assert events['PreToolUse']['matcher'] == ui.CODEX_SHELL_MATCHER
    matcher = events["PostToolUse"]["matcher"]
    assert matcher == ui.CODEX_POST_TOOL_MATCHER
    for tool in ("close_agent", "multi_agent_v1close_agent", "mcp__project-rag__project_symbol",
                 "mcp__project_rag__project_file"):
        assert re.fullmatch(matcher, tool)
    for tool in ("Bash", "exec_command", "apply_patch", "Read", "mcp__other__project_file"):
        assert re.fullmatch(matcher, tool)


@pytest.mark.parametrize('before', ['', 'model = "gpt-test"\n[tui]\ntheme = "custom"\n', 'tui = { theme = "custom" }\n'])
def test_codex_footer_default_is_idempotent_and_uninstall_owned(tmp_path,before):
    cfg=tmp_path/'config.toml';cfg.write_text(before,encoding='utf-8')
    original=tomllib.loads(before)
    assert ui.seed_codex_status_line(cfg)=='updated'
    parsed=tomllib.loads(cfg.read_text())
    assert parsed['tui']['status_line']==['thread-name']
    assert parsed.get('model')==original.get('model')
    assert parsed['tui'].get('theme')==original.get('tui',{}).get('theme')
    once=cfg.read_bytes()
    assert ui.seed_codex_status_line(cfg)=='present' and cfg.read_bytes()==once
    assert ui.seed_codex_status_line(cfg,uninstall=True)=='restored'
    restored=tomllib.loads(cfg.read_text()); restored_tui=restored.pop('tui',{})
    original_tui=original.pop('tui',{})
    assert restored==original and restored_tui==original_tui


def test_codex_footer_replaces_box_drift_and_keeps_foreign_toml(tmp_path):
    cfg=tmp_path/'config.toml'
    before='# keep me\nmodel="m"\n[tui]\ntheme="custom" # keep exact\nstatus_line = [\n "git-branch", "current-dir", "five-hour-limit", "model", "reasoning"\n]\n[mcp_servers.foreign]\nurl="http://example"\n'
    cfg.write_text(before)
    assert ui.seed_codex_status_line(cfg)=='updated'
    text=cfg.read_text(); parsed=tomllib.loads(text)
    assert parsed['tui']['status_line']==['thread-name']
    assert '# keep me\nmodel="m"' in text and 'theme="custom" # keep exact' in text
    assert '[mcp_servers.foreign]\nurl="http://example"' in text
    cfg.write_text(text.replace('"thread-name"','"weekly-limit"'))
    changed=cfg.read_bytes()
    assert ui.seed_codex_status_line(cfg,uninstall=True)=='retained-customized'
    assert cfg.read_bytes()==changed


def test_codex_footer_does_not_read_fake_tui_header_inside_string(tmp_path):
    cfg=tmp_path/'config.toml'
    cfg.write_text('notice = """\n[tui]\nstatus_line = ["current-dir"]\n"""\n[tui]\nstatus_line=["project-root", "weekly-limit"]\n')
    assert ui.seed_codex_status_line(cfg)=='updated'
    parsed=tomllib.loads(cfg.read_text())
    assert '["current-dir"]' in parsed['notice']
    assert parsed['tui']['status_line']==['thread-name']


@pytest.mark.parametrize('original,expected',[
    (None,['thread-name']),
    (['git-branch','model','context-remaining'],['thread-name']),
])
def test_codex_footer_upgrade_drops_natives_we_seeded(tmp_path,original,expected):
    cfg=tmp_path/'config.toml'
    old=['thread-name','model-with-reasoning','context-remaining'] if original is None else ['thread-name']+original+['model-with-reasoning']
    old=list(dict.fromkeys(old))
    cfg.write_text('[tui]\nstatus_line='+json.dumps(old)+'\n')
    cfg.with_name('.coordinator-status-line.json').write_text(json.dumps(
        {'version':1,'present':original is not None,'original':original,'managed':old}))
    assert ui.seed_codex_status_line(cfg)=='updated'
    assert tomllib.loads(cfg.read_text())['tui']['status_line']==expected
    assert ui.seed_codex_status_line(cfg)=='present'
    assert ui.seed_codex_status_line(cfg,uninstall=True)=='restored'


def test_codex_footer_invalid_toml_never_overwritten(tmp_path):
    cfg=tmp_path/'config.toml';cfg.write_text('[tui\n')
    with pytest.raises(ValueError):ui.seed_codex_status_line(cfg)
    assert cfg.read_text()=='[tui\n'


def test_codex_footer_upgrade_replaces_custom_additions_with_the_one_list(tmp_path):
    cfg = tmp_path / 'config.toml'
    old = ['thread-name', 'model-with-reasoning', 'context-remaining']
    cfg.write_text('[tui]\nstatus_line=' + json.dumps(old + ['git-branch']) + '\n')
    cfg.with_name('.coordinator-status-line.json').write_text(json.dumps(
        {'version': 1, 'present': False, 'original': None, 'managed': old}))
    assert ui.seed_codex_status_line(cfg) == 'updated'
    assert tomllib.loads(cfg.read_text())['tui']['status_line'] == ['thread-name']
    assert ui.seed_codex_status_line(cfg) == 'present'


def test_codex_footer_is_automatic_in_install_and_owned_uninstall(monkeypatch,tmp_path):
    _stub_src(monkeypatch,tmp_path)
    home=_home(monkeypatch,tmp_path)
    cfg=home/'.codex'/'config.toml';cfg.parent.mkdir(parents=True)
    before='model="keep"\n[tui]\nstatus_line=["current-dir","git-branch"]\n'
    cfg.write_text(before)
    output=io.StringIO()
    assert ui.main(['--install','--hosts','codex'], version_text='2.1.316',dest_dir=tmp_path/'dest',out=output)==0
    assert 'codex status footer updated' in output.getvalue()
    assert tomllib.loads(cfg.read_text())['tui']['status_line']==['thread-name']
    output=io.StringIO()
    assert ui.main(['--uninstall','--hosts','codex'],dest_dir=tmp_path/'dest',out=output)==0
    assert 'codex status footer restored' in output.getvalue()
    assert tomllib.loads(cfg.read_text())==tomllib.loads(before)


@pytest.mark.parametrize('state',[None, {'version':1,'managed':[]}])
def test_codex_footer_malformed_ownership_never_changes_config(tmp_path,state):
    cfg=tmp_path/'config.toml';cfg.write_text('tui.status_line=["current-dir"]\n')
    cfg.with_name('.coordinator-status-line.json').write_text(json.dumps(state))
    before=cfg.read_bytes()
    with pytest.raises(ValueError):ui.seed_codex_status_line(cfg,uninstall=True)
    assert cfg.read_bytes()==before


@pytest.mark.parametrize('before,expected', [
    ('', ['thread-name']),
    ('[tui]\ntheme="custom"\n', ['thread-name']),
    ('[tui]\nterminal_title = ["spinner", "project"]\n', ['spinner', 'project', 'thread-name']),
    ('tui = { terminal_title = ["project"], theme = "x" }\n', ['project', 'thread-name']),
    ('[tui]\nterminal_title = ["thread-name", "project"]\n', ['thread-name', 'project']),
])
def test_codex_terminal_title_seeds_keeps_user_entries_noop_and_restores(tmp_path, before, expected):
    cfg = tmp_path / 'config.toml'; cfg.write_text(before, encoding='utf-8')
    original = tomllib.loads(before)
    assert ui.seed_codex_terminal_title(cfg) == ('present' if tomllib.loads(before).get('tui', {}).get('terminal_title') == expected else 'updated')
    assert tomllib.loads(cfg.read_text())['tui']['terminal_title'] == expected
    once = cfg.read_bytes()
    assert ui.seed_codex_terminal_title(cfg) == 'present' and cfg.read_bytes() == once
    ui.seed_codex_terminal_title(cfg, uninstall=True)
    assert tomllib.loads(cfg.read_text()) == original


def test_codex_terminal_title_uninstall_restores_bytes_and_retains_customized(tmp_path):
    cfg = tmp_path / 'config.toml'
    before = '# keep\n[tui]\ntheme="x" # c\nterminal_title = ["spinner", "project"]\n'
    cfg.write_text(before)
    assert ui.seed_codex_terminal_title(cfg) == 'updated'
    assert ui.seed_codex_status_line(cfg) == 'updated'
    assert ui.seed_codex_terminal_title(cfg, uninstall=True) == 'restored'
    assert ui.seed_codex_status_line(cfg, uninstall=True) == 'restored'
    assert cfg.read_text() == before
    assert ui.seed_codex_terminal_title(cfg) == 'updated'
    changed = cfg.read_text().replace('"spinner"', '"mine"')
    cfg.write_text(changed)
    assert ui.seed_codex_terminal_title(cfg, uninstall=True) == 'retained-customized'
    assert cfg.read_text() == changed


def test_codex_terminal_title_rejects_non_array_and_leaves_config(tmp_path):
    cfg = tmp_path / 'config.toml'; cfg.write_text('[tui]\nterminal_title = "x"\n')
    with pytest.raises(ValueError):
        ui.seed_codex_terminal_title(cfg)
    assert cfg.read_text() == '[tui]\nterminal_title = "x"\n'


def test_codex_terminal_title_is_automatic_in_install_and_owned_uninstall(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    cfg = home / '.codex' / 'config.toml'; cfg.parent.mkdir(parents=True)
    before = 'model="keep"\n[tui]\nterminal_title=["project"]\n'
    cfg.write_text(before)
    output = io.StringIO()
    assert ui.main(['--install', '--hosts', 'codex'], version_text='2.1.316', dest_dir=tmp_path / 'dest', out=output) == 0
    assert 'codex terminal title updated' in output.getvalue()
    assert tomllib.loads(cfg.read_text())['tui']['terminal_title'] == ['project', 'thread-name']
    output = io.StringIO()
    assert ui.main(['--uninstall', '--hosts', 'codex'], dest_dir=tmp_path / 'dest', out=output) == 0
    assert 'codex terminal title restored' in output.getvalue()
    assert tomllib.loads(cfg.read_text()) == tomllib.loads(before)


@pytest.mark.parametrize('event', ['Stop', 'SubagentStop', 'PostCompact'])
def test_title_refresh_rides_registered_lifecycle_handler(monkeypatch, tmp_path, event):
    from coordinator_core.host_hooks import codex_lifecycle
    handler = ui.codex_hook_events(tmp_path, tmp_path / 'engine')[event]['hooks'][0]
    if event in ui.CODEX_MCP_EVENT_FIELDS:
        assert handler == ui._codex_mcp_handler(event, 3)
    else:
        assert ui.EXTERNAL_SESSION_SCRIPT in handler['command'] and '--event ' + event in _shown(handler['command'])
    seen = []
    monkeypatch.setattr(codex_lifecycle, 'refresh_status', lambda payload, name: seen.append(name))
    codex_lifecycle.handle({'hook_event_name': event, 'session_id': 's'}, {})
    assert seen == [event]


def test_codex_install_scope_reports_local_tools_with_native_limits(monkeypatch,tmp_path):
    home,rc,output=_default_install(monkeypatch,tmp_path,('--install','--hosts','codex'))
    assert rc==0
    assert 'Codex local-tool PreToolUse (shell, projected edits, MCP, spawn briefs; native coverage limits apply)' in output
    assert 'shell-command PreToolUse only' not in output


def test_file_peer_line_names_the_file_relay_script_and_the_peer_pin():
    line = ui.authorized_keys_line("/home/a/unimatrix", interpreter="/usr/bin/python3", key_body="AAAAk", file_peer="alpha")  # abs-path-ok: synthetic unimatrix path, never opened
    assert line.startswith('restrict,command="/usr/bin/python3 ')
    assert line.endswith('unimatrix-file-relay.py --peer alpha" ssh-ed25519 AAAAk unimatrix')
    plain = ui.authorized_keys_line("/home/a/unimatrix", interpreter="/usr/bin/python3")  # abs-path-ok: synthetic unimatrix path, never opened
    assert "unimatrix-file-relay.py" not in plain and "unimatrix-relay.py" in plain


def _scripted_far(probe_reply):
    """A fake ssh `run`: the probe program gets `probe_reply`; the append program is recorded and answers `added`."""
    sent = []

    def run(argv, **kw):
        sent.append(kw["input"])
        out = "added\n" if "IsUserAnAdmin" in kw["input"] else probe_reply
        return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()

    run.sent = sent
    return run


def _appended_line(run):
    program = [p for p in run.sent if "IsUserAnAdmin" in p][-1]
    import ast
    return ast.literal_eval("(" + program.split("\n")[1].split("= ", 1)[1] + ")")[1]


def test_windows_installer_writes_posix_forced_command_for_a_linux_far_box(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    run = _scripted_far("linux\t/usr/bin/python3\t/home/me/.agent-coordinator-settings\n")
    status, line = ui.install_over_link("far", "KB", run=run, from_cidrs=["10.0.0.0/8"], file_peer="Mac-mini")
    assert status == "added"
    assert line == ('from="10.0.0.0/8",restrict,command="/usr/bin/python3 '
                    '/home/me/.agent-coordinator-settings/unimatrix/unimatrix-file-relay.py --peer Mac-mini" '
                    'ssh-ed25519 KB unimatrix')
    assert "\\" not in line.split("command=", 1)[1]
    assert _appended_line(run) == line
    relay = ui.install_over_link("far", "KB", run=run, from_cidrs=["10.0.0.0/8"])[1]
    assert "\\" not in relay and relay.endswith('/unimatrix/unimatrix-relay.py" ssh-ed25519 KB unimatrix')


def test_far_win32_box_keeps_ntpath_forced_command(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    bs = chr(92)
    home = bs.join(["C:", "Users", "me", ".agent-coordinator-settings"])
    run = _scripted_far(f"win32\tC:{bs}Python312{bs}python.exe\t{home}\n")
    line = ui.install_over_link("far", "KB", run=run, from_cidrs=["10.0.0.0/8"])[1]
    assert f"{home}{bs}unimatrix{bs}unimatrix-relay.py" in line and "/unimatrix" not in line


def test_relay_line_carries_no_pin_without_cidrs_and_rejects_a_bad_explicit_cidr(monkeypatch):
    run = _scripted_far("linux\t/usr/bin/python3\t/h/.agent-coordinator-settings\n")
    with pytest.raises(ValueError):
        ui.install_over_link("far", "KB", run=run, from_cidrs=["nope"])
    monkeypatch.setattr(ui, "control_from_cidrs", lambda explicit: (_ for _ in ()).throw(ValueError("no from= pin")))
    assert ui.install_over_link("far", "KB", run=run)[1].startswith("restrict,command=")


def test_authorized_keys_line_pins_from_and_joins_with_the_given_far_platform():
    line = ui.authorized_keys_line("/d", "/p", "KB", plat="linux", from_cidrs=["10.0.0.0/8", "fd00::/8"])
    assert line.startswith('from="10.0.0.0/8,fd00::/8",restrict,command="/p /d/unimatrix-relay.py"')
    assert ui.authorized_keys_line("/d", "/p", plat="win32").count("\\") == 1


def test_probe_program_resolves_far_home_like_the_live_relay_lines(tmp_path):
    new, old = tmp_path / ".agent-coordinator-settings", tmp_path / ".coordinator-claude-settings"

    def probe(env_home=None):
        env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_SETTINGS_HOME"}
        env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), **({"COORDINATOR_SETTINGS_HOME": env_home} if env_home else {}))
        r = subprocess.run([sys.executable, "-"], input=ui._PROBE_PROGRAM, capture_output=True, text=True, env=env)
        return Path(r.stdout.strip().split("\t")[2])

    assert probe() == new
    old.mkdir()
    assert probe() == old
    new.mkdir()
    assert probe() == new
    assert probe(str(old)) == new
    assert probe(str(tmp_path / "custom")) == tmp_path / "custom"


@pytest.mark.skipif(__import__("shutil").which("ssh-keygen") is None, reason="ssh-keygen required")
def test_file_key_mints_a_separate_key_is_idempotent_and_never_touches_the_relay_key(monkeypatch, tmp_path):
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    relay_key = home / ".secrets" / "ssh" / "unimatrix-zero"
    relay_key.parent.mkdir(parents=True)
    relay_key.write_text("relay private key")
    buf = io.StringIO()
    assert ui.main(["--file-key"], out=buf) == 0
    priv = home / ".secrets" / "ssh" / "unimatrix-file"
    assert priv.is_file() and relay_key.read_text() == "relay private key"
    text = buf.getvalue()
    assert str(priv) in text and "SHA256:" in text and "ssh-ed25519 " in text
    assert "minted an unencrypted private key" in text and "op://" not in text
    first = priv.read_bytes()
    assert ui.main(["--file-key"], out=io.StringIO()) == 0 and priv.read_bytes() == first


def test_file_key_with_pair_installs_the_file_peer_line_over_the_link(monkeypatch):
    monkeypatch.setattr(ui, "file_key", lambda **kw: (Path("priv"), "ssh-ed25519 FKB", "SHA256:x"))
    monkeypatch.setattr(ui._sibling("unimatrix-peer-contract.py"), "local_box", lambda: "Mac-mini")
    seen = []

    def fake(alias, body, run=None, control=False, from_cidrs=None, file_peer=None):
        seen.append((alias, body, from_cidrs, file_peer))
        return "added", "LINE"

    monkeypatch.setattr(ui, "install_over_link", fake)
    buf = io.StringIO()
    assert ui.main(["--file-key", "--pair", "far", "--from-cidr", "10.0.0.0/8"], out=buf) == 0
    assert seen == [("far", "FKB", ["10.0.0.0/8"], "Mac-mini")] and "file-key authorized_keys line added" in buf.getvalue()
    seen.clear()
    monkeypatch.setattr(ui, "install_over_link", lambda *a, **k: (_ for _ in ()).throw(ValueError("no from= pin")))
    buf = io.StringIO()
    assert ui.main(["--file-key", "--pair", "far"], out=buf) == 6 and "REFUSE: no from= pin" in buf.getvalue()
    buf = io.StringIO()
    assert ui.main(["--file-key"], out=buf) == 0 and "file-key authorized_keys line" not in buf.getvalue()


def test_install_prints_a_separate_file_key_line(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    rc, out = _run(["--install"], "2.1.316", dest, tmp_path / "gemini" / "hooks.json")
    assert rc == 0
    assert [l for l in out.splitlines() if "unimatrix-file-relay.py --peer <box>" in l and "restrict,command=" in l]


def _tui_home(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    monkeypatch.delenv("GROK_HOME", raising=False)
    _stub_src(monkeypatch, tmp_path)
    return home, home / ".gemini" / "antigravity-cli" / "settings.json", home / ".grok" / "config.toml"


def _tui_main(tmp_path, flag, hosts="agy,grok"):
    buf = io.StringIO()
    rc = ui.main([flag, "--hosts", hosts], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf)
    return rc, buf.getvalue()


def test_tui_status_lines_install_twice_noop_and_uninstall_restores_bytes(monkeypatch, tmp_path):
    _, agy, grok = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    grok.parent.mkdir(parents=True)
    agy_before = b'{\r\n "theme": "dark",\r\n "other": {"k": 1}\r\n}'
    grok_before = b'# mine\r\nmodel = "x"\r\n[mcp.foreign]\r\nurl = "u"'
    agy.write_bytes(agy_before)
    grok.write_bytes(grok_before)
    rc, out = _tui_main(tmp_path, "--install")
    assert rc == 0 and "agy status line updated" in out and "grok status line updated" in out
    data = json.loads(agy.read_text(encoding="utf-8"))
    assert data["theme"] == "dark" and data["other"] == {"k": 1}
    assert data["statusLine"]["command"].endswith(" agy")
    parsed = tomllib.loads(grok.read_text(encoding="utf-8"))
    assert parsed["model"] == "x" and parsed["mcp"]["foreign"] == {"url": "u"}
    assert parsed["ui"]["status_line"]["type"] == "command"
    assert parsed["ui"]["status_line"]["command"].endswith(ui.GROK_STATUS_SCRIPT if os.name == "nt" else " grok")
    once = (agy.read_bytes(), grok.read_bytes())
    rc, out = _tui_main(tmp_path, "--install")
    assert "agy status line present" in out and "grok status line present" in out
    assert (agy.read_bytes(), grok.read_bytes()) == once
    rc, out = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and "agy status line restored" in out and "grok status line restored" in out
    assert agy.read_bytes() == agy_before and grok.read_bytes() == grok_before
    assert not list(agy.parent.glob(".coordinator-status-line-*")) and not list(grok.parent.glob(".coordinator-status-line-*"))


def test_tui_status_lines_seed_absent_host_dirs_and_uninstall_removes_them(monkeypatch, tmp_path):
    _, agy, grok = _tui_home(monkeypatch, tmp_path)
    assert not agy.parent.exists() and not grok.parent.exists()
    rc, _ = _tui_main(tmp_path, "--install")
    assert rc == 0 and "statusLine" in json.loads(agy.read_text()) and "status_line" in tomllib.loads(grok.read_text())["ui"]
    rc, _ = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and not agy.exists() and not grok.exists()


def test_tui_status_default_hosts_include_grok_and_honour_grok_home(monkeypatch, tmp_path):
    home, agy, _ = _tui_home(monkeypatch, tmp_path)
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grokhome"))
    buf = io.StringIO()
    assert ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0
    assert (tmp_path / "grokhome" / "config.toml").is_file() and agy.is_file() and not (home / ".grok").exists()


def test_tui_status_lines_keep_user_customised_lines(monkeypatch, tmp_path):
    _, agy, grok = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    grok.parent.mkdir(parents=True)
    mine_agy = '{"statusLine": {"command": "my-line"}}\n'
    mine_grok = '[ui.status_line]\ntype = "command"\ncommand = "my-line"\n'
    agy.write_text(mine_agy)
    grok.write_text(mine_grok)
    rc, out = _tui_main(tmp_path, "--install")
    assert rc == 0 and "agy status line retained-customized" in out and "grok status line retained-customized" in out
    agy_data = json.loads(agy.read_text())
    assert agy_data["statusLine"] == {"command": "my-line"} and agy_data["permissions"]["allow"] == ui.agy_absolute_allow_rules(tmp_path / "dest")
    assert grok.read_text() == mine_grok
    rc, out = _tui_main(tmp_path, "--uninstall")
    assert "agy status line absent" in out and agy.read_text() == mine_agy and grok.read_text() == mine_grok


def test_tui_status_uninstall_after_user_edits_keeps_them_and_drops_only_ours(monkeypatch, tmp_path):
    _, agy, grok = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    agy.write_text('{"theme": "dark"}\n')
    _tui_main(tmp_path, "--install")
    data = json.loads(agy.read_text())
    data["added"] = 1
    agy.write_text(json.dumps(data))
    grok.write_bytes(grok.read_bytes() + b'added = 1\n')
    rc, out = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and "agy status line restored" in out and "grok status line restored" in out
    assert json.loads(agy.read_text()) == {"theme": "dark", "added": 1}
    assert tomllib.loads(grok.read_text()) == {"added": 1}
    # customised after install: retained
    agy.write_text('{"theme": "dark"}\n')
    _tui_main(tmp_path, "--install")
    data = json.loads(agy.read_text())
    data["statusLine"] = {"command": "later"}
    agy.write_text(json.dumps(data))
    _, out = _tui_main(tmp_path, "--uninstall", "agy")
    assert "agy status line retained-customized" in out and json.loads(agy.read_text())["statusLine"] == {"command": "later"}


def _fake_engine(tmp_path):
    pkg = tmp_path / "eng" / "coordinator_core" / "tui_status"
    pkg.mkdir(parents=True)
    (pkg.parent / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text("import sys\nprint('host=' + ' '.join(sys.argv[1:]))\n")
    _ship_registry(tmp_path / "eng")
    _write_stubs(_engine_bin(tmp_path, "eng"))
    return tmp_path / "eng"


def test_tui_status_command_is_the_door_and_host_with_no_interpreter_or_engine(monkeypatch):
    monkeypatch.setattr(ui, "settings_home", lambda: Path("/home/me/.coordinator-claude-settings"))
    for host in ("grok", "agy"):
        cmd = ui._tui_status_command(host, platform="posix")
        assert shlex.split(cmd) == ["/home/me/.coordinator-claude-settings/bin/statusline", host]
        assert ui._status_command_ours({"command": cmd}, host)
        assert not ui._status_command_ours({"command": cmd}, "agy" if host == "grok" else "grok")


def test_every_earlier_status_command_form_is_ours(monkeypatch):
    for legacy in (f'/py/python.exe -c "{ui._LEGACY_TUI_STATUS_BOOT}" /eng agy',
                   "/py/python3 /u/unimatrix-tui-status-launch.py /eng agy",
                   "/py/python3 -m coordinator_core.tui_status agy"):
        assert ui._status_command_ours({"command": legacy}, "agy")
        assert not ui._status_command_ours({"command": legacy}, "grok")


def test_tui_status_legacy_dash_c_form_is_ours_and_replaced(tmp_path):
    legacy = f'/py/python.exe -c "{ui._LEGACY_TUI_STATUS_BOOT}" /eng agy'
    cfg = tmp_path / "settings.json"
    cfg.write_text(json.dumps({"statusLine": {"command": legacy}}))
    assert ui.seed_host_status_line(cfg, "agy") == "updated"
    assert json.loads(cfg.read_text())["statusLine"]["command"] == ui._tui_status_command("agy")


def test_tui_status_install_upgrades_our_bare_module_form(monkeypatch, tmp_path):
    _, agy, grok = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    grok.parent.mkdir(parents=True)
    agy.write_text(json.dumps({"theme": "dark", "statusLine": {"command": "/py/python3 -m coordinator_core.tui_status agy"}}))
    grok.write_text('x = 1\n[ui.status_line]\ntype = "command"\ncommand = "/py/python3 -m coordinator_core.tui_status grok"\n')
    rc, out = _tui_main(tmp_path, "--install")
    assert "agy status line updated" in out and "grok status line updated" in out
    data = json.loads(agy.read_text())
    assert data["theme"] == "dark" and data["statusLine"]["command"] == ui._tui_status_command("agy")
    parsed = tomllib.loads(grok.read_text())
    assert parsed["x"] == 1 and parsed["ui"]["status_line"]["command"] == ui._tui_status_command("grok", grok.parent)
    rc, out = _tui_main(tmp_path, "--install")
    assert "agy status line present" in out and "grok status line present" in out


def test_tui_status_grok_windows_command_is_one_cmd_path_that_calls_the_door(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "_grok_cmd_form", lambda host, platform=None: host == "grok")
    monkeypatch.setattr(ui, "settings_home", lambda: tmp_path / "settings")
    cfg = tmp_path / "grokhome" / "config.toml"
    cfg.parent.mkdir()
    legacy = f'/py/python.exe -c "{ui._LEGACY_TUI_STATUS_BOOT}" /eng grok'
    cfg.write_text('[ui.status_line]\ntype = "command"\ncommand = ' + json.dumps(legacy) + "\n")
    assert ui.seed_host_status_line(cfg, "grok") == "updated"
    cmd = tomllib.loads(cfg.read_text())["ui"]["status_line"]["command"]
    script = cfg.parent / ui.GROK_STATUS_SCRIPT
    assert cmd == script.as_posix() and not any(c in cmd for c in " \"'\\")
    assert script.read_bytes().decode() == ui._grok_status_script_text("nt")
    assert ui._status_command_ours({"command": cmd}, "grok") and not ui._status_command_ours({"command": cmd}, "agy")
    assert ui.seed_host_status_line(cfg, "grok") == "present"
    script.write_text('@echo off\r\n"C:\\Python312\\python.exe" "C:\\u\\unimatrix-tui-status-launch.py" "C:\\dev\\claude-klabauter" grok\r\n')  # abs-path-ok: carve-out=coordinator-bin-tests-statusline-door-mirror-fixtures
    assert ui.seed_host_status_line(cfg, "grok") == "updated"
    assert script.read_bytes().decode() == ui._grok_status_script_text("nt")
    assert ui.seed_host_status_line(cfg, "grok", uninstall=True) == "restored"
    assert not script.exists()
    cfg.write_text('[ui.status_line]\ntype = "command"\ncommand = "my-line"\n')
    assert ui.seed_host_status_line(cfg, "grok") == "retained-customized"


@pytest.mark.skipif(os.name != "nt", reason="spawns the installed status script as Grok does on Windows")
def test_tui_status_grok_legacy_ps1_upgrades_to_a_directly_spawnable_script(monkeypatch, tmp_path):
    """Grok spawns `command` as one process image: a `.ps1` there is os error 193; ours must spawn."""
    door = tmp_path / "door.cmd"
    door.write_bytes(b"@echo off\r\necho host=%1\r\n")
    monkeypatch.setattr(ui, "status_line_door", lambda platform=None: door.as_posix())
    cfg = tmp_path / "grokhome" / "config.toml"
    cfg.parent.mkdir()
    legacy_script = cfg.parent / ui.GROK_LEGACY_STATUS_SCRIPTS[0]
    legacy_script.write_text("old")
    cfg.write_text('[ui.status_line]\ntype = "command"\ncommand = ' + json.dumps(legacy_script.as_posix()) + "\n")
    assert ui.seed_host_status_line(cfg, "grok") == "updated"
    cmd = tomllib.loads(cfg.read_text())["ui"]["status_line"]["command"]
    assert cmd.endswith(ui.GROK_STATUS_SCRIPT) and not legacy_script.exists()
    done = subprocess.run([cmd], input="{}", capture_output=True, text=True, timeout=60, cwd=tmp_path)
    assert done.returncode == 0 and done.stdout.strip() == "host=grok", done.stderr


def test_tui_status_grok_legacy_command_in_toml_literal_string_is_replaced(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "_grok_cmd_form", lambda host, platform=None: False)
    legacy = f'C:\\py\\python.exe -c "{ui._LEGACY_TUI_STATUS_BOOT}" D:\\eng grok'
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"x = 1\n[ui.status_line]\ntype = \"command\"\ncommand = '''{legacy}'''\n")
    assert ui.seed_host_status_line(cfg, "grok") == "updated"
    parsed = tomllib.loads(cfg.read_text())
    assert parsed["x"] == 1 and parsed["ui"]["status_line"]["command"] == ui._tui_status_command("grok")
    cfg.write_text('[ui.status_line]\ntype = "command"\ncommand = \'\'\'my-line\'\'\'\n')
    assert ui.seed_host_status_line(cfg, "grok") == "retained-customized"


def test_tui_status_agy_empty_type_key_is_ours(tmp_path):
    """agy rewrites its settings and adds `"type": ""` to our statusLine; that value is still ours."""
    cfg = tmp_path / "settings.json"
    cfg.write_text(json.dumps({"theme": "dark", "statusLine": {"type": "", "command": "/py/python3 -m coordinator_core.tui_status agy"}}))
    assert ui.seed_host_status_line(cfg, "agy") == "updated"
    want = ui._tui_status_command("agy")
    assert json.loads(cfg.read_text())["statusLine"]["command"] == want
    assert ui.seed_host_status_line(cfg, "agy") == "present"
    cfg.write_text(json.dumps({"theme": "dark", "statusLine": {"type": "", "command": want}}, indent=4))
    assert ui.seed_host_status_line(cfg, "agy") == "present"
    fresh = tmp_path / "fresh" / "settings.json"
    assert ui.seed_host_status_line(fresh, "agy") == "created"
    fresh.write_text(json.dumps({"statusLine": {"type": "", "command": want}, "added": 1}))
    assert ui.seed_host_status_line(fresh, "agy", uninstall=True) == "restored"
    assert json.loads(fresh.read_text()) == {"added": 1}


def test_tui_status_invalid_config_is_never_overwritten(tmp_path):
    cfg = tmp_path / "settings.json"
    cfg.write_text("{not json")
    with pytest.raises(ValueError):
        ui.seed_host_status_line(cfg, "agy")
    assert cfg.read_text() == "{not json"
    toml = tmp_path / "config.toml"
    toml.write_text("[ui\n")
    with pytest.raises(ValueError):
        ui.seed_host_status_line(toml, "grok")
    assert toml.read_text() == "[ui\n"


def _handoff_install(monkeypatch, tmp_path, *, live=True, change=False, pid_json=False, boom=None, converge=None):
    """Install twice into one dest; the second install runs with a stub router seam. Returns (rc, out, calls)."""
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    dest = tmp_path / "d"
    assert _run(["--install"], "2.1.316", dest)[0] == 0
    if change:
        (_engine_bin(tmp_path) / ui.ROUTER_SCRIPT).write_text("# stub PipeServer v2\n", encoding="utf-8")
    if pid_json:
        (dest / "router").mkdir(exist_ok=True)
        recorded = "0" * 64 if pid_json == "stale" else ui.router_closure_digest(dest)
        (dest / "router" / "router.pid.json").write_text(
            json.dumps({"pid": 1, "procStart": "x", "codeDigest": recorded}), encoding="utf-8")
    calls = []

    def restart(d, say):
        calls.append(d)
        if boom:
            raise boom
        return {"stopped": "handshake", "old_pid": 11, "new_pid": 22}

    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=dest, out=buf, hooks_path=tmp_path / "h.json",
                 router_live=lambda d: live, restart_router=restart, converge=converge)
    return rc, buf.getvalue(), calls


def test_changed_router_closure_with_live_router_restarts_once(monkeypatch, tmp_path):
    rc, out, calls = _handoff_install(monkeypatch, tmp_path, change=True, pid_json=True)
    assert rc == 0 and calls == [tmp_path / "d"]
    assert "router restarted: handshake old pid 11 new pid 22" in out


def test_unchanged_closure_leaves_a_handshake_router_alone(monkeypatch, tmp_path):
    rc, out, calls = _handoff_install(monkeypatch, tmp_path, pid_json=True)
    assert rc == 0 and calls == [] and "router restarted" not in out


def test_unchanged_closure_restarts_a_live_router_without_pid_record(monkeypatch, tmp_path):
    rc, out, calls = _handoff_install(monkeypatch, tmp_path)
    assert rc == 0 and len(calls) == 1 and "router restarted" in out


def test_unchanged_closure_restarts_a_router_started_on_other_code(monkeypatch, tmp_path):
    rc, out, calls = _handoff_install(monkeypatch, tmp_path, pid_json="stale")
    assert rc == 0 and calls == [tmp_path / "d"] and "router restarted" in out


def test_router_pid_record_without_a_code_digest_counts_as_stale(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    dest = tmp_path / "d"
    assert _run(["--install"], "2.1.316", dest)[0] == 0
    (dest / "router").mkdir(exist_ok=True)
    (dest / "router" / "router.pid.json").write_text('{"pid": 1, "procStart": "x"}', encoding="utf-8")
    assert ui.router_runs_stale_code(dest) is True


def test_a_router_found_dead_after_install_is_started(monkeypatch, tmp_path):
    rc, out, calls = _handoff_install(monkeypatch, tmp_path, live=False, change=True)
    assert rc == 0 and calls == [tmp_path / "d"]
    assert "router started: new pid 22" in out and "router restarted" not in out


def test_a_router_start_failure_exits_8_for_a_dead_router(monkeypatch, tmp_path):
    rc, out, calls = _handoff_install(monkeypatch, tmp_path, live=False, boom=RuntimeError("no lease"))
    assert rc == 8 and len(calls) == 1 and "REFUSE: router start failed: no lease" in out


def _converge_install(monkeypatch, tmp_path, *, change_supervisor, boom=None):
    """Install, optionally change the engine's roster script, reinstall with an injected converge; returns (rc, out, calls)."""
    src = _stub_src(monkeypatch, tmp_path)
    (src / "unimatrix-roster.py").write_text("# roster v1\n", encoding="utf-8")
    _home(monkeypatch, tmp_path)
    dest = tmp_path / "d"
    assert _run(["--install"], "2.1.316", dest)[0] == 0
    if change_supervisor:
        (src / "unimatrix-roster.py").write_text("# roster v2\n", encoding="utf-8")
    calls = []

    def converge(d, code_since, say):
        calls.append((d, code_since))
        if boom:
            raise boom
        return {"stopped": [101, 102], "started": ["machine-a", "machine-c"], "duplicates": []}

    buf = io.StringIO()
    before = time.time()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=dest, out=buf, hooks_path=tmp_path / "h.json",
                 router_live=lambda d: True, restart_router=lambda d, say: {}, converge=converge)
    return rc, buf.getvalue(), calls, before


def test_install_converges_supervisors_with_the_copy_time_of_a_changed_supervisor_script(monkeypatch, tmp_path):
    rc, out, calls, before = _converge_install(monkeypatch, tmp_path, change_supervisor=True)
    assert rc == 0 and len(calls) == 1 and calls[0][0] == tmp_path / "d"
    assert calls[0][1] is not None and before <= calls[0][1] <= time.time()
    assert "supervisors converged: stopped pid 101, 102; started machine-a, machine-c" in out


def test_install_converges_with_no_code_since_when_no_supervisor_script_changed(monkeypatch, tmp_path):
    rc, out, calls, _ = _converge_install(monkeypatch, tmp_path, change_supervisor=False)
    assert rc == 0 and calls and calls[0][1] is None
    assert out.count("supervisors converged:") == 1


def test_converge_failure_warns_and_keeps_the_copy(monkeypatch, tmp_path):
    rc, out, calls, _ = _converge_install(monkeypatch, tmp_path, change_supervisor=True, boom=RuntimeError("link pass broke"))
    assert rc == 0 and len(calls) == 1
    assert "WARN: supervisors not converged: link pass broke" in out and "unimatrix-autolink.py restart" in out
    assert (tmp_path / "d" / "unimatrix-roster.py").read_text(encoding="utf-8") == "# roster v2\n"


def test_install_without_injected_converge_never_touches_the_machine_under_an_overridden_hooks_path(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    monkeypatch.setattr(ui, "converge_installed_supervisors", lambda *a: pytest.fail("converged the real machine"))
    monkeypatch.setattr(ui, "restart_installed_router", lambda *a: pytest.fail("started the real router"))
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf,
                 hooks_path=tmp_path / "h.json", router_live=lambda d: False)
    assert rc == 0 and "supervisors converged" not in buf.getvalue() and "router started" not in buf.getvalue()


def test_restart_refusal_exits_8_and_keeps_the_copy(monkeypatch, tmp_path):
    rc, out, calls = _handoff_install(monkeypatch, tmp_path, change=True, boom=RuntimeError("lease pid 7 still held"))
    assert rc == 8 and len(calls) == 1
    assert "REFUSE: router restart failed: lease pid 7 still held" in out
    assert (tmp_path / "d" / ui.ROUTER_SCRIPT).read_text(encoding="utf-8") == "# stub PipeServer v2\n"


def _proc_update_install(monkeypatch, tmp_path, *, change_proc):
    """Install, record a live router's codeDigest of that install, optionally change the engine's _unimatrix/proc.py,
    reinstall with a live-router stand-in (the restart itself is stubbed: this pins the install's handoff decision). Returns (rc, out, restart calls, dest)."""
    src = _stub_src(monkeypatch, tmp_path)
    (src / "_unimatrix").mkdir()
    proc_src = src / "_unimatrix" / "proc.py"
    proc_src.write_text("def codex_holder_live():\n    return False\n", encoding="utf-8")
    _home(monkeypatch, tmp_path)
    dest = tmp_path / "d"
    assert _run(["--install"], "2.1.316", dest)[0] == 0
    (dest / "router").mkdir(exist_ok=True)
    (dest / "router" / "router.pid.json").write_text(
        json.dumps({"pid": 1, "procStart": "x", "codeDigest": ui.router_closure_digest(dest)}), encoding="utf-8")
    if change_proc:
        proc_src.write_text("def codex_holder_live():\n    return True\n", encoding="utf-8")
    calls = []

    def restart(d, say):
        calls.append(d)
        return {"stopped": "handshake", "old_pid": 11, "new_pid": 22}

    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=dest, out=buf, hooks_path=tmp_path / "h.json",
                 router_live=lambda d: True, restart_router=restart)
    return rc, buf.getvalue(), calls, dest


def test_install_hands_a_live_router_off_when_only_unimatrix_proc_changed(monkeypatch, tmp_path):
    rc, out, calls, dest = _proc_update_install(monkeypatch, tmp_path, change_proc=True)
    assert rc == 0 and calls == [dest] and "router restarted: handshake old pid 11 new pid 22" in out
    assert "return True" in (dest / "_unimatrix" / "proc.py").read_text(encoding="utf-8")


def test_install_leaves_a_live_router_alone_when_unimatrix_proc_is_unchanged(monkeypatch, tmp_path):
    rc, out, calls, _ = _proc_update_install(monkeypatch, tmp_path, change_proc=False)
    assert rc == 0 and calls == [] and "router restarted" not in out


def test_router_closure_digest_tracks_closure_bytes(tmp_path):
    assert ui.router_closure_digest(tmp_path) is None
    (tmp_path / ui.ROUTER_SCRIPT).write_text("# a\n", encoding="utf-8")
    first = ui.router_closure_digest(tmp_path)
    assert first == ui.router_closure_digest(tmp_path)
    (tmp_path / ui.ROUTER_SCRIPT).write_text("# b\n", encoding="utf-8")
    assert ui.router_closure_digest(tmp_path) != first


def test_default_install_grants_agy_only_the_exact_submit_command(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    rc, _ = _tui_main(tmp_path, "--install")
    assert rc == 0
    allow = json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"]
    launcher = str(ui.settings_home() / "bin" / ("coordinator-invoke.exe" if sys.platform == "win32" else "coordinator-invoke"))
    assert allow == ui.agy_absolute_allow_rules(tmp_path / "dest")
    assert f"command({launcher} engine_ask.submit)" in allow
    assert Path(launcher).is_absolute()
    assert {r for r in allow if "*" in r} == {*ui.AGY_MCP_ALLOW_RULES, ui.AGY_BARE_SAFE_COMMIT_RULE}


def test_agy_allow_rule_installs_once_keeps_operator_entries_and_uninstall_restores_bytes(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    mine = "command(Get-ChildItem ~/x)"
    before = json.dumps({"permissions": {"allow": [mine]}, "theme": "dark"}).encode("utf-8")
    agy.write_bytes(before)
    rc, out = _tui_main(tmp_path, "--install")
    assert rc == 0 and "agy allow rule updated" in out
    allow = json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert allow == [mine, *ui.agy_absolute_allow_rules(tmp_path / "dest")]
    once = agy.read_bytes()
    rc, out = _tui_main(tmp_path, "--install")
    assert "agy allow rule present" in out and agy.read_bytes() == once
    rc, out = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and "agy allow rule restored" in out
    assert agy.read_bytes() == before
    assert not list(agy.parent.glob(".coordinator-*"))


def test_agy_allow_rule_uninstall_after_edit_removes_only_our_entry(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    mine = "command(keep me)"
    _tui_main(tmp_path, "--install")
    data = json.loads(agy.read_text(encoding="utf-8"))
    data["permissions"]["allow"].append(mine)
    agy.write_text(json.dumps(data), encoding="utf-8")
    rc, out = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and "agy allow rule restored" in out
    assert json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"] == [mine]


def test_agy_allow_rule_reinstall_migrates_legacy_wildcard_and_uninstall_removes_both(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    mine = "command(keep me)"
    legacy = "command(coordinator-invoke *)"
    before = json.dumps({"permissions": {"allow": [mine]}}).encode("utf-8")
    agy.write_bytes(before)
    _tui_main(tmp_path, "--install")
    data = json.loads(agy.read_text(encoding="utf-8"))
    data["permissions"]["allow"] = [mine, legacy]
    agy.write_text(json.dumps(data), encoding="utf-8")
    rc, out = _tui_main(tmp_path, "--install")
    assert rc == 0 and "agy allow rule updated" in out
    allow = json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert allow == [mine, *ui.agy_absolute_allow_rules(tmp_path / "dest")]
    once = agy.read_bytes()
    rc, out = _tui_main(tmp_path, "--install")
    assert "agy allow rule present" in out and agy.read_bytes() == once
    rc, out = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and agy.read_bytes() == before

    agy.write_bytes(json.dumps({"permissions": {"allow": [mine, legacy]}}).encode("utf-8"))
    _tui_main(tmp_path, "--install")
    assert json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"] == [mine, legacy, *ui.agy_absolute_allow_rules(tmp_path / "dest")]
    _tui_main(tmp_path, "--uninstall")

    _tui_main(tmp_path, "--install")
    data = json.loads(agy.read_text(encoding="utf-8"))
    data["permissions"]["allow"] = [mine, legacy, ui.AGY_ALLOW_RULE]
    agy.write_text(json.dumps(data), encoding="utf-8")
    _tui_main(tmp_path, "--install")
    data = json.loads(agy.read_text(encoding="utf-8"))
    data["permissions"]["allow"].append(legacy)
    agy.write_text(json.dumps(data), encoding="utf-8")
    rc, out = _tui_main(tmp_path, "--uninstall")
    assert json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"] == [mine]


def test_agy_allow_rule_default_grants_absolute_line_and_reports_it(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    absolute = ui.agy_absolute_allow_rule()
    expected = ui.agy_absolute_allow_rules(tmp_path / "dest")
    rc, out = _tui_main(tmp_path, "--install")
    assert rc == 0 and f"agy allow rule granted: {absolute}" in out
    allow = json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert allow == expected
    # agy `permissions.allow` entries have the form `command(<cmd>)`.
    inner = allow[0][len("command("):-1]
    assert Path(inner.split(" ", 1)[0]).is_absolute()


def test_agy_allow_rule_is_the_advisory_command_and_prior_forms_are_owned(monkeypatch, tmp_path):
    from coordinator_core import warp_fire

    assert ui.AGY_ALLOW_RULE == f"command({warp_fire.INVOKE_SUBMIT_COMMAND})"
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    mine = "command(keep me)"
    _tui_main(tmp_path, "--install")
    agy.write_text(json.dumps({"permissions": {"allow": [mine, ui.AGY_PRIOR_ALLOW_RULE]}}), encoding="utf-8")
    _tui_main(tmp_path, "--install")
    assert json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"] == [mine, *ui.agy_absolute_allow_rules(tmp_path / "dest")]
    assert ui.AGY_PRIOR_ALLOW_RULE not in json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"]


def test_agy_allow_rule_migrates_bare_and_legacy_lines_to_absolute_and_uninstalls(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    mine = "command(keep me)"
    legacy = "command(coordinator-invoke *)"
    before = json.dumps({"permissions": {"allow": [mine]}}).encode("utf-8")
    agy.write_bytes(before)
    absolute = ui.agy_absolute_allow_rule()
    expected = ui.agy_absolute_allow_rules(tmp_path / "dest")
    assert absolute != ui.AGY_ALLOW_RULE and str(ui.settings_home() / "bin" / "coordinator-invoke") in absolute
    rc, out = _tui_main(tmp_path, "--install")
    assert rc == 0 and f"agy allow rule granted: {absolute}" in out
    assert json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"] == [mine, *expected]
    data = json.loads(agy.read_text(encoding="utf-8"))
    data["permissions"]["allow"] = [mine, legacy, ui.AGY_ALLOW_RULE]
    agy.write_text(json.dumps(data), encoding="utf-8")
    _tui_main(tmp_path, "--install")
    migrated = json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert migrated[0] == mine and legacy not in migrated and sorted(migrated[1:]) == sorted(expected)
    _tui_main(tmp_path, "--install")
    rc, _ = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and agy.read_bytes() == before


# `"toolPermission": "always-proceed"` in agy's settings.json approves every tool call regardless of --mode.
_BYPASS = {"toolPermission": "always-proceed"}


def test_install_removes_always_proceed_and_uninstall_restores_the_file_byte_for_byte(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    before = json.dumps({**_BYPASS, "theme": "dark"}).encode("utf-8")
    agy.write_bytes(before)
    rc, out = _tui_main(tmp_path, "--install")
    data = json.loads(agy.read_text(encoding="utf-8"))
    assert rc == 0 and "toolPermission" not in data and "always-proceed" not in agy.read_text(encoding="utf-8")
    assert data["permissions"]["allow"] == ui.agy_absolute_allow_rules(tmp_path / "dest") and data["theme"] == "dark"
    once = agy.read_bytes()
    rc, out = _tui_main(tmp_path, "--install")
    assert "agy allow rule present" in out and agy.read_bytes() == once
    rc, out = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and agy.read_bytes() == before


def test_install_removes_always_proceed_agy_rewrote_after_install_and_keeps_the_original_restore(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    before = json.dumps({"permissions": {"allow": ["command(keep me)"]}, **_BYPASS}).encode("utf-8")
    agy.write_bytes(before)
    _tui_main(tmp_path, "--install")
    data = json.loads(agy.read_text(encoding="utf-8"))
    data.update(_BYPASS)
    agy.write_text(json.dumps(data), encoding="utf-8")
    rc, out = _tui_main(tmp_path, "--install")
    assert "agy allow rule updated" in out and "toolPermission" not in json.loads(agy.read_text(encoding="utf-8"))
    rc, out = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and agy.read_bytes() == before


def test_uninstall_after_edit_restores_the_recorded_always_proceed_and_keeps_operator_entries(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    agy.write_bytes(json.dumps(_BYPASS).encode("utf-8"))
    _tui_main(tmp_path, "--install")
    data = json.loads(agy.read_text(encoding="utf-8"))
    data["permissions"]["allow"].append("command(keep me)")
    agy.write_text(json.dumps(data), encoding="utf-8")
    rc, out = _tui_main(tmp_path, "--uninstall")
    after = json.loads(agy.read_text(encoding="utf-8"))
    assert rc == 0 and after == {"permissions": {"allow": ["command(keep me)"]}, **_BYPASS}


def test_agy_allow_rules_seeds_all_entries_and_uninstall_removes_all(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    dest = tmp_path / "dest"
    expected = ui.agy_absolute_allow_rules(dest)
    assert len(expected) == 7 + len(ui.AGY_ENGINE_OPS) + 4
    assert {*ui.AGY_MCP_ALLOW_RULES, ui.AGY_BARE_SAFE_COMMIT_RULE} <= set(expected)
    for op in ui.AGY_ENGINE_OPS:
        assert f"command(coordinator-invoke {op})" in expected
    assert any("coordinator-safe-commit" in r for r in expected)
    assert any("unimatrix-send.py" in r for r in expected)
    for op in ui.AGY_ENGINE_OPS:
        assert any(op in r for r in expected)
    assert ui.seed_agy_allow_rule(agy, rules=expected) == "created"
    assert json.loads(agy.read_text(encoding="utf-8"))["permissions"]["allow"] == expected
    assert ui.seed_agy_allow_rule(agy, rules=expected) == "present"
    assert ui.seed_agy_allow_rule(agy, uninstall=True) == "restored"
    assert not agy.exists()


def test_install_leaves_a_non_bypass_tool_permission_untouched(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    agy.write_bytes(json.dumps({"toolPermission": "request-review"}).encode("utf-8"))
    _tui_main(tmp_path, "--install")
    assert json.loads(agy.read_text(encoding="utf-8"))["toolPermission"] == "request-review"
    rc, _ = _tui_main(tmp_path, "--uninstall")
    assert rc == 0 and json.loads(agy.read_text(encoding="utf-8")) == {"toolPermission": "request-review"}


def test_install_agy_skills_drops_scratch_roots_and_adds_no_coordinator_source(monkeypatch, tmp_path):
    monkeypatch.setattr(ui._seed(), "is_scratch_root", lambda p: str(p).startswith("/private/tmp/claude/"))
    seed = ui._seed()
    sj = tmp_path / "skills.json"
    ok = tmp_path / "ok" / "skills"
    ok.mkdir(parents=True)
    # Source: observed ~/.gemini/config/skills.json listing another session's /private/tmp scratchpad (R1 item 5).
    sj.write_text(json.dumps({"entries": [{"path": "/private/tmp/claude/scratchpad/skills"}, {"path": str(ok)}]}))
    assert seed.seed_agy_skills(sj, "/p/plugin/skills") == "pruned"
    assert [e["path"] for e in json.loads(sj.read_text())["entries"]] == [str(ok)]
    assert seed.seed_agy_skills(sj, "/p/plugin/skills") == "present"


def test_install_heals_a_stale_profile_in_one_run_and_a_second_run_is_idempotent(monkeypatch, tmp_path):
    plugin = _engine_tree_and_plugin(monkeypatch, tmp_path)
    users = tmp_path / "Users"
    home = users / "me"
    stale = users / "me_old"
    for d in (home, stale / "skills"):
        d.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    gem = home / ".gemini"
    (gem / "config").mkdir(parents=True)
    cache = tmp_path / "cache" / "coordinator" / "4.6.21" / "skills"
    klab = tmp_path / "klabauter" / "coordinator" / "skills"
    for d in (cache, klab):
        d.mkdir(parents=True)
    foreign = tmp_path / "foreign-skills"
    foreign.mkdir()
    (gem / "config" / "plugins.json").write_text(json.dumps({"entries": [
        {"path": str(stale), "include_only": ["agy-plugin"]}, {"path": str(tmp_path / "gone")}]}), encoding="utf-8")
    (gem / "config" / "skills.json").write_text(json.dumps({"entries": [
        {"path": str(cache)}, {"path": str(klab)}, {"path": str(stale / "skills")}, {"path": str(foreign)}]}), encoding="utf-8")
    old_python = stale / "python.exe"
    (gem / "GEMINI.md").write_text(
        f"mine\n{ui.DOCTRINE_BEGIN}\n{old_python} {stale}/unimatrix-send.py\n{ui.DOCTRINE_END}\n", encoding="utf-8")
    pins = [str(old_python)]
    monkeypatch.setattr(ui, "_pin_raw", lambda: pins[-1])
    monkeypatch.setattr(ui, "_write_pin", lambda interp: pins.append(interp) or True)
    argv = ("--install", "--hosts", "agy", "--plugin-root", str(plugin))

    def run():
        buf = io.StringIO()
        rc = ui.main(list(argv), version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf)
        return rc, buf.getvalue()

    rc, out = run()
    assert rc == 0, out
    assert pins[-1] == sys.executable and len(pins) == 2
    tree = tmp_path / "dest" / "agy-plugin"
    assert json.loads((gem / "config" / "plugins.json").read_text(encoding="utf-8"))["entries"] == [
        {"path": str(tree.parent), "include_only": ["agy-plugin"]}]
    assert json.loads((gem / "config" / "skills.json").read_text(encoding="utf-8"))["entries"] == [{"path": str(foreign)}]
    text = (gem / "GEMINI.md").read_text(encoding="utf-8")
    assert "mine" in text and _fwd(stale) not in text and _fwd(tmp_path / "dest") in text
    snap = {p: p.read_bytes() for p in (gem / "config" / "plugins.json", gem / "config" / "skills.json", gem / "GEMINI.md")}
    pins.append(__file__)
    rc, out = run()
    assert rc == 0 and len(pins) == 3
    assert {p: p.read_bytes() for p in snap} == snap


def test_agy_allow_rule_refuses_a_non_list_allow_without_writing(monkeypatch, tmp_path):
    _, agy, _ = _tui_home(monkeypatch, tmp_path)
    agy.parent.mkdir(parents=True)
    agy.write_text('{"permissions": {"allow": "x"}}', encoding="utf-8")
    rc, out = _tui_main(tmp_path, "--install", hosts="agy")
    assert "WARN: agy allow rule not installed" in out
    assert json.loads(agy.read_text(encoding="utf-8"))["permissions"] == {"allow": "x"}


@pytest.mark.parametrize("alias,host", [("mac-mini", "mac-mini.local"), ("me@mac-mini", "mac-mini.local"),
                                        ("box.example.org", "box.example.org")])
def test_ssh_config_block_names_the_peer_by_hostname_never_an_ip(alias, host):
    block = ui.render_ssh_config_block(alias, Path("/k/key"))
    assert f"    HostName {host}\n" in block
    assert "    AddressFamily inet\n" in block
    assert "<address" not in block
    assert f"Host {alias}\n" in block


def test_control_line_names_the_control_script_and_comment():
    line = ui.control_authorized_keys_line("KB", ["10.0.0.0/8", "fd00::/8"])
    assert line == 'from="10.0.0.0/8,fd00::/8" ssh-ed25519 KB unimatrix-control'
    assert "command=" not in line and "restrict" not in line
    with pytest.raises(TypeError):
        ui.authorized_keys_line("/d", "/p", control=True)


def test_default_install_prints_a_control_key_line_after_the_relay_and_file_lines(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    rc, out = _run(["--install"], "2.1.316", dest, tmp_path / "gemini" / "hooks.json")
    assert rc == 0
    lines = [l for l in out.splitlines() if "restrict,command=" in l]
    assert len(lines) == 2 and "unimatrix-relay.py" in lines[0] and "unimatrix-file-relay.py" in lines[1]
    control = next(l for l in out.splitlines() if l.endswith(" unimatrix-control"))
    assert 'from="<from-cidrs>" ssh-ed25519 <key-body> unimatrix-control' in control
    assert "command=" not in control and "restrict" not in control
    assert {"unimatrix-control.py", "headless-em-launch.py"} <= {p.name for p in dest.iterdir()}


def test_install_vendors_session_detach_beside_the_launch_chain(monkeypatch, tmp_path):
    src = _stub_src(monkeypatch, tmp_path)
    (src / "lib").mkdir()
    (src / "lib" / "session_detach.py").write_text("# stub\n", encoding="utf-8")
    dest = tmp_path / "home" / "unimatrix"
    rc, _ = _run(["--install"], "2.1.316", dest, tmp_path / "gemini" / "hooks.json")
    assert rc == 0 and (dest / "lib" / "session_detach.py").is_file()


def test_membership_without_this_box_or_with_empty_cidrs_is_no_pin(monkeypatch, tmp_path):
    _pair_home(monkeypatch, tmp_path)
    membership = ui._sibling("unimatrix-membership.py")
    monkeypatch.setattr(ui._sibling("unimatrix-peer-contract.py"), "local_box", lambda: "me")
    for members in ([{"box": "other", "from_cidrs": ["1.1.1.0/24"]}], [{"box": "me", "from_cidrs": []}]):
        monkeypatch.setattr(membership, "verified_members", lambda home, run=None, m=members: m)
        with pytest.raises(ValueError, match="--from-cidr"):
            ui.control_from_cidrs(None)


_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIabcdefgh unimatrix"


def _install_with_keys(monkeypatch, tmp_path, text):
    _stub_src(monkeypatch, tmp_path)
    keys = tmp_path / "ssh" / "authorized_keys"
    keys.parent.mkdir()
    keys.write_bytes(text.encode("utf-8"))
    keys.chmod(0o640)
    buf = io.StringIO()
    rc = ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "home" / "unimatrix", out=buf,
                 hooks_path=tmp_path / "gemini" / "hooks.json", authorized_keys=keys)
    return rc, buf.getvalue(), keys


def test_install_rewrites_a_stale_forced_interpreter_and_only_that(monkeypatch, tmp_path):
    new = ui.forced_command_interpreter()
    stale = tmp_path / "stale" / "python3"
    other = f'restrict,command="{stale} /d/unimatrix-file-relay.py --peer b" {_KEY}'
    commented = f'# restrict,command="{stale} /d/unimatrix-relay.py" {_KEY}'
    bare = f'restrict,command="python3 /d/unimatrix-relay.py" {_KEY}'
    unrelated = "ssh-rsa AAAAB3 me@box"
    text = "\n".join([f'restrict,command="{stale} /d/unimatrix-relay.py --x" {_KEY}', other, commented, bare, unrelated]) + "\r\n"
    rc, out, keys = _install_with_keys(monkeypatch, tmp_path, text)
    assert rc == 0 and f"rewritten to {new}" in out
    assert keys.read_bytes().decode() == text.replace(str(stale), new, 1)
    if os.name == "posix":
        assert keys.stat().st_mode & 0o777 == 0o640


def test_install_leaves_an_already_correct_forced_interpreter_untouched(monkeypatch, tmp_path):
    text = f'restrict,command="{ui.forced_command_interpreter()} /d/unimatrix-relay.py" {_KEY}\n'
    rc, out, keys = _install_with_keys(monkeypatch, tmp_path, text)
    assert rc == 0 and "rewritten" not in out and keys.read_text(encoding="utf-8") == text


def test_rewrite_handles_a_windows_shaped_quoted_interpreter_and_a_spaced_target(tmp_path):
    keys = tmp_path / "authorized_keys"
    keys.write_text(f'restrict,command="\\"C:\\Old Py\\python.exe\\" \\"C:\\u\\unimatrix-relay.py\\"" {_KEY}\n', encoding="utf-8")  # abs-path-ok: synthetic Windows line, never opened
    assert ui.rewrite_forced_interpreters(keys, "D:/new py/python.exe") == 1
    assert keys.read_text(encoding="utf-8") == (  # abs-path-ok: synthetic Windows line, never opened
        f'restrict,command="\\"D:/new py/python.exe\\" \\"C:\\u\\unimatrix-relay.py\\"" {_KEY}\n')
    assert ui.rewrite_forced_interpreters(keys, "D:/new py/python.exe") == 0
    assert ui.rewrite_forced_interpreters(tmp_path / "absent", "/x/python3") == 0  # abs-path-ok: synthetic, never opened


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_rewrite_keeps_a_symlinked_authorized_keys_a_symlink(tmp_path):
    real = tmp_path / "real_keys"
    real.write_text(f'restrict,command="{tmp_path}/old/python3 /d/unimatrix-relay.py" {_KEY}\n', encoding="utf-8")
    link = tmp_path / "authorized_keys"
    link.symlink_to(real)
    assert ui.rewrite_forced_interpreters(link, "/x/python3") == 1  # abs-path-ok: synthetic interpreter, never opened
    assert link.is_symlink() and "/x/python3" in real.read_text(encoding="utf-8")  # abs-path-ok: synthetic, never opened


def test_every_lib_module_an_installed_script_loads_by_path_is_vendored():
    # A lib/ module missing from VENDORED_LIB installs fine and dies at first use on the far box
    # (r25.14: unimatrix-mirror-all.py's pair contract, the Mini inbox supervisor never started).
    import re
    pat = re.compile(r'"lib"\s*/\s*"([A-Za-z0-9_]+\.py)"')
    installed = set(ui.VENDORED_SCRIPTS) | set(ui.script_closure(ui._BIN_DIR)) | set(ui.OPTIONAL_SCRIPTS)
    loaded = {}
    for name in sorted(installed):
        path = ui._BIN_DIR / name
        if path.is_file():
            for mod in pat.findall(path.read_text(encoding="utf-8")):
                loaded.setdefault(mod, name)
    assert "unimatrix_pair_contract.py" in loaded, "the scan no longer sees the mirror-all load; fix the pattern"
    shipped_apart = {ui.HOST_REGISTRY_REL[-1]}
    missing = {m: s for m, s in loaded.items() if m not in ui.VENDORED_LIB and m not in ui.UNSHIPPED_LIB and m not in shipped_apart}
    assert not missing, f"lib modules loaded by installed scripts but not vendored: {missing}"


def test_install_scripts_ships_the_host_registry_beside_the_scripts(tmp_path):
    ui.install_scripts(ui._BIN_DIR, tmp_path)
    assert (tmp_path / "lib" / ui.HOST_REGISTRY_REL[-1]).is_file()


def test_install_scripts_copies_the_pair_contract(tmp_path):
    ui.install_scripts(ui._BIN_DIR, tmp_path)
    assert (tmp_path / "lib" / "unimatrix_pair_contract.py").is_file()


def _launchctl_recorder(loaded=True, refuse=0, disabled=""):
    """A launchd that holds the agent when `loaded`; the first `refuse` bootstraps fail as during a bootout."""
    calls, held, left = [], [loaded], [refuse]

    def run(*args):
        calls.append(args)
        rc = 0
        if args[0] == "print":
            rc = 0 if held[0] else 113
        elif args[0] == "bootout":
            held[0] = False
        elif args[0] == "bootstrap":
            rc = 5 if left[0] else 0
            left[0] = max(0, left[0] - 1)
            held[0] = held[0] or rc == 0
        return subprocess.CompletedProcess(["launchctl", *args], rc, disabled if args[0] == "print-disabled" else "", "")
    return calls, run


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd only")
def test_updated_plist_reloads_the_loaded_agent(tmp_path):
    # launchd keeps the old ProgramArguments until logout: the Mini's agent ran python3.15 for hours
    # after the plist named pyenv 3.13, and only the stale binary lacked the Local Network grant.
    (tmp_path / f"{ui.LOGIN_AGENT_LABEL}.plist").write_bytes(b"stale")
    calls, run = _launchctl_recorder(loaded=True)
    state, where = ui.register_login_agent(tmp_path, tmp_path, launchctl=run, uid=501)
    assert state == "updated and reloaded"
    assert [c[0] for c in calls] == ["print", "bootout", "bootstrap"]
    assert calls[2] == ("bootstrap", "gui/501", where)


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd only")
@pytest.mark.parametrize("refuse, state", [(3, "updated and reloaded"), (99, "updated, reload FAILED")])
def test_a_bootstrap_refused_during_the_bootout_is_tried_again(tmp_path, monkeypatch, refuse, state):
    monkeypatch.setattr(ui.time, "sleep", lambda s: None)
    (tmp_path / f"{ui.LOGIN_AGENT_LABEL}.plist").write_bytes(b"stale")
    calls, run = _launchctl_recorder(refuse=refuse)
    assert ui.register_login_agent(tmp_path, tmp_path, launchctl=run, uid=501)[0] == state
    assert sum(c[0] == "bootstrap" for c in calls) == min(refuse + 1, ui.BOOTSTRAP_TRIES)


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd only")
def test_an_installed_agent_that_is_not_loaded_is_loaded(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "_unimatrix_off", lambda: False)
    monkeypatch.setattr(ui, "_machine_mutation_refusal", lambda *a: None)

    def ensure(dest=tmp_path, sleep=lambda s: None, **kw):
        calls, run = _launchctl_recorder(**kw)
        return ui.ensure_login_agent_loaded(dest, launchctl=run, uid=501, agent_dir=tmp_path, sleep=sleep), [c[0] for c in calls]

    assert ensure(loaded=False) == (None, [])
    _, run = _launchctl_recorder()
    ui.register_login_agent(tmp_path, tmp_path, launchctl=run, uid=501)
    assert ensure(loaded=True) == ("present", ["print"])
    assert ensure(loaded=False) == ("loaded", ["print", "print-disabled", "bootstrap"])
    assert ensure(loaded=False, refuse=2)[0] == "loaded"
    assert ensure(loaded=False, refuse=99)[0] == "load FAILED"
    assert ensure(loaded=False, disabled=f'"{ui.LOGIN_AGENT_LABEL}" => disabled') == (None, ["print", "print-disabled"])
    assert ensure(dest=tmp_path / "other", loaded=False) == (None, [])
    monkeypatch.setattr(ui, "_machine_mutation_refusal", lambda *a: "refused")
    assert ensure(loaded=False) == (None, ["print", "print-disabled"])
    monkeypatch.setattr(ui, "_unimatrix_off", lambda: True)
    assert ensure(loaded=False) == (None, [])


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd only")
def test_unchanged_or_unloaded_agent_is_not_reloaded(tmp_path):
    calls, run = _launchctl_recorder(loaded=True)
    ui.register_login_agent(tmp_path, tmp_path, launchctl=run, uid=501)
    assert ui.register_login_agent(tmp_path, tmp_path, launchctl=run, uid=501)[0] == "present"
    assert calls == []
    (tmp_path / f"{ui.LOGIN_AGENT_LABEL}.plist").write_bytes(b"stale")
    calls2, run2 = _launchctl_recorder(loaded=False)
    assert ui.register_login_agent(tmp_path, tmp_path, launchctl=run2, uid=501)[0] == "updated"
    assert [c[0] for c in calls2] == ["print"]


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd only")
def test_custom_agent_dir_without_injected_launchctl_never_touches_launchd(tmp_path, monkeypatch):
    (tmp_path / f"{ui.LOGIN_AGENT_LABEL}.plist").write_bytes(b"stale")
    monkeypatch.setattr(ui, "run_launchctl", lambda *a: pytest.fail(f"real launchctl called: {a}"))
    assert ui.register_login_agent(tmp_path, tmp_path)[0] == "updated"


def test_grok_hook_staged_while_only_a_grok_home_exists_and_marker_cleared_once_grok_is_on_path(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "host_present", _REAL_HOST_PRESENT)
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    monkeypatch.delenv("GROK_HOME", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    (home / ".grok").mkdir(exist_ok=True)
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], dest_dir=tmp_path / "d", out=buf) == 0
    assert "grok: CLI not on PATH; staged, deferred until it appears" in buf.getvalue()
    assert "grok hook created" in buf.getvalue() and (home / ".grok" / "hooks" / "coordinator.json").is_file()
    assert "grok" in ui.read_deferred_hosts(tmp_path / "d")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "grok").write_text("#!/bin/sh\n")
    monkeypatch.setenv("PATH", str(bindir))
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], dest_dir=tmp_path / "d", out=buf) == 0
    assert "deferred until it appears" not in buf.getvalue()
    assert ui.read_deferred_hosts(tmp_path / "d") == {} and not ui.deferred_hosts_path(tmp_path / "d").exists()
    assert not (home / ".grok" / "hooks.json").exists()


def test_grok_hooks_path_is_the_grok_loaded_hooks_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "gh"))
    assert ui.grok_hooks_path() == tmp_path / "gh" / "hooks" / "coordinator.json"
    monkeypatch.delenv("GROK_HOME")
    _home(monkeypatch, tmp_path)
    assert ui.grok_hooks_path() == Path.home() / ".grok" / "hooks" / "coordinator.json"


def test_grok_hook_seeded_when_grok_binary_on_path(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "host_present", _REAL_HOST_PRESENT)
    _stub_src(monkeypatch, tmp_path)
    home = _home(monkeypatch, tmp_path)
    monkeypatch.delenv("GROK_HOME", raising=False)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "grok").write_text("#!/bin/sh\n")
    monkeypatch.setenv("PATH", str(bindir))
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], dest_dir=tmp_path / "d", out=buf) == 0
    assert "grok hook created" in buf.getvalue()


def _bare_env(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    for var in ("GROK_HOME", "CODEX_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setattr(ui, "host_present", _REAL_HOST_PRESENT)
    return home


_ALL_HOSTS = ["--install", "--hosts", "codex,agy,grok"]


def test_install_with_every_host_absent_stages_every_host_and_records_the_deferral(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _bare_env(monkeypatch, tmp_path)
    buf = io.StringIO()
    assert ui.main(_ALL_HOSTS, version_text="2.1.316", dest_dir=tmp_path / "d", out=buf) in (0, 7), buf.getvalue()
    text = buf.getvalue()
    for host in ("codex", "agy", "grok"):
        assert text.count(f"{host}: CLI not on PATH; staged, deferred until it appears") == 1
    assert "hook skipped" not in text
    assert (home / ".codex" / "hooks.json").is_file() and (home / ".codex" / "AGENTS.md").is_file()
    assert (home / ".gemini" / "config" / "hooks.json").is_file() and (home / ".gemini" / "GEMINI.md").is_file()
    assert (home / ".grok" / "hooks" / "coordinator.json").is_file()
    assert (home / ".grok" / "rules" / "unimatrix-peer-doctrine.md").is_file()
    assert "codex trust" not in text and "governance verification FAILED" not in text
    marker = ui.read_deferred_hosts(tmp_path / "d")
    assert sorted(marker) == ["agy", "codex", "grok"]
    assert marker["codex"]["actions"] == ["codex-hook-trust"] and marker["agy"]["actions"] == ["agy-plugin-install"]


def test_plain_install_names_no_host_so_stages_nothing_and_writes_no_marker(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _bare_env(monkeypatch, tmp_path)
    buf = io.StringIO()
    ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf)
    assert "deferred until it appears" not in buf.getvalue()
    assert not any((home / name).exists() for name in (".codex", ".gemini", ".grok", ".agents"))
    assert not ui.deferred_hosts_path(tmp_path / "d").exists()


def test_install_with_codex_and_grok_homes_but_not_on_path_stages_them_and_defers(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _bare_env(monkeypatch, tmp_path)
    (home / ".codex").mkdir()
    (home / ".grok").mkdir()
    buf = io.StringIO()
    ui.main(["--install", "--hosts", "codex,grok"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf)
    assert "codex: CLI not on PATH" in buf.getvalue() and "grok: CLI not on PATH" in buf.getvalue()
    assert (home / ".codex" / "hooks.json").is_file() and (home / ".grok" / "hooks" / "coordinator.json").is_file()
    assert sorted(ui.read_deferred_hosts(tmp_path / "d")) == ["codex", "grok"]


def test_install_defers_only_the_absent_host_and_never_runs_codex_trust_for_it(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    home = _bare_env(monkeypatch, tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "codex").write_text("#!/bin/sh\n")
    monkeypatch.setenv("PATH", str(bindir))
    buf = io.StringIO()
    ui.main(_ALL_HOSTS, version_text="2.1.316", dest_dir=tmp_path / "d", out=buf)
    assert (home / ".codex" / "hooks.json").is_file() and (home / ".codex" / "AGENTS.md").is_file()
    assert "codex: CLI not on PATH" not in buf.getvalue()
    assert "agy: CLI not on PATH" in buf.getvalue() and "grok: CLI not on PATH" in buf.getvalue()
    assert sorted(ui.read_deferred_hosts(tmp_path / "d")) == ["agy", "grok"]


def test_absent_codex_never_calls_trust(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _bare_env(monkeypatch, tmp_path)
    calls = []
    ui.main(["--install", "--hosts", "codex"], version_text="2.1.316", dest_dir=tmp_path / "d", out=io.StringIO(),
            codex_trust=lambda hp: calls.append(hp) or (True, "x"))
    assert calls == []


def test_deferred_marker_keeps_other_hosts_and_drops_cleared_ones(tmp_path):
    ui.record_deferred_hosts(tmp_path, ["codex", "agy"])
    ui.record_deferred_hosts(tmp_path, ["grok"], cleared=["codex"])
    assert sorted(ui.read_deferred_hosts(tmp_path)) == ["agy", "grok"]
    ui.record_deferred_hosts(tmp_path, [], cleared=["agy", "grok"])
    assert ui.read_deferred_hosts(tmp_path) == {} and not ui.deferred_hosts_path(tmp_path).exists()


def test_host_names_come_from_the_registry_not_a_literal():
    registry = ui._load_host_registry()
    assert ui.HOST_NAMES == registry.ids() == ("claude", "codex", "agy", "grok", "mistral", "muse")


@pytest.mark.parametrize("source", ["engine-tree", "bin-lib"])
def test_install_scripts_ships_the_host_registry_and_the_installed_copy_loads_it(tmp_path, source):
    src = tmp_path / "src" / "coordinator" / "bin"
    src.mkdir(parents=True)
    _write_stubs(src)
    shutil.copy2(_SRC, src / "unimatrix-install.py")
    if source == "engine-tree":
        _ship_registry(tmp_path / "src")
    else:
        (src / "lib").mkdir()
        shutil.copy2(_registry_file(), src / "lib" / ui.HOST_REGISTRY_REL[-1])
    dest = tmp_path / "dest"
    ui.install_scripts(src, dest)
    assert (dest / "lib" / "host_registry.py").is_file()
    spec = importlib.util.spec_from_file_location("installed_ui_probe", dest / "unimatrix-install.py")
    installed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installed)  # import (--help) needs no registry
    assert installed.HOST_NAMES == ui.HOST_NAMES


def _missing_vendored(bin_dir):
    wanted = list(ui.VENDORED_SCRIPTS) + sorted(ui.script_closure(bin_dir) - set(ui.VENDORED_SCRIPTS))
    return [n for n in wanted if not (Path(bin_dir) / n).is_file()]


def test_every_vendored_script_is_a_file_in_the_bin_dir_under_test():
    missing = _missing_vendored(ui._BIN_DIR)
    assert not missing, f"vendored scripts absent from {ui._BIN_DIR}: {', '.join(missing)}"


def test_the_vendored_mirror_check_names_the_script_a_bin_dir_lacks(tmp_path):
    _write_stubs(tmp_path)
    assert _missing_vendored(tmp_path) == []
    (tmp_path / ui.VENDORED_SCRIPTS[-1]).unlink()
    assert _missing_vendored(tmp_path) == [ui.VENDORED_SCRIPTS[-1]]


def test_missing_host_registry_is_a_typed_refusal_at_use_not_at_import(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "_BIN_DIR", tmp_path / "bin")
    monkeypatch.setattr(ui, "HOST_REGISTRY_REL", ("nowhere", "host_registry.py"))
    with pytest.raises(ui.HostRegistryUnavailable, match="host_registry.py not found"):
        ui._load_host_registry()
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "codex"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf) == 2
    assert "REFUSE: --hosts cannot be checked" in buf.getvalue()


def test_doctrine_slots_load_from_the_importable_engine_when_no_tree_carries_them(tmp_path, monkeypatch, _engine):
    monkeypatch.setattr(ui, "_DOCTRINE_SLOTS_MODULE", None)
    monkeypatch.setattr(ui, "_BIN_DIR", tmp_path / "plugin" / "coordinator" / "bin")
    assert callable(ui._doctrine_slots().apply_slots)


def test_doctrine_slots_found_nowhere_name_the_paths_tried(tmp_path, monkeypatch, _engine):
    monkeypatch.setattr(ui, "_DOCTRINE_SLOTS_MODULE", None)
    monkeypatch.setattr(ui, "_BIN_DIR", tmp_path / "plugin" / "coordinator" / "bin")
    monkeypatch.setattr(ui, "_importable_doctrine_slots", lambda: None)
    with pytest.raises(OSError, match="looked in .*engine.*plugin"):
        ui._doctrine_slots()


def test_host_registry_resolves_from_the_engine_root_when_no_source_tree_is_beside_the_installer(tmp_path, monkeypatch, _engine):
    carried = tmp_path / "carried" / "a" / "b" / "bin"
    lib = carried / "lib"
    lib.mkdir(parents=True)
    for name in ui.VENDORED_LIB:
        src = Path(ui._BIN_DIR) / "lib" / name
        if src.is_file():
            shutil.copy2(src, lib / name)
    monkeypatch.setattr(ui, "_BIN_DIR", carried)
    registry = ui._load_host_registry()
    assert Path(registry.__file__) == _engine.joinpath(*ui.HOST_REGISTRY_REL)
    real = Path.home() / ".codex"
    watched = ("hooks.json", "AGENTS.md", "rules/unimatrix.rules")
    before = {name: (real / name).read_bytes() if (real / name).is_file() else None for name in watched}
    home = _bare_env(monkeypatch, tmp_path)
    buf = io.StringIO()
    ui.main(["--install", "--hosts", "codex"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf)
    assert "REFUSE: --hosts cannot be checked" not in buf.getvalue()
    after = {name: (real / name).read_bytes() if (real / name).is_file() else None for name in watched}
    assert after == before
    staged = (home / ".codex" / "hooks.json").read_text(encoding="utf-8")
    staged = staged.replace("\\\\", "/").replace("\\", "/")
    assert (tmp_path / "d").as_posix() in staged and real.as_posix() not in staged


def test_host_present_reads_path_and_home(monkeypatch, tmp_path):
    _bare_env(monkeypatch, tmp_path)
    assert not any(ui.host_present(h) for h in ("codex", "agy", "grok"))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "agy.exe").write_text("x")
    monkeypatch.setenv("PATH", str(bindir))
    assert ui.host_present("agy") and not ui.host_present("codex")
    (Path.home() / ".codex").mkdir()
    (Path.home() / ".grok").mkdir()
    assert not ui.host_present("codex") and not ui.host_present("grok")
    (bindir / "codex.exe").write_text("x")
    (bindir / "grok.cmd").write_text("x")
    assert ui.host_present("codex") and ui.host_present("grok")


@pytest.mark.parametrize("host", ["mistral", "muse"])
def test_host_present_reads_the_registry_binaries_and_fails_open_when_it_is_unreadable(monkeypatch, tmp_path, host):
    _bare_env(monkeypatch, tmp_path)
    assert ui.host_present(host) is False
    spec = ui._load_host_registry().spec(host)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / spec.binaries[0]).write_text("x")
    monkeypatch.setenv("PATH", str(bindir))
    assert ui.host_present(host) is True

    def unreadable():
        raise ui.HostRegistryUnavailable("unreadable")

    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(ui, "_load_host_registry", unreadable)
    assert ui.host_present(host) is True


def _env_with_pwsh_dirs(tmp_path, *dirs):
    for d in dirs:
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
        (tmp_path / d / "pwsh.exe").write_text("x")
    return {"PATH": os.pathsep.join(str(tmp_path / d) for d in dirs)}


def test_pwsh_alias_remedy_fires_only_for_a_windowsapps_first_pwsh(tmp_path):
    env = _env_with_pwsh_dirs(tmp_path, "Microsoft/WindowsApps", "Other")
    text = _REAL_PWSH_ALIAS_REMEDY(env, "win32")
    assert "Store/MSIX" in text and "--installer-type wix" in text
    assert _REAL_PWSH_ALIAS_REMEDY(_env_with_pwsh_dirs(tmp_path, "Other", "Microsoft/WindowsApps"), "win32") is None
    assert _REAL_PWSH_ALIAS_REMEDY(env, "linux") is None
    assert _REAL_PWSH_ALIAS_REMEDY({"PATH": str(tmp_path / "none")}, "win32") is None


def test_install_prints_the_pwsh_alias_remedy(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    monkeypatch.setattr(ui, "pwsh_alias_remedy", lambda *a, **k: "pwsh resolves first to the Store/MSIX alias X; remedy: R")
    buf = io.StringIO()
    ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "d", out=buf, hooks_path=tmp_path / "h.json")
    assert "WARN: pwsh resolves first to the Store/MSIX alias X; remedy: R" in buf.getvalue()


def test_powershell_host_prefers_msi_then_nonstore_pwsh_then_5_1_and_never_msix(tmp_path):
    pf, root = tmp_path / "pf", tmp_path / "win"
    ps51 = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    ps51.parent.mkdir(parents=True)
    ps51.write_text("x")
    env = {"ProgramFiles": str(pf), "SystemRoot": str(root), **_env_with_pwsh_dirs(tmp_path, "Microsoft/WindowsApps")}
    assert _REAL_POWERSHELL_HOST(env, "win32") == str(ps51)
    (pf / "PowerShell" / "7").mkdir(parents=True)
    (pf / "PowerShell" / "7" / "pwsh.exe").write_text("x")
    assert _REAL_POWERSHELL_HOST(env, "win32") == str(pf / "PowerShell" / "7" / "pwsh.exe")
    assert _REAL_POWERSHELL_HOST(env, "linux") is None


_SSH_OK = {"installed": True, "running": True, "automatic": True, "firewall22": True, "keys_exists": True,
           "keys_protected": True, "keys_sids": ["S-1-5-18", "S-1-5-32-544"]}


def test_openssh_problems_names_each_missing_requirement():
    assert ui.openssh_problems(_SSH_OK) == []
    names = [n for n, _ in ui.openssh_problems({})]
    assert names == ["openssh-server-installed", "openssh-sshd-running", "openssh-sshd-automatic",
                     "openssh-firewall-22", "openssh-admin-keys-acl"]
    wide = dict(_SSH_OK, keys_sids=["S-1-5-18", "S-1-5-32-544", "S-1-5-32-545"])
    assert [n for n, _ in ui.openssh_problems(wide)] == ["openssh-admin-keys-acl"]
    assert [n for n, _ in ui.openssh_problems(dict(_SSH_OK, keys_protected=False))] == ["openssh-admin-keys-acl"]


def test_agy_matcher_covers_every_adapter_edit_tool():
    """An agy edit tool the engine guards but the matcher omits never reaches the guard."""
    # Trap: DoE byte-resyncs coordinator/bin without coordinator_core, so the engine import may be absent.
    agy_adapter = pytest.importorskip("coordinator_core.host_hooks.agy_adapter")
    names = ui.AGY_TOOL_MATCHER.split("|")
    assert "run_command" in names
    assert set(agy_adapter._EDIT_TOOLS) <= set(names)


def test_matchers_fire_on_every_host_native_subagent_spawn():
    """A host PreToolUse hook that does not match its spawn tool never routes the spawn through the engine steer."""
    assert "invoke_subagent" in ui.AGY_TOOL_MATCHER.split("|")
    assert {"spawn_agent", "subagent"} <= set(ui.MUSE_TOOL_MATCHER.split("|"))
    assert {"send_session_message", "list_peer_sessions"} <= set(ui.MUSE_TOOL_MATCHER.split("|"))
    assert "spawn_subagent" in ui.GROK_TOOL_MATCHER.split("|")
    import re

    assert re.search(ui.VIBE_TOOL_MATCHER[len("re:"):], "agents.spawn")
    assert not re.fullmatch(ui.VIBE_TOOL_MATCHER[len("re:"):], "agentsXspawn")


def test_the_vibe_guard_row_round_trips_a_backslash_in_its_matcher(tmp_path):
    text = ui._vibe_generated_hooks(tmp_path)
    assert tomllib.loads(text)["hooks"][-1]["match"] == ui.VIBE_TOOL_MATCHER


def test_install_widens_an_older_run_command_only_entry(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "home" / "unimatrix"
    hp = tmp_path / "hooks.json"
    narrow = ui.agy_hook_entry(dest)
    narrow["PreToolUse"][0]["matcher"] = "run_command"
    hp.write_text(json.dumps({ui.AGY_HOOK_KEY: narrow}), encoding="utf-8")
    rc, out = _run(["--install"], "2.1.316", dest, hp)
    assert rc == 0 and "updated" in out
    entry = json.loads(hp.read_text(encoding="utf-8"))[ui.AGY_HOOK_KEY]["PreToolUse"][0]
    assert entry["matcher"] == ui.AGY_TOOL_MATCHER


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits only")


@posix_only
def test_install_scripts_dest_is_0755_under_umask_077(monkeypatch, tmp_path):
    src = _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "newhome" / "unimatrix"
    old = os.umask(0o077)
    try:
        ui.install_scripts(src, dest)
    finally:
        os.umask(old)
    assert oct(dest.stat().st_mode & 0o777) == "0o755"
    assert oct(dest.parent.stat().st_mode & 0o777) == "0o755"


@posix_only
def test_install_scripts_leaves_an_existing_dest_mode_alone(monkeypatch, tmp_path):
    src = _stub_src(monkeypatch, tmp_path)
    dest = tmp_path / "unimatrix"
    dest.mkdir()
    dest.chmod(0o700)
    ui.install_scripts(src, dest)
    assert oct(dest.stat().st_mode & 0o777) == "0o700"


@posix_only
def test_preflight_prints_chmod_remedy_for_untraversable_path_dir(monkeypatch, tmp_path):
    shut = tmp_path / "shutbin"
    shut.mkdir()
    shut.chmod(0o700)
    ok = tmp_path / "openbin"
    ok.mkdir()
    real_access = os.access
    monkeypatch.setattr(os, "access", lambda p, m, **k: False if str(p) == str(shut) else real_access(p, m, **k))
    monkeypatch.setenv("PATH", os.pathsep.join([str(shut), str(ok), str(tmp_path / "absent")]))
    rc, out = _run([], "2.1.316")
    assert rc == 0
    assert f"sudo chmod 755 {shut}" in out
    assert str(ok) not in out and str(tmp_path / "absent") not in out


@posix_only
def test_traversable_path_dirs_report_nothing(monkeypatch, tmp_path):
    assert ui.untraversable_path_dirs(str(tmp_path)) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows branch")
def test_preflight_is_a_noop_on_windows(tmp_path):
    assert ui.untraversable_path_dirs(str(tmp_path)) == []


def _grok_world(tmp_path, monkeypatch, system_writable):
    home = tmp_path / "fakehome"
    home.mkdir()
    brew = tmp_path / "brew"
    brew.mkdir()
    (brew / "grok").write_text("#!/bin/sh\n", encoding="utf-8")
    (brew / "grok").chmod(0o755)
    system = tmp_path / "usrlocalbin"
    system.mkdir()
    real_access = os.access
    monkeypatch.setattr(os, "access", lambda p, m, **k: system_writable if str(p) == str(system) else real_access(p, m, **k))
    monkeypatch.setattr(ui, "GROK_BIN_HINTS", ())
    return home, brew, system


@posix_only
def test_grok_linked_into_local_bin_when_system_bin_unwritable(monkeypatch, tmp_path):
    home, brew, system = _grok_world(tmp_path, monkeypatch, system_writable=False)
    assert _REAL_LINK_GROK(home, str(brew), system) == "linked"
    link = home / ".local" / "bin" / "grok"
    assert link.is_symlink() and link.resolve() == (brew / "grok").resolve()
    assert oct((home / ".local" / "bin").stat().st_mode & 0o777) == "0o755"
    assert _REAL_LINK_GROK(home, str(brew), system) == "present"


@posix_only
def test_grok_not_linked_when_system_bin_writable(monkeypatch, tmp_path):
    home, brew, system = _grok_world(tmp_path, monkeypatch, system_writable=True)
    assert _REAL_LINK_GROK(home, str(brew), system) == "skipped"
    assert not (home / ".local").exists()


@posix_only
def test_grok_link_absent_without_installed_grok_and_never_clobbers(monkeypatch, tmp_path):
    home, brew, system = _grok_world(tmp_path, monkeypatch, system_writable=False)
    assert _REAL_LINK_GROK(home, str(tmp_path / "empty"), system) == "absent"
    own = home / ".local" / "bin"
    own.mkdir(parents=True)
    (own / "grok").write_text("mine", encoding="utf-8")
    assert _REAL_LINK_GROK(home, str(brew), system) == "present"
    assert (own / "grok").read_text(encoding="utf-8") == "mine"


@posix_only
def test_grok_link_never_spawns_sudo(monkeypatch, tmp_path):
    home, brew, system = _grok_world(tmp_path, monkeypatch, system_writable=False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("subprocess spawned"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("subprocess spawned"))
    assert _REAL_LINK_GROK(home, str(brew), system) == "linked"


@posix_only
def test_install_default_run_links_grok(monkeypatch, tmp_path):
    home, brew, system = _grok_world(tmp_path, monkeypatch, system_writable=False)
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    monkeypatch.delenv("GROK_HOME", raising=False)
    monkeypatch.setattr(ui, "link_grok_local_bin", lambda: _REAL_LINK_GROK(home, str(brew), system))
    rc, out = _run(["--install"], "2.1.316", tmp_path / "dest")
    assert rc == 0
    assert "grok ~/.local/bin link linked" in out
    assert (home / ".local" / "bin" / "grok").is_symlink()


_OLD = (3, 9, 6)  # a fake pre-3.11 sys.version_info for the gate


def test_gate_is_a_noop_on_a_modern_interpreter():
    seen = []
    ui.ensure_modern_python(version_info=(3, 11, 0), env={}, reexec=lambda *a: seen.append(a))
    ui.ensure_modern_python(env={}, reexec=lambda *a: seen.append(a))
    assert seen == []


def test_gate_reexecs_homebrew_with_same_argv_on_darwin(monkeypatch, tmp_path):
    brew = tmp_path / "brew-python3"
    brew.write_text("#!/bin/sh\n", encoding="utf-8")
    brew.chmod(0o755)
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(tmp_path / "absent"), str(brew)))
    seen, env = [], {}
    ui.ensure_modern_python(version_info=_OLD, platform="darwin", env=env, pin=lambda: None,
                            probe=lambda exe: True, reexec=lambda exe, argv: seen.append((exe, argv)),
                            argv=["x.py", "--install"])
    assert seen == [(str(brew), ["x.py", "--install"])]
    assert env[ui._REEXEC_ENV] == "1"


def test_gate_prefers_a_qualifying_pin_over_homebrew(monkeypatch, tmp_path):
    brew = tmp_path / "brew-python3"
    brew.write_text("#!/bin/sh\n", encoding="utf-8")
    brew.chmod(0o755)
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(brew),))
    seen = []
    ui.ensure_modern_python(version_info=_OLD, platform="darwin", env={}, pin=lambda: "/pinned/python3",
                            probe=lambda exe: True, reexec=lambda exe, argv: seen.append(exe), argv=["x.py"])
    assert seen == ["/pinned/python3"]


def test_gate_skips_a_too_old_pin_for_a_qualifying_homebrew(monkeypatch, tmp_path):
    brew = tmp_path / "brew-python3"
    brew.write_text("#!/bin/sh\n", encoding="utf-8")
    brew.chmod(0o755)
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(brew),))
    seen = []
    ui.ensure_modern_python(version_info=_OLD, platform="darwin", env={}, pin=lambda: "/pinned/old",
                            probe=lambda exe: exe != "/pinned/old", reexec=lambda exe, argv: seen.append(exe),
                            argv=["x.py"])
    assert seen == [str(brew)]


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_gate_probes_homebrew_only_on_darwin(monkeypatch, tmp_path, platform):
    brew = tmp_path / "brew-python3"
    brew.write_text("#!/bin/sh\n", encoding="utf-8")
    brew.chmod(0o755)
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(brew),))
    seen = []
    with pytest.raises(SystemExit) as exc:
        ui.ensure_modern_python(version_info=_OLD, platform=platform, env={}, pin=lambda: None,
                                probe=lambda exe: True, reexec=lambda exe, argv: seen.append(exe), argv=["x.py"])
    assert seen == []
    assert "3.11" in str(exc.value.code)


def test_gate_exits_naming_the_version_when_no_candidate_qualifies(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(tmp_path / "absent"),))
    seen = []
    with pytest.raises(SystemExit) as exc:
        ui.ensure_modern_python(version_info=_OLD, platform="darwin", env={}, pin=lambda: "/pinned/old",
                                probe=lambda exe: False, reexec=lambda exe, argv: seen.append(exe), argv=["x.py"])
    msg = str(exc.value.code)
    assert seen == []
    assert "Python 3.11" in msg and "3.9.6" in msg and "tomllib" not in msg


def test_gate_refuses_a_second_reexec(monkeypatch, tmp_path):
    brew = tmp_path / "brew-python3"
    brew.write_text("#!/bin/sh\n", encoding="utf-8")
    brew.chmod(0o755)
    monkeypatch.setattr(ui, "HOMEBREW_PYTHONS", (str(brew),))
    seen = []
    with pytest.raises(SystemExit) as exc:
        ui.ensure_modern_python(version_info=_OLD, platform="darwin", env={ui._REEXEC_ENV: "1"}, pin=lambda: None,
                                probe=lambda exe: True, reexec=lambda exe, argv: seen.append(exe), argv=["x.py"])
    assert seen == []
    assert "3.11" in str(exc.value.code)


@pytest.mark.parametrize("has_stdout", [True, False])
def test_reexec_on_windows_hands_the_child_both_streams_and_relays_its_exit_code(monkeypatch, has_stdout):
    stdout = types.SimpleNamespace(fileno=lambda: 11) if has_stdout else None
    stderr = types.SimpleNamespace(fileno=lambda: 12)
    monkeypatch.setattr(ui, "sys", types.SimpleNamespace(platform="win32", stdout=stdout, stderr=stderr))
    seen = []
    monkeypatch.setattr(ui.subprocess, "call", lambda argv, **kw: seen.append((argv, kw)) or 7)
    with pytest.raises(SystemExit) as exc:
        ui._reexec("py", ["x.py", "--install"])
    assert exc.value.code == 7
    [(argv, kw)] = seen
    assert argv == ["py", "x.py", "--install"]
    assert kw["stdout"] == (11 if has_stdout else subprocess.DEVNULL)
    assert kw["stderr"] == 12


def test_gate_probe_accepts_this_interpreter_and_rejects_a_missing_one(tmp_path):
    assert ui._runs_modern(sys.executable) is True
    assert ui._runs_modern(str(tmp_path / "absent")) is False


def test_gate_runs_before_the_tomllib_import():
    src = _SRC.read_text(encoding="utf-8")
    assert src.index("\nensure_modern_python()\n") < src.index("\nimport tomllib\n")


def test_grok_present_survives_an_unreadable_path_entry(tmp_path, monkeypatch):
    """An EACCES PATH directory (the Mini's /usr/local/bin/grok) must read absent, never abort the install."""
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    monkeypatch.setenv("PATH", str(locked))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "no-grok-home"))
    try:
        assert ui.grok_present() is False
    finally:
        locked.chmod(0o755)


_REAL_NAMES = json.loads((Path(__file__).parent / "fixtures" / "host-real-tool-names.json").read_text(encoding="utf-8"))


def _written_matcher(host, tmp_path):
    """The matcher the installer writes for `host`, read from the entry it builds (grok: the file seed_grok_hook writes)."""
    if host == "grok":
        ghp = tmp_path / "hooks" / "coordinator.json"
        ui.seed_grok_hook(ghp, tmp_path)
        groups = json.loads(ghp.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
        return next(g["matcher"] for g in groups if any(ui.GUARD_SCRIPT in h["command"] for h in g["hooks"]))
    if host == "agy":
        return ui.agy_hook_entry(tmp_path)["PreToolUse"][0]["matcher"]
    return ui.codex_hook_events(tmp_path)["PreToolUse"]["matcher"]


@pytest.mark.parametrize("host", ["grok", "agy", "codex"])
def test_real_tool_fixture_entries_each_name_a_source_and_cover_shell_edit_and_write(host):
    entries = _REAL_NAMES[host]
    assert all(e["name"] and e["source"].strip() and e["version"].strip() for e in entries)
    assert {e["kind"] for e in entries} <= {"shell", "edit", "write"}
    assert {"shell", "edit"} <= {e["kind"] for e in entries}


@pytest.mark.parametrize("host", ["grok", "agy", "codex"])
def test_real_tool_names_are_selected_by_the_written_matcher(host, tmp_path):
    matcher = _written_matcher(host, tmp_path)
    missing = [e["name"] for e in _REAL_NAMES[host] if not re.fullmatch(matcher, e["name"])]
    assert not missing, f"{host} matcher {matcher!r} does not select real tool names {missing}"


def test_codex_tool_matchers_skip_read_and_plan_tools(tmp_path):
    events = ui.codex_hook_events(tmp_path)
    pre, post = events["PreToolUse"]["matcher"], events["PostToolUse"]["matcher"]
    for name in ("update_plan", "view_image", "write_stdin", "mcp__project-rag__project_symbol"):
        assert not re.fullmatch(pre, name), name
    for name in ("exec_command", "apply_patch", "shell", "Bash", "update_plan", "close_agent",
                 "mcp__project-rag__project_symbol"):
        assert re.fullmatch(post, name), name
    handler = events["PostToolUse"]["hooks"][0]
    assert handler == ui._codex_mcp_handler("PostToolUse", 3)
    assert "command" not in handler


def test_real_tool_grok_matcher_is_not_a_wildcard(tmp_path):
    matcher = _written_matcher("grok", tmp_path)
    assert not re.fullmatch(matcher, "web_search") and not re.fullmatch(matcher, "grep")


def _plain_main(tmp_path, argv, **kw):
    hooks = tmp_path / "g" / "hooks.json"
    buf = io.StringIO()
    rc = _REAL_MAIN(argv, version_text="2.1.316", dest_dir=tmp_path / "d", out=buf, hooks_path=hooks, **kw)
    return rc, buf.getvalue(), hooks.parent


def _host_files(gdir):
    return sorted(p.name for p in gdir.iterdir()) if gdir.exists() else []


def test_plain_install_seeds_only_the_relay(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    rc, out, gdir = _plain_main(tmp_path, ["--install"], sac_blocked=lambda: False)
    assert rc == 0 and f"installed {len(ui.VENDORED_SCRIPTS)} scripts" in out
    assert _host_files(gdir) == []
    assert not (tmp_path / "home" / ".codex").exists() and not (tmp_path / "home" / ".gemini").exists()
    assert "login agent" not in out.replace("legacy login agent", "") and "allow rule" not in out
    assert "hook" not in out.lower()


def test_plain_install_registers_no_login_agent_and_autolink_flag_does(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    rc, out, gdir = _plain_main(tmp_path, ["--install"])
    assert rc == 0 and not (gdir / "login-agent").exists()
    rc, out, gdir = _plain_main(tmp_path, ["--install", "--autolink"])
    assert rc == 0 and "login agent created" in out and len(list((gdir / "login-agent").iterdir())) == 1


def test_plain_install_hosts_opt_in_seeds_named_hosts_and_never_grok_unnamed(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    rc, out, gdir = _plain_main(tmp_path, ["--install", "--hosts", "codex,agy"], sac_blocked=lambda: False)
    assert "codex hook" in out and "agy hook" in out and "agy allow rule" in out
    assert "grok" not in out and not (gdir / "grok-hooks.json").exists() and not (gdir / "grok-config.toml").exists()
    assert (gdir / "codex-hooks.json").exists() and (gdir / "agy-settings.json").exists()
    assert "login agent" not in out
    rc, out, gdir = _plain_main(tmp_path, ["--install", "--hosts", "grok"])
    assert "grok hook" in out and (gdir / "grok-hooks.json").exists()


@pytest.mark.parametrize("sac", [True, False])
def test_plain_install_agy_seeds_bare_and_mcp_rules_under_both_sac_branches(monkeypatch, tmp_path, sac):
    monkeypatch.setattr(ui.sys, "platform", "win32")
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    rc, out, gdir = _plain_main(tmp_path, ["--install", "--hosts", "agy"], sac_blocked=lambda: sac)
    assert "agy allow rule granted" in out and "allow rule skipped" not in out
    allow = json.loads((gdir / "agy-settings.json").read_text(encoding="utf-8"))["permissions"]["allow"]
    for needed in ("mcp(project-rag/*)", "mcp(this-repo/*)", "mcp(reference-library/*)", "command(coordinator-safe-commit *)", "command(coordinator-invoke engine_ask.submit)"):
        assert needed in allow
    assert not any("index-builder" in r for r in allow)
    assert any("unimatrix-send.py" in r for r in allow)
    assert any("coordinator-safe-commit.cmd)" in r for r in allow) is sac
    assert any(re.search(r"coordinator-(invoke|safe-commit)\.exe", r) for r in allow) is not sac
    assert (gdir / ".coordinator-allow-rule-agy.json").exists()


@pytest.mark.parametrize("sac", [True, False])
def test_agy_allow_rules_swap_exe_for_cmd_only_under_sac(monkeypatch, tmp_path, sac):
    monkeypatch.setattr(ui.sys, "platform", "win32")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    rules = ui.agy_absolute_allow_rules(tmp_path / "dest", sac)
    assert any(re.search(r"coordinator-(invoke|safe-commit)\.exe", r) for r in rules) is not sac
    assert any("coordinator-invoke.cmd engine_ask.submit" in r for r in rules) is sac
    assert {*ui.AGY_MCP_ALLOW_RULES, ui.AGY_BARE_SAFE_COMMIT_RULE} <= set(rules)


def test_host_runtime_agy_seeds_allow_rules_under_sac(agy_box):
    root, _ = agy_box
    assert ui.enroll_agy_runtime(root, consent=True) == 0
    allow = json.loads(ui.agy_settings_path().read_text(encoding="utf-8"))["permissions"]["allow"]
    assert "mcp(project-rag/*)" in allow and "command(coordinator-safe-commit *)" in allow


@pytest.mark.parametrize("hosts", ["codex", "agy", "grok", "codex,agy,grok"])
def test_scoped_uninstall_preserves_shared_login_agent(monkeypatch, tmp_path, hosts):
    _home(monkeypatch, tmp_path)
    monkeypatch.setattr(ui, "unregister_login_agent", lambda *_: pytest.fail("removed shared login agent"))
    rc, output, _ = _plain_main(tmp_path, ["--uninstall", "--hosts", hosts])
    assert rc == 0
    assert "login agent" not in output


def test_plain_install_uninstall_without_hosts_still_removes_an_earlier_default_install(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    _home(monkeypatch, tmp_path)
    _plain_main(tmp_path, ["--install", "--hosts", "codex,agy,grok"], sac_blocked=lambda: False)
    gdir = tmp_path / "g"
    assert "PreToolUse" in (gdir / "grok-hooks.json").read_text(encoding="utf-8")
    buf = io.StringIO()
    assert _REAL_MAIN(["--uninstall"], out=buf, hooks_path=gdir / "hooks.json", dest_dir=tmp_path / "d") == 0
    out = buf.getvalue()
    for label in ("grok hook", "agy allow rule", "codex hook", "login agent"):
        assert label in out
    assert "PreToolUse" not in (gdir / "grok-hooks.json").read_text(encoding="utf-8")


def test_plain_install_help_states_the_new_default(capsys):
    with pytest.raises(SystemExit):
        _REAL_MAIN(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "--install seeds only the relay and no host unless named" in text and "--autolink" in text


class _FakeSacKey:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_winreg(value=None, error=None):
    mod = type(sys)("winreg")
    mod.HKEY_LOCAL_MACHINE = object()

    def open_key(*_a):
        if error is not None:
            raise error
        return _FakeSacKey()

    mod.OpenKey = open_key
    mod.QueryValueEx = lambda _k, _n: (value, 4)
    return mod


@pytest.mark.parametrize("value,error,expected", [
    (1, None, True),
    (2, None, True),
    (0, None, False),
    (None, FileNotFoundError(), False),
])
def test_launcher_sac_blocked_reads_the_registry_policy_state(monkeypatch, value, error, expected):
    monkeypatch.setattr(ui.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winreg", _fake_winreg(value, error))
    assert ui.launcher_sac_blocked() is expected


def test_launcher_sac_blocked_is_true_for_the_py_forwarder_route(monkeypatch):
    from coordinator_core.install import door_install
    monkeypatch.setattr(ui.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winreg", _fake_winreg(0))
    monkeypatch.setattr(door_install, "read_forwarder_route", lambda: "py")
    assert ui.launcher_sac_blocked() is True
    monkeypatch.setattr(door_install, "read_forwarder_route", lambda: "exe")
    assert ui.launcher_sac_blocked() is False


def test_launcher_sac_blocked_is_false_off_windows(monkeypatch):
    monkeypatch.setattr(ui.sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "winreg", _fake_winreg(1))
    assert ui.launcher_sac_blocked() is False


def _router_module():
    spec = importlib.util.spec_from_file_location("unimatrix_peer_router_for_digest", _SRC.parent / "unimatrix-peer-router.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_router_code_digest_equals_the_installers_closure_digest_and_tracks_lib(tmp_path):
    router = _router_module()
    (tmp_path / ui.ROUTER_SCRIPT).write_text("# r unimatrix-roster.py\n", encoding="utf-8")
    (tmp_path / "unimatrix-roster.py").write_text("# roster\n", encoding="utf-8")
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "session_detach.py").write_text("# a\n", encoding="utf-8")
    first = ui.router_closure_digest(tmp_path)
    assert router.code_digest(tmp_path) == first
    (tmp_path / "lib" / "session_detach.py").write_text("# b\n", encoding="utf-8")
    assert ui.router_closure_digest(tmp_path) != first
    assert router.code_digest(tmp_path) == ui.router_closure_digest(tmp_path)


def test_router_digest_covers_the_unimatrix_package_in_both_implementations(tmp_path):
    router = _router_module()
    (tmp_path / ui.ROUTER_SCRIPT).write_text("# r\n", encoding="utf-8")
    agy = tmp_path / "_unimatrix" / "adapters" / "agy.py"
    agy.parent.mkdir(parents=True)
    agy.write_text("# a\n", encoding="utf-8")
    first = ui.router_closure_digest(tmp_path)
    assert router.code_digest(tmp_path) == first
    agy.write_text("# b\n", encoding="utf-8")
    second = ui.router_closure_digest(tmp_path)
    assert second != first and router.code_digest(tmp_path) == second
    cache = tmp_path / "_unimatrix" / "__pycache__"
    cache.mkdir()
    (cache / "junk.py").write_text("# c\n", encoding="utf-8")
    assert ui.router_closure_digest(tmp_path) == second and router.code_digest(tmp_path) == second


_REAL_PIN_VALUE = ui._pin_value


def test_forced_command_interpreter_survives_an_unset_settings_home(monkeypatch, tmp_path):
    # A non-login ssh session has no COORDINATOR_SETTINGS_HOME; the roster's strict settings_home() raised.
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setattr(ui.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ui, "_PIN_CACHE", {})
    monkeypatch.setattr(ui, "_pin_value", _REAL_PIN_VALUE)
    assert ui.forced_command_interpreter()
    assert os.environ["COORDINATOR_SETTINGS_HOME"] == str(tmp_path / ".agent-coordinator-settings")


def test_install_repoints_a_checkout_forced_relay_at_the_installed_copy(monkeypatch, tmp_path):
    checkout = f'restrict,command="{ui.forced_command_interpreter()} /Users/x/agent-klabauter/coordinator/bin/unimatrix-relay.py" {_KEY}'
    py = ui.forced_command_interpreter()
    other = f'restrict,command="{py} /d/unimatrix-relay.py" {_KEY}'
    filekey = f'restrict,command="{py} /Users/x/agent-klabauter/coordinator/bin/unimatrix-file-relay.py --peer b" {_KEY}'
    rc, out, keys = _install_with_keys(monkeypatch, tmp_path, "\n".join([checkout, other, filekey]) + "\n")
    installed = str(tmp_path / "home" / "unimatrix" / "unimatrix-relay.py")
    lines = keys.read_text(encoding="utf-8").splitlines()
    assert rc == 0 and "relay path(s) rewritten" in out
    installed_file = str(tmp_path / "home" / "unimatrix" / "unimatrix-file-relay.py")
    assert lines[0].endswith(f'{installed}" {_KEY}') and "agent-klabauter" not in lines[0]
    assert lines[1] == other
    assert lines[2].endswith(f'{installed_file} --peer b" {_KEY}') and "agent-klabauter" not in lines[2]
    assert ui.rewrite_forced_relay_paths(keys, tmp_path / "home" / "unimatrix") == 0


def test_bin_lib_host_registry_fallback_target_is_tracked_and_equals_the_engine_source():
    lib_copy = ui._BIN_DIR / "lib" / ui.HOST_REGISTRY_REL[-1]
    engine_copy = ui._BIN_DIR.parent.parent.joinpath(*ui.HOST_REGISTRY_REL)
    assert lib_copy.is_file(), f"the bin/lib fallback target {lib_copy} is absent from the published layout"
    if engine_copy.is_file():
        assert lib_copy.read_bytes() == engine_copy.read_bytes()


def _tree(*roots):
    return {p: p.read_bytes() for r in roots if r.exists() for p in sorted(r.rglob("*")) if p.is_file()}


def _device_box(monkeypatch, tmp_path, platform="darwin"):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    _stub_src(monkeypatch, tmp_path)
    return _home(monkeypatch, tmp_path)


def _device(tmp_path, *flags, version_text="0.0.1"):
    hooks = tmp_path / "g" / "hooks.json"
    buf = io.StringIO()
    rc = _REAL_MAIN(["--enroll-device", *flags], version_text=version_text, dest_dir=tmp_path / "d", out=buf, hooks_path=hooks)
    return rc, buf.getvalue(), hooks.parent


def test_enroll_device_installs_relay_and_login_agent_skips_the_claude_gate_and_seeds_no_host(monkeypatch, tmp_path):
    home = _device_box(monkeypatch, tmp_path)
    rc, out, gdir = _device(tmp_path)
    assert rc == 0, out
    assert "login agent created" in out and "login agent takes effect at next login" in out
    assert "device enrolment complete" in out
    assert (tmp_path / "d" / ui.AUTOLINK_SCRIPT).is_file()
    assert [p.name for p in (gdir / "login-agent").iterdir()] == [f"{ui.LOGIN_AGENT_LABEL}.plist"]
    assert _host_files(gdir) == ["login-agent"]
    for host_dir in (".codex", ".gemini", ".grok", ".agents"):
        assert not (home / host_dir).exists()
    assert "hook" not in out.lower().replace("hook wiring", "")


def test_enroll_device_rerun_is_idempotent(monkeypatch, tmp_path):
    _device_box(monkeypatch, tmp_path)
    assert _device(tmp_path)[0] == 0
    before = _tree(tmp_path / "d", tmp_path / "g")
    rc, out, _ = _device(tmp_path)
    assert rc == 0 and "login agent present" in out
    assert _tree(tmp_path / "d", tmp_path / "g") == before


@pytest.mark.parametrize("flags", [["--hosts", "codex"], ["--uninstall"], ["--enroll-runtime"], ["--refresh-hooks"]])
def test_enroll_device_refuses_to_combine_and_writes_nothing(monkeypatch, tmp_path, flags):
    _device_box(monkeypatch, tmp_path)
    rc, out, gdir = _device(tmp_path, *flags)
    assert rc == 2 and "REFUSE" in out
    assert not (tmp_path / "d").exists() and not gdir.exists()


def test_enroll_device_check_reports_drift_and_writes_nothing(monkeypatch, tmp_path):
    _device_box(monkeypatch, tmp_path)
    every = ",".join(ui._registered_foreign_hosts())
    rc, out, gdir = _device(tmp_path, "--check", "--skip-hosts", every)
    assert rc == 0 and "scripts=drift" in out and "login agent=absent" in out
    assert not (tmp_path / "d").exists() and not gdir.exists()
    assert _device(tmp_path)[0] == 0
    before = _tree(tmp_path / "d", tmp_path / "g")
    rc, out, _ = _device(tmp_path, "--check", "--skip-hosts", every)
    assert rc == 0 and "scripts=current" in out and "login agent=current" in out
    (tmp_path / "d" / ui.AUTOLINK_SCRIPT).write_text("# edited\n", encoding="utf-8")
    before = _tree(tmp_path / "d", tmp_path / "g")
    rc, out, _ = _device(tmp_path, "--check")
    assert "scripts=drift" in out and _tree(tmp_path / "d", tmp_path / "g") == before


def test_enroll_device_kill_switches_skip_with_rc_zero(monkeypatch, tmp_path):
    _device_box(monkeypatch, tmp_path)
    marker = tmp_path / "settings" / "unimatrix" / "DISABLED"
    marker.parent.mkdir(parents=True)
    marker.write_text("", encoding="utf-8")
    rc, out, gdir = _device(tmp_path)
    assert rc == 0 and "SKIP" in out and not (tmp_path / "d").exists() and not gdir.exists()
    marker.unlink()
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    rc, out, gdir = _device(tmp_path, "--check")
    assert rc == 0 and "SKIP" in out and not (tmp_path / "d").exists() and not gdir.exists()
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    assert _device(tmp_path)[0] == 0


def test_enroll_device_login_agent_not_registered_is_rc7_where_plain_install_stays_rc0(monkeypatch, tmp_path):
    _device_box(monkeypatch, tmp_path)
    monkeypatch.setattr(ui, "register_login_agent", lambda *a, **k: ("skipped", "HKCU Run value write failed: denied"))
    rc, out, _ = _device(tmp_path)
    assert rc == 7 and "WARN: login agent not registered" in out and "INCOMPLETE" in out
    rc, out, _ = _plain_main(tmp_path, ["--install", "--autolink"])
    assert rc == 0 and "WARN: login agent not registered" in out


def test_enroll_device_unsupported_platform_login_agent_is_rc0(monkeypatch, tmp_path):
    _device_box(monkeypatch, tmp_path)
    monkeypatch.setattr(ui, "register_login_agent", lambda *a, **k: ("skipped", f"{ui._NO_LOGIN_AGENT} 'freebsd'"))
    rc, out, _ = _device(tmp_path)
    assert rc == 0 and "WARN: login agent not registered" in out


def test_enroll_device_reload_failure_is_rc7(monkeypatch, tmp_path):
    _device_box(monkeypatch, tmp_path)
    monkeypatch.setattr(ui, "register_login_agent", lambda *a, **k: ("updated, reload FAILED", "x"))
    assert _device(tmp_path)[0] == 7


def test_enroll_device_unresolved_engine_refuses_rc7(monkeypatch, tmp_path):
    _device_box(monkeypatch, tmp_path)
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (None, "unset"))
    for flags in ((), ("--check",)):
        rc, out, _ = _device(tmp_path, *flags)
        assert rc == 7 and "REFUSE: engine root unresolved" in out
    assert not (tmp_path / "d").exists()


@pytest.fixture()
def grok_box(tmp_path, monkeypatch):
    from coordinator_core.install import host_install_grok
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    plugin = tmp_path / "claude-clone"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "coordinator"}', encoding="utf-8")
    _make_source(plugin)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setattr(host_install_grok, "default_checkouts", lambda *a, **k: [tmp_path / "engine"])
    monkeypatch.setattr(ui, "host_present", lambda host: True)
    monkeypatch.setattr(ui, "external_session_capability", lambda root: (True, "ready"))
    monkeypatch.setattr(ui, "install_scripts", lambda *a: [])
    monkeypatch.setattr(ui, "_seed_standing_doctrine", lambda *a: [])
    monkeypatch.setattr(ui, "render_peer_doctrine", lambda *a, **k: f"{ui.DOCTRINE_BEGIN}\npeer doctrine\n{ui.DOCTRINE_END}\n")
    return tmp_path / "engine", tmp_path / "grok"


@pytest.mark.parametrize("consent", [False, None, "true", 1])
def test_grok_enrollment_refuses_without_literal_consent(grok_box, monkeypatch, consent):
    root, home = grok_box
    monkeypatch.setattr(ui, "host_present", lambda *a: pytest.fail("must validate before work"))
    assert ui.enroll_grok_runtime(root, consent=consent) == 2
    assert not home.exists()


@pytest.mark.parametrize("check", [True, False])
def test_grok_enrollment_absent_cli_is_rc7_and_writes_nothing(grok_box, monkeypatch, check):
    root, home = grok_box
    monkeypatch.setattr(ui, "host_present", lambda host: False)
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, check=check, out=out) == 7
    assert "grok CLI absent" in out.getvalue() and not home.exists()


def test_grok_enrollment_seeds_every_surface_and_rerun_is_byte_identical(grok_box):
    root, home = grok_box
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 0, out.getvalue()
    assert "Grok runtime ready" in out.getvalue()
    ((matcher, command),) = _grok_guard_commands(home / "hooks" / "coordinator.json")
    assert "unimatrix-host-guard.py" in command and "--host grok" in _shown(command)
    assert tomllib.loads((home / "config.toml").read_text())["ui"]["status_line"]["type"] == "command"
    assert "peer doctrine" in (home / "rules" / "unimatrix-peer-doctrine.md").read_text()
    assert f"[folders.'{root.resolve()}']" in (home / "trusted_folders.toml").read_text()
    before = _tree(home)
    assert ui.enroll_grok_runtime(root, consent=True) == 0
    assert _tree(home) == before


def test_grok_enrollment_keeps_foreign_hooks_and_config(grok_box):
    root, home = grok_box
    (home / "hooks").mkdir(parents=True)
    foreign = {"matcher": "x", "hooks": [{"type": "command", "command": "theirs"}]}
    (home / "hooks" / "coordinator.json").write_text(json.dumps({"hooks": {"PreToolUse": [foreign]}}), encoding="utf-8")
    (home / "config.toml").write_text('model = "operator-choice"\n', encoding="utf-8")
    assert ui.enroll_grok_runtime(root, consent=True) == 0
    groups = json.loads((home / "hooks" / "coordinator.json").read_text())["hooks"]["PreToolUse"]
    assert groups[0] == foreign and len(groups) == 2
    assert 'model = "operator-choice"' in (home / "config.toml").read_text()


def test_grok_enrollment_check_is_read_only_on_a_bare_and_a_drifted_home(grok_box):
    root, home = grok_box
    assert ui.enroll_grok_runtime(root, check=True) == 0
    assert not home.exists()
    assert ui.enroll_grok_runtime(root, consent=True) == 0
    hooks = home / "hooks" / "coordinator.json"
    hooks.write_text(hooks.read_text().replace("--host", "--hosted"), encoding="utf-8")
    (home / "trusted_folders.toml").write_text("", encoding="utf-8")
    before = _tree(home)
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, check=True, out=out) == 0
    assert "trust=would-write" in out.getvalue() and _tree(home) == before


@pytest.mark.parametrize("bad", ["config.toml", "hooks/coordinator.json", "trusted_folders.toml"])
def test_grok_enrollment_malformed_operator_file_fails_before_any_write(grok_box, bad):
    root, home = grok_box
    (home / "hooks").mkdir(parents=True)
    (home / bad).write_text("{ not valid", encoding="utf-8")
    before = _tree(home)
    assert ui.enroll_grok_runtime(root, consent=True) == 7
    assert _tree(home) == before


def test_grok_enrollment_incomplete_standing_doctrine_is_rc7(grok_box, monkeypatch):
    root, _ = grok_box
    monkeypatch.setattr(ui, "_seed_standing_doctrine", lambda *a: ["host skills"])
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 7
    assert "incomplete: host skills" in out.getvalue()


def test_grok_enrollment_lifecycle_unavailable_is_rc7(grok_box, monkeypatch):
    root, home = grok_box
    monkeypatch.setattr(ui, "external_session_capability", lambda r: (False, "no lifecycle"))
    assert ui.enroll_grok_runtime(root, consent=True) == 7 and not home.exists()


def test_enroll_runtime_dispatches_grok_and_defaults_stay_codex(monkeypatch):
    seen = []
    for host, name in (("codex", "codex"), ("agy", "agy"), ("grok", "grok"), ("muse", "muse"), ("mistral", "vibe")):
        monkeypatch.setattr(ui, f"enroll_{name}_runtime", lambda *a, host=host, **kw: seen.append((host, kw["consent"], kw["check"])) or 0)
    assert ui.main(["--enroll-runtime", "--hosts", "grok", "--check"], out=io.StringIO()) == 0
    assert seen == [("grok", True, True)]
    seen.clear()
    assert ui.main(["--enroll-runtime"], out=io.StringIO()) == 0
    assert seen == [("codex", True, False)]
    seen.clear()
    assert ui.main(["--enroll-runtime", "--hosts", "muse,mistral"], out=io.StringIO()) == 0
    assert seen == [("muse", True, False), ("mistral", True, False)]
    out = io.StringIO()
    assert ui.main(["--enroll-runtime", "--hosts", "claude"], out=out) == 2 and "unsupported host selection" in out.getvalue()


def test_grok_enrollment_reconciles_the_resolved_plugin_and_exits_7_unless_ok(grok_box, native_plugins, monkeypatch):
    from coordinator_core.install import host_install_grok as hig
    root, home = grok_box
    clone = Path(os.environ["CLAUDE_PLUGIN_ROOT"])
    for status, rc in ((hig.PLUGIN_CURRENT, 0), (hig.PLUGIN_REGISTERED, 0), (hig.PLUGIN_FAILED, 7),
                       (hig.PLUGIN_REFUSED, 7), (hig.PLUGIN_UNAVAILABLE, 7), (hig.PLUGIN_WOULD_CHANGE, 7)):
        native_plugins.grok_status = status
        out = io.StringIO()
        assert ui.enroll_grok_runtime(root, consent=True, out=out) == rc, (status, out.getvalue())
        assert native_plugins.grok[-1] == (clone, False)
    explicit = grok_box[0].parent / "named-clone"
    _make_source(explicit)
    native_plugins.grok_status = hig.PLUGIN_CURRENT
    assert ui.enroll_grok_runtime(root, consent=True, plugin_root=explicit) == 0
    assert native_plugins.grok[-1] == (explicit, False)


@pytest.mark.parametrize("exposed", [True, False])
def test_grok_enrollment_prunes_seeded_skills_only_when_the_plugin_exposes_them(grok_box, native_plugins, monkeypatch, exposed):
    root, home = grok_box
    pruned = []
    seed = ui._seed()
    monkeypatch.setattr(seed, "unseed_codex_skills", lambda path: pruned.append(Path(path)) or [])
    monkeypatch.setattr(ui, "grok_plugin_exposes_skills", lambda *a: exposed)
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out) == 0, out.getvalue()
    assert bool(pruned) is exposed
    assert ("skills exposed by the plugin" in out.getvalue()) is exposed


def test_grok_enrollment_with_a_missing_source_says_so_and_never_guesses_a_path(grok_box, native_plugins, monkeypatch):
    root, home = grok_box
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", []))
    monkeypatch.setattr(ui, "PLUGIN_ROOT", home.parent / "no-source" / "coordinator")
    for check in (True, False):
        monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        out = io.StringIO()
        assert ui.enroll_grok_runtime(root, consent=True, check=check, out=out) == 7
        assert "plugin source unresolved" in out.getvalue()
        out = io.StringIO()
        assert ui.enroll_grok_runtime(root, consent=True, check=check, plugin_root=home.parent / "gone", out=out) == 7
        assert "plugin source unresolved" in out.getvalue()
    assert native_plugins.grok == [] and not home.exists()


def test_grok_enrollment_check_asks_for_the_read_only_plan_and_pending_drift_stays_zero(grok_box, native_plugins):
    from coordinator_core.install import host_install_grok as hig
    root, home = grok_box
    native_plugins.grok_status = hig.PLUGIN_WOULD_CHANGE
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, check=True, out=out) == 0
    assert native_plugins.grok == [(Path(os.environ["CLAUDE_PLUGIN_ROOT"]), True)] and "would-change" in out.getvalue()
    assert not home.exists()


def test_grok_enrollment_after_the_planner_install_reconciles_once_and_a_repeat_changes_nothing(grok_box, monkeypatch):
    from coordinator_core.install import host_install_grok as hig
    root, home = grok_box
    clone = Path(os.environ["CLAUDE_PLUGIN_ROOT"])
    installs = []
    registered = []

    def reconcile(source, *, check=False, **kw):
        if registered != [str(source)]:
            installs.append(str(source))
            registered[:] = [str(source)]
            return hig.PluginApply(hig.PLUGIN_REGISTERED, "coordinator")
        return hig.PluginApply(hig.PLUGIN_CURRENT, "coordinator")

    registered.append(str(clone))
    monkeypatch.setattr(hig, "reconcile_plugin", reconcile)
    assert ui.enroll_grok_runtime(root, consent=True) == 0
    assert ui.enroll_grok_runtime(root, consent=True) == 0
    assert installs == [] and registered == [str(clone)]


@pytest.fixture()
def agy_box(tmp_path, monkeypatch, native_plugins):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ui, "launcher_sac_blocked", lambda: True)
    monkeypatch.setattr(ui, "external_session_capability", lambda root: (True, "ready"))
    monkeypatch.setattr(ui, "install_scripts", lambda *a: [])
    plugin = _make_source(tmp_path / "doe" / "coordinator")
    monkeypatch.setattr(ui, "PLUGIN_ROOT", plugin)
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", []))
    seen = {"doctrine": [], "render": []}
    monkeypatch.setattr(ui, "_seed_standing_doctrine", lambda *a: [])
    monkeypatch.setattr(ui, "render_peer_doctrine",
                        lambda *a, **k: seen["render"].append(a) or f"{ui.DOCTRINE_BEGIN}\npeer\n{ui.DOCTRINE_END}\n")
    monkeypatch.setattr(ui, "_resolve_agy_plugin_root", lambda explicit=None: Path(explicit) if explicit else plugin)

    def stage(args, out, dest=None):
        tree = Path(args.out)
        tree.mkdir(parents=True, exist_ok=True)
        (tree / "plugin.json").write_text('{"version": "1"}', encoding="utf-8")
        return True

    monkeypatch.setattr(ui, "_write_agy_plugin_tree", stage)
    native_plugins.agy_cli = True
    seen["tree"] = tmp_path / "settings" / "unimatrix" / ui.AGY_PLUGIN_TREE_DIR
    seen["plugin"] = plugin
    return tmp_path / "engine", seen


def test_agy_enrollment_renders_the_peer_doctrine_with_the_resolved_plugins_skills_root(agy_box):
    root, seen = agy_box
    assert ui.enroll_agy_runtime(root, consent=True) == 0
    ((dest, template, skills_root),) = seen["render"]
    assert template == seen["plugin"].absolute() / "templates" / "unimatrix" / "peer-doctrine.md"
    assert Path(skills_root) == seen["plugin"].absolute() / "skills"
    other = _make_source(seen["plugin"].parent / "elsewhere")
    assert ui.enroll_agy_runtime(root, consent=True, plugin_root=other) == 0
    assert Path(seen["render"][-1][2]) == other.absolute() / "skills"


def test_agy_enrollment_renders_the_peer_block_from_the_plugin_root_template(agy_box, monkeypatch):
    root, seen = agy_box
    template = seen["plugin"] / "templates" / "unimatrix" / "peer-doctrine.md"
    template.write_text("Off-box peers: plugin text\n", encoding="utf-8")
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    assert ui.enroll_agy_runtime(root, consent=True) == 0
    assert seen["render"][-1][1] == template
    other = _make_source(seen["plugin"].parent / "elsewhere")
    assert ui.enroll_agy_runtime(root, consent=True, plugin_root=other) == 0
    assert seen["render"][-1][1] == other.absolute() / "templates" / "unimatrix" / "peer-doctrine.md"


def test_agy_enrollment_writes_the_plugin_root_template_into_gemini_md(agy_box, monkeypatch):
    root, seen = agy_box
    monkeypatch.setattr(ui, "render_peer_doctrine", _REAL_RENDER_PEER)
    template = seen["plugin"] / "templates" / "unimatrix" / "peer-doctrine.md"
    template.write_text("Off-box peers: plugin text {SEND}\n", encoding="utf-8")
    assert ui.enroll_agy_runtime(root, consent=True) == 0
    text = ui.agy_rules_path().read_text(encoding="utf-8")
    assert text.count("Off-box peers: plugin text") == 1 and "{SEND}" not in text


def test_agy_enrollment_and_registration_load_the_engine_module_from_the_engine_root(agy_box, monkeypatch, tmp_path):
    root, seen = agy_box
    loaded = []
    real = ui._engine_install_module
    monkeypatch.setattr(ui, "_engine_install_module", lambda r, name: loaded.append((r, name)) or real(r, name))
    assert ui.enroll_agy_runtime(root, consent=True) == 0
    agy = [entry for entry in loaded if entry[1] == "host_install_agy"]
    assert agy and all(entry == (root, "host_install_agy") for entry in agy)
    assert all(Path(entry_root) == root for entry_root, _ in loaded), loaded
    loaded.clear()
    ui.register_agy_plugin(seen["tree"], tmp_path / "plugins.json", io.StringIO(), check=True, engine_root=tmp_path / "eng")
    assert loaded == [(tmp_path / "eng", "host_install_agy")]


def test_agy_registration_imports_the_engine_when_coordinator_core_is_not_on_sys_path(monkeypatch, tmp_path):
    engine = tmp_path / "fake-engine"
    pkg = engine / "coordinator_core" / "install"
    pkg.mkdir(parents=True)
    (engine / "coordinator_core" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "host_install_agy.py").write_text(
        "from types import SimpleNamespace\nPLUGIN_DEFERRED = 'deferred'\n"
        "def register_plugin(tree, check=False):\n"
        "    return SimpleNamespace(status='registered', notes=(), ok=True)\n", encoding="utf-8")
    for name in [m for m in sys.modules if m == "coordinator_core" or m.startswith("coordinator_core.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if not (Path(p) / "coordinator_core").is_dir()])
    monkeypatch.delitem(sys.modules, "coordinator_core.install.host_install_agy", raising=False)
    out = io.StringIO()
    reg = ui.register_agy_plugin(tmp_path, tmp_path / "plugins.json", out, engine_root=engine)
    assert reg.status == "registered" and "native registration registered" in out.getvalue()


@pytest.mark.parametrize("cli,status,rc", [(True, "registered", 0), (True, "failed", 7), (False, "deferred", 7)])
def test_agy_enrollment_exits_7_unless_the_native_registration_is_effective(agy_box, native_plugins, cli, status, rc):
    root, seen = agy_box
    native_plugins.agy_cli, native_plugins.agy_status = cli, status
    out = io.StringIO()
    assert ui.enroll_agy_runtime(root, consent=True, out=out) == rc, out.getvalue()
    assert native_plugins.agy[-1] == (seen["tree"], False)
    if rc:
        assert "registration not effective" in out.getvalue()


def test_agy_enrollment_completes_over_a_differing_example_retrieval_repo_entry(agy_box, monkeypatch):
    root, seen = agy_box
    from coordinator_core.install import host_install_agy as hia
    monkeypatch.setattr(hia, "apply", lambda *a, **k: types.SimpleNamespace(
        mcp="drift", config_path=Path("mcp_config.json"), notes=("entry differs",)))
    out = io.StringIO()
    assert ui.enroll_agy_runtime(root, consent=True, out=out) == 0, out.getvalue()
    assert "entry differs" in out.getvalue() and "hooks=" in out.getvalue()


def test_agy_enrollment_runs_twice_leave_one_registration_and_no_path_entry_of_ours(agy_box, native_plugins):
    root, seen = agy_box
    pj = ui.agy_plugins_path()
    pj.parent.mkdir(parents=True, exist_ok=True)
    foreign = {"path": str(pj.parent / "elsewhere"), "include_only": ["theirs"]}
    pj.write_text(json.dumps({"entries": [{"path": str(seen["tree"].parent), "include_only": [seen["tree"].name]}, foreign],
                              "keep": 1}), encoding="utf-8")
    (pj.parent / "elsewhere").mkdir()
    for _ in range(2):
        assert ui.enroll_agy_runtime(root, consent=True) == 0
        data = json.loads(pj.read_text(encoding="utf-8"))
        assert data["entries"] == [foreign] and data["keep"] == 1
    assert native_plugins.registered == {seen["tree"]}


def test_agy_enrollment_registers_before_it_seeds_and_a_deferred_cli_is_the_only_path_entry(agy_box, native_plugins):
    root, seen = agy_box
    native_plugins.agy_cli = False
    pj = ui.agy_plugins_path()
    assert ui.enroll_agy_runtime(root, consent=True) == 7
    entries = json.loads(pj.read_text(encoding="utf-8"))["entries"]
    assert entries == [{"path": str(seen["tree"].parent), "include_only": [seen["tree"].name]}]


def test_agy_enrollment_check_writes_nothing_and_only_a_failed_state_is_7(agy_box, native_plugins, monkeypatch):
    root, seen = agy_box
    out = io.StringIO()
    before = _tree(ui.settings_home(), Path.home() / ".gemini")
    assert ui.enroll_agy_runtime(root, check=True, out=out) == 0
    assert "not staged" in out.getvalue() and native_plugins.agy == []
    assert _tree(ui.settings_home(), Path.home() / ".gemini") == before
    seen["tree"].mkdir(parents=True)
    (seen["tree"] / "plugin.json").write_text('{"version": "1"}', encoding="utf-8")
    before = _tree(ui.settings_home(), Path.home() / ".gemini")
    assert ui.enroll_agy_runtime(root, check=True) == 0
    assert native_plugins.agy == [(seen["tree"], True)] and _tree(ui.settings_home(), Path.home() / ".gemini") == before
    assert native_plugins.registered == set()
    from coordinator_core.install import host_install_agy as hia
    monkeypatch.setattr(hia, "register_plugin", lambda tree=None, *, check=False, **kw:
                        hia.PluginRegistration(hia.PLUGIN_FAILED, Path(tree), ("agy plugin list failed",)))
    assert ui.enroll_agy_runtime(root, check=True) == 7


def test_install_leg_two_runs_register_once_and_leave_no_path_entry_of_ours(monkeypatch, tmp_path, native_plugins):
    plugin = _engine_tree_and_plugin(monkeypatch, tmp_path)
    native_plugins.agy_cli = True
    tree = tmp_path / "dest" / "agy-plugin"
    argv = ("--install", "--hosts", "agy", "--plugin-root", str(plugin))
    home, rc, out = _default_install(monkeypatch, tmp_path, argv)
    pj = home / ".gemini" / "config" / "plugins.json"
    assert rc == 0 and native_plugins.registered == {tree}
    ui.main(list(argv), version_text="2.1.316", dest_dir=tmp_path / "dest", out=io.StringIO())
    assert native_plugins.registered == {tree}
    assert not pj.exists() or json.loads(pj.read_text(encoding="utf-8"))["entries"] == []


def test_a_skipped_host_never_reaches_a_native_registration(monkeypatch, native_plugins):
    monkeypatch.setattr(ui, "enroll_codex_runtime", lambda *a, **kw: 0)
    assert ui.main(["--enroll-runtime", "--hosts", "codex"], out=io.StringIO()) == 0
    assert native_plugins.agy == [] and native_plugins.grok == []


def _vibe_dest(tmp_path):
    dest = tmp_path / "vibe-dest"
    dest.mkdir()
    for name in (ui.VIBE_DRAIN, ui.VIBE_BOOT, ui.VIBE_SESSIONSTART_SCRIPT):
        (dest / name).write_text("# script\n", encoding="utf-8")
    return dest


def _vibe_hooks_file():
    return ui.vibe_plugin_root() / "ai.mistral.vibe" / "hooks.toml"


def test_vibe_plugin_upgrades_the_legacy_single_row_and_keeps_personal_rows(tmp_path):
    dest = _vibe_dest(tmp_path)
    engine = str(tmp_path / "engine")
    hooks = _vibe_hooks_file()
    hooks.parent.mkdir(parents=True)
    legacy_command = json.dumps(ui._hook_command(dest, ui.VIBE_DRAIN))
    hooks.write_text(f'{ui.VIBE_HOOKS_MARKER}\n[[hooks]]\nname = "unimatrix-receive"\ntype = "pre_agent"\n'
                     f'command = {legacy_command}\n', encoding="utf-8")
    assert ui.seed_vibe_receive_plugin(dest, engine_root=engine) == "updated"
    assert ui.seed_vibe_receive_plugin(dest, engine_root=engine) == "present"
    personal = '\n[[hooks]]\nname = "mine"\ntype = "session_start"\ncommand = "true"\n'
    hooks.write_text(hooks.read_text(encoding="utf-8") + personal, encoding="utf-8")
    first = hooks.read_bytes()
    assert ui.seed_vibe_receive_plugin(dest, engine_root=engine) == "present" and hooks.read_bytes() == first
    assert ui.seed_vibe_receive_plugin(dest, engine_root=None) == "present"
    rows = tomllib.loads(hooks.read_text(encoding="utf-8"))["hooks"]
    assert [row["name"] for row in rows] == [*ui.VIBE_HOOK_ROWS, "mine"]
    assert "--engine-root" not in rows[1]["command"] and hooks.read_text(encoding="utf-8").endswith(personal)
    assert ui.seed_vibe_receive_plugin(None, uninstall=True) == "removed"
    assert hooks.read_text(encoding="utf-8") == personal.lstrip("\n") and (ui.vibe_plugin_root() / "plugin.json").is_file()


def test_vibe_plugin_upgrades_the_two_row_block_to_the_status_row_keeping_personal_rows(tmp_path):
    dest = _vibe_dest(tmp_path)
    engine = str(tmp_path / "engine")
    hooks = _vibe_hooks_file()
    hooks.parent.mkdir(parents=True)
    drain = json.dumps(ui._hook_command(dest, ui.VIBE_DRAIN))
    start = json.dumps(ui._hook_command(dest, ui.VIBE_SESSIONSTART_SCRIPT, "--engine-root", engine))
    personal = '\n[[hooks]]\nname = "mine"\ntype = "pre_agent"\ncommand = "true"\n'
    hooks.write_text(f'{ui.VIBE_HOOKS_MARKER}\n[[hooks]]\nname = "unimatrix-receive"\ntype = "pre_agent"\ncommand = {drain}\n\n'
                     f'[[hooks]]\nname = "unimatrix-session-start"\ntype = "session_start"\ncommand = {start}\n'
                     f'{ui.VIBE_HOOKS_END}\n{personal}', encoding="utf-8")
    assert ui.seed_vibe_receive_plugin(dest, engine_root=engine, check=True) == "updated"
    assert ui.seed_vibe_receive_plugin(dest, engine_root=engine) == "updated"
    assert ui.seed_vibe_receive_plugin(dest, engine_root=engine) == "present"
    rows = tomllib.loads(hooks.read_text(encoding="utf-8"))["hooks"]
    assert [row["name"] for row in rows] == [*ui.VIBE_HOOK_ROWS, "mine"]
    assert rows[2]["command"] == ui._hook_command(dest, ui.VIBE_BOOT, dest / ui.VIBE_SESSIONSTART_SCRIPT, "--status",
                                                  interpreter=ui.forced_command_interpreter())
    assert ui.seed_vibe_receive_plugin(None, uninstall=True) == "removed"
    assert hooks.read_text(encoding="utf-8") == personal.lstrip("\n")


def test_vibe_plugin_upgrades_the_three_row_block_to_the_guard_row(tmp_path):
    dest = _vibe_dest(tmp_path)
    hooks = _vibe_hooks_file()
    hooks.parent.mkdir(parents=True)
    pin = ui.forced_command_interpreter()
    rows = [("unimatrix-receive", "pre_agent", ui._hook_command(dest, ui.VIBE_DRAIN, interpreter=pin)),
            ("unimatrix-session-start", "session_start", ui._hook_command(dest, ui.VIBE_SESSIONSTART_SCRIPT, interpreter=pin)),
            ("unimatrix-status", "pre_agent", ui._hook_command(dest, ui.VIBE_SESSIONSTART_SCRIPT, "--status", interpreter=pin))]
    body = "\n".join(f'[[hooks]]\nname = "{n}"\ntype = "{t}"\ncommand = {json.dumps(c)}\n' for n, t, c in rows)
    hooks.write_text(f"{ui.VIBE_HOOKS_MARKER}\n{body}{ui.VIBE_HOOKS_END}\n", encoding="utf-8")
    assert ui.seed_vibe_receive_plugin(dest, check=True) == "updated"
    assert ui.seed_vibe_receive_plugin(dest) == "updated"
    assert ui.seed_vibe_receive_plugin(dest) == "present"
    installed = tomllib.loads(hooks.read_text(encoding="utf-8"))["hooks"]
    assert [row["name"] for row in installed] == list(ui.VIBE_HOOK_ROWS)
    guard = installed[-1]
    assert guard["type"] == "pre_tool" and guard["match"] == ui.VIBE_TOOL_MATCHER and "strict" not in guard
    assert ui.GUARD_SCRIPT in guard["command"] and "--host mistral" in guard["command"].replace("'", "")
    assert "--engine-root" not in guard["command"]
    assert ui.seed_vibe_receive_plugin(None, uninstall=True) == "removed"
    assert not hooks.exists()


def test_vibe_plugin_reinstalls_after_an_uninstall_that_kept_personal_rows(tmp_path):
    dest = _vibe_dest(tmp_path)
    hooks = _vibe_hooks_file()
    assert ui.seed_vibe_receive_plugin(dest) == "created"
    personal = '[[hooks]]\nname = "mine"\ntype = "session_start"\ncommand = "true"\n'
    hooks.write_text(hooks.read_text(encoding="utf-8") + "\n" + personal, encoding="utf-8")
    assert ui.seed_vibe_receive_plugin(None, uninstall=True) == "removed"
    assert hooks.read_text(encoding="utf-8") == personal
    assert ui.seed_vibe_receive_plugin(dest, check=True) == "updated"
    assert ui.seed_vibe_receive_plugin(dest) == "updated"
    rows = tomllib.loads(hooks.read_text(encoding="utf-8"))["hooks"]
    assert [row["name"] for row in rows] == [*ui.VIBE_HOOK_ROWS, "mine"]
    assert ui.seed_vibe_receive_plugin(None, uninstall=True) == "removed"
    assert hooks.read_text(encoding="utf-8") == personal


def test_vibe_plugin_refuses_foreign_rows_and_an_unverified_engine_gets_no_argv(tmp_path):
    dest = _vibe_dest(tmp_path)
    hooks = _vibe_hooks_file()
    hooks.parent.mkdir(parents=True)
    original = '[[hooks]]\nname = "unimatrix-receive"\ntype = "pre_agent"\ncommand = "mine"\n'
    hooks.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="foreign hooks"):
        ui.seed_vibe_receive_plugin(dest)
    assert hooks.read_text(encoding="utf-8") == original
    hooks.unlink()
    unstamped = tmp_path / "unstamped"
    (unstamped / "coordinator_core").mkdir(parents=True)
    ui.seed_vibe_receive_plugin(dest, engine_root=str(unstamped))
    assert "--engine-root" not in hooks.read_text(encoding="utf-8")
    hooks.write_text(hooks.read_text(encoding="utf-8").replace(
        '"unimatrix-session-start"', '"mine"'), encoding="utf-8")
    with pytest.raises(ValueError, match="foreign hooks"):
        ui.seed_vibe_receive_plugin(dest)


def test_foreign_vibe_manifest_and_malformed_muse_hooks_refuse_alike_in_check_and_apply(tmp_path, monkeypatch):
    source = _engine_bin(tmp_path)
    for name in (ui.VIBE_DRAIN, ui.VIBE_BOOT, ui.MUSE_DRAIN):
        shutil.copy2(_SRC.with_name(name), source / name)
    manifest = ui.vibe_plugin_root() / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"name": "someone-elses"}', encoding="utf-8")
    muse = tmp_path / "muse-settings.json"
    muse.write_text("{not json", encoding="utf-8")
    dest = tmp_path / "never-created"
    snapshot = (manifest.read_bytes(), muse.read_bytes())
    args = ["--install", "--hosts", "mistral,muse"]
    check_rc, check_out = _run(args + ["--check"], None, dest, tmp_path / "agy.json")
    apply_rc, apply_out = _run(args, None, dest, tmp_path / "agy.json")
    refusals = lambda out: [line for line in out.splitlines() if line.startswith("REFUSE")]
    assert check_rc == apply_rc == 4
    assert len(refusals(apply_out)) == 2 and refusals(check_out) == refusals(apply_out)
    assert not dest.exists() and (manifest.read_bytes(), muse.read_bytes()) == snapshot
    assert not (ui.vibe_plugin_root() / "ai.mistral.vibe").exists()


def test_install_check_with_clean_receivers_writes_nothing(tmp_path):
    source = _engine_bin(tmp_path)
    for name in (ui.VIBE_DRAIN, ui.VIBE_BOOT):
        shutil.copy2(_SRC.with_name(name), source / name)
    dest = tmp_path / "clean-dest"
    rc, out = _run(["--install", "--hosts", "mistral", "--check"], None, dest, tmp_path / "agy.json")
    assert rc == 0 and "nothing written" in out and not dest.exists() and not ui.vibe_plugin_root().exists()


def _fresh_box(monkeypatch, tmp_path):
    """A settings home holding a current mistral install of the fixture engine: (dest, user hooks path, vibe home)."""
    _home(monkeypatch, tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    source = _engine_bin(tmp_path)
    for name in (ui.VIBE_DRAIN, ui.VIBE_BOOT):
        shutil.copy2(_SRC.with_name(name), source / name)
    (source / ui.INSTALLER_NAME).write_text("# installer v2\n", encoding="utf-8")
    monkeypatch.setattr(ui, "_engine_holds_blob", lambda src_dir, data: data.replace(b"\r\n", b"\n") == b"# installer v1\n")
    dest = tmp_path / "installed"
    rc, out = _run(["--install", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    assert rc == 0 and "STALE" not in out and "REFUSE" not in out, out
    vibe_home = Path(os.environ["VIBE_HOME"])
    return dest, vibe_home / "hooks.toml", vibe_home


@pytest.mark.skipif(sys.platform == "win32", reason="the row command is split with POSIX quoting")
def test_generated_vibe_row_exits_zero_on_a_missing_script_and_passes_a_present_one_through(tmp_path):
    dest = tmp_path / "vibe-dest"
    dest.mkdir()
    shutil.copy2(_SRC.with_name(ui.VIBE_BOOT), dest / ui.VIBE_BOOT)
    rows = tomllib.loads(ui._vibe_generated_hooks(dest, interpreter=sys.executable))["hooks"]
    start = next(row for row in rows if row["name"] == "unimatrix-session-start")["command"]
    missing = subprocess.run(shlex.split(start), capture_output=True, text=True)
    assert missing.returncode == 0
    assert missing.stderr.count("\n") == 1 and "is missing; hook skipped" in missing.stderr
    (dest / ui.VIBE_SESSIONSTART_SCRIPT).write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
    present = subprocess.run(shlex.split(start), capture_output=True, text=True)
    assert present.returncode == 3 and present.stderr == ""


def _stale_lines(out):
    return [line for line in out.splitlines() if line.startswith("STALE: ")]


def _age_the_install(tmp_path, dest, user_hooks, vibe_home):
    """The five stale shapes: an old script, an old installer copy, a legacy plugin hooks.toml, the register-session row, an old launcher."""
    (dest / "unimatrix-bridge.py").write_text("# pre-mistral\n", encoding="utf-8")
    old_installer = vibe_home / "coordinator" / ui.INSTALLER_NAME
    old_installer.parent.mkdir(parents=True)
    old_installer.write_text("# installer v1\n", encoding="utf-8")
    hooks = _vibe_hooks_file()
    legacy = json.dumps(ui._hook_command(dest, ui.VIBE_DRAIN))
    hooks.write_text(f'{ui.VIBE_HOOKS_MARKER}\n[[hooks]]\nname = "unimatrix-receive"\ntype = "pre_agent"\ncommand = {legacy}\n',
                     encoding="utf-8")
    user_hooks.write_text(f'[[hooks]]\nname = "{ui.VIBE_STALE_ROW}"\ntype = "session_start"\n'
                          f'command = "python /gone/{ui.VIBE_STALE_SCRIPT}"\n', encoding="utf-8")
    launcher = Path(ui.invoke_launcher_path())
    launcher.parent.mkdir(parents=True)
    Path(str(launcher) + ui.LAUNCHER_PROVENANCE_SUFFIX).write_text(
        json.dumps({"engine_stamp": "sha:7cb084f0b94e4257480a15ffe08a6622f955b4fb"}), encoding="utf-8")
    return {"script": dest / "unimatrix-bridge.py", "installer": old_installer, "plugin": hooks,
            "user hooks": user_hooks, "launcher": launcher}


def test_install_check_reports_each_stale_copy_and_writes_nothing(monkeypatch, tmp_path):
    dest, user_hooks, vibe_home = _fresh_box(monkeypatch, tmp_path)
    stale = _age_the_install(tmp_path, dest, user_hooks, vibe_home)
    before = {name: path.read_bytes() for name, path in stale.items() if name != "launcher"}
    rc, out = _run(["--install", "--hosts", "mistral", "--check"], None, dest, tmp_path / "agy.json")
    lines = _stale_lines(out)
    assert rc == 0 and len(lines) == len(stale), out
    for name, path in stale.items():
        assert sum(line.startswith(f"STALE: {path}:") for line in lines) == 1, (name, out)
    assert {name: path.read_bytes() for name, path in stale.items() if name != "launcher"} == before


def test_install_upgrades_what_it_ships_and_refuses_the_copies_it_does_not(monkeypatch, tmp_path):
    dest, user_hooks, vibe_home = _fresh_box(monkeypatch, tmp_path)
    stale = _age_the_install(tmp_path, dest, user_hooks, vibe_home)
    rc, out = _run(["--install", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    assert rc == 0 and not [line for line in out.splitlines() if line.startswith("REFUSE: ")], out
    assert sum(1 for line in out.splitlines() if line.startswith(f"STALE: {stale['launcher']}:") and "replace with: " in line) == 1, out
    source = _engine_bin(tmp_path) / ui.INSTALLER_NAME
    assert stale["installer"].read_bytes() == source.read_bytes()
    assert (dest / "unimatrix-bridge.py").read_bytes() == (_engine_bin(tmp_path) / "unimatrix-bridge.py").read_bytes()
    assert ui.VIBE_STALE_ROW not in user_hooks.read_text(encoding="utf-8")
    rows = tomllib.loads(stale["plugin"].read_text(encoding="utf-8"))["hooks"]
    assert [row["name"] for row in rows] == list(ui.VIBE_HOOK_ROWS)
    rc, out = _run(["--install", "--hosts", "mistral", "--check"], None, dest, tmp_path / "agy.json")
    assert rc == 0
    assert [line.split(": ")[1] for line in _stale_lines(out)] == [str(stale["launcher"])]


def test_install_upgrades_a_prior_shipped_installer_copy_at_both_paths_and_check_writes_nothing(monkeypatch, tmp_path):
    dest, user_hooks, vibe_home = _fresh_box(monkeypatch, tmp_path)
    source = _engine_bin(tmp_path) / ui.INSTALLER_NAME
    prior = b"# installer v1\r\n"
    copies = [dest / ui.INSTALLER_NAME, vibe_home / "coordinator" / ui.INSTALLER_NAME]
    for copy in copies:
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(prior)
    rc, out = _run(["--install", "--hosts", "mistral", "--check"], None, dest, tmp_path / "agy.json")
    assert rc == 0 and all(copy.read_bytes() == prior for copy in copies)
    assert {line.split(": ")[1] for line in _stale_lines(out)} == {str(c) for c in copies}, out
    assert not any("matches no shipped revision" in line for line in _stale_lines(out)), out
    rc, out = _run(["--install", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    assert rc == 0 and "REFUSE" not in out, out
    assert all(copy.read_bytes() == source.read_bytes() for copy in copies)


def test_install_refuses_a_locally_edited_installer_copy_and_leaves_its_bytes(monkeypatch, tmp_path):
    dest, user_hooks, vibe_home = _fresh_box(monkeypatch, tmp_path)
    edited = vibe_home / "coordinator" / ui.INSTALLER_NAME
    edited.parent.mkdir(parents=True, exist_ok=True)
    edited.write_text("# installer v1\n# local edit\n", encoding="utf-8")
    before = edited.read_bytes()
    rc, out = _run(["--install", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    refused = [line for line in out.splitlines() if line.startswith(f"REFUSE: {edited}:")]
    assert rc == 4 and len(refused) == 1 and "edited locally" in refused[0], out
    assert edited.read_bytes() == before


def test_engine_holds_blob_knows_a_committed_revision_and_not_an_edit(tmp_path):
    import subprocess
    from coordinator_core.testing import git_setup

    repo = tmp_path / "shipped-engine"
    (repo / "coordinator" / "bin").mkdir(parents=True)
    shipped = repo / "coordinator" / "bin" / ui.INSTALLER_NAME
    shipped.write_bytes(b"# installer v1\n")
    try:
        for argv in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "v1"]):
            git_setup.run(["git", "-C", str(repo), *argv], check=True, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git unavailable")
    shipped.write_bytes(b"# installer v2\n")
    src_dir = shipped.parent
    assert ui._engine_holds_blob(src_dir, b"# installer v1\n")
    assert ui._engine_holds_blob(src_dir, b"# installer v1\r\n")
    assert not ui._engine_holds_blob(src_dir, b"# installer v1\n# local edit\n")
    assert not ui._engine_holds_blob(tmp_path / "not-a-repo", b"# installer v1\n")


def test_install_does_not_create_an_installer_copy_where_none_exists(monkeypatch, tmp_path):
    dest, user_hooks, vibe_home = _fresh_box(monkeypatch, tmp_path)
    copy = vibe_home / "coordinator" / ui.INSTALLER_NAME
    assert not copy.exists()
    rc, out = _run(["--install", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    assert rc == 0 and not copy.exists(), out


def test_install_names_the_stale_launcher_replace_command_exits_0_and_a_failed_recheck_still_exits_4(monkeypatch, tmp_path):
    dest, user_hooks, vibe_home = _fresh_box(monkeypatch, tmp_path)
    stale = _age_the_install(tmp_path, dest, user_hooks, vibe_home)
    rc, out = _run(["--install", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    launcher_lines = [line for line in out.splitlines() if line.startswith(f"STALE: {stale['launcher']}:") and "replace with: " in line]
    assert rc == 0 and len(launcher_lines) == 1, out
    assert "replace with: " in launcher_lines[0] and launcher_lines[0].endswith("setup.py --i-am-agent --warm on"), out
    assert f"REFUSE: {stale['launcher']}" not in out, out

    real, calls = ui.installed_freshness, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) > 1:
            raise OSError("disk went away")
        return real(*args, **kwargs)

    (dest / "unimatrix-bridge.py").write_text("# pre-mistral\n", encoding="utf-8")
    monkeypatch.setattr(ui, "installed_freshness", flaky)
    rc, out = _run(["--install", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    assert len(calls) == 2 and rc == 4, out
    assert "REFUSE: installed copies: could not be re-checked after the upgrade: disk went away" in out


def test_an_unreadable_launcher_stamp_or_sidecar_is_not_reported_stale(monkeypatch, tmp_path):
    dest, user_hooks, vibe_home = _fresh_box(monkeypatch, tmp_path)
    stale = _age_the_install(tmp_path, dest, user_hooks, vibe_home)
    engine = tmp_path / "engine_under_test"
    (engine / "coordinator_core").mkdir(parents=True)
    assert ui._launcher_stamp_stale(engine) is None
    (engine / "coordinator_core" / "_engine_stamp").write_text("sha:new\n", encoding="utf-8")
    assert "sha:new"[:12] in ui._launcher_stamp_stale(engine)
    Path(str(stale["launcher"]) + ui.LAUNCHER_PROVENANCE_SUFFIX).unlink()
    assert ui._launcher_stamp_stale(engine) is None


def test_a_current_install_reports_no_stale_copy(monkeypatch, tmp_path):
    dest, _, _ = _fresh_box(monkeypatch, tmp_path)
    rc, out = _run(["--install", "--hosts", "mistral", "--check"], None, dest, tmp_path / "agy.json")
    assert rc == 0 and not _stale_lines(out)
    rc, out = _run(["--install", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    assert rc == 0 and "REFUSE" not in out and "STALE" not in out


def test_the_register_session_row_is_repaired_when_mistral_is_not_selected(monkeypatch, tmp_path):
    dest, user_hooks, vibe_home = _fresh_box(monkeypatch, tmp_path)
    personal = '[[hooks]]\nname = "mine"\ntype = "pre_agent"\ncommand = "true"\n'
    user_hooks.write_text(f'[[hooks]]\nname = "{ui.VIBE_STALE_ROW}"\ntype = "session_start"\n'
                          f'command = "python /gone/{ui.VIBE_STALE_SCRIPT}"\n\n{personal}', encoding="utf-8")
    rc, out = _run(["--install", "--hosts", "codex", "--check"], None, dest, tmp_path / "agy.json")
    assert len(_stale_lines(out)) == 1 and str(user_hooks) in out and ui.VIBE_STALE_ROW in user_hooks.read_text(encoding="utf-8")
    rc, out = _run(["--install", "--hosts", "codex"], None, dest, tmp_path / "agy.json")
    assert "REFUSE: " + str(user_hooks) not in out
    assert user_hooks.read_text(encoding="utf-8").strip() == personal.strip()


@pytest.mark.parametrize("inherited", [True, False])
@pytest.mark.parametrize("scope", [["--hosts", "mistral"], []])
def test_uninstall_reaches_only_the_scoped_vibe_profile(tmp_path, monkeypatch, inherited, scope):
    home = _home(monkeypatch, tmp_path)
    scoped = Path(os.environ["VIBE_HOME"])
    outer = home / ".vibe" if inherited else scoped
    outer_receiver = outer / "plugins" / "unimatrix-receive" / "plugin.json"
    outer_receiver.parent.mkdir(parents=True)
    outer_receiver.write_text("outer receiver", encoding="utf-8")
    sentinel = outer / "hooks.toml"
    sentinel.write_text("personal", encoding="utf-8")
    if not inherited:
        monkeypatch.delenv("VIBE_HOME")
        scoped = home / ".vibe"
    dest = _vibe_dest(tmp_path)
    ui.seed_vibe_receive_plugin(dest)
    assert (ui.vibe_plugin_root()).is_relative_to(scoped)
    rc, out = _run(["--uninstall", *scope], None, dest, tmp_path / "agy.json")
    assert rc == 0 and "Vibe receive plugin removed" in out and not ui.vibe_plugin_root().exists()
    assert outer_receiver.read_text(encoding="utf-8") == "outer receiver" and sentinel.read_text(encoding="utf-8") == "personal"


def test_host_roots_default_to_disposable_profiles(tmp_path):
    for variable, _ in _HOST_ROOT_VARIABLES:
        assert Path(os.environ[variable]).is_relative_to(tmp_path)


def test_codex_box_footer_drift_converges_on_reapply_and_a_failed_read_is_kept(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    config = tmp_path / "config.toml"
    personal = 'model = "m"\n[tui]\nstatus_line = ["git-branch", "model", "five-hour-limit"]\n'
    config.write_text(personal, encoding="utf-8")
    dest = tmp_path / "codex-dest"
    for _ in range(2):
        rc, _ = _run(["--install", "--hosts", "codex"], None, dest, tmp_path / "agy.json")
        assert rc in (0, 7)
    widgets = tomllib.loads(config.read_text(encoding="utf-8"))["tui"]["status_line"]
    assert widgets == ["thread-name"]
    settled = config.read_bytes()
    _run(["--install", "--hosts", "codex"], None, dest, tmp_path / "agy.json")
    assert config.read_bytes() == settled
    config.write_text("[tui\nstatus_line = broken\n", encoding="utf-8")
    broken = config.read_bytes()
    rc, out = _run(["--install", "--hosts", "codex"], None, dest, tmp_path / "agy.json")
    assert "WARN: codex status footer not installed" in out
    assert config.read_bytes() == broken


_VIBE_PARSER = '''
import asyncio, json, subprocess, sys, tomllib
from vibe.app_server._host_hooks import HostHook, HostHooks
from mistralai_vibe_local_harness.vibe._foreign_hooks import HostHookResult

rows = tomllib.load(open(sys.argv[1], "rb"))["hooks"]
hooks = [HostHook(name="unimatrix-receive:" + row["name"], command=row["command"], match=row.get("match"))
         for row in rows if row["type"] == "session_start"]


async def run(hook, payload):
    argv = [*json.loads(sys.argv[4]), hook.command] if len(sys.argv) > 4 else hook.command
    done = subprocess.run(argv, shell=len(sys.argv) <= 4, input=json.dumps(payload), capture_output=True, text=True)
    return HostHookResult(stdout=done.stdout, failure=None if done.returncode == 0 else f"exit {done.returncode}")


async def main():
    seen = {}
    for source in ("startup", "resume", "clear", "fork"):
        payload = {"hook_event_name": "session_start", "session_id": sys.argv[2], "cwd": sys.argv[3],
                   "source": source, "model": "mistral-medium-3-5"}
        result = await HostHooks().run_session_start(hooks, source, payload, run=run)
        seen[source] = {"context": result.additional_context, "failures": [list(f) for f in result.failures],
                        "messages": [message for _, message in result.system_messages]}
    print(json.dumps(seen))


asyncio.run(main())
'''


def _vibe_python():
    vibe = shutil.which("vibe", path=os.environ.get("PATH", "") + os.pathsep + str(Path.home() / ".local" / "bin"))
    if not vibe:
        return None
    for name in ("python", "python.exe"):
        candidate = Path(vibe).resolve().parent / name
        if candidate.is_file():
            probe = subprocess.run([str(candidate), "-I", "-c", "import vibe.app_server._host_hooks"],
                                   capture_output=True, timeout=60)
            if probe.returncode != 0:
                pytest.fail(f"vibe is installed but its parser is not importable: {probe.stderr[-200:]!r}")
            return str(candidate)
    uv = shutil.which("uv")
    if uv:
        tools = subprocess.run([uv, "tool", "dir"], capture_output=True, text=True, timeout=60)
        venv = Path(tools.stdout.strip()) / "mistral-vibe" / ("Scripts" if os.name == "nt" else "bin")
        for name in ("python", "python.exe"):
            if tools.returncode == 0 and (venv / name).is_file():
                return str(venv / name)
    pytest.fail("vibe is installed but its interpreter was not found beside the launcher or in the uv tool dir")


@pytest.mark.parametrize("worker", [True, False])
def test_installed_vibe_session_start_hooks_through_the_installed_parser(tmp_path, monkeypatch, worker):
    python = _vibe_python()
    if python is None:
        pytest.skip("installed Vibe parser (vibe.app_server._host_hooks) not importable on this machine")
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    if worker:
        monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    dest = tmp_path / "installed"
    ui.install_scripts(_SRC.parent, dest)
    engine = ui.resolve_engine_root()[0]
    ui.seed_vibe_receive_plugin(dest, engine_root=engine)
    session = "1f0e6d2e-8a41-4c66-9b2e-000000000001"
    parser = tmp_path / "parser.py"
    parser.write_text(_VIBE_PARSER, encoding="utf-8")
    shell_argv = []
    if os.name == "nt":
        # the row is the bash/pwsh-neutral command line; cmd.exe does not strip its single quotes
        exe, flags = _live_shell("pwsh")
        shell_argv = [json.dumps([exe, *flags])]
    done = subprocess.run([python, "-I", str(parser), str(_vibe_hooks_file()), session, str(tmp_path), *shell_argv],
                          capture_output=True, text=True, timeout=120,
                          env={**os.environ, "COORDINATOR_ENGINE_ROOT": str(engine)})
    assert done.returncode == 0, done.stderr
    seen = json.loads(done.stdout)
    pointer = importlib.util.spec_from_file_location("codex_ss", _SRC.with_name("unimatrix-codex-hook-sessionstart.py"))
    module = importlib.util.module_from_spec(pointer)
    pointer.loader.exec_module(module)
    assert set(seen) == {"startup", "resume", "clear", "fork"}
    for source, result in seen.items():
        assert result["failures"] == [], source
        if worker:
            assert result["context"] == module.WORKER_POINTER and result["messages"] == [], source
        else:
            assert "Unimatrix session name" in result["context"], source



def _grok_slot_serves(slot, doctrine):
    """A grok slot is the doctrine symlink, or its byte copy where the OS refuses the symlink."""
    if slot.is_symlink():
        return Path(os.path.realpath(slot)) == Path(doctrine).resolve()
    return slot.is_file() and slot.read_bytes() == Path(doctrine).read_bytes()


def _slot_box(monkeypatch, tmp_path, host):
    source = _stub_src(monkeypatch, tmp_path)
    for name in (ui.VIBE_DRAIN, ui.VIBE_BOOT, ui.MUSE_DRAIN):
        shutil.copy2(_SRC.with_name(name), source / name)
    home = _home(monkeypatch, tmp_path)
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    spec = ui._load_host_registry().spec(host)
    if spec.home_env:
        monkeypatch.delenv(spec.home_env, raising=False)
    slot = ui._doctrine_slots().slot_path(host, home, {})
    live = ui.settings_home() / "global-doctrine"
    return home, slot, live


@pytest.mark.parametrize("host", ["mistral", "muse", "grok"])
def test_install_hosts_seeds_the_shared_doctrine_slot_rerun_and_uninstall(monkeypatch, tmp_path, host):
    home, slot, live = _slot_box(monkeypatch, tmp_path, host)
    user = b"user line, no final newline"
    if host != "grok":
        slot.parent.mkdir(parents=True, exist_ok=True)
        slot.write_bytes(user)
    argv = ["--install", "--hosts", host]
    buf = io.StringIO()
    assert ui.main(argv, version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0, buf.getvalue()
    assert f"{host} coordinator doctrine {'created' if host == 'grok' else 'added'} in {slot}" in buf.getvalue()
    if host == "grok":
        assert _grok_slot_serves(slot, live / "doctrine.md")
    else:
        assert ui._seed().DOCTRINE_BEGIN in slot.read_text(encoding="utf-8") and slot.read_bytes().startswith(user)
    assert (live / "AGENTS.md").read_text(encoding="utf-8") == "# doctrine\n"
    before = slot.read_bytes()
    buf = io.StringIO()
    assert ui.main(argv, version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0, buf.getvalue()
    assert f"{host} coordinator doctrine present in {slot}" in buf.getvalue() and slot.read_bytes() == before
    buf = io.StringIO()
    assert ui.main(["--uninstall", "--hosts", host], dest_dir=tmp_path / "dest", out=buf) == 0, buf.getvalue()
    assert f"{host} coordinator doctrine removed" in buf.getvalue()
    if host == "grok":
        assert not os.path.lexists(slot)
    else:
        assert slot.read_bytes() == user
    assert live.is_dir()


@pytest.mark.parametrize("host", ["mistral", "muse", "grok"])
def test_install_check_writes_no_doctrine_slot_or_live_copy(monkeypatch, tmp_path, host):
    home, slot, live = _slot_box(monkeypatch, tmp_path, host)
    buf = io.StringIO()
    assert ui.main(["--install", "--check", "--hosts", host], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0
    assert not os.path.lexists(slot) and not live.exists()


def test_hosts_not_named_get_no_new_doctrine_slot(monkeypatch, tmp_path):
    home, slot, live = _slot_box(monkeypatch, tmp_path, "mistral")
    assert ui.main(["--install", "--hosts", "codex"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=io.StringIO()) == 0
    for host in ("mistral", "muse", "grok"):
        assert not os.path.lexists(ui._doctrine_slots().slot_path(host, home, {}))


def test_overridden_hooks_path_puts_the_new_slots_and_live_copy_beside_it(monkeypatch, tmp_path):
    source = _stub_src(monkeypatch, tmp_path)
    for name in (ui.VIBE_DRAIN, ui.VIBE_BOOT, ui.MUSE_DRAIN):
        shutil.copy2(_SRC.with_name(name), source / name)
    home = _home(monkeypatch, tmp_path)
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    for var in ("VIBE_HOME", "GROK_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(var, raising=False)
    hooks = tmp_path / "g" / "hooks.json"
    rc, out = _run(["--install", "--hosts", "mistral,muse,grok"], "2.1.316", tmp_path / "d", hooks)
    assert rc == 0, out
    side = hooks.parent
    assert ui._seed().DOCTRINE_BEGIN in (side / "mistral-AGENTS.md").read_text(encoding="utf-8")
    assert ui._seed().DOCTRINE_BEGIN in (side / "muse-AGENTS.md").read_text(encoding="utf-8")
    assert _grok_slot_serves(side / "grok-global-doctrine.md", side / "doctrine-settings-home" / "global-doctrine" / "doctrine.md")
    assert (side / "doctrine-settings-home" / "global-doctrine" / "doctrine.md").is_file()
    assert not (home / ".vibe" / "AGENTS.md").exists() and not (home / ".grok").exists()
    assert not (home / ".config" / "muse" / "AGENTS.md").exists()
    assert not (ui.settings_home() / "global-doctrine").exists()
    before = _tree(side)
    assert _run(["--install", "--hosts", "mistral,muse,grok"], "2.1.316", tmp_path / "d", hooks)[0] == 0
    assert _tree(side) == before
    buf = io.StringIO()
    assert ui.main(["--uninstall", "--hosts", "mistral,muse,grok"], out=buf, hooks_path=hooks, dest_dir=tmp_path / "d") == 0, buf.getvalue()
    assert not (side / "mistral-AGENTS.md").exists() and not (side / "muse-AGENTS.md").exists()
    assert not os.path.lexists(side / "grok-global-doctrine.md")


def test_plugin_root_still_names_the_doctrine_source_for_the_new_hosts(monkeypatch, tmp_path):
    home, slot, live = _slot_box(monkeypatch, tmp_path, "mistral")
    plugin = tmp_path / "named" / "coordinator"
    doc = plugin.parent / "global-doctrine"
    (doc / "rules").mkdir(parents=True)
    (doc / "AGENTS.md").write_text("# named source\n", encoding="utf-8")
    (doc / "rules" / "rules.md").write_text("- named rule\n", encoding="utf-8")
    (plugin / "skills" / "one").mkdir(parents=True)
    (plugin / "skills" / "one" / "SKILL.md").write_text("# one\n", encoding="utf-8")
    buf = io.StringIO()
    rc = ui.main(["--install", "--hosts", "mistral", "--plugin-root", str(plugin)], version_text="2.1.316",
                 dest_dir=tmp_path / "dest", out=buf)
    assert rc == 0, buf.getvalue()
    assert "named source" in slot.read_text(encoding="utf-8") and "# doctrine\n" != (live / "AGENTS.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("names,pointer", [(("AGENTS.md",), False), (("CLAUDE.md",), False), (("AGENTS.md", "CLAUDE.md"), False),
                                           (("AGENTS.md",), True), (("CLAUDE.md",), True)])
def test_resolve_doctrine_accepts_agents_md_and_the_legacy_claude_md(monkeypatch, tmp_path, names, pointer):
    root = tmp_path / "only-root"
    (root / "global-doctrine").mkdir(parents=True)
    for name in names:
        (root / "global-doctrine" / name).write_text("# d\n", encoding="utf-8")
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "elsewhere" / "coordinator")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(root), []) if pointer else ("", []))
    got, rung, _ = ui.resolve_doctrine(None if pointer else root / "coordinator")
    assert got == root and rung is not None


def test_resolve_doctrine_refuses_a_root_with_no_doctrine_source(monkeypatch, tmp_path):
    (tmp_path / "bare" / "global-doctrine").mkdir(parents=True)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "elsewhere" / "coordinator")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", []))
    got, rung, detail = ui.resolve_doctrine(tmp_path / "bare" / "coordinator")
    assert got is None and rung is None and "searched beside" in detail


def test_install_with_a_legacy_claude_md_only_plugin_root_still_seeds(monkeypatch, tmp_path):
    home, slot, live = _slot_box(monkeypatch, tmp_path, "mistral")
    plugin = tmp_path / "legacy" / "coordinator"
    doc = plugin.parent / "global-doctrine"
    (doc / "rules").mkdir(parents=True)
    (doc / "CLAUDE.md").write_text("# legacy source\n", encoding="utf-8")
    (doc / "rules" / "rules.md").write_text("- legacy rule\n", encoding="utf-8")
    (plugin / "skills" / "one").mkdir(parents=True)
    (plugin / "skills" / "one" / "SKILL.md").write_text("# one\n", encoding="utf-8")
    buf = io.StringIO()
    rc = ui.main(["--install", "--hosts", "mistral", "--plugin-root", str(plugin)], version_text="2.1.316",
                 dest_dir=tmp_path / "dest", out=buf)
    assert rc == 0, buf.getvalue()
    assert "legacy source" in slot.read_text(encoding="utf-8")


@pytest.mark.parametrize("host", ["mistral", "muse", "grok"])
def test_install_without_a_doctrine_source_flags_the_new_host_partial(monkeypatch, tmp_path, host):
    home, slot, live = _slot_box(monkeypatch, tmp_path, host)
    monkeypatch.setattr(ui, "PLUGIN_ROOT", tmp_path / "no-doctrine" / "coordinator")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", []))
    buf = io.StringIO()
    rc = ui.main(["--install", "--hosts", host], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf)
    assert rc == 7 and f"not installed: {host} coordinator doctrine" in buf.getvalue()
    assert not os.path.lexists(slot)


def test_a_user_owned_grok_file_is_left_and_reported_not_partial(monkeypatch, tmp_path):
    home, slot, live = _slot_box(monkeypatch, tmp_path, "grok")
    slot.parent.mkdir(parents=True)
    slot.write_bytes(b"my own grok rule\n")
    buf = io.StringIO()
    assert ui.main(["--install", "--hosts", "grok"], version_text="2.1.316", dest_dir=tmp_path / "dest", out=buf) == 0
    assert "grok coordinator doctrine user-file" in buf.getvalue() and slot.read_bytes() == b"my own grok rule\n"
    assert ui.main(["--uninstall", "--hosts", "grok"], dest_dir=tmp_path / "dest", out=io.StringIO()) == 0
    assert slot.read_bytes() == b"my own grok rule\n"


def test_grok_enrollment_seeds_the_shared_doctrine_slot_and_rerun_is_byte_identical(grok_box, monkeypatch):
    root, home = grok_box
    monkeypatch.setattr(ui, "_seed_standing_doctrine", _REAL_SEED_STANDING_DOCTRINE)
    plugin = Path(os.environ["CLAUDE_PLUGIN_ROOT"])
    (plugin / "global-doctrine" / "rules").mkdir(parents=True)
    (plugin / "global-doctrine" / "CLAUDE.md").write_text("# plugin doctrine\n", encoding="utf-8")
    (plugin / "global-doctrine" / "rules" / "rules.md").write_text("- r\n", encoding="utf-8")
    (plugin / "skills" / "required").mkdir(parents=True)
    (plugin / "skills" / "required" / "SKILL.md").write_text("# required\n", encoding="utf-8")
    (plugin / "skills" / "codex-core-skills.txt").write_text("required\n", encoding="utf-8")
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, out=out, plugin_root=str(plugin)) == 0, out.getvalue()
    slot = home / "rules" / "coordinator-global-doctrine.md"
    live = ui.settings_home() / "global-doctrine"
    assert "grok coordinator doctrine created" in out.getvalue()
    assert _grok_slot_serves(slot, live / "doctrine.md") and "plugin doctrine" in slot.read_text(encoding="utf-8")
    assert (live / "doctrine.md").is_file()
    before = _tree(home, live)
    assert ui.enroll_grok_runtime(root, consent=True, plugin_root=str(plugin)) == 0
    assert _tree(home, live) == before


def test_grok_enrollment_resolves_the_plugin_source_from_the_doe_pointer(grok_box, native_plugins, monkeypatch):
    root, home = grok_box
    clone = Path(os.environ["CLAUDE_PLUGIN_ROOT"])
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT")
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: (str(clone), ["pointer-file"]))
    out = io.StringIO()
    assert ui.enroll_grok_runtime(root, consent=True, check=True, out=out) == 0, out.getvalue()
    assert native_plugins.grok[-1] == (clone, True)


def _muse_vibe_box(monkeypatch, tmp_path):
    """A throwaway HOME with both hosts on PATH, a plugin tree carrying one skill, one command and the peer template."""
    home = _home(monkeypatch, tmp_path)
    for key in ("XDG_CONFIG_HOME", "MUSE_HOME", "VIBE_HOME", "CLAUDE_PLUGIN_ROOT", "COORDINATOR_ENGINE_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    plugin = tmp_path / "plugin"
    (plugin / "skills" / "live-peers").mkdir(parents=True)
    (plugin / "skills" / "live-peers" / "SKILL.md").write_text("---\nname: live-peers\n---\n# live peers\n", encoding="utf-8")
    (plugin / "skills" / "codex-core-skills.txt").write_text("live-peers\n", encoding="utf-8")
    (plugin / "templates" / "unimatrix").mkdir(parents=True)
    (plugin / "templates" / "unimatrix" / "peer-doctrine.md").write_text("peer {SEND} {INVOKE} {SKILLS_ROOT}\n", encoding="utf-8")
    (plugin / "commands").mkdir()
    (plugin / "global-doctrine" / "rules").mkdir(parents=True)
    (plugin / "global-doctrine" / "CLAUDE.md").write_text("# doctrine\n", encoding="utf-8", newline="")
    (plugin / "global-doctrine" / "rules" / "rules.md").write_text("- rule\n", encoding="utf-8", newline="")
    monkeypatch.setattr(ui, "_seed_standing_doctrine", functools.partial(_REAL_SEED_STANDING_DOCTRINE))
    pin = sys.executable
    monkeypatch.setattr(ui, "_pin_value", lambda: pin)
    return home, plugin, _SRC.parents[2], tmp_path / "dest"


def _enroll_muse_vibe(fn, root, dest, plugin):
    out = io.StringIO()
    rc = fn(root, consent=True, dest_dir=dest, out=out, plugin_root=str(plugin))
    return rc, out.getvalue()


def test_enroll_muse_runtime_writes_pinned_engine_free_hooks_skills_and_plugin_root(monkeypatch, tmp_path):
    home, plugin, root, dest = _muse_vibe_box(monkeypatch, tmp_path)
    rc, out = _enroll_muse_vibe(ui.enroll_muse_runtime, root, dest, plugin)
    muse = home / ".config" / "muse"
    settings = (muse / "settings.json").read_text(encoding="utf-8")
    hooks = json.loads(settings)["hooks"]
    commands = [h["command"] for groups in hooks.values() for g in groups for h in g["hooks"]]
    assert rc == 0 and "Muse runtime: hooks=" in out
    assert any(ui.MUSE_DRAIN in c and c.startswith(sys.executable) for c in commands)
    registry = [c for c in commands if "host_session_registry" in c]
    assert registry and all("hook_roots" in c and str(root) not in c and c.startswith(sys.executable) for c in registry)
    assert "--engine-root" not in settings
    assert (muse / "skills" / "live-peers" / "SKILL.md").is_file()
    assert "CLAUDE_PLUGIN_ROOT" in (muse / "AGENTS.md").read_text(encoding="utf-8")
    assert str(plugin) in (muse / "AGENTS.md").read_text(encoding="utf-8")
    assert ui.enroll_muse_runtime(root, consent=False, dest_dir=dest, out=io.StringIO()) == 2


def test_enroll_muse_rerun_under_another_python_leaves_the_bytes_unchanged(monkeypatch, tmp_path):
    home, plugin, root, dest = _muse_vibe_box(monkeypatch, tmp_path)
    _enroll_muse_vibe(ui.enroll_muse_runtime, root, dest, plugin)
    settings = home / ".config" / "muse" / "settings.json"
    before = settings.read_bytes()
    other = "/opt/elsewhere/bin/python3.9"
    monkeypatch.setattr(sys, "executable", other)
    monkeypatch.setattr(ui, "_console_python", lambda: other)
    assert _enroll_muse_vibe(ui.enroll_muse_runtime, root, dest, plugin)[0] == 0
    assert settings.read_bytes() == before
    assert other not in before.decode("utf-8")


def test_enroll_vibe_runtime_writes_pinned_engine_free_hooks_skills_and_plugin_root(monkeypatch, tmp_path):
    home, plugin, root, dest = _muse_vibe_box(monkeypatch, tmp_path)
    rc, out = _enroll_muse_vibe(ui.enroll_vibe_runtime, root, dest, plugin)
    vibe = home / ".vibe"
    rows = tomllib.loads((vibe / "plugins" / "unimatrix-receive" / "ai.mistral.vibe" / "hooks.toml").read_text(encoding="utf-8"))["hooks"]
    assert rc == 0 and "Vibe runtime: hooks=" in out
    assert [r["name"] for r in rows] == list(ui.VIBE_HOOK_ROWS)
    assert all(r["command"].startswith(ui._neutral_exe(sys.executable)) and "--engine-root" not in r["command"] for r in rows)
    assert (vibe / "skills" / "live-peers" / "SKILL.md").is_file()
    assert "CLAUDE_PLUGIN_ROOT" in (vibe / "AGENTS.md").read_text(encoding="utf-8")
    assert not (home / ".agents" / "skills").exists()
    snapshot = _tree(vibe)
    assert _enroll_muse_vibe(ui.enroll_vibe_runtime, root, dest, plugin)[0] in (0, 7)
    assert _tree(vibe) == snapshot


def _foreign_vibe_manifest(home):
    path = home / ".vibe" / "plugins" / "unimatrix-receive" / "plugin.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"name": "personal-plugin"}', encoding="utf-8")
    return path


def _foreign_muse_hooks(home):
    path = home / ".config" / "muse" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"hooks": {"UserPromptSubmit": {"mine": 1}}}', encoding="utf-8")
    return path


@pytest.mark.parametrize("check", [True, False])
@pytest.mark.parametrize("host", ["vibe", "muse"])
def test_enroll_vibe_and_muse_refuse_a_foreign_hook_file_before_any_write(monkeypatch, tmp_path, host, check):
    home, plugin, root, dest = _muse_vibe_box(monkeypatch, tmp_path)
    foreign = (_foreign_vibe_manifest if host == "vibe" else _foreign_muse_hooks)(home)
    fn = ui.enroll_vibe_runtime if host == "vibe" else ui.enroll_muse_runtime
    before_bytes = foreign.read_bytes()
    before = _tree(home, dest, tmp_path / "settings")
    out = io.StringIO()
    rc = fn(root, consent=True, check=check, dest_dir=dest, out=out, plugin_root=str(plugin))
    assert rc == 7
    assert ("foreign plugin manifest" if host == "vibe" else "non-list hooks.UserPromptSubmit") in out.getvalue()
    assert "settings=current" not in out.getvalue() and "ready" not in out.getvalue()
    assert foreign.read_bytes() == before_bytes
    assert _tree(home, dest, tmp_path / "settings") == before
    assert not dest.exists() and not (tmp_path / "settings").exists()


@pytest.mark.parametrize("fn_name", ["enroll_vibe_runtime", "enroll_muse_runtime"])
def test_enroll_vibe_and_muse_check_on_a_clean_home_exits_zero_without_writing(monkeypatch, tmp_path, fn_name):
    home, plugin, root, dest = _muse_vibe_box(monkeypatch, tmp_path)
    before = _tree(home, dest, tmp_path / "settings")
    out = io.StringIO()
    assert getattr(ui, fn_name)(root, consent=True, check=True, dest_dir=dest, out=out, plugin_root=str(plugin)) == 0, out.getvalue()
    assert _tree(home, dest, tmp_path / "settings") == before


@pytest.mark.parametrize("host", ["vibe", "muse"])
def test_the_vibe_and_muse_check_names_rows_that_run_nothing(monkeypatch, tmp_path, host):
    """trap: the check said settings=current over five Vibe rows whose scripts were gone, so the box had no guard."""
    home, plugin, root, dest = _muse_vibe_box(monkeypatch, tmp_path)
    fn = ui.enroll_vibe_runtime if host == "vibe" else ui.enroll_muse_runtime
    rows = (home / ".vibe" / "plugins" / "unimatrix-receive" / "ai.mistral.vibe" / "hooks.toml" if host == "vibe"
            else home / ".config" / "muse" / "settings.json")

    def check():
        out = io.StringIO()
        assert fn(root, check=True, dest_dir=dest, out=out, plugin_root=str(plugin)) == 0, out.getvalue()
        return out.getvalue()

    assert "hooks=drift" in check()
    assert _enroll_muse_vibe(fn, root, dest, plugin)[0] == 0
    assert "hooks=current" in check()
    good = rows.read_text(encoding="utf-8")
    rows.write_text(good.replace(ui.GUARD_SCRIPT, "gone/" + ui.GUARD_SCRIPT), encoding="utf-8")
    assert "hooks=drift" in check()
    rows.write_text(good, encoding="utf-8")
    (dest / ui.GUARD_SCRIPT).unlink()
    text = check()
    assert "hooks=drift" in text and f"hook script missing: {dest / ui.GUARD_SCRIPT}" in text


@pytest.mark.parametrize("rows", ["codex_hook_events", "agy_hook_entry", "grok_hook_entry"])
def test_a_matching_row_whose_script_is_gone_is_drift(tmp_path, rows):
    wanted = getattr(ui, rows)(tmp_path)
    named = {Path(path).name for path in ui._dead_hook_scripts(wanted, tmp_path)}
    assert named
    for name in named:
        (tmp_path / name).write_text("", encoding="utf-8")
    assert ui._hooks_word("X", False, wanted, tmp_path, True, io.StringIO()) == "current"
    lost = sorted(named)[0]
    (tmp_path / lost).unlink()
    out = io.StringIO()
    assert ui._hooks_word("X", False, wanted, tmp_path, True, out) == "drift" and lost in out.getvalue()


def test_uninstall_removes_what_enrolment_seeded_for_vibe_and_muse(monkeypatch, tmp_path):
    home, plugin, root, dest = _muse_vibe_box(monkeypatch, tmp_path)
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(root), "test"))
    for fn in (ui.enroll_muse_runtime, ui.enroll_vibe_runtime):
        assert _enroll_muse_vibe(fn, root, dest, plugin)[0] == 0
    muse, vibe = home / ".config" / "muse", home / ".vibe"
    assert (muse / "skills" / "live-peers").exists() and (vibe / "skills" / "live-peers").exists()
    out = io.StringIO()
    assert ui.main(["--uninstall", "--hosts", "muse,mistral"], dest_dir=dest, out=out) == 0, out.getvalue()
    assert not (muse / "skills" / "live-peers").exists() and not (vibe / "skills" / "live-peers").exists()
    assert not (vibe / "plugins" / "unimatrix-receive").exists()
    assert not _config_commands_of(muse / "settings.json")
    assert "CLAUDE_PLUGIN_ROOT" not in (muse / "AGENTS.md").read_text(encoding="utf-8") if (muse / "AGENTS.md").exists() else True


def _config_commands_of(path):
    return ui._config_commands(path) if Path(path).exists() else []


def test_host_present_reads_the_registry_binaries_for_vibe_and_muse(monkeypatch, tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("PATH", str(bindir))
    assert not _REAL_HOST_PRESENT("mistral") and not _REAL_HOST_PRESENT("muse")
    (bindir / "vibe").write_text("", encoding="utf-8")
    assert _REAL_HOST_PRESENT("mistral") and not _REAL_HOST_PRESENT("muse")
    (bindir / "muse").write_text("", encoding="utf-8")
    assert _REAL_HOST_PRESENT("muse")


def test_enroll_hosts_enrols_present_skips_recorded_stages_absent_and_one_failure_stops_nothing(tmp_path):
    out, dest = io.StringIO(), tmp_path / "dest"
    present = {"codex", "grok", "mistral"}
    seen = []

    def enroll(host, root):
        seen.append(host)
        if host == "grok":
            raise RuntimeError("boom")
        return 0

    original = ui.host_present
    ui.host_present = lambda host: host in present
    try:
        rc = ui._enroll_hosts(out, "/engine", dest, None, {"mistral"}, enroll)
    finally:
        ui.host_present = original
    text = out.getvalue()
    assert rc == 7 and seen == ["codex", "grok"]
    assert "host codex: enrolled" in text and "host grok: ENROLMENT FAILED" in text and "boom" in text
    assert "host mistral: SKIP" in text
    staged = ui.read_deferred_hosts(dest)
    assert sorted(staged) == ["agy", "muse"] and all(v["actions"] == ["runtime-enroll"] for v in staged.values())


def test_enroll_hosts_prints_a_machine_readable_per_host_verdict(tmp_path):
    out = io.StringIO()
    original = ui.host_present
    ui.host_present = lambda host: host != "muse"
    try:
        ui._enroll_hosts(out, "/engine", tmp_path / "dest", None, {"mistral"}, lambda host, root: 7 if host == "grok" else 0)
    finally:
        ui.host_present = original
    (line,) = [ln for ln in out.getvalue().splitlines() if ln.startswith("HOSTS ")]
    verdict = json.loads(line[len("HOSTS "):])
    assert verdict == {"enrolled": ["codex", "agy"], "failed": ["grok"], "staged": ["muse"], "skipped": ["mistral"]}


def test_orphan_daemons_selects_missing_script_and_legacy_home_only(tmp_path):
    live = tmp_path / "unimatrix-roster.py"
    live.write_text("")
    legacy = tmp_path / ".coordinator-claude-settings" / "unimatrix" / "unimatrix-roster.py"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("")
    rows = [
        (1, 0, 0, f"/py/python3 {live.as_posix()} a.log"),
        (2, 0, 0, "/py/python3 /gone/claude-klabauter/coordinator_core/warm/supervisor.py"),
        (3, 0, 0, f"/py/python3 {legacy.as_posix()}"),
        (4, 0, 0, "/py/python3 /gone/unimatrix-peer-router.py"),
        (5, 0, 0, "/py/python3 /elsewhere/other.py"),
        (6, 0, 0, "/py/python3 /gone/unimatrix-roster.py"),
    ]
    assert ui.select_orphan_daemons(rows, keep_pids=(6,)) == [2, 3, 4]


def test_reap_orphan_daemons_terms_then_kills_only_stragglers(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    text = "  PID  PPID NICE COMMAND\n 7 1 0 /py/python3 /gone/unimatrix-roster.py x\n 8 1 0 /py/python3 /gone/unimatrix-peer-router.py\n"
    termed, killed, up = [], [], {7, 8}
    got = ui.reap_orphan_daemons(lambda: text, termed.append, killed.append, alive=lambda p: p in up and p != 8,
                                 sleep=lambda s: None, drain_seconds=0)
    assert got == ([7, 8], [7]) and termed == [7, 8] and killed == [7]


def test_enroll_device_runs_the_strict_enrolment_for_every_detected_host_and_persists_skips(monkeypatch, tmp_path):
    _device_box(monkeypatch, tmp_path)
    seen = []
    hooks = tmp_path / "g" / "hooks.json"

    def run(*flags):
        buf = io.StringIO()
        seen.clear()
        rc = _REAL_MAIN(["--enroll-device", *flags], version_text="0.0.1", dest_dir=tmp_path / "d", out=buf, hooks_path=hooks,
                        enroll_host=lambda host, root: seen.append(host) or 0)
        return rc, buf.getvalue()

    rc, out = run("--skip-hosts", "muse")
    assert rc == 0 and sorted(seen) == ["agy", "codex", "grok", "mistral"] and "host muse: SKIP" in out
    assert ui.read_skipped_hosts(tmp_path / "d") == ["muse"]
    rc, out = run()
    assert "muse" not in seen and "host muse: SKIP" in out
    rc, out = run("--skip-hosts", "")
    assert "muse" in seen and ui.read_skipped_hosts(tmp_path / "d") == []
    out = io.StringIO()
    assert _REAL_MAIN(["--enroll-device", "--skip-hosts", "nope"], version_text="0.0.1", dest_dir=tmp_path / "d", out=out,
                      hooks_path=hooks) == 2


def test_enroll_device_failure_of_one_host_makes_rc7_and_names_it(monkeypatch, tmp_path):
    _device_box(monkeypatch, tmp_path)
    buf = io.StringIO()
    rc = _REAL_MAIN(["--enroll-device"], version_text="0.0.1", dest_dir=tmp_path / "d", out=buf, hooks_path=tmp_path / "g" / "hooks.json",
                    enroll_host=lambda host, root: 7 if host == "muse" else 0)
    assert rc == 7 and "host muse: ENROLMENT FAILED (rc 7)" in buf.getvalue() and "host codex: enrolled" in buf.getvalue()


def test_enroll_runtime_of_a_host_clears_its_recorded_skip(monkeypatch, tmp_path):
    dest = tmp_path / "d"
    ui.write_skipped_hosts(dest, ["muse", "grok"])
    monkeypatch.setattr(ui, "enroll_muse_runtime", lambda *a, **kw: 0)
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(tmp_path), "t"))
    assert ui.main(["--enroll-runtime", "--hosts", "muse"], dest_dir=dest, out=io.StringIO()) == 0
    assert ui.read_skipped_hosts(dest) == ["grok"]


_HOOK_SCRIPT = (
    "import os,sys\n"
    "sys.stdin.read()\n"
    "print('degraded: MissingSettingsError' if os.environ.get('COORDINATOR_SETTINGS_HOME') or os.environ.get('MODE') == 'bad' else '{}')\n"
)


def _check_box(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "unimatrix-fake-hook.py").write_text(_HOOK_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(ui, "resolve_engine_root", lambda: (str(tmp_path), "t"))
    monkeypatch.setattr(ui, "install_scripts", lambda *a, **k: [])
    monkeypatch.setattr(ui, "login_agent_state", lambda *a: "absent")
    monkeypatch.setattr(ui, "_hook_interpreter", lambda check=False: sys.executable)
    return home, dest


def _write_codex_config(home, command):
    path = home / ".codex" / "hooks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}), encoding="utf-8")


def test_enroll_device_check_reports_each_type_prepared_enrolled_or_broken(monkeypatch, tmp_path):
    home, dest = _check_box(monkeypatch, tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "unrelated"))
    hosts = ui._registered_foreign_hosts()
    others = [h for h in hosts if h != "codex"]
    ui.record_deferred_hosts(dest, others, actions={h: ["runtime-enroll"] for h in others})
    probe = lambda host: host == "codex"
    command = ui._hook_command(dest, "unimatrix-fake-hook.py", interpreter=sys.executable)

    _write_codex_config(home, command)
    out = io.StringIO()
    rc = ui._enroll_device_check(out, dest, None, skip=[], present=probe)
    text = out.getvalue()
    assert "host codex: enrolled [inducted]" in text and text.count("[prepared]") == len(others)
    assert "NOT ENROLLED" in text and rc == 7 or rc == 0

    _write_codex_config(home, command + " --engine-root /gone")
    out = io.StringIO()
    assert ui._enroll_device_check(out, dest, None, skip=[], present=probe) == 7
    assert "NOT ENROLLED: codex" in out.getvalue() and "engine root" in out.getvalue() and "[broken]" in out.getvalue()

    _write_codex_config(home, ui._hook_command(dest, "unimatrix-fake-hook.py", interpreter="/opt/other/python3"))
    out = io.StringIO()
    assert ui._enroll_device_check(out, dest, None, skip=[], present=probe) == 7
    assert "hook interpreter missing" in out.getvalue()


def test_enroll_device_check_spawns_no_hook_and_decides_from_the_config_files(monkeypatch, tmp_path):
    home, dest = _check_box(monkeypatch, tmp_path)
    command = ui._hook_command(dest, "unimatrix-fake-hook.py", interpreter=sys.executable)
    _write_codex_config(home, command)
    skip = [h for h in ui._registered_foreign_hosts() if h != "codex"]
    spawned = []
    monkeypatch.setattr(ui.subprocess, "run", lambda *a, **k: spawned.append(a) or None)
    monkeypatch.setattr(ui.subprocess, "Popen", lambda *a, **k: spawned.append(a) or None)
    monkeypatch.setenv("MODE", "bad")
    out = io.StringIO()
    assert ui._enroll_device_check(out, dest, None, skip=skip, present=lambda h: h == "codex") == 0, out.getvalue()
    assert "host codex: enrolled [inducted]" in out.getvalue()
    assert spawned == []
    _write_codex_config(home, command + " --engine-root /gone")
    out = io.StringIO()
    assert ui._enroll_device_check(out, dest, None, skip=skip, present=lambda h: h == "codex") == 7
    assert "NOT ENROLLED: codex" in out.getvalue() and spawned == []


def test_enroll_device_check_fails_for_an_absent_host_that_is_not_staged_and_honours_a_skip(monkeypatch, tmp_path):
    home, dest = _check_box(monkeypatch, tmp_path)
    out = io.StringIO()
    hosts = ui._registered_foreign_hosts()
    assert ui._enroll_device_check(out, dest, None, skip=hosts, present=lambda h: False) == 0
    assert out.getvalue().count("skipped") == len(hosts)
    out = io.StringIO()
    assert ui._enroll_device_check(out, dest, None, skip=hosts[1:], present=lambda h: False) == 7
    assert f"NOT ENROLLED: {hosts[0]}: CLI absent and not staged" in out.getvalue()


def test_no_installed_host_command_names_an_engine_root(tmp_path):
    engine = tmp_path / "an engine"
    blobs = [json.dumps(ui.codex_hook_events(tmp_path, engine)), json.dumps(ui.grok_hook_entry(tmp_path, engine)),
             json.dumps(ui.agy_hook_entry(tmp_path, str(engine))), ui._vibe_generated_hooks(tmp_path, str(engine), sys.executable)]
    for blob in blobs:
        assert "--engine-root" not in blob and "an engine" not in blob


def test_enrolment_imports_the_engine_when_it_is_not_already_on_the_path(tmp_path):
    import coordinator_core

    root = Path(coordinator_core.__file__).resolve().parents[1]
    script = ("import importlib.util,sys;spec=importlib.util.spec_from_file_location('ui',sys.argv[1]);"
              "ui=importlib.util.module_from_spec(spec);spec.loader.exec_module(ui);"
              "before='coordinator_core' in sys.modules;ui._put_engine_on_path(sys.argv[2]);"
              "import coordinator_core.install;print(before)")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    done = subprocess.run([sys.executable, "-c", script, ui.__file__, str(root)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_install_clears_the_doctor_interpreter_split(monkeypatch, tmp_path):
    doctor = importlib.util.spec_from_file_location("unimatrix_doctor_parity", _SRC.parent / "unimatrix-doctor.py")
    doc = importlib.util.module_from_spec(doctor)
    doctor.loader.exec_module(doc)
    al = ui._sibling("unimatrix-autolink.py")
    monkeypatch.setattr(al, "pin_key_value", lambda roster, run=None: None)
    monkeypatch.setattr(al, "_PINNED", {})
    roster = ui._sibling("unimatrix-roster.py")
    stale = tmp_path / "stale" / "python3"
    text = f'restrict,command="{stale} /d/unimatrix-relay.py" {_KEY}\n'
    keys = tmp_path / "pre" / "authorized_keys"
    keys.parent.mkdir()
    keys.write_text(text, encoding="utf-8")
    ctx = {"authorized_keys": keys, "autolink": al, "roster": roster}
    assert len(doc.interpreter_split_problems(ctx)) == 1
    rc, out, keys = _install_with_keys(monkeypatch, tmp_path, text)
    assert rc == 0 and "rewritten" in out
    ctx["authorized_keys"] = keys
    assert doc.interpreter_split_problems(ctx) == []


def test_install_on_win32_rewrites_the_admin_authorized_keys_file(monkeypatch, tmp_path):
    _stub_src(monkeypatch, tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    user_keys = tmp_path / "home" / ".ssh" / "authorized_keys"
    admin_keys = tmp_path / "admin" / "administrators_authorized_keys"
    admin_keys.parent.mkdir()
    stale = tmp_path / "stale" / "python3"
    text = f'restrict,command="{stale} /d/unimatrix-relay.py" {_KEY}\n'
    admin_keys.write_text(text, encoding="utf-8")
    seen = []
    relay = ui._sibling("unimatrix-relay.py")

    def effective(user_file, *a, **kw):
        seen.append(Path(user_file))
        return admin_keys, True

    monkeypatch.setattr(relay, "effective_authorized_keys", effective)

    class _Win32Sys:
        platform = "win32"

        def __getattr__(self, name):
            return getattr(sys, name)

    monkeypatch.setattr(ui, "sys", _Win32Sys())
    buf = io.StringIO()
    ui.main(["--install"], version_text="2.1.316", dest_dir=tmp_path / "home" / "unimatrix", out=buf)
    assert seen == [user_keys]
    assert str(stale) not in admin_keys.read_text(encoding="utf-8")
    assert not user_keys.exists()


def test_a_failed_installer_copy_upgrade_warns_and_the_recheck_still_refuses_it(monkeypatch, tmp_path):
    dest, user_hooks, vibe_home = _fresh_box(monkeypatch, tmp_path)
    stale = _age_the_install(tmp_path, dest, user_hooks, vibe_home)
    stale_bytes = stale["installer"].read_bytes()

    def locked(*args, **kwargs):
        raise OSError("file in use")

    monkeypatch.setattr(ui, "upgrade_installer_copies", locked)
    rc, out = _run(["--install", "--hosts", "mistral"], None, dest, tmp_path / "agy.json")
    assert "WARN: installer copy not upgraded: file in use" in out, out
    assert stale["installer"].read_bytes() == stale_bytes
    assert rc == 4 and f"REFUSE: {stale['installer']}:" in out, out


def _codex_config(runtime_box_home, body):
    cfg = runtime_box_home / "codex" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(body, encoding="utf-8")
    return cfg


def test_codex_enrollment_replaces_dead_foreign_example_retrieval_repo_entry(runtime_box):
    root, _ = runtime_box
    dead = (root.parent / "nonexistent" / "old" / "project-rag-mcp").as_posix()
    cfg = _codex_config(root.parent, f'[mcp_servers."project-rag"]\ncommand = "{dead}"\nargs = []\ntool_timeout_sec = 120\n')
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    text = out.getvalue()
    assert text.rstrip().endswith("Codex runtime ready") and "missing launcher" in text
    assert "http://127.0.0.1:8767/mcp" in cfg.read_text() and "nonexistent" not in cfg.read_text()
    assert list(cfg.parent.glob("config.toml.bak-*"))


def test_codex_enrollment_keeps_a_live_foreign_example_retrieval_repo_entry_and_reports_it(runtime_box):
    root, _ = runtime_box
    original = '[mcp_servers."project-rag"]\nurl = "http://elsewhere:1/mcp"\n'
    cfg = _codex_config(root.parent, original)
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    text = out.getvalue()
    assert text.rstrip().endswith("Codex runtime ready") and "example-retrieval-repo entry left in place" in text
    assert original in cfg.read_text() and "[mcp_servers.this-repo]" in cfg.read_text()


def test_codex_enrollment_leaves_a_live_foreign_this_repo_entry_and_reports(runtime_box):
    root, _ = runtime_box
    original = '[mcp_servers."this-repo"]\nurl = "http://elsewhere:1/mcp"\n'
    cfg = _codex_config(root.parent, original)
    out = io.StringIO()
    assert ui.enroll_codex_runtime(root, consent=True, out=out) == 0
    text = out.getvalue()
    assert text.rstrip().endswith("Codex runtime enrolled; this-repo and reference-library MCP entries unverified") and "not overwritten" in text
    assert "Codex runtime ready" not in text
    assert original in cfg.read_text() and not list(cfg.parent.glob("config.toml.bak-*"))


def test_seed_host_status_line_refuses_ephemeral_settings_home_into_non_ephemeral_config(tmp_path, monkeypatch):
    # Trap: under the suite's redirected TEMP, tmp_path is not under gettempdir(), which is what the guard reads.
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(Path(ui.tempfile.gettempdir()) / tmp_path.name / "settings"))
    monkeypatch.setattr(ui, "_footer_write", lambda *a, **k: pytest.fail("must not write"))
    cfg = (
        Path("C:/Users/someone/.gemini/antigravity-cli/settings.json")  # external-constraint: abs-path-ok: synthetic non-ephemeral host config fixture, never opened
        if sys.platform == "win32"
        else Path("/Users/someone/.gemini/antigravity-cli/settings.json")  # external-constraint: abs-path-ok: synthetic non-ephemeral host config fixture, never opened
    )
    with pytest.raises(RuntimeError, match="ephemeral"):
        ui.seed_host_status_line(cfg, "agy")


def test_seed_agy_allow_rule_prunes_leaked_ephemeral_coordinator_rules_and_keeps_operator_rules(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    cfg = tmp_path / "antigravity-cli" / "settings.json"
    cfg.parent.mkdir(parents=True)
    leaked_invoke = "command(/tmp/pytest-1/settings/bin/coordinator-invoke engine_ask.submit)"
    leaked_send = "command(/usr/bin/python3 /tmp/pytest-1/settings/unimatrix/unimatrix-send.py)"
    operator_rule = "command(git status)"
    cfg.write_text(
        json.dumps({"permissions": {"allow": [leaked_invoke, leaked_send, operator_rule]}}),
        encoding="utf-8",
    )
    assert ui.seed_agy_allow_rule(cfg) == "updated"
    allow = json.loads(cfg.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert leaked_invoke not in allow
    assert leaked_send not in allow
    assert operator_rule in allow
    for rule in ui.agy_absolute_allow_rules():
        assert rule in allow


def test_owned_hook_script_matches_retired_settings_home_and_grok_seed_cleans_legacy_hooks_json(tmp_path):
    legacy_path = (tmp_path / ".coordinator-claude-settings" / "unimatrix" / ui.GUARD_SCRIPT).as_posix()
    legacy_cmd = f"python3 {legacy_path} --host muse"
    assert ui._owned_hook_script({"command": legacy_cmd}, tmp_path / "unimatrix", (ui.GUARD_SCRIPT,)) == ui.GUARD_SCRIPT

    legacy_grok = tmp_path / ".grok" / "hooks.json"
    assert ui.seed_grok_hook(legacy_grok, tmp_path / "dest") == "created"
    assert "PreToolUse" in json.loads(legacy_grok.read_text(encoding="utf-8"))["hooks"]

    split_grok = tmp_path / ".grok" / "hooks" / "coordinator.json"
    assert ui.seed_grok_hook(split_grok, tmp_path / "dest") == "created"
    assert "PreToolUse" not in json.loads(legacy_grok.read_text(encoding="utf-8")).get("hooks", {})


def test_record_running_engine_reports_a_refused_write(monkeypatch, tmp_path):
    root = tmp_path / "it's-engine"
    reader = root / "coordinator" / "templates" / "bin" / "_machine_local.py"
    reader.parent.mkdir(parents=True)
    shutil.copy2(ui._BIN_DIR.parent / "templates" / "bin" / "_machine_local.py", reader)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setattr(ui, "running_stamped_engine", lambda: str(root))
    out = io.StringIO()
    assert ui.record_running_engine(out) is None
    assert f"could not record repos.agent_klabauter = {root}: " in out.getvalue()
    assert not (tmp_path / "registry" / "registry.local.toml").exists()


def test_enroll_device_supplies_real_ram_keys(monkeypatch, tmp_path):
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards import _heavy_admission_seed as seed

    _device_box(monkeypatch, tmp_path, platform=sys.platform)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.setattr(seed, "_host_total_mb", lambda: 32768)
    assert machine_resolver.registry_dir() == tmp_path / "settings" / "machine-local"
    out = io.StringIO()
    rc = _REAL_MAIN(["--enroll-device"], version_text="0.0.1", dest_dir=tmp_path / "d", out=out,
                    hooks_path=tmp_path / "g" / "hooks.json", enroll_host=lambda host, root: 0)
    assert rc == 0, out.getvalue()
    flat = machine_resolver.merged_flat_registry()
    assert {k: int(flat[k]) for k in seed.derive_defaults(32768)} == seed.derive_defaults(32768)
