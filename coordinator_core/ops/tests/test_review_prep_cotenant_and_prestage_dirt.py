"""review.prep's whole-diff freeze keeps only the run's own hunks beside a live co-tenant run and pre-stage dirt."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.tests.conftest import stub_own_write_claims
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-shared"
RUN_A = "ask-20261202T154004-36dbf7"
RUN_B = "ask-20261202T153118-6d19bf"
PLAN = "docs/plans/p.md"
BATCH = "photo_clean/batch.py"
CROP = "photo_clean/crop.py"
DEDUPE = "photo_clean/dedupe.py"
B_DECLARED = [DEDUPE, "photo_clean/", "tests/photo_folder/"]
FOLDER = "photo_clean/photo_folder.py"
TEST_A = "tests/photo_folder/test_a.py"
TEST_B = "tests/photo_folder/test_b.py"
LINES = 200
PRE_LINE = "x_10 = 'PRE-STAGE'"
OWN_LINE = "x_150 = 'OWN'"
CROP_PRE_LINE = "x_20 = 'CROP-PRE-STAGE'"
B_LINE = "x_100 = 'COTENANT'"
FOREIGN = (FOLDER, TEST_A, TEST_B)


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _body(**edits: str) -> str:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    for key, text in edits.items():
        rows[int(key.split("_")[1]) - 1] = text
    return "\n".join(rows) + "\n"


def _touch(repo: Path, *paths: str) -> None:
    from coordinator_core.session import core, touch_record

    sink = touch_record.sink_path(Path(core.sessions_dir(str(repo))) / SESSION)
    for rel in paths:
        touch_record.append_event(
            sink, session_id=SESSION, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel, kind=touch_record.KIND_WRITE
        )


def _write_later(repo: Path, rel: str, text: str) -> None:
    (repo / rel).write_bytes(text.encode("utf-8"))
    later = time.time() + 5
    os.utime(repo / rel, (later, later))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    files = {rel: _body() for rel in (BATCH, CROP, FOLDER, TEST_A, TEST_B)} | {
        PLAN: "---\nplan_id: pln-test-1\n---\n\n# p\n"
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(text.encode("utf-8"))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    (tmp_path / BATCH).write_bytes(_body(x_10=PRE_LINE).encode("utf-8"))
    (tmp_path / CROP).write_bytes(_body(x_20=CROP_PRE_LINE).encode("utf-8"))
    rec_a = record_dir(tmp_path, RUN_A)
    rec_a.mkdir(parents=True, exist_ok=True)
    declared = [BATCH, CROP]
    (rec_a / "manifest.json").write_text(
        json.dumps({"review_declared_paths": declared, "rows": [{"writes": declared}]}), encoding="utf-8"
    )
    snap.write_snapshot(tmp_path, rec_a)
    rec_b = record_dir(tmp_path, RUN_B)
    rec_b.mkdir(parents=True, exist_ok=True)
    (rec_b / "manifest.json").write_text(
        json.dumps({"review_declared_paths": B_DECLARED, "rows": [{"writes": B_DECLARED}]}), encoding="utf-8"
    )
    stub_own_write_claims(monkeypatch, SESSION)
    monkeypatch.setattr(wrd, "live_run_write_claims", lambda *a, **kw: {})
    records = [
        {"run_id": RUN_A, "session_id": SESSION, "minted_at": 0.0},
        {"run_id": RUN_B, "session_id": SESSION, "minted_at": 1.0},
    ]
    monkeypatch.setattr(run_token, "held_records", lambda root: records)
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: rid == RUN_B)
    monkeypatch.setattr(wrd, "_live_peer_run", lambda *a, **kw: True)
    return tmp_path


def _prep(repo: Path) -> dict:
    return rp._handler(
        {"run_id": RUN_A, "base": _git(repo, "rev-parse", "HEAD").strip(), "worktree": True, "plan_path": PLAN,
         "session_id": SESSION},
        repo,
    )


def _own_and_cotenant_edits(repo: Path) -> None:
    _write_later(repo, BATCH, _body(x_10=PRE_LINE, x_150=OWN_LINE))
    _write_later(repo, FOLDER, _body(x_100=B_LINE))
    _write_later(repo, TEST_A, _body(x_100=B_LINE))
    _write_later(repo, TEST_B, _body(x_100=B_LINE))
    _touch(repo, BATCH, *FOREIGN)


def test_whole_diff_keeps_own_hunk_and_drops_cotenant_files_and_prestage_hunk(repo: Path) -> None:
    _own_and_cotenant_edits(repo)

    reply = _prep(repo)

    assert reply["error"] is None, reply
    text = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    assert f"+{OWN_LINE}" in text
    leaked = [p for p in FOREIGN if p in text]
    assert not leaked, f"co-tenant files leaked into the whole diff: {leaked}"
    assert f"+{PRE_LINE}" not in text, "pre-stage hunk leaked into the whole diff"


def test_declared_path_with_only_prestage_dirt_is_excluded_no_delta(repo: Path) -> None:
    _own_and_cotenant_edits(repo)

    reply = _prep(repo)

    assert reply["error"] is None, reply
    text = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    assert f"+{CROP_PRE_LINE}" not in text, f"pre-stage-only {CROP} leaked into the whole diff"
    assert CROP not in reply["reviewed_sha256"]


def test_undeclared_write_no_live_run_names_is_still_adopted(repo: Path) -> None:
    own = "scripts/helper.py"
    (repo / "scripts").mkdir()
    (repo / own).write_bytes(_body().encode("utf-8"))
    _git(repo, "add", own)
    _git(repo, "commit", "-q", "-m", "helper")
    rec_a = record_dir(repo, RUN_A)
    snap.write_snapshot(repo, rec_a)
    _own_and_cotenant_edits(repo)
    _write_later(repo, own, _body(x_5=OWN_LINE))
    _touch(repo, own)

    adopted = rp.undeclared_edits_for_run(repo, RUN_A, [BATCH, CROP], SESSION)

    assert own in adopted
    assert not set(FOREIGN) & set(adopted)
