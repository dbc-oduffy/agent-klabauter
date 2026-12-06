from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.complete

from coordinator_core import merge_assemble
from coordinator_core.merge_assemble import apply as merge_apply


class TestComputeBranchState:
    def test_clean_when_zero_ahead_and_behind(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            merge_assemble,
            "_run_git",
            lambda args, cwd, **_kw: SimpleNamespace(returncode=0, stdout="0\t0\n", stderr=""),
        )
        assert merge_assemble.compute_branch_state(tmp_path) == merge_assemble.BRANCH_STATE_CLEAN

    def test_needs_recovery_when_behind(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            merge_assemble,
            "_run_git",
            lambda args, cwd, **_kw: SimpleNamespace(returncode=0, stdout="3\t1\n", stderr=""),
        )
        assert (
            merge_assemble.compute_branch_state(tmp_path)
            == merge_assemble.BRANCH_STATE_NEEDS_RECOVERY
        )

    def test_diverged_when_ahead_only(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            merge_assemble,
            "_run_git",
            lambda args, cwd, **_kw: SimpleNamespace(returncode=0, stdout="0\t2\n", stderr=""),
        )
        assert (
            merge_assemble.compute_branch_state(tmp_path) == merge_assemble.BRANCH_STATE_DIVERGED
        )

    def test_git_failure_falls_back_to_diverged(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            merge_assemble,
            "_run_git",
            lambda args, cwd, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="no origin/main"),
        )
        assert (
            merge_assemble.compute_branch_state(tmp_path) == merge_assemble.BRANCH_STATE_DIVERGED
        )


class TestComputeVersionBumpProposal:
    def test_proposes_patch_bump_from_latest_tag(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            merge_assemble,
            "_run_git",
            lambda args, cwd, **_kw: SimpleNamespace(returncode=0, stdout="v1.2.3\nv1.2.2\n", stderr=""),
        )
        result = merge_assemble.compute_version_bump_proposal(tmp_path)
        assert result == {"current": "v1.2.3", "proposed": "v1.2.4", "bump": "patch"}

    def test_no_existing_tag_returns_none_proposal(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            merge_assemble,
            "_run_git",
            lambda args, cwd, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
        result = merge_assemble.compute_version_bump_proposal(tmp_path)
        assert result == {"current": None, "proposed": None, "bump": "patch"}


class TestProposalReadsOrigin:
    def _stub(self, monkeypatch, local, remote_refs):
        def _fake(args, cwd, **_kw):
            if args[0] == "tag":
                return SimpleNamespace(returncode=0, stdout=local, stderr="")
            assert args == ["ls-remote", "--tags", "origin"]
            return SimpleNamespace(returncode=0, stdout=remote_refs, stderr="")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake)

    def test_skips_tag_taken_on_origin_but_not_fetched(self, tmp_path, monkeypatch):
        self._stub(monkeypatch, "v0.6.8\n", "a\trefs/tags/v0.6.9\nb\trefs/tags/v0.6.9^{}\n")
        assert merge_assemble.compute_version_bump_proposal(tmp_path)["proposed"] == "v0.6.10"

    def test_gap_yields_the_free_slot(self, tmp_path, monkeypatch):
        self._stub(
            monkeypatch, "v0.6.8\n", "a\trefs/tags/v0.6.9\nb\trefs/tags/v0.6.11\n"
        )
        assert merge_assemble.compute_version_bump_proposal(tmp_path)["proposed"] == "v0.6.10"

    def test_unreachable_origin_falls_back_to_local(self, tmp_path, monkeypatch):
        def _fake(args, cwd, **_kw):
            if args[0] == "tag":
                return SimpleNamespace(returncode=0, stdout="v1.2.3\n", stderr="")
            return SimpleNamespace(returncode=128, stdout="", stderr="no remote")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake)
        assert merge_assemble.compute_version_bump_proposal(tmp_path)["proposed"] == "v1.2.4"


