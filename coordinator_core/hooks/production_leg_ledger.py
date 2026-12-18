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


PRODUCTION_LEG_LEDGER: Mapping[str, LegEntry] = {
    # --- PreToolUse: Bash|PowerShell ---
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
    "guard-grep-tool-scope": _why(
        "Classifies the Grep tool's target through the plugin-resident _runaway_patterns "
        "classify_search_target helper, which the engine carries no copy of; a second copy would "
        "fork the classifier."
    ),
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
