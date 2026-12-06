
from __future__ import annotations

import pytest

import coordinator_core.install.uninstall_legs as uninstall_legs
from coordinator_core.install.uninstall_legs import (
    DISPOSITION_CANNOT_SAFELY,
    DISPOSITION_DELIBERATE,
    DISPOSITION_REVERSED,
    UNINSTALL_DISPOSITIONS,
    UninstallLegError,
    build_disposition_report,
    classify_entry_disposition,
    orchestrate_uninstall,
    render_disposition_report,
    render_uninstall_dry_run_report,
)
from coordinator_core.install.receipt import InstallReceipt, ReceiptEntry, persist_receipt
from coordinator_core.install.write_surface import (
    ABSENT_ON_LEGACY_INSTALLS,
    WriteSurfaceEntry,
)
from coordinator_core.install.uninstall_legs import uninstall_reverse_git_config_group
import coordinator_core.ops.configure_git as configure_git
from coordinator_core.ops.configure_git import GitSetting
from pathlib import Path


def _entry(**kwargs) -> WriteSurfaceEntry:
    defaults = {"kind": "file-path", "path": "/tmp/example"}
    defaults.update(kwargs)
    return WriteSurfaceEntry(**defaults)


class TestClassifyEntryDisposition:
    def test_attempted_ok_true_is_reversed(self) -> None:
        record = classify_entry_disposition(
            _entry(kind="git-config-key", key="gc.autoDetach"),
            attempted_ok=True,
            reason="git-config key unset",
        )
        assert record.disposition == DISPOSITION_REVERSED

    def test_attempted_ok_false_is_cannot_reverse_safely(self) -> None:
        record = classify_entry_disposition(
            _entry(kind="file-path", path="/tmp/hand-modified"),
            attempted_ok=False,
            reason="hand-modified since install, fail-loud-on-ambiguity",
            manual_command="rm -i /tmp/hand-modified",
        )
        assert record.disposition == DISPOSITION_CANNOT_SAFELY
        assert record.manual_command == "rm -i /tmp/hand-modified"

    def test_attempted_ok_none_is_deliberately_not_reversed(self) -> None:
        record = classify_entry_disposition(
            _entry(kind="file-path", path="/some/coordinator-content-repo/checkout"),
            attempted_ok=None,
            reason="full-remove mode never deletes <DoE>/coordinator source (PM-gated)",
        )
        assert record.disposition == DISPOSITION_DELIBERATE

    def test_absent_on_legacy_installs_forces_cannot_reverse_safely_rc_block(self) -> None:
        entry = _entry(
            kind="rc-block",
            path="~/.ssh/config",
            begin_marker="# Added by coordinator setup-github-auth-1password",
            end_marker=ABSENT_ON_LEGACY_INSTALLS,
        )
        record = classify_entry_disposition(entry, attempted_ok=True, reason="ignored")
        assert record.disposition == DISPOSITION_CANNOT_SAFELY
        assert record.manual_command is not None
        assert "begin_marker" not in record.manual_command
        assert entry.begin_marker in record.manual_command

    def test_absent_on_legacy_installs_overrides_even_a_successful_attempt(self) -> None:
        entry = _entry(
            kind="hook-gate-region",
            path="~/.claude/settings.json",
            begin_marker="# gate: shell-init",
            end_marker=ABSENT_ON_LEGACY_INSTALLS,
        )
        record = classify_entry_disposition(entry, attempted_ok=True, reason="claimed reversed")
        assert record.disposition == DISPOSITION_CANNOT_SAFELY

    def test_none_end_marker_on_hook_gate_region_is_not_uncertainty(self) -> None:
        """Rule 2: `end_marker=None` on a `hook-gate-region` is the
        structural-terminator case, distinct from `ABSENT_ON_LEGACY_INSTALLS`
        — it routes from the caller-supplied outcome like any other kind,
        not forced to cannot-reverse-safely."""
        entry = _entry(
            kind="hook-gate-region",
            path="~/.claude/settings.json",
            begin_marker="# gate: shell-init",
            end_marker=None,
        )
        record = classify_entry_disposition(entry, attempted_ok=True, reason="gate stripped")
        assert record.disposition == DISPOSITION_REVERSED

    def test_none_end_marker_on_rc_block_is_not_forced_either(self) -> None:
        # The prior version passed
        # attempted_ok=False and asserted DISPOSITION_CANNOT_SAFELY, which
        # is exactly what the ordinary (unforced) path already produces for
        # attempted_ok=False -- it could not distinguish "not forced by
        # Rule 2" from "would have landed there anyway." Using
        # attempted_ok=True (matching the sibling hook-gate-region test)
        # actually proves non-forcing: DISPOSITION_REVERSED would be
        # impossible here if Rule 2 accidentally forced rc-block+None too.
        entry = _entry(kind="rc-block", path="~/.bashrc", begin_marker="# begin", end_marker=None)
        record = classify_entry_disposition(entry, attempted_ok=True, reason="stripped")
        assert record.disposition == DISPOSITION_REVERSED

    def test_non_bool_non_none_attempted_ok_raises(self) -> None:
        entry = _entry(kind="file-path", path="/tmp/x")
        with pytest.raises(TypeError):
            classify_entry_disposition(entry, attempted_ok="yes", reason="bad caller")

    @pytest.mark.parametrize("outcome", [True, False, None])
    @pytest.mark.parametrize(
        "kind",
        [
            "git-config-key",
            "machine-local-key",
            "os-env-var",
            "file-path",
            "rc-block",
            "hook-gate-region",
            "structured-file-key",
            "line-membership",
        ],
    )
    def test_every_kind_and_outcome_lands_in_exactly_one_disposition(self, kind, outcome) -> None:
        entry = _entry(kind=kind, key="k" if kind != "file-path" else None, path=None if kind != "file-path" else "/p")
        record = classify_entry_disposition(entry, attempted_ok=outcome, reason="r")
        assert record.disposition in UNINSTALL_DISPOSITIONS


