"""
coordinator_core.install.substrate — coordinator-setup Phase 3 mechanical work.

Lays down ``<settings-home>/machine-local/`` substrate, installs bin/
resolvers (machine-local + claude-home families), and runs Windows
PATH/AppX health checks. Invoked IN-PROCESS by
``coordinator_core.install.maximalist`` (Phase 3 Step 1) and
``coordinator_core.install.first_run`` (both COLD, one-shot human/CI-invoked
install ceremonies); also invoked as a subprocess/CLI entry via
``coordinator/lib/install-substrate.py`` (the coordinator-content-repo trampoline behind
``coordinator/commands/install.md`` Phase 3). No SessionStart hook currently
invokes this module — confirmed against coordinator-content-repo's ``coordinator/hooks/hooks.json``
2026-08-14, which registers no ``substrate``-referencing SessionStart entry.

MUST be run as a subprocess/CLI entry (``python3 -m coordinator_core.install.substrate``),
never imported for its side effects — this module has no sourcing analogue;
``run()`` is the single entry point and is idempotent + re-runnable.

Idempotent: re-runs preserve operator-customized files, emit notices instead
of overwriting. Fail-loud on missing templates (hard precondition for
downstream skills).

Dual-anchor resolution (b644d5a9's executable-surface relocation moved
``coordinator/lib/`` and ``coordinator/bin/`` out of coordinator-content-repo and into
Agent-klabauter's own tree): DoE-side surfaces (``templates/``, ``whoami/``,
``schemas/``) still resolve off ``CLAUDE_PLUGIN_ROOT``; agent-klabauter-side surfaces
(``coordinator/lib/``, ``coordinator/bin/``) resolve off the agent-klabauter root via
``coordinator_core.engine_root.coordinator_engine_root()`` — never by
``__file__``-walking or a hardcoded sibling-repo name.

Env:
    CLAUDE_PLUGIN_ROOT — required; the coordinator plugin install root
        (DoE-side surfaces only — see dual-anchor note above).
    AGENT_KLABAUTER_ROOT        — optional; short-circuits engine-root resolution
        (see ``coordinator_core.engine_root`` for the full resolution chain).
    CLAUDE_HOME        — optional; $HOME substitute.
    COORDINATOR_NON_INTERACTIVE — optional; "1" suppresses the AppX stub
        deletion consent prompt.
    COORDINATOR_DISABLE_MACHINE_MUTATION — optional; "1" refuses every
        real-machine-state mutation this module makes — Windows user-PATH
        registry writes, the orphan agent-helper forwarder sweep, the
        manifest-driven bin prune, the legacy coordinator-whoami dir
        delete/replace, the legacy .coordinator-venv delete, the rc-block
        writes into $HOME profile files (write_path_entry_guard_blocks), and
        the fnm brew/curl install — regardless of the path involved. Set
        suite-wide by the test harness (coordinator_core/conftest.py); see
        `_refuse_machine_mutation`. The promise is install-plane writes only
        (PM-delegated ruling, 2026-08-06 debt row): machine state OUTSIDE the
        install's own territory is refused, and every module under
        coordinator_core/install/ that reaches a write primitive without
        consulting the switch is named in `MACHINE_MUTATION_SWITCH_CARVE_OUTS`
        -- the one list, enforced by
        install/tests/test_write_reaching_modules_declare.py.
    CHECK_ONLY         — optional; "1" reports would-do, writes nothing
        (also accepted as CLI --check-only).

Port backlink: docs/plans/2026-07-15-bash-to-naked-python-engine-migration.md
    (T4a-g3b chunk).
Spec backlink: coordinator/commands/install.md § Phase 3.

Documented divergence from bash: the bash original derives CLAUDE_PLUGIN_ROOT
from its OWN on-disk location (BASH_SOURCE-relative) when the env var is
unset, because it lives co-located inside the coordinator plugin tree. This
module lives in a different repo (agent-klabauter) and has no such co-location — the
self-derivation branch is dropped; CLAUDE_PLUGIN_ROOT is a hard-required env
var here (fail loud if unset, matching the bash "Validate the resolved root"
guard's spirit, not its BASH_SOURCE mechanism).
"""

from __future__ import annotations

import argparse
import contextlib
import enum
import filecmp
import importlib.util
import json
import ntpath
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import FrozenSet, List, Optional, Tuple, Union

from coordinator_core._settings_home import (
    LEGACY_SETTINGS_DIR_NAME,
    SETTINGS_DIR_NAME,
    machine_local_dir,
    settings_home,
)
from coordinator_core.git.run import run_git
from coordinator_core.locked_write import held_lock
from coordinator_core.win_portability import is_executable, no_console_creationflags
from coordinator_core.install._shared import (
    ENGINE_MACHINE_LOCAL_PY,
    RequireHomeError,
    atomic_write_bytes,
    env_overlay,
    ml_replace_registry,
    require_home,
)
from coordinator_core.install import resolution_journal
from coordinator_core.install.timeouts import NETWORK_FETCH_SECS, TOOLCHAIN_BOOTSTRAP_SECS
from coordinator_core.install.shell_rc_guard import write_path_entry_guard_blocks
from coordinator_core.install.substrate_migrate import migrate_substrate_to_settings_home
from coordinator_core.install.write_surface import (
    ShapedClause,
    StaticClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)
from coordinator_core.engine_root import (
    _load_shim,
    _registry_mtime_pair,
    coordinator_engine_root_with_class,
    engine_source_root,
)
from coordinator_core.install.setup_template_manifest import (
    SubstrateFatalError,
    _MANIFEST_ATTRS,
    _load_setup_template_manifest,
)


def _engine_root_or_raise() -> "tuple[str, str]":
    """`coordinator_engine_root_with_class()` with an `(None, 'unresolved')` answer raised as
    `RuntimeError` carrying the fetch-agent-klabauter message."""
    root, resolution_class = coordinator_engine_root_with_class()
    if not root:
        raise RuntimeError(_load_shim().unresolved_engine_message().rstrip("\n"))
    return root, resolution_class

# Generator-provenance declaration (coordinator_core/ops/generator_census). Every write
# (dst.write_text, _write_bin_manifest, the policy-gate report) targets
# <settings-home>/machine-local/ and its bin/ directory per this module's own
# docstring ("Lays down <settings-home>/machine-local/ substrate") --
# settings-home is outside the agent-klabauter repo tree.
GENERATES = []

_NO_CONSOLE = no_console_creationflags()


def _is_windows_shell() -> bool:
    return (
        os.environ.get("OSTYPE") in ("msys", "cygwin")
        or os.environ.get("OS") == "Windows_NT"
    )


# Also used by substrate_migrate.py (deferred
# import of this module) as its own platform helpers; keep signatures stable.
def _run(argv, **kwargs) -> subprocess.CompletedProcess:
    """Run a child process, suppressing the Windows console window.

    Windows trap: CREATE_NO_WINDOW detaches the child from the console, but when
    stdio is INHERITED rather than redirected the child is left with console
    handles it can no longer use — it dies immediately with a non-zero rc and no
    output. That silently broke the Step 3h hardware audit (the only symptom was
    "[setup] WARNING: hardware audit failed", whose advice to re-run could never
    help), and would equally break any other non-capturing call here.

    So when the caller does NOT redirect stdio, capture it and forward it on to
    our own streams: the child gets real pipes (so it runs), the operator still
    sees its output, and the no-window flag keeps working.
    """
    kwargs.setdefault("timeout", 60)
    redirected = any(k in kwargs for k in ("capture_output", "stdout", "stderr"))
    if not _NO_CONSOLE or redirected:
        return subprocess.run(argv, **_NO_CONSOLE, **kwargs)

    kwargs["capture_output"] = True
    kwargs.setdefault("text", True)
    proc = subprocess.run(argv, **_NO_CONSOLE, **kwargs)
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc


def _quiet_output(argv, env=None) -> str:
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, env=env, timeout=15, **_NO_CONSOLE
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"install-substrate: {argv[0] if argv else '<empty argv>'} failed: {exc}", file=sys.stderr)
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _cygpath_w(posix_path: str) -> str:
    return _quiet_output(["cygpath", "-w", posix_path])


_MACHINE_MUTATION_DISABLE_ENV = "COORDINATOR_DISABLE_MACHINE_MUTATION"

#: Every `coordinator_core.install` module that writes into the settings home
#: (`settings_home()`) or the harness config dir (`<claude_home>`, `~/.claude`)
#: without consulting the kill switch. Each is an install-plane entry in
#: `MACHINE_MUTATION_SWITCH_CARVE_OUTS`: the switch refuses machine state
#: outside the install's own territory, and a `COORDINATOR_DISABLE_MACHINE_MUTATION=1`
#: install still builds its settings home. Pinned exactly by
#: `test_machine_mutation_carve_out_declared` -- a settings-home writer absent
#: here and ungated fails, as does an entry that now gates. Bare entries are
#: install-module stems; `scripts/setup.py::<function>` entries name the
#: installer's own settings-home write sites, checked per function.
SETTINGS_HOME_WRITER_CARVE_OUT = (
    "dep_check",
    "door_uninstall",
    "engine_floor_decide",
    "engine_interpreter",
    "ensure_venv",
    "first_run",
    "forwarder_self_heal",
    "gen_settings_hooks",
    "klabauter_freshness_apply",
    "plugin_cache_sessions",
    "settings_home_cutover",
    "settings_home_report",
    "uninstall_legs",
    "pruner_runner",
    "scripts/setup.py::write_klabauter_root_pointer",
    "scripts/setup.py::_record_homebrew_removal",
    "scripts/setup.py::ensure_percolate_identity",
    "scripts/setup.py::install_write_hook_plane_verdict",
    "scripts/setup.py::write_rag_state_dir_pointer",
    "scripts/setup.py::write_rule_surface",
    "scripts/setup.py::repair_status_lines",
)

CARVE_OUT_INSTALL_PLANE = "install-plane"
CARVE_OUT_CALLER_GATED = "caller-gated-mechanic"
CARVE_OUT_NOT_A_WRITE = "not-a-machine-write"
CARVE_OUT_GAP = "gap"

MACHINE_MUTATION_SWITCH_CARVE_OUTS: dict[str, tuple[str, str]] = {
    # Every write-reaching module in this package that does NOT consult
    # `COORDINATOR_DISABLE_MACHINE_MUTATION`, keyed by filename ->
    # (class, reason). The switch promises install-plane writes only: machine
    # state outside the install's own territory is refused. A module absent
    # from this dict and absent from the switch is a test failure; an entry
    # whose module now gates, vanished, or stopped reaching a write is a
    # test failure too. `gap` entries are non-install-plane writers still
    # ungated -- the class stays empty (pinned in the test).
    "dep_check.py": (
        CARVE_OUT_INSTALL_PLANE,
        "writes only the chain-walk visited-set under <settings_home>/coordinator-claude/",
    ),
    "detect_test_cmd.py": (
        CARVE_OUT_INSTALL_PLANE,
        "upserts frontmatter keys in the project's own coordinator.local.md",
    ),
    "ensure_venv.py": (
        CARVE_OUT_INSTALL_PLANE,
        "builds and swaps the settings-home venv; its rmtree targets venv build/previous dirs there",
    ),
    "first_run.py": (
        CARVE_OUT_INSTALL_PLANE,
        "provisions the stamped engine build under settings-home",
    ),
    "gen_settings_hooks.py": (
        CARVE_OUT_INSTALL_PLANE,
        "generates settings.json hook wiring and the positive marker in the install's settings home",
    ),
    "engine_interpreter.py": (
        CARVE_OUT_INSTALL_PLANE,
        "provisions the engine-site dependency directory under the settings home",
    ),
    "klabauter_freshness_apply.py": (
        CARVE_OUT_INSTALL_PLANE,
        "fast-forwards the klabauter checkout and re-runs mapped installers into the settings home",
    ),
    "door_uninstall.py": (
        CARVE_OUT_INSTALL_PLANE,
        "reverses door_install's writes in the settings-home bin dir",
    ),
    "settings_home_report.py": (
        CARVE_OUT_INSTALL_PLANE,
        "creates the empty legacy-name settings directory on a fresh box that holds neither name",
    ),
    "settings_home_cutover.py": (
        CARVE_OUT_INSTALL_PLANE,
        "moves the settings home to its current default name and repoints the files and registrations that name it",
    ),
    "forwarder_self_heal.py": (
        CARVE_OUT_INSTALL_PLANE,
        "appends its failure ledger beside the settings-home forwarders",
    ),
    "plugin_cache_sessions.py": (
        CARVE_OUT_INSTALL_PLANE,
        "SessionStart hook records each session's plugin root under the claude config dir; the switch cannot apply because the record is what keeps a cache sweep from stranding a live session",
    ),
    "runtime_ignore_apply.py": (
        CARVE_OUT_INSTALL_PLANE,
        "appends template rules to the onboarded repo's own .gitignore and untracks matching files (index only)",
    ),
    "scaffold_structure.py": (
        CARVE_OUT_INSTALL_PLANE,
        "scaffolds directories and template files into the repo being onboarded",
    ),
    "clone_sibling_repo.py": (
        CARVE_OUT_INSTALL_PLANE,
        "clones the install's own sibling repo (the DoE clone) into the caller-named target",
    ),
    "forwarder_door_census.py": (
        CARVE_OUT_INSTALL_PLANE,
        "regenerates agent-klabauter's own warm_entrypoint_allowlist.json inside its own tree",
    ),
    "settings_env.py": (
        CARVE_OUT_INSTALL_PLANE,
        "spawns the plugin's settings-env checker, which rewrites the install's own settings.json env block",
    ),
    "uninstall_legs.py": (
        CARVE_OUT_INSTALL_PLANE,
        "removes the install's own settings-home territory; its machine-state legs (rc blocks, cmd AutoRun) delegate to gated callees",
    ),
    "_shared.py": (
        CARVE_OUT_CALLER_GATED,
        "atomic_write/ml_set are mechanics parameterized by the caller's target; the caller gates",
    ),
    "junction.py": (
        CARVE_OUT_CALLER_GATED,
        "create/remove_junction are mechanics parameterized by the caller's link and target; the caller gates",
    ),
    "coordinator_install_entry.py": (
        CARVE_OUT_NOT_A_WRITE,
        "dispatches agent-klabauter's declared installer by subprocess; the installer gates its own writes",
    ),
    "codex_windowsapps_heal.py": (
        CARVE_OUT_NOT_A_WRITE,
        "its flagged call is the read-only Get-AppxPackage probe; the host-config rewrite goes through host_install_codex._atomic_write, which gates",
    ),
    "door_route_signal.py": (CARVE_OUT_NOT_A_WRITE, "read-only door invocation; reads the telemetry stamp back"),
    "door_launch_probe.py": (
        CARVE_OUT_NOT_A_WRITE,
        "opt-in launch probe of the already-installed door image with --help, output captured; classifies the failure, never a write",
    ),
    "setup_check.py": (
        CARVE_OUT_NOT_A_WRITE,
        "read-only execution-policy probe (`Get-ExecutionPolicy` under -NoProfile), captured; reports, never sets a policy",
    ),
    "fleet_test_env.py": (
        CARVE_OUT_INSTALL_PLANE,
        "pip-installs each registered fleet repo's own declared dev/test deps into that repo's own .venv, then pytest --collect-only",
    ),
    "door_serving_census.py": (CARVE_OUT_NOT_A_WRITE, "read-only door probe spawn"),
    "manifest_reader.py": (CARVE_OUT_NOT_A_WRITE, "read-only interpreter probes and a manifest read"),
    "path_resolution_report.py": (CARVE_OUT_NOT_A_WRITE, "read-only PATH resolution probes"),
    "prereq_probe.py": (CARVE_OUT_NOT_A_WRITE, "read-only prerequisite probes (git ls-remote and the like)"),
    "run_platform_localize.py": (
        CARVE_OUT_NOT_A_WRITE,
        "its flagged call is the read-only schema validation spawn; the localize write is platform_localize's",
    ),
    "step_zero_emit.py": (CARVE_OUT_NOT_A_WRITE, "detector false positive: str.replace in json_escape"),
    "git_perf_config.py": (CARVE_OUT_NOT_A_WRITE, "detector false positive: sys.path.remove"),
    "door_install_manifest.py": (CARVE_OUT_CALLER_GATED, "snapshot/restore/mirror are whole-bin mechanics parameterized by the caller's bin_dst; door_install gates"),
    "sandbox_check.py": (
        CARVE_OUT_NOT_A_WRITE,
        "writes are confined to a throwaway sandbox dir; live files are only read and backed up into it",
    ),
    "engine_floor_decide.py": (
        CARVE_OUT_INSTALL_PLANE,
        "runs the plugin's engine-floor-decide.py, which stores one ancestry verdict in <settings_home>/engine-floor-ancestry.json; no other write",
    ),
    "rag_fleet_registration.py": (
        CARVE_OUT_CALLER_GATED,
        "its only write is the runner lock in the caller's work_dir; setup.py's register_fleet_with_example_retrieval_repo gates",
    ),
    "pruner_runner.py": (
        CARVE_OUT_INSTALL_PLANE,
        "rotates <settings_home>/logs/pruner.log, the job's stdout/stderr file; an unrotatable log must not stop a prune tick",
    ),
}


def _refuse_machine_mutation(
    path_being_written: str, *, what: str, check_temp_path: bool = True,
) -> Optional[str]:
    """Guard in front of every real-machine-state mutation this module makes
    (Windows user-PATH registry writes via ``[Environment]::
    SetEnvironmentVariable``, the orphan AppX stub delete, and the
    ``fnm``/brew-or-curl third-party installer). Returns a non-empty reason
    string when the mutation must be refused; ``None`` when it is safe to
    proceed.

    Two independent triggers, either one refuses:

    1. ``COORDINATOR_DISABLE_MACHINE_MUTATION=1`` — a belt-and-braces
       opt-out with no path heuristic at all, set suite-wide by the test
       harness (see ``coordinator_core/conftest.py::_quarantine_real_home``)
       so this whole class of mutation is closed for every test, not just
       ones that happen to route through a temp-rooted path. Applies to
       EVERY call site regardless of ``check_temp_path`` — this is the
       operator-facing switch, unconditional.
       Its scope is install-plane writes only: what it deliberately does
       not reach is enumerated in ``MACHINE_MUTATION_SWITCH_CARVE_OUTS``.
    2. ``path_being_written`` resolves under the OS temp dir
       (``tempfile.gettempdir()``) — the shape of a pytest ``tmp_path``
       fixture, never a genuine install location (a real install's
       settings-home bin dir or claude-CLI dir lives under the operator's
       profile, not system temp). Gated behind ``check_temp_path`` (see
       below).

    ``check_temp_path`` (default ``True``) — the discriminator is "can the
    test sandbox redirect this mutation?", never "is it dangerous?". Trigger
    2 exists for mutations the sandbox CANNOT redirect: the Windows registry
    PATH write and the AppX stub delete land on the real machine regardless
    of what ``tmp_path`` points at (the 2026-07-28 incident this guard was
    built for — a pytest tmpdir fixture path was written into a real
    operator's ``HKCU\\Environment`` PATH), and a real ``brew``/curl-piped
    installer must never run from a test no matter what path is passed.
    Plain FILESYSTEM-path mutations (a file/dir unlink, an rc-block write
    into a profile file) are the opposite case: the sandbox DOES correctly
    redirect them via ``tmp_path`` — that IS the mechanism the coverage-
    extension test suite for the delete/rc-block sites relies on to assert
    real unlink/write behaviour ends-to-end. For those call sites, pass
    ``check_temp_path=False`` so a `tmp_path`-rooted destination is treated
    as a legitimately-sandboxed real write, not a refused one; trigger 1
    (the env var) still refuses them exactly as it refuses every other site.

    Refuses LOUDLY — the caller is expected to print the returned reason to
    stderr — rather than silently no-op'ing, so a genuinely misconfigured
    real install (pointed at temp by accident) fails visibly instead of
    quietly skipping PATH integration and looking like success.
    """
    if os.environ.get(_MACHINE_MUTATION_DISABLE_ENV) == "1":
        return (
            f"refusing to {what}: {_MACHINE_MUTATION_DISABLE_ENV}=1 is set "
            "(test-suite belt-and-braces opt-out)"
        )
    if not check_temp_path:
        return None
    try:
        resolved = Path(path_being_written).resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
    except OSError:
        return None
    if resolved == temp_root or temp_root in resolved.parents:
        return (
            f"refusing to {what}: {path_being_written!s} resolves under the "
            f"system temp dir ({temp_root}) — that is the signature of a "
            "test sandbox path, not a genuine install location"
        )
    return None


def _win_user_path_entries() -> "Optional[tuple[list[str], str, int]]":
    """Read HKCU\\Environment PATH -> (entries, raw_value, value_type).

    Returns None when the value cannot be read at all -- callers print a
    "could not read Windows user PATH" warning and skip integration, matching
    the pre-conversion behaviour on an empty `powershell.exe` result. A missing
    key and a key that exists with no PATH value both mean the same thing --
    an empty PATH, legitimate to prepend onto -- not two branches; both hit
    the same `FileNotFoundError` handling below.

    Reads the RAW registry value: unlike the .NET
    ``GetEnvironmentVariable('PATH','User')`` this replaces, ``%VAR%``
    references are NOT expanded, so a value written back by
    ``_win_user_path_prepend`` preserves them instead of baking in this
    session's expansions.
    """
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            raw, value_type = winreg.QueryValueEx(key, "PATH")
    except FileNotFoundError:
        return ([], "", winreg.REG_EXPAND_SZ)
    except OSError:
        return None
    return ([e for e in raw.split(";") if e], raw, value_type)


def _win_user_path_prepend(entry: str, existing_raw: str, value_type: int) -> bool:
    """Prepend `entry` to HKCU\\Environment PATH, then broadcast the change.

    Writes back with the value type it was read with -- a REG_EXPAND_SZ PATH
    rewritten as REG_SZ silently stops expanding every `%VAR%` it contains,
    which is the classic installer-ate-my-PATH defect.

    The WM_SETTINGCHANGE broadcast is what makes already-running processes
    that honour it (Explorer, and shells launched from it afterwards) observe
    the new value. It is best-effort: a failed broadcast does not fail the write.
    """
    import ctypes
    import winreg
    new_value = f"{entry};{existing_raw}" if existing_raw else entry
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "PATH", 0, value_type, new_value)
    try:
        result = ctypes.c_ulong()
        ctypes.windll.user32.SendMessageTimeoutW(
            0xFFFF, 0x001A, 0, ctypes.c_wchar_p("Environment"), 0x0002, 1000,
            ctypes.byref(result),
        )
    except OSError:
        pass
    return True


_IO_REPARSE_TAG_APPEXECLINK = 0x8000001B


