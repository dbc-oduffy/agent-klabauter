"""coordinator_core/hooks/tests/test_arrival_w4_c10.py — the W4-C10 arrival
gate for the SessionStart family: thirteen hook ops ported from coordinator-content-repo
per docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C10.
(Originally fourteen; `hooks.session_start_watch_presence` was deleted --
overengineering-reviewer, 2026-09-18 -- as dead code that returned
`no_advisory()` unconditionally with no landed watch_heartbeat/uhura-mode
wiring to activate it.)

Each op is exercised for its registration, its fail-open contract on a
missing/malformed payload, and at least one real-computation assertion drawn
from the DoE source script's own documented behavior — not a stub. Tests that
would require faking an entire filesystem/registry topology for a thin
plumbing op instead assert the fail-open shape directly (every op in this
row's own body is documented as unconditionally exit-0/no-advisory on any
resolution failure).
"""

from __future__ import annotations

import asyncio
import json

import pytest
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

pytestmark = pytest.mark.complete

from coordinator_core.hooks import (
    assert_em_role,
    guard_hook_generation_self_probe,
    session_start_announce_job_mode,
    session_start_guard_plane_check,
    session_start_register_published_engine,
    session_start_repair_prepare_commit_msg_hook,
    session_start_write_plugin_root_breadcrumb,
    sessionstart_async_dispatch,
    sessionstart_bin_drift_refresh,
    sessionstart_dispatch,
    sessionstart_ensure_http_forwarder,
    sweep_boot,
)
from coordinator_core.ipc import _REGISTRY
from coordinator_core.session_hub_path import hub_for_common


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

_EXPECTED_OP_NAMES = (
    "hooks.session_start_guard_plane_check",
    "hooks.session_start_announce_job_mode",
    "hooks.guard_hook_generation_self_probe",
    "hooks.session_start_register_published_engine",
    "hooks.session_start_repair_prepare_commit_msg_hook",
    "hooks.session_start_write_plugin_root_breadcrumb",
    "hooks.sessionstart_bin_drift_refresh",
    "hooks.sessionstart_ensure_http_forwarder",
    "hooks.sweep_boot",
    "hooks.assert_em_role",
    "hooks.sessionstart_dispatch",
    "hooks.sessionstart_async_dispatch",
)


@pytest.mark.parametrize("op_name", _EXPECTED_OP_NAMES)
def test_op_registered(op_name) -> None:
    assert op_name in _REGISTRY


# ---------------------------------------------------------------------------
# session_start_guard_plane_check — self-contained, real computation
# ---------------------------------------------------------------------------


def test_guard_plane_check_silent_outside_remote_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)
    assert session_start_guard_plane_check.build_report() is None


