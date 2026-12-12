"""derive_own_delta: a run's own image per path from base, journal and the live tree."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object, write_object
from coordinator_core.ops.dispatch_emit import own_delta_live, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261210T000000-abcdef"
SHARED = "src/shared.py"
NEW = "src/new_file.py"


def _git(args, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _text(edits: dict | None = None) -> bytes:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11)).encode("utf-8")


def _put(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _commit(root: Path, message: str) -> str:
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", message], root)
    return _git(["rev-parse", "HEAD"], root)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """HEAD holds SHARED as line1..10; the run's base is that commit and its record dir names it."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / ".git" / "info" / "exclude").write_text("state/warp/\n.coordinator-local/\n", encoding="utf-8")
    _put(root, SHARED, _text())
    base = _commit(root, "base")
    rdir = root / RECORD_DIR_ROOT / RUN
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/halted.json", json.dumps({"status": "halted", "run_base_sha": base}).encode())
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"rows": [], "write_baseline": {}}).encode())
    assert record_dir(root, RUN) == rdir
    return root


def _journal(root: Path, path: str, kind: str, old: str, new: str, **kw) -> None:
    own_edit_journal.append(record_dir(root, RUN), path, kind, old, new, **kw)


def _derive(root: Path, *paths: str) -> dict:
    return own_delta_live.derive_own_delta(root, RUN, list(paths))


def test_a_base_absent_file_the_review_fix_leg_wrote_is_the_runs_whole_image(repo: Path) -> None:
    _put(repo, NEW, b"a = 1\nb = 2\n")
    _journal(repo, NEW, "write", "", "a = 1\n")
    _journal(repo, NEW, "edit", "a = 1", "a = 1\nb = 2")
    _commit(repo, "peer lands something unrelated")

    got = _derive(repo, NEW)[NEW]

    assert (got.source, got.image, got.reason) == (own_delta_live.SOURCE_NEW_FILE, b"a = 1\nb = 2\n", "")


def test_a_base_absent_file_with_no_journal_entry_is_still_the_runs_own(repo: Path) -> None:
    _put(repo, NEW, b"x = 1\n")

    got = _derive(repo, NEW)[NEW]

    assert got.source == own_delta_live.SOURCE_NEW_FILE and got.image == b"x = 1\n"


def test_a_base_absent_path_the_caller_does_not_name_is_not_in_the_result(repo: Path) -> None:
    _put(repo, NEW, b"peer file\n")
    _put(repo, "src/peer_untracked.py", b"peer\n")

    got = _derive(repo, SHARED)

    assert set(got) == {SHARED}


def test_a_crlf_new_file_derives_the_lf_image(repo: Path) -> None:
    _put(repo, NEW, b"a = 1\r\nb = 2\r\n")

    assert _derive(repo, NEW)[NEW].image == b"a = 1\nb = 2\n"


def test_a_crlf_worktree_over_a_journaled_edit_derives_an_lf_image_without_peer_hunks(repo: Path) -> None:
    _put(repo, SHARED, _text({2: "PEER", 8: "OWN"}).replace(b"\n", b"\r\n"))
    _journal(repo, SHARED, "edit", "line8", "OWN")

    got = _derive(repo, SHARED)[SHARED]

    assert got.source == own_delta_live.SOURCE_JOURNAL
    assert got.image == _text({8: "OWN"})


def test_an_unjournaled_bash_rewrite_of_a_journaled_block_wins_with_the_worktree_bytes(repo: Path) -> None:
    _put(repo, SHARED, _text({2: "PEER", 8: "BASHED"}))
    _journal(repo, SHARED, "edit", "line8", "OWN")

    got = _derive(repo, SHARED)[SHARED]

    assert got.image == _text({8: "BASHED"})


def test_a_journaled_edit_the_worktree_no_longer_holds_is_dropped(repo: Path) -> None:
    _put(repo, SHARED, _text({8: "OWN"}))
    _journal(repo, SHARED, "edit", "line8", "OWN")
    _journal(repo, SHARED, "edit", "line3", "REJECTED")

    assert _derive(repo, SHARED)[SHARED].image == _text({8: "OWN"})


