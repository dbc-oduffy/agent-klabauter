"""scripts/test_cloud_setup.py — the prime exit criterion's falsifier.

Covers the three dispositions that break scripts/cloud_setup.py (docs/plans/
2026-09-06-a-deterministic-cloud-install-for-the-engine.md § C4): a closed stdin,
every network step failing, and a scratch HOME that disagrees with the work
directory. Also pins the argv `cloud_setup.py` builds for `scripts/setup.py` and the
durable JSON install report.

Hermeticity, since this file lands in the repo's fast tier the moment it exists and
~50 concurrent sessions share this box: no real network call in any arm, no
un-stubbed subprocess, every filesystem write under `tmp_path`. `main()` is invoked
in-process (never as a real subprocess) so that `subprocess.run` itself can be
monkeypatched to a no-op stub rather than actually shelling out to `git`/`python3`.

`test_stubbed_run_produces_no_prompt_shaped_output` pins that a clean `main()` run
under fully-stubbed network steps writes no prompt-shaped text. It does not exercise
stdin -- this module never calls `input()` itself, and nothing on the stubbed path
reads `sys.stdin` -- so it no longer simulates a closed stdin (Finding 3,
`code-reviewer` 2026-09-06: the prior `_ClosedStdin` patch was provably vacuous,
since deleting it changed no assertion's outcome). The real closed-stdin contract on
the one subprocess this module hands a live stdin to is pinned directly instead, by
`test_run_agent_klabauter_setup_argv_names_coordinator_root`'s assertion that
`stdin=subprocess.DEVNULL` is present in the real `subprocess.run` kwargs.

Run: python3 -m pytest scripts/test_cloud_setup.py -q
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="cloud_setup runs only in Linux containers: fcntl locks and /d paths",
)

_CLOUD_SETUP_PY_PATH = Path(__file__).resolve().parent / "cloud_setup.py"


def _load_cloud_setup_module():
    spec = importlib.util.spec_from_file_location(
        "_scripts_cloud_setup_under_test", _CLOUD_SETUP_PY_PATH
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def cloud_mod():
    # Fresh module per test (not module-scoped): tests monkeypatch module-level
    # globals (CLONES, INSTALL_REPORT_PATH) and must not leak state across arms.
    return _load_cloud_setup_module()


@pytest.fixture(autouse=True)
def _isolate_host_paths(cloud_mod, tmp_path, monkeypatch):
    """Keep the engine CLI shims and the `/root/engine-current` link under
    `tmp_path`. Unisolated, any arm that runs `main()` rewrites the operator's
    live shims and re-points the live engine link at a pytest temp dir, which
    breaks every engine CLI on the box."""
    monkeypatch.setattr(cloud_mod, "SHIM_DIR", tmp_path / "host-shims")
    monkeypatch.setattr(cloud_mod, "ENGINE_CURRENT_LINK", tmp_path / "host-engine-current")
    monkeypatch.setattr(cloud_mod, "DEFAULT_SETTINGS_HOME_LINK", tmp_path / "host-default-settings-home")
    monkeypatch.setattr(cloud_mod, "RETRIEVAL_ENV_LOCK", tmp_path / "interpreter.lock")


@pytest.fixture(autouse=True)
def _isolate_box_mounts(cloud_mod, tmp_path, monkeypatch):
    """Keep every arm off the checkouts mounted on the box that runs it.

    Measured 2026-12-24 on a cloud container: three arms that run `main()` found the
    mounted retrieval host and UE addon, and each started the real addon installer
    detached against the live addon data, headed for a restart of the box's shared
    daemon. `scripts/conftest.py` refuses those spawns; this keeps the arms from
    asking for them."""
    empty = tmp_path / "no-mounts"
    monkeypatch.setattr(cloud_mod, "SESSION_SOURCE_ROOTS", (empty,))
    monkeypatch.setattr(cloud_mod, "retrieval_search_roots", lambda: [empty])
    monkeypatch.delenv(cloud_mod.RETRIEVAL_ROOT_ENV, raising=False)


@pytest.fixture(autouse=True)
def _start_nothing_on_the_box(cloud_mod, monkeypatch):
    """`main()` starts the box's hook forwarder detached, installs packages into its interpreters
    and pings its engine; an arm asserts none of the three."""
    monkeypatch.setattr(cloud_mod, "start_hook_forwarder", lambda report: None)
    monkeypatch.setattr(cloud_mod, "install_test_deps", lambda report: None)
    monkeypatch.setattr(cloud_mod, "_timed_ping", lambda launcher: (0.0, True))


@pytest.fixture(autouse=True)
def _restore_process_env():
    """Undo `cloud_setup.set_engine_env`'s writes to the REAL process environment.

    The `cloud_mod` fixture isolates module globals but not `os.environ`, and
    `set_engine_env` deliberately mutates the live environment — that is its whole
    job (fact 2: the env-var block is unreadable from the setup script, so the
    script exports the values itself). Under pytest that write outlives the test.

    Measured 2026-09-06: without this,
    `test_setup.py::test_resolve_agent_klabauter_root_repo_root_default` fails roughly one
    run in three, resolving the engine root to THIS file's tmp_path — because
    `resolve_agent_klabauter_root` reads `COORDINATOR_ENGINE_ROOT` and a cloud arm had left
    one behind. It only fails when random ordering happens to run that test after
    this module, which is what made it look like a flake in a file this module does
    not touch. A cross-file leak from an autouse-free fixture, not flakiness.
    """
    import os

    snapshot = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(snapshot)


@pytest.fixture(autouse=True)
def _isolate_claude_home(tmp_path, monkeypatch):
    """Keep every `_claude_home()` write under `tmp_path`, for every arm.

    This module's hermeticity contract is "every filesystem write under
    `tmp_path`", and `main()` reaches two functions that write into the resolved
    `.claude` directory — `install_global_doctrine` and `write_session_verdict`.
    Autouse rather than per-test on purpose: the arm that leaked was the one
    asserting a non-Linux refusal, which — before it simulated the host rather
    than reading it — ran the FULL pipeline on a Linux host instead of refusing,
    so the arms that most need isolation are exactly the ones whose author did
    not expect to need it.

    Measured: without this, a run on a Linux box writes a real
    `cloud-preboot-verdict.md` into the operator's own `~/.claude/rules/`, where
    the harness then loads a pytest tmp_path's verdict into every later session
    as standing instruction.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
    # Belt and braces: `_claude_home()` falls back to `Path.home()` (USERPROFILE on
    # Windows, HOME on POSIX) when CLAUDE_HOME is unset, so point those at tmp too.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "isolated-settings-home"))


#: The operator's real `.claude` settings, resolved at import -- before any fixture
#: redirects the home -- so the tripwire below watches the file sessions actually load.
_REAL_CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"


def _real_settings_fingerprint():
    try:
        return _REAL_CLAUDE_SETTINGS.read_bytes()
    except OSError:
        return None


@pytest.fixture(autouse=True)
def _real_claude_home_tripwire():
    """Fail the arm that changes the operator's real `~/.claude/settings.json`.

    Measured 2026-09-23 on machine-a: that file carried a marketplace source under a
    pytest tmp dir (`...\\test_every_network_step_failin0\\coordinator-claude`)
    plus `enabledPlugins["coordinator@coordinator-claude"]` -- a plugin
    registration the PM forbids on a working box, written by this module's arms."""
    before = _real_settings_fingerprint()
    yield
    assert _real_settings_fingerprint() == before, (
        f"this test wrote the operator's real {_REAL_CLAUDE_SETTINGS}"
    )


def _make_scratch_clones(cloud_mod, tmp_path: Path) -> dict:
    # Derived from the real
    # CLONES dict rather than hand-copied, so a URL change in cloud_setup.py
    # cannot silently drift out of sync with what these tests exercise.
    return {
        name: {**spec, "dest": str(tmp_path / name)}
        for name, spec in cloud_mod.CLONES.items()
    }


def _patch_linux_root(monkeypatch, cloud_mod):
    monkeypatch.setattr(cloud_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cloud_mod.os, "geteuid", lambda: 0, raising=False)


