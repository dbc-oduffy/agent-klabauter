"""
coordinator_core/roadmap/tests/test_blitz_land.py — landing a wave without an EM.

Subject: `coordinator_core.roadmap.blitz_land`, which executes a wave result's
verdicts so the loop between waves needs no operator.

The claim under test: a wave that ran unattended must also LAND unattended, and
the one step that must never be left to a human is the plan→baton link — because
an unlinked approval is a silent no-op that reads as success.

Zero spawns; every case builds its corpus in `tmp_path`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.roadmap import blitz_land as bl
from coordinator_core.roadmap import plan_gate as pg


@pytest.fixture(autouse=True)
def _fake_repo_has_no_history(monkeypatch):
    """These tests build a bare `.git` dir with invented SHAs; reachability is
    covered against a real repo in test_blitz_land_shipped_in_reachability.py."""
    monkeypatch.setattr(bl, "shipped_in_refusals", lambda root, shas: {})


def _fixture_report(root: Path, roadmap_id=None) -> dict:
    """A requirement-9 report read off the tmp corpus: a baton's plan is its `governing_plan`
    file; the wave is every candidate."""
    _, records = pg.scan_batons(root, include_archived=False)
    batons = []
    for r in records:
        gp = (r["_fm"] or {}).get("governing_plan")
        plan = None
        did = (r["_fm"] or {}).get("deliverable_id")
        if gp and gp not in ("null", "~") and (root / gp).is_file():
            plan = {"path": gp, "status": _status(root, gp), "link_basis": "governing_plan"}
        elif did:
            for cand in sorted((root / "docs" / "plans").glob("*.md")):
                rel = cand.relative_to(root).as_posix()
                if pg._scan_fields(cand, frozenset({"deliverable_id"})).get("deliverable_id") == did:
                    plan = {"path": rel, "status": _status(root, rel), "link_basis": "deliverable_id"}
                    break
        batons.append({
            "id": r["id"], "stub_id": r["stub_id"], "path": r["path"], "title": r["title"],
            "sized": bool(r["sizing_objects"]), "plan": plan, "sizing_objects": r["sizing_objects"],
            "execution_gate": {"open": False, "blocking": []},
        })
    wave = [b["id"] for b, r in zip(batons, records) if r["candidate"]]
    return {
        "batons": batons,
        "waves": [wave] if wave else [],
        "counts": {"candidates": len(wave), "planning_open": len(wave), "execution_open": 0, "unschedulable": 0},
    }


@pytest.fixture(autouse=True)
def _fixture_gate(monkeypatch):
    monkeypatch.setattr(
        bl.gate_v2, "compute_gate_report", lambda root, roadmap_id=None, **k: _fixture_report(root, roadmap_id)
    )


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    return tmp_path


def _baton(root: Path, stub_id: str, **fields) -> str:
    lines = [
        "kind: roadmap-baton", f"title: {stub_id}", f"stub_id: {stub_id}",
        "status: open", "deployment_state: ready_to_fire", "baton_role: work",
    ]
    for k, v in fields.items():
        lines.append(f"{k}: [{', '.join(v)}]" if isinstance(v, (list, tuple)) else f"{k}: {v}")
    p = root / "state" / "handoffs" / f"{stub_id}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n" + "\n".join(lines) + "\n---\n\nbody\n", encoding="utf-8")
    return f"state/handoffs/{stub_id}.md"


def _plan(root: Path, slug: str, status: str, **fields) -> str:
    fields = {"capabilities": "[]", **fields}
    lines = [f"title: {slug}", f"status: {status}"] + [f"{k}: {v}" for k, v in fields.items()]
    p = root / "docs" / "plans" / f"{slug}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n" + "\n".join(lines) + "\n---\n\nbody\n", encoding="utf-8")
    return f"docs/plans/{slug}.md"


def _status(root: Path, rel: str) -> str:
    return pg._scan_fields(root / rel, frozenset({"status"})).get("status")


# ---------------------------------------------------------------------------
# The link is repaired before the stamp, never after
# ---------------------------------------------------------------------------


def test_an_unlinked_plan_is_linked_and_then_stamped(tmp_path):
    """The defect this module exists for. An approval that resolves to nothing
    leaves the baton `needs_plan: true` forever, and the symptom is
    indistinguishable from untouched work."""
    root = _repo(tmp_path)
    baton = _baton(root, "b-1", deliverable_id="dlv-b-1")
    plan = _plan(root, "the-plan", "draft")  # no FK of any kind

    assert pg._read_baton_fields(root / baton).get("governing_plan") is None

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]})

    assert out["approved"][0]["link_repaired"] is True
    assert out["approved"][0]["stamped"] is True
    assert _status(root, plan) == "approved"
    assert pg._read_baton_fields(root / baton)["governing_plan"] == plan


def test_a_flat_planPath_whose_file_is_sharded_lands_and_links_the_sharded_path(tmp_path):
    root = _repo(tmp_path)
    baton = _baton(root, "b-1", deliverable_id="dlv-b-1")
    sharded = _plan(root, "2026-11/2026-11-20-hnd-x", "draft")
    flat = "docs/plans/2026-11-20-hnd-x.md"
    assert not (root / flat).exists()

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": flat}]})

    assert out["approved"][0]["stamped"] is True
    assert _status(root, sharded) == "approved"
    assert pg._read_baton_fields(root / baton)["governing_plan"] == sharded


def test_a_flat_sizingObject_whose_file_is_sharded_joins_the_sharded_path(tmp_path):
    root = _repo(tmp_path)
    baton = _baton(root, "b-1")
    sized = root / "state" / "sizings" / "2026-11" / "2026-11-20-x.yaml"
    sized.parent.mkdir(parents=True)
    sized.write_text("deliverable_id: dlv-x\n", encoding="utf-8")

    out = bl.join_xs_sizing_to_baton(
        root, baton, {"sizingObject": "state/sizings/2026-11-20-x.yaml"}
    )

    assert out["sizing"] == "state/sizings/2026-11/2026-11-20-x.yaml"


def test_a_flat_planPath_whose_file_is_flat_still_lands(tmp_path):
    root = _repo(tmp_path)
    baton = _baton(root, "b-1", deliverable_id="dlv-b-1")
    flat = _plan(root, "2026-11-20-hnd-y", "draft")

    bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": flat}]})

    assert _status(root, flat) == "approved"
    assert pg._read_baton_fields(root / baton)["governing_plan"] == flat


def test_an_already_linked_plan_is_not_repaired(tmp_path):
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft", deliverable_id="dlv-b-1")
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]})

    assert out["approved"][0]["link_repaired"] is False
    assert _status(root, plan) == "approved"


def test_a_ready_plan_carrying_supersedes_stamps_the_named_plan_superseded(tmp_path):
    root = _repo(tmp_path)
    old_plan = _plan(root, "old-plan", "approved")
    new_plan = _plan(root, "new-plan", "draft", supersedes=old_plan)
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": new_plan}]})

    assert out["approved"][0]["stamped"] is True
    assert _status(root, new_plan) == "approved"
    assert _status(root, old_plan) == "superseded"
    assert out["approved"][0]["superseded"] == [
        {"path": old_plan, "superseded": True, "note": None}
    ]


def test_supersedes_naming_a_missing_plan_is_reported_not_raised(tmp_path):
    root = _repo(tmp_path)
    new_plan = _plan(root, "new-plan", "draft", supersedes="docs/plans/nope.md")
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": new_plan}]})

    assert out["approved"][0]["stamped"] is True
    row = out["approved"][0]["superseded"][0]
    assert row["path"] == "docs/plans/nope.md"
    assert row["superseded"] is False
    assert "does not exist" in row["note"]


def test_supersedes_naming_itself_is_not_self_superseded(tmp_path):
    root = _repo(tmp_path)
    baton = _baton(root, "b-1", deliverable_id="dlv-b-1")
    plan = root / "docs" / "plans" / "self-plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    rel = "docs/plans/self-plan.md"
    plan.write_text(
        f"---\ntitle: self-plan\nstatus: draft\ncapabilities: []\nsupersedes: {rel}\n---\n\nbody\n",
        encoding="utf-8",
    )

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": rel}]})

    assert out["approved"][0]["stamped"] is True
    assert out["approved"][0]["superseded"] == []
    assert _status(root, rel) == "approved"


def test_a_re_land_does_not_re_stamp_an_already_superseded_plan(tmp_path):
    root = _repo(tmp_path)
    old_plan = _plan(root, "old-plan", "superseded")
    new_plan = _plan(root, "new-plan", "approved", supersedes=old_plan)
    _baton(root, "b-1", deliverable_id="dlv-b-1", governing_plan=new_plan)

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": new_plan}]})

    row = out["approved"][0]["superseded"][0]
    assert row["superseded"] is False
    assert "already status: superseded" in row["note"]


def test_a_baton_already_owning_a_different_plan_is_refused(tmp_path):
    """A landing ADOPTS an unlinked plan; it never re-owns a linked one. Silently
    repointing would let a wave steal a baton from a plan somebody else authored."""
    root = _repo(tmp_path)
    other = _plan(root, "other-plan", "draft")
    _baton(root, "b-1", governing_plan=other)
    mine = _plan(root, "my-plan", "draft")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": mine}]})

    assert not out["approved"]
    assert "governing_plan" in out["refused"][0]["reason"]
    assert _status(root, mine) == "draft", "refused landing must not have stamped"


def _planning_report(root: Path, slot: Path, baton_id: str, plan_rel: str) -> None:
    slot.mkdir(parents=True, exist_ok=True)
    (slot / f"{baton_id}.planning-report.md").write_text(
        f"---\nbaton: {baton_id}\npass: resolve\nplan: {plan_rel}\nstatus: drafted\n---\n\nreport\n",
        encoding="utf-8",
    )


def test_a_verdict_with_no_planPath_falls_back_to_the_wave_s_own_trail(tmp_path):
    """agent-klabauter fire 0-1, 2026-09-11: the readiness gate returned every verdict row
    without `planPath`, so four verdicts, 31 agents and 2.6M tokens refused at the
    landing while the plans sat authored and reviewed on disk. The pass that wrote
    each plan also wrote its planning report, which names it."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    _baton(root, "b-1")
    slot = root / "state" / "plan-blitz" / "run" / "wave-0-abc"
    _planning_report(root, slot, "b-1", plan)

    out = bl.land_wave(
        root,
        {
            "waveIndex": 0,
            "trailSlotDir": str(slot),
            "ready": [{"batonId": "b-1", "verdict": "ready", "route": "plan"}],
        },
    )

    assert not out["refused"]
    assert out["approved"][0]["stamped"] is True
    assert _status(root, plan) == "approved"


