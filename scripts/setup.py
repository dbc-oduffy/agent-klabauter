#!/usr/bin/env python3
"""scripts/setup.py — agent-klabauter standalone setup script (cross-platform).

AUTHORITATIVE REGISTRATION SURFACE for the agent-install contract of BOTH
Agent-klabauter AND agent-klabauter — docs/install/agent-install-manifest.json
(this repo) and docs/install/klabauter-agent-install-manifest.json (the
published mirror's INSTALL.md instructs the same invocation) both point
``standalone_setup_script.posix``/``.windows`` at this one file (see § C6
backlink below for why one script replaced the former POSIX/PowerShell
twins). `resolve_repo_identity` tells the two trees apart at runtime so
registration (Responsibility 3) writes the right key for whichever repo is
actually running it.

Responsibilities:
  1. Step Zero system prerequisite checks (Python 3.11+, behavior-verified).
  2. coordinator-claude sibling-dep check (hard — PM ruling 2026-08-03: "klabauter-agent-klabauter
     is useless without DoE/coordinator-claude to wire into, it's a 100% hard dep for
     us"). Fails loud (exit 90) when missing/broken, unless the
     --skip-dep-check + --accept-missing-deps-risk override pair is supplied.
  3. AUTHORITATIVE idempotent registration, branched on `resolve_repo_identity`:
     running from agent-klabauter, machine-local set repos.agent_klabauter AND
     machine-local set engine.working_repos.agent_klabauter (same resolved value,
     unchanged from before the branch existed); running from agent-klabauter,
     machine-local set repos.agent_klabauter ONLY (neither agent_klabauter key is
     written — see `register_agent_klabauter_root`'s docstring for why). Neither identity
     resolvable: fail loud (exit 95), never guessed. Guard (both identities): if
     machine-local is absent (coordinator-claude hard-dep not installed) AND
     the override pair was NOT supplied, fail loud (exit 90) — the same contract as
     the dep check above, since step 2 already exited before reaching here in the
     un-overridden case; this guard only matters when the override pair WAS supplied
     (step 2 skipped) and coordinator-claude is genuinely absent, in which case
     registration degrades gracefully (advisory, exit 0) — the operator already
     accepted the risk. Fail loud ONLY when machine-local IS present but the set
     fails, or when the override pair was not supplied.
  4. Verification: `import coordinator_core` from AGENT_KLABAUTER_ROOT.
  4b. Verification: PowerShell dialect guard ARMED state (`check_dialect_guard_armed`) —
      makes a disarmed `_dialect.py` (ImportError -> SILENT) loud at install time,
      naming the interpreter(s) probed. A disarmed guard exits 98 after the remaining
      steps; this check does not arm the guard (see C2 of
      docs/plans/2026-08-17-machine-first-install-surface.md).
  5. Post-install health probe (bin/agent-klabauter-doctor-probe.py --step-zero --required-only)
     as best-effort; runs only the 4 required probes, not all 26.
  (There is no `coordinator_whoami` provisioning step. The package is RETIRED —
     this chain used to pip-install it editable under the operator's
     `coordinator.python` general pin, and that step is deliberately absent, not
     lost. Restoring it would reinstall a package the fleet removed on purpose,
     which is precisely the silent self-revert its retirement had to disarm.)

Spec backlink: pln-agent-klabauter-install-doctor-system-f-537d61 § C2
Spec backlink: pln-agent-klabauter-pure-python-shop-retire-0f8aee § C6
  (this file replaces scripts/setup.sh + scripts/setup.ps1 — one cross-platform
  naked-Python installer instead of a bash/PowerShell twin pair, per the
  project's pure-Python-shop mandate; DR-047/DR-059).
Spec backlink: ~/.claude/plugins/coordinator-claude/coordinator/docs/wiki/agent-install-contract.md
Resolver reference: this file's own `resolve_agent_klabauter_root` (AGENT_KLABAUTER_ROOT ladder)
  and `_resolve_coordinator_claude_root` (coordinator-claude sibling ladder) —
  the bash `coordinator-agent-klabauter-root.sh` reference this docstring previously
  named is retired (pure-Python-shop mandate, DR-047/DR-059; § C6 above).

Usage:
  python3 scripts/setup.py [--i-am-agent] [--skip-dep-check --accept-missing-deps-risk]
                            [--agent-klabauter-live-root <path>] [--coordinator-root <path>]
                            [--with-test-deps]
                            [--register-only] [--deps-only] [--check [--skip-fleet-test-env | --record-fleet-test-env-baseline]] [--host codex,agy,grok,muse,mistral]
                            [--skip-hosts a,b] [--warm on|off] [--repair forwarders|doctrine] [--help]

Negative-spec:
  coordinator_core is NOT stdlib-only — pyproject.toml's [project].dependencies
  array declares its REQUIRED deps. This script DERIVES that list from
  pyproject.toml at run time (tomllib) rather than hardcoding it, so the
  provisioned set cannot drift from the declared set as deps are added/removed.
  MACHINE-FIRST (PM ruling 2026-08-17, superseding DR-307's healthy-venv
  prior-consent branch and the retired --break-system-packages flag): the
  installer enumerates the PREDICTABLE set of interpreters declared
  consumers actually resolve to (at minimum its own resolved interpreter and
  bare `python3` on PATH — see `enumerate_provisioning_candidates`) and
  plain `pip install`s the declared deps AND the agent-klabauter package itself
  (`-e .`, so `[project.scripts]` console entrypoints materialise) into
  EACH, with NO override flag ever passed. A candidate found PEP-668
  externally-managed is a DESIGNED REFUSAL (exit 96,
  EXIT_INTERPRETER_UNSUPPORTED), naming that interpreter and the consumer
  that resolves to it — never an automatic fallback and never
  --break-system-packages, EXCEPT the single narrow exception below. See §
  Dependency provisioning below.
  The single narrow exception (docs/install/cloud-environment.md):
  a caller passing the internal-only `--i-assert-no-other-consumer` opt-in,
  honoured ONLY on Linux with effective uid 0 (fail-closed everywhere else —
  the flag is itself a refusal off that host), reaches
  `--break-system-packages` in the pip argv for a guarded interpreter. This
  is not a general override: it is not documented in --help, not in the
  agent-install manifest's override_flags, and is asserted against a
  resident property (no other consumer of that interpreter), not a bare
  "proceed anyway" — this narrows rather than reopens
  the 2026-08-17 ruling.
  Does NOT install the [project.optional-dependencies].test extra by default —
  the installer's job is the ENGINE, not the dev loop, and pytest plugins
  auto-load into every OTHER repo's pytest run on the same interpreter, so
  provisioning them unasked mutates machine state well outside this repo's
  blast radius. What it DOES do unconditionally is CHECK the declared test
  floor and print the exact one-line remediation when the machine is behind it
  (§ Test tooling below) — the F2 hole was undeclared tooling, and a
  declaration nobody probes is the same hole with better paperwork. Pass
  --with-test-deps to actually install it. Both the check and the install
  derive from the SAME [project.optional-dependencies].test array; there is no
  second hardcoded list.
  Does NOT seed harness plugin-enablement state into settings.local.json — that seed
  step was removed; ~/.claude / coordinator surfaces remain out of scope for this
  script.
  Does NOT hardcode AGENT_KLABAUTER_ROOT — resolves via flag -> env -> repo-root ladder.
  Does NOT hardcode the coordinator-claude sibling-dir — resolves via
  --coordinator-root flag -> COORDINATOR_CLAUDE_ROOT env -> the content root
  (`read_content_root()`) -> sibling-dir default, so a packaging installer (e.g.
  example-os-repo) can inject the location instead of relying on side-by-side git
  clone placement. The sibling-dir default is the only rung that guesses, and
  it is existence-gated: an unverified guess comes back flagged in the source
  string, never as if it had resolved. See `_resolve_coordinator_claude_root`
  for each rung's rationale and precedence.
  Does NOT shell out to bash/PowerShell anywhere in this file — the whole
  installer is naked Python (subprocess is used only to invoke OTHER Python
  interpreters/venvs, the `machine-local` / `pip` executables, and — only
  after explicit interactive (non-agent) consent — `brew` to remove a guarded Homebrew
  Python, see `_offer_homebrew_removal`).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import types
from dataclasses import dataclass, replace as _dc_replace
from datetime import datetime, timezone
from enum import Enum, auto
from pathlib import Path
from typing import Optional, Sequence

# Exit-code 93 is the agent-install contract's reserved code for the
# --skip-dep-check / --accept-missing-deps-risk flag-pair violation.
EXIT_FLAG_PAIR_VIOLATION = 93

# Exit-code 90 is the agent-install contract's reserved code for a hard dep
# missing/broken with no override supplied — the SAME code
# coordinator_core.install.dep_check's consent-gate and
# coordinator_core.ops.setup_chain_walker.consent_gate raise for the
# identical condition (contract § exit-code 90), so a caller distinguishing
# entrypoints by exit code sees one contract, not two.
EXIT_HARD_DEP_MISSING = 90

# Exit-code 94: a `severity: "hard"` post-install health probe (bin/agent-klabauter-
# doctor-probe.py --step-zero) reported a non-"pass" status -- e.g.
# `agent-klabauter.root.resolve` genuinely failing to resolve AGENT_KLABAUTER_ROOT after
# registration. Distinct from EXIT_HARD_DEP_MISSING (90, a missing
# DEPENDENCY caught before installation proceeds) -- this fires AFTER
# registration/import have already succeeded, when the post-install
# self-check itself finds the install did not actually take. Reserved here
# (not yet in any external contract doc) since `run_health_probe` returning
# a bool is new; if a downstream consumer starts depending on this code,
# document it alongside EXIT_HARD_DEP_MISSING/EXIT_FLAG_PAIR_VIOLATION.
EXIT_HEALTH_PROBE_HARD_FAILURE = 94

# Exit-code 98: `check_dialect_guard_armed` found the PowerShell dialect guard
# disarmed (tree_sitter / tree_sitter_pwsh not importable) under the engine
# interpreter or bare `python3`; the FAIL line names each interpreter.
EXIT_DIALECT_GUARD_DISARMED = 98

# Exit-code 95: this script is BOTH agent-klabauter's AND agent-klabauter's
# standalone installer (docs/plans/2026-07-31-claude-klabauter-oss-release.md
# §150/§626; docs/install/klabauter-agent-install-manifest.json's
# standalone_setup_script), but the two trees need different registrations --
# see `resolve_repo_identity`. Raised when neither identity's positive marker
# is present, so registration has no reliable signal to act on. Distinct from
# EXIT_HARD_DEP_MISSING (90, a missing DEPENDENCY): this is a missing SELF-
# IDENTITY, and guessing here would poison the working-repo discriminant
# rather than merely fail an install step, so this failure is never
# degradable via --skip-dep-check/--accept-missing-deps-risk the way the
# dependency checks are.
EXIT_REPO_IDENTITY_UNRESOLVED = 95

# Exit-code 96: a DESIGNED REFUSAL, not a failure. Reached when an interpreter
# turns out PEP-668 externally-managed at pip time (the marker probe said
# unguarded), or the container opt-in is refused off Linux/root; provisioning
# would require an override this installer will never pass. A guarded
# interpreter found by the probe is served by engine-site instead.
#
# WHY A RESERVED CODE RATHER THAN STDERR PROSE: coordinator-content-repo's settings-home
# post-condition (the declare half of the 4b declare/prove split, memo
# 2026-08-17-coordinator-content-repo-em-coordinator-install-entry-resolve-from-manifest.md
# § Question 2) is phrased outcome-conditional -- provisioned, OR a designed
# refusal -- and both conform. A test can only tell those apart from a genuine
# break if the discriminator is machine-readable: prose drifts, so a test pinned
# to a phrase fails on a wording change and passes on a real break. Declared in
# `docs/install/agent-install-manifest.json`'s entry_point_contract as
# `refusal_exit_code` so the contract carries it, not just this constant.
#
# NEGATIVE SPEC: never reuse this for a genuine provisioning failure. A caller
# that cannot distinguish "refused by design, box needs a supported interpreter"
# from "the install broke" is exactly what this code exists to prevent, and
# widening it to mean both restores the ambiguity at the price of having spent a
# code on it.
#
# EMITTER: the machine-first-install-surface plan's C2 owns the raise site (that
# plan carries the PM ruling this refusal implements). Reserved and contracted
# here so C2 uses this value rather than minting a second one, and so DoE can
# write their post-condition against a literal today.
EXIT_INTERPRETER_UNSUPPORTED = 96

# A shared interpreter's global `coordinator_core` is editable-installed from a
# agent-klabauter dev tree. PM ruling, repeatedly restated: the box-wide engine
# is the published agent-klabauter one, never the dev tree. A agent-klabauter run never
# editable-installs itself (`provision_deps` `installs_engine`), so finding
# this state means some earlier writer put it there; refused, not repaired,
# because the correct target is a checkout this run does not own.
EXIT_ENGINE_AT_DEV_TREE = 97

# The clone holds an older engine than the installed one, and --replace-newer-engine was not passed.
EXIT_OLDER_ENGINE = 99

# Windows-only: suppresses the console-popup a subprocess spawn otherwise
# triggers when this installer is invoked from a headless/GUI parent
# (agent dispatch, packaging installer). getattr(...) resolves to 0 (no-op)
# on macOS/Linux, where CREATE_NO_WINDOW does not exist.
def _exit_flushed(code: int) -> None:
    """`sys.exit(code)` after flushing both streams: under `> log 2>&1` the
    stdout block buffer and the stderr diagnosis must both land before teardown."""
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(code)


def _require_python_311() -> None:
    """Refuse to run under an interpreter older than 3.11, before any write.

    One guard, two call sites: module level (ahead of the `coordinator_core`
    imports, which need 3.11) and `resolve_python`. It fails fast and names the
    interpreter rather than re-exec'ing into a PATH `python3`: a pre-3.11 host
    lacks `tomllib`, and a run that limps on writes verdicts and registrations
    from a blind position (a 3.9 run once wrote `HOOK PLANE: UNARMED` falsely
    because the registry rungs were unreadable). The operator picks the
    interpreter; this script does not guess a second one.
    """
    if sys.version_info >= (3, 11):
        return
    got = f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}"
    print(
        f"FAIL [hard] python — Python 3.11+ required; this run is {got} at "
        f"{sys.executable or '<unknown interpreter>'}. Nothing was written.",
        file=sys.stderr,
    )
    print(
        "  Remediation: re-run under a Python 3.11+ interpreter, e.g. "
        "python3 scripts/setup.py (python3 = a 3.11+ interpreter, or its full path); install one from "
        "https://www.python.org/downloads/ if none exists.",
        file=sys.stderr,
    )
    alias_line = _python_alias_stub_line()
    if alias_line:
        print(alias_line, file=sys.stderr)
    _exit_flushed(1)


def _python_alias_stub_line() -> "str | None":
    """Remediation line for a python App Execution Alias stub on PATH, else None.

    Detection is `prereq_probe`'s (the module `setup_chain_walker` gates on), so this
    script and the chain-walk agree. None off Windows, or when the probe cannot load
    (a pre-3.11 interpreter reaches here before `coordinator_core` is importable).
    """
    if sys.platform != "win32":
        return None
    try:
        root = str(Path(__file__).resolve().parents[1])
        if root not in sys.path:
            sys.path.insert(0, root)
        from coordinator_core.install import prereq_probe

        hit = prereq_probe._stub_class_ahead_of_resolved(sys.executable or "")
    except Exception:  # noqa: BLE001 - diagnostic only; the caller's verdict stands
        return None
    if hit is None or hit[0] != "WindowsApps App Execution Alias":
        return None
    return (
        f"  WindowsApps App Execution Alias stub on PATH ({hit[1]}): disable it "
        "(Settings > Apps > Advanced app settings > App execution aliases), then re-run."
    )


_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
def _print_child_detail(proc) -> None:
    """Print a failed child's own last line of output, if it left one.

    Exists because the four `machine-local set` spawns above were losing their
    child's diagnostic entirely -- console-suppressed with no std-stream kwarg,
    so CPython omitted STARTF_USESTDHANDLES and the output went into a
    window-less console nobody can read. The remediation lines printed beside
    these calls tell an operator what to run; this tells them what went wrong.
    Defensive on both attributes: a caller that did not capture has neither.
    """
    detail = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "")
    lines = detail.strip().splitlines() if isinstance(detail, str) else []
    if lines:
        print(f"  Cause: {lines[-1]}", file=sys.stderr)


# This installer's over-a-minute bounds are members of the named `install`
# timeout family and are read from it rather than
# re-typed here, so the whole carve-out is auditable as one table. The import
# is module-level and eager on purpose: this file always ships at
# `<repo>/scripts/setup.py` in BOTH trees that invoke it (see the module
# docstring's manifest backlink), and both carry `coordinator_core`. A tree
# where it is absent cannot be installed by this script anyway — Responsibility
# 4 is `import coordinator_core` — so failing here says the same thing sooner.
# `coordinator_core.install.timeouts` itself is bare integers, importable long
# before any dependency has been provisioned. The sub-minute probe bounds
# scattered below stay literals: those are wedged-child guards on our own
# fast checks, and admitting them here would blur what the family is for.
_require_python_311()  # before the coordinator_core imports below, which need 3.11
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from coordinator_core import machine_local_spawn  # noqa: E402
from coordinator_core.install.timeouts import (  # noqa: E402
    HOST_ENROLL_SECS,
    PACKAGE_INSTALL_SECS,
    PLATFORM_UNINSTALL_SECS,
)
from coordinator_core.engine_root import (  # noqa: E402
    _maybe_emit_engine_root_retired as _emit_agent_klabauter_root_retired,
)

HELP_TEXT = """\
Agent-klabauter installer — sets up the coordinator control-plane engine.

Checks prerequisites (Python 3.11+), installs coordinator_core's declared
dependencies, registers this repo in the machine-local registry, verifies the
engine imports, and runs a health probe. Safe to re-run at any time.

Usage: python3 scripts/setup.py [OPTIONS]     (Windows: python scripts\\setup.py)

Options:
  --i-am-agent                       Suppress interactive prompts (non-interactive agent dispatch)
  --skip-dep-check                   Skip dependency checking (pair with --accept-missing-deps-risk)
  --accept-missing-deps-risk         Accept hallucination risk from missing deps (pair with --skip-dep-check)
  --agent-klabauter-live-root <path>               Explicit AGENT_KLABAUTER_ROOT override (default: AGENT_KLABAUTER_ROOT env -> repo-root)
  --coordinator-root <path>          Explicit coordinator-claude root override (default: COORDINATOR_CLAUDE_ROOT env -> sibling-dir)
  --native-programs <dir>            Folder with the native engine's programs (<system>/engine), for an engine that
                                      carries none; remembered for later installs, '' forgets it. A program of
                                      another build is refused. Without one the Python engine answers
  --replace-newer-engine             Install this clone's engine although a newer one is installed; without it that is
                                      refused with exit 99, naming both source commits
  --with-test-deps                   Also install the declared test extra (pytest + plugins). Off by
                                      default: the installer provisions the engine, not the dev loop
  --register-only                    Skip Step Zero + dep check; run registration + verification only.
                                      Skips dependency provisioning and the bin-forwarder members it
                                      does not already see; it reports what it skipped and never claims
                                      a full install. A missing forwarder member: use --repair forwarders
  --repair forwarders                Restore missing bin-forwarder members only; touches no other
                                      default and prints what it changed
  --repair doctrine                  Refresh the live global-doctrine copy and rewrite the doctrine
                                      slot of each present host (codex, agy, grok, mistral, muse);
                                      text outside the managed block is kept. Not with --host
  --warm on|off                      Answer the warm-engine opt-in without prompting (never blocks on
                                      a non-TTY stdin; unset = the non-interactive default)
  --deps-only                        Provision the engine's declared deps into this interpreter, then exit
                                      (no registration, forwarders or verification)
  --check                            Verify the install, one PASS/FAIL line per item (forwarders, door,
                                      guards, repos.* pointers, statusline); exits 1 on any FAIL
  --skip-fleet-test-env              With --check only: skip the fleet test-env collection walk
  --record-fleet-test-env-baseline   With --check only: record the currently failing fleet test-env items
                                      as the baseline; a later --check reports them "baselined" and passes
  --host <csv>                       Host-only install for Codex / agy / Grok (codex, agy, grok): writes the
                                      project-rag MCP entry and the host's global-doctrine slot; no root
                                      registration, warm opt-in or seeding. Advisory: one [host:<id>] report each, never
                                      changes the exit status; with --check it writes nothing. An
                                      unknown id exits 1
                                      `vibe` is accepted as an alias of mistral (also in --skip-hosts)
  --enroll-runtime                   With --host codex, agy, grok, muse or mistral: require
                                      lifecycle, native trust and MCP readiness; nonzero on failure; clears that
                                      host's recorded skip. --check reports drift without changing runtime or trust.
  --skip-hosts <csv>                 Hosts the default run leaves un-inducted (codex, agy, grok, muse, mistral);
                                      replaces the recorded skips, and later installs, updates and --check honour
                                      them. Without the flag the recorded skips stay.
  --preflight                        Read-only OSS Step Zero probe: python, git, uv, gh, node, pwsh,
                                      clone_auth (coordinator_core.install.prereq_probe). Prints one
                                      pass/warn/fail line per probe; mutates nothing. Exit 0 if no
                                      `severity: hard` probe fails, exit 1 otherwise.
  --uninstall-pruner                 Remove the periodic pruner job (launchd / schtasks / systemd-user)
                                      and exit; touches nothing else
  --uninstall [<flags>]              Full engine uninstall (coordinator_core.install.uninstall_legs
                                      orchestrate_uninstall): reverses every installed surface, including
                                      the editable coordinator_core / coordinator_whoami install in each
                                      interpreter that holds one, then exits. Takes the rest of the command
                                      line: --dry-run, --keep-marketplace, --purge-operator-config, --force.
                                      Host unwiring is unimatrix-install.py --uninstall; afterward
                                      check-install-singularity exits 0 ("no coordinator tree resolved"),
                                      any nonzero exit is residue. Judgment rules:
                                      coordinator/docs/wiki/install-playbook-rationale/uninstall-agentic-judgment.md
  --bind-roots --cold --engine-root <path> --content-root <path> (--dry-run | --apply) [--door-bundle <dir>]
                                     Cold two-root binding: verifies both roots (engine stamp, git origin
                                      and, on Windows, the door artifacts shipped with the target engine
                                      root -- coordinator_core\\warm\\door\\door.exe, door-w.exe and their
                                      .provenance.json -- or those in --door-bundle <dir> beside its
                                      door-prebuilt.json, each checked by sha256 and against the target
                                      engine stamp) before any write, then sets repos.agent_klabauter
                                      and repos.content_root in the machine-local registry only. The explicit
                                      engine path wins over discovery; a differing content_root is replaced
                                      and reported. --dry-run prints the plan and writes nothing; --apply
                                      backs up registry.local.toml and prints the undo command. Never touches
                                      the warm engine or warm settings. The installed door is reported
                                      current/stale and never blocks; apply writes no door bytes and prints
                                      the door_install.py command that installs the target's door.
                                      Windows (PowerShell):
                                      python <agent-klabauter>\\scripts\\setup.py --bind-roots --engine-root <p> --content-root <p> --cold --dry-run|--apply|--undo <backup> [--door-bundle <dir>]
                                      Footprint: --apply writes only <registry dir>\\registry.local.toml
                                      (keys repos.agent_klabauter, repos.content_root) and creates one
                                      <registry dir>\\registry.local.toml.bind-roots-backup-<UTC>[.absent];
                                      --undo restores or deletes only registry.local.toml. No door file,
                                      pointer or warm setting is written or restored.
  --bind-roots --undo <backup>       Restore the registry from the backup an --apply printed
  --help                             Show this message
"""

IMPORT_NAME_OVERRIDES = {
    "pyyaml": "yaml",
    "pillow": "PIL",
    "beautifulsoup4": "bs4",
    "pytest-xdist": "xdist",
    "pywin32": "win32api",
    "markdown-it-py": "markdown_it",
}

# The [project.optional-dependencies] key holding the test tier's tooling.
# Named once so the check path and the --with-test-deps install path cannot
# read different arrays.
TEST_EXTRA = "test"

# The [project.optional-dependencies] key holding the non-Python symbol
# extraction extra. Named once for actual parity with TEST_EXTRA above —
# print_symbols_extra_hint previously
# hardcoded the literal "symbols" three times while its docstring claimed
# "same discipline as TEST_EXTRA above," which was untrue until this constant
# existed.
SYMBOLS_EXTRA = "symbols"


def quote_specs(specs: list[str]) -> str:
    """Render pip specs as a copy-pasteable argument list, quoted for EVERY
    shell this installer's remediation lines can be pasted into.

    shell-doc-ok: this passage documents the redirect hazard itself and must show
the unsafe spelling next to the safe one to make the contrast legible.

A bare `pytest>=9.1` in a remediation line is a REDIRECT the moment anyone
    pastes it into a shell — `>=9.1` is eaten and a file named `9.1` is
    silently created instead of a version floor reaching pip. This repo's own
    working tree carries the scar tissue: a zero-byte `3.11` at the root (the
    shape of `requires-python = ">=3.11"` pasted unquoted).

    DOUBLE quotes, not single, and that is the cross-platform point rather
    than a style choice: `"pytest>=9.1"` is correct in sh/bash AND PowerShell
    AND cmd.exe, whereas `'pytest>=9.1'` is correct in the first two but is
    passed to pip with the quote characters still attached by cmd.exe. Neither
    Windows nor POSIX is the fallback case here — one form is simply right on
    both. Nothing in a PEP 508 specifier is interpolated inside double quotes
    by any of the four ($ and backtick cannot appear in a version specifier)."""
    return " ".join(f'"{spec}"' if any(ch in spec for ch in "<>=~[ ") else spec for spec in specs)


def setup_invocation() -> str:
    """This script's own invocation string, in the form the HOST platform's
    shell actually accepts — `python scripts\\setup.py` on Windows (where
    `python3` is routinely an App-Execution-Alias stub and the separator is a
    backslash), `python3 scripts/setup.py` elsewhere. Remediation output is
    meant to be pasted, so it is rendered for the machine printing it rather
    than for POSIX with a parenthetical Windows footnote."""
    if os.name == "nt":
        return "python scripts\\setup.py"
    return "python3 scripts/setup.py"


def _load_host_registry() -> types.ModuleType:
    """host_registry loaded by file path: stdlib-only, usable before the engine is importable."""
    path = Path(__file__).resolve().parent.parent / "coordinator_core" / "install" / "host_registry.py"
    spec = importlib.util.spec_from_file_location("_setup_host_registry", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load host registry from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass resolution needs the module registered
    spec.loader.exec_module(module)
    return module


#: Foreign-host ids `--host` accepts and the default run pre-stages: host_registry's FOREIGN.
FOREIGN_HOSTS = _load_host_registry().FOREIGN

SETUP_HOSTS = tuple(s.id for s in _load_host_registry().REGISTRY if s.foreign)

HOST_ALIASES = {"vibe": "mistral"}

ENROLLABLE_RUNTIME_HOSTS = ("codex", "agy", "grok", "mistral", "muse")
_ENROLL_RUNTIME_ERROR = "ERROR: --enroll-runtime requires --host codex, agy, grok, mistral and/or muse"


WARM_CHOICES = ("on", "off")
REPAIR_CHOICES = ("forwarders", "doctrine")

#: (component, detail) rows a run appends via `_note_change`; printed by `_print_change_summary`.
_CHANGES: list[tuple[str, str]] = []


def _note_change(component: str, detail: str) -> None:
    """Record one thing this run altered, for the end-of-run change summary."""
    _CHANGES.append((component, detail))


def _print_change_summary() -> None:
    """Print every noted change, or a single 'no changes' line; never prints nothing."""
    print()
    print("--- Changes this run ---")
    if not _CHANGES:
        print("[changes] none: this run altered nothing outside the repos")
        return
    print(f"[changes] this run altered {len(_CHANGES)} item(s) outside the repos:")
    for component, detail in _CHANGES:
        print(f"  - {component}: {detail}")


class ArgError(Exception):
    """A malformed CLI invocation — caller prints .args[0] to stderr and exits 1."""


class Args:
    """Parsed CLI flags — mirrors the flag surface of the retired setup.sh/setup.ps1 twins."""

    def __init__(self) -> None:
        self.agent_mode = False
        self.skip_dep_check = False
        self.accept_risk = False
        self.container_optin = False
        self.with_test_deps = False
        self.register_only = False
        self.deps_only = False
        self.check = False
        self.skip_fleet_test_env = False
        self.record_fleet_test_env_baseline = False
        self.preflight = False
        self.uninstall_pruner = False
        self.uninstall = False
        self.uninstall_argv: list[str] = []
        self.help = False
        self.hosts: list[str] = []
        self.skip_hosts: list[str] = []
        self.enroll_runtime = False
        self.warm: str = ""  # "" | "on" | "off"
        self.repair: str = ""  # "" | "forwarders" | "doctrine"
        self.agent_klabauter_root: str = ""
        self.coordinator_root: str = ""
        self.native_programs: "str | None" = None
        self.replace_newer_engine = False
        self.override_root: "Path | None" = None  # the clone that runs, once --replace-newer-engine chose it
        self.bind_roots = False
        self.engine_root: str = ""
        self.content_root: str = ""
        self.cold = False
        self.dry_run = False
        self.apply = False
        self.undo: str = ""
        self.door_bundle: str = ""


def _check_bind_roots_args(args: Args) -> None:
    """Post-parse rules for `--bind-roots`; the mode's own flags are refused without it."""
    modes = [m for m, on in (("--dry-run", args.dry_run), ("--apply", args.apply), ("--undo", bool(args.undo))) if on]
    if not args.bind_roots:
        stray = modes + [f for f, v in (("--cold", args.cold), ("--engine-root", args.engine_root),
                                        ("--content-root", args.content_root),
                                        ("--door-bundle", args.door_bundle)) if v]
        if stray:
            raise ArgError(f"ERROR: {', '.join(stray)} requires --bind-roots.")
        return
    clash = [f for f, on in (("--register-only", args.register_only), ("--deps-only", args.deps_only),
                             ("--check", args.check), ("--warm", bool(args.warm))) if on]
    if clash:
        raise ArgError(f"ERROR: --bind-roots cannot be combined with {', '.join(clash)}.")
    if len(modes) != 1:
        raise ArgError("ERROR: --bind-roots requires exactly one of --dry-run, --apply or --undo <backup>.")
    if args.undo:
        if args.cold or args.engine_root or args.content_root or args.door_bundle:
            raise ArgError("ERROR: --bind-roots --undo takes only the backup path.")
        return
    if not args.cold:
        raise ArgError(f"ERROR: --bind-roots {modes[0]} requires --cold (the mode is explicitly cold).")
    if not args.engine_root or not args.content_root:
        raise ArgError(f"ERROR: --bind-roots {modes[0]} requires both --engine-root and --content-root.")


def run_bind_roots(args: Args) -> int:
    """Run the cold two-root bind (plan / apply / undo) over scripts/_bind_roots.py; returns the exit code."""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import _bind_roots as br

    try:
        registry_dir = br.resolve_registry_dir()
        if args.undo:
            br.undo_bind(args.undo, registry_dir)
            print(f"bind-roots: registry restored from {args.undo}")
            return 0
        plan = br.plan_bind(
            args.engine_root, args.content_root, registry_dir,
            door_bundle=Path(args.door_bundle) if args.door_bundle else None,
        )
        print(f"bind-roots plan (cold; registry dir {registry_dir}):")
        print(f"  engine  {plan.engine_root}  origin {plan.engine_origin}")
        if plan.door:
            print(f"  door attested against target stamp {plan.door.stamp} from {plan.door.source}:")
            for path, sha in plan.door.artifacts:
                print(f"    {path}  sha256 {sha}")
        if plan.installed_door:
            print(f"  installed door: {plan.installed_door} (reported only; never blocks the bind)")
        print(f"  content {plan.content_root}  origin {plan.content_origin}")
        for key, old, new in plan.changes:
            print(f"  {key}: {old or '<unset>'} -> {new}")
        if not plan.changes:
            print("  no key changes: the registry already holds both roots")
        for label, value in plan.overridden:
            print(f"  overridden: {label} = {value}")
        for note in plan.notes:
            print(f"  note: {note}")
        if plan.replaced_content_root:
            print(f"content_root replaced: {plan.replaced_content_root[0]} -> {plan.replaced_content_root[1]}")
        if args.dry_run:
            print("bind-roots: dry run, nothing written")
            return 0
        backup = br.apply_bind(plan, registry_dir)
        print(f"bind-roots: applied; backup {backup}")
        print(f"undo: {br.undo_command(backup)}")
        if plan.door and not plan.installed_door.startswith("current"):
            print(f"door: apply wrote no door bytes; to install this engine's door run: {br.door_install_command(plan.engine_root)}")
        return 0
    except br.BindRefused as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def parse_args(argv: list[str]) -> Args:
    """Hand-rolled parser (not argparse) so unknown-flag / missing-value errors match
    the retired bash/PowerShell twins' exact exit-1 contract rather than argparse's
    exit-2 usage-error convention."""
    args = Args()
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--i-am-agent":
            args.agent_mode = True
        elif tok == "--enroll-runtime":
            args.enroll_runtime = True
        elif tok == "--skip-dep-check":
            args.skip_dep_check = True
        elif tok == "--accept-missing-deps-risk":
            args.accept_risk = True
        elif tok == "--i-assert-no-other-consumer":
            # The container opt-in. Deliberately absent from HELP_TEXT and
            # from docs/install/agent-install-manifest.json's override_flags —
            # cloud_setup.py's caller (the only one that may pass it) discovers
            # it from the plan/decision record, not from --help.
            args.container_optin = True
        elif tok == "--replace-newer-engine":
            args.replace_newer_engine = True
        elif tok == "--with-test-deps":
            args.with_test_deps = True
        elif tok == "--register-only":
            args.register_only = True
        elif tok == "--deps-only":
            args.deps_only = True
        elif tok == "--check":
            args.check = True
        elif tok == "--skip-fleet-test-env":
            args.skip_fleet_test_env = True
        elif tok == "--record-fleet-test-env-baseline":
            args.record_fleet_test_env_baseline = True
        elif tok == "--preflight":
            args.preflight = True
        elif tok == "--uninstall-pruner":
            args.uninstall_pruner = True
        elif tok == "--uninstall":
            args.uninstall = True
            args.uninstall_argv = list(argv[i + 1:])
            break
        elif tok == "--help":
            args.help = True
        elif tok == "--host":
            i += 1
            if i >= n or argv[i].startswith("--"):
                got = argv[i] if i < n else ""
                raise ArgError(f"ERROR: --host requires a csv of host ids (got: '{got}')")
            for raw in argv[i].split(","):
                host_id = raw.strip()
                host_id = HOST_ALIASES.get(host_id, host_id)
                if host_id not in SETUP_HOSTS:
                    raise ArgError(
                        f"ERROR: unknown host: {host_id!r} (expected one of: {', '.join(SETUP_HOSTS)})"
                    )
                if host_id not in args.hosts:
                    args.hosts.append(host_id)
        elif tok == "--skip-hosts":
            i += 1
            if i >= n or argv[i].startswith("--"):
                got = argv[i] if i < n else ""
                raise ArgError(f"ERROR: --skip-hosts requires a csv of host ids (got: '{got}')")
            for raw in argv[i].split(","):
                host_id = raw.strip()
                host_id = HOST_ALIASES.get(host_id, host_id)
                if host_id not in SETUP_HOSTS:
                    raise ArgError(
                        f"ERROR: unknown host: {host_id!r} (expected one of: {', '.join(SETUP_HOSTS)})"
                    )
                if host_id not in args.skip_hosts:
                    args.skip_hosts.append(host_id)
        elif tok == "--warm":
            i += 1
            got = argv[i] if i < n else ""
            if got not in WARM_CHOICES:
                raise ArgError(f"ERROR: --warm requires one of: {', '.join(WARM_CHOICES)} (got: '{got}')")
            args.warm = got
        elif tok == "--repair":
            i += 1
            got = argv[i] if i < n else ""
            if got not in REPAIR_CHOICES:
                raise ArgError(f"ERROR: --repair requires one of: {', '.join(REPAIR_CHOICES)} (got: '{got}')")
            args.repair = got
        elif tok == "--agent-klabauter-live-root":
            i += 1
            if i >= n or argv[i].startswith("--"):
                got = argv[i] if i < n else ""
                raise ArgError(f"ERROR: --agent-klabauter-live-root requires a path argument (got: '{got}')")
            args.agent_klabauter_root = argv[i]
        elif tok == "--coordinator-root":
            i += 1
            if i >= n or argv[i].startswith("--"):
                got = argv[i] if i < n else ""
                raise ArgError(f"ERROR: --coordinator-root requires a path argument (got: '{got}')")
            args.coordinator_root = argv[i]
        elif tok == "--native-programs":
            i += 1
            if i >= n or argv[i].startswith("--"):
                raise ArgError("ERROR: --native-programs requires a folder ('' forgets the one that was named)")
            args.native_programs = argv[i]
        elif tok == "--bind-roots":
            args.bind_roots = True
        elif tok == "--cold":
            args.cold = True
        elif tok == "--dry-run":
            args.dry_run = True
        elif tok == "--apply":
            args.apply = True
        elif tok in ("--engine-root", "--content-root", "--undo", "--door-bundle"):
            i += 1
            if i >= n or argv[i].startswith("--"):
                got = argv[i] if i < n else ""
                raise ArgError(f"ERROR: {tok} requires a path argument (got: '{got}')")
            setattr(args, tok[2:].replace("-", "_"), argv[i])
        else:
            raise ArgError(
                f"ERROR: unknown flag: {tok}\n"
                "  Run 'python3 scripts/setup.py --help' for usage."
            )
        i += 1
    if args.deps_only and (args.check or args.register_only):
        raise ArgError("ERROR: --deps-only cannot be combined with --check or --register-only.")
    _check_bind_roots_args(args)
    if args.skip_fleet_test_env and not args.check:
        raise ArgError("ERROR: --skip-fleet-test-env requires --check.")
    if args.record_fleet_test_env_baseline and not args.check:
        raise ArgError("ERROR: --record-fleet-test-env-baseline requires --check.")
    if args.record_fleet_test_env_baseline and args.skip_fleet_test_env:
        raise ArgError("ERROR: --record-fleet-test-env-baseline cannot be combined with --skip-fleet-test-env.")
    if not args.agent_mode and not _stdin_can_answer():
        # A prompt written to a stdin nobody is reading is not a question, it is
        # a hang. The prompt sites already handle a CLOSED stdin (EOFError /
        # RuntimeError), but an OPEN pipe that never delivers -- which is what an
        # agent's shell tool hands a child -- blocks in `input()` forever, with no
        # output and no exit. Measured 2026-09-10: this installer was the
        # remediation an engine refusal named by path, and following that line
        # verbatim from an agent shell hung past a 120s timeout having printed
        # nothing at all. A remediation line therefore does not have to spell
        # `--i-am-agent` for a headless caller to survive it; the flag stays the
        # explicit form and this is the floor under every line that omits it.
        args.agent_mode = True
    return args


