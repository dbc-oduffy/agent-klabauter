
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _init_git_repo(root: Path) -> None:
    # IDEMPOTENT ON PURPOSE. This helper is called from inside the
    # monkeypatched `load_targets` fake, so it runs once per RESOLUTION, not
    # once per test. `publish.py` resolves targets twice now -- `main()` with
    # the `--target` filter, and `_declared_repo_roots_carrying_
    # coordinator_core` unfiltered -- so a second call re-seeded an already
    # committed repo and `git commit` failed "nothing to commit, working tree
    # clean". Guarding here rather than counting call sites: a fixture that
    # cannot be invoked twice encodes a production call count no test should
    # be asserting by accident.
    if (root / ".git").is_dir():
        return
    def _git(*args: str) -> None:
        git_setup.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            check=True,
            creationflags=_NO_WINDOW,
        )

    _git("init", "-b", "main")
    _git("config", "user.email", "publish-percolate-push-nudge-test@agent-klabauter.test")
    _git("config", "user.name", "Publish Percolate Push Nudge Test")
    _git("config", "commit.gpgsign", "false")
    keeper = root / ".gitkeep"
    keeper.write_text("", encoding="utf-8")
    _git("add", ".gitkeep")
    _git("commit", "-m", "chore: init")
    _git("remote", "add", "origin", str(root))
    _git("fetch", "--no-tags", "origin")
    _git("branch", "--set-upstream-to=origin/main", "main")