def _orphan_appx_stub(path: str) -> bool:
    """True when `path` is an app-execution alias whose backing package is gone.

    Shape check first (zero-length APPEXECLINK reparse point), then
    resolvability: a live alias' `os.stat` follows to the packaged target,
    an orphan's cannot. Replaces a PowerShell `LinkType -eq 'ReparsePoint'`
    test that could never fire: measured on Windows 11 / PowerShell 5.1, a
    live app-execution alias reports `LinkType` empty and `Target` as an empty
    collection, so the predicate this converts was unreachable for an orphan
    and everything else alike. Detection therefore widens from "never" to
    "actually orphaned" -- and deliberately not to live aliases: measured
    directly against `os.stat` (not PowerShell) on Windows 11, 2026-08-14,
    across all 55 zero-length APPEXECLINK aliases present in
    `%LOCALAPPDATA%\\Microsoft\\WindowsApps`, zero were reported as orphans --
    live aliases resolve through `os.stat` fine, so the resolvability split
    holds.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if st.st_size != 0:
        return False
    if getattr(st, "st_reparse_tag", 0) != _IO_REPARSE_TAG_APPEXECLINK:
        return False
    try:
        os.stat(path)
    except OSError:
        return True
    return False


def _resolve_bin_templates_manifest_root() -> Path:
    """Resolve the agent-klabauter root `_load_bin_templates_manifest` reads from,
    when a caller does not already have one on hand.

    Rung 1: co-located — `bin-templates-manifest.py` lives in agent-klabauter's OWN
    `coordinator/lib/`, the SAME repo as this file (unlike DoE's
    `templates/bin/`, which genuinely is cross-repo and needs the parity
    test's registry-backed resolution). This rung is zero-subprocess,
    zero-env-dependent, and wins on every real checkout of this repo —
    including every test in this file's own directory, which is why
    `_static_bin_family_names()` can stay a practically zero-dependency
    call for its existing bare-arg callers.

    Rung 2: `coordinator_agent_klabauter_root()`'s registry chain, for the
    hypothetical split-install case where `coordinator_core` is resolved
    from somewhere other than beside its own `coordinator/lib/` sibling.
    Mirrors `coordinator_data_root.data_root()`'s two-rung shape."""
    colocated = Path(__file__).resolve().parents[2]
    if (colocated / "coordinator" / "lib" / "bin-templates-manifest.py").is_file():
        return colocated
    _agent_klabauter_root_str, _resolution_class = _engine_root_or_raise()
    return Path(_agent_klabauter_root_str)


class _BinTemplatesManifest:
    """The four named groups `coordinator/lib/bin-templates-manifest.py`
    declares, plus their union — returned by `_load_bin_templates_manifest`
    so callers can pick the group(s) they need without re-deriving
    membership by filtering the flat union (fragile: would require
    reconstructing set membership from a value-equal-but-not-identical
    tuple)."""

    __slots__ = ("ml_family", "ml_explicit", "platform_localize", "launcher_templates", "all")

    def __init__(self, ml_family, ml_explicit, platform_localize, launcher_templates, all_entries) -> None:
        self.ml_family = ml_family
        self.ml_explicit = ml_explicit
        self.platform_localize = platform_localize
        self.launcher_templates = launcher_templates
        self.all = all_entries

    def install_bin_resolvers_entries(self) -> "tuple":
        """Every entry `_install_bin_resolvers` actually installs — i.e.
        every group except `launcher_templates` (rendered elsewhere by
        `gen_claude_author_launcher.py`, never copied via `_install_one` —
        see the manifest module's own docstring on that group)."""
        return self.ml_family + self.ml_explicit + self.platform_localize


_BIN_TEMPLATE_MANIFEST_GROUP_ATTRS = (
    "ML_FAMILY_FILES", "ML_EXPLICIT_FILES", "PLATFORM_LOCALIZE_FILES",
    "LAUNCHER_TEMPLATE_FILES", "ALL_BIN_TEMPLATE_FILES",
)
"""The five `bin-templates-manifest.py` group attribute names
`_load_bin_templates_manifest` reads, in the same order as
`_BinTemplatesManifest.__init__`'s positional args (minus `all_entries`,
which is `ALL_BIN_TEMPLATE_FILES` itself). Extracted to a module constant so
`WRITE_SURFACE`'s ml_family/ml_explicit/platform_localize clauses can name
these attrs in `discovered_by` by reading this constant rather than
restating the strings — a rename here alone keeps both in sync."""


def _load_bin_templates_manifest(agent_klabauter_root: Path) -> "_BinTemplatesManifest":
    """Load ``<agent_klabauter_root>/coordinator/lib/bin-templates-manifest.py``'s
    named `BinTemplateEntry` groups — single source of truth for DoE's
    ``templates/bin/`` classification (its own header: "edited HERE and
    nowhere else"). See that module's docstring for the full contract; see
    `_load_setup_template_manifest` immediately above for why this is an
    ``importlib`` load rather than a normal ``import`` statement (the
    hyphenated filename precludes one)."""
    import importlib.util

    manifest = agent_klabauter_root / "coordinator" / "lib" / "bin-templates-manifest.py"
    if not manifest.is_file():
        raise SubstrateFatalError(
            f"install-substrate: bin-templates-manifest.py not found at {manifest}"
        )
    spec = importlib.util.spec_from_file_location("_bin_templates_manifest", manifest)
    if spec is None or spec.loader is None:
        raise SubstrateFatalError(
            f"install-substrate: could not load bin-templates-manifest.py at {manifest}"
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(spec.name, None)
        raise SubstrateFatalError(
            f"install-substrate: bin-templates-manifest.py at {manifest} failed to "
            f"import ({exc}) — it is corrupt or has a syntax error"
        ) from exc

    ml_family, ml_explicit, platform_localize, launcher_templates, all_entries = (
        getattr(module, attr, None) for attr in _BIN_TEMPLATE_MANIFEST_GROUP_ATTRS
    )
    if not all_entries:
        raise SubstrateFatalError(
            f"install-substrate: ALL_BIN_TEMPLATE_FILES is empty or missing in {manifest} — "
            "bin-templates-manifest.py failed to define it or is corrupt"
        )
    return _BinTemplatesManifest(
        ml_family=tuple(ml_family or ()),
        ml_explicit=tuple(ml_explicit or ()),
        platform_localize=tuple(platform_localize or ()),
        launcher_templates=tuple(launcher_templates or ()),
        all_entries=tuple(all_entries),
    )


# --- C6: foreign-tracked-overwrite guard mechanics ---------------------------
#
# Placement note (the Staff Engineer F4, settled, not negotiable): the tracked-ness
# CLASSIFICATION lives in `_percolation_and_path_steps` (the call site that
# owns destination-provenance semantics), never in `_install_one` — see that
# function's own negative-spec docstring. Everything below is either pure
# write MECHANICS (`_careful_write`, via `atomic_write_bytes`) or a
# structural probe (`_resolve_directory_tracked_set`) with no opinion about
# who is foreign; `_install_one` only learns a `write_strategy` MECHANISM
# selector whose value the call site chooses.


def _resolve_directory_tracked_set(dest_dir: Path) -> Optional["FrozenSet[str]"]:
    """Resolve the set of paths (POSIX-relative to ``dest_dir``) TRACKED by
    whatever git repo (if any) ``dest_dir`` sits inside — the discriminator
    this chunk uses is TRACKED-NESS, not repo ownership (the Staff Engineer finding 0): a
    directory merely sitting inside a foreign repo, with nothing tracked
    under it (e.g. a dotfiles-managed HOME), is correctly NOT foreign under
    this predicate.

    Resolved ONCE per destination DIRECTORY — a single ``git ls-files -z``
    spawn — never per file; callers in `_percolation_and_path_steps` call
    this once for ``setup_dest`` before either write loop.

    Returns ``None`` when the probe itself is UNAVAILABLE — no ``git``
    executable resolvable on PATH, or the spawn itself fails/times out (the
    Windows-first-class degrade case: no bash, no git). Callers MUST treat
    ``None`` as "cannot classify — refuse overwrite, report", per the plan's
    degrade contract, NEVER as "nothing is tracked" (that would silently
    treat an unprobeable machine as safe to force-overwrite).

    Returns an EMPTY frozenset when git IS available but ``dest_dir`` is not
    inside a git repository at all (``git ls-files`` exits non-zero, e.g.
    "not a git repository") — a real, distinct answer (nothing is tracked
    here), not a probe failure."""
    if not dest_dir.is_dir():
        return frozenset()
    result = run_git(["-C", str(dest_dir), "ls-files", "-z", "--", "."])
    # The three-way contract above survives the move onto the shared runner
    # ONLY because `run_git` keeps the probe-failed cases distinguishable from
    # a git that ran and said no: `returncode == 127` is "never spawned" (no
    # git resolvable, bad cwd) and `timed_out` is a genuine `TimeoutExpired`,
    # which are the two the docstring maps to None. Folding either onto the
    # `frozenset()` arm below would report an unprobeable machine as "nothing
    # is tracked here" and hand the caller a force-overwrite it must refuse --
    # the exact silent failure this function's None exists to prevent.
    if result.returncode == 127 or result.timed_out:
        return None
    if not result.ok:
        # Nonzero exit is folded to "not a
        # repo" per the plan's stated two-way contract (unchanged), but we log
        # stderr so a genuine mid-repo failure (corrupt .git, permissions) isn't
        # indistinguishable from a legitimate non-repo when an operator is later
        # debugging an unexpected force-overwrite/delete.
        print(
            f"install-substrate: git ls-files -C {dest_dir} exited "
            f"{result.returncode} (treating as not-a-repo): {result.stderr.strip()}",
            file=sys.stderr,
        )
        return frozenset()
    return frozenset(p for p in result.stdout.split("\x00") if p)


# `settings.json`/`hooks.json` are produced by a wholly separate module
# (`gen_settings_hooks.py::_atomic_write_json`) this chunk does not touch —
# never a legitimate careful-write destination under any circumstance. A
# flawed writeover of `hooks.json` has previously bricked an operator's
# ability to send messages (PM-named hazard) — this is a hard, name-based
# refusal independent of manifest membership.
_CAREFUL_WRITE_FORBIDDEN_NAMES = frozenset({"settings.json", "hooks.json"})


def _assert_careful_write_in_manifest(
    relative_path: str, manifest_relative_paths: "FrozenSet[str]"
) -> None:
    """Blast-radius negative-spec (AC19): the careful-write mechanism must
    never be reachable for a destination outside the percolation manifest
    (``SETUP_TEMPLATE_FILES`` + ``SETUP_TEMPLATE_HOOK_FILES``), and never for
    ``settings.json``/``hooks.json`` under any circumstance. Structurally
    unreachable in the normal call path (`_percolation_and_path_steps`'s two
    write loops iterate the manifest lists themselves, so ``relative_path``
    can only ever BE a manifest entry there) — this assertion is
    defense-in-depth against a future/fuzzed caller that gets it wrong,
    verified directly by a parametrized test rather than left merely
    untested."""
    name = Path(relative_path).name
    if name in _CAREFUL_WRITE_FORBIDDEN_NAMES:
        raise SubstrateFatalError(
            f"install-substrate: refusing careful-write of {relative_path!r} — "
            f"{name} is never a percolation-manifest destination"
        )
    if relative_path not in manifest_relative_paths:
        raise SubstrateFatalError(
            f"install-substrate: refusing careful-write of {relative_path!r} — "
            "not a member of the percolation setup-templates manifest "
            "(SETUP_TEMPLATE_FILES + SETUP_TEMPLATE_HOOK_FILES)"
        )


_OVERWRITE_BACKUP_SUBDIR = "setup-overwrite-backups"
"""Sibling-of-``setup/`` dirname under ``<install_base>/.claude/`` for
`_careful_write_backup_path`'s disposable pre-overwrite backups. Extracted
so `WRITE_SURFACE`'s backup-tree clause reads this same constant rather than
restating the literal — see that clause's docstring."""

_TRACKED_ML_FILES = ("README.md", ".gitignore", "registry.toml.example", "registry.local.toml.example")
"""The `<settings-home>/machine-local/` tracked-template file names copied
by `run`'s Step 2 (seed-if-absent) with preserve-on-diff notice when an
operator-customized copy already differs from the shipped template.
Extracted so both call sites in `run` (the check-only probe and the real
seed loop) and `WRITE_SURFACE`'s clause read one spelling."""

_ML_UNREAL_TOML_NAME = "unreal.toml"
"""`<settings-home>/machine-local/unreal.toml` — the Step 2b concern-
baseline file, seeded once from `unreal.toml.example` and never
subsequently overwritten by `run`."""

_ML_REGISTRY_TOML_NAME = "registry.toml"
"""`<settings-home>/machine-local/registry.toml` — the live, operator-
mutable registry. `run`'s Step 2c seeds it once from
`registry.toml.example` when absent; `_register_hardware_concern` (Step 3g)
separately mutates its `concerns` array in place on every run."""

_ML_HARDWARE_TOML_NAME = "hardware.toml"
"""`<settings-home>/machine-local/hardware.toml` — the Step 3f concern-
baseline file, seeded once from `hardware.toml.example` when absent;
values are written later by `detect-hardware.sh`, not by `run` itself."""

_SETTINGS_MANIFEST_FILENAME = "settings-manifest.md"
"""`<settings-home>/settings-manifest.md` — installed by Step 3c-ii via
`_install_one`, same preserve-on-diff policy as any non-code/non-forced
template (see `_install_one`'s docstring)."""

_WHOAMI_DIRNAME = "coordinator-whoami"
"""Leaf name of the settings-home `coordinator_whoami` package location
(`<settings-home>/coordinator-whoami/`), read by `_c10a_steps`'s Step
C10a-3 (`has_viable_whoami`) as one of two candidate package sources. The
legacy install-base relocation (Steps C10a-1/2) that used to populate this
dir is retired — see `_c10a_steps`."""

_LEGACY_VENV_DIRNAME = ".coordinator-venv"
"""Leaf name of the retired `<install_base>/.claude/.coordinator-venv`
directory; kept only for the retired write-surface clause that declares it."""


def _careful_write_backup_path(install_base: Path, relative_path: str) -> Path:
    """The disposable pre-overwrite backup location for a foreign-tracked
    percolation destination:
    ``<install_base>/.claude/setup-overwrite-backups/<relative-path-with-
    slashes-preserved>.pre-install-<TIMESTAMP>.bak`` — a PLAIN SIBLING of
    ``setup/`` under the same, already-known install base (never inside the
    git-tracked ``setup/`` tree itself, so the backup is not itself subject
    to the next clobber). No registry lookup, no settings-home resolution,
    no coordinator invocation needed to find it — restorable by a human with
    a shell and nothing else:

        cp <install_base>/.claude/setup-overwrite-backups/<relative-path>.pre-install-<TIMESTAMP>.bak \\
           <install_base>/.claude/setup/<relative-path>
    """
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return (
        install_base / ".claude" / _OVERWRITE_BACKUP_SUBDIR
        / f"{relative_path}.pre-install-{timestamp}.bak"
    )


def _careful_write(
    dst: Path, src: Path, *, relative_path: str,
    manifest_relative_paths: "FrozenSet[str]", install_base: Path,
) -> Path:
    """CAREFUL-WRITE CONTRACT (AC6/AC20/AC21): take a disposable, timestamped
    backup of ``dst``'s PRE-EXISTING content OUTSIDE the git-tracked
    ``setup/`` tree, THEN perform a mode-preserving atomic replace via
    :func:`atomic_write_bytes`, THEN return the backup location for the
    caller to report. The backup write happens BEFORE the atomic replace,
    unconditionally — if the backup write itself fails, the overwrite MUST
    NOT proceed (fail loud); this is stricter than
    ``guard_settings_integrity.py``'s best-effort ``.settings-clobbered.bak``
    because C6's destinations have no restore ladder behind them."""
    _assert_careful_write_in_manifest(relative_path, manifest_relative_paths)
    backup_path = _careful_write_backup_path(install_base, relative_path)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(dst, backup_path)
    except OSError as exc:
        raise SubstrateFatalError(
            f"install-substrate: careful-write backup FAILED for {dst} -> "
            f"{backup_path} ({exc}) — refusing to overwrite without a backup in place"
        ) from exc
    if not backup_path.is_file():
        raise SubstrateFatalError(
            f"install-substrate: careful-write backup did not land on disk at "
            f"{backup_path} — refusing to overwrite {dst} without a backup in place"
        )
    atomic_write_bytes(dst, src.read_bytes(), preserve_mode=True)
    return backup_path


def _install_one_effective_bytes(
    src: Path, dst: Path, python_bin_substitution: Optional[str]
) -> bytes:
    """The bytes `_install_one` actually writes/compares for `src` — a plain
    byte-substring replace of every ``__PYTHON_BIN__`` occurrence when
    ``python_bin_substitution`` is not ``None`` (C2), else `src`'s raw
    content unchanged. See `_install_one`'s own docstring for why this
    function does not itself decide WHICH sources get a substitution
    value — only what to do once one is supplied.

    ``dst`` is carried through only to name it in the diagnostic below — a
    missing ``src`` is the single point every read in this module passes
    through, so the existence check lives here rather than at each of the
    three call sites."""
    if not src.is_file():
        raise SubstrateFatalError(
            f"install-substrate: missing source {src} — would write to {dst}"
        )
    raw = src.read_bytes()
    if python_bin_substitution is None:
        return raw
    return raw.replace(b"__PYTHON_BIN__", python_bin_substitution.encode("utf-8"))


def _install_one_content_matches(
    src: Path, dst: Path, python_bin_substitution: Optional[str]
) -> bool:
    """Whether `dst` already holds `src`'s effective (post-substitution)
    content — the substitution-aware replacement for the bare
    ``filecmp.cmp(src, dst, shallow=False)`` every `_install_one` branch
    used before C2. `dst` must already be known to exist; callers gate on
    that themselves (mirrors `filecmp.cmp`'s own precondition)."""
    return dst.read_bytes() == _install_one_effective_bytes(src, dst, python_bin_substitution)


def _install_one_live_would_rewrite(force_overwrite: bool, write_strategy: str) -> bool:
    """Whether `_install_one`'s live path (`check_only=False`) would
    actually rewrite an existing, content-differing destination for this
    `(force_overwrite, write_strategy)` pair.

    check-mode previously
    hand-maintained a second copy of this classification (`write_strategy
    in ("careful", "refuse")` treated as an unconditional no-op) that
    disagreed with the live path for `write_strategy="careful"`: live's
    `elif force_overwrite:` branch performs a real write via
    `_careful_write` there, it only refuses to write for `"refuse"`. This
    is the single predicate both the live branch below and check-mode's
    verdict now consult, so the two cannot drift apart again. Mirrors the
    live path's own branching exactly: no write when the destination
    exists and content differs unless `force_overwrite` is set and the
    strategy isn't `"refuse"`."""
    if not force_overwrite:
        return False
    return write_strategy != "refuse"


def _install_one(
    src: Path, dst: Path, exec_bit: bool, warn_prefix: str, check_only: bool,
    *, force_overwrite: bool = False,
    write_strategy: str = "force",
    careful_manifest_relative_paths: Optional["FrozenSet[str]"] = None,
    careful_relative_path: Optional[str] = None,
    careful_install_base: Optional[Path] = None,
    python_bin_substitution: Optional[str] = None,
) -> Optional[Path]:
    """Overwrite policy — code files vs config files vs caller-forced templates.

    Code files (*.py, *.sh, machine-local/resolve-coordinator-clone/claude-home
    extension-less wrappers, *.cmd): force-overwrite when content differs.
    Config files (*.toml and all others): preserve-on-diff — protect operator
    customizations.

    The third input to the policy, ``force_overwrite``, is an explicit
    caller-forced class: it ORs with (never replaces) the suffix/name
    classification above. This function deliberately does NOT learn to
    recognize doctrine-tracked-but-non-code templates by name or suffix —
    that classification decision belongs to the call site that owns the
    semantics of what it's installing, not to this shared low-level copier.
    The percolation hook files (``percolate-store.yaml``, the pre-ci/pre-rsync
    ``.gitkeep`` markers, the post-rsync allowlist, the README) are the
    motivating case: they read like operator config by suffix/name (a
    ``.yaml``, a ``.gitkeep``, a ``.txt``, a ``.md``) but are actually
    doctrine-tracked templates sourced from the coordinator-claude/DoE tree,
    so a stale destination must be repaired on re-install rather than
    preserved as if it were operator customization — see
    `_percolation_and_path_steps`'s ``setup_hook_files`` loop, which passes
    ``force_overwrite=True`` for exactly this reason.

    ``write_strategy`` (C6) is a MECHANISM selector only — ``"force"``
    (default, preserves every non-percolation caller's existing behaviour
    unchanged: a plain ``shutil.copyfile``), ``"careful"`` (foreign-tracked
    overwrite: disposable pre-write backup + mode-preserving atomic replace
    via :func:`_careful_write`/:func:`atomic_write_bytes`, requires
    ``careful_relative_path``/``careful_manifest_relative_paths``/
    ``careful_install_base``), or ``"refuse"`` (the git-identity-probe-
    unavailable degrade: content differs but the destination is left
    untouched, reported rather than silently skipped). This function still
    learns NOTHING about destination provenance — the call site
    (`_percolation_and_path_steps`) decides the VALUE, this function only
    executes whichever mechanism it is told to (the Staff Engineer F4).

    Returns the disposable backup ``Path`` when a ``"careful"`` write
    actually performed a backup-then-replace this call (WRITE_SURFACE
    clause 15's resolution — see `_percolation_and_path_steps`, which
    accumulates these across both its loops and journals them once);
    ``None`` in every other case (cold creation, force-overwrite,
    preserve-on-diff, refuse, check-only).

    ``python_bin_substitution`` (C2, AC6/AC8) is the same shape of input as
    ``force_overwrite``/``write_strategy``: an explicit, caller-supplied
    value, never a name/suffix this function recognizes on its own — the
    classification decision (which families need the substitution) stays
    at the call site (`_install_bin_resolvers`), per this docstring's own
    opening paragraph. When not ``None``, every literal ``__PYTHON_BIN__``
    occurrence in ``src``'s bytes is replaced with this value before the
    content is written OR compared against ``dst`` — this is a byte
    substring replace, not template-aware, and is a silent no-op on any
    source that does not carry the token (the POSIX extensionless
    forwarders in the same static families carry no such token — see
    `_install_bin_resolvers`'s call site comment). ``None`` (the default)
    preserves every existing caller's byte-verbatim-copy behaviour
    unchanged.

    Negative-spec (AC6 durability): this in-file substitution is NOT the
    durable fix by itself. Coordinator-content-repo's landed SessionStart sweep
    (``coordinator/hooks/scripts/_bin_impl_drift.py``) byte-copies
    ``templates/bin/`` content verbatim on a genuine template change, with
    no re-bake step — so a template edit re-introduces the literal
    ``__PYTHON_BIN__`` token here until the next full install re-runs this
    function. The durable half is ``<settings-home>/bin/.python-bin``,
    written by the shim's own runtime probe (never touched by the sweep,
    which only iterates ``templates/bin/``) — this function does not write
    that sidecar; see C1."""
    reason = None
    name = src.name
    if src.suffix in (".py", ".sh"):
        force_overwrite = True
        reason = "code file"
    if name in ("machine-local", "resolve-coordinator-clone", "claude-home") or src.suffix == ".cmd":
        force_overwrite = True
        reason = "code file"
    if reason is None and force_overwrite:
        reason = "tracked template"

    if check_only:
        if dst.exists() and _install_one_content_matches(src, dst, python_bin_substitution):
            print(f"[install-substrate] check: {dst.name} up to date -> {dst} (no-op)")
            return
        # The old
        # `write_strategy in ("careful", "refuse")` clause treated BOTH
        # strategies as an unconditional check-mode no-op, but the live path
        # (`elif force_overwrite:` below) only refuses to write for
        # "refuse"; "careful" with force_overwrite=True and differing
        # content performs a REAL write via `_careful_write`. Check must
        # follow the live path's actual verdict, not a hand-maintained
        # second copy of its classification — `_install_one_live_would_rewrite`
        # is that single shared predicate.
        if dst.exists() and not _install_one_live_would_rewrite(force_overwrite, write_strategy):
            if write_strategy in ("careful", "refuse"):
                # CHECK-MODE CONTRACT (AC6): a foreign-tracked (or
                # git-identity-unresolvable) destination live would not
                # rewrite reports as "not managed here" rather than raising
                # — check must not hard-fail forever on the two
                # destinations that were already dirty before this guard
                # existed, with no remediation the plan permits.
                print(
                    f"[install-substrate] check: {dst.name} not managed here "
                    f"(foreign-tracked, or git identity unresolvable) at {dst} — "
                    "not reported as stale"
                )
            else:
                # Same classification the live path uses (`reason`/`force_overwrite`
                # above): a destination outside the code-file/tracked-template
                # classes is preserve-on-diff live, exit 0 — check-mode must agree
                # rather than demanding a state (a rewritten, byte-identical
                # destination) the live path itself refuses to produce (C3/AC5).
                print(
                    f"[install-substrate] check: {dst.name} operator-customized "
                    f"(preserve-on-diff) at {dst} — not reported as stale"
                )
            return
        status = "stale" if dst.exists() else "absent"
        raise SubstrateFatalError(
            f"install-substrate: check failed: {dst.name} is {status} at {dst} "
            f"(would write from {src})"
        )

    if not dst.exists():
        atomic_write_bytes(
            dst, _install_one_effective_bytes(src, dst, python_bin_substitution),
            preserve_mode=True,
        )
        if exec_bit:
            dst.chmod(dst.stat().st_mode | 0o111)
    elif force_overwrite:
        if not _install_one_content_matches(src, dst, python_bin_substitution):
            if write_strategy == "careful":
                if (
                    careful_relative_path is None
                    or careful_manifest_relative_paths is None
                    or careful_install_base is None
                ):
                    raise SubstrateFatalError(
                        f"install-substrate: write_strategy='careful' for {dst} requires "
                        "careful_relative_path/careful_manifest_relative_paths/"
                        "careful_install_base — call-site bug"
                    )
                backup_path = _careful_write(
                    dst, src,
                    relative_path=careful_relative_path,
                    manifest_relative_paths=careful_manifest_relative_paths,
                    install_base=careful_install_base,
                )
                print(
                    f"[{warn_prefix}] updated {dst.name} ({reason}; re-install overwrites) "
                    f"via CAREFUL write (foreign-tracked destination) — "
                    f"destination: {dst}, backup: {backup_path}"
                )
                if exec_bit:
                    dst.chmod(dst.stat().st_mode | 0o111)
                return backup_path
            elif write_strategy == "refuse":
                # Windows-first-class degrade: the git-identity probe is
                # unavailable (no git on PATH) — refuse the overwrite rather
                # than guess, but still REPORT it (never a silent skip).
                # Cold creation is entirely unaffected by this branch — it
                # never reaches here (see the `if not dst.exists()` branch
                # above, unconditional regardless of write_strategy).
                print(
                    f"[{warn_prefix}] refusing to overwrite {dst.name} at {dst} — "
                    "git identity probe unavailable (no git on PATH); content "
                    "differs but destination preserved. Re-run once git is "
                    "resolvable on PATH to deliver this update safely."
                )
            else:
                # C0: routed through atomic_write_bytes (same-directory
                # mkstemp + os.replace) rather than a bare shutil.copyfile —
                # the previous check-then-write (filecmp.cmp above, then a
                # non-atomic copy here) was a TOCTOU window a peer session
                # could observe mid-copy on exactly the hot-path files this
                # plan exists to speed up (_machine_local.py, the .cmd
                # shims). os.replace is atomic on both Windows and POSIX, so
                # a concurrent reader now always observes either the old or
                # the new complete content, never a torn write.
                print(f"[{warn_prefix}] updated {dst.name} ({reason}; re-install overwrites)")
                atomic_write_bytes(
                    dst, _install_one_effective_bytes(src, dst, python_bin_substitution),
                    preserve_mode=True,
                )
                if exec_bit:
                    dst.chmod(dst.stat().st_mode | 0o111)
        elif exec_bit:
            # Content already matches, but reapply the exec bit anyway: it can be
            # lost out-of-band (Windows checkout, core.fileMode=false, an archive
            # extraction, a permission-dropping copy) without the content
            # changing, and re-install is the documented repair path. Mirrors the
            # unconditional reapply on the preserve/identical branch below —
            # force-overwrite classes (.py/.sh/.cmd/wrappers) are exactly the
            # classes where the exec bit is load-bearing, so skipping it here
            # would silently leave the repair path non-functional.
            dst.chmod(dst.stat().st_mode | 0o111)
    elif _install_one_content_matches(src, dst, python_bin_substitution):
        if exec_bit:
            dst.chmod(dst.stat().st_mode | 0o111)
    else:
        if warn_prefix == "claude-home":
            print(
                f"[claude-home] WARNING: operator-customized {dst.name} preserved, "
                "but claude-home is a cross-repo contract surface — customization "
                f"is anti-doctrine. Diff against {src} and restore unless intentional."
            )
        else:
            print(
                f"[machine-local] operator-customized {dst.name} preserved; "
                f"template at {src} for diff reference"
            )


def _agent_cmd_dest_name(name: str) -> str:
    """The INSTALLED `.cmd` sibling's filename never carries the installed
    name's own extension either — e.g. an installed name `foo.sh` would get
    `foo.cmd`, never the malformed `foo.sh.cmd` a naive `f"{name}.cmd"` would
    produce (AC7 parity fix — historically exercised by the now-retired
    `mint-deliverable-id.sh` divergence, before that CLI's installed name was
    made extensionless). For an extensionless installed name (the case for
    every current agent-helper CLI) this is a no-op (`Path(name).stem ==
    name`)."""
    return Path(name).stem + ".cmd"


# Provenance markers for `_sweep_orphaned_agent_helpers`. `_AGENT_FORWARDER_
# MARKER`/`_AGENT_CMD_FORWARDER_MARKER`/`_AGENT_PS1_FORWARDER_MARKER` are
# substrings of the exact bodies `_write_agent_forwarder`/
# `_write_agent_cmd_forwarder`/`_write_agent_ps1_forwarder` emit below — defined
# once here and interpolated into those bodies (rather than duplicated as
# separate literals) so a positive-identification check can never drift out
# of sync with what the generators actually write. None of these strings
# appears in any OTHER family this module installs (ml_family/ch_family's
# machine-local and claude-home sources, the DoE-copied
# platform-localize/resolve-coordinator-clone templates, python3.cmd, or
# the 5 resolver files) — those are copied verbatim from source trees this
# module does not author, so they carry none of this module's own
# generated-body text.
#
# `_LEGACY_CMD_MARKER` is DIFFERENT in kind: it identifies `.cmd` files
# written by the RETIRED copy-a-source-.cmd-verbatim approach
# (`_write_agent_forwarder`'s docstring), whose bodies were byte-identical
# copies of a `coordinator/bin/<stem>.cmd` authored by
# `coordinator/bin/gen-launcher-shim.py` — every real, pre-existing
# agent-helper `.cmd` orphan on a live install predates the current
# generator and carries THIS marker, not `_AGENT_CMD_FORWARDER_MARKER`.
# Unlike the two markers above, this one is NOT exclusive to agent-helper
# forwarders — `gen-launcher-shim.py` also generated the legitimate,
# still-installed-every-run `platform-localize.cmd` and
# `resolve-coordinator-clone.cmd` DoE templates, confirmed carrying this
# exact marker on a live install. A legacy-marker match is therefore
# NEVER sufficient on its own; `_sweep_orphaned_agent_helpers` additionally
# requires the name be absent from `_static_bin_family_names()` (every
# other family's complete, statically-known name set) before treating a
# legacy-marker file as sweepable — see that function's docstring.
# The resolver module a generated forwarder imports, named ONCE so the marker
# below and `_write_agent_forwarder`'s emitted body cannot drift apart, and so
# `percolate`'s rename map rewrites both together (this token carries the repo
# name; see `_AGENT_FORWARDER_MARKER_RE` below). It is the DEFAULT, not the
# only value: a dual-tree box installs a second forwarder cohort bound to the
# LIVE SOURCE tree's resolver -- see `_install_live_source_tree_forwarders`.
_AGENT_RESOLVER_MODULE = "_resolve_agent_klabauter"
_AGENT_FORWARDER_MARKER = f"from {_AGENT_RESOLVER_MODULE} import exec_cli"

# SWEEP-SIDE identification of the extensionless Python forwarder family is
# resolver-name-AGNOSTIC, and deliberately NOT `_AGENT_FORWARDER_MARKER`
# containment. The resolver module's basename carries this repo's name, and
# `percolate`'s rename map rewrites it on publish (`resolve-agent-klabauter/
# _resolve_agent_klabauter.py` -> `resolve-agent-klabauter/_resolve_agent_
# klabauter.py`, `coordinator_core/percolate/rewrite_basename.py`), so the
# constant above is one string in the authoring tree and a DIFFERENT string
# in the published image that actually runs installs. An exact-substring
# check against whichever name the running image was built with therefore
# cannot identify a body generated under the other one -- and such bodies
# are live: four extensionless forwarders carrying the pre-rename import
# line, whose `coordinator/bin/<name>.py` targets are already deleted from
# both trees, were confirmed on a live settings-home 2026-08-30
# (cross-repo/inbox/2026-08-30-coordinator-content-repo-em-four-orphaned-bin-forwarders-
# outlive-their-deleted-engine-targets.md). They reproduce exactly the
# "carry NEITHER marker and fall through both branches ... silently
# unsweepable forever" shape `_PRE_MARKER_LEGACY_ORPHAN_NAMES` below was
# minted for. A bounded name set is the wrong remedy HERE because it cannot
# generalize past the names known today, and the next resolver rename mints
# a fresh unsweepable cohort; this pattern identifies the family by the
# generated body's own invariant structure -- the import line this module's
# own f-string writes -- which no resolver rename, past or future, drifts.
# Still positive identification, never absence-implies-orphan: a body must
# match this module's generated import line, and condition 2 (absence from
# the run's complete write set) gates the delete unchanged afterwards.
_AGENT_FORWARDER_MARKER_RE = re.compile(
    r"^from _resolve_[A-Za-z0-9_]+ import exec_cli(?![A-Za-z0-9_])", re.MULTILINE
)
_AGENT_CMD_FORWARDER_MARKER = "GENERATED by _write_agent_cmd_forwarder"
_AGENT_PS1_FORWARDER_MARKER = "GENERATED by _write_agent_ps1_forwarder"
_LEGACY_CMD_MARKER = "Generated by coordinator/bin/gen-launcher-shim.py"

# Pre-`_LEGACY_CMD_MARKER` orphan names: `.cmd` files hand-authored before
# `gen-launcher-shim.py` existed to stamp `_LEGACY_CMD_MARKER` at all, so
# they carry NEITHER marker and fall through both branches of
# `_sweep_orphaned_agent_helpers`'s marker check — silently unsweepable
# forever, unlike every marker-carrying orphan that check does catch. This
# module's own docstring (see `_sweep_orphaned_agent_helpers`) already names
# `mint-deliverable-id.sh.cmd` as "confirmed live" motivating evidence for
# the legacy-marker branch, but a live install audit (C6,
# docs/plans/2026-08-10-entrypoint-gate-launcher-and-changed-only.md) found
# the on-disk file itself predates even that marker generation, so the
# branch it supposedly motivated never actually matches it. A bounded,
# explicitly-named set — never a name-shape heuristic — because deletion
# stays opt-in per file, matching this function's own "positive
# identification, never absence-implies-orphan" contract.
_PRE_MARKER_LEGACY_ORPHAN_NAMES = frozenset({"mint-deliverable-id.sh.cmd"})

# KILLED-OP ORPHAN NAMES (C1, docs/plans/2026-08-30-twenty-one-bin-names-
# reach-the-door-or-are-thoroughly-dead.md). K-068 (authority DR-374/
# DR-372, pre-recorded at K-060, deleted in `ae9607e410`) removed these
# three names' `coordinator/bin/<name>.py` from BOTH this repo and the
# engine it publishes. That is precisely the shape `door_install.py ::
# launcher_is_installable` reads as "never resolvable in the first place"
# (the extensionless-twelve carve-out: no `.py` HERE means the predicate
# answers True, i.e. "leave the image alone") rather than "deliberately
# killed" -- so a name still rostered in `docs/install/bin-inventory.json`
# keeps its dead image reinstalled every run, and a name already dropped
# from the roster (`repair-empty-review-trail-ranges`) is never iterated by
# the per-name install loop at all and so never reaches
# `remove_stale_named_forwarder` either. Neither the roster edit alone nor
# the per-name-loop reap alone can retire these three; this bounded,
# explicitly-named set (never a name-shape heuristic, matching
# `_PRE_MARKER_LEGACY_ORPHAN_NAMES` immediately above) gives
# `_sweep_orphaned_agent_helpers` a roster-independent, manifest-independent
# way to positively identify them for removal regardless of which of those
# two states a given box is in. A killed op answers "does not exist",
# never a gravestone refusal -- keeping an image for a killed op is the
# shape K-068 removed.
#
# `coordinator-auto-push` joined this set 2026-09-01, same shape, different
# plan: C8 of docs/plans/2026-08-30-who-pushes-and-when.md gravestoned the
# per-commit auto-push machinery, deleting `coordinator/bin/coordinator-auto-
# push.py` and its `bin-inventory.json` row together (`124e2c5c5c`). The
# roster edit dropped the name from the per-name install loop, so
# `remove_stale_named_forwarder` never iterated it, and the three forwarder
# images already on disk (extensionless + `.cmd` + `.ps1` — one stem, so one
# entry retires all three) outlived their target. What they became is worse
# than inert: `_resolve_agent_klabauter.exec_cli` exits 127 with "coordinator helper
# ... is missing under the resolved live-working-tree root — run python3
# <engine-clone>/scripts/setup.py to repair the plugin tree", advice that
# cannot work because nothing is missing to repair. Reported from
# example-cockpit-repo 2026-09-01, where the still-installed `.git/hooks/post-
# commit` reaches the forwarder on every single commit.
_KILLED_OP_ORPHAN_NAMES = frozenset({
    "coordinator-write-review-trail",
    "list-review-trail-records",
    "repair-empty-review-trail-ranges",
    "coordinator-auto-push",
    "schema-drift-gate",
    "reap-claims-for-repos",
})

# NATIVE-FORWARDER MANIFEST (C4a, docs/plans/2026-08-26-every-forwarder-that-
# can-reach-the-door-does.md). A native `.exe` forwarder image (C5) carries
# no text marker `_sweep_orphaned_agent_helpers`'s existing branches can find
# — `entry.read_text()` on a binary image either raises `UnicodeDecodeError`
# (falling through the sweep's own except-continue, so the entry is silently
# skipped) or, worse, happens to decode and simply never contains any of the
# `_AGENT_*_MARKER` substrings, which reads as "not ours" rather than "opaque
# to this check". Positive identification therefore cannot be a content
# marker for this family the way it is for the text-forwarder families —
# it must be established BEFORE any attempt to read the entry as text.
#
# Chosen mechanism: an install-side manifest of names this installer has
# written as native-forwarder images, not a resource/version stamp baked
# into the emitted binary. A resource stamp would still require opening and
# parsing the image's own bytes to identify it (PE resource sections are
# Windows-specific and format-fragile, and a stamp defeats itself the moment
# an operator hand-replaces the binary without preserving it) — a manifest
# is a plain-text side file this module already knows how to write/read
# atomically (see `_write_dispatch_root_bake`/`_dispatch_root_cache_path`
# above for the established shape), needs no image-format parsing, and
# generalizes to ANY future opaque-format forwarder, not only `.exe`. The
# manifest name is `_`-prefixed so it is excluded outright by the sweep's
# own leading-`_`/`.` filter, exactly like `_machine_local.py` and friends.
_NATIVE_FORWARDER_MANIFEST_NAME = "_native-forwarder-manifest.json"


def _native_forwarder_manifest_path(dst_dir: Path) -> Path:
    """The manifest's on-disk location — a sibling of the forwarders it
    names, inside ``dst_dir`` itself, so it travels with an install/uninstall
    of that same directory rather than living in a separate machine-local
    store."""
    return dst_dir / _NATIVE_FORWARDER_MANIFEST_NAME


@dataclass(frozen=True)
class NativeForwarderManifestRead:
    """Tri-state manifest read result (C5): ``measured`` is True for BOTH
    the normal absent-manifest case ("nothing has ever been recorded here,
    genuinely none installed") and a validly-parsed manifest (including a
    validly-parsed empty ``names`` list) -- False only when the manifest
    file EXISTS but this read could not trust what it says: an OSError on
    an existing path (permission denial, a directory where a file was
    expected, ...) or content that fails to parse as the documented shape
    (malformed JSON, a non-dict top level, a non-list ``names`` field, or a
    non-string entry inside it). ``measured=False`` must never be read as
    "empty" by a caller that can distinguish the two -- see
    `_union_native_forwarder_manifest` and
    `settings_home_report._is_door_owned_forwarder_slot`."""

    names: "frozenset[str]"
    measured: bool


def _read_native_forwarder_manifest_state(dst_dir: Path) -> NativeForwarderManifestRead:
    """The tri-state read behind `_read_native_forwarder_manifest`'s plain
    set -- see `NativeForwarderManifestRead` for what `measured` means and
    why an absent manifest is `measured=True` (the normal pre-C5 state)
    while an unreadable-or-malformed ONE is `measured=False` (this read
    cannot say what is or isn't installed)."""
    path = _native_forwarder_manifest_path(dst_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return NativeForwarderManifestRead(frozenset(), True)
    except OSError:
        return NativeForwarderManifestRead(frozenset(), False)
    try:
        data = json.loads(raw)
    except ValueError:
        return NativeForwarderManifestRead(frozenset(), False)
    names = data.get("names") if isinstance(data, dict) else None
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return NativeForwarderManifestRead(frozenset(), False)
    return NativeForwarderManifestRead(frozenset(names), True)


def _read_native_forwarder_manifest(dst_dir: Path) -> "set[str]":
    """The set of names this installer has previously written as native-
    forwarder images. Callers that only ever need the name set — every
    census-row-1 caller as of C5 — keep using this; it collapses the
    tri-state read's `measured=False` case to the empty set, matching this
    module's other best-effort side-file reads
    (`_dispatch_engine_stamp_bytes`), which is the correct behaviour for
    those callers but NOT for a read-union-write or a sweep-authorization
    site — see `_read_native_forwarder_manifest_state` for the distinction
    those sites must make instead."""
    return set(_read_native_forwarder_manifest_state(dst_dir).names)


def _write_native_forwarder_manifest(dst_dir: Path, names: "set[str]") -> None:
    """Persist the complete current set of native-forwarder names this run
    wrote — an overwrite, not an append, matching ``_sweep_orphaned_agent_
    helpers``'s own "absence from this run's complete write set" contract
    (condition 2): a name this run no longer writes must also stop being
    manifest-protected next run, or the manifest itself would grow into a
    permanent protection list no orphan could ever be swept from. Best-
    effort — a write failure here degrades to "next run's sweep can't see
    this run's native forwarders via the manifest", never an install
    failure, matching ``_write_dispatch_root_bake``'s posture for the same
    reason (this is an accelerator/index, not authoritative install state;
    the forwarder files themselves are authoritative)."""
    path = _native_forwarder_manifest_path(dst_dir)
    tmp_path: Optional[Path] = None
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = dst_dir / f".{_NATIVE_FORWARDER_MANIFEST_NAME}.{os.getpid()}.tmp"
        tmp_path.write_text(
            json.dumps({"names": sorted(names)}), encoding="utf-8", newline="\n"
        )
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _union_native_forwarder_manifest(dst_dir: Path, written_names: "set[str]") -> None:
    """Read-union-write: add ``written_names`` to whatever the manifest
    already records, then persist the union -- the manifest-update shape a
    PARTIAL writer (one that only ever writes a subset of names in a single
    invocation) must use instead of ``_write_native_forwarder_manifest``'s
    overwrite-with-complete-set contract.

    ``_write_native_forwarder_manifest`` is correct for the full-install
    loop, which iterates every name in ``agent_helper_target_map`` every
    run and can therefore safely treat "not written this run" as "no
    longer native" (its own docstring's condition 2). ``forwarder_self_heal``
    is not that caller: it writes only the handful of names missing THIS
    invocation, so calling the overwrite writer with just those names would
    silently drop manifest-protection for every other name already on
    record -- the exact defect this function exists to avoid. Callers doing
    a partial write MUST call this instead of
    ``_write_native_forwarder_manifest`` directly.

    Best-effort, matching the writer it wraps: a read or write failure here
    degrades to "the sweep can't see this invocation's native forwarders
    via the manifest", never a self-heal failure. Caller is expected to
    hold `held_lock` on ``dst_dir`` already (self-heal takes it before
    calling this), so the read-union-write is race-safe against a
    concurrent full install's overwrite of the same file.

    UNMEASURED IS NOT EMPTY HERE (C5). An unreadable/malformed manifest
    read as the empty set and unioned in would write JUST
    ``written_names`` — silently dropping every other name this manifest
    already recorded, i.e. truncating to this run's partial set. This
    caller is a PARTIAL writer by contract (see the docstring above), so
    that truncation is real, not hypothetical. On an unmeasured read this
    function writes nothing at all: `written_names` land on disk as
    forwarder files regardless (this function only maintains the
    manifest's index of them), and skipping the write here just means
    THIS run's names are not YET manifest-protected -- degrading, again,
    to "the sweep can't see them via the manifest", the same best-effort
    posture as every other failure mode this function already tolerates."""
    if not written_names:
        return
    state = _read_native_forwarder_manifest_state(dst_dir)
    if not state.measured:
        return
    _write_native_forwarder_manifest(dst_dir, set(state.names) | written_names)


class _StaticFamilyAlreadyServed:
    """Return marker from `_cut_over_to_native_door`: a static bin family
    (e.g. `ch_family`'s `claude-home`) already owns this name's file(s), so
    the caller must write NOTHING -- distinct from `None` ("no door, write
    the Python pair") and from a `Path` ("cutover succeeded"). DISCRIMINATE
    WITH `is`, NEVER TRUTHINESS: this instance is truthy, so `if
    _cut_over_to_native_door(...)` reads it as a successful cutover, and no
    `__bool__` value separates all three returns."""


_STATIC_FAMILY_ALREADY_SERVED = _StaticFamilyAlreadyServed()


class _NoLauncherForThisName:
    """Return marker from `_write_native_door_forwarder` /
    `_cut_over_to_native_door`: NO launcher of any kind is to be written -- not
    the native image, and not the Python forwarder either. A publish-excluded
    name everywhere; a publish-renamed name on Windows only.

    THE THIRD MEANING `None` WAS CARRYING. `_write_native_door_forwarder`'s
    `launcher_is_installable`-false branch states its own intent in the
    comment above it: "skipping the write leaves the name off PATH entirely
    -- which is the intended end state here." It then returned `None`, which
    is the caller's signal for the DOORLESS fallback ("no door, write the
    Python pair"). So the installer printed "no launcher installed", removed
    the stale image, and immediately wrote an EXTENSIONLESS Python forwarder
    for the same name -- a file Windows cannot execute at all (no PATHEXT
    match), for 14 repo-side names (`publish`, `percolate-push`,
    `percolate-round`, `coordinator-publish`, `engine-gap-lint`, ...).

    This is the same conflation `_STATIC_FAMILY_ALREADY_SERVED` was minted
    for, one case later: that sentinel exists because "`None` alone can no
    longer stand for 'write nothing here'", and this branch never got its
    own. DISCRIMINATE WITH `is`, exactly as for the static-family marker --
    every non-`Path` return here is distinguished by identity, never by
    truthiness."""


_NO_LAUNCHER_FOR_THIS_NAME = _NoLauncherForThisName()


def _door_engine_root() -> Optional[Path]:
    """The engine root the native door leg installs FROM -- resolved through
    `engine_root_for_install.resolve_engine_root_for_install()`, never from
    the live agent-klabauter checkout this installer is running out of.

    THE LIVE CHECKOUT IS NEVER AN ENGINE ROOT, AND FEEDING IT HERE KILLED
    THE WHOLE LEG SILENTLY. `_install_bin_resolvers` previously passed
    `agent_klabauter_root_resolved` straight through to
    `_write_agent_helper_forwarders`. That path is correct for deriving
    WHICH names exist (`_derive_agent_helper_target_map` reads the live
    tree's `coordinator/bin/`), and wrong for deciding WHERE the door comes
    from: agent-klabauter's working tree carries no `coordinator_core/_engine_stamp`
    and never will -- `engine_root_for_install`'s own negative spec says so
    in as many words ("Never returns the live agent-klabauter checkout as an engine
    root answer"). So `_write_native_door_forwarder`'s `is_engine_root()`
    guard rejected it for EVERY name, returned `None` for every name, and
    the loop fell through to the bare Python forwarder 382 times -- on
    Windows a file PATHEXT cannot even resolve by bare name. No `.exe` was
    written or refreshed on any agent-klabauter-driven install run.

    That is why a door fix that shipped and an install that ran to exit 0
    left 373 of 374 installed images on the pre-fix `d1e570dc1e` build,
    hardlinked to one orphaned inode, and `cross-repo-memo` hung
    (2026-09-01). The receipt is the manifest that run wrote:
    `{"names": []}`. `scripts/setup.py`'s own door step already resolved
    through this resolver -- which is exactly why `coordinator-invoke.exe`
    was the ONE image any install had ever refreshed. This makes the
    382-name leg use the same root as the one-name leg beside it.

    Returns `None` when no published engine exists on this box, printing
    the resolver's own runnable remediation ONCE. `None` is the same
    doorless signal `_cut_over_to_native_door` already handles, so a box
    with no engine still installs its Python forwarders rather than
    failing -- but it says so once, as a summary, instead of 382 times as
    per-name noise nothing reads.
    """
    from coordinator_core.install.engine_root_for_install import (
        resolve_engine_root_for_install,
    )

    resolved = resolve_engine_root_for_install()
    if resolved.root is not None:
        return resolved.root
    print(
        "[install-substrate] no native door images installed -- "
        f"{resolved.remediation}",
        file=sys.stderr,
    )
    return None


def _cut_over_to_native_door(
    name: str,
    bin_dst: Path,
    check_only: bool,
    *,
    engine_root: Optional[Path],
    static_family_names: "frozenset[str]" = frozenset(),
    source: "Optional[Path]" = None,
) -> "Union[Path, None, _StaticFamilyAlreadyServed, _NoLauncherForThisName]":
    """Attempts the C5 cutover for one door-eligible `name`, returning:

      - the native image `Path` on a successful cutover;
      - `None` when this name has no door to cut over to and the caller
        must write the ordinary Python forwarder pair (the doorless
        fallback);
      - `_STATIC_FAMILY_ALREADY_SERVED` when `name` is in
        `static_family_names` -- a static bin family (e.g. `ch_family`'s
        `claude-home`) already owns this name's file(s), and the caller
        must do NOTHING for it, not even fall back to the Python pair.

    THE TWO-MEANING SPLIT THIS SENTINEL EXISTS FOR (ruling 2, DR-365: ONE
    PATH, ONE OWNER). `None` used to be the sole non-Path return and the
    caller (`_write_agent_helper_forwarders`) treated any non-`None` -- er,
    any non-Path-having -- return the same way: "write the Python pair".
    That is correct for the doorless-root case (there genuinely is no
    forwarder yet) and WRONG for a static-family-owned name (the family's
    file already IS this name's forwarder; writing a Python trampoline over
    it costs the family its exec bit / overwrites its own body). The two
    cases share no other distinguishing feature at the caller, so they need
    two distinguishable return shapes, not one `Optional[Path]`. Callers
    MUST check `is _STATIC_FAMILY_ALREADY_SERVED` before falling back to a
    Python-pair write on any non-Path result.

    Static-family membership is checked FIRST, before `engine_root` is even
    consulted -- an already-served name needs no door lookup at all.

    THE KILL (PM ruling 2026-08-27). C5 originally wrote the native image
    ADDITIVELY, leaving the `.py`/`.cmd` pair in place as unreachable dead
    weight. `door_install.remove_superseded_python_forwarders`'s own
    docstring carries why that was wrong: the retained `.cmd` body is not
    merely outranked but wrong-if-reached, and its harmlessness rested on
    PATHEXT ranking plus install ordering rather than on any invariant.
    The pair is now REMOVED on a successful cutover, and -- the half that
    keeps this safe -- simply never written in the first place, so a
    cut-over name costs one native install instead of three writes and a
    delete. This call does not pass `static_family_names` down as
    `exempt_names`: a static-owned name already returned above, so
    `remove_superseded_python_forwarders` is only ever reached here for a
    non-exempt name, and `exempt_names` stays that function's own contract
    (it is the function that deletes files) for callers that don't have
    this function's own early return.

    `None` IS *A* FALLBACK SIGNAL, NOT THE ONLY ONE, AND NOT AN ERROR. A
    root that cannot supply a door (no engine stamp) returns `None` here,
    and the caller then writes the ordinary Python pair for that name --
    the doorless fallback, preserved intact for every name NOT already
    served by a static family. The kill removes a superseded artifact,
    never the only route to the engine.

    `forwarder_self_heal.py` tests this call's return for truthiness rather
    than `is`, and is safe only because it never passes
    `static_family_names` (so `_STATIC_FAMILY_ALREADY_SERVED` cannot arise
    there) and only ever acts on names ABSENT from `bin_dst`, which a
    static-family name never is. Passing the set in there without
    converting that test to `is` would silently reintroduce the
    conflation this sentinel exists to prevent.

    `source` (C5 part b) is the door path a caller looping over many names
    already installed ONCE, threaded straight through to
    `_write_native_door_forwarder`/`install_named_forwarder` so this name's
    cutover does not pay a redundant `install_door` call. Defaults to
    `None`, which reaches `install_door` exactly as before."""
    if name in static_family_names:
        return _STATIC_FAMILY_ALREADY_SERVED
    if engine_root is None:
        return None
    native_dst = _write_native_door_forwarder(
        name, bin_dst, check_only, engine_root=engine_root, source=source
    )
    if native_dst is _NO_LAUNCHER_FOR_THIS_NAME:
        return native_dst
    if native_dst is None or check_only:
        return native_dst
    from coordinator_core.install import door_install

    door_install.remove_superseded_python_forwarders(bin_dst, name)
    return native_dst


def _write_native_door_forwarder(
    name: str, bin_dst: Path, check_only: bool, *, engine_root: Path,
    source: "Optional[Path]" = None,
) -> "Union[Path, None, _NoLauncherForThisName]":
    """Writes the native `.exe`-direct door forwarder for one door-eligible
    `name` (C5) via `door_install.install_named_forwarder` (hardlink-to-
    the-installed-door-or-copy; see that function's own docstring for the
    mechanics), then strips any `.ps1` sibling for this name
    (`door_install.remove_shadowing_ps1_sibling`) -- PowerShell ranks a
    same-directory `.ps1` above `.exe`, the same shadow `door_install.
    claim_bare_name` already defuses for the door's own bare name.
    `check_only` performs no removal (no mutation permitted in check-only
    mode, matching `install_named_forwarder`'s own contract).

    `source`, passed straight to `install_named_forwarder`, is the door
    path a per-run caller already installed once (C5 part b) -- `None`
    reaches `install_door` exactly as before.

    RETURNS None ON AN UNSTAMPED ENGINE ROOT OR A FAILED BUILD, never raises.
    The native image is ADDITIVE to the `.py`/`.cmd` pair this function's
    callers have already written, so a root that cannot supply a door (no
    stamp, or `install_named_forwarder`'s POSIX build failing -- C2,
    dispatch brief F-013) leaves the name on its existing Python path --
    correct, merely uncut-over. Raising instead (`install_named_forwarder`'s
    own refusal, or a `SystemExit` out of a compile failure) would abort the
    whole install over an addition that was never load-bearing. Unreachable
    while the door-eligible bucket was 12 names; at 382 it is every install run from an
    unstamped root, which is why the degrade is here rather than at the AC."""
    from coordinator_core.install import door_install
    from coordinator_core.warm.engine_root import is_engine_root

    # NO DOOR FOR AN ENTRYPOINT THAT REPLACES ITS OWN PROCESS. The warm leg
    # runs the named entrypoint's `main()` inside the warm server, so an
    # `os.execv` there overlays the SERVER -- see `door_install.
    # _EXEC_SHAPED_NAMES` for the full argument. Returning None here reaches
    # this function's own documented contract ("left on its existing Python
    # path -- correct, merely uncut-over"), which is the RIGHT end state for
    # this population and the opposite of `launcher_is_installable`-false
    # below: that branch means "no launcher at all", this one means "a
    # launcher, just never the native one". The stale image an earlier
    # install wrote is taken back for the same reason it is there: it
    # outranks nothing on POSIX, it IS the name's only file.
    if not door_install.name_gets_door_image(name):
        print(
            f"[install-substrate] {name}: no native door forwarder -- this "
            "entrypoint replaces its own process, which the warm leg cannot "
            "serve. Left on its Python forwarder.",
            file=sys.stderr,
        )
        if not check_only:
            door_install.remove_stale_named_forwarder(bin_dst, name)
        return None

    if not is_engine_root(engine_root):
        print(
            f"[install-substrate] {name}: no native door forwarder -- "
            f"{engine_root} carries no engine stamp. Left on its Python "
            f"forwarder; stamp the root to cut it over.",
            file=sys.stderr,
        )
        return None

    # A RENAMED name is carried, but the door dials `<name>.py`, so it gets no
    # native image: on POSIX the caller writes a Python forwarder naming the
    # published script. Windows cannot run an extensionless file by bare name.
    if door_install.renamed_script(engine_root, name) is not None:
        if not check_only:
            door_install.remove_stale_named_forwarder(bin_dst, name)
        return _NO_LAUNCHER_FOR_THIS_NAME if sys.platform == "win32" else None

    # NO LAUNCHER FOR A NAME THE ENGINE CANNOT SERVE (PM ruling 2026-08-29,
    # on `publish`: "we shouldn't need a publish.exe nor a publish.cmd").
    #
    # These are the repo-side tools -- the publisher chain that produces the
    # mirror (`publish`, `percolate-push`, `percolate-round`,
    # `coordinator-publish`) and agent-klabauter's own migrations. They are deliberately
    # not carried into the published engine, so `_resolve_entrypoint_script` has
    # nothing to resolve for them and neither leg of the door works: warm
    # raises a plain `ValueError` (-32603) which the door will not re-run,
    # and `door.c :: fall_through` spawns the same absent path. They are run
    # from their own checkout (`python coordinator/bin/publish.py`), which is
    # what the ruling settles -- they were never PATH tools, and installing a
    # launcher for them only ever produced one that fails.
    #
    # `engine_carries_entrypoint_script` is the oracle rather than a name
    # list because it is self-maintaining: it asks the root being installed
    # FROM, so a CLI that later joins or leaves the published payload, or
    # gets renamed by the substitution table, changes its own answer with no
    # roster to update. See that function for the two divergence mechanisms.
    #
    # THE REMOVAL IS THE POINT, NOT A SIDE EFFECT. Under ONE ENTRYPOINT PER
    # PLATFORM (`_write_agent_helper_forwarders`) the image is the only
    # launcher a name gets, so skipping the write leaves the name off PATH
    # entirely -- which is the intended end state here, and why the stale
    # image an earlier install wrote is taken back rather than left to keep
    # failing. An earlier revision of this branch did the same thing for the
    # wrong stated reason ("left on its Python forwarder" -- there is no
    # Python forwarder), and the wrong reason is what made it look like a
    # regression when 14 names left PATH.
    if not door_install.launcher_is_installable(engine_root, name):
        print(
            f"[install-substrate] {name}: no launcher installed -- "
            f"{engine_root} carries no coordinator/bin/{name}.py. This is a "
            f"repo-side tool (not carried into the published engine); run it from its own "
            f"checkout as `python coordinator/bin/{name}.py`.",
            file=sys.stderr,
        )
        if not check_only:
            door_install.remove_stale_named_forwarder(bin_dst, name)
        # NOT `None`: that is the doorless-fallback signal, and taking it
        # here made the caller write the very forwarder the removal above
        # just took back. See `_NoLauncherForThisName`.
        return _NO_LAUNCHER_FOR_THIS_NAME

    # A FAILED BUILD DEGRADES, IT DOES NOT ABORT (C2, dispatch brief F-013,
    # part b). `install_named_forwarder` -> `install_door` -> (POSIX)
    # `door_install_posix_build.build_or_advise` raises `door_install.
    # DoorInstallError` on a missing toolchain and lets a genuine compile
    # failure's `SystemExit` (`build_posix.build` / `build.py :: _compile`)
    # propagate unchanged. Neither is a per-name reason to abandon this name:
    # returning `None` here reaches this function's own contract exactly
    # like the `is_engine_root`-false branch above -- the caller falls
    # through to writing the ordinary Python forwarder pair for `name`,
    # "left on its existing Python path -- correct, merely uncut-over," the
    # promise this docstring already made for the unstamped-root case.
    try:
        dest = door_install.install_named_forwarder(
            bin_dst, engine_root, name, check_only=check_only, source=source
        )
    except door_install.DoorRouteDeclined:
        # `install_door` already said why; the name stays on its Python pair.
        return None
    except (door_install.DoorInstallError, SystemExit) as exc:
        # check_only=True
        # raises DoorInstallError as its own normal "not yet cut over"
        # signal (door_install.py :: install_named_forwarder short-circuits
        # before any build is attempted); that is not a build failure and
        # must not be printed as one, or a check-only audit misreports every
        # not-yet-cut-over name as a toolchain/compile failure.
        if check_only:
            print(
                f"[install-substrate] {name}: not yet cut over to its native "
                f"door forwarder ({exc}).",
                file=sys.stderr,
            )
        else:
            print(
                f"[install-substrate] {name}: no native door forwarder -- "
                f"door build failed ({exc}). Left on its Python forwarder; "
                "fix the toolchain/build and re-run to cut it over.",
                file=sys.stderr,
            )
            door_install.record_install_door_degrade(name, exc)
        return None
    if not check_only:
        door_install.remove_shadowing_ps1_sibling(bin_dst, name)
    return dest


# RAW-CMDLINE-PRESERVATION TARGETS -- mirrored from, not imported from,
# ``coordinator/bin/gen-launcher-shim.py``'s ``_RAW_CMDLINE_ENTRYPOINTS``
# (state/bug-backlog/2026-08-08-cmd-exe-shim-eats-the-caret-in-a-git-rev-
# 6679bf76eb8a.yaml). That set is keyed by generator-source-tree-relative
# POSIX path (``coordinator/bin/<file>.py``); this module is keyed by the
# on-disk TARGET filename `_derive_agent_helper_target_map` already resolves
# per forwarder (the same string gen-launcher-shim.py's path ends in), so the
# two are compared by that shared suffix, not by importing one set into the
# other's module. This module already declines to import gen-launcher-shim.py
# for the same reason on the .ps1 leg -- see `_write_agent_ps1_forwarder`'s
# docstring: that function emits its own body with its own marker rather than
# calling the generator's `render_ps1`, because the generator's source-side
# output carries no substrate marker at all and would make every installed
# launcher permanently unsweepable. A hyphenated-filename module also has no
# ordinary `import` form -- only `importlib.util.spec_from_file_location`
# against a path this module has no other reason to resolve -- which is
# extra coupling for one shared constant. Widen only for a NAMED,
# verified-live defect (as below) -- never speculatively.
#
# `scoped-git-commit` and `cross-repo-memo` added per
# cross-repo/inbox/2026-08-07-coordinator-content-repo-em-cmd-forwarder-drops-everything-
# after-a-newline.md: both take multi-line arguments as a matter of course
# (commit messages, memo bodies) and both are extensionless on-disk CLIs
# (no `.py` suffix -- see `_derive_agent_helper_target_map`'s stem-dedup
# rule), so their TARGET string in this module's keying convention is the
# bare name, not a `.py`-suffixed one. `gen-launcher-shim.py`'s own mirror
# set (`_RAW_CMDLINE_ENTRYPOINTS`) has since been brought into line with
# this one -- the two sets are kept in sync by convention (mirrored, not
# imported, per this module's own docstring above), with
# `test_bin_launcher_parity.py::test_raw_cmdline_entrypoints_matches_substrate_targets`
# as the drift guard. Extend BOTH sets together, or that test goes red.
#
# 2026-08-28: `scoped-git-commit` REMOVED from both sets. DR-344 killed the
# CLI and 47c78a3a5 deleted the file; the two registrations and four tests
# naming it were left behind. A set entry naming a non-existent target opts
# nothing in -- `_agent_cmd_raw_cmdline_block` is only ever reached through
# `_derive_agent_helper_target_map`, which no longer resolves the name -- so
# the residue was inert in production and surfaced only as a red suite. The
# "shrink both sets together in a chunk that owns gen-launcher-shim.py"
# follow-up recorded below is DISCHARGED by that same change; the sentence
# is kept because it is the reason the deferral existed, not a live one.
#
# CORRECTED (docs/plans/2026-08-15-the-caret-fix-went-to-the-caller-that-never-broke.md):
# the capture this set opts a target into is NOT a fix for the caret loss, and the
# 2026-08-10 fix (docs/plans/2026-08-10-caret-fix-on-the-wrong-launcher.md) plus its guard
# suite validated only the one caller that was never broken. cmd.exe strips the caret while
# parsing its OWN `/c` string; whether `%CMDCMDLINE%` still holds the unstripped text
# depends on how the SPAWNING process quoted that string, and survives only when the entire
# post-`/c` string is wrapped in one outer quote pair (first and last character both `"`).
# PowerShell emits that shape; git-bash/MSYS and `subprocess.run([...])` list-form do not,
# so on those rungs the capture records text the caret is already gone from — it preserves
# what `%CMDCMDLINE%` still holds, not what the caller originally typed. See
# `coordinator/bin/lib/raw_cmdline_recovery.py`, whose classifier is the piece responsible
# for detecting an unsound capture rather than trusting it. Originating incidents:
# state/bug-backlog/2026-08-08-cmd-exe-shim-eats-the-caret-in-a-git-rev-6679bf76eb8a.yaml
# (coordinator-content-repo tree) and docs/decisions/DR-303-windows-spawn-economics-is-a-fix-not-a-desig.md
# § Residual uncertainty ("Caret recovery ... reasoned from code on macOS").
# 2026-08-19: `freeze-review-diff.py`, `parallel-review-gate-decision.py`,
# `parallel-review-orthogonality-guard.py`, and `wsc-coverage-gate-runner.py`
# added -- same caret-eating exposure as the three above (each takes an
# arbitrary git rev/range directly from an agent's typed CLI invocation, and
# `^` is reachable via the `sha^..sha` predecessor-range shape). See
# `gen-launcher-shim.py::_RAW_CMDLINE_ENTRYPOINTS`'s own comment for the
# full survey and what was deliberately left out. Extend BOTH sets together
# -- `test_bin_launcher_parity.py::test_raw_cmdline_entrypoints_matches_
# substrate_targets` is the drift guard.

# DISPATCH-ROOT LAUNCHER CACHE (C15, docs/plans/2026-08-21-the-cli-bootstrap-
# tax-dies-at-the-interpreter-floor.md). MIRRORED, NOT IMPORTED, against
# `coordinator/bin/gen-launcher-shim.py`'s `dispatch_root_cache_path` /
# `_engine_stamp_bytes` -- same reasoning as `_RAW_CMDLINE_TARGETS` above:
# that module is hyphenated-filename with no ordinary `import` form, and this
# module already declines to import it (see this file's own docstring on the
# `.ps1` leg). This module is the one write site (install time, where the
# gate-resolved root is already on hand from `coordinator_engine_root_with_class()`
# a few lines above its call site below) -- `gen-launcher-shim.py` owns the
# read side (`read_dispatch_root_cache`), since it is the shared surface a
# future Python-side consumer reaches for. Keep the on-disk shape (dict keys,
# composite key derivation) identical by hand if either side changes; there
# is no drift guard test for this pair yet the way
# `test_raw_cmdline_entrypoints_matches_substrate_targets` guards the set
# above -- see `coordinator/bin/tests/test_gen_launcher_shim_dispatch_bake.py`
# for the read/write round-trip this module's write must stay compatible with.
_DISPATCH_ROOT_CACHE_DIRNAME = "coordinator"
_DISPATCH_ROOT_CACHE_FILENAME = "dispatch-root-cache.json"
_ENGINE_STAMP_RELATIVE_PARTS = ("coordinator_core", "_engine_stamp")


def _dispatch_root_cache_path() -> Optional[Path]:
    """Mirror of `gen-launcher-shim.py::dispatch_root_cache_path` -- `None`
    when `LOCALAPPDATA` is unset (non-Windows / a stripped environment)."""
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        return None
    return Path(local) / _DISPATCH_ROOT_CACHE_DIRNAME / _DISPATCH_ROOT_CACHE_FILENAME


def _dispatch_engine_stamp_bytes(engine_root: Path) -> bytes:
    """Mirror of `gen-launcher-shim.py::_engine_stamp_bytes` -- `b""` when
    the stamp is absent/unreadable (a normal, unstamped-tree state, never an
    error)."""
    stamp_path = engine_root.joinpath(*_ENGINE_STAMP_RELATIVE_PARTS)
    try:
        return stamp_path.read_bytes()
    except OSError:
        return b""


def _write_dispatch_root_bake(
    engine_root: Path, root: str, resolution_class: str, check_only: bool = False
) -> None:
    """Persist the gate-resolved `(root, resolution_class)` this install run
    already resolved, keyed on the engine build stamp PLUS
    `_registry_mtime_pair`'s float triple (AC17) -- a stamp alone misses a
    `machine-local set repos.*` redirect that changes which engine executes
    WITHOUT touching any stamp (HARD CONSTRAINT 2). Best-effort: any failure
    to write is swallowed and install proceeds exactly as it did before this
    mechanism existed -- this is a fast-path accelerator for a later Python
    reader, never a required write. Writes NOTHING into any tracked
    `.cmd`/`.ps1` body; only this self-healing, never-synced `%LOCALAPPDATA%`
    file carries the value (see this row's own plan body).

    Under `check_only` nothing is created, written or replaced: the would-write
    path and root are reported on stdout instead."""
    path = _dispatch_root_cache_path()
    if path is None:
        return
    if check_only:
        print(
            f"install-substrate: check-only: would write dispatch-root bake {path} "
            f"(root={root}, resolution_class={resolution_class})"
        )
        return
    ml_dir = machine_local_dir()
    payload = {
        "stamp": _dispatch_engine_stamp_bytes(engine_root).hex(),
        "registry_mtime": list(_registry_mtime_pair(ml_dir)),
        "root": root,
        "resolution_class": resolution_class,
    }
    tmp_path: Optional[Path] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.parent / f".{_DISPATCH_ROOT_CACHE_FILENAME}.{os.getpid()}.tmp"
        tmp_path.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


# C5 NOTE (docs/plans/2026-08-26-every-forwarder-that-can-reach-the-door-
# does.md): "cross-repo-memo.py" and "merge-assemble.py" below are also
# door-eligible (C2's census) and now get an additive native `.exe`-direct
# forwarder that wins bare-name resolution ahead of their `.cmd` on both
# hosts (PATHEXT ranking) -- their raw-cmdline workaround below is
# therefore unreachable dead weight for those two names once cut over, the
# same "harmless, not a hazard" shape `door_install.py`'s own docstring
# argues for a shadowed `.cmd`. DELIBERATELY left in this set rather than
# removed: this set is guarded 1:1 against `gen-launcher-shim.py ::
# _RAW_CMDLINE_ENTRYPOINTS` by `test_bin_launcher_parity.py ::
# test_raw_cmdline_entrypoints_matches_substrate_targets`, and
# `gen-launcher-shim.py` is outside this chunk's `writes:` scope --
# removing only this side would desynchronise the guarded pair rather than
# retire it. Follow-up: shrink both sets together in a chunk that owns
# `coordinator/bin/gen-launcher-shim.py`.
# Membership rule: stated in full beside the mirrored set
# (`gen-launcher-shim.py::_RAW_CMDLINE_ENTRYPOINTS`), not restated here, so
# the two cannot drift in their REASONS the way they drifted in their members.
# 2026-08-31: `coordinator-write-review-trail.py` dropped from BOTH sets --
# `review_trail.write` was gravestoned K-060 and the file is gone. See the
# other set's comment for why the pair-equality guard could not catch it.
_RAW_CMDLINE_TARGETS = frozenset(
    {
        "cross-repo-memo.py",
        "freeze-review-diff.py",
        "parallel-review-gate-decision.py",
        "parallel-review-orthogonality-guard.py",
        "wsc-coverage-gate-runner.py",
        "backlog-grind-assemble.py",
        "baton-assemble.py",
        "consolidate-assemble.py",
        "merge-assemble.py",
        "pickup-assemble.py",
        "workday-complete-assemble.py",
        "workstream-complete-assemble.py",
    }
)


def _agent_cmd_raw_cmdline_block(target: str) -> str:
    """The `_LAUNCHER_RAW_CMDLINE_FILE` capture block, or the empty string
    when `target` is not in `_RAW_CMDLINE_TARGETS`.

    Empty-by-default for the same reason as every other optional block this
    generator emits: every forwarder for a target NOT named in
    `_RAW_CMDLINE_TARGETS` must render byte-identical to before this
    mechanism existed (AC1).

    Mirrors `gen-launcher-shim.py::_cmd_raw_cmdline_block` line for line --
    see that function's docstring for the full rationale, including the
    2026-08-14 collision fix (this block MUST change together with that
    one; the two sets are kept in sync by convention per this module's
    `_RAW_CMDLINE_TARGETS` docstring above, and so is this block's body).

    CORRECTED: emitting this block does not make the resulting `%CMDCMDLINE%`
    capture trustworthy. It is caller-conditional per this module's
    `_RAW_CMDLINE_TARGETS` docstring above -- sound only when the spawning
    process outer-quoted the entire post-`/c` string (PowerShell); on
    git-bash/MSYS and `subprocess.run([...])` list-form the capture records
    text the caret is already gone from. The consumer
    (`coordinator/bin/lib/raw_cmdline_recovery.py`) is responsible for
    classifying the spawn shape and refusing rather than trusting it.

    `echo %CMDCMDLINE%` redirected to a file, not
    `set "_X=%CMDCMDLINE%"`: cmd.exe's `set` re-strips any literal `^` from
    its own right-hand-side expansion during ITS OWN population -- the same
    caret-eating defect this mechanism exists to work around, striking a
    SECOND, independent time if `set` were used for the capture itself. The
    env var therefore names a FILE PATH (itself caret-free, so an ordinary
    `set` is safe for the var itself), never the raw text directly. Do not
    simplify this back to `set "_LAUNCHER_RAW_CMDLINE_FILE=%CMDCMDLINE%"`.

    The file lives inside a freshly `mkdir`-ed, retry-until-unique directory
    rather than at a bare `%RANDOM%%RANDOM%.tmp` path: `%RANDOM%` is seeded
    once per `cmd.exe` process at one-second resolution, so two launcher
    invocations starting in the same second draw the IDENTICAL sequence and
    collide on the identical path -- routine, not a corner case, at this
    machine's 50-70 concurrent-session norm. `mkdir` is atomic
    (`CreateDirectory` either creates or fails outright, no separate
    exists-check race window), so the retry loop below is genuinely
    collision-free, unlike a check-then-write pattern.

    Mirrors gen-launcher-shim.py::
    _cmd_raw_cmdline_block's own fix for the same finding: the retry above
    was originally an unbounded `goto`, which spins forever (stderr
    swallowed by `2>nul`) under a full/read-only/ACL-denied `%TEMP%`,
    hanging the forwarder BEFORE Python ever starts. Bounded to three
    unrolled attempts behind distinct labels; on all three failing, control
    falls through to `:_coordinator_raw_cmdline_giveup` WITHOUT setting
    `_LAUNCHER_RAW_CMDLINE_FILE` -- `recover_windows_argv` already treats a
    missing env var as a no-op fallback to `argv`, so this degrades to
    best-effort like every other failure mode of this mechanism, never a
    hang. MUST change together with the mirrored function above -- see this
    module's own `_RAW_CMDLINE_TARGETS` docstring.
    """
    if target not in _RAW_CMDLINE_TARGETS:
        return ""
    return (
        ":_coordinator_raw_cmdline_attempt1\n"
        'set "_LAUNCHER_RAW_CMDLINE_DIR=%TEMP%\\_coordinator_launcher_%RANDOM%%RANDOM%%RANDOM%"\n'
        '2>nul mkdir "%_LAUNCHER_RAW_CMDLINE_DIR%"\n'
        "if not errorlevel 1 goto :_coordinator_raw_cmdline_captured\n"
        ":_coordinator_raw_cmdline_attempt2\n"
        'set "_LAUNCHER_RAW_CMDLINE_DIR=%TEMP%\\_coordinator_launcher_%RANDOM%%RANDOM%%RANDOM%"\n'
        '2>nul mkdir "%_LAUNCHER_RAW_CMDLINE_DIR%"\n'
        "if not errorlevel 1 goto :_coordinator_raw_cmdline_captured\n"
        ":_coordinator_raw_cmdline_attempt3\n"
        'set "_LAUNCHER_RAW_CMDLINE_DIR=%TEMP%\\_coordinator_launcher_%RANDOM%%RANDOM%%RANDOM%"\n'
        '2>nul mkdir "%_LAUNCHER_RAW_CMDLINE_DIR%"\n'
        "if errorlevel 1 goto :_coordinator_raw_cmdline_giveup\n"
        ":_coordinator_raw_cmdline_captured\n"
        'set "_LAUNCHER_RAW_CMDLINE_FILE=%_LAUNCHER_RAW_CMDLINE_DIR%\\cmdline.tmp"\n'
        'echo %CMDCMDLINE%>"%_LAUNCHER_RAW_CMDLINE_FILE%"\n'
        ":_coordinator_raw_cmdline_giveup\n"
    )


_ENV_SHEBANG = "#!/usr/bin/env python3"


def _forwarder_shebang() -> str:
    """Shebang line a forwarder rendered by this interpreter carries: the
    running interpreter's absolute path when it is 3.11+ and the path is
    shebang-safe, else the env form. A shebang cannot carry whitespace, so a
    spaced interpreter path keeps the env form. Self-heal also renders this
    from foreign interpreters; its stale rule tolerates their pinned shebangs."""
    if sys.version_info < (3, 11):
        return _ENV_SHEBANG
    exe = str(Path(sys.executable).resolve())
    if not exe or any(ch.isspace() for ch in exe):
        return _ENV_SHEBANG
    return f"#!{exe}"


def _agent_forwarder_content(name: str, target: str, resolver_module: str = _AGENT_RESOLVER_MODULE) -> str:
    """The exact bytes `_write_agent_forwarder` installs for `name`."""
    return f"""{_forwarder_shebang()}
# coordinator-claude bin forwarder for {name} — resolves agent-klabauter's
# `coordinator/bin/` directory via the co-located `{resolver_module}.py`
# shim (the ratified resolve-agent-klabauter-bin contract, coordinator-content-repo
# coordinator/snippets/resolve-agent-klabauter-bin.md) and execs `{target}` there.
# Regenerated verbatim on every install run — do not hand-edit.
# Spec backlink: cross-repo/inbox/2026-07-22-claude-central-em-forwarder-template-still-execs-dead-doe-bin.md
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
if not (Path(__file__).resolve().parent / "{resolver_module}.py").is_file():
    sys.stderr.write("coordinator engine not installed: run /coordinator:install\\n")
    sys.exit(127)
from {resolver_module} import exec_cli  # noqa: E402

exec_cli("{target}")
"""


def _write_agent_forwarder(
    name: str,
    dst: Path,
    check_only: bool,
    *,
    target: str,
    resolver_module: str = _AGENT_RESOLVER_MODULE,
) -> None:
    """Naked-Python forwarder that resolves and execs the agent-klabauter-resident
    CLI at ``<agent-klabauter-live-root>/coordinator/bin/<target>``, per the ratified
    resolve-agent-klabauter-bin contract (coordinator-content-repo
    ``coordinator/snippets/resolve-agent-klabauter-bin.md``, DoE commit ``ad7fb0d1``).

    ``target`` — the real on-disk filename inside ``coordinator/bin/`` this
    forwarder execs — is REQUIRED and keyword-only, sourced from
    ``_derive_agent_helper_target_map``'s installed-name -> on-disk-filename
    scan. It is deliberately not defaultable: the only available default
    would be re-deriving the target from the installed name alone (e.g.
    ``name`` verbatim), which is correct ONLY when the installed name already
    IS the on-disk filename verbatim (true for every extensionless CLI) and
    is exactly the fail-open re-derivation this signature exists to make
    unrepresentable. Re-deriving the target from the installed name alone
    silently produced the nonexistent extensionless path for every
    ``.py``-suffixed CLI — the entire /workstream-complete + /handoff
    ceremony spine (``wsc-session-disposition.py``,
    ``review-brightline-gate.py``, etc.) rc=127'd on a fresh install because
    of exactly this. See
    cross-repo/inbox/2026-07-23-claude-central-em-agent-klabauter-pickup-assemble-heads-up.md
    § 0.

    The full resolution ladder used to be inlined verbatim into THIS body
    (~50 lines duplicated per forwarder) — with the forwarder SET now
    derived from a coordinator/bin/ directory listing rather than a
    hand-maintained ~10-entry tuple (see ``_derive_agent_helper_names``),
    that duplication would scale to one near-identical copy per entry in
    ``_derive_agent_helper_target_map``'s live ``coordinator/bin/`` scan —
    call it for the current count rather than trusting a frozen figure here.
    The ladder
    is extracted ONCE into ``_resolve_agent_klabauter.py`` (installed alongside every
    forwarder in the same shim dir — see ``rm_family`` in
    ``_install_bin_resolvers``); this body is now the ~6-line import/call
    shim the extraction leaves behind, matching the ``claude-home``/
    ``_claude_home.py`` co-located-impl precedent already used elsewhere in
    this install chain.

    ``b644d5a9`` (DoE, 2026-07-22) relocated coordinator-content-repo's entire executable
    surface into agent-klabauter's own ``coordinator/bin/`` — the forwarder
    this replaces still exec'd the now-empty DoE-side ``coordinator/bin/``
    and every one of the 7 agent-helper CLIs was rc=126 in the field
    (claude-central-em memo,
    cross-repo/inbox/2026-07-22-claude-central-em-forwarder-template-still-execs-dead-doe-bin.md).

    See ``_resolve_agent_klabauter.py``'s own module docstring for the full ladder
    contract (registry-key-then-sentinel resolution rungs, `coordinator/bin`
    composition, `..`-traversal guard, on-disk existence checks, executable
    sentinel probe, distinct fail-loud messages) and for why the old
    content-root-pointer/`CLAUDE_PLUGIN_ROOT` trust-prefix dance (`_cc_trusted` et
    al.) is deliberately NOT carried forward.

    NO `#!/bin/sh` polyglot trampoline line -- retired by the 2026-07-21 PM
    ruling (``coordinator/bin/tests/test_no_bin_polyglot_invariant.py``,
    ``test_no_bin_docstring_command_substitution.py``). The generated body's
    ``#``-comment header carries no module docstring today, but that is
    incidental to THIS template, not the gated invariant: the actual rule
    (re-scoped 2026-07-28) is narrower than "no docstring" -- a module
    docstring is fine as long as it carries no command-substitution span
    (a backtick pair or ``$(...)``), since module/file-top purpose
    docstrings are otherwise required at this structural boundary
    (CLAUDE.md Implementation Standards). Two independent reasons the
    trampoline itself stays retired, not one: (a) bash reads a triple-quoted
    docstring as live shell text on a mistaken `bash <file>` invocation and
    executes any backtick/``$(...)`` span inside it, which can hang forever
    if the span resolves to a stdin-blocking command -- a `#` comment is
    inert either way; (b) the trampoline's sh-shim re-exec costs
    ~326ms/invocation on Windows versus a direct python3 invocation (1306ms
    via the shim vs 980ms direct, byte-identical output -- measured by
    ``coordinator/bin/check-sh-suffix-polyglot.py``'s docstring,
    source-of-record ``state/audits/2026-07-20-sh-suffixed-python-
    trampolines.md`` in the coordinator-content-repo clone, not this repo -- the path is
    qualified deliberately, and its absence here is not evidence it is
    missing), paid unconditionally on EVERY call regardless of whether
    hazard (a) is ever triggered. This function's template is installed once
    per forwarder in the set ``_derive_agent_helper_target_map`` derives from
    the live ``coordinator/bin/`` directory listing (351 at the time this was
    last measured against the live tree -- call the derivation for the
    current count, not this prose), so that tax is not one file's
    cost -- it is one cold-`bash.exe`-avoidance win per forwarder per
    install, on Windows, which CLAUDE.md treats as the primary platform."""
    content = _agent_forwarder_content(name, target, resolver_module)
    if check_only:
        if dst.exists() and dst.read_text(encoding="utf-8") == content:
            print(f"[install-substrate] check: {dst.name} up to date -> {dst} (no-op)")
            return
        status = "stale" if dst.exists() else "absent"
        raise SubstrateFatalError(
            f"install-substrate: check failed: {dst.name} is {status} at {dst} "
            f"(would write forwarder)"
        )
    # Replace the directory entry, never write through it: a door cutover
    # hardlinks one image to hundreds of these names, so an in-place write here
    # lands on the shared inode and turns every slot into this one forwarder.
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    tmp.chmod(tmp.stat().st_mode | 0o111)
    os.replace(tmp, dst)


# GRAVESTONE -- `_write_agent_cmd_forwarder` (deleted 2026-08-29, PM ruling:
# one native entrypoint per platform, and that entrypoint is the door).
#
# It generated the installed Windows `.cmd` half of every agent-helper
# forwarder: a cmd.exe shim that resolved a Python interpreter and re-execed
# the co-located Unix half. Measured on the reference box, same op and
# byte-identical response through both routes: 113ms via the `.cmd`, 16.5ms
# via the native door. `cmd.exe /c rem` alone is 11.4ms and a bare
# `python.exe -c pass` is 34.4ms -- ~46ms of ceremony per call, across ~400
# names, on a box running 50-70 concurrent sessions (CLAUDE.md Load norm).
#
# THE `.cmd` NEVER SOLVED A PROBLEM THE `.exe` DOES NOT. PATHEXT ranks .EXE
# ahead of .CMD, so the door image wins bare-name resolution outright; the
# trampoline was not filling a resolution gap. What actually kept it alive
# was the allowlist refusal in `ops/invoke_from_argv.py` arriving as a
# blanket -32603, which `door_core.c :: is_provably_undispatched` cannot
# classify as safe to re-run -- so a non-allowlisted name could not use the
# door at all and had to keep an interpreter trampoline.
# `ipc.ENTRYPOINT_NOT_WARM_LOADABLE_ERROR` (-32007) removed that constraint;
# see its docstring. The requirement this code served -- a bare name typed
# on Windows reaches this CLI -- is discharged by the door image alone.
#
# `.cmd` NAMING SURVIVES ON THE REMOVAL SIDE ONLY: `_agent_cmd_dest_name`,
# `_AGENT_CMD_FORWARDER_MARKER` and `_resolve_agent_cmd_dest_collisions` are
# still read by `uninstall_legs.py` and `_sweep_orphaned_agent_helpers` to
# FIND and delete stale files left by prior installs. Nothing writes one.
# Do not reintroduce a writer to round out those helpers.


# GRAVESTONE -- `_agent_ps1_dest_name` and `_write_agent_ps1_forwarder`
# (deleted 2026-08-29, docs/plans/2026-08-26-every-forwarder-that-can-reach-
# the-door-does.md C12; DR-365 condemns both managed launcher classes).
#
# `_write_agent_ps1_forwarder` generated the installed Windows `.ps1` half
# of the second managed launcher class (the ps1-launcher-class plan). Per
# DR-365 every `coordinator/bin` name gets the one native door image now
# (see `_write_agent_helper_forwarders`); a `.ps1` trampoline serves nothing
# the door does not, and PowerShell ranks a same-directory `.ps1` ABOVE
# `.exe`, so a leftover `.ps1` would silently SHADOW the door cutover on
# PowerShell specifically -- one more reason it had to go, not merely one
# it could.
#
# `_AGENT_PS1_FORWARDER_MARKER` (module-level constant, above) SURVIVES on
# the removal side only -- `_sweep_orphaned_agent_helpers` still reads it to
# find and delete `.ps1` orphans a prior install run left behind. Nothing
# writes one. Do not reintroduce a writer to round out that helper.


# Names already installed by ml_family/ch_family and platform-localize
# install lines (sourced from coordinator-content-repo's
# templates/bin or agent-klabauter's coordinator/lib/claude-home, NOT from
# coordinator/bin/) — these run BEFORE the derived agent-helper forwarder
# loop in _install_bin_resolvers, so a same-named entry surviving into the
# derived set would silently overwrite the real, already-correct install
# with a resolve-agent-klabauter-bin forwarder stub. Some of these names ALSO exist
# as unrelated files inside coordinator/bin/ (e.g. a `claude-home` and a
# `machine-local` entry both live there) — exclude them unconditionally
# rather than relying on the directory scan to never collide.
#
# ``claude-author`` joins them on WINDOWS ONLY, and for a different reason: it is
# the one entry here that launches an INTERACTIVE TUI. On Windows the generic
# forwarder emitted by this loop reaches ``claude.exe`` three hops deep
# (cmd.exe -> python.exe -> python.exe -> claude.exe), and that nesting corrupts
# the console input mode — xterm focus-report sequences (ESC[I / ESC[O, DECSET
# 1004) stop being consumed and leak into input as literal ``[I``/``[O``,
# keystrokes misroute, and the host shell's prompt is left corrupted after exit.
# The interactive process must be a DIRECT child of the invoking shell.
# coordinator-content-repo's ``gen-claude-author-launcher.py`` renders a purpose-built
# ``claude-author.{cmd,ps1}`` pair into ``~/.local/bin`` that keeps the launch
# shallow, but settings-home bin is PATH-prepended ahead of ``~/.local/bin``, so
# the generic forwarder SHADOWED it and won every bare ``claude-author``
# invocation. The reservation keeps the GENERIC forwarder off this name;
# ``_write_claude_author_windows_forms`` owns the bare and ``.cmd`` forms, and the
# orphan prune below removes the shadow left by earlier runs.
#
# The guard is ``os.name`` because that purpose-built launcher is Windows-only —
# ``gen-claude-author-launcher.py`` exits 0 without writing on macOS/Linux. On
# POSIX this forwarder IS the ``claude-author`` CLI and must keep being installed;
# excluding it unconditionally would remove the command entirely there. POSIX
# also has no equivalent defect: its shim reaches the Python wrapper, which
# ``os.execv``s claude in place — a genuine process replacement, adding no
# intermediate process at all.
#
# ``claude-home`` is reserved on EVERY platform: `ch_family` owns
# `<settings-home>/bin/claude-home` permanently (both the POSIX leg and the
# Windows git-bash leg) and the door owns `claude-home.exe` on Windows only,
# written by `_write_static_family_door_only_images` for every reserved name a
# static family serves (a door-only `.exe`, not an un-reservation; the `.cmd`
# and shim stay). No cutover of either leg has shipped. See DR-365's
# 2026-08-30 note for the full history (an attempted cutover was backed out
# the same day) — do not re-derive it here.
#
# trap: re-reserving ``coordinator-settings-home`` reinstalls DoE's template,
# which hardcodes the legacy home; agent-klabauter's ``coordinator/bin`` entry owns it.
_AGENT_HELPER_RESERVED_NAMES = frozenset(
    {
        "machine-local",
        "resolve-coordinator-clone",
        "platform-localize",
    }
    | ({"claude-author"} if os.name == "nt" else set())
    | {"claude-home"}
)

# BYTE-COPIED BIN MEMBERS -- installed name -> agent-klabauter-live-root-relative source
# path components, for the entries whose installed body is the SOURCE FILE'S
# OWN BYTES rather than a body `_write_agent_forwarder` generates.
#
# One entry today, ``claude-author``, and its delivery is not this module's:
# `maximalist.py`'s Step 3.5b (`_install_claude_author_wrapper`) points
# ``~/.local/bin/claude-author`` at ``<settings-home>/bin/claude-author`` as a POSIX
# symlink, and `coordinator_core.ops.install_claude_author_wrapper` (run by
# DoE's install chain, Step 3.5b, via the `install-claude-author-wrapper`
# forwarder, AFTER the forwarder loop here) `shutil.copyfile`s the wrapper source onto that path -- through the
# symlink, onto the settings-home file. Step 3.5b owns the POSIX body: the
# forwarder loop only seeds a name in this map when absent, never overwrites. The
# wrapper carries its own shebang precisely because of this delivery shape
# (`coordinator/bin/claude-author.py`'s file header; guard
# `install/tests/test_installed_posix_targets_have_shebang.py`).
#
# Declared here, as data, so a verifier can ask which installed names are
# byte copies without a hand-list of its own -- `settings_home_report.
# _byte_copied_body_matches_source` is that reader, and `maximalist`'s Step
# 3.5b derives its own ``wrapper_src`` via `_shared.claude_author_wrapper_source`
# (published build first, this row's path as the fallback). A new byte-copied
# member adds a row here for the verifier; the installer's source derivation is
# claude-author-specific.
BYTE_COPIED_BIN_SOURCES: "dict[str, tuple[str, ...]]" = {
    "claude-author": ("coordinator", "bin", "claude-author.py"),
}

#: The Windows forms of ``claude-author`` this module writes; the static-family check
#: requires exactly these (``resolver_family.required_forms_for``).
CLAUDE_AUTHOR_WINDOWS_FORMS: "tuple[str, ...]" = ("", ".cmd")

_CLAUDE_AUTHOR_CMD_TEMPLATE = "claude-author-launcher.cmd.tmpl"


def _write_claude_author_windows_forms(
    bin_dst: Path,
    agent_klabauter_root: Path,
    engine_root: Optional[Path],
    check_only: bool,
) -> "list[str]":
    """Write ``claude-author`` in every ``CLAUDE_AUTHOR_WINDOWS_FORMS`` form under
    ``bin_dst`` (Windows only); return the paths written, or that would be written
    when ``check_only``.

    Per-form body contract; each form keeps ``claude.exe`` a DIRECT child of the
    invoking shell (docs/reference/interactive-launch-chain.md § 1):

    - bare: byte copy of ``_shared.claude_author_wrapper_source(agent_klabauter_root)``
      (``BYTE_COPIED_BIN_SOURCES["claude-author"]``).
    - ``.cmd``: ``gen_claude_author_launcher.render_launcher_bytes`` of
      ``$CLAUDE_PLUGIN_ROOT/templates/bin/claude-author-launcher.cmd.tmpl``; an
      unresolvable template prints one line and leaves the ``.cmd`` to the
      static-family check.
    - ``.exe``: not written (APM ruling 2026-12-10). Windows has no exec, so an
      image would leave a process between the shell and ``claude.exe``.

    ``engine_root`` is unused: the bodies derive from ``agent_klabauter_root`` and the plugin root.
    """
    del engine_root
    from coordinator_core.install._shared import claude_author_wrapper_source
    from coordinator_core.ops.gen_claude_author_launcher import render_launcher_bytes

    bodies: "dict[str, bytes]" = {}
    wrapper_src = claude_author_wrapper_source(agent_klabauter_root)
    if wrapper_src.is_file():
        bodies[""] = wrapper_src.read_bytes()
    else:
        print(f"[claude-author] wrapper source not found: {wrapper_src}", file=sys.stderr)
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    cmd_tmpl = Path(plugin_root) / "templates" / "bin" / _CLAUDE_AUTHOR_CMD_TEMPLATE
    if plugin_root and cmd_tmpl.is_file():
        bodies[".cmd"] = render_launcher_bytes(str(cmd_tmpl))
    else:
        print(f"[claude-author] .cmd template not found: {cmd_tmpl}")

    written: "list[str]" = []
    for form in CLAUDE_AUTHOR_WINDOWS_FORMS:
        if form not in bodies:
            continue
        dst = bin_dst / f"claude-author{form}"
        if check_only:
            print(f"[install-substrate] would: write {dst}")
        else:
            atomic_write_bytes(dst, bodies[form])
        written.append(str(dst))
    return written


def _is_pytest_infrastructure(filename: str) -> bool:
    """True for a pytest collection artifact living in ``coordinator/bin/`` —
    a ``test_*.py`` module or ``conftest.py`` — which is a test file, never a
    CLI, and must never derive an installed forwarder.

    Why this is separate from the existing ``.test.py`` exclusion: that rule
    covers the ``<cli>.test.py`` companion-file convention (a test named
    AFTER its subject). This covers pytest's OWN ``test_*.py`` /
    ``conftest.py`` discovery convention, which arrived in this directory
    later — ``coordinator/bin/`` was wired into ``testpaths`` on 2026-07-25
    (CLAUDE.md § Build & Test) and now holds ~42 ``test_*.py`` modules plus a
    tree-wide ``conftest.py``. Nothing taught the forwarder derivation about
    that, so every one of them shipped as a bareword PATH entry: an operator
    (or an agent) typing ``test_sweep_boot`` got a forwarder that exec'd a
    pytest module directly, and ``conftest`` — a name with no ``main()`` at
    all — became an installed CLI. They also drowned the
    ``plugin_health.forwarder_drift`` probe, whose whole job is naming the
    handful of genuinely-missing CLIs.

    Negative-spec: this is a FILENAME-convention predicate, not a
    "does it look like a test" heuristic. A real CLI whose name legitimately
    begins with ``test-`` (hyphen, the CLI convention here) is untouched —
    only the underscore-prefixed pytest form and ``conftest.py`` itself
    match."""
    return filename == "conftest.py" or (filename.startswith("test_") and filename.endswith(".py"))


#: Installed names whose extensionless twin is DELIBERATE and load-bearing, so
#: the duplicate-CLI pair below is a permanent, correct state rather than
#: strangler-port leftovers awaiting a dedupe.
#:
#: `coordinator-prepare-commit-msg`: `git_hook_install._shim_body`'s baked-path
#: fallback rung probes the BARE name before the `.py` suffix, so the
#: extensionless file must exist for every environment where the settings-home
#: forwarder rung is unavailable (forwarder uninstalled, `$HOME` moved, the
#: settings-home env var unset). It is a thin in-process delegate to its own
#: `.py` sibling -- see that file's docstring, and the C14 fix that replaced the
#: hand-duplicated 869-line copy it used to be. Deleting it to silence the
#: warning would restore the silent-fallthrough bug that fix closed.
#:
#: An entry here suppresses only the console line; the `.py`-twin precedence
#: rule applies identically either way.
_DELIBERATE_EXTENSIONLESS_TWINS = frozenset({"coordinator-prepare-commit-msg"})


def _derive_agent_helper_target_map(agent_bin: Path) -> "dict[str, str]":
    """Derive the installed-forwarder name -> on-disk-target-filename map
    from agent-klabauter's own ``coordinator/bin/`` directory listing. This is the
    single source of truth both ``_derive_agent_helper_names`` (installed
    NAME set, for uninstall bookkeeping) and ``_install_bin_resolvers``
    (forwarder generation, which needs the real on-disk filename to exec)
    derive from — replacing the former hand-maintained
    ``_AGENT_HELPER_NAMES`` tuple (~10 entries) — adding a new CLI to
    ``coordinator/bin/`` now requires no edit here.

    Negative-spec: the installed name is ``.py``-stripped (see stem-dedup
    below) but the exec TARGET must stay the real on-disk filename —
    conflating the two (re-deriving the target from the installed name
    verbatim) silently produces a nonexistent extensionless target for
    every ``.py``-suffixed CLI. This mapping exists so the forwarder writer
    never has to re-derive; it just execs the value this scan already
    resolved.

    Collision precedence: two on-disk files deriving the same installed name
    is fatal (see the scan loop below) EXCEPT one specific shape — an
    extensionless CLI (``<name>``) and its ``.py`` twin (``<name>.py``) both
    present. That shape is not currently realized anywhere in
    ``coordinator/bin/`` — its two known live instances
    (``aggregate-chain-loe``/``aggregate-chain-loe.py``,
    ``audit-roadmap``/``audit-roadmap.py``, both genuine duplicate-CLI
    leftovers from the strangler port trampolining the same underlying
    ``coordinator_core`` module) were deduped at source: the extensionless
    sibling was deleted and the ``.py`` twin kept, per PM ruling. The
    precedence rule below is retained as defense-in-depth against the NEXT
    occurrence of this shape (a future port leaving both an extensionless
    and a ``.py`` trampoline behind again) — treating a fresh instance as
    fatal would hard-break install off this tree exactly as it would have
    here. The ``.py`` twin wins and a warning names both files — see the
    scan loop for the full rationale. Covered today only by the synthetic
    fixture in ``test_forwarder_trust_guard.py``
    (``test_derive_agent_helper_target_map_extensionless_and_py_twin_prefers_py``);
    the real-tree regression test no longer exercises this branch — see
    that test's own docstring.

    Exclusions and stem-dedup rules below apply to KEYS (installed names);
    each key's mapped value is the corresponding on-disk filename that
    survived those same exclusions.

    Exclusions: ``_``-prefixed and dotfile names, any subdirectory (covers
    ``lib/``, ``fixtures/``, ``tests/``, ``test-fixtures/``, ``repomap/``,
    ``install-health/``, ``__pycache__/`` uniformly — a bare-name CLI never
    lives one level deep), ``*.test.py``/``*.test.js``/``*.test.cmd``/
    ``*.test.sh`` companion test files, pytest's own collection artifacts
    (``test_*.py`` and ``conftest.py`` — a SECOND, distinct rule; see
    ``_is_pytest_infrastructure`` for why the ``.test.py`` rule above does
    not cover them), ``*.cmd``/``*.ps1`` twins (the
    installed ``.cmd`` half is GENERATED by ``_write_agent_cmd_forwarder``,
    never copied from an on-disk twin — see that function's docstring —
    so a source-side ``.cmd``/``.ps1`` file is excluded from the map,
    never independently-installed names), and
    ``_AGENT_HELPER_RESERVED_NAMES`` (already installed by a different
    family — see that set's own docstring for the collision it prevents).

    Allowlist, not a denylist: past the exclusions above, an entry is a CLI
    only when its suffix is ``.py`` or empty ("extensionless"). Everything
    else — a stray editor backup (``.bak``, ``.orig``, ``~``), a data/doc
    file (``.md``, ``.toml``, ``.yaml``, ``.yml``, ``.txt``, ``.json``), or
    any other suffix — is skipped silently, with no data-suffix denylist to
    keep in sync as new junk shapes turn up. "Extensionless" also covers
    non-Python shells (some of the 14 extensionless entries live in
    ``coordinator/bin/`` today) — the allowlist admits them unchanged,
    which is not a regression: "extensionless = CLI" is not
    "extensionless = Python".

    Stem-dedup: a CLI commonly ships as a ``<name>.py`` + ``<name>.cmd``
    (+ optionally ``<name>.ps1``) triplet, or as an extensionless polyglot
    with a ``.cmd`` twin (``claude-author``, ``verify-coverage``). Only the
    ``.py`` suffix is stripped to form the installed name; an extensionless
    entry is kept verbatim, since that IS the installed/invoked name on
    this tree.

    ``mint-deliverable-id.py`` no longer diverges from this rule (it was
    formerly pinned to the asymmetric installed name
    ``mint-deliverable-id.sh``, which had no on-disk ``.sh`` twin in
    coordinator/bin/ — see git history for that retired special-case); it
    now derives its installed name via the ordinary stem-strip path like
    every other ``.py``-suffixed CLI, resolving to the extensionless
    ``mint-deliverable-id``.
    """
    if not agent_bin.is_dir():
        return {}

    mapping: "dict[str, str]" = {}
    for entry in agent_bin.iterdir():
        if entry.is_dir():
            continue
        n = entry.name
        if n.startswith("_") or n.startswith("."):
            continue
        if n.endswith((".test.py", ".test.js", ".test.cmd", ".test.sh")):
            continue
        if _is_pytest_infrastructure(n):
            continue
        if entry.suffix in (".cmd", ".ps1"):
            continue
        if entry.suffix not in ("", ".py"):
            continue
        installed_name = entry.stem if entry.suffix == ".py" else n
        if installed_name in mapping and mapping[installed_name] != n:
            existing = mapping[installed_name]
            py_name = f"{installed_name}.py"
            is_extensionless_vs_py_twin = {existing, n} == {installed_name, py_name}
            py_twin = py_name if is_extensionless_vs_py_twin else None
            if py_twin is not None:
                # Extensionless-vs-.py-twin collision (formerly realized by
                # aggregate-chain-loe + aggregate-chain-loe.py, audit-roadmap
                # + audit-roadmap.py -- both deduped at source, extensionless
                # sibling deleted; see the docstring above): a duplicate-CLI
                # shape left over from the strangler port, where BOTH files
                # trampoline the same coordinator_core module. The .py twin
                # wins by an explicit, documented rule rather than silent
                # iteration-order luck -- it carries the gen-launcher-shim.py
                # --ensure-unix provenance line the extensionless sibling
                # lacks, and matches the .py-CLI convention every other
                # install-path decision already assumes.
                #
                # A pair in `_DELIBERATE_EXTENSIONLESS_TWINS` is SILENT here:
                # the precedence rule still applies and the `.py` twin still
                # wins, but there is nothing for an operator to act on, so
                # saying so every run is noise. A warning nobody can close
                # trains people to skim the install console, which is how two
                # break-class defects sat unnoticed on this same output.
                #
                # NEGATIVE SPEC -- this branch is NOT dormant. An earlier
                # version of this comment claimed it was "exercised only by
                # the synthetic fixture test (no live on-disk instance)";
                # that is false and cost real debugging time. It has a live
                # pair today (`coordinator-prepare-commit-msg`) and fires on
                # the CLEAN path, unprompted by any failure. Two consumers
                # already depend on knowing that: `forwarder_self_heal`
                # captures stdout+stderr so session boot does not print this
                # every time, and `settings_home_report` redirects both streams
                # so the JSON doctor probe stays quiet. The warning goes to
                # stderr, so a stdout-contract caller is safe either way.
                dropped = existing if py_twin == n else n
                if installed_name not in _DELIBERATE_EXTENSIONLESS_TWINS:
                    print(
                        f"[install-substrate] WARNING: duplicate CLI pair for "
                        f"installed name {installed_name!r} in {agent_bin} -- "
                        f"{py_twin!r} and {dropped!r} both exist; installing "
                        f"{py_twin!r} (the .py twin) and ignoring {dropped!r}",
                        file=sys.stderr,
                    )
                mapping[installed_name] = py_twin
                continue
            raise SubstrateFatalError(
                "install-substrate: agent-helper installed-name collision at "
                f"{installed_name!r} between on-disk files {mapping[installed_name]!r} "
                f"and {n!r} in {agent_bin} -- both derive the same installed name, "
                "so a silent Path.iterdir()-order overwrite would pick one "
                "arbitrarily. This is not the extensionless-CLI-vs-its-.py-twin "
                "shape (that has an explicit precedence rule above) -- it is "
                "some other collision shape with no established winner. "
                "Remediation: rename one of the two on-disk files so their "
                "derived installed names no longer collide."
            )
        mapping[installed_name] = n

    for reserved in _AGENT_HELPER_RESERVED_NAMES:
        mapping.pop(reserved, None)

    return mapping


def _derive_agent_helper_names(agent_bin: Path) -> "tuple[str, ...]":
    """Installed-forwarder NAME set (keys of ``_derive_agent_helper_target_map``,
    sorted) — used where only the installed name is needed (uninstall
    bookkeeping in ``uninstall_legs.py``), not the on-disk exec target."""
    return tuple(sorted(_derive_agent_helper_target_map(agent_bin)))


def _sweep_orphaned_agent_helpers(
    dst_dir: Path,
    agent_helper_target_map: "dict[str, str]",
    agent_cmd_dest_map: "dict[str, str]",
    check_only: bool,
    *,
    extra_protected_names: "frozenset[str]" = frozenset(),
) -> None:
    """Delete agent-helper forwarder files THIS installer previously wrote
    into ``dst_dir`` but would no longer write on this run — the launcher
    orphans left behind when a CLI is deleted/renamed in ``coordinator/bin/``
    (the derived set shrinks) or when a same-installed-name collision flips
    which side wins the ``.cmd`` slot (``_resolve_agent_cmd_dest_collisions``
    — the loser's stale ``.cmd`` from a prior run keeps existing once it
    stops being the winner). Confirmed live: ``verify-cc-root-source-guard-
    sync.cmd`` pointing at a deleted ``.py``, which predates the current
    generator and carries ``_LEGACY_CMD_MARKER``, not
    ``_AGENT_CMD_FORWARDER_MARKER`` (a live dry-run against a real install
    caught the strict-marker-only version of this function missing exactly
    this shape).

    A pre-AC7 ``mint-deliverable-id.sh.cmd`` from the old double-suffix
    naming bug is a THIRD, older shape: a live install audit (C6,
    docs/plans/2026-08-10-entrypoint-gate-launcher-and-changed-only.md)
    found this exact file on disk, hand-authored before
    ``gen-launcher-shim.py`` existed to stamp ``_LEGACY_CMD_MARKER`` at
    all — it carries NEITHER marker, so it fell through this function
    silently forever until ``_PRE_MARKER_LEGACY_ORPHAN_NAMES`` (see that
    constant) started matching it by explicit name. Every OTHER real orphan
    in the fleet is legacy-marker-shaped, since the current generator
    regenerates its own marker on every run and so never goes stale on its
    own — this pre-marker name list exists for exactly the one older
    generation the marker mechanism cannot see.

    A native ``.exe`` forwarder image (C5) is a FOURTH shape, and unlike the
    three above it carries no text marker at all — the image's bytes are
    opaque to a content-marker check by construction, not by omission (see
    ``_NATIVE_FORWARDER_MANIFEST_NAME``'s docstring for why a resource/
    version stamp inside the image was rejected in favor of an install-side
    manifest). Identification for this shape happens BEFORE any attempt to
    read the entry as text — see condition 0 below — because a binary
    entry's ``read_text()`` either raises (silently skipped by this
    function's own except-continue) or decodes to bytes that simply never
    contain an ``_AGENT_*_MARKER`` substring, both of which read as "not
    ours" rather than "opaque to this check".

    Provenance mechanism — POSITIVE identification, never a "not in the
    current derived set therefore delete" name heuristic, AND (for the
    legacy marker specifically) never marker-alone either:

    0. Native-forwarder manifest match. A name present in
       ``_read_native_forwarder_manifest(dst_dir)`` is identified as a
       native-forwarder orphan candidate directly, without content-marker
       inspection — condition 2 below (absence from this run's complete
       write set) still applies before it is actually swept, exactly as it
       does for every marker-identified name.

    0b. Killed-op name match (C1, docs/plans/2026-08-30-twenty-one-bin-
        names-reach-the-door-or-are-thoroughly-dead.md). A name whose
        basename stem is in ``_KILLED_OP_ORPHAN_NAMES`` is identified
        directly, without content-marker inspection or manifest
        membership — a killed op's image predates the manifest on some
        boxes and is never re-recorded once dropped from the install
        roster, so manifest match (condition 0) cannot be relied on to
        see it. Condition 2 still applies before it is actually swept,
        same as every other identification path here.

    1. Marker match. A ``.cmd`` file must carry ``_AGENT_CMD_FORWARDER_
       MARKER`` (current generator) or ``_LEGACY_CMD_MARKER`` (retired
       copy-a-source-.cmd-verbatim approach); a ``.ps1`` file must carry
       ``_AGENT_PS1_FORWARDER_MARKER``; any other file must match
       ``_AGENT_FORWARDER_MARKER_RE`` -- the resolver-name-agnostic form of
       ``_AGENT_FORWARDER_MARKER``, so a body generated before a resolver
       rename (or by the other of this repo's two trees, whose published
       basename differs) is still identified. ``_AGENT_FORWARDER_MARKER``/
       ``_AGENT_CMD_FORWARDER_MARKER``/``_AGENT_PS1_FORWARDER_MARKER`` are
       exclusive to this module's own f-string bodies (interpolated from
       the same constants the writers use, so they cannot drift) and appear
       in NO other family this module installs. ``_LEGACY_CMD_MARKER`` is
       NOT exclusive — it was stamped by
       ``coordinator/bin/gen-launcher-shim.py`` on every CLI's source-side
       ``.cmd`` AND ``.ps1``, including the legitimate,
       still-installed-every-run DoE templates ``platform-localize.cmd``/
       ``platform-localize.ps1`` and ``resolve-coordinator-clone.cmd``
       (confirmed on a live install), so a legacy-marker match is a
       necessary but not sufficient condition — and it is checked ONLY on
       the ``.cmd`` branch, never the ``.ps1`` branch: a static-family
       ``.ps1`` carrying the legacy marker survives via condition 2 below
       (membership in ``_static_bin_family_names()``), never via a
       legacy-marker allowance this branch doesn't grant.
    2. Absence from this run's complete write set. A name is eligible for
       sweep only if it is in NEITHER the dynamic agent-helper maps
       (``agent_helper_target_map``/``agent_cmd_dest_map``, ``.cmd`` case
       checked against ``.values()`` — the actual installed ``.cmd``
       filenames, so a collision loser is correctly excluded, unlike a
       ``.keys()`` check which is installed-NAME-keyed and would miss it,
       plus each of those names' ``.ps1`` sibling) NOR
       ``_static_bin_family_names()`` (every OTHER family's complete,
       statically-known name set — this is what keeps
       ``platform-localize.cmd``/``platform-localize.ps1``/
       ``resolve-coordinator-clone.cmd`` safe despite carrying the legacy
       marker: all three names are members of that set, so condition 2
       never holds for them).

    Condition 2 must hold together with EITHER condition 0, condition 0b,
    or condition 1 — a manifest-identified or killed-op-identified native
    forwarder never needs a marker match (it has none to give), and a
    marker-identified text forwarder never needs manifest or killed-op-name
    membership. An operator-hand-edited forwarder that
    strips the marker text is, by construction, no longer recognizable as
    ours and is correctly left alone — it has opted out of being
    regenerated/managed here at all. `_`-prefixed and dotfile entries
    (covers ``_machine_local.py``/``_claude_home.py``/``_resolve_agent_klabauter.py``)
    are excluded outright, mirroring ``_derive_agent_helper_target_map``'s
    own leading-``_`` exclusion.

    This makes the sweep idempotent by construction: once a file is
    removed, or once a name is (re)installed this run, condition 2 is never
    met again on the next run.

    ``extra_protected_names`` (C5, docs/plans/2026-08-26-every-forwarder-
    that-can-reach-the-door-does.md): additional names to fold into
    ``protected_names`` -- specifically the door-eligible bucket's per-name
    native forwarder filenames (`door_install.named_forwarder_path`'s
    output, e.g. ``cross-repo-memo.exe`` on Windows), which are NOT keys or
    values of either map above (they are a THIRD filename this run writes
    for a door-eligible name, additive to its existing `.py`/`.cmd` pair)
    and so would otherwise satisfy condition 2 (absence from the write set)
    on the very same run that wrote them.
    """
    if not dst_dir.is_dir():
        # WRITE_SURFACE clause 13 (`_CLAUSE_ORPHAN_SWEEP`): the destination
        # doesn't exist yet, so this run never got far enough to determine
        # whether anything is orphaned — "never got there", NOT "resolved
        # to nothing". No journal row (leaves the clause unreported for
        # this run) rather than a misleading empty-tuple resolution.
        return
    protected_names = (
        _static_bin_family_names() | set(agent_helper_target_map)
        | set(agent_cmd_dest_map.values()) | extra_protected_names
    )
    # Limb 2 of the `.ps1` launcher class (companion to the marker branch
    # above): every protected bare name's `.ps1` sibling is protected too,
    # so a currently-valid CLI's `.ps1` forwarder is never swept merely
    # because it doesn't (yet, or transiently) carry
    # `_AGENT_PS1_FORWARDER_MARKER`. This is a complement to the marker
    # check, not a substitute — protection alone would make `.ps1` orphans
    # unsweepable, which is why limb 1's marker branch above is what makes
    # deletion reachable at all.
    protected_names |= {Path(n).stem + ".ps1" for n in protected_names}
    from coordinator_core.install import door_install

    # THE MANIFEST RECORDS BARE INSTALLED NAMES; EVERY ENTRY BELOW IS A
    # FILENAME. `native_written.add(f)` stores the agent-helper map KEY
    # (`cross-repo-memo`), while the file actually written is
    # `named_forwarder_path`'s output -- `cross-repo-memo.exe` on Windows, the
    # bare name on POSIX. Comparing `entry.name` against the manifest directly
    # therefore matched on POSIX and could NEVER match on Windows, leaving
    # condition 0 dead on the one platform whose native images are opaque
    # binaries -- so a native `.exe` fell through to the text-marker branch,
    # raised `UnicodeDecodeError`, and was skipped. Every renamed-away native
    # image on a Windows box was unsweepable by construction: measured
    # 2026-09-01, four OSS-renamed launchers surviving indefinitely
    # (`check-agent-klabauter-doctor-sentinel.exe` and siblings, each with a
    # live source-named counterpart). Condition 0b escaped this because it
    # already compared `Path(name).stem`.
    # Projected through `named_forwarder_path` rather than by appending a
    # literal `.exe`, so this and the writer cannot drift on the suffix rule;
    # the bare names are kept in the set too, so a manifest that ever recorded
    # filenames still matches and POSIX behaviour is bit-for-bit unchanged.
    # UNMEASURED STAYS FAIL-SAFE HERE WITHOUT NEEDING THE TRI-STATE (C5):
    # this call site only ever ADDS names to `native_forwarder_names` via
    # condition 0 match; collapsing an unmeasured read to the empty set
    # (as `_read_native_forwarder_manifest` does) means condition 0 simply
    # identifies nothing this run, and an unidentified name is protected,
    # never swept, by condition 2 needing condition 0/0b/1 as well. Contrast
    # `_union_native_forwarder_manifest`, whose read feeds a WRITE and where
    # the same collapse would truncate the manifest instead.
    native_forwarder_names = _read_native_forwarder_manifest(dst_dir)
    native_forwarder_names = native_forwarder_names | {
        door_install.named_forwarder_path(dst_dir, n).name for n in native_forwarder_names
    }
    orphans: "list[str]" = []
    removed: "list[WriteSurfaceEntry]" = []
    for entry in sorted(dst_dir.iterdir()):
        if not entry.is_file():
            continue
        name = entry.name
        if name.startswith("_") or name.startswith("."):
            continue
        if name in protected_names:
            continue
        if name not in native_forwarder_names and Path(name).stem not in _KILLED_OP_ORPHAN_NAMES:
            # Condition 0 (manifest match) and condition 0b (killed-op name
            # match) did not identify this entry — fall back to the
            # text-marker branches, which is the only remaining path for the
            # three text-forwarder shapes. A manifest- or killed-op-
            # identified name skips this read entirely: attempting
            # `read_text()` on an opaque binary image is exactly the defect
            # this manifest exists to route around (see this function's own
            # docstring, condition 0/0b).
            try:
                text = entry.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if entry.suffix == ".cmd":
                if (
                    _AGENT_CMD_FORWARDER_MARKER not in text
                    and _LEGACY_CMD_MARKER not in text
                    and name not in _PRE_MARKER_LEGACY_ORPHAN_NAMES
                ):
                    continue
            elif entry.suffix == ".ps1":
                if _AGENT_PS1_FORWARDER_MARKER not in text:
                    continue
            else:
                if not _AGENT_FORWARDER_MARKER_RE.search(text):
                    continue
        if check_only:
            orphans.append(name)
            print(f"[install-substrate] check: {name} is orphaned agent-helper forwarder at {entry} (would sweep)")
            continue
        blocked = _refuse_machine_mutation(
            str(entry), what=f"remove orphaned agent-helper forwarder {name}", check_temp_path=False,
        )
        if blocked:
            print(f"[install-substrate] REFUSED: {blocked}", file=sys.stderr)
            continue
        entry.unlink()
        removed.append(WriteSurfaceEntry(kind="file-path", path=str(entry), effect="delete"))
        print(f"[install-substrate] removed orphaned agent-helper forwarder {name} ({entry})")
    if not check_only:
        # A guard-refused entry never reached `entry.unlink()` above and is
        # correctly absent from `removed` — journaling only the deletes
        # that actually happened, per WRITE_SURFACE clause 13's contract.
        resolution_journal.record_resolution(_WRITER_ID, _CLAUSE_ORPHAN_SWEEP, removed)
    if check_only:
        if orphans:
            raise SubstrateFatalError(
                f"install-substrate: check failed: {len(orphans)} orphaned agent-helper "
                f"forwarder(s) in {dst_dir} ({', '.join(orphans)})"
            )
        print(f"[install-substrate] check: no orphaned agent-helper forwarders in {dst_dir} (no-op)")


def _run_hardware_audit(check_only: bool) -> None:
    """Step 3h: hardware concern audit — an in-process call into this same
    engine's native `coordinator_core.ops.detect_hardware`. Previously gated
    on `plugin_root/lib/detect-hardware.sh` existing on disk, a file-presence
    check that made no sense once the audit itself became a direct in-process
    Python call (the gate suppressed a working, file-independent audit any
    time the DoE-side `.sh` happened to be absent — which is unconditionally,
    post-b644d5a9's executable-surface relocation). Never raises — a failed
    audit degrades to a WARNING, matching the bash oracle's own non-fatal
    posture for this step."""
    if check_only:
        print("[install-substrate] would: run hardware audit (native detect_hardware op)")
        return
    from coordinator_core.ops.detect_hardware import main as _detect_hardware_main

    # detect_hardware's `machine-local set` children write straight to this
    # process's inherited fd (no_console_passthrough_kwargs, real fds, not
    # sys.stdout) — an unbuffered write that races every `print()` this
    # module and its callers made before this point. Redirected output is
    # block-buffered, so without this flush the whole block of "[install-
    # substrate] ..." / "[machine-local] ..." lines queued so far surfaces
    # AFTER the child's write instead of before it. detect_hardware.py flushes
    # around its OWN prints for the same reason; this flush covers everything
    # queued upstream of this call.
    #
    # NOT the only raw-fd `subprocess.run` site in this module: the fnm
    # curl-install leg's `subprocess.run(["bash", "-s", ...])` (below, the
    # fnm-provisioning function) also inherits the real fd with no
    # `capture_output`/`stdout=` kwarg. It needs no flush of its own only
    # because its immediately preceding `print(..., flush=True)` already
    # flushes independently, and `subprocess.run` blocks — nothing prints
    # after it returns for that flush to reorder against. A future raw-fd
    # `subprocess.run` site is not ruled out by this comment or that one;
    # each such site is safe (or not) on its own terms, not because this is
    # "the" raw-fd site in this module.
    sys.stdout.flush()
    hw_rc = _detect_hardware_main([])
    if hw_rc != 0:
        print("[setup] WARNING: hardware audit failed — re-run install or set hardware.* keys manually", file=sys.stderr)


def _register_hardware_concern(registry_live: Path, plugin_root: "str | None" = None) -> None:
    """Idempotent migration: ensure 'hardware' is registered in registry.toml's
    concerns array (inline or multiline form), preserving pre-existing
    entries. Pure-Python port of the bash inline-tomllib snippet (Step 3g) —
    no subprocess needed, this repo already runs under Python 3.11+."""
    try:
        import tomllib
    except ImportError:  # pragma: no cover — CI pins >=3.11
        print(
            f"[setup] WARNING: tomllib unavailable — cannot register 'hardware' "
            f"in concerns; add it manually to {registry_live}",
            file=sys.stderr,
        )
        return

    def _migrate(content: str) -> "str | None":
        """The registry text with 'hardware' in concerns, or None when nothing should be written."""
        try:
            data = tomllib.loads(content)
        except Exception:
            return None  # malformed — don't touch it

        concerns = data.get("concerns")
        if not isinstance(concerns, list):
            return None
        if "hardware" in concerns:
            return None

        inline_pat = re.compile(r"^(concerns\s*=\s*\[)([^\]]*?)(\])", re.MULTILINE | re.DOTALL)
        m = inline_pat.search(content)
        if m:
            inner = m.group(2)
            if "\n" in inner:
                lines = inner.rstrip().split("\n")
                last_line = lines[-1] if lines else ""
                indent = len(last_line) - len(last_line.lstrip())
                indent_str = " " * indent if indent else "  "
                insert = indent_str + '"hardware",\n'
                new_content = content[: m.end(2)] + insert + content[m.end(2):]
            else:
                inner_stripped = inner.strip()
                new_inner = (inner_stripped + ', "hardware"') if inner_stripped else '"hardware"'
                new_content = content[: m.start(2)] + new_inner + content[m.end(2):]
        else:
            section_pat = re.compile(r"^\[", re.MULTILINE)
            sm = section_pat.search(content)
            insert_line = 'concerns = ["hardware"]\n'
            if sm:
                new_content = content[: sm.start()] + insert_line + "\n" + content[sm.start():]
            else:
                new_content = content.rstrip("\n") + "\n" + insert_line

        try:
            parsed = tomllib.loads(new_content)
            new_concerns = parsed.get("concerns", [])
            if "hardware" not in new_concerns:
                raise ValueError("hardware not present after migration")
            orig_concerns = tomllib.loads(content).get("concerns", [])
            for c in orig_concerns:
                if c not in new_concerns:
                    print(
                        f'[setup] ERROR: concern "{c}" was lost during migration — aborting write',
                        file=sys.stderr,
                    )
                    return None
        except Exception as exc:
            print(f"[setup] WARNING: could not update {registry_live}: {exc}", file=sys.stderr)
            return None

        return new_content

    try:
        initial = registry_live.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"[setup] WARNING: could not update {registry_live}: {exc}", file=sys.stderr)
        return
    if _migrate(initial) is None:
        return
    ok, reason = ml_replace_registry(
        lambda old_text: _migrate(old_text) or old_text,
        global_=True,
        registry_dir=str(registry_live.parent),
        plugin_root=plugin_root,
    )
    if not ok:
        print(f"[setup] WARNING: could not update {registry_live}: {reason}", file=sys.stderr)
        return

    print("[machine-local] registered hardware concern in registry.toml")


def _c10a_copy_one(src: Path, dst: Path) -> None:
    if not src.is_file():
        return
    if not dst.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    elif filecmp.cmp(src, dst, shallow=False):
        pass
    else:
        raise SubstrateFatalError(
            "install-substrate C10a: DIVERGENT whoami file — cannot safely relocate.\n"
            f"  Source : {src}\n  Dest   : {dst}\n"
            "  Remediation: manually reconcile the two files, then re-run install."
        )


_WHOAMI_EXCLUDE_DIRS = (
    "__pycache__", ".venv", ".pytest_cache", ".git", "build", "dist",
)


def _iter_whoami_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in _WHOAMI_EXCLUDE_DIRS and not d.endswith(".egg-info")
        ]
        for f in filenames:
            if f.endswith(".pyc") or f.endswith(".egg-link"):
                continue
            yield (Path(dirpath) / f).relative_to(root)


_REPO_ENV_IDENT_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")


def repo_key_to_env_var(machine_local_key: str) -> str:
    """Normalize a ``repos.<slug>`` machine-local key to its shell export
    name (``REPO_<SLUG>``), matching the bash ``tr 'a-z.-' 'A-Z__'``
    transform: strip the ``repos.`` prefix, uppercase, map ``.``/``-`` to
    ``_``.

    Port source: ``coordinator/templates/bin/claude-machine-local.sh``
    [coordinator-content-repo repo] normalization comment block.
    """
    suffix = machine_local_key[len("repos."):] if machine_local_key.startswith("repos.") else machine_local_key
    table = str.maketrans("abcdefghijklmnopqrstuvwxyz.-", "ABCDEFGHIJKLMNOPQRSTUVWXYZ__")
    return "REPO_" + suffix.translate(table)


def resolve_repo_env_exports(
    keys: List[str],
    getter,
    preexisting_env: Optional[dict] = None,
) -> "tuple[dict, list, list]":
    """Pure-Python port of ``claude-machine-local.sh``'s per-key resolution
    loop (the shell script itself remains sourced-only — nothing can
    ``source`` a ``.py`` into a caller's live shell — so this function does
    NOT replace it; it gives non-shell Python callers, e.g. diagnostics or a
    future installer self-check, the same key-resolution semantics without
    shelling out to bash).

    Args:
        keys: machine-local keys already filtered to the ``repos.`` prefix
            (mirrors the bash ``machine-local keys | grep -E '^repos\\.'``
            step — filtering is the caller's job, not this function's).
        getter: callable ``(key: str) -> tuple[int, str]`` returning
            ``(rc, value)`` exactly as ``machine-local get <key>`` would via
            its exit code + stdout (0=resolved, 1=clean absence, >=2=error).
        preexisting_env: mapping to check for the §4b idempotency gate
            (deliberately pre-set overrides are honoured, not clobbered).
            Defaults to ``os.environ``.

    Returns:
        ``(exports, warnings, errors)`` — ``exports`` maps env-var name to
        resolved value (never an empty string — see negative-spec below);
        ``warnings`` covers non-conformant identifiers and rc=1 clean
        absences; ``errors`` covers rc>=2 operational failures.

    Negative-spec: rc=1 (clean absence) is skipped, not exported as ``""``
    — exporting an empty string would corrupt ``$REPO_X/subdir`` path joins
    to ``/subdir``, reproducing the bash script's own explicit guard.
    """
    env = os.environ if preexisting_env is None else preexisting_env
    exports: dict = {}
    warnings: list = []
    errors: list = []
    for key in keys:
        var = repo_key_to_env_var(key)
        if not _REPO_ENV_IDENT_RE.match(var):
            warnings.append(
                f"claude-machine-local: warning: skipping key '{key}' — "
                f"produces non-conformant shell identifier '{var}'"
            )
            continue
        if env.get(var):
            continue
        rc, value = getter(key)
        if rc == 0:
            exports[var] = value
        elif rc == 1:
            warnings.append(
                f"claude-machine-local: warning: '{key}' not resolved by "
                f"ladder — ${var} not exported"
            )
        else:
            errors.append(
                f"claude-machine-local: error: machine-local reader failed "
                f"for '{key}' (rc={rc})"
            )
    return exports, warnings, errors


class _BakedPythonBinReason(enum.Enum):
    """Why ``_resolve_baked_python_bin_detail`` returned the value it did.

    Exists because ``""`` alone is ambiguous: ``_install_bin_resolvers``'s
    AC8 fail-loud gate must fire ONLY on ``UNRESOLVED`` -- no interpreter
    reachable by any route, ``resolve_python_bin()``'s own "" -- and never on
    ``LAUNCHER_ONLY``/``NO_CONSOLE_SIBLING``/``RESOLUTION_ERROR``, all three
    of which have a working ``py -3`` runtime fallback baked into the shim
    template and are, per this module's own docstring below, "a
    *contractually valid* result, not a failure". Collapsing all four into a
    bare ``""`` was C2's actual bug (docs/plans/2026-08-16-registry-read-
    stops-costing-a-process.md AC8): it hard-failed install on a box whose
    only Python entry point is the ``py`` launcher, a normal, supported
    configuration that previously degraded gracefully.
    """

    RESOLVED = "resolved"
    NOT_WINDOWS = "not-windows"
    LAUNCHER_ONLY = "launcher-only"
    NO_CONSOLE_SIBLING = "no-console-sibling"
    RESOLUTION_ERROR = "resolution-error"
    UNRESOLVED = "unresolved"


def _resolve_baked_python_bin() -> str:
    """Resolve the interpreter to bake into ``python3.cmd`` (Step 3a).

    Thin wrapper over ``_resolve_baked_python_bin_detail`` for the (common)
    callers that only need the bake value, never the reason behind a ""
    result -- same resolution, same return value, unchanged by the AC8 fix
    below.

    Returns the absolute interpreter path to bake in, or ``""`` when none should
    be baked -- this is a *contractually valid* result, not a failure: the
    ``__PYTHON_BIN__`` template branches on an empty value and falls back to the
    ``py -3`` launcher at runtime (see ``templates/bin/python3.cmd``), so a bare
    py/pyw launcher name, a launcher with extra args, or "nothing found" all
    resolve here to "" by design.

    A ``resolve_python_bin()`` exception is different: it signals a resolution
    *error* (e.g. ``PythonPinInvalid`` -- a pinned interpreter that exists but
    fails validation, with its own remediation message) rather than "nothing to
    bake". That is swallowed into the same "" fallback for functional purposes
    (the rendered wrapper still works via the runtime `py -3` branch), but the
    error itself must not vanish -- silently discarding it would hide an
    actionable misconfiguration from the operator. Surface it as a warning
    rather than aborting install-substrate: the fallback keeps the install
    moving, so this warrants attention, not failure.

    Non-Windows hosts bake NOTHING, unconditionally. Every artifact this value
    reaches is a ``.cmd`` -- ``python3.cmd`` and the generated agent-helper
    ``.cmd`` halves -- and a ``.cmd`` is inert on macOS/Linux, so the resolved
    path here is a *machine-local absolute path for the platform that will
    never run the file*. Nothing correct can be baked from that side. A synced
    ``~/.claude`` makes this bite for real: a macOS install baked
    ``/Users/<user>/.agent-coordinator-settings/.coordinator-venv/bin/python``
    into every launcher in the ``coordinator/bin/``-derived forwarder set
    (see ``_derive_agent_helper_target_map`` for the current count) that only
    Windows executes, and every subsequent macOS install re-poisoned the ones
    a Windows install had just written correctly.

    The gate is on the BAKE, not on the emission: the ``.cmd`` files are still
    written cross-platform, so a synced home keeps serving a Windows consumer
    whose own installer has not run yet (gating emission instead would leave
    that consumer with no launcher at all -- strictly worse than an unbaked
    one). An unbaked ``.cmd`` resolves its interpreter at runtime via the
    ``where python.exe`` / ``py -3`` rungs, which is portable by construction
    -- the same reason the hand-authored static ``.cmd`` templates
    (``machine-local.cmd`` et al.) travel safely with their ``__PYTHON_BIN__``
    token left unsubstituted.

    Requests the CONSOLE interpreter (``prefer_windowless=False``) -- ``python3.cmd``
    is a general-purpose shim invoked by arbitrary callers, including ones that pipe
    a live stdin (e.g. ``cmd.exe /c python3.cmd`` spawned with an inherited pipe). A
    windowless (``/SUBSYSTEM:WINDOWS``) interpreter baked into that shim gives such a
    child a null/invalid stdin handle -- observed on a real box as a silent,
    permanent hang (a loud fast failure became a 10-minute wedge) rather than the
    console-flash the windowless preference exists to suppress elsewhere. See
    ``resolve_python_bin()``'s ``prefer_windowless`` docstring for the general
    rationale.

    Defense in depth: even with ``prefer_windowless=False`` requested, REJECT any
    resolved path whose basename is a windowless twin (``pythonw.exe``/``pyw.exe``)
    so a future resolver change cannot silently re-bake a windowless interpreter into
    this general-purpose shim. On rejection, fall back to the console sibling in the
    same install dir if present; otherwise fall through to the existing "" (no-bake
    -> runtime ``py -3`` ladder) with the existing-style warning.
    """
    return _resolve_baked_python_bin_detail()[0]


def _resolve_baked_python_bin_detail() -> Tuple[str, _BakedPythonBinReason]:
    """Same resolution as ``_resolve_baked_python_bin``, plus WHY a ``""``
    result was returned -- see ``_BakedPythonBinReason`` for the case
    catalogue and why the split exists. One probe, reported in full; callers
    that only need the bake value use the thin wrapper above rather than
    duplicating this function's probing logic.
    """
    if os.name != "nt":
        return "", _BakedPythonBinReason.NOT_WINDOWS
    try:
        from coordinator_core.pyresolve import (
            _WINDOWLESS_BASENAMES,
            _console_sibling,
            resolve_python_bin,
        )

        py_bin, py_args = resolve_python_bin(prefer_windowless=False)
        if not py_bin:
            return "", _BakedPythonBinReason.UNRESOLVED
        if py_bin in ("py", "pyw") or py_args:
            return "", _BakedPythonBinReason.LAUNCHER_ONLY
        # `py_bin` is a WINDOWS-shaped path (this branch only runs when
        # `os.name == "nt"`, real or monkeypatched); parse it with `ntpath`
        # explicitly rather than `os.path` for the same host-independence
        # reason as `_console_sibling` above.
        if ntpath.basename(py_bin).lower() in _WINDOWLESS_BASENAMES:
            sibling = _console_sibling(py_bin)
            if sibling:
                return sibling, _BakedPythonBinReason.RESOLVED
            print(
                f"[install-substrate] WARNING: python3.cmd interpreter resolution "
                f"returned a windowless binary ('{py_bin}') with no console sibling "
                "on disk; baked wrapper falls back to `py -3` launcher at runtime",
                file=sys.stderr,
            )
            return "", _BakedPythonBinReason.NO_CONSOLE_SIBLING
        return py_bin, _BakedPythonBinReason.RESOLVED
    except Exception as exc:
        print(
            f"[install-substrate] WARNING: python3.cmd interpreter resolution failed "
            f"({exc}); baked wrapper falls back to `py -3` launcher at runtime",
            file=sys.stderr,
        )
        return "", _BakedPythonBinReason.RESOLUTION_ERROR


def resolve_hook_python_bin() -> str:
    """Resolve the interpreter path to write into ``settings.json``'s ``env``
    block as ``COORDINATOR_PYTHON_BIN`` (the value hook commands reference by
    variable, never repeat into command text -- see C2).

    Returns the absolute interpreter path, or ``""`` when nothing should be
    resolved -- this is a *contractually valid* result, not a failure (plan
    AC3): the caller emits the bare ``python3`` token in the command string
    and the install proceeds.

    Policy (revised 2026-08-14, docs/plans/2026-08-14-the-venv-fallback-stops-
    being-something.md C2): resolve the MACHINE interpreter -- the OS-detect
    tier ``resolve_python_bin()`` itself calls tier 3, never its tier 1/2 pin
    (``COORDINATOR_PYTHON`` env var / machine-local ``coordinator.python``).
    That pin is purpose (a)/(b) territory (``coordinator_whoami``, the shared
    fleet venv) and, post-C1, an explicit machine-level-install-failure
    opt-in -- none of those are "a hook needs yaml", and taking that pin
    unconditionally meant a hook baked on a box that merely HAS a venv for an
    unrelated purpose got pointed at it regardless.

    The previous policy ("prefer the venv interpreter, unconditionally, on
    every platform") rested on ``yaml`` being "a venv-only package". That was
    false when it landed: a PyYAML floor of 6 became a declared
    ``[project].dependencies`` entry in ``912c1648b`` (2026-07-27) --
    installed machine-level by ``scripts/setup.py::provision_deps`` -- a full
    week before this resolver landed in ``520c175ce`` (2026-08-03). Three
    live hook scripts import ``yaml`` (DoE's
    ``coordinator/hooks/scripts/enforce-agent-dispatch-mode.py`` at MODULE
    level, unguarded; ``coordinator_core/hooks/nudge_unrouted_sizing.py``
    lazily; ``coordinator_core/hooks/scripts/_oss_operative_strings.py``
    guarded/fail-open, unaffected either way -- named here so this count of
    three is self-verifying, review: code-reviewer F3 2026-08-03) but none of
    that motivates pointing at the venv specifically: the machine interpreter
    ``provision_deps`` provisions already has ``yaml`` importable from its own
    site-packages (verified by execution, 2026-08-14).

    DoE friction-log F7 -- a baked venv path deadlocking a venv rebuild on a
    live Windows box -- was accepted as a counter-cost of pointing at the
    venv. Under this policy it is no longer a counter-cost to weigh: hook
    commands resolving to the machine interpreter cannot deadlock a venv
    rebuild in the first place, because they never named the venv. The
    incident stays recorded here as evidence FOR this change, not deleted --
    a future reader must see why the venv-preferring policy was retired, not
    just that it was.

    NO non-Windows gate, unlike ``_resolve_baked_python_bin``: that gate is
    correct there because every artifact it feeds is a ``.cmd``, inert on
    macOS/Linux, but hook commands run on every platform this resolver's
    caller runs on, so this resolves unconditionally.

    Requests the CONSOLE interpreter (``prefer_windowless=False``): hooks
    receive their JSON payload on STDIN, the exact live-stdin case
    ``_resolve_baked_python_bin``'s own docstring records as a silent
    ten-minute wedge on real hardware when a windowless bake is used.

    A non-empty ``python_args`` (the ``py -3`` launcher-plus-flag shape)
    resolves to ``""`` -- the ``env`` value is a single executable path, not a
    launcher/flag pair, and there is no way to express ``py -3`` as one env
    value.

    A resolution exception degrades to ``""``, mirroring
    ``_resolve_baked_python_bin``'s handling exactly: surfaced as a warning on
    stderr, never aborting.

    Negative-spec: the returned path is for the GENERATING machine. Nothing
    here may assume the generating machine is the executing machine -- C2's
    widened ``[ -x ]`` / ``Test-Path`` existence-guard is what makes that safe.
    """
    try:
        from coordinator_core.pyresolve import resolve_machine_python_bin

        py_bin, py_args = resolve_machine_python_bin(prefer_windowless=False)
        if not py_bin or py_args:
            return ""
        return py_bin
    except Exception as exc:
        print(
            f"[install-substrate] WARNING: hook interpreter resolution failed "
            f"({exc}); hook commands fall back to bare `python3` at runtime",
            file=sys.stderr,
        )
        return ""


def _seed_live_registry(ml_dst: Path, ml_templates: Path, plugin_root: Path) -> None:
    """Seed the live registry.toml from its example on first install, through ml_replace_registry."""
    if (ml_dst / _ML_REGISTRY_TOML_NAME).is_file():
        return
    _registry_example = ml_templates / f"{_ML_REGISTRY_TOML_NAME}.example"
    if not _registry_example.is_file():
        print(f"[machine-local] NOTICE: {_registry_example} absent — live registry.toml not seeded")
        return
    _seed_text = _registry_example.read_bytes().decode("utf-8")
    _seeded, _seed_reason = ml_replace_registry(
        lambda old_text: old_text or _seed_text,
        global_=True,
        registry_dir=str(ml_dst),
        plugin_root=str(plugin_root),
    )
    if _seeded:
        print("[machine-local] seeded live registry.toml from example")
    else:
        print(f"[machine-local] WARNING: live registry.toml not seeded: {_seed_reason}", file=sys.stderr)


def _register_hardware_concern_if_seeded(ml_dst: Path, plugin_root: Path) -> None:
    """Register the hardware concern when the live registry.toml exists."""
    registry_live = ml_dst / _ML_REGISTRY_TOML_NAME
    if registry_live.is_file():
        _register_hardware_concern(registry_live, str(plugin_root))


def run(setup_only: bool = False, check_only: bool = False) -> int:
    """Entry point mirroring the full bash script body. Returns a process
    exit code (0 success, 1 FATAL)."""
    plugin_root_env = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if not plugin_root_env:
        print(
            "install-substrate: CLAUDE_PLUGIN_ROOT is required (no BASH_SOURCE "
            "self-derivation exists for this Python module — see module docstring)",
            file=sys.stderr,
        )
        return 1
    plugin_root = Path(plugin_root_env)

    # DoE-side precondition only — templates/ is the last surface coordinator-content-repo's
    # CLAUDE_PLUGIN_ROOT still owns (b644d5a9 relocated lib/ and bin/ into
    # agent-klabauter's own coordinator/ tree; requiring lib/ here as well would be a
    # vestigial check that always passes on a post-relocation DoE checkout and
    # never catches anything real).
    if not (plugin_root / "templates").is_dir():
        print(
            "install-substrate: CLAUDE_PLUGIN_ROOT does not have expected layout "
            "(templates/ must exist)",
            file=sys.stderr,
        )
        print(f"  Resolved root: {plugin_root}", file=sys.stderr)
        return 1

    # agent-klabauter-side precondition — coordinator/lib/ and coordinator/bin/ now live
    # in the agent-klabauter checkout, resolved via the canonical resolver, never by
    # __file__-walking or a hardcoded sibling name.
    try:
        _agent_klabauter_root_str, _resolution_class = _engine_root_or_raise()
        agent_klabauter_root = Path(_agent_klabauter_root_str)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    check_only = check_only or bool(os.environ.get("CHECK_ONLY"))
    if check_only:
        print(
            f"install-substrate: check-only: engine root={_agent_klabauter_root_str} "
            f"substrate module={Path(__file__).resolve()}"
        )
        print(f"install-substrate: check-only: templates root={plugin_root / 'templates'}")
        from coordinator_core.install.resolver_family import child_path_census_lines

        for _census_line in child_path_census_lines():
            print(f"install-substrate: check-only: {_census_line}")
    _write_dispatch_root_bake(agent_klabauter_root, _agent_klabauter_root_str, _resolution_class, check_only)

    agent_klabauter_lib = agent_klabauter_root / "coordinator" / "lib"
    if not agent_klabauter_lib.is_dir():
        print(
            f"install-substrate: agent-klabauter-side {agent_klabauter_lib} not found "
            f"(resolved engine root={agent_klabauter_root}).\n"
            "The agent-klabauter checkout is broken/incomplete, or repos.agent_klabauter "
            "resolves to the wrong tree. Remediation:\n"
            "  (a) confirm 'machine-local get repos.agent_klabauter' points at a real "
            "agent-klabauter checkout,\n"
            "  (b) git fetch/pull the existing agent-klabauter checkout to restore "
            "coordinator/lib/ — do not re-clone a shared working tree.",
            file=sys.stderr,
        )
        return 1

    ml_templates = plugin_root / "templates" / "machine-local"
    ml_bin = plugin_root / "templates" / "bin"
    ch_bin = agent_klabauter_lib / "claude-home"
    setup_src = plugin_root / "templates" / "setup"

    if check_only:
        _missing_required = [d for d in (ml_templates, ml_bin, ch_bin, setup_src) if not d.is_dir()]
        for required in _missing_required:
            print(f"install-substrate: check-only: missing required directory {required}", file=sys.stderr)
        if _missing_required:
            _print_check_only_family_plan(
                settings_home() / "bin", _door_engine_root(), _static_bin_family_names(agent_klabauter_root),
            )

    for required in (ml_templates, ml_bin, ch_bin, setup_src):
        if not required.is_dir():
            print(
                f"Phase 3 FATAL: required directory not found at {required}.\n"
                "Cannot lay down machine-local substrate or percolation mechanism, "
                "and downstream skills depend on it.\n"
                "The coordinator plugin install (or the agent-klabauter checkout) is "
                "broken or incomplete. Remediation:\n"
                "  (a) reinstall the coordinator plugin via the marketplace,\n"
                "  (b) verify CLAUDE_PLUGIN_ROOT resolves correctly (echo $CLAUDE_PLUGIN_ROOT),\n"
                "  (c) verify COORDINATOR_ENGINE_ROOT / repos.agent_klabauter resolves to a complete "
                "agent-klabauter checkout,\n"
                "  (d) if this is a meta-repo dev checkout, confirm the missing dir is present.",
                file=sys.stderr,
            )
            return 1

    try:
        setup_files, setup_exec_files, setup_hook_files = _load_setup_template_manifest(agent_klabauter_root)
    except SubstrateFatalError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    # --- One-time idempotent migration (C1): before mkdir-p and seed ---
    try:
        install_base = require_home("install-substrate")
    except RequireHomeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    claude_base = Path(install_base) / ".claude"
    migrate_rc = migrate_substrate_to_settings_home(claude_base, settings_home(), check_only=check_only)
    if migrate_rc != 0:
        print(
            "install-substrate: migration helper failed "
            "— resolve the conflict in the output above and re-run install",
            file=sys.stderr,
        )
        return 1

    # --- Resolve install destination ---
    settings_home_path = settings_home()
    ml_dst = settings_home_path / "machine-local"
    bin_dst = settings_home_path / "bin"
    if not check_only:
        ml_dst.mkdir(parents=True, exist_ok=True)
        bin_dst.mkdir(parents=True, exist_ok=True)

    # --- Step 2: tracked machine-local files ---
    if check_only:
        missing = [f for f in _TRACKED_ML_FILES if not (ml_dst / f).is_file()]
        for f in missing:
            print(
                f"[install-substrate] check-only: GAP: tracked machine-local file {ml_dst / f} "
                f"absent (would seed from {ml_templates / f})"
            )
        if not missing:
            print(f"[install-substrate] check: tracked machine-local files present in {ml_dst} (no-op)")
    else:
        # THE SOURCE READ IS GUARDED BEFORE ANY WRITE, and the diagnostic is
        # the one `check_only` above already emits. Neither `shutil.copyfile`
        # nor `filecmp.cmp` tolerates an absent SOURCE, so a template the
        # plugin does not track raised a bare `FileNotFoundError` naming one
        # path with no statement of what the installer wanted -- and it raised
        # it PART-WAY THROUGH the seed loop, after earlier templates had
        # already been written. The check-only path had the good diagnostic
        # and only the mutating path crashed, which is the asymmetry reported
        # from a clean macOS install (klabauter#1).
        #
        # Pre-flighting the whole set matters more than the message: the seed
        # loop is upstream of `_install_bin_resolvers` (Step 3, ~80 lines
        # below), so failing mid-loop leaves a settings-home that has been
        # written to and has no `machine-local` resolver in it. Failing before
        # the first write leaves it untouched instead, which is a state the
        # operator can retry from.
        absent_templates = [f for f in _TRACKED_ML_FILES if not (ml_templates / f).is_file()]
        if absent_templates:
            raise SubstrateFatalError(
                f"install-substrate: tracked machine-local template(s) absent in "
                f"{ml_templates}: {', '.join(absent_templates)} — the plugin checkout "
                f"does not ship them, so {ml_dst} cannot be seeded. Nothing was written; "
                f"re-run once the plugin provides these templates."
            )
        for f in _TRACKED_ML_FILES:
            src = ml_templates / f
            dst = ml_dst / f
            if not dst.is_file():
                shutil.copyfile(src, dst)
            elif not filecmp.cmp(src, dst, shallow=False):
                print(f"[machine-local] operator-customized {f} preserved; template at {src} for diff reference")

    # --- Step 2b: concern baseline files ---
    # Same guard, same reason, stated once here for 2b and 2c: these seed from
    # `<name>.example` sources that are NOT in `_TRACKED_ML_FILES`, so the
    # pre-flight above does not cover them. A missing example is reported, not
    # crashed on, and is not fatal -- unlike the tracked set, a concern
    # baseline is optional substrate and the install can complete without it.
    if not check_only and not (ml_dst / _ML_UNREAL_TOML_NAME).is_file():
        _unreal_example = ml_templates / f"{_ML_UNREAL_TOML_NAME}.example"
        if _unreal_example.is_file():
            shutil.copyfile(_unreal_example, ml_dst / _ML_UNREAL_TOML_NAME)
            print("[machine-local] installed unreal.toml baseline (schema-only; add values to unreal.local.toml)")
        else:
            print(f"[machine-local] NOTICE: {_unreal_example} absent — unreal.toml baseline not seeded")

    # --- Step 2c: seed live registry.toml on first install ---
    if not check_only:
        _seed_live_registry(ml_dst, ml_templates, plugin_root)

    # --- Step 3a: python3.cmd baked-interpreter rendering ---
    python3_cmd_resolved_bin, _python3_cmd_bake_reason = _resolve_baked_python_bin_detail()

    try:
        _install_bin_resolvers(
            ml_bin, ch_bin, bin_dst,
            check_only,
            python3_cmd_resolved_bin=python3_cmd_resolved_bin,
            python3_cmd_bake_reason=_python3_cmd_bake_reason,
        )

        # --- Step 3c-ii: settings-manifest.md ---
        manifest_src = plugin_root / "templates" / _SETTINGS_MANIFEST_FILENAME
        if manifest_src.is_file():
            _install_one(manifest_src, settings_home_path / _SETTINGS_MANIFEST_FILENAME, False, "machine-local", check_only)

        # --- Steps 3d + 3e: skipped under --setup-only ---
        if not setup_only:
            _percolation_and_path_steps(
                setup_src, setup_files, setup_exec_files, setup_hook_files,
                install_base, bin_dst, check_only,
            )

        # --- Step 3f: hardware concern baseline ---
        if not check_only and not (ml_dst / _ML_HARDWARE_TOML_NAME).is_file():
            shutil.copyfile(ml_templates / f"{_ML_HARDWARE_TOML_NAME}.example", ml_dst / _ML_HARDWARE_TOML_NAME)
            print("[machine-local] installed hardware.toml baseline (schema-only; values written by detect-hardware.sh)")

        # --- Step 3g: register hardware concern ---
        if not check_only:
            _register_hardware_concern_if_seeded(ml_dst, plugin_root)

        # --- Step 3h: hardware audit ---
        _run_hardware_audit(check_only)

        # --- Step C10a: retired whoami residue removal ---
        rc = _c10a_steps(
            install_base, settings_home_path, plugin_root, bin_dst, check_only,
        )
        if rc != 0:
            return rc

        # --- Step C10b: settings-home seed-wiki population ---
        _install_seed_wikis(plugin_root, settings_home_path, check_only)

        # --- Step C10b-ii: agent-klabauter-sourced seed-wiki sibling leg (DR-290 form 2) ---
        _install_agent_klabauter_seed_wiki_page(agent_klabauter_root, settings_home_path, check_only)
        _install_agent_klabauter_guard_routes_folder(agent_klabauter_root, settings_home_path, check_only)

        if setup_only:
            seeded_verb = "would be seeded" if check_only else "seeded"
            if _is_windows_shell():
                print(
                    f"[install-substrate] --setup-only: forwarders {seeded_verb}, but {bin_dst} "
                    "was NOT added to the Windows user PATH (that step only runs in the full "
                    "install). Bare-name coordinator CLI invocation will not resolve until "
                    "you run the full install: "
                    "python3 -m coordinator_core.install.substrate (same env, without --setup-only).",
                    file=sys.stderr,
                )
            else:
                print(f"[install-substrate] --setup-only: machine-local substrate {seeded_verb}; skipping fnm/Windows machine-env steps")
            return 0

        _fnm_step(check_only)

        if not _is_windows_shell():
            if os.name == "nt":
                print(
                    f"[install-substrate] WARNING: Windows PATH integration skipped — "
                    f"os.name is 'nt' but OSTYPE/OS did not identify a Windows shell. "
                    f"{bin_dst} will not be on PATH; bare-name CLI invocation will fail. "
                    "Set OS=Windows_NT (or OSTYPE=msys/cygwin) and re-run install.",
                    file=sys.stderr,
                )
            return 0

        _windows_health_steps(bin_dst, check_only)
    except SubstrateFatalError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    return 0


def _resolve_agent_cmd_dest_collisions(agent_helper_target_map: "dict[str, str]") -> "dict[str, str]":
    """Resolve `.cmd`-destination-name collisions among installed
    agent-helper forwarder names into a definite installed-name ->
    cmd-dest-name map, ONE entry per WINNING installed name — a losing name
    gets no `.cmd` written for it at all.

    ``_agent_cmd_dest_name`` strips the installed name's own extension, so
    two installed names can collapse onto the same destination filename —
    e.g. ``render-handoff-tracker`` and ``render-handoff-tracker.js`` both
    map to ``render-handoff-tracker.cmd``. Under the retired copy-gated
    ``.cmd`` leg this collision was latent (usually only one side had a
    source-tree `.cmd` twin to copy). Unconditional generation (every
    forwarder now gets a `.cmd` — see ``_write_agent_cmd_forwarder``'s
    docstring) turns it ACTIVE: whichever name happened to sort last in the
    installer's own ``sorted(agent_helper_target_map.items())`` loop
    silently won, last-write-wins and installer-iteration-order-dependent —
    verified against the live tree: a handful of real collisions, all
    ``<name>`` vs ``<name>.js`` pairs where the ``.js`` name sorted last.
    (The exact entry count drifts as concurrent sessions add CLIs to
    ``coordinator/bin/`` — not pinned here; re-derive it from disk if it
    matters.) See
    cross-repo/inbox/2026-07-23-claude-central-em-cmd-forwarder-install-break.md.

    Deterministic precedence: the non-``.js`` name wins over a ``.js``
    twin — this repo's query/read layer went fully native 2026-07-22 (the
    de-node cutover; see project CLAUDE.md § Runtime conventions), so
    wherever a `.js` CLI and a non-`.js` sibling both resolve to the same
    installed slot, the `.js` one is the legacy side. Any collision NOT
    resolvable by that rule (zero or more than one non-``.js`` candidate in
    the group) is a ``SubstrateFatalError`` at install time — a new
    colliding pair must never land as a silent overwrite; it needs an
    explicit PM ruling extending this precedence.
    """
    by_dest: "dict[str, list[str]]" = defaultdict(list)
    for name in agent_helper_target_map:
        by_dest[_agent_cmd_dest_name(name)].append(name)

    resolved: "dict[str, str]" = {}
    for dest, names in sorted(by_dest.items()):
        if len(names) == 1:
            resolved[names[0]] = dest
            continue
        non_js = [n for n in names if not n.endswith(".js")]
        if len(non_js) == 1:
            resolved[non_js[0]] = dest
            continue
        raise SubstrateFatalError(
            "install-substrate: agent-helper .cmd destination collision at "
            f"{dest!r} among installed names {sorted(names)!r} -- the "
            "non-.js-wins precedence rule does not resolve this pairing "
            "(zero or multiple non-.js candidates).\n"
            "Remediation: rename one of the colliding CLIs in "
            "coordinator/bin/ so their installed names no longer collapse "
            "onto the same .cmd filename, or get a PM ruling extending the "
            "precedence rule in _resolve_agent_cmd_dest_collisions -- see "
            "cross-repo/inbox/2026-07-23-claude-central-em-cmd-forwarder-install-break.md."
        )
    return resolved


# `_CH_FAMILY_FILES` and `_RM_FAMILY_FILES` are sourced from AGENT-KLABAUTER'S OWN
# tree (`coordinator/lib/claude-home/` and `coordinator/lib/resolve-agent-klabauter/`
# respectively) — NOT DoE's `templates/bin/` — so they are out of scope for
# `coordinator/lib/bin-templates-manifest.py` (C12) by construction and stay
# hand-maintained here. See that manifest's own negative-spec for why. The
# `_ML_FAMILY_FILES` / `_ML_EXPLICIT_FILES` / `_PLATFORM_LOCALIZE_FILES`
# tuples that USED to live here (all three sourced from `ml_bin`, DoE's
# `templates/bin/`) are now declared in that manifest instead — see
# `_load_bin_templates_manifest` above and `_install_bin_resolvers` below.
# On Windows `_write_static_family_door_only_images` adds a door-only
# `claude-home.exe` beside the `.cmd` and the extensionless shim, and this
# family stays the sole writer of those two. `"claude-home"` (the POSIX shim)
# and `"_claude_home.py"` (the implementation) are also the sweep-protection
# membership `_static_bin_family_names()` provides against
# `_sweep_orphaned_agent_helpers`.
_CH_FAMILY_FILES = (
    ("claude-home", True), ("_claude_home.py", False), ("claude-home.cmd", False),
)
# rm_family writes this one name per dir; kept as its own tuple purely for
# uniformity with the constant above (it's also independently excluded
# from the sweep by its leading underscore, same as the derivation scan's
# own exclusion — see `_derive_agent_helper_target_map`).
_RM_FAMILY_FILES = ("_resolve_agent_klabauter.py",)


def rm_family_names(engine_root: "Path") -> "tuple[str, ...]":
    """The installed resolver-shim filename(s) for ``engine_root``, found by
    shape via ``_live_source_tree_resolver`` so a renamed (published) tree
    yields its renamed shim. Empty when no resolver is found: never falls
    back to ``_RM_FAMILY_FILES`` or ``_AGENT_RESOLVER_MODULE``, which spell
    the pre-rename name.
    """
    resolver = _live_source_tree_resolver(Path(engine_root))
    return (resolver.name,) if resolver is not None else ()


def rm_family_not_found_message(engine_root: "Path") -> str:
    """The single FAIL line for an engine root with no resolver shim by shape."""
    return (
        f"no single coordinator/lib/resolve-*/_resolve_*.py under engine root "
        f"{Path(engine_root)}; resolver shim cannot be verified"
    )


def _static_bin_family_names(agent_klabauter_root: "Optional[Path]" = None) -> "frozenset[str]":
    """Complete set of filenames `_install_bin_resolvers` installs into
    `bin_dst` this run from a STATIC source —
    i.e. every family except the dynamically-derived agent-helper
    forwarders (whose membership varies with `coordinator/bin/`'s current
    listing and is supplied separately by the caller). Sourced from
    `coordinator/lib/bin-templates-manifest.py`'s
    `ML_FAMILY_FILES`/`ML_EXPLICIT_FILES`/`PLATFORM_LOCALIZE_FILES` groups
    (the same manifest `_install_bin_resolvers`'s write loops read) plus the
    `_CH_FAMILY_FILES`/`_RM_FAMILY_FILES` constants above, so it cannot
    drift out of sync with what a given run actually writes.

    `agent_klabauter_root`: resolved via `_resolve_bin_templates_manifest_root()`
    (co-located rung first, zero subprocess/env dependency on this repo's
    own checkout) when the caller doesn't already have one on hand — see
    that resolver's docstring. `_install_bin_resolvers` passes its own
    already-resolved `agent_klabauter_root_resolved` explicitly instead of paying
    for a second resolution.

    This is the completeness half of `_sweep_orphaned_agent_helpers`'s
    provenance check: a marker-carrying file is an orphan only if its name
    is absent from BOTH this static set AND the current agent-helper maps.
    Without this, a DoE-owned/other-family file that happens to also carry
    a launcher marker (``platform-localize.cmd`` and
    ``resolve-coordinator-clone.cmd`` both do, on the live tree — they were
    generated by the same ``gen-launcher-shim.py`` tool as every CLI in
    ``coordinator/bin/``) reads as an orphan under a check that only
    consults the agent-helper maps, and gets deleted — exactly the
    far-worse-bug shape the sweep exists to avoid.
    """
    root = agent_klabauter_root if agent_klabauter_root is not None else _resolve_bin_templates_manifest_root()
    manifest = _load_bin_templates_manifest(root)
    names: "set[str]" = set()
    names.update(e.name for e in manifest.install_bin_resolvers_entries())
    names.update(f for f, _ in _CH_FAMILY_FILES)
    names.update(rm_family_names(root))
    return frozenset(names)


# AC18 — general install-time prune (second instance of the class flagged in
# cross-repo/archive/2026-07-23-claude-central-em-cmd-forwarder-install-break.md,
# first instance mint-deliverable-id.sh.cmd; this one is the
# platform-localize.sh directory bug's generalization, see this chunk's
# uninstall_legs.py fix above). `_sweep_orphaned_agent_helpers` already
# solves this for the DYNAMIC agent-helper family (marker-content
# provenance), but a STATIC-family rename (e.g. the 2026-07-22
# platform-localize.sh -> {.py,.cmd} rename) leaves an orphan with no
# `_AGENT_FORWARDER_MARKER`/`_AGENT_CMD_FORWARDER_MARKER`/`_LEGACY_CMD_MARKER`
# to key off, so that sweep correctly leaves it alone. Fixing every future
# rename by hand-adding a literal to a legacy-name tuple (uninstall_legs.py's
# `coord_bin_names`, or `_static_bin_family_names`) is exactly the growing-
# literal-list failure mode this prune exists to end.
#
# Provenance guard, per PM ruling (F8): a manifest THIS installer itself
# writes and reads back, not "present in bin_dst" and not a name-shape
# heuristic. Each real (non-check-only) run persists the CURRENT complete
# write-set (`_static_bin_family_names() | derived agent-helper names`) to
# `_BIN_MANIFEST_FILENAME` in `bin_dst`. On the NEXT run, any name recorded
# in the PREVIOUS manifest that is no longer in the current write-set is a
# renamed/retired orphan THIS installer put there — and only such a name is
# eligible for removal. A dotfile is excluded from every other sweep in this
# module by convention (see `_sweep_orphaned_agent_helpers`'s leading-`.`
# skip), so the manifest itself is never mistaken for a prune candidate. An
# operator's own file sharing `bin_dst` was never in a prior manifest and is
# therefore never touched, however its name shapes up.
_BIN_MANIFEST_FILENAME = ".coordinator-bin-manifest.json"


def _read_bin_manifest(bin_dst: Path) -> "frozenset[str]":
    """Names this installer wrote into `bin_dst` as of its last real
    (non-check-only) run. Absent/unreadable/malformed manifest reads as
    empty -- the prune below then removes nothing, which is always the safe
    direction (a missing manifest must never manufacture deletions)."""
    manifest_path = bin_dst / _BIN_MANIFEST_FILENAME
    if not manifest_path.is_file():
        return frozenset()
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return frozenset()
    names = data.get("names") if isinstance(data, dict) else None
    if not isinstance(names, list):
        return frozenset()
    return frozenset(n for n in names if isinstance(n, str))


def _write_bin_manifest(bin_dst: Path, names: "frozenset[str]") -> None:
    manifest_path = bin_dst / _BIN_MANIFEST_FILENAME
    manifest_path.write_text(
        json.dumps({"names": sorted(names)}, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


def _prune_orphaned_static_bin_names(
    bin_dst: Path, current_names: "frozenset[str]", check_only: bool
) -> None:
    """Removes any file this installer's OWN prior manifest recorded that
    this run's `current_names` no longer includes (a renamed/retired
    static-family or agent-helper name) -- making renames self-cleaning with
    no growing hardcoded literal list. Never touches a file absent from the
    prior manifest, regardless of its name -- that is the provenance guard
    against deleting an operator's own file that happens to share the
    directory (AC18)."""
    if not bin_dst.is_dir():
        # WRITE_SURFACE clause 14 (`_CLAUSE_PRUNE_ORPHANED_STATIC`): the
        # destination doesn't exist yet — "never got there", not "resolved
        # to nothing" — so no journal row for this run (see the matching
        # note in `_sweep_orphaned_agent_helpers`).
        return
    previous_names = _read_bin_manifest(bin_dst)
    pruned: "list[WriteSurfaceEntry]" = []
    for name in sorted(previous_names - current_names):
        target = bin_dst / name
        if not target.is_file():
            continue
        if check_only:
            print(f"[install-substrate] would: prune orphaned coordinator bin file {name} ({target})")
            continue
        blocked = _refuse_machine_mutation(
            str(target), what=f"prune orphaned coordinator bin file {name}", check_temp_path=False,
        )
        if blocked:
            print(f"[install-substrate] REFUSED: {blocked}", file=sys.stderr)
            continue
        try:
            target.unlink()
            pruned.append(WriteSurfaceEntry(kind="file-path", path=str(target), effect="delete"))
            print(f"[install-substrate] pruned orphaned coordinator bin file {name} ({target})")
        except OSError as exc:
            print(f"[install-substrate] WARNING: failed to prune orphaned bin file {target}: {exc}", file=sys.stderr)
    if not check_only:
        # A guard-refused or failed-unlink entry never lands in `pruned` —
        # only entries actually removed are journaled (clause 14 contract).
        resolution_journal.record_resolution(_WRITER_ID, _CLAUSE_PRUNE_ORPHANED_STATIC, pruned)
        _write_bin_manifest(bin_dst, current_names)


def _unblock_files(paths: "list[Path]") -> None:
    """Delete the ``Zone.Identifier`` alternate data stream on every path in
    ``paths`` (C7b, ruled IN on the parent plan's spine row and relayed to
    this baton as AC14). Caller is required to have already checked
    ``_refuse_machine_mutation`` -- this function performs no consent gating
    of its own and unconditionally attempts the mutation.

    Best-effort: a file that carries no ``Zone.Identifier`` stream (measured
    true for every ``.ps1`` on this box's ``~/.claude`` sync path -- see the
    plan's Problem section) has nothing to delete, so a missing stream is a
    harmless no-op, not an error, swallowed rather than escalated into a
    failed install: the artifact this pass emitted is unaffected either way,
    and the POST-emission policy-gate verification that follows is what
    actually decides whether the ``.ps1`` legs survive."""
    if not paths:
        return
    for p in paths:
        try:
            os.remove(f"{p}:Zone.Identifier")
        except OSError:
            pass  # no ADS present -- the common case, a no-op, not an error


# GRAVESTONE -- `_emit_and_verify_ps1_forwarders`, `_PS1_POLICY_STATUS_FILENAME`,
# `_ps1_policy_status_path`, `_ps1_policy_repair_message`, `_write_ps1_policy_status`,
# `_report_ps1_policy_gate_skip`, and `_handle_ps1_gate_verdict`
# (deleted 2026-08-29, docs/plans/2026-08-26-every-forwarder-that-can-reach-the-door-
# does.md C12; DR-365 condemns both managed launcher classes).
#
# This block emitted, execution-policy-verified, and durably recorded
# the `.ps1` leg of the second managed launcher class. Per DR-365 every
# `coordinator/bin` name gets the one native door image now (see
# `_write_agent_helper_forwarders`); with nothing left to emit `.ps1`
# launchers, `policy_gate.py` -- whose only caller this block was --
# is deleted alongside it (see that module's own removal note) rather
# than left to gate a class of launcher this repo no longer writes.


def _write_python_bin_sidecar(bin_dst: Path, python3_cmd_resolved_bin: str) -> None:
    """Write ``<settings-home>/bin/.python-bin`` with the resolved interpreter.

    AC6's durable half (docs/plans/2026-08-16-registry-read-stops-costing-a-process.md).
    The in-file ``__PYTHON_BIN__`` bake the static families now receive is NOT
    durable: coordinator-content-repo's ``coordinator/hooks/scripts/_bin_impl_drift.py`` sweep
    byte-copies template content verbatim on a genuine template change and
    performs no re-bake, so it overwrites that substitution. This sidecar is the
    durable surface precisely because the sweep only iterates DoE's own
    ``templates/bin/`` and never touches a generated file outside it.

    Negative spec: writes only when the content would change, so a second
    consecutive install stays a byte-level no-op (AC2). Skipped entirely when
    the interpreter did not resolve — on non-Windows hosts that is the normal
    case (there is no ``.cmd`` rung and ``_resolve_baked_python_bin`` returns
    ``""``), and confirming that the POSIX forwarder reads the path the Windows
    shim writes is AC5m's, tracked in the debt backlog rather than assumed here.
    The shim's own first-run probe still writes this file; install writing it
    removes the one cold resolution a fresh or freshly-swept box would pay.
    """
    if not python3_cmd_resolved_bin:
        return
    sidecar = bin_dst / ".python-bin"
    eol = "\r\n" if os.name == "nt" else "\n"
    payload = (python3_cmd_resolved_bin + eol).encode("utf-8")
    try:
        if sidecar.is_file():
            existing = sidecar.read_bytes().decode("utf-8", "replace").strip()
            if existing == python3_cmd_resolved_bin:
                return
    except OSError:
        pass
    atomic_write_bytes(sidecar, payload, preserve_mode=True)


def _published_only_cli_map(
    engine_root: "Optional[Path]",
    agent_helper_target_map: "dict[str, str]",
    static_family_names: "frozenset[str]",
    withheld_names: "frozenset[str]" = frozenset(),
) -> "dict[str, str]":
    """Installed-name -> target map for CLIs the engine ships under a name the
    generator's own ``coordinator/bin/`` does not carry: the publish-time
    rename targets (a bin family's published spelling differs from the generator's own).
    The shipped corpus names the published spelling, so the engine on disk is
    the oracle -- no rename table is read. Empty when the engine root is the
    generator itself or carries no ``coordinator/bin/``."""
    if engine_root is None:
        return {}
    engine_bin = Path(engine_root) / "coordinator" / "bin"
    if not engine_bin.is_dir():
        return {}
    return {
        name: target
        for name, target in _derive_agent_helper_target_map(engine_bin).items()
        if name not in agent_helper_target_map
        and name not in static_family_names
        and name not in withheld_names
    }


def _installed_resolver_module(bin_dst: Path) -> str:
    """The stem of the ``_resolve_*.py`` module installed in ``bin_dst``.

    Several installed (a dual-tree box) is resolved to the running image's own
    spelling when present; otherwise it is ambiguous and raises ``FileNotFoundError``.
    An empty ``bin_dst`` returns the running image's spelling: only a caller
    that installs no resolver of its own reaches here, and
    ``_install_bin_resolvers`` always passes the stem it installed.
    """
    stems = sorted(p.stem for p in bin_dst.glob("_resolve_*.py"))
    if not stems or _AGENT_RESOLVER_MODULE in stems:
        return _AGENT_RESOLVER_MODULE
    if len(stems) == 1:
        return stems[0]
    raise FileNotFoundError(
        f"no unambiguous _resolve_*.py resolver installed in {bin_dst} "
        f"(found: {stems})"
    )


def _write_agent_helper_forwarders(
    agent_helper_target_map: "dict[str, str]",
    bin_dst: Path,
    check_only: bool,
    *,
    engine_root: "Optional[Path]" = None,
    resolver_module: "Optional[str]" = None,
    static_family_names: "frozenset[str]" = frozenset(),
    withheld_names: "frozenset[str]" = frozenset(),
    publisher_only_names: "frozenset[str]" = frozenset(),
    publisher_only_launchable: "frozenset[str]" = frozenset(),
) -> "list[WriteSurfaceEntry]":
    """Step 3b's forwarder-write loop proper, extracted out of
    ``_install_bin_resolvers`` so a second caller (the missing-forwarder
    self-heal path — ``coordinator_core.install.forwarder_self_heal``) can
    write the SAME forwarder bodies through the SAME writer
    (``_write_agent_forwarder``, or ``_cut_over_to_native_door`` for a
    door-eligible name) without a second, drift-prone implementation.
    ``_write_agent_cmd_forwarder``, this docstring's former second writer,
    is deleted (91771f631d, "the cmd forwarder dies") — every name gets the
    native door image or the bare-Python forwarder now, never a ``.cmd``.

    Pure refactor of ``_install_bin_resolvers``'s Step 3b body — same two
    maps in, same per-entry writer calls, same ``WriteSurfaceEntry`` list
    out. Deliberately does NOT call
    ``resolution_journal.record_resolution`` itself: that call is an
    install-RUN concept (it journals into a run-scoped path from
    ``RESOLUTION_JOURNAL_ENV_VAR`` for ``receipt.build_receipt`` to read
    back), and the self-heal caller is not an install run — it has no
    receipt to contribute to. ``_install_bin_resolvers`` still performs
    that journal call itself, at the original call site, using this
    function's return value; behaviour there is unchanged.

    Also deliberately excludes ``_sweep_orphaned_agent_helpers``,
    platform-localize, and the ml/ch families — none of those are
    forwarder-loop concerns. Callers needing those must still go through
    ``_install_bin_resolvers``/``run()``. (Formerly also excluded the
    ``.ps1`` leg, ``_emit_and_verify_ps1_forwarders``/
    ``_handle_ps1_gate_verdict`` — DR-365 condemned that leg outright and
    C12 deleted both writers; see their gravestones above. Its exclusion
    reason survives only as history: it spawned ``powershell.exe`` for its
    execution-policy gate, out of scope for a self-heal path that must
    never spawn a subprocess.)

    Concurrency: ``_write_agent_forwarder`` writes via a plain in-place
    ``Path.write_text`` (see its docstring),
    not atomic-temp-and-rename, so two writers racing the SAME destination
    can interleave and leave a torn file a concurrent reader (a peer
    session executing that forwarder, or `forwarder_self_heal`'s own
    writer) can observe mid-write. `forwarder_self_heal.py` already takes
    `coordinator_core.locked_write.held_lock` on this same `bin_dst`
    before calling this writer directly; this, the full-installer caller
    of the identical writer, previously took no lock at all --
    a real install run (which a human can trigger by hand at any moment
    per CLAUDE.md § Load norm, alongside a dozen concurrent sessions'
    session-boot self-heal) raced the self-heal path and any concurrent
    installer run on every entry. Mirrors that same lock here, scoped to
    the write loop only -- `check_only` mode never writes and is left
    unlocked (pure read/compare, safe to race). A `LockTimeout` here
    propagates (unlike self-heal's silent best-effort swallow): this is
    the fail-loud installer path, not a best-effort session-boot heal.

    ONE ENTRYPOINT PER PLATFORM (PM ruling 2026-08-29). EVERY name in
    ``agent_helper_target_map`` gets the native door image via
    ``_cut_over_to_native_door`` -- no eligibility gate, no per-name
    exception list, and no ``.cmd`` written for any name, ever.
    ``_write_agent_cmd_forwarder`` is deleted; this loop had been its last
    installer-side caller.

    WHY THE ELIGIBILITY GATE WENT. This loop previously cut over only names
    in ``door_eligible_names`` (the warm-load allowlist) and left every other
    name on a ``.py``/``.cmd`` pair. That was not a preference -- it was
    forced: a door image whose name was absent from the allowlist got a
    blanket ``-32603`` back from ``invoke.from_argv``, which
    ``door_core.c :: is_provably_undispatched`` cannot classify as safe to
    re-run, so the door refused with ``-32004`` instead of running the name
    cold, and the invocation FAILED. The allowlist was acting as an
    entrypoint-existence boundary. ``ipc.ENTRYPOINT_NOT_WARM_LOADABLE_ERROR``
    (-32007) fixes that at the root: the refusal is now provably
    undispatched, the door falls through to that name's own cold CLI, and
    warm-loadability goes back to being purely an optimization question.
    So the gate has nothing left to protect and the ~46ms-per-call
    interpreter trampoline it protected is gone with it.

    ``static_family_names`` -- names a static bin family already owns (e.g.
    ``ch_family``'s ``claude-home``), passed to ``_cut_over_to_native_door``
    so it can return its ``_STATIC_FAMILY_ALREADY_SERVED`` sentinel for them.
    This loop MUST check for that sentinel before falling through to the
    Python-pair write below -- see ``_cut_over_to_native_door``'s own
    docstring for why ``None`` alone can no longer stand for "write
    nothing here". Defaults to the empty set, so a caller that never opts in
    (the self-heal path, which does not import or pass this) keeps its prior
    behaviour unchanged. Currently every name this set could exempt is still
    listed in ``_AGENT_HELPER_RESERVED_NAMES`` and therefore never reaches
    ``agent_helper_target_map`` in the first place -- this parameter is inert
    until that reservation is lifted, by design (DR-365, ruling 2).

    ``engine_root`` stays a ``None``-defaulted keyword-only parameter for the
    self-heal caller. A name whose cutover returns ``None`` -- a root
    carrying no engine stamp, so there is no door to install -- falls through
    to the bare Python forwarder. NOTE that on Windows this fallback is NOT
    bare-name resolvable on its own (no ``.cmd``, and PATHEXT does not rank
    an extensionless file); an unstamped root is a broken install, and
    ``_write_native_door_forwarder`` already prints the stamp-the-root
    remediation per name.

    The complete set actually written this run is persisted to the native-
    forwarder manifest (``_write_native_forwarder_manifest``) so
    ``_sweep_orphaned_agent_helpers`` never mistakes a freshly-cut-over
    image for an orphan -- see that function's condition 0. Manifest write
    is skipped when ``engine_root`` is ``None`` (the self-heal caller, or
    any other caller that never opted into native writing) so as to never
    clobber a REAL install run's manifest with an empty one.
    """
    native_written: "set[str]" = set()
    published_only = _published_only_cli_map(
        engine_root, agent_helper_target_map, static_family_names, withheld_names,
    )

    # PER-NAME FAILURE MUST NOT EXIT 0 SILENTLY (state/bug-backlog/2026-08-30-
    # install-substrate-exits-0-after-failing-45f4d5390b68.yaml). Measured live
    # 2026-08-30: a door-image write raising `PermissionError` (WinError 32,
    # `install_named_forwarder`'s `os.link`/`shutil.copy2` fallback hitting a
    # mapped .exe) propagated out of this loop uncaught, and the run that
    # reached that name went unreported as a failure — the actual cause was
    # fixed separately at 652b830146, but the exit-code contract was not: any
    # future per-name failure here (a different lock, a permissions change, a
    # full disk) is swallowed the same way. Per-name tolerance is legitimate
    # (one bad name should not abort every name after it in `sorted()` order),
    # so each name's write is caught individually here rather than left to
    # propagate — but the run as a whole must still fail loud. `failed`
    # collects (name, exc) pairs; a non-empty `failed` after the loop raises
    # `SubstrateFatalError`, which `run()`/`main()` already turn into exit 1
    # (see their own `except SubstrateFatalError` clauses) — no new exit path.
    #
    # The per-name catch is `OSError` only: a door-build failure
    # (`DoorInstallError`, or a compile failure's `SystemExit`) is absorbed one
    # level down in `_write_native_door_forwarder`, which degrades the name onto
    # its Python path and records the degrade durably. The door-source hoist
    # below catches all three itself because it has no per-name inner catch.
    failed: "list[tuple[str, BaseException]]" = []
    from coordinator_core.install import door_install
    _PER_NAME_DEGRADE_EXCEPTIONS = (OSError,)

    agent_helper_resolved: "list[WriteSurfaceEntry]" = []
    # One loop body for both modes: `check_only` never writes, so it runs
    # unlocked and skips the door hoist; a real run holds the lock throughout.
    lock = (
        contextlib.nullcontext()
        if check_only
        else held_lock(bin_dst, holder_label="install-substrate-forwarders")
    )
    with lock:
        # HOIST install_door OUT OF THE PER-NAME LOOP (C5 part b). Every
        # name's own `install_named_forwarder` used to call `install_door`
        # itself -- idempotent, but not free: a content check of the door
        # image plus (on a stale/absent install) an unlink-then-relink, once
        # per name, 445 times per install. Installed ONCE here, under the
        # same lock the loop already holds, and threaded down as `source=`
        # so every name links against this one resolved path instead of
        # re-resolving it. A failure here (no compiler, degraded root)
        # leaves `door_source` `None`; each name's own call then falls back
        # to calling `install_door` itself and degrades exactly as before --
        # this is a perf hoist, never a new failure mode.
        door_source: "Optional[Path]" = None
        cutover_root = engine_root
        if engine_root is not None and not check_only:
            try:
                door_source = door_install.install_door(bin_dst, engine_root, check_only=False)
            except door_install.DoorRouteDeclined:
                # `py` route or a Smart App Control block: no native image for any
                # name, and one a prior install left would outrank the Python pair.
                cutover_root = None
                door_install.retire_native_images(bin_dst, {*published_only, *agent_helper_target_map})
            except (OSError, door_install.DoorInstallError, SystemExit):
                door_source = None
        for f, target in sorted({**published_only, **agent_helper_target_map}.items()):
            try:
                if f in BYTE_COPIED_BIN_SOURCES and (bin_dst / f).exists():
                    # Step 3.5b owns a byte-copied body; this loop only seeds
                    # the name when absent and never overwrites a present one.
                    agent_helper_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(bin_dst / f)))
                    continue
                if _is_publisher_only_name(f, target, publisher_only_names):
                    if not check_only:
                        _retire_door_images(bin_dst, {f})
                        door_install.remove_stale_named_forwarder(bin_dst, f)
                    if not _is_publisher_only_name(f, target, publisher_only_launchable):
                        if not check_only:
                            _unlink_bare_leftover(bin_dst, f)
                        continue
                    py_dst = bin_dst / f
                    if resolver_module is None:
                        resolver_module = _installed_resolver_module(bin_dst)
                    _write_agent_forwarder(
                        f, py_dst, check_only, target=target,
                        resolver_module=resolver_module,
                    )
                    agent_helper_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(py_dst)))
                    continue
                if engine_root is not None:
                    published = door_install.renamed_script(engine_root, f)
                    if published is not None:
                        if sys.platform == "win32":
                            if not check_only:
                                _retire_door_images(bin_dst, {f})
                                door_install.remove_stale_named_forwarder(bin_dst, f)
                                _unlink_bare_leftover(bin_dst, f)
                            continue
                        target = published
                native_dst = _cut_over_to_native_door(
                    f, bin_dst, check_only, engine_root=cutover_root,
                    static_family_names=static_family_names, source=door_source,
                )
                if native_dst is _STATIC_FAMILY_ALREADY_SERVED:
                    continue
                if f in published_only and not isinstance(native_dst, Path):
                    continue
                if native_dst is _NO_LAUNCHER_FOR_THIS_NAME:
                    # Off PATH entirely is the intended end state -- writing
                    # the Python pair here is what put an unexecutable
                    # extensionless file on Windows for 14 names.
                    continue
                if native_dst is not None:
                    agent_helper_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(native_dst)))
                    native_written.add(f)
                    continue
                py_dst = bin_dst / f
                if resolver_module is None:
                    resolver_module = _installed_resolver_module(bin_dst)
                _write_agent_forwarder(
                    f, py_dst, check_only, target=target,
                    resolver_module=resolver_module,
                )
                agent_helper_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(py_dst)))
            except _PER_NAME_DEGRADE_EXCEPTIONS as exc:
                failed.append((f, exc))

    if engine_root is not None and not check_only:
        _write_native_forwarder_manifest(bin_dst, native_written)

    _report_agent_helper_forwarder_summary(agent_helper_target_map, failed)
    _raise_if_agent_helper_forwarders_failed(
        failed, agent_helper_target_map, check_only=check_only, agent_helper_resolved=agent_helper_resolved,
    )

    return agent_helper_resolved


