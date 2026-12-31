#!/usr/bin/env python3
"""Say who spent the CPU in a process-cpu-trace.ps1 capture.

Reads the raw capture (private, holds full command lines) and writes process-cpu-trace.json and
process-cpu-trace.txt, which hold owners, image names and script basenames only.
Exit 0: run accepted. Exit 1: run rejected, table still written and marked. Exit 2: capture unusable.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SECOND = 10_000_000  # FILETIME ticks
EPOCH_1970 = 116_444_736_000_000_000
SAME_CREATE = SECOND // 100
RECONCILE_LIMIT = 5.0
UNNAMED_LIMIT = 1.0
UNNAMED_ROW_LIMIT = 0.25
REFRESHES = (1, 2, 5, 10, 20, 30)
RATE_SPREAD = 1.5

HOOK = "hook"
STATUS = "status line"
ENGINE = "engine or door"
PYTEST = "pytest"
UNREAL = "Unreal"
BUILD = "compiler or cargo"
TOOL_SHELL = "Bash-tool shell"
CLAUDE_SHELL = "claude shell, no tool mark"
CLAUDE = "claude itself"
DAEMON = "daemon"
DEFENDER = "Defender"
SYSTEM = "System"
OTHER = "other program"
TRACE = "this trace"
UNNAMED = "unnamed"

SHELLS = {"bash", "sh", "dash", "zsh", "cmd", "pwsh", "powershell"}
PYTHONS = re.compile(r"^(pythonw?[\d.]*|py|pyw)$")
GENERIC = SHELLS | {"conhost", "openconsole", "node", "git", "sleep", "env", "timeout", "xargs", "uv", "uvx", "npx", "npm", "bun"}
BUILD_IMAGES = {
    "cl", "c1", "c1xx", "c2", "link", "lib", "ml64", "rc", "mt", "cvtres", "csc", "vbcscompiler", "msbuild", "ninja", "cmake",
    "nmake", "make", "mspdbsrv", "vctip", "cargo", "rustc", "rustdoc", "rustup", "rust-lld", "lld-link", "lld", "clang", "clang-cl",
    "clang++", "gcc", "g++", "cc1", "cc1plus", "as", "ld", "build-script-build", "sccache", "zig",
}
UNREAL_IMAGES = re.compile(r"^(unreal|shadercompileworker|crashreportclient|livecoding|zenserver|epicwebhelper|interchangeworker)")
DEFENDER_IMAGES = {"msmpeng", "mpdefendercoreservice", "nissrv", "mpcmdrun"}
DAEMON_RE = re.compile(
    r"coordinator_core\.warm\.(server|supervisor)|coordinator_core[./]warm[./](server|supervisor)|sidecar|unimatrix"
    r"|example_retrieval_repo|relay|router|memory-governor|(^|[^a-z])mcp([^a-z]|$)|daemon", re.I)
HOOK_RE = re.compile(
    r"coordinator hook seam|hook-dispatch\.py|_hook_boot\.py|grep-nudge|/hooks/scripts/|/\.claude/hooks/|(^|[/\s\"'])hook-run(\.|$|\s)"
    r"|unimatrix-agy-hook", re.I)
STATUS_RE = re.compile(r"(^|[/\s\"'])statusline(-copy)?(\.|$|[\s\"'])", re.I)
PYTEST_RE = re.compile(r"(^|/)(pytest|py\.test)([./-]|$)|^pytest", re.I)
TOOL_SHELL_RE = re.compile(r"shell-snapshots|claude-[^\s]*-cwd|\bpwd -P >\|", re.I)
SCRIPT_RE = re.compile(r"\.(pyw?|pyz|ps1|sh|js|mjs|cjs|ts|cmd|bat)$", re.I)
HOOK_EVENTS = (
    "SessionStart", "SessionEnd", "Stop", "SubagentStart", "SubagentStop", "UserPromptExpansion", "UserPromptSubmit", "PreToolUse",
    "PostToolUseFailure", "PostToolUse", "PreCompact", "CwdChanged", "ConfigChange", "Notification",
)
TOKEN_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|(\S+)')
USER_DIR_RE = re.compile(r"(?:[\\/]+users|[\\/]+home)[\\/]+([^\\/\"'\s:;<>|]+)", re.I)
SAFE_LABEL = re.compile(r"[^\w.+\- ()]")
HASH_TAIL = re.compile(r"-[0-9a-f]{12,}$", re.I)


class BadCapture(Exception):
    pass


@dataclass
class Proc:
    pid: int
    create: int
    ppid: int | None = None
    seq: int | None = None
    pseq: int | None = None
    image: str | None = None
    cmd: str | None = None
    exit: int | None = None
    started: bool = False
    base_cycles: int | None = None
    base_cpu: int | None = None
    end_cycles: int | None = None
    end_cpu: int | None = None
    parent: "Proc | None" = None
    seconds: float = 0.0
    in_row: bool = False
    owner: str = UNNAMED
    under_hook: bool = False
    session: "Proc | None" = None

    @property
    def stem(self) -> str:
        name = re.split(r"[\\/]", self.image or "")[-1].lower()
        return name[:-4] if name.endswith(".exe") else name


@dataclass
class Capture:
    meta: dict
    ticks: list
    procs: list
    missing_stops: int = 0
    stops_without_cost: int = 0
    stops: int = 0
    unknown_base: int = 0


def load(path: Path) -> Capture:
    rows = defaultdict(list)
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                row = json.loads(line)
                rows[row["t"]].append(row)
    return build(rows)


def build(rows) -> Capture:
    if not rows.get("meta"):
        raise BadCapture("the recording was cut short: it has no closing record.")
    ticks = sorted(rows.get("tick", []), key=lambda r: r["time"])
    if len(ticks) < 2:
        raise BadCapture("the recording has no per-second readings.")
    begin, end = ticks[0]["time"], ticks[-1]["time"]
    by_pid: dict[int, list[Proc]] = defaultdict(list)

    def find(pid, create):
        near = [p for p in by_pid[pid] if abs(p.create - create) <= SAME_CREATE]
        return min(near, key=lambda p: abs(p.create - create)) if near else None

    def get(pid, create):
        found = find(pid, create)
        if found is None:
            found = Proc(pid, create)
            by_pid[pid].append(found)
        return found

    for r in rows.get("proc", []):
        if r["at"] == "start":
            p = get(r["pid"], r["create"])
            p.ppid, p.image, p.cmd = r["ppid"], r["image"], r["cmd"]
            p.base_cycles, p.base_cpu = r["cycles"], r["cpu"]
    capture = Capture(rows["meta"][-1], ticks, [])
    for r in rows.get("rundown", []):
        p = find(r["pid"], r["create"])
        if p:
            p.seq, p.pseq = r["seq"], r["pseq"]
    before = {(r["pid"], r["create"]) for r in rows.get("stop", []) if (r["exit"] or r["time"]) <= begin}
    for r in rows.get("start", []):
        if r["create"] > end or (r["pid"], r["create"]) in before:
            continue
        p = get(r["pid"], r["create"])
        p.ppid, p.seq, p.pseq, p.image = r["ppid"], r["seq"], r["pseq"], r["image"]
        p.started = p.base_cpu is None
        if p.started:
            p.base_cycles = p.base_cpu = 0
    for r in rows.get("proc", []):
        if r["at"] == "end" and r["create"] <= end:
            p = get(r["pid"], r["create"])
            p.end_cycles, p.end_cpu = r["cycles"], r["cpu"]
            p.image, p.ppid = p.image or r["image"], p.ppid if p.ppid is not None else r["ppid"]
            p.cmd = p.cmd if p.cmd is not None else r["cmd"]
    for r in rows.get("stop", []):
        gone, p = r["exit"] or r["time"], find(r["pid"], r["create"])
        # trap: a process can end while a snapshot is being read; count it only where no snapshot already did.
        if gone <= begin or r["create"] > end or (gone > end and (p is None or p.end_cpu is not None)):
            continue
        if p is None and r["create"] < begin and gone < begin + SECOND:
            continue
        p = p or get(r["pid"], r["create"])
        capture.stops += 1
        capture.stops_without_cost += r["cycles"] is None
        p.exit, p.seq, p.image = gone, p.seq if p.seq is not None else r["seq"], p.image or r["image"]
        p.end_cycles, p.end_cpu = r["cycles"], None
    commands = defaultdict(list)
    for r in rows.get("cmd", []):
        if r["cmd"] is not None:
            commands[r["pid"]].append(r)
    for pid, group in by_pid.items():
        for p in group:
            if p.base_cpu is None:
                if p.create >= begin:
                    p.started, p.base_cycles, p.base_cpu = True, 0, 0
                else:
                    capture.unknown_base += 1
            if not p.cmd:
                near = [c for c in commands[pid] if c["op"] == 3 and not p.started or abs(c["time"] - p.create) <= SECOND]
                if near:
                    p.cmd = min(near, key=lambda c: abs(c["time"] - p.create))["cmd"]
            if p.exit is None and p.end_cpu is None:
                capture.missing_stops += 1
            capture.procs.append(p)
    link_parents(capture.procs, by_pid)
    return capture


def link_parents(procs, by_pid):
    by_seq = {p.seq: p for p in procs if p.seq is not None}
    for p in procs:
        parent = by_seq.get(p.pseq) if p.pseq is not None else None
        if parent is None:
            # invariant: a pid match counts only if that process was alive when the child was created.
            alive = [q for q in by_pid.get(p.ppid, []) if q is not p and q.create <= p.create + SAME_CREATE
                     and (q.exit is None or q.exit >= p.create - SAME_CREATE)
                     and (p.pseq is None or q.seq is None)]
            parent = max(alive, key=lambda q: q.create, default=None)
        p.parent = parent if parent is not p else None


def calibrate(procs) -> dict:
    """Cycles per CPU-second, from processes read both ways over the whole window."""
    pairs = [(p.end_cycles - p.base_cycles, (p.end_cpu - p.base_cpu) / SECOND, p.stem) for p in procs
             if not p.started and None not in (p.end_cycles, p.base_cycles, p.end_cpu, p.base_cpu)]
    pairs = [(c, s, stem) for c, s, stem in pairs if c > 0 and s >= 0.25]
    seconds = sum(s for _, s, _ in pairs)
    if not pairs:
        raise BadCapture("no long-running process used enough CPU to turn cycles into seconds. Record for longer.")
    rates = sorted(c / s for c, s, _ in pairs)
    hz = sum(c for c, _, _ in pairs) / seconds
    # external-constraint: Windows adds CPU time to whichever thread runs at a clock tick, so one that works between
    # ticks shows almost no time and an impossible rate. Its cycles are right.
    odd = [(c, s, stem) for c, s, stem in pairs if not hz / RATE_SPREAD <= c / s <= hz * RATE_SPREAD]
    return {"hz": hz, "processes": len(pairs), "cpu_s": seconds, "lowest_ghz": rates[0] / 1e9, "median_ghz": statistics.median(rates) / 1e9,
            "highest_ghz": rates[-1] / 1e9,
            "far_from_it": [{"image": stem, "ghz": c / s / 1e9, "cpu_s_by_clock": s, "cpu_s_by_cycles": c / hz}
                            for c, s, stem in sorted(odd, key=lambda o: -o[0])]}


def charge(procs, hz):
    for p in procs:
        if p.end_cycles is not None:
            base = p.base_cycles if p.base_cycles is not None else (p.base_cpu or 0) / SECOND * hz
            p.seconds = max(0.0, (p.end_cycles - base) / hz)
        elif p.end_cpu is not None:
            p.seconds = max(0.0, (p.end_cpu - (p.base_cpu or 0)) / SECOND)
        if p.base_cpu is None:
            p.seconds = 0.0


def tokens(cmd: str) -> list[str]:
    return [(quoted if quoted else bare).replace("\\", "/") for quoted, bare in TOKEN_RE.findall(cmd or "")]


def script_of(p: Proc) -> str:
    """The script path, '-m module' or '-c' of an interpreter or shell; '' for other programs."""
    stem = p.stem
    if not (PYTHONS.match(stem) or stem in SHELLS or stem == "node"):
        return ""
    args = tokens(p.cmd or "")[1:]
    skip = False
    for i, arg in enumerate(args):
        if skip:
            skip = False
            continue
        low = arg.lower()
        if PYTHONS.match(stem):
            if low == "-m":
                return "-m " + args[i + 1] if i + 1 < len(args) else ""
            if low in ("-x", "-w"):
                skip = True
                continue
        if low in ("-c", "-lc", "/c", "-command", "-encodedcommand", "-e", "--eval", "/k"):
            following = args[i + 1:]
            first = tokens(following[0])[:1] if following else []
            return first[0] if stem in SHELLS and first and SCRIPT_RE.search(first[0]) else "-c"
        if SCRIPT_RE.search(arg):
            return arg
        if not low.startswith(("-", "/")) and PYTHONS.match(stem):
            return arg
    return ""


def own_names() -> frozenset:
    here = Path(__file__).resolve().parent
    return frozenset(f.stem.lower() for f in here.glob("*.py") if not f.stem.startswith(("_", "process-cpu-trace")))


def is_claude(p: Proc) -> bool:
    return p.stem == "claude" or (p.stem in ("node", "bun") and "claude-code" in (p.cmd or "").lower())


def rule(p: Proc, engine_names) -> str | None:
    """The owner this process names by itself, or None to ask its parent."""
    stem, cmd = p.stem, (p.cmd or "").replace("\\", "/")
    if stem in DEFENDER_IMAGES:
        return DEFENDER
    if p.pid == 4 or stem in ("system", "registry", "memory compression", "secure system"):
        return SYSTEM
    if is_claude(p):
        return CLAUDE
    interpreter = PYTHONS.match(stem) or stem in SHELLS or stem == "node"
    script = script_of(p) if interpreter else ""
    if stem in SHELLS and TOOL_SHELL_RE.search(cmd):
        return TOOL_SHELL
    if stem == "statusline" or stem.startswith("statusline-"):
        return STATUS
    if stem.startswith("hook-run"):
        return HOOK
    if interpreter:
        inline = script in ("-c", "")
        text = cmd if inline else script
        if HOOK_RE.search(text) and not (inline and stem not in SHELLS and "hook-dispatch.py" not in cmd and "HOOK SEAM" not in cmd):
            return HOOK
        if STATUS_RE.search(text):
            return STATUS
        module = script[3:] if script.startswith("-m ") else ""
        base = script.rsplit("/", 1)[-1]
        if not inline:
            if PYTEST_RE.search(module or script):
                return PYTEST
            if DAEMON_RE.search(module or base):
                return DAEMON
            if module.startswith("coordinator_core") or SCRIPT_RE.sub("", base).lower() in engine_names:
                return ENGINE
    if stem in ("pytest", "py.test"):
        return PYTEST
    if UNREAL_IMAGES.match(stem) or "unrealbuildtool" in cmd.lower() and stem == "dotnet":
        return UNREAL
    if stem in BUILD_IMAGES:
        return BUILD
    if DAEMON_RE.search(stem):
        return DAEMON
    if stem in ("door", "door-w", "agent-klabauter", "coordinator-invoke") or stem in engine_names:
        return ENGINE
    return None


def chain(p: Proc):
    seen = set()
    while p is not None and id(p) not in seen:
        seen.add(id(p))
        yield p
        p = p.parent


def attribute(procs, trace_pid, engine_names):
    rules = {id(p): rule(p, engine_names) for p in procs}
    for p in procs:
        line = list(chain(p))
        p.session = next((q for q in line if is_claude(q)), None)
        if any(q.pid == trace_pid for q in line):
            p.owner = TRACE
            continue
        p.owner = owner_of(line, rules)
        p.under_hook = any(owner_of(line[i:], rules) == HOOK for i, q in enumerate(line) if rules[id(q)] == HOOK)


def owner_of(line, rules) -> str:
    for i, q in enumerate(line):
        found = rules[id(q)]
        if found in (HOOK, STATUS):
            # invariant: a hook script run by a test or typed in a tool shell belongs to that test or shell.
            for above in line[i + 1:]:
                if rules[id(above)] in (PYTEST, TOOL_SHELL):
                    return rules[id(above)]
                if rules[id(above)] == CLAUDE:
                    break
            return found
        if found == CLAUDE:
            if i and line[i - 1].stem in SHELLS:
                return CLAUDE_SHELL
            return CLAUDE
        if found:
            return found
    if not line[-1].image:
        return UNNAMED
    root = line[-1]
    return UNNAMED if root.stem in GENERIC or PYTHONS.match(root.stem) else OTHER


class Redactor:
    """Every label that leaves the box passes through here."""

    def __init__(self, names, known=()):
        names = {n.lower() for n in names if n} - {"public", "default", "all users"}
        # A one- or two-letter name is only recognisable as a whole word; longer ones anywhere.
        parts = [re.escape(n) if len(n) > 2 else rf"(?<![^\W_]){re.escape(n)}(?![^\W_])" for n in names]
        self.names = re.compile("|".join(parts) or r"(?!)", re.I)
        self.known = {k.lower() for k in known}

    def __call__(self, text: str) -> str:
        base = re.split(r"[\\/]", text or "")[-1]
        if not base:
            return "?"
        stem = re.sub(r"\.\w{1,4}$", "", base)
        if stem.lower() not in self.known and self.names.search(base):
            return "(redacted)"
        ext = base[len(stem):]
        return SAFE_LABEL.sub("_", HASH_TAIL.sub("-(hash)", stem) + ext)[:60]


def script_label(p: Proc, redact: Redactor) -> str:
    script, cmd = script_of(p), p.cmd or ""
    if "hook-dispatch.py" in cmd and rule(p, frozenset()) == HOOK:
        event = next((e for e in HOOK_EVENTS if re.search(rf"[\"'\s]{e}([\"'\s]|$)", cmd)), "")
        return f"hook-dispatch.py {event}".strip()
    if script.startswith("-m "):
        module = script[3:]
        return "-m " + redact(module) if re.fullmatch(r"[A-Za-z_][\w.]*", module) else "-m (redacted)"
    if script == "-c":
        return "-c"
    return redact(script) if SCRIPT_RE.search(script) else ""


def user_names(capture: Capture) -> set:
    names = {capture.meta.get("user") or ""}
    for p in capture.procs:
        for text in (p.cmd, p.image):
            names.update(USER_DIR_RE.findall(text or ""))
    return names


def percentile(values, q) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def summary(procs, window, cpus, end) -> dict:
    finished = [p.seconds for p in procs if p.started and p.exit]
    life = Counter()
    for p in procs:
        age = ((p.exit or end) - p.create) / SECOND
        life["still running at the end" if not p.exit else "under 1 s" if age < 1 else "1 to 5 s" if age <= 5 else "over 5 s"] += p.seconds
    starts, cpu = sum(p.started for p in procs), sum(p.seconds for p in procs)
    row = sum(p.seconds for p in procs if p.in_row)
    out = {
        "starts": starts, "starts_per_s": starts / window, "cpu_s": cpu, "percent_of_box": pct(cpu, window, cpus),
        "row_cpu_s": row, "row_percent_of_box": pct(row, window, cpus),
        "median_ms_per_start": statistics.median(finished) * 1000 if finished else None,
        "p95_ms_per_start": percentile(finished, 0.95) * 1000 if finished else None,
        "cpu_s_by_lifetime": {k: life.get(k, 0.0) for k in ("under 1 s", "1 to 5 s", "over 5 s", "still running at the end")},
    }
    return out


def pct(seconds, window, cpus) -> float:
    return 100.0 * seconds / (window * cpus)


def busy_of(tick) -> int:
    return tick["kernel"] + tick["user"] - tick["idle"]


def row_estimate(procs, ticks, cpus) -> dict:
    """CPU of processes that started and stopped between two readings, which is how Task Manager's row is described."""
    times = [t["time"] for t in ticks]
    per = [0.0] * (len(times) - 1)
    for p in procs:
        p.in_row = False
        if p.started and p.exit:
            i = bisect_right(times, p.create) - 1
            if 0 <= i < len(per) and p.exit <= times[i + 1]:
                per[i] += p.seconds
                p.in_row = True
    spans = [(b - a) / SECOND for a, b in zip(times, times[1:])]
    shares = [pct(s, span, cpus) for s, span in zip(per, spans)]
    left = []
    for a, b, span in zip(ticks, ticks[1:], spans):
        rest = busy_of(b) - busy_of(a) - (b["dpc"] - a["dpc"]) - (b["interrupt"] - a["interrupt"]) - b["living"]
        left.append(pct(rest / SECOND, span, cpus))
    whole = sum(spans)
    by_refresh = []
    for step in (n for n in REFRESHES if n < len(times)):
        edges = times[::step] if (len(times) - 1) % step == 0 else times[::step][:-1] + [times[-1]]
        born, ended = [0.0] * (len(edges) - 1), [0.0] * (len(edges) - 1)
        for p in procs:
            i = bisect_right(edges, p.exit) - 1 if p.exit else -1
            if not 0 <= i < len(born):
                continue
            seen_from = max(p.create, edges[0])
            share = 1.0 if seen_from >= edges[i] else (p.exit - edges[i]) / max(1, p.exit - seen_from)
            ended[i] += p.seconds * share
            if p.started and p.create >= edges[i]:
                born[i] += p.seconds
        widths = [(b - a) / SECOND for a, b in zip(edges, edges[1:])]
        by_refresh.append({
            "seconds_between_readings": step,
            "started_and_gone_percent": pct(sum(born), whole, cpus),
            "started_and_gone_highest": max(pct(v, w, cpus) for v, w in zip(born, widths)),
            "anything_that_ended_percent": pct(sum(ended), whole, cpus),
            "anything_that_ended_highest": max(pct(v, w, cpus) for v, w in zip(ended, widths))})
    return {
        "average_percent": pct(sum(per), whole, cpus), "median_percent": statistics.median(shares), "highest_percent": max(shares),
        "per_second_percent": shares,
        "busy_minus_living_average_percent": sum(l * s for l, s in zip(left, spans)) / whole,
        "busy_minus_living_highest_percent": max(left), "busy_minus_living_per_second_percent": left, "by_refresh": by_refresh,
    }


