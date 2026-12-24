"""test_update_docs_probes — pytest coverage for update-docs-probes.py's 4 subcommands.

Spec backlink: coordinator/commands/update-docs.md (coordinator-content-repo) — Pre-flight probe,
  Phase 9b, Phase 11i, Phase 13 steps 1-2.

Coverage:
  fresh-scaffold-probe: cwd-guard fall-through, all-3-axes-fire no-op, single-axis
    miss (falls through to pipeline).
  repomap-gate: fresh-skip, absent-generate (no fallback note), stale-generate
    (fallback note), generator-script-missing (non-fatal skip).
  queue-prune-sweep: missing queue file skipped, successful prune reports delta,
    failing prune aggregates to non-zero exit.
  distill-threshold: under-threshold no-fire, count>=50 fire, no-log+count>=20 fire,
    stale-log(>14d) fire.

Retired 2026-07-29: snippet-sync-sweep coverage removed along with the
subcommand — see update-docs-probes.py's module docstring for the retirement
rationale (dead code, verifiers retired fleet-wide, agent-klabauter's last
unsanctioned bash dependency).
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.testing import git_setup
from coordinator_core.ops import updatedocs_gates as _gates_mod

# Declared, not excused: `test_cli_subcommand_smoke` and
# `test_retired_snippet_sync_sweep_verb_is_still_accepted` spawn a real
# `sys.executable` child running update-docs-probes.py because the property
# under test is the CLI's real argparse-wiring/exit-code contract at the
# process boundary (cwd-guard fall-through, the retired-verb no-op shim's
# stderr message) -- no in-process call observes that. The spawn ratchet's
# `_BASELINE` is shrink-only pre-existing residue and is explicitly not the
# route for this file -- coordinator_core/tests/test_no_new_spawning_tests.py
# Rule 2.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "update_docs_probes",
        _BIN_DIR / "update-docs-probes.py",
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()


def _ns(**kwargs):
    class _NS:
        pass

    ns = _NS()
    for k, v in kwargs.items():
        setattr(ns, k, v)
    return ns


# ---------------------------------------------------------------------------
# fresh-scaffold-probe
# ---------------------------------------------------------------------------


def test_fresh_scaffold_cwd_guard_falls_through(tmp_path):
    # No CLAUDE.md, no .git/HEAD — probe is skipped entirely, falls through.
    args = _ns(repo_root=str(tmp_path))
    assert _mod._cmd_fresh_scaffold_probe(args) == 1


def test_fresh_scaffold_all_axes_fire(tmp_path, capsys):
    (tmp_path / "CLAUDE.md").write_text("x", encoding="utf-8")
    args = _ns(repo_root=str(tmp_path))
    rc = _mod._cmd_fresh_scaffold_probe(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "freshly-scaffolded" in out


def test_fresh_scaffold_one_axis_miss_falls_through(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("x", encoding="utf-8")
    (tmp_path / "DIRECTORY.md").write_text("x", encoding="utf-8")  # axis1 no longer fires
    args = _ns(repo_root=str(tmp_path))
    assert _mod._cmd_fresh_scaffold_probe(args) == 1


def test_fresh_scaffold_completed_dir_with_content_misses_axis2(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("x", encoding="utf-8")
    completed = tmp_path / "archive" / "completed"
    completed.mkdir(parents=True)
    (completed / "done.md").write_text("x", encoding="utf-8")
    args = _ns(repo_root=str(tmp_path))
    assert _mod._cmd_fresh_scaffold_probe(args) == 1


# ---------------------------------------------------------------------------
# repomap-gate
# ---------------------------------------------------------------------------


def test_repomap_gate_fresh_skips(tmp_path, capsys):
    args = _ns(
        repo_root=str(tmp_path),
        rag_state="fresh",
        check_rag_state_cli=None,
        generate_repomap_cli=None,
    )
    rc = _mod._cmd_repomap_gate(args)
    assert rc == 0
    assert "skipped (RAG present + fresh)" in capsys.readouterr().out


def test_repomap_gate_absent_generates_no_fallback_note(tmp_path, capsys):
    generator = tmp_path / "fake-generate-repomap.py"
    generator.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    args = _ns(
        repo_root=str(tmp_path),
        rag_state="absent",
        check_rag_state_cli=None,
        generate_repomap_cli=str(generator),
    )
    rc = _mod._cmd_repomap_gate(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "repomap regeneration started in background (rag_state=absent)" in out
    assert "RAG-fallback" not in out


def test_repomap_gate_stale_generates_with_fallback_note(tmp_path, capsys):
    generator = tmp_path / "fake-generate-repomap.py"
    generator.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    args = _ns(
        repo_root=str(tmp_path),
        rag_state="stale",
        check_rag_state_cli=None,
        generate_repomap_cli=str(generator),
    )
    rc = _mod._cmd_repomap_gate(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "repomap regeneration started in background (rag_state=stale)" in out


def test_repomap_gate_missing_generator_exits_2(tmp_path, capsys):
    args = _ns(
        repo_root=str(tmp_path),
        rag_state="unknown",
        check_rag_state_cli=None,
        generate_repomap_cli=str(tmp_path / "does-not-exist.py"),
    )
    rc = _mod._cmd_repomap_gate(args)
    assert rc == 2
    captured = capsys.readouterr()
    assert "unresolvable" in captured.err
    assert captured.out == ""


def test_repomap_gate_unspawnable_generator_exits_2(tmp_path, capsys, monkeypatch):
    generator = tmp_path / "fake-generate-repomap.py"
    generator.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    monkeypatch.setattr(_mod._gates(), "_spawn_detached_once", lambda *a, **k: (None, "spawn error: exec format error"))
    args = _ns(
        repo_root=str(tmp_path),
        rag_state="absent",
        check_rag_state_cli=None,
        generate_repomap_cli=str(generator),
    )
    rc = _mod._cmd_repomap_gate(args)
    assert rc == 2
    assert "spawn error: exec format error" in capsys.readouterr().err


def test_repomap_gate_generator_exit_is_not_observed_exit_0(tmp_path, capsys):
    generator = tmp_path / "fake-generate-repomap.py"
    generator.write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    args = _ns(
        repo_root=str(tmp_path),
        rag_state="absent",
        check_rag_state_cli=None,
        generate_repomap_cli=str(generator),
    )
    assert _mod._cmd_repomap_gate(args) == 0
    assert "repomap regeneration started in background" in capsys.readouterr().out


def test_repomap_gate_requested_repository(tmp_path, monkeypatch):
    plugin_root = _BIN_DIR.resolve().parent
    caller = tmp_path / "caller"
    target = tmp_path / "target directory"
    console_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for root, files in (
        (caller, {"caller_marker.py": "def caller(): pass\n"}),
        (target, {
            "target_marker.py": "def target(): pass\n",
            "README.md": "# Target repository\n",
            "pyproject.toml": "[project]\nname = 'target'\n",
        }),
    ):
        root.mkdir()
        git_setup.run(["git", "init", "-q", str(root)], check=True, creationflags=console_flags)
        for name, content in files.items():
            (root / name).write_text(content, encoding="utf-8")
        git_setup.run(
            ["git", "-C", str(root), "add", "--force", "--", *files],
            check=True,
            creationflags=console_flags,
        )

    monkeypatch.chdir(caller)
    monkeypatch.setenv("PROJECT_ROOT", str(caller))
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(plugin_root.parent))
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    monkeypatch.setattr(ipc, "_unstamped_dispatch_allowed", True)
    caller_map = caller / ".claude" / "repomap.md"
    target_map = target / ".claude" / "repomap.md"

    def run_gate(rag_state):
        reply = asyncio.run(ipc.dispatch_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "updatedocs.gates",
            "_origin_worktree": str(caller),
            "params": {
                "repo_root": str(target),
                "settings_home": str(plugin_root),
                "gates": ["repomap-gate"],
                "overrides": {"repomap-gate": {"rag_state": rag_state}},
            },
        }))
        assert "error" not in reply, reply
        gate, = reply["result"]["gates"]
        assert gate["verdict"] == ("clean" if rag_state == "fresh" else "finding"), gate
        assert Path.cwd() == caller
        assert os.environ["PROJECT_ROOT"] == str(caller)
        return gate["summary"]

    assert run_gate("fresh") == "repomap skipped (RAG present + fresh)"
    assert not caller_map.exists()
    assert not target_map.exists()
    assert run_gate("absent") == "repomap regeneration started in background (rag_state=absent)"
    _gates_mod = _mod._gates()
    _gates_mod._REPOMAP_HANDLES[str(target.resolve())].wait(timeout=120)
    _gates_mod._REPOMAP_HANDLES.clear()
    assert not caller_map.exists()
    generated = target_map.read_text(encoding="utf-8")
    assert "## target_marker.py" in generated
    assert "caller_marker.py" not in generated
    assert "Budget: 4000 tokens" in generated

    balanced_map = tmp_path / "balanced.md"
    subprocess.run(
        [
            sys.executable, str(plugin_root / "bin" / "repomap" / "generate-repomap.py"),
            "--project-root", str(target), "--profile", "balanced", "--output", str(balanced_map),
        ],
        check=True,
        capture_output=True,
        creationflags=console_flags,
    )

    def normalize_timestamps(repomap):
        return re.sub(r"(?m)^generated: [^\n]*|^Generated: [^|]*", "", repomap)

    assert normalize_timestamps(generated) == normalize_timestamps(
        balanced_map.read_text(encoding="utf-8")
    )


# ---------------------------------------------------------------------------
# queue-prune-sweep
# ---------------------------------------------------------------------------


def _fake_prune_cli(tmp_path: Path, exit_code: int = 0, strip_lines: int = 1) -> Path:
    cli = tmp_path / "fake-prune.py"
    cli.write_text(
        "import sys\n"
        f"exit_code = {exit_code}\n"
        f"strip = {strip_lines}\n"
        "if exit_code == 0:\n"
        "    p = sys.argv[1]\n"
        "    with open(p) as f:\n"
        "        lines = f.readlines()\n"
        "    with open(p, 'w') as f:\n"
        "        f.writelines(lines[strip:] if strip <= len(lines) else [])\n"
        "sys.exit(exit_code)\n",
        encoding="utf-8",
    )
    return cli


def test_queue_prune_sweep_missing_file_skipped(tmp_path):
    args = _ns(repo_root=str(tmp_path), prune_cli=None, queue=None)
    assert _mod._cmd_queue_prune_sweep(args) == 0


def test_queue_prune_sweep_reports_delta(tmp_path, capsys):
    queue = tmp_path / "state" / "bug-backlog.md"
    queue.parent.mkdir(parents=True)
    queue.write_text("line1\nline2\nline3\n", encoding="utf-8")
    cli = _fake_prune_cli(tmp_path, exit_code=0, strip_lines=1)
    args = _ns(repo_root=str(tmp_path), prune_cli=str(cli), queue=["state/bug-backlog.md"])
    rc = _mod._cmd_queue_prune_sweep(args)
    assert rc == 0
    assert "pruned 1 lines from state/bug-backlog.md" in capsys.readouterr().out


def test_queue_prune_sweep_failure_aggregates(tmp_path):
    queue = tmp_path / "state" / "bug-backlog.md"
    queue.parent.mkdir(parents=True)
    queue.write_text("line1\n", encoding="utf-8")
    cli = _fake_prune_cli(tmp_path, exit_code=1)
    args = _ns(repo_root=str(tmp_path), prune_cli=str(cli), queue=["state/bug-backlog.md"])
    assert _mod._cmd_queue_prune_sweep(args) == 1


def test_queue_prune_sweep_neither_leg_present_is_loud(tmp_path, capsys):
    # A migrated-away-from AND never-YAML-adopted repo (or a plain wrong
    # --repo-root) -- neither the legacy markdown paths nor the YAML family
    # directories exist. This must be a loud, distinguishable line, never a
    # bare exit-0 silent no-op (the exact defect this repoint closes).
    args = _ns(repo_root=str(tmp_path), prune_cli=None, queue=None)
    rc = _mod._cmd_queue_prune_sweep(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "no legacy markdown queues and no YAML queue families found under" in out
    assert "verify repo_root" in out


def test_queue_prune_sweep_yaml_leg_invokes_wrapper_when_family_present(tmp_path, capsys):
    # A migrated (YAML-only) repo: state/bug-backlog/ exists -> the YAML leg
    # must dispatch prune-closed-bugs.py rather than silently reporting a
    # vacuous legacy-only success.
    bug_dir = tmp_path / "state" / "bug-backlog"
    bug_dir.mkdir(parents=True)
    (bug_dir / "2026-01-01-x.yaml").write_text("status: closed\n", encoding="utf-8")

    fake_cli = _BIN_DIR / "prune-closed-bugs.py"
    assert fake_cli.is_file(), "prune-closed-bugs.py must exist for this to be a real wiring check"

    calls = []

    class _FakeSubprocess:
        # Rebinding _gates_mod.subprocess to this stand-in (rather than
        # mutating the real, process-shared `subprocess` module's `.run`
        # attribute) keeps the fake scoped to this test's own module
        # reference. The actual spawn now lives in
        # coordinator_core.ops.updatedocs_gates._run (2026-08-06
        # updatedocs-gates-structured-verdicts port), not in
        # update-docs-probes.py itself -- _mod carries no `subprocess`
        # attribute of its own to rebind.
        @staticmethod
        def run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.run([sys.executable, "-c", "print('fake prune-closed-bugs.py invoked')"], **kwargs)

    orig_subprocess = _gates_mod.subprocess
    _gates_mod.subprocess = _FakeSubprocess
    try:
        args = _ns(repo_root=str(tmp_path), prune_cli=None, queue=None)
        rc = _mod._cmd_queue_prune_sweep(args)
    finally:
        _gates_mod.subprocess = orig_subprocess

    assert rc == 0
    # The resolver may pick the wrapper's platform launcher (.cmd) over the .py.
    invoked = [c for c in calls if any(Path(str(a)).stem == fake_cli.stem for a in c[:2])]
    assert invoked, f"prune-closed-bugs.py was never dispatched; calls={calls!r}"
    assert "--repo-root" in invoked[0] and str(tmp_path) in invoked[0]


def test_queue_prune_sweep_yaml_leg_missing_wrapper_cli_fails_loud(tmp_path):
    # A YAML family directory is present but its bin/ ceremony wrapper is
    # missing -- must aggregate to a non-zero exit, never a silent skip.
    improvement_dir = tmp_path / "state" / "improvement-queue"
    improvement_dir.mkdir(parents=True)
    (improvement_dir / "2026-01-01-x.yaml").write_text("status: closed\n", encoding="utf-8")

    real_bin_dir = _mod._BIN_DIR
    fake_bin_dir = tmp_path / "fake-bin-dir-no-wrappers"
    fake_bin_dir.mkdir()

    _mod._BIN_DIR = fake_bin_dir
    try:
        args = _ns(repo_root=str(tmp_path), prune_cli=None, queue=None)
        rc = _mod._cmd_queue_prune_sweep(args)
    finally:
        _mod._BIN_DIR = real_bin_dir

    assert rc == 1


# ---------------------------------------------------------------------------
# distill-threshold
# ---------------------------------------------------------------------------


def _admissible_plans(root: Path, n: int) -> None:
    """Terminal plans of admission weight: the distill backlog the threshold counts (logs are triage-only)."""
    from coordinator_core.distill.manifest_schema import PLAN_ADMISSION_MIN_BYTES

    plans = root / "docs" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    body = "x" * (PLAN_ADMISSION_MIN_BYTES + 1)
    for i in range(n):
        (plans / f"2026-10-01-p{i}.md").write_text(f"---\nstatus: implemented\n---\n{body}\n", encoding="utf-8")


def _touch_md_files(dir_path: Path, n: int) -> None:
    dir_path.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (dir_path / f"2026-11-01-f{i}.md").write_text("---\nstatus: implemented\n---\nbody\n", encoding="utf-8")


def _write_dateless_log(root: Path) -> None:
    log = root / "state" / "distillation-log.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("# Columns: run | path | disposition | fate\n", encoding="utf-8")


def test_distill_threshold_under_threshold_no_fire(tmp_path, capsys):
    _write_dateless_log(tmp_path)
    _touch_md_files(tmp_path / "archive" / "daily-summaries", 3)
    args = _ns(repo_root=str(tmp_path), log_path=None)
    rc = _mod._cmd_distill_threshold(args)
    assert rc == 0
    assert "harvest threshold not met" in capsys.readouterr().out


def test_distill_threshold_count_fires(tmp_path, capsys):
    _write_dateless_log(tmp_path)
    _admissible_plans(tmp_path, 50)
    args = _ns(repo_root=str(tmp_path), log_path=None)
    rc = _mod._cmd_distill_threshold(args)
    assert rc == 1
    assert "harvest threshold met — total count 50 >= 50" in capsys.readouterr().out


def test_distill_threshold_dateless_log_count_20_fires(tmp_path):
    _write_dateless_log(tmp_path)
    _admissible_plans(tmp_path, 20)
    args = _ns(repo_root=str(tmp_path), log_path=None)
    assert _mod._cmd_distill_threshold(args) == 1


def test_distill_threshold_missing_log_counts_against_an_empty_baseline_and_fires(tmp_path, capsys):
    """An absent log is distill.scope's empty baseline (dd57eaf5f8): a fresh repo's backlog fires."""
    _admissible_plans(tmp_path, 60)
    args = _ns(repo_root=str(tmp_path), log_path=None)
    assert _mod._cmd_distill_threshold(args) == 1
    out = capsys.readouterr().out
    assert "harvest threshold met" in out


def test_distill_threshold_total_matches_distill_scope_scannable(tmp_path, capsys):
    from coordinator_core.ops.distill_scope import PM_RULING_2026_08_06_COHORT_SPECS, compute_scope

    _write_dateless_log(tmp_path)
    _admissible_plans(tmp_path, 21)
    (tmp_path / "docs" / "plans" / "2026-11-02-draft.md").write_text("---\nstatus: draft\n---\nbody\n", encoding="utf-8")
    args = _ns(repo_root=str(tmp_path), log_path=None)
    assert _mod._cmd_distill_threshold(args) == 1
    counts = compute_scope(tmp_path, run_id="t", cohort_specs=list(PM_RULING_2026_08_06_COHORT_SPECS), admit=True).counts
    scannable = counts["scannable"] + counts["deferred"]
    assert f"total count {scannable} >= 20" in capsys.readouterr().out
    assert scannable == 21


def test_distill_threshold_stale_log_fires(tmp_path):
    _touch_md_files(tmp_path / "archive" / "daily-summaries", 1)
    log = tmp_path / "state" / "distillation-log.md"
    log.parent.mkdir(parents=True)
    log.write_text("# Columns: run | path | disposition | fate\n\n## Run 2020-01-01-00h00\n- archive/specs/x.md -> DISTILLED, promoted (run: 2020-01-01-00h00)\n", encoding="utf-8")
    args = _ns(repo_root=str(tmp_path), log_path=None)
    assert _mod._cmd_distill_threshold(args) == 1


def test_distill_threshold_recent_log_no_fire(tmp_path):
    from datetime import datetime, timezone

    _touch_md_files(tmp_path / "archive" / "daily-summaries", 1)
    log = tmp_path / "state" / "distillation-log.md"
    log.parent.mkdir(parents=True)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    log.write_text(f"# Columns: run | path | disposition | fate\n\n## Run {today}-00h00\n- archive/specs/x.md -> DISTILLED, promoted (run: {today}-00h00)\n", encoding="utf-8")
    args = _ns(repo_root=str(tmp_path), log_path=None)
    assert _mod._cmd_distill_threshold(args) == 0


def test_distill_threshold_legacy_pipe_table_log_is_not_never(tmp_path, capsys):
    """A legacy pipe-delimited log (no `## Run YYYY-MM-DD` header, just bare
    `| date | action | ... |` rows) must not be read as "no distillation date
    found" — 2026-08-06 example-market-data-repo-em Defect 3: a real, dated,
    47-row legacy log reported "never" because the reader only recognized the
    canonical header shape. Regression for `_LEGACY_ROW_DATE_RE`."""
    _touch_md_files(tmp_path / "archive" / "daily-summaries", 1)
    log = tmp_path / "state" / "distillation-log.md"
    log.parent.mkdir(parents=True)
    log.write_text(
        "| date | action | path | last_sha | belongs_to_spec | reason |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| 2020-01-01 | harvest | archive/specs/foo.md | abc123 | | some reason |\n"
        "| 2020-01-02 | delete | archive/specs/bar.md | def456 | | some reason |\n",
        encoding="utf-8",
    )
    args = _ns(repo_root=str(tmp_path), log_path=None)
    rc = _mod._cmd_distill_threshold(args)
    out = capsys.readouterr().out
    assert "never" not in out
    assert rc == 1  # last legacy date (2020-01-02) is > 14 days ago -> fires


# ---------------------------------------------------------------------------
# CLI smoke test — argparse wiring end-to-end
# ---------------------------------------------------------------------------


def test_cli_subcommand_smoke(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(_BIN_DIR / "update-docs-probes.py"), "fresh-scaffold-probe", "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )  # popup-intentional-last-resort — test-only subprocess, no headless-parent focus-steal concern
    assert proc.returncode == 1  # cwd guard falls through (no CLAUDE.md/.git)


# ---------------------------------------------------------------------------
# snippet-sync-sweep retirement shim
# ---------------------------------------------------------------------------


def test_retired_snippet_sync_sweep_verb_is_still_accepted(tmp_path):
    """The retired verb must keep exiting 0, not argparse's exit-2 "invalid
    choice".

    The caller lives in another repo (coordinator-content-repo `coordinator/commands/
    update-docs.md` Phase 11b), so dropping the verb outright would break
    `/update-docs` for every user until DoE lands a matching edit. This test
    is the contract that keeps the two repos independently deployable while
    that edit is outstanding — delete it in the same change that deletes the
    shim, once Phase 11b no longer names the verb.
    """
    proc = subprocess.run(
        [sys.executable, str(_BIN_DIR / "update-docs-probes.py"), "snippet-sync-sweep"],
        capture_output=True,
        text=True,
        check=False,
    )  # popup-intentional-last-resort — test-only subprocess, no headless-parent focus-steal concern
    assert proc.returncode == 0, (
        "the retired verb must no-op, not exit 2 — a DoE-side Phase 11b run "
        f"would break.\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
    )
    assert "retired" in proc.stderr.lower(), (
        "the no-op must say so on stderr; a silent pass reads as a probe that "
        f"ran and found nothing.\nstderr: {proc.stderr}"
    )


def test_retired_snippet_sync_sweep_spawns_no_shell():
    """No `bash`/`sh` spawn survives anywhere in this module.

    The sweep's Windows-side interpreter resolution was agent-klabauter's last
    unsanctioned bash dependency (CLAUDE.md § Runtime conventions enumerates
    the sanctioned sites; this was not among them). Pinned as a test because
    the retirement shim keeps the VERB alive, and a future reader restoring a
    body behind that verb is the plausible way the dependency comes back.
    """
    source = (_BIN_DIR / "update-docs-probes.py").read_text(encoding="utf-8")
    code_lines = [
        line for line in source.splitlines()
        if not line.lstrip().startswith("#")
    ]
    for needle in ('"bash"', "'bash'", 'which("sh")', "which('sh')", '"sh"'):
        offenders = [line for line in code_lines if needle in line]
        assert not offenders, f"shell spawn reintroduced ({needle}): {offenders}"


# ---------------------------------------------------------------------------
# updatedocs.gates default invocation read through a pipe
# ---------------------------------------------------------------------------

_PIPE_CHILD = """
import asyncio, json, sys
from coordinator_core import ipc
ipc.allow_unstamped_dispatch()
msg = {"jsonrpc": "2.0", "id": 1, "method": "updatedocs.gates",
       "_origin_worktree": sys.argv[2], "params": {"repo_root": sys.argv[1]}}
sys.stdout.write(json.dumps(asyncio.run(ipc.dispatch_message(msg))))
"""


def test_gates_default_invocation_piped_to_a_reader_carries_result(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("x", encoding="utf-8")
    repo = Path(__file__).resolve().parents[3]
    proc = subprocess.run(
        [sys.executable, "-c", _PIPE_CHILD, str(tmp_path), str(repo)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=repo,
        check=False,
    )  # popup-intentional-last-resort — test-only subprocess, no headless-parent focus-steal concern
    import json

    envelope = json.loads(proc.stdout)
    assert "error" not in envelope, envelope
    assert "result" in envelope
    assert envelope["result"]["gates"]
