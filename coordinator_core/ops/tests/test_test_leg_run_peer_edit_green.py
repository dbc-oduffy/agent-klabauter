"""A green that a peer's uncommitted edit made is run again with that file at its committed bytes."""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import test_result_reuse

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "run-x1"
TEST = "test_own.py"
CALLS_DEP = "from dep import value\n\n\ndef test_a():\n    assert value == 1\n"


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.fixture
def repo(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    system_temp = tmp_path_factory.mktemp("r")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(system_temp))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "dep.py").write_text("value = 0\n", encoding="utf-8")
    (tmp_path / "unrelated.py").write_text("x = 0\n", encoding="utf-8")
    (tmp_path / TEST).write_text(CALLS_DEP, encoding="utf-8")
    run_dir = tmp_path / "state" / "warp" / RUN
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps({"review_declared_paths": [TEST]}), encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    return tmp_path


def _leg(repo: Path, monkeypatch: pytest.MonkeyPatch, **kwargs) -> tuple[dict, int]:
    passes = []
    real = tlr._run_leg

    def counted(*a, **k):
        passes.append(1)
        return real(*a, **k)

    monkeypatch.setattr(tlr, "_run_leg", counted)
    out = tlr._run_once([TEST], **{"base_sha": None, "head_sha": None, "base_export_out": None, "budget_s": 60.0,
                                   "cwd": str(repo), "run_id": RUN, "declared_run": RUN, **kwargs})
    return out, len(passes)


@pytest.mark.parametrize("touched", [(), (TEST,)])
def test_a_green_made_by_a_peers_edit_is_not_green(repo, monkeypatch, touched):
    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    out, passes = _leg(repo, monkeypatch, touched=touched, base_sha="HEAD" if touched else None)
    assert passes == 2 and out["status_after"] == "fail", out
    assert out["peer_edits"] == [{"path": "dep.py", "holder": None, "state": None}]
    assert out["peer_edits_verdict"] == "needs-peer-edit" and "dep.py" in out["summary"]
    assert out["failing"] == [f"{TEST}::test_a"] and "dep.py" in out["failing_detail"][0]["message"]
    assert (repo / "dep.py").read_text(encoding="utf-8") == "value = 1\n"


def test_a_green_that_does_not_need_the_edit_stays_green_and_names_it(repo, monkeypatch):
    (repo / TEST).write_text("import dep\n\n\ndef test_a():\n    assert dep.value in (0, 1)\n", encoding="utf-8")
    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    out, passes = _leg(repo, monkeypatch)
    assert passes == 2 and out["status_after"] == "pass" and out["tests_run"] == 1, out
    assert out["peer_edits_verdict"] == "pass" and out["peer_edits"][0]["path"] == "dep.py"


def test_a_peers_uncommitted_new_module_is_absent_in_the_second_pass(repo, monkeypatch):
    (repo / "newdep.py").write_text("value = 1\n", encoding="utf-8")
    (repo / TEST).write_text(CALLS_DEP.replace("dep", "newdep"), encoding="utf-8")
    out, _ = _leg(repo, monkeypatch)
    assert out["status_after"] != "pass" and out["peer_edits_verdict"] == "needs-peer-edit", out


def test_a_peers_conftest_counts(repo, monkeypatch):
    (repo / "conftest.py").write_text("import pytest\n\n\n@pytest.fixture\ndef one():\n    return 1\n", encoding="utf-8")
    (repo / TEST).write_text("def test_a(one):\n    assert one == 1\n", encoding="utf-8")
    out, _ = _leg(repo, monkeypatch)
    assert out["status_after"] != "pass" and out["peer_edits"][0]["path"] == "conftest.py", out


@pytest.mark.parametrize("edited, run", [("unrelated.py", RUN), (TEST, RUN), ("dep.py", None)])
def test_one_pass_when_no_peer_edit_is_known_to_reach(repo, monkeypatch, edited, run):
    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    if run:
        _git(repo, "commit", "-qam", "value")
    if edited != "dep.py":
        (repo / edited).write_text((repo / edited).read_text(encoding="utf-8") + "# more\n", encoding="utf-8")
    out, passes = _leg(repo, monkeypatch, run_id=run, declared_run=run)
    assert passes == 1 and out["status_after"] == "pass" and "peer_edits" not in out, out