def tool_calls(home: Path, begin: int, end: int) -> dict:
    """Counts tool_use blocks by tool name in session transcripts. Never keeps content."""
    lo, hi = ((t - EPOCH_1970) / SECOND for t in (begin, end))
    counts, sessions, seen = Counter(), set(), set()
    if not home.is_dir():
        return {"transcripts_found": False, "calls": 0, "sessions_with_a_call": 0, "by_tool": {}}
    for path in home.rglob("*.jsonl"):
        try:
            if path.stat().st_mtime < lo:
                continue
            with open(path, "rb") as fh:
                for line in fh:
                    if b'"tool_use"' not in line or b'"assistant"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                        when = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
                        blocks = row["message"]["content"]
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
                    if row.get("type") != "assistant" or not lo <= when <= hi or not isinstance(blocks, list):
                        continue
                    for block in blocks:
                        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") not in seen:
                            seen.add(block.get("id"))
                            name = str(block.get("name"))
                            counts[name if re.fullmatch(r"[\w.:-]{1,100}", name) else "(other)"] += 1
                            sessions.add(row.get("sessionId"))
        except OSError:
            continue
    return {"transcripts_found": True, "calls": sum(counts.values()), "sessions_with_a_call": len(sessions),
            "by_tool": dict(counts.most_common())}


