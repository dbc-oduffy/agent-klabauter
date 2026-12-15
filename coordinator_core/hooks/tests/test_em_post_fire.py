"""Pins the shared post-fire predicate: fired(), is_product_path(), and the floor-guard deny."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import machine_profile as mp
from coordinator_core.hooks import _em_post_fire as pf
from coordinator_core.hooks import flag_em_poll_in_flight

ROOT = str(Path(__file__).resolve().parents[3])


def _runs(monkeypatch, value) -> None:
    def fake(sid):
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(flag_em_poll_in_flight, "session_workflow_run_ids", fake)


@pytest.fixture(autouse=True)
def _fresh_verdicts():
    pf._VERDICTS.clear()
    yield
    pf._VERDICTS.clear()


def _record_dirs(root: Path, *run_ids: str) -> None:
    """Give each id an engine run record dir: `live_run_ids` lists only ids that name a run."""
    for run_id in run_ids:
        (root / "state" / "warp" / run_id).mkdir(parents=True, exist_ok=True)


def _clock(monkeypatch, start: float = 1000.0) -> list[float]:
    t = [start]
    monkeypatch.setattr(pf, "_now", lambda: t[0])
    return t


def test_markers_are_read_once_per_window_and_a_refire_is_live_after_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops import warp_run_deliverable as wrd

    t = _clock(monkeypatch)
    reads = []
    halted = {"run-h": True}
    _record_dirs(tmp_path, "run-h", "run-l")
    monkeypatch.setattr(wrd, "_landed", lambda root, rid: False)
    monkeypatch.setattr(wrd, "_halted", lambda root, rid: reads.append(rid) or halted.get(rid, False))
    _runs(monkeypatch, ["run-h", "run-l"])
    for _ in range(5):
        assert pf.live_run_ids("s1", str(tmp_path)) == ["run-l"]
    assert sorted(reads) == ["run-h", "run-l"]
    halted["run-h"] = False
    t[0] += pf.VERDICT_WINDOW_S + 0.1
    assert pf.live_run_ids("s1", str(tmp_path)) == ["run-h", "run-l"]
    assert reads.count("run-h") == 2


def test_scan_past_the_time_budget_stops_and_fails_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops import warp_run_deliverable as wrd

    t = _clock(monkeypatch)
    reads = []

    def slow_halted(root, rid) -> bool:
        reads.append(rid)
        t[0] += pf.SCAN_BUDGET_S + 0.1
        return False

    monkeypatch.setattr(wrd, "_landed", lambda root, rid: False)
    monkeypatch.setattr(wrd, "_halted", slow_halted)
    _record_dirs(tmp_path, "run-1", "run-2", "run-3")
    _runs(monkeypatch, ["run-1", "run-2", "run-3"])
    assert pf.live_run_ids("s1", str(tmp_path)) == []
    assert reads == ["run-1"]


def test_guard_name_is_not_a_floor_guard() -> None:
    assert pf.GUARD_NAME == "block-em-post-fire-product-write"
    assert pf.GUARD_NAME in mp.FLOOR_GUARDS


def test_fired_true_with_a_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _record_dirs(tmp_path, "run-1")
    _runs(monkeypatch, ["run-1"])
    assert pf.fired("s1", str(tmp_path)) is True


def test_fired_false_without_a_run_or_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _runs(monkeypatch, [])
    assert pf.fired("s1", str(tmp_path)) is False
    _runs(monkeypatch, ["run-1"])
    assert pf.fired("", str(tmp_path)) is False


def test_fired_fails_open_on_exception(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _runs(monkeypatch, OSError("boom"))
    assert pf.fired("s1", str(tmp_path)) is False


def test_fired_without_root_counts_no_launched_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch, ["run-1"])
    assert pf.fired("s1") is False
    assert pf.fired("s1", "") is False


@pytest.mark.parametrize("marker", ["_halted", "_landed"])
def test_fired_excludes_a_halted_or_landed_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker) -> None:
    from coordinator_core.ops import warp_run_deliverable as wrd

    _runs(monkeypatch, ["run-1"])
    monkeypatch.setattr(wrd, "_halted", lambda root, rid: marker == "_halted")
    monkeypatch.setattr(wrd, "_landed", lambda root, rid: marker == "_landed")
    assert pf.fired("s1", str(tmp_path)) is False


def test_post_fire_deny_gates_the_engine_route_on_a_live_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.hooks import nudge_em_code_dispatch as mod
    from coordinator_core.ops import warp_run_deliverable as wrd

    monkeypatch.setattr(wrd, "_halted", lambda root, rid: False)
    monkeypatch.setattr(wrd, "_landed", lambda root, rid: False)
    monkeypatch.setattr(pf, "is_product_path", lambda p, root, sid: True)
    monkeypatch.setattr(mp, "guard_level", lambda name: "warn")
    root = str(tmp_path)
    path = (str(tmp_path / "x.py"),)

    _runs(monkeypatch, [])
    assert mod._post_fire_deny("s1", path, root) is None
    _runs(monkeypatch, ["run-1"])
    assert mod._post_fire_deny("s1", path, "") is None
    env = mod._post_fire_deny("s1", path, root)
    assert pf._POST_FIRE_DENY in _text(env)
    monkeypatch.setattr(wrd, "_halted", lambda r, rid: True)
    pf._VERDICTS.clear()
    assert mod._post_fire_deny("s1", path, root) is None


@pytest.fixture
def owned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pf, "_owned_by_live_run", lambda path, base, sid: True)


def test_product_path_inside_root(owned) -> None:
    assert pf.is_product_path(ROOT + "/coordinator_core/ops/x.py", ROOT, "s1") is True


def test_path_no_live_run_owns_is_not_product() -> None:
    assert pf.is_product_path(ROOT + "/coordinator_core/ops/x.py", ROOT, "s1") is False


def test_bare_root_is_product() -> None:
    assert pf.is_product_path(ROOT, ROOT, "s1") is True


@pytest.mark.parametrize(
    "rel",
    ["state/handoffs/x.md", ".coordinator-local/a/b.md"],
)
def test_non_product_paths_inside_root(owned, rel) -> None:
    assert pf.is_product_path(ROOT + "/" + rel, ROOT, "s1") is False


def test_memo_outbox_draft_is_not_product(owned) -> None:
    assert pf.is_product_path(ROOT + "/.coordinator-local/memo-outbox/d.md", ROOT, "s1") is False


@pytest.mark.parametrize(
    "cmd",
    [
        "git push origin main",
        "git -C /r push && python3 coordinator/bin/percolate-round.py --x 2>&1",
        "percolate-round --dest y",
    ],
)
def test_publish_only_commands(cmd) -> None:
    assert pf.is_publish_only(cmd) is True


@pytest.mark.parametrize(
    "cmd",
    ["git push && echo x > coordinator_core/a.py", "git push | tee f", "cat > a.py <<'EOF'\nx\nEOF", "git commit -m x", ""],
)
def test_non_publish_commands_are_not_publish_only(cmd) -> None:
    assert pf.is_publish_only(cmd) is False


def test_terminal_prior_fires_need_a_prior_fire_and_no_live_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import flag_em_poll_in_flight as fl

    monkeypatch.setattr(fl, "session_workflow_run_ids", lambda sid: ["run-1"])
    monkeypatch.setattr(pf, "live_run_ids", lambda sid, root: [])
    assert pf.has_terminal_prior_fires(ROOT, "s1") is True
    monkeypatch.setattr(pf, "live_run_ids", lambda sid, root: ["run-1"])
    assert pf.has_terminal_prior_fires(ROOT, "s1") is False
    monkeypatch.setattr(pf, "live_run_ids", lambda sid, root: [])
    monkeypatch.setattr(fl, "session_workflow_run_ids", lambda sid: [])
    assert pf.has_terminal_prior_fires(ROOT, "s1") is False
    assert pf.has_terminal_prior_fires("", "s1") is False


def test_scratch_path_a_live_run_owns_is_product(owned) -> None:
    assert pf.is_product_path(ROOT + "/scratch/x.py", ROOT, "s1") is True


def test_path_outside_root_is_not_product(tmp_path: Path) -> None:
    assert pf.is_product_path(str(tmp_path / "x.py"), ROOT, "s1") is False
    assert pf.is_product_path(ROOT + "-sibling/x.py", ROOT, "s1") is False


def test_empty_inputs_are_not_product() -> None:
    assert pf.is_product_path("", ROOT, "s1") is False
    assert pf.is_product_path(ROOT + "/a.py", "", "s1") is False


@pytest.mark.parametrize("level", ["warn", "off", "strict"])
def test_deny_envelope_never_denies_at_any_level(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, level) -> None:
    reg = tmp_path / "registry.toml"
    reg.write_text('"coordinator.guard_level" = "%s"\n' % level)
    monkeypatch.setattr(mp, "guard_level", lambda name: level)
    result = pf.deny_envelope()
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert result["guardLevel"] == "floor"


def _text(env):
    return env["hookSpecificOutput"]["permissionDecisionReason"]


def _prefire_setup(monkeypatch: pytest.MonkeyPatch, identity) -> None:
    from coordinator_core.group_em import nomination
    from coordinator_core.session import engine_route_state as ers

    monkeypatch.setattr(ers, "session_route_phase", lambda root, sid: ers.PHASE_UNFIRED)
    monkeypatch.setattr(ers, "is_non_em_worker_payload", lambda payload: False)
    monkeypatch.setattr(pf, "hand_work_admitted", lambda root, sid, cwd=None: False)

    def fake_identify(root, *a, **k):
        if isinstance(identity, Exception):
            raise identity
        return identity

    monkeypatch.setattr(nomination, "identify", fake_identify)


def _holder(state: str, sid: str = "holder-sid") -> dict:
    return {"state": state, "holder": {"session_id": sid, "name": "gem"}}


def test_prefire_exempts_the_live_verified_group_em_holder(monkeypatch: pytest.MonkeyPatch) -> None:
    _prefire_setup(monkeypatch, _holder("live"))
    assert pf.prefire_active({"session_id": "holder-sid"}, root=ROOT) is False


def test_prefire_still_denies_a_non_holder_unfired_session(monkeypatch: pytest.MonkeyPatch) -> None:
    _prefire_setup(monkeypatch, _holder("live"))
    assert pf.prefire_active({"session_id": "other-sid"}, root=ROOT) is True


@pytest.mark.parametrize("state", ["ended", "pending", "unverified", "vacant"])
def test_prefire_still_denies_a_holder_that_is_not_live_and_verified(monkeypatch: pytest.MonkeyPatch, state) -> None:
    _prefire_setup(monkeypatch, _holder(state))
    assert pf.prefire_active({"session_id": "holder-sid"}, root=ROOT) is True


def test_prefire_nomination_read_failure_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    _prefire_setup(monkeypatch, RuntimeError("boom"))
    assert pf.prefire_active({"session_id": "holder-sid"}, root=ROOT) is False


def _holder_edit(session_id: str = "holder-sid") -> dict:
    return {
        "tool_name": "Edit",
        "session_id": session_id,
        "cwd": ROOT,
        "tool_input": {
            "file_path": str(Path(ROOT) / "coordinator_core" / "hooks" / "_em_post_fire.py"),
        },
    }


def test_holder_product_write_gets_a_reminder_while_agent_route_is_exempt(monkeypatch: pytest.MonkeyPatch) -> None:
    _prefire_setup(monkeypatch, _holder("live"))
    assert pf.prefire_active({"session_id": "holder-sid"}, root=ROOT) is False
    assert pf.prefire_active({"session_id": "holder-sid"}, root=ROOT, holder_exempt=False) is True
    for session_id in ("holder-sid", "other-sid"):
        result = pf.prefire_write_deny(_holder_edit(session_id))
        assert result is not None
        output = result["hookSpecificOutput"]
        assert output["permissionDecision"] == "allow"
        assert "No engine-ask fired yet" in output["additionalContext"]


def test_holder_hand_work_admission_still_allows_the_product_write(monkeypatch: pytest.MonkeyPatch) -> None:
    _prefire_setup(monkeypatch, _holder("live"))
    monkeypatch.setattr(pf, "hand_work_admitted", lambda root, sid, cwd=None: True)
    assert pf.prefire_write_deny(_holder_edit()) is None


@pytest.mark.parametrize("rel", ["AGENTS.md", "CLAUDE.md", "docs/goalnet/PM-REGISTER.md", "README.MD", "a/b.Md"])
def test_prefire_admits_markdown_silently_and_reminds_on_a_py_edit(monkeypatch: pytest.MonkeyPatch, rel) -> None:
    _prefire_setup(monkeypatch, _holder("live"))
    md = _holder_edit("other-sid")
    md["tool_input"]["file_path"] = str(Path(ROOT) / rel)
    assert pf.prefire_write_deny(md) is None
    result = pf.prefire_write_deny(_holder_edit("other-sid"))
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "additionalContext" in result["hookSpecificOutput"]


@pytest.mark.parametrize("rel", ["a.yaml", "a.YML", "cfg/a.json", "a.toml", "notes/a.txt"])
def test_doctype_suffixes_are_never_a_product_path_pre_or_post_fire(owned, rel) -> None:
    assert pf.prefire_product_path(ROOT + "/" + rel, ROOT) is False
    assert pf.is_product_path(ROOT + "/" + rel, ROOT, "s1") is False
    assert pf.prefire_product_path(ROOT + "/x.py", ROOT) is True


@pytest.mark.parametrize("rel", ["AGENTS.md", "docs/x.md", "README.MD"])
def test_markdown_is_never_a_product_path_pre_or_post_fire(owned, rel) -> None:
    assert pf.prefire_product_path(ROOT + "/" + rel, ROOT) is False
    assert pf.is_product_path(ROOT + "/" + rel, ROOT, "s1") is False
    assert pf.prefire_product_path(ROOT + "/x.py", ROOT) is True
    assert pf.is_product_path(ROOT + "/x.py", ROOT, "s1") is True


def _advisory(env):
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert env["guardLevel"] == "floor"
    return _text(env)


@pytest.mark.parametrize("rel", ["CLAUDE.md", "sub/CLAUDE.md", ".claude/CLAUDE.md"])
def test_claude_md_class_path_gets_the_grant_route_variant(rel) -> None:
    from coordinator_core.session.claude_md_grant import GRANT_CLI_COMMAND

    text = _advisory(pf.deny_envelope(paths=(ROOT + "/" + rel,)))
    for needle in (GRANT_CLI_COMMAND, "from the repo that holds the CLAUDE.md", "workflow.revise"):
        assert needle in text


@pytest.mark.parametrize("rel", ["AGENTS.md", "sub/AGENTS.md", ".claude/AGENTS.md"])
def test_agents_md_class_path_gets_the_grant_route_variant_naming_agents_md(rel) -> None:
    from coordinator_core.session.claude_md_grant import GRANT_CLI_COMMAND

    text = _advisory(pf.deny_envelope(paths=(ROOT + "/" + rel,)))
    for needle in (GRANT_CLI_COMMAND, "from the repo that holds the AGENTS.md", "AGENTS.md edit in a fired run"):
        assert needle in text


def test_name_merely_ending_in_agents_md_keeps_the_generic_advisory() -> None:
    text = _advisory(pf.deny_envelope(paths=(ROOT + "/myagents.md",)))
    assert "edit in a fired run: with the PM's approval" not in text


@pytest.mark.parametrize("rel", ["src/x.py", "CLAUDE.md"])
def test_every_advisory_variant_names_the_commit_route(rel) -> None:
    from coordinator_core.bash_guards._commit_route import COMMIT_ROUTE

    assert COMMIT_ROUTE in _advisory(pf.deny_envelope(paths=(ROOT + "/" + rel,)))
    assert COMMIT_ROUTE in _advisory(pf.deny_envelope())


def test_other_path_keeps_the_generic_advisory() -> None:
    env = pf.deny_envelope(paths=(ROOT + "/src/x.py",))
    assert _text(env) == _text(pf.deny_envelope())
    assert "grant" not in _text(env)


def test_classify_failure_falls_back_to_generic_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import claude_md_budget

    def boom(path):
        raise RuntimeError("classify crash")

    monkeypatch.setattr(claude_md_budget, "is_claude_md_class", boom)
    env = pf.deny_envelope(paths=(ROOT + "/CLAUDE.md",))
    assert _text(env) == _text(pf.deny_envelope())


_PLAN = """\
```yaml plan-tasks
- id: S1
  title: peer row
  writes:
    - src/peer.py
- id: S2
  title: em row
  performer: em
  writes:
    - docs/verdict.dat
  depends_on:
    - chunk: S1
  disposition: open
- id: S3
  performer: em
  disposition: coded
  writes:
    - docs/closed.dat
```
"""


@pytest.fixture
def em_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.hooks import _em_write_budget as wb

    monkeypatch.setattr(wb, "_is_bootstrap_or_out_of_repo", lambda p: False)
    run = tmp_path / "state" / "warp" / "r1"
    run.mkdir(parents=True)
    (run / "run.json").write_text('{"sizing_rel": "state/sizings/s.yaml"}')
    (run / "manifest.json").write_text(
        '{"rows": [{"id": "S1", "writes": ["src/peer.py", "docs/closed.dat", "docs/other.dat", "docs/verdict.dat"]}],'
        ' "doc_writes": []}')
    (tmp_path / "state" / "sizings").mkdir()
    (tmp_path / "state" / "sizings" / "s.yaml").write_text('plan: "docs/plans/p.md"\n')
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "docs" / "plans" / "p.md").write_text(_PLAN)
    _runs(monkeypatch, ["r1"])
    return tmp_path


def test_open_em_row_surface_is_not_product(em_repo) -> None:
    assert pf.is_product_path(str(em_repo / "docs" / "verdict.dat"), str(em_repo), "s1") is False


@pytest.mark.parametrize("rel", ["src/peer.py", "docs/closed.dat", "docs/other.dat"])
def test_other_product_paths_stay_product(em_repo, rel) -> None:
    assert pf.is_product_path(str(em_repo / rel), str(em_repo), "s1") is True


def test_surface_of_an_unfired_run_is_not_product(em_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch, [])
    assert pf.is_product_path(str(em_repo / "docs" / "verdict.dat"), str(em_repo), "s1") is False


def test_discharged_row_surface_is_product_again(em_repo) -> None:
    (em_repo / "docs" / "plans" / "p.evidence.yaml").write_text("em_discharged:\n  S2: {text: done}\n")
    assert pf.is_product_path(str(em_repo / "docs" / "verdict.dat"), str(em_repo), "s1") is True


def test_unreadable_plan_fails_toward_product(em_repo) -> None:
    (em_repo / "docs" / "plans" / "p.md").unlink()
    assert pf.is_product_path(str(em_repo / "docs" / "verdict.dat"), str(em_repo), "s1") is True


def _wf_session(em_repo, monkeypatch, script) -> None:
    import json

    tmp = em_repo / "tmpd"
    tmp.mkdir()
    from coordinator_core import launch_records

    open(launch_records.record_path(str(tmp), "s1", "t1"), "w", encoding="utf-8").write(
        json.dumps({"run_id": "wf_8fd4e9da-2d4", "scriptPath": script}))
    monkeypatch.setattr(flag_em_poll_in_flight, "_tmpdir", lambda: str(tmp))
    _runs(monkeypatch, ["wf_8fd4e9da-2d4"])


def test_wf_id_maps_to_engine_run_for_the_em_row_surface(em_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _wf_session(em_repo, monkeypatch, "/x/scratch/warp/r1.workflow.mjs")
    assert pf.is_product_path(str(em_repo / "docs" / "verdict.dat"), str(em_repo), "s1") is False
    assert pf.is_product_path(str(em_repo / "docs" / "other.dat"), str(em_repo), "s1") is True


def test_wf_id_with_no_launch_record_owns_nothing(em_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _wf_session(em_repo, monkeypatch, "/x/scratch/warp/nope.workflow.mjs")
    assert pf.is_product_path(str(em_repo / "docs" / "verdict.dat"), str(em_repo), "s1") is False


def test_row_surface_lookup_is_inside_the_bar(em_repo) -> None:
    import time

    t = time.perf_counter()
    pf.is_product_path(str(em_repo / "docs" / "verdict.dat"), str(em_repo), "s1")
    assert time.perf_counter() - t < 0.5


def _index(paths, version: int = 2, extension: bytes = b""):
    body = b"DIRC" + version.to_bytes(4, "big") + len(paths).to_bytes(4, "big")
    for p in paths:
        name = p.encode()
        entry = b"\x00" * 60 + len(name).to_bytes(2, "big") + name
        body += entry + b"\x00" * (8 - len(entry) % 8)
    return body + extension + b"\x00" * 20


def _repo(tmp_path, index=None) -> str:
    (tmp_path / ".git").mkdir()
    if index is not None:
        (tmp_path / ".git" / "index").write_bytes(index)
    return str(tmp_path)


def test_empty_untracked_true_when_index_lacks_the_path(tmp_path: Path) -> None:
    root = _repo(tmp_path, _index(["a.py", "dir/b.py"]))
    (tmp_path / "=").write_bytes(b"")
    assert pf.is_empty_untracked(str(tmp_path / "="), root) is True


def test_empty_untracked_false_when_tracked(tmp_path: Path) -> None:
    root = _repo(tmp_path, _index(["a.py", "="]))
    (tmp_path / "=").write_bytes(b"")
    assert pf.is_empty_untracked(str(tmp_path / "="), root) is False


def test_empty_untracked_false_when_nonempty_missing_or_symlink(tmp_path: Path) -> None:
    root = _repo(tmp_path, _index(["a.py"]))
    (tmp_path / "f").write_bytes(b"x")
    assert pf.is_empty_untracked(str(tmp_path / "f"), root) is False
    assert pf.is_empty_untracked(str(tmp_path / "nope"), root) is False
    (tmp_path / "empty").write_bytes(b"")
    try:
        (tmp_path / "ln").symlink_to(tmp_path / "empty")
    except OSError:
        pytest.skip("symlink unavailable")
    assert pf.is_empty_untracked(str(tmp_path / "ln"), root) is False


def test_empty_untracked_false_on_v4_link_extension_and_unreadable_index(tmp_path: Path) -> None:
    (tmp_path / "=").write_bytes(b"")
    target = str(tmp_path / "=")
    assert pf.is_empty_untracked(target, _repo(tmp_path)) is False
    (tmp_path / ".git" / "index").write_bytes(_index(["a.py"], version=4))
    assert pf.is_empty_untracked(target, str(tmp_path)) is False
    link = b"link" + (0).to_bytes(4, "big")
    (tmp_path / ".git" / "index").write_bytes(_index(["a.py"], extension=link))
    assert pf.is_empty_untracked(target, str(tmp_path)) is False
    (tmp_path / ".git" / "index").write_bytes(b"garbage")
    assert pf.is_empty_untracked(target, str(tmp_path)) is False


def test_empty_untracked_resolves_a_gitdir_file(tmp_path: Path) -> None:
    gitdir = tmp_path / "wt-gitdir"
    gitdir.mkdir()
    (gitdir / "index").write_bytes(_index(["a.py"]))
    root = tmp_path / "wt"
    root.mkdir()
    (root / ".git").write_text(f"gitdir: {gitdir}\n")
    (root / "=").write_bytes(b"")
    assert pf.is_empty_untracked(str(root / "="), str(root)) is True
_OWNED_SID = "sess-owned-scope"


@pytest.fixture
def owned_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Repo whose session holds one landed run (no halt marker); `halted_repo` adds a halted run."""
    import coordinator_core.machine_profile as machine_profile
    from coordinator_core.hooks import _em_write_budget as leaf
    from coordinator_core.hooks import nudge_em_code_dispatch as mod

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "scripts").mkdir()
    for target in (mod, leaf):
        monkeypatch.setattr(target, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(machine_profile, "guard_level", lambda name: "warn")
    _runs(monkeypatch, ["landed-run"])
    return repo


def _edit(repo, rel):
    return {
        "tool_name": "Edit",
        "session_id": _OWNED_SID,
        "cwd": str(repo),
        "tool_input": {"file_path": str(repo / rel), "old_string": "a = 1\n", "new_string": "a = f(1)\n"},
    }


def _post_fire_advised(result) -> bool:
    if not result:
        return False
    out = result["hookSpecificOutput"]
    return out.get("permissionDecision") != "deny" and "workflow.revise" in out.get("additionalContext", "")


@pytest.mark.parametrize("rel", ["scripts/retire_scratch_junctions.py", "scripts/test_retire_scratch_junctions.py"])
def test_landed_only_session_may_write_unowned_xs_paths(owned_repo, rel) -> None:
    from coordinator_core.hooks import nudge_em_code_dispatch as mod

    assert not _post_fire_advised(mod.op(_edit(owned_repo, rel)))


def test_halted_runs_withheld_path_owns_nothing(owned_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch, ["landed-run", "halted-run"])
    from coordinator_core.hooks import nudge_em_code_dispatch as mod
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    idx.add_run(owned_repo, "halted-run", ["scripts/withheld.py"])
    assert not _post_fire_advised(mod.op(_edit(owned_repo, "scripts/withheld.py")))


def test_live_run_ids_includes_a_native_codex_fire_without_harness_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.session import engine_route_state as ers

    seen = []
    _record_dirs(tmp_path, "7be471")
    monkeypatch.setattr(ers, "native_live_run_ids", lambda root, sid, prior=None: seen.append(prior) or ["7be471"])
    monkeypatch.setattr(wrd, "_landed", lambda root, rid: False)
    monkeypatch.setattr(wrd, "_halted", lambda root, rid: False)
    _runs(monkeypatch, [])
    assert pf.live_run_ids("codex-sid", str(tmp_path)) == ["7be471"]
    assert seen == [None]


def test_native_run_that_landed_is_not_live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.session import engine_route_state as ers

    monkeypatch.setattr(ers, "native_live_run_ids", lambda root, sid, prior=None: ["7be471"])
    monkeypatch.setattr(wrd, "_landed", lambda root, rid: True)
    _runs(monkeypatch, [])
    assert pf.live_run_ids("codex-sid", str(tmp_path)) == []


def test_native_and_harness_ids_are_not_duplicated_in_live_run_ids(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.session import engine_route_state as ers

    _record_dirs(tmp_path, "run-l")
    monkeypatch.setattr(ers, "native_live_run_ids", lambda root, sid, prior=None: ["run-l"])
    monkeypatch.setattr(wrd, "_landed", lambda root, rid: False)
    monkeypatch.setattr(wrd, "_halted", lambda root, rid: False)
    _runs(monkeypatch, ["run-l"])
    assert pf.live_run_ids("s1", str(tmp_path)) == ["run-l"]


def test_native_fire_retains_the_open_em_row_exemption(em_repo, monkeypatch):
    from coordinator_core.session import engine_route_state

    _runs(monkeypatch, [])
    monkeypatch.setattr(engine_route_state, "native_session_route_phase",
                        lambda root, sid: engine_route_state.RoutePhase("in_flight", "r1"))
    assert pf.is_product_path(str(em_repo / "src" / "peer.py"), str(em_repo), "s1") is True
    assert pf.is_product_path(str(em_repo / "docs" / "verdict.md"), str(em_repo), "s1") is False


@pytest.mark.parametrize("status,live", [("superseded", False), ("resumed", True)])
def test_a_superseded_run_owns_nothing_but_a_resumed_one_does(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status, live) -> None:
    import json

    run = "warp-2026-12-10-x-20261210T150900-2454ad"
    rec = tmp_path / "state" / "warp" / run
    rec.mkdir(parents=True)
    (rec / "halted.json").write_text(json.dumps({"status": status, "halted": "criterion_not_met"}), encoding="utf-8")
    _runs(monkeypatch, [run])
    assert pf.live_run_ids("s1", str(tmp_path)) == ([run] if live else [])


def test_a_spooled_launch_resolves_to_its_minted_run_and_drops_once_withdrawn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ask_spool import record
    from coordinator_core.ops import warp_run_deliverable as wrd

    _clock(monkeypatch)
    _record_dirs(tmp_path, "run-minted")
    monkeypatch.setattr(wrd, "_landed", lambda root, rid: False)
    monkeypatch.setattr(wrd, "_halted", lambda root, rid: False)
    monkeypatch.setattr(wrd, "_superseded", lambda root, rid: False)
    _runs(monkeypatch, ["spooled-aaaa", "spooled-bbbb", "spooled-cccc"])
    minted = Path(record.entry_path(str(tmp_path), "aaaa", record.MINTED_SUFFIX))
    minted.parent.mkdir(parents=True, exist_ok=True)
    minted.write_bytes(json.dumps({"spool_id": "aaaa", "run_id": "run-minted"}).encode() + b"\n")
    Path(record.entry_path(str(tmp_path), "bbbb", record.PENDING_SUFFIX)).write_bytes(b"{}\n")
    # cccc: withdrawn, so no pending, claimed or minted entry remains.
    assert pf.live_run_ids("s1", str(tmp_path)) == ["run-minted", "spooled-bbbb"]


def _marked(root: Path, run_id: str, status: str) -> None:
    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "halted.json").write_text(json.dumps({"status": status, "halted": "criterion_not_met"}), encoding="utf-8")


@pytest.mark.parametrize("status,live", [("closed", False), ("halted", False), ("superseded", False), ("resumed", True)])
def test_a_closed_marker_run_is_not_live_and_a_resumed_one_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status, live
) -> None:
    pf._LANDED.clear()
    run = "warp-2026-12-15-x-20261215T000000-0e3eee"
    _marked(tmp_path, run, status)
    _runs(monkeypatch, [run])
    assert pf.live_run_ids("s1", str(tmp_path)) == ([run] if live else [])


