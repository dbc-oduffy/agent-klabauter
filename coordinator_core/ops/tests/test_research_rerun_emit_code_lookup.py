"""research.rerun_emit carries the run's resolved code_lookup from its emission receipt."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops import research_rerun_emit_op
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_emit_code_lookup import (  # noqa: F401 -- `emit_repo` is a fixture
    _emit, _git, _set_repo, repo as emit_repo,
)
from coordinator_core.ops.tests.test_research_rerun_emit_op import (  # noqa: F401 -- `repo` is a fixture
    RUN, SIZING, _call, _emit_run, _hold, _journal, repo,
)

_ENGINE = "engine_corpus_only"
_PINNED = "a" * 40


def _held_run(root: Path, lookup: dict | None) -> None:
    _emit_run(root, RUN)
    if lookup is not None:
        receipt = root / RUN_DIR_ROOT / f"{RUN}.workflow.mjs.emitted.json"
        receipt.write_text(
            json.dumps({**json.loads(receipt.read_text(encoding="utf-8")), "code_lookup": lookup}), encoding="utf-8")
    _hold(root, RUN)
    _journal(root / "fires", "f1", RUN, {"from_sizing": SIZING, "target_root": root.as_posix()}, 1000)


def test_the_receipts_mode_and_commit_are_replayed_without_a_repo_setting(repo: Path) -> None:
    """The journal input names no code_lookup, as for a per-repo setting since removed."""
    _held_run(repo, {"mode": _ENGINE, "commit": _PINNED, "source": "repo", "applied": True})

    assert _call(repo)["params"]["code_lookup"] == {"mode": _ENGINE, "commit": _PINNED}


def test_a_run_without_code_lookup_replays_none(repo: Path) -> None:
    _held_run(repo, None)

    assert "code_lookup" not in _call(repo)["params"]


def test_a_re_emit_keeps_the_commit_after_head_moves_and_the_repo_key_is_removed(
        emit_repo: Path, monkeypatch) -> None:
    root = emit_repo
    registry = root / "fires"
    monkeypatch.setattr(research_rerun_emit_op, "_fire_registry", lambda _root: registry)
    _set_repo(root, _ENGINE)
    first = _emit(root)
    run_id = Path(first["path"]).name.removesuffix(".workflow.mjs")
    (root / "coordinator.local.md").unlink()
    _git(root, "commit", "-q", "--allow-empty", "-m", "two")
    _hold(root, run_id)
    _journal(registry, "f1", run_id, {"research": True, "ask": "What is X?", "target_root": root.as_posix()}, 1000)

    params = _call(root, run_id)["params"]
    assert params["code_lookup"] == {"mode": _ENGINE, "commit": first["code_lookup"]["commit"]}
    second = op_module._dispatch_emit({**params, "session_id": "sess-research"})
    assert second["code_lookup"]["commit"] == first["code_lookup"]["commit"] != _git(root, "rev-parse", "HEAD")


def test_reground_reads_the_block_from_the_runs_receipt(repo: Path) -> None:
    from coordinator_core.ops import research_reground

    block = {"mode": _ENGINE, "commit": _PINNED, "source": "repo", "applied": True}
    _held_run(repo, block)

    assert research_reground._run_code_lookup(repo, RUN) == block
    assert research_reground._run_code_lookup(repo, "pipeline-research-none") is None


def test_reground_applies_a_repo_floor_the_receipt_does_not_carry(emit_repo: Path) -> None:
    from coordinator_core.ops import research_reground

    _set_repo(emit_repo, _ENGINE)

    block = research_reground._run_code_lookup(emit_repo, "pipeline-research-none")
    assert (block["mode"], block["commit"], block["source"]) == (
        _ENGINE, _git(emit_repo, "rev-parse", "HEAD"), "repo")
