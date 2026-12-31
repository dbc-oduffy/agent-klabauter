"""landed_run_rows: the group a run is in, the rows a landing finished, and when a plan is landed."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.dispatch_emit.landed_run_rows import classify_run, finished_rows, land_if_rows_closed

RUN = "ask-20261103T150001-ff9d9e"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
        check=True, capture_output=True, text=True, creationflags=_NO_WINDOW,
    ).stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _commit(root: Path, files: dict, message: str = "c") -> str:
    for rel, text in files.items():
        _write(root, rel, text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", message)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path):
    _git(tmp_path, "init", "-q")
    _commit(tmp_path, {"src/A.py": "1\n", "src/b.py": "1\n", "src/c.py": "1\n", "src/d.py": "1\n"})
    sha = _commit(tmp_path, {"src/A.py": "2\n", "src/b.py": "2\n", "src/c.py": "2\n"})
    return tmp_path, sha


def _plan(rows: str, status: str = "executing") -> str:
    return f"---\ntitle: t\nstatus: {status}\n---\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n"


def _row(rid: str, extra: str, disposition: str = "open") -> str:
    return f"- id: {rid}\n  title: t\n  disposition: {disposition}\n{extra}"


FOUR = _row("C1", "  writes: [src/A.py, src/b.py, src/c.py, src/d.py]\n")
CHANGED = ["src/A.py", "src/b.py", "src/c.py"]


def _record(root: Path, name: str, doc) -> None:
    path = ask_contract.record_dir(root, RUN) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _outcome(root: Path, criterion: str = "met", tests="pass", **extra) -> None:
    review: dict = {"criterion": {"status": criterion}}
    if tests is not None:
        review["tests"] = {"status": tests}
    _record(root, ask_contract.RUN_OUTCOME_FILE, {"inline_review": review, **extra})


def _manifest(root: Path, ids=("C1",), **extra) -> None:
    _record(root, "manifest.json", {"rows": [{"id": i} for i in ids], **extra})


def _marker(root: Path, status: str, **extra) -> None:
    _record(root, "halted.json", {"status": status, "halted": "commit", **extra})


def _ran(root: Path) -> None:
    _outcome(root)
    _manifest(root)


# -- classify_run -----------------------------------------------------------


def test_no_outcome(repo):
    root, sha = repo
    _marker(root, "landed", sha=sha, plan="p.md")
    got = classify_run(root, RUN)
    assert got["group"] == "no_outcome"
    assert got["landed_sha"] == sha and got["plan"] == "p.md" and got["was_halted"] is True


@pytest.mark.parametrize(
    "criterion,tests,group",
    [
        ("not_met", "fail", "not_met"),
        ("met", "fail", "tests_failed"),
        ("met", None, "tests_failed"),
        ("met", "PASS", "tests_failed"),
        ("met", "skipped", "tests_failed"),
    ],
)
def test_verdict_groups(repo, criterion, tests, group):
    root, sha = repo
    _outcome(root, criterion, tests)
    _marker(root, "landed", sha=sha)
    got = classify_run(root, RUN)
    assert (got["group"], got["criterion"], got["tests"]) == (group, criterion, tests)


@pytest.mark.parametrize(
    "status,group",
    [
        ("halted", "halted_met"),
        ("resumed", "halted_met"),
        ("closed", "no_landed_commit"),
        ("superseded", "no_landed_commit"),
        (None, "no_landed_commit"),
    ],
)
def test_no_sha_groups(repo, status, group):
    root, _ = repo
    _outcome(root)
    if status:
        _marker(root, status)
    got = classify_run(root, RUN)
    assert (got["group"], got["marker_status"], got["was_halted"]) == (group, status, status is not None)
    assert got["landed_sha"] is None


def test_mark_from_marker_and_from_sibling_status(repo):
    root, sha = repo
    _outcome(root)
    _write(root, contract.status_rel(RUN), json.dumps({"status": contract.STATUS_LANDED, "sha": sha}))
    got = classify_run(root, RUN)
    assert (got["group"], got["landed_sha"], got["was_halted"], got["marker_status"]) == ("mark", sha, False, None)
    _marker(root, "landed", sha=sha)
    assert classify_run(root, RUN)["group"] == "mark"


def test_marker_with_no_plan_takes_the_sizings(repo):
    root, sha = repo
    _outcome(root)
    _write(root, "docs/plans/p.md", _plan(FOUR))
    _write(root, "state/sizings/s.yaml", "plan: docs/plans/p.md\n")
    _marker(root, "landed", sha=sha, sizing_rel="state/sizings/s.yaml")
    assert classify_run(root, RUN)["plan"] == "docs/plans/p.md"


# -- finished_rows ----------------------------------------------------------


def test_three_of_four_changed_none_owed(repo):
    root, sha = repo
    _ran(root)
    _marker(root, "landed", sha=sha, run_artifacts={"withheld": {}})
    assert finished_rows(root, RUN, _plan(FOUR), CHANGED, sha) == {"C1": "changed"}


def test_crlf_plan_backslashes_and_case(repo):
    root, sha = repo
    _ran(root)
    plan = _plan(FOUR).replace("\n", "\r\n")
    assert finished_rows(root, RUN, plan, ["SRC\\a.py"], [sha]) == {"C1": "changed"}


def test_withheld_path_keeps_row_open(repo):
    root, sha = repo
    _ran(root)
    _marker(root, "landed", sha=sha, run_artifacts={"withheld": {"src/D.py": "held"}})
    assert finished_rows(root, RUN, _plan(FOUR), CHANGED, sha) == {}


def test_released_path_keeps_row_open(repo):
    root, sha = repo
    _ran(root)
    _marker(root, "landed", sha=sha, released_paths={"src/d.py": {"reason": "lost"}})
    assert finished_rows(root, RUN, _plan(FOUR), CHANGED, sha) == {}


def test_trailer_withheld_unchanged_path_keeps_row_open(repo):
    root, _ = repo
    _ran(root)
    sha = _commit(root, {"src/A.py": "3\n"}, "land\n\nCheckpoint-Withheld: src/d.py\n")
    assert finished_rows(root, RUN, _plan(FOUR), ["src/A.py"], sha) == {}


def test_declared_file_absent_at_landed_sha(repo):
    root, sha = repo
    _ran(root)
    plan = _plan(_row("C1", "  writes: [src/A.py, src/never.py]\n"))
    assert finished_rows(root, RUN, plan, CHANGED, sha) == {}


def test_nothing_changed_is_not_finished(repo):
    root, sha = repo
    _ran(root)
    assert finished_rows(root, RUN, _plan(FOUR), ["other.py"], sha) == {}


@pytest.mark.parametrize(
    "setup",
    [
        lambda r: (_outcome(r, "not_met"), _manifest(r)),
        lambda r: (_outcome(r, "met", "fail"), _manifest(r)),
        lambda r: _manifest(r),
        lambda r: _outcome(r),
        lambda r: (_outcome(r), _manifest(r, ids=("C2",))),
        lambda r: (_outcome(r), _manifest(r, withheld_ids=["C1"])),
        lambda r: (_outcome(r), _manifest(r, gated=[{"id": "C1"}])),
        lambda r: (_outcome(r), _manifest(r, dropped_writes=[{"path": "src/d.py", "sentence": "s"}])),
        lambda r: (_outcome(r, incomplete_chunks=["C1"]), _manifest(r)),
        lambda r: (_ran(r), _marker(r, "halted")),
    ],
    ids=[
        "not-met", "tests-failed", "no-outcome", "no-manifest", "unnamed", "withheld-id", "gated",
        "dropped-write", "incomplete", "still-halted",
    ],
)
def test_refusals(repo, setup):
    root, sha = repo
    setup(root)
    assert finished_rows(root, RUN, _plan(FOUR), CHANGED, sha) == {}


def test_noop_writes_under_and_closed_rows(repo):
    root, sha = repo
    _outcome(root)
    _manifest(root, ids=("N", "U", "V", "K", "X"))
    rows = (
        _row("N", "  writes: []\n")
        + _row("U", "  writes_under: [src]\n")
        + _row("V", "  writes_under: [src, docs]\n")
        + _row("K", "  writes: [src/b.py]\n", "coded")
        + _row("X", "")
        + _row("Z", "  writes: []\n")
    )
    assert finished_rows(root, RUN, _plan(rows), CHANGED, sha) == {"N": "noop", "U": "changed"}


# -- land_if_rows_closed ----------------------------------------------------


def test_lands_when_no_row_open_and_keeps_crlf(repo):
    root, _ = repo
    text = _plan(_row("C1", "  writes: []\n", "coded")).replace("\n", "\r\n")
    out = land_if_rows_closed(text, root)
    assert out == text.replace("status: executing", "status: landed")


@pytest.mark.parametrize(
    "rows,status",
    [
        (_row("C1", "  writes: []\n", "coded") + _row("C2", "  writes: []\n"), "executing"),
        (_row("C1", "  writes: []\n", "coded"), "implemented"),
    ],
    ids=["open-row", "implemented"],
)
def test_left_alone(repo, rows, status):
    root, _ = repo
    text = _plan(rows, status)
    assert land_if_rows_closed(text, root) == text
