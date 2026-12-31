"""Synthetic captures through coordinator/bin/process-cpu-trace-report.py. No Windows, no processes."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "process-cpu-trace-report.py"
_spec = importlib.util.spec_from_file_location("process_cpu_trace_report", _PATH)
mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mod
_spec.loader.exec_module(mod)

S = mod.SECOND
T0 = mod.EPOCH_1970 + 1_700_000_000 * S
HZ = 3_000_000_000
CPUS = 4
ENGINE_NAMES = frozenset({"queue-append"})
TRACE_PID = 9000
HOOK_CMD = (
    'python3 -c "import os,sys;sys.stderr.write(\\"COORDINATOR HOOK SEAM: x\\")" '
    r"C:\Users\zaphodb\.claude\plugins\doe\hooks\scripts\hook-dispatch.py PreToolUse C:\Users\zaphodb\x\_hook_boot.py"
)
TOOL_CMD = r'"C:\Program Files\Git\bin\bash.exe" -c "source /c/Users/zaphodb/.claude/shell-snapshots/snapshot-bash-1.sh && eval \"x\""'


class Box:
    """Builds a capture whose busy time equals the CPU it was told about."""

    def __init__(self, seconds=10):
        self.seconds, self.rows, self.used, self.seq = seconds, [], 0.0, 100
        self.living, self.lost = {}, 0
        self.live(4, 0, "System", None, age=9999, cpu=0.0, total=5.0)
        self.live(900, 1, "explorer.exe", r"C:\Windows\explorer.exe", cpu=4.0)
        self.live(1000, 900, "claude.exe", "claude", cpu=2.0)
        self.live(TRACE_PID, 900, "powershell.exe", "powershell -File process-cpu-trace.ps1", cpu=0.5)

    def live(self, pid, ppid, image, cmd, cpu=0.0, total=50.0, age=600, hz=HZ, seq=True):
        """A process alive the whole window: `total` CPU-s before it, `cpu` in it."""
        create = T0 - age * S
        for at, spent in (("start", total), ("end", total + cpu)):
            self.rows.append({"t": "proc", "at": at, "pid": pid, "ppid": ppid, "create": create, "cpu": int(spent * S),
                              "cycles": int(spent * hz), "image": image, "cmd": cmd})
        self.seq += 1
        if seq:
            self.rows.append({"t": "rundown", "pid": pid, "seq": self.seq, "create": create, "ppid": ppid, "pseq": 0, "image": image})
        self.used += cpu
        self.living[pid] = self.seq
        return self.seq

    def run(self, pid, ppid, image, cmd, cpu, at=1.1, life=0.5, pseq=None, stop=True, cost=True):
        create, self.seq = T0 + int(at * S), self.seq + 1
        self.rows.append({"t": "start", "time": create, "pid": pid, "seq": self.seq, "create": create, "ppid": ppid,
                          "pseq": self.living.get(ppid) if pseq is None else pseq, "image": "\\Device\\HarddiskVolume3\\Windows\\" + image})
        if cmd is not None:
            self.rows.append({"t": "cmd", "time": create + 500, "op": 1, "pid": pid, "cmd": cmd})
        if stop:
            self.stop(pid, self.seq, create, create + int(life * S), image, cpu, cost)
        self.used += cpu
        self.living[pid] = self.seq
        return self.seq

    def stop(self, pid, seq, create, gone, image, cpu, cost=True):
        self.rows.append({"t": "stop", "time": gone, "pid": pid, "seq": seq, "create": create, "exit": gone,
                          "cycles": int(cpu * HZ) if cost else None, "image": image[:14]})

    def write(self, tmp_path, busy=None, commands="kernel logger"):
        busy = self.used if busy is None else busy
        rows = list(self.rows)
        for i in range(self.seconds + 1):
            part = i / self.seconds
            whole = int(CPUS * i * S)
            work = int(busy * part * S)
            rows.append({"t": "tick", "time": T0 + i * S, "cpus": CPUS, "idle": whole - work, "kernel": whole - work // 2,
                         "user": work // 2, "dpc": 0, "interrupt": 0, "living": 0, "processes": 9})
        rows.append({"t": "meta", "format": 1, "seconds": self.seconds, "trace_pid": TRACE_PID, "user": "zaphodb", "commands": commands,
                     "windows": "10.0", "sessions": {"cost": {"events_lost": self.lost, "buffers_lost": 0}}})
        path = tmp_path / "capture.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return path

    def report(self, tmp_path, **kw):
        return mod.report(mod.load(self.write(tmp_path, **kw)), tmp_path / "projects", None, ENGINE_NAMES)


def owner(result, name):
    return next((o for o in result["owners"] if o["owner"] == name), None)


def test_clean_run_is_accepted_and_adds_up(tmp_path):
    box = Box()
    box.run(2000, 1000, "python3.exe", HOOK_CMD, 0.4)
    result = box.report(tmp_path)
    assert result["verdict"] == {"accepted": True, "reasons": [], "notes": [], "records_lost": {"cost": 0},
                                 "short_lived": {"accepted": True, "reasons": []}}
    assert result["cost"]["gap_percent"] < 0.1
    hook = owner(result, mod.HOOK)
    assert (hook["starts"], hook["cpu_s"], hook["median_ms_per_start"]) == (1, 0.4, 400.0)
    assert hook["percent_of_box"] == 1.0  # 0.4 s of 10 s x 4 CPUs
    assert owner(result, mod.TRACE)["cpu_s"] == 0.5
    assert result["transient_row"]["average_percent"] == 1.0
    assert result["transient_row"]["without_hooks_percent"] == 0.0


def test_attribution_walks_through_a_dead_parent(tmp_path):
    box = Box()
    shell = box.run(2000, 1000, "bash.exe", TOOL_CMD, 0.01, at=1.1, life=0.05)
    middle = box.run(2001, 2000, "make-things.exe", None, 0.01, at=1.12, life=0.2, pseq=shell)
    box.run(2002, 2001, "sleep.exe", "sleep 1", 0.3, at=1.3, life=0.4, pseq=middle)
    result = box.report(tmp_path)
    tool = owner(result, mod.TOOL_SHELL)
    assert (tool["starts"], tool["cpu_s"]) == (3, 0.32)
    assert owner(result, mod.UNNAMED) is None


def test_a_reused_pid_does_not_take_another_process_children(tmp_path):
    box = Box()
    first = box.run(2000, 1000, "python3.exe", HOOK_CMD, 0.1, at=1.1, life=0.2)
    box.run(2000, 900, "chrome.exe", "chrome", 0.1, at=2.1, life=5.0)
    box.run(2001, 2000, "git.exe", "git status", 0.2, at=3.0, life=0.2)
    box.run(2002, 2000, "git.exe", "git status", 0.3, at=3.0, life=0.2, pseq=first)
    result = box.report(tmp_path)
    assert owner(result, mod.HOOK)["cpu_s"] == 0.4
    assert owner(result, mod.OTHER)["cpu_s"] == 4.0 + 0.1 + 0.2


def test_without_sequence_numbers_the_parent_must_be_alive_at_that_moment(tmp_path):
    box = Box()
    box.run(2000, 1000, "python3.exe", HOOK_CMD, 0.05, at=1.1, life=0.2)
    box.run(2001, 2000, "git.exe", "git status", 0.1, at=1.2, life=0.05)
    box.run(2002, 2000, "git.exe", "git status", 0.2, at=2.0, life=0.2)
    box.run(2000, 900, "chrome.exe", "chrome", 0.05, at=5.0)
    for row in box.rows:
        row.update({k: None for k in ("seq", "pseq") if k in row})
    result = box.report(tmp_path)
    assert owner(result, mod.HOOK)["cpu_s"] == 0.15
    assert owner(result, mod.UNNAMED)["cpu_s"] == 0.2


def test_conhost_is_charged_to_its_parents_owner(tmp_path):
    box = Box()
    hook = box.run(2000, 1000, "python3.exe", HOOK_CMD, 0.2, at=1.1, life=0.3)
    box.run(2001, 2000, "conhost.exe", r"\??\C:\Windows\system32\conhost.exe 0xffffffff -ForceV1", 0.05, at=1.11, life=0.4, pseq=hook)
    cargo = box.run(2002, 1000, "cargo.exe", "cargo build", 0.2, at=2.1, life=0.3)
    box.run(2003, 2002, "conhost.exe", None, 0.05, at=2.11, life=0.4, pseq=cargo)
    result = box.report(tmp_path)
    assert owner(result, mod.HOOK)["cpu_s"] == 0.25
    assert owner(result, mod.BUILD)["cpu_s"] == 0.25
    assert {r["owner"] for r in result["rows"] if r["image"] == "conhost.exe"} == {mod.HOOK, mod.BUILD}


def test_cpu_used_before_the_window_is_not_counted(tmp_path):
    box = Box()
    seq = box.live(3000, 1000, "UnrealEditor-Cmd.exe", "UnrealEditor-Cmd game", cpu=0.0, total=400.0)
    box.rows = [r for r in box.rows if not (r["t"] == "proc" and r["at"] == "end" and r["pid"] == 3000)]
    box.stop(3000, seq, T0 - 600 * S, T0 + 5 * S, "UnrealEditor-Cmd.exe", 403.0)
    box.used += 3.0
    result = box.report(tmp_path)
    unreal = owner(result, mod.UNREAL)
    assert (unreal["starts"], unreal["cpu_s"]) == (0, 3.0)
    assert unreal["cpu_s_by_lifetime"]["over 5 s"] == 3.0
    assert unreal["row_cpu_s"] == 0.0
    assert result["verdict"]["accepted"]


def test_calibration_uses_this_box_rate(tmp_path):
    box = Box()
    result = box.report(tmp_path)
    assert result["calibration"]["hz"] == pytest.approx(HZ, rel=1e-6)
    idle = Box()
    idle.rows = [r for r in idle.rows if r.get("pid") == 4]
    with pytest.raises(mod.BadCapture, match="cycles into seconds"):
        idle.report(tmp_path)


def test_lifetime_split_and_the_row_only_takes_whole_lives_between_readings(tmp_path):
    box = Box()
    box.run(2000, 1000, "cargo.exe", "cargo", 0.1, at=1.2, life=0.5)
    box.run(2001, 1000, "cargo.exe", "cargo", 0.2, at=1.8, life=0.5)
    box.run(2002, 1000, "cargo.exe", "cargo", 0.4, at=2.0, life=3.0)
    box.run(2003, 1000, "cargo.exe", "cargo", 0.8, at=2.0, life=6.0)
    row = owner(box.report(tmp_path), mod.BUILD)
    assert row["cpu_s_by_lifetime"] == {"under 1 s": 0.3, "1 to 5 s": 0.4, "over 5 s": 0.8, "still running at the end": 0.0}
    assert row["row_cpu_s"] == 0.1


def test_lost_events_reject_the_run_but_the_table_is_still_printed(tmp_path, capsys):
    box = Box()
    box.lost = 7
    code = mod.main(["--capture", str(box.write(tmp_path)), "--out", str(tmp_path / "out"), "--transcripts", str(tmp_path / "none")])
    text = capsys.readouterr().out
    assert code == 1
    assert text.startswith("REJECTED")
    assert "dropped 7 trace records" in text
    assert "BY OWNER" in text
    assert json.loads((tmp_path / "out" / "process-cpu-trace.json").read_text())["verdict"]["accepted"] is False


def test_reconciliation_failure_rejects(tmp_path):
    box = Box()
    result = box.report(tmp_path, busy=box.used * 1.2)
    assert not result["verdict"]["accepted"]
    assert "less than the CPU time Windows says was used" in result["verdict"]["reasons"][0]


def test_unnamed_at_one_percent_rejects(tmp_path):
    box = Box()
    box.run(2000, 7777, "python.exe", "python job.py", 0.41, pseq=5)
    result = box.report(tmp_path)
    assert owner(result, mod.UNNAMED)["cpu_s"] == 0.41
    assert "could not be named" in result["verdict"]["reasons"][0]


def test_an_unnamed_long_runner_does_not_reject_the_short_lived_figure(tmp_path):
    box = Box()
    box.live(7000, 6999, "python.exe", "python server.py", cpu=1.0)
    verdict = box.report(tmp_path)["verdict"]
    assert not verdict["accepted"] and verdict["short_lived"] == {"accepted": True, "reasons": []}


def test_an_unnamed_short_life_rejects_both(tmp_path):
    box = Box()
    box.run(7000, 6999, "python.exe", "python job.py", 1.0, pseq=77)
    verdict = box.report(tmp_path)["verdict"]
    assert not verdict["accepted"] and not verdict["short_lived"]["accepted"]


def test_slower_refresh_counts_longer_lives(tmp_path):
    box = Box()
    box.run(2000, 1000, "python3.exe", HOOK_CMD, 0.4, at=1.1, life=0.5)
    box.run(2001, 1000, "cl.exe", "cl", 2.0, at=2.5, life=2.0)
    got = {b["seconds_between_readings"]: b for b in box.report(tmp_path)["transient_row"]["by_refresh"]}
    assert [got[n]["started_and_gone_percent"] for n in (1, 5)] == [1.0, 6.0]
    assert got[1]["anything_that_ended_percent"] == 2.25  # the last half second of cl.exe, on average use
    assert got[5]["started_and_gone_highest"] == 12.0


def test_a_process_that_dodges_the_clock_is_listed_not_hidden(tmp_path):
    box = Box()
    box.live(7001, 900, "ticker.exe", "ticker", cpu=0.3, hz=HZ * 10)
    odd = box.report(tmp_path)["calibration"]["far_from_it"]
    assert [(o["image"], o["ghz"]) for o in odd] == [("ticker", 30.0)]


def test_stop_without_cost_and_vanished_processes_reject(tmp_path):
    box = Box()
    box.run(2000, 1000, "git.exe", "git", 0.0, cost=False)
    box.run(2001, 1000, "git.exe", "git", 0.0, stop=False)
    box.run(2002, 1000, "git.exe", "git", 0.0, stop=False)
    reasons = " ".join(box.report(tmp_path)["verdict"]["reasons"])
    assert "without a CPU cost" in reasons
    assert "vanished without a stop record" in reasons


def test_a_capture_that_was_cut_short_gives_no_report(tmp_path, capsys):
    path = Box().write(tmp_path)
    path.write_text("".join(line for line in path.read_text().splitlines(True) if '"meta"' not in line))
    assert mod.main(["--capture", str(path), "--out", str(tmp_path / "out")]) == 2
    assert "cut short" in capsys.readouterr().err


@pytest.mark.parametrize(("image", "cmd", "expected"), [
    ("python3.exe", HOOK_CMD, mod.HOOK),
    ("python3.exe", r"python3 C:\x\hooks\example-retrieval-repo-grep-nudge.py", mod.HOOK),
    ("hook-run.exe", "hook-run x", mod.HOOK),
    ("bash.exe", 'bash -c "C:/x/bin/statusline.exe"', mod.STATUS),
    ("statusline.exe", "statusline", mod.STATUS),
    ("coordinator-invoke.exe", "coordinator-invoke op {}", mod.ENGINE),
    ("python.exe", r"python C:\x\coordinator\bin\queue-append.py --x", mod.ENGINE),
    ("python.exe", "python -X utf8 -m pytest -n 8", mod.PYTEST),
    ("python.exe", r"python.exe C:\x\Scripts\pytest.exe -q", mod.PYTEST),
    ("python.exe", "python -m coordinator_core.warm.server --x", mod.DAEMON),
    ("rustc.exe", "rustc", mod.BUILD),
    ("ShaderCompileWorker.exe", "x", mod.UNREAL),
    ("bash.exe", TOOL_CMD, mod.TOOL_SHELL),
    ("bash.exe", 'bash -c "echo hi"', mod.CLAUDE_SHELL),
    ("git.exe", "git add coordinator/hooks/scripts/hook-dispatch.py", mod.CLAUDE),
    ("MsMpEng.exe", None, mod.DEFENDER),
])
def test_owner_of_a_child_of_claude(tmp_path, image, cmd, expected):
    box = Box()
    box.run(2000, 1000, image, cmd, 0.2)
    assert next(r for r in box.report(tmp_path)["rows"] if r["starts"])["owner"] == expected


def test_a_hook_script_run_by_a_test_belongs_to_the_test(tmp_path):
    box = Box()
    test = box.run(2000, 1000, "python.exe", "python -m pytest", 0.1, life=2)
    box.run(2001, 2000, "python3.exe", HOOK_CMD, 0.1, pseq=test)
    real = box.run(2002, 1000, "python3.exe", HOOK_CMD, 0.1, life=2)
    box.run(2003, 2002, "coordinator-invoke.exe", "x", 0.2, pseq=real)
    result = box.report(tmp_path)
    assert owner(result, mod.PYTEST)["cpu_s"] == 0.2
    assert owner(result, mod.HOOK)["cpu_s"] == 0.1
    assert result["hooks_and_below"]["cpu_s"] == 0.3


def test_nothing_private_leaves_the_capture(tmp_path, capsys):
    box = Box()
    secret = "sk-SECRETTOKEN123"
    box.run(2000, 1000, "python.exe", rf'python "C:\Users\zaphodb\work\deploy.py" --token {secret}', 0.1)
    box.run(2001, 1000, "bash.exe", f'bash -c "API_KEY={secret} python x.py"', 0.1)
    box.run(2002, 1000, "python.exe", rf"python C:\Users\zaphodb\zaphodb_notes.py {secret}", 0.1)
    box.run(2003, 1000, "zaphodb-tool.exe", secret, 0.1)
    box.run(2004, 1000, "python.exe", f"python -m {secret}/x", 0.1)
    box.run(2005, 1000, "node.exe", "node /c/Users/fordp/fordp.js", 0.1)
    box.run(2006, 1000, "powershell.exe", f"powershell -EncodedCommand {secret}", 0.1)
    projects = tmp_path / "projects"
    transcript(projects / "p" / "a.jsonl", [("Bash", "t1", 1, {"command": secret})])
    code = mod.main(["--capture", str(box.write(tmp_path)), "--out", str(tmp_path / "out"), "--transcripts", str(projects)])
    assert code == 0
    written = capsys.readouterr().out + "".join(f.read_text(encoding="utf-8") for f in (tmp_path / "out").iterdir())
    assert "deploy.py" in written
    for private in (secret, "SECRET", "zaphodb", "fordp", "Users", "API_KEY", "\\\\", "HarddiskVolume", "--token"):
        assert private not in written
    result = json.loads((tmp_path / "out" / "process-cpu-trace.json").read_text(encoding="utf-8"))
    for row in result["rows"]:
        assert not set("/\\\"'=") & set(row["image"] + row["script"] + row["parent_image"])


def test_redaction_of_a_short_user_name_leaves_other_words_alone():
    redact = mod.Redactor({"jo"}, {"claude"})
    assert redact("jo_notes.py") == "(redacted)"
    assert redact("join.py") == "join.py"
    assert redact(r"C:\x\test_thing-0123456789abcdef.exe") == "test_thing-(hash).exe"


def transcript(path, calls):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for name, ident, at, body in calls:
            when = datetime.fromtimestamp(1_700_000_000 + at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            fh.write(json.dumps({"type": "assistant", "timestamp": when, "sessionId": path.stem, "message": {
                "content": [{"type": "text", "text": "x"}, {"type": "tool_use", "id": ident, "name": name, "input": body}]}}) + "\n")


def test_tool_calls_count_names_in_the_window_once(tmp_path):
    projects = tmp_path / "projects"
    transcript(projects / "p" / "a.jsonl", [("Bash", "1", 1, {}), ("Bash", "2", 5, {}), ("Read", "3", 60, {}), ("Bash", "0", -3, {})])
    transcript(projects / "p" / "a" / "subagents" / "b.jsonl", [("Grep", "4", 2, {}), ("Bash", "1", 1, {})])
    calls = Box().report(tmp_path)["tool_calls"]
    assert calls == {"transcripts_found": True, "calls": 3, "sessions_with_a_call": 2, "by_tool": {"Bash": 2, "Grep": 1}}


def test_capture_script_is_plain_ascii():
    # external-constraint: Windows PowerShell 5.1 reads a file without a byte-order mark in the box's old code page.
    _PATH.with_name("process-cpu-trace.ps1").read_text(encoding="ascii")
