"""pm-turns CLI: quote/referent read-back is byte-identical, absent turns exit 1, bad usage 2."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.testing import git_setup

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REPO = Path(__file__).resolve().parents[3]
CLI = REPO / "coordinator" / "bin" / "pm-turns.py"
SID = "pmturns-test-sid"
TRICKY = 'say "hi"\nline two sep é中文\n'


@pytest.fixture
def repo(tmp_path):
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (hub_for_common(tmp_path / ".git") / SID).mkdir(parents=True)
    return tmp_path


def _append(repo, prompt, referent=None):
    sys.path.insert(0, str(REPO))
    from coordinator_core.ops.baton_pm_turns import append_turn

    res = append_turn(prompt, session_id=SID, cwd=str(repo), referent=referent)
    assert res["ok"], res
    return res


def _run(repo, *args):
    return subprocess.run([sys.executable, str(CLI), *args], cwd=repo,
                          capture_output=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _log_lines(repo):
    path = hub_for_common(repo / ".git") / SID / "pm_turns.jsonl"
    return path.read_bytes().split(b"\n")


def test_quote_is_byte_identical(repo):
    _append(repo, "first")
    _append(repo, TRICKY)
    proc = _run(repo, "quote", "1", "--session-id", SID)
    assert proc.returncode == 0, proc.stderr
    stored = json.loads(_log_lines(repo)[1].decode("utf-8"))["prompt"]
    assert proc.stdout == stored.encode("utf-8") == TRICKY.encode("utf-8")


def test_absent_turn_exits_1_with_empty_stdout(repo):
    _append(repo, "only")
    proc = _run(repo, "quote", "9", "--session-id", SID)
    assert proc.returncode == 1
    assert proc.stdout == b""
    assert proc.stderr


def test_non_int_exits_2(repo):
    assert _run(repo, "quote", "abc").returncode == 2
    assert _run(repo).returncode == 2


def test_referent_round_trips(repo):
    excerpt = 'EM said "go"\n é '
    _append(repo, "yes", referent={"excerpt": excerpt})
    proc = _run(repo, "referent", "0", "--session-id", SID)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == excerpt.encode("utf-8")


def test_referent_falls_back_to_transcript_uuid(repo):
    _append(repo, "yes", referent={"transcript_uuid": "abc-123"})
    proc = _run(repo, "referent", "0", "--session-id", SID)
    assert (proc.returncode, proc.stdout) == (0, b"abc-123")


def test_referent_absent_exits_1(repo):
    _append(repo, "no referent")
    proc = _run(repo, "referent", "0", "--session-id", SID)
    assert proc.returncode == 1
    assert proc.stdout == b""


def test_process_time_under_200ms(repo):
    resource = pytest.importorskip("resource")
    _append(repo, "x")
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    proc = _run(repo, "quote", "0", "--session-id", SID)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert proc.returncode == 0 and proc.stdout == b"x"
    spent = (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime)
    assert spent < 0.2, spent


def test_window_prints_json_turns_newest_first(repo):
    _append(repo, "first")
    _append(repo, "second")
    proc = _run(repo, "window", "--session-id", SID)
    assert proc.returncode == 0, proc.stderr
    window = json.loads(proc.stdout.decode("utf-8"))
    assert [w["turn"] for w in window] == [1, 0]
    assert window[0]["text"] == "second"


def test_engine_unavailable_exits_3_with_plain_message_and_no_raw_exception(monkeypatch, capsys, tmp_path):
    import importlib.util

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.syspath_prepend(str(CLI.parent))
    spec = importlib.util.spec_from_file_location("pm_turns_cli", CLI)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def boom():
        exc = RuntimeError("secret-rung-detail")
        exc.cause = "not_found"
        raise exc

    monkeypatch.setattr(mod, "_load_op", boom)
    assert mod.main(["quote", "1"]) == 3
    out, err = capsys.readouterr()
    assert out == ""
    assert "pm-turns did not run" in err and "secret-rung-detail" not in err


def test_window_with_no_log_prints_empty_list(repo):
    proc = _run(repo, "window", "--session-id", "no-such-session")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.decode("utf-8")) == []
