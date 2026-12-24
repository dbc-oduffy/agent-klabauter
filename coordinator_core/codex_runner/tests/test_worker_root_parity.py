"""A codex worker's plugin root equals the bare resolvers' root, driven through the real projection chain.

Each scenario builds one tmp box (a breadcrumb naming the 0.1.10 cache, a 0.1.13 cache the registry installs, a DoE
checkout the machine registry names) and runs a fresh interpreter over it with the real, unstubbed chain:
`shape_codex_child_launch` -> `live_plugin_root` -> the installer's `doctrine_root` -> `_record_projection` -> the child
env, plus `codex.worker_root_readback`, `resolve_content_root_explained` and `install.content_root_resolve`. The shell
resolver `coordinator/lib/resolve-coordinator-clone.py --content-root` runs as its own subprocess (only its per-machine
engine-root bootstrap is replaced).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.complete

REPO = Path(__file__).resolve().parents[3]
SHELL_RESOLVER = REPO / "coordinator" / "lib" / "resolve-coordinator-clone.py"
_SKILLS = tuple(f"skill{i}" for i in range(10))

_DRIVER = r"""
import json, os, sys
from pathlib import Path

sys.path.insert(0, os.environ["PARITY_REPO"])
scenario = json.loads(os.environ["PARITY_SCENARIO"])
out = {}

from coordinator_core.ops import codex_worker_root_readback as rb
from coordinator_core.codex_runner import codex_spawn_env as cse

if scenario.get("bypass_judge"):
    cse.judge_plugin_root = lambda root, **kw: (True, "bypassed-for-control")

pin = scenario.get("pin") or None
ambient = scenario.get("ambient")
out["modules_loaded_before_readback"] = "_codex_spawn_env_installer" in sys.modules
cold = rb.readback(pin)
out["readback_cold"] = cold
out["installer_loaded_after_readback"] = "_codex_spawn_env_installer" in sys.modules
warm = rb.readback(pin)
out["readback_warm"] = warm

from coordinator_core.ops.workflow_fire.headless_agents import compose_launch_env

child = compose_launch_env("codex")
if ambient:
    child["CLAUDE_PLUGIN_ROOT"] = ambient
else:
    child.pop("CLAUDE_PLUGIN_ROOT", None)
child.pop("COORDINATOR_ROOT", None)
before = sorted(str(p) for p in Path(os.environ["PARITY_RUN"]).rglob("*"))
out["readback_with_ambient"] = rb.readback(pin, child_env=dict(child))
after = sorted(str(p) for p in Path(os.environ["PARITY_RUN"]).rglob("*"))
out["readback_wrote_files"] = before != after

projections = []
env = cse.shape_codex_child(
    dict(child),
    writable_root=os.environ["PARITY_RUN"],
    environ={"CODEX_HOME": os.environ["PARITY_REAL_CODEX"]},
    plugin_root=Path(pin) if pin else None,
    projection_out=projections,
)
p = projections[0]
out["launch"] = {
    "status": p.status, "reason": p.reason, "root": p.root, "rung": p.rung,
    "manifest_hash": p.manifest_hash, "candidates": list(p.candidates),
    "child_claude_plugin_root": env.get("CLAUDE_PLUGIN_ROOT"),
    "projection_env": env.get("COORDINATOR_SKILLS_PROJECTION"),
}
records = list(Path(env["CODEX_HOME"]).glob("skills-projection.*.json"))
out["record"] = json.loads(records[0].read_text(encoding="utf-8")) if records else None
out["child_env"] = {k: env[k] for k in ("CLAUDE_PLUGIN_ROOT",) if k in env}
print("PARITY-JSON:" + json.dumps(out))
"""

_CHILD_PROBE = r"""
import json, os, sys
sys.path.insert(0, os.environ["PARITY_REPO"])
from coordinator_core.ops.content_root_resolve import resolve_plugin_content_root_explained
from coordinator_core.resolve_coordinator_clone import resolve_content_root_explained

