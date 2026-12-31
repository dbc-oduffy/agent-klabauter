"""Characterization + parity tests for coordinator_core.install.maximalist.

Port of: install-maximalist.sh (DoE 6fb5fb37, 2026-07-22, 622 lines).

These tests independently re-derive parity against the bash oracle's OWN
documented control-flow contract (read directly from
install-maximalist.sh's control flow, not from this port's own
transcription):
  - `run_required` phases halt the WHOLE chain on first non-zero exit
    (`exit "$rc"` inside the bash helper) -- Test: halts_on_required_failure.
  - `run_advisory` phases (Step 7
    scaffold-canonical-structure) log a WARN and continue; the chain reaches
    every later phase and the overall exit code is 1 (FAILED), not the
    advisory phase's own rc -- Test: advisory_failure_continues_chain.
  - `--check-only` skips ONLY the phases the oracle documents as
    mutating-and-skippable (Step 3.5c gen-settings-hooks.sh has no dry-run
    mode; Step 9 platform-localize; Phase 7 Step 0 setup-state record;
    seeding repos.content_root) while Step 7.5 check-install-singularity
    ALWAYS runs (the oracle calls it unconditionally, no CHECK_ONLY guard)
    -- Test: check_only_skips_mutating_not_singularity.
  - A5 permission preservation: the claude-author wrapper install must land
    executable at the destination even from a non-executable-by-default
    copy path -- Test: claude_author_wrapper_preserves_exec_bit.

2026-07-21 (retire-all-bash C13): the ten remaining `["bash", ...]` per-phase
spawns (detect-existing-claude-home, install-health-run,
gen-claude-author-launcher, register-coordinator-mirror,
check-install-singularity, capture-fan-out-threshold, platform-localize,
coordinator-setup-state) are now direct in-process calls into
coordinator_core.ops/.install/.hooks modules that ALREADY lived in this
package (the DoE-side .sh/.py files they used to spawn were themselves only
thin polyglot trampolines back into these same modules). The bash-stub-tree
mechanism (`_BASH_SUB_SCRIPTS` / `_write_bash_stub`) this file used to build
for those ten is retired along with them -- coverage moves to Python `_fake_*`
monkeypatches, the same pattern already used for Step 6/Step 7/Step 3.5c
(`_fake_scaffold` / `_fake_gen_settings_hooks`). Each
real engine module has its own co-located pytest coverage (test_capture_fan_out_threshold.py, etc.) -- this file only proves
maximalist.py reaches each one, in order, with the right argv/rc-propagation,
and that no `bash` subprocess is spawned to get there.

Step 9 (platform-localize) note: the bash oracle's "installed script not
found" WARN+FAILED-without-halting asymmetry is RETIRED, not reproduced --
calling coordinator_core.hooks.platform_localize.main in-process, there is no
longer a per-machine file whose absence is observable (see maximalist.py's
module docstring). `test_platform_localize_missing_sets_failed_without_halting`
is removed accordingly; Step 9 is now a plain run_required phase, covered by
the same order/halting tests as its siblings.
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

from coordinator_core.hooks import platform_localize as _platform_localize_module
from coordinator_core.install import check_install_singularity as _singularity_module
from coordinator_core.install import gen_settings_hooks as _gen_hooks_module
from coordinator_core.install import maximalist
from coordinator_core.install import scaffold_structure as _scaffold_module
from coordinator_core.install import substrate as _substrate_module
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops import capture_fan_out_threshold as _threshold_module
from coordinator_core.ops import coordinator_setup_state as _setup_state_module
from coordinator_core.ops import detect_existing_claude_home as _detect_module
from coordinator_core.ops import gen_claude_author_launcher as _launcher_module
from coordinator_core.ops import install_health_run as _health_module
from coordinator_core.ops import register_coordinator_mirror as _mirror_module

pytestmark = pytest.mark.complete


# ---------------------------------------------------------------------------
# Fixtures / stub-tree builder
# ---------------------------------------------------------------------------


def _rc_env(name: str) -> str:
    return "RC_" + name.upper().replace("-", "_").replace(".", "_")


def _log_call(step_name: str, argv) -> None:
    call_log = Path(os.environ["CALL_LOG"])
    suffix = (" " + " ".join(argv)) if argv else ""
    with call_log.open("a") as f:
        f.write(f"{step_name}{suffix}\n")


def _make_fake_op_main(step_name: str):
    """Factory for a `main(argv, ...) -> int` stand-in matching the shared
    call-log + RC-env-var failure-injection convention every ops-module fake
    in this file follows -- proves ordering/halting/rc-propagation without
    touching real disk/registry/network state."""

    def _fake(argv=None, **_kwargs):
        argv = list(argv) if argv else []
        _log_call(step_name, argv)
        return int(os.environ.get(_rc_env(step_name), "0"))

    return _fake


_fake_detect_existing_claude_home = _make_fake_op_main("detect-existing-claude-home")
_fake_install_health_run = _make_fake_op_main("install-health-run")
_fake_gen_claude_author_launcher = _make_fake_op_main("gen-claude-author-launcher")
_fake_register_coordinator_mirror = _make_fake_op_main("register-coordinator-mirror")
_fake_check_install_singularity = _make_fake_op_main("check-install-singularity")
_fake_capture_fan_out_threshold = _make_fake_op_main("capture-fan-out-threshold")
_fake_platform_localize = _make_fake_op_main("platform-localize")
_real_record_setup_concluded = _setup_state_module.record_setup_concluded


def _make_recording_record_setup_concluded(receipts):
    """Stands in for `record_setup_concluded`: logs the call-log line and keeps the receipt it was handed."""

    def _record(receipt, env=None):
        _log_call("coordinator-setup-state", [])
        receipts.append(receipt)
        return int(os.environ.get(_rc_env("coordinator-setup-state"), "0"))

    return _record


def _fake_scaffold(root, manifest_root, *, dry_run=False):
    """Stands in for coordinator_core.install.scaffold_structure.
    scaffold_canonical_structure -- logs a call-log line (ordering
    assertions) and honors the same RC_SCAFFOLD_CANONICAL_STRUCTURE
    env-var failure-injection convention (_rc_env), without touching
    real disk or a real canonical-structure.yaml manifest."""
    call_log = Path(os.environ["CALL_LOG"])
    suffix = " --dry-run" if dry_run else ""
    with call_log.open("a") as f:
        f.write(f"scaffold-canonical-structure{suffix}\n")
    rc = int(os.environ.get("RC_SCAFFOLD_CANONICAL_STRUCTURE", "0"))
    if rc != 0:
        raise _scaffold_module.ScaffoldError(
            f"[scaffold-canonical-structure] simulated failure (rc={rc})"
        )
    return _scaffold_module.ScaffoldResult()


# Captured at import time, BEFORE the stub_env fixture swaps the module
# attribute for `_fake_gen_settings_hooks` -- the kill-switch test needs the
# genuine generator back.
_REAL_GENERATE = _gen_hooks_module.generate


def _fake_gen_settings_hooks(out_path=None, hooks_json_override=None, coordinator_root_override=None):
    """Stands in for coordinator_core.install.gen_settings_hooks.generate --
    logs a call-log line (ordering assertions) and honors the same
    RC_GEN_SETTINGS_HOOKS env-var failure-injection convention the other
    fakes use, without touching the developer's real ~/.claude/settings.json.
    The real generator has its own co-located coverage in
    test_gen_settings_hooks.py."""
    call_log = Path(os.environ["CALL_LOG"])
    with call_log.open("a") as f:
        f.write("gen-settings-hooks\n")
    rc = int(os.environ.get("RC_GEN_SETTINGS_HOOKS", "0"))
    if rc != 0:
        raise _gen_hooks_module.GenSettingsHooksError(
            f"[gen-settings-hooks] simulated failure (rc={rc})"
        )


def _build_stub_tree(tmp_path: Path) -> Dict[str, Path]:
    coord_root = tmp_path / "clone" / "coordinator"
    doe_clone = coord_root.parent
    claude_home = tmp_path / "home"

    (coord_root / "bin").mkdir(parents=True)
    (coord_root / "lib").mkdir(parents=True)
    (claude_home / ".claude" / "bin").mkdir(parents=True)

    # `agent_klabauter_root` is a SEPARATE fixture tree from `coord_root` -- the
    # executable `bin/` surface (`claude-author`)
    # migrated wholesale to agent-klabauter in commit `b644d5a9` (2026-07-22),
    # so production code now resolves these paths under
    # `<agent_klabauter_root>/coordinator/bin/...`, distinct from the DoE clone's
    # `coord_root` (which still correctly houses `templates/`). Mirroring
    # that split here (rather than leaving these files under `coord_root/bin`)
    # is what lets this fixture prove the real call sites resolve the right
    # root for each -- a stub tree that put both under one root could not
    # distinguish "resolved coord_root" from "resolved agent_klabauter_root" by
    # accident.
    agent_klabauter_root = tmp_path / "agent-klabauter"
    (agent_klabauter_root / "coordinator" / "bin").mkdir(parents=True)

    # claude-author wrapper source -- installed via pure-Python cp+chmod, not a
    # subprocess call; content is irrelevant, executability + copy fidelity is.
    wrapper_src = agent_klabauter_root / "coordinator" / "bin" / "claude-author.py"
    wrapper_src.write_text("#!/bin/sh\necho fake-claude-author\n")
    wrapper_src.chmod(0o755)

    return {
        "coord_root": coord_root,
        "doe_clone": doe_clone,
        "claude_home": claude_home,
        "agent_klabauter_root": agent_klabauter_root,
    }


def _make_stub_substrate_run(settings_bin_dir: Path):
    """Factory for the `stub_env` substrate stand-in.

    Under the OLD copy-based claude-author wrapper install, a no-op substrate
    stub was harmless -- the wrapper was copied straight from `wrapper_src`,
    independent of substrate having run. C2 repointed the POSIX wrapper
    install to a SYMLINK onto `<settings_bin>/claude-author`, the file the real
    `_install_bin_resolvers` (inside `substrate.run`) writes -- so a bare
    no-op stub leaves that symlink dangling. This stand-in creates the same
    `<settings_bin>/claude-author` stand-in file (with an exec bit) the real
    resolver would have written, so the symlink under test resolves to a
    real target and the fixture stays honest about the new dependency
    instead of softening the assertion.
    """

    def _stub_substrate_run(setup_only, check_only):
        settings_bin_dir.mkdir(parents=True, exist_ok=True)
        target = settings_bin_dir / "claude-author"
        if not check_only:
            target.write_text("#!/bin/sh\necho fake-resolved-claude-author\n")
            target.chmod(0o755)
        return 0

    return _stub_substrate_run


@pytest.fixture
def stub_env(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    paths = _build_stub_tree(tmp_path)
    call_log = tmp_path / "call.log"
    call_log.write_text("")
    monkeypatch.setenv("CALL_LOG", str(call_log))
    # Neutralize the real install-substrate implementation -- it has its own
    # co-located test coverage; this module only needs to prove it calls
    # `.run()` and propagates rc correctly. It must still create the
    # `<settings_bin>/claude-author` file the real resolver would have written
    # (see `_make_stub_substrate_run`), since C2's symlink-based claude-author
    # wrapper install now depends on it.
    settings_home = tmp_path / "settings-home"
    settings_home.mkdir(parents=True, exist_ok=True)
    settings_bin_dir = settings_home / "bin"
    monkeypatch.setattr(_substrate_module, "run", _make_stub_substrate_run(settings_bin_dir))
    # Step 7 is native (Port D) -- stand in for the real scaffold logic,
    # which has its own co-located coverage in test_scaffold_structure.py.
    monkeypatch.setattr(_scaffold_module, "scaffold_canonical_structure", _fake_scaffold)
    # Step 3.5c is native (DR-059 bash kill) -- stand in for the real
    # generator, which would otherwise resolve the DEVELOPER'S real
    # ~/.claude/settings.json as its default --out.
    monkeypatch.setattr(_gen_hooks_module, "generate", _fake_gen_settings_hooks)
    # The ten C13 bridges are native -- stand in for each real engine module's
    # `main`, which would otherwise touch the developer's real registry,
    # ~/.claude, and machine-local state. Each real module has its own
    # co-located pytest coverage.
    monkeypatch.setattr(_detect_module, "main", _fake_detect_existing_claude_home)
    monkeypatch.setattr(_health_module, "main", _fake_install_health_run)
    monkeypatch.setattr(_launcher_module, "main", _fake_gen_claude_author_launcher)
    monkeypatch.setattr(_mirror_module, "main", _fake_register_coordinator_mirror)
    monkeypatch.setattr(_singularity_module, "main", _fake_check_install_singularity)
    monkeypatch.setattr(_threshold_module, "main", _fake_capture_fan_out_threshold)
    monkeypatch.setattr(_platform_localize_module, "main", _fake_platform_localize)
    # Hide powershell from the Defender offer so the run skips it instead of spawning the admin probe (~0.2s/run);
    # the offer's own tests call `_defender_offer` directly under their own monkeypatching.
    _real_which = maximalist.shutil.which
    monkeypatch.setattr(
        maximalist.shutil,
        "which",
        lambda cmd, *a, **kw: None if str(cmd).lower() in ("powershell.exe", "pwsh") else _real_which(cmd, *a, **kw),
    )
    # compileall is a real interpreter spawn over the whole package (~0.6s per run);
    # the tests that assert on it install their own fake over this default.
    monkeypatch.setattr(
        maximalist,
        "_run_compileall",
        lambda interp, pkg_root: subprocess.CompletedProcess([interp], 0, stdout="", stderr=""),
    )
    receipts = []
    monkeypatch.setattr(
        _setup_state_module, "record_setup_concluded", _make_recording_record_setup_concluded(receipts)
    )
    # register-coordinator-mirror's own DoE-local "coordinator live path"
    # resolution (native resolve_content_root() / claude-home plugins
    # fallback, out of C13's scope) is stubbed to a fixed value so the phase
    # under test never resolves either.
    monkeypatch.setattr(
        maximalist, "_resolve_coordinator_live_path", lambda: "/fake/coordinator/live"
    )
    # The real `machine-local` CLI IS on PATH during tests (it's an installed
    # binary, not sandboxed away) -- Step 7 Phase-2's repos.content_root seed
    # (maximalist.py ~line 519-524) shells out to it whenever
    # shutil.which("machine-local") resolves. If COORDINATOR_SETTINGS_HOME
    # were merely unset, the real CLI would fall back to resolving the
    # developer's REAL settings-home (~/.coordinator-claude-settings) and
    # overwrite repos.content_root with this test's tmp_path, corrupting the
    # real machine-local registry once tmp_path is reaped. Redirect it to an
    # isolated tmp settings-home instead so any write the real CLI performs
    # lands in the sandbox, never the developer's real registry. (`settings_home`
    # was already created above, ahead of the substrate stub install, since
    # `_make_stub_substrate_run` needs `settings_bin_dir` to exist under it.)
    # MACHINE_LOCAL_REGISTRY_DIR is the CLI's rung-1 override, so it survives a
    # test body's later delenv of COORDINATOR_SETTINGS_HOME/CLAUDE_HOME/HOME and the
    # spawned seed can never resolve the live registry.
    # An EMPTY dir, not sandbox_registry_dir's live-seeded copy: the install resolves
    # repos.agent_klabauter through the registry, so a live copy would redirect it at the real repo.
    registry_dir = tmp_path / "ml-registry"
    registry_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry_dir))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    return {
        **paths,
        "call_log": call_log,
        "settings_bin": settings_bin_dir,
        "receipts": receipts,
        "registry_dir": registry_dir,
    }


def _log_lines(call_log: Path):
    return [l for l in call_log.read_text().splitlines() if l.strip()]


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def test_help_prints_usage_and_exits_zero(capsys):
    rc = maximalist.main(["--help"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "install-maximalist.sh" in out
    assert "--check-only" in out


def test_unrecognized_argument_exits_two(capsys):
    rc = maximalist.main(["--bogus-flag"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "unrecognized argument: --bogus-flag" in err


def test_main_requires_plugin_root_and_doe_clone_env(monkeypatch):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.delenv("REPO_CONTENT_ROOT", raising=False)
    rc = maximalist.main([])
    assert rc == 1


# ---------------------------------------------------------------------------
# Core orchestration semantics
# ---------------------------------------------------------------------------

def test_full_success_returns_zero_and_calls_every_phase_in_order(stub_env):
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    expected_order = [
        "detect-existing-claude-home",
        "install-health-run",
        "gen-claude-author-launcher",
        "gen-settings-hooks",
        "register-coordinator-mirror",
        "scaffold-canonical-structure",
        "check-install-singularity",
        "capture-fan-out-threshold",
        "platform-localize",
        "coordinator-setup-state",
    ]
    # Subsequence, not exact-equality: the oracle's own order is what's
    # asserted here; unrelated interleavings (e.g. no calls at all between
    # two adjacent expected names) aren't expected given the stub tree.
    assert names == expected_order


def test_registry_seeds_run_before_install_health_run(stub_env, capsys):
    """install-health-run's trusted-root guard anchors on the `repos.content_root`
    and `repos.agent_klabauter` keys; on a fresh home it must run after they are
    seeded or it refuses the coordinator clone and halts the chain
    (claude-klabauter#15)."""
    maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    out = capsys.readouterr().out
    health = out.index("install-health-run (Phase 3 Step 1b")
    assert out.index("Seed repos.content_root registry key") < health
    assert out.index("Seed repos.agent_klabauter registry key") < health


def test_standalone_plugin_clone_skips_the_doe_launch_chain(stub_env):
    """A consumer install hands the published plugin itself as the clone --
    `.claude-plugin/plugin.json` at its root, no `coordinator/` -- so there is
    no content-repo launcher to wrap and no claude-author to launch. Those phases skip;
    the rest of the chain still runs and succeeds."""
    plugin = stub_env["claude_home"].parent / "coordinator-claude"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(plugin),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    assert "gen-claude-author-launcher" not in names
    assert "gen-settings-hooks" in names
    assert "coordinator-setup-state" in names


def test_halts_on_required_failure(stub_env, monkeypatch):
    monkeypatch.setenv(_rc_env("gen-claude-author-launcher"), "1")
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 1
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    assert "gen-claude-author-launcher" in names
    # Nothing after the halted required phase ran.
    assert "gen-settings-hooks" not in names
    assert "register-coordinator-mirror" not in names
    assert "coordinator-setup-state" not in names


def test_advisory_failure_continues_chain_to_completion(stub_env, monkeypatch):
    # Step 7 scaffold-canonical-structure is the advisory phase injected here.
    monkeypatch.setenv("RC_SCAFFOLD_CANONICAL_STRUCTURE", "1")
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    # Overall run reports FAILED (1) even though no phase halted early.
    assert rc == 1
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    assert "scaffold-canonical-structure" in names
    # Every later phase still ran; the advisory failure does not withhold the receipt.
    assert "check-install-singularity" in names
    assert "coordinator-setup-state" in names


def test_step7_scaffold_raw_oserror_is_advisory_not_fatal(stub_env, monkeypatch):
    # AC D3): scaffold_structure's raw
    # filesystem writes (mkdir/touch/write_text/copyfile) can raise an
    # unwrapped OSError/PermissionError, not just ScaffoldError. Step 7 must
    # degrade this to the same WARN...continuing (advisory, not fatal) path,
    # not let it propagate and abort the whole install.
    def _raise_raw_oserror(root, manifest_root, *, dry_run=False):
        raise PermissionError("simulated raw fs error, not a ScaffoldError")

    monkeypatch.setattr(_scaffold_module, "scaffold_canonical_structure", _raise_raw_oserror)
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    # Advisory disposition: overall run reports FAILED (1), but the chain was
    # NOT halted -- every later required phase still ran.
    assert rc == 1
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    assert "check-install-singularity" in names
    assert "capture-fan-out-threshold" in names
    assert "coordinator-setup-state" in names


def test_check_only_skips_mutating_not_singularity(stub_env):
    rc = maximalist.run(
        check_only=True,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    # gen-settings-hooks has no dry-run mode -- skipped entirely.
    assert "gen-settings-hooks" not in names
    # Phase 7 Step 0 receipt is mutating -- skipped.
    assert "coordinator-setup-state" not in names
    # platform-localize skipped entirely under check-only.
    assert "platform-localize" not in names
    # check-install-singularity has NO check-only guard in the oracle --
    # it always runs.
    assert "check-install-singularity" in names
    # Read-only phases still ran with --check-only forwarded.
    log_text = stub_env["call_log"].read_text()
    assert "gen-claude-author-launcher --check-only" in log_text
    assert "scaffold-canonical-structure --dry-run" in log_text


def test_allow_venv_fallback_flag_is_rejected():
    with pytest.raises(maximalist._UsageError):
        maximalist._parse_args(["--allow-venv-fallback"])


def test_compileall_interpreters_resolves_path_python(monkeypatch):
    monkeypatch.setattr(maximalist.shutil, "which", lambda n: "/x/python3" if n == "python3" else None)
    assert maximalist._compileall_interpreters() == ["/x/python3"]
    monkeypatch.setattr(maximalist.shutil, "which", lambda n: None)
    assert maximalist._compileall_interpreters() == []


def test_compileall_failure_is_advisory_not_fatal(stub_env, monkeypatch):
    """A compileall failure under one interpreter must WARN and continue --
    never halt the chain or fail the underlying phase's own required-ness."""
    monkeypatch.setattr(maximalist, "_compileall_interpreters", lambda *_a, **_kw: ["/fake/python3"])

    def fake_run_compileall(interp, pkg_root):
        import subprocess as _sp

        return _sp.CompletedProcess([interp], 1, stdout="", stderr="SyntaxError: boom")

    monkeypatch.setattr(maximalist, "_run_compileall", fake_run_compileall)

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    # Advisory disposition: overall run reports FAILED (1), chain not halted.
    assert rc == 1
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    assert "scaffold-canonical-structure" in names
    assert "coordinator-setup-state" in names


def test_compileall_skipped_under_check_only(stub_env, monkeypatch):
    """--check-only must write no .pyc -- compileall must not even be invoked."""
    calls = []
    monkeypatch.setattr(
        maximalist, "_run_compileall", lambda interp, pkg_root: calls.append(interp)
    )

    rc = maximalist.run(
        check_only=True,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    assert calls == []


def test_compileall_runs_under_each_resolved_interpreter(stub_env, monkeypatch):
    monkeypatch.setattr(
        maximalist, "_compileall_interpreters",
        lambda *_a, **_kw: ["/fake/base-python3", "/fake/venv-python"],
    )
    calls = []

    def fake_run_compileall(interp, pkg_root):
        import subprocess as _sp

        calls.append(interp)
        return _sp.CompletedProcess([interp], 0, stdout="", stderr="")

    monkeypatch.setattr(maximalist, "_run_compileall", fake_run_compileall)

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    assert calls == ["/fake/base-python3", "/fake/venv-python"]


@pytest.mark.skipif(
    os.name == "nt",
    reason="POSIX-only invariant: on Windows the wrapper install stays the "
    "unchanged shutil.copy2 + chmod path (byte-for-byte AC10), which has no "
    "symlink to assert against -- os.readlink()/os.path.islink() are POSIX-"
    "only concepts, and NTFS regular files always report rw-rw-rw- "
    "(0o666) regardless of os.chmod(..., 0o111), so there is no "
    "platform-appropriate substitute assertion to make here (A5/C2).",
)
def test_claude_author_wrapper_symlinks_to_settings_bin_target(stub_env, monkeypatch):
    """C2 invariant: on POSIX, ``~/.local/bin/claude-author`` is a SYMLINK onto
    ``<settings_bin>/claude-author`` (the file the real ``_install_bin_resolvers``
    -- invoked earlier in the same install pass via ``substrate.run`` --
    writes), not an independent copy. The exec bit under a symlink lives on
    the TARGET, not the link itself, so this asserts the resolved target is
    executable rather than checking the link's own (irrelevant) mode."""
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    dst = stub_env["claude_home"] / ".local" / "bin" / "claude-author"
    expected_target = stub_env["settings_bin"] / "claude-author"
    assert dst.is_symlink(), "claude-author wrapper must be a symlink under C2, not a copy"
    assert Path(os.readlink(dst)) == expected_target
    resolved = dst.resolve()
    assert resolved.is_file()
    mode = resolved.stat().st_mode
    assert mode & stat.S_IXUSR, "resolved claude-author wrapper target must stay executable (A5)"


# ---------------------------------------------------------------------------
# C2 -- claude-author wrapper symlink idempotency (must no-op when already
# correct, and must replace a stale REGULAR FILE, a broken link, or a
# wrong-target link). These call `_install_claude_author_wrapper` directly
# rather than through the full `maximalist.run()` chain, since only the
# wrapper-install step's own idempotency contract is under test here.
# ---------------------------------------------------------------------------


def _run_install_claude_author_wrapper(stub_env, monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    orch = maximalist._Orchestrator()
    settings_bin = str(stub_env["settings_bin"])
    maximalist._install_claude_author_wrapper(
        str(stub_env["coord_root"]),
        str(stub_env["claude_home"]),
        False,
        orch,
        str(stub_env["agent_klabauter_root"]),
        settings_bin,
    )
    return stub_env["claude_home"] / ".local" / "bin" / "claude-author"


# AC6 (docs/plans/2026-08-13-one-shared-symlink-capability-guard.md): gates a POSIX-only C2 symlink CONTRACT, not host symlink capability -- leave as os.name, do not swap for the shared probe.
@pytest.mark.skipif(os.name == "nt", reason="POSIX-only C2 symlink contract; see test above.")
def test_claude_author_wrapper_symlink_noops_when_already_correct(stub_env, monkeypatch):
    """Directly re-running the install step against an already-correct
    symlink must not unlink/relink it -- the existing inode identity (and
    mtime) is preserved."""
    # Prime the real link target the same way substrate.run's stub would.
    settings_bin = stub_env["settings_bin"]
    settings_bin.mkdir(parents=True, exist_ok=True)
    target = settings_bin / "claude-author"
    target.write_text("#!/bin/sh\necho fake\n")
    target.chmod(0o755)

    dst = _run_install_claude_author_wrapper(stub_env, monkeypatch)
    assert dst.is_symlink()
    before_inode = dst.lstat().st_ino

    dst2 = _run_install_claude_author_wrapper(stub_env, monkeypatch)
    assert dst2.is_symlink()
    assert dst2.lstat().st_ino == before_inode
    assert Path(os.readlink(dst2)) == target


# AC6 (docs/plans/2026-08-13-one-shared-symlink-capability-guard.md): gates a POSIX-only C2 symlink CONTRACT, not host symlink capability -- leave as os.name, do not swap for the shared probe.
@pytest.mark.skipif(os.name == "nt", reason="POSIX-only C2 symlink contract; see test above.")
def test_claude_author_wrapper_symlink_replaces_stale_regular_file(stub_env, monkeypatch):
    """The live-machine state right now: `~/.local/bin/claude-author` is a
    stale REGULAR FILE left over from the pre-C2 shutil.copy2 install. The
    install step must replace it with a symlink onto <settings_bin>/claude-author,
    not skip it or fail because something already exists at the destination."""
    settings_bin = stub_env["settings_bin"]
    settings_bin.mkdir(parents=True, exist_ok=True)
    target = settings_bin / "claude-author"
    target.write_text("#!/bin/sh\necho fake\n")
    target.chmod(0o755)

    dst = stub_env["claude_home"] / ".local" / "bin" / "claude-author"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("#!/bin/sh\necho stale-pre-C2-copy\n")
    dst.chmod(0o755)
    assert dst.is_file() and not dst.is_symlink()

    result = _run_install_claude_author_wrapper(stub_env, monkeypatch)
    assert result.is_symlink(), "stale regular file must be replaced with a symlink"
    assert Path(os.readlink(result)) == target


# AC6 (docs/plans/2026-08-13-one-shared-symlink-capability-guard.md): gates a POSIX-only C2 symlink CONTRACT, not host symlink capability -- leave as os.name, do not swap for the shared probe.
@pytest.mark.skipif(os.name == "nt", reason="POSIX-only C2 symlink contract; see test above.")
def test_claude_author_wrapper_symlink_replaces_broken_link(stub_env, monkeypatch):
    """A dangling symlink (target since deleted) must be replaced, not left
    broken or treated as fatal."""
    settings_bin = stub_env["settings_bin"]
    settings_bin.mkdir(parents=True, exist_ok=True)
    target = settings_bin / "claude-author"
    target.write_text("#!/bin/sh\necho fake\n")
    target.chmod(0o755)

    dst = stub_env["claude_home"] / ".local" / "bin" / "claude-author"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.symlink_to(settings_bin / "nonexistent-target")
    assert os.path.islink(dst) and not dst.exists()

    result = _run_install_claude_author_wrapper(stub_env, monkeypatch)
    assert result.is_symlink()
    assert Path(os.readlink(result)) == target
    assert result.resolve().is_file()


# AC6 (docs/plans/2026-08-13-one-shared-symlink-capability-guard.md): gates a POSIX-only C2 symlink CONTRACT, not host symlink capability -- leave as os.name, do not swap for the shared probe.
@pytest.mark.skipif(os.name == "nt", reason="POSIX-only C2 symlink contract; see test above.")
def test_claude_author_wrapper_symlink_replaces_wrong_target_link(stub_env, monkeypatch):
    """A symlink pointing at the WRONG target (e.g. a stale settings-home
    path) must be re-pointed at the current <settings_bin>/claude-author."""
    settings_bin = stub_env["settings_bin"]
    settings_bin.mkdir(parents=True, exist_ok=True)
    target = settings_bin / "claude-author"
    target.write_text("#!/bin/sh\necho fake\n")
    target.chmod(0o755)

    wrong_target_dir = stub_env["claude_home"] / "old-settings-home" / "bin"
    wrong_target_dir.mkdir(parents=True, exist_ok=True)
    wrong_target = wrong_target_dir / "claude-author"
    wrong_target.write_text("#!/bin/sh\necho old\n")
    wrong_target.chmod(0o755)

    dst = stub_env["claude_home"] / ".local" / "bin" / "claude-author"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.symlink_to(wrong_target)
    assert Path(os.readlink(dst)) == wrong_target

    result = _run_install_claude_author_wrapper(stub_env, monkeypatch)
    assert result.is_symlink()
    assert Path(os.readlink(result)) == target


@pytest.mark.skipif(os.name == "nt", reason="POSIX-only C2 symlink contract; see test above.")
def test_claude_author_wrapper_converges_foreign_root_body(stub_env, monkeypatch):
    """A foreign-root body at <settings_bin>/claude-author plus a regular-file
    ~/.local/bin/claude-author is converged to this root's source bytes, and
    the settings-home byte-copy verifier then accepts it; a second pass is a
    no-op on the body."""
    from coordinator_core.install._shared import claude_author_wrapper_source
    from coordinator_core.install.settings_home_report import _byte_copied_body_matches_source

    settings_bin = stub_env["settings_bin"]
    settings_bin.mkdir(parents=True, exist_ok=True)
    target = settings_bin / "claude-author"
    target.write_text("#!/bin/sh\n# another engine root's trampoline\n")
    target.chmod(0o755)
    dst = stub_env["claude_home"] / ".local" / "bin" / "claude-author"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("#!/bin/sh\necho foreign-root-regular-file\n")
    dst.chmod(0o755)

    agent_klabauter_root = stub_env["agent_klabauter_root"]
    src = claude_author_wrapper_source(agent_klabauter_root)

    result = _run_install_claude_author_wrapper(stub_env, monkeypatch)
    assert result.is_symlink() and Path(os.readlink(result)) == target
    assert target.read_bytes() == src.read_bytes()
    assert target.stat().st_mode & stat.S_IXUSR
    assert _byte_copied_body_matches_source("claude-author", target, agent_klabauter_root)

    inode = target.stat().st_ino
    _run_install_claude_author_wrapper(stub_env, monkeypatch)
    assert target.stat().st_ino == inode


def test_claude_author_wrapper_missing_source_is_fatal(stub_env):
    (stub_env["agent_klabauter_root"] / "coordinator" / "bin" / "claude-author.py").unlink()
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 1


def test_defender_offer_skips_cleanly_on_non_windows_host(stub_env, monkeypatch):
    monkeypatch.delenv("OS", raising=False)
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    # Defender offer must not be fatal / must not block the chain on a
    # non-Windows host (the overwhelming majority of CI/dev machines).
    assert rc == 0


def test_defender_offer_batches_single_add_mppreference_call(monkeypatch):
    """Regression for the s4 batching commit (e527554b8): one
    `Add-MpPreference -ExclusionProcess (...)` spawn for every resolved
    tool target, not one per target. Calls `_defender_offer` directly
    (not through `maximalist.run`) so the consent/admin/which plumbing can
    be stubbed precisely.

    Fails against the pre-batch per-target loop: that shape called
    `_run`/subprocess once per target (3 calls here, each with a single
    path baked into its own `-Command` string), so both the call-count
    assertion and the single-batched-`-Command`-string assertion below
    would fail on it.
    """
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(maximalist, "_is_windows_host", lambda: True)
    monkeypatch.setattr(maximalist, "_resolve_engine_root_or_none", lambda: None)

    def fake_which(name):
        return {
            "powershell.exe": "fake-powershell-path",
            "bash": "fake-bash-path",
            "git": "fake-git-path",
            "sh": "fake-sh-path",
        }.get(name)

    monkeypatch.setattr(maximalist.shutil, "which", fake_which)
    # Admin-check + no cygpath on PATH -> targets resolve straight from `which`.
    monkeypatch.setattr(
        maximalist.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="True\n"),
    )
    monkeypatch.setattr(maximalist.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_a, **_kw: "y")

    run_calls = []

    def fake_run(cmd, env=None):
        run_calls.append((list(cmd), dict(env) if env else None))
        return 0

    monkeypatch.setattr(maximalist, "_run", fake_run)

    orch = maximalist._Orchestrator()
    maximalist._defender_offer(check_only=False, non_interactive=False, orch=orch)

    assert len(run_calls) == 1, f"expected one batched Add-MpPreference spawn, got {run_calls}"
    cmd, env = run_calls[0]
    assert cmd[-1] == 'Add-MpPreference -ExclusionProcess ($env:EXCL_PATHS -split "`n")'
    assert env["EXCL_PATHS"].split("\n") == [
        "fake-bash-path",
        "fake-git-path",
        "fake-sh-path",
    ]
    assert orch.failed is False


def test_defender_offer_no_targets_never_calls_add_mppreference(monkeypatch):
    """Empty-input guard: when `which` resolves none of bash/git/sh, the
    function must return before ever spawning `Add-MpPreference` -- an
    empty `-ExclusionProcess` array would be a no-op at best, and this
    pins that the batch call is gated on a non-empty target list rather
    than fired unconditionally after the loop.

    Note (per-report): unlike the test above, this one does NOT
    discriminate against the pre-batch per-target loop -- an empty
    `targets` list makes a `for t in targets:` loop run zero times either
    way, so both shapes pass it. Kept anyway because it pins a real
    safety guard the review flagged as load-bearing; the batching
    regression itself is covered by the test above.
    """
    monkeypatch.setattr(maximalist, "_is_windows_host", lambda: True)
    monkeypatch.setattr(maximalist, "_resolve_engine_root_or_none", lambda: None)
    monkeypatch.setattr(
        maximalist.shutil,
        "which",
        lambda name: "fake-powershell-path" if name == "powershell.exe" else None,
    )
    monkeypatch.setattr(
        maximalist.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="True\n"),
    )

    run_calls = []
    monkeypatch.setattr(maximalist, "_run", lambda *a, **kw: run_calls.append((a, kw)) or 0)

    orch = maximalist._Orchestrator()
    maximalist._defender_offer(check_only=False, non_interactive=False, orch=orch)

    assert run_calls == []


def _fake_elevated_host(monkeypatch, tmp_path, *, binaries=True, answers=None):
    """A faked elevated Windows host: only the host checks and the PowerShell process are fake.

    ``answers`` maps "binaries"/"folder" to the typed reply; a missing key answers empty,
    and an exception instance is raised from the prompt.
    """
    answers = answers or {}
    engine_root = tmp_path / "engine-repo"
    scratch_root = tmp_path / "scratch-root"
    engine_root.mkdir()
    scratch_root.mkdir()
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("COORDINATOR_SCRATCH_ROOT_PIN", str(scratch_root))
    monkeypatch.setattr(maximalist, "_is_windows_host", lambda: True)
    monkeypatch.setattr(maximalist, "_resolve_engine_root_or_none", lambda: engine_root)
    known = {"powershell.exe": "fake-powershell-path"}
    if binaries:
        known["git"] = "fake-git-path"
    monkeypatch.setattr(maximalist.shutil, "which", known.get)
    monkeypatch.setattr(
        maximalist.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="True\n"),
    )
    monkeypatch.setattr(maximalist.sys.stdin, "isatty", lambda: True)

    def fake_input(prompt=""):
        reply = answers.get("folder" if "path exclusion" in prompt else "binaries", "")
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr("builtins.input", fake_input)
    run_calls = []
    monkeypatch.setattr(maximalist, "_run", lambda cmd, env=None: run_calls.append((list(cmd), env)) or 0)
    return engine_root, scratch_root, run_calls


def _path_calls(run_calls):
    return [(cmd, env) for cmd, env in run_calls if "-ExclusionPath" in cmd[-1]]


def _offer(check_only=False, non_interactive=False):
    orch = maximalist._Orchestrator()
    maximalist._defender_offer(check_only=check_only, non_interactive=non_interactive, orch=orch)
    return orch


@pytest.mark.parametrize("binaries", [True, False])
@pytest.mark.parametrize("first", ["", "n"])
def test_defender_offer_folder_yes_excludes_exactly_the_throwaway_folder(
    monkeypatch, tmp_path, capsys, binaries, first
):
    engine_root, scratch_root, run_calls = _fake_elevated_host(
        monkeypatch, tmp_path, binaries=binaries, answers={"binaries": first, "folder": "y"}
    )

    orch = _offer()

    assert len(run_calls) == 1
    cmd, env = run_calls[0]
    assert cmd[-1] == 'Add-MpPreference -ExclusionPath ($env:EXCL_PATHS -split "`n")'
    folder = str(scratch_root / "throwaway.noindex")
    assert env["EXCL_PATHS"].split("\n") == [folder]
    assert f"Remove-MpPreference -ExclusionPath '{folder}'" in capsys.readouterr().out
    assert orch.failed is False


def test_defender_offer_folder_covers_both_volumes(monkeypatch, tmp_path):
    engine_root, scratch_root, run_calls = _fake_elevated_host(monkeypatch, tmp_path, answers={"folder": "y"})
    monkeypatch.setattr(maximalist.temp_layout, "_device", lambda p: 1 if p == engine_root else 2)

    _offer()

    [(_cmd, env)] = _path_calls(run_calls)
    paths = env["EXCL_PATHS"].split("\n")
    assert paths == [
        str(scratch_root / "throwaway.noindex"),
        str(engine_root / "scratch" / "throwaway.noindex"),
    ]
    refused = {str(engine_root), str(scratch_root), str(Path.home()), tmp_path.anchor}
    assert not refused.intersection(paths)


@pytest.mark.parametrize("reply", ["", EOFError()])
def test_defender_offer_folder_defaults_to_declined(monkeypatch, tmp_path, reply):
    _root, _scratch, run_calls = _fake_elevated_host(monkeypatch, tmp_path, answers={"folder": reply})

    _offer()

    assert run_calls == []


@pytest.mark.parametrize("flags", [{"non_interactive": True}, {"check_only": True}])
def test_defender_offer_folder_unattended_applies_nothing(monkeypatch, tmp_path, flags):
    _root, _scratch, run_calls = _fake_elevated_host(
        monkeypatch, tmp_path, answers={"binaries": "y", "folder": "y"}
    )

    _offer(**flags)

    assert run_calls == []


def test_defender_offer_binaries_consent_never_adds_a_path(monkeypatch, tmp_path):
    _root, _scratch, run_calls = _fake_elevated_host(monkeypatch, tmp_path, answers={"binaries": "y"})

    _offer()

    assert len(run_calls) == 1
    assert _path_calls(run_calls) == []


@pytest.mark.parametrize("name", ["", "not-throwaway"])
def test_defender_offer_folder_never_offers_a_differently_named_path(monkeypatch, tmp_path, name):
    engine_root, _scratch, run_calls = _fake_elevated_host(monkeypatch, tmp_path, answers={"folder": "y"})
    monkeypatch.setattr(
        maximalist.temp_layout, "throwaway_dir", lambda root, same_volume=False: engine_root / name / "repo"
    )

    _offer()

    assert run_calls == []


# ---------------------------------------------------------------------------
# Step 3.5c -- gen-settings-hooks (DR-059 bash kill, 2026-07-20)
#
# Step 3.5c used to run `bash <coord_root>/bin/gen-settings-hooks.sh`. That .sh
# is itself only an sh/python polyglot trampoline that re-execs python and
# imports THIS repo's coordinator_core.install.gen_settings_hooks -- so agent-klabauter
# was spawning a cold bash.exe (break-class on Windows, CLAUDE.md § Runtime
# conventions) purely to round-trip back into its own module. The step now
# calls generate() in-process.
# ---------------------------------------------------------------------------

def test_step35c_calls_python_generator_and_never_spawns_bash(stub_env, monkeypatch):
    """The rewired Step 3.5c must reach the in-package Python generator and
    must not put gen-settings-hooks (or bash) on any subprocess argv."""
    argvs = []
    real_run = maximalist._run

    def _recording_run(cmd, env=None):
        argvs.append(list(cmd))
        return real_run(cmd, env=env)

    monkeypatch.setattr(maximalist, "_run", _recording_run)

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    # The Python generator ran (fake stand-in logs the native, suffix-less name).
    assert "gen-settings-hooks" in _log_lines(stub_env["call_log"])
    # ... and nothing was subprocess-spawned for it, under bash or otherwise.
    offenders = [a for a in argvs if any("gen-settings-hooks" in str(part) for part in a)]
    assert offenders == [], f"Step 3.5c still subprocess-spawns: {offenders}"


def test_step35c_generator_failure_is_still_fatal(stub_env, monkeypatch):
    """run_required semantics preserved: a generator business error must halt
    the install loudly, exactly as the bash exit-1 did."""
    monkeypatch.setenv(_rc_env("gen-settings-hooks"), "1")
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 1
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    assert "gen-settings-hooks" in names
    # Nothing after the halted required phase ran.
    assert "register-coordinator-mirror" not in names
    assert "check-install-singularity" not in names
    assert "coordinator-setup-state" not in names


def test_step35c_honours_operator_kill_switch_through_new_call_path(stub_env, monkeypatch, capsys):
    """LOAD-BEARING: the operator kill-switch sentinel
    (<HOME>/.claude/.coordinator-hooks-disabled) must still no-op hook
    generation now that the step runs in-process instead of via bash.

    This exercises the REAL generate() (the stub_env fake is deliberately
    undone), proving the sentinel is resolved as a sibling of the resolved
    --out path and that the no-op is reported to the caller as success --
    identical to the subprocess form's rc=0.
    """
    monkeypatch.setattr(_gen_hooks_module, "generate", _REAL_GENERATE)

    sandbox_home = stub_env["claude_home"]
    (sandbox_home / ".claude").mkdir(parents=True, exist_ok=True)
    marker = sandbox_home / ".claude" / ".coordinator-hooks-disabled"
    marker.write_text("armed by test\n")
    settings = sandbox_home / ".claude" / "settings.json"
    assert not settings.exists()

    # generate() resolves its default --out from HOME; point it at the sandbox
    # so the developer's real ~/.claude/settings.json is never a candidate.
    monkeypatch.setenv("HOME", str(sandbox_home))
    monkeypatch.setenv("USERPROFILE", str(sandbox_home))

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(sandbox_home),
    )

    # No-op reported as success -- the install continued past Step 3.5c.
    assert rc == 0
    assert not settings.exists(), "kill-switch armed but hooks were regenerated"
    err = capsys.readouterr().err
    assert "DISABLED by operator marker" in err
    assert str(marker) in err


