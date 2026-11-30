"""
coordinator_core.ops.install_shell_init_guard_seam — rc-eval seam (agent-klabauter-resident;
install step invoked from DoE's install.md) for agent-klabauter's stdout-emitter shell-init resource-cap guard (DR-047 split).

Port source: coordinator/commands/install.md (coordinator-content-repo repo) Step 3.5b.1,
the two literal bash fences at lines 932 and 950 of the source doc.

Purpose (unchanged from the doc): resolve `agent-klabauter`'s root
(`REPO_PROJECT_MAKIMA` env override, then `machine-local get
Repos.agent_klabauter`), and — only if `<agent_klabauter_root>/bin/shell-init-guard.py`
exists and is readable — write an idempotent, sentinel-guarded block into
the operator's interactive rc (selected from the SHELL env var: zsh picks
.zshrc, bash picks .bashrc, same selection idiom as install.md's other
rc-writing steps) that
`eval`s the guard's stdout at shell start. A machine without agent-klabauter
checked out is a graceful no-op, not a failure — there is simply no guard to
source.

The resolved agent-klabauter path is BAKED into the written block at install time,
not re-resolved via `machine-local` at eval time (a cold terminal lacks it
on PATH) — same principle as the `claude-author`/`claude()` shim blocks.

Contract: emits the exact `shell_init_guard: <status>` stdout row the DoE
Phase 7 status table expects on every exit path, folding install.md's own
if/echo wrapper into this module (M3/D9 pattern,
docs/plans/2026-07-23-skills-carry-no-code-extirpation.md).

Negative-spec:
    - Replaces a previously-written block whose text differs from the one
      rendered for the resolved engine (a different clone's path, or the
      pre-C6 `-x` form); a block that already matches is a silent no-op.
    - Does NOT itself invoke/import `shell-init-guard.py` — only checks that
      the file is present and readable, and bakes its path into the written
      rc snippet;
      the guard's own stdout-emitter logic is agent-klabauter-resident and entirely
      out of scope for this seam (DR-047: agent-klabauter owns the engine, DoE owns
      the rc-eval seam that sources it).
    - Does NOT gate on the guard script's execute bit, at install time or in
      the emitted rc block. Agent-klabauter's `bin/` is a pure-Python shop invoked
      through `python3 <path>`: every file there is committed 100644, and a
      mode bit does not survive a Windows checkout at all. Readability is the
      condition that actually decides whether `python3` can run the guard
      (bug fix, 2026-08-22: an `is_executable()` gate skipped the install on
      every clone, under a message that named a MISSING REPO).

    - Emits a POSIX-shell block ONLY. There is no PowerShell counterpart, so on
      a Windows box whose shell of record is pwsh this seam covers Git Bash
      sessions and nothing else. The status row says so rather than reporting a
      bare `installed`, which an operator reasonably reads as "my sessions are
      guarded". Closing the gap needs a `.ps1` emitter contract of its own —
      that is a plan, not a message fix.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import List, Optional
from coordinator_core import machine_resolver as _machine_resolver
from coordinator_core.install.write_surface import (
    ABSENT_ON_LEGACY_INSTALLS,
    StaticClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)
from coordinator_core.session.declared_writes import declare_write

GENERATES = []

_PROG = "install-shell-init-guard-seam"

SENTINEL = "# coordinator-install: interactive-shell resource-cap guard (runaway-file backstop, DR-047 split)"
SENTINEL_END = "# end coordinator-install: interactive-shell resource-cap guard"
"""Closes the `SENTINEL`-opened block, added by chunk C6
(docs/plans/2026-08-06-writer-declared-write-surface-manifest.md). A
BEGIN-only legacy block is replaced by the closed form on the next install;
`end_marker` on the legacy declaration reads
`write_surface.ABSENT_ON_LEGACY_INSTALLS`, not this literal."""

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="install-shell-init-guard-seam",
    source_module="coordinator_core.ops.install_shell_init_guard_seam",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="rc-block",
                    path="<rc file resolved by _resolve_rc_path — ~/.zshrc or "
                    "~/.bashrc, selected by SHELL, or the --rc/COORDINATOR_SHIM_RC "
                    "override>",
                    begin_marker=SENTINEL,
                    end_marker=SENTINEL_END,
                    reason=(
                        "the form of the block main() writes -- both markers present, "
                        "SENTINEL_END added by chunk C6 of this same plan."
                    ),
                ),
                WriteSurfaceEntry(
                    kind="rc-block",
                    path="<rc file resolved by _resolve_rc_path — ~/.zshrc or "
                    "~/.bashrc, selected by SHELL, or the --rc/COORDINATOR_SHIM_RC "
                    "override>",
                    begin_marker=SENTINEL,
                    end_marker=ABSENT_ON_LEGACY_INSTALLS,
                    reason=(
                        "the pre-C6 legacy form of the same block: BEGIN marker "
                        "only, no END marker. Replaced by main() on the next "
                        "install -- declared so an uninstall/audit consumer "
                        "knows this on-disk shape can still exist."
                    ),
                ),
            ),
        ),
    ),
)
"""This writer's declared write surface — the two markers are read FROM
`SENTINEL`/`SENTINEL_END` (never restated), so a future edit to either
constant alone cannot make this declaration drift silently out of sync.
See spec backlink:
docs/plans/2026-08-06-writer-declared-write-surface-manifest.md, chunk C3f."""


def _running_engine_root() -> str:
    """The engine tree this module executes from, when it carries the guard.

    Outranks the registry so an install run from a published engine bakes that
    engine's guard, not whichever clone `repos.agent_klabauter` still names."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return root if os.path.isfile(os.path.join(root, "bin", "shell-init-guard.py")) else ""