def judge(capture, cost) -> dict:
    reasons, notes = [], []
    lost = {n: s["events_lost"] + s["buffers_lost"] for n, s in capture.meta["sessions"].items()}
    if any(lost.values()):
        reasons.append(f"Windows dropped {sum(lost.values())} trace records, so some processes are missing. Run it again.")
    if capture.stops_without_cost:
        reasons.append(f"{capture.stops_without_cost} of {capture.stops} ended processes came without a CPU cost.")
    starts = sum(p.started for p in capture.procs)
    if capture.missing_stops > max(1, starts * 0.01):
        reasons.append(f"{capture.missing_stops} processes vanished without a stop record, so their CPU is unknown.")
    elif capture.missing_stops:
        notes.append(f"{capture.missing_stops} process(es) vanished without a stop record.")
    if cost["gap_percent"] > RECONCILE_LIMIT:
        word = "less" if cost["accounted_cpu_s"] < cost["busy_cpu_s"] else "more"
        reasons.append(
            f"The processes add up to {cost['gap_percent']:.1f}% {word} than the CPU time Windows says was used (limit {RECONCILE_LIMIT:.0f}%). "
            "Part of the picture is missing or counted wrong.")
    if cost["unnamed_percent"] >= UNNAMED_LIMIT:
        reasons.append(
            f"{cost['unnamed_percent']:.1f}% of the box went to processes whose starter could not be named (limit {UNNAMED_LIMIT:.0f}%). "
            "That is as large as the 1% target itself.")
    row_reasons = reasons[:-1] if cost["unnamed_percent"] >= UNNAMED_LIMIT else list(reasons)
    if cost["unnamed_row_percent"] >= UNNAMED_ROW_LIMIT:
        row_reasons.append(f"{cost['unnamed_row_percent']:.2f} points of the short-lived figure have no named starter (limit {UNNAMED_ROW_LIMIT}).")
    if capture.meta.get("commands") != "kernel logger":
        notes.append("Command lines were read by polling, so the shortest processes may lack one.")
    if capture.unknown_base:
        notes.append(f"{capture.unknown_base} process(es) already running had no first reading and are charged nothing.")
    return {"accepted": not reasons, "reasons": reasons, "notes": notes, "records_lost": lost,
            "short_lived": {"accepted": not row_reasons, "reasons": row_reasons}}