def test_step35c_marker_skip_surfaces_in_orchestrator_output_and_summary(stub_env, monkeypatch, capsys):
    """F9 regression: a marker-disabled Step 3.5c must be VISIBLE in the
    orchestrator's own output, not only in generate()'s own stderr line --
    the prior code discarded generate()'s return status entirely, so a run
    with hooks disabled printed nothing but the (misleading, success-shaped)
    SessionStart NOTE. Assert the phase-local SKIPPED notice, the marker
    path, and the end-of-run "SKIPPED PHASES" summary all name this phase --
    an operator scanning only the tail of a long run must still see it.
    """
    monkeypatch.setattr(_gen_hooks_module, "generate", _REAL_GENERATE)

    sandbox_home = stub_env["claude_home"]
    (sandbox_home / ".claude").mkdir(parents=True, exist_ok=True)
    marker = sandbox_home / ".claude" / ".coordinator-hooks-disabled"
    marker.write_text("armed by test\n")

    monkeypatch.setenv("HOME", str(sandbox_home))
    monkeypatch.setenv("USERPROFILE", str(sandbox_home))

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(sandbox_home),
    )

    assert rc == 0  # kill-switch no-op is still success, not advisory-failed
    out = capsys.readouterr().out
    assert "gen-settings-hooks: skipped (disabled by operator marker)" in out
    assert "--- SKIPPED: gen-settings-hooks (Step 3.5c" in out
    assert "DISABLED by operator marker" in out
    assert str(marker) in out
    assert "Delete that file to re-enable" in out
    assert "SKIPPED PHASES" in out
    # The final summary block must also carry this phase, not just the
    # inline notice -- that's the whole point of collecting `orch.skipped`.
    summary = out.split("SKIPPED PHASES", 1)[1]
    assert "gen-settings-hooks (Step 3.5c" in summary
    assert str(marker) in summary


