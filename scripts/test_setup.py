"""scripts/test_setup.py — unit tests for scripts/setup.py's pure-logic paths.

Covers the pieces that need no subprocess/network/venv to exercise:
`parse_args` error paths, `derive_deps` against a fixture pyproject.toml, the
`--skip-dep-check`/`--accept-missing-deps-risk` exit-93 flag-pair gate,
`resolve_python`'s branch behavior with a monkeypatched `sys.version_info`,
and the `--agent-klabauter-live-root`/`--coordinator-root` flag -> env -> default
resolution ladders.

This 689-line installer
landed with zero test coverage; this file closes that gap for the
straightforwardly-unit-testable subset (subprocess-touching paths like pip
installs and machine-local registration are out of scope here — they need
integration-level fixtures, not unit mocks).

Run: python3 -m pytest scripts/test_setup.py -q
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from coordinator_core.testing import setup_test_guard  # noqa: E402

pytestmark = pytest.mark.complete

_SETUP_PY_PATH = Path(__file__).resolve().parent / "setup.py"


# trap: the names equal the root conftest's fixtures so these override rather than stack; renaming one double-applies it.
@pytest.fixture(autouse=True)
def _real_home_tripwire(request):
    yield from setup_test_guard.real_home_tripwire(request)


@pytest.fixture(autouse=True)
def _checkout_runtime_untrack_stub(request):
    yield from setup_test_guard.checkout_runtime_untrack_stub(request, always=True)


@pytest.fixture(autouse=True)
def _isolate_settings_home(request, tmp_path_factory):
    yield from setup_test_guard.isolate_settings_home(request, tmp_path_factory, repoint_home=True)


def _load_setup_module():
    """Load scripts/setup.py as a module named `_scripts_setup_under_test`
    (not `setup`, which could collide with an installed `setup` package on
    sys.path) via `importlib.util.spec_from_file_location`."""
    spec = importlib.util.spec_from_file_location(
        "_scripts_setup_under_test", _SETUP_PY_PATH
    )
    module = importlib.util.module_from_spec(spec)
    # Registered in sys.modules before exec: `setup.py`'s `@dataclass`
    # (added 2026-08-08 for CoordSourceResolution) resolves its string
    # annotations (`from __future__ import annotations`) via
    # `sys.modules[cls.__module__]` at class-definition time -- without this
    # registration the module isn't found there yet and dataclass() raises
    # `AttributeError: 'NoneType' object has no attribute '__dict__'` on
    # Python 3.13. Standard `importlib` idiom; harmless no-op for every
    # module that doesn't need it.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def setup_mod():
    return _load_setup_module()


@pytest.fixture
def published_engine(setup_mod, monkeypatch):
    """A box with a published engine, whatever this one has: main() refuses without one."""
    root = str(_SETUP_PY_PATH.parent.parent)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)  # main() refuses to register over a dispatch override
    monkeypatch.setattr(
        setup_mod._engine_root_module(), "coordinator_engine_root_with_class", lambda: (root, "resolved-engine")
    )


@pytest.fixture(autouse=True)
def _no_pin_relaunch(setup_mod, monkeypatch):
    # main() re-execs under the example-retrieval-repo pin when it differs from sys.executable; that
    # child bypasses every in-process monkeypatch, so tests drive main() in this process.
    monkeypatch.setattr(setup_mod, "_relaunch_under_provisioned_pin", lambda argv: None)


@pytest.fixture(autouse=True)
def _no_machine_doe_evidence(setup_mod, monkeypatch):
    # DoE-presence evidence reads the real registry; a unit test must not depend on this box's.
    monkeypatch.setattr(setup_mod, "_doe_evidence_values", lambda: [])


# ---------------------------------------------------------------------------
# parse_args
# ---------------------------------------------------------------------------


def test_parse_args_defaults(setup_mod, monkeypatch):
    monkeypatch.setattr(setup_mod, "_stdin_can_answer", lambda: True)
    args = setup_mod.parse_args([])
    assert args.agent_mode is False
    assert args.skip_dep_check is False
    assert args.accept_risk is False
    assert not hasattr(args, "allow_venv_fallback")
    assert args.register_only is False
    assert args.check is False
    assert args.preflight is False
    assert args.help is False
    assert args.agent_klabauter_root == ""
    assert args.coordinator_root == ""


def test_parse_args_all_flags(setup_mod):
    args = setup_mod.parse_args(
        [
            "--i-am-agent",
            "--skip-dep-check",
            "--accept-missing-deps-risk",
            "--register-only",
            "--agent-klabauter-live-root",
            "/tmp/agent-klabauter",
            "--coordinator-root",
            "/tmp/coord",
        ]
    )
    assert args.agent_mode is True
    assert args.skip_dep_check is True
    assert args.accept_risk is True
    assert args.register_only is True
    assert args.agent_klabauter_root == "/tmp/agent-klabauter"
    assert args.coordinator_root == "/tmp/coord"


def test_parse_args_break_system_packages_is_an_unknown_flag(setup_mod):
    """`--break-system-packages` is retired entirely (machine-first-install-
    surface plan, C2) -- it must not silently parse as a no-op; it is an
    unrecognized flag like any other."""
    with pytest.raises(setup_mod.ArgError, match="unknown flag"):
        setup_mod.parse_args(["--break-system-packages"])


def test_closing_line_names_runnable_chain_walk_command_and_no_doc_pointer(setup_mod):
    line = setup_mod.CLOSING_CHAIN_WALK_LINE
    assert "python3 coordinator_core/ops/setup_chain_walker.py" in line
    assert "coordinator:" not in line
    assert "docs/" not in line
    assert "see " not in line


def test_main_prints_the_closing_line_constant(setup_mod):
    src = Path(setup_mod.__file__).read_text(encoding="utf-8")
    assert "_absolute_closing_line(CLOSING_CHAIN_WALK_LINE" in src


def test_parse_args_unknown_flag_raises(setup_mod):
    with pytest.raises(setup_mod.ArgError, match="unknown flag"):
        setup_mod.parse_args(["--not-a-real-flag"])


def test_parse_args_agent_klabauter_root_missing_value_raises(setup_mod):
    with pytest.raises(setup_mod.ArgError, match="--agent-klabauter-live-root requires a path argument"):
        setup_mod.parse_args(["--agent-klabauter-live-root"])


def test_parse_args_agent_klabauter_root_value_looks_like_flag_raises(setup_mod):
    with pytest.raises(setup_mod.ArgError, match="--agent-klabauter-live-root requires a path argument"):
        setup_mod.parse_args(["--agent-klabauter-live-root", "--check"])


def test_parse_args_coordinator_root_missing_value_raises(setup_mod):
    with pytest.raises(setup_mod.ArgError, match="--coordinator-root requires a path argument"):
        setup_mod.parse_args(["--coordinator-root"])


# ---------------------------------------------------------------------------
# derive_deps
# ---------------------------------------------------------------------------


def test_derive_deps_reads_specs_and_import_names(setup_mod, tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\n'
        'name = "fixture"\n'
        'dependencies = ["pydantic>=2.0", "PyYAML", "some-thing==1.2.3"]\n'
    )
    specs, import_names = setup_mod.derive_deps(pyproject)
    assert specs == ["pydantic>=2.0", "PyYAML", "some-thing==1.2.3"]
    # PyYAML is the explicit IMPORT_NAME_OVERRIDES exception; the rest fall
    # back to a normalized (lowercased, hyphen->underscore) form.
    assert import_names == ["pydantic", "yaml", "some_thing"]


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("darwin", ["psutil"]), ("linux", ["psutil"]), ("win32", ["psutil", "win32api"])],
)
def test_derive_deps_probes_only_deps_whose_marker_holds(setup_mod, tmp_path, monkeypatch, platform, expected):
    # Regression: an unconditional probe of a win32-only dep failed every non-Windows install.
    monkeypatch.setattr(setup_mod.sys, "platform", platform)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\n'
        'name = "fixture"\n'
        'dependencies = ["psutil>=5.9", "pywin32>=306; sys_platform == \'win32\'"]\n'
    )
    specs, import_names = setup_mod.derive_deps(pyproject)
    assert specs == ["psutil>=5.9", "pywin32>=306; sys_platform == 'win32'"]
    assert import_names == expected


def test_derive_deps_malformed_entry_exits(setup_mod, tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\n'
        'name = "fixture"\n'
        'dependencies = ["!!!not-a-valid-dep-name"]\n'
    )
    with pytest.raises(SystemExit) as exc_info:
        setup_mod.derive_deps(pyproject)
    assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# provision_deps — machine-first, no override flag, ever
# (2026-08-17, docs/plans/2026-08-17-machine-first-install-surface.md § C2,
# superseding DR-307's healthy-venv prior-consent branch and retiring
# --break-system-packages entirely)
# ---------------------------------------------------------------------------


def _fixture_pyproject(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\n'
        'name = "fixture"\n'
        'dependencies = ["PyYAML"]\n'
    )
    return pyproject


def _stub_settings_home(setup_mod, monkeypatch, tmp_path):
    """Redirect settings_home() at a tmp dir and return it."""
    from coordinator_core import _settings_home as settings_home_mod

    settings_home_dir = tmp_path / "settings-home"
    settings_home_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: settings_home_dir)
    return settings_home_dir


def _stub_editable_finder_conversion(setup_mod, monkeypatch):
    """Neutralize `convert_editable_finder_to_plain_path` for the duration of
    a `provision_deps` test.

    NEGATIVE SPEC -- without this, a test that hands `provision_deps` a real
    interpreter and a `tmp_path` root reaches the converter for real: it
    resolves that interpreter's site-packages and rewrites the operator's
    `__editable__.coordinator_core-*.pth` to point at the pytest temp
    directory, breaking `import coordinator_core` machine-wide. The function
    now refuses a root the dist-info does not name, so this is belt and
    braces -- and it keeps these tests off the ambient interpreter entirely.
    Returned calls list lets a caller assert the call happened."""
    calls = []
    monkeypatch.setattr(
        setup_mod,
        "convert_editable_finder_to_plain_path",
        lambda interpreter, package_root, package_name="coordinator_core", engine_link=None: calls.append(
            (interpreter, package_root)
        )
        or "stubbed",
    )
    return calls


def _stub_candidates(setup_mod, monkeypatch, py, *extra):
    candidates = [
        setup_mod.InterpreterCandidate(
            label="installer interpreter", path=py, consumers=("test consumer",)
        ),
        *extra,
    ]
    monkeypatch.setattr(setup_mod, "enumerate_provisioning_candidates", lambda installer_py: candidates)
    return candidates


def test_provision_deps_machine_first_installs_editable_package(setup_mod, monkeypatch, tmp_path):
    """Machine-first: an unguarded, not-yet-provisioned candidate gets a
    single `pip install <deps> -e <agent_klabauter_root>` -- the editable install is
    what materializes [project.scripts] console entrypoints (C3's dep)."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: False)

    state = {"installed": False}
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: state["installed"])

    calls = []

    def _fake_run_pip(argv):
        calls.append(argv)
        state["installed"] = True
        return setup_mod.subprocess.CompletedProcess(argv, 0, stdout="Successfully installed")

    monkeypatch.setattr(setup_mod, "_run_pip", _fake_run_pip)
    _stub_editable_finder_conversion(setup_mod, monkeypatch)

    engine_py, import_names = setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert engine_py == sys.executable
    assert len(calls) == 1
    assert "-e" in calls[0]
    assert str(pyproject_dir) in calls[0]


def test_provision_deps_idempotent_noop_when_already_installed(setup_mod, monkeypatch, tmp_path):
    """`_engine_installed` True (deps importable AND coordinator_core
    pip-installed) -- no pip call at all."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: False)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: True)

    calls = []
    monkeypatch.setattr(setup_mod, "_run_pip", lambda argv: calls.append(argv))
    _stub_editable_finder_conversion(setup_mod, monkeypatch)

    engine_py, import_names = setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert engine_py == sys.executable
    assert calls == []


def _provision_fixture(setup_mod, monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _fixture_pyproject(root)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: False)
    calls = []

    def _fake_run_pip(argv):
        calls.append(argv)
        return setup_mod.subprocess.CompletedProcess(argv, 0, stdout="Successfully installed")

    monkeypatch.setattr(setup_mod, "_run_pip", _fake_run_pip)
    conversions = _stub_editable_finder_conversion(setup_mod, monkeypatch)
    return root, calls, conversions


def test_provision_deps_dev_tree_never_editable_installs_itself(setup_mod, monkeypatch, tmp_path):
    """PM ruling, regressed repeatedly: a agent-klabauter dev-tree run
    provisions deps into the box's shared interpreters and NEVER `-e`s itself
    there — that would make the dev tree every bare `import coordinator_core`
    on the machine."""
    root, calls, conversions = _provision_fixture(setup_mod, monkeypatch, tmp_path)
    state = {"deps": False}
    monkeypatch.setattr(setup_mod, "deps_importable", lambda interpreter, import_names: state["deps"])
    monkeypatch.setattr(setup_mod, "_installed_engine_root", lambda interpreter: None)

    def _fake_run_pip(argv):
        calls.append(argv)
        state["deps"] = True
        return setup_mod.subprocess.CompletedProcess(argv, 0, stdout="Successfully installed")

    monkeypatch.setattr(setup_mod, "_run_pip", _fake_run_pip)

    engine_py, _ = setup_mod.provision_deps(root, sys.executable, installs_engine=False)

    assert engine_py == sys.executable
    assert len(calls) == 1
    assert "-e" not in calls[0]
    assert str(root) not in calls[0]
    assert conversions == []


def test_provision_deps_dev_tree_refuses_engine_pointed_at_itself(setup_mod, monkeypatch, tmp_path, capsys):
    """Finding the shared engine already editable-installed from this dev tree
    is a loud refusal naming the repair, never a pass."""
    root, calls, _ = _provision_fixture(setup_mod, monkeypatch, tmp_path)
    monkeypatch.setattr(setup_mod, "deps_importable", lambda interpreter, import_names: True)
    monkeypatch.setattr(setup_mod, "_installed_engine_root", lambda interpreter: root.resolve())

    with pytest.raises(SystemExit) as exc:
        setup_mod.provision_deps(root, sys.executable, installs_engine=False)

    assert exc.value.code == setup_mod.EXIT_ENGINE_AT_DEV_TREE
    assert calls == []
    assert "agent-klabauter" in capsys.readouterr().err


def test_provision_deps_published_checkout_repairs_engine_pointed_elsewhere(setup_mod, monkeypatch, tmp_path):
    """The agent-klabauter run finding `coordinator_core` editable-installed
    from another checkout (the dev tree) reinstalls over it — repair, not the
    old presence-keyed no-op that left the dev tree serving."""
    root, calls, conversions = _provision_fixture(setup_mod, monkeypatch, tmp_path)
    dev_tree = tmp_path / "agent-klabauter"
    state = {"root": dev_tree.resolve()}
    monkeypatch.setattr(setup_mod, "deps_importable", lambda interpreter, import_names: True)
    monkeypatch.setattr(setup_mod, "_installed_engine_root", lambda interpreter: state["root"])

    def _fake_run_pip(argv):
        calls.append(argv)
        state["root"] = root.resolve()
        return setup_mod.subprocess.CompletedProcess(argv, 0, stdout="Successfully installed")

    monkeypatch.setattr(setup_mod, "_run_pip", _fake_run_pip)

    setup_mod.provision_deps(root, sys.executable, installs_engine=True)

    assert len(calls) == 1
    assert calls[0][-2:] == ["-e", str(root)]
    assert conversions == [(sys.executable, root)]


@pytest.mark.parametrize(
    ("record", "returncode", "found"),
    [
        ({"url": "{uri}", "dir_info": {"editable": True}}, 0, True),
        ({"url": "{uri}", "dir_info": {}}, 0, False),
        ({"url": "https://example.invalid/x.whl", "dir_info": {"editable": True}}, 0, False),
        ("not json", 0, False),
        ("", 1, False),
    ],
)
def test_installed_engine_root_reads_only_an_editable_file_url(
    setup_mod, monkeypatch, tmp_path, record, returncode, found
):
    target = tmp_path / "agent-klabauter"
    stdout = record if isinstance(record, str) else json.dumps(record).replace("{uri}", target.as_uri())
    monkeypatch.setattr(
        setup_mod.subprocess,
        "run",
        lambda *a, **k: setup_mod.subprocess.CompletedProcess(a[0], returncode, stdout=stdout),
    )
    assert setup_mod._installed_engine_root("py") == (target.resolve() if found else None)


def _stub_engine_site_ensure(monkeypatch, *, fail=None):
    """Replace `engine_interpreter.ensure` with a recorder; returns its call list."""
    from coordinator_core.install import engine_interpreter

    ensure_calls = []

    def _ensure(base_python, *args, **kwargs):
        ensure_calls.append(base_python)
        assert args and list(args[0])
        if fail is not None:
            raise fail

    monkeypatch.setattr(engine_interpreter, "ensure", _ensure)
    return ensure_calls


def test_provision_deps_guarded_unsatisfied_provisions_engine_site_returns_own_interpreter(
    setup_mod, monkeypatch, tmp_path, capsys
):
    """A guarded, unsatisfied candidate is provisioned through engine-site:
    ensure runs once on the installer's interpreter, exit is clean,
    no pip install lands in the guarded interpreter, and the installer's own
    interpreter comes back as engine_python."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: False)
    ensure_calls = _stub_engine_site_ensure(monkeypatch)
    pip_calls = []
    monkeypatch.setattr(setup_mod, "_run_pip", lambda argv: pip_calls.append(argv))
    finder_calls = _stub_editable_finder_conversion(setup_mod, monkeypatch)

    engine_py, _ = setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert engine_py == sys.executable
    assert ensure_calls == [sys.executable]
    assert pip_calls == []
    assert finder_calls == []
    captured = capsys.readouterr()
    assert "--break-system-packages" not in captured.out + captured.err
    assert "refusing" not in captured.err


@pytest.mark.parametrize("prior,expect_line", [((2, 7), True), (None, False), (tuple(sys.version_info[:2]), False)])
def test_provision_deps_guarded_names_the_minor_drift_only_when_it_happened(
    setup_mod, monkeypatch, tmp_path, capsys, prior, expect_line
):
    from coordinator_core.install import engine_interpreter

    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: False)
    monkeypatch.setattr(engine_interpreter, "stamp", lambda home=None: prior)
    _stub_engine_site_ensure(monkeypatch)
    _stub_editable_finder_conversion(setup_mod, monkeypatch)

    setup_mod.provision_deps(pyproject_dir, sys.executable)

    now = tuple(sys.version_info[:2])
    line = f"engine-site re-provisioned: python 2.7 -> {now[0]}.{now[1]}"
    assert (line in capsys.readouterr().out) is expect_line


def _guarded_pin_setup(setup_mod, monkeypatch, tmp_path, guarded_minors):
    """Installer runs as a pin (sys.executable) of a different minor than each guarded fake."""
    from coordinator_core.install import engine_interpreter

    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    paths = [str(tmp_path / f"guarded{i}" / "python3") for i in range(len(guarded_minors))]
    monkeypatch.setattr(
        setup_mod,
        "enumerate_provisioning_candidates",
        lambda installer_py: [
            setup_mod.InterpreterCandidate(label=f"guarded {i}", path=p, consumers=("test consumer",))
            for i, p in enumerate(paths)
        ],
    )
    minors = dict(zip(paths, guarded_minors))
    monkeypatch.setattr(engine_interpreter, "_minor_of", lambda p: minors[p])
    monkeypatch.setattr(engine_interpreter, "stamp", lambda home=None: (3, 13))
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: False)
    _stub_editable_finder_conversion(setup_mod, monkeypatch)
    return pyproject_dir, paths


def test_provision_deps_guarded_pin_relaunch_provisions_with_guarded_interpreter(
    setup_mod, monkeypatch, tmp_path, capsys
):
    pyproject_dir, paths = _guarded_pin_setup(setup_mod, monkeypatch, tmp_path, [(3, 15)])
    ensure_calls = _stub_engine_site_ensure(monkeypatch)

    setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert ensure_calls == [paths[0]]
    assert "engine-site re-provisioned: python 3.13 -> 3.15" in capsys.readouterr().out


def test_provision_deps_guarded_set_spanning_two_minors_is_refused(setup_mod, monkeypatch, tmp_path, capsys):
    pyproject_dir, paths = _guarded_pin_setup(setup_mod, monkeypatch, tmp_path, [(3, 14), (3, 15)])
    ensure_calls = _stub_engine_site_ensure(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert exc_info.value.code == setup_mod.EXIT_INTERPRETER_UNSUPPORTED
    err = capsys.readouterr().err
    assert paths[0] in err and paths[1] in err and "3.14" in err and "3.15" in err
    assert ensure_calls == []


def test_provision_deps_guarded_engine_site_failure_exits_1(setup_mod, monkeypatch, tmp_path, capsys):
    """A failed engine-site install is a genuine failure (1), never the 96 refusal."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: False)
    _stub_engine_site_ensure(monkeypatch, fail=RuntimeError("network down"))

    with pytest.raises(SystemExit) as exc_info:
        setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert exc_info.value.code == 1
    assert "engine-site provisioning failed" in capsys.readouterr().err


def test_provision_deps_guarded_but_satisfied_candidate_passes_no_refusal(setup_mod, monkeypatch, tmp_path, capsys):
    """A PEP-668 guarded consumer whose imports already resolve needs no
    provisioning: PASS no-op, no exit 96, no pip call."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: True)
    monkeypatch.setattr(setup_mod, "_offer_homebrew_removal", lambda candidate, settings_home_path, interactive=True: False)
    calls = []
    monkeypatch.setattr(setup_mod, "_run_pip", lambda argv: calls.append(argv))
    _stub_editable_finder_conversion(setup_mod, monkeypatch)

    engine_py, _ = setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert engine_py == sys.executable
    assert calls == []
    captured = capsys.readouterr()
    assert "PASS [deps]" in captured.out
    assert "refusing" not in captured.err


# ---------------------------------------------------------------------------
# Container opt-in — --i-assert-no-other-consumer
# (docs/install/cloud-environment.md)
# ---------------------------------------------------------------------------


def test_parse_args_container_optin_flag(setup_mod):
    args = setup_mod.parse_args(["--i-assert-no-other-consumer"])
    assert args.container_optin is True


def test_provision_deps_guarded_without_optin_flag_never_passes_override_token(
    setup_mod, monkeypatch, tmp_path, capsys
):
    """Without --i-assert-no-other-consumer a guarded candidate goes through
    engine-site: no pip argv into it, and no override token anywhere."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: False)
    ensure_calls = _stub_engine_site_ensure(monkeypatch)
    calls = []
    monkeypatch.setattr(setup_mod, "_run_pip", lambda argv: calls.append(argv))

    setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert ensure_calls == [sys.executable]
    assert calls == []
    captured = capsys.readouterr()
    assert "--break-system-packages" not in captured.out + captured.err
    assert "--i-assert-no-other-consumer" not in captured.out + captured.err


def test_provision_deps_container_optin_honoured_appends_break_system_packages_only(
    setup_mod, monkeypatch, tmp_path
):
    """WITH the flag on a Linux/euid-0 host: the guarded candidate is
    provisioned rather than refused, and the recorded pip argv is the
    ORDINARY argv plus exactly one token, `--break-system-packages` --
    asserted token-by-token, not merely "provisioned", per the chunk body's
    warning that a looser assertion is satisfied by exactly the mechanism
    is forbidden (an env-var override). The child env carries no
    PIP_BREAK_SYSTEM_PACKAGES."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_offer_homebrew_removal", lambda candidate, settings_home_path, interactive=True: False)
    monkeypatch.setattr(setup_mod.sys, "platform", "linux")
    monkeypatch.setattr(setup_mod.os, "geteuid", lambda: 0, raising=False)
    _stub_editable_finder_conversion(setup_mod, monkeypatch)

    state = {"installed": False}
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: state["installed"])

    captured = {}

    def _fake_subprocess_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        state["installed"] = True
        return setup_mod.subprocess.CompletedProcess(argv, 0, stdout="Successfully installed")

    monkeypatch.setattr(setup_mod.subprocess, "run", _fake_subprocess_run)

    engine_py, import_names = setup_mod.provision_deps(
        pyproject_dir, sys.executable, container_optin=True
    )

    ordinary_argv = [sys.executable, "-m", "pip", "install", "PyYAML", "-e", str(pyproject_dir)]
    assert captured["argv"] == ordinary_argv + ["--break-system-packages"]
    assert captured["env"] is not None
    assert "PIP_BREAK_SYSTEM_PACKAGES" not in captured["env"]
    assert engine_py == sys.executable


def test_provision_deps_container_optin_wrong_host_refuses_exit_96(setup_mod, monkeypatch, tmp_path, capsys):
    """WITH the flag on a non-Linux or non-root host: the opt-in is itself a
    refusal (its one real enforcement) -- exit 96, naming the host and
    the asserted property. Never a positive container-detection branch."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod.sys, "platform", "win32")
    monkeypatch.setattr(setup_mod.os, "geteuid", lambda: 0, raising=False)

    calls = []
    monkeypatch.setattr(setup_mod, "_run_pip", lambda argv: calls.append(argv))

    with pytest.raises(SystemExit) as exc_info:
        setup_mod.provision_deps(pyproject_dir, sys.executable, container_optin=True)

    assert exc_info.value.code == setup_mod.EXIT_INTERPRETER_UNSUPPORTED
    assert calls == []
    stderr = capsys.readouterr().err
    assert "win32" in stderr
    assert "--i-assert-no-other-consumer" in stderr


def test_provision_deps_container_optin_no_root_refuses_exit_96(setup_mod, monkeypatch, tmp_path, capsys):
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod.sys, "platform", "linux")
    monkeypatch.setattr(setup_mod.os, "geteuid", lambda: 1000, raising=False)

    with pytest.raises(SystemExit) as exc_info:
        setup_mod.provision_deps(pyproject_dir, sys.executable, container_optin=True)

    assert exc_info.value.code == setup_mod.EXIT_INTERPRETER_UNSUPPORTED
    stderr = capsys.readouterr().err
    assert "euid" in stderr


def test_help_text_omits_container_optin_flag(setup_mod):
    assert "--i-assert-no-other-consumer" not in setup_mod.HELP_TEXT


def test_manifest_override_flags_omits_container_optin_flag():
    manifest_path = _SETUP_PY_PATH.parent.parent / "docs" / "install" / "agent-install-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    override_values = set(manifest.get("override_flags", {}).values())
    assert "--i-assert-no-other-consumer" not in override_values


def test_provision_deps_nonpep668_failure_no_flag_exits_1(setup_mod, monkeypatch, tmp_path, capsys):
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: False)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: False)
    monkeypatch.setattr(
        setup_mod, "_run_pip",
        lambda argv: setup_mod.subprocess.CompletedProcess(argv, 1, stdout="permission denied"),
    )

    with pytest.raises(SystemExit) as exc_info:
        setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert exc_info.value.code == 1
    stderr = capsys.readouterr().err
    assert "machine-level install" in stderr
    assert "venv" not in stderr


def test_provision_deps_missing_pip_names_the_distro_package(setup_mod, monkeypatch, tmp_path, capsys):
    """Friction L07: stock Ubuntu python3 has no pip module."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: False)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: False)
    monkeypatch.setattr(
        setup_mod, "_run_pip",
        lambda argv: setup_mod.subprocess.CompletedProcess(argv, 1, stdout="/usr/bin/python3: No module named pip"),
    )
    with pytest.raises(SystemExit) as exc_info:
        setup_mod.provision_deps(pyproject_dir, sys.executable)
    assert exc_info.value.code == 1
    assert "apt install python3-pip" in capsys.readouterr().err


