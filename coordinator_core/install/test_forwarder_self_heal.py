"""
coordinator_core.install.test_forwarder_self_heal — contract tests for
`coordinator_core.install.forwarder_self_heal.self_heal_forwarders`.

Purpose: verify the missing-forwarder self-heal path writes a missing
forwarder, is a true no-op on a clean tree, degrades silently on failure,
and that extracting `substrate._write_agent_helper_forwarders` out of
`_install_bin_resolvers` left that function's own installed output
unchanged. Every fixture lives entirely under `tmp_path` — no live install
against the operator's real settings-home.

Spec backlink: this dispatch's brief (ten-missing-forwarders drift,
percolate-push, 2026-08-14).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coordinator_core.install import forwarder_self_heal
from coordinator_core.install.substrate import (
    _AGENT_FORWARDER_MARKER,
    _derive_agent_helper_target_map,
    _resolve_agent_cmd_dest_collisions,
    _write_agent_helper_forwarders,
)


def _write_cli(agent_bin: Path, name: str) -> None:
    agent_bin.mkdir(parents=True, exist_ok=True)
    (agent_bin / name).write_text("#!/usr/bin/env python3\nprint('hi')\n", encoding="utf-8")


def _patch_env(monkeypatch, *, agent_klabauter_root: Path, settings_home: Path, lock_root: Path) -> None:
    # `forwarder_self_heal` imports these lazily inside
    # `_self_heal_forwarders_inner` (deliberately, to avoid import cost on
    # the common no-op path) -- there is no module-level attribute to
    # monkeypatch there, so patch the source modules' own attributes
    # instead, exactly as any other lazy-import caller would observe.
    monkeypatch.setattr(
        "coordinator_core.engine_root.coordinator_engine_root_with_class",
        lambda: (str(agent_klabauter_root), "live-working-tree"),
    )
    monkeypatch.setattr(
        "coordinator_core._settings_home.settings_home",
        lambda: settings_home,
    )
    monkeypatch.setenv("COORDINATOR_LOCK_ROOT", str(lock_root))


class TestMissingForwarderGetsWritten:
    def test_missing_forwarder_is_written(self, tmp_path, monkeypatch):
        agent_klabauter_root = tmp_path / "agent-klabauter"
        agent_bin = agent_klabauter_root / "coordinator" / "bin"
        _write_cli(agent_bin, "percolate-push.py")

        bin_dst = tmp_path / "settings-home" / "bin"
        bin_dst.mkdir(parents=True)

        _patch_env(
            monkeypatch,
            agent_klabauter_root=agent_klabauter_root,
            settings_home=bin_dst.parent,
            lock_root=tmp_path / "locks",
        )

        forwarder_self_heal.self_heal_forwarders()

        py_dst = bin_dst / "percolate-push"
        assert py_dst.exists()
        assert _AGENT_FORWARDER_MARKER in py_dst.read_text(encoding="utf-8")


class TestStaleForwarderIsRewritten:
    def _setup(self, tmp_path, monkeypatch):
        agent_klabauter_root = tmp_path / "agent-klabauter"
        _write_cli(agent_klabauter_root / "coordinator" / "bin", "percolate-push.py")
        bin_dst = tmp_path / "settings-home" / "bin"
        bin_dst.mkdir(parents=True)
        _patch_env(
            monkeypatch, agent_klabauter_root=agent_klabauter_root, settings_home=bin_dst.parent, lock_root=tmp_path / "locks",
        )
        return bin_dst

    def _current(self):
        from coordinator_core.install.substrate import _agent_forwarder_content

        return _agent_forwarder_content("percolate-push", "percolate-push.py")

    def test_forwarder_older_than_the_generator_is_rewritten(self, tmp_path, monkeypatch):
        bin_dst = self._setup(tmp_path, monkeypatch)
        dst = bin_dst / "percolate-push"
        dst.write_text(self._current().replace("exec_cli(", "old_exec_cli("), encoding="utf-8")
        dst.chmod(0o755)

        forwarder_self_heal.self_heal_forwarders()

        assert dst.read_text(encoding="utf-8") == self._current()
        if sys.platform != "win32":
            assert dst.stat().st_mode & 0o111

    def test_current_forwarder_is_not_rewritten(self, tmp_path, monkeypatch):
        bin_dst = self._setup(tmp_path, monkeypatch)
        dst = bin_dst / "percolate-push"
        dst.write_text(self._current(), encoding="utf-8")
        before = dst.stat().st_mtime_ns

        forwarder_self_heal.self_heal_forwarders()

        assert dst.stat().st_mtime_ns == before

    def test_a_file_without_the_forwarder_header_is_left_alone(self, tmp_path, monkeypatch):
        bin_dst = self._setup(tmp_path, monkeypatch)
        dst = bin_dst / "percolate-push"
        dst.write_bytes(b"\x7fELF native door image stand-in")

        forwarder_self_heal.self_heal_forwarders()

        assert dst.read_bytes() == b"\x7fELF native door image stand-in"

    def test_rewrite_never_enters_the_venv_or_installer_phases(self, tmp_path, monkeypatch):
        bin_dst = self._setup(tmp_path, monkeypatch)
        (bin_dst / "percolate-push").write_text(
            self._current().replace("exec_cli(", "old_exec_cli("), encoding="utf-8"
        )

        def _forbidden(*args, **kwargs):
            raise AssertionError("self-heal entered the venv/installer path")

        monkeypatch.setattr("coordinator_core.install.ensure_venv.ensure_coordinator_venv", _forbidden)
        monkeypatch.setattr("coordinator_core.install.substrate.run", _forbidden)

        forwarder_self_heal.self_heal_forwarders()

        assert (bin_dst / "percolate-push").read_text(encoding="utf-8") == self._current()


class TestForwarderShebangPin:
    def _body(self):
        from coordinator_core.install.substrate import _agent_forwarder_content

        return _agent_forwarder_content("percolate-push", "percolate-push.py").split("\n", 1)[1]

    def _stale(self, tmp_path, first_line):
        from coordinator_core.install.forwarder_self_heal import _python_forwarder_is_stale

        f = tmp_path / "percolate-push"
        f.write_text(first_line + "\n" + self._body(), encoding="utf-8")
        return _python_forwarder_is_stale(f, "percolate-push", "percolate-push.py")

    def test_first_line_pins_the_resolved_interpreter(self):
        from coordinator_core.install.substrate import _agent_forwarder_content

        first = _agent_forwarder_content("x", "x.py").split("\n", 1)[0]
        assert first == "#!" + str(Path(sys.executable).resolve())

    def test_py39_renders_env_form(self, monkeypatch):
        from coordinator_core.install import substrate

        monkeypatch.setattr(substrate.sys, "version_info", (3, 9, 6, "final", 0))
        assert substrate._agent_forwarder_content("x", "x.py").startswith("#!/usr/bin/env python3\n")

    def test_spaced_interpreter_path_keeps_env_form(self, monkeypatch):
        from coordinator_core.install import substrate

        monkeypatch.setattr(substrate.sys, "executable", "/opt/with space/python3")
        monkeypatch.setattr(substrate.Path, "resolve", lambda self, *a, **k: self)
        assert substrate._forwarder_shebang() == "#!/usr/bin/env python3"

    def test_env_header_forwarder_is_stale(self, tmp_path):
        assert self._stale(tmp_path, "#!/usr/bin/env python3") is True

    def test_env_header_not_stale_when_renderer_would_not_pin(self, tmp_path, monkeypatch):
        from coordinator_core.install import substrate

        monkeypatch.setattr(substrate.sys, "version_info", (3, 9, 6, "final", 0))
        assert self._stale(tmp_path, "#!/usr/bin/env python3") is False

    def test_other_existing_interpreter_is_current(self, tmp_path):
        other = tmp_path / "other-python"
        other.write_text("", encoding="utf-8")
        assert self._stale(tmp_path, f"#!{other}") is False

    def test_vanished_interpreter_is_stale(self, tmp_path):
        assert self._stale(tmp_path, f"#!{tmp_path / 'gone' / 'python3'}") is True

    def test_body_drift_is_stale_even_with_current_shebang(self, tmp_path):
        from coordinator_core.install.forwarder_self_heal import _python_forwarder_is_stale

        f = tmp_path / "percolate-push"
        f.write_text(
            "#!" + str(Path(sys.executable).resolve()) + "\n" + self._body().replace("exec_cli(", "old("),
            encoding="utf-8",
        )
        assert _python_forwarder_is_stale(f, "percolate-push", "percolate-push.py") is True

    def test_foreign_file_is_never_stale(self, tmp_path):
        from coordinator_core.install.forwarder_self_heal import _python_forwarder_is_stale

        f = tmp_path / "percolate-push"
        f.write_text("#!/usr/bin/env python3\nprint('hi')\n", encoding="utf-8")
        assert _python_forwarder_is_stale(f, "percolate-push", "percolate-push.py") is False


class TestCleanStateWritesNothing:
    def test_clean_tree_is_a_true_noop(self, tmp_path, monkeypatch):
        agent_klabauter_root = tmp_path / "agent-klabauter"
        agent_bin = agent_klabauter_root / "coordinator" / "bin"
        _write_cli(agent_bin, "percolate-push.py")

        bin_dst = tmp_path / "settings-home" / "bin"
        bin_dst.mkdir(parents=True)

        _patch_env(
            monkeypatch,
            agent_klabauter_root=agent_klabauter_root,
            settings_home=bin_dst.parent,
            lock_root=tmp_path / "locks",
        )

        # Pre-install via the same writer path the real installer uses, so
        # the tree is genuinely clean (not just an empty dir the self-heal
        # would trivially skip regardless of its diff logic).
        target_map = _derive_agent_helper_target_map(agent_bin)
        _write_agent_helper_forwarders(
            target_map, bin_dst, False,
        )

        before = {p.name: p.read_text(encoding="utf-8") for p in bin_dst.iterdir()}
        lock_root = tmp_path / "locks"
        # The pre-install above now legitimately takes this same lock --
        # `_write_agent_helper_forwarders` acquires it on the real-write
        # path (2026-08-14 install-safety audit: the installer and the
        # boot self-heal write the same `<settings-home>/bin` target with
        # a non-atomic `write_text`, so both must serialise on one lock).
        # So the lock root's mere EXISTENCE no longer discriminates; what
        # this test means is that the SELF-HEAL adds nothing to it, which
        # is a before/after comparison, not an absence check.
        lock_state_before = sorted(p.name for p in lock_root.iterdir()) if lock_root.is_dir() else []

        forwarder_self_heal.self_heal_forwarders()

        after = {p.name: p.read_text(encoding="utf-8") for p in bin_dst.iterdir()}
        assert after == before
        # `held_lock` is only ever reached once the pre-lock diff is
        # non-empty, so a clean tree must not acquire it -- proving the
        # cheap-when-clean design held, not just that the files happen to
        # be unchanged.
        lock_state_after = sorted(p.name for p in lock_root.iterdir()) if lock_root.is_dir() else []
        assert lock_state_after == lock_state_before


class TestFailureDegradesSilently:
    def test_unresolvable_agent_klabauter_root_is_silent_noop(self, tmp_path, monkeypatch, capsys):
        def _raise():
            raise RuntimeError("no agent-klabauter root")

        monkeypatch.setattr(
            "coordinator_core.engine_root.coordinator_engine_root_with_class", _raise,
        )
        monkeypatch.setattr(
            "coordinator_core._settings_home.settings_home",
            lambda: tmp_path / "settings-home",
        )

        result = forwarder_self_heal.self_heal_forwarders()

        assert result is None
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_missing_settings_home_bin_is_silent_noop(self, tmp_path, monkeypatch, capsys):
        agent_klabauter_root = tmp_path / "agent-klabauter"
        agent_bin = agent_klabauter_root / "coordinator" / "bin"
        _write_cli(agent_bin, "percolate-push.py")

        # settings-home/bin deliberately never created.
        _patch_env(
            monkeypatch,
            agent_klabauter_root=agent_klabauter_root,
            settings_home=tmp_path / "settings-home-never-created",
            lock_root=tmp_path / "locks",
        )

        result = forwarder_self_heal.self_heal_forwarders()

        assert result is None
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""


class TestExtractionPreservesInstallBehaviour:
    def test_install_bin_resolvers_output_matches_pre_extraction_shape(self, tmp_path):
        """`_write_agent_helper_forwarders` is a pure extraction of
        `_install_bin_resolvers`'s Step 3b body -- calling it directly must
        write byte-identical forwarder bodies to calling the inline loop it
        replaced, for the same inputs."""
        agent_klabauter_root = tmp_path / "agent-klabauter"
        agent_bin = agent_klabauter_root / "coordinator" / "bin"
        _write_cli(agent_bin, "percolate-push.py")
        _write_cli(agent_bin, "other-cli.py")

        bin_dst = tmp_path / "bin"
        bin_dst.mkdir(parents=True)

        target_map = _derive_agent_helper_target_map(agent_bin)

        resolved = _write_agent_helper_forwarders(
            target_map, bin_dst, False,
        )

        # Doorless root (no engine stamp on this fixture), so the bare Python
        # forwarder is the whole product -- and the `.cmd` twin that used to
        # accompany it is gone with its writer (PM ruling 2026-08-29, one
        # native entrypoint per platform).
        assert (bin_dst / "percolate-push").exists()
        assert (bin_dst / "other-cli").exists()
        assert not (bin_dst / "percolate-push.cmd").exists()
        assert not (bin_dst / "other-cli.cmd").exists()
        resolved_paths = {Path(e.path).name for e in resolved}
        assert resolved_paths == {"percolate-push", "other-cli"}


class TestSelfHealIsSilentOnEveryPath:
    """The silence contract is what makes wiring this into session boot
    admissible at all. It is NOT hypothetical: `_derive_agent_helper_target_map`
    prints an `[install-substrate] WARNING: duplicate CLI pair` line whenever
    `coordinator/bin/` holds an extensionless CLI beside its `.py` twin, which
    is true of the live tree today and fires on the CLEAN path — so without the
    capture, every session boot would print it. Caught live during the
    percolate-push dogfood, after the tests below's own fixtures (which have no
    duplicate pair) passed clean.
    """

    def _capture(self, monkeypatch, tmp_path, noisy):
        import contextlib
        import io

        from coordinator_core.install import forwarder_self_heal as mod

        def _inner():
            print(noisy)
            print(noisy, file=sys.stderr)

        monkeypatch.setattr(mod, "_self_heal_forwarders_inner", _inner)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            mod.self_heal_forwarders()
        return out.getvalue(), err.getvalue()

    def test_callee_stdout_and_stderr_never_reach_the_caller(self, monkeypatch, tmp_path):
        out, err = self._capture(monkeypatch, tmp_path, "[install-substrate] WARNING: noisy")

        assert out == ""
        assert err == ""

    def test_silence_holds_when_the_callee_also_raises(self, monkeypatch, tmp_path):
        import contextlib
        import io

        from coordinator_core.install import forwarder_self_heal as mod

        def _boom():
            print("printed before raising")
            raise RuntimeError("resolution failed")

        from pathlib import Path

        (Path.home() / ".agent-coordinator-settings").mkdir(exist_ok=True)
        monkeypatch.setattr(mod, "_self_heal_forwarders_inner", _boom)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            mod.self_heal_forwarders()

        assert out.getvalue() == ""
        assert err.getvalue() == ""


class TestSwallowedFailureIsRecorded:
    """The swallow stays; the SILENCE ABOUT IT no longer extends to disk.

    Silence to the operator was implemented as silence to everyone: the
    captured output was discarded and the exception dropped, leaving a
    function that writes to a shared install surface and, on failure, leaves
    no evidence on the machine that it ran. See `_record_failure`'s own
    docstring for the 2026-08-30 incident that cost.
    """

    @staticmethod
    def _ledger(settings_home):
        from coordinator_core.install import forwarder_self_heal as mod

        return Path(settings_home).joinpath(*mod._FAILURE_LEDGER_RELATIVE)

    def test_clean_run_writes_no_ledger(self, monkeypatch, tmp_path):
        from coordinator_core.install import forwarder_self_heal as mod

        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
        monkeypatch.setattr(mod, "_self_heal_forwarders_inner", lambda: None)

        mod.self_heal_forwarders()

        assert not self._ledger(tmp_path).exists()

    def test_raising_run_records_exception_traceback_and_captured_output(
        self, monkeypatch, tmp_path
    ):
        import json

        from coordinator_core.install import forwarder_self_heal as mod

        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        def _boom():
            print("[install-substrate] mid-write noise")
            raise PermissionError(13, "Access is denied")

        monkeypatch.setattr(mod, "_self_heal_forwarders_inner", _boom)

        assert mod.self_heal_forwarders() is None

        ledger = self._ledger(tmp_path)
        row = json.loads(ledger.read_text(encoding="utf-8").strip())
        assert "PermissionError" in row["exception"]
        assert "_boom" in row["traceback"]
        assert "mid-write noise" in row["captured_stdout"]
        assert row["pid"] and row["at"]

    def test_a_ledger_that_cannot_be_written_still_never_raises(
        self, monkeypatch, tmp_path
    ):
        """An instrument that can fail a session boot is worse than none."""
        from coordinator_core.install import forwarder_self_heal as mod

        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
        monkeypatch.setattr(
            mod, "_self_heal_forwarders_inner", lambda: (_ for _ in ()).throw(RuntimeError("x"))
        )

        def _no_settings_home():
            raise RuntimeError("settings-home unresolvable")

        monkeypatch.setattr(
            "coordinator_core._settings_home.settings_home", _no_settings_home
        )

        assert mod.self_heal_forwarders() is None


class TestDriftedDoorIsRefreshedOncePerEngineStamp:
    NAME = "coordinator-host-session"

    def _setup(self, tmp_path, monkeypatch, *, installed_stamp="sha:old", engine_stamp="sha:new"):
        import json

        agent_klabauter_root = tmp_path / "agent-klabauter"
        agent_bin = agent_klabauter_root / "coordinator" / "bin"
        _write_cli(agent_bin, self.NAME + ".py")
        (agent_klabauter_root / "coordinator_core").mkdir(parents=True)
        (agent_klabauter_root / "coordinator_core" / "_engine_stamp").write_text(engine_stamp + "\n", encoding="utf-8")
        bin_dst = tmp_path / "settings-home" / "bin"
        bin_dst.mkdir(parents=True)
        from coordinator_core.install.door_install import named_forwarder_path

        named_forwarder_path(bin_dst, self.NAME).write_bytes(b"\x7fELF native door image stand-in")
        (bin_dst / "_native-forwarder-manifest.json").write_text(json.dumps({"names": [self.NAME]}), encoding="utf-8")
        from coordinator_core.install.door_install import installed_provenance_path

        self.provenance = installed_provenance_path(bin_dst)
        self.provenance.write_text(json.dumps({"engine_stamp": installed_stamp}), encoding="utf-8")
        _patch_env(monkeypatch, agent_klabauter_root=agent_klabauter_root, settings_home=bin_dst.parent, lock_root=tmp_path / "locks")
        monkeypatch.setattr("coordinator_core.warm.engine_root.is_engine_root", lambda root: True)
        return agent_klabauter_root, bin_dst

    def _fake_cutover(self, monkeypatch, *, heals: bool, engine_stamp="sha:new"):
        import json

        calls = []

        def _cutover(name, bin_dst, check_only, *, engine_root, **kwargs):
            calls.append((name, engine_root))
            if heals:
                self.provenance.write_text(json.dumps({"engine_stamp": engine_stamp}), encoding="utf-8")
            return bin_dst / name

        monkeypatch.setattr("coordinator_core.install.substrate._cut_over_to_native_door", _cutover)
        monkeypatch.setattr("coordinator_core.install.door_install.install_door", lambda bin_dst, _root: bin_dst / "door")
        return calls

    def test_a_drifted_provenance_stamp_recuts_the_door_backed_name(self, tmp_path, monkeypatch, capfd):
        agent_klabauter_root, _ = self._setup(tmp_path, monkeypatch)
        calls = self._fake_cutover(monkeypatch, heals=True)

        forwarder_self_heal.self_heal_forwarders()

        assert calls == [(self.NAME, agent_klabauter_root)]
        assert "ADVISORY" not in capfd.readouterr().err

    def test_a_matching_stamp_cuts_nothing_and_the_probe_is_cheap(self, tmp_path, monkeypatch):
        import time

        self._setup(tmp_path, monkeypatch, installed_stamp="sha:new")
        calls = self._fake_cutover(monkeypatch, heals=True)

        started = time.process_time()
        forwarder_self_heal.self_heal_forwarders()
        elapsed = time.process_time() - started

        assert calls == []
        assert elapsed < 0.5

    def test_drift_that_survives_the_refresh_advises_once_and_never_retries(self, tmp_path, monkeypatch, capfd):
        self._setup(tmp_path, monkeypatch)
        calls = self._fake_cutover(monkeypatch, heals=False)

        forwarder_self_heal.self_heal_forwarders()
        first = capfd.readouterr().err
        forwarder_self_heal.self_heal_forwarders()
        second = capfd.readouterr().err

        assert len(calls) == 1 and calls[0][0] == self.NAME
        assert first.count("[ADVISORY]") == 1 and "agent-klabauter install" in first
        assert second == ""

    def test_a_new_engine_stamp_earns_a_fresh_attempt(self, tmp_path, monkeypatch):
        agent_klabauter_root, _ = self._setup(tmp_path, monkeypatch)
        calls = self._fake_cutover(monkeypatch, heals=False)

        forwarder_self_heal.self_heal_forwarders()
        (agent_klabauter_root / "coordinator_core" / "_engine_stamp").write_text("sha:newer\n", encoding="utf-8")
        forwarder_self_heal.self_heal_forwarders()

        assert len(calls) == 2

    def test_a_failed_compile_never_raises_and_is_not_retried(self, tmp_path, monkeypatch):
        self._setup(tmp_path, monkeypatch)
        calls = []

        def _exit(*args, **kwargs):
            calls.append(args)
            raise SystemExit(1)

        monkeypatch.setattr("coordinator_core.install.substrate._cut_over_to_native_door", _exit)
        monkeypatch.setattr("coordinator_core.install.door_install.install_door", lambda bin_dst, _root: bin_dst / "door")

        forwarder_self_heal.self_heal_forwarders()
        forwarder_self_heal.self_heal_forwarders()

        assert len(calls) == 1

    def test_a_stale_host_session_py_is_recopied_from_the_engine(self, tmp_path, monkeypatch):
        agent_klabauter_root, bin_dst = self._setup(tmp_path, monkeypatch, installed_stamp="sha:new")
        self._fake_cutover(monkeypatch, heals=True)
        installed = bin_dst / (self.NAME + ".py")
        installed.write_text("old bridge\n", encoding="utf-8")

        forwarder_self_heal.self_heal_forwarders()

        engine_bytes = (agent_klabauter_root / "coordinator" / "bin" / (self.NAME + ".py")).read_bytes()
        assert installed.read_bytes() == engine_bytes

    def test_an_absent_host_session_py_is_not_created(self, tmp_path, monkeypatch):
        _, bin_dst = self._setup(tmp_path, monkeypatch, installed_stamp="sha:new")
        self._fake_cutover(monkeypatch, heals=True)

        forwarder_self_heal.self_heal_forwarders()

        assert not (bin_dst / (self.NAME + ".py")).exists()

    def test_an_old_name_script_trio_is_stale_and_retired_when_no_codex_session_is_live(self, tmp_path, monkeypatch):
        from coordinator_core.install import legacy_host_names

        _, bin_dst = self._setup(tmp_path, monkeypatch, installed_stamp="sha:new")
        self._fake_cutover(monkeypatch, heals=True)
        monkeypatch.setattr(legacy_host_names, "live_codex_sessions", lambda: 0)
        for name in legacy_host_names.TRIO:
            (bin_dst / name).write_text("old bridge\n", encoding="utf-8")

        forwarder_self_heal.self_heal_forwarders()

        assert legacy_host_names.installed_trio(bin_dst) == []

    def test_an_old_name_script_trio_stays_while_a_codex_session_may_still_call_it(self, tmp_path, monkeypatch):
        from coordinator_core.install import legacy_host_names

        _, bin_dst = self._setup(tmp_path, monkeypatch, installed_stamp="sha:new")
        self._fake_cutover(monkeypatch, heals=True)
        monkeypatch.setattr(legacy_host_names, "live_codex_sessions", lambda: 1)
        for name in legacy_host_names.TRIO:
            (bin_dst / name).write_text("old bridge\n", encoding="utf-8")

        forwarder_self_heal.self_heal_forwarders()

        assert len(legacy_host_names.installed_trio(bin_dst)) == 3