# ---------------------------------------------------------------------------
# C13 -- the ten remaining bash bridges retired to in-process calls
#
# Each phase used to spawn `["bash", <coord_root or claude_home>/.../<name>]`.
# That DoE-side script was, in every one of the ten cases, only a thin
# polyglot trampoline back into a coordinator_core module already living in
# THIS package. These tests pin the observable contract (argv shape, rc
# propagation, halting semantics, and "no bash subprocess is spawned to get
# there") that the oracle's own subprocess-per-phase shape guaranteed for
# free -- "pytest green" on the pre-existing suite alone would not have
# caught a phase silently regressing to a no-op or a wrong-argv call.
# ---------------------------------------------------------------------------

def test_c13_no_phase_spawns_bash(stub_env, monkeypatch):
    """None of the ten retired phases may put "bash" on any subprocess argv
    -- the single strongest parity assertion for this chunk: whatever else
    changed internally, the Windows-hostile bash spawn must be gone."""
    argvs = []
    real_run = maximalist._run

    def _recording_run(cmd, env=None):
        argvs.append(list(cmd))
        return real_run(cmd, env=env)

    monkeypatch.setattr(maximalist, "_run", _recording_run)

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    bash_offenders = [a for a in argvs if a and a[0] == "bash"]
    assert bash_offenders == [], f"a phase still spawns bash: {bash_offenders}"


