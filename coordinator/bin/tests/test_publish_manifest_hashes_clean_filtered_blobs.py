"""The expected-manifest promises the blob `git add` stores: an `eol=crlf` path's CRLF bytes are
clean-filtered to LF, so the manifest must hash the LF bytes or the land's tree gate refuses it.

Run: python -m pytest coordinator/bin/tests/test_publish_manifest_hashes_clean_filtered_blobs.py -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_publish_stamp_names_the_copied_tree as base  # noqa: E402
from test_publish_writes_expected_manifest_spawns import _MANIFEST_REL, _dest_repo, _git, _write  # noqa: E402

pytestmark = [pytest.mark.spawns_process]

publish = base.publish
_CMD = b"@echo off\r\nexit /b 0\r\n"


def _attributed_dest(tmp_path: Path) -> Path:
    dest = _dest_repo(tmp_path)
    (dest / ".gitattributes").write_bytes(b"*.cmd text eol=crlf\n*.raw -text\n")
    _git(dest, "add", ".gitattributes")
    _git(dest, "commit", "-m", "attrs")
    return dest


def _added_blob(dest: Path, rel: str, data: bytes) -> str:
    (dest / rel).write_bytes(data)
    _git(dest, "add", "--", rel)
    return _git(dest, "ls-files", "-s", "--", rel).split()[1]


def test_manifest_promises_the_clean_filtered_blob(tmp_path):
    dest = _attributed_dest(tmp_path)
    survivors = {"bin/x.cmd": _write("bin/x.cmd", _CMD), "y.raw": _write("y.raw", b"a\r\nb\r\n")}

    raw = publish._expected_manifest_bytes(
        dest, survivors, [], base._PINNED, head_paths=publish._head_tree_blob_shas(dest)
    )
    paths = json.loads(raw)["paths"]

    (dest / "bin").mkdir()
    assert paths["bin/x.cmd"] == _added_blob(dest, "bin/x.cmd", _CMD)
    assert paths["y.raw"] == _added_blob(dest, "y.raw", b"a\r\nb\r\n")
    assert _MANIFEST_REL not in paths


def test_unchanged_crlf_file_is_not_a_survivor(tmp_path):
    dest = _attributed_dest(tmp_path)
    (dest / "x.cmd").write_bytes(_CMD)
    _git(dest, "add", "x.cmd")
    _git(dest, "commit", "-m", "cmd")
    staged = tmp_path / "staged-x.cmd"
    staged.write_bytes(_CMD)

    survivors, _ = publish._surviving_writes(dest, {"x.cmd": staged}, [])

    assert survivors == {}
