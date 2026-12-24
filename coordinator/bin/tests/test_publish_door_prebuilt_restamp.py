"""A prebuilt door pair is published under the round's stamp only when its build inputs are unchanged.

Run: python -m pytest coordinator/bin/tests/test_publish_door_prebuilt_restamp.py -q
"""

from __future__ import annotations

import json

import pytest

from test_publish_round_door_stamp import prebuilt_pair, publish, with_stamp, write_door_inputs

ROUND_STAMP = "sha:round0000"
OLD_STAMP = "sha:older1111"
_DIR = publish._DOOR_DIR_REL


def _run(tmp_path, monkeypatch, pair, *, union=None):
    monkeypatch.setattr(publish, "_seed_union_from_head", lambda *a, **k: None)
    if union is None:
        union = tmp_path / "union"
        write_door_inputs(union)
    before = sorted(union.rglob("*"))
    ok, files, held = publish._rebuild_round_door(
        tmp_path, union, warm=True, engine_stamp=ROUND_STAMP, prebuilt=pair
    )
    assert not held
    if not ok:
        assert not files
        assert sorted(union.rglob("*")) == before
    return ok, union, files


@pytest.mark.parametrize("stamp", [OLD_STAMP, ROUND_STAMP])
def test_unchanged_inputs_publish_under_the_round_stamp(tmp_path, monkeypatch, stamp):
    pair = prebuilt_pair(stamp)
    handoff = tmp_path / "handoff"
    digest = publish._write_door_prebuilt(handoff, pair.__getitem__)
    handoff_before = {p.name: p.read_bytes() for p in handoff.iterdir()}

    ok, union, files = _run(tmp_path, monkeypatch, publish._read_door_prebuilt(handoff, digest))

    assert ok and set(files) == set(publish._DOOR_ARTIFACT_RELS)
    published = {rel: path.read_bytes() for rel, path in files.items()}
    assert all(published[rel] == pair[rel] for rel in publish._DOOR_IMAGE_RELS)
    assert {r: json.loads(d) for r, d in published.items() if r.endswith(".json")} == with_stamp(pair, ROUND_STAMP)
    if stamp == ROUND_STAMP:
        assert published == pair
    assert {p.name: p.read_bytes() for p in handoff.iterdir()} == handoff_before
    assert not list(union.rglob("__pycache__"))


def test_a_cl_built_pair_is_compared_against_cl_flags(tmp_path, monkeypatch):
    from coordinator_core.warm.door import build

    pair = prebuilt_pair(OLD_STAMP)
    for image_rel, windowless in zip(publish._DOOR_IMAGE_RELS, (False, True)):
        record = json.loads(pair[f"{image_rel}.provenance.json"])
        record["compiler"] = "cl"
        record["compile_flags"] = [build._portable_flag(f) for f in build._compile_flags("cl", windowless)]
        pair[f"{image_rel}.provenance.json"] = json.dumps(record).encode()

    assert _run(tmp_path, monkeypatch, pair)[0]


_CHANGES = {
    "sources": lambda v: {**v, "door_core.c": "0" * 64},
    "door_c_sha256": lambda v: "0" * 64,
    "rendered_source_sha256": lambda v: "0" * 64,
    "compile_flags": lambda v: [*v, "-g"],
    "compiler": lambda v: "gcc",
    "require_warm": lambda v: True,
    "image_sha256": lambda v: "0" * 64,
    "compiler_version": lambda v: "clang version 2",
    "python_bin": lambda v: "~/other.exe",
}
_MISSING = object()


_FAULTS = [(field, False) for field in _CHANGES] + [(field, True) for field in [*_CHANGES, "engine_stamp"]]


@pytest.mark.parametrize("image", ["door.exe", "door-w.exe"])
@pytest.mark.parametrize("field, missing", _FAULTS)
def test_any_build_input_difference_is_refused_by_name(tmp_path, monkeypatch, capsys, field, missing, image):
    pair = prebuilt_pair(OLD_STAMP)
    rel = f"{_DIR}/{image}.provenance.json"
    record = json.loads(pair[rel])
    if missing:
        del record[field]
    else:
        record[field] = _CHANGES[field](record[field])
    pair[rel] = json.dumps(record).encode()

    assert not _run(tmp_path, monkeypatch, pair)[0]

    err = capsys.readouterr().err
    assert "FATAL" in err and f"{image}.provenance.json" in err
    if field == "sources" and not missing:
        assert "transformed door source mismatch: door_core.c" in err
    elif field == "image_sha256" and not missing:
        assert f"{image}: image differs" in err
    else:
        assert field in err


@pytest.mark.parametrize("image", ["door.exe", "door-w.exe"])
def test_changed_image_bytes_are_refused_by_name(tmp_path, monkeypatch, capsys, image):
    pair = prebuilt_pair(OLD_STAMP)
    pair[f"{_DIR}/{image}"] += b"!"

    assert not _run(tmp_path, monkeypatch, pair)[0]
    assert f"{image}: image differs" in capsys.readouterr().err


@pytest.mark.parametrize("source", ["door.c", "door_core.c", "door_core.h", "door_env_set.h"])
def test_a_changed_transformed_source_is_refused_by_name(tmp_path, monkeypatch, capsys, source):
    union = tmp_path / "union"
    write_door_inputs(union)
    path = union / _DIR / source
    path.write_bytes(path.read_bytes() + b"// transformed\n")

    assert not _run(tmp_path, monkeypatch, prebuilt_pair(OLD_STAMP), union=union)[0]
    assert f"transformed door source mismatch: {source}" in capsys.readouterr().err