def _patch_network_steps_ok(monkeypatch, cloud_mod):
    """Stub every network/subprocess-touching step to a hermetic no-op success."""
    monkeypatch.setattr(cloud_mod, "clone_repo", lambda name: None)

    def _fake_run_agent_klabauter_setup(report):
        report.container_optin_requested = True
        report.setup_exit_code = 0

    monkeypatch.setattr(cloud_mod, "run_agent_klabauter_setup", _fake_run_agent_klabauter_setup)
    monkeypatch.setattr(cloud_mod, "apply_settings_manifest_env", lambda report: None)
    monkeypatch.setattr(cloud_mod, "check_retrieval_prerequisites", lambda report: None)


def _patch_network_steps_all_raise(monkeypatch, cloud_mod):
    def _raise_clone(name):
        raise RuntimeError(f"stubbed network failure: clone {name}")

    def _raise_setup(report):
        raise RuntimeError("stubbed network failure: run scripts/setup.py")

    monkeypatch.setattr(cloud_mod, "clone_repo", _raise_clone)
    monkeypatch.setattr(cloud_mod, "run_agent_klabauter_setup", _raise_setup)
    monkeypatch.setattr(cloud_mod, "check_retrieval_prerequisites", _raise_setup)


# ---------------------------------------------------------------------------
# Arm: closed stdin (0<&-) -- the load-bearing arm
# ---------------------------------------------------------------------------


def test_stubbed_run_produces_no_prompt_shaped_output(monkeypatch, tmp_path, capsys, cloud_mod):
    _patch_linux_root(monkeypatch, cloud_mod)
    _patch_network_steps_ok(monkeypatch, cloud_mod)
    monkeypatch.setattr(cloud_mod, "CLONES", _make_scratch_clones(cloud_mod, tmp_path))
    monkeypatch.setattr(cloud_mod, "INSTALL_REPORT_PATH", tmp_path / "cloud-setup-report.json")

    rc = cloud_mod.main()

    assert rc == 0
    out = capsys.readouterr().out
    assert "?" not in out  # no prompt text was written to stdout
    assert "input(" not in out


# ---------------------------------------------------------------------------
# Arm: every network step stubbed to raise -- must still exit 0 and name each
# failed step in both the printed summary and the durable JSON report.
# ---------------------------------------------------------------------------


def test_every_network_step_failing_is_named_not_silent(monkeypatch, tmp_path, capsys, cloud_mod):
    _patch_linux_root(monkeypatch, cloud_mod)
    _patch_network_steps_all_raise(monkeypatch, cloud_mod)
    monkeypatch.setattr(cloud_mod, "CLONES", _make_scratch_clones(cloud_mod, tmp_path))
    report_path = tmp_path / "cloud-setup-report.json"
    monkeypatch.setattr(cloud_mod, "INSTALL_REPORT_PATH", report_path)

    rc = cloud_mod.main()

    assert rc == 0
    out = capsys.readouterr().out
    for step_name in (
        "clone coordinator-claude",
        "clone klabauter",
        "run scripts/setup.py",
    ):
        assert step_name in out
        assert "FAILED" in out

    assert report_path.exists()
    report = json.loads(report_path.read_text())
    steps_by_name = {s["name"]: s for s in report["steps"]}
    for step_name in (
        "clone coordinator-claude",
        "clone klabauter",
        "run scripts/setup.py",
    ):
        assert step_name in steps_by_name, f"{step_name} missing from report"
        assert steps_by_name[step_name]["ok"] is False
        assert steps_by_name[step_name]["detail"]  # non-empty diagnostic


# No scratch-HOME arm for `set_engine_env`: it reads only `CLONES`. Every OTHER
# `main()` step that writes the `.claude` directory resolves it through
# `_claude_home()`, which DOES fall back to the real home -- the autouse
# `_isolate_claude_home` and `_real_claude_home_tripwire` fixtures cover that.


# ---------------------------------------------------------------------------
# Arm: the argv cloud_setup.py builds for scripts/setup.py names
# --coordinator-root pointing at the CLONES coordinator-claude destination.
# ---------------------------------------------------------------------------


def test_run_agent_klabauter_setup_argv_names_coordinator_root(monkeypatch, tmp_path, cloud_mod):
    scratch_clones = _make_scratch_clones(cloud_mod, tmp_path)
    monkeypatch.setattr(cloud_mod, "CLONES", scratch_clones)

    captured_argv = {}
    captured_kwargs = {}

    class _FakeCompletedProcess:
        returncode = 0
        stdout = "--i-assert-no-other-consumer"
        stderr = ""

    def _fake_run(argv, **kwargs):
        captured_argv["argv"] = argv
        captured_kwargs.update(kwargs)
        return _FakeCompletedProcess()

    monkeypatch.setattr(cloud_mod.subprocess, "run", _fake_run)

    report = cloud_mod.Report()
    cloud_mod.run_agent_klabauter_setup(report)

    argv = captured_argv["argv"]
    assert "--coordinator-root" in argv
    idx = argv.index("--coordinator-root")
    assert argv[idx + 1] == scratch_clones["coordinator-claude"]["dest"]
    # A cloud boot stays light: the test extra is flagged by setup.py, not installed.
    assert "--with-test-deps" not in argv
    assert "--with-fleet-env" not in argv
    assert report.container_optin_requested is True
    assert report.setup_exit_code == 0
    # stdin=subprocess.DEVNULL
    # had zero coverage: this test's own _fake_run previously discarded kwargs,
    # so deleting the argument would not have failed anything.
    assert captured_kwargs.get("stdin") is cloud_mod.subprocess.DEVNULL


def test_run_agent_klabauter_setup_records_nonzero_exit_code(monkeypatch, tmp_path, cloud_mod):
    """The audit case: a PEP-668 refusal (exit 96) must be recoverable from
    the report, not just the raised exception's message."""
    scratch_clones = _make_scratch_clones(cloud_mod, tmp_path)
    monkeypatch.setattr(cloud_mod, "CLONES", scratch_clones)
    monkeypatch.setattr(cloud_mod, "SETUP_OUTPUT_LOG", tmp_path / "setup-py-output.log")

    class _FakeCompletedProcess:
        returncode = 96
        stdout = ""
        stderr = "externally-managed-environment"

    monkeypatch.setattr(
        cloud_mod.subprocess, "run", lambda argv, **kwargs: _FakeCompletedProcess()
    )

    report = cloud_mod.Report()
    with pytest.raises(RuntimeError):
        cloud_mod.run_agent_klabauter_setup(report)

    assert report.container_optin_requested is True
    assert report.setup_exit_code == 96


# ---------------------------------------------------------------------------
# Non-Linux / non-root host precondition -- the arm that runs natively here.
# ---------------------------------------------------------------------------


def _patch_non_linux_host(monkeypatch, cloud_mod):
    """Simulate a non-Linux host for `host_precondition_met`.

    `cloud_setup.py` is loaded from file into a private module object, but its
    `platform` global is still the ONE shared `platform` module, so patching the
    attribute there is what the code under test reads. What does not work is
    patching `sys.platform` (nothing here reads it) or leaving the host
    unpatched: this arm used to do the latter and was therefore inert the moment
    it ran on a Linux container, silently exercising the whole pipeline instead
    of the refusal it names.
    """
    monkeypatch.setattr(cloud_mod.platform, "system", lambda: "Darwin")


def test_host_precondition_refuses_on_non_linux_and_records_nothing_executed(
    monkeypatch, tmp_path, cloud_mod
):
    _patch_non_linux_host(monkeypatch, cloud_mod)
    assert cloud_mod.host_precondition_met()[0] is False, (
        "the non-Linux simulation must reach the code under test, or this arm "
        "asserts nothing about the refusal path"
    )
    report_path = tmp_path / "cloud-setup-report.json"
    monkeypatch.setattr(cloud_mod, "INSTALL_REPORT_PATH", report_path)

    def _fail_if_called(*a, **kw):
        raise AssertionError("no step may run when the host precondition fails")

    monkeypatch.setattr(cloud_mod, "clone_repo", _fail_if_called)
    monkeypatch.setattr(cloud_mod, "run_agent_klabauter_setup", _fail_if_called)

    rc = cloud_mod.main()

    assert rc == 0
    assert report_path.exists()
    report = json.loads(report_path.read_text())
    assert len(report["steps"]) == 1
    assert report["steps"][0]["name"] == "host precondition"
    assert report["steps"][0]["ok"] is False


