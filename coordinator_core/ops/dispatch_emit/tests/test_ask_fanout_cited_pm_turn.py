"""dispatch.ask_fanout: an asks item citing `pm_turn_ref` is pm only when the cited session's turn holds the
ask byte-for-byte; any other cited item is stamped relayed, and an uncited pm item keeps its refusal."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import baton_pm_turns as PT
from coordinator_core.ops.dispatch_emit import ask_fanout as mod
from coordinator_core.session_baton import store

CITED = "EM-SID"
HERE = "peer-sid"
PM_WORDS = "please make the engine verify cross session verbatims by hash and nothing else at all"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    for sid in (CITED, HERE):
        (tmp_path / "hub" / sid).mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    assert PT.append_turn("an earlier unrelated prompt from the PM", session_id=CITED)["ok"]
    assert PT.append_turn(PM_WORDS, session_id=CITED)["ok"]
    return tmp_path


def _go(repo: Path, ask: str, ref=None, source: str | None = "pm"):
    item: dict = {"ask": ask, "writes": ["a.py"]}
    if source:
        item["source"] = source
    if ref is not None:
        item["pm_turn_ref"] = ref
    return mod.fanout({"asks": [item], "session_id": HERE}, repo)


def _doc(repo: Path, out: dict) -> dict:
    return yaml.safe_load((repo / out["ready"][0]["sizing"]).read_text(encoding="utf-8"))


def _ref(turn: int = 1, sid: str = CITED) -> dict:
    return {"session_id": sid, "turn": turn}


def _assert_relayed(doc: dict) -> None:
    assert "pm_verbatims" not in doc
    assert doc["em_analysis"]["ask_source"] == "relayed"
    assert "pm_turn_ref unverified" in doc["em_analysis"]["pm_turn_ref_unverified"]


def test_byte_match_is_pm_and_records_the_citation(repo: Path) -> None:
    out = _go(repo, PM_WORDS, _ref())
    assert out["exit_code"] == 0, out
    doc = _doc(repo, out)
    assert doc["pm_verbatims"][0]["text"] == PM_WORDS
    assert "relayed_text" not in doc["em_analysis"]
    digest = hashlib.sha256(PM_WORDS.encode("utf-8")).hexdigest()
    assert doc["em_analysis"]["pm_turn_ref"] == f"{CITED} sha256:{digest}"


@pytest.mark.parametrize("ask", [PM_WORDS + " ", PM_WORDS.replace("verify", "check"), PM_WORDS.upper()])
def test_drift_or_paraphrase_is_stamped_relayed(repo: Path, ask: str) -> None:
    out = _go(repo, ask, _ref())
    assert out["exit_code"] == 0, out
    _assert_relayed(_doc(repo, out))


def test_wrong_turn_index_is_stamped_relayed(repo: Path) -> None:
    out = _go(repo, PM_WORDS, _ref(turn=0))
    assert out["exit_code"] == 0, out
    _assert_relayed(_doc(repo, out))


def test_unknown_session_is_stamped_relayed(repo: Path) -> None:
    out = _go(repo, PM_WORDS, _ref(sid="no-such-session"))
    assert out["exit_code"] == 0, out
    _assert_relayed(_doc(repo, out))


def test_relayed_item_with_a_valid_ref_stays_relayed(repo: Path) -> None:
    for source in ("relayed", None):
        out = _go(repo, PM_WORDS, _ref(), source=source)
        assert out["exit_code"] == 0, out
        doc = _doc(repo, out)
        assert "pm_verbatims" not in doc
        assert doc["em_analysis"]["ask_source"] == "relayed"
        assert "pm_turn_ref" not in doc["em_analysis"]


@pytest.mark.parametrize("ref", ["EM-SID", [CITED, 1], {"session_id": CITED}, {"turn": 1},
                                 {"session_id": "../x", "turn": 1}, {"session_id": CITED, "turn": "1"},
                                 {"session_id": CITED, "turn": True}, {"session_id": 5, "turn": 1}])
def test_malformed_ref_is_refused_before_any_write(repo: Path, ref) -> None:
    out = _go(repo, PM_WORDS, ref)
    assert out["exit_code"] == 1
    assert "pm_turn_ref must be" in out["error"]
    assert not (repo / "state").exists()


def test_uncited_pm_item_with_no_match_keeps_the_existing_refusal(repo: Path) -> None:
    out = _go(repo, PM_WORDS)
    assert out["exit_code"] == 1
    assert "holds no PM turn this session recorded" in out["error"]


def test_cited_session_log_is_not_marked_sized(repo: Path) -> None:
    log = PT.log_path(CITED)
    before = log.read_bytes()
    assert _go(repo, PM_WORDS, _ref())["exit_code"] == 0
    assert log.read_bytes() == before