def test_a_verdict_with_no_planPath_and_no_trail_report_still_refuses(tmp_path):
    root = _repo(tmp_path)
    _plan(root, "the-plan", "draft")
    _baton(root, "b-1")

    out = bl.land_wave(
        root,
        {
            "waveIndex": 0,
            "trailSlotDir": str(root / "state" / "plan-blitz" / "run" / "wave-0-abc"),
            "ready": [{"batonId": "b-1", "verdict": "ready", "route": "plan"}],
        },
    )

    assert not out["approved"]
    assert "no planning report" in out["refused"][0]["reason"]


def test_a_missing_plan_refuses_rather_than_stamping(tmp_path):
    root = _repo(tmp_path)
    _baton(root, "b-1")
    out = bl.land_wave(
        root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": "docs/plans/ghost.md"}]}
    )
    assert not out["approved"] and "does not exist" in out["refused"][0]["reason"]


# ---------------------------------------------------------------------------
# Idempotence and non-regression
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["approved", "executing", "landed", "implemented"])
def test_landing_never_walks_a_plan_backwards(tmp_path, status):
    """A re-landed wave must not drag `implemented` back to `approved` — that
    would re-open an execution gate that has already legitimately closed."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", status, deliverable_id="dlv-b-1")
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]})

    # An already-approved plan with no body sha is stamped in place; it is never re-flipped.
    assert out["approved"][0]["stamped"] is (status == "approved")
    assert _status(root, plan) == status


def test_landing_twice_is_stable(tmp_path):
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    _baton(root, "b-1")
    result = {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]}

    bl.land_wave(root, result)
    second = bl.land_wave(root, result)

    assert second["approved"][0]["stamped"] is False
    assert _status(root, plan) == "approved"


def test_a_pulled_plan_is_reported_and_left_alone(tmp_path):
    """`pulled` is the EM leaving a plan where it is, deliberately."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft", deliverable_id="dlv-b-1")
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "pulled": [{"batonId": "b-1", "planPath": plan}]})

    assert out["pulled"] == ["b-1"]
    assert _status(root, plan) == "draft"


def test_a_pull_naming_no_plan_lands_as_pulled_not_refused(tmp_path):
    """A planner that declines a duplicate writes no plan; the pull is the outcome."""
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "pulled": [{"batonId": "b-1", "reason": "duplicate"}]})

    assert out["pulled"] == out["pulled_without_plan"] == ["b-1"]
    assert out["refused"] == []


def test_a_pulled_plan_writes_the_missing_link_and_leaves_status_alone(tmp_path):
    """The regression this row exists for: an unlinked `pulled` plan must gain the
    baton->plan edge so a later `plan_gate` read stops reporting `plan: None` and
    re-authoring over an already-reviewed plan -- but `pulled` is not `ready`, so
    the plan's own `status` must not move."""
    root = _repo(tmp_path)
    baton = _baton(root, "b-1")  # no FK of any kind
    plan = _plan(root, "the-plan", "draft")  # no FK of any kind

    out = bl.land_wave(root, {"waveIndex": 0, "pulled": [{"batonId": "b-1", "planPath": plan}]})

    assert out["pulled"] == ["b-1"]
    assert not out["refused"]
    assert _status(root, plan) == "draft", "pulled must never touch the plan's status"

    fm =pg._read_baton_fields(root / baton)
    assert fm["governing_plan"] == plan


# ---------------------------------------------------------------------------
# The XS lane — the wave did the work; the landing stamps it terminal
# ---------------------------------------------------------------------------


def test_a_dispatch_ready_verdict_closes_the_baton_terminal(tmp_path):
    """XS has no plan, so nothing is approved — what closes it is the baton
    reaching a terminal deployment_state with a resolvable shipped_in. Until that
    stamp lands, the work is done and every surface counting open batons still
    reads it as unstarted."""
    root = _repo(tmp_path)
    baton = _baton(root, "b-1")

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch"}]},
        shipped_in="0983062abc",
    )

    assert out["closed"][0]["closed"] is True
    assert not out["approved"] and not out["refused"]
    fm = pg._read_baton_fields(root / baton)
    assert fm["deployment_state"] == "shipped"
    assert fm["shipped_in"] == "0983062abc"


_PRIOR = "a" * 40


def _object_store_holds(monkeypatch, sha, kind="commit"):
    from coordinator_core.git import git_objects

    monkeypatch.setattr(
        git_objects, "read_object_header", lambda common, s: (kind, 0) if s == sha else None
    )


def test_a_confirm_and_close_xs_keeps_the_sha_its_work_shipped_in(tmp_path, monkeypatch):
    """example-store-repo, 2026-09-11: a confirm-and-close XS verifies work that shipped
    long before the wave. Stamping the landing's SHA there cites the closure
    commit and loses the one SHA that says where the work is."""
    root = _repo(tmp_path)
    baton = _baton(root, "b-1")
    _object_store_holds(monkeypatch, _PRIOR)

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch", "priorShippedIn": _PRIOR}]},
    )

    assert out["closed"][0]["closed"] is True and not out["refused"]
    assert pg._read_baton_fields(root / baton)["shipped_in"] == _PRIOR
    assert "prior_shipped_in_rejected" not in out["closed"][0]


