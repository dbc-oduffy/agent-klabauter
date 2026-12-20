"""A stage with no scoped test takes a test its ask names, and always merges targets supplied by `workflow.revise`."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_stage, reply_sidecar

SIZING_REL = "state/sizings/2026-12-11-xs-no-targets.yaml"
WRITES = ["install/steps.yaml", "install/codex.md"]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for d in (".git", "state/sizings", "install", "other"):
        (tmp_path / d).mkdir(parents=True)
    doc = {
        "intent": "Fix install docs",
        "exit_criterion": {"statement": "docs regenerate"},
        "deliverable_id": "dlv-xs-no-targets-abc123",
    }
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    (tmp_path / "install/steps.yaml").write_text("steps: []\n", encoding="utf-8", newline="\n")
    (tmp_path / "install/codex.md").write_text("# codex\n", encoding="utf-8", newline="\n")
    (tmp_path / "other/test_unrelated.py").write_text("def test_x():\n    pass\n", encoding="utf-8", newline="\n")
    return tmp_path


def _stage(repo: Path, run_id: str, ask: str | None = None) -> dict:
    if ask is not None:
        record = repo / "state" / "warp" / run_id
        record.mkdir(parents=True)
        (record / ask_stage.ASK_TEXT_FILE).write_text(ask, encoding="utf-8", newline="\n")
    reply = ask_stage._handler(
        {"run_id": run_id, "sizing_path": SIZING_REL, "writes": WRITES}, repo_root=repo
    )
    assert "error" not in reply, reply
    return reply_sidecar.read_reply(repo, reply["manifest_handle"])


def test_no_named_or_supplied_test_keeps_the_typed_no_target_record(repo: Path) -> None:
    manifest = _stage(repo, "xs-derive-2")
    assert manifest["test_targets"] == []
    assert manifest["no_test_target"]


def test_ask_named_test_is_the_fallback(repo: Path) -> None:
    manifest = _stage(repo, "xs-derive-3", ask="Please make other/test_unrelated.py pass.")
    assert manifest["test_targets"] == ["other/test_unrelated.py"]
    assert not manifest.get("no_test_target")


def test_ask_named_missing_test_is_not_derived(repo: Path) -> None:
    manifest = _stage(repo, "xs-derive-4", ask="Run other/test_missing.py and ../x/test_y.py")
    assert manifest["test_targets"] == []


def test_a_revise_supplied_target_is_merged_into_the_staged_targets(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import run_test_targets

    record = repo / "state" / "warp" / "xs-derive-5"
    record.mkdir(parents=True)
    run_test_targets.record(record, ["other/test_unrelated.py"], "em-session-1")

    manifest = _stage(repo, "xs-derive-5")

    assert manifest["test_targets"] == ["other/test_unrelated.py"]
    assert not manifest.get("no_test_target")


def test_a_restage_keeps_a_target_recorded_after_the_first_stage(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import run_test_targets
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    first = _stage(repo, "xs-derive-7")
    assert first["test_targets"] == []
    run_test_targets.record(record_dir(repo, "xs-derive-7"), ["other/test_unrelated.py"], "em-session-1")

    second = _stage(repo, "xs-derive-7")

    assert second["test_targets"] == ["other/test_unrelated.py"]
    assert not second.get("no_test_target")
