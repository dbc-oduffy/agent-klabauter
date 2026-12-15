"""A sizing path that resolves to no file never gates the EM write guards, and a write outside the
session's own repo root is exempt even when another git tree encloses it; a real unfired sizing and
an in-repo product write still deny. Driven through `nudge_em_code_dispatch.op` and `guard_xs_lane_shell_write.check`."""

from __future__ import annotations

import datetime as dt
import tempfile
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core.bash_guards import guard_xs_lane_shell_write as guard
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as hook
from coordinator_core.hooks import nudge_em_code_dispatch as mod
from coordinator_core.lifecycle import git_common_dir
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for

SID = "sess-phantom-out-of-repo"
DAY = "2026-12-08"
PHANTOM = "state/sizings/2026-12-06-scorecard-05.yaml"
REAL = f"state/sizings/2026-12/{DAY}-real-aaaaaa.yaml"


def _touch(root: Path, rel: str) -> None:
    y, m, d = (int(p) for p in DAY.split("-"))
    stamp = dt.datetime(y, m, d, 12, tzinfo=dt.timezone.utc).timestamp()
    sink = session_dir_for(git_common_dir(root), SID) / touch_record.RECORD_FILENAME
    touch_record.append_event(
        sink, session_id=SID, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel, timestamp=stamp, name=None
    )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    other = tmp_path / "other-tree"
    (other / ".git").mkdir(parents=True)
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    monkeypatch.setattr(hook, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    monkeypatch.setattr(_em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: False)
    monkeypatch.setattr(mod, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(mod, "resolve_mode", lambda key, sid: False)
    return repo, other


def _payload(repo: Path) -> dict:
    return {"session_id": SID, "cwd": str(repo)}


def _edit(repo: Path, target: Path) -> dict:
    return {
        **_payload(repo),
        "tool_name": "Edit",
        "tool_input": {"file_path": str(target), "old_string": "a", "new_string": "b = 1"},
    }


def _denies(result) -> bool:
    if not result:
        return False
    return result["hookSpecificOutput"].get("permissionDecision") == "deny" or result.get("guardLevel") == "log"


def _text(result) -> str:
    out = result["hookSpecificOutput"]
    return out.get("permissionDecisionReason") or out.get("additionalContext") or ""


def test_phantom_sizing_in_touch_record_is_not_attributed_or_cited(env) -> None:
    repo, _ = env
    _touch(repo, "docs/notes.md")
    _touch(repo, PHANTOM)
    assert hook.unfired_sizings(_payload(repo), SID) == ([], [])
    denied = hook.hand_write_deny(_payload(repo), SID, str(repo / "src" / "mod.py"))
    assert "scorecard-05" not in _text(denied)


def test_phantom_sizing_yields_no_deny_for_an_out_of_repo_edit(env) -> None:
    repo, other = env
    _touch(repo, PHANTOM)
    assert not _denies(mod.op(_edit(repo, other / "tmp" / "scratch.py")))


def test_out_of_session_repo_edit_under_another_git_tree_is_not_denied(env) -> None:
    repo, other = env
    _touch(repo, REAL)
    (repo / REAL).parent.mkdir(parents=True)
    (repo / REAL).write_text("route: s\n")
    assert hook.hand_write_deny(_payload(repo), SID, str(other / "tool.py")) is None
    assert not _denies(mod.op(_edit(repo, other / "tool.py")))


def test_out_of_session_repo_python_heredoc_write_is_not_denied(env) -> None:
    repo, other = env
    _touch(repo, REAL)
    (repo / REAL).parent.mkdir(parents=True)
    (repo / REAL).write_text("route: s\n")
    target = (other / "probe.py").as_posix()
    cmd = f"cat > {target} <<'EOF'\nx = 1\ny = 2\nEOF"
    assert guard.check(cmd, SID, str(repo), _payload(repo)) is None


def test_real_unfired_sizing_still_denies_an_in_repo_product_write(env) -> None:
    repo, _ = env
    (repo / REAL).parent.mkdir(parents=True)
    (repo / REAL).write_text("route: s\n")
    _touch(repo, "docs/notes.md")
    _touch(repo, REAL)
    assert hook.unfired_sizings(_payload(repo), SID) == ([REAL], [REAL])
    assert _denies(mod.op(_edit(repo, repo / "src" / "mod.py")))
    assert REAL in _text(hook.hand_write_deny(_payload(repo), SID, str(repo / "src" / "mod.py")))


def test_general_work_session_is_not_hand_write_denied_in_a_checkout_but_a_repo_em_is(env, monkeypatch, tmp_path) -> None:
    repo, _ = env
    gw = tmp_path / "general-work"
    gw.mkdir()
    (repo / REAL).parent.mkdir(parents=True)
    (repo / REAL).write_text("route: s\n")
    _touch(repo, "docs/notes.md")
    _touch(repo, REAL)
    target = str(repo / "src" / "mod.py")
    assert hook.hand_write_deny(_payload(repo), SID, target) is not None
    monkeypatch.setattr(hook.general_work_scope, "general_work_root", lambda: str(gw))
    assert hook.hand_write_deny({"session_id": SID, "cwd": str(gw)}, SID, target) is None
    assert hook.hand_write_deny(_payload(repo), SID, target) is not None


def test_in_repo_target_is_not_outside_the_session_repo(env) -> None:
    repo, other = env
    assert not hook._outside_session_repo(_payload(repo), str(repo / "src" / "mod.py"))
    assert hook._outside_session_repo(_payload(repo), str(other / "x.py"))


def test_relative_target_resolves_against_the_payload_root_not_the_process_cwd(env, monkeypatch, tmp_path) -> None:
    repo, _ = env
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert not hook._outside_session_repo(_payload(repo), "src/mod.py")
    assert hook._outside_session_repo(_payload(repo), "../other-tree/x.py")
