"""End to end: a reviewed ready ask never goes silent.

Drives the public entries at default arguments on fixture repos: `orient_brief.brief("session")`,
`stranded_wait.on_idle_tick` (the warm idle tick), `dispatch.reap_abandoned_runs` and `drain.held_tick`, with the
Group EM reached through `halt_split_tree._ALERT_SENDER`.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core import baton_index, orient_brief
from coordinator_core.testing import git_setup
from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import (
    abandoned_runs,
    halt_pauses,
    halt_split_tree,
    run_token,
    stranded_wait,
    unlanded_ask,
)
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.complete

PLAN = "docs/plans/2026-11/thing.md"
SIZING = "state/sizings/2026-11/2026-11-30-thing-aaaaaa.yaml"
DAY = 86400.0
GROUP_EM = "group-em-1"
BATON = "d-unfired-reviewed-batons"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(epoch: float, tail: str = "aaaaaa") -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + tail


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _plan(root: Path, status: str = "reviewed") -> None:
    _write(root, PLAN, f"---\ntitle: p\nstatus: {status}\ndeliverable_id: dlv-1\ncreated: 2026-11-01\n---\nbody\n")


def _sizing(root: Path, rel: str = SIZING, status: str = "routed") -> None:
    _write(root, rel, f'schema: sizing-object\nstatus: {status}\nplan: "{PLAN}"\n')


def _baton(root: Path, name: str, created: str, *, folder: str = "2026-11", title: str | None = None) -> str:
    rel = f"state/handoffs/{folder}/{name}" if folder else f"state/handoffs/{name}"
    _write(
        root,
        rel,
        f"---\ntitle: {title or 'baton ' + name}\nstatus: open\ndeployment_state: ready_to_fire\ncreated: {created}\n"
        f"deliverable_id: dlv-1\nsizing_object: {SIZING}\n---\nbody\n",
    )
    return rel


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list:
    """Settings home under tmp, every tick clock reset, a live Group EM whose messages land in the returned list."""
    from coordinator_core.group_em import nomination

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    unlanded_ask.reset()
    sent: list = []
    monkeypatch.setattr(halt_split_tree, "_ALERT_SENDER", lambda name, text: sent.append((name, text)))
    monkeypatch.setattr(
        nomination, "identify", lambda root: {"state": "live", "holder": {"session_id": "g", "name": GROUP_EM}}
    )
    return sent


@pytest.fixture
def repo(tmp_path: Path, box: list, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    write_checkout_head(root)
    monkeypatch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset({root.resolve()}))
    _plan(root)
    _sizing(root)
    return root


def _directive(env: dict, directive_id: str) -> dict | None:
    return {d["id"]: d for d in env["directives"]}.get(directive_id)


def _entries(root: Path) -> list:
    out = []
    for sid in spool.list_pending(str(root)):
        header, payload = spool.read_entry(spool.entry_path(str(root), sid))
        out.append((header, json.loads(payload)))
    return out


def _consume(root: Path) -> list:
    """The sizings of the pending entries, removed as the drain's mint would remove them."""
    sizings = [body["tool_input"]["args"]["sizing"] for _, body in _entries(root)]
    for sid in spool.list_pending(str(root)):
        os.unlink(spool.entry_path(str(root), sid))
    return sizings


