"""percolate-round refuses an unusable door prebuilt before any row syncs; an older stamp passes.

Run: python -m pytest coordinator/bin/tests/test_publish_door_prebuilt_preflight.py -q
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_publish_round_door_stamp import publish

ROUND_STAMP = "sha:round0000"
STALE_STAMP = "sha:stale1111"


class _RowSyncReached(Exception):
    pass


def _prebuilt_dir(tmp_path: Path, stamp: str) -> "tuple[Path, str]":
    union = tmp_path / "union"
    for image_rel in publish._DOOR_IMAGE_RELS:
        image = f"image {image_rel}".encode()
        (union / image_rel).parent.mkdir(parents=True, exist_ok=True)
        (union / image_rel).write_bytes(image)
        record = {"engine_stamp": stamp, "image_sha256": hashlib.sha256(image).hexdigest(), "sources": {}}
        (union / f"{image_rel}.provenance.json").write_text(json.dumps(record))
    out = tmp_path / "prebuilt"
    digest = publish._write_door_prebuilt(out, lambda rel: (union / rel).read_bytes())
    return out, digest


@pytest.fixture
def round_main(monkeypatch, tmp_path):
    """Drives `_main` through the --door-prebuilt branch up to the first row-sync seam."""
    engine_row = SimpleNamespace(
        name="engine", source_dir=tmp_path / publish._CLOSURE_PACKAGE_NAME, dest_dir=tmp_path / "dest"
    )
    row_sync_calls: list[str] = []
    (tmp_path / "setup").mkdir()
    identity = tmp_path / "setup" / ".percolate-identity"
    identity.write_text(
        'PERSONAL_EXPECTED_PATTERNS=(\n)\nPERSONAL_REVIEW_PATTERNS=(\n  "somepattern"\n)\nPERSONAL_ALLOW_TOKENS=(\n)\n',
        encoding="utf-8",
    )
    identity.chmod(0o600)

    def reached(*_a, **_k):
        row_sync_calls.append("reached")
        raise _RowSyncReached

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(publish, "_resolve_round_commit", lambda root, ref: "a" * 40)
    monkeypatch.setattr(publish, "_BOOTSTRAP_DONE", True)
    monkeypatch.setattr(publish, "_resolve_percolate_root_and_rung", lambda **kw: (tmp_path, "test-rung"))
    monkeypatch.setattr(publish, "_committed_portable_targets_file", lambda setup_dir: None)
    monkeypatch.setattr(publish, "raw_dest_sigil_by_name", lambda *a, **k: {})
    monkeypatch.setattr(publish, "_load_rows", lambda *a, **k: ["engine|x"])
    monkeypatch.setattr(publish, "parse_target_row", lambda row: engine_row)
    monkeypatch.setattr(publish, "_resolve_target_source_ref", lambda *a, **k: {})
    monkeypatch.setattr(publish, "_assert_klabauter_parity_group_ordering", lambda rows: True)
    monkeypatch.setattr(publish, "locate_percolate_store", lambda setup_dir: tmp_path / "store")
    monkeypatch.setattr(publish, "_import_agent_klabauter_percolate", lambda: object())
    monkeypatch.setattr(publish, "assert_percolate_store_ready", lambda mod, path: object())
    monkeypatch.setattr(publish, "_engine_accepts_written_paths", lambda mod: True)
    monkeypatch.setattr(publish, "_seed_published_engine_pin", lambda *a, **k: None)
    monkeypatch.setattr(publish, "_contributing_roots", lambda row: [])
    monkeypatch.setattr(publish, "_round_pin_source_sha", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(publish, "_scoped_engine_stamp_sha", lambda root, pin, out=None: ROUND_STAMP[len("sha:"):])
    monkeypatch.setattr(publish, "preflight_version_surfaces", reached)
    monkeypatch.setattr(publish, "_run_round", reached)

    def run(prebuilt: "tuple[Path, str]"):
        directory, digest = prebuilt
        argv = ["--source-ref", "a" * 40, "--door-prebuilt", str(directory), "--door-prebuilt-sha256", digest]
        try:
            code = publish._main(argv)
        except _RowSyncReached:
            code = "row-sync"
        return code, row_sync_calls

    return run


def test_a_prebuilt_attesting_an_older_stamp_proceeds_to_row_sync(round_main, tmp_path, capsys):
    code, row_sync_calls = round_main(_prebuilt_dir(tmp_path, STALE_STAMP))

    assert code == "row-sync"
    assert row_sync_calls == ["reached"]
    assert "refused" not in capsys.readouterr().err


@pytest.mark.parametrize("fault", ["image", "stamp"])
def test_an_unusable_prebuilt_refuses_before_any_row_runs(round_main, tmp_path, capsys, fault):
    directory, _ = _prebuilt_dir(tmp_path, STALE_STAMP)
    if fault == "image":
        (directory / "door-w.exe").write_bytes(b"substituted")
        expected = "door-w.exe: image is missing or differs"
    else:
        (directory / "door-w.exe.provenance.json").write_text("{}")
        expected = "door-w.exe.provenance.json: missing, unreadable or records no engine stamp"
    digest = publish._write_door_prebuilt(directory, lambda rel: (directory / Path(rel).name).read_bytes())

    code, row_sync_calls = round_main((directory, digest))

    assert code == 1
    assert row_sync_calls == []
    err = capsys.readouterr().err
    assert expected in err
    assert publish._DOOR_PREBUILT_PRODUCER in err


def test_a_matching_prebuilt_proceeds_to_row_sync(round_main, tmp_path, capsys):
    code, row_sync_calls = round_main(_prebuilt_dir(tmp_path, ROUND_STAMP))

    assert code == "row-sync"
    assert row_sync_calls == ["reached"]
    assert "refused" not in capsys.readouterr().err


def test_a_round_with_no_engine_row_is_left_to_the_end_of_round_check():
    other = SimpleNamespace(name="other", source_dir=Path("elsewhere"))
    assert publish._door_prebuilt_preflight_refusal({}, {"other": other}, [], {}) is None
