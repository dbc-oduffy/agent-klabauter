"""review.prep on a run whose file holds two live sibling runs' uncommitted hunks beside its own.

Drives ``rp._handler`` with the real ``foreign_halted_withheld`` scan: the reply must carry a slice that freezes
only the run's own hunk, or an error naming the path and the cause. A reply with neither slices, verdict nor
error halts the emitted review leg as 'prep reply incomplete'.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.ops import review_prep as rp
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import measured_rev, own_hunk_candidate, run_token, run_withhold
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261216T100000-aaaaaa"
SIB_A = "ask-20261216T100001-bbbbbb"
SIB_B = "ask-20261216T100002-cccccc"
SESSION = "sess-own"
SHARED = "pkg/shared.py"
RECORD = "state/review-note.md"
LINES = 20
OWN_LINE = "x_1 = 'OWN'"
SIB_A_LINE = "x_10 = 'SIB_A'"
SIB_B_LINE = "x_20 = 'SIB_B'"


class _Found(dict):
    recorded_kind = None


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _body(**edits: str) -> str:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    for line, text in edits.items():
        rows[int(line.split("_")[1]) - 1] = text
    return "\n".join(rows) + "\n"


def _blob(repo: Path, text: str) -> str:
    return subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=str(repo), input=text.encode("utf-8"), capture_output=True,
        check=True, **no_console_creationflags(),
    ).stdout.decode().strip()


def _print(repo: Path, run: str, text: str, at: float, window_start) -> None:
    sha = _blob(repo, text)
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    with (rdir / "print_log.jsonl").open("a", encoding="utf-8", newline="\n") as log:
        log.write(json.dumps({"path": SHARED, "sha": sha, "at": at, "window_start": window_start}) + "\n")
    (rdir / "write_prints.json").write_text(json.dumps({SHARED: sha}), encoding="utf-8")


def _declare(repo: Path, run: str, *extra_paths: str) -> None:
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": [SHARED, *extra_paths]}), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    for rel, text in {SHARED: _body(), "docs/plans/p.md": "---\nplan_id: pln-test-1\n---\n\n# p\n"}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _declare(tmp_path, RUN)
    _declare(tmp_path, SIB_A)
    _declare(tmp_path, SIB_B)
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: rid in (SIB_A, SIB_B))
    return tmp_path


def _prep(repo: Path) -> dict:
    return rp._handler(
        {
            "run_id": RUN,
            "base": _git(repo, "rev-parse", "HEAD").strip(),
            "worktree": True,
            "plan_path": "docs/plans/p.md",
            "session_id": SESSION,
        },
        repo,
    )


def _sibling_error_cause(reply: dict) -> str:
    error = reply.get("error")
    assert error, reply
    prefix = f"review.prep: no own delta frozen for {SHARED}: "
    assert error.startswith(prefix), reply
    cause, separator, owners = error.removeprefix(prefix).partition(" (sibling owners: ")
    assert cause.strip() and separator, reply
    assert SIB_A in owners and SIB_B in owners, reply
    return cause


def _stage_three_hunks(repo: Path) -> None:
    _print(repo, SIB_A, _body(x_10=SIB_A_LINE), 100.0, 99.0)
    _print(repo, SIB_B, _body(x_20=SIB_B_LINE), 150.0, 149.0)
    tree = _body(x_1=OWN_LINE, x_10=SIB_A_LINE, x_20=SIB_B_LINE)
    _print(repo, RUN, tree, 201.0, 200.0)
    (repo / SHARED).write_text(tree, encoding="utf-8", newline="\n")


def test_a_file_holding_two_live_sibling_hunks_yields_the_own_slice_or_a_named_error(repo: Path) -> None:
    _stage_three_hunks(repo)

    reply = _prep(repo)

    slices = reply["slices"]
    assert slices or reply.get("verdict") or reply.get("error"), reply
    if not slices:
        _sibling_error_cause(reply)
        return

    assert not reply.get("error"), reply
    assert [path for review_slice in slices for path in review_slice["files"]] == [SHARED], reply
    frozen = "".join(Path(review_slice["diff_path"]).read_text(encoding="utf-8") for review_slice in slices)
    whole = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    for diff in (frozen, whole):
        assert f"+{OWN_LINE}" in diff, reply
        assert SIB_A_LINE not in diff and SIB_B_LINE not in diff, reply


@pytest.mark.parametrize("records", [(), (RECORD,)], ids=["only-shared-file", "alongside-record"])
def test_a_file_whose_every_hunk_is_a_sibling_runs_returns_an_error_naming_the_path_and_cause(
    repo: Path, records: tuple[str, ...],
) -> None:
    _declare(repo, RUN, *records)
    for rel in records:
        (repo / rel).write_text("Review note\n", encoding="utf-8")
    _print(repo, SIB_A, _body(x_10=SIB_A_LINE), 100.0, 99.0)
    _print(repo, SIB_B, _body(x_20=SIB_B_LINE), 150.0, 149.0)
    tree = _body(x_10=SIB_A_LINE, x_20=SIB_B_LINE)
    _print(repo, RUN, tree, 201.0, 200.0)
    (repo / SHARED).write_text(tree, encoding="utf-8", newline="\n")

    reply = _prep(repo)

    assert not reply.get("slices"), reply
    assert reply.get("review_skip") is None, reply
    assert "every hunk" in _sibling_error_cause(reply), reply
    assert reply.get("unfrozen_paths") == [SHARED], reply
    assert any(hunk["path"] == SHARED and hunk["outcome"] == "dropped" for hunk in reply["shared_hunks"]), reply


@pytest.mark.parametrize("outcome", ["unreadable", "refused"])
def test_failed_attribution_does_not_freeze_a_live_shared_file(
    repo: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    _stage_three_hunks(repo)
    if outcome == "unreadable":
        base_blob = _git(repo, "rev-parse", f"HEAD:{SHARED}").strip()
        read_object = git_objects.read_object
        monkeypatch.setattr(git_objects, "read_object", lambda root, sha: None if sha == base_blob else read_object(root, sha))
    else:
        monkeypatch.setattr(own_hunk_candidate, "candidate", lambda *a, **kw: {"refused": own_hunk_candidate.COARSE})

    reply = _prep(repo)

    assert reply["slices"] == [] and reply["whole_diff_path"] is None, reply
    assert outcome in _sibling_error_cause(reply), reply
    assert reply["unfrozen_paths"] == [SHARED], reply
    assert any(hunk["path"] == SHARED and hunk["outcome"] == outcome for hunk in reply["shared_hunks"]), reply


OTHER = "pkg/other.py"


def _withhold_shared(repo: Path) -> None:
    run_withhold.record(record_dir(repo, RUN), [{"path": SHARED, "reason": "lands with its owner"}], "2026-12-17T20:33:53Z")


def test_withholding_the_refused_file_lets_the_rest_of_the_run_be_reviewed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / OTHER).write_text("x = 1\n", encoding="utf-8", newline="\n")
    _git(repo, "add", OTHER)
    _git(repo, "commit", "-q", "-m", "other")
    _declare(repo, RUN, OTHER)
    _stage_three_hunks(repo)
    (repo / OTHER).write_text("x = 2\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(own_hunk_candidate, "candidate", lambda *a, **kw: {"refused": own_hunk_candidate.COARSE})
    assert [e["path"] for e in _prep(repo)["left_out"]] == [SHARED]

    _withhold_shared(repo)
    reply = _prep(repo)

    assert not reply.get("error") and "left_out" not in reply, reply
    assert [path for review_slice in reply["slices"] for path in review_slice["files"]] == [OTHER], reply


def test_a_run_that_withheld_every_path_gets_the_empty_diff_verdict(repo: Path) -> None:
    _stage_three_hunks(repo)
    _withhold_shared(repo)

    reply = _prep(repo)

    assert not reply.get("slices") and not reply.get("error"), reply
    assert reply["verdict"] == rp.EMPTY_DIFF_VERDICT, reply
    assert reply["review_skip"] == {"kind": rp.EMPTY_DIFF_VERDICT, "paths": [SHARED]}, reply


def test_a_sibling_declared_file_in_the_measured_set_is_not_the_runs_to_review(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        run_token, "held_records", lambda root: [{"run_id": SIB_A, "minted_at": "2026-12-16T10:00:01Z", "session_id": "sess-sib"}]
    )
    monkeypatch.setattr(warp_run_deliverable, "_live_peer_run", lambda *a, **kw: True)
    (repo / OTHER).write_text("x = 1\n", encoding="utf-8", newline="\n")
    _git(repo, "add", OTHER)
    _git(repo, "commit", "-q", "-m", "other")
    (record_dir(repo, RUN) / "manifest.json").write_text(json.dumps({"review_declared_paths": [OTHER]}), encoding="utf-8")
    (record_dir(repo, SIB_A) / "manifest.json").write_text(json.dumps({"rows": [{"writes": [SHARED]}]}), encoding="utf-8")
    (repo / OTHER).write_text("x = 2\n", encoding="utf-8", newline="\n")
    (repo / SHARED).write_text(_body(x_10=SIB_A_LINE), encoding="utf-8", newline="\n")
    measured_rev.touched_record_path(repo, RUN).write_text(json.dumps([OTHER, SHARED]), encoding="utf-8")

    reply = _prep(repo)

    assert not reply.get("error"), reply
    assert [path for review_slice in reply["slices"] for path in review_slice["files"]] == [OTHER], reply


def test_a_file_that_cannot_be_attributed_leaves_review_alone_and_is_recorded(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import landing_remedy

    own = "pkg/own_only.py"
    _declare(repo, RUN, own)
    _stage_three_hunks(repo)
    (repo / own).write_text("y = 1\n", encoding="utf-8")
    real = own_hunk_candidate.candidate
    monkeypatch.setattr(own_hunk_candidate, "candidate", lambda *a, **kw: {"refused": own_hunk_candidate.COARSE})

    reply = _prep(repo)

    assert not reply.get("error"), reply
    assert [p for s in reply["slices"] for p in s["files"]] == [own], reply
    (entry,) = reply["left_out"]
    assert entry["path"] == SHARED and "refused" in entry["reason"] and {SIB_A, SIB_B} <= set(entry["owners"])
    held = landing_remedy.review_left_out_withholds(repo, [RUN], {"prep": {"slice_files": [own]}})
    assert list(held) == [SHARED] and SIB_A in held[SHARED]
    assert landing_remedy.review_left_out_withholds(repo, [RUN], {"prep": {"slice_files": [own, SHARED]}}) == {}

    monkeypatch.setattr(own_hunk_candidate, "candidate", real)
    again = _prep(repo)

    assert "left_out" not in again and SHARED in [p for s in again["slices"] for p in s["files"]], again
    assert landing_remedy.review_left_out_withholds(repo, [RUN], {}) == {}
