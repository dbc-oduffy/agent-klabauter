"""
coordinator_core.hooks — advisory and bookkeeping hook op handlers package.

Purpose: Namespace for coordinator_core hook op implementations. Each sub-module
self-registers its handler via register_op() at import time under the "hooks.<name>"
method namespace. Importing this bare package NEVER populates the op-registry —
registration is lazy unconditionally, with no flag or channel to arm it: a caller
must trigger a targeted per-op import itself (OP_MODULE_MAP maps each hooks.* key to
its owning coordinator_core.hooks.<module>; coordinator_core.ipc's hooks-scoped
registry-miss fallback fires only on map drift), or call _eager_import_all() directly
for the rare full-registration need.

Every hook module that calls register_op() MUST be listed in _EAGER_HOOK_MODULES
below. A module left out of that list still registers its op whenever some
unrelated importer happens to pull it in directly, but _eager_import_all() (the
only remaining full-load routine) will not force it, so any caller relying on that
routine for completeness silently misses it. context_pressure_precompact was
exactly this shape until 2026-07-22, when it was still an import-order hazard
rather than a "not in the table" hazard — the failure mode this list closes off.

Lazy hook registration (docs/plans/2026-08-06-windows-hot-path-less-work-per-
interpreter.md § C1, made unconditional 2026-08-22 — the import-path-costs-nothing
sprint, mirroring coordinator_core.ops's own C6 retirement): a hook entrypoint
needing exactly one module (e.g. track-touched-files.py importing only
coordinator_core.hooks.track_touched_files) used to pay for all 20 registrations
and their full transitive import graph (measured ~0.609s min unarmed vs 0.079s
armed on `example-cockpit-repo-93`'s box) just to reach the one it wanted, because
importing this package always ran its __init__.py to completion first. A two-channel
flag (`COORDINATOR_CORE_LAZY_OPS` env var / `sys._coordinator_core_lazy_ops`
in-process attribute) — REUSED VERBATIM from coordinator_core.ops's own
now-retired channel, never a hooks-specific one — used to gate this package's
eager-import block; both channels, and the writers that armed the in-process one,
are retired. Every consumer of a bare `import coordinator_core.hooks` (including
Coordinator-content-repo's seven hook scripts that still call the sibling repo's own
`_arm_lazy_ops()`, defined in that repo's `coordinator/hooks/scripts/_engine_root.py`
(theirs, not ours — do not go looking for it here); that call becomes a harmless
no-op the moment nothing here reads the channel it arms) now goes through the
targeted-import or SAFE FALLBACK paths below instead of relying on package-init to
populate the registry as a side effect.

_eager_import_all() is exposed for two callers: (1) coordinator_core.ipc's
registry-miss SAFE FALLBACK — if a hooks.* op is absent from OP_MODULE_MAP (or a
mapped import didn't register it — map drift), the fallback calls this function
directly to force full registration regardless of whatever partial state this
package is already in; and (2) `ops/session/guard_roster_ops.py`'s
`list_ported_advisory_ops()`, which needs an exhaustive roster and cannot rely on
whatever has been imported so far in-process. Idempotent — re-importing an
already-imported submodule is a cheap no-op, so this is what makes an
incomplete/stale map (or a caller invoked before anything else has imported
hooks) degrade to today's correctness rather than to a broken dispatch or a
truncated roster. Pinned for C2 (coordinator_core.ipc's registry-miss fallback):
call `coordinator_core.hooks._eager_import_all()` — zero arguments, returns None.

Advisory hook ops ported from ~/.claude advisory/nudge command hooks (pcore-04, D4):
    nudge_foreground_agent_dispatch  — deny gate (foreground dispatches bounce back for
                                       the EM to reissue backgrounded); bg-capable
                                       calibration (D7). The 2026-07-29 updatedInput
                                       reroute was reverted 2026-07-30 — it did not bind
                                       run_in_background on harness 2.1.220.
                                       MUTATING despite sitting in the advisory group: its
                                       calibration marker is a .coordinator-local/coordinator-sessions/
                                       sentinel write — see authz/classification.py
    suggest_sonnet_research          — advisory; subagent suppression via agent_id
    nudge_em_code_dispatch           — denies EM code writes; subagent + session suppression
    nudge_unauthorized_handoff       — advisory; PostToolUse translation; env-hatch re-plumb
    postuse_advisory_dispatch        — advisory; context-pressure + runtime-tripwire
    nudge_named_agent_report_delivery — advisory; PreToolUse Agent; warns that a NAMED
                                       dispatch (Agent-teams teammate) does not deliver
                                       its final report to the parent the way an unnamed
                                       background subagent does

Bookkeeping hook ops (pcore-08, D1) — write .coordinator-local/coordinator-sessions/ session-runtime:
    track_touched_files      — dedup-append to touched.txt (session + agent); MUTATING
    agent_completion_log     — jsonl append to logs/agent-audit.jsonl; MUTATING
    track_dispatched_agents  — tab-delimited dedup + collision rewrite; MUTATING
    workflow_step_dispatch   — SubagentStart/Stop advisory; a stop settles own-edit windows; MUTATING

Bookkeeping hook op (W4b) — writes the PreCompact sentinel + state snapshot to tempdir:
    context_pressure_precompact — compaction sentinel + state file; MUTATING
    idle_compact_advisory       — UserPromptSubmit advisory naming a watcher-injected /compact
    em_submit_injection         — UserPromptSubmit/PreToolUse advisory injecting the literal engine-ask
                                  submit call for an unattended EM session; one session-hub marker; MUTATING
    ue_research_first           — SessionStart/UserPromptSubmit example-game-repo research-first nag; COMPUTE_ONLY

Zero-tool-use detection ops (cross-repo coordinator-content-repo contract, Stage 1 write / Stage 2 read).
Naming note: the store holds one record per verified tool-use count, not only zero —
`kind: "zero-tool-use"` names the detector, not a content filter; see
subagent_zero_tool_use's module docstring ("Naming note") before adding a consumer.
    subagent_zero_tool_use          — SubagentStop; counts tool_use blocks, durable-writes
                                       ONLY on a verified count (every count, not only
                                       zero — deliberately no zero-gate); MUTATING
    subagent_zero_tool_use_surface  — thin pure-read surface over that per-session store;
                                       returns ALL records unfiltered as structured
                                       JSON-RPC data, not an advisory — caller filters
                                       tool_use_count itself
    subagent_zero_tool_use_resolve  — Stage 3; pull/poll per-agent_id verdict over that
                                       same store, independent of SubagentStop having
                                       fired for THIS caller; DOES filter to
                                       tool_use_count == 0 for its "zero-tool-use"
                                       verdict; returns structured data

Subagent arrival-check op (cross-repo coordinator-content-repo contract, sibling of the zero-tool-use
trio above — different question, same pull/poll posture):
    subagent_arrival_check          — pull/poll: classify one agent_id as
                                       arrived/running/unknown by tailing ONLY that
                                       subagent's own transcript (last record, never a
                                       full-file parse); fails toward "running"/"unknown",
                                       never a false "arrived"; returns structured data
    subagent_arrival_record         — SubagentStop write (MUTATING): appends one
                                       arrival row per stopped agent_id under the git
                                       common dir; always returns no advisory

Receiver-state sensor op (cross-repo coordinator-content-repo contract, source memo
2026-08-14-coordinator-content-repo-em-receiver-state-sensor-seam.md) — thin op over
session.receiver_state, the detection half of the receiver-state split (DoE owns the
transport/hook-registration half):
    receiver_state_sensor           — Stop/SubagentStop; writes this session's own
                                       PAUSED/PRODUCING/UNKNOWN verdict to a NEW sibling
                                       file (.coordinator-local/coordinator-sessions/<sid>/
                                       receiver-state.json); MUTATING

Sidecar-fill surfacing op (run-report sidecar contract, surfacing half of the
2026-08-15 break-class gap — detection is
coordinator_core.subagent_sandbox.detect_unfilled_sidecar):
    subagent_sidecar_fill_check     — PostToolUse-Agent; re-scans this session's
                                       own state/subagent-share/<session_id>/ and
                                       advises (post_advisory, never blocking)
                                       only when a sidecar is status: open with
                                       no agent-authored body; compute + advise,
                                       no durable write of its own

Spec backlinks:
    docs/plans/2026-07-04-pcore-04-advisory-hook-ops-agent-klabauter-engine.md
    docs/plans/2026-07-04-pcore-08-async-bookkeeping-hooks-engine-vs-mcp.md
    cross-repo/inbox/2026-07-25-coordinator-content-repo-em-zero-tool-use-detection-engine-op-contract.md
    cross-repo/inbox/2026-07-25-coordinator-content-repo-em-zero-tool-use-detection-verdict-viable.md
    docs/plans/2026-08-14-receiver-state-sensor.md
"""

