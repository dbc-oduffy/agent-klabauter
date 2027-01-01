"""review.prep freezes a witnessed add_writes path's worktree bytes, not its pre-stage-stripped HEAD view."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.run_add_writes import ADD_WRITES_FILE
from coordinator_core.ops.tests.conftest import stub_own_write_claims
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-adopted"
RUN = "ask-20261214T100000-aaaaaa"
PLAN = "docs/plans/p.md"
DECLARED = "pkg/declared.py"
ADOPTED = "pkg/adopted.py"
OTHER = "pkg/other_dirty.py"
LINES = 200
PRE_LINE = "x_10 = 'PRE-STAGE'"
OWN_LINE = "x_150 = 'OWN'"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _body(**edits: str) -> str:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    for key, text in edits.items():
        rows[int(key.split("_")[1]) - 1] = text
    return "\n".join(rows) + "\n"


def _add_writes(rec: Path, path: str, witness) -> None:
    line = {"chunk": "C1", "path": path, "reason": "adopt", "at": "2026-12-14T00:00:00Z"}
    if witness is not None:
        line["witness"] = witness
    (rec / ADD_WRITES_FILE).write_text(json.dumps(line) + "\n", encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    files = {rel: _body() for rel in (DECLARED, ADOPTED, OTHER)} | {PLAN: "---\nplan_id: pln-test-1\n---\n\n# p\n"}
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    (tmp_path / ADOPTED).write_text(_body(x_10=PRE_LINE), encoding="utf-8")
    (tmp_path / OTHER).write_text(_body(x_10=PRE_LINE), encoding="utf-8")
    rec = record_dir(tmp_path, RUN)
    rec.mkdir(parents=True, exist_ok=True)
    declared = [DECLARED, ADOPTED, OTHER]
    (rec / "manifest.json").write_text(
        json.dumps({"review_declared_paths": declared, "rows": [{"writes": declared}]}), encoding="utf-8"
    )
    snap.write_snapshot(tmp_path, rec)
    stub_own_write_claims(monkeypatch, SESSION)
    monkeypatch.setattr(wrd, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "held_records", lambda root: [{"run_id": RUN, "session_id": SESSION, "minted_at": 0.0}])
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: False)
    return tmp_path


def test_pre_stage_views_skips_witnessed_add_writes_path(repo: Path) -> None:
    (repo / ADOPTED).write_text(_body(x_10=PRE_LINE), encoding="utf-8")
    _add_writes(record_dir(repo, RUN), ADOPTED, "witness-sha")

    views = rp._pre_stage_views(repo, RUN, [ADOPTED, OTHER])

    assert ADOPTED not in views, "adopted path was stripped back to its HEAD view"
    assert OTHER in views, "a non-adopted pre-stage-dirty path must keep its pre-stage view"


@pytest.mark.parametrize("witness", [None, "", "   "])
def test_unwitnessed_add_writes_line_keeps_the_strip(repo: Path, witness) -> None:
    _add_writes(record_dir(repo, RUN), ADOPTED, witness)

    views = rp._pre_stage_views(repo, RUN, [ADOPTED, OTHER])

    assert ADOPTED in views
    assert OTHER in views


def test_add_writes_path_spelling_is_normalised(repo: Path) -> None:
    _add_writes(record_dir(repo, RUN), "./" + ADOPTED, "witness-sha")

    views = rp._pre_stage_views(repo, RUN, [ADOPTED, OTHER])

    assert ADOPTED not in views
    assert OTHER in views


def _prep(repo: Path) -> dict:
    return rp._handler(
        {"run_id": RUN, "base": _git(repo, "rev-parse", "HEAD").strip(), "worktree": True, "plan_path": PLAN,
         "session_id": SESSION},
        repo,
    )


def test_review_prep_freezes_adopted_path_worktree_bytes(repo: Path) -> None:
    (repo / ADOPTED).write_text(_body(x_10=PRE_LINE), encoding="utf-8")
    (repo / DECLARED).write_text(_body(x_150=OWN_LINE), encoding="utf-8")
    _add_writes(record_dir(repo, RUN), ADOPTED, "witness-sha")

    reply = _prep(repo)

    assert reply["error"] is None, reply
    text = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    assert f"+{PRE_LINE}" in text and ADOPTED in text, "adopted in-tree edit missing from the frozen review"
    assert not [s for s in reply.get("shared_hunks", []) if s["path"] == ADOPTED]


def test_review_prep_still_strips_non_adopted_prestage_dirt(repo: Path) -> None:
    (repo / DECLARED).write_text(_body(x_150=OWN_LINE), encoding="utf-8")
    _add_writes(record_dir(repo, RUN), ADOPTED, "witness-sha")

    reply = _prep(repo)

    assert reply["error"] is None, reply
    text = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    assert OTHER not in text, "non-adopted pre-stage dirt leaked into the frozen review"
