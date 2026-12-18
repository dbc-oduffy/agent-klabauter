"""Tests for PRODUCTION_LEG_LEDGER: manifest coverage, entry shape and native-op resolution."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

from coordinator_core.hooks.production_leg_ledger import PRODUCTION_LEG_LEDGER, LegEntry

_EVENTS = ("PreToolUse", "PostToolUse")

#: Snapshot of the PreToolUse/PostToolUse script and then_script legs of the plugin manifest,
#: used when CLAUDE_PLUGIN_ROOT names no readable hooks/dispatch-manifest.json.
_PINNED_LEGS = frozenset(
    {
        "guard-recursive-grep-repo-root",
        "guard-home-root-write",
        "guard-self-clone-into-repo",
        "guard-runaway-spawn",
        "guard-grep-tool-scope",
        "guard-git-merge-dirty-tree",
        "guard-msys-ps-wait",
        "guard-family-stage-prompt-preamble",
        "guard-codex-exec-windows-sandbox",
        "em-presubmit-advisory",
        "preuse-search-rag-hint",
        "guard-corpus-first",
        "preuse-agent-dispatch",
        "preuse-monitor-dispatch",
        "preuse-sendmessage-dispatch",
        "nudge-named-agent-report-delivery",
        "preuse-skill-dispatch",
        "guard-loop-arming-cadence",
        "preuse-workflow-dispatch",
        "guard-p4-no-submit-mcp",
        "preuse-write-dispatch",
        "pretooluse-config-abs-path-guard",
        "block-worktree-tool",
        "postuse-subagent-compaction-warning",
        "postuse-sendmessage-unimatrix-route",
        "postuse-stop-family-dispatch",
        "postuse-split-readme-autosync",
        "postuse-declaration-gate",
        "postuse-agent-dispatch",
        "example_retrieval_repo_abort_banner",
    }
)


def _manifest_legs() -> frozenset:
    root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if root:
        path = Path(root) / "hooks" / "dispatch-manifest.json"
        if path.is_file():
            manifest = json.loads(path.read_text(encoding="utf-8"))
            legs = set()
            for event in _EVENTS:
                for entry in manifest.get(event, []):
                    for key in ("script", "then_script"):
                        name = entry.get(key)
                        if name:
                            legs.add(name[:-3] if name.endswith(".py") else name)
            return frozenset(legs)
    return _PINNED_LEGS


def test_every_manifest_leg_is_in_the_ledger():
    missing = sorted(_manifest_legs() - set(PRODUCTION_LEG_LEDGER))
    assert not missing, f"production legs absent from PRODUCTION_LEG_LEDGER: {missing}"


def test_pinned_snapshot_is_covered_even_when_a_live_manifest_is_read():
    assert not (_PINNED_LEGS - set(PRODUCTION_LEG_LEDGER))


@pytest.mark.parametrize("leg", sorted(PRODUCTION_LEG_LEDGER))
def test_entry_sets_exactly_one_of_native_op_and_reason(leg):
    entry = PRODUCTION_LEG_LEDGER[leg]
    assert (entry.native_op is None) != (entry.reason is None)


def test_leg_entry_refuses_both_neither_and_a_placeholder_reason():
    with pytest.raises(ValueError):
        LegEntry(native_op="hooks.x", reason="because")
    with pytest.raises(ValueError):
        LegEntry()
    with pytest.raises(ValueError):
        LegEntry(reason="Not ported yet.")
    with pytest.raises(ValueError):
        LegEntry(native_op="hooks.x", platform="linux")
    assert LegEntry(native_op="hooks.x", platform="win32").native_ops == ("hooks.x",)


def test_contract_dispositions_named_by_the_plan():
    ledger = PRODUCTION_LEG_LEDGER
    assert ledger["guard-family-stage-prompt-preamble"].native_op == "hooks.guard_family_stage_prompt_preamble"
    assert ledger["guard-home-root-write"].native_ops == (
        "bash_guards.block_home_root_bash_write",
        "write_guards.block_home_root_write",
    )
    assert ledger["block-worktree-tool"].native_op == "hooks.block_worktree_tool"
    assert ledger["guard-runaway-spawn"].native_op is None
    assert ledger["em-presubmit-advisory"].native_op is None
    assert ledger["guard-msys-ps-wait"].platform == "win32"
    assert ledger["guard-codex-exec-windows-sandbox"].platform == "win32"


def _native_op_cases():
    for leg, entry in sorted(PRODUCTION_LEG_LEDGER.items()):
        for op in entry.native_ops:
            yield leg, op


def _resolves(op: str) -> bool:
    if op.startswith("hooks."):
        from coordinator_core.ops._registry_map import resolves

        return resolves(op)
    return importlib.util.find_spec(f"coordinator_core.{op}") is not None


@pytest.mark.parametrize("leg,op", list(_native_op_cases()))
def test_native_op_resolves(leg, op):
    assert _resolves(op), f"{leg}: native op {op} does not resolve"
