"""Every mutating op refuses a param key it does not accept, before its handler runs.

A new mutating op fails here until it has a strict params_schema or an entry in contract/op_params.
"""
from __future__ import annotations

import asyncio
import importlib
import re
from pathlib import Path

import pytest

import coordinator_core.ipc as ipc
from coordinator_core import op_budget_suspension
from coordinator_core.authz import classification
from coordinator_core.contract import op_params, param_census

_UNKNOWN = "zz_unknown_param"
_PLANTED = "zz.planted_mutating"
_SHARDS = ("dispatch", "fleet", "planning", "core_a", "core_b", "hooks")

# Keys the static census attributes to params but the handler reads from the unwrapped payload.
_CENSUS_FALSE_READS = {
    "hooks.agent_postuse_dispatch": {"tool_input", "tool_response"},
    "hooks.postuse_agent_dispatch": {"tool_input", "tool_response"},
    "hooks.enforce_agent_dispatch_mode": {"cwd", "permission_mode", "session_id", "tool_input"},
    # terminal_commit sends a hook event of its own through reentrant_dispatch.
    "dispatch.terminal_commit": {"tool_name"},
}


@pytest.fixture(scope="module")
def handlers():
    return param_census.mutating_handlers()


def _dispatch(method, params):
    return asyncio.run(
        ipc.dispatch_message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    )


def _is_strict(schema) -> bool:
    return (
        isinstance(schema, dict)
        and isinstance(schema.get("properties"), dict)
        and schema.get("additionalProperties") is False
    )


def _undeclared_ops(names) -> list:
    return sorted(
        f"{op}: add it to coordinator_core/contract/op_params/{_shard_of(op)}.py"
        for op in names
        if not _is_strict(ipc._PARAMS_SCHEMA.get(op)) and op_params.declared_param_keys(op) is None
    )


def _classify_planted(monkeypatch, op_class) -> None:
    monkeypatch.setattr(
        classification,
        "OP_CLASSIFICATION",
        {**classification.OP_CLASSIFICATION, _PLANTED: op_class},
    )


def _shard_of(op: str) -> str:
    family = op.split(".", 1)[0]
    return op_params._SHARD_BY_FAMILY.get(family) or ("core_a" if family[:1] <= "m" else "core_b")


def test_every_mutating_op_refuses_an_unknown_key_before_its_handler(handlers, monkeypatch):
    monkeypatch.setattr(op_budget_suspension, "SUSPENDED_OPS", {}, raising=True)
    ran: list = []
    wrong: list = []
    for op in sorted(handlers):
        monkeypatch.setitem(ipc._REGISTRY, op, lambda params, repo_root=None, _op=op: ran.append(_op))
        error = _dispatch(op, {_UNKNOWN: 1}).get("error") or {}
        accepted = sorted((ipc.accepted_params_schema(op) or {}).get("properties", ()))
        message = error.get("message", "")
        if (
            error.get("code") != ipc.INVALID_PARAMS
            or _UNKNOWN not in message
            or f"accepted: {accepted}" not in message
        ):
            wrong.append((op, error))
    assert wrong == []
    assert ran == []


def test_every_mutating_op_has_a_strict_schema_or_a_declaration(handlers):
    assert _undeclared_ops(handlers) == []


def test_a_new_mutating_op_without_a_declaration_fails_and_is_refused(monkeypatch):
    ran: list = []
    _classify_planted(monkeypatch, classification.OpClass.MUTATING)
    monkeypatch.setitem(ipc._REGISTRY, _PLANTED, lambda params, repo_root=None: ran.append(params))

    assert _undeclared_ops([_PLANTED]) == [
        f"{_PLANTED}: add it to coordinator_core/contract/op_params/core_b.py"
    ]
    error = _dispatch(_PLANTED, {"anything": 1})["error"]
    assert error["code"] == ipc.INVALID_PARAMS
    assert "anything" in error["message"] and "accepted: []" in error["message"]
    assert ran == []
    assert ipc.undeclared_param_keys(_PLANTED, {"_origin_worktree": "/w"}) == ["_origin_worktree"]


def test_a_read_only_or_unclassified_op_without_a_schema_is_not_enforced(monkeypatch):
    _classify_planted(monkeypatch, classification.OpClass.COMPUTE_ONLY)
    assert ipc.accepted_params_schema(_PLANTED) is None
    assert ipc.accepted_params_schema("zz.never_classified") is None


def test_a_non_strict_registered_schema_keeps_its_constraints(monkeypatch):
    registered = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "required": ["a"],
        "oneOf": [{"required": ["a"]}],
    }
    _classify_planted(monkeypatch, classification.OpClass.MUTATING)
    monkeypatch.setitem(ipc._PARAMS_SCHEMA, _PLANTED, registered)
    monkeypatch.setattr(ipc, "declared_param_keys", lambda op: frozenset({"a", "b"}))

    schema = ipc.accepted_params_schema(_PLANTED)

    assert schema["required"] == ["a"] and schema["oneOf"] == registered["oneOf"]
    assert schema["properties"] == {"a": {"type": "string"}, "b": {}}
    assert schema["additionalProperties"] is False
    assert "additionalProperties" not in registered
    assert registered["properties"] == {"a": {"type": "string"}}


