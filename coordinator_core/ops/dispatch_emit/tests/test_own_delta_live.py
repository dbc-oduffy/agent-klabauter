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


@pytest.mark.parametrize("autocrlf, image", [("true", b"a = 1\nb = 2\n"), ("false", b"a = 1\r\nb = 2\r\n")])
def test_a_crlf_new_file_derives_the_image_git_add_stores(repo: Path, autocrlf: str, image: bytes) -> None:
    _git(["config", "core.autocrlf", autocrlf], repo)
    _put(repo, NEW, b"a = 1\r\nb = 2\r\n")

    assert _derive(repo, NEW)[NEW].image == image


def test_a_crlf_worktree_over_a_journaled_edit_derives_an_lf_image_without_peer_hunks(repo: Path) -> None:
    _put(repo, SHARED, _text({2: "PEER", 8: "OWN"}).replace(b"\n", b"\r\n"))
    _journal(repo, SHARED, "edit", "line8", "OWN")

    got = _derive(repo, SHARED)[SHARED]

    assert got.source == own_delta_live.SOURCE_JOURNAL
    assert got.image == _text({8: "OWN"})


def test_an_unjournaled_bash_rewrite_of_a_journaled_block_is_not_taken(repo: Path) -> None:
    _put(repo, SHARED, _text({2: "PEER", 8: "BASHED"}))
    _journal(repo, SHARED, "edit", "line8", "OWN")

    got = _derive(repo, SHARED)[SHARED]

    assert got.image == _text({8: "OWN"})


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


def test_a_whole_file_write_older_than_a_commit_keeps_the_lines_that_commit_added(repo: Path) -> None:
    _journal(repo, SHARED, "write", "", _text({8: "OWN"}).decode())
    _put(repo, SHARED, _text({2: "PEER"}))
    _commit(repo, "a peer lands line 2 after the run's write")
    _put(repo, SHARED, _text({2: "PEER", 8: "OWN"}))

    got = _derive(repo, SHARED)[SHARED]

    assert (got.image, got.reason) == (_text({2: "PEER", 8: "OWN"}), "")


def test_a_whole_file_write_that_collides_with_a_later_commit_has_no_image(repo: Path) -> None:
    _journal(repo, SHARED, "write", "", "run\n")
    _put(repo, SHARED, _text({2: "PEER"}))
    _commit(repo, "a peer lands line 2 after the run's write")
    _put(repo, SHARED, _text({2: "PEER", 8: "LATER"}))

    got = _derive(repo, SHARED)[SHARED]

    assert got.image is None
    assert "older than a commit" in got.reason


def test_a_whole_file_write_that_deletes_a_line_still_deletes_it(repo: Path) -> None:
    cut = _text().replace(b"line5\n", b"")
    _journal(repo, SHARED, "write", "", cut.decode())
    _put(repo, SHARED, cut + b"peer tail\n")

    assert _derive(repo, SHARED)[SHARED].image == cut


def test_a_live_siblings_recut_refuses_a_write_older_than_a_commit(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_blobs

    _journal(repo, SHARED, "write", "", _text().decode())
    _put(repo, SHARED, _text() + b"PEER\n")
    _commit(repo, "a peer appends a line after the run's write")
    entry = (0o100644, _git(["rev-parse", f"HEAD:{SHARED}"], repo))

    image = land_blobs._own_image(repo, resolve_git_common_dir(repo), RUN, SHARED, entry, _text() + b"PEER\nMORE\n")

    assert image is None


def test_a_journal_that_does_not_replay_never_images_the_path_as_head(repo: Path) -> None:
    for line in ("FIRST", "SECOND"):
        _journal(repo, SHARED, "write", "", _text({8: line}).decode(), agent_id="codex")
    _put(repo, SHARED, _text({8: "THIRD"}))

    got = _derive(repo, SHARED)[SHARED]

    assert got.image is None and got.reason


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


def _over_a_foreign_line(root: Path, worktree: bytes, **foreign: str) -> None:
    """A foreign line stood uncommitted above line 2 at the run's start; the run's journal rewrites both into one."""
    before = _text({2: "PEER\nline2", **{int(k[1:]): v for k, v in foreign.items()}})
    pre_sha = write_object(resolve_git_common_dir(root), b"blob", before)
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"write_baseline": {SHARED: pre_sha}}).encode())
    _journal(root, SHARED, "edit", "PEER\nline2\n", "OWN\n")
    _put(root, SHARED, worktree)


