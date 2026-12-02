"""red_attribution.attribute classifies a failing node as own, foreign-live-edited or foreign, and the existing text attribution keeps working."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, red_attribution as ra

RUN = "warp-x-20261201T000000-aaaaaa"
PEER = "warp-y-20261201T000001-bbbbbb"
TEST = "pkg/tests/test_thing.py"
NODE = TEST + "::test_it"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "pkg" / "tests").mkdir(parents=True)
    (tmp_path / "pkg" / "thing.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / TEST).write_text("from pkg.thing import X\n\ndef test_it():\n    assert X\n", encoding="utf-8")
    return tmp_path


def _owner(monkeypatch: pytest.MonkeyPatch, holder: str | None) -> list:
    calls: list = []

    def fake(root, path, *, exclude_run_id, include_waiting=False):
        calls.append((path, exclude_run_id))
        return {"run_id": holder, "state": "live" if holder else None}

    monkeypatch.setattr(co_tenant_owner, "owner_of", fake)
    return calls


def test_test_file_in_run_writes_is_own(root, monkeypatch):
    _owner(monkeypatch, PEER)
    assert ra.attribute(root, RUN, NODE, [TEST]) == ra.RedAttribution("own")


def test_code_under_the_test_in_run_writes_is_own(root, monkeypatch):
    _owner(monkeypatch, PEER)
    assert ra.attribute(root, RUN, NODE, ["pkg/thing.py"]).kind == "own"


def test_directory_write_covers_the_test(root, monkeypatch):
    _owner(monkeypatch, None)
    assert ra.attribute(root, RUN, NODE, ["pkg/"]).kind == "own"


def test_test_dirty_in_a_live_peer_is_foreign_live_edited(root, monkeypatch):
    calls = _owner(monkeypatch, PEER)
    got = ra.attribute(root, RUN, NODE, ["other/file.py"])
    assert got == ra.RedAttribution("foreign-live-edited", PEER)
    assert calls == [(TEST, RUN)]


def test_no_live_holder_is_foreign(root, monkeypatch):
    _owner(monkeypatch, None)
    assert ra.attribute(root, RUN, NODE, ["other/file.py"]) == ra.RedAttribution("foreign", None)


def test_unrelated_write_does_not_make_it_own(root, monkeypatch):
    _owner(monkeypatch, None)
    assert ra.attribute(root, RUN, NODE, ["pkg/thing_other.py"]).kind == "foreign"


def test_own_beats_live_holder_and_missing_test_file_is_foreign(root, monkeypatch):
    _owner(monkeypatch, None)
    assert ra.attribute(root, RUN, "pkg/tests/test_gone.py::t", ["pkg/thing.py"]).kind == "foreign"


def test_own_wins_over_a_live_holder_without_consulting_the_owner(root, monkeypatch):
    calls = _owner(monkeypatch, PEER)
    assert ra.attribute(root, RUN, NODE, [TEST]).kind == "own"
    assert calls == []


def test_halted_holder_is_not_live_through_real_owner_of(root, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(root / "settings"))
    (root / ".git").mkdir()
    assert ra.attribute(root, RUN, NODE, ["other/file.py"]).kind == "foreign"


def test_existing_text_attribution_api_unchanged():
    assert ra.names_own_path_in_output({NODE: "boom in pkg/thing.py"}, [NODE], ["pkg/thing.py"]) == {NODE}
    assert ra.names_own_path_in_output({NODE: "boom in elsewhere.py"}, [NODE], ["pkg/thing.py"]) == set()
    assert ra.names_own_path("", [NODE], [TEST]) == {NODE}
