"""publish's end-of-run block runs the Unimatrix inbound gate and a nonzero gate exit fails the run."""
from __future__ import annotations

import ast
import importlib.util
import io
import sys
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish():
    spec = importlib.util.spec_from_file_location("publish_inbound_gate_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish()


@pytest.fixture(autouse=True)
def _unimatrix_on(tmp_path, monkeypatch):
    home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _stub_gate(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "unimatrix-inbound-gate.py"
    path.write_text(body, encoding="utf-8")
    return path


def _run(gate: Path, **kw):
    out, err = io.StringIO(), io.StringIO()
    ok = publish.dispatch_end_of_run_unimatrix_inbound_gate(gate_path=gate, out=out, err=err, **kw)
    return ok, out.getvalue(), err.getvalue()


def test_the_default_gate_path_is_the_tracked_sibling_script():
    assert publish._UNIMATRIX_INBOUND_GATE_PATH == _BIN_DIR / "unimatrix-inbound-gate.py"
    assert publish._UNIMATRIX_INBOUND_GATE_PATH.is_file()


def test_every_box_arriving_passes_and_echoes_the_per_box_lines(tmp_path):
    gate = _stub_gate(tmp_path, "print('mini: arrived')\nprint('example-fleet: queued-then-arrived')\n")
    ok, out, err = _run(gate)
    assert ok is True
    assert "[inbound-gate] mini: arrived" in out
    assert err == ""


def test_a_nonzero_gate_exit_fails_and_names_the_missing_box(tmp_path):
    gate = _stub_gate(tmp_path, "import sys\nprint('mini: missing (hop: ssh)')\nsys.exit(1)\n")
    ok, out, err = _run(gate)
    assert ok is False
    assert "mini: missing (hop: ssh)" in out
    assert "exit 1" in err


def test_a_missing_gate_script_fails_closed(tmp_path):
    ok, _, err = _run(tmp_path / "absent.py")
    assert ok is False
    assert "not found" in err


def test_a_hung_gate_is_killed_and_fails(tmp_path):
    gate = _stub_gate(tmp_path, "import time\ntime.sleep(60)\n")
    ok, _, err = _run(gate, timeout_s=0.5)
    assert ok is False
    assert "killed" in err


def _run_round_tree():
    tree = ast.parse((_BIN_DIR / "publish.py").read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_run_round")


def _first_call_line(fn, name):
    return min(n.lineno for n in ast.walk(fn)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name)


def test_run_round_starts_the_gate_before_identity_and_joins_at_the_old_call_site():
    fn = _run_round_tree()
    start = _first_call_line(fn, "start_end_of_run_unimatrix_inbound_gate")
    identity = _first_call_line(fn, "dispatch_end_of_run_identity_check")
    join = _first_call_line(fn, "join_end_of_run_unimatrix_inbound_gate")
    provenance = _first_call_line(fn, "dispatch_end_of_run_plugin_provenance_gate")
    assert start < identity < provenance < join
    starts = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
              and n.func.id == "start_end_of_run_unimatrix_inbound_gate"]
    assert not starts[0].args and not starts[0].keywords
    assert "dispatch_end_of_run_unimatrix_inbound_gate" not in {
        n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}


def test_run_round_finally_aborts_the_started_gate():
    fn = _run_round_tree()
    finals = [t for t in ast.walk(fn) if isinstance(t, ast.Try) and t.finalbody]
    aborting = [
        t for t in finals
        if any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
               and n.func.id == "abort_end_of_run_unimatrix_inbound_gate"
               for stmt in t.finalbody for n in ast.walk(stmt))
    ]
    assert aborting
    start_line = _first_call_line(fn, "start_end_of_run_unimatrix_inbound_gate")
    assert any(t.lineno < start_line <= t.end_lineno for t in aborting)


def test_start_prints_nothing_and_join_reports_the_pass(tmp_path):
    gate = _stub_gate(tmp_path, "print('mini: arrived')\n")
    handle = publish.start_end_of_run_unimatrix_inbound_gate(gate_path=gate)
    out, err = io.StringIO(), io.StringIO()
    ok = publish.join_end_of_run_unimatrix_inbound_gate(handle, out=out, err=err)
    assert ok is True
    assert "[inbound-gate] mini: arrived" in out.getvalue()
    assert err.getvalue() == ""


def test_start_returns_while_the_child_is_still_running_and_join_waits(tmp_path):
    gate = _stub_gate(tmp_path, "import time\ntime.sleep(1.0)\nprint('late: arrived')\n")
    handle = publish.start_end_of_run_unimatrix_inbound_gate(gate_path=gate)
    try:
        assert handle.proc is not None and handle.proc.poll() is None
        out = io.StringIO()
        assert publish.join_end_of_run_unimatrix_inbound_gate(handle, out=out, err=io.StringIO()) is True
        assert "late: arrived" in out.getvalue()
    finally:
        publish.abort_end_of_run_unimatrix_inbound_gate(handle)


def test_output_beyond_the_pipe_buffer_is_drained_before_join(tmp_path):
    gate = _stub_gate(tmp_path, "import sys\nsys.stdout.write(('x' * 99 + '\\n') * 5000)\n")
    handle = publish.start_end_of_run_unimatrix_inbound_gate(gate_path=gate, timeout_s=30)
    try:
        handle.proc.wait(timeout=20)
        out = io.StringIO()
        assert publish.join_end_of_run_unimatrix_inbound_gate(handle, out=out, err=io.StringIO()) is True
        assert out.getvalue().count("[inbound-gate]") == 5000
    finally:
        publish.abort_end_of_run_unimatrix_inbound_gate(handle)


def test_join_times_out_a_hung_child_and_fails(tmp_path):
    gate = _stub_gate(tmp_path, "import time\ntime.sleep(60)\n")
    handle = publish.start_end_of_run_unimatrix_inbound_gate(gate_path=gate, timeout_s=0.5)
    err = io.StringIO()
    assert publish.join_end_of_run_unimatrix_inbound_gate(handle, out=io.StringIO(), err=err) is False
    assert "killed" in err.getvalue()


def test_abort_before_join_kills_and_reaps_the_child(tmp_path):
    gate = _stub_gate(tmp_path, "import time\ntime.sleep(60)\n")
    handle = publish.start_end_of_run_unimatrix_inbound_gate(gate_path=gate, timeout_s=300)
    proc = handle.proc
    assert proc.poll() is None
    publish.abort_end_of_run_unimatrix_inbound_gate(handle)
    assert proc.poll() is not None
    assert handle.proc is None
    publish.abort_end_of_run_unimatrix_inbound_gate(handle)


def test_settled_handles_print_at_join_not_at_start(tmp_path):
    handle = publish.start_end_of_run_unimatrix_inbound_gate(gate_path=tmp_path / "absent.py")
    err = io.StringIO()
    assert err.getvalue() == ""
    assert publish.join_end_of_run_unimatrix_inbound_gate(handle, out=io.StringIO(), err=err) is False
    assert "not found" in err.getvalue()


def test_the_gate_result_is_conjoined_into_gates_ok():
    conjoined = {
        t.id: {v.id for v in n.value.values if isinstance(v, ast.Name)}
        for n in ast.walk(_run_round_tree())
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.BoolOp) and isinstance(n.value.op, ast.And)
        for t in n.targets if isinstance(t, ast.Name)
    }
    assert "other_gates_ok" in conjoined["gates_ok"]
    assert "unimatrix_inbound_ok" in conjoined["other_gates_ok"]


