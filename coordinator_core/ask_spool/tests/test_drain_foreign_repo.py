"""A spool entry whose header repo_root is another checkout is never minted, retried or withdrawn by this repo's drain."""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ZERO = {"minted": 0, "skipped": 0, "failed": 0, "notified": 0, "coalesced": 0, "withdrawn": 0}


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


class _Counting:
    def __init__(self):
        self.calls = 0

    def __call__(self, payload: dict) -> dict:
        self.calls += 1
        return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "LockTimeout: busy"}}


def _spool(root, recorded_root="__same__", header_drop=()):
    payload = json.dumps(
        {"tool_name": "Workflow", "session_id": "s1", "tool_use_id": "tu1", "tool_input": {"name": "ask", "args": {}}}
    ).encode()
    sid, _ = record.spool_ask(str(root), payload, session_id="s1", tool_use_id="tu1", reason="engine_unreachable")
    path = record.entry_path(str(root), sid)
    header, body = record.read_entry(path)
    if recorded_root != "__same__":
        header = {**header, "repo_root": recorded_root}
    for key in header_drop:
        header.pop(key, None)
    drain._rewrite(path, header, body)
    return sid


def _pending(root, sid):
    return os.path.exists(record.entry_path(str(root), sid))


def test_a_foreign_entry_is_left_pending_with_no_mint_attempt(tmp_path):
    root = tmp_path / "home"
    write_checkout_head(root)
    sid = _spool(root, recorded_root=str(tmp_path / "other-repo"))
    evaluate = _Counting()
    assert drain.run(str(root), evaluate=evaluate) == _ZERO
    assert evaluate.calls == 0 and _pending(root, sid)
    header, _ = record.read_entry(record.entry_path(str(root), sid))
    assert not header.get("attempts")


def test_an_entry_of_this_checkout_is_still_attempted(tmp_path):
    root = tmp_path / "home"
    write_checkout_head(root)
    sid = _spool(root)
    evaluate = _Counting()
    assert drain.run(str(root), evaluate=evaluate)["failed"] == 1
    assert evaluate.calls == 1 and _pending(root, sid)


def test_a_symlinked_spelling_of_this_checkout_is_not_foreign(tmp_path):
    root = tmp_path / "home"
    write_checkout_head(root)
    link = tmp_path / "link"
    try:
        link.symlink_to(root, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(root)],
            check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    _spool(root, recorded_root=str(link))
    evaluate = _Counting()
    drain.run(str(root), evaluate=evaluate)
    assert evaluate.calls == 1


def test_a_legacy_entry_without_repo_root_keeps_current_behaviour(tmp_path):
    root = tmp_path / "home"
    write_checkout_head(root)
    _spool(root, header_drop=("repo_root",))
    evaluate = _Counting()
    assert drain.run(str(root), evaluate=evaluate)["failed"] == 1
    assert evaluate.calls == 1


@pytest.mark.parametrize("foreign", [True, False])
def test_held_tick_kicks_only_for_a_held_entry_of_this_checkout(tmp_path, foreign):
    from coordinator_core.ask_spool import held

    root = tmp_path / "home"
    (root / "scratch" / "warp" / "ask-20261129T211524-d9664c").mkdir(parents=True)
    payload = {
        "tool_name": "Workflow", "session_id": "pending-oracle", "tool_use_id": "tu-refire",
        "tool_input": {"name": "ask", "args": {"resume_run_id": "ask-20261129T211524-d9664c"}},
    }
    sid = held.hold(root, payload, [{"kind": "run_end", "ref": "ask-20261104T090000-aaaaaa"}], session_id="pending-oracle", tool_use_id="tu-refire")
    path = record.entry_path(str(root), sid)
    header, body = record.read_entry(path)
    header = {**header, "next_attempt_at": 0.0}
    if foreign:
        header["repo_root"] = str(tmp_path / "other-repo")
    drain._rewrite(path, header, body)
    kicks = []
    drain.held_tick([root], kicks.append, now=time.time() + 10)
    assert bool(kicks) is (not foreign)