def test_a_foreign_line_the_run_wrote_over_leaves_the_runs_line(repo: Path) -> None:
    _over_a_foreign_line(repo, _text({2: "OWN"}))

    assert _derive(repo, SHARED)[SHARED].image == _text({2: "OWN"})


def test_a_line_nobody_recorded_beside_the_rewritten_one_leaves_no_image(repo: Path) -> None:
    _over_a_foreign_line(repo, _text({2: "OWN", 8: "HAND"}))

    assert _derive(repo, SHARED)[SHARED].image is None


def test_a_foreign_line_of_the_baseline_beside_the_rewritten_one_leaves_no_image(repo: Path) -> None:
    _over_a_foreign_line(repo, _text({2: "OWN", 8: "PEER8"}), l8="PEER8")

    assert _derive(repo, SHARED)[SHARED].image is None


def test_a_line_somebody_else_deleted_before_the_run_is_not_deleted_by_its_rewrite(repo: Path) -> None:
    _put(repo, SHARED, b"a\nb\nc\n")
    base = _commit(repo, "a b c")
    _put(repo, f"{RECORD_DIR_ROOT}/{RUN}/halted.json", json.dumps({"status": "halted", "run_base_sha": base}).encode())
    pre_sha = write_object(resolve_git_common_dir(repo), b"blob", b"a\nc\n")
    _put(repo, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"write_baseline": {SHARED: pre_sha}}).encode())
    _journal(repo, SHARED, "edit", "a\nc\n", "a\nC\n")
    _put(repo, SHARED, b"a\nC\n")

    assert _derive(repo, SHARED)[SHARED].image is None


def test_a_line_committed_since_the_runs_base_is_never_reverted_by_a_rewrite(repo: Path) -> None:
    _put(repo, SHARED, _text({2: "LATER"}))
    _commit(repo, "later")
    _over_a_foreign_line(repo, _text({2: "OWN"}))

    assert _derive(repo, SHARED)[SHARED].image is None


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


PEER_RUN = "ask-20261210T000001-bbbbbb"


@pytest.fixture
def peers(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses

    (repo / RECORD_DIR_ROOT / PEER_RUN).mkdir(parents=True)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda r, path, *, exclude_run_id: (PEER_RUN,))
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda r: {})
    return repo


def _declared(root: Path) -> dict:
    return own_delta_live.derive_own_delta(root, RUN, [SHARED], declared=[SHARED])


def test_a_declared_path_keeps_an_unjournaled_import_hunk_above_a_journaled_hunk(peers: Path) -> None:
    _put(peers, SHARED, _text({2: "import tempfile", 8: "OWN"}))
    _journal(peers, SHARED, "edit", "line8", "OWN")

    got = _declared(peers)[SHARED]

    assert got.source == own_delta_live.SOURCE_JOURNAL
    assert got.image == _text({2: "import tempfile", 8: "OWN"})
    assert _derive(peers, SHARED)[SHARED].image == _text({8: "OWN"})


def test_a_declared_path_keeps_a_bash_written_main_hunk_over_heads_body(peers: Path) -> None:
    _put(peers, SHARED, _text({3: "ROUTED", 5: "ROUTED2", 8: "OWN"}))
    _journal(peers, SHARED, "edit", "line8", "OWN")

    assert _declared(peers)[SHARED].image == _text({3: "ROUTED", 5: "ROUTED2", 8: "OWN"})


def test_a_declared_path_still_excludes_an_unjournaled_hunk_a_peer_journal_claims(peers: Path) -> None:
    _put(peers, SHARED, _text({2: "PEER", 4: "import tempfile", 8: "OWN"}))
    _journal(peers, SHARED, "edit", "line8", "OWN")
    own_edit_journal.append(record_dir(peers, PEER_RUN), SHARED, "edit", "line2", "PEER")

    got = _declared(peers)[SHARED]

    assert got.image == _text({4: "import tempfile", 8: "OWN"})


def test_a_declared_path_refuses_when_a_peer_claim_is_unreadable(peers: Path) -> None:
    _put(peers, SHARED, _text({2: "import tempfile", 8: "OWN"}))
    _journal(peers, SHARED, "edit", "line8", "OWN")
    (record_dir(peers, PEER_RUN) / own_edit_journal.journal_path(record_dir(peers, PEER_RUN)).name).write_text("not json\n")

    got = _declared(peers)[SHARED]

    assert got.image is None
    assert PEER_RUN in got.reason and "unreadable" in got.reason


