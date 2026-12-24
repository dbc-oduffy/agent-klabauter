"""A status refresh takes no guard's slot and no hook budget."""
from coordinator_core.warm import server


def _frame(op):
    return {"method": "invoke.from_argv",
            "params": {"entrypoint": "hook-run", "argv": ["--advisory", "--stdin-hook", op]}}


def test_status_line_is_not_hook_work():
    op = server._effective_method(_frame("hooks.status_line"))
    assert op == "hooks.status_line"
    assert not server._is_hook_lane(op)
    assert not server._is_light_mutating(op)
    assert not server._is_hook_prefixed(op)


def test_a_guard_keeps_its_slot():
    op = server._effective_method(_frame("hooks.dispatch_event"))
    assert server._is_hook_prefixed(op)
    assert server._is_hook_lane(op) or server._is_light_mutating(op)
