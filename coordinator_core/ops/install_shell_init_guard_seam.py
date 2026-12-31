"""
coordinator_core.ops.install_shell_init_guard_seam — bakes the shell-init
resource-cap guard into the operator's interactive rc file.

Agent-klabauter owns both halves (PM ruling 2026-09-30): this installer and
`bin/shell-init-guard.py`, the one spelling of the guard lines. Coordinator-content-repo
only invokes the installer, from its install commands.

Purpose: resolve the engine root that carries the guard (`REPO_PROJECT_MAKIMA`,
then the running engine tree, then the machine-local registry), load
`bin/shell-init-guard.py` from it in-process, and write the guard's two
shell lines as literals into a sentinel-delimited block in the rc file
selected from SHELL. A shell start then spawns no interpreter and needs no
engine checkout. A machine with no guard to load is a graceful no-op.

`COORDINATOR_OVERRIDE_FSIZE_CAP` is read here, at install time; changing the
cap later means running this installer again.

Contract: emits one `shell_init_guard: <status>` stdout row on every exit
path (the DoE Phase 7 status table reads it).

Existing blocks:
    - A block equal to the fresh render is a silent no-op.
    - A block closed by `SENTINEL_END`, or a pre-C6 block closed by its
      `unset _cc_fsize_guard` line, is replaced where it stands; every byte
      outside it is kept.
    - A `SENTINEL` with neither close cannot be delimited, so nothing is
      written and the row says so.

Negative-spec:
    - Never spawns `shell-init-guard.py` or a shell to obtain the lines, and
      never restates them: a second copy would drift from the emitter.
    - Does NOT gate on the guard script's execute bit. Agent-klabauter's `bin/` is
      committed 100644, and a mode bit does not survive a Windows checkout.
    - Emits a POSIX-shell block ONLY. There is no PowerShell counterpart, so on
      a Windows box whose shell of record is pwsh this seam covers Git Bash
      sessions and nothing else. The status row says so rather than reporting a
      bare `installed`, which an operator reasonably reads as "my sessions are
      guarded".
"""

from __future__ import annotations

import importlib.util
import os
import sys
from typing import List, Optional, Tuple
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
_CAP_ENV = "COORDINATOR_OVERRIDE_FSIZE_CAP"

SENTINEL = "# coordinator-install: interactive-shell resource-cap guard (runaway-file backstop, DR-047 split)"
SENTINEL_END = "# end coordinator-install: interactive-shell resource-cap guard"
"""Closes the `SENTINEL`-opened block, added by chunk C6
(docs/plans/2026-08-06-writer-declared-write-surface-manifest.md), and bounds
the span a later install replaces. A BEGIN-only legacy block is replaced by the
closed form on the next install;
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
                        "the form of the block main() writes -- the guard's two lines "
                        "as literals between both markers."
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
    engine's guard lines, not whichever clone `repos.agent_klabauter` still names."""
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


def _guard_lines(guard_src: str, cap_env: Optional[str]) -> Tuple[List[str], Optional[str]]:
    """The guard's shell lines for `cap_env`, plus its note on an invalid value.

    Loaded from the emitter at `guard_src`, whose docstring pins the two names
    used here."""
    spec = importlib.util.spec_from_file_location("_shell_init_guard_emitter", guard_src)
    if spec is None or spec.loader is None:
        raise ImportError(f"no loader for {guard_src}")
    emitter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(emitter)
    ulimit_line, note = emitter._resolve_ulimit_line(cap_env)
    return [ulimit_line, emitter._FAILGLOB_LINE], note


def _render_block(guard_lines: List[str]) -> str:
    return "\n".join(
        [
            SENTINEL,
            f"# Written by {_PROG}. To change the cap, set {_CAP_ENV}",
            "# and run the installer again; `ulimit -S -f unlimited` lifts it in one shell.",
            *guard_lines,
            SENTINEL_END,
        ]
    )


