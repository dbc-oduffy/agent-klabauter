"""review.prep halts on a declared path whose own delta is unnamed, and never on a path the run does not declare."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import clean_overlay_verify, land_run, measured_rev, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261219T100000-aaaaaa"
SIB_A = "ask-20261219T100001-bbbbbb"
SIB_B = "ask-20261219T100002-cccccc"
SESSION = "sess-own"
SHARED = "pkg/shared.py"
OTHER = "pkg/other.py"
LINES = 20
SIB_A_LINE = "x_10 = 'SIB_A'"
SIB_B_LINE = "x_20 = 'SIB_B'"
UNFROZEN = "no own delta frozen"
RECORD = "state/review-note.md"
PEER = "warp-2026-12-19-1bba15-1-peer-run-20261219T120000-417cc6"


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


def _print(repo: Path, run: str, text: str, at: float, window_start: float) -> None:
    sha = _blob(repo, text)
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    with (rdir / "print_log.jsonl").open("a", encoding="utf-8", newline="\n") as log:
        log.write(json.dumps({"path": SHARED, "sha": sha, "at": at, "window_start": window_start}) + "\n")
    (rdir / "write_prints.json").write_text(json.dumps({SHARED: sha}), encoding="utf-8")


def _declare(repo: Path, run: str, *paths: str) -> None:
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": list(paths)}), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    files = {SHARED: _body(), OTHER: "x = 1\n", "docs/plans/p.md": "---\nplan_id: pln-test-1\n---\n\n# p\n"}
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _declare(tmp_path, SIB_A, "pkg/sib.py")
    _declare(tmp_path, SIB_B, "pkg/sib.py")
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


def _sibling_only_shared(repo: Path) -> None:
    _print(repo, SIB_A, _body(x_10=SIB_A_LINE), 100.0, 99.0)
    _print(repo, SIB_B, _body(x_20=SIB_B_LINE), 150.0, 149.0)
    (repo / SHARED).write_text(_body(x_10=SIB_A_LINE, x_20=SIB_B_LINE), encoding="utf-8", newline="\n")


def _sliced(reply: dict) -> list:
    return [path for review_slice in reply["slices"] for path in review_slice["files"]]


def test_an_undeclared_all_sibling_shared_file_is_left_out_without_an_error(repo: Path) -> None:
    _declare(repo, RUN, OTHER)
    _sibling_only_shared(repo)
    _print(repo, RUN, _body(x_10=SIB_A_LINE, x_20=SIB_B_LINE), 201.0, 200.0)
    measured_rev.touched_record_path(repo, RUN).write_text(json.dumps([SHARED]), encoding="utf-8")

    reply = _prep(repo)

    assert not reply.get("error"), reply
    assert SHARED not in _sliced(reply), reply
    assert SHARED not in (reply.get("unfrozen_paths") or []), reply


def test_a_declared_all_sibling_shared_file_still_halts_with_the_existing_text(repo: Path) -> None:
    _declare(repo, RUN, SHARED)
    _sibling_only_shared(repo)
    _print(repo, RUN, _body(x_10=SIB_A_LINE, x_20=SIB_B_LINE), 201.0, 200.0)

    reply = _prep(repo)

    assert UNFROZEN in (reply.get("error") or ""), reply
    assert "every hunk in the file is a sibling run's" in reply["error"], reply
    assert reply.get("unfrozen_paths") == [SHARED], reply


def test_an_undeclared_path_withheld_by_a_halted_peer_is_left_out_without_a_halt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare(repo, RUN, RECORD)
    (repo / RECORD).write_text("Review note\n", encoding="utf-8")
    (repo / SHARED).write_text(_body(x_10=SIB_A_LINE), encoding="utf-8", newline="\n")
    measured_rev.touched_record_path(repo, RUN).write_text(json.dumps([SHARED]), encoding="utf-8")
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {SHARED: PEER})
    monkeypatch.setattr(clean_overlay_verify, "_foreign_withheld_only", lambda root, rid, paths, held=None: list(paths))

    reply = _prep(repo)

    assert not reply.get("error"), reply
    assert SHARED not in (reply.get("unfrozen_paths") or []), reply
    assert SHARED not in _sliced(reply), reply


def test_a_declared_path_withheld_by_a_halted_peer_still_halts(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _declare(repo, RUN, RECORD, SHARED)
    (repo / RECORD).write_text("Review note\n", encoding="utf-8")
    (repo / SHARED).write_text(_body(x_10=SIB_A_LINE), encoding="utf-8", newline="\n")
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {SHARED: PEER})
    monkeypatch.setattr(clean_overlay_verify, "_foreign_withheld_only", lambda root, rid, paths, held=None: list(paths))

    reply = _prep(repo)

    assert UNFROZEN in (reply.get("error") or ""), reply
    assert reply.get("unfrozen_paths") == [SHARED], reply