def test_c13_check_only_forwarded_to_each_native_phase(stub_env):
    """--check-only must reach every phase that accepts it as a native argv
    flag now, exactly as it did as a subprocess argv element."""
    rc = maximalist.run(
        check_only=True,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    log_text = stub_env["call_log"].read_text()
    assert "gen-claude-author-launcher --check-only" in log_text
    assert "capture-fan-out-threshold --check-only" in log_text
    assert "register-coordinator-mirror --check-only" in log_text


def test_c13_register_coordinator_mirror_receives_resolved_live_path(stub_env, monkeypatch):
    """register-coordinator-mirror is the one C13 phase carrying real (if
    DoE-owned) resolution logic: the maximalist-local
    `_resolve_coordinator_live_path` result must be threaded through to the
    engine module as `--live-path <value>`, matching the retired
    trampoline's own `--live-path` handoff exactly."""
    monkeypatch.setattr(
        maximalist, "_resolve_coordinator_live_path", lambda: "/resolved/live/path"
    )
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    log_text = stub_env["call_log"].read_text()
    assert "register-coordinator-mirror --live-path /resolved/live/path" in log_text


def test_c13_register_coordinator_mirror_unresolvable_live_path_is_fatal(stub_env, monkeypatch):
    """An unresolvable coordinator live path (both resolution tiers
    exhausted) must halt the chain -- matching the retired trampoline's own
    `sys.exit(1)` on the identical condition -- rather than silently
    registering an empty/wrong value."""
    monkeypatch.setattr(maximalist, "_resolve_coordinator_live_path", lambda: "")
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 1
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    assert "register-coordinator-mirror" not in names
    assert "coordinator-setup-state" not in names


def _run_live(stub_env, **kw):
    return maximalist.run(
        check_only=kw.pop("check_only", False),
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
        **kw,
    )


def test_completed_run_writes_stamp_and_receipt_after_skipped_summary(stub_env, monkeypatch, capsys):
    """AC7 + AC9: the real writer runs against the stub CLAUDE_HOME, after SKIPPED PHASES, spawning nothing."""
    import yaml

    monkeypatch.setenv("CLAUDE_HOME", str(stub_env["claude_home"]))
    plugin_dir = stub_env["coord_root"] / ".claude-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.json").write_text('{"version": "9.8.7"}', encoding="utf-8")

    def _no_spawn(*_a, **_k):
        raise AssertionError("receipt assembly/write must not spawn a process")

    calls = []

    def _guarded_record(receipt, env=None):
        calls.append(receipt)
        monkeypatch.setattr(subprocess, "Popen", _no_spawn)
        return _real_record_setup_concluded(receipt, env)

    monkeypatch.setattr(_setup_state_module, "record_setup_concluded", _guarded_record)
    rc = _run_live(stub_env)
    out = capsys.readouterr().out
    assert rc == 0
    assert len(calls) == 1
    state_file = stub_env["claude_home"] / ".claude" / "coordinator-setup-state.yaml"
    data = yaml.safe_load(state_file.read_text(encoding="utf-8"))
    assert data["setup_concluded_at"]
    receipt = data["setup_receipt"]
    assert set(receipt) == {"phases_ran", "phases_skipped", "coordinator_version", "engine_ref"}
    assert receipt["coordinator_version"] == "9.8.7"
    assert receipt["phases_ran"] and all(isinstance(d, str) for d in receipt["phases_ran"])
    assert "Phase 4 (~/.claude git-tracking offer)" in {e["id"] for e in receipt["phases_skipped"]}
    assert out.index("SKIPPED PHASES") < out.index("Recorded successful setup receipt")


def test_plugin_version_is_none_on_missing_or_malformed_plugin_json(stub_env):
    root = str(stub_env["coord_root"])
    assert maximalist._plugin_version(root) is None
    plugin_dir = stub_env["coord_root"] / ".claude-plugin"
    plugin_dir.mkdir()
    for body in ("{not json", "{}", '{"version": 3}'):
        (plugin_dir / "plugin.json").write_text(body, encoding="utf-8")
        assert maximalist._plugin_version(root) is None


def test_check_only_run_writes_no_stamp(stub_env):
    assert _run_live(stub_env, check_only=True) == 0
    assert stub_env["receipts"] == []


def test_advisory_failure_still_writes_stamp(stub_env, monkeypatch, capsys):
    monkeypatch.setenv("RC_SCAFFOLD_CANONICAL_STRUCTURE", "1")
    assert _run_live(stub_env) == 1  # WARN summary / exit 1 stay
    assert len(stub_env["receipts"]) == 1
    out = capsys.readouterr().out
    assert "ADVISORY failures" in out
    assert "receipt not written" not in out


def test_gen_settings_hooks_clone_absent_skip_writes_no_stamp(stub_env, monkeypatch, capsys):
    monkeypatch.setattr(_gen_hooks_module, "generate", lambda **_k: "skipped (clone absent)")
    _run_live(stub_env)
    assert stub_env["receipts"] == []
    assert "mandatory phase skipped" in capsys.readouterr().out


def test_skip_note_mandatory_is_keyword_only_without_default():
    import inspect

    param = inspect.signature(maximalist._Orchestrator.skip_note).parameters["mandatory"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty


def test_c13_platform_localize_failure_is_fatal_not_advisory(stub_env, monkeypatch):
    """Step 9 is a plain run_required phase now (the old "installed script
    not found" WARN+FAILED-without-halting asymmetry is retired, not
    reproduced -- see module docstring) -- a business failure must halt the
    chain like every other required phase."""
    monkeypatch.setenv(_rc_env("platform-localize"), "1")
    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 1
    names = [line.split(" ", 1)[0] for line in _log_lines(stub_env["call_log"])]
    assert "platform-localize" in names


# ---------------------------------------------------------------------------
# Direct coverage for
# `_resolve_coordinator_live_path` and the `claude-home` Windows-argv helper.
# Every `test_c13_*` test above monkeypatches `_resolve_coordinator_live_path`
# itself, leaving its own internals -- the Tier-1 (native call)/Tier-2
# (claude-home fallback) branching and the Windows-branching argv helper --
# with zero direct coverage.
#
# DR-079 (2026-07-21): Tier 1 repointed from a `bash resolve-coordinator-
# clone.sh --for-content` subprocess spawn to a direct in-process call of
# `coordinator_core.resolve_coordinator_clone.resolve_content_root()` (the
# verified native drop-in -- `--for-content` is a retained legacy alias of
# `--content-root`, identical resolution ladder). The former
# `_resolve_coordinator_clone_script_argv` Windows-shebang-exec helper and
# its two direct-coverage tests are retired along with the subprocess spawn
# they existed to build an argv for -- a native in-process call has no argv
# to marshal.
# ---------------------------------------------------------------------------

def test_claude_home_cli_argv_posix_uses_bare_name(tmp_path, monkeypatch):
    monkeypatch.setattr(maximalist.os, "name", "posix")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == ["claude-home", "plugins"]


def test_claude_home_cli_argv_windows_uses_mirror_candidate_when_settings_home_absent(tmp_path, monkeypatch):
    """Fallback-when-settings-home-absent case: only the retired compat mirror
    candidate exists on disk, so it's the one resolved. Renamed from
    `..._prefers_claude_home_candidate` (review: code-reviewer F1) — after the
    settings-home-first precedence fix, that name no longer describes what
    this test asserts (it creates only one candidate, so it can't and
    doesn't pin precedence; see the `..._both_candidates_present` test below
    for the actual precedence pin)."""
    monkeypatch.setattr(maximalist.os, "name", "nt")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    cand = tmp_path / ".claude" / "bin" / "claude-home.cmd"
    cand.parent.mkdir(parents=True, exist_ok=True)
    cand.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == [str(cand), "plugins"]


def test_claude_home_cli_argv_windows_falls_back_to_settings_home_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(maximalist.os, "name", "nt")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    cand = tmp_path / ".coordinator-claude-settings" / "bin" / "claude-home.cmd"
    cand.parent.mkdir(parents=True, exist_ok=True)
    cand.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == [str(cand), "plugins"]


def test_claude_home_cli_argv_windows_both_candidates_present_settings_home_wins(tmp_path, monkeypatch):
    """Precedence pin (review: code-reviewer F1, P1): when BOTH the
    settings-home and retired compat mirror `.cmd` candidates exist on disk,
    settings-home must win — this is the case the pre-existing pair of tests
    above never exercised (each creates exactly one candidate, so neither
    can detect an inverted precedence)."""
    monkeypatch.setattr(maximalist.os, "name", "nt")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    settings_home_cand = tmp_path / ".coordinator-claude-settings" / "bin" / "claude-home.cmd"
    mirror_cand = tmp_path / ".claude" / "bin" / "claude-home.cmd"
    for cand in (settings_home_cand, mirror_cand):
        cand.parent.mkdir(parents=True, exist_ok=True)
        cand.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == [str(settings_home_cand), "plugins"]


def test_claude_home_cli_argv_windows_falls_back_to_path_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr(maximalist.os, "name", "nt")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: "C:\\PATH\\claude-home.cmd")
    assert maximalist._claude_home_cli_argv("plugins") == ["C:\\PATH\\claude-home.cmd", "plugins"]