def test_provision_deps_mid_install_pep668_refusal_exits_96(setup_mod, monkeypatch, tmp_path):
    """The marker-file probe can miss a guard (probe error -> fails open);
    pip's own refusal string is still the ultimate authority and still
    exits 96, never falls back."""
    pyproject_dir = tmp_path / "root"
    pyproject_dir.mkdir()
    _fixture_pyproject(pyproject_dir)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    _stub_candidates(setup_mod, monkeypatch, sys.executable)
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: False)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, import_names, engine_root: False)
    monkeypatch.setattr(
        setup_mod, "_run_pip",
        lambda argv: setup_mod.subprocess.CompletedProcess(argv, 1, stdout="error: externally-managed-environment"),
    )

    with pytest.raises(SystemExit) as exc_info:
        setup_mod.provision_deps(pyproject_dir, sys.executable)

    assert exc_info.value.code == setup_mod.EXIT_INTERPRETER_UNSUPPORTED


# ---------------------------------------------------------------------------
# enumerate_provisioning_candidates
# ---------------------------------------------------------------------------


def test_enumerate_provisioning_candidates_dedupes_same_realpath(setup_mod, monkeypatch):
    monkeypatch.setattr(setup_mod.shutil, "which", lambda name: sys.executable)
    candidates = setup_mod.enumerate_provisioning_candidates(sys.executable)
    assert len(candidates) == 1
    assert candidates[0].path == sys.executable


def test_enumerate_provisioning_candidates_includes_bare_python3_when_distinct(setup_mod, monkeypatch, tmp_path):
    fake_python3 = tmp_path / "python3"
    fake_python3.write_text("")
    monkeypatch.setattr(setup_mod.shutil, "which", lambda name: str(fake_python3))
    candidates = setup_mod.enumerate_provisioning_candidates("/some/other/python")
    assert len(candidates) == 2
    assert candidates[1].label == "bare python3 on PATH"
    assert any("hooks.json" in c for c in candidates[1].consumers)


def test_enumerate_provisioning_candidates_no_bare_python3_on_path(setup_mod, monkeypatch):
    monkeypatch.setattr(setup_mod.shutil, "which", lambda name: None)
    candidates = setup_mod.enumerate_provisioning_candidates(sys.executable)
    assert len(candidates) == 1


def test_enumerate_provisioning_candidates_dedup_unions_consumers_not_first_wins(setup_mod, monkeypatch):
    """Review (team-lead, 2026-08-17): the realpath dedup must UNION both
    roles' consumer text into the one surviving candidate, not silently
    keep only the first-added role's -- a first-wins merge drops the
    hooks.json/dialect-guard consumer exactly when it shares a realpath
    with the installer's own interpreter, which is the box this plan
    exists for."""
    monkeypatch.setattr(setup_mod.shutil, "which", lambda name: sys.executable)
    candidates = setup_mod.enumerate_provisioning_candidates(sys.executable)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.path == sys.executable
    assert len(candidate.consumers) == 2
    assert any("resolve_python()" in c for c in candidate.consumers)
    assert any("hooks.json" in c for c in candidate.consumers)
    assert "installer interpreter" in candidate.label
    assert "bare python3 on PATH" in candidate.label


# ---------------------------------------------------------------------------
# _is_externally_managed — PEP 668 marker-file probe
# ---------------------------------------------------------------------------


def test_is_externally_managed_true_when_marker_present(setup_mod, monkeypatch):
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        lambda argv, **k: setup_mod.subprocess.CompletedProcess(argv, 0, stdout="1\n"),
    )
    assert setup_mod._is_externally_managed(sys.executable) is True


def test_is_externally_managed_false_when_marker_absent(setup_mod, monkeypatch):
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        lambda argv, **k: setup_mod.subprocess.CompletedProcess(argv, 0, stdout="0\n"),
    )
    assert setup_mod._is_externally_managed(sys.executable) is False


def test_is_externally_managed_fails_open_on_probe_error(setup_mod, monkeypatch):
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        lambda argv, **k: (_ for _ in ()).throw(OSError("no such interpreter")),
    )
    assert setup_mod._is_externally_managed("/nonexistent") is False


# ---------------------------------------------------------------------------
# Homebrew Python detection + consented, recorded removal
# ---------------------------------------------------------------------------


def test_is_homebrew_python_detects_cellar_path(setup_mod, monkeypatch):
    monkeypatch.setattr(
        setup_mod.os.path, "realpath",
        lambda p: "/opt/homebrew/Cellar/python@3.14/3.14.0/bin/python3.14",
    )
    assert setup_mod._is_homebrew_python("/opt/homebrew/bin/python3") is True


def test_is_homebrew_python_false_for_python_org(setup_mod, monkeypatch):
    monkeypatch.setattr(
        setup_mod.os.path, "realpath",
        lambda p: "/Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14",
    )
    assert setup_mod._is_homebrew_python("/usr/local/bin/python3") is False


def test_homebrew_python_formula_parses_cellar_dirname(setup_mod, monkeypatch):
    monkeypatch.setattr(
        setup_mod.os.path, "realpath",
        lambda p: "/opt/homebrew/Cellar/python@3.14/3.14.0/bin/python3.14",
    )
    assert setup_mod._homebrew_python_formula("/opt/homebrew/bin/python3") == "python@3.14"


def test_offer_homebrew_removal_declines_on_eof(setup_mod, monkeypatch, tmp_path):
    """--i-am-agent's typically-closed stdin: EOFError -> declines, no brew call."""
    monkeypatch.setattr(setup_mod, "_is_homebrew_python", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_homebrew_python_formula", lambda interpreter: "python@3.14")
    monkeypatch.setattr("builtins.input", lambda prompt: (_ for _ in ()).throw(EOFError()))
    calls = []
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        lambda *a, **k: calls.append(a) or setup_mod.subprocess.CompletedProcess(a, 0),
    )

    candidate = setup_mod.InterpreterCandidate(
        label="bare python3 on PATH", path="/opt/homebrew/bin/python3", consumers=("hooks.json",)
    )
    assert setup_mod._offer_homebrew_removal(candidate, tmp_path) is False
    assert calls == []


def test_offer_homebrew_removal_declines_on_non_affirmative(setup_mod, monkeypatch, tmp_path):
    monkeypatch.setattr(setup_mod, "_is_homebrew_python", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_homebrew_python_formula", lambda interpreter: "python@3.14")
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    calls = []
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        lambda *a, **k: calls.append(a) or setup_mod.subprocess.CompletedProcess(a, 0),
    )

    candidate = setup_mod.InterpreterCandidate(
        label="bare python3 on PATH", path="/opt/homebrew/bin/python3", consumers=("hooks.json",)
    )
    assert setup_mod._offer_homebrew_removal(candidate, tmp_path) is False
    assert calls == []


def test_offer_homebrew_removal_accepts_and_records(setup_mod, monkeypatch, tmp_path):
    monkeypatch.setattr(setup_mod, "_is_homebrew_python", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_homebrew_python_formula", lambda interpreter: "python@3.14")
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    calls = []

    def _fake_run(argv, **kwargs):
        calls.append(argv)
        return setup_mod.subprocess.CompletedProcess(argv, 0, stdout="Uninstalling python@3.14")

    monkeypatch.setattr(setup_mod.subprocess, "run", _fake_run)

    settings_home_dir = tmp_path / "settings-home"
    candidate = setup_mod.InterpreterCandidate(
        label="bare python3 on PATH", path="/opt/homebrew/bin/python3", consumers=("hooks.json (test)",)
    )
    assert setup_mod._offer_homebrew_removal(candidate, settings_home_dir) is True
    assert calls == [["brew", "uninstall", "python@3.14"]]

    record_path = settings_home_dir / setup_mod._HOMEBREW_REMOVALS_FILENAME
    assert record_path.is_file()
    record = json.loads(record_path.read_text())
    assert record[0]["formula"] == "python@3.14"
    assert record[0]["interpreter"] == "/opt/homebrew/bin/python3"
    assert record[0]["consumers"] == ["hooks.json (test)"]


def test_offer_homebrew_removal_returns_false_for_non_homebrew_interpreter(setup_mod, monkeypatch, tmp_path):
    monkeypatch.setattr(setup_mod, "_is_homebrew_python", lambda interpreter: False)
    candidate = setup_mod.InterpreterCandidate(
        label="installer interpreter", path="/usr/local/bin/python3", consumers=("test",)
    )
    assert setup_mod._offer_homebrew_removal(candidate, tmp_path) is False


def test_offer_homebrew_removal_non_interactive_silent_no_input(setup_mod, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(setup_mod, "_is_homebrew_python", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_homebrew_python_formula", lambda interpreter: "python@3.14")

    def _no_input(prompt):
        raise AssertionError("input() must not be called")

    monkeypatch.setattr("builtins.input", _no_input)
    candidate = setup_mod.InterpreterCandidate(
        label="bare python3 on PATH", path="/opt/homebrew/bin/python3", consumers=("hooks.json",)
    )
    assert setup_mod._offer_homebrew_removal(candidate, tmp_path, interactive=False) is False
    out = capsys.readouterr()
    assert "Uninstall" not in out.out + out.err


def test_offer_homebrew_removal_declines_on_closed_stdin_runtime_error(setup_mod, monkeypatch, tmp_path):
    """The twin of
    test_offer_homebrew_removal_declines_on_eof for the OTHER exception
    91aa0da5's guard catches. A closed stdin (0<&-) raises `RuntimeError:
    input(): lost sys.stdin`, not EOFError; a mutation that keeps the AST
    test's `(EOFError, RuntimeError)` tuple but re-raises instead of
    defaulting to a decline would pass the structural test while still
    exiting the installer non-zero here."""
    monkeypatch.setattr(setup_mod, "_is_homebrew_python", lambda interpreter: True)
    monkeypatch.setattr(setup_mod, "_homebrew_python_formula", lambda interpreter: "python@3.14")
    monkeypatch.setattr("builtins.input", lambda prompt: (_ for _ in ()).throw(RuntimeError("input(): lost sys.stdin")))
    calls = []
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        lambda *a, **k: calls.append(a) or setup_mod.subprocess.CompletedProcess(a, 0),
    )

    candidate = setup_mod.InterpreterCandidate(
        label="bare python3 on PATH", path="/opt/homebrew/bin/python3", consumers=("hooks.json",)
    )
    assert setup_mod._offer_homebrew_removal(candidate, tmp_path) is False
    assert calls == []


def test_offer_warm_opt_in_defaults_on_after_closed_stdin_runtime_error(
    setup_mod, monkeypatch, tmp_path
):
    """Behavioral twin of the
    homebrew-offer RuntimeError test, for `offer_warm_opt_in`'s own
    `try: input() except (EOFError, RuntimeError): answer = ""` guard.
    Reachable directly (agent_mode=False) without a subprocess by stubbing
    the two resolver calls ahead of the prompt and the registry-write import
    the function makes locally."""
    from coordinator_core.install import _shared as shared_mod

    monkeypatch.setattr(
        setup_mod,
        "_resolve_coordinator_claude_root",
        lambda repo_root, args: (tmp_path, None),
    )
    monkeypatch.setattr(
        setup_mod, "_resolve_plugin_root_for_machine_local", lambda coord_path: None
    )
    monkeypatch.setattr(shared_mod, "resolve_machine_local_cli", lambda plugin_root_str: None)
    monkeypatch.setattr(
        "builtins.input", lambda prompt: (_ for _ in ()).throw(RuntimeError("input(): lost sys.stdin"))
    )

    args = setup_mod.Args()
    args.agent_mode = False

    # Must not raise -- a mutation reintroducing the un-caught RuntimeError
    # (or re-raising it instead of defaulting to a decline) would exit the
    # installer non-zero here.
    setup_mod.offer_warm_opt_in(tmp_path, args)


# ---------------------------------------------------------------------------
# --skip-dep-check / --accept-missing-deps-risk exit-93 flag-pair gate
# ---------------------------------------------------------------------------


def test_flag_pair_violation_skip_only(setup_mod):
    assert setup_mod.main(["--skip-dep-check"]) == setup_mod.EXIT_FLAG_PAIR_VIOLATION


def test_flag_pair_violation_accept_only(setup_mod):
    assert setup_mod.main(["--accept-missing-deps-risk"]) == setup_mod.EXIT_FLAG_PAIR_VIOLATION


@pytest.mark.usefixtures("published_engine")
def test_check_mode_returns_run_check_exit_code_before_flag_pair_gate(setup_mod, monkeypatch):
    monkeypatch.setattr(setup_mod, "run_check", lambda root, **kw: 7)
    assert setup_mod.main(["--check"]) == 7


def test_setup_is_directly_executable():
    script = Path(__file__).resolve().parent / "setup.py"
    assert script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")
    if os.name != "nt":
        assert os.access(script, os.X_OK)


def test_help_mode_exits_zero(setup_mod):
    assert setup_mod.main(["--help"]) == 0


def test_help_text_names_preflight_flag(setup_mod):
    assert "--preflight" in setup_mod.HELP_TEXT


def test_parse_args_preflight_flag(setup_mod):
    assert setup_mod.parse_args(["--preflight"]).preflight is True


# ---------------------------------------------------------------------------
# --preflight / run_preflight — wires coordinator_core.install.prereq_probe,
# does not reimplement it. Monkeypatch the probe module's functions rather
# than the real binaries so this suite stays hermetic.
# ---------------------------------------------------------------------------


def _fake_probe_line(status: str, severity: str) -> str:
    return json.dumps(
        {
            "name": "fake",
            "status": status,
            "severity": severity,
            "detail": "fake detail",
            "remediation": "fake remediation" if status != "pass" else "",
        }
    ) + "\n"


def test_run_preflight_all_pass_exits_zero(setup_mod, monkeypatch):
    from coordinator_core.install import prereq_probe

    for name in setup_mod._PREFLIGHT_PROBE_NAMES:
        monkeypatch.setattr(prereq_probe, name, lambda: _fake_probe_line("pass", "hard"))
    assert setup_mod.run_preflight() == 0


def test_run_preflight_hard_failure_exits_one(setup_mod, monkeypatch):
    from coordinator_core.install import prereq_probe

    for name in setup_mod._PREFLIGHT_PROBE_NAMES:
        monkeypatch.setattr(prereq_probe, name, lambda: _fake_probe_line("pass", "hard"))
    monkeypatch.setattr(prereq_probe, "probe_git", lambda: _fake_probe_line("fail", "hard"))
    assert setup_mod.run_preflight() == 1


def test_run_preflight_advisory_failure_still_exits_zero(setup_mod, monkeypatch):
    from coordinator_core.install import prereq_probe

    for name in setup_mod._PREFLIGHT_PROBE_NAMES:
        monkeypatch.setattr(prereq_probe, name, lambda: _fake_probe_line("pass", "hard"))
    monkeypatch.setattr(prereq_probe, "probe_uv", lambda: _fake_probe_line("warn", "advisory"))
    assert setup_mod.run_preflight() == 0


@pytest.mark.usefixtures("published_engine")
def test_main_register_only_does_not_provision_dependencies(setup_mod, monkeypatch, tmp_path):
    """`--register-only` is registration + verification; PROVISIONING is neither.

    The box you reach for this flag on is the one where an install cannot complete —
    no network, no write permission, a guarded interpreter. Running provisioning
    anyway exits before `register_agent_klabauter_root`, so the registration the operator
    asked for silently does not happen. Measured live: a `files.pythonhosted.org`
    read timeout aborted a `--register-only` run on a container whose engine
    imported fine.
    """
    calls = []

    def _boom(*a, **k):  # pragma: no cover - must never run
        calls.append("provision_deps")
        raise AssertionError("provision_deps ran under --register-only")

    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    monkeypatch.setattr(setup_mod, "provision_deps", _boom)
    monkeypatch.setattr(setup_mod, "resolve_python", lambda: "/usr/bin/python3")
    monkeypatch.setattr(setup_mod, "derive_deps", lambda _p: (["dep==1"], ["dep"]))
    monkeypatch.setattr(
        setup_mod, "register_agent_klabauter_root", lambda root, *a, **k: (calls.append("register"), root)[1]
    )
    monkeypatch.setattr(setup_mod, "offer_warm_opt_in", lambda *a, **k: None)
    monkeypatch.setattr(
        setup_mod,
        "verify_coordinator_core_importable",
        lambda *a, **k: calls.append("verify"),
    )
    monkeypatch.setattr(setup_mod, "check_dialect_guard_armed", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "run_health_probe", lambda *a, **k: False)
    monkeypatch.setattr(
        setup_mod, "_register_only_forwarder_item", lambda root: types.SimpleNamespace(ok=True, line=lambda: "ok")
    )

    assert setup_mod.main(["--register-only", "--i-am-agent"]) == 0
    assert "provision_deps" not in calls
    assert calls == ["register", "verify"]


def _stub_deps_only(setup_mod, monkeypatch, tmp_path, engine_py):
    calls = []
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    monkeypatch.setattr(setup_mod, "resolve_python", lambda: sys.executable)
    monkeypatch.setattr(setup_mod, "resolve_agent_klabauter_root", lambda repo_root, args: (tmp_path, "test"))
    monkeypatch.setattr(setup_mod, "resolve_repo_identity", lambda root: setup_mod.IDENTITY_MIRROR)
    monkeypatch.setattr(
        setup_mod,
        "provision_deps",
        lambda *a, **k: (calls.append("provision_deps"), (engine_py, ["dep"]))[1],
    )

    def _boom(name):
        def _f(*a, **k):  # pragma: no cover - must never run
            calls.append(name)
            raise AssertionError(f"{name} ran under --deps-only")

        return _f

    monkeypatch.setattr(setup_mod, "_relaunch_under_provisioned_pin", _boom("relaunch"))
    monkeypatch.setattr(setup_mod, "register_agent_klabauter_root", _boom("register"))
    monkeypatch.setattr(setup_mod, "verify_coordinator_core_importable", _boom("verify"))
    return calls


def test_parse_args_deps_only(setup_mod):
    assert setup_mod.parse_args(["--deps-only", "--i-am-agent"]).deps_only is True
    assert setup_mod.parse_args(["--i-am-agent"]).deps_only is False


@pytest.mark.parametrize("other", ["--check", "--register-only"])
def test_parse_args_deps_only_excludes_check_and_register_only(setup_mod, other):
    with pytest.raises(setup_mod.ArgError):
        setup_mod.parse_args(["--deps-only", other, "--i-am-agent"])


def test_main_deps_only_provisions_and_exits_without_registration(setup_mod, monkeypatch, tmp_path, capsys):
    calls = _stub_deps_only(setup_mod, monkeypatch, tmp_path, sys.executable)
    assert setup_mod.main(["--deps-only", "--i-am-agent"]) == 0
    assert calls == ["provision_deps"]
    assert "FAIL" not in capsys.readouterr().err


def test_main_deps_only_fails_when_deps_land_in_another_interpreter(setup_mod, monkeypatch, tmp_path, capsys):
    other = str(tmp_path / "venv" / "bin" / "python")
    calls = _stub_deps_only(setup_mod, monkeypatch, tmp_path, other)
    assert setup_mod.main(["--deps-only", "--i-am-agent"]) == 1
    assert calls == ["provision_deps"]
    err = capsys.readouterr().err
    assert "FAIL [deps]" in err and other in err


@pytest.mark.usefixtures("published_engine")
def test_main_without_register_only_still_provisions(setup_mod, monkeypatch, tmp_path):
    """The skip is scoped to the flag — an ordinary run must still provision."""
    calls = []
    monkeypatch.setattr(
        setup_mod,
        "provision_deps",
        lambda *a, **k: (calls.append("provision_deps"), (sys.executable, ["dep"]))[1],
    )
    _stub_main_beyond_provisioning(setup_mod, monkeypatch, tmp_path)

    assert setup_mod.main(["--i-am-agent"]) == 0
    assert calls == ["provision_deps"]


@pytest.mark.parametrize(
    ("identity", "expected"),
    [("engine-authoring", False), ("engine-mirror", True), (None, False)],
)
@pytest.mark.usefixtures("published_engine")
def test_main_only_the_published_checkout_installs_the_engine(setup_mod, monkeypatch, identity, expected, tmp_path):
    """PM ruling, regressed repeatedly: a dev-tree run must never editable-
    install itself into the box's shared interpreters. Pins the identity ->
    `installs_engine` wiring at the one call site that decides it."""
    seen = {}

    def _capture(*a, **k):
        seen["installs_engine"] = k.get("installs_engine")
        return sys.executable, ["dep"]

    monkeypatch.setattr(setup_mod, "provision_deps", _capture)
    monkeypatch.setattr(setup_mod, "resolve_repo_identity", lambda root: identity)
    _stub_main_beyond_provisioning(setup_mod, monkeypatch, tmp_path)

    assert setup_mod.main(["--i-am-agent"]) == 0
    assert seen["installs_engine"] is expected


def _stub_main_beyond_provisioning(setup_mod, monkeypatch, tmp_path):
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    # The ordinary path spawns `<py> --version` for real; a POSIX-only literal
    # here fails on Windows before provisioning is ever reached.
    monkeypatch.setattr(setup_mod, "resolve_python", lambda: sys.executable)
    monkeypatch.setattr(setup_mod, "check_git_version", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "apply_git_perf_config", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "handle_test_tooling", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "fleet_test_env_lines", lambda *a, **k: [])
    monkeypatch.setattr(setup_mod, "print_symbols_extra_hint", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "check_coordinator_claude_dep", lambda *a, **k: None)
    monkeypatch.setattr(
        setup_mod, "check_governed_authoring_surfaces_manifest", lambda *a, **k: None
    )
    monkeypatch.setattr(setup_mod, "register_agent_klabauter_root", lambda root, *a, **k: root)
    monkeypatch.setattr(setup_mod, "offer_warm_opt_in", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "verify_coordinator_core_importable", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "check_dialect_guard_armed", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "run_health_probe", lambda *a, **k: False)
    monkeypatch.setattr(setup_mod, "ensure_settings_home_bin_on_user_path", lambda *a, **k: False)
    for name in (
        "install_bin_forwarders", "install_warm_door",
        "register_live_plugin_root",
        "install_percolate_identity",
        "install_machine_identity", "install_host_sampler_task",
        "install_verify_settings_home",
        # Every remaining main() step writes real machine state (bytecode precompile,
        # receipt, hook-plane verdict, content-root migration); none is under test here.
        "migrate_legacy_content_root", "seed_heavy_admission_defaults",
        "seed_gem_cross_repo_commit_default", "repair_status_lines",
        "refresh_group_em_home", "migrate_group_em_inbox",
        "apply_transcript_retention_default", "install_global_doctrine_files",
        "apply_need_to_have_tools", "install_host_doctrine_slots",
        "install_precompiled_bytecode", "install_general_work_ensure", "install_box_capability",
        "install_box_identity",
        "install_repo_discovery", "install_record_receipt", "install_write_hook_plane_verdict",
        "run_engine_floor_decide",
    ):
        monkeypatch.setattr(setup_mod, name, lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "apply_settings_manifest_env", lambda *a, **k: True)
    monkeypatch.setattr(setup_mod, "enroll_device_in_unimatrix", lambda *a, **k: True)


_SETTINGS_ENV_CHECKER = """
import json, sys
path = sys.argv[sys.argv.index("--settings") + 1]
assert "--apply" in sys.argv
try:
    doc = json.load(open(path))
except FileNotFoundError:
    doc = {}
doc.setdefault("env", {})["CLAUDE_CODE_ENABLE_TODO_TOOLS"] = "1"
json.dump(doc, open(path, "w"))
print(json.dumps({"applied": ["CLAUDE_CODE_ENABLE_TODO_TOOLS"], "findings": []}))
"""


def _plant_settings_env_plugin(setup_mod, monkeypatch, tmp_path, body):
    plugin = tmp_path / "plugin"
    (plugin / "bin").mkdir(parents=True)
    (plugin / "bin" / "check-settings-env.py").write_text(body)
    monkeypatch.setattr(
        setup_mod, "_resolve_coordinator_claude_root", lambda *a, **k: (plugin, None)
    )
    monkeypatch.setattr(setup_mod, "_resolve_plugin_root_for_machine_local", lambda p: p)
    cfg = tmp_path / "claude"
    cfg.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    return cfg


def test_apply_settings_manifest_env_writes_defaults_and_repairs_drift(setup_mod, monkeypatch, tmp_path):
    cfg = _plant_settings_env_plugin(setup_mod, monkeypatch, tmp_path, _SETTINGS_ENV_CHECKER)
    (cfg / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "0"}}))
    repo_root = Path(setup_mod.__file__).resolve().parent.parent
    assert setup_mod.apply_settings_manifest_env(repo_root, repo_root, None) is True
    env = json.loads((cfg / "settings.json").read_text())["env"]
    assert env["CLAUDE_CODE_ENABLE_TODO_TOOLS"] == "1"


