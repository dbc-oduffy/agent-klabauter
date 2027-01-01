"""review_prep._own_journal_image replays the run's journal on its recorded base and rebases onto HEAD."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261220T121459-aa11bb"
PATH = "pkg/shared.py"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _text(edits: dict | None = None) -> bytes:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11)).encode("utf-8")


def _snapshot(root: Path, data: bytes) -> None:
    rdir = record_dir(root, RUN)
    sha = snap._blob_sha(data)
    (rdir / snap.PRE_STAGE_BLOB_DIR).mkdir(parents=True, exist_ok=True)
    (rdir / snap.PRE_STAGE_BLOB_DIR / sha).write_bytes(data)
    (rdir / snap.SNAPSHOT_FILE).write_text(json.dumps({"schema": snap._SCHEMA, "pre_stage": {PATH: sha}}), encoding="utf-8")


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / PATH).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / PATH).write_bytes(_text())
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    record_dir(tmp_path, RUN).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _edit(root: Path, old: str, new: str) -> None:
    own_edit_journal.append(record_dir(root, RUN), PATH, "edit", old, new)


def _image(root: Path, tree: bytes):
    return rp._own_journal_image(root, RUN, PATH, _head(root), tree)


def _head(root: Path) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), "show", f"HEAD:{PATH}"], capture_output=True, check=True, **no_console_creationflags()
    ).stdout


def test_a_foreign_hunk_in_the_stage_snapshot_stays_out_of_the_image(tmp_path) -> None:
    root = _repo(tmp_path)
    _snapshot(root, _text({2: "FOREIGN"}))
    _edit(root, "line8", "OWN")

    assert _image(root, _text({2: "FOREIGN", 8: "OWN"})) == _text({8: "OWN"})


def test_a_journal_whose_old_text_is_only_in_the_dirty_tree_still_yields_the_own_hunk(tmp_path) -> None:
    root = _repo(tmp_path)
    _snapshot(root, _text({6: "FCTX6"}))
    _edit(root, "FCTX6\nline7", "FCTX6\nOWN7")

    assert _image(root, _text({6: "FCTX6", 7: "OWN7"})) == _text({7: "OWN7"})


def test_a_head_change_elsewhere_since_the_base_is_carried(tmp_path) -> None:
    root = _repo(tmp_path)
    (root / PATH).write_bytes(_text({3: "HEADCHG"}))
    _git(root, "commit", "-q", "-am", "head moves")
    _snapshot(root, _text({2: "FOREIGN"}))
    _edit(root, "line8", "OWN")

    assert _image(root, _text({2: "FOREIGN", 3: "HEADCHG", 8: "OWN"})) == _text({3: "HEADCHG", 8: "OWN"})


def test_an_own_hunk_that_collides_with_a_head_change_fails_closed(tmp_path) -> None:
    root = _repo(tmp_path)
    (root / PATH).write_bytes(_text({8: "HEADCHG"}))
    _git(root, "commit", "-q", "-am", "head moves")
    _snapshot(root, _text({2: "FOREIGN"}))
    _edit(root, "line8", "OWN")

    assert _image(root, _text({2: "FOREIGN", 8: "OWN"})) is None


def test_no_recorded_base_keeps_the_head_replay(tmp_path) -> None:
    root = _repo(tmp_path)
    _edit(root, "line8", "OWN")

    assert _image(root, _text({2: "FOREIGN", 8: "OWN"})) == _text({8: "OWN"})
