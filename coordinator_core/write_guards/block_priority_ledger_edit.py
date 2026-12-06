"""coordinator_core.write_guards.block_priority_ledger_edit — hard-deny guard.

Path-matched deny on hand-edits to the resolved central `priority-ledger/`
directory (`docs/plans/2026-07-26-priority-ledger.md` § Storage location,
chunk C9a). The ledger is central state (`state/ledgers/` per
`coordinator/docs/wiki/state-placement-law.md:36`), resolved through
`coordinator-state-root.py --central` — never a literal `state/
priority-ledger/` string baked into an op. This guard's OWN match, though,
is deliberately a path-TAIL regex (mirroring the now-retired
`block_tracker_edit.py`'s shape exactly — deleted under the tracker-render
retirement plan, `docs/plans/2026-08-14-retire-the-handoff-tracker-and-project-
tracker-renders.md`; cited here only as design provenance, not a live sibling),
not a resolve-and-compare against
`coordinator_core.state_root.coordinator_state_root(central=True)`: a
tail match survives worktree moves and avoids paying that resolver's
subprocess-fallback cost on every Write/Edit/MultiEdit/NotebookEdit in the
fleet, and the varying part of the physical root (the machine-local
Agent-klabauter-repo prefix) is exactly what a tail match never hardcodes — only the
constant `state/priority-ledger/` segment is literal, same discipline as the
retired `block_tracker_edit.py`'s `state/(handoff-tracker|doe-handoff-
tracker)\\.md` (module deleted; cited for design provenance only).

`priority.set` (CLI trampoline `coordinator/bin/priority-set.py`, mirroring
`set-goal-kr-status.py`'s naming) is the SOLE ledger writer (plan chunk C3):
it stamps `set_by`/`set_at`/`source` and writes atomically via
`locked_rmw`, with post-write schema validation gating the write. A
hand-edit bypasses all three — the exact failure shape the retired
`block_tracker_edit.py` and `block_memo_status_hand_edit.py` already close
for their own disk-truth surfaces; this is not a novel escalation.

Design-as-offers (load-bearing, not stylistic — plan C9a): the denial reason
LEADS with the op to call instead ("did you mean `priority-set`?"), never a
bare refusal — a guard that only says no fights the agent's eagerness
instead of redirecting it.

Guards match CONDITIONS, not containers — a dedicated directory is what
makes this guard trivially correct, and is one of the reasons the PM
priority tier is a ledger directory rather than frontmatter (plan C9a body).

Negative-spec:
  - Does NOT match the intent inbox (a sibling directory under the same
    central root, per § Storage location) — scope is exactly
    `priority-ledger/`, nothing adjacent.
  - Does NOT resolve the central root at check-time (see rationale above) —
    a path-tail match on the constant directory segment only.
  - Does NOT read stdin — the engine passes `payload` directly.
  - Never raises: any unexpected input shape or internal error is treated as
    ALLOW (fail-open on error), matching every sibling guard's
    `set -uo pipefail` (`-e` omitted)-equivalent fail-open discipline.
CLASS = "hard-deny"; the policy point (`machine_profile.apply_guard_level`)
leaves the deny on an author box and downgrades it to a warning on a consumer box.

Spec backlink: coordinator-content-repo:pln-priority-ledger-durable-pm-pri-817d40 (chunk C9a)
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Optional

from coordinator_core.bash_guards._helpers import operator_override_note
from coordinator_core._hook_envelope import deny

CLASS = "hard-deny"
MATCHERS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]
PRIORITY = 114

_OVERRIDE_ENV_VAR = "COORDINATOR_OVERRIDE_PRIORITY_LEDGER_EDIT"

_LEDGER_RE = re.compile(r"(^|/)state/priority-ledger/[^/]+$")


def _extract_file_path(tool_name: str, tool_input: Dict[str, Any]) -> str:
    if tool_name == "NotebookEdit":
        return tool_input.get("notebook_path") or ""
    return tool_input.get("file_path") or ""


def _normalize(file_path: str) -> str:
    normalized = file_path.replace("\\", "/")
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    return normalized


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        if os.environ.get(_OVERRIDE_ENV_VAR, "0") == "1":
            return None

        tool_name = payload.get("tool_name") or ""
        if tool_name not in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            return None

        tool_input = payload.get("tool_input") or {}
        if not isinstance(tool_input, dict):
            return None

        file_path = _extract_file_path(tool_name, tool_input)
        if not file_path:
            return None

        file_path_norm = _normalize(file_path)

        if not _LEDGER_RE.search(file_path_norm):
            return None

        _note = operator_override_note(_OVERRIDE_ENV_VAR, payload=payload)
        reason = (
            "Use instead:\n"
            f"  {file_path}: run `priority-set` (op `priority.set`) instead of "
            "hand-editing this disk-truth ledger — skips its provenance stamp, "
            "atomic write, and schema check."
            + ("\n\n" + _note if _note else "")
        )

        return deny("PreToolUse", reason)
    except Exception:
        return None