def test_apply_settings_manifest_env_fails_loudly_on_nonzero_exit(setup_mod, monkeypatch, tmp_path, capsys):
    _plant_settings_env_plugin(
        setup_mod, monkeypatch, tmp_path,
        "import json, sys\nprint(json.dumps({'applied': [], 'findings': "
        "[{'var': 'X', 'kind': 'wrong-value'}]}))\nsys.exit(1)\n",
    )
    repo_root = Path(setup_mod.__file__).resolve().parent.parent
    assert setup_mod.apply_settings_manifest_env(repo_root, repo_root, None) is False
    assert "X (wrong-value)" in capsys.readouterr().err


def test_main_preflight_flag_short_circuits_before_flag_pair_gate(setup_mod, monkeypatch):
    from coordinator_core.install import prereq_probe

    for name in setup_mod._PREFLIGHT_PROBE_NAMES:
        monkeypatch.setattr(prereq_probe, name, lambda: _fake_probe_line("pass", "hard"))
    assert setup_mod.main(["--preflight", "--skip-dep-check"]) == 0


# ---------------------------------------------------------------------------
# resolve_python — branch behavior with a monkeypatched sys.version_info
# ---------------------------------------------------------------------------


def test_resolve_python_returns_sys_executable_when_already_311_plus(setup_mod, monkeypatch):
    monkeypatch.setattr(setup_mod.sys, "version_info", (3, 12, 0))
    assert setup_mod.resolve_python() == setup_mod.sys.executable


def test_resolve_python_fails_fast_below_311_naming_interpreter(setup_mod, monkeypatch, capsys):
    monkeypatch.setattr(setup_mod.sys, "version_info", (3, 9, 6))
    monkeypatch.setattr(setup_mod.sys, "executable", "/usr/bin/python3")

    def no_exec(*a, **k):  # a re-exec fallback must not exist
        raise AssertionError("must not re-exec into another interpreter")

    monkeypatch.setattr(setup_mod.os, "execvp", no_exec)
    with pytest.raises(SystemExit) as exc_info:
        setup_mod.resolve_python()
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "/usr/bin/python3" in err and "3.9.6" in err and "3.11" in err
    assert "Nothing was written" in err


def test_entry_guard_precedes_coordinator_core_imports_and_any_write():
    """Module-level guard runs before the first `coordinator_core` import, and the
    guard function is the single version check (resolve_python delegates to it)."""
    src = _SETUP_PY_PATH.read_text(encoding="utf-8")
    guard_call = src.index("\n_require_python_311()")
    assert guard_call < src.index("\nfrom coordinator_core.")
    assert src.count("def _require_python_311") == 1


# ---------------------------------------------------------------------------
# AGENT_KLABAUTER_ROOT / coordinator-claude root resolution ladders
# ---------------------------------------------------------------------------


def _stub_engine_ladder(setup_mod, monkeypatch, *, stamped, ladder):
    """Pin the shim's stamp predicate and the engine ladder answer (test double)."""
    er = setup_mod._engine_root_module()
    shim = er._load_shim()
    monkeypatch.setattr(shim, "_is_stamped_engine_root", lambda p: Path(p) in stamped)
    monkeypatch.setattr(er, "coordinator_engine_root_with_class", lambda: ladder)


def test_resolve_agent_klabauter_root_flag_naming_a_stamped_engine_wins(
    setup_mod, monkeypatch, tmp_path
):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    _stub_engine_ladder(setup_mod, monkeypatch, stamped={tmp_path}, ladder=(None, "unresolved"))
    args = setup_mod.Args()
    args.agent_klabauter_root = str(tmp_path)
    root, source = setup_mod.resolve_agent_klabauter_root(Path("/repo"), args)
    assert root == tmp_path
    assert source == "--agent-klabauter-live-root flag"


def test_resolve_agent_klabauter_root_flag_naming_an_unstamped_tree_is_refused(
    setup_mod, monkeypatch, capsys
):
    """A agent-klabauter tree carries no engine stamp; the flag never names one."""
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    _stub_engine_ladder(setup_mod, monkeypatch, stamped=set(), ladder=("/engine", "x"))
    args = setup_mod.Args()
    args.agent_klabauter_root = "/flag/agent-klabauter-tree"
    with pytest.raises(SystemExit) as exc:
        setup_mod.resolve_agent_klabauter_root(Path("/repo"), args)
    assert exc.value.code == 1
    assert "agent-klabauter is never an engine" in capsys.readouterr().err


def test_resolve_agent_klabauter_root_retired_env_never_answers(setup_mod, monkeypatch, capsys):
    """AGENT_KLABAUTER_ROOT emits the retirement advisory once and never becomes the root."""
    monkeypatch.setenv("AGENT_KLABAUTER_ROOT", "/env/path")
    monkeypatch.setattr(
        setup_mod.sys.modules["coordinator_core.engine_root"],
        "_ENGINE_ROOT_FALLBACK_EMITTED",
        set(),
    )
    _stub_engine_ladder(
        setup_mod, monkeypatch, stamped=set(), ladder=("/published/engine", "registry")
    )
    args = setup_mod.Args()

    root, _source = setup_mod.resolve_agent_klabauter_root(Path("/repo"), args)
    assert "AGENT_KLABAUTER_ROOT is set but is NO LONGER HONOURED" in capsys.readouterr().err
    assert root == Path("/published/engine")
    assert root != Path("/env/path")

    setup_mod.resolve_agent_klabauter_root(Path("/repo"), args)
    assert capsys.readouterr().err == ""


def test_resolve_agent_klabauter_root_delegates_to_the_engine_ladder(setup_mod, monkeypatch):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    _stub_engine_ladder(
        setup_mod, monkeypatch, stamped=set(), ladder=("/current/path", "env-literal")
    )
    root, source = setup_mod.resolve_agent_klabauter_root(Path("/repo"), setup_mod.Args())
    assert root == Path("/current/path")
    assert source == "engine ladder (env-literal)"


def test_resolve_agent_klabauter_root_ignores_retired_name_when_current_set(setup_mod, monkeypatch):
    monkeypatch.setenv("AGENT_KLABAUTER_ROOT", "/stale/path")
    _stub_engine_ladder(setup_mod, monkeypatch, stamped=set(), ladder=("/current/path", "r"))
    root, _source = setup_mod.resolve_agent_klabauter_root(Path("/repo"), setup_mod.Args())
    assert root == Path("/current/path")


def test_resolve_agent_klabauter_root_repo_root_is_never_the_default(
    setup_mod, monkeypatch, capsys
):
    """No flag, no engine: the repo root (a agent-klabauter tree) is not a fallback."""
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    _stub_engine_ladder(setup_mod, monkeypatch, stamped=set(), ladder=(None, "unresolved"))
    with pytest.raises(SystemExit) as exc:
        setup_mod.resolve_agent_klabauter_root(Path("/repo"), setup_mod.Args())
    assert exc.value.code == 1
    assert "/repo" not in capsys.readouterr().out


def test_resolve_coordinator_claude_root_flag_wins(setup_mod, monkeypatch):
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    args = setup_mod.Args()
    args.coordinator_root = "/flag/coord"
    root, source = setup_mod._resolve_coordinator_claude_root(Path("/repo"), args)
    assert root == Path("/flag/coord")
    assert source.rung is setup_mod.CoordSourceRung.FLAG
    assert source.display == "--coordinator-root flag"


def test_resolve_coordinator_claude_root_sibling_default(setup_mod, monkeypatch):
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    # The content-root rung sits above sibling-dir and reads REAL machine
    # state. Stub it so this case exercises the bottom rung rather than
    # whatever this particular box happens to have recorded -- without this
    # the assertion below passes or fails depending on the developer's
    # machine, which is not a property a unit test may have.
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: None)
    args = setup_mod.Args()
    # /repo/agent-coordinator does not exist on any box running this test --
    # exercises the honesty-gated branch (C1Cc) alongside the rung-selection
    # itself, so the suffix is asserted rather than a bare source string.
    root, source = setup_mod._resolve_coordinator_claude_root(Path("/repo/agent-klabauter"), args)
    assert root == Path("/repo/agent-coordinator")
    assert source.rung is setup_mod.CoordSourceRung.SIBLING_DIR_DEFAULT
    assert source.is_unresolved is True
    assert source.display == "sibling-dir default [UNRESOLVED -- PATH DOES NOT EXIST]"


def test_resolve_coordinator_claude_root_sibling_default_verified_exists(setup_mod, monkeypatch, tmp_path):
    """When the sibling-dir guess DOES exist on disk, no unresolved suffix is
    added -- the honesty gate (C1Cc) only flags the fabrication, it does not
    penalize a guess that happens to be correct."""
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: None)
    repo_root = tmp_path / "agent-klabauter"
    repo_root.mkdir()
    (tmp_path / "agent-coordinator").mkdir()
    args = setup_mod.Args()
    root, source = setup_mod._resolve_coordinator_claude_root(repo_root, args)
    assert root == tmp_path / "agent-coordinator"
    assert source.rung is setup_mod.CoordSourceRung.SIBLING_DIR_DEFAULT
    assert source.is_unresolved is False
    assert source.display == "sibling-dir default"


def test_sibling_default_ignores_lone_coordinator_claude_folder(setup_mod, monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: None)
    repo_root = tmp_path / "agent-klabauter"
    repo_root.mkdir()
    (tmp_path / "coordinator-claude").mkdir()
    root, source = setup_mod._resolve_coordinator_claude_root(repo_root, setup_mod.Args())
    assert root == tmp_path / "agent-coordinator"
    assert source.is_unresolved is True


def test_unresolved_sibling_hint_clones_agent_coordinator(setup_mod, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: None)
    monkeypatch.setattr(
        "coordinator_core.bash_guards._write_bump_applicability.target_is_publish_destination",
        lambda target_root, env=None: False,
    )
    repo_root = tmp_path / "agent-klabauter"
    repo_root.mkdir()
    (tmp_path / "coordinator-claude").mkdir()
    with pytest.raises(SystemExit) as exc_info:
        setup_mod.check_coordinator_claude_dep(repo_root, setup_mod.Args())
    assert exc_info.value.code == setup_mod.EXIT_HARD_DEP_MISSING
    err = capsys.readouterr().err
    assert f"git clone https://github.com/dbc-oduffy/agent-coordinator {tmp_path / 'agent-coordinator'}" in err
    assert "dbc-oduffy/coordinator-claude" not in err


# The two tests above only assert on
# `_resolve_coordinator_claude_root`'s RETURN VALUE; neither drives
# `check_coordinator_claude_dep`, the only consumer of the honesty suffix and
# the only thing a fresh-OSS-box stranger ever sees. That gap is why MAJOR-1
# (the `==` vs decorated-string equality break) landed green.
def test_check_coordinator_claude_dep_unresolved_sibling_default_prints_git_clone(
    setup_mod, monkeypatch, capsys
):
    """The exact fresh-OSS-box path: no override, no content root resolves,
    sibling guess does not exist on disk ->
    `check_coordinator_claude_dep` must still print the `git clone`
    remediation and must NOT claim a --coordinator-root/COORDINATOR_CLAUDE_ROOT
    location the stranger never provided."""
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: None)
    monkeypatch.setattr(
        "coordinator_core.bash_guards._write_bump_applicability.target_is_publish_destination",
        lambda target_root, env=None: False,
    )
    args = setup_mod.Args()
    with pytest.raises(SystemExit) as exc_info:
        setup_mod.check_coordinator_claude_dep(Path("/repo/agent-klabauter"), args)
    assert exc_info.value.code == setup_mod.EXIT_HARD_DEP_MISSING
    stderr = capsys.readouterr().err
    assert "git clone" in stderr
    assert "the provided --coordinator-root" not in stderr


# Defect class fix 2026-08-08 (state/debt-backlog/2026-08-08-a-decorated-
# string-is-used-as-a-control-91d15e71174a.yaml): the instance (MAJOR-1) was
# fixed by widening an `==` to `.startswith`, which is STILL a string-shape
# dependency and remains breakable by any future annotation appended to the
# display text. This test proves the class is closed, not merely the
# instance: it decorates the display string with an arbitrary NEW suffix no
# rung currently produces and asserts the git-clone remediation still fires
# -- against the OLD (pre-fix) shape, where `check_coordinator_claude_dep`
# branched on `coord_source.startswith("sibling-dir default")`, this would
# still have passed (a decoration is a suffix), so it does not by itself
# discriminate old vs new shape; the discriminating property is that ANY
# possible decoration of `.display` -- prepended, inserted, or replacing the
# text outright -- cannot affect the branch, because the branch never reads
# `.display` at all. Asserting that mutating `.display` in place has zero
# effect on the exit path is what a purely string-shape branch could not
# have survived.
def test_check_coordinator_claude_dep_routes_on_rung_not_decorated_display(
    setup_mod, monkeypatch, capsys
):
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: None)
    monkeypatch.setattr(
        "coordinator_core.bash_guards._write_bump_applicability.target_is_publish_destination",
        lambda target_root, env=None: False,
    )

    real_resolver = setup_mod._resolve_coordinator_claude_root

    def _decorated_resolver(repo_root, args):
        candidate, source = real_resolver(repo_root, args)
        decorated = setup_mod.CoordSourceResolution(
            rung=source.rung,
            display=f"{source.display} [SOME FUTURE ANNOTATION NO CODE TODAY EXPECTS]",
            is_publish_mirror_rejected=source.is_publish_mirror_rejected,
            is_unresolved=source.is_unresolved,
        )
        return candidate, decorated

    monkeypatch.setattr(setup_mod, "_resolve_coordinator_claude_root", _decorated_resolver)

    args = setup_mod.Args()
    with pytest.raises(SystemExit) as exc_info:
        setup_mod.check_coordinator_claude_dep(Path("/repo/agent-klabauter"), args)
    assert exc_info.value.code == setup_mod.EXIT_HARD_DEP_MISSING
    stderr = capsys.readouterr().err
    assert "git clone" in stderr
    assert "the provided --coordinator-root" not in stderr


def test_resolve_coordinator_claude_root_prefers_content_root_over_sibling(
    setup_mod, monkeypatch, tmp_path
):
    """The content-root rung outranks the sibling-dir guess.

    Regression guard for the exit-90 outage: the content root recorded the real
    checkout the whole time, the ladder never read it, and the resolver fell
    through to a sibling path that does not exist on this machine.
    """
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    recorded = tmp_path / "content-clone"
    recorded.mkdir()
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: recorded)
    args = setup_mod.Args()
    root, source = setup_mod._resolve_coordinator_claude_root(Path("/repo/agent-klabauter"), args)
    assert root == recorded
    assert source.rung is setup_mod.CoordSourceRung.CONTENT_ROOT
    assert source.display == "content root (repos.content_root)"


def test_explicit_override_still_outranks_content_root(setup_mod, monkeypatch, tmp_path):
    """An operator's explicit --coordinator-root is never overridden by the
    content root -- that rung sits BELOW the flag and env rungs."""
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(
        setup_mod, "_coordinator_root_from_content_root", lambda: tmp_path / "recorded"
    )
    args = setup_mod.Args()
    args.coordinator_root = str(tmp_path / "explicit")
    root, source = setup_mod._resolve_coordinator_claude_root(Path("/repo/agent-klabauter"), args)
    assert root == tmp_path / "explicit"
    assert source.rung is setup_mod.CoordSourceRung.FLAG
    assert source.display == "--coordinator-root flag"


# ---------------------------------------------------------------------------
# `_coordinator_root_from_content_root` direct coverage -- against a REDIRECTED
# settings-home (never the real one).
# ---------------------------------------------------------------------------


def _redirect_settings_home(monkeypatch, tmp_path, name="settings-home"):
    settings_home_dir = tmp_path / name
    (settings_home_dir / "machine-local").mkdir(parents=True)
    unrelated_home = tmp_path / f"{name}-unrelated-home"
    unrelated_home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home_dir))
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(unrelated_home))
    monkeypatch.setenv("USERPROFILE", str(unrelated_home))
    return settings_home_dir


def test_content_root_pointer_resolves_planted_pointer(setup_mod, monkeypatch, tmp_path):
    """A content-root pointer planted under a redirected settings-home resolves."""
    import coordinator_core.content_root as content_root

    settings_home_dir = _redirect_settings_home(monkeypatch, tmp_path)
    monkeypatch.setattr(content_root, "registry_get", lambda key: "")
    checkout = tmp_path / "content-checkout"
    _add_source_evidence(checkout)
    (settings_home_dir / "machine-local" / content_root.POINTER_NAME).write_text(
        str(checkout), encoding="utf-8"
    )
    assert setup_mod._coordinator_root_from_content_root() == checkout


def test_content_root_unset_returns_none(setup_mod, monkeypatch, tmp_path):
    """No key, no pointer, no installed plugin -> None, never a fabricated path."""
    import coordinator_core.content_root as content_root

    _redirect_settings_home(monkeypatch, tmp_path, "settings-home-empty")
    monkeypatch.setattr(content_root, "registry_get", lambda key: "")
    monkeypatch.setattr(content_root, "installed_plugin_root", lambda: "")
    assert setup_mod._coordinator_root_from_content_root() is None


def test_content_root_stale_value_returns_none(setup_mod, monkeypatch, tmp_path):
    """A recorded value naming a directory that is gone falls through, never pins."""
    import coordinator_core.content_root as content_root

    _redirect_settings_home(monkeypatch, tmp_path, "settings-home-stale")
    monkeypatch.setattr(
        content_root, "registry_get",
        lambda key: str(tmp_path / "gone") if key == content_root.CONTENT_ROOT_KEY else "",
    )
    assert setup_mod._coordinator_root_from_content_root() is None


def test_content_root_derives_plugin_root_from_clone_root(setup_mod, monkeypatch, tmp_path):
    """A clone root whose plugin source sits under `coordinator/` is derived down."""
    import coordinator_core.content_root as content_root

    _redirect_settings_home(monkeypatch, tmp_path, "settings-home-derive")
    clone = tmp_path / "dev-clone"
    _add_source_evidence(clone / "coordinator")
    monkeypatch.setattr(
        content_root, "registry_get",
        lambda key: str(clone) if key == content_root.CONTENT_ROOT_KEY else "",
    )
    root = setup_mod._coordinator_root_from_content_root()
    assert root == setup_mod._resolve_plugin_root_for_machine_local(clone)


def test_content_root_resolver_failure_is_advisory_not_fatal(setup_mod, monkeypatch, tmp_path, capsys):
    import coordinator_core.content_root as content_root

    def _boom():
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(content_root, "read_content_root", _boom)
    assert setup_mod._coordinator_root_from_content_root() is None
    assert "[ADVISORY] content-root resolution failed" in capsys.readouterr().err


def test_resolve_plugin_root_for_machine_local_oss_shape(setup_mod, tmp_path):
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text("{}")
    assert setup_mod._resolve_plugin_root_for_machine_local(tmp_path) == tmp_path


# ---------------------------------------------------------------------------
# Publish-mirror rejection (Defect fix 2026-08-07) — a registered
# publish.mirrors.*.path entry is never accepted as the coordinator-claude
# WORKING root, and a candidate lacking plugin-manifest evidence is rejected
# by check_coordinator_claude_dep even when it happens not to be a mirror.
# ---------------------------------------------------------------------------


def _add_source_evidence(path: Path) -> None:
    (path / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (path / ".claude-plugin" / "plugin.json").write_text("{}")
    (path / "commands").mkdir(parents=True, exist_ok=True)


def test_resolve_coordinator_claude_root_flags_registered_publish_mirror(setup_mod, monkeypatch, tmp_path):
    mirror = tmp_path / "coordinator-claude-mirror"
    mirror.mkdir()
    _add_source_evidence(mirror)
    monkeypatch.setattr(
        "coordinator_core.bash_guards._write_bump_applicability.target_is_publish_destination",
        lambda target_root, env=None: str(Path(target_root).resolve()) == str(mirror.resolve()),
    )
    args = setup_mod.Args()
    args.coordinator_root = str(mirror)
    root, source = setup_mod._resolve_coordinator_claude_root(tmp_path / "repo", args)
    assert root == mirror
    assert source.is_publish_mirror_rejected is True
    assert "[PUBLISH MIRROR -- REJECTED]" in source.display


def test_check_coordinator_claude_dep_exits_hard_on_publish_mirror(setup_mod, monkeypatch, tmp_path):
    mirror = tmp_path / "coordinator-claude-mirror"
    mirror.mkdir()
    _add_source_evidence(mirror)  # even WITH source evidence -- mirror rejection wins
    monkeypatch.setattr(
        "coordinator_core.bash_guards._write_bump_applicability.target_is_publish_destination",
        lambda target_root, env=None: str(Path(target_root).resolve()) == str(mirror.resolve()),
    )
    args = setup_mod.Args()
    args.coordinator_root = str(mirror)
    with pytest.raises(SystemExit) as exc_info:
        setup_mod.check_coordinator_claude_dep(tmp_path / "repo", args)
    assert exc_info.value.code == setup_mod.EXIT_HARD_DEP_MISSING


def _publisher_box(setup_mod, monkeypatch, tmp_path, registry):
    """Sibling default `<X>/agent-coordinator` is a registered mirror; `registry`
    is the fake flat registry served to `registry_get`."""
    x = tmp_path / "X"
    repo = x / "agent-klabauter"
    mirror = x / "agent-coordinator"
    repo.mkdir(parents=True, exist_ok=True)
    mirror.mkdir(exist_ok=True)
    _add_source_evidence(mirror)
    monkeypatch.setattr(
        "coordinator_core.bash_guards._write_bump_applicability.target_is_publish_destination",
        lambda target_root, env=None: str(Path(target_root).resolve()) == str(mirror.resolve()),
    )
    monkeypatch.setattr("coordinator_core.machine_resolver.registry_get", lambda key: registry.get(key))
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: None)
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    return repo, mirror


def test_sibling_mirror_resolves_content_source_from_registry(setup_mod, monkeypatch, tmp_path, capsys):
    source = tmp_path / "src" / "coordinator-claude"
    source.mkdir(parents=True)
    _add_source_evidence(source)
    repo, mirror = _publisher_box(
        setup_mod, monkeypatch, tmp_path,
        {"plugin.mirrors.agent-coordinator.source_path": str(source)},
    )
    root, res = setup_mod._resolve_coordinator_claude_root(repo, setup_mod.Args())
    assert root == source and root != mirror
    assert res.rung is setup_mod.CoordSourceRung.REGISTRY_CONTENT_SOURCE
    assert res.is_publish_mirror_rejected is False
    setup_mod.check_coordinator_claude_dep(repo, setup_mod.Args())  # no SystemExit(90)
    assert "PASS [hard] coordinator-claude" in capsys.readouterr().out


def test_content_root_key_wins_over_source_path_and_mirror_is_never_chosen(setup_mod, monkeypatch, tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    for d in (a, b):
        d.mkdir()
        _add_source_evidence(d)
    repo, mirror = _publisher_box(
        setup_mod, monkeypatch, tmp_path,
        {"engine.working_repos.content_root": str(a),
         "plugin.mirrors.agent-coordinator.source_path": str(b)},
    )
    assert setup_mod._resolve_coordinator_claude_root(repo, setup_mod.Args())[0] == a
    # content_root naming the mirror itself is skipped; source_path is used instead
    repo, mirror = _publisher_box(
        setup_mod, monkeypatch, tmp_path,
        {"engine.working_repos.content_root": str(tmp_path / "X" / "agent-coordinator"),
         "plugin.mirrors.agent-coordinator.source_path": str(b)},
    )
    assert setup_mod._resolve_coordinator_claude_root(repo, setup_mod.Args())[0] == b


def test_sibling_mirror_without_registry_source_still_exits_90_naming_the_keys(setup_mod, monkeypatch, tmp_path, capsys):
    repo, _ = _publisher_box(setup_mod, monkeypatch, tmp_path, {})
    with pytest.raises(SystemExit) as exc_info:
        setup_mod.check_coordinator_claude_dep(repo, setup_mod.Args())
    assert exc_info.value.code == setup_mod.EXIT_HARD_DEP_MISSING
    err = capsys.readouterr().err
    assert "plugin.mirrors.agent-coordinator.source_path" in err
    assert "engine.working_repos.content_root" in err
    assert "--skip-dep-check" not in err


def test_dead_content_root_is_skipped_with_advisory_and_falls_through(setup_mod, monkeypatch, tmp_path, capsys):
    b = tmp_path / "b"
    b.mkdir()
    _add_source_evidence(b)
    dead = tmp_path / "gone" / "coordinator-content-repo"
    repo, _ = _publisher_box(
        setup_mod, monkeypatch, tmp_path,
        {"engine.working_repos.content_root": str(dead),
         "plugin.mirrors.agent-coordinator.source_path": str(b)},
    )
    assert setup_mod._resolve_coordinator_claude_root(repo, setup_mod.Args())[0] == b
    assert "engine.working_repos.content_root" in capsys.readouterr().err


def test_dead_content_root_alone_names_the_mirror_and_retire_publisher(setup_mod, monkeypatch, tmp_path, capsys):
    repo, _ = _publisher_box(
        setup_mod, monkeypatch, tmp_path,
        {"engine.working_repos.content_root": str(tmp_path / "gone")},
    )
    with pytest.raises(SystemExit):
        setup_mod.check_coordinator_claude_dep(repo, setup_mod.Args())
    err = capsys.readouterr().err
    assert "PUBLISH MIRROR" in err
    assert "machine-local unset <key>" in err
    assert "--coordinator-root/COORDINATOR_CLAUDE_ROOT" not in err


def test_missing_root_error_names_the_rung_it_came_from(setup_mod, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        "coordinator_core.bash_guards._write_bump_applicability.target_is_publish_destination",
        lambda target_root, env=None: False,
    )
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: tmp_path / "nope")
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    with pytest.raises(SystemExit):
        setup_mod.check_coordinator_claude_dep(tmp_path / "repo", setup_mod.Args())
    err = capsys.readouterr().err
    assert "resolved from: content root (repos.content_root)" in err
    assert "--coordinator-root/COORDINATOR_CLAUDE_ROOT location" not in err


