"""The round's door build bakes the round's scoped engine stamp, never the destination's.

Run: python -m pytest coordinator/bin/tests/test_publish_round_door_stamp.py -q
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinator_core.testing import git_setup

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_round_door_stamp_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()

_DOOR_SOURCE_DIR = _BIN_DIR.parents[1] / publish._DOOR_DIR_REL


def door_input_blobs() -> "dict[str, bytes]":
    """This tree's real launcher inputs by rel-id, standing in for a round's transformed ones."""
    return {rel: (_DOOR_SOURCE_DIR / Path(rel).name).read_bytes() for rel in publish._DOOR_INPUT_RELS}


def write_door_inputs(union: Path) -> None:
    for rel, data in door_input_blobs().items():
        (union / rel).parent.mkdir(parents=True, exist_ok=True)
        (union / rel).write_bytes(data)


def prebuilt_pair(stamp: str) -> "dict[str, bytes]":
    """A door pair by rel-id whose provenance records what `build.py` over this tree's sources would."""
    from coordinator_core.warm.door import build

    pair: "dict[str, bytes]" = {}
    for image_rel, windowless in zip(publish._DOOR_IMAGE_RELS, (False, True)):
        image = f"MZ {image_rel}".encode()
        record = {
            "engine_stamp": stamp,
            "image_sha256": hashlib.sha256(image).hexdigest(),
            "sources": {p.name: build.source_sha256(p) for p in build.SOURCES},
            "door_c_sha256": build.source_sha256(build._SOURCE),
            "rendered_source_sha256": build.source_sha256(build._SOURCE),
            "compile_flags": [build._portable_flag(f) for f in build._compile_flags("clang", windowless)],
            "compiler": "clang",
            "compiler_version": "clang version 1",
            "python_bin": "~/python.exe",
            "require_warm": False,
            "built_at": "2026-01-01T00:00:00+00:00",
        }
        pair[image_rel] = image
        pair[f"{image_rel}.provenance.json"] = json.dumps(record).encode()
    return pair


def with_stamp(pair: "dict[str, bytes]", stamp: str) -> "dict[str, dict]":
    """Each provenance of `pair` as parsed, carrying `stamp`."""
    return {
        rel: {**json.loads(data), "engine_stamp": stamp}
        for rel, data in pair.items()
        if rel.endswith(".json")
    }


@pytest.fixture
def calls(monkeypatch):
    from coordinator_core.install import door_install

    seen: list[dict] = []

    def fake(mirror_root, engine_root, **kwargs):
        seen.append(kwargs)
        return False

    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", fake)
    monkeypatch.setattr(publish, "_seed_union_from_head", lambda *a, **k: None)
    return seen


@pytest.mark.parametrize("warm", [True, False])
def test_stamp_is_passed_on_warm_and_cold_rounds(calls, tmp_path, warm):
    publish._rebuild_round_door(tmp_path, tmp_path / "u", warm=warm, engine_stamp="sha:abc123")
    assert calls == [{"engine_stamp": "sha:abc123"}]


def test_no_stamp_keeps_the_destination_behaviour(calls, tmp_path):
    publish._rebuild_round_door(tmp_path, tmp_path / "u", warm=False)
    assert calls == [{}]


def test_scratch_clone_round_builds_against_the_dest_root(monkeypatch, tmp_path):
    from coordinator_core.install import door_install

    live, clone = tmp_path / "live", tmp_path / "clone"
    live.mkdir()
    clone.mkdir()
    baked: list = []
    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", lambda m, e, **k: baked.append(Path(e)) or False)
    monkeypatch.setattr(publish, "_DEST_ROOT_OVERRIDE", publish.DestRootOverride.of(live, clone))
    publish._rebuild_round_door(clone, tmp_path / "u", warm=False)
    assert baked == [clone]


def _door_union(tmp_path, *, core_text, recorded_core):
    import hashlib
    import json

    union = tmp_path / "u"
    door = union / publish._DOOR_DIR_REL
    door.mkdir(parents=True)
    (door / "door.c").write_bytes(b"int main;\n")
    (door / "door_core.c").write_bytes(core_text)
    (door / "door.exe.provenance.json").write_text(
        json.dumps(
            {
                "sources": {
                    "door.c": hashlib.sha256(b"int main;\n").hexdigest(),
                    "door_core.c": hashlib.sha256(recorded_core).hexdigest(),
                }
            }
        ),
        encoding="utf-8",
    )
    return union


