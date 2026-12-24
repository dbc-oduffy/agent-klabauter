"""review.prep freezes only the run's own hunks of a declared shared file beside a live or halted peer.

Every test drives ``rp._handler`` with the real ``foreign_halted_withheld`` scan (unpatched): the peer is a
recent run dir whose records name the file, with no halted-withheld entry. Order between two runs that both
printed a block comes from ``print_log.jsonl``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261130T100000-aaaaaa"
PEER = "ask-20261130T100001-bbbbbb"
SESSION = "sess-own"
SHARED = "pkg/shared.py"
LINES = 200
OWN_LINE = "x_50 = 'OWN'"
PEER_LINE = "x_110 = 'PEER'"
LOOSE_LINE = "x_150 = 'LOOSE'"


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
        (tmp_path / rel).write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _declare(tmp_path, RUN)
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: rid == PEER)
    return tmp_path


def _tree(repo: Path, text: str) -> None:
    (repo / SHARED).write_text(text, encoding="utf-8")


def _prep(repo: Path, **extra) -> dict:
    return rp._handler(
        {
            "run_id": RUN,
            "base": _git(repo, "rev-parse", "HEAD").strip(),
            "worktree": True,
            "plan_path": "docs/plans/p.md",
            "session_id": SESSION,
            **extra,
        },
        repo,
    )


def _frozen(reply: dict) -> str:
    return "".join(Path(s["diff_path"]).read_text(encoding="utf-8") for s in reply["slices"])


def _shared(reply: dict) -> list:
    return sorted((h["outcome"], h["owner"]) for h in reply["shared_hunks"] if h["path"] == SHARED)


def _both_printed(repo: Path, peer_at: float, peer_window, own_at: float, own_window) -> str:
    tree = _body(x_50=OWN_LINE, x_110=PEER_LINE)
    _print(repo, PEER, _body(x_110=PEER_LINE), peer_at, peer_window)
    _print(repo, RUN, tree, own_at, own_window)
    _tree(repo, tree)
    return tree


def test_a_live_peer_printing_first_leaves_only_the_run_own_hunk_frozen(repo: Path) -> None:
    _both_printed(repo, 100.0, 99.0, 201.0, 200.0)

    for _fire in ("first", "refire"):
        reply = _prep(repo)

        assert reply["error"] is None, (_fire, reply)
        assert [f for s in reply["slices"] for f in s["files"]] == [SHARED], _fire
        assert f"+{OWN_LINE}" in _frozen(reply), _fire
        assert PEER_LINE not in _frozen(reply), _fire
        assert PEER_LINE not in Path(reply["whole_diff_path"]).read_text(encoding="utf-8"), _fire
        assert _shared(reply) == [("narrowed", PEER)], _fire
        assert SHARED not in reply["foreign_claims"], _fire


def test_a_peer_that_is_not_live_is_narrowed_the_same_way(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: False)
    _both_printed(repo, 100.0, 99.0, 201.0, 200.0)

    reply = _prep(repo)

    assert PEER_LINE not in _frozen(reply)
    assert f"+{OWN_LINE}" in _frozen(reply)
    assert _shared(reply) == [("narrowed", PEER)]


def test_the_run_printing_first_keeps_the_shared_hunk_frozen(repo: Path) -> None:
    _both_printed(repo, 201.0, 200.0, 100.0, 99.0)

    reply = _prep(repo)

    assert f"+{OWN_LINE}" in _frozen(reply)
    assert f"+{PEER_LINE}" in _frozen(reply)
    assert _shared(reply) == []


def test_a_tie_stays_frozen_and_is_named_ambiguous(repo: Path) -> None:
    _both_printed(repo, 100.0, None, 200.0, None)

    reply = _prep(repo)

    assert f"+{OWN_LINE}" in _frozen(reply)
    assert f"+{PEER_LINE}" in _frozen(reply)
    assert _shared(reply) == [("ambiguous", PEER)]
    assert SHARED not in reply["foreign_claims"]


def test_a_file_holding_only_the_peer_hunk_is_dropped_and_named(repo: Path) -> None:
    _print(repo, PEER, _body(x_110=PEER_LINE), 100.0, 99.0)
    _tree(repo, _body(x_110=PEER_LINE))

    reply = _prep(repo)

    assert SHARED in reply["error"] and PEER in reply["error"] and "every hunk" in reply["error"], reply
    assert reply["slices"] == []
    assert _shared(reply) == [("dropped", PEER)]
    assert SHARED not in reply["foreign_claims"]
    assert reply["unfrozen_paths"] == [SHARED]


@pytest.mark.parametrize("paths", [[], ["../outside.py"]])
def test_no_in_repo_paths_returns_an_empty_diff_skip(repo: Path, paths: list[str]) -> None:
    reply = _prep(repo, run_id=None, paths=paths, slice_prefix="empty-paths")

    assert reply["error"] is None, reply
    assert reply["slices"] == []
    assert reply["verdict"] == rp.EMPTY_DIFF_VERDICT
    assert reply["review_skip"] == {"kind": rp.EMPTY_DIFF_VERDICT, "paths": []}


def test_a_hunk_no_run_printed_beside_a_declaring_live_peer_stays_frozen_and_is_named(repo: Path) -> None:
    _declare(repo, PEER)
    tree = _body(x_50=OWN_LINE, x_150=LOOSE_LINE)
    _print(repo, RUN, _body(x_50=OWN_LINE), 100.0, 99.0)
    _tree(repo, tree)

    reply = _prep(repo)

    assert f"+{OWN_LINE}" in _frozen(reply)
    assert f"+{LOOSE_LINE}" in _frozen(reply)
    assert _shared(reply) == [("unprinted", PEER)]


def test_a_path_no_peer_names_is_neither_narrowed_nor_named(repo: Path) -> None:
    _print(repo, RUN, _body(x_50=OWN_LINE), 100.0, 99.0)
    _tree(repo, _body(x_50=OWN_LINE))

    reply = _prep(repo)

    assert f"+{OWN_LINE}" in _frozen(reply)
    assert reply["shared_hunks"] == []


def test_a_caller_supplied_live_runs_still_narrows_the_shared_file(repo: Path) -> None:
    _both_printed(repo, 100.0, 99.0, 201.0, 200.0)

    reply = _prep(repo, live_runs={"some-other-run": {"withheld": ["elsewhere.py"]}})

    assert PEER_LINE not in _frozen(reply)
    assert f"+{OWN_LINE}" in _frozen(reply)
    assert _shared(reply) == [("narrowed", PEER)]


def test_a_peer_record_that_moves_the_view_recomputes_a_stored_reply(repo: Path) -> None:
    _both_printed(repo, 100.0, 99.0, 201.0, 200.0)
    first = _prep(repo)
    assert PEER_LINE not in _frozen(first)

    record_dir(repo, PEER).joinpath("print_log.jsonl").unlink()
    _print(repo, PEER, _body(x_110=PEER_LINE), 300.0, 299.0)
    second = _prep(repo)

    assert f"+{PEER_LINE}" in _frozen(second), "the declared bytes did not move, the peer's order did"
    assert _shared(second) == []


def test_an_unchanged_attribution_serves_the_stored_reply(repo: Path) -> None:
    _both_printed(repo, 100.0, 99.0, 201.0, 200.0)
    first = _prep(repo)

    second = _prep(repo)

    assert second["sidecar_path"] == first["sidecar_path"]
    assert second["shared_hunks"] == first["shared_hunks"] == [
        {"path": SHARED, "owner": PEER, "outcome": "narrowed"}
    ]
    stored = rp.stored_reply_for_run(repo, SESSION, _git(repo, "rev-parse", "HEAD").strip(), run_key=RUN)
    assert stored is not None and stored["shared_hunks"] == first["shared_hunks"]


def test_review_only_range_mode_never_narrows(repo: Path) -> None:
    _both_printed(repo, 100.0, 99.0, 201.0, 200.0)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "both")
    base = _git(repo, "rev-parse", "HEAD~1").strip()

    reply = rp._handler(
        {
            "run_id": RUN, "base": base, "head": _git(repo, "rev-parse", "HEAD").strip(),
            "plan_path": "docs/plans/p.md", "session_id": SESSION,
        },
        repo,
    )

    assert reply["shared_hunks"] == []


def test_a_hunk_of_the_run_own_resume_lineage_is_frozen_as_its_own(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "run_lineage", lambda root, rid: frozenset({rid, PEER}))
    _print(repo, PEER, _body(x_110=PEER_LINE), 100.0, 99.0)
    _tree(repo, _body(x_110=PEER_LINE))

    reply = _prep(repo)

    assert reply["error"] is None, reply
    assert [f for s in reply["slices"] for f in s["files"]] == [SHARED]
    assert f"+{PEER_LINE}" in _frozen(reply)
    assert _shared(reply) == []