from __future__ import annotations

import importlib
import sys as _sys
import time as _time
import traceback as _traceback
from typing import Dict

# ---------------------------------------------------------------------------
# Eager-import table: dotted module path per hook module that used to be a bare
# `from coordinator_core.hooks import X` statement. Kept as data (mirroring
# coordinator_core.ops._EAGER_OP_MODULES) so _eager_import_all() is a single
# loop rather than 20 duplicated import lines, and so it can be re-invoked
# on demand (C2's registry-miss fallback and guard_roster_ops.py's roster
# call) without re-running module-level code. Retained deliberately, not
# apparatus residue — mirroring C6's own note for _EAGER_OP_MODULES: it is
# the table _eager_import_all() iterates, so retaining the function retains
# the list.
# ---------------------------------------------------------------------------
_EAGER_HOOK_MODULES: list[str] = [
    "coordinator_core.hooks.nudge_foreground_agent_dispatch",
    "coordinator_core.hooks.nudge_named_agent_report_delivery",
    "coordinator_core.hooks.suggest_sonnet_research",
    "coordinator_core.hooks.nudge_em_code_dispatch",
    "coordinator_core.hooks.nudge_unauthorized_handoff",
    "coordinator_core.hooks.postuse_advisory_dispatch",
    "coordinator_core.hooks.track_touched_files",
    "coordinator_core.hooks.agent_completion_log",
    "coordinator_core.hooks.workflow_step_dispatch",
    "coordinator_core.hooks.track_dispatched_agents",
    "coordinator_core.hooks.agent_postuse_dispatch",
    "coordinator_core.hooks.event_dispatch",
    "coordinator_core.hooks.context_pressure_precompact",
    "coordinator_core.hooks.idle_compact_advisory",
    "coordinator_core.hooks.em_submit_injection",
    "coordinator_core.hooks.ue_research_first",
    "coordinator_core.hooks.postusefailure_cross_repo_memo_remediate",
    "coordinator_core.hooks.postusefailure_path_fault_advisory",
    "coordinator_core.hooks.postuse_subagent_compaction_warning",
    "coordinator_core.hooks.nudge_cross_repo_cwd_boundary",
    "coordinator_core.hooks.guard_config_change_hookstack_selfdefence",
    "coordinator_core.hooks.subagent_zero_tool_use",
    "coordinator_core.hooks.subagent_zero_tool_use_surface",
    "coordinator_core.hooks.subagent_zero_tool_use_resolve",
    "coordinator_core.hooks.subagent_arrival_check",
    "coordinator_core.hooks.subagent_arrival_record",
    "coordinator_core.hooks.subagent_fabrication_check",
    "coordinator_core.hooks.receiver_state_sensor",
    "coordinator_core.hooks.subagent_sidecar_fill_check",
    "coordinator_core.hooks.subagent_review_mark",
    "coordinator_core.hooks.cater_subagent_start",
    "coordinator_core.hooks.nudge_autonomous_askuserquestion",
    "coordinator_core.hooks.record_askuserquestion_answer",
    "coordinator_core.hooks.flag_em_poll_in_flight",
    "coordinator_core.hooks.nudge_em_turn_budget",
    "coordinator_core.hooks.guard_em_prefire_survey",
    "coordinator_core.hooks.submit_engine_ask",
    "coordinator_core.hooks.submit_bug_blitz",
    "coordinator_core.hooks.taskstop_launch_recorder",
    "coordinator_core.hooks.taskstop_reaper",
    "coordinator_core.hooks.agent_stop_reaper",
    "coordinator_core.hooks.sessionend_archive_session",
    "coordinator_core.hooks.watchdog_undischarged_next_move",
    "coordinator_core.hooks.plan_persistence_check",
    "coordinator_core.hooks.runtime_tripwire_em_check",
    "coordinator_core.hooks.stop_dispatch",
    "coordinator_core.hooks.check_claude_md_size",
    "coordinator_core.hooks.derive_global_doctrine_live_copy",
    "coordinator_core.hooks.derive_setup_copies",
    "coordinator_core.hooks.guard_doctrine_surface_ratio",
    "coordinator_core.hooks.guard_doctrine_changelog_prose",
    "coordinator_core.hooks.preuse_write_dispatch",
    "coordinator_core.hooks.guard_python_syntax_on_write",
    "coordinator_core.hooks.guard_posix_invocation_doctrine_write",
    "coordinator_core.hooks.guard_test_tree_git_fixture_spawn",
    "coordinator_core.hooks.guard_handoff_summary_cap_on_write",
    "coordinator_core.hooks.guard_repo_setup_claude_home_refusal",
    "coordinator_core.hooks.nudge_plan_test_surface_tier",
    "coordinator_core.hooks.preuse_agent_dispatch",
    "coordinator_core.hooks.preuse_skill_dispatch",
    "coordinator_core.hooks.preuse_workflow_dispatch",
    "coordinator_core.hooks.preuse_search_dispatch",
    "coordinator_core.hooks.preuse_monitor_dispatch",
    "coordinator_core.hooks.preuse_sendmessage_dispatch",
    "coordinator_core.hooks.enforce_agent_dispatch_mode",
    "coordinator_core.hooks.block_unenumerated_agent_type",
    "coordinator_core.hooks.guard_named_dispatch_tool_restriction",
    "coordinator_core.hooks.guard_host_subagent_bash_ban",
    "coordinator_core.hooks.guard_host_subagent_bash_spawn_shapes",
    "coordinator_core.hooks.preuse_bash_dispatch",
    "coordinator_core.hooks.preuse_workflow_args_inline",
    "coordinator_core.hooks.guard_family_stage_prompt_preamble",
    "coordinator_core.hooks.preuse_bash_bulk_cpu_priority",
    "coordinator_core.hooks.claude_host_session_registry",
    "coordinator_core.hooks.example_retrieval_repo_detect",
    "coordinator_core.hooks.session_start_group_em_autoenter",
    "coordinator_core.hooks.session_start_thread_caps",
    "coordinator_core.hooks.em_engine_nag",
    "coordinator_core.hooks.foreign_hook",
    "coordinator_core.hooks.plugin_script_legs",
    "coordinator_core.hooks.session_start_codex_windowsapps_heal",
    "coordinator_core.hooks.em_presubmit_advisory",
    "coordinator_core.hooks.guard_corpus_first",
    "coordinator_core.hooks.guard_git_merge_dirty_tree",
    "coordinator_core.hooks.postuse_rag_abort_banner",
    "coordinator_core.hooks.preuse_python_thread_caps",
    "coordinator_core.hooks.userpromptexpansion_dispatch",
    "coordinator_core.hooks.block_workflow_foreign_emission",
    "coordinator_core.hooks.guard_agent_route_admission",
    "coordinator_core.hooks.guard_ue_specialist_advisory",
    "coordinator_core.hooks.guard_brief_prescribed_method",
    "coordinator_core.hooks.guard_editor_python_direct",
    "coordinator_core.hooks.block_workflow_unmodeled_agent",
    "coordinator_core.hooks.allow_emitted_workflow_fire",
    "coordinator_core.hooks.nudge_workflow_authoring_trampoline",
    "coordinator_core.hooks.nudge_multiwave_workflow",
    "coordinator_core.hooks.nudge_em_agent_dispatch",
    "coordinator_core.hooks.block_dispatch_suite_invocation",
    "coordinator_core.hooks.strip_worktree_isolation",
    "coordinator_core.hooks.block_worktree_tool",
    "coordinator_core.hooks.block_group_em_agent_cap_grant",
    "coordinator_core.hooks.rewrite_sendmessage_peer_name",
    "coordinator_core.hooks.sessionstart_dispatch",
    "coordinator_core.hooks.sessionstart_async_dispatch",
    "coordinator_core.hooks.assert_em_role",
    "coordinator_core.hooks.sweep_boot",
    "coordinator_core.hooks.session_start_announce_job_mode",
    "coordinator_core.hooks.session_start_register_published_engine",
    "coordinator_core.hooks.repin_cloud_engine_root",
    "coordinator_core.hooks.session_start_watch_presence",
    "coordinator_core.hooks.session_start_cloud_focus",
    "coordinator_core.hooks.session_start_repair_prepare_commit_msg_hook",
    "coordinator_core.hooks.session_start_write_plugin_root_breadcrumb",
    "coordinator_core.hooks.sessionstart_bin_drift_refresh",
    "coordinator_core.hooks.sessionstart_ensure_http_forwarder",
    "coordinator_core.hooks.guard_hook_generation_self_probe",
    "coordinator_core.hooks.session_start_guard_plane_check",
    "coordinator_core.hooks.session_start_resume_plugin_check",
    "coordinator_core.hooks.project_orientation",
    "coordinator_core.hooks.pickup_autofire",
    "coordinator_core.hooks.mise_autofire",
    "coordinator_core.hooks.handoff_segment_inject",
    "coordinator_core.hooks.group_em_autofire",
    "coordinator_core.hooks.group_em_home_autoclaim",
    "coordinator_core.hooks.nudge_initiative_goals_ladder",
    "coordinator_core.hooks.offer_exploration_tier_dispatch",
    "coordinator_core.hooks.observe_config_change",
    "coordinator_core.hooks.observe_post_compact",
    "coordinator_core.hooks.postuse_stop_family_dispatch",
    "coordinator_core.hooks.sessionend_auto_commit",
    "coordinator_core.hooks.subagent_zero_tool_use_detect",
    "coordinator_core.hooks.group_em_park_spool",
    "coordinator_core.hooks.guard_manufactured_blocker",
    "coordinator_core.hooks.guard_turn_intent",
    "coordinator_core.hooks.guard_terminal_review",
    "coordinator_core.hooks.claude_external_registry",
    "coordinator_core.hooks.postuse_declaration_gate",
    "coordinator_core.hooks.subagent_start_unreal_training_notice",
]


