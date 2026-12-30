"""output-tree-migrate: dry run, moves into shards, dates, REDIRECTS.md, conflicts and tree selection."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

_SCRIPT = Path(__file__).resolve().parents[1] / "output-tree-migrate.py"
_NC = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PLAN_A = "docs/plans/2026-11-01-alpha.md"
PLAN_B = "docs/plans/2026-10-05-beta.md"
UNDATED = "docs/plans/notes.md"
A_MOVED = "docs/plans/2026-11/2026-11-01-alpha.md"


@pytest.fixture(scope="module")
def mig():
    spec = importlib.util.spec_from_file_location("output_tree_migrate", str(_SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str, date: str | None = None) -> str:
    env = dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date) if date else None
    res = git_setup.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                         check=True, creationflags=_NC, env=env)
    return res.stdout


def _write(repo: Path, rel: str, text: str = "x\n") -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _commit(repo: Path, date: str | None = None) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c", date=date)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    _write(tmp_path, UNDATED, "n\n")
    _commit(tmp_path, date="2026-03-15T12:00:00Z")
    _write(tmp_path, PLAN_A)
    _write(tmp_path, PLAN_B)
    _write(tmp_path, "coordinator/hooks/h.py", "G = 'docs/plans/*.md'\n")
    _write(tmp_path, ".gitignore", "*.local\n")
    _commit(tmp_path, date="2026-12-01T12:00:00Z")
    return tmp_path


def _run(mig, repo, *argv, capsys):
    rc = mig.main([*argv, "--repo-root", str(repo)])
    return rc, capsys.readouterr()


def _snapshot(repo: Path) -> tuple:
    files = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts)
    return files, _git(repo, "status", "--porcelain")


def test_dry_run_changes_nothing(mig, repo, capsys):
    before = _snapshot(repo)
    rc, out = _run(mig, repo, "--all", "--dry-run", capsys=capsys)
    assert rc == 0
    assert f"{PLAN_A} -> {A_MOVED}" in out.out and "# dry run: 3 move(s)" in out.out
    assert _snapshot(repo) == before


def test_apply_moves_and_writes_lf_redirects(mig, repo, capsys):
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0
    assert (repo / A_MOVED).is_file() and not (repo / PLAN_A).exists()
    assert (repo / "docs/plans/2026-10/2026-10-05-beta.md").is_file()
    raw = (repo / "docs/plans/REDIRECTS.md").read_bytes()
    assert f"| `{UNDATED}` | `docs/plans/2026-03/notes.md` |".encode() in raw and b"\r" not in raw
    assert PLAN_A.encode() not in raw and mig.otl.resolve(PLAN_A, repo) == A_MOVED
    assert "3 move(s), 1 with a row" in out.out
    staged = _git(repo, "diff", "--cached", "--name-status")
    assert "R" in staged and "A\tdocs/plans/REDIRECTS.md" in staged
    assert "nothing committed" in out.out and _git(repo, "rev-list", "--count", "HEAD").strip() == "2"


def test_undated_name_takes_the_month_first_added(mig, repo, capsys):
    _write(repo, UNDATED, "edited later\n")
    _commit(repo, date="2026-09-01T12:00:00Z")
    assert _run(mig, repo, "docs/plans", capsys=capsys)[0] == 0
    assert (repo / "docs/plans/2026-03/notes.md").is_file()


def test_run_folder_moves_whole_with_one_row(mig, repo, capsys):
    _write(repo, "state/sizings/run-a/one.md")
    _write(repo, "state/sizings/run-a/deep/two.md")
    _commit(repo, date="2026-04-02T12:00:00Z")
    _write(repo, "state/sizings/run-a/keep.local")
    assert _run(mig, repo, "state/sizings", capsys=capsys)[0] == 0
    moved = repo / "state/sizings/2026-04/run-a"
    assert (moved / "deep/two.md").is_file() and (moved / "keep.local").is_file()
    assert (repo / "state/sizings/REDIRECTS.md").read_text(encoding="utf-8").count("run-a") == 2


def test_ignored_entries_move_by_rename(mig, repo, capsys):
    _write(repo, "state/sizings/2026-05-01-x.local")
    old = _write(repo, "state/sizings/undated.local")
    stamp = 1_770_000_000  # 2026-02
    os.utime(old, (stamp, stamp))
    assert _run(mig, repo, "state/sizings", capsys=capsys)[0] == 0
    assert (repo / "state/sizings/2026-05/2026-05-01-x.local").is_file()
    assert (repo / "state/sizings/2026-02/undated.local").is_file()


def test_rerun_is_idempotent_and_appends_new_rows(mig, repo, capsys):
    _run(mig, repo, "docs/plans", capsys=capsys)
    _commit(repo)
    first = (repo / "docs/plans/REDIRECTS.md").read_text(encoding="utf-8")
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and "nothing to move" in out.out
    assert (repo / "docs/plans/REDIRECTS.md").read_text(encoding="utf-8") == first
    _write(repo, "docs/plans/2026-11-02-gamma.md")
    _write(repo, "docs/plans/later.md")
    _commit(repo, date="2026-12-03T12:00:00Z")
    assert _run(mig, repo, "docs/plans", capsys=capsys)[0] == 0
    idx = (repo / "docs/plans/REDIRECTS.md").read_text(encoding="utf-8")
    assert "docs/plans/2026-12/later.md" in idx and idx.count("notes.md") == 2 and "gamma" not in idx


def test_a_tree_of_dated_names_gets_no_index_and_every_old_path_resolves(mig, repo, capsys):
    names = ["2026-05-01-x.md", "ask-20260601T101010-a1"]
    for name in names:
        _write(repo, f"state/sizings/{name}" + ("" if name.endswith(".md") else "/run.md"))
    _commit(repo)
    assert _run(mig, repo, "state/sizings", capsys=capsys)[0] == 0
    assert not (repo / "state/sizings/REDIRECTS.md").exists()
    assert [mig.otl.resolve(f"state/sizings/{n}", repo) for n in names] == [
        f"state/sizings/2026-05/{names[0]}", f"state/sizings/2026-06/{names[1]}"]
    assert "??" not in _git(repo, "status", "--porcelain")


def test_all_takes_shared_and_repo_month_trees(mig, repo, capsys):
    _write(repo, "state/output-tree-layout.json",
           json.dumps({"version": 1, "rows": [{"tree": "state/mine", "shard": "month"}]}))
    _write(repo, "state/mine/2026-06-01-m.md")
    _commit(repo)
    assert _run(mig, repo, "--all", capsys=capsys)[0] == 0
    assert (repo / "state/mine/2026-06/2026-06-01-m.md").is_file() and (repo / A_MOVED).is_file()


def test_undeclared_tree_is_listed_never_moved(mig, repo, capsys):
    _write(repo, "state/mystery/2026-06-01-m.md")
    _commit(repo)
    rc, out = _run(mig, repo, "--all", capsys=capsys)
    assert rc == 0 and "undeclared: state/mystery" in out.out
    assert (repo / "state/mystery/2026-06-01-m.md").is_file()
    assert not (repo / "state/output-tree-layout.json").exists()


def test_reports_code_refs(mig, repo, capsys):
    _, out = _run(mig, repo, "docs/plans", "--dry-run", capsys=capsys)
    assert "code-ref: coordinator/hooks/h.py:1:" in out.out and "enumeration=git-ls-files" in out.out


def test_unknown_tree_rejected(mig, repo, capsys):
    rc, out = _run(mig, repo, "docs/nonsense", capsys=capsys)
    assert rc == 2 and "not a LAYOUT tree" in out.err


def test_destination_conflict_reported_and_exits_one(mig, repo, capsys):
    _write(repo, A_MOVED, "existing\n")
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 1 and f"conflict: {PLAN_A}" in out.out
    assert (repo / PLAN_A).is_file() and (repo / "docs/plans/2026-10/2026-10-05-beta.md").is_file()


def test_partial_rename_failure_still_indexes_what_moved(mig, repo, capsys, monkeypatch):
    real = os.replace

    def fail_november(src, dst):
        if Path(src).name == "2026-11-01-alpha.md":
            raise PermissionError("boom")
        return real(src, dst)

    monkeypatch.setattr(mig.os, "replace", fail_november)
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 1 and "boom" in out.err
    assert not (repo / "docs/plans/REDIRECTS.md").exists()
    assert mig.otl.resolve(PLAN_B, repo) == "docs/plans/2026-10/2026-10-05-beta.md"
    staged = _git(repo, "diff", "--cached", "--name-status", "-M")
    assert "2026-10/2026-10-05-beta.md" in staged and "alpha" not in staged


INDEX = "docs/plans/REDIRECTS.md"
B_OLD, B_NEW = PLAN_B, "docs/plans/2026-10/2026-10-05-beta.md"


def _state(repo: Path) -> tuple:
    return (_git(repo, "status", "--porcelain"), _git(repo, "ls-files", "-s"),
            (repo / INDEX).read_bytes())


def _interrupt(mig, repo, monkeypatch, after: int) -> None:
    """Run until `after` renames are done, then die before the git index is written."""
    real_replace = os.replace
    done = []

    def stop(src, dst):
        if str(src).endswith(".tmp"):
            return real_replace(src, dst)
        if len(done) == after:
            raise KeyboardInterrupt
        done.append(src)
        return real_replace(src, dst)

    def killed(*_args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(mig.os, "replace", stop)
        patch.setattr(mig, "_write_moves", killed)
        with pytest.raises(KeyboardInterrupt):
            mig.main(["docs/plans", "--repo-root", str(repo)])


def test_rejected_index_write_restores_the_files_and_leaves_no_row(mig, repo, capsys):
    before = _snapshot(repo)
    lock = repo / ".git" / "index.lock"
    lock.write_bytes(b"")
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    lock.unlink()
    assert rc == 1 and "update-index failed" in out.err
    assert (repo / PLAN_A).is_file() and not (repo / INDEX).exists()
    assert _git(repo, "status", "--porcelain") == before[1]


@pytest.mark.parametrize("after", [1, 3], ids=["some-renamed", "all-renamed"])
def test_interrupted_run_completes_on_rerun(mig, repo, capsys, monkeypatch, tmp_path_factory, after):
    twin = tmp_path_factory.mktemp("twin") / "repo"
    shutil.copytree(repo, twin)
    assert _run(mig, twin, "docs/plans", capsys=capsys)[0] == 0

    _interrupt(mig, repo, monkeypatch, after)
    held = (repo / INDEX).read_text(encoding="utf-8")
    assert all(f"`{rel}`" in held for rel in (PLAN_A, PLAN_B, UNDATED))
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0, out.out + out.err
    assert _state(repo) == _state(twin)


def test_rerun_leaves_no_row_for_an_entry_it_now_skips(mig, repo, capsys, monkeypatch):
    _interrupt(mig, repo, monkeypatch, 1)
    left = [p for p in (PLAN_A, PLAN_B, UNDATED) if (repo / p).is_file()]
    for rel in left:
        _write(repo, rel, "edited\n")
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0, out.out + out.err
    assert left == [PLAN_A, UNDATED] and not (repo / INDEX).exists()
    for rel in left:
        assert f"skipped: {rel} -- uncommitted" in out.out
    assert mig.otl.resolve(B_OLD, repo) == B_NEW


@pytest.mark.parametrize("foreign", [False, True], ids=["completed-run", "foreign-edit"])
def test_uncommitted_index_that_is_not_an_unfinished_run_is_refused(mig, repo, capsys, monkeypatch, foreign):
    if foreign:
        _interrupt(mig, repo, monkeypatch, 1)
        with (repo / INDEX).open("a", encoding="utf-8") as fh:
            fh.write("\nhand note\n")
    else:
        assert _run(mig, repo, "docs/plans", capsys=capsys)[0] == 0
    before = _snapshot(repo)
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 1 and "has an uncommitted change" in out.out
    assert ("git restore --staged docs/plans/REDIRECTS.md" in out.out) is not foreign
    assert _snapshot(repo) == before


def test_a_new_file_at_a_moved_path_keeps_the_redirect_row(mig, repo, capsys):
    assert _run(mig, repo, "docs/plans", capsys=capsys)[0] == 0
    _write(repo, PLAN_A, "new\n")
    before = _snapshot(repo)
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 1 and "has an uncommitted change" in out.out
    assert _snapshot(repo) == before


def test_run_interrupted_before_the_redirect_add_completes_on_rerun(
        mig, repo, capsys, monkeypatch, tmp_path_factory):
    twin = tmp_path_factory.mktemp("twin") / "repo"
    shutil.copytree(repo, twin)
    assert _run(mig, twin, "docs/plans", capsys=capsys)[0] == 0
    real = mig._call

    def die_on_add(root, *args, **kwargs):
        if args[0] == "add":
            raise KeyboardInterrupt
        return real(root, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(mig, "_call", die_on_add)
        with pytest.raises(KeyboardInterrupt):
            mig.main(["docs/plans", "--repo-root", str(repo)])
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0, out.out + out.err
    assert _state(repo) == _state(twin)


def test_ignored_entry_moves_without_an_index_entry_and_modes_are_kept(mig, repo, capsys):
    _write(repo, "docs/plans/2026-11-03-run.local")
    _git(repo, "update-index", "--chmod=+x", PLAN_A)
    os.chmod(repo / PLAN_A, 0o755)
    _git(repo, "commit", "-qm", "x")
    assert _run(mig, repo, "docs/plans", capsys=capsys)[0] == 0
    assert (repo / "docs/plans/2026-11/2026-11-03-run.local").is_file()
    index = _git(repo, "ls-files", "-s")
    assert ".local" not in index
    assert any(line.startswith("100755 ") and line.endswith(A_MOVED) for line in index.splitlines())


def test_vanished_path_is_skipped_and_listed(mig, repo, capsys, monkeypatch):
    real = mig.apply_moves

    def delete_first(root, moves, vanished):
        (root / PLAN_A).unlink()
        real(root, moves, vanished)

    monkeypatch.setattr(mig, "apply_moves", delete_first)
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0 and f"skipped: {PLAN_A} -- vanished" in out.out
    assert "alpha" not in (repo / "docs/plans/REDIRECTS.md").read_text(encoding="utf-8")


def test_a_later_sidecar_goes_to_its_plans_month(mig, repo, capsys):
    _write(repo, "docs/plans/notes.evidence.yaml")
    _write(repo, "docs/plans/notes.run.local")
    _commit(repo, date="2026-12-02T12:00:00Z")
    rc, _ = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == 0
    assert sorted(p.name for p in (repo / "docs/plans/2026-03").iterdir()) == [
        "notes.evidence.yaml", "notes.md", "notes.run.local"]


def test_dry_run_with_a_conflict_exits_one(mig, repo, capsys):
    _write(repo, A_MOVED, "other\n")
    _commit(repo)
    before = _snapshot(repo)
    rc, out = _run(mig, repo, "docs/plans", "--dry-run", capsys=capsys)
    assert rc == 1 and "conflict: " in out.out
    assert _snapshot(repo) == before


def test_a_header_in_other_letter_case_is_no_row(mig):
    text = mig._index_text("docs/plans", b"# t\n\n| Old path | New path |\n| --- | --- |\n| `a` | `b` |\n", [("c", "d")])
    assert text.decode() == "# t\n\n| old path | new path |\n| --- | --- |\n| `a` | `b` |\n| `c` | `d` |\n"


SIDECAR_A = "docs/plans/2026-11-01-alpha.evidence.yaml"


@pytest.mark.parametrize("held, other", [(PLAN_A, SIDECAR_A), (SIDECAR_A, PLAN_A)])
@pytest.mark.parametrize("why", ["live run", "uncommitted", "conflict"])
def test_a_plan_and_its_sidecar_stay_together_when_one_is_held(mig, repo, capsys, held, other, why):
    _write(repo, SIDECAR_A)
    if why == "conflict":
        _write(repo, held.replace("plans/", "plans/2026-11/"), "other\n")
    _commit(repo)
    if why == "live run":
        _write(repo, "state/warp/live-run/briefs/c.md", f"see `{held}`.\n")
    elif why == "uncommitted":
        _write(repo, held, "edited\n")
    rc, out = _run(mig, repo, "docs/plans", capsys=capsys)
    assert rc == (1 if why == "conflict" else 0)
    assert f"skipped: {other} -- kept with {held}" in out.out
    assert (repo / PLAN_A).is_file() and (repo / SIDECAR_A).is_file()
    assert (repo / "docs/plans/2026-10/2026-10-05-beta.md").is_file()
