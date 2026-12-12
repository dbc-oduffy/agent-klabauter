"""``dispatch.claim_cli_write`` refusals and records."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import cli_write_claim
from coordinator_core.session import core as session_core
from coordinator_core.session import touch_record
from coordinator_core.win_portability import no_console_creationflags

SELF = "5e1f0000-0000-4000-8000-0000000000c2"
AGENT = "a1b2c3d4e5f60719"
RUN = "warp-2026-12-02-cli-claim-cccccc-20261202T000000-dddddd"
ROW = "C1"
DECLARED = "data/out.json"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True, **no_console_creationflags())
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    agent_dir = Path(session_core.sessions_dir(str(root))) / ".agents" / AGENT
    agent_dir.mkdir(parents=True)
    (agent_dir / "em-session-id.txt").write_text(SELF + "\n", encoding="utf-8", newline="")
    record = root / "scratch" / "warp" / RUN
    record.mkdir(parents=True)
    (record / "manifest.json").write_text(
        json.dumps({"rows": [{"id": ROW, "writes": [DECLARED]}]}), encoding="utf-8", newline=""
    )
    (root / "data").mkdir()
    (root / DECLARED).write_text('{"a": 1}\n', encoding="utf-8", newline="")
    return root


def _claim(root: Path, **over) -> dict:
    params = {"run_id": RUN, "row_id": ROW, "path": DECLARED, "cli": "make-out", "agent_id": AGENT, **over}
    return cli_write_claim._handler(params, repo_root=root / ".git")


def _sink_events(root: Path) -> list:
    sink = touch_record.sink_path(Path(session_core.sessions_dir(str(root))) / ".agents" / AGENT)
    if not sink.exists():
        return []
    return [touch_record.decode_line(line) for line in touch_record.iter_complete_lines(sink.read_bytes())]


def test_an_undeclared_path_is_refused_naming_the_declared_writes(repo):
    (repo / "data" / "other.json").write_text("{}\n", encoding="utf-8", newline="")
    out = _claim(repo, path="data/other.json")
    assert out["ok"] is False
    assert DECLARED in out["error"]
    assert _sink_events(repo) == []
    assert not (repo / "scratch" / "warp" / RUN / "cli_writes.json").exists()


def test_a_declared_path_absent_on_disk_is_refused(repo):
    (repo / DECLARED).unlink()
    out = _claim(repo)
    assert out["ok"] is False and "absent" in out["error"]
    assert _sink_events(repo) == []


def test_a_row_absent_from_the_manifest_is_refused(repo):
    out = _claim(repo, row_id="C9")
    assert out["ok"] is False and "C9" in out["error"]
    assert _sink_events(repo) == []


def test_an_agent_with_no_recorded_owner_is_refused(repo):
    out = _claim(repo, agent_id="a0000000000000ff")
    assert out["ok"] is False and "owning session" in out["error"]


def test_a_path_that_escapes_the_repo_is_refused(repo):
    out = _claim(repo, path="../outside.json")
    assert out["ok"] is False


def test_the_claim_records_the_bytes_sha_with_one_hashed_event_and_no_spawn(repo, monkeypatch):
    def no_spawn(*a, **k):
        raise AssertionError("claim_cli_write must not spawn")

    monkeypatch.setattr(subprocess, "run", no_spawn)
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    out = _claim(repo)
    want = hashlib.sha256((repo / DECLARED).read_bytes()).hexdigest()
    assert out == {"ok": True, "claimed": DECLARED, "sha256": want, "row_id": ROW, "run_id": RUN}
    events = _sink_events(repo)
    assert [(e.path, e.content_hash, e.kind, e.agent_id, e.session_id) for e in events] == [
        (DECLARED, want, touch_record.KIND_WRITE, AGENT, SELF)
    ]
    held = json.loads((repo / "scratch" / "warp" / RUN / "cli_writes.json").read_text(encoding="utf-8"))
    assert held == [{"row": ROW, "path": DECLARED, "cli": "make-out", "sha256": want}]


def _set_manifest(root: Path, row: dict) -> None:
    (root / "scratch" / "warp" / RUN / "manifest.json").write_text(
        json.dumps({"rows": [{"id": ROW, **row}]}), encoding="utf-8", newline=""
    )


def _put(root: Path, rel: str) -> None:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x\n", encoding="utf-8", newline="")


def test_a_path_under_a_writes_under_prefix_is_claimed(repo):
    _set_manifest(repo, {"writes": [DECLARED], "writes_under": ["store/objects/"]})
    _put(repo, "store/objects/cb/cb4b17")
    out = _claim(repo, path="store/objects/cb/cb4b17")
    assert out["ok"] is True and out["claimed"] == "store/objects/cb/cb4b17"
    assert [e.path for e in _sink_events(repo)] == ["store/objects/cb/cb4b17"]


def test_a_writes_under_only_row_is_claimable_under_its_prefix(repo):
    _set_manifest(repo, {"writes_under": ["store/objects"]})
    _put(repo, "store/objects/ab/f")
    assert _claim(repo, path="store\\objects\\ab\\f")["ok"] is True


def test_a_path_outside_every_prefix_is_refused_naming_writes_and_prefixes(repo):
    _set_manifest(repo, {"writes": [DECLARED], "writes_under": ["store/objects/"]})
    _put(repo, "store/other/f")
    out = _claim(repo, path="store/other/f")
    assert out["ok"] is False
    assert DECLARED in out["error"] and "store/objects" in out["error"]
    assert _sink_events(repo) == []


def test_a_sibling_prefix_is_refused(repo):
    _set_manifest(repo, {"writes_under": ["store/objects/"]})
    _put(repo, "store/objects-old/f")
    assert _claim(repo, path="store/objects-old/f")["ok"] is False


def test_the_prefix_directory_itself_and_a_traversal_are_refused(repo):
    _set_manifest(repo, {"writes_under": ["store/objects/"]})
    _put(repo, "store/secret")
    assert _claim(repo, path="store/objects")["ok"] is False
    assert _claim(repo, path="store/objects/../secret")["ok"] is False


def test_a_root_writes_under_admits_nothing(repo):
    _set_manifest(repo, {"writes_under": [".", ""]})
    assert _claim(repo, path=DECLARED)["ok"] is False


def test_a_repeat_claim_replaces_the_entry_and_appends_a_newer_event(repo):
    _claim(repo)
    (repo / DECLARED).write_text('{"a": 2}\n', encoding="utf-8", newline="")
    out = _claim(repo)
    held = json.loads((repo / "scratch" / "warp" / RUN / "cli_writes.json").read_text(encoding="utf-8"))
    assert [e["sha256"] for e in held] == [out["sha256"]]
    assert [e.content_hash for e in _sink_events(repo)][-1] == out["sha256"]
    assert len(_sink_events(repo)) == 2