def test_host_precondition_refusal_still_writes_the_session_verdict_surface(
    monkeypatch, tmp_path, cloud_mod
):
    """F1 (code-reviewer 2026-09-17) -- the refusal branch used to call only
    `_write_report_best_effort`, never `_record_session_surfaces_best_effort`,
    so the single most severe pre-boot outcome left no `cloud-preboot-verdict.md`
    for a session that has no other way to learn nothing ran. A separate test
    from the non-Linux arm above, which simulates the host and exercises the
    real `host_precondition_met`: here the predicate itself is stubbed, so the
    verdict surface is pinned independently of how the refusal was reached.
    """
    monkeypatch.setattr(
        cloud_mod, "host_precondition_met", lambda: (False, "host precondition failed: stubbed")
    )
    report_path = tmp_path / "cloud-setup-report.json"
    monkeypatch.setattr(cloud_mod, "INSTALL_REPORT_PATH", report_path)

    settings_home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))

    rc = cloud_mod.main()

    assert rc == 0
    claude_home = Path(cloud_mod.os.environ["CLAUDE_HOME"]) / ".claude"
    verdict_path = settings_home / cloud_mod.SESSION_VERDICT_RULE
    assert verdict_path.exists(), "the refusal is the case that most needs the session surface"
    assert not (claude_home / "rules" / cloud_mod.SESSION_VERDICT_RULE).exists()
    body = verdict_path.read_text()
    assert "host precondition" in body


# ---------------------------------------------------------------------------
# Arm: a non-ASCII byte in a step's recorded detail must not raise past
# `_print_summary`, which `run_step`'s exception net does not wrap (Finding 1,
# `code-reviewer` 2026-09-06).
# ---------------------------------------------------------------------------


class _AsciiOnlyStdout:
    """A stand-in for a stdout stream on a minimal-locale host (LANG=C, no
    UTF-8): `.encoding` reports `ascii`, and writing a non-ASCII character
    raises `UnicodeEncodeError`, matching what a real `print()` would do
    there."""

    encoding = "ascii"

    def __init__(self):
        self.written: list[str] = []

    def write(self, s: str) -> int:
        s.encode("ascii")  # raises UnicodeEncodeError on any non-ASCII byte
        self.written.append(s)
        return len(s)

    def flush(self) -> None:
        pass


def test_non_ascii_step_detail_under_ascii_stdout_still_exits_zero(
    monkeypatch, tmp_path, cloud_mod
):
    _patch_linux_root(monkeypatch, cloud_mod)
    _patch_network_steps_ok(monkeypatch, cloud_mod)
    monkeypatch.setattr(cloud_mod, "CLONES", _make_scratch_clones(cloud_mod, tmp_path))
    monkeypatch.setattr(cloud_mod, "INSTALL_REPORT_PATH", tmp_path / "cloud-setup-report.json")

    def _raise_with_non_ascii_detail(report):
        raise RuntimeError("clone failed: dépôt introuvable")

    monkeypatch.setattr(cloud_mod, "run_agent_klabauter_setup", _raise_with_non_ascii_detail)

    fake_stdout = _AsciiOnlyStdout()
    monkeypatch.setattr(sys, "stdout", fake_stdout)

    rc = cloud_mod.main()

    assert rc == 0
    joined = "".join(fake_stdout.written)
    assert "run scripts/setup.py" in joined
    assert "FAILED" in joined


# ---------------------------------------------------------------------------
# publish.mirrors.* seeding — the key cloud never had
# ---------------------------------------------------------------------------


class _Ok:
    returncode = 0
    stdout = ""
    stderr = ""


def _publish_mirror_env(cloud_mod, monkeypatch, tmp_path, *, engine, mirror):
    """Pin the two things this step reads: where the engine clone is, and which
    roots a mirror checkout is searched under."""
    monkeypatch.setitem(cloud_mod.CLONES, "agent-klabauter", {"url": "u", "dest": str(engine)})
    monkeypatch.setattr(cloud_mod, "retrieval_search_roots", lambda: [tmp_path])
    monkeypatch.setattr(cloud_mod, "_machine_local_argv", lambda: ["machine-local"])
    calls: list = []

    def _run(argv, **kwargs):
        calls.append(argv)
        return _Ok()

    monkeypatch.setattr(cloud_mod.subprocess, "run", _run)
    return calls


def test_a_separate_mirror_checkout_is_registered(cloud_mod, monkeypatch, tmp_path):
    engine = tmp_path / "engine-clone"
    (engine / ".git").mkdir(parents=True)
    mirror = tmp_path / "agent-klabauter"
    (mirror / ".git").mkdir(parents=True)
    calls = _publish_mirror_env(cloud_mod, monkeypatch, tmp_path, engine=engine, mirror=mirror)

    report = cloud_mod.Report()
    cloud_mod.register_publish_mirror_keys(report)

    assert report.machine_local_keys["publish.mirrors.agent_klabauter.path"] == str(mirror)
    assert calls == [
        ["machine-local", "set", "publish.mirrors.agent_klabauter.path", str(mirror)]
    ]


def test_the_engine_clone_is_never_written_into_the_publish_key(
    cloud_mod, monkeypatch, tmp_path
):
    """The live trap, refused at the seeding layer: `repos.agent_klabauter` is
    the DEPLOYED ENGINE -- a real clone on `main` with a live push remote -- and
    a publish target resolving there pushes onto the published mirror's default
    branch with nothing warning. The two keys are different keys for exactly
    this reason, so the engine clone is rejected rather than registered even
    though it is a valid checkout of the right repository.
    """
    engine = tmp_path / "agent-klabauter"
    (engine / ".git").mkdir(parents=True)
    calls = _publish_mirror_env(cloud_mod, monkeypatch, tmp_path, engine=engine, mirror=None)

    report = cloud_mod.Report()
    cloud_mod.register_publish_mirror_keys(report)

    assert calls == []
    verdict = report.machine_local_keys["publish.mirrors.agent_klabauter.path"]
    assert verdict.startswith("skipped:")
    assert str(engine) in verdict


def test_a_container_with_no_mirror_checkout_records_why_and_does_not_fail(
    cloud_mod, monkeypatch, tmp_path
):
    """Non-fatal by construction: nothing else in the boot depends on this key,
    and failing the run over an absent publish mirror would break every
    container that has no reason to publish."""
    engine = tmp_path / "engine-clone"
    (engine / ".git").mkdir(parents=True)
    _publish_mirror_env(cloud_mod, monkeypatch, tmp_path, engine=engine, mirror=None)

    report = cloud_mod.Report()
    cloud_mod.register_publish_mirror_keys(report)

    assert "skipped" in report.machine_local_keys["publish.mirrors.agent_klabauter.path"]


# --- IBMFR item 29 re-confirm regressions: node22 PATH pin, LSP-plugin record
# path, uv cache reclaim. All three symbols already existed at HEAD when this
# row ran; these pin them against silent regression rather than building new
# behaviour. ---


def test_image_toolchain_dirs_lead_the_search_path(cloud_mod, monkeypatch):
    """The node22 PATH pin: `_IMAGE_TOOLCHAIN_DIRS` must win over both the
    image default and this process' own inherited PATH, since a login-shell-only
    `/etc/profile.d` toolchain is otherwise invisible to `shutil.which` here."""
    monkeypatch.setenv("PATH", "/usr/bin:/usr/local/bin")
    result = cloud_mod._image_search_path(["/opt/other/bin"])
    entries = result.split(":")
    assert entries[0] == "/opt/node22/bin"
    assert entries.index("/opt/node22/bin") < entries.index("/opt/other/bin")
    assert entries.index("/opt/other/bin") < entries.index("/usr/bin")


def test_image_toolchain_dirs_not_duplicated_if_already_present(cloud_mod, monkeypatch):
    """A candidate already present earlier in the composed order is not
    repeated -- `_IMAGE_TOOLCHAIN_DIRS` entries are literal, so a caller-supplied
    default carrying the same path must not double it."""
    monkeypatch.setenv("PATH", "")
    result = cloud_mod._image_search_path(["/opt/node22/bin", "/opt/other/bin"])
    assert result.split(":").count("/opt/node22/bin") == 1


def test_plugin_record_rel_names_installed_plugins_json(cloud_mod):
    """The LSP-plugin record path: `PLUGIN_RECORD_REL` must resolve under
    `plugins/installed_plugins.json` relative to the Claude home, the file the
    platform actually writes an installed-plugin record into. A drifted value
    here makes every read of it a silent, permanent miss."""
    assert cloud_mod._hook_plane_module().PLUGIN_RECORD_REL == (
        "plugins",
        "installed_plugins.json",
    )


