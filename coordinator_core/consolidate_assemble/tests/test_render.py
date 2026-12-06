"""render_report: every point heads one block with Recommend/Missing evidence; ASCII; capped lines."""

from __future__ import annotations

import json

from coordinator_core.consolidate_assemble.render import (
    COMMIT_CAP,
    PATH_CAP,
    render_report,
)


def _point(pid, rec, evidence=None, **kw):
    return {
        "id": pid,
        "question": kw.get("question", f"question for {pid} — café?"),
        "dispositions": [
            {"value": "absorb", "resolves": ["d-x"]},
            {"value": "skip", "resolves": [], "guidance": "leave it"},
        ],
        "evidence": evidence if evidence is not None else {},
        "recommendation": rec,
        "reason": kw.get("reason", "insufficient-evidence"),
    }


def _obj(points, **gates):
    return {
        "preflight": {"current_branch": "work", "main_branch": "main"},
        "gates": {"branches": [], "worktrees": [], **gates},
        "directives": [
            {"id": "d-fetch-prune", "cli": "fetch-prune", "args": [], "depends_on": None},
            {"id": "d-x", "cli": "merge-only", "args": ["b", "b"], "depends_on": "j-absorb-b"},
        ],
        "judgment_points": points,
    }


def _blocks(report):
    return [ln for ln in report.splitlines() if ln.startswith("## ")]


def test_every_point_has_one_block_and_a_verdict_line():
    pts = [
        _point("j-absorb-b", {"disposition": "absorb", "rationale": "HEAD lacks a.py"}),
        _point("j-delete-c", None, {"missing_evidence": "no PR evidence; gh pr list --head c"}),
        _point("j-behind-main", None, {}, reason="stated reason"),
    ]
    report = render_report(_obj(pts))
    headers = _blocks(report)
    for p in pts:
        assert headers.count(f"## {p['id']}") == 1
    lines = report.splitlines()
    for p in pts:
        i = lines.index(f"## {p['id']}")
        nxt = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("## ")), len(lines))
        block = "\n".join(lines[i:nxt])
        assert "Recommend:" in block or "Missing evidence:" in block
    assert "Missing evidence: no PR evidence; gh pr list --head c" in report
    assert "Missing evidence: stated reason" in report
    assert "Recommend: absorb - HEAD lacks a.py" in report


def test_ascii_only_and_line_length():
    long_q = "word " * 120
    pts = [_point("j-absorb-b", None, {"missing_evidence": "x " * 200}, question=long_q)]
    report = render_report(_obj(pts))
    report.encode("ascii")
    assert all(len(ln) <= 200 for ln in report.splitlines())
    dashed = render_report(_obj([_point("j-absorb-b", None, question="one \u2014 two \u00e9")]))
    assert "one -- two \\xe9" in dashed


def test_commit_and_path_caps_name_omissions():
    commits = [f"abc{i:04d} subject {i}" for i in range(COMMIT_CAP + 3)]
    paths = [f"dir/f{i}.py" for i in range(PATH_CAP + 4)]
    ev = {"commit_count": len(commits), "commits": commits, "changed_paths": paths, "omitted": 2}
    report = render_report(_obj([_point("j-absorb-b", {"disposition": "absorb", "rationale": "r"}, ev)]))
    assert "... 5 more commit(s) omitted" in report
    assert "... 4 more path(s) omitted" in report
    assert f"abc{COMMIT_CAP:04d}" not in report


def test_merge_ready_summarises_counts_and_example_lists_recommended_only():
    ev = {
        "branches": [{"category": "stale"}, {"category": "stale"}, {"category": "main"}],
        "worktrees": [{"category": "stale-absorbed"}],
    }
    pts = [
        _point("j-merge-ready", {"disposition": "stop-here", "rationale": "1 directive"}, ev),
        _point("j-delete-c", None, {"missing_evidence": "m"}),
    ]
    report = render_report(_obj(pts))
    assert "branches: 3 (main=1, stale=2)" in report
    example = report[report.index("## Decisions file"):]
    start = example.index("{")
    assert json.loads(example[start:example.rindex("}") + 1]) == {"j-merge-ready": "stop-here"}


def test_free_directives_worktrees_refused_and_gate_sections():
    obj = _obj(
        [_point("j-absorb-b", None, {"missing_evidence": "m"})],
        superseded_refused=[{"branch": "b", "sha": "deadbeef", "reason": "not an ancestor"}],
        test_gate={"depends_on": ["d-x"], "pre_absorb_head": "h1", "changed_files_command": ["git", "diff"],
                   "test_command": "pytest", "scope": "targeted"},
    )
    obj["gates"]["worktrees"] = [{"path": "/w/one", "branch": "b", "category": "stale-absorbed", "dirty": False}]
    report = render_report(obj)
    free = report[report.index("## Runs without an answer"):report.index("## j-absorb-b")]
    assert "d-fetch-prune" in free and "d-x" not in free
    assert "## Worktrees" in report and "/w/one" in report
    assert "## Superseded refused" in report and "deadbeef" in report
    assert "## Test gate" in report and "pre-absorb HEAD: h1" in report


def test_empty_object_does_not_raise():
    assert render_report({}).startswith("# consolidate-assemble brief")
