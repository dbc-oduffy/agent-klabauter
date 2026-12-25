"""Deny/allow fixtures for denial-class `coordinator_core.write_guards` modules.

Keyed by dotted module name; the contract is in `__init__.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import pytest

from coordinator_core.session_hub_path import hub_for_common, session_dir_for
from coordinator_core.tests.fleet_mode_independence_fixtures import Case, GuardFixtures

_WG = "coordinator_core.write_guards."
_AGENT = "a1b2c3d4e5f6a7b8"
_SESSION = "sess-4f9a2c1d"

FIXTURES: dict[str, GuardFixtures] = {}


def _repo(root: Path) -> Path:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    return root


def _put(path: Path, text: str = "x\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _payload(tool: str, path: Any, cwd: Path | None = None, **tool_input: Any) -> dict:
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    payload: dict = {"tool_name": tool, "tool_input": {key: str(path), **tool_input}}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return payload


def _agent(payload: dict, agent_id: str = _AGENT, session_id: str = _SESSION) -> dict:
    return {**payload, "agent_id": agent_id, "session_id": session_id}


def _dispatch_row(root: Path, subagent_type: str, agent_id: str = _AGENT, session_id: str = _SESSION) -> None:
    sessions = hub_for_common(root / ".git")
    _put(sessions / ".agents" / agent_id / "em-session-id.txt", session_id + "\n")
    _put(sessions / session_id / "dispatched-agents.txt", f"{agent_id}\tx\t{subagent_type}\n")


def _env(mp: pytest.MonkeyPatch, **values: str) -> None:
    for key, value in values.items():
        mp.setenv(key, value)


def _clear(mp: pytest.MonkeyPatch, *names: str) -> None:
    for name in names:
        mp.delenv(name, raising=False)


def _case(build: Callable[[Path, pytest.MonkeyPatch], dict], *clear: str) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        _clear(mp, *clear)
        return build(root, mp)

    return case


def _fixtures(deny: list[Case], allow: list[Case]) -> GuardFixtures:
    return {"deny": deny, "allow": allow}


# --- refuse_session_child_running_custody ---
def _refuse_running_custody(r: Path, mp: pytest.MonkeyPatch, *, force: bool) -> dict:
    if force:
        mp.setenv("COORDINATOR_CUSTODY_FORCE_REFUSED", "1")
    text = "job is running\n" if force else "---\ndetached_job_pids: [2147483647]\n---\njob is running\n"
    return _payload("Write", r / "state/handoffs/running.md", r, content=text)


FIXTURES[_WG + "refuse_session_child_running_custody"] = _fixtures(
    deny=[lambda r, mp: _refuse_running_custody(r, mp, force=True)],
    allow=[lambda r, mp: _refuse_running_custody(r, mp, force=False)],
)


# --- sentinel-write guards: the sentinel is denied, a sibling file is not ---
for _module, _sentinel, _override in (
    ("block_dev_repo_sentinel_write", ".coordinator-dev-repo", "COORDINATOR_OVERRIDE_DEV_REPO_SENTINEL"),
    ("block_worktree_sentinel_write", ".coordinator-override-worktree-guard", "COORDINATOR_OVERRIDE_WORKTREE_GUARD"),
):
    FIXTURES[_WG + _module] = _fixtures(
        deny=[_case(lambda r, mp, s=_sentinel: _payload("Write", r / s, r, content="x"), _override)],
        allow=[_case(lambda r, mp: _payload("Write", r / "notes.md", r, content="x"), _override)],
    )


def _disarm_marker() -> str:
    from coordinator_core.bash_guards._blanket_disarm import MARKER_BASENAME

    return MARKER_BASENAME


FIXTURES[_WG + "block_disarm_marker_sentinel_write"] = _fixtures(
    deny=[lambda r, mp: _payload("Write", r / _disarm_marker(), r, content="x")],
    allow=[lambda r, mp: _payload("Write", r / "notes.md", r, content="x")],
)

# --- block_cross_repo_agent_write ---
_SESSION_UUID = "11111111-2222-3333-4444-555555555555"


def _cross_repo(r: Path, mp: pytest.MonkeyPatch, inside: bool) -> dict:
    from coordinator_core import machine_resolver

    run, sibling = _repo(r / "run-repo"), _repo(r / "sib-repo")
    mp.setattr(
        machine_resolver,
        "merged_flat_registry",
        lambda: {"repos.run": str(run), "repos.sib": str(sibling)},
    )
    target = (run if inside else sibling) / "src" / "a.py"
    return {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(target)},
        "agent_id": "agent-1",
        "session_id": _SESSION_UUID,
        "cwd": str(run),
    }


FIXTURES[_WG + "block_cross_repo_agent_write"] = _fixtures(
    deny=[lambda r, mp: _cross_repo(r, mp, False)],
    allow=[lambda r, mp: _cross_repo(r, mp, True)],
)

# --- block_confined_agent_write ---
def _confined(r: Path, mp: pytest.MonkeyPatch, rel: str) -> dict:
    _repo(r)
    _dispatch_row(r, "coordinator:code-reviewer")
    return _agent(_payload("Write", r / rel, r, content="x"))


_OV_CONFINED = "COORDINATOR_OVERRIDE_CONFINED_AGENT_WRITE"
FIXTURES[_WG + "block_confined_agent_write"] = _fixtures(
    deny=[_case(lambda r, mp: _confined(r, mp, "src/a.py"), _OV_CONFINED)],
    allow=[_case(lambda r, mp: _confined(r, mp, f".coordinator-local/subagent-share/{_SESSION}/a.md"), _OV_CONFINED)],
)


# --- grant-record and archive writes by a subagent ---
def _grant_record(r: Path, filename: str, sid: str = "sess-grant01") -> dict:
    _repo(r)
    return _agent(_payload("Write", session_dir_for(r / ".git", sid) / filename, r, content="{}"))


def _claude_md_grant_name() -> str:
    from coordinator_core.session.claude_md_grant import _GRANT_FILENAME

    return _GRANT_FILENAME


def _em_guard_grant_name() -> str:
    from coordinator_core.session.em_guard_grant import _GRANT_FILENAME

    return _GRANT_FILENAME


FIXTURES[_WG + "block_subagent_grant_record_write"] = _fixtures(
    deny=[lambda r, mp: _grant_record(r, _claude_md_grant_name())],
    allow=[lambda r, mp: _grant_record(r, "other.json")],
)
FIXTURES[_WG + "block_subagent_guard_grant_write"] = _fixtures(
    deny=[lambda r, mp: _grant_record(r, _em_guard_grant_name())],
    allow=[lambda r, mp: _grant_record(r, "other.json")],
)


# --- guard_settings_json_write ---
def _settings_json(r: Path, mp: pytest.MonkeyPatch, content: str) -> dict:
    config = r / "claude-config"
    _put(config / ".coordinator-hooks-disabled", "")
    _env(mp, CLAUDE_CONFIG_DIR=str(config))
    return _payload("Write", config / "settings.json", r, content=content)


FIXTURES[_WG + "guard_settings_json_write"] = _fixtures(
    deny=[lambda r, mp: _settings_json(r, mp, '{"hooks": {}}')],
    allow=[lambda r, mp: _settings_json(r, mp, '{"model": "x"}')],
)

_OV_MIRROR = "COORDINATOR_OVERRIDE_WIKI_MIRROR"


# --- block_unauthorized_claude_md_write ---
_OV_CLAUDE_MD = "COORDINATOR_OVERRIDE_CLAUDE_MD_WRITE"


def _claude_md(r: Path, agent: bool) -> dict:
    _repo(r)
    payload = _payload("Write", r / "CLAUDE.md", r, content="# grown\n" * 50)
    return _agent(payload) if agent else payload


FIXTURES[_WG + "block_unauthorized_claude_md_write"] = _fixtures(
    deny=[_case(lambda r, mp: _claude_md(r, True), _OV_CLAUDE_MD)],
    allow=[_case(lambda r, mp: _claude_md(r, False), _OV_CLAUDE_MD)],
)

# --- p4_checkout_before_edit ---
def _p4(r: Path, mp: pytest.MonkeyPatch, p4_repo: bool) -> dict:
    import os
    import stat

    from coordinator_core.p4 import workspace
    from coordinator_core.write_guards import p4_checkout_before_edit as guard

    _repo(r)
    target = _put(r / "file.txt", "hi")
    os.chmod(target, stat.S_IREAD)
    mp.setattr(workspace, "is_p4_repo", lambda root: p4_repo)
    mp.setattr(guard, "_resolve_repo_key", lambda root: "fixture")

    def unregistered(repo_key: str) -> Any:
        raise workspace.P4WorkspaceUnregistered(repo_key)

    mp.setattr(workspace, "identity", unregistered)
    return _payload("Edit", target, r, old_string="hi", new_string="ho")


FIXTURES[_WG + "p4_checkout_before_edit"] = _fixtures(
    deny=[lambda r, mp: _p4(r, mp, True)],
    allow=[lambda r, mp: _p4(r, mp, False)],
)


# --- guard_memory_store_cap ---
def _memory_index(r: Path, mp: pytest.MonkeyPatch, rows: int) -> dict:
    home = r / "home"
    memory = home / ".claude" / "projects" / "-Some-project" / "memory"
    memory.mkdir(parents=True, exist_ok=True)
    (r / "lessons-root").mkdir(exist_ok=True)
    _env(mp, HOME=str(home), USERPROFILE=str(home), QUEUE_APPEND_OUTPUT_ROOT=str(r / "lessons-root"))
    _clear(mp, "CLAUDE_HOME", "CLAUDE_CONFIG_DIR")
    body = "# Memory Index\n\n" + "\n".join(f"- [x{i}](slug{i}.md) short" for i in range(rows))
    return _payload("Write", memory / "MEMORY.md", r, content=body)


FIXTURES[_WG + "guard_memory_store_cap"] = _fixtures(
    deny=[lambda r, mp: _memory_index(r, mp, 6)],
    allow=[lambda r, mp: _memory_index(r, mp, 5)],
)


# --- anchor-bound guards: block_drive_root_new_dir_write, bump_out_of_repo_tool_write ---
# Each denies only against the real home, a drive root or a launch anchor. A case re-points
# that anchor at `root` and lifts the guard into the deny floor (they ship in `deny_registry.ADVISORY_BY_RULING`,
# so `apply_guard_level` would otherwise return an advisory). Nothing real is touched.
def _floor(mp: pytest.MonkeyPatch, kebab_name: str) -> None:
    from coordinator_core import machine_profile

    mp.setattr(machine_profile, "FLOOR_GUARDS", machine_profile.FLOOR_GUARDS | {kebab_name})


def _fake_home(r: Path, mp: pytest.MonkeyPatch) -> Path:
    from coordinator_core.testing.home_sandbox import sandbox_home

    return sandbox_home(mp, r / "home")


def _drive_root(r: Path, mp: pytest.MonkeyPatch, entry: str) -> dict:
    _floor(mp, "block-drive-root-new-dir-write")
    _fake_home(r, mp)
    drive = r / "drive"
    (drive / "existing").mkdir(parents=True, exist_ok=True)
    _env(mp, COORDINATOR_DRIVE_ROOTS=str(drive), COORDINATOR_DRIVE_ROOT_BASELINE=str(r / "base.json"))
    _clear(mp, "COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR")
    return _payload("Write", drive / entry / "x.txt", r, content="x")


FIXTURES[_WG + "block_drive_root_new_dir_write"] = _fixtures(
    deny=[lambda r, mp: _drive_root(r, mp, "brand-new")],
    allow=[lambda r, mp: _drive_root(r, mp, "existing")],
)


def _bump_out_of_repo(r: Path, mp: pytest.MonkeyPatch, outside: bool) -> dict:
    from coordinator_core import machine_profile
    from coordinator_core.bash_guards import _write_bump_applicability as applicability
    from coordinator_core.bash_guards import _write_bump_session_start as session_start
    from coordinator_core.tests.git_seed import seeded_repo

    _floor(mp, "bump-out-of-repo-tool-write")
    home = _fake_home(r, mp)
    _put(home / ".agent-coordinator-settings" / "settings.json", "{}\n")
    sid = f"sess-{abs(hash(str(r))):x}"
    mp.setenv("MACHINE_LOCAL_COORDINATOR_FEATURE_OUT_OF_REPO_WRITE_BLOCK", "on")
    machine_profile.reset_cache()
    elsewhere = r / "unrelated-temp-root"
    elsewhere.mkdir(parents=True, exist_ok=True)
    mp.setattr(applicability.tempfile, "gettempdir", lambda: str(elsewhere))
    mp.setattr(applicability, "_posix_tmp_literal", lambda: str(elsewhere))
    _clear(mp, "TMPDIR", "TEMP", "TMP")
    own = seeded_repo(r / "own-repo", name="Test")
    session_start.write_session_start_record(sid, launch_cwd=str(own))
    target = r / "stray-dir" / "x.txt" if outside else own / "x.txt"
    payload = _payload("Write", target, own)
    payload["session_id"] = sid
    return payload


FIXTURES[_WG + "bump_out_of_repo_tool_write"] = _fixtures(
    deny=[lambda r, mp: _bump_out_of_repo(r, mp, True)],
    allow=[lambda r, mp: _bump_out_of_repo(r, mp, False)],
)