def test_reclaim_uv_cache_skips_when_retrieval_install_did_not_run(cloud_mod):
    """Keyed on the install having run, not on cache presence: a cache this run
    did not fill is an operator's, and is not this step's to clear."""
    report = cloud_mod.Report()
    assert report.rag_install is None
    cloud_mod.reclaim_uv_cache(report)
    assert report.uv_cache_reclaim["skipped"] == "retrieval install did not run"


def test_reclaim_uv_cache_clears_via_uv_cache_clean(cloud_mod, monkeypatch, tmp_path):
    """Reclaims through `uv cache clean`, not an rmtree -- uv owns its cache's
    layout and holds a lock on it. The retrieval install's uv resolve otherwise
    leaves several GB behind on a volume the lazy engine-corpus extraction
    later needs (example-retrieval-repo-ue-addon#48 B3)."""
    cache_dir = tmp_path / "uv-cache"
    cache_dir.mkdir()
    (cache_dir / "leftover.bin").write_bytes(b"x" * 1024)
    monkeypatch.setenv("UV_CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(cloud_mod.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)

    calls = []

    class _Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    def _run(argv, **kwargs):
        calls.append(argv)
        # Simulate uv actually clearing the cache directory's contents.
        for entry in cache_dir.iterdir():
            entry.unlink()
        return _Ok()

    monkeypatch.setattr(cloud_mod.subprocess, "run", _run)

    report = cloud_mod.Report()
    report.rag_install = {"exit_code": 0}
    cloud_mod.reclaim_uv_cache(report)

    assert calls == [["/usr/bin/uv", "cache", "clean"]]
    verdict = report.uv_cache_reclaim
    assert verdict["bytes_before"] > 0
    assert verdict["bytes_after"] == 0
    assert "error" not in verdict


def test_reclaim_uv_cache_leaves_the_cache_to_a_live_installer(cloud_mod, monkeypatch, tmp_path):
    cache = tmp_path / "uv-cache"
    cache.mkdir()
    monkeypatch.setattr(cloud_mod, "_uv_cache_dir", lambda: cache)
    monkeypatch.setattr(cloud_mod.shutil, "which", lambda _name: "uv")
    monkeypatch.setattr(cloud_mod.subprocess, "run", lambda *a, **k: pytest.fail("cleaned under a live installer"))
    report = cloud_mod.Report()
    report.rag_install = {"exit_code": 0}

    with cloud_mod.interpreter_install_lock() as held:
        assert held
        cloud_mod.reclaim_uv_cache(report)

    assert "installing into the retrieval interpreter" in report.uv_cache_reclaim["skipped"]


def test_the_uv_cache_is_reclaimed_before_any_worker_starts(cloud_mod):
    source = Path(cloud_mod.__file__).read_text(encoding="utf-8")
    reclaim = source.index('run_step("reclaim uv cache"')
    assert reclaim < source.index('"start work-target indexing",\n')
    assert reclaim < source.index('run_step("start UE retrieval install"')


def test_reclaim_uv_cache_skips_when_uv_not_on_path(cloud_mod, monkeypatch, tmp_path):
    """No `uv` on PATH is a recorded miss, never a raise -- the pipeline's
    exit-zero contract holds even when the cache cannot be reclaimed."""
    cache_dir = tmp_path / "uv-cache"
    cache_dir.mkdir()
    monkeypatch.setenv("UV_CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(cloud_mod.shutil, "which", lambda name: None)

    report = cloud_mod.Report()
    report.rag_install = {"exit_code": 0}
    cloud_mod.reclaim_uv_cache(report)

    assert report.uv_cache_reclaim["skipped"] == "uv not on PATH"


@pytest.mark.parametrize("argv, code", [(["--help"], 0), (["-h"], 0), (["--bogus"], 2)])
def test_any_argument_short_circuits_before_provisioning(monkeypatch, capsys, cloud_mod, argv, code):
    def _boom():
        raise AssertionError("provisioning started on an argument-carrying invocation")

    monkeypatch.setattr(cloud_mod, "host_precondition_met", _boom)
    assert cloud_mod.main(argv) == code
    assert capsys.readouterr().out.strip()


# ---------------------------------------------------------------------------
# Arm: the coordinator plugin is registered under its manifest's names
# ---------------------------------------------------------------------------


def _coordinator_clone(cloud_mod, monkeypatch, tmp_path, *, marketplace="agent-coordinator"):
    """A clone whose directory name (`coordinator-claude`) differs from the
    marketplace name its manifest declares."""
    clones = _make_scratch_clones(cloud_mod, tmp_path)
    monkeypatch.setattr(cloud_mod, "CLONES", clones)
    home = tmp_path / "claude-home" / ".claude"
    monkeypatch.setattr(cloud_mod, "_claude_home", lambda: home)
    root = Path(clones["coordinator-claude"]["dest"])
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": marketplace, "plugins": [{"name": "coordinator", "source": "./"}]}),
        encoding="utf-8",
    )
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "coordinator"}), encoding="utf-8"
    )
    return root, home


def test_plugin_settings_use_the_manifest_marketplace_name(monkeypatch, tmp_path, cloud_mod):
    root, home = _coordinator_clone(cloud_mod, monkeypatch, tmp_path)

    cloud_mod.register_plugin_settings()
    cloud_mod.register_live_plugin_record()

    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert settings["enabledPlugins"] == {"coordinator@agent-coordinator": True}
    assert settings["extraKnownMarketplaces"] == {
        "agent-coordinator": {"source": {"source": "directory", "path": str(root)}}
    }
    installed = json.loads((home / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))
    assert sorted(settings["enabledPlugins"]) == sorted(installed["plugins"])

    report = cloud_mod.Report()
    cloud_mod.verify_plugin_settings(report)
    cloud_mod.verify_plugin_install_path(report)
    assert report.plugin_settings["plugin_keys"] == ["coordinator@agent-coordinator"]
    assert report.plugin_settings["plugin_enabled"] is True
    assert report.plugin_settings["marketplace_registered"] is True
    assert report.plugin_install_path["resolves"] is True


def test_a_registration_under_the_clone_directory_name_is_replaced(monkeypatch, tmp_path, cloud_mod):
    root, home = _coordinator_clone(cloud_mod, monkeypatch, tmp_path)
    home.mkdir(parents=True)
    (home / "settings.json").write_text(
        json.dumps(
            {
                "extraKnownMarketplaces": {
                    "coordinator-claude": {"source": {"source": "directory", "path": str(root)}},
                    "elsewhere": {"source": {"source": "directory", "path": str(tmp_path / "other")}},
                },
                "enabledPlugins": {"coordinator@coordinator-claude": True, "tool@elsewhere": True},
            }
        ),
        encoding="utf-8",
    )

    cloud_mod.register_plugin_settings()

    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert settings["enabledPlugins"] == {
        "tool@elsewhere": True,
        "coordinator@agent-coordinator": True,
    }
    assert sorted(settings["extraKnownMarketplaces"]) == ["agent-coordinator", "elsewhere"]


def test_an_enabled_key_that_names_no_installed_plugin_fails_verification(
    monkeypatch, tmp_path, cloud_mod
):
    root, home = _coordinator_clone(cloud_mod, monkeypatch, tmp_path)
    cloud_mod.register_live_plugin_record()
    (home / "settings.json").write_text(
        json.dumps(
            {
                "extraKnownMarketplaces": {
                    "coordinator-claude": {"source": {"source": "directory", "path": str(root)}}
                },
                "enabledPlugins": {"coordinator@coordinator-claude": True},
            }
        ),
        encoding="utf-8",
    )

    report = cloud_mod.Report()
    with pytest.raises(RuntimeError, match="not registered under the names"):
        cloud_mod.verify_plugin_settings(report)
    cloud_mod.verify_plugin_install_path(report)

    assert report.plugin_settings["plugin_enabled"] is False
    assert report.plugin_settings["marketplace_registered"] is False
    assert report.plugin_install_path["resolves"] is False
    assert report.plugin_install_path["unresolvable"] == ["coordinator@coordinator-claude"]
    assert "coordinator@coordinator-claude" in cloud_mod._verdict_body(report)


def test_no_coordinator_plugin_key_is_spelled_as_a_literal():
    source = (Path(__file__).resolve().parent / "cloud_setup.py").read_text(encoding="utf-8")
    assert "coordinator@" not in source
    assert '["coordinator-claude"] = {' not in source