def test_a_mutating_op_refuses_an_underscore_probe_before_its_handler(handlers, monkeypatch):
    op = "housekeeping.cycle"
    ran: list = []
    monkeypatch.setitem(ipc._REGISTRY, op, lambda params, repo_root=None: ran.append(params) or {})

    reply = _dispatch(op, {"__probe": 1})

    assert reply["error"]["code"] == ipc.INVALID_PARAMS
    assert "__probe" in reply["error"]["message"]
    assert ran == []


def test_no_declaration_names_an_op_that_is_gone_or_not_mutating(handlers):
    declared = {
        op
        for shard in _SHARDS
        for op in importlib.import_module(f"{op_params.__name__}.{shard}").PARAMS
    }
    assert sorted(declared - set(handlers)) == []


def test_handlers_read_and_repo_callers_send_only_accepted_keys(handlers):
    report = param_census.census(handlers=handlers)
    unread: list = []
    unsent: list = []
    for op, entry in report.items():
        schema = ipc.accepted_params_schema(op)
        accepted = set(schema["properties"])
        if not _is_strict(ipc._PARAMS_SCHEMA.get(op)):
            extra = set(entry["reads"]) - accepted - _CENSUS_FALSE_READS.get(op, set())
            if extra:
                unread.append((op, sorted(extra)))
        for site in entry["callers"]:
            path = Path(site["file"])
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            extra = set(site["keys"]) - accepted
            if extra:
                unsent.append((op, site["file"], site["line"], sorted(extra)))
    assert unread == []
    assert unsent == []


def test_a_bare_hook_event_reaches_the_handler_under_payload(monkeypatch):
    seen: list = []
    op = "hooks.agent_stop_reaper"
    monkeypatch.setitem(
        ipc._REGISTRY, op, lambda params, repo_root=None: seen.append(params) or {}
    )

    ipc.dispatch_from_hook(op, {"session_id": "s", "hook_event_name": "Stop"})
    ipc.dispatch_from_hook(op, {"payload": {"session_id": "t"}})
    ipc.dispatch_ops_from_hook([(op, {"session_id": "u", "_marker": 1})])

    assert [p["payload"] for p in seen] == [
        {"session_id": "s", "hook_event_name": "Stop"},
        {"session_id": "t"},
        {"session_id": "u"},
    ]
    assert seen[2]["_marker"] == 1


@pytest.mark.parametrize(
    "event",
    [
        {"session_id": "s", "hook_event_name": "Stop", "a_new_host_field": 1},
        {"tool_name": "Bash", "tool_input": {"command": "ls"}},
        {"payload": {"session_id": "s"}, "a_key_from_an_older_launcher": 1},
    ],
)
def test_a_host_event_from_an_older_launcher_reaches_the_handler(monkeypatch, event):
    seen: list = []
    op = "hooks.agent_stop_reaper"
    monkeypatch.setitem(
        ipc._REGISTRY, op, lambda params, repo_root=None: seen.append(params) or {}
    )
    assert "error" not in _dispatch(op, dict(event))
    assert seen == [event]


def test_a_hook_op_called_without_a_host_event_is_refused(monkeypatch):
    op = "hooks.agent_stop_reaper"
    monkeypatch.setitem(ipc._REGISTRY, op, lambda params, repo_root=None: {})
    assert _dispatch(op, {_UNKNOWN: 1})["error"]["code"] == ipc.INVALID_PARAMS


@pytest.mark.parametrize(
    "op, keys",
    [
        ("engine_ask.submit", ["cwd"]),
        ("proc.stop_own_child", ["caller_session_id", "caller_pid"]),
        ("dispatch.land_run", ["task_output_path"]),
        ("dispatch.terminal_commit", ["task_output_path"]),
        ("ceremony.commit_v2", ["carry_stopped_runs", "carry_own_left_behind"]),
    ],
)
def test_keys_coordinator_invoke_injects_or_ops_retire_are_accepted(handlers, op, keys):
    assert ipc.undeclared_param_keys(op, {key: 1 for key in keys}) == []


@pytest.mark.parametrize("op", ["dispatch.land_run", "dispatch.terminal_commit", "workflow.revise"])
def test_every_key_a_run_script_adds_to_its_next_action_is_accepted(handlers, op):
    """The composer assigns `_nextAction.params.<key>` in JS text, which the census cannot see, and the run's
    commit stage sends those params whole."""
    from coordinator_core.ops.dispatch_emit import ask_compose

    source = Path(ask_compose.__file__).read_text(encoding="utf-8")
    written = re.findall(r"_nextAction\.params\.(\w+|\{\w+\})\s*=(?!=)", source)
    keys = {getattr(ask_compose, key[1:-1]) if key.startswith("{") else key for key in written}
    assert {"widened", "objective_loop", "halted", "ledger_verdict", ask_compose.RECOVERY_RECORD_PARAM} <= keys
    if op == "workflow.revise":  # the composer guards these with `_NOT_REVISE_NA_JS`
        keys -= {ask_compose.RECOVERY_RECORD_PARAM, ask_compose.RECOVERY_WITHHELD_PARAM, ask_compose.TERMINAL_RESUME_LEDGER_PARAM}
    assert ipc.undeclared_param_keys(op, dict.fromkeys(keys, 1)) == []
