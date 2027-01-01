"""NodeHost against real node: each table case runs natively and through one shared host."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from coordinator_core.testing import node_host
from coordinator_core.testing.node_host import NodeHost, NodeHostError, eligible, run_native
from coordinator_core.win_portability import no_console_creationflags

NODE = shutil.which("node")
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.skipif(NODE is None, reason="node not installed"),
]

_CAPTURE = {"capture_output": True, "text": True, "encoding": "utf-8", "creationflags": _NOWIN}
_FILES = {
    "dep.js": "module.exports = 'dep';\n",
    "dep.mjs": "export default 'esm-dep';\n",
    "main.js": (
        "console.log(require.main === module, require('./dep'), JSON.stringify(process.argv.slice(2)));\n"
        "console.log(__filename.endsWith('main.js'));\n"
    ),
    "main.mjs": "import d from './dep.mjs';\nconsole.log(d, import.meta.url, process.argv[1].endsWith('main.mjs'));\n",
    "hang.mjs": "await new Promise(() => {});\n",
    "shebang.js": "#!/usr/bin/env node\nconsole.log('sh');\nreturn;\n",
    "bad.js": "const x = ;\n",
    "workflow.js": "export const meta = {};\nawait Promise.resolve();\n",
}
_ARGV = "console.log(JSON.stringify(process.argv.slice(1)))"


def _eval(source, *args, **kwargs) -> tuple[list, dict]:
    return (["-e", source, *args], kwargs)


def _stdin(source, *args, **kwargs) -> tuple[list, dict]:
    return (["-", *args], {"input": source, **kwargs})


_CASES = {
    "version": (["--version"], {}),
    "exit_call": _eval("process.exit(3)"),
    "exit_code": _eval("process.exitCode = 4; console.log('x')"),
    "throw": _eval("throw new TypeError('bad thing')"),
    "throw_stdin": _stdin("function f() { throw new RangeError('deep') }\nf()"),
    "rejection": _eval("Promise.reject(new Error('rejected'))"),
    "rejection_handled_by_script": _eval(
        "process.on('unhandledRejection', e => console.log('caught', e.message)); Promise.reject(new Error('r'))"
    ),
    "non_error_throw": _eval("throw 'plain-boom'"),
    "syntax_error": _stdin("const = 1"),
    "bytes_then_exit": _eval("process.stdout.write('a'.repeat(300000)); process.exit(0)"),
    "esm_source": (["--input-type=module", "-e", "import os from 'node:os'; console.log(typeof os.cpus)"], {}),
    "esm_detected": _stdin("import p from 'node:path'; console.log(typeof p.join)"),
    "esm_top_level_await": _stdin("const v = await Promise.resolve(7); console.log(v)", input_type="module"),
    "unsettled_await": (["--input-type=module", "-e", "await new Promise(() => {})"], {}),
    "unsettled_await_file": (["hang.mjs"], {}),
    "esm_throw": (["--input-type=module", "-e", "throw new SyntaxError('from esm')"], {}),
    "argv_eval": _eval(_ARGV, "a", "b"),
    "argv_eval_dashdash": _eval(_ARGV, "--", "--q"),
    "argv_stdin": _stdin(_ARGV, "a", "--b"),
    "argv_file": (["main.js", "1", "--", "2"], {}),
    "argv_check": (["--check", "main.js"], {}),
    "check_stdin": (["--check", "-"], {"input": "const meta = {};\nreturn 1;\n"}),
    "check_bare": (["--check"], {"input": "process.exit(9)"}),
    "check_stdin_export": (["--check", "-"], {"input": "export const meta = {};\n"}),
    "check_module": (["--input-type=module", "--check", "-"], {"input": "export const a = 1;\n"}),
    "check_file_detected_esm": (["--check", "workflow.js"], {}),
    "check_shebang": (["--check", "shebang.js"], {}),
    "check_bad_file": (["--check", "bad.js"], {}),
    "commonjs_flag": (["--input-type=commonjs", "-e", "console.log(typeof require, __filename, __dirname)"], {}),
    "stdin_globals": _stdin("console.log(__filename, typeof module, typeof require.main, this === globalThis)"),
    "stdin_consumed": _stdin("console.log(JSON.stringify(require('fs').readFileSync(0, 'utf8')))"),
    "eval_reads_input": _eval("console.log(require('fs').readFileSync(0, 'utf8'))", input="from-input"),
    "eval_reads_input_readsync": _eval(
        "const fs = require('fs'); const b = Buffer.alloc(64);"
        "console.log(b.toString('utf8', 0, fs.readSync(0, b, 0, 64, null)), fs.readSync(0, b, 0, 64, null))",
        input="chunk",
    ),
    "eval_stream_input": _eval(
        "let s = ''; process.stdin.on('data', d => s += d); process.stdin.on('end', () => console.log(s))",
        input="streamed",
    ),
    "eval_ignores_input": _eval("console.log('unread')", input="ignored"),
    "isolation_set": _eval("globalThis.leak = 1; Array.prototype.leak = 2; console.log('set')"),
    "isolation_read": _eval("console.log(typeof globalThis.leak, typeof [].leak)"),
    "env": _eval("console.log(process.env.T_VALUE)", env_extra={"T_VALUE": "v1"}),
    "env_case": _eval("console.log(process.env.t_value === 'v2')", env_extra={"T_VALUE": "v2"}),
    "cwd_relative_require": _eval("console.log(require('./dep'))"),
    "cwd_dynamic_import": _eval("import('./dep.mjs').then(m => console.log(m.default))"),
    "require_main_file": (["main.js"], {}),
    "import_meta_file": (["main.mjs"], {}),
    "import_meta_eval": (["--input-type=module", "-e", "console.log(import.meta.url)"], {}),
    "relative_import_eval": (["--input-type=module", "-e", "import d from './dep.mjs'; console.log(d)"], {}),
    "import_by_url": (
        ["--input-type=module", "-e", "console.log((await import(process.argv[1])).default)", "{uri}"],
        {},
    ),
    "utf8": _stdin("console.log('héllo ☃ \\u{1F600}'); console.error('é')"),
    "crlf": _stdin("process.stdout.write('a\\r\\nb\\rc\\n')"),
    "crlf_bytes": _eval("process.stdout.write('a\\r\\nb')", text=False),
    "input_newlines": _eval("console.log(JSON.stringify(require('fs').readFileSync(0, 'utf8')))", input="a\nb\n"),
    "child_process": _eval(
        "const c = require('child_process'); console.log(c.execFileSync(process.execPath, "
        "['-e', 'process.stdout.write(process.env.T_VALUE)']).toString())",
        env_extra={"T_VALUE": "from-child"},
    ),
}
_STDERR_MARK = {"non_error_throw": "plain-boom", "utf8": "é"}


def _call(case, tmp_path) -> tuple[list, dict]:
    tail, extra = _CASES[case]
    extra = dict(extra)
    kwargs = {**_CAPTURE, "cwd": tmp_path, "timeout": 60}
    if extra.pop("text", True) is False:
        del kwargs["text"], kwargs["encoding"]
    env_extra = extra.pop("env_extra", None)
    if env_extra:
        kwargs["env"] = {**os.environ, **env_extra}
    input_type = extra.pop("input_type", None)
    if input_type:
        tail = [f"--input-type={input_type}", *tail]
    kwargs.update(extra)
    uri = (tmp_path / "dep.mjs").as_uri()
    return [NODE, *(uri if a == "{uri}" else a for a in tail)], kwargs


def _error_line(stderr: str) -> tuple[str, str] | None:
    found = re.search(r"^(?:Uncaught )?(\w*Error)(?: \[\w+\])?: (.*?)$", stderr, re.M)
    return found.groups() if found else None


@pytest.fixture(autouse=True)
def _no_node_options(monkeypatch) -> None:
    """The box's own NODE_OPTIONS would turn the host off."""
    monkeypatch.delenv("NODE_OPTIONS", raising=False)


