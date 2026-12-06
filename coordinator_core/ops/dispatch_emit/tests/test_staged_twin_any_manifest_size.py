"""Staging a run manifest of any size leaves a twin and part readers each under the Workflow runner cap.

The fixture is the preserved 934084-byte manifest of run e9481e-0725e6, whose staging halted on the twin's over-cap refusal.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import nested_run_contract as nrc
from coordinator_core.benchmarks.ask_script_bytes_probe import HALTED_SCRIPT_BYTES
from coordinator_core.ops.dispatch_emit import reply_sidecar

_FIXTURE = Path(__file__).parent / "fixtures" / "manifest_e9481e_0725e6.json.gz"
_CAP = 524288
_RUN_ID = "warp-2026-12-01-any-manifest-size-aaaaaa-20261201T000000-bbbbbb"
_MANIFEST_REL = f"state/warp/{_RUN_ID}/manifest.json"
_BIG_KEY_BYTES = 10_000
_HALTED_SCRIPT_BYTES = HALTED_SCRIPT_BYTES


def _fixture_raw() -> bytes:
    return gzip.decompress(_FIXTURE.read_bytes())


def _scaled(raw: bytes, factor: int) -> bytes:
    """The manifest with every key over `_BIG_KEY_BYTES` repeated `factor` times, in canonical form."""
    manifest = json.loads(raw)
    for key, value in list(manifest.items()):
        if len(json.dumps(value)) < _BIG_KEY_BYTES:
            continue
        if isinstance(value, list):
            manifest[key] = value * factor
        elif isinstance(value, dict):
            manifest[key] = {f"{n}/{k}": v for n in range(factor) for k, v in value.items()}
    return reply_sidecar.canonical_json(manifest).encode("ascii")


def _stage(root: Path, raw: bytes) -> tuple[str | None, list[Path]]:
    """Stage `raw` beside a run script of the halted run's size; return the twin path and every part reader written."""
    script = root / "scratch" / "warp" / f"{_RUN_ID}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    filler = "".join(f"// {n:06d} " + "x" * 80 + "\n" for n in range(_HALTED_SCRIPT_BYTES // 90))
    script.write_text(f"export const meta = {{ name: 'x' }}\n{filler}{nrc.STAGED_INLINE_SLOT}\nreturn 1;\n", encoding="utf-8")
    target = root / _MANIFEST_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    twin_rel = reply_sidecar._ensure_twin(root, _MANIFEST_REL, raw)
    readers = sorted((root / reply_sidecar.READER_ROOT).glob("*.js")) if (root / reply_sidecar.READER_ROOT).is_dir() else []
    return twin_rel, readers


def test_the_part_reader_root_the_twin_writes_is_the_one_the_launcher_validates():
    assert nrc.STAGED_PART_ROOT == reply_sidecar.READER_ROOT


def test_fixture_is_the_934084_byte_halting_manifest():
    raw = _fixture_raw()
    assert len(raw) == 934084
    assert {"write_baseline", "wave_test_targets", "rows", "review_declared_paths", "review_code_paths"} <= set(json.loads(raw))


@pytest.mark.parametrize("factor", [1, 3], ids=["0725e6-as-preserved", "3x-synthetic"])
def test_twin_and_every_part_reader_are_under_the_runner_cap(tmp_path, factor):
    raw = _fixture_raw() if factor == 1 else _scaled(_fixture_raw(), factor)
    if factor > 1:
        assert len(raw) > 2 * 934084
    try:
        twin_rel, readers = _stage(tmp_path, raw)
    except reply_sidecar.StagedTwinOverCapError as exc:
        raise AssertionError(f"staging a {len(raw)}-byte manifest refused over the cap: {exc}") from None
    assert twin_rel is not None
    assert len((tmp_path / twin_rel).read_bytes()) < _CAP
    assert readers, "an over-cap manifest must be carried as part readers"
    assert all(len(p.read_bytes()) < _CAP for p in readers)
