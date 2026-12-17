"""minted_shells.startable / startable_ids: a session's minted never-started runs, and the --startable-for CLI."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ask_spool import minted_shells
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir, write_run_stage_at


def _mint(root, run_id, session_id, stage="minted"):
    rec = record_dir(root, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rec, stage, session_id=session_id)
    return rec


def _ids(rows):
    return [r["run_id"] for r in rows]


def test_startable_lists_only_the_sessions_minted_runs(tmp_path):
    _mint(tmp_path, "ask-mine", "sess-a")
    _mint(tmp_path, "ask-theirs", "sess-b")
    assert _ids(minted_shells.startable(tmp_path, "sess-a")) == ["ask-mine"]
    assert _ids(minted_shells.startable(tmp_path, "sess-b")) == ["ask-theirs"]
    assert minted_shells.startable(tmp_path, "sess-none") == []
    assert minted_shells.startable(tmp_path, "") == []


def test_submitter_session_id_also_matches(tmp_path):
    rec = _mint(tmp_path, "ask-sub", "sess-spawner")
    data = json.loads((rec / "run-stage.json").read_text(encoding="utf-8"))
    data["submitter_session_id"] = "sess-submit"
    (rec / "run-stage.json").write_text(json.dumps(data), encoding="utf-8")
    assert _ids(minted_shells.startable(tmp_path, "sess-submit")) == ["ask-sub"]
    assert _ids(minted_shells.startable_ids(tmp_path, "sess-submit", ["ask-sub"])) == ["ask-sub"]


def test_past_minted_or_with_run_dir_is_not_startable(tmp_path):
    _mint(tmp_path, "ask-staged", "sess-a", stage="staged")
    _mint(tmp_path, "ask-rundir", "sess-a")
    (tmp_path / RUN_DIR_ROOT / "ask-rundir").mkdir(parents=True)
    assert minted_shells.startable(tmp_path, "sess-a") == []
    assert minted_shells.startable_ids(tmp_path, "sess-a", ["ask-staged", "ask-rundir"]) == []


def test_startable_ids_names_only_the_given_runs_and_never_scans(tmp_path, monkeypatch):
    _mint(tmp_path, "ask-one", "sess-a")
    _mint(tmp_path, "ask-two", "sess-a")

    real = minted_shells.os.scandir

    def guarded(path, *a, **k):
        assert str(path).replace("\\", "/").rstrip("/") != str(record_dir(tmp_path, "x").parent).replace("\\", "/")
        return real(path, *a, **k)

    monkeypatch.setattr(minted_shells.os, "scandir", guarded)
    monkeypatch.setattr(minted_shells, "shells", lambda *a, **k: (_ for _ in ()).throw(AssertionError("scan")))
    rows = minted_shells.startable_ids(tmp_path, "sess-a", ["ask-one", "ask-one", "../x", "ask-missing", 7])
    assert _ids(rows) == ["ask-one"]
    assert set(rows[0]) == {"run_id", "sizing", "age_s"}


def test_never_raises_on_missing_root(tmp_path):
    gone = tmp_path / "nope"
    assert minted_shells.startable(gone, "sess-a") == []
    assert minted_shells.startable_ids(gone, "sess-a", ["ask-x"]) == []


def test_cli_startable_for_prints_then_nothing_once_past_minted(tmp_path, capsys):
    rec = _mint(tmp_path, "ask-cli", "sess-a")
    assert minted_shells.main(["--repo", str(tmp_path), "--startable-for", "sess-a"]) == 0
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [r["run_id"] for r in lines] == ["ask-cli"]
    assert minted_shells.main(["--repo", str(tmp_path), "--startable-for", "sess-b"]) == 0
    assert capsys.readouterr().out == ""
    write_run_stage_at(rec, "staged")
    assert minted_shells.main(["--repo", str(tmp_path), "--startable-for", "sess-a"]) == 0
    assert capsys.readouterr().out == ""