def _run(
    root: Path, run_id: str, *, now: float, quiet: float = 7200.0, stage: str = "minted", sizing: str = SIZING,
    marker: dict | None = None, session: str | None = "sess-1", phase: str | None = None, plan_started: bool = False,
    run_dir: bool = False, warp_run: str | None = None,
) -> Path:
    rd = root / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    body: dict = {"stage": stage, "last_activity_at": _iso(now - quiet), "started_at": _iso(now - quiet - 60)}
    if session:
        body["session_id"] = body["submitter_session_id"] = session
    if phase:
        body["phase"] = phase
    if plan_started:
        body["plan_started_at"] = _iso(now - quiet - 30)
    if warp_run:
        body["warp_run"] = warp_run
    (rd / "run-stage.json").write_text(json.dumps(body), encoding="utf-8")
    (rd / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")
    if marker is not None:
        (rd / "halted.json").write_text(json.dumps({"sizing_rel": sizing, **marker}), encoding="utf-8")
    if run_dir:
        _write(root, f"scratch/warp/{run_id}/brief.md", "x")
    return rd


def _notice_lines(root: Path) -> list:
    directory = root / ".coordinator-local" / "ask-spool" / "notices"
    return [line for p in sorted(directory.glob("*")) for line in p.read_text().splitlines()] if directory.is_dir() else []


def test_a_month_folder_reviewed_ready_baton_is_named_by_the_session_brief(repo: Path) -> None:
    month = _baton(repo, "a.md", "2026-11-02")
    flat = _baton(repo, "b.md", "2026-11-03", folder="")

    entry = _directive(orient_brief.brief("session", repo_root=repo), BATON)

    assert entry is not None
    lines = entry["detail"].splitlines()
    assert [month in lines[0], flat in lines[1]] == [True, True]
    assert "OVERDUE for the Group EM page" in lines[0]


def test_a_baton_whose_plan_is_not_reviewed_is_not_named(repo: Path) -> None:
    _baton(repo, "a.md", "2026-11-02")
    _plan(repo, "draft")

    assert _directive(orient_brief.brief("session", repo_root=repo), BATON) is None


def test_the_module_entry_prints_the_same_brief(repo: Path, capsys: pytest.CaptureFixture) -> None:
    rel = _baton(repo, "a.md", "2026-11-02")

    code = orient_brief.main(["brief", "--cadence", "session", "--target-root", str(repo)])

    assert code == orient_brief.EXIT_OK
    assert rel in capsys.readouterr().out


def test_twenty_overdue_batons_are_named_by_the_session_brief(repo: Path) -> None:
    for i in range(20):
        _baton(repo, f"b{i:02d}.md", f"2026-11-{20 - i:02d}")

    entry = _directive(orient_brief.brief("session", repo_root=repo), BATON)
    assert entry is not None
    lines = entry["detail"].splitlines()
    assert len(lines) == 20
    for line, i in zip(lines, range(19, -1, -1)):
        assert f"state/handoffs/2026-11/b{i:02d}.md" in line
        assert "OVERDUE for the Group EM page" in line


def test_a_baton_under_four_hours_is_not_paged(repo: Path, box: list) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    _baton(repo, "fresh.md", "2026-11-30")

    stranded_wait.on_idle_tick([repo], now)

    assert box == []


def _git(args: list, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


@pytest.fixture
def git_repo(tmp_path: Path, box: list) -> Path:
    root = tmp_path / "gitrepo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    exclude = root / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text(".coordinator-local/\n", encoding="utf-8")
    _plan(root, "executing")
    _sizing(root)
    _baton(root, "a.md", "2026-11-02")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    return root


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_reaped_abandoned_run_relists_its_baton_without_reactivating_the_old_run(
    git_repo: Path, box: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    run = f"warp-thing-{_stamp(now - run_token.TTL_SECONDS - 7200)}"
    rd = _run(git_repo, run, now=now, quiet=run_token.TTL_SECONDS + 3600, stage="minted")
    (rd / "ask.md").write_text("ask\n", encoding="utf-8")
    old = now - run_token.TTL_SECONDS - 3600
    for f in rd.iterdir():
        os.utime(f, (old, old))
    claim = hub_for_common(git_repo / ".git") / "handoff-claims" / "a.md"
    claim.mkdir(parents=True)
    (claim / "session_id").write_text(run)
    monkeypatch.setattr("coordinator_core.claim_state.cs_claim_holder_live", lambda _p: True)

    assert _directive(orient_brief.brief("session", repo_root=git_repo), BATON) is None

    out = abandoned_runs._handler({}, repo_root=git_repo / ".git")

    assert out["ok"] is True and out["reaped"] == [run]
    entry = _directive(orient_brief.brief("session", repo_root=git_repo), BATON)
    assert entry is not None and "state/handoffs/2026-11/a.md" in entry["detail"]

    stranded_wait.on_idle_tick([git_repo], time.time())
    kicked: list = []
    drain.held_tick([git_repo], kicked.append, time.time())
    assert kicked == []
    assert _entries(git_repo) == []


def test_idle_tick_queues_one_successor_after_four_failures(repo: Path) -> None:
    now = time.time()
    budget = _write(repo, f".coordinator-local/refire-budget/{Path(SIZING).stem}.json", '{"count": 4}')
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x", "reason": "boom"})
    stranded_wait.on_idle_tick([repo], now)
    unlanded_ask.reset()
    stranded_wait.on_idle_tick([repo], now + stranded_wait.REFIRE_COOLDOWN_S + 120)

    ((header, body),) = _entries(repo)
    assert header["queued"] and header["recovery_event"]["delivery_id"] == SIZING
    assert header["recovery_event"]["clearing_witness"] == {"kind": "run_ended", "ref": run}
    assert body["tool_input"]["args"]["resume_run_id"] == run
    assert json.loads(budget.read_text(encoding="utf-8")) == {"count": 4}
    assert all("budget" not in line for line in _notice_lines(repo))


def _gated_plan(root: Path, cleared: bool | None) -> None:
    import yaml

    gate = {"owner_repo": "coordinator-content-repo", "condition": "memo actioned"}
    if cleared is not None:
        gate["cleared"] = cleared
    body = yaml.safe_dump([{"id": "C1", "disposition": "open", "external_gate": [gate]}], sort_keys=False)
    _write(root, PLAN, f"# plan\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n")


def test_an_uncleared_plan_gate_reports_its_owner_and_clearing_it_spools_once(repo: Path) -> None:
    now = time.time()
    from coordinator_core.group_em import box_registry

    run = f"ask-{_stamp(now - 7200)}"
    _run(
        repo, run, now=now, stage="halted",
        marker={"status": "halted", "halted": "x", "writer_box": box_registry.ensure_identity()},
    )
    _gated_plan(repo, None)

    stranded_wait.on_idle_tick([repo], now)
    stranded_wait.on_idle_tick([repo], now + 120)

    assert _entries(repo) == []
    (waiting,) = halt_pauses.paused_runs(repo)["pauses"]
    assert waiting["run_id"] == run
    assert waiting["owner"] == "coordinator-content-repo" and waiting["cause"] == "coordinator-content-repo: memo actioned"

    _gated_plan(repo, True)
    os.utime(repo / PLAN, (now + 500, now + 500))
    stranded_wait.on_idle_tick([repo], now + 240 + stranded_wait.REFIRE_COOLDOWN_S)
    stranded_wait.on_idle_tick([repo], now + 480 + stranded_wait.REFIRE_COOLDOWN_S)

    ((_, body),) = _entries(repo)
    assert body["tool_input"]["args"]["resume_run_id"] == run
    assert not (repo / ".coordinator-local/refire-budget").exists()
    assert halt_pauses.paused_runs(repo)["pauses"] == []


def _fae983(repo: Path, now: float) -> dict:
    """The two fae983 warp children (minted, phase executing, plan_started_at, nine days quiet; with and without a run
    dir) and the parent that carries `warp_run` and halted `minted_without_dispatch`, each on its own sizing."""
    shapes = {}
    quiet = 9 * DAY
    for slug, tail, has_dir in (("fae983", "7883f3", True), ("fae983", "9effd5", False)):
        sizing = f"state/sizings/2026-11/child-{tail}.yaml"
        _sizing(repo, sizing)
        run = f"warp-{slug}-{_stamp(now - quiet, tail)}"
        _run(repo, run, now=now, quiet=quiet, stage="minted", phase="executing", plan_started=True, run_dir=has_dir, sizing=sizing)
        shapes[run] = sizing
    sizing = "state/sizings/2026-11/parent-fae983.yaml"
    _sizing(repo, sizing)
    parent = f"ask-{_stamp(now - quiet - 3600, 'fae983')}"
    child = next(iter(shapes))
    rd = _run(
        repo, parent, now=now, quiet=quiet, stage="halted", sizing=sizing, warp_run=child,
        marker={"status": "halted", "halted": "minted_without_dispatch", "reason": "Instead: re-fire the child's ask"},
    )
    os.utime(rd / "halted.json", (now - quiet, now - quiet))
    shapes[parent] = sizing
    return shapes


def test_the_fae983_shapes_reach_the_refire_path_by_the_idle_tick_alone(repo: Path, monkeypatch) -> None:
    from coordinator_core.session import liveness

    now = time.time()
    shapes = _fae983(repo, now)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *args, **kwargs: (False, "host-gone"))

    refired: list = []
    for i in range(6):
        stranded_wait.on_idle_tick([repo], now + 120 * i)
        refired += _consume(repo)

    assert sorted(refired) == sorted(shapes.values())


def test_a_live_token_leaves_a_fae983_child_alone(repo: Path, box: list) -> None:
    now = time.time()
    run = f"warp-fae983-{_stamp(now - 7200, '7883f3')}"
    _run(repo, run, now=now, stage="minted", phase="executing", plan_started=True, run_dir=True)
    run_token.mint(repo, run, "w.mjs", marker=True, session_id="sess-1", sizing_rel=SIZING)

    stranded_wait.on_idle_tick([repo], now)

    assert _entries(repo) == [] and box == []


def test_a_landed_baton_is_neither_listed_nor_refired(repo: Path, box: list) -> None:
    now = time.time()
    _baton(repo, "a.md", "2026-11-02")
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": "x"})
    _write(repo, f"state/run-evidence/{run}/outcome.json", json.dumps({"run_id": run, "state": "landed", "sizing_rel": SIZING}))

    stranded_wait.on_idle_tick([repo], now)

    assert _entries(repo) == []
    assert _directive(orient_brief.brief("session", repo_root=repo), BATON) is None
    assert baton_index.unfired(repo, baton_index.load(repo), datetime.now(timezone.utc) + timedelta(days=1)) == []
