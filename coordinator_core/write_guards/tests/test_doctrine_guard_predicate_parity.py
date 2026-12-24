"""The Edit/Write and Bash doctrine-surface guards agree on one table of paths, and the exact
template Edit payload is denied through the `python -m coordinator_core.write_guards` entry."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.bash_guards import guard_doctrine_surface_bash_write as bash_guard
from coordinator_core.write_guards import _doctrine_edit_sentinel as sentinel
from coordinator_core.write_guards import _doctrine_surface_paths as dsp
from coordinator_core.write_guards import guard_doctrine_surface_edits as edit_guard

_REPO_ROOT = Path(__file__).resolve().parents[3]

# (path relative to its base, base, in_deny_scope). Base "content" is the DoE content root,
# "home" is <HOME>/.claude, "repo" is the session's git repo, "other" is a directory outside both.
# in_deny_scope False rows are advisory or unprotected: only parity is asserted for them.
PATHS = [
    ("coordinator/templates/global-doctrine/CLAUDE.md", "content", True),
    ("coordinator/templates/global-doctrine/rules/r.md", "content", True),
    ("global-doctrine/CLAUDE.md", "content", True),
    ("coordinator/docs/wiki/CLAUDE.md", "content", True),
    ("coordinator/skills/s/AGENTS.md", "content", True),
    ("CLAUDE.md", "repo", True),
    ("AGENTS.md", "repo", True),
    ("sub/deep/CLAUDE.md", "repo", True),
    ("rules/r.md", "home", True),
    ("coordinator/docs/wiki/x.md", "content", False),
    ("coordinator/skills/s/SKILL.md", "content", False),
    ("coordinator/snippets/x.md", "content", False),
    ("docs/decisions/DR-1.md", "content", False),
    ("scratch/x.md", "repo", False),
    ("src/app.py", "repo", False),
    ("install/coordinator-content-repo.md", "repo", False),
    ("coordinator.local.md", "repo", False),
]


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    content = tmp_path / "doe"
    repo = tmp_path / "repo"
    (home / ".claude" / "rules").mkdir(parents=True)
    content.mkdir()
    (repo / ".git").mkdir(parents=True)
    bases = {"content": content, "home": home / ".claude", "repo": repo}
    for _guard in ("EDITS", "BASH-WRITE"):  # the shipped default is warn; these rows test the operator's strict level
        monkeypatch.setenv(f"MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL_GUARD-DOCTRINE-SURFACE-{_guard}", "strict")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    dsp._content_root_memo.clear()
    edit_guard._content_root_memo.clear()
    monkeypatch.setattr(dsp, "read_content_root", lambda: str(content))
    monkeypatch.setattr(sentinel, "read_content_root", lambda: str(content))
    monkeypatch.setattr(edit_guard, "read_content_root", lambda: str(content))
    monkeypatch.setattr(edit_guard, "_git_root", lambda: str(repo))
    monkeypatch.setattr(edit_guard, "gem_admitted", lambda *a, **k: False)
    monkeypatch.setattr(edit_guard, "_caller_is_subagent", lambda payload: False)
    monkeypatch.setattr(edit_guard, "feature_enabled", lambda name: True)
    monkeypatch.setattr(bash_guard, "feature_enabled", lambda name: True)
    monkeypatch.setattr(
        edit_guard, "compute_repo_identity_gate", lambda *a, **k: {"verdict": "MATCH", "message": ""}
    )
    monkeypatch.setattr(edit_guard, "_write_repo_identity_advisory_log", lambda *a, **k: None)
    yield bases, repo
    dsp._content_root_memo.clear()
    edit_guard._content_root_memo.clear()


def _materialise(bases, rel: str, base: str) -> Path:
    target = bases[base] / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("a\n", encoding="utf-8")
    return target


def _edit_denies(target: Path, repo: Path) -> bool:
    out = edit_guard.check(
        {
            "tool_name": "Edit",
            "session_id": "s-1",
            "cwd": str(repo),
            "tool_input": {"file_path": str(target), "old_string": "a", "new_string": "b"},
        }
    )
    return bool(out) and out["hookSpecificOutput"].get("permissionDecision") == "deny"


def _bash_denies(target: Path, repo: Path) -> bool:
    out = bash_guard.check(
        {
            "tool_name": "Bash",
            "session_id": "s-1",
            "cwd": str(repo),
            "tool_input": {"command": f'cp src "{target.as_posix()}"'},
        },
        [],
    )
    if out is None:
        return False
    if isinstance(out, dict):
        return out["hookSpecificOutput"].get("permissionDecision") == "deny"
    return out.verdict_kind == "deny"


@pytest.mark.parametrize("rel,base,in_scope", PATHS, ids=[p[0] for p in PATHS])
def test_edit_and_bash_guards_agree_without_the_sentinel(box, rel, base, in_scope):
    bases, repo = box
    target = _materialise(bases, rel, base)
    edit_verdict = _edit_denies(target, repo)
    bash_verdict = _bash_denies(target, repo)
    assert edit_verdict == bash_verdict
    if in_scope:
        assert edit_verdict is True
        assert dsp.doctrine_surface_label(str(target)) is not None
    else:
        assert edit_verdict is False


@pytest.mark.parametrize("rel,base,in_scope", [p for p in PATHS if p[2]], ids=[p[0] for p in PATHS if p[2]])
def test_fresh_sentinel_admits_both_guards(box, rel, base, in_scope):
    bases, repo = box
    target = _materialise(bases, rel, base)
    (repo / ".git" / sentinel.SENTINEL_BASENAME).write_text("", encoding="utf-8")
    assert _edit_denies(target, repo) is False
    assert _bash_denies(target, repo) is False


def _load_head_manifest() -> "list | None":
    """The governed-authoring-surfaces manifest as the live bash dispatcher loads it, read at
    import time before the box fixture repoints HOME."""
    from coordinator_core.bash_guards import dispatch

    cwd = str(_REPO_ROOT)
    payload = {"tool_name": "Bash", "session_id": "s-1", "cwd": cwd, "tool_input": {"command": "x"}}
    try:
        plugin_root = dispatch.resolve_plugin_root_loud(payload, "s-1", cwd)
        return dispatch.resolve_governed_authoring_surfaces(plugin_root, "s-1", cwd)
    except Exception:
        return None


_HEAD_MANIFEST = _load_head_manifest()


def _head_manifest(repo: Path) -> list:
    assert _HEAD_MANIFEST, "governed-authoring-surfaces manifest did not resolve"
    return list(_HEAD_MANIFEST)


def test_home_claude_md_is_denied_by_both_guards_without_the_sentinel(box):
    bases, repo = box
    target = _materialise(bases, "CLAUDE.md", "home")
    assert dsp.doctrine_deny_label(str(target)) is None
    assert _edit_denies(target, repo) is True
    out = bash_guard.check(
        {
            "tool_name": "Bash",
            "session_id": "s-1",
            "cwd": str(repo),
            "tool_input": {"command": f'cp src "{target.as_posix()}"'},
        },
        _head_manifest(repo),
    )
    assert out is not None
    denied = out["hookSpecificOutput"].get("permissionDecision") == "deny" if isinstance(out, dict) else out.verdict_kind == "deny"
    assert denied is True


def test_exact_template_edit_payload_is_denied_through_the_engine_entry(tmp_path: Path):
    home = tmp_path / "home"
    content = tmp_path / "doe"
    repo = tmp_path / "repo"
    settings = tmp_path / "settings"
    (home / ".claude").mkdir(parents=True)
    (repo / ".git").mkdir(parents=True)
    (settings / "machine-local").mkdir(parents=True)
    (settings / "machine-local" / ".coordinator-content-root").write_text(str(content), encoding="utf-8")
    target = content / "coordinator" / "templates" / "global-doctrine" / "CLAUDE.md"
    target.parent.mkdir(parents=True)
    target.write_text("a\n", encoding="utf-8")
    payload = {
        "tool_name": "Edit",
        "session_id": "s-replay",
        "cwd": str(repo),
        "tool_input": {"file_path": str(target), "old_string": "a", "new_string": "b"},
    }
    env = dict(os.environ)
    env.pop("CLAUDE_CONFIG_DIR", None)
    env.pop("CLAUDE_PLUGIN_ROOT", None)
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        COORDINATOR_SETTINGS_HOME=str(settings),
        PYTHONPATH=str(_REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
    )
    env["MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL_GUARD-DOCTRINE-SURFACE-EDITS"] = "strict"
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.write_guards", "--cwd", str(repo)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=str(repo),
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert sentinel.DENY_REASON in out["permissionDecisionReason"]
