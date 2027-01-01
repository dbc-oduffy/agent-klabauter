"""Ratchet: every guard that can reach apply_guard_level is classified deny or ruled advisory."""

from __future__ import annotations

import ast
from pathlib import Path

from coordinator_core import deny_registry as dr
from coordinator_core.guard_census import BLOCK, reconcile

ROOT = Path(dr.__file__).resolve().parent
_GUARD_TREES = ("bash_guards", "hooks", "write_guards")


def _classified() -> set[str]:
    return set(dr.GUARD_DENY_CLASS) | set(dr.SUBAGENT_DENY_CLASS) | set(dr.ADVISORY_BY_RULING)


def _module_guard_names() -> dict[str, str]:
    """Every string a module binds to a public ``GUARD_NAME``, kebab-cased, with its source."""
    found: dict[str, str] = {}
    for sub in _GUARD_TREES:
        for path in sorted((ROOT / sub).rglob("*.py")):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Constant):
                    continue
                if not isinstance(node.value.value, str):
                    continue
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "GUARD_NAME":
                        found[node.value.value.replace("_", "-")] = f"{sub}/{path.name}"
    return found


def _dynamic_guard_names() -> dict[str, str]:
    from coordinator_core.bash_guards.roster import guard_roster
    from coordinator_core.write_guards.engine import discover_guard_names

    found = {e.id: "bash_guards.dispatch chain" for e in guard_roster()}
    loaded, failed = discover_guard_names()
    for name in (*loaded, *failed):
        found[name.replace("_", "-")] = "write_guards.engine"
    return found


def _unclassified(names: dict[str, str], classified: set[str]) -> list[str]:
    return sorted(f"{n} ({src})" for n, src in names.items() if n not in classified)


def test_every_guard_name_is_classified() -> None:
    modules = _module_guard_names()
    dynamic = _dynamic_guard_names()
    assert modules and dynamic
    assert {"guard-engine-corpus-only", "block-worktree-tool"} <= modules.keys()
    assert {"block-push-pr-non-owned-remote", "block-empty-source-push"} <= dynamic.keys()
    names = {**modules, **dynamic}
    missing = _unclassified(names, _classified())
    assert not missing, f"guards in none of GUARD_DENY_CLASS, SUBAGENT_DENY_CLASS, ADVISORY_BY_RULING: {missing}"


def test_an_unclassified_guard_name_turns_the_ratchet_red() -> None:
    names = {"block-injected-new-guard": "test", "destructive-rm": "test", "guard-turn-intent": "test"}
    assert _unclassified(names, _classified()) == ["block-injected-new-guard (test)"]


def test_a_guard_is_denying_or_advisory_never_both() -> None:
    denying = set(dr.GUARD_DENY_CLASS) | set(dr.SUBAGENT_DENY_CLASS)
    assert not denying & set(dr.ADVISORY_BY_RULING)


def test_every_ruling_has_a_one_line_reason() -> None:
    bad = sorted(n for n, why in dr.ADVISORY_BY_RULING.items() if not why.strip() or "\n" in why)
    assert not bad


def test_the_two_hook_denies_are_registered_and_census_blocks() -> None:
    assert dr.GUARD_DENY_CLASS["block-worktree-tool"] == dr.BOX_DEGRADING
    assert dr.GUARD_DENY_CLASS["block-workflow-foreign-emission"] == dr.DISRUPTIVE
    from coordinator_core.guard_census.hooks import ROWS

    fates = {row.name: row.fate for row in ROWS}
    assert fates["block-worktree-tool"] == BLOCK
    assert fates["block-workflow-foreign-emission"] == BLOCK
    problems = [p for p in reconcile() if "block-worktree-tool" in p or "block-workflow-foreign-emission" in p]
    assert not problems


def test_reference_doc_lists_every_classified_guard() -> None:
    doc = (ROOT.parent / "docs" / "reference" / "guard-deny-classification.md").read_text(encoding="utf-8")
    missing = sorted(n for n in _classified() if f"`{n}`" not in doc)
    assert not missing, f"guards absent from docs/reference/guard-deny-classification.md: {missing}"
