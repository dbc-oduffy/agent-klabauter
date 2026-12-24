"""param_census and op_params: planted-source checks."""

from __future__ import annotations

import importlib
import sys
import textwrap

import pytest

from coordinator_core.contract import op_params, param_census

_HELPER = """
    def read_more(request, root):
        return request.get("from_helper"), request["sub_helper"]
"""

_HANDLERS = """
    import asyncio

    from zz_census_helper import read_more

    KEY = "from_constant"


    def handler(params, repo_root=None):
        p = params if isinstance(params, dict) else {}
        direct = p.get("direct"), params["indexed"], "tested" in params
        for name in ("looped_a", "looped_b"):
            p.get(name)
        p.get(KEY)
        params["written"] = 1
        read_more(p, repo_root)
        read_more(params["sub_object"], params.get("indexed"))
        return params.get("direct")


    async def threaded(params, repo_root=None):
        return await asyncio.to_thread(read_more, params or {}, repo_root)


    def unwrapping(params, repo_root=None):
        params.get("sibling")
        params = payload_of(params)
        return params.get("event_key")


    def opaque(params, repo_root=None):
        unknown_sink(params)
        return payload_of(params).get("event_key"), set(params)
"""


@pytest.fixture()
def planted(tmp_path, monkeypatch):
    (tmp_path / "zz_census_helper.py").write_text(textwrap.dedent(_HELPER), encoding="utf-8")
    (tmp_path / "zz_census_handlers.py").write_text(textwrap.dedent(_HANDLERS), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield tmp_path, importlib.import_module("zz_census_handlers")
    for name in ("zz_census_helper", "zz_census_handlers"):
        sys.modules.pop(name, None)


def test_reads_direct_and_forwarded_keys(planted):
    root, module = planted
    reads, unresolved = param_census.handler_reads(module.handler, [root])
    assert reads == {
        "direct", "indexed", "tested", "looped_a", "looped_b", "from_constant",
        "from_helper", "sub_helper", "sub_object",
    }
    assert unresolved == []


def test_follows_to_thread_and_reports_opaque_forward(planted):
    root, module = planted
    assert param_census.handler_reads(module.threaded, [root])[0] == {"from_helper", "sub_helper"}
    reads, unresolved = param_census.handler_reads(module.opaque, [root])
    assert reads == {"payload"}
    assert len(unresolved) == 1 and "unknown_sink" in unresolved[0]


def test_keys_read_after_payload_unwrap_are_not_params_keys(planted):
    root, module = planted
    assert param_census.handler_reads(module.unwrapping, [root])[0] == {"sibling", "payload"}


def test_caller_of_unread_key_carries_file_and_line(planted):
    root, module = planted
    (root / "caller.py").write_text(
        "send = 1\n"
        'request = {"method": "zz.op", "params": {"direct": 1, "unread": 2, "_t": 3}}\n'
        'client.call("zz.op", {"by_call": 1})\n'
        'CHILD = """\n'
        'ask({"method": "zz.op", "params": {"in_string": 1}})\n'
        '"""\n',
        encoding="utf-8",
    )
    (root / "doc.md").write_text(
        "text\ncoordinator-invoke zz.op '{\"by_cli\": 1, \"nest\": {\"inner\": 2}}'\n",
        encoding="utf-8",
    )
    result = param_census.census([root], handlers={"zz.op": module.handler})["zz.op"]
    sent = {(c["file"].rsplit("/", 1)[-1], c["line"], tuple(c["keys"])) for c in result["callers"]}
    assert sent == {
        ("caller.py", 2, ("direct", "unread")),
        ("caller.py", 3, ("by_call",)),
        ("caller.py", 5, ("in_string",)),
        ("doc.md", 2, ("by_cli", "nest")),
    }
    assert "unread" not in result["reads"]


def test_hook_door_calls_send_payload_only_for_hooks_ops(tmp_path):
    (tmp_path / "shim.py").write_text(
        'dispatch_from_hook("hooks.zz", {"tool_name": "x"})\n'
        'dispatch_from_hook("hooks.zz", event)\n'
        'dispatch_ops_from_hook([("hooks.zz", {"payload": {}, "sib": 1})])\n'
        'dispatch_from_hook("zz.op", {"flat": 1})\n',
        encoding="utf-8",
    )
    found = param_census.scan_callers([tmp_path], {"hooks.zz", "zz.op"})
    assert [(c["line"], c["keys"]) for c in found["hooks.zz"]] == [
        (1, ["payload"]), (2, ["payload"]), (3, ["payload", "sib"]),
    ]
    assert [c["keys"] for c in found["zz.op"]] == [["flat"]]


@pytest.mark.parametrize("op", ["zz_nope.op", "hooks.zz_nope", "", ".", "Ω.x", None])
def test_declared_param_keys_none_without_entry(op):
    assert op_params.declared_param_keys(op) is None


@pytest.mark.parametrize(
    "op, shard",
    [
        ("workflow.x", "dispatch"),
        ("app_session.x", "fleet"),
        ("baton_assemble.x", "planning"),
        ("hooks.x", "hooks"),
        ("memory.x", "core_a"),
        ("ci.x", "core_a"),
        ("proc.x", "core_b"),
    ],
)
def test_declared_param_keys_reads_the_family_shard(op, shard, monkeypatch):
    module = importlib.import_module(f"coordinator_core.contract.op_params.{shard}")
    monkeypatch.setitem(module.PARAMS, op, frozenset({"k"}))
    assert op_params.declared_param_keys(op) == frozenset({"k"})
