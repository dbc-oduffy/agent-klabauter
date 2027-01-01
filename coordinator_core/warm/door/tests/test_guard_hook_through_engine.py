"""Guard hooks (`--repeatable`) through a launcher compiled from this tree, one-shot and `--serve`.

The test engine calls the real `hooks.foreign_hook` on real hosts, so a hosted call runs the script in
a host process and every other call starts it directly. A script records each run beside itself, which
tells the two apart by process id.
"""

from __future__ import annotations

import base64
import contextlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Iterator, NamedTuple

import psutil
import pytest

from coordinator_core import hook_registrations
from coordinator_core.benchmarks import hook_run_serve_compare as driver
from coordinator_core.hooks.foreign_hook import _reply, foreign_hook
from coordinator_core.warm import foreign_hook_host as host
from coordinator_core.warm.tests.test_foreign_hook_host import Engine, socket_folders
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_DOOR_DIR = Path(__file__).resolve().parents[1]
_OP = "hooks.foreign_hook"
_PLUGIN = "demo@market"

_HEADER = (
    "import json, os, sys, time\n"
    "open('%s.run-%d-%d' % (__file__, os.getpid(), time.time_ns()), 'x').close()\n"
)
_PID_LINE = "print('pid %d' % os.getpid())\n"


@pytest.fixture(scope="module")
def door(tmp_path_factory) -> Path:
    cc = shutil.which("clang") or shutil.which("cc")
    if cc is None:
        pytest.skip("no C compiler")
    out = tmp_path_factory.mktemp("door")
    if os.name == "nt":
        image = out / "hook-run.exe"
        flags = [str(_DOOR_DIR / "door.c"), "-ladvapi32", "-lshell32", "-luser32"]
    else:
        image = out / "hook-run"
        flags = ["-std=c11", f'-DPYTHON_BIN="{sys.executable}"', str(_DOOR_DIR / "door_posix.c")]
    built = subprocess.run(
        [cc, "-O1", "-o", str(image), *flags, str(_DOOR_DIR / "door_core.c")],
        capture_output=True, text=True, timeout=300, **no_console_creationflags(),
    )
    assert built.returncode == 0, built.stderr
    return image


class Done(NamedTuple):
    code: int
    out: bytes
    err: bytes
    secs: float

    @property
    def answer(self) -> tuple:
        return self.code, self.out, self.err


