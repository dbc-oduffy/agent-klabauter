"""A run's own docs/delivery note HEAD holds is already landed, never own_delta_missing; a product file is still named."""
from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runDeliveryNote"
NOTE = "docs/delivery/2026-12-15-run.md"
PRODUCT = "t/engine_symbols.py"
OLD = "v1\n"
HEAD_BYTES = "v2 halt record\n"
STALE = "v3 stale print\n"


def _blob(root, text):
    out = subprocess.run(
        ["git", "-C", str(root), "hash-object", "-w", "--stdin"],
        input=text.encode(), check=True, capture_output=True, **no_console_creationflags(),
    )
    return out.stdout.decode().strip()


def _world(tmp_path, paths, *, commit):
    """HEAD holds HEAD_BYTES at each of `commit`; the run's write print for every path in `paths` is STALE."""
    root, _ = _repo(tmp_path)
    for rel in commit:
        _write(root, rel, OLD)
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base", "--allow-empty")
    for rel in commit:
        _write(root, rel, HEAD_BYTES)
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "halt record", "--allow-empty")
    rec = record_dir(root, RUN)
    rec.mkdir(parents=True, exist_ok=True)
    stale = _blob(root, STALE)
    (rec / "write_prints.json").write_text(json.dumps({rel: stale for rel in paths}), encoding="utf-8")
    return root


def _dest(tmp_path, paths):
    dest = tmp_path / "dest"
    for rel in paths:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_bytes(HEAD_BYTES.encode())
    return dest


def test_a_delivery_note_head_holds_is_landed_while_a_product_file_is_still_named(tmp_path):
    both = [NOTE, PRODUCT]
    root = _world(tmp_path, both, commit=both)
    dest = _dest(tmp_path, both)

    assert cov._own_paths_split(root, dest, RUN) == ([PRODUCT], [NOTE])
    assert cov.own_paths_missing(root, dest, RUN) == [PRODUCT]


def test_a_delivery_note_head_does_not_hold_and_the_mirror_lacks_is_still_missing(tmp_path):
    root = _world(tmp_path, [NOTE], commit=[PRODUCT])

    assert cov.own_paths_missing(root, tmp_path / "dest", RUN) == [NOTE]