# ---------------------------------------------------------------------------
# Arm: the scratch and build roots are registered
# ---------------------------------------------------------------------------


def _scratch_registry(cloud_mod, monkeypatch, tmp_path, *, existing=None, mounted=None):
    """A fake machine-local registry and a temp dir under `tmp_path`."""
    store = dict(existing or {})
    calls: list = []

    class _Result:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    def _run(argv, **kwargs):
        calls.append(list(argv))
        verb, key = argv[1], argv[2]
        if verb == "get":
            return _Result(0, store[key] + "\n") if key in store else _Result(1, "", "not found")
        store[key] = argv[3]
        return _Result()

    temp = tmp_path / "container-temp"
    temp.mkdir()
    monkeypatch.setattr(cloud_mod.tempfile, "gettempdir", lambda: str(temp))
    monkeypatch.setattr(cloud_mod, "_machine_local_argv", lambda: ["machine-local"])
    monkeypatch.setattr(cloud_mod.subprocess, "run", _run)
    monkeypatch.setattr(cloud_mod, "mounted_sibling_checkouts", lambda: dict(mounted or {}))
    parent = cloud_mod._engine_module(cloud_mod._TEMP_LAYOUT_MODULE_REL)._disk_backed_parent(temp)
    return store, calls, parent


def test_scratch_and_build_roots_are_registered_under_the_temp_parent(
    cloud_mod, monkeypatch, tmp_path
):
    store, _calls, parent = _scratch_registry(cloud_mod, monkeypatch, tmp_path)

    report = cloud_mod.Report()
    cloud_mod.register_scratch_roots(report)

    assert sorted(store) == ["paths.build_root", "paths.scratch_root"]
    for key, value in store.items():
        assert Path(value).parent == parent
        assert Path(value).is_dir()
        assert report.machine_local_keys[key] == value
    assert store["paths.scratch_root"] != store["paths.build_root"]


def test_the_ue_addon_build_scratch_root_follows_a_mounted_addon(cloud_mod, monkeypatch, tmp_path):
    addon_key = cloud_mod.MACHINE_LOCAL_REPO_KEYS[cloud_mod.RETRIEVAL_UE_ADDON_SLUG]
    store, _calls, _parent = _scratch_registry(
        cloud_mod, monkeypatch, tmp_path, mounted={addon_key: tmp_path / "addon"}
    )

    cloud_mod.register_scratch_roots(cloud_mod.Report())

    addon_root = Path(store[cloud_mod.UE_ADDON_BUILD_SCRATCH_KEY])
    assert addon_root.parent == Path(store["paths.build_root"])
    assert addon_root.is_dir()


def test_a_scratch_root_already_set_is_kept(cloud_mod, monkeypatch, tmp_path):
    operators = str(tmp_path / "operator-scratch")
    store, calls, _parent = _scratch_registry(
        cloud_mod, monkeypatch, tmp_path, existing={"paths.scratch_root": operators}
    )

    report = cloud_mod.Report()
    cloud_mod.register_scratch_roots(report)

    assert store["paths.scratch_root"] == operators
    assert report.machine_local_keys["paths.scratch_root"] == operators
    assert ["machine-local", "set", "paths.scratch_root"] not in [call[:3] for call in calls]
    assert "paths.build_root" in store


def test_a_registered_scratch_root_that_was_cleared_is_created_again(cloud_mod, monkeypatch, tmp_path):
    cleared = tmp_path / "cleared" / "scratch"
    _scratch_registry(cloud_mod, monkeypatch, tmp_path, existing={"paths.scratch_root": str(cleared)})

    cloud_mod.register_scratch_roots(cloud_mod.Report())

    assert cleared.is_dir()


def test_a_scratch_root_that_cannot_be_created_fails_the_step(cloud_mod, monkeypatch, tmp_path):
    blocked = tmp_path / "a-file"
    blocked.write_text("", encoding="utf-8")
    _scratch_registry(cloud_mod, monkeypatch, tmp_path, existing={"paths.scratch_root": str(blocked / "scratch")})
    report = cloud_mod.Report()

    with pytest.raises(RuntimeError, match="paths.scratch_root"):
        cloud_mod.register_scratch_roots(report)

    assert Path(report.machine_local_keys["paths.build_root"]).is_dir()


def test_a_refused_scratch_root_write_fails_the_step(cloud_mod, monkeypatch, tmp_path):
    _scratch_registry(cloud_mod, monkeypatch, tmp_path)

    class _Refused:
        returncode, stdout, stderr = 3, "", "registry is read-only"

    monkeypatch.setattr(cloud_mod.subprocess, "run", lambda argv, **kwargs: _Refused())

    report = cloud_mod.Report()
    with pytest.raises(RuntimeError, match="paths.scratch_root"):
        cloud_mod.register_scratch_roots(report)
    assert report.machine_local_keys["paths.build_root"].startswith("failed (exit 3)")


def test_scratch_roots_are_registered_by_the_pipeline(cloud_mod):
    source = Path(cloud_mod.__file__).read_text(encoding="utf-8")
    assert 'run_step("register scratch roots", lambda: register_scratch_roots(report), report)' in source


# ---------------------------------------------------------------------------
# Arm: only work targets that name a checkout reach the readiness worker
# ---------------------------------------------------------------------------


def test_only_work_targets_that_name_a_checkout_reach_the_worker(cloud_mod, monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent))
    import rag_work_target_index as worker

    alpha = tmp_path / "alpha"
    alpha.mkdir()
    monkeypatch.setattr(worker, "STATUS_PATH", tmp_path / "readiness.json")
    monkeypatch.setattr(worker, "LOG_PATH", tmp_path / "index.log")
    monkeypatch.setattr(worker, "_registry_root", lambda _key: None)
    monkeypatch.setattr(worker.cloud_setup, "mounted_sibling_checkouts", lambda: {})
    monkeypatch.setattr(cloud_mod, "retrieval_half_skipped", lambda _report: False)
    monkeypatch.setenv(cloud_mod.SESSION_FOCUS_ENV, "repos.alpha,--help,repos.ghost")
    spawned: list = []

    class _Spawned:
        pid = 7

    monkeypatch.setattr(
        cloud_mod.subprocess, "Popen", lambda argv, **kwargs: spawned.append(list(argv)) or _Spawned()
    )
    report = cloud_mod.Report()
    report.rag_install = {"exit_code": 0}
    report.rag_roots = {cloud_mod.RETRIEVAL_REPO_SLUG: str(tmp_path / "host")}
    report.machine_local_keys = {"repos.alpha": str(alpha), "repos.ghost": "failed (exit 1): no"}

    cloud_mod.start_work_target_indexing(report)

    assert [argv[-1] for argv in spawned] == ["repos.alpha"]
    assert report.rag_work_targets["targets"] == ["repos.alpha"]
    assert report.rag_work_targets["unresolved"] == ["--help", "repos.ghost"]
    assert list(json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))["targets"]) == ["repos.alpha"]


# ---------------------------------------------------------------------------
# Arm: what the retrieval installer needs from outside the box is checked first
# ---------------------------------------------------------------------------


def test_a_closed_host_and_absent_auth_are_named_with_what_is_lost(cloud_mod, monkeypatch):
    closed = "release-assets.githubusercontent.com"
    monkeypatch.setattr(cloud_mod, "_egress_refusal", lambda host: "tunnel refused: 403" if host == closed else None)
    monkeypatch.setattr(cloud_mod, "_github_auth", lambda: None)
    report = cloud_mod.Report()

    with pytest.raises(RuntimeError, match=closed):
        cloud_mod.check_retrieval_prerequisites(report)

    recorded = report.retrieval_prerequisites
    assert [gap["what"] for gap in recorded["gaps"]] == [closed, "GitHub auth"]
    assert closed not in recorded["reachable"]
    report.rag_project_root_ambiguity = {"a": "x", "b": "y"}
    body = cloud_mod._orientation_body(report)
    assert "## Retrieval prerequisites missing at pre-boot" in body
    assert f"- `{closed}` (tunnel refused: 403). Not served: {cloud_mod.RETRIEVAL_EGRESS_HOSTS[closed]}." in body
    assert f"Not served: {cloud_mod.RETRIEVAL_GITHUB_AUTH_LOSS}." in body