def _stdin_can_answer() -> bool:
    """Whether a prompt printed now could actually be answered.

    A TTY can. Everything else -- a pipe, a redirect, a closed descriptor -- is a
    caller that will never type, so the interactive branch has nothing to wait for.
    An error reads as "cannot answer": a stdin whose `isatty` raises is not a
    terminal, and guessing that it is reinstates the hang.
    """
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def resolve_python() -> str:
    """The running interpreter, after `_require_python_311` has refused <3.11."""
    _require_python_311()
    return sys.executable


def _git_version_tuple(timeout: float = 10.0) -> tuple[int, ...] | None:
    """Behavior-verify the `git` on PATH and parse its version, or return None
    on any probe failure. Never raises, never blocks install — this repo's
    engine has no hard git-version floor, only a soft one (see caller)."""
    try:
        proc = subprocess.run(
            ["git", "--version"], timeout=timeout, capture_output=True, text=True,
            creationflags=_NO_CONSOLE["creationflags"],
        )
        if proc.returncode != 0:
            return None
        match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", proc.stdout)
        if not match:
            return None
        return tuple(int(g) for g in match.groups() if g is not None)
    except (OSError, subprocess.TimeoutExpired, subprocess.SubprocessError):
        return None


def apply_git_perf_config(agent_klabauter_root: Path) -> None:
    """WARN-only, non-blocking: applies the measured git performance settings so a
    fresh clone is born with them instead of acquiring them when someone notices.

    Advisory by construction. A repo that cannot carry the untracked cache (the
    module's own filesystem probe says so), or a git that refuses the key, is a
    slower repo — never a failed install. Measurements behind the setting list:
    `state/audits/2026-08-29-git-config-warm-measurements.md`.
    """
    try:
        if str(agent_klabauter_root) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root))
        from coordinator_core.install.git_perf_config import apply as apply_perf

        for line in apply_perf(agent_klabauter_root):
            print(f"     git-perf: {line}")
    except Exception as exc:  # noqa: BLE001 — advisory step, never fails the install
        print(f"[ADVISORY] git performance config not applied: {exc}", file=sys.stderr)


def apply_merge_driver_config(agent_klabauter_root: Path) -> None:
    """WARN-only, non-blocking: sets the DoE rule-class-register merge driver in
    each registered repo that is a DoE clone (the registry walk `git_perf_config`
    uses for its fleet sweep). Non-DoE repos are skipped silently; a differing
    value is reported and left alone.
    """
    try:
        if str(agent_klabauter_root) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root))
        from coordinator_core.install.git_perf_config import iter_fleet_worktrees
        from coordinator_core.install.merge_driver_config import apply as apply_driver, is_doe_clone

        walk = iter_fleet_worktrees(agent_klabauter_root / "coordinator" / "bin")
        if not walk.ok:
            print(f"     merge-driver: no registered repos to sweep ({walk.reason})")
            return
        for item in walk.items:
            if item[0] != "worktree":
                continue
            root = Path(item[2])
            if not is_doe_clone(root):
                continue
            for line in apply_driver(root):
                print(f"     merge-driver: {item[1]}: {line}")
    except Exception as exc:  # noqa: BLE001 — advisory step, never fails the install
        print(f"[ADVISORY] merge driver config not applied: {exc}", file=sys.stderr)


def check_git_version() -> None:
    """WARN-only, non-blocking: coordinator_core's commit ceremony (git_native.py)
    and the prepare-commit-msg hook both call `git interpret-trailers
    --no-divider`, which requires git >= 2.28 (2020). Both call sites already
    fail clean on an unrecognized flag (hook: swallowed by its top-level
    try/except, message left unmodified; git_native.py: the failure result is
    returned up the chain, not raised) — so this is advance notice for an
    operator on an old git, not a gate. Review: code-reviewer 2026-08-15,
    finding on commit 72c6d188980b (P2, deferred-but-tradeoff-free, folded)."""
    version = _git_version_tuple()
    if version is None:
        print("WARN [soft] git — could not determine version; commit-trailer stamping needs git >= 2.28.")
        return
    if version < (2, 28):
        print(
            f"WARN [soft] git — {'.'.join(str(v) for v in version)} found, >= 2.28 needed for "
            "commit-trailer stamping (git interpret-trailers --no-divider). Trailers will "
            "silently stop being stamped on commits; nothing else breaks."
        )
    else:
        print(f"PASS [soft] git — {'.'.join(str(v) for v in version)}")


_MARKER_CLAUSE = re.compile(r"""^\s*(sys_platform|os_name|platform_system)\s*(==|!=)\s*['"]([^'"]*)['"]\s*$""")


def _marker_applies(dep: str) -> bool:
    """Whether a dependency spec's PEP 508 marker holds on this host.

    Evaluates only `and`-joined ==/!= clauses on sys_platform, os_name and
    platform_system — the shapes this repo declares. Any other marker reads as
    applying: probing a dep pip skipped fails loudly, while silently dropping one
    pip installed would hide a missing import."""
    if ";" not in dep:
        return True
    import platform

    host = {"sys_platform": sys.platform, "os_name": os.name, "platform_system": platform.system()}
    for clause in dep.split(";", 1)[1].split(" and "):
        m = _MARKER_CLAUSE.match(clause)
        if not m:
            return True
        key, op, value = m.groups()
        if (host[key] == value) != (op == "=="):
            return False
    return True


def derive_deps(pyproject_path: Path, extra: str | None = None) -> tuple[list[str], list[str]]:
    """Read a dependency array from pyproject.toml and return (pip specs,
    import-probe names). PyPI distribution names and import names are not
    guaranteed to match (e.g. PyYAML -> yaml) — IMPORT_NAME_OVERRIDES is the
    explicit, minimal exception table for known mismatches; anything absent
    from it falls back to a normalized (lowercased, hyphen->underscore) form
    of the distribution name, which is correct for every dependency this repo
    declares today.

    `extra=None` (the default) reads [project].dependencies — the REQUIRED
    runtime set. Passing an extra name reads
    [project.optional-dependencies].<extra> instead, which is how the test
    tooling is derived rather than hardcoded a second time here; an absent
    extra returns empty lists so the CALLER decides whether that is fatal (it
    is under --with-test-deps, advisory otherwise)."""
    import tomllib

    with open(pyproject_path, "rb") as f:
        data = tomllib.load(f)

    if extra is None:
        deps = data["project"]["dependencies"]
    else:
        deps = data["project"].get("optional-dependencies", {}).get(extra)
        if not deps:
            return [], []

    specs: list[str] = []
    import_names: list[str] = []
    for dep in deps:
        dep = dep.strip()
        m = re.match(r"^([A-Za-z0-9_.-]+)", dep)
        if not m:
            print(f"could not parse dependency entry: {dep!r}", file=sys.stderr)
            _exit_flushed(1)
        dist_name = m.group(1)
        specs.append(dep)
        # pip skips a spec whose marker excludes this host; the probe must too,
        # or a win32-only dep can never import and every non-Windows install fails.
        if not _marker_applies(dep):
            continue
        normalized = dist_name.lower().replace("-", "_")
        import_names.append(IMPORT_NAME_OVERRIDES.get(dist_name.lower(), normalized))
    return specs, import_names


