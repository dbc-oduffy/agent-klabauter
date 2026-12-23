"""Every plugin write guard the script still runs has a `preuse-write-dispatch` rule row at least as wide.

The scopes come from the plugin's REAL_GUARD_REGISTRY under CLAUDE_PLUGIN_ROOT when readable, else from
the snapshot below. Each suffix in each directory, and each basename, must satisfy some row's needles.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks.production_leg_ledger import PRODUCTION_LEG_RULES

#: Answered by the engine, so deliberately in no row.
_ENGINE_ANSWERED = frozenset({"guard-abs-path-literal-on-write.py", "em-presubmit-advisory.py"})

_DOCTRINE = ("coordinator/skills/", "coordinator/agents/", "coordinator/commands/", "coordinator/snippets/",
             "coordinator/docs/wiki/")

#: guard -> (path_suffixes, directory_substrings, basenames)
_PINNED_SCOPES = {
    "guard-python-syntax-on-write.py": ((".py",), ("coordinator/",), ()),
    "guard-oss-payload-locality.py": ((".py", ".md"), ("coordinator/",), ()),
    "nudge-plan-test-surface-tier.py": ((".md",), ("docs/plans/",), ()),
    "guard-prompt-surface-citations.py": (
        (".md",), ("coordinator/agents/", "coordinator/skills/", "coordinator/commands/",
                   "coordinator/snippets/", "coordinator/pipelines/"), ()),
    "guard-doctrine-changelog-prose.py": (
        (".md", ".schema.json"), (*_DOCTRINE, "coordinator/schemas/"), ("coordinator.local.md",)),
    "check-claude-md-size.py": (
        ("CLAUDE.md", "AGENTS.md", "em-operating-doctrine.md", "agent-role-dispatched.md"), (), ()),
    "guard-test-tree-git-fixture-spawn.py": ((".py",), ("tests/",), ()),
    "guard-doctrine-surface-ratio.py": ((".md",), _DOCTRINE, ()),
    "guard-posix-invocation-doctrine-write.py": (
        (), ("coordinator/skills/", "coordinator/commands/", "coordinator/docs/wiki/"), ()),
    "guard-handoff-summary-cap-on-write.py": ((".md",), ("state/handoffs/",), ()),
    "guard-autonomous-sentinel-write.py": ((), ("autonomous-run-",), ()),
    "guard-engine-mirror-write.py": ((), ("/agent-one/", "/agent-two/"), ()),
    "guard-canvas-citation-needs-harvest.py": ((".md",), ("docs/plans/",), ()),
    "guard-research-layout-write.py": ((), ("docs/research/",), ()),
    "guard-decision-record-authority.py": ((), ("docs/decisions/",), ()),
    "guard-state-binary-write.py": ((), ("state/",), ()),
}


def _live_scopes() -> dict | None:
    root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    scripts = Path(root) / "hooks" / "scripts" if root else None
    if scripts is None or not (scripts / "_guard_runner.py").is_file():
        return None
    saved_path, saved_modules = list(sys.path), set(sys.modules)
    sys.path.insert(0, str(scripts))
    try:
        spec = importlib.util.spec_from_file_location("_guard_runner_under_check", scripts / "_guard_runner.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return {
            Path(g.module_path).name: (
                tuple(sorted(g.descriptor.path_suffixes)),
                tuple(g.descriptor.directory_substrings),
                tuple(sorted(g.descriptor.basenames)),
            )
            for g in module.REAL_GUARD_REGISTRY
        }
    finally:
        sys.path[:] = saved_path
        for name in set(sys.modules) - saved_modules:
            if str(getattr(sys.modules[name], "__file__", None) or "").startswith(str(scripts)):
                del sys.modules[name]


def _paths(suffixes, directories, basenames):
    """One path per (suffix x directory) pair and per basename that the guard's scope admits."""
    for directory in directories or ("",):
        for suffix in suffixes or ("",):
            joined = "/r/" + directory.lstrip("/")
            yield joined + ("x" + suffix if joined.endswith("/") else "x/f" + suffix)
    for basename in basenames:
        yield "/r/" + basename


def _covered(path: str) -> bool:
    folded = path.casefold()
    return any(
        any(all(part.casefold() in folded for part in alt.split("&")) for alt in rule.needles.split("|"))
        for rule in PRODUCTION_LEG_RULES
        if rule.leg == "preuse-write-dispatch" and rule.needles
    )


def _uncovered(scopes: dict) -> dict:
    missing = {}
    for guard, scope in scopes.items():
        if guard in _ENGINE_ANSWERED:
            continue
        # External workspace roots come from this box's registry; the door probe covers them.
        if guard == "guard-engine-mirror-write.py":
            scope = (scope[0], tuple(d for d in scope[1] if d.startswith("/agent-")), scope[2])
        bad = [p for p in _paths(*scope) if not _covered(p)]
        if bad:
            missing[guard] = bad
    return missing


@pytest.mark.parametrize("source", ["pinned", "live"])
def test_every_filtered_guard_scope_is_inside_some_rule_row(source):
    scopes = _PINNED_SCOPES if source == "pinned" else _live_scopes()
    if scopes is None:
        pytest.skip("CLAUDE_PLUGIN_ROOT names no readable plugin guard registry")
    assert not _uncovered(scopes)


def test_a_guard_with_no_matching_row_is_reported_by_name():
    assert list(_uncovered({"guard-new.py": ((".md",), ("docs/elsewhere/",), ())})) == ["guard-new.py"]


def test_the_probe_row_exists_for_external_workspaces():
    assert any(r.leg == "preuse-write-dispatch" and r.probe == "external-workspace" for r in PRODUCTION_LEG_RULES)
