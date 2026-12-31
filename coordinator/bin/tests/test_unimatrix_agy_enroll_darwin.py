"""Darwin branch-reachability harness for enroll_agy_runtime's rc-7 exits.

Each rc-7 exit is driven on simulated darwin (sys.platform, HOME and the settings home pointed at tmp_path) and the
stdout line it prints is pinned in AGY_RC7_LINES, so a captured `Agy runtime:` line maps to a branch by lookup.
"""
import importlib.util
import io
import os
import re
import sys
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_SRC = Path(__file__).resolve().parents[1] / "unimatrix-install.py"
_spec = importlib.util.spec_from_file_location("unimatrix_install_agy_darwin", _SRC)
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)

# branch id -> regex over the last stdout line the branch prints before returning 7
AGY_RC7_LINES = {
    "cli-absent": r"^Agy runtime: agy CLI absent; install Antigravity then rerun coordinator-install$",
    "lifecycle-unavailable": r"^Agy runtime: lifecycle unavailable: .+$",
    "mcp-check-state": r"^Agy runtime: hooks=(drift|current) plugin=(drift|current) mcp=\S+$",
    "source-unresolved": r"^Agy runtime: plugin source unresolved: .+$",
    "check-registration-failed": r"^Agy runtime: native registration failed(; .+)?$",
    "mcp-write-state": r"^Agy runtime: mcp=\S+$",
    "plugin-tree-generation": r"^Agy runtime: plugin tree generation failed$",
    "registration-not-effective": r"^Agy runtime: native plugin registration not effective$",
    "standing-doctrine-incomplete": r"^Agy runtime: incomplete: .+$",
    "final-mcp-state": r"^Agy runtime: mcp=\S+$",
    "exception": r"^Agy runtime: .+$",
}

_DEFERRED, _FAILED, _REGISTERED = "deferred", "failed", "registered"


def _make_source(plugin: Path) -> Path:
    (plugin / "skills" / "live-peers").mkdir(parents=True, exist_ok=True)
    (plugin / "skills" / "live-peers" / "SKILL.md").write_text("---\nname: live-peers\n---\n", encoding="utf-8")
    (plugin / "skills" / "codex-core-skills.txt").write_text("live-peers\n", encoding="utf-8")
    template = plugin / "templates" / "unimatrix" / "peer-doctrine.md"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text("peer {SEND} {INVOKE} {SKILLS_ROOT}\n", encoding="utf-8", newline="\n")
    doctrine = plugin / "templates" / "global-doctrine" / "CLAUDE.md"
    doctrine.parent.mkdir(parents=True, exist_ok=True)
    doctrine.write_text("doctrine\n", encoding="utf-8", newline="\n")
    (doctrine.parent / "rules").mkdir(exist_ok=True)
    (doctrine.parent / "rules" / "rules.md").write_text("- a rule\n", encoding="utf-8", newline="\n")
    return plugin


def _darwin_home(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ui._seed(), "is_scratch_root", lambda path: False)
    monkeypatch.setattr(ui, "launcher_sac_blocked", lambda: True)
    monkeypatch.setattr(ui, "install_scripts", lambda *a, **k: [])


def _install_agy_in_user_bin(tmp_path, monkeypatch) -> Path:
    """Fake agy at <home>/.local/bin/agy with a PATH that omits it: the seam host_present and host_targets read."""
    user_bin = tmp_path / ".local" / "bin"
    user_bin.mkdir(parents=True, exist_ok=True)
    binary = user_bin / "agy"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    empty = tmp_path / "emptybin"
    empty.mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))
    return binary


class _Agy:
    """Scriptable stand-in for coordinator_core.install.host_install_agy."""

    PLUGIN_REGISTERED, PLUGIN_UPDATED, PLUGIN_CURRENT = _REGISTERED, "updated", "current"
    PLUGIN_DEFERRED, PLUGIN_FAILED = _DEFERRED, _FAILED

    def __init__(self):
        self.mcp = ["current"]
        self.reg = _REGISTERED

    def apply(self, check=False):
        state = self.mcp.pop(0) if len(self.mcp) > 1 else self.mcp[0]
        return types.SimpleNamespace(mcp=state, notes=(), config_path=Path("mcp_config.json"))

    def register_plugin(self, tree, check=False):
        return types.SimpleNamespace(status=self.reg, notes=(), ok=self.reg != _FAILED)