class TestBuildDispositionReportTotalCoverage:
    def test_mixed_report_covers_every_record_exactly_once(self) -> None:
        records = [
            classify_entry_disposition(
                _entry(kind="git-config-key", key="gc.autoDetach"),
                attempted_ok=True,
                reason="reversed",
            ),
            classify_entry_disposition(
                _entry(kind="file-path", path="/coordinator-content-repo"),
                attempted_ok=None,
                reason="deliberate policy",
            ),
            classify_entry_disposition(
                _entry(
                    kind="hook-gate-region",
                    path="~/.claude/settings.json",
                    begin_marker="# gate",
                    end_marker=ABSENT_ON_LEGACY_INSTALLS,
                ),
                attempted_ok=True,
                reason="ignored",
            ),
        ]
        report = build_disposition_report(records)
        assert len(report.by_disposition(DISPOSITION_REVERSED)) == 1
        assert len(report.by_disposition(DISPOSITION_DELIBERATE)) == 1
        assert len(report.by_disposition(DISPOSITION_CANNOT_SAFELY)) == 1
        report.assert_total_coverage()

    def test_manually_constructed_bad_disposition_fails_total_coverage(self) -> None:
        from coordinator_core.install.uninstall_legs import DispositionRecord

        with pytest.raises(ValueError):
            DispositionRecord(entry=_entry(), disposition="reverted-partially", reason="bad")

    def test_empty_report_is_trivially_total(self) -> None:
        report = build_disposition_report([])
        report.assert_total_coverage()


class TestRenderDispositionReport:
    def test_dry_run_labels_as_preview(self) -> None:
        report = build_disposition_report(
            [
                classify_entry_disposition(
                    _entry(kind="file-path", path="/tmp/x"),
                    attempted_ok=True,
                    reason="removed",
                )
            ]
        )
        text = render_disposition_report(report, dry_run=True)
        assert "DRY RUN" in text
        assert "reversed" in text

    def test_entry_label_falls_back_to_begin_marker(self) -> None:
        entry = _entry(
            kind="hook-gate-region",
            path=None,
            begin_marker="# gate: shell-init",
            end_marker=None,
        )
        report = build_disposition_report(
            [classify_entry_disposition(entry, attempted_ok=True, reason="gate stripped")]
        )
        text = render_disposition_report(report)
        assert "# gate: shell-init" in text
        assert "<hook-gate-region entry>" not in text

    def test_cannot_reverse_safely_prints_manual_command(self) -> None:
        entry = _entry(
            kind="rc-block",
            path="~/.ssh/config",
            begin_marker="# Added by coordinator setup-github-auth-1password",
            end_marker=ABSENT_ON_LEGACY_INSTALLS,
        )
        report = build_disposition_report(
            [classify_entry_disposition(entry, attempted_ok=True, reason="ignored")]
        )
        text = render_disposition_report(report)
        assert "manual command:" in text
        assert entry.begin_marker in text


