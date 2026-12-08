"""coordinator_core.write_guards.nudge_em_code_dispatch — hard-deny guard for EM hand writes to product code.

Fan-in port of the retired DoE PreToolUse(Write|Edit|MultiEdit) shim
`coordinator/hooks/scripts/nudge-em-code-dispatch.py`, which was itself a
thin stdin->stdout trampoline over this same module's `op()` function
(`coordinator_core.hooks.nudge_em_code_dispatch`). Per the porting contract
(`write_guards/INTERFACE.md`) and the wave map's C9 slot this is a
smallest-full-port: the guard interface (`check(payload)`) wraps
the existing `op(payload)` call rather than re-implementing or moving its
logic. `op()` already contains the full line-for-line port of the JS
predecessor (bootstrap/out-of-repo carve-out, executor-type derivation,
pending-dispatch artifact, sentinel suppression) — nothing here duplicates
that.

CLASS/MATCHERS/PRIORITY convention per docs/wiki/write-guard-priority-bands.md
(the real SSOT -- the prior citation, state/plan-sidecars/2026-07-29-hook-
fan-in-write-path.priority-map.md, named a file that was never written).

CLASS is hard-deny: the guard runs in the hard-deny phase, ahead of every advisory, and
the deny envelope `op()` returns is passed through unchanged. The main EM is denied a
product-code write in the cases `hooks.nudge_em_code_dispatch.op` names; terminal
engine-failure recovery and a recorded PM hand-work turn admit it. MATCHERS is
`Write|Edit|MultiEdit` only — NOT `NotebookEdit` — taken from the live `hooks.json`
registration for `nudge-em-code-dispatch.py` (idx 3).

Subagent and inside-engine worker payloads (`is_non_em_worker_payload`) are never
nagged or denied as an EM. The one deny is a spawn of a live warp run that has bound
no sizing (its size stage), attributed by its spawn transcript dir, writing a product
file (`coordinator_core.hooks.nudge_em_code_dispatch._size_stage_write_deny`). This
module re-implements none of that; it delegates to `op()`.

Fail-open: `op()` is called inside a bare try/except that returns `None` on any failure
(DR-402: a guard that cannot run allows).

Spec backlink: coordinator-content-repo:pln-hook-fan-in-fold-the-pretoolus-27c1e9 § C9
Source: coordinator/hooks/scripts/nudge-em-code-dispatch.py
"""

from __future__ import annotations

from coordinator_core.hooks.nudge_em_code_dispatch import op as _op

CLASS = "hard-deny"
MATCHERS = ["Write", "Edit", "MultiEdit"]
PRIORITY = 95


def check(payload: dict) -> dict | None:
    try:
        result = _op(payload)
    except Exception:
        return None
    return result or None
