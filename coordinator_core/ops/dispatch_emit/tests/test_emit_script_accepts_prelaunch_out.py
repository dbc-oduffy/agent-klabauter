import inspect

from coordinator_core.ops.dispatch_emit import emit, op


def test_emit_script_accepts_every_keyword_op_passes():
    """op.py passes prelaunch_out to emit_script; a signature without it fails every native emit with TypeError
    (gipsy fifa-38, 8488d0: emit_script() got an unexpected keyword argument 'prelaunch_out')."""
    params = inspect.signature(emit.emit_script).parameters
    assert "prelaunch_out" in params
    assert "prelaunch_out=prelaunch" in inspect.getsource(op)
