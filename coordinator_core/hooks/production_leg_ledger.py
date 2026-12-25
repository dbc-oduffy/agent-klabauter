"""PRODUCTION_LEG_LEDGER: the disposition of every production hook script leg, on every event.

Each production leg (a `script` or `then_script` in the plugin's hooks/dispatch-manifest.json)
maps to a native op the engine door runs in its place, or to a reason it stays a production-only
script. Stdlib only; the parity checker and the manifest-reading test consume the mapping.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

_BANNED_REASON_PHRASES = ("not ported yet", "pending-port", "todo")


@dataclass(frozen=True)
class LegEntry:
    """One leg's disposition: exactly one of `native_op` / `reason` is set.

    `native_op` names the op(s) that replace the script: a `hooks.*` door op, or a
    `bash_guards.<module>` / `write_guards.<module>` guard module under `coordinator_core`;
    several are joined by `+`. `platform` scopes the leg ("win32") or is None for every OS.
    `hosted_op`, set only beside `reason`, names the `hooks.*` op that runs the script itself in a
    plugin hook host; the script stays the leg's implementation.
    """

    native_op: Optional[str] = None
    reason: Optional[str] = None
    platform: Optional[str] = None
    hosted_op: Optional[str] = None

    def __post_init__(self) -> None:
        if self.hosted_op is not None and (self.reason is None or not self.hosted_op.strip()):
            raise ValueError("LegEntry hosted_op is a non-blank op name set only beside reason")
        if (self.native_op is None) == (self.reason is None):
            raise ValueError("LegEntry sets exactly one of native_op / reason")
        if self.native_op is not None and not self.native_op.strip():
            raise ValueError("LegEntry native_op is blank")
        if self.reason is not None:
            low = self.reason.lower()
            if not self.reason.strip() or any(p in low for p in _BANNED_REASON_PHRASES):
                raise ValueError("LegEntry reason must state why the leg stays production-only")
        if self.platform not in (None, "win32"):
            raise ValueError("LegEntry platform is None or 'win32'")

    @property
    def native_ops(self) -> Tuple[str, ...]:
        """The individual op names in `native_op`, empty for a production-only leg."""
        if self.native_op is None:
            return ()
        return tuple(part.strip() for part in self.native_op.split("+") if part.strip())


def _op(native_op: str, platform: Optional[str] = None) -> LegEntry:
    return LegEntry(native_op=native_op, platform=platform)


def _why(reason: str) -> LegEntry:
    return LegEntry(reason=reason)


def _hosted(leg: str, why: str) -> LegEntry:
    """A script the engine runs in a plugin hook host while the plugin row still starts it."""
    return LegEntry(
        reason=f"The engine hosts the script and the plugin row still starts it. {why}",
        hosted_op="hooks.plugin_leg_" + leg.replace("-", "_"),
    )


@dataclass(frozen=True)
class RecordedDivergence:
    """A production denial the engine answers differently on purpose, with the reason.

    A saved payload diff is recorded only when the production answer contains `marker` and the
    native answer is the expected one: it contains `native_marker`, or is `{}` when `native_marker`
    is None. `tool_regex` is matched in full against the payload's tool name. `rewrite_needs` names
    an executable the door's rewrite requires: where it is not on PATH the door skips the rewrite,
    and the expected native answer is then the production answer minus its deny.

    Two exact forms match the whole native answer, so any further change is unexplained. `native_only`:
    the native answer is exactly that additionalContext, and production holds `marker`, or is `{}`
    when `marker` is "". `rewrites`: ordered (regex, replacement) pairs applied to the production answer's strings, which
    holds `marker`; the result must equal the native answer.
    """

    leg: str
    event: str
    tool_regex: str
    marker: str
    native_marker: Optional[str]
    reason: str
    rewrite_needs: Optional[str] = None
    native_only: Optional[str] = None
    rewrites: Tuple[Tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.reason.strip() or any(p in self.reason.lower() for p in _BANNED_REASON_PHRASES):
            raise ValueError("RecordedDivergence reason must state why the engine answers differently")
        if self.native_only is not None and (self.native_marker or self.rewrites):
            raise ValueError("RecordedDivergence native_only takes no native_marker or rewrites")
        if self.native_only is None and not self.marker and not self.native_marker:
            raise ValueError("RecordedDivergence needs a marker or native_marker unless it is native_only")


RECORDED_DIVERGENCES: Tuple[RecordedDivergence, ...] = (
    RecordedDivergence(
        leg="guard-runaway-spawn",
        event="PreToolUse",
        tool_regex="Bash",
        marker="OMP_NUM_THREADS=4 MKL_NUM_THREADS=4 ",
        native_marker=None,
        reason="The production-only leg adds missing thread caps to a python launch; it gates the engine's own spawns, so no op hosts it.",
        rewrites=((r"^(?:(?:OMP|MKL|OPENBLAS|NUMEXPR)_NUM_THREADS=4 |VECLIB_MAXIMUM_THREADS=4 )+", ""),),
    ),
    RecordedDivergence(
        leg="guard-runaway-spawn",
        event="PreToolUse",
        tool_regex="PowerShell",
        marker="$env:OMP_NUM_THREADS='4'; ",
        native_marker=None,
        reason="The production-only leg adds missing thread caps to a python launch; it gates the engine's own spawns, so no op hosts it.",
        rewrites=((r"\$env:(?:(?:OMP|MKL|OPENBLAS|NUMEXPR)_NUM_THREADS|VECLIB_MAXIMUM_THREADS)='4'; ", ""),),
    ),
    RecordedDivergence(
        leg="guard-home-root-write",
        event="PreToolUse",
        tool_regex="Write|Edit|MultiEdit|NotebookEdit",
        marker="AN-AGENT-WRITE-TO-THE-HOME-ROOT-IS-REFUSED",
        native_marker=None,
        reason="The plugin refuses writes to the home root. The engine has no corresponding write guard.",
    ),
    RecordedDivergence(
        leg="guard-loop-arming-cadence",
        event="PreToolUse",
        tool_regex="Skill|CronCreate|ScheduleWakeup",
        marker="loop-arming-cadence:",
        native_marker=None,
        reason=(
            "A loop arm is recoverable and its cadence floor and default live only in the plugin's "
            "_loop_cadence.py; the engine carries no copy of those figures, so it stays silent."
        ),
    ),
    RecordedDivergence(
        leg="preuse-monitor-dispatch",
        event="PreToolUse",
        tool_regex="Monitor",
        marker="",
        native_marker=None,
        reason=(
            "The engine op carries a timer-only branch that production has no counterpart for; "
            "it is advice and blocks nothing."
        ),
        native_only=(
            "[coordinator] This Monitor command only delays a wake. Wait for the existing task's "
            "completion notification or use one bounded foreground wait. Reuse that task; starting "
            "another timer creates another wake."
        ),
    ),
    RecordedDivergence(
        leg="preuse-agent-dispatch",
        event="PreToolUse",
        tool_regex="Agent",
        marker="[named-dispatch guard]",
        native_marker=None,
        reason="The engine stamps every context it emits and cannot locate the plugin checkout.",
        rewrites=(
            (r"(?m)^\[named-dispatch guard\]", "[coordinator] [named-dispatch guard]"),
            (r"(?<=See )[^\n]*?[/\\](?=coordinator/docs/wiki/)", ""),
        ),
    ),
    RecordedDivergence(
        leg="preuse-workflow-dispatch",
        event="PreToolUse",
        tool_regex="Workflow",
        marker="hook payload unparseable",
        native_marker=None,
        reason=(
            "The deny has no deny_registry entry, so the engine says what it could not check "
            "instead of refusing."
        ),
        native_only=(
            "The engine could not read this Workflow submission: the hook payload was cut off, so "
            "nothing in it was checked. If no run starts, submit it again."
        ),
    ),
    RecordedDivergence(
        leg="preuse-bash-dispatch",
        event="PreToolUse",
        tool_regex="Bash|PowerShell",
        marker="bump-foreign-repo-write",
        native_marker=None,
        reason=(
            "Native could not check the session's launch anchor: it has no session-start record or "
            "CLAUDE_PROJECT_DIR for this caller. Production's warm listener judges against the "
            "CLAUDE_PROJECT_DIR it inherited from whichever session started it, which is not copied."
        ),
    ),
    RecordedDivergence(
        leg="postuse-subagent-compaction-warning",
        event="PostToolUse",
        tool_regex=".*",
        marker="",
        native_marker="-token ceiling. Write the checkpoint file",
        reason="The executor context ceiling message is an engine feature the script does not have.",
    ),
    # The script prints nothing, so this marker matches no answer: the row records the loss only.
    RecordedDivergence(
        leg="em-presubmit-advisory",
        event="PreToolUse",
        tool_regex="Read|Grep|Glob|Bash|PowerShell|Workflow|Write|Edit|MultiEdit|NotebookEdit",
        marker="em-presubmit-advisory engine-down loss",
        native_marker=None,
        reason="A probe call made while the engine is down is not counted; the script counted it.",
    ),
)


PRODUCTION_LEG_LEDGER: Mapping[str, LegEntry] = {
    # --- PreToolUse: Bash|PowerShell ---
    "preuse-bash-dispatch": _op("hooks.preuse_bash_dispatch"),
    "guard-recursive-grep-repo-root": _op("bash_guards.guard_recursive_grep_repo_root"),
    "guard-self-clone-into-repo": _op("bash_guards.guard_self_clone_into_repo"),
    "guard-msys-ps-wait": _op("bash_guards.guard_msys_ps_wait", platform="win32"),
    "guard-codex-exec-windows-sandbox": _op(
        "bash_guards.guard_codex_exec_windows_sandbox", platform="win32"
    ),
    "guard-family-stage-prompt-preamble": _hosted(
        "guard-family-stage-prompt-preamble",
        "Its deny is the script's own: the deny registry admits only irreversible-class engine "
        "entries, so no engine guard carries it.",
    ),
    "guard-home-root-write": _why("The plugin enforces its own home-root write policy."),
    "guard-runaway-spawn": _hosted(
        "guard-runaway-spawn",
        "It gates launches of the engine's own processes, so it is judged in a host process, not in "
        "the engine. Among the python calls the door starts it only for text naming both python "
        "and .py where a python launch could head a piece of the command, so one denial is lost: "
        "shells nested more than three deep with no .py in the text.",
    ),
    "guard-git-merge-dirty-tree": _op("hooks.guard_git_merge_dirty_tree"),
    "em-presubmit-advisory": _op("hooks.em_presubmit_advisory"),
    # --- PreToolUse: search, grep, corpus ---
    "guard-grep-tool-scope": _op("hooks.preuse_search_dispatch"),
    "preuse-bash-bulk-cpu-priority": _op("hooks.preuse_bash_bulk_cpu_priority"),
    "preuse-search-rag-hint": _op("hooks.preuse_search_dispatch"),
    "guard-corpus-first": _op("hooks.guard_corpus_first"),
    # --- PreToolUse: Agent / Workflow / dispatch fan-ins ---
    "nudge-named-agent-report-delivery": _op("hooks.nudge_named_agent_report_delivery"),
    "preuse-agent-dispatch": _op("hooks.preuse_agent_dispatch"),
    "preuse-monitor-dispatch": _op("hooks.preuse_monitor_dispatch"),
    "preuse-sendmessage-dispatch": _op("hooks.preuse_sendmessage_dispatch"),
    "preuse-skill-dispatch": _op("hooks.preuse_skill_dispatch"),
    "preuse-workflow-dispatch": _op("hooks.preuse_workflow_dispatch"),
    "preuse-write-dispatch": _hosted(
        "preuse-write-dispatch",
        "hooks.preuse_write_dispatch answers only the engine's own write guards; the script runs the "
        "plugin's own guard registry, and only for a path some guard there covers.",
    ),
    "block-unharvested-canvas-dispatch": _why(
        "Judged by the plugin-resident _canvas_harvest_gate against the session's harvest records "
        "and probe; it carries no manifest registration and no engine copy of the gate."
    ),
    # --- PreToolUse: other tools ---
    "guard-loop-arming-cadence": _why(
        "Its cadence floor and default live only in the plugin's _loop_cadence.py; a native copy "
        "would fork those figures."
    ),
    "guard-p4-no-submit-mcp": _why(
        "A Perforce submit fence read from the box's machine-local registry in the hook's own "
        "process; it must still deny when no engine process is up."
    ),
    "pretooluse-config-abs-path-guard": _hosted(
        "pretooluse-config-abs-path-guard",
        "It judges added lines against the box's machine-local registry `repos.*` roots and settings "
        "home, and the plugin row must refuse a registry edit with no engine up.",
    ),
    "block-worktree-tool": _op("hooks.block_worktree_tool"),
    # --- PostToolUse ---
    "postuse-subagent-compaction-warning": _op("hooks.postuse_subagent_compaction_warning"),
    "postuse-sendmessage-unimatrix-route": _hosted(
        "postuse-sendmessage-unimatrix-route",
        "It waits on a 35 s relay settle in a host process, so an engine call holds its slot no "
        "longer than the hook deadline.",
    ),
    "postuse-split-readme-autosync": _hosted(
        "postuse-split-readme-autosync",
        "It re-renders a split directory's README through the plugin's own regenerate_split_dir "
        "generator, which the engine does not carry.",
    ),
    "postuse-declaration-gate": _op("hooks.postuse_declaration_gate"),
    "example_retrieval_repo_abort_banner": _op("hooks.example_retrieval_repo_abort_banner"),
    "postuse-stop-family-dispatch": _op("hooks.postuse_stop_family_dispatch"),
    "postuse-agent-dispatch": _op("hooks.agent_postuse_dispatch"),
    # --- PostToolUseFailure ---
    "postusefailure-cross-repo-memo-remediate": _op("hooks.postusefailure_cross_repo_memo_remediate"),
    "postusefailure-path-fault-advisory": _op("hooks.postusefailure_path_fault_advisory"),
    # --- SessionStart, SessionEnd ---
    "sessionstart-dispatch": _op("hooks.sessionstart_dispatch"),
    "assert-em-role": _op("hooks.assert_em_role"),
    "session-start-group-em-autoenter": _op("hooks.session_start_group_em_autoenter"),
    "example-retrieval-repo-detect": _op("hooks.example_retrieval_repo_detect"),
    "sessionstart-async-dispatch": _op("hooks.sessionstart_async_dispatch"),
    "session-start-thread-caps": _op("hooks.session_start_thread_caps"),
    "session-start-codex-windowsapps-heal": _op("hooks.session_start_codex_windowsapps_heal"),
    "claude_external_registry": _why(
        "Proves the host by finding its own `claude` ancestor process; the warm engine is not a "
        "child of that session, so an op there cannot prove it."
    ),
    "hook-launch-select": _why(
        "Decides whether hooks.json may launch hook-run directly, by testing the installed hook-run; it "
        "must run when that engine is missing or too old, so the engine cannot host it."
    ),
    # --- Stop, subagent, prompt, compaction, cwd and config events ---
    "stop-dispatch": _op("hooks.stop_dispatch"),
    "track-dispatched-agents": _op("hooks.track_dispatched_agents+hooks.cater_subagent_start"),
    "subagent-start-unreal-training-notice": _op("hooks.subagent_start_unreal_training_notice"),
    "subagent-zero-tool-use-detect": _op("hooks.subagent_zero_tool_use_detect"),
    "userpromptexpansion-dispatch": _op("hooks.userpromptexpansion_dispatch"),
    "runtime-tripwire-em-check": _op("hooks.runtime_tripwire_em_check"),
    "em-engine-nag": _op("hooks.em_engine_nag"),
    "context-pressure-precompact": _op("hooks.context_pressure_precompact"),
    "nudge-cross-repo-cwd-boundary": _op("hooks.nudge_cross_repo_cwd_boundary"),
    "guard-config-change-hookstack-selfdefence": _op("hooks.guard_config_change_hookstack_selfdefence"),
}


@dataclass(frozen=True)
class LegRule:
    """When a production-only leg's script could act on a hook payload (`door_leg_rules` in door_core.c).

    All fields are strings; "" is the empty part. A `leg` with `*` is a glob over ledger names. `events` and `tools` are `|` lists (a tool name with
    `*` is a case-insensitive glob); `field` is "", `command`, `file_path` or `tool_input`; `needles` are
    `|` alternatives of `&`-joined parts; `probe` names an optional check that can only rule a match out.
    """

    leg: str
    events: str
    tools: str
    field: str
    needles: str
    probe: str


PRODUCTION_LEG_RULES: Tuple[LegRule, ...] = (
    LegRule("guard-runaway-spawn", "PreToolUse", "Bash|PowerShell", "command", "python&.py", "python-launch"),
    LegRule("guard-runaway-spawn", "PreToolUse", "Bash|PowerShell", "command", "nohup|setsid|disown|start-process|start&/b|git&gc|git&repack|owned-launch:", ""),
    LegRule("guard-family-stage-prompt-preamble", "PreToolUse", "Bash|PowerShell", "command", "codex|agy|grok|vibe|muse", ""),
    LegRule("block-unharvested-canvas-dispatch", "PreToolUse", "Workflow", "", "", ""),
    LegRule("block-unharvested-canvas-dispatch", "PreToolUse", "Agent", "tool_input", "claude", ""),
    LegRule("guard-loop-arming-cadence", "PreToolUse", "Skill", "tool_input", "loop", "em-only"),
    LegRule("guard-loop-arming-cadence", "PreToolUse", "CronCreate|ScheduleWakeup", "", "", "em-only"),
    LegRule("guard-p4-no-submit-mcp", "PreToolUse", "mcp__*submit*|mcp__*shelve*|mcp__*check*", "", "", ""),
    LegRule("guard-p4-no-submit-mcp", "PreToolUse", "mcp__*execute_domain_tool|mcp__*execute_python_code", "tool_input", "submit|shelve|check", ""),
    LegRule("pretooluse-config-abs-path-guard", "PreToolUse", "Write|Edit|MultiEdit", "file_path", ".toml", ""),
    LegRule("postuse-sendmessage-unimatrix-route", "PostToolUse|PostToolUseFailure", "SendMessage", "", "", "em-only"),
    LegRule("postuse-split-readme-autosync", "PostToolUse", "Write|Edit|MultiEdit", "file_path", ".md", "split-dir"),
    # preuse-write-dispatch: one row per filtered plugin write guard, at least as wide as its scope.
    # guard-python-syntax-on-write
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/&.py", ""),
    # guard-oss-payload-locality
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/&.py|coordinator/&.md", ""),
    # nudge-plan-test-surface-tier
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "docs/plans/&.md", ""),
    # guard-prompt-surface-citations
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/agents/&.md|coordinator/skills/&.md|coordinator/commands/&.md|coordinator/snippets/&.md|coordinator/pipelines/&.md", ""),
    # guard-doctrine-changelog-prose
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/skills/&.md|coordinator/skills/&.schema.json|coordinator/agents/&.md|coordinator/agents/&.schema.json|coordinator/commands/&.md|coordinator/commands/&.schema.json|coordinator/snippets/&.md|coordinator/snippets/&.schema.json|coordinator/docs/wiki/&.md|coordinator/docs/wiki/&.schema.json|coordinator/schemas/&.md|coordinator/schemas/&.schema.json|coordinator.local.md", ""),
    # check-claude-md-size
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "CLAUDE.md|AGENTS.md|em-operating-doctrine.md|agent-role-dispatched.md", ""),
    # guard-test-tree-git-fixture-spawn
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "tests/&.py", ""),
    # guard-doctrine-surface-ratio
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/skills/&.md|coordinator/agents/&.md|coordinator/commands/&.md|coordinator/snippets/&.md|coordinator/docs/wiki/&.md", ""),
    # guard-posix-invocation-doctrine-write
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/skills/|coordinator/commands/|coordinator/docs/wiki/", ""),
    # guard-handoff-summary-cap-on-write
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "state/handoffs/&.md", ""),
    # guard-autonomous-sentinel-write
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "autonomous-run-", ""),
    # guard-engine-mirror-write
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "/agent-", ""),
    # guard-canvas-citation-needs-harvest
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "docs/plans/&.md", ""),
    # guard-research-layout-write
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "docs/research/", ""),
    # guard-decision-record-authority
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "docs/decisions/", ""),
    # guard-state-binary-write
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "state/", ""),
    # guard-engine-mirror-write, external workspaces
    LegRule("preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "", "", "external-workspace"),
)

_REMOVED_OP = "removed from the engine's op registry; only a session opened before the removal calls it"
_DROPPED_LEG = "the plugin no longer registers it under --when-applies; the engine answers it as an op"

#: Hook ops that answer nothing, silently: name to reason. A submission payload is silenced only for
#: `RETIRED_BESIDE_SUBMIT`.
#: Mirrored in door_core.c and hook-run.py (test_hook_run_retired.py pins both).
RETIRED_HOOK_OPS: Mapping[str, str] = {
    f"hooks.{name}": _REMOVED_OP
    for name in (
        "check_claude_md_size",
        "em_submit_injection",
        "flag_em_poll_in_flight",
        "guard_doctrine_changelog_prose",
        "guard_doctrine_surface_bash_write",
        "guard_doctrine_surface_ratio",
        "guard_em_prefire_survey",
        "guard_host_subagent_bash_ban",
        "guard_host_subagent_bash_spawn_shapes",
        "guard_kira_verdict_routed",
        "guard_manufactured_blocker",
        "guard_python_syntax_on_write",
        "guard_review_integrator_sidecar_intake",
        "guard_terminal_review",
        "nudge_em_code_dispatch",
        "nudge_em_turn_budget",
        "nudge_harness_directive_dispatch",
        "nudge_improvement_queue_write",
        "nudge_unrouted_sizing",
        "nudge_windows_subprocess_popup",
        "repin_cloud_engine_root",
        "session_heartbeat",
        "session_start_register_content_root_root",
        "stop_em_report_altitude",
    )
}

#: Retired advice ops an older plugin copy still calls beside the op that takes the submission. Trap: told as a
#: lost submission, they make the caller send an answered one twice.
RETIRED_BESIDE_SUBMIT = frozenset({"hooks.em_submit_injection"})


def retired_in_silence(op: str, event: object) -> bool:
    """`op` is a removed hook op whose call for `event` is answered with nothing. Not so a `Workflow` call under
    any name but those of `RETIRED_BESIDE_SUBMIT`: no other op takes a submission, so its caller must hear that
    nothing ran."""
    if op not in RETIRED_HOOK_OPS:
        return False
    return op in RETIRED_BESIDE_SUBMIT or not (isinstance(event, Mapping) and event.get("tool_name") == "Workflow")


#: Legs dropped from `--when-applies`: name to reason. No retired leg has a rule row. Same mirrors.
RETIRED_LEGS: Mapping[str, str] = {
    "em-presubmit-advisory": _DROPPED_LEG,
    "guard-corpus-first": _DROPPED_LEG,
}
