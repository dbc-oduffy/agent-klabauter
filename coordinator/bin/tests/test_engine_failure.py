from __future__ import annotations

import importlib.util
import os
import pathlib
import subprocess
import sys

import pytest

_LIB = pathlib.Path(__file__).resolve().parent.parent / "lib"
_CORE_COPY = _LIB.parents[2] / "coordinator_core" / "engine_failure.py"


def _load(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def ef():
    return _load(_LIB / "engine_failure.py", "engine_failure_under_test")


@pytest.fixture(scope="module")
def eb():
    import sys

    sys.path.insert(0, str(_LIB))
    try:
        return _load(_LIB / "engine_bootstrap.py", "engine_bootstrap_under_test")
    finally:
        sys.path.remove(str(_LIB))


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


class StaleEngineImportError(RuntimeError):
    pass


class WarmDispatchIndeterminate(RuntimeError):
    pass


class SandboxedSpawnRefused(RuntimeError):
    pass


def _exc_for(ef, cause):
    return {
        ef.NOT_GIT_PROJECT: RuntimeError("x"),
        ef.NOT_FOUND: RuntimeError("x"),
        ef.BROKEN_OR_OLD: ImportError("no module secretname"),
        ef.TIMED_OUT: subprocess.TimeoutExpired("c", 1),
        ef.BLOCKED: SandboxedSpawnRefused("secret sock path"),
        ef.RAN_SLOWER: RuntimeError("x"),
        ef.INDETERMINATE: WarmDispatchIndeterminate("secret"),
        ef.REPORTED_ERROR: ValueError("secret raw text"),
    }[cause]


def test_every_cause_has_a_distinct_four_part_message_without_raw_text(ef, home) -> None:
    texts = []
    for cause in ef.CAUSES:
        exc = _exc_for(ef, cause)
        text = ef.message("my-tool", exc, effect=ef.EFFECT_NOT_RUN, cause=cause)
        lines = text.split("\n")
        assert ef.MARKER in lines[0] and "my-tool" in lines[0] and " because " in lines[0]
        assert len(lines) == 4
        assert lines[3] == "Detail: <settings-home>/state/engine-unreachable.log"
        assert "secret" not in text and "no module" not in text
        texts.append(text)
    assert len(set(texts)) == len(ef.CAUSES)


def test_not_found_names_the_installer_and_where_it_looked(ef) -> None:
    text = ef.message("t", None, effect=ef.EFFECT_NOT_RUN, cause=ef.NOT_FOUND)
    assert "`agent-klabauter install`" in text and "`agent-klabauter cloud-setup`" in text
    assert "COORDINATOR_ENGINE_ROOT" in text and "repos.agent_klabauter" in text
    assert not any(line.lstrip().startswith("/") for line in text.split("\n"))


def test_classification_by_type_attribute_and_cause_chain(ef) -> None:
    assert ef.classify(ImportError("x")) == ef.BROKEN_OR_OLD
    assert ef.classify(StaleEngineImportError("x")) == ef.BROKEN_OR_OLD
    assert ef.classify(subprocess.TimeoutExpired("c", 1)) == ef.TIMED_OUT
    assert ef.classify(SandboxedSpawnRefused("x")) == ef.BLOCKED
    assert ef.classify(WarmDispatchIndeterminate("x")) == ef.INDETERMINATE
    outer = RuntimeError("wrapper")
    outer.__cause__ = ImportError("inner")
    assert ef.classify(outer) == ef.BROKEN_OR_OLD
    tagged = RuntimeError("timed out? no")
    tagged.cause = ef.NOT_FOUND
    assert ef.classify(tagged) == ef.NOT_FOUND


def test_unknown_exception_and_prose_get_the_generic_cause(ef) -> None:
    assert ef.classify(ValueError("engine not found, import failed")) == ef.REPORTED_ERROR
    assert ef.classify("a detail string") == ef.REPORTED_ERROR
    assert ef.classify(None) == ef.REPORTED_ERROR


def test_indeterminate_says_it_may_have_completed_whatever_the_effect(ef) -> None:
    text = ef.message("t", WarmDispatchIndeterminate("x"), effect=ef.EFFECT_NOT_RUN)
    assert "may have completed" in text
    assert "did not run" not in text.split("\n")[1]


def test_may_have_completed_effect_headline_and_action_for_every_cause(ef) -> None:
    for cause in ef.CAUSES:
        text = ef.message("t", _exc_for(ef, cause), effect=ef.EFFECT_MAY_HAVE_COMPLETED, cause=cause)
        lines = text.split("\n")
        assert "did not run" not in lines[0]
        assert lines[1] == "The work may have completed."
        assert "check the result before re-running" in lines[2].lower()


def test_ran_slower_action_has_no_no_action_needed(ef) -> None:
    text = ef.message("t", None, effect=ef.EFFECT_RAN_SLOWER, cause=ef.RAN_SLOWER)
    assert "No action needed" not in text
    assert "If it repeats, restart the warm engine." in text


def test_ran_slower_does_not_say_the_work_failed(ef) -> None:
    text = ef.message("t", None, effect=ef.EFFECT_RAN_SLOWER, cause=ef.RAN_SLOWER)
    assert "did not run" not in text
    assert "ran and finished" in text


def test_log_row_holds_the_detail_one_row_per_call(ef, home) -> None:
    try:
        try:
            raise OSError("inner socket detail")
        except OSError as inner:
            raise RuntimeError("outer detail") from inner
    except RuntimeError as exc:
        ef.message("t1", exc, effect=ef.EFFECT_NOT_RUN)
        ef.message("t2", "plain string detail", effect=ef.EFFECT_NOT_RUN)
    rows = (home / "state" / "engine-unreachable.log").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 2
    assert "outer detail" in rows[0] and "inner socket detail" in rows[0] and "Traceback" in rows[0]
    assert "tool=t1" in rows[0] and "cause=reported_error" in rows[0]
    assert "plain string detail" in rows[1]


def test_unwritable_log_never_raises_and_drops_the_pointer(ef, home, monkeypatch) -> None:
    blocker = home / "state"
    blocker.write_text("a file where the directory should be")
    text = ef.message("t", ValueError("x"), effect=ef.EFFECT_NOT_RUN)
    assert "Detail:" not in text
    assert ef.MARKER in text


def test_log_is_bounded_by_truncation_from_the_front(ef, home, monkeypatch) -> None:
    monkeypatch.setattr(ef, "LOG_MAX_BYTES", 2000)
    for i in range(60):
        ef.message("tool%d" % i, ValueError("x" * 100), effect=ef.EFFECT_NOT_RUN)
    path = home / "state" / "engine-unreachable.log"
    data = path.read_text(encoding="utf-8")
    assert path.stat().st_size <= 2000
    assert "tool59" in data and "tool0\t" not in data
    assert all(line.startswith("20") for line in data.splitlines())


def test_bootstrap_raises_runtime_errors_carrying_the_cause(eb, ef, monkeypatch, tmp_path) -> None:
    assert issubclass(eb._RegistryReadTimeout, RuntimeError)
    assert ef.classify(eb._RegistryReadTimeout("t")) == ef.TIMED_OUT
    missing = eb._EngineRootError(eb._AGENT_KLABAUTER_ROOT_REMEDIATION, "not_found", eb._ENGINE_ROOT_SEARCHED)
    assert isinstance(missing, RuntimeError) and str(missing) == eb._AGENT_KLABAUTER_ROOT_REMEDIATION
    text = ef.message("t", missing, effect=ef.EFFECT_NOT_RUN)
    assert "pointer file .agent-klabauter-root" in text
    assert ef.classify(eb._EngineRootError("x", "broken_or_old")) == ef.BROKEN_OR_OLD


def test_resolver_miss_raises_not_found(eb, ef, monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.setattr(eb, "_machine_local_get", lambda key: None)
    monkeypatch.setattr(eb, "_walk_up_to_checkout", lambda f: None)
    with pytest.raises(RuntimeError) as info:
        eb._resolve_engine_root(str(tmp_path / "x.py"))
    assert ef.classify(info.value) == ef.NOT_FOUND


def test_is_engine_failure_is_not_reported_error(ef) -> None:
    assert ef.is_engine_failure(ImportError("x")) is True
    assert ef.is_engine_failure(WarmDispatchIndeterminate("x")) is True
    assert ef.is_engine_failure(ValueError("an op's own error")) is False
    assert ef.is_engine_failure("a detail string") is False


def test_may_have_completed_attribute_overrides_the_passed_effect(ef) -> None:
    ran = TimeoutError("dispatch timed out")
    ran.may_have_completed = True
    assert "may have completed" in ef.message("t", ran, effect=ef.EFFECT_NOT_RUN).split("\n")[1]
    did_not = TimeoutError("registry read timed out")
    did_not.may_have_completed = False
    assert ef.message("t", did_not, effect=ef.EFFECT_NOT_RUN).split("\n")[1] == "The work did not run."
    assert ef.message("t", TimeoutError("x"), effect=ef.EFFECT_NOT_RUN).split("\n")[1] == "The work did not run."


@pytest.mark.parametrize("layout", ["new", "legacy", "both", "override", "stale_override"])
def test_settings_home_follows_the_bootstrap_rule(ef, tmp_path, monkeypatch, layout) -> None:
    base = tmp_path / "base"
    base.mkdir()
    new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    if layout == "legacy":
        legacy.mkdir()
        expected = legacy
    elif layout == "both":
        legacy.mkdir()
        new.mkdir()
        expected = new
    elif layout == "override":
        expected = tmp_path / "custom"
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(expected))
    elif layout == "stale_override":
        new.mkdir()
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(legacy))
        expected = new
    else:
        expected = new
    assert pathlib.Path(ef._settings_home()) == expected


