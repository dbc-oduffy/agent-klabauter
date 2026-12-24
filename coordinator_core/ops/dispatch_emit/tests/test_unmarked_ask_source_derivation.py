"""An unmarked raw ask runs relayed with no turn-log read; an explicit pm marking is verified against the log."""

from __future__ import annotations

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.ops import baton_pm_turns as pm_turns
from coordinator_core.ops.dispatch_emit import ask_compose, op
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_TEXT_FILE, RELAYED_ASK_FILE, record_dir

SID = "11111111-2222-3333-4444-555555555555"
TURN = "please make the widget faster and keep the old behaviour intact"
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"


def _git_skeleton(root) -> None:
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git_skeleton(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SID)
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return tmp_path


def _seed(root, text=TURN) -> None:
    pm_turns.log_path(SID, str(root)).parent.mkdir(parents=True, exist_ok=True)
    assert pm_turns.append_turn(text, session_id=SID, cwd=str(root))["ok"]


def _emit(repo, **params):
    out = op._dispatch_emit({**params}, repo_root=repo)
    records = record_dir(repo, out["run_id"])
    return out, records


def test_unmarked_ask_with_no_recorded_turn_runs_relayed(repo) -> None:
    out, records = _emit(repo, ask="add a thing")
    assert out["ask_source"] == "relayed" and "pm_verification" not in out
    assert (records / RELAYED_ASK_FILE).is_file() and not (records / ASK_TEXT_FILE).exists()


def test_unmarked_ask_equal_to_a_recorded_turn_runs_relayed(repo) -> None:
    _seed(repo)
    out, records = _emit(repo, ask=TURN)
    assert out["ask_source"] == "relayed" and "pm_verification" not in out
    assert (records / RELAYED_ASK_FILE).is_file() and not (records / ASK_TEXT_FILE).exists()


