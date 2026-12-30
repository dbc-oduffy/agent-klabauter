"""hooks.example_retrieval_repo_detect composes the SessionStart lines: banner, freshness line, not-connected, nudge."""

import json
import os
import subprocess
import time

import pytest

from coordinator_core.hooks import example_retrieval_repo_detect as hook
from coordinator_core.testing import git_setup
from coordinator_core.ops import rag_freshness
from coordinator_core.win_portability import no_console_creationflags


def _context(result):
    return result["hookSpecificOutput"]["additionalContext"]


def _repo(tmp_path, *, rag_dir=False, verdict=None):
    (tmp_path / ".git").mkdir()
    if rag_dir:
        (tmp_path / ".project-rag").mkdir()
    if verdict:
        cache = tmp_path / ".coordinator-local"
        cache.mkdir()
        (cache / "index-freshness-verdict.json").write_text(
            json.dumps({"cache_version": 1, "verdict": verdict, "checked_epoch": time.time() - 7200}),
            encoding="utf-8",
        )
    return tmp_path


def _quiet(monkeypatch, banner="", present=True):
    monkeypatch.setattr(hook, "detect_banner", lambda cwd: banner)
    monkeypatch.setattr(hook, "example_retrieval_repo_present", lambda: present)


def test_staleness_line_reads_the_verdict_cache_and_adds_the_instruction_when_not_current(tmp_path):
    repo = _repo(tmp_path, verdict="stale")
    line = hook.staleness_line(str(repo))
    assert line.startswith("Index freshness (project-rag): stale; checked 2h ago")
    assert line.endswith(f"{hook._STALE_INSTRUCTION}.")
    assert "commits behind" not in line


def test_staleness_line_is_none_without_a_cache(tmp_path):
    assert hook.staleness_line(str(_repo(tmp_path))) is None


def test_current_verdict_without_a_recorded_commit_claims_nothing(tmp_path):
    line = hook.staleness_line(str(_repo(tmp_path, verdict="current")))
    assert "unknown" in line
    assert ": current" not in line
    assert hook._STALE_INSTRUCTION not in line


def _run_git(root, *args):
    proc = git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        check=True,
        **no_console_creationflags(),
    )
    return proc.stdout.strip()


def _commit(root, count=1):
    for _ in range(count):
        _run_git(root, "commit", "-q", "--allow-empty", "--no-verify", "-m", "c")
    return _run_git(root, "rev-parse", "HEAD")


def _record(root, commit, *, verdict="stale", age=0, behind_cached=5):
    cache = root / ".coordinator-local"
    cache.mkdir(exist_ok=True)
    row = {"index_behind_head": behind_cached}
    if commit:
        row["indexed_commit"] = commit
    blob = {
        "cache_version": 1,
        "verdict": verdict,
        "reason": None if verdict == "current" else "behind_head",
        "checked_epoch": time.time() - age,
        "row": row,
    }
    (cache / "index-freshness-verdict.json").write_text(json.dumps(blob), encoding="utf-8")