def _block_spans(rc_bytes: bytes) -> Optional[List[Tuple[int, int]]]:
    """`(start, end)` byte offsets of every guard block, or None if one has no close.

    A line's trailing `\r` is ignored when matching markers, so a block in a
    CRLF rc file is found rather than appended a second time. `end` stops before
    the closing line's `\n`."""
    begin, close, legacy_close = (m.encode("utf-8") for m in (SENTINEL, SENTINEL_END, _LEGACY_BLOCK_END))
    lines: List[Tuple[bytes, int, int]] = []
    offset = 0
    for raw in rc_bytes.split(b"\n"):
        lines.append((raw.rstrip(b"\r"), offset, offset + len(raw)))
        offset += len(raw) + 1

    begins = [i for i, (text, _, _) in enumerate(lines) if text == begin]
    spans: List[Tuple[int, int]] = []
    for n, first in enumerate(begins):
        body = lines[first : begins[n + 1] if n + 1 < len(begins) else len(lines)]
        # trap: a pre-bake block holds the `unset` line AND `SENTINEL_END`, so the
        # END marker is tried first or the close would be left behind.
        for marker in (close, legacy_close):
            ends = [stop for text, _, stop in body if text == marker]
            if ends:
                spans.append((body[0][1], ends[0]))
                break
        else:
            return None
    return spans


def _with_block(rc_bytes: bytes, spans: List[Tuple[int, int]], block: bytes) -> bytes:
    """`rc_bytes` with its first guard block replaced by `block` and any further one dropped."""
    if not spans:
        separator = b"" if not rc_bytes or rc_bytes.endswith(b"\n") else b"\n"
        return rc_bytes + separator + b"\n" + block + b"\n"
    for start, end in reversed(spans[1:]):
        rc_bytes = rc_bytes[:start] + rc_bytes[end + 1 :]
    start, end = spans[0]
    return rc_bytes[:start] + block + rc_bytes[end:]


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

    try:
        guard_lines, note = _guard_lines(guard_src, os.environ.get(_CAP_ENV))
    except Exception as exc:
        print(f"shell_init_guard: failed (cannot load the guard lines from {guard_src}: {exc})")
        return 1
    if note:
        print(note, file=sys.stderr)
    block = _render_block(guard_lines).encode("utf-8")

    rc_bytes = b""
    if os.path.isfile(rc_path):
        try:
            with open(rc_path, "rb") as fh:
                rc_bytes = fh.read()
        except OSError as exc:
            print(f"shell_init_guard: failed ({exc})")
            return 1

    spans = _block_spans(rc_bytes)
    if spans is None:
        why = f"the existing block in {rc_path} has no closing line; delete it and run {_PROG} again"
        if check_only:
            print(f"shell_init_guard: check failed: {why}")
            return 1
        print(f"shell_init_guard: skipped ({why})")
        return 0

    desired = _with_block(rc_bytes, spans, block)
    if desired == rc_bytes:
        print(f"shell_init_guard: ready (no-op) ({rc_path}{_shell_coverage_note()})")
        return 0

    if check_only:
        if not spans:
            print(f"shell_init_guard: check failed: sentinel absent in {rc_path} (would install)")
        else:
            print(f"shell_init_guard: check failed: block in {rc_path} differs from the resolved engine's (would update)")
        return 1

    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.install import substrate as _substrate_mod

    blocked = _substrate_mod._refuse_machine_mutation(
        rc_path, what=f"write the shell-init guard block into {rc_path}", check_temp_path=False,
    )
    if blocked:
        print(f"shell_init_guard: failed ({blocked})")
        return 1

    try:
        # trap: os.replace onto a symlink replaces the link, and a dotfiles-managed
        # rc file is one; the write goes to its target.
        atomic_write_bytes(os.path.realpath(rc_path), desired)
    except OSError as exc:
        print(f"{_PROG}: failed to write rc block: {exc}", file=sys.stderr)
        print(f"shell_init_guard: failed ({exc})")
        return 1

    verb = "updated" if spans else "installed"
    # DR-276: declared AFTER the write lands, matching the append-integrator-
    # dispositions reference — the contract is a report of what was ACTUALLY
    # written, not of an intended surface.
    declare_write(rc_path)

    print(f"shell_init_guard: {verb} ({rc_path}{_shell_coverage_note()})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