def deps_importable(interpreter: str, import_names: list[str]) -> bool:
    """True iff every name in `import_names` imports cleanly under `interpreter`.

    `timeout=` added to the
    cross-interpreter probe. `interpreter` can be a bare `python3`/`python`
    name resolved via the Finding-1 fallback path (a Windows App-Execution-
    Alias stub / non-executable shim), the same category as a shim that fails a version probe
    was given `timeout=10.0` to survive after a real hang was observed
    (2026-07-14, install-friction F1) — this call site had no timeout and
    could reintroduce that exact hang."""
    if interpreter == sys.executable:
        return all(importlib.util.find_spec(name) is not None for name in import_names)
    import_expr = ",".join(import_names)
    try:
        proc = subprocess.run(
            [interpreter, "-c", f"import {import_expr}"],
            timeout=10.0,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_NO_CONSOLE["creationflags"],
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _pip_missing_hint(pip_output: str, python: str) -> str | None:
    """The remediation line when pip's output says the interpreter has no pip module, else None.
    Stock Debian/Ubuntu python3 ships without pip and without ensurepip."""
    if "no module named pip" not in pip_output.lower():
        return None
    return (
        f"pip is not installed for {python}. Debian/Ubuntu: sudo apt install python3-pip python3-venv; "
        "Fedora: sudo dnf install python3-pip. Then re-run."
    )


#: First pip that builds a pyproject-only tree in editable mode (PEP 660).
_PIP_MIN_PEP660 = (21, 3)


def _pip_too_old_for_editable(python: str) -> str | None:
    """The pip version string when `python`'s pip predates PEP 660 editable builds (Xcode's /usr/bin/python3
    ships 21.2.4), else None. An unreadable pip answers None: the install itself reports it."""
    try:
        proc = subprocess.run(
            [python, "-m", "pip", "--version"], capture_output=True, text=True, timeout=60,
            encoding="utf-8", errors="replace", **_NO_CONSOLE,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.match(r"pip (\d+)\.(\d+)", proc.stdout or "")
    if proc.returncode != 0 or not match:
        return None
    version = (int(match.group(1)), int(match.group(2)))
    return f"{version[0]}.{version[1]}" if version < _PIP_MIN_PEP660 else None


def _run_pip(argv: list[str]) -> subprocess.CompletedProcess:
    """Run a pip subprocess bounded by `PACKAGE_INSTALL_SECS`, the `install`
    timeout family's member for one `pip install` (Review: code-reviewer
    2026-07-21 Finding 5, P2: an unbounded pip subprocess can hang forever on
    a stalled network).
    `LC_ALL=C` is pinned so the PEP-668 substring match in `provision_deps`
    below stays valid regardless of the invoking environment's locale
    (Finding 10, nit). stderr is merged into stdout via `stderr=STDOUT`
    rather than captured separately and concatenated after the fact, so
    printed output preserves the original stream interleaving (Finding 11,
    nit). Raises `subprocess.TimeoutExpired` on timeout — callers handle it."""
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=PACKAGE_INSTALL_SECS,
        env=env,
        **_NO_CONSOLE,
    )


@dataclass(frozen=True)
class InterpreterCandidate:
    """One member of the PREDICTABLE set of interpreters a declared
    consumer resolves to (PM ruling 2026-08-17: "'every' might be too
    strong a word, but 'predictable/likely' is straightforward") — a
    label for print output, the resolved interpreter path, and every
    consumer that resolves to it.

    `consumers` is a TUPLE, never a single string: realpath-deduping (see
    `enumerate_provisioning_candidates`) can merge two independently-named
    roles — e.g. the installer's own interpreter AND bare `python3` on
    PATH — into ONE candidate, on a box where both names resolve to the
    same file. Review (team-lead, 2026-08-17): collapsing to a single
    `consumer` field silently dropped every consumer but the first-merged
    one from BOTH the refusal output and the Homebrew-removal offer's
    pre-offer enumeration — on exactly the box where the dropped consumer
    (hooks.json's bare `python3`, running the dialect guard) is the whole
    reason this plan exists. A candidate must carry every consumer that
    resolves to it, and every print site must render all of them, not the
    first."""

    label: str
    path: str
    consumers: tuple[str, ...]


def enumerate_provisioning_candidates(installer_py: str) -> list[InterpreterCandidate]:
    """The predictable, consumer-resolved interpreter set this installer
    provisions — at minimum the installer's own resolved interpreter and
    bare `python3` on PATH (what coordinator-claude's `hooks.json`
    registers every bash-guard hook under, and what the PowerShell dialect
    guard `coordinator_core/bash_guards/_dialect.py` runs beneath — see
    `check_dialect_guard_armed`, which checks the same two interpreters for
    the same reason).

    Deduped by realpath: a box where both names resolve to the SAME
    interpreter is provisioned once, not twice — but the merge UNIONS
    every role's label and consumer text into that one candidate rather
    than keeping only the first-added role's. First-wins would silently
    drop a consumer from view exactly when dedup matters most (a shared
    realpath is common — Homebrew symlinks its versioned Cellar binary
    under both `/opt/homebrew/bin/python3` and, often, the resolved
    installer interpreter itself)."""
    order: list[str] = []
    paths: dict[str, str] = {}
    labels: dict[str, list[str]] = {}
    consumers: dict[str, list[str]] = {}

    def _add(path: str, label: str, consumer: str) -> None:
        real = os.path.realpath(path)
        if real not in paths:
            order.append(real)
            paths[real] = path
            labels[real] = []
            consumers[real] = []
        if label not in labels[real]:
            labels[real].append(label)
        if consumer not in consumers[real]:
            consumers[real].append(consumer)

    _add(
        installer_py,
        "installer interpreter",
        "scripts/setup.py's own resolved interpreter (resolve_python())",
    )

    bare_python3 = shutil.which("python3")
    if bare_python3:
        _add(
            bare_python3,
            "bare python3 on PATH",
            "hooks.json (coordinator-claude) registers every bash-guard hook "
            "under bare `python3`; the PowerShell dialect guard "
            "(coordinator_core/bash_guards/_dialect.py) runs beneath it",
        )

    return [
        InterpreterCandidate(
            label=" + ".join(labels[real]),
            path=paths[real],
            consumers=tuple(consumers[real]),
        )
        for real in order
    ]


def _is_externally_managed(interpreter: str, timeout: float = 10.0) -> bool:
    """PEP 668 marker-file probe under `interpreter` — checked BEFORE any
    install is attempted, per this chunk's ruling ("resolve interpreter ->
    verify NOT externally-managed -> install"), not inferred after the
    fact from a failed pip install's stderr. A side-effect-free stat, not
    a write attempt. Fails OPEN (False) on any probe error — the real pip
    install in `provision_deps` is still the ultimate authority, and a
    mid-install PEP-668 refusal this probe missed is still caught and
    still refuses there."""
    program = (
        "import os, sysconfig\n"
        "stdlib = sysconfig.get_path('stdlib')\n"
        "print(1 if os.path.exists(os.path.join(stdlib, 'EXTERNALLY-MANAGED')) else 0)\n"
    )
    try:
        proc = subprocess.run(
            [interpreter, "-c", program],
            timeout=timeout,
            capture_output=True,
            text=True,
            creationflags=_NO_CONSOLE["creationflags"],
        )
        return proc.returncode == 0 and proc.stdout.strip() == "1"
    except (OSError, subprocess.TimeoutExpired):
        return False


def _is_homebrew_python(interpreter: str) -> bool:
    """True iff `interpreter` resolves (through symlinks) into a Homebrew
    Cellar — the guarded-by-default shape on macOS this ruling's Homebrew-
    removal offer exists for."""
    resolved = os.path.realpath(interpreter)
    return "/Cellar/python" in resolved


def _homebrew_python_formula(interpreter: str) -> str | None:
    """The Homebrew formula name (e.g. `python@3.14`) owning `interpreter`,
    parsed from its resolved Cellar path, or `None` if it is not a
    Homebrew-Cellar-rooted interpreter."""
    resolved = os.path.realpath(interpreter)
    match = re.search(r"Cellar/([^/]+)/", resolved)
    return match.group(1) if match else None


_HOMEBREW_REMOVALS_FILENAME = "homebrew-python-removals.json"


def _record_homebrew_removal(
    settings_home_path: Path, formula: str, interpreter: str, consumers: list[str]
) -> None:
    """Append-only JSON log of what `_offer_homebrew_removal` actually
    removed, so the removal is recoverable knowledge even though the
    package itself is gone — the PM ruling's "records what it removed in
    the install record" requirement. Deliberately a small, self-contained
    log file rather than routed through `coordinator_core.install.receipt`
    — that module's WriteSurfaceDeclaration/ClauseResolution machinery is
    built for the install-chain's own declared, repeatable writers; this is
    a single, rare, consent-gated destructive action with no writer of its
    own, and reusing that machinery here would be more apparatus than the
    fact warrants. Advisory: a write failure here must not fail the install
    that already happened."""
    log_path = settings_home_path / _HOMEBREW_REMOVALS_FILENAME
    try:
        existing = json.loads(log_path.read_text(encoding="utf-8")) if log_path.is_file() else []
    except (OSError, json.JSONDecodeError):
        existing = []
    if not isinstance(existing, list):
        existing = []
    existing.append(
        {
            "formula": formula,
            "interpreter": interpreter,
            "consumers": consumers,
            "removed_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8", newline="\n")
    except OSError as exc:
        print(f"  [ADVISORY] could not write Homebrew-removal record to {log_path}: {exc}", file=sys.stderr)


def _offer_homebrew_removal(
    candidate: InterpreterCandidate,
    settings_home_path: Path,
    interactive: bool = True,
) -> bool:
    """Offer, interactively, to `brew uninstall` a guarded Homebrew Python
    that a declared consumer resolves to. PM-authorized 2026-08-17 (DR-317).
    R1 of the 2026-11-05 host-install repair ask narrows it: with
    `interactive=False` (`--i-am-agent` or a non-TTY stdin) nothing is
    printed or asked and the function returns False.

    Defaults to NO: silence, EOF, or any non-affirmative response declines
    — an explicit affirmative token (`y`/`yes`) is required to proceed.
    Enumerates EVERY declared consumer resolving to this interpreter BEFORE
    asking (`candidate.consumers` — a realpath-deduped candidate can carry
    more than one; see `InterpreterCandidate`'s docstring for why this must
    never collapse to just the first), so the answer is informed rather
    than reflexive. Records what was removed (`_record_homebrew_removal`,
    all consumers) so the action is recoverable knowledge. Never removes an
    interpreter it did not offer on, and never removes more than the one
    formula named — no transitive/dependency cleanup.

    Returns True iff the operator explicitly affirmed AND the removal
    itself succeeded."""
    if not interactive:
        return False
    if not _is_homebrew_python(candidate.path):
        return False
    formula = _homebrew_python_formula(candidate.path)
    if formula is None:
        return False

    print()
    print(f"  {candidate.path} is a Homebrew-managed Python (formula: {formula}).")
    print("  Declared consumer(s) resolving to it:")
    for consumer in candidate.consumers:
        print(f"    - {consumer}")
    print("  This installer did not install this Python. Removing it is destructive")
    print(f"  and irreversible ('brew uninstall {formula}').")
    try:
        answer = input(f"  Uninstall Homebrew's {formula} now? [y/N]: ")
    except (EOFError, RuntimeError):
        # RuntimeError, not just EOFError: a CLOSED stdin (0<&-, as opposed to
        # one redirected from /dev/null) raises `RuntimeError: input(): lost
        # sys.stdin`. Measured 2026-09-06. Both mean "nobody is there to
        # answer", and an uncaught RuntimeError here exits the installer
        # non-zero — which in a cloud setup script fails the whole session.
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("  Declined — leaving Homebrew Python in place.")
        return False

    try:
        proc = subprocess.run(
            ["brew", "uninstall", formula],
            timeout=PLATFORM_UNINSTALL_SECS,
            capture_output=True,
            text=True,
            **_NO_CONSOLE,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"  FAIL: brew uninstall failed to run: {exc}", file=sys.stderr)
        return False
    if proc.returncode != 0:
        print(f"  FAIL: brew uninstall {formula} exited {proc.returncode}:", file=sys.stderr)
        print(f"  {proc.stdout}\n{proc.stderr}", file=sys.stderr)
        return False

    print(f"  PASS: Homebrew {formula} uninstalled.")
    _record_homebrew_removal(settings_home_path, formula, candidate.path, list(candidate.consumers))
    return True


def _installed_engine_root(interpreter: str) -> Path | None:
    """The checkout `interpreter`'s `coordinator_core` distribution was
    editable-installed from, read off its `direct_url.json`; None when the
    distribution is absent, non-editable, or unreadable."""
    from urllib.parse import unquote, urlparse
    from urllib.request import url2pathname

    program = (
        "import importlib.metadata as m, sys\n"
        "try:\n"
        "    text = m.distribution('coordinator_core').read_text('direct_url.json')\n"
        "except m.PackageNotFoundError:\n"
        "    raise SystemExit(1)\n"
        "sys.stdout.write(text or '')\n"
    )
    # -I: a checkout root carries a legacy `coordinator_core.egg-info` from an
    # old `pip install -e`, and a cwd-first sys.path answers from it instead.
    try:
        proc = subprocess.run(
            [interpreter, "-I", "-c", program],
            timeout=10.0,
            capture_output=True,
            text=True,
            **_NO_CONSOLE,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        record = json.loads(proc.stdout)
    except ValueError:
        return None
    url = record.get("url", "")
    if not record.get("dir_info", {}).get("editable") or not url.startswith("file://"):
        return None
    try:
        return Path(url2pathname(unquote(urlparse(url).path))).resolve()
    except (OSError, ValueError):
        return None


def _engine_installed(interpreter: str, import_names: list[str], engine_root: Path) -> bool:
    """True iff BOTH the declared deps AND the engine package itself
    (`coordinator_core`, editable-installed FROM `engine_root` — not merely
    importable, and not installed from some other checkout) are present
    under `interpreter`.

    Keyed on the recorded root, not on the distribution existing: a box whose
    global engine was editable-installed from a agent-klabauter dev tree has
    `coordinator_core` "installed", and a presence check would no-op past it
    and leave the dev tree serving every bare `import coordinator_core`.
    Mismatch reads as not-installed, so the agent-klabauter run reinstalls
    over it — the repair, not a skip.

    Supersedes a bare `deps_importable` fast path: "deps importable, package
    not pip-installed" is the common upgrade state, and a fast path keyed on
    import alone would skip the install that materializes `[project.scripts]`
    console entrypoints (C3's dependency), on an exit-0 install."""
    if not deps_importable(interpreter, import_names):
        return False
    return _installed_engine_root(interpreter) == engine_root.resolve()


# The site-packages artifact naming pip/setuptools emits for a PEP 660
# "strict mode" editable install of `coordinator_core` — the finder module
# whose import drags `pathlib`/`glob` into every interpreter start on this
# box (see this repo's docs/plans/2026-08-21-the-cli-bootstrap-tax-dies-at-
# the-interpreter-floor.md, C8: "Its entire mapping is one static absolute
# path ... for which a plain-path .pth line is an exact substitute").
_EDITABLE_PTH_PREFIX = "__editable__.{package}-"


def _direct_url_names_root(site_packages: Path, package_name: str, package_root: Path) -> str | None:
    """Return None when `site_packages` holds a dist-info for `package_name`
    whose `direct_url.json` names `package_root` as the editable source, and
    a `skip: ...` string otherwise.

    NEGATIVE SPEC — this is the interlock between an interpreter's
    site-packages and the checkout a caller wants written into it. The
    conversion below resolves site-packages under whatever interpreter it is
    handed and rewrites a `.pth` there; with nothing between it and the
    operator's real Python, a caller passing a wrong `package_root` (a pytest
    `tmp_path`, a copied tree) silently clobbers a legitimate editable install
    and leaves `import <package_name>` broken. Verifying the dist-info's own
    record of where the install points makes that a loud, named skip.

    Fails CLOSED: no dist-info, no `direct_url.json`, an unreadable or
    non-editable one, or a URL naming a different tree all return a skip.
    A PEP 660 finder `.pth` cannot exist without the dist-info that pip wrote
    beside it, so a missing one means this is not the install we think it is."""
    from urllib.parse import urlparse, unquote
    from urllib.request import url2pathname

    dist_infos = sorted(site_packages.glob(f"{package_name}-*.dist-info"))
    direct_urls = [d / "direct_url.json" for d in dist_infos]
    direct_urls = [d for d in direct_urls if d.is_file()]
    if not direct_urls:
        return f"skip: no {package_name}-*.dist-info/direct_url.json under {site_packages}"

    want = package_root.resolve()
    for direct_url in direct_urls:
        try:
            record = json.loads(direct_url.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return f"skip ({direct_url}): unreadable: {exc}"
        if not record.get("dir_info", {}).get("editable"):
            continue
        url = record.get("url", "")
        if not url.startswith("file://"):
            continue
        try:
            installed_root = Path(url2pathname(unquote(urlparse(url).path))).resolve()
        except (OSError, ValueError):
            continue
        if installed_root == want:
            return None
        return (
            f"skip: {direct_url.parent.name} records the editable install at "
            f"{installed_root}, not {want} — refusing to rewrite its .pth"
        )
    return f"skip: no editable file:// direct_url for {package_name} under {site_packages}"


def convert_editable_finder_to_plain_path(
    interpreter: str,
    package_root: Path,
    package_name: str = "coordinator_core",
    *,
    engine_link: str | None = None,
) -> str:
    """Rewrite `coordinator_core`'s PEP 660 strict-mode editable-install
    `.pth` file (`__editable__.coordinator_core-<version>.pth`, which
    `import`s a generated `__editable___coordinator_core_<version>_finder`
    module) under `interpreter`'s site-packages into a PLAIN absolute-path
    `.pth` line instead.

    AGENT-KLABAUTER-ONLY, PLAN C8 SCOPE. The finder module's entire mapping is one
    static absolute path — `package_root` itself, since `coordinator_core`
    is a top-level package at the agent-klabauter checkout root — for which a bare
    `.pth` line (interpreted directly by `site.py`, no `pathlib`/`glob`
    machinery) is an exact substitute. This function does NOT touch the
    other five fleet finders named in the plan's site-time tax (example-retrieval-repo,
    etc.) — those are other repos' surface; see C8's body for why the fleet
    figure does not move until all six convert.

    `engine_link` — the stable symlink (`cloud_setup.py`'s
    `ENGINE_CURRENT_LINK`) a cloud session pins `COORDINATOR_ENGINE_ROOT` at,
    passed through unresolved (`os.environ["COORDINATOR_ENGINE_ROOT"]`) by
    the cloud caller. Root-cause fix: writing `package_root.resolve()`
    bakes the RESOLVED checkout path into the `.pth`, so a later re-point of
    `engine_link` onto a fresher checkout (`coordinator_core.hooks.
    repin_cloud_engine_root`) never reaches an interpreter that already
    imported through this line — the resolved path it named is frozen
    forever. Writing the LITERAL, unresolved link line instead means every
    NEW interpreter's `import coordinator_core` follows wherever the link
    currently points, with no `.pth` rewrite needed on re-point. Used only
    when it currently resolves onto `package_root` (the install this call is
    converting) — any other value is not this checkout's link and is
    ignored, falling back to the plain resolved path exactly as before.

    Idempotent: a `.pth` already holding the plain path is left alone and
    reported as such rather than rewritten every run. The orphaned finder
    `.py` module is deliberately left on disk (still referenced by pip's
    RECORD for `pip uninstall`) — only the `.pth` file's CONTENT changes,
    matching this row's literal scope ("convert ... to a plain-path .pth
    line"), not a NEW artifact set.

    Advisory only: any resolution/read/write failure returns a `skip: ...`
    string rather than raising — this is a startup-cost optimization on an
    install that has already verified `coordinator_core` importable; it must
    never fail the install that already succeeded. The rewrite is machine
    state outside the settings home, so `COORDINATOR_DISABLE_MACHINE_MUTATION`
    refuses it."""
    program = "import sysconfig; print(sysconfig.get_path('purelib'))"
    try:
        proc = subprocess.run(
            [interpreter, "-c", program],
            timeout=10.0,
            capture_output=True,
            text=True,
            **_NO_CONSOLE,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "skip: could not resolve site-packages (probe failed)"
    if proc.returncode != 0 or not proc.stdout.strip():
        return "skip: could not resolve site-packages (probe returned no path)"

    site_packages = Path(proc.stdout.strip())
    mismatch = _direct_url_names_root(site_packages, package_name, package_root)
    if mismatch is not None:
        return mismatch
    prefix = _EDITABLE_PTH_PREFIX.format(package=package_name)
    try:
        pth_files = sorted(p for p in site_packages.glob(f"{prefix}*.pth") if p.is_file())
    except OSError as exc:
        return f"skip: could not scan {site_packages}: {exc}"
    if not pth_files:
        return f"skip: no {prefix}*.pth found under {site_packages}"

    plain_path = str(package_root.resolve())
    if engine_link:
        try:
            if Path(engine_link).resolve() == package_root.resolve():
                plain_path = engine_link
        except OSError:
            # Fail-safe, not a bug being hidden: an unresolvable `engine_link` (e.g. a
            # permission error on an intermediate path component) just means we cannot confirm
            # it names this checkout, so we fall through to the plain resolved path already
            # assigned above -- the same behavior as `engine_link` never having been passed.
            pass
    results: list[str] = []
    for pth in pth_files:
        try:
            existing = pth.read_text(encoding="utf-8")
        except OSError as exc:
            results.append(f"skip ({pth}): read failed: {exc}")
            continue
        if existing.strip() == plain_path:
            results.append(f"already plain-path: {pth}")
            continue
        if "import " not in existing:
            results.append(f"skip ({pth}): not an import-style finder .pth")
            continue
        from coordinator_core.install import substrate as _substrate

        blocked = _substrate._refuse_machine_mutation(
            str(pth), what=f"rewrite {pth.name} in site-packages", check_temp_path=False,
        )
        if blocked:
            print(f"  [editable-finder] REFUSED: {blocked}", file=sys.stderr)
            results.append(f"skip ({pth}): {blocked}")
            continue
        try:
            pth.write_text(plain_path + "\n", encoding="utf-8", newline="\n")
        except OSError as exc:
            results.append(f"skip ({pth}): write failed: {exc}")
            continue
        results.append(f"converted: {pth}")
    return "; ".join(results)


def provision_deps(
    agent_klabauter_root: Path,
    py: str,
    *,
    container_optin: bool = False,
    installs_engine: bool = True,
    agent_mode: bool = False,
) -> tuple[str, list[str]]:
    """Machine-first dependency provisioning (PM ruling 2026-08-17,
    superseding DR-307's healthy-venv prior-consent branch and retiring
    `--break-system-packages` for every ordinary caller — see this file's
    module docstring Negative-spec and
    docs/decisions/DR-3xx-machine-first-install-surface.md).

    The single exception is `container_optin` (docs/install/cloud-environment.md):
    an internal-only, keyword-only param — never a fourth positional, several
    callers in scripts/test_setup.py invoke this positionally — asserting
    "no other resident consumer" of the interpreter being provisioned.
    Honoured only when `sys.platform` is Linux AND `os.geteuid() == 0`
    (fail-closed: passed anywhere else, it is itself a refusal, not silently
    ignored). When honoured, a guarded (PEP-668) candidate is provisioned
    instead of refused, by appending `--break-system-packages` — and ONLY
    that, never a `PIP_BREAK_SYSTEM_PACKAGES` env var, which `_run_pip`'s
    `env = dict(os.environ)` would otherwise inherit invisibly — to that
    candidate's pip argv. This is an assertion of a checkable resident
    property, not container-detection, which is rejected.

    Order: enumerate the predictable, consumer-resolved interpreter set
    (`enumerate_provisioning_candidates`) -> verify NONE is PEP-668
    externally-managed (`_is_externally_managed`, checked BEFORE any
    install attempt) -> plain `pip install` of the declared deps AND the
    agent-klabauter package itself (`-e <agent_klabauter_root>`, so `[project.scripts]`
    console entrypoints materialise — C3's dependency) into EACH candidate
    -> verify (`_engine_installed`). No override flag is ever passed.

    NEGATIVE SPEC — `installs_engine` is False for a agent-klabauter dev tree:
    deps only, never `-e`. These candidates are the box's shared interpreters,
    and an editable install there makes the dev tree the engine for every
    bare `import coordinator_core` on the machine — a PM-rejected state,
    regressed more than once. Only the published agent-klabauter checkout
    installs itself. A dev-tree run that finds the engine already pointed at
    itself exits `EXIT_ENGINE_AT_DEV_TREE` rather than passing over it.

    A guarded (PEP-668) candidate that is not already satisfied is not
    refused: `engine_interpreter.ensure(<guarded interpreter>, dep_specs)` installs the declared
    deps with one `pip --target <settings-home>/engine-site`, stamped with the
    guarded minor (guarded candidates of differing minors exit 96) and the
    installer's own interpreter is returned as `engine_python` — no second
    interpreter; hooks and shims keep the system one. Guarded candidates skip
    the per-candidate pip loop and the editable-finder step, since nothing is
    installed into them. Exit 96 remains for the container opt-in refused off
    Linux/root and for pip discovering PEP 668 mid-install on a candidate the
    marker probe called unguarded.

    A genuine machine-level install failure that is NOT PEP-668 (permission-
    denied, network, disk) exits 1 naming the machine-level remediation.

    Idempotence keys on `_engine_installed` (deps importable AND
    `coordinator_core` pip-installed as a distribution), not on import
    alone — see that function's docstring for why a bare import check would
    silently skip the `pip install -e .` this chunk exists to run.

    `agent_klabauter_root` is the FLAG -> ENV -> repo-root resolved AGENT_KLABAUTER_ROOT (see
    `resolve_agent_klabauter_root`), not necessarily the script's own on-disk
    location — Review: code-reviewer 2026-07-21 Finding 7 (P2).

    Negative-spec: every machine-level attempt below is a PLAIN `pip
    install` with NO `--user` flag: `--user` is HOME-dependent and therefore wrong here.

    Returns `(engine_python, import_names)` — `engine_python` is the
    resolved interpreter for the FIRST candidate (the installer's own),
    which is what every downstream verification/PATH step in `main()`
    uses; every OTHER candidate (e.g. bare `python3`) is still provisioned
    in the loop below even though its resolved interpreter is not returned,
    because arming the dialect guard under it (ruling 1) does not require
    reporting it back to the caller."""
    print()
    print("--- Dependency provisioning (machine-first, derived from pyproject.toml) ---")

    pyproject = agent_klabauter_root / "pyproject.toml"
    if not pyproject.is_file():
        print(f"FAIL [deps] pyproject.toml not found at {pyproject} — cannot derive dependency list.", file=sys.stderr)
        _exit_flushed(1)

    dep_specs, import_names = derive_deps(pyproject)
    print(f"Derived dependency specs:  {' '.join(dep_specs)}")
    print(f"Derived import-probe list: {' '.join(import_names)}")

    if str(agent_klabauter_root) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root))
    from coordinator_core._settings_home import settings_home

    # `Path.home()` raises RuntimeError when neither HOME nor USERPROFILE resolves.
    try:
        settings_home_path = settings_home()
    except RuntimeError as exc:
        print(f"FAIL [deps] cannot resolve settings-home: {exc}", file=sys.stderr)
        print("  Remediation: set CLAUDE_HOME (or HOME on POSIX / USERPROFILE on Windows) and re-run.", file=sys.stderr)
        _exit_flushed(1)

    candidates = enumerate_provisioning_candidates(py)
    print(f"Predictable consumer-resolved interpreter set ({len(candidates)}):")
    for candidate in candidates:
        print(f"  - {candidate.label}: {candidate.path}")
        print("      consumers:")
        for consumer in candidate.consumers:
            print(f"        - {consumer}")

    container_optin_honoured = False
    if container_optin:
        geteuid = getattr(os, "geteuid", None)
        euid = geteuid() if geteuid is not None else None
        container_optin_honoured = sys.platform.startswith("linux") and euid == 0
        if not container_optin_honoured:
            print(
                "FAIL [deps] --i-assert-no-other-consumer refused: this opt-in ("
                '"no other resident consumer") is honoured only on Linux with effective uid 0 '
                f"— host is {sys.platform}, euid is {euid if euid is not None else 'unavailable'}.",
                file=sys.stderr,
            )
            _exit_flushed(EXIT_INTERPRETER_UNSUPPORTED)

    def _satisfied(interpreter: str) -> bool:
        if installs_engine:
            return _engine_installed(interpreter, import_names, agent_klabauter_root)
        return deps_importable(interpreter, import_names)

    # A guarded candidate that already satisfies its imports needs no pip
    # install, so it is not a refusal: it falls through to the PASS no-op below.
    guarded = [c for c in candidates if _is_externally_managed(c.path) and not _satisfied(c.path)]
    if guarded and container_optin_honoured:
        print()
        print(
            "CONTAINER-OPTIN-HONOURED [deps] --i-assert-no-other-consumer accepted on Linux/euid-0 "
            "— provisioning the guarded interpreter(s) below via --break-system-packages "
            "(asserted: no other resident consumer):",
        )
        for c in guarded:
            print(f"  - {c.label} ({c.path})")
    elif guarded:
        print()
        for c in guarded:
            print(f"  GUARDED (PEP 668 externally-managed): {c.label} ({c.path})")
        print(
            "Provisioning the declared deps into engine-site (pip --target) — "
            "no override flag, no second interpreter."
        )
        from coordinator_core.install import engine_interpreter

        prior_minor = engine_interpreter.stamp()
        try:
            # Hooks run under the guarded interpreter, not the installer (which may be the
            # relaunched example-retrieval-repo pin): engine-site must be built and stamped by it.
            minors = {c.path: tuple(engine_interpreter._minor_of(c.path)) for c in guarded}
            if len(set(minors.values())) > 1:
                print(
                    "FAIL [deps] guarded interpreters span more than one python minor, but "
                    "engine-site holds a single stamp: "
                    + ", ".join(f"{p} ({m[0]}.{m[1]})" for p, m in minors.items()),
                    file=sys.stderr,
                )
                print(
                    "  Remediation: leave one guarded minor on the box (uninstall or re-point the "
                    "others), then re-run: python3 scripts/setup.py",
                    file=sys.stderr,
                )
                _exit_flushed(EXIT_INTERPRETER_UNSUPPORTED)
            engine_interpreter.ensure(guarded[0].path, dep_specs)
            now_minor = minors[guarded[0].path]
            if prior_minor is not None and prior_minor != now_minor:
                print(
                    "engine-site re-provisioned: python "
                    f"{prior_minor[0]}.{prior_minor[1]} -> {now_minor[0]}.{now_minor[1]}"
                )
        except RuntimeError as exc:
            print(f"FAIL [deps] engine-site provisioning failed: {exc}", file=sys.stderr)
            print(
                "  Remediation: fix the machine-level install (permissions, network, disk), "
                "then re-run: python3 scripts/setup.py",
                file=sys.stderr,
            )
            _exit_flushed(1)
        print(f"PASS [deps] engine-site provisioned for {len(guarded)} guarded interpreter(s).")

    # Guarded candidates are served by engine-site: nothing is installed into them. All guarded
    # candidates share the one minor ensure() stamped (a mixed set exits above).
    engine_site_paths = {c.path for c in guarded} if not container_optin_honoured else set()

    engine_py: str | None = None
    for index, candidate in enumerate(candidates):
        if candidate.path in engine_site_paths:
            if index == 0:
                engine_py = candidate.path
            continue
        # trap: a non-installer interpreter whose pip cannot do an editable pyproject build (Xcode's
        # /usr/bin/python3) gets the deps only; the engine is served by the installer's own interpreter.
        engine_leg = installs_engine
        old_pip = _pip_too_old_for_editable(candidate.path) if installs_engine and index > 0 else None
        if old_pip:
            engine_leg = False
            print(
                f"[ADVISORY] [deps] {candidate.label} ({candidate.path}) has pip {old_pip}, older than "
                f"{_PIP_MIN_PEP660[0]}.{_PIP_MIN_PEP660[1]} (no PEP 660 editable build): coordinator_core "
                "is not installed under it; only its deps are provisioned."
            )
        if (_satisfied(candidate.path) if engine_leg or not installs_engine
                else deps_importable(candidate.path, import_names)):
            what = "and coordinator_core " if engine_leg else ""
            print(
                f"PASS [deps] {' '.join(import_names)} {what}already installed "
                f"under {candidate.label} ({candidate.path}) — no-op."
            )
            resolved = candidate.path
        else:
            pip_argv = [candidate.path, "-m", "pip", "install", *dep_specs]
            if engine_leg:
                pip_argv += ["-e", str(agent_klabauter_root)]
            if container_optin_honoured:
                # The opt-in's sole mechanism. Appended to the pip ARGV only — never
                # via env (`_run_pip`'s `env = dict(os.environ)` would inherit a
                # `PIP_BREAK_SYSTEM_PACKAGES` invisibly, defeating this).
                pip_argv.append("--break-system-packages")
                # The CONTAINER-OPTIN-HONOURED block above already names the
                # opt-in and lists every candidate it covers; repeating it per
                # candidate states one fact twice. This line stays because it is
                # the per-candidate progress marker, and it drops the ordinary
                # branch's "no override flag" clause, which is false here.
                print(f"Provisioning {candidate.label} ({candidate.path}).")
            else:
                print(f"Provisioning {candidate.label} ({candidate.path}) — machine-level, no --user, no override flag.")
            try:
                pip_proc = _run_pip(pip_argv)
            except subprocess.TimeoutExpired:
                print(f"FAIL [deps] pip install timed out after 600s under {candidate.path}.", file=sys.stderr)
                _exit_flushed(1)
            print(pip_proc.stdout, end="")

            pip_output = pip_proc.stdout.lower()
            no_pip = _pip_missing_hint(pip_output, candidate.path)
            if no_pip:
                print(f"FAIL [deps] {no_pip}", file=sys.stderr)
                _exit_flushed(1)
            if not container_optin_honoured and "externally-managed-environment" in pip_output:
                # The marker-file probe above said unguarded, but pip itself
                # refused mid-install — still a designed refusal, never an
                # override, never a fallback (see docstring).
                print(
                    f"FAIL [deps] {candidate.label} ({candidate.path}) refused: PEP 668 "
                    "externally-managed (discovered mid-install) — no override flag is ever passed.",
                    file=sys.stderr,
                )
                _exit_flushed(EXIT_INTERPRETER_UNSUPPORTED)

            if pip_proc.returncode != 0 or not (
                _satisfied(candidate.path) if engine_leg or not installs_engine
                else deps_importable(candidate.path, import_names)
            ):
                print(
                    f"FAIL [deps] machine-level install failed under {candidate.path} — "
                    "see output above.",
                    file=sys.stderr,
                )
                print(
                    "  Remediation: fix the machine-level install (permissions, network, disk), "
                    "then re-run: python3 scripts/setup.py",
                    file=sys.stderr,
                )
                _exit_flushed(1)
            print(f"PASS [deps] {candidate.label} ({candidate.path}) provisioned and verified.")
            resolved = candidate.path

        if engine_leg:
            # Plan C8: the engine's editable-install finder -> plain-path
            # .pth conversion.
            conv_result = convert_editable_finder_to_plain_path(
                candidate.path, agent_klabauter_root, engine_link=os.environ.get("COORDINATOR_ENGINE_ROOT")
            )
            print(f"  [editable-finder] {conv_result}")
        elif not installs_engine and _installed_engine_root(candidate.path) == agent_klabauter_root.resolve():
            print(
                f"FAIL [deps] {candidate.label} ({candidate.path}) imports coordinator_core from "
                f"this dev tree ({agent_klabauter_root}) — the global engine must be the published one.",
                file=sys.stderr,
            )
            print(
                "  Remediation: python3 <agent-klabauter checkout>/scripts/setup.py, or "
                f"{candidate.path} -m pip install --no-deps -e <agent-klabauter checkout>.",
                file=sys.stderr,
            )
            _exit_flushed(EXIT_ENGINE_AT_DEV_TREE)

        if index == 0:
            engine_py = resolved

    assert engine_py is not None  # candidates always has >=1 entry (the installer itself)
    return engine_py, import_names


# ---------------------------------------------------------------------------
# Test tooling — declared, probed, opt-in to install
# ---------------------------------------------------------------------------
#
# WHY THIS EXISTS. pytest and its plugins were ungoverned ambient machine state:
# pyproject.toml declared no test extra and no requirements file, so the
# documented fast/full tiers ran against whatever was installed. A clean
# Windows install on pytest 9.0.3 hit 4800 collection errors and an unrunnable
# suite (state/audits/2026-07-28-windows-install-dogfood-friction.md § F1/F2).
#
# WHY THE INSTALL IS OPT-IN BUT THE CHECK IS NOT. Installing is a machine
# mutation outside this repo's blast radius — pytest plugins auto-load into
# EVERY pytest run on the same interpreter, so an unasked-for plugin changes
# unrelated repos' suites. The version SKEW, by contrast, costs nothing to
# observe and is the thing that actually broke: so the floor is checked on
# every run and reported with the one command that fixes it, per CLAUDE.md
# § North star ("make the correct path cheaper than the wrong one" /
# design-as-offers — lead with the better alternative, not the violation).


def _parse_floor(spec: str) -> tuple[str, tuple[int, ...] | None]:
    """Split a pip spec into (distribution name, `>=` floor as an int tuple).

    Reads ONLY the `>=` form, which is every spec the test extra uses. Any
    other operator (`==`, `~=`, `<`, a marker, an extras suffix) yields a None
    floor and is reported as present/absent without a version comparison —
    deliberately narrow, because a half-correct PEP 440 reimplementation that
    silently mis-compares is worse than declining to compare. `packaging` is
    not available here: this script must run before ANY dependency is
    provisioned, so it is stdlib-only by construction."""
    m = re.match(r"^([A-Za-z0-9_.-]+)", spec.strip())
    dist = m.group(1) if m else spec.strip()
    floor_match = re.search(r">=\s*([0-9]+(?:\.[0-9]+)*)", spec)
    if not floor_match:
        return dist, None
    return dist, tuple(int(part) for part in floor_match.group(1).split("."))


def _version_tuple(version: str) -> tuple[int, ...] | None:
    """Leading numeric release segments of a version string, or None when the
    string does not start with one (a VCS/local build, say). Pre-release and
    local suffixes are truncated rather than ordered — the check below only
    ever asks "is this clearly BELOW the floor", and truncation cannot turn a
    satisfying version into a failing one."""
    m = re.match(r"^([0-9]+(?:\.[0-9]+)*)", version.strip())
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def _probe_dist_versions(interpreter: str, dist_names: list[str]) -> dict[str, str | None]:
    """Installed version of each distribution under `interpreter`, or None when
    it is not installed there. Metadata rather than an import probe, because
    the floor check needs the VERSION — and because a pytest plugin is resolved
    by entry point, not by anyone importing it.

    Same timeout discipline as `deps_importable` above: `interpreter` may be a
    bare name resolved via the resolve_python fallback (a Windows
    App-Execution-Alias stub), the shape that hung a real install on
    2026-07-14."""
    program = (
        "import json,sys\n"
        "from importlib.metadata import version, PackageNotFoundError\n"
        "out={}\n"
        "for name in sys.argv[1:]:\n"
        "    try: out[name]=version(name)\n"
        "    except PackageNotFoundError: out[name]=None\n"
        "print(json.dumps(out))\n"
    )
    try:
        proc = subprocess.run(
            [interpreter, "-c", program, *dist_names],
            timeout=30.0,
            capture_output=True,
            text=True,
            **_NO_CONSOLE,
        )
        if proc.returncode != 0:
            return {name: None for name in dist_names}
        return json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, ValueError):
        return {name: None for name in dist_names}


def _install_test_deps(engine_py: str, specs: list[str]) -> None:
    """pip-install the test extra under `engine_py` — the interpreter
    `provision_deps` already resolved and verified (a machine-first
    candidate).

    Taking `engine_py` as given keeps this function free of any
    home/settings-path resolution of its own — no `expanduser`, no
    `Path.home()`, no hand-built `~/...`.

    No PEP-668 retry, and no container carve-out either: this path never
    passes `--break-system-packages` (machine-first-install-surface plan, C2)
    — a guarded interpreter is swapped, never bypassed with an override flag,
    and that applies to this extra the same as the required set
    `provision_deps` already refuses on. The `--i-assert-no-other-consumer` opt-in
    reaches `provision_deps` ONLY; the test extra is developer tooling with no
    cloud-provisioning caller, so the exception deliberately stops short of it.
    The blanket claim that the flag "no longer exists anywhere in this
    installer" was true when written and is not any more.

    Fails loud: this path only runs when the operator explicitly passed
    --with-test-deps, and silently half-installing the tooling is how F2
    happened in the first place."""
    print(f"Installing test extra under {engine_py}: {quote_specs(specs)}")
    try:
        proc = _run_pip([engine_py, "-m", "pip", "install", *specs])
    except subprocess.TimeoutExpired:
        print(f"FAIL [test-deps] pip install timed out after 600s under {engine_py}.", file=sys.stderr)
        _exit_flushed(1)
    print(proc.stdout, end="")

    no_pip = _pip_missing_hint(proc.stdout, engine_py)
    if no_pip:
        print(f"FAIL [test-deps] {no_pip}", file=sys.stderr)
        _exit_flushed(1)
    if proc.returncode != 0:
        is_pep668 = "externally-managed-environment" in proc.stdout.lower()
        print("FAIL [test-deps] test-extra install failed — see output above.", file=sys.stderr)
        if is_pep668:
            print(
                # Same uv correction as the primary remediation above; see that comment.
                "  Machine Python is externally-managed (PEP 668). No override flag is ever "
                "passed — provision under a supported (non-externally-managed) interpreter "
                "instead (pyenv, no admin rights, or a python.org release — NOT a uv-managed "
                "Python, which ships the same EXTERNALLY-MANAGED marker), then re-run with "
                "--with-test-deps.",
                file=sys.stderr,
            )
        _exit_flushed(1)


def handle_test_tooling(agent_klabauter_root: Path, engine_py: str, args: Args) -> None:
    """Check (always) and optionally install (--with-test-deps) the declared
    test extra, derived from pyproject.toml — never a second hardcoded list.

    Verify-don't-trust applies to the install too: the post-install report is
    the SAME metadata probe used for the check, so an install that exits 0 but
    lands nothing under `engine_py` is visible rather than reported as success.
    """
    print()
    print(f"--- Test tooling ([project.optional-dependencies].{TEST_EXTRA}) ---")

    pyproject = agent_klabauter_root / "pyproject.toml"
    specs, _ = derive_deps(pyproject, extra=TEST_EXTRA)
    if not specs:
        print(f"[ADVISORY] no [project.optional-dependencies].{TEST_EXTRA} declared — nothing to check.")
        if args.with_test_deps:
            print(
                f"FAIL [test-deps] --with-test-deps passed but pyproject.toml declares no "
                f"'{TEST_EXTRA}' extra at {pyproject}.",
                file=sys.stderr,
            )
            _exit_flushed(1)
        return

    print(f"Derived test specs: {' '.join(specs)}")

    if args.with_test_deps:
        _install_test_deps(engine_py, specs)

    floors = [_parse_floor(spec) for spec in specs]
    installed = _probe_dist_versions(engine_py, [dist for dist, _ in floors])

    unmet: list[str] = []
    for spec, (dist, floor) in zip(specs, floors):
        have = installed.get(dist)
        if have is None:
            print(f"ADVISORY [test-deps] {dist} — not installed under {engine_py}")
            unmet.append(spec)
            continue
        have_tuple = _version_tuple(have)
        if floor is None or have_tuple is None:
            print(f"PASS [test-deps] {dist} {have} (no comparable floor declared)")
            continue
        floor_str = ".".join(str(part) for part in floor)
        if have_tuple < floor:
            print(f"ADVISORY [test-deps] {dist} {have} is BELOW the declared floor >={floor_str}")
            unmet.append(spec)
        else:
            print(f"PASS [test-deps] {dist} {have} (>= {floor_str})")

    if not unmet:
        return

    print()
    if args.with_test_deps:
        print(
            "WARN [test-deps] the install above reported success but the extra is still "
            f"unsatisfied under {engine_py} — see the advisories above.",
            file=sys.stderr,
        )
        return
    print("  The engine install is unaffected — this is the TEST tier only, and it is advisory.")
    print("  It is reported because running the documented test command against tooling below")
    print("  the declared floor is what produced 4800 collection errors on 2026-07-28.")
    print("  To provision it:")
    print(f"    {setup_invocation()} --with-test-deps")
    print(f"  Or just the missing ones:  {engine_py} -m pip install {quote_specs(unmet)}")


def print_symbols_extra_hint(agent_klabauter_root: Path) -> None:
    """Print ONE advisory line pointing at the optional `symbols` extra
    (non-Python symbol extraction, coordinator_core/ops/foreign_symbols.py).

    Deliberately never checked, probed, or installed here -- unlike
    `handle_test_tooling` above, there is no version-floor drift risk to
    report (the dependency is either present or absent, not skewed), and the
    package resolves against a PRIVATE git ref. Most current install targets
    already have credentials for that repo by convention and can install this
    extra straightforwardly; a genuine credential-less minority exists too,
    and for that machine attempting to import-probe or pip-check the extra
    here would be indistinguishable from a real failure -- so this stays a
    single informational line rather than a checked/verified step. Advisory-
    only and MUST NOT affect the exit code or be treated as a verification
    step (PM ruling 2026-08-08: "fail gracefully if the user doesn't have
    access to example-retrieval-repo" -- the credential-less case is real but a
    minority, not the expected-default path). Reads the extra name from
    pyproject.toml rather than hardcoding it twice, same discipline as
    TEST_EXTRA above; silently no-ops if the extra is absent (nothing to hint
    at)."""
    pyproject = agent_klabauter_root / "pyproject.toml"
    specs, _ = derive_deps(pyproject, extra=SYMBOLS_EXTRA)
    if not specs:
        return
    print()
    print("[INFO] Non-Python symbol extraction (TypeScript, etc.) is available via the optional")
    print(f"  '{SYMBOLS_EXTRA}' extra -- requires access to the private example-retrieval-repo repo. To install:")
    print(f"    {_symbols_extra_install_hint()}")


def _symbols_extra_install_hint() -> str:
    """Render the pip-install line for `print_symbols_extra_hint`'s
    remediation line, matching `setup_invocation`'s host-shell-aware
    convention (this repo's editable install target is `.[symbols]` from the
    repo root, not a PyPI package name -- coordinator_core is not published)."""
    if os.name == "nt":
        return "python -m pip install -e .[symbols]"
    return 'python3 -m pip install -e ".[symbols]"'


def _is_publish_mirror(path: Path) -> bool:
    """True iff `path` resolves under (or equals) any registered
    `publish.mirrors.*.path` entry in the machine-local registry — the same
    mechanism the cross-repo write guard uses to identify the mirror
    (`coordinator_core.bash_guards._write_bump_applicability.
    target_is_publish_destination`), reused rather than re-derived here.

    Fails open (`False`) when `coordinator_core` is not importable yet (this
    function may run before `sys.path` carries it — see call sites), when
    the registry has no `publish.mirrors.*` entries at all (the OSS case,
    a pure no-op), or on any other resolution failure."""
    try:
        from coordinator_core.bash_guards._write_bump_applicability import (
            target_is_publish_destination,
        )
    except ImportError:
        return False
    try:
        return target_is_publish_destination(str(path))
    except Exception:
        return False


#: Structural markers under a DoE dev-clone's ``coordinator/`` that identify it as
#: a real coordinator-claude source checkout. ANY one matching is sufficient.
#:
#: negative-spec: do NOT narrow this back to a single path. It was
#: ``coordinator/CLAUDE.md`` alone until DoE retired that file (`e8f9051db`,
#: "finish the coordinator/CLAUDE.md retirement and re-point every citation"), at
#: which point the real dev clone stopped being recognised as a source checkout at
#: all, `_resolve_coordinator_claude_root` fell through to a sibling-dir guess that
#: does not exist, and `scripts/setup.py` aborted with exit 90 on every run. A
#: one-file probe makes a sibling repo's ordinary retirement into our outage; the
#: any-of set is the fix, so keep it plural.
# Split into distinctive
# vs generic markers rather than one flat `any(...)` tuple. `commands/`,
# `hooks/`, `skills/` are common-enough directory names that any ONE of them
# existing under an arbitrary `coordinator/` subdirectory (not necessarily a
# coordinator-claude checkout at all) was previously sufficient on its own
# to satisfy `has_dev_clone_shape`. The distinctive markers stay
# sufficient alone (they don't collide with an unrelated project's
# scaffold); the generic ones now require at least 2-of-3 co-occurring —
# this only narrows acceptance (a real coordinator-claude dev clone still
# has all six), never widens it.
# The distinctive markers (`_DEV_CLONE_DISTINCTIVE_MARKERS`) are defined once, in
# coordinator_install.py, beside the DoE-presence predicate that shares them.
_DEV_CLONE_GENERIC_MARKERS = (
    "commands",
    "hooks",
    "skills",
)
_DEV_CLONE_GENERIC_MIN_COUNT = 2


def _install_module_script(agent_klabauter_root_resolved: Path) -> Path:
    """The one authoritative coordinator_install.py: the engine tree's, never a plugin copy."""
    return Path(agent_klabauter_root_resolved) / "coordinator" / "lib" / "install" / "coordinator_install.py"


def _install_module() -> "types.ModuleType":
    """coordinator_install.py loaded by path (stdlib-only; it owns the DoE-presence predicate)."""
    name = "_setup_coordinator_install"
    if name in sys.modules:
        return sys.modules[name]
    script = _install_module_script(Path(__file__).resolve().parents[1])
    spec = importlib.util.spec_from_file_location(name, script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # its dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def _is_doe_tree(path: Path) -> bool:
    """The shared predicate (`coordinator_install.is_doe_tree`), with this script's publish-mirror test."""
    return _install_module().is_doe_tree(path, _is_publish_mirror)


def _doe_evidence_values() -> list[str]:
    """The shared evidence (`coordinator_install.doe_evidence_values`)."""
    return _install_module().doe_evidence_values()


def _doe_tree_from_evidence() -> Path | None:
    """The DoE source tree this box's evidence names, else None (shared predicate)."""
    return _install_module().doe_tree_from_evidence(_doe_evidence_values(), _is_publish_mirror)


def _authoring_tree_on_box(coord_path: Path) -> str | None:
    """Name the authoring tree that makes this box a makers' box, or None.

    PM ruling 2026-09-23: an engine install on a box where the agent-klabauter source
    tree or the DoE source tree is present runs the `candidate` channel;
    without either, it runs `main`. Agent-Klabauter is found through
    `engine_source_root()`, whose registry key survives the publish rename
    (a literal repo-named key in this file does not); DoE through
    `_is_doe_tree(coord_path)` or, when the resolved root is not itself DoE
    (an OSS sibling), `_doe_tree_from_evidence`."""
    try:
        from coordinator_core.engine_root import engine_source_root

        source = engine_source_root()
    except Exception:
        source = None
    if source and Path(source).is_dir():
        return f"engine source tree at {source}"
    if _is_doe_tree(coord_path):
        return f"DoE source tree at {coord_path}"
    doe_tree = _doe_tree_from_evidence()
    if doe_tree is not None:
        return f"DoE source tree at {doe_tree}"
    return None


def _looks_like_coordinator_claude_source(path: Path) -> bool:
    """Positive evidence `path` is an actual coordinator-claude checkout,
    either shape: the OSS mirror/source-clone shape (`.claude-plugin/
    plugin.json` PLUS at least one of `commands/`, `hooks/` — plugin.json
    alone does not distinguish a real source clone from a publish mirror,
    which also ships plugin.json), or the DoE dev-clone shape (see
    `_DEV_CLONE_DISTINCTIVE_MARKERS`/`_DEV_CLONE_GENERIC_MARKERS` above —
    NOT `coordinator/CLAUDE.md`, which DoE retired; see the negative-spec
    on those constants)."""
    has_oss_shape = (path / ".claude-plugin" / "plugin.json").is_file() and (
        (path / "commands").is_dir() or (path / "hooks").is_dir()
    )
    coordinator_dir = path / "coordinator"
    has_distinctive_marker = _install_module().has_doe_dev_clone_marker(path)
    generic_marker_count = sum(
        (coordinator_dir / marker).exists()
        for marker in _DEV_CLONE_GENERIC_MARKERS
    ) if coordinator_dir.is_dir() else 0
    has_dev_clone_shape = has_distinctive_marker or generic_marker_count >= _DEV_CLONE_GENERIC_MIN_COUNT
    return has_oss_shape or has_dev_clone_shape


def _coordinator_root_from_content_root() -> "Path | None":
    """The coordinator content root `coordinator_core.content_root.read_content_root()`
    resolves, as a coordinator-claude source checkout.

    The raw value may be a clone root whose plugin source lives one directory
    down, so a value that does not itself look like a source checkout goes
    through `_resolve_plugin_root_for_machine_local` before being offered.

    Returns None when nothing resolves, the path is not a directory, or neither
    shape matches — a stale value falls through to the sibling-dir rung, never
    pins the resolver to a dead path. A resolver failure prints an advisory and
    reads as None: this rung is best-effort and must not abort the installer.

    Imported in-function: this script runs before `coordinator_core`'s
    third-party deps are provisioned.

    negative-spec: does NOT read `publish.mirrors.coordinator_claude.path`, a
    generated downstream mirror that `_is_publish_mirror` exists to reject."""
    try:
        from coordinator_core.content_root import read_content_root

        recorded = read_content_root()
        if not recorded:
            return None
        candidate = Path(recorded)
        if not candidate.is_dir():
            return None
        if _looks_like_coordinator_claude_source(candidate):
            return candidate
        return _resolve_plugin_root_for_machine_local(candidate)
    except Exception as exc:
        print(f"[ADVISORY] content-root resolution failed ({exc}); skipping that rung.", file=sys.stderr)
        return None


def migrate_legacy_content_root() -> None:
    """Carry a pre-rename machine config forward so `read_content_root()` resolves it.

    Delegates to `coordinator_core.content_root.migrate_legacy_config()`, which
    acts only when `repos.content_root` is unset and a legacy source resolves.
    Prints one line when it migrated; a failure is an advisory, never fatal."""
    try:
        from coordinator_core.content_root import migrate_legacy_config

        result = migrate_legacy_config()
    except Exception as exc:
        print(f"[ADVISORY] machine config migration skipped ({exc}).", file=sys.stderr)
        return
    if result.migrated:
        print(f"MIGRATED [content-root] {result.value} (from {result.source}); wrote {', '.join(result.written)}")


def report_content_root_stale() -> None:
    """Print one line per pre-rename content-root key or environment variable this box holds; read only."""
    try:
        from coordinator_core.content_root_stale import render, stale_findings
        from coordinator_core.machine_resolver import _registry_get_exact

        findings = stale_findings(os.environ, _registry_get_exact)
    except Exception as exc:
        print(f"[ADVISORY] content-root stale check skipped ({exc}).", file=sys.stderr)
        return
    if findings:
        print(f"STALE [content-root] {render(findings)}")


#: Registry keys naming the content SOURCE checkout, tried in order, when the
#: sibling-dir default turns out to be a registered publish mirror.
_PLUGIN_SOURCE_PATH_KEY = "plugin.mirrors.agent-coordinator.source_path"
_CONTENT_SOURCE_REGISTRY_KEYS = (
    "engine.working_repos.content_root",
    _PLUGIN_SOURCE_PATH_KEY,
)


def _content_source_from_registry() -> "tuple[Path, str] | None":
    """The content source checkout a publisher box registers, as `(path, key)`.

    Tries `_CONTENT_SOURCE_REGISTRY_KEYS` in order and returns the first value
    that is set and is NOT itself a registered publish mirror (a mirror is never
    a content root). None when no key yields one; a registry read failure prints
    an advisory and reads as None, never aborting the installer."""
    try:
        from coordinator_core.machine_resolver import registry_get
    except ImportError:
        return None
    for key in _CONTENT_SOURCE_REGISTRY_KEYS:
        try:
            value = registry_get(key)
        except Exception as exc:  # noqa: BLE001 - best-effort rung
            print(f"[ADVISORY] registry resolution failed ({exc}); skipping {key}.", file=sys.stderr)
            continue
        if not value:
            continue
        raw = Path(value)
        if not raw.is_dir():
            print(f"[ADVISORY] {key} names {raw}, which does not exist; skipping this rung.", file=sys.stderr)
            continue
        if key == _PLUGIN_SOURCE_PATH_KEY and raw.name == "coordinator":
            # That key names the plugin root `<clone>/coordinator`; the content source is the clone.
            derived = raw.parent
        else:
            derived = _resolve_plugin_root_for_machine_local(raw) or raw
        if _is_publish_mirror(derived) or _is_publish_mirror(raw):
            continue
        return derived, key
    return None


class CoordSourceRung(Enum):
    """Identity of the rung `_resolve_coordinator_claude_root` resolved a
    candidate from — the undecorated discriminant callers MUST branch on.

    Defect class fix 2026-08-08 (see
    state/debt-backlog/2026-08-08-a-decorated-string-is-used-as-a-control-
    91d15e71174a.yaml): `_resolve_coordinator_claude_root` used to return only
    a human-readable `coord_source` string, and all four call sites branched
    on that string (`==`, `.startswith`, `in`) against literals. A diagnostic
    suffix appended to the string for display purposes (` [UNRESOLVED --
    PATH DOES NOT EXIST]`) silently broke an exact-`==` branch, disabling the
    `git clone` remediation on precisely the fresh-OSS-box case it exists
    for; a later fix widened the check to `.startswith`, which is still a
    string-shape dependency and remains breakable the same way by a future
    annotation. `CoordSourceRung` carries no display text at all — nothing
    about it can be broken by decorating a message — so branching on it is
    Structurally immune to this defect class. `CoordSourceResolution` below
    pairs a rung with the display string that print statements want, so the
    two purposes (control-flow vs. presentation) can never be reconflated."""

    FLAG = auto()
    ENV = auto()
    CONTENT_ROOT = auto()
    SIBLING_DIR_DEFAULT = auto()
    REGISTRY_CONTENT_SOURCE = auto()


@dataclass(frozen=True)
class CoordSourceResolution:
    """Identity + presentation for a resolved coordinator-claude root.

    `rung` is the undecorated control-flow discriminant — callers branch on
    it, never on `display`. `display` is free-form human-readable text meant
    ONLY for printing; it may be annotated/decorated at will (e.g. a
    publish-mirror rejection or an unresolved-path note) without ever risking
    a control-flow branch, because no branch may read it.

    Negative-spec: no field on this dataclass is compared with `==`,
    `.startswith`, or `in` against a string literal anywhere in this file.
    `is_publish_mirror_rejected` and `is_unresolved` are their own booleans
    for exactly the two conditions that used to be encoded as suffixes on
    the display string."""

    rung: CoordSourceRung
    display: str
    is_publish_mirror_rejected: bool = False
    is_unresolved: bool = False


def _resolve_coordinator_claude_root(repo_root: Path, args: Args) -> tuple[Path, CoordSourceResolution]:
    """Resolve the coordinator-claude sibling root and describe the source
    used: --coordinator-root flag -> COORDINATOR_CLAUDE_ROOT env ->
    `read_content_root()` -> sibling-dir default (`../agent-coordinator`)
    (now honesty-gated, see below). Shared by `check_coordinator_claude_dep`
    and `register_agent_klabauter_root` so both resolve the SAME candidate root
    regardless of whether the (hard) dep-check ran (e.g. --skip-dep-check) —
    code-reviewer 2026-07-21 Finding 3 (P1), extracted so
    `register_agent_klabauter_root` can resolve a plugin_root for
    `resolve_machine_local_cli` without duplicating this ladder.

    Returns `(candidate_path, CoordSourceResolution)` — see that dataclass's
    docstring for why identity (`.rung`) and presentation (`.display`) are
    kept apart (defect-class fix 2026-08-08).

    Content-root rung: `_coordinator_root_from_content_root` reads the one
    resolved content root (registry key, pointer files, installed plugin).
    It outranks the sibling-dir default (merely a directory that happens to
    sit next door): better evidence outranks weaker evidence. Explicit
    operator overrides (flag/env) still outrank everything. On a box where
    BOTH a registered content root and a sibling dir exist, this CHANGES
    which one wins — that is the intended fix, not a side effect.

    Defect fix 2026-08-07: the sibling-dir default is NOT accepted blind —
    the returned `CoordSourceResolution.is_publish_mirror_rejected` is True
    whenever the resolved candidate (from ANY rung, including the content-root
    rung and an explicit override) is a registered `publish.mirrors.*.path`
    entry (a generated downstream copy, never the source checkout the
    hard-dep gate must walk). This function still returns the candidate path
    unconditionally — callers that need to fail loud on the rejection
    (`check_coordinator_claude_dep`) inspect the boolean; callers that merely
    display the source (this docstring's own callers) surface the rejection
    via `.display` in their own printed diagnostics for free.

    Defect fix 2026-08-07 (C1Cc): the sibling-dir default previously
    fabricated a guess and returned it whether or not it existed on disk —
    the ONLY rung in this ladder with no failure path at all, a silent
    wrong-answer hazard on a clean OSS box where the guessed sibling
    directory does not exist. It is now `os.path.isdir`-verified; when the
    guess does not exist, `CoordSourceResolution.is_unresolved` is True (same
    signalling purpose as the publish-mirror rejection above, kept as its own
    boolean rather than a display-string suffix) instead of being returned as
    if it were a verified answer. The path itself is still returned
    unconditionally (same contract as every other rung) so existing callers
    that print/inspect `coord_path` keep working; `check_coordinator_claude_dep`
    already fails loud with an actionable git-clone remediation whenever
    `_looks_like_coordinator_claude_source(coord_path)` is False, which an
    unresolved guess always is."""
    # The content-root rung can print an [ADVISORY] to stderr, and this
    # function is called 4x per run, so an operator who passed
    # --coordinator-root explicitly (and is entitled to no resolution chatter
    # at all) must not see it. Short-circuited: the rung is only evaluated
    # once no explicit override is present.
    is_unresolved = False
    if args.coordinator_root:
        candidate, rung, display = Path(args.coordinator_root), CoordSourceRung.FLAG, "--coordinator-root flag"
    elif os.environ.get("COORDINATOR_CLAUDE_ROOT"):
        candidate, rung, display = Path(os.environ["COORDINATOR_CLAUDE_ROOT"]), CoordSourceRung.ENV, "COORDINATOR_CLAUDE_ROOT env"
    else:
        content_root = _coordinator_root_from_content_root()
        if content_root is not None:
            candidate, rung, display = content_root, CoordSourceRung.CONTENT_ROOT, "content root (repos.content_root)"
        else:
            candidate = repo_root.parent / "agent-coordinator"
            rung, display = CoordSourceRung.SIBLING_DIR_DEFAULT, "sibling-dir default"
            doe_tree = None if _is_doe_tree(candidate) else _doe_tree_from_evidence()
            if doe_tree is not None:
                # A guess beside the checkout never outranks evidence of the DoE tree.
                candidate, rung = doe_tree, CoordSourceRung.REGISTRY_CONTENT_SOURCE
                display = "DoE source tree (sentinel / content-root / live_path evidence)"
            elif not os.path.isdir(candidate):
                is_unresolved = True
                display = f"{display} [UNRESOLVED -- PATH DOES NOT EXIST]"
    is_publish_mirror_rejected = _is_publish_mirror(candidate)
    if is_publish_mirror_rejected and rung is CoordSourceRung.SIBLING_DIR_DEFAULT:
        # A publisher box: the sibling default IS the mirror. The registry names
        # the real source checkout; never settle on the mirror itself.
        source = _content_source_from_registry()
        if source is not None:
            candidate, key = source
            rung, display = CoordSourceRung.REGISTRY_CONTENT_SOURCE, f"{key} registry key"
            is_publish_mirror_rejected = False
            is_unresolved = False
    if is_publish_mirror_rejected:
        display = f"{display} [PUBLISH MIRROR -- REJECTED]"
    return candidate, CoordSourceResolution(
        rung=rung,
        display=display,
        is_publish_mirror_rejected=is_publish_mirror_rejected,
        is_unresolved=is_unresolved,
    )


def _resolve_plugin_root_for_machine_local(coord_path: Path) -> Path | None:
    """Thin wrapper over `coordinator_core.coordinator_root`'s implementation
    (moved there so it's importable from a stdlib-only module — see that
    module's docstring). Imported INSIDE the function, not at module scope:
    this script is the bootstrap installer and runs before `coordinator_core`'s
    third-party deps are provisioned, mirroring the established pattern at
    this file's other in-function `coordinator_core` imports."""
    from coordinator_core.coordinator_root import (
        _resolve_plugin_root_for_machine_local as _impl,
    )

    return _impl(coord_path)


#: repo_root/AGENTS.md's first line in a agent-klabauter clone -- the
#: klabauter payload's own entry-point file, staged today at
#: dist/klabauter-toplevel/AGENTS.md and flat-mirrored to the published repo
#: root (setup/publish-targets.portable row `agent-klabauter-publish-repo-
#: toplevel`; dist/klabauter-toplevel/.percolate-ignore explicitly documents
#: AGENTS.md as shipped, never destination-native). Agent-klabauter's own repo
#: root carries no AGENTS.md at all (verified).
_KLABAUTER_AGENTS_MD_MARKER = "# agent-klabauter"

#: docs/install/agent-install-manifest.json's `repo_id` value in a
#: agent-klabauter working tree -- an authored contract field (agent-install-
#: contract.md), read here as agent-klabauter's own positive identity assertion. The
#: klabauter counterpart (docs/install/klabauter-agent-install-manifest.json)
#: is NOT YET staged into dist/klabauter-toplevel (no publish-targets.portable
#: row admits it), so a real agent-klabauter clone carries no
#: docs/install/agent-install-manifest.json today -- this repo_id check must
#: stay agent-klabauter-only until that gap closes.
_AGENT_KLABAUTER_MANIFEST_REPO_ID = "agent-klabauter"

#: `resolve_repo_identity`'s return vocabulary. Trap: never spell these with a
#: repo name -- the publish rewrite maps the private name onto the public one,
#: so `== "<private>"` reads `== "<public>"` in the mirror and every
#: "am I the authoring tree?" test flips to true on a consumer install.
IDENTITY_AUTHORING = "engine-authoring"
IDENTITY_MIRROR = "engine-mirror"

#: The value form `machine-local set engine.working_repos.agent_klabauter` accepts: a key
#: reference to `repos.agent_klabauter`, because the registry refuses an absolute path under
#: that key's root.
ENGINE_WORKING_REPO_REFERENCE = "${repos.agent_klabauter}"


def resolve_repo_identity(repo_root: Path) -> str | None:
    """Determine whether `repo_root` is a agent-klabauter working tree or a
    published agent-klabauter clone -- this script is the standalone
    installer for BOTH repos (see module docstring), and the two need
    DIFFERENT machine-local registrations (see `register_agent_klabauter_root`).

    Returns IDENTITY_AUTHORING, IDENTITY_MIRROR, or None when neither
    tree's positive marker is present.

    Deliberately asserts identity from a marker each payload SHIPS, never
    from the other payload's absence -- klabauter is a content mirror of
    agent-klabauter, so anything identical in both trees (e.g. `[project] name =
    "coordinator_core"` in pyproject.toml, verified identical) is useless as
    a signal, and "agent-klabauter's file is missing" is equally true on a
    partial/corrupt checkout of either repo. Checked in this order because
    only the klabauter marker is unambiguous on its own tree; the agent-klabauter
    manifest check runs second and is scoped by `_AGENT_KLABAUTER_MANIFEST_REPO_ID`
    rather than mere file presence for the same reason.

    Spec backlink: cross-repo/inbox/2026-08-05-coordinator-content-repo-em-klabauter-
    location-belongs-in-the-registry-not-a-pointer-file.md
    """
    agents_md = repo_root / "AGENTS.md"
    if agents_md.is_file():
        try:
            first_line = agents_md.read_text(encoding="utf-8").splitlines()[0]
        except (OSError, IndexError):
            first_line = ""
        if first_line.strip().startswith(_KLABAUTER_AGENTS_MD_MARKER):
            return IDENTITY_MIRROR

    manifest = repo_root / "docs" / "install" / "agent-install-manifest.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if data.get("repo_id") == _AGENT_KLABAUTER_MANIFEST_REPO_ID:
            return IDENTITY_AUTHORING

    return None


def check_governed_authoring_surfaces_manifest(repo_root: Path, args: Args) -> None:
    """SOFT, PERMANENTLY (downgraded from HARD 2026-09-01; was PM ruling
    2026-08-29) — this probe advises, it does not gate another repo's
    release. `coordinator_core.bash_guards.dispatch.
    resolve_governed_authoring_surfaces` reads `<plugin_root>/governed-
    authoring-surfaces.json` fresh on every Bash call, and a miss (absent,
    unreadable, bad JSON, wrong shape) degrades `guard-doctrine-surface-bash-
    write` to a silent DECLINE. That is still worth flagging at install time
    — but two independently-versioned repos plus a hard gate on the other's
    artifact means every coordinator-claude engine release can brick installs
    of a current-but-older agent-klabauter checkout on the manifest's mere presence or
    shape, and DoE confirmed on 2026-09-01 that this manifest has never once
    reached a published mirror: the hard gate was failing on an artifact that
    does not exist on the release path it was meant to protect. Do not
    re-arm this as a hard gate after DoE publishes it — if this ever becomes
    a gate again, it gates on a DECLARED MINIMUM PLUGIN VERSION, never on
    file presence/shape, which cannot distinguish "not shipped yet" from
    "genuinely broken".

    RUNTIME STAYS FAIL-OPEN — this only ever advised the INSTALLER, never
    gated it: `resolve_governed_authoring_surfaces` and
    `guard-doctrine-surface-bash-write` must keep loud-fail-open at runtime
    regardless of this probe's severity, since a runtime hard-deny would
    refuse every Bash call on an install with no plugin, bricking the tool.

    Only runs when `check_coordinator_claude_dep` already passed (same call-
    site guard as that function), so `coord_path` here is a verified
    coordinator-claude checkout, not an unresolved guess."""
    print()
    print("--- Dep check: governed-authoring-surfaces manifest (soft) ---")

    coord_path, _coord_source = _resolve_coordinator_claude_root(repo_root, args)
    plugin_root = _resolve_plugin_root_for_machine_local(coord_path)
    if plugin_root is None:
        print(f"WARN [soft] governed-authoring-surfaces manifest — could not resolve a plugin root under "
              f"{coord_path}")
        print("  guard-doctrine-surface-bash-write would find no manifest to read and decline every call.")
        return

    manifest_path = plugin_root / "governed-authoring-surfaces.json"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"WARN [soft] governed-authoring-surfaces manifest — absent at {manifest_path}")
        print("  guard-doctrine-surface-bash-write reads this file on every Bash call; with no file")
        print("  present it silently declines rather than enforcing anything.")
        return
    except Exception as exc:  # noqa: BLE001 -- any other read/parse failure is advisory too
        print(f"WARN [soft] governed-authoring-surfaces manifest — unreadable at {manifest_path} "
              f"({type(exc).__name__})")
        print("  guard-doctrine-surface-bash-write cannot parse this file and will silently decline")
        print("  rather than enforcing anything.")
        return

    if not isinstance(data, list) or not all(isinstance(entry, str) for entry in data):
        print(f"WARN [soft] governed-authoring-surfaces manifest — {manifest_path} is valid JSON but not a "
              f"flat list of strings")
        print("  guard-doctrine-surface-bash-write expects a flat JSON array of surface-path strings and")
        print("  will silently decline rather than enforcing anything against this shape.")
        return

    print(f"PASS [soft] governed-authoring-surfaces manifest — {len(data)} surface(s) at {manifest_path}")


def check_coordinator_claude_dep(repo_root: Path, args: Args) -> None:
    """coordinator-claude sibling-dep check (hard, PM ruling 2026-08-03) — fails
    loud (exit 90) when missing/broken. `main()` only calls this function when
    the --skip-dep-check + --accept-missing-deps-risk override pair was NOT
    supplied (see `main`'s `if args.skip_dep_check: ... else:
    check_coordinator_claude_dep(...)` branch), so there is no separate
    override check to make here — reaching this function at all means the
    override was not accepted, and a missing/broken dep is fatal."""
    print()
    print("--- Dep check: coordinator-claude (hard) ---")

    coord_path, coord_source = _resolve_coordinator_claude_root(repo_root, args)

    print(f"coordinator-claude root source: {coord_source.display}")
    print(f"coordinator-claude candidate: {coord_path} (source: {coord_source.display})")

    if coord_source.is_publish_mirror_rejected:
        print(
            f"ERROR [hard] coordinator-claude — {coord_path} is a registered PUBLISH MIRROR "
            f"(publish.mirrors.*.path), not the source checkout (exit {EXIT_HARD_DEP_MISSING})",
            file=sys.stderr,
        )
        print("  A publish mirror is a generated downstream copy — the hard-dep gate must walk", file=sys.stderr)
        print("  the real coordinator-claude SOURCE checkout, never a mirror.", file=sys.stderr)
        print(file=sys.stderr)
        print("  Remedy: register the source checkout in the machine-local registry --", file=sys.stderr)
        print("    engine.working_repos.content_root (checked first), or", file=sys.stderr)
        print("    plugin.mirrors.agent-coordinator.source_path (the mirror entry's source checkout).", file=sys.stderr)
        print("  Or point --coordinator-root / $COORDINATOR_CLAUDE_ROOT at the actual working checkout", file=sys.stderr)
        print("  (an OSS source clone not registered under publish.mirrors.*.path, or a DoE-style", file=sys.stderr)
        print("  dev clone with the coordinator/ dev-clone markers -- see _looks_like_coordinator_claude_source).", file=sys.stderr)
        print(file=sys.stderr)
        print("  If this box is no longer a publisher: machine-local unset <key> for each publish.* key", file=sys.stderr)
        print("    (machine-local list shows them); machine-local retire-publisher where the installed one has it.", file=sys.stderr)
        print(file=sys.stderr)
        # Item 11 (2026-09-01 dogfood ledger): under `> log 2>&1` this
        # stderr block did not appear at all, only truncated stdout — the
        # redirected-to-a-file combination is fully buffered rather than
        # line-buffered, and sys.exit's normal interpreter teardown flush
        # was not enough to guarantee both streams land before the process
        # tears down. Force both explicitly on every hard-fail exit here.
        _exit_flushed(EXIT_HARD_DEP_MISSING)

    # functional_probe: a "coordinator-claude" root can be shaped two ways —
    # (a) the OSS mirror clone, which carries .claude-plugin/plugin.json at its
    #     root PLUS commands/ or hooks/ (plugin.json alone does not distinguish
    #     a real source clone from a publish mirror, which also ships
    #     plugin.json — the mirror-rejection check above is what actually
    #     closes that gap; this shape check is the positive-evidence floor for
    #     everything else), or (b) a DoE dev-clone (e.g. Coordinator-content-repo), where the
    #     coordinator plugin source lives under a coordinator/ subdir and the
    #     _DEV_CLONE_*_MARKERS constants mark it (NOT coordinator/CLAUDE.md,
    #     which DoE retired -- see the negative-spec on those constants).
    #     Both are valid, functioning coordinator-claude roots -- PASS if
    #     either shape matches. A single hardcoded probe path here previously
    #     false-WARNed on the dev-clone shape (F9).
    if _looks_like_coordinator_claude_source(coord_path):
        print(f"PASS [hard] coordinator-claude — present at {coord_path}")
        return

    print(f"ERROR [hard] coordinator-claude — not found at {coord_path} (exit {EXIT_HARD_DEP_MISSING})", file=sys.stderr)
    print("  coordinator-claude is a HARD dep (PM ruling 2026-08-03): agent-klabauter is not usable", file=sys.stderr)
    print("  without it to wire into.", file=sys.stderr)
    print(file=sys.stderr)
    # Defect class fix 2026-08-08 (state/debt-backlog/2026-08-08-a-decorated-
    # string-is-used-as-a-control-91d15e71174a.yaml): was a string comparison
    # against `coord_source` (first `==`, then `.startswith` after MAJOR-1),
    # either of which a future annotation to the display text could silently
    # break again. `coord_source.rung` is the undecorated identity — no
    # amount of decorating `.display` can change it.
    if coord_source.rung is CoordSourceRung.SIBLING_DIR_DEFAULT:
        print("  To install coordinator-claude:", file=sys.stderr)
        print(f"    git clone https://github.com/dbc-oduffy/agent-coordinator {coord_path}", file=sys.stderr)
    else:
        print(f"  coordinator-claude not found at {coord_path} (resolved from: {coord_source.display})", file=sys.stderr)
    print("  To proceed anyway, accept the risk explicitly (both flags together):", file=sys.stderr)
    print("    --skip-dep-check --accept-missing-deps-risk", file=sys.stderr)
    print(file=sys.stderr)
    # Item 11: see the matching flush comment above in this function.
    _exit_flushed(EXIT_HARD_DEP_MISSING)


def resolve_agent_klabauter_root(repo_root: Path, args: Args) -> tuple[Path, str]:
    """Resolve AGENT_KLABAUTER_ROOT and describe the source used: --agent-klabauter-live-root flag
    -> COORDINATOR_ENGINE_ROOT env -> AGENT_KLABAUTER_ROOT env (retired, advisory)
    -> repo-root auto-discovery. Review: code-reviewer — docstring drifted
    from the four-rung ladder the code already implements. This resolution feeds
    BOTH dependency provisioning (which pyproject.toml / sys.path tree to
    read) and registration/verification — Review: code-reviewer 2026-07-21
    Finding 7 (P2): --agent-klabauter-live-root previously redirected registration/
    verification but was silently ignored by dependency provisioning, which
    always derived from the script's own on-disk location."""
    if os.environ.get("AGENT_KLABAUTER_ROOT"):
        # Advisory only: the retired name answers nothing.
        _emit_agent_klabauter_root_retired("scripts.setup", os.environ["AGENT_KLABAUTER_ROOT"])
    if args.override_root:
        return args.override_root, "--replace-newer-engine"
    if args.agent_klabauter_root:
        flagged = Path(args.agent_klabauter_root)
        # A agent-klabauter tree carries no engine stamp; the flag never names one.
        if not _engine_root_module()._load_shim()._is_stamped_engine_root(flagged):
            print(
                f"ERROR: --agent-klabauter-live-root {flagged} is not a stamped engine; "
                "agent-klabauter is never an engine.\n"
                + _engine_root_module()._load_shim().unresolved_engine_message(),
                file=sys.stderr,
            )
            raise SystemExit(1)
        return flagged, "--agent-klabauter-live-root flag"
    # `coordinator_engine_root_with_class` ignores an unstamped
    # COORDINATOR_ENGINE_ROOT and falls to repos.agent_klabauter.
    engine, resolution = _engine_root_module().coordinator_engine_root_with_class()
    # invariant: a fresh box has no registry yet; the stamped clone running this setup is the engine.
    if engine is None and _engine_root_module()._load_shim()._is_stamped_engine_root(repo_root):
        return repo_root, "self-location (stamped)"
    if engine is None:
        print(
            _engine_root_module()._load_shim().unresolved_engine_message(),
            file=sys.stderr,
            end="",
        )
        raise SystemExit(1)
    return Path(engine), f"engine ladder ({resolution})"


def _check_durable_install_root(root: Path, args: Args) -> bool:
    """A dispatch override cannot select a new durable install target."""
    override = os.environ.get("COORDINATOR_ENGINE_ROOT")
    if args.agent_klabauter_root or not override or Path(override).resolve() != root.resolve():
        return True
    published = _engine_root_module().published_engine_mirror_path()
    if published and Path(published).resolve() == root.resolve():
        return True
    print(
        "ERROR: COORDINATOR_ENGINE_ROOT is process-local and cannot register a new engine "
        "or change the installed door or shared editable package. Unset it and re-run from the registered engine, "
        "or pass --agent-klabauter-live-root explicitly to select a durable engine.",
        file=sys.stderr,
    )
    return False


def _home_before_migration() -> Path:
    """The settings home that holds this box's state while `migrate_legacy_settings_home_step` has not run."""
    from coordinator_core._settings_home import LEGACY_SETTINGS_DIR_NAME, SETTINGS_DIR_NAME, settings_home

    home = settings_home()
    if home.name != SETTINGS_DIR_NAME:
        return home
    legacy = home.with_name(LEGACY_SETTINGS_DIR_NAME)
    if legacy.is_dir() and not legacy.is_symlink() and not (home.is_dir() and any(home.iterdir())):
        return legacy
    return home


def _check_not_older_than_installed(repo_root: Path, args: Args) -> bool:
    """False when this run would replace a newer installed engine unasked. Writes nothing.

    Under --replace-newer-engine, a refused clone that runs becomes `args.override_root`."""
    from coordinator_core.install import installed_source

    home = _home_before_migration()
    redirect = "MACHINE_LOCAL_REGISTRY_DIR" not in os.environ
    if redirect:
        os.environ["MACHINE_LOCAL_REGISTRY_DIR"] = str(home / "machine-local")
    try:
        root, _ = resolve_agent_klabauter_root(repo_root, args)
        published = _engine_root_module().published_engine_mirror_path()
    finally:
        if redirect:
            del os.environ["MACHINE_LOCAL_REGISTRY_DIR"]
    registered = Path(published) if published else None

    # --deps-only installs the resolved root alone; --agent-klabauter-live-root names the one root meant.
    clone = None if args.deps_only or args.agent_klabauter_root else repo_root
    why = installed_source.refusal([root, clone] if clone else [root], home, registered)
    if why is None:
        return True
    if not args.replace_newer_engine:
        print(f"ERROR (exit {EXIT_OLDER_ENGINE}): {why}", file=sys.stderr)
        return False
    of_clone = installed_source.refusal([clone], home, registered) if clone else None
    if of_clone:
        args.override_root = clone
        why = of_clone
    replaced = "\n".join(why.splitlines()[:3])
    print(f"WARN [engine-source] {installed_source.OVERRIDE}, going on although {replaced}", file=sys.stderr)
    return True


def _record_installed_source(root: Path) -> None:
    from coordinator_core._settings_home import settings_home
    from coordinator_core.install import installed_source

    try:
        installed_source.record(root, settings_home())
    except OSError as exc:
        print(f"[ADVISORY] the installed source commit is not on record: {exc}", file=sys.stderr)


def _engine_root_module():
    """`coordinator_core.engine_root`, looked up at call time."""
    import coordinator_core.engine_root as engine_root_mod

    return engine_root_mod


def _git_current_branch(tree: Path) -> str | None:
    """The tree's checked-out local branch name, or `None` on any failure
    (git absent, not a work tree, detached HEAD) — advisory-only caller
    (Finding 2, staff-eng C8 review): a `None` here means "say nothing",
    never a refusal."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(tree), "symbolic-ref", "--short", "-q", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            **_NO_CONSOLE,
        )
    except OSError:
        return None
    if proc is None or proc.returncode != 0 or not proc.stdout:
        return None
    branch = proc.stdout.strip()
    return branch or None


def _discover_klabauter_root(repo_root: Path, plugin_root: str | None) -> str | None:
    """Discover an existing klabauter checkout so a `agent-klabauter` install
    can auto-arm DR-132's published-mirror key (AC1) — NEVER guess one
    (AC2). Each candidate must exist on disk AND contain `coordinator_core/`
    — the same usability predicate `_resolve_published_engine` applies.
    Checked in this order, first hit wins:

      1. an existing `repos.agent_klabauter` registry value, PROVIDED it
         still passes the same validity check below (dir exists AND
         contains `coordinator_core/`) — the common case, and why seeding
         is idempotent (AC4): if this hits, the value written back is the
         value already registered, never a different one. A stale/invalid
         existing value does NOT hit here: "existing" in AC4 means a value
         that still resolves. Such a value falls through to steps 2/3 and
         is self-healed to a working path — deliberate (an unreachable
         pointer is not a value worth preserving), asserted by
         `test_discover_klabauter_root_rejects_candidate_without_
         coordinator_core` in scripts/test_setup.py — Review:
         code-reviewer 2026-08-12 (P2): AC4's wording and this docstring
         previously did not distinguish "any existing value" from "valid
         existing value".
      2. an existing `publish.mirrors.agent_klabauter.path` registry
         value — a real and likely signal (observed live 2026-08-12: this
         box had it set while the resolution key was absent).
      3. the conventional sibling layout beside the agent-klabauter checkout
         (`../agent-klabauter`).

    No hit -> None, and the caller writes nothing (AC2) — a agent-klabauter
    developer with no klabauter clone is a legitimate configuration.
    """
    from coordinator_core.install._shared import ml_get

    candidates = [
        ml_get("repos.agent_klabauter", plugin_root=plugin_root),
        ml_get("publish.mirrors.agent_klabauter.path", plugin_root=plugin_root),
        str(repo_root.parent / "agent-klabauter"),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        candidate_path = Path(candidate)
        if candidate_path.is_dir() and (candidate_path / "coordinator_core").is_dir():
            return str(candidate_path)
    return None


def _discover_agent_klabauter_checkout(repo_root: Path) -> str | None:
    """Find a real agent-klabauter checkout beside a klabauter install, or
    None. Candidates (first verified hit wins): the conventional sibling
    `../agent-klabauter`, then `engine_source_root()`. Each must pass
    `resolve_repo_identity == IDENTITY_AUTHORING` -- never a guess, and a
    klabauter mirror never qualifies."""
    candidates = [str(repo_root.parent / "agent-klabauter")]
    try:
        from coordinator_core.engine_root import engine_source_root

        candidates.append(engine_source_root())
    except Exception:
        pass
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_dir() and resolve_repo_identity(path) == IDENTITY_AUTHORING:
            return str(path)
    return None


#: The registry key `read_content_root()` reads first: the canonical
#: coordinator content-root anchor.
_CONTENT_ROOT_ANCHOR_KEY = "repos.content_root"


def _unset_content_root_registration(
    coord_path: Path, coord_source: CoordSourceResolution, plugin_root: Path | None
) -> dict[str, str]:
    """Persist the coordinator-claude root this run already resolved, as
    `repos.content_root`, when that key is currently unset.

    `_resolve_coordinator_claude_root` finds the clone and the dep check
    prints it, but otherwise the key is only written by coordinator-claude's
    own installer (`coordinator_core.install.maximalist`) or its SessionStart
    registrar hook. On a box where neither has run — an engine-first install,
    or a host that cannot restart Claude Code so no plugin hook ever fires —
    every baton/handoff op then dies in `resolve_operator_config` with a
    corrupt empty content root, blaming operator config for a value this
    installer was holding (docs/reference/linux-cloud-dogfood-friction.md F1).

    Returns `{key: value}` for `register_agent_klabauter_root` to append LAST to its
    ordered write loop, so the insertion-order contract for the identity keys
    is untouched; `{}` when nothing should be written.

    negative-spec:
      - Never overwrites an existing value, except a stale one: an explicit
        FLAG/ENV/evidenced root that is a DoE tree replaces a value that is not a DoE
        tree. An operator who pointed the key somewhere deliberate outranks a
        resolution ladder that may have bottomed out at a sibling-dir guess.
        An unreadable registry counts as set — this never writes on a value it
        could not see.
      - Never writes `engine.working_repos.*`: that namespace is DoE's own
        identity assertion, which agent-klabauter only reads.
      - Never writes a CONTENT_ROOT-rung candidate: that rung already resolved
        from a recorded value, and may return the DERIVED plugin root
        (`<clone>/coordinator` on a dev clone), not the clone root the anchor
        names.
      - Never writes a publish mirror, or a path that is not a
        coordinator-claude root in either shape (`plugin_root is None`)."""
    if coord_source.rung is CoordSourceRung.CONTENT_ROOT:
        return {}
    if coord_source.is_publish_mirror_rejected or coord_source.is_unresolved:
        return {}
    if plugin_root is None or not coord_path.is_dir():
        return {}
    try:
        from coordinator_core.machine_resolver import registry_get

        existing = registry_get(_CONTENT_ROOT_ANCHOR_KEY)
    except Exception as exc:
        print(
            f"[ADVISORY] could not read {_CONTENT_ROOT_ANCHOR_KEY} ({exc}); "
            "leaving it unregistered.",
            file=sys.stderr,
        )
        return {}
    # The installer's alias can be outside a restricted worker's readable roots.
    # Store the physical directory while preserving any distinct operator selection.
    try:
        physical_root = coord_path.resolve(strict=True)
    except OSError:
        return {}
    if (existing or "").strip():
        if (coord_source.rung is CoordSourceRung.FLAG
                and Path(existing.strip()) == coord_path and coord_path != physical_root):
            return {_CONTENT_ROOT_ANCHOR_KEY: str(physical_root)}
        # Only a root evidenced or explicitly named as a DoE tree repairs a value that is not one.
        stale = (
            coord_source.rung
            in (CoordSourceRung.FLAG, CoordSourceRung.ENV, CoordSourceRung.REGISTRY_CONTENT_SOURCE)
            and _is_doe_tree(coord_path)
            and not _is_doe_tree(Path(existing.strip()))
        )
        return {_CONTENT_ROOT_ANCHOR_KEY: str(physical_root)} if stale else {}
    return {_CONTENT_ROOT_ANCHOR_KEY: str(physical_root)}


def register_agent_klabauter_root(
    agent_klabauter_root_resolved: Path, agent_klabauter_root_source: str, repo_root: Path, args: Args
) -> Path:
    """AUTHORITATIVE idempotent registration, branched on WHICH repo this
    script is installing (`resolve_repo_identity` — this file is both
    agent-klabauter's and agent-klabauter's standalone installer, see module
    docstring):

      - agent-klabauter: machine-local set repos.agent_klabauter AND
        machine-local set engine.working_repos.agent_klabauter, the second as
        the `${repos.agent_klabauter}` key reference (the registry refuses an
        absolute path under that key's root).
        ALSO auto-arms DR-132's two-tier gate: when a klabauter checkout is
        discoverable (`_discover_klabauter_root`; never guessed), a THIRD
        write seeds machine-local set repos.agent_klabauter to the
        discovered path (AC1). No discoverable checkout -> that key is left
        untouched, not an error (AC2). PM ruling 2026-08-12: a agent-klabauter
        developer's machine is auto-armed for the dual-boot; a klabauter
        install user must never encounter the concept (see the branch
        below). C8: when the klabauter checkout is discovered, a FURTHER
        write lands in the same pass — `engine.target = "candidate"` (PM
        ruling 2026-08-16: a agent-klabauter developer's box defaults to the nightly
        channel). `publish.mirrors.agent_klabauter.track_ref =
        "origin/candidate"` (the fact that actually selects which channel
        the mirror tracks — `engine.target` alone is inert on DoE's
        resolver, see C8's plan chunk) is declared ONLY when the discovered
        checkout is ALSO this box's already-registered publish mirror
        (`publish.mirrors.agent_klabauter.path`, `same_path`-equal) —
        the installer never inspects or moves a git tree it merely
        discovered, so it never declares a track_ref it cannot vouch for
        (staff-eng C8 review, Finding 2). When the write lands and the
        mirror's actual checked-out branch disagrees, an advisory line
        names the exact runnable reconciliation
        (`klabauter-channel.py --set candidate`) — never a failure, never a
        move performed here. A agent-klabauter box with no discoverable klabauter
        checkout, or one that is not this box's registered mirror,
        acquires no track_ref.
      - agent-klabauter: machine-local set repos.agent_klabauter AND
        `engine.target` — `candidate` on a makers' box (the agent-klabauter or DoE
        source tree present, `_authoring_tree_on_box`), `main` otherwise
        (PM ruling 2026-09-23, superseding 2026-08-16's unconditional
        `main`). `track_ref` and `engine.working_repos.agent_klabauter` are
        never written; a consumer never publishes, so `track_ref` stays
        publish-side only. `repos.agent_klabauter` is written only for a
        verified agent-klabauter checkout beside the clone (`_discover_agent_klabauter_checkout`).
        The installer never moves the checkout: when its branch disagrees
        with the declared channel, an advisory names the `git switch`.
        Per the agreed cross-repo contract
        (cross-repo/inbox/2026-08-05-coordinator-content-repo-em-klabauter-location-
        belongs-in-the-registry-not-a-pointer-file.md), the registry
        carries the published engine's location and an absent key makes a
        consumer fall open to the live-tree rung — writing a agent_klabauter
        key from a klabauter clone would classify the *published* engine as
        a *working repo*, inverting that model.
      - neither identity resolvable: fail loud (exit 95,
        EXIT_REPO_IDENTITY_UNRESOLVED) — a wrong guess here poisons the
        working-repo discriminant, which is worse than not registering.

    `agent_klabauter_root_resolved`/`agent_klabauter_root_source` come from `resolve_agent_klabauter_root`
    (flag -> env -> repo-root ladder), resolved once in `main` and shared with
    dependency provisioning. `repo_root` (the script's own on-disk location)
    is used for the coordinator-claude sibling-dir default probe AND as the
    identity-resolution root — a `--agent-klabauter-live-root` override may point somewhere
    with no sibling layout (or AGENTS.md/manifest) at all, but the actual
    on-disk checkout running this script still does.

    `coord_path`/`plugin_root` below are resolved ONCE, before the identity
    branch, and shared by both `_discover_klabauter_root` (its registry
    reads) and the later `resolve_machine_local_cli` call — not independent
    resolutions, even though unused on the `agent-klabauter` branch until
    that later call (no observable effect there — Review: code-reviewer
    2026-08-12 nit; confirmed by
    `test_register_agent_klabauter_root_klabauter_identity_never_calls_discover`).

    Guard (both identities): if machine-local is absent (coordinator-claude
    hard-dep not installed), fail loud (exit 90) UNLESS the --skip-dep-check +
    --accept-missing-deps-risk override pair was supplied — in which case
    `check_coordinator_claude_dep` was never called (see `main`) and this is
    the operator's already-accepted risk surfacing again downstream, so
    degrade gracefully instead (advisory, exit success; no key is
    registered). Fail loud ONLY when machine-local IS present but
    registration fails, or when the override pair is absent — that contract
    covers every key for the resolved identity identically: neither
    `engine.working_repos.agent_klabauter` nor the auto-armed
    `repos.agent_klabauter` is a separate registration with its own
    fallback path.

    NOT atomic (staff-eng C8 review, Finding 5): the writes are a
    sequential per-key `machine-local set` subprocess loop that exits(1) on
    the first failure — ordered fail-loud with a safe partial state, not an
    all-or-nothing transaction. `key_values`' insertion order is chosen so
    a partial failure always leaves the safer residue: `engine.target` (and
    `track_ref`, when declared) are written BEFORE `repos.agent_klabauter`
    on both identity branches, so a mid-loop failure leaves target-without-
    mirror (inert) rather than mirror-without-target (a false positive on
    the DR-132 gate). The probe added alongside this chunk
    (`bin/agent-klabauter-doctor-probe.py`) is the backstop for that residue, not a
    substitute for the ordering. `repos.content_root`, when
    `_unset_content_root_registration` yields it, is appended after every
    identity key, so it never moves where a partial failure lands.

    `engine.working_repos.*` is DoE's key-namespace (schema authored on their
    plane, `machine-local-registry.md` §324); our half is this install-time
    write of our own key, nothing else. See
    state/memo-outbox/sent/working-repos-adopted-count-confirmed-12-not-13.md
    for why `repos.agent_klabauter` alone is not the working-repo signal.
    """
    # Resolved via the
    # canonical, Windows-hardened `resolve_machine_local_cli` (which knows to
    # prefer the engine's own `_machine_local.py`, and to avoid the
    # extension-less `bin/machine-local` shim on Windows, WinError 193)
    # instead of a naive `shutil.which` + bare subprocess.
    from coordinator_core.install._shared import resolve_machine_local_cli

    coord_path, coord_source = _resolve_coordinator_claude_root(repo_root, args)
    plugin_root = _resolve_plugin_root_for_machine_local(coord_path)
    plugin_root_str = str(plugin_root) if plugin_root else None

    # Deferred advisory callables (Findings 2 + 13, staff-eng C8 review):
    # each spawns `git` to compare a tree's actual ref against what is
    # about to be declared. Deliberately NOT invoked until AFTER the
    # machine-local-present check below -- the degrade path (machine-local
    # absent, --skip-dep-check --accept-missing-deps-risk) must spawn
    # NOTHING (existing contract, scripts/test_setup.py), and an advisory
    # about a key that was never actually written would be noise anyway.
    pending_advisories: list = []

    # Bound unconditionally ahead of the identity chain, not just in the arm
    # that computes it. NEGATIVE SPEC: never move this into a branch. The
    # published agent-klabauter mirror rewrites the private identity token
    # to the public one (percolate-store.yaml, `agent-klabauter-scripts`),
    # which COLLAPSES the two arms below onto one literal: the first arm
    # then wins, the second never runs, and the read at the tail of this
    # function (`provision_stamped_engine`) raises UnboundLocalError on the
    # mirror while passing here. That crash took out the whole DoE install
    # leg once already (cross-repo/inbox/2026-08-26-coordinator-content-repo-em-engine-
    # setup-unboundlocal.md); the short-circuit in this file's own copy is
    # what hid it. Pin: coordinator_core/percolate/tests/
    # test_published_setup_identity_dispatch.py.
    #
    # Say it plainly for whoever debugs a published install: the whole
    # `elif` arm below is DEAD in every agent-klabauter payload -- its
    # klabauter-root discovery, its `engine.target: "candidate"`, and its
    # publish-mirror track_ref advisory never fire there. That is correct,
    # not a degradation: a published klabauter tree can never identify as
    # agent-klabauter, so the arm has no legitimate case to serve on the
    # mirror. Do not go looking for why discovery "isn't working" in a DoE
    # install; the first arm is the one that runs, and it is the right one.
    discovered_klabauter: str | None = None
    identity = resolve_repo_identity(repo_root)
    if identity == IDENTITY_MIRROR:
        # "installing
        # klabauter targets main" rests on an
        # UNSTATED assumption -- that a fresh clone is checked out on the
        # remote default (`main`). Nothing here inspects the clone's
        # actual ref or writes a track_ref (correctly -- a consumer never
        # publishes), so an install from an existing checkout on a feature
        # branch would silently declare `main` while the box runs
        # something else. Made visible, not fixed: print the clone's
        # actual checked-out ref so the assumption is a line an operator
        # can see, not a silent guess.
        authoring_tree = _authoring_tree_on_box(coord_path)
        channel = "candidate" if authoring_tree else "main"
        print(
            f"engine channel: {channel} ("
            + (f"makers' box: {authoring_tree}" if authoring_tree else "no agent-klabauter or DoE source tree on this box")
            + ")"
        )
        key_values = {
            "engine.target": channel,
            "repos.agent_klabauter": str(agent_klabauter_root_resolved),
        }
        # A makers' box that installs from the klabauter clone still has a
        # real agent-klabauter checkout; register THAT path (never the klabauter
        # clone's) so repos.agent_klabauter is not left to a hand-set.
        # Absent a verified checkout nothing is written (pure consumer).
        agent_klabauter_checkout = _discover_agent_klabauter_checkout(repo_root)
        if agent_klabauter_checkout:
            key_values["repos.agent_klabauter"] = agent_klabauter_checkout

        def _klabauter_identity_advisory() -> None:
            actual_branch = _git_current_branch(agent_klabauter_root_resolved)
            if actual_branch is not None and actual_branch != channel:
                print()
                print(
                    f"[ADVISORY] engine.target declares {channel!r}, but this klabauter "
                    f"checkout is on {actual_branch!r}. Switch it with:"
                )
                print(f"    git -C {agent_klabauter_root_resolved} switch {channel}")

        pending_advisories.append(_klabauter_identity_advisory)
    elif identity == IDENTITY_AUTHORING:
        # The authoring checkout, never the engine root: agent-klabauter is never an engine, so
        # agent_klabauter_root_resolved is the klabauter clone here, and the publisher CLIs
        # (percolate-round, coordinator-publish) resolve via this key and live only here.
        authoring_checkout = str(repo_root.resolve())
        key_values = {
            "repos.agent_klabauter": authoring_checkout,
            "engine.working_repos.agent_klabauter": ENGINE_WORKING_REPO_REFERENCE,
        }
        discovered_klabauter = _discover_klabauter_root(repo_root, plugin_root_str)
        if discovered_klabauter:
            key_values["engine.target"] = "candidate"
            # One-clone topology (docs/reference/klabauter-release-channels.md): the
            # discovered clone IS this box's publish mirror. An unset mirror path is
            # registered; a path registered to a different tree is left alone (advisory),
            # so no track_ref/owner is declared for a mirror this run does not own.
            # Never move the tree here -- moving a discovered git checkout the
            # installer merely found is a publish-plane action this installer does not own.
            from coordinator_core.machine_resolver import registry_get
            from coordinator_core.win_portability import same_path

            mirror_path = registry_get("publish.mirrors.agent_klabauter.path")
            if mirror_path and not same_path(discovered_klabauter, mirror_path):

                def _mirror_differs_advisory(
                    discovered_klabauter=discovered_klabauter, mirror_path=mirror_path
                ) -> None:
                    print()
                    print(
                        f"[ADVISORY] publish.mirrors.agent_klabauter.path is {mirror_path}, "
                        f"not the discovered clone {discovered_klabauter}; left unchanged. "
                        "To publish from the discovered clone: "
                        f"machine-local set publish.mirrors.agent_klabauter.path {discovered_klabauter}"
                    )

                pending_advisories.append(_mirror_differs_advisory)
            else:
                key_values["publish.mirrors.agent_klabauter.track_ref"] = "origin/candidate"
                if not mirror_path:
                    key_values["publish.mirrors.agent_klabauter.path"] = discovered_klabauter
                if not registry_get("publish.mirrors.agent_klabauter.owner"):
                    key_values["publish.mirrors.agent_klabauter.owner"] = "agent-klabauter-em"
            key_values["repos.agent_klabauter"] = discovered_klabauter
            if "publish.mirrors.agent_klabauter.track_ref" not in key_values:

                def _engine_target_advisory(discovered_klabauter=discovered_klabauter) -> None:
                    current_branch = _git_current_branch(Path(discovered_klabauter))
                    if current_branch is not None and current_branch != "candidate":
                        print()
                        print(
                            "[ADVISORY] engine.target declares 'candidate', but "
                            f"{discovered_klabauter} is checked out on {current_branch!r}. Reconcile with:"
                        )
                        print("    python coordinator/bin/klabauter-channel.py --set candidate")

                pending_advisories.append(_engine_target_advisory)
            if "publish.mirrors.agent_klabauter.track_ref" in key_values:

                def _track_ref_advisory(discovered_klabauter=discovered_klabauter) -> None:
                    current_branch = _git_current_branch(Path(discovered_klabauter))
                    if current_branch is not None and current_branch != "candidate":
                        print()
                        print(
                            "[ADVISORY] publish.mirrors.agent_klabauter.track_ref now "
                            f"declares 'origin/candidate', but {discovered_klabauter} is "
                            f"checked out on {current_branch!r}. Reconcile with:"
                        )
                        print("    python coordinator/bin/klabauter-channel.py --set candidate")

                pending_advisories.append(_track_ref_advisory)
    else:
        print(file=sys.stderr)
        print(
            f"ERROR [hard] cannot determine repo identity at {repo_root} "
            f"(exit {EXIT_REPO_IDENTITY_UNRESOLVED}).",
            file=sys.stderr,
        )
        print(
            "  This script installs BOTH agent-klabauter and agent-klabauter, and each",
            file=sys.stderr,
        )
        print(
            "  needs a different machine-local registration — neither identity's",
            file=sys.stderr,
        )
        print(
            "  positive marker (repo_root/AGENTS.md for agent-klabauter, "
            "docs/install/agent-install-manifest.json's repo_id for agent-klabauter) was found.",
            file=sys.stderr,
        )
        print("  Guessing here would write a wrong key into the working-repo discriminant, so", file=sys.stderr)
        print("  this is not overridable via --skip-dep-check/--accept-missing-deps-risk.", file=sys.stderr)
        print(f"  Checked: {repo_root}", file=sys.stderr)
        _exit_flushed(EXIT_REPO_IDENTITY_UNRESOLVED)

    key_values.update(_unset_content_root_registration(coord_path, coord_source, plugin_root))

    keys = tuple(key_values)
    keys_desc = " + ".join(keys)
    print()
    print(f"--- Registration ({identity}): {keys_desc} ---")
    print(f"AGENT_KLABAUTER_ROOT source: {agent_klabauter_root_source}")
    print(f"AGENT_KLABAUTER_ROOT resolved: {agent_klabauter_root_resolved}")

    machine_local_argv = resolve_machine_local_cli(plugin_root_str)
    if machine_local_argv is None:
        override_pair = args.skip_dep_check and args.accept_risk
        if not override_pair:
            print(file=sys.stderr)
            print(f"ERROR [hard] machine-local not found — coordinator-claude absent (exit {EXIT_HARD_DEP_MISSING}).", file=sys.stderr)
            print(f"  coordinator-claude is a HARD dep (PM ruling 2026-08-03): {keys_desc}", file=sys.stderr)
            print("  cannot be registered without it.", file=sys.stderr)
            print("  To proceed anyway, accept the risk explicitly (both flags together):", file=sys.stderr)
            print("    --skip-dep-check --accept-missing-deps-risk", file=sys.stderr)
            _exit_flushed(EXIT_HARD_DEP_MISSING)
        print()
        print("[ADVISORY] machine-local not found — coordinator-claude absent.")
        print(f"  {keys_desc} registration skipped (--skip-dep-check --accept-missing-deps-risk accepted).")
        print("  When coordinator-claude is installed, register with:")
        for key in keys:
            print(f"    machine-local set {key} {key_values[key]}")
        return agent_klabauter_root_resolved

    # machine-local IS present -> coordinator-claude is installed; the DoE command
    # veneers resolve AGENT_KLABAUTER_ROOT through this key to locate coordinator_core. Fail
    # loud so a missing key surfaces at install time rather than breaking the
    # veneers later. Every key in `keys` sits inside the same guard — a failure
    # to write any one of them is a registration failure under this contract.
    for key in keys:
        value = key_values[key]
        proc = machine_local_spawn.run_bounded(machine_local_argv + ["set", key, value])
        if proc is None:
            print(file=sys.stderr)
            print(f"ERROR: 'machine-local set {key}' failed to launch or outlived its ceiling.", file=sys.stderr)
            print(f"  Tried to register: {value}", file=sys.stderr)
            print(f"  Remediation: run manually: machine-local set {key} {value}", file=sys.stderr)
            _exit_flushed(1)
        if proc.returncode != 0:
            print(file=sys.stderr)
            print(f"ERROR: 'machine-local set {key}' failed.", file=sys.stderr)
            _print_child_detail(proc)
            print(f"  Tried to register: {value}", file=sys.stderr)
            print(f"  Remediation: run manually: machine-local set {key} {value}", file=sys.stderr)
            _exit_flushed(1)
        print(f"PASS [registration] {key} = {value}")
        _note_change("registry", f"machine-local set {key} = {value}")
    if "repos.agent_klabauter" in key_values:
        write_klabauter_root_pointer(key_values["repos.agent_klabauter"])
    for advisory in pending_advisories:
        advisory()

    # docs/plans/2026-08-19-an-engine-root-is-a-stamped-build.md C1 —
    # PREREQUISITE FOR that plan's C4 (fail-closed on an unstamped engine
    # root): a fresh box with no discoverable klabauter checkout has no
    # mirror and no way to get one once C4 lands. This is the AUTHORITATIVE
    # call site (this script, not first_run.py's best-effort re-run path —
    # see `provision_stamped_engine`'s own docstring) because this is where
    # `agent_klabauter_root_resolved` is reliably known. Best-effort/advisory only:
    # a failure here prints a WARNING and does not fail the install (Hard
    # constraint 1/2 — no new escape hatch, deliberate invocation stays
    # working; this is neither).
    if identity == IDENTITY_AUTHORING and not discovered_klabauter:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core.install.first_run import provision_stamped_engine

        provision_stamped_engine(agent_klabauter_root_resolved)

    return agent_klabauter_root_resolved


def write_klabauter_root_pointer(root: str, machine_local: Path | None = None) -> Path | None:
    """Write `<settings-home>/machine-local/.agent-klabauter-root` naming the engine just registered.

    DoE resolvers read this pointer before any registry rung; without it they fall to the agent-klabauter
    clone and import the engine from there. Written in the pass that sets `repos.agent_klabauter`
    so the two channels cannot start out apart; a stale pointer is replaced. ADVISORY: a failure
    prints WARN and returns None.
    """
    try:
        if machine_local is None:
            from coordinator_core._settings_home import machine_local_dir

            machine_local = machine_local_dir()
        pointer = Path(machine_local) / ".agent-klabauter-root"
        line = f"{root}\n"
        try:
            if pointer.read_text(encoding="utf-8") == line:
                return pointer
        except OSError:
            pass
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(line, encoding="utf-8", newline="\n")
    except Exception as exc:  # advisory: the registry key is already written
        print(f"WARN [registration] .agent-klabauter-root pointer not written ({type(exc).__name__}: {exc})")
        return None
    print(f"PASS [registration] .agent-klabauter-root = {root}")
    _note_change("registry", f".agent-klabauter-root pointer = {root}")
    return pointer


def seed_heavy_admission_defaults() -> None:
    """Seed the machine-local heavy_admission.* keys from host RAM; never overwrites, never fatal.

    Runs under --register-only too: it writes the machine-local registry, not the repo.
    """
    try:
        from coordinator_core.bash_guards._heavy_admission_seed import setup_report

        note = setup_report()
    except Exception as exc:
        note = f"[ADVISORY] heavy_admission seed unavailable ({type(exc).__name__})"
    if note:
        print(note, file=sys.stderr if note.startswith("[ADVISORY]") else sys.stdout)


GEM_CROSS_REPO_COMMIT_KEY = "coordinator.feature.gem_cross_repo_commit"


def seed_gem_cross_repo_commit_default(*, get=None, put=None) -> None:
    """Write coordinator.feature.gem_cross_repo_commit = "on" when absent; never overwrites, never fatal.

    The reader treats an unset key as on, but an explicit "on" makes `machine-local get` show the
    shipped state; set-if-absent keeps a box's "off" across re-runs. Runs under --register-only too:
    it writes the machine-local registry, not the repo.
    """
    try:
        if get is None or put is None:
            from coordinator_core import machine_resolver

            get = get or machine_resolver.merged_flat_registry
            put = put or machine_resolver.registry_set
        existing = get()
        if GEM_CROSS_REPO_COMMIT_KEY in existing:
            print(f"[SKIP] {GEM_CROSS_REPO_COMMIT_KEY} already set ({existing[GEM_CROSS_REPO_COMMIT_KEY]})")
            return
        put(GEM_CROSS_REPO_COMMIT_KEY, "on")
    except Exception as exc:
        print(f"[ADVISORY] {GEM_CROSS_REPO_COMMIT_KEY} seed skipped ({exc}); re-run scripts/setup.py.", file=sys.stderr)
        return
    print(f"[OK] {GEM_CROSS_REPO_COMMIT_KEY} = on (default; set off to block Group EM cross-repo commits)")


def write_rag_state_dir_pointer(rag_root: Path, settings_home_path: Path) -> Path:
    """Write `<settings-home>/rag-state-dir`, the one-line pointer the door and `_rag_serving` read
    to find the rag verdict directory: `%LOCALAPPDATA%/<name>/state` on Windows, `~/.<name>/state`
    elsewhere. `<name>` is the rag checkout's directory name, else the legacy name when only that
    state directory exists, so a renamed checkout still points at the directory the server writes."""
    local = os.environ.get("LOCALAPPDATA", "")

    def state_for(name: str) -> Path:
        return Path(local) / name / "state" if local else Path.home() / f".{name}" / "state"

    state = state_for(rag_root.name)
    legacy = state_for("project-rag")
    if not state.is_dir() and legacy.is_dir():
        state = legacy
    pointer = settings_home_path / "rag-state-dir"
    settings_home_path.mkdir(parents=True, exist_ok=True)
    pointer.write_text(str(state) + "\n", encoding="utf-8")
    return pointer


def ensure_rag_state_dir_pointer() -> None:
    """Install step, every run: write `<settings-home>/rag-state-dir` when it is missing and example-retrieval-repo is
    detected; print an [ADVISORY] naming it missing when it stays so. An existing non-empty pointer, or
    `COORDINATOR_RAG_STATE_DIR`, is left alone. The pointer lives in the settings home, so
    `COORDINATOR_DISABLE_MACHINE_MUTATION` (machine state outside it) does not gate this step."""
    try:
        from coordinator_core._settings_home import settings_home
        from coordinator_core.install import rag_fleet_registration as reg

        home = settings_home()
        pointer = home / "rag-state-dir"
        if os.environ.get("COORDINATOR_RAG_STATE_DIR", "").strip():
            return
        if pointer.is_file() and pointer.read_text(encoding="utf-8").strip():
            return
        rag = reg.detect_example_retrieval_repo()
        if rag is None:
            print(
                f"[ADVISORY] rag-state-dir missing ({pointer}): example-retrieval-repo not detected, so the door's "
                "rag nudge reads nothing; set repos.project_rag and re-run scripts/setup.py, "
                "or export COORDINATOR_RAG_STATE_DIR.",
                file=sys.stderr,
            )
            return
        written = write_rag_state_dir_pointer(rag.root, home)
    except (ImportError, OSError, RuntimeError) as exc:
        print(f"[ADVISORY] rag-state-dir pointer skipped ({exc}); re-run scripts/setup.py.", file=sys.stderr)
        return
    print(f"[OK] rag-state-dir pointer written: {written}")


def register_fleet_with_example_retrieval_repo(repo_root: Path) -> None:
    """Hand every fleet repo to example-retrieval-repo through one detached worker; silent when example-retrieval-repo is absent.

    Writes the registration plan under the settings-home `rag-fleet-registration/` dir and prints one
    status line. A spawn failure is an ADVISORY on stderr, never an install failure."""
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [example-retrieval-repo] fleet registration: COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return
    try:
        from coordinator_core._settings_home import settings_home
        from coordinator_core.install import rag_fleet_registration as reg
        from coordinator_core.ops.ceremony import detached_spawn

        rag = reg.detect_example_retrieval_repo()
        if os.environ.get("COORDINATOR_CODEX_CLOUD_SETUP") == "1":
            from coordinator_core.machine_resolver import registry_get

            target = registry_get("repos.agent_klabauter")
            reason = None
            if not target or not (Path(target).expanduser() / ".git").exists():
                reason = "agent-klabauter checkout unavailable during Setup"
            elif rag is None:
                reason = "example-retrieval-repo installation unavailable during Setup"
            if reason:
                print(f"example-retrieval-repo: agent-klabauter registration and index readiness deferred to Codex Start ({reason})")
                return
        if rag is None:
            return
        plan = reg.registration_plan(rag)
        work_dir = settings_home() / "rag-fleet-registration"
        work_dir.mkdir(parents=True, exist_ok=True)
        live_pid = reg.live_runner(work_dir)
        if live_pid is not None:
            print(
                f"example-retrieval-repo: fleet registration already running (pid {live_pid}); joined; "
                f"status: {work_dir / 'status.json'}"
            )
            return
        plan["status_path"] = str(work_dir / "status.json")
        plan["log_path"] = str(work_dir / "worker.log")
        plan_path = work_dir / "plan.json"
        plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        script = Path(__file__).resolve().parent / "rag_fleet_register.py"
        started = detached_spawn.spawn_detached(str(repo_root), str(script), [str(plan_path)])
    except (ImportError, OSError, RuntimeError) as exc:
        print(f"[ADVISORY] example-retrieval-repo fleet registration skipped ({exc}).", file=sys.stderr)
        return
    if not started:
        print(
            f"[ADVISORY] example-retrieval-repo fleet registration worker did not start; run: {sys.executable} {script} {plan_path}",
            file=sys.stderr,
        )
        return
    print(f"example-retrieval-repo: fleet registration running in the background; status: {plan['status_path']}")


def offer_warm_opt_in(repo_root: Path, args: Args) -> None:
    """Install-time warm-engine opt-in, written to `engine.warm.enabled` in
    the machine-local TOML registry — the same registry `register_agent_klabauter_root`
    writes `engine.working_repos.*`/`repos.*` into, under a namespace
    `coordinator_core.warm.settings.is_warm_enabled` (this chunk's other
    file) resolves at read time.

    DEFAULT ON (PM ruling 2026-08-15, overriding this chunk's first draft,
    which had it off). `--i-am-agent` and every other non-interactive path
    through this installer take the ON branch WITHOUT prompting — the same
    `args.agent_mode` signal `run_health_probe`
    already gates their own prompts on — because a non-interactive install
    must never block on a question. An interactive run prompts, framed in
    the operator's terms (heavy agentic engineering vs. occasional use),
    never in milliseconds, and defaults to ON on bare Enter/EOF.

    Do not re-derive an off default from a safety argument: the safety is
    carried by three things that already exist elsewhere in this plan, not
    by this prompt's default. Nothing starts on device boot (SessionStart-
    triggered), an idle server self-terminates after 15 minutes
    (`coordinator_core.warm.idle`), and `COORDINATOR_WARM=0` always wins
    over this registry key at read time (`is_warm_enabled`'s own
    precedence). Those three are the safety argument.

    Registry write is best-effort, mirroring `register_agent_klabauter_root`'s
    graceful-degrade shape: machine-local absent means coordinator-claude
    is not installed, which is `check_coordinator_claude_dep`'s failure to
    surface, not this optional feature's — an advisory is printed and the
    install proceeds. `is_warm_enabled` already defaults to off with no
    registry key present, so a skipped write here fails safe."""
    from coordinator_core.install._shared import resolve_machine_local_cli

    coord_path, _ = _resolve_coordinator_claude_root(repo_root, args)
    plugin_root = _resolve_plugin_root_for_machine_local(coord_path)
    plugin_root_str = str(plugin_root) if plugin_root else None

    if args.warm:
        want_warm = args.warm == "on"
    elif args.agent_mode:
        want_warm = True
    else:
        print()
        print("--- Warm engine ---")
        print("A warm engine keeps a resident process ready between agent sessions so tool")
        print("calls don't each pay a fresh startup. Recommended ON for a machine doing heavy")
        print("agentic engineering (many concurrent sessions); OFF for occasional use. Nothing")
        print("starts until a session begins, and an idle server shuts itself down after 15")
        print("minutes with no invocation.")
        try:
            answer = input("  Run a warm engine on this machine? [Y/n]: ")
        except (EOFError, RuntimeError):
            # See _maybe_uninstall_homebrew_python's twin handler: a closed
            # stdin raises RuntimeError, not EOFError.
            answer = ""
        want_warm = answer.strip().lower() not in ("n", "no")

    machine_local_argv = resolve_machine_local_cli(plugin_root_str)
    if machine_local_argv is None:
        print()
        print("[ADVISORY] machine-local not found — coordinator-claude absent.")
        print(f"  engine.warm.enabled registration skipped (recommended: {str(want_warm).lower()}).")
        print("  When coordinator-claude is installed, register with:")
        print(f"    machine-local set engine.warm.enabled {str(want_warm).lower()}")
        return

    from coordinator_core.install.install_root_scope import (
        redirected_install_reason,
        unregistered_clone_reason,
    )

    value = "true" if want_warm else "false"
    # The registry is machine-global: a redirected (sandbox) install must neither
    # write the key nor start a server.
    redirect = redirected_install_reason()
    if redirect is not None:
        print(f"[ADVISORY] engine.warm.enabled registration skipped: {redirect}")
        if want_warm:
            print(
                f"[ADVISORY] warm engine not started: {redirect}; "
                "a redirected install never starts a resident server"
            )
        return
    proc = machine_local_spawn.run_bounded(machine_local_argv + ["set", "engine.warm.enabled", value])
    if proc is None:
        print("[ADVISORY] 'machine-local set engine.warm.enabled' failed to launch or outlived its ceiling.", file=sys.stderr)
        print(f"  Remediation: run manually: machine-local set engine.warm.enabled {value}", file=sys.stderr)
        return
    if proc.returncode != 0:
        print(f"[ADVISORY] 'machine-local set engine.warm.enabled' failed.", file=sys.stderr)
        print(f"  Remediation: run manually: machine-local set engine.warm.enabled {value}", file=sys.stderr)
        return
    print(f"PASS [registration] engine.warm.enabled = {value}")
    _note_change("warm-engine", f"machine-local set engine.warm.enabled = {value}")

    if want_warm:
        if (unregistered := unregistered_clone_reason(repo_root)) is not None:
            print(
                f"[ADVISORY] warm engine not started: {unregistered}; "
                "only the registered clone starts a resident server"
            )
        else:
            start_warm_engine(repo_root)


def _verification_child_program() -> str:
    """The source of the child process C2's verification leg runs under
    C1's resolved published root's own `PYTHONPATH` (see `start_warm_engine`).

    WHY A CHILD PROCESS AT ALL (eng-director F1, PROBE-CONFIRMED): the
    installer's OWN interpreter has already imported `coordinator_core` from
    the unstamped live checkout by the time this function runs (this module
    itself is `<agent-klabauter checkout>/scripts/setup.py`), so
    `warm.client.engine_token()` in THIS process always resolves
    `"unversioned"` / `_live_tree_cold` regardless of which root the server
    was spawned against — the verification poll would deterministically
    time out no matter which root the server was spawned with. Running the
    poll in a fresh child process whose `PYTHONPATH` is C1's resolved root
    (via `_child_env`, the same construction `spawn_detached` already uses
    for the server itself) makes THAT process's own `coordinator_core`
    import resolve the published root, so its `engine_token()` computes the
    matching token the server (spawned against the same root) also computed.

    The printed line is machine-readable JSON on the LAST line of stdout —
    `{"served": bool, "coordinator_core_file": str | None}` — so
    `start_warm_engine` can discharge AC3 with a positive assertion (the
    resolved `coordinator_core.__file__` this child itself imported, under
    the SAME PYTHONPATH the server was spawned with) rather than an absent
    error message (`state/lessons/2026-08-18-a-green-success-line-naming-
    an-artifact`) — a served ping alone answers identically whether the
    server booted from the published root or (were the mechanism broken)
    fell through to some other tree entirely.
    """
    return (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "deadline = time.monotonic() + 15.0\n"
        "served = None\n"
        "while time.monotonic() < deadline:\n"
        "    try:\n"
        "        from coordinator_core.warm.client import try_warm_dispatch\n"
        "    except Exception as exc:\n"
        "        print(json.dumps({'served': False, 'coordinator_core_file': None, "
        "'error': repr(exc)}))\n"
        "        sys.exit(0)\n"
        "    served = try_warm_dispatch({'jsonrpc': '2.0', 'id': 1, 'method': 'ping', "
        "'params': {}})\n"
        "    if served is not None:\n"
        "        break\n"
        "    time.sleep(0.25)\n"
        "if served is None:\n"
        "    print(json.dumps({'served': False, 'coordinator_core_file': None}))\n"
        "    sys.exit(0)\n"
        "import coordinator_core\n"
        "resolved_file = str(Path(coordinator_core.__file__).resolve())\n"
        "print(json.dumps({'served': True, 'coordinator_core_file': resolved_file}))\n"
    )


def start_warm_engine(repo_root: Path) -> None:
    """Bring a warm server up as part of the install and PROVE it serves
    FROM THE PUBLISHED ROOT, rather than leaving `engine.warm.enabled = true`
    as an unbacked claim.

    WHY THIS EXISTS. Registering the key only makes a warm engine
    *permitted*; it does not make one *exist*. Every path that creates one
    is demand-driven — the client's lazy `_spawn_once` on its first
    FileNotFoundError, and (once coordinator-claude ships it) a SessionStart
    trigger — so a freshly installed box has no resident engine until some
    later op happens to miss the pipe, and that op pays the full ~500 ms
    spawn cold. Worse, the install reports PASS either way, so a warm engine
    that can never come up on this box (an unreachable engine root, a
    generation that rotates faster than a server boots) is indistinguishable
    at install time from one that works. This step collapses that gap: it
    spawns against C1's resolved (published, stamped) root, then dispatches
    a real `ping` through a child process ALSO rooted at that resolved root
    (see `_verification_child_program` and eng-director F1) and only claims
    success on a served response whose resolved `coordinator_core.__file__`
    is confirmed under that root.

    `repo_root` (the agent-klabauter checkout) is used ONLY to resolve
    `coordinator_core.install.engine_root_for_install` for the very first
    import below — `scripts/setup.py` is not itself pip-installed at
    install time, so this module must be reached via `repo_root` on
    `sys.path` (already arranged at module import time, see this file's
    top-level `sys.path.insert`). The engine root the server is SPAWNED
    against, and the root the verification child imports under, are both
    C1's resolved answer — never `repo_root` itself (F1: `repo_root` is the
    unstamped live checkout, which may not host a warm server).

    Best-effort by construction — an install must never fail over an
    optional performance feature, so every failure here degrades to an
    advisory naming the runnable remediation and returns. `is_warm_enabled`
    stays true regardless: a box that could not start one now still starts
    one lazily on demand.

    NEGATIVE-SPEC:
      - Does NOT decide whether warmth is wanted — `offer_warm_opt_in` owns
        that and calls this only on the ON branch.
      - Does NOT keep the server alive or supervise it: idle demotion
        (`coordinator_core.warm.idle`) still retires it after its deadline,
        which is the intended lifecycle, not a failure of this step.
      - Does NOT fabricate a warm result from a successful spawn — an
        unserved ping is reported as an advisory, never as PASS. Nor from a
        served ping alone — a served ping whose resolved
        `coordinator_core.__file__` is NOT under the published root is also
        reported as an advisory, never as PASS (the positive-assertion
        contract this step exists to prove).
    """
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    try:
        from coordinator_core.install.engine_root_for_install import (
            resolve_engine_root_for_install,
        )
        from coordinator_core.ops.ceremony.detached_spawn import _child_env, spawn_detached
        from coordinator_core.warm.client import SERVER_ENTRY_SCRIPT
    except Exception as exc:  # noqa: BLE001 — never fail an install on an import
        print(f"[ADVISORY] warm engine not started (engine import failed: {exc!r}).", file=sys.stderr)
        return

    resolved = resolve_engine_root_for_install()
    if resolved.kind == "none" or resolved.root is None:
        print("[ADVISORY] warm engine not started — no published engine root resolved.", file=sys.stderr)
        print(f"  {resolved.remediation}", file=sys.stderr)
        print("  Warmth stays enabled; a server will be started lazily once a published root exists.", file=sys.stderr)
        return

    engine_root = str(resolved.root)
    # `SERVER_ENTRY_SCRIPT` is repo-relative and `spawn_detached` resolves it
    # against `engine_root`, not the operator's cwd. Every advisory below names
    # that root: the same relative path also exists in a source clone, so a
    # rootless "python coordinator_core/warm/server.py" starts a server from an
    # unstamped tree, which DR-331 rules ineligible to serve.
    try:
        spawn_detached(engine_root, SERVER_ENTRY_SCRIPT)
    except Exception as exc:  # noqa: BLE001 — spawn_detached is best-effort itself
        print(f"[ADVISORY] warm engine spawn failed: {exc!r}", file=sys.stderr)
        print(f"  Remediation: run manually: python {SERVER_ENTRY_SCRIPT} — from {engine_root}, not this cwd", file=sys.stderr)
        return

    try:
        proc = subprocess.run(
            [sys.executable, "-c", _verification_child_program()],
            cwd=engine_root,
            env=_child_env(engine_root),
            capture_output=True,
            text=True,
            timeout=20.0,
            **_NO_CONSOLE,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[ADVISORY] warm engine verification child failed to run: {exc!r}", file=sys.stderr)
        print(f"  Remediation: run manually: python {SERVER_ENTRY_SCRIPT} — from {engine_root}, not this cwd", file=sys.stderr)
        return

    last_line = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    try:
        outcome = json.loads(last_line)
    except (json.JSONDecodeError, ValueError):
        outcome = {}

    if not outcome.get("served"):
        print("[ADVISORY] warm engine started but did not serve a ping within 15s.", file=sys.stderr)
        print("  Warmth stays enabled; a server will be started lazily by the first op that misses the pipe.", file=sys.stderr)
        print(f"  Remediation: run manually: python {SERVER_ENTRY_SCRIPT} — from {engine_root}, not this cwd", file=sys.stderr)
        return

    resolved_file = outcome.get("coordinator_core_file")
    try:
        under_published_root = resolved_file is not None and Path(resolved_file).resolve().is_relative_to(
            Path(engine_root).resolve()
        )
    except (OSError, ValueError):
        under_published_root = False

    if not under_published_root:
        print("[ADVISORY] warm engine served a ping, but its resolved coordinator_core did not resolve", file=sys.stderr)
        print(f"  under the published root ({engine_root}): got {resolved_file!r}.", file=sys.stderr)
        print(f"  Remediation: run manually: python {SERVER_ENTRY_SCRIPT} — from {engine_root}, not this cwd", file=sys.stderr)
        return

    print(f"PASS [warm engine] resident server served a ping; coordinator_core resolved to {resolved_file} (under {engine_root})")


def verify_coordinator_core_importable(agent_klabauter_root_resolved: Path, engine_py: str, import_names: list[str]) -> None:
    """Verification — coordinator_core importable from AGENT_KLABAUTER_ROOT.

    Uses engine_py (the interpreter dependency provisioning resolved above —
    the machine interpreter of a successful machine-level install). If this import fails, the repo
    checkout is incomplete, AGENT_KLABAUTER_ROOT is wrong, or a declared dependency is
    missing under engine_py.
    """
    print()
    print("--- Verification: coordinator_core importable ---")

    proc = subprocess.run(
        [engine_py, "-c", "import coordinator_core"],
        cwd=str(agent_klabauter_root_resolved),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **_NO_CONSOLE,
    )
    if proc.returncode != 0:
        print(file=sys.stderr)
        print("FAIL: coordinator_core is not importable from AGENT_KLABAUTER_ROOT.", file=sys.stderr)
        print(f"  AGENT_KLABAUTER_ROOT: {agent_klabauter_root_resolved}", file=sys.stderr)
        print(f"  Interpreter: {engine_py}", file=sys.stderr)
        print("  Remediation: python3 scripts/setup.py --agent-klabauter-live-root /path/to/agent-klabauter", file=sys.stderr)
        print("    1. Ensure agent-klabauter is fully cloned — coordinator_core/ must exist at:", file=sys.stderr)
        print(f"       {agent_klabauter_root_resolved}/coordinator_core/__init__.py", file=sys.stderr)
        print("    2. If AGENT_KLABAUTER_ROOT is wrong, re-run with the correct root:", file=sys.stderr)
        print("       python3 scripts/setup.py --agent-klabauter-live-root /path/to/agent-klabauter", file=sys.stderr)
        print(f"    3. If {' '.join(import_names)} are missing under {engine_py}, re-run this script —", file=sys.stderr)
        print("       dependency provisioning above should have installed them.", file=sys.stderr)
        _exit_flushed(1)
    print(f"PASS [verification] coordinator_core importable from {agent_klabauter_root_resolved} ({engine_py})")


_PIN_RELAUNCH_ENV = "AGENT_KLABAUTER_SETUP_UNDER_PIN"


def _relaunch_under_provisioned_pin(argv: list[str], *, target_script: Path | None = None) -> int | None:
    """Re-run setup under the example-retrieval-repo pinned interpreter when it differs from
    `sys.executable`; returns the child's exit code, or None to continue here."""
    if os.environ.get(_PIN_RELAUNCH_ENV):
        return None
    try:
        from coordinator_core.install.provisioned_interpreter import (
            resolve_provisioned_interpreter,
        )

        pin = resolve_provisioned_interpreter().path
    except Exception:  # noqa: BLE001 — unresolved pin is surfaced by the exit-98 check
        return None
    if not pin or os.path.realpath(pin) == os.path.realpath(sys.executable):
        return None
    target = (target_script or Path(__file__)).resolve()
    forward_argv = list(argv)
    if "--skip-fleet-test-env" in forward_argv:
        try:
            supports_skip = "--skip-fleet-test-env" in target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            supports_skip = False
        if not supports_skip:
            forward_argv = [a for a in forward_argv if a != "--skip-fleet-test-env"]
    print(f"Relaunching setup under {pin}, not the invoking {sys.executable}: the engine and its hooks run under "
          f"the interpreter example-retrieval-repo pinned for this box, so setup provisions and checks that one.")
    env = dict(os.environ, **{_PIN_RELAUNCH_ENV: "1"})
    # The child is the real setup run: its PASS/FAIL output must reach the operator,
    # which CREATE_NO_WINDOW alone loses on Windows (no inherited std handles).
    from coordinator_core.win_portability import no_console_passthrough_kwargs

    return subprocess.run(
        [pin, str(target), *forward_argv],
        env=env,
        **no_console_passthrough_kwargs(),
    ).returncode


def check_dialect_guard_armed(agent_klabauter_root_resolved: Path, engine_py: str) -> list[str]:
    """Install-time ARMED check for the PowerShell dialect guard
    (`coordinator_core/bash_guards/_dialect.py`) — makes a disarmed guard
    LOUD at install time instead of leaving it silently degraded.

    `_dialect.py`'s ImportError -> SILENT routing stays legal AT RUNTIME (a
    guard may decline to rule on PowerShell rather than crash the hot
    path). What must never stay quiet is an INSTALL that leaves that state
    undetected. This function does not arm the guard — that's a later
    chunk's job, provisioning the predictable set of consumer-resolved
    interpreters (docs/plans/2026-08-17-machine-first-install-surface.md
    § C2) — it only reports the current state, loudly, naming the
    interpreter(s) probed.

    Reuses `_dialect.probe_armed`, which exercises the guard's OWN code
    path (`_powershell_tokens`) rather than opening a second, parallel
    signal path — a disarmed result durably logs through the existing
    `_log_dialect_parser_unavailable` observability record exactly as it
    would in production, which (DR-402, C12) now also appends a
    `KIND_COLD_FAILED` row to `warm/telemetry.py`'s `degrade.jsonl` — the
    durable, attributable record DR-402 requires for a guard that proceeds,
    rather than a settings-home log or stdout advisory text alone.

    Checks TWO interpreters, both load-bearing for the defect this closes:
      - `engine_py`, the interpreter dependency provisioning resolved above.
      - bare `python3` on PATH, because `hooks.json` registers every bash
        guard hook under exactly that bare name — checking only `engine_py`
        would miss the actual disarmed case on a box where `engine_py`
        is armed but bare `python3` is not.

    Returns the interpreters under which the guard is DISARMED (empty when
    armed everywhere); `main` turns a non-empty result into
    `EXIT_DIALECT_GUARD_DISARMED` once the remaining steps have run, so the
    install can no longer report success over a disarmed guard.

    Anti-scope forbids verifying a dependency by importing it under the
    WRONG interpreter — `probe_armed` always subprocesses into the named
    interpreter rather than checking `sys.executable`/the current process.
    """
    print()
    print("--- Verification: PowerShell dialect guard ARMED state ---")

    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core.bash_guards._dialect import (
        dialect_parser_unavailable_log_path,
        probe_armed,
    )

    # Grouped by RESOLVED interpreter path, not label: bare `python3` and
    # `engine_py` are the same file on a box where they coincide, and probing that path twice wastes a real child
    # spawn for a foregone result. Dedup shape mirrors `bin/agent-klabauter-doctor-
    # probe.py::_run_probe_dialect_guard_armed`'s `bare_python3 !=
    # sys.executable` guard (reviewer finding) -- but unlike that probe's
    # two-entry dict, BOTH consumer labels must still reach the printed
    # line when they collapse onto one path, since each names a distinct
    # reason this check exists (dependency-provisioning target vs. what
    # `hooks.json` actually runs guards under) — collapsing the labels
    # themselves, not just the probe call, would silently drop the second
    # reason from the record.
    interpreter_labels: dict[str, list[str]] = {}
    interpreter_labels.setdefault(engine_py, []).append("engine (dependency-provisioning) interpreter")
    from coordinator_core.install.provisioned_interpreter import (
        resolve_provisioned_interpreter,
    )

    provisioned = resolve_provisioned_interpreter()
    if provisioned.path:
        interpreter_labels.setdefault(provisioned.path, []).append(
            "example-retrieval-repo provisioned pin (guard interpreter)"
        )
    elif provisioned.never_installed:
        print(
            "  [dialect-guard] example-retrieval-repo is registered with no host-installed pin "
            "(plugin delivery); probing the engine and bare python3 interpreters only. "
            f"To install it: {provisioned.install_command}"
        )
    else:
        print(
            f"  [ADVISORY] example-retrieval-repo pin unresolved: {provisioned.reason} -- "
            "register repos.project_rag (machine-local set), or ignore if example-retrieval-repo is not used"
        )
    bare_python3 = shutil.which("python3")
    if bare_python3:
        interpreter_labels.setdefault(bare_python3, []).append(
            "bare python3 on PATH (what hooks.json runs guards under)"
        )
    else:
        print(
            "  [ADVISORY] bare python3 not found on PATH — cannot probe the "
            "interpreter hooks.json resolves guard hooks under."
        )

    disarmed: list[str] = []
    any_missing_package = False
    for interpreter, labels in interpreter_labels.items():
        label = " / ".join(labels)
        armed, detail = probe_armed(interpreter, agent_klabauter_root_resolved)
        if armed:
            print(f"PASS [dialect-guard]  {label} ({interpreter}): {detail}")
        else:
            disarmed.append(interpreter)
            if "cause: missing-package" in detail:
                any_missing_package = True
            print(f"WARN [dialect-guard]  {label} ({interpreter}): {detail}", file=sys.stderr)

    if disarmed:
        print(file=sys.stderr)
        print(
            "  The PowerShell dialect guard is DISARMED under at least one interpreter "
            "named above — PowerShell command classification silently stops there "
            "(runtime SILENT routing, legal by design; see _dialect.py).",
            file=sys.stderr,
        )
        print(f"  Durable record: {dialect_parser_unavailable_log_path()}", file=sys.stderr)
        # No second "Durable degrade record" line here (Review:
        # overengineering-reviewer) -- it printed `degrade_path()`
        # unconditionally, whether or not `record_degrade` had actually
        # written a row, which carries no degrade signal beyond the path
        # already named above. `bin/agent-klabauter-doctor-probe.py`'s
        # `durable_degrade_record_exists` field is the surface that reports
        # presence; this installer step does not duplicate it.
        if any_missing_package:
            print(
                "  Remediation: install tree_sitter and tree_sitter_pwsh under the named "
                "interpreter(s), e.g.: <interpreter> -m pip install tree_sitter tree_sitter_pwsh",
                file=sys.stderr,
            )
        else:
            print(
                "  Cause is not a missing package (see the cause tag in the detail above) — "
                "inspect the reported cause before assuming a package install fixes this.",
                file=sys.stderr,
            )
        print(
            f"FAIL [dialect-guard] guard DISARMED under: {', '.join(disarmed)} "
            f"— setup exits {EXIT_DIALECT_GUARD_DISARMED} after the remaining steps. "
            "Remedy: run example-retrieval-repo's installer so its pinned interpreter "
            "(read_claude_pin.py) carries tree-sitter and tree-sitter-pwsh, then re-run setup.",
            file=sys.stderr,
        )
    return disarmed


def run_health_probe(agent_klabauter_root_resolved: Path, engine_py: str, agent_mode: bool) -> bool:
    """Verification — post-install health probe (bin/agent-klabauter-doctor-probe.py).

    Runs the out-of-band post-install health probe in --step-zero mode.
    Non-fatal for `severity: "advisory"` probes: the probe's own output
    carries per-probe remediation guidance and a failure there is a nudge,
    not a break. A `severity: "hard"` probe failing (e.g. `agent-klabauter.root.
    resolve`) is different in kind — it means the thing this installer
    exists to set up (a resolvable AGENT_KLABAUTER_ROOT the rest of the tool chain
    can use) did not actually happen, so THIS is the check that must be
    able to fail. Returns True iff at least one hard-severity probe
    reported status "fail"; the caller decides what a hard failure
    means for its own exit code (§ `main()`'s `EXIT_HEALTH_PROBE_HARD_
    FAILURE`) — this function's own job is only to detect and surface it,
    never to swallow it into an indistinguishable WARN the way every
    severity used to be treated before this fix.

    "fail", not "not pass". A hard probe that reports `inconclusive` did not
    find a broken install -- it could not measure. `agent-klabauter.warm.residency` is
    the standing case: its reachability primitive is Windows-only, so on every
    POSIX box running a warm server that probe is inconclusive by construction,
    with remediation "—". Gating the installer's exit code on it made a correct
    macOS install return 94 permanently, for a reading nobody can make
    conclusive and nobody can act on. The inconclusive names itself on stderr
    instead. The probes keep `required=True` (their own `--step-zero` exit rule
    and the envelope's worst-of ranking are unchanged); what narrows here is
    which status this INSTALLER treats as "the install did not take".
    """
    print()
    print("--- Verification: post-install health probe ---")

    # The engine root is the klabauter clone, where percolate ships the probe under the
    # mirror's name; the agent-klabauter name serves an authoring tree.
    probe = next(
        (
            agent_klabauter_root_resolved / "bin" / name
            for name in ("agent-klabauter-doctor-probe.py", "agent-klabauter-doctor-probe.py")
            if (agent_klabauter_root_resolved / "bin" / name).is_file()
        ),
        agent_klabauter_root_resolved / "bin" / "agent-klabauter-doctor-probe.py",
    )
    if not probe.is_file():
        print("[ADVISORY] bin/agent-klabauter-doctor-probe not found at expected path — skipping post-install health check.")
        print("  Run 'python bin/agent-klabauter-doctor-probe.py --triage' after setup completes.")
        return False

    # Invoked directly via engine_py rather than the bin/agent-klabauter-doctor-probe
    # wrapper (retired in C7) — this honors the dependency
    # provisioning resolved above.
    proc = subprocess.run(
        [engine_py, str(probe), "--step-zero", "--required-only"],
        capture_output=True, text=True,
        **_NO_CONSOLE,
    )
    probe_output = proc.stdout + proc.stderr
    print(
        f"  (advisory probes skipped here — run 'python {probe} --triage' "
        "for the full set)"
    )

    if agent_mode:
        # Machine consumers depend on the raw NDJSON envelope — emit unchanged.
        print(probe_output, end="")
    else:
        # Human-readable summary for the interactive installer: one line per
        # probe (status + probe name); full detail/remediation printed only
        # for probes that are not "pass". Parse defensively — a line that is
        # not valid JSON (or lacks the expected keys) is passed through
        # verbatim rather than swallowed, so a formatting failure never hides
        # probe output.
        for line in probe_output.splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                status = obj["status"]
                name = obj["name"]
            except (json.JSONDecodeError, KeyError, TypeError):
                print(line)
                continue
            print(f"{status.upper()}  {name}")
            if status != "pass":
                print(f"    detail:      {obj.get('detail', '')}")
                print(f"    remediation: {obj.get('remediation', '')}")

    # Hard-failure detection is intentionally OUTSIDE the agent_mode/human-mode
    # branch above — it must fire whether or not this call is printing a
    # human summary, so an agent-mode invocation (which skips the per-line
    # human loop entirely) does not silently lose the one signal this fix
    # exists to surface. Re-parses `probe_output` a second time rather than
    # threading a flag out of the loop above, since that loop's own `except`
    # arm intentionally passes malformed lines through unchanged instead of
    # raising — this pass must independently tolerate the same malformed
    # lines without depending on the other loop having run at all.
    hard_failure = False
    hard_inconclusive: list[str] = []
    for line in probe_output.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if obj.get("severity") != "hard":
                continue
            status = obj.get("status")
            if status == "fail":
                hard_failure = True
            elif status not in ("pass", "warn"):
                hard_inconclusive.append(str(obj.get("name")))
        except (json.JSONDecodeError, TypeError):
            continue

    if hard_inconclusive:
        print(
            "[ADVISORY] hard-severity probe could not measure: "
            + ", ".join(hard_inconclusive)
            + ". Inconclusive is not a failed install — see output above.",
            file=sys.stderr,
        )

    if proc.returncode != 0:
        print(file=sys.stderr)
        if hard_failure:
            print(
                "ERROR: post-install health probe reported a HARD-severity failure — "
                "see output above for remediation.",
                file=sys.stderr,
            )
        else:
            print("WARN: post-install health probe reported failures — see output above for remediation.", file=sys.stderr)
        print("  Run 'python bin/agent-klabauter-doctor-probe.py --triage' for guided remediation.", file=sys.stderr)
        # Advisory-only failures remain non-fatal here (coordinator_core is
        # importable; the hard gate above already passed) -- a hard-severity
        # failure's fatality is the CALLER's decision (see EXIT_HEALTH_PROBE_
        # HARD_FAILURE), not this function's, since this function's contract
        # is detection, not exit-code policy.

    return hard_failure


def register_live_plugin_root(repo_root: Path, agent_klabauter_root_resolved: Path, args: Args) -> None:
    """Report the coordinator plugin record; never write it.

    Plain `claude` is vanilla on a dev box (a `.coordinator-dev-repo` sentinel box): no
    record is created or repointed there, and one found is reported as drift. A consumer
    box keeps the record `claude plugin install/update` wrote; a missing one is reported.
    See `coordinator_core.install.live_plugin_registration`.

    ADVISORY, matching every sibling phase in this block: a box whose plugin
    record cannot be read prints and returns rather than failing the install.
    """
    coord_path, _ = _resolve_coordinator_claude_root(repo_root, args)
    live_plugin_root = _resolve_plugin_root_for_machine_local(coord_path)
    if live_plugin_root is None:
        print("SKIP [plugin] no live plugin root resolved — nothing to report")
        return

    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    try:
        from coordinator_core.install.live_plugin_registration import (
            assert_live_plugin_registration,
            format_report,
        )

        report = assert_live_plugin_registration(Path.home() / ".claude", live_plugin_root)
    except Exception as exc:  # advisory phase -- never fails the install
        print(f"WARN [plugin] live plugin registration skipped ({type(exc).__name__}: {exc})")
        return
    for line in format_report(report):
        print(line)


def apply_runtime_gitignore(repo_root: Path, args: Args) -> None:
    """Append the template's missing runtime ignore rules and untrack tracked runtime files.

    ADVISORY like its siblings: any failure prints WARN and returns. Skipped on a publish mirror.
    """
    try:
        if resolve_repo_identity(repo_root) == IDENTITY_MIRROR:
            print("SKIP [gitignore] publish mirror")
            return
        from coordinator_core.install.runtime_ignore_apply import apply_runtime_ignore

        result = apply_runtime_ignore(repo_root)
    except Exception as exc:  # advisory phase -- never fails the install
        print(f"WARN [gitignore] apply skipped ({type(exc).__name__}: {exc})")
        return
    if result.skipped:
        print(f"SKIP [gitignore] {result.skipped}")
        return
    block = f", state/warp block {result.state_warp_block}" if result.state_warp_block else ""
    print(f"OK   [gitignore] appended {len(result.appended)} rule(s), untracked {len(result.untracked)} file(s){block}")
    if result.untracked:
        print("     [gitignore] the untrack is staged in the index; commit it with your next commit")


GROUP_EM_ARMING_NOTE = (
    "NOTE [group-em] the home is not armed by install; arming is a post-install step: "
    "run /group-em in a coordinator session"
)


def refresh_group_em_home(repo_root: Path, args: Args) -> None:
    """Redeploy the shipped group-em template into the group-em home as AGENTS.md.

    Calls the engine's `gem_home.ensure_home_report(refresh=True)` in process (no interpreter
    spawn); an AGENTS.md matching no known template version is saved under the home's
    `.coordinator-local/diverged-home-CLAUDE/` and then replaced. ADVISORY like its siblings: any
    failure prints WARN and returns.
    """
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [group-em] COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return
    try:
        from coordinator_core.group_em import gem_home

        report = gem_home.ensure_home_report(refresh=True)
    except Exception as exc:  # advisory phase -- never fails the install
        print(f"WARN [group-em] refresh skipped ({type(exc).__name__}: {exc})")
        return
    home, seed = report["home"], report["seed"]
    if seed == "replaced-diverged":
        print(f"WARN [group-em] home AGENTS.md matched no known template version; prior copy saved: {report.get('diverged_copy', '')}")
    if seed == "kept-diverged":
        print(f"WARN [group-em] home AGENTS.md differs from every known template version and could not be saved; left unchanged: {home}")
        return
    if seed == "no-template":
        print(f"SKIP [group-em] no AGENTS.md template resolved; home unchanged: {home}")
        return
    print(f"OK   [group-em] home refreshed from template: {home}")
    _note_change("group-em", f"home refreshed from template: {home}")
    print(GROUP_EM_ARMING_NOTE)


def _ensure_home_links_canonical(links_mod: "types.ModuleType") -> list:
    """Run DoE's `ensure_home_links` with its `dot-claude` link written as `claude-home`.

    DoE hardcodes `dot-claude`, while the install's `repo_home` step (`ensure_repo_home_shortcuts`)
    owns `claude-home`; two names for one target is clutter. Redirecting the name at the
    `ensure_link` seam keeps DoE's never-overwrite logic, and an entry a user made under any name
    is never touched or removed.
    """
    original = getattr(links_mod, "ensure_link", None)
    if original is None:
        return links_mod.ensure_home_links()

    def ensure_link(target, folder, name) -> dict:
        return original(target, folder, "claude-home" if name == "dot-claude" else name)

    links_mod.ensure_link = ensure_link
    try:
        return links_mod.ensure_home_links()
    finally:
        links_mod.ensure_link = original


def adopt_and_link_homes(repo_root: Path, args: Args) -> None:
    """Adopt existing group-em / ~/.claude GitHub repos, then link both homes into the repos folder.

    Calls DoE's `_home_adopt.adopt_homes` then `_home_links.ensure_home_links` in process (no
    interpreter spawn). ADVISORY like its siblings: any failure prints WARN and returns.
    """
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [homes] COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return
    coord_path, _ = _resolve_coordinator_claude_root(repo_root, args)
    plugin_root = _resolve_plugin_root_for_machine_local(coord_path)
    scripts = None if plugin_root is None else plugin_root / "hooks" / "scripts"
    adopt_py = None if scripts is None else scripts / "_home_adopt.py"
    links_py = None if scripts is None else scripts / "_home_links.py"
    if adopt_py is None or not adopt_py.is_file() or not links_py.is_file():
        print("SKIP [homes] no _home_adopt.py/_home_links.py under the plugin root")
        return
    scripts_dir = str(scripts)
    added = scripts_dir not in sys.path
    if added:
        sys.path.insert(0, scripts_dir)  # both modules import siblings (_engine_root, _general_work)
    try:
        def _load(name: str, path: Path) -> "types.ModuleType":
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            return module

        for report in _load("_setup_home_adopt", adopt_py).adopt_homes():
            action = report.get("action", "")
            line = f"{report.get('home', '')} {action}: {report.get('path', '')}"
            if report.get("detail"):
                line += f" ({report['detail']})"
            print(f"OK   [homes] {line}")
            if action in ("cloned", "adopted", "attached"):
                _note_change("homes", line)
        links_mod = _load("_setup_home_links", links_py)
        for report in _ensure_home_links_canonical(links_mod):
            status = report.get("status", "")
            line = f"link {status}: {report.get('path', '')}"
            if report.get("detail"):
                line += f" ({report['detail']})"
            print(f"OK   [homes] {line}")
            if status == "created":
                _note_change("homes", line)
    except Exception as exc:  # advisory phase -- never fails the install
        print(f"WARN [homes] adopt/link skipped ({type(exc).__name__}: {exc})")
    finally:
        if added and scripts_dir in sys.path:
            sys.path.remove(scripts_dir)


def migrate_group_em_inbox(repo_root: Path, args: Args) -> None:
    """Move memos stranded in the group-em home inbox to the G-EM reroute target.

    Calls `memo.migrate_group_em_inbox`'s in-process entry point (no interpreter spawn).
    ADVISORY like its siblings: any failure prints WARN and returns.
    """
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [group-em] inbox migration: COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return
    try:
        from coordinator_core.ops.fleet import memo_migrate_group_em_inbox as _migrate

        result = _migrate.migrate_group_em_inbox()
    except Exception as exc:  # advisory phase -- never fails the install
        print(f"WARN [group-em] inbox migration skipped ({type(exc).__name__}: {exc})")
        return
    acted = result.get("acted") or []
    failed = result.get("failed") or []
    moved = sum(1 for item in acted if item.get("action") == "moved")
    collisions = sum(1 for item in failed if str(item.get("reason", "")).startswith("collision"))
    if result.get("exit_code") == 1:
        print("WARN [group-em] inbox migration refused (setup error; see engine log)")
    elif failed:
        print(f"WARN [group-em] inbox migration: moved={moved} collisions={collisions} failed={len(failed)}")
    elif not acted:
        print("SKIP [group-em] inbox migration: nothing to move")
    else:
        print(f"OK   [group-em] inbox migration: moved={moved} collisions={collisions}")


def repair_status_lines(agent_klabauter_root_resolved: Path) -> None:
    """Re-point an already-wired coordinator status line at the live plugin on every re-run.

    Wiring is install-chain step 5's decision (`coordinator_install.step_status_lines`); a re-run
    of this script alone never reached it, so a box keeping an older install's plugin-cache glob
    kept rendering that stale copy's line. Repair only -- a box with no coordinator status line
    (declined, or the operator's own command) is left untouched. Runs step 5's own step so the
    two can never disagree on the wanted shape. ADVISORY like its siblings.
    """
    script = _install_module_script(agent_klabauter_root_resolved)
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_setup_coordinator_install", script)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module  # its dataclasses resolve their module by name
        spec.loader.exec_module(module)
        settings = module.claude_dir() / "settings.json"
        doc = module._read_json_strict(settings) or {}
        current = doc.get("statusLine")
        command = current.get("command") if isinstance(current, dict) else None
        if not isinstance(command, str) or not module._is_coordinator_status_line(command):
            return
        claude_home = settings.parent
        snapshot = {
            path: (path.read_bytes() if path.is_file() else None)
            for path in (settings, claude_home / "statusline-launch.py")
        }
        result = module.step_status_lines(module.Ctx(answers={"status_lines": "wire"}))
        if result.status == module.RAN:
            from coordinator_core.install import setup_check

            verdict = setup_check.check_statusline(claude_home)
            if not verdict.ok:
                for path, raw in snapshot.items():
                    if raw is not None:
                        path.write_bytes(raw)
                print(f"WARN [statusline] new wiring did not verify ({verdict.detail}); previous statusLine and launcher restored")
                return
    except Exception as exc:  # advisory phase -- never fails the install
        print(f"WARN [statusline] repair skipped ({type(exc).__name__}: {exc})")
        return
    if result.status == module.RAN:
        print(f"OK   [statusline] {result.detail} -> live plugin (next session)")


def repair_known_marketplaces_keys(agent_klabauter_root_resolved: Path) -> None:
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        return
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core._settings_home import claude_config_dir
        from coordinator_core.hooks.platform_localize import rekey_mismatched_known_marketplaces

        known_mp_path = claude_config_dir() / "plugins" / "known_marketplaces.json"
        if rekey_mismatched_known_marketplaces(str(known_mp_path)):
            print("OK   [marketplaces] re-keyed legacy directory marketplace entry to match marketplace.json")
            _note_change("marketplaces", "re-keyed legacy directory marketplace entry to match marketplace.json")
    except Exception as exc:
        print(f"WARN [marketplaces] known_marketplaces repair skipped ({type(exc).__name__}: {exc})")


def repair_agy_status_line(agent_klabauter_root_resolved: Path) -> None:
    if (
        os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0")
        or os.environ.get("UNIMATRIX_TEST_HOME", "").strip() not in ("", "0")
    ):
        return
    try:
        import importlib.util

        script = agent_klabauter_root_resolved / "coordinator" / "bin" / "unimatrix-install.py"
        if not script.is_file():
            return
        spec = importlib.util.spec_from_file_location("_setup_unimatrix_install", script)
        if spec is None or spec.loader is None:
            return
        ui = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = ui
        spec.loader.exec_module(ui)
        agy_settings = ui.agy_settings_path()
        if not agy_settings.is_file():
            return
        doc = json.loads(agy_settings.read_text(encoding="utf-8") or "{}")
        if not isinstance(doc, dict):
            return
        if not ui._status_command_ours(doc.get("statusLine"), "agy"):
            return
        st = ui.seed_host_status_line(agy_settings, "agy")
        al = ui.seed_agy_allow_rule(agy_settings)
        if st in ("updated", "created") or al in ("updated", "created"):
            print(f"OK   [agy-statusline] {agy_settings} (statusLine={st}, allow={al})")
            _note_change("agy-statusline", f"{agy_settings}: statusLine={st}, allow={al}")
    except Exception as exc:
        print(f"WARN [agy-statusline] repair skipped ({type(exc).__name__}: {exc})")


def apply_settings_manifest_env(repo_root: Path, agent_klabauter_root_resolved: Path, args: Args) -> bool:
    """Write the settings manifest's all-machines env values into
    `settings.json` via `<plugin-root>/bin/check-settings-env.py --apply`.
    Idempotent, so a re-run repairs drift. Returns False (fatal to the caller)
    when the plugin root or checker is missing or the checker exits non-zero."""
    print()
    print("--- Settings-manifest env defaults ---")
    coord_path, _ = _resolve_coordinator_claude_root(repo_root, args)
    plugin_root = _resolve_plugin_root_for_machine_local(coord_path)
    if plugin_root is None:
        print(f"FAIL [settings-env] no plugin root resolved under {coord_path}", file=sys.stderr)
        return False
    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core._settings_home import claude_config_dir
    from coordinator_core.install.settings_env import SettingsEnvError, apply_settings_env

    settings_path = claude_config_dir() / "settings.json"
    try:
        record = apply_settings_env(plugin_root, settings_path)
    except (SettingsEnvError, FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        print(f"FAIL [settings-env] {exc}", file=sys.stderr)
        return False
    applied = ", ".join(record["applied"]) or "nothing to change"
    print(f"PASS [settings-env] {settings_path} ({applied})")
    if record["applied"]:
        _note_change("settings.json", f"{settings_path}: {applied}")
    return True


def apply_example_retrieval_repo_mcp_timeout(agent_klabauter_root_resolved: Path) -> bool:
    """Stamp the per-call MCP timeout on each example-retrieval-repo entry of the user `.claude.json`.

    Idempotent. An absent file or entry prints SKIP; an unreadable file prints FAIL. Never
    fatal to the install (the caller ignores the result); returns False only on FAIL.
    """
    print()
    print("--- project-rag MCP timeout ---")
    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    import json as _json

    from coordinator_core.install.example_retrieval_repo_mcp_timeout import (
        EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS,
        ProjectRagMcpTimeoutRefused,
        apply,
        user_claude_json_path,
        verdict,
    )

    config_path = user_claude_json_path()
    if not config_path.is_file():
        print(f"SKIP [project-rag-mcp-timeout] no client config at {config_path}")
        return True
    try:
        data = _json.loads(config_path.read_text(encoding="utf-8"))
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if verdict(servers if isinstance(servers, dict) else {})["status"] == "absent":
            print(f"SKIP [project-rag-mcp-timeout] no example-retrieval-repo entry in {config_path}")
            return True
        applied = apply(config_path)["applied"]
    except (ProjectRagMcpTimeoutRefused, OSError, ValueError) as exc:
        print(f"FAIL [project-rag-mcp-timeout] {exc}", file=sys.stderr)
        return False
    print(
        f"PASS [project-rag-mcp-timeout] {config_path} "
        f"(timeout {EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS}{'' if applied else ', already set'})"
    )
    if applied:
        _note_change(".claude.json", f"{config_path}: example-retrieval-repo timeout {EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS}")
    return True


_RETENTION_DAYS = 2


def apply_transcript_retention_default(agent_klabauter_root_resolved: Path, args: Args) -> None:
    """Set `cleanupPeriodDays: 2` in `settings.json` only when the key is absent.

    ADVISORY, non-fatal. An existing value is never changed (lowering deletes
    transcripts irreversibly at next Claude start); malformed
    JSON is left untouched. Atomic write (temp + os.replace). Refused under
    `COORDINATOR_DISABLE_MACHINE_MUTATION`."""
    print()
    print("--- Transcript retention default ---")
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [retention] COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core._settings_home import claude_config_dir

        settings_path = claude_config_dir() / "settings.json"
        data: dict = {}
        if settings_path.exists():
            try:
                data = json.loads(settings_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                print(f"WARN [retention] {settings_path} is not valid JSON ({exc}) — left untouched")
                return
            if not isinstance(data, dict):
                print(f"WARN [retention] {settings_path} is not a JSON object — left untouched")
                return
        current = data.get("cleanupPeriodDays")
        had_key = "cleanupPeriodDays" in data
        if had_key:
            print(f"SKIP [retention] cleanupPeriodDays already set ({current!r}) in {settings_path}")
            return
        data["cleanupPeriodDays"] = _RETENTION_DAYS
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = settings_path.with_name(settings_path.name + f".{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, settings_path)
        finally:
            tmp.unlink(missing_ok=True)
        _note_change("transcript-retention", f"cleanupPeriodDays {current!r} -> {_RETENTION_DAYS} in {settings_path}")
        print(f"PASS [retention] cleanupPeriodDays={_RETENTION_DAYS} set in {settings_path} (was {current!r})")
    except Exception as exc:  # noqa: BLE001 - advisory step, never fatal
        print(f"WARN [retention] skipped ({type(exc).__name__}: {exc})", file=sys.stderr)


def apply_cross_session_inbound_default(agent_klabauter_root_resolved: Path, args: "Args | None") -> None:
    """Seed `crossSessionInbound: accept` in the Claude user `settings.json` only when the key is absent.

    ADVISORY, non-fatal. Reuses `coordinator/bin/seed-cross-session-inbound.py` in-process; an
    explicit value (any, `null` included) is never rewritten. Refused under
    `COORDINATOR_DISABLE_MACHINE_MUTATION`."""
    print()
    print("--- Cross-session inbound default ---")
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [cross-session-inbound] COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core._settings_home import claude_config_dir

        script = Path(agent_klabauter_root_resolved) / "coordinator" / "bin" / "seed-cross-session-inbound.py"
        spec = importlib.util.spec_from_file_location("_setup_seed_cross_session_inbound", script)
        seeder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(seeder)

        settings_path = claude_config_dir() / "settings.json"
        try:
            state = seeder.check_file(settings_path)
            if state != "absent":
                print(f"SKIP [cross-session-inbound] {seeder.KEY} already set ({state}) in {settings_path}")
                return
            seeder.apply_default_to_file(settings_path)
        except ValueError as exc:
            print(f"WARN [cross-session-inbound] {settings_path} is not a valid settings object ({exc}) — left untouched")
            return
        _note_change("cross-session-inbound", f"{seeder.KEY} -> {seeder.DEFAULT} in {settings_path}")
        print(f"PASS [cross-session-inbound] {seeder.KEY}={seeder.DEFAULT} set in {settings_path}")
    except Exception as exc:  # noqa: BLE001 - advisory step, never fatal
        print(f"WARN [cross-session-inbound] skipped ({type(exc).__name__}: {exc})", file=sys.stderr)


def apply_need_to_have_tools(agent_klabauter_root_resolved: Path, args: "Args | None") -> None:
    """Scope Chrome control, claude.ai connectors and Example-Game-Repo plugins per fleet repo.

    ADVISORY, non-fatal. Delegates to `coordinator_core.install.need_to_have_tools.apply()` with
    no arguments; each returned line is noted as a change. Refused under
    `COORDINATOR_DISABLE_MACHINE_MUTATION`."""
    print()
    print("--- Need-to-have tools ---")
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [need-to-have-tools] COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core.install import need_to_have_tools

        lines = need_to_have_tools.apply()
        for line in lines:
            _note_change("need-to-have-tools", line)
            print(f"PASS [need-to-have-tools] {line}")
        if not lines:
            print("SKIP [need-to-have-tools] nothing to write")
        print("Revert: python3 -m coordinator_core.install.need_to_have_tools --revert")
    except Exception as exc:  # noqa: BLE001 - advisory step, never fatal
        print(f"WARN [need-to-have-tools] skipped ({type(exc).__name__}: {exc})", file=sys.stderr)


def user_path_with_entry(raw: str, entry: str) -> str | None:
    """`raw` (an unexpanded user PATH value) with `entry` appended, or None when already present.

    Presence is compared case-insensitively on both the literal and the `%VAR%`-expanded form, so
    an entry spelled `%USERPROFILE%\\...` is never duplicated; `raw` itself is never expanded.
    """
    def norm(value: str) -> str:
        return os.path.normcase(os.path.normpath(value.strip().strip('"')))

    want = norm(entry)
    for part in raw.split(os.pathsep):
        if part.strip() and want in (norm(part), norm(os.path.expandvars(part))):
            return None
    if not raw.strip():
        return entry
    return raw.rstrip(os.pathsep) + os.pathsep + entry


def _broadcast_environment_change() -> None:
    """Tell running shells the user environment changed (WM_SETTINGCHANGE); best-effort, no spawn."""
    import ctypes

    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 2000, None)


def ensure_settings_home_bin_on_user_path(args: Args) -> bool:
    """Windows only: put `<settings-home>/bin` on the persistent user PATH (HKCU\\Environment).

    ADVISORY, non-fatal, idempotent. The raw REG_EXPAND_SZ value is read and written back
    unexpanded with its registry type preserved. Returns True when PATH changed; the caller's
    restart notice follows because running Claude Code sessions keep the stale environment.
    """
    if sys.platform != "win32":
        return False
    print()
    print("--- Install: settings-home bin on the user PATH ---")
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [path] COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return False
    try:
        import winreg

        from coordinator_core._settings_home import settings_home

        entry = str(settings_home() / "bin")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            try:
                raw, kind = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                raw, kind = "", winreg.REG_EXPAND_SZ
            updated = user_path_with_entry(str(raw), entry)
            if updated is None:
                print(f"SKIP [path] {entry} already on the user PATH")
                return False
            winreg.SetValueEx(key, "Path", 0, kind, updated)
        try:
            _broadcast_environment_change()
        except Exception:  # noqa: BLE001 - the registry write already landed
            pass
        _note_change("user-path", f"appended {entry} to the persistent user PATH (HKCU\\Environment)")
        print(f"PASS [path] appended {entry} to the user PATH")
        print(f"NEXT [path] restart Claude Code (and any open terminal) to pick up {entry}: running shells keep the old PATH")
        return True
    except Exception as exc:  # noqa: BLE001 - advisory step, never fatal
        print(f"WARN [path] user PATH not updated ({type(exc).__name__}: {exc})", file=sys.stderr)
        return False


_GIT_CONFIG_PROBE_RE = r"^(core\.autocrlf|core\.longpaths|init\.defaultbranch)$"


def _git_config_repairs(current: dict[str, str], platform: str) -> list[tuple[str, str]]:
    """(key, value) pairs the global git config needs; pure.

    autocrlf is repaired to `false` on every platform when absent or `true`, so repo .gitattributes
    govern line endings; `false` and `input` fit. longpaths is Windows-only. A set
    `init.defaultBranch` is the operator's choice and stays.
    """
    wanted: list[tuple[str, str]] = []
    if current.get("core.autocrlf") in (None, "", "true"):
        wanted.append(("core.autocrlf", "false"))
    if platform == "win32":
        if current.get("core.longpaths") != "true":
            wanted.append(("core.longpaths", "true"))
    if not current.get("init.defaultbranch"):
        wanted.append(("init.defaultBranch", "main"))
    return wanted


def install_global_git_config(args: Args) -> list[tuple[str, str]]:
    """Probe the three fleet keys of the global git config in one spawn and repair what is off.

    Sets global core.autocrlf=false on every platform so repo .gitattributes govern.
    ADVISORY, non-fatal, idempotent; one extra spawn per key that needs a write.
    Returns the (key, value) pairs written. Gated by `COORDINATOR_DISABLE_MACHINE_MUTATION`.
    """
    print()
    print("--- Install: global git config (autocrlf=false, longpaths, defaultBranch) ---")
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [git-config] COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return []
    written: list[tuple[str, str]] = []
    try:
        probe = subprocess.run(
            ["git", "config", "--global", "--get-regexp", _GIT_CONFIG_PROBE_RE],
            capture_output=True, text=True, timeout=10, **_NO_CONSOLE,
        )
        current: dict[str, str] = {}
        for line in probe.stdout.splitlines():
            key, _, value = line.partition(" ")
            current[key.strip().lower()] = value.strip()
        repairs = _git_config_repairs(current, sys.platform)
        if not repairs:
            print("SKIP [git-config] autocrlf, longpaths and defaultBranch already fit")
        for key, value in repairs:
            proc = subprocess.run(
                ["git", "config", "--global", key, value],
                capture_output=True, text=True, timeout=10, **_NO_CONSOLE,
            )
            if proc.returncode != 0:
                print(f"WARN [git-config] {key} not set: {proc.stderr.strip()}", file=sys.stderr)
                continue
            written.append((key, value))
            _note_change("git-config", f"global {key} {current.get(key.lower()) or '<unset>'} -> {value}")
            print(f"PASS [git-config] global {key} = {value}")
    except Exception as exc:  # noqa: BLE001 - advisory step, never fatal
        print(f"WARN [git-config] global git config not probed ({type(exc).__name__}: {exc})", file=sys.stderr)
    return written


def _rebuild_stale_door(door_install, bin_dst: Path, engine_root: Path) -> None:
    """Rebuilds the installed door once when its bytes are stale or its
    provenance engine stamp differs from `engine_root`'s; a stamp still
    drifted after that one rebuild prints one ADVISORY naming the replace
    command and never rebuilds again. Never raises."""
    try:
        stale = door_install.verify_installed_provenance(bin_dst)
        drift = door_install.launcher_engine_stamp_drift(bin_dst, engine_root)
        if stale.status != "stale" and not drift:
            return
        print(f"[door-install] {drift or stale.detail} -- rebuilding")
        door_install.install_door(bin_dst, engine_root, check_only=False)
        still = door_install.launcher_engine_stamp_drift(bin_dst, engine_root)
        if still:
            print(
                f"[ADVISORY] door still {still} after one rebuild -- replace with: "
                f"{sys.executable} {Path(engine_root) / 'scripts' / 'setup.py'}",
                file=sys.stderr,
            )
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- a failed compile exits via SystemExit
        print(f"[ADVISORY] stale door rebuild failed ({exc!r}) -- the installed door stays a build behind.", file=sys.stderr)


def install_warm_door(repo_root: Path, agent_klabauter_root_resolved: Path, args: Args) -> None:
    """Best-effort install-chain step: VERIFIES the native warm-engine door
    (`coordinator-invoke`) at `settings_home() / "bin"` — the same
    destination spelling `install_bin_forwarders` already uses — through
    THE DOOR rather than trusting an exit code.

    ONE BUILD SITE, NOT TWO (ledger item 6 / F-019 residue, this chunk's
    brief). This function used to ALSO build/install the door itself
    (`door_install.install_door` on Windows, `door_install_posix_build.
    build_or_advise` directly on POSIX) — a second, independent build of
    the exact name `install_bin_forwarders` (below, called first per the
    load-bearing ordering comment in `main()`) had *already* built and
    hardlinked 381 other door-eligible forwarders to, via `coordinator_core.
    install.substrate`'s `_install_bin_resolvers` -> `_cut_over_to_native_
    door` -> `install_named_forwarder` -> `door_install.install_door`
    (`substrate.py` cannot be touched by this chunk's declared `writes:`
    scope; its per-name loop unavoidably builds the door as a side effect
    of cutting over ANY of the 363 `warm_entrypoint_allowlist.json` names,
    `coordinator-invoke` included). Building it again here, moments later,
    is exactly what produced "1 of 374 images a build behind": the second
    build lands a fresh inode at the bare name while the 373 forwarders
    `install_bin_forwarders` already hardlinked point at the first one.

    DECISION: `install_bin_forwarders` survives as the sole builder (it is
    the one call graph that must build the door regardless — `substrate.py`
    is out of this chunk's scope to change), and this function is cut down
    to verification-only: it checks presence via `door_install.
    is_door_installed`, uses the artifact `install_bin_forwarders` already
    produced, and reports an ADVISORY (never builds one itself) when that
    artifact did not land — e.g. `install_bin_forwarders` bailed early on
    an unrelated precondition (coordinator-claude root/plugin resolution).
    That tradeoff is deliberate: an unconditional install here can only be
    unconditional by racing `install_bin_forwarders`'s own build, which is
    the defect this collapses.

    Spec backlink: state/dispatch-briefs/2026-08-22-warm-engine-and-door-
    install-from-published-root/C6.md.

    PLACEMENT (this chunk's brief): verified UNCONDITIONALLY, never gated
    on `offer_warm_opt_in`'s warmth toggle. A door that falls through
    correctly when no server is resident is itself a correct outcome —
    coupling the verification to the toggle would mean flipping warmth on
    later leaves the box doorless with no signal at all. Skipped only under
    `--register-only`, same footing as `install_bin_forwarders` (its own
    caller in `main()` already gates on that flag).

    ENGINE ROOT is `coordinator_core.install.engine_root_for_install`'s
    resolved answer (C1) — never `agent_klabauter_root_resolved`/`repo_root`, which
    may not host a warm server or a door build against (the
    live checkout is unstamped).

    AC12 (peer-filed sun_path bug): before verifying, computes the
    resulting socket path's byte length the same way
    `coordinator_core.warm.election.socket_path` does (reused, not
    re-derived — `election.socket_path` and `breadcrumb._runtime_base`
    remain the only answer for where things live) and reports a distinct
    ADVISORY naming the `SUN_PATH_MAX_BYTES` budget and the actual byte
    count when it will not fit, rather than verifying a door that can
    never connect and letting that present as an unexplained fall-through
    (`coordinator_core.warm.client._record_permanent_preamble_failure`
    already classifies `SocketPathTooLongError` this way for the dispatch
    path; this is the same classification, install-time).

    VERIFICATION (AC5, eng-director F5): `coordinator_core.install.
    door_route_signal.read_door_route` invokes the installed door for a
    real op and reads back its recorded `route` from telemetry — `warm_
    server` is the only PASS-worthy outcome, `in_process` proves a genuine
    fall-through, and `unresolved` is never trusted as "fall-through
    occurred" on its own (the sink can be silently inert — kill switch,
    unresolvable git common dir, unwritable disk). Before trusting an
    `unresolved`/non-`warm_server` result, this step runs `run_cold_
    control_invocation` — a known-cold invocation bypassing the door and
    the warm server entirely — anchored explicitly to THIS parameter's
    `repo_root` (the agent-klabauter checkout) rather than the executing process's
    ambient `Path.cwd()` (eng-director F5, the C6 half): `Path.cwd()` in
    the install context may not be the repo whose sink `door_route_signal`
    reads, so `repo_root` is threaded through explicitly to both the
    control invocation's dispatch envelope and the read that checks it,
    guaranteeing the write and the read land in the same file. A control
    invocation that ALSO comes back unresolved reports `discriminator_
    unavailable` explicitly — a distinct outcome from both a genuine PASS
    and a genuine fall-through, never folded into either.

    Best-effort by construction, mirroring every other advisory step in
    this chain: no failure here aborts the rest of `main()`.
    """
    print()
    print("--- Install: warm-engine door (coordinator-invoke) ---")

    try:
        from coordinator_core.install.engine_root_for_install import (
            resolve_engine_root_for_install,
        )
    except Exception as exc:  # noqa: BLE001 — never fail an install on an import
        print(f"[ADVISORY] door not installed (engine_root_for_install import failed: {exc!r}).", file=sys.stderr)
        return

    resolved = resolve_engine_root_for_install()
    if resolved.kind == "none" or resolved.root is None:
        print("[ADVISORY] door not installed — no published engine root resolved.", file=sys.stderr)
        print(f"  {resolved.remediation}", file=sys.stderr)
        return
    engine_root = resolved.root

    # AC12: sun_path budget check BEFORE installing or verifying — a
    # too-long socket path presents identically to a fall-through from the
    # sink alone (door_route_signal module docstring's AC12 note), so this
    # runs first and reports its own distinct advisory rather than folding
    # into "fell through" or "unresolved".
    try:
        from coordinator_core.warm.election import (
            SUN_PATH_MAX_BYTES,
            SocketPathTooLongError,
            socket_path,
        )
        from coordinator_core.warm.skew import compute_client_token
    except Exception as exc:  # noqa: BLE001
        print(f"[ADVISORY] door sun_path budget check not attempted (import failed: {exc!r}).", file=sys.stderr)
    else:
        try:
            token = compute_client_token(engine_root)
            socket_path(token, engine_clone=engine_root)
        except SocketPathTooLongError as exc:
            print(f"[ADVISORY] door socket path exceeds the {SUN_PATH_MAX_BYTES}-byte sun_path budget: {exc}", file=sys.stderr)
            print("  Use a shorter private runtime base for both setup and the door "
                  "(normally $HOME/.cache on POSIX). For a disposable profile, choose a shorter home "
                  "and rerun python3 scripts/setup.py.", file=sys.stderr)
            return
        except Exception as exc:  # noqa: BLE001 — best-effort budget probe
            print(f"[ADVISORY] door sun_path budget check failed ({exc!r}) — continuing.", file=sys.stderr)

    try:
        from coordinator_core._settings_home import settings_home
        from coordinator_core.install import door_install
    except Exception as exc:  # noqa: BLE001
        print(f"[ADVISORY] door not verified (door_install import failed: {exc!r}).", file=sys.stderr)
        return

    bin_dst = settings_home() / "bin"

    # ONE BUILD SITE (ledger item 6 / F-019 residue, this chunk's brief):
    # `install_bin_forwarders` (called first, `main()`'s load-bearing
    # ordering) already built and installed the door as a side effect of
    # `coordinator_core.install.substrate`'s 363-name door-eligible cutover
    # loop, which `coordinator-invoke` is itself a member of. Building it
    # AGAIN here used to land a second, independently-built inode at the
    # bare name moments after the first one had already been hardlinked to
    # by every other door-eligible forwarder -- the exact "1 of 374 images
    # a build behind" defect this collapse fixes. This step therefore builds
    # only to repair a stale image (below); it uses `door_install.is_door_installed` to confirm the
    # artifact `install_bin_forwarders` already produced is there, and
    # reports an ADVISORY (no build attempted here, on either platform) if
    # it is not -- e.g. `install_bin_forwarders` bailed on an unrelated
    # precondition (coordinator-claude root/plugin resolution) before its
    # subprocess ever reached the door-eligible loop.
    if not door_install.is_door_installed(bin_dst):
        print(f"[door-install] staged door artifacts missing at {bin_dst} -- rebuilding")
        try:
            door_install.install_door(bin_dst, engine_root, check_only=False)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- a failed compile exits via SystemExit
            print(f"[ADVISORY] missing door rebuild failed ({exc!r}).", file=sys.stderr)
    if not door_install.is_door_installed(bin_dst):
        build_failure = door_install.latest_door_build_failure()
        if build_failure:
            print(f"[FAILED] {build_failure}", file=sys.stderr)
        print(
            f"[ADVISORY] door not installed at {bin_dst} -- install_bin_forwarders (this chunk's "
            "sole build site) did not land it, so no verification was attempted.",
            file=sys.stderr,
        )
        print(
            "  Remediation: re-run: python3 -m coordinator_core.install.substrate --setup-only "
            "(same env install_bin_forwarders uses), then re-run: python3 scripts/setup.py",
            file=sys.stderr,
        )
        return
    dest = bin_dst / door_install.DOOR_INSTALLED_NAME

    _rebuild_stale_door(door_install, bin_dst, engine_root)

    # Best-effort: a failure here must never un-succeed a door install that
    # already landed (mirrors every other step in this function).
    try:
        for removed in door_install.claim_bare_name(bin_dst):
            print(f"[door-install] removed shadowing sibling {removed}")
    except Exception as exc:  # noqa: BLE001
        print(f"[ADVISORY] shadowing-sibling cleanup failed unexpectedly ({exc!r}) -- continuing.", file=sys.stderr)

    try:
        from coordinator_core.install.door_route_signal import (
            DISCRIMINATOR_UNAVAILABLE,
            IN_PROCESS,
            UNRESOLVED,
            WARM_SERVER,
            read_door_route,
            run_cold_control_invocation,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[ADVISORY] door route verification not attempted (import failed: {exc!r}).", file=sys.stderr)
        return

    op = "ping"
    # `repo_root` here (the agent-klabauter checkout), NOT `engine_root` (the
    # published mirror): the door's telemetry row is envelope-anchored to
    # the CALLER's git common dir (`op_latency._write_entry` resolves
    # `repo_key` from the dispatch envelope's origin worktree), never to
    # the engine root the dispatched op happens to run from. Reading with
    # `engine_root` reads the wrong sink and reports a live PASS as
    # `discriminator_unavailable` — see `run_cold_control_invocation`
    # below, which already anchors to `repo_root` for the same reason.
    door_result = read_door_route(dest, op, repo_root=repo_root)

    if door_result.route == WARM_SERVER:
        print(f"PASS [door] {op} routed through the warm server (route={WARM_SERVER}).")
        return

    # Not a genuine PASS. Before reporting a fall-through, rule out a
    # silently inert discriminator via a known-cold control invocation —
    # anchored to `repo_root` (the agent-klabauter checkout) explicitly, never
    # ambient `Path.cwd()` (eng-director F5, C6 half).
    control = run_cold_control_invocation(op, repo_root=repo_root)
    if control.route == UNRESOLVED:
        from coordinator_core.install.door_route_signal import diagnose_inert_sink

        cause, remedy = diagnose_inert_sink(repo_root, control)
        print(f"[ADVISORY] door route {DISCRIMINATOR_UNAVAILABLE} — telemetry sink is inert: {cause}.", file=sys.stderr)
        if remedy:
            print(f"  Remediation (then re-run python3 scripts/setup.py): {remedy}", file=sys.stderr)
        return

    if door_result.route == IN_PROCESS:
        print(
            f"[ADVISORY] door installed but fell through to the cold entrypoint (route={IN_PROCESS}) — "
            "no warm server served this verification ping.",
            file=sys.stderr,
        )
        return

    print(
        f"[ADVISORY] door route {UNRESOLVED} — no matching telemetry row found for the verification ping.",
        file=sys.stderr,
    )


def install_native_engine(args: Args) -> None:
    """Best-effort: without a checked native engine the door leaves every op to the Python engine."""
    print()
    print("--- Install: native engine ---")
    try:
        from coordinator_core._settings_home import settings_home
        from coordinator_core.install import native_engine
        from coordinator_core.install.engine_root_for_install import resolve_engine_root_for_install

        root = resolve_engine_root_for_install().root
        if root is None:
            print("[ADVISORY] native engine not installed: no published engine root resolved.", file=sys.stderr)
            return
        print(f"PASS [native] {native_engine.install(root, settings_home(), args.native_programs)}")
    except Exception as exc:  # noqa: BLE001 -- the Python engine answers either way
        print(f"[ADVISORY] native engine not in use: {exc}", file=sys.stderr)


def install_bin_forwarders(repo_root: Path, engine_py: str, agent_klabauter_root_resolved: Path, args: Args) -> bool:
    """Best-effort install-chain step: lands the `<settings-home>/bin`
    agent-helper forwarders (`coordinator_core.install.substrate`'s
    `_install_bin_resolvers` leg) via that module's own `--setup-only` CLI
    mode.

    Root-cause fix, 2026-08-07 (`check-auto-memory-drained` un-runnable at
    its documented settings-home invocation): this script's Responsibilities
    1-6 never included the bin-forwarder install at all -- Responsibility 5
    (health probe) reads `bin/agent-klabauter-doctor-probe.py` but never WRITES the
    forwarder set, and `_install_bin_resolvers` (substrate.py) was reached
    ONLY by the separate `install-maximalist` chain (`/coordinator:setup`).
    A box whose only "reinstall" has ever been `scripts/setup.py` therefore
    never gets `coordinator/bin/*` forwarded into settings-home/bin at all --
    any correctly-declared entry there, not just this one file. Confirmed
    live: `check-auto-memory-drained.py` (added 2026-07-31, `4123af7d4`) was
    absent from settings-home/bin despite `python3 scripts/setup.py
    --i-am-agent` having been run same-day per
    `state/audits/2026-08-07-agent-klabauter-install-dogfood-friction.md` line 14; the
    two forwarders that WERE present (`lessons-outbox-drain`,
    `probe-memory-headroom`) both predate that gap (added 2026-07-22 bulk
    adoption, `8a28a6cac`) and are residue of an earlier `install-maximalist`
    run, not evidence this script ever reached the leg.

    `--setup-only` (substrate.py's own CLI flag, previously wired to nothing
    but `install-maximalist`'s full `run(setup_only=False, ...)` call) is the
    right-sized leg here: it lands the machine-local + bin-resolver substrate
    (Steps 1-3, whoami, seed-wikis) and explicitly skips the
    heavier fnm/Windows-machine-env steps (`_fnm_step`, `_windows_health_steps`)
    that belong to the full maximalist chain, not this standalone installer's
    scope (see module docstring's Negative-spec on `--with-test-deps` for the
    same "engine, not the dev loop" boundary).

    Best-effort/advisory, mirroring `run_health_probe`'s shape: a
    substrate failure here must not abort the rest of setup (the same
    reasoning as that function's own docstring), and this whole step is
    skipped under `--register-only` (no coordinator-claude/plugin-root
    resolution attempted in that mode, matching the other post-registration
    steps it sits beside in `main`).

    Returns True when the forwarder writer itself failed (could not spawn, or
    exited non-zero). `install_verify_settings_home` needs it: its presence
    check passes on a name the writer FAILED to refresh whenever an older
    image still sits at that path.
    """
    print()
    print("--- Install: settings-home bin/ forwarders (coordinator/bin/*) ---")

    coord_path, coord_source = _resolve_coordinator_claude_root(repo_root, args)
    if coord_source.is_publish_mirror_rejected:
        print("[ADVISORY] coordinator-claude root resolved to a publish mirror — skipping bin-forwarder install.", file=sys.stderr)
        return False
    plugin_root = _resolve_plugin_root_for_machine_local(coord_path)
    if plugin_root is None or not (plugin_root / "templates").is_dir():
        print(
            f"[ADVISORY] coordinator-claude plugin root not resolvable from {coord_path} "
            "(no templates/ dir) — skipping bin-forwarder install.",
            file=sys.stderr,
        )
        return False

    env = dict(os.environ)
    env["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
    # BOTH names, same value, for the duration of the rename window. Exporting
    # only the retired name hands every child an environment where the variable
    # IS set and the new readers have stopped reading it -- a resolution failure
    # several rungs downstream rather than at the pin. Requested by coordinator-content-repo-em
    # 2026-08-20: their PM ruled that DoE drops its AGENT_KLABAUTER_ROOT fallback, and
    # this dual export is what makes that removal safe rather than breaking
    # every DoE process launched through this forwarder.
    env["AGENT_KLABAUTER_ROOT"] = str(agent_klabauter_root_resolved)
    env["COORDINATOR_ENGINE_ROOT"] = str(agent_klabauter_root_resolved)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    # Mirror
    # run_health_probe's try/except-around-subprocess.run shape so a
    # child-spawn failure (transient engine_py unavailability, OSError/
    # PermissionError, a locked/broken interpreter path on Windows)
    # downgrades to an ADVISORY like every other failure branch in this
    # function, instead of propagating and aborting the rest of setup.
    try:
        substrate_argv = [engine_py, "-m", "coordinator_core.install.substrate", "--setup-only"]
        proc = subprocess.run(
            substrate_argv,
            cwd=str(agent_klabauter_root_resolved),
            env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            **_NO_CONSOLE,
        )
    except OSError as exc:
        print(
            f"[ADVISORY] settings-home bin/ forwarder install could not even be spawned ({exc}) — "
            "some coordinator/bin/ CLIs may be unreachable at their documented settings-home path.",
            file=sys.stderr,
        )
        print(f"  Re-run manually: {engine_py} -m coordinator_core.install.substrate --setup-only "
              f"(CLAUDE_PLUGIN_ROOT={plugin_root})", file=sys.stderr)
        return True
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if not args.agent_mode and output:
        print(output)
    if proc.returncode != 0:
        print(
            "[ADVISORY] settings-home bin/ forwarder install reported a non-zero exit — "
            "some coordinator/bin/ CLIs may be unreachable at their documented settings-home path.",
            file=sys.stderr,
        )
        # Agent mode hides the child's ~500-line log, which also hid the only
        # statement of WHY it failed; the tail of stderr carries the error.
        if args.agent_mode:
            for line in (proc.stderr or "").strip().splitlines()[-15:]:
                print(f"  | {line}", file=sys.stderr)
        print(f"  Re-run manually: {engine_py} -m coordinator_core.install.substrate --setup-only "
              f"(CLAUDE_PLUGIN_ROOT={plugin_root})", file=sys.stderr)
        # Non-fatal: setup must still complete even if this step failed.
        return True

    # A 0 exit code alone
    # doesn't prove a forwarder actually landed on disk (the exact
    # "verifier reporting success while looking at nothing" shape this
    # commit exists to fix); cheaply confirm settings-home/bin actually
    # received at least one forwarder rather than trusting the child's exit
    # code unconditionally.
    try:
        from coordinator_core._settings_home import settings_home

        bin_dir = settings_home() / "bin"
        landed = bin_dir.is_dir() and any(bin_dir.iterdir())
    except Exception:
        landed = None
    if landed is False:
        print(
            "[ADVISORY] settings-home bin/ forwarder install exited 0 but "
            f"{bin_dir} is empty or missing — no coordinator/bin/ CLIs appear "
            "to have landed.",
            file=sys.stderr,
        )
        print(f"  Re-run manually: {engine_py} -m coordinator_core.install.substrate --setup-only "
              f"(CLAUDE_PLUGIN_ROOT={plugin_root})", file=sys.stderr)
        return True
    _note_change("forwarders", "bin-forwarder install ran (missing or stale members restored)")
    return False


def _derive_identity_hints(repo_root: Path) -> dict[str, str]:
    """Best-effort, non-interactive derivation of hints for the generated
    `.percolate-identity` template: the operator's git `user.name`, the
    GitHub org slug parsed from the `origin` remote URL, and this machine's
    hostname slug. Any hint that cannot be derived falls back to an explicit
    placeholder token (`YOUR_NAME_HERE` etc.) rather than an empty string, so
    the generated template never silently ships a blank pattern.

    Never raises: every probe is best-effort and swallows its own failure,
    since a broken git config or an unresolvable hostname must not block the
    rest of setup."""
    hints = {
        "author_name": "YOUR_NAME_HERE",
        "org_slug": "your-github-org",
        "hostname_slug": "your-machine-hostname",
    }

    try:
        proc = subprocess.run(
            ["git", "config", "--get", "user.name"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            **_NO_CONSOLE,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            hints["author_name"] = proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass

    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            **_NO_CONSOLE,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            m = re.search(r"[:/]([A-Za-z0-9_.-]+)/[A-Za-z0-9_.-]+?(?:\.git)?/?$", proc.stdout.strip())
            if m:
                hints["org_slug"] = m.group(1)
    except (OSError, subprocess.TimeoutExpired):
        pass

    try:
        import socket

        host = socket.gethostname().strip()
        if host:
            hints["hostname_slug"] = re.sub(r"[^A-Za-z0-9_-]", "-", host.split(".")[0].lower())
    except OSError:
        pass

    return hints


def _percolate_identity_template(hints: dict[str, str]) -> str:
    """Render the `.percolate-identity` template body.

    Mirrors the pinned shape sourced by `publish.sh` at startup
    (`PERSONAL_EXPECTED_PATTERNS` / `PERSONAL_REVIEW_PATTERNS` /
    `PERSONAL_ALLOW_TOKENS` bash arrays) — GENERATED per machine from
    best-effort hints, never shipped as tracked config: this file's entire
    purpose is to hold the operator's real identity values as INPUT to
    depersonalization, so committing a populated copy would publish exactly
    the strings it exists to scrub.

    Spec backlink: pln-agent-klabauter-oss-release-e-50bd5d § C12
    """
    return (
        "#!/bin/bash\n"
        "# .percolate-identity — per-operator identity tokens for publish.sh audit.\n"
        "# GENERATED by scripts/setup.py — gitignored, machine-specific. Sourced by\n"
        "# publish.sh at startup.\n"
        "#\n"
        "# EDIT ME: entries below are best-effort derived (git config / hostname) or\n"
        "# placeholder-shaped where derivation was not possible non-interactively.\n"
        "# Review every array before trusting a publish audit against it.\n"
        "\n"
        "# Tokens the audit SKIPS (expected, legit) — e.g. author name + org slug for\n"
        "# intentional attribution.\n"
        "PERSONAL_EXPECTED_PATTERNS=(\n"
        f"  '{hints['author_name']}'\n"
        f"  '{hints['org_slug']}'\n"
        ")\n"
        "\n"
        "# Patterns the audit FLAGS for review — machine-runtime identity that must\n"
        "# not ship. Add every machine slug, custom hostname, or local-only token you\n"
        "# use.\n"
        "PERSONAL_REVIEW_PATTERNS=(\n"
        f"  '\\b{hints['hostname_slug']}\\b'\n"
        ")\n"
        "\n"
        "# Allow-forms for the bare-identifier scan: legit KEEP shapes containing your\n"
        "# org slug (public org/repo slugs, install URLs).\n"
        "PERSONAL_ALLOW_TOKENS=(\n"
        f"  '{hints['org_slug']}'\n"
        ")\n"
    )


def ensure_percolate_identity(settings_home_path: Path, repo_root: Path) -> tuple[Path, str]:
    """Idempotent generator: create `<settings-home>/.percolate-identity` from
    a derived template when absent. NEVER overwrites an existing file — it
    may hold the operator's reviewed, hand-edited identity-audit config, and
    clobbering it on a re-run would silently discard that review.

    Returns (path, "created"|"exists").
    """
    target = settings_home_path / ".percolate-identity"
    if target.exists():
        return target, "exists"
    hints = _derive_identity_hints(repo_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_percolate_identity_template(hints), encoding="utf-8", newline="\n")
    return target, "created"


def install_precompiled_bytecode(agent_klabauter_root_resolved: Path, args: Args) -> None:
    """Best-effort install-chain step: byte-compiles `coordinator_core` so the
    first invocation after install does not pay compilation cost cold.

    Root-cause fix, 2026-09-20 (a breach on a cloud container). This
    step existed only in the maximalist chain (`/coordinator:setup`,
    `coordinator_core.install.maximalist` Step 6b) — never in THIS
    standalone installer, which is what a cloud dispatch container actually
    runs. A tree installed that way carries no `__pycache__`, so every cold
    invocation compiles the whole import graph before doing any work.

    Measured, not assumed: `state/audits/doe-script-arrivals/W2-C9.yaml`
    recorded `mise-prep-run` at 627ms on a 4-core Linux container against a
    200ms bar, versus 22.5ms on macOS. Reproduced here by holding everything
    else equal and varying only the bytecode cache — same CLI, same box:
    106ms with `__pycache__` present, 415ms with an empty one, a 3.9x factor
    on 24 cores that comfortably reaches the container's figure on 4. Import
    weight was the secondary term, not the dominant one.

    Same failure shape as this file's own `install_bin_forwarders` docstring
    records: a step the maximalist chain has and the standalone installer
    lacks, so a box whose only "install" is `scripts/setup.py` silently never
    gets it. Advisory, never fatal — a compile failure must not abort an
    otherwise working install — and skipped under `--check`/`--register-only`
    alongside the other post-registration steps.
    """
    print()
    print("--- Install: precompile coordinator_core bytecode ---")

    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    try:
        from coordinator_core.install.maximalist import (
            _compileall_interpreters,
            _run_compileall,
        )
    except ImportError as exc:
        print(f"[ADVISORY] cannot import the compileall leg — skipping precompile: {exc}", file=sys.stderr)
        return

    pkg_root = agent_klabauter_root_resolved / "coordinator_core"
    if not pkg_root.is_dir():
        print(f"[ADVISORY] {pkg_root} not found — skipping precompile.", file=sys.stderr)
        return

    try:
        interpreters = _compileall_interpreters()
    except (ImportError, OSError) as exc:
        print(f"[ADVISORY] could not resolve a precompile interpreter: {exc}", file=sys.stderr)
        return
    if not interpreters:
        print("[ADVISORY] no interpreter resolved to precompile under — skipping.", file=sys.stderr)
        return

    for interp in interpreters:
        try:
            proc = _run_compileall(interp, pkg_root)
        except (subprocess.TimeoutExpired, OSError) as exc:
            print(f"[ADVISORY] precompile failed under {interp} — continuing: {exc}", file=sys.stderr)
            continue
        if proc.returncode != 0:
            print(
                f"[ADVISORY] precompile failed under {interp} (exit {proc.returncode}) — continuing: "
                f"{(proc.stderr or '').strip()[:200]}",
                file=sys.stderr,
            )
            continue
        print(f"PASS [precompile] {pkg_root} byte-compiled under {interp}.")


def install_percolate_identity(repo_root: Path, agent_klabauter_root_resolved: Path) -> None:
    """Best-effort install-chain step: generates the settings-home
    `.percolate-identity` publish-audit config on a fresh machine, where it
    would otherwise be absent entirely (DR-046) — a clean install cannot run
    `publish.sh` without it. Non-fatal by design, mirroring
    `run_health_probe`'s ADVISORY shape.
    """
    print()
    print("--- Install: .percolate-identity (publish audit config) ---")

    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core._settings_home import settings_home
    from coordinator_core import machine_profile as _mp

    # Publishing is author-only: a consumer box never runs publish, so a PASS here would be noise.
    if _mp.machine_profile() == "consumer":
        print("SKIP [percolate-identity] consumer machine_profile: publish-audit config is author-only.")
        return

    try:
        settings_home_path = settings_home()
    except RuntimeError as exc:
        print(f"[ADVISORY] cannot resolve settings-home — skipping .percolate-identity: {exc}", file=sys.stderr)
        return

    try:
        path, status = ensure_percolate_identity(settings_home_path, repo_root)
    except OSError as exc:
        print(f"[ADVISORY] could not write .percolate-identity: {exc}", file=sys.stderr)
        return

    if status == "created":
        print(f"PASS [percolate-identity] created template at {path} — edit before running publish.")
    else:
        print(f"PASS [percolate-identity] already exists at {path} — left untouched.")


def install_global_doctrine_files(repo_root: Path, agent_klabauter_root_resolved: Path, args: Args) -> None:
    """Best-effort install-chain step: copy the coordinator-claude sibling's
    `templates/global-doctrine/CLAUDE.md` and `templates/global-doctrine/
    rules/*.md` into `~/.claude/CLAUDE.md` and `~/.claude/rules/`, copying IN
    only what is absent — never overwriting an existing file. The sole
    deletion is the retired rule names (`RETIRED_RULE_NAMES`), which
    `install_global_doctrine` prunes from `~/.claude/rules/`.

    Same failure shape as `install_precompiled_bytecode`'s docstring: this
    leg has always run inside the `coordinator_core.install.maximalist`
    chain (`/coordinator:install`, Step 3.5b.3) but a cloud dispatch
    container's actual install path is THIS standalone script (T74: the
    trampoline that used to invoke maximalist.py directly from
    `cloud_setup.py` is gone), so without this call site a cloud-provisioned
    box's `~/.claude` never gets the global doctrine/rules deposited at all.
    ADVISORY, non-fatal — mirrors `install_percolate_identity`'s shape; the
    logic itself lives in `coordinator_core.install.maximalist` and is
    imported, not duplicated, matching `install_precompiled_bytecode`'s
    precedent for reusing a maximalist-chain leg from here.
    """
    print()
    print("--- Install: ~/.claude/CLAUDE.md + rules/*.md (global doctrine, copy-if-absent; retired rules pruned) ---")

    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    try:
        from coordinator_core.install.maximalist import install_global_doctrine
        from coordinator_core.install._shared import RequireHomeError, require_home
    except ImportError as exc:
        print(f"[ADVISORY] cannot import the global-doctrine leg — skipping: {exc}", file=sys.stderr)
        return

    coord_path, coord_resolution = _resolve_coordinator_claude_root(repo_root, args)
    if coord_resolution.is_unresolved or not _looks_like_coordinator_claude_source(coord_path):
        print(
            f"[ADVISORY] no coordinator-claude source resolved at {coord_path} "
            f"({coord_resolution.display}) — skipping global-doctrine copy.",
            file=sys.stderr,
        )
        return
    # Same two shapes `_looks_like_coordinator_claude_source` already
    # distinguished: a DoE dev-clone houses the plugin (and its `templates/`)
    # under a `coordinator/` subdir; the OSS mirror shape has it at its own
    # root.
    coord_root = coord_path / "coordinator" if (coord_path / "coordinator").is_dir() else coord_path

    try:
        claude_home_dir = require_home("install-global-doctrine")
    except RequireHomeError as exc:
        print(f"[ADVISORY] cannot resolve home directory — skipping global-doctrine copy: {exc}", file=sys.stderr)
        return

    try:
        claude_md_created, rules_created = install_global_doctrine(str(coord_root), claude_home_dir, check_only=False)
    except OSError as exc:
        print(f"[ADVISORY] could not write global doctrine/rules: {exc}", file=sys.stderr)
        return

    if claude_md_created or rules_created:
        _note_change(
            "global-doctrine",
            "created " + ", ".join(
                (["~/.claude/CLAUDE.md"] if claude_md_created else [])
                + [f"~/.claude/rules/{name}" for name in rules_created]
            ),
        )
    if claude_md_created:
        print("PASS [global-doctrine] created ~/.claude/CLAUDE.md")
    else:
        print("PASS [global-doctrine] ~/.claude/CLAUDE.md already exists — left untouched.")
    if rules_created:
        print(f"PASS [global-doctrine] created rules/{{{', '.join(rules_created)}}}")
    else:
        print("PASS [global-doctrine] no new rules/*.md to add.")


def install_machine_identity(repo_root: Path, agent_klabauter_root_resolved: Path, args: Args) -> None:
    """Best-effort install-chain step: resolve `coordinator.machine_slug` /
    `coordinator.contributor_slug` ONCE at install time and write them to the
    machine-local registry — "pay the find-out-where-we-are tax once" (PM
    directive, 2026-08-05 de-bash spawn-amplification hardening) so
    `coordinator_core.machine_resolver.compute_machine`/`compute_contributor`
    can serve a local registry read at runtime instead of a `git config
    user.email` subprocess spawn on the session-start / daily-branch /
    commit-ceremony hot path.

    ADVISORY, non-fatal (mirrors
    `install_percolate_identity`'s shape) — a missing machine-local CLI, or a
    value that cannot be resolved live yet (no git identity configured),
    must fall through to `machine_resolver`'s own live-resolution fallback at
    runtime; this function deliberately WRITES NOTHING in that case rather
    than a wrong-but-confident placeholder (an "unknown" live-resolution
    result is skipped, never persisted as if it were real). Idempotent:
    re-running just re-sets the same key(s) to the freshly-resolved live
    value(s) — `machine-local set` has no accumulation/duplication mode to
    guard against.
    """
    print()
    print("--- Install: coordinator.machine_slug / coordinator.contributor_slug (identity registry) ---")

    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core import machine_resolver
    from coordinator_core.install._shared import resolve_machine_local_cli

    coord_path, _ = _resolve_coordinator_claude_root(repo_root, args)
    plugin_root = _resolve_plugin_root_for_machine_local(coord_path)
    machine_local_argv = resolve_machine_local_cli(str(plugin_root) if plugin_root else None)
    if machine_local_argv is None:
        print("[ADVISORY] machine-local not found — skipping identity registry population.")
        print("  compute_machine()/compute_contributor() will fall back to live resolution")
        print("  (hostname / git config user.email) at runtime instead.")
        return

    for key, value in (
        ("coordinator.machine_slug", machine_resolver.compute_machine_live()),
        ("coordinator.contributor_slug", machine_resolver.compute_contributor_live()),
    ):
        if not value or value == "unknown":
            missing = (
                "no hostname resolved"
                if key.endswith("machine_slug")
                else "git user.email is unset (git config --global user.email <you>)"
            )
            print(f"[ADVISORY] {key} — left unset: {missing}; runtime live-fallback applies.")
            continue
        proc = machine_local_spawn.run_bounded(machine_local_argv + ["set", key, value])
        if proc is None:
            print(f"[ADVISORY] '{key}' registry write failed to launch or outlived its ceiling.", file=sys.stderr)
            print("  Runtime will fall back to live resolution instead.", file=sys.stderr)
            continue
        if proc.returncode != 0:
            print(f"[ADVISORY] '{key}' registry write failed (exit {proc.returncode}).", file=sys.stderr)
            print("  Runtime will fall back to live resolution instead.", file=sys.stderr)
            continue
        print(f"PASS [identity] {key} = {value}")


def _register_with_elevation_hint(register, repo_root: Path, label: str) -> bool:
    """Run a schtasks-backed `register(repo_root)`, replaying its output; when it was
    refused with "Access is denied", add the elevation hint. Advisory, never raises."""
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ok = register(repo_root)
    text = buf.getvalue()
    if text:
        sys.stdout.write(text)
    if not ok and "access is denied" in text.lower():
        print(
            f"[ADVISORY] {label} job needs elevation: re-run `python3 {Path(__file__).resolve()}` "
            "from an Administrator terminal to register it. Everything else is installed."
        )
    return ok


def _announce_background_jobs() -> None:
    """Name the background jobs before they are registered, with the per-OS mechanism and the removal command."""
    if sys.platform == "win32":
        how = "Task Scheduler tasks"
    elif sys.platform == "darwin":
        how = "launchd LaunchAgents"
    else:
        how = "systemd user timers"
    print()
    print(f"NOTICE: registering three background jobs ({how}): host-sampler (every 20m), pruner (every 15m), "
          "subscription-allowance (every 20m).")
    print("  Remove the pruner: python3 scripts/setup.py --uninstall-pruner")


def install_host_sampler_task(repo_root: Path, agent_klabauter_root_resolved: Path) -> None:
    """Install-chain step: register the Windows Task Scheduler entry that
    fires ``coordinator_core.telemetry.host_sampler`` on a fixed cadence.

    ADVISORY, non-fatal (mirrors
    `install_percolate_identity`/`install_machine_identity`'s shape) — a
    non-Windows host, an unavailable `schtasks.exe`, or a registration
    failure must fall through to a printed [ADVISORY], never fail the
    install. See `coordinator_core.install.host_sampler_scheduler` for the
    registration mechanism, why it must survive an engine death, and the
    open shell-out-carve-out question this site raises (schtasks.exe is not
    yet a named class in docs/reference/shell-out-carve-outs.md).

    Idempotent: `register_host_sampler_task` uses `schtasks /Create ... /F`,
    which overwrites an existing task of the same name in place rather than
    duplicating it.
    """
    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core.install.host_sampler_scheduler import (
        register_host_sampler_task,
    )
    from coordinator_core.install.install_root_scope import (
        redirected_install_reason,
        unregistered_clone_reason,
    )

    if redirected_install_reason() is None:
        unregistered = unregistered_clone_reason(repo_root)
        if unregistered is not None:
            print(
                f"[ADVISORY] host-sampler job not registered: {unregistered} "
                "(machine-global job belongs to the registered clone)"
            )
            return

    if _register_with_elevation_hint(register_host_sampler_task, repo_root, "host-sampler"):
        _note_change("host-sampler", "host-resource sampler scheduled job registered or refreshed")


def install_pruner_task(repo_root: Path, agent_klabauter_root_resolved: Path) -> None:
    """Install-chain step: register the periodic scratch-hygiene and emitted-output
    pruner job (launchd / schtasks / systemd-user). ADVISORY, non-fatal, idempotent;
    skips under a redirected install or an unregistered clone, as the sampler does."""
    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core.install.install_root_scope import (
        redirected_install_reason,
        unregistered_clone_reason,
    )
    from coordinator_core.install.pruner_scheduler import register_pruner_task

    if redirected_install_reason() is None:
        unregistered = unregistered_clone_reason(repo_root)
        if unregistered is not None:
            print(
                f"[ADVISORY] pruner job not registered: {unregistered} "
                "(machine-global job belongs to the registered clone)"
            )
            return

    if _register_with_elevation_hint(register_pruner_task, repo_root, "pruner"):
        _note_change("pruner", "periodic scratch-hygiene pruner scheduled job registered or refreshed")


def install_allowance_job(repo_root: Path, agent_klabauter_root_resolved: Path) -> None:
    """Install-chain step: put the subscription-allowance program in place and register its periodic sample.
    ADVISORY, non-fatal, idempotent; skips under a redirected install or an unregistered clone, as the pruner does."""
    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core.install.allowance_scheduler import register_allowance_job
    from coordinator_core.install.install_root_scope import (
        redirected_install_reason,
        unregistered_clone_reason,
    )

    if redirected_install_reason() is None:
        unregistered = unregistered_clone_reason(repo_root)
        if unregistered is not None:
            print(
                f"[ADVISORY] subscription-allowance job not registered: {unregistered} "
                "(machine-global job belongs to the registered clone)"
            )
            return

    if _register_with_elevation_hint(register_allowance_job, repo_root, "subscription-allowance"):
        _note_change("subscription-allowance", "subscription allowance sampler installed and scheduled")


def uninstall_pruner_task(repo_root: Path) -> int:
    """Uninstall leg: remove the periodic pruner job. An absent job is success; a
    genuine removal failure exits 1."""
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from coordinator_core.install.pruner_scheduler import unregister_pruner_task

    if unregister_pruner_task():
        print("PASS [pruner] periodic pruner job removed (or already absent)")
        return 0
    print("FAIL [pruner] periodic pruner job could not be removed", file=sys.stderr)
    return 1


def uninstall_engine(repo_root: Path, uninstall_argv: list[str]) -> int:
    """Full engine uninstall: routes to ``uninstall_legs.orchestrate_uninstall`` with the argv that
    followed ``--uninstall``."""
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from coordinator_core.install.uninstall_legs import orchestrate_uninstall

    home = _home_before_migration()
    rc = orchestrate_uninstall(uninstall_argv)
    if rc == 0 and not {"--dry-run", "-h", "--help"}.intersection(uninstall_argv):
        from coordinator_core.install import installed_source

        installed_source.forget(home)
    return rc


def migrate_legacy_settings_home_step() -> None:
    """Move a legacy-only or both-present settings home to the new name before anything resolves `settings_home()`.

    Skipped when COORDINATOR_SETTINGS_HOME names a path that is neither default directory."""
    from coordinator_core._settings_home import (
        LEGACY_SETTINGS_DIR_NAME,
        SETTINGS_DIR_NAME,
        migrate_legacy_settings_home,
    )

    try:
        base = Path(os.environ.get("CLAUDE_HOME") or Path.home())
    except RuntimeError as exc:
        print(f"[ADVISORY] settings-home migration skipped: {exc}", file=sys.stderr)
        return
    env = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if env:
        norm = os.path.normcase(os.path.normpath(env))
        defaults = {os.path.normcase(os.path.normpath(str(base / n))) for n in (SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME)}
        if norm not in defaults:
            return
    try:
        res = migrate_legacy_settings_home(base)
    except OSError as exc:
        print(f"FAIL [settings-home] migration failed: {exc}", file=sys.stderr)
        return
    if res["action"] != "none":
        tail = f"; legacy content kept at {res['retired_to']}" if res["retired_to"] else ""
        print(f"MIGRATED [settings-home] {res['state']}: {base / LEGACY_SETTINGS_DIR_NAME} -> {base / SETTINGS_DIR_NAME}{tail}")
        _note_change("settings-home", f"{res['action']} ({base / SETTINGS_DIR_NAME}){tail}")
    if res.get("link_error"):
        print(f"WARN [settings-home] compat link at {base / LEGACY_SETTINGS_DIR_NAME} failed: {res['link_error']}", file=sys.stderr)


def journal_settings_home_step(agent_klabauter_root_resolved: Path, created: Optional[Path]) -> None:
    """Journal what the fresh-box step created. Trap: call only after the run's journal reset, which drops earlier rows."""
    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    try:
        from coordinator_core.install.settings_home_report import journal_fresh_box

        journal_fresh_box(created)
    except Exception as exc:  # noqa: BLE001 - the journal never fails an install
        print(f"[ADVISORY] settings home step not journalled: {exc}", file=sys.stderr)


def ensure_settings_home_step_on_fresh_box(agent_klabauter_root_resolved: Path) -> Optional[Path]:
    """A box holding neither settings directory gets ~/.agent-coordinator-settings."""
    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core.install.settings_home_report import ensure_settings_home_on_fresh_box

    try:
        created = ensure_settings_home_on_fresh_box()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[ADVISORY] settings home not created: {exc}", file=sys.stderr)
        return None
    if created is not None:
        print(f"CREATED [settings-home] {created} (fresh box)")
        _note_change("settings-home", f"created {created} on a box that held neither settings directory")
    return created


def report_unmoved_settings_home(agent_klabauter_root_resolved: Path) -> None:
    """End of a successful real install: report a legacy settings directory not yet moved. Moves nothing."""
    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core.install.install_root_scope import redirected_install_reason
    from coordinator_core.install.settings_home_report import (
        format_legacy_home_lines,
        legacy_home_report,
    )

    if redirected_install_reason() is not None:
        return
    try:
        report = legacy_home_report(engine_root=agent_klabauter_root_resolved)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[ADVISORY] settings home name not checked: {exc}", file=sys.stderr)
        return
    if report is None:
        return
    print()
    print("--- Install: settings home name (report only) ---")
    for line in format_legacy_home_lines(report):
        print(line)


def install_verify_settings_home(agent_klabauter_root_resolved: Path, *, forwarders_failed: bool = False) -> bool:
    """Install-chain step: report whether `<settings-home>` is actually
    complete, not merely whether each of its individual population steps
    (bin-forwarder install, `.percolate-identity`, machine identity
    registry, etc.) exited 0 earlier in this same
    `main()` pass.

    docs/plans/2026-08-17-machine-first-install-surface.md § C5: population
    was previously emergent — each contributor lands its own piece with no
    single verified statement that the whole is complete. This step is that
    statement, using `coordinator_core.install.settings_home_report` (shared
    with `bin/agent-klabauter-doctor-probe.py`'s `agent-klabauter.settings_home.complete`
    probe, so a cold re-check after this process exits uses the same
    oracle, not a second one that can drift).

    Returns True when forwarder verification FAILED (`forwarders_failed`,
    a forwarder derivation error, a missing or unverified forwarder, or an
    unresolvable settings home); `main` turns that into a nonzero exit. Any
    other incompleteness stays ADVISORY: it is reported, never fatal, and the
    rest of setup continues. A stubbed step returning None reads as no failure.

    `forwarders_failed` is this run's writer verdict, which the on-disk
    oracle cannot see: a stale image from an earlier install satisfies
    presence for a name this run failed to write. It overrides a complete
    report rather than being folded into the shared oracle, because the
    doctor probe's cold re-check has no writer verdict to consult.
    """
    print()
    print("--- Install: settings-home completeness ---")

    if str(agent_klabauter_root_resolved) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root_resolved))
    from coordinator_core._settings_home import settings_home
    from coordinator_core.install.settings_home_report import (
        check_settings_home,
        format_report_lines,
    )

    try:
        settings_home_path = settings_home()
    except RuntimeError as exc:
        print(f"[ADVISORY] cannot resolve settings-home — skipping completeness check: {exc}", file=sys.stderr)
        return True

    report = check_settings_home(settings_home_path, agent_klabauter_root_resolved)
    for line in format_report_lines(report):
        print(line)
    if forwarders_failed:
        print("FAIL bin/ forwarders: the writer reported failures this run (see the forwarder step above); presence alone does not verify them")

    from coordinator_core.group_em.box_registry import LOCAL_BOX_ID, local_box_id

    box_missing = local_box_id(settings_home_path) == LOCAL_BOX_ID
    if box_missing:
        print(
            "FAIL box identity: no valid state/group-em/box.json; "
            "run python -m coordinator_core.ops.doctor --fix"
        )

    if report.complete and not forwarders_failed and not box_missing:
        print(f"PASS [settings-home] complete at {settings_home_path}")
    else:
        print(
            f"[ADVISORY] settings-home at {settings_home_path} is incomplete — "
            "re-run scripts/setup.py to fill the gaps reported above.",
            file=sys.stderr,
        )
    return bool(
        forwarders_failed
        or report.forwarder_derivation_error is not None
        or report.forwarder_missing
        or report.forwarder_unverified
    )


WORKSTATION_VERDICT_RULE = "workstation-install-verdict.md"


def write_rule_surface(claude_home: Path, basename: str, body: str | None) -> bool:
    """Land (or, for a None body, clear) `<claude_home>/rules/<basename>`.

    Returns whether a file was written. Mirrors `cloud_setup._write_rule_surface`,
    which cannot import this module.
    """
    rule_path = Path(claude_home) / "rules" / basename
    if body is None:
        rule_path.unlink(missing_ok=True)
        return False
    rule_path.parent.mkdir(parents=True, exist_ok=True)
    rule_path.write_text(body, encoding="utf-8", newline="\n")
    return True


def install_write_hook_plane_verdict(repo_root: Path, agent_klabauter_root_resolved: Path, args: Args) -> None:
    """Install-chain step: land `<settings-home>/machine-local/workstation-install-verdict.md`,
    whose first line is `HOOK PLANE: ARMED|UNARMED (delivery: <surface>)`.

    Read by the doctor boot banners, not auto-loaded into sessions; the legacy
    `<home>/.claude/rules/` copy is removed. Install-time snapshot, refreshed only by
    re-running setup. Skipped in a container (cloud_setup.py owns that
    verdict). ADVISORY: any failure prints WARN and returns; zero spawns.
    """
    print()
    print("--- Install: hook-plane verdict ---")
    if args.container_optin:
        print("SKIP [hook-plane] cloud_setup.py owns the container verdict")
        return
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core._settings_home import settings_home
        from coordinator_core.install import hook_plane_verdict as hpv

        claude_home = Path.home() / ".claude"
        plugin_root = _resolve_plugin_root_for_machine_local(_resolve_coordinator_claude_root(repo_root, args)[0])
        try:
            settings_home_path: Path | None = settings_home()
        except RuntimeError:
            settings_home_path = None

        plane = hpv.derive_hook_plane(
            claude_home=claude_home, plugin_root=plugin_root, settings_home=settings_home_path
        )
        status_line = hpv.hook_plane_status_line(plane)
        lines = [
            status_line,
            "",
            "# Workstation install verdict",
            "",
            "Written by `scripts/setup.py` at install time; re-running setup refreshes it.",
        ]
        problems = hpv.hook_plane_problems(plane)
        if problems:
            lines.append("")
            lines.extend(f"- {problem}" for problem in problems)
        if settings_home_path is None:
            raise RuntimeError("settings-home does not resolve")
        written = hpv.verdict_path(settings_home_path, WORKSTATION_VERDICT_RULE)
        written.parent.mkdir(parents=True, exist_ok=True)
        written.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        write_rule_surface(claude_home, WORKSTATION_VERDICT_RULE, None)  # clear the legacy always-loaded copy
    except Exception as exc:  # noqa: BLE001 - advisory step never fails the install
        print(f"WARN [hook-plane] could not write the verdict: {type(exc).__name__}: {exc}", file=sys.stderr)
        return

    tag = "PASS" if status_line.startswith("HOOK PLANE: ARMED") else "WARN"
    print(f"{tag} [hook-plane] {status_line.removeprefix('HOOK PLANE: ')} -> {written}")


# Probes run by --preflight, in a fixed order -- one function name per
# `coordinator_core.install.prereq_probe` probe already SSOT for the OSS
# Step Zero check (see that module's own docstring). Names, not the
# functions themselves, so the wiring below stays a plain lookup and this
# list alone documents the probe set for anyone reading the source rather
# than the docstring.
_PREFLIGHT_PROBE_NAMES = (
    "probe_python",
    "probe_git",
    "probe_uv",
    "probe_gh",
    "probe_node",
    "probe_pwsh",
    "probe_clone_auth",
)


#: Template names under `templates/bin/` whose installed copy may lack the exec
#: bit: both are imported or sourced, never executed. Every other template that
#: carries the bit must keep it once installed.
EXEC_BIT_MAY_DROP = frozenset({"_machine_local.py", "claude-machine-local.sh"})


def exec_bit_parity_problems(templates_bin: Path, installed_bin: Path) -> list[str]:
    """Names whose template has an exec bit and whose installed copy lost it.

    A template with no installed copy is not drift (Windows-only templates are
    never installed on POSIX; presence is the forwarders item's concern).
    """
    if sys.platform == "win32":
        return []
    problems = []
    for template in sorted(templates_bin.iterdir()):
        if not template.is_file() or not template.stat().st_mode & 0o111:
            continue
        if template.name in EXEC_BIT_MAY_DROP:
            continue
        installed = installed_bin / template.name
        if installed.is_file() and not installed.stat().st_mode & 0o111:
            problems.append(template.name)
    return problems


def check_installed_exec_bit_parity(repo_root: Path, settings_home_path: Path):
    """`--check` item: installed `<settings-home>/bin/` copies keep their templates' exec bit."""
    from coordinator_core.install.setup_check import CheckItem

    name = "exec-bit-parity"
    if os.name == "nt":
        return CheckItem(name, True, "not applicable on Windows")
    coord_path, source = _resolve_coordinator_claude_root(repo_root, Args())
    plugin_root = None if source.is_publish_mirror_rejected else _resolve_plugin_root_for_machine_local(coord_path)
    templates_bin = None if plugin_root is None else plugin_root / "templates" / "bin"
    if templates_bin is None or not templates_bin.is_dir():
        return CheckItem(name, False, f"no templates/bin to compare against (coordinator-claude root: {source.display})")
    problems = exec_bit_parity_problems(templates_bin, settings_home_path / "bin")
    if problems:
        return CheckItem(name, False, f"installed copy lost the exec bit its template carries: {', '.join(problems)} -- re-run scripts/setup.py")
    return CheckItem(name, True, f"installed bin/ matches {templates_bin} (exempt: {', '.join(sorted(EXEC_BIT_MAY_DROP))})")


def statusline_absence_is_not_a_fail(items: list) -> list:
    """A settings.json with no `statusLine.command` is a box coordinator-claude's install step 5 has
    not wired (or the operator declined): not a agent-klabauter install defect. A wired-but-stale or
    unresolvable command stays a FAIL."""
    from coordinator_core.install.setup_check import CheckItem

    return [
        CheckItem(i.name, True, "not wired (coordinator-claude install step 5 owns the status line)")
        if i.name == "statusline" and not i.ok and i.detail.startswith("no statusLine.command in ")
        else i
        for i in items
    ]


def fleet_test_env_lines(agent_klabauter_root: Path, engine_py: str, *, install: bool) -> "list[CheckItem]":
    """Author-box fleet test-env CheckItems; empty on a consumer box."""
    from coordinator_core import machine_profile as _mp

    if _mp.machine_profile() != "author":
        return []
    from coordinator_core.install import fleet_test_env

    return fleet_test_env.fleet_test_env_items(
        agent_klabauter_root / "coordinator" / "bin", engine_py, install=install
    )


def run_check(
    agent_klabauter_root: Path, *, skip_fleet_test_env: bool = False, record_fleet_test_env_baseline: bool = False
) -> int:
    """`--check`: verify the install and print one PASS/FAIL line per item; exit 1 on any FAIL.
    `skip_fleet_test_env` omits the author-box fleet collection walk; a failing fleet item named in the
    settings-home baseline reports ok "baselined"; `record_fleet_test_env_baseline` rewrites that baseline."""
    if str(agent_klabauter_root) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root))
    from coordinator_core._settings_home import claude_config_dir, settings_home
    from coordinator_core.install import setup_check
    from coordinator_core.machine_resolver import registry_get

    identity = resolve_repo_identity(agent_klabauter_root)
    if identity == IDENTITY_AUTHORING:
        keys = ["repos.agent_klabauter", "engine.working_repos.agent_klabauter"]
    else:
        keys = ["repos.agent_klabauter"]
    print("=== setup.py --check ===")
    print(check_target_label(identity, agent_klabauter_root))
    items = statusline_absence_is_not_a_fail(
        setup_check.run_checks(agent_klabauter_root, settings_home(), claude_config_dir(), keys, registry_get)
    )
    items.append(check_installed_exec_bit_parity(Path(__file__).resolve().parent.parent, settings_home()))
    if not skip_fleet_test_env:
        fleet_items = fleet_test_env_lines(agent_klabauter_root, sys.executable, install=False)
        if fleet_items:
            from coordinator_core.install import fleet_test_env

            try:
                if record_fleet_test_env_baseline:
                    recorded = fleet_test_env.record_baseline(fleet_items)
                    print(f"fleet-test-env baseline recorded: {len(recorded)} failing item(s) -> {fleet_test_env.baseline_path()}")
                fleet_items = fleet_test_env.apply_baseline(fleet_items, fleet_test_env.load_baseline())
            except (fleet_test_env.FleetBaselineError, OSError) as exc:
                print(f"fleet-test-env baseline unavailable: {exc}")
        items.extend(fleet_items)
    for item in items:
        print(item.line())
    code = setup_check.exit_code(items)
    if code == 0:
        print("check: all items verified")
    else:
        print(f"check: FAILED -- {check_failure_remediation(identity, agent_klabauter_root, registry_get)}")
    return code


def check_target_label(identity: str | None, agent_klabauter_root: Path) -> str:
    """The `--check` line naming which install this run verified."""
    if identity == IDENTITY_AUTHORING:
        return f"target: authoring checkout {agent_klabauter_root}"
    return f"target: published engine root {agent_klabauter_root}"


def check_failure_remediation(identity: str | None, agent_klabauter_root: Path, registry_get) -> str:
    """`--check` FAILED remediation: always names a published install's own setup.py, never a bare rerun."""
    if identity != IDENTITY_AUTHORING:
        return f"re-run {agent_klabauter_root / 'scripts' / 'setup.py'} (this published engine root's own installer)"
    published = registry_get("repos.agent_klabauter")
    if published:
        return (
            f"verify the published engine root with `{Path(published) / 'scripts' / 'setup.py'} --check`; "
            "authoring-checkout failures clear at publication"
        )
    return (
        "no published engine root registered (repos.agent_klabauter unset); install from the published "
        "agent-klabauter clone's scripts/setup.py; authoring-checkout failures clear at publication"
    )


def _register_only_forwarder_item(agent_klabauter_root: Path):
    """`--register-only` completeness verdict: the `--check` forwarders item, evaluated now."""
    if str(agent_klabauter_root) not in sys.path:
        sys.path.insert(0, str(agent_klabauter_root))
    from coordinator_core._settings_home import settings_home
    from coordinator_core.install import setup_check

    return setup_check.check_forwarders(settings_home(), agent_klabauter_root)


def run_repair_forwarders(repo_root: Path, agent_klabauter_root: Path, args: Args) -> int:
    """`--repair forwarders`: reinstall the bin-forwarder members, re-verify, and touch nothing else."""
    _reset_resolution_journal()
    failed = install_bin_forwarders(repo_root, resolve_python(), agent_klabauter_root, args)
    if not any(component == "forwarders" for component, _ in _CHANGES):
        _note_change("forwarders", "repair attempted; writer failed, state unverified" if failed else "repair ran; no member change recorded")
    item = _register_only_forwarder_item(agent_klabauter_root)
    print(item.line())
    _print_change_summary()
    return 1 if (failed or not item.ok) else 0


def run_preflight() -> int:
    """`--preflight`: the OSS install path's own Step Zero prerequisite gate.

    Read-only -- wires the already-landed native probe suite
    (coordinator_core.install.prereq_probe), does not reimplement any
    detection logic, and does not mutate the machine. Runs
    `_PREFLIGHT_PROBE_NAMES` in order, prints one human-readable line per
    probe (derived from that probe's own Step-Zero NDJSON line -- name,
    status, severity, detail, and remediation when the probe did not pass),
    and returns the process exit code.

    Exit contract: 0 if every probe with `severity: "hard"` reports
    `status: "pass"`; 1 if any hard-severity probe reports a non-"pass"
    status (fail/warn/inconclusive). A non-hard (advisory) probe never
    affects the exit code, only the printed summary -- matching
    `coordinator_core.ops.setup_chain_walker.pf_emit_row`'s own hard/
    semi-hard/advisory severity split for the same probe suite.

    Named so INSTALL.md can cite ONE command for the OSS path (`python3
    scripts/setup.py --preflight`) rather than a narrated shell fence --
    see this repo's C8 chunk of
    docs/plans/2026-09-01-the-dogfooded-install-stops-lying-about.md.
    """
    from coordinator_core.install import prereq_probe

    hard_failure = False
    for probe_name in _PREFLIGHT_PROBE_NAMES:
        probe_fn = getattr(prereq_probe, probe_name)
        line = probe_fn()
        row = json.loads(line)
        name = row.get("name", probe_name)
        status = row.get("status", "")
        severity = row.get("severity", "")
        detail = row.get("detail", "")
        remediation = row.get("remediation", "")
        marker = "PASS" if status == "pass" else ("WARN" if status == "warn" else "FAIL")
        print(f"[{marker}] {name} ({severity}) — {detail}")
        if remediation and status != "pass":
            print(f"    remediation: {remediation}")
        if severity == "hard" and status != "pass":
            hard_failure = True
    return 1 if hard_failure else 0


def install_record_receipt(agent_klabauter_root_resolved: Path) -> None:
    """Rebuild `<settings-home>/install-receipt.json` from this run's resolution journal.

    Recording leg: a failure here is reported and never fails the install.
    A writer that did not report this run lands in `unreported_writer_ids`.
    """
    print()
    print("--- Install: receipt (install-receipt.json) ---")
    try:
        from coordinator_core.install.maximalist import _build_and_persist_receipt

        _build_and_persist_receipt(agent_klabauter_root_resolved)
    except Exception as exc:  # noqa: BLE001 -- recording leg must never break the install
        print(f"[ADVISORY] install-receipt not rewritten: {exc}", file=sys.stderr)
        return
    print("PASS [receipt] install-receipt.json rewritten from this run's resolution journal.")


def _reset_resolution_journal() -> None:
    """Start the run's resolution journal empty, so the receipt reflects this run only."""
    try:
        from coordinator_core.install.resolution_journal import clear_journal

        clear_journal()
    except Exception as exc:  # noqa: BLE001
        print(f"[ADVISORY] resolution journal not reset: {exc}", file=sys.stderr)


_AGENT_KLABAUTER_SOURCE_PATH_KEY = "plugin.mirrors.project-makima.source_path"


def is_mid_clone(clone: Path) -> bool:
    """`repo_discovery.is_mid_clone`, imported late because the engine joins sys.path at run time."""
    from coordinator_core.install import repo_discovery

    return repo_discovery.is_mid_clone(clone)


def install_repo_discovery(repo_root: Path, agent_klabauter_root_resolved: Path, args: Args, *, write=None) -> None:
    """Install-chain step: pin unset `repos.*` keys (and the general-work root) to clones found by origin remote.

    Runs in agent and interactive mode alike; never fatal. A set key is never overwritten:
    the unset check precedes each write because `registry_set` replaces in place. The
    general-work keys follow `repo_discovery.resolve_general_work`, which also replaces a
    key naming a folder that no longer exists.
    """
    print()
    print("--- Install: repo discovery ---")
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core import machine_resolver
        from coordinator_core.install import repo_discovery

        write = write or machine_resolver.registry_set
        merged = machine_resolver.merged_flat_registry()
        reason = repo_discovery.unreadable_registry(absent_is_empty=True)
        if reason:
            print(f"[ADVISORY] repo discovery skipped, nothing written: {reason}.", file=sys.stderr)
            return

        def is_set(key: str) -> bool:
            return bool(str(merged.get(key) or "").strip())

        declared = repo_discovery.declared_repo_keys()
        roots: list[Path] = [agent_klabauter_root_resolved.parent]
        for key in declared:
            if is_set(key):
                roots.append(Path(str(merged[key])).parent)
        scan_roots = list(dict.fromkeys(roots))
        wanted = repo_discovery.wanted_for_keys(declared)
        wanted = {k: v for k, v in wanted.items() if not is_set(k) and k not in repo_discovery.GENERAL_WORK_KEYS}
        found, ambiguous = repo_discovery.find_clones(scan_roots, wanted)
        for key, clone in found.items():
            if is_mid_clone(clone):
                print(f"[SKIP] {key}: {clone} is mid-clone; re-run scripts/setup.py once it finishes.")
                continue
            write(key, str(clone))
            _note_change("registry", f"machine-local set {key} = {clone}")
            print(f"[OK] {key} -> {clone}")
        for key in ambiguous:
            print(f"[ADVISORY] {key}: several clones match by remote; set it by hand.", file=sys.stderr)
        if resolve_repo_identity(repo_root) == IDENTITY_AUTHORING and not is_set(_AGENT_KLABAUTER_SOURCE_PATH_KEY):
            write(_AGENT_KLABAUTER_SOURCE_PATH_KEY, str(agent_klabauter_root_resolved))
            print(f"[OK] {_AGENT_KLABAUTER_SOURCE_PATH_KEY} -> {agent_klabauter_root_resolved}")
        _adopt_general_work(write, machine_resolver.merged_flat_registry())
    except Exception as exc:  # noqa: BLE001 -- discovery must never break the install
        print(f"[ADVISORY] repo discovery skipped ({exc}); re-run scripts/setup.py.", file=sys.stderr)


def _adopt_general_work(write, merged) -> None:
    """Register a general-work checkout already on this box; the caller has checked the registry parses."""
    from coordinator_core import machine_resolver
    from coordinator_core.install import repo_discovery

    def register(key: str, value: str) -> None:
        write(key, value)
        _note_change("registry", f"machine-local set {key} = {value}")
        print(f"[OK] {key} -> {value}")

    repo_discovery.resolve_general_work(machine_resolver.registry_get, register, merged)


def install_general_work_ensure(repo_root: Path, agent_klabauter_root_resolved: Path, args: Args, *, ensure=None) -> None:
    """Install-chain step: run `general-work-root ensure` once; never fatal, never creates or clones a root.

    Anything short of a converged checkout is one [ADVISORY] line, not an install failure.
    """
    print()
    print("--- Install: general-work root ---")
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        if ensure is None:
            from coordinator_core.install.general_work_ensure import ensure_general_work_root as ensure
        outcome = ensure(agent_klabauter_root_resolved)
    except Exception as exc:
        print(f"[ADVISORY] general-work root ensure skipped ({exc}); re-run scripts/setup.py.", file=sys.stderr)
        return
    detail = " ".join(str(outcome.detail).splitlines())
    if outcome.status == "ensured":
        if detail:
            print(detail)
        print(f"[OK] general-work root ensured ({outcome.root})")
        return
    if outcome.status == "ambiguous":
        detail = f"{detail} Found: {', '.join(outcome.matches)}"
    print(f"[ADVISORY] general-work root {outcome.status}: {detail}", file=sys.stderr)


def install_box_capability(agent_klabauter_root_resolved: Path) -> None:
    """Install-chain step: stamp this box's identity and capability into box.json; never fatal."""
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core.group_em.box_probe import write_capability

        write_capability()
    except Exception as exc:
        print(f"[ADVISORY] box capability not recorded ({exc}); re-run scripts/setup.py.", file=sys.stderr)


def install_box_identity(agent_klabauter_root_resolved: Path) -> None:
    """Install-chain step: mint box.json's `box-<uuid8>` once; never rewrites, never fatal."""
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core.group_em.box_registry import ensure_identity

        box_id = ensure_identity()
    except Exception as exc:
        print(
            f"[ADVISORY] box identity not minted ({exc}); run python -m coordinator_core.ops.doctor --fix.",
            file=sys.stderr,
        )
        return
    print(f"[OK] box identity {box_id}")


def _print_spotlight_advice(repo_root: Path, agent_klabauter_root_resolved: Path) -> None:
    """Advisory on darwin when Spotlight still indexes the repos root; never fatal."""
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core.ops.doctor import spotlight_advice

        advice = spotlight_advice(repo_root.parent)  # doctor derives the same root: engine root's parent
    except Exception as exc:  # noqa: BLE001 -- advisory leg must never break the install
        print(f"[ADVISORY] spotlight check skipped ({exc})", file=sys.stderr)
        return
    if advice:
        print()
        print(f"[ADVISORY] {advice}")


def _vibe_catalog_root() -> "Path | None":
    """The selected full skill catalog root the Vibe instruction block names; None when no content root resolves."""
    try:
        from coordinator_core.content_root import read_content_root

        raw = read_content_root()
    except Exception:  # noqa: BLE001 - an unresolved catalog root only skips the instruction block
        return None
    if not raw:
        return None
    base = Path(raw)
    return next((c for c in (base / "skills", base / "coordinator" / "skills") if c.is_dir()), None)


#: The tree this setup.py runs from; the engine whose wiring script a `next:` hint names.
RUNNING_ENGINE_ROOT = Path(__file__).resolve().parent.parent


def _hint_wirer(agent_klabauter_root_resolved: Path) -> Path:
    """The `unimatrix-install.py` a `next:` hint names: the running stamped engine's own copy,
    else the resolved root's. Never an inherited operator env such as COORDINATOR_CLONE_ROOT."""
    running = RUNNING_ENGINE_ROOT / "coordinator" / "bin" / "unimatrix-install.py"
    try:
        if running.is_file() and _engine_root_module()._load_shim()._is_stamped_engine_root(RUNNING_ENGINE_ROOT):
            return running
    except (ImportError, AttributeError, OSError):  # a missing or older shim falls back to the resolved root
        pass
    return agent_klabauter_root_resolved / "coordinator" / "bin" / "unimatrix-install.py"


def install_foreign_hosts(
    agent_klabauter_root_resolved: Path, args: Args, check: bool = False, hosts: Optional[Sequence[str]] = None
) -> int:
    """Stage example-retrieval-repo wiring onto the foreign hosts: `--host` ids, or `hosts` (the default run's
    every-registered-host pre-stage).

    With --enroll-runtime (and no `hosts`), invoke the shared strict runtime installer and propagate
    failure. Otherwise prints one `[host:<id>]` report line per host plus indented detail. ADVISORY: a
    host whose CLI is absent is staged and reported `deferred:`, any failure prints WARN, and nothing
    here changes the exit status. check=True writes nothing.
    """
    targets = list(args.hosts if hosts is None else hosts)
    if not targets:
        return 0
    if args.enroll_runtime and hosts is None:
        if not args.hosts or any(h not in ENROLLABLE_RUNTIME_HOSTS for h in args.hosts):
            print(_ENROLL_RUNTIME_ERROR, file=sys.stderr)
            return 1
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_setup_codex_runtime", agent_klabauter_root_resolved / "coordinator" / "bin" / "unimatrix-install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        rc = 0
        for host in args.hosts:
            if host == "codex":
                rc = rc or module.enroll_codex_runtime(agent_klabauter_root_resolved, consent=True, check=check)
            elif host == "agy":
                rc = rc or module.enroll_agy_runtime(agent_klabauter_root_resolved, consent=True, check=check)
            elif host == "grok":
                rc = rc or module.enroll_grok_runtime(agent_klabauter_root_resolved, consent=True, check=check)
            elif host == "mistral":
                rc = rc or module.enroll_vibe_runtime(agent_klabauter_root_resolved, consent=True, check=check)
            elif host == "muse":
                rc = rc or module.enroll_muse_runtime(agent_klabauter_root_resolved, consent=True, check=check)
        return rc
    print()
    print("--- Install: foreign hosts ---")
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core.install import host_install_agy, host_install_codex, host_install_grok, host_install_mistral
        from coordinator_core.install.host_targets import plan
    except Exception as exc:  # noqa: BLE001 - advisory step never fails the install
        print(f"WARN [host] installer modules unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    writers = {
        "codex": host_install_codex.apply,
        "agy": host_install_agy.apply,
        "grok": host_install_grok.apply,
        "mistral": host_install_mistral.apply,
    }
    rc = 0
    for host in targets:
        if host == "muse":
            rc = _install_muse(check) or rc
            continue
        try:
            hp = plan(host)
            result = writers[host](check=check, **({"catalog_root": _vibe_catalog_root()} if host == "mistral" else {}))
            instructions = f" instructions={result.instructions}" if host == "mistral" else ""
            print(
                f"[host:{host}] binary={hp.binary or 'absent'} mcp={result.mcp}{instructions} "
                f"config={result.config_path}"
            )
            verb = {"written": "writes", "would-write": "would write"}.get(str(result.mcp))
            if verb:
                scope = "trusted_folders tables only; existing bytes kept" if host == "grok" else "project-rag MCP entry only; other keys kept"
                print(f"  {verb}: {result.config_path} ({scope})")
            else:
                print(f"  writes: nothing (mcp {result.mcp})")
            if host == "mistral":
                if result.instructions in ("written", "would-write"):
                    print(f"  {'writes' if result.instructions == 'written' else 'would write'}: {result.instructions_path} (managed instruction block only; personal text kept)")
                if not check:
                    for component, detail in result.footer_rows():
                        _note_change(component, detail)
            for note in result.notes:
                print(f"  note: {note}")
            for item in hp.unreachable:
                if "wiring is DoE's" in item:
                    wirer = _hint_wirer(agent_klabauter_root_resolved)
                    print(f"  next: python3 {wirer} --install --hosts {host}  (writes {item.split(':')[0]})")
                else:
                    print(f"  unreachable: {item}")
            if hp.binary is None:
                print(f"  deferred: {host} CLI not on PATH; staged, replayed at login once it appears")
        except Exception as exc:  # noqa: BLE001 - advisory step never fails the install
            print(f"[host:{host}] WARN could not report: {type(exc).__name__}: {exc}", file=sys.stderr)
    return rc


DEVICE_ENROLL_TIMEOUT_S = HOST_ENROLL_SECS


DEVICE_CHECK_TIMEOUT_S = 2


def _device_child_env(agent_klabauter_root: Path, plugin_root: Optional[Path]) -> Optional[dict]:
    """Environment for a `unimatrix-install.py --enroll-device` child; None when this box has no published engine."""
    env = dict(os.environ)
    if plugin_root is not None:
        env["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
    if resolve_repo_identity(agent_klabauter_root) == IDENTITY_MIRROR:
        env["COORDINATOR_ENGINE_ROOT"] = str(agent_klabauter_root)
    elif not _discover_klabauter_root(agent_klabauter_root, None):
        return None
    return env


def enroll_device_in_unimatrix(
    agent_klabauter_root: Path,
    engine_py: str,
    *,
    skip_hosts: Sequence[str] = (),
    plugin_root: Optional[Path] = None,
) -> bool:
    """Install this box's Unimatrix relay, router code and login agent, then induct every detected host
    not in `skip_hosts`; True when enrolled or skipped."""
    print()
    print("--- Install: Unimatrix device ---")
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [unimatrix-device] COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return True
    env = _device_child_env(agent_klabauter_root, plugin_root)
    if env is None:
        print("SKIP [unimatrix-device] no published engine: repos.agent_klabauter is unset or missing")
        return True
    script = agent_klabauter_root / "coordinator" / "bin" / "unimatrix-install.py"
    argv = [engine_py, str(script), "--enroll-device"]
    if skip_hosts:
        argv += ["--skip-hosts", ",".join(skip_hosts)]
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, env=env, timeout=DEVICE_ENROLL_TIMEOUT_S, **_NO_CONSOLE)
    except subprocess.TimeoutExpired:
        print(f"TIMEOUT [unimatrix-device] --enroll-device gave no answer within {DEVICE_ENROLL_TIMEOUT_S}s; "
              f"device state unknown (not a device failure); rerun when the box is idle", file=sys.stderr)
        return False
    except OSError as exc:
        print(f"FAIL [unimatrix-device] {type(exc).__name__}: {exc}", file=sys.stderr)
        return False
    if proc.returncode != 0:
        print(f"FAIL [unimatrix-device] unimatrix-install.py --enroll-device exited {proc.returncode}", file=sys.stderr)
        return False
    return True


def _device_plugin_root(repo_root: Path, args: Args) -> Optional[Path]:
    """The plugin root `${CLAUDE_PLUGIN_ROOT}` means for seeded skills; None when it does not resolve."""
    try:
        coord_path, source = _resolve_coordinator_claude_root(repo_root, args)
        return None if source.is_publish_mirror_rejected else _resolve_plugin_root_for_machine_local(coord_path)
    except (OSError, ValueError, ImportError):
        return None


def run_engine_floor_decide(repo_root: Path, engine_py: str, args: Args) -> None:
    """Run the plugin's floor decider once and print its line. Advisory: never raises, never fails the install."""
    try:
        from coordinator_core.install import engine_floor_decide

        coord_path, source = _resolve_coordinator_claude_root(repo_root, args)
        unusable = source.is_publish_mirror_rejected or source.is_unresolved
        decision = engine_floor_decide.decide_engine_floor(None if unusable else coord_path, engine_py)
    except Exception as exc:  # noqa: BLE001 -- advisory step
        print(f"WARN [engine-floor] not decided: {type(exc).__name__}: {exc}", file=sys.stderr)
        return
    if decision.status == engine_floor_decide.WARNING:
        print(f"WARN [engine-floor] {decision.line}", file=sys.stderr)
    else:
        print(decision.line)


def check_device_enrolment(agent_klabauter_root: Path, engine_py: str, *, plugin_root: Optional[Path] = None) -> int:
    """`--check` leg: the read-only `--enroll-device --check` under DEVICE_CHECK_TIMEOUT_S; 0 healthy, 1 on a
    detected host that is not enrolled, a failed check or a timeout. Writes nothing."""
    print()
    print("--- Check: Unimatrix device and hosts ---")
    if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION", "").strip() not in ("", "0"):
        print("SKIP [unimatrix-device] COORDINATOR_DISABLE_MACHINE_MUTATION set")
        return 0
    env = _device_child_env(agent_klabauter_root, plugin_root)
    if env is None:
        print("SKIP [unimatrix-device] no published engine: repos.agent_klabauter is unset or missing")
        return 0
    script = agent_klabauter_root / "coordinator" / "bin" / "unimatrix-install.py"
    try:
        proc = subprocess.run(
            [engine_py, str(script), "--enroll-device", "--check"],
            stdin=subprocess.DEVNULL, env=env, timeout=DEVICE_CHECK_TIMEOUT_S, **_NO_CONSOLE,
        )
    except subprocess.TimeoutExpired:
        print(f"TIMEOUT [unimatrix-device] --enroll-device --check gave no answer within {DEVICE_CHECK_TIMEOUT_S}s; "
              f"device state unknown (not a device failure); rerun when the box is idle", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"FAIL [unimatrix-device] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if proc.returncode != 0:
        print(f"FAIL [unimatrix-device] unimatrix-install.py --enroll-device --check exited {proc.returncode}; "
              f"run python3 scripts/setup.py to enrol", file=sys.stderr)
        return 1
    print("PASS [unimatrix-device] device and every detected host enrolled")
    return 0


def _install_muse(check: bool) -> int:
    """muse leg of --host: apply() writes settings.json; --check verifies it. Non-zero on a bad file or a failed check."""
    from coordinator_core.install import host_install_muse

    result = host_install_muse.apply(check=check)
    print(f"[host:muse] mcp={result.mcp} config={result.config_path}")
    for note in result.notes:
        print(f"  note: {note}")
    if check:
        missing = host_install_muse.verify()
        if missing:
            print(f"FAIL [host:muse] {result.config_path}: missing or wrong keys: {', '.join(missing)}", file=sys.stderr)
            return 1
        print(f"PASS [host:muse] {result.config_path}")
        return 0
    if result.mcp in (host_install_muse.MCP_MALFORMED, host_install_muse.MCP_SKIPPED):
        print(f"FAIL [host:muse] {result.config_path} not written ({result.mcp})", file=sys.stderr)
        return 1
    _note_change("host:muse", f"{result.config_path} ({result.mcp})")
    return 0


_DOCTRINE_FAILED = ("error", "refused", "no-live-copy")


def _present_doctrine_hosts(candidates: Sequence[str]) -> list[str]:
    """Hosts among `candidates` whose home dir exists or whose CLI is on PATH."""
    from coordinator_core.install import host_registry

    env = os.environ
    present = []
    for host in candidates:
        spec = host_registry.spec(host)
        if host_registry.home(spec, env).is_dir() or any(shutil.which(b) for b in spec.binaries):
            present.append(host)
    return present


def install_host_doctrine_slots(
    repo_root: Path, agent_klabauter_root_resolved: Path, args: Args, hosts: Sequence[str], check: bool = False
) -> int:
    """Refresh the live doctrine copy, then bring each of `hosts`' global doctrine slot to it.

    Returns the count of failed slots. An unresolved source warns and applies from the existing live
    copy. check=True writes nothing.
    """
    hosts = list(hosts)
    if not hosts:
        return 0
    print()
    print("--- Install: host global doctrine slots ---")
    try:
        if str(agent_klabauter_root_resolved) not in sys.path:
            sys.path.insert(0, str(agent_klabauter_root_resolved))
        from coordinator_core._settings_home import settings_home
        from coordinator_core.install import host_doctrine_slots
    except Exception as exc:  # noqa: BLE001 - advisory step never fails the install
        print(f"WARN [doctrine] slot module unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return len(hosts)
    home = settings_home()
    coord_path, coord_resolution = _resolve_coordinator_claude_root(repo_root, args)
    source = None
    if not coord_resolution.is_unresolved and _looks_like_coordinator_claude_source(coord_path):
        coord_root = coord_path / "coordinator" if (coord_path / "coordinator").is_dir() else coord_path
        source = host_doctrine_slots.resolve_source(coord_root)
    if source is None:
        print(
            f"WARN [doctrine] no doctrine source resolved at {coord_path} ({coord_resolution.display}); "
            "applying from the existing live copy",
            file=sys.stderr,
        )
    else:
        try:
            for name, state in host_doctrine_slots.refresh_live_copy(source, home, check=check):
                if state == "written":
                    _note_change("global-doctrine-live-copy", f"{home / host_doctrine_slots.LIVE_DIRNAME / name}")
        except (host_doctrine_slots.DoctrineSourceError, OSError) as exc:
            print(f"WARN [doctrine] live copy not refreshed ({exc}); applying from the existing live copy", file=sys.stderr)
    failed = 0
    for result in host_doctrine_slots.apply_slots(hosts, home, check=check):
        failure = result.status in _DOCTRINE_FAILED
        failed += failure
        note = f" ({result.note})" if result.note else ""
        line = f"[doctrine:{result.host}] {result.status} mode={result.mode or '-'} {result.path or '-'}{note}"
        print(("WARN " + line) if failure or result.status in ("user-file", "half-marker") else line,
              file=sys.stderr if failure else sys.stdout)
        if not check and result.status in ("created", "added", "updated", "removed"):
            _note_change(f"doctrine:{result.host}", f"{result.path} ({result.status})")
    return failed


def run_repair_doctrine(repo_root: Path, agent_klabauter_root_resolved: Path, args: Args) -> int:
    """`--repair doctrine`: refresh the live copy and every present host's slot, touching nothing else."""
    hosts = _present_doctrine_hosts(SETUP_HOSTS)
    if not hosts:
        print("[doctrine] no host present; nothing to repair")
        return 0
    failed = install_host_doctrine_slots(repo_root, agent_klabauter_root_resolved, args, hosts)
    _print_change_summary()
    return 1 if failed else 0


def run_deps_only(args: Args) -> int:
    """`--deps-only`: provision the engine deps into the launching interpreter and exit.

    Runs before the pin relaunch, which would provision the example-retrieval-repo pin rather than
    the interpreter the caller's engine-backed scripts run under. Exit 1 when deps landed
    in a different interpreter (a fallback venv those scripts will not use)."""
    repo_root = Path(__file__).resolve().parent.parent
    agent_klabauter_root, _ = resolve_agent_klabauter_root(repo_root, args)
    if not _check_durable_install_root(agent_klabauter_root, args):
        return 1
    py = resolve_python()
    engine_py, _ = provision_deps(
        agent_klabauter_root,
        py,
        container_optin=args.container_optin,
        installs_engine=resolve_repo_identity(agent_klabauter_root) == IDENTITY_MIRROR,
    )
    if os.path.realpath(engine_py) != os.path.realpath(py):
        print(
            f"FAIL [deps] engine deps were provisioned into {engine_py}, not {py}; "
            "engine-backed scripts run under the latter.",
            file=sys.stderr,
        )
        return 1
    print(f"[OK] engine deps provisioned ({py})")
    return 0


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True, errors="backslashreplace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="backslashreplace")
    try:
        args = parse_args(argv)
    except ArgError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.help:
        print(HELP_TEXT, end="")
        return 0

    if args.enroll_runtime and (not args.hosts or any(h not in ENROLLABLE_RUNTIME_HOSTS for h in args.hosts)):
        print(_ENROLL_RUNTIME_ERROR, file=sys.stderr)
        return 1

    repo_root = Path(__file__).resolve().parent.parent
    if not (args.preflight or args.bind_roots or args.uninstall_pruner or args.uninstall):
        # Override flag pair gate (exit 93 on single-flag violation — contract § exit-code 93)
        if args.skip_dep_check != args.accept_risk:
            print(
                "ERROR (exit 93): Both --skip-dep-check AND --accept-missing-deps-risk must be "
                "passed together. Passing only one is not valid.",
                file=sys.stderr,
            )
            return EXIT_FLAG_PAIR_VIOLATION
        # Ahead of the first write: only these runs replace the engine.
        if not (args.check or args.repair or args.hosts) and not _check_not_older_than_installed(repo_root, args):
            return EXIT_OLDER_ENGINE

    if not (args.preflight or args.check):
        migrate_legacy_settings_home_step()

    if args.preflight:
        return run_preflight()

    if args.bind_roots:
        return run_bind_roots(args)

    if args.uninstall_pruner:
        return uninstall_pruner_task(Path(__file__).resolve().parent.parent)

    if args.uninstall:
        return uninstall_engine(Path(__file__).resolve().parent.parent, args.uninstall_argv)

    if args.deps_only:
        return run_deps_only(args)

    relaunch_rc = _relaunch_under_provisioned_pin(argv)
    if relaunch_rc is not None:
        return relaunch_rc

    script_path = Path(__file__).resolve()
    if args.check and not args.agent_klabauter_root and _engine_root_module().coordinator_engine_root_with_class()[0] is None:
        print("setup.py --check: no engine install resolved (removed or never installed); nothing to verify.")
        return 1
    agent_klabauter_root_resolved, agent_klabauter_root_source = resolve_agent_klabauter_root(repo_root, args)
    if args.check:
        check_kwargs = {"skip_fleet_test_env": args.skip_fleet_test_env}
        if args.record_fleet_test_env_baseline:
            check_kwargs["record_fleet_test_env_baseline"] = True
        check_rc = run_check(agent_klabauter_root_resolved, **check_kwargs)
        host_rc = install_foreign_hosts(agent_klabauter_root_resolved, args, check=True)
        if not args.enroll_runtime:
            install_host_doctrine_slots(
                repo_root, agent_klabauter_root_resolved, args, args.hosts or _present_doctrine_hosts(SETUP_HOSTS), check=True)
        device_rc = 0
        if not args.hosts:
            device_rc = check_device_enrolment(
                agent_klabauter_root_resolved, sys.executable, plugin_root=_device_plugin_root(repo_root, args))
        return check_rc or host_rc or device_rc or 0

    if not (args.hosts and args.repair != "forwarders") and not _check_durable_install_root(agent_klabauter_root_resolved, args):
        return 1

    if args.repair == "forwarders":
        return run_repair_forwarders(repo_root, agent_klabauter_root_resolved, args)

    if args.repair == "doctrine":
        if args.hosts:
            print("ERROR: --repair doctrine repairs the default host set and conflicts with --host", file=sys.stderr)
            return 1
        return run_repair_doctrine(repo_root, agent_klabauter_root_resolved, args)

    if args.hosts:
        host_rc = install_foreign_hosts(agent_klabauter_root_resolved, args)
        # Strict enrollment reports each host operation, including writes before a failure.
        if not args.enroll_runtime:
            install_host_doctrine_slots(repo_root, agent_klabauter_root_resolved, args, args.hosts)
            _print_change_summary()
        elif not host_rc:
            seed_heavy_admission_defaults()
        return host_rc or 0

    fresh_settings_home = ensure_settings_home_step_on_fresh_box(agent_klabauter_root_resolved)
    migrate_legacy_content_root()
    report_content_root_stale()

    if not args.register_only:
        print("=== agent-klabauter setup (standalone) ===")
        print(f"Repo root: {repo_root}")
        print(f"Script:    {script_path}")
        print()
        print("--- Step Zero: system prerequisites ---")

    py = resolve_python()

    if not args.register_only:
        version_proc = subprocess.run(
            [py, "--version"], capture_output=True, text=True, **_NO_CONSOLE,
        )
        py_version = (version_proc.stdout or version_proc.stderr).strip().split()[-1]
        print(f"PASS [hard] python — {py_version} ({py})")
        alias_line = _python_alias_stub_line()
        if alias_line:
            print(f"WARN [python] {alias_line.strip()}", file=sys.stderr)
        check_git_version()
        apply_git_perf_config(agent_klabauter_root_resolved)
        apply_merge_driver_config(agent_klabauter_root_resolved)

    if args.register_only:
        # `--register-only` is "registration + verification only", and PROVISIONING is
        # neither. Running it here defeated the flag's whole case: the box you reach for
        # it on is the one where an install cannot complete — no network, no write
        # permission, a guarded interpreter — and a failed install exits before
        # `register_agent_klabauter_root` is ever called, so the registration the operator asked
        # for does not happen. Derive the probe list instead (pure, reads pyproject) and
        # let `verify_coordinator_core_importable` below report an engine that genuinely
        # is not installed. That verification IS the flag's second half; it is not a
        # weaker substitute for the install, and it names its own remediation.
        _pyproject = agent_klabauter_root_resolved / "pyproject.toml"
        if not _pyproject.is_file():
            print(
                f"FAIL [deps] pyproject.toml not found at {_pyproject} — cannot derive "
                "the import-probe list.",
                file=sys.stderr,
            )
            return 1
        _dep_specs, import_names = derive_deps(_pyproject)
        engine_py = py
        print("[SKIP] dependency provisioning bypassed (--register-only).")
    else:
        engine_py, import_names = provision_deps(
            agent_klabauter_root_resolved,
            py,
            container_optin=args.container_optin,
            installs_engine=resolve_repo_identity(agent_klabauter_root_resolved) == IDENTITY_MIRROR,
            agent_mode=args.agent_mode,
        )

    device_failed = False
    forwarder_verify_failed = False
    if not args.register_only:
        handle_test_tooling(agent_klabauter_root_resolved, engine_py, args)
        _fleet_items = fleet_test_env_lines(agent_klabauter_root_resolved, engine_py, install=True)
        for _fleet_item in _fleet_items:
            if not _fleet_item.ok:
                _fleet_item = _dc_replace(_fleet_item, ok=True, warn=True)
            print(_fleet_item.line())
        print_symbols_extra_hint(agent_klabauter_root_resolved)

        if args.skip_dep_check:
            print()
            print("[SKIP] dep check bypassed (--skip-dep-check + --accept-missing-deps-risk).")
        else:
            check_coordinator_claude_dep(repo_root, args)
            check_governed_authoring_surfaces_manifest(repo_root, args)

    agent_klabauter_root_resolved = register_agent_klabauter_root(agent_klabauter_root_resolved, agent_klabauter_root_source, repo_root, args)
    if not args.register_only:
        install_repo_discovery(repo_root, agent_klabauter_root_resolved, args)
    offer_warm_opt_in(repo_root, args)
    ensure_rag_state_dir_pointer()
    if not args.register_only:
        register_fleet_with_example_retrieval_repo(repo_root)
    seed_heavy_admission_defaults()
    seed_gem_cross_repo_commit_default()
    verify_coordinator_core_importable(agent_klabauter_root_resolved, engine_py, import_names)
    dialect_disarmed = check_dialect_guard_armed(agent_klabauter_root_resolved, engine_py)
    probe_hard_failure = run_health_probe(agent_klabauter_root_resolved, engine_py, args.agent_mode)

    if not args.register_only:
        # ORDER IS LOAD-BEARING AND SILENTLY SO -- forwarders FIRST, door SECOND.
        # `install_bin_forwarders` emits a `coordinator-invoke.ps1` on every run
        # (`substrate._emit_and_verify_ps1_forwarders`), and PowerShell ranks a
        # same-directory `.ps1` ABOVE the door's `.exe`. `install_warm_door` ends
        # by calling `door_install.claim_bare_name`, which strips that shadowing
        # sibling -- so the door only wins the bare name because the removal runs
        # AFTER the thing that writes it. Swap these two lines, or add any later
        # step that re-emits forwarders, and every PowerShell caller drops from
        # the ~2.34ms native door to a cold interpreter start with NO error and
        # no signal -- just a slower path nobody is looking at. Pinned by
        # coordinator_core/install/tests/test_door_bare_name_ordering.py.
        _reset_resolution_journal()
        journal_settings_home_step(agent_klabauter_root_resolved, fresh_settings_home)
        forwarders_failed = install_bin_forwarders(repo_root, engine_py, agent_klabauter_root_resolved, args)
        install_warm_door(repo_root, agent_klabauter_root_resolved, args)
        install_native_engine(args)
        register_live_plugin_root(repo_root, agent_klabauter_root_resolved, args)
        repair_status_lines(agent_klabauter_root_resolved)
        repair_known_marketplaces_keys(agent_klabauter_root_resolved)
        repair_agy_status_line(agent_klabauter_root_resolved)
        adopt_and_link_homes(repo_root, args)
        refresh_group_em_home(repo_root, args)
        apply_runtime_gitignore(repo_root, args)
        migrate_group_em_inbox(repo_root, args)
        if not apply_settings_manifest_env(repo_root, agent_klabauter_root_resolved, args):
            _print_change_summary()
            return 1
        apply_example_retrieval_repo_mcp_timeout(agent_klabauter_root_resolved)
        apply_transcript_retention_default(agent_klabauter_root_resolved, args)
        apply_cross_session_inbound_default(agent_klabauter_root_resolved, args)
        apply_need_to_have_tools(agent_klabauter_root_resolved, args)
        install_global_git_config(args)
        ensure_settings_home_bin_on_user_path(args)
        install_percolate_identity(repo_root, agent_klabauter_root_resolved)
        install_global_doctrine_files(repo_root, agent_klabauter_root_resolved, args)
        install_precompiled_bytecode(agent_klabauter_root_resolved, args)
        install_machine_identity(repo_root, agent_klabauter_root_resolved, args)
        install_general_work_ensure(repo_root, agent_klabauter_root_resolved, args)
        install_box_identity(agent_klabauter_root_resolved)
        install_box_capability(agent_klabauter_root_resolved)
        _announce_background_jobs()
        install_host_sampler_task(repo_root, agent_klabauter_root_resolved)
        install_pruner_task(repo_root, agent_klabauter_root_resolved)
        install_allowance_job(repo_root, agent_klabauter_root_resolved)
        forwarder_verify_failed = bool(
            install_verify_settings_home(agent_klabauter_root_resolved, forwarders_failed=forwarders_failed)
        )
        _record_installed_source(agent_klabauter_root_resolved)
        install_record_receipt(agent_klabauter_root_resolved)
        install_write_hook_plane_verdict(repo_root, agent_klabauter_root_resolved, args)
        setup_skips = args.skip_hosts if os.environ.get("COORDINATOR_CODEX_CLOUD_SETUP") == "1" else ()
        staged_hosts = [host for host in FOREIGN_HOSTS if host not in setup_skips]
        install_foreign_hosts(agent_klabauter_root_resolved, args, hosts=staged_hosts)
        install_host_doctrine_slots(
            repo_root, agent_klabauter_root_resolved, args,
            _present_doctrine_hosts([host for host in SETUP_HOSTS if host not in setup_skips]))
        device_failed = not enroll_device_in_unimatrix(
            agent_klabauter_root_resolved, engine_py,
            skip_hosts=args.skip_hosts, plugin_root=_device_plugin_root(repo_root, args))
        run_engine_floor_decide(repo_root, engine_py, args)

    if not args.register_only:
        _print_spotlight_advice(repo_root, agent_klabauter_root_resolved)

    print()
    _print_change_summary()
    if args.register_only:
        fwd = _register_only_forwarder_item(agent_klabauter_root_resolved)
        if not fwd.ok:
            print(fwd.line(), file=sys.stderr)
            print(
                "=== agent-klabauter setup: registration only -- NOT a full install ===\n"
                "  skipped: dependency provisioning, bin forwarders, warm door, settings, identity, receipt.\n"
                "  restore the forwarder members without a full install: python3 scripts/setup.py --repair forwarders"
            )
            return 1
    if probe_hard_failure:
        print("=== agent-klabauter setup: complete, but a HARD-severity health probe failed ===")
    elif forwarder_verify_failed:
        print("=== agent-klabauter setup: finished, but forwarder verification FAILED ===")
    else:
        print("=== agent-klabauter setup: complete ===")
    if not args.register_only:
        print(_absolute_closing_line(CLOSING_CHAIN_WALK_LINE, agent_klabauter_root_resolved))
        print(_absolute_closing_line(CLOSING_UNIMATRIX_LINE, agent_klabauter_root_resolved))
        if not (probe_hard_failure or dialect_disarmed or device_failed or forwarder_verify_failed):
            report_unmoved_settings_home(agent_klabauter_root_resolved)
    if probe_hard_failure:
        return EXIT_HEALTH_PROBE_HARD_FAILURE
    if dialect_disarmed:
        return EXIT_DIALECT_GUARD_DISARMED
    if forwarder_verify_failed:
        print("FAIL [forwarders] bin/ forwarder verification failed; see the settings-home lines above", file=sys.stderr)
    return 1 if device_failed or forwarder_verify_failed else 0


CLOSING_CHAIN_WALK_LINE = (
    "  For the full chain-walk: python3 coordinator_core/ops/setup_chain_walker.py"
)


CLOSING_UNIMATRIX_LINE = (
    "  NEXT: a normal install enrols this device in Unimatrix; --hosts adds an agent app: python3 coordinator/bin/unimatrix-install.py --install"
)


def _absolute_closing_line(line: str, agent_klabauter_root_resolved: Path) -> str:
    """The closing line with its repo-relative `coordinator/...` script path made absolute.

    The relative form is only runnable from a dev clone's cwd; a consumer box runs this
    script from elsewhere, and the scripts live under the engine root.
    """
    return re.sub(
        r"(?<=\s)(coordinator(?:_core)?/\S+)",
        lambda m: str(Path(agent_klabauter_root_resolved) / m.group(1)),
        line,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