class TestBrief:
    def _stub_git(self, monkeypatch, *, rev_list_out="0\t1\n", tag_out="v1.0.0\n"):
        def _fake_run_git(args, cwd, **_kw):
            if args[0] == "rev-list":
                return SimpleNamespace(returncode=0, stdout=rev_list_out, stderr="")
            if args[0] == "tag":
                return SimpleNamespace(returncode=0, stdout=tag_out, stderr="")
            if args[0] == "ls-remote":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake_run_git)

    def test_transport_fail_when_no_repo_root_resolvable(self, monkeypatch):
        monkeypatch.setattr(merge_assemble, "resolve_repo_root", lambda: None)
        result = merge_assemble.brief()
        assert result.exit_code == merge_assemble.EXIT_TRANSPORT_FAIL
        assert "error" in result.decision_object

    def test_decision_object_shape(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        result = merge_assemble.brief(repo_root=tmp_path)
        assert result.exit_code == merge_assemble.EXIT_OK
        do = result.decision_object
        assert set(do.keys()) == {
            "artifact",
            "preflight",
            "gates",
            "directives",
            "judgment_points",
            "decisions",
            "narration",
            "next_move",
        }
        assert do["artifact"]["branch_state"] == merge_assemble.BRANCH_STATE_DIVERGED
        assert do["artifact"]["release_tag_cut"] == "v1.0.1"
        assert do["gates"] == merge_assemble.build_gate_verdicts_scaffold()

    def _write_node_gate_entrypoint(self, repo_root):
        entrypoint = merge_assemble.node_ceremony_gate_entrypoint(repo_root)
        entrypoint.parent.mkdir(parents=True, exist_ok=True)
        entrypoint.write_text("// stub run.js\n", encoding="utf-8")
        return entrypoint

    def test_node_ceremony_gate_is_first_directive(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        self._write_node_gate_entrypoint(tmp_path)
        do = merge_assemble.brief(repo_root=tmp_path).decision_object
        assert do["directives"][0]["id"] == "d0"
        assert do["directives"][0]["cli"] == "node-ceremony-gate"
        assert do["directives"][0]["depends_on"] is None
        assert do["directives"][0]["already_satisfied"] is False
        assert "skipped_reason" not in do["directives"][0]

    def test_node_ceremony_gate_is_never_pre_satisfied_when_the_suite_is_absent(
        self, tmp_path, monkeypatch
    ):
        # An absent runner must not silently satisfy the gate.
        self._stub_git(monkeypatch)
        assert not merge_assemble.node_ceremony_gate_entrypoint(tmp_path).exists()
        gate = merge_assemble.brief(repo_root=tmp_path).decision_object["directives"][0]
        assert gate["id"] == "d0"
        assert gate["already_satisfied"] is False
        assert "skipped_reason" not in gate

    def test_node_ceremony_gate_is_never_pre_satisfied_by_a_directory_at_the_entrypoint(
        self, tmp_path, monkeypatch
    ):
        self._stub_git(monkeypatch)
        merge_assemble.node_ceremony_gate_entrypoint(tmp_path).mkdir(parents=True)
        gate = merge_assemble.brief(repo_root=tmp_path).decision_object["directives"][0]
        assert gate["already_satisfied"] is False

    def test_every_directive_cli_is_in_the_expected_closed_set(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        do = merge_assemble.brief(repo_root=tmp_path).decision_object
        expected_clis = {
            "node-ceremony-gate",
            "merge-recovery-and-tag-cut",
            "merge-gate-and-pr",
            "portability-sweep",
            "check-no-illegal-paths",
            "orphan-branch-sweep",
            "tier-u-grant",
        }
        assert {d["cli"] for d in do["directives"]} == expected_clis

    def test_judgment_points_all_carry_recommendation_none(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        do = merge_assemble.brief(repo_root=tmp_path).decision_object
        jp_ids = {jp["id"] for jp in do["judgment_points"]}
        assert jp_ids == {
            "ship_verdict",
            "version_bump_final",
            "portability_disposition",
            "ci_failure_interpretation",
            "merge_conflict_resolution",
        }
        assert all(jp["recommendation"] is None for jp in do["judgment_points"])

    def test_grant_handback_is_deferred_past_apply_not_dispatched(self, tmp_path, monkeypatch):
        # The grant authorizes the pre-merge suite, which runs after apply
        # returns; a dispatched handback revokes it before that suite can use it.
        self._stub_git(monkeypatch)
        directives = merge_assemble.brief(repo_root=tmp_path).decision_object["directives"]
        by_id = {d["id"]: d for d in directives}
        write, handback = by_id["d_grant_write"], by_id["d_grant_handback"]
        assert write["already_satisfied"] is False
        assert handback["already_satisfied"] is True
        assert "revoke --only-ceremony merging-to-main" in handback["skipped_reason"]

    def test_directives_are_well_formed_for_apply_base_ordering(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        do = merge_assemble.brief(repo_root=tmp_path).decision_object
        directive_ids = {d["id"] for d in do["directives"]}
        for d in do["directives"]:
            for dep in d.get("depends_on") or []:
                if dep.startswith("d") and dep[1:].isdigit():
                    assert dep in directive_ids


class TestVersionBumpOverride:
    def _stub_git(self, monkeypatch, *, rev_list_out="0\t1\n", tag_out="v1.0.0\n"):
        def _fake_run_git(args, cwd, **_kw):
            if args[0] == "rev-list":
                return SimpleNamespace(returncode=0, stdout=rev_list_out, stderr="")
            if args[0] == "tag":
                return SimpleNamespace(returncode=0, stdout=tag_out, stderr="")
            if args[0] == "ls-remote":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake_run_git)

    def test_default_no_decisions_still_cuts_the_proposed_patch_tag(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        do = merge_assemble.brief(repo_root=tmp_path).decision_object
        assert do["artifact"]["release_tag_cut"] == "v1.0.1"
        d2 = next(d for d in do["directives"] if d["id"] == "d2")
        assert d2["args"] == ["plan-tag", "v1.0.1"]

    def test_confirmed_disposition_still_cuts_the_proposed_patch_tag(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        decisions = {"version_bump_final": {"disposition": "confirmed"}}
        do = merge_assemble.brief(repo_root=tmp_path, decisions=decisions).decision_object
        assert do["artifact"]["release_tag_cut"] == "v1.0.1"
        d2 = next(d for d in do["directives"] if d["id"] == "d2")
        assert d2["args"] == ["plan-tag", "v1.0.1"]

    def test_override_with_explicit_version_wins_over_proposal(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        decisions = {
            "version_bump_final": {"disposition": "override", "value": "v0.16.0"}
        }
        result = merge_assemble.brief(repo_root=tmp_path, decisions=decisions)
        assert result.exit_code == merge_assemble.EXIT_OK
        do = result.decision_object
        assert do["artifact"]["release_tag_cut"] == "v0.16.0"
        assert do["artifact"]["version_bump"]["override"] == "v0.16.0"
        assert do["artifact"]["version_bump"]["proposed"] == "v1.0.1"
        d2 = next(d for d in do["directives"] if d["id"] == "d2")
        assert d2["args"] == ["plan-tag", "v0.16.0"]

    def test_bare_string_decisions_entry_normalizes_to_override(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        decisions = {"version_bump_final": "v0.16.0"}
        do = merge_assemble.brief(repo_root=tmp_path, decisions=decisions).decision_object
        assert do["artifact"]["release_tag_cut"] == "v0.16.0"
        assert do["decisions"]["version_bump_final"] == {
            "disposition": "override",
            "value": "v0.16.0",
        }
        d2 = next(d for d in do["directives"] if d["id"] == "d2")
        assert d2["args"] == ["plan-tag", "v0.16.0"]

    @pytest.mark.parametrize(
        "bad_value",
        [
            "0.16",
            "vX.Y.Z",
            "",
            "v1.2.3.4",
            "v١.٢.٣",
            "v1.2. 3",
            " v1.2.3",
            "v1.2.3 ",
        ],
    )
    def test_malformed_override_fails_loud(self, tmp_path, monkeypatch, bad_value):
        self._stub_git(monkeypatch)
        decisions = {
            "version_bump_final": {"disposition": "override", "value": bad_value}
        }
        result = merge_assemble.brief(repo_root=tmp_path, decisions=decisions)
        assert result.exit_code != merge_assemble.EXIT_OK
        assert "error" in result.decision_object

    def test_leading_zeros_in_override_are_normalized_not_passed_verbatim(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        decisions = {
            "version_bump_final": {"disposition": "override", "value": "v01.02.03"}
        }
        do = merge_assemble.brief(repo_root=tmp_path, decisions=decisions).decision_object
        assert do["artifact"]["release_tag_cut"] == "v1.2.3"
        d2 = next(d for d in do["directives"] if d["id"] == "d2")
        assert d2["args"] == ["plan-tag", "v1.2.3"]

    @pytest.mark.parametrize(
        "bad_entry",
        [
            {"disposition": "override"},
            {"disposition": "override", "value": 123},
            {"disposition": "override", "value": ["v1.0.0"]},
        ],
    )
    def test_malformed_override_shape_fails_loud(self, tmp_path, monkeypatch, bad_entry):
        self._stub_git(monkeypatch)
        decisions = {"version_bump_final": bad_entry}
        result = merge_assemble.brief(repo_root=tmp_path, decisions=decisions)
        assert result.exit_code != merge_assemble.EXIT_OK
        assert "error" in result.decision_object

    def test_confirmed_disposition_with_stray_value_key_is_inert(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        decisions = {
            "version_bump_final": {"disposition": "confirmed", "value": "v9.9.9"}
        }
        do = merge_assemble.brief(repo_root=tmp_path, decisions=decisions).decision_object
        assert do["artifact"]["release_tag_cut"] == "v1.0.1"
        d2 = next(d for d in do["directives"] if d["id"] == "d2")
        assert d2["args"] == ["plan-tag", "v1.0.1"]

    def test_malformed_override_via_apply_does_not_fire_d2(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "test-session")
        self._stub_git(monkeypatch)
        decisions = {"version_bump_final": "not-a-version"}
        exit_code, report = merge_apply.apply(
            repo_root=tmp_path, decisions=decisions, force=True
        )
        assert exit_code == merge_apply.APPLY_EXIT_TRANSPORT_FAIL
        assert "d2" not in report.get("landed", [])

    def test_override_respects_a_non_default_tag_prefix(self, tmp_path, monkeypatch):
        def _fake_run_git(args, cwd, **_kw):
            if args[0] == "rev-list":
                return SimpleNamespace(returncode=0, stdout="0\t1\n", stderr="")
            if args[0] == "tag":
                return SimpleNamespace(returncode=0, stdout="rel-v1.0.0\n", stderr="")
            if args[0] == "ls-remote":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake_run_git)
        decisions = {
            "version_bump_final": {"disposition": "override", "value": "rel-v2.5.0"}
        }
        do = merge_assemble.brief(
            repo_root=tmp_path, decisions=decisions, tag_prefix="rel-"
        ).decision_object
        assert do["artifact"]["release_tag_cut"] == "rel-v2.5.0"
        d2 = next(d for d in do["directives"] if d["id"] == "d2")
        assert d2["args"] == ["plan-tag", "rel-v2.5.0"]

        bad_decisions = {
            "version_bump_final": {"disposition": "override", "value": "v2.5.0"}
        }
        bad_result = merge_assemble.brief(
            repo_root=tmp_path, decisions=bad_decisions, tag_prefix="rel-"
        )
        assert bad_result.exit_code != merge_assemble.EXIT_OK


class TestVersionBumpDecline:
    def _stub_git(self, monkeypatch, *, rev_list_out="0\t1\n", tag_out="v1.0.0\n"):
        def _fake_run_git(args, cwd, **_kw):
            if args[0] == "rev-list":
                return SimpleNamespace(returncode=0, stdout=rev_list_out, stderr="")
            if args[0] == "tag":
                return SimpleNamespace(returncode=0, stdout=tag_out, stderr="")
            if args[0] == "ls-remote":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake_run_git)

    def test_decline_disposition_leaves_release_tag_cut_null(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        decisions = {"version_bump_final": {"disposition": "decline"}}
        do = merge_assemble.brief(repo_root=tmp_path, decisions=decisions).decision_object
        assert do["artifact"]["release_tag_cut"] is None

    def _stub_all_handlers(self, monkeypatch):
        for name in merge_apply._CLI_DISPATCH:
            monkeypatch.setitem(
                merge_apply._CLI_DISPATCH, name, lambda args, repo_root, _n=name: {"cli": _n}
            )

    def test_declined_run_halts_without_d2_and_reports_declined(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "test-session")
        self._stub_git(monkeypatch)
        self._stub_all_handlers(monkeypatch)
        decisions = {"version_bump_final": {"disposition": "decline"}}
        exit_code, report = merge_apply.apply(repo_root=tmp_path, decisions=decisions, force=True)
        assert exit_code == merge_apply.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert report.get("release_tag_cut") is None
        assert "version_bump_final" in report.get("declined_judgment_points", [])
        assert "version_bump_final" not in report.get("unresolved_judgment_points", [])
        # ship_verdict was never answered at all — it stays UNANSWERED, not
        # conflated with the declined point.
        assert "ship_verdict" in report.get("unresolved_judgment_points", [])

    def test_apply_never_dispatches_cut_tag_before_merge(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "test-session")
        self._stub_git(monkeypatch)
        calls = []
        for name in merge_apply._CLI_DISPATCH:
            monkeypatch.setitem(
                merge_apply._CLI_DISPATCH,
                name,
                lambda args, repo_root, _n=name: calls.append((_n, list(args))) or {"cli": _n},
            )
        decisions = {
            "version_bump_final": {"disposition": "confirmed"},
            "ship_verdict": {"disposition": "ship"},
        }
        merge_apply.apply(repo_root=tmp_path, decisions=decisions, force=True)
        assert not [c for c in calls if c[1][:1] == ["cut-tag"]]
        do = merge_assemble.brief(repo_root=tmp_path, decisions=decisions).decision_object
        d2 = next(d for d in do["directives"] if d["id"] == "d2")
        assert d2["args"][0] == "plan-tag"
        assert merge_apply._dispatch_merge_recovery_and_tag_cut(
            d2["args"], tmp_path
        ) == {"tag_planned": d2["args"][1], "cut": False}

    def _apply_recording(self, tmp_path, monkeypatch, decisions):
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "test-session")
        self._stub_git(monkeypatch)
        calls = []
        for name in merge_apply._CLI_DISPATCH:
            monkeypatch.setitem(
                merge_apply._CLI_DISPATCH,
                name,
                lambda args, repo_root, _n=name: calls.append((_n, list(args))) or {"cli": _n},
            )
        exit_code, report = merge_apply.apply(repo_root=tmp_path, decisions=decisions, force=True)
        return exit_code, report, calls

    def test_version_bump_final_absent_refuses_pr_body(self, tmp_path, monkeypatch):
        decisions = {"ship_verdict": {"disposition": "ship"}}
        exit_code, report, calls = self._apply_recording(tmp_path, monkeypatch, decisions)
        assert exit_code == merge_apply.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert "d4" not in report["landed"]
        assert "d2" not in report["landed"]
        assert not [c for c in calls if c[0] == "merge-gate-and-pr"]
        assert "version_bump_final" in report["unresolved_judgment_points"]

    def test_declined_version_bump_still_composes_pr_body(self, tmp_path, monkeypatch):
        decisions = {
            "ship_verdict": {"disposition": "ship"},
            "version_bump_final": {"disposition": "decline"},
        }
        _exit, report, _calls = self._apply_recording(tmp_path, monkeypatch, decisions)
        assert "d4" in report["landed"]
        assert "d2" not in report["landed"]
        assert "version_bump_final" in report["declined_judgment_points"]

    def test_confirmed_version_bump_lands_tag_plan_and_pr_body(self, tmp_path, monkeypatch):
        decisions = {
            "ship_verdict": {"disposition": "ship"},
            "version_bump_final": {"disposition": "confirmed"},
        }
        _exit, report, _calls = self._apply_recording(tmp_path, monkeypatch, decisions)
        assert "d2" in report["landed"]
        assert "d4" in report["landed"]

    def test_bare_string_decline_normalizes_to_disposition_not_override(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        decisions = {"version_bump_final": "decline"}
        result = merge_assemble.brief(repo_root=tmp_path, decisions=decisions)
        do = result.decision_object
        assert do["decisions"]["version_bump_final"] == {"disposition": "decline"}
        assert do["artifact"]["release_tag_cut"] is None
        assert result.exit_code == merge_assemble.EXIT_OK
        assert "error" not in do

    def test_bare_decline_tuple_matches_declared_non_version_dispositions(self):
        # `_VERSION_BUMP_FINAL_BARE_
        # DECLINE` against the point's own declared dispositions so a fourth
        # non-d2-resolving disposition added to `version_bump_final` and
        # forgotten here fails loud, instead of quietly falling through to
        # the override path and being misdiagnosed as a bad tag shape.
        judgment_points = merge_assemble.build_judgment_points()
        point = next(jp for jp in judgment_points if jp["id"] == "version_bump_final")
        non_version_values = {
            d["value"] for d in point["dispositions"] if "d2" not in (d.get("resolves") or [])
        }
        assert non_version_values == set(merge_assemble._VERSION_BUMP_FINAL_BARE_DECLINE)


class TestVersionBumpPatchMinor:
    def _stub_git(self, monkeypatch, *, tag_out="v1.2.3\nv1.2.2\n", remote=""):
        def _fake_run_git(args, cwd, **_kw):
            if args[0] == "rev-list":
                return SimpleNamespace(returncode=0, stdout="0\t1\n", stderr="")
            if args[0] == "tag":
                return SimpleNamespace(returncode=0, stdout=tag_out, stderr="")
            if args[0] == "ls-remote":
                return SimpleNamespace(returncode=0, stdout=remote, stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake_run_git)

    @pytest.mark.parametrize("shape", ["mapping", "bare"])
    @pytest.mark.parametrize(
        "disposition, expected", [("minor", "v1.3.0"), ("patch", "v1.2.4")]
    )
    def test_patch_and_minor_cut_the_next_tag(
        self, tmp_path, monkeypatch, shape, disposition, expected
    ):
        self._stub_git(monkeypatch)
        entry = {"disposition": disposition} if shape == "mapping" else disposition
        result = merge_assemble.brief(
            repo_root=tmp_path, decisions={"version_bump_final": entry}
        )
        assert result.exit_code == merge_assemble.EXIT_OK
        do = result.decision_object
        assert do["artifact"]["release_tag_cut"] == expected
        assert do["decisions"]["version_bump_final"] == {"disposition": disposition}
        d2 = next(d for d in do["directives"] if d["id"] == "d2")
        assert d2["args"] == ["plan-tag", expected]

    def test_patch_skips_a_tag_taken_on_origin(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch, remote="a\trefs/tags/v1.2.4\n")
        decisions = {"version_bump_final": "patch"}
        do = merge_assemble.brief(repo_root=tmp_path, decisions=decisions).decision_object
        assert do["artifact"]["release_tag_cut"] == "v1.2.5"

    def test_minor_ignores_a_declared_version_the_proposal_would_prefer(
        self, tmp_path, monkeypatch
    ):
        self._stub_git(monkeypatch)
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "9.0.0"\n')
        do = merge_assemble.brief(
            repo_root=tmp_path, decisions={"version_bump_final": "patch"}
        ).decision_object
        assert do["artifact"]["version_bump"]["proposed"] == "v9.0.0"
        assert do["artifact"]["release_tag_cut"] == "v1.2.4"

    def test_minor_with_the_minor_tag_taken_names_the_reason_and_cuts_nothing(
        self, tmp_path, monkeypatch
    ):
        self._stub_git(monkeypatch, remote="a\trefs/tags/v1.3.0\n")
        result = merge_assemble.brief(
            repo_root=tmp_path, decisions={"version_bump_final": "minor"}
        )
        assert result.exit_code == merge_assemble.EXIT_BUSINESS_FAIL
        assert "v1.3.0" in result.decision_object["error"]
        assert "already taken" in result.decision_object["error"]
        assert "artifact" not in result.decision_object

    @pytest.mark.parametrize("disposition", ["patch", "minor"])
    def test_no_latest_tag_names_the_reason_and_cuts_nothing(
        self, tmp_path, monkeypatch, disposition
    ):
        self._stub_git(monkeypatch, tag_out="")
        result = merge_assemble.brief(
            repo_root=tmp_path, decisions={"version_bump_final": disposition}
        )
        assert result.exit_code == merge_assemble.EXIT_BUSINESS_FAIL
        assert "none exists" in result.decision_object["error"]
        assert "artifact" not in result.decision_object

    @pytest.mark.parametrize("entry", [{"disposition": "major"}, {"value": "v2.0.0"}])
    def test_unknown_disposition_names_every_accepted_value(self, tmp_path, monkeypatch, entry):
        self._stub_git(monkeypatch)
        result = merge_assemble.brief(
            repo_root=tmp_path, decisions={"version_bump_final": entry}
        )
        assert result.exit_code == merge_assemble.EXIT_BUSINESS_FAIL
        error = result.decision_object["error"]
        for accepted in merge_assemble.VERSION_BUMP_FINAL_DISPOSITIONS:
            assert f'"{accepted}"' in error

    def test_malformed_bare_string_override_error_names_accepted_values(
        self, tmp_path, monkeypatch
    ):
        self._stub_git(monkeypatch)
        result = merge_assemble.brief(
            repo_root=tmp_path, decisions={"version_bump_final": "mnior"}
        )
        assert result.exit_code == merge_assemble.EXIT_BUSINESS_FAIL
        assert '"minor"' in result.decision_object["error"]

    def test_judgment_point_text_lists_every_accepted_value(self):
        point = next(
            p for p in merge_assemble.build_judgment_points() if p["id"] == "version_bump_final"
        )
        declared = {d["value"] for d in point["dispositions"]}
        assert declared == set(merge_assemble.VERSION_BUMP_FINAL_DISPOSITIONS)
        for value in declared:
            assert value in point["question"]

    def test_confirmed_override_decline_are_unchanged(self, tmp_path, monkeypatch):
        self._stub_git(monkeypatch)
        brief = merge_assemble.brief
        confirmed = brief(
            repo_root=tmp_path, decisions={"version_bump_final": {"disposition": "confirmed"}}
        ).decision_object
        assert confirmed["artifact"]["release_tag_cut"] == "v1.2.4"
        override = brief(
            repo_root=tmp_path, decisions={"version_bump_final": "v0.16.0"}
        ).decision_object
        assert override["artifact"]["release_tag_cut"] == "v0.16.0"
        declined = brief(
            repo_root=tmp_path, decisions={"version_bump_final": "decline"}
        ).decision_object
        assert declined["artifact"]["release_tag_cut"] is None

    @pytest.mark.parametrize("disposition", ["patch", "minor"])
    def test_apply_lands_tag_plan_and_pr_body(self, tmp_path, monkeypatch, disposition):
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "test-session")
        self._stub_git(monkeypatch)
        calls = []
        for name in merge_apply._CLI_DISPATCH:
            monkeypatch.setitem(
                merge_apply._CLI_DISPATCH,
                name,
                lambda args, repo_root, _n=name: calls.append((_n, list(args))) or {"cli": _n},
            )
        decisions = {
            "ship_verdict": {"disposition": "ship"},
            "version_bump_final": disposition,
        }
        _exit, report = merge_apply.apply(repo_root=tmp_path, decisions=decisions, force=True)
        assert "d2" in report["landed"]
        assert "d4" in report["landed"]
        assert "version_bump_final" not in report.get("unresolved_judgment_points", [])
        expected = "v1.3.0" if disposition == "minor" else "v1.2.4"
        assert ("merge-recovery-and-tag-cut", ["plan-tag", expected]) in calls


class TestApplyForceBypass:
    def test_force_marks_node_gate_advisory(self):
        directives = [
            {"id": "d0", "cli": "node-ceremony-gate", "args": [], "depends_on": None, "already_satisfied": False},
            {"id": "d1", "cli": "merge-recovery-and-tag-cut", "args": [], "depends_on": None, "already_satisfied": False},
        ]
        out = merge_apply._apply_force_bypass(directives, force=True)
        assert out[0]["advisory"] is True
        assert out[0]["already_satisfied"] is False
        assert "advisory" not in out[1]
        assert out[1]["already_satisfied"] is False

    def test_no_force_leaves_directives_unchanged(self):
        directives = [
            {"id": "d0", "cli": "node-ceremony-gate", "args": [], "depends_on": None, "already_satisfied": False},
        ]
        out = merge_apply._apply_force_bypass(directives, force=False)
        assert out == directives


class TestApplyDispatchTable:
    def test_every_directive_cli_resolves_in_the_closed_table(self, tmp_path, monkeypatch):
        def _fake_run_git(args, cwd, **_kw):
            if args[0] == "rev-list":
                return SimpleNamespace(returncode=0, stdout="0\t1\n", stderr="")
            if args[0] == "tag":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake_run_git)
        do = merge_assemble.brief(repo_root=tmp_path).decision_object
        for d in do["directives"]:
            assert d["cli"] in merge_apply._CLI_DISPATCH

    def test_apply_runs_end_to_end_with_stubbed_handlers(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "test-session")

        def _fake_run_git(args, cwd, **_kw):
            if args[0] == "rev-list":
                return SimpleNamespace(returncode=0, stdout="0\t0\n", stderr="")
            if args[0] == "tag":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake_run_git)

        for name in merge_apply._CLI_DISPATCH:
            monkeypatch.setitem(
                merge_apply._CLI_DISPATCH, name, lambda args, repo_root, _n=name: {"cli": _n}
            )

        exit_code, report = merge_apply.apply(repo_root=tmp_path, force=True)
        # d2/d4/d5 depend on judgment points with no `decisions` supplied,
        # so the run still reports HALTED_AT_JUDGMENT overall — but every
        # OTHER directive (including the forced d0) still lands.
        assert exit_code == merge_apply.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert "d0" in report["landed"]
        assert "d1" in report["landed"]
        assert "d2" not in report["landed"]

    def test_no_session_id_is_transport_fail(self, tmp_path, monkeypatch):
        monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

        def _fake_run_git(args, cwd, **_kw):
            return SimpleNamespace(returncode=0, stdout="0\t0\n", stderr="")

        monkeypatch.setattr(merge_assemble, "_run_git", _fake_run_git)
        exit_code, report = merge_apply.apply(repo_root=tmp_path)
        assert exit_code == merge_apply.APPLY_EXIT_TRANSPORT_FAIL
        assert "error" in report


class TestDispatchTierUGrant:
    def test_denied_check_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.session.grant_directive.run_grant_directive",
            lambda args, repo_root=None: (1, "check: gate denied -- no live grant"),
        )
        with pytest.raises(RuntimeError, match="gate denied"):
            merge_apply._dispatch_tier_u_grant(["check"], tmp_path)

    def test_granted_check_returns_ok_result(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.session.grant_directive.run_grant_directive",
            lambda args, repo_root=None: (0, ""),
        )
        result = merge_apply._dispatch_tier_u_grant(["check"], tmp_path)
        assert result["returncode"] == 0
        assert "degraded_reason" not in result

    def test_failed_grant_still_degrades(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.session.grant_directive.run_grant_directive",
            lambda args, repo_root=None: (1, "grant: session id unresolvable"),
        )
        result = merge_apply._dispatch_tier_u_grant(["grant", "pm", "note"], tmp_path)
        assert result["returncode"] == 1
        assert "degraded_reason" in result

    def test_usage_error_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.session.grant_directive.run_grant_directive",
            lambda args, repo_root=None: (2, "grant directive: no verb"),
        )
        with pytest.raises(RuntimeError):
            merge_apply._dispatch_tier_u_grant([], tmp_path)

    def test_repo_root_threads_as_cwd(self, tmp_path, monkeypatch):
        seen = {}

        def _fake_run_grant_directive(args, repo_root=None):
            seen["repo_root"] = repo_root
            return (0, "")

        monkeypatch.setattr(
            "coordinator_core.session.grant_directive.run_grant_directive",
            _fake_run_grant_directive,
        )
        merge_apply._dispatch_tier_u_grant(["check"], tmp_path)
        assert seen["repo_root"] == str(tmp_path)
