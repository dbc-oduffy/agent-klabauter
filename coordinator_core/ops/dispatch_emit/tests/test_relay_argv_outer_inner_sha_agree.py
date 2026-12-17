"""The workflow's outer params_sha256 and the engine's inner relay_argv stamp name the same bytes.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_relay_argv_outer_inner_sha_agree.py -q
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit import relay_argv

_FIXTURES = Path(__file__).parent / "fixtures"

_NASTY = {
    "target_root": "C:\\Users\\x\\repo",
    "path": "/Users/x/it's \"quoted\"",
    "unicode": "caf\u00e9 \u2028 \U0001f600 \x7f \x1f",
    "numbers": [1, 1.0, 2.5e-7, 2**60, -0.0, 1e21, 0.1],
    "nested": {"b": None, "a": [True, False, {"z": 1, "y": "\\n"}]},
    "chain_carry": {"id": "ask-20261210T111414-39a780", "owner": "run-1", "run_json_parent": "ask-1"},
}


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    return node


def _outer(params: dict) -> tuple[str, str]:
    """Return (sha, shell argument) exactly as the chain-emit hop computes them."""
    source = Path(des.__file__).read_text(encoding="utf-8")
    helpers = source[source.index("function _relayCodePointCmp"): source.index("function _relayPathNorm")]
    code = helpers + r"""
(async () => {
  const p = JSON.parse(require('fs').readFileSync(process.argv[1], 'utf8'));
  const sha = await _relayParamsSha(p);
  const text = JSON.stringify({ ...p, _relay_expect: { params_sha256: sha } });
  const arg = text.replace(/[\u007f-\uffff]/g, (ch) => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0')).replace(/'/g, '\\u0027');
  console.log(JSON.stringify({ sha, arg }));
})();
"""
    return code, ""


def _outer_run(params: dict, tmp_path: Path) -> dict:
    code, _ = _outer(params)
    src = tmp_path / "params.json"
    src.write_text(json.dumps(params), encoding="utf-8")
    out = subprocess.run([_node(), "-e", code, str(src)], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _inner_stamp(arg: str, cwd: Path) -> dict:
    stdout, stderr, code = _dispatch_argv(["ping", arg], str(cwd), allow_warm=False)
    assert code == 0, stderr + stdout
    return json.loads(stdout)["result"]["relay_argv"]


def _cases() -> list[tuple[str, dict]]:
    cases = [("nasty", _NASTY)]
    for path in sorted(_FIXTURES.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cases.append((path.name, data))
    return cases


@pytest.mark.parametrize("name,params", _cases(), ids=[c[0] for c in _cases()])
def test_outer_sha_equals_the_inner_stamp_and_the_python_hash(name, params, tmp_path):
    (tmp_path / ".git").mkdir()
    outer = _outer_run(params, tmp_path)
    stamp = _inner_stamp(outer["arg"], tmp_path)
    assert stamp["verdict"] == "MATCH"
    assert stamp["params_sha256"] == outer["sha"] == relay_argv.canonical_sha256(params)


def test_the_stamp_reports_the_hash_of_the_received_params_when_the_block_names_none(tmp_path):
    (tmp_path / ".git").mkdir()
    outer = _outer_run(_NASTY, tmp_path)
    received = json.loads(outer["arg"])
    received["_relay_expect"] = {}
    stamp = _inner_stamp(json.dumps(received), tmp_path)
    assert stamp["params_sha256"] == outer["sha"]


def test_an_altered_argument_is_refused_before_dispatch(tmp_path):
    (tmp_path / ".git").mkdir()
    outer = _outer_run(_NASTY, tmp_path)
    altered = json.loads(outer["arg"])
    altered["path"] = "elsewhere"
    stdout, stderr, code = _dispatch_argv(["ping", json.dumps(altered)], str(tmp_path), allow_warm=False)
    assert code != 0
    assert relay_argv.RELAY_ARGV_MISMATCH in stderr + stdout
