"""A staged plan row's `writes_under` reaches `manifest.json`, so `dispatch.claim_cli_write` admits what the brief granted."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, cli_write_claim
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_cli_write_claim import AGENT, SELF, _pin_locations
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

PLAN_REL = "docs/plans/p.md"
RUN = "warp-2026-12-13-stage-claim-cccccc-20261213T000000-dddddd"
PREFIX = "state/attempts/attempt-04"
UNDER_FILE = f"{PREFIX}/runtime-final-processes.json"
UNDER_PENDING = f"{PREFIX}/loader.json.pending"
EXACT = "data/out.json"

ROWS = (
    "- id: C1\n  title: tC1\n  change_kind: doc-edit\n  surface: attempt-04\n"
    f"  writes_under: [{PREFIX}/]\n  disposition: open\n"
    "- id: C2\n  title: tC2\n  change_kind: doc-edit\n  surface: data/out.json\n"
    f"  writes: [{EXACT}]\n  disposition: open\n"
)


@pytest.fixture
def staged(tmp_path, monkeypatch):
    _pin_locations(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    root.mkdir()
    git_setup.run(["git", "init", "-q"], cwd=str(root), check=True, **no_console_creationflags())
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    agent_dir = Path(session_core.sessions_dir(str(root))) / ".agents" / AGENT
    agent_dir.mkdir(parents=True)
    (agent_dir / "em-session-id.txt").write_text(SELF + "\n", encoding="utf-8", newline="")
    plan = root / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{ROWS}```\n", encoding="utf-8", newline="\n"
    )
    write_run_scripts(root, RUN)
    ask_stage.stage(root, run_id=RUN, plan_rel=PLAN_REL)
    return root


def _put(root: Path, rel: str) -> None:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x\n", encoding="utf-8", newline="")


def _claim(root: Path, row: str, path: str) -> dict:
    params = {"run_id": RUN, "row_id": row, "path": path, "cli": "make-out", "agent_id": AGENT}
    return cli_write_claim._handler(params, repo_root=root / ".git")


def test_the_staged_manifest_row_carries_the_prefix_the_brief_grants(staged):
    manifest = json.loads((record_dir(staged, RUN) / "manifest.json").read_text(encoding="utf-8"))
    rows = {r["id"]: r for r in manifest["rows"]}
    assert rows["C1"]["writes_under"] == [PREFIX + "/"]
    assert "writes_under" not in rows["C2"]
    briefs = list((staged / "scratch" / "warp" / RUN).rglob("C1*.md")) + list(
        (record_dir(staged, RUN)).rglob("C1*.md")
    )
    assert any(PREFIX in b.read_text(encoding="utf-8") for b in briefs), briefs


def test_a_path_and_a_pending_sibling_under_the_staged_prefix_are_claimed(staged):
    _put(staged, UNDER_FILE)
    _put(staged, UNDER_PENDING)
    out = _claim(staged, "C1", UNDER_FILE)
    assert out["ok"] is True and out["claimed"] == UNDER_FILE
    out = _claim(staged, "C1", UNDER_PENDING)
    assert out["ok"] is True and out["claimed"] == UNDER_PENDING


def test_a_declared_exact_writes_pending_sibling_is_claimed(staged):
    _put(staged, EXACT + ".pending")
    out = _claim(staged, "C2", EXACT + ".pending")
    assert out["ok"] is True and out["claimed"] == EXACT + ".pending"


def test_a_path_outside_the_staged_prefix_is_still_refused(staged):
    _put(staged, "state/attempts/attempt-05/x.json")
    _put(staged, "data/other.json.pending")
    assert _claim(staged, "C1", "state/attempts/attempt-05/x.json")["ok"] is False
    assert _claim(staged, "C2", "data/other.json.pending")["ok"] is False


def test_the_stage_records_which_files_a_declared_folder_held(staged):
    from coordinator_core.ops.dispatch_emit import hand_edit_record

    doc = json.loads((record_dir(staged, RUN) / hand_edit_record.FOLDERS_FILE).read_text(encoding="utf-8"))
    assert doc == {"folders": {PREFIX: []}}
    _put(staged, UNDER_FILE)
    assert hand_edit_record.new_in_folders(staged, RUN) == [UNDER_FILE]
