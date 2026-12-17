from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit.foreign_footprint import (
    CROSS_REPO_ROUTED,
    classify_foreign_footprint,
)

GUARD = "coordinator/hooks/scripts/guard-runaway-spawn.py"
GUARD_TEST = "coordinator/tests/test_guard_runaway_spawn.py"


def _repo(tmp_path: Path, name: str, files=()) -> Path:
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    for rel in files:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n", encoding="utf-8")
    return root


def _registered(*roots: Path) -> dict[str, str]:
    return {r.name: str(r) for r in roots}


def test_constants() -> None:
    assert ltt.ZERO_RUN_FOREIGN_FOOTPRINT == "foreign-footprint"
    assert ltt.ZERO_RUN_FOREIGN_FOOTPRINT in ltt._ZERO_RUN_CAUSES
    assert CROSS_REPO_ROUTED == "cross_repo_routed"


def test_relative_paths_present_only_in_one_sibling(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home")
    owner = _repo(tmp_path, "owner", [GUARD, GUARD_TEST])
    other = _repo(tmp_path, "other", ["unrelated.py"])
    hit = classify_foreign_footprint([GUARD, GUARD_TEST], home, _registered(home, owner, other))
    assert hit == {"owner_repo": "owner", "owner_root": str(owner), "paths": [GUARD, GUARD_TEST]}


def test_absolute_paths_by_containment(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home")
    owner = _repo(tmp_path, "owner")
    path = str(owner / "a" / "b.py").replace("\\", "/")
    hit = classify_foreign_footprint([path], home, _registered(home, owner))
    assert hit is not None and hit["owner_repo"] == "owner"


def test_absolute_path_in_home_or_unregistered_is_none(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home")
    owner = _repo(tmp_path, "owner")
    assert classify_foreign_footprint([str(home / "x.py")], home, _registered(home, owner)) is None
    assert classify_foreign_footprint([str(tmp_path / "nowhere" / "x.py")], home, _registered(home, owner)) is None


def test_ambiguous_two_siblings_is_none(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home")
    a = _repo(tmp_path, "a", [GUARD])
    b = _repo(tmp_path, "b", [GUARD])
    assert classify_foreign_footprint([GUARD], home, _registered(home, a, b)) is None


def test_relative_path_present_in_home_is_none(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home", [GUARD])
    owner = _repo(tmp_path, "owner", [GUARD])
    assert classify_foreign_footprint([GUARD], home, _registered(home, owner)) is None


def test_mixed_footprint_is_none(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home", ["own.py"])
    owner = _repo(tmp_path, "owner", [GUARD])
    assert classify_foreign_footprint([GUARD, "own.py"], home, _registered(home, owner)) is None


def test_two_owners_is_none(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home")
    a = _repo(tmp_path, "a", ["a.py"])
    b = _repo(tmp_path, "b", ["b.py"])
    assert classify_foreign_footprint(["a.py", "b.py"], home, _registered(home, a, b)) is None


def test_run_records_do_not_vote(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home")
    owner = _repo(tmp_path, "owner", [GUARD])
    paths = ["docs/delivery/run/report.md", "state/warp/x/halted.json", GUARD]
    hit = classify_foreign_footprint(paths, home, _registered(home, owner))
    assert hit is not None and hit["paths"] == [GUARD]


def test_only_records_or_empty_is_none(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home")
    owner = _repo(tmp_path, "owner", [GUARD])
    reg = _registered(home, owner)
    assert classify_foreign_footprint(["state/x.json"], home, reg) is None
    assert classify_foreign_footprint([], home, reg) is None


def test_path_absent_everywhere_is_none(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home")
    owner = _repo(tmp_path, "owner")
    assert classify_foreign_footprint(["ghost.py"], home, _registered(home, owner)) is None


def test_home_alias_in_registry_is_not_a_sibling(tmp_path: Path) -> None:
    home = _repo(tmp_path, "home")
    reg = {"home": str(home), "home-alias": str(home)}
    assert classify_foreign_footprint(["ghost.py"], home, reg) is None


def test_registry_default_path(tmp_path: Path, monkeypatch) -> None:
    home = _repo(tmp_path, "home")
    owner = _repo(tmp_path, "owner", [GUARD])
    from coordinator_core.ops.dispatch_emit import foreign_footprint as ff

    monkeypatch.setattr(ff, "registered_repo_roots", lambda: _registered(home, owner))
    hit = classify_foreign_footprint([GUARD], home)
    assert hit is not None and hit["owner_repo"] == "owner"
