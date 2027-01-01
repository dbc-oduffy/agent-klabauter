"""Zero-spawn, fast-tier growth ratchet over the Bash-guard hot-path surface.

Spec backlink: docs/plans/2026-09-11-every-bash-call-pays-23k-lines-of-guard.md
(chunk C4 / AC7-AC9).

Three independent pins, each a per-commit OBSERVER over the hot-path
surface `dispatch.py`/`dispatch_checks.py` -- both imported per-invocation
by every peer session's Bash/PowerShell fire:

1. Eager-import count -- module-scope `import`/`from ... import`
   statements in `dispatch.py`.
2. `dispatch_checks.py` + `_dc_*.py` aggregate line count.
3. Registered-entry count -- `len(guard_roster())`.

Discriminator against
`coordinator_core/tests/test_hot_path_hook_import_budget.py`: that file's
`bash_guards_dispatch` row (`module_count_ceiling`) measures the real COLD
CLOSURE via a subprocess-spawning `len(sys.modules)` delta and is the
AUTHORITATIVE BAR over that closure -- it stays cadence-tier because a
fresh interpreter is not free. THIS file answers a cheaper structural
question (does the eager-import COUNT in `dispatch.py`'s own source, the
line count of `dispatch_checks.py`, or the registered-entry count grow)
with pure `ast`/text parsing -- zero subprocesses, fast tier -- so it
observes every commit instead of every cadence run. A legitimate growth
updates BOTH pins together; a green leg here is never sufficient on its own
to justify raising `module_count_ceiling`, and vice versa.

No leg of this module mutates a tracked file. The three measured inputs
are read through module-level indirections -- `_DISPATCH_PY_PATH`,
`_DISPATCH_CHECKS_PY_PATH`, and `_guard_roster_provider` (defaults to
`guard_roster`) -- so the red legs monkeypatch the path constants to a
`tmp_path` copy and the provider to a synthetic roster, while the green
legs read the real tree through the module defaults. `dispatch.py` and
`dispatch_checks.py` are imported per-invocation by every peer session's
Bash/PowerShell fire on a tree CLAUDE.md sizes at ~50 concurrent sessions;
a literal inject-and-revert into either live file is FORBIDDEN here
(CLAUDE.md's load norm) and is not how any leg of this module operates.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Callable, Sequence

import pytest

from coordinator_core.bash_guards.roster import guard_roster as _live_guard_roster

_REPO_ROOT = Path(__file__).resolve().parents[3]

#: Path indirection for leg 1 -- monkeypatched to a tmp_path copy by the red
#: leg, never mutated in place.
_DISPATCH_PY_PATH = _REPO_ROOT / "coordinator_core" / "bash_guards" / "dispatch.py"

#: Path indirection for leg 2 -- monkeypatched to a tmp_path copy by the red
#: leg, never mutated in place.
_BASH_GUARDS_DIR = _REPO_ROOT / "coordinator_core" / "bash_guards"


def _dispatch_checks_aggregate_paths() -> list[Path]:
    """The facade plus every `_dc_*.py` family module -- all imported on every
    Bash fire through `dispatch_checks`. Reads `_BASH_GUARDS_DIR` at call time
    so the red leg can point it at a tmp_path copy."""
    return [_BASH_GUARDS_DIR / "dispatch_checks.py"] + sorted(
        _BASH_GUARDS_DIR.glob("_dc_*.py")
    )

#: Roster-provider indirection for leg 3 -- monkeypatched to a synthetic
#: callable by the red leg, defaults to the live registration.
GuardRosterProvider = Callable[[], Sequence[object]]
_guard_roster_provider: GuardRosterProvider = _live_guard_roster

# Pins below are independent second copies of the measured size, per AC7 --
# never `len()` of the thing they guard, never raised to make a red pass.
# Measured 2026-09-24, Linux-6.18.44-fc-v37-x86_64-with-glibc2.39,
# CPython 3.11.15, against dispatch.py post-P070-C3's eager-import shed.
# _EAGER_IMPORT_CEILING: 21 since the merge of main, 2026-12-24 (EM ruling). `_dc_git_probe` is named
# directly; `dispatch_checks` loads it in any case, so no module is added.
_EAGER_IMPORT_CEILING = 21
# 11284 -> 11312: e7b6940905 (parent 572fba1c48, +28: check_validate_commit's scoped-deletion and
# SCOPE-once leg); parent 68b5c75cda holds the 11284 base unchanged. Merge 7b5405ad04.
# 11312 -> 11315: check_destructive_rm resolves a relative rm target against the payload cwd
# (the warm engine's process cwd is not the session's); EM ruling, break-class fix.
# 11315 -> 11321: a leading assignment no longer makes a heredoc shell-fed (74c18c98e6,
# orphan-guard false positive, break-class).
# 11321 -> 11332: consolidation merge of machine-a/2026-10-04to12 unions both branches' guards
# (PM-directed fleet branch consolidation, 2026-10-13).
# 11332 -> 11341: the foreign-hunk check lets a merge conclusion stage MERGE_HEAD's
# incoming paths (slice 6 of PM batch ask-parent-20261016T003841-924a0e, break-class); the
# probe itself lives in _merge_incoming.py, only the call site is here.
# Re-pinned to the facade-plus-_dc_* aggregate by the dispatch-checks split
# (docs/plans/2026-10-22-dispatch-checks-split-into-guard-family-modules.md; the plan, not R1,
# sanctions this one ceiling edit). Baseline was a single 11414-line file at d913f5b (already over
# the old 11341 pin). Folded to eight _dc_* modules by the EM ruling (plan row C21): measured
# aggregate 348 facade + 11587 across 8 _dc_* modules = 11935; the +521 over 11414 is
# per-module import-header overhead only, no logic added. Comment trims since then
# leave the measured aggregate below this pin.
# 11935 -> 11968: the merge of main, 2026-12-24 (EM ruling), unions both branches: main's heredoc advisory
# learned `cd` prefixes and the scratch directories (_dc_rewrites.py, +33).
# 11968 -> 11971: releases 4.9 and 4.9.1 joined, 2026-12-24 (EM ruling): their ssh-delete lines beside main's.
_DISPATCH_CHECKS_AGGREGATE_LINE_CEILING = 11971
_REGISTERED_ENTRY_CEILING = 85  # + em-code-edit-pause (PM ruling 2026-12-24: a timed pause after a run of code edits); +guard-recursive-grep-repo-root, guard-self-clone-into-repo, guard-msys-ps-wait, guard-codex-exec-windows-sandbox (production Bash legs ported native); + block-doctrine-guard-lowering (an agent never changes the doctrine guard level); + background-suite-mutex (suite and heavy runs move to a background task); + deny-subagent-engine-fire (a subagent never fires an engine run); + block-empty-source-push (empty-source push deletes a branch); + block-external-workspace-vcs-write; + block-drive-root-new-dir-bash-write; + block-push-pr-non-owned-remote (publish is the line); + trailing-background-ampersand, move-from-inside-cwd (example-game-repo-3b friction advisories); + block-home-root-bash-write; + guard-post-executor-verification (EM verification after an executor); + guard-heavy-command-admission (box-capacity admission plan); + deploy-dirty-tree; + guard-subagent-heavy-ue-launch (coordinator-content-repo-55 ask, DoE 169088ceb); + block-whole-filesystem-scan; + block-hand-authored-handoff-creation; + block-editor-kill-by-name, block-unreal-engine-resave, block-perforce-submit, block-topic-branch, block-dev-repo-sentinel-removal deny leg; + piped-pytest-exit-advisory, block-venv-creation (PM directive 2026-09-29), background-publish, headless-claude-plugin-dir; + xs-lane-shell-write; + block-em-post-fire-product-write (floor-named post-fire deny)


def _count_module_scope_imports(source: str) -> int:
    """Count `import`/`from ... import` statements at true
    module-execution scope (the AST's top-level `Module.body`) -- an import
    deferred into a function body (P070-C3's lever (a)) does not count."""
    tree = ast.parse(source)
    return sum(
        1 for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))
    )


