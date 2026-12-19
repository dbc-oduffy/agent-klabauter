"""`review.reverify` exports failing non-gating (designed_red) ids as `designed_red`, never reverting or
leaving them `unattributed`, and still reverts or flags an unmarked red."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops.dispatch_emit import review_edits
from coordinator_core.ops.review_test_blocker import from_reverify
from coordinator_core.ops.tests.test_review_reverify import (  # noqa: F401  (world is a fixture)
    BASE, PREFIX, SESSION, _revert, world,
)

MARKED_SRC = "import pytest\n\n\n@pytest.mark.designed_red\ndef test_n():\n    assert False\n"
PLAIN_SRC = "def test_n():\n    assert False\n"
NEW = "tests/test_new.py::test_n"
PLAIN_NODE = "tests/test_plain.py::test_p"


def _created(root: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> Path:
    new = root / "tests/test_new.py"
    new.write_text(source, encoding="utf-8")
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {"tests/test_new.py": "a1"})
    return new


def _record(root: Path, out: dict) -> dict:
    return json.loads((root / out["record"]).read_text(encoding="utf-8"))


def test_only_designed_red_is_exported_and_never_reverted(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _declared = world
    new = _created(root, monkeypatch, MARKED_SRC)
    out = _revert(root, [NEW])
    assert out["error"] is None
    assert out["designed_red"] == [NEW]
    assert out["reverted"] == [] and out["unattributed"] == []
    assert new.read_text(encoding="utf-8") == MARKED_SRC
    assert _record(root, out)["designed_red"] == [NEW]
    assert from_reverify({**out, "failing": [NEW]}, str(root)) == []


def test_unmarked_red_in_the_same_shape_is_still_reverted(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _declared = world
    new = _created(root, monkeypatch, PLAIN_SRC)
    out = _revert(root, [NEW])
    assert out["designed_red"] == []
    assert [(e["path"], e["action"]) for e in out["reverted"]] == [("tests/test_new.py", "removed")]
    assert not new.exists()


def test_designed_red_is_not_unattributed_but_an_unmarked_peer_is(world) -> None:
    root, _orig, _declared = world
    (root / "tests/test_other.py").write_text(MARKED_SRC, encoding="utf-8")
    marked = "tests/test_other.py::test_n"
    out = _revert(root, [marked, PLAIN_NODE])
    assert out["designed_red"] == [marked]
    assert marked not in out["unattributed"]
    assert out["unattributed"] == [PLAIN_NODE]


def test_designed_red_record_is_a_sorted_union_with_prior(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _declared = world
    _created(root, monkeypatch, MARKED_SRC)
    first = _revert(root, [NEW])
    (root / "tests/test_aaa.py").write_text(MARKED_SRC, encoding="utf-8")
    second = _revert(root, ["tests/test_aaa.py::test_n"])
    assert second["designed_red"] == ["tests/test_aaa.py::test_n"]
    assert _record(root, second)["designed_red"] == ["tests/test_aaa.py::test_n", NEW]
    assert first["designed_red"] == [NEW]


def test_zero_ran_verdict_is_not_designed_red(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _declared = world
    _created(root, monkeypatch, MARKED_SRC)
    out = _revert(root, [NEW], failing_output={NEW: "unverified: ran 0 times"})
    assert out["designed_red"] == []
    assert NEW in out["test_infra_failure"]


def test_unreadable_node_file_is_not_designed_red(world) -> None:
    root, _orig, _declared = world
    out = _revert(root, ["tests/test_missing.py::test_n"])
    assert out["designed_red"] == []
