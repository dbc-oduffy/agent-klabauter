"""Pins that every dispatch.land_run reply with refused/halted set carries a fact and a next."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import refusal_brief
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.land_run_refusal_shape import ensure_fact_and_next

_LAND_RUN = Path(land_run.__file__)
_CORE = _LAND_RUN.parents[2]

_R2 = {"committed": True, "sha": "206bb20f73", "refused": None, "error": None, "halted": "refusal"}
_PARK_PARAMS = {
    "halted_by": {
        "halted": "parked",
        "reason": "writes overlap live run X",
        "next_action": "Check: dispatch.stage_wait_status {...}; start with dispatch.resume_paused {...}.",
    }
}


def test_halted_refusal_without_cause_gets_typed_fact_and_none_next():
    out = ensure_fact_and_next(dict(_R2), {})
    assert out["fact"] == "dispatch.land_run halted=refusal recorded no cause"
    assert isinstance(out["next"], dict) and out["next"]["none"]
    assert out["committed"] is True and out["sha"] == "206bb20f73"


def test_refused_error_reply_takes_fact_from_error():
    out = ensure_fact_and_next({"refused": "bad", "error": "boom: it broke"}, {})
    assert out["fact"] == "boom: it broke"


def test_existing_fact_and_next_are_kept():
    reply = {"refused": "x", "fact": "kept", "next": "do this"}
    assert ensure_fact_and_next(dict(reply), {}) == reply


def test_next_action_dict_projects_call():
    out = ensure_fact_and_next({"halted": "h", "next_action": {"call": "dispatch.foo {}"}}, {})
    assert out["next"] == "dispatch.foo {}"


@pytest.mark.parametrize("key", ["next", "next_action"])
@pytest.mark.parametrize("action", ["dispatch.x {}", {"call": "dispatch.x {}"}, {"fire": "dispatch.x {}"}])
@pytest.mark.parametrize("where", ["reply", "reply_record", "caller_record"])
def test_next_is_found_in_every_recorded_shape(key, action, where):
    reply, params = {"refused": "r"}, {}
    if where == "reply":
        reply[key] = action
    elif where == "reply_record":
        reply["halted_by"] = {key: action}
    else:
        params["halted_by"] = {key: action}
    out = ensure_fact_and_next(reply, params)
    expected = action if (where, key) == ("reply", "next") else "dispatch.x {}"
    assert out["next"] == expected
    assert refusal_brief.brief(out)["next"] == "dispatch.x {}"


def test_own_next_is_never_replaced_by_the_no_action_text():
    own = {"kind": "recheck", "run_id": "r"}
    assert ensure_fact_and_next({"refused": "r", "next": own}, {})["next"] == own


def test_typed_none_yields_to_a_recorded_action_and_stays_without_one():
    reply = {"refused": "r", "next": {"none": "nothing"}}
    assert ensure_fact_and_next(dict(reply), _PARK_PARAMS)["next"] == _PARK_PARAMS["halted_by"]["next_action"]
    assert ensure_fact_and_next(dict(reply), {})["next"] == {"none": "nothing"}


def test_reply_next_action_precedes_its_halt_record():
    reply = {"refused": "r", "next_action": "mine", "halted_by": {"next": "theirs"}}
    assert ensure_fact_and_next(reply, {})["next"] == "mine"


def test_non_refusal_reply_untouched():
    reply = {"committed": True, "sha": "abc", "refused": None}
    assert ensure_fact_and_next(reply, {}) is reply
    assert "fact" not in reply and "next" not in reply
    empty = {"refused": "", "halted": ""}
    assert ensure_fact_and_next(empty, {}) is empty


def test_list_refused_is_untouched():
    reply = {"refused": [{"a": 1}]}
    assert ensure_fact_and_next(reply, {}) is reply


def test_parked_reply_copies_halt_reason_and_next_action():
    out = ensure_fact_and_next({"refused": "parked"}, _PARK_PARAMS)
    assert out["fact"] == "writes overlap live run X"
    assert out["next"] == _PARK_PARAMS["halted_by"]["next_action"]


def test_halted_parked_reply_copies_halt_reason_and_next_action():
    out = ensure_fact_and_next({"committed": True, "refused": None, "halted": "parked"}, _PARK_PARAMS)
    assert out["fact"] == "writes overlap live run X"
    assert out["next"] == _PARK_PARAMS["halted_by"]["next_action"]
    bare = ensure_fact_and_next({"committed": True, "refused": None, "halted": "parked"}, {})
    assert bare["fact"] and bare["next"]


def _handler_body() -> ast.FunctionDef:
    tree = ast.parse(_LAND_RUN.read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_handler")


def test_every_handler_return_is_normalised():
    returns = [n for n in ast.walk(_handler_body()) if isinstance(n, ast.Return)]
    assert returns
    for ret in returns:
        call = ret.value
        assert isinstance(call, ast.Call) and getattr(call.func, "id", None) == "ensure_fact_and_next", ast.dump(ret)


def test_land_run_op_registered_exactly_once():
    needle = 'register_op("dispatch.land_run"'
    out = [p for p in _CORE.rglob("*.py") if needle in p.read_text(encoding="utf-8", errors="replace")
           and "tests" not in p.parts]
    assert [p.name for p in out] == ["land_run.py"]


def test_handler_wire_path_r2_reply(monkeypatch):
    monkeypatch.setattr(land_run, "_dispatch", lambda params, repo_root=None: dict(_R2))
    out = land_run._handler({}, None)
    assert out["fact"] and out["next"] is not None


def test_handler_wire_path_parked(monkeypatch):
    from coordinator_core.ops import refusal_brief

    monkeypatch.setattr(land_run, "_dispatch", lambda params, repo_root=None: {"refused": "parked"})
    out = land_run._handler(dict(_PARK_PARAMS), None)
    assert out["fact"] == "writes overlap live run X"
    assert out["next"] == _PARK_PARAMS["halted_by"]["next_action"]
    brief = refusal_brief.brief(out)
    assert brief is not None and brief["next"] is not None
