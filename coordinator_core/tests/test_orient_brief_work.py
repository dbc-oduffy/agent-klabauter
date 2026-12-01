"""Work-state family of `orient_brief`: one test per R0 requirement row (REQ-W1..REQ-W9).

Every test builds a `tmp_path` fixture repo. Where the shipped op answers the same question
(`records.query`, `plan.list_orphaned`, `plugin_health.scan`, the memo surfacer), the test
pins the family's output against it on the same fixture.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

from coordinator_core.orient_brief import _work
from coordinator_core.session_hub_path import hub_for_common

_DAY = 86400


def _repo(tmp_path: Path) -> Path:
    git = tmp_path / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    return tmp_path


def _handoff(
    root: Path,
    name: str,
    *,
    title: str = "A handoff",
    status: str = "open",
    state: str = "ready_to_fire",
    created: str = "2026-10-01",
    extra: str = "",
    body: str = "body\n",
) -> Path:
    path = root / "state" / "handoffs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\ntitle: {title}\nstatus: {status}\ndeployment_state: {state}\n"
        f"created: {created}\n{extra}---\n{body}",
        encoding="utf-8",
    )
    return path


def _plan(root: Path, name: str, *, status: str = "approved", created: str = "2026-09-01", extra: str = "") -> Path:
    path = root / "docs" / "plans" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntitle: {name}\nstatus: {status}\ncreated: {created}\n{extra}---\nbody\n", encoding="utf-8")
    return path


def _age(path: Path, days: int) -> None:
    stamp = time.time() - days * _DAY
    os.utime(path, (stamp, stamp))


def _by_id(entries: list[dict]) -> dict[str, dict]:
    return {e["id"]: e for e in entries}


def _collect(root: Path, cadence: str = "week"):
    return _work.collect(cadence, repo_root=root)


@pytest.fixture(autouse=True)
def _quiet_environment(monkeypatch, tmp_path_factory):
    """No drift points, no addon sentinels, no RAG directive, no memo feature unless a test asks."""
    empty = tmp_path_factory.mktemp("harness-env")
    monkeypatch.setenv("HOME", str(empty))
    monkeypatch.setenv("USERPROFILE", str(empty))
    monkeypatch.setenv("CLAUDE_HOME", str(empty))
    monkeypatch.setenv("COORDINATOR_PLUGINS_ROOT", str(empty / "plugins"))
    monkeypatch.setenv("COORDINATOR_CONSUMER_HEALTH_ROOT", str(empty / "consumer"))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(empty))
    (empty / ".claude").mkdir()
    (empty / ".claude" / "settings.json").write_text(json.dumps({"effortLevel": "medium"}))
    monkeypatch.setattr("coordinator_core.ops.check_rag_state.check_rag_state", lambda: ("fresh", 0))
    monkeypatch.setattr("coordinator_core.machine_profile.feature_enabled", lambda name: False)


def test_clean_fixture_emits_nothing(tmp_path):
    result = _collect(_repo(tmp_path))
    assert result.directives == [] and result.judgment_points == []


def test_every_requirement_row_is_cited_in_the_module():
    source = Path(_work.__file__).read_text(encoding="utf-8")
    for n in range(1, 10):
        assert f"REQ-W{n}" in source


def test_status_vocabulary_tracks_the_shipped_plan_census():
    from coordinator_core.ops import draft_plan_aging as dpa

    assert _work._KNOWN_NON_TERMINAL_PLAN_STATUSES == dpa._KNOWN_NON_TERMINAL_PLAN_STATUSES
    assert _work._CARRY_OBSERVABILITY_FIX_LANDED_ON == dpa._CARRY_OBSERVABILITY_FIX_LANDED_ON
    assert _work._ORPHAN_AGE_DAYS == dpa.AGING_THRESHOLD_DAYS
    assert _work._PLAN_SIDECAR_SUFFIXES == dpa.SIDECAR_SUFFIXES


def test_a_failing_probe_loses_only_its_own_entries(tmp_path, monkeypatch, capsys):
    root = _repo(tmp_path)
    _handoff(root, "a.md")

    def boom(*_args):
        raise OSError("disk")

    monkeypatch.setattr(_work, "_scan_handoffs", boom)
    monkeypatch.setattr("coordinator_core.ops.check_rag_state.check_rag_state", lambda: ("stale", 1))
    result = _collect(root)
    assert "d-rag-staleness-regen" in _by_id(result.directives)
    assert "work/handoffs: OSError" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# REQ-W1: stale executing plans
# ---------------------------------------------------------------------------


def test_req_w1_stale_executing_plans_emit_no_directive(tmp_path):
    root = _repo(tmp_path)
    old = _plan(root, "2026-09-01-old.md", status="executing")
    _age(old, 10)
    fresh = _plan(root, "2026-09-02-fresh.md", status="executing")
    _age(fresh, 1)
    done = _plan(root, "2026-09-03-approved.md", status="approved")
    _age(done, 30)
    prefix = _plan(root, "2026-09-04-prefix.md", status="executing-foo")
    _age(prefix, 5)

    assert "d-handoff-triage-stale-plans" not in _by_id(_collect(root).directives)


# ---------------------------------------------------------------------------
# REQ-W2 / REQ-W3: handoff triage, pinned against records.query
# ---------------------------------------------------------------------------


def _records_listing(root: Path, where: str, **extra) -> list[str]:
    from coordinator_core.ops import records_query as rq

    params = {"type": "handoff", "where": where, "format": "markdown-list", "limit": 0, **extra}
    return rq._handler(params, root)["records"].splitlines()


_TITLES = [
    "plain title",
    '"double quoted"',
    "'single quoted'",
    '"with \\"escapes\\""',
    "has # a comment",
    "colon: inside",
    "> \n  folded across\n  two lines",
]


def _ready_fixture(root: Path, count: int) -> None:
    for i in range(count):
        _handoff(
            root,
            f"2026-09-{i + 1:02d}-h{i}.md",
            title=_TITLES[i % len(_TITLES)],
            created=f"2026-09-{i + 1:02d}",
        )


def test_req_w2_ready_listing_matches_records_query(tmp_path):
    root = _repo(tmp_path)
    _ready_fixture(root, 10)
    expected = _records_listing(
        root, "deployment_state=ready_to_fire AND status=open", sort="-created"
    )
    detail = _by_id(_collect(root).directives)["d-handoff-triage-ready"]["detail"]
    assert detail.splitlines() == expected


def test_req_w2_ready_listing_caps_at_fifteen_lines(tmp_path):
    root = _repo(tmp_path)
    _ready_fixture(root, 20)
    expected = _records_listing(
        root, "deployment_state=ready_to_fire AND status=open", sort="-created"
    )
    detail = _by_id(_collect(root).directives)["d-handoff-triage-ready"]["detail"].splitlines()
    assert detail[:15] == expected[:15]
    assert detail[15] == ""
    assert detail[16].endswith("more — run `workday-start-handoff-triage ready` to see them all")
    assert detail[16].startswith(f"+{len(expected) - 15 + 1} more")


def test_req_w2_excludes_consumed_marker_and_other_states(tmp_path):
    root = _repo(tmp_path)
    _handoff(root, "a-live.md", title="live")
    _handoff(root, "b-consumed.md", title="consumed", body="text\n<!-- consumed: 2026-10-01 by s -->\n")
    _handoff(root, "c-claimed.md", title="claimed", status="claimed")
    _handoff(root, "d-gated.md", title="gated", state="awaiting_gate")
    expected = _records_listing(root, "deployment_state=ready_to_fire AND status=open", sort="-created")
    detail = _by_id(_collect(root).directives)["d-handoff-triage-ready"]["detail"]
    assert detail.splitlines() == expected
    assert "consumed" not in detail and "[claimed]" not in detail


def test_req_w2_live_ledger_claim_suppresses_and_dead_one_does_not(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _handoff(root, "a-held.md", title="held", created="2026-10-02")
    _handoff(root, "b-dead.md", title="dead holder", created="2026-10-01")
    claims = hub_for_common(root / ".git") / "handoff-claims"
    for name, session in (("a-held.md", "live-session"), ("b-dead.md", "dead-session")):
        (claims / name).mkdir(parents=True)
        (claims / name / "session_id").write_text(session)
    monkeypatch.setattr(
        "coordinator_core.claim_state.cs_claim_holder_live",
        lambda claim_dir: Path(claim_dir).name == "a-held.md",
    )
    detail = _by_id(_collect(root).directives)["d-handoff-triage-ready"]["detail"]
    assert "dead holder" in detail and "held](" not in detail


def test_req_w2_absent_when_nothing_is_ready(tmp_path):
    root = _repo(tmp_path)
    _handoff(root, "a.md", state="shipped", status="closed")
    assert "d-handoff-triage-ready" not in _by_id(_collect(root).directives)


def test_req_w3_awaiting_gate_listing_and_stale_subset(tmp_path):
    root = _repo(tmp_path)
    recent = (date.today() - timedelta(days=1)).isoformat()
    for i in range(3):
        _handoff(root, f"g{i}.md", title=f"gated {i}", state="awaiting_gate", created=f"2026-08-0{i + 1}")
    _handoff(root, "g-recent.md", title="recent", state="awaiting_gate", created=recent)
    where = "deployment_state=awaiting_gate AND status=open"
    full = _records_listing(root, where, sort="-created")
    stale = _records_listing(root, where, older_than="6d")
    detail = _by_id(_collect(root).directives)["d-handoff-triage-awaiting-gate"]
    assert detail["args"] == ["awaiting-gate"]
    assert detail["detail"].splitlines() == full + ["--- awaiting_gate, older than 6d ---"] + stale


def test_req_w3_each_section_caps_on_its_own(tmp_path):
    root = _repo(tmp_path)
    for i in range(20):
        _handoff(root, f"g{i:02d}.md", title=f"gated {i}", state="awaiting_gate", created=f"2026-08-{i + 1:02d}")
    lines = _by_id(_collect(root).directives)["d-handoff-triage-awaiting-gate"]["detail"].splitlines()
    separator = lines.index("--- awaiting_gate, older than 6d ---")
    first, second = lines[:separator], lines[separator + 1:]
    assert len(first) == 17 and first[-1].startswith("+5 more")
    assert len(second) == 17 and second[-1].startswith("+6 more")


def test_req_w3_absent_when_nothing_awaits_a_gate(tmp_path):
    root = _repo(tmp_path)
    _handoff(root, "a.md")
    assert "d-handoff-triage-awaiting-gate" not in _by_id(_collect(root).directives)


# ---------------------------------------------------------------------------
# REQ-W4: orphaned-plan tiers, pinned against plan.list_orphaned
# ---------------------------------------------------------------------------


def _orphan_fixture(root: Path) -> None:
    _plan(root, "2026-09-01-authorized.md", extra="deliverable_id: dlv-a\nexecution_authorized_by: PM\n")
    _plan(root, "2026-09-01-parked.md", created="2026-08-01", extra="deliverable_id: dlv-b\n")
    _plan(root, "2026-08-01-also-parked.md", created="2026-08-01")
    _plan(root, "2026-10-03-recent.md", created=date.today().isoformat())
    _plan(root, "2026-07-01-legacy.md", created="2026-07-01", extra="deliverable_id: dlv-c\n")
    _plan(root, "2026-09-02-owned.md", extra="deliverable_id: dlv-owned\n")
    _plan(root, "2026-09-03-mystery.md", status="mystery")
    _plan(root, "2026-09-04-done.md", status="implemented")
    _plan(root, "2026-09-01-parked.review.md", status="approved")
    (root / "docs" / "plans" / "INDEX.md").write_text("no frontmatter\n")
    _handoff(root, "owner.md", extra="deliverable_id: dlv-owned\n")


def test_req_w4_tiers_match_the_shipped_census(tmp_path):
    from coordinator_core.ops.draft_plan_aging import list_orphaned

    root = _repo(tmp_path)
    _orphan_fixture(root)
    census = list_orphaned(root, 14)
    lines = _by_id(_collect(root).directives)["d-plan-orphan-tiers"]["detail"].splitlines()
    assert lines[0] == (
        f"P1 authorized_orphan: {census['authorized_orphan'][0]['path']} (execution_authorized_by=PM)"
    )
    assert f"P3 parked: {census['parked_count']} unowned plan(s), no authorization, age >= 14d" in lines
    assert any(l.startswith(f"legacy_unjoinable: {census['legacy_unjoinable_count']} plan(s)") for l in lines)
    assert any("unrecognized_status: docs/plans/2026-09-03-mystery.md (status='mystery')" == l for l in lines)
    assert census["owned_count"] == 1 and "2026-09-02-owned" not in "\n".join(lines)


def test_req_w4_unrecognized_status_lists_ten_then_counts_the_rest(tmp_path):
    root = _repo(tmp_path)
    for i in range(13):
        _plan(root, f"2026-09-{i + 1:02d}-odd.md", status="odd", extra="execution_authorized_by: PM\n")
    lines = _by_id(_collect(root).directives)["d-plan-orphan-tiers"]["detail"].splitlines()
    unrecognized = [l for l in lines if l.startswith("unrecognized_status")]
    assert len(unrecognized) == 11 and unrecognized[-1] == "unrecognized_status: +3 more"


def test_req_w4_reads_authorization_past_a_long_header(tmp_path):
    root = _repo(tmp_path)
    header = "".join(f"# filler line {i} padding padding padding padding\n" for i in range(400))
    _plan(root, "2026-09-01-long.md", extra=header + "execution_authorized_by: PM\n")
    detail = _by_id(_collect(root).directives)["d-plan-orphan-tiers"]["detail"]
    assert "P1 authorized_orphan: docs/plans/2026-09-01-long.md (execution_authorized_by=PM)" in detail


def test_req_w4_truncates_external_text(tmp_path):
    root = _repo(tmp_path)
    _plan(root, "2026-09-01-wordy.md", extra="execution_authorized_by: " + "x" * 400 + "\n")
    detail = _by_id(_collect(root).directives)["d-plan-orphan-tiers"]["detail"]
    assert "x" * 200 + "…" in detail and "x" * 201 not in detail


def test_req_w4_absent_when_every_plan_is_owned_or_terminal(tmp_path):
    root = _repo(tmp_path)
    _plan(root, "2026-09-01-done.md", status="implemented")
    assert "d-plan-orphan-tiers" not in _by_id(_collect(root).directives)


# ---------------------------------------------------------------------------
# REQ-W5: effort and model drift
# ---------------------------------------------------------------------------


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"HOME": str(tmp_path), "CLAUDE_PROJECT_DIR": str(tmp_path / "proj"), **extra}


def _settings(tmp_path: Path, effort: str | None) -> None:
    (tmp_path / ".claude").mkdir(exist_ok=True)
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({} if effort is None else {"effortLevel": effort}))


def _transcript(tmp_path: Path, session: str, model: str) -> None:
    folder = tmp_path / ".claude" / "projects" / "some-project"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session}.jsonl").write_text(
        '{"model": "claude-opus-5"}\n' + json.dumps({"message": {"model": model}}) + "\n"
    )


def test_req_w5_clean_environment_emits_nothing(tmp_path):
    _settings(tmp_path, "medium")
    _transcript(tmp_path, "sid", "claude-opus-5-1")
    assert _work._em_environment_points(_env(tmp_path, CLAUDE_CODE_SESSION_ID="sid")) == []


def test_req_w5_effort_drift_and_model_drift_are_reportable_points(tmp_path):
    _settings(tmp_path, "high")
    _transcript(tmp_path, "sid", "claude-sonnet-5")
    points = _by_id(_work._em_environment_points(_env(tmp_path, CLAUDE_CODE_SESSION_ID="sid")))
    assert set(points) == {"j-em-env-effort", "j-em-env-model"}
    for point in points.values():
        assert point["reportable"] is True and point["reason"] == "recommendation-forbidden"
        assert [d["value"] for d in point["dispositions"]] == [point["dispositions"][0]["value"], "leave"]
    assert [d["value"] for d in points["j-em-env-effort"]["dispositions"]] == ["pin", "leave"]
    assert [d["value"] for d in points["j-em-env-model"]["dispositions"]] == ["switch", "leave"]


def test_req_w5_unpinned_effort_is_a_point(tmp_path):
    _settings(tmp_path, None)
    assert [p["id"] for p in _work._em_environment_points(_env(tmp_path))] == ["j-em-env-effort"]


def test_req_w5_unresolvable_transcript_degrades_to_silent(tmp_path):
    _settings(tmp_path, "medium")
    assert _work._em_environment_points(_env(tmp_path, CLAUDE_CODE_SESSION_ID="missing")) == []


def test_req_w5_project_settings_win_over_user_settings(tmp_path):
    _settings(tmp_path, "high")
    proj = tmp_path / "proj" / ".claude"
    proj.mkdir(parents=True)
    (proj / "settings.local.json").write_text(json.dumps({"effortLevel": "medium"}))
    assert _work._em_environment_points(_env(tmp_path)) == []


# ---------------------------------------------------------------------------
# REQ-W6: addon health, pinned against plugin_health.scan
# ---------------------------------------------------------------------------


def _sentinel(base: Path, plugin: str, **fields) -> None:
    folder = base / plugin / "data"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "doctor-last-run.json").write_text(json.dumps(fields))


def _addon_fixture(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    plugins, consumer = tmp_path / "plugins", tmp_path / "consumer"
    monkeypatch.setenv("COORDINATOR_PLUGINS_ROOT", str(plugins))
    monkeypatch.setenv("COORDINATOR_CONSUMER_HEALTH_ROOT", str(consumer))
    ran = "2026-01-01T00:00:00Z"
    _sentinel(plugins, "red-one", verdict="RED", ran_at=ran, red_probes=["p1", "p2"], hint="fix it")
    _sentinel(plugins, "amber-one", verdict="AMBER", ran_at=ran)
    _sentinel(plugins, "green-old", verdict="GREEN", ran_at=ran)
    _sentinel(plugins, "weird", verdict="PURPLE", ran_at=ran)
    _sentinel(consumer, "consumer-red", verdict="RED", ran_at=ran)
    (plugins / "_pre-refresh-snapshots" / "x" / "data").mkdir(parents=True)
    (plugins / "_pre-refresh-snapshots" / "x" / "data" / "doctor-last-run.json").write_text("{}")
    (plugins / "never-run" / "commands").mkdir(parents=True)
    (plugins / "never-run" / "commands" / "doctor.md").write_text("doctor")
    (plugins / "nested" / "plugin" / "commands").mkdir(parents=True)
    (plugins / "nested" / "plugin" / "commands" / "doctor.md").write_text("doctor")
    (plugins / "no-doctor" / "commands").mkdir(parents=True)
    hooks = plugins / "hooked" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "hooks.json").write_text(
        json.dumps({"hooks": {"SessionStart": [{"hooks": [{"command": "run ${CLAUDE_PLUGIN_ROOT}/scripts/gone.sh"}]}]}})
    )
    return plugins, consumer


def test_req_w6_addon_health_matches_the_shipped_scan(monkeypatch, tmp_path):
    from coordinator_core.plugin_health import scan

    _addon_fixture(monkeypatch, tmp_path)
    expected, _ = scan._run("--red-only")
    directives = _work._addon_health_directives()
    assert [d["detail"] for d in directives] == expected
    assert [d["id"] for d in directives] == [f"d-addon-health-{i}" for i in range(1, len(expected) + 1)]
    assert all(d["cli"] == "scan-addon-health" and d["args"] == ["--red-only"] for d in directives)
    assert len(expected) <= 5


def test_req_w6_unreadable_sentinel_is_not_a_finding(monkeypatch, tmp_path):
    plugins = tmp_path / "plugins"
    monkeypatch.setenv("COORDINATOR_PLUGINS_ROOT", str(plugins))
    (plugins / "broken" / "data").mkdir(parents=True)
    (plugins / "broken" / "data" / "doctor-last-run.json").write_text("{not json")
    assert _work._addon_health_directives() == []


# ---------------------------------------------------------------------------
# REQ-W7: inbound cross-repo memos
# ---------------------------------------------------------------------------


def _memo(root: Path, name: str, **fields: str) -> None:
    inbox = root / "state" / "cross-repo" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{k}: {v}\n" for k, v in {"status": "open", "kind": "ask", "from": "peer", **fields}.items())
    (inbox / name).write_text(f"---\n{body}---\nbody\n", encoding="utf-8")


@pytest.fixture
def memos_on(monkeypatch):
    monkeypatch.setattr("coordinator_core.machine_profile.feature_enabled", lambda name: True)


def test_req_w7_memo_points_order_and_shape(tmp_path, memos_on):
    root = _repo(tmp_path)
    _memo(root, "a.md", created="2026-10-01", title="older ask")
    _memo(root, "b.md", created="2026-10-02", title="newer ask")
    _memo(root, "c.md", created="2026-10-03", title="a note", kind="fyi")
    _memo(root, "d.md", created="2026-10-03", title="in flight", status="in_progress", picked_up_by="s|1")
    _memo(root, "e.md", created="2026-05-01", title="grandfathered")
    _memo(root, "f.md", created="2026-10-03", title="done", status="actioned")
    points = _collect(root).judgment_points
    assert [p["id"] for p in points] == ["j-memo-1", "j-memo-2", "j-memo-3", "j-memo-4"]
    assert [p["question"].split("|")[3] for p in points] == [
        "in flight [CLAIMED by s–1]",
        "newer ask",
        "older ask",
        "a note",
    ]
    for point in points:
        assert point["reason"] == "recommendation-forbidden" and point["recommendation"] is None
        assert [d["value"] for d in point["dispositions"]] == ["accept", "decline", "surface_to_pm"]


def test_req_w7_matches_the_shipped_surfacer_lines(tmp_path, memos_on):
    from coordinator_core.ops import workday_start_cross_repo_memo_surface as surface

    root = _repo(tmp_path)
    for i in range(5):
        _memo(root, f"m{i}.md", created=f"2026-10-0{i + 1}", title=f"memo {i}", kind="fyi" if i % 2 else "ask")
    expected = sorted(surface._list_qualifying_lines(str(root / "state" / "cross-repo" / "inbox")))
    questions = [p["question"].split(": ", 1)[1] for p in _collect(root).judgment_points]
    assert sorted(questions) == expected


def test_req_w7_caps_at_fifteen_with_one_overflow_point(tmp_path, memos_on):
    root = _repo(tmp_path)
    for i in range(18):
        _memo(root, f"m{i:02d}.md", created="2026-10-01", title=f"memo {i}")
    points = _collect(root).judgment_points
    assert len(points) == 16 and points[-1]["id"] == "j-overflow-memo"
    assert "workday-start-cross-repo-memo-surface" in points[-1]["evidence"]
    assert [d["value"] for d in points[-1]["dispositions"]] == ["run_list_command", "leave_for_now"]


def test_req_w7_suppressed_at_session(tmp_path, memos_on):
    root = _repo(tmp_path)
    _memo(root, "a.md", created="2026-10-01", title="ask")
    assert _collect(root, "session").judgment_points == []
    assert len(_collect(root, "week").judgment_points) == 1


def test_req_w7_absent_when_the_feature_is_off_or_the_inbox_is_missing(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _memo(root, "a.md", created="2026-10-01", title="ask")
    assert _collect(root).judgment_points == []
    monkeypatch.setattr("coordinator_core.machine_profile.feature_enabled", lambda name: True)
    assert _collect(_repo(tmp_path / "empty")).judgment_points == [] if (tmp_path / "empty").mkdir() is None else True


# ---------------------------------------------------------------------------
# REQ-W8: example-retrieval-repo state
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer,emits",
    [(("stale", 0), True), (("unknown", 1), True), (("fresh", 0), False), (("absent", 0), False), (("", 1), False)],
)
def test_req_w8_rag_staleness(monkeypatch, answer, emits):
    monkeypatch.setattr("coordinator_core.ops.check_rag_state.check_rag_state", lambda: answer)
    directives = _work._rag_directive()
    assert bool(directives) is emits
    if emits:
        assert directives[0]["id"] == "d-rag-staleness-regen" and directives[0]["cli"] == "generate-repomap"
        assert directives[0]["detail"].startswith(f"example-retrieval-repo state={answer[0]!r} — regenerate repomap.")


def test_family_spawns_nothing_without_an_agent_worktree(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _handoff(root, "a.md")
    _plan(root, "2026-09-01-p.md", extra="execution_authorized_by: PM\n")

    def forbidden(*args, **kwargs):
        raise AssertionError(f"spawned: {args}")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    assert _collect(root).directives


# ---------------------------------------------------------------------------
# Month folders and unfired reviewed batons
# ---------------------------------------------------------------------------

_BATON = "d-unfired-reviewed-batons"


def _month_handoff(root: Path, name: str, *, created: str = "2026-11-02", extra: str = "", month: str = "2026-11") -> str:
    rel = f"state/handoffs/{month}/{name}"
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\ntitle: baton {name}\nstatus: open\ndeployment_state: ready_to_fire\ncreated: {created}\n"
        f"deliverable_id: dlv-1\n{extra}---\nbody\n",
        encoding="utf-8",
    )
    return rel


def _reviewed_plan(root: Path, status: str = "reviewed") -> None:
    path = root / "docs" / "plans" / "2026-11" / "p.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntitle: p\nstatus: {status}\ndeliverable_id: dlv-1\ncreated: 2026-11-01\n---\nb\n", encoding="utf-8")


def test_month_folder_handoff_lists_at_its_real_path_in_the_ready_triage(tmp_path):
    root = _repo(tmp_path)
    rel = _month_handoff(root, "a.md")
    detail = _by_id(_collect(root).directives)["d-handoff-triage-ready"]["detail"]
    assert detail == f"- [baton a.md]({rel}) — ready_to_fire"


def test_month_folder_live_ledger_claim_resolves_at_the_month_path(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _month_handoff(root, "held.md", created="2026-11-03")
    _month_handoff(root, "free.md", created="2026-11-02")
    claim = hub_for_common(root / ".git") / "handoff-claims" / "held.md"
    claim.mkdir(parents=True)
    (claim / "session_id").write_text("live-session")
    seen = []

    def live(claim_dir):
        seen.append(Path(claim_dir).name)
        return True

    monkeypatch.setattr("coordinator_core.claim_state.cs_claim_holder_live", live)
    detail = _by_id(_collect(root).directives)["d-handoff-triage-ready"]["detail"]
    assert "free.md" in detail and "held.md" not in detail and seen


def test_month_folder_plans_join_the_orphan_census(tmp_path):
    root = _repo(tmp_path)
    path = root / "docs" / "plans" / "2026-11" / "authorized.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nstatus: executing\ncreated: 2026-11-01\nexecution_authorized_by: PM\n---\nb\n", encoding="utf-8")
    done = root / "docs" / "plans" / "2026-11" / "done.md"
    done.write_text("---\nstatus: implemented\ncreated: 2026-11-01\nexecution_authorized_by: PM\n---\nb\n", encoding="utf-8")
    detail = _by_id(_collect(root).directives)["d-plan-orphan-tiers"]["detail"]
    assert detail == "P1 authorized_orphan: docs/plans/2026-11/authorized.md (execution_authorized_by=PM)"


def test_authorized_orphans_cap_at_fifteen_with_a_more_line(tmp_path):
    root = _repo(tmp_path)
    for i in range(20):
        _plan(root, f"2026-10-{i + 1:02d}-a.md", extra="execution_authorized_by: PM\n")
    lines = _by_id(_collect(root).directives)["d-plan-orphan-tiers"]["detail"].splitlines()
    assert len(lines) == 16 and lines[-1] == "P1 authorized_orphan: +5 more"


def test_unfired_reviewed_baton_in_a_month_folder_is_named(tmp_path):
    root = _repo(tmp_path)
    rel = _month_handoff(root, "a.md")
    _reviewed_plan(root)
    entry = _by_id(_collect(root, "session").directives)[_BATON]
    assert entry["detail"].startswith(f"- [baton a.md]({rel}) — reviewed and ready, unfired since 2026-11-02; plan docs/plans/2026-11/p.md")
    assert entry["detail"].endswith("OVERDUE for the Group EM page")


@pytest.mark.parametrize("plan_status", ["draft", "executing"])
def test_unfired_directive_skips_a_plan_that_is_not_reviewed(tmp_path, plan_status):
    root = _repo(tmp_path)
    _month_handoff(root, "a.md")
    _reviewed_plan(root, plan_status)
    assert _BATON not in _by_id(_collect(root, "session").directives)


def test_unfired_directive_is_oldest_first_and_uncapped(tmp_path):
    root = _repo(tmp_path)
    _reviewed_plan(root)
    for i in range(40):
        _month_handoff(root, f"b{i:02d}.md", created=f"2026-10-{(39 - i) % 28 + 1:02d}")
    lines = _by_id(_collect(root, "session").directives)[_BATON]["detail"].splitlines()
    assert len(lines) == 40 and not any("more" in l.split("—")[0] for l in lines)
    stamps = [l.split("unfired since ")[1].split(";")[0] for l in lines]
    assert stamps == sorted(stamps)


def test_unfired_directive_lists_the_reading_sessions_own_batons_first(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _reviewed_plan(root)
    _month_handoff(root, "oldest-other.md", created="2026-10-01", extra="authoring_session: other\n")
    _month_handoff(root, "newer-mine.md", created="2026-10-05", extra="authoring_session: me\n")
    _month_handoff(root, "newest-other.md", created="2026-10-09", extra="authoring_session: other\n")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
    lines = _by_id(_collect(root, "session").directives)[_BATON]["detail"].splitlines()
    assert [l.split("[")[1].split("]")[0] for l in lines] == [
        "baton newer-mine.md", "baton oldest-other.md", "baton newest-other.md"
    ]
    assert lines[0].startswith("- (yours) ") and not lines[1].startswith("- (yours)")


def test_unfired_directive_is_absent_when_nothing_is_unfired(tmp_path):
    root = _repo(tmp_path)
    _month_handoff(root, "a.md")
    assert _BATON not in _by_id(_collect(root, "session").directives)


def test_orphan_census_reads_no_plan_frontmatter_beyond_the_index(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    for i in range(5):
        _plan(root, f"2026-10-{i + 1:02d}-a.md", extra="execution_authorized_by: PM\n")
    index = _work.baton_index.load(root)
    read: list = []
    real = _work._read_frontmatter
    monkeypatch.setattr(_work, "_read_frontmatter", lambda path, *a, **k: read.append(path) or real(path, *a, **k))

    out = _work._plan_directives(root, [], date(2026, 11, 30), index)

    assert read == []
    assert out[0]["detail"].count("P1 authorized_orphan") == 5


def _ledger(root: Path, entries: dict) -> None:
    path = root / ".coordinator-local" / "unlanded-ask" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"notified": entries, "settled": {}}), encoding="utf-8")


def _ask(n: int) -> tuple[str, dict]:
    return f"stem{n}|k", {"run": f"run-{n}", "cause": "halted", "ended": 1000 + n, "call": f"resume --run run-{n}"}


def test_unlanded_asks_point_names_each_run_and_resume_call_at_session(tmp_path):
    root = _repo(tmp_path)
    _ledger(root, dict([_ask(1), _ask(2)]))
    point = _by_id(_collect(root, "session").judgment_points)["j-unlanded-asks"]
    for n in (1, 2):
        assert f"run-{n}" in point["evidence"] and f"resume --run run-{n}" in point["evidence"]
    assert point["evidence"].index("run-2") < point["evidence"].index("run-1")


def test_unlanded_asks_point_is_absent_on_an_empty_or_missing_ledger(tmp_path):
    root = _repo(tmp_path)
    assert "j-unlanded-asks" not in _by_id(_collect(root, "session").judgment_points)
    _ledger(root, {})
    assert "j-unlanded-asks" not in _by_id(_collect(root, "session").judgment_points)


def test_unlanded_asks_point_caps_at_ten_and_counts_the_total(tmp_path):
    root = _repo(tmp_path)
    _ledger(root, dict(_ask(n) for n in range(1, 14)))
    point = _by_id(_collect(root, "week").judgment_points)["j-unlanded-asks"]
    assert point["question"].startswith("13 PM ask")
    assert "run-13" in point["evidence"] and "run-4 " in point["evidence"] + " "
    assert "run-3 " not in point["evidence"] + " " and "+3 more" in point["evidence"]
