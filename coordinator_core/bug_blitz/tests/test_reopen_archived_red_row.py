"""A submission naming a failing test whose old row is archived admits a new row that names the archived one.

Drives `hooks.submit_bug_blitz.evaluate` with the real parse, mint and emit in a temp git repo.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.bug_blitz.archive_index import backfill
from coordinator_core.testing import git_setup
from coordinator_core.bug_blitz.contract import FailingTest, ReapRecord, reap_record_rel
from coordinator_core.bug_blitz.mint import ARCHIVE_DIR, QUEUE_DIR, mint_tf_rows
from coordinator_core.hooks import submit_bug_blitz as mod

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_FIXTURE_PROFILE = (
    Path(__file__).resolve().parents[2] / "ops" / "dispatch_emit" / "tests" / "fixtures" / "queue-profiles" / "fixture.yaml"
)
_NAMED = "pkg/test_a.py::test_one"
_OTHER = "pkg/test_b.py::test_two"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID", "QUEUE_APPEND_OUTPUT_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    root = tmp_path / "repo"
    (root / QUEUE_DIR).mkdir(parents=True)
    (root / "pkg").mkdir()
    for nodeid in (_NAMED, _OTHER):
        file, name = nodeid.split("::")
        (root / file).write_text(f"def {name}():\n    assert False\n", encoding="utf-8")
    _git(root, "init", "-q", "-b", "work/box/2026-10-15")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "pkg")
    _git(root, "commit", "-q", "-m", "seed")
    # The profile's archive must be the one the mint reads, and its schema must resolve here:
    # without a schema admission applies no duplicate rule at all.
    profile = _FIXTURE_PROFILE.read_text(encoding="utf-8")
    for old, new in (
        (f"archive_path: {QUEUE_DIR}/archive", f"archive_path: {ARCHIVE_DIR}"),
        ("schema: coordinator_core/frontmatter/schemas/", "schema: "),
    ):
        assert old in profile
        profile = profile.replace(old, new)
    profiles = tmp_path / "queue-profiles"
    profiles.mkdir()
    (profiles / "bug.yaml").write_text(profile, encoding="utf-8")
    monkeypatch.setattr(mod, "_profile_dir", lambda: str(profiles))
    return root


def _archived_row(root: Path, nodeid: str, *, open_copy: bool) -> tuple[str, list[Path]]:
    """Archive a minted row for `nodeid`; returns its id and the files that must stay byte-identical."""
    file, name = nodeid.split("::")
    row_id = mint_tf_rows(root, "20261001T000000Z", (FailingTest(file=file, name=name),), target_ref="t")[0]
    src = root / QUEUE_DIR / f"{row_id}.yaml"
    text = src.read_text(encoding="utf-8")
    dest = root / ARCHIVE_DIR / "2026-10" / src.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text.replace("status: open", "status: closed\nclosed_by: fix"), encoding="utf-8")
    backfill(root)
    if not open_copy:
        src.unlink()
        return row_id, [dest]
    return row_id, [dest, src]


def _submit(root: Path, targets: str, run_id: str = "20261015T120000Z") -> tuple[dict, dict]:
    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:bug-blitz", "args": {"targets": targets}},
        "session_id": "sess-blitz",
        "cwd": str(root),
    }
    env = mod.evaluate(payload, run_id=run_id)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    script = Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"])
    receipt = json.loads(script.with_name(script.name + ".emitted.json").read_text(encoding="utf-8"))
    decisions = json.loads((script.parent / mod.DECISIONS_FILE).read_text(encoding="utf-8"))
    return receipt, decisions


def _assert_reopened(root: Path, receipt: dict, decisions: dict, old_id: str) -> None:
    assert receipt["admitted_count"] == 1, receipt
    assert not receipt.get("declined"), receipt
    (account,) = decisions["targets"]
    assert account["row_id"] != old_id
    assert old_id in (root / QUEUE_DIR / f"{account['row_id']}.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("open_copy", [False, True], ids=["archived-only", "archived-and-open-copy"])
def test_a_named_test_with_an_archived_row_admits_a_new_row(repo: Path, open_copy: bool) -> None:
    old_id, kept = _archived_row(repo, _NAMED, open_copy=open_copy)
    before = [path.read_bytes() for path in kept]

    receipt, decisions = _submit(repo, f"failing-tests: {_NAMED}")

    _assert_reopened(repo, receipt, decisions, old_id)
    assert [path.read_bytes() for path in kept] == before


def test_an_unindexed_archived_row_is_named_by_the_new_row(repo: Path) -> None:
    old_id, kept = _archived_row(repo, _NAMED, open_copy=False)
    other_id, _ = _archived_row(repo, _OTHER, open_copy=False)
    shutil.rmtree(repo / ".coordinator-local" / "bug-blitz-archive-index-v1")
    before = [path.read_bytes() for path in kept]

    receipt, decisions = _submit(repo, f"failing-tests: {_NAMED}")

    _assert_reopened(repo, receipt, decisions, old_id)
    (account,) = decisions["targets"]
    assert other_id not in (repo / QUEUE_DIR / f"{account['row_id']}.yaml").read_text(encoding="utf-8")
    assert [path.read_bytes() for path in kept] == before


def test_an_unnamed_archived_copy_is_left_out_and_still_declined_when_selected(repo: Path) -> None:
    named_id, _ = _archived_row(repo, _NAMED, open_copy=False)
    copy_id, kept = _archived_row(repo, _OTHER, open_copy=True)
    before = [path.read_bytes() for path in kept]

    receipt, decisions = _submit(repo, f"failing-tests: {_NAMED}")
    _assert_reopened(repo, receipt, decisions, named_id)

    # A reap that found the copy red carries a backlog selection past the reap gate to the duplicate rule.
    reap = repo / reap_record_rel()
    reap.parent.mkdir(parents=True, exist_ok=True)
    reap.write_text(json.dumps(ReapRecord(head_sha="x", ran_at="x", red=(copy_id,)).to_json()), encoding="utf-8")
    backlog, _ = _submit(repo, "backlog", run_id="20261015T130000Z")
    reasons = {entry["id"]: entry["reason"] for entry in backlog["declined"]}
    assert "resurrected duplicate" in reasons[copy_id], backlog
    assert [path.read_bytes() for path in kept] == before
