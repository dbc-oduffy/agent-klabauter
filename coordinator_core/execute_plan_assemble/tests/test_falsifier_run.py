"""run_recorded_falsifier: pass on exit 0, not_met on nonzero, never a pass when indeterminate."""
from __future__ import annotations

from coordinator_core.execute_plan_assemble.falsifier_run import run_recorded_falsifier
from pathlib import Path


def test_exit_zero_command_passes(tmp_path: Path) -> None:
    obs = run_recorded_falsifier(
        "run `python -c \"print('ok')\"` and see exit 0", repo_root=tmp_path, timeout_s=30
    )
    assert obs.ran is True
    assert obs.passed is True
    assert obs.exit_code == 0
    assert "ok" in obs.output


def test_nonzero_exit_is_not_met_with_exit_code(tmp_path: Path) -> None:
    obs = run_recorded_falsifier(
        "run `python -c \"import sys; sys.exit(3)\"`", repo_root=tmp_path, timeout_s=30
    )
    assert obs.ran is True
    assert obs.passed is False
    assert obs.exit_code == 3


def test_no_backticked_command_is_never_a_pass(tmp_path: Path) -> None:
    obs = run_recorded_falsifier("eyeball it, no command here", repo_root=tmp_path, timeout_s=30)
    assert obs.ran is False
    assert obs.passed is None
    assert obs.exit_code is None


def test_unparseable_quoting_is_never_a_pass(tmp_path: Path) -> None:
    obs = run_recorded_falsifier("run `python -c \"unterminated`", repo_root=tmp_path, timeout_s=30)
    assert obs.ran is False
    assert obs.passed is None


def test_foreign_root_pytest_falsifier_with_an_unresolved_pin_is_indeterminate_and_never_runs(tmp_path: Path) -> None:
    (tmp_path / "coordinator.local.md").write_text('---\ntargeted_test_python: "/no/such/python-xyz"\n---\n', encoding="utf-8")
    obs = run_recorded_falsifier("run `python -m pytest tests/test_x.py`", repo_root=tmp_path, timeout_s=30)
    assert obs.ran is False and obs.passed is None
    assert "interpreter-pin-defect" in obs.output


def test_foreign_root_pytest_argv_uses_its_pin_while_other_python_and_engine_roots_keep_the_engine_interpreter(tmp_path: Path, monkeypatch) -> None:
    import sys

    from coordinator_core.execute_plan_assemble import falsifier_run
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    monkeypatch.setattr(interpreter_pin, "_imports_pytest", lambda command: True)
    pin = tmp_path / "bin" / "python3.13"
    pin.parent.mkdir()
    pin.write_text("")
    pin.chmod(0o755)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{pin}"\n---\n', encoding="utf-8")
    engine = tmp_path / "engine"
    (engine / "coordinator_core").mkdir(parents=True)
    assert falsifier_run._argv("`python -m pytest t.py`", foreign)[0] == str(pin)
    assert falsifier_run._argv("`python -c pass`", foreign)[0] == sys.executable
    assert falsifier_run._argv("`python -m pytest t.py`", engine)[0] == sys.executable


def test_unlaunchable_command_is_never_a_pass(tmp_path: Path) -> None:
    obs = run_recorded_falsifier(
        "run `no-such-binary-xyz-falsifier --flag`", repo_root=tmp_path, timeout_s=30
    )
    assert obs.ran is False
    assert obs.passed is None
