"""review.prep on a coarse shared file holding a halted sibling's uncommitted hunk beside the run's own.

Drives ``rp._handler`` with the HEAD-to-tree diff past ``rhc.MAX_MATCHED_MIDDLE`` (own hunk at the top, the
sibling's at the bottom): a halted sibling that recorded its blob lets the run freeze only its own hunk. A sibling
that only declared the file proves no write, so the hunk stays with the run and the reviewer sees it.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261216T100000-aaaaaa"
SIB = "ask-20261216T100001-bbbbbb"
SESSION = "sess-own"
SHARED = "pkg/shared.py"
LINES = rhc.MAX_MATCHED_MIDDLE + 50
OWN_LINE = "x_1 = 'OWN'"
SIB_LINE = f"x_{LINES} = 'SIB'"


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


def _declare(repo: Path, run: str) -> None:
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": [SHARED]}), encoding="utf-8")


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
    _declare(tmp_path, SIB)
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: False)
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


def _stage(repo: Path, *, sibling_recorded: bool) -> bytes:
    tree = _body(x_1=OWN_LINE, **{f"x_{LINES}": SIB_LINE})
    if sibling_recorded:
        _print(repo, SIB, _body(**{f"x_{LINES}": SIB_LINE}), 100.0, 99.0)
    _print(repo, RUN, _body(x_1=OWN_LINE), 201.0, 200.0)
    (repo / SHARED).write_text(tree, encoding="utf-8", newline="\n")
    return (repo / SHARED).read_bytes()


def test_the_fixture_diff_is_coarse() -> None:
    head = [f"{line}\n".encode() for line in _body().splitlines()]
    tree = [f"{line}\n".encode() for line in _body(x_1=OWN_LINE, **{f"x_{LINES}": SIB_LINE}).splitlines()]
    assert rhc.exceeds_match_bound(head, tree)


def test_a_halted_siblings_recorded_blob_lets_review_prep_freeze_only_the_own_hunk(repo: Path) -> None:
    before = _stage(repo, sibling_recorded=True)

    reply = _prep(repo)

    assert not reply.get("error"), reply
    slices = reply["slices"]
    assert [path for review_slice in slices for path in review_slice["files"]] == [SHARED], reply
    frozen = "".join(Path(review_slice["diff_path"]).read_text(encoding="utf-8") for review_slice in slices)
    whole = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    for diff in (frozen, whole):
        assert f"+{OWN_LINE}" in diff, reply
        assert SIB_LINE not in diff, reply
    assert (repo / SHARED).read_bytes() == before


def test_a_hunk_no_run_recorded_stays_with_the_declaring_run_and_reaches_the_reviewer(repo: Path) -> None:
    before = _stage(repo, sibling_recorded=False)

    reply = _prep(repo)

    assert not reply.get("error"), reply
    diff = Path(reply["slices"][0]["diff_path"]).read_text(encoding="utf-8")
    assert OWN_LINE in diff and SIB_LINE in diff
    assert (repo / SHARED).read_bytes() == before