class Box:
    def __init__(self, door: Path, tmp: Path, mode: str) -> None:
        self.rig = driver.Rig(door, tmp)
        self.rig.wipe()
        self.mode = mode
        self.scripts = self.rig.tmp / "scripts"
        self.scripts.mkdir()
        self.config = self.rig.home / ".claude"
        self.requests: list = []
        self._serve = None
        self._send_lock = threading.Lock()
        self._ids = itertools.count()

    def script(self, name: str, body: str, folder: "Path | None" = None) -> str:
        path = (folder or self.scripts) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_HEADER + textwrap.dedent(body), encoding="utf-8")
        return str(path)

    def register(self, *lines: tuple, plugin: "Path | None" = None) -> None:
        """Each line is `(scripts, row timeout in seconds)`, registered with `--repeatable`."""
        groups = [
            {
                "matcher": "Bash",
                "hooks": [{
                    "type": "command",
                    "command": " ".join(
                        ["hook-run", "--stdin-hook", _OP,
                         *(f'"{Path(s).as_posix()}"' for s in scripts), "--repeatable"]
                    ),
                    "timeout": timeout,
                }],
            }
            for scripts, timeout in lines
        ]
        self.config.mkdir(parents=True, exist_ok=True)
        hooks = {"hooks": {"PreToolUse": groups}}
        if plugin is None:
            (self.config / "settings.json").write_text(json.dumps(hooks), encoding="utf-8")
            return
        for folder, name, data in (
            (self.config, "settings.json", {"enabledPlugins": {_PLUGIN: True}}),
            (self.config / "plugins", "installed_plugins.json",
             {"plugins": {_PLUGIN: [{"installPath": str(plugin)}]}}),
            (plugin / ".claude-plugin", "plugin.json", {"name": "demo"}),
            (plugin / "hooks", "hooks.json", hooks),
        ):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(json.dumps(data), encoding="utf-8")

    def runs(self, script: str) -> list[int]:
        """The process id of each run of `script`, oldest first."""
        path = Path(script)
        marks = (m.name.rsplit("-", 2) for m in path.parent.glob(path.name + ".run-*"))
        return [int(pid) for _, pid, _ in sorted(marks, key=lambda m: int(m[2]))]

    def forget(self, script: str) -> None:
        path = Path(script)
        for mark in path.parent.glob(path.name + ".run-*"):
            mark.unlink()

    def host_pids(self) -> set[int]:
        pids: set[int] = set()
        for record in self.rig.settings.glob("state/foreign-hook-hosts/*/*.json"):
            with contextlib.suppress(OSError, ValueError, KeyError, psutil.Error):
                pid = json.loads(record.read_text(encoding="utf-8"))["pid"]
                pids.add(pid)
                pids.update(child.pid for child in psutil.Process(pid).children())
        return pids

    def _reply(self, request: dict) -> bytes:
        if request.get("method") != _OP:
            body = {"error": {"code": -32601, "message": "no"}}
        else:
            body = {"result": foreign_hook(request["params"])}
        return (json.dumps({"jsonrpc": "2.0", "id": 1, **body}) + "\n").encode()

    @contextlib.contextmanager
    def engine(self, state: str = "running", *, reply_for=None, delay_for=None) -> "Iterator[list]":
        with self.rig.engine(state, delay_for=delay_for, reply_for=reply_for or self._reply) as requests:
            self.requests = requests
            yield requests

    def asked(self, script: str) -> int:
        """How many requests named `script`."""
        name = Path(script).name
        return sum(
            any(Path(word).name == name for word in r.get("params", {}).get("words", []))
            for r in list(self.requests)
        )

    def payload(self, **extra) -> bytes:
        return json.dumps({
            "hook_event_name": "PreToolUse", "session_id": "guard-session", "tool_use_id": "toolu_guard",
            "cwd": str(self.rig.work), "tool_name": "Bash", "tool_input": {"command": "ls"}, **extra,
        }).encode("utf-8")

    def run(self, args: list, data: "bytes | None" = None) -> Done:
        data = self.payload() if data is None else data
        began = time.monotonic()
        if self.mode == "one-shot":
            done = subprocess.run(
                [str(self.rig.launcher), *args], input=data, capture_output=True, env=self.rig.env(),
                cwd=str(self.rig.work), timeout=90, **no_console_creationflags(),
            )
            return Done(done.returncode, done.stdout, done.stderr, time.monotonic() - began)
        with self._send_lock:
            if self._serve is None:
                self._serve = driver.Serve(self.rig)
            ident = next(self._ids)
            began = time.monotonic()
            self._serve.send(ident, args, data)
        answer = self._serve.answer(ident)
        secs = time.monotonic() - began
        out, err = (
            base64.b64decode(answer[name + "_b64"]) if name + "_b64" in answer else answer[name].encode("utf-8")
            for name in ("out", "err")
        )
        return Done(answer["code"], out, err, secs)

    def guard(self, *scripts: str, data: "bytes | None" = None) -> Done:
        return self.run(["--stdin-hook", _OP, *scripts, "--repeatable"], data)

    def plain(self, script: str, data: "bytes | None" = None) -> tuple:
        """What `python <script>` answers, leaving no run record."""
        done = subprocess.run(
            [sys.executable, script], input=self.payload() if data is None else data, capture_output=True,
            env=self.rig.env(), cwd=str(self.rig.work), timeout=60, **no_console_creationflags(),
        )
        self.forget(script)
        return done.returncode, done.stdout, done.stderr

    def warm(self, script: str, *, required: bool = True) -> bool:
        """Calls `script` until a host runs it. False, or a failure when `required`, if none does."""
        end = time.monotonic() + 20
        why = "no host took the warm-up call within 20 s"
        while time.monotonic() < end:
            before = self.asked(script)
            self.guard(script)
            if self.runs(script)[-1] in self.host_pids():
                return True
            if self.asked(script) == before:
                why = "the launcher never asked the engine for a guard"
                break
            time.sleep(0.2)
        assert not required, why
        return False

    def assert_hosted(self, *scripts: str) -> None:
        pids = self.host_pids()
        for script in scripts:
            ran = self.runs(script)
            assert len(ran) == 1 and ran[0] in pids, f"{Path(script).name} ran as {ran}, hosts {pids}"

    def lose_host_after_start(self, script: str, seconds: float = 0.0) -> "tuple[threading.Thread, list]":
        """Kills the host `seconds` after it starts `script`; a direct start is left alone."""
        killed: list = []

        def watch() -> None:
            end = time.monotonic() + 20
            while time.monotonic() < end and not killed:
                for pid in self.runs(script):
                    if pid in self.host_pids():
                        time.sleep(seconds)
                        with contextlib.suppress(psutil.Error):
                            psutil.Process(pid).kill()
                        killed.append(pid)
                        return
                time.sleep(0.02)

        thread = threading.Thread(target=watch, daemon=True)
        thread.start()
        return thread, killed

    def close(self) -> None:
        if self._serve is not None:
            self._serve.close()
        if os.name != "nt":
            shutil.rmtree(self.rig.runtime, ignore_errors=True)