def _raise_if_agent_helper_forwarders_failed(
    failed: "list[tuple[str, BaseException]]",
    agent_helper_target_map: "dict[str, str]",
    *,
    check_only: bool,
    agent_helper_resolved: "list[WriteSurfaceEntry]",
) -> None:
    """Shared summary-then-raise for `_write_agent_helper_forwarders`'s two
    branches, which previously duplicated this block with only the message
    text differing. No-op when `failed` is empty."""
    if not failed:
        return
    names = ", ".join(name for name, _exc in failed)
    if check_only:
        raise SubstrateFatalError(
            f"install-substrate: check failed: {len(failed)} agent-helper forwarder(s) "
            f"could not be checked ({names})"
        )
    raise SubstrateFatalError(
        f"install-substrate: {len(failed)} agent-helper forwarder(s) could not be "
        f"written ({names}); {len(agent_helper_resolved)} of {len(agent_helper_target_map)} "
        "written this run. See stderr above for the per-name error(s)."
    )


def _report_agent_helper_forwarder_summary(
    agent_helper_target_map: "dict[str, str]", failed: "list[tuple[str, BaseException]]",
) -> None:
    """Prints the written/failed summary line for the agent-helper forwarder
    write loop, so the difference between "every name landed" and "some
    names silently did not" is visible in the run's own output regardless of
    whether the caller goes on to fail loud over it (state/bug-backlog/
    2026-08-30-install-substrate-exits-0-after-failing-45f4d5390b68.yaml).

    Deliberately NOT gated on ``failed`` being non-empty — the all-clear case
    prints too, so "no summary line" is never itself evidence of success; a
    run that crashed before reaching this call is visibly missing the line
    rather than silently indistinguishable from a clean one."""
    total = len(agent_helper_target_map)
    written = total - len(failed)
    if failed:
        print(
            f"[install-substrate] agent-helper forwarders: {written} written, "
            f"{len(failed)} FAILED of {total}",
            file=sys.stderr,
        )
        for name, exc in failed:
            print(f"[install-substrate]   FAILED {name}: {exc}", file=sys.stderr)
    else:
        print(f"[install-substrate] agent-helper forwarders: {written} written, 0 failed of {total}")


