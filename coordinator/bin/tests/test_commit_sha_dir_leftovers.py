"""A publish run from a commit clone leaves no 40-hex folder under the scratch root.

Run: python -m pytest coordinator/bin/tests/test_commit_sha_dir_leftovers.py -q
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import machine_resolver, publish_round, run_scratch

_PUBLISH = Path(__file__).resolve().parents[1] / "publish.py"
_SHA = "a" * 40
_OTHER_SHA = "b" * 40


def _load():
    spec = importlib.util.spec_from_file_location("commit_sha_dir_leftovers_publish", _PUBLISH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load()


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    scratch, build = tmp_path / "scratch-root", tmp_path / "build-root"
    scratch.mkdir()
    build.mkdir()
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    monkeypatch.setenv(run_scratch.BUILD_PIN_ENV, str(build))
    monkeypatch.delenv(publish_round.ROUND_ENV, raising=False)
    monkeypatch.setattr(machine_resolver, "require_key", lambda _key: str(scratch))
    monkeypatch.setattr(publish, "_reap_dead_publish_temps", lambda: None)
    return scratch


def _run_publish(monkeypatch, repo_dir_name: str, body=lambda _rnd: None) -> None:
    """`publish.main` with `publish_round` naming its root as an engine at `repo_dir_name` would."""
    monkeypatch.setattr(publish_round, "_REPO_DIR_NAME", repo_dir_name)

    def _main(_argv):
        body(publish._ensure_round())
        return 0

    monkeypatch.setattr(publish, "_main", _main)
    assert publish.main([]) == 0


def _dead_pid() -> int:
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    proc.wait()
    return proc.pid


def test_a_publish_from_a_commit_clone_leaves_no_sha_folder(scratch, monkeypatch):
    opened: "list[Path]" = []
    _run_publish(monkeypatch, _SHA, opened.append)
    assert opened[0].parent == scratch / _SHA / publish_round.ROUND_KIND
    assert list(scratch.iterdir()) == []


def test_a_publish_from_a_named_repo_keeps_its_round_root(scratch, monkeypatch):
    _run_publish(monkeypatch, "some-repo")
    assert (scratch / "some-repo" / publish_round.ROUND_KIND).is_dir()


def test_a_peer_round_of_the_same_commit_survives_the_close(scratch, monkeypatch):
    peer = run_scratch.claim(_SHA, publish_round.ROUND_KIND, "round")
    _run_publish(monkeypatch, _SHA)
    assert peer.is_dir()


def test_a_dead_round_of_another_commit_is_removed_with_its_folders(scratch, monkeypatch):
    run_scratch.claim(_OTHER_SHA, publish_round.ROUND_KIND, "round", pid=_dead_pid())
    _run_publish(monkeypatch, "some-repo")
    assert not (scratch / _OTHER_SHA).exists()


def test_a_live_round_of_another_commit_stays(scratch, monkeypatch):
    live = run_scratch.claim(_OTHER_SHA, publish_round.ROUND_KIND, "round")
    _run_publish(monkeypatch, "some-repo")
    assert live.is_dir()


def test_a_sha_folder_with_no_round_root_is_reported_and_stays(scratch, monkeypatch, capsys):
    bare = scratch / _OTHER_SHA
    bare.mkdir()
    _run_publish(monkeypatch, "some-repo")
    assert bare.is_dir()
    assert str(bare) in capsys.readouterr().err


def test_a_claim_that_loses_its_folder_to_a_prune_is_retried(scratch, monkeypatch):
    real_claim, calls = run_scratch.claim, []

    def _claim(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise FileNotFoundError("round root pruned mid-claim")
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(run_scratch, "claim", _claim)
    _run_publish(monkeypatch, _SHA)
    assert len(calls) == 2
