"""derive_own_delta replays a journal on the run's recorded base and rebases onto HEAD, keeping foreign stage-time hunks out."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, own_delta_live, own_edit_journal
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261210T000000-abcdef"
PATH = "src/shared.py"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _text(edits: dict | None = None) -> bytes:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11)).encode("utf-8")


def _put(root: Path, rel: str, data: bytes) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _snapshot(root: Path, data: bytes) -> None:
    rdir = root / RECORD_DIR_ROOT / RUN
    sha = snap._blob_sha(data)
    (rdir / snap.PRE_STAGE_BLOB_DIR).mkdir(parents=True, exist_ok=True)
    (rdir / snap.PRE_STAGE_BLOB_DIR / sha).write_bytes(data)
    (rdir / snap.SNAPSHOT_FILE).write_text(json.dumps({"schema": snap._SCHEMA, "pre_stage": {PATH: sha}}), encoding="utf-8")


def _make_repo(tmp_path: Path, monkeypatch, with_base: bool = True) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / ".git" / "info" / "exclude").write_text("state/warp/\n.coordinator-local/\n", encoding="utf-8")
    _put(root, PATH, _text())
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", "base"], root)
    if with_base:
        base = _git(["rev-parse", "HEAD"], root)
        _put(root, f"{RECORD_DIR_ROOT}/{RUN}/halted.json", json.dumps({"status": "halted", "run_base_sha": base}).encode())
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"rows": [], "write_baseline": {}}).encode())
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda r, path, *, exclude_run_id: ())
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda r: {})
    return root


def _edit(root: Path, old: str, new: str) -> None:
    own_edit_journal.append(record_dir(root, RUN), PATH, "edit", old, new)


def _derive(root: Path):
    return own_delta_live.derive_own_delta(root, RUN, [PATH], declared=[PATH])[PATH]


def test_a_foreign_hunk_present_at_stage_time_is_not_swept_into_the_image(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, monkeypatch)
    _snapshot(root, _text({2: "FOREIGN"}))
    _put(root, PATH, _text({2: "FOREIGN", 8: "OWN"}))
    _edit(root, "line8", "OWN")

    got = _derive(root)

    assert got.source == own_delta_live.SOURCE_JOURNAL
    assert got.image == _text({8: "OWN"})


def test_a_journal_whose_old_text_is_only_in_the_dirty_tree_keeps_the_file_with_only_the_own_hunk(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, monkeypatch)
    _snapshot(root, _text({6: "FCTX6"}))
    _put(root, PATH, _text({6: "FCTX6", 7: "OWN7"}))
    _edit(root, "FCTX6\nline7", "FCTX6\nOWN7")

    got = _derive(root)

    assert got.image == _text({7: "OWN7"})


def test_no_recorded_base_keeps_the_head_replay(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, monkeypatch, with_base=False)
    _put(root, PATH, _text({2: "FOREIGN", 8: "OWN"}))
    _edit(root, "line8", "OWN")

    got = _derive(root)

    assert got.image == _text({2: "FOREIGN", 8: "OWN"})


def test_a_head_change_since_the_base_that_collides_with_the_own_hunk_is_refused_not_head_replayed(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, monkeypatch)
    _put(root, PATH, _text({8: "HEADCHG"}))
    _git(["commit", "-q", "-am", "head moves"], root)
    _put(root, PATH, _text({2: "FOREIGN", 8: "OWN"}))
    _snapshot(root, _text({2: "FOREIGN"}))
    _edit(root, "line8", "OWN")

    got = _derive(root)

    assert got.image is None
    assert "collides with HEAD" in got.reason


def test_a_head_change_since_the_base_elsewhere_is_carried_with_the_own_hunk(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, monkeypatch)
    _put(root, PATH, _text({3: "HEADCHG"}))
    _git(["commit", "-q", "-am", "head moves"], root)
    _snapshot(root, _text({2: "FOREIGN"}))
    _put(root, PATH, _text({2: "FOREIGN", 3: "HEADCHG", 8: "OWN"}))
    _edit(root, "line8", "OWN")

    got = _derive(root)

    assert got.image == _text({3: "HEADCHG", 8: "OWN"})