def test_claude_home_cli_argv_windows_falls_back_to_bare_name_when_unresolvable(tmp_path, monkeypatch):
    monkeypatch.setattr(maximalist.os, "name", "nt")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == ["claude-home", "plugins"]


def test_claude_home_cli_argv_posix_prefers_settings_home_explicit_path(tmp_path, monkeypatch):
    """POSIX regression for state/audits/2026-07-25-claude-bin-mirror-read-rungs.md
    § 2's `maximalist.py` row: the bare `["claude-home", *args]` fallback is
    PATH-order-dependent and can resolve the retired mirror ahead of
    settings-home. Explicit settings-home path must win before any PATH
    lookup or bareword is attempted."""
    monkeypatch.setattr(maximalist.os, "name", "posix")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    cand = tmp_path / ".coordinator-claude-settings" / "bin" / "claude-home"
    cand.parent.mkdir(parents=True, exist_ok=True)
    cand.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == [str(cand), "plugins"]


def test_claude_home_cli_argv_posix_prefers_the_new_settings_home_over_the_legacy_one(tmp_path, monkeypatch):
    monkeypatch.setattr(maximalist.os, "name", "posix")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    new = tmp_path / ".agent-coordinator-settings" / "bin" / "claude-home"
    legacy = tmp_path / ".coordinator-claude-settings" / "bin" / "claude-home"
    for cand in (new, legacy):
        cand.parent.mkdir(parents=True, exist_ok=True)
        cand.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == [str(new), "plugins"]


def test_claude_home_cli_argv_posix_falls_back_to_mirror_explicit_path(tmp_path, monkeypatch):
    monkeypatch.setattr(maximalist.os, "name", "posix")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    cand = tmp_path / ".claude" / "bin" / "claude-home"
    cand.parent.mkdir(parents=True, exist_ok=True)
    cand.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == [str(cand), "plugins"]


def test_claude_home_cli_argv_windows_path_lookup_outranks_the_retired_mirror(tmp_path, monkeypatch):
    """Windows counterpart of the POSIX PATH-vs-mirror pin.

    The nt branch probed the mirror `.cmd` by explicit path BEFORE
    `shutil.which`, so a retired directory outranked the operator's PATH on
    the platform this repo calls first-class. Executed on a real Windows
    host, not only under a monkeypatched `os.name`.
    """
    monkeypatch.setattr(maximalist.os, "name", "nt")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    mirror_cand = tmp_path / ".claude" / "bin" / "claude-home.cmd"
    mirror_cand.parent.mkdir(parents=True, exist_ok=True)
    mirror_cand.write_text("", encoding="utf-8")
    on_path = tmp_path / "elsewhere" / "claude-home.cmd"
    on_path.parent.mkdir(parents=True, exist_ok=True)
    on_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: str(on_path))
    assert maximalist._claude_home_cli_argv("plugins") == [str(on_path), "plugins"]


def test_claude_home_cli_argv_windows_honours_relocated_settings_home(tmp_path, monkeypatch):
    """A relocated `COORDINATOR_SETTINGS_HOME` must win on Windows too.

    The nt branch derived its settings-home candidate from the home
    directory alone and never consulted the env var, so on a box with a
    relocated settings home it found nothing there and fell through to the
    retired mirror — the exact resolution DR-210 forbids, reached by an
    ordering bug rather than by an explicit rung.
    """
    monkeypatch.setattr(maximalist.os, "name", "nt")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    relocated = tmp_path / "elsewhere-settings"
    settings_cand = relocated / "bin" / "claude-home.cmd"
    settings_cand.parent.mkdir(parents=True, exist_ok=True)
    settings_cand.write_text("", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(relocated))
    mirror_cand = tmp_path / ".claude" / "bin" / "claude-home.cmd"
    mirror_cand.parent.mkdir(parents=True, exist_ok=True)
    mirror_cand.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == [str(settings_cand), "plugins"]


def test_claude_home_cli_argv_windows_mirror_still_reachable_as_last_rung(tmp_path, monkeypatch):
    """Removing the mirror's primacy must not remove the mirror. Wholesale
    removal is DoE's call, not ours."""
    monkeypatch.setattr(maximalist.os, "name", "nt")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    mirror_cand = tmp_path / ".claude" / "bin" / "claude-home.cmd"
    mirror_cand.parent.mkdir(parents=True, exist_ok=True)
    mirror_cand.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == [str(mirror_cand), "plugins"]


def test_claude_home_cli_argv_posix_path_lookup_outranks_the_retired_mirror(tmp_path, monkeypatch):
    """The retired mirror is the LAST explicit rung, behind PATH — not the
    second.

    Every other POSIX case here stubs `shutil.which` to None, so none of them
    can see where the mirror sits relative to a real PATH hit. Without this
    pin, reordering the mirror ahead of `which` stays green while silently
    letting a retired directory outrank the operator's own PATH, which is the
    precedence the mirror audit exists to remove rather than relocate.
    """
    monkeypatch.setattr(maximalist.os, "name", "posix")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    mirror_cand = tmp_path / ".claude" / "bin" / "claude-home"
    mirror_cand.parent.mkdir(parents=True, exist_ok=True)
    mirror_cand.write_text("", encoding="utf-8")
    on_path = tmp_path / "elsewhere" / "claude-home"
    on_path.parent.mkdir(parents=True, exist_ok=True)
    on_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: str(on_path))
    assert maximalist._claude_home_cli_argv("plugins") == [str(on_path), "plugins"]


def test_claude_home_cli_argv_posix_both_candidates_present_settings_home_wins(tmp_path, monkeypatch):
    """Precedence pin, POSIX counterpart of the Windows
    `..._both_candidates_present_settings_home_wins` test: settings-home must
    win over the retired mirror when both explicit paths exist."""
    monkeypatch.setattr(maximalist.os, "name", "posix")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    settings_home_cand = tmp_path / ".coordinator-claude-settings" / "bin" / "claude-home"
    mirror_cand = tmp_path / ".claude" / "bin" / "claude-home"
    for cand in (settings_home_cand, mirror_cand):
        cand.parent.mkdir(parents=True, exist_ok=True)
        cand.write_text("", encoding="utf-8")
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: None)
    assert maximalist._claude_home_cli_argv("plugins") == [str(settings_home_cand), "plugins"]


def test_claude_home_cli_argv_posix_falls_back_to_path_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr(maximalist.os, "name", "posix")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(maximalist.shutil, "which", lambda name: "/opt/found/claude-home")
    assert maximalist._claude_home_cli_argv("plugins") == ["/opt/found/claude-home", "plugins"]


def test_resolve_coordinator_live_path_tier1_success(monkeypatch):
    """Tier 1 (native `resolve_content_root()` call) succeeds -- Tier 2
    (`claude-home plugins`) must never be invoked."""
    import coordinator_core.resolve_coordinator_clone as rcc

    monkeypatch.setattr(rcc, "resolve_content_root", lambda: "/tier1/live")

    def fail_run(argv, **kwargs):  # pragma: no cover -- must not be reached
        raise AssertionError(f"Tier 2 subprocess should not run, got {argv!r}")

    monkeypatch.setattr(maximalist.subprocess, "run", fail_run)
    assert maximalist._resolve_coordinator_live_path() == "/tier1/live"


def test_resolve_coordinator_live_path_falls_back_to_tier2_on_tier1_error(monkeypatch, tmp_path):
    """Tier 1 raising `ResolveCoordinatorCloneError` (native peer's
    unresolvable-failure contract) falls through to the `claude-home
    plugins` Tier 2 fallback."""
    import coordinator_core.resolve_coordinator_clone as rcc

    def raise_unresolvable():
        raise rcc.ResolveCoordinatorCloneError("no readable coordinator content root found")

    monkeypatch.setattr(rcc, "resolve_content_root", raise_unresolvable)

    # `_claude_home_cli_argv` (called by the Tier-2 fallback under test)
    # probes real machine locations for a delivered `claude-home.cmd`
    # (settings-home first, then the retired compat mirror, then PATH)
    # before falling back to the bare `"claude-home"` name -- a real
    # provisioned dev box (this one included, post-installer-run) has one
    # at `~/.coordinator-claude-settings/bin/claude-home.CMD`, so the bare-
    # name assumption below only held on a machine with no such install.
    # Point every probed env var at an empty tmp_path so this test doesn't
    # depend on the host's real install state.
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.setattr(maximalist.shutil, "which", lambda _name: None)

    def fake_run(argv, **kwargs):
        assert argv == ["claude-home", "plugins"]
        return subprocess.CompletedProcess(argv, 0, stdout="/plugins/root\n", stderr="")

    monkeypatch.setattr(maximalist.subprocess, "run", fake_run)
    result = maximalist._resolve_coordinator_live_path()
    assert result == os.path.join("/plugins/root", "coordinator-claude", "coordinator")


# ---------------------------------------------------------------------------
# Phase 3 Step 3 (partial) -- best-effort seed repos.agent_klabauter
#
# Cross-repo ask (claude-central-em, 2026-07-22, "Ask 1"): neither install
# ordering ever wrote this registry key, so it has only ever resolved on this
# machine because it was hand-set once on 2026-07-03. These tests pin the
# seeding block's own contract in isolation from the content_root sibling it
# mirrors -- the subprocess/registry seam is mocked throughout; none of these
# tests may mutate the real machine-local registry.
# ---------------------------------------------------------------------------

from coordinator_core.install import _shared as _shared_module
from coordinator_core import machine_resolver as _machine_resolver_module


def _real_agent_klabauter_clone_root() -> Path:
    """The repo root maximalist.py's own in-process path derivation resolves
    to -- computed the same way the production code does, so tests assert
    against the real invariant rather than a hardcoded guess."""
    return Path(maximalist.__file__).resolve().parents[2]


def test_seed_agent_klabauter_argv_composed_with_key_and_derived_path(stub_env, monkeypatch):
    """(a) The seed argv is composed with the right registry key and a path
    whose coordinator_core/ subdir exists (this repo itself, since the
    derivation is based on maximalist.py's own on-disk location)."""
    monkeypatch.setattr(_shared_module, "resolve_machine_local_cli", lambda plugin_root: ["fake-ml-cli"])

    captured = []
    real_run = maximalist._run

    def _recording_run(cmd, env=None):
        captured.append(list(cmd))
        return 0 if cmd and cmd[0] == "fake-ml-cli" else real_run(cmd, env=env)

    monkeypatch.setattr(maximalist, "_run", _recording_run)
    monkeypatch.setattr(_machine_resolver_module, "registry_get", lambda key: None)

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0

    expected_root = _real_agent_klabauter_clone_root()
    assert (expected_root / "coordinator_core").is_dir()
    agent_klabauter_seed_calls = [c for c in captured if "repos.agent_klabauter" in c]
    assert agent_klabauter_seed_calls == [
        ["fake-ml-cli", "set", "repos.agent_klabauter", str(expected_root)]
    ]