@pytest.mark.parametrize(
    "prior, stored_kind, reason",
    [
        ("0983062", "commit", "not a full 40-hex SHA"),
        (_PRIOR, None, "no commit"),
        (_PRIOR, "tree", "no commit"),
    ],
)
def test_an_unverifiable_prior_sha_falls_back_to_the_landing_and_is_named(
    tmp_path, monkeypatch, prior, stored_kind, reason
):
    """The prior SHA comes from an agent. One this repo cannot show to be a commit
    is not stamped; the landing's own SHA is, and the row says why."""
    root = _repo(tmp_path)
    baton = _baton(root, "b-1")
    if stored_kind is None:
        _object_store_holds(monkeypatch, "b" * 40)
    else:
        _object_store_holds(monkeypatch, _PRIOR, stored_kind)

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch", "priorShippedIn": prior}]},
        shipped_in="0983062abc",
    )

    assert pg._read_baton_fields(root / baton)["shipped_in"] == "0983062abc"
    assert reason in out["closed"][0]["prior_shipped_in_rejected"]


def test_a_rejected_prior_with_no_landing_sha_is_refused_naming_the_rejection(
    tmp_path, monkeypatch
):
    root = _repo(tmp_path)
    _baton(root, "b-1")
    _object_store_holds(monkeypatch, "b" * 40)

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch", "priorShippedIn": _PRIOR}]},
    )

    assert not out["closed"]
    assert "priorShippedIn rejected" in out["refused"][0]["reason"]
    assert "no commit" in out["refused"][0]["reason"]


def test_closing_a_dispatched_baton_without_a_sha_is_refused(tmp_path):
    """This module does not commit, so a stamp written before the commit cites
    nothing. Refusing is the only honest option — a citation to a SHA that does not
    exist is worse than an unclosed baton, because it looks discharged."""
    root = _repo(tmp_path)
    _baton(root, "b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch"}]})

    assert not out["closed"]
    assert "shipped_in" in out["refused"][0]["reason"]


def test_a_dispatch_verdict_is_not_refused_for_lacking_a_planPath(tmp_path):
    """Regression: the first live XS wave was refused with "verdict carries no
    planPath" — correct fail-closed behaviour against an unimplemented lane, but
    an XS is CORRECT not to have a plan and must not be judged against one."""
    root = _repo(tmp_path)
    _baton(root, "b-1")

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch"}]},
        shipped_in="deadbee",
    )

    assert not any("planPath" in r["reason"] for r in out["refused"])


def test_closing_stamps_the_blocker_with_a_coded_state(tmp_path):
    """The XS lane's terminal stamp is a CODED state, stronger than an approval."""
    root = _repo(tmp_path)
    _baton(root, "blocker-1")
    _baton(root, "dependent-1", blocked_by=["blocker-1"])

    bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "blocker-1", "route": "dispatch"}]},
        shipped_in="0983062",
    )

    fields = pg._read_baton_fields(root / "state" / "handoffs" / "blocker-1.md")
    assert fields["deployment_state"] in pg.BATON_CODED_STATES


def test_re_landing_does_not_re_close_a_terminal_baton(tmp_path):
    root = _repo(tmp_path)
    _baton(root, "b-1")
    result = {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch"}]}

    bl.land_wave(root, result, shipped_in="0983062")
    second = bl.land_wave(root, result, shipped_in="1234567")

    assert second["closed"][0]["closed"] is False
    note = second["closed"][0]["note"]
    assert "already terminal" in note
    # The note must say what this close WOULD have written, and name the cause.
    # Read without it, a refusal on a record that is already terminal looks
    # like the close it wanted -- which is how fire 0-22's refusal cost an
    # adjudication (2026-09-11): an XS executor had stamped closed/stale, and
    # a `closed` baton carries nothing linking it to the commit.
    assert "1234567" in note
    assert "XS executor" in note
    assert "shipped_in: 0983062" in (root / "state/handoffs/b-1.md").read_text(encoding="utf-8")


def test_closing_stamps_shipped_in_kind_in_lockstep(tmp_path):
    """handoff.schema.json requires `shipped_in_kind` once a `shipped` baton carries
    a `shipped_in`; a close that writes one without the other fails validation."""
    root = _repo(tmp_path)
    _baton(root, "b-1")

    bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch"}]},
        shipped_in="0983062",
    )

    text = (root / "state/handoffs/b-1.md").read_text(encoding="utf-8")
    assert "shipped_in: 0983062" in text
    assert "shipped_in_kind: ship-commit" in text


@pytest.mark.parametrize("empty", ["", "shipped_in: null", "shipped_in: ~"])
def test_a_hand_stamped_shipped_baton_without_a_sha_gets_its_sha(tmp_path, empty):
    """An executor that hand-stamps `shipped` leaves a record the shipped-handoff
    sweep can never archive. The landing holds the SHA, so it writes it rather than
    reporting the baton terminal and writing nothing."""
    root = _repo(tmp_path)
    rel = _baton(root, "b-1")
    path = root / rel
    stamped = "deployment_state: shipped" + (f"\n{empty}" if empty else "")
    path.write_text(
        path.read_text(encoding="utf-8").replace("deployment_state: ready_to_fire", stamped),
        encoding="utf-8",
    )

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch"}]},
        shipped_in="0983062",
    )

    assert out["closed"][0]["closed"] is True
    text = path.read_text(encoding="utf-8")
    assert "shipped_in: 0983062" in text
    assert "shipped_in_kind: ship-commit" in text
    assert text.count("deployment_state:") == 1


@pytest.mark.parametrize("state", ["continued", "closed"])
def test_other_terminal_states_without_a_sha_stay_refused(tmp_path, state):
    root = _repo(tmp_path)
    rel = _baton(root, "b-1")
    path = root / rel
    path.write_text(
        path.read_text(encoding="utf-8").replace("ready_to_fire", state), encoding="utf-8"
    )

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "route": "dispatch"}]},
        shipped_in="0983062",
    )

    assert out["closed"][0]["closed"] is False
    assert "shipped_in" not in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# The S lane — parked spec, execution-ready, no EM hands on the record
# ---------------------------------------------------------------------------


def test_an_s_lane_ready_verdict_parks_the_spec_and_stamps_execution_ready(tmp_path):
    """An S is a straight dispatch, not a decision-weight plan. Handing one back as
    an un-actioned baton is what made sizing fight the skill: if calling something S
    condemned it to the queue, the honest S got inflated to M."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-spec", "draft")
    baton = _baton(root, "b-1")

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan, "route": "spec-dispatch"}]},
    )

    assert out["execution_ready"][0]["execution_ready"] is True
    assert not out["approved"], "an S lane item takes the stamp, not the approval"

    fm = pg._read_baton_fields(root / baton)
    assert fm["handoff_phase"] == "execution"
    assert fm["governing_plan"] == plan
    for field in ("execution_authorized_by", "execution_authorized_at",
                  "execution_authorized_sha", "execution_authorized_note"):
        assert fm.get(field), f"{field} missing — H-CROSS-EXEC-1 requires all four"


def test_the_execution_stamp_validates_against_the_real_handoff_schema(tmp_path):
    """H-CROSS-EXEC-1 refuses `handoff_phase: execution` without all four stamp
    fields present and non-empty. A stamp this module writes must survive the
    engine's own validator, not merely look complete."""
    from coordinator_core.frontmatter.schema_validate import (
        parse_frontmatter,
        validate_frontmatter,
    )

    root = _repo(tmp_path)
    plan = _plan(root, "the-spec", "draft")
    # Schema-complete fixture on purpose: a minimal one would fail on its own
    # missing `created`/`branch`/`summary` and tell us nothing about the stamp.
    baton = _baton(
        root, "b-1",
        created="2026-09-05",
        branch='"work/test"',
        predecessor="none",
        category="infra",
        summary='"A schema-complete fixture so this test measures the stamp, not the fixture."',
        roadmap_id="rm-1", blocks=[], blocked_by=[], wave="1",
    )
    bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan, "route": "spec-dispatch"}]},
    )

    schema = Path(bl.__file__).parents[1] / "frontmatter" / "schemas" / "handoff.schema.json"
    fm = parse_frontmatter((root / baton).read_text(encoding="utf-8"))["frontmatter"]
    assert not validate_frontmatter(fm, str(schema))