def test_unrebuilt_door_with_drifted_provenance_is_held_back(calls, tmp_path, capsys):
    union = _door_union(tmp_path, core_text=b"scrubbed\n", recorded_core=b"original\n")
    ok, files, held = publish._rebuild_round_door(tmp_path, union, warm=False)
    assert (ok, files) == (True, {})
    assert held == frozenset(publish._DOOR_INPUT_RELS + publish._DOOR_ARTIFACT_RELS)
    err = capsys.readouterr().err
    assert "WARN" in err and "FATAL" not in err and "door_core.c" in err and "holding back the door" in err


def test_unrebuilt_door_with_unreadable_provenance_is_held_back(calls, tmp_path, capsys):
    union = _door_union(tmp_path, core_text=b"same\n", recorded_core=b"same\n")
    (union / publish._DOOR_ARTIFACT_RELS[1]).write_text("not json", encoding="utf-8")
    ok, _files, held = publish._rebuild_round_door(tmp_path, union, warm=False)
    assert ok is True and held == publish._DOOR_HOLD_RELS
    err = capsys.readouterr().err
    assert "WARN" in err and "FATAL" not in err


def test_unrebuilt_door_with_matching_provenance_stays_ok(calls, tmp_path, capsys):
    union = _door_union(tmp_path, core_text=b"same\n", recorded_core=b"same\n")
    assert publish._rebuild_round_door(tmp_path, union, warm=False) == (True, {}, frozenset())
    err = capsys.readouterr().err
    assert "FATAL" not in err and "WARN" not in err


@pytest.mark.parametrize("stale_image", [None, "door.exe", "door-w.exe"])
def test_unrebuilt_publish_checks_both_engine_stamps_and_images(calls, tmp_path, capsys, stale_image):
    union = _door_union(tmp_path, core_text=b"same\n", recorded_core=b"same\n")
    sources = json.loads((union / publish._DOOR_ARTIFACT_RELS[1]).read_bytes())["sources"]
    stamp = "sha:abc123"
    for image_rel in (f"{publish._DOOR_DIR_REL}/door.exe", f"{publish._DOOR_DIR_REL}/door-w.exe"):
        image = union / image_rel
        image.write_bytes(f"fixture {image.name}".encode())
        record = {
            "engine_stamp": "sha:old" if stale_image == image.name else stamp,
            "image_sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
            "sources": sources,
        }
        image.with_name(f"{image.name}.provenance.json").write_text(json.dumps(record), encoding="utf-8")

    ok, files, held = publish._rebuild_round_door(tmp_path, union, warm=True, engine_stamp=stamp)
    assert (ok, files, held) == (stale_image is None, {}, frozenset())
    stderr = capsys.readouterr().err
    if stale_image:
        assert f"{stale_image}.provenance.json: does not attest engine stamp {stamp}" in stderr
    else:
        assert not stderr


def test_windows_rebuild_carries_both_door_pairs(monkeypatch, tmp_path):
    from coordinator_core.install import door_install

    union = tmp_path / "union"
    stamp = "sha:abc123"

    def rebuild(mirror_root, root, *, engine_stamp):
        assert engine_stamp == stamp
        for image_rel in (f"{publish._DOOR_DIR_REL}/door.exe", f"{publish._DOOR_DIR_REL}/door-w.exe"):
            image = mirror_root / image_rel
            image.parent.mkdir(parents=True, exist_ok=True)
            image.write_bytes(f"rebuilt {image.name}".encode())
            record = {"engine_stamp": stamp, "image_sha256": hashlib.sha256(image.read_bytes()).hexdigest()}
            image.with_name(f"{image.name}.provenance.json").write_text(json.dumps(record), encoding="utf-8")
        return True

    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", rebuild)
    ok, files, held = publish._rebuild_round_door(tmp_path, union, warm=False, engine_stamp=stamp)
    assert ok and not held
    assert set(files) == {
        f"{publish._DOOR_DIR_REL}/{name}"
        for name in ("door.exe", "door.exe.provenance.json", "door-w.exe", "door-w.exe.provenance.json")
    }


