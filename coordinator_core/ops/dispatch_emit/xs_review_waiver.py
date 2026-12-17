"""The retired XS review waiver (an XS or S run always keeps its one code-reviewer), plus the two measured inputs (diff lines, falsifier ran)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Optional

from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit import xs_diff_budget

#: The diff bound the retired waiver used; no decision reads it now.
MAX_XS_DIFF_LINES = 40

#: Test-leg statuses on which the scoped tests passed on the run's sha.
_PASSED = ("pass", "pass-with-skips")


def xs_review_waived(
    *,
    declared_xs: bool,
    changed_lines: Optional[int],
    code_paths: Sequence[str],
    scoped_test_targets: bool,
    falsifier_ran: bool,
    xs_tail: bool = False,
) -> bool:
    """Always False: an XS or S run keeps exactly one code-reviewer, whatever its test colour or diff size
    (`SMALL_ARM_CODE_REVIEWERS`). The parameters stay so a caller of the retired decision still binds."""
    return False


def xs_diff_changed_lines(repo_root: str | Path, paths: Sequence[str]) -> Optional[int]:
    """Added + removed lines of `paths` against HEAD from one `git diff --numstat`, or None when it cannot be
    measured (no paths, git failed). A declared path on disk that numstat reports no row for (a new, untracked
    file, or an unchanged one) counts its whole line total, so the answer only ever over-counts and never waives
    a diff it could not see."""
    declared = [str(p).replace("\\", "/") for p in paths if str(p).strip()]
    root = Path(repo_root)
    if not declared:
        return None
    res = run_git(["diff", "--numstat", "HEAD", "--", *declared], cwd=str(root))
    if res.returncode != 0:
        return None
    rows = xs_diff_budget.parse_numstat(res.stdout)
    seen = {path for _a, _d, path in rows}
    total = sum(added + deleted for added, deleted, _path in rows)
    for rel in declared:
        target = root / rel
        if rel in seen or not target.is_file():
            continue
        try:
            with target.open("rb") as handle:
                total += sum(1 for _ in handle)
        except OSError:
            return None
    return total


def xs_falsifier_ran(test_result: Any, *, declares_falsifier: bool) -> bool:
    """True when the scoped-test leg ran (a nonzero `tests_run`) and passed on the run's sha; a row that
    declares a falsifier also needs the leg to record `red_without_change: true`. Anything else, a missing or
    non-mapping result included, is False."""
    if not isinstance(test_result, dict):
        return False
    run = test_result.get("tests_run")
    if isinstance(run, bool) or not isinstance(run, int) or run <= 0:
        return False
    if test_result.get("status") not in _PASSED:
        return False
    return test_result.get("red_without_change") is True if declares_falsifier else True
