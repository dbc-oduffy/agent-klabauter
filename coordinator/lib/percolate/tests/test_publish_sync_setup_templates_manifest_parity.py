"""Parity of the setup-templates manifest with what `publish_sync.sync_mirror` ships.

Drives the real sync from a scratch source tree into a scratch mirror and asserts
that every path in the manifest's three lists (read through the loader
`install/substrate.py` uses) exists under the synced `coordinator/templates/setup`
tree, and that the synced manifest copy lists nothing the synced tree lacks.

The source tree is synthetic: it carries the live manifest verbatim plus one file per
listed path. The mirror is pre-seeded with a stale manifest copy that still lists a
file the source dropped, so a sync that failed to carry the manifest forward fails here.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_REPO_ROOT = Path(__file__).resolve().parents[4]
_COORDINATOR_LIB = Path(__file__).resolve().parents[2]
for _p in (str(_COORDINATOR_LIB), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from coordinator_core.install.setup_template_manifest import (  # noqa: E402
    _load_setup_template_manifest,
)
from percolate import publish_sync  # noqa: E402
from percolate.ignore import PercolateIgnoreMatcher  # noqa: E402

_MANIFEST_REL = Path("coordinator") / "lib" / "setup-templates-manifest.py"
_TEMPLATES_REL = Path("coordinator") / "templates" / "setup"
_STALE_ENTRY = "percolate-hooks/percolate-store.yaml"


def _listed(root: Path) -> list[str]:
    files, exec_files, hook_files = _load_setup_template_manifest(root)
    return [*files, *exec_files, *hook_files]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _live_manifest() -> str:
    return (_REPO_ROOT / _MANIFEST_REL).read_text(encoding="utf-8")


def _build_source(src: Path) -> list[str]:
    _write(src / _MANIFEST_REL, _live_manifest())
    listed = _listed(src)
    for rel in listed:
        _write(src / _TEMPLATES_REL / rel, f"payload {rel}\n")
    return listed


def _seed_stale_mirror(dst: Path) -> None:
    _write(dst / _MANIFEST_REL, _live_manifest().rstrip() + f'\n# stale\nSETUP_TEMPLATE_HOOK_FILES.append("{_STALE_ENTRY}")\n')
    _write(dst / _TEMPLATES_REL / _STALE_ENTRY, "stale\n")


def _missing(dst: Path) -> list[str]:
    return [rel for rel in _listed(dst) if not (dst / _TEMPLATES_REL / rel).is_file()]


def _sync(src: Path, dst: Path, ignore=None) -> None:
    publish_sync.sync_mirror(src, dst, ignore or PercolateIgnoreMatcher([]), False)


def test_every_manifest_listed_file_reaches_the_mirror(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    listed = _build_source(src)
    assert listed, "live manifest lists nothing"
    _seed_stale_mirror(dst)

    _sync(src, dst)

    assert _missing(dst) == []
    for rel in listed:
        assert (dst / _TEMPLATES_REL / rel).read_text(encoding="utf-8") == f"payload {rel}\n"


def test_synced_manifest_copy_carries_no_stale_entry(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _build_source(src)
    _seed_stale_mirror(dst)
    assert _STALE_ENTRY in _listed(dst)

    _sync(src, dst)

    assert _STALE_ENTRY not in _listed(dst)
    assert not (dst / _TEMPLATES_REL / _STALE_ENTRY).exists()
    assert (dst / _MANIFEST_REL).read_bytes() == (src / _MANIFEST_REL).read_bytes()


def test_parity_check_fails_when_a_listed_file_is_withheld(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    listed = _build_source(src)
    withheld = listed[0]

    _sync(src, dst, PercolateIgnoreMatcher([f"coordinator/templates/setup/{withheld}"]))

    assert _missing(dst) == [withheld]


def test_real_coordinator_bin_publish_carries_the_repo_key_waivers_file(tmp_path):
    waivers = "repo-key-literal-waivers.json"
    src_bin = _REPO_ROOT / "coordinator" / "bin"
    assert (src_bin / waivers).is_file()
    ignore = publish_sync.load_ignore(src_bin / ".percolate-ignore")
    dst = tmp_path / "dst"

    _sync(src_bin, dst, ignore)

    assert (dst / waivers).read_bytes() == (src_bin / waivers).read_bytes()
