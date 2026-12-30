"""sizing.accept_unanchored_addition: an accepted clause becomes an anchored register row."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

import coordinator_core.ops.sizing_accept_unanchored_addition as mod
from coordinator_core.testing import git_setup
from coordinator_core.sizing_assemble import unanchored_intent_clauses

# Declared: the op resolves its worktree root through git.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_CLAUSE = "loads a domain's accepted rulings at session start"
_ASK = "Fix the sizer so every requirement clause traces to a row anchor."


def _repo(tmp_path: Path) -> Path:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    tmp_path.mkdir(parents=True, exist_ok=True)
    git_setup.run(["git", "-C", str(tmp_path), "init"], check=True, capture_output=True, env=env,
                   stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return tmp_path


def _write(repo: Path) -> Path:
    path = repo / "state" / "sizings" / "2026-12" / "s.yaml"
    path.parent.mkdir(parents=True)
    doc = {
        "schema": "sizing-object",
        "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "routed",
        "premise": {"provenance": "read", "evidence": "test fixture"},
        "intent": f"Fix the sizer, and {_CLAUSE}",
        "requirement_register": {
            "sources": [{"doc": "state/sizings/2026-12/s.yaml", "ref": "ask"}],
            "rows": [{"id": "R1", "source_text": _ASK, "anchor": "ask", "surface": "internal",
                      "status": "open", "claimed_by": []}],
        },
    }
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _params(**over):
    return {"sizing": "state/sizings/2026-12/s.yaml", "clause": _CLAUSE,
            "em_rationale": "the EM wants it", "session_id": "sid-1", **over}


def test_accept_anchors_the_flagged_clause(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    path = _write(repo)
    assert unanchored_intent_clauses(yaml.safe_load(path.read_text(encoding="utf-8"))) == [_CLAUSE]
    result = mod._handler(_params(), repo_root=repo / ".git")
    assert result["exit_code"] == 0 and result["applied"] is True, result
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert unanchored_intent_clauses(doc) == []
    assert doc["requirement_register"]["rows"][-1]["anchor"].endswith("from sid-1")


def test_a_second_accept_is_a_no_op(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _write(repo)
    mod._handler(_params(), repo_root=repo / ".git")
    again = mod._handler(_params(), repo_root=repo / ".git")
    assert again["exit_code"] == 0 and again["applied"] is False


@pytest.mark.parametrize("missing", ["clause", "em_rationale", "session_id"])
def test_a_missing_param_is_refused(tmp_path: Path, missing: str) -> None:
    repo = _repo(tmp_path)
    _write(repo)
    assert mod._handler(_params(**{missing: ""}), repo_root=repo / ".git")["exit_code"] == 1


def test_a_clause_not_in_the_intent_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    path = _write(repo)
    before = path.read_text(encoding="utf-8")
    assert mod._handler(_params(clause="something never composed"), repo_root=repo / ".git")["exit_code"] == 1
    assert path.read_text(encoding="utf-8") == before