@pytest.fixture(scope="module")
def shared() -> Iterator[NodeHost]:
    served = NodeHost(NODE)
    yield served
    served.close()


@pytest.fixture
def work(tmp_path) -> Path:
    for name, body in _FILES.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("case", list(_CASES))
def test_host_matches_native(case, work, shared) -> None:
    argv, kwargs = _call(case, work)
    assert eligible(argv, kwargs)
    native = run_native(argv, **kwargs)
    hosted = shared.run(argv, **kwargs)
    assert hosted.returncode == native.returncode, hosted.stderr
    assert hosted.stdout == native.stdout, hosted.stderr
    if native.returncode:
        assert _error_line(hosted.stderr) == _error_line(native.stderr), (hosted.stderr, native.stderr)
    mark = _STDERR_MARK.get(case)
    if mark:
        assert mark in native.stderr and mark in hosted.stderr


def test_twenty_cases_start_one_node_process(work) -> None:
    served = NodeHost(NODE)
    try:
        for case in list(_CASES)[:20]:
            argv, kwargs = _call(case, work)
            served.run(argv, **kwargs)
        assert served.starts == 1
    finally:
        served.close()


def test_env_and_cwd_do_not_outlast_a_request(tmp_path, shared) -> None:
    probe = [NODE, "-e", "console.log(process.env.T_ONCE, process.cwd())"]
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    shared.run(probe, **_CAPTURE, cwd=first, env={**os.environ, "T_ONCE": "1"})
    again = shared.run(probe, **_CAPTURE, cwd=second)
    assert again.stdout.startswith("undefined ") and again.stdout.rstrip().endswith("b")
    shutil.rmtree(first)
    shutil.rmtree(second)