class TestRenderUninstallDryRunReport:
    def test_none_receipt_is_honest_unknown(self) -> None:
        text = render_uninstall_dry_run_report(None)
        assert "no install receipt found" in text

    def test_empty_receipt_is_honest_unknown(self) -> None:
        text = render_uninstall_dry_run_report(InstallReceipt(entries=()))
        assert "no install receipt found" in text

    def test_populated_receipt_renders_dispositions_without_attempting(self) -> None:
        receipt = InstallReceipt(
            entries=(
                ReceiptEntry(writer_id="w", kind="git-config-key", key="gc.autoDetach"),
            )
        )
        text = render_uninstall_dry_run_report(receipt)
        assert "DRY RUN" in text
        assert "reversed (1):" in text
        assert "would reverse" in text
        assert "gc.autoDetach" in text
        assert "deliberately-not-reversed (0):" in text

    def test_would_reverse_and_genuinely_deliberate_render_distinguishably(self) -> None:
        would_reverse = classify_entry_disposition(
            _entry(kind="git-config-key", key="gc.autoDetach"),
            attempted_ok=True,
            reason="dry-run preview — a real run would reverse this entry",
        )
        genuinely_deliberate = classify_entry_disposition(
            _entry(kind="file-path", path="/some/coordinator-content-repo/checkout"),
            attempted_ok=None,
            reason="full-remove mode never deletes <DoE>/coordinator source (PM-gated)",
        )
        report = build_disposition_report([would_reverse, genuinely_deliberate])
        text = render_disposition_report(report, dry_run=True)

        assert "reversed (1):" in text
        assert "deliberately-not-reversed (1):" in text
        assert "gc.autoDetach" in text
        assert "/some/coordinator-content-repo/checkout" in text
        assert would_reverse.disposition != genuinely_deliberate.disposition

    def test_marker_rule_2_override_still_fires_in_preview(self) -> None:
        receipt = InstallReceipt(
            entries=(
                ReceiptEntry(
                    writer_id="w",
                    kind="rc-block",
                    path="~/.ssh/config",
                    begin_marker="# Added by coordinator setup-github-auth-1password",
                    end_marker=ABSENT_ON_LEGACY_INSTALLS,
                ),
            )
        )
        text = render_uninstall_dry_run_report(receipt)
        assert "manual command:" in text