def test_a_whole_file_write_derives_the_replayed_journal_never_a_peers_later_hunk_in_the_shared_file(repo: Path) -> None:
    _journal(repo, SHARED, "write", "", _text({8: "OWN"}).decode())
    _journal(repo, SHARED, "edit", "OWN", "FIXED")
    _put(repo, SHARED, _text({3: "PEER_LATER", 8: "FIXED"}))

    got = _derive(repo, SHARED)[SHARED]

    assert got.source == own_delta_live.SOURCE_JOURNAL
    assert got.image == _text({8: "FIXED"})


def test_a_path_present_at_base_with_no_journal_baseline_or_record_has_no_own_delta(repo: Path) -> None:
    _put(repo, SHARED, _text({2: "PEER"}))

    got = _derive(repo, SHARED)[SHARED]

    assert got.image is None and got.reason


def test_the_baseline_pre_to_post_merge_names_the_runs_hunk_over_a_moved_head(repo: Path) -> None:
    pre = _text({2: "PEER"})
    common = resolve_git_common_dir(repo)
    pre_sha = write_object(common, b"blob", pre)
    _put(repo, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"write_baseline": {SHARED: pre_sha}}).encode())
    _put(repo, SHARED, _text({2: "PEER", 8: "OWN"}))

    got = _derive(repo, SHARED)[SHARED]

    assert got.source == own_delta_live.SOURCE_BASELINE
    assert got.image == _text({8: "OWN"})


def test_a_baseline_equal_to_head_names_no_own_hunk(repo: Path) -> None:
    pre_sha = write_object(resolve_git_common_dir(repo), b"blob", _text())
    _put(repo, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"write_baseline": {SHARED: pre_sha}}).encode())
    _put(repo, SHARED, _text({2: "PEER"}))

    assert _derive(repo, SHARED)[SHARED].image is None


def _record_blob(root: Path, path: str, image: bytes) -> None:
    sha = write_object(resolve_git_common_dir(root), b"blob", image)
    doc = {"paths": {path: {"blob": sha}}}
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/{WITHHELD_OWN_DELTA_FILE}", json.dumps(doc).encode())


def test_a_recorded_blob_is_used_only_while_its_added_lines_are_in_the_worktree(repo: Path) -> None:
    recorded = _text({8: "OWN"})
    _record_blob(repo, SHARED, recorded)
    _put(repo, SHARED, _text({2: "PEER", 8: "OWN"}))

    held = _derive(repo, SHARED)[SHARED]
    _put(repo, SHARED, _text({2: "PEER", 8: "REWRITTEN"}))
    stale = _derive(repo, SHARED)[SHARED]

    assert (held.source, held.image) == (own_delta_live.SOURCE_RECORDED, recorded)
    assert stale.image is None and "recorded" in stale.reason


def test_own_blob_is_the_written_object_of_the_image_and_none_without_one(repo: Path) -> None:
    _put(repo, NEW, b"a = 1\n")
    _put(repo, SHARED, _text({2: "PEER"}))

    sha = own_delta_live.own_blob(repo, RUN, NEW)

    assert read_object(resolve_git_common_dir(repo), sha) == ("blob", b"a = 1\n")
    assert own_delta_live.own_blob(repo, RUN, SHARED) is None


def test_derive_spawns_no_process_and_never_raises_for_an_unsafe_run_id(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(repo, NEW, b"a = 1\n")

    def no_spawn(*a, **k):
        raise AssertionError("spawned a process")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)

    ok = _derive(repo, NEW, SHARED)
    bad = own_delta_live.derive_own_delta(repo, "../escape", [NEW])

    assert ok[NEW].image == b"a = 1\n"
    assert bad[NEW].image is None or isinstance(bad[NEW], own_delta_live.OwnDelta)


def test_an_empty_path_set_derives_nothing(repo: Path) -> None:
    assert _derive(repo) == {}


PEER = "ask-20261210T000001-bbbbbb"


def _derive_declared(root: Path, *paths: str) -> dict:
    return own_delta_live.derive_own_delta(root, RUN, list(paths), declared=list(paths))


def _manifest(root: Path, **doc) -> None:
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps(doc).encode())