def _live_source_tree_resolver(live_source_root: Path) -> "Optional[Path]":
    """The live source tree's own resolver module, found by SHAPE rather than
    by name.

    ``percolate``'s rename map rewrites both the directory and the module
    basename on publish, so neither spelling is a constant this module can
    hardcode and still have work from both trees -- the running image knows
    only its OWN spelling (``_AGENT_RESOLVER_MODULE``), which is precisely the
    wrong one when the running image is the mirror and the tree being scanned
    is the source. The shape is stable across every rename: one
    ``coordinator/lib/resolve-*/`` directory holding one ``_resolve_*.py``.

    Returns ``None`` -- never raises, and never guesses -- when the tree does
    not present exactly that shape. The caller treats that as "this box has
    nothing extra to install", which is the same no-op as a single-tree box.
    """
    lib = live_source_root / "coordinator" / "lib"
    if not lib.is_dir():
        return None
    found = sorted(
        candidate
        for family in sorted(lib.glob("resolve-*"))
        if family.is_dir()
        for candidate in sorted(family.glob("_resolve_*.py"))
    )
    return found[0] if len(found) == 1 else None


def _publisher_only_names(
    live_root: Path, attr: str = "PUBLISHER_ONLY_TARGETS",
) -> "frozenset[str]":
    """The live source tree resolver's own ``PUBLISHER_ONLY_TARGETS`` (on-disk
    filenames): CLIs no mirror-baked engine can serve. Empty when the tree has
    no single resolver or the resolver declares none."""
    resolver_src = _live_source_tree_resolver(live_root)
    if resolver_src is None:
        return frozenset()
    spec = importlib.util.spec_from_file_location(
        f"_publisher_only_probe_{resolver_src.stem}", resolver_src,
    )
    if spec is None or spec.loader is None:
        return frozenset()
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return frozenset(getattr(module, attr, ()))


