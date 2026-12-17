"""The review overlay's own delta consumes the refire own-delta union: a zero-change refire still overlays the prior attempts' own work."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, own_edit_journal, refire_own_delta_union
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261211T000000-aaaaaa"
PRED = "ask-20261210T000000-bbbbbb"
PEER = "ask-20261211T000001-cccccc"
SHARED = "src/shared.py"
MOD = "src/m.py"
TEST = "tests/test_m.py"
MOD_SRC = b"VALUE = 7\n"
TEST_SRC = b"from src.m import VALUE\n\n\ndef test_value():\n    assert VALUE == 7\n"


def _git(args, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()


def _text(edits: dict | None = None) -> bytes:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11)).encode("utf-8")


def _put(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _blob(root: Path, data: bytes) -> str:
    return write_object(resolve_git_common_dir(root), b"blob", data)


def _record(root: Path, rid: str, name: str, doc: object) -> None:
    _put(root, f"{RECORD_DIR_ROOT}/{rid}/{name}", json.dumps(doc).encode())


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    """HEAD holds SHARED; RUN resumed the halted PRED; the manifest declares no path, so the overlay's own delta is the union alone."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / ".git" / "info" / "exclude").write_text("state/warp/\n.coordinator-local/\n", encoding="utf-8")
    _put(root, SHARED, _text())
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", "base"], root)
    base = _git(["rev-parse", "HEAD"], root)
    for rid in (RUN, PRED, PEER):
        _record(root, rid, "manifest.json", {"rows": [], "write_baseline": {}, "review_declared_paths": []})
    for rid in (RUN, PRED):
        _record(root, rid, "halted.json", {"status": "halted", "run_base_sha": base})
    _record(root, RUN, "run.json", {"resumed_from": PRED})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: ())
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda root: {})
    return root


def test_a_zero_change_refire_overlays_the_evicted_module_with_its_union_image(repo: Path) -> None:
    _record(repo, PRED, "evicted.json", {MOD: {"blob": _blob(repo, MOD_SRC)}})
    _put(repo, TEST, TEST_SRC)
    _record(repo, PRED, "kept.json", {"chunks": {"C0": {"paths": {TEST: _blob(repo, TEST_SRC)}}}})
    assert not (repo / MOD).exists()

    paths, overrides, excluded = cov.own_delta_detail(repo, RUN, [])

    assert MOD in paths and TEST in paths
    assert overrides[MOD] == MOD_SRC
    assert TEST not in overrides
    assert not excluded


def test_a_path_only_a_prior_attempts_journal_names_is_in_the_own_delta(repo: Path) -> None:
    _put(repo, SHARED, _text({8: "OWN"}))
    own_edit_journal.append(record_dir(repo, PRED), SHARED, "edit", "line8", "OWN")

    paths, overrides, _excluded = cov.own_delta_detail(repo, RUN, [])

    assert SHARED in paths
    assert overrides.get(SHARED, _text({8: "OWN"})) == _text({8: "OWN"})


def test_a_union_path_the_worktree_already_differs_on_keeps_its_worktree_bytes(repo: Path) -> None:
    _put(repo, MOD, b"VALUE = 8\n")
    _record(repo, PRED, "kept.json", {"chunks": {"C0": {"paths": {MOD: _blob(repo, MOD_SRC)}}}})

    paths, overrides, _excluded = cov.own_delta_detail(repo, RUN, [])

    assert MOD in paths and MOD not in overrides


def test_a_refused_union_path_is_named_in_excluded_with_its_reason(repo: Path) -> None:
    (repo / SHARED).unlink()
    _record(repo, RUN, "evicted.json", {SHARED: {"blob": _blob(repo, _text({3: "OWN"}))}})

    paths, overrides, excluded = cov.own_delta_detail(repo, RUN, [])

    assert excluded[SHARED][0].startswith("refused: ") and len(excluded[SHARED][0]) > len("refused: ")


def test_a_peer_hunk_in_a_shared_path_stays_out_of_the_overlay_image(repo: Path, monkeypatch) -> None:
    _put(repo, SHARED, _text({2: "PEER", 8: "OWN"}))
    own_edit_journal.append(record_dir(repo, PRED), SHARED, "edit", "line8", "OWN")
    own_edit_journal.append(record_dir(repo, PEER), SHARED, "edit", "line2", "PEER")
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: tuple(r for r in (PEER,) if r != exclude_run_id)
    )

    _paths, overrides, _excluded = cov.own_delta_detail(repo, RUN, [])

    assert overrides[SHARED] == _text({8: "OWN"})


def test_own_untracked_writes_names_a_new_module_only_a_prior_attempt_wrote(repo: Path) -> None:
    _put(repo, MOD, MOD_SRC)
    _record(repo, PRED, "kept.json", {"chunks": {"C0": {"paths": {MOD: _blob(repo, MOD_SRC)}}}})

    assert cov.own_untracked_writes(repo, RUN, _git(["rev-parse", "HEAD"], repo)) == [MOD]


def test_own_credit_includes_a_union_path(repo: Path) -> None:
    _put(repo, MOD, MOD_SRC)
    _record(repo, PRED, "kept.json", {"chunks": {"C0": {"paths": {MOD: _blob(repo, MOD_SRC)}}}})

    assert MOD in cov._own_credit(repo, RUN)


def test_the_union_is_imaged_once_inside_a_verify_scope_and_fresh_outside_one(repo: Path, monkeypatch) -> None:
    calls: list = []
    real = refire_own_delta_union.own_delta_union

    def counted(root, run_id):
        calls.append(run_id)
        return real(root, run_id)

    monkeypatch.setattr(refire_own_delta_union, "own_delta_union", counted)

    @cov._union_scoped
    def scoped() -> None:
        cov._refire_union(repo, RUN)
        cov._refire_union(repo, RUN)
        cov._own_credit(repo, RUN)

    scoped()
    assert calls == [RUN]
    cov._refire_union(repo, RUN)
    cov._refire_union(repo, RUN)
    assert calls == [RUN, RUN, RUN]


def test_union_memo_is_cleared_between_invocations_and_isolated_per_thread():
    import threading

    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    seen = []

    @cov._union_scoped
    def inner():
        memo = cov._UNION_MEMO.get()
        memo["k"] = 1
        return memo

    @cov._union_scoped
    def outer():
        first = cov._UNION_MEMO.get()
        assert inner() is first
        assert cov._UNION_MEMO.get() is first
        out = []
        t = threading.Thread(target=lambda: out.append(cov._UNION_MEMO.get()))
        t.start()
        t.join()
        seen.append(out[0])
        return first

    first = outer()
    assert cov._UNION_MEMO.get() is None
    assert seen == [None]
    assert outer() is not first
