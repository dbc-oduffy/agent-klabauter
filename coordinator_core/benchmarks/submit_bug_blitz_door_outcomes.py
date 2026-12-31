"""Bug-blitz submit falsifier: what the POSIX door answers when the engine stalls after delivery, and where the
op's own process time goes.

Two measurements, neither applying a fix:

- Door outcomes (`measure_outcomes`, `--starve-outcomes`): the door built from source is driven in hook mode with a
  `hooks.submit_bug_blitz` Workflow payload against a stub engine on a private runtime base, one submit per leg,
  and each reply is classified `minted`, `spooled`, `refused_named_cause` or `silent_allow` (`classify_outcome`).
  Legs: `control` (an engine that answers with a run envelope; must be `minted`), `probe_cut` (the engine's
  listener process is dead, so the door's 500ms probe is its whole read), `live_wedged` (a live engine that
  accepts and never answers, so the door waits its full live bound), `engine_32004` (a live engine answering -32004
  warm dispatch indeterminate), `peer_death` (the engine takes the frame and closes). `probe_cut` needs the
  kernel to report the dead listener's pid for the socket: on Linux it ends at the 500ms probe; on Darwin the
  door reads the forked listener's live pid and waits the live bound, so that leg then matches `live_wedged`. Each row carries the
  `door-fail-open.log` line the door wrote, whose `leg=`, `kind=` and `elapsed_ms=` name the path taken. The stub
  engine runs no op, so `minted` is only what the control answers; the starved legs show what the door says when
  the real op may be running on.
- Op legs (`measure_legs`): `submit_bug_blitz.evaluate` runs for real (resolve, parse, mint, settle, emit) in a
  fixture git repo, each leg timed in process time (this process plus its reaped children, never wall) with its
  spawn count; the remainder is `other`. A second identical submit then reports how many new run directories and
  backlog rows it minted.

The figures are recorded, not enforced (`--enforce-bar` exits 2 on a `silent_allow` or a total over `BAR_MS`).
The fixture profile is the dispatch-emit test profile, not the plugin's `bug` profile. The door driver is POSIX
only; the legs measurement runs anywhere.

Run: `python coordinator_core/benchmarks/submit_bug_blitz_door_outcomes.py [--starve-outcomes] [--runs N]
[--targets N] [--enforce-bar]`. Without `--starve-outcomes` only the op legs run. Fixture repos live in the
throwaway folder and are removed on exit; the socket runtime base stays a short temp dir.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

if __package__ in (None, ""):
    _flag = sys.argv.index("--source-root") if "--source-root" in sys.argv else -1
    _root = Path(sys.argv[_flag + 1]) if 0 <= _flag < len(sys.argv) - 1 else Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(_root.resolve()))

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
from coordinator_core.git.run import run_git
from coordinator_core.win_portability import no_console_creationflags

#: Door process-time bar for the whole op, ms.
BAR_MS = 500.0
OP = "hooks.submit_bug_blitz"
DOOR_NAME = "coordinator-invoke"
OUTCOMES = ("minted", "spooled", "refused_named_cause", "silent_allow")
CONTROL_LEG = "control"
STARVE_LEGS = ("probe_cut", "live_wedged", "engine_32004", "peer_death")
#: The op's legs, in the order `evaluate` runs them; `other` is the remainder of the total.
OP_LEGS = ("resolve", "parse", "mint", "settle", "emit")
DEFAULT_RUNS = 3
DEFAULT_TARGETS = 24
#: Longer than the door's live read bound (8000ms) so its own deadline, not the stub, ends a wedged read.
_WEDGE_HOLD_S = 12.0
_DOOR_BACKSTOP_S = 60.0
_STUB_REPLY_ERROR = (
    '{"jsonrpc":"2.0","id":1,"error":{"code":-32004,"message":"warm dispatch indeterminate: '
    'the op ran past its budget","data":{"reconcile_command":"coordinator-invoke warm.request_status"}}}\n'
)
_RUN_MINTED = re.compile(r"Submitted to the engine as runs? \S")
_SPOOLED = re.compile(r"SPOOLED as \S|the ask was spooled;")
_NOT_EVALUATED = re.compile(r"guard not evaluated|guard did not run", re.IGNORECASE)
_CAUSE = re.compile(r"no answer in time|gave no answer|did not answer|timed out|indeterminate", re.IGNORECASE)
_REMEDY = re.compile(r"re-?submit|instead:|reconcile", re.IGNORECASE)
_RUN_DIR = re.compile(r"^\d{8}T\d{6}Z")
_LOG_FIELD = re.compile(r"(\w+)=(\S+)")


def _text_of(node: object) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        return "\n".join(_text_of(v) for v in node.values())
    if isinstance(node, list):
        return "\n".join(_text_of(v) for v in node)
    return ""


def classify_outcome(stdout: str) -> str:
    """The door's stdout for one submit as `minted`, `spooled`, `refused_named_cause` or `silent_allow`.

    `minted`: the reply names the run it started. `spooled`: it names the spooled payload. A reply saying the guard
    was not evaluated is `silent_allow` whatever else it names, as are empty stdout, an unparseable non-text reply
    and an allow naming no run. `refused_named_cause`: a reply naming a cause and a re-submit or reconcile remedy,
    or a deny naming a remedy."""
    text = stdout.strip()
    if not text:
        return "silent_allow"
    try:
        doc = json.loads(text)
    except ValueError:
        doc = text
    blob = _text_of(doc)
    if _SPOOLED.search(blob):
        return "spooled"
    if _RUN_MINTED.search(blob):
        return "minted"
    if _NOT_EVALUATED.search(blob):
        return "silent_allow"
    hso = doc.get("hookSpecificOutput") if isinstance(doc, dict) else None
    decision = hso.get("permissionDecision") if isinstance(hso, dict) else None
    if _REMEDY.search(blob) and (decision == "deny" or _CAUSE.search(blob)):
        return "refused_named_cause"
    return "silent_allow"


def _unique_engine_root(parent: Path) -> Path:
    """A directory shaped enough like a published engine for the door: a unique `_engine_stamp` and a cold CLI that
    exits 1 without output."""
    root = parent / "stub-engine"
    (root / "coordinator_core").mkdir(parents=True)
    identity = f"bug-blitz-outcomes-{os.getpid()}-{time.time_ns()}\n"
    for name in ("_engine_stamp", "_engine_source_head"):
        (root / "coordinator_core" / name).write_text(identity, encoding="utf-8", newline="\n")
    bin_dir = root / "coordinator" / "bin"
    bin_dir.mkdir(parents=True)
    cold = "import sys\nsys.stdin.read()\nsys.exit(1)\n"
    for name in (f"{DOOR_NAME}.py", "coordinator-invoke.py"):
        (bin_dir / name).write_text(cold, encoding="utf-8", newline="\n")
    return root.resolve()


def _short_runtime_base() -> Path:
    """A runtime base short enough for `sockaddr_un.sun_path` (`/tmp` before the long macOS `$TMPDIR`)."""
    import tempfile

    roots = [r for r in ("/tmp", tempfile.gettempdir()) if os.path.isdir(r)]
    roots.sort(key=lambda r: len(os.fsencode(os.path.realpath(r))))
    return Path(os.path.realpath(tempfile.mkdtemp(prefix="bb-", dir=roots[0])))


def _socket_path(runtime_base: Path, engine_root: Path) -> Path:
    from coordinator_core.warm import breadcrumb, election, skew

    prior = os.environ.get(breadcrumb.RUNTIME_BASE_ENV)
    os.environ[breadcrumb.RUNTIME_BASE_ENV] = str(runtime_base)
    try:
        return election.socket_path(skew.compute_client_token(engine_root), engine_clone=engine_root)
    finally:
        if prior is None:
            os.environ.pop(breadcrumb.RUNTIME_BASE_ENV, None)
        else:
            os.environ[breadcrumb.RUNTIME_BASE_ENV] = prior


def _package_dir() -> Path:
    """The `coordinator_core` package this run imported: the tree under `--source-root`, else this file's tree."""
    import coordinator_core

    return Path(coordinator_core.__file__).resolve().parent