def test_the_authorized_sha_binds_the_plan_body_git_style(tmp_path):
    """`/pickup` recomputes this witness. If it is not a real git blob hash of the
    plan body, a plan edited after authorization still matches and the stale
    authorization is carried silently instead of surfacing."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-spec", "draft")
    _baton(root, "b-1")

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan, "route": "spec-dispatch"}]},
    )

    body = (root / plan).read_bytes()
    import hashlib

    expected = hashlib.sha1(f"blob {len(body)}\0".encode() + body).hexdigest()
    assert out["execution_ready"][0]["authorized_sha"] == expected


def test_the_note_is_attributed_to_the_wave_not_to_the_pm(tmp_path):
    """The note field is self-attesting about who named execution. A session
    writing a sentence that reads like a PM utterance is the one way this stamp
    could lie, and it would lie in the direction of manufactured authority."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-spec", "draft")
    baton = _baton(root, "b-1")

    bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan, "route": "spec-dispatch"}]},
    )

    note = pg._read_baton_fields(root / baton)["execution_authorized_note"]
    assert "plan-blitz" in note and "readiness gate" in note


def test_re_landing_does_not_re_stamp_an_execution_ready_baton(tmp_path):
    root = _repo(tmp_path)
    plan = _plan(root, "the-spec", "draft")
    _baton(root, "b-1")
    result = {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan, "route": "spec-dispatch"}]}

    bl.land_wave(root, result)
    second = bl.land_wave(root, result)

    assert not second["execution_ready"], "a declined stamp is not a landing"
    assert second["refused"] == [], "an already-stamped baton is a no-op, not a refusal"
    assert "already stamped" in second["noop"][0]["reason"]


def test_re_landing_an_approved_plan_is_flagged_already_in_state(tmp_path):
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    _baton(root, "b-1")
    result = {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]}

    bl.land_wave(root, result)
    second = bl.land_wave(root, result)

    assert second["approved"][0]["already_in_state"] is True
    assert second["refused"] == []


def test_a_duplicate_gate_id_is_handed_forward_once_and_counted_once(tmp_path, monkeypatch):
    """A predecessor/continuation pair puts one id in the wave twice; `limit` and `remaining`
    count unique ids, or the hand-forward is one short of the limit."""
    root = _repo(tmp_path)
    for i in ("a", "b", "c"):
        _baton(root, i)
    base = _fixture_report(root)
    base["waves"] = [["a", "a", "b", "c"]]
    monkeypatch.setattr(bl.gate_v2, "compute_gate_report", lambda r, roadmap_id=None, **k: base)

    out = bl.land_wave(root, {"waveIndex": 0, "ready": []}, limit=2)

    ids = [b["id"] for b in out["next_wave"]["batons"]]
    assert ids == ["a", "b"]
    assert out["next_wave"]["remaining"] == 1


def test_a_non_s_route_still_takes_the_ordinary_approval(tmp_path):
    """Only spec-dispatch parks. An M/L plan's approval is what opens a dependent's
    planning gate, and swapping it for an execution stamp would break the wave loop."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    baton = _baton(root, "b-1")

    out = bl.land_wave(
        root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan, "route": "plan"}]}
    )

    assert out["approved"] and not out["execution_ready"]
    assert _status(root, plan) == "approved"
    assert pg._read_baton_fields(root / baton).get("handoff_phase") is None


def test_an_s_lane_spinoff_baton_takes_the_stamp(tmp_path):
    """A spinoff is the S lane's usual carrier — every replan baton a blitz mints
    is one — and schema 10.5.0 admits it (DoE ruling, 2026-09-11). This test used
    to assert the opposite, and it was right to: before the widen the stamp was a
    shape `pickup-assemble apply` bounced on claim. What it must never become is
    a stamp nobody validates, so the assertion that survives the inversion is the
    one against the REAL validator pickup uses."""
    from coordinator_core.frontmatter.schema_validate import (
        parse_frontmatter,
        validate_frontmatter,
    )

    root = _repo(tmp_path)
    plan = _plan(root, "the-spec", "draft")
    # `_baton`'s own `kind: roadmap-baton` default line cannot be overridden by
    # a kwarg (it would duplicate the field, and `_read_field` matches the
    # first occurrence) — build the spinoff fixture by hand instead.
    baton = "state/handoffs/b-1.md"
    (root / baton).parent.mkdir(parents=True, exist_ok=True)
    (root / baton).write_text(
        "---\n"
        "kind: spinoff\n"
        "title: b-1\n"
        "stub_id: b-1\n"
        "status: open\n"
        "deployment_state: ready_to_fire\n"
        "baton_role: work\n"
        "predecessor: none\n"
        "created: 2026-09-11\n"
        'branch: "work/test"\n'
        "category: infra\n"
        'summary: "A schema-complete spinoff fixture for the refusal regression."\n'
        "---\n\nbody\n",
        encoding="utf-8",
    )

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan, "route": "spec-dispatch"}]},
    )

    assert not out["refused"]
    assert out["execution_ready"][0]["execution_ready"] is True

    fm = pg._read_baton_fields(root / baton)
    assert fm["handoff_phase"] == "execution"

    schema = Path(bl.__file__).parents[1] / "frontmatter" / "schemas" / "handoff.schema.json"
    parsed = parse_frontmatter((root / baton).read_text(encoding="utf-8"))["frontmatter"]
    assert not validate_frontmatter(parsed, str(schema)), (
        "a baton this lane touched must still pass the same validator pickup-assemble uses"
    )


def test_a_kind_the_phase_gate_does_not_admit_lands_as_a_named_approval(tmp_path):
    """The widen admitted one kind, not the axis, so a kind H-CROSS-EXEC-2 still
    rejects can never take the S-lane stamp. Its plan lands on the ordinary
    approval instead — what the EM did by hand for each such refusal — and the
    row says so. Never counted into `execution_ready` (example-game-repo wave 1: reported
    2, stamped 0), and never a silent downgrade either."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-spec", "draft")
    baton = "state/handoffs/b-1.md"
    (root / baton).parent.mkdir(parents=True, exist_ok=True)
    (root / baton).write_text(
        "---\n"
        "kind: goal-seed\n"
        "title: b-1\n"
        "stub_id: b-1\n"
        "status: open\n"
        "deployment_state: ready_to_fire\n"
        "baton_role: work\n"
        "predecessor: none\n"
        "created: 2026-09-11\n"
        'branch: "work/test"\n'
        "category: infra\n"
        'summary: "A kind the phase gate does not admit, for the refusal regression."\n'
        "---\n\nbody\n",
        encoding="utf-8",
    )

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan, "route": "spec-dispatch"}]},
    )

    assert not out["execution_ready"]
    assert not out["refused"]
    row = out["approved"][0]
    assert row["stamped"] is True
    assert row["fell_back_from"] == "spec-dispatch"
    assert "goal-seed" in row["fallback_reason"]
    assert pg._read_baton_fields(root / baton).get("handoff_phase") is None
    assert "status: approved" in (root / plan).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Replan minting
# ---------------------------------------------------------------------------


def test_a_replan_verdict_mints_a_baton_carrying_the_brief_verbatim(tmp_path):
    """The brief was written for a session with no context; summarising it here
    would compress the one artifact whose purpose is to survive that boundary."""
    root = _repo(tmp_path)
    _baton(root, "b-1")
    brief = "CONTEXT FOR A SESSION WITH NO PRIOR CONTEXT.\n\nThe premise failed because X."

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "replan": [{"batonId": "b-1", "replanBrief": brief}]},
        branch="work/test",
    )

    minted = root / out["minted"][0]["path"]
    text = minted.read_text(encoding="utf-8")
    assert brief in text
    assert "forked_from" in text and "b-1" in text
    assert 'replan_of: "b-1"' in text