def _run_script(tmp_path, name, body, home):
    script = tmp_path / name
    script.write_text(
        "import sys\nsys.path.insert(0, %r)\nimport engine_failure\nengine_failure.install_excepthook()\n%s\n"
        % (str(_LIB), body)
    )
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home)}
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True, env=env)


def test_uncaught_engine_miss_prints_four_parts_without_traceback_and_exits_1(tmp_path) -> None:
    body = "import engine_failure as e\nclass _EngineRootError(RuntimeError):\n    cause = 'not_found'\nraise _EngineRootError('raw secret')"
    proc = _run_script(tmp_path, "tool-x.py", body, tmp_path / "h")
    assert proc.returncode == 1 and proc.stdout == ""
    assert "Traceback" not in proc.stderr and "secret" not in proc.stderr
    assert "engine route: tool-x.py did not run" in proc.stderr
    assert "The work did not run." in proc.stderr and "Detail:" in proc.stderr


def test_uncaught_non_root_engine_class_says_it_may_have_completed(tmp_path) -> None:
    body = "class StaleEngineImportError(RuntimeError):\n    pass\nraise StaleEngineImportError('raw')"
    proc = _run_script(tmp_path, "tool-m.py", body, tmp_path / "h")
    assert proc.returncode == 1 and "Traceback" not in proc.stderr
    assert "The work may have completed." in proc.stderr and "The work did not run." not in proc.stderr
    assert "did not complete" in proc.stderr