@pytest.mark.parametrize("fault", [None, "manifest-hash", "artifact-hash", "missing", "stamp", "source"])
def test_pinned_prebuilt_handoff_validates_complete_transformed_pair(tmp_path, monkeypatch, capsys, fault):
    from coordinator_core.install import door_install

    handoff = tmp_path / "handoff"
    handoff.mkdir()
    union = tmp_path / "transformed"
    write_door_inputs(union)

    engine_stamp = "sha:abc123"
    artifacts = {Path(rel).name: data for rel, data in prebuilt_pair(engine_stamp).items()}
    if fault in {"stamp", "source"}:
        record = json.loads(artifacts["door-w.exe.provenance.json"])
        if fault == "stamp":
            record["engine_stamp"] = "sha:old"
        else:
            record["sources"]["door.c"] = "0" * 64
        artifacts["door-w.exe.provenance.json"] = json.dumps(record).encode()
    manifest = json.dumps({name: hashlib.sha256(data).hexdigest() for name, data in artifacts.items()}).encode()
    for name, data in artifacts.items():
        (handoff / name).write_bytes(data)
    (handoff / "door-prebuilt.json").write_bytes(manifest)
    digest = hashlib.sha256(manifest).hexdigest()
    if fault == "manifest-hash":
        digest = "0" * 64
    elif fault == "artifact-hash":
        (handoff / "door-w.exe").write_bytes(b"substituted")
    elif fault == "missing":
        (handoff / "door-w.exe.provenance.json").unlink()

    if fault in {"manifest-hash", "artifact-hash", "missing"}:
        error = FileNotFoundError if fault == "missing" else ValueError
        expected = "door-w.exe.provenance.json" if fault == "missing" else "SHA-256 mismatch"
        with pytest.raises(error, match=expected):
            publish._read_door_prebuilt(handoff, digest)
        return

    prebuilt = publish._read_door_prebuilt(handoff, digest)
    monkeypatch.setattr(publish, "_seed_union_from_head", lambda *a, **k: None)
    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", lambda *a, **k: pytest.fail("unexpected build"))

    original = tmp_path / "staged-source-door"
    original.write_bytes(b"source image")
    (union / publish._DOOR_ARTIFACT_RELS[0]).hardlink_to(original)
    ok, files, held = publish._rebuild_round_door(
        tmp_path, union, warm=True, engine_stamp=engine_stamp, prebuilt=prebuilt
    )
    assert original.read_bytes() == b"source image"
    assert not held
    if fault == "source":
        assert not ok and not files
        assert "transformed door source mismatch: door.c" in capsys.readouterr().err
    else:
        assert ok
        published = {rel: path.read_bytes() for rel, path in files.items()}
        if fault == "stamp":
            assert {r: json.loads(d) for r, d in published.items() if r.endswith(".json")} == with_stamp(
                prebuilt, engine_stamp
            )
            assert all(published[rel] == prebuilt[rel] for rel in publish._DOOR_IMAGE_RELS)
        else:
            assert published == prebuilt


def test_failed_door_rebuild_still_fails_the_round(monkeypatch, tmp_path, capsys):
    from coordinator_core.install import door_install

    def boom(*_a, **_k):
        raise door_install.DoorInstallError("no compiler")

    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", boom)
    monkeypatch.setattr(publish, "_seed_union_from_head", lambda *a, **k: None)
    assert publish._rebuild_round_door(tmp_path, tmp_path / "u", warm=False) == (False, {}, frozenset())
    assert "FATAL" in capsys.readouterr().err