def test_a_single_repo_container_still_states_what_is_missing(cloud_mod):
    report = cloud_mod.Report()
    assert cloud_mod._orientation_body(report) is None

    report.retrieval_prerequisites = {"gaps": [{"what": "github.com", "reason": "closed", "not_served": "code search"}]}
    report.ue_retrieval = {"needed_because": ["the addon is on this box"]}

    body = cloud_mod._orientation_body(report)
    assert "- `github.com` (closed). Not served: code search." in body
    assert cloud_mod.UE_READINESS_HEADING in body
    assert "Several repos are mounted" not in body


def test_open_hosts_and_present_auth_leave_nothing_to_say(cloud_mod, monkeypatch):
    monkeypatch.setattr(cloud_mod, "_egress_refusal", lambda _host: None)
    monkeypatch.setattr(cloud_mod, "_github_auth", lambda: "gh")
    report = cloud_mod.Report()

    cloud_mod.check_retrieval_prerequisites(report)

    assert report.retrieval_prerequisites["reachable"] == list(cloud_mod.RETRIEVAL_EGRESS_HOSTS)
    assert report.retrieval_prerequisites["gaps"] == []
    assert cloud_mod._prerequisites_section(report) == ""


def test_a_coordinator_only_container_probes_nothing(cloud_mod, monkeypatch):
    monkeypatch.setattr(cloud_mod, "_egress_refusal", lambda _host: pytest.fail("probed a host"))
    report = cloud_mod.Report()
    report.rag_roots = {cloud_mod.RETRIEVAL_REPO_SLUG: None}

    cloud_mod.check_retrieval_prerequisites(report)

    assert "skipped" in report.retrieval_prerequisites


def test_any_answer_from_a_host_counts_as_reachable(cloud_mod, monkeypatch):
    import urllib.error
    import urllib.request

    def _answer(outcome):
        def _open(request, timeout):
            raise outcome

        monkeypatch.setattr(urllib.request, "urlopen", _open)
        return cloud_mod._egress_refusal("host.example")

    def _status(code):
        return urllib.error.HTTPError("https://host.example/", code, "x", None, None)

    assert _answer(_status(403)) is None
    assert "407" in _answer(_status(407))
    assert "403" in _answer(urllib.error.URLError(OSError("Tunnel connection failed: 403 Forbidden")))
    assert _answer(TimeoutError()) == "TimeoutError"


def test_github_auth_is_a_token_or_a_passing_gh(cloud_mod, monkeypatch):
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cloud_mod.shutil, "which", lambda _name: "gh")

    class _Status:
        returncode = 1

    monkeypatch.setattr(cloud_mod.subprocess, "run", lambda argv, **kwargs: _Status())
    assert cloud_mod._github_auth() is None
    _Status.returncode = 0
    assert cloud_mod._github_auth() == "gh"
    monkeypatch.setenv("GH_TOKEN", "x")
    assert cloud_mod._github_auth() == "GH_TOKEN"


def test_prerequisites_are_checked_before_the_retrieval_install(cloud_mod):
    source = Path(cloud_mod.__file__).read_text(encoding="utf-8")
    check = source.index('run_step("check retrieval prerequisites"')
    assert check < source.index('run_step(f"{RETRIEVAL_REPO_SLUG} cloud install"')


def test_the_install_budget_allows_for_a_cold_encoder_prefetch(cloud_mod):
    cold_transfer_s = cloud_mod.RAG_ENCODER_PREFETCH_BYTES / cloud_mod.RAG_ENCODER_FETCH_MEASURED_BYTES_PER_S
    needed = cloud_mod.RAG_INSTALL_COLD_MEASURED_S + cloud_mod.RAG_ENCODER_PREFETCH_WARM_S + cold_transfer_s

    assert cloud_mod.RAG_ENCODER_PREFETCH_BYTES > 1_000_000_000
    assert needed < cloud_mod.RAG_INSTALL_BUDGET_S < cloud_mod.RAG_INSTALL_TIMEOUT_S


# ---------------------------------------------------------------------------
# Published indexes land before launch
# ---------------------------------------------------------------------------

_NOTHING_PUBLISHED = {"verdict": "scratch_required", "recovery_action": "publish_index", "reasons": [["", "no index is published"]]}
_NO_ACCESS = {"verdict": "scratch_required", "recovery_action": "github_access", "reasons": [["", "no GitHub access"]]}
_DID_NOT_LAND = {"verdict": "scratch_required", "recovery_action": "none", "reasons": [["abc", "sha256 mismatch"]]}
_LANDED = {"verdict": "landed", "commit_sha": "abc", "reasons": []}


@pytest.fixture()
def worker_mod(cloud_mod, monkeypatch, tmp_path):
    """The readiness worker, bound to this test's `cloud_setup` module and to `tmp_path`."""
    monkeypatch.setitem(sys.modules, "cloud_setup", cloud_mod)
    monkeypatch.syspath_prepend(str(_CLOUD_SETUP_PY_PATH.parent))
    spec = importlib.util.spec_from_file_location("rag_work_target_index", _CLOUD_SETUP_PY_PATH.with_name("rag_work_target_index.py"))
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "rag_work_target_index", module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATUS_PATH", tmp_path / "readiness.json")
    monkeypatch.setattr(module, "LOG_PATH", tmp_path / "worker.log")
    monkeypatch.setattr(cloud_mod, "_github_owner_repo", lambda checkout: f"acme/{checkout.name}")
    return module


def _retrieval_box(cloud_mod, monkeypatch, tmp_path, lands: dict, *, exit_code=0):
    """Mounted checkouts named by `lands`, a retrieval CLI answering each pull with its `land` report."""
    mounts = tmp_path / "mounts"
    for name in lands:
        (mounts / name / ".git").mkdir(parents=True)
    rag = mounts / cloud_mod.RETRIEVAL_REPO_SLUG
    (rag / f"{cloud_mod.RETRIEVAL_MODULE_PREFIX}_cli.py").write_text("")
    monkeypatch.setattr(cloud_mod, "retrieval_search_roots", lambda: [mounts])
    monkeypatch.setattr(cloud_mod, "session_source_roots", lambda: [mounts])
    monkeypatch.setattr(cloud_mod, "_github_owner_repo", lambda checkout: f"acme/{checkout.name}")
    monkeypatch.delenv(cloud_mod.SESSION_FOCUS_ENV, raising=False)
    calls: list = []

    def run(argv, **kwargs):
        calls.append(argv)
        done = _Ok()
        if "pull-repo-bundle" in argv:
            land = lands[Path(argv[argv.index("--project-root") + 1]).name]
            done.returncode = 3 if land["verdict"] == "scratch_required" else 0
            done.stdout = "a warning line\n" + json.dumps({"land": land})
        return done

    monkeypatch.setattr(cloud_mod.subprocess, "run", run)
    report = cloud_mod.Report()
    report.rag_roots[cloud_mod.RETRIEVAL_REPO_SLUG] = str(rag)
    report.rag_install = {"exit_code": exit_code, "project_root": str(rag)}
    report.machine_local_keys = {cloud_mod.sibling_repo_key(name): str(mounts / name) for name in lands}
    return report, calls


def _pulled(calls):
    return [Path(a[a.index("--project-root") + 1]).name for a in calls if "pull-repo-bundle" in a]


def test_an_installer_that_failed_on_its_daemon_does_not_block_the_index(cloud_mod, monkeypatch, tmp_path):
    slug = cloud_mod.RETRIEVAL_REPO_SLUG
    report, calls = _retrieval_box(cloud_mod, monkeypatch, tmp_path, {slug: _LANDED, "widgets": _LANDED}, exit_code=1)
    cloud_mod.land_example_retrieval_repo_repo_bundle(report)
    assert _pulled(calls) == [slug, "widgets"], "every mounted repo is pulled, not only the focus"
    assert {o["state"] for o in report.rag_bundle_pull.values()} == {"ready"}


def test_a_landed_index_is_registered_or_the_daemon_never_answers_for_it(cloud_mod, monkeypatch, tmp_path):
    report, calls = _retrieval_box(cloud_mod, monkeypatch, tmp_path, {cloud_mod.RETRIEVAL_REPO_SLUG: _LANDED})
    cloud_mod.land_example_retrieval_repo_repo_bundle(report)
    assert [("--register-only" in argv) for argv in calls] == [False, True]