def test_check_coordinator_claude_dep_rejects_bare_directory_no_evidence(setup_mod, monkeypatch, tmp_path):
    bare = tmp_path / "just-a-directory"
    bare.mkdir()
    monkeypatch.setattr(
        "coordinator_core.bash_guards._write_bump_applicability.target_is_publish_destination",
        lambda target_root, env=None: False,
    )
    args = setup_mod.Args()
    args.coordinator_root = str(bare)
    with pytest.raises(SystemExit) as exc_info:
        setup_mod.check_coordinator_claude_dep(tmp_path / "repo", args)
    assert exc_info.value.code == setup_mod.EXIT_HARD_DEP_MISSING


def test_check_coordinator_claude_dep_passes_real_source_checkout_no_mirrors_registered(setup_mod, monkeypatch, tmp_path):
    # OSS case -- no publish mirrors registered anywhere -- must resolve
    # normally, never a new failure mode.
    real_source = tmp_path / "coordinator-claude"
    real_source.mkdir()
    _add_source_evidence(real_source)
    monkeypatch.setattr(
        "coordinator_core.bash_guards._write_bump_applicability.target_is_publish_destination",
        lambda target_root, env=None: False,
    )
    args = setup_mod.Args()
    args.coordinator_root = str(real_source)
    setup_mod.check_coordinator_claude_dep(tmp_path / "repo", args)  # must not raise


def test_resolve_plugin_root_for_machine_local_doe_clone_shape(setup_mod, tmp_path):
    """A dev clone resolves on the artifact the caller actually needs.

    The fixture builds `templates/bin/_machine_local.py` because that is what
    `resolve_machine_local_cli` consumes downstream. It used to build
    `coordinator/CLAUDE.md` instead — see the sibling regression test below for
    why that proxy stopped working.
    """
    (tmp_path / "coordinator" / "templates" / "bin").mkdir(parents=True)
    (tmp_path / "coordinator" / "templates" / "bin" / "_machine_local.py").write_text("")
    assert setup_mod._resolve_plugin_root_for_machine_local(tmp_path) == tmp_path / "coordinator"


def test_retired_claude_md_alone_does_not_resolve_a_plugin_root(setup_mod, tmp_path):
    """Regression guard: `coordinator/CLAUDE.md` is NOT evidence of a plugin root.

    DoE retired that file (`e8f9051db`). While this probe still keyed on it, the
    real dev clone resolved to None and `install_bin_forwarders` skipped with a
    "no templates/ dir" advisory — so `scripts/setup.py` exited 0 having installed
    no forwarders at all. Resolving on a doctrine file that a sibling repo is free
    to retire is the defect; this test pins that it no longer does.
    """
    (tmp_path / "coordinator").mkdir()
    (tmp_path / "coordinator" / "CLAUDE.md").write_text("# doc")
    assert setup_mod._resolve_plugin_root_for_machine_local(tmp_path) is None


def test_resolve_plugin_root_for_machine_local_no_match(setup_mod, tmp_path):
    assert setup_mod._resolve_plugin_root_for_machine_local(tmp_path) is None


# ---------------------------------------------------------------------------
# ensure_percolate_identity — idempotent generator, never overwrites
# ---------------------------------------------------------------------------


def test_ensure_percolate_identity_creates_when_absent(setup_mod, tmp_path):
    settings_home = tmp_path / "settings-home"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    path, status = setup_mod.ensure_percolate_identity(settings_home, repo_root)

    assert status == "created"
    assert path == settings_home / ".percolate-identity"
    assert path.is_file()
    content = path.read_text()
    assert "PERSONAL_EXPECTED_PATTERNS=(" in content
    assert "PERSONAL_REVIEW_PATTERNS=(" in content
    assert "PERSONAL_ALLOW_TOKENS=(" in content


def test_ensure_percolate_identity_idempotent_does_not_overwrite(setup_mod, tmp_path):
    settings_home = tmp_path / "settings-home"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    settings_home.mkdir()
    sentinel = settings_home / ".percolate-identity"
    sentinel.write_text("# hand-edited, reviewed identity config\n")

    path, status = setup_mod.ensure_percolate_identity(settings_home, repo_root)

    assert status == "exists"
    assert path == sentinel
    assert path.read_text() == "# hand-edited, reviewed identity config\n"


def test_ensure_percolate_identity_second_call_is_noop(setup_mod, tmp_path):
    settings_home = tmp_path / "settings-home"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    setup_mod.ensure_percolate_identity(settings_home, repo_root)
    first_content = (settings_home / ".percolate-identity").read_text()

    path, status = setup_mod.ensure_percolate_identity(settings_home, repo_root)

    assert status == "exists"
    assert path.read_text() == first_content


def _run_install_percolate_identity(setup_mod, tmp_path, monkeypatch, profile):
    import coordinator_core.machine_profile as mp

    settings_home = _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    monkeypatch.setattr(mp, "machine_profile", lambda: profile)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    agent_klabauter_root = Path(setup_mod.__file__).resolve().parent.parent
    setup_mod.install_percolate_identity(repo_root, agent_klabauter_root)
    return settings_home / ".percolate-identity"


def test_install_percolate_identity_skips_on_consumer_profile(setup_mod, tmp_path, monkeypatch, capsys):
    target = _run_install_percolate_identity(setup_mod, tmp_path, monkeypatch, "consumer")

    out = capsys.readouterr().out
    assert "PASS [percolate-identity]" not in out
    assert "SKIP [percolate-identity]" in out
    assert not target.exists()


def test_install_percolate_identity_still_generates_on_author_profile(setup_mod, tmp_path, monkeypatch, capsys):
    target = _run_install_percolate_identity(setup_mod, tmp_path, monkeypatch, "author")

    assert "PASS [percolate-identity] created" in capsys.readouterr().out
    assert target.is_file()


def test_derive_identity_hints_falls_back_to_placeholders_without_git(setup_mod, tmp_path, monkeypatch):
    # A repo_root with no .git directory and no reachable git binary must
    # still yield placeholder-shaped defaults, never an empty string.
    monkeypatch.setattr(
        setup_mod.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(OSError("git not found")),
    )
    hints = setup_mod._derive_identity_hints(tmp_path)
    assert hints["author_name"] == "YOUR_NAME_HERE"
    assert hints["org_slug"] == "your-github-org"
    assert hints["hostname_slug"]  # hostname probe still runs; never empty


# ---------------------------------------------------------------------------
# install_machine_identity -- install-time coordinator.machine_slug /
# coordinator.contributor_slug registry population (de-bash spawn-
# amplification hardening, 2026-08-05: "pay the find-out-where-we-are tax
# once, at install"). machine_resolver.compute_*_live and
# coordinator_core.install._shared.resolve_machine_local_cli are monkeypatched
# directly on their owning modules (install_machine_identity imports both
# names function-local, so patching the module attribute before the call is
# picked up at call time) -- subprocess.run is faked on setup.py's own module
# global, same idiom as test_derive_identity_hints above.
# ---------------------------------------------------------------------------


def test_install_machine_identity_writes_resolved_values(setup_mod, tmp_path, monkeypatch):
    import coordinator_core.machine_resolver as mr
    from coordinator_core.install import _shared

    monkeypatch.setattr(mr, "compute_machine_live", lambda: "testmachine")
    monkeypatch.setattr(mr, "compute_contributor_live", lambda: "testcontrib")
    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: ["machine-local"])

    calls = []

    def _fake_run(argv, **kwargs):
        calls.append(argv)
        return setup_mod.subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(setup_mod.machine_local_spawn, "run_bounded", _fake_run)

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    args = setup_mod.Args()

    setup_mod.install_machine_identity(repo_root, agent_klabauter_root, args)

    assert calls == [
        ["machine-local", "set", "coordinator.machine_slug", "testmachine"],
        ["machine-local", "set", "coordinator.contributor_slug", "testcontrib"],
    ]


def test_install_machine_identity_skips_unresolved_values(setup_mod, tmp_path, monkeypatch):
    # Neither value resolvable live (no git identity / hostname) -- must
    # write NOTHING rather than persisting "unknown" as if it were real.
    import coordinator_core.machine_resolver as mr
    from coordinator_core.install import _shared

    monkeypatch.setattr(mr, "compute_machine_live", lambda: "unknown")
    monkeypatch.setattr(mr, "compute_contributor_live", lambda: "unknown")
    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: ["machine-local"])

    calls = []
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        lambda argv, **k: calls.append(argv) or setup_mod.subprocess.CompletedProcess(argv, 0),
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    args = setup_mod.Args()

    setup_mod.install_machine_identity(repo_root, agent_klabauter_root, args)

    assert calls == []


def test_install_machine_identity_advisory_when_machine_local_absent(setup_mod, tmp_path, monkeypatch):
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)

    called = {"n": False}
    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: called.__setitem__("n", True))

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    args = setup_mod.Args()

    setup_mod.install_machine_identity(repo_root, agent_klabauter_root, args)

    assert called["n"] is False  # advisory return, no subprocess attempted


def test_install_machine_identity_idempotent_against_real_cli(setup_mod, tmp_path_factory, tmp_path, monkeypatch):
    """Finding 3 (P2, code-reviewer) — the mocked idempotency test above only
    proves `install_machine_identity` issues the same argv twice; it cannot
    tell whether `machine-local set` itself appends a duplicate key or
    updates in place, which is the commit message's actual idempotency
    claim. This test runs the REAL `machine-local set` CLI (resolved via
    `resolve_machine_local_cli`, unmocked) against an isolated scratch
    registry — `coordinator_core.testing.registry_sandbox.sandbox_registry_dir`
    points `MACHINE_LOCAL_REGISTRY_DIR` at a per-test tmp dir seeded from the
    live registry (same idiom as `coordinator/tests/test_new_project_scaffold.py`),
    so the write is real but contained; the live registry is never touched.
    Only `compute_*_live` are stubbed (git-identity resolution is exercised
    elsewhere); `subprocess.run` is NOT mocked here.

    """
    import coordinator_core.machine_resolver as mr
    from coordinator_core.install._shared import resolve_machine_local_cli
    from coordinator_core.testing.registry_sandbox import sandbox_registry_dir

    #: Unlike every other test in this module, this one drives the REAL CLI
    #: rather than a mocked `subprocess.run`, so it inherits that CLI's
    #: resolution ladder as a precondition -- and its last rung is
    #: `machine-local` on PATH, which a bare CI image or a fresh sandbox need
    #: not have. Skip loudly rather than fail: an unresolvable CLI means the
    #: environment cannot host this test, which is a different fact from the
    #: idempotency property under test being false. Same graceful-skip
    #: precedent as `coordinator/tests/test_new_project_scaffold.py`, whose
    #: sandbox idiom this test already borrows.
    if not resolve_machine_local_cli(None):
        pytest.skip("machine-local CLI not resolvable in this environment")

    registry_dir = sandbox_registry_dir(monkeypatch, tmp_path_factory.mktemp("machine-local-registry"))

    monkeypatch.setattr(mr, "compute_machine_live", lambda: "realclitest-machine")
    monkeypatch.setattr(mr, "compute_contributor_live", lambda: "realclitest-contrib")

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    args = setup_mod.Args()

    setup_mod.install_machine_identity(repo_root, agent_klabauter_root, args)
    setup_mod.install_machine_identity(repo_root, agent_klabauter_root, args)

    registry_path = registry_dir / "registry.local.toml"
    contents = registry_path.read_text(encoding="utf-8")

    for key, value in (
        ("coordinator.machine_slug", "realclitest-machine"),
        ("coordinator.contributor_slug", "realclitest-contrib"),
    ):
        needle = f'"{key}"'
        occurrences = contents.count(needle)
        assert occurrences == 1, (
            f"expected exactly one '{key}' entry after two install runs, "
            f"found {occurrences} in:\n{contents}"
        )
        assert value in contents


def test_install_machine_identity_idempotent_across_two_runs(setup_mod, tmp_path, monkeypatch):
    import coordinator_core.machine_resolver as mr
    from coordinator_core.install import _shared

    monkeypatch.setattr(mr, "compute_machine_live", lambda: "testmachine")
    monkeypatch.setattr(mr, "compute_contributor_live", lambda: "testcontrib")
    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: ["machine-local"])

    calls = []
    monkeypatch.setattr(
        setup_mod.machine_local_spawn, "run_bounded",
        lambda argv, **k: calls.append(argv) or setup_mod.subprocess.CompletedProcess(argv, 0),
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    args = setup_mod.Args()

    setup_mod.install_machine_identity(repo_root, agent_klabauter_root, args)
    setup_mod.install_machine_identity(repo_root, agent_klabauter_root, args)

    # Two runs -> the SAME two `set` calls each time, no accumulation/duplication.
    assert calls == [
        ["machine-local", "set", "coordinator.machine_slug", "testmachine"],
        ["machine-local", "set", "coordinator.contributor_slug", "testcontrib"],
    ] * 2


def test_install_machine_identity_continues_past_nonzero_returncode(setup_mod, tmp_path, monkeypatch):
    """Finding 4 (P2, code-reviewer) — pin the non-fatal shape (mirrors
    `install_percolate_identity`): a nonzero `returncode` from `machine-local
    set` for the first key must not raise, must print the advisory to
    stderr, and must not stop the loop before the second key is attempted.
    """
    import coordinator_core.machine_resolver as mr
    from coordinator_core.install import _shared

    monkeypatch.setattr(mr, "compute_machine_live", lambda: "testmachine")
    monkeypatch.setattr(mr, "compute_contributor_live", lambda: "testcontrib")
    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: ["machine-local"])

    calls = []

    def _fake_run(argv, **kwargs):
        calls.append(argv)
        returncode = 1 if argv[-1] == "testmachine" else 0
        return setup_mod.subprocess.CompletedProcess(argv, returncode)

    monkeypatch.setattr(setup_mod.machine_local_spawn, "run_bounded", _fake_run)

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    args = setup_mod.Args()

    setup_mod.install_machine_identity(repo_root, agent_klabauter_root, args)  # must not raise

    assert calls == [
        ["machine-local", "set", "coordinator.machine_slug", "testmachine"],
        ["machine-local", "set", "coordinator.contributor_slug", "testcontrib"],
    ]


def test_install_machine_identity_continues_past_launch_failure(setup_mod, tmp_path, monkeypatch, capsys):
    """Finding 4 (P2, code-reviewer) — pin the non-fatal shape for the other
    uncovered branch: `subprocess.run` raising `OSError`/`TimeoutExpired`
    while launching `machine-local set` for the first key must not raise out
    of `install_machine_identity`, must print the advisory to stderr, and
    must still attempt the second key.
    """
    import coordinator_core.machine_resolver as mr
    from coordinator_core.install import _shared

    monkeypatch.setattr(mr, "compute_machine_live", lambda: "testmachine")
    monkeypatch.setattr(mr, "compute_contributor_live", lambda: "testcontrib")
    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: ["machine-local"])

    calls = []

    def _fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[-1] == "testmachine":
            return None
        return setup_mod.subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(setup_mod.machine_local_spawn, "run_bounded", _fake_run)

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    args = setup_mod.Args()

    setup_mod.install_machine_identity(repo_root, agent_klabauter_root, args)  # must not raise

    assert calls == [
        ["machine-local", "set", "coordinator.machine_slug", "testmachine"],
        ["machine-local", "set", "coordinator.contributor_slug", "testcontrib"],
    ]

    stderr = capsys.readouterr().err
    assert "registry write failed to launch" in stderr


# ---------------------------------------------------------------------------
# run_health_probe -- hard-severity failure detection (state/audits/
# 2026-08-05 registry-key mismatch task: "a required probe that cannot fail
# is not a probe"). subprocess.run is faked (same idiom as
# test_derive_identity_hints_falls_back_to_placeholders_without_git above)
# so these exercise the parsing/return-value contract without a real
# agent-klabauter-doctor-probe.py subprocess.
# ---------------------------------------------------------------------------


class _FakeCompletedProcess:
    def __init__(self, stdout: str, returncode: int):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


def _fake_probe_run(ndjson_lines, returncode):
    joined = "\n".join(ndjson_lines) + "\n"
    return lambda *a, **k: _FakeCompletedProcess(joined, returncode)


def test_run_health_probe_returns_false_when_all_probes_pass(setup_mod, tmp_path, monkeypatch, capsys):
    probe = tmp_path / "bin" / "agent-klabauter-doctor-probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("# fake probe\n")
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_probe_run(
            ['{"name": "agent-klabauter.root.resolve", "status": "pass", "severity": "hard", "detail": "", "remediation": "—"}'],
            0,
        ),
    )
    result = setup_mod.run_health_probe(tmp_path, sys.executable, agent_mode=False)
    assert result is False
    assert "ERROR" not in capsys.readouterr().err


def test_run_health_probe_returns_false_on_advisory_only_failure(setup_mod, tmp_path, monkeypatch, capsys):
    probe = tmp_path / "bin" / "agent-klabauter-doctor-probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("# fake probe\n")
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_probe_run(
            ['{"name": "agent-klabauter.schema.vendor_drift", "status": "fail", "severity": "advisory", "detail": "", "remediation": "—"}'],
            1,
        ),
    )
    result = setup_mod.run_health_probe(tmp_path, sys.executable, agent_mode=False)
    assert result is False
    err = capsys.readouterr().err
    assert "WARN" in err
    assert "ERROR" not in err


def test_run_health_probe_returns_true_on_hard_failure(setup_mod, tmp_path, monkeypatch, capsys):
    probe = tmp_path / "bin" / "agent-klabauter-doctor-probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("# fake probe\n")
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_probe_run(
            ['{"name": "agent-klabauter.root.resolve", "status": "fail", "severity": "hard", "detail": "boom", "remediation": "fix it"}'],
            1,
        ),
    )
    result = setup_mod.run_health_probe(tmp_path, sys.executable, agent_mode=False)
    assert result is True
    err = capsys.readouterr().err
    assert "ERROR" in err
    assert "HARD-severity" in err


def test_run_health_probe_hard_failure_detected_in_agent_mode_too(setup_mod, tmp_path, monkeypatch, capsys):
    # agent_mode skips the human-readable per-line loop entirely -- hard-
    # failure detection must not depend on that loop having run.
    probe = tmp_path / "bin" / "agent-klabauter-doctor-probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("# fake probe\n")
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_probe_run(
            ['{"name": "agent-klabauter.root.resolve", "status": "fail", "severity": "hard", "detail": "boom", "remediation": "fix it"}'],
            1,
        ),
    )
    result = setup_mod.run_health_probe(tmp_path, sys.executable, agent_mode=True)
    assert result is True


def test_run_health_probe_missing_probe_file_returns_false(setup_mod, tmp_path):
    # tmp_path has no bin/agent-klabauter-doctor-probe.py at all.
    result = setup_mod.run_health_probe(tmp_path, sys.executable, agent_mode=False)
    assert result is False


def test_run_health_probe_passes_required_only_flag(setup_mod, tmp_path, monkeypatch, capsys):
    """setup.py's argv to the probe contains --required-only (C4 spec)."""
    probe = tmp_path / "bin" / "agent-klabauter-doctor-probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("# fake probe\n")
    captured_argv: list[str] = []

    def _capture(argv, *a, **k):
        captured_argv.extend(argv)
        return _FakeCompletedProcess(
            '{"name": "agent-klabauter.root.resolve", "status": "pass", "severity": "hard", "detail": "", "remediation": "—"}\n',
            0,
        )

    monkeypatch.setattr(setup_mod.subprocess, "run", _capture)
    setup_mod.run_health_probe(tmp_path, sys.executable, agent_mode=False)
    assert "--required-only" in captured_argv
    assert "--step-zero" in captured_argv


def test_run_health_probe_names_the_triage_command_for_the_advisory_set(
    setup_mod, tmp_path, monkeypatch, capsys
):
    """Output names the runnable --triage command for the advisory set this
    narrowed run skips — a script invocation, not a slash command (cold path).
    """
    probe = tmp_path / "bin" / "agent-klabauter-doctor-probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("# fake probe\n")
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_probe_run(
            ['{"name": "agent-klabauter.root.resolve", "status": "pass", "severity": "hard", "detail": "", "remediation": "—"}'],
            0,
        ),
    )
    setup_mod.run_health_probe(tmp_path, sys.executable, agent_mode=False)
    out = capsys.readouterr().out
    assert "--triage" in out
    assert str(probe) in out


# ---------------------------------------------------------------------------
# resolve_repo_identity — this script is BOTH agent-klabauter's AND
# agent-klabauter's standalone installer; register_agent_klabauter_root must know
# which tree it is running from before deciding which machine-local key(s)
# to write (dispatch context: scripts/setup.py is not only agent-klabauter's
# installer but agent-klabauter's too —
# docs/plans/2026-07-31-claude-klabauter-oss-release.md § 150/626).
# ---------------------------------------------------------------------------


def _write_manifest(root: Path, repo_id: str) -> None:
    manifest_dir = root / "docs" / "install"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / "agent-install-manifest.json").write_text(
        json.dumps({"repo_id": repo_id})
    )


def test_resolve_repo_identity_agent_klabauter_manifest(setup_mod, tmp_path):
    _write_manifest(tmp_path, "agent-klabauter")
    assert setup_mod.resolve_repo_identity(tmp_path) == setup_mod.IDENTITY_AUTHORING


def test_resolve_repo_identity_klabauter_agents_md(setup_mod, tmp_path):
    (tmp_path / "AGENTS.md").write_text(
        "# agent-klabauter — Agent Entry Point\n\nSome body text.\n"
    )
    assert setup_mod.resolve_repo_identity(tmp_path) == setup_mod.IDENTITY_MIRROR


def test_resolve_repo_identity_klabauter_wins_over_agent_klabauter_manifest(setup_mod, tmp_path):
    # Both markers present (not a realistic tree today, but the klabauter
    # AGENTS.md check runs first and must not be starved by an also-present
    # agent-klabauter manifest).
    (tmp_path / "AGENTS.md").write_text("# agent-klabauter — Agent Entry Point\n")
    _write_manifest(tmp_path, "agent-klabauter")
    assert setup_mod.resolve_repo_identity(tmp_path) == setup_mod.IDENTITY_MIRROR


def test_resolve_repo_identity_unrelated_agents_md_falls_through(setup_mod, tmp_path):
    # An AGENTS.md that isn't klabauter's must not false-positive — falls
    # through to the agent-klabauter manifest check.
    (tmp_path / "AGENTS.md").write_text("# some other project\n")
    _write_manifest(tmp_path, "agent-klabauter")
    assert setup_mod.resolve_repo_identity(tmp_path) == setup_mod.IDENTITY_AUTHORING


def test_resolve_repo_identity_wrong_repo_id_is_not_agent_klabauter(setup_mod, tmp_path):
    _write_manifest(tmp_path, "some-other-repo")
    assert setup_mod.resolve_repo_identity(tmp_path) is None


def test_resolve_repo_identity_neither_marker_present(setup_mod, tmp_path):
    assert setup_mod.resolve_repo_identity(tmp_path) is None


def test_resolve_repo_identity_empty_agents_md_falls_through(setup_mod, tmp_path):
    (tmp_path / "AGENTS.md").write_text("")
    _write_manifest(tmp_path, "agent-klabauter")
    assert setup_mod.resolve_repo_identity(tmp_path) == setup_mod.IDENTITY_AUTHORING


def test_resolve_repo_identity_malformed_manifest_json_is_unresolved(setup_mod, tmp_path):
    manifest_dir = tmp_path / "docs" / "install"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "agent-install-manifest.json").write_text("{not valid json")
    assert setup_mod.resolve_repo_identity(tmp_path) is None


# ---------------------------------------------------------------------------
# register_agent_klabauter_root — identity-branched registration. Exercised via the
# machine-local-absent + override-pair-accepted degrade path (advisory, no
# subprocess), matching this file's own convention (see
# test_install_machine_identity_advisory_when_machine_local_absent) of not
# needing a real machine-local binary to prove which keys a caller intends
# to write.
# ---------------------------------------------------------------------------


def _override_args(setup_mod) -> "setup_mod.Args":
    args = setup_mod.Args()
    args.skip_dep_check = True
    args.accept_risk = True
    return args


def test_register_agent_klabauter_root_agent_klabauter_identity_writes_both_keys(setup_mod, tmp_path, monkeypatch, capsys):
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    called = {"n": False}
    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: called.__setitem__("n", True))

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write_manifest(repo_root, "agent-klabauter")
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, _override_args(setup_mod))

    assert called["n"] is False  # degrade path, no subprocess attempted
    out = capsys.readouterr().out
    assert "repos.agent_klabauter" in out
    assert "engine.working_repos.agent_klabauter" in out
    # The publisher CLIs resolve the authoring checkout through this key; the engine root
    # (agent_klabauter_root, the klabauter clone on a real box) holds none of them.
    assert f"set repos.agent_klabauter {repo_root.resolve()}" in out
    assert f"set repos.agent_klabauter {agent_klabauter_root}" not in out


def test_register_agent_klabauter_root_klabauter_identity_writes_only_klabauter_key(setup_mod, tmp_path, monkeypatch, capsys):
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    monkeypatch.setattr(setup_mod, "_discover_agent_klabauter_checkout", lambda repo_root: None)
    called = {"n": False}
    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: called.__setitem__("n", True))

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "AGENTS.md").write_text("# agent-klabauter — Agent Entry Point\n")
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, _override_args(setup_mod))

    assert called["n"] is False  # degrade path, no subprocess attempted
    out = capsys.readouterr().out
    assert "repos.agent_klabauter" in out
    assert "repos.agent_klabauter" not in out
    assert "engine.working_repos.agent_klabauter" not in out


def test_register_agent_klabauter_root_unresolved_identity_fails_loud(setup_mod, tmp_path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()  # no AGENTS.md, no docs/install manifest
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    with pytest.raises(SystemExit) as exc_info:
        setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, setup_mod.Args())

    assert exc_info.value.code == setup_mod.EXIT_REPO_IDENTITY_UNRESOLVED