def _assemble(monkeypatch, tmp_path, *, staged_files, held, warm=False, head_files=None, door_files=None,
              derived_stamp=None, door_calls=None, prebuilt=None):
    """Drive `_assemble_root_union` with the door step stubbed to `held`; every union entry survives."""
    publish._bootstrap_engine()
    head_files = head_files or {}
    assert not (tmp_path / "union").exists()
    staging = tmp_path / "staging"
    for rel, data in staged_files.items():
        (staging / rel).parent.mkdir(parents=True, exist_ok=True)
        (staging / rel).write_bytes(data)
    union = tmp_path / "union"
    union.mkdir()
    monkeypatch.setattr(publish, "_source_deleted_paths", lambda _targets: set())
    monkeypatch.setattr(publish, "_PastPublishedNames", lambda _repo: object())
    monkeypatch.setattr(publish, "_source_repo", lambda: tmp_path)
    monkeypatch.setattr(publish, "_row_publish_form", lambda _ctx: None)
    monkeypatch.setattr(publish, "_create_publish_staging_dir", lambda _root: union)
    monkeypatch.setattr(publish, "_head_tree_blob_shas", lambda _root: {})
    monkeypatch.setattr(publish, "_source_declared_modes", lambda *a, **k: {})
    monkeypatch.setattr(publish, "_ignore_reaped_dest_rels", lambda *a, **k: set())
    monkeypatch.setattr(publish, "_reconcile_stale_shipped_dest", lambda *a, **k: None)
    monkeypatch.setattr(
        publish, "_round_engine_stamp",
        lambda *a, **k: derived_stamp.decode().strip() if derived_stamp is not None else None,
    )
    monkeypatch.setattr(publish, "_head_blob_bytes", lambda _root, rel: head_files.get(rel))

    def surviving(_root, entries, deletions, *a, **k):
        data = {rel: SimpleNamespace(rel=rel, data=Path(p).read_bytes(), mode=0o100644) for rel, p in entries.items()}
        return data, list(deletions)

    monkeypatch.setattr(publish, "_surviving_writes", surviving)
    def rebuild(*args, **kwargs):
        if door_calls is not None:
            door_calls.append(kwargs["warm"])
        return True, dict(door_files or {}), frozenset(held)

    if prebuilt is None:
        monkeypatch.setattr(publish, "_rebuild_round_door", rebuild)
    source_dir = tmp_path / ("coordinator_core" if derived_stamp is not None else "src")
    target = SimpleNamespace(name="row", dest_dir=tmp_path, source_dir=source_dir, allowlist="")
    if derived_stamp is not None:
        stamp = tmp_path / "measured-stamp"
        stamp.write_bytes(derived_stamp)
        monkeypatch.setattr(
            publish, "_engine_row_derived_writes",
            lambda *a, **k: {"coordinator_core/_engine_stamp": stamp},
        )
    staged = SimpleNamespace(staging_dir=staging, row_removed_files=[], seed_manifest=None)
    cold = None if warm else object()
    plan = publish._RootPlan(cold=cold, warm=object() if warm else None, toplevel=None, head="h", signature=None)
    if prebuilt is not None:
        monkeypatch.setattr(publish, "_engine_toplevel_key", lambda: "engine")
    return publish._assemble_root_union(
        tmp_path, plan, [(target, staged)], root_targets=[target] if derived_stamp is not None else [],
        succeeded_row_names=[target.name] if derived_stamp is not None else [],
        rows_feeding_root={tmp_path: {"row"}} if prebuilt is not None else None,
        round_pinned_shas={"engine": "frozen-source"} if prebuilt is not None else {},
        door_prebuilt=prebuilt,
    )


@pytest.mark.parametrize("previous", [b"sha:old\n", b"sha:new\n"])
def test_warm_round_refreshes_door_when_only_the_engine_stamp_changes(monkeypatch, tmp_path, previous):
    refreshed = []
    _assemble(
        monkeypatch, tmp_path, staged_files={"coordinator_core/runtime.py": b"changed"}, held=(),
        warm=True, head_files={"coordinator_core/_engine_stamp": previous},
        derived_stamp=b"sha:new\n", door_calls=refreshed,
    )
    assert refreshed == ([True] if previous == b"sha:old\n" else [])


def test_warm_prebuilt_handoff_replaces_source_artifacts_before_manifest(tmp_path, monkeypatch):
    from coordinator_core.install import door_install

    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", lambda *a, **k: pytest.fail("unexpected build"))
    tracked = door_input_blobs()
    prebuilt = prebuilt_pair("sha:new")
    old = {rel: b"previous source artifact" for rel in publish._DOOR_ARTIFACT_RELS}
    result = _assemble(
        monkeypatch, tmp_path, staged_files=old, held=(), warm=True,
        head_files={**tracked, **old, "coordinator_core/_engine_stamp": b"sha:old\n"},
        derived_stamp=b"sha:new\n", prebuilt=prebuilt,
    )
    assert result.door_ok
    manifest = json.loads(result.survivors[publish._EXPECTED_MANIFEST_REL].data)
    assert manifest["source_head"] == "frozen-source"
    for rel, blob in prebuilt.items():
        assert result.survivors[rel].data == blob
        assert manifest["paths"][rel] == publish._blob_sha1(blob)
        assert (tmp_path / "staging" / rel).read_bytes() == old[rel]


_NEW_DOOR = {rel: b"new:" + rel.encode() for rel in publish._DOOR_INPUT_RELS + publish._DOOR_ARTIFACT_RELS}
_OLD_DOOR = {rel: b"old:" + rel.encode() for rel in publish._DOOR_INPUT_RELS + publish._DOOR_ARTIFACT_RELS}


