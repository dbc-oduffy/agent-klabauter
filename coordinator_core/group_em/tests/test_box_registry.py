"""Tests for coordinator_core.group_em.box_registry; every case writes under tmp_path only."""

from __future__ import annotations

import json

from coordinator_core.group_em import box_registry
from pathlib import Path


def test_local_box_id_absent_is_local(tmp_path: Path) -> None:
    assert box_registry.local_box_id(tmp_path) == "local"


def test_local_box_id_malformed_is_local(tmp_path: Path) -> None:
    p = tmp_path / "state" / "group-em"
    p.mkdir(parents=True)
    (p / "box.json").write_text("{not json", encoding="utf-8")
    assert box_registry.local_box_id(tmp_path) == "local"
    (p / "box.json").write_text(json.dumps({"box_id": "../evil"}), encoding="utf-8")
    assert box_registry.local_box_id(tmp_path) == "local"


def test_ensure_identity_mints_once(tmp_path: Path) -> None:
    first = box_registry.ensure_identity(tmp_path)
    assert first.startswith("box-") and first != "local"
    assert box_registry.ensure_identity(tmp_path) == first
    assert box_registry.local_box_id(tmp_path) == first


def _files(home: Path) -> tuple[Path, Path]:
    return box_registry._identity_path(home), box_registry._identity_copy_path(home)


def _events(home: Path) -> list[str]:
    log = box_registry._identity_copy_path(home).with_name(box_registry.MINT_LOG_NAME)
    return [json.loads(line)["event"] for line in log.read_text(encoding="utf-8").splitlines()]


def test_a_lost_or_damaged_box_json_keeps_the_id(tmp_path: Path) -> None:
    first = box_registry.ensure_identity(tmp_path)
    main, _ = _files(tmp_path)
    main.unlink()
    assert box_registry.local_box_id(tmp_path) == first
    assert box_registry.ensure_identity(tmp_path) == first
    assert json.loads(main.read_text(encoding="utf-8"))["box_id"] == first
    main.write_text("", encoding="utf-8")
    assert box_registry.ensure_identity(tmp_path) == first
    assert _events(tmp_path) == ["minted", "restored", "restored"]


def test_an_id_from_before_the_copy_gets_one_and_a_lost_copy_returns(tmp_path: Path) -> None:
    main, copy = _files(tmp_path)
    box_registry._write(main, {"schema_version": 1, "box_id": "box-old", "minted_at": 5, "capability": {"os": "mac"}})
    assert box_registry.ensure_identity(tmp_path) == "box-old"
    assert json.loads(copy.read_text(encoding="utf-8"))["box_id"] == "box-old"
    copy.unlink()
    assert box_registry.ensure_identity(tmp_path) == "box-old" and copy.is_file()
    assert json.loads(main.read_text(encoding="utf-8"))["capability"] == {"os": "mac"}


def test_a_damaged_file_without_a_copy_is_an_error_not_a_new_id(tmp_path: Path) -> None:
    import pytest

    main, copy = _files(tmp_path)
    main.parent.mkdir(parents=True)
    main.write_text("{cut", encoding="utf-8")
    with pytest.raises(box_registry.BoxIdentityError):
        box_registry.ensure_identity(tmp_path)
    assert main.read_text(encoding="utf-8") == "{cut" and not copy.exists()


