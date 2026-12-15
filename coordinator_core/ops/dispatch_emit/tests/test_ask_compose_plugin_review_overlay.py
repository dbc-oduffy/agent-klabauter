"""Compose's review vocabulary includes installed plugins' overlay signals, base signals unchanged."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import plugin_review_overlay as overlay
from coordinator_core.ops.dispatch_emit.ask_compose import load_review_signal_selects
import pytest

_BASE = {"signals": {"docs": {"selects": "coordinator:staff-eng"}}}


def _base_root(tmp_path: Path) -> str:
    root = tmp_path / "coord"
    (root / "contract").mkdir(parents=True)
    (root / "contract" / "review-signals.json").write_text(json.dumps(_BASE), encoding="utf-8")
    return str(root)


def _plugin(tmp_path: Path, name: str, signals: list, schema: str = "plugin-review-signals") -> Path:
    root = tmp_path / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    (root / "review-signals.json").write_text(json.dumps({"schema": schema, "signals": signals}), encoding="utf-8")
    return root


def _install(monkeypatch, tmp_path: Path, *roots: Path) -> None:
    home = tmp_path / "home"
    (home / "plugins").mkdir(parents=True)
    plugins = {f"{r.name}@m": [{"installPath": str(r)}] for r in roots}
    (home / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": plugins}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.delenv(overlay.PLUGIN_ROOTS_ENV, raising=False)


_UNREAL = {"id": "unreal", "selects": "game-dev:staff-game-dev", "prose_terms": ["x"], "write_triggers": []}


def test_overlay_signal_listed_and_mapped_base_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path, _plugin(tmp_path, "game-dev", [_UNREAL]))
    assert load_review_signal_selects(_base_root(tmp_path)) == {
        "docs": "coordinator:staff-eng",
        "unreal": "game-dev:staff-game-dev",
    }


def test_no_overlay_installed_returns_base_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path)
    assert load_review_signal_selects(_base_root(tmp_path)) == {"docs": "coordinator:staff-eng"}


def test_overlay_cannot_shadow_base_or_name_foreign_agent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bad = [
        {"id": "docs", "selects": "game-dev:evil"},
        {"id": "other", "selects": "coordinator:staff-eng"},
        {"id": "Not_Kebab", "selects": "game-dev:a"},
    ]
    _install(monkeypatch, tmp_path, _plugin(tmp_path, "game-dev", bad))
    assert load_review_signal_selects(_base_root(tmp_path)) == {"docs": "coordinator:staff-eng"}


def test_wrong_schema_overlay_skipped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path, _plugin(tmp_path, "game-dev", [_UNREAL], schema="nope"))
    assert load_review_signal_selects(_base_root(tmp_path)) == {"docs": "coordinator:staff-eng"}


def test_overlay_read_once_per_compose(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path, _plugin(tmp_path, "game-dev", [_UNREAL]))
    calls = []
    real = overlay.installed_plugin_roots
    monkeypatch.setattr(overlay, "installed_plugin_roots", lambda *a, **k: calls.append(1) or real(*a, **k))
    load_review_signal_selects(_base_root(tmp_path))
    assert len(calls) == 1


_INSEPARABLE_DETAIL = (
    "A.py: peer hunk lines 1-2 (run ask-20261213T000000-bbbbbb); "
    "next action: land or release that run's hunks, then resume this run"
)


def _node_halt(source: str) -> dict:
    import shutil
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    proc = subprocess.run([node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_the_overlay_inseparable_halt_constants_mirror_the_overlay_cause_and_map_to_a_refire_remedy() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose, clean_overlay_verify as cov, halt_remedy_class as hrc

    assert ask_compose.OVERLAY_INSEPARABLE_CAUSE == cov.OVERLAY_INSEPARABLE
    assert ask_compose.OVERLAY_INSEPARABLE_HALT not in ("test_infra_failure", hrc.RED_FIX_REMEDY)
    kind, remedy = hrc.HALT_REMEDY[ask_compose.OVERLAY_INSEPARABLE_HALT]
    assert kind == hrc.MECHANICAL and remedy == "halt-record-carries-refire-next-action" != hrc.RED_FIX_REMEDY


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_review_reverify_halt_for_overlay_inseparable_renders_file_peer_hunks_and_next_action_not_ran_zero_tests() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    reverify = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": ask_compose.OVERLAY_INSEPARABLE_CAUSE,
                "reverify_error": f"{ask_compose.OVERLAY_INSEPARABLE_CAUSE}: {_INSEPARABLE_DETAIL}"}
    halted = _node_halt(
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._review_test_infra_halt_js(None) + "\nconsole.log(JSON.stringify(_halted));\n"
    )

    assert halted["halted"] == ask_compose.OVERLAY_INSEPARABLE_HALT
    assert "A.py" in halted["detail"] and "peer hunk lines 1-2" in halted["detail"] and "ask-20261213T000000-bbbbbb" in halted["detail"]
    assert "ran zero tests" not in halted["detail"] and halted["halted"] != "test_infra_failure"
    assert "Land or release" in halted["next_action"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_zero_run_with_another_cause_still_halts_as_ran_zero_tests() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    reverify = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "pytest-process-error"}
    halted = _node_halt(
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._review_test_infra_halt_js(None) + "\nconsole.log(JSON.stringify(_halted));\n"
    )

    assert halted["halted"] != ask_compose.OVERLAY_INSEPARABLE_HALT
    assert "ran zero tests" in halted["detail"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_test_verdict_halt_for_overlay_inseparable_names_the_file_and_next_action() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    test_result = {"status": "error", "sidecar_path": "a.md", "tests_run": 0,
                   "zero_run_cause": ask_compose.OVERLAY_INSEPARABLE_CAUSE, "first_setup_error": _INSEPARABLE_DETAIL}
    halted = _node_halt(
        f"const _testRan = () => {ask_compose._TEST_RAN_JS};\n"
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _testResult = {json.dumps(test_result)};\n"
        + ask_compose._test_verdict_empty_halt_js(None).replace("TEST_GUARD", "true") + "\nconsole.log(JSON.stringify(_halted));\n"
    )

    assert halted["halted"] == ask_compose.OVERLAY_INSEPARABLE_HALT
    assert "A.py" in halted["detail"] and "ran zero tests" not in halted["detail"]
    assert "Land or release" in halted["next_action"]