def _is_publisher_only_name(
    name: str, target: str, publisher_only_names: "frozenset[str]",
) -> bool:
    """True when the installed ``name`` / on-disk ``target`` is a member of the
    resolver's ``PUBLISHER_ONLY_TARGETS`` (bare or ``.py`` spelling)."""
    return bool(
        publisher_only_names
        and {name, f"{name}.py", target} & publisher_only_names
    )


def _door_leg_target_map(
    agent_helper_target_map: "dict[str, str]", agent_klabauter_root_resolved: Path,
) -> "dict[str, str]":
    """``agent_helper_target_map`` minus the publisher-only names, on a dual-tree
    box. A door image is cut against the running (mirror) engine root, which can
    never serve those names, so they belong to the live-source-tree leg."""
    live_source_root = engine_source_root()
    if not live_source_root or Path(live_source_root) == agent_klabauter_root_resolved:
        return agent_helper_target_map
    publisher_only = _publisher_only_names(Path(live_source_root))
    return {
        name: target
        for name, target in agent_helper_target_map.items()
        if name not in publisher_only and target not in publisher_only
    }


def _unlink_bare_leftover(bin_dst: Path, name: str) -> None:
    """Remove `<bin>/<name>` for a name that gets no launcher. On Windows the named
    forwarder path is `<name>.exe`, so an extensionless leftover (a hard-linked door
    image, an earlier live-tree forwarder) survives `remove_stale_named_forwarder`."""
    try:
        (bin_dst / name).unlink()
    except OSError:
        pass


