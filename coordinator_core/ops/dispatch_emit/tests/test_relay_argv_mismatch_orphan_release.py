"""A launcher that halts relay-argv-mismatch releases the child run it minted: no live token, no claim marker.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_relay_argv_mismatch_orphan_release.py -q
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit import live_run_index, release_run_token, run_token
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

_REPO = Path(__file__).resolve().parents[4]
_ASK = "ask-20261114T192247-8a366b"
_ASK_PATH = f"/r/scratch/warp/{_ASK}.workflow.mjs"
_CHILD = "warp-2026-12-10-f1e767-20261210T115030-61ee31"
_SIZING = "state/sizings/s.yaml"
_WRITES = ["coordinator_core/a.py", "coordinator_core/b.py"]

# One stand-in plays both relay legs: `emit` mints the child the way the engine does and answers a mismatched stamp;
# `release` runs the real dispatch.release_run_token handler.
_ENGINE_STANDIN = '''
import json, sys
from pathlib import Path

mode, root, arg = sys.argv[1:4]
root = Path(root)

if mode == "emit":
    from coordinator_core.ops.dispatch_emit import live_run_index, run_token
    child, writes = arg.split("|", 1)
    run_token.mint(root, child, f"scratch/warp/{child}.workflow.mjs", session_id="s1", sizing_rel="state/sizings/s.yaml")
    live_run_index.add(root, child, 1.0)
    held = live_run_index.claim(root, child, json.loads(writes))
    print(json.dumps({"claim": held}))
else:
    from coordinator_core.ops.dispatch_emit import release_run_token
    print(json.dumps(release_run_token._handler({"run_id": arg}, repo_root=root)))
'''

_STUB_PRELUDE = r"""const { spawnSync } = require('child_process');
const MODE = process.env.RELAY_MODE;
const calls = [];
const releases = [];
function _engine(mode, arg) {
  const r = spawnSync(process.env.RELAY_PY, [process.env.RELAY_HELPER, mode, process.env.RELAY_ROOT, arg], {
    encoding: 'utf8', env: { ...process.env, PYTHONPATH: process.env.RELAY_REPO },
  });
  if (r.status !== 0) throw new Error('engine stand-in failed: ' + r.stderr);
  return JSON.parse(r.stdout);
}
const _mintChild = (child) => _engine('emit', child + '|' + process.env.RELAY_WRITES);
const _releaseCall = (prompt) => {
  const m = /release_run_token '(\{[^']*\})'/.exec(prompt);
  if (!m) return null;
  releases.push(JSON.parse(m[1]).run_id);
  if (MODE === 'release-throws') throw new Error('relay agent died');
  if (MODE === 'release-denied') return { ok: false, error: 'denied' };
  return _engine('release', JSON.parse(m[1]).run_id);
};
"""


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    return node


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "agent-klabauter"
    (root / ".git").mkdir(parents=True)
    return root


def _run(code: str, root: Path, tmp_path: Path, mode: str) -> dict:
    helper = tmp_path / "engine_standin.py"
    helper.write_text(_ENGINE_STANDIN, encoding="utf-8")
    env = {
        **os.environ, "RELAY_MODE": mode, "RELAY_PY": sys.executable, "RELAY_HELPER": str(helper),
        "RELAY_ROOT": str(root), "RELAY_REPO": str(_REPO), "RELAY_WRITES": json.dumps(_WRITES),
    }
    out = subprocess.run([_node(), "-e", code], capture_output=True, text=True, timeout=60, env=env,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _run_deferred(tmp_path: Path, mode: str, child: str = _CHILD) -> tuple[dict, Path]:
    root = _repo(tmp_path)
    body = des.write_deferred_script(root, {"ask": "build it"}).read_text(encoding="utf-8").replace(
        "export const meta", "const meta", 1)
    stub = (
        _STUB_PRELUDE
        + "const agent = async (prompt) => {\n"
        "  const rel = _releaseCall(prompt);\n"
        "  if (rel !== null) return rel;\n"
        "  calls.push(prompt);\n"
        f"  if ({json.dumps(child)} !== '') _mintChild({json.dumps(child)});\n"
        f"  return {{ path: '/r/scratch/warp/{child or 'x'}.workflow.mjs', run_id: {json.dumps(child)}, fire_args: {{}},"
        " relay_argv: { verdict: 'MATCH', params_file: '/elsewhere/other.json' } };\n"
        "};\n"
    )
    code = stub + "(async () => {\n" + body + "\n})().then((result) => console.log(JSON.stringify({ result, calls, releases })));\n"
    return _run(code, root, tmp_path, mode), root


def _run_chain(tmp_path: Path, mode: str, minted: str, path_run: str | None = None) -> tuple[dict, Path]:
    root = _repo(tmp_path)
    values = des._chain_follow_values()
    values["__RUN_SCRIPT_SUFFIX__"] = json.dumps(".workflow.mjs")
    chain_js = re.sub("|".join(values), lambda m: values[m.group(0)], des._EMIT_RELAY_JS + des._CHAIN_FOLLOW_JS)
    first = {"ok": True, "result": {CHAIN_HANDOFF_KEY: {"ask_brief": "next"}}}
    stub = (
        _STUB_PRELUDE
        + "const agent = async (prompt) => {\n"
        "  const rel = _releaseCall(prompt);\n"
        "  if (rel !== null) return rel;\n"
        "  calls.push(prompt);\n"
        f"  _mintChild({json.dumps(minted)});\n"
        f"  return {{ path: '/r/scratch/warp/{path_run or minted}.workflow.mjs', run_id: {json.dumps(minted)}, fire_args: {{}},"
        " relay_argv: { verdict: 'MATCH', params_sha256: 'not-the-hash' } };\n"
        "};\n"
    )
    code = (
        "const RUN_SCRIPT_SUFFIX = '.workflow.mjs';\n"
        f"const REPO_ROOT = {json.dumps(root.as_posix())};\n"
        f"const ASK_RUN_ID = {json.dumps(_ASK)};\n"
        f"const ASK_SCRIPT_PATH = {json.dumps(_ASK_PATH)};\n"
        f"const first = {json.dumps(first)};\n"
        "const _normPath = (p) => p;\n"
        "const _startLoop = async (p) => ({ ok: true, result: { done: true } });\n"
        + stub
        + "(async () => {\n" + chain_js + "\n})().then((result) => console.log(JSON.stringify({ result, calls, releases })));\n"
    )
    return _run(code, root, tmp_path, mode), root


def _markers(root: Path, run_id: str) -> int:
    return live_run_index.release(root, run_id)


def test_the_launcher_names_the_registered_release_op() -> None:
    assert f"const RELEASE_OP = '{release_run_token.OP_NAME}';" in des._EMIT_RELAY_JS


def test_first_emit_mismatch_releases_the_minted_child(tmp_path: Path) -> None:
    out, root = _run_deferred(tmp_path, "same")
    result = out["result"]
    assert result["status"] == "relay-argv-mismatch"
    assert result["released_child"] == {"run_id": _CHILD, "released": True}
    assert out["releases"] == [_CHILD]
    assert run_token.is_live(root, _CHILD) is False
    assert _markers(root, _CHILD) == 0


def test_chain_emit_mismatch_releases_the_minted_child(tmp_path: Path) -> None:
    out, root = _run_chain(tmp_path, "same", _CHILD)
    result = out["result"]
    assert result["status"] == "relay-argv-mismatch"
    assert result["halted_by"]["halted"] == result["error"]
    assert result["released_child"] == {"run_id": _CHILD, "released": True}
    assert run_token.is_live(root, _CHILD) is False
    assert _markers(root, _CHILD) == 0


def test_the_child_was_live_with_markers_before_the_release(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    helper = tmp_path / "engine_standin.py"
    helper.write_text(_ENGINE_STANDIN, encoding="utf-8")
    subprocess.run([sys.executable, str(helper), "emit", str(root), _CHILD + "|" + json.dumps(_WRITES)],
                   check=True, capture_output=True, env={**os.environ, "PYTHONPATH": str(_REPO)},
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert run_token.is_live(root, _CHILD) is True
    assert _markers(root, _CHILD) == len(_WRITES)


def test_a_reply_without_a_valid_run_id_attempts_no_release(tmp_path: Path) -> None:
    out, _ = _run_deferred(tmp_path, "same", child="")
    assert out["result"]["status"] == "relay-argv-mismatch"
    assert out["result"]["released_child"]["released"] is False
    assert out["releases"] == []


def test_a_chain_relay_that_copied_the_asks_own_run_id_releases_nothing(tmp_path: Path) -> None:
    out, root = _run_chain(tmp_path, "same", _ASK, path_run=_ASK)
    assert out["result"]["status"] == "relay-argv-mismatch"
    assert out["result"]["released_child"]["released"] is False
    assert out["releases"] == []


@pytest.mark.parametrize("mode", ["release-throws", "release-denied"])
def test_a_failed_release_is_recorded_and_never_masks_the_halt(tmp_path: Path, mode: str) -> None:
    out, root = _run_deferred(tmp_path, mode)
    result = out["result"]
    assert result["status"] == "relay-argv-mismatch"
    assert result["halted_by"]["halted"] == result["error"]
    released = result["released_child"]
    assert released["run_id"] == _CHILD and released["released"] is False
    assert released["error"].strip(), released
    assert run_token.is_live(root, _CHILD) is True