def build_door(out_dir: Path) -> Path:
    """Compile the POSIX door from `door_posix.c` and `door_core.c` into `out_dir`; raises when no C compiler."""
    cc = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
    if cc is None:
        raise RuntimeError("no C compiler on PATH; the door cannot be built")
    door_dir = _package_dir() / "warm" / "door"
    out = out_dir / DOOR_NAME
    subprocess.run(
        [cc, "-O2", "-std=c11", '-DPYTHON_BIN="python3"', "-o", str(out),
         str(door_dir / "door_posix.c"), str(door_dir / "door_core.c")],
        check=True, capture_output=True, **no_console_creationflags())
    return out


class _StubServer:
    """A listening Unix socket in this process: one connection, then `mode` -- `wedge` (hold it, never answer),
    `reply` (read the frame, answer `reply`), `close` (read the frame, close without answering)."""

    def __init__(self, sock_path: Path, mode: str, reply: bytes = b"") -> None:
        self._path = sock_path
        self._mode = mode
        self._reply = reply
        self._release = threading.Event()
        self._sock = socket_for(sock_path)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        conn = None
        try:
            conn, _ = self._sock.accept()
            if self._mode == "wedge":
                self._release.wait(_WEDGE_HOLD_S)
                return
            seen = b""
            while b"\n" not in seen:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                seen += chunk
            if self._mode == "reply":
                conn.sendall(self._reply)
        except OSError:
            pass
        finally:
            if conn is not None:
                with contextlib.suppress(OSError):
                    conn.close()

    def close(self) -> None:
        self._release.set()
        self._thread.join(timeout=10)
        with contextlib.suppress(OSError):
            self._sock.close()
        self._path.unlink(missing_ok=True)