def test_an_unopenable_file_never_gives_a_new_id(tmp_path: Path, monkeypatch) -> None:
    import builtins

    import pytest

    first = box_registry.ensure_identity(tmp_path)
    main, _ = _files(tmp_path)
    real = builtins.open

    def refuse(path, *a, **k):
        if Path(path) == main if not isinstance(path, int) else False:
            raise PermissionError(13, "busy", str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(builtins, "open", refuse)
    assert box_registry.local_box_id(tmp_path) == first
    assert box_registry.ensure_identity(tmp_path) == first
    box_registry._identity_copy_path(tmp_path).unlink()
    with pytest.raises(PermissionError):
        box_registry.ensure_identity(tmp_path)
    monkeypatch.undo()
    assert box_registry.ensure_identity(tmp_path) == first


def test_a_declared_record_without_an_id_keeps_its_keys(tmp_path: Path) -> None:
    main, _ = _files(tmp_path)
    box_registry._write(main, {"core_classes": ["p", "e"]})
    box_id = box_registry.ensure_identity(tmp_path)
    data = json.loads(main.read_text(encoding="utf-8"))
    assert data["box_id"] == box_id and data["core_classes"] == ["p", "e"]


def test_a_file_refused_once_is_read_again(tmp_path: Path, monkeypatch) -> None:
    import builtins

    first = box_registry.ensure_identity(tmp_path)
    real, refused = builtins.open, []

    def refuse_once(file, *args, **kwargs):
        if str(file).endswith("box.json") and not refused:
            refused.append(file)
            raise PermissionError(13, "in use", str(file))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", refuse_once)
    assert box_registry.ensure_identity(tmp_path) == first and refused


def test_the_second_copy_wins_over_an_id_an_older_program_wrote(tmp_path: Path) -> None:
    first = box_registry.ensure_identity(tmp_path)
    main, copy = _files(tmp_path)
    box_registry._write(main, {"schema_version": 1, "box_id": "box-wrong", "capability": {"os": "mac"}})
    assert box_registry.local_box_id(tmp_path) == first
    assert box_registry.ensure_identity(tmp_path) == first
    data = json.loads(main.read_text(encoding="utf-8"))
    assert data["box_id"] == first and data["capability"] == {"os": "mac"}
    assert json.loads(copy.read_text(encoding="utf-8"))["box_id"] == first
    log = copy.with_name(box_registry.MINT_LOG_NAME).read_text(encoding="utf-8").splitlines()
    assert json.loads(log[-1])["event"] == "restored" and json.loads(log[-1])["displaced"] == "box-wrong"


def test_a_home_that_changes_during_the_call_leaves_the_other_home_alone(tmp_path: Path, monkeypatch) -> None:
    real, test = tmp_path / "real", tmp_path / "test"
    mine, theirs = box_registry.ensure_identity(real), box_registry.ensure_identity(test)
    for switch_after in (1, 2, 3):
        asked = []

        def home():
            asked.append(1)
            return test if len(asked) <= switch_after else real

        monkeypatch.setattr(box_registry, "settings_home", home)
        assert box_registry.ensure_identity() == theirs
        assert [json.loads(p.read_text(encoding="utf-8"))["box_id"] for p in _files(real)] == [mine, mine]


def test_a_home_without_hard_links_still_gets_one_id(tmp_path: Path, monkeypatch) -> None:
    def refuse(*_a, **_k):
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(box_registry.os, "link", refuse)
    first = box_registry.ensure_identity(tmp_path)
    assert first.startswith("box-") and box_registry.ensure_identity(tmp_path) == first
    assert box_registry._claim_copy(_files(tmp_path)[1], {"box_id": "box-late"}) == first


def test_former_ids_are_own_and_survive_a_lost_copy(tmp_path: Path) -> None:
    assert box_registry.own_box_ids(tmp_path) == () and not box_registry.is_own_box_id("local", tmp_path)
    main, copy = _files(tmp_path)
    box_registry._write(main, {"box_id": "box-now", "former_ids": ["box-once", 7, "../evil", "local"]})
    box_registry.ensure_identity(tmp_path)
    assert json.loads(copy.read_text(encoding="utf-8"))["former_ids"][0] == "box-once"
    assert box_registry.own_box_ids(tmp_path) == ("box-now", "box-once")
    assert box_registry.is_own_box_id("box-once", tmp_path) and not box_registry.is_own_box_id("box-x", tmp_path)


def test_racing_mints_agree_on_one_id(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as pool:
        ids = set(pool.map(lambda _: box_registry.ensure_identity(tmp_path), range(24)))
    assert len(ids) == 1 and box_registry.local_box_id(tmp_path) in ids


def test_register_round_trip_second_home(tmp_path: Path) -> None:
    primary = tmp_path / "primary" / "state" / "group-em"
    second = tmp_path / "second"
    cap = {"os": "linux", "gpu": "5090"}
    rec = box_registry.register(second, cap, directory=primary)
    assert rec["kind"] == "group-em-box" and rec["schema_version"] == 1
    assert rec["box_id"] == box_registry.local_box_id(second)
    assert (primary / "boxes" / (rec["box_id"] + ".json")).is_file()
    boxes = box_registry.read_boxes(directory=primary)
    assert len(boxes) == 1
    assert boxes[0]["box_id"] == rec["box_id"]
    assert boxes[0]["root"] == str(second)
    assert boxes[0]["capability"] == cap
    assert box_registry.box_root(rec["box_id"], directory=primary) == second


def test_register_peer_by_explicit_id_writes_nothing_under_root(tmp_path: Path) -> None:
    d = tmp_path / "me"
    root = tmp_path / "far"
    t = {"kind": "ssh", "host": "10.0.0.2", "invoke": "/x/ci"}
    rec = box_registry.register(root, {"os": "mac"}, directory=d, box_id="box-far", transport=t)
    assert rec["box_id"] == "box-far" and rec["transport"] == t
    assert not root.exists()
    assert box_registry.read_boxes(directory=d)[0]["transport"] == t
    assert "transport" not in box_registry.register(tmp_path / "s", {}, directory=d)


def test_register_validates_remote_shell_and_pinned_ssh(tmp_path: Path) -> None:
    import pytest

    t = {"kind": "ssh", "host": "h", "invoke": "C:/x/coordinator-invoke.cmd", "remote_shell": "cmd",  # abs-path-ok: Windows fixture
         "ssh": "C:/Windows/System32/OpenSSH/ssh.exe"}  # abs-path-ok: Windows fixture
    rec = box_registry.register(tmp_path / "far", {}, directory=tmp_path / "d", box_id="box-w", transport=t)
    assert rec["transport"] == t
    for bad in ({"remote_shell": "fish"}, {"ssh": "/evil/bash.exe"}, {"ssh": 3}):
        with pytest.raises(ValueError):
            box_registry.register(tmp_path / "far", {}, directory=tmp_path / "d", box_id="box-w",
                                  transport={**t, **bad})


def test_register_rejects_unsafe_explicit_id(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(ValueError):
        box_registry.register(tmp_path / "r", {}, directory=tmp_path, box_id="../evil")
    assert box_registry.read_boxes(directory=tmp_path) == []


def test_reregister_keeps_id_and_refreshes_capability(tmp_path: Path) -> None:
    primary = tmp_path / "p"
    second = tmp_path / "s"
    a = box_registry.register(second, {"cores": 8}, directory=primary)
    b = box_registry.register(second, {"cores": 16}, directory=primary)
    assert a["box_id"] == b["box_id"]
    boxes = box_registry.read_boxes(directory=primary)
    assert [x["capability"] for x in boxes] == [{"cores": 16}]


def test_read_boxes_skips_malformed_and_missing_dir(tmp_path: Path) -> None:
    assert box_registry.read_boxes(directory=tmp_path) == []
    good = box_registry.register(tmp_path / "s", {}, directory=tmp_path)
    d = tmp_path / "boxes"
    (d / "bad.json").write_text("garbage", encoding="utf-8")
    (d / "wrongkind.json").write_text(json.dumps({"kind": "x", "box_id": "x"}), encoding="utf-8")
    (d / "nocap.json").write_text(
        json.dumps({"kind": "group-em-box", "box_id": "nocap", "root": "r"}), encoding="utf-8"
    )
    assert [b["box_id"] for b in box_registry.read_boxes(directory=tmp_path)] == [good["box_id"]]


def test_box_root_unknown_and_unsafe(tmp_path: Path) -> None:
    assert box_registry.box_root("nope", directory=tmp_path) is None
    assert box_registry.box_root("../x", directory=tmp_path) is None
    assert box_registry.box_root("", directory=tmp_path) is None
