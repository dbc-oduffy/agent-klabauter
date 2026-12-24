"""Which run step (a `RUN_PHASES` value) a phase title, agent label or host op starts."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit.work_label import WORK_LABEL_PREFIX

_TESTING_LABELS = frozenset(
    {"verify-tests", "verify-tests-sidecar", "test:terminal", "test:terminal-falsifier"}
)
_VERIFYING_LABELS = frozenset(
    {"verify", "verify-acceptance", "overlay-verify", "ledger-reverify", "remnant-reverify", "remnant-rejudge"}
)
_COMMITTING_LABELS = frozenset({"commit", "halt-commit"})
_PLAN_AUTHOR_LABELS = frozenset({"plan", "plan-revise", "plan-patch", "plan-prep-repair"})
_TITLE_STEPS = {"commit": "committing", "execute": "executing", "review": "review", "verify": "verifying"}
_OP_STEPS = {
    "verify.host_test_leg": "testing",
    "verify.host_overlay": "verifying",
    "dispatch.host_land_run": "committing",
    "dispatch.land_run": "committing",
    "dispatch.terminal_commit": "committing",
}


def phase_for_step(title: str | None, label: str | None) -> str:
    """The step an agent `label` or else a phase `title` (any case) starts; "" when neither names one."""
    label = label or ""
    if label in _TESTING_LABELS or label.startswith("verify:wave-"):
        return "testing"
    if label in _VERIFYING_LABELS:
        return "verifying"
    if label in _COMMITTING_LABELS or label.startswith("commit:wave-"):
        return "committing"
    if label.startswith(WORK_LABEL_PREFIX):
        return "executing"
    if "review" in label:
        return "review"
    if label in _PLAN_AUTHOR_LABELS:
        return "plan-author"
    return _TITLE_STEPS.get((title or "").casefold(), "")


def phase_for_op(op: str | None) -> str:
    """The step a host `op` starts; "" for any other op."""
    return _OP_STEPS.get(op or "", "")