def test_seed_agent_klabauter_check_only_does_not_invoke_machine_local(stub_env, monkeypatch):
    """(b) --check-only must not shell out to machine-local for this seed --
    resolve_machine_local_cli must never even be called."""
    resolve_calls = []
    monkeypatch.setattr(
        _shared_module,
        "resolve_machine_local_cli",
        lambda plugin_root: resolve_calls.append(plugin_root) or ["fake-ml-cli"],
    )

    captured = []
    real_run = maximalist._run

    def _recording_run(cmd, env=None):
        captured.append(list(cmd))
        return real_run(cmd, env=env)

    monkeypatch.setattr(maximalist, "_run", _recording_run)

    rc = maximalist.run(
        check_only=True,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    assert resolve_calls == []
    assert [c for c in captured if "repos.agent_klabauter" in c] == []


def test_seed_agent_klabauter_machine_local_absent_degrades_to_note(stub_env, monkeypatch, capsys):
    """(c) When machine-local cannot be resolved at all (no sibling CLI, no
    PATH fallback), the block must print a NOTE and continue -- never raise.
    `shutil.which` is faked to miss ONLY "machine-local" (delegating every
    other lookup, e.g. gen-agent-klabauter-live-root-pointer.py's own python3/python probe,
    to the real resolver) so this test isolates the seed block's own
    degrade-to-NOTE path from unrelated advisory phases elsewhere in the chain."""
    monkeypatch.setattr(_shared_module, "resolve_machine_local_cli", lambda plugin_root: None)
    real_which = maximalist.shutil.which
    monkeypatch.setattr(
        maximalist.shutil, "which", lambda name: None if name == "machine-local" else real_which(name)
    )

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "NOTE: machine-local not yet on PATH" in err
    assert "repos.agent_klabauter" in err


def test_seed_agent_klabauter_missing_coordinator_core_warns_and_skips(stub_env, monkeypatch, tmp_path, capsys):
    """Sanity guard: if the derived clone root has no coordinator_core/
    subdir (the wrong-directory trap named in the cross-repo ask -- an
    unrelated bin/ at repo root cannot be told apart from the real one by a
    bare existence check), the block WARNs and skips rather than seeding a
    bogus path. Faking maximalist's own `__file__` makes the in-process
    derivation resolve to a directory with no coordinator_core/ sibling."""
    # Deliberately NOT nested as <root>/coordinator_core/install/maximalist.py --
    # that shape is self-referential (parents[2]/coordinator_core is always the
    # very directory maximalist.py already lives inside, so the guard could
    # never observe a miss). "some-unrelated-bin/install/maximalist.py" has no
    # coordinator_core ancestor at all, matching the wrong-directory trap this
    # guard exists to catch (an unrelated bin/ that isn't the real tree).
    fake_file = tmp_path / "not-agent-klabauter" / "some-unrelated-bin" / "install" / "maximalist.py"
    fake_file.parent.mkdir(parents=True)
    monkeypatch.setattr(maximalist, "__file__", str(fake_file))

    # NOTE: resolve_machine_local_cli is also called by the sibling
    # repos.content_root seed block above this one in the same phase, so the
    # discriminating assertion is "no repos.agent_klabauter _run call" (below),
    # not "resolve_machine_local_cli was never called at all".
    captured = []
    real_run = maximalist._run

    def _recording_run(cmd, env=None):
        captured.append(list(cmd))
        return real_run(cmd, env=env)

    monkeypatch.setattr(maximalist, "_run", _recording_run)

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0
    assert [c for c in captured if "repos.agent_klabauter" in c] == []
    err = capsys.readouterr().err
    assert "no coordinator_core/ subdir" in err


def test_resolve_coordinator_live_path_both_tiers_fail_returns_empty(monkeypatch):
    import coordinator_core.resolve_coordinator_clone as rcc

    def raise_unresolvable():
        raise rcc.ResolveCoordinatorCloneError("no readable coordinator content root found")

    monkeypatch.setattr(rcc, "resolve_content_root", raise_unresolvable)

    def fake_run(argv, **kwargs):
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(maximalist.subprocess, "run", fake_run)
    assert maximalist._resolve_coordinator_live_path() == ""


# ---------------------------------------------------------------------------
# claude_home_dir resolution (_run_body) -- the root of the resolver bug class
#
# `main()`, the real-install entry point, never passes claude_home_dir, so the
# env ladder inside `_run_body` IS the production path. It previously read
# `CLAUDE_HOME or HOME or ""` -- no USERPROFILE rung, and an empty-string HOME
# defeated the "" default -- so a native HOME-less Windows shell resolved "".
# Three consumers derive real filesystem targets from that one value (the
# settings-home/PATH prepend, coordinator-identity.yaml, and the
# ~/.local/bin/claude-author wrapper destination), so "" silently anchored all
# three at the filesystem root instead of failing.
#
# These assert through the WRAPPER DESTINATION rather than on the local: it is
# a real consumer of the resolved value, so a test that passes here cannot pass
# against a resolution that only looks right in isolation. Each chdirs into
# tmp_path so that a regression (which relativizes the destination against the
# cwd) writes its stray `.local/bin/claude-author` into the sandbox, not the repo.


def _run_with_env_resolved_home(stub_env, tmp_path, monkeypatch, **env):
    """Invoke the full install with claude_home_dir UNSET (the `main()` shape),
    letting `_run_body` resolve it from the environment alone."""
    monkeypatch.chdir(tmp_path)
    for var in ("CLAUDE_HOME", "HOME", "USERPROFILE"):
        monkeypatch.delenv(var, raising=False)
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    return maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
    )


def test_run_body_resolves_home_from_userprofile_when_posix_home_is_unset(
    stub_env, tmp_path, monkeypatch
):
    # Native Windows shells (PowerShell, cmd.exe) set USERPROFILE and not HOME.
    rc = _run_with_env_resolved_home(
        stub_env, tmp_path, monkeypatch, USERPROFILE=str(stub_env["claude_home"])
    )

    assert rc == 0
    assert (stub_env["claude_home"] / ".local" / "bin" / "claude-author").exists()


def test_run_body_treats_empty_home_as_unset_and_falls_through(
    stub_env, tmp_path, monkeypatch
):
    # An exported-but-empty HOME is the shape that defeated the `or ""` default:
    # empty env vars are treated as unset and fall through, matching
    # `_shared.require_home`'s deliberate precedent.
    rc = _run_with_env_resolved_home(
        stub_env, tmp_path, monkeypatch,
        HOME="",
        USERPROFILE=str(stub_env["claude_home"]),
    )

    assert rc == 0
    assert (stub_env["claude_home"] / ".local" / "bin" / "claude-author").exists()


def test_f2_path_prepend_uses_canonical_settings_home_not_claude_home_dir(
    stub_env, tmp_path, monkeypatch
):
    """The F2 PATH prepend must name `settings_home()/bin` -- the directory the
    substrate and the bareword-PATH health leg resolve -- even when the
    `claude_home_dir` argument names a different home than the environment does."""
    env_home = tmp_path / "env-home"
    settings_bin = env_home / ".coordinator-claude-settings" / "bin"
    settings_bin.mkdir(parents=True)
    (settings_bin / "claude-author").write_text("#!/bin/sh\n")
    (settings_bin / "claude-author").chmod(0o755)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(env_home))
    monkeypatch.setenv("USERPROFILE", str(env_home))
    monkeypatch.setattr(
        _substrate_module, "run", lambda setup_only=False, check_only=False: 0
    )
    seen = {}

    def _capture_health(*args, **kwargs):
        seen["path"] = os.environ["PATH"].split(os.pathsep)
        return 0

    monkeypatch.setattr(_health_module, "main", _capture_health)

    maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )

    assert str(settings_bin) in seen["path"]
    assert not any(
        str(stub_env["claude_home"] / ".coordinator-claude-settings") in part
        for part in seen["path"]
    )


def test_f2_shaped_run_seeds_the_sandbox_registry_and_leaves_the_real_one_unchanged(
    stub_env, tmp_path, monkeypatch
):
    from coordinator_core import conftest as _cc

    if not _cc._REAL_SETTINGS_HOME:
        pytest.skip("real settings home not captured")
    real_file = Path(_cc._REAL_SETTINGS_HOME) / "machine-local" / "registry.local.toml"
    before = real_file.read_bytes() if real_file.exists() else None

    registry_dir = stub_env["registry_dir"]
    assert os.environ["MACHINE_LOCAL_REGISTRY_DIR"] == str(registry_dir)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "env-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "env-home"))
    monkeypatch.setattr(_substrate_module, "run", lambda setup_only=False, check_only=False: 0)

    maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )

    seeded = (registry_dir / "registry.local.toml").read_text(encoding="utf-8")
    assert "content_root" in seeded
    assert str(stub_env["doe_clone"]).replace("\\", "/") in seeded.replace("\\", "/")
    assert (real_file.read_bytes() if real_file.exists() else None) == before


def test_run_body_prefers_claude_home_over_the_lower_rungs(
    stub_env, tmp_path, monkeypatch
):
    decoy = tmp_path / "decoy-home"
    rc = _run_with_env_resolved_home(
        stub_env, tmp_path, monkeypatch,
        CLAUDE_HOME=str(stub_env["claude_home"]),
        HOME=str(decoy),
        USERPROFILE=str(decoy),
    )

    assert rc == 0
    assert (stub_env["claude_home"] / ".local" / "bin" / "claude-author").exists()
    assert not (decoy / ".local" / "bin" / "claude-author").exists()


def test_run_body_fails_loud_when_no_home_var_resolves(
    stub_env, tmp_path, monkeypatch, capsys
):
    # A stripped environment must abort rather than resolve "" and quietly
    # anchor every derived target at the filesystem root.
    rc = _run_with_env_resolved_home(stub_env, tmp_path, monkeypatch)

    assert rc == 1
    assert "install-maximalist" in capsys.readouterr().err
    assert not (tmp_path / ".local" / "bin" / "claude-author").exists()


# ---------------------------------------------------------------------------
# C4 -- install receipt persistence: resolution-journal wiring + receipt
# build/persist at run end (docs/research/2026-08-06-install-receipt-
# persistence-design.md).
# ---------------------------------------------------------------------------

from coordinator_core.install import receipt as _receipt_module
from coordinator_core.install import resolution_journal as _resolution_journal_module
from coordinator_core.install.write_surface import ShapedClause as _ShapedClause
from coordinator_core.install.write_surface import StaticClause as _StaticClause
from coordinator_core.install.write_surface import WriteSurfaceDeclaration as _WSD
from coordinator_core.install.write_surface import WriteSurfaceEntry as _WSE


def _run_kwargs(stub_env):
    return dict(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )


def test_journal_cleared_at_run_start(stub_env, monkeypatch):
    calls = []
    monkeypatch.setattr(
        _resolution_journal_module, "clear_journal", lambda: calls.append("cleared")
    )
    rc = maximalist.run(**_run_kwargs(stub_env))
    assert rc == 0
    assert calls == ["cleared"]


def test_env_var_propagated_to_subprocess_phase(stub_env, monkeypatch, tmp_path):
    # `clear_journal`/`persist_receipt` real writes are otherwise refused by
    # the test-suite belt-and-braces opt-out (see resolution_journal.py /
    # receipt.py module docstrings) -- lift it for this test, same pattern
    # `test_resolution_journal.py` uses, since this test's assertion is
    # about the env var reaching a real subprocess, not about the mutation
    # guard itself.
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    # Stand in for the `machine-local` CLI the registry-seed phases spawn as a
    # real subprocess, recording the resolution-journal env var it inherits --
    # proving it reaches a subprocess phase's environment, not only in-process
    # ones.
    seen_log = tmp_path / "journal-env-seen.log"
    recorder = tmp_path / "record_env.py"
    recorder.write_text(
        "import os\n"
        f'with open({str(seen_log)!r}, "w") as f:\n'
        '    f.write(os.environ.get("COORDINATOR_INSTALL_RESOLUTION_JOURNAL", ""))\n'
    )
    monkeypatch.setattr(
        "coordinator_core.install._shared.resolve_machine_local_cli",
        lambda coord_root: [sys.executable, str(recorder)],
    )

    rc = maximalist.run(**_run_kwargs(stub_env))
    assert rc == 0
    seen = seen_log.read_text()
    assert seen, "subprocess phase did not see COORDINATOR_INSTALL_RESOLUTION_JOURNAL at all"
    assert seen == str(_resolution_journal_module._journal_path())