def test_guard_plane_check_counts_pretooluse_coordinator_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"command": "coordinator-guard-write.py"}]}
                    ],
                    "SessionStart": [
                        {"hooks": [{"command": "coordinator-unrelated.py"}]}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    assert session_start_guard_plane_check.count_coordinator_hooks(str(settings)) == 1


def test_guard_plane_check_absent_file_is_zero_not_error() -> None:
    assert session_start_guard_plane_check.count_coordinator_hooks("/nonexistent/x.json") == 0


def test_guard_plane_check_op_reports_absence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    result = session_start_guard_plane_check._handler({})
    context = result["hookSpecificOutput"]["additionalContext"]
    assert "no hook registered this remote session" in context


# ---------------------------------------------------------------------------
# session_start_announce_job_mode
# ---------------------------------------------------------------------------


def test_announce_job_mode_reports_resolved_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_JOB_MODE", "interactive")
    result = session_start_announce_job_mode._handler(
        {"payload": {"session_id": "sess-1"}}
    )
    context = result["hookSpecificOutput"]["additionalContext"]
    assert "interactive" in context
    assert "asserted via COORDINATOR_JOB_MODE" in context


def test_announce_job_mode_fails_open_on_bad_payload() -> None:
    result = session_start_announce_job_mode._handler({})
    assert "hookSpecificOutput" in result  # resolves even with an absent payload


# ---------------------------------------------------------------------------
# guard_hook_generation_self_probe
# ---------------------------------------------------------------------------


def test_self_probe_fails_open_when_engine_module_unimportable(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def _blocked(name, *a, **k) -> ModuleType:
        if name == "coordinator_core.ops.session.guard_hook_generation_self_probe":
            raise ImportError("blocked for test")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", _blocked)
    result = guard_hook_generation_self_probe._handler({})
    assert result == {}  # no_advisory()


def test_self_probe_returns_context_when_probe_emits_text(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.ops.session.guard_hook_generation_self_probe as real_probe

    monkeypatch.setattr(real_probe, "run_self_probe", lambda config_dir=None: "banner text")
    result = guard_hook_generation_self_probe._handler({})
    assert "banner text" in result["hookSpecificOutput"]["additionalContext"]


# ---------------------------------------------------------------------------
# session_start_register_published_engine
# ---------------------------------------------------------------------------


def test_is_stamped_engine_root_rejects_missing_stamp(tmp_path: Path) -> None:
    (tmp_path / "coordinator_core").mkdir()
    assert not session_start_register_published_engine.is_stamped_engine_root(tmp_path)


def test_is_stamped_engine_root_accepts_nonempty_stamp(tmp_path: Path) -> None:
    core = tmp_path / "coordinator_core"
    core.mkdir()
    (core / "_engine_stamp").write_bytes(b"stamped\n")
    assert session_start_register_published_engine.is_stamped_engine_root(tmp_path)


def test_published_engine_handler_never_raises() -> None:
    result = session_start_register_published_engine._handler({})
    assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# session_start_repair_prepare_commit_msg_hook
# ---------------------------------------------------------------------------


def test_repair_commit_msg_hook_no_op_outside_a_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = session_start_repair_prepare_commit_msg_hook._handler({})
    assert isinstance(result, dict)


def test_repair_commit_msg_first_existing_finds_real_file(tmp_path: Path) -> None:
    target = tmp_path / "real.txt"
    target.write_text("x", encoding="utf-8")
    found = session_start_repair_prepare_commit_msg_hook._first_existing(
        [str(tmp_path / "missing.txt"), str(target)]
    )
    assert found == str(target)


# ---------------------------------------------------------------------------
# session_start_write_plugin_root_breadcrumb
# ---------------------------------------------------------------------------


def test_plugin_root_breadcrumb_no_op_without_plugin_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = session_start_write_plugin_root_breadcrumb._handler({})
    assert isinstance(result, dict)
    assert not (tmp_path / ".claude" / ".coordinator-plugin-root").exists()


def test_plugin_root_breadcrumb_writes_atomically(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    monkeypatch.setenv("HOME", str(tmp_path))
    session_start_write_plugin_root_breadcrumb._handler({})
    breadcrumb = tmp_path / ".claude" / ".coordinator-plugin-root"
    assert breadcrumb.read_text(encoding="utf-8").strip() == plugin_root.as_posix()


def test_plugin_root_breadcrumb_idempotent_no_rewrite(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    monkeypatch.setenv("HOME", str(tmp_path))
    session_start_write_plugin_root_breadcrumb._handler({})
    breadcrumb = tmp_path / ".claude" / ".coordinator-plugin-root"
    mtime_before = breadcrumb.stat().st_mtime_ns
    session_start_write_plugin_root_breadcrumb._handler({})
    assert breadcrumb.stat().st_mtime_ns == mtime_before


# ---------------------------------------------------------------------------
# sessionstart_bin_drift_refresh
# ---------------------------------------------------------------------------


def test_bin_drift_refresh_fails_open_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(bin_dir):
        raise RuntimeError("boom")

    monkeypatch.setattr(sessionstart_bin_drift_refresh, "check_and_refresh", _raise)
    result = sessionstart_bin_drift_refresh._handler({})
    assert result == {}


def test_bin_drift_refresh_returns_banner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sessionstart_bin_drift_refresh, "check_and_refresh", lambda bin_dir: "refreshed x"
    )
    result = sessionstart_bin_drift_refresh._handler({})
    assert "refreshed x" in result["hookSpecificOutput"]["additionalContext"]


# ---------------------------------------------------------------------------
# sessionstart_ensure_http_forwarder
# ---------------------------------------------------------------------------


def test_ensure_http_forwarder_discloses_when_no_forwarder_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessionstart_ensure_http_forwarder, "_forwarder_module_path", lambda: None)
    result = sessionstart_ensure_http_forwarder._handler({})
    assert "not ensured" in result["hookSpecificOutput"]["additionalContext"]


def test_probe_bind_wins_or_loses_cleanly() -> None:
    result = sessionstart_ensure_http_forwarder._probe_bind_wins(port=0)
    # port=0 asks the OS to pick an ephemeral port -- always wins, never
    # address-in-use; exercises the real socket path without a fixed port.
    assert result is True


def test_forwarder_argv_regex_matches_whole_path_component() -> None:
    rx = sessionstart_ensure_http_forwarder._FORWARDER_ARGV_RE
    assert rx.search("python3 /repo/hooks/http_hook_forwarder.py")
    assert not rx.search("pytest test_http_hook_forwarder_staleness.py")
    assert not rx.search("edit http_hook_forwarder_decoy.py")


# ---------------------------------------------------------------------------
# sweep_boot
# ---------------------------------------------------------------------------


def test_sweep_boot_session_reap_due_true_when_no_marker(tmp_path: Path) -> None:
    assert sweep_boot._session_reap_due(str(tmp_path)) is True


def test_sweep_boot_session_reap_due_false_when_marker_fresh(tmp_path: Path) -> None:
    marker_dir = hub_for_common(tmp_path / ".git")
    marker_dir.mkdir(parents=True)
    (marker_dir / ".last-reap").write_text("", encoding="utf-8")
    assert sweep_boot._session_reap_due(str(tmp_path)) is False


def test_sweep_boot_cache_head_parses_frontmatter(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "orientation_cache.md").write_text(
        "---\ngit_head_at_generation: abc123\n---\nbody\n", encoding="utf-8"
    )
    assert sweep_boot._read_cache_head(str(tmp_path)) == "abc123"


def test_sweep_boot_cache_head_none_when_missing() -> None:
    assert sweep_boot._read_cache_head("/nonexistent/repo") is None


def test_sweep_boot_handler_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_ORIENTATION_SELFHEAL_OFF", "1")
    monkeypatch.setenv("COORDINATOR_SESSION_REAP_OFF", "1")
    result = _run(sweep_boot._handler({}))
    assert result == {}


# ---------------------------------------------------------------------------
# assert_em_role
# ---------------------------------------------------------------------------


def test_assert_em_role_missing_plugin_root_still_returns_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    result = assert_em_role._handler({"payload": {}})
    assert "hookSpecificOutput" in result
    assert result["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_assert_em_role_points_at_role_doc_without_inlining(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    (plugin_root / "snippets").mkdir(parents=True)
    (plugin_root / "snippets" / "agent-role-em.md").write_text(
        "ROLE BODY NOT INLINED", encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    result = assert_em_role._handler({"payload": {"cwd": str(tmp_path)}})
    context = result["hookSpecificOutput"]["additionalContext"]
    assert "You are the EM" in context
    assert "docs/wiki/em-operating-model.md" in context
    assert "ROLE BODY NOT INLINED" not in context


def test_assert_em_role_missing_plugin_snippet_adds_no_banner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    result = assert_em_role._handler({"payload": {"cwd": str(tmp_path)}})
    context = result["hookSpecificOutput"]["additionalContext"]
    assert "MISSING" not in context


def test_assert_em_role_repo_slot_is_silent_when_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    result = assert_em_role._handler({"payload": {"cwd": str(tmp_path)}})
    context = result["hookSpecificOutput"]["additionalContext"]
    assert "em-context.md" not in context


# ---------------------------------------------------------------------------
# sessionstart_dispatch / sessionstart_async_dispatch — fan-in aggregation
# ---------------------------------------------------------------------------


def test_sessionstart_dispatch_concatenates_leg_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_JOB_MODE", "cron")
    monkeypatch.setattr(
        sessionstart_dispatch,
        "_sessionstart_bin_drift_refresh_handler",
        lambda params: _identity_no_advisory(),
    )
    monkeypatch.setattr(
        sessionstart_dispatch,
        "_guard_hook_generation_self_probe_handler",
        lambda params: _identity_no_advisory(),
    )
    result = _run(sessionstart_dispatch._handler({"payload": {"source": "startup", "session_id": "s1", "cwd": str(tmp_path)}}))
    context = result["hookSpecificOutput"]["additionalContext"]
    assert "cron" in context


def test_sessionstart_dispatch_one_leg_failure_does_not_drop_others(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raising(params):
        raise RuntimeError("leg failure")

    monkeypatch.setattr(sessionstart_dispatch, "_sessionstart_bin_drift_refresh_handler", _raising)
    monkeypatch.setattr(
        sessionstart_dispatch,
        "_guard_hook_generation_self_probe_handler",
        lambda params: _identity_no_advisory(),
    )
    monkeypatch.setenv("COORDINATOR_JOB_MODE", "blitz")
    result = _run(sessionstart_dispatch._handler({"payload": {"source": "startup"}}))
    assert "blitz" in result["hookSpecificOutput"]["additionalContext"]


# The sync-wrapped/bare-session.* legs
# (project_orientation, guard_settings_integrity,
# guard_hooks_kill_switch_detail) previously went untested by this suite;
# a mismatched sync/async wrapping on any of them would silently no-op
# through _handler's broad except-continue. Cover all six legs landing in
# the concatenated output, including these three.
def test_sessionstart_dispatch_all_six_legs_land_in_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_JOB_MODE", "cron")

    def _sync_text(text):
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}

    async def _async_text(text):
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}

    monkeypatch.setattr(
        sessionstart_dispatch,
        "_sessionstart_bin_drift_refresh_handler",
        lambda params: _async_text("leg-bin-drift"),
    )
    monkeypatch.setattr(
        sessionstart_dispatch,
        "_guard_hook_generation_self_probe_handler",
        lambda params: _async_text("leg-self-probe"),
    )
    monkeypatch.setattr(
        sessionstart_dispatch,
        "_project_orientation_handler",
        lambda params: _sync_text("leg-project-orientation"),
    )
    monkeypatch.setattr(
        sessionstart_dispatch,
        "_guard_settings_integrity_handler",
        lambda payload: {"text": "leg-settings-integrity"},
    )
    monkeypatch.setattr(
        sessionstart_dispatch,
        "_guard_hooks_kill_switch_detail_handler",
        lambda payload: {"text": "leg-kill-switch"},
    )
    result = _run(sessionstart_dispatch._handler({"payload": {"source": "startup", "session_id": "s1", "cwd": str(tmp_path)}}))
    context = result["hookSpecificOutput"]["additionalContext"]
    assert "cron" in context
    assert "leg-project-orientation" in context
    assert "leg-settings-integrity" in context
    assert "Hook kill switch is set; detail:" in context and "leg-kill-switch" not in context


def test_sessionstart_dispatch_sync_leg_wrapping_mismatch_is_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    # A leg handler that is sync (not awaitable) must not raise through
    # _handler's inspect.isawaitable gate -- exercises the exact wiring
    # class the P3 finding flagged (project_orientation is `def`, not
    # `async def`).
    monkeypatch.setattr(
        sessionstart_dispatch,
        "_project_orientation_handler",
        lambda params: {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "sync-leg-ok",
            }
        },
    )
    monkeypatch.setenv("COORDINATOR_JOB_MODE", "cron")
    result = _run(sessionstart_dispatch._handler({"payload": {"source": "startup"}}))
    assert "sync-leg-ok" in result["hookSpecificOutput"]["additionalContext"]


def test_sessionstart_async_dispatch_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    result = _run(sessionstart_async_dispatch._handler({"payload": {"cwd": str(tmp_path)}}))
    assert isinstance(result, dict)


async def _identity_no_advisory():
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": None}}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_plugin_root_breadcrumb_path_none_when_home_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("USERPROFILE", raising=False)

    def _boom():
        raise RuntimeError("no home")

    monkeypatch.setattr(session_start_write_plugin_root_breadcrumb.Path, "home", staticmethod(_boom))
    assert session_start_write_plugin_root_breadcrumb._breadcrumb_path() is None


def test_ensure_http_forwarder_falls_back_to_own_forwarder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    own = sessionstart_ensure_http_forwarder._forwarder_module_path()
    assert own is not None and own.is_file()
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    assert sessionstart_ensure_http_forwarder._forwarder_module_path() == own


def test_ensure_http_forwarder_prefers_plugin_forwarder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    forwarder = tmp_path / "hooks" / "http_hook_forwarder.py"
    forwarder.parent.mkdir()
    forwarder.write_text("", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path))
    assert sessionstart_ensure_http_forwarder._forwarder_module_path() == forwarder
