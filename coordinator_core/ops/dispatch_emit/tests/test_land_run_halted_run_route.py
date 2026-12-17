"""dispatch.land_run names the landed route when a scriptless or unreviewed land targets a halted run."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.halted_run_route import route_line
import pytest

RUN = "ask-20261023T121013-e7c4ae"


def _halt(root: Path, run_id: str, status: str = "halted") -> None:
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True)
    (d / "halted.json").write_text(
        json.dumps({"status": status, "halted": "ledger-check", "sizing_rel": "state/sizings/x.yaml"}),
        encoding="utf-8",
    )


def _digest(tmp_path: Path, params: dict) -> str:
    path = tmp_path / "out.json"
    path.write_text(json.dumps({"result": {"next_action": {"params": params}}}), encoding="utf-8")
    return str(path)


def _land(root: Path, params: dict) -> dict:
    return land_run._handler(params, repo_root=root / ".git")


def test_scriptless_land_of_halted_run_names_route(tmp_path: Path) -> None:
    _halt(tmp_path, RUN)
    out = _land(tmp_path, {"task_output_path": _digest(tmp_path, {"run_id": RUN, "ledger_verdict": "drifted"})})
    assert out["refused"] == "halted-run"
    assert f"{RUN} halted at ledger-check" in out["error"]
    assert route_line(RUN) in out["error"]


def test_scriptless_land_of_unhalted_run_keeps_generic_refusal(tmp_path: Path) -> None:
    _halt(tmp_path, RUN, status="landed")
    out = _land(tmp_path, {"task_output_path": _digest(tmp_path, {"run_id": RUN})})
    assert out.get("refused") != "halted-run"
    assert "script_path" in out["error"]


def _halt_withheld(root: Path, run_id: str, withheld: dict) -> None:
    _halt(root, run_id)
    p = root / "state" / "warp" / run_id / "halted.json"
    marker = json.loads(p.read_text(encoding="utf-8"))
    marker["run_artifacts"] = {"withheld": withheld}
    p.write_text(json.dumps(marker), encoding="utf-8")


def test_land_only_ask_with_withheld_work_commits_halted_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit

    _halt_withheld(tmp_path, RUN, {"a/b.py": "held"})
    seen = {}

    def fake(worktree_root, repo_root, params) -> dict[str, bool]:
        seen.update(params)
        return {"ok": True}

    monkeypatch.setattr(halted_record_commit, "commit_halted_record", fake)
    out = _land(tmp_path, {"task_output_path": _digest(tmp_path, {"run_id": RUN})})
    assert out["ok"] is True
    assert seen["halted_by"]["halted"] == "ledger-check"


def _named_ops(text: str) -> "set[str]":
    import re

    return set(re.findall(r"dispatch\.[a-z_]+", text))


@pytest.mark.parametrize("scenario", ["no-leg", "land-remainder-refused", "landed"])
def test_land_run_refusal_route_terminates_in_the_op_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    from coordinator_core.git import commit
    from coordinator_core.ops.dispatch_emit import halted_run_landed, land_halted_run, land_remainder
    from coordinator_core.ops.dispatch_emit import land_remainder_writeset as writeset

    _halt(tmp_path, RUN)
    first = _land(tmp_path, {"task_output_path": _digest(tmp_path, {"run_id": RUN})})
    assert first["refused"] == "halted-run"
    assert land_halted_run.OP_NAME in _named_ops(first["error"])

    run_dir = tmp_path / "state" / "warp" / RUN
    monkeypatch.setattr(writeset, "dirty_declared", lambda root, run_id: (["pkg/mod.py"], []))
    monkeypatch.setattr(commit, "checkin_blob_sha", lambda root, rel: "blob-1")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    if scenario != "no-leg":
        (run_dir / land_halted_run.TEST_LEG_FILE).write_text(
            json.dumps({"status_after": "pass", "tests_run": 3, "failing": [], "tested_blobs": {"pkg/mod.py": "blob-1"}}),
            encoding="utf-8",
        )
    refusal = {"landed": False, "sha": None, "refused": "commit-refused", "error": "boom"}
    landed = {"landed": True, "sha": "a" * 40, "paths": ["pkg/mod.py"]}
    monkeypatch.setattr(land_remainder, "land", lambda root, params: refusal if scenario == "land-remainder-refused" else landed)
    monkeypatch.setattr(halted_run_landed, "_handler", lambda params, root: {"ok": True, "recorded": "x"})

    second = land_halted_run.land(tmp_path, {"run_id": RUN})
    if scenario == "landed":
        assert second["ok"] is True
    else:
        assert second["ok"] is False and second["refused"]
    assert "dispatch.land_run" not in _named_ops(str(second.get("error") or ""))


def test_land_only_ask_with_nothing_withheld_keeps_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit

    _halt(tmp_path, RUN)
    monkeypatch.setattr(halted_record_commit, "commit_halted_record", lambda *a: {"ok": True})
    out = _land(tmp_path, {"task_output_path": _digest(tmp_path, {"run_id": RUN})})
    assert out["refused"] == "halted-run"
