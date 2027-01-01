"""Tests for coordinator_core.ops.orphan_branch_sweep.

Golden oracle verified byte-parity against the DoE-side plugin-ecosystem test
suite (coordinator/tests/plugin-ecosystem/orphan-sweep.test.js —
CRITICAL/WARNING/OK classification with a stubbed `gh`) during the
2026-07-17 BIG_PORT port.

Port of: orphan-branch-sweep.sh (DoE b5a4192c, 2026-07-20)

Regression coverage: `test_unmerged_count_uses_separate_revs` locks in a P1 bug
found and fixed during this port — `git rev-list --count "<sha> ^<ref>"` (one
combined string) raises "ambiguous argument"; git requires the tip SHA and the
`^ref` exclusion as SEPARATE argv entries. The bash oracle already passed them
as two words (unquoted `${tip_sha} ^main`, which bash arg-splits at the space);
the first Python draft accidentally combined them into one f-string and silently
returned 0 (unmerged count), which the CRITICAL classifier reads as "cannot ever
be orphaned" — misclassifying every merged-with-trailing-commits branch as OK.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ops import orphan_branch_sweep as obs
from coordinator_core.testing import git_setup
from coordinator_core.ops.orphan_branch_sweep import (
    main,
    _rev_list_count,
    _severity_rank,
    compute_descendant_tip,
    detect_unpushed_commits,
    list_unmerged_work_branches,
    verify_commit_in_review_window,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return git_setup.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    )


def _init_repo(tmp_path: Path) -> Path:
    """Init a tmp git repo with a LOCAL identity that matches whatever email
    will ACTUALLY land on commits made in it during this test, not an
    arbitrary literal.

    CORRECTION (2026-07-21): coordinator_core/conftest.py's suite-root
    autouse ``_quarantine_real_home`` fixture forces ``GIT_AUTHOR_EMAIL`` /
    ``GIT_COMMITTER_EMAIL`` env vars for every test (so git-touching tests
    keep working without a real ``~/.gitconfig`` once ``HOME`` is
    quarantined) -- and a ``GIT_AUTHOR_EMAIL``/``GIT_COMMITTER_EMAIL`` env var
    wins over local ``git config user.email`` for actual commit authorship.
    ``orphan_branch_sweep.main()``'s per-branch author-identity filter (a
    genuine, intentional production feature -- only surface the CALLING
    USER's own ``work/*``/``feature/*`` branches) compares against
    ``git config user.email`` (this repo's LOCAL config, unaffected by the env
    override). Hardcoding a literal email here that differed from the
    conftest-forced identity silently made every branch fail that filter and
    ``main()`` emit nothing at all -- not a "branch sprawl" or
    live-repo-state problem (Cluster F's original suspicion), but a
    test-fixture identity collision between two independently-authored pieces
    of test infrastructure. Reading the SAME env var conftest.py sets (at
    call time, i.e. after its autouse fixture has already run for this test
    -- NOT a module-level constant, which would freeze in the pre-fixture
    value at collection time) keeps the local config and actual commit
    authorship in sync by construction, so this test's author-based
    assertions are deterministic regardless of what identity the surrounding
    test harness forces, and regardless of whether this file is ever run
    outside this suite's conftest (falls back to a literal when unset).
    """
    email = os.environ.get("GIT_AUTHOR_EMAIL", "test@example.com")
    name = os.environ.get("GIT_AUTHOR_NAME", "Test")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", email)
    _git(repo, "config", "user.name", name)
    (repo / "f.txt").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _commit(repo: Path, name: str, msg: str) -> None:
    (repo / name).write_text(msg)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", msg)


def test_severity_rank_ordering():
    assert _severity_rank("OK") == 0
    assert _severity_rank("WARNING") == 1
    assert _severity_rank("CRITICAL") == 2
    assert _severity_rank("garbage") == 0


def test_help_exits_zero(capsys):
    rc = main(["--help"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "--format" in out


def test_unknown_arg_exits_one(capsys):
    rc = main(["--bogus"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Unknown argument" in err


def test_outside_git_repo_exits_zero_silent(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc = main([])
    assert rc == 0
    out = capsys.readouterr().out
    assert out == ""


def test_unmerged_count_uses_separate_revs(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()

    count = _rev_list_count(tip, "^main")
    assert count == 0

    _commit(repo, "g.txt", "second")
    tip2 = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", "work/test/branch")
    _commit(repo, "h.txt", "third")
    branch_tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")

    assert _rev_list_count(branch_tip, "^main") == 1

    bad = _rev_list_count(f"{branch_tip} ^main")
    assert bad == 0


def _install_gh_stub(bin_dir: Path, map_file: Path, emit_line: str) -> None:
    """Install a `gh` that prints JSON; Windows needs a `.cmd` for shutil.which/CreateProcess."""
    script = bin_dir / "gh_stub.py"
    script.write_text(
        "import json,sys\n"
        "m=json.load(open(sys.argv[1]))\n"
        f"{emit_line}\n"
    )
    if sys.platform == "win32":
        (bin_dir / "gh.cmd").write_text(
            f'@"{sys.executable}" "{script}" "{map_file}"\r\n'
        )
        return
    stub = bin_dir / "gh"
    stub.write_text(f'#!/usr/bin/env bash\n"{sys.executable}" "{script}" "{map_file}"\n')
    stub.chmod(0o755)


def _write_gh_stub(bin_dir: Path, pr_map: dict) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    map_file = bin_dir / "pr-map.json"
    map_file.write_text(json.dumps(pr_map))
    _install_gh_stub(
        bin_dir, map_file,
        "print(json.dumps([dict(pr, headRefName=b) for b, pr in m.items()]))",
    )


def _dated_commit(repo: Path, name: str, msg: str, ts: int) -> None:
    date_str = time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(ts))
    (repo / name).write_text(msg)
    _git(repo, "add", ".")
    git_setup.run(
        ["git", "commit", "-q", "-m", msg, f"--date={date_str}"],
        cwd=repo, check=True, capture_output=True,
        env={**os.environ, "GIT_AUTHOR_DATE": date_str, "GIT_COMMITTER_DATE": date_str},
        **no_console_creationflags(),
    )


def test_end_to_end_critical_warning_ok(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)

    base_ts = int(time.time()) - 10 * 86400

    _git(repo, "checkout", "-q", "-b", "work/test/cleanmerged")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "-q", "work/test/cleanmerged", "-m", "merge cleanmerged")

    # orphaned-after-merge: merged PR, then extra commits post-merge -> CRITICAL
    _git(repo, "checkout", "-q", "-b", "work/test/orphaned-after-merge")
    _dated_commit(repo, "o1.txt", "o1", base_ts)
    _git(repo, "checkout", "-q", "main")
    merged_at_ts = base_ts + 30
    merged_at_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(merged_at_ts))
    _git(repo, "checkout", "-q", "work/test/orphaned-after-merge")
    for i in range(2):
        _dated_commit(repo, f"post{i}.txt", f"post{i}", merged_at_ts + 60 + i * 10)
    _git(repo, "checkout", "-q", "main")

    stale_branch = "work/testmachine/2020-01-01"
    _git(repo, "checkout", "-q", "-b", stale_branch)
    _dated_commit(repo, "stale.txt", "stale", base_ts - 3 * 86400)
    _git(repo, "checkout", "-q", "main")

    gh_stub_dir = tmp_path / "stub-bin"
    _write_gh_stub(gh_stub_dir, {
        "work/test/cleanmerged": {"number": 1, "state": "MERGED", "mergedAt": merged_at_iso},
        "work/test/orphaned-after-merge": {"number": 2, "state": "MERGED", "mergedAt": merged_at_iso},
    })
    monkeypatch.setenv("PATH", f"{gh_stub_dir}{os.pathsep}{os.environ['PATH']}")

    rc = main(["--format", "json", "--severity-min", "ok", "--max-age-days", "365"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = [json.loads(ln) for ln in out.splitlines() if ln.strip()]
    by_branch = {ln["branch"]: ln for ln in lines}

    assert by_branch["work/test/orphaned-after-merge"]["severity"] == "CRITICAL"
    assert by_branch[stale_branch]["severity"] == "WARNING"
    assert by_branch.get("work/test/cleanmerged", {}).get("severity", "OK") == "OK"


# ---------------------------------------------------------------------------
# Amplification-gate deliverable: `main`'s per-branch ahead-count
# (`git rev-list --count main..tip`) and per-branch PR lookup (`gh pr list
# --head <branch>`) are now each folded into ONE batched call outside the
# per-branch loop (`git for-each-ref --format=%(ahead-behind:<main>)` and one
# unscoped `gh pr list --json ...,headRefName`) — see the amplification gate
# key ('main', '_git') in
# coordinator_core/tests/test_no_unbatched_per_item_git_spawn.py::_KNOWN_SITES.
# This pins PROCESS COUNT DOES NOT GROW WITH N: each batch primitive must
# fire exactly once for the whole sweep, whatever the branch count, mirroring
# test_schema_drift_watch.py::TestSchemaAdvisoryBatch::
# test_process_count_does_not_grow_with_the_set.
# ---------------------------------------------------------------------------


def test_process_count_does_not_grow_with_the_set(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)

    branch_count = 6
    for i in range(branch_count):
        branch = f"work/test/branch{i}"
        _git(repo, "checkout", "-q", "-b", branch)
        _commit(repo, f"file{i}.txt", f"c{i}")
        _git(repo, "checkout", "-q", "main")

    monkeypatch.setattr(obs.shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None)

    calls = {"for_each_ref": 0, "gh_pr_list": 0}
    real_run = obs._run

    def counting_run(cmd, timeout=obs._GIT_TIMEOUT, cwd=None):
        if cmd[:2] == ["git", "for-each-ref"]:
            calls["for_each_ref"] += 1
            return real_run(cmd, timeout=timeout, cwd=cwd)
        if cmd[:1] == ["/usr/bin/gh"] and "pr" in cmd and "list" in cmd:
            calls["gh_pr_list"] += 1
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        return real_run(cmd, timeout=timeout, cwd=cwd)

    monkeypatch.setattr(obs, "_run", counting_run)

    rc = main(["--format", "json", "--severity-min", "ok", "--max-age-days", "365"])
    assert rc == 0

    assert calls["for_each_ref"] == 1, (
        f"batched ahead-count must fire exactly once for {branch_count} branches, "
        f"not once per branch: {calls}"
    )
    assert calls["gh_pr_list"] == 1, (
        f"batched gh pr list must fire exactly once for {branch_count} branches, "
        f"not once per branch: {calls}"
    )


def _mk(root, name):
    d = root / name
    d.mkdir()
    return d


def _tip_log_calls(tmp_path, monkeypatch, n, fail_batch):
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    for i in range(n):
        _git(repo, "checkout", "-q", "-b", f"work/test/b{i}")
        _commit(repo, f"f{i}.txt", f"c{i}")
        _git(repo, "checkout", "-q", "main")
    monkeypatch.setattr(obs.shutil, "which", lambda name: None)

    seen = []
    real_run = obs._run

    def counting_run(cmd, timeout=obs._GIT_TIMEOUT, cwd=None):
        if cmd[:2] == ["git", "log"]:
            seen.append(cmd)
            if fail_batch and "--no-walk" in cmd:
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="")
        return real_run(cmd, timeout=timeout, cwd=cwd)

    monkeypatch.setattr(obs, "_run", counting_run)
    assert main(["--format", "json", "--severity-min", "ok", "--max-age-days", "365"]) == 0
    return len(seen)


@pytest.mark.parametrize("fail_batch", [False, True])
def test_tip_metadata_log_count_does_not_grow_with_the_set(tmp_path, monkeypatch, fail_batch):
    one = _tip_log_calls(_mk(tmp_path, "a"), monkeypatch, 1, fail_batch)
    five = _tip_log_calls(_mk(tmp_path, "b"), monkeypatch, 5, fail_batch)
    assert one == five == 1


# ---------------------------------------------------------------------------
# Faithful oracle-bug repro: current-branch `"* "` marker is not stripped by
# the bash-equivalent regex, so a qualifying branch that is ALSO the checked-
# out HEAD is silently dropped from seen_branches. See module docstring
# negative-spec. NOT a fix target — this is a NEGATIVE-SPEC regression test:
# if this starts passing (branch appears), the faithful-repro contract broke.
# ---------------------------------------------------------------------------


def test_current_branch_dropped_oracle_bug(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "work/current/branch")
    _commit(repo, "g.txt", "c2")
    monkeypatch.chdir(repo)

    rc = main(["--format", "text", "--max-age-days", "365"])
    assert rc == 0
    out = capsys.readouterr().out
    assert out == ""


# ---------------------------------------------------------------------------
# --severity-min filtering and --format text, positive (populated) cases.
#
# Ported from coordinator/tests/plugin-ecosystem/orphan-sweep.test.js:
#   "--severity-min critical suppresses WARNING entries" (its :303) and
#   "text format emits readable lines" (its :323) — the two JS-suite
#   assertions NOT already covered above by test_end_to_end_critical_warning_ok
#   (which only ever calls main() with --severity-min ok) or
#   test_current_branch_dropped_oracle_bug (--format text but always-empty
#   output, so it never exercises the per-severity line-prefix contract).
# See module docstring: byte-parity verified against this same JS suite
# during the 2026-07-17 BIG_PORT port.
# ---------------------------------------------------------------------------


def _plant_critical_and_warning_branches(tmp_path: Path, monkeypatch) -> tuple[Path, str]:
    """Shared fixture for the two tests below: one CRITICAL branch (merged PR,
    commits added after mergedAt) and one WARNING branch (no PR, stale
    branch-name date, ahead of main). Returns (repo, stale_branch_name)."""
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)

    base_ts = int(time.time()) - 10 * 86400

    _git(repo, "checkout", "-q", "-b", "work/test/orphaned-after-merge")
    _dated_commit(repo, "o1.txt", "o1", base_ts)
    _git(repo, "checkout", "-q", "main")
    merged_at_ts = base_ts + 30
    merged_at_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(merged_at_ts))
    _git(repo, "checkout", "-q", "work/test/orphaned-after-merge")
    for i in range(2):
        _dated_commit(repo, f"post{i}.txt", f"post{i}", merged_at_ts + 60 + i * 10)
    _git(repo, "checkout", "-q", "main")

    stale_branch = "work/testmachine/2020-01-01"
    _git(repo, "checkout", "-q", "-b", stale_branch)
    _dated_commit(repo, "stale.txt", "stale", base_ts - 3 * 86400)
    _git(repo, "checkout", "-q", "main")

    gh_stub_dir = tmp_path / "stub-bin"
    _write_gh_stub(gh_stub_dir, {
        "work/test/orphaned-after-merge": {"number": 2, "state": "MERGED", "mergedAt": merged_at_iso},
    })
    monkeypatch.setenv("PATH", f"{gh_stub_dir}{os.pathsep}{os.environ['PATH']}")

    return repo, stale_branch


def test_severity_min_critical_suppresses_warning(tmp_path, monkeypatch, capsys):
    _plant_critical_and_warning_branches(tmp_path, monkeypatch)

    rc = main(["--format", "json", "--severity-min", "critical", "--max-age-days", "365"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = [json.loads(ln) for ln in out.splitlines() if ln.strip()]

    warnings = [ln for ln in lines if ln["severity"] == "WARNING"]
    criticals = [ln for ln in lines if ln["severity"] == "CRITICAL"]
    assert warnings == [], f"--severity-min critical should suppress WARNINGs, got: {out}"
    assert any(ln["branch"] == "work/test/orphaned-after-merge" for ln in criticals), (
        f"Expected CRITICAL for orphaned-after-merge, got:\n{out}"
    )


def test_text_format_emits_readable_lines(tmp_path, monkeypatch, capsys):
    _plant_critical_and_warning_branches(tmp_path, monkeypatch)

    rc = main(["--format", "text", "--severity-min", "warning", "--max-age-days", "365"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.strip()]

    assert len(lines) >= 1, "Expected at least one output line in text format"
    for line in lines:
        assert line.startswith("CRITICAL") or line.startswith("WARNING") or line.startswith("OK"), (
            f"Unexpected text format line: {line}"
        )


def test_compute_descendant_tip_single_line_history(tmp_path):
    repo = _init_repo(tmp_path)
    root = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(repo, "a.txt", "a")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()

    result = compute_descendant_tip([root, tip], cwd=repo)
    assert result == {"descendant_tip": tip, "diverged": False}

    assert compute_descendant_tip([root, tip], cwd=repo) == result


def test_compute_descendant_tip_diverged_branches(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "-q", "-b", "work/a/one")
    _commit(repo, "a.txt", "a")
    tip_a = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "-q", base)
    _git(repo, "checkout", "-q", "-b", "work/b/two")
    _commit(repo, "b.txt", "b")
    tip_b = _git(repo, "rev-parse", "HEAD").stdout.strip()

    result = compute_descendant_tip([tip_a, tip_b], cwd=repo)
    assert result == {"descendant_tip": None, "diverged": True}


def test_compute_descendant_tip_empty_and_single_candidate(tmp_path):
    repo = _init_repo(tmp_path)
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()

    assert compute_descendant_tip([], cwd=repo) == {"descendant_tip": None, "diverged": False}
    assert compute_descendant_tip([tip], cwd=repo) == {"descendant_tip": tip, "diverged": False}


def test_detect_unpushed_commits_no_origin_counts_all(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "work/test/nofetch")
    _commit(repo, "a.txt", "a")
    _commit(repo, "b.txt", "b")

    result = detect_unpushed_commits("work/test/nofetch", cwd=repo)
    assert result == {"branch": "work/test/nofetch", "ahead_count": 3, "has_origin": False}

    assert detect_unpushed_commits("work/test/nofetch", cwd=repo) == result


def test_detect_unpushed_commits_with_origin_ref(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "work/test/withorigin")
    _commit(repo, "a.txt", "a")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/work/test/withorigin", tip)

    result = detect_unpushed_commits("work/test/withorigin", cwd=repo)
    assert result == {"branch": "work/test/withorigin", "ahead_count": 0, "has_origin": True}

    _commit(repo, "b.txt", "b")
    result2 = detect_unpushed_commits("work/test/withorigin", cwd=repo)
    assert result2 == {"branch": "work/test/withorigin", "ahead_count": 1, "has_origin": True}


def test_detect_unpushed_commits_non_qualifying_branch(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "not-a-work-branch")
    _commit(repo, "a.txt", "a")

    result = detect_unpushed_commits("not-a-work-branch", cwd=repo)
    assert result == {"branch": "not-a-work-branch", "ahead_count": 0, "has_origin": False}


def test_detect_unpushed_commits_defaults_to_current_branch(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature/test/current")
    _commit(repo, "a.txt", "a")

    result = detect_unpushed_commits(None, cwd=repo)
    assert result["branch"] == "feature/test/current"
    assert result["ahead_count"] == 2
    assert result["has_origin"] is False


def test_list_unmerged_work_branches_scopes_by_machine_case_insensitive(tmp_path):
    repo = _init_repo(tmp_path)

    _git(repo, "checkout", "-q", "-b", "work/MachineOne/topic-a")
    _commit(repo, "a.txt", "a")
    _git(repo, "checkout", "-q", "main")

    _git(repo, "checkout", "-q", "-b", "work/machinetwo/topic-b")
    _commit(repo, "b.txt", "b")
    _git(repo, "checkout", "-q", "main")

    branches = list_unmerged_work_branches("machineone", "main", cwd=repo)
    assert branches == ["work/MachineOne/topic-a"]

    assert list_unmerged_work_branches("machineone", "main", cwd=repo) == branches


def test_list_unmerged_work_branches_excludes_merged(tmp_path):
    repo = _init_repo(tmp_path)

    _git(repo, "checkout", "-q", "-b", "work/host/merged-one")
    _commit(repo, "a.txt", "a")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "-q", "work/host/merged-one", "-m", "merge it")

    _git(repo, "checkout", "-q", "-b", "work/host/unmerged-one")
    _commit(repo, "b.txt", "b")
    _git(repo, "checkout", "-q", "main")

    branches = list_unmerged_work_branches("host", "main", cwd=repo)
    assert branches == ["work/host/unmerged-one"]


def test_list_unmerged_work_branches_reads_owner_prefixed_and_legacy(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", "alice")
    repo = _init_repo(tmp_path)
    for name, fname in (
        ("alice/Host/2026-11-17", "a.txt"),
        ("work/host/2026-11-16", "b.txt"),
        ("bob/host/2026-11-17", "c.txt"),
        ("alice/other/2026-11-17", "d.txt"),
    ):
        _git(repo, "checkout", "-q", "-b", name)
        _commit(repo, fname, fname)
        _git(repo, "checkout", "-q", "main")

    branches = list_unmerged_work_branches("host", "main", cwd=repo)
    assert branches == ["alice/Host/2026-11-17", "work/host/2026-11-16"]


def test_detect_unpushed_commits_counts_owner_prefixed_day_branch(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "alice/box1/2026-11-17")
    _commit(repo, "a.txt", "a")

    result = detect_unpushed_commits("alice/box1/2026-11-17", cwd=repo)
    assert result["ahead_count"] == 2 and result["has_origin"] is False
    other = detect_unpushed_commits("alice/box1/notes", cwd=repo)
    assert other["ahead_count"] == 0


def test_sweep_collects_owner_prefixed_day_branch_and_skips_other_owner_branches(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", "alice")
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    _no_gh(monkeypatch)

    base_ts = int(time.time()) - 10 * 86400
    for name in ("alice/box1/2026-11-10", "alice/notes", "work/box1/2026-11-09"):
        _git(repo, "checkout", "-q", "-b", name)
        _dated_commit(repo, "f.txt", name, base_ts)
        _git(repo, "checkout", "-q", "main")

    rc = main(["--format", "json", "--severity-min", "ok", "--max-age-days", "365"])
    assert rc == 0
    rows = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.startswith("{")]
    assert sorted(r["branch"] for r in rows) == ["alice/box1/2026-11-10", "work/box1/2026-11-09"]


def test_verify_commit_in_review_window_inclusive_upper_exclusive_lower(tmp_path):
    repo = _init_repo(tmp_path)
    lower = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(repo, "a.txt", "a")
    middle = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(repo, "b.txt", "b")
    upper = _git(repo, "rev-parse", "HEAD").stdout.strip()

    assert verify_commit_in_review_window(middle, lower, upper, cwd=repo) == {"in_window": True}
    assert verify_commit_in_review_window(upper, lower, upper, cwd=repo) == {"in_window": True}
    assert verify_commit_in_review_window(lower, lower, upper, cwd=repo) == {"in_window": False}

    assert verify_commit_in_review_window(middle, lower, upper, cwd=repo) == {"in_window": True}


def test_verify_commit_in_review_window_outside_range(tmp_path):
    repo = _init_repo(tmp_path)
    root = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(repo, "a.txt", "a")
    lower = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(repo, "b.txt", "b")
    upper = _git(repo, "rev-parse", "HEAD").stdout.strip()

    assert verify_commit_in_review_window(root, lower, upper, cwd=repo) == {"in_window": False}


# ---------------------------------------------------------------------------
# Registered handler surface (async register_op wrappers) — same fixtures,
# invoked through the JSON-RPC-shaped entry points via asyncio.run, matching
# this repo's existing async-handler test convention.
# ---------------------------------------------------------------------------


def test_compute_descendant_tip_handler(tmp_path):
    repo = _init_repo(tmp_path)
    root = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(repo, "a.txt", "a")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()

    result = asyncio.run(
        obs._compute_descendant_tip_handler({"candidate_tips": [root, tip]}, repo_root=repo)
    )
    assert result == {"descendant_tip": tip, "diverged": False}


def test_detect_unpushed_commits_handler_params_repo_root_wins(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "work/test/handler")
    _commit(repo, "a.txt", "a")

    other_dir = tmp_path / "not-a-repo"
    other_dir.mkdir()

    result = asyncio.run(
        obs._detect_unpushed_commits_handler(
            {"repo_root": str(repo), "branch": "work/test/handler"},
            repo_root=other_dir,
        )
    )
    assert result == {"branch": "work/test/handler", "ahead_count": 2, "has_origin": False}


def test_list_unmerged_work_handler(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "work/host/topic")
    _commit(repo, "a.txt", "a")
    _git(repo, "checkout", "-q", "main")

    result = asyncio.run(
        obs._list_unmerged_work_handler({"machine": "host", "main_ref": "main"}, repo_root=repo)
    )
    assert result == {"branches": ["work/host/topic"]}


def test_verify_commit_in_review_window_handler(tmp_path):
    repo = _init_repo(tmp_path)
    lower = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(repo, "a.txt", "a")
    upper = _git(repo, "rev-parse", "HEAD").stdout.strip()

    result = asyncio.run(
        obs._verify_commit_in_review_window_handler(
            {"commit_sha": upper, "lower_bound_sha": lower, "upper_bound_sha": upper},
            repo_root=repo,
        )
    )
    assert result == {"in_window": True}


def _no_gh(monkeypatch) -> None:
    monkeypatch.setattr(obs.shutil, "which", lambda name: None if name == "gh" else None)


def _recording_git(monkeypatch, intercept):
    real_git = obs._git
    calls: list[list[str]] = []

    def fake_git(args, timeout=obs._GIT_TIMEOUT, cwd=None):
        calls.append(list(args))
        faked = intercept(args)
        if faked is not None:
            return faked
        return real_git(args, timeout=timeout, cwd=cwd)

    monkeypatch.setattr(obs, "_git", fake_git)
    return calls


def test_batched_author_date_read_is_one_no_walk_call_not_per_branch(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    _no_gh(monkeypatch)

    base_ts = int(time.time()) - 10 * 86400
    _git(repo, "checkout", "-q", "-b", "work/test/one")
    _dated_commit(repo, "one.txt", "one", base_ts)
    tip_one = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")

    _git(repo, "checkout", "-q", "-b", "work/test/two")
    _dated_commit(repo, "two.txt", "two", base_ts + 500)
    tip_two = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")

    calls = _recording_git(monkeypatch, lambda args: None)

    rc = main(["--format", "json", "--severity-min", "ok", "--max-age-days", "365"])
    assert rc == 0

    no_walk_calls = [c for c in calls if c[:2] == ["log", "--no-walk"]]
    assert len(no_walk_calls) == 1, f"expected one batched --no-walk call, got: {no_walk_calls}"
    assert no_walk_calls[0][2] == "--format=%H%x1f%ae%x1f%ct"
    assert sorted(no_walk_calls[0][3:]) == sorted({tip_one, tip_two})

    per_branch_calls = [
        c for c in calls
        if len(c) >= 3 and c[0] == "log" and c[1] == "-1" and c[2] in ("--format=%ae", "--format=%ct")
    ]
    assert per_branch_calls == [], f"unexpected per-branch fallback calls on a healthy batch: {per_branch_calls}"


def test_forced_batch_failure_does_not_fan_out_per_branch(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    _no_gh(monkeypatch)

    base_ts = int(time.time()) - 10 * 86400
    _git(repo, "checkout", "-q", "-b", "work/test/one")
    _dated_commit(repo, "one.txt", "one", base_ts)
    _git(repo, "checkout", "-q", "main")

    def force_no_walk_failure(args):
        if args[:2] == ["log", "--no-walk"]:
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="simulated failure")
        return None

    calls = _recording_git(monkeypatch, force_no_walk_failure)

    rc = main(["--format", "json", "--severity-min", "ok", "--max-age-days", "365"])
    assert rc == 0
    assert [c for c in calls if c[:2] == ["log", "-1"]] == []
    assert capsys.readouterr().out.strip() == ""


def test_duplicate_tip_shas_both_resolve_through_batch(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    _no_gh(monkeypatch)

    base_ts = int(time.time()) - 10 * 86400
    _git(repo, "checkout", "-q", "-b", "work/test/dup-a")
    _dated_commit(repo, "dup.txt", "dup", base_ts)
    shared_tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", "work/test/dup-b")
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == shared_tip
    _git(repo, "checkout", "-q", "main")

    calls = _recording_git(monkeypatch, lambda args: None)

    rc = main(["--format", "json", "--severity-min", "ok", "--max-age-days", "365"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = [json.loads(ln) for ln in out.splitlines() if ln.strip()]
    by_branch = {ln["branch"]: ln for ln in lines}

    assert "work/test/dup-a" in by_branch and "work/test/dup-b" in by_branch
    assert by_branch["work/test/dup-a"]["severity"] == by_branch["work/test/dup-b"]["severity"] == "WARNING"
    assert by_branch["work/test/dup-a"]["age_h"] == by_branch["work/test/dup-b"]["age_h"]

    no_walk_calls = [c for c in calls if c[:2] == ["log", "--no-walk"]]
    assert len(no_walk_calls) == 1
    assert no_walk_calls[0][3:] == [shared_tip], "distinct_shas must dedup the shared tip to one entry"


def test_missing_batch_line_falls_through_to_existing_now_default(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    _no_gh(monkeypatch)

    base_ts = int(time.time()) - 40 * 86400
    _git(repo, "checkout", "-q", "-b", "work/test/malformed")
    _dated_commit(repo, "m.txt", "m", base_ts)
    _git(repo, "checkout", "-q", "main")

    def intercept(args):
        if args == ["config", "user.email"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[:2] == ["log", "--no-walk"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return None

    calls = _recording_git(monkeypatch, intercept)

    rc = main(["--format", "json", "--severity-min", "ok"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = [json.loads(ln) for ln in out.splitlines() if ln.strip()]
    by_branch = {ln["branch"]: ln for ln in lines}

    assert "work/test/malformed" in by_branch
    assert by_branch["work/test/malformed"]["age_h"] <= 1

    per_branch_ct = [c for c in calls if c[:2] == ["log", "-1"] and c[2] == "--format=%ct"]
    assert per_branch_ct == [], "expected the batch-hit/missing-line path, not the per-branch fallback"


# ---------------------------------------------------------------------------
# The CRITICAL classification must be clearable by its own remedy. `gh pr list`
# orders newest-first, so reading a list POSITION (`prs[-1]`) selected the
# oldest of the five most recent PRs: a fresh PR opened to track the commits
# that outlived an already-merged one prepends to the list and was never the
# element read, leaving the sweep reporting the long-merged PR forever. Pins
# selection by `number`, not position.
# ---------------------------------------------------------------------------


def _write_multi_pr_gh_stub(bin_dir: Path, pr_map: dict) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    map_file = bin_dir / "multi-pr-map.json"
    map_file.write_text(json.dumps(pr_map))
    _install_gh_stub(
        bin_dir, map_file,
        "print(json.dumps([dict(pr, headRefName=b) for b, prs in m.items() for pr in prs]))",
    )


def test_newest_pr_wins_over_an_older_merged_one(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)

    base_ts = int(time.time()) - 10 * 86400
    branch = "work/test/reopened"

    _git(repo, "checkout", "-q", "-b", branch)
    _dated_commit(repo, "a.txt", "a", base_ts)
    merged_at_ts = base_ts + 30
    merged_at_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(merged_at_ts))
    for i in range(2):
        _dated_commit(repo, f"post{i}.txt", f"post{i}", merged_at_ts + 60 + i * 10)
    _git(repo, "checkout", "-q", "main")

    gh_stub_dir = tmp_path / "stub-bin"
    _write_multi_pr_gh_stub(gh_stub_dir, {
        branch: [
            {"number": 15, "state": "OPEN", "mergedAt": None},
            {"number": 11, "state": "MERGED", "mergedAt": merged_at_iso},
        ],
    })
    monkeypatch.setenv("PATH", f"{gh_stub_dir}{os.pathsep}{os.environ['PATH']}")

    rc = main(["--format", "json", "--severity-min", "ok", "--max-age-days", "365"])
    assert rc == 0
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    row = {ln["branch"]: ln for ln in lines}[branch]

    assert row["pr"]["number"] == 15, "the sweep read a list position, not the newest PR"
    assert row["severity"] != "CRITICAL", (
        "an open PR tracking the post-merge commits must clear CRITICAL -- "
        "otherwise the classification cannot be discharged by its own remedy"
    )


def test_repo_root_argument_sweeps_that_repo_not_the_process_cwd(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "work/test/aheadbranch")
    _commit(repo, "ahead.txt", "ahead")
    _git(repo, "checkout", "-q", "main")
    monkeypatch.setattr(obs.shutil, "which", lambda name: None)

    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)

    rc = main(
        ["--format", "json", "--max-age-days", "365", "--repo-root", str(repo)]
    )

    assert rc == 0
    rows = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert [r["branch"] for r in rows] == ["work/test/aheadbranch"]
    assert rows[0]["ahead"] == 1


def test_batched_pr_listing_selects_each_branchs_newest_pr(tmp_path, monkeypatch, capsys):
    """Equivalence of the one unscoped listing with a per-branch lookup, on two branches:
    each branch's row carries the highest-numbered PR among those the listing groups under
    its `headRefName`."""
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    for name in ("work/test/one", "work/test/two"):
        _git(repo, "checkout", "-q", "-b", name)
        _commit(repo, name.split("/")[-1] + ".txt", name)
        _git(repo, "checkout", "-q", "main")
    monkeypatch.setattr(obs.shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None)

    listing = [
        {"number": 4, "state": "MERGED", "mergedAt": "2026-01-01T00:00:00Z", "headRefName": "work/test/one"},
        {"number": 9, "state": "OPEN", "mergedAt": None, "headRefName": "work/test/one"},
        {"number": 6, "state": "OPEN", "mergedAt": None, "headRefName": "work/test/two"},
        {"number": 99, "state": "OPEN", "mergedAt": None, "headRefName": "work/test/unrelated"},
    ]
    real_run = obs._run

    def stub_gh(cmd, timeout=obs._GIT_TIMEOUT, cwd=None):
        if cmd[:1] == ["/usr/bin/gh"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(listing), stderr="")
        return real_run(cmd, timeout=timeout, cwd=cwd)

    monkeypatch.setattr(obs, "_run", stub_gh)

    rc = main(["--format", "json", "--max-age-days", "365"])

    assert rc == 0
    rows = {
        r["branch"]: r
        for r in (json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip())
    }
    assert rows["work/test/one"]["pr"]["number"] == 9
    assert rows["work/test/two"]["pr"]["number"] == 6


def test_failed_pr_listing_does_not_fan_out_per_branch(tmp_path, monkeypatch, capsys):
    """A failed `gh pr list` degrades every branch to "no PR data" with that one spawn --
    never a per-branch `gh` retry, which would fail the same way N times over."""
    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    for i in range(3):
        _git(repo, "checkout", "-q", "-b", f"work/test/b{i}")
        _commit(repo, f"b{i}.txt", f"b{i}")
        _git(repo, "checkout", "-q", "main")
    monkeypatch.setattr(obs.shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None)

    gh_calls = []
    real_run = obs._run

    def failing_gh(cmd, timeout=obs._GIT_TIMEOUT, cwd=None):
        if cmd[:1] == ["/usr/bin/gh"]:
            gh_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gh: not authenticated")
        return real_run(cmd, timeout=timeout, cwd=cwd)

    monkeypatch.setattr(obs, "_run", failing_gh)

    rc = main(["--format", "json", "--severity-min", "ok", "--max-age-days", "365"])

    assert rc == 0
    assert len(gh_calls) == 1, gh_calls
    rows = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert sorted(r["branch"] for r in rows) == [f"work/test/b{i}" for i in range(3)]
    assert all(r["pr"] is None for r in rows)