def _blob(root: Path, data: bytes) -> str:
    return write_object(resolve_git_common_dir(root), b"blob", data)


def test_a_declared_path_present_at_base_derives_the_base_to_worktree_hunk(repo: Path) -> None:
    _put(repo, SHARED, _text({8: "OWN"}))

    got = _derive_declared(repo, SHARED)[SHARED]

    assert (got.source, got.image, got.reason) == (own_delta_live.SOURCE_BASE_DIFF, _text({8: "OWN"}), "")


def test_the_same_path_without_declared_still_names_no_own_delta(repo: Path) -> None:
    _put(repo, SHARED, _text({8: "OWN"}))

    got = _derive(repo, SHARED)[SHARED]

    assert got.image is None and got.source != own_delta_live.SOURCE_BASE_DIFF


def test_a_declared_paths_crlf_worktree_derives_the_lf_image(repo: Path) -> None:
    _put(repo, SHARED, _text({8: "OWN"}).replace(b"\n", b"\r\n"))

    got = _derive_declared(repo, SHARED)[SHARED]

    assert (got.source, got.image) == (own_delta_live.SOURCE_BASE_DIFF, _text({8: "OWN"}))


def test_a_peer_claimed_span_is_absent_from_the_base_diff_image(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses

    (repo / RECORD_DIR_ROOT / PEER).mkdir(parents=True)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda r, path, *, exclude_run_id: (PEER,))
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda r: {})
    own_edit_journal.append(record_dir(repo, PEER), SHARED, "edit", "line2", "PEER")
    _put(repo, SHARED, _text({2: "PEER", 8: "OWN"}))

    got = _derive_declared(repo, SHARED)[SHARED]

    assert (got.source, got.image) == (own_delta_live.SOURCE_BASE_DIFF, _text({8: "OWN"}))


def test_a_resumed_legs_baseline_equal_to_the_worktree_still_derives_the_earlier_hunk(repo: Path) -> None:
    worktree = _text({8: "OWN"})
    _put(repo, SHARED, worktree)
    _manifest(repo, write_baseline={SHARED: _blob(repo, worktree)})

    declared = _derive_declared(repo, SHARED)[SHARED]
    undeclared = _derive(repo, SHARED)[SHARED]

    assert (declared.source, declared.image) == (own_delta_live.SOURCE_BASE_DIFF, worktree)
    assert undeclared.image == _text()


def test_dirt_the_path_carried_when_the_chain_began_is_absent_from_the_base_diff_image(repo: Path) -> None:
    dirt = _blob(repo, _text({2: "DIRT"}))
    _manifest(repo, write_baseline={SHARED: dirt}, foreign_at_baseline={SHARED: dirt})
    _put(repo, SHARED, _text({2: "DIRT"}))
    untouched = _derive_declared(repo, SHARED)[SHARED]
    _put(repo, SHARED, _text({2: "DIRT", 8: "OWN"}))

    written = _derive_declared(repo, SHARED)[SHARED]

    assert untouched.source != own_delta_live.SOURCE_BASE_DIFF and b"DIRT" not in (untouched.image or b"")
    assert (written.source, written.image) == (own_delta_live.SOURCE_BASE_DIFF, _text({8: "OWN"}))


def test_an_unreadable_chain_start_record_refuses_the_base_diff_image(repo: Path) -> None:
    _put(repo, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", b"{not json")
    _put(repo, SHARED, _text({8: "OWN"}))

    got = _derive_declared(repo, SHARED)[SHARED]

    assert got.image is None and "first stage record" in got.reason


def test_a_head_that_moved_past_the_run_base_keeps_its_change_and_adds_only_the_run_hunk(repo: Path) -> None:
    _put(repo, SHARED, _text({5: "COMMITTED"}))
    _commit(repo, "peer lands a change elsewhere in the file")
    _put(repo, SHARED, _text({5: "COMMITTED", 8: "OWN"}))

    got = _derive_declared(repo, SHARED)[SHARED]

    assert (got.source, got.image) == (own_delta_live.SOURCE_BASE_DIFF, _text({5: "COMMITTED", 8: "OWN"}))
