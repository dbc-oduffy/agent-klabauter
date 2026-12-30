"""land_run._superseded finds earlier same-sizing runs without opening runs indexed to another sizing."""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest

from coordinator_core.git import scoped_worktree_status as sws
from coordinator_core.ops.dispatch_emit import land_run, requirements_ledger, run_token

SIZING = "state/sizings/2026-11/2026-11-01-mine.yaml"
OTHER = "state/sizings/2026-11/2026-11-01-other-mine.yaml"
RUN_ID = "ask-20261120T000000-bbbbbb"


def _run_dir(root: Path, run_id: str) -> Path:
    return root / land_run.RECORD_DIR_ROOT / run_id


def _indexed(root: Path, run_id: str, sizing: str) -> None:
    requirements_ledger._write_run(_run_dir(root, run_id), {"sizing_rel": sizing})


def _unindexed(root: Path, run_id: str, sizing: str) -> None:
    d = _run_dir(root, run_id)
    d.mkdir(parents=True)
    (d / "run.json").write_text('{"sizing_rel": "%s"}' % sizing, encoding="utf-8")


def _others(root: Path, count: int) -> list:
    ids = [f"ask-202611{1 + i % 18:02d}T0000{i % 60:02d}-{i:06x}" for i in range(count)]
    for run_id in ids:
        _indexed(root, run_id, OTHER)
    return ids


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stands in for the token store; records the run ids whose tokens were asked for."""
    state = {"live": set(), "asked": []}

    def held_records_for(root, *, run_ids=None, **_kw):
        state["asked"].append(set(run_ids))
        return [{"run_id": r} for r in sorted(state["live"] & set(run_ids))]

    monkeypatch.setattr(run_token, "held_records_for", held_records_for)
    monkeypatch.setattr(run_token, "held_records", lambda *a, **k: pytest.fail("opened every held token"))
    monkeypatch.setattr(
        sws,
        "scoped_worktree_status",
        lambda root, a, dirs, b: ([f"{d}/run.json" for d in dirs], None),
    )
    return state


def _scan(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple:
    opened: list = []
    real_open, real_read = builtins.open, Path.read_text

    def note(path) -> None:
        text = str(path).replace("\\", "/")
        if text.endswith("/run.json"):
            opened.append(text.rsplit("/", 2)[-2])

    def spy_open(file, *a, **k):
        note(file)
        return real_open(file, *a, **k)

    def spy_read(self, *a, **k):
        note(self)
        return real_read(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(builtins, "open", spy_open)
        m.setattr(Path, "read_text", spy_read)
        names, _extra = land_run._superseded(root, RUN_ID, SIZING, None, run_token)
    return names, set(opened)


@pytest.mark.parametrize("count", [3, 60])
def test_no_run_json_or_token_of_another_sizing_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: dict, count: int
) -> None:
    mine = "ask-20261110T000000-aaaaaa"
    _indexed(tmp_path, mine, SIZING)
    _others(tmp_path, count)

    names, opened = _scan(tmp_path, monkeypatch)

    assert names == (mine,)
    assert opened == {mine}
    assert held["asked"] == [{mine}]


def test_a_live_run_of_the_same_sizing_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: dict
) -> None:
    ended, live = "ask-20261110T000000-aaaaaa", "ask-20261111T000000-cccccc"
    _indexed(tmp_path, ended, SIZING)
    _indexed(tmp_path, live, SIZING)
    held["live"] = {live}

    assert _scan(tmp_path, monkeypatch)[0] == (ended,)


def test_an_unindexed_run_is_read_returned_and_then_indexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: dict
) -> None:
    mine, foreign = "ask-20261110T000000-aaaaaa", "ask-20261111T000000-cccccc"
    _unindexed(tmp_path, mine, SIZING)
    _unindexed(tmp_path, foreign, OTHER.replace("other-mine", "unrelated"))

    names, opened = _scan(tmp_path, monkeypatch)
    again, reopened = _scan(tmp_path, monkeypatch)

    assert names == again == (mine,)
    assert opened == {mine, foreign}
    assert reopened == {mine}


def test_a_run_json_rewritten_outside_the_writer_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: dict
) -> None:
    run = "ask-20261110T000000-aaaaaa"
    _indexed(tmp_path, run, OTHER)
    (_run_dir(tmp_path, run) / "run.json").write_text('{"sizing_rel": "%s"}' % SIZING, encoding="utf-8")

    assert _scan(tmp_path, monkeypatch)[0] == (run,)


def test_held_records_for_narrows_by_run_id(tmp_path: Path) -> None:
    assert run_token.held_records_for(tmp_path, run_ids=frozenset()) == []
