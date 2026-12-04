"""UE engine-facts clause for composed briefs.

`ue_engine_facts_clause(repo_root)` returns the clause when example-retrieval-repo serves the ue-addon
source for the repo, else "". No subprocess, no socket; detection is delegated to the addon's
own detector (never a second marker list here, never a recursive `.uproject` search).
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

from coordinator_core.hooks.example_retrieval_repo_detect import find_example_retrieval_repo_dir

_LOG = logging.getLogger(__name__)

_ADDON_MODULE = "project_rag_ue_addon"

CLAUSE_STALE_LINE = (
    "UE project: your training data on UE5 APIs is stale. Before writing or asserting UE API, "
    "call project_engine_session_primer once, then project_cpp_symbol / project_semantic_search; "
    "validate with validate_ue_api."
)
CLAUSE_ENUMERATION_LINE = (
    'For "what exists" use project_engine_list_modules or the listing tools, not semantic search; '
    "example_retrieval_repo_instructions() maps the rest."
)
# A failed search bootstrap is a degraded leg, never a halted one: the stale line above makes the
# search a first call, and an agent reading it as mandatory aborts the review when the index is
# warming (run aa8623, 47 bands wall_cut). Names the reply key so the degrade is recorded.
CLAUSE_DEGRADE_LINE = (
    "If project_semantic_search or another index call returns warming, partial_coverage, a timeout "
    "or is unavailable, never stop or abort the review: retry once, else use structural tools or "
    "scoped grep, continue, and record `search_degraded: <reason>` in your reply."
)
CLAUSE = CLAUSE_STALE_LINE + "\n" + CLAUSE_ENUMERATION_LINE + "\n" + CLAUSE_DEGRADE_LINE


EXAMPLE_GAME_REPO_FIRST_LINE = (
    "To drive a live Unreal editor, use the example-game-repo-control tools before writing your own script."
)

CITATION_MARK = "cite every UE fact"
CITATION_CLAUSE = (
    f"UE project with example-game-repo: {EXAMPLE_GAME_REPO_FIRST_LINE} Query example-retrieval-repo before writing or asserting any UE fact, and "
    f"{CITATION_MARK} as `[rag: <tool> <subject>]`, <tool> the bare tool name you called and "
    "<subject> a string from its input. For each UE file you edit, your final report carries one "
    "line `<repo-relative path>: [rag: ...]`. Citations go in the report, never in source "
    "comments. If an index call fails, retry once, record `search_degraded: <reason>` and "
    "continue the task."
)


def ue_citation_clause(repo_root: str) -> str:
    """CITATION_CLAUSE when `repo_root` is a UE repo and example-game-repo is installed, else ""; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import rag_use

        if rag_use.is_ue_repo(repo_root) and rag_use.example_game_repo_installed(repo_root):
            return CITATION_CLAUSE
        return ""
    except Exception:
        _LOG.debug("ue citation-clause detection failed; treating as absent", exc_info=True)
        return ""


def ue_engine_facts_clause(repo_root: str) -> str:
    """CLAUSE and CITATION_CLAUSE, each on its own gate and newline-joined; "" when neither holds."""
    return "\n".join(c for c in (_engine_clause(repo_root), ue_citation_clause(repo_root)) if c)


def _engine_clause(repo_root: str) -> str:
    """CLAUSE when example-retrieval-repo serves the ue-addon for `repo_root`, else ""; never raises."""
    try:
        rag_dir = find_example_retrieval_repo_dir(repo_root)
        if rag_dir is None:
            return ""
        if importlib.util.find_spec(_ADDON_MODULE) is None:
            return ""
        from example_retrieval_repo_ue_addon.tooling_opt_in import ue_tooling_enabled

        return CLAUSE if ue_tooling_enabled(Path(repo_root)) else ""
    except Exception:
        _LOG.debug("ue engine-facts detection failed; treating as not served", exc_info=True)
        return ""
