"""A declared path a row's own CLI wrote (over the Write output cap) lands through
``dispatch.terminal_commit`` once the row claims it with ``dispatch.claim_cli_write``."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.git.content_hash import eol_folded_sha256
from coordinator_core.ops.dispatch_emit import cli_write_claim, terminal_commit, write_baseline
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.session import core as session_core
from coordinator_core.session import touch_record
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SELF = "5e1f0000-0000-4000-8000-0000000000c1"
AGENT = "a1b2c3d4e5f60718"
RUN = "warp-2026-12-02-cli-claim-aaaaaa-20261202T000000-bbbbbb"
ROW = "C2"
DECLARED = "data/index.json"
CLI_SCRIPT = (
    "import json, sys; "
    "json.dump({'rows': [{'id': i, 'v': 'x' * 40} for i in range(3000)]}, open(sys.argv[1], 'w'), indent=1)"
)


def _git(args, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "data").mkdir()
    (root / DECLARED).write_text('{"rows": []}\n', encoding="utf-8", newline="")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    hub = Path(session_core.sessions_dir(str(root)))
    (hub / SELF / "dispatched-agents.txt").write_text(
        f"{AGENT}\tt\tcoordinator:executor\t{time.time() - 600}\n", encoding="utf-8", newline=""
    )
    (hub / ".agents" / AGENT).mkdir(parents=True)
    (hub / ".agents" / AGENT / "em-session-id.txt").write_text(SELF + "\n", encoding="utf-8", newline="")
    record = root / "scratch" / "warp" / RUN
    record.mkdir(parents=True)
    (record / "manifest.json").write_text(
        json.dumps({
            "rows": [{"id": ROW, "writes": [DECLARED]}],
            "write_baseline": write_baseline.capture(root, [DECLARED]),
        }), encoding="utf-8", newline=""
    )
    (record / "submission.json").write_text(
        json.dumps({"submitted_at": time.time() - 300}), encoding="utf-8", newline=""
    )
    return root


def _run_cli(repo: Path) -> bytes:
    subprocess.run(
        [sys.executable, "-c", CLI_SCRIPT, str(repo / DECLARED)], check=True, **no_console_creationflags()
    )
    data = (repo / DECLARED).read_bytes()
    assert len(data) > 100_000
    return data


def _land(repo: Path) -> dict:
    request = CommitRequest(chunks=(ChunkCommit(id=ROW, title="t", paths=(DECLARED,)),))
    (repo / "run.mjs").write_text("// emitted\n" + render_marker(request) + "\n", encoding="utf-8", newline="")
    return terminal_commit._handler(
        {
            "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(),
            "session_id": SELF, "run_id": RUN,
        },
        repo_root=repo / ".git",
    )


def _earlier_recorded_write(repo: Path) -> str:
    """The executor's Write of an earlier version: a hashed session event older than the CLI's output."""
    stub = repo / DECLARED
    stub.write_text('{"rows": [1]}\n', encoding="utf-8", newline="")
    digest = touch_record.compute_content_hash(stub)
    hub = Path(session_core.sessions_dir(str(repo)))
    touch_record.append_event(
        touch_record.sink_path(hub / SELF), session_id=SELF, agent_id=None, verb=touch_record.VERB_TOUCH,
        path=DECLARED, content_hash=digest, kind=touch_record.KIND_WRITE, timestamp=time.time() - 100,
    )
    return digest


def _claim(repo: Path) -> dict:
    return cli_write_claim._handler(
        {"run_id": RUN, "row_id": ROW, "path": DECLARED, "cli": f"python -c {CLI_SCRIPT!r}", "agent_id": AGENT},
        repo_root=repo / ".git",
    )


def _head_bytes(repo: Path) -> bytes:
    return subprocess.run(
        ["git", "show", f"HEAD:{DECLARED}"], cwd=str(repo), capture_output=True, check=True,
        **no_console_creationflags(),
    ).stdout


def test_a_cli_write_over_a_recorded_write_is_not_committed_without_the_claim(repo):
    _earlier_recorded_write(repo)
    _run_cli(repo)
    out = _land(repo)
    assert out.get("committed") is not True, out
    assert out.get("refused") == "blob-drift", out
    assert [d["path"] for d in out["blob_drift"]] == [DECLARED], out
    assert _head_bytes(repo) == b'{"rows": []}\n'


def test_a_claimed_cli_write_lands_at_the_recorded_sha(repo):
    _earlier_recorded_write(repo)
    data = _run_cli(repo)
    claim = _claim(repo)
    assert claim["ok"] is True, claim
    assert claim["sha256"] == eol_folded_sha256(data)
    out = _land(repo)
    assert out["committed"] is True, out
    assert eol_folded_sha256(_head_bytes(repo)) == eol_folded_sha256(data)
    recorded = json.loads((repo / "scratch" / "warp" / RUN / "cli_writes.json").read_text(encoding="utf-8"))
    assert [(e["row"], e["path"], e["sha256"]) for e in recorded] == [(ROW, DECLARED, claim["sha256"])]


def test_a_claim_of_a_path_the_row_never_declared_is_refused_and_the_cli_write_stays_uncommitted(repo):
    _earlier_recorded_write(repo)
    _run_cli(repo)
    refused = cli_write_claim._handler(
        {"run_id": RUN, "row_id": ROW, "path": "data/other.json", "cli": "x", "agent_id": AGENT},
        repo_root=repo / ".git",
    )
    assert refused["ok"] is False and DECLARED in refused["error"]
    assert _land(repo).get("committed") is not True
