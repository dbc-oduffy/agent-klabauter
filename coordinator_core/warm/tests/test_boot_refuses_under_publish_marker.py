"""Boot gates refuse every non-holder boot under a held publish marker; the holder's own successor boots."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.session.core import _win_create_time_epoch
from coordinator_core.warm import breadcrumb, front_door, server, supervisor
from pathlib import Path

PAST_GATE = "past the marker gate"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    monkeypatch.delenv(breadcrumb.PUBLISH_HOLDER_TOKEN_ENV, raising=False)
    eng = tmp_path / "engine"
    eng.mkdir()
    return eng


def _foreign_marker(root, token: str = "tok-held") -> Path:
    """A live marker held by another process (this test's parent), as a peer's publish writes it."""
    pid = os.getppid()
    epoch = _win_create_time_epoch(pid)
    assert epoch, "parent process identity unavailable"
    path = breadcrumb.publish_marker_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "pid": pid,
                "stable_pid_start_epoch": epoch,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "holder": "peer",
                "holder_token": token,
            }
        ),
        encoding="utf-8",
    )
    assert breadcrumb.publish_marker_held(breadcrumb.svc_dir(root))
    return path


def _arm_server(root, monkeypatch):
    monkeypatch.setattr(server, "_engine_clone_root", lambda: root)
    # The boot's own process settings: applied here they would hold for the whole test process.
    monkeypatch.setattr(server, "_raise_engine_priority", lambda: False)
    monkeypatch.setattr(server.hang_restart, "apply_service_affinity", lambda: None)
    reached = []

    def stop_here(*a, **k):
        reached.append(1)
        raise RuntimeError(PAST_GATE)

    monkeypatch.setattr(server.skew, "compute_client_token", stop_here)
    return reached, server._run_guarded


def _arm_supervisor(root, monkeypatch):
    monkeypatch.setattr(supervisor, "_default_engine_clone", lambda: root)
    monkeypatch.setattr(supervisor, "engine_root_divergence_message", lambda r: None)
    reached = []

    def stop_here(r):
        reached.append(1)
        raise RuntimeError(PAST_GATE)

    monkeypatch.setattr(supervisor, "_elect_supervisor_slot", stop_here)
    return reached, supervisor.main


def _arm_front_door(root, monkeypatch):
    monkeypatch.setattr(front_door, "current_engine_clone", lambda: root)
    reached = []

    def stop_here(*a, **k):
        reached.append(1)
        raise RuntimeError(PAST_GATE)

    monkeypatch.setattr(front_door, "elect_front_door", stop_here)
    return reached, front_door.main


GATES = pytest.mark.parametrize("arm", [_arm_server, _arm_supervisor, _arm_front_door], ids=["server", "supervisor", "front_door"])


@GATES
def test_boot_refuses_while_held_and_proceeds_after(arm, root, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    reached, boot = arm(root, monkeypatch)
    path = _foreign_marker(root)
    assert boot() == 0
    assert reached == []
    assert "publish in progress" in capsys.readouterr().err
    path.unlink()
    with pytest.raises(RuntimeError, match=PAST_GATE):
        boot()
    assert reached == [1]


@GATES
def test_boot_refuses_a_wrong_or_missing_holder_token(arm, root, monkeypatch: pytest.MonkeyPatch) -> None:
    reached, boot = arm(root, monkeypatch)
    _foreign_marker(root, token="tok-held")
    monkeypatch.setenv(breadcrumb.PUBLISH_HOLDER_TOKEN_ENV, "tok-of-an-earlier-hold")
    assert boot() == 0
    assert reached == []


@GATES
def test_boot_carrying_the_holders_token_proceeds_under_the_marker(arm, root, monkeypatch: pytest.MonkeyPatch) -> None:
    reached, boot = arm(root, monkeypatch)
    _foreign_marker(root, token="tok-held")
    monkeypatch.setenv(breadcrumb.PUBLISH_HOLDER_TOKEN_ENV, "tok-held")
    with pytest.raises(RuntimeError, match=PAST_GATE):
        boot()
    assert reached == [1]


@GATES
def test_the_holder_proceeds_only_inside_its_successor_spawn_scope(arm, root, monkeypatch: pytest.MonkeyPatch) -> None:
    reached, boot = arm(root, monkeypatch)
    with breadcrumb.hold_publish_marker(root, holder="t"):
        assert boot() == 0
        assert reached == []
        with breadcrumb.holder_successor_spawn():
            with pytest.raises(RuntimeError, match=PAST_GATE):
                boot()
        assert boot() == 0
    assert reached == [1]


def test_holder_successor_may_spawn_beside_a_live_old_pair_and_nobody_else_may(root) -> None:
    """Make-before-break: the old pair's breadcrumb is live while the successor boots."""
    breadcrumb.write_breadcrumb(
        pipe="old-pipe",
        pid=os.getpid(),
        stable_pid_start_epoch=0,
        engine_sha="old",
        engine_root=root,
        started_at="2000-01-01T00:00:00Z",
    )
    with breadcrumb.hold_publish_marker(root, holder="t"):
        assert breadcrumb.should_spawn(root) is False
        with breadcrumb.holder_successor_spawn():
            assert breadcrumb.should_spawn(root) is True
        assert breadcrumb.should_spawn(root) is False


def test_holder_env_is_empty_for_a_non_holder_and_carries_the_token_for_the_holder(root) -> None:
    assert breadcrumb.publish_holder_env(root) == {}
    _foreign_marker(root)
    with breadcrumb.holder_successor_spawn():
        assert breadcrumb.publish_holder_env(root) == {}
    breadcrumb.publish_marker_path(root).unlink()
    with breadcrumb.hold_publish_marker(root, holder="t"):
        assert breadcrumb.publish_holder_env(root) == {}
        with breadcrumb.holder_successor_spawn():
            env = breadcrumb.publish_holder_env(root)
            assert list(env) == [breadcrumb.PUBLISH_HOLDER_TOKEN_ENV] and env[breadcrumb.PUBLISH_HOLDER_TOKEN_ENV]
    assert breadcrumb.publish_holder_env(root) == {}


def test_a_refused_supervisor_boot_records_why(root, monkeypatch: pytest.MonkeyPatch) -> None:
    _reached, boot = _arm_supervisor(root, monkeypatch)
    _foreign_marker(root)
    assert boot() == 0
    record = json.loads((breadcrumb.svc_dir(root) / supervisor.LAST_REFUSAL_FILENAME).read_text(encoding="utf-8"))
    assert record["reason"] == "publish_marker"
    assert record["pid"] == os.getpid()


def test_a_supervisor_that_loses_the_election_records_the_endpoint(root, monkeypatch: pytest.MonkeyPatch) -> None:
    _reached, boot = _arm_supervisor(root, monkeypatch)

    def lose(r):
        raise supervisor.election.ElectionLost("http.ep")

    monkeypatch.setattr(supervisor, "_elect_supervisor_slot", lose)
    assert boot() == 0
    record = json.loads((breadcrumb.svc_dir(root) / supervisor.LAST_REFUSAL_FILENAME).read_text(encoding="utf-8"))
    assert (record["reason"], record["detail"]) == ("election_lost", "http.ep")
