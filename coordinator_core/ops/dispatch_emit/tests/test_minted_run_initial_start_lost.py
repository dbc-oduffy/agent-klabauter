"""`initial_only` is the start command that fire_wait and engine_ask.submit hand out: a lost one must not vanish."""
import time

import pytest

from coordinator_core.ask_spool import drain, notice
from coordinator_core.ops.dispatch_emit import auto_resume_gate
from coordinator_core.ops.dispatch_emit.tests.test_minted_run_initial_start import (
    RUN, _owned_initial, _start, repo,  # noqa: F401
)


@pytest.mark.parametrize("taken", [False, True])
def test_a_lost_initial_start_is_repeated_or_named(repo, tmp_path, monkeypatch, taken):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(auto_resume_gate, "since", lambda: 0.0)
    monkeypatch.setattr(auto_resume_gate, "admit", lambda run_id: None)
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    heard = []
    for name in ("append_never_launched_notice", "append_unstarted_notice"):
        if hasattr(notice, name):
            monkeypatch.setattr(notice, name, lambda *args: heard.append(args) or True)
    _owned_initial(repo)
    if taken:
        answer = _start(repo)
        assert answer["ok"], answer
    fires = []
    for after in (3700, 7300, 80000):
        drain._sweep_minted_never_launched(
            str(repo), time.time() + after, fire=lambda *a: fires.append(a) or {"fire_id": "x", "state": "running"})
    why = drain.why_not_started(repo, RUN, time.time() + 7300, lambda: [])
    assert fires or heard, why