class TestOrchestrateUninstallDryRunWiring:
    @pytest.mark.spawns_process
    @pytest.mark.cadence
    def test_dry_run_with_no_receipt_prints_honest_message_and_mutates_nothing(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        monkeypatch.setattr(uninstall_legs, "_load_install_receipt", lambda: None)
        for leg_name in (
            "uninstall_strip_settings_hooks",
            "uninstall_remove_shim",
            "uninstall_strip_cmd_autorun",
            "uninstall_remove_substrate",
            "uninstall_set_plugin_endstate",
        ):

            def _boom(*a, **kw):
                raise AssertionError("a mutating leg was called during --dry-run")

            monkeypatch.setattr(uninstall_legs, leg_name, _boom)

        rc = orchestrate_uninstall(["--dry-run"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "no install receipt found" in out

    @pytest.mark.spawns_process
    @pytest.mark.cadence
    def test_dry_run_with_populated_receipt_prints_report_and_mutates_nothing(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        receipt = InstallReceipt(
            entries=(ReceiptEntry(writer_id="w", kind="git-config-key", key="gc.autoDetach"),)
        )
        monkeypatch.setattr(uninstall_legs, "_load_install_receipt", lambda: receipt)
        for leg_name in (
            "uninstall_strip_settings_hooks",
            "uninstall_remove_shim",
            "uninstall_strip_cmd_autorun",
            "uninstall_remove_substrate",
            "uninstall_set_plugin_endstate",
        ):

            def _boom(*a, **kw):
                raise AssertionError("a mutating leg was called during --dry-run")

            monkeypatch.setattr(uninstall_legs, leg_name, _boom)

        rc = orchestrate_uninstall(["--dry-run"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "disposition report" in out
        assert "gc.autoDetach" in out


class TestLoadInstallReceiptReadSide:

    def _isolate_settings_home(self, monkeypatch, tmp_path) -> None:
        for var in ("CLAUDE_HOME", "HOME", "USERPROFILE"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
        monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)

    def test_absent_receipt_preserves_honest_unknown(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._isolate_settings_home(monkeypatch, tmp_path)
        assert uninstall_legs._load_install_receipt() is None
        text = render_uninstall_dry_run_report(uninstall_legs._load_install_receipt())
        assert "no install receipt found" in text

    def test_populated_receipt_loads_for_real(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._isolate_settings_home(monkeypatch, tmp_path)
        receipt = InstallReceipt(
            entries=(ReceiptEntry(writer_id="w", kind="git-config-key", key="gc.autoDetach"),),
            reported_writer_ids=frozenset({"w"}),
        )
        persist_receipt(receipt)

        loaded = uninstall_legs._load_install_receipt()
        assert loaded is not None
        assert loaded.reported("w") is True
        assert any(e.key == "gc.autoDetach" for e in loaded.entries)

    def test_malformed_receipt_still_degrades_to_honest_unknown(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._isolate_settings_home(monkeypatch, tmp_path)
        settings_home = tmp_path / ".coordinator-claude-settings"
        settings_home.mkdir(parents=True, exist_ok=True)
        (settings_home / "install-receipt.json").write_text("not json{", encoding="utf-8")

        assert uninstall_legs._load_install_receipt() is None
        text = render_uninstall_dry_run_report(uninstall_legs._load_install_receipt())
        assert "no install receipt found" in text


class TestUnreportedWriterRendersAsCoverageUnknown:

    def test_unreported_writer_is_not_rendered_as_empty_or_nothing_to_remove(self) -> None:
        receipt = InstallReceipt(
            entries=(),
            reported_writer_ids=frozenset(),
            unreported_writer_ids=frozenset({"configure_git"}),
        )
        text = render_uninstall_dry_run_report(receipt)

        assert "no install receipt found" not in text
        assert "configure_git" in text
        assert "did not report" in text
        assert "coverage" in text.lower()

    def test_unreported_writer_lands_in_cannot_reverse_safely_bucket(self) -> None:
        receipt = InstallReceipt(
            entries=(),
            unreported_writer_ids=frozenset({"configure_git"}),
        )
        text = render_uninstall_dry_run_report(receipt)
        assert "cannot-reverse-safely (1):" in text

    def test_three_way_distinguishability_would_reverse_deliberate_unknown(self) -> None:
        would_reverse = classify_entry_disposition(
            _entry(kind="git-config-key", key="gc.autoDetach"),
            attempted_ok=True,
            reason="dry-run preview — a real run would reverse this entry",
        )
        genuinely_deliberate = classify_entry_disposition(
            _entry(kind="file-path", path="/some/coordinator-content-repo/checkout"),
            attempted_ok=None,
            reason="full-remove mode never deletes <DoE>/coordinator source (PM-gated)",
        )
        coverage_unknown = classify_entry_disposition(
            _entry(kind="file-path", path="<writer:configure_git>"),
            attempted_ok=False,
            reason="writer 'configure_git' did not report this run — coverage unknown",
        )
        report = build_disposition_report([would_reverse, genuinely_deliberate, coverage_unknown])
        text = render_disposition_report(report, dry_run=True)

        assert "reversed (1):" in text
        assert "deliberately-not-reversed (1):" in text
        assert "cannot-reverse-safely (1):" in text
        assert "gc.autoDetach" in text
        assert "/some/coordinator-content-repo/checkout" in text
        assert "configure_git" in text
        dispositions = {
            would_reverse.disposition,
            genuinely_deliberate.disposition,
            coverage_unknown.disposition,
        }
        assert len(dispositions) == 3

    def test_unreported_writer_placeholder_carries_synthetic_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _entry(kind="file-path", path="<writer:configure_git>").synthetic is False

        seen_entries = []
        real_classify = uninstall_legs.classify_entry_disposition

        def _spy(entry, **kwargs):
            seen_entries.append(entry)
            return real_classify(entry, **kwargs)

        monkeypatch.setattr(uninstall_legs, "classify_entry_disposition", _spy)

        receipt = InstallReceipt(
            entries=(),
            unreported_writer_ids=frozenset({"configure_git"}),
        )
        render_uninstall_dry_run_report(receipt)

        placeholder_entries = [e for e in seen_entries if e.path == "<writer:configure_git>"]
        assert len(placeholder_entries) == 1
        assert placeholder_entries[0].synthetic is True

    def test_unreported_writer_alongside_reported_entries_both_appear(self) -> None:
        receipt = InstallReceipt(
            entries=(ReceiptEntry(writer_id="reported_writer", kind="git-config-key", key="gc.autoDetach"),),
            reported_writer_ids=frozenset({"reported_writer"}),
            unreported_writer_ids=frozenset({"unreported_writer"}),
        )
        text = render_uninstall_dry_run_report(receipt)

        assert "reversed (1):" in text
        assert "would reverse" in text
        assert "gc.autoDetach" in text
        assert "cannot-reverse-safely (1):" in text
        assert "unreported_writer" in text
        assert "did not report" in text


# Derived from the production declaration, never restated. A local copy would
# let a reorder of configure_git._SETTINGS silently change the leg's unset
# order while every test below stayed green -- and that order is the whole
# safety property (see test_declaration_order_is_the_safe_unset_order).
HELP_BROWSER_SETTINGS = tuple(
    s for s in configure_git._SETTINGS if s.unset_group == "help-browser"
)


def test_declaration_order_is_the_safe_unset_order() -> None:
    """The leg walks `_SETTINGS` in declaration order, so that order IS the
    degradation ladder: unsetting `web.browser` before `browser.noop.cmd`
    is what keeps `web.browser=noop` from ever outliving the command it
    names. Pinned here because reordering `_SETTINGS` is an innocuous-looking
    edit that would silently reintroduce the stranded state."""
    assert [s.key for s in HELP_BROWSER_SETTINGS] == [
        "help.format",
        "web.browser",
        "browser.noop.cmd",
    ]


class _FakeGitStore:

    def __init__(self, initial) -> None:
        self._store = dict(initial)
        self.get_calls = []
        self.unset_calls = []
        self.fail_on_key = None

    def get(self, scope, key):
        scope = tuple(scope)
        self.get_calls.append((scope, key))
        return self._store.get((scope, key))

    def unset(self, scope, key) -> int:
        scope = tuple(scope)
        self.unset_calls.append((scope, key))
        if self.fail_on_key == key:
            return 1
        if (scope, key) not in self._store:
            return 5
        del self._store[(scope, key)]
        return 0


def _fully_configured_store() -> _FakeGitStore:
    return _FakeGitStore(
        {
            (("--global",), "help.format"): "web",
            (("--global",), "web.browser"): "noop",
            (("--global",), "browser.noop.cmd"): "echo not-opening-browser-for:",
        }
    )


class TestUninstallReverseGitConfigGroup:
    def test_all_three_reversed_in_declared_order(self) -> None:
        store = _fully_configured_store()
        records = uninstall_reverse_git_config_group(
            "help-browser",
            settings=HELP_BROWSER_SETTINGS,
            config_get=store.get,
            config_unset=store.unset,
        )
        assert [r.entry.key for r in records] == [
            "help.format",
            "web.browser",
            "browser.noop.cmd",
        ]
        assert all(r.disposition == DISPOSITION_REVERSED for r in records)
        assert store.unset_calls == [
            (("--global",), "help.format"),
            (("--global",), "web.browser"),
            (("--global",), "browser.noop.cmd"),
        ]

    def test_scope_flag_omitted_run_never_classifies_as_reversed(self) -> None:
        calls = []

        def spy_unset(scope, key) -> int:
            calls.append(tuple(scope))
            return 5

        def matching_get(scope, key) -> str:
            setting = next(s for s in HELP_BROWSER_SETTINGS if s.key == key)
            return setting.value

        records = uninstall_reverse_git_config_group(
            "help-browser",
            settings=HELP_BROWSER_SETTINGS,
            config_get=matching_get,
            config_unset=spy_unset,
        )

        assert calls, "config_unset was never called"
        assert all(scope == ("--global",) for scope in calls), (
            "a reversal run must never omit the declared scope flag -- an "
            f"omitted-scope call would default to LOCAL, not the declared "
            f"scope; observed calls: {calls}"
        )
        assert all(r.disposition == DISPOSITION_REVERSED for r in records)

    def test_no_prefix_strands_web_browser_without_noop_cmd(self) -> None:
        for prefix_len in range(0, len(HELP_BROWSER_SETTINGS) + 1):
            store = _fully_configured_store()
            for setting in HELP_BROWSER_SETTINGS[:prefix_len]:
                store.unset(("--global",), setting.key)

            web_browser_set = store.get(("--global",), "web.browser") == "noop"
            noop_cmd_set = store.get(("--global",), "browser.noop.cmd") is not None

            assert not (web_browser_set and not noop_cmd_set), (
                f"prefix_len={prefix_len} left web.browser=noop stranded "
                "without browser.noop.cmd -- git would print 'unknown "
                "browser' and open the default browser"
            )

    def test_exit_5_in_declared_scope_is_success(self) -> None:
        store = _FakeGitStore(
            {
                (("--global",), "browser.noop.cmd"): "echo not-opening-browser-for:",
            }
        )
        records = uninstall_reverse_git_config_group(
            "help-browser",
            settings=(HELP_BROWSER_SETTINGS[1],),
            config_get=lambda scope, key: "noop",
            config_unset=store.unset,
        )
        assert len(records) == 1
        assert records[0].disposition == DISPOSITION_REVERSED
        assert records[0].disposition != DISPOSITION_CANNOT_SAFELY

    def test_mid_group_failure_aborts_remainder_as_cannot_reverse_safely(self) -> None:
        store = _fully_configured_store()
        store.fail_on_key = "web.browser"
        records = uninstall_reverse_git_config_group(
            "help-browser",
            settings=HELP_BROWSER_SETTINGS,
            config_get=store.get,
            config_unset=store.unset,
        )
        assert records[0].disposition == DISPOSITION_REVERSED
        assert records[1].disposition == DISPOSITION_CANNOT_SAFELY
        assert records[2].disposition == DISPOSITION_CANNOT_SAFELY
        assert records[2].manual_command is not None
        assert (("--global",), "browser.noop.cmd") not in store.unset_calls

    def test_value_match_skip_does_not_abort_group(self) -> None:
        store = _fully_configured_store()
        store._store[(("--global",), "web.browser")] = "firefox"
        records = uninstall_reverse_git_config_group(
            "help-browser",
            settings=HELP_BROWSER_SETTINGS,
            config_get=store.get,
            config_unset=store.unset,
        )
        assert records[0].disposition == DISPOSITION_REVERSED
        assert records[1].disposition == DISPOSITION_DELIBERATE
        assert records[2].disposition == DISPOSITION_REVERSED
        assert (("--global",), "browser.noop.cmd") in store.unset_calls

    def test_assert_total_coverage_holds_with_group_bearing_entries(self) -> None:
        store = _fully_configured_store()
        store.fail_on_key = "web.browser"
        records = uninstall_reverse_git_config_group(
            "help-browser",
            settings=HELP_BROWSER_SETTINGS,
            config_get=store.get,
            config_unset=store.unset,
        )
        report = build_disposition_report(records)
        assert len(report.records) == 3
        report.assert_total_coverage()


class TestUninstallStripCmdAutorunLeg:

    def test_success_returns_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import coordinator_core.ops.cmd_autorun_guard as cmd_autorun_guard

        monkeypatch.setattr(
            cmd_autorun_guard,
            "strip_cmd_autorun_guard",
            lambda check_only=False: {"classification": "covered", "modified": True, "would_modify": False},
        )
        assert uninstall_legs.uninstall_strip_cmd_autorun() is True

    def test_absent_autorun_is_a_clean_noop_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import coordinator_core.ops.cmd_autorun_guard as cmd_autorun_guard

        monkeypatch.setattr(
            cmd_autorun_guard,
            "strip_cmd_autorun_guard",
            lambda check_only=False: {"classification": "uncovered", "modified": False, "would_modify": False},
        )
        assert uninstall_legs.uninstall_strip_cmd_autorun() is True

    def test_foreign_autorun_is_a_clean_noop_success_and_not_clobbered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import coordinator_core.ops.cmd_autorun_guard as cmd_autorun_guard

        calls = []

        def _fake_strip(check_only: bool = False):
            calls.append(check_only)
            return {"classification": "foreign_present", "modified": False, "would_modify": False}

        monkeypatch.setattr(cmd_autorun_guard, "strip_cmd_autorun_guard", _fake_strip)
        assert uninstall_legs.uninstall_strip_cmd_autorun() is True
        assert calls == [False]

    def test_non_windows_is_a_clean_noop_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import coordinator_core.ops.cmd_autorun_guard as cmd_autorun_guard

        monkeypatch.setattr(
            cmd_autorun_guard,
            "strip_cmd_autorun_guard",
            lambda check_only=False: {"classification": "not_windows", "modified": False, "would_modify": False},
        )
        assert uninstall_legs.uninstall_strip_cmd_autorun() is True

    def test_unexpected_registry_error_fails_loud(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        import coordinator_core.ops.cmd_autorun_guard as cmd_autorun_guard

        def _boom(check_only: bool = False):
            raise OSError("registry access denied")

        monkeypatch.setattr(cmd_autorun_guard, "strip_cmd_autorun_guard", _boom)
        assert uninstall_legs.uninstall_strip_cmd_autorun() is False
        assert "failed to strip cmd.exe AutoRun guard" in capsys.readouterr().err


class TestOrchestrateUninstallCmdAutorunComposition:

    def _stub_other_legs_ok(self, monkeypatch) -> None:
        monkeypatch.setattr(uninstall_legs, "uninstall_strip_settings_hooks", lambda *a, **kw: True)
        monkeypatch.setattr(uninstall_legs, "uninstall_remove_shim", lambda *a, **kw: True)
        monkeypatch.setattr(uninstall_legs, "uninstall_strip_host_sampler_task", lambda *a, **kw: True)
        monkeypatch.setattr(uninstall_legs, "uninstall_remove_substrate", lambda *a, **kw: True)
        monkeypatch.setattr(uninstall_legs, "uninstall_set_plugin_endstate", lambda *a, **kw: True)

    @pytest.mark.spawns_process
    @pytest.mark.cadence
    def test_autorun_leg_runs_between_remove_shim_and_remove_substrate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        order = []
        self._stub_other_legs_ok(monkeypatch)
        monkeypatch.setattr(
            uninstall_legs,
            "uninstall_strip_settings_hooks",
            lambda *a, **kw: (order.append("strip-settings-hooks"), True)[1],
        )
        monkeypatch.setattr(
            uninstall_legs, "uninstall_remove_shim", lambda *a, **kw: (order.append("remove-shim"), True)[1]
        )
        monkeypatch.setattr(
            uninstall_legs,
            "uninstall_strip_cmd_autorun",
            lambda *a, **kw: (order.append("strip-cmd-autorun"), True)[1],
        )
        monkeypatch.setattr(
            uninstall_legs,
            "uninstall_strip_host_sampler_task",
            lambda *a, **kw: (order.append("strip-host-sampler-task"), True)[1],
        )
        monkeypatch.setattr(
            uninstall_legs,
            "uninstall_remove_substrate",
            lambda *a, **kw: (order.append("remove-substrate"), True)[1],
        )
        monkeypatch.setattr(
            uninstall_legs,
            "uninstall_set_plugin_endstate",
            lambda *a, **kw: (order.append("set-plugin-endstate"), True)[1],
        )

        rc = uninstall_legs.orchestrate_uninstall([])
        assert rc == 0
        assert order == [
            "strip-settings-hooks",
            "remove-shim",
            "strip-cmd-autorun",
            "strip-host-sampler-task",
            "remove-substrate",
            "set-plugin-endstate",
        ]

    @pytest.mark.spawns_process
    @pytest.mark.cadence
    def test_autorun_leg_failure_fails_loud_and_stops_sequencing(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self._stub_other_legs_ok(monkeypatch)
        monkeypatch.setattr(uninstall_legs, "uninstall_strip_cmd_autorun", lambda *a, **kw: False)

        def _boom(*a, **kw):
            raise AssertionError("sequencing continued past a failed leg")

        monkeypatch.setattr(uninstall_legs, "uninstall_remove_substrate", _boom)
        monkeypatch.setattr(uninstall_legs, "uninstall_set_plugin_endstate", _boom)

        rc = uninstall_legs.orchestrate_uninstall([])
        assert rc == 1
        err = capsys.readouterr().err
        assert "FAILED at surface: cmd.exe AutoRun guard" in err

    @pytest.mark.spawns_process
    @pytest.mark.cadence
    def test_dry_run_never_calls_the_autorun_leg(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.setattr(uninstall_legs, "_load_install_receipt", lambda: None)

        def _boom(*a, **kw):
            raise AssertionError("strip-cmd-autorun leg called during --dry-run")

        monkeypatch.setattr(uninstall_legs, "uninstall_strip_cmd_autorun", _boom)
        rc = uninstall_legs.orchestrate_uninstall(["--dry-run"])
        assert rc == 0