def test_a_second_pass_out_of_time_is_unproven_and_never_stored(repo, monkeypatch):
    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    real = tlr._run_leg
    monkeypatch.setattr(tlr, "_run_leg", lambda *a, **k: {**real(*a, **k), "elapsed_s": 60.0})
    out = tlr._run_once([TEST], base_sha=None, head_sha=None, base_export_out=None, budget_s=60.0, cwd=str(repo),
                        run_id=RUN)
    assert out["status_after"] == "indeterminate" and out["peer_edits_verdict"] == "unproven"
    assert "dep.py" in out["summary"]
    assert test_result_reuse.record(repo, RUN, "k", out) is False


def test_a_peers_edit_read_as_data_counts(repo, monkeypatch):
    (repo / "data.json").write_text("0", encoding="utf-8")
    (repo / TEST).write_text("from pathlib import Path\n\n\ndef test_a():\n"
                             "    assert Path(__file__).with_name('data.json').read_text() == '1'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "data")
    (repo / "data.json").write_text("1", encoding="utf-8")
    out, passes = _leg(repo, monkeypatch)
    assert passes > 1 and out["status_after"] == "fail" and out["peer_edits"][0]["path"] == "data.json", out


def test_a_python_process_that_could_read_the_edit_leaves_the_green_unproven(repo, monkeypatch):
    (repo / TEST).write_text("import subprocess\nimport sys\n\nimport dep\n\n\ndef test_a():\n    assert dep.value in (0, 1)\n"
                             "    subprocess.run([sys.executable, '-c', 'import dep; assert dep.value'], check=True)\n",
                             encoding="utf-8")
    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    out, passes = _leg(repo, monkeypatch)
    assert passes == 2 and out["status_after"] == "indeterminate" and out["peer_edits_verdict"] == "unproven", out
    assert "Python process" in out["summary"]


def test_the_runs_own_recorded_edit_is_not_a_peers(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import stranded_sibling

    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    stranded_sibling.write(repo / "state" / "warp" / RUN, {"dep.py": {"base": "0" * 40, "run": "1" * 40}})
    out, passes = _leg(repo, monkeypatch)
    assert passes == 1 and out["status_after"] == "pass" and "peer_edits" not in out, out


@pytest.mark.parametrize("context", ["spawn", "forkserver"])
def test_a_multiprocessing_child_leaves_the_green_unproven(repo, monkeypatch, context):
    import multiprocessing

    if context not in multiprocessing.get_all_start_methods():
        pytest.skip(f"no {context} here")
    (repo / "work.py").write_text("import dep\n\n\ndef value(_):\n    return dep.value\n", encoding="utf-8")
    (repo / TEST).write_text("import multiprocessing\n\nimport dep\nimport work\n\n\ndef test_a():\n    assert dep.value in (0, 1)\n"
                             f"    with multiprocessing.get_context('{context}').Pool(1) as pool:\n"
                             "        assert pool.map(work.value, [0]) == [1]\n", encoding="utf-8")
    _git(repo, "add", "work.py", TEST)
    _git(repo, "commit", "-qm", "work")
    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    out, passes = _leg(repo, monkeypatch)
    assert passes == 2 and out["status_after"] == "indeterminate" and out["peer_edits_verdict"] == "unproven", out


def test_a_check_that_fails_leaves_the_green_unproven(repo, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("no index")

    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(tlr, "_peer_edits", broken)
    out, passes = _leg(repo, monkeypatch)
    assert passes == 1 and out["status_after"] == "indeterminate" and "no index" in out["summary"], out
    assert test_result_reuse.record(repo, RUN, "k", out) is False


def test_what_was_taken_as_own_or_left_out_is_named(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "test_new.py").write_text(CALLS_DEP, encoding="utf-8")
    monkeypatch.setattr(co_tenant_owner, "_claim_index", lambda *_a: {"dep.py": ("run-y2",)})
    monkeypatch.setattr(tlr, "_DATA_READS_CHECKED", 0)
    served, _, notes = tlr._peer_edits(repo, ["dep.py", "test_new.py", "pytest.ini", "notes.txt"], ["test_new.py"], ["dep.py"], RUN)
    assert served == {} and notes == {"peer_edits_shared": ["dep.py"], "peer_edits_unclaimed_tests": ["test_new.py"]}
    (repo / "notes.txt").write_text("x", encoding="utf-8")
    assert tlr._peer_edits(repo, ["notes.txt"], ["test_new.py"], ["dep.py"], RUN)[2]["peer_edits_data_unchecked"] == 1