def test_an_install_still_running_is_named_as_the_reason_nothing_was_pulled(cloud_mod, monkeypatch, tmp_path):
    report, calls = _retrieval_box(cloud_mod, monkeypatch, tmp_path, {cloud_mod.RETRIEVAL_REPO_SLUG: _LANDED}, exit_code=None)
    cloud_mod.land_example_retrieval_repo_repo_bundle(report)
    assert calls == [] and "did not run to an end" in report.rag_bundle_pull["skipped"]


def test_a_repo_that_publishes_nothing_is_not_a_failure_and_an_unlanded_one_is(cloud_mod, monkeypatch, tmp_path):
    slug = cloud_mod.RETRIEVAL_REPO_SLUG
    report, _calls = _retrieval_box(
        cloud_mod, monkeypatch, tmp_path,
        {slug: _LANDED, "plain": _NOTHING_PUBLISHED, "private": _NO_ACCESS, "torn": _DID_NOT_LAND},
    )
    with pytest.raises(RuntimeError) as failed:
        cloud_mod.land_example_retrieval_repo_repo_bundle(report)
    assert "acme/private (no GitHub access)" in str(failed.value) and "acme/torn (sha256 mismatch)" in str(failed.value)
    assert "acme/plain" not in str(failed.value)
    states = {name: outcome["state"] for name, outcome in report.rag_bundle_pull.items()}
    assert states == {f"acme/{slug}": "ready", "acme/plain": "no_published_index", "acme/private": "failed", "acme/torn": "failed"}


def test_pulls_share_one_pre_launch_budget(cloud_mod, monkeypatch, tmp_path):
    slug = cloud_mod.RETRIEVAL_REPO_SLUG
    report, calls = _retrieval_box(cloud_mod, monkeypatch, tmp_path, {slug: _LANDED, "widgets": _LANDED})
    monkeypatch.setattr(cloud_mod, "RAG_BUNDLE_BOOT_BUDGET_S", 0)
    with pytest.raises(RuntimeError, match="budget was spent"):
        cloud_mod.land_example_retrieval_repo_repo_bundle(report)
    assert calls == []


def test_a_pull_with_no_report_is_a_failure_carrying_its_last_line(cloud_mod):
    outcome = cloud_mod.pull_outcome(2, "usage\nerror: --no-scratch is retired")
    assert outcome == {"state": "failed", "reason": "exit 2: error: --no-scratch is retired"}


def test_a_failed_pull_reads_not_ready_at_once_and_only_an_unpublished_target_reaches_the_worker(cloud_mod, worker_mod, monkeypatch, tmp_path):
    slug = cloud_mod.RETRIEVAL_REPO_SLUG
    report, _calls = _retrieval_box(
        cloud_mod, monkeypatch, tmp_path, {slug: _LANDED, "plain": _NOTHING_PUBLISHED, "torn": _DID_NOT_LAND, "bare": _NOTHING_PUBLISHED})
    monkeypatch.setenv(cloud_mod.SESSION_FOCUS_ENV, "repos.bare,repos.torn")
    with pytest.raises(RuntimeError):
        cloud_mod.land_example_retrieval_repo_repo_bundle(report)
    monkeypatch.setattr(cloud_mod, "work_target_script", lambda r: Path(worker_mod.__file__))
    spawned = []
    monkeypatch.setattr(cloud_mod.subprocess, "Popen", lambda argv, **kw: spawned.append(argv) or type("P", (), {"pid": 7})())
    cloud_mod.start_work_target_indexing(report)
    (argv,) = spawned
    assert argv[1:] == [worker_mod.__file__, "repos.bare"]
    targets = worker_mod.read_status()["targets"]
    assert {k: t["state"] for k, t in targets.items()} == {
        cloud_mod.sibling_repo_key(slug): "ready", "repos.plain": "no_published_index", "repos.torn": "failed", "repos.bare": "queued"}
    targets.pop("repos.bare")
    worker_mod.write_status({"targets": targets})
    assert worker_mod.read_status()["verdict"] == "not_ready"


@_POSIX_ONLY
def test_a_session_run_with_no_arguments_lands_every_repo_boot_could_not(cloud_mod, worker_mod, monkeypatch, tmp_path):
    worker_mod.write_status({"targets": {
        "repos.done": {"root": "/d", "state": "ready"}, "repos.a": {"root": "/a", "state": "failed"},
        "repos.b": {"root": "/b", "state": "failed"}, "repos.plain": {"root": "/p", "state": "no_published_index"}}})
    monkeypatch.setenv(cloud_mod.SESSION_FOCUS_ENV, "repos.a")
    monkeypatch.setattr(cloud_mod, "host_precondition_met", lambda: (True, ""))
    monkeypatch.setattr(cloud_mod, "locate_existing_checkout", lambda slug: tmp_path)
    monkeypatch.setattr(cloud_mod, "mounted_sibling_checkouts", lambda: {
        "repos.a": Path("/a"), "repos.same_root_other_key": Path("/d"), "repos.new": Path("/n")})
    seen = []
    monkeypatch.setattr(worker_mod, "run", lambda keys, root, known=None, may_build=None: seen.append((keys(), may_build)) or {"verdict": "ready"})
    assert worker_mod.main([]) == 0
    assert seen == [(["repos.a", "repos.b", "repos.new"], ["repos.a"])]


def test_no_worker_starts_when_everything_landed(cloud_mod, worker_mod, monkeypatch, tmp_path):
    report, _calls = _retrieval_box(cloud_mod, monkeypatch, tmp_path, {cloud_mod.RETRIEVAL_REPO_SLUG: _LANDED, "plain": _NOTHING_PUBLISHED})
    cloud_mod.land_example_retrieval_repo_repo_bundle(report)
    monkeypatch.setattr(cloud_mod, "work_target_script", lambda r: Path(worker_mod.__file__))
    monkeypatch.setattr(cloud_mod.subprocess, "Popen", lambda *a, **k: pytest.fail("nothing is owed"))
    cloud_mod.start_work_target_indexing(report)
    assert worker_mod.read_status()["verdict"] == "ready"


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("outcome", "may_build", "state", "installs", "builds"),
    [
        ({"state": "ready"}, ["repos.a"], "ready", False, False),
        ({"state": "failed", "reason": "x"}, ["repos.a"], "failed", False, False),
        ({"state": "no_published_index", "reason": "x"}, [], "no_published_index", False, False),
        ({"state": "no_published_index", "reason": "x"}, ["repos.a"], "ready", True, True),
    ],
    ids=["landed", "pull-failed", "unpublished-bystander", "unpublished-work-target"],
)
def test_only_an_unpublished_work_target_installs_or_builds_anything(
    worker_mod, monkeypatch, tmp_path, outcome, may_build, state, installs, builds
):
    runs = []
    monkeypatch.setattr(worker_mod, "_run", lambda argv, log: runs.append(argv) or 0)
    monkeypatch.setattr(worker_mod, "_write_profile_missing", lambda: True)
    monkeypatch.setattr(worker_mod.rag_fleet_register, "detect_kind", lambda *a: "python")
    monkeypatch.setattr(worker_mod.cloud_setup, "RETRIEVAL_ENV_LOCK", tmp_path / "interpreter.lock")
    monkeypatch.setattr(worker_mod, "pull_index", lambda cli, root, log, replace=False: dict(outcome))
    status = worker_mod.run(["repos.a"], str(tmp_path), {"repos.a": str(tmp_path)}, may_build=may_build)
    assert status["targets"]["repos.a"]["state"] == state
    pip = [a for a in runs if "pip" in a]
    assert bool(pip) is installs and all("--use-pep517" in a for a in pip)
    assert any(x.startswith("--producers=") for a in runs for x in a) is builds


def test_the_worker_pulls_again_after_a_failure_and_reads_its_own_attempts_report(worker_mod, monkeypatch, tmp_path):
    answers = [(3, _NO_ACCESS), (0, _LANDED)]

    def run(argv, log):
        rc, land = answers.pop(0)
        log.write((json.dumps({"land": land}) + "\n").encode())
        log.flush()
        return rc

    monkeypatch.setattr(worker_mod, "_run", run)
    with open(tmp_path / "worker.log", "ab") as log:
        assert worker_mod.pull_index("cli", str(tmp_path / "a"), log, sleep=lambda s: None)["state"] == "ready"
    assert not answers