def _count_lines(source: str) -> int:
    return len(source.splitlines())


def _assert_eager_import_ratchet() -> None:
    count = _count_module_scope_imports(
        _DISPATCH_PY_PATH.read_text(encoding="utf-8")
    )
    assert count <= _EAGER_IMPORT_CEILING, (
        f"dispatch.py's module-scope import count ({count}) exceeds its "
        f"per-commit pin ({_EAGER_IMPORT_CEILING}). Defer the new import "
        "into the function that references it, per P070-C3's lever (a) -- "
        "do not raise this pin."
    )


def _assert_dispatch_checks_line_ratchet() -> None:
    count = sum(
        _count_lines(p.read_text(encoding="utf-8"))
        for p in _dispatch_checks_aggregate_paths()
    )
    assert count <= _DISPATCH_CHECKS_AGGREGATE_LINE_CEILING, (
        f"dispatch_checks.py + _dc_*.py aggregate line count ({count}) exceeds "
        f"its per-commit pin ({_DISPATCH_CHECKS_AGGREGATE_LINE_CEILING}). Move "
        "the new guard to its own module outside the _dc_ family, or raise "
        "this pin in a commit citing the EM/PM ruling that sanctioned it."
    )


def _assert_registered_entry_ratchet() -> None:
    count = len(_guard_roster_provider())
    assert count <= _REGISTERED_ENTRY_CEILING, (
        f"dispatch.py's registered guard-entry count ({count}) exceeds its "
        f"per-commit pin ({_REGISTERED_ENTRY_CEILING}). This fast-tier pin "
        "is the per-commit observer; test_hot_path_hook_import_budget.py's "
        "bash_guards_dispatch row is the authoritative cold-closure bar -- "
        "a legitimate growth updates both together."
    )