@pytest.fixture(params=["one-shot", "serve"])
def box(request, door, tmp_path, monkeypatch) -> "Iterator[Box]":
    made = Box(door, tmp_path, request.param)
    folders = socket_folders(monkeypatch)
    stand_in = Engine()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(made.rig.settings))
    monkeypatch.setattr(host, "_in_warm_engine", lambda: True)
    monkeypatch.setattr(host, "_server_identity", lambda: stand_in.identity)
    hook_registrations._cache.clear()
    try:
        yield made
    finally:
        made.close()
        if stand_in.proc.poll() is None:
            stand_in.stop("kill")
        for folder in folders:
            shutil.rmtree(folder, ignore_errors=True)
        hook_registrations._cache.clear()


def _warm_script(box: Box, folder: "Path | None" = None) -> str:
    return box.script("warm.py", "sys.exit(0)\n", folder)


_ONE_GUARD = {
    "refuses": "sys.stderr.write('no')\nsys.exit(2)\n",
    "denies-in-json": (
        "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', "
        "'permissionDecision': 'deny', 'permissionDecisionReason': 'no'}}))\n"
    ),
    "allows-with-output": "print('fine')\nprint('note', file=sys.stderr)\n",
    "fails": "print('half')\nsys.stderr.write('broke')\nsys.exit(1)\n",
    "bytes-not-utf8": (
        "sys.stdout.buffer.write(b'a\\xff\\x80b')\nsys.stderr.buffer.write(b'\\xfe')\nsys.exit(2)\n"
    ),
}


@pytest.mark.parametrize("case", sorted(_ONE_GUARD))
def test_one_guard_is_answered_by_a_host_as_python_answers_it(box, case) -> None:
    warm, script = _warm_script(box), box.script("guard.py", _ONE_GUARD[case])
    box.register(([warm], 10), ([script], 10))
    plain = box.plain(script)
    with box.engine():
        box.warm(warm)
        done = box.guard(script)
    assert done.answer == plain
    box.assert_hosted(script)


@pytest.mark.parametrize("body, named", [
    ("raise RuntimeError('boom')\n", b"boom"),
    ("def (\n", b"SyntaxError"),
], ids=["raises", "cannot-start"])
def test_a_guard_that_crashes_or_cannot_start_in_a_host_is_exit_1(box, body, named) -> None:
    warm, script = _warm_script(box), box.script("guard.py", body)
    box.register(([warm], 10), ([script], 10))
    with box.engine():
        box.warm(warm)
        done = box.guard(script)
        assert box.asked(script), "the call was never offered to a host"
    assert done.code == 1 and named in done.err, done


def test_ten_warm_calls_run_in_one_process(box) -> None:
    warm, script = _warm_script(box), box.script("guard.py", _PID_LINE)
    box.register(([warm], 10), ([script], 10))
    with box.engine():
        box.warm(warm)
        answers = [box.guard(script) for _ in range(10)]
    ran = box.runs(script)
    assert [d.code for d in answers] == [0] * 10
    assert len(ran) == 10 and len(set(ran)) == 1 and ran[0] in box.host_pids(), ran