def test_the_minted_baton_validates_against_the_real_handoff_schema(tmp_path):
    """The gap that let a schema-invalid baton reach disk on the first live landing:
    minting was tested for CONTENT (brief verbatim, forked_from) and never for
    SHAPE. `handoff_id` is pattern-pinned to ^hnd-<slug>-[0-9a-f]{6}$ and was being
    written without the suffix."""
    from coordinator_core.frontmatter.schema_validate import (
        parse_frontmatter,
        validate_frontmatter,
    )

    root = _repo(tmp_path)
    _baton(root, "b-1")
    out = bl.land_wave(
        root,
        {"waveIndex": 0, "replan": [{"batonId": "b-1", "replanBrief": "why it failed"}]},
        branch="work/test",
    )

    schema = Path(bl.__file__).parents[1] / "frontmatter" / "schemas" / "handoff.schema.json"
    fm = parse_frontmatter((root / out["minted"][0]["path"]).read_text(encoding="utf-8"))["frontmatter"]
    errors = validate_frontmatter(fm, str(schema))
    assert not errors, errors


def test_the_minted_filename_does_not_double_its_prefix(tmp_path):
    root = _repo(tmp_path)
    _baton(root, "b-1")
    out = bl.land_wave(
        root, {"waveIndex": 0, "replan": [{"batonId": "b-1", "replanBrief": "why"}]}
    )
    assert "replan-replan" not in out["minted"][0]["path"]


