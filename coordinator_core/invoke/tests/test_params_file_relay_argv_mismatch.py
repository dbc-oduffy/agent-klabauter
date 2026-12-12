"""coordinator-invoke refuses a relayed params file whose path or content differs from the composed one."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ops.dispatch_emit import relay_argv

_NAME = "defer-params-fecda3310fac.json"


def _message(stderr: str) -> str:
    payload = [ln for ln in stderr.splitlines() if ln.startswith("{")][-1]
    return json.loads(payload)["error"]["message"]


def _write(path: Path, params: dict, expect_file: str | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(relay_argv.expect_block(params, params_file=expect_file)), encoding="utf-8")


def _run(argv: list[str], cwd: Path):
    return _dispatch_argv(argv, str(cwd), allow_warm=False)


def test_matching_path_runs_and_stamps_the_reply(tmp_path: Path) -> None:
    path = tmp_path / "scratch" / "warp" / _NAME
    _write(path, {"a": 1}, path.as_posix())
    stdout, stderr, code = _run(["ping", "--params-file", str(path)], tmp_path)
    assert code == 0, stderr
    result = json.loads(stdout)["result"]
    assert result["relay_argv"]["verdict"] == "MATCH"
    assert result["relay_argv"]["params_file"] == path.as_posix()


def test_altered_path_is_refused_naming_both_and_never_dispatched(tmp_path: Path) -> None:
    real = tmp_path / "scratch" / "warp" / _NAME
    other = tmp_path / "scratch" / "warp" / "copy" / _NAME
    _write(real, {"a": 1}, real.as_posix())
    other.parent.mkdir(parents=True)
    other.write_text(real.read_text(encoding="utf-8"), encoding="utf-8")
    stdout, stderr, code = _run(["ping", "--params-file", str(other)], tmp_path)
    assert code == 1
    assert stdout == ""
    message = _message(stderr)
    assert "relay-argv-mismatch" in message
    assert relay_argv.normalise_path(str(real), tmp_path) in message
    assert relay_argv.normalise_path(str(other), tmp_path) in message
    assert "relay_argv" not in stdout


def test_altered_inline_json_is_refused(tmp_path: Path) -> None:
    params = relay_argv.expect_block({"a": 1})
    params["a"] = 2
    stdout, stderr, code = _run(["ping", json.dumps(params)], tmp_path)
    assert code == 1 and stdout == ""
    assert "relay-argv-mismatch" in _message(stderr)


def test_untouched_inline_json_passes(tmp_path: Path) -> None:
    stdout, stderr, code = _run(["ping", json.dumps(relay_argv.expect_block({"a": 1}))], tmp_path)
    assert code == 0, stderr
    assert json.loads(stdout)["result"]["relay_argv"]["verdict"] == "MATCH"


def test_legacy_params_without_expect_block_are_not_verified(tmp_path: Path) -> None:
    path = tmp_path / "p.json"
    path.write_text("{}", encoding="utf-8")
    stdout, stderr, code = _run(["ping", "--params-file", str(path)], tmp_path)
    assert code == 0, stderr
    assert "relay_argv" not in json.loads(stdout)["result"]


def test_enoent_with_a_twin_names_expected_and_received(tmp_path: Path) -> None:
    real = tmp_path / "scratch" / "warp" / _NAME
    _write(real, {"a": 1}, real.as_posix())
    typo = tmp_path.parent / (tmp_path.name + "x") / "scratch" / "warp" / _NAME
    stdout, stderr, code = _run(["ping", "--params-file", str(typo), "--repo", str(tmp_path)], tmp_path)
    assert code == 1 and stdout == ""
    message = _message(stderr)
    assert "relay-argv-mismatch" in message
    assert f"expected: {real.resolve().as_posix()}" in message
    assert f"received: {typo}" in message


def test_enoent_without_a_twin_names_unknown_expected(tmp_path: Path) -> None:
    typo = tmp_path / "nowhere" / _NAME
    _, stderr, code = _run(["ping", "--params-file", str(typo)], tmp_path)
    assert code == 1
    message = _message(stderr)
    assert "relay-argv-mismatch" in message
    assert "expected: unknown" in message and f"received: {typo}" in message


def test_enoent_for_another_basename_keeps_the_existing_message(tmp_path: Path) -> None:
    _, stderr, code = _run(["ping", "--params-file", str(tmp_path / "x" / "params.json")], tmp_path)
    assert code == 1
    assert _message(stderr).startswith("Cannot read --params-file")