_SUPERSEDED_DOE_BIN_LAUNCHERS = (
    "coordinator-settings-home",
    "coordinator-settings-home.ps1",
    "coordinator-settings-home.cmd",
)
_LEGACY_SETTINGS_HOME_SPELLING = b".coordinator-claude-settings"


def _remove_superseded_doe_bin_launchers(bin_dst: Path, check_only: bool) -> None:
    """Delete DoE's byte-copied `coordinator-settings-home` launcher and its
    `.ps1`/`.cmd` twins from `bin_dst`. The `.ps1` is removed unconditionally
    (nothing of agent-klabauter's writes one); the bare file and the `.cmd` only while they
    still name the legacy home, and the bare file never when it is agent-klabauter's own
    forwarder.

    trap: runs before the forwarder pass, which never overwrites a present body;
    left in place, DoE's legacy-resolving launcher survives every install."""
    if check_only:
        return
    for name in _SUPERSEDED_DOE_BIN_LAUNCHERS:
        path = bin_dst / name
        try:
            if not name.endswith(".ps1"):
                body = path.read_bytes()
                if _LEGACY_SETTINGS_HOME_SPELLING not in body or _AGENT_FORWARDER_MARKER.encode() in body:
                    continue
            path.unlink()
        except OSError:
            pass


def _retire_door_images(bin_dst: Path, names: "set[str]") -> None:
    """Drop the native-door leftovers for names the live-tree forwarder now
    owns: the Windows ``<name>.exe`` image and the manifest entry. On POSIX the
    forwarder write replaces the image's own directory entry."""
    for name in names:
        try:
            (bin_dst / f"{name}.exe").unlink()
        except OSError:
            pass
    state = _read_native_forwarder_manifest_state(bin_dst)
    if state.measured and state.names & names:
        _write_native_forwarder_manifest(bin_dst, set(state.names - names))


def _door_only_platform() -> bool:
    """True where the door-only static-family `.exe` step runs (Windows). A
    module-level seam so tests can patch it."""
    return os.name == "nt"


def _static_family_door_only_names(static_family_names: "frozenset[str]") -> "frozenset[str]":
    """Reserved agent-helper names a static family serves, by STEM
    (platform-localize ships `.py` + `.cmd` and no bare file). Underscore- and
    dot-prefixed members are implementation files, never entrypoints."""
    return _AGENT_HELPER_RESERVED_NAMES & {
        Path(n).stem for n in static_family_names if not n.startswith(("_", "."))
    }


def _print_door_only_skip(reason: str, engine_root: "Optional[Path]") -> None:
    """Prints the loud stderr line for a skipped static-family `.exe` step."""
    from coordinator_core.install.resolver_family import remedy_command

    print(
        f"[install-substrate] LOUD: static-family .exe images skipped: {reason}; "
        f"remedy: {remedy_command(engine_root)}",
        file=sys.stderr,
    )


def _assert_static_family_closure(
    bin_dst: Path, engine_root: "Optional[Path]", static_family_names: "frozenset[str]",
) -> None:
    """Raises `SubstrateFatalError` listing every (name, form) missing from
    `bin_dst` on the door-only platform. With a resolved engine root only the
    names it serves are checked (an unserved name has its `.exe` retired by
    design); with none, every reserved static-family name is."""
    if not _door_only_platform():
        return
    from coordinator_core.install.resolver_family import (
        expected_names, missing_forms, remedy_command,
    )

    names = expected_names(engine_root, _static_family_door_only_names(static_family_names))
    missing = missing_forms(bin_dst, names, is_windows=True)
    if not missing:
        return
    listing = ", ".join(f"{m.name}{m.form}" for m in missing)
    raise SubstrateFatalError(
        f"install-substrate: static resolver family incomplete in {bin_dst}: {listing}. "
        f"Remedy: {remedy_command(engine_root)}"
    )


def _print_check_only_family_plan(
    bin_dst: Path, engine_root: "Optional[Path]", static_family_names: "frozenset[str]",
) -> None:
    """Prints one stdout line per planned (reserved name, form) filename with
    its present/missing state in `bin_dst`; writes nothing."""
    from coordinator_core.install.resolver_family import expected_names, required_forms_for

    is_windows = _door_only_platform()
    names = expected_names(engine_root, _static_family_door_only_names(static_family_names))
    for name in sorted(names):
        for form in required_forms_for(name, is_windows):
            path = bin_dst / f"{name}{form}"
            state = "present" if path.exists() else "missing"
            print(f"[install-substrate] check-only: resolver family {name}{form}: {state} ({path})")


def _write_static_family_door_only_images(
    bin_dst: Path, engine_root: "Optional[Path]", static_family_names: "frozenset[str]",
    check_only: bool,
) -> "frozenset[str]":
    """Writes `<name>.exe` for each reserved static-family name the engine
    serves and touches no other file of that name: the `.cmd`, the extensionless
    shim and any `.ps1` stay with their static family (DR-365: one path, one
    owner). Windows only. Returns the installed image FILENAMES so the caller
    can protect them from the orphan sweep.

    Never call `remove_superseded_python_forwarders`, `remove_shadowing_ps1_sibling`
    or `_cut_over_to_native_door` here: each deletes family-owned files.
    A door build failure degrades the name to its `.cmd`; an `OSError` is
    collected and raised as `SubstrateFatalError` after every name was tried.
    Under `check_only` nothing is written, so the returned set is empty;
    `SystemExit` is caught because the door build's CLI-style failure paths exit."""
    if not _door_only_platform():
        return frozenset()
    from coordinator_core.install import door_install
    from coordinator_core.install.resolver_family import remedy_command
    from coordinator_core.warm.engine_root import is_engine_root

    if engine_root is None:
        _print_door_only_skip("engine root unresolved", None)
        return frozenset()
    if not is_engine_root(engine_root):
        _print_door_only_skip(f"{engine_root} is not an engine root", engine_root)
        return frozenset()
    written: "set[str]" = set()
    failed: "list[tuple[str, BaseException]]" = []
    lock = (
        contextlib.nullcontext()
        if check_only
        else held_lock(bin_dst, holder_label="install-substrate-door-only")
    )
    with lock:
        for name in sorted(_static_family_door_only_names(static_family_names)):
            if not door_install.engine_carries_entrypoint_script(engine_root, name):
                if not check_only:
                    _retire_door_images(bin_dst, {name})
                continue
            try:
                door_install.install_named_forwarder(
                    bin_dst, engine_root, name, check_only=check_only
                )
            except (door_install.DoorInstallError, SystemExit) as exc:
                print(
                    f"[install-substrate] {name}: no door-only .exe -- {exc}. "
                    f"Left on its .cmd. remedy: {remedy_command(engine_root)}",
                    file=sys.stderr,
                )
                continue
            except OSError as exc:
                failed.append((name, exc))
                continue
            if not check_only:
                written.add(name)
        if written:
            _union_native_forwarder_manifest(bin_dst, written)
    if failed:
        for name, exc in failed:
            print(f"[install-substrate]   FAILED {name}.exe: {exc}", file=sys.stderr)
        raise SubstrateFatalError(
            "install-substrate: door-only .exe could not be written for "
            + ", ".join(n for n, _ in failed)
        )
    return frozenset(door_install.named_forwarder_path(bin_dst, n).name for n in written)


def _split_live_source_tree_map(
    live_root: Path, live_bin: Path,
) -> "tuple[dict[str, str], set[str]]":
    """The live source tree's launchable name->target map, and the publisher-only
    names that get no launcher. The forwarder-drift probe reads the same split, so
    what this installs is never reported as orphaned."""
    live_map = _derive_agent_helper_target_map(live_bin)
    publisher_only = _publisher_only_names(live_root)
    launchable = _publisher_only_names(live_root, "PUBLISHER_ONLY_LAUNCHABLE")
    no_launcher = {
        name for name, target in live_map.items()
        if _is_publisher_only_name(name, target, publisher_only)
        and not _is_publisher_only_name(name, target, launchable)
    }
    return {n: t for n, t in live_map.items() if n not in no_launcher}, no_launcher


def live_source_tree_forwarder_names(running_engine_root: Path) -> "frozenset[str]":
    """Names `_install_live_source_tree_forwarders` writes on a dual-tree box; empty
    on a single-tree install."""
    live_source_root = engine_source_root()
    if not live_source_root or Path(live_source_root).resolve() == running_engine_root.resolve():
        return frozenset()
    live_root = Path(live_source_root)
    live_bin = live_root / "coordinator" / "bin"
    if not live_bin.is_dir() or _live_source_tree_resolver(live_root) is None:
        return frozenset()
    return frozenset(_split_live_source_tree_map(live_root, live_bin)[0])


def _install_live_source_tree_forwarders(
    bin_dst: Path,
    agent_klabauter_root_resolved: Path,
    agent_helper_target_map: "dict[str, str]",
    check_only: bool,
) -> "frozenset[str]":
    """Install the LIVE SOURCE tree's resolver plus a forwarder for every CLI
    only that tree can serve, and return the names to protect from the sweep.

    Only ever does anything on a DUAL-TREE box -- an authoring machine where
    the engine being run (``agent_klabauter_root_resolved``) is the published mirror
    while a separate live source checkout also exists. ``engine_source_root()``
    returns ``None`` on an ordinary consumer install, where there is one tree,
    the mirror's ``coordinator/bin/`` is not a subset of anything, and this
    function is a no-op.

    The two writes are a pair and neither works alone: a forwarder naming a
    resolver module that is not installed beside it dies with
    ``ModuleNotFoundError``, and a resolver installed with no forwarder naming
    it is dead weight the manifest prune will reap. The forwarders are written
    with ``engine_root=None`` deliberately -- a native door image is cut
    against the RUNNING engine's root, which cannot serve these targets;
    the bare-Python forwarder resolving through the live tree's own resolver
    is the only shape that works.

    Returns the installed-name set for ``_sweep_orphaned_agent_helpers``'s
    ``extra_protected_names``. Names are returned even when a write was
    skipped or this is a ``check_only`` run: protection must not depend on
    having just written the file, or a run that no-ops on an up-to-date
    forwarder would hand it to the sweep.
    """
    live_source_root = engine_source_root()
    if not live_source_root or Path(live_source_root) == agent_klabauter_root_resolved:
        return frozenset()
    live_root = Path(live_source_root)
    live_bin = live_root / "coordinator" / "bin"
    resolver_src = _live_source_tree_resolver(live_root)
    if not live_bin.is_dir() or resolver_src is None:
        return frozenset()

    live_map, no_launcher = _split_live_source_tree_map(live_root, live_bin)
    if no_launcher and not check_only:
        from coordinator_core.install import door_install
        _retire_door_images(bin_dst, no_launcher)
        for name in no_launcher:
            door_install.remove_stale_named_forwarder(bin_dst, name)
            _unlink_bare_leftover(bin_dst, name)
    protected = frozenset(
        set(live_map)
        | set(_resolve_agent_cmd_dest_collisions(live_map).values())
        # The resolver module itself rides along in this set so ONE return
        # value declares the whole cohort to `all_current_names`. It is inert
        # as sweep protection (`_sweep_orphaned_agent_helpers` skips every
        # `_`-prefixed entry outright) but load-bearing against clause 14:
        # without it the manifest prune reaps the resolver as a name this run
        # no longer installs, which is exactly how it was reaped on 2026-08-30.
        | {resolver_src.name}
    )
    only_live = {
        name: target
        for name, target in live_map.items()
        if name not in agent_helper_target_map
    }
    from coordinator_core.install import door_install

    # The live resolver runs these against the published engine, so a renamed
    # name's forwarder must name the published script.
    for name in list(only_live):
        published = door_install.renamed_script(agent_klabauter_root_resolved, name)
        if published is None:
            continue
        if sys.platform != "win32":
            only_live[name] = published
            continue
        del only_live[name]
        if not check_only:
            _retire_door_images(bin_dst, {name})
            door_install.remove_stale_named_forwarder(bin_dst, name)
            _unlink_bare_leftover(bin_dst, name)
    if not only_live:
        return protected

    if not check_only:
        _retire_door_images(bin_dst, set(only_live))
    _install_one(
        resolver_src, bin_dst / resolver_src.name, False, "resolve-live-source", check_only,
    )
    _write_agent_helper_forwarders(
        only_live, bin_dst, check_only,
        engine_root=None,
        resolver_module=resolver_src.stem,
        static_family_names=_static_bin_family_names(agent_klabauter_root_resolved),
    )
    print(
        f"[install-substrate] live-source-tree forwarders: {len(only_live)} name(s) "
        f"the running engine cannot serve, bound to {resolver_src.name} -> {live_bin}"
    )
    return protected


