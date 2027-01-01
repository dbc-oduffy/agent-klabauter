"""derive_own_delta: a refire's later own write print supersedes the withheld pin, a peer's hunk never rides."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.testing import git_setup
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, own_delta_live, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261210T000000-abcdef"
PEER = "ask-20261210T000001-bbbbbb"
SHARED = "src/shared.py"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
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


def _pin(root: Path, image: bytes) -> None:
    sha = write_object(resolve_git_common_dir(root), b"blob", image)
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/{WITHHELD_OWN_DELTA_FILE}", json.dumps({"paths": {SHARED: {"blob": sha}}}).encode())


def _print(root: Path, data: bytes) -> None:
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/write_prints.json", json.dumps({SHARED: blob_sha(data)}).encode())


def _whole_write(root: Path, data: bytes) -> None:
    own_edit_journal.append(record_dir(root, RUN), SHARED, "write", "", data.decode("utf-8"))


def _stage(root: Path, data: bytes | None) -> None:
    """Snapshot the stage-time bytes of SHARED (None: a snapshot silent on the path)."""
    rd = root / RECORD_DIR_ROOT / RUN
    pre = {}
    if data is not None:
        sha = blob_sha(data)
        (rd / "stage-dirt-blobs").mkdir(parents=True, exist_ok=True)
        (rd / "stage-dirt-blobs" / sha).write_bytes(data)
        pre[SHARED] = sha
    (rd / "stage-dirt.json").write_text(json.dumps({"marker_ns": 1, "pre_stage": pre, "schema": 3}), encoding="utf-8")


def _kin_print(root: Path, data: bytes) -> None:
    kin = "warp-20261210T000000-aaaaaa"
    _put(root, f"{RECORD_DIR_ROOT}/{kin}/write_prints.json", json.dumps({SHARED: blob_sha(data)}).encode())
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/run.json", json.dumps({"resumed_from": kin}).encode())


def _derive(root: Path):
    return own_delta_live.derive_own_delta(root, RUN, [SHARED])[SHARED]


def test_a_later_own_print_of_the_worktree_supersedes_the_stale_pin(repo: Path) -> None:
    _pin(repo, _text({8: "OWN"}))
    _stage(repo, _text({8: "OWN"}))
    newer = _text({5: "OWN2", 8: "OWN"})
    _put(repo, SHARED, newer)
    _print(repo, newer)
    _whole_write(repo, newer)

    got = _derive(repo)

    assert got.image == newer


def test_a_print_after_an_edit_does_not_supersede_the_pin(repo: Path) -> None:
    _pin(repo, _text({8: "OWN"}))
    _stage(repo, _text({8: "OWN"}))
    newer = _text({5: "OWN2", 8: "OWN"})
    _put(repo, SHARED, newer)
    _print(repo, newer)

    got = _derive(repo)

    assert got.image == _text({8: "OWN"})


def test_without_a_print_of_the_worktree_the_stale_pin_stands(repo: Path) -> None:
    _pin(repo, _text({8: "OWN"}))
    _put(repo, SHARED, _text({5: "OWN2", 8: "OWN"}))
    _print(repo, _text({8: "OWN"}))

    got = _derive(repo)

    assert (got.source, got.image) == (own_delta_live.SOURCE_RECORDED, _text({8: "OWN"}))


def test_a_peer_claimed_hunk_in_the_printed_worktree_never_rides_the_image(repo: Path) -> None:
    _pin(repo, _text({8: "OWN"}))
    _stage(repo, _text({8: "OWN"}))
    newer = _text({2: "PEER", 5: "OWN2", 8: "OWN"})
    _put(repo, SHARED, newer)
    _print(repo, newer)
    own_edit_journal.append(record_dir(repo, PEER), SHARED, "edit", "line2", "PEER")

    got = _derive(repo)

    assert got.image == _text({8: "OWN"})


def test_a_peer_hunk_over_the_pinned_block_still_refuses(repo: Path) -> None:
    _pin(repo, _text({8: "OWN"}))
    newer = _text({5: "OWN2", 8: "OWN"})
    _put(repo, SHARED, newer)
    _print(repo, newer)
    own_edit_journal.append(record_dir(repo, PEER), SHARED, "edit", "line8", "OWN")

    got = _derive(repo)

    assert got.image is None and PEER in got.reason


def test_an_unclaimed_foreign_hunk_present_at_stage_leaves_the_pin_standing(repo: Path) -> None:
    _pin(repo, _text({8: "OWN"}))
    _stage(repo, _text({3: "FOREIGN", 8: "OWN"}))
    newer = _text({3: "FOREIGN", 5: "OWN2", 8: "OWN"})
    _put(repo, SHARED, newer)
    _print(repo, newer)

    got = _derive(repo)

    assert (got.source, got.image) == (own_delta_live.SOURCE_RECORDED, _text({8: "OWN"}))


def test_a_snapshot_silent_on_the_path_leaves_the_pin_standing(repo: Path) -> None:
    _pin(repo, _text({8: "OWN"}))
    _stage(repo, None)
    newer = _text({5: "OWN2", 8: "OWN"})
    _put(repo, SHARED, newer)
    _print(repo, newer)

    assert _derive(repo).source == own_delta_live.SOURCE_RECORDED


def test_stage_bytes_a_lineage_run_printed_let_the_later_print_supersede(repo: Path) -> None:
    _pin(repo, _text({8: "OWN"}))
    earlier = _text({4: "KIN", 8: "OWN"})
    _stage(repo, earlier)
    _kin_print(repo, earlier)
    newer = _text({4: "KIN", 5: "OWN2", 8: "OWN"})
    _put(repo, SHARED, newer)
    _print(repo, newer)
    _whole_write(repo, newer)

    assert _derive(repo).image == newer


def test_stage_bytes_a_lineage_run_printed_do_not_let_a_print_after_an_edit_supersede(repo: Path) -> None:
    _pin(repo, _text({8: "OWN"}))
    earlier = _text({4: "KIN", 8: "OWN"})
    _stage(repo, earlier)
    _kin_print(repo, earlier)
    newer = _text({4: "KIN", 5: "OWN2", 8: "OWN"})
    _put(repo, SHARED, newer)
    _print(repo, newer)

    assert _derive(repo).image == _text({8: "OWN"})