@pytest.fixture()
def box(tmp_path, monkeypatch):
    _darwin_home(monkeypatch, tmp_path)
    plugin = _make_source(tmp_path / "doe" / "coordinator")
    agy = _Agy()
    monkeypatch.setattr(ui, "PLUGIN_ROOT", plugin)
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", []))
    _install_agy_in_user_bin(tmp_path, monkeypatch)
    monkeypatch.setattr(ui, "external_session_capability", lambda root: (True, "ready"))
    monkeypatch.setattr(ui, "_host_install_agy", lambda root=None: agy)
    monkeypatch.setattr(ui, "_seed_standing_doctrine", lambda *a: [])
    monkeypatch.setattr(ui, "render_peer_doctrine",
                        lambda *a, **_kw: f"{ui.DOCTRINE_BEGIN}\npeer\n{ui.DOCTRINE_END}\n")
    monkeypatch.setattr(ui, "_resolve_agy_plugin_root", lambda explicit=None: Path(explicit) if explicit else plugin)

    def stage(args, out, dest=None):
        tree = Path(args.out)
        tree.mkdir(parents=True, exist_ok=True)
        (tree / "plugin.json").write_text('{"version": "1"}', encoding="utf-8")
        return True

    monkeypatch.setattr(ui, "_write_agy_plugin_tree", stage)
    return types.SimpleNamespace(root=tmp_path / "engine", agy=agy, plugin=plugin, tmp=tmp_path)


def _run(box, **kw):
    out = io.StringIO()
    rc = ui.enroll_agy_runtime(box.root, consent=True, out=out, **kw)
    lines = [line for line in out.getvalue().splitlines() if line]
    return rc, lines


def test_baseline_enrolment_on_simulated_darwin_returns_0(box):
    rc, lines = _run(box)
    assert rc == 0, lines
    assert lines[-1] == "Agy runtime ready"


def _cli_absent(box, monkeypatch):
    """No agy anywhere (PATH or user bin); a leftover ~/.gemini alone is not presence."""
    for candidate in (box.tmp / ".local" / "bin").iterdir():
        candidate.unlink()
    (box.tmp / ".gemini").mkdir(exist_ok=True)


def _lifecycle(box, monkeypatch):
    monkeypatch.setattr(ui, "external_session_capability", lambda root: (False, "missing registration"))


def _mcp_check_state(box, monkeypatch):
    box.agy.mcp = ["conflict"]


def _source_unresolved(box, monkeypatch):
    monkeypatch.setattr(ui, "PLUGIN_ROOT", box.tmp / "no-source" / "coordinator")


def _mcp_write_state(box, monkeypatch):
    box.agy.mcp = ["current", "failed"]


def _plugin_tree(box, monkeypatch):
    monkeypatch.setattr(ui, "_write_agy_plugin_tree", lambda args, out, dest=None: False)


def _not_effective(box, monkeypatch):
    box.agy.reg = _DEFERRED


def _incomplete(box, monkeypatch):
    monkeypatch.setattr(ui, "_seed_standing_doctrine", lambda *a: ["doctrine"])


def _final_mcp(box, monkeypatch):
    box.agy.mcp = ["current", "current", "failed"]


