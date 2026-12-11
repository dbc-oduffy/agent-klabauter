"""derive_own_delta subtracts peer runs' claimed hunks before the baseline merge and the recorded accept."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, own_delta_live, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261210T000000-abcdef"
PEER = "ask-20261210T000001-bbbbbb"
SHARED = "src/shared.py"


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


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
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
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/halted.json", json.dumps({"status": "halted", "run_base_sha": base}).encode())
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"rows": [], "write_baseline": {}}).encode())
    (root / RECORD_DIR_ROOT / PEER).mkdir(parents=True)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda r, path, *, exclude_run_id: (PEER,))
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda r: {})
    return root


def _baseline(root: Path, pre: bytes) -> None:
    sha = write_object(resolve_git_common_dir(root), b"blob", pre)
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"write_baseline": {SHARED: sha}}).encode())


def _peer_edit(root: Path, old: str, new: str) -> None:
    own_edit_journal.append(record_dir(root, PEER), SHARED, "edit", old, new)


def _derive(root: Path):
    return own_delta_live.derive_own_delta(root, RUN, [SHARED])[SHARED]


def test_a_bash_only_write_derives_the_runs_hunk_and_excludes_a_peers_journaled_hunk(repo: Path) -> None:
    _baseline(repo, _text({5: "PRE"}))
    _put(repo, SHARED, _text({2: "PEER", 5: "PRE", 8: "OWN"}))
    _peer_edit(repo, "line2", "PEER")

    got = _derive(repo)

    assert got.source == own_delta_live.SOURCE_BASELINE
    assert got.image == _text({8: "OWN"})


def test_a_peer_hunk_overlapping_the_runs_own_refuses_and_names_the_peer(repo: Path) -> None:
    _baseline(repo, _text({5: "PRE"}))
    _put(repo, SHARED, _text({5: "PRE", 7: "OWN", 8: "PEER"}))
    _peer_edit(repo, "line8", "PEER")

    got = _derive(repo)

    assert got.image is None
    assert PEER in got.reason and "overlaps" in got.reason


def test_a_recorded_blob_whose_added_block_overlaps_a_peer_span_is_refused(repo: Path) -> None:
    recorded = _text({8: "OWN"})
    sha = write_object(resolve_git_common_dir(repo), b"blob", recorded)
    _put(repo, f"{RECORD_DIR_ROOT}/{RUN}/{WITHHELD_OWN_DELTA_FILE}", json.dumps({"paths": {SHARED: {"blob": sha}}}).encode())
    _put(repo, SHARED, _text({8: "OWN"}))
    _peer_edit(repo, "line8", "OWN")

    got = _derive(repo)

    assert got.image is None
    assert PEER in got.reason


def test_a_recorded_blob_clear_of_the_peer_span_is_still_accepted(repo: Path) -> None:
    recorded = _text({8: "OWN"})
    sha = write_object(resolve_git_common_dir(repo), b"blob", recorded)
    _put(repo, f"{RECORD_DIR_ROOT}/{RUN}/{WITHHELD_OWN_DELTA_FILE}", json.dumps({"paths": {SHARED: {"blob": sha}}}).encode())
    _put(repo, SHARED, _text({2: "PEER", 8: "OWN"}))
    _peer_edit(repo, "line2", "PEER")

    got = _derive(repo)

    assert (got.source, got.image) == (own_delta_live.SOURCE_RECORDED, recorded)


def test_a_corrupt_peer_journal_refuses_the_baseline_rule(repo: Path) -> None:
    _baseline(repo, _text({5: "PRE"}))
    _put(repo, SHARED, _text({2: "PEER", 5: "PRE", 8: "OWN"}))
    _put(repo, f"{RECORD_DIR_ROOT}/{PEER}/{own_edit_journal.journal_path(record_dir(repo, PEER)).name}", b"not json\n")

    got = _derive(repo)

    assert got.image is None
    assert PEER in got.reason and "unreadable" in got.reason


def test_a_peer_hunk_already_in_the_write_baseline_does_not_refuse_the_runs_own_hunk(repo: Path) -> None:
    _baseline(repo, _text({2: "PEER"}))
    _put(repo, SHARED, _text({2: "PEER", 8: "OWN"}))
    _peer_edit(repo, "line2", "PEER")

    got = _derive(repo)

    assert got.source == own_delta_live.SOURCE_BASELINE
    assert got.image == _text({8: "OWN"})


def test_derive_with_a_peer_present_spawns_no_process(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _baseline(repo, _text({5: "PRE"}))
    _put(repo, SHARED, _text({2: "PEER", 5: "PRE", 8: "OWN"}))
    _peer_edit(repo, "line2", "PEER")

    def no_spawn(*a, **k):
        raise AssertionError("spawned a process")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)

    assert _derive(repo).image == _text({8: "OWN"})


def test_a_peer_deletion_still_absent_from_the_worktree_refuses_and_names_the_peer(repo: Path) -> None:
    _baseline(repo, _text({5: "PRE"}))
    _put(repo, SHARED, _text({5: "PRE", 8: "OWN"}).replace(b"line2\n", b""))
    _peer_edit(repo, "line2\n", "")

    got = _derive(repo)

    assert got.image is None
    assert PEER in got.reason and "deleted" in got.reason


def test_a_peer_deletion_whose_text_is_back_in_the_worktree_does_not_refuse(repo: Path) -> None:
    _baseline(repo, _text({5: "PRE"}))
    _put(repo, SHARED, _text({5: "PRE", 8: "OWN"}))
    _peer_edit(repo, "line2\n", "")

    got = _derive(repo)

    assert got.image == _text({8: "OWN"})