path, inner, why, rejected = resolve_content_root_explained()
print("PARITY-JSON:" + json.dumps({
    "content_root": path, "inner_rung": inner, "why": why,
    "op": resolve_plugin_content_root_explained(),
}))
"""


_SHELL_WRAPPER = r"""
import os, runpy, sys, types
sys.path.insert(0, os.environ["PARITY_REPO"])
stub = types.ModuleType("cc_invoke")
stub.require_dispatch_engine_on_path = lambda: os.environ["PARITY_REPO"]
sys.modules["cc_invoke"] = stub
script = sys.argv[1]
sys.argv = [script] + sys.argv[2:]
runpy.run_path(script, run_name="__main__")
"""


def _git_blob(text: str) -> str:
    data = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _plugin_root(root: Path, *, gate_note: str = "") -> Path:
    """A plugin root listing ten core skills whose manifest pins them; `gate_note` makes its manifest bytes differ."""
    files = {f"skills/{n}/SKILL.md": f"{n}\n" for n in _SKILLS}
    files["skills/codex-core-skills.txt"] = "# core\n" + "".join(f"{n}\n" for n in _SKILLS)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="")
    paths = {rel: _git_blob(text) for rel, text in files.items()}
    manifest: dict[str, Any] = {"schema": 1, "paths": paths}
    if gate_note:
        manifest["note"] = gate_note
    (root / ".coordinator").mkdir(exist_ok=True)
    (root / ".coordinator" / "expected-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


class Box:
    """One tmp machine: home with a stale breadcrumb, a newer registered cache, a registered DoE checkout."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.home = tmp / "home"
        self.claude = self.home / ".claude"
        cache = self.claude / "plugins" / "cache" / "agent-coordinator" / "coordinator"
        self.old = _plugin_root(cache / "0.1.10", gate_note="0.1.10: no evidence verb")
        self.new = _plugin_root(cache / "0.1.13")
        self.checkout_tree = tmp / "coordinator-content-repo"
        self.checkout = _plugin_root(self.checkout_tree / "coordinator")
        (self.checkout_tree / ".coordinator-dev-repo").write_text("", encoding="utf-8")
        self.run = tmp / "run"
        self.run.mkdir()
        self.real_codex = tmp / "real-codex"
        self.real_codex.mkdir()
        self.settings = tmp / "settings"
        self.registry = tmp / "registry"
        self.registry.mkdir()
        self.settings.mkdir()
        (self.registry / "registry.toml").write_text(
            f'"repos.content_root" = {json.dumps(str(self.checkout_tree))}\n'
            f'"plugin.mirrors.coordinator-claude.live_path" = {json.dumps(str(self.checkout))}\n',
            encoding="utf-8",
        )
        registry = {"plugins": {"coordinator@agent-coordinator": [{"version": "0.1.13", "installPath": str(self.new)}]}}
        (self.claude / "plugins" / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")
        (self.claude / ".coordinator-plugin-root").write_bytes(str(self.old).encode() + b"\r\n")

    def env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "COORDINATOR_", "MACHINE_LOCAL_"))}
        env.update(
            HOME=str(self.home), USERPROFILE=str(self.home), CLAUDE_HOME=str(self.home),
            COORDINATOR_SETTINGS_HOME=str(self.settings), MACHINE_LOCAL_REGISTRY_DIR=str(self.registry),
            PARITY_REPO=str(REPO), PARITY_RUN=str(self.run), PARITY_REAL_CODEX=str(self.real_codex),
        )
        env.update(extra)
        return env

    def run_py(self, code: str, env: dict[str, str]) -> dict[str, Any]:
        done = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=300,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lines = [ln for ln in done.stdout.splitlines() if ln.startswith("PARITY-JSON:")]
        assert lines, f"no result (exit {done.returncode})\nstdout:\n{done.stdout}\nstderr:\n{done.stderr}"
        return json.loads(lines[-1][len("PARITY-JSON:"):])

    def scenario(self, *, pin: Path | None = None, ambient: Path | None = None, bypass_judge: bool = False) -> dict[str, Any]:
        spec = {"pin": str(pin) if pin else "", "ambient": str(ambient) if ambient else "", "bypass_judge": bypass_judge}
        return self.run_py(_DRIVER, self.env(PARITY_SCENARIO=json.dumps(spec)))

    def bare(self) -> dict[str, Any]:
        """The unbound EM resolvers: no CLAUDE_PLUGIN_ROOT, no pin."""
        return self.run_py(_CHILD_PROBE, self.env())

    def shell_resolver(self) -> str:
        """`resolve-coordinator-clone --content-root` run as its own process; only the engine-root bootstrap
        (`cc_invoke.require_dispatch_engine_on_path`, gated per machine) is replaced, never the resolver ladder."""
        done = subprocess.run(
            [sys.executable, "-c", _SHELL_WRAPPER, str(SHELL_RESOLVER), "--content-root"], env=self.env(),
            capture_output=True, text=True, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def gate(self, root: Path) -> str:
        return _git_blob((root / ".coordinator" / "expected-manifest.json").read_text(encoding="utf-8"))


def _same(a: object, b: object) -> bool:
    return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))


