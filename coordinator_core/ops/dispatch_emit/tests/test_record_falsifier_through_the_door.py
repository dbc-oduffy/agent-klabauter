"""The record calls the run scripts print are accepted by dispatch, key check included."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ops.dispatch_emit import ask_compose, sizing_xs_mint
from coordinator_core.ops.dispatch_emit.engine_falsifier import OP_NAME, RECORD_FILE
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.spawns_process

RUN = "ask-20260101T000000-abc123"
_CALL = re.compile(re.escape(OP_NAME) + r" '(\{.*?\})'")
_HOW = "`python3 -m pytest test_missing.py`"
_FAILING = "def test_x():\n    assert False\n"


def _printed_calls() -> dict[str, str]:
    xs = _CALL.findall(sizing_xs_mint._failing_test_clause(RUN, "test_missing.py", True))
    assert len(xs) == 2, xs
    scripts = {
        author: _CALL.findall(ask_compose._record_falsifier_clause(RUN, "/repo", author))
        for author in ("sizing-scout", "exit-criterion-falsifier")
    }
    assert [len(found) for found in scripts.values()] == [1, 1], scripts
    return {**{author: found[0] for author, found in scripts.items()}, "xs_test": xs[0], "xs_none": xs[1]}


def _send(repo: Path, params: dict) -> dict:
    envelope = {"jsonrpc": "2.0", "id": 1, "method": OP_NAME, "params": params, "_origin_worktree": str(repo)}
    return asyncio.run(ipc.dispatch_message(envelope))


@pytest.mark.parametrize("place", ["sizing-scout", "exit-criterion-falsifier", "xs_test", "xs_none"])
def test_a_printed_record_call_is_accepted_and_written(tmp_path: Path, place: str) -> None:
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "test_missing.py").write_text(_FAILING, encoding="utf-8")
    text = _printed_calls()[place]
    params = json.loads(
        text.replace('"how":<JSON>', f'"how":{json.dumps(_HOW)}').replace("<JSON>", json.dumps("exit 0"))
    )
    assert ipc.undeclared_param_keys(OP_NAME, params) == []

    reply = _send(tmp_path, params)

    assert reply.get("result", {}).get("recorded") is True, reply
    [record] = tmp_path.rglob(RECORD_FILE)
    written = json.loads(record.read_text(encoding="utf-8"))
    assert {key: written[key] for key in params} == params


def test_dispatch_still_refuses_a_key_the_op_does_not_read(tmp_path: Path) -> None:
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True)
    reply = _send(tmp_path, {"run_id": RUN, "kind": "xs_none", "authored_by": "a", "reason": "r", "typo": 1})
    assert "typo" in reply["error"]["message"]
    assert not list(tmp_path.rglob(RECORD_FILE))


def test_the_command_line_reports_a_recorded_falsifier_as_no_failure(tmp_path: Path) -> None:
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "test_missing.py").write_text(_FAILING, encoding="utf-8")
    params = {"run_id": RUN, "kind": "xs_test", "authored_by": "a", "how": _HOW, "expected_when_true": "exit 0"}

    out, err, code = _dispatch_argv(
        [OP_NAME, json.dumps(params), "--repo", str(tmp_path)], str(tmp_path), allow_warm=False
    )

    assert code == 0 and "FAILED" not in err, err
    result = json.loads(out)["result"]
    assert result["recorded"] is True and result["falsifier_exit_code"] == 1