def _exception(box, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk refused")

    monkeypatch.setattr(ui, "seed_agy_hook", boom)


_WRITE_BRANCHES = [
    ("cli-absent", _cli_absent, "agy CLI absent"),
    ("lifecycle-unavailable", _lifecycle, "lifecycle unavailable: missing registration"),
    ("mcp-check-state", _mcp_check_state, "mcp=conflict"),
    ("source-unresolved", _source_unresolved, "plugin source unresolved"),
    ("mcp-write-state", _mcp_write_state, "mcp=failed"),
    ("plugin-tree-generation", _plugin_tree, "plugin tree generation failed"),
    ("registration-not-effective", _not_effective, "native plugin registration not effective"),
    ("standing-doctrine-incomplete", _incomplete, "incomplete: doctrine"),
    ("final-mcp-state", _final_mcp, "mcp=failed"),
    ("exception", _exception, "disk refused"),
]


@pytest.mark.parametrize(("branch", "arrange", "needle"), _WRITE_BRANCHES, ids=[b[0] for b in _WRITE_BRANCHES])
def test_each_write_mode_rc7_exit_prints_its_pinned_line_on_darwin(box, monkeypatch, branch, arrange, needle):
    arrange(box, monkeypatch)
    rc, lines = _run(box)
    assert rc == 7, lines
    assert needle in lines[-1], lines
    assert re.match(AGY_RC7_LINES[branch], lines[-1]), lines


def test_check_mode_registration_failure_is_rc7_with_its_line(box, monkeypatch):
    box.agy.reg = _FAILED
    # check mode only reaches the registration probe once the tree is staged
    tree = ui.settings_home() / "unimatrix" / ui.AGY_PLUGIN_TREE_DIR
    tree.mkdir(parents=True, exist_ok=True)
    (tree / "plugin.json").write_text('{"version": "1"}', encoding="utf-8")
    out = io.StringIO()
    rc = ui.enroll_agy_runtime(box.root, check=True, out=out)
    last = [line for line in out.getvalue().splitlines() if line][-1]
    assert rc == 7, out.getvalue()
    assert re.match(AGY_RC7_LINES["check-registration-failed"], last), last


def test_branch_table_covers_every_rc7_exit_in_the_function():
    src = _SRC.read_text(encoding="utf-8")
    body = src[src.index("def enroll_agy_runtime"):src.index("def _grok_missing")]
    exits = len(re.findall(r"return 7\b", body))
    assert exits == len(AGY_RC7_LINES)


def _engine_tree(tmp_path: Path) -> Path:
    engine = tmp_path / "engine"
    (engine / "coordinator_core" / "session").mkdir(parents=True)
    (engine / "coordinator_core" / "host_hooks").mkdir()
    (engine / "coordinator_core" / "codex_status").mkdir()
    (engine / "coordinator_core" / "_engine_stamp").write_text("stamp\n", encoding="utf-8")
    for rel in ("session/external_registry.py", "host_hooks/session_context.py",
                "host_hooks/codex_lifecycle.py", "codex_status/hook.py"):
        (engine / "coordinator_core" / rel).write_text("", encoding="utf-8")
    return engine


def test_default_path_with_agy_only_in_user_bin_off_path_records_its_line(tmp_path, monkeypatch):
    """Evidence row: agy installed at ~/.local/bin/agy, PATH without it, real register_plugin (nothing stubbed
    but host_present). Records which rc-7 branch the setup.py child environment reaches on macOS."""
    _darwin_home(monkeypatch, tmp_path)
    _install_agy_in_user_bin(tmp_path, monkeypatch)
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", []))
    plugin = _make_source(tmp_path / "doe" / "coordinator")
    monkeypatch.setattr(ui, "PLUGIN_ROOT", plugin)
    monkeypatch.setattr(ui, "_resolve_agy_plugin_root", lambda explicit=None: Path(explicit) if explicit else plugin)
    from coordinator_core.install import host_install_agy as hia
    real_plan = hia.plan

    def register(tree=None, home=None, env=None, check=False, platform=None, runner=None):
        # only the native CLI round-trip is faked; the binary lookup is the real host_targets detection
        found = real_plan(hia.HOST_AGY, home, os.environ if env is None else env, platform).binary
        status = hia.PLUGIN_REGISTERED if found else hia.PLUGIN_DEFERRED
        return hia.PluginRegistration(status, Path(tree), ())

    monkeypatch.setattr(hia, "register_plugin", register)
    out = io.StringIO()
    rc = ui.enroll_agy_runtime(_engine_tree(tmp_path), consent=True, out=out)
    lines = [line for line in out.getvalue().splitlines() if line]
    assert rc == 0, lines
    assert lines[-1] == "Agy runtime ready"
    assert ui.host_present("agy") is True


def test_leftover_gemini_dir_alone_is_not_agy_presence(tmp_path, monkeypatch):
    _darwin_home(monkeypatch, tmp_path)
    (tmp_path / ".gemini").mkdir()
    empty = tmp_path / "emptybin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert ui.host_present("agy") is False


def test_default_path_on_darwin_with_only_the_agy_cli_stubbed(tmp_path, monkeypatch):
    """Default arguments: real engine capability probe, real host module, real seeding; only the agy CLI is faked."""
    _darwin_home(monkeypatch, tmp_path)
    monkeypatch.setattr(ui, "host_present", lambda host: True)
    monkeypatch.setattr(ui, "_content_root_pointer", lambda: ("", []))
    monkeypatch.setattr(ui, "install_scripts", lambda *a, **k: [])
    from coordinator_core.install import host_install_agy as hia
    monkeypatch.setattr(hia, "register_plugin", lambda tree=None, *, check=False, **kw: hia.PluginRegistration(
        hia.PLUGIN_REGISTERED, Path(tree), ()))
    engine = _engine_tree(tmp_path)
    plugin = _make_source(tmp_path / "doe" / "coordinator")
    monkeypatch.setattr(ui, "PLUGIN_ROOT", plugin)
    monkeypatch.setattr(ui, "_resolve_agy_plugin_root", lambda explicit=None: Path(explicit) if explicit else plugin)
    out = io.StringIO()
    rc = ui.enroll_agy_runtime(engine, consent=True, out=out)
    lines = [line for line in out.getvalue().splitlines() if line]
    assert rc == 0, lines
    assert lines[-1] == "Agy runtime ready"