def resolve_agent_klabauter_clone() -> str:
    """Tier 1: REPO_PROJECT_MAKIMA env. Tier 2: the running engine tree.
    Tier 3: the direct-registry reader
    (`machine_resolver.registry_get`) -- no `machine-local` CLI subprocess.

    Converted 2026-08-16 (C7b): the module's own test suite
    (`coordinator_core/ops/test_install_shell_init_guard_seam.py`) already
    isolated every test from the operator's real `REPO_PROJECT_MAKIMA`
    resolution via an explicit env override; it now additionally seeds a
    scratch machine-local registry FILE so the one test that relies on
    tier-2 falling through (`test_graceful_skip_when_agent_klabauter_not_resolvable`)
    cannot read the operator's REAL registry either."""
    env_override = os.environ.get("REPO_PROJECT_MAKIMA", "")
    if env_override:
        return env_override
    running = _running_engine_root()
    if running:
        return running
    value = _machine_resolver.registry_get("repos.agent_klabauter")
    return value or ""


def _shell_coverage_note() -> str:
    if os.name == "nt" and not os.environ.get("MSYSTEM"):
        return " — POSIX shells only; PowerShell sessions are NOT covered"
    return ""


def _resolve_rc_path(override: Optional[str]) -> str:
    if override:
        return override
    env_override = os.environ.get("COORDINATOR_SHIM_RC")
    if env_override:
        return env_override
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE") or os.path.expanduser("~")
    shell = os.path.basename(os.environ.get("SHELL", "/bin/bash"))
    if shell == "zsh":
        return os.path.join(home, ".zshrc")
    return os.path.join(home, ".bashrc")


_LEGACY_BLOCK_END = "unset _cc_fsize_guard"