# module dotted-path -> the exception raised the last time we tried to import
# it. Populated by _eager_import_all() on a per-module ImportError/Exception;
# cleared on a subsequent successful import of that same module (self-healing
# if the module is fixed mid-process). Mirrors
# coordinator_core.ops._POISONED_MODULES in name and role — read by
# coordinator_core.ipc's dispatch path to turn a registry MISS on a poisoned
# hooks.* module's op into the real cause instead of a generic "Method not
# found".
_POISONED_MODULES: Dict[str, BaseException] = {}


def get_poisoned_modules() -> Dict[str, BaseException]:
    return dict(_POISONED_MODULES)


def _eager_import_all(deadline: "float | None" = None) -> None:
    """Import every hook module, firing each one's register_op(...) side-effect.

    Full-load routine, mirroring coordinator_core.ops._eager_import_all() in
    name, role, AND resilience shape. This is the exact set of imports that
    used to run unconditionally at package-init time before this package's
    lazy-flag retirement (2026-08-22, mirroring coordinator_core.ops's own C6);
    it is now the ONLY way to force complete hooks.* registration — a bare
    `import coordinator_core.hooks` never does — called by C2's registry-miss
    fallback in coordinator_core.ipc and by
    `ops/session/guard_roster_ops.py::list_ported_advisory_ops()`, regardless
    of which submodules (if any) are already imported. Idempotent —
    re-importing an already-imported submodule is a cheap no-op.

    Resilient-and-loud (2026-08-06, mirroring coordinator_core.ops's
    2026-07-21 pattern): each module is imported independently. A single
    module's import failure is:
      1. NOT allowed to prevent any other hook module from registering
         (resilience) — this matters more now than before C2: a hooks.* miss
         on the live dispatch path calls this function synchronously to serve
         ONE op resolution, so a bare loop would let one bad hook module take
         down resolution of every other hooks.* op mid-request.
      2. Printed to stderr immediately, naming the module and the real
         exception (loudness) — never swallowed, never merely debug-logged.
      3. Recorded in _POISONED_MODULES so a later lookup of one of that
         module's ops can raise the real cause.

    `deadline` (a `time.monotonic()` instant) stops the loop once passed; the modules left stay
    unimported and register on their first targeted per-op import. None imports them all.

    Signature pinned for C2 (later wave): zero arguments is valid, returns None.
    """
    for module_path in _EAGER_HOOK_MODULES:
        if deadline is not None and _time.monotonic() >= deadline:
            break
        try:
            importlib.import_module(module_path)
        except Exception as exc:  # noqa: BLE001 — intentional broad catch, see docstring
            _POISONED_MODULES[module_path] = exc
            print(
                f"coordinator_core.hooks: FAILED to import {module_path!r} "
                f"({type(exc).__name__}: {exc}) — its op(s) will NOT be "
                f"registered; the other {len(_EAGER_HOOK_MODULES) - 1} hook "
                f"modules are unaffected. Dispatching any op owned by this "
                f"module will re-raise this exact cause instead of "
                f"'unknown op'.",
                file=_sys.stderr,
            )
            _traceback.print_exc(file=_sys.stderr)
        else:
            _POISONED_MODULES.pop(module_path, None)


# Lazy is the only mode: importing this bare package never eagerly registers
# any op. The former `_lazy_ops_requested()` gate (COORDINATOR_CORE_LAZY_OPS
# env var / sys._coordinator_core_lazy_ops in-process attribute, reused
# verbatim from coordinator_core.ops's own now-retired channel) is retired —
# there is no longer a flag to read or a channel to arm, so no conditional
# call to _eager_import_all() happens here. Callers reach registration
# through the targeted per-op import (ipc.py's registry-miss path) or, for
# the rare full-registration need, by calling _eager_import_all() directly.
