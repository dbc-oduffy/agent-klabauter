"""hooks.example_retrieval_repo_detect composes the SessionStart lines: banner, freshness line, not-connected, nudge."""

import json
import time

from coordinator_core.hooks import example_retrieval_repo_detect as hook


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


def test_staleness_line_reads_the_verdict_cache_and_adds_the_fallback_when_not_current(tmp_path):
    repo = _repo(tmp_path, verdict="stale")
    line = hook.staleness_line(str(repo))
    assert line.startswith("Index freshness (example-retrieval-repo): stale; checked 2h ago")
    assert line.endswith("use Grep/Read.")


def test_staleness_line_is_none_without_a_cache(tmp_path):
    assert hook.staleness_line(str(_repo(tmp_path))) is None


def test_current_verdict_has_no_fallback(tmp_path):
    assert "use Grep/Read" not in hook.staleness_line(str(_repo(tmp_path, verdict="current")))


def test_banner_freshness_and_nudge_compose_in_order(tmp_path, monkeypatch):
    _quiet(monkeypatch, banner="example-retrieval-repo: fresh (HEAD aligned)")
    repo = _repo(tmp_path, rag_dir=True, verdict="current")
    lines = hook.compose_session_context(str(repo)).split("\n")
    assert lines[0] == "example-retrieval-repo: fresh (HEAD aligned)"
    assert lines[1].startswith("Use example-retrieval-repo before Grep/Glob for symbols")
    assert "mcp__project-rag__project_symbol_brief" in lines[1]
    assert len(lines) == 2


def _freshness_lines(context):
    return [l for l in context.split("\n") if l.startswith("example-retrieval-repo: ") or "Index freshness (example-retrieval-repo)" in l]


def test_stale_banner_and_stale_cache_compose_one_freshness_line(tmp_path, monkeypatch):
    _quiet(monkeypatch, banner="project-rag: STALE — 3 commits behind HEAD; refresh not queued; example-retrieval-repo queries may miss recent changes")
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
        _quiet(monkeypatch, banner=f"project-rag: STALE — 3 commits behind HEAD; {queued}; example-retrieval-repo queries may miss recent changes")
        context = hook.compose_session_context(str(repo))
        assert _freshness_lines(context) == []
        assert "not connected" not in context


def test_a_non_current_freshness_line_withholds_the_nudge(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    repo = _repo(tmp_path, rag_dir=True, verdict="stale")
    assert "Use example-retrieval-repo before" not in hook.compose_session_context(str(repo))


def test_no_rag_dir_means_no_nudge(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    assert hook.compose_session_context(str(_repo(tmp_path))) == ""


def test_not_connected_line_only_when_nothing_else_speaks_and_rag_is_absent(tmp_path, monkeypatch):
    _quiet(monkeypatch, present=False)
    assert hook.compose_session_context(str(_repo(tmp_path))) == "example-retrieval-repo not connected"
    _quiet(monkeypatch, banner="example-retrieval-repo: fresh (HEAD aligned)", present=False)
    assert "not connected" not in hook.compose_session_context(str(tmp_path))


def test_handler_wraps_the_lines_as_session_start_context(tmp_path, monkeypatch):
    _quiet(monkeypatch, banner="example-retrieval-repo: fresh (HEAD aligned)")
    result = hook._handler({"payload": {"cwd": str(_repo(tmp_path))}})
    assert result["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "example-retrieval-repo: fresh (HEAD aligned)" in _context(result)


def test_handler_is_silent_when_no_line_is_composed(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    assert hook._handler({"payload": {"cwd": str(_repo(tmp_path))}}) == {}


def test_detection_failure_degrades_to_the_remaining_lines(tmp_path, monkeypatch):
    def boom(cwd):
        raise RuntimeError("detect failed")

    monkeypatch.setattr(hook, "detect_banner", boom)
    monkeypatch.setattr(hook, "example_retrieval_repo_present", lambda: False)
    assert hook.compose_session_context(str(_repo(tmp_path))) == "example-retrieval-repo not connected"