def socket_for(sock_path: Path) -> "socket.socket":
    """A bound, listening Unix stream socket at `sock_path` (its directory 0700, its parent 0755 as the door demands)."""
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_path.parent, 0o700)
    os.chmod(sock_path.parent.parent, 0o755)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(sock_path))
    sock.listen(1)
    return sock


#: A listener whose creating process exits after forking: the accepted connection stays served by the child, but the
#: pid the door reads from the socket is dead, so its liveness probe fails.
_ORPHAN_SRC = (
    "import os,socket,sys\n"
    "path=sys.argv[1]\n"
    "s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)\n"
    "s.bind(path); s.listen(1)\n"
    "if os.fork(): os._exit(0)\n"
    "c,_=s.accept()\n"
    "while c.recv(65536): pass\n"
)


@contextlib.contextmanager
def _orphan_listener(sock_path: Path) -> Iterator[None]:
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_path.parent, 0o700)
    os.chmod(sock_path.parent.parent, 0o755)
    proc = subprocess.Popen([sys.executable, "-I", "-c", _ORPHAN_SRC, str(sock_path)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True, **no_console_creationflags())
    proc.wait(timeout=30)
    try:
        yield
    finally:
        sock_path.unlink(missing_ok=True)


def _payload(repo: Path, tool_use_id: str) -> bytes:
    body = {
        "hook_event_name": "PreToolUse",
        "session_id": "bug-blitz-outcomes",
        "tool_use_id": tool_use_id,
        "cwd": str(repo),
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:bug-blitz", "args": {"targets": "red-set"}},
    }
    return json.dumps(body).encode("utf-8")


def _control_reply() -> bytes:
    envelope = {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "allow",
        "permissionDecisionReason": "Bug blitz submission: emitted script this call.",
        "additionalContext": "Submitted to the engine as run 20261201T000000Z. It runs in the background.",
        "updatedInput": {"scriptPath": "state/scratch/bug-blitz/20261201T000000Z/script.js", "args": {}}}}
    return (json.dumps({"jsonrpc": "2.0", "id": 1,
                        "result": {"stdout": json.dumps(envelope), "stderr": "", "exit_code": 0}}) + "\n").encode("utf-8")


def _log_fields(line: str) -> dict:
    return {k: v for k, v in _LOG_FIELD.findall(line) if k in ("kind", "leg", "leg_ms", "elapsed_ms", "deadline_ms")}


def _door_call(door: Path, env: dict, repo: Path, payload: bytes) -> dict:
    started = time.monotonic()
    proc = subprocess.run([str(door), OP], input=payload, capture_output=True, env=env, cwd=str(repo),
                          timeout=_DOOR_BACKSTOP_S, **no_console_creationflags())
    return {"door_total_ms": (time.monotonic() - started) * 1000.0, "stdout": proc.stdout.decode("utf-8", "replace"),
            "returncode": proc.returncode}


