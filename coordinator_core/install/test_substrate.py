"""Unit tests for coordinator_core.install.substrate helpers other than the
manifest loader (see coordinator_core/tests/test_setup_template_manifest.py
for _load_setup_template_manifest's own dedicated coverage).

The former _parse_bash_string_array
bash-array parser this file used to cover was deleted outright in the
b644d5a9 executable-surface relocation: the manifest it parsed
(setup-templates-manifest.sh) no longer exists anywhere — it was replaced by
a plain Python module (setup-templates-manifest.py) loaded natively via
importlib, with no bash-array grammar left to parse. There is no successor
parser in this file to test; the loader-level tests live alongside the
manifest's own coverage in test_setup_template_manifest.py.
"""
from __future__ import annotations

import json
import ntpath
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core.install import _shared
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.install import substrate
from coordinator_core.install.substrate import (
    SubstrateFatalError,
    _RAW_CMDLINE_TARGETS,
    _agent_cmd_raw_cmdline_block,
    _c10a_steps,
    _derive_agent_helper_target_map,
    _fnm_step,
    _percolation_and_path_steps,
    _prune_orphaned_static_bin_names,
    _refuse_machine_mutation,
    _resolve_agent_cmd_dest_collisions,
    _resolve_baked_python_bin,
    resolve_hook_python_bin,
    _windows_health_steps,
    _write_bin_manifest,
    run,
)

# Real cmd.exe/subprocess spawns are load-bearing: the .cmd-forwarder tests
# assert on batch-level quoting/parsing behaviour (`if not ""=="" if exist
# ""`) that only cmd.exe's own parser can confirm -- a text-only assertion on
# the generated body cannot prove the quoting survives paths with spaces.
# Windows-only (skipif not win32); per-test isolation via tmp_path is already
# module-scope-safe since each test renders its own forwarder pair.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


# --- _resolve_baked_python_bin -----------------------------------------------
#
# Regression coverage for a swallowed-error report against install-substrate's
# python3.cmd baked-interpreter step: resolve_python_bin() raising (e.g. a
# pinned interpreter that fails validation) was being absorbed by a bare
# `except Exception: python3_cmd_resolved_bin = ""` with no diagnostic
# surfaced anywhere. "" itself is a documented, valid substitution (the
# template's own runtime fallback to `py -3`), so the fix is not to reject
# "" -- it's to stop discarding the *error* that produced it.


