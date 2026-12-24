"""pruner_runner names itself to both deleters and bounds the job's stdout/stderr file."""

from __future__ import annotations

import contextlib
import sys
import types
from unittest import mock

from coordinator_core.install import pruner_runner as pr

_JOURNAL = "coordinator_core.ops.deletion_journal"


def _repo(tmp_path, name):
    root = tmp_path / name
    root.mkdir()
    return root


def _run(roots, log, hygiene=None, prune=None):
    hygiene = hygiene or mock.Mock(return_value={"walk": {}, "records": []})
    prune = prune or mock.Mock(return_value={"pruned": []})
    with mock.patch.object(pr, "run_hygiene", hygiene), \
            mock.patch("coordinator_core.ops.fleet.prune_emitted.prune_emitted_output", prune), \
            mock.patch("coordinator_core.lifecycle.git_common_dir", lambda r: r / ".git"):
        return pr.run_once(roots, log_path=log)


def _oversize(log):
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("x" * (pr.MAX_LOG_BYTES + 1), encoding="utf-8")


def test_hygiene_apply_is_sent_the_timer_trigger(tmp_path):
    hygiene = mock.Mock(return_value={"walk": {}, "records": []})
    _run([_repo(tmp_path, "a")], tmp_path / "pruner.log", hygiene=hygiene)
    assert hygiene.call_args.args[0]["trigger"] == "pruner-timer"


def test_emitted_prune_runs_inside_the_timer_trigger_scope(tmp_path, monkeypatch):
    active = []

    @contextlib.contextmanager
    def trigger_scope(name):
        active.append(name)
        try:
            yield
        finally:
            active.pop()

    fake = types.ModuleType(_JOURNAL)
    fake.trigger_scope = trigger_scope
    monkeypatch.setitem(sys.modules, _JOURNAL, fake)
    seen = []

    def prune(*args, **kwargs):
        seen.append(list(active))
        return {"pruned": []}

    _run([_repo(tmp_path, "a")], tmp_path / "pruner.log", prune=prune)
    assert seen == [["pruner-timer"]] and active == []


def test_emitted_prune_still_runs_without_the_journal(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, _JOURNAL, None)
    results = _run([_repo(tmp_path, "a")], tmp_path / "pruner.log")
    assert results[0]["emitted_pruned"] == 0


def test_oversize_log_rotates_to_one_generation(tmp_path):
    log = tmp_path / "logs" / "pruner.log"
    _oversize(log)
    _run([], log)
    assert (tmp_path / "logs" / "pruner.log.1").stat().st_size == pr.MAX_LOG_BYTES + 1
    assert not log.exists()


def test_log_at_the_bound_is_left_alone(tmp_path):
    log = tmp_path / "pruner.log"
    log.write_text("x" * pr.MAX_LOG_BYTES, encoding="utf-8")
    _run([], log)
    assert log.exists() and not (tmp_path / "pruner.log.1").exists()


def test_unrotatable_log_never_stops_the_tick(tmp_path):
    log = tmp_path / "pruner.log"
    _oversize(log)
    (tmp_path / "pruner.log.1").mkdir()
    results = _run([_repo(tmp_path, "a")], log)
    assert results[0]["emitted_pruned"] == 0


def test_default_log_path_is_under_the_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "sh"))
    _oversize(tmp_path / "sh" / "logs" / "pruner.log")
    _run([], None)
    assert (tmp_path / "sh" / "logs" / "pruner.log.1").is_file()