def test_register_agent_klabauter_root_unresolved_identity_not_overridable(setup_mod, tmp_path):
    # Unlike the machine-local-absent guard, identity resolution is NOT
    # degradable via --skip-dep-check/--accept-missing-deps-risk -- a wrong
    # guess here poisons the working-repo discriminant, so the override pair
    # must not bypass it.
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    with pytest.raises(SystemExit) as exc_info:
        setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, _override_args(setup_mod))

    assert exc_info.value.code == setup_mod.EXIT_REPO_IDENTITY_UNRESOLVED


# The driver ends the process with `os._exit` so interpreter teardown flushes
# nothing: only an explicit flush before the hard exit lets the output land.
_HARD_EXIT_DRIVER = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("_hard_exit_driver", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)
scenario, repo_root, agent_klabauter_root = sys.argv[2], sys.argv[3], sys.argv[4]
if scenario == "machine-local-absent":
    from coordinator_core.install import _shared
    _shared.resolve_machine_local_cli = lambda plugin_root: None
print("STDOUT-BEFORE-EXIT")
try:
    from pathlib import Path
    mod.register_agent_klabauter_root(Path(agent_klabauter_root), "driver", Path(repo_root), mod.Args())
except SystemExit as exc:
    os._exit(exc.code)
os._exit(0)
"""


@pytest.mark.parametrize(
    ("scenario", "agents_md", "expected_code_name", "error_head", "error_tail"),
    [
        (
            "repo-identity-unresolved",
            False,
            "EXIT_REPO_IDENTITY_UNRESOLVED",
            "ERROR [hard] cannot determine repo identity",
            "  Checked: ",
        ),
        (
            "machine-local-absent",
            True,
            "EXIT_HARD_DEP_MISSING",
            "ERROR [hard] machine-local not found",
            "    --skip-dep-check --accept-missing-deps-risk",
        ),
    ],
)
@pytest.mark.spawns_process
@pytest.mark.cadence
def test_hard_exit_error_block_survives_redirected_output(
    setup_mod, tmp_path, scenario, agents_md, expected_code_name, error_head, error_tail
):
    import subprocess

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    if agents_md:
        (repo_root / "AGENTS.md").write_text("# agent-klabauter — Agent Entry Point\n", encoding="utf-8")
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    log = tmp_path / "install.log"

    with log.open("wb") as fh:
        proc = subprocess.run(
            [sys.executable, "-c", _HARD_EXIT_DRIVER, str(_SETUP_PY_PATH), scenario, str(repo_root), str(agent_klabauter_root)],
            stdout=fh,
            stderr=subprocess.STDOUT,
            cwd=str(_SETUP_PY_PATH.parents[1]),
            env={k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"},
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    text = log.read_text(encoding="utf-8")
    assert proc.returncode == getattr(setup_mod, expected_code_name), text
    assert "STDOUT-BEFORE-EXIT" in text
    assert error_head in text
    assert error_tail in text


# ---------------------------------------------------------------------------
# register_agent_klabauter_root / _discover_klabauter_root — dual-boot auto-arm.
# docs/plans/2026-08-12-auto-arm-the-dual-boot-for-agent-klabauter-instal.md C1,
# AC1-AC4 plus the discovery ladder's order and rejection guarantees that
# back "AC2 over AC1" (never write a guessed or wrong path).
# ---------------------------------------------------------------------------


def test_register_agent_klabauter_root_agent_klabauter_seeds_klabauter_when_discoverable(
    setup_mod, tmp_path, monkeypatch, capsys
):
    # AC1: a discoverable klabauter checkout is auto-armed with the
    # DISCOVERED path, not the agent-klabauter root being installed.
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    called = {"n": False}
    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: called.__setitem__("n", True))

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write_manifest(repo_root, "agent-klabauter")
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    discovered = tmp_path / "discovered-klabauter"
    discovered.mkdir()
    monkeypatch.setattr(
        setup_mod, "_discover_klabauter_root", lambda repo_root, plugin_root: str(discovered)
    )

    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, _override_args(setup_mod))

    assert called["n"] is False  # degrade path, no subprocess attempted
    out = capsys.readouterr().out
    assert f"repos.agent_klabauter {discovered}" in out
    assert f"repos.agent_klabauter {agent_klabauter_root}" not in out


def test_register_agent_klabauter_root_agent_klabauter_no_klabauter_key_when_undiscoverable(
    setup_mod, tmp_path, monkeypatch, capsys
):
    # AC2: no discoverable klabauter checkout -> install completes normally
    # and the key is ABSENT entirely, never written empty or guessed.
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    called = {"n": False}
    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: called.__setitem__("n", True))

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write_manifest(repo_root, "agent-klabauter")
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    monkeypatch.setattr(
        setup_mod, "_discover_klabauter_root", lambda repo_root, plugin_root: None
    )

    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, _override_args(setup_mod))

    assert called["n"] is False
    out = capsys.readouterr().out
    assert "repos.agent_klabauter" not in out
    assert "repos.agent_klabauter" in out
    assert "engine.working_repos.agent_klabauter" in out


def test_register_agent_klabauter_root_klabauter_identity_never_calls_discover(
    setup_mod, tmp_path, monkeypatch, capsys
):
    # AC3: the agent-klabauter branch is byte-identical -- exactly one key,
    # neither agent_klabauter key, and _discover_klabauter_root is NEVER
    # invoked on this path (the PM ruling that this user must never
    # encounter the dual-boot concept, asserted structurally).
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    called = {"n": False}
    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: called.__setitem__("n", True))

    discover_called = {"n": False}

    def _spy_discover(repo_root, plugin_root):
        discover_called["n"] = True
        return None

    monkeypatch.setattr(setup_mod, "_discover_klabauter_root", _spy_discover)
    monkeypatch.setattr(setup_mod, "_discover_agent_klabauter_checkout", lambda repo_root: None)

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "AGENTS.md").write_text("# agent-klabauter — Agent Entry Point\n")
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, _override_args(setup_mod))

    assert called["n"] is False
    assert discover_called["n"] is False
    out = capsys.readouterr().out
    # Finding 5 (staff-eng C8 review): `engine.target` now precedes
    # `repos.agent_klabauter` so a mid-loop failure leaves the safe
    # target-without-mirror residue, not the false-positive
    # mirror-without-target one.
    assert "--- Registration (engine-mirror): engine.target + repos.agent_klabauter ---" in out
    assert "repos.agent_klabauter" not in out
    assert "engine.working_repos.agent_klabauter" not in out


def test_register_agent_klabauter_root_preserves_existing_valid_klabauter_value(
    setup_mod, tmp_path, monkeypatch, capsys
):
    # AC4: an existing, valid repos.agent_klabauter value is preserved --
    # never replaced with a different (also valid) discovered path.
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    called = {"n": False}
    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: called.__setitem__("n", True))

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write_manifest(repo_root, "agent-klabauter")
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    existing = tmp_path / "existing-klabauter"
    existing.mkdir()
    (existing / "coordinator_core").mkdir()

    other_sibling = repo_root.parent / "agent-klabauter"
    other_sibling.mkdir()
    (other_sibling / "coordinator_core").mkdir()

    def _fake_ml_get(key, *, plugin_root=None, registry_dir=None):
        if key == "repos.agent_klabauter":
            return str(existing)
        return ""

    monkeypatch.setattr(_shared, "ml_get", _fake_ml_get)

    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, _override_args(setup_mod))

    assert called["n"] is False
    out = capsys.readouterr().out
    assert f"repos.agent_klabauter {existing}" in out
    assert str(other_sibling) not in out


def _mirror_registration_run(setup_mod, tmp_path, monkeypatch, registry):
    from coordinator_core import machine_resolver
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: ["ml"])
    sets: list[list[str]] = []

    def _fake_run(argv, *a, **k):
        sets.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(setup_mod.machine_local_spawn, "run_bounded", _fake_run)
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: registry.get(key, ""))
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write_manifest(repo_root, "agent-klabauter")
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    clone = tmp_path / "agent-klabauter"
    clone.mkdir()
    monkeypatch.setattr(setup_mod, "_discover_klabauter_root", lambda repo_root, plugin_root: str(clone))
    monkeypatch.setattr(setup_mod, "_git_current_branch", lambda path: "candidate")
    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, _override_args(setup_mod))
    return clone, {a[2]: a[3] for a in sets if len(a) == 4 and a[1] == "set"}


def test_register_agent_klabauter_root_registers_unset_publish_mirror(setup_mod, tmp_path, monkeypatch, capsys):
    clone, written = _mirror_registration_run(setup_mod, tmp_path, monkeypatch, {})
    assert written["publish.mirrors.agent_klabauter.path"] == str(clone)
    assert written["publish.mirrors.agent_klabauter.track_ref"] == "origin/candidate"
    assert written["publish.mirrors.agent_klabauter.owner"] == "agent-klabauter-em"


def test_register_agent_klabauter_root_leaves_differing_publish_mirror_with_advisory(
    setup_mod, tmp_path, monkeypatch, capsys
):
    other = tmp_path / "elsewhere"
    other.mkdir()
    _, written = _mirror_registration_run(
        setup_mod, tmp_path, monkeypatch, {"publish.mirrors.agent_klabauter.path": str(other)}
    )
    out = capsys.readouterr().out
    assert not [k for k in written if k.startswith("publish.mirrors.")]
    assert "[ADVISORY] publish.mirrors.agent_klabauter.path is" in out


def test_register_agent_klabauter_root_keeps_existing_mirror_owner(setup_mod, tmp_path, monkeypatch, capsys):
    reg = {"publish.mirrors.agent_klabauter.owner": "someone-else"}
    clone, written = _mirror_registration_run(setup_mod, tmp_path, monkeypatch, reg)
    assert written["publish.mirrors.agent_klabauter.path"] == str(clone)
    assert "publish.mirrors.agent_klabauter.owner" not in written


# ---------------------------------------------------------------------------
# register_agent_klabauter_root / _unset_content_root_registration — persist the
# coordinator-claude root the run already resolved as `repos.content_root`,
# last and only when unset (docs/reference/linux-cloud-dogfood-friction.md
# F1). registry_get is patched on coordinator_core.machine_resolver via the
# same function-local import idiom used elsewhere in this suite.
# ---------------------------------------------------------------------------


def _coordinator_claude_clone(tmp_path: Path) -> Path:
    clone = tmp_path / "agent-coordinator"
    (clone / ".claude-plugin").mkdir(parents=True)
    (clone / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")
    (clone / "commands").mkdir()
    return clone


def _klabauter_repo(tmp_path: Path) -> Path:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "AGENTS.md").write_text("# agent-klabauter — Agent Entry Point\n")
    return repo_root


def test_register_agent_klabauter_root_appends_unset_content_root_anchor_last(
    setup_mod, tmp_path, monkeypatch, capsys
):
    import coordinator_core.machine_resolver as mr
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    monkeypatch.setattr(mr, "registry_get", lambda key: None)
    monkeypatch.setattr(setup_mod, "_discover_agent_klabauter_checkout", lambda repo_root: None)
    clone = _coordinator_claude_clone(tmp_path)
    args = _override_args(setup_mod)
    args.coordinator_root = str(clone)
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", _klabauter_repo(tmp_path), args)

    out = capsys.readouterr().out
    assert (
        "--- Registration (engine-mirror): "
        "engine.target + repos.agent_klabauter + repos.content_root ---"
    ) in out
    assert f"machine-local set repos.content_root {clone}" in out
    assert "engine.working_repos" not in out.split("repos.content_root", 1)[1]


def test_register_agent_klabauter_root_never_overwrites_a_set_content_root_anchor(
    setup_mod, tmp_path, monkeypatch, capsys
):
    import coordinator_core.machine_resolver as mr
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    monkeypatch.setattr(setup_mod, "_discover_agent_klabauter_checkout", lambda repo_root: None)
    deliberate = str(tmp_path / "operator-chosen")
    monkeypatch.setattr(
        mr, "registry_get", lambda key: deliberate if key == "repos.content_root" else None
    )
    args = _override_args(setup_mod)
    args.coordinator_root = str(_coordinator_claude_clone(tmp_path))
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", _klabauter_repo(tmp_path), args)

    assert "repos.content_root" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "resolution_kwargs",
    [
        {"rung": "CONTENT_ROOT"},
        {"rung": "SIBLING_DIR_DEFAULT", "is_unresolved": True},
        {"rung": "FLAG", "is_publish_mirror_rejected": True},
    ],
)
def test_unset_content_root_registration_refuses_untrustworthy_candidates(
    setup_mod, tmp_path, monkeypatch, resolution_kwargs
):
    import coordinator_core.machine_resolver as mr

    monkeypatch.setattr(mr, "registry_get", lambda key: None)
    clone = _coordinator_claude_clone(tmp_path)
    kwargs = dict(resolution_kwargs)
    source = setup_mod.CoordSourceResolution(
        rung=setup_mod.CoordSourceRung[kwargs.pop("rung")], display="test", **kwargs
    )

    assert setup_mod._unset_content_root_registration(clone, source, clone) == {}


def test_unset_content_root_registration_skips_when_registry_unreadable(
    setup_mod, tmp_path, monkeypatch
):
    import coordinator_core.machine_resolver as mr

    def _unreadable(key):
        raise RuntimeError("corrupt registry")

    monkeypatch.setattr(mr, "registry_get", _unreadable)
    clone = _coordinator_claude_clone(tmp_path)
    source = setup_mod.CoordSourceResolution(rung=setup_mod.CoordSourceRung.FLAG, display="test")

    assert setup_mod._unset_content_root_registration(clone, source, clone) == {}


# ---------------------------------------------------------------------------
# Content-root install paths against a REAL registry under a redirected settings
# home (no machine-local subprocess): a fresh box, and an upgrade box that holds
# only the pre-rename pointer and key.
# ---------------------------------------------------------------------------


@pytest.fixture
def content_root_box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    settings = tmp_path / "settings"
    machine_local = settings / "machine-local"
    machine_local.mkdir(parents=True)
    home.mkdir()
    for var in ("MACHINE_LOCAL_REGISTRY_DIR", "CLAUDE_PLUGIN_ROOT", "USERPROFILE",
                "MACHINE_LOCAL_REPOS_CONTENT_ROOT", "COORDINATOR_CLAUDE_ROOT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    return machine_local


def test_fresh_install_registers_the_resolved_root_as_content_root(
    setup_mod, content_root_box, tmp_path
):
    from coordinator_core.content_root import CONTENT_ROOT_KEY, read_content_root
    from coordinator_core.machine_resolver import registry_set
    from coordinator_core.resolution.facade import OperatorConfigError, resolve_operator_config

    clone = _coordinator_claude_clone(tmp_path)
    assert read_content_root() == ""

    setup_mod.migrate_legacy_content_root()
    assert read_content_root() == ""  # nothing legacy to carry: a fresh box stays empty

    args = setup_mod.Args()
    args.coordinator_root = str(clone)
    coord_path, coord_source = setup_mod._resolve_coordinator_claude_root(tmp_path / "repo", args)
    plugin_root = setup_mod._resolve_plugin_root_for_machine_local(coord_path)
    pending = setup_mod._unset_content_root_registration(coord_path, coord_source, plugin_root)
    assert pending == {CONTENT_ROOT_KEY: str(clone)}
    registry_set(CONTENT_ROOT_KEY, pending[CONTENT_ROOT_KEY])

    assert read_content_root() == str(clone)
    try:
        resolve_operator_config(env=dict(os.environ))
    except OperatorConfigError as exc:  # pragma: no cover - failure path
        pytest.fail(f"OperatorConfigError on a fresh install: {exc}")


def test_upgrade_install_migrates_legacy_pointer_to_content_root(
    setup_mod, content_root_box, tmp_path, capsys
):
    from coordinator_core.content_root import CONTENT_ROOT_KEY, POINTER_NAME, read_content_root
    from coordinator_core.machine_resolver import _registry_get_exact as registry_get
    from coordinator_core.resolution.facade import OperatorConfigError, resolve_operator_config

    clone = _coordinator_claude_clone(tmp_path)
    legacy_pointer = ".coordinator-content-root"  # private-name-ok: upgrade-box fixture
    (content_root_box / legacy_pointer).write_text(str(clone) + "\n", encoding="utf-8")
    assert registry_get(CONTENT_ROOT_KEY) in ("", None)

    setup_mod.migrate_legacy_content_root()

    assert "MIGRATED [content-root]" in capsys.readouterr().out
    assert registry_get(CONTENT_ROOT_KEY) == str(clone)
    assert (content_root_box / POINTER_NAME).read_text(encoding="utf-8").strip() == str(clone)
    assert read_content_root() == str(clone)

    coord_path, coord_source = setup_mod._resolve_coordinator_claude_root(
        tmp_path / "repo", setup_mod.Args()
    )
    assert coord_path == clone
    assert coord_source.rung is setup_mod.CoordSourceRung.CONTENT_ROOT
    try:
        resolve_operator_config(env=dict(os.environ))
    except OperatorConfigError as exc:  # pragma: no cover - failure path
        pytest.fail(f"OperatorConfigError on an upgrade install: {exc}")


def test_main_migrates_legacy_content_root_before_resolving_it(setup_mod):
    """The migration is a step of `main`, ahead of the first resolution."""
    tree = ast.parse(_SETUP_PY_PATH.read_text(encoding="utf-8"))
    main_func = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "main"
    )
    calls = [
        n.func.id for n in ast.walk(main_func)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    ]
    assert "migrate_legacy_content_root" in calls
    assert calls.index("migrate_legacy_content_root") < calls.index("check_coordinator_claude_dep")


def test_discover_klabauter_root_registry_value_wins_over_sibling(
    setup_mod, tmp_path, monkeypatch
):
    # Discovery ladder ORDER: step 1 (registry value) and step 3 (sibling
    # layout) both resolve, to DIFFERENT paths -- step 1 must win.
    from coordinator_core.install import _shared

    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    registry_hit = tmp_path / "registry-hit"
    registry_hit.mkdir()
    (registry_hit / "coordinator_core").mkdir()

    sibling = repo_root.parent / "agent-klabauter"
    sibling.mkdir()
    (sibling / "coordinator_core").mkdir()

    def _fake_ml_get(key, *, plugin_root=None, registry_dir=None):
        if key == "repos.agent_klabauter":
            return str(registry_hit)
        return ""

    monkeypatch.setattr(_shared, "ml_get", _fake_ml_get)

    result = setup_mod._discover_klabauter_root(repo_root, None)

    assert result == str(registry_hit)


def test_discover_klabauter_root_rejects_candidate_without_coordinator_core(
    setup_mod, tmp_path, monkeypatch
):
    # Discovery REJECTION: a candidate that exists on disk but lacks
    # coordinator_core/ must be rejected and the ladder must continue past
    # it -- the guard against writing a bogus path (AC2-beats-AC1).
    from coordinator_core.install import _shared

    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    bogus_registry_hit = tmp_path / "bogus-registry-hit"
    bogus_registry_hit.mkdir()  # exists, but no coordinator_core/ -- must be rejected

    sibling = repo_root.parent / "agent-klabauter"
    sibling.mkdir()
    (sibling / "coordinator_core").mkdir()

    def _fake_ml_get(key, *, plugin_root=None, registry_dir=None):
        if key == "repos.agent_klabauter":
            return str(bogus_registry_hit)
        return ""

    monkeypatch.setattr(_shared, "ml_get", _fake_ml_get)

    result = setup_mod._discover_klabauter_root(repo_root, None)

    assert result == str(sibling)


def test_the_dev_clone_launcher_chain_is_gone_from_the_installer(setup_mod):
    """The `claude-author` launcher chain and its flag are DoE's; agent-klabauter no
    longer installs or accepts them."""
    for name in ("install_claude_author_launcher_chain", "_CLAUDE_AUTHOR_CHAIN_STEPS"):
        assert not hasattr(setup_mod, name)
    assert not hasattr(setup_mod.Args(), "with_claude_author_launcher")
    with pytest.raises(setup_mod.ArgError):
        setup_mod.parse_args(["--with-claude-author-launcher"])


def test_run_health_probe_hard_inconclusive_does_not_gate_the_install(
    setup_mod, tmp_path, monkeypatch, capsys
):
    """A hard probe that could not MEASURE is not a failed install.

    `agent-klabauter.warm.residency`'s reachability primitive is Windows-only, so on
    every POSIX box running a warm server it is inconclusive by construction,
    with remediation "—". Treating that as a hard failure returned exit 94
    from a correct macOS install, permanently, for a reading nobody can make
    conclusive and nobody can act on.
    """
    probe = tmp_path / "bin" / "agent-klabauter-doctor-probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("# fake probe\n")
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_probe_run(
            ['{"name": "agent-klabauter.warm.residency", "status": "inconclusive", "severity": "hard",'
             ' "detail": "reachability primitive is Windows-only", "remediation": "\\u2014"}'],
            1,
        ),
    )
    result = setup_mod.run_health_probe(tmp_path, sys.executable, agent_mode=False)

    assert result is False
    err = capsys.readouterr().err
    assert "agent-klabauter.warm.residency" in err
    assert "could not measure" in err
    assert "HARD-severity failure" not in err


def test_run_health_probe_hard_fail_still_gates_alongside_an_inconclusive(
    setup_mod, tmp_path, monkeypatch, capsys
):
    """Narrowing to "fail" must not swallow a real hard failure sitting
    beside an inconclusive one."""
    probe = tmp_path / "bin" / "agent-klabauter-doctor-probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("# fake probe\n")
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_probe_run(
            [
                '{"name": "agent-klabauter.warm.residency", "status": "inconclusive", "severity": "hard",'
                ' "detail": "cannot tell", "remediation": "\\u2014"}',
                '{"name": "agent-klabauter.root.resolve", "status": "fail", "severity": "hard",'
                ' "detail": "boom", "remediation": "fix it"}',
            ],
            1,
        ),
    )
    result = setup_mod.run_health_probe(tmp_path, sys.executable, agent_mode=False)

    assert result is True
    assert "HARD-severity failure" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# start_warm_engine — C2 (dispatch brief 2026-08-22-warm-engine-and-door-
# install-from-published-root). `resolve_engine_root_for_install`,
# `spawn_detached`/`_child_env`, and `SERVER_ENTRY_SCRIPT` are all imported
# function-local in `start_warm_engine`, so patching each module's attribute
# before the call is picked up at call time (same function-local import
# idiom used elsewhere in this suite). The verification
# child's own `subprocess.run` is faked on setup.py's own module global and
# returns canned stdout JSON, standing in for the real child process
# (eng-director F1's PYTHONPATH-rooted poll) without actually spawning one.
# ---------------------------------------------------------------------------


class _FakeInstallEngineRoot:
    def __init__(self, kind, root=None, remediation=None):
        self.kind = kind
        self.root = root
        self.remediation = remediation


def _patch_warm_engine_seams(monkeypatch, *, resolved, spawn_exc=None):
    """Patch the three function-local imports `start_warm_engine` makes,
    plus `subprocess.run` on setup.py's own module global for the
    verification child. Returns a dict of call-recording lists the test
    body can assert against."""
    import coordinator_core.install.engine_root_for_install as engine_root_for_install_mod
    import coordinator_core.ops.ceremony.detached_spawn as detached_spawn_mod
    import coordinator_core.warm.client as warm_client_mod

    calls = {"spawn": []}

    def _fake_spawn_detached(repo_root, script_path, args=None):
        calls["spawn"].append((repo_root, script_path))
        if spawn_exc is not None:
            raise spawn_exc
        return True

    monkeypatch.setattr(
        engine_root_for_install_mod, "resolve_engine_root_for_install", lambda: resolved
    )
    monkeypatch.setattr(detached_spawn_mod, "spawn_detached", _fake_spawn_detached)
    monkeypatch.setattr(detached_spawn_mod, "_child_env", lambda repo_root: {"PYTHONPATH": repo_root})
    monkeypatch.setattr(warm_client_mod, "SERVER_ENTRY_SCRIPT", "coordinator_core/warm/server.py")
    return calls


def _fake_verification_run(stdout_json: dict, *, returncode: int = 0):
    def _run(argv, **kwargs):
        return type("_CP", (), {"returncode": returncode, "stdout": json.dumps(stdout_json) + "\n", "stderr": ""})()
    return _run


def test_start_warm_engine_advisory_on_no_published_root(setup_mod, tmp_path, monkeypatch, capsys):
    resolved = _FakeInstallEngineRoot("none", root=None, remediation="run the publish step")
    calls = _patch_warm_engine_seams(monkeypatch, resolved=resolved)

    setup_mod.start_warm_engine(tmp_path)

    assert calls["spawn"] == []  # no published root -> never even attempts a spawn
    err = capsys.readouterr().err
    assert "[ADVISORY]" in err
    assert "run the publish step" in err


def test_start_warm_engine_advisory_on_spawn_failure(setup_mod, tmp_path, monkeypatch, capsys):
    published = tmp_path / "published"
    published.mkdir()
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_warm_engine_seams(monkeypatch, resolved=resolved, spawn_exc=RuntimeError("boom"))

    setup_mod.start_warm_engine(tmp_path)

    err = capsys.readouterr().err
    assert "[ADVISORY]" in err
    assert "spawn failed" in err
    # `SERVER_ENTRY_SCRIPT` is repo-relative and resolves against the PUBLISHED
    # root, never the operator's cwd -- and the same relative path exists in a
    # source clone, where a server started from it is ineligible to serve
    # (DR-331). A rootless advisory therefore reads as a working
    # instruction and starts the wrong thing.
    assert str(published) in err


def test_start_warm_engine_advisory_on_unserved_ping(setup_mod, tmp_path, monkeypatch, capsys):
    """AC5: a forced fall-through (the verification child never observes a
    served ping) must FAIL the check — never a fabricated PASS."""
    published = tmp_path / "published"
    published.mkdir()
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_warm_engine_seams(monkeypatch, resolved=resolved)
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_verification_run({"served": False, "coordinator_core_file": None}),
    )

    setup_mod.start_warm_engine(published)

    out, err = capsys.readouterr()
    assert "PASS" not in out
    assert "[ADVISORY]" in err
    assert "did not serve a ping" in err
    # `SERVER_ENTRY_SCRIPT` is repo-relative and resolves against the PUBLISHED
    # root, never the operator's cwd -- and the same relative path exists in a
    # source clone, where a server started from it is ineligible to serve
    # (DR-331). A rootless advisory therefore reads as a working
    # instruction and starts the wrong thing.
    assert str(published) in err


def test_start_warm_engine_advisory_when_resolved_file_outside_published_root(
    setup_mod, tmp_path, monkeypatch, capsys
):
    """A served ping whose resolved coordinator_core.__file__ is NOT under
    the published root must also FAIL — a served ping alone is exactly the
    trap AC3/F1 exist to close (a cold path answers a ping identically)."""
    published = tmp_path / "published"
    published.mkdir()
    elsewhere = tmp_path / "elsewhere" / "coordinator_core" / "__init__.py"
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_warm_engine_seams(monkeypatch, resolved=resolved)
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_verification_run({"served": True, "coordinator_core_file": str(elsewhere)}),
    )

    setup_mod.start_warm_engine(published)

    out, err = capsys.readouterr()
    assert "PASS" not in out
    assert "[ADVISORY]" in err
    assert "did not resolve" in err
    # `SERVER_ENTRY_SCRIPT` is repo-relative and resolves against the PUBLISHED
    # root, never the operator's cwd -- and the same relative path exists in a
    # source clone, where a server started from it is ineligible to serve
    # (DR-331). A rootless advisory therefore reads as a working
    # instruction and starts the wrong thing.
    assert str(published) in err


def test_start_warm_engine_pass_on_positive_assertion(setup_mod, tmp_path, monkeypatch, capsys):
    """The positive assertion AC3 requires: a served ping AND a resolved
    `coordinator_core.__file__` confirmed under the published root."""
    published = tmp_path / "published"
    (published / "coordinator_core").mkdir(parents=True)
    resolved_file = published / "coordinator_core" / "__init__.py"
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_warm_engine_seams(monkeypatch, resolved=resolved)
    monkeypatch.setattr(
        setup_mod.subprocess, "run",
        _fake_verification_run({"served": True, "coordinator_core_file": str(resolved_file)}),
    )

    setup_mod.start_warm_engine(published)

    out = capsys.readouterr().out
    assert "PASS [warm engine]" in out
    assert str(resolved_file) in out


def test_verification_child_program_names_the_artifact(setup_mod):
    """The child program's source must itself dispatch through
    `try_warm_dispatch` and report `coordinator_core.__file__` — the
    positive-assertion contract AC3 requires, not merely `served: true`."""
    program = setup_mod._verification_child_program()
    assert "try_warm_dispatch" in program
    assert "coordinator_core.__file__" in program
    assert "coordinator_core_file" in program


# ---------------------------------------------------------------------------
# install_warm_door (C6: wire the door step into the installer, verified
# through the door). Spec backlink: state/dispatch-briefs/2026-08-22-warm-
# engine-and-door-install-from-published-root/C6.md
# ---------------------------------------------------------------------------


class _FakeDoorRouteResult:
    def __init__(self, route, entry=None, detail=None):
        self.route = route
        self.entry = entry
        self.detail = detail


def _patch_door_seams(
    monkeypatch,
    *,
    resolved,
    settings_home_dir,
    socket_path_exc=None,
    door_installed=True,
    door_route=None,
    control_route=None,
):
    """Patches every function-local import `install_warm_door` makes, on
    the REAL module objects those imports resolve to (mirroring
    `_patch_warm_engine_seams`'s shape) — never on `setup_mod` itself,
    since these are deferred imports inside the function body.

    NO BUILD SEAM HERE, DELIBERATELY. Since the C3 collapse (ledger item 6
    / F-019 residue), `install_warm_door` never builds/installs the door
    itself — `install_bin_forwarders` is the sole build site — so this
    helper controls only whether `door_install.is_door_installed` reports
    the artifact as already present (`door_installed`, default True: the
    common case where `install_bin_forwarders` already landed it), never
    `install_door`/`build_or_advise`, which `install_warm_door` no longer
    calls."""
    import coordinator_core._settings_home as settings_home_mod
    import coordinator_core.install.door_install as door_install_mod
    import coordinator_core.install.door_route_signal as door_route_signal_mod
    import coordinator_core.install.engine_root_for_install as engine_root_for_install_mod
    import coordinator_core.warm.election as election_mod
    import coordinator_core.warm.skew as skew_mod

    monkeypatch.setattr(
        engine_root_for_install_mod, "resolve_engine_root_for_install", lambda: resolved
    )
    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: settings_home_dir)
    monkeypatch.setattr(skew_mod, "compute_client_token", lambda repo_root: "deadbeef")

    def _fake_socket_path(token, *, engine_clone=None):
        if socket_path_exc is not None:
            raise socket_path_exc
        return Path("/tmp/fake.sock")

    monkeypatch.setattr(election_mod, "socket_path", _fake_socket_path)

    monkeypatch.setattr(door_install_mod, "is_door_installed", lambda bin_dst: door_installed)

    if door_route is None:
        door_route = _FakeDoorRouteResult(door_route_signal_mod.WARM_SERVER)
    monkeypatch.setattr(door_route_signal_mod, "read_door_route", lambda door_path, op, *, repo_root: door_route)

    if control_route is None:
        control_route = _FakeDoorRouteResult(door_route_signal_mod.IN_PROCESS)
    monkeypatch.setattr(
        door_route_signal_mod, "run_cold_control_invocation",
        lambda op, *, repo_root, params=None: control_route,
    )


def test_install_warm_door_advisory_on_no_published_root(setup_mod, tmp_path, monkeypatch, capsys):
    resolved = _FakeInstallEngineRoot("none", root=None, remediation="run the publish step")
    _patch_door_seams(monkeypatch, resolved=resolved, settings_home_dir=tmp_path / "settings-home")

    setup_mod.install_warm_door(tmp_path, tmp_path, setup_mod.Args())

    err = capsys.readouterr().err
    assert "[ADVISORY]" in err
    assert "run the publish step" in err


def test_install_warm_door_advisory_on_sun_path_budget(setup_mod, tmp_path, monkeypatch, capsys):
    """AC12: a too-long socket path is reported as its own named ADVISORY,
    never folded into a fall-through/unresolved read."""
    import coordinator_core.warm.election as election_mod

    published = tmp_path / "published"
    published.mkdir()
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_door_seams(
        monkeypatch, resolved=resolved, settings_home_dir=tmp_path / "settings-home",
        socket_path_exc=election_mod.SocketPathTooLongError("socket path is 140 bytes, over the 100-byte sun_path budget"),
    )

    setup_mod.install_warm_door(tmp_path, tmp_path, setup_mod.Args())

    out, err = capsys.readouterr()
    assert "PASS" not in out
    assert "[ADVISORY]" in err
    assert "sun_path budget" in err
    assert "140 bytes" in err
    assert "$HOME/.cache" in err and "python3 scripts/setup.py" in err
    assert "XDG_RUNTIME_DIR" not in err


def test_install_warm_door_advisory_on_door_not_installed(setup_mod, tmp_path, monkeypatch, capsys):
    """ONE BUILD SITE (C3, ledger item 6 / F-019 residue): `install_warm_door`
    never builds the door itself — `install_bin_forwarders` is the sole
    build site. When `door_install.is_door_installed` reports absent (that
    build site bailed on an unrelated precondition before reaching the
    door-eligible loop), this step reports an ADVISORY naming
    `install_bin_forwarders` and never attempts a build of its own."""
    published = tmp_path / "published"
    published.mkdir()
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_door_seams(
        monkeypatch, resolved=resolved, settings_home_dir=tmp_path / "settings-home",
        door_installed=False,
    )

    setup_mod.install_warm_door(tmp_path, tmp_path, setup_mod.Args())

    out, err = capsys.readouterr()
    assert "PASS" not in out
    assert "[ADVISORY]" in err
    assert "install_bin_forwarders" in err


def test_install_warm_door_pass_on_warm_server_route(setup_mod, tmp_path, monkeypatch, capsys):
    """AC5's PASS arm: a genuine warm_server-routed row reports PASS."""
    import coordinator_core.install.door_route_signal as door_route_signal_mod

    published = tmp_path / "published"
    published.mkdir()
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_door_seams(
        monkeypatch, resolved=resolved, settings_home_dir=tmp_path / "settings-home",
        door_route=_FakeDoorRouteResult(door_route_signal_mod.WARM_SERVER),
    )
    monkeypatch.setattr(setup_mod.sys, "platform", "darwin")

    setup_mod.install_warm_door(tmp_path, tmp_path, setup_mod.Args())

    out = capsys.readouterr().out
    assert "PASS [door]" in out
    assert "warm_server" in out


def test_install_warm_door_advisory_on_forced_fall_through(setup_mod, tmp_path, monkeypatch, capsys):
    """AC5's FAIL arm: a forced fall-through (route=in_process) with a
    genuine (in_process-proving) control invocation reports an ADVISORY,
    never a fabricated PASS."""
    import coordinator_core.install.door_route_signal as door_route_signal_mod

    published = tmp_path / "published"
    published.mkdir()
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_door_seams(
        monkeypatch, resolved=resolved, settings_home_dir=tmp_path / "settings-home",
        door_route=_FakeDoorRouteResult(door_route_signal_mod.IN_PROCESS),
        control_route=_FakeDoorRouteResult(door_route_signal_mod.IN_PROCESS),
    )
    monkeypatch.setattr(setup_mod.sys, "platform", "darwin")

    setup_mod.install_warm_door(tmp_path, tmp_path, setup_mod.Args())

    out, err = capsys.readouterr()
    assert "PASS" not in out
    assert "[ADVISORY]" in err
    assert "fell through" in err


def test_install_warm_door_advisory_on_discriminator_unavailable(setup_mod, tmp_path, monkeypatch, capsys):
    """The discriminator-inert trap (C5 module docstring): an unresolved
    door read whose control invocation ALSO comes back unresolved reports
    `discriminator_unavailable` explicitly — never folded into a
    fall-through or a PASS."""
    import coordinator_core.install.door_route_signal as door_route_signal_mod

    published = tmp_path / "published"
    published.mkdir()
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_door_seams(
        monkeypatch, resolved=resolved, settings_home_dir=tmp_path / "settings-home",
        door_route=_FakeDoorRouteResult(door_route_signal_mod.UNRESOLVED),
        control_route=_FakeDoorRouteResult(door_route_signal_mod.UNRESOLVED),
    )
    monkeypatch.setattr(setup_mod.sys, "platform", "darwin")

    setup_mod.install_warm_door(tmp_path, tmp_path, setup_mod.Args())

    out, err = capsys.readouterr()
    assert "PASS" not in out
    assert "[ADVISORY]" in err
    assert "discriminator_unavailable" in err
    assert "no git common dir resolves" in err
    assert "export COORDINATOR_OP_LATENCY_DISABLE=0" not in err


def test_install_warm_door_names_the_kill_switch_only_when_set(setup_mod, tmp_path, monkeypatch, capsys):
    import coordinator_core.install.door_route_signal as door_route_signal_mod

    published = tmp_path / "published"
    published.mkdir()
    _patch_door_seams(
        monkeypatch, resolved=_FakeInstallEngineRoot("published", root=published),
        settings_home_dir=tmp_path / "settings-home",
        door_route=_FakeDoorRouteResult(door_route_signal_mod.UNRESOLVED),
        control_route=_FakeDoorRouteResult(door_route_signal_mod.UNRESOLVED),
    )
    monkeypatch.setattr(setup_mod.sys, "platform", "darwin")
    monkeypatch.setenv("COORDINATOR_OP_LATENCY_DISABLE", "1")

    setup_mod.install_warm_door(tmp_path, tmp_path, setup_mod.Args())

    err = capsys.readouterr().err
    assert "COORDINATOR_OP_LATENCY_DISABLE=1 is set" in err
    assert "): unset COORDINATOR_OP_LATENCY_DISABLE" in err


def test_install_warm_door_control_invocation_anchored_to_repo_root(setup_mod, tmp_path, monkeypatch, capsys):
    """eng-director F5 (C6 half): the control invocation must be anchored
    explicitly to THIS function's `repo_root` parameter, never the
    executing process's ambient `Path.cwd()`."""
    import coordinator_core.install.door_route_signal as door_route_signal_mod

    published = tmp_path / "published"
    published.mkdir()
    agent_klabauter_checkout = tmp_path / "agent-klabauter-checkout"
    agent_klabauter_checkout.mkdir()
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_door_seams(
        monkeypatch, resolved=resolved, settings_home_dir=tmp_path / "settings-home",
        door_route=_FakeDoorRouteResult(door_route_signal_mod.IN_PROCESS),
        control_route=_FakeDoorRouteResult(door_route_signal_mod.IN_PROCESS),
    )
    monkeypatch.setattr(setup_mod.sys, "platform", "darwin")

    seen_repo_roots = []
    monkeypatch.setattr(
        door_route_signal_mod, "run_cold_control_invocation",
        lambda op, *, repo_root, params=None: (
            seen_repo_roots.append(repo_root) or _FakeDoorRouteResult(door_route_signal_mod.IN_PROCESS)
        ),
    )

    setup_mod.install_warm_door(agent_klabauter_checkout, agent_klabauter_checkout, setup_mod.Args())

    assert seen_repo_roots == [agent_klabauter_checkout]


def test_install_warm_door_read_anchored_to_repo_root_not_engine_root(setup_mod, tmp_path, monkeypatch, capsys):
    """The door's telemetry row is envelope-anchored to the CALLER's git
    common dir (`op_latency._write_entry` resolves `repo_key` from the
    dispatch envelope's origin worktree), never to the engine root the
    dispatched op runs from. `read_door_route`'s `repo_root` kwarg must
    therefore be THIS function's `repo_root` parameter (the agent-klabauter
    checkout) — never `engine_root` (the resolved, published mirror) —
    or the read lands in the wrong sink and a genuine PASS reports as
    `discriminator_unavailable`."""
    import coordinator_core.install.door_route_signal as door_route_signal_mod

    published = tmp_path / "published"
    published.mkdir()
    agent_klabauter_checkout = tmp_path / "agent-klabauter-checkout"
    agent_klabauter_checkout.mkdir()
    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_door_seams(
        monkeypatch, resolved=resolved, settings_home_dir=tmp_path / "settings-home",
        door_route=_FakeDoorRouteResult(door_route_signal_mod.WARM_SERVER),
    )
    monkeypatch.setattr(setup_mod.sys, "platform", "darwin")

    seen_repo_roots = []
    monkeypatch.setattr(
        door_route_signal_mod, "read_door_route",
        lambda door_path, op, *, repo_root: (
            seen_repo_roots.append(repo_root) or _FakeDoorRouteResult(door_route_signal_mod.WARM_SERVER)
        ),
    )

    setup_mod.install_warm_door(agent_klabauter_checkout, agent_klabauter_checkout, setup_mod.Args())

    assert seen_repo_roots == [agent_klabauter_checkout]
    assert seen_repo_roots != [published]
    out = capsys.readouterr().out
    assert "PASS [door]" in out


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_install_warm_door_claims_the_bare_name(
    setup_mod, tmp_path, monkeypatch, capsys, platform
):
    """`install_warm_door` must still strip the shadowing `.ps1` sibling
    after the C3 collapse — `claim_bare_name` is unconditional now (no
    win32/POSIX build branch gates it any more), reached once the presence
    check confirms `install_bin_forwarders` already landed the door.

    Regression guard for the original defect this once caught: a full
    `scripts/setup.py --i-am-agent` run landed the door and left
    `coordinator-invoke.ps1` in place, which PowerShell would resolve
    ahead of the door's `.exe`.

    The collapse's whole point is that
    this path is platform-independent; parametrized over win32/darwin/linux
    (rather than the removed single `darwin` pin) so that claim is
    machine-checked, not incidental to whichever OS runs CI.
    """
    monkeypatch.setattr(setup_mod.sys, "platform", platform)
    import coordinator_core.install.door_route_signal as door_route_signal_mod

    published = tmp_path / "published"
    published.mkdir()
    settings_home_dir = tmp_path / "settings-home"
    bin_dst = settings_home_dir / "bin"
    bin_dst.mkdir(parents=True)
    shadowing = bin_dst / "coordinator-invoke.ps1"
    shadowing.write_text("# forwarder that would outrank the door in PowerShell\n")

    resolved = _FakeInstallEngineRoot("published", root=published)
    _patch_door_seams(
        monkeypatch, resolved=resolved, settings_home_dir=settings_home_dir,
        door_route=_FakeDoorRouteResult(door_route_signal_mod.WARM_SERVER),
    )

    setup_mod.install_warm_door(tmp_path, tmp_path, setup_mod.Args())

    assert not shadowing.exists(), (
        "install_warm_door left coordinator-invoke.ps1 in place -- on Windows "
        "PowerShell would resolve the bare name to it and never reach the door"
    )
    assert "PASS [door]" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# check_governed_authoring_surfaces_manifest — SOFT, PERMANENTLY (downgraded
# 2026-09-01 from HARD; was PM ruling 2026-08-29). This probe advises; it
# does not gate another repo's release — DoE confirmed the manifest has
# never once reached a published mirror, so a hard gate on it means every
# coordinator-claude engine release can brick installs of a current-but-
# older agent-klabauter checkout. If this is ever re-armed as a gate, it must gate on
# a declared minimum plugin version, never on file presence/shape.
# ---------------------------------------------------------------------------
#
# `guard-doctrine-surface-bash-write` reads `<plugin_root>/governed-
# authoring-surfaces.json` fresh on every Bash call; a miss (absent,
# unreadable, bad JSON, wrong shape) degrades that guard to a silent DECLINE.
# This check surfaces that as an install-time WARN, not a blocking gate.
# Each helper below
# stubs `_resolve_coordinator_claude_root` (never exercised by this check
# beyond producing SOME coord_path) and `_resolve_plugin_root_for_machine_
# local` directly, mirroring the decorated-resolver monkeypatch idiom used
# by test_check_coordinator_claude_dep_routes_on_rung_not_decorated_display
# above, rather than re-deriving a real coordinator-claude checkout on disk
# for every case.


def _stub_coord_and_plugin_root(setup_mod, monkeypatch, plugin_root):
    monkeypatch.setattr(
        setup_mod,
        "_resolve_coordinator_claude_root",
        lambda repo_root, args: (Path("/fake/coordinator-claude"), None),
    )
    monkeypatch.setattr(
        setup_mod, "_resolve_plugin_root_for_machine_local", lambda coord_path: plugin_root
    )


def test_check_governed_authoring_surfaces_manifest_well_formed_passes_and_names_count(
    setup_mod, monkeypatch, tmp_path, capsys
):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / "governed-authoring-surfaces.json").write_text(
        json.dumps(["surface/one.md", "surface/two.md", "surface/three.md"])
    )
    _stub_coord_and_plugin_root(setup_mod, monkeypatch, plugin_root)
    args = setup_mod.Args()
    setup_mod.check_governed_authoring_surfaces_manifest(Path("/repo/agent-klabauter"), args)  # must not raise
    out = capsys.readouterr().out
    assert "PASS [soft] governed-authoring-surfaces manifest — 3 surface(s)" in out


