"""The round's door build bakes the round's scoped engine stamp, never the destination's.

Run: python -m pytest coordinator/bin/tests/test_publish_round_door_stamp.py -q
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_round_door_stamp_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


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


def test_scratch_clone_round_bakes_the_live_root(monkeypatch, tmp_path):
    from coordinator_core.install import door_install

    live, clone = tmp_path / "live", tmp_path / "clone"
    live.mkdir()
    clone.mkdir()
    baked: list = []
    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", lambda m, e, **k: baked.append(Path(e)) or False)
    monkeypatch.setattr(publish, "_DEST_ROOT_OVERRIDE", publish.DestRootOverride.of(live, clone))
    publish._rebuild_round_door(clone, tmp_path / "u", warm=False)
    assert baked == [live.resolve()]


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


def test_failed_door_rebuild_still_fails_the_round(monkeypatch, tmp_path, capsys):
    from coordinator_core.install import door_install

    def boom(*_a, **_k):
        raise door_install.DoorInstallError("no compiler")

    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", boom)
    monkeypatch.setattr(publish, "_seed_union_from_head", lambda *a, **k: None)
    assert publish._rebuild_round_door(tmp_path, tmp_path / "u", warm=False) == (False, {}, frozenset())
    assert "FATAL" in capsys.readouterr().err


def _assemble(monkeypatch, tmp_path, *, staged_files, held, warm=False, head_files=None, door_files=None):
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
    monkeypatch.setattr(publish, "_round_engine_stamp", lambda *a, **k: None)
    monkeypatch.setattr(publish, "_head_blob_bytes", lambda _root, rel: head_files.get(rel))

    def surviving(_root, entries, deletions, *a, **k):
        data = {rel: SimpleNamespace(rel=rel, data=Path(p).read_bytes(), mode=0o100644) for rel, p in entries.items()}
        return data, list(deletions)

    monkeypatch.setattr(publish, "_surviving_writes", surviving)
    monkeypatch.setattr(
        publish, "_rebuild_round_door", lambda *a, **k: (True, dict(door_files or {}), frozenset(held))
    )
    target = SimpleNamespace(name="row", dest_dir=tmp_path, source_dir=tmp_path / "src", allowlist="")
    staged = SimpleNamespace(staging_dir=staging, row_removed_files=[], seed_manifest=None)
    cold = None if warm else object()
    plan = publish._RootPlan(cold=cold, warm=object() if warm else None, toplevel=None, head="h", signature=None)
    return publish._assemble_root_union(
        tmp_path, plan, [(target, staged)], root_targets=[], succeeded_row_names=[],
        rows_feeding_root=None, round_pinned_shas={},
    )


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
    subprocess.run(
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
