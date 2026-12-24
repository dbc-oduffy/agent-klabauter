"""`door_hook_merge` on the shared vectors, and the byte-exact reply fields both ways."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

import pytest

from coordinator_core.win_portability import no_console_creationflags

_DOOR_DIR = Path(__file__).resolve().parents[1]
_VECTORS = json.loads((Path(__file__).parent / "guard_merge_vectors.json").read_text(encoding="utf-8"))

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(scope="module")
def selftest(tmp_path_factory: pytest.TempPathFactory) -> "Callable[[str, bytes], list[str]]":
    out_dir = tmp_path_factory.mktemp("guard-merge")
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

    def run(mode: str, data: bytes) -> list[str]:
        proc = subprocess.run([str(exe), mode], input=data, capture_output=True, timeout=60,
                              **no_console_creationflags())
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.decode("utf-8").split()

    return run


def _bytes(part: dict, name: str) -> bytes:
    exact = part.get(name + "_b64")
    return base64.b64decode(exact) if exact is not None else part[name].encode("utf-8")


def _unhex(text: str) -> bytes:
    return b"" if text == "-" else bytes.fromhex(text)


@pytest.mark.parametrize("vector", _VECTORS, ids=[v["name"] for v in _VECTORS])
def test_the_merge_gives_the_vectors_bytes(selftest, vector) -> None:
    lines = [vector["event"]]
    for part in vector["parts"]:
        lines.append(" ".join(
            [str(part["code"]), *(_bytes(part, name).hex() or "-" for name in ("stdout", "stderr"))]
        ))
    code, out, err = selftest("--merge", ("\n".join(lines) + "\n").encode("utf-8"))
    want = vector["expected"]
    assert (int(code), _unhex(out), _unhex(err)) == (want["code"], _bytes(want, "stdout"), _bytes(want, "stderr"))


def _envelope(**result) -> bytes:
    body = {"state": "done", "exit_code": 2, "stdout": "text-out", "stderr": "text-err", **result}
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": body}).encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@pytest.mark.parametrize("data", [b"", b"\xff", b"\x00\xff", b"ab\x80", bytes(range(256)) * 3])
def test_base64_fields_win_over_the_text_fields(selftest, data) -> None:
    reply = _envelope(stdout_b64=_b64(data), stderr_b64=_b64(data[::-1]))
    status, queued, code, out, err = selftest("--envelope", reply)
    assert (status, queued, code, _unhex(out), _unhex(err)) == ("ok", "0", "2", data, data[::-1])


def test_base64_fields_also_win_when_they_come_first(selftest) -> None:
    reply = (b'{"result":{"stdout_b64":"eHk=","state":"done","exit_code":0,'
             b'"stdout":"text","stderr":"kept"}}')
    assert selftest("--envelope", reply) == ["ok", "0", "0", b"xy".hex(), b"kept".hex()]


@pytest.mark.parametrize("bad", ["a", "ab=", "a===", "ab=c", "ab!d", "====", "YQ==YQ=="])
def test_bad_base64_makes_the_envelope_invalid(selftest, bad) -> None:
    assert selftest("--envelope", _envelope(stdout_b64=bad)) == ["invalid"]
    assert selftest("--envelope", _envelope(stderr_b64=bad)) == ["invalid"]


@pytest.mark.parametrize("value, read", [(True, "1"), (False, "0"), (None, "0"), ("true", "0")])
def test_queued_is_read_only_when_true(selftest, value, read) -> None:
    assert selftest("--envelope", _envelope(queued=value))[:2] == ["ok", read]


def _answer(selftest, data: bytes) -> dict:
    status, *rest = selftest("--serve-lines", b"!" + data)
    assert status == "answer"
    printed = " ".join(rest)
    return json.loads(printed[printed.index("{"):])


def test_a_serve_answer_carries_the_exact_bytes_of_a_stream_that_is_not_utf8(selftest) -> None:
    data = b"a\xffb\x80"
    answer = _answer(selftest, data)
    assert answer["out"] == "a\ufffdb\ufffd"
    assert base64.b64decode(answer["out_b64"]) == data
    assert "err_b64" not in answer


def test_a_serve_answer_in_utf8_keeps_its_bytes(selftest) -> None:
    assert set(_answer(selftest, "fine-\u00e9".encode("utf-8"))) == {"id", "code", "out", "err"}