def test_check_governed_authoring_surfaces_manifest_empty_list_is_a_real_answer_and_passes(
    setup_mod, monkeypatch, tmp_path, capsys
):
    """An empty list means the install governs no surfaces -- a real answer,
    not a miss. The manifest-shape check (`isinstance(data, list) and all(...)`)
    is vacuously true for `[]`, so this must PASS. If it did not, that would
    be a finding against the implementation, not a case to encode as a
    failure here."""
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / "governed-authoring-surfaces.json").write_text("[]")
    _stub_coord_and_plugin_root(setup_mod, monkeypatch, plugin_root)
    args = setup_mod.Args()
    setup_mod.check_governed_authoring_surfaces_manifest(Path("/repo/agent-klabauter"), args)  # must not raise
    out = capsys.readouterr().out
    assert "PASS [soft] governed-authoring-surfaces manifest — 0 surface(s)" in out


def test_check_governed_authoring_surfaces_manifest_absent_warns_soft(
    setup_mod, monkeypatch, tmp_path, capsys
):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    _stub_coord_and_plugin_root(setup_mod, monkeypatch, plugin_root)
    args = setup_mod.Args()
    setup_mod.check_governed_authoring_surfaces_manifest(Path("/repo/agent-klabauter"), args)  # must not raise
    out = capsys.readouterr().out
    assert "WARN [soft]" in out
    assert "absent at" in out
    assert "unreadable" not in out
    assert "not a" not in out


def test_check_governed_authoring_surfaces_manifest_unreadable_bad_json_warns_soft(
    setup_mod, monkeypatch, tmp_path, capsys
):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / "governed-authoring-surfaces.json").write_text("{not valid json")
    _stub_coord_and_plugin_root(setup_mod, monkeypatch, plugin_root)
    args = setup_mod.Args()
    setup_mod.check_governed_authoring_surfaces_manifest(Path("/repo/agent-klabauter"), args)  # must not raise
    out = capsys.readouterr().out
    assert "WARN [soft]" in out
    assert "unreadable at" in out
    assert "absent at" not in out
    assert "valid JSON but not a" not in out


def test_check_governed_authoring_surfaces_manifest_valid_json_not_a_list_warns_soft(
    setup_mod, monkeypatch, tmp_path, capsys
):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / "governed-authoring-surfaces.json").write_text(json.dumps({"a": "dict, not a list"}))
    _stub_coord_and_plugin_root(setup_mod, monkeypatch, plugin_root)
    args = setup_mod.Args()
    setup_mod.check_governed_authoring_surfaces_manifest(Path("/repo/agent-klabauter"), args)  # must not raise
    out = capsys.readouterr().out
    assert "WARN [soft]" in out
    assert "valid JSON but not a" in out
    assert "absent at" not in out
    assert "unreadable at" not in out


def test_check_governed_authoring_surfaces_manifest_list_with_non_string_entry_warns_soft(
    setup_mod, monkeypatch, tmp_path, capsys
):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / "governed-authoring-surfaces.json").write_text(json.dumps(["surface/one.md", 42]))
    _stub_coord_and_plugin_root(setup_mod, monkeypatch, plugin_root)
    args = setup_mod.Args()
    setup_mod.check_governed_authoring_surfaces_manifest(Path("/repo/agent-klabauter"), args)  # must not raise
    out = capsys.readouterr().out
    assert "WARN [soft]" in out
    assert "valid JSON but not a" in out
    assert "absent at" not in out
    assert "unreadable at" not in out


def test_check_governed_authoring_surfaces_manifest_unresolvable_plugin_root_warns_soft(
    setup_mod, monkeypatch, capsys
):
    _stub_coord_and_plugin_root(setup_mod, monkeypatch, None)
    args = setup_mod.Args()
    setup_mod.check_governed_authoring_surfaces_manifest(Path("/repo/agent-klabauter"), args)  # must not raise
    out = capsys.readouterr().out
    assert "WARN [soft]" in out
    assert "could not resolve a plugin root" in out
    assert "absent at" not in out
    assert "unreadable at" not in out
    assert "valid JSON but not a" not in out


def test_write_rule_surface(setup_mod, tmp_path):
    assert setup_mod.write_rule_surface(tmp_path, "a.md", "x\n") is True
    assert (tmp_path / "rules" / "a.md").read_bytes() == b"x\n"
    assert setup_mod.write_rule_surface(tmp_path, "a.md", None) is False
    assert not (tmp_path / "rules" / "a.md").exists()


# ---------------------------------------------------------------------------
# convert_editable_finder_to_plain_path — the dist-info interlock
# ---------------------------------------------------------------------------


def _stub_purelib(setup_mod, monkeypatch, site_packages: Path):
    """Make the converter's `sysconfig.get_path('purelib')` probe report
    `site_packages` without spawning an interpreter."""
    real_run = setup_mod.subprocess.run

    def _fake_run(argv, *args, **kwargs):
        if len(argv) >= 2 and argv[1] == "-c" and "purelib" in argv[2]:
            return setup_mod.subprocess.CompletedProcess(
                argv, 0, stdout=f"{site_packages}\n", stderr=""
            )
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(setup_mod.subprocess, "run", _fake_run)


def _make_editable_install(site_packages: Path, package_root: Path, *, version="0.1.0"):
    """Lay down the artifact pair a PEP 660 strict-mode editable install of
    `coordinator_core` leaves in site-packages: the finder-import `.pth` and
    the dist-info `direct_url.json` that records where it points."""
    site_packages.mkdir(parents=True, exist_ok=True)
    pth = site_packages / f"__editable__.coordinator_core-{version}.pth"
    pth.write_text(
        f"import __editable___coordinator_core_{version.replace('.', '_')}_finder\n",
        encoding="utf-8",
    )
    dist_info = site_packages / f"coordinator_core-{version}.dist-info"
    dist_info.mkdir(exist_ok=True)
    (dist_info / "direct_url.json").write_text(
        json.dumps(
            {"dir_info": {"editable": True}, "url": package_root.resolve().as_uri()}
        ),
        encoding="utf-8",
    )
    return pth


def test_convert_editable_finder_converts_when_direct_url_names_the_root(
    setup_mod, monkeypatch, tmp_path
):
    """The sanctioned case: the dist-info records this very checkout, so the
    finder-import line is rewritten to the plain absolute path."""
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    site_packages = tmp_path / "site-packages"
    package_root = tmp_path / "agent-klabauter"
    package_root.mkdir()
    pth = _make_editable_install(site_packages, package_root)
    _stub_purelib(setup_mod, monkeypatch, site_packages)

    result = setup_mod.convert_editable_finder_to_plain_path("py", package_root)

    assert "converted" in result
    assert pth.read_text(encoding="utf-8").strip() == str(package_root.resolve())


def test_convert_editable_finder_writes_literal_engine_link_when_it_matches(
    setup_mod, monkeypatch, tmp_path
):
    """Cloud path (root cause fix): when `engine_link` currently resolves onto
    `package_root`, the `.pth` gets the LITERAL, unresolved link line -- never
    `package_root.resolve()` -- so a later re-point of that link is followed
    by every fresh interpreter without a second `.pth` rewrite."""
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    site_packages = tmp_path / "site-packages"
    package_root = tmp_path / "klabauter"
    package_root.mkdir()
    pth = _make_editable_install(site_packages, package_root)
    _stub_purelib(setup_mod, monkeypatch, site_packages)

    link = tmp_path / "engine-current"
    try:
        link.symlink_to(package_root)
    except OSError:
        # Trap: Windows without Developer Mode refuses symlinks (WinError 1314); a junction is
        # the shape the Windows engine link takes and needs no privilege.
        if sys.platform != "win32":
            raise
        import _winapi

        _winapi.CreateJunction(str(package_root), str(link))

    result = setup_mod.convert_editable_finder_to_plain_path(
        "py", package_root, engine_link=str(link)
    )

    assert "converted" in result
    assert pth.read_text(encoding="utf-8").strip() == str(link)


