"""A hook call with no session id creates nothing in the live session hub."""

from __future__ import annotations

import asyncio
import os

import pytest

from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import dispatch_escape, em_report_altitude
from coordinator_core.hooks import nudge_em_code_dispatch as em_code
from coordinator_core.hooks import nudge_harness_directive_dispatch as harness
from coordinator_core.hooks import nudge_unrouted_sizing as unrouted
from coordinator_core.session import xs_lane_budget as xlb
from coordinator_core.session.tests.test_xs_lane_budget import _make_repo
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.write_guards import guard_concrete_path_citations as concrete

_ABSENT = object()
_NO_ID = [_ABSENT, "", "   ", "!!!"]
_NO_ID_NAMES = ["absent", "empty", "blank", "stripped"]
_TELL = "Want me to dispatch an executor for this?"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root, sha = _make_repo(tmp_path, {"a.py": "x = 1\n", "a.md": "a\n"})
    (root / ".git" / "refs" / "heads").mkdir(parents=True)
    (root / ".git" / "refs" / "heads" / "main").write_text(sha + "\n")
    monkeypatch.chdir(root)
    for name in (
        "COORDINATOR_EM_REPORT_ALTITUDE_TALLY_DIR",
        "COORDINATOR_EM_REPORT_ALTITUDE_OFF",
        "COORDINATOR_HARNESS_DIRECTIVE_NUDGE_OFF",
        "COORDINATOR_UNROUTED_SIZING_NUDGE_OFF",
    ):
        monkeypatch.delenv(name, raising=False)
    for mod in (em_code, leaf):
        monkeypatch.setattr(mod, "_is_bootstrap_or_out_of_repo", lambda path: False)
        monkeypatch.setattr(mod, "_is_scratch_or_tmp", lambda path: False)
    monkeypatch.setattr(leaf, "_outside_session_repo", lambda payload, path: False)
    monkeypatch.setattr(leaf, "_budget_exempt", lambda path, payload=None: False)
    return root


def _listing(root) -> set:
    hub = hub_for_common(root / ".git")
    return {os.path.relpath(os.path.join(d, n), hub) for d, dirs, files in os.walk(hub) for n in dirs + files}


def _payload(root, sid, **over) -> dict:
    payload = {"cwd": str(root), **over}
    if sid is not _ABSENT:
        payload["session_id"] = sid
    return payload


def _edit(root, sid, name: str, old: str, new: str) -> dict:
    return _payload(
        root,
        sid,
        hook_event_name="PreToolUse",
        tool_name="Edit",
        tool_input={"file_path": str(root / name), "old_string": old, "new_string": new},
    )


def _calls(root, sid) -> dict:
    return {
        "prose_edit": lambda: em_code.op(_edit(root, sid, "a.md", "a", "b")),
        "code_edit": lambda: em_code.op(_edit(root, sid, "a.py", "x = 1", "x = 2\ny = 3")),
        "code_handler": lambda: asyncio.run(em_code._handler(_payload(root, sid, file_path=str(root / "a.py")))),
        "harness_stop": lambda: harness.op(_payload(root, sid, last_assistant_message=_TELL)),
        "unrouted_stop": lambda: unrouted.op(_payload(root, sid, last_assistant_message=_TELL)),
        "report_altitude": lambda: em_report_altitude.op(_payload(root, sid, last_assistant_message="word " * 300)),
        "concrete_path": lambda: concrete.check(
            _payload(
                root,
                sid,
                tool_name="Write",
                tool_input={"file_path": str(root / "scratch" / "n.txt"), "content": "repo at " + "X:" + r"\some-checkout" + "\n"},
            )
        ),
    }


@pytest.mark.parametrize("sid", _NO_ID, ids=_NO_ID_NAMES)
def test_no_session_id_leaves_the_hub_unchanged(repo, sid) -> None:
    hub = hub_for_common(repo / ".git")
    hub.mkdir(parents=True, exist_ok=True)
    before = _listing(repo)
    for call in _calls(repo, sid).values():
        call()
    assert _listing(repo) == before


@pytest.mark.parametrize("sid", _NO_ID, ids=_NO_ID_NAMES)
def test_advisories_still_reach_a_call_with_no_session_id(repo, sid) -> None:
    calls = _calls(repo, sid)
    assert calls["code_handler"]()["hookSpecificOutput"]["additionalContext"]
    assert "may repeat" in calls["harness_stop"]()["message"]
    assert calls["report_altitude"]() is not None
    assert calls["concrete_path"]() is not None
    assert calls["concrete_path"]() is not None


def test_a_real_session_id_still_writes_its_records(repo) -> None:
    calls = _calls(repo, "sess-real")
    for name in ("prose_edit", "harness_stop", "report_altitude", "concrete_path"):
        calls[name]()
    written = _listing(repo)
    names = {os.path.basename(p) for p in written}
    assert "xs-lane.json" in names
    assert "harness-directive-nudge.fired" in names
    assert "em-report-altitude-tally.json" in names
    assert concrete._SESSION_SENTINEL_NAME in names


def test_tally_override_without_a_session_id_uses_a_fixed_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_EM_REPORT_ALTITUDE_TALLY_DIR", str(tmp_path))
    path = em_report_altitude._tally_path({})
    assert os.path.dirname(path) == os.path.join(str(tmp_path), "no-session")


@pytest.mark.parametrize("sid", ["", "   "])
def test_lane_writers_refuse_a_blank_id_without_raising(repo, sid) -> None:
    hub_for_common(repo / ".git").mkdir(parents=True, exist_ok=True)
    before = _listing(repo)
    assert xlb.open_xs_lane(repo, sid, "a" * 40) is False
    assert xlb.open_residue_window(repo, sid, "a" * 40) is False
    assert xlb.increment_prose_streak(repo, sid) == 0
    assert xlb.increment_code_streak(repo, sid) == 0
    assert xlb.read_lane(repo, sid) is None
    assert _listing(repo) == before


@pytest.mark.parametrize("sid", _NO_ID, ids=_NO_ID_NAMES)
def test_an_empty_id_takes_no_escape(repo, sid) -> None:
    payload = _payload(repo, sid)
    resolved = dispatch_escape._resolve_session_id_op(payload)
    assert resolved == ""
    assert dispatch_escape._take_escape(payload, resolved, "a.py", "nudge-em-code-dispatch") is False
