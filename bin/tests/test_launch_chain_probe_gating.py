"""
bin/tests/test_launch_chain_probe_gating.py

Regression guard for `agent-klabauter.launch.shim_chain`'s gating contract.

The probe sets `required` PER RESULT, and both halves of that are load-bearing:

- Real failures (shim absent, wrong shell dialect) return `required=True` so
  `--step-zero` exits 1. On a box that HAS this launch chain, a shim that cannot
  define `claude()` means every session runs without the coordinator plugin.
  An install that ends by calling itself healthy is the exact failure the probe
  exists to end — it is what happened on 2026-08-14.

- The SKIP paths (a released install, which ships neither the shim nor its template; no content root resolves — the marketplace population, which never
  has this chain; or a cloud/headless box, where the harness launches sessions and
  no interactive shell exists to carry one, pre-rename repo issue #29) return
  `required=False`. A skipped REQUIRED probe reduces to
  DEGRADED in `_local_reduce_overall`, so a blanket `required=True` would degrade
  every marketplace install for lacking something it should not have.

Collapsing either half is a silent regression: flipping failures to
`required=False` makes the probe advisory again and the install self-certifies;
flipping the skip to `required=True` degrades installs that are fine. Neither
shows up as a test failure anywhere else.

Spec backlink: docs/reference/interactive-launch-chain.md.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = [pytest.mark.cadence]

_REPO_ROOT = Path(__file__).parent.parent.parent.resolve()
_BIN_PROBE = _REPO_ROOT / "bin" / "agent-klabauter-doctor-probe.py"


def _require_module() -> ModuleType:
    if not _BIN_PROBE.exists():
        pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")
    key = "agent_klabauter_doctor_probe_launch_chain_unit"
    spec = importlib.util.spec_from_file_location(key, _BIN_PROBE)
    if spec is None or spec.loader is None:
        pytest.skip("bin/agent-klabauter-doctor-probe.py not importable")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:  # pragma: no cover - environment-dependent
        sys.modules.pop(key, None)
        pytest.skip("bin/agent-klabauter-doctor-probe.py not importable")
    return mod


@pytest.fixture
def probe_env(tmp_path, monkeypatch):
    """A sandboxed CLAUDE_HOME with a resolvable content root."""
    shell_dir = tmp_path / ".claude" / "shell"
    shell_dir.mkdir(parents=True)
    content = tmp_path / "content"
    (content / "coordinator").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("MACHINE_LOCAL_REPOS_CONTENT_ROOT", str(content))
    _pin_locality(monkeypatch, "attended")
    return shell_dir


def _ship_template(content: Path) -> None:
    import os

    shell = content / "coordinator" / "templates" / "shell"
    shell.mkdir(parents=True)
    (shell / f"claude-author-shim.{'ps1' if os.name == 'nt' else 'sh'}.tmpl").write_text("x", encoding="utf-8")


def _no_registered_owner(monkeypatch) -> None:
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)


def _pin_locality(monkeypatch, call: str) -> None:
    import coordinator_core.env_locality as el

    monkeypatch.setattr(el, "locality", lambda *a, **k: el.Locality(call, "certain", "test", call))


def _shim_path(mod, shell_dir: Path) -> Path:
    import os

    return shell_dir / ("claude-author-shim.ps1" if os.name == "nt" else "claude-author-shim.sh")


def _healthy_body() -> str:
    import os

    return (
        "function claude {\n  & claude-author\n}\n"
        if os.name == "nt"
        else "claude() {\n  claude-author \"$@\"\n}\n"
    )


def _wrong_dialect_body() -> str:
    import os

    return "claude() {\n  echo bash\n}\n" if os.name == "nt" else "function claude {\n  x\n}\n"


def test_absent_shim_gates(probe_env, tmp_path):
    mod = _require_module()
    _ship_template(tmp_path / "content")
    _shim_path(mod, probe_env).unlink(missing_ok=True)

    r = mod._run_probe_launch_chain()

    assert r.required is True, "an absent shim must gate — every session loses coordinator"
    assert r.skipped is False
    assert mod._local_reduce_overall([r]) in (mod._DEGRADED, mod._BROKEN)


def test_absent_shim_skips_when_no_owner_ships_the_template(probe_env, monkeypatch):
    mod = _require_module()
    _no_registered_owner(monkeypatch)

    r = mod._run_probe_launch_chain()

    assert r.skipped is True
    assert r.required is False
    assert mod._local_reduce_overall([r]) == mod._INFO


def test_wrong_dialect_shim_gates(probe_env):
    mod = _require_module()
    _shim_path(mod, probe_env).write_text(_wrong_dialect_body(), encoding="utf-8")

    r = mod._run_probe_launch_chain()

    assert r.status == mod._BROKEN
    assert r.required is True, "a wrong-dialect shim must gate — claude() is never defined"
    assert r.skipped is False


def test_healthy_shim_passes(probe_env):
    mod = _require_module()
    _shim_path(mod, probe_env).write_text(_healthy_body(), encoding="utf-8")

    r = mod._run_probe_launch_chain()

    assert r.status == mod._PASS
    assert mod._local_reduce_overall([r]) == mod._PASS


def test_no_content_root_skips_without_degrading(probe_env, monkeypatch):
    mod = _require_module()
    import coordinator_core.content_root as cr

    monkeypatch.setattr(cr, "read_content_root", lambda: "")

    r = mod._run_probe_launch_chain()

    assert r.skipped is True
    assert r.required is False, (
        "a skipped REQUIRED probe reduces to DEGRADED — this would degrade every "
        "install that legitimately has no content root"
    )
    assert mod._local_reduce_overall([r]) == mod._INFO


def test_cloud_box_skips_without_gating(probe_env, monkeypatch):
    mod = _require_module()
    _shim_path(mod, probe_env).unlink(missing_ok=True)
    _pin_locality(monkeypatch, "cloud")

    r = mod._run_probe_launch_chain()

    assert r.skipped is True
    assert r.required is False
    assert mod._local_reduce_overall([r]) == mod._INFO


def test_no_claude_host_skips_without_gating(tmp_path, monkeypatch):
    mod = _require_module()
    content = tmp_path / "content"
    (content / "coordinator").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("MACHINE_LOCAL_REPOS_CONTENT_ROOT", str(content))
    monkeypatch.setenv("PATH", str(tmp_path / "emptybin"))
    _pin_locality(monkeypatch, "attended")

    r = mod._run_probe_launch_chain()

    assert r.skipped is True
    assert r.required is False
    assert mod._local_reduce_overall([r]) == mod._INFO


def test_remediation_names_flat_checkout_paths(probe_env, tmp_path):
    mod = _require_module()
    content = tmp_path / "content"
    tmpl_dir = content / "templates" / "shell"
    tmpl_dir.mkdir(parents=True)
    suffix = "ps1" if __import__("os").name == "nt" else "sh"
    (tmpl_dir / f"claude-author-shim.{suffix}.tmpl").write_text("x", encoding="utf-8")
    (content / "bin").mkdir()
    (content / "bin" / "gen-claude-author-shim.py").write_text("", encoding="utf-8")
    _shim_path(mod, probe_env).unlink(missing_ok=True)

    r = mod._run_probe_launch_chain()

    assert r.required is True
    assert str(tmpl_dir / f"claude-author-shim.{suffix}.tmpl") in r.remediation
    assert str(content / "bin" / "gen-claude-author-shim.py") in r.remediation


def test_suspect_locality_still_gates(probe_env, tmp_path, monkeypatch):
    mod = _require_module()
    _ship_template(tmp_path / "content")
    _shim_path(mod, probe_env).unlink(missing_ok=True)
    _pin_locality(monkeypatch, "suspect")

    r = mod._run_probe_launch_chain()

    assert r.required is True
    assert r.skipped is False


def test_missing_shim_uses_engine_generator_and_registered_owner_template(probe_env, tmp_path, monkeypatch):
    import os
    from coordinator_core import machine_resolver

    mod = _require_module()
    suffix = "ps1" if os.name == "nt" else "sh"
    owner = tmp_path / "owner checkout"
    template = owner / "coordinator" / "templates" / "shell" / f"claude-author-shim.{suffix}.tmpl"
    template.parent.mkdir(parents=True)
    template.write_text(_healthy_body(), encoding="utf-8")
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: (
        str(owner) if key == "engine.working_repos.content_root" else None
    ))
    result = mod._run_probe_launch_chain()
    generator = _REPO_ROOT / "coordinator" / "bin" / "gen-claude-author-shim.py"
    assert generator.is_file()
    assert result.required
    assert str(generator) in result.remediation
    assert str(template) in result.remediation
    assert result.data["template_path"] == str(template)