def report(capture: Capture, home: Path, task_manager: float | None = None, engine_names=None) -> dict:
    engine_names = own_names() if engine_names is None else engine_names
    ticks, procs = capture.ticks, capture.procs
    begin, end, cpus = ticks[0]["time"], ticks[-1]["time"], ticks[0]["cpus"]
    window = (end - begin) / SECOND
    calibration = calibrate(procs)
    charge(procs, calibration["hz"])
    attribute(procs, capture.meta["trace_pid"], engine_names)
    row = row_estimate(procs, ticks, cpus)
    known = SHELLS | BUILD_IMAGES | GENERIC | DEFENDER_IMAGES | engine_names | {"claude", "python", "python3", "hook-dispatch", "system", "registry"}
    redact = Redactor(user_names(capture), known)
    for odd in calibration["far_from_it"]:
        odd["image"] = redact(odd["image"])

    owners, rows, sessions = defaultdict(list), defaultdict(list), defaultdict(list)
    for p in procs:
        owners[p.owner].append(p)
        rows[(p.owner, redact(p.image or ""), script_label(p, redact), redact(p.parent.image or "") if p.parent else "(gone)")].append(p)
        if p.session:
            sessions[id(p.session)].append(p)
    busy = (busy_of(ticks[-1]) - busy_of(ticks[0])) / SECOND
    interrupts = sum(ticks[-1][k] - ticks[0][k] for k in ("dpc", "interrupt")) / SECOND
    used = sum(p.seconds for p in procs)
    accounted = used + interrupts
    cost = {
        "busy_cpu_s": busy, "busy_percent": pct(busy, window, cpus), "processes_cpu_s": used, "interrupts_cpu_s": interrupts,
        "accounted_cpu_s": accounted, "gap_percent": 100 * abs(busy - accounted) / busy if busy > 0 else 100.0,
        "unnamed_percent": pct(sum(p.seconds for p in owners[UNNAMED]), window, cpus),
        "unnamed_row_percent": pct(sum(p.seconds for p in owners[UNNAMED] if p.in_row), window, cpus),
    }
    hooks = [p for p in procs if p.under_hook]
    hook_row = pct(sum(p.seconds for p in hooks if p.in_row), window, cpus)
    order = lambda item: -sum(p.seconds for p in item[1])
    summarise = lambda group: summary(group, window, cpus, end)
    calls = tool_calls(home, begin, end)
    calls["by_tool"] = {("(redacted)" if redact.names.search(k) and "claude" not in k.lower() else k): n for k, n in calls["by_tool"].items()}
    result = {
        "format": 1, "verdict": judge(capture, cost),
        "window": {"start_utc": datetime.fromtimestamp((begin - EPOCH_1970) / SECOND, timezone.utc).isoformat(timespec="seconds"),
                   "seconds": window, "cpus": cpus, "windows": capture.meta.get("windows"), "commands_from": capture.meta.get("commands")},
        "transient_row": dict(row, task_manager_percent=task_manager, hooks_and_below_percent=hook_row,
                              without_hooks_percent=row["average_percent"] - hook_row),
        "cost": cost, "calibration": calibration,
        "hooks_and_below": summarise(hooks),
        "separate_lines": {
            name: pct(sum(p.seconds for p in group), window, cpus) for name, group in (
                ("Defender (MsMpEng)", owners[DEFENDER]), ("System", owners[SYSTEM]),
                ("daemons already running", [p for p in owners[DAEMON] if not p.started]))},
        "tool_calls": calls,
        "claude_sessions": [dict(session=n, **summarise(group)) for n, (_, group) in enumerate(sorted(sessions.items(), key=order), 1)],
        "owners": [dict(owner=o, **summarise(group)) for o, group in sorted(owners.items(), key=order) if group],
        "rows": [dict(owner=k[0], image=k[1], script=k[2], parent_image=k[3], **summarise(group)) for k, group in sorted(rows.items(), key=order)],
    }
    return rounded(result)