def _install_bin_resolvers(
    ml_bin: Path, ch_bin: Path, bin_dst: Path,
    check_only: bool,
    *, python3_cmd_resolved_bin: str,
    python3_cmd_bake_reason: Optional[_BakedPythonBinReason] = None,
) -> None:
    # Resolved FIRST (hoisted ahead of the former Step 3b position) because
    # the bin-templates manifest (C12) — agent-klabauter's own coordinator/lib/,
    # loaded below via `agent_klabauter_root_resolved` — must be available before
    # Step 3's write loops, not just before Step 3b's agent-helper
    # derivation that already needed this same value. Purely a reordering:
    # same resolution, same failure mode, just paid once, earlier.
    try:
        _agent_klabauter_root_resolved_str, _resolution_class = _engine_root_or_raise()
        agent_klabauter_root_resolved = Path(_agent_klabauter_root_resolved_str)
    except RuntimeError as exc:
        raise SubstrateFatalError(f"install-substrate: {exc}") from exc

    bin_manifest = _load_bin_templates_manifest(agent_klabauter_root_resolved)

    if check_only:
        _print_check_only_family_plan(
            bin_dst, _door_engine_root(), _static_bin_family_names(agent_klabauter_root_resolved),
        )

    # --- C2 (AC6/AC8): static-family interpreter substitution ---
    # The static bin-resolver families (ml_family, ml_explicit, ch_family,
    # platform_localize) were, before C2, a byte-verbatim `_install_one`
    # copy with no substitution step at all — the five hand-authored `.cmd`
    # shims (machine-local.cmd, coordinator-settings-home.cmd,
    # platform-localize.cmd, resolve-coordinator-clone.cmd, claude-home.cmd)
    # were structurally incapable of ever baking `__PYTHON_BIN__`, falling
    # to the slow `where python.exe` + `findstr` runtime tier forever. This
    # reuses `python3_cmd_resolved_bin` — the SAME resolved-interpreter
    # value the dynamic agent-helper forwarders already receive — rather
    # than re-deriving a second resolution.
    #
    # The POSIX extensionless siblings in these same families (e.g.
    # `machine-local`, `resolve-coordinator-clone`, `coordinator-settings-
    # home`, `claude-home`, without a `.cmd` suffix) carry no `__PYTHON_BIN__`
    # token at all — they resolve their interpreter via `#!/usr/bin/env
    # python3` plus their own runtime probe, never a baked token — so
    # threading the same substitution value through every entry in these
    # families is a no-op there by construction, not a platform branch this
    # module has to maintain.
    #
    # AC8: on Windows, `python3_cmd_resolved_bin == ""` is ambiguous by
    # itself — see `_BakedPythonBinReason`. Only `UNRESOLVED` (no
    # interpreter reachable by ANY route) is a genuine failure; a bare
    # py/pyw launcher, a windowless-with-no-console-sibling, or a swallowed
    # resolution error all have a working `py -3` runtime fallback and are,
    # per `_resolve_baked_python_bin_detail`'s own docstring, contractually
    # valid, not a failure. This is the corrected half of AC8 (previously
    # gated on bare emptiness, which hard-failed install on a box whose only
    # Python entry point is the `py` launcher — a normal, supported
    # configuration that previously degraded gracefully via the shim's own
    # runtime probing; see docs/plans/2026-08-16-registry-read-stops-
    # costing-a-process.md AC8's corrected Status cell).
    #
    # `python3_cmd_bake_reason` defaults to `None` (gate never fires) so
    # callers that pass a placeholder `python3_cmd_resolved_bin=""` without
    # having gone through the resolver at all (this function's many
    # non-AC8-focused test callers) are unaffected — the ONLY production
    # caller (`run()`'s Step 3a) always supplies the real reason. Do not
    # "simplify" this back to gating on bare emptiness: that is the exact
    # regression this fix removes.
    #
    # Non-Windows hosts never bake this family at all: there is no `.cmd`
    # rung there, so `python3_cmd_resolved_bin` is unconditionally
    # ""/never consulted (`_resolve_baked_python_bin` itself returns ""
    # for `os.name != "nt"`) and that is not a failure to report.
    if (
        os.name == "nt"
        and not python3_cmd_resolved_bin
        and python3_cmd_bake_reason is _BakedPythonBinReason.UNRESOLVED
    ):
        raise SubstrateFatalError(
            "install-substrate: could not resolve an absolute Python "
            "interpreter to bake into the static bin-resolver shims "
            "(machine-local.cmd, coordinator-settings-home.cmd, "
            "platform-localize.cmd, resolve-coordinator-clone.cmd). Remediation: "
            "ensure python.exe (or the 'py' launcher) is discoverable on PATH, "
            "then re-run coordinator:install."
        )
    static_python_bin_substitution: Optional[str] = (
        python3_cmd_resolved_bin if os.name == "nt" else None
    )

    def ml_family(dst_dir: Path, prefix: str) -> "list[WriteSurfaceEntry]":
        resolved: "list[WriteSurfaceEntry]" = []
        for entry in bin_manifest.ml_family:
            src = ENGINE_MACHINE_LOCAL_PY if entry.name == ENGINE_MACHINE_LOCAL_PY.name else ml_bin / entry.name
            dst = dst_dir / entry.name
            _install_one(
                src, dst, entry.exec_bit, prefix, check_only, force_overwrite=True,
                python_bin_substitution=static_python_bin_substitution,
            )
            resolved.append(WriteSurfaceEntry(kind="file-path", path=str(dst)))
        return resolved

    def ch_family(dst_dir: Path, prefix: str) -> None:
        for f, exec_bit in _CH_FAMILY_FILES:
            _install_one(
                ch_bin / f, dst_dir / f, exec_bit, prefix, check_only, force_overwrite=True,
                python_bin_substitution=static_python_bin_substitution,
            )

    def rm_family(dst_dir: Path, prefix: str) -> str:
        # The resolver is installed ONCE per bin dir, alongside every emitted
        # forwarder; its stem is what those forwarders import.
        resolver_src = _live_source_tree_resolver(agent_klabauter_root_resolved)
        if resolver_src is None:
            raise SubstrateFatalError(
                f"install-substrate: no single _resolve_*.py under "
                f"{agent_klabauter_root_resolved / 'coordinator' / 'lib'}; forwarders "
                f"would import a resolver that is not installed"
            )
        _install_one(resolver_src, dst_dir / resolver_src.name, False, prefix, check_only)
        return resolver_src.stem

    # --- Step 3: bin/ resolvers (<settings-home>/bin/) ---
    # C0: this family (ml_family + ch_family + ml_explicit) force-overwrites
    # on content diff via `_install_one` — a peer session's session-boot
    # self-heal, or a concurrent installer run, can be reading/writing the
    # same `bin_dst` files at the same instant (50-70 concurrent LLMs is
    # this box's average, per CLAUDE.md § Load norm). `held_lock` serialises
    # that against every other holder of the SAME `bin_dst` sidecar lock —
    # `_write_agent_helper_forwarders` below takes its own, separate,
    # sequential acquisition of the identical target for its own write loop;
    # the two are never held concurrently in this process (held_lock is not
    # re-entrant — see its module docstring), so no self-deadlock. Skipped
    # under check_only: that mode never writes, so there is nothing to
    # serialise against (pure read/compare, safe to race).
    if check_only:
        ml_family_resolved = ml_family(bin_dst, "machine-local")
        ch_family(bin_dst, "claude-home")
        ml_explicit_resolved: "list[WriteSurfaceEntry]" = []
        for entry in bin_manifest.ml_explicit:
            dst = bin_dst / entry.name
            _install_one(
                ml_bin / entry.name, dst, entry.exec_bit, "machine-local", check_only,
                force_overwrite=True, python_bin_substitution=static_python_bin_substitution,
            )
            ml_explicit_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(dst)))
    else:
        with held_lock(bin_dst, holder_label="install-substrate-bin-family"):
            ml_family_resolved = ml_family(bin_dst, "machine-local")
            ch_family(bin_dst, "claude-home")
            ml_explicit_resolved = []
            for entry in bin_manifest.ml_explicit:
                dst = bin_dst / entry.name
                _install_one(
                    ml_bin / entry.name, dst, entry.exec_bit, "machine-local", check_only,
                    force_overwrite=True, python_bin_substitution=static_python_bin_substitution,
                )
                ml_explicit_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(dst)))
            _write_python_bin_sidecar(bin_dst, python3_cmd_resolved_bin)
        resolution_journal.record_resolution(_WRITER_ID, _CLAUSE_ML_FAMILY, ml_family_resolved)
        resolution_journal.record_resolution(_WRITER_ID, _CLAUSE_ML_EXPLICIT, ml_explicit_resolved)

    # --- Step 3b: agent/skill bare-name helper forwarders ---
    # `.cmd` twins are sourced from agent-klabauter's OWN coordinator/bin/, resolved
    # here (in-process, importable) rather than in the emitted forwarder body
    # (which must stay self-contained path arithmetic — see
    # _write_agent_forwarder's docstring). `plugin_root / "bin"` (coordinator-content-repo's
    # tree) is the now-empty, dead source this repoint replaces.
    agent_bin = agent_klabauter_root_resolved / "coordinator" / "bin"

    agent_helper_target_map = _derive_agent_helper_target_map(agent_bin)
    agent_cmd_dest_map = _resolve_agent_cmd_dest_collisions(agent_helper_target_map)

    resolver_module = rm_family(bin_dst, "resolve-agent-klabauter")
    if not check_only:
        resolution_journal.record_resolution(
            _WRITER_ID, _CLAUSE_RM_FAMILY,
            [WriteSurfaceEntry(kind="file-path", path=str(bin_dst / f"{resolver_module}.py"))],
        )
    door_leg_target_map = _door_leg_target_map(agent_helper_target_map, agent_klabauter_root_resolved)
    engine_root = _door_engine_root()
    static_family_names = _static_bin_family_names(agent_klabauter_root_resolved)
    _remove_superseded_doe_bin_launchers(bin_dst, check_only)
    agent_helper_resolved = _write_agent_helper_forwarders(
        door_leg_target_map, bin_dst, check_only,
        withheld_names=frozenset(agent_helper_target_map) - frozenset(door_leg_target_map),
        publisher_only_names=_publisher_only_names(agent_klabauter_root_resolved),
        publisher_only_launchable=_publisher_only_names(
            agent_klabauter_root_resolved, "PUBLISHER_ONLY_LAUNCHABLE"
        ),
        engine_root=engine_root,
        resolver_module=resolver_module,
        static_family_names=static_family_names,
    )
    door_only_filenames = _write_static_family_door_only_images(
        bin_dst, engine_root, static_family_names, check_only,
    )
    claude_author_filenames: "frozenset[str]" = frozenset()
    if _door_only_platform():
        claude_author_filenames = frozenset(
            Path(p).name
            for p in _write_claude_author_windows_forms(
                bin_dst, agent_klabauter_root_resolved, engine_root, check_only,
            )
        )
        # An unresolvable template leaves a prior claude-author form unwritten; keep it off the prune.
        claude_author_filenames |= frozenset(
            f"claude-author{form}"
            for form in CLAUDE_AUTHOR_WINDOWS_FORMS
            if (bin_dst / f"claude-author{form}").exists()
        )
    if not check_only:
        resolution_journal.record_resolution(
            _WRITER_ID, _CLAUSE_AGENT_HELPER_FORWARDERS, agent_helper_resolved,
        )

    # THE FILENAMES THIS RUN ACTUALLY WROTE, read off the writer's own return
    # value. Every name gets a native image now (PM ruling 2026-08-29), and on
    # Windows that image's filename (`<name>.exe`) is in neither target map, so
    # the sweep and the Step 3e prune below must be told about it. They used to
    # be told only about the warm-load allowlist's subset -- every image outside
    # it was written, recorded in the native manifest, then swept as an orphan
    # by the same run (34 names, measured 2026-09-23).
    written_filenames = frozenset(Path(e.path).name for e in agent_helper_resolved)

    # LIVE-SOURCE-TREE PROTECTION. `agent_helper_target_map` above is derived
    # from `agent_klabauter_root_resolved`, which on a published-engine install run is
    # the MIRROR -- and the mirror's `coordinator/bin/` is a strict SUBSET of
    # the live source tree's. Publisher-only CLIs (`_resolve_agent_klabauter ::
    # PUBLISHER_ONLY_TARGETS` -- percolate-push/round/gate, publish,
    # coordinator-publish, ...) and other deliberately-unpublished names have
    # no target there by design. Their installed forwarders are NOT orphans:
    # `_resolve_agent_klabauter` resolves each against the live working tree at call
    # time, which is the whole point of the publisher-only rung. But they are
    # absent from THIS run's write set, so condition 2 hands them straight to
    # the sweep -- and on 2026-08-30 a published-engine install run deleted 16
    # of them the first hour the marker branch could identify them at all
    # (`_AGENT_FORWARDER_MARKER_RE`, added the same day: before it, the
    # exact-substring marker check was ACCIDENTALLY the thing keeping this
    # class alive, since a mirror-built image looked for a resolver basename
    # no installed forwarder carried).
    #
    # So the write set must be every name EITHER tree can serve, not just the
    # tree this run happens to be executing from -- and PROTECTING those names
    # is not enough on its own. Protection keeps an existing forwarder alive;
    # it cannot install one, and it cannot keep the live tree's resolver module
    # alive either (`rm_family` installs only the resolver belonging to
    # `agent_klabauter_root_resolved`, so a mirror run installs `_resolve_agent_
    # klabauter.py` and the manifest prune reaps `_resolve_agent_klabauter.py` as a name
    # no longer in `current_names`). Both are required, because the mirror's
    # resolver CANNOT stand in: the rename map rewrites its registry key along
    # with its basename, so its live-working-tree rung resolves to the MIRROR,
    # and a publisher-only target is by construction absent there. Measured
    # 2026-08-30: forwarders rewritten against the published resolver failed
    # for all ten `PUBLISHER_ONLY_TARGETS`, each reporting its target missing
    # under a "resolved live-working-tree root" that was the mirror path.
    #
    # `engine_source_root()` returns None on an ordinary consumer install --
    # one tree, so the subset cannot differ and this whole block is skipped.
    live_tree_protected = _install_live_source_tree_forwarders(
        bin_dst, agent_klabauter_root_resolved, door_leg_target_map, check_only,
    )

    _sweep_orphaned_agent_helpers(
        bin_dst, agent_helper_target_map, agent_cmd_dest_map, check_only,
        extra_protected_names=(
            written_filenames | door_only_filenames | live_tree_protected | claude_author_filenames
        ),
    )

    # --- Step 3c: platform-localize hook ---
    # C0: same force-overwrite/concurrency reasoning as the ml/ch family
    # lock above — a separate, sequential `held_lock` acquisition of the
    # same `bin_dst` target (the Step 3b forwarder lock above has already
    # been released by this point, so this is not a nested/re-entrant hold).
    platform_localize_resolved: "list[WriteSurfaceEntry]" = []
    if check_only:
        for entry in bin_manifest.platform_localize:
            dst = bin_dst / entry.name
            _install_one(
                ml_bin / entry.name, dst, entry.exec_bit, "machine-local", check_only,
                force_overwrite=True, python_bin_substitution=static_python_bin_substitution,
            )
            platform_localize_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(dst)))
    else:
        with held_lock(bin_dst, holder_label="install-substrate-bin-family"):
            for entry in bin_manifest.platform_localize:
                dst = bin_dst / entry.name
                _install_one(
                    ml_bin / entry.name, dst, entry.exec_bit, "machine-local", check_only,
                    force_overwrite=True, python_bin_substitution=static_python_bin_substitution,
                )
                platform_localize_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(dst)))
        resolution_journal.record_resolution(
            _WRITER_ID, _CLAUSE_PLATFORM_LOCALIZE, platform_localize_resolved,
        )
        _assert_static_family_closure(bin_dst, engine_root, static_family_names)

    # --- Step 3e: general orphan prune (AC18) ---
    # `hook-sitepackages.txt` is absent from this union, so a box whose prior
    # bin manifest recorded it prunes the stale pointer.
    all_current_names = (
        _static_bin_family_names(agent_klabauter_root_resolved)
        | set(agent_helper_target_map) | set(agent_cmd_dest_map.values())
        | written_filenames
        | door_only_filenames
        | live_tree_protected
        | claude_author_filenames
    )
    _prune_orphaned_static_bin_names(bin_dst, all_current_names, check_only)


def _rc_bin_path_entry(bin_dst: Path) -> str:
    """The literal PATH entry the SETTINGS_HOME_BIN rc block names.

    A `bin_dst` under `<base>/.coordinator-claude-settings` is rebuilt as `<base>/.agent-coordinator-settings/bin`
    from the lexical path (never a resolved path), so an rc block never names the legacy component; any other
    settings home (an explicit override) is honoured as given."""
    parent = bin_dst.parent
    if parent.name == LEGACY_SETTINGS_DIR_NAME:
        return str(parent.parent / SETTINGS_DIR_NAME / bin_dst.name)
    return str(bin_dst)


def _percolation_and_path_steps(
    setup_src: Path, setup_files: List[str], setup_exec_files: List[str],
    setup_hook_files: List[str], install_base: str, bin_dst: Path, check_only: bool,
) -> None:
    # --- Step 3d: percolation mechanism (~/.claude/setup/) ---
    setup_dest = Path(install_base) / ".claude" / "setup"
    if not check_only:
        setup_dest.mkdir(parents=True, exist_ok=True)

    # C6/AC6/AC6a/AC7: resolve git identity ONCE for this destination
    # DIRECTORY (one `git ls-files` spawn total, never per file) to get the
    # set of paths TRACKED under it. `None` means the probe is UNAVAILABLE
    # (no git on PATH) — degrade every overwrite decision to "refuse" below;
    # cold creation is entirely unaffected either way (see
    # `_write_strategy_for`). The manifest set (AC7 — from
    # SETUP_TEMPLATE_FILES + SETUP_TEMPLATE_HOOK_FILES, never a hardcoded
    # count) is also the blast-radius allowlist `_careful_write` enforces.
    tracked_set = _resolve_directory_tracked_set(setup_dest)
    manifest_relative_paths: "FrozenSet[str]" = frozenset(setup_files) | frozenset(setup_hook_files)
    install_base_path = Path(install_base)

    def _write_strategy_for(relative_path: str) -> str:
        # SCOPE THE GUARD TO THE OVERWRITE BRANCH ONLY: cold creation
        # (destination does not yet exist) ALWAYS proceeds via "force",
        # unconditionally, regardless of tracked-ness or repo membership —
        # a guard that also blocked cold creation would silently ship an
        # empty setup/ on first install (the maintainer-shape failure this
        # plan's Anti-scope forbids).
        if not (setup_dest / relative_path).exists():
            return "force"
        if tracked_set is None:
            return "refuse"
        if relative_path in tracked_set:
            return "careful"
        return "force"

    careful_backups: "list[WriteSurfaceEntry]" = []

    setup_files_resolved: "list[WriteSurfaceEntry]" = []
    for f in setup_files:
        exec_bit = f in setup_exec_files
        # SETUP_TEMPLATE_FILES is not flat — it carries nested entries (lib/*.sh),
        # so the parent must be created here exactly as the hook-file loop below
        # does. Without this, a cold install dies on the first nested entry with
        # FileNotFoundError from shutil.copyfile.
        if not check_only:
            (setup_dest / f).parent.mkdir(parents=True, exist_ok=True)
        backup_path = _install_one(
            setup_src / f, setup_dest / f, exec_bit, "machine-local", check_only,
            write_strategy=_write_strategy_for(f),
            careful_manifest_relative_paths=manifest_relative_paths,
            careful_relative_path=f,
            careful_install_base=install_base_path,
        )
        if not check_only:
            # Journaled unconditionally for every processed manifest entry —
            # a "careful" preserve or a "refuse" degrade still leaves this
            # destination genuinely governed by clause 5 this run, not just
            # a force-overwrite (WRITE_SURFACE clause 5's own docstring: the
            # write_strategy varies per entry, the managed-path fact does not).
            setup_files_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(setup_dest / f)))
        if backup_path is not None:
            careful_backups.append(WriteSurfaceEntry(kind="file-path", path=str(backup_path)))
    if not check_only:
        resolution_journal.record_resolution(_WRITER_ID, _CLAUSE_SETUP_FILES, setup_files_resolved)

    setup_hook_files_resolved: "list[WriteSurfaceEntry]" = []
    for hf in setup_hook_files:
        if not check_only:
            (setup_dest / hf).parent.mkdir(parents=True, exist_ok=True)
        # Doctrine-tracked templates sourced from the coordinator-claude/DoE
        # tree, not operator config — force-overwrite on re-install so a
        # stale destination gets repaired rather than silently preserved
        # (see `_install_one`'s docstring § force_overwrite).
        backup_path = _install_one(
            setup_src / hf, setup_dest / hf, False, "machine-local", check_only,
            force_overwrite=True,
            write_strategy=_write_strategy_for(hf),
            careful_manifest_relative_paths=manifest_relative_paths,
            careful_relative_path=hf,
            careful_install_base=install_base_path,
        )
        if not check_only:
            setup_hook_files_resolved.append(WriteSurfaceEntry(kind="file-path", path=str(setup_dest / hf)))
        if backup_path is not None:
            careful_backups.append(WriteSurfaceEntry(kind="file-path", path=str(backup_path)))
    if not check_only:
        resolution_journal.record_resolution(_WRITER_ID, _CLAUSE_SETUP_HOOK_FILES, setup_hook_files_resolved)
        # WRITE_SURFACE clause 15 (`_CLAUSE_CAREFUL_BACKUP`): accumulated
        # across BOTH loops above (either can trigger a careful write) and
        # journaled once here — `record_resolution` is last-write-wins per
        # (writer_id, clause_index), so two separate calls (one per loop)
        # would silently drop whichever ran first.
        resolution_journal.record_resolution(_WRITER_ID, _CLAUSE_CAREFUL_BACKUP, careful_backups)

    # --- Step 3e-bin: provision settings-home/bin onto the POSIX PATH ---
    # F1/AC11 (P0): UNCONDITIONAL, with zero dependency on the claude-CLI
    # probe below finding a standalone `claude` binary under
    # <install_base>/.local/bin. Placing this after that probe's early
    # returns would silently skip bin_dst provisioning on any machine where
    # `claude` was installed via Homebrew/npm/the macOS app instead — the
    # exact silent-failure class this plan exists to end, reintroduced
    # inside its own fix. Appends (never prepends — AC5) so a colliding
    # system binary always wins the tie. No-ops on native Windows
    # (`_windows_health_steps` already owns Windows PATH provisioning for
    # this same directory — see AC10, unchanged by this leg).
    blocked = None if check_only else _refuse_machine_mutation(
        str(bin_dst), what="write settings-home bin dir PATH block into profile files",
        check_temp_path=False,
    )
    if blocked:
        print(f"[install-substrate] REFUSED: {blocked}", file=sys.stderr)
    else:
        write_path_entry_guard_blocks(
            path_entry=_rc_bin_path_entry(bin_dst),
            sentinel_id="SETTINGS_HOME_BIN",
            position="append",
            home=Path(install_base),
            check_only=check_only,
        )

    # --- Step 3e: ensure the standalone `claude` CLI dir is on the user PATH ---
    claude_bin = ""
    for cand in (
        Path(install_base) / ".local" / "bin" / "claude",
        Path(install_base) / ".local" / "bin" / "claude.exe",
    ):
        if cand.is_file():
            claude_bin = str(cand)
            break

    if not claude_bin:
        print(f"[setup] note: no standalone `claude` CLI found at {install_base}/.local/bin —")
        print("[setup]   if `claude` is not on your terminal PATH, install the CLI "
              "(https://docs.anthropic.com/en/docs/claude-code) so non-app shells can run it.")
        return

    if _is_windows_shell():
        claude_dir_win = _cygpath_w(str(Path(claude_bin).parent))
        if not claude_dir_win:
            print("[setup] WARNING: cygpath unavailable; cannot resolve Windows path for the claude CLI dir; skipping PATH integration", file=sys.stderr)
            return
        win_path = _win_user_path_entries()
        if win_path is None:
            print("[setup] WARNING: could not read Windows user PATH; skipping claude-CLI PATH integration", file=sys.stderr)
        else:
            entries, raw, value_type = win_path
            target = claude_dir_win.rstrip("\\")
            already = any(
                e.rstrip("\\").lower() == target.lower()
                or os.path.expandvars(e).rstrip("\\").lower() == target.lower()
                for e in entries
            )
            if not already:
                if check_only:
                    print(f"[install-substrate] would: add {claude_dir_win} (claude CLI) to Windows user PATH")
                else:
                    blocked = _refuse_machine_mutation(
                        str(Path(claude_bin).parent),
                        what="add claude CLI dir to Windows user PATH",
                    )
                    if blocked:
                        print(f"[setup] REFUSED: {blocked}", file=sys.stderr)
                    else:
                        _win_user_path_prepend(claude_dir_win, raw, value_type)
                        print(f"[setup] added {claude_dir_win} (claude CLI) to Windows user PATH — open a new shell for it to take effect")
        return

    # macOS / Linux: idempotent sentinel-guarded PATH block, written to
    # EVERY applicable profile/rc file (AC3 — fixes the trap where a single
    # `$SHELL`-picked file misses the interactive default shell), via the
    # generalized writer. Ordering (prepend — claude CLI wins ties) is
    # unchanged from the pre-generalization writer; only the file-selection
    # and sentinel form (BEGIN/END pair, not a one-line sentinel) change —
    # see the module docstring's § Two calling shapes for why the one-line
    # sentinel could never be cleanly removed on uninstall.
    claude_dir = str(Path(claude_bin).parent)
    if not check_only:
        blocked = _refuse_machine_mutation(
            claude_dir, what="write claude-CLI PATH block into profile files",
            check_temp_path=False,
        )
        if blocked:
            print(f"[setup] REFUSED: {blocked}", file=sys.stderr)
            return
    result = write_path_entry_guard_blocks(
        path_entry=claude_dir,
        sentinel_id="CLAUDE_CLI_PATH",
        position="prepend",
        home=Path(install_base),
        check_only=check_only,
    )
    if check_only:
        if result["already_present"]:
            print(f"[install-substrate] check: claude-CLI PATH block present in all applicable profile files under {install_base} (no-op)")
            return
        # `already_present is False`
        # covers both "sentinel genuinely absent" and "sentinel present but
        # stale" (content mismatch, e.g. after a COORDINATOR_SETTINGS_HOME
        # relocation — see shell_rc_guard's § Relocation self-heal). Thread
        # `stale_present` per file so the message says which, rather than
        # unconditionally claiming "absent" in the stale case too.
        absent = sorted(
            path for path, per_file in result["results"].items()
            if not per_file["already_present"] and not per_file.get("stale_present")
        )
        stale = sorted(
            path for path, per_file in result["results"].items()
            if not per_file["already_present"] and per_file.get("stale_present")
        )
        parts = []
        if absent:
            parts.append(f"sentinel absent from {', '.join(absent)}")
        if stale:
            parts.append(f"sentinel present but stale (needs update) in {', '.join(stale)}")
        raise SubstrateFatalError(
            "install-substrate: check failed: claude-CLI PATH "
            f"{'; '.join(parts)} (would prepend PATH block for {claude_dir})"
        )
    if result["modified"]:
        print(f"[setup] added {claude_dir} (claude CLI) to PATH — open a new shell to use `claude`")


def _retire_whoami_residue(dst_whoami: Path, check_only: bool) -> None:
    """Remove the retired `<settings-home>/coordinator-whoami/` copy a
    pre-retirement install left; nothing writes it any more."""
    if not os.path.lexists(dst_whoami):
        return
    if check_only:
        print(f"[install-substrate] would: remove retired {dst_whoami}")
        return
    blocked = _refuse_machine_mutation(
        str(dst_whoami), what="remove the retired coordinator-whoami directory", check_temp_path=False,
    )
    if blocked:
        print(f"[install-substrate] REFUSED: {blocked}", file=sys.stderr)
        return
    try:
        if dst_whoami.is_symlink() or not dst_whoami.is_dir():
            dst_whoami.unlink()
        else:
            shutil.rmtree(dst_whoami)
    except OSError as exc:
        print(f"[install-substrate] WARNING: could not remove retired {dst_whoami}: {exc}", file=sys.stderr)
        return
    print(f"[install-substrate] removed retired {dst_whoami}")


def _c10a_steps(
    install_base: str, settings_home_path: Path, plugin_root: Path, bin_dst: Path, check_only: bool,
) -> int:
    # Steps C10a-1 (coordinator-whoami/ relocation copy + legacy compat
    # pointer) and C10a-2 (`coordinator.whoami_src` registry key) are
    # RETIRED (docs/plans/2026-09-26-inbox-blitz-agent-klabauter-fixes-doe-thread.md
    # chunk C2, item 1). `coordinator_whoami` ships no package source on any
    # current box (state/cross-repo/archive/2026-09-12-coordinator-content-repo-em-
    # installer-still-registers-retired-whoami-src.md), so both steps only
    # ever advertised a stale or empty seam. `bin_dst` and `plugin_root` are unused; kept as parameters for
    # call-site compatibility.
    dst_whoami = settings_home_path / _WHOAMI_DIRNAME
    _retire_whoami_residue(dst_whoami, check_only)

    return 0


def _load_seed_wiki_manifest(plugin_root: Path) -> "list[str]":
    """Load ``<plugin_root>/schemas/seed-wikis.json``'s ratified
    ``seed_wikis`` list — the single source of truth for which
    ``coordinator/docs/wiki/`` pages are resolvable cross-repo/cross-machine
    via the settings home. NEVER glob ``<plugin_root>/docs/wiki/*.md``
    directly: a dev clone holds 200+ internal doctrine pages, and a
    wholesale glob would make every one of them resolve locally while still
    404-ing for an OSS/sibling-repo reader — the precise
    works-here-broken-there defect this manifest exists to close.

    Format (schema_version 1, PINNED):
    ``{"schema_version": 1, "seed_wikis": ["name.md", "..."]}``.
    """
    manifest = plugin_root / "schemas" / "seed-wikis.json"
    if not manifest.is_file():
        raise SubstrateFatalError(
            f"install-substrate: seed-wikis.json not found at {manifest} — "
            "cannot resolve which wiki pages are ratified for cross-repo citation"
        )
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SubstrateFatalError(
            f"install-substrate: seed-wikis.json at {manifest} is malformed ({exc})"
        ) from exc

    pages = data.get("seed_wikis") if isinstance(data, dict) else None
    if not isinstance(pages, list) or not pages:
        raise SubstrateFatalError(
            f"install-substrate: seed-wikis.json at {manifest} does not declare a "
            "non-empty 'seed_wikis' list — corrupt or wrong schema"
        )
    if not all(isinstance(p, str) and p for p in pages):
        raise SubstrateFatalError(
            f"install-substrate: seed-wikis.json at {manifest} 'seed_wikis' entries "
            "must all be non-empty strings"
        )
    return pages


def _install_seed_wikis(plugin_root: Path, settings_home_path: Path, check_only: bool) -> None:
    """Copy the ratified seed wiki pages (``schemas/seed-wikis.json``) from
    ``<plugin_root>/docs/wiki/`` into
    ``<settings_home>/coordinator-claude/docs/wiki/`` — the only path by
    which a percolating prompt surface's wiki citation is resolvable from a
    sibling repo, another operator's machine, or an OSS install. See
    ``_load_seed_wiki_manifest`` for why this is manifest-driven rather than
    a directory glob.

    UNLIKE ``coordinator-whoami`` (operator-customized, preserve-on-diff —
    see ``_c10a_copy_one``): these pages are a derived cache of doctrine
    content this settings-home copy doesn't author, so a stale destination
    is overwritten unconditionally on every re-run rather than preserved as
    if it were operator customization. Do not "fix" this into
    preserve-semantics — that would let a destination silently drift stale
    against the manifest.

    A manifest entry with no corresponding file under
    ``<plugin_root>/docs/wiki/`` is reported by name (never a silent skip,
    never a partial-install abort) so the remaining pages still install.
    """
    pages = _load_seed_wiki_manifest(plugin_root)
    src_wiki = plugin_root / "docs" / "wiki"
    dst_wiki = settings_home_path / "coordinator-claude" / "docs" / "wiki"

    missing: "list[str]" = []
    if not check_only:
        dst_wiki.mkdir(parents=True, exist_ok=True)

    for name in pages:
        src = src_wiki / name
        dst = dst_wiki / name
        if not src.is_file():
            missing.append(name)
            print(
                f"[install-substrate] WARNING: seed wiki page {name!r} is named in "
                f"seed-wikis.json but absent at {src} — skipping",
                file=sys.stderr,
            )
            continue
        if check_only:
            if dst.is_file() and filecmp.cmp(src, dst, shallow=False):
                print(f"[install-substrate] check: {name} up to date -> {dst} (no-op)")
            else:
                print(f"[install-substrate] would: copy seed wiki {name} -> {dst}")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    if missing:
        print(
            f"[install-substrate] {len(missing)} seed wiki page(s) named in "
            f"seed-wikis.json missing on disk: {', '.join(missing)}",
            file=sys.stderr,
        )


#: The single agent-klabauter-sourced page installed by ``_install_agent_klabauter_seed_wiki_page``
#: below, repo-root-relative -- the same page
#: ``coordinator_core.bash_guards._override_doc.OVERRIDE_KEYS_DOC`` names as
#: its RESOLUTION form. Declared here (rather than only in code) so
#: ``docs/install/agent-install-manifest.json``'s declared target and this
#: source stay one visible pair; see that manifest's
#: ``installed_wiki_pages`` entry, which names the destination this
#: function writes to.
_AGENT_KLABAUTER_SEED_WIKI_PAGE_SRC_RELATIVE = "docs/reference/guard-override-keys.md"


def _install_agent_klabauter_seed_wiki_page(agent_klabauter_root: Path, settings_home_path: Path, check_only: bool) -> None:
    """Copy ``<agent_klabauter_root>/docs/reference/guard-override-keys.md`` into
    ``<settings_home>/coordinator-claude/docs/wiki/guard-override-keys.md`` --
    the second, agent-klabauter-sourced leg on the same seam ``_install_seed_wikis``
    already installs DoE's pages through, not a new install mechanism.

    Why this destination and not ``<settings-home>/agent-klabauter/``: DR-290
    form 2 (``OVERRIDE_KEYS_DOC_DISPLAY``, `coordinator_core/bash_guards/
    _override_doc.py`) is a literal settings-root pointer that must resolve
    for a reader in ANY repo, and it must not itself name a repo --
    ``<settings-home>/agent-klabauter/...`` would make the pointer read
    ``~/.agent-coordinator-settings/agent-klabauter/docs/reference/
    guard-override-keys.md``, self-defeating the whole change. Landing the
    page under ``coordinator-claude/docs/wiki/`` -- the same directory
    ``_install_seed_wikis`` populates from DoE's own manifest -- is a
    namespace choice made unilaterally by this chunk (`docs/plans/
    2026-08-30-the-engine-stops-naming-its-own-repo.md` chunk C2). Chunk
    C1's cross-repo memo carrying this namespace choice to DoE was SENT and
    is committed in coordinator-content-repo's own tree at `coordinator-content-repo@56998ae14`; what
    remains outstanding is DoE's ANSWER, not delivery -- tracked in the
    plan's own `## Open at close-out` section, not restated here.
    # corrected: the memo was sent, not deferred; only the reply is
    # outstanding.

    Single named file, not manifest-driven, unlike ``_install_seed_wikis``:
    there is exactly one agent-klabauter-sourced page today and no analogue to
    ``seed-wikis.json`` on this side of the seam. Overwritten
    unconditionally on every re-run (same derived-cache reasoning as
    ``_install_seed_wikis``'s docstring: this settings-home copy doesn't
    author the content, so a stale destination must not be preserved as if
    it were operator customization).
    """
    src = agent_klabauter_root / _AGENT_KLABAUTER_SEED_WIKI_PAGE_SRC_RELATIVE
    dst = settings_home_path / "coordinator-claude" / "docs" / "wiki" / "guard-override-keys.md"

    if not src.is_file():
        print(
            f"[install-substrate] WARNING: agent-klabauter seed wiki page missing at {src} "
            "-- skipping (DR-290 form-2 pointer will not resolve until this file "
            "is restored)",
            file=sys.stderr,
        )
        return

    if check_only:
        if dst.is_file() and filecmp.cmp(src, dst, shallow=False):
            print(f"[install-substrate] check: guard-override-keys.md up to date -> {dst} (no-op)")
        else:
            print(f"[install-substrate] would: copy agent-klabauter seed wiki guard-override-keys.md -> {dst}")
        return

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


#: Repo-root-relative source folder of the generated guard-routes wiki; mirrored
#: by ``_install_agent_klabauter_guard_routes_folder`` to
#: ``<settings_home>/coordinator-claude/docs/wiki/guard-routes/``.
_AGENT_KLABAUTER_GUARD_ROUTES_SRC_RELATIVE = "docs/reference/guard-routes"


def _install_agent_klabauter_guard_routes_folder(agent_klabauter_root: Path, settings_home_path: Path, check_only: bool) -> None:
    """Mirror ``<agent_klabauter_root>/docs/reference/guard-routes/*.md`` into
    ``<settings_home>/coordinator-claude/docs/wiki/guard-routes/``.

    A mirror, not an overlay: destination ``*.md`` files the source lacks are
    removed, because a section left behind for a retired guard key is a wrong
    route. Non-``.md`` files in the destination are never touched.
    """
    src_dir = agent_klabauter_root / _AGENT_KLABAUTER_GUARD_ROUTES_SRC_RELATIVE
    dst_dir = settings_home_path / "coordinator-claude" / "docs" / "wiki" / "guard-routes"

    if not src_dir.is_dir():
        print(
            f"[install-substrate] WARNING: agent-klabauter guard-routes folder missing at {src_dir} "
            "-- skipping (EM guard-denial route keys will not resolve until it is restored)",
            file=sys.stderr,
        )
        return

    sources = sorted(p for p in src_dir.glob("*.md") if p.is_file())
    wanted = {p.name for p in sources}
    stale = (
        sorted(p for p in dst_dir.glob("*.md") if p.is_file() and p.name not in wanted)
        if dst_dir.is_dir()
        else []
    )

    if check_only:
        drift = [
            p.name for p in sources
            if not ((dst_dir / p.name).is_file() and filecmp.cmp(p, dst_dir / p.name, shallow=False))
        ]
        if not drift and not stale:
            print(f"[install-substrate] check: guard-routes folder up to date -> {dst_dir} (no-op)")
        else:
            print(
                f"[install-substrate] would: mirror guard-routes folder -> {dst_dir} "
                f"({len(drift)} to copy, {len(stale)} stale to remove)"
            )
        return

    dst_dir.mkdir(parents=True, exist_ok=True)
    for p in sources:
        target = dst_dir / p.name
        if not (target.is_file() and filecmp.cmp(p, target, shallow=False)):
            shutil.copy2(p, target)
    for p in stale:
        p.unlink()


_FNM_MANUAL_INSTALL = (
    "install fnm manually if you need per-repo Node pinning: "
    "https://github.com/Schniz/fnm#installation"
)


def _fnm_mutation_declined(*, leg_desc: str, prompt_verb: str) -> bool:
    """Shared consent gate for EVERY fnm install leg (brew and curl alike) —
    the same gate, not a per-leg lookalike. This is C6's fix for the finding
    that the curl leg asked (interactive prompt or
    ``COORDINATOR_INSTALL_FNM=1``) while the brew leg had no consent check at
    all, guarded only by ``_refuse_machine_mutation`` (a test-harness switch,
    not human consent). Declining costs the operator nothing that matters:
    fnm is an OPTIONAL dependency (per-repo Node pinning); core substrate is
    unaffected without it.

    Prints the reason and the manual alternative; never raises. Under a
    non-interactive/agent path (no tty, or ``COORDINATOR_NON_INTERACTIVE=1``)
    the default is to DECLINE and report — never to proceed.

    Cite: DR-317 (machine-first provisioning) is ORTHOGONAL, not
    contradictory, to this gate — DR-317 governs interpreter/venv
    provisioning targets, not consent for mutating a user's tools (installing
    a third-party package via brew/curl). This gate also claims DR-402's
    irreversible-harm carve-out explicitly: it sits outside that record's
    premise (performance/ergonomics guards on the warm-vs-cold seam) and
    keeps its own default-DECLINE disposition regardless of engine or backend
    availability.
    """
    if os.environ.get("COORDINATOR_INSTALL_FNM") == "1":
        return False

    # sys.stdin can be replaced by a stream with no
    # isatty (embedded/frozen launchers, a mocked stream elsewhere); fall
    # back to the safe non-interactive/decline branch instead of raising.
    interactive = getattr(sys.stdin, "isatty", lambda: False)() and os.environ.get("COORDINATOR_NON_INTERACTIVE") != "1"
    if interactive:
        print(f"[setup] fnm is absent. {leg_desc}")
        try:
            consent = input(f"[setup] {prompt_verb}? [y/N] ")
        except EOFError:
            consent = ""
        if consent[:1] in ("y", "Y"):
            return False
        print(f"[setup] fnm: declined — optional, core substrate unaffected; {_FNM_MANUAL_INSTALL}")
        return True

    print(
        f"[setup] fnm: absent, and installing it would {leg_desc[0].lower()}{leg_desc[1:]} "
        f"— not done without consent. Set COORDINATOR_INSTALL_FNM=1 to opt in, or "
        f"{_FNM_MANUAL_INSTALL}",
        file=sys.stderr,
    )
    return True


def _fnm_curl_leg_declined() -> bool:
    """True when the `curl https://fnm.vercel.app/install | bash` leg must not
    run. Prints the reason and the manual alternative; never raises.

    Two independent reasons:

    1. Native Windows. fnm's official shell installer rejects this platform
       outright (`OS MSYS_NT-10.0-26200 is not supported`), so the leg could
       only ever fetch a remote script, execute it, and fail. `winget install
       Schniz.fnm` is the Windows path.
    2. No consent, via the shared gate ``_fnm_mutation_declined`` — this leg
       downloads a remote script and pipes it into a shell, an external,
       unpinned code-execution step.
    """
    if os.name == "nt":
        print(
            "[setup] fnm: skipping the curl installer — not supported on Windows. "
            "Install with: winget install Schniz.fnm",
            file=sys.stderr,
        )
        return True

    return _fnm_mutation_declined(
        leg_desc="Installing it runs a remote script (https://fnm.vercel.app/install) through bash.",
        prompt_verb="Fetch and run it",
    )


def _fnm_brew_leg_declined() -> bool:
    """True when the `brew install fnm` leg must not run — same consent gate
    as ``_fnm_curl_leg_declined``, via ``_fnm_mutation_declined`` (C6: the
    brew leg previously had NO consent check at all, only
    ``_refuse_machine_mutation``, which is a test-harness switch keyed on
    ``COORDINATOR_DISABLE_MACHINE_MUTATION=1``, not human consent — the same
    install step asked on the curl path and not the brew one)."""
    return _fnm_mutation_declined(
        leg_desc="Installing it runs `brew install fnm`, mutating this machine's Homebrew cellar/cache.",
        prompt_verb="Install via brew",
    )


def _fnm_step(check_only: bool) -> None:
    # C6 fix 3: check the REQUIREMENT (a usable node), not just the tool
    # (fnm) — a box with node already on PATH has already met the need fnm
    # exists to provide (per-repo Node pinning is a bonus fnm adds on top,
    # not the base requirement), so it must not trigger an install.
    node_path = shutil.which("node")
    if check_only:
        fnm_path = shutil.which("fnm")
        if node_path:
            print(f"[install-substrate] check: node already present at {node_path} (no-op; fnm not needed)")
        elif fnm_path:
            print(f"[install-substrate] check: fnm already present at {fnm_path} (no-op)")
        else:
            print(
                "[install-substrate] check: fnm absent (would install via brew, or via the "
                "remote curl installer, both only with consent / COORDINATOR_INSTALL_FNM=1, and "
                "curl never on Windows; optional, core substrate unaffected)"
            )
        return
    if node_path:
        print(f"[setup] node already available at {node_path} — skipping fnm install (requirement already met)")
        return
    fnm_path = shutil.which("fnm")
    if fnm_path:
        print(f"[setup] fnm already installed at {fnm_path} — skipping binary install")
        return
    fnm_manual = _FNM_MANUAL_INSTALL
    blocked = _refuse_machine_mutation("fnm", what="install fnm via brew/curl")
    if blocked:
        print(f"[install-substrate] REFUSED: {blocked}", file=sys.stderr)
        return
    # Brew and curl are mutually exclusive legs;
    # declining brew must not fall through to curl (this if/elif chain is
    # load-bearing for that invariant).
    if shutil.which("brew"):
        if _fnm_brew_leg_declined():
            # _fnm_brew_leg_declined printed the reason and the manual alternative.
            pass
        else:
            print("[setup] installing fnm via brew...", flush=True)
            # C6 fix 2: HOMEBREW_NO_AUTO_UPDATE / HOMEBREW_NO_INSTALL_CLEANUP —
            # `_run` never sets `env=` on its own, so an un-opted-in `brew
            # install` ran a full `brew update` plus `brew cleanup`, which is
            # how this leg reached >50MB of the operator's UNRELATED cask/
            # formula caches for a single optional `fnm` install.
            brew_env = dict(os.environ)
            brew_env["HOMEBREW_NO_AUTO_UPDATE"] = "1"
            brew_env["HOMEBREW_NO_INSTALL_CLEANUP"] = "1"
            proc = _run(["brew", "install", "fnm"], timeout=TOOLCHAIN_BOOTSTRAP_SECS, env=brew_env)
            if proc.returncode == 0:
                print("[setup] fnm installed via brew")
            else:
                print(f"[setup] WARNING: brew install fnm failed — optional, core substrate unaffected; {fnm_manual}", file=sys.stderr)
    elif not shutil.which("curl"):
        print(f"[setup] WARNING: cannot install fnm — neither brew nor curl available; optional, core substrate unaffected; {fnm_manual}", file=sys.stderr)
    elif _fnm_curl_leg_declined():
        # _fnm_curl_leg_declined printed the reason and the manual alternative.
        pass
    else:
        # flush=True: the subprocess writes straight to the console, so an
        # unflushed "installing..." line landed AFTER the installer's own
        # failure output — the run read as if the failure preceded the attempt.
        print("[setup] installing fnm via official curl installer...", flush=True)
        try:
            curl_proc = subprocess.run(["curl", "-fsSL", "https://fnm.vercel.app/install"], capture_output=True, timeout=NETWORK_FETCH_SECS, **_NO_CONSOLE)
            if curl_proc.returncode != 0:
                # A failed/partial curl must
                # never feed its (possibly empty/garbage) stdout into `bash -s`;
                # short-circuit before spawning bash rather than joint-checking
                # both return codes only after both have already run.
                ok = False
            else:
                install_proc = subprocess.run(["bash", "-s", "--", "--skip-shell"], input=curl_proc.stdout, timeout=TOOLCHAIN_BOOTSTRAP_SECS, **_NO_CONSOLE)
                ok = install_proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        if ok:
            print("[setup] fnm installed via curl installer")
        else:
            print(f"[setup] WARNING: curl installer for fnm failed — optional, core substrate unaffected; {fnm_manual}", file=sys.stderr)


