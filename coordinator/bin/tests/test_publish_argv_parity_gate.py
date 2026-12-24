"""test_publish_argv_parity_gate -- wiring and behaviour tests for
`dispatch_end_of_run_argv_parity_gate`, the publish-side call site for C1's
`directive_cli_arity.argv_parity_report`.

Spec backlink: C4 of
`docs/plans/2026-08-15-bind-the-klabauter-publish-rows-into-a-parity-group.md`.

This gate runs C1's static AST oracle against each distinct ASSEMBLED
DESTINATION repo root (`<root>/coordinator_core` paired with
`<root>/coordinator/bin`), once per end-of-run, the exact tree the
klabauter mirror's consumers execute. It closes the 2026-08-15 live
incident's blind spot: nothing previously checked whether a published
mirror's argv emitter and its argv-parsing entrypoint agree.

Covers: direct wiring (called from `main()`, verdict reaches `gates_ok`),
the exit-2 path on a synthetic skewed destination tree for BOTH
`unaccepted` and `undeclared_required`, non-degradation under `--target`,
and that `--dry-run` never reaches it.

Run: python -m pytest coordinator/bin/tests/test_publish_argv_parity_gate.py -q
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

# `_init_committed_git_repo` (below) spawns real `git` subprocesses, needed
# only for `TestArgvParityGateMainWiring`'s DR-445 throwaway-clone
# fixtures — module-scoped since pytest markers don't compose per-class
# here without also gating every other (non-spawning) class in this file,
# and a stray extra `cadence`/`spawns_process` marker on an already-fast
# unit test is harmless.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
from round_stage_fake import make_stage_fake  # noqa: E402


def _init_committed_git_repo(root: Path) -> None:
    """DR-445 (docs/decisions/DR-445-publish-assembles-in-a-throwaway-and-
    moves-once.md): `main()` now clones every touched destination repo root
    into a throwaway before running any end-of-run gate
    (`coordinator/lib/percolate/throwaway_tree.py::build_throwaway_tree`),
    which needs a REAL git repo with a committed HEAD to clone from — a
    requirement `TestArgvParityGateMainWiring`'s plain-directory fixtures
    (`_write_clean_tree`/`_write_unaccepted_tree`, authored before DR-445,
    when gates read `repo_root` directly) never had to satisfy."""

    def _git(*args: str) -> None:
        git_setup.run(
            ["git", *args],
            cwd=str(root),
            check=True,
            capture_output=True,
            creationflags=_NO_WINDOW,
        )

    _git("init", "-q", "-b", "main")
    _git("config", "user.email", "publish-argv-parity-gate-test@agent-klabauter.test")
    _git("config", "user.name", "Publish Argv Parity Gate Test")
    _git("config", "commit.gpgsign", "false")
    _git("add", "-A")
    _git("commit", "-q", "-m", "chore: init")
    # The publish round-source preflight and slot probe need a reachable
    # origin with a tip; use a sibling bare repo as that remote.
    bare = root.parent / (root.name + "-origin.git")
    git_setup.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(bare)],
        check=True, capture_output=True, creationflags=_NO_WINDOW,
    )
    _git("remote", "add", "origin", str(bare))
    _git("push", "-q", "origin", "main")
    _git("remote", "set-head", "origin", "main")
    _git("branch", "--set-upstream-to=origin/main", "main")


def _load_publish_module():
    spec = importlib.util.spec_from_file_location(
        "publish_argv_parity_gate_under_test", _BIN_DIR / "publish.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


_KNOWN_CLI_SOURCE = '''
import argparse


def build_parser():
    parser = argparse.ArgumentParser(prog="known-cli.py")
    parser.add_argument("--sid", default=None)
    parser.add_argument("--subject", required=True)
    return parser


if __name__ == "__main__":
    build_parser().parse_args()
'''


def _write(root: Path, rel: str, source: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _make_repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator" / "bin").mkdir(parents=True)
    return root


def _write_clean_tree(root: Path) -> None:
    _write(root, "src/readme.txt", "published source\n")
    _write(root, "coordinator/bin/known-cli.py", _KNOWN_CLI_SOURCE)
    _write(
        root,
        "coordinator_core/clean_assembler.py",
        '''
def build_directive(sid, subject):
    args = ["--sid", sid, "--subject", subject]
    return {"id": "d1", "cli": "known-cli", "args": args, "depends_on": None}
''',
    )


def _write_unaccepted_tree(root: Path) -> None:
    _write(root, "src/readme.txt", "published source\n")
    _write(root, "coordinator/bin/known-cli.py", _KNOWN_CLI_SOURCE)
    _write(
        root,
        "coordinator_core/unaccepted_assembler.py",
        '''
def build_directive(sid, subject):
    args = ["--sid", sid, "--subject", subject, "--not-declared-flag"]
    return {"id": "d1", "cli": "known-cli", "args": args, "depends_on": None}
''',
    )


def _write_undeclared_required_tree(root: Path) -> None:
    _write(root, "coordinator/bin/known-cli.py", _KNOWN_CLI_SOURCE)
    _write(
        root,
        "coordinator_core/missing_required_assembler.py",
        '''
def build_directive(sid):
    args = ["--sid", sid]
    return {"id": "d1", "cli": "known-cli", "args": args, "depends_on": None}
''',
    )


class TestEndOfRunArgvParityGateLeg:
    def test_clean_tree_passes(self, tmp_path):
        repo_root = _make_repo(tmp_path)
        _write_clean_tree(repo_root)

        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False)
        assert ok is True

    def test_unaccepted_flag_is_a_failure(self, tmp_path, capsys):
        repo_root = _make_repo(tmp_path)
        _write_unaccepted_tree(repo_root)

        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False)
        assert ok is False
        captured = capsys.readouterr()
        assert "argv-parity gate FAILED" in captured.err
        assert "--not-declared-flag" in captured.err

    def test_undeclared_required_flag_is_a_failure(self, tmp_path, capsys):
        repo_root = _make_repo(tmp_path)
        _write_undeclared_required_tree(repo_root)

        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False)
        assert ok is False
        captured = capsys.readouterr()
        assert "argv-parity gate FAILED" in captured.err
        assert "--subject" in captured.err

    def test_gate_still_fails_on_a_drifted_flag_after_a_warm_clean_round(self, tmp_path, capsys):
        repo_root = _make_repo(tmp_path)
        _write_clean_tree(repo_root)
        assert publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False) is True
        assert publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False) is True

        _write(
            repo_root,
            "coordinator_core/clean_assembler.py",
            '''
def build_directive(sid, subject):
    args = ["--sid", sid, "--subject", subject, "--drifted-flag"]
    return {"id": "d1", "cli": "known-cli", "args": args, "depends_on": None}
''',
        )
        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False)
        assert ok is False
        assert "--drifted-flag" in capsys.readouterr().err

    def test_non_degradation_under_target_filtered(self, tmp_path, capsys):
        """FAIL-HARD UNCONDITIONALLY (AC4) -- unlike the identity/install-doc
        legs, this gate must fail identically whether or not `--target`
        narrowed this invocation's row set. A `--target` subset publish is
        precisely how a partial/skewed mirror gets constructed."""
        repo_root = _make_repo(tmp_path)
        _write_unaccepted_tree(repo_root)

        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=True)
        assert ok is False
        captured = capsys.readouterr()
        assert "argv-parity gate FAILED" in captured.err
        assert "advisory" not in captured.err

    def test_unresolved_pairing_is_neither_pass_nor_fail_content_but_does_not_fail(self, tmp_path):
        repo_root = _make_repo(tmp_path)
        _write(
            repo_root,
            "coordinator_core/unresolvable_assembler.py",
            '''
def build_directive():
    return {"id": "d1", "cli": "no-such-cli", "args": ["--x"], "depends_on": None}
''',
        )

        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False)
        assert ok is True

    def test_multiple_repo_roots_worst_of_both(self, tmp_path):
        clean_root = _make_repo(tmp_path, "clean-repo")
        _write_clean_tree(clean_root)
        broken_root = _make_repo(tmp_path, "broken-repo")
        _write_unaccepted_tree(broken_root)

        ok = publish.dispatch_end_of_run_argv_parity_gate(
            [clean_root, broken_root], target_filtered=False
        )
        assert ok is False

    def test_origin_lookup_batched_once_across_all_failing_roots(self, tmp_path, monkeypatch):
        root_a = _make_repo(tmp_path, "broken-a")
        _write_unaccepted_tree(root_a)
        root_b = _make_repo(tmp_path, "broken-b")
        _write_undeclared_required_tree(root_b)

        calls: list = []
        original = publish._argv_parity_pairing_origin_batch_by_root

        def _spy(rel_modules_by_root):
            calls.append(dict(rel_modules_by_root))
            return original(rel_modules_by_root)

        monkeypatch.setattr(publish, "_argv_parity_pairing_origin_batch_by_root", _spy)

        ok = publish.dispatch_end_of_run_argv_parity_gate(
            [root_a, root_b], target_filtered=False
        )
        assert ok is False
        assert len(calls) == 1, f"expected exactly one batched origin-lookup call, got {len(calls)}"
        assert set(calls[0]) == {root_a, root_b}

    def test_missing_source_baseline_fails_hard(self, tmp_path, monkeypatch, capsys):
        repo_root = _make_repo(tmp_path)
        _write_clean_tree(repo_root)
        monkeypatch.setattr(
            publish, "_SOURCE_ARGV_PARITY_BASELINE_PATH", tmp_path / "no-such-baseline.json"
        )

        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False)
        assert ok is False
        captured = capsys.readouterr()
        assert "could not load its source-repo baseline" in captured.err

    def test_baseline_relative_skew_matching_baseline_passes(self, tmp_path, monkeypatch):
        repo_root = _make_repo(tmp_path)
        _write_unaccepted_tree(repo_root)
        baseline_path = tmp_path / "baseline.json"
        baseline_path.write_text(
            json.dumps(
                {
                    "entries": [
                        {
                            "module": "coordinator_core/unaccepted_assembler.py",
                            "directive_id": "d1",
                            "cli": "known-cli",
                            "unresolved": False,
                            "unaccepted": ["--not-declared-flag"],
                            "undeclared_required": [],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(publish, "_SOURCE_ARGV_PARITY_BASELINE_PATH", baseline_path)

        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False)
        assert ok is True

    def test_partial_baseline_match_still_fails_on_the_new_token(self, tmp_path, monkeypatch, capsys):
        repo_root = _make_repo(tmp_path)
        _write(repo_root, "coordinator/bin/known-cli.py", _KNOWN_CLI_SOURCE)
        _write(
            repo_root,
            "coordinator_core/two_flag_assembler.py",
            '''
def build_directive(sid, subject):
    args = [
        "--sid", sid, "--subject", subject,
        "--not-declared-flag", "--also-new-flag",
    ]
    return {"id": "d1", "cli": "known-cli", "args": args, "depends_on": None}
''',
        )
        baseline_path = tmp_path / "baseline.json"
        baseline_path.write_text(
            json.dumps(
                {
                    "entries": [
                        {
                            "module": "coordinator_core/two_flag_assembler.py",
                            "directive_id": "d1",
                            "cli": "known-cli",
                            "unresolved": False,
                            "unaccepted": ["--not-declared-flag"],
                            "undeclared_required": [],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(publish, "_SOURCE_ARGV_PARITY_BASELINE_PATH", baseline_path)

        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False)
        assert ok is False
        captured = capsys.readouterr()
        assert "argv-parity gate FAILED" in captured.err
        assert "--also-new-flag" in captured.err
        assert "--not-declared-flag" not in captured.err

    def test_origin_tag_reports_destination_only_for_non_git_tree(self, tmp_path, capsys):
        repo_root = _make_repo(tmp_path)
        _write_unaccepted_tree(repo_root)

        ok = publish.dispatch_end_of_run_argv_parity_gate([repo_root], target_filtered=False)
        assert ok is False
        captured = capsys.readouterr()
        assert "origin" in captured.err or "unknown-origin" in captured.err


class _StubAgentKlabauter:

    def resolve_target(self, store, name):
        return {
            "hooks": [],
            "file_surface": {"include_extensions": ["*.md", "*.py"]},
            "guards": [],
            "inject": [],
        }

    def run_percolate(self, store_path, target, target_root, phase, **kwargs):
        return {"phase": phase, "guard_results": [], "rename_manifest": None, "restored_native": []}

    def iter_surface_files(self, root, **kwargs):
        return iter(())

    def run_identity_check(self, dest):
        return {"ran": True, "skipped": False, "exit_code": 0, "findings": "clean"}

    def run_parse_sweep(self, repo_root, **_):
        return type("ParseResult", (), {"ok": True, "failures": [], "scanned": 0})()

    def enumerate_gate_entrypoints(self, repo_root):
        return ()


def _fake_process_target_succeeds(target, setup_dir, totals, **kwargs):
    # DR-445 (docs/decisions/DR-445-publish-assembles-in-a-throwaway-and-
    # moves-once.md): returning `None` here (as this fake used to) makes
    # `_run_round_dr445` fall back to an EMPTY `StagedRowResult` (its own
    # "a test double that advances totals.processed without returning a
    # StagedRowResult" carve-out). For a TOPLEVEL row (`target.dest_dir ==
    # repo_root`, exactly this file's fixture shape) that empty staging dir
    # gets overlaid onto the throwaway clone's ROOT — wholesale replacing
    # the entire assembled tree with nothing, silently erasing the fixture
    # content (`coordinator_core/*_assembler.py`, `coordinator/bin/known-
    # cli.py`) the argv-parity gate exists to read. A real `process_target`
    # never returns `None` on a real run's success path — this fake must
    # actually stage a copy of the row's already-published content (this
    # fixture never changes anything; it just needs to survive the
    # overlay) so the throwaway the gate reads matches `target.dest_dir`.
    import shutil
    import tempfile as _tempfile

    staging_dir = Path(
        _tempfile.mkdtemp(prefix=f".{target.dest_dir.name}.publish-staging-", dir=str(target.dest_dir.parent))
    )
    for entry in target.dest_dir.iterdir():
        if entry.name == ".git":
            continue
        dest_entry = staging_dir / entry.name
        if entry.is_dir():
            shutil.copytree(entry, dest_entry)
        else:
            shutil.copy2(entry, dest_entry)

    totals.processed += 1
    return publish.StagedRowResult(
        staging_dir=staging_dir,
        row_visited=set(),
        row_changed_files=None,
        row_removed_files=set(),
        row_published_files=set(),
        report_text="",
        synced=0,
        deleted=0,
    )


def _stub_dest_refresh(monkeypatch) -> None:
    publish._bootstrap_engine()
    from percolate import dest_refresh as _dest_refresh

    monkeypatch.setattr(
        _dest_refresh,
        "refresh_dest_from_origin",
        lambda repo_root, *, out, err, source_root=None, source_ref="HEAD": _dest_refresh.RefreshResult(
            Path(repo_root), ok=True, branch="main", upstream="origin/main"
        ),
    )


def _wire_main_preconditions(monkeypatch, *, setup_dir: Path, rows: list) -> None:
    # The dry-refire leg runs the real engine against live repo state; this
    # file pins only the argv-parity gate's wiring, so the leg is stubbed.
    from coordinator_core.publish import dry_refire_gate

    monkeypatch.setattr(dry_refire_gate, "run", lambda root, data_root=None: dry_refire_gate.DryRefireVerdict(ok=True))
    _stub_dest_refresh(monkeypatch)
    percolate_root = setup_dir.parent
    monkeypatch.setattr(
        publish, "_resolve_percolate_root_and_rung", lambda **kwargs: (percolate_root, "test-rung")
    )
    monkeypatch.setattr(
        publish, "load_targets", lambda setup_dir, target_filter="", **kwargs: rows
    )
    monkeypatch.setattr(publish, "locate_percolate_store", lambda setup_dir: setup_dir / "store.yaml")
    monkeypatch.setattr(publish, "_import_agent_klabauter_percolate", lambda: _StubAgentKlabauter())
    monkeypatch.setattr(publish, "assert_percolate_store_ready", lambda agent_klabauter_root, store_path: {"targets": {}})
    monkeypatch.setattr(publish, "check_identity_file_present", lambda *a, **k: None)
    monkeypatch.setattr(publish, "check_identity_file_safe", lambda *a, **k: None)
    monkeypatch.setattr(
        publish,
        "parse_percolate_identity",
        lambda *a, **k: publish.PercolateIdentity(review=["test-machine-slug"]),
    )
    monkeypatch.setattr(publish, "_import_publish_sync", lambda setup_dir: object())
    monkeypatch.setattr(publish, "check_publish_sync_contract", lambda *a, **k: None)
    monkeypatch.setattr(publish, "process_target", make_stage_fake(publish, changed_known=False))


def _single_row(name: str, repo_root: Path) -> list:
    return [f"{name}|mirror|{repo_root / 'src'}|{repo_root}"]


class TestArgvParityGateMainWiring:
    def test_full_run_unaccepted_flag_exits_2(self, tmp_path, monkeypatch, capsys):
        setup_dir = tmp_path / "percolate-root" / "setup"
        setup_dir.mkdir(parents=True)
        repo_root = tmp_path / "dest-repo"
        _write_unaccepted_tree(repo_root)
        _init_committed_git_repo(repo_root)

        _wire_main_preconditions(monkeypatch, setup_dir=setup_dir, rows=_single_row("t", repo_root))
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        rc = publish.main([])
        assert rc == 2
        captured = capsys.readouterr()
        assert "argv-parity gate FAILED" in captured.err

    def test_full_run_clean_tree_passes(self, tmp_path, monkeypatch):
        setup_dir = tmp_path / "percolate-root" / "setup"
        setup_dir.mkdir(parents=True)
        repo_root = tmp_path / "dest-repo"
        _write_clean_tree(repo_root)
        _init_committed_git_repo(repo_root)

        _wire_main_preconditions(monkeypatch, setup_dir=setup_dir, rows=_single_row("t", repo_root))
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        rc = publish.main([])
        assert rc == 0

    def test_target_filtered_run_still_fails_hard(self, tmp_path, monkeypatch, capsys):
        setup_dir = tmp_path / "percolate-root" / "setup"
        setup_dir.mkdir(parents=True)
        repo_root = tmp_path / "dest-repo"
        _write_unaccepted_tree(repo_root)
        _init_committed_git_repo(repo_root)

        _wire_main_preconditions(monkeypatch, setup_dir=setup_dir, rows=_single_row("engine-row", repo_root))
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        rc = publish.main(["engine-row"])
        assert rc == 2
        captured = capsys.readouterr()
        assert "argv-parity gate FAILED" in captured.err

    def test_dry_run_never_fires_the_leg(self, tmp_path, monkeypatch, capsys):
        setup_dir = tmp_path / "percolate-root" / "setup"
        setup_dir.mkdir(parents=True)
        repo_root = tmp_path / "dest-repo"
        _write_unaccepted_tree(repo_root)

        _wire_main_preconditions(monkeypatch, setup_dir=setup_dir, rows=_single_row("t", repo_root))
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        rc = publish.main(["--dry-run"])
        assert rc == 0
        captured = capsys.readouterr()
        assert "argv-parity gate" not in captured.err