@pytest.mark.parametrize("first_code", [0, 2])
def test_three_scripts_of_one_plugin_run_in_the_host(box, first_code) -> None:
    plugin = box.rig.tmp / "plugin"
    warm = _warm_script(box, plugin)
    body = "time.sleep(0.1)\n" + _PID_LINE
    scripts = [
        box.script("first.py", body + f"sys.exit({first_code})\n", plugin),
        box.script("second.py", body, plugin),
        box.script("third.py", body, plugin),
    ]
    box.register(([warm], 10), (scripts, 10), plugin=plugin)
    with box.engine():
        box.warm(warm)
        done = box.guard(*scripts)
    box.assert_hosted(*scripts)
    said = {int(pid) for pid in re.findall(rb"pid (\d+)", done.out + done.err)}
    assert done.code == first_code and said == {box.runs(s)[0] for s in scripts}, done
    assert len(said) == 1, said


def test_the_first_refusal_in_listed_order_wins_and_advice_is_kept(box) -> None:
    warm = _warm_script(box)
    scripts = [
        box.script("advise.py", "print(json.dumps({'systemMessage': 'advice-kept'}))\n"),
        box.script("first.py", "sys.stderr.write('first-refusal')\nsys.exit(2)\n"),
        box.script("second.py", "sys.stderr.write('second-refusal')\nsys.exit(2)\n"),
    ]
    box.register(([warm], 10), (scripts, 10))
    with box.engine():
        box.warm(warm)
        done = box.guard(*scripts)
    assert (done.code, done.out) == (2, b""), done
    assert done.err.startswith(b"first-refusal") and b"advice-kept" in done.err, done.err


def test_a_deny_printed_beside_exit_1_does_not_beat_a_real_refusal(box) -> None:
    warm = _warm_script(box)
    scripts = [
        box.script("failed.py", _ONE_GUARD["denies-in-json"] + "sys.exit(1)\n"),
        box.script("refuses.py", "sys.stderr.write('real-refusal')\nsys.exit(2)\n"),
    ]
    box.register(([warm], 10), (scripts, 10))
    with box.engine():
        box.warm(warm)
        done = box.guard(*scripts)
    assert (done.code, done.out) == (2, b""), done
    assert done.err.startswith(b"real-refusal"), done.err


@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize("case", ["stopped", "slow", "restarting", "silent", "host-lost"])
def test_without_an_answer_every_script_is_started_directly(box, case, count) -> None:
    warm = _warm_script(box)
    body = "time.sleep(1)\n" if case == "host-lost" else ""
    scripts = [box.script("refuses.py", body + "sys.stderr.write('refused')\nsys.exit(2)\n")]
    for n in range(1, count):
        scripts.append(box.script(f"allows{n}.py", f"print('allowed{n}')\n"))
    box.register(([warm], 10), (scripts, 10))
    plain = box.plain(scripts[0])
    state, options = {
        "stopped": ("stopped", {}),
        "restarting": ("restarting", {}),
        "silent": ("silent", {}),
        "slow": ("running", {
            "delay_for": lambda _request: 5.0,
            "reply_for": lambda _request: b'{"jsonrpc":"2.0","id":1,"result":{"state":"done","exit_code":0,'
                                          b'"stdout":"","stderr":""}}\n',
        }),
        "host-lost": ("running", {}),
    }[case]
    watcher, killed, warmed = None, [], False
    if case == "host-lost":
        with box.engine():
            warmed = box.warm(warm, required=False)
    with box.engine(state, **options):
        if case == "host-lost":
            watcher, killed = box.lose_host_after_start(scripts[0])
        done = box.guard(*scripts)
    if watcher is not None:
        watcher.join(timeout=25)
        assert killed or not warmed, "no host started the script, so none was lost"
    if count == 1:
        assert done.answer == plain
    else:
        assert done.code == 2 and done.err.startswith(b"refused"), done
        assert all(f"allowed{n}".encode() in done.err + done.out for n in range(1, count)), done
    direct = [[pid for pid in box.runs(s) if pid not in killed] for s in scripts]
    assert all(direct), [box.runs(s) for s in scripts]


