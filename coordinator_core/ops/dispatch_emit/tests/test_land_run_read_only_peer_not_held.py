"""A live peer that only read a path never holds a run's commit of it; a peer that recorded a write still does."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import psutil
import pytest

from coordinator_core.ipc import _SCOPE_TOUCH_PATHS_KEY, _record_self_reported_touches
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.session import core as session_core
from coordinator_core.session import liveness, touch_record
from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

FIRING = "5e1f0000-0000-4000-8000-0000000000e1"
PEER = "5e1f0000-0000-4000-8000-0000000000e2"
RUN = "ask-20261201T000000-aaaaaa"
P = "coordinator/bin/tests/test_peer_read.py"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _stamp_live_pid(root: Path, sid: str) -> None:
    path = Path(session_core.session_dir(sid, str(root))) / "meta.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    epoch = str(int(psutil.Process(os.getpid()).create_time()))
    meta.update(stable_pid=str(os.getpid()), stable_pid_lstart=epoch, stable_pid_start_epoch=epoch)
    path.write_text(json.dumps(meta), encoding="utf-8")


def _record_read(root: Path, sid: str, rel: str) -> None:
    touch_record.append_event(
        touch_record.sink_path(session_dir_for(root / ".git", sid)),
        session_id=sid, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel,
        content_hash=touch_record.compute_content_hash(root / rel), kind=touch_record.KIND_READ,
    )


def _self_report(root: Path, sid: str, rel: str, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    _record_self_reported_touches({_SCOPE_TOUCH_PATHS_KEY: [str(root / rel)]}, str(root))


def _held(root: Path) -> dict:
    return land_run._peer_held(root, [P], FIRING, RUN, None, self_sessions={FIRING})


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    (root / P).parent.mkdir(parents=True)
    (root / P).write_text("x = 0\n", encoding="utf-8", newline="\n")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd: False)
    session_core.init(FIRING, cwd=str(root))
    session_core.init(PEER, cwd=str(root))
    _stamp_live_pid(root, PEER)
    return root


def test_peer_that_only_read_the_path_and_reported_it_unchanged_holds_nothing(repo, monkeypatch):
    _record_read(repo, PEER, P)
    _self_report(repo, PEER, P, monkeypatch)
    (repo / P).write_text("x = 1\n", encoding="utf-8", newline="\n")

    raw = touch_record.sink_path(session_dir_for(repo / ".git", PEER)).read_bytes()
    kinds = {e.kind for e in map(touch_record.decode_line, touch_record.iter_complete_lines(raw)) if e.path == P}
    assert kinds == {touch_record.KIND_READ}
    assert _held(repo) == {}


def test_peer_that_changed_the_path_and_reported_it_still_holds(repo, monkeypatch):
    _record_read(repo, PEER, P)
    (repo / P).write_text("x = 2\n", encoding="utf-8", newline="\n")
    _self_report(repo, PEER, P, monkeypatch)

    assert _held(repo) == {P: [PEER]}


def test_peer_reporting_a_path_it_never_read_still_holds(repo, monkeypatch):
    _self_report(repo, PEER, P, monkeypatch)

    assert _held(repo) == {P: [PEER]}


def test_a_later_unchanged_report_never_lifts_an_earlier_write(repo, monkeypatch):
    (repo / P).write_text("x = 3\n", encoding="utf-8", newline="\n")
    touch_record.append_event(
        touch_record.sink_path(session_dir_for(repo / ".git", PEER)),
        session_id=PEER, agent_id=None, verb=touch_record.VERB_TOUCH, path=P,
        content_hash=touch_record.compute_content_hash(repo / P), kind=touch_record.KIND_WRITE,
    )
    _self_report(repo, PEER, P, monkeypatch)

    assert _held(repo) == {P: [PEER]}


class _NoHeldBy(dict):
    """A lookup result from an older claim index: no `held_by`, only `recorded_kind`."""

    recorded_kind: dict = {}


@pytest.mark.parametrize(
    ("kind", "expected"),
    [(touch_record.KIND_WRITE, {P: [PEER]}), (touch_record.KIND_READ, {})],
)
def test_result_without_held_by_falls_back_to_the_recorded_kind(repo, monkeypatch, kind, expected):
    from coordinator_core.session import claim_index

    found = _NoHeldBy({P: [PEER]})
    found.recorded_kind = {P: {PEER: kind}}
    monkeypatch.setattr(claim_index, "lookup", lambda paths, cwd=None: found)

    assert _held(repo) == expected
