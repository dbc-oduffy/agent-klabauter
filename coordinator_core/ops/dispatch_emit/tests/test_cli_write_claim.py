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
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

SELF = "5e1f0000-0000-4000-8000-0000000000c2"
AGENT = "a1b2c3d4e5f60719"
RUN = "warp-2026-12-02-cli-claim-cccccc-20261202T000000-dddddd"
ROW = "C1"
DECLARED = "data/out.json"


def _pin_locations(tmp_path: Path, monkeypatch) -> Path:
    """Pin every location the hub, fire-registry and attribution readers resolve to ``tmp_path``."""
    from coordinator_core.ops.workflow_fire import session_runs

    for var in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CEILING_DIRECTORIES", "COORDINATOR_SVC_ROOT"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "settings"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    from coordinator_core.git import repo_root as git_repo_root

    git_repo_root.clear_memo()
    session_core.reset_sessions_dir_cache()
    session_runs._FIRE_INDEX.clear()
    return home


@pytest.fixture
def repo(tmp_path, monkeypatch):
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
    assert held == [{"row": ROW, "path": DECLARED, "cli": "make-out", "sha256": want, "session": SELF, "agent": AGENT}]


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


def test_a_pending_sibling_of_a_declared_write_is_claimed(repo):
    _put(repo, DECLARED + ".pending")
    out = _claim(repo, path=DECLARED + ".pending")
    assert out["ok"] is True and out["claimed"] == DECLARED + ".pending"


def test_a_pending_sibling_of_an_undeclared_path_is_refused_with_the_reissue_path(repo):
    _put(repo, "data/other.json.pending")
    out = _claim(repo, path="data/other.json.pending")
    assert out["ok"] is False
    assert "declared writes_under" in out["error"] and "re-fire" in out["error"]
    assert _sink_events(repo) == []


def test_a_refusal_for_a_row_that_carries_prefixes_omits_the_reissue_hint(repo):
    _set_manifest(repo, {"writes_under": ["store/objects/"]})
    _put(repo, "store/other/f")
    out = _claim(repo, path="store/other/f")
    assert out["ok"] is False
    assert "declared writes_under" in out["error"] and "store/objects" in out["error"]
    assert "re-fire" not in out["error"]


def test_the_prefix_directory_itself_and_a_traversal_are_refused(repo):
    _set_manifest(repo, {"writes_under": ["store/objects/"]})
    _put(repo, "store/secret")
    assert _claim(repo, path="store/objects")["ok"] is False
    assert _claim(repo, path="store/objects/../secret")["ok"] is False


def test_a_root_writes_under_admits_nothing(repo):
    _set_manifest(repo, {"writes_under": [".", ""]})
    assert _claim(repo, path=DECLARED)["ok"] is False


THREAD = "01a26b32-be99-77a3-9265-e9b946e7a154"
FIRE_OWNER = "7a7a0000-0000-4000-8000-0000000000aa"


@pytest.fixture
def placed(repo):
    """A live fire of RUN owned by FIRE_OWNER and an attribution record naming THREAD as row ROW's worker."""
    from coordinator_core.codex_runner import worker_attribution

    registry = Path(session_core.sessions_dir(str(repo))) / "workflow-fires"
    registry.mkdir(parents=True)
    (registry / "fire1.json").write_text(
        json.dumps({"fire_id": "fire1", "run_id": RUN, "state": "running", "caller_session_id": FIRE_OWNER}),
        encoding="utf-8",
    )
    worker_attribution.write_attribution(THREAD, RUN, ROW, FIRE_OWNER)
    return worker_attribution


def _thread_events(root: Path) -> list:
    sink = touch_record.sink_path(Path(session_core.sessions_dir(str(root))) / ".agents" / THREAD)
    if not sink.exists():
        return []
    return [touch_record.decode_line(line) for line in touch_record.iter_complete_lines(sink.read_bytes())]


def test_an_engine_placed_worker_without_a_back_pointer_claims_under_its_fires_owner(repo, placed):
    out = _claim(repo, agent_id=THREAD)
    assert out["ok"] is True and out["claimed"] == DECLARED
    assert [(e.path, e.agent_id, e.session_id) for e in _thread_events(repo)] == [(DECLARED, THREAD, FIRE_OWNER)]