def test_no_env_means_the_environment_at_the_call(shared, monkeypatch) -> None:
    probe = [NODE, "-e", "console.log(process.env.T_LATE)"]
    shared.run(probe, **_CAPTURE)
    monkeypatch.setenv("T_LATE", "late")
    assert shared.run(probe, **_CAPTURE).stdout == "late\n"


def test_check_raises_called_process_error(shared) -> None:
    with pytest.raises(subprocess.CalledProcessError) as raised:
        shared.run([NODE, "-e", "console.log('o'); process.exit(2)"], check=True, **_CAPTURE)
    assert (raised.value.returncode, raised.value.stdout) == (2, "o\n")


def test_timeout_ends_the_script_and_keeps_the_host(tmp_path) -> None:
    served = NodeHost(NODE)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            served.run([NODE, "-e", "for (;;) {}"], cwd=tmp_path, timeout=1, **_CAPTURE)
        assert served.run([NODE, "-e", "console.log(1)"], cwd=tmp_path, **_CAPTURE).stdout == "1\n"
        assert served.starts == 1
    finally:
        served.close()
    shutil.rmtree(tmp_path)


def test_a_line_on_the_host_stdout_fails_the_request_and_shows_it(shared) -> None:
    stray = (
        "require('child_process').spawnSync(process.execPath, ['-e', 'console.log(\"stray-line\")'],"
        " {stdio: 'inherit'})"
    )
    with pytest.raises(NodeHostError, match="stray-line"):
        shared.run([NODE, "-e", stray], **_CAPTURE)
    assert shared.run([NODE, "-e", "console.log(1)"], **_CAPTURE).stdout == "1\n"


def test_a_dead_host_fails_the_request_and_the_next_starts_another() -> None:
    served = NodeHost(NODE)
    try:
        with pytest.raises(NodeHostError, match="died"):
            served.run([NODE, "-e", "process.kill(process.pid)"], **_CAPTURE)
        assert served.run([NODE, "-e", "console.log(1)"], **_CAPTURE).stdout == "1\n"
        assert served.starts == 2
    finally:
        served.close()


_BROKER = (
    "const rl = require('readline').createInterface({input: process.stdin});"
    "console.log('ask');"
    "rl.once('line', l => { console.error('note'); console.log('got ' + l); rl.close(); });"
)
_PIPES = {
    "stdin": subprocess.PIPE,
    "stdout": subprocess.PIPE,
    "stderr": subprocess.PIPE,
    "text": True,
    "encoding": "utf-8",
    "creationflags": _NOWIN,
}


def test_open_drives_a_script_over_live_pipes(tmp_path, shared, monkeypatch) -> None:
    monkeypatch.delenv("COORDINATOR_NODE_HOST", raising=False)
    child = shared.open([NODE, "-e", _BROKER], cwd=tmp_path, **_PIPES)
    with pytest.raises(NodeHostError, match="already has a script open"):
        shared.run([NODE, "--version"], **_CAPTURE)
    lines = []
    for line in child.stdout:
        lines.append(line)
        if line == "ask\n":
            child.stdin.write("answer\n")
            child.stdin.flush()
    assert child.wait(timeout=30) == 0
    assert lines == ["ask\n", "got answer\n"]
    assert child.stderr.read() == "note\n"
    child.stdin.close()
    assert shared.run([NODE, "--version"], **_CAPTURE).returncode == 0


def test_open_script_that_never_reads_stdin_ends_and_a_waiting_one_can_be_killed(shared, monkeypatch) -> None:
    monkeypatch.delenv("COORDINATOR_NODE_HOST", raising=False)
    quiet = {**_PIPES, "stderr": subprocess.DEVNULL}
    child = shared.open([NODE, "-e", "console.log(1)"], **quiet)
    assert child.wait(timeout=30) == 0 and child.stdout.read() == "1\n" and child.stderr is None
    waiting = shared.open([NODE, "-e", _BROKER], **quiet)
    assert waiting.stdout.readline() == "ask\n" and waiting.poll() is None
    waiting.kill()
    assert waiting.wait(timeout=30) != 0


@pytest.mark.parametrize(
    "after",
    ["rl.close();", "await null; rl.close();", "process.stdin.destroy();"],
)
def test_open_script_that_gives_up_stdin_ends_while_the_pipe_is_open(after, shared, monkeypatch) -> None:
    monkeypatch.delenv("COORDINATOR_NODE_HOST", raising=False)
    source = (
        "(async () => { const rl = require('readline').createInterface({input: process.stdin});"
        f"{after} console.log('done'); }})()"
    )
    child = shared.open([NODE, "-e", source], **_PIPES)
    try:
        assert child.wait(timeout=30) == 0 and child.stdout.read() == "done\n"
    finally:
        child.kill()