def rounded(value):
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, dict):
        return {k: rounded(v) for k, v in value.items()}
    return [rounded(v) for v in value] if isinstance(value, list) else value


def table(result: dict, limit: int = 40) -> str:
    v, w, row, cost = result["verdict"], result["window"], result["transient_row"], result["cost"]
    out = []
    if v["accepted"]:
        out.append("ACCEPTED: the numbers below passed every check.")
    else:
        row_ok = v["short_lived"]["accepted"]
        out.append("REJECTED for the whole box; the short-lived figure and its owners passed. Why:" if row_ok
                   else "REJECTED: do not decide anything from the numbers below. Why:")
        out += [f"  - {r}" for r in v["reasons"]]
    out += [f"  note: {n}" for n in v["notes"]]
    out += [
        "", f"{w['seconds']:.0f} s from {w['start_utc']}, {w['cpus']} logical CPUs, box {cost['busy_percent']:.1f}% busy.",
        f"Short-lived processes (started and gone between two one-second readings): {row['average_percent']:.2f}% of the box on average,"
        f" {row['highest_percent']:.2f}% at the highest.",
        f"  Without hooks and what they start: {row['without_hooks_percent']:.2f}%."
        f" Cross-check, busy time minus living processes: {row['busy_minus_living_average_percent']:.2f}%.",
        "  If the reader refreshed less often, started-and-gone / anything-that-ended would read: "
        + "; ".join(f"{b['seconds_between_readings']} s {b['started_and_gone_percent']:.1f}/{b['anything_that_ended_percent']:.1f}%"
                    f" (highest {b['started_and_gone_highest']:.0f}/{b['anything_that_ended_highest']:.0f})" for b in row["by_refresh"]) + ".",
        f"  Total check: processes {cost['processes_cpu_s']:.1f} + interrupts {cost['interrupts_cpu_s']:.1f} CPU-s"
        f" against {cost['busy_cpu_s']:.1f} busy, {cost['gap_percent']:.1f}% apart.",
    ]
    if row["task_manager_percent"] is not None:
        out.append(f"  Task Manager showed {row['task_manager_percent']:.1f}%.")
    calls = result["tool_calls"]
    if calls["transcripts_found"]:
        out.append(f"Tool calls in that time: {calls['calls']} in {calls['sessions_with_a_call']} session(s): "
                   + (", ".join(f"{k} {n}" for k, n in list(calls["by_tool"].items())[:8]) or "none"))
    else:
        out.append("Tool calls: no Claude session transcripts found for this user.")
    out.append("Outside the short-lived row: " + ", ".join(f"{k} {n:.2f}%" for k, n in result["separate_lines"].items()))
    head = f"{'starts':>7} {'per s':>6} {'CPU s':>8} {'% box':>6} {'row %':>6} {'med ms':>7} {'p95 ms':>7} {'<1s':>7} {'1-5s':>7} {'>5s':>7} {'alive':>7}  "

    def line(r, label):
        ms = ["-" if r[k] is None else f"{r[k]:.0f}" for k in ("median_ms_per_start", "p95_ms_per_start")]
        life = " ".join(f"{s:7.1f}" for s in r["cpu_s_by_lifetime"].values())
        return (f"{r['starts']:7d} {r['starts_per_s']:6.2f} {r['cpu_s']:8.2f} {r['percent_of_box']:6.2f} {r['row_percent_of_box']:6.2f}"
                f" {ms[0]:>7} {ms[1]:>7} {life}  {label}")

    out += ["", "BY OWNER", head + "owner"] + [line(r, r["owner"]) for r in result["owners"]]
    out += ["", f"BY OWNER, IMAGE AND PARENT (top {limit}, all are in the JSON)", head + "owner | image script | started by"]
    out += [line(r, f"{r['owner']} | {(r['image'] + ' ' + r['script']).strip()} | {r['parent_image']}") for r in result["rows"][:limit]]
    out += ["", "'row %' is the share inside the short-lived figure. '<1s' to '>5s' split CPU seconds by how long the process lived;"
                " 'alive' was still running at the end."]
    if not v["accepted"]:
        out += ["", "REJECTED" + (" for the whole box" if v["short_lived"]["accepted"] else "") + ". See the reasons at the top."]
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--task-manager-percent", type=float)
    parser.add_argument("--transcripts", type=Path, help="default: <CLAUDE_CONFIG_DIR or ~/.claude>/projects")
    args = parser.parse_args(argv)
    home = args.transcripts or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    try:
        result = report(load(args.capture), home, args.task_manager_percent)
    except (BadCapture, OSError, ValueError) as error:
        print(f"process-cpu-trace-report: no report: {error}", file=sys.stderr)
        return 2
    text = table(result)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "process-cpu-trace.json").write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    (args.out / "process-cpu-trace.txt").write_text(text, encoding="utf-8")
    print(text)
    return 0 if result["verdict"]["accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())
