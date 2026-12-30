"""
coordinator_core.ops.test_verify_coverage

Independent parity tests for coordinator_core.ops.verify_coverage, the port of
Coordinator-content-repo's retired bash/JS coverage-sweep oracle. Each test builds its own
scaffolded fixture tree and asserts the surfaced/silenced orphan categories
directly against the ported functions -- these do NOT re-derive the port's own
transcription, they independently reconstruct the expected verdict from the
oracle's documented invariants (SKILL/AGENT/COMMAND/WORKER_ORPHANED) and check
the port produces it.

Run: cd agent-klabauter && python3 -m pytest coordinator_core/ops/test_verify_coverage.py -q
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import verify_coverage as vc

pytestmark = pytest.mark.complete


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _write(p: Path, content: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _scaffold(tmp_path: Path, spec: dict, files: dict | None = None) -> Path:
    root = tmp_path / "root"
    root.mkdir(parents=True, exist_ok=True)
    for plugin, kinds in spec.items():
        _write(root / plugin / ".claude-plugin" / "plugin.json", "{}\n")
        for skill in kinds.get("skills", []):
            _write(root / plugin / "skills" / skill / "SKILL.md", f"# {skill}\n")
        for agent in kinds.get("agents", []):
            _write(root / plugin / "agents" / f"{agent}.md", f"# {agent}\n")
        for cmd in kinds.get("commands", []):
            _write(root / plugin / "commands" / f"{cmd}.md", f"# {cmd}\n")
    for rel_path, content in (files or {}).items():
        _write(root / rel_path, content)
    return root


def _run(root: Path, sweep_root: Path | None = None, extra: list[str] | None = None) -> dict:
    argv = ["--root", str(root), "--json"]
    if sweep_root is not None:
        argv += ["--sweep-root", str(sweep_root)]
    argv += extra or []
    out = []
    old_stdout = sys.stdout

    class _Capture:
        def write(self, s) -> None:
            out.append(s)

        def flush(self):
            pass

    sys.stdout = _Capture()
    try:
        code = vc.main(argv)
    finally:
        sys.stdout = old_stdout
    payload = "".join(out)
    return {"exit": code, "json": json.loads(payload) if payload.strip() else None}


# ---------------------------------------------------------------------------
# Smoke
# ---------------------------------------------------------------------------


def test_empty_tree_zero_violations(tmp_path: Path) -> None:
    root = _scaffold(tmp_path, {"coordinator": {}})
    r = _run(root, root)
    assert r["exit"] == 0
    assert r["json"]["summary"]["violations"] == 0
    assert r["json"]["ok"] is True


def test_all_refs_resolve(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"], "agents": ["staff-eng"], "commands": ["workday-start"]}},
        {
            "coordinator/skills/plan/SKILL.md": "# plan\n\nSee `coordinator:staff-eng` for review.\n",
            "coordinator/agents/staff-eng.md": "# staff-eng\n\nInvoke via `coordinator:plan` and `/coordinator:workday-start`.\n",
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]
    assert r["json"]["summary"]["violations"] == 0


# ---------------------------------------------------------------------------
# QUALIFIED_ORPHANED
# ---------------------------------------------------------------------------


def test_qualified_orphan_typo(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {"coordinator/skills/plan/SKILL.md": "# plan\n\nSee `coordinator:plann` for typo.\n"},
    )
    r = _run(root, root)
    assert r["exit"] == 1
    assert r["json"]["summary"]["violations"] == 1
    assert r["json"]["violations"][0]["kind"] == "qualified"
    assert r["json"]["violations"][0]["ref"] == "coordinator:plann"


def test_external_plugin_prefix_skipped(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": (
                "# plan\n\nDispatch `holodeck-control:ue-asset-author`. "
                "See `superpowers:writing-plans` too.\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0
    assert r["json"]["summary"]["violations"] == 0


# ---------------------------------------------------------------------------
# SUBAGENT_ORPHANED
# ---------------------------------------------------------------------------


def test_subagent_bare_name_resolves_across_plugins(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}, "game-dev": {"agents": ["staff-game-dev"]}},
        {"coordinator/skills/plan/SKILL.md": '# plan\n\nDispatch with `subagent_type: "staff-game-dev"`.\n'},
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]


def test_subagent_typo_flagged(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"], "agents": ["staff-eng"]}},
        {"coordinator/skills/plan/SKILL.md": '# plan\n\nDispatch with `subagent_type: "staf-eng"`.\n'},
    )
    r = _run(root, root)
    assert r["exit"] == 1
    found = [v for v in r["json"]["violations"] if v["kind"] == "subagent" and v["ref"] == "staf-eng"]
    assert found, r["json"]["violations"]


def test_subagent_builtin_harness_type_resolves(tmp_path: Path) -> None:
    # Regression: BUILTIN_AGENT_TYPES (general-purpose/Explore/Plan/statusline-setup)
    # have no on-disk artifact by construction (harness-provided, not repo-authored)
    # and previously fell through resolve()'s bare-name agents lookup as orphans,
    # halting /update-docs in every consumer repo. See cross-repo/inbox/2026-08-06-
    # example-retrieval-repo-em-verify-coverage-false-positive-orphans.md item 2.
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": (
                "# plan\n\nDispatch with `subagent_type: general-purpose`.\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]


def test_subagent_template_placeholder_not_flagged(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["session-start"]}},
        {
            "coordinator/skills/session-start/SKILL.md": (
                "# session-start\n\nExample: `Agent(subagent_type='holodeck-control:ue-{domain}')`.\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]


# ---------------------------------------------------------------------------
# COMMAND_ORPHANED
# ---------------------------------------------------------------------------


def test_command_qualified_resolves(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"commands": ["workday-start"], "skills": ["plan"]}},
        {"coordinator/skills/plan/SKILL.md": "# plan\n\nRun /coordinator:workday-start to start.\n"},
    )
    r = _run(root, root)
    assert r["exit"] == 0


def test_command_bare_resolves_via_fallback(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"commands": ["workday-start"], "skills": ["plan"]}},
        {"coordinator/skills/plan/SKILL.md": "# plan\n\nRun `/coordinator:workday-start` to start.\n"},
    )
    r = _run(root, root)
    assert r["exit"] == 0


# ---------------------------------------------------------------------------
# WORKER_ORPHANED
# ---------------------------------------------------------------------------


def test_worker_bullet_resolves(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"agents": ["staff-eng", "test-evidence-parser", "security-audit-worker"]}},
        {
            "coordinator/agents/staff-eng.md": (
                "# staff-eng\n\nSome prose.\n\n## Worker Dispatch Recommendations\n\n"
                "- test-evidence-parser — parse vitest output\n- security-audit-worker — scan diff\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]


def test_worker_typo_flagged(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"agents": ["staff-eng", "test-evidence-parser"]}},
        {
            "coordinator/agents/staff-eng.md": (
                "# staff-eng\n\n## Worker Dispatch Recommendations\n\n- test-evidence-pareser — typo\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 1
    found = [v for v in r["json"]["violations"] if v["kind"] == "worker" and v["ref"] == "test-evidence-pareser"]
    assert found, r["json"]["violations"]


def test_worker_block_ends_at_next_heading(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"agents": ["staff-eng"]}},
        {
            "coordinator/agents/staff-eng.md": (
                "# staff-eng\n\n## Worker Dispatch Recommendations\n\n- test-evidence-parser — ok\n\n"
                "## Other Section\n\n- not-a-real-worker — must NOT be flagged here\n"
            )
        },
    )
    r = _run(root, root)
    worker_orphans = [v for v in r["json"]["violations"] if v["kind"] == "worker"]
    assert len(worker_orphans) == 1, worker_orphans
    assert worker_orphans[0]["ref"] == "test-evidence-parser"


# ---------------------------------------------------------------------------
# Code-fence / frontmatter stripping
# ---------------------------------------------------------------------------


def test_code_fences_stripped(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": (
                "# plan\n\nExample:\n\n```\ncoordinator:not-a-real-skill\n```\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]


def test_frontmatter_stripped(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {"coordinator/skills/plan/SKILL.md": "---\nname: coordinator:plan\ndescription: anything\n---\n\n# plan\n"},
    )
    r = _run(root, root)
    assert r["exit"] == 0


# ---------------------------------------------------------------------------
# Excluded sweep directories -- dist/review-trail/archive/vendor
# ---------------------------------------------------------------------------


def test_vendor_dir_excluded_from_sweep(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": "# plan\n\nAll good here.\n",
            "vendor/epic-docs/types.md": (
                "# Types\n\nA vendored struct field `state:int32` mis-parses as a "
                "bogus dispatch ref `coordinator:ghost-thing`.\n"
            ),
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]
    assert r["json"]["summary"]["violations"] == 0


def test_docs_recovered_excluded_from_sweep(tmp_path: Path) -> None:
    """cross-repo/archive/2026-08-16-example-retrieval-repo-em-ceremony-cli-defects-found-
    running-workweek-complete.md section 2: a recovered historical document
    names commands that genuinely existed when it was written, and rewriting it
    to name a live command falsifies the record. /update-docs Phase 11h2 HALTS
    on a non-zero verify-coverage, so this was blocking a sibling's docs
    pipeline outright, with the only escapes being REF_ALLOWLIST churn or
    editing the record."""
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": "# plan\n\nAll good here.\n",
            "docs/recovered/example-game-repo-era-notes.md": (
                "# Historical record\n\nPaths and tool names are example-game-repo-era and may be "
                "stale. Dispatch `coordinator:review-dispatch` to check.\n"
            ),
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]
    assert r["json"]["summary"]["violations"] == 0


def test_recovered_exclusion_is_basename_scoped_not_docs_scoped(tmp_path: Path) -> None:
    """Deliberate, and consistent with every other member of the set --
    `archive`, `audits` and `tasks` over-match the same way. The NAME is the
    claim: a directory called `recovered` holding a live surface someone will
    act on would be misnamed. Pinned so the over-match is a decision on the
    record rather than something a later reader `docs/`-scopes as a bug fix."""
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": "# plan\n\nAll good here.\n",
            "state/recovered/older-notes.md": (
                "# Recovered\n\nNames `coordinator:ghost-thing`, retired since.\n"
            ),
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]


def test_a_live_docs_page_with_the_same_ref_is_still_flagged(tmp_path: Path) -> None:
    """The negative half. `docs/` itself stays swept -- the comment's own line
    is that live surfaces someone will ACT on are the whole signal this gate
    exists to produce, so the exclusion must not leak upward from
    `docs/recovered/` to `docs/`."""
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": "# plan\n\nAll good here.\n",
            "docs/reference/live-page.md": (
                "# Live\n\nDispatch `coordinator:ghost-thing` for this.\n"
            ),
        },
    )
    r = _run(root, root)
    assert r["exit"] == 1, r["json"]
    assert r["json"]["violations"][0]["ref"] == "coordinator:ghost-thing"


def test_engine_homed_workflow_skill_resolves(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/workflows/engine-ask.js": "export const meta = {name: 'engine-ask'}\n",
            "coordinator/workflows/review-wave.mjs": "export const meta = {}\n",
            "coordinator/workflows/_shared/helper.js": "x\n",
            "docs/reference/live-page.md": (
                "# Live\n\nCall `coordinator:engine-ask` and `coordinator:review-wave`.\n"
            ),
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]
    assert "coordinator:engine-ask" in vc.discover_artifacts(str(root))["skills"]
    assert "coordinator:_shared" not in vc.discover_artifacts(str(root))["skills"]


def test_nonexistent_workflow_ref_still_flagged(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/workflows/engine-ask.js": "x\n",
            "docs/reference/live-page.md": "# Live\n\nCall `coordinator:engine-bogus`.\n",
        },
    )
    r = _run(root, root)
    assert r["exit"] == 1, r["json"]
    assert r["json"]["violations"][0]["ref"] == "coordinator:engine-bogus"


def test_run_records_and_docs_research_excluded_from_sweep(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "naked-vs-coordinator/runs/r1/DELIVERY.md": "Used `coordinator:delivery-verifier`.\n",
            "docs/research/2026-01-x.md": "Quotes `coordinator:test-evidence-parser`.\n",
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]


def test_research_exclusion_is_scoped_to_docs_not_every_research_dir(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "docs/reference/live.md": "Dispatch `coordinator:ghost-thing`.\n",
            "coordinator/research/live.md": "Dispatch `coordinator:ghost-two`.\n",
        },
    )
    r = _run(root, root)
    assert r["exit"] == 1, r["json"]
    assert {v["ref"] for v in r["json"]["violations"]} == {
        "coordinator:ghost-thing",
        "coordinator:ghost-two",
    }


def test_non_excluded_dir_with_same_bogus_ref_is_flagged(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": "# plan\n\nAll good here.\n",
            "corpus/epic-docs/types.md": (
                "# Types\n\nA vendored struct field `state:int32` mis-parses as a "
                "bogus dispatch ref `coordinator:ghost-thing`.\n"
            ),
        },
    )
    r = _run(root, root)
    assert r["exit"] == 1, r["json"]
    assert r["json"]["summary"]["violations"] == 1
    assert r["json"]["violations"][0]["ref"] == "coordinator:ghost-thing"


# ---------------------------------------------------------------------------
# default_root() -- sentinel read and OSS fallback
# ---------------------------------------------------------------------------


def test_default_root_uses_sentinel_when_present(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # `read_pointer_files`'s rung 1 (settings-home's own
    # `machine-local/.coordinator-content-root` durable mirror) resolves via
    # `_settings_home.settings_home()` UNCONDITIONALLY -- the injectable
    # `home` parameter this test passes only reaches rung 2 (the
    # `<home>/.claude/.coordinator-content-root` file). On a real dev box that already has a
    # settings-home pointer on disk, rung 1 wins and this test would
    # silently assert against THAT machine's real content-root path instead of
    # the fixture's. Point COORDINATOR_SETTINGS_HOME at an empty tmp dir so
    # rung 1 has nothing to read and falls through to the fixture's rung 2.
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "empty-settings-home"))
    tmp_home = tmp_path / "home"
    sentinel_dir = tmp_home / ".claude"
    sentinel_dir.mkdir(parents=True)
    fake_content_root = "/fake/content/clone/root"
    (sentinel_dir / ".coordinator-content-root").write_text(fake_content_root + "\n", encoding="utf-8")
    result = vc.default_root(str(tmp_home))
    assert result == fake_content_root


def test_default_root_falls_back_when_sentinel_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Same real-machine-settings-home isolation as the sibling test above --
    # without it, rung 1 can resolve against this box's actual settings-home
    # content-root pointer and this "no sentinel anywhere" case would never truly
    # exercise the OSS-mirror fallback.
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "empty-settings-home"))
    tmp_home = tmp_path / "home2"
    tmp_home.mkdir(parents=True)
    result = vc.default_root(str(tmp_home))
    expected = os.path.join(str(tmp_home), ".claude", "plugins", "coordinator-claude")
    assert result == expected


# ---------------------------------------------------------------------------
# Exit-code contract (A3): usage/config errors are 2, orphans (non-report-only) are 1
# ---------------------------------------------------------------------------


def test_missing_root_is_usage_error_exit_2(tmp_path: Path) -> None:
    code = vc.main(["--root", str(tmp_path / "does-not-exist")])
    assert code == 2


def test_unknown_flag_is_usage_error_exit_2() -> None:
    code = vc.main(["--not-a-real-flag"])
    assert code == 2


def test_report_only_forces_exit_0_despite_violations(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {"coordinator/skills/plan/SKILL.md": "# plan\n\nSee `coordinator:plann` for typo.\n"},
    )
    r = _run(root, root, extra=["--report-only"])
    assert r["exit"] == 0
    assert r["json"]["summary"]["violations"] == 1


# ---------------------------------------------------------------------------
# Silent-success regression: an unscannable subtree/file must NOT report clean
# (state/audits/2026-07-22-silent-success-audit.md sites 1-2)
# ---------------------------------------------------------------------------


def test_unreadable_subdirectory_fails_gate_not_silently_clean(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("No portable way to make a Windows directory unreadable via chmod.")
        return
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {"coordinator/skills/plan/SKILL.md": "# plan\n"},
    )
    locked_dir = root / "locked"
    locked_dir.mkdir()
    (locked_dir / "hidden.md").write_text("# hidden\n", encoding="utf-8")
    os.chmod(locked_dir, 0o000)
    try:
        # Root (and any ACL-bypassing principal) lists a mode-000 directory
        # anyway, so the scan cannot fail and the premise is void.
        try:
            os.listdir(locked_dir)
        except OSError:
            pass
        else:
            pytest.skip("Process can read a chmod-000 directory (running as root).")
        r = _run(root, root)
    finally:
        os.chmod(locked_dir, 0o755)
    # No orphan references exist among the readable files, but the scan of
    # `locked/` failed outright -- the gate must not report "ok": true.
    assert r["json"]["summary"]["violations"] == 0
    assert r["json"]["scanIncomplete"] is True
    assert r["json"]["ok"] is False
    assert any("locked" in e for e in r["json"]["scanErrors"])
    assert r["exit"] == 1


def test_undecodable_file_fails_gate_not_silently_clean(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {"coordinator/skills/plan/SKILL.md": "# plan\n"},
    )
    bad_file = root / "bad-encoding.md"
    # Invalid UTF-8 byte sequence -- fails decode as text, not as an OSError.
    bad_file.write_bytes(b"\xff\xfe\x00# not valid utf-8\x80\x81")
    r = _run(root, root)
    assert r["json"]["summary"]["violations"] == 0
    assert r["json"]["scanIncomplete"] is True
    assert r["json"]["ok"] is False
    assert any("bad-encoding.md" in e for e in r["json"]["scanErrors"])
    assert r["exit"] == 1


def test_scan_incomplete_still_exit_0_under_report_only(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {"coordinator/skills/plan/SKILL.md": "# plan\n"},
    )
    bad_file = root / "bad-encoding.md"
    bad_file.write_bytes(b"\xff\xfe\x00bad\x80")
    r = _run(root, root, extra=["--report-only"])
    # report_only suppresses the non-zero exit, but the diagnostic must still
    # surface -- report_only means "don't fail CI", not "hide the gap".
    assert r["exit"] == 0
    assert r["json"]["scanIncomplete"] is True
    assert r["json"]["ok"] is False


def test_files_scanned_count_excludes_unread_candidates(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {"coordinator/skills/plan/SKILL.md": "# plan\n"},
    )
    bad_file = root / "bad-encoding.md"
    bad_file.write_bytes(b"\xff\xfe\x00bad\x80")
    r = _run(root, root)
    # 1 SKILL.md actually read; bad-encoding.md is a candidate that was never
    # successfully read and must not inflate the scanned count.
    assert r["json"]["summary"]["filesScanned"] == 1


# ---------------------------------------------------------------------------
# Independent oracle-parity check -- re-derive the same fixture's expected
# violation set from first principles (not by re-reading verify_coverage.py's
# own logic) and confirm the port matches.
#
# The former JS-oracle byte-for-byte cross-check
# (test_json_output_matches_js_oracle_byte_for_byte) is retired: the recovered
# JS oracle (last independent at DoE `93887f6f^`) diverges from the native op
# at HEAD on `scanIncomplete`/`scanErrors`/`filesScanned` -- fields the native
# op legitimately added after the JS oracle was retired. The byte-parity
# assertion was already false, not merely
# skipped; retiring it removes a test that could never pass again. Its
# successor is `test_json_envelope_top_level_keys_are_stable` below (an exact
# key-set schema assertion, honest about what it checks) plus this test (a
# from-first-principles violation-set reconstruction). See
# state/review-trail/findings/2026-07-22-parity-retire-fold-plan.md § 4.4.
# ---------------------------------------------------------------------------


def test_independent_reconstruction_of_expected_violations(tmp_path: Path) -> None:
    # Two skills, one referenced correctly, one orphaned; one agent referenced by
    # a typo'd subagent_type; a worker bullet naming a nonexistent agent.
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"], "agents": ["staff-eng"]}},
        {
            "coordinator/skills/plan/SKILL.md": (
                "# plan\n\nRef `coordinator:staff-eng` (ok), `coordinator:ghost-skill` (orphan), "
                "`subagent_type=\"ghost-agent\"` (orphan).\n\n"
                "## Worker Dispatch Recommendations\n\n- ghost-worker — orphan\n"
            )
        },
    )
    r = _run(root, root)
    refs_expected_orphan = {"coordinator:ghost-skill", "ghost-agent", "ghost-worker"}
    got = {v["ref"] for v in r["json"]["violations"]}
    assert got == refs_expected_orphan, got
    assert r["json"]["summary"]["violations"] == 3


def test_json_envelope_top_level_keys_are_stable(tmp_path: Path) -> None:
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"], "agents": ["staff-eng"]}},
        {
            "coordinator/skills/plan/SKILL.md": (
                "# plan\n\nRef `coordinator:staff-eng` (ok), `coordinator:ghost-skill` (orphan).\n"
            )
        },
    )
    r = _run(root, root)
    assert set(r["json"].keys()) == {
        "ok",
        "scanIncomplete",
        "scanErrors",
        "root",
        "sweepRoot",
        "summary",
        "violations",
    }, r["json"].keys()
    assert set(r["json"]["summary"].keys()) == {
        "skills",
        "agents",
        "commands",
        "filesScanned",
        "violations",
    }, r["json"]["summary"].keys()


# ---------------------------------------------------------------------------
# Marker-vocabulary discriminator -- fence/sentinel/marker/block prose
# (cross-repo memo 2026-08-06-coordinator-content-repo-em-verify-coverage-extractor-
# marker-vocabulary.md)
# ---------------------------------------------------------------------------


def test_undocumented_marker_token_in_fence_prose_not_flagged(tmp_path: Path) -> None:
    # `coordinator:totally-undocumented-marker` is NEVER listed anywhere
    # (not REF_ALLOWLIST, not the two real examples from the sender) -- this
    # proves the discriminator is shape-based (same-line marker noun), not a
    # hardcoded token list.
    root = _scaffold(
        tmp_path,
        {"coordinator": {}},
        {
            "coordinator/docs/wiki/some-doc.md": (
                "# doc\n\nThis needs a `coordinator:totally-undocumented-marker` "
                "fence to stop early.\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]
    assert r["json"]["violations"] == []


def test_dispatch_reference_with_distant_marker_noun_still_flagged(tmp_path: Path) -> None:
    """Regression pin for coordinator-code-reviewer bd2f004c's P2 finding: a
    genuine dispatch reference must not be dropped merely because its line
    ALSO mentions a marker noun far away in the prose -- only a marker noun
    immediately trailing the ref (the shape both real marker-documentation
    examples share) suppresses it."""
    root = _scaffold(
        tmp_path,
        {"coordinator": {}},
        {
            "coordinator/docs/wiki/some-doc.md": (
                "# doc\n\nDispatch `coordinator:totally-undocumented-worker` "
                "to check the marker file before proceeding.\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 1, r["json"]
    refs = {v["ref"] for v in r["json"]["violations"]}
    assert "coordinator:totally-undocumented-worker" in refs


# ---------------------------------------------------------------------------
# T37 false-orphan legs -- line numbers, hard-wrapped hyphen, `fork` builtin
# (docs/plans/2026-09-22-inbox-blitz-bundled-xs-s-fixes-2026-09-11.md T37)
# ---------------------------------------------------------------------------


def test_orphan_line_number_matches_original_file_across_frontmatter_and_fence(tmp_path: Path) -> None:
    # Frontmatter (2 lines incl. delimiters) + a fenced block (3 lines) precede
    # the orphan ref -- prior to the T37 fix, strip_code_fences deleted both
    # regions outright, so the reported line number was computed against a
    # shrunken body and pointed at the wrong line in the real file.
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": (
                "---\nname: plan\n---\n"
                "# plan\n\n"
                "```\nexample code\n```\n\n"
                "See `coordinator:ghost-thing` here.\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 1, r["json"]
    assert len(r["json"]["violations"]) == 1
    v = r["json"]["violations"][0]
    assert v["ref"] == "coordinator:ghost-thing"
    # Line 10 in the real file (1-indexed) is where "See `coordinator:..." lives.
    content = (root / "coordinator" / "skills" / "plan" / "SKILL.md").read_text()
    real_line = content.splitlines()[v["line"] - 1]
    assert "coordinator:ghost-thing" in real_line, (v["line"], real_line)


def test_hard_wrapped_hyphen_ref_resolves_not_orphaned(tmp_path: Path) -> None:
    # The skill name is hyphenated and the doc hard-wraps mid-name at the
    # hyphen -- prior to the T37 fix, the regex stopped at the newline
    # (not in the old `[a-z0-9\-]` class), truncating the ref to
    # "coordinator:multi-" which never resolves: a false orphan.
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["multi-line-skill"]}},
    )
    _write(
        root / "coordinator" / "docs" / "wiki" / "some-doc.md",
        "# doc\n\nSee `coordinator:multi-\nline-skill` for details.\n",
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]
    assert r["json"]["summary"]["violations"] == 0


def test_hard_wrapped_hyphen_ref_still_flagged_when_genuinely_orphaned(tmp_path: Path) -> None:
    # Same hard-wrap shape, but the joined name has no backing artifact --
    # must still be reported as an orphan (joining must not swallow real gaps).
    root = _scaffold(tmp_path, {"coordinator": {}})
    _write(
        root / "coordinator" / "docs" / "wiki" / "some-doc.md",
        "# doc\n\nSee `coordinator:multi-\nline-ghost` for details.\n",
    )
    r = _run(root, root)
    assert r["exit"] == 1, r["json"]
    refs = {v["ref"] for v in r["json"]["violations"]}
    assert "coordinator:multi-line-ghost" in refs


def test_trailing_hyphen_allowlist_entry_still_matches_unchanged(tmp_path: Path) -> None:
    # Negative-spec regression: a plain trailing hyphen with no following
    # newline+alnum (the documented truncated-glob allowlist shape) must
    # still resolve via REF_ALLOWLIST, unaffected by the hard-wrap change.
    root = _scaffold(tmp_path, {"coordinator": {}})
    _write(
        root / "coordinator" / "docs" / "wiki" / "some-doc.md",
        "# doc\n\nSee the `coordinator:research-*` family.\n",
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]
    assert r["json"]["summary"]["violations"] == 0


def test_fork_builtin_agent_type_resolves(tmp_path: Path) -> None:
    # `fork` is a harness-provided subagent_type with no on-disk artifact,
    # same class as general-purpose/Explore/Plan/statusline-setup.
    root = _scaffold(
        tmp_path,
        {"coordinator": {"skills": ["plan"]}},
        {
            "coordinator/skills/plan/SKILL.md": (
                "# plan\n\nDispatch with `subagent_type: fork`.\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]


def test_genuine_dispatch_reference_still_flagged(tmp_path: Path) -> None:
    # Same token shape, same plugin prefix, but no marker noun anywhere on the
    # line -- a genuine orphaned dispatch reference must still be caught.
    root = _scaffold(
        tmp_path,
        {"coordinator": {}},
        {
            "coordinator/docs/wiki/some-doc.md": (
                "# doc\n\nDispatch `coordinator:totally-undocumented-worker` "
                "to do the work.\n"
            )
        },
    )
    r = _run(root, root)
    assert r["exit"] == 1, r["json"]
    refs = {v["ref"] for v in r["json"]["violations"]}
    assert "coordinator:totally-undocumented-worker" in refs


@pytest.mark.parametrize(
    "line",
    [
        "<!-- coordinator:posture begin (managed) -->",
        "<!-- coordinator:posture end -->",
        "Invoke as `$name` or `coordinator:name`.",
        "Or `/coordinator:name`.",
    ],
)
def test_managed_block_marker_and_name_placeholder_not_flagged(tmp_path: Path, line: str) -> None:
    root = _scaffold(tmp_path, {"coordinator": {}}, {"coordinator/docs/a.md": f"# doc\n\n{line}\n"})
    r = _run(root, root)
    assert r["exit"] == 0, r["json"]


@pytest.mark.parametrize(
    "line",
    [
        "<!-- dispatch coordinator:ghost-worker here -->",
        "<!-- coordinator:ghost-worker -->",
        "Run `coordinator:ghost-worker` to begin -->",
        "<!-- coordinator:posture begin --> then `coordinator:ghost-worker`",
        "<!-- /coordinator:ghost-worker end -->",
        "Dispatch `coordinator:names` now.",
    ],
)
def test_marker_and_placeholder_exemptions_still_refuse_real_orphans(tmp_path: Path, line: str) -> None:
    root = _scaffold(tmp_path, {"coordinator": {}}, {"coordinator/docs/a.md": f"# doc\n\n{line}\n"})
    r = _run(root, root)
    assert r["exit"] == 1, r["json"]
    assert r["json"]["summary"]["violations"] == 1


# ---------------------------------------------------------------------------
# --repo: the default sweep root is the target repo, not cwd
# ---------------------------------------------------------------------------


def test_repo_flag_sweeps_target_from_foreign_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _scaffold(tmp_path, {"coordinator": {"skills": ["plan"]}})
    target = tmp_path / "target"
    _write(
        target / "coordinator/docs/wiki/some-doc.md",
        "# doc\n\nDispatch `coordinator:totally-undocumented-worker` to do the work.\n",
    )
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)

    with_repo = _run(root, extra=["--repo", str(target)])
    assert with_repo["exit"] == 1, with_repo["json"]
    assert with_repo["json"]["sweepRoot"] == str(target)
    refs = {v["ref"] for v in with_repo["json"]["violations"]}
    assert "coordinator:totally-undocumented-worker" in refs

    without_repo = _run(root)
    assert without_repo["exit"] == 0, without_repo["json"]


def test_explicit_sweep_root_outranks_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _scaffold(tmp_path, {"coordinator": {"skills": ["plan"]}})
    clean = tmp_path / "clean"
    clean.mkdir()
    monkeypatch.chdir(tmp_path)
    r = _run(root, clean, extra=["--repo", str(tmp_path / "missing")])
    assert r["exit"] == 0, r["json"]
    assert r["json"]["sweepRoot"] == str(clean)


def test_plugins_line_lists_only_manifest_bearing_dirs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _scaffold(tmp_path, {"coordinator": {"skills": ["plan"]}})
    for name in ("scratch", "state", "tasks", "archive"):
        _write(root / name / "notes.md", "# not a plugin\n")
    _write(root / "nomanifest" / "skills" / "x" / "SKILL.md", "# x\n")
    sweep = tmp_path / "sweep"
    sweep.mkdir()

    code = vc.main(["--root", str(root), "--sweep-root", str(sweep)])

    assert code == 0
    plugins_line = next(
        ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("Plugins:")
    )
    assert plugins_line == "Plugins: coordinator"
    assert "coordinator:plan" in vc.discover_artifacts(str(root))["skills"]
    assert "nomanifest:x" not in vc.discover_artifacts(str(root))["skills"]
