"""A function-local import in `_land_inner` makes the name unbound on every earlier line that reads it."""
from coordinator_core.ops.dispatch_emit import land_run


def test_land_inner_reads_credit_gate_from_the_module():
    code = land_run._land_inner.__code__
    assert "credit_gate" in code.co_names or "credit_gate" in code.co_freevars or any(
        "credit_gate" in getattr(const, "co_names", ()) for const in code.co_consts
    )
    assert "credit_gate" not in code.co_varnames + code.co_cellvars
