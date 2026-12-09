"""On win32 a codex write stage runs only on a proven root, with the unelevated sandbox forced; elsewhere nothing changes."""
from __future__ import annotations

import json
import types

import pytest

from coordinator_core.codex_runner import sandbox_preflight as sp
from coordinator_core.codex_runner import workflow
from coordinator_core.ops.dispatch_emit import family_invoke as fi
from coordinator_core.ops.dispatch_emit import family_invoke_record as fir
from coordinator_core.ops.dispatch_emit import stage_family

OVERRIDE = 'windows.sandbox="unelevated"'


@pytest.fixture(autouse=True)
def _session_env(monkeypatch):
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "env-sid")


def _prove(root):
    rec = root / sp.PROVEN_ROOTS_RELPATH
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps([str(root.absolute())]), encoding="utf-8")


def _setup(tmp_path, monkeypatch, config):
    (tmp_path / "a.txt").write_text("old", encoding="utf-8")
    (tmp_path / "brief.md").write_text("do it", encoding="utf-8")
    home = tmp_path / "codexhome"
    home.mkdir()
    (home / "config.toml").write_text(config, encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(home))
    from coordinator_core.codex_runner import resolve
    from coordinator_core.warm import sandboxed_spawn

    monkeypatch.setattr(sandboxed_spawn, "caller_is_sandboxed", lambda: False)
    monkeypatch.setattr(workflow, "_environment", lambda: {"PATH": "p"})
    monkeypatch.setattr(resolve, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(resolve, "resolve_codex", lambda **kw: ["codex"])
    monkeypatch.setattr("coordinator_core.codex_runner.codex_spawn_env.check_pwsh_launchable", lambda env: None)


def _admit(monkeypatch, seen, exc=None):
    def admitted(argv, prompt, *, env, repo_root, stdout, stderr, timeout_s, **kw):
        seen.update(argv=argv, timeout_s=timeout_s)
        if exc:
            raise exc
        stdout.write(b'{"type":"thread.started","model":"gpt-x"}\n')
        (repo_root / "a.txt").write_text("by codex", encoding="utf-8")
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(workflow, "_run_admitted", admitted)


def _run(tmp_path, stage="write"):
    return fi.invoke(tmp_path, "r1", "C1", "codex", stage, "brief.md", ["a.txt"])


@pytest.mark.parametrize("config", ['[windows]\nsandbox = "elevated"\n', '[windows]\nsandbox = "unelevated"\n'])
def test_proven_root_write_runs_codex_with_the_unelevated_override_whatever_the_config_says(tmp_path, monkeypatch, config):
    monkeypatch.setattr(fi.sys, "platform", "win32")
    _setup(tmp_path, monkeypatch, config)
    _prove(tmp_path)
    seen: dict = {}
    _admit(monkeypatch, seen)
    out = _run(tmp_path)
    argv = seen["argv"]
    assert out["family_authored"] is True and (tmp_path / "a.txt").read_text(encoding="utf-8") == "by codex"
    assert argv[argv.index(OVERRIDE) - 1] == "-c" and argv.count(OVERRIDE) == 1
    assert seen["timeout_s"] == fi._WIN32_WRITE_TIMEOUT_S < fi._TIMEOUT_S
    assert "elevated" not in " ".join(a for a in argv if a != OVERRIDE)


def test_unproven_root_write_falls_back_naming_the_root_and_spawns_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(fi.sys, "platform", "win32")
    _setup(tmp_path, monkeypatch, '[windows]\nsandbox = "elevated"\n')
    seen: dict = {}
    _admit(monkeypatch, seen)
    out = _run(tmp_path)
    assert not seen and out["family_authored"] is False and out["verdict"] == "FAILED"
    reason = out["blocked_reason"]
    assert str(tmp_path.absolute()) in reason and "fallback to claude" in reason and sp.PROVE_COMMAND in reason
    assert "S0" not in reason and "hangs" not in reason
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "old"
    assert fir.read(tmp_path, "r1", "C1")[0]["exit_code"] == 1


def test_proven_root_timeout_is_a_failed_result_recording_fallback_and_defect(tmp_path, monkeypatch):
    monkeypatch.setattr(fi.sys, "platform", "win32")
    _setup(tmp_path, monkeypatch, '[windows]\nsandbox = "unelevated"\n')
    _prove(tmp_path)
    _admit(monkeypatch, {}, exc=workflow.AgentFailed("worker deadline reworded"))
    ticks = iter([0.0, float(fi._WIN32_WRITE_TIMEOUT_S)])
    monkeypatch.setattr(fi, "_monotonic", lambda: next(ticks))
    out = _run(tmp_path)
    assert out["family_authored"] is False and out["verdict"] == "FAILED"
    assert "fallback to claude" in out["blocked_reason"] and "defect" in out["blocked_reason"]
    assert fir.read(tmp_path, "r1", "C1")[0]["exit_code"] == 1


def test_a_non_timeout_agent_failure_on_a_proven_root_is_not_relabelled(tmp_path, monkeypatch):
    monkeypatch.setattr(fi.sys, "platform", "win32")
    _setup(tmp_path, monkeypatch, '[windows]\nsandbox = "unelevated"\n')
    _prove(tmp_path)
    _admit(monkeypatch, {}, exc=workflow.AgentFailed("Workflow memory admission refused: x timed out"))
    ticks = iter([0.0, 1.0])
    monkeypatch.setattr(fi, "_monotonic", lambda: next(ticks))
    out = _run(tmp_path)
    assert "defect" not in out["blocked_reason"] and "admission refused" in out["blocked_reason"]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_non_win32_write_runs_codex_without_the_override_and_with_the_full_timeout(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(fi.sys, "platform", platform)
    _setup(tmp_path, monkeypatch, '[windows]\nsandbox = "elevated"\n')
    seen: dict = {}
    _admit(monkeypatch, seen)
    assert _run(tmp_path)["family_authored"] is True
    assert OVERRIDE not in seen["argv"] and seen["timeout_s"] == fi._TIMEOUT_S


def test_win32_read_stage_runs_codex_without_the_override_on_an_unproven_root(tmp_path, monkeypatch):
    monkeypatch.setattr(fi.sys, "platform", "win32")
    _setup(tmp_path, monkeypatch, '[windows]\nsandbox = "elevated"\n')
    seen: dict = {}
    _admit(monkeypatch, seen)
    assert _run(tmp_path, stage="scout")["family_authored"] is True
    assert OVERRIDE not in seen["argv"] and seen["timeout_s"] == fi._TIMEOUT_S


def test_resolve_for_stage_win32_write_needs_a_proven_root(tmp_path, monkeypatch):
    monkeypatch.setattr(stage_family.sys, "platform", "win32")
    family, reason = stage_family.resolve_for_stage("codex", "write", str(tmp_path))
    assert family == stage_family.FALLBACK and str(tmp_path) in reason and "S0" not in reason
    assert stage_family.resolve_for_stage("codex", "write")[0] == stage_family.FALLBACK
    _prove(tmp_path)
    assert stage_family.resolve_for_stage("codex", "write", str(tmp_path)) == ("codex", None)


@pytest.mark.parametrize("stage", ["scout", "research", "review"])
def test_win32_read_only_codex_stage_still_resolves_to_codex(monkeypatch, stage):
    monkeypatch.setattr(stage_family.sys, "platform", "win32")
    assert stage_family.resolve_for_stage("codex", stage) == ("codex", None)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_non_win32_write_stage_keeps_codex(monkeypatch, platform):
    monkeypatch.setattr(stage_family.sys, "platform", platform)
    assert stage_family.resolve_for_stage("codex", "write") == ("codex", None)


@pytest.mark.parametrize("family", ["agy", "grok"])
def test_win32_write_stage_of_another_family_is_untouched(monkeypatch, family):
    monkeypatch.setattr(stage_family.sys, "platform", "win32")
    assert stage_family.resolve_for_stage(family, "write") == (family, None)


def test_unknown_family_still_raises(monkeypatch):
    monkeypatch.setattr(stage_family.sys, "platform", "win32")
    with pytest.raises(ValueError):
        stage_family.resolve_for_stage("gemini", "write")