def _parity(box: Box, result: dict[str, Any], bare_root: str) -> bool:
    """The launch's child root, the readback's child root and the bare resolver's root are one root with one gate."""
    launch, back = result["launch"], result["readback_with_ambient"]
    child = launch["child_claude_plugin_root"]
    return bool(
        child
        and _same(child, bare_root)
        and _same(child, back["child_claude_plugin_root"] or "")
        and launch["manifest_hash"] == box.gate(Path(bare_root))
    )


class NoCheckoutBox(Box):
    """A machine with no DoE checkout and no registry.toml entries: a breadcrumb naming the 0.1.13 cache while the
    user-scope registry installs 0.1.14 under agent-coordinator."""

    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        shutil.rmtree(self.checkout_tree)
        (self.registry / "registry.toml").write_text("", encoding="utf-8")
        cache = self.claude / "plugins" / "cache" / "agent-coordinator" / "coordinator"
        self.stale = self.new
        self.installed = _plugin_root(cache / "0.1.14")
        registry = {
            "plugins": {
                "coordinator@agent-coordinator": [{"scope": "user", "version": "0.1.14", "installPath": str(self.installed)}]
            }
        }
        (self.claude / "plugins" / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")
        (self.claude / ".coordinator-plugin-root").write_bytes(str(self.stale).encode() + b"\r\n")
        self.source_mode = "oss"
        self.pinned_tree = tmp / "pinned-checkout"
        self.pinned = _plugin_root(self.pinned_tree / "coordinator")
        (self.pinned_tree / ".coordinator-dev-repo").write_text("", encoding="utf-8")


    def env(self, **extra: str) -> dict[str, str]:
        """No checkout means no dev marker, so the source mode is the OSS one a marketplace install resolves to."""
        return super().env(COORDINATOR_SOURCE_MODE=self.source_mode, **extra)


class FreshBreadcrumbBox(Box):
    """A configured checkout plus a fresh, trusted 0.1.14 cache that both the breadcrumb and the registry name."""

    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        cache = self.claude / "plugins" / "cache" / "agent-coordinator" / "coordinator"
        self.fresh = _plugin_root(cache / "0.1.14")
        registry = {
            "plugins": {"coordinator@agent-coordinator": [{"scope": "user", "version": "0.1.14", "installPath": str(self.fresh)}]}
        }
        (self.claude / "plugins" / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")
        (self.claude / ".coordinator-plugin-root").write_bytes(str(self.fresh).encode() + b"\r\n")


@pytest.fixture
def fresh(tmp_path: Path) -> FreshBreadcrumbBox:
    return FreshBreadcrumbBox(tmp_path)


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


@pytest.fixture
def nobox(tmp_path: Path) -> NoCheckoutBox:
    return NoCheckoutBox(tmp_path)


def test_case_a_stale_breadcrumb_with_newer_registry_projects_the_bare_resolvers_root(box: Box) -> None:
    bare = box.bare()
    result = box.scenario()
    assert _same(bare["content_root"], box.checkout)
    assert _same(box.shell_resolver(), box.checkout)
    assert _same(bare["op"]["path"], bare["content_root"])
    assert bare["op"]["inner_rung"] and bare["op"]["why"]
    launch = result["launch"]
    assert launch["status"] == "projected"
    assert not _same(launch["child_claude_plugin_root"], box.old)
    assert _parity(box, result, bare["content_root"])
    assert launch["manifest_hash"] == box.gate(box.checkout) != box.gate(box.old)
    deferred = [c for c in launch["candidates"] if c.startswith("live_root|") and "|deferred:" in c]
    assert deferred and str(box.old) in deferred[0]
    assert result["record"]["candidates"] == launch["candidates"]
    assert launch["rung"] != "live_root"


def test_case_a_readback_names_the_launch_root_rung_and_why_in_a_cold_and_a_warm_process(box: Box) -> None:
    result = box.scenario()
    cold, warm, launch = result["readback_cold"], result["readback_warm"], result["launch"]
    assert result["modules_loaded_before_readback"] is False
    assert result["installer_loaded_after_readback"] is True
    assert result["readback_wrote_files"] is False
    for back in (cold, warm, result["readback_with_ambient"]):
        assert back["ok"] is True and _same(back["root"], launch["root"]) and back["rung"] == launch["rung"]
        assert _same(back["child_claude_plugin_root"], launch["child_claude_plugin_root"])
        stale = [c for c in back["candidates"] if c["rung"] == "live_root" and c["outcome"] == "deferred"]
        assert stale and "configured checkout" in stale[0]["reason"]
    assert cold["trail"] == warm["trail"]


def test_case_b_fire_pinned_checkout_wins_over_a_stale_breadcrumb(box: Box) -> None:
    result = box.scenario(pin=box.checkout)
    bare = box.bare()
    launch = result["launch"]
    assert launch["status"] == "projected" and launch["rung"] == "plugin_root"
    assert _same(launch["child_claude_plugin_root"], box.checkout)
    assert _parity(box, result, bare["content_root"])
    for back in (result["readback_cold"], result["readback_warm"], result["readback_with_ambient"]):
        assert back["rung"] == "plugin_root" and _same(back["child_claude_plugin_root"], box.checkout)
        assert _same(back["pinned_root"], box.checkout)


def test_case_b_pin_wins_over_a_stale_ambient_child_root_in_readback_and_launch(box: Box) -> None:
    result = box.scenario(pin=box.checkout, ambient=box.old)
    launch, back = result["launch"], result["readback_with_ambient"]
    assert launch["status"] == back["status"] == "projected"
    assert launch["rung"] == back["rung"] == "plugin_root"
    assert _same(launch["child_claude_plugin_root"], box.checkout)
    assert _same(back["child_claude_plugin_root"], box.checkout)
    assert any(c.startswith(f"CLAUDE_PLUGIN_ROOT|{box.old}|rejected:older-than-installed") for c in launch["candidates"])
    assert launch["candidates"] == back["trail"]


def test_case_b_pin_against_a_trusted_differing_ambient_root_is_root_split_in_readback_and_launch(box: Box) -> None:
    result = box.scenario(pin=box.checkout, ambient=box.new)
    launch, back = result["launch"], result["readback_with_ambient"]
    assert launch["status"] == back["status"] == "root-split"
    assert back["ok"] is False and back["child_claude_plugin_root"] is None
    assert launch["child_claude_plugin_root"] is None
    assert launch["projection_env"].startswith("skills-projection-root-split")


def test_case_c_bare_resolvers_agree_before_any_projection(box: Box) -> None:
    bare = box.bare()
    assert _same(bare["content_root"], box.checkout) and bare["inner_rung"] == "registry_live_path"
    assert _same(bare["op"]["path"], box.checkout) and bare["op"]["rung"] == "content-ladder"
    assert bare["op"]["inner_rung"] == "registry_live_path" and bare["op"]["why"]
    assert _same(box.shell_resolver(), bare["content_root"])
    assert not box.run.exists() or not any(box.run.iterdir())


def test_a_resolver_that_alone_is_right_fails_the_parity_assertion(nobox: NoCheckoutBox) -> None:
    """Negative control: with the projection's judge bypassed, the child takes the stale 0.1.13 breadcrumb cache while
    the bare resolver still names the installed 0.1.14 cache, and `_parity` reports the split."""
    result = nobox.scenario(bypass_judge=True)
    bare = nobox.bare()
    assert _same(bare["content_root"], nobox.installed)
    assert _same(result["launch"]["child_claude_plugin_root"], nobox.stale)
    assert not _same(result["launch"]["child_claude_plugin_root"], bare["content_root"])
    assert not _parity(nobox, result, bare["content_root"])


def test_the_session_start_writer_never_perpetuates_the_stale_projected_root(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import session_start_write_plugin_root_breadcrumb as hook

    breadcrumb = box.claude / ".coordinator-plugin-root"
    original = breadcrumb.read_bytes()
    assert original.endswith(b"\r\n")
    for key in ("CLAUDE_HOME", "CLAUDE_CONFIG_DIR", "USERPROFILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(box.home))
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(box.old))
    hook._handler({})
    assert breadcrumb.read_bytes() == original

    opened: list[dict[str, Any]] = []
    real_fdopen = os.fdopen

    def recording_fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
        opened.append(kwargs)
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(hook.os, "fdopen", recording_fdopen)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(box.new))
    hook._handler({})
    assert breadcrumb.read_bytes() == (box.new.as_posix() + "\n").encode()
    assert opened and opened[-1].get("newline") == "\n"


def test_case_d_no_checkout_stale_breadcrumb_with_registry_install_resolves_the_installed_cache(nobox: NoCheckoutBox) -> None:
    result = nobox.scenario()
    bare = nobox.bare()
    launch = result["launch"]
    assert launch["status"] == "projected" and launch["rung"] == "registry_install"
    assert _same(launch["child_claude_plugin_root"], nobox.installed)
    assert _same(bare["content_root"], nobox.installed) and bare["inner_rung"] == "registry_install"
    assert _same(bare["op"]["path"], nobox.installed)
    assert _parity(nobox, result, bare["content_root"])
    for back in (result["readback_cold"], result["readback_warm"], result["readback_with_ambient"]):
        assert back["ok"] is True and back["rung"] == "registry_install"
        assert _same(back["root"], nobox.installed) and _same(back["child_claude_plugin_root"], nobox.installed)
    assert result["readback_cold"]["trail"] == result["readback_warm"]["trail"]
    rejected = [c for c in launch["candidates"] if c.startswith("live_root|") and "rejected:older-than-installed" in c]
    assert rejected and str(nobox.stale) in rejected[0]


def test_case_d2_an_explicit_pin_keeps_the_plugin_root_rung_over_the_registry_install(nobox: NoCheckoutBox) -> None:
    result = nobox.scenario(pin=nobox.pinned)
    launch = result["launch"]
    assert launch["status"] == "projected" and launch["rung"] == "plugin_root"
    assert _same(launch["child_claude_plugin_root"], nobox.pinned)
    for back in (result["readback_cold"], result["readback_warm"], result["readback_with_ambient"]):
        assert back["rung"] == "plugin_root" and _same(back["child_claude_plugin_root"], nobox.pinned)


def test_case_e_fresh_trusted_breadcrumb_defers_to_the_configured_checkout_in_launch_readback_and_bare(fresh: FreshBreadcrumbBox) -> None:
    result = fresh.scenario()
    bare = fresh.bare()
    launch = result["launch"]
    assert _same(bare["content_root"], fresh.checkout)
    assert _same(bare["op"]["path"], fresh.checkout)
    assert _same(fresh.shell_resolver(), fresh.checkout)
    assert launch["status"] == "projected" and launch["rung"] == "content_root"
    assert _same(launch["child_claude_plugin_root"], fresh.checkout)
    assert _parity(fresh, result, bare["content_root"])
    for back in (result["readback_cold"], result["readback_warm"], result["readback_with_ambient"]):
        assert back["ok"] is True and back["rung"] == "content_root"
        assert _same(back["root"], fresh.checkout) and _same(back["child_claude_plugin_root"], fresh.checkout)
        deferred = [c for c in back["candidates"] if c["rung"] == "live_root" and c["outcome"] == "deferred"]
        assert deferred and _same(deferred[0]["root"], fresh.fresh) and deferred[0]["reason"]
    assert any(c.startswith("live_root|") and "|deferred:" in c for c in launch["candidates"])