def test_a_placed_worker_still_cannot_claim_an_undeclared_path(repo, placed):
    (repo / "data" / "other.json").write_text("{}\n", encoding="utf-8", newline="")
    out = _claim(repo, agent_id=THREAD, path="data/other.json")
    assert out["ok"] is False and DECLARED in out["error"]
    assert _thread_events(repo) == []


def test_a_thread_no_attribution_record_names_is_refused(repo, placed):
    out = _claim(repo, agent_id="01a26b32-be99-77a3-9265-e9b946e7a999")
    assert out["ok"] is False and "no recorded owning session" in out["error"]


def test_a_thread_attributed_to_another_row_is_refused(repo, placed):
    placed.write_attribution(THREAD, RUN, "C2", FIRE_OWNER)
    placed.write_attribution("01a26b32-be99-77a3-9265-e9b946e7a888", RUN, ROW, FIRE_OWNER)
    out = _claim(repo, agent_id=THREAD)
    assert out["ok"] is False and "no recorded owning session" in out["error"]


def test_a_named_thread_with_no_fire_record_for_the_run_is_refused(repo, placed):
    (Path(session_core.sessions_dir(str(repo))) / "workflow-fires" / "fire1.json").unlink()
    out = _claim(repo, agent_id=THREAD)
    assert out["ok"] is False and "no recorded owning session" in out["error"]
    assert _thread_events(repo) == []


def test_a_named_thread_whose_run_has_two_fire_records_is_refused(repo, placed):
    (Path(session_core.sessions_dir(str(repo))) / "workflow-fires" / "fire2.json").write_text(
        json.dumps({"fire_id": "fire2", "run_id": RUN, "state": "running", "caller_session_id": SELF}),
        encoding="utf-8",
    )
    assert _claim(repo, agent_id=THREAD)["ok"] is False


def test_a_codex_worker_launched_with_no_fire_record_claims_its_exact_write_under_the_launch_owner(repo, tmp_path):
    import types

    from coordinator_core.codex_runner import worker_attribution, workflow

    assert _claim(repo, agent_id=THREAD)["ok"] is False
    env = {worker_attribution.RUN_ENV: RUN, worker_attribution.ROW_ENV: ROW}
    workflow._record_worker_attribution(
        env, types.SimpleNamespace(pid=1), SELF, tmp_path / "artifact", thread_id=THREAD, repo_root=repo
    )
    out = _claim(repo, agent_id=THREAD)
    assert out["ok"] is True and out["claimed"] == DECLARED
    assert [(e.path, e.agent_id, e.session_id) for e in _thread_events(repo)] == [(DECLARED, THREAD, SELF)]
    (repo / "data" / "other.json").write_text("{}\n", encoding="utf-8", newline="")
    assert _claim(repo, agent_id=THREAD, path="data/other.json")["ok"] is False


def test_a_repeat_claim_replaces_the_entry_and_appends_a_newer_event(repo):
    _claim(repo)
    (repo / DECLARED).write_text('{"a": 2}\n', encoding="utf-8", newline="")
    out = _claim(repo)
    held = json.loads((repo / "scratch" / "warp" / RUN / "cli_writes.json").read_text(encoding="utf-8"))
    assert [e["sha256"] for e in held] == [out["sha256"]]
    assert [e.content_hash for e in _sink_events(repo)][-1] == out["sha256"]
    assert len(_sink_events(repo)) == 2


def _engine_worker(repo, *, row="C1", request="16", thread=THREAD, stdout_thread=THREAD, fire="fire1", extra_fire=False):
    """A worker as the engine records it: attribution keyed by request id with no thread, stdout and journal in its fire dir."""
    from coordinator_core.codex_runner import worker_attribution

    hub = Path(session_core.sessions_dir(str(repo)))
    registry = hub / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    for name in (fire, "fire0") if extra_fire else (fire,):
        (registry / f"{name}.json").write_text(
            json.dumps({"fire_id": name, "run_id": RUN, "state": "running", "caller_session_id": FIRE_OWNER}),
            encoding="utf-8",
        )
    fire_dir = hub / "workflow-fires" / "headless" / fire
    worker_dir = fire_dir / "agents" / request
    worker_dir.mkdir(parents=True)
    (worker_dir / "stdout.jsonl").write_text(
        json.dumps({"type": "thread.started", "thread_id": stdout_thread}) + "\n", encoding="utf-8")
    (fire_dir / "journal.jsonl").write_text(
        json.dumps({"type": "agent", "id": request, "options": {"label": f"work:{row}"}}) + "\n", encoding="utf-8")
    worker_attribution.write_attribution(None, RUN, request, FIRE_OWNER, run_dir=worker_dir)


