"""Contract for the fleet checkout inventory: checkout kinds, record shape, caller attribution, reuse slot path.

Pure data and string matching; stdlib only, no I/O. The inventory op and the verified-checkout reuse
path both import from here so the kinds and the slot location have one definition.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

KINDS = ("primary", "agent_worktree", "engine_snapshot", "em_duplicate")

# Fallback reuse slot for the clean-clone proof. Deliberately NOT under isolated_clone._SCRATCH_RELPATH
# ("scratch", "benchmark-clones"): that reaper sweeps stale clones there and would delete a live slot.
REUSE_SLOT_RELPATH = ("scratch", "checkout-reuse.noindex")

# Caller of the persistent clean_overlay_verify mirror pool (a directory named by MIRROR_DIRNAME).
MIRROR_CALLER = "clean_overlay_verify"

# Engine clone directory prefix -> the engine module that mints it. Benchmark prefixes are the
# `prefix=` arguments at isolated_clone.mkdtemp_for_clone / fresh_git_clone / record_fixture_repo
# call sites; the last two clip their prefix to four characters plus a dash, so those appear clipped.
CALLER_PREFIXES: dict[str, str] = {
    "ccp-": "clean_clone_proof",
    "bgcps-": "bash_guard_commit_path_spawns",
    "cgp-": "cold_guard_path_cost",
    "dec-": "door_dead_engine_cold_leg",
    "engine-op-overhead-": "engine_op_overhead",
    "g-": "guard_held_pool_degraded_verdict",
    "hstage-": "halted_stage_kept_paths_budget",
    "host-session-late-response-": "host_session_late_response_bench",
    "lgrp-": "land_gate_reach_profile",
    "lr-": "land_run_slow_disk_profile",
    "meas-": "measure",
    "lrhl-": "land_run_leg_budget_profile",
    "rp-d-": "review_prep_dirty_worktree",
    "rp-p-": "review_prep_peer_scale",
    "percolate-git-native-cost-": "percolate_publish_git_native_cost",
    "rea_write_bench_": "rea_ledger_write_bench",
    "spooldrain-": "spool_drain_readiness",
    "legs-": "submit_ask_hook_to_reply_legs",
    "bb-": "submit_bug_blitz_door_outcomes",
    "whc-": "warm_handover_converge_bench",
    "rsb-": "warm_restart_stall_bench",
    "warm-write-stall-probe-": "warm_write_stall_probe",
    "bench-": "usage_ledger_bench",
}


def caller_for_dirname(dirname: str) -> str | None:
    """Return the engine caller whose clone prefix starts `dirname` (longest prefix wins), else None."""
    best = ""
    for prefix in CALLER_PREFIXES:
        if dirname.startswith(prefix) and len(prefix) > len(best):
            best = prefix
    return CALLER_PREFIXES[best] if best else None


@dataclass(frozen=True)
class CheckoutRecord:
    """One git checkout of the repo: where, what kind, who made it, and what it costs now."""

    path: str
    kind: str
    caller: str
    disk_bytes: int
    cpu_seconds: float
    avoidable: bool
    head_sha: str | None
    evidence: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown checkout kind {self.kind!r}; expected one of {KINDS}")
        if self.avoidable != (self.kind == "em_duplicate"):
            raise ValueError("avoidable is True for em_duplicate only")

    def to_json(self) -> dict[str, Any]:
        """JSON-ready dict of this record (evidence as a list)."""
        out = asdict(self)
        out["evidence"] = list(self.evidence)
        return out
