"""close-residue-check calls the live engine ops with params they accept and reads their real shapes."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_SCRIPT = Path(__file__).resolve().parents[1] / "close-residue-check.py"
_spec = importlib.util.spec_from_file_location("close_residue_check_contract", _SCRIPT)
crc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = crc
_spec.loader.exec_module(crc)

_CATALOG_PARAMS = {"session.peer_roster": {"repo_root"}}


def _engine(replies: dict, seen: list):
    def invoke(op: str, params: dict):
        seen.append(op)
        allowed = _CATALOG_PARAMS.get(op)
        if allowed is not None and set(params) - allowed:
            return None
        return replies.get(op)
    return invoke


def test_the_roster_call_names_only_params_the_op_accepts(monkeypatch, tmp_path: Path) -> None:
    rows = [
        {"session_id": "me", "is_self": True, "cwd": str(tmp_path)},
        {"session_id": "peer", "is_self": False, "cwd": str(tmp_path / "sub"), "address": "peer-addr"},
    ]
    monkeypatch.setattr(crc, "_invoke", _engine({"session.peer_roster": {"rows": rows}}, []))
    assert crc.peers_in_repo(tmp_path, "me") == ["peer-addr"]


def test_the_offers_own_paths_and_adoption_groups_are_the_commit_groups(monkeypatch, tmp_path: Path) -> None:
    offer = {
        "dry_run": True,
        "safe_paths": ["a.py"],
        "adoption_groups": [{"paths": ["docs/x.md"], "message": "adopt docs"}],
        "gitignore_candidates": ["junk/"],
        "sole_em": True,
    }
    seen: list = []
    monkeypatch.setattr(crc, "_invoke", _engine({"session.safe_commit_offer": offer}, seen))
    verdict = crc.evaluate(
        tmp_path, "me", sole_em=True,
        get_dirty=lambda _r: ["a.py", "docs/x.md", "stray.txt"],
    )
    assert seen == ["session.safe_commit_offer"]
    assert [g["paths"] for g in verdict["groups"]] == [["a.py"], ["docs/x.md"]]
    assert verdict["gitignore_candidates"] == ["junk/"]
    assert verdict["residue"] == ["stray.txt"]
    assert verdict["reason"] == "residue-outside-groups"


def test_an_errored_offer_reads_as_no_engine(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(crc, "_invoke", _engine({"session.safe_commit_offer": {"error": "no session"}}, []))
    assert crc.engine_residue(tmp_path, "me") is None


def test_an_offer_that_says_not_sole_em_never_refuses_on_its_adoption_groups(monkeypatch, tmp_path: Path) -> None:
    offer = {"safe_paths": [], "adoption_groups": [{"paths": ["state/warp/x.json"], "message": "m"}], "sole_em": False}
    monkeypatch.setattr(crc, "_invoke", _engine({"session.safe_commit_offer": offer}, []))
    verdict = crc.evaluate(tmp_path, "me", sole_em=True, get_dirty=lambda _r: ["state/warp/x.json", "stray.txt"])
    assert verdict["refuse"] is False
    assert verdict["reason"] == "peers-live"
