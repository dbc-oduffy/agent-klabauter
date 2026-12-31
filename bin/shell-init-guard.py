#!/usr/bin/env python3
"""
bin/shell-init-guard.py — pure stdout emitter for the interactive-shell resource-cap guard.

Purpose: Prints two POSIX-sh guard lines (`ulimit -S -f <blocks>` + a `command -v`-guarded
`shopt -s failglob`) that the calling shell evaluates directly. SHELL-AGNOSTIC, not bash-only:
the lines land in zsh rc files too, and `shopt` is a bash builtin — see `_FAILGLOB_LINE`.

Agent-klabauter owns both this emitter and the rc block (PM ruling 2026-09-30).
`coordinator_core.ops.install_shell_init_guard_seam` loads this module at install time and
bakes the lines into the block as literals, so a shell start does not run this script. Its
import contract is `_resolve_ulimit_line` and `_FAILGLOB_LINE`: renaming either breaks the
installer. Blocks written before the bake still run

    eval "$(python3 <path>/bin/shell-init-guard.py 2>/dev/null)"

until the installer next runs, so the stdout form stays.

Cap resolution (see docs/plans and cross-repo spec below for full contract):
  - unset / empty            -> default cap, 8 GiB (8388608 blocks)
  - "unlimited" (any case/ws) -> ulimit -S -f unlimited
  - positive integer N >= 1  -> N GiB, emit ulimit -S -f <N * 1048576>
  - anything else (invalid)  -> default cap on stdout + a `# coordinator: ignored
                                 invalid COORDINATOR_OVERRIDE_FSIZE_CAP=<value>` comment
                                 on stderr (discarded by the eval's `2>/dev/null`)

`ulimit -f`'s unit is 1024-byte (1 KiB) blocks on both Linux and macOS; 1 GiB = 1048576
blocks.

Negative-spec:
  - stdlib-only. No third-party imports, and no work at import time beyond definitions.
  - Pure emitter: no file writes, no other side effects. stdout is the only channel that
    matters to the caller.
  - Uses the SOFT limit only (`ulimit -S -f`), never the hard limit — a guardrail an
    operator can still raise within the hard ceiling, not a wall.
  - stdout is eval-only: nothing may reach stdout except the two guard lines. A stray
    traceback or stray text on stdout would brick every terminal that evals this output.
  - "Fail-open" here means "never wedge the session" — it does NOT mean "emit unlimited
    on error". Any internal error still emits the safe default (8 GiB cap + failglob) to
    stdout and exits 0.

Spec: cross-repo/inbox/2026-07-11-claude-central-em-shell-init-guard-emitter-script.md
"""

from __future__ import annotations

import sys

_DEFAULT_CAP_GIB = 8
_BLOCKS_PER_GIB = 1048576
_DEFAULT_CAP_BLOCKS = _DEFAULT_CAP_GIB * _BLOCKS_PER_GIB

_FAILGLOB_LINE = "if command -v shopt >/dev/null 2>&1; then shopt -s failglob; fi"
"""The failglob guard line, emitted for EVERY shell and therefore guarded.

`shopt` is a bash builtin. This line runs in whichever rc file the installer
wrote it into, and on macOS that is `~/.zshrc` by default --
where a bare `shopt -s failglob` printed `(eval):2: command not found: shopt`
on every single new interactive shell (klabauter#1, reported from a clean
macOS 15.5 install). Noise on every shell start, on the fleet's most common
desktop platform.

Guarded rather than shell-branched because this script does not know its
target shell: `install-shell-init-guard-seam` writes the same line into bash
and zsh rc files, so the emitter has no reliable signal to branch on and a
guess would be wrong for whichever file it guessed against. `command -v` is
POSIX and works in both shells.

Emitting NOTHING for zsh would also have been correct on intent -- zsh errors
on a failed glob by default, so the behaviour this line buys in bash is
already zsh's default (the reporter's own observation). The guard form is
preferred anyway: it states the intent in one place for every shell, rather
than encoding "zsh already does this" as an absence that a later reader has
to rediscover.

Defined once because the same line is emitted from three sites (main()'s
normal path, its inner except, and __main__'s last-resort fallback); a
literal at each was three chances to fix two of them."""
_ENV_VAR = "COORDINATOR_OVERRIDE_FSIZE_CAP"


def _resolve_ulimit_line(raw_value: str | None) -> tuple[str, str | None]:
    """Resolve COORDINATOR_OVERRIDE_FSIZE_CAP into a ulimit line + optional stderr note.

    Returns (ulimit_line, stderr_comment_or_None). Never raises — any unparseable input
    falls through to the safe default cap, with the offending value echoed to the second
    return slot for the caller to route to stderr.
    """
    if raw_value is None:
        return f"ulimit -S -f {_DEFAULT_CAP_BLOCKS}", None

    trimmed = raw_value.strip()
    if trimmed == "":
        return f"ulimit -S -f {_DEFAULT_CAP_BLOCKS}", None

    if trimmed.lower() == "unlimited":
        return "ulimit -S -f unlimited", None

    if not (trimmed.isascii() and trimmed.isdigit()):
        comment = f"# coordinator: ignored invalid {_ENV_VAR}={raw_value}"
        return f"ulimit -S -f {_DEFAULT_CAP_BLOCKS}", comment

    try:
        n = int(trimmed)
    except ValueError:
        comment = f"# coordinator: ignored invalid {_ENV_VAR}={raw_value}"
        return f"ulimit -S -f {_DEFAULT_CAP_BLOCKS}", comment

    if n < 1:
        comment = f"# coordinator: ignored invalid {_ENV_VAR}={raw_value}"
        return f"ulimit -S -f {_DEFAULT_CAP_BLOCKS}", comment

    return f"ulimit -S -f {n * _BLOCKS_PER_GIB}", None


def main() -> int:
    try:
        import os

        raw_value = os.environ.get(_ENV_VAR)
        ulimit_line, stderr_comment = _resolve_ulimit_line(raw_value)
    except Exception:
        ulimit_line = f"ulimit -S -f {_DEFAULT_CAP_BLOCKS}"
        stderr_comment = None

    try:
        print(ulimit_line)
        print(_FAILGLOB_LINE)
        if stderr_comment:
            print(stderr_comment, file=sys.stderr)
    except Exception:
        pass

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        try:
            print(f"ulimit -S -f {_DEFAULT_CAP_BLOCKS}")
            print(_FAILGLOB_LINE)
        except Exception:
            pass
        sys.exit(0)
