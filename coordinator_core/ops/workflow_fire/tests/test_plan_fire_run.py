"""plan_fire_run: a headless fire of a plan-only script holds a live run record while it runs."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER
from coordinator_core.ops.workflow_fire import fire, headless, plan_fire_run

SESSION = "sess-plan-fire"
SCRIPT_REL = "scratch/warp/resume.workflow.mjs"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.install.engine_root_for_install import InstallEngineRoot
    from coordinator_core.ops.workflow_fire import authority

    (tmp_path / ".git").mkdir()
    monkeypatch.delenv("COORDINATOR_DOOR_ENGINE_ROOT", raising=False)
    monkeypatch.setattr("coordinator_core.install.engine_root_for_install.resolve_engine_root_for_install",
                        lambda: InstallEngineRoot("published", tmp_path, None))
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("verified-test-em", "em", {}))
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *a: str(tmp_path))
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: tmp_path / "fires")
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(fire, "_publish_lag_message", lambda *a: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(fire, "build_fire_env", lambda: {})
    monkeypatch.setattr(fire, "write_fire_intake", lambda *a, **k: None)
    monkeypatch.setattr(fire.time, "sleep", lambda *a: None)
    monkeypatch.setattr(headless.backend_preflight, "preflight", lambda _b: {"status": "ok"})

    class Child:
        pid = 424242

        def __init__(self, *args, **kwargs) -> None:
            pass

        def poll(self) -> None:
            return None

    monkeypatch.setattr(headless.subprocess, "Popen", Child)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: Child())
    return tmp_path


def _script(repo: Path, rel: str = SCRIPT_REL, *, receipt: dict | None = None, text: str = "export const meta={};") -> Path:
    script = repo / rel
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(text, encoding="utf-8")
    if receipt is not None:
        script.with_name(script.name + ".emitted.json").write_text(json.dumps(receipt), encoding="utf-8")
    return script


PLAN_RECEIPT = {"plan_relpath": "docs/plans/p.md", "landing_markers": []}


def _live(repo: Path) -> list[dict]:
    return list(run_token.live_records(repo))


def _exit(repo: Path, fire_id: str) -> None:
    path = fire._record_path(repo / "fires", fire_id)
    record = fire._read_record(path)
    record.update(state="exited", exit_code=0)
    headless._save_record(path, record)


def test_bind_mints_a_record_for_a_plan_only_receipt(repo: Path) -> None:
    script = _script(repo, receipt=PLAN_RECEIPT)
    bound = plan_fire_run.bind(repo, script, SESSION)
    assert set(bound) == {"plan_run_id", "plan_run_minted_at"}
    assert bound["plan_run_id"].startswith("resume-")
    rows = _live(repo)
    assert [(r["run_id"], r["session_id"], r["script_path"]) for r in rows] == [(bound["plan_run_id"], SESSION, SCRIPT_REL)]
    assert rows[0]["minted_at"] == bound["plan_run_minted_at"]


def test_equal_script_names_in_two_directories_get_distinct_ids(repo: Path) -> None:
    a = plan_fire_run.bind(repo, _script(repo, "a/x.workflow.mjs", receipt=PLAN_RECEIPT), SESSION)
    b = plan_fire_run.bind(repo, _script(repo, "b/x.workflow.mjs", receipt=PLAN_RECEIPT), SESSION)
    assert a["plan_run_id"] != b["plan_run_id"]


@pytest.mark.parametrize("receipt", [
    None,
    {"landing_markers": []},
    {"plan_relpath": "docs/plans/p.md", "landing_markers": [ASK_MANIFEST_MARKER + " {}"]},
])
def test_no_bind_for_a_script_that_is_not_plan_only(repo: Path, receipt) -> None:
    script = _script(repo, receipt=receipt)
    assert plan_fire_run.bind(repo, script, SESSION) == {}
    assert _live(repo) == []


def test_no_bind_without_a_session(repo: Path) -> None:
    script = _script(repo, receipt=PLAN_RECEIPT)
    assert plan_fire_run.bind(repo, script, None) == {}
    assert _live(repo) == []


def test_a_mint_that_raises_is_reported_not_raised(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise ValueError("no git dir")

    monkeypatch.setattr(run_token, "mint", boom)
    bound = plan_fire_run.bind(repo, _script(repo, receipt=PLAN_RECEIPT), SESSION)
    assert bound == {"plan_run_error": "ValueError: no git dir"}


def test_release_drops_the_record_only_once_the_fire_exited(repo: Path) -> None:
    bound = plan_fire_run.bind(repo, _script(repo, receipt=PLAN_RECEIPT), SESSION)
    fire_record = {**bound, "repo_root": str(repo), "state": "running"}
    plan_fire_run.release(fire_record)
    assert len(_live(repo)) == 1
    fire_record["state"] = "exited"
    plan_fire_run.release(fire_record)
    assert _live(repo) == []
    plan_fire_run.release(fire_record)


def test_an_old_fires_exit_leaves_a_refires_token(repo: Path) -> None:
    script = _script(repo, receipt=PLAN_RECEIPT)
    old = plan_fire_run.bind(repo, script, SESSION)
    time.sleep(0.01)
    new = plan_fire_run.bind(repo, script, SESSION)
    assert new["plan_run_id"] == old["plan_run_id"] and new["plan_run_minted_at"] != old["plan_run_minted_at"]
    plan_fire_run.release({**old, "repo_root": str(repo), "state": "exited"})
    assert [r["minted_at"] for r in _live(repo)] == [new["plan_run_minted_at"]]


def test_headless_start_holds_a_record_until_the_fire_exits(repo: Path) -> None:
    script = _script(repo, receipt=PLAN_RECEIPT)
    started = headless.start(str(script), caller_session_id=SESSION)
    assert started["plan_run_id"] and started.get("run_id") is None
    rows = _live(repo)
    assert [(r["run_id"], r["session_id"]) for r in rows] == [(started["plan_run_id"], SESSION)]
    _exit(repo, started["fire_id"])
    assert _live(repo) == []


def test_headless_start_of_an_unreceipted_script_mints_nothing(repo: Path) -> None:
    started = headless.start(str(_script(repo)), caller_session_id=SESSION)
    assert "plan_run_id" not in started
    assert _live(repo) == []


def test_a_second_script_of_the_plan_fired_after_the_first_exits_leaves_one_record(repo: Path) -> None:
    first = headless.start(str(_script(repo, "scratch/a.workflow.mjs", receipt=PLAN_RECEIPT)), caller_session_id=SESSION)
    _exit(repo, first["fire_id"])
    second = headless.start(str(_script(repo, "scratch/b.workflow.mjs", receipt=PLAN_RECEIPT)), caller_session_id=SESSION)
    assert [r["run_id"] for r in _live(repo)] == [second["plan_run_id"]]


def test_fire_workflow_binds_the_session_id_it_passes_the_child(repo: Path) -> None:
    script = _script(repo, receipt=PLAN_RECEIPT)
    record = fire.fire_workflow(str(script), cwd=str(repo))
    argv = record["command"]
    session = argv[argv.index("--session-id") + 1]
    assert [(r["run_id"], r["session_id"]) for r in _live(repo)] == [(record["plan_run_id"], session)]
    assert record.get("run_id") is None
    _exit(repo, record["fire_id"])
    assert _live(repo) == []


def test_fire_workflow_keeps_a_session_id_the_caller_gave(repo: Path) -> None:
    script = _script(repo, receipt=PLAN_RECEIPT)
    record = fire.fire_workflow(str(script), cwd=str(repo), session_id="given-session")
    assert _live(repo)[0]["session_id"] == "given-session"
    assert record["command"][record["command"].index("--session-id") + 1] == "given-session"


def test_fire_workflow_of_an_unreceipted_script_passes_no_session_id(repo: Path) -> None:
    record = fire.fire_workflow(str(_script(repo)), cwd=str(repo))
    assert "--session-id" not in record["command"]
    assert _live(repo) == []


def test_a_failed_launch_releases_the_record(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*a, **k):
        raise OSError("no such binary")

    monkeypatch.setattr(fire.subprocess, "Popen", fail)
    script = _script(repo, receipt=PLAN_RECEIPT)
    with pytest.raises(fire.ChildSpawnFailedError):
        fire.fire_workflow(str(script), cwd=str(repo))
    assert _live(repo) == []
