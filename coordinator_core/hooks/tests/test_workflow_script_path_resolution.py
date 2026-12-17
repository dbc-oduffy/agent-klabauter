"""A relative Workflow scriptPath resolves against the repo root, never the gitdir or bare cwd."""

from __future__ import annotations

import hashlib
import json

from coordinator_core.hooks.allow_emitted_workflow_fire import resolve_script_path
from coordinator_core.hooks import allow_emitted_workflow_fire as allow_mod
from coordinator_core.hooks import block_workflow_foreign_emission as block_mod


def _repo_with_receipt(tmp_path, sha_ok: bool):
    (tmp_path / ".git").mkdir()
    scratch = tmp_path / "scratch" / "warp"
    scratch.mkdir(parents=True)
    script = scratch / "r1.workflow.mjs"
    script.write_text("export default {}\n", encoding="utf-8")
    sha = hashlib.sha256(script.read_bytes()).hexdigest() if sha_ok else "0" * 64
    (scratch / "r1.workflow.mjs.emitted.json").write_text(
        json.dumps({"sha256": sha, "session_id": "s1", "plan": "p"}), encoding="utf-8"
    )
    return script


def test_relative_path_from_gitdir_cwd_resolves_to_repo_root(tmp_path):
    script = _repo_with_receipt(tmp_path, True)
    got = resolve_script_path("scratch/warp/r1.workflow.mjs", str(tmp_path / ".git"))
    assert got.resolve() == script.resolve()


def test_relative_path_from_subdir_cwd_resolves_to_repo_root(tmp_path):
    script = _repo_with_receipt(tmp_path, True)
    sub = tmp_path / "sub"
    sub.mkdir()
    got = resolve_script_path("scratch/warp/r1.workflow.mjs", str(sub))
    assert got.resolve() == script.resolve()


def test_absolute_path_untouched(tmp_path):
    script = _repo_with_receipt(tmp_path, True)
    assert resolve_script_path(str(script), "elsewhere") == script


def test_allow_hook_admits_relative_path_with_gitdir_cwd(tmp_path):
    _repo_with_receipt(tmp_path, True)
    reason = allow_mod._decide(
        {
            "tool_name": "Workflow",
            "tool_input": {"scriptPath": "scratch/warp/r1.workflow.mjs"},
            "cwd": str(tmp_path / ".git"),
            "session_id": "s1",
        }
    )
    assert reason is not None


def test_block_hook_still_denies_sha_mismatch_with_gitdir_cwd(tmp_path):
    _repo_with_receipt(tmp_path, False)
    out = block_mod.evaluate(
        {
            "tool_name": "Workflow",
            "tool_input": {"scriptPath": "scratch/warp/r1.workflow.mjs"},
            "cwd": str(tmp_path / ".git"),
            "session_id": "s1",
        },
        env={},
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
