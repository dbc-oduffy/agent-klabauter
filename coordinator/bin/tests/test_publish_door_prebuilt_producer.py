"""The door-prebuilt producer's output is what the consumer accepts.

Run: python -m pytest coordinator/bin/tests/test_publish_door_prebuilt_producer.py -q
"""

from __future__ import annotations

import hashlib
import json

import pytest

from test_publish_round_door_stamp import publish


def _built_union(tmp_path, stamp):
    union = tmp_path / "u"
    for image_rel in publish._DOOR_IMAGE_RELS:
        image = f"image {image_rel}".encode()
        (union / image_rel).parent.mkdir(parents=True, exist_ok=True)
        (union / image_rel).write_bytes(image)
        record = {"engine_stamp": stamp, "image_sha256": hashlib.sha256(image).hexdigest(), "sources": {}}
        (union / f"{image_rel}.provenance.json").write_text(json.dumps(record))
    return union


def test_producer_output_round_trips_through_consumer(tmp_path):
    union = _built_union(tmp_path, "sha:abc")
    out = tmp_path / "out"
    digest = publish._write_door_prebuilt(out, lambda rel: (union / rel).read_bytes())
    prebuilt = publish._read_door_prebuilt(out, digest)
    publish._validate_door_artifact_stamps("sha:abc", prebuilt.get)
    with pytest.raises(RuntimeError, match="does not attest"):
        publish._validate_door_artifact_stamps("sha:other", prebuilt.get)


def test_producer_refuses_a_missing_artifact(tmp_path):
    union = _built_union(tmp_path, "sha:abc")
    (union / publish._DOOR_ARTIFACT_RELS[3]).unlink()
    with pytest.raises(RuntimeError, match="missing"):
        publish._write_door_prebuilt(tmp_path / "out", lambda rel: (union / rel).read_bytes() if (union / rel).is_file() else None)


def test_rebuild_round_door_writes_handoff_and_names_producer_on_failure(tmp_path, monkeypatch, capsys):
    from coordinator_core.install import door_install

    union = _built_union(tmp_path, "sha:abc")
    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", lambda *a, **k: True)
    monkeypatch.setattr(publish, "_DOOR_PREBUILT_OUT", tmp_path / "out")
    ok, _files, _held = publish._rebuild_round_door(tmp_path, union, warm=False, engine_stamp="sha:abc")
    assert ok and "--door-prebuilt-sha256" in capsys.readouterr().out
    digest = hashlib.sha256((tmp_path / "out" / "door-prebuilt.json").read_bytes()).hexdigest()
    publish._validate_door_artifact_stamps("sha:abc", publish._read_door_prebuilt(tmp_path / "out", digest).get)
    monkeypatch.setattr(publish, "_DOOR_PREBUILT_OUT", None)
    ok, *_ = publish._rebuild_round_door(tmp_path, union, warm=False, engine_stamp="sha:zzz")
    assert not ok and "--door-prebuilt-out" in capsys.readouterr().err