def test_a_changed_script_takes_effect_on_the_next_call(box) -> None:
    warm, script = _warm_script(box), box.script("guard.py", "print('one')\n")
    box.register(([warm], 10), ([script], 10))
    with box.engine():
        box.warm(warm)
        first = box.guard(script)
        box.assert_hosted(script)
        box.script("guard.py", "sys.stderr.write('second version')\nsys.exit(2)\n")
        second = box.guard(script)
    assert first.out.strip() == b"one"
    assert (second.code, second.err) == (2, b"second version")


def test_one_scripts_changes_are_invisible_to_the_next(box) -> None:
    warm = _warm_script(box)
    changes = box.script("changes.py", """\
        os.environ['GUARD_LEAK'] = 'yes'
        sys.path.insert(0, 'guard-leak')
        os.chdir(os.path.dirname(__file__))
        os.path.basename = lambda p: 'guard-leak'
        """)
    looks = box.script("looks.py", """\
        print(os.environ.get('GUARD_LEAK'), 'guard-leak' in sys.path, os.getcwd(), os.path.basename('a/b'))
        """)
    box.register(([warm], 10), ([changes], 10), ([looks], 10))
    plain = box.plain(looks)
    with box.engine():
        box.warm(warm)
        box.guard(changes)
        box.assert_hosted(changes)
        done = box.guard(looks)
    assert done.answer == plain


def test_a_hung_guard_does_not_hold_back_a_refusal_beside_it(box) -> None:
    warm = _warm_script(box)
    scripts = [
        box.script("hung.py", "time.sleep(12)\n"),
        box.script("refuses.py", "sys.stderr.write('refused')\nsys.exit(2)\n"),
    ]
    box.register(([warm], 10), (scripts, 4))
    with box.engine():
        box.warm(warm)
        done = box.guard(*scripts)
    assert done.code == 2 and done.secs < 3.0, done
    assert done.err.startswith(b"refused") and b"hung.py" in done.err, done.err


def test_a_hung_guard_ends_at_its_row_timeout_without_holding_another(box) -> None:
    warm = _warm_script(box)
    hung = box.script("hung.py", "time.sleep(12)\n")
    other = box.script("other.py", "sys.stderr.write('refused')\nsys.exit(2)\n")
    box.register(([warm], 10), ([hung], 4), ([other], 10))
    results: dict = {}
    with box.engine():
        box.warm(warm)
        thread = threading.Thread(target=lambda: results.update(hung=box.guard(hung)))
        thread.start()
        end = time.monotonic() + 10
        while not box.runs(hung) and time.monotonic() < end:
            time.sleep(0.02)
        meanwhile = box.guard(other)
        thread.join(timeout=60)
    assert meanwhile.code == 2 and meanwhile.secs < 2.0, meanwhile
    done = results["hung"]
    assert done.code == 1 and 4.0 <= done.secs < 5.0, done
    assert done.out == b"" and done.err.strip() and b"\n" not in done.err.strip(), done.err
    assert len(box.runs(hung)) == 2, "one hosted run and one direct start beside it"
    rows = box.rig.settings / "state" / "foreign-hook-hosts" / "overdue-guards.jsonl"
    assert len(rows.read_text(encoding="utf-8").splitlines()) == 1


def test_ten_calls_at_once_each_get_their_own_verdict(box) -> None:
    warm = _warm_script(box)
    script = box.script("guard.py", """\
        n = json.loads(sys.stdin.buffer.read())['call']
        time.sleep(0.1)
        sys.stderr.write('call %d' % n)
        sys.exit(2 if n % 2 else 0)
        """)
    box.register(([warm], 10), ([script], 10))
    results: dict = {}
    with box.engine():
        box.warm(warm)
        threads = [
            threading.Thread(target=lambda n=n: results.update({n: box.guard(script, data=box.payload(call=n))}))
            for n in range(10)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=90)
        assert box.asked(script), "no call was offered to a host"
    got = {n: (done.code, done.err) for n, done in results.items()}
    assert got == {n: (2 if n % 2 else 0, b"call %d" % n) for n in range(10)}