def test_the_off_switch_skips_the_gate_without_running_it(tmp_path, _unimatrix_on):
    marker = _unimatrix_on / "unimatrix" / "DISABLED"
    marker.parent.mkdir(parents=True)
    marker.write_text("", encoding="utf-8")
    gate = _stub_gate(tmp_path, "import sys\nprint(\'mini: missing\')\nsys.exit(1)\n")
    ok, out, err = _run(gate)
    assert ok is True
    assert "switched off" in out and str(marker) in out
    assert "[inbound-gate]" not in out
    assert err == ""


def test_without_the_off_switch_a_failing_gate_still_fails(tmp_path):
    gate = _stub_gate(tmp_path, "import sys\nsys.exit(1)\n")
    ok, _, err = _run(gate)
    assert ok is False
    assert "exit 1" in err


def _guard_containing(fn, call_name):
    """The `if` statements in `fn` whose body holds a call to `call_name`."""
    return [
        n for n in ast.walk(fn)
        if isinstance(n, ast.If)
        and any(isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == call_name
                for stmt in n.body for c in ast.walk(stmt))
    ]


def test_run_round_starts_the_gate_before_the_first_row_is_staged_and_only_on_a_real_run():
    fn = _run_round_tree()
    start = _first_call_line(fn, "start_end_of_run_unimatrix_inbound_gate")
    assert start < _first_call_line(fn, "process_target")
    guards = _guard_containing(fn, "start_end_of_run_unimatrix_inbound_gate")
    assert any(ast.unparse(g.test) == "not args.dry_run" for g in guards)


def test_a_gate_that_exited_before_its_timer_fired_is_not_reported_killed(tmp_path):
    gate = _stub_gate(tmp_path, "print('mini: arrived')\n")
    handle = publish.start_end_of_run_unimatrix_inbound_gate(gate_path=gate, timeout_s=0.3)
    try:
        handle.proc.wait(timeout=30)
        import time
        time.sleep(0.8)
        err = io.StringIO()
        assert publish.join_end_of_run_unimatrix_inbound_gate(handle, out=io.StringIO(), err=err) is True
        assert err.getvalue() == ""
    finally:
        publish.abort_end_of_run_unimatrix_inbound_gate(handle)