def test_the_minted_baton_re_enters_the_gate_as_work(tmp_path):
    """The loop only closes if the minted baton is visible to the next wave."""
    root = _repo(tmp_path)
    _baton(root, "b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "replan": [{"batonId": "b-1", "replanBrief": "why"}]})

    minted_path = root / "state" / "handoffs"
    assert any(out["minted"][0]["handoff_id"] in p.name or "replan" in p.name for p in minted_path.iterdir())


def test_a_refused_mint_is_reported_and_mints_nothing(tmp_path, monkeypatch):
    """`mint_replan_baton` refuses when the replan file already exists; the refusal is
    named per baton and the source is left where it was."""
    root = _repo(tmp_path)
    _baton(root, "b-1")
    monkeypatch.setattr(bl, "mint_replan_baton", lambda *a, **k: (_ for _ in ()).throw(
        bl.LandingRefused("replan baton already exists: fixture")))

    out = bl.land_wave(root, {"waveIndex": 0, "replan": [{"batonId": "b-1", "replanBrief": "why"}]})

    assert out["minted"] == []
    assert [r["baton"] for r in out["refused"]] == ["b-1"]


def test_the_replanned_source_stays_on_disk_and_is_continued_into_its_replan(tmp_path):
    """The elegant fix (state/bug-backlog/2026-09-22-blitz-land-replan-baton-
    leaves-its-original-a-live-candidate.yaml): the engine records the lineage
    when it mints the replan, so no EM step exists.

    Nothing writes `blocked_by` onto the source (decision-dependency vocabulary,
    not workflow state) and nothing archives it (this module never commits) —
    but the source IS now stamped `deployment_state: continued` pointing
    `continued_into` at the replan this same landing minted, in the same call.
    That is positive succession evidence the engine itself attests to, and it
    is what stops the source from being offered as `needs_plan` forever.
    """
    root = _repo(tmp_path)
    baton_path = root / _baton(
        root,
        "b-1",
        summary="fixture baton for the replan-continue test",
        category="infra",
        kind="session-handoff",
        created="2026-09-22",
        branch="main",
        predecessor="none",
    )

    out = bl.land_wave(root, {"waveIndex": 0, "replan": [{"batonId": "b-1", "replanBrief": "why"}]})

    minted = out["minted"][0]
    assert minted["source_continued"] is True, minted
    text = baton_path.read_text(encoding="utf-8")
    assert "deployment_state: continued" in text
    assert minted["handoff_id"] in text  # continued_into names the replan



# ---------------------------------------------------------------------------
# Payload shape — the wrong object must not look like an empty wave
# ---------------------------------------------------------------------------


def test_the_task_output_envelope_is_unwrapped(tmp_path):
    """The harness writes a workflow's return value inside
    {"summary":…, "agentCount":…, "result":{…}} and its notification points at that
    file. Handing it over whole is the natural mistake, not an exotic one."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    _baton(root, "b-1")

    out = bl.land_wave(
        root,
        {"summary": "a wave", "agentCount": 7,
         "result": {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]}},
    )

    assert out["approved"][0]["stamped"] is True


def test_a_payload_with_no_verdict_keys_is_refused_not_treated_as_empty(tmp_path):
    """The failure this guards is silent success: without the check, every loop
    iterates nothing and the landing returns approved:[], minted:[], refused:[] —
    complete-looking output for work never done, and indistinguishable from a wave
    where the EM genuinely pulled everything. Measured: it happened on the first
    live landing, when the task-output envelope was passed whole."""
    root = _repo(tmp_path)
    _baton(root, "b-1")

    with pytest.raises(bl.LandingRefused, match="not a plan-blitz wave result"):
        bl.land_wave(root, {"summary": "a wave", "agentCount": 7, "logs": []})


def test_a_genuinely_empty_wave_still_lands(tmp_path):
    """An all-pulled wave is a real outcome and must not be confused with a bad
    payload — `pulled` present-but-empty is the discriminator."""
    root = _repo(tmp_path)
    _baton(root, "b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [], "pulled": [], "replan": []})

    assert out["approved"] == [] and out["refused"] == []
    assert out["next_wave"]["batons"][0]["id"] == "b-1"


# ---------------------------------------------------------------------------
# next_wave — read off the fresh gate report after the writes
# ---------------------------------------------------------------------------


def test_next_wave_carries_the_fresh_reports_first_wave(tmp_path):
    root = _repo(tmp_path)
    _baton(root, "b-1")
    _baton(root, "b-other")

    out = bl.land_wave(root, {"waveIndex": 2, "ready": []}, limit=8)

    nw = out["next_wave"]
    assert "refused" not in nw
    assert nw["waveIndex"] == 3 and nw["remaining"] == 0
    assert sorted(b["id"] for b in nw["batons"]) == ["b-1", "b-other"]
    assert set(nw["batons"][0]) >= {"id", "path", "title", "sized", "planPath", "executionOpen", "sizingObjects"}
    assert nw["batons"][0]["executionOpen"] is False
    assert nw["counts"]["candidates"] == 2


def test_next_wave_drops_a_source_whose_replan_was_just_minted(tmp_path):
    root = _repo(tmp_path)
    _baton(root, "b-1")
    _baton(root, "b-other")

    out = bl.land_wave(root, {"waveIndex": 0, "replan": [{"batonId": "b-1", "replanBrief": "why"}]})

    ids = [b["id"] for b in out["next_wave"]["batons"]]
    assert "b-1" not in ids and "b-other" in ids


def test_next_wave_is_scoped_to_the_roadmap_the_wave_touched(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _baton(root, "b-1", roadmap_id="rm-a")
    seen = []
    monkeypatch.setattr(
        bl.gate_v2,
        "compute_gate_report",
        lambda r, roadmap_id=None, **k: seen.append(roadmap_id) or _fixture_report(r, roadmap_id),
    )

    bl.land_wave(root, {"waveIndex": 0, "pulled": [{"batonId": "b-1", "reason": "x"}]})

    assert seen == [None, "rm-a"]


def test_a_gate_read_refusal_reaches_the_caller_as_an_error_not_an_empty_wave(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    plan = _plan(root, "blocker-plan", "draft")
    _baton(root, "blocker-1")

    def refuse(*a, **k):
        raise bl.gate_v2.GateReadRefused("handoff dir unreadable")

    monkeypatch.setattr(bl.gate_v2, "compute_gate_report", refuse)

    with pytest.raises(bl.gate_v2.GateReadRefused, match="handoff dir unreadable"):
        bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "blocker-1", "planPath": plan}]})
    assert _status(root, plan) == "draft"


def test_landing_writes_land_alongside_the_next_wave(tmp_path):
    root = _repo(tmp_path)
    plan = _plan(root, "blocker-plan", "draft")
    _baton(root, "blocker-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "blocker-1", "planPath": plan}]})

    assert out["approved"][0]["stamped"] is True
    assert _status(root, plan) == "approved"
    assert "batons" in out["next_wave"] and "refused" not in out["next_wave"]


# ---------------------------------------------------------------------------
# A pivot is refused at the landing, independently of the workflow
# ---------------------------------------------------------------------------
#
# The workflow reconciles a pivoted plan to `replan` before a wave result reaches
# here. These cases pin the SECOND check: the first one lives in a `.mjs` an agent
# edits, and a rule with exactly one enforcement point loses it the first time
# someone rewrites that file.


@pytest.mark.parametrize("verdict", ["PIVOT", "pivot", "REJECTED"])
def test_a_ready_verdict_a_reviewer_pivoted_is_refused(tmp_path, verdict):
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")
    plan = _plan(root, "the-plan", "draft", deliverable_id="dlv-b-1")

    out = bl.land_wave(
        root,
        {
            "waveIndex": 0,
            "ready": [
                {
                    "batonId": "b-1",
                    "planPath": plan,
                    "reviewVerdicts": [
                        {"reviewer": "staff-eng", "verdict": "BLOCKED"},
                        {"reviewer": "eng-director", "verdict": verdict},
                    ],
                }
            ],
        },
    )

    assert out["approved"] == []
    assert len(out["refused"]) == 1
    # The refusal names the reviewer, not just the rule: a landing report that says
    # "refused" without naming who disagreed cannot be reconciled against the trail.
    assert "eng-director" in out["refused"][0]["reason"]
    # Not stamped is the whole point — the plan stays where the reviewer left it.
    assert _status(root, plan) == "draft"


def test_a_refused_pivot_leaves_the_baton_replannable_rather_than_stranded(tmp_path):
    """The self-healing half. A refusal writes nothing, so the baton still has no
    approved plan and the next sweep plans it fresh — which is what a pivot asked
    for. A refusal that also closed the baton would strand it."""
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")
    plan = _plan(root, "the-plan", "draft", deliverable_id="dlv-b-1")

    bl.land_wave(
        root,
        {
            "waveIndex": 0,
            "ready": [
                {
                    "batonId": "b-1",
                    "planPath": plan,
                    "reviewVerdicts": [{"reviewer": "r", "verdict": "PIVOT"}],
                }
            ],
        },
    )

    assert _status(root, plan) == "draft"
    assert pg._read_baton_fields(root / "state" / "handoffs" / "b-1.md").get("governing_plan") is None


def test_a_ready_verdict_whose_reviews_all_hold_the_direction_still_lands(tmp_path):
    """BLOCKED is not a pivot. A plan whose every review was BLOCKED had its findings
    applied by the integrator and is an ordinary approval — treating severity as a
    route is exactly the conflation this vocabulary exists to remove."""
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")
    plan = _plan(root, "the-plan", "draft", deliverable_id="dlv-b-1")

    out = bl.land_wave(
        root,
        {
            "waveIndex": 0,
            "ready": [
                {
                    "batonId": "b-1",
                    "planPath": plan,
                    "reviewVerdicts": [
                        {"reviewer": "a", "verdict": "BLOCKED"},
                        {"reviewer": "b", "verdict": "OK"},
                    ],
                }
            ],
        },
    )

    assert out["refused"] == []
    assert _status(root, plan) == "approved"


def test_a_wave_result_carrying_no_review_verdicts_is_admitted_not_refused(tmp_path):
    """Absence is not a pivot. Failing closed on a MISSING field would refuse every
    wave result written before the field existed, none of which carried a pivot."""
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")
    plan = _plan(root, "the-plan", "draft", deliverable_id="dlv-b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]})

    assert out["refused"] == []
    assert _status(root, plan) == "approved"


def test_pivoting_reviewers_ignores_malformed_entries(tmp_path):
    assert bl.pivoting_reviewers({}) == []
    assert bl.pivoting_reviewers({"reviewVerdicts": None}) == []
    assert bl.pivoting_reviewers({"reviewVerdicts": ["PIVOT"]}) == []
    assert bl.pivoting_reviewers({"reviewVerdicts": [{"verdict": "PIVOT"}]}) == [
        "(unnamed reviewer)"
    ]


def test_a_pivot_does_not_block_the_other_lanes_in_the_same_wave(tmp_path):
    """A pivot on one baton is not a wave-level halt. The user's own framing: the
    pipeline must not exit because a reviewer rejected one plan."""
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")
    _baton(root, "b-2", deliverable_id="dlv-b-2")
    pivoted = _plan(root, "pivoted-plan", "draft", deliverable_id="dlv-b-1")
    good = _plan(root, "good-plan", "draft", deliverable_id="dlv-b-2")

    out = bl.land_wave(
        root,
        {
            "waveIndex": 0,
            "ready": [
                {
                    "batonId": "b-1",
                    "planPath": pivoted,
                    "reviewVerdicts": [{"reviewer": "r", "verdict": "PIVOT"}],
                },
                {"batonId": "b-2", "planPath": good},
            ],
        },
    )

    assert [a["baton"] for a in out["approved"]] == ["state/handoffs/b-2.md"]
    assert [r["baton"] for r in out["refused"]] == ["b-1"]
    assert _status(root, good) == "approved"
    assert _status(root, pivoted) == "draft"


def test_a_pulled_pm_decision_carries_no_plan_and_is_not_refused(tmp_path):
    """An XL exit is not a plannable route, so `planPath` is absent BY DESIGN.

    The blitz-em scaffolds no sizing object and names no reviewers for a `pm-decision`
    route — there is nothing to plan yet, which is the whole content of the verdict.
    Refusing the landing on the missing field refuses the pipeline for behaving exactly
    as designed, and `refused[]` is a STOP condition for the driver: measured 2026-09-10
    on example-cockpit-repo, one such baton halted a run whose every other lane was clean.

    `dispatch` (XS) already had this carve-out; `pm-decision` is the second route with
    the same property and was missing from it.
    """
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(
        root,
        {
            "waveIndex": 0,
            "pulled": [{"batonId": "b-1", "route": "pm-decision", "planPath": None}],
        },
    )

    assert out["refused"] == []
    assert out["pulled"] == ["b-1"]


def test_a_pulled_verdict_on_a_PLANNABLE_route_naming_no_plan_is_reported_not_refused(tmp_path):
    # A pull is the verdict; the link is a repair. Naming no plan lands the pull and names the
    # baton in `pulled_without_plan`, so a skipped link is visible without stopping the loop.
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(
        root,
        {"waveIndex": 0, "pulled": [{"batonId": "b-1", "route": "plan", "planPath": None}]},
    )

    assert out["refused"] == []
    assert out["pulled"] == out["pulled_without_plan"] == ["b-1"]


def test_a_ready_verdict_on_a_pm_only_route_is_refused_not_crashed(tmp_path):
    """The regression this row exists for, and the doctrine underneath it.

    Routing `pm-decision` through the plan-free carve-out made the `ready` lane fall to
    `approve_ready(..., plan_path=None)`, which does `worktree_root / None` and raises
    TypeError — outside the lane's `except` clause, so the whole op raised out of
    `land_wave` AFTER earlier `ready` entries had already written. The caller got a stack
    trace and no landing report, which is strictly worse than the refusal it replaced.

    The correct behaviour is not tolerance either: a `ready` verdict on a PM-only route
    IS the blitz-em resolving a PM decision, which the skill forbids outright. Refuse it
    by name, per baton, and let the other lanes land.
    """
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(
        root,
        {
            "waveIndex": 0,
            "ready": [{"batonId": "b-1", "route": "pm-decision", "planPath": None}],
        },
    )

    assert [r["baton"] for r in out["refused"]] == ["b-1"]
    assert "the exit is the PM's" in out["refused"][0]["reason"]
    assert out["approved"] == []


def test_every_pm_only_route_is_accepted_by_the_pulled_lane(tmp_path):
    # `pulled` on a PM-only route is the right disposition — the EM left it where it
    # was. All four exits behave the same; `pm-decision` was only the one measured.
    for i, route in enumerate(sorted(bl._PM_ONLY_ROUTES)):
        sub = tmp_path / f"r{i}"
        sub.mkdir(parents=True, exist_ok=True)
        root = _repo(sub)
        _baton(root, "b-1", deliverable_id="dlv-b-1")
        out = bl.land_wave(
            root,
            {"waveIndex": 0, "pulled": [{"batonId": "b-1", "route": route, "planPath": None}]},
        )
        assert out["refused"] == [], f"{route} refused in the pulled lane"
        assert out["pulled"] == ["b-1"]


def test_a_verdict_carrying_no_route_reports_a_missing_plan(tmp_path):
    # An unknown or absent route is treated as plan-carrying: the skipped link is named.
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "pulled": [{"batonId": "b-1"}]})

    assert out["refused"] == []
    assert out["pulled_without_plan"] == ["b-1"]


# ---------------------------------------------------------------------------
# An unfinished wave is not a wave that opened nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "declaration",
    [
        {"completed": False, "incompleteReason": "fire 1: 4 agents errored"},
        {"completed": False},
        {"incompleteReason": "session limit reached mid-wave"},
        {"agentErrors": 4},
        {"erroredAgents": ["plan:b-1", "review:b-1"]},
        {"failedAgents": 2},
    ],
)
def test_a_wave_that_declares_it_did_not_finish_is_refused(tmp_path, declaration):
    """Measured on example-market-data-repo 2026-09-11: an unfinished fire does not lose
    verdicts, it manufactures them. A baton came back `pulled` with a well-argued
    reason whose substance was that the integration pass had not run, then `ready`
    once it did. Landing the first writes an absence of judgment as a judgment."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    _baton(root, "b-1")

    with pytest.raises(bl.LandingRefused, match="unfinished wave"):
        bl.land_wave(
            root,
            dict(
                {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]},
                **declaration,
            ),
        )


