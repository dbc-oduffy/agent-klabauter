"""own_delta_union: every recorded write of a run's attempts, imaged as HEAD plus only the run's change."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, own_edit_journal, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.refire_own_delta_union import (
    SOURCE_EVICTED,
    SOURCE_JOURNAL,
    SOURCE_KEPT,
    SOURCE_PRINT,
    SOURCE_WITHHELD,
    own_delta_union,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261211T000000-aaaaaa"
PRED = "ask-20261210T000000-bbbbbb"
PEER = "ask-20261211T000001-cccccc"
SHARED = "src/shared.py"
NEW = "src/new_mod.py"
SEEN = "src/new_seen.py"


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
    """HEAD holds SHARED as line1..10; RUN's base is that commit and RUN resumed PRED, both halted."""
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
        _record(root, rid, "manifest.json", {"rows": [], "write_baseline": {}})
    for rid in (RUN, PRED):
        _record(root, rid, "halted.json", {"status": "halted", "run_base_sha": base})
    _record(root, RUN, "run.json", {"resumed_from": PRED})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: ())
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda root: {})
    return root


def test_a_path_only_in_a_prior_attempts_kept_json_is_named_kept(repo: Path) -> None:
    _put(repo, NEW, b"a = 1\n")
    _record(repo, PRED, "kept.json", {"chunks": {"C0": {"paths": {NEW: _blob(repo, b"a = 1\n")}}}})

    got = own_delta_union(repo, RUN)

    entry = got.paths[NEW]
    assert (entry.source, entry.run_id, entry.image) == (SOURCE_KEPT, PRED, b"a = 1\n")
    assert not got.refused and not got.unreadable


def test_a_path_only_in_withheld_own_delta_is_named_withheld_and_imaged_over_head(repo: Path) -> None:
    own = _text({8: "OWN"})
    _put(repo, SHARED, own)
    _record(repo, RUN, WITHHELD_OWN_DELTA_FILE, {"paths": {SHARED: {"blob": _blob(repo, own)}}})

    got = own_delta_union(repo, RUN)

    assert (got.paths[SHARED].source, got.paths[SHARED].image) == (SOURCE_WITHHELD, own)


def test_an_evicted_path_with_its_worktree_file_absent_takes_the_recorded_blob(repo: Path) -> None:
    body = b"def m():\n    return 1\n"
    _record(repo, RUN, "evicted.json", {NEW: {"blob": _blob(repo, body)}})
    assert not (repo / NEW).exists()

    got = own_delta_union(repo, RUN)

    entry = got.paths[NEW]
    assert (entry.source, entry.image, entry.blob) == (SOURCE_EVICTED, body, _blob(repo, body))


def test_an_evicted_tracked_path_with_no_withheld_delta_is_refused_by_name(repo: Path) -> None:
    (repo / SHARED).unlink()
    _record(repo, RUN, "evicted.json", {SHARED: {"blob": _blob(repo, _text({3: "OWN"}))}})

    got = own_delta_union(repo, RUN)

    assert SHARED not in got.paths
    assert SHARED in got.refused and got.refused[SHARED].image is None and got.refused[SHARED].reason


def test_an_evicted_tracked_path_with_a_withheld_delta_takes_the_withheld_blob(repo: Path) -> None:
    own = _text({3: "OWN"})
    (repo / SHARED).unlink()
    _record(repo, RUN, "evicted.json", {SHARED: {"blob": _blob(repo, _text({3: "OWN", 9: "PEER"}))}})
    _record(repo, RUN, WITHHELD_OWN_DELTA_FILE, {"paths": {SHARED: {"blob": _blob(repo, own)}}})

    got = own_delta_union(repo, RUN)

    assert got.paths[SHARED].image == own


def test_a_path_only_in_a_prior_attempts_own_edit_journal_is_named_journal(repo: Path) -> None:
    _put(repo, SHARED, _text({8: "OWN"}))
    own_edit_journal.append(record_dir(repo, PRED), SHARED, "edit", "line8", "OWN")

    got = own_delta_union(repo, PRED)

    assert (got.paths[SHARED].source, got.paths[SHARED].image) == (SOURCE_JOURNAL, _text({8: "OWN"}))


def test_a_path_only_in_the_current_attempts_write_prints_is_named_write_print(repo: Path) -> None:
    _put(repo, SEEN, b"seen = 1\n")
    run_write_prints.record(repo, RUN, [SEEN])

    got = own_delta_union(repo, RUN)

    assert (got.paths[SEEN].source, got.paths[SEEN].image) == (SOURCE_PRINT, b"seen = 1\n")


