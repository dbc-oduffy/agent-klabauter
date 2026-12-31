"""Small-ask policy, including the approved default S plan and prep-repair mid tier."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import PurePosixPath
from typing import Iterable, Iterator, Optional

from coordinator_core.agent_pipe import model_tiers
from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit.xs_scout_values import _TEST_PATH

#: Plan-author model for an S-arm plan; M and larger keep their tier.
S_PLAN_AUTHOR_TIER = "sonnet"
S_PLAN_AUTHOR_MODEL = S_PLAN_AUTHOR_TIER
S_PLAN_AUTHOR_TIER_NUMBER = 2
S_PLAN_AUTHOR_ROLE = "coordinator:plan-author"
S_PLAN_AUTHOR_SITES = frozenset({"plan", "plan-prep-repair"})
#: Reserved comment immediately after the agent call's options comma. Delivery consumes it
#: only on the internal engine-composed ask path; script text alone conveys no authority.
S_PLAN_AUTHOR_SITE_MARKER = "/*__sPlanTier2__*/"
#: Exactly one code-reviewer on a small arm, never zero.
SMALL_ARM_CODE_REVIEWERS = 1

_S_PLAN_AUTHOR_SELECTED: ContextVar[bool] = ContextVar("s_plan_author_selected", default=False)


def approved_s_plan_author_selection(agent_type: str, routed_model: Optional[str], chosen_model: Optional[str]) -> bool:
    """Whether the default S call's cheaper-model decision is the approved exception."""
    return agent_type == S_PLAN_AUTHOR_ROLE and routed_model is None and chosen_model == S_PLAN_AUTHOR_MODEL


@contextmanager
def bind_s_plan_author_selection(selected: bool) -> Iterator[None]:
    """Bind the internal compose decision for one model-option emission, then restore it."""
    token = _S_PLAN_AUTHOR_SELECTED.set(selected)
    try:
        yield
    finally:
        _S_PLAN_AUTHOR_SELECTED.reset(token)


def s_plan_author_model_for_family(family: str, agent_type: str, pin: Optional[str]) -> Optional[str]:
    """Translate only the admitted S Sonnet pin; None leaves normal family policy in charge."""
    if _S_PLAN_AUTHOR_SELECTED.get() and agent_type == S_PLAN_AUTHOR_ROLE and pin == S_PLAN_AUTHOR_MODEL:
        return model_tiers.resolve(family, S_PLAN_AUTHOR_TIER_NUMBER)[1]
    return None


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