def test_a_declared_path_with_no_journal_or_baseline_is_its_worktree_image_minus_peer_hunks(peers: Path) -> None:
    _put(peers, SHARED, _text({2: "PEER", 6: "BASHED"}))
    own_edit_journal.append(record_dir(peers, PEER_RUN), SHARED, "edit", "line2", "PEER")

    got = _declared(peers)[SHARED]

    assert (got.source, got.image) == (own_delta_live.SOURCE_FLOOR, _text({6: "BASHED"}))
    assert _derive(peers, SHARED)[SHARED].image is None


def test_a_declared_path_whose_baseline_equals_head_takes_the_floor(peers: Path) -> None:
    sha = write_object(resolve_git_common_dir(peers), b"blob", _text())
    _put(peers, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"write_baseline": {SHARED: sha}}).encode())
    _put(peers, SHARED, _text({6: "BASHED"}))

    assert _declared(peers)[SHARED].image == _text({6: "BASHED"})
    assert _derive(peers, SHARED)[SHARED].image is None


def test_a_declared_floor_refuses_over_an_unreadable_peer_claim(peers: Path) -> None:
    _put(peers, SHARED, _text({6: "BASHED"}))
    jpath = own_edit_journal.journal_path(record_dir(peers, PEER_RUN))
    jpath.write_text("not json\n")

    got = _declared(peers)[SHARED]

    assert got.image is None and PEER_RUN in got.reason


def test_a_declared_whole_file_write_journal_keeps_its_current_rule(peers: Path) -> None:
    _journal(peers, SHARED, "write", "", _text({8: "OWN"}).decode())
    _put(peers, SHARED, _text({3: "UNJOURNALED", 8: "OWN"}))

    assert _declared(peers)[SHARED].image == _text({8: "OWN"})


def _blob_bytes(root: Path, sha: str) -> bytes:
    """The bytes of blob ``sha`` in ``root``'s object store."""
    return read_object(resolve_git_common_dir(root), sha)[1]


def test_peer_trimmed_blobs_is_the_own_image_where_a_peer_hunk_rides_the_worktree(peers: Path) -> None:
    _put(peers, SHARED, _text({2: "PEER", 6: "BASHED"}))
    own_edit_journal.append(record_dir(peers, PEER_RUN), SHARED, "edit", "line2", "PEER")

    got = own_delta_live.peer_trimmed_blobs(peers, RUN, [SHARED], [SHARED])

    assert set(got) == {SHARED}
    assert _blob_bytes(peers, got[SHARED]) == _text({6: "BASHED"})
    assert own_delta_live.peer_trimmed_blobs(peers, RUN, [SHARED], []) == {}


def test_peer_trimmed_splits_names_the_claiming_peer_and_its_lines(peers: Path) -> None:
    _put(peers, SHARED, _text({2: "PEER", 6: "BASHED"}))
    own_edit_journal.append(record_dir(peers, PEER_RUN), SHARED, "edit", "line2", "PEER")

    got = own_delta_live.peer_trimmed_splits(peers, RUN, [SHARED], [SHARED])

    assert set(got) == {SHARED}
    assert got[SHARED]["owner"] == PEER_RUN and got[SHARED]["lines"] == "2-2"
    assert _blob_bytes(peers, got[SHARED]["blob"]) == _text({6: "BASHED"})
    assert own_delta_live.peer_trimmed_splits(peers, RUN, [SHARED], []) == {}


def test_peer_trimmed_blobs_names_nothing_when_the_image_is_the_worktree(peers: Path) -> None:
    _put(peers, SHARED, _text({6: "BASHED"}))
    _put(peers, NEW, b"a = 1\n")

    assert own_delta_live.peer_trimmed_blobs(peers, RUN, [SHARED, NEW], [SHARED, NEW]) == {}


def test_declared_paths_reads_the_runs_whole_write_set_and_own_blob_defaults_to_it(peers: Path) -> None:
    _put(peers, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"review_declared_paths": [SHARED]}).encode())
    _put(peers, SHARED, _text({2: "PEER", 6: "BASHED"}))
    own_edit_journal.append(record_dir(peers, PEER_RUN), SHARED, "edit", "line2", "PEER")

    assert own_delta_live.declared_paths(peers, RUN) == {SHARED}
    assert _blob_bytes(peers, own_delta_live.own_blob(peers, RUN, SHARED)) == _text({6: "BASHED"})
    assert own_delta_live.declared_paths(peers, "ask-20261210T999999-nonexist") == frozenset()