def test_convert_editable_finder_ignores_engine_link_that_does_not_match(
    setup_mod, monkeypatch, tmp_path
):
    """`engine_link` naming a DIFFERENT tree than `package_root` is not this
    checkout's link -- falls back to the plain resolved path, unchanged."""
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    site_packages = tmp_path / "site-packages"
    package_root = tmp_path / "klabauter"
    package_root.mkdir()
    other = tmp_path / "some-other-tree"
    other.mkdir()
    pth = _make_editable_install(site_packages, package_root)
    _stub_purelib(setup_mod, monkeypatch, site_packages)

    result = setup_mod.convert_editable_finder_to_plain_path(
        "py", package_root, engine_link=str(other)
    )

    assert "converted" in result
    assert pth.read_text(encoding="utf-8").strip() == str(package_root.resolve())


def test_convert_editable_finder_is_refused_by_the_machine_mutation_switch(
    setup_mod, monkeypatch, tmp_path
):
    """The `.pth` lives in site-packages, outside the settings home: with the
    kill switch set it stays byte-identical and the result names the skip."""
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    site_packages = tmp_path / "site-packages"
    package_root = tmp_path / "agent-klabauter"
    package_root.mkdir()
    pth = _make_editable_install(site_packages, package_root)
    before = pth.read_bytes()
    _stub_purelib(setup_mod, monkeypatch, site_packages)

    result = setup_mod.convert_editable_finder_to_plain_path("py", package_root)

    assert f"skip ({pth})" in result
    assert "converted" not in result
    assert pth.read_bytes() == before


def test_convert_editable_finder_refuses_a_root_the_dist_info_does_not_name(
    setup_mod, monkeypatch, tmp_path
):
    """The memo case (2026-09-03, coordinator-content-repo-em): handed a root that is not
    the installed one -- a pytest tmp dir -- the converter must leave the
    operator's `.pth` byte-identical and say why."""
    site_packages = tmp_path / "site-packages"
    installed_root = tmp_path / "agent-klabauter"
    installed_root.mkdir()
    pth = _make_editable_install(site_packages, installed_root)
    before = pth.read_bytes()
    _stub_purelib(setup_mod, monkeypatch, site_packages)

    stranger = tmp_path / "root"
    stranger.mkdir()
    result = setup_mod.convert_editable_finder_to_plain_path("py", stranger)

    assert result.startswith("skip:")
    assert "refusing to rewrite" in result
    assert pth.read_bytes() == before


def test_convert_editable_finder_refuses_when_no_dist_info_is_present(
    setup_mod, monkeypatch, tmp_path
):
    """Fails closed: a finder `.pth` with no dist-info beside it is not an
    install this function can vouch for, so it is left alone."""
    site_packages = tmp_path / "site-packages"
    package_root = tmp_path / "agent-klabauter"
    package_root.mkdir()
    pth = _make_editable_install(site_packages, package_root)
    import shutil as _shutil

    _shutil.rmtree(site_packages / "coordinator_core-0.1.0.dist-info")
    before = pth.read_bytes()
    _stub_purelib(setup_mod, monkeypatch, site_packages)

    result = setup_mod.convert_editable_finder_to_plain_path("py", package_root)

    assert result.startswith("skip: no coordinator_core-*.dist-info")
    assert pth.read_bytes() == before


def test_convert_editable_finder_is_idempotent_on_an_already_plain_pth(
    setup_mod, monkeypatch, tmp_path
):
    """A second install run reports `already plain-path` rather than
    rewriting the same bytes every time."""
    site_packages = tmp_path / "site-packages"
    package_root = tmp_path / "agent-klabauter"
    package_root.mkdir()
    pth = _make_editable_install(site_packages, package_root)
    pth.write_text(str(package_root.resolve()) + "\n", encoding="utf-8")
    _stub_purelib(setup_mod, monkeypatch, site_packages)

    result = setup_mod.convert_editable_finder_to_plain_path("py", package_root)

    assert "already plain-path" in result


# ---------------------------------------------------------------------------
# Interactive-prompt stdin guards
# ---------------------------------------------------------------------------


def test_input_call_sites_catch_runtime_error_not_only_eof(setup_mod):
    """Every `input()` in setup.py is guarded against BOTH exceptions a
    non-interactive stdin can raise, not just `EOFError`.

    Measured 2026-09-06: a stdin redirected from /dev/null makes `input()`
    raise `EOFError`, but a genuinely CLOSED stdin (`0<&-`) raises
    `RuntimeError: input(): lost sys.stdin` instead. A handler catching only
    `EOFError` therefore lets the second case escape and exit the installer
    non-zero on exactly the machines that have no operator -- and a non-zero
    exit from a cloud environment's setup script fails the whole session
    (https://code.claude.com/docs/en/cloud-environments, "Exit zero").

    AST-based rather than behavioural because both call sites sit behind
    platform/flag branches that a unit test cannot reach without a subprocess:
    the Homebrew offer is macOS-only, and the warm-engine prompt is skipped
    outright under `--i-am-agent`. The structural property is the thing worth
    pinning, and it is the thing a future edit would break.
    """
    tree = ast.parse(_SETUP_PY_PATH.read_text(encoding="utf-8"))

    def _handled_names(handler: ast.ExceptHandler) -> set[str]:
        node = handler.type
        if isinstance(node, ast.Name):
            return {node.id}
        if isinstance(node, ast.Tuple):
            return {e.id for e in node.elts if isinstance(e, ast.Name)}
        return set()

    def _contains_input_call(node: ast.AST) -> bool:
        return any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "input"
            for n in ast.walk(node)
        )

    guarded: list[int] = []
    for try_node in (n for n in ast.walk(tree) if isinstance(n, ast.Try)):
        if not any(_contains_input_call(stmt) for stmt in try_node.body):
            continue
        handled: set[str] = set()
        for handler in try_node.handlers:
            handled |= _handled_names(handler)
        assert {"EOFError", "RuntimeError"} <= handled, (
            f"input() at line {try_node.lineno} is guarded by {sorted(handled) or 'nothing'}; "
            "a closed stdin raises RuntimeError('input(): lost sys.stdin'), not EOFError"
        )
        guarded.append(try_node.lineno)

    # Denominator check: a refactor that moves an input() out of a try block
    # would otherwise make this test pass by finding nothing to assert on.
    input_calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "input"
    ]
    assert len(input_calls) == len(guarded), (
        f"{len(input_calls)} input() call(s) in setup.py but only {len(guarded)} inside a "
        "guarded try block — an unguarded prompt exits non-zero on a closed stdin"
    )
    assert guarded, "expected at least one guarded input() call site; found none"


# ---------------------------------------------------------------------------
# install_precompiled_bytecode — the standalone installer's own compileall leg
#
# Regression subject: this step lived only in the maximalist chain, so a box
# whose only install is `scripts/setup.py` (every cloud dispatch container)
# carried no `__pycache__` and paid compilation on every cold invocation —
# measured at 3.9x on the same CLI, same box, varying only the bytecode cache.
# ---------------------------------------------------------------------------


def _precompile_args():
    import types

    return types.SimpleNamespace()


def test_precompile_runs_compileall_under_each_resolved_interpreter(
    setup_mod, tmp_path, monkeypatch, capsys
):
    (tmp_path / "coordinator_core").mkdir()
    calls = []

    import coordinator_core.install.maximalist as maximalist

    monkeypatch.setattr(
        maximalist, "_compileall_interpreters", lambda *_a, **_kw: ["/fake/py-a", "/fake/py-b"]
    )

    class _Ok:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(
        maximalist,
        "_run_compileall",
        lambda interp, pkg_root: calls.append((interp, pkg_root)) or _Ok(),
    )

    setup_mod.install_precompiled_bytecode(tmp_path, _precompile_args())

    assert [c[0] for c in calls] == ["/fake/py-a", "/fake/py-b"]
    assert all(c[1] == tmp_path / "coordinator_core" for c in calls)
    assert "PASS [precompile]" in capsys.readouterr().out


def test_precompile_failure_is_advisory_not_fatal(setup_mod, tmp_path, monkeypatch, capsys):
    """A compile failure must never abort an otherwise working install."""
    (tmp_path / "coordinator_core").mkdir()

    import coordinator_core.install.maximalist as maximalist

    monkeypatch.setattr(maximalist, "_compileall_interpreters", lambda *_a, **_kw: ["/fake/py"])

    class _Fail:
        returncode = 1
        stderr = "boom"

    monkeypatch.setattr(maximalist, "_run_compileall", lambda interp, pkg_root: _Fail())

    setup_mod.install_precompiled_bytecode(tmp_path, _precompile_args())

    captured = capsys.readouterr()
    assert "[ADVISORY] precompile failed" in captured.err
    assert "PASS [precompile]" not in captured.out


def test_precompile_skips_when_no_interpreter_resolves(setup_mod, tmp_path, monkeypatch, capsys):
    (tmp_path / "coordinator_core").mkdir()

    import coordinator_core.install.maximalist as maximalist

    monkeypatch.setattr(maximalist, "_compileall_interpreters", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        maximalist,
        "_run_compileall",
        lambda *_a, **_kw: pytest.fail("compileall must not run with no interpreter"),
    )

    setup_mod.install_precompiled_bytecode(tmp_path, _precompile_args())

    assert "no interpreter resolved" in capsys.readouterr().err


def test_precompile_skips_when_package_root_absent(setup_mod, tmp_path, monkeypatch, capsys):
    """No `coordinator_core/` under the resolved root — skip, never crash."""
    import coordinator_core.install.maximalist as maximalist

    monkeypatch.setattr(
        maximalist,
        "_run_compileall",
        lambda *_a, **_kw: pytest.fail("compileall must not run without a package root"),
    )

    setup_mod.install_precompiled_bytecode(tmp_path, _precompile_args())

    assert "not found — skipping precompile" in capsys.readouterr().err


# --- engine channel: candidate on a makers' box, main otherwise (PM 2026-09-23) ---


def _no_engine_source(monkeypatch):
    import coordinator_core.engine_root as engine_root

    monkeypatch.setattr(engine_root, "engine_source_root", lambda: None)


def test_channel_is_main_without_agent_klabauter_or_doe(setup_mod, monkeypatch, tmp_path):
    _no_engine_source(monkeypatch)
    oss_coordinator = tmp_path / "coordinator-claude"
    (oss_coordinator / ".claude-plugin").mkdir(parents=True)
    assert setup_mod._authoring_tree_on_box(oss_coordinator) is None


def test_channel_is_candidate_with_the_agent_klabauter_source_tree(setup_mod, monkeypatch, tmp_path):
    import coordinator_core.engine_root as engine_root

    monkeypatch.setattr(engine_root, "engine_source_root", lambda: str(tmp_path))
    assert "engine source tree" in setup_mod._authoring_tree_on_box(tmp_path / "absent")


def test_a_registered_but_missing_agent_klabauter_tree_does_not_count(setup_mod, monkeypatch, tmp_path):
    import coordinator_core.engine_root as engine_root

    monkeypatch.setattr(engine_root, "engine_source_root", lambda: str(tmp_path / "gone"))
    assert setup_mod._authoring_tree_on_box(tmp_path / "absent") is None


def test_a_source_key_pointed_at_the_published_mirror_does_not_count(setup_mod, monkeypatch, tmp_path):
    """A consumer box has only the mirror; a stale key naming it must not flip it to candidate."""
    import types

    import coordinator_core.engine_root as engine_root

    mirror = tmp_path / "agent-klabauter"
    mirror.mkdir()
    fake_shim = types.SimpleNamespace(_ml_dir=lambda: None, _registry_value=lambda _dir, _key: str(mirror))
    monkeypatch.setattr(engine_root, "_load_shim", lambda: fake_shim)
    monkeypatch.setattr(engine_root, "published_engine_mirror_path", lambda: str(mirror))
    assert setup_mod._authoring_tree_on_box(tmp_path / "absent") is None


def test_channel_is_candidate_with_the_doe_source_tree(setup_mod, monkeypatch, tmp_path):
    _no_engine_source(monkeypatch)
    doe = tmp_path / "coordinator-content-repo"
    (doe / "coordinator" / "cockpit-contract").mkdir(parents=True)
    assert "DoE source tree" in setup_mod._authoring_tree_on_box(doe)


class _CompleteReport:
    complete = True
    forwarder_derivation_error = None
    forwarder_missing: list = []
    forwarder_unverified: list = []


@pytest.mark.parametrize("forwarders_failed", [False, True])
def test_verify_settings_home_fails_when_the_forwarder_writer_failed(
    forwarders_failed, setup_mod, tmp_path, monkeypatch, capsys
):
    """A presence-complete report is not a PASS when this run's forwarder
    writer reported failures: an older image at the path satisfies presence
    for a name the writer failed to refresh."""
    from coordinator_core import _settings_home
    from coordinator_core.group_em.box_registry import ensure_identity
    from coordinator_core.install import settings_home_report

    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(settings_home_report, "check_settings_home", lambda *_a: _CompleteReport())
    monkeypatch.setattr(settings_home_report, "format_report_lines", lambda _r: [])
    ensure_identity(tmp_path)

    failed = setup_mod.install_verify_settings_home(
        Path(__file__).resolve().parent.parent, forwarders_failed=forwarders_failed
    )

    assert failed is forwarders_failed
    captured = capsys.readouterr()
    assert ("PASS [settings-home] complete" in captured.out) is not forwarders_failed
    assert ("FAIL bin/ forwarders" in captured.out) is forwarders_failed
    assert ("is incomplete" in captured.err) is forwarders_failed


def test_verify_settings_home_refuses_pass_without_box_identity(setup_mod, tmp_path, monkeypatch, capsys):
    from coordinator_core import _settings_home
    from coordinator_core.group_em import box_registry  # noqa: F401  (bind settings_home before the patch)
    from coordinator_core.install import settings_home_report

    monkeypatch.setattr(_settings_home, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(settings_home_report, "check_settings_home", lambda *_a: _CompleteReport())
    monkeypatch.setattr(settings_home_report, "format_report_lines", lambda _r: [])

    assert setup_mod.install_verify_settings_home(Path(__file__).resolve().parent.parent) is False

    captured = capsys.readouterr()
    assert "PASS [settings-home] complete" not in captured.out
    assert "FAIL box identity" in captured.out and "doctor --fix" in captured.out
    assert "is incomplete" in captured.err


_LEGACY_HOME = ".coordinator-claude-settings"
_NEW_HOME = ".agent-coordinator-settings"
_AGENT_KLABAUTER_ROOT = Path(__file__).resolve().parent.parent


def _box_home(tmp_path, monkeypatch, *, legacy: bool, new: bool) -> Path:
    home = tmp_path / "boxhome"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    for flag, name in ((legacy, _LEGACY_HOME), (new, _NEW_HOME)):
        if flag:
            (home / name).mkdir()
            (home / name / "marker").write_text("x")
    return home


def _main_call_order() -> list:
    tree = ast.parse(_SETUP_PY_PATH.read_text(encoding="utf-8"))
    main_func = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "main")
    return [
        n.func.id for n in ast.walk(main_func)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    ]


def test_main_gives_a_fresh_box_the_legacy_directory_before_anything_writes_the_home():
    calls = _main_call_order()
    assert calls.index("ensure_settings_home_step_on_fresh_box") < calls.index("migrate_legacy_content_root")
    assert calls.index("ensure_settings_home_step_on_fresh_box") < calls.index("register_agent_klabauter_root")


def test_main_reports_the_unmoved_directory_after_the_install_steps():
    calls = _main_call_order()
    assert calls.index("report_unmoved_settings_home") > calls.index("install_verify_settings_home")


def test_setup_gives_a_box_with_neither_directory_the_canonical_one(setup_mod, tmp_path, monkeypatch, capsys):
    home = _box_home(tmp_path, monkeypatch, legacy=False, new=False)

    setup_mod.ensure_settings_home_step_on_fresh_box(_AGENT_KLABAUTER_ROOT)

    assert (home / _NEW_HOME).is_dir() and not (home / _LEGACY_HOME).exists()
    assert f"CREATED [settings-home] {home / _NEW_HOME}" in capsys.readouterr().out


@pytest.mark.parametrize("legacy,new", [(True, False), (False, True)])
def test_setup_creates_no_directory_on_a_box_that_holds_either(
    setup_mod, tmp_path, monkeypatch, capsys, legacy, new
):
    home = _box_home(tmp_path, monkeypatch, legacy=legacy, new=new)

    setup_mod.ensure_settings_home_step_on_fresh_box(_AGENT_KLABAUTER_ROOT)

    assert (home / _LEGACY_HOME).exists() is legacy and (home / _NEW_HOME).exists() is new
    assert "CREATED" not in capsys.readouterr().out


def test_setup_reports_an_unmoved_directory_and_moves_nothing(setup_mod, tmp_path, monkeypatch, capsys):
    from coordinator_core.install import install_root_scope

    monkeypatch.setattr(install_root_scope, "redirected_install_reason", lambda: None)
    home = _box_home(tmp_path, monkeypatch, legacy=True, new=False)

    setup_mod.report_unmoved_settings_home(_AGENT_KLABAUTER_ROOT)

    out = capsys.readouterr().out
    assert "settings home not moved" in out and str(home / _LEGACY_HOME) in out
    assert "settings_home_cutover check" in out and "settings_home_cutover apply" in out
    assert (home / _LEGACY_HOME / "marker").is_file() and not (home / _NEW_HOME).exists()


def test_setup_reports_nothing_for_a_redirected_install_or_a_moved_box(setup_mod, tmp_path, monkeypatch, capsys):
    from coordinator_core.install import install_root_scope

    home = _box_home(tmp_path, monkeypatch, legacy=True, new=False)
    monkeypatch.setattr(install_root_scope, "redirected_install_reason", lambda: "sandbox")
    setup_mod.report_unmoved_settings_home(_AGENT_KLABAUTER_ROOT)
    assert "not moved" not in capsys.readouterr().out

    monkeypatch.setattr(install_root_scope, "redirected_install_reason", lambda: None)
    (home / _LEGACY_HOME / "marker").unlink()
    (home / _LEGACY_HOME).rmdir()
    (home / _NEW_HOME).mkdir()
    (home / _NEW_HOME / "marker").write_text("x")
    setup_mod.report_unmoved_settings_home(_AGENT_KLABAUTER_ROOT)
    assert capsys.readouterr().out == ""


def _klabauter_setup_run(setup_mod, tmp_path, monkeypatch, capsys, with_agent_klabauter):
    from coordinator_core.install import _shared

    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: None)
    repo_root = tmp_path / "agent-klabauter"
    repo_root.mkdir()
    (repo_root / "AGENTS.md").write_text("# agent-klabauter — Agent Entry Point\n")
    if with_agent_klabauter:
        mk = tmp_path / "agent-klabauter" / "docs" / "install"
        mk.mkdir(parents=True)
        (mk / "agent-install-manifest.json").write_text(
            json.dumps({"repo_id": setup_mod._AGENT_KLABAUTER_MANIFEST_REPO_ID})
        )
    setup_mod.register_agent_klabauter_root(repo_root, "test-source", repo_root, _override_args(setup_mod))
    return capsys.readouterr().out


def test_klabauter_install_registers_agent_klabauter_when_sibling_checkout(
    setup_mod, tmp_path, monkeypatch, capsys
):
    out = _klabauter_setup_run(setup_mod, tmp_path, monkeypatch, capsys, with_agent_klabauter=True)
    assert "repos.agent_klabauter" in out
    assert "engine.working_repos.agent_klabauter" not in out


def test_klabauter_install_without_agent_klabauter_checkout_skips_agent_klabauter(
    setup_mod, tmp_path, monkeypatch, capsys
):
    import coordinator_core.engine_root as er

    monkeypatch.setattr(er, "engine_source_root", lambda *a, **k: None)
    out = _klabauter_setup_run(setup_mod, tmp_path, monkeypatch, capsys, with_agent_klabauter=False)
    assert "repos.agent_klabauter" not in out


def test_symbols_hint_prints_example_retrieval_repo_line_when_symbol_extract_absent(
    setup_mod, monkeypatch, tmp_path, capsys
):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0"\n\n'
        "[project.optional-dependencies]\n"
        'symbols = ["example-retrieval-repo-symbol-extract[tree-sitter]"]\n',
        encoding="utf-8",
    )
    setup_mod.print_symbols_extra_hint(tmp_path)
    out = capsys.readouterr().out
    assert "project-rag" in out
    assert "pip install" in out and "[symbols]" in out


def test_symbols_hint_silent_when_symbols_extra_absent(
    setup_mod, monkeypatch, tmp_path, capsys
):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0"\n', encoding="utf-8"
    )
    setup_mod.print_symbols_extra_hint(tmp_path)
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------
# --check target label + remediation (C02)
# ---------------------------------------------------------------------------


def test_check_target_label_names_each_identity(setup_mod, tmp_path):
    assert setup_mod.check_target_label(setup_mod.IDENTITY_AUTHORING, tmp_path) == (
        f"target: authoring checkout {tmp_path}"
    )
    assert setup_mod.check_target_label(setup_mod.IDENTITY_MIRROR, tmp_path) == (
        f"target: published engine root {tmp_path}"
    )


def test_check_remediation_on_authoring_names_published_root_setup(setup_mod, tmp_path):
    msg = setup_mod.check_failure_remediation(
        setup_mod.IDENTITY_AUTHORING, tmp_path, lambda key: "/pub/agent-klabauter"
    )
    assert str(Path("/pub/agent-klabauter") / "scripts" / "setup.py") in msg
    assert "clear at publication" in msg
    assert "re-run scripts/setup.py" not in msg


def test_check_remediation_on_authoring_without_registered_published_root(setup_mod, tmp_path):
    msg = setup_mod.check_failure_remediation(setup_mod.IDENTITY_AUTHORING, tmp_path, lambda key: None)
    assert "repos.agent_klabauter unset" in msg
    assert "re-run scripts/setup.py" not in msg


def test_check_remediation_on_published_root_names_that_roots_setup(setup_mod, tmp_path):
    msg = setup_mod.check_failure_remediation(setup_mod.IDENTITY_MIRROR, tmp_path, lambda key: "/other")
    assert str(tmp_path / "scripts" / "setup.py") in msg
    assert "/other" not in msg


@pytest.mark.parametrize("identity,label", [("authoring", "authoring checkout"), ("mirror", "published engine root")])
def test_run_check_prints_target_and_published_remediation_on_failure(
    setup_mod, monkeypatch, capsys, identity, label
):
    from coordinator_core.install import setup_check

    ident = setup_mod.IDENTITY_AUTHORING if identity == "authoring" else setup_mod.IDENTITY_MIRROR
    monkeypatch.setattr(setup_mod, "resolve_repo_identity", lambda root: ident)
    monkeypatch.setattr(
        setup_check, "run_checks", lambda *a, **k: [setup_check.CheckItem("x", False, "broken")]
    )
    monkeypatch.setattr(setup_mod, "check_installed_exec_bit_parity", lambda *a, **k: setup_check.CheckItem("y", True, "ok"))
    monkeypatch.setattr(setup_mod, "fleet_test_env_lines", lambda *a, **k: [])
    root = Path(__file__).resolve().parent.parent
    assert setup_mod.run_check(root) == 1
    out = capsys.readouterr().out
    assert f"target: {label} {root}" in out
    failed = [line for line in out.splitlines() if line.startswith("check: FAILED")]
    assert failed and "re-run scripts/setup.py" not in failed[0]


def _run_check_with_profile(setup_mod, monkeypatch, profile, fleet_items, **run_check_kwargs):
    from coordinator_core import machine_profile as mp
    from coordinator_core.install import fleet_test_env, setup_check

    calls = []
    monkeypatch.setattr(setup_mod, "resolve_repo_identity", lambda root: setup_mod.IDENTITY_AUTHORING)
    monkeypatch.setattr(setup_check, "run_checks", lambda *a, **k: [setup_check.CheckItem("x", True, "ok")])
    monkeypatch.setattr(
        setup_mod, "check_installed_exec_bit_parity", lambda *a, **k: setup_check.CheckItem("y", True, "ok")
    )
    monkeypatch.setattr(mp, "machine_profile", lambda: profile)

    def _fleet(bin_dir, engine_py, *, install):
        calls.append((bin_dir, engine_py, install))
        return fleet_items

    monkeypatch.setattr(fleet_test_env, "fleet_test_env_items", _fleet)
    root = Path(__file__).resolve().parent.parent
    return setup_mod.run_check(root, **run_check_kwargs), calls, root


def test_run_check_author_prints_fleet_fail_line_and_exits_1(setup_mod, monkeypatch, capsys):
    from coordinator_core.install import setup_check

    bad = setup_check.CheckItem("fleet-test-env:doe", False, "missing: yaml")
    rc, calls, root = _run_check_with_profile(setup_mod, monkeypatch, "author", [bad])
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL [fleet-test-env:doe] missing: yaml" in out
    assert calls == [(root / "coordinator" / "bin", sys.executable, False)]