def test_resolve_baked_python_bin_returns_resolved_bin_on_success(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    # Pinned to the Windows host explicitly: the only artifacts this value
    # reaches are `.cmd` files, so baking is a Windows-host-only behavior and
    # an unpinned test would assert the opposite result on a macOS runner.
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(pyresolve, "resolve_python_bin", lambda **_: ("/usr/bin/python3", []))
    assert _resolve_baked_python_bin() == "/usr/bin/python3"


@pytest.mark.parametrize("host_os_name", ["posix", "java"])
def test_resolve_baked_python_bin_bakes_nothing_off_windows(monkeypatch, host_os_name):
    # A `.cmd` is inert on macOS/Linux, so anything resolvable HERE is an
    # absolute path belonging to the platform that will never execute the
    # file. This is the root of the ~290 macOS-path launchers that reached a
    # Windows box through a synced ~/.claude: nothing correct can be baked
    # from the non-Windows side, so nothing is.
    import coordinator_core.pyresolve as pyresolve

    monkeypatch.setattr(os, "name", host_os_name)
    monkeypatch.setattr(
        pyresolve,
        "resolve_python_bin",
        lambda **_: ("/Users/alice/.coordinator-claude-settings/.coordinator-venv/bin/python", []),
    )
    assert _resolve_baked_python_bin() == ""


def test_resolve_baked_python_bin_off_windows_does_not_probe_the_resolver(monkeypatch, capsys):
    # The gate is a hard precondition, not a post-filter -- an off-Windows host
    # must not pay for (or fail on) interpreter resolution it can never use.
    # Asserted via a call-recording spy rather than a raising stub: the
    # function's `except Exception` would absorb a raise into the same ""
    # return and the test could not tell the two apart.
    import coordinator_core.pyresolve as pyresolve

    calls = []

    def _spy(**_):
        calls.append(1)
        return ("/opt/homebrew/bin/python3", [])

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(pyresolve, "resolve_python_bin", _spy)

    assert _resolve_baked_python_bin() == ""
    assert calls == [], "resolve_python_bin must not be probed off Windows"
    assert capsys.readouterr().err == ""


def test_resolve_baked_python_bin_returns_empty_for_launcher_names(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    monkeypatch.setattr(pyresolve, "resolve_python_bin", lambda **_: ("py", []))
    assert _resolve_baked_python_bin() == ""


def test_resolve_baked_python_bin_returns_empty_when_nothing_found(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    monkeypatch.setattr(pyresolve, "resolve_python_bin", lambda **_: ("", []))
    assert _resolve_baked_python_bin() == ""


def test_resolve_baked_python_bin_surfaces_resolution_error(monkeypatch, capsys):
    import coordinator_core.pyresolve as pyresolve

    def _raise(**_):
        raise pyresolve.PythonPinInvalid("pinned interpreter is invalid; rebuild the venv")

    monkeypatch.setattr(pyresolve, "resolve_python_bin", _raise)
    # Without this the `os.name != "nt"` early-return in
    # `_resolve_baked_python_bin` short-circuits before the resolver is ever
    # called, so `result == ""` passes vacuously and the warning this test
    # exists to pin is never emitted -- green on Windows, unreachable
    # everywhere else.
    monkeypatch.setattr(os, "name", "nt")

    # Falls back to "" (still functional -- the template's runtime `py -3`
    # branch covers it) but the failure must not vanish silently.
    result = _resolve_baked_python_bin()
    assert result == ""
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "pinned interpreter is invalid" in err


# --- _resolve_baked_python_bin -- console-vs-windowless bake safety ---------
#
# Regression coverage for the pythonw.exe-baked-as-general-shim defect
# (cross-repo/inbox/2026-07-28-example-retrieval-repo-ue-addon-em-install-substrate-
# persistent-path-write-and-pythonw-shim.md § 2): pythonw.exe is
# /SUBSYSTEM:WINDOWS -- a general-purpose python3.cmd shim baked with it gave
# a caller with a live stdin pipe a null std handle, observed as a silent
# permanent hang on a real box. `_resolve_baked_python_bin` must (a) request
# the console interpreter from the resolver, and (b) reject a windowless
# result outright as defense-in-depth against a future resolver regression.


# Positive-assertion note (all five tests below): production
# (`_console_sibling` / `_resolve_baked_python_bin`, see substrate.py's own
# docstrings there) deliberately parses these Windows-shaped strings with the
# `ntpath` module directly rather than the ambient `os.path` -- `os.path` stays
# bound to `posixpath` on a POSIX test host no matter what `os.name` is
# monkeypatched to, per `coordinator_core/win_portability.py`'s precedent. That
# means swapping the ambient `os.path` for `ntpath` in THESE tests (the pattern
# `write_guards/tests/test_windows_platform_simulation.py`'s `_windows_os_path`
# fixture uses for code that legitimately relies on ambient `os.path`) would be
# the wrong fix here: it would make a regression BACK to ambient `os.path` in
# production invisible again, since the test's own `os.path` would then also
# behave like `ntpath` regardless of what production calls. Instead each test
# below records every path `os.path.isfile` is probed with and asserts the
# probe includes the exact sibling path real `ntpath`-based splitting produces
# (computed here via the `ntpath` module directly, not a hand-derived guess) --
# a regression to `posixpath`-based splitting mis-splits the backslash path,
# never probes that candidate, and this assertion fails loudly instead of the
# final return value coincidentally matching anyway.


def test_resolve_baked_python_bin_requests_console_interpreter(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    captured = {}

    def _fake_resolve(**kwargs):
        captured.update(kwargs)
        return "/usr/bin/python3", []

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(pyresolve, "resolve_python_bin", _fake_resolve)
    assert _resolve_baked_python_bin() == "/usr/bin/python3"
    # `captured` is only populated if `resolve_python_bin` was actually
    # invoked, which only happens once the `os.name != "nt"` early return has
    # been cleared -- a direct proof the Windows branch ran, not just that the
    # final return value happens to match.
    assert captured == {"prefer_windowless": False}


def test_resolve_baked_python_bin_never_returns_a_windowless_path(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    monkeypatch.setattr(os, "name", "nt")
    windowless = r"C:\Program Files\Python313\pythonw.exe"
    monkeypatch.setattr(pyresolve, "resolve_python_bin", lambda **_: (windowless, []))
    isfile_probes = []
    monkeypatch.setattr(
        os.path, "isfile", lambda p: isfile_probes.append(p) or False  # no sibling on disk
    )
    assert _resolve_baked_python_bin() == ""
    expected_probe = ntpath.join(ntpath.dirname(windowless), "python.exe")
    assert expected_probe in isfile_probes, (
        f"expected a console-sibling probe at {expected_probe!r} (real ntpath "
        f"splitting of {windowless!r}); got {isfile_probes!r} instead -- the "
        "Windows path-splitting branch did not actually run"
    )


def test_resolve_baked_python_bin_prefers_console_sibling_when_present(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    monkeypatch.setattr(os, "name", "nt")
    windowless = r"C:\Program Files\Python313\pythonw.exe"
    console_sibling = ntpath.join(ntpath.dirname(windowless), "python.exe")
    monkeypatch.setattr(pyresolve, "resolve_python_bin", lambda **_: (windowless, []))
    isfile_probes = []
    monkeypatch.setattr(
        os.path, "isfile", lambda p: isfile_probes.append(p) or p == console_sibling
    )
    assert _resolve_baked_python_bin() == console_sibling
    # A posixpath-based mis-split would never probe the correctly-joined
    # sibling at all -- this is the load-bearing check, not the return value
    # above (a broken split could otherwise still coincidentally return "").
    assert console_sibling in isfile_probes


def test_resolve_baked_python_bin_pyw_falls_back_to_py_console_sibling(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    monkeypatch.setattr(os, "name", "nt")
    windowless = r"C:\Program Files\Python313\pyw.exe"
    console_sibling = ntpath.join(ntpath.dirname(windowless), "py.exe")
    monkeypatch.setattr(pyresolve, "resolve_python_bin", lambda **_: (windowless, []))
    isfile_probes = []
    monkeypatch.setattr(
        os.path, "isfile", lambda p: isfile_probes.append(p) or p == console_sibling
    )
    assert _resolve_baked_python_bin() == console_sibling
    assert console_sibling in isfile_probes


def test_resolve_baked_python_bin_windowless_with_no_console_sibling_warns_and_falls_back(
    monkeypatch, capsys
):
    import coordinator_core.pyresolve as pyresolve

    monkeypatch.setattr(os, "name", "nt")
    windowless = r"C:\Program Files\Python313\pythonw.exe"
    monkeypatch.setattr(pyresolve, "resolve_python_bin", lambda **_: (windowless, []))
    isfile_probes = []
    monkeypatch.setattr(os.path, "isfile", lambda p: isfile_probes.append(p) or False)

    result = _resolve_baked_python_bin()
    assert result == ""
    expected_probe = ntpath.join(ntpath.dirname(windowless), "python.exe")
    assert expected_probe in isfile_probes, (
        f"expected a console-sibling probe at {expected_probe!r}; got "
        f"{isfile_probes!r} -- the Windows path-splitting branch did not run"
    )
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "windowless" in err


# GRAVESTONE -- the agent-helper `.cmd` forwarder body suite (deleted
# 2026-08-29 with `_write_agent_cmd_forwarder` itself; PM ruling: one
# native entrypoint per platform, and that entrypoint is the door).
#
# Seven tests went, all of them executing a REAL generated batch body under
# cmd.exe: the self-healing baked-interpreter rungs (empty bake, foreign-
# platform bake from a Mac/Windows-synced `~/.claude`, on-disk-absent bake),
# the %LOCALAPPDATA% resolution cache rungs, the no-new-process guarantee
# for cache hits, and the raw-command-line capture including its embedded-
# newline case.
#
# THE SELF-HEAL THOSE TESTS PROTECTED IS NOT LOST -- IT IS UNREACHABLE.
# Every one of them existed because a `.cmd` had to rediscover a Python
# interpreter on each call, and could bake the wrong platform's path. The
# door image starts no interpreter to resolve, so the whole failure class
# (rc=3 'system cannot find the path specified' from a foreign bake) has no
# surface left. Deleting these is removing tests for a mechanism, not
# lowering a bar: what replaced the mechanism is asserted in
# `install/tests/test_forwarder_routes_through_door.py`.
#
# The one property here NOT inherited by the door is `%*` argument fidelity
# through cmd.exe's re-parse -- because the door never goes through cmd.exe.
# It reads its own command line via `GetCommandLineW`/`CommandLineToArgvW`
# (`door.c`), so quote-and-space payloads that the `.cmd` had to defend
# against are structurally not at risk.


# --- _refuse_machine_mutation / _windows_health_steps guard -----------------
#
# Regression coverage for a 2026-07-28 incident: a pytest `tmp_path` fixture
# rooted under the system temp dir (a sandboxed fake `$HOME`) was written into
# a REAL operator's `HKCU\Environment` user PATH by `_windows_health_steps`'s
# then-unguarded `[Environment]::SetEnvironmentVariable` call. The test
# sandbox redirected the filesystem but not this machine-state side effect --
# `_refuse_machine_mutation` is the fix, and the suite-wide
# `COORDINATOR_DISABLE_MACHINE_MUTATION=1` set by
# `coordinator_core/conftest.py::_quarantine_real_home` is the belt-and-braces
# backstop these tests would otherwise be masked by, so each test that
# exercises the path heuristic explicitly clears the env var first.

# A fake path that is deliberately NOT under the system temp dir. Built as a
# literal string (never touched on disk, never created) rather than derived
# from `tmp_path` -- `tmp_path` (and the suite's own HOME-quarantine dir) live
# under the system temp dir, so a fixture-derived path cannot stand in for
# "a genuine install location" here.
_FAKE_REAL_INSTALL_PATH = (
    r"C:\fake-operator-profile\.coordinator-claude-settings\bin"
    if os.name == "nt"
    else "/fake-operator-profile/.coordinator-claude-settings/bin"
)


def test_refuse_machine_mutation_blocks_temp_rooted_path(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    # tmp_path is the temp root here: a sibling test can reset tempfile's cache so a session
    # TMPDIR that does not contain tmp_path is re-read.
    monkeypatch.setattr(substrate.tempfile, "gettempdir", lambda: str(tmp_path))

    reason = _refuse_machine_mutation(str(tmp_path / "settings-home" / "bin"), what="test mutation")

    assert reason is not None
    assert "temp" in reason


def test_refuse_machine_mutation_allows_non_temp_non_disabled_path(monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")

    reason = _refuse_machine_mutation(_FAKE_REAL_INSTALL_PATH, what="test mutation")

    assert reason is None


def test_refuse_machine_mutation_env_opt_out_blocks_every_path(monkeypatch):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")

    reason = _refuse_machine_mutation(_FAKE_REAL_INSTALL_PATH, what="test mutation")

    assert reason is not None
    assert "COORDINATOR_DISABLE_MACHINE_MUTATION" in reason


def _fake_win_user_path_entries_for_windows_health_steps(already_present=False):
    # C11: replaces the old `_powershell` fake -- `_windows_health_steps` now
    # reads the user PATH via `_win_user_path_entries` instead of spawning
    # powershell.exe. `already_present` mirrors the old `already_response`
    # ("yes"/"no") knob.
    entries = [_FAKE_REAL_INSTALL_PATH] if already_present else []
    return lambda: (entries, ";".join(entries), 2)


def test_windows_health_steps_refuses_temp_rooted_bin_dst(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    # tmp_path is the temp root here: a sibling test can reset tempfile's cache so a session
    # TMPDIR that does not contain tmp_path is re-read.
    monkeypatch.setattr(substrate.tempfile, "gettempdir", lambda: str(tmp_path))
    bin_dst = tmp_path / "t6a_home" / ".coordinator-claude-settings" / "bin"

    calls: list = []
    monkeypatch.setattr(substrate, "_cygpath_w", lambda p: p)
    monkeypatch.setattr(substrate, "_win_user_path_entries", _fake_win_user_path_entries_for_windows_health_steps())
    monkeypatch.setattr(substrate, "_win_user_path_prepend", lambda entry, *a, **k: calls.append(entry) or True)
    monkeypatch.setattr(substrate, "_orphan_appx_stub", lambda path: False)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    _windows_health_steps(bin_dst, check_only=False)

    # The interpreter-dir leg prepends the real py_dir; only bin_dst is under test.
    assert str(bin_dst) not in calls, (
        "a temp-rooted bin_dst must never reach the real PATH-mutation call"
    )
    assert "REFUSED" in capsys.readouterr().err


def test_windows_health_steps_respects_disable_env_even_for_non_temp_path(monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    bin_dst = Path(_FAKE_REAL_INSTALL_PATH)

    calls: list = []
    monkeypatch.setattr(substrate, "_cygpath_w", lambda p: p)
    monkeypatch.setattr(substrate, "_win_user_path_entries", _fake_win_user_path_entries_for_windows_health_steps())
    monkeypatch.setattr(substrate, "_win_user_path_prepend", lambda *a, **k: calls.append("PREPEND") or True)
    monkeypatch.setattr(substrate, "_orphan_appx_stub", lambda path: False)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    _windows_health_steps(bin_dst, check_only=False)

    assert not calls
    assert "REFUSED" in capsys.readouterr().err


def test_windows_health_steps_mutates_for_a_genuine_non_temp_path(monkeypatch, capsys):
    # Positive control: with the belt-and-braces opt-out cleared and a path
    # that is NOT temp-rooted, the mutation must actually proceed -- proving
    # the guard blocks only the sandbox case, not every install.
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    bin_dst = Path(_FAKE_REAL_INSTALL_PATH)

    calls: list = []
    monkeypatch.setattr(substrate, "_cygpath_w", lambda p: p)
    monkeypatch.setattr(substrate, "_win_user_path_entries", _fake_win_user_path_entries_for_windows_health_steps())
    monkeypatch.setattr(substrate, "_win_user_path_prepend", lambda *a, **k: calls.append("PREPEND") or True)
    monkeypatch.setattr(substrate, "_orphan_appx_stub", lambda path: False)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    _windows_health_steps(bin_dst, check_only=False)

    assert "PREPEND" in calls
    assert "REFUSED" not in capsys.readouterr().err


# --- _windows_health_steps: soft-gate failures must not degrade silently ----
#
# state/bug-backlog/2026-08-14-setup-only-installs-never-put-the-launch-
# be74f05c9f5b.yaml: a `cygpath`/`powershell.exe` probe failure previously
# degraded to a bare "skipping PATH integration" WARNING with no stated
# consequence or remediation -- an operator reading it had no way to know
# bare-name CLI invocation would fail, nor what to do about it.


def test_windows_health_steps_cygpath_unavailable_states_consequence_and_fix(monkeypatch, capsys):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    bin_dst = Path(_FAKE_REAL_INSTALL_PATH)

    monkeypatch.setattr(substrate, "_cygpath_w", lambda p: "")
    # The AppX-stub/store-alias legs downstream of the PATH check still run
    # (they don't depend on a resolved Windows path) -- answer "nothing
    # found", rather than asserting this leg is never reached.
    monkeypatch.setattr(substrate, "_orphan_appx_stub", lambda path: False)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    _windows_health_steps(bin_dst, check_only=False)

    err = capsys.readouterr().err
    assert "cygpath unavailable" in err
    assert "bare-name CLI invocation will fail" in err
    assert "re-run install" in err


def test_windows_health_steps_unreadable_user_path_states_consequence_and_fix(monkeypatch, capsys):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    bin_dst = Path(_FAKE_REAL_INSTALL_PATH)

    monkeypatch.setattr(substrate, "_cygpath_w", lambda p: p)
    monkeypatch.setattr(substrate, "_win_user_path_entries", lambda: None)
    monkeypatch.setattr(substrate, "_orphan_appx_stub", lambda path: False)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    _windows_health_steps(bin_dst, check_only=False)

    err = capsys.readouterr().err
    assert "could not read Windows user PATH" in err
    assert "bare-name CLI invocation will fail" in err
    assert "re-run install" in err


# --- run(): setup-only / soft-gate PATH visibility --------------------------
#
# Regression coverage for the same backlog item -- `run(setup_only=True)`
# never wrote the Windows PATH entry and, on the full chain, `_is_windows_shell()`
# returning False (OSTYPE/OS unset) silently skipped `_windows_health_steps`
# with no operator-visible trace. Both branches previously returned 0 with
# no message naming the consequence or the fix; this coverage locks in that
# they now do, without re-exercising the full install-substrate write chain
# (already covered by the `_windows_health_steps`/`_install_bin_resolvers`
# suites elsewhere in this file).


def _stub_run_dependencies(monkeypatch, tmp_path):
    """Monkeypatch every `run()` step up to (and past) the `setup_only`
    checkpoint so tests can isolate the new PATH-visibility messaging
    without standing up the full install-substrate write surface."""
    plugin_root = tmp_path / "plugin"
    (plugin_root / "templates" / "machine-local").mkdir(parents=True)
    (plugin_root / "templates" / "bin").mkdir(parents=True)
    (plugin_root / "templates" / "setup").mkdir(parents=True)

    agent_klabauter_root = tmp_path / "agent-klabauter"
    ch_bin = agent_klabauter_root / "coordinator" / "lib" / "claude-home"
    ch_bin.mkdir(parents=True)

    ml_templates = plugin_root / "templates" / "machine-local"
    for name in substrate._TRACKED_ML_FILES:
        (ml_templates / name).write_text("")
    (ml_templates / f"{substrate._ML_UNREAL_TOML_NAME}.example").write_text("")
    (ml_templates / f"{substrate._ML_REGISTRY_TOML_NAME}.example").write_text("")
    (ml_templates / f"{substrate._ML_HARDWARE_TOML_NAME}.example").write_text("")

    home = tmp_path / "home"
    home.mkdir()
    settings = tmp_path / "settings-home"

    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    # Patched under the name substrate imports it as. `848072a10` renamed this
    # from `coordinator_agent_klabauter_root_with_class` and did not carry the stub, so
    # all four run_setup_only tests died in setup on AttributeError rather than
    # on anything they assert.
    monkeypatch.setattr(
        substrate, "coordinator_engine_root_with_class", lambda: (str(agent_klabauter_root), "live-working-tree")
    )
    monkeypatch.setattr(
        substrate, "_load_setup_template_manifest", lambda root: (["a"], [], [])
    )
    monkeypatch.setattr(substrate, "require_home", lambda who: str(home))
    monkeypatch.setattr(
        substrate, "migrate_substrate_to_settings_home", lambda *a, **k: 0
    )
    monkeypatch.setattr(substrate, "settings_home", lambda: settings)
    monkeypatch.setattr(substrate, "_resolve_baked_python_bin", lambda: "")
    monkeypatch.setattr(substrate, "_install_bin_resolvers", lambda *a, **k: None)
    monkeypatch.setattr(substrate, "_percolation_and_path_steps", lambda *a, **k: None)
    monkeypatch.setattr(substrate, "_register_hardware_concern", lambda *a, **k: None)
    monkeypatch.setattr(substrate, "_run_hardware_audit", lambda *a, **k: None)
    monkeypatch.setattr(substrate, "_c10a_steps", lambda *a, **k: 0)
    monkeypatch.setattr(substrate, "_install_seed_wikis", lambda *a, **k: None)
    monkeypatch.setattr(substrate, "_fnm_step", lambda *a, **k: None)
    return settings / "bin"


def test_run_setup_only_on_windows_states_path_not_written(monkeypatch, tmp_path, capsys):
    _stub_run_dependencies(monkeypatch, tmp_path)
    monkeypatch.setattr(substrate, "_is_windows_shell", lambda: True)

    rc = run(setup_only=True)

    assert rc == 0
    err = capsys.readouterr().err
    assert "was NOT added to the Windows user PATH" in err
    assert "Bare-name coordinator CLI invocation will not resolve" in err
    assert "without --setup-only" in err


def test_run_setup_only_off_windows_keeps_original_notice(monkeypatch, tmp_path, capsys):
    _stub_run_dependencies(monkeypatch, tmp_path)
    monkeypatch.setattr(substrate, "_is_windows_shell", lambda: False)

    rc = run(setup_only=True)

    assert rc == 0
    out = capsys.readouterr().out
    assert "skipping fnm/Windows machine-env steps" in out
    assert "substrate seeded" in out


def test_run_setup_only_check_only_off_windows_does_not_claim_seeded(monkeypatch, tmp_path, capsys):
    # R3: under check_only nothing is written, so the notice must not claim
    # the substrate WAS seeded.
    bin_dst = _stub_run_dependencies(monkeypatch, tmp_path)
    ml_dst = bin_dst.parent / "machine-local"
    ml_dst.mkdir(parents=True)
    for name in substrate._TRACKED_ML_FILES:
        (ml_dst / name).write_text("")
    monkeypatch.setattr(substrate, "_is_windows_shell", lambda: False)

    rc = run(setup_only=True, check_only=True)

    assert rc == 0
    out = capsys.readouterr().out
    assert "skipping fnm/Windows machine-env steps" in out
    assert "substrate would be seeded" in out
    assert "substrate seeded" not in out


def test_run_setup_only_check_only_on_windows_does_not_claim_seeded(monkeypatch, tmp_path, capsys):
    # R3 sibling: the Windows-branch notice has the same defect ("forwarders
    # seeded") under check_only.
    bin_dst = _stub_run_dependencies(monkeypatch, tmp_path)
    ml_dst = bin_dst.parent / "machine-local"
    ml_dst.mkdir(parents=True)
    for name in substrate._TRACKED_ML_FILES:
        (ml_dst / name).write_text("")
    monkeypatch.setattr(substrate, "_is_windows_shell", lambda: True)

    rc = run(setup_only=True, check_only=True)

    assert rc == 0
    err = capsys.readouterr().err
    assert "forwarders would be seeded" in err
    assert "forwarders seeded" not in err


# A `run()`-level test of the `os.name == "nt"` soft-gate-mismatch branch
# (`_is_windows_shell()` False while `os.name == "nt"`) is not exercisable in
# this sandbox: flipping `os.name` mid-process makes every subsequent
# `pathlib.Path(...)` construction resolve to `WindowsPath`, which raises
# `pathlib.UnsupportedOperation` on a non-Windows interpreter (Python 3.14's
# strict pathlib) -- `run()` constructs fresh `Path` objects throughout, so
# this combination cannot be driven end-to-end off this host. The branch
# itself is reasoned from source (mirrors the already-covered `_is_windows_
# shell() is True` setup-only branch immediately above), not executed here.


@pytest.mark.skipif(
    sys.platform == "win32",
    reason=(
        "cannot simulate POSIX on a Windows host: this test monkeypatches "
        "substrate.os.name to 'posix', and pathlib dispatches Path() on os.name, so "
        "every subsequent Path(...) inside run() constructs a PosixPath from a "
        "Windows-shaped tmp_path and raises UnsupportedOperation before reaching "
        "the assertion. The POSIX chain is covered for real on POSIX CI."
    ),
)
def test_run_full_chain_posix_no_warning(monkeypatch, tmp_path, capsys):
    _stub_run_dependencies(monkeypatch, tmp_path)
    monkeypatch.setattr(substrate, "_is_windows_shell", lambda: False)
    monkeypatch.setattr(substrate.os, "name", "posix")

    rc = run(setup_only=False)

    assert rc == 0
    assert "Windows PATH integration skipped" not in capsys.readouterr().err


# --- _windows_health_steps: orphan AppX stub deletion gate -------------------
#
# Follow-up to the coverage-extension pass below (Coordinator ruling on
# state/bug-backlog/2026-08-06-coordinator-disable-machine-mutation-cov-
# 70b1bc2d3e77.yaml): a consent prompt is a different axis from the kill
# switch -- an operator who sets COORDINATOR_DISABLE_MACHINE_MUTATION=1 and is
# then prompted to delete a real $LOCALAPPDATA file has been told the switch
# protects them and it doesn't. The guard is checked BEFORE the consent
# prompt fires, so the disabled case must never reach `input()` either.

_FAKE_APPX_STUB_PATH = (  # abs-path-ok: synthetic fixture string, never touches real disk
    r"C:\Users\fake-operator\AppData\Local\Microsoft\WindowsApps\python3.exe"
)


def _fake_orphan_appx_stub(calls, orphan_path=_FAKE_APPX_STUB_PATH):
    # C11: replaces the old `_powershell` fake -- `_windows_health_steps`
    # now probes each candidate path via `_orphan_appx_stub` instead of a
    # PowerShell `Get-Item`/`Test-Path` spawn. Only the python3.exe
    # candidate (matching `orphan_path`) reports an orphan; python.exe (the
    # other stub_name in the loop) reports none.
    def fake(path):
        calls.append(path)
        return path == orphan_path

    return fake


# --- _orphan_appx_stub: real body against real live aliases -----------------
#
# Every test above monkeypatches
# `_orphan_appx_stub` itself, never exercising its real lstat/stat body, so
# nothing here proved the resolvability split (live vs. orphaned APPEXECLINK)
# actually holds. Measured directly (Windows 11, 2026-08-14): 55 zero-length
# APPEXECLINK aliases enumerated under a real WindowsApps directory, zero
# reported as orphans by the real function. This test locks that in against
# whatever live aliases the box running it happens to have, and skips cleanly
# rather than asserting anything when there are none to check.
@pytest.mark.skipif(sys.platform != "win32", reason="APPEXECLINK aliases are Windows-only")
def test_orphan_appx_stub_reports_no_false_positives_on_real_live_aliases():
    windows_apps = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps"
    if not windows_apps.is_dir():
        pytest.skip("no WindowsApps directory on this box")

    checked = 0
    for candidate in windows_apps.iterdir():
        try:
            st = os.lstat(candidate)
        except OSError:
            continue
        if st.st_size != 0:
            continue
        if getattr(st, "st_reparse_tag", 0) != substrate._IO_REPARSE_TAG_APPEXECLINK:
            continue
        checked += 1
        assert not substrate._orphan_appx_stub(str(candidate)), (
            f"{candidate} is a live app-execution alias present on disk; "
            "_orphan_appx_stub must not report it as orphaned"
        )

    if checked == 0:
        pytest.skip("no zero-length APPEXECLINK aliases present on this box")


def test_windows_health_steps_appx_stub_disabled_never_prompts_or_deletes(monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    bin_dst = Path(_FAKE_REAL_INSTALL_PATH)

    calls: list = []
    removed: list = []
    # Not tmp_path-rooted -- `_refuse_machine_mutation`'s temp-path check
    # would otherwise mask the assertion this test is actually about (the
    # DISABLE_ENV guard, not the temp-path one).
    # ntpath, not bare Path: the fixture path is Windows-backslash-separated
    # and a test-runner on a POSIX host must still split it into segments.
    fake_local_app_data = ntpath.dirname(ntpath.dirname(ntpath.dirname(_FAKE_APPX_STUB_PATH)))
    monkeypatch.setenv("LOCALAPPDATA", fake_local_app_data)
    # Mirrors `_windows_health_steps`'s own `Path(local_app_data) / ...` join
    # rather than reusing `_FAKE_APPX_STUB_PATH` verbatim -- on a POSIX
    # test-runner, `Path` joins with "/", so the candidate it builds would
    # never equal an all-backslash literal even with LOCALAPPDATA correct.
    orphan_path = str(Path(fake_local_app_data) / "Microsoft" / "WindowsApps" / "python3.exe")
    monkeypatch.setattr(substrate, "_cygpath_w", lambda p: p)
    monkeypatch.setattr(substrate, "_win_user_path_entries", _fake_win_user_path_entries_for_windows_health_steps(already_present=True))
    monkeypatch.setattr(substrate, "_orphan_appx_stub", _fake_orphan_appx_stub(calls, orphan_path))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(os, "remove", lambda p: removed.append(p))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("COORDINATOR_NON_INTERACTIVE", raising=False)

    def _unexpected_input(prompt=""):
        raise AssertionError("consent prompt must never fire when the guard refuses first")

    monkeypatch.setattr("builtins.input", _unexpected_input)

    _windows_health_steps(bin_dst, check_only=False)

    assert not removed, (
        "disabled mutation must not delete the orphan AppX stub"
    )
    err = capsys.readouterr().err
    assert "REFUSED" in err
    assert "COORDINATOR_DISABLE_MACHINE_MUTATION" in err


def test_windows_health_steps_appx_stub_enabled_prompt_still_deletes(monkeypatch, capsys):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    bin_dst = Path(_FAKE_REAL_INSTALL_PATH)

    calls: list = []
    removed: list = []
    # ntpath, not bare Path: see the sibling disabled-mutation test above.
    fake_local_app_data = ntpath.dirname(ntpath.dirname(ntpath.dirname(_FAKE_APPX_STUB_PATH)))
    monkeypatch.setenv("LOCALAPPDATA", fake_local_app_data)
    # See the sibling disabled-mutation test above for why this mirrors the
    # production join instead of reusing `_FAKE_APPX_STUB_PATH` verbatim.
    orphan_path = str(Path(fake_local_app_data) / "Microsoft" / "WindowsApps" / "python3.exe")
    monkeypatch.setattr(substrate, "_cygpath_w", lambda p: p)
    monkeypatch.setattr(substrate, "_win_user_path_entries", _fake_win_user_path_entries_for_windows_health_steps(already_present=True))
    monkeypatch.setattr(substrate, "_orphan_appx_stub", _fake_orphan_appx_stub(calls, orphan_path))
    monkeypatch.setattr(substrate, "_win_user_path_prepend", lambda *a, **k: True)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(os, "remove", lambda p: removed.append(p))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("COORDINATOR_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")

    _windows_health_steps(bin_dst, check_only=False)

    assert removed, (
        "with the guard unset, consenting to the prompt must still delete the stub"
    )
    assert "REFUSED" not in capsys.readouterr().err


# --- COORDINATOR_DISABLE_MACHINE_MUTATION coverage extension ----------------
#
# Regression coverage for state/bug-backlog/2026-08-06-coordinator-disable-
# machine-mutation-cov-70b1bc2d3e77.yaml and the sibling
# 2026-08-06-fnm-step-pipes-curl-into-bash-with-no-ma-e73ec94bb998.yaml:
# `_refuse_machine_mutation` used to gate only the two Windows PATH writes.
# Every site below now shares that same guard. Each pair proves the guard is
# a GATE, not a disable: the disabled case asserts on the absence of the
# underlying mutation (no unlink/write/subprocess spawn), never merely on a
# printed message; the unset case asserts the mutation still fires.


def test_prune_orphaned_static_bin_names_disabled_does_not_unlink(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    stale = bin_dst / "retired-tool"
    stale.write_text("stale", encoding="utf-8")
    _write_bin_manifest(bin_dst, frozenset({"retired-tool"}))

    _prune_orphaned_static_bin_names(bin_dst, frozenset(), check_only=False)

    assert stale.exists(), "disabled mutation must not prune the manifest-recorded file"
    assert "REFUSED" in capsys.readouterr().err


def test_prune_orphaned_static_bin_names_enabled_unlinks(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    monkeypatch.setattr(substrate.tempfile, "gettempdir", lambda: str(tmp_path / "_unrelated-temp-root"))
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    stale = bin_dst / "retired-tool"
    stale.write_text("stale", encoding="utf-8")
    _write_bin_manifest(bin_dst, frozenset({"retired-tool"}))

    _prune_orphaned_static_bin_names(bin_dst, frozenset(), check_only=False)

    assert not stale.exists(), "with the guard unset the prune must still delete"


def test_percolation_and_path_steps_disabled_skips_rc_block_writes(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    install_base = tmp_path / "home"
    install_base.mkdir()
    bin_dst = install_base / ".coordinator-claude-settings" / "bin"
    bin_dst.mkdir(parents=True)
    setup_src = tmp_path / "setup-src"
    setup_src.mkdir()

    calls: list = []
    monkeypatch.setattr(
        substrate,
        "write_path_entry_guard_blocks",
        lambda **kwargs: calls.append(kwargs) or {"modified": False, "already_present": True, "results": {}},
    )

    _percolation_and_path_steps(
        setup_src, [], [], [], str(install_base), bin_dst, check_only=False,
    )

    assert calls == [], "disabled mutation must never reach write_path_entry_guard_blocks"
    assert "REFUSED" in capsys.readouterr().err


def test_percolation_and_path_steps_enabled_writes_rc_block(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    monkeypatch.setattr(substrate.tempfile, "gettempdir", lambda: str(tmp_path / "_unrelated-temp-root"))
    install_base = tmp_path / "home"
    install_base.mkdir()
    bin_dst = install_base / ".coordinator-claude-settings" / "bin"
    bin_dst.mkdir(parents=True)
    setup_src = tmp_path / "setup-src"
    setup_src.mkdir()

    calls: list = []
    monkeypatch.setattr(
        substrate,
        "write_path_entry_guard_blocks",
        lambda **kwargs: calls.append(kwargs) or {"modified": False, "already_present": True, "results": {}},
    )

    _percolation_and_path_steps(
        setup_src, [], [], [], str(install_base), bin_dst, check_only=False,
    )

    assert len(calls) == 1, "with the guard unset the settings-home bin PATH block write must still run"
    assert calls[0]["sentinel_id"] == "SETTINGS_HOME_BIN"
    assert calls[0]["path_entry"] == str(install_base / ".agent-coordinator-settings" / "bin")


def test_rc_bin_path_entry_rewrites_only_the_legacy_component(tmp_path):
    from coordinator_core.install.substrate import _rc_bin_path_entry

    assert _rc_bin_path_entry(tmp_path / ".coordinator-claude-settings" / "bin") == str(
        tmp_path / ".agent-coordinator-settings" / "bin"
    )
    assert _rc_bin_path_entry(tmp_path / ".agent-coordinator-settings" / "bin") == str(
        tmp_path / ".agent-coordinator-settings" / "bin"
    )
    assert _rc_bin_path_entry(tmp_path / "custom-home" / "bin") == str(tmp_path / "custom-home" / "bin")


def test_percolation_and_path_steps_replaces_a_legacy_rc_block_with_the_new_name(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    monkeypatch.setattr(substrate.tempfile, "gettempdir", lambda: str(tmp_path / "_unrelated-temp-root"))
    monkeypatch.setattr("coordinator_core.install.shell_rc_guard.os.name", "posix")
    install_base = tmp_path / "home"
    new = install_base / ".agent-coordinator-settings"
    (new / "bin").mkdir(parents=True)
    legacy = install_base / ".coordinator-claude-settings"
    legacy.symlink_to(new, target_is_directory=True)
    setup_src = tmp_path / "setup-src"
    setup_src.mkdir()
    from coordinator_core.install import shell_rc_guard as rcg

    begin, end = rcg._sentinel_markers("SETTINGS_HOME_BIN")
    zshrc = install_base / ".zshrc"
    zshrc.write_text(f"{begin}\n{rcg._build_path_entry_body(str(legacy / 'bin'), 'append')}\n{end}\n")

    _percolation_and_path_steps(
        setup_src, [], [], [], str(install_base), legacy / "bin", check_only=False,
    )

    text = zshrc.read_text()
    assert ".coordinator-claude-settings" not in text and str(new / "bin") in text


@pytest.mark.parametrize("mutation_disabled", [True, False])
def test_c10a_steps_leave_legacy_whoami_dir_alone(monkeypatch, tmp_path, mutation_disabled):
    """Step C10a-1 (legacy `coordinator-whoami` real dir -> compat pointer) is
    retired: `_c10a_steps` never replaces the dir, whatever the mutation
    guard says."""
    if mutation_disabled:
        monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    else:
        monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
        monkeypatch.setattr(substrate.tempfile, "gettempdir", lambda: str(tmp_path / "_unrelated-temp-root"))
    install_base = tmp_path / "home"
    settings_home_path = tmp_path / "settings-home"
    plugin_root = tmp_path / "plugin-root"
    bin_dst = settings_home_path / "bin"
    for d in (install_base, settings_home_path, plugin_root, bin_dst):
        d.mkdir(parents=True)

    legacy_whoami = install_base / ".claude" / "coordinator-whoami"
    legacy_whoami.mkdir(parents=True)
    (legacy_whoami / "marker").write_text("real dir", encoding="utf-8")

    dst_whoami = settings_home_path / "coordinator-whoami"
    dst_whoami.mkdir(parents=True)
    (dst_whoami / "marker").write_text("already relocated", encoding="utf-8")

    rc = _c10a_steps(str(install_base), settings_home_path, plugin_root, bin_dst, check_only=False)

    assert rc == 0
    assert not _shared.is_pointer(legacy_whoami)
    assert (legacy_whoami / "marker").read_text(encoding="utf-8") == "real dir"


def test_c10a_steps_never_touches_a_legacy_venv(monkeypatch, tmp_path, capsys):
    """Step C10a-3 is deleted: `_c10a_steps` takes no venv flag and leaves a
    legacy `.coordinator-venv` untouched."""
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    install_base = tmp_path / "home"
    settings_home_path = tmp_path / "settings-home"
    plugin_root = tmp_path / "plugin-root"
    bin_dst = settings_home_path / "bin"
    for d in (install_base, settings_home_path, plugin_root, bin_dst):
        d.mkdir(parents=True)

    dst_whoami = settings_home_path / "coordinator-whoami"
    dst_whoami.mkdir(parents=True)
    (dst_whoami / "marker").write_text("already relocated", encoding="utf-8")
    (dst_whoami / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")

    legacy_venv = install_base / ".claude" / ".coordinator-venv"
    legacy_venv.mkdir(parents=True)
    (legacy_venv / "marker").write_text("legacy venv", encoding="utf-8")

    rc = _c10a_steps(str(install_base), settings_home_path, plugin_root, bin_dst, check_only=False)

    assert rc == 0
    assert legacy_venv.is_dir()
    assert "venv" not in capsys.readouterr().out


def test_stale_sitepackages_pointer_is_pruned_when_manifest_recorded_it(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    monkeypatch.setattr(substrate.tempfile, "gettempdir", lambda: str(tmp_path / "_unrelated-temp-root"))
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    pointer = bin_dst / "hook-sitepackages.txt"
    pointer.write_text("/old/site-packages", encoding="utf-8")
    substrate._write_bin_manifest(bin_dst, frozenset({"hook-sitepackages.txt", "keep"}))

    substrate._prune_orphaned_static_bin_names(bin_dst, frozenset({"keep"}), check_only=False)

    assert not pointer.exists()


def test_run_and_cli_expose_no_allow_venv_fallback():
    import inspect

    assert "allow_venv_fallback" not in inspect.signature(substrate.run).parameters
    with pytest.raises(SystemExit):
        substrate.main(["--allow-venv-fallback"])


def test_fnm_step_disabled_does_not_spawn_brew_or_curl(monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    monkeypatch.setattr(
        substrate.shutil, "which",
        lambda name: None if name == "fnm" else ("/usr/bin/brew" if name == "brew" else None),
    )

    calls: list = []
    monkeypatch.setattr(substrate, "_run", lambda *a, **k: calls.append(a) or None)
    monkeypatch.setattr(
        substrate.subprocess, "run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("subprocess.run must not be spawned")),
    )

    _fnm_step(check_only=False)

    assert calls == [], "disabled mutation must never spawn brew/curl"
    assert "REFUSED" in capsys.readouterr().err


def test_fnm_step_enabled_installs_via_brew(monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    monkeypatch.setenv("COORDINATOR_INSTALL_FNM", "1")
    monkeypatch.setattr(
        substrate.shutil, "which",
        lambda name: None if name == "fnm" else ("/usr/bin/brew" if name == "brew" else None),
    )

    calls: list = []

    class _FakeCompleted:
        returncode = 0

    monkeypatch.setattr(
        substrate, "_run",
        lambda argv, **k: calls.append(argv) or _FakeCompleted(),
    )

    _fnm_step(check_only=False)

    assert calls == [["brew", "install", "fnm"]], (
        "with the guard unset the brew install must still run"
    )


# --- resolve_hook_python_bin -- machine interpreter, not the venv pin -------
#
# Regression coverage for docs/plans/2026-08-14-the-venv-fallback-stops-
# being-something.md C2: the resolver used to call resolve_python_bin(),
# whose tier 1/2 is COORDINATOR_PYTHON / machine-local coordinator.python --
# the venv pin ensure_venv.py writes for purposes (a)/(b), unrelated to
# hooks. A box that merely HAS that pin set (e.g. for coordinator_whoami)
# got every hook command pointed at the venv regardless. This resolver must
# instead resolve the OS-detect (machine) tier directly, ignoring any pin.


def test_resolve_hook_python_bin_ignores_the_venv_pin(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    # A pin is present (as it would be on a box that ran ensure_venv.py for
    # purpose (a)/(b)) -- resolve_python_bin() would return this if called.
    monkeypatch.setenv("COORDINATOR_PYTHON", "/settings-home/.coordinator-venv/bin/python3")

    monkeypatch.setattr(pyresolve, "_is_windows", lambda: False)
    monkeypatch.setattr(pyresolve, "_resolve_non_windows", lambda: ("/usr/bin/python3", []))

    def _fail_if_called(*a, **k):
        raise AssertionError("resolve_python_bin (pin-aware) must not be called")

    monkeypatch.setattr(pyresolve, "resolve_python_bin", _fail_if_called)

    assert resolve_hook_python_bin() == "/usr/bin/python3"


def test_engine_site_prepended_only_when_stamp_matches_interpreter(monkeypatch, tmp_path):
    import sys

    from coordinator_core import ipc
    from coordinator_core.install import engine_interpreter

    site = tmp_path / ipc._ENGINE_SITE_DIR_NAME
    site.mkdir()
    monkeypatch.setattr("coordinator_core._settings_home.settings_home", lambda: tmp_path)
    monkeypatch.setattr(engine_interpreter, "engine_site_dir", lambda home=None: site)
    monkeypatch.setattr(sys, "path", list(sys.path))

    monkeypatch.setattr(engine_interpreter, "stamp", lambda home=None: (0, 0))
    ipc._prepend_engine_site()
    assert str(site) not in sys.path

    monkeypatch.setattr(engine_interpreter, "stamp", lambda home=None: None)
    ipc._prepend_engine_site()
    assert str(site) not in sys.path

    monkeypatch.setattr(
        engine_interpreter, "stamp", lambda home=None: tuple(sys.version_info[:2])
    )
    ipc._prepend_engine_site()
    assert sys.path[-1] == str(site)
    ipc._prepend_engine_site()
    assert sys.path.count(str(site)) == 1


def test_engine_site_absent_dir_skips_provider_import(monkeypatch, tmp_path):
    import sys

    from coordinator_core import ipc

    monkeypatch.setattr("coordinator_core._settings_home.settings_home", lambda: tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "coordinator_core.install.engine_interpreter", raising=False)
    ipc._prepend_engine_site()
    assert "coordinator_core.install.engine_interpreter" not in sys.modules
    assert str(tmp_path / ipc._ENGINE_SITE_DIR_NAME) not in sys.path


def test_engine_site_check_knows_every_settings_home(monkeypatch, tmp_path):
    import coordinator_core
    from coordinator_core import _settings_home

    assert set(coordinator_core._SETTINGS_DIR_NAMES) == {
        _settings_home.SETTINGS_DIR_NAME, _settings_home.LEGACY_SETTINGS_DIR_NAME,
    }
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    for n, name in enumerate(coordinator_core._SETTINGS_DIR_NAMES):
        for var in ("CLAUDE_HOME", "HOME"):
            base = tmp_path / f"{var}-{n}"
            monkeypatch.delenv("CLAUDE_HOME", raising=False)
            monkeypatch.setenv(var, str(base))
            if var == "HOME":
                monkeypatch.setenv("USERPROFILE", str(base))
            assert coordinator_core._no_engine_site_anywhere()
            (base / name / "engine-site").mkdir(parents=True)
            assert not coordinator_core._no_engine_site_anywhere()
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "empty"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "own"))
    assert coordinator_core._no_engine_site_anywhere()
    (tmp_path / "own" / "engine-site").mkdir(parents=True)
    assert not coordinator_core._no_engine_site_anywhere()


def test_a_process_with_no_engine_site_never_loads_the_settings_home(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_SETTINGS_HOME"}
    env.update(CLAUDE_HOME=str(tmp_path), PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    code = "import sys, coordinator_core; sys.exit('coordinator_core._settings_home' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], env=env, timeout=60).returncode == 0
    (tmp_path / ".agent-coordinator-settings" / "engine-site").mkdir(parents=True)
    assert subprocess.run([sys.executable, "-c", code], env=env, timeout=60).returncode == 1


def test_engine_site_gate_name_matches_provider():
    from coordinator_core import ipc
    from coordinator_core.install import engine_interpreter

    assert engine_interpreter.engine_site_dir().name == ipc._ENGINE_SITE_DIR_NAME


def test_resolve_hook_python_bin_ignores_the_engine_site(monkeypatch, tmp_path):
    import coordinator_core.pyresolve as pyresolve
    from coordinator_core.install import engine_interpreter

    monkeypatch.setattr(pyresolve, "_is_windows", lambda: False)
    monkeypatch.setattr(pyresolve, "_resolve_non_windows", lambda: ("/usr/bin/python3", []))
    monkeypatch.setattr(
        engine_interpreter, "stamp", lambda home=None: tuple(__import__("sys").version_info[:2])
    )
    assert resolve_hook_python_bin() == "/usr/bin/python3"


def test_resolve_hook_python_bin_resolves_windows_console_interpreter(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    captured = {}

    def _fake_resolve_windows(**kwargs):
        captured.update(kwargs)
        return "/machine/python.exe", []

    monkeypatch.setattr(pyresolve, "_is_windows", lambda: True)
    monkeypatch.setattr(pyresolve, "_resolve_windows", _fake_resolve_windows)
    monkeypatch.setattr(
        pyresolve, "_resolve_non_windows",
        lambda: (_ for _ in ()).throw(AssertionError("non-Windows tier must not run on a Windows host")),
    )

    assert resolve_hook_python_bin() == "/machine/python.exe"
    assert captured == {"prefer_windowless": False}


def test_resolve_hook_python_bin_empty_for_launcher_args(monkeypatch):
    import coordinator_core.pyresolve as pyresolve

    monkeypatch.setattr(pyresolve, "_is_windows", lambda: True)
    monkeypatch.setattr(pyresolve, "_resolve_windows", lambda **_: ("py", ["-3"]))
    assert resolve_hook_python_bin() == ""


def test_resolve_hook_python_bin_surfaces_resolution_error(monkeypatch, capsys):
    import coordinator_core.pyresolve as pyresolve

    def _raise():
        raise RuntimeError("no interpreter resolvable")

    monkeypatch.setattr(pyresolve, "_is_windows", _raise)

    result = resolve_hook_python_bin()
    assert result == ""
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "no interpreter resolvable" in err


# --- C13: forwarder-set gap closed -----------------------------------------
#
# docs/plans/2026-08-19-an-engine-root-is-a-stamped-build.md § C13. The three
# names the chunk's delta-measure found genuinely missing from the publish
# allowlist (`measure-amplification-discriminator`, `query-work-state`, and
# `classify-resolver-callers` -- the last, added by EM ruling 2026-08-19 after
# C7 landed that CLI post-dating this chunk body's last write) must resolve identically through BOTH surfaces this chunk
# touches:
#   - `_derive_agent_helper_target_map` (this module) -- the live-tree
#     installed-name -> on-disk-target map `exec_cli`'s published-vs-live
#     gate was measured against.
#   - the field-7 allowlist of the `agent-klabauter-coordinator-bin` row in
#     `setup/publish-targets.portable` -- the ONLY per-name inclusion list
#     `publish.py`/`substrate.py` consult (neither carries one itself; see
#     the chunk body's WHERE-THE-INCLUSION-LIST correction).
#
# Regression guard: a future rename/removal of any of the three that is not
# mirrored in the allowlist should fail this test rather than silently
# reintroduce the exec_cli-fallback-dependent gap C13 closed.
_C13_MEASURED_GAP_NAMES = (
    "measure-amplification-discriminator",
    "query-work-state",
    "classify-resolver-callers",
)


def _publish_allowlist_names() -> "set[str]":
    """Field-7 allowlist of the `agent-klabauter-coordinator-bin` row in
    `setup/publish-targets.portable` (repo-tracked copy), split on the
    comma-separated allowlist field. Row shape: 7 pipe-separated fields,
    field 7 (index 6) is the comma-separated filename allowlist -- see
    `verify-publish-targets-portable-sync.py`'s own docstring for the field
    layout this mirrors."""
    portable_path = (
        Path(__file__).resolve().parents[2] / "setup" / "publish-targets.portable"
    )
    for line in portable_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("agent-klabauter-coordinator-bin|"):
            fields = line.split("|")
            return set(fields[6].split(","))
    raise AssertionError(
        "agent-klabauter-coordinator-bin row not found in "
        f"{portable_path}"
    )


def test_c13_measured_gap_names_present_in_publish_allowlist():
    allowlist_names = _publish_allowlist_names()
    for installed_name in _C13_MEASURED_GAP_NAMES:
        assert installed_name in allowlist_names or any(
            n.startswith(installed_name + ".") for n in allowlist_names
        ), f"{installed_name} missing from publish-targets.portable allowlist"


def test_c13_target_map_and_publish_allowlist_agree_on_measured_gap_names():
    agent_bin = Path(__file__).resolve().parents[2] / "coordinator" / "bin"
    target_map = _derive_agent_helper_target_map(agent_bin)
    allowlist_names = _publish_allowlist_names()

    for installed_name in _C13_MEASURED_GAP_NAMES:
        assert installed_name in target_map, (
            f"{installed_name} not resolvable via "
            "_derive_agent_helper_target_map against the live tree"
        )
        ondisk_target = target_map[installed_name]
        assert ondisk_target in allowlist_names, (
            f"{installed_name} -> {ondisk_target} resolved by "
            "_derive_agent_helper_target_map but that on-disk filename is "
            "absent from publish-targets.portable's allowlist"
        )


def test_duplicate_cli_pair_warning_goes_to_stderr_not_stdout(tmp_path, capsys):
    """The duplicate-pair WARNING fires on the clean path; stdout carries the
    doctor probe's JSON contract, so the warning must never land there."""
    agent_bin = tmp_path / "bin"
    agent_bin.mkdir()
    (agent_bin / "some-cli").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (agent_bin / "some-cli.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")

    target_map = _derive_agent_helper_target_map(agent_bin)

    captured = capsys.readouterr()
    assert target_map.get("some-cli") == "some-cli.py"
    assert captured.out == ""
    assert "duplicate CLI pair" in captured.err


def test_ipc_import_stamps_the_engine_site_without_loading_the_provisioning_half(tmp_path):
    import json
    import subprocess
    import sys

    site = tmp_path / "engine-site"
    site.mkdir()
    (site / ".engine-site-stamp").write_text("%d.%d\n" % sys.version_info[:2], encoding="utf-8")
    probe = (
        "import json, sys; import coordinator_core.ipc as ipc; "
        "from coordinator_core.install import engine_interpreter as ei; "
        "print(json.dumps({'site_last': sys.path[-1], 'loaded': sorted(m for m in ("
        "'coordinator_core.install.write_surface', 'coordinator_core.install.timeouts') if m in sys.modules), "
        "'surface': ei.WRITE_SURFACE.writer_id}))"
    )
    import os

    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)}
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env, timeout=120, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    seen = json.loads(out.stdout.strip().splitlines()[-1])
    assert seen["site_last"] == str(site)
    assert seen["loaded"] == []
    assert seen["surface"] == "engine-site-provider"


_REAL_PLUGIN_ROOT = str(Path(__file__).resolve().parents[2] / "coordinator")


def test_register_hardware_concern_writes_through_replace_verb_and_keeps_every_key(tmp_path, monkeypatch):
    reg = tmp_path / "ml"
    reg.mkdir()
    live = reg / "registry.toml"
    live.write_text('schema = 1\nconcerns = ["unreal"]\n[repos]\nkeep = "/x"\n', encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))

    substrate._register_hardware_concern(live, _REAL_PLUGIN_ROOT)

    text = live.read_text(encoding="utf-8")
    assert '"hardware"' in text and '"unreal"' in text and 'keep = "/x"' in text
    assert sorted(p.name for p in reg.iterdir() if p.name != ".registry-write.os-lock") == ["registry.toml"]
    before = live.read_bytes()
    substrate._register_hardware_concern(live, _REAL_PLUGIN_ROOT)
    assert live.read_bytes() == before


def test_register_hardware_concern_refused_write_leaves_registry_byte_identical(tmp_path, monkeypatch, capsys):
    import subprocess

    from coordinator_core import machine_local_spawn

    reg = tmp_path / "ml"
    reg.mkdir()
    live = reg / "registry.toml"
    live.write_text('schema = 1\nconcerns = ["unreal"]\n', encoding="utf-8")
    before = live.read_bytes()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.setattr(
        machine_local_spawn, "run_bounded",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "refused\n"),
    )

    substrate._register_hardware_concern(live, _REAL_PLUGIN_ROOT)

    assert live.read_bytes() == before
    assert "could not update" in capsys.readouterr().err
