"""dispatch.emit is none-scoped: the invoke client stamps the caller's cwd (else `--repo`) into its params so a
warm engine anchors a relative sizing_path on the caller's tree, never on its own cwd."""

import json

import pytest

from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ops.dispatch_emit import op

SIZING = "state/sizings/2026-12/x.yaml"


def _run(monkeypatch, tmp_path, op_name, params, extra=()):
    async def observe(msg, *, caller):
        return {"jsonrpc": "2.0", "id": 1, "result": msg["params"]}

    monkeypatch.setattr("coordinator_core.invoke.dispatch.dispatch_message", observe)
    out, err, code = _dispatch_argv([op_name, json.dumps(params), *extra], str(tmp_path), allow_warm=False)
    assert code == 0, err
    received = json.loads(out)
    return received.get("result", received)


def test_emit_stamps_caller_cwd_and_the_op_anchors_a_relative_sizing(tmp_path, monkeypatch):
    got = _run(monkeypatch, tmp_path, "dispatch.emit", {"sizing_path": SIZING})
    assert got["_caller_cwd"] == str(tmp_path)
    anchored = op._anchor_relative_paths(got)
    assert anchored["sizing_path"] == str(tmp_path / SIZING)


def test_emit_repo_flag_names_the_anchor(tmp_path, monkeypatch):
    (tmp_path / "other").mkdir()
    got = _run(monkeypatch, tmp_path, "dispatch.emit", {"sizing_path": SIZING}, ("--repo", "other"))
    assert got["_caller_cwd"] == str((tmp_path / "other").resolve())


def test_emit_keeps_a_caller_given_stamp(tmp_path, monkeypatch):
    got = _run(monkeypatch, tmp_path, "dispatch.emit", {"sizing_path": SIZING, "_caller_cwd": "Z:/given"})
    assert got["_caller_cwd"] == "Z:/given"


@pytest.mark.parametrize("root_key", ["target_root", "repo_root"])
def test_subdirectory_cwd_anchors_relative_sizing_on_the_given_root(tmp_path, monkeypatch, root_key):
    sub = tmp_path / "tools" / "proto"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    got = _run(monkeypatch, sub, "dispatch.emit", {"sizing_path": SIZING, root_key: str(tmp_path)})
    assert got["_caller_cwd"] == str(sub)
    anchored = op._anchor_relative_paths(got)
    assert anchored["sizing_path"] == str(tmp_path / SIZING)
    assert anchored["_caller_cwd"] == str(sub)


def test_request_root_outranks_a_subdirectory_cwd(tmp_path):
    sub = tmp_path / "sub"
    out = op._anchor_relative_paths({"sizing_path": SIZING, "_caller_cwd": str(sub)}, tmp_path)
    assert out["sizing_path"] == str(tmp_path / SIZING)


@pytest.mark.parametrize("key", ["from_sizing", "profile_dir"])
def test_relative_from_sizing_and_profile_dir_anchor_on_the_caller_cwd(tmp_path, monkeypatch, key):
    got = _run(monkeypatch, tmp_path, "dispatch.emit", {key: SIZING})
    assert op._anchor_relative_paths(got)[key] == str(tmp_path / SIZING)


@pytest.mark.parametrize("key", ["from_sizing", "profile_dir"])
def test_absolute_from_sizing_and_profile_dir_stay_as_given(tmp_path, key):
    absolute = str(tmp_path / "elsewhere" / "x.yaml")
    assert op._anchor_relative_paths({key: absolute, "_caller_cwd": str(tmp_path)})[key] == absolute


def test_recorded_verbatim_path_params_are_not_anchored(tmp_path):
    params = {"preamble_path": "p.md", "box_terms_path": "t.json", "_caller_cwd": str(tmp_path)}
    assert op._anchor_relative_paths(params) == params


@pytest.mark.parametrize("op_name", ["ping"])
def test_other_none_scoped_op_gets_no_stamp(tmp_path, monkeypatch, op_name):
    got = _run(monkeypatch, tmp_path, op_name, {})
    assert "_caller_cwd" not in got