def test_a_path_a_peer_claims_a_hunk_in_images_to_head_plus_only_the_runs_hunk(repo: Path, monkeypatch) -> None:
    both = _text({2: "PEER", 8: "OWN"})
    _put(repo, SHARED, both)
    own_edit_journal.append(record_dir(repo, PRED), SHARED, "edit", "line8", "OWN")
    own_edit_journal.append(record_dir(repo, PEER), SHARED, "edit", "line2", "PEER")
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: tuple(r for r in (PEER,) if r != exclude_run_id)
    )

    got = own_delta_union(repo, RUN)

    assert got.paths[SHARED].image == _text({8: "OWN"})
    assert b"PEER" not in got.paths[SHARED].image


def test_a_peer_overlapping_path_is_refused_with_its_reason_never_carried_whole(repo: Path, monkeypatch) -> None:
    both = _text({5: "SHARED EDIT"})
    _put(repo, SHARED, both)
    _record(repo, RUN, WITHHELD_OWN_DELTA_FILE, {"paths": {SHARED: {"blob": _blob(repo, both)}}})
    _put(repo, f"{RECORD_DIR_ROOT}/{PEER}/write_prints.json", json.dumps({SHARED: _blob(repo, both)}).encode())
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: tuple(r for r in (PEER,) if r != exclude_run_id)
    )

    got = own_delta_union(repo, RUN)

    assert SHARED not in got.paths
    assert "peer" in got.refused[SHARED].reason and got.refused[SHARED].image is None


def test_the_runs_own_record_outranks_a_predecessors_for_the_same_path(repo: Path) -> None:
    _put(repo, NEW, b"b = 2\n")
    _record(repo, PRED, "kept.json", {"chunks": {"C0": {"paths": {NEW: _blob(repo, b"a = 1\n")}}}})
    _record(repo, RUN, "evicted.json", {NEW: {"blob": _blob(repo, b"b = 2\n")}})

    entry = own_delta_union(repo, RUN).paths[NEW]

    assert (entry.run_id, entry.source, entry.image) == (RUN, SOURCE_EVICTED, b"b = 2\n")


def test_an_unreadable_kept_record_is_named_and_credits_no_path(repo: Path) -> None:
    _put(repo, NEW, b"a = 1\n")
    _put(repo, f"{RECORD_DIR_ROOT}/{PRED}/kept.json", b"[not an object")
    _record(repo, RUN, "kept.json", {"chunks": {}})

    got = own_delta_union(repo, RUN)

    assert any("kept.json" in item for item in got.unreadable)
    assert NEW not in got.paths and NEW not in got.refused


def test_a_scratch_path_and_an_unnamed_path_drop(repo: Path) -> None:
    _put(repo, "scratch/x.py", b"x = 1\n")
    _put(repo, "src/peer_untracked.py", b"peer\n")
    _record(repo, RUN, "kept.json", {"chunks": {"C0": {"paths": {"scratch/x.py": _blob(repo, b"x = 1\n")}}}})

    got = own_delta_union(repo, RUN)

    assert not got.paths and not got.refused


def _git_spawns_for(repo: Path, count: int, monkeypatch) -> int:
    paths = {f"src/many_{count}_{i}.py": f"v = {i}\n".encode() for i in range(count)}
    for rel, data in paths.items():
        _put(repo, rel, data)
    _record(repo, PRED, "kept.json", {"chunks": {"C0": {"paths": {rel: _blob(repo, d) for rel, d in paths.items()}}}})
    calls: list = []
    real_run = subprocess.run

    def counting(argv, *a, **kw):
        if argv and Path(str(argv[0])).name in ("git", "git.exe"):
            calls.append(list(argv))
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "run", counting)
    got = own_delta_union(repo, RUN)
    monkeypatch.setattr(subprocess, "run", real_run)
    assert set(paths) <= set(got.paths)
    return len(calls)


def test_the_git_spawn_count_is_independent_of_the_number_of_union_paths(repo: Path, monkeypatch) -> None:
    few = _git_spawns_for(repo, 2, monkeypatch)
    many = _git_spawns_for(repo, 12, monkeypatch)

    assert few == many


def test_no_run_id_names_nothing(repo: Path) -> None:
    got = own_delta_union(repo, "")

    assert not got.paths and not got.refused and not got.unreadable
