"""PRODUCTION_LEG_LEDGER: the disposition of every production PreToolUse/PostToolUse script leg.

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
    """

    native_op: Optional[str] = None
    reason: Optional[str] = None
    platform: Optional[str] = None

    def __post_init__(self) -> None:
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
        if self.native_only is None and not self.marker:
            raise ValueError("RecordedDivergence needs a marker unless it is native_only")


RECORDED_DIVERGENCES: Tuple[RecordedDivergence, ...] = (
    RecordedDivergence(
        leg="guard-home-root-write",
        event="PreToolUse",
        tool_regex="Write|Edit|MultiEdit|NotebookEdit",
        marker="AN-AGENT-WRITE-TO-THE-HOME-ROOT-IS-REFUSED",
        native_marker="DENY: file created directly in the home dir",
        reason=(
            "deny_registry ADVISORY_BY_RULING lists block-home-root-write as recoverable clutter at "
            "the home root, so the engine answers its own advisory where production denies."
        ),
    ),
    *(
        RecordedDivergence(
            leg="guard-runaway-spawn",
            event="PreToolUse",
            tool_regex=tool,
            marker="box-degrading runaway spawn:",
            native_marker=lowered,
            reason=(
                "The launch guard stays registered beside the door as its own script, so its deny still "
                "reaches the session; the door answers only its own priority rewrite of the same command."
            ),
            rewrite_needs=needs,
        )
        for tool, lowered, needs in (("Bash", "nice -n 10", "nice"), ("PowerShell", "BelowNormal", None))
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
    "guard-family-stage-prompt-preamble": _op("hooks.guard_family_stage_prompt_preamble"),
    "guard-home-root-write": _op(
        "bash_guards.block_home_root_bash_write+write_guards.block_home_root_write"
    ),
    "guard-runaway-spawn": _why(
        "Gates launches of the engine's own processes (coordinator-invoke, coordinator_core -m) and "
        "resolves the engine root itself; hosting it in the warm engine would make the engine gate "
        "its own spawns."
    ),
    "guard-git-merge-dirty-tree": _why(
        "Advisory that runs git diff/merge-base against the live working tree and reads the fleet "
        "roster; its verdict depends on repo and roster state a payload-only native leg cannot "
        "judge, and the checker's non-git cwd has neither."
    ),
    "em-presubmit-advisory": _why(
        "Local probe telemetry write; it must count independent of any engine process being up, "
        "so it cannot route through a warm-engine door op."
    ),
    # --- PreToolUse: search, grep, corpus ---
    "guard-grep-tool-scope": _op("hooks.preuse_search_dispatch"),
    "preuse-bash-bulk-cpu-priority": _op("hooks.preuse_bash_bulk_cpu_priority"),
    "preuse-search-rag-hint": _op("hooks.preuse_search_dispatch"),
    "guard-corpus-first": _why(
        "Judges a topic against the repo's corpus declaration through the plugin-resident "
        "_corpus_first module and coordinator/contract/corpus-first-declaration.md; the engine "
        "holds no copy of the declaration reader."
    ),
    # --- PreToolUse: Agent / Workflow / dispatch fan-ins ---
    "nudge-named-agent-report-delivery": _op("hooks.nudge_named_agent_report_delivery"),
    "preuse-agent-dispatch": _op("hooks.preuse_agent_dispatch"),
    "preuse-monitor-dispatch": _op("hooks.preuse_monitor_dispatch"),
    "preuse-sendmessage-dispatch": _op("hooks.preuse_sendmessage_dispatch"),
    "preuse-skill-dispatch": _op("hooks.preuse_skill_dispatch"),
    "preuse-workflow-dispatch": _op("hooks.preuse_workflow_dispatch"),
    "preuse-write-dispatch": _op("hooks.preuse_write_dispatch"),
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
    "pretooluse-config-abs-path-guard": _why(
        "Judges added lines against the box's machine-local registry `repos.*` roots and settings "
        "home, resolved in the hook's own process; it must refuse a registry edit with no engine up."
    ),
    "block-worktree-tool": _op("hooks.block_worktree_tool"),
    # --- PostToolUse ---
    "postuse-subagent-compaction-warning": _op("hooks.postuse_subagent_compaction_warning"),
    "postuse-sendmessage-unimatrix-route": _why(
        "Forwards a no-local-leg SendMessage over Unimatrix and waits on the 35 s relay settle; "
        "holding a warm-door slot for that wait would stall every other hook on the door."
    ),
    "postuse-split-readme-autosync": _why(
        "Re-renders a split directory's README through the plugin doctrine tree's "
        "regenerate_split_dir generator, which the engine does not carry."
    ),
    "postuse-declaration-gate": _op("hooks.postuse_declaration_gate"),
    "example_retrieval_repo_abort_banner": _why(
        "Decides its stand-down from the example-game-repo-control plugin's and settings files' hook "
        "registrations on the host and writes the rag-call ledger in the hook's own process; the "
        "warm engine cannot see that host registration set."
    ),
    "postuse-stop-family-dispatch": _op("hooks.postuse_stop_family_dispatch"),
    "postuse-agent-dispatch": _op("hooks.agent_postuse_dispatch"),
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
    LegRule("guard-runaway-spawn", "PreToolUse", "Bash|PowerShell", "command", "python|nohup|setsid|disown|start-process|start&/b|git&gc|git&repack|owned-launch:", ""),
    LegRule("guard-git-merge-dirty-tree", "PreToolUse", "Bash|PowerShell", "command", "git&merge", ""),
    LegRule("em-presubmit-advisory", "PreToolUse", "Read|Grep|Glob|Bash|PowerShell", "", "", "em-task-turn"),
    LegRule("em-presubmit-advisory", "PreToolUse", "Bash|PowerShell", "command", "coordinator-invoke", "em-open-turn"),
    LegRule("em-presubmit-advisory", "PreToolUse", "Workflow", "", "", "em-open-turn"),
    LegRule("guard-corpus-first", "PreToolUse", "WebSearch|WebFetch", "", "", ""),
    LegRule("guard-corpus-first", "PreToolUse", "Workflow", "tool_input", "research", ""),
    LegRule("guard-corpus-first", "PreToolUse", "mcp__*project_semantic_search|mcp__*project_rag_blended_query|mcp__*project_band_search", "", "", ""),
    LegRule("block-unharvested-canvas-dispatch", "PreToolUse", "Workflow", "", "", ""),
    LegRule("block-unharvested-canvas-dispatch", "PreToolUse", "Agent", "tool_input", "claude", ""),
    LegRule("guard-loop-arming-cadence", "PreToolUse", "Skill", "tool_input", "loop", "em-only"),
    LegRule("guard-loop-arming-cadence", "PreToolUse", "CronCreate|ScheduleWakeup", "", "", "em-only"),
    LegRule("guard-p4-no-submit-mcp", "PreToolUse", "mcp__*submit*|mcp__*shelve*|mcp__*check*", "", "", ""),
    LegRule("guard-p4-no-submit-mcp", "PreToolUse", "mcp__*execute_domain_tool|mcp__*execute_python_code", "tool_input", "submit|shelve|check", ""),
    LegRule("pretooluse-config-abs-path-guard", "PreToolUse", "Write|Edit|MultiEdit", "file_path", ".toml", ""),
    LegRule("postuse-sendmessage-unimatrix-route", "PostToolUse|PostToolUseFailure", "SendMessage", "", "", "em-only"),
    LegRule("postuse-split-readme-autosync", "PostToolUse", "Write|Edit|MultiEdit", "file_path", ".md", "split-dir"),
    LegRule("*_abort_banner", "PostToolUse|PostToolUseFailure", "mcp__project-rag__*", "", "", ""),
)