def test_uncaught_unrelated_exception_keeps_its_traceback(tmp_path) -> None:
    proc = _run_script(tmp_path, "tool-y.py", "raise RuntimeError('own failure')", tmp_path / "h")
    assert proc.returncode == 1
    assert "Traceback" in proc.stderr and "own failure" in proc.stderr and "engine route:" not in proc.stderr


def test_uncaught_coordinator_core_import_error_is_an_engine_miss(tmp_path) -> None:
    proc = _run_script(tmp_path, "tool-z.py", "import coordinator_core_absent_probe_xyz", tmp_path / "h")
    assert "Traceback" in proc.stderr
    proc = _run_script(tmp_path, "tool-w.py", "raise ImportError('x', name='coordinator_core.invoke')", tmp_path / "h")
    assert "engine route:" in proc.stderr and "Traceback" not in proc.stderr


def test_double_install_installs_once_and_hook_run_installs_nothing(tmp_path) -> None:
    body = (
        "first = sys.excepthook\nengine_failure.install_excepthook()\n"
        "assert sys.excepthook is first and first._engine_failure_hook\nraise RuntimeError('own failure')"
    )
    proc = _run_script(tmp_path, "tool-v.py", body, tmp_path / "h")
    assert proc.stderr.count("Traceback") == 1
    proc = _run_script(tmp_path, "hook-run.py", "assert not hasattr(sys.excepthook, '_engine_failure_hook')", tmp_path / "h")
    assert proc.returncode == 0, proc.stderr


def test_importing_engine_bootstrap_installs_the_hook(tmp_path) -> None:
    script = tmp_path / "boot-tool.py"
    script.write_text(
        "import sys\nsys.path.insert(0, %r)\nimport engine_bootstrap\n"
        "assert sys.excepthook._engine_failure_hook\n" % str(_LIB)
    )
    proc = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_the_two_module_copies_are_byte_identical() -> None:
    assert (_LIB / "engine_failure.py").read_bytes() == _CORE_COPY.read_bytes()


def test_empty_engine_gate_names_the_rejected_candidate_and_setup_options(eb, home, monkeypatch):
    candidate = str(home / "rejected-checkout")
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", candidate)
    monkeypatch.delenv("COORDINATOR_PYTEST_ALLOW_UNSTAMPED_DISPATCH", raising=False)
    monkeypatch.setattr(eb, "_is_same_tree_as_canonical", lambda _: False)
    monkeypatch.setattr(eb, "_load_foreign_gate_entry_point", lambda _: lambda: (None, "unresolved"))

    with pytest.raises(RuntimeError) as refusal:
        eb._resolve_engine_root()
    message = str(refusal.value)
    assert repr(candidate) in message and "COORDINATOR_ENGINE_ROOT environment variable" in message
    assert "ERROR: no published agent-klabauter engine was resolved." in message
    assert "git clone" in message
    assert "machine-local set repos.agent_klabauter" in message
    assert "set COORDINATOR_ENGINE_ROOT=<stamped engine path>" in message
