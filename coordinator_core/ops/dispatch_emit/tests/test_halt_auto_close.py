"""halt_auto_close.close_if_landed: blob-equality close of a halted run's marker, fail-closed otherwise."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_auto_close as hac
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-2026-12-10-aaaaaa-1-x-20261210T000000-bbbbbb"
PATH = "pkg/mod.py"


def _git(repo: Path, *args: str, data: bytes | None = None) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(repo), check=True,
        capture_output=True, input=data, **no_console_creationflags(),
    )
    return done.stdout.decode("utf-8").strip()


def _commit_file(repo: Path, rel: str, text: str) -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", "--", rel)
    _git(repo, "commit", "-q", "-m", f"edit {rel}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def no_detached_close(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    base = _commit_file(tmp_path, PATH, "one\n")
    blob = _git(tmp_path, "hash-object", "-w", "--stdin", data=b"one\ntwo\n")
    record = tmp_path / "state" / "warp" / RUN
    record.mkdir(parents=True)
    marker = {
        "status": "halted", "halted": "ledger-check", "run_base_sha": base,
        "run_artifacts": {"withheld": {PATH: "withheld"}},
    }
    (record / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    (record / "withheld-own-delta.json").write_text(json.dumps({"paths": {PATH: {"blob": blob}}}), encoding="utf-8")
    return tmp_path, record, base


def _write_plan(root: Path) -> str:
    """A plan whose one open row writes `PATH`; returns its path."""
    target = root / "docs" / "plans" / "p.md"
    target.parent.mkdir(parents=True)
    target.write_text(
        f"# Plan\n\n## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: row\n  writes: [{PATH}]\n  disposition: open\n```\n",
        encoding="utf-8",
    )
    return "docs/plans/p.md"


def _marker(record: Path) -> dict:
    return json.loads((record / "halted.json").read_text(encoding="utf-8"))


def test_own_delta_blob_committed_closes_marker_at_the_landing_sha(repo):
    root, record, _ = repo
    landed = _commit_file(root, PATH, "one\ntwo\n")
    got = hac.close_if_landed(root, RUN)
    assert got == {"run_id": RUN, "sha": landed, "recorded": True}
    assert _marker(record)["status"] == "landed"
    assert _marker(record)["sha"] == landed


def test_head_blob_differing_from_own_delta_is_not_a_candidate(repo):
    root, record, _ = repo
    _commit_file(root, PATH, "one\nother\n")
    assert hac.close_if_landed(root, RUN) is None
    assert _marker(record)["status"] == "halted"


def test_path_touched_but_unchanged_head_is_not_a_candidate(repo):
    root, record, _ = repo
    assert hac.close_if_landed(root, RUN) is None
    assert _marker(record)["status"] == "halted"


def test_absent_own_delta_file_is_not_a_candidate(repo):
    root, record, _ = repo
    _commit_file(root, PATH, "one\ntwo\n")
    (record / "withheld-own-delta.json").unlink()
    assert hac.close_if_landed(root, RUN) is None
    assert _marker(record)["status"] == "halted"


def test_unreadable_own_delta_file_is_not_a_candidate(repo):
    root, record, _ = repo
    _commit_file(root, PATH, "one\ntwo\n")
    (record / "withheld-own-delta.json").write_text("{not json", encoding="utf-8")
    assert hac.close_if_landed(root, RUN) is None
    assert _marker(record)["status"] == "halted"


def test_withheld_path_without_a_blob_is_not_a_candidate(repo):
    root, record, base = repo
    _commit_file(root, PATH, "one\ntwo\n")
    marker = _marker(record)
    marker["run_artifacts"]["withheld"]["pkg/other.py"] = "withheld"
    (record / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    assert hac.close_if_landed(root, RUN) is None
    assert _marker(record)["status"] == "halted"


def test_no_withheld_paths_is_not_a_candidate(repo):
    root, record, _ = repo
    marker = _marker(record)
    marker["run_artifacts"] = {}
    (record / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    assert hac.close_if_landed(root, RUN) is None


def test_already_landed_marker_is_not_recorded_again(repo):
    root, record, _ = repo
    landed = _commit_file(root, PATH, "one\ntwo\n")
    assert hac.close_if_landed(root, RUN)["recorded"] is True
    assert hac.close_if_landed(root, RUN) is None
    assert _marker(record)["sha"] == landed


def test_missing_run_is_not_a_candidate(repo):
    root, _, _ = repo
    assert hac.close_if_landed(root, "warp-2026-12-10-nope-20261210T000000-cccccc") is None


def test_op_refusal_reports_not_recorded_and_leaves_marker_halted(repo, monkeypatch):
    root, record, _ = repo
    landed = _commit_file(root, PATH, "one\ntwo\n")
    monkeypatch.setattr(op, "_handler", lambda params, repo_root=None: {"ok": False, "error": "halt reason stands"})
    got = hac.close_if_landed(root, RUN)
    assert got == {"run_id": RUN, "sha": landed, "recorded": False, "error": "halt reason stands"}
    assert _marker(record)["status"] == "halted"


def test_op_exception_never_raises(repo, monkeypatch):
    root, record, _ = repo
    _commit_file(root, PATH, "one\ntwo\n")

    def boom(params, repo_root=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(op, "_handler", boom)
    got = hac.close_if_landed(root, RUN)
    assert got["recorded"] is False and "boom" in got["error"]
    assert _marker(record)["status"] == "halted"


def test_blocking_row_the_run_did_not_deliver_refuses_and_stays_halted(repo):
    root, record, _ = repo
    _commit_file(root, PATH, "one\ntwo\n")
    marker = _marker(record)
    marker["blocking"] = ["R1"]
    marker["plan"] = _write_plan(root)
    (record / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    got = hac.close_if_landed(root, RUN)
    assert got is not None and got["recorded"] is False and got["error"]
    assert _marker(record)["status"] == "halted"


@pytest.mark.parametrize("extra", [
    {"unlandable": ["pkg/gone.py"]},
    {"paths": {PATH: None, "pkg/kept.py": {"blob": "0" * 40}}},
    {"paths": {PATH: {"base": None}}},
])
def test_run_work_the_record_cannot_prove_at_head_is_not_a_candidate(repo, extra):
    root, record, _ = repo
    _commit_file(root, PATH, "one\ntwo\n")
    file = record / "withheld-own-delta.json"
    doc = json.loads(file.read_text(encoding="utf-8"))
    real = doc["paths"][PATH]
    paths = extra.pop("paths", {})
    for path, spec in paths.items():
        if path == PATH:
            paths[path] = real if spec is None else {**real, "base": real["blob"]}
    doc.update(extra)
    doc["paths"].update(paths)
    file.write_text(json.dumps(doc), encoding="utf-8")
    assert hac.close_if_landed(root, RUN) is None
    assert _marker(record)["status"] == "halted"


def test_a_landing_commit_that_cannot_be_read_does_not_close_a_run_with_open_plan_rows(repo, monkeypatch):
    root, record, _ = repo
    plan = _write_plan(root)
    _commit_file(root, PATH, "one\ntwo\n")
    reads = []

    def unreadable(root, shas):
        reads.append(shas)
        raise OSError("unreadable commit")

    with monkeypatch.context() as patch:
        patch.setattr(op, "_carried_paths", unreadable)
        assert hac.close_if_landed(root, RUN, plan) is None
    assert len(reads) == 1
    assert _marker(record)["status"] == "halted"
    assert hac.close_if_landed(root, RUN, plan)["recorded"] is True
