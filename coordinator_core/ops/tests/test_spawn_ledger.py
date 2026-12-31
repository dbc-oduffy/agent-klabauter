"""Spawn ledger store round-trip, reap, session-id validation and the detach-shape table."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import psutil
import pytest

from coordinator_core.ops import _spawn_ledger as ledger
from coordinator_core.ops._spawn_ledger import LedgerRow

SESSION = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


def _self_row(session=SESSION, agent="agent-1", argv=None):
    pid = os.getpid()
    return LedgerRow(pid, psutil.Process(pid).create_time(), session, agent, argv or ["python", "x.py"])


def test_round_trip(_home):
    row = _self_row()
    assert ledger.write_row(row) is True
    assert (_home / "spawn-ledger" / SESSION / f"{row.pid}.json").is_file()
    assert ledger.read_row(SESSION, row.pid) == row


def test_foreign_session_read_is_none_but_find_row_names_it():
    row = _self_row()
    assert ledger.write_row(row)
    assert ledger.read_row(OTHER, row.pid) is None
    assert ledger.find_row(row.pid) == row
    assert ledger.find_row(row.pid + 7919) is None


def test_delete_row():
    row = _self_row()
    ledger.write_row(row)
    ledger.delete_row(SESSION, row.pid)
    assert ledger.read_row(SESSION, row.pid) is None
    ledger.delete_row(SESSION, row.pid)  # absent row is a no-op


def test_reap_deletes_dead_pid_and_reused_ctime_on_write():
    child = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    child.wait()
    dead = LedgerRow(child.pid, 1.0, SESSION, "", ["python"])
    reused = LedgerRow(os.getpid(), 1.0, SESSION, "", ["python"])
    # Seed stale rows directly: write_row itself reaps, so write them through a path it cannot reap yet.
    for r in (dead, reused):
        p = ledger.ledger_root() / SESSION / f"{r.pid}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(r.__dict__), encoding="utf-8")
    live = _self_row()
    assert ledger.write_row(live)  # overwrites the reused-ctime row with the true one
    assert ledger.read_row(SESSION, dead.pid) is None
    assert ledger.read_row(SESSION, live.pid) == live


def test_reap_removes_ctime_mismatch_sibling(tmp_path):
    parent = psutil.Process()
    sibling = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        p = ledger.ledger_root() / SESSION / f"{sibling.pid}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(LedgerRow(sibling.pid, 1.0, SESSION, "", ["x"]).__dict__),
            encoding="utf-8",
        )
        assert ledger.write_row(_self_row())
        assert not p.exists()
        assert parent.is_running()
    finally:
        sibling.kill()
        sibling.wait()


@pytest.mark.parametrize("bad", ["", "../x", "a/b", "a.b", "C:x", "a" * 65, "x y"])
def test_bad_session_id_refused(bad, _home):
    row = LedgerRow(os.getpid(), 1.0, bad, "", [])
    assert ledger.write_row(row) is False
    assert ledger.read_row(bad, os.getpid()) is None
    ledger.delete_row(bad, os.getpid())
    assert not (_home / "spawn-ledger").exists()


def test_unresolved_settings_home_is_typed_refusal_naming_the_key(monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", "relative/not/rooted")
    with pytest.raises(ledger.SpawnLedgerUnavailable, match="COORDINATOR_SETTINGS_HOME"):
        ledger.ledger_root()
    row = _self_row()
    assert ledger.write_row(row) is False
    assert ledger.read_row(SESSION, row.pid) is None
    assert ledger.find_row(row.pid) is None


def test_corrupt_row_is_none():
    p = ledger.ledger_root() / SESSION / "5.json"
    p.parent.mkdir(parents=True)
    p.write_text("{not json", encoding="utf-8")
    assert ledger.read_row(SESSION, 5) is None


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "echo hi && git status",
        "echo a > b 2>&1",
        "echo nohup",
        "grep nohup file.txt",
        "echo hi 2>&1 | cat",
        "cat a && echo $HOME",
        "",
    ],
)
def test_detach_shape_none(command):
    assert ledger.detach_shape(command) == "none"


@pytest.mark.parametrize(
    "command",
    [
        "nohup python loop.py > out.log 2>&1 &",
        "python loop.py &",
        "sleep 5 & echo started",
        "setsid python srv.py",
        "FOO=1 nohup python a.py",
        "nohup bash -c 'python a.py' &",
        "cd d && nohup python a.py &",
        "python a.py & disown",
        "python a.py; disown %1",
        "Start-Process -FilePath python -ArgumentList x.py",
        "Start-Process python x.py",
        "saps notepad",
        "/usr/bin/nohup python a.py",
        "nohup python a.py 2>&1 &",
    ],
)
def test_detach_shape_recordable(command):
    assert ledger.detach_shape(command) == "recordable"


@pytest.mark.parametrize(
    "command",
    [
        "eval \"$CMD\" &",
        "nohup eval foo &",
        "$RUNNER arg &",
        "nohup $RUNNER arg &",
        "$(which python) a.py &",
        "bash -c \"$x\" &",
        "nohup bash -c \"$x\" &",
        "sh -c $x &",
        "bash -c &",
        "nohup bash -c 'eval foo' &",
        "setsid $X",
        "Start-Process -FilePath $exe",
        "Start-Process $exe -ArgumentList x",
        "nohup &",
        "python a.py & disown ; $X & ",
        "nohup 'unterminated &",
    ],
)
def test_detach_shape_opaque(command):
    assert ledger.detach_shape(command) == "opaque"


@pytest.mark.parametrize(
    "command",
    [
        "python3 send.py peer \"$MSG & more\"",
        "python3 send.py peer 'a & b'",
        "python3 send.py peer \"$MSG\" # it's a & b",
        "cat <<'EOF'\nit's a & b\n$X &\nnohup $CMD &\nEOF",
        "python3 send.py peer \"$(cat <<'EOF'\nit's here & there\nEOF\n)\"",
        "cat <<-EOF | cat\n\tdon't & stop\n\tEOF\necho done",
        "cat <<EOF\nhello\nEOF\ncat <<'END'\nx & y\nEND",
        "echo don't stop & go",
    ],
)
def test_detach_shape_foreground_message_data_is_none(command):
    assert ledger.detach_shape(command) == "none"


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF'\nbody & text\nEOF\nnohup $CMD > out.log 2>&1 &",
        "cat <<'EOF' && nohup $CMD &\nbody\nEOF",
        "echo \"<<X\"\nnohup $CMD &\nX",
        "cat <<'EOF'\nunterminated body\nnohup $CMD &",
        "echo it's; nohup $CMD",
        "echo it's $CMD &",
        "cat <<EOF\n$(nohup $CMD &)\nEOF",
        "cat <<EOF\n`nohup $CMD &`\nEOF",
    ],
)
def test_detach_shape_real_detach_beside_message_data_is_opaque(command):
    assert ledger.detach_shape(command) == "opaque"


def test_opaque_head_without_detach_word_is_none():
    assert ledger.detach_shape("eval \"$CMD\"") == "none"
    assert ledger.detach_shape("$RUNNER arg") == "none"


def test_run_in_background_marks_the_whole_command_detached():
    assert ledger.detach_shape("python a.py", run_in_background=True) == "recordable"
    assert ledger.detach_shape("eval \"$X\"", run_in_background=True) == "opaque"
    assert ledger.detach_shape("python a.py", run_in_background=False) == "none"


@pytest.mark.parametrize(
    "command,expected",
    [
        ("if($x){& $py s}", "none"),
        ("if($x){RETURN & $py s}", "none"),
        ("if($x){& python s.py &}", "recordable"),
        ("if($x){& $py s &}", "opaque"),
        ("if($x){& Start-Process python}", "recordable"),
        ("Start-Process $exe -Wait {& python s.py}", "opaque"),
        ("if($x){a} & $py s", "none"),
        ("if($x){a}else{b} & $py s", "none"),
        ("$sb={param($a) & $py $a}", "none"),
        ("$tool {a} & $py s", "opaque"),
        ("if($x){a} &", "opaque"),
        ('& $tool {& python x} -a "{" &', "opaque"),
        ("& $py s return & echo done", "opaque"),
        ("& $py s '{' & echo done", "opaque"),
    ],
)
def test_powershell_call_operator_after_a_brace_is_not_a_background_start(command, expected):
    assert ledger.detach_shape(command, powershell=True) == expected


def test_caller_naming_no_tool_keeps_bash_grammar():
    assert ledger.detach_shape("if($x){& $py s}") == "opaque"


def test_powershell_here_string_body_is_data_not_a_detached_stage():
    from coordinator_core.ops._spawn_ledger import detach_shape

    body = "# observer: don't Start-Process here\nlines = ['.detach', 'q']\nstart-process is never called\n"
    assert detach_shape(f"$gen = @'\n{body}'@\nSet-Content -Path gen.py -Value $gen\npython -B gen.py\n") == "none"
    assert detach_shape(f'$t = @"\n{body}"@\nSet-Content obs.txt $t') == "none"


def test_powershell_here_string_does_not_hide_a_real_detached_launch():
    from coordinator_core.ops._spawn_ledger import detach_shape

    assert detach_shape("$s = @'\ndata\n'@\nStart-Process $exe") == "opaque"
    assert detach_shape('$s = @"\n$(Start-Process $x)\n"@\nStart-Process $exe') == "opaque"


@pytest.mark.parametrize("command", [
    "if($x){ & $exe | Out-Null & }",
    "if($x){ & (Get-X) & }",
    "if($x){ & $exe && c & }",
    "if($x){ & $exe `\n & }",
    "if($x){ & a.exe }; & nohup $e",
    "if($x){ & a.exe }; & setsid $e",
    "if($x){ & a.exe }; $p = Start-Process $exe",
    "if($x){ Start-ThreadJob { & $exe } }",
    "if($x){ icm -AsJob { & $exe } }",
    "Start-Job -ScriptBlock $sb",
    "start /b $exe",
    "if($x){ start $exe }",
    "& $exe &;b",
    "((& $e &))",
    "$x = (& $exe 1 &)",
    "(& $exe a) &",
    "& $exe 1 &\nb.exe",
    "if($true){ & $exe 1 &\n}",
])
def test_powershell_detach_of_an_unnameable_command_is_opaque(command: str) -> None:
    assert ledger.detach_shape(command, powershell=True) == "opaque"


@pytest.mark.parametrize("command,expected", [
    ("& $exe a 2>&1\nb.exe", "none"),
    ("(& $exe a 2>&1)", "none"),
    ("& (Get-X) 1", "none"),
    ("& $exe start now", "none"),
    ("$o = @'\na & b > c\n'@\n& $exe", "none"),
    ("cat <<'EOF'\na & b > c\nEOF", "none"),
    ("start notepad", "recordable"),
    ("Start-Job { python a.py }", "recordable"),
    ("if($x){ & a.exe & }", "recordable"),
])
def test_powershell_foreground_and_literal_detaches_are_not_opaque(command: str, expected: str) -> None:
    assert ledger.detach_shape(command, powershell=True) == expected


@pytest.mark.parametrize("command", ["(& $exe 1 &)", "start /b $exe", "Start-Job -ScriptBlock $sb"])
def test_bash_reading_does_not_take_the_powershell_detach_rules(command: str) -> None:
    assert ledger.detach_shape(command) != "opaque"
