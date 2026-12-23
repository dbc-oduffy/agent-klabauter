"""`door_serve_parse` and `door_serve_answer`: the `hook-run --serve` line format, both ways."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

_DOOR_DIR = Path(__file__).resolve().parents[1]
_STDIN_MAX = 1024 * 1024
_LINE_MAX = 8 * _STDIN_MAX

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(scope="module")
def serve_lines(tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("serve-lines")
    exe = out_dir / ("selftest.exe" if os.name == "nt" else "selftest")
    sources = [str(_DOOR_DIR / "door_core_selftest.c"), str(_DOOR_DIR / "door_core.c")]
    if os.name == "nt":
        from coordinator_core.warm.door import build

        kind, compiler = build._find_compiler(None)
        if kind == "clang":
            cmd = [compiler, "-O1", f"-I{_DOOR_DIR}", "-o", str(exe), *sources, "-ladvapi32", "-lshell32"]
        else:
            cmd = [compiler, "/nologo", "/O2", f"/I{_DOOR_DIR}", f"/Fe:{exe}", *sources,
                   "/link", "Advapi32.lib", "Shell32.lib"]
    else:
        compiler = next((found for name in ("cc", "clang", "gcc") if (found := shutil.which(name))), None)
        assert compiler, "no C compiler"
        cmd = [compiler, "-O2", "-std=c11", "-o", str(exe), *sources]
    built = subprocess.run(cmd, capture_output=True, text=True, timeout=240, cwd=str(out_dir),
                           **no_console_creationflags())
    assert built.returncode == 0, built.stdout + built.stderr

    def run(*lines: bytes) -> list[bytes]:
        proc = subprocess.run([str(exe), "--serve-lines"], input=b"\n".join(lines), capture_output=True,
                              timeout=60, **no_console_creationflags())
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.split(b"\n")[:-1]

    return run


def _fields(printed: bytes) -> dict:
    assert printed.startswith(b"ok "), printed
    fields: dict = {"arg": [], "env": []}
    for token in printed.decode("utf-8")[3:].split(" "):
        key, _, value = token.partition("=")
        if key == "arg":
            fields["arg"].append(bytes.fromhex(value).decode("utf-8"))
        elif key == "name":
            fields["env"].append([bytes.fromhex(value).decode("utf-8"), None])
        elif key == "value":
            fields["env"][-1][1] = bytes.fromhex(value).decode("utf-8")
        elif key in ("stdin", "cwd"):
            fields[key] = bytes.fromhex(value).decode("utf-8")
        else:
            fields[key] = value
    return fields


def test_minimal_request_gets_the_documented_defaults(serve_lines) -> None:
    printed, answer = serve_lines(b'{"id":7,"args":[]}')
    fields = _fields(printed)
    assert (fields["id"], fields["argc"], fields["argv_end"]) == ("7", "0", "1")
    assert (fields["stdin"], fields["has_env"], fields["env"]) == ("", "0", [])
    assert "cwd" not in fields
    assert answer == b'{"id":7,"code":0,"out":"","err":""}'


@pytest.mark.parametrize("ascii_only", [True, False])
def test_every_field_survives_escapes_and_non_ascii_text_both_ways(serve_lines, ascii_only) -> None:
    text = 'a"b\\c/\b\f\n\r\t\x01\x7f é 漢 \U0001f600 \uffff'
    request = {"stdin": text, "args": [f"arg{i} {text}" for i in range(20)], "id": "x",
               "env": {"A": "1", "PÄTH": text, "EMPTY": ""}, "cwd": "/tmp/é", "other": [None, {"k": [1.5e3, True]}]}
    printed, answer = serve_lines(json.dumps(request, ensure_ascii=ascii_only).encode())
    fields = _fields(printed)
    assert fields["arg"] == request["args"]
    assert fields["stdin"] == text
    assert fields["env"] == [list(pair) for pair in request["env"].items()]
    assert fields["has_env"] == "1"
    assert fields["cwd"] == "/tmp/é"
    assert json.loads(answer) == {"id": "x", "code": 20, "out": text, "err": "/tmp/é"}


def test_an_empty_env_object_is_not_an_absent_one(serve_lines) -> None:
    assert _fields(serve_lines(b'{"id":1,"args":[],"env":{}}')[0])["has_env"] == "1"


@pytest.mark.parametrize("raw_id", ["0", "-0", "12", "1.50", "1E+2", "123456789012345678901234567890",
                                    '""', '"a b"', '"\\u0041\\n"', '"é"'])
def test_the_id_is_copied_as_written(serve_lines, raw_id) -> None:
    printed, answer = serve_lines(f' {{ "id" : {raw_id} , "args" : [ "a" , "b" ] }} \r\n'.encode())
    assert printed.startswith(f"ok id={raw_id} argc=2 ".encode())
    assert answer.startswith(f'{{"id":{raw_id},"code":2,'.encode())


_REJECTED = [
    (b"", "not a JSON object", "-"),
    (b"[]", "not a JSON object", "-"),
    (b"{}", "missing id", "-"),
    (b'{"args":[]}', "missing id", "-"),
    (b'{"id":1}', "missing args", "1"),
    (b'{"id":null,"args":[]}', "id is not a number or string", "-"),
    (b'{"id":01,"args":[]}', "id is not a number or string", "-"),
    (b'{"id":1x,"args":[]}', "id is not a number or string", "-"),
    (b'{"id":-,"args":[]}', "id is not a number or string", "-"),
    (b'{"id":[1],"args":[]}', "id is not a number or string", "-"),
    (b'{"id":1,"args":"a"}', "args is not an array of strings", "1"),
    (b'{"id":1,"args":[1]}', "args is not an array of strings", "1"),
    (b'{"id":1,"args":["a",null]}', "args is not an array of strings", "1"),
    (b'{"id":1,"args":["a",]}', None, "1"),
    (b'{"id":1,"args":["a"', "malformed JSON", "1"),
    (b'{"id":1,"args":["a" "b"]}', "malformed JSON", "1"),
    (b'{"id":1,"args":["a', "unterminated string", "1"),
    (b'{"id":1,"args":["a\\', "unterminated string", "1"),
    (b'{"id":1,"args":[],"stdin":null}', "stdin is not a string", "1"),
    (b'{"id":1,"args":[],"cwd":null}', "cwd is not a string", "1"),
    (b'{"id":1,"args":[],"env":null}', "env is not an object of strings", "1"),
    (b'{"id":1,"args":[],"env":{"A":1}}', "env is not an object of strings", "1"),
    (b'{"id":1,"args":[],"env":{"A"}}', "malformed JSON", "1"),
    (b'{"id":1,"args":[],"env":{"A":"1",}}', None, "1"),
    (b'{"id":1,"args":[]} x', "bytes after the request", "1"),
    (b'{"id":1,"args":[]}{}', "bytes after the request", "1"),
    (b'{"id":1,"args":[],}', None, "1"),
    (b'{"id":1 "args":[]}', "malformed JSON", "1"),
    (b'{"id":1,"id":2,"args":[]}', "duplicate field", "1"),
    (b'{"id":1,"args":[],"\\u0061rgs":[]}', "duplicate field", "1"),
    (b'{"id":1,"args":["a\\u0000b"]}', "NUL in a string", "1"),
    (b'{"id":1,"args":[],"stdin":"\\u0000"}', "NUL in a string", "1"),
    (b'{"id":1,"args":[],"env":{"\\u0000":""}}', "NUL in a string", "1"),
    (b'{"id":1,"args":["\\ud800"]}', "bad escape or control character in a string", "1"),
    (b'{"id":1,"args":["\\udc00\\ud800"]}', "bad escape or control character in a string", "1"),
    (b'{"id":1,"args":["\\ud800\\u0041"]}', "bad escape or control character in a string", "1"),
    (b'{"id":1,"args":["\\u00g0"]}', "bad escape or control character in a string", "1"),
    (b'{"id":1,"args":["\\x41"]}', "bad escape or control character in a string", "1"),
    (b'{"id":1,"args":["a\tb"]}', "bad escape or control character in a string", "1"),
    (b'{"id":1,"args":["\xff"]}', "invalid UTF-8", "1"),
    (b'{"id":1,"args":["\xc0\x80"]}', "invalid UTF-8", "1"),
    (b'{"id":1,"args":["\xed\xa0\x80"]}', "invalid UTF-8", "1"),
    (b'{"id":1,"args":["\xf4\x90\x80\x80"]}', "invalid UTF-8", "1"),
    (b'{"id":1,"args":["\xe6\xbc"]}', "invalid UTF-8", "1"),
    (b'{"id":1,"args":[],"x":{"y":[}]}}', "malformed JSON", "1"),
    (b'{"id":1,"args":[],"x":tru}', "malformed JSON", "1"),
    (b'{"id":1,"args":[],"x":' + b"[" * 5000 + b"]" * 5000 + b"}", "nested too deeply", "1"),
    (b'\xef\xbb\xbf{"id":1,"args":[]}', "not a JSON object", "-"),
]


@pytest.mark.parametrize("line, reason, raw_id", _REJECTED, ids=range(len(_REJECTED)))
def test_an_invalid_line_is_rejected_with_its_reason(serve_lines, line, reason, raw_id) -> None:
    printed = serve_lines(line + b"\n")
    assert len(printed) == 1 and printed[0].startswith(b"bad "), printed
    why, _, got_id = printed[0][4:].decode().partition("|")
    assert why and got_id == raw_id
    assert reason is None or why == reason


def test_a_rejected_line_does_not_affect_the_next(serve_lines) -> None:
    printed = serve_lines(b'{"id":1,"args":["a",', b'{"id":2,"args":["b"]}')
    assert printed[0].startswith(b"bad ") and printed[1].startswith(b"ok id=2 ")


def test_a_fully_escaped_oversized_stdin_still_parses(serve_lines) -> None:
    line = b'{"id":1,"args":[],"stdin":"' + b"\\u0061" * (_STDIN_MAX + 1) + b'"}'
    assert _fields(serve_lines(line)[0])["stdin_len"] == str(_STDIN_MAX + 1)


def test_a_line_over_the_cap_is_rejected(serve_lines) -> None:
    head, tail = b'{"id":1,"args":[],"stdin":"', b'"}'
    fits = head + b"a" * (_LINE_MAX - len(head) - len(tail)) + tail
    printed = serve_lines(fits, fits.replace(b'":"a', b'":"aa', 1))
    assert printed[0].startswith(b"ok ")
    assert printed[1] == b"bad line too long|-"


def test_an_answer_replaces_each_byte_that_is_not_utf8(serve_lines) -> None:
    cases = [b"fine", b"ab\xffcd", b"\xe6\xbc", b"\xc3\xa9\xed\xa0\x80\xf0\x9f\x98\x80", b"\xc0\x80", b"\xff"]
    wanted = ["fine", "ab\ufffdcd", "\ufffd" * 2, "\u00e9" + "\ufffd" * 3 + "\U0001f600", "\ufffd" * 2, "\ufffd"]
    printed = [line for line in serve_lines(*(b"!" + case for case in cases)) if line]
    assert [line[:17] for line in printed] == [b'answer 1 keep{"id'] * len(cases)
    assert [json.loads(line[13:].decode("utf-8"))["out"] for line in printed] == wanted