def measure_outcomes(legs: tuple = STARVE_LEGS, door: Optional[Path] = None) -> dict:
    """One `hooks.submit_bug_blitz` hook-mode submit through the POSIX door per leg (plus an answering `control` first).

    Returns `{rows: [{leg, outcome, door_total_ms, returncode, fail_open_log, log, reply}], counts, silent_allow,
    silent_legs, control_minted}`; `counts` is per outcome over the starved legs, `silent_allow` its
    silent count and `log` the `kind`/`leg`/`elapsed_ms` fields of the door's fail-open line. Raises
    `RuntimeError` off POSIX or with no C compiler."""
    if os.name == "nt":
        raise RuntimeError("the door outcome driver is the POSIX door; run it on macOS or Linux")
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise

    scratch = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="bb-door-outcomes-")
    base = _short_runtime_base()
    rows: list[dict] = []
    try:
        door = door or build_door(scratch)
        repo = scratch / "repo"
        (repo / ".git").mkdir(parents=True)
        root = _unique_engine_root(scratch)
        sock = _socket_path(base, root)
        home = scratch / "settings-home"
        (home / "state").mkdir(parents=True)
        log = home / "state" / "door-fail-open.log"
        with fixture_settings_home(scratch):
            env = {**os.environ, "COORDINATOR_DOOR_ENGINE_ROOT": str(root), "COORDINATOR_WARM_RUNTIME_BASE": str(base),
                   "COORDINATOR_DOOR_STDIN_MODE": "hook", "COORDINATOR_SETTINGS_HOME": str(home)}
            for n, leg in enumerate((CONTROL_LEG, *legs)):
                before = log.stat().st_size if log.exists() else 0
                server = None
                orphan: contextlib.AbstractContextManager = contextlib.nullcontext()
                if leg == CONTROL_LEG:
                    server = _StubServer(sock, "reply", _control_reply())
                elif leg == "live_wedged":
                    server = _StubServer(sock, "wedge")
                elif leg == "engine_32004":
                    server = _StubServer(sock, "reply", _STUB_REPLY_ERROR.encode("utf-8"))
                elif leg == "peer_death":
                    server = _StubServer(sock, "close")
                elif leg == "probe_cut":
                    orphan = _orphan_listener(sock)
                else:
                    raise ValueError(f"unknown starvation leg {leg!r}; one of {STARVE_LEGS}")
                try:
                    with orphan:
                        call = _door_call(door, env, repo, _payload(repo, f"outcomes-{leg}-{n}"))
                finally:
                    if server is not None:
                        server.close()
                line = ""
                if log.exists():
                    with open(log, "rb") as fh:
                        fh.seek(before)
                        added = fh.read().decode("utf-8", "replace").splitlines()
                    line = added[-1] if added else ""
                rows.append({"leg": leg, "outcome": classify_outcome(call["stdout"]),
                             "door_total_ms": round(call["door_total_ms"], 1), "returncode": call["returncode"],
                             "log": _log_fields(line), "fail_open_log": line[:400], "reply": call["stdout"][:600]})
    finally:
        shutil.rmtree(base, ignore_errors=True)
        rmtree_or_raise(scratch, label="bb-door")
    starved = [r for r in rows if r["leg"] != CONTROL_LEG]
    counts = {o: sum(r["outcome"] == o for r in starved) for o in OUTCOMES}
    return {
        "rows": rows, "counts": counts, "silent_allow": counts["silent_allow"],
        "silent_legs": sorted({r["leg"] for r in starved if r["outcome"] == "silent_allow"}),
        "control_minted": all(r["outcome"] == "minted" for r in rows if r["leg"] == CONTROL_LEG),
    }


def _cpu_ms() -> float:
    """Process time of this process plus its reaped children, ms (children read zero on Windows)."""
    own = time.process_time_ns() / 1e6
    try:
        import resource

        kids = resource.getrusage(resource.RUSAGE_CHILDREN)
        return own + (kids.ru_utime + kids.ru_stime) * 1000.0
    except ImportError:
        return own


def _git(root: Path, *args: str) -> str:
    done = run_git(list(args), cwd=str(root))
    if done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, ["git", *args], done.stderr)
    return done.stdout