def test_a_worker_recorded_by_request_id_claims_its_own_row(repo):
    _engine_worker(repo, extra_fire=True)
    out = _claim(repo, agent_id=THREAD)
    assert out["ok"] is True and out["claimed"] == DECLARED
    assert [(e.agent_id, e.session_id) for e in _thread_events(repo)] == [(THREAD, FIRE_OWNER)]


def test_a_worker_recorded_by_request_id_for_another_row_is_refused(repo):
    _engine_worker(repo, row="C2")
    out = _claim(repo, agent_id=THREAD)
    assert out["ok"] is False and "no recorded owning session" in out["error"]
    assert _thread_events(repo) == []


def test_a_caller_whose_thread_is_not_the_workers_stdout_thread_is_refused(repo):
    _engine_worker(repo, stdout_thread="01a26b32-be99-77a3-9265-e9b946e7a999")
    out = _claim(repo, agent_id=THREAD)
    assert out["ok"] is False and "no recorded owning session" in out["error"]
    assert _thread_events(repo) == []


def _external(root: Path, tmp_path: Path, chunk: str = ROW) -> Path:
    """A received external directory holding ``controls.json``."""
    out = tmp_path / "scratch-root" / "c1"
    out.mkdir(parents=True)
    (out / "controls.json").write_bytes(b'{"a": 1}\r\n')
    entry = {"chunk": chunk, "path": out.as_posix(), "reason": "r", "scope": "external", "receipt": "ext-0123456789abcdef"}
    (root / "scratch" / "warp" / RUN / "widen_row.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8", newline="")
    return out


def test_a_file_under_the_rows_external_receipt_is_claimed_without_a_commit_event(repo, tmp_path):
    target = _external(repo, tmp_path) / "controls.json"
    out = _claim(repo, path=str(target))
    want = hashlib.sha256(target.read_bytes()).hexdigest()
    assert out["ok"] is True and (out["sha256"], out["receipt"]) == (want, "ext-0123456789abcdef"), out
    assert _sink_events(repo) == []
    held = json.loads((repo / "scratch" / "warp" / RUN / "cli_writes.json").read_text(encoding="utf-8"))
    assert held == [{"row": ROW, "path": target.as_posix(), "cli": "make-out", "sha256": want,
                     "scope": "external", "receipt": "ext-0123456789abcdef", "size": 10}]


def test_an_external_path_no_receipt_of_this_row_covers_is_refused(repo, tmp_path):
    target = _external(repo, tmp_path, chunk="C9") / "controls.json"
    assert _claim(repo, path=str(target))["ok"] is False
    sibling = _set_receipt_to_row(repo)
    (sibling.parent / "c1-other").mkdir()
    (sibling.parent / "c1-other" / "x.json").write_text("{}", encoding="utf-8")
    assert _claim(repo, path=str(sibling.parent / "c1-other" / "x.json"))["ok"] is False
    assert _claim(repo, path=f"{sibling.as_posix()}/../c1-other/x.json")["ok"] is False
    assert not (repo / "scratch" / "warp" / RUN / "cli_writes.json").exists()


def _set_receipt_to_row(root: Path) -> Path:
    record = root / "scratch" / "warp" / RUN / "widen_row.jsonl"
    entry = {**json.loads(record.read_text(encoding="utf-8")), "chunk": ROW}
    record.write_text(json.dumps(entry) + "\n", encoding="utf-8", newline="")
    return Path(entry["path"])


def test_an_external_claim_still_needs_an_owned_agent_and_a_file_on_disk(repo, tmp_path):
    out_dir = _external(repo, tmp_path)
    assert "owning session" in _claim(repo, path=str(out_dir / "controls.json"), agent_id="a0000000000000ff")["error"]
    assert "absent" in _claim(repo, path=str(out_dir / "missing.json"))["error"]