def test_cold_round_with_held_door_ships_the_rest_and_keeps_head_door_bytes(monkeypatch, tmp_path):
    result = _assemble(
        monkeypatch, tmp_path, staged_files={**_NEW_DOOR, "other.txt": b"x"}, held=publish._DOOR_HOLD_RELS,
        head_files=_OLD_DOOR,
    )
    assert "other.txt" in result.survivors
    assert not set(result.survivors) & publish._DOOR_HOLD_RELS
    assert not set(result.deletions) & publish._DOOR_HOLD_RELS
    for rel, data in _OLD_DOOR.items():
        assert (result.union_root / rel).read_bytes() == data
    declared = publish._declared_payload(result, [])
    assert "other.txt" in declared


def test_door_only_round_with_held_door_commits_nothing(monkeypatch, tmp_path):
    result = _assemble(
        monkeypatch, tmp_path, staged_files=dict(_NEW_DOOR), held=publish._DOOR_HOLD_RELS, head_files=_OLD_DOOR
    )
    assert result.survivors == {} and result.deletions == []


def test_matching_door_round_ships_the_pair_and_sources(monkeypatch, tmp_path):
    result = _assemble(
        monkeypatch, tmp_path, staged_files={**_NEW_DOOR, "other.txt": b"x"}, held=frozenset(), head_files=_OLD_DOOR
    )
    assert publish._DOOR_HOLD_RELS <= set(result.survivors)


def _rebuilt_copy(tmp_path, rel):
    path = tmp_path / "rebuilt" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_NEW_DOOR[rel])
    return path


def test_follow_up_round_with_the_widened_delta_ships_the_full_matching_pair(monkeypatch, tmp_path):
    result = _assemble(
        monkeypatch, tmp_path, staged_files=dict(_NEW_DOOR), held=frozenset(), warm=True, head_files=_OLD_DOOR,
        door_files={rel: _rebuilt_copy(tmp_path, rel) for rel in publish._DOOR_ARTIFACT_RELS},
    )
    assert publish._DOOR_HOLD_RELS <= set(result.survivors)
    assert all(result.survivors[rel].data == _NEW_DOOR[rel] for rel in publish._DOOR_HOLD_RELS)


def _git(cwd, *args):
    git_setup.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_a_delta_of_only_the_door_pair_is_widened_with_the_door_sources(tmp_path):
    publish._bootstrap_engine()
    from percolate.publish_delta import WarmPlan

    top = tmp_path / "top"
    for rel in publish._DOOR_INPUT_RELS + publish._DOOR_ARTIFACT_RELS:
        (top / rel).parent.mkdir(parents=True, exist_ok=True)
        (top / rel).write_bytes(b"x")
    (top / "README.md").write_bytes(b"x")
    _git(tmp_path, "init", "-q", str(top))
    _git(top, "add", "-A")
    _git(top, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=top, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()
    pair = frozenset(publish._DOOR_ARTIFACT_RELS)
    plain = frozenset({"README.md"})
    plan = WarmPlan(base=None, changed={"door": pair, "docs": plain}, deleted={"door": frozenset(), "docs": frozenset()})
    widened = publish._with_door_sources_beside_artifacts(plan, top, head)
    assert widened.changed["door"] == pair | frozenset(publish._DOOR_INPUT_RELS)
    assert widened.changed["docs"] == plain


def test_round_stamp_is_the_scoped_sha_of_the_round_pin(monkeypatch, tmp_path):
    engine = SimpleNamespace(source_dir=tmp_path / "coordinator_core")
    seen: dict = {}

    def pin(root, shas, **kw):
        seen["pin_root"] = root
        return "pinnedsha"

    def scoped(root, sha, **kw):
        seen["scoped_args"] = (root, sha)
        return "scopedsha"

    monkeypatch.setattr(publish, "_round_pin_source_sha", pin)
    monkeypatch.setattr(publish, "_scoped_engine_stamp_sha", scoped)
    assert publish._round_engine_stamp(engine, {}) == "sha:scopedsha"
    assert seen["scoped_args"] == (engine.source_dir, "pinnedsha")


def test_no_engine_row_yields_no_stamp_and_says_so(capsys):
    assert publish._round_engine_stamp(None, {}) is None
    assert "no engine row" in capsys.readouterr().out