def _ensure_interpreter_dir_on_windows_path(check_only: bool) -> None:
    """C3 leg 1 — the third `_win_user_path_prepend` call site (`census` row 1
    named exactly two: the claude-CLI dir and the settings-home `bin` dir).
    `coordinator_core.ops.ensure_python3_exe_shim._install_shim` writes
    `python3.exe`/`python.exe` into the resolved interpreter's own directory
    (`py_dir`) but nothing ever prepended that directory, so a bare `python3`
    invocation could still resolve to whatever precedes `py_dir` on PATH.

    Gated on `_is_windows_shell()` explicitly (unlike the two existing sites,
    which rely on their caller — `_windows_health_steps` — already being
    reached only under that gate): this function is exercised directly by
    `coordinator_core/install/tests/test_interpreter_path_precedence.py` and
    must SKIP cleanly rather than mutate machine state when that test runs on
    POSIX.

    Same value-type preservation and idempotence as the two existing sites;
    does not refactor either of them.
    """
    if not _is_windows_shell():
        return

    from coordinator_core.ops.ensure_python3_exe_shim import _resolve_python_bin

    python_bin = _resolve_python_bin()
    if not python_bin:
        print(
            "[setup] WARNING: no interpreter resolved; skipping interpreter-dir PATH "
            "integration — bare-name `python3` invocation may still resolve to whatever "
            "precedes the intended interpreter on PATH.",
            file=sys.stderr,
        )
        return

    py_dir = Path(python_bin).resolve().parent if os.path.isabs(python_bin) else Path(python_bin).parent
    py_dir_win = _cygpath_w(str(py_dir))
    if not py_dir_win:
        print(
            f"[setup] WARNING: cygpath unavailable; cannot resolve Windows path for {py_dir}; "
            "skipping interpreter-dir PATH integration. Install cygpath (provided by MSYS2, "
            "Cygwin, or Git-for-Windows) and re-run install.",
            file=sys.stderr,
        )
        return

    win_path = _win_user_path_entries()
    if win_path is None:
        print(
            "[setup] WARNING: could not read Windows user PATH from HKCU\\Environment; "
            f"skipping interpreter-dir PATH integration. Add {py_dir_win} to your user "
            "PATH manually, or re-run install.",
            file=sys.stderr,
        )
        return

    entries, raw, value_type = win_path
    target = py_dir_win.rstrip("\\")
    already = any(
        e.rstrip("\\").lower() == target.lower()
        or os.path.expandvars(e).rstrip("\\").lower() == target.lower()
        for e in entries
    )
    if already:
        return

    if check_only:
        print(f"[install-substrate] would: add {py_dir_win} (interpreter dir) to Windows user PATH")
        return

    blocked = _refuse_machine_mutation(str(py_dir), what="add interpreter dir to Windows user PATH")
    if blocked:
        print(f"[setup] REFUSED: {blocked}", file=sys.stderr)
        return

    _win_user_path_prepend(py_dir_win, raw, value_type)
    print(f"[setup] added {py_dir_win} (interpreter dir) to Windows user PATH — open a new shell/Claude session for it to take effect")


def _windows_health_steps(bin_dst: Path, check_only: bool) -> None:
    # 3b: ensure the resolved bin dir on Windows user PATH.
    bin_dst_win = _cygpath_w(str(bin_dst))
    if not bin_dst_win:
        print(
            f"[setup] WARNING: cygpath unavailable; cannot resolve Windows path for {bin_dst}; "
            "skipping PATH integration — bare-name CLI invocation will fail. Install cygpath "
            "(provided by MSYS2, Cygwin, or Git-for-Windows) and re-run install.",
            file=sys.stderr,
        )
    else:
        win_path = _win_user_path_entries()
        if win_path is None:
            print(
                "[setup] WARNING: could not read Windows user PATH from "
                "HKCU\\Environment; skipping PATH integration — bare-name CLI "
                f"invocation will fail. Add {bin_dst_win} to your user PATH "
                "manually, or re-run install.",
                file=sys.stderr,
            )
        else:
            entries, raw, value_type = win_path
            target = bin_dst_win.rstrip("\\")
            already = any(
                e.rstrip("\\").lower() == target.lower()
                or os.path.expandvars(e).rstrip("\\").lower() == target.lower()
                for e in entries
            )
            if not already:
                if check_only:
                    print(f"[install-substrate] would: add {bin_dst_win} to Windows user PATH")
                else:
                    blocked = _refuse_machine_mutation(
                        str(bin_dst), what="add settings-home bin dir to Windows user PATH",
                    )
                    if blocked:
                        print(f"[setup] REFUSED: {blocked}", file=sys.stderr)
                    else:
                        _win_user_path_prepend(bin_dst_win, raw, value_type)
                        print(f"[setup] added {bin_dst_win} to Windows user PATH — open a new shell/Claude session for it to take effect")

    # 3b-ii (C3 leg 1): ensure the resolved interpreter's OWN directory is on
    # Windows user PATH too — the third `_win_user_path_prepend` call site.
    # `ensure_python3_exe_shim._install_shim` writes `python3.exe`/`python.exe`
    # into the resolved interpreter's `py_dir`, but nothing prepended that
    # directory before this leg; a bare `python3` invocation could still
    # resolve to whatever precedes `py_dir` on PATH. This leg is necessary but
    # not sufficient for the guarantee — see `prereq_probe.py :: probe_python`
    # (C3 leg 2) for the precedence ASSERTION this leg is checked against, and
    # this plan's C1 spike (docs/research/2026-09-11-appx-alias-vs-path-
    # precedence.md, recorded UNRUN) for why a live App Execution Alias is not
    # provably covered by a PATH prepend alone.
    _ensure_interpreter_dir_on_windows_path(check_only)

    # 3c-1: orphan AppX stub detection.
    local_app_data = os.environ.get("LOCALAPPDATA")
    for stub_name in ("python.exe", "python3.exe"):
        if not local_app_data:
            break
        candidate = Path(local_app_data) / "Microsoft" / "WindowsApps" / stub_name
        stub_path = str(candidate) if _orphan_appx_stub(str(candidate)) else ""
        if stub_path:
            print(f"[setup] Detected orphan AppX stub: {stub_path}")
            print("[setup]   Zero-byte reparse-point from an uninstalled Store Python package.")
            print("[setup]   Intercepts python3/python invocations via AppX App-Execution-Alias,")
            print("[setup]   popping the 'Select an app' picker (PATH lookup never runs).")
            print("[setup]   Regenerates if Store Python is reinstalled.")
            blocked = _refuse_machine_mutation(stub_path, what="delete orphan AppX python stub")
            if blocked:
                # Checked BEFORE the consent prompt below fires — prompting an
                # operator for permission to do something already refused is
                # worse than either outcome alone (Coordinator ruling on
                # state/bug-backlog/2026-08-06-coordinator-disable-machine-
                # mutation-cov-70b1bc2d3e77.yaml, follow-up). The message must
                # read as "the disable var is set", never as a failed probe or
                # a declined consent — _refuse_machine_mutation's own reason
                # string already carries that framing.
                print(f"[setup] REFUSED: {blocked}", file=sys.stderr)
            elif sys.stdin.isatty() and os.environ.get("COORDINATOR_NON_INTERACTIVE") != "1":
                try:
                    consent = input("[setup] Delete this orphan stub? [y/N] ")
                except EOFError:
                    consent = ""
                if consent[:1] in ("y", "Y"):
                    try:
                        os.remove(stub_path)
                    except OSError as exc:
                        print(f"[setup]   Could not delete: {exc}", file=sys.stderr)
                    else:
                        print("[setup]   Deleted.")
            else:
                # C3 leg 3: this text previously sat beside a PATH prepend
                # that could read as covering the hazard just left behind.
                # It does not — a live AppX App Execution Alias intercepts
                # python3/python regardless of PATH order (arm B; C1 spike
                # recorded UNRUN: docs/research/2026-09-11-appx-alias-vs-
                # path-precedence.md, agent-klabauter). No default changes
                # here — whether an unattended install should delete the
                # orphan stub is direction-class and stays undecided.
                print(
                    "[setup]   (non-interactive context: skipping deletion. This stub is left "
                    "in place; the Windows user-PATH additions made elsewhere in this install "
                    "do NOT protect against it — a live AppX App Execution Alias intercepts "
                    "python3/python invocations regardless of PATH order. Re-run in an "
                    "interactive shell to delete it, or delete it manually.)"
                )

    # 3c-2: store-alias-on-PATH warning
    py_resolved = shutil.which("python3") or shutil.which("python") or ""
    if "WindowsApps" in py_resolved:
        print(f"[setup] WARNING: python/python3 resolves under WindowsApps: {py_resolved}")
        print("[setup]   Install Python from python.org OR disable App Execution Aliases via")
        print("[setup]   Settings → Apps → Advanced app settings → App execution aliases.")

    # 3c-3: no-Python-at-all detection
    have_py = "yes" if shutil.which("py") else "no"
    if have_py != "yes" and not py_resolved:
        print("[setup] WARNING: neither py.exe nor python/python3 found.")
        print("[setup]   Install Python 3 from https://www.python.org/downloads/windows/ —")
        print("[setup]   the installer ships py.exe by default. Without it, python3.cmd has nothing to call.")


_WRITER_ID = "install-substrate"
"""`WRITE_SURFACE.writer_id`, extracted so the resolution-journal call
sites below (which run long before `WRITE_SURFACE` itself is assigned,
but always AFTER module load completes) and `WRITE_SURFACE` read one
spelling rather than risking drift between the two."""

# `resolution_journal.record_resolution`'s `clause_index` for each of this
# module's nine `ShapedClause` declarations — the position of that clause
# within `WRITE_SURFACE.clauses` below (0-indexed). Named here, read at
# each clause's write site, so a future clause insertion/reorder in
# `WRITE_SURFACE` is the ONE place that needs updating, not N scattered
# magic-number call sites.
_CLAUSE_AGENT_HELPER_FORWARDERS = 3  # clause 4 (comment numbering below)
_CLAUSE_SETUP_FILES = 4  # clause 5
_CLAUSE_SETUP_HOOK_FILES = 5  # clause 6
_CLAUSE_ML_FAMILY = 6  # clause 7
_CLAUSE_ML_EXPLICIT = 7  # clause 8
_CLAUSE_PLATFORM_LOCALIZE = 8  # clause 9
_CLAUSE_RM_FAMILY = 10  # clause 11
_CLAUSE_ORPHAN_SWEEP = 12  # clause 13
_CLAUSE_PRUNE_ORPHANED_STATIC = 13  # clause 14
_CLAUSE_CAREFUL_BACKUP = 14  # clause 15
# _CLAUSE_WHOAMI_COPY (formerly clause 22, `_c10a_steps` Step C10a-1's
# coordinator-whoami/ relocation copy) retired along with Steps C10a-1/2 --
# see `_c10a_steps` and the removed clauses 22-25 below.


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id=_WRITER_ID,
    source_module="coordinator_core.install.substrate",
    clauses=(
        # Clause 1 — Windows-only: `_percolation_and_path_steps` adds the
        # standalone claude-CLI directory to the Windows user PATH via
        # `[Environment]::SetEnvironmentVariable('PATH', ..., 'User')`.
        # Registry-backed but env-var SHAPED — `os-env-var`, not
        # `machine-local-key`. Distinct call site/value from clause 2 below;
        # collapsing the two would lose which directory a given machine got.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="os-env-var",
                    key="PATH",
                    reason=(
                        "Windows user PATH: claude-CLI directory, added in "
                        "_percolation_and_path_steps (native-Windows branch only)"
                    ),
                ),
            ),
        ),
        # Clause 2 — Windows-only: `_windows_health_steps` adds the
        # resolved settings-home bin directory to the Windows user PATH via
        # the same registry-backed `SetEnvironmentVariable` call, at a
        # separate call site with a separate value from clause 1.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="os-env-var",
                    key="PATH",
                    reason=(
                        "Windows user PATH: settings-home bin directory, added "
                        "in _windows_health_steps (native-Windows branch only)"
                    ),
                ),
            ),
        ),
        # Clause 3 — Windows-only, consent-gated: `_windows_health_steps`
        # deletes an orphan zero-byte AppX `python(3).exe` reparse-point
        # stub under `%LOCALAPPDATA%\Microsoft\WindowsApps\`, only after an
        # interactive "Delete this orphan stub? [y/N]" prompt. `effect=
        # "delete"` per DoE's ruling that consent-gated machine mutations
        # must carry a paper trail even when they remove rather than write.
        StaticClause(
            effect="delete",
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="%LOCALAPPDATA%\\Microsoft\\WindowsApps\\python.exe",
                    effect="delete",
                    reason="consent-gated orphan AppX stub removal (_windows_health_steps)",
                ),
                WriteSurfaceEntry(
                    kind="file-path",
                    path="%LOCALAPPDATA%\\Microsoft\\WindowsApps\\python3.exe",
                    effect="delete",
                    reason="consent-gated orphan AppX stub removal (_windows_health_steps)",
                ),
            ),
        ),
        # Clause 4 — the agent-helper forwarder generator: ONE discovery
        # mechanism (`_derive_agent_helper_target_map`, scanning
        # `coordinator/bin/`) feeding the extensionless POSIX-shaped
        # forwarder `_write_agent_forwarder` writes per discovered CLI.
        # SHAPED, not a frozen count of static entries — the map's size
        # varies with `coordinator/bin/`'s contents and is not enumerable
        # in source.
        #
        # Formerly a `.py`/`.cmd`/`.ps1` triple (ps1-launcher-class plan's
        # C3/C4). DR-365 condemns both the `.cmd` and `.ps1` legs outright;
        # C12 of docs/plans/2026-08-26-every-forwarder-that-can-reach-the-
        # door-does.md deletes both writers (`_write_agent_cmd_forwarder`'s
        # and `_write_agent_ps1_forwarder`'s gravestones, above) — this
        # clause's shape narrows to match what this generator itself writes
        # now. The native door image a door-eligible name also gets
        # (`_cut_over_to_native_door`) is a separate write path this clause
        # does not describe -- unchanged by C12, out of this row's scope.
        ShapedClause(
            discovered_by="_derive_agent_helper_target_map",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<agent-bin-dir>/<forwarder-name>",
            ),
        ),
        # Clause 5 — percolation, operator-preservable half:
        # `_percolation_and_path_steps` copies every entry of
        # `SETUP_TEMPLATE_FILES` (from `_load_setup_template_manifest`,
        # keyed off `_MANIFEST_ATTRS[0]`) into `<install_base>/.claude/
        # setup/`, a tree (not flat — nested entries like `lib/*.sh` land at
        # their relative sub-path). SHAPED: the manifest is read at runtime
        # from `coordinator/lib/setup-templates-manifest.py`, so the entry
        # set is neither static nor safe to flatten here (this plan's
        # anti-scope). `SETUP_TEMPLATE_EXEC_FILES` is not a second
        # destination set — it only flags the exec bit on entries already
        # in `SETUP_TEMPLATE_FILES`, so it earns no clause of its own.
        ShapedClause(
            discovered_by="_load_setup_template_manifest (SETUP_TEMPLATE_FILES)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<install_base>/.claude/setup/<relative-template-path>",
                reason=(
                    "write_strategy is per-entry (_write_strategy_for): "
                    "force on cold creation, else careful/refuse depending "
                    "on a git-tracked-ness probe of the destination — "
                    "operator edits under source control are preserved, "
                    "never force-overwritten"
                ),
            ),
        ),
        # Clause 6 — percolation, doctrine-tracked half: the same
        # destination tree, but for `SETUP_TEMPLATE_HOOK_FILES`
        # (`_MANIFEST_ATTRS[2]`), which `_percolation_and_path_steps`
        # always installs with `force_overwrite=True` — a genuinely
        # different overwrite story from clause 5 (repaired on re-install
        # rather than preserved), so it is kept as its own clause rather
        # than merged with clause 5's operator-preservable entries.
        ShapedClause(
            discovered_by="_load_setup_template_manifest (SETUP_TEMPLATE_HOOK_FILES)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<install_base>/.claude/setup/<relative-hook-path>",
                reason=(
                    "force_overwrite=True unconditionally (doctrine-tracked "
                    "template, repaired rather than preserved on "
                    "re-install); write_strategy (_write_strategy_for) "
                    "still gates the underlying copy the same as clause 5"
                ),
            ),
        ),
        # Clause 7 — the `<settings-home>/bin/` static manifest-driven ML
        # family: `_install_bin_resolvers`'s `ml_family()` closure copies
        # every `bin_manifest.ml_family` entry (from
        # `_load_bin_templates_manifest`'s `ML_FAMILY_FILES` group,
        # `coordinator/lib/bin-templates-manifest.py`) into `bin_dst`.
        # SHAPED: the manifest is read at runtime, same reasoning as clause
        # 5/6 above — never flattened here.
        ShapedClause(
            discovered_by=f"_load_bin_templates_manifest ({_BIN_TEMPLATE_MANIFEST_GROUP_ATTRS[0]})",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<settings-home>/bin/<ml-family-filename>",
                reason="force_overwrite=True unconditionally (ml_family closure)",
            ),
        ),
        # Clause 8 — the same `<settings-home>/bin/` surface, but for the
        # `ML_EXPLICIT_FILES` group, installed at Step 3 by
        # `_install_bin_resolvers`'s direct loop over
        # `bin_manifest.ml_explicit` — a separate manifest attribute, and a
        # separate (inline, non-closure) call site from clause 7, so kept
        # as its own clause per the discovered-by discriminator.
        ShapedClause(
            discovered_by=f"_load_bin_templates_manifest ({_BIN_TEMPLATE_MANIFEST_GROUP_ATTRS[1]})",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<settings-home>/bin/<ml-explicit-filename>",
                reason="force_overwrite=True unconditionally (Step 3 ml_explicit loop)",
            ),
        ),
        # Clause 9 — Step 3c's platform-localize hook: the
        # `PLATFORM_LOCALIZE_FILES` group, installed by its own loop in
        # `_install_bin_resolvers` (distinct call site/manifest attribute
        # from clauses 7/8).
        ShapedClause(
            discovered_by=f"_load_bin_templates_manifest ({_BIN_TEMPLATE_MANIFEST_GROUP_ATTRS[2]})",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<settings-home>/bin/<platform-localize-filename>",
                reason="force_overwrite=True unconditionally (Step 3c platform-localize loop)",
            ),
        ),
        # Clause 10 — the claude-home family: a STATIC, hand-maintained
        # 3-entry tuple (`_CH_FAMILY_FILES` — `.cmd` retention is an EM call,
        # DR-365's 2026-08-30 note), sourced from agent-klabauter's own
        # `coordinator/lib/claude-home/` (NOT DoE's `templates/bin/`, so
        # deliberately out of `bin-templates-manifest.py`/clauses 7-9 by
        # construction — see `_CH_FAMILY_FILES`'s own comment). Genuinely
        # enumerable in source, unlike the manifest-driven groups above, so
        # this is the STATIC form, not SHAPED.
        StaticClause(
            entries=tuple(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<settings-home>/bin/{name}",
                    reason="force_overwrite=True unconditionally (ch_family closure)",
                )
                for name, _exec_bit in _CH_FAMILY_FILES
            ),
        ),
        # Clause 11 — the resolver-shim family: SHAPED, because the shim's
        # filename is derived from the engine tree by shape
        # (`rm_family_names`) and a renamed (published) tree spells it
        # differently from `_RM_FAMILY_FILES`.
        ShapedClause(
            discovered_by="rm_family_names (resolver shim found by shape under the engine root)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<settings-home>/bin/<resolver-shim-name>",
                reason="rm_family closure, installed once per bin dir",
            ),
        ),
        # Clause 12 — `_write_bin_manifest`: the installer's own provenance
        # ledger, `<settings-home>/bin/.coordinator-bin-manifest.json`,
        # rewritten wholesale on every real (non-check-only) run with the
        # current complete write-set. Earns its own clause (rather than
        # folding into clauses 7-11) because clauses 13/14's delete legs
        # key directly off this file's prior contents.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<settings-home>/bin/{_BIN_MANIFEST_FILENAME}",
                    reason="installer's own provenance ledger (_write_bin_manifest)",
                ),
            ),
        ),
        # Clause 13 — `_sweep_orphaned_agent_helpers`: deletes marker-
        # carrying `<settings-home>/bin/` forwarders whose provenance test
        # (marker match AND absence from this run's complete agent-helper
        # write-set) both hold — orphaned launcher pairs left behind when a
        # CLI is deleted/renamed in `coordinator/bin/`. effect="delete";
        # SHAPED because the eligible name set is discovered per run, never
        # enumerable in source.
        ShapedClause(
            effect="delete",
            discovered_by="_sweep_orphaned_agent_helpers (marker-provenance orphan sweep)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<settings-home>/bin/<orphaned-forwarder-name>[.py|.cmd]",
                effect="delete",
                reason=(
                    "positive content-marker match "
                    "(_AGENT_FORWARDER_MARKER/_AGENT_CMD_FORWARDER_MARKER/"
                    "_LEGACY_CMD_MARKER) AND absence from this run's "
                    "agent-helper write set"
                ),
            ),
        ),
        # Clause 14 — `_prune_orphaned_static_bin_names`: deletes any
        # `<settings-home>/bin/` file named in the PREVIOUS
        # `.coordinator-bin-manifest.json` (clause 12) but absent from this
        # run's complete write-set — the general renamed/retired-name prune
        # (AC18), distinct provenance mechanism from clause 13's marker
        # sweep (a diff against this installer's own prior manifest, not a
        # content marker), so kept as its own delete clause.
        ShapedClause(
            effect="delete",
            discovered_by="_prune_orphaned_static_bin_names (previous-manifest diff)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<settings-home>/bin/<orphaned-bin-name>",
                effect="delete",
                reason=(
                    "name recorded in the PREVIOUS "
                    f"{_BIN_MANIFEST_FILENAME} but absent from this run's "
                    "current write-set"
                ),
            ),
        ),
        # Clause 15 — `_careful_write`'s disposable pre-overwrite backup
        # tree: `<install_base>/.claude/<_OVERWRITE_BACKUP_SUBDIR>/<relative
        # -path>.pre-install-<TIMESTAMP>.bak`, written only when
        # `write_strategy == "careful"` (clause 5's foreign-tracked branch)
        # AND content differs. SHAPED: the timestamp and relative-path
        # segment are runtime-computed, never enumerable in source — see
        # `_careful_write_backup_path`.
        ShapedClause(
            discovered_by="_careful_write_backup_path",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path=(
                    f"<install_base>/.claude/{_OVERWRITE_BACKUP_SUBDIR}/"
                    "<relative-template-path>.pre-install-<TIMESTAMP>.bak"
                ),
                reason=(
                    "disposable pre-overwrite backup, written before every "
                    "clause-5 'careful' write; never itself subject to the "
                    "next clobber (sibling of setup/, not inside it)"
                ),
            ),
        ),
        # Clause 16 — `run` Step 2: the four tracked `<settings-home>/
        # machine-local/` template files (`_TRACKED_ML_FILES`) — seeded
        # once when absent, preserved (with a diff-reference notice, no
        # overwrite) when present and operator-customized. STATIC: the
        # four names are a fixed, enumerable source constant.
        StaticClause(
            entries=tuple(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<settings-home>/machine-local/{name}",
                    reason=(
                        "seed-if-absent from the shipped template; "
                        "preserve-on-diff (notice only, never overwritten) "
                        "once an operator-customized copy exists"
                    ),
                )
                for name in _TRACKED_ML_FILES
            ),
        ),
        # Clause 17 — `run` Step 2b: `unreal.toml` concern-baseline file,
        # seeded once from `unreal.toml.example` when absent, never
        # subsequently touched.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<settings-home>/machine-local/{_ML_UNREAL_TOML_NAME}",
                    reason="seed-if-absent from unreal.toml.example (Step 2b); never overwritten thereafter",
                ),
            ),
        ),
        # Clause 18 — `run` Step 2c: the live `registry.toml`, seeded once
        # from `registry.toml.example` when absent. Distinct from clause 21
        # below, which mutates this SAME file's `concerns` array in place
        # on every run once it exists — a seed vs. a structured-key merge,
        # kept as separate clauses per their separate mechanisms.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<settings-home>/machine-local/{_ML_REGISTRY_TOML_NAME}",
                    reason="seed-if-absent from registry.toml.example (Step 2c); never overwritten thereafter",
                ),
            ),
        ),
        # Clause 19 — `run` Step 3f: `hardware.toml` concern-baseline file,
        # seeded once from `hardware.toml.example` when absent; values are
        # subsequently written by `detect-hardware.sh`, not by this module.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<settings-home>/machine-local/{_ML_HARDWARE_TOML_NAME}",
                    reason="seed-if-absent from hardware.toml.example (Step 3f); never overwritten thereafter",
                ),
            ),
        ),
        # Clause 20 — `run` Step 3c-ii: `settings-manifest.md`, installed
        # via `_install_one` with `force_overwrite=False` — same preserve-
        # on-diff policy as any non-code/non-forced template.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<settings-home>/{_SETTINGS_MANIFEST_FILENAME}",
                    reason="_install_one, force_overwrite=False (preserve-on-diff, Step 3c-ii)",
                ),
            ),
        ),
        # Clause 21 — `_register_hardware_concern` (Step 3g): merges
        # `"hardware"` into `registry.toml`'s `concerns` array in place,
        # preserving every other entry already present — a
        # `structured-file-key` merge (tmp-write + `os.replace`), never a
        # whole-file overwrite, distinct from clause 18's one-time seed.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="structured-file-key",
                    key="concerns[]=hardware",
                    path=f"<settings-home>/machine-local/{_ML_REGISTRY_TOML_NAME}",
                    reason=(
                        "_register_hardware_concern inserts \"hardware\" into "
                        "the concerns array (inline or multiline form), "
                        "preserving pre-existing entries; tmp-write + "
                        "os.replace, idempotent no-op if already present"
                    ),
                ),
            ),
        ),
        # Clause 22 — RETIRED (docs/plans/2026-09-26-inbox-blitz-agent-klabauter-
        # fixes-doe-thread.md chunk C2, item 1). Formerly `_c10a_steps` Step
        # C10a-1's `coordinator-whoami/` tree copy from either the legacy
        # install-base location or the plugin's `whoami/` source into
        # `<settings-home>/coordinator-whoami/`. No longer written —
        # `coordinator_whoami` ships no package source to relocate on any
        # current box. Entry kept (not removed), same precedent as clause
        # 28/29 below, so a stale settings-home copy left by a
        # pre-retirement install remains a recognized prune candidate.
        StaticClause(
            effect="delete",
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<settings-home>/{_WHOAMI_DIRNAME}/",
                    effect="delete",
                    reason="RETIRED: never written; `_retire_whoami_residue` removes the stale copy a pre-retirement install left",
                ),
            ),
        ),
        # Clause 23 — RETIRED (same chunk as clause 22). Formerly
        # `_c10a_steps` Step C10a-1's removal of the legacy
        # `<install_base>/.claude/coordinator-whoami` REAL directory ahead
        # of clause 24 replacing it with a compat pointer.
        StaticClause(
            effect="delete",
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<install-base>/.claude/{_WHOAMI_DIRNAME}",
                    effect="delete",
                    reason="RETIRED: no longer written — Step C10a-1's legacy-dir removal is deleted (item 1). Entry stays declared, unwritten, for stale-residue recognition on a pre-retirement box",
                ),
            ),
        ),
        # Clause 24 — RETIRED (same chunk as clause 22). Formerly the
        # compat pointer replacing the removed legacy directory (clause
        # 23) — `mklink /J` junction on MSYS/MINGW/CYGWIN (via `cygpath`),
        # `Path.symlink_to` on POSIX.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<install-base>/.claude/{_WHOAMI_DIRNAME}",
                    reason="RETIRED: no longer written — Step C10a-1's compat pointer is deleted (item 1). Entry stays declared, unwritten, for stale-residue recognition on a pre-retirement box",
                ),
            ),
        ),
        # Clause 25 — RETIRED (same chunk as clause 22). Formerly
        # `_c10a_steps` Step C10a-2's `coordinator.whoami_src`
        # machine-local key.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="machine-local-key",
                    key="coordinator.whoami_src",
                    reason="RETIRED: no longer written — Step C10a-2's registry-key set is deleted (item 1). Entry stays declared, unwritten, so a stale key left by a pre-retirement box remains a recognized prune candidate",
                ),
            ),
        ),
        # Clause 26 — RETIRED. Formerly `_c10a_steps` Step C10a-3's removal
        # of the legacy `<install_base>/.claude/.coordinator-venv`
        # directory. Kept declared/unwritten per the clause 22-25 precedent.
        StaticClause(
            effect="delete",
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path=f"<install-base>/.claude/{_LEGACY_VENV_DIRNAME}",
                    effect="delete",
                    reason="RETIRED: no longer written — Step C10a-3 is deleted. Entry stays declared, unwritten, for stale-residue recognition on a pre-retirement box",
                ),
            ),
        ),
        # Clause 27 — `_fnm_step`: an unbounded third-party installer
        # invocation (`brew install fnm`, or `curl https://fnm.vercel.app/
        # install | bash -s -- --skip-shell` when brew is absent), gated by
        # `_refuse_machine_mutation` (landed after this writer's own audit,
        # commit 1720a985 — not this clause's concern to change). No kind
        # in the frozen eight-kind vocabulary honestly expresses "ran a
        # third-party installer whose own filesystem footprint is not
        # enumerable from here" — `file-path` is the least-dishonest
        # choice (fnm ends up somewhere on disk), and the free-text
        # `reason` carries the actual truth rather than a flattering
        # kind. This is the stated-reason escape hatch, not an invented
        # ninth kind.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<unknown — brew-managed or fnm.vercel.app installer-chosen fnm install location>",
                    reason=(
                        "installs the third-party `fnm` binary via `brew "
                        "install fnm` if brew is present, else `curl -fsSL "
                        "https://fnm.vercel.app/install | bash -s -- "
                        "--skip-shell`; that curl leg is opt-in only "
                        "(interactive consent or COORDINATOR_INSTALL_FNM=1) "
                        "and never runs on Windows, where the installer "
                        "rejects the platform outright; gated by "
                        "_refuse_machine_mutation (commit 1720a985); "
                        "skipped entirely if fnm is "
                        "already on PATH; failure is a WARNING, not fatal "
                        "(optional, core substrate unaffected); this "
                        "writer cannot enumerate or reverse what either "
                        "installer actually does to the machine — declared "
                        "via the stated-reason escape hatch rather than "
                        "left silently undeclared"
                    ),
                ),
            ),
        ),
        # Clause 28 — RETIRED 2026-08-29 (docs/plans/2026-08-26-every-
        # forwarder-that-can-reach-the-door-does.md C12). Formerly
        # `_write_ps1_policy_status` (ps1-launcher-class plan, C4): the
        # `.ps1` execution-policy verdict's durable, findable-later surface
        # (AC13), at `<settings-home>/ps1-policy-gate-status.json`. DR-365
        # condemns the `.ps1` leg outright; with `_emit_and_verify_ps1_
        # forwarders`/`policy_gate.py` deleted (see their gravestones
        # above), nothing computes a verdict for this file to record.
        # Entry stays declared, unwritten — same precedent as clause 29
        # below — so a stale status file left by a pre-C12 install remains
        # a recognized prune candidate for `_prune_orphaned_static_bin_names`
        # rather than an orphan outside that mechanism.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings-home>/ps1-policy-gate-status.json",
                    reason=(
                        "RETIRED 2026-08-29: no longer written — "
                        "_write_ps1_policy_status/_emit_and_verify_ps1_"
                        "forwarders/policy_gate.py are deleted with the "
                        ".ps1 leg (DR-365). This entry stays declared, "
                        "unwritten, so a stale status file left by a "
                        "pre-C12 box remains a recognized prune candidate "
                        "for _prune_orphaned_static_bin_names rather than "
                        "an orphan outside that mechanism"
                    ),
                ),
            ),
        ),
        # Clause 29 — the site-packages pointer, RETIRED (docs/plans/
        # 2026-08-18-retire-coordinator-venv.md chunk C2; originally
        # 2026-08-10-interpreter-surface-four-asks.md chunk C5):
        # `ensure_coordinator_venv` used to publish
        # `<settings-home>/bin/hook-sitepackages.txt` on every real success
        # exit for a sibling repo's hook bootstrap to read. That authorship
        # is retired outright, not repointed — every rung of DoE's
        # `_hook_venv_inject.py::_resolve_site_packages` ladder is
        # unreachable for a machine interpreter. Entry kept (not removed) as
        # a STATIC clause, unchanged in shape, so a stale pointer left by a
        # pre-migration box stays a recognized prune candidate — Step 3e's
        # union no longer names it, so `_prune_orphaned_static_bin_names`
        # removes it.
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings-home>/bin/hook-sitepackages.txt",
                    reason=(
                        "RETIRED 2026-08-18: no longer written by "
                        "ensure_coordinator_venv (chunk C2 deleted "
                        "_write_sitepackages_pointer outright, not "
                        "repointed — every DoE ladder rung is unreachable "
                        "for a machine interpreter). This entry stays "
                        "declared, unwritten, so a stale pointer left by a "
                        "pre-migration box remains a recognized prune "
                        "candidate for _prune_orphaned_static_bin_names "
                        "rather than an orphan outside that mechanism"
                    ),
                ),
            ),
        ),
    ),
)
"""This writer's declared surface — 29 clauses (C3c/C3c2's original six,
the follow-on dispatch's nine (7-15): the `<settings-home>/bin/`
static-manifest-driven families (clauses 7-9, SHAPED), the two
hand-maintained static families (clauses 10-11, STATIC), the installer's
own provenance ledger (clause 12), its two delete legs (clauses 13-14), and
the `_careful_write` disposable backup tree (clause 15) — plus a further
dispatch's eleven (16-26), closing
``state/debt-backlog/2026-08-06-write-surface-declarations-must-live-wit-e49b9cfd8ad1.yaml``:
the `<settings-home>/machine-local/` seeding family (clauses 16-19: tracked
templates, unreal.toml, registry.toml, hardware.toml), `settings-manifest.md`
(clause 20), the `concerns[]` structured-key merge (clause 21), the
`_c10a_steps` whoami/venv group (clauses 22-26: tree copy, legacy-dir
delete, compat-pointer creation, `coordinator.whoami_src` key — clauses
22-25 RETIRED 2026-09-26 (docs/plans/2026-09-26-inbox-blitz-agent-klabauter-fixes-
doe-thread.md chunk C2, item 1), kept declared/unwritten per the clause
28/29 precedent — and legacy-venv delete (clause 26, RETIRED with Step
C10a-3)), clause 27 (`_fnm_step`'s brew/curl third-party `fnm`
installer leg, declared via the stated-reason escape hatch rather than left
silently undeclared — no kind in the frozen eight-kind vocabulary honestly
expresses an unenumerable third-party installer footprint) — see
``state/audits/2026-08-06-install-substrate-write-surface-completeness.md``
refs C/D/E/F/G/I/W/X/Y/Z/AB for the census this closed. Clause 28
(formerly `_write_ps1_policy_status`'s `<settings-home>/ps1-policy-gate-
status.json` status file, ps1-launcher-class plan C4, AC13 — RETIRED
2026-08-29, docs/plans/2026-08-26-every-forwarder-that-can-reach-the-door-
does.md C12, with the rest of the `.ps1` leg), then clause 29
(`ensure_coordinator_venv`'s `<settings-home>/bin/hook-sitepackages.txt`
site-packages pointer, 2026-08-10-interpreter-surface-four-asks.md chunk
C5) is the current closing clause. `write_strategy` (`_write_strategy_for`,
force/careful/refuse) has
no field of its own on `WriteSurfaceEntry` — it is expressed via the
free-text `reason` on clauses 5, 6, and 15 rather than left unstated, since
those are the entries it actually attaches to."""


def _same_root(a: str, b: str) -> bool:
    """True when two engine-root selectors name the same directory (case/symlink-normalised)."""
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="install-substrate")
    parser.add_argument("--setup-only", action="store_true")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument(
        "--engine-root", default=None, metavar="PATH",
        help=(
            "Explicit agent-klabauter engine root, for a cold install with no "
            "machine-local registry yet. Outranks every discovered rung "
            "(sets COORDINATOR_ENGINE_ROOT, which coordinator_engine_root's "
            "Rung 1 already reads ahead of the machine-local registry) — see coordinator_core/engine_root.py."
        ),
    )
    args = parser.parse_args(argv)
    # `is not None`, not truthiness: an
    # explicit `--engine-root ""` must not silently degrade to whatever rung
    # would otherwise fire; it is passed through so downstream path
    # validation rejects it loudly instead.
    overlay = (
        {"COORDINATOR_ENGINE_ROOT": args.engine_root}
        if args.engine_root is not None
        else {}
    )
    if args.engine_root is not None and (
        not args.engine_root or not Path(args.engine_root).is_dir()
    ):
        # Validate at parse time so a
        # typo'd path fails here, at the flag that caused it, rather than
        # degrading into a less legible failure downstream in run().
        print(
            f"install-substrate: --engine-root {args.engine_root!r} is not "
            "an existing directory",
            file=sys.stderr,
        )
        return 1
    pinned = os.environ.get("COORDINATOR_ENGINE_ROOT")
    if args.engine_root is not None and pinned and not _same_root(pinned, args.engine_root):
        print(
            f"install-substrate: engine-root-conflict: pinned COORDINATOR_ENGINE_ROOT={pinned} "
            f"differs from --engine-root={args.engine_root}; refusing before any write",
            file=sys.stderr,
        )
        return 1
    try:
        with env_overlay(overlay):
            return run(setup_only=args.setup_only, check_only=args.check_only)
    except SubstrateFatalError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
