"""dispatch.ask_stage supersedes the staging session's own untouched draft mints, never another session's.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_ask_stage_supersedes_stale_mints.py -q
"""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops import sizing_intake
from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.session_baton import store

SID = "sid-stage-A"
OTHER = "sid-stage-B"
STAGED_REL = "state/sizings/2026-10-01-xs-fixture.yaml"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    for sid in (SID, OTHER):
        (tmp_path / "hub" / sid).mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    write_run_scripts(tmp_path, "x1run")
    doc = {"intent": "Fix the thing", "exit_criterion": {"statement": "it works"}, "deliverable_id": "dlv-xs-abc123"}
    (tmp_path / STAGED_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    return tmp_path


def _mint(repo, name, sid):
    out = sizing_intake._handler(
        {"name": name, "session_id": sid, "source": "relayed", "relayed_text": f"ask {name}"}, repo_root=repo
    )
    assert out["exit_code"] == 0, out
    return out["sizing_path"]


def _status(repo, rel):
    return yaml.safe_load((repo / rel).read_text(encoding="utf-8"))["status"]


def _stage(repo, **kw):
    return stage(repo, run_id="x1run", sizing_rel=STAGED_REL, writes=["pkg/a.py"], **kw)


def test_staging_supersedes_the_sessions_untouched_draft_and_only_that(repo):
    mine = _mint(repo, "mine", SID)
    theirs = _mint(repo, "theirs", OTHER)
    _stage(repo, session_id=SID)
    doc = yaml.safe_load((repo / mine).read_text(encoding="utf-8"))
    assert doc["status"] == "superseded" and STAGED_REL in doc["superseded_note"]
    assert _status(repo, theirs) == "draft"


def test_a_draft_with_later_activity_is_left_alone(repo):
    routed = _mint(repo, "routed", SID)
    path = repo / routed
    path.write_text(path.read_text(encoding="utf-8").replace("status: draft", "status: routed"), encoding="utf-8")
    planned = _mint(repo, "planned", SID)
    path = repo / planned
    path.write_text(path.read_text(encoding="utf-8") + "plan: docs/plans/x.md\n", encoding="utf-8")
    _stage(repo, session_id=SID)
    assert _status(repo, routed) == "routed"
    assert _status(repo, planned) == "draft"


def test_a_supersede_failure_never_fails_the_stage(repo, monkeypatch, capsys):
    mine = _mint(repo, "mine", SID)

    def boom(*a, **k):
        raise RuntimeError("disk gone")

    monkeypatch.setattr("coordinator_core.ops.sizing_supersede.retire_sizing", boom)
    manifest = _stage(repo, session_id=SID)
    assert [r.id for r in manifest.rows] == ["X1"]
    assert _status(repo, mine) == "draft"
    assert "could not supersede" in capsys.readouterr().err


def test_no_session_id_touches_nothing(repo):
    mine = _mint(repo, "mine", SID)
    _stage(repo)
    assert _status(repo, mine) == "draft"
