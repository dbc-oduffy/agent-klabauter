"""Pins the exact-list contract: validate, pin round-trip, covers, narrow, drift."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import exact_tests as et


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "test_a.py").write_text(
        "def test_one():\n    pass\n\nclass TestK:\n    def test_m(self):\n        pass\n", encoding="utf-8"
    )
    (tmp_path / "pkg" / "test_b.py").write_text("def test_two():\n    pass\n", encoding="utf-8")
    (tmp_path / "pkg" / "helper.py").write_text("x = 1\n", encoding="utf-8")
    return tmp_path


def test_constants() -> None:
    assert (et.KEY, et.PIN_NAME, et.DRIFT) == ("exact_tests", "exact-tests.json", "exact-list-drift")
    assert et.SKIP_REASON == "not in the run's exact test list"


def test_validate_accepts_and_normalises(root: Path) -> None:
    got = et.validate(
        root,
        ["pkg\\test_a.py::test_one[p1]", "pkg/test_a.py::TestK::test_m", "pkg/test_b.py", "pkg/test_b.py"],
    )
    assert got == ("pkg/test_a.py::test_one[p1]", "pkg/test_a.py::TestK::test_m", "pkg/test_b.py")


def test_validate_refuses_every_bad_entry(root: Path) -> None:
    with pytest.raises(et.ExactTestsRefused) as info:
        et.validate(
            root,
            ["pkg/test_gone.py", "pkg/test_a.py::test_nope", "../x/test_o.py", "pkg/helper.py", "pkg/test_b.py"],
        )
    text = "\n".join(info.value.problems)
    for bad in ("pkg/test_gone.py", "test_nope", "../x/test_o.py", "pkg/helper.py"):
        assert bad in text
    assert len(info.value.problems) == 4


def test_validate_refuses_empty_and_non_list(root: Path) -> None:
    for raw in ([], None, "pkg/test_a.py"):
        with pytest.raises(et.ExactTestsRefused):
            et.validate(root, raw)


def test_validate_created_allows_absent_file(root: Path) -> None:
    assert et.validate(root, ["pkg/test_new.py"], created=["pkg/test_new.py"]) == ("pkg/test_new.py",)
    with pytest.raises(et.ExactTestsRefused):
        et.validate(root, ["pkg/test_new.py"])


def test_pin_round_trip_and_conflict(root: Path) -> None:
    assert et.read_pin(root, "run-1") is None
    tests = ("pkg/test_a.py", "pkg/test_b.py::test_two")
    et.write_pin(root, "run-1", tests)
    assert et.read_pin(root, "run-1") == tests
    et.write_pin(root, "run-1", tests)
    with pytest.raises(et.ExactTestsPinError):
        et.write_pin(root, "run-1", ("pkg/test_b.py",))
    assert et.read_pin(root, "run-2") is None


def test_pin_tampered_or_unreadable_raises(root: Path) -> None:
    path = et.write_pin(root, "run-1", ("pkg/test_a.py",))
    body = json.loads(path.read_text(encoding="utf-8"))
    body["tests"] = ["pkg/test_b.py"]
    path.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(et.ExactTestsPinError):
        et.read_pin(root, "run-1")
    path.write_text("not json", encoding="utf-8")
    with pytest.raises(et.ExactTestsPinError):
        et.read_pin(root, "run-1")
    body["tests"] = []
    path.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(et.ExactTestsPinError):
        et.read_pin(root, "run-1")


def test_covers() -> None:
    assert et.covers(["a/test_x.py"], "a/test_x.py::test_y")
    assert et.covers(["a/test_x.py::test_y"], "a/test_x.py::test_y")
    assert et.covers(["a/test_x.py::test_y"], "a/test_x.py::test_y[1]")
    assert not et.covers(["a/test_x.py::test_y[1]"], "a/test_x.py::test_y[2]")
    assert not et.covers(["a/test_x.py::test_y"], "a/test_x.py::test_z")
    assert not et.covers(["a/test_x.py::test_y"], "a/test_x.py")
    assert not et.covers(["a/test_x.py"], "a/test_z.py")


def test_narrow_keeps_listed_nodes_and_skips_unlisted() -> None:
    tests = ["a/test_x.py::test_y", "a/test_x.py::test_z", "b/test_q.py"]
    kept, skipped = et.narrow(tests, ["a/test_x.py", "c/test_n.py", "b/test_q.py::test_k"])
    assert kept == ["a/test_x.py::test_y", "a/test_x.py::test_z", "b/test_q.py"]
    assert skipped == ["c/test_n.py"]


def test_drift() -> None:
    tests = ["a/test_x.py::test_y", "b/test_q.py"]
    assert et.drift(tests, ["a/test_x.py::test_y", "b/test_q.py::test_k"]) == []
    assert et.drift(tests, ["a/test_x.py", "c/test_n.py", "a/test_x.py::test_w"]) == [
        "a/test_x.py",
        "c/test_n.py",
        "a/test_x.py::test_w",
    ]
