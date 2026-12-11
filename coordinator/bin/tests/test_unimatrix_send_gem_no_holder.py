"""`unimatrix-send.py --gem` with no usable holder prints "no live G-EM" and never a blank `--to` command; the reach
hint names the launcher for the host (the `.exe` on Windows).

Default path: `us.main(["--gem"])` and the off-box miss route over a stubbed gem_holder; no router is contacted.
"""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_gem_no_holder", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)


def _resolve(monkeypatch, state, cands):
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    monkeypatch.setattr(us, "_router", lambda: (_ for _ in ()).throw(AssertionError("router contacted")))
    monkeypatch.setattr(us._core_module("gem_holder"), "resolve", lambda rows, **kw: {"state": state, "candidates": cands})


def test_vacant_seat_prints_no_live_gem_and_no_command(monkeypatch, capsys) -> None:
    _resolve(monkeypatch, "vacant", [])
    assert us.main(["--gem"]) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and "no live G-EM" in cap.err and "--to" not in cap.err


@pytest.mark.parametrize("cand", [
    {"name": "", "address": "", "box": "", "evidence": "record"},
    {"name": "  ", "address": None, "box": "mac", "evidence": "roster-name"},
])
def test_live_record_with_blank_address_and_name_is_vacant_not_a_blank_to(monkeypatch, capsys, cand) -> None:
    _resolve(monkeypatch, "live", [cand])
    assert us.main(["--gem"]) == 1
    cap = capsys.readouterr()
    assert "reach:" not in cap.out and "--to  " not in cap.out + cap.err
    assert "no live G-EM" in cap.err


def test_live_record_with_an_address_still_prints_the_reach_command(monkeypatch, capsys) -> None:
    _resolve(monkeypatch, "live", [{"name": "group-em-1", "address": "group-em-1.mac", "box": "mac", "evidence": "record"}])
    assert us.main(["--gem"]) == 0
    assert f"reach: {us._launcher()} --to group-em-1.mac '<message>'" in capsys.readouterr().out


@pytest.mark.parametrize("state,cands,expected", [
    ("live", [{"name": "", "address": ""}], "--gem"),
    ("vacant", [], "--gem"),
    ("live", [{"name": "group-em-1", "address": "group-em-1.mac"}], "--to group-em-1.mac"),
])
def test_relay_route_never_carries_a_blank_target(monkeypatch, state, cands, expected) -> None:
    _resolve(monkeypatch, state, cands)
    route = us._relay_route()
    assert expected in route and "--to  " not in route
