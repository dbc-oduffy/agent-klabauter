"""Tests for relay_argv: canonical hashing, expect block, verify and missing_message."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import relay_argv as ra

FIXTURE_PARAMS = {"b": {"z": 1, "a": [1.5, 2, "\u00e9", "x\x7fy"]}, "a": "\u65e5\u672c", "n": None, "t": True}
FIXTURE_CANONICAL = '{"a":"\\u65e5\\u672c","b":{"a":[1.5,2,"\\u00e9","x\\u007fy"],"z":1},"n":null,"t":true}'
FIXTURE_SHA = "7ba2a6047f01cd93fafd118aedde2f1bac1285956c23600409d6b23b94a1f39a"


def test_constants():
    assert ra.RELAY_ARGV_MISMATCH == "relay-argv-mismatch"
    assert ra.EXPECT_KEY == "_relay_expect"


def test_canonical_sha_fixture_vector_for_js_twin():
    assert ra.canonical_sha256(FIXTURE_PARAMS) == FIXTURE_SHA
    text = json.dumps(FIXTURE_PARAMS, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert text == FIXTURE_CANONICAL


def test_canonical_sha_ignores_key_order_and_expect_key():
    a = {"x": 1, "y": 2}
    b = {"y": 2, "x": 1, ra.EXPECT_KEY: {"params_sha256": "junk"}}
    assert ra.canonical_sha256(a) == ra.canonical_sha256(b)


def test_canonical_sha_non_json_values_match_write_and_read():
    params = {"p": Path("/a/b"), "d": datetime.date(2026, 1, 2)}
    written = json.dumps(params, default=str)
    assert ra.canonical_sha256(params) == ra.canonical_sha256(json.loads(written))


def test_expect_block_shape():
    out = ra.expect_block({"k": 1}, params_file="/x/y.json")
    assert out["k"] == 1
    assert out[ra.EXPECT_KEY] == {"params_sha256": ra.canonical_sha256({"k": 1}), "params_file": "/x/y.json"}
    assert "params_file" not in ra.expect_block({"k": 1})[ra.EXPECT_KEY]


def test_verify_match(tmp_path):
    f = tmp_path / "p.json"
    params = ra.expect_block({"k": 1}, params_file=f.as_posix())
    assert ra.verify(params, f.as_posix(), tmp_path) is None


def test_verify_altered_path_refused(tmp_path):
    f = tmp_path / "agent-klabauter" / "p.json"
    typo = tmp_path / "project-makina" / "p.json"
    params = ra.expect_block({"k": 1}, params_file=f.as_posix())
    msg = ra.verify(params, typo.as_posix(), tmp_path)
    assert msg is not None
    assert msg.startswith("relay-argv-mismatch: expected ")
    assert f.resolve().as_posix() in msg and typo.resolve().as_posix() in msg


def test_verify_relative_received_resolves_against_cwd(tmp_path):
    f = tmp_path / "p.json"
    params = ra.expect_block({"k": 1}, params_file=f.as_posix())
    assert ra.verify(params, "p.json", tmp_path) is None


def test_verify_altered_inline_json_refused(tmp_path):
    params = ra.expect_block({"k": 1})
    params["k"] = 2
    msg = ra.verify(params, None, tmp_path)
    assert msg is not None and msg.startswith("relay-argv-mismatch")


def test_verify_inline_json_intact_passes(tmp_path):
    assert ra.verify(ra.expect_block({"k": 1}), None, tmp_path) is None


def test_verify_params_file_expected_but_inline_is_mismatch(tmp_path):
    params = ra.expect_block({"k": 1}, params_file=(tmp_path / "p.json").as_posix())
    msg = ra.verify(params, None, tmp_path)
    assert msg is not None and msg.startswith("relay-argv-mismatch")


def test_verify_missing_expect_block_not_verified(tmp_path):
    assert ra.verify({"k": 1}, "/anything.json", tmp_path) is None


def test_verify_params_altered_with_same_path_refused(tmp_path):
    f = tmp_path / "p.json"
    params = ra.expect_block({"k": 1}, params_file=f.as_posix())
    params["k"] = 99
    assert ra.verify(params, f.as_posix(), tmp_path) is not None


def test_normalise_backslash_and_drive_letter_case(tmp_path):
    tail = ["d", "x", "p.json"]
    a = ra.normalise_path("C" + ":\\" + "\\".join(tail), tmp_path)
    b = ra.normalise_path("c" + ":/" + "/".join(tail), tmp_path)
    assert a == b
    assert ra.normalise_path("D" + ":/q", tmp_path) == ra.normalise_path("d" + ":/q", tmp_path)


def test_missing_message_names_both():
    msg = ra.missing_message("/typo/p.json", "/real/p.json")
    assert "relay-argv-mismatch" in msg and "expected: /real/p.json" in msg and "received: /typo/p.json" in msg


def test_missing_message_unknown_expected():
    msg = ra.missing_message("/typo/p.json", None)
    assert "expected: unknown" in msg and "received: /typo/p.json" in msg


NUMBER_PARAMS = {"a": 2.5e-7, "b": 1.0, "c": 9007199254740993, "d": 1e21, "e": 1e20, "f": -0.0, "g": 123456.789, "h": 1.5e-5}


def test_numbers_hash_as_javascript_prints_them():
    expected = '{"a":2.5e-7,"b":1,"c":9007199254740992,"d":1e+21,"e":100000000000000000000,"f":0,"g":123456.789,"h":0.000015}'
    assert ra._canon(NUMBER_PARAMS) == expected


def test_numbers_agree_with_the_js_twin():
    import shutil
    import subprocess

    import pytest

    from coordinator_core.ops.dispatch_emit import deferred_emit_script as des

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    js = des._EMIT_RELAY_JS
    start = js.index("function _relayCodePointCmp")
    end = js.index("function _relayPathNorm")
    code = (
        js[start:end]
        + "\n_relayParamsSha(JSON.parse(process.argv[1])).then((h) => console.log(h));\n"
    )
    payload = '{"a":2.5e-7,"b":1.0,"c":9007199254740993,"d":1e21,"e":1e20,"f":-0.0,"g":123456.789,"h":1.5e-5}'
    out = subprocess.run([node, "-e", code, payload], capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == ra.canonical_sha256(json.loads(payload))


def test_hash_needs_no_webcrypto_at_the_workflow_runtime():
    import shutil
    import subprocess

    import pytest

    from coordinator_core.ops.dispatch_emit import deferred_emit_script as des

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    js = des._EMIT_RELAY_JS
    start = js.index("function _relayCodePointCmp")
    end = js.index("function _relayPathNorm")
    code = (
        "Object.defineProperty(globalThis, 'crypto', { value: undefined, configurable: true });\n"
        + js[start:end]
        + "\n_relayParamsSha(JSON.parse(process.argv[1])).then((h) => console.log(h));\n"
    )
    payload = '{"k":"caf\u00e9 \u4e2d \U0001f600","n":[1,2.5,null,true],"_relay_expect":{"x":1}}'
    out = subprocess.run([node, "-e", code, payload], capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    expected = json.loads(payload)
    expected.pop("_relay_expect")
    assert out.stdout.strip() == ra.canonical_sha256(expected)
