
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import coordinator_core.workstream_complete as wsc
from coordinator_core.testing import git_setup
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.ops.ceremony import wsc_disposition

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
_SID = "66666666-6666-4666-8666-666666666666"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True, **_NO_WINDOW
    ).stdout.strip()


def _commit(root: Path, name: str, trailer: str = "") -> str:
    (root / name).write_text(f"{name}\n", encoding="utf-8")
    _git(root, "add", name)
    message = f"add {name}\n\n{trailer}" if trailer else f"add {name}"
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    seed = _commit(root, "seed.txt")
    claim = hub_for_common(root / ".git") / _SID
    claim.mkdir(parents=True)
    (claim / "head_at_start").write_text(seed, encoding="utf-8")
    monkeypatch.setattr(
        wsc,
        "compute_session_shape_gate",
        lambda _root, history=None: wsc.SessionShapeGate(
            sid=_SID,
            disposition=wsc_disposition.SINGLE_SESSION,
            consumed_handoff="",
            diagnostics=[],
            consumed_handoff_paths=(),
            detection={},
        ),
    )
    return root


def _review_scale(root: Path, decisions: dict) -> dict:
    decisions = {"executor_dispatched": True, "shared_schema_touched": False, **decisions}
    return wsc.brief(decisions=decisions, repo_root=root)["gates"]["review_scale"]


def test_untrailered_commit_in_range_withholds_the_permissive_scale(repo):
    seed = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "own.py", f"Session-Id: {_SID}")
    head = _commit(repo, "dispatched.py")

    scale = _review_scale(repo, {"stage_paths": []})

    assert scale["resolved"] is False
    assert scale["partition_mandatory"] is None
    assert scale["attribution"] == {
        "range": f"{seed}..{head}",
        "attributed_commits": 1,
        "unattributed_commits": 1,
    }
    assert "commit_count_scope" in scale["remediation"]


def test_fully_attributed_range_resolves_and_reports_its_census(repo):
    _commit(repo, "own.py", f"Session-Id: {_SID}")

    scale = _review_scale(repo, {"stage_paths": []})

    assert scale["resolved"] is True
    assert scale["partition_mandatory"] is False
    assert scale["attribution"]["unattributed_commits"] == 0
    assert "remediation" not in scale


def test_hand_measured_override_is_not_second_guessed(repo):
    _commit(repo, "own.py", f"Session-Id: {_SID}")
    _commit(repo, "dispatched.py")

    scale = _review_scale(
        repo,
        {
            "stage_paths": [],
            "code_loc": 2,
            "commit_count": 2,
            "surface_count": 1,
            "commit_count_scope": "hand-measured, both commits",
        },
    )

    assert scale["resolved"] is True
    assert "attribution" not in scale


def test_absent_head_at_start_leaves_the_scale_unresolved_with_no_census(repo):
    """No floor, no window: the census has nothing to cover and the scale never reads as resolved."""
    (hub_for_common(repo / ".git") / _SID / "head_at_start").unlink()
    _commit(repo, "own.py", f"Session-Id: {_SID}")
    _commit(repo, "dispatched.py")

    scale = _review_scale(repo, {"stage_paths": []})

    assert scale["resolved"] is False
    assert "floor" in scale["reason"]
    assert "attribution" not in scale
