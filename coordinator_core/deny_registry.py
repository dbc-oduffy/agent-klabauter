"""deny_registry.py -- the closed list of guards and op refusals allowed to refuse work.

A guard or op never denies recoverable work. Only a registered entry carrying an
irreversible class may deny; ``machine_profile.apply_guard_level`` clamps every other
guard to a log-only advisory at every level and profile. The ratchet
(``tests/test_deny_registry_ratchet.py``) goes red when a deny site or op refusal is
neither registered nor pending a named fix.

Pure data plus stdlib scanners: imported on the hook hot path, so no spawn and no
heavy import.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Tuple, Union

#: What may deny. ``box-degrading``: disk fill, runaway processes, whole-filesystem
#: scans, destroying data or history. ``irreversible-external``: push/PR to a non-owned
#: remote, p4 submit/shelve. ``malformed-request`` is op-only: a call the op cannot parse.
BOX_DEGRADING = "box-degrading"
IRREVERSIBLE_EXTERNAL = "irreversible-external"
MALFORMED_REQUEST = "malformed-request"
#: ``disruptive``: a guard-only class for an act that damages peers' in-flight work on the
#: shared tree (a blanket commit sweeping their edits). Not an op refusal class.
DISRUPTIVE = "disruptive"
#: ``cross-repo``: a guard-only class for a session writing into another git-tracked repo's
#: tree, denied on author mode (``out_of_repo_write_block``) unless the write-bump marker key is
#: present. Not an op refusal class.
CROSS_REPO = "cross-repo"

#: ``head-integrity``: a landing that would put a caller of a name HEAD lacks on the branch.
HEAD_INTEGRITY = "head-integrity"

IRREVERSIBLE_CLASSES = frozenset({BOX_DEGRADING, IRREVERSIBLE_EXTERNAL, MALFORMED_REQUEST, HEAD_INTEGRITY})
GUARD_CLASSES = frozenset({BOX_DEGRADING, IRREVERSIBLE_EXTERNAL, DISRUPTIVE, CROSS_REPO})

#: Guards that may deny, each with its class. Keys are kebab-case guard names. A guard
#: registered here denies only its degrading shape; narrowing a shape is the guard's own fix.
GUARD_DENY_CLASS: Dict[str, str] = {
    "block-push-pr-non-owned-remote": IRREVERSIBLE_EXTERNAL,
    "block-empty-source-push": IRREVERSIBLE_EXTERNAL,
    "block-held-push": IRREVERSIBLE_EXTERNAL,
    "block-perforce-submit": IRREVERSIBLE_EXTERNAL,
    "p4-verb-fence": IRREVERSIBLE_EXTERNAL,
    # Codex host only (host_hooks/branch_creation.py); PM turn 2026-11-20, session 217c73d7 (pm_turns.jsonl).
    "branch-creation": DISRUPTIVE,
    "destructive-git-orphan": BOX_DEGRADING,
    "destructive-rm": BOX_DEGRADING,
    "destructive-git-clean": BOX_DEGRADING,
    "destructive-git-revert": BOX_DEGRADING,
    "block-stash-destruction": BOX_DEGRADING,
    "block-worktree-creation": BOX_DEGRADING,
    "block-whole-filesystem-scan": BOX_DEGRADING,
    "guard-disk-fill": BOX_DEGRADING,
    "guard-heavy-command-admission": BOX_DEGRADING,
    "guard-uncapped-pytest-plugin": BOX_DEGRADING,
    "guard-ue-automation-nullrhi": BOX_DEGRADING,
    "block-external-workspace-vcs-write": BOX_DEGRADING,
    "block-editor-kill-by-name": BOX_DEGRADING,
    "deny-kill-by-port-or-tree": BOX_DEGRADING,
    "refuse-unrecordable-detached-spawn": BOX_DEGRADING,
    "refuse-session-child-running-custody": BOX_DEGRADING,
    "blanket-git-add": DISRUPTIVE,
    "stale-temp-index-base": DISRUPTIVE,
    "check-test-suite-invocation": BOX_DEGRADING,
    "block-dispatch-suite-invocation": BOX_DEGRADING,
    "block-worktree-tool": BOX_DEGRADING,
    "block-workflow-foreign-emission": DISRUPTIVE,
    "runaway-find": BOX_DEGRADING,
    #: PM R2 (abs-path-gate run): nobody heeds the warn and stray drive-root folders add up as box
    #: degradation. general-work and Group EM cwds are exempt in `_drive_root`.
    "block-drive-root-new-dir-write": BOX_DEGRADING,
    "block-drive-root-new-dir-bash-write": BOX_DEGRADING,
    "block-symlink-escape-bash-write": BOX_DEGRADING,
    #: Native ports of production Bash legs, denied in production today: a grep storm wedges the box's file
    #: cache; a clone into a work tree or session scratchpad fills the disk with full checkouts.
    "guard-recursive-grep-repo-root": BOX_DEGRADING,
    "guard-grep-tool-scope": BOX_DEGRADING,
    "guard-self-clone-into-repo": BOX_DEGRADING,
    #: win32 only: a ps/pgrep wait that passes at once runs the next stage early over a live runner; a codex
    #: exec without the unelevated override raises a UAC prompt per exec on the PM's desktop.
    "guard-msys-ps-wait": DISRUPTIVE,
    "guard-codex-exec-windows-sandbox": DISRUPTIVE,
    #: PM-ruled exception (DR-502), R1: "ignoring the guard's warning is a sign that the guard
    #: needs to be reinstated for CLAUDE.md and for rules." An EM write to CLAUDE.md-class and
    #: rules files is denied unless a fresh doctrine-edit sentinel is in the git dir.
    #: PM R4, 2026-12-11: "it's if the target is in _another git-tracked repo_ then _on author mode_
    #: (a setting!) we block writes unless a key is given.  for a folder in general outside the repo,
    #: just warn.  unless it's G-EM or General_work." Supersedes the DR-475 / DR-277 advisory fate
    #: for these two guards; `bump-outside-repo-write` stays advisory (non-repo folders warn).
    "bump-foreign-repo-write": CROSS_REPO,
    "bump-out-of-repo-tool-write": CROSS_REPO,
    "guard-doctrine-surface-edits": DISRUPTIVE,
    "guard-doctrine-surface-bash-write": DISRUPTIVE,
    #: Doctrine guard level is operator-only (DR-502): an agent never runs the break-glass or sets its keys.
    "block-doctrine-guard-lowering": DISRUPTIVE,
    #: R2 (ref-only merge): the guard denies an EM or subagent update-ref of the checked-out branch to
    #: a merge commit with no `read-tree -m -u`; every other verdict it issues is subagent-only.
    "block-subagent-destructive-action": BOX_DEGRADING,
    "deploy-dirty-tree": IRREVERSIBLE_EXTERNAL,
    "validate-commit": DISRUPTIVE,
    "stale-write": BOX_DEGRADING,
    #: PM verbatim 2026-12-05 (DR-607), superseded by the PM rulings of 2026-12-14 (R3-R6): an EM
    #: hand-writing product code is nagged, never denied, by the streak: the nag repeats on every
    #: CONSECUTIVE_LIMITth (10th) counted edit and restarts the count. Prose (.md/.txt) is never
    #: limited and nags only every PROSE_NAG_EVERY-th edit; data files never count; reads, peer
    #: messages, engine ops and script runs are never counted. A distinct engine submission/fire
    #: resets both streaks. The deny that remains here is the live-run, unfired-sizing and
    #: closed/latched-lane branches.
}


class PmRuledException(NamedTuple):
    """A PM-ruled exception to the no-PM-unlock ratchet, recorded against a guard.

    ``dr`` is the decision record (``docs/decisions/<dr>-*.md``); ``sentinel`` is the
    unlock file name the route reads; ``readers`` are the module stems that implement or
    guard the route and may name it; ``phrase`` is the one remedy literal those modules may
    carry (matched as a substring of a string literal).
    """

    dr: str
    sentinel: str
    readers: Tuple[str, ...]
    phrase: str


#: Keyed by a GUARD_DENY_CLASS guard name. The no-PM-unlocks ratchet
#: (``tests/test_no_pm_only_unlocks.py``) exempts the row's sentinel name and phrase in its
#: ``readers`` only, so the exemption lives in this registry row and nowhere else.
_DOCTRINE_EDIT_EXCEPTION = PmRuledException(
    dr="DR-502",
    sentinel=".coordinator-doctrine-edit-approved",
    readers=("deny_registry", "_doctrine_edit_sentinel", "block_approval_sentinel_creation"),
    phrase="doctrine-edit approval sentinel",
)
PM_RULED_EXCEPTIONS: Dict[str, PmRuledException] = {
    "guard-doctrine-surface-edits": _DOCTRINE_EDIT_EXCEPTION,
    "guard-doctrine-surface-bash-write": _DOCTRINE_EDIT_EXCEPTION,
}

#: Guards whose deny is registered for a dispatched caller only; the EM's call is a log.
SUBAGENT_DENY_CLASS: Dict[str, str] = {
    "guard-subagent-heavy-ue-launch": BOX_DEGRADING,
    "block-subagent-destructive-action": BOX_DEGRADING,
    #: PM R2 (engine-cruft run): "deny.  named reviwer agents and the EM can do that, but regular
    #: subagents cannot." An unowned repo tree copy is disk fill; the guard itself returns an
    #: advisory for the EM and a named reviewer, so only a regular subagent reaches the deny.
    "block-clone-shaped-cruft": BOX_DEGRADING,
    #: PM R1 (engine-fire-refusal run): "we don't want subagents to be able to fire engine runs, that
    #: is recursive and bad". A subagent's engine run is a runaway process tree; the EM's call is a log.
    "deny-subagent-engine-fire": BOX_DEGRADING,
    "submit-engine-ask": BOX_DEGRADING,
}

#: Guards ruled advisory after a predicate read against the five deny classes (disk fill,
#: runaway processes, data or history destruction, irreversible external acts, blanket
#: commits): none guards one, so ``apply_guard_level`` logs their would-be deny. One line each.
#: ``tests/test_guard_classification_ratchet.py`` fails on a guard in none of the four maps.
ADVISORY_BY_RULING: Dict[str, str] = {
    "xs-lane-shell-write": 'PM: "I said just an occasional nag." A shell write is recoverable.',
    "nudge-em-code-dispatch": 'PM R3/R6/R7 (2026-12-14): "that\'s absurd"; an EM hand write is recoverable, nagged never denied.',
    "block-em-post-fire-product-write": 'PM R3/R6/R7 (2026-12-14): "slowing everyone down"; a post-fire product write is recoverable, nagged never denied.',
    #: PM, 2026-12-13: "I don't want agent fires to be blocked, that's fucking dumb.  I said just an
    #: occasional nag" and "doctrine and docs should never be guarded like that".
    "em-submit-injection": "engine-ask reminder before the first fire; the write or spawn can be redone",
    "block-derived-global-doctrine-write": "a derived copy; the next derive rewrites it",
    "block-home-root-write": "recoverable clutter at the home root",
    "block-home-root-bash-write": "recoverable clutter at the home root",
    "block-group-em-agent-cap-grant": "prose in a message; nothing is destroyed",
    "block-unenumerated-agent-type": "dispatch roster hygiene; a bad type is a failed dispatch",
    "block-ungranted-opus-subagent": "PM ruling: substitute Sonnet, never reject",
    "check-claude-md-size": "a size budget on a text file; recoverable",
    "enforce-agent-dispatch-mode": "dispatch parameter rewrite",
    "enforce-agent-model-pin": "model pin mismatch; correctable by rewrite",
    "guard-agent-route-admission": "routing mismatch; the dispatch can be redone",
    "guard-brief-prescribed-method": "brief lint; prose only",
    "guard-doctrine-changelog-prose": "doctrine prose style; recoverable",
    "guard-doctrine-surface-ratio": "doctrine weight ratio; recoverable",
    "guard-editor-python-direct": "routing nudge; editor Python is not destructive here",
    "guard-em-prefire-survey": "an EM's read sprawl; no side effect",
    "guard-manufactured-blocker": "Stop-hook prose check; no side effect",
    "guard-named-dispatch-tool-restriction": "dispatch tool strip; correctable by rewrite",
    "guard-python-syntax-on-write": "an unparseable file on disk; recoverable by rewrite",
    "guard-repo-setup-claude-home-refusal": "repo-setup config overwrite under ~/.claude; recoverable from the repo",
    "guard-terminal-review": "Stop-hook review gate; no side effect",
    "guard-turn-intent": "Stop-hook turn record; no side effect",
    "block-published-engine-mirror-write": "a write into the published mirror; recoverable by re-publish",
    "rewrite-repo-root-search": "search-scope rewrite nudge; no side effect",
    "hand-dispatch-planner": "a hand dispatch of a workflow-owned planner; the run can be redone",
    "nudge-foreground-agent-dispatch": "foreground to background rewrite",
    "submit-bug-blitz": "submission-shape check; the submit can be redone",
    "watchdog-undischarged-next-move": "watchdog nudge; no side effect",
    "background-publish": "shell hygiene or routing rule; recoverable",
    "background-suite-mutex": "shell hygiene or routing rule; recoverable",
    "block-approval-sentinel-creation": "sentinel marker file; recreatable",
    "block-completion-monolith-write": "work-state artifact write rule; recoverable by revert",
    "block-confined-agent-write": "dispatch or agent-scope rule; recoverable by redo",
    "block-consumed-handoff-edit": "work-state artifact write rule; recoverable by revert",
    "block-cross-repo-agent-write": "dispatch or agent-scope rule; recoverable by redo",
    "block-cutover-phase-hand-edit": "work-state artifact write rule; recoverable by revert",
    "block-dev-repo-sentinel-removal": "sentinel marker file; recreatable",
    "block-dev-repo-sentinel-removal-advisory": "advisory twin; a sentinel is recreatable",
    "block-dev-repo-sentinel-write": "sentinel marker file; recreatable",
    "block-dev-side-mirror-wiki": "work-state artifact write rule; recoverable by revert",
    "block-disarm-marker-sentinel-write": "sentinel marker file; recreatable",
    "block-duplicate-decision-record-id": "work-state artifact write rule; recoverable by revert",
    "block-em-strict-dispatch-code-write": "dispatch or agent-scope rule; recoverable by redo",
    "block-fleet-delegation-write": "dispatch or agent-scope rule; recoverable by redo",
    "block-foreign-family-sidecar-write": "work-state artifact write rule; recoverable by revert",
    "block-goals-log-hand-write": "work-state artifact write rule; recoverable by revert",
    "block-hand-authored-handoff-creation": "work-state artifact write rule; recoverable by revert",
    "block-hand-authored-sidecar-creation": "work-state artifact write rule; recoverable by revert",
    "block-hand-set-test-verdict": "work-state artifact write rule; recoverable by revert",
    "block-home-dir-memo-delivery": "work-state artifact write rule; recoverable by revert",
    "block-illegal-filename": "shell hygiene or routing rule; recoverable",
    "block-memo-status-hand-edit": "work-state artifact write rule; recoverable by revert",
    "block-noncanonical-branch-creation": "git hygiene rule; recoverable",
    "block-oss-mirror-memo-delivery": "work-state artifact write rule; recoverable by revert",
    "block-priority-ledger-edit": "work-state artifact write rule; recoverable by revert",
    "block-reviewer-bash-outside-allowlist": "dispatch or agent-scope rule; recoverable by redo",
    "block-sizing-object-schema-violation": "work-state artifact write rule; recoverable by revert",
    "block-subagent-archive-write": "work-state artifact write rule; recoverable by revert",
    "block-subagent-commit": "a subagent commit is recoverable by reset; the Commit Gate is doctrine",
    "block-subagent-grant-record-write": "work-state artifact write rule; recoverable by revert",
    "block-subagent-guard-grant-write": "work-state artifact write rule; recoverable by revert",
    "block-subagent-plan-body-bash-write": "work-state artifact write rule; recoverable by revert",
    "block-subagent-plan-body-write": "work-state artifact write rule; recoverable by revert",
    "block-topic-branch": "git hygiene rule; recoverable",
    "block-unauthorized-claude-md-write": "work-state artifact write rule; recoverable by revert",
    "block-worktree-sentinel-creation": "sentinel marker file; recreatable",
    "block-worktree-sentinel-write": "sentinel marker file; recreatable",
    "bump-outside-repo-write": "out-of-repo write bump; recoverable",
    "cat-heredoc-write-advise": "nudge; no side effect",
    "check-raw-pid-liveness": "shell hygiene or routing rule; recoverable",
    "destructive-git-revert-advisory": "advisory twin of the registered destructive-git-revert",
    "find-exec-rewrite": "command rewrite or offer; the command still runs",
    "git-commit-safe-commit-advise": "nudge; no side effect",
    "git-no-optional-locks": "command rewrite or offer; the command still runs",
    "grep-via-bash-guard": "shell hygiene or routing rule; recoverable",
    "grep-via-bash-rewrite": "command rewrite or offer; the command still runs",
    "guard-class-relay": "shell hygiene or routing rule; recoverable",
    "guard-concrete-path-citations": "shell hygiene or routing rule; recoverable",
    "guard-host-subagent-bash-ban": "dispatch or agent-scope rule; recoverable by redo",
    "guard-host-subagent-bash-spawn-shapes": "dispatch or agent-scope rule; recoverable by redo",
    "guard-memory-store-cap": "work-state artifact write rule; recoverable by revert",
    "guard-post-executor-verification": "shell hygiene or routing rule; recoverable",
    "guard-settings-json-write": "work-state artifact write rule; recoverable by revert",
    "head-tail-plumbing-rewrite": "command rewrite or offer; the command still runs",
    "headless-claude-plugin-dir": "shell hygiene or routing rule; recoverable",
    "heredoc-repo-write-advise": "nudge; no side effect",
    "inprocess-search": "shell hygiene or routing rule; recoverable",
    "move-from-inside-cwd": "shell hygiene or routing rule; recoverable",
    "multiprobe-banner": "shell hygiene or routing rule; recoverable",
    "multiprobe-banner-rewrite": "command rewrite or offer; the command still runs",
    "no-verify": "hook bypass flag; the commit is recoverable and the hook's own verdict stands",
    "nudge-authoring-leak": "nudge; no side effect",
    "nudge-baton-body-bar": "nudge; no side effect",
    "nudge-dangling-sizing-citation": "nudge; no side effect",
    "nudge-handoff-ac-shape": "nudge; no side effect",
    "nudge-handoff-author-lint": "nudge; no side effect",
    "nudge-improvement-queue-write": "nudge; no side effect",
    "nudge-outbox-draft-frontmatter-shape": "nudge; no side effect",
    "nudge-peer-notice-unread": "nudge; no side effect",
    "nudge-plan-sidecar-family-split": "nudge; no side effect",
    "nudge-private-git-fact-resolver": "nudge; no side effect",
    "nudge-prose-queue-append": "nudge; no side effect",
    "nudge-prose-queue-creation": "nudge; no side effect",
    "nudge-sentinel-retained-review-sidecar": "nudge; no side effect",
    "nudge-session-display-name-as-identifier": "nudge; no side effect",
    "nudge-shell-shaped-spawn": "nudge; no side effect",
    "nudge-tasks-state-folder-split": "nudge; no side effect",
    "nudge-terminal-artifact-edit": "nudge; no side effect",
    "nudge-unattributed-process-time-figure": "nudge; no side effect",
    "nudge-unmarked-spawning-test": "nudge; no side effect",
    "nudge-windows-subprocess-popup": "nudge; no side effect",
    "offer-git-c": "command rewrite or offer; the command still runs",
    "offer-invoke-params-stdin": "command rewrite or offer; the command still runs",
    "p4-checkout-before-edit": "shell hygiene or routing rule; recoverable",
    "piped-pytest-exit-advisory": "nudge; no side effect",
    "plumbing-and-loops": "shell hygiene or routing rule; recoverable",
    "powershell-via-bash-guard": "shell hygiene or routing rule; recoverable",
    "reap-stale-git-lock": "lock reaper; removing a stale lock is recoverable",
    "stash-apply-verification-advisory": "nudge; no side effect",
    "trailing-background-ampersand": "shell hygiene or routing rule; recoverable",
    "validate-frontmatter-schema-advisory": "nudge; no side effect",
    "validate-frontmatter-schema-deny": "frontmatter shape check; recoverable by rewrite",
    "wiki-changelog-prose-advisory": "nudge; no side effect",
    "block-workflow-unmodeled-agent": "never denies; pins agent tiers by a silent input rewrite",
    "flag-em-poll-in-flight": "poll nudge; never denies",
    "rewrite-sendmessage-peer-name": "peer-name rewrite; never denies",
    "nudge-executor-added-comment": "comment nudge; no side effect",
    "record-run-own-edit": "edit journal recorder; never a verdict",
    "guard-abs-path-literal-on-write": "records an added absolute path to the friction log; never a verdict",
    "guard-family-stage-prompt-preamble": "a vendor stage prompt missing its preamble; the call can be redone",
}

PendingFix = Dict[str, str]
OpClass = Union[str, PendingFix]

_OPS = "coordinator_core.ops."
_PIPELINE_PARSE = (
    "dispatch_emit.cli",
    "dispatch_emit.op",
    "dispatch_emit.pipeline_compose",
    "dispatch_emit.pipeline_inputs",
    "dispatch_emit.pipeline_manifest",
    "dispatch_emit.research_emit",
)


def _pending(owner: str) -> PendingFix:
    return {"pending_fix": owner}


#: Op refusals (``raise *Refus*`` under ``coordinator_core/ops``) keyed ``"module:Exception"``.
#: A class is a refusal the op may keep; ``{"pending_fix": <row or run id>}`` names who
#: converts the refusal to a drop, a spill or an admit. Shrink-only.
OP_REFUSAL_CLASS: Dict[str, OpClass] = {
    **{f"{_OPS}{m}:PipelineEmitRefused": MALFORMED_REQUEST for m in _PIPELINE_PARSE},
    _OPS + "research_reground:PipelineEmitRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.ask_compose:AskComposeRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.ask_compose:AskPlanBlitzRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.ask_plan_blitz:AskPlanBlitzRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.ask_roadmap:AskPlanBlitzRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.ask_roadmap:AskComposeRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.ask_compose_split:SplitRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.ue_compose_gate:AskComposeRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.ask_fanout:_Refused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.requirements_ledger:LedgerRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.measured_rev:MeasuredRevRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.reverify_delivery:ReverifyRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.sibling_hold:SupersedeRefused": MALFORMED_REQUEST,
    _OPS + "review_mint.supersede:SupersedeRefused": MALFORMED_REQUEST,
    _OPS + "verdict_record_op:TestVerdictRefused": MALFORMED_REQUEST,
    _OPS + "tracker.push_suggestion:PushSuggestionRefused": MALFORMED_REQUEST,
    _OPS + "dispatch_emit.repo_gate_env:RepoGateEnvRefused": MALFORMED_REQUEST,
    _OPS + "workflow_fire.worker_mcp_config:WorkerMcpConfigRefused": MALFORMED_REQUEST,
    _OPS + "workflow_fire.authority:EngineFireRefused": BOX_DEGRADING,
    _OPS + "diagnostics_probes:DiagnosticsRefusal": MALFORMED_REQUEST,
    _OPS + "rag_freshness:FreshnessRefusal": MALFORMED_REQUEST,
    # The terminal finalizer refuses to land an engine-authored commit when the branch or HEAD
    # moved, the receipt or terminal marker is forged, or the finalizer is replayed.
    _OPS + "workflow_fire.finalizer:FinalizerRefused": HEAD_INTEGRITY,
    _OPS + "workflow_fire.headless:FinalizerRefused": HEAD_INTEGRITY,
    _OPS + "workflow_fire.finalizer:RootPinRefused": HEAD_INTEGRITY,
    # A fire whose issued deadline binding is invalid, from another boot, or disagrees across
    # its context, durable record and params is not the fire that was issued.
    **{f"{_OPS}{m}:DeadlineRefused": MALFORMED_REQUEST for m in (
        "dispatch_emit.run_token", "workflow_fire.headless", "workflow_fire.issued_deadline", "workflow_fire.op",
    )},
    # Research close refuses a stale reservation, missing outputs, or credit another producer holds.
    _OPS + "research_close:ResearchEvidenceRefused": HEAD_INTEGRITY,
    # A run landing refuses to move the ref on an unreadable HEAD, a malformed or escaping
    # request, an unreviewed staged path, or a path that changed while it was read.
    _OPS + "dispatch_emit.run_landing:_Refused": HEAD_INTEGRITY,
    _OPS + "dispatch_emit.land_blobs:_Refused": HEAD_INTEGRITY,
    _OPS + "dispatch_emit.ask_staged_prompts:StagedBodyRefused": HEAD_INTEGRITY,
    _OPS + "workflow_fire.headless:LandRefused": HEAD_INTEGRITY,
    # A subagent or engine child firing a new engine run is a recursive runaway.
    _OPS + "workflow_fire.authority:EngineFireRefused": BOX_DEGRADING,
    # A declared gate_env script that yields no usable env, and a granted MCP server with no launch entry.
    _OPS + "dispatch_emit.repo_gate_env:RepoGateEnvRefused": MALFORMED_REQUEST,
    _OPS + "workflow_fire.worker_mcp_config:WorkerMcpConfigRefused": MALFORMED_REQUEST,
    _OPS + "spine_dump:SpineWriteRefused": HEAD_INTEGRITY,
    _OPS + "dispatch_emit.ask_brief:EmBriefRefused": _pending("C5"),
    _OPS + "dispatch_emit.co_declared_settle:OwnHunkRefused": _pending("C11"),
    _OPS + "dispatch_emit.own_hunk_stage:OwnHunkRefused": _pending("C11"),
    _OPS + "dispatch_emit.ask_gate:SizingFireRefused": _pending("C8"),
    _OPS + "dispatch_emit.op:SizingFireRefused": _pending("C8"),
    _OPS + "dispatch_emit.sizing_fire:SizingFireRefused": _pending("C8"),
    _OPS + "dispatch_emit.close_without_script:CloseRefusal": _pending("C8"),
    _OPS + "dispatch_emit.resume_gate:ResumeRefused": _pending("043adb"),
    _OPS + "workflow_fire.stage_revision:StageRevisionRefused": _pending("812486"),
    _OPS + "dispatch_emit.emit:FidelityBarRefusalError": _pending("C8"),
    _OPS + "dispatch_emit.pipeline_compose:_ScriptCapRefused": _pending("C8"),
    _OPS + "_research_sizing:ResearchSizingRefused": _pending("C8"),
    _OPS + "dod_floor_ratchet:RatchetRefused": _pending("C8"),
    _OPS + "grind_ops:VerifyRefusalError": _pending("C8"),
    _OPS + "queue_promote:_OssMirrorWriteRefused": _pending("C8"),
    _OPS + "review_stamp:MintRefusal": _pending("C8"),
    _OPS + "daily_summary_gap:GapRefusal": _pending("822520"),
    _OPS + "dispatch_emit.run_landing:_Refused": _pending("d67b0abe6510"),
    _OPS + "dispatch_emit.land_blobs:_Refused": _pending("d67b0abe6510"),
    _OPS + "ceremony.commit_v2:CommitRefused": _pending("fcb310"),
}

#: Landing refusal reasons (``landing_integrity`` finding kinds) allowed to withhold or refuse a
#: landing, each with its class.
LANDING_REFUSAL_CLASS: Dict[str, str] = {
    **{reason: HEAD_INTEGRITY for reason in (
        "blob-drift", "branch-mismatch", "branch-unreadable", "chain-kept-off-head", "commit-set-not-recorded-hunks", "destructive-git", "detached-head",
        "halt-on-run-owned-merge", "head-moved", "import-closure", "kept-blob-stale",
        "land-ref-behind-upstream", "landing-tree-differs-from-measured", "lost-definition", "new-red", "own-hunk-head-moved",
        "post-commit-path-unlanded", "registry-incomplete", "run-token", "run-token-adopted", "run-token-claim-denied", "run-token-in-flight",
        "shared-path-sibling-held", "source-only-binding", "verify-overlay-red", "verify-overlay-unverified",
    )},
    **{reason: MALFORMED_REQUEST for reason in (
        "both-markers", "close-job-plan-mismatch", "credited-chunk-uncommitted",
        "credited-prefix-row-zero-paths", "empty-subject", "fanout-no-sizing", "fanout-parent-sizing",
        "fanout-plan-empty", "fanout-plan-path", "fanout-waves", "grind-params", "halt-no-cause", "halted-by-malformed-json", "halted-run",
        "ledger-row-judgeable", "malformed-request", "manifest-escapes-run-root", "mode-ambiguous", "needed-path-omitted",
        "no-close-job", "reach-claim-unreachable", "record-dir-escapes", "run-id-unsafe",
        "script-missing", "subject-declared-write-unattributed", "work-root",
        "research-belt", "untracked-in-merge-landing", "untracked-plan-unreadable",
    )},
    "test-product-evicted": HEAD_INTEGRITY,
    "pack-read-stall": BOX_DEGRADING,
    "secret-in-diff": IRREVERSIBLE_EXTERNAL,
}

#: Percolate preflight refusals keyed by reason. ``percolate.source_preflight.check_source_published``
#: returns a ``Refusal`` string whose ``.reason`` is the key emitted. A publish that
#: rolls back the last publish's commits, or has no stamp to show it does not, reaches every
#: consumer and cannot be recalled.
PERCOLATE_REFUSAL_CLASS: Dict[str, str] = {
    "source-lacks-published-head": IRREVERSIBLE_EXTERNAL,
    "mirror-without-source-head-stamp": IRREVERSIBLE_EXTERNAL,
}

_RAISE_REFUSAL = re.compile(r"^\s*raise\s+(?:\w+\.)*(\w*Refus\w*)", re.M)
_PENDING_OWNER = re.compile(r"^(C\d+|[A-Za-z0-9][A-Za-z0-9_-]{3,})$")


def guard_deny_class(name: str, *, subagent: bool = False) -> str | None:
    """The registered class for guard ``name`` (kebab or snake), else ``None``."""
    kebab = name.replace("_", "-")
    cls = GUARD_DENY_CLASS.get(kebab)
    if cls is None and subagent:
        cls = SUBAGENT_DENY_CLASS.get(kebab)
    return cls


def op_refusal_sites(ops_root: Path, package: str = "coordinator_core.ops") -> Dict[str, int]:
    """Every ``raise *Refus*`` in non-test modules under ``ops_root``, keyed ``module:Exception``."""
    found: Dict[str, int] = {}
    for path in sorted(ops_root.rglob("*.py")):
        if "tests" in path.parts or path.name.startswith("test_") or path.name == "conftest.py":
            continue
        rel = path.relative_to(ops_root).with_suffix("")
        module = ".".join((package, *rel.parts))
        for match in _RAISE_REFUSAL.finditer(path.read_text(encoding="utf-8")):
            key = f"{module}:{match.group(1)}"
            found[key] = found.get(key, 0) + 1
    return found


def registry_problems(
    guard_classes: Dict[str, str] | None = None,
    op_classes: Dict[str, OpClass] | None = None,
    refusal_sites: Iterable[str] = (),
    landing_classes: Dict[str, str] | None = None,
    percolate_classes: Dict[str, str] | None = None,
) -> List[Tuple[str, str]]:
    """``(site, reason)`` for every registry entry or op refusal that breaks the rule.

    Empty means the registry is consistent: every class is in the closed list, every
    pending fix names an owner, and every op refusal site is registered.
    """
    guards = GUARD_DENY_CLASS if guard_classes is None else guard_classes
    ops = OP_REFUSAL_CLASS if op_classes is None else op_classes
    landing = LANDING_REFUSAL_CLASS if landing_classes is None else landing_classes
    percolate = PERCOLATE_REFUSAL_CLASS if percolate_classes is None else percolate_classes
    problems: List[Tuple[str, str]] = []
    for reason, cls in percolate.items():
        if cls not in IRREVERSIBLE_CLASSES:
            problems.append((reason, f"percolate refusal class {cls!r} is not in IRREVERSIBLE_CLASSES"))
    for reason, cls in landing.items():
        if cls not in IRREVERSIBLE_CLASSES:
            problems.append((reason, f"landing refusal class {cls!r} is not in IRREVERSIBLE_CLASSES"))
    for name, cls in guards.items():
        if cls not in GUARD_CLASSES:
            problems.append((name, f"guard class {cls!r} is not an irreversible guard class"))
    for key, cls in ops.items():
        if isinstance(cls, dict):
            owner = cls.get("pending_fix", "")
            if set(cls) != {"pending_fix"} or not _PENDING_OWNER.match(str(owner)):
                problems.append((key, f"pending_fix needs a row or run id, got {cls!r}"))
        elif cls not in IRREVERSIBLE_CLASSES:
            problems.append((key, f"op class {cls!r} is not in IRREVERSIBLE_CLASSES"))
    for site in refusal_sites:
        if site not in ops:
            problems.append((site, "op refusal is neither classed nor pending a named fix"))
    return problems