@pytest.mark.parametrize("case", ["advisory", "when-applies", "neither-word"])
def test_other_registrations_are_unchanged(box, case) -> None:
    script = box.script("guard.py", "print('said')\nsys.stderr.write('warned')\n")
    box.register(([script], 10))
    args = {
        "advisory": ["--advisory", "--stdin-hook", _OP, script],
        "when-applies": ["--stdin-hook", "--when-applies=no-such-leg", "--", sys.executable, script],
        "neither-word": ["--stdin-hook", _OP, script],
    }[case]
    plain = box.plain(script)
    with box.engine() as requests:
        done = box.run(args)
    assert done.answer == plain
    assert len(box.runs(script)) == 1
    if case != "advisory":
        assert requests == []


@pytest.mark.parametrize("words", [["strict"], ["strict", "--repeatable"], ["{second}"]],
                         ids=["argument", "argument-repeatable", "two-paths-without-the-word"])
def test_a_line_that_names_one_script_runs_it_directly(box, words) -> None:
    script = box.script("guard.py", "sys.stderr.write('refused')\nsys.exit(2)\n")
    second = box.script("second.py", "print('ran')\n")
    box.register(([script], 10))
    plain = box.plain(script)
    with box.engine() as requests:
        done = box.run(["--stdin-hook", _OP, script, *(second if w == "{second}" else w for w in words)])
    assert done.answer == plain
    assert len(box.runs(script)) == 1 and box.runs(second) == []
    assert requests == []


def test_a_host_lost_just_before_a_refusal_still_blocks_in_time(box) -> None:
    warm = _warm_script(box)
    script = box.script("guard.py", "time.sleep(1.8)\nsys.stderr.write('refused')\nsys.exit(2)\n")
    box.register(([warm], 10), ([script], 6))
    with box.engine():
        box.warm(warm)
        watcher, killed = box.lose_host_after_start(script, 1.6)
        done = box.guard(script)
        watcher.join(timeout=25)
    assert killed, "no host started the script"
    assert (done.code, done.err) == (2, b"refused") and done.secs < 6.0, done
    assert len(box.runs(script)) == 2, box.runs(script)


@pytest.mark.deliberate_wall_clock(reason="the script never answers; the call must end")
def test_a_lost_script_that_cannot_be_started_either_ends_the_call(box, monkeypatch) -> None:
    first_on_path = box.rig.tmp / "first-on-path"
    first_on_path.mkdir()
    monkeypatch.setenv("PATH", str(first_on_path) + os.pathsep + os.environ["PATH"])
    warm = _warm_script(box)
    lost = box.script("lost.py", "time.sleep(3)\nsys.stderr.write('refused')\nsys.exit(2)\n")
    other = box.script("other.py", "print('fine')\n")
    box.register(([warm], 10), ([lost, other], 10))
    with box.engine():
        box.warm(warm)
        watcher, killed = box.lose_host_after_start(lost, 0.5)
        breaker = threading.Thread(target=_break_python_after, args=(box, lost, first_on_path), daemon=True)
        breaker.start()
        done = None
        began = time.monotonic()
        if box.mode == "serve":
            box._serve.send("lost", ["--stdin-hook", _OP, lost, other, "--repeatable"], box.payload())
            dropped = b'dropped "lost": the guard could not be started'
            box._serve.until(lambda: dropped in box._serve.err, "the call never ended")
        else:
            done = box.guard(lost, other)
        secs = time.monotonic() - began
        watcher.join(timeout=25)
        breaker.join(timeout=25)
    assert killed, "no host started the script"
    assert box.runs(lost) == killed, "the script was started directly, so nothing failed to start"
    assert secs < 10.0, secs
    # invariant: serve answers nothing for a guard it could not start; its caller runs the one-shot door.
    if done is None:
        assert "lost" not in box._serve.answers
    else:
        assert done.code == 1 and b"could not be started" in done.err, done


def _break_python_after(box: Box, started: str, folder: Path) -> None:
    """Puts a Python that cannot run into `folder` once `started` runs."""
    end = time.monotonic() + 20
    while time.monotonic() < end and not box.runs(started):
        time.sleep(0.02)
    broken = folder / ("python3.exe" if os.name == "nt" else "python3")  # both launchers look for python3 first
    broken.write_bytes(b"#!/no/such/interpreter\n")
    broken.chmod(0o755)