@pytest.mark.usefixtures("published_engine")
def test_skip_fleet_test_env_flag_reaches_run_check_and_needs_check(setup_mod, monkeypatch, capsys):
    from coordinator_core.install import setup_check

    assert setup_mod.parse_args(["--i-am-agent", "--check", "--skip-fleet-test-env"]).skip_fleet_test_env is True
    assert setup_mod.parse_args(["--i-am-agent", "--check"]).skip_fleet_test_env is False
    for refused in (["--i-am-agent", "--skip-fleet-test-env"], ["--i-am-agent", "--register-only", "--skip-fleet-test-env"]):
        with pytest.raises(setup_mod.ArgError, match="--skip-fleet-test-env requires --check"):
            setup_mod.parse_args(refused)

    seen = []
    with monkeypatch.context() as patched:
        patched.setattr(setup_mod, "run_check", lambda root, **kw: seen.append(kw) or 0)
        patched.setattr(setup_mod, "install_foreign_hosts", lambda *a, **k: 0)
        patched.setattr(setup_mod, "check_device_enrolment", lambda *a, **k: 0)
        assert setup_mod.main(["--i-am-agent", "--check", "--skip-fleet-test-env"]) == 0
        assert setup_mod.main(["--i-am-agent", "--check"]) == 0
    assert seen == [{"skip_fleet_test_env": True}, {"skip_fleet_test_env": False}]

    bad = setup_check.CheckItem("fleet-test-env:doe", False, "missing: yaml")
    rc, calls, _root = _run_check_with_profile(setup_mod, monkeypatch, "author", [bad], skip_fleet_test_env=True)
    assert rc == 0 and calls == [] and "fleet-test-env" not in capsys.readouterr().out
    rc, calls, _root = _run_check_with_profile(setup_mod, monkeypatch, "author", [bad])
    assert rc == 1 and len(calls) == 1 and "fleet-test-env:doe" in capsys.readouterr().out


def test_run_check_consumer_prints_no_fleet_line_and_skips_the_walk(setup_mod, monkeypatch, capsys):
    from coordinator_core.install import setup_check

    bad = setup_check.CheckItem("fleet-test-env:doe", False, "missing: yaml")
    rc, calls, _root = _run_check_with_profile(setup_mod, monkeypatch, "consumer", [bad])
    out = capsys.readouterr().out
    assert rc == 0
    assert "fleet-test-env" not in out
    assert calls == []


@pytest.mark.usefixtures("published_engine")
def test_main_install_warns_never_fails_on_author_fleet_fail_with_install_true(setup_mod, monkeypatch, tmp_path, capsys):
    from coordinator_core import machine_profile as mp
    from coordinator_core.install import fleet_test_env, setup_check

    calls = []
    monkeypatch.setattr(setup_mod, "provision_deps", lambda *a, **k: (sys.executable, ["dep"]))
    monkeypatch.setattr(setup_mod, "resolve_repo_identity", lambda root: setup_mod.IDENTITY_AUTHORING)
    real_lines = setup_mod.fleet_test_env_lines
    _stub_main_beyond_provisioning(setup_mod, monkeypatch, tmp_path)
    monkeypatch.setattr(setup_mod, "fleet_test_env_lines", real_lines)
    monkeypatch.setattr(mp, "machine_profile", lambda: "author")

    def _fleet(bin_dir, engine_py, *, install):
        calls.append((engine_py, install))
        return [setup_check.CheckItem("fleet-test-env:doe", False, "missing: yaml")]

    monkeypatch.setattr(fleet_test_env, "fleet_test_env_items", _fleet)
    order = []
    monkeypatch.setattr(setup_mod, "register_agent_klabauter_root", lambda root, *a, **k: order.append("register") or root)
    assert setup_mod.main(["--i-am-agent"]) == 0
    assert order == ["register"]
    assert calls == [(sys.executable, True)]
    captured = capsys.readouterr()
    assert "WARN [fleet-test-env:doe] missing: yaml" in captured.out
    assert "FAIL [fleet-test-env" not in captured.out + captured.err


def test_statusline_absence_passes_but_a_stale_or_unresolvable_command_still_fails(setup_mod, tmp_path):
    from coordinator_core.install import setup_check

    _write = lambda payload: (tmp_path / "settings.json").write_text(json.dumps(payload), encoding="utf-8")
    _write({})
    absent = setup_mod.statusline_absence_is_not_a_fail([setup_check.check_statusline(tmp_path)])[0]
    assert absent.ok and absent.name == "statusline"
    _write({"statusLine": {"type": "command", "command": str(tmp_path / "missing")}})
    broken = setup_mod.statusline_absence_is_not_a_fail([setup_check.check_statusline(tmp_path)])[0]
    assert not broken.ok
    other = setup_check.CheckItem("guards", False, "no statusLine.command in x")
    assert not setup_mod.statusline_absence_is_not_a_fail([other])[0].ok


@pytest.mark.usefixtures("published_engine")
def test_main_register_only_exits_nonzero_when_forwarders_missing(setup_mod, monkeypatch, tmp_path):
    """Registration alone cannot vouch for the box: a missing forwarder member fails the run."""
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    monkeypatch.setattr(setup_mod, "provision_deps", lambda *a, **k: pytest.fail("provisioned"))
    monkeypatch.setattr(setup_mod, "resolve_python", lambda: "/usr/bin/python3")
    monkeypatch.setattr(setup_mod, "derive_deps", lambda _p: (["dep==1"], ["dep"]))
    monkeypatch.setattr(setup_mod, "register_agent_klabauter_root", lambda root, *a, **k: root)
    monkeypatch.setattr(setup_mod, "offer_warm_opt_in", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "verify_coordinator_core_importable", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "check_dialect_guard_armed", lambda *a, **k: None)
    monkeypatch.setattr(setup_mod, "run_health_probe", lambda *a, **k: False)
    monkeypatch.setattr(
        setup_mod, "_register_only_forwarder_item", lambda root: types.SimpleNamespace(ok=False, line=lambda: "FAIL")
    )
    assert setup_mod.main(["--register-only", "--i-am-agent"]) == 1


# ---------------------------------------------------------------------------
# F20/F21: DoE presence from evidence (sentinel / content-root pointer /
# plugin.mirrors live_path), never from a directory name.
# ---------------------------------------------------------------------------


def _f20_box(setup_mod, monkeypatch, tmp_path, *, evidence=True):
    """A DoE box: sentinel-bearing DoE tree plus a sibling OSS `agent-coordinator` clone."""
    doe = tmp_path / "DoE-tree"
    (doe / "coordinator").mkdir(parents=True)
    (doe / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    (doe / ".claude-plugin").mkdir()
    (doe / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")
    (doe / "commands").mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    oss = _coordinator_claude_clone(tmp_path)
    monkeypatch.delenv("COORDINATOR_CLAUDE_ROOT", raising=False)
    monkeypatch.setattr(setup_mod, "_coordinator_root_from_content_root", lambda: None)
    monkeypatch.setattr(setup_mod, "_doe_evidence_values", lambda: [str(doe)] if evidence else [])
    return repo, doe, oss


def test_f20_sibling_oss_clone_does_not_win_over_doe_evidence(setup_mod, monkeypatch, tmp_path):
    repo, doe, oss = _f20_box(setup_mod, monkeypatch, tmp_path)
    root, source = setup_mod._resolve_coordinator_claude_root(repo, setup_mod.Args())
    assert root == doe and root != oss
    assert source.rung is setup_mod.CoordSourceRung.REGISTRY_CONTENT_SOURCE
    assert source.is_unresolved is False


def test_f20_sibling_default_still_used_without_doe_evidence(setup_mod, monkeypatch, tmp_path):
    repo, _doe, oss = _f20_box(setup_mod, monkeypatch, tmp_path, evidence=False)
    root, source = setup_mod._resolve_coordinator_claude_root(repo, setup_mod.Args())
    assert root == oss
    assert source.rung is setup_mod.CoordSourceRung.SIBLING_DIR_DEFAULT


def test_f20_evidence_naming_an_oss_clone_is_not_doe_presence(setup_mod, monkeypatch, tmp_path):
    oss = _coordinator_claude_clone(tmp_path)
    monkeypatch.setattr(setup_mod, "_doe_evidence_values", lambda: ["", str(oss), str(tmp_path / "gone")])
    assert setup_mod._doe_tree_from_evidence() is None


def _f20_registry_box(monkeypatch, tmp_path, registry_text, pointer=None):
    home = tmp_path / "settings-home"
    (home / "machine-local").mkdir(parents=True)
    (home / "machine-local" / "registry.local.toml").write_text(registry_text, encoding="utf-8")
    if pointer is not None:
        (home / "machine-local" / ".coordinator-content-root").write_text(pointer + "\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "nohome"))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)


def test_f20_evidence_collects_pointer_and_registry_keys(setup_mod, monkeypatch, tmp_path):
    monkeypatch.undo()  # drop the autouse stub so the real collector runs
    _f20_registry_box(
        monkeypatch,
        tmp_path,
        "[engine.working_repos]\ncontent_root = '/reg/content'\n"
        "[plugin.mirrors.agent-coordinator]\nlive_path = '/reg/live'\n",
        pointer="/ptr",
    )
    values = [v for v in setup_mod._doe_evidence_values() if v]
    assert values == ["/ptr", "/reg/content", "/reg/live"]


def test_f20_setup_and_installer_share_one_predicate(setup_mod, monkeypatch, tmp_path):
    doe = tmp_path / "DoE-tree"
    doe.mkdir()
    (doe / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    monkeypatch.undo()
    _f20_registry_box(monkeypatch, tmp_path, "", pointer=str(doe))
    install = setup_mod._install_module()
    assert setup_mod._doe_tree_from_evidence() == doe == install.doe_tree_from_evidence()
    assert setup_mod._is_doe_tree(doe) is install.is_doe_tree(doe) is True


def test_f20_authoring_tree_finds_doe_through_an_oss_coord_path(setup_mod, monkeypatch, tmp_path):
    _no_engine_source(monkeypatch)
    _repo, doe, oss = _f20_box(setup_mod, monkeypatch, tmp_path)
    assert setup_mod._authoring_tree_on_box(oss) == f"DoE source tree at {doe}"
    monkeypatch.setattr(setup_mod, "_doe_evidence_values", lambda: [])
    assert setup_mod._authoring_tree_on_box(oss) is None


def test_f20_no_flag_install_keeps_candidate_and_registers_the_doe_tree(
    setup_mod, tmp_path, monkeypatch, capsys
):
    import coordinator_core.machine_resolver as mr
    from coordinator_core.install import _shared

    _no_engine_source(monkeypatch)
    monkeypatch.setattr(_shared, "resolve_machine_local_cli", lambda plugin_root: None)
    monkeypatch.setattr(mr, "registry_get", lambda key: None)
    monkeypatch.setattr(setup_mod, "_discover_agent_klabauter_checkout", lambda repo_root: None)
    repo_root, doe, oss = _f20_box(setup_mod, monkeypatch, tmp_path)
    (repo_root / "AGENTS.md").write_text("# agent-klabauter — Agent Entry Point\n")
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()

    setup_mod.register_agent_klabauter_root(agent_klabauter_root, "test-source", repo_root, _override_args(setup_mod))

    out = capsys.readouterr().out
    assert "engine channel: candidate" in out
    assert "machine-local set engine.target candidate" in out
    assert f"machine-local set repos.content_root {doe}" in out
    assert str(oss) not in out


def _source_resolution(setup_mod, rung):
    return setup_mod.CoordSourceResolution(rung=setup_mod.CoordSourceRung[rung], display="test")


@pytest.mark.parametrize("rung", ["FLAG", "ENV", "REGISTRY_CONTENT_SOURCE"])
def test_f21_content_root_rewrites_a_stale_oss_content_root(setup_mod, monkeypatch, tmp_path, rung):
    import coordinator_core.machine_resolver as mr

    _repo, doe, oss = _f20_box(setup_mod, monkeypatch, tmp_path)
    monkeypatch.setattr(mr, "registry_get", lambda key: str(oss))
    pending = setup_mod._unset_content_root_registration(doe, _source_resolution(setup_mod, rung), doe)
    assert pending == {"repos.content_root": str(doe)}


@pytest.mark.parametrize("already_seeded", [False, True])
def test_register_content_root_uses_physical_directory(setup_mod, monkeypatch, tmp_path, already_seeded):
    import coordinator_core.machine_resolver as mr

    _repo, doe, _oss = _f20_box(setup_mod, monkeypatch, tmp_path)
    alias = tmp_path / "installer-alias"
    try:
        alias.symlink_to(doe, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlink unavailable: {exc}")
    monkeypatch.setattr(mr, "registry_get", lambda key: str(alias) if already_seeded else None)
    args = _override_args(setup_mod)
    args.coordinator_root = str(alias)
    coord_path, source = setup_mod._resolve_coordinator_claude_root(_repo, args)
    pending = setup_mod._unset_content_root_registration(coord_path, source, doe)
    assert pending == {"repos.content_root": str(doe.resolve())}


def test_f21_stale_repair_leaves_deliberate_values_alone(setup_mod, monkeypatch, tmp_path):
    import coordinator_core.machine_resolver as mr

    _repo, doe, oss = _f20_box(setup_mod, monkeypatch, tmp_path)
    other_doe = tmp_path / "other-doe"
    other_doe.mkdir()
    (other_doe / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    flag = _source_resolution(setup_mod, "FLAG")
    # a deliberate DoE value is not clobbered by another DoE root
    monkeypatch.setattr(mr, "registry_get", lambda key: str(other_doe))
    assert setup_mod._unset_content_root_registration(doe, flag, doe) == {}
    # a lower rung (sibling guess) never overwrites a set value
    monkeypatch.setattr(mr, "registry_get", lambda key: str(oss))
    sibling = _source_resolution(setup_mod, "SIBLING_DIR_DEFAULT")
    assert setup_mod._unset_content_root_registration(doe, sibling, doe) == {}
    # an explicit OSS root does not overwrite either
    assert setup_mod._unset_content_root_registration(oss, flag, oss) == {}


def test_refresh_group_em_home_states_arming_is_post_install(setup_mod, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    from coordinator_core.group_em import gem_home

    monkeypatch.setattr(
        gem_home, "ensure_home_report", lambda refresh=False: {"home": "HOME", "seed": "refreshed"}
    )

    setup_mod.refresh_group_em_home(tmp_path, None)

    out = capsys.readouterr().out
    assert "home refreshed from template: HOME" in out
    assert "post-install" in out
    assert "/group-em" in out


def _write_test_extra_pyproject(root, specs):
    body = ", ".join(f'"{s}"' for s in specs)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
        f"[project.optional-dependencies]\ntest = [{body}]\n",
        encoding="utf-8",
    )


def test_handle_test_tooling_default_names_pip_line_for_missing_only(setup_mod, monkeypatch, tmp_path, capsys):
    _write_test_extra_pyproject(tmp_path, ["pytest>=8.0", "pytest-timeout>=2.3"])
    monkeypatch.setattr(
        setup_mod, "_probe_dist_versions", lambda py, dists: {"pytest": "9.0.1", "pytest-timeout": None}
    )
    installs = []
    monkeypatch.setattr(setup_mod, "_install_test_deps", lambda *a, **k: installs.append(a))

    setup_mod.handle_test_tooling(tmp_path, "/engine/python", setup_mod.Args())

    out = capsys.readouterr().out
    assert "/engine/python -m pip install \"pytest-timeout>=2.3\"" in out
    assert "pytest>=8.0" not in out.split("-m pip install")[-1]
    assert installs == []


def test_handle_test_tooling_with_flag_installs_declared_specs(setup_mod, monkeypatch, tmp_path, capsys):
    _write_test_extra_pyproject(tmp_path, ["pytest>=8.0", "pytest-timeout>=2.3"])
    monkeypatch.setattr(
        setup_mod,
        "_probe_dist_versions",
        lambda py, dists: {"pytest": "9.0.1", "pytest-timeout": "2.3.1"},
    )
    installs = []
    monkeypatch.setattr(setup_mod, "_install_test_deps", lambda py, specs: installs.append((py, specs)))
    args = setup_mod.Args()
    args.with_test_deps = True

    setup_mod.handle_test_tooling(tmp_path, "/engine/python", args)

    assert installs == [("/engine/python", ["pytest>=8.0", "pytest-timeout>=2.3"])]
    assert "pip install" not in capsys.readouterr().out


def test_install_box_identity_mints_once_and_never_rewrites(setup_mod, tmp_path, monkeypatch, capsys):
    from coordinator_core.group_em import box_registry
    from coordinator_core.group_em.box_registry import local_box_id

    monkeypatch.setattr(box_registry, "settings_home", lambda: tmp_path)
    agent_klabauter_root = Path(__file__).resolve().parent.parent
    setup_mod.install_box_identity(agent_klabauter_root)
    minted = local_box_id(tmp_path)
    assert minted.startswith("box-")
    assert minted in capsys.readouterr().out

    setup_mod.install_box_identity(agent_klabauter_root)
    assert local_box_id(tmp_path) == minted


def test_install_box_identity_failure_is_advisory_naming_doctor_fix(setup_mod, monkeypatch, capsys):
    import coordinator_core.group_em.box_registry as box_registry

    def _boom(home=None):
        raise OSError("read-only")

    monkeypatch.setattr(box_registry, "ensure_identity", _boom)
    setup_mod.install_box_identity(Path(__file__).resolve().parent.parent)
    err = capsys.readouterr().err
    assert "ADVISORY" in err and "doctor --fix" in err


def test_handle_test_tooling_satisfied_prints_no_pip_line(setup_mod, monkeypatch, tmp_path, capsys):
    _write_test_extra_pyproject(tmp_path, ["pytest-timeout>=2.3"])
    monkeypatch.setattr(setup_mod, "_probe_dist_versions", lambda py, dists: {"pytest-timeout": "2.3.1"})
    setup_mod.handle_test_tooling(tmp_path, "/engine/python", setup_mod.Args())
    assert "pip install" not in capsys.readouterr().out


def test_plugin_root_source_path_resolves_to_clone_root(setup_mod, monkeypatch, tmp_path):
    clone = tmp_path / "doe"
    plugin = clone / "coordinator"
    plugin.mkdir(parents=True)
    _add_source_evidence(clone)
    _add_source_evidence(plugin)
    repo, _ = _publisher_box(
        setup_mod, monkeypatch, tmp_path,
        {"plugin.mirrors.agent-coordinator.source_path": str(plugin)},
    )
    assert setup_mod._resolve_coordinator_claude_root(repo, setup_mod.Args())[0] == clone


def test_content_root_naming_a_coordinator_dir_is_not_stripped(setup_mod, monkeypatch, tmp_path):
    odd = tmp_path / "doe" / "coordinator"
    odd.mkdir(parents=True)
    _add_source_evidence(odd)
    _publisher_box(
        setup_mod, monkeypatch, tmp_path,
        {"engine.working_repos.content_root": str(odd)},
    )
    got = setup_mod._content_source_from_registry()
    assert got is not None and got[1] == "engine.working_repos.content_root"
    assert got[0].name == "coordinator"


def _discovery_box(setup_mod, monkeypatch, tmp_path, merged):
    engine_tree = tmp_path / "agent-klabauter"
    engine_tree.mkdir()
    monkeypatch.setattr("coordinator_core.machine_resolver.merged_flat_registry", lambda: dict(merged))
    monkeypatch.setattr(setup_mod, "resolve_repo_identity", lambda _r: setup_mod.IDENTITY_AUTHORING)
    writes = {}
    return engine_tree, writes


def test_install_repo_discovery_seeds_unset_agent_klabauter_source_path(setup_mod, monkeypatch, tmp_path):
    engine_tree, writes = _discovery_box(setup_mod, monkeypatch, tmp_path, {})
    setup_mod.install_repo_discovery(engine_tree, engine_tree, setup_mod.Args(), write=writes.__setitem__)
    assert writes.get("plugin.mirrors.project-makima.source_path") == str(engine_tree)


def test_install_repo_discovery_never_overwrites_set_agent_klabauter_source_path(setup_mod, monkeypatch, tmp_path):
    engine_tree, writes = _discovery_box(
        setup_mod, monkeypatch, tmp_path,
        {"plugin.mirrors.project-makima.source_path": str(tmp_path / "elsewhere")},
    )
    setup_mod.install_repo_discovery(engine_tree, engine_tree, setup_mod.Args(), write=writes.__setitem__)
    assert "plugin.mirrors.project-makima.source_path" not in writes


def test_install_repo_discovery_does_not_seed_agent_klabauter_source_path_from_a_mirror_clone(setup_mod, monkeypatch, tmp_path):
    engine_tree, writes = _discovery_box(setup_mod, monkeypatch, tmp_path, {})
    monkeypatch.setattr(setup_mod, "resolve_repo_identity", lambda _r: setup_mod.IDENTITY_MIRROR)
    setup_mod.install_repo_discovery(engine_tree, engine_tree, setup_mod.Args(), write=writes.__setitem__)
    assert "plugin.mirrors.project-makima.source_path" not in writes


def test_process_local_engine_root_cannot_repoint_installed_door(setup_mod, monkeypatch, tmp_path, capsys):
    stable = tmp_path / "published"
    scratch = tmp_path / "scratch"
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(scratch))
    monkeypatch.setattr(setup_mod._engine_root_module(), "published_engine_mirror_path", lambda: stable)
    args = setup_mod.Args()

    assert not setup_mod._check_durable_install_root(scratch, args)
    assert "process-local" in capsys.readouterr().err
    assert setup_mod._check_durable_install_root(stable, args)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(stable))
    assert setup_mod._check_durable_install_root(stable, args)


def test_deps_only_does_not_install_an_invocation_local_engine(setup_mod, monkeypatch, tmp_path, capsys):
    calls = _stub_deps_only(setup_mod, monkeypatch, tmp_path, sys.executable)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(tmp_path))
    monkeypatch.setattr(
        setup_mod._engine_root_module(), "published_engine_mirror_path", lambda: tmp_path / "registered"
    )

    assert setup_mod.main(["--deps-only", "--i-am-agent"]) == 1
    assert calls == []
    assert "shared editable package" in capsys.readouterr().err


def test_device_check_reports_a_timeout_as_timeout_and_a_failed_exit_as_fail(monkeypatch, capsys):
    import subprocess

    setup_mod = _load_setup_module()
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(setup_mod, "_device_child_env", lambda *a, **k: {})

    def expired(*a, **k):
        raise subprocess.TimeoutExpired(cmd="x", timeout=k["timeout"])

    monkeypatch.setattr(setup_mod.subprocess, "run", expired)
    assert setup_mod.check_device_enrolment(Path("/nonexistent"), "py") == 1
    err = capsys.readouterr().err
    assert "TIMEOUT [unimatrix-device]" in err and f"{setup_mod.DEVICE_CHECK_TIMEOUT_S}s" in err
    assert "FAIL [unimatrix-device]" not in err and "PASS" not in err

    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=7))
    assert setup_mod.check_device_enrolment(Path("/nonexistent"), "py") == 1
    err = capsys.readouterr().err
    assert "FAIL [unimatrix-device]" in err and "TIMEOUT" not in err


def test_device_enrol_reports_a_timeout_as_timeout_and_a_failed_exit_as_fail(monkeypatch, capsys):
    import subprocess

    setup_mod = _load_setup_module()
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(setup_mod, "_device_child_env", lambda *a, **k: {})

    def expired(*a, **k):
        raise subprocess.TimeoutExpired(cmd="x", timeout=k["timeout"])

    monkeypatch.setattr(setup_mod.subprocess, "run", expired)
    assert setup_mod.enroll_device_in_unimatrix(Path("/nonexistent"), "py") is False
    err = capsys.readouterr().err
    assert "TIMEOUT [unimatrix-device]" in err and f"{setup_mod.DEVICE_ENROLL_TIMEOUT_S}s" in err
    assert "FAIL [unimatrix-device]" not in err

    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=7))
    assert setup_mod.enroll_device_in_unimatrix(Path("/nonexistent"), "py") is False
    err = capsys.readouterr().err
    assert "FAIL [unimatrix-device]" in err and "TIMEOUT" not in err


@pytest.mark.parametrize(
    ("stdout", "returncode", "too_old"),
    [
        ("pip 21.2.4 from /Library/x/site-packages/pip (python 3.9)", 0, "21.2"),
        ("pip 21.3.1 from /x/pip (python 3.9)", 0, None),
        ("pip 24.0 from /x/pip (python 3.12)", 0, None),
        ("garbled", 0, None),
        ("pip 20.0 from /x/pip (python 3.8)", 1, None),
    ],
)
def test_pip_too_old_for_editable_reads_the_pep660_floor(setup_mod, monkeypatch, stdout, returncode, too_old):
    monkeypatch.setattr(
        setup_mod.subprocess, "run", lambda argv, **k: setup_mod.subprocess.CompletedProcess(argv, returncode, stdout=stdout)
    )
    assert setup_mod._pip_too_old_for_editable("/usr/bin/python3") == too_old


def test_provision_deps_old_pip_second_interpreter_gets_deps_only_not_a_failed_editable(
    setup_mod, monkeypatch, tmp_path, capsys
):
    """Xcode's /usr/bin/python3 (pip 21.2.4) refuses `-e` on a pyproject-only tree; the installer's own
    interpreter serves the engine, so the old-pip candidate is provisioned with deps and an advisory."""
    root = tmp_path / "root"
    root.mkdir()
    _fixture_pyproject(root)
    _stub_settings_home(setup_mod, monkeypatch, tmp_path)
    xcode = "/usr/bin/python3"
    _stub_candidates(
        setup_mod, monkeypatch, sys.executable,
        setup_mod.InterpreterCandidate(label="bare python3", path=xcode, consumers=("hooks",)),
    )
    monkeypatch.setattr(setup_mod, "_is_externally_managed", lambda interpreter: False)
    monkeypatch.setattr(setup_mod, "_pip_too_old_for_editable", lambda python: "21.2.4" if python == xcode else None)
    monkeypatch.setattr(setup_mod, "_engine_installed", lambda interpreter, names, engine_root: interpreter != xcode)
    state = {"deps": False}
    monkeypatch.setattr(setup_mod, "deps_importable", lambda interpreter, names: state["deps"])
    calls = []

    def _fake_run_pip(argv):
        calls.append(argv)
        if argv[0] == xcode and "-e" in argv:
            return setup_mod.subprocess.CompletedProcess(
                argv, 1, stdout="editable mode currently requires a setuptools-based build"
            )
        state["deps"] = True
        return setup_mod.subprocess.CompletedProcess(argv, 0, stdout="Successfully installed")

    monkeypatch.setattr(setup_mod, "_run_pip", _fake_run_pip)
    conversions = _stub_editable_finder_conversion(setup_mod, monkeypatch)

    engine_py, _ = setup_mod.provision_deps(root, sys.executable)

    assert engine_py == sys.executable
    assert [c[0] for c in calls] == [xcode] and "-e" not in calls[0]
    assert conversions == [(sys.executable, root)]
    assert "[ADVISORY]" in capsys.readouterr().out