def _load_publish_module():
    spec = importlib.util.spec_from_file_location(
        "publish_percolate_push_nudge_under_test", _BIN_DIR / "publish.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()

_ROW_NAMES = ["row-a"]

_END_OF_RUN_GATE_NAMES = (
    "dispatch_end_of_run_identity_check",
    "dispatch_end_of_run_install_doc_payload_check",
    "dispatch_end_of_run_unscanned_published_check",
    "dispatch_end_of_run_function_gate",
    "dispatch_end_of_run_entrypoint_gate",
    "dispatch_end_of_run_argv_parity_gate",
)


def _wire_common_fakes(
    monkeypatch,
    tmp_path,
    *,
    fail_row: bool = False,
    rows: "list[str] | None" = None,
    sigils: "dict[str, str] | None" = None,
):
    def fake_row(name: str) -> str:
        src = tmp_path / f"src-{name}"
        dst = tmp_path / f"dst-{name}"
        src.mkdir(parents=True, exist_ok=True)
        dst.mkdir(parents=True, exist_ok=True)
        _init_git_repo(dst)
        return f"{name}|mirror|{src}|{dst}"

    monkeypatch.setattr(
        publish, "_resolve_percolate_root_and_rung", lambda **kw: (tmp_path, "test-rung")
    )
    _rows = rows if rows is not None else _ROW_NAMES
    monkeypatch.setattr(
        publish, "load_targets", lambda setup_dir, target_filter=None, **_: [
            fake_row(n) for n in _rows
        ]
    )
    # The dest-sigil map is how the next-step block groups rows by
    # DESTINATION rather than per row; default {} models plain rows that
    # share no mirror.
    monkeypatch.setattr(
        publish, "raw_dest_sigil_by_name", lambda setup_dir, **_: dict(sigils or {})
    )

    class _FakeAgentKlabauter:
        def resolve_target(self, store, name):
            raise KeyError(name)

        def run_parse_sweep(self, repo_root, **_):
            return type("ParseResult", (), {"ok": True, "failures": [], "scanned": 0})()

        def enumerate_gate_entrypoints(self, repo_root):
            return ()

    monkeypatch.setattr(publish, "_clone_round_mirrors", lambda keys, setup_dir, round_timings=None: None)
    monkeypatch.setattr(publish, "_import_agent_klabauter_percolate", lambda: _FakeAgentKlabauter())
    monkeypatch.setattr(publish, "assert_percolate_store_ready", lambda engine_agent_klabauter, path: {})
    monkeypatch.setattr(publish, "locate_percolate_store", lambda setup_dir: tmp_path / "store.yaml")
    monkeypatch.setattr(publish, "resolve_percolate_identity_path", lambda setup_dir: tmp_path / "id")
    monkeypatch.setattr(publish, "check_identity_file_present", lambda path, setup_dir: tmp_path / "id")
    monkeypatch.setattr(publish, "check_identity_file_safe", lambda path: None)
    monkeypatch.setattr(
        publish,
        "parse_percolate_identity",
        lambda path: publish.PercolateIdentity(review=["dummy-pattern"]),
    )
    monkeypatch.setattr(publish, "_resolve_publish_sync_module_path", lambda setup_dir: tmp_path / "publish_sync.py")
    monkeypatch.setattr(publish, "_import_publish_sync", lambda setup_dir: object())
    monkeypatch.setattr(publish, "check_publish_sync_contract", lambda *a, **k: None)
    monkeypatch.setattr(publish, "dispatch_end_of_run_identity_check", lambda *a, **k: True)
    monkeypatch.setattr(publish, "dispatch_end_of_run_install_doc_payload_check", lambda *a, **k: True)
    monkeypatch.setattr(publish, "dispatch_end_of_run_unscanned_published_check", lambda *a, **k: True)
    monkeypatch.setattr(
        publish, "compute_delta_invalidation_signature", lambda store_path, engine_ctx: "fixed-sig"
    )
    monkeypatch.setattr(publish, "report_candidate_divergence", lambda repo_root: None)
    monkeypatch.setattr(publish, "write_publish_provenance_record", lambda **kwargs: None)
    for gate_name in _END_OF_RUN_GATE_NAMES:
        monkeypatch.setattr(publish, gate_name, lambda *a, **k: True)

    def fake_process_target(target, setup_dir, totals, **kwargs):
        if fail_row:
            raise SystemExit(1)
        totals.processed += 1
        staging_dir = Path(
            tempfile.mkdtemp(prefix=f".{target.dest_dir.name}.publish-staging-", dir=str(target.dest_dir.parent))
        )
        (staging_dir / "payload.txt").write_text("published\n", encoding="utf-8", newline="\n")
        return publish.StagedRowResult(
            staging_dir=staging_dir,
            row_visited=set(),
            row_changed_files=None,
            row_removed_files=set(),
            row_published_files={Path("payload.txt")},
            report_text="",
            synced=1,
            deleted=0,
        )

    monkeypatch.setattr(publish, "process_target", fake_process_target)


def test_clean_round_names_percolate_push_with_resolved_target(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _wire_common_fakes(monkeypatch, tmp_path)

    rc = publish.main([_ROW_NAMES[0]])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert rc == 0
    assert "Next step: this round is committed locally, not pushed." in combined
    assert "percolate-push" in combined


def test_failed_end_of_run_gate_prints_no_next_step_and_no_landed_text(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _wire_common_fakes(monkeypatch, tmp_path)
    monkeypatch.setattr(publish, "dispatch_end_of_run_function_gate", lambda *a, **k: False)

    rc = publish.main([_ROW_NAMES[0]])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert rc == 2
    assert "Next step:" not in combined
    assert "percolate-push" not in combined
    assert "To publish" not in combined
    assert "row-a: PUBLISHED" not in combined
    assert "row-a: REFUSED" in combined
    assert "rows landed" not in combined


def test_dry_run_does_not_print_next_step(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _wire_common_fakes(monkeypatch, tmp_path)

    publish.main([_ROW_NAMES[0], "--dry-run"])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert "Done." in combined
    assert "Next step:" not in combined
    assert "percolate-push" not in combined


def test_failed_row_does_not_print_next_step(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _wire_common_fakes(monkeypatch, tmp_path, fail_row=True)

    publish.main([_ROW_NAMES[0]])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert "Rows FAILED:" in combined
    assert "Next step:" not in combined
    assert "percolate-push" not in combined


def test_mirror_rows_collapse_to_one_line_naming_the_mirror_key(
    monkeypatch, tmp_path, capsys
):
    mirror_rows = ["klab-bin", "klab-lib", "klab"]
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _wire_common_fakes(
        monkeypatch,
        tmp_path,
        rows=mirror_rows,
        sigils={n: "publish-mirror:klab-mirror" for n in mirror_rows},
    )

    rc = publish.main([])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert rc == 0, combined[-3000:]
    next_step_lines = [ln for ln in combined.splitlines() if "Next step:" in ln]
    assert len(next_step_lines) == 1, next_step_lines
    # The token must be a REGISTERED ROW NAME, never the mirror key: mirror
    # keys are not percolate targets, and emitting one produced a live
    # MISSING_TARGET_ENTRY. Shortest-then-lexicographic picks the base row.
    assert "percolate-push klab" in next_step_lines[0]
    assert "klab-mirror" not in combined
    for _row in ("klab-bin", "klab-lib"):
        assert f"percolate-push {_row}" not in combined


def test_non_mirror_rows_keep_their_own_lines(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _wire_common_fakes(monkeypatch, tmp_path, rows=["solo-a", "solo-b"], sigils={})

    publish.main([])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    next_step_lines = [ln for ln in combined.splitlines() if "Next step:" in ln]
    assert len(next_step_lines) == 2, next_step_lines
    assert "percolate-push solo-a" in combined
    assert "percolate-push solo-b" in combined


def test_clean_round_prints_the_exact_push_command_for_the_committed_repo(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _wire_common_fakes(monkeypatch, tmp_path)

    rc = publish.main([_ROW_NAMES[0]])
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.startswith("To publish")]

    assert rc == 0
    assert lines == [
        f"To publish (commit-only round, nothing pushed) -- REQUIRED next step; "
        f"klabauter-promote refuses until it lands: "
        f"git -C {tmp_path / 'dst-row-a'} push origin main"
    ]


def test_no_commit_round_prints_neither_not_pushed_nor_next_step(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _wire_common_fakes(monkeypatch, tmp_path)

    publish.main([_ROW_NAMES[0], "--no-commit"])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert "not pushed" not in combined
    assert "Next step:" not in combined


@pytest.mark.parametrize("mode", ["failed", "dry-run"])
def test_no_push_command_on_failure_or_dry_run(monkeypatch, tmp_path, capsys, mode):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    _wire_common_fakes(monkeypatch, tmp_path, fail_row=(mode == "failed"))

    publish.main([_ROW_NAMES[0]] + (["--dry-run"] if mode == "dry-run" else []))
    captured = capsys.readouterr()

    assert "To publish" not in captured.out + captured.err


def test_push_command_helper_skips_detached_and_headless_repos(tmp_path):
    detached = tmp_path / "d"
    (detached / ".git").mkdir(parents=True)
    (detached / ".git" / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")
    assert publish._committed_branch_push_commands([detached, tmp_path / "missing"]) == []