def _existing_block(rc_path: str) -> Optional[str]:
    """The block text currently in `rc_path` (BEGIN..END inclusive), or None.

    The pre-C6 form has no END marker and closes at its `unset` line."""
    if not os.path.isfile(rc_path):
        return None
    try:
        with open(rc_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().split("\n")
    except OSError:
        return None
    if SENTINEL not in lines:
        return None
    start = lines.index(SENTINEL)
    for end_marker in (SENTINEL_END, _LEGACY_BLOCK_END):
        if end_marker in lines[start:]:
            end = lines.index(end_marker, start)
            return "\n".join(lines[start : end + 1])
    return "\n".join(lines[start:])


def _render_block(guard_src: str) -> str:
    return (
        f"{SENTINEL}\n"
        "# Graceful no-op if agent-klabauter absent or python3 missing: the -f check + eval's 2>/dev/null +\n"
        "# the emitter's own fail-open behavior combine to make this safe to source unconditionally.\n"
        "# -f, not -x: the guard is interpreter-invoked and ships 100644 like the rest of agent-klabauter's bin/.\n"
        f'_cc_fsize_guard="{guard_src}"\n'
        'if [ -f "$_cc_fsize_guard" ]; then eval "$(python3 "$_cc_fsize_guard" 2>/dev/null)"; fi\n'
        "unset _cc_fsize_guard\n"
        f"{SENTINEL_END}"
    )


def _strip_existing_block(text: str) -> str:
    from coordinator_core.install.shell_rc_guard import _strip_block_text

    lines = text.split("\n")
    start = lines.index(SENTINEL)
    end_marker = SENTINEL_END if SENTINEL_END in lines[start:] else _LEGACY_BLOCK_END
    return _strip_block_text(text, SENTINEL, end_marker)


def main(argv: List[str]) -> int:
    check_only = "--check-only" in argv

    rc_override: Optional[str] = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--rc":
            if i + 1 >= len(argv):
                print(f"{_PROG}: --rc requires a value", file=sys.stderr)
                return 1
            rc_override = argv[i + 1]
            i += 2
        else:
            i += 1

    agent_klabauter_clone = resolve_agent_klabauter_clone()
    guard_src = os.path.join(agent_klabauter_clone, "bin", "shell-init-guard.py") if agent_klabauter_clone else ""

    if not agent_klabauter_clone:
        print(
            "shell_init_guard: skipped (agent-klabauter not registered — "
            "set REPO_PROJECT_MAKIMA or machine-local repos.agent_klabauter)"
        )
        return 0

    if not os.path.isfile(guard_src):
        print(f"shell_init_guard: skipped (guard script absent: {guard_src})")
        return 0

    if not os.access(guard_src, os.R_OK):
        print(f"shell_init_guard: skipped (guard script unreadable: {guard_src})")
        return 0

    rc_path = _resolve_rc_path(rc_override)

    desired = _render_block(guard_src)
    existing = _existing_block(rc_path)

    if existing == desired:
        print(f"shell_init_guard: ready (no-op) ({rc_path}{_shell_coverage_note()})")
        return 0

    if check_only:
        if existing is None:
            print(f"shell_init_guard: check failed: sentinel absent in {rc_path} (would install)")
        else:
            print(f"shell_init_guard: check failed: block in {rc_path} differs from the resolved engine's (would update)")
        return 1

    from coordinator_core.install import substrate as _substrate_mod
    from coordinator_core.install.uninstall_legs import _atomic_write_text

    blocked = _substrate_mod._refuse_machine_mutation(
        rc_path, what=f"write the shell-init guard block into {rc_path}", check_temp_path=False,
    )
    if blocked:
        print(f"shell_init_guard: failed ({blocked})")
        return 1

    try:
        text = ""
        if os.path.isfile(rc_path):
            with open(rc_path, "r", encoding="utf-8", errors="replace", newline="") as fh:
                text = fh.read()
        if existing is not None:
            text = _strip_existing_block(text)
        separator = "" if not text or text.endswith("\n") else "\n"
        _atomic_write_text(Path(rc_path), f"{text}{separator}\n{desired}\n")
    except OSError as exc:
        print(f"{_PROG}: failed to write rc block: {exc}", file=sys.stderr)
        print(f"shell_init_guard: failed ({exc})")
        return 1

    verb = "installed" if existing is None else "updated"
    # DR-276: declared AFTER the write lands, matching the append-integrator-
    # dispositions reference — the contract is a report of what was ACTUALLY
    # written, not of an intended surface.
    declare_write(rc_path)

    print(f"shell_init_guard: {verb} ({rc_path}{_shell_coverage_note()})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