def test_unmarked_ask_reads_no_turn_log(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(repo)

    def boom(*_a, **_k):
        raise AssertionError("turn log read for an unmarked ask")

    monkeypatch.setattr(pm_turns, "_load", boom)
    monkeypatch.setattr(pm_turns, "log_path", boom)
    out, _ = _emit(repo, ask=TURN)
    assert out["ask_source"] == "relayed"


def test_pm_marked_ask_matching_a_turn_runs_pm_matched(repo) -> None:
    _seed(repo)
    out, records = _emit(repo, ask=TURN, ask_source="pm")
    assert out["ask_source"] == "pm" and out["pm_verification"] == "matched"
    assert (records / ASK_TEXT_FILE).is_file() and not (records / RELAYED_ASK_FILE).exists()


def test_pm_marked_ask_quoting_no_turn_is_admitted_and_recorded_unreconciled(repo) -> None:
    _seed(repo)
    out, records = _emit(repo, ask="unrecorded words that nobody said", ask_source="pm")
    assert out["ask_source"] == "pm" and out["pm_verification"] == "unmatched-admitted"
    assert "quotes no recorded PM turn" in out["pm_advisory"]
    assert out["pm_turn_recorded"] is not None
    assert (records / ASK_TEXT_FILE).is_file()


def test_pm_unmatched_advisory_shows_nearest_turn_and_diff(repo) -> None:
    _seed(repo)
    near = TURN.replace("faster", "slower")
    out, _ = _emit(repo, ask=near, ask_source="pm")
    text = out["pm_advisory"]
    assert out["pm_verification"] == "unmatched-admitted"
    assert "Nearest recorded turn" in text and repr(TURN)[1:40] in text


def test_pm_ask_of_joined_verbatim_turns_emits(repo) -> None:
    other = "also remember the rollback plan before shipping"
    _seed(repo)
    _seed(repo, other)
    out, records = _emit(repo, ask=f"{TURN} / {other}", ask_source="pm")
    assert out["ask_source"] == "pm" and out["pm_verification"] == "matched"
    assert (records / ASK_TEXT_FILE).is_file()


def test_pm_joined_ask_with_one_bad_piece_is_admitted_unreconciled(repo) -> None:
    _seed(repo)
    out, _ = _emit(repo, ask=f"{TURN} / words nobody said at all", ask_source="pm")
    assert out["pm_verification"] == "unmatched-admitted"
    assert "quotes no recorded PM turn" in out["pm_advisory"]


def test_pm_marked_ask_with_no_log_runs_pm_unverifiable(repo) -> None:
    out, _ = _emit(repo, ask="unrecorded words", ask_source="pm")
    assert out["ask_source"] == "pm" and out["pm_verification"] == "unverifiable"


def test_session_root_locates_the_turn_log_of_another_repo(repo, tmp_path_factory: pytest.TempPathFactory) -> None:
    other = tmp_path_factory.mktemp("target")
    _git_skeleton(other)
    _seed(repo)
    out, _ = _emit(other, ask=TURN, ask_source="pm", session_root=str(repo))
    assert out["pm_verification"] == "matched"
    bare = tmp_path_factory.mktemp("bare")  # a second target: the same ask at `other` would dedupe onto its run
    _git_skeleton(bare)
    out, _ = _emit(bare, ask=TURN, ask_source="pm")
    assert out["pm_verification"] == "unverifiable"


def test_relayed_is_honoured_whatever_the_log_holds(repo) -> None:
    _seed(repo)
    out, _ = _emit(repo, ask=TURN, ask_source="relayed")
    assert out["ask_source"] == "relayed" and "pm_verification" not in out


def _held_run(repo, monkeypatch: pytest.MonkeyPatch, held_source: str | None) -> str:
    """One unfired minted run of the ask, its record dir stamped with `held_source` (None: no ask file)."""
    import time

    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    run_id = "ask-20261204T000000-aaaaaa"
    script = repo / "scratch" / "warp" / "held.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("x", encoding="utf-8")
    rec = record_dir(repo, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    if held_source:
        (rec / (RELAYED_ASK_FILE if held_source == "relayed" else ASK_TEXT_FILE)).write_text("add a thing", encoding="utf-8")
    record = {
        "run_id": run_id, "ask_sha256": op.ask_identity_hash("add a thing"),
        "minted_at": time.time(), "script_path": str(script),
    }
    monkeypatch.setattr(run_token, "held_records_for", lambda root, **_k: [record])
    monkeypatch.setattr(warp_live, "_launch_dirs", lambda *a, **k: [])
    monkeypatch.setattr(warp_live, "_unfired", lambda *a, **k: True)
    return run_id


@pytest.mark.parametrize("held,stated", [("relayed", "pm"), ("pm", "relayed")])
def test_a_resend_stating_the_other_source_folds_into_no_run(repo, monkeypatch, held: str, stated: str) -> None:
    _held_run(repo, monkeypatch, held)
    assert op._resend_holder(repo, None, "add a thing", None, {}, stated) is None


@pytest.mark.parametrize("source", ["pm", "relayed"])
def test_a_resend_stating_the_same_source_still_folds_into_its_run(repo, monkeypatch, source: str) -> None:
    run_id = _held_run(repo, monkeypatch, source)
    assert op._resend_holder(repo, None, "add a thing", None, {}, source) == run_id


def test_a_holder_stamping_no_source_still_folds(repo, monkeypatch) -> None:
    run_id = _held_run(repo, monkeypatch, None)
    assert op._resend_holder(repo, None, "add a thing", None, {}, "pm") == run_id


def test_relayed_beside_a_sizing_path_is_still_refused(repo) -> None:
    with pytest.raises(ValueError, match="relayed"):
        op._dispatch_emit(
            {"ask": True, "sizing_path": "state/sizings/x.yaml", "ask_source": "relayed"}, repo_root=repo
        )


def test_a_submit_omitting_ask_source_reads_as_relayed_through_the_resend_reply(repo, monkeypatch) -> None:
    _held_run(repo, monkeypatch, "pm")
    assert op._resent_live_emit({}, repo, None, "add a thing") is None


def test_a_submit_omitting_ask_source_still_folds_into_a_relayed_holder(repo, monkeypatch) -> None:
    run_id = _held_run(repo, monkeypatch, "relayed")
    seen: list = []
    monkeypatch.setattr(op, "_resend_holder", lambda *a, **k: seen.append(a[5]) or run_id)
    try:
        op._resent_live_emit({}, repo, None, "add a thing")
    except Exception:
        pass
    assert seen == ["relayed"]


def test_an_unreadable_record_dir_reads_as_unstamped_so_the_holder_folds(repo, monkeypatch) -> None:
    run_id = _held_run(repo, monkeypatch, "relayed")

    def boom(*a, **k):
        raise OSError("unreadable")

    monkeypatch.setattr(op, "record_dir", boom)
    assert op._holder_source(repo, run_id) is None