def test_a_closed_run_is_cached_terminal_and_not_re_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops import warp_run_deliverable as wrd

    pf._LANDED.clear()
    t = _clock(monkeypatch)
    run = "warp-2026-12-15-x-20261215T000000-376eff"
    _marked(tmp_path, run, "closed")
    reads = []
    real = wrd._closed
    monkeypatch.setattr(wrd, "_closed", lambda root, rid: reads.append(rid) or real(root, rid))
    _runs(monkeypatch, [run])
    for _ in range(3):
        assert pf.live_run_ids("s1", str(tmp_path)) == []
        t[0] += pf.VERDICT_WINDOW_S + 0.1
    assert reads == [run]


def test_only_ids_naming_an_engine_run_are_live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pf._LANDED.clear()
    _record_dirs(tmp_path, "run-live")
    _runs(monkeypatch, ["defer-a5e192604cdd", "no-such-run", "run-live"])
    assert pf.live_run_ids("s1", str(tmp_path)) == ["run-live"]


def test_a_carry_id_is_withheld_from_live_run_ids_but_kept_for_the_pre_emit_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pf._LANDED.clear()
    carry = "defer-a5e192604cdd"
    _runs(monkeypatch, [carry])
    assert pf.live_run_ids("s1", str(tmp_path)) == []
    assert pf._live_launches("s1", str(tmp_path)) == ([], [carry])
    monkeypatch.setattr(pf, "_carry_launched_at", lambda sid, carries: 0.0)
    monkeypatch.setattr(pf, "_carry_settled", lambda root, sid, launched_at=0.0: False)
    assert pf._carry_awaiting_emit([], [carry], str(tmp_path), "s1") is True
    assert pf._carry_awaiting_emit(["run-1"], [carry], str(tmp_path), "s1") is False
    _marked(tmp_path, carry, "closed")
    pf._VERDICTS.clear()
    assert pf._live_launches("s1", str(tmp_path)) == ([], [])


def test_has_terminal_prior_fires_when_every_run_is_closed_or_a_carry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.session import em_turn_count as etc

    pf._LANDED.clear()
    run = "warp-2026-12-15-x-20261215T000000-0e3eee"
    _marked(tmp_path, run, "closed")
    _runs(monkeypatch, [run, "defer-a5e192604cdd"])
    monkeypatch.setattr(etc, "read_state", lambda *a, **k: {})
    assert pf.has_terminal_prior_fires(str(tmp_path), "s1") is True