def test_a_guard_that_took_over_a_third_of_its_timeout_starts_directly_next(box) -> None:
    warm = _warm_script(box)
    script = box.script("guard.py", "time.sleep(2.4)\nsys.exit(2)\n")
    box.register(([warm], 10), ([script], 6))
    with box.engine():
        box.warm(warm)
        first = box.guard(script)
        assert set(box.runs(script)) & box.host_pids(), "the first call was not hosted"
        box.forget(script)
        second = box.guard(script)
    assert (first.code, second.code) == (2, 2)
    ran = box.runs(script)
    assert len(ran) == 1 and ran[0] not in box.host_pids(), ran


_LATE_REFUSAL = "time.sleep(4.1)\nsys.stderr.write('refused')\nsys.exit(2)\n"


def test_a_refusal_in_the_last_second_blocks_on_a_first_call(box) -> None:
    script = box.script("guard.py", _LATE_REFUSAL)
    box.register(([script], 5))
    with box.engine():
        done = box.guard(script)
    assert (done.code, done.err) == (2, b"refused") and done.secs < 5.0, done


def test_a_refusal_in_the_last_second_blocks_from_a_host(box) -> None:
    warm, script = _warm_script(box), box.script("guard.py", _LATE_REFUSAL)
    box.register(([warm], 10), ([script], 5))
    with box.engine():
        box.warm(warm)
        done = box.guard(script)
    assert (done.code, done.err) == (2, b"refused") and done.secs < 5.0, done
    assert set(box.runs(script)) & box.host_pids(), "the call was not hosted"


@pytest.mark.parametrize("count", [1, 3])
def test_a_helper_that_never_answers_does_not_hold_back_a_refusal(box, count) -> None:
    scripts = [box.script("refuses.py", "sys.stderr.write('refused')\nsys.exit(2)\n")]
    scripts += [box.script(f"allows{n}.py", f"print('allowed{n}')\n") for n in range(1, count)]
    box.register((scripts, 5))
    running = (json.dumps({"jsonrpc": "2.0", "id": 1, "result": _reply("running", guard=True)}) + "\n").encode()
    with box.engine(reply_for=lambda _request: running):
        done = box.guard(*scripts)
    assert done.code == 2 and done.err.startswith(b"refused") and done.secs < 5.0, done


def test_a_call_answered_not_started_never_runs_in_the_host_later(box) -> None:
    warm = _warm_script(box)
    busy = box.script("busy.py", "time.sleep(2)\n")
    script = box.script("guard.py", "sys.stderr.write('refused')\nsys.exit(2)\n")
    box.register(([warm], 10), ([busy], 20), ([script], 10))
    with box.engine():
        box.warm(warm)
        thread = threading.Thread(target=box.guard, args=(busy,))
        thread.start()
        end = time.monotonic() + 10
        while not box.runs(busy) and time.monotonic() < end:
            time.sleep(0.02)
        done = box.guard(script)
        assert box.asked(script), "the call was never offered to the host"
        thread.join(timeout=60)
        time.sleep(1.0)
    assert (done.code, done.err) == (2, b"refused")
    ran = box.runs(script)
    assert len(ran) == 1 and ran[0] not in box.host_pids(), ran


def test_a_line_behind_a_hung_script_pays_the_queue_wait_once(box) -> None:
    warm = _warm_script(box)
    scripts = [box.script("hung.py", "time.sleep(3)\n")]
    scripts += [box.script(f"next{n}.py", f"print('next{n}')\n") for n in range(4)]
    box.register(([warm], 10), (scripts, 12))
    with box.engine():
        box.warm(warm)
        done = box.guard(*scripts)
        asked = [box.asked(s) for s in scripts[1:]]
    assert done.code == 0, done
    assert asked == [1, 0, 0, 0], asked
    assert len(box.runs(scripts[0])) == 2, "the unanswered script is also started directly"
    assert all(len(box.runs(s)) == 1 for s in scripts[1:])