def test_a_second_thread_waits_for_the_open_script(shared, monkeypatch) -> None:
    monkeypatch.delenv("COORDINATOR_NODE_HOST", raising=False)
    child = shared.open([NODE, "-e", _BROKER], **_PIPES)
    results: list = []
    other = threading.Thread(target=lambda: results.append(shared.run([NODE, "-e", "console.log(2)"], **_CAPTURE)))
    other.start()
    other.join(0.3)
    assert other.is_alive()
    child.stdin.write("x\n")
    child.stdin.close()
    other.join(30)
    assert results[0].stdout == "2\n"


def test_a_waiting_thread_gives_up_when_the_open_script_stays(shared, monkeypatch) -> None:
    monkeypatch.delenv("COORDINATOR_NODE_HOST", raising=False)
    child = shared.open([NODE, "-e", _BROKER], **_PIPES)
    monkeypatch.setattr(node_host, "_WAIT", 0.2)
    caught: list = []

    def wait() -> None:
        try:
            shared.run([NODE, "-e", "0"], **_CAPTURE)
        except NodeHostError as error:
            caught.append(str(error))

    other = threading.Thread(target=wait)
    other.start()
    other.join(30)
    child.kill()
    assert child.wait(timeout=30) != 0
    assert len(caught) == 1 and "held the host for 0.2s" in caught[0]


def test_a_node_without_register_hooks_runs_every_script_natively(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("COORDINATOR_NODE_HOST", raising=False)
    old = tmp_path / "node_host.js"
    old.write_text("delete require('module').registerHooks;\n" + node_host._SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(node_host, "_SCRIPT", old)
    served = NodeHost(NODE)
    try:
        for n in (1, 2):
            assert served.run([NODE, "-e", f"console.log({n})"], **_CAPTURE).stdout == f"{n}\n"
        with served.open([NODE, "-e", "console.log(3)"], **_PIPES) as child:
            assert isinstance(child, node_host._POPEN) and child.communicate(timeout=30)[0] == "3\n"
        assert served.starts == 1
    finally:
        served.close()


@pytest.mark.parametrize("mode", ["native", "count"])
def test_open_is_a_real_process_when_the_host_is_off(mode, shared, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_NODE_HOST", mode)
    with shared.open([NODE, "-e", "console.log(1)"], **_PIPES) as child:
        assert isinstance(child, node_host._POPEN)
        assert child.communicate(timeout=30)[0] == "1\n"


def test_open_is_a_real_process_under_node_options(shared, monkeypatch) -> None:
    monkeypatch.setenv("NODE_OPTIONS", "--no-warnings")
    with shared.open([NODE, "-e", "console.log(process.env.NODE_OPTIONS)"], **_PIPES) as child:
        assert isinstance(child, node_host._POPEN)
        assert child.communicate(timeout=30)[0] == "--no-warnings\n"


def test_host_is_one_per_process() -> None:
    assert node_host.host() is node_host.host()


def _ok(**extra) -> dict:
    return {"capture_output": True, **extra}


@pytest.mark.parametrize(
    "tail, kwargs, expected",
    [
        (["--version"], _ok(), True),
        (["-"], _ok(input=b"x"), True),
        (["-e", "1"], {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}, True),
        (["--check", "a.js"], _ok(), True),
        (["a.js", "--flag"], _ok(), True),
        (["--input-type=module", "-e", "1"], _ok(), True),
        (["-"], _ok(), False),
        (["--check"], _ok(), False),
        (["--expose-gc", "a.js"], _ok(), False),
        (["-e", "1", "--flag"], _ok(), False),
        (["--input-type=typescript", "-e", "1"], _ok(), False),
        (["-e", "1"], {}, False),
        (["-e", "1"], {"stdout": subprocess.PIPE}, False),
        (["-e", "1"], _ok(stdin=subprocess.PIPE), False),
        (["-e", "1"], _ok(shell=True), False),
        (["-e", "1"], _ok(input="str-without-text"), False),
        (["-e", "1"], _ok(env={"NODE_OPTIONS": "--x"}), False),
        (["-e", "1"], _ok(**no_console_creationflags()), True),
    ],
)
def test_eligible(tail, kwargs, expected, monkeypatch) -> None:
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    assert eligible(["node", *tail], kwargs) is expected


@pytest.mark.skipif(os.name != "nt", reason="STARTUPINFO is Windows only")
def test_startupinfo_that_passes_handles_is_not_eligible() -> None:
    with_handle, with_list = subprocess.STARTUPINFO(), subprocess.STARTUPINFO(lpAttributeList={"handle_list": [1]})
    with_handle.hStdInput = 1
    for info in (with_handle, with_list):
        assert not eligible(["node", "-e", "1"], _ok(startupinfo=info))