@pytest.fixture
def real_repo(tmp_path, monkeypatch):
    """A git repo with a `.project-rag` index whose graph.db time is 90 days old."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(hook, "_find_marker_upward", lambda *a, **k: None)
    monkeypatch.setattr(rag_freshness, "freshness_precondition", lambda root, **k: {"state": "unknown"})
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init", "-q")
    (repo / ".project-rag").mkdir()
    db = repo / ".project-rag" / "graph.db"
    db.write_text("db")
    old = time.time() - 90 * 86400
    os.utime(db, (old, old))
    return repo


def test_distance_is_counted_from_the_recorded_commit_not_the_graph_db_time(real_repo):
    indexed = _commit(real_repo)
    _commit(real_repo, 3)
    _record(real_repo, indexed, behind_cached=933)
    context = hook.compose_session_context(str(real_repo))
    assert "STALE — 3 commits behind HEAD" in context
    assert "933" not in context
    assert "days old" not in context


def test_recorded_commit_at_head_with_an_old_graph_db_is_fresh(real_repo):
    _record(real_repo, _commit(real_repo, 2), verdict="current", behind_cached=0)
    assert hook.detect_banner(str(real_repo)) == "project-rag: fresh (HEAD aligned)"


def test_an_old_record_at_head_says_when_it_was_checked(real_repo):
    _record(real_repo, _commit(real_repo), verdict="current", age=4 * 86400)
    assert hook.detect_banner(str(real_repo)) == "project-rag: fresh (HEAD aligned), index record checked 4d ago"


@pytest.mark.parametrize("verdict", ["current", "stale"])
def test_a_cached_verdict_whose_head_moved_shows_the_distance_now(real_repo, verdict):
    indexed = _commit(real_repo)
    _commit(real_repo, 2)
    _record(real_repo, indexed, verdict=verdict, age=7200)
    line = hook.staleness_line(str(real_repo))
    assert line.startswith("Index freshness (project-rag): stale, 2 commits behind HEAD; checked 2h ago")
    assert line.endswith(f"{hook._STALE_INSTRUCTION}.")


@pytest.mark.parametrize("commit", [None, "f" * 40, "--all"])
def test_no_usable_recorded_commit_states_no_number_and_no_freshness(real_repo, commit):
    _commit(real_repo, 2)
    _record(real_repo, commit, verdict="current", behind_cached=7)
    for text in (hook.detect_banner(str(real_repo)), hook.staleness_line(str(real_repo))):
        assert "unknown" in text
        assert "commits behind" not in text
        assert "fresh (" not in text
        assert ": current" not in text


def test_the_composed_output_carries_one_instruction(real_repo):
    indexed = _commit(real_repo)
    _commit(real_repo)
    _record(real_repo, indexed)
    context = hook.compose_session_context(str(real_repo))
    assert context.count(hook._STALE_INSTRUCTION) == 1
    assert context.count("ToolSearch(") == 1
    assert "use Grep/Read" not in context
    assert "Use the project index before" not in context


def test_the_more_recently_checked_record_wins(real_repo, monkeypatch):
    older = _commit(real_repo)
    newer = _commit(real_repo)
    _commit(real_repo)
    monkeypatch.setattr(rag_freshness, "_slugs_for", lambda root: ["repo"])
    _record(real_repo, older, age=7200)
    path = rag_freshness._marker_path(str(real_repo), None, ".verdict.json")
    path.parent.mkdir(parents=True)
    row = {"slug": "repo", "verdict": "stale", "reason": "behind_head", "indexed_commit": newer}
    reply = {"schema_version": rag_freshness.SCHEMA_VERSION, "repos": [row]}
    path.write_text(json.dumps({"fetched_at": time.time(), "reply": reply}), encoding="utf-8")
    assert "STALE — 1 commits behind HEAD" in hook.detect_banner(str(real_repo))
    _record(real_repo, older)
    assert "STALE — 2 commits behind HEAD" in hook.detect_banner(str(real_repo))
    reply["schema_version"] += 1
    path.write_text(json.dumps({"fetched_at": time.time() + 60, "reply": reply}), encoding="utf-8")
    assert "STALE — 2 commits behind HEAD" in hook.detect_banner(str(real_repo))


def test_an_index_ahead_of_head_is_not_called_aligned(real_repo):
    older = _commit(real_repo)
    newer = _commit(real_repo)
    _run_git(real_repo, "reset", "-q", "--hard", older)
    _record(real_repo, newer, verdict="current")
    assert hook.detect_banner(str(real_repo)) == "project-rag: fresh (no HEAD commits past the indexed commit)"


def test_a_stale_record_at_head_for_another_reason_is_not_fresh(real_repo):
    head = _commit(real_repo)
    _record(real_repo, head)
    path = real_repo / ".coordinator-local" / "index-freshness-verdict.json"
    blob = json.loads(path.read_text(encoding="utf-8"))
    blob["reason"] = "no_structural_db"
    path.write_text(json.dumps(blob), encoding="utf-8")
    banner = hook.detect_banner(str(real_repo))
    assert "STALE — at HEAD but recorded stale (no_structural_db)" in banner
    assert hook._STALE_INSTRUCTION in banner


def test_a_stale_record_without_a_commit_states_unknown_distance_and_the_instruction(real_repo):
    _commit(real_repo)
    _record(real_repo, None)
    banner = hook.detect_banner(str(real_repo))
    assert "STALE — distance from HEAD unknown (no recorded indexed commit)" in banner
    assert hook._STALE_INSTRUCTION in banner


def test_banner_freshness_and_nudge_compose_in_order(tmp_path, monkeypatch):
    _quiet(monkeypatch, banner="project-rag: fresh (HEAD aligned)")
    repo = _repo(tmp_path, rag_dir=True, verdict="current")
    lines = hook.compose_session_context(str(repo)).split("\n")
    assert lines[0] == "project-rag: fresh (HEAD aligned)"
    assert lines[1].startswith("Use the project index before Grep/Glob for symbols")
    select = 'ToolSearch("select:mcp__this-repo__symbol,mcp__project-rag__project_symbol_brief")'
    assert select in lines[1] and select in hook._STALE_INSTRUCTION
    assert len(lines) == 2


def _freshness_lines(context):
    return [l for l in context.split("\n") if l.startswith("example-retrieval-repo: ") or "Index freshness (project-rag)" in l]


def test_stale_banner_and_stale_cache_compose_one_freshness_line(tmp_path, monkeypatch):
    _quiet(monkeypatch, banner="project-rag: STALE — 3 commits behind HEAD; refresh not queued")
    repo = _repo(tmp_path, rag_dir=True, verdict="stale")
    freshness = _freshness_lines(hook.compose_session_context(str(repo)))
    assert len(freshness) == 1
    assert freshness[0].startswith("project-rag: STALE")


def test_cache_line_speaks_alone_when_there_is_no_banner(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    repo = _repo(tmp_path, rag_dir=True, verdict="stale")
    assert len(_freshness_lines(hook.compose_session_context(str(repo)))) == 1


def test_a_queued_refresh_leaves_no_freshness_line(tmp_path, monkeypatch):
    repo = _repo(tmp_path, rag_dir=True, verdict="stale")
    for queued in ("refresh queued", "refresh already queued"):
        _quiet(monkeypatch, banner=f"project-rag: STALE — 3 commits behind HEAD; {queued}")
        context = hook.compose_session_context(str(repo))
        assert _freshness_lines(context) == []
        assert "not connected" not in context


def test_a_non_current_freshness_line_withholds_the_nudge(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    repo = _repo(tmp_path, rag_dir=True, verdict="stale")
    assert "Use the project index before" not in hook.compose_session_context(str(repo))


def test_no_rag_dir_means_no_nudge(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    assert hook.compose_session_context(str(_repo(tmp_path))) == ""


def test_not_connected_line_only_when_nothing_else_speaks_and_rag_is_absent(tmp_path, monkeypatch):
    _quiet(monkeypatch, present=False)
    assert hook.compose_session_context(str(_repo(tmp_path))) == "project-rag not connected"
    _quiet(monkeypatch, banner="project-rag: fresh (HEAD aligned)", present=False)
    assert "not connected" not in hook.compose_session_context(str(tmp_path))


def test_handler_wraps_the_lines_as_session_start_context(tmp_path, monkeypatch):
    _quiet(monkeypatch, banner="project-rag: fresh (HEAD aligned)")
    result = hook._handler({"payload": {"cwd": str(_repo(tmp_path))}})
    assert result["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "project-rag: fresh (HEAD aligned)" in _context(result)


def test_handler_is_silent_when_no_line_is_composed(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    assert hook._handler({"payload": {"cwd": str(_repo(tmp_path))}}) == {}


def test_detection_failure_degrades_to_the_remaining_lines(tmp_path, monkeypatch):
    def boom(cwd):
        raise RuntimeError("detect failed")

    monkeypatch.setattr(hook, "detect_banner", boom)
    monkeypatch.setattr(hook, "example_retrieval_repo_present", lambda: False)
    assert hook.compose_session_context(str(_repo(tmp_path))) == "project-rag not connected"
