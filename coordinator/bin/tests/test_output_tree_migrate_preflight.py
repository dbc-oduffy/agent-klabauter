"""output-tree-migrate preflight: uncommitted entries, live runs, readers report and bounded enumeration."""
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

_SCRIPT = Path(__file__).resolve().parents[1] / "output-tree-migrate.py"
_NC = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PLAN_A = "docs/plans/2026-11-01-alpha.md"
PLAN_B = "docs/plans/2026-11-02-beta.md"
B_MOVED = "docs/plans/2026-11/2026-11-02-beta.md"


@pytest.fixture(scope="module")
def mig():
    spec = importlib.util.spec_from_file_location("output_tree_migrate_pf", str(_SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True, creationflags=_NC).stdout


def _write(repo: Path, rel: str, text: str = "x\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c")


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    _write(tmp_path, PLAN_A)
    _write(tmp_path, PLAN_B)
    _write(tmp_path, "coordinator/hooks/h.py", "G = 'docs/plans/*.md'\n")
    _write(tmp_path, "coordinator/lib/l.py", "X = 'docs/plans/x'\n")
    _commit(tmp_path)
    return tmp_path


def _run(mig, repo, *argv, capsys):
    rc = mig.main([*argv, "--repo-root", str(repo)])
    return rc, capsys.readouterr()


@pytest.mark.parametrize("state", ["unstaged", "staged", "untracked"])
def test_uncommitted_entry_is_skipped_and_the_rest_move(mig, repo, capsys, state):
    target = PLAN_A
    if state == "untracked":
        target = "docs/plans/2026-11-03-new.md"
    _write(repo, target, "changed\n")
    if state == "staged":
        _git(repo, "add", target)
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and f"skipped: {target} -- uncommitted: {state}" in out.out
    assert (repo / target).is_file() and (repo / B_MOVED).is_file()


def test_untracked_file_below_a_folder_skips_the_folder(mig, repo, capsys):
    _write(repo, "docs/plans/2026-11-04-run/a.md")
    _commit(repo)
    _write(repo, "docs/plans/2026-11-04-run/deep/b.md")
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and "skipped: docs/plans/2026-11-04-run -- uncommitted" in out.out
    assert (repo / "docs/plans/2026-11-04-run/a.md").is_file()


def test_dirty_and_staged_files_in_other_trees_do_not_block(mig, repo, capsys):
    _write(repo, "coordinator/hooks/h.py", "changed\n")
    _write(repo, "s.txt")
    _git(repo, "add", "s.txt")
    _write(repo, "state/sizings/2026-01-01-dirty.md")
    rc, _ = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and (repo / B_MOVED).is_file()


def test_uncommitted_redirects_refuses_only_that_tree(mig, repo, capsys):
    _write(repo, "docs/plans/REDIRECTS.md")
    _write(repo, "state/sizings/2026-01-01-s.md")
    _git(repo, "add", "state/sizings")
    _git(repo, "commit", "-qm", "s")
    rc, out = _run(mig, repo, "--all", capsys=capsys)
    assert rc == 1 and "refused: docs/plans" in out.out
    assert (repo / PLAN_A).is_file()
    assert (repo / "state/sizings/2026-01/2026-01-01-s.md").is_file()


def test_paths_and_names_of_live_runs_are_skipped(mig, repo, capsys):
    _write(repo, "docs/plans/2026-11-05-named.md")
    _write(repo, "docs/plans/live-run.md")
    _commit(repo)
    _write(repo, "state/warp/live-run/briefs/c.md", f"see `{PLAN_A}`.\n")
    _write(repo, "state/warp/halted-run/run-outcome.json", "{}")
    _write(repo, "state/warp/halted-run/halted.json",
           json.dumps({"plan": "docs\\plans\\2026-11-05-named.md"}))
    _write(repo, "state/warp/done-run/run-outcome.json", json.dumps({"plan": PLAN_B}))
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0
    assert f"skipped: {PLAN_A} -- named by live run live-run" in out.out
    assert "skipped: docs/plans/live-run.md -- named by live run live-run" in out.out
    assert "2026-11-05-named.md -- named by live run halted-run" in out.out
    assert (repo / PLAN_A).is_file() and (repo / B_MOVED).is_file()


@pytest.mark.parametrize("state", ["landed", "shipped", "closed", "abandoned"])
def test_tracked_outcome_ends_a_run(mig, repo, capsys, state):
    _write(repo, "state/warp/r1/ask.md", PLAN_A)
    _write(repo, "state/run-evidence/r1/outcome.json", json.dumps({"state": state}))
    rc, _ = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and not (repo / PLAN_A).exists()


@pytest.mark.parametrize("marker", ["kept.json", "withheld-own-delta.json", "withheld-prints.json"])
@pytest.mark.parametrize("state, held", [("abandoned", {PLAN_B}), ("landed", {PLAN_B}), ("halted", {PLAN_A, PLAN_B})])
def test_an_ended_run_holds_only_the_paths_of_its_kept_work(mig, repo, capsys, marker, state, held):
    _write(repo, "docs/plans/r1.md")
    _commit(repo)
    _write(repo, "state/warp/r1/ask.md", PLAN_A)
    _write(repo, "state/warp/r1/halted.json", "{}")
    _write(repo, f"state/warp/r1/{marker}", json.dumps({"paths": {PLAN_B: {"blob": "0" * 40}}}))
    _write(repo, "state/run-evidence/r1/outcome.json", json.dumps({"state": state}))
    rc, _ = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and {p for p in (PLAN_A, PLAN_B) if (repo / p).exists()} == held
    assert (repo / "docs/plans/r1.md").exists() is (state == "halted")


def test_kept_work_without_a_tracked_outcome_leaves_the_run_live(mig, repo, capsys):
    _write(repo, "state/warp/r1/ask.md", PLAN_A)
    _write(repo, "state/warp/r1/kept.json", "{}")
    _run(mig, repo, "docs/plans", capsys=capsys)
    assert (repo / PLAN_A).is_file()


OLD, NEW = "ask-20260105T133231-649643", "ask-20990105T133231-649643"


@pytest.mark.parametrize("run, files, held", [
    (OLD, {}, False),
    (NEW, {}, True),
    ("no-date-in-the-id", {}, True),
    (OLD, {"run-stage.json": {"stage": "executing", "session_id": "s1"}}, True),
    (OLD, {"halted.json": {"status": "halted", "halted": "usage_limit"}}, True),
    (OLD, {"halted.json": {"status": "resumed"}}, True),
    (OLD, {"halted.json": {"status": "closed"}}, False),
    (OLD, {"halted.json": "not json"}, True),
    (OLD, {"run-stage.json": "not json"}, True),
    (OLD, {"run-stage.json": "[]"}, True),
])
def test_an_old_run_nobody_owns_releases_its_paths(mig, repo, capsys, run, files, held):
    _write(repo, f"state/warp/{run}/run.json", json.dumps({"all_of_pm_ask": True, "sizing_rel": PLAN_A}))
    for name, data in files.items():
        _write(repo, f"state/warp/{run}/{name}", data if isinstance(data, str) else json.dumps(data))
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and (repo / PLAN_A).is_file() is held
    assert (f"named by live run {run}" in out.out) is held


@pytest.mark.parametrize("outcome", ["not json", "{}", json.dumps({"state": "halted"})])
def test_an_old_run_whose_recorded_outcome_is_no_end_stays_live(mig, repo, capsys, outcome):
    _write(repo, f"state/warp/{OLD}/run.json", json.dumps({"sizing_rel": PLAN_A}))
    _write(repo, f"state/run-evidence/{OLD}/outcome.json", outcome)
    _run(mig, repo, "docs/plans", capsys=capsys)
    assert (repo / PLAN_A).is_file()


def test_an_old_run_with_an_unreadable_submission_stays_live(mig, repo, capsys):
    from coordinator_core import warp_live
    _write(repo, f"state/warp/{OLD}/run.json", json.dumps({"sizing_rel": PLAN_A}))
    submission = warp_live._submission_path(repo, OLD).relative_to(repo).as_posix()
    _write(repo, submission, "not json")
    _run(mig, repo, "docs/plans", capsys=capsys)
    assert (repo / PLAN_A).is_file()


def test_an_old_run_nobody_owns_still_holds_its_kept_work(mig, repo, capsys):
    _write(repo, f"state/warp/{OLD}/run.json", json.dumps({"sizing_rel": PLAN_B}))
    _write(repo, f"state/warp/{OLD}/kept.json", json.dumps({"files": [PLAN_A]}))
    _run(mig, repo, "docs/plans", capsys=capsys)
    assert (repo / PLAN_A).is_file() and (repo / B_MOVED).is_file()


def test_an_unreadable_live_run_index_keeps_an_old_run_live(mig, repo, capsys, monkeypatch):
    from coordinator_core.ops.dispatch_emit import live_run_index
    from coordinator_core.ops.dispatch_emit.halt_resume_record import STALLED
    monkeypatch.setattr(live_run_index, "_bounded_read_with_fallback", lambda *a, **k: STALLED)
    _write(repo, f"state/warp/{OLD}/run.json", json.dumps({"sizing_rel": PLAN_A}))
    _run(mig, repo, "docs/plans", capsys=capsys)
    assert (repo / PLAN_A).is_file()


def test_run_token_holder_is_live(mig, repo, capsys, monkeypatch):
    monkeypatch.setattr(mig, "_token_run_ids", lambda root: {"r2"})
    _write(repo, "state/warp/r2/run-outcome.json", json.dumps({"plan": PLAN_A}))
    _, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert f"skipped: {PLAN_A} -- named by live run r2" in out.out


def test_unreadable_live_run_file_stops_and_is_named(mig, repo, capsys, monkeypatch):
    _write(repo, "state/warp/r3/ask.md")
    real_open = open

    def refuse(path, *args, **kwargs):
        if str(path).endswith("ask.md"):
            raise PermissionError("denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(mig, "open", refuse, raising=False)
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 2 and "ask.md" in out.err
    assert (repo / PLAN_A).is_file()


def test_clean_tree_readers_report_and_cost(mig, repo, capsys):
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0
    assert "(repo " in out.out and "code-ref: coordinator/hooks/h.py:1:" in out.out
    assert "code-ref: coordinator/lib/l.py:1:" in out.out
    m = re.search(r"# cost: wall=([\d.]+)s tracked-files-in-repo=(\d+) enumeration=git-ls-files", out.out)
    assert m and int(m.group(2)) >= 3


def test_readers_report_printed_even_with_nothing_to_move(mig, repo, capsys):
    _run(mig, repo, "docs/plans", capsys=capsys)
    _commit(repo)
    _, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert "nothing to move" in out.out and "code-ref: coordinator/hooks/h.py" in out.out


def test_code_report_never_walks_the_repo():
    src = _SCRIPT.read_text(encoding="utf-8")
    for banned in ("rglob", "grep -r", "grep -R", "\"-r\"", "\".git\""):
        assert banned not in src
    assert "ls-files" in src


def test_a_path_in_a_commit_verdict_holds_nothing(mig, repo, capsys):
    from coordinator_core.ops.clean_clone_proof_contract import VERDICT_PATH_TEMPLATE

    _write(repo, VERDICT_PATH_TEMPLATE.format(sha="0" * 40), json.dumps({"node": PLAN_A}))
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and "named by live run" not in out.out
    assert not (repo / PLAN_A).exists()


INDEX = "docs/plans/REDIRECTS.md"


def test_engine_that_does_not_import_stops_only_where_runs_exist(mig, repo, capsys, monkeypatch):
    def boom(root):
        raise mig.MigrateError("cannot read the live run tokens")

    monkeypatch.setattr(mig, "_token_run_ids", boom)
    _write(repo, "state/warp/r1/manifest.json", "{}")
    _commit(repo)
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 2 and "live run tokens" in out.err and (repo / PLAN_A).is_file()
    _git(repo, "rm", "-rq", "state/warp")
    _git(repo, "commit", "-qm", "d")
    assert _run(mig, repo, "docs/plans", capsys=capsys)[0] == 0
    assert (repo / B_MOVED).is_file()


def test_interrupted_run_has_already_indexed_what_it_moves(mig, repo, monkeypatch):
    def killed(root, moves, vanished):
        assert all(old in (repo / INDEX).read_text(encoding="utf-8") for old, _new, _t in moves)
        raise KeyboardInterrupt

    monkeypatch.setattr(mig, "apply_moves", killed)
    with pytest.raises(KeyboardInterrupt):
        mig.main(["docs/plans", "--repo-root", str(repo)])
    assert PLAN_A in (repo / INDEX).read_text(encoding="utf-8")


def test_failed_moves_leave_no_row_and_no_new_index(mig, repo, capsys, monkeypatch):
    def fails(root, moves, vanished):
        raise mig.MigrateError("no")

    monkeypatch.setattr(mig, "apply_moves", fails)
    assert _run(mig, repo, "docs/plans", capsys=capsys)[0] == 1
    assert not (repo / INDEX).exists() and _git(repo, "status", "--porcelain") == ""


def test_text_below_the_redirect_table_is_kept(mig, repo, capsys):
    _write(repo, "docs/plans/undated.md")
    _write(repo, INDEX, "# t\n\n| old path | new path |\n| --- | --- |\n| `a` | `b` |\n\nKeep me.\n")
    _commit(repo)
    assert _run(mig, repo, "docs/plans", capsys=capsys)[0] == 0
    text = (repo / INDEX).read_text(encoding="utf-8")
    assert "Keep me." in text and "| `a` | `b` |" in text
    assert text.index("| `docs/plans/undated.md` |") < text.index("Keep me.")


def test_undecodable_index_refuses_the_tree(mig, repo, capsys):
    (repo / INDEX).write_bytes(b"\xff\xfe bad")
    _commit(repo)
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 1 and "cannot be read" in out.out and (repo / PLAN_A).is_file()


def test_git_dotfiles_at_a_tree_root_stay(mig, repo, capsys):
    _write(repo, "docs/plans/.gitignore", "*.tmp\n")
    _commit(repo)
    assert _run(mig, repo, "docs/plans", capsys=capsys)[0] == 0
    assert (repo / "docs/plans/.gitignore").is_file()


def _link(target, link, is_dir):
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError:
        pytest.skip("no symlink right on this box")


@pytest.mark.parametrize("where", ["tree", "month", "index"])
def test_nothing_is_written_through_a_symlink(mig, repo, capsys, tmp_path_factory, where):
    outside = tmp_path_factory.mktemp("outside")
    if where == "tree":
        (repo / "docs/plans").rename(outside / "plans")
        _link(outside / "plans", repo / "docs/plans", True)
    elif where == "month":
        _link(outside, repo / "docs/plans/2026-11", True)
    else:
        (outside / "r.md").write_text("x", encoding="utf-8")
        _link(outside / "r.md", repo / INDEX, False)
    _commit(repo)
    before = sorted(p.relative_to(outside) for p in outside.rglob("*"))
    rc, _out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert sorted(p.relative_to(outside) for p in outside.rglob("*")) == before
    assert where == "tree" or rc == 1


def test_symlink_entry_is_skipped(mig, repo, capsys):
    _link(Path("2026-11-02-beta.md"), repo / "docs/plans/2026-11-04-link.md", False)
    _commit(repo)
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and "2026-11-04-link.md -- symlink" in out.out
    assert (repo / "docs/plans/2026-11-04-link.md").is_symlink()
