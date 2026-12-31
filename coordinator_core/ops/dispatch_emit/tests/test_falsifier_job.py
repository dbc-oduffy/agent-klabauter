"""`falsifier_job`: declared paths, blob binding, staleness, one job per directory and the job itself."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import falsifier_job as fj
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.spawns_process

OK = "`python3 -c 'print(\"ran\")'`"
BAD = "`python3 -c 'raise SystemExit(3)'`"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root: Path, rel: str, data: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "true")
    _put(root, "a.txt", "one\n")
    _put(root, "pkg/b.txt", "two\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


@pytest.fixture
def inline(monkeypatch):
    """Replace the launch with a direct call to `main`; records every launch."""
    launches: list = []

    def launch(root, job_dir, token):
        launches.append(token)
        fj.main([str(job_dir), "--root", str(root), "--token", token])
        return True

    monkeypatch.setattr(fj, "_launch", launch)
    return launches


@pytest.fixture
def held(monkeypatch):
    """Launch nothing: jobs stay `running`, as a launched child that has not reported."""
    launches: list = []
    monkeypatch.setattr(fj, "_launch", lambda root, job_dir, token: launches.append(token) or True)
    return launches


def _start(root: Path, how: str = OK, paths=("a.txt",), then=None, job: str = "job") -> dict:
    return fj.start(root, root.parent / job, how, "criterion", list(paths), 60.0, then)


def test_result_records_commit_blobs_exit_and_output(repo, inline):
    job = _start(repo, paths=["a.txt", "gone.txt"])
    assert (job["state"], job["ran"], job["exit_code"], job["output"]) == ("done", True, 0, "ran\n")
    assert job["commit"] == _git(repo, "rev-parse", "HEAD")
    assert job["blobs"] == {"a.txt": _git(repo, "rev-parse", "HEAD:a.txt"), "gone.txt": None}
    assert job["elapsed_secs"] >= 0 and job["started_at"]
    assert fj.stale_reason(repo, job, OK, ["a.txt", "gone.txt"]) is None


def test_failing_command_is_stored_with_its_exit_code(repo, inline):
    assert _start(repo, BAD)["exit_code"] == 3


@pytest.mark.parametrize("change", ["changed", "added", "deleted"])
def test_a_declared_path_that_moves_makes_the_result_stale(repo, inline, change):
    paths = ["a.txt", "new.txt"]
    job = _start(repo, paths=paths)
    target = "new.txt" if change == "added" else "a.txt"
    if change == "deleted":
        (repo / target).unlink()
    else:
        _put(repo, target, "other\n")
    assert target in fj.stale_reason(repo, job, OK, paths)


def test_command_path_set_and_missing_binding_are_stale(repo, inline):
    job = _start(repo)
    assert "command" in fj.stale_reason(repo, job, BAD, ["a.txt"])
    assert "pkg/b.txt" in fj.stale_reason(repo, job, OK, ["a.txt", "pkg/b.txt"])
    for missing in ("commit", "blobs"):
        assert fj.stale_reason(repo, {k: v for k, v in job.items() if k != missing}, OK, ["a.txt"])
    assert fj.stale_reason(repo, None, OK, ["a.txt"])


def test_head_moving_alone_is_stale_only_without_declared_paths(repo, inline):
    bound = _start(repo, job="bound")
    bare = _start(repo, paths=[], job="bare")
    assert fj.stale_reason(repo, bare, OK, []) is None
    _git(repo, "commit", "-qm", "elsewhere", "--allow-empty")
    assert fj.stale_reason(repo, bound, OK, ["a.txt"]) is None
    assert "HEAD" in fj.stale_reason(repo, bare, OK, [])


def test_crlf_working_file_keeps_the_committed_id(repo, inline):
    job = _start(repo)
    _put(repo, "a.txt", "one\r\n")
    assert fj.binding(repo, ["a.txt"])["blobs"]["a.txt"] == _git(repo, "rev-parse", "HEAD:a.txt")
    assert fj.stale_reason(repo, job, OK, ["a.txt"]) is None


def test_uncomputable_blob_id_is_indeterminate_never_a_match(repo, inline, monkeypatch):
    job = _start(repo)
    monkeypatch.setattr(fj.kept_work, "checkin_form", lambda *a: None)
    with pytest.raises(fj.BindingError):
        fj.binding(repo, ["a.txt"])
    assert "a.txt" in fj.stale_reason(repo, job, OK, ["a.txt"])
    again = _start(repo, job="second")
    assert again["ran"] is False and "a.txt" in again["output"] and "blobs" not in again


def test_paths_changing_during_the_run_rerun_once_then_give_up(repo, inline):
    once = (
        "`python3 -c 'import os; p=\"a.txt\"; n=os.path.exists(\"seen\"); open(\"seen\",\"w\").close(); "
        "n or open(p,\"w\").write(\"x\")'`"
    )
    settled = _start(repo, once, job="once")
    assert (settled["ran"], settled["exit_code"]) == (True, 0)
    assert settled["blobs"] == fj.binding(repo, ["a.txt"])["blobs"]
    always = "`python3 -c 'open(\"a.txt\",\"a\").write(\"x\")'`"
    gave_up = _start(repo, always, job="always")
    assert (gave_up["ran"], gave_up["exit_code"]) == (False, None)
    assert gave_up["output"] == "declared paths changed while the falsifier ran"
    assert (repo / "a.txt").read_text() == "xxx"


def test_two_starts_give_one_job_and_a_changed_command_gives_another(repo, held):
    first = _start(repo)
    assert _start(repo)["token"] == first["token"]
    assert len(held) == 1
    assert _start(repo, BAD)["token"] != first["token"]
    assert len(held) == 2


def test_live_job_is_the_one_with_the_recorded_pid_and_create_time(repo, held):
    job_dir = repo.parent / "job"
    first = _start(repo)
    pid = fj.os.getpid()
    birth = fj.engine_children.process_birth(pid)
    fj.amend(job_dir, first["token"], {"pid": pid, "birth": birth, "binding": fj.binding(repo, ["a.txt"])})
    assert _start(repo)["token"] == first["token"]
    _put(repo, "a.txt", "moved\n")
    assert _start(repo)["token"] != first["token"]
    assert len(held) == 2


def test_dead_job_is_replaced_once_then_reads_indeterminate(repo, held):
    job_dir = repo.parent / "job"

    def kill(job):
        fj.amend(job_dir, job["token"], {"pid": fj.os.getpid(), "birth": 1.0})

    kill(_start(repo))
    replaced = _start(repo)
    assert (replaced["state"], len(held)) == ("running", 2)
    kill(replaced)
    gave_up = _start(repo)
    assert (gave_up["state"], gave_up["ran"], len(held)) == ("done", False, 2)
    assert "died twice" in gave_up["output"]
    assert fj.stale_reason(repo, gave_up, OK, ["a.txt"]) is None
    assert _start(repo)["token"] == gave_up["token"]
    assert len(held) == 2


def test_replaced_job_writes_nothing_more(repo, held):
    job_dir = repo.parent / "job"
    old = _start(repo)
    new = _start(repo, BAD)
    assert fj.amend(job_dir, old["token"], {"state": "done"}) is None
    fj.main([str(job_dir), "--root", str(repo), "--token", old["token"]])
    assert fj.read(job_dir) == new


def test_a_failed_launch_is_stored(repo, monkeypatch):
    monkeypatch.setattr(fj, "_launch", lambda *a: False)
    job = _start(repo)
    assert (job["state"], job["ran"]) == ("done", False)


def test_unreadable_job_file_is_indeterminate_not_absent(tmp_path):
    assert fj.read(tmp_path) is None
    (tmp_path / fj.JOB_FILE).write_text("{not json", encoding="utf-8")
    job = fj.read(tmp_path)
    assert (job["state"], job["ran"], job["exit_code"]) == ("done", False, None)


def step(root, run_id, job):
    """The `then` target of the tests below."""
    (root / "then.json").write_text(json.dumps({"run_id": run_id, "exit": job["exit_code"]}), encoding="utf-8")
    fj.amend(Path(job["job_dir"]), job["token"], {"note": "settled"})


def failing_step(root, job):
    raise RuntimeError("boom")


def test_then_step_runs_with_the_run_id_and_a_failure_keeps_the_result(repo, inline, monkeypatch):
    monkeypatch.setattr(fj, "CLOSE_JOB_WAIT_S", 0.0)
    ok = _start(repo, then={"module": __name__, "function": "step", "run_id": "run-1"}, job="ok")
    assert json.loads((repo / "then.json").read_text()) == {"run_id": "run-1", "exit": 0}
    assert ok["note"] == "settled"
    broken = _start(repo, then={"module": __name__, "function": "failing_step"}, job="broken")
    assert (broken["exit_code"], broken["then_error"]) == (0, "RuntimeError: boom")


def test_declared_paths_from_the_manifest(repo):
    run_dir = repo / "state" / "warp" / "run-1"
    _put(repo, "plan.md", "---\nsizing_object: \"sizing.yaml\"\n---\n")
    _put(repo, "state/warp/run-1/manifest.json", json.dumps({
        "rows": [{"writes": ["b.py", "a.txt"], "writes_under": ["pkg"]}],
        "review_declared_paths": ["plan.md", "sizing.yaml", "r.py", "../out"],
        "doc_writes": ["docs/d.md", "a.txt"],
    }))
    assert run_dir.is_dir()
    assert fj.declared_paths(repo, "run-1", "plan.md") == ["a.txt", "b.py", "docs/d.md", "pkg/b.txt", "r.py"]


def test_declared_paths_fall_back_to_the_plan_spine(repo):
    _put(repo, "plan.md", "---\nstatus: x\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
         "- id: C1\n  writes: [z.py, plan.md]\n- id: C2\n  writes: [a.txt]\n```\n")
    assert fj.declared_paths(repo, "no-manifest", "plan.md") == ["a.txt", "z.py"]
    assert fj.declared_paths(repo, None, None) == []


@pytest.mark.deliberate_wall_clock(reason="the child sleeps on; the call that starts it must not wait")
def test_a_real_child_outlives_the_start_call_and_writes_its_result(repo):
    slow = "`python3 -c 'import time,os; time.sleep(2); print(os.environ.get(\"PYTHONPATH\"))'`"
    job_dir = repo.parent / "job"
    began = time.monotonic()
    job = _start(repo, slow)
    assert time.monotonic() - began < 2
    assert job["state"] == "running"
    assert _start(repo, slow)["token"] == job["token"]
    deadline = time.monotonic() + 60
    while fj.read(job_dir)["state"] == "running" and time.monotonic() < deadline:
        time.sleep(0.2)
    done = fj.read(job_dir)
    log = (job_dir / "falsifier-job.stderr.log").read_text()
    assert (done["state"], done.get("exit_code")) == ("done", 0), log
    assert done["output"].strip() == str(job["pythonpath"])
    assert done["elapsed_secs"] >= 2 and done["pid"] != fj.os.getpid()
    assert done["blobs"]["a.txt"] == _git(repo, "rev-parse", "HEAD:a.txt")


def _kill(job_dir: Path) -> None:
    fj.amend(job_dir, fj.read(job_dir)["token"], {"pid": fj.os.getpid(), "birth": 1.0})


def test_a_sweep_starts_a_dead_run_job_once_and_then_ends_it_whatever_the_files_say(repo, held, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "of-the-caller")
    job_dir, then = repo.parent / "job", {"module": __name__, "function": "step", "run_id": "run-1"}
    first = _start(repo, then=then)
    assert fj.restart_dead(repo, job_dir) is None, "a job just launched is live"
    monkeypatch.setenv("PYTHONPATH", "of-the-sweep")
    _kill(job_dir)
    _put(repo, "a.txt", "moved\n")
    again = fj.restart_dead(repo, job_dir)
    assert (again["state"], again["deaths"], again["then"], again["pythonpath"]) == ("running", 1, then, "of-the-caller")
    assert again["token"] != first["token"] and held == [first["token"], again["token"]]
    _kill(job_dir)
    _put(repo, "a.txt", "moved again\n")
    ended = fj.restart_dead(repo, job_dir)
    assert (ended["state"], ended["ran"]) == ("done", False) and "died twice" in ended["output"]
    assert held[2:] == [ended["token"]]

    assert fj.main([str(job_dir), "--root", str(repo), "--token", ended["token"]]) == 0
    assert json.loads((repo / "then.json").read_text()) == {"run_id": "run-1", "exit": None}
    assert fj.restart_dead(repo, job_dir) is None and len(held) == 3


def test_a_sweep_leaves_a_plan_close_job_and_a_job_replaced_meanwhile(repo, held):
    job_dir = repo.parent / "job"
    _start(repo)
    _kill(job_dir)
    assert fj.restart_dead(repo, job_dir) is None
    dead, newer = fj.read(job_dir), _start(repo, BAD)
    assert fj.start(repo, job_dir, OK, "criterion", ["a.txt"], 60.0, None, dead_job=dead)["token"] == newer["token"]
    assert len(held) == 2