def test_the_refusal_fires_before_any_write(tmp_path):
    """A half-landed wave is worse than a silent one: the refusal must precede the
    first stamp, not interleave with it."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    _baton(root, "b-1")
    before = (root / plan).read_text(encoding="utf-8")

    with pytest.raises(bl.LandingRefused):
        bl.land_wave(
            root,
            {
                "waveIndex": 0,
                "ready": [{"batonId": "b-1", "planPath": plan}],
                "completed": False,
            },
        )

    assert (root / plan).read_text(encoding="utf-8") == before


def test_an_incompleteness_declared_on_the_envelope_is_read_too(tmp_path):
    """The workflow writes the reason onto its return value; the harness records the
    agent failures onto the envelope around it. A caller passing the envelope whole
    must not lose the outer half."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    _baton(root, "b-1")

    with pytest.raises(bl.LandingRefused, match="unfinished wave"):
        bl.land_wave(
            root,
            {
                "summary": "a wave",
                "agentErrors": 4,
                "result": {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]},
            },
        )


def test_a_wave_that_says_it_finished_still_lands(tmp_path):
    """`completed: true` and a zero error count are the ordinary shape, not evidence."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    _baton(root, "b-1")

    out = bl.land_wave(
        root,
        {
            "waveIndex": 0,
            "ready": [{"batonId": "b-1", "planPath": plan}],
            "completed": True,
            "agentErrors": 0,
            "incompleteReason": "",
        },
    )

    assert out["approved"][0]["stamped"] is True


def test_a_wave_result_declaring_nothing_is_admitted_not_refused(tmp_path):
    """Absence is admitted: every wave result already on disk predates these fields,
    and a check that failed closed on absence would refuse the whole corpus."""
    root = _repo(tmp_path)
    plan = _plan(root, "the-plan", "draft")
    _baton(root, "b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]})

    assert out["approved"][0]["stamped"] is True


def test_an_empty_wave_is_not_confused_with_an_unfinished_one(tmp_path):
    """The discriminator is the incompleteness FACT, never an empty `ready` — a wave
    that genuinely opens nothing is a legitimate outcome and must still land."""
    root = _repo(tmp_path)
    _baton(root, "b-1")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [], "pulled": [], "completed": True})

    assert out["approved"] == [] and out["refused"] == []


class TestReadFieldStopsAtTheLineEnd:
    r"""`_read_field`'s pad is `[ \t]*`, never `\s*`.

    `\s` matches a newline, so on a present-but-EMPTY key the pad crossed the
    line break and the trailing `(.*)` captured the FOLLOWING line -- the field
    came back carrying the next field's text, which reads downstream as a real
    value rather than an absent one. The narrowing shipped without a test; these
    pin the four shapes that distinguish the two pads.
    """

    @staticmethod
    def _fm(body: str) -> str:
        return "---\n" + body + "---\n\nbody text\n"

    def test_a_present_but_empty_key_does_not_swallow_the_next_line(self):
        text = self._fm("handoff_id:\nstatus: open\n")
        assert bl._read_field(text, "handoff_id") is None

    def test_a_present_but_empty_key_with_trailing_spaces_is_still_empty(self):
        text = self._fm("handoff_id:   \nstatus: open\n")
        assert bl._read_field(text, "handoff_id") is None

    def test_an_ordinary_value_still_reads(self):
        text = self._fm("handoff_id: abc-123\nstatus: open\n")
        assert bl._read_field(text, "handoff_id") == "abc-123"

    def test_an_absent_key_reads_none(self):
        text = self._fm("status: open\n")
        assert bl._read_field(text, "handoff_id") is None

    def test_a_crlf_record_does_not_carry_a_stray_carriage_return(self):
        """`(.*)$` under `re.MULTILINE` captures the `\r` of a CRLF line ending.

        Every record on this box is CRLF on disk, so a value that keeps its
        `\r` compares unequal to the same id read anywhere else. Today only the
        `.strip()` two lines down removes it; this pins the OUTCOME so a future
        edit reordering that strip cannot reintroduce the corruption silently.
        """
        text = self._fm("handoff_id: abc-123\nstatus: open\n").replace("\n", "\r\n")
        assert bl._read_field(text, "handoff_id") == "abc-123"

    def test_a_crlf_present_but_empty_key_is_still_empty(self):
        text = self._fm("handoff_id:\nstatus: open\n").replace("\n", "\r\n")
        assert bl._read_field(text, "handoff_id") is None


# ---------------------------------------------------------------------------
# A `ready` verdict is only landable if plan.prep_gate ran and passed the EM's pull rule
# ---------------------------------------------------------------------------


def _spined_plan(root: Path, slug: str, body_line: str) -> str:
    (root / "coordinator_core").mkdir(parents=True, exist_ok=True)
    spine = (
        "- id: C1\n  title: Ship the thing\n" + body_line +
        "  change_kind: code-edit\n  surface: coordinator_core/x.py\n"
        "  writes: [coordinator_core/x.py]\n  queue_scope: project\n  disposition: open\n"
    )
    p = root / "docs" / "plans" / f"{slug}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\ntitle: {slug}\nstatus: draft\ncapabilities: []\n---\n\n## Tasks\n\n```yaml plan-tasks\n{spine}```\n",
        encoding="utf-8",
    )
    return f"docs/plans/{slug}.md"


def test_a_ready_plan_whose_spine_row_has_no_body_is_refused_not_stamped(tmp_path):
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")
    plan = _spined_plan(root, "bodyless", "")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]})

    assert out["approved"] == []
    assert "body-absent" in out["refused"][0]["reason"]
    assert "C1" in out["refused"][0]["reason"]
    assert _status(root, plan) == "draft"


def test_a_ready_plan_with_an_executable_spine_lands_and_records_the_gate_verdict(tmp_path):
    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")
    plan = _spined_plan(root, "bodied", "  body: Add the predicate and pin it with a failing-first test.\n")

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]})

    assert out["refused"] == []
    assert out["approved"][0]["prep_gate"]
    assert _status(root, plan) == "approved"


def test_an_engine_error_from_the_gate_refuses_the_landing(tmp_path, monkeypatch):
    from coordinator_core.roadmap import prep_gate as pgate

    root = _repo(tmp_path)
    _baton(root, "b-1", deliverable_id="dlv-b-1")
    plan = _plan(root, "the-plan", "draft")
    monkeypatch.setattr(
        pgate, "gate_plan", lambda *a, **k: {"verdict": pgate.ENGINE_ERROR, "classes": {}}
    )

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]})

    assert "did not complete" in out["refused"][0]["reason"]
    assert _status(root, plan) == "draft"


# ---------------------------------------------------------------------------
# The sanctioned `plan.prep_gate` call the blitz-em makes is not denied for its spelling
# ---------------------------------------------------------------------------


def _blitz_em_bash(command: str) -> dict:
    return {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": None,
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:blitz-em",
    }


@pytest.mark.parametrize("home", ["${CLAUDE_HOME:-$HOME}", "${CLAUDE_HOME:-${HOME}}", "$HOME"])
def test_the_canonical_settings_home_spelling_of_prep_gate_is_not_flagged(home):
    from coordinator_core.bash_guards import block_subagent_destructive_action as guard

    command = (
        f'"${{COORDINATOR_SETTINGS_HOME:-{home}/.coordinator-claude-settings}}/bin/coordinator-invoke" '
        "plan.prep_gate '{\"repo_root\":\"/r\",\"plan\":\"docs/plans/p.md\"}'"
    )
    assert guard.check(_blitz_em_bash(command)) is None


def test_a_claude_home_fallback_outside_the_documented_default_is_still_flagged():
    from coordinator_core.bash_guards import block_subagent_destructive_action as guard

    command = '"${COORDINATOR_SETTINGS_HOME:-${CLAUDE_HOME:-/tmp/evil}/.coordinator-claude-settings}/bin/x" a'
    result = envelope_of(guard.check(_blitz_em_bash(command)), "em")
    assert result is not None
    assert "unresolved" in result["hookSpecificOutput"]["additionalContext"]


def _linked_report(baton: str, plan: str) -> dict:
    return {"batons": [{"path": baton, "plan": {"path": plan}}]}


def test_approve_ready_stamps_a_plan_already_approved_without_a_body_sha(tmp_path):
    """The already-approved branch repairs an absent approved_body_sha."""
    from coordinator_core.frontmatter.primitives import APPROVED_BODY_OK, check_approved_body

    root = _repo(tmp_path)
    baton = _baton(root, "b-1")
    plan = _plan(root, "p-1", "approved")
    assert check_approved_body((root / plan).read_text(encoding="utf-8"))[0] != APPROVED_BODY_OK

    out = bl.approve_ready(root, baton, plan, _linked_report(baton, plan))

    assert out["stamped"] is True
    assert check_approved_body((root / plan).read_text(encoding="utf-8"))[0] == APPROVED_BODY_OK


@pytest.mark.parametrize("status", ["executing", "implemented"])
def test_approve_ready_leaves_a_later_status_without_a_stamp_untouched(tmp_path, status):
    root = _repo(tmp_path)
    baton = _baton(root, "b-1")
    plan = _plan(root, "p-1", status)
    before = (root / plan).read_text(encoding="utf-8")

    out = bl.approve_ready(root, baton, plan, _linked_report(baton, plan))

    assert out["stamped"] is False
    assert (root / plan).read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# A residue plan names the baton's governing plan; landing never repoints
# ---------------------------------------------------------------------------


def _residue_fixture(root: Path):
    parent = _plan(root, "parent-plan", "executing", deliverable_id="dlv-parent")
    baton = _baton(root, "b-1", deliverable_id="dlv-b-1", governing_plan=parent)
    residue = _plan(root, "residue-plan", "reviewed", deliverable_id="dlv-residue", governing_plan=parent)
    return parent, baton, residue


def test_a_residue_plan_lands_approved_without_repointing_the_baton(tmp_path):
    root = _repo(tmp_path)
    parent, baton, residue = _residue_fixture(root)

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": residue}]})

    assert not out["refused"]
    assert out["approved"][0]["residue_of"] == parent
    assert out["approved"][0]["stamped"] is True
    assert _status(root, residue) == "approved"
    assert _status(root, parent) == "executing"
    assert pg._read_baton_fields(root / baton)["governing_plan"] == parent


def test_a_non_residue_different_plan_is_still_refused(tmp_path):
    root = _repo(tmp_path)
    parent, baton, _ = _residue_fixture(root)
    stranger_parent = _plan(root, "other-parent", "executing")
    stranger = _plan(root, "stranger-plan", "reviewed", governing_plan=stranger_parent)
    unlinked = _plan(root, "unlinked-plan", "reviewed")

    for plan in (stranger, unlinked):
        out = bl.land_wave(root, {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": plan}]})
        assert not out["approved"]
        assert "different governing_plan" in out["refused"][0]["reason"]
        assert _status(root, plan) == "reviewed"
    assert pg._read_baton_fields(root / baton)["governing_plan"] == parent


def test_re_landing_a_residue_plan_is_a_noop(tmp_path):
    root = _repo(tmp_path)
    parent, baton, residue = _residue_fixture(root)
    result = {"waveIndex": 0, "ready": [{"batonId": "b-1", "planPath": residue}]}

    bl.land_wave(root, result)
    second = bl.land_wave(root, result)

    assert not second["refused"] and not second["approved"]
    assert second["noop"][0]["baton"] == "b-1"
    assert "already at status" in second["noop"][0]["reason"]
    assert pg._read_baton_fields(root / baton)["governing_plan"] == parent


def test_a_spec_dispatch_residue_plan_lands_approved_and_keeps_the_baton_on_its_parent(tmp_path):
    root = _repo(tmp_path)
    parent, baton, residue = _residue_fixture(root)
    entry = {"batonId": "b-1", "planPath": residue, "route": "spec-dispatch"}

    out = bl.land_wave(root, {"waveIndex": 0, "ready": [entry]})

    assert not out["refused"] and not out["execution_ready"]
    assert out["approved"][0]["fell_back_from"] == "spec-dispatch"
    assert _status(root, residue) == "approved"
    assert pg._read_baton_fields(root / baton)["governing_plan"] == parent
    assert "handoff_phase" not in pg._read_baton_fields(root / baton)
    assert bl.land_wave(root, {"waveIndex": 0, "ready": [entry]})["noop"]


def test_authorize_execution_refuses_to_repoint_a_governed_baton(tmp_path):
    root = _repo(tmp_path)
    plan_a = _plan(root, "plan-a", "draft")
    plan_b = _plan(root, "plan-b", "draft")
    baton = _baton(root, "b-1")
    path = root / baton
    path.write_text(
        path.read_text(encoding="utf-8").replace("---\n", f"---\ngoverning_plan: {plan_a}\n", 1),
        encoding="utf-8",
    )

    refused = bl.authorize_execution(root, baton, plan_b, "wave", "n")

    assert refused["execution_ready"] is False
    assert "already governed" in refused["note"]
    assert pg._read_baton_fields(path)["governing_plan"] == plan_a

    same = bl.authorize_execution(root, baton, plan_a, "wave", "n")
    assert same["execution_ready"] is True