def _build_repo(scratch: Path, targets: int, runs: int) -> tuple[Path, Path]:
    """A git repo on a work branch holding the bug backlog dir, plus the queue-profile dir and one failing-tests file
    per run (`red-<n>.txt`, `targets` distinct test files each) and a warm-up file."""
    repo = scratch / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "work/bench/2026-12-01")
    _git(repo, "config", "user.email", "bench@example.invalid")
    _git(repo, "config", "user.name", "bench")
    (repo / "state" / "bug-backlog").mkdir(parents=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8", newline="\n")
    (repo / "warm.txt").write_text("warm/test_w.py::test_w\n", encoding="utf-8", newline="\n")
    for n in range(runs + 1):
        (repo / f"pkg{n}").mkdir()
        for i in range(targets):
            (repo / f"pkg{n}" / f"test_mod{i}.py").write_text("def test_one():\n    assert False\n", encoding="utf-8", newline="\n")
        (repo / f"red-{n}.txt").write_text(
            "".join(f"pkg{n}/test_mod{i}.py::test_one\n" for i in range(targets)), encoding="utf-8", newline="\n")
    (repo / "warm").mkdir()
    (repo / "warm" / "test_w.py").write_text("def test_w():\n    assert False\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    profiles = scratch / "queue-profiles"
    profiles.mkdir()
    fixture = _package_dir() / "ops" / "dispatch_emit" / "tests" / "fixtures" / "queue-profiles" / "fixture.yaml"
    (profiles / "bug.yaml").write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    return repo, profiles


def _submit(mod, repo: Path, targets: str, run_id: str, session: str = "bench-session") -> dict:
    payload = {"tool_name": "Workflow", "tool_input": {"name": "coordinator:bug-blitz", "args": {"targets": targets}},
               "session_id": session, "cwd": str(repo)}
    return mod.evaluate(payload, run_id=run_id)


def _new_work(repo: Path) -> tuple[int, int]:
    rows = len(list((repo / "state" / "bug-backlog").glob("*.yaml")))
    dirs = len([p for p in (repo / "state" / "scratch" / "bug-blitz").glob("*") if _RUN_DIR.match(p.name)]) \
        if (repo / "state" / "scratch" / "bug-blitz").is_dir() else 0
    return rows, dirs


@contextlib.contextmanager
def _timed_legs(mod, legs: dict) -> Iterator[None]:
    """Wrap the op's leg functions so each call adds its process-time ms and spawn count to `legs[name]`."""
    from unittest import mock

    spawns = {"n": 0}
    real_init = subprocess.Popen.__init__

    def counting_init(self: subprocess.Popen, *a: object, **k: object) -> None:
        spawns["n"] += 1
        real_init(self, *a, **k)

    def wrap(name: str, fn: Callable) -> Callable:
        def timed(*a: object, **k: object) -> object:
            cpu0, n0 = _cpu_ms(), spawns["n"]
            try:
                return fn(*a, **k)
            finally:
                slot = legs.setdefault(name, {"ms": 0.0, "spawns": 0})
                slot["ms"] += _cpu_ms() - cpu0
                slot["spawns"] += spawns["n"] - n0
        return timed

    names = {"resolve": "_default_resolve", "parse": "_default_parse", "mint": "_default_mint",
             "settle": "_settle_minted", "emit": "_default_emit"}
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(subprocess.Popen, "__init__", counting_init))
        for leg, attr in names.items():
            stack.enter_context(mock.patch.object(mod, attr, wrap(leg, getattr(mod, attr))))
        legs["_spawns"] = spawns
        yield


def measure_legs(runs: int = DEFAULT_RUNS, targets: int = DEFAULT_TARGETS) -> dict:
    """Run the real `hooks.submit_bug_blitz` op `runs` times on a fixture red set of `targets` test files and report
    its process-time legs.

    One unrecorded submit first pays the imports a warm engine already holds. Each recorded run submits its own red
    set. Returns `{runs, targets, legs: {leg: {median_ms, max_ms, spawns}}, total_ms: {median, max}, total_spawns,
    other_ms, under_bar, bar_ms, largest_leg, resubmit: {new_rows, new_run_dirs, same_script}}`; `legs` covers
    `OP_LEGS` plus `other` (the total less the named legs: token, decisions, accounting)."""
    from coordinator_core.hooks import submit_bug_blitz as mod
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise

    scratch = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="bb-door-legs-")
    saved = {k: os.environ.get(k) for k in ("COORDINATOR_AGENT_TYPE_HOST", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID")}
    samples: list[dict] = []
    resubmit: dict = {}
    try:
        repo, profiles = _build_repo(scratch, targets, runs)
        os.environ["COORDINATOR_AGENT_TYPE_HOST"] = "coordinator"
        os.environ.pop("CLAUDE_PLUGIN_ROOT", None)
        os.environ.pop("DELIVERABLE_ID", None)
        from unittest import mock

        with fixture_settings_home(scratch), mock.patch.object(mod, "_profile_dir", lambda: str(profiles)):
            _submit(mod, repo, "warm.txt", "20261201T000000Z")
            for n in range(runs):
                legs: dict = {}
                with _timed_legs(mod, legs):
                    cpu0, spawn0 = _cpu_ms(), legs["_spawns"]["n"]
                    env = _submit(mod, repo, f"red-{n}.txt", f"20261201T00{n + 1:02d}00Z")
                    total = _cpu_ms() - cpu0
                    total_spawns = legs["_spawns"]["n"] - spawn0
                decision = env.get("hookSpecificOutput", {}).get("permissionDecision")
                if decision != "allow":
                    raise RuntimeError(f"the fixture submit did not emit a run: {json.dumps(env)[:400]}")
                named = {leg: legs.get(leg, {"ms": 0.0, "spawns": 0}) for leg in OP_LEGS}
                named["other"] = {"ms": max(0.0, total - sum(v["ms"] for v in named.values())),
                                  "spawns": max(0, total_spawns - sum(v["spawns"] for v in named.values()))}
                samples.append({"legs": named, "total": total, "spawns": total_spawns})
            before = _new_work(repo)
            first = _submit(mod, repo, "red-0.txt", "20261201T010000Z", session="bench-resubmit")
            mid = _new_work(repo)
            second = _submit(mod, repo, "red-0.txt", "20261201T010100Z", session="bench-resubmit")
            after = _new_work(repo)
            script = lambda e: e.get("hookSpecificOutput", {}).get("updatedInput", {}).get("scriptPath")  # noqa: E731
            resubmit = {"first_new_rows": mid[0] - before[0], "first_new_run_dirs": mid[1] - before[1],
                        "new_rows": after[0] - mid[0], "new_run_dirs": after[1] - mid[1],
                        "same_script": bool(script(first)) and script(first) == script(second)}
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        rmtree_or_raise(scratch, label="bb-door")
    legs_report = {
        leg: {"median_ms": round(statistics.median(s["legs"][leg]["ms"] for s in samples), 1),
              "max_ms": round(max(s["legs"][leg]["ms"] for s in samples), 1),
              "spawns": max(s["legs"][leg]["spawns"] for s in samples)}
        for leg in (*OP_LEGS, "other")}
    totals = [s["total"] for s in samples]
    return {
        "runs": runs, "targets": targets, "legs": legs_report,
        "total_ms": {"median": round(statistics.median(totals), 1), "max": round(max(totals), 1)},
        "total_spawns": max(s["spawns"] for s in samples),
        "bar_ms": BAR_MS, "under_bar": max(totals) < BAR_MS,
        "largest_leg": max(legs_report, key=lambda k: legs_report[k]["median_ms"]),
        "resubmit": resubmit,
    }


def main() -> int:
    declare_benchmark_origin()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--runs", type=int, default=DEFAULT_RUNS, help="recorded op-leg runs")
    ap.add_argument("--targets", type=int, default=DEFAULT_TARGETS, help="failing test files per fixture red set")
    ap.add_argument("--starve-outcomes", action="store_true",
                    help="also drive the POSIX door per starvation leg and classify each submit's outcome")
    ap.add_argument("--source-root", type=Path, default=None,
                    help="a tree to import coordinator_core and build the door from (a baseline export for base numbers)")
    ap.add_argument("--enforce-bar", action="store_true",
                    help=f"exit 2 on any silent_allow, a non-minting control, or an op total over {BAR_MS:.0f}ms")
    args = ap.parse_args()
    over = False
    if args.starve_outcomes:
        outcomes = measure_outcomes()
        for row in outcomes["rows"]:
            print("starve: " + " ".join(f"{k}={row[k]}" for k in ("leg", "outcome", "door_total_ms", "returncode", "log", "reply")))
        print(f"outcomes: {' '.join(f'{o}={outcomes['counts'][o]}' for o in OUTCOMES)} silent_legs={outcomes['silent_legs']}")
        print(json.dumps({k: v for k, v in outcomes.items() if k != "rows"}))
        over = bool(outcomes["silent_allow"]) or not outcomes["control_minted"]
    report = measure_legs(args.runs, args.targets)
    for leg, row in report["legs"].items():
        print(f"leg: {leg} median_ms={row['median_ms']} max_ms={row['max_ms']} spawns={row['spawns']}")
    print(f"total: median_ms={report['total_ms']['median']} max_ms={report['total_ms']['max']} "
          f"spawns={report['total_spawns']} bar_ms={BAR_MS:.0f} under_bar={report['under_bar']}")
    print(f"resubmit: {report['resubmit']}")
    print(json.dumps(report))
    return 2 if args.enforce_bar and (over or not report["under_bar"] or report["resubmit"]["new_run_dirs"]) else 0


if __name__ == "__main__":
    sys.exit(main())
