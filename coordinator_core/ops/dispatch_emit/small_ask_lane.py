"""Policy constants and the one-module footprint test for the small-ask lane (XS and S arms)."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Iterable, Optional

from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit.xs_scout_values import _TEST_PATH

#: Plan-author model for an S-arm plan; M and larger keep their tier.
S_PLAN_AUTHOR_TIER = "sonnet"
S_PLAN_AUTHOR_MODEL = S_PLAN_AUTHOR_TIER
#: Exactly one code-reviewer on a small arm, never zero.
SMALL_ARM_CODE_REVIEWERS = 1


def _exists_at_head(repo_root: str, rel: str) -> bool:
    return run_git(["cat-file", "-e", f"HEAD:{rel}"], cwd=repo_root).returncode == 0


def one_module_footprint(writes: Iterable[str], repo_root: Optional[str] = None) -> bool:
    """True when `writes` is one file, or one non-test source file plus its existing test files.

    A test file counts when `xs_scout_values._TEST_PATH` matches it and its stem contains the source
    module's stem. With `repo_root`, each test file must also exist at HEAD; without it that check is skipped.
    """
    paths = list(dict.fromkeys(str(w).replace("\\", "/") for w in writes if str(w).strip()))
    if not paths:
        return False
    if len(paths) == 1:
        return True
    sources = [p for p in paths if not _TEST_PATH.search(p)]
    tests = [p for p in paths if _TEST_PATH.search(p)]
    if len(sources) != 1 or not tests:
        return False
    stem = PurePosixPath(sources[0]).stem
    if not stem or any(stem not in PurePosixPath(t).stem for t in tests):
        return False
    return repo_root is None or all(_exists_at_head(repo_root, t) for t in tests)
