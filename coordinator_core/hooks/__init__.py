"""coordinator_core.hooks: the handlers of the hook ops.

Each module registers its op with register_op() as `hooks.<name>` when it is imported. Importing this
package registers nothing: a caller imports the one module it needs (OP_MODULE_MAP names it for each op).

invariant: every module here that calls register_op() stands in _EAGER_HOOK_MODULES. _eager_import_all()
loads that list and nothing else, so a module left out is missing from every full load without a word.

_eager_import_all() takes no required argument, returns None and may be called again at no cost. Two callers
need it: coordinator_core.ipc, when an op is not in OP_MODULE_MAP or its module did not register it, and
list_ported_advisory_ops() in ops/session/guard_roster_ops.py, which wants the whole roster.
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
    "coordinator_core.hooks.guard_posix_invocation_doctrine_write",
    "coordinator_core.hooks.guard_test_tree_git_fixture_spawn",
    "coordinator_core.hooks.guard_handoff_summary_cap_on_write",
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
    "coordinator_core.hooks.guard_engine_corpus_only",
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
    "coordinator_core.hooks.guard_turn_intent",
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