def test_a_retry_keeps_the_root_setup_recorded_for_a_checkout_outside_the_mounts(worker_mod, monkeypatch, tmp_path):
    clone = tmp_path / "root" / "clone"
    clone.mkdir(parents=True)
    worker_mod.write_status({"targets": {"repos.clone": {"root": str(clone), "state": "failed"}}})
    monkeypatch.setattr(worker_mod, "_run", lambda argv, log: 0)
    monkeypatch.setattr(worker_mod.cloud_setup, "mounted_sibling_checkouts", lambda: {})
    monkeypatch.setattr(worker_mod, "pull_index", lambda cli, root, log, replace=False: {"state": "ready"})
    status = worker_mod.run(worker_mod.unfinished_keys, str(tmp_path))
    assert (status["targets"]["repos.clone"]["root"], status["verdict"]) == (str(clone), "ready")


@_POSIX_ONLY
def test_only_a_repo_boot_left_without_an_index_is_replaced(worker_mod, monkeypatch, tmp_path):
    root = str(tmp_path)
    worker_mod.write_status({"targets": {"repos.a": {"root": root, "state": "failed"}, "repos.b": {"root": root, "state": "ready"}}})
    replaced = {}
    monkeypatch.setattr(worker_mod, "_run", lambda argv, log: 0)
    monkeypatch.setattr(worker_mod, "resolve_roots", lambda keys, known=None: {k: f"{root}/{k}" for k in keys})
    monkeypatch.setattr(worker_mod, "pull_index", lambda cli, r, log, replace=False: replaced.update({Path(r).name: replace}) or {"state": "ready"})
    worker_mod.run(["repos.a", "repos.b"], root)
    assert replaced == {"repos.a": True, "repos.b": False}


@pytest.fixture()
def hook_box(cloud_mod, worker_mod, monkeypatch, tmp_path):
    """A session whose setup landed nothing for `repos.a` and `repos.b`; `lands` answers each pull."""
    lands = {"a": _LANDED, "b": _LANDED}
    argvs = []

    def run_tree(argv, log, *, timeout):
        argvs.append((argv, timeout))
        name = Path(argv[argv.index("--project-root") + 1]).name
        log.write((json.dumps({"land": lands[name]}) + "\n").encode())
        return 3 if "pull-repo-bundle" in argv and lands[name]["verdict"] == "scratch_required" else 0

    monkeypatch.setattr(cloud_mod, "host_precondition_met", lambda: (True, ""))
    monkeypatch.setattr(cloud_mod, "locate_existing_checkout", lambda slug: tmp_path)
    monkeypatch.setattr(cloud_mod, "mounted_sibling_checkouts", lambda: {"repos.a": Path("/m/a"), "repos.b": Path("/m/b")})
    monkeypatch.setattr(worker_mod, "_github_answers", lambda: True)
    monkeypatch.setattr(worker_mod, "run_tree", run_tree)
    worker_mod.write_status({"targets": {k: {"root": f"/m/{k[-1]}", "state": "failed", "reason": "403"} for k in ("repos.a", "repos.b")}})
    return worker_mod, lands, argvs


@_POSIX_ONLY
def test_the_session_hook_lands_what_setup_could_not_then_costs_nothing(hook_box, capsys):
    worker, _lands, argvs = hook_box
    assert worker.main(["--session-start"]) == 0
    assert "ready for repos.a, repos.b" in capsys.readouterr().out
    assert worker.read_status()["verdict"] == "ready"
    assert all(timeout <= worker.SESSION_START_LIMIT_S for _argv, timeout in argvs)
    done = len(argvs)
    assert worker.main(["--session-start"]) == 0
    assert len(argvs) == done and capsys.readouterr().out == "", "a resume with the index in place runs nothing"


@_POSIX_ONLY
def test_the_session_hook_never_builds_and_names_what_failed(hook_box, capsys, monkeypatch):
    worker, lands, argvs = hook_box
    monkeypatch.setattr(worker, "_build_locally", lambda *a: pytest.fail("no local indexing at session start"))
    lands.update(a=_NOTHING_PUBLISHED, b=_DID_NOT_LAND)
    assert worker.main(["--session-start"]) == 0
    assert "failed for repos.b (sha256 mismatch)" in capsys.readouterr().out
    assert {k: t["state"] for k, t in worker.read_status()["targets"].items()} == {"repos.a": "no_published_index", "repos.b": "failed"}
    assert len(argvs) == 2, "one attempt per repo"


def test_the_session_hook_never_fails_the_session(hook_box, capsys, monkeypatch):
    worker, _lands, argvs = hook_box
    monkeypatch.setattr(worker, "_github_answers", lambda: False)
    assert worker.main(["--session-start"]) == 0
    assert argvs == [] and "GitHub did not answer" in capsys.readouterr().out
    monkeypatch.setattr(worker, "_github_answers", lambda: 1 / 0)
    assert worker.main(["--session-start"]) == 0
    assert "ZeroDivisionError" in capsys.readouterr().out


@_POSIX_ONLY
def test_the_session_hook_gives_up_on_a_lock_it_cannot_have_in_time(hook_box, capsys, monkeypatch):
    worker, _lands, argvs = hook_box
    monkeypatch.setattr(worker, "SESSION_START_LIMIT_S", 0.3)
    with worker._exclusive() as held:
        assert held
        assert worker.main(["--session-start"]) == 0
    assert argvs == [] and "another run is still downloading" in capsys.readouterr().out


@_POSIX_ONLY
def test_a_second_run_finds_the_first_ones_work_done(hook_box, capsys):
    import threading

    worker, _lands, argvs = hook_box
    with worker._exclusive():
        second = threading.Thread(target=worker.run, args=(worker.unfinished_keys, "/rag"), kwargs={"may_build": []})
        second.start()
        worker.write_status({"targets": {k: {"root": f"/m/{k[-1]}", "state": "ready"} for k in ("repos.a", "repos.b")}})
    second.join(10)
    assert argvs == []


@_POSIX_ONLY
def test_a_slow_local_build_neither_blocks_nor_overwrites_another_runs_pulls(hook_box, monkeypatch):
    worker, lands, _argvs = hook_box
    lands["a"] = _NOTHING_PUBLISHED

    def build(cli, rag_root, key, status, keys, log):
        assert worker.main(["--session-start"]) == 0
        status["targets"][key]["state"] = "ready"

    monkeypatch.setattr(worker, "_build_locally", build)
    worker.run(["repos.a"], "/rag")
    assert {k: t["state"] for k, t in worker.read_status()["targets"].items()} == {"repos.a": "ready", "repos.b": "ready"}


@_POSIX_ONLY
def test_the_index_hook_is_registered_once_beside_the_hooks_already_there(cloud_mod, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_mod, "_claude_home", lambda: tmp_path)
    monkeypatch.setattr(cloud_mod, "retrieval_half_skipped", lambda report: False)
    monkeypatch.setattr(cloud_mod, "work_target_script", lambda report: Path("/engine/scripts/rag_work_target_index.py"))
    cloud_mod.register_path_probe_hook(cloud_mod.Report())
    for _ in range(2):
        cloud_mod.register_index_hook(cloud_mod.Report())
    probe, index = json.loads((tmp_path / "settings.json").read_text())["hooks"]["SessionStart"]
    assert "cloud_path_probe.py" in probe["hooks"][0]["command"]
    assert index["matcher"] == "startup|resume"
    assert index["hooks"][0]["command"].endswith("rag_work_target_index.py --session-start")
    source = _CLOUD_SETUP_PY_PATH.read_text(encoding="utf-8")
    assert source.index('"start work-target indexing"') < source.index('run_step("register index session-start hook"')


def test_the_history_fetch_starts_after_the_pull_that_needs_the_same_lock(cloud_mod):
    source = _CLOUD_SETUP_PY_PATH.read_text(encoding="utf-8")
    assert source.index('"land example-retrieval-repo repo bundle",') < source.index('run_step("deepen shallow checkouts"')


def test_an_unlocated_retrieval_checkout_does_not_fail_the_declared_preboots(cloud_mod, monkeypatch):
    monkeypatch.setattr(cloud_mod, "mounted_sibling_checkouts", lambda: {})
    report = cloud_mod.Report()
    report.rag_roots[cloud_mod.RETRIEVAL_REPO_SLUG] = None
    cloud_mod.run_declared_cloud_preboots(report)
    assert report.cloud_preboots == []