def test_receipt_built_and_persisted_after_successful_run(stub_env, monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    decl = _WSD(
        writer_id="c4-test-static-writer",
        source_module="c4.test.static_writer",
        clauses=(
            _StaticClause(
                entries=(_WSE(kind="file-path", path="/tmp/whatever", reason="test"),),
            ),
        ),
    )
    monkeypatch.setattr(
        maximalist,
        "_collect_writer_declarations",
        lambda repo_root: ({"c4-test-static-writer": decl}, []),
    )

    rc = maximalist.run(**_run_kwargs(stub_env))
    assert rc == 0

    settings_home = os.environ.get("COORDINATOR_SETTINGS_HOME")
    persisted = _receipt_module.load_receipt(settings_home_override=settings_home)
    assert persisted is not None
    assert persisted.reported("c4-test-static-writer") is True
    assert len(persisted.for_writer("c4-test-static-writer")) == 1


def test_unreported_writer_set_distinguishes_shaped_from_static_only(stub_env, monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    # A shaped-clause writer with no journal rows: unreported.
    shaped_decl = _WSD(
        writer_id="c4-test-shaped-writer",
        source_module="c4.test.shaped_writer",
        clauses=(
            _ShapedClause(
                entry_template=_WSE(kind="file-path", path="/tmp/<discovered>"),
                discovered_by="test discovery",
            ),
        ),
    )
    # A static-only writer: derives directly, never unreported for lack of a
    # journal row.
    static_decl = _WSD(
        writer_id="c4-test-static-only-writer",
        source_module="c4.test.static_only_writer",
        clauses=(
            _StaticClause(
                entries=(_WSE(kind="file-path", path="/tmp/static-only", reason="test"),),
            ),
        ),
    )
    monkeypatch.setattr(
        maximalist,
        "_collect_writer_declarations",
        lambda repo_root: (
            {
                "c4-test-shaped-writer": shaped_decl,
                "c4-test-static-only-writer": static_decl,
            },
            [],
        ),
    )

    rc = maximalist.run(**_run_kwargs(stub_env))
    assert rc == 0

    settings_home = os.environ.get("COORDINATOR_SETTINGS_HOME")
    persisted = _receipt_module.load_receipt(settings_home_override=settings_home)
    assert persisted is not None
    assert persisted.reported("c4-test-shaped-writer") is False
    assert persisted.reported("c4-test-static-only-writer") is True


def test_failing_receipt_persist_does_not_fail_the_install(stub_env, monkeypatch, capsys):
    def _boom(*args, **kwargs):
        raise _receipt_module.ReceiptPersistenceError("simulated persist failure")

    monkeypatch.setattr(_receipt_module, "persist_receipt", _boom)

    rc = maximalist.run(**_run_kwargs(stub_env))
    assert rc == 0
    assert "install-receipt build/persist failed" in capsys.readouterr().err


def test_writer_discovery_failure_is_loud_and_recorded_unreported(stub_env, monkeypatch, capsys):
    """A module that fails to import during
    writer discovery must WARN loudly and be folded into
    `unreported_writer_ids`, never vanish from receipt coverage silently."""
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    from coordinator_core.install import write_surface_discovery as _wsm_module

    monkeypatch.setattr(
        _wsm_module,
        "discover_declarations",
        lambda repo_root: ({}, [("some/broken_writer.py", "ImportError: boom")]),
    )

    rc = maximalist.run(**_run_kwargs(stub_env))
    assert rc == 0

    stderr = capsys.readouterr().err
    assert "some/broken_writer.py" in stderr
    assert "unreported" in stderr

    settings_home = os.environ.get("COORDINATOR_SETTINGS_HOME")
    persisted = _receipt_module.load_receipt(settings_home_override=settings_home)
    assert persisted is not None
    assert "<discovery-failed:some/broken_writer.py>" in persisted.unreported_writer_ids


# ---------------------------------------------------------------------------
# DoE-clone path form (Windows only)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "nt", reason="mount-form repair is os.name=='nt'-gated by design")
def test_msys_mount_form_doe_clone_is_normalized_before_every_downstream_use(stub_env, capsys):
    r"""This is the ROOT write-side seam for the content-root mis-resolution bug.

    The DoE-side trampoline resolves the clone root under Git-Bash on Windows,
    where it comes back as the MSYS mount form `/x/coordinator-content-repo`. Every consumer
    downstream of here is a native-Windows process that reads a leading `/x/` as
    drive-relative `C:\x\coordinator-content-repo`, so the form has to be repaired ONCE at
    ingest — before the REPO_CONTENT_ROOT env overlay handed to child phases and
    before the `repos.content_root` registry seed that the trust anchor later
    reads back.
    """
    native = Path(stub_env["doe_clone"]).as_posix()
    mount_form = f"/{native[0].lower()}{native[2:]}"

    rc = maximalist.run(
        check_only=True,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=mount_form,
        claude_home_dir=str(stub_env["claude_home"]),
    )

    assert rc == 0
    out = capsys.readouterr().out
    assert f"{native[0].upper()}:{native[2:]}" in out
    assert mount_form not in out


# ---------------------------------------------------------------------------
# AC9 -- Phase 3 Step 3 seed read-back verification (C4)
#
# `machine-local set` rc==0 is an intention, not an artifact: these pin that
# a read-back through the same spawn-free seam (`_registry_get_for_check`'s
# `machine_resolver.registry_get`) distinguishes an actually-seeded registry
# from a set call that merely returned success. The `_run` and
# `resolve_machine_local_cli` seams are faked so no real `machine-local`
# subprocess or registry file is touched.
# ---------------------------------------------------------------------------


def test_seed_content_root_verify_mismatch_reports_named_failure(stub_env, monkeypatch, capsys):
    """set faked rc=0, registry left unseeded (registry_get returns None) ->
    a NAMED failure line, not the seeded-success line."""
    monkeypatch.setattr(_shared_module, "resolve_machine_local_cli", lambda plugin_root: ["fake-ml-cli"])
    monkeypatch.setattr(maximalist, "_run", lambda cmd, env=None: 0)
    monkeypatch.setattr(_machine_resolver_module, "registry_get", lambda key: None)

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=str(stub_env["doe_clone"]),
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0

    captured = capsys.readouterr()
    assert "repos.content_root: seeded and verified" not in captured.out
    assert "ERROR: machine-local set repos.content_root reported success" in captured.err
    assert "registry.local.toml" in captured.err


def test_seed_content_root_verify_match_reports_verified(stub_env, monkeypatch, capsys):
    """set faked rc=0, registry seeded with the expected value (read back
    through registry_get) -> the verified line is emitted."""
    monkeypatch.setattr(_shared_module, "resolve_machine_local_cli", lambda plugin_root: ["fake-ml-cli"])
    monkeypatch.setattr(maximalist, "_run", lambda cmd, env=None: 0)
    doe_clone = str(stub_env["doe_clone"])
    monkeypatch.setattr(
        _machine_resolver_module, "registry_get", lambda key: doe_clone if key == "repos.content_root" else None
    )

    rc = maximalist.run(
        check_only=False,
        non_interactive=True,
        coord_root=str(stub_env["coord_root"]),
        agent_klabauter_root=str(stub_env["agent_klabauter_root"]),
        doe_clone=doe_clone,
        claude_home_dir=str(stub_env["claude_home"]),
    )
    assert rc == 0

    out = capsys.readouterr().out
    assert f"repos.content_root: seeded and verified ({doe_clone})" in out


# ---------------------------------------------------------------------------
# C1 -- maximalist loads the engine it shipped with, whatever the .pth says
#
# Both guards run as a subprocess with a controlled environment (a fresh
# repo-copy tree + a crafted sys.path) -- an in-process import proves nothing
# about which plane got loaded, since this process already has the real
# coordinator_core imported under its real path before the test body runs.
# ---------------------------------------------------------------------------

_REAL_REPO_ROOT = Path(__file__).resolve().parents[2]


def _copy_coordinator_core_tree(dest_root: Path) -> Path:
    """Build a second, independent copy of this repo's coordinator_core
    package tree under dest_root/coordinator_core, so a subprocess can be
    made to load a WRONG plane distinguishable by real file identity (not
    just by name) from the real one on sys.path."""
    import shutil as _shutil

    dst_pkg = dest_root / "coordinator_core"
    _shutil.copytree(
        _REAL_REPO_ROOT / "coordinator_core",
        dst_pkg,
        ignore=_shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return dst_pkg


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_own_plane_wins_over_pth_shadowing_sys_path(tmp_path):
    """A `.pth`-style shadow copy of coordinator_core sitting ahead of this
    file's own repo root on `sys.path` must NOT win -- the `sys.path[0]`
    insert makes this entry point load its own plane by construction."""
    shadow_root = tmp_path / "shadow-repo"
    shadow_root.mkdir()
    _copy_coordinator_core_tree(shadow_root)

    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "shadow_sibling.pth").write_text(str(shadow_root) + "\n", encoding="utf-8")

    env = dict(os.environ)
    # PYTHONPATH puts the shadow tree's containing dir ahead of everything,
    # simulating a `.pth`/sitecustomize-planted entry the real install
    # environment cannot fully control.
    env["PYTHONPATH"] = str(shadow_root) + os.pathsep + env.get("PYTHONPATH", "")

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import coordinator_core.install.maximalist as m; print(m._EXPECTED_REPO_ROOT)",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert str(_REAL_REPO_ROOT) in result.stdout


class _FakeSubstrateModule:
    def __init__(self, file_path: str) -> None:
        self.__file__ = file_path


def test_own_plane_mismatch_refuses_naming_root_actual_path_and_pth(tmp_path, monkeypatch, capsys):
    """`_assert_own_plane_loaded` is exercised directly against the RESOLVED
    PATH VALUE it computes -- the module under test's own function, not a
    re-parsed transcription of it -- rather than a subprocess: an in-process
    import of `coordinator_core.install.maximalist` proves nothing about
    which plane got loaded ONLY when the thing under test is the module's
    own import-time `sys.path` insertion (covered by the subprocess test
    above); the mismatch-detection/messaging logic itself is a pure
    function of `_substrate_plane_check_module.__file__` and `sys.path`
    contents, which asserting on the resolved path value covers exactly as
    the C1 body's "or on the resolved path value" alternative allows.

    Refuses (SystemExit) naming: the expected root, the loaded module's
    actual `__file__`, and the responsible `.pth` file."""
    other_root = tmp_path / "other-plane-repo"
    other_substrate_file = other_root / "coordinator_core" / "install" / "substrate.py"
    other_substrate_file.parent.mkdir(parents=True)
    other_substrate_file.write_text("", encoding="utf-8")

    site_dir = tmp_path / "site"
    site_dir.mkdir()
    responsible_pth = site_dir / "other_sibling.pth"
    responsible_pth.write_text(str(other_root) + "\n", encoding="utf-8")

    monkeypatch.setattr(
        maximalist, "_substrate_plane_check_module", _FakeSubstrateModule(str(other_substrate_file))
    )
    monkeypatch.setattr(sys, "path", [str(site_dir), *sys.path])

    with pytest.raises(SystemExit) as excinfo:
        maximalist._assert_own_plane_loaded()
    assert excinfo.value.code == 1

    err = capsys.readouterr().err
    assert "coordinator_core.install.substrate loaded from" in err
    assert str(other_substrate_file) in err
    assert str(maximalist._EXPECTED_REPO_ROOT) in err
    assert str(responsible_pth) in err


def test_own_plane_match_is_a_no_op(monkeypatch, capsys):
    """The matching case (the common, healthy one) must not print or exit."""
    real_substrate_file = str(
        Path(maximalist._EXPECTED_REPO_ROOT) / "coordinator_core" / "install" / "substrate.py"
    )
    monkeypatch.setattr(
        maximalist, "_substrate_plane_check_module", _FakeSubstrateModule(real_substrate_file)
    )
    maximalist._assert_own_plane_loaded()  # must not raise
    assert capsys.readouterr().err == ""


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_own_root_wins_precedence_not_merely_present(tmp_path):
    """The root must end up FIRST on `sys.path`, not merely somewhere on it.

    Regression: the first cut of this prologue skipped the insert when the
    root appeared anywhere on `sys.path` (`if str(root) not in sys.path`). A
    root sitting BEHIND an editable-install `.pth` entry satisfies that test
    and still loses every import — which is the exact failure the prologue
    exists to prevent, passing its own guard.

    Runs in a subprocess with the root pre-seeded at the END of `sys.path` via
    PYTHONPATH: in-process assertion is impossible because the prologue runs
    once, at import, before any test can arrange the path.
    """
    import subprocess

    root = str(Path(maximalist.__file__).resolve().parents[2])
    decoy = tmp_path / "decoy"
    (decoy / "coordinator_core").mkdir(parents=True)
    (decoy / "coordinator_core" / "__init__.py").write_text("", encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.append(sys.argv[1]);"
            " import coordinator_core.install.maximalist;"
            " import coordinator_core.install.substrate as s;"
            " print(sys.path[0]); print(s.__file__)",
            root,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(decoy)},
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0] == root, (
        f"sys.path[0] is {lines[0]!r}, not this repo's root {root!r} — "
        "the prologue tested presence instead of precedence"
    )
    # Finding 5 (coordinator:code-reviewer): sys.path[0] being right is the
    # mechanism, not the outcome that matters — assert the thing
    # `_assert_own_plane_loaded` actually checks, that `substrate` itself
    # resolved from this repo's root, not merely that the path entry did.
    assert lines[1].startswith(root), (
        f"coordinator_core.install.substrate loaded from {lines[1]!r}, not "
        f"under this repo's root {root!r} — sys.path[0] was right but the "
        "module that matters didn't actually load from there"
    )


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_import_in_mismatched_plane_subprocess_does_not_exit_nonzero(tmp_path):
    """Finding 1 (coordinator:code-reviewer, P1): a bare `import
    coordinator_core.install.maximalist` must never kill the importing
    process, even when the loaded plane is mismatched — only the entry
    point (`main()`/`__main__`) may FATAL on that condition. Reproduces the
    mismatch the same way `test_own_plane_wins_over_pth_shadowing_sys_path`
    does (a shadow `coordinator_core` copy ahead on PYTHONPATH), but here we
    additionally force the shadow copy to win by fabricating a second copy
    that the `sys.path[0]` insert cannot beat — a directly-fabricated
    mismatch via `sys.path` manipulation of `_substrate_plane_check_module`
    is covered in-process by `test_own_plane_mismatch_refuses_...`; this
    test covers the real import-time code path end-to-end in a subprocess."""
    shadow_root = tmp_path / "shadow-repo"
    shadow_root.mkdir()
    _copy_coordinator_core_tree(shadow_root)

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); sys.path.append(sys.argv[2]);"
            " import coordinator_core.install.maximalist as m;"
            " print('imported ok')",
            str(shadow_root),
            str(_REAL_REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, (
        f"importing maximalist killed the process (rc={proc.returncode}); "
        f"stderr={proc.stderr!r} — import must be non-fatal even on a "
        "mismatched plane, only main()/__main__ may FATAL"
    )
    assert "imported ok" in proc.stdout


# ---------------------------------------------------------------------------
# `run_advisory`'s WARN line must distinguish "the interpreter never
# launched" (127) and "it timed out" (124) from a genuine nonzero return by
# the launched process itself -- cross-repo/inbox/2026-08-10-coordinator-content-repo-em-
# exit3-residuals-are-both-yours-and-one-refutes.md, item 1.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rc,expected_note",
    [
        (127, "the interpreter never launched"),
        (124, "timed out"),
    ],
)
def test_run_advisory_warn_names_the_synthesized_rc(monkeypatch, capsys, rc, expected_note):
    orch = maximalist._Orchestrator()
    monkeypatch.setattr(maximalist, "_run", lambda cmd, env=None: rc)

    orch.run_advisory("some phase", ["does-not-matter"])

    err = capsys.readouterr().err
    assert f"exit {rc}" in err
    assert expected_note in err, (
        f"WARN line for rc={rc} did not name the cause -- it read as an "
        "ordinary nonzero return from the launched process, exactly the "
        "diagnosability gap the memo reported"
    )


def test_run_advisory_warn_does_not_misname_a_genuine_nonzero_return(monkeypatch, capsys):
    """rc=1 is a real exit from a process that DID launch -- must not carry
    either synthesized-code note."""
    orch = maximalist._Orchestrator()
    monkeypatch.setattr(maximalist, "_run", lambda cmd, env=None: 1)

    orch.run_advisory("some phase", ["does-not-matter"])

    err = capsys.readouterr().err
    assert "exit 1" in err
    assert "the interpreter never launched" not in err
    assert "timed out" not in err


# ---------------------------------------------------------------------------
# install_global_doctrine -- copies global-doctrine/CLAUDE.md and rules/*.md
# IN, never overwriting an existing destination and never pruning one this
# source tree doesn't carry (P143-T32).
# ---------------------------------------------------------------------------


def _make_doctrine_source(coord_root: Path, claude_md_text: str, rule_names: Dict[str, str]) -> None:
    doctrine_dir = coord_root / "templates" / "global-doctrine"
    doctrine_dir.mkdir(parents=True, exist_ok=True)
    (doctrine_dir / "CLAUDE.md").write_text(claude_md_text, encoding="utf-8")
    rules_dir = doctrine_dir / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    for name, text in rule_names.items():
        (rules_dir / name).write_text(text, encoding="utf-8")


