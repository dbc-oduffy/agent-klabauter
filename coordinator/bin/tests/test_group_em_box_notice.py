"""Tests for bin/group-em-box-notice.py -- the box-wide Group EM notice.

Zero subprocess spawns: the box roster is a monkeypatched `peer_roster.build_roster`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.group_em import send_pass
from coordinator_core.session import peer_roster
from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

_PATH = Path(__file__).resolve().parents[1] / "group-em-box-notice.py"
_spec = importlib.util.spec_from_file_location("group_em_box_notice", _PATH)
assert _spec is not None and _spec.loader is not None
gbn = importlib.util.module_from_spec(_spec)
sys.modules["group_em_box_notice"] = gbn
_spec.loader.exec_module(gbn)
gbn._bootstrap()


def test_import_leaves_sys_path_unchanged_and_binds_no_engine_name():
    before = list(sys.path)
    spec = importlib.util.spec_from_file_location("group_em_box_notice_inert", _PATH)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert sys.path == before
    assert fresh.nomination is None and fresh.render_notice is None


def test_imported_hook_can_render_without_calling_main(tmp_path):
    spec = importlib.util.spec_from_file_location("group_em_box_notice_hook", _PATH)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)

    rendered = fresh.build_notice("entered", str(tmp_path), "sid-me", agents=AGENTS)

    assert [peer["sessionId"] for peer in rendered["recipients"]] == ["sid-a", "sid-b"]
    assert send_pass.read_send_log(str(tmp_path), "sid-me") == []


AGENTS = [
    {"sessionId": "sid-me", "name": "coordinator-content-repo-9", "cwd": "/fake/coordinator-content-repo"},
    {"sessionId": "sid-a", "name": "agent-klabauter-e3", "cwd": "/fake/agent-klabauter"},
    {"sessionId": "sid-b", "name": "example-cockpit-repo-67", "cwd": "/fake/example-cockpit-repo"},
    {"sessionId": "sid-bg", "cwd": "/fake/example-store-repo", "kind": "background"},
    {"sessionId": "sid-a", "name": "agent-klabauter-e3", "cwd": "/fake/agent-klabauter"},
]


def test_recipients_are_every_named_session_in_any_repo_minus_self_and_dupes():
    got = gbn.box_recipients(AGENTS, "sid-me")

    assert [r["name"] for r in got] == ["agent-klabauter-e3", "example-cockpit-repo-67"]


def test_a_skipped_session_is_not_a_recipient():
    got = gbn.box_recipients(AGENTS, "sid-me", frozenset({"sid-a"}))

    assert [r["sessionId"] for r in got] == ["sid-b"]


@pytest.mark.parametrize("kind", [gbn.NOTICE_ENTERED, gbn.NOTICE_ENDED])
def test_the_notice_asks_nothing_and_says_no_reply_is_wanted(kind):
    text = gbn.render_notice(kind, {"sessionId": "sid-me", "name": "coordinator-content-repo-9"})

    assert "?" not in text
    assert "no reply is wanted" in text
    assert "coordinator-content-repo-9" in text


def test_the_entered_notice_names_the_send_address():
    text = gbn.render_notice(gbn.NOTICE_ENTERED, {"sessionId": "sid-me", "name": "coordinator-content-repo-9"})

    assert "SendMessage to 'coordinator-content-repo-9'" in text


def test_the_entered_notice_routes_a_second_opinion_before_the_pm():
    text = gbn.render_notice(gbn.NOTICE_ENTERED, {"sessionId": "sid-me", "name": "coordinator-content-repo-9"})

    assert "a second opinion before asking the PM" in text
    assert "?" not in text


@pytest.fixture
def codex_caller(monkeypatch):
    for name in SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(name, raising=False)
    sid = "e86cc340-112c-4886-aa18-e6472d780c1a"
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    return sid


def _row(sid, name, cwd, kind, role, parent=None):
    return SimpleNamespace(
        session_id=sid, name=name, cwd=str(cwd), kind=kind, role=role, status="live",
        parent_session_id=parent,
    )


def test_entered_uses_the_box_roster_and_records_only_confirmed_sends(
    monkeypatch, tmp_path, capsys, codex_caller
):
    child_sid = "192357e1-a8ca-411a-9772-cd560d9ccce0"
    subagent_sid = "39121b18-c940-4b67-909c-ef426aef8a50"
    calls = []

    def roster(*, repo_root, box_wide, raise_on_failure, raise_on_empty_snapshot):
        calls.append((repo_root, box_wide, raise_on_failure, raise_on_empty_snapshot))
        return [
            _row(codex_caller, "codex-holder", tmp_path, "codex", "em"),
            _row("codex-peer-a", "other-repo-codex", tmp_path.parent, "codex", "worker_leg"),
            _row("codex-peer-a", "other-repo-codex", tmp_path.parent, "codex", "worker_leg"),
            _row("claude-peer-b", "other-repo-claude", tmp_path.parent, "claude", "em"),
            _row("codex:run-id", "codex-exec", tmp_path.parent, "codex", "worker_leg"),
            _row(child_sid, "codex-child", tmp_path, "codex", "worker_leg", parent=codex_caller),
            _row(subagent_sid, "codex-subagent", tmp_path, "codex", "subagent"),
        ]

    monkeypatch.setattr(peer_roster, "build_roster", roster)
    argv = ["--kind", "entered", "--repo", str(tmp_path)]

    assert gbn.main(argv) == 0
    rendered = capsys.readouterr().out
    assert calls == [(str(tmp_path), True, True, True)]
    assert "other-repo-codex (codex-peer-a)" in rendered
    assert "other-repo-claude (claude-peer-b)" in rendered
    assert "codex:run-id" not in rendered
    assert child_sid not in rendered
    assert subagent_sid not in rendered
    assert "codex-holder (" not in rendered.split("  to: ")[1]
    assert "--record-sent" in rendered
    assert send_pass.read_send_log(str(tmp_path), codex_caller) == []

    for _ in range(2):
        assert gbn.main([*argv, "--record-sent", "codex-peer-a"]) == 0
    capsys.readouterr()
    rows = send_pass.read_send_log(str(tmp_path), codex_caller)
    assert [row["intro_key"] for row in rows] == [send_pass.offer_key(codex_caller, "codex-peer-a")]

    assert gbn.main([*argv, "--json"]) == 0
    notice = json.loads(capsys.readouterr().out)
    assert notice["holder"] == {"sessionId": codex_caller, "name": "codex-holder"}
    assert [peer["sessionId"] for peer in notice["recipients"]] == ["claude-peer-b"]


def test_a_claude_row_with_a_parent_is_still_a_recipient(monkeypatch, tmp_path, capsys, codex_caller):
    monkeypatch.setattr(peer_roster, "build_roster", lambda **kw: [
        _row("claude-peer-b", "other-repo-claude", tmp_path, "claude", "subagent", parent="x"),
    ])

    assert gbn.main(["--kind", "entered", "--repo", str(tmp_path), "--json"]) == 0
    notice = json.loads(capsys.readouterr().out)
    assert [peer["sessionId"] for peer in notice["recipients"]] == ["claude-peer-b"]


def test_ambient_codex_identity_needs_no_session_flag(monkeypatch, tmp_path, capsys, codex_caller):
    monkeypatch.setattr(peer_roster, "build_roster", lambda **kw: [
        _row(codex_caller, "codex-holder", tmp_path, "codex", "em"),
    ])

    assert gbn.main(["--kind", "entered", "--repo", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["holder"]["sessionId"] == codex_caller


def test_unavailable_box_roster_returns_unknown(monkeypatch, capsys, codex_caller):
    def unavailable(**kwargs):
        raise peer_roster.EmptySnapshotError("no snapshot")

    monkeypatch.setattr(peer_roster, "build_roster", unavailable)
    assert gbn.main(["--kind", "entered", "--no-record", "--json"]) == 3
    notice = json.loads(capsys.readouterr().out)
    assert notice["agents_unknown"] is True
    assert notice["recipients"] == []


def test_entered_accepts_roster_without_parent_metadata(monkeypatch, capsys, codex_caller):
    monkeypatch.setattr(peer_roster, "build_roster", lambda **kw: [
        SimpleNamespace(session_id="codex-peer-a", name="other-repo-codex", cwd=None,
                        kind="codex", role="em"),
        SimpleNamespace(session_id="codex:run-id", name="codex-exec", cwd=None,
                        kind="codex", role="em"),
    ])

    assert gbn.main(["--kind", "entered", "--no-record", "--json"]) == 0
    notice = json.loads(capsys.readouterr().out)
    assert [peer["sessionId"] for peer in notice["recipients"]] == ["codex-peer-a"]


def test_recording_a_send_to_self_is_refused(tmp_path, codex_caller):
    with pytest.raises(SystemExit) as error:
        gbn.main(
            ["--kind", "entered", "--repo", str(tmp_path), "--record-sent", codex_caller]
        )
    assert error.value.code == 2
    assert send_pass.read_send_log(str(tmp_path), codex_caller) == []


def test_recording_is_refused_for_the_ended_kind(tmp_path, codex_caller):
    with pytest.raises(SystemExit) as error:
        gbn.main(["--kind", "ended", "--repo", str(tmp_path), "--record-sent", "codex-peer-a"])
    assert error.value.code == 2
    assert send_pass.read_send_log(str(tmp_path), codex_caller) == []


def test_failed_log_write_can_be_retried(tmp_path, capsys, codex_caller):
    blocked_repo = tmp_path / "blocked"
    blocked_repo.touch()
    argv = [
        "--kind", "entered", "--repo", str(blocked_repo), "--record-sent", "codex-peer-a",
    ]
    assert gbn.main(argv) == 1
    assert "Retry --record-sent" in capsys.readouterr().err
    assert send_pass.read_send_log(str(blocked_repo), codex_caller) == []

    blocked_repo.unlink()
    assert gbn.main(argv) == 0
    assert len(send_pass.read_send_log(str(blocked_repo), codex_caller)) == 1