def test_eager_import_ratchet_green_at_head() -> None:
    """AC7 leg 1, green: dispatch.py's real, tracked module-scope import
    count sits at or under the pin."""
    _assert_eager_import_ratchet()


def test_eager_import_ratchet_reds_on_synthetic_growth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC7 leg 1, red: a synthetic copy of dispatch.py with one extra
    module-scope import trips the pin. Never touches the tracked file."""
    synthetic = tmp_path / "dispatch.py"
    original = _DISPATCH_PY_PATH.read_text(encoding="utf-8")
    synthetic.write_text(
        original
        + "\nimport coordinator_core.bash_guards._advisory_value as "
        "_synthetic_growth_marker\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "_DISPATCH_PY_PATH", synthetic)
    with pytest.raises(AssertionError):
        _assert_eager_import_ratchet()


def test_dispatch_checks_line_ratchet_green_at_head() -> None:
    """AC7 leg 2, green."""
    _assert_dispatch_checks_line_ratchet()


def test_dispatch_checks_line_ratchet_reds_on_synthetic_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC7 leg 2, red: tmp_path copies of the facade and every _dc_* module,
    the facade grown past the pin by a full pin's worth of lines. Never
    touches the tracked files."""
    for src in _dispatch_checks_aggregate_paths():
        (tmp_path / src.name).write_text(
            src.read_text(encoding="utf-8"), encoding="utf-8"
        )
    extra_lines = (
        "\n".join(
            f"# synthetic-growth-{i}"
            for i in range(_DISPATCH_CHECKS_AGGREGATE_LINE_CEILING)
        )
        + "\n"
    )
    facade = tmp_path / "dispatch_checks.py"
    facade.write_text(
        facade.read_text(encoding="utf-8") + extra_lines, encoding="utf-8"
    )
    monkeypatch.setattr(sys.modules[__name__], "_BASH_GUARDS_DIR", tmp_path)
    with pytest.raises(AssertionError):
        _assert_dispatch_checks_line_ratchet()


def test_registered_entry_ratchet_green_at_head() -> None:
    """AC7 leg 3, green."""
    _assert_registered_entry_ratchet()


def test_registered_entry_ratchet_reds_on_synthetic_growth(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC7 leg 3, red: a synthetic roster one entry past the pin. Never
    invokes the live `guard_roster()` or touches `dispatch.py`."""
    synthetic_roster = tuple(range(_REGISTERED_ENTRY_CEILING + 1))
    monkeypatch.setattr(
        sys.modules[__name__], "_guard_roster_provider", lambda: synthetic_roster
    )
    with pytest.raises(AssertionError):
        _assert_registered_entry_ratchet()