def test_install_global_doctrine_creates_absent_claude_md_and_rules(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# Global doctrine\n", {"style.md": "# style\n"})

    claude_md_created, rules_created = maximalist.install_global_doctrine(
        str(coord_root), str(home), check_only=False,
    )

    assert claude_md_created is True
    assert rules_created == ["style.md"]
    assert (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8") == "# Global doctrine\n"
    assert (home / ".claude" / "rules" / "style.md").read_text(encoding="utf-8") == "# style\n"


def test_install_global_doctrine_copies_agents_md_source_when_no_claude_md_template_exists(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# legacy\n", {"style.md": "# style\n"})
    doctrine_dir = coord_root / "templates" / "global-doctrine"
    (doctrine_dir / "CLAUDE.md").unlink()
    (doctrine_dir / "AGENTS.md").write_text("# Agents doctrine\n", encoding="utf-8")

    claude_md_created, rules_created = maximalist.install_global_doctrine(
        str(coord_root), str(home), check_only=False,
    )

    assert claude_md_created is True and rules_created == ["style.md"]
    assert (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8") == "# Agents doctrine\n"
    assert not (home / ".claude" / "AGENTS.md").exists()


def test_install_global_doctrine_prefers_agents_md_over_legacy_claude_md(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# legacy\n", {})
    (coord_root / "templates" / "global-doctrine" / "AGENTS.md").write_text("# new\n", encoding="utf-8")

    maximalist.install_global_doctrine(str(coord_root), str(home), check_only=False)

    assert (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8") == "# new\n"


def test_install_global_doctrine_agents_md_never_overwrites_existing_claude_md(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# legacy\n", {})
    doctrine_dir = coord_root / "templates" / "global-doctrine"
    (doctrine_dir / "CLAUDE.md").unlink()
    (doctrine_dir / "AGENTS.md").write_text("# new\n", encoding="utf-8")
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_text("# operator copy\n", encoding="utf-8")

    claude_md_created, _ = maximalist.install_global_doctrine(str(coord_root), str(home), check_only=False)

    assert claude_md_created is False
    assert (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8") == "# operator copy\n"


def test_install_global_doctrine_without_any_doctrine_source_creates_nothing(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    (coord_root / "templates" / "global-doctrine").mkdir(parents=True)

    claude_md_created, _ = maximalist.install_global_doctrine(str(coord_root), str(home), check_only=False)

    assert claude_md_created is False
    assert not (home / ".claude" / "CLAUDE.md").exists()


def test_install_global_doctrine_never_overwrites_existing_files(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# fresh source content\n", {"style.md": "# fresh rule\n"})

    dest_claude_dir = home / ".claude"
    dest_rules_dir = dest_claude_dir / "rules"
    dest_rules_dir.mkdir(parents=True, exist_ok=True)
    (dest_claude_dir / "CLAUDE.md").write_text("# operator's hand-edited copy\n", encoding="utf-8")
    (dest_rules_dir / "style.md").write_text("# operator's hand-edited rule\n", encoding="utf-8")

    claude_md_created, rules_created = maximalist.install_global_doctrine(
        str(coord_root), str(home), check_only=False,
    )

    assert claude_md_created is False
    assert rules_created == []
    assert (dest_claude_dir / "CLAUDE.md").read_text(encoding="utf-8") == "# operator's hand-edited copy\n"
    assert (dest_rules_dir / "style.md").read_text(encoding="utf-8") == "# operator's hand-edited rule\n"


_RETIRED = ("context7.md", "fleet-friction-reporting.md", "workstation-install-verdict.md", "cloud-preboot-verdict.md")


def test_install_global_doctrine_prunes_retired_rules_and_keeps_others(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# doctrine\n", {})
    dest_rules_dir = home / ".claude" / "rules"
    dest_rules_dir.mkdir(parents=True)
    for name in (*_RETIRED, "keep.md"):
        (dest_rules_dir / name).write_text("x\n", encoding="utf-8")

    maximalist.install_global_doctrine(str(coord_root), str(home), check_only=False)

    assert [p.name for p in dest_rules_dir.iterdir()] == ["keep.md"]


def test_install_global_doctrine_does_not_recopy_a_retired_rule_from_source(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# doctrine\n", {"context7.md": "old\n", "style.md": "s\n"})

    _, rules_created = maximalist.install_global_doctrine(str(coord_root), str(home), check_only=False)

    assert rules_created == ["style.md"]
    assert not (home / ".claude" / "rules" / "context7.md").exists()


def test_install_global_doctrine_check_only_keeps_retired_rules(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# doctrine\n", {})
    dest_rules_dir = home / ".claude" / "rules"
    dest_rules_dir.mkdir(parents=True)
    (dest_rules_dir / "context7.md").write_text("x\n", encoding="utf-8")

    maximalist.install_global_doctrine(str(coord_root), str(home), check_only=True)

    assert (dest_rules_dir / "context7.md").exists()


def test_derive_live_copy_session_start_prunes_retired_live_rules(tmp_path, monkeypatch):
    from coordinator_core.hooks import derive_global_doctrine_live_copy as derive

    repo = tmp_path / "doctrine"
    (repo / "global-doctrine" / "rules").mkdir(parents=True)
    (repo / "global-doctrine" / "CLAUDE.md").write_text("# d\n", encoding="utf-8")
    (repo / derive._DEV_SENTINEL_NAME).write_text("", encoding="utf-8")
    home = tmp_path / "home"
    live_rules = home / ".claude" / "rules"
    live_rules.mkdir(parents=True)
    for name in (*_RETIRED, "keep.md"):
        (live_rules / name).write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(derive, "_resolve_doctrine_repo_root", lambda: repo)
    monkeypatch.setattr(derive, "_live_rules_dir", lambda: live_rules)
    monkeypatch.setattr(derive, "_live_path", lambda: home / ".claude" / "CLAUDE.md")

    derive.evaluate({"hook_event_name": "SessionStart"})

    assert [p.name for p in live_rules.iterdir()] == ["keep.md"]


def test_setup_install_global_doctrine_files_prunes_retired_rules(tmp_path, monkeypatch):
    import importlib.util

    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("agent_klabauter_setup_under_test", repo_root / "scripts" / "setup.py")
    setup_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = setup_mod
    spec.loader.exec_module(setup_mod)
    coord = tmp_path / "coord"
    _make_doctrine_source(coord, "# doctrine\n", {})
    home = tmp_path / "home"
    rules = home / ".claude" / "rules"
    rules.mkdir(parents=True)
    for name in _RETIRED:
        (rules / name).write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(setup_mod, "_resolve_coordinator_claude_root", lambda r, a: (coord, type("R", (), {"is_unresolved": False, "display": "t"})()))
    monkeypatch.setattr(setup_mod, "_looks_like_coordinator_claude_source", lambda p: True)
    monkeypatch.setattr(_shared_module, "require_home", lambda *_a, **_k: str(home))

    setup_mod.install_global_doctrine_files(repo_root, repo_root, None)

    assert list(rules.iterdir()) == []


def test_install_global_doctrine_never_prunes_a_rule_absent_from_source(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# doctrine\n", {})

    dest_rules_dir = home / ".claude" / "rules"
    dest_rules_dir.mkdir(parents=True, exist_ok=True)
    (dest_rules_dir / "retired-rule.md").write_text("# still here\n", encoding="utf-8")

    maximalist.install_global_doctrine(str(coord_root), str(home), check_only=False)

    assert (dest_rules_dir / "retired-rule.md").exists(), (
        "a rule this source tree no longer carries must never be pruned from "
        "the destination"
    )


def test_install_global_doctrine_check_only_writes_nothing(tmp_path):
    coord_root = tmp_path / "coord"
    home = tmp_path / "home"
    _make_doctrine_source(coord_root, "# doctrine\n", {"style.md": "# style\n"})

    claude_md_created, rules_created = maximalist.install_global_doctrine(
        str(coord_root), str(home), check_only=True,
    )

    assert claude_md_created is True
    assert rules_created == ["style.md"]
    assert not (home / ".claude" / "CLAUDE.md").exists()
    assert not (home / ".claude" / "rules" / "style.md").exists()


def test_legacy_launcher_list_never_names_the_current_launcher(tmp_path, monkeypatch):
    """The publish de-naming once rewrote this list into the current names, so
    every install deleted the launcher it had just rendered."""
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    from coordinator_core.install.maximalist import LEGACY_DOE_LAUNCHERS, retire_legacy_doe_launchers

    assert not any(n.startswith("claude-author") for n in LEGACY_DOE_LAUNCHERS)
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    for name in ("claude-author", "claude-author.cmd", "claude-author.ps1", *LEGACY_DOE_LAUNCHERS):
        (local_bin / name).write_text("x")
    retire_legacy_doe_launchers(str(tmp_path), str(tmp_path / "settings-bin"), check_only=False)
    assert sorted(p.name for p in local_bin.iterdir()) == ["claude-author", "claude-author.cmd", "claude-author.ps1"]

def test_kill_switch_refuses_the_claude_author_wrapper_write(stub_env, monkeypatch):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    dst = stub_env["claude_home"] / ".local" / "bin" / "claude-author"
    maximalist._install_claude_author_wrapper(
        str(stub_env["coord_root"]),
        str(stub_env["claude_home"]),
        False,
        maximalist._Orchestrator(),
        str(stub_env["agent_klabauter_root"]),
        str(stub_env["settings_bin"]),
    )
    assert not os.path.lexists(dst)


def test_kill_switch_refuses_legacy_launcher_retirement(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    legacy = local_bin / maximalist.LEGACY_DOE_LAUNCHERS[0]
    legacy.write_text("x", encoding="utf-8")
    maximalist.retire_legacy_doe_launchers(str(tmp_path), str(tmp_path / "bin"), False)
    assert legacy.exists()


_STEM = "claude-" + "doe"


def _legacy_box(tmp_path):
    home = tmp_path / "home"
    shell = home / ".claude" / "shell"
    shell.mkdir(parents=True)
    for n in (f"{_STEM}-shim.sh", f"{_STEM}-shim.ps1", "claude-author-shim.sh"):
        (shell / n).write_text("claude() { :; }\n")
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / _STEM).write_text("x")
    (local_bin / "claude-author").write_text("x")
    rc = home / ".bashrc"
    rc.write_text(
        "export A=1\n"
        f"# --- coordinator {_STEM} shim [generated] ---\n"
        f'[ -f "$HOME/.claude/shell/{_STEM}-shim.sh" ] && source "$HOME/.claude/shell/{_STEM}-shim.sh"\n'
        f"# --- end coordinator {_STEM} shim ---\n"
        "# --- coordinator maximalist launch (old) ----\n"
        f'claude() {{ command {_STEM} "$@"; }}\n'
        "# --- end coordinator maximalist launch ----\n"
        "export B=2\n"
    )
    return home, shell, rc


def test_retiring_the_legacy_launcher_retires_its_shims_and_rc_blocks(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    home, shell, rc = _legacy_box(tmp_path)

    maximalist.retire_legacy_doe_launchers(str(home), str(tmp_path / "settings-bin"), check_only=False)

    assert sorted(p.name for p in shell.iterdir()) == ["claude-author-shim.sh"]
    assert rc.read_text() == "export A=1\nexport B=2\n"
    out = capsys.readouterr().out
    assert out.count("legacy_doe_callers: retired") == 4
    assert _STEM not in "".join(p.name for p in (home / ".local" / "bin").iterdir())


def test_callers_are_retired_when_the_legacy_binary_is_already_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    home, shell, rc = _legacy_box(tmp_path)
    (home / ".local" / "bin" / _STEM).unlink()

    maximalist.retire_legacy_doe_launchers(str(home), str(tmp_path / "settings-bin"), check_only=False)

    assert not (shell / f"{_STEM}-shim.sh").exists()
    assert _STEM not in rc.read_text()


def test_callers_stay_while_a_legacy_binary_survives(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    home, shell, rc = _legacy_box(tmp_path)

    assert maximalist.retire_legacy_doe_callers(str(home), str(tmp_path / "settings-bin"), False) == []
    assert (shell / f"{_STEM}-shim.sh").exists()


def test_hand_written_legacy_call_outside_sentinels_is_advised_not_edited(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    rc = home / ".zshrc"
    text = f'# mine\nclaude() {{ command {_STEM} "$@"; }}\nexport C=3\n'
    rc.write_text(text)

    maximalist.retire_legacy_doe_launchers(str(home), str(tmp_path / "settings-bin"), check_only=False)

    assert rc.read_text() == text
    assert f"{rc}:2" in capsys.readouterr().err


def test_a_maximalist_block_not_calling_the_legacy_name_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    rc = home / ".bashrc"
    text = (
        "# --- coordinator maximalist launch ---\n"
        'claude() { command claude-author "$@"; }\n'
        "# --- end coordinator maximalist launch ---\n"
    )
    rc.write_text(text)

    maximalist.retire_legacy_doe_launchers(str(home), str(tmp_path / "settings-bin"), check_only=False)

    assert rc.read_text() == text


def test_kill_switch_refuses_legacy_caller_retirement(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    home, shell, rc = _legacy_box(tmp_path)
    (home / ".local" / "bin" / _STEM).unlink()
    before = rc.read_text()

    maximalist.retire_legacy_doe_callers(str(home), str(tmp_path / "settings-bin"), False)

    assert (shell / f"{_STEM}-shim.sh").exists()
    assert rc.read_text() == before


def test_check_only_retires_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    home, shell, rc = _legacy_box(tmp_path)
    before = rc.read_text()

    maximalist.retire_legacy_doe_launchers(str(home), str(tmp_path / "settings-bin"), check_only=True)

    assert rc.read_text() == before
    assert (shell / f"{_STEM}-shim.sh").exists()


def test_prune_retired_rules_reports_failed_unlink(tmp_path, monkeypatch):
    from coordinator_core.hooks import derive_global_doctrine_live_copy as derive

    name = derive.RETIRED_RULE_NAMES[0]
    (tmp_path / name).write_text("x")

    def _boom(self, *a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "unlink", _boom)
    failed: list = []
    pruned = derive.prune_retired_rules(tmp_path, failed=failed)

    assert pruned == []
    assert failed == [name]
