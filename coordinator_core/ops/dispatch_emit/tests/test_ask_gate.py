"""ask_gate: one test per halt kind (a conflicting diverged land ref included), XS/S skip null acceptance, M+ halts on it, accepted M mints a baton."""

from __future__ import annotations

import subprocess

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = pytest.mark.complete

REL = "state/sizings/2026-10-01-gate.yaml"
ACCEPTED = {"pm_quote": "yes", "on": "2026-10-01", "mode": "pm"}


@pytest.fixture(autouse=True)
def _mechanical_gate_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry state C7 lands: `refusal` and `orphan_pending` are mechanical kinds."""
    from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc

    monkeypatch.setitem(hrc.HALT_REMEDY, "refusal", (hrc.MECHANICAL, "wait-out-transient-refusal"))
    monkeypatch.setitem(hrc.HALT_REMEDY, "orphan_pending", (hrc.MECHANICAL, "adopt-orphan-pending-run"))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    return tmp_path


def _put(repo, tshirt: str = "S", route: str = "spec-dispatch", accepted=None, mode: str = "pm", **over) -> None:
    doc = {
        "schema": "sizing-object",
        "name": "gate fixture",
        "intent": "exercise the gate",
        "estimate": {"tshirt": tshirt, "provisional": True},
        "route": route,
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-fixture-abc123",
        "interaction_mode": mode,
        "exit_criterion": {"statement": "done", "accepted": accepted},
    }
    doc.update(over)
    (repo / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def test_pm_decision_with_null_xl_exit_does_not_halt_as_room(repo) -> None:
    (repo / ".git").mkdir()
    _put(repo, tshirt="XL", route="pm-decision", accepted={"pm_quote": "y"}, xl_exit=None)
    v = gate(repo, REL)
    assert v.halt is None or v.halt["kind"] != "room"

def test_recorded_shape_xl_exit_still_halts_as_room(repo) -> None:
    _put(repo, tshirt="XL", route="pm-decision", accepted={"pm_quote": "y"}, xl_exit="shape")
    v = gate(repo, REL)
    assert v.arm is None and v.halt["kind"] == "room" and v.halt["route"] == "pm-decision"


def test_accepted_xl_shape_halts_as_room(repo) -> None:
    _put(repo, tshirt="XL", route="shape", accepted=ACCEPTED)
    v = gate(repo, REL)
    assert v.arm is None and v.halt["kind"] == "room" and v.halt["route"] == "shape"


def test_xl_null_acceptance_is_engine_owned_and_does_not_halt_as_touchpoint(repo) -> None:
    (repo / ".git").mkdir()
    _put(repo, tshirt="XL", route="plan")
    v = gate(repo, REL)
    assert v.halt is None and v.arm == "m_plus"


def test_m_null_acceptance_halts_as_touchpoint_naming_invoke_line(repo) -> None:
    (repo / ".git").mkdir()
    _put(repo, tshirt="M", route="pm-decision", xl_exit="accept_multi_session")
    v = gate(repo, REL)
    assert v.arm is None and v.halt["kind"] == "touchpoint"
    assert "sizing-accept-exit-criterion" in v.halt["touchpoint"]
def test_absent_statement_halts_as_touchpoint_naming_invoke_line(repo) -> None:
    _put(repo, tshirt="S", route="spec-dispatch", exit_criterion={"statement": None, "accepted": None})
    v = gate(repo, REL, writes=["a.py"])
    assert v.arm is None and v.halt["kind"] == "touchpoint"
    assert "sizing.accept_exit_criterion" in v.halt["touchpoint"] and REL in v.halt["touchpoint"]


def test_refusals_halt_all_named_at_once(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    # With a resolvable fleet mode an absent interaction_mode is filled, not refused.
    from coordinator_core.ops.dispatch_emit import sizing_fire

    monkeypatch.setattr(sizing_fire, "_fleet_interaction_mode", lambda: None)
    _put(repo, tshirt="S", route="dispatch", accepted={"pm_quote": "y"}, status="draft", interaction_mode=None)
    v = gate(repo, REL)
    assert v.halt["kind"] == "refusal"
    for field in ("interaction_mode", "status", "route"):
        assert field in v.halt["reason"]


def test_unknown_tshirt_is_a_refusal(repo) -> None:
    _put(repo, tshirt="Q")
    assert gate(repo, REL).halt["kind"] == "refusal"


@pytest.mark.parametrize("tshirt,route,arm", [("S", "spec-dispatch", "s"), ("XS", "dispatch", "xs")])
def test_xs_s_with_null_acceptance_proceeds(repo, tshirt, route, arm) -> None:
    _put(repo, tshirt=tshirt, route=route)
    v = gate(repo, REL, writes=["a.py"])
    assert v.halt is None and v.arm == arm and v.baton is None


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.parametrize("mode", ["hands-on", "pm", "ceo"])
@pytest.mark.parametrize("tshirt,route", [("M", "plan"), ("L", "spec-dispatch")])
def test_agent_run_plan_and_dispatch_to_l_skip_acceptance_and_stamp_the_engine(repo, mode, tshirt, route) -> None:
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, tshirt=tshirt, route=route, mode=mode)
    v = gate(repo, REL, writes=["a.py"])
    assert v.halt is None and v.arm == ("s" if tshirt == "L" else "m_plus")
    assert v.acceptance["by"] == "engine-size-rule" and v.acceptance["mode"] == mode


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_m_plus_baton_carries_the_sizing_deliverable_id(repo) -> None:
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, tshirt="M", route="plan")
    v = gate(repo, REL)
    assert v.halt is None and v.arm == "m_plus"
    assert v.baton["deliverableId"] == "dlv-fixture-abc123"
    assert v.to_json()["baton"]["deliverableId"] == "dlv-fixture-abc123"


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.parametrize("mode", ["hands-on", "pm", "ceo"])
@pytest.mark.parametrize("tshirt,route", [("XL", "plan"), ("XXL", "plan")])
def test_xl_acceptance_is_engine_owned_in_every_mode(repo, mode, tshirt, route) -> None:
    (repo / ".git").mkdir()
    _put(repo, tshirt=tshirt, route=route, mode=mode)
    v = gate(repo, REL)
    assert v.halt is None and v.arm == "m_plus"
    assert v.acceptance is None


@pytest.mark.parametrize("em_size", ["XS", "S", "M", "m"])
@pytest.mark.parametrize("tshirt", ["XL", "XXL"])
def test_em_small_vs_engine_large_halts_misaligned_naming_both(repo, em_size, tshirt) -> None:
    _put(repo, tshirt=tshirt, route="plan")
    v = gate(repo, REL, em_size=em_size)
    assert v.arm is None and v.halt["kind"] == "misaligned"
    assert em_size in v.halt["reason"] and tshirt in v.halt["reason"]


@pytest.mark.parametrize("em_size,tshirt", [("L", "XL"), ("XL", "XXL"), ("M", "L"), ("S", "M"), ("M", "S")])
def test_em_size_without_the_misaligned_pairing_does_not_halt_misaligned(repo, em_size, tshirt) -> None:
    _put(repo, tshirt=tshirt, route="spec-dispatch", accepted=ACCEPTED)
    v = gate(repo, REL, em_size=em_size, writes=["a.py"])
    assert v.halt is None or v.halt["kind"] != "misaligned"


@pytest.mark.parametrize("mode", ["hands-on", "pm", "ceo"])
def test_pm_decision_without_em_size_takes_the_default_xl_exit_in_every_mode(repo, mode) -> None:
    (repo / ".git").mkdir()
    _put(repo, tshirt="XL", route="pm-decision", mode=mode)
    v = gate(repo, REL)
    assert v.halt is None or v.halt["kind"] != "room"
    assert yaml.safe_load((repo / REL).read_text(encoding="utf-8"))["xl_exit"] == "accept_multi_session"


def test_em_size_param_is_accepted_by_the_op_seam() -> None:
    from coordinator_core.ops.dispatch_emit.ask_gate import _PARAMS

    assert any(f.name == "em_size" for f in _PARAMS)


@pytest.mark.parametrize("mode", ["hands-on", "pm", "ceo"])
@pytest.mark.parametrize("tshirt", ["M", "L"])
def test_pm_decision_below_xl_resolved_to_plan_keeps_the_touchpoint(repo, mode, tshirt) -> None:
    _put(repo, tshirt=tshirt, route="pm-decision", mode=mode, xl_exit="accept_multi_session")
    v = gate(repo, REL)
    assert v.halt["kind"] == "touchpoint" and v.acceptance is None


@pytest.mark.parametrize("tshirt", ["S", "L"])
def test_shape_keeps_the_room_halt_at_any_size(repo, tshirt) -> None:
    _put(repo, tshirt=tshirt, route="shape")
    assert gate(repo, REL).halt["kind"] == "room"


@pytest.mark.parametrize("research", [None, {}])
def test_research_route_without_a_research_block_refuses_naming_the_block_remedy(repo, research) -> None:
    _put(repo, tshirt="S", route="research", research=research)
    v = gate(repo, REL)
    assert v.halt["kind"] == "refusal"
    assert "sizing-assemble --amend-research --research-class" in v.halt["reason"]
    assert "sizing-assemble --amend-route" in v.halt["reason"]
    assert "emit-dispatch-workflow" not in v.halt["reason"]


def test_research_route_with_a_research_block_does_not_refuse_for_the_block(repo) -> None:
    _put(repo, tshirt="S", route="research", research={"class": "survey", "targets": []})
    v = gate(repo, REL)
    assert "has no research block" not in str((v.halt or {}).get("reason", ""))


def test_skipped_acceptance_verdict_carries_the_engine_stamp(repo) -> None:
    _put(repo, tshirt="XS", route="dispatch")
    v = gate(repo, REL, writes=["a.py"])
    assert v.halt is None
    assert v.to_json()["acceptance"] == {
        "by": "engine-size-rule", "route": "dispatch", "tshirt": "XS", "mode": "pm", "ruling": "2026-10-08",
    }


def test_recorded_acceptance_carries_no_engine_stamp(repo) -> None:
    _put(repo, tshirt="XS", route="dispatch", accepted=ACCEPTED)
    v = gate(repo, REL, writes=["a.py"])
    assert v.halt is None and "acceptance" not in v.to_json()


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_accepted_m_returns_arm_and_baton(repo) -> None:
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, tshirt="M", route="plan", accepted=ACCEPTED)
    v = gate(repo, REL)
    assert v.halt is None and v.arm == "m_plus"
    assert v.baton["path"].startswith("state/handoffs/") and (repo / v.baton["path"]).is_file()
    assert v.to_json()["baton"]["id"] == v.baton["id"]


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_accepted_multi_session_xl_baton_carries_the_plan_route(repo) -> None:
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, tshirt="XL", route="pm-decision", accepted=ACCEPTED, xl_exit="accept_multi_session")
    v = gate(repo, REL)
    assert v.halt is None and v.arm == "m_plus"
    assert v.baton["route"] == "plan"

def _composed_params(op: str, **values) -> dict:
    """The params object the composed script's agent is told to send to `op`, values filled in."""
    import json
    import re

    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose

    script = _compose()
    keys = [k for obj in _composed_objects(op) for k in obj]
    return json.loads(json.dumps({k: values.get(k) for k in keys}))


def _composed_objects(op: str) -> list:
    """Each params object literal the composed script can send to `op`, as key lists."""
    import re

    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose

    script = _compose()
    if op == "dispatch.ask_gate":
        # A freshly sized run's scout is told the gate command as prose; the JSON.stringify
        # payload exists only where a standalone gate agent still runs, on an existing sizing.
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            rel = "state/sizings/2026-10-12-existing.yaml"
            (Path(tmp) / "state/sizings").mkdir(parents=True)
            (Path(tmp) / rel).write_text(
                yaml.safe_dump({"estimate": {"tshirt": "S"}, "route": "plan", "intent": "x"}), encoding="utf-8"
            )
            script = _compose(repo_root=tmp, prompt=None, sizing_rel=rel)
    if op == "dispatch.ask_stage":
        # Only a literal params object counts: the gate agent's folded stage act names a base
        # object in prose and adds the one path key there, per arm.
        direct = f"{op} \\'' + JSON.stringify("
        expr = "".join(ln[ln.index(direct) + len(direct) - len("JSON.stringify(") :]
                       for ln in script.splitlines() if direct in ln)
        shared = "const _stagePlanParams = () => "
        expr += "".join(ln[ln.index(shared) + len(shared) :] for ln in script.splitlines() if shared in ln)
    elif op == "dispatch.ask_gate":
        # The gate runs host-side: its params are the object literal handed to `_hostGate(`.
        host = "_hostGate({"
        line = next(ln for ln in script.splitlines() if host in ln)
        expr = line[line.index(host) + len(host) - 1 :]
    else:
        line = next(ln for ln in script.splitlines() if op in ln and "JSON.stringify(" in ln)
        expr = line[line.index("JSON.stringify(") :]
    expr = re.sub(r",\s*\.\.\.\(_sizingRel \? \{ commit_sizing_path: _sizingRel \} : \{\}\)", "", expr)
    expr = re.sub(r",\s*\.\.\.\(_RUN_TOKEN \? \{ require_live_token: true \} : \{\}\)", "", expr)
    expr = re.sub(
        r",\s*\.\.\.\(_gate\.resume_plan && _gate\.resume_rows \? \{ only_rows: _gate\.resume_rows \} : \{\}\)", "", expr
    )
    return [
        [pair.split(":")[0].strip() for pair in body.split(",")]
        for body in re.findall(r"\{ ([^{}]*?) \}", expr)
        if ("run_id" in body or "sizing_path" in body) and not body.startswith("commit_sizing_path")
    ]


def test_gate_key_the_composed_script_sends_is_the_key_the_handler_accepts(repo) -> None:
    from coordinator_core.ops.dispatch_emit.ask_gate import _handler

    (repo / ".git").mkdir()
    _put(repo, tshirt="S", route="spec-dispatch")
    params = _composed_params("dispatch.ask_gate", sizing_path=REL, writes=[])
    assert "error" not in (reply := _handler(params, repo_root=repo / ".git")), reply
    assert reply["arm"] == "s" and reply["halt"] is None


def test_stage_keys_the_composed_script_sends_are_the_keys_the_handler_reads(repo) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage

    # The handler reads its params through the typed `_PARAMS` schema, so a sent key it does not
    # declare is a key it never reads.
    sent = set(_composed_params("dispatch.ask_stage"))
    declared = {f.name for f in ask_stage._PARAMS}
    assert sent <= declared, sent - declared


def test_gate_resolves_the_sizing_from_the_common_dir_the_engine_passes(repo) -> None:
    """The dispatcher hands common_dir-scoped ops `<repo>/.git`, not the worktree root."""
    from coordinator_core.ops.dispatch_emit.ask_gate import _handler

    (repo / ".git").mkdir()
    _put(repo, tshirt="S", route="spec-dispatch")
    reply = _handler({"sizing_path": REL, "writes": []}, repo_root=repo / ".git")
    assert reply["halt"] is None and reply["arm"] == "s", reply


def test_stage_is_sent_exactly_one_of_plan_path_and_sizing_path() -> None:
    # C9's S run sent both; ask_stage refused, and the stage agent returned
    # an empty manifest, so nothing executed.
    objs = _composed_objects("dispatch.ask_stage")
    assert objs
    for keys in objs:
        assert ("plan_path" in keys) != ("sizing_path" in keys), keys


@pytest.mark.parametrize(
    "params",
    [
        None,
        [],
        {},
        {"sizing_path": ""},
        {"sizing_path": 3},
        {"sizing_path": "s.yaml", "writes": "a.py"},
        {"sizing_path": "s.yaml", "writes": [1]},
    ],
)
def test_handler_refuses_malformed_params_with_a_structured_error(repo, params) -> None:
    from coordinator_core.ops.dispatch_emit.ask_gate import _handler

    reply = _handler(params, repo_root=repo)
    assert set(reply) == {"error"} and "dispatch.ask_gate" in reply["error"]


def _handoff(repo, sizing_object) -> str:
    (repo / "state" / "handoffs").mkdir(parents=True, exist_ok=True)
    (repo / "state" / "handoffs" / "x.md").write_text(
        f"---\nhandoff_id: hnd-x-abc123\nsizing_object: {sizing_object}\n---\nbody\n", encoding="utf-8", newline="\n"
    )
    return "state/handoffs/x.md"


def test_baton_given_at_xs_is_carried_when_it_is_the_sizings(repo) -> None:
    from coordinator_core.ops.dispatch_emit.sizing_fire import ARM_XS

    _put(repo, tshirt="XS", route="dispatch", accepted=ACCEPTED)
    v = gate(repo, REL, writes=["a.py"], baton=_handoff(repo, REL))
    assert v.halt is None and v.arm == ARM_XS and v.baton is None


def test_baton_given_at_xs_naming_another_sizing_is_dropped(repo) -> None:
    from coordinator_core.ops.dispatch_emit.sizing_fire import ARM_XS

    _put(repo, tshirt="XS", route="dispatch", accepted=ACCEPTED)
    v = gate(repo, REL, writes=["a.py"], baton=_handoff(repo, "state/sizings/other.yaml"))
    assert v.halt is None and v.arm == ARM_XS and v.baton is None


@pytest.mark.parametrize("baton", ["../x.md", "/etc/passwd", "d:x.md"])
def test_baton_given_at_xs_escaping_the_repo_is_dropped(repo, baton) -> None:
    _put(repo, tshirt="XS", route="dispatch", accepted=ACCEPTED)
    v = gate(repo, REL, writes=["a.py"], baton=baton)
    assert v.halt is None and v.baton is None


def test_baton_given_at_xs_missing_file_is_dropped(repo) -> None:
    _put(repo, tshirt="XS", route="dispatch", accepted=ACCEPTED)
    v = gate(repo, REL, writes=["a.py"], baton="state/handoffs/none.md")
    assert v.halt is None and v.baton is None


def test_missing_statement_halts_as_touchpoint_for_the_accept_stage(repo) -> None:
    _put(repo, tshirt="S", route="spec-dispatch", mode="ceo", exit_criterion=None)
    v = gate(repo, REL)
    assert v.arm is None and v.halt["kind"] == "touchpoint"
    assert "accept_exit_criterion" in v.halt["touchpoint"] and REL in v.halt["touchpoint"]


def test_missing_statement_with_another_refusal_stays_a_refusal(repo) -> None:
    _put(repo, tshirt="S", route="spec-dispatch", mode="ceo", exit_criterion=None, status="draft")
    v = gate(repo, REL)
    assert v.halt["kind"] == "refusal" and "statement" not in v.halt["reason"]


CONCRETE_ROWS = [
    {"statement": "Add the thing", "writes": ["pkg/a.py", "pkg/tests/test_a.py"], "check": "pytest pkg/tests/test_a.py"},
    {"statement": "Document it", "writes": ["docs/a.md"], "check": "grep -q thing docs/a.md"},
]


class _FakeDocNew:
    """The baton mint's schema check refuses `acceptance_rows` until the vendored schema admits it."""

    class SizingMintRefused(Exception):
        pass

    @staticmethod
    def mint_baton_from_sizing(sizing_rel, repo_root, baton=None) -> dict[str, str]:
        return {"id": "baton-fixture", "path": "state/handoffs/baton-fixture.md"}


def _m_repo(repo, monkeypatch, **over) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    monkeypatch.setattr(ask_gate, "_load_doc_new", lambda: _FakeDocNew)
    _put(repo, tshirt="M", route="plan", accepted=ACCEPTED, **over)


def test_concrete_m_writes_the_minted_spine_and_returns_its_path(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _m_repo(repo, monkeypatch, acceptance_rows=CONCRETE_ROWS)
    v = gate(repo, REL)
    assert v.halt is None and v.arm == "m_plus"
    assert v.spine_plan == "docs/plans/2026-10/2026-10-01-gate.md"
    text = (repo / v.spine_plan).read_text(encoding="utf-8")
    assert "pytest pkg/tests/test_a.py" in text and "pkg/a.py" in text
    assert v.to_json()["spine_plan"] == v.spine_plan


def test_non_concrete_m_has_no_spine_plan(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _m_repo(repo, monkeypatch, acceptance_rows=[{"statement": "x", "writes": ["a.py"], "check": ""}])
    v = gate(repo, REL)
    assert v.halt is None and v.spine_plan is None and "spine_plan" not in v.to_json()
    assert not (repo / "docs" / "plans").exists()


def test_m_without_acceptance_rows_has_no_spine_plan(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _m_repo(repo, monkeypatch)
    assert gate(repo, REL).spine_plan is None


def test_existing_spine_is_returned_unchanged_never_overwritten(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _m_repo(repo, monkeypatch, acceptance_rows=CONCRETE_ROWS)
    path = repo / "docs" / "plans" / "2026-10" / "2026-10-01-gate.md"
    path.parent.mkdir(parents=True)
    path.write_text("edited by the reviewer\n", encoding="utf-8")
    v = gate(repo, REL)
    assert v.resume_plan is None
    assert v.halt["kind"] == "refusal" and "<unparseable>" in v.halt["reason"]
    assert path.read_text(encoding="utf-8") == "edited by the reviewer\n"


def test_existing_matching_spine_is_returned_unchanged(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _m_repo(repo, monkeypatch, acceptance_rows=CONCRETE_ROWS)
    first = gate(repo, REL)
    path = repo / first.spine_plan
    path.write_text(path.read_text(encoding="utf-8") + "\nreviewer note\n", encoding="utf-8")
    again = gate(repo, REL)
    assert again.halt is None and again.spine_plan == first.spine_plan
    assert path.read_text(encoding="utf-8").endswith("reviewer note\n")


def test_existing_spine_with_stale_rows_refuses_naming_the_rows(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _m_repo(repo, monkeypatch, acceptance_rows=CONCRETE_ROWS)
    path = repo / gate(repo, REL).spine_plan
    before = path.read_text(encoding="utf-8")
    _m_repo(repo, monkeypatch, acceptance_rows=[CONCRETE_ROWS[0], {**CONCRETE_ROWS[1], "check": "grep -q other docs/a.md"}])
    v = gate(repo, REL)
    assert v.arm is None and v.halt["kind"] == "refusal" and "M2" in v.halt["reason"]
    assert path.read_text(encoding="utf-8") == before


def test_existing_directory_write_refuses_instead_of_raising(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "pkg").mkdir()
    _m_repo(repo, monkeypatch, acceptance_rows=[{"statement": "x", "writes": ["pkg"], "check": "true"}])
    v = gate(repo, REL)
    assert v.arm is None and v.halt["kind"] == "refusal" and "pkg" in v.halt["reason"]
    assert not (repo / "docs" / "plans").exists()


def test_directory_check_resolves_against_the_gate_repo_root(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    # `coordinator_core` is a directory under the engine's own root, not under the tmp repo.
    _m_repo(repo, monkeypatch, acceptance_rows=[{"statement": "x", "writes": ["coordinator_core"], "check": "true"}])
    v = gate(repo, REL)
    assert v.halt is None and v.spine_plan


def test_resume_plan_beats_a_concrete_sizing(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _m_repo(repo, monkeypatch, acceptance_rows=CONCRETE_ROWS, plan="docs/plans/other.md")
    other = repo / "docs" / "plans" / "other.md"
    other.parent.mkdir(parents=True)
    other.write_text(
        "---\nrun_id: f\n---\n\n## Tasks\n\n```yaml plan-tasks\n- id: A1\n  title: One\n"
        "  disposition: open\n  writes:\n    - some/one.py\n```\n",
        encoding="utf-8",
    )
    v = gate(repo, REL)
    assert v.resume_plan == "docs/plans/other.md" and v.spine_plan is None
    assert not (repo / "docs" / "plans" / "2026-10" / "2026-10-01-gate.md").exists()


@pytest.mark.parametrize("tshirt,route", [("XS", "dispatch"), ("S", "spec-dispatch")])
def test_xs_and_s_never_set_spine_plan(repo, tshirt, route) -> None:
    _put(repo, tshirt=tshirt, route=route, accepted=ACCEPTED, acceptance_rows=CONCRETE_ROWS)
    v = gate(repo, REL, writes=["a.py"] if tshirt == "XS" else ())
    assert v.halt is None and v.spine_plan is None


_CENSUS_INTENT = "Classify the land_run results in 28 cells of L-XXL and write one report file."
_RESEARCH = {"class": "corpus", "targets": [{"source": "repo", "ref": "x"}]}


def test_bounded_single_write_research_sizing_routes_to_the_execute_arm(repo) -> None:
    _put(repo, tshirt="XS", route="dispatch", accepted=ACCEPTED, acceptance_rows=CONCRETE_ROWS,
         intent=_CENSUS_INTENT, research=_RESEARCH)
    v = gate(repo, REL, writes=["runs/census.md"])
    assert v.halt is None and v.arm == "xs"


_SPLIT_RESEARCH = {"value_class": "scouts", "appetite": "small", "sources": ["web"], "questions": ["why?"]}


def _assert_split(v) -> None:
    assert v.arm is None and v.halt["kind"] == "research"
    r, b = v.halt["split"]["research"], v.halt["split"]["build"]
    assert (r["status"], b["status"]) == ("ready", "after") and b["after"] == [r["run_id"]]


def test_unbounded_research_sizing_with_a_write_splits(repo) -> None:
    (repo / ".git").mkdir()
    _put(repo, tshirt="XS", route="dispatch", accepted=ACCEPTED, acceptance_rows=CONCRETE_ROWS,
         intent="Survey how other tools handle retries.", research=_SPLIT_RESEARCH)
    _assert_split(gate(repo, REL, writes=["runs/census.md"]))


def test_bounded_research_sizing_with_two_writes_splits(repo) -> None:
    (repo / ".git").mkdir()
    _put(repo, tshirt="XS", route="dispatch", accepted=ACCEPTED, acceptance_rows=CONCRETE_ROWS,
         intent=_CENSUS_INTENT, research=_SPLIT_RESEARCH)
    _assert_split(gate(repo, REL, writes=["runs/a.md", "runs/b.md"]))


def _orphan(monkeypatch, handler) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate, orphan_adopt as oa

    monkeypatch.setattr(ask_gate, "_newest_run_binding", lambda root, rel, skip: "ask-20261029T010101-aaaaaa")
    monkeypatch.setattr(
        oa, "orphan_verdict",
        lambda root, run_id, sid: {"orphaned": True, "recorded_session": "dead", "stage": "plan"},
    )
    monkeypatch.setattr(oa, "_handler", handler)


def test_orphan_pending_is_adopted_in_run_and_the_fire_goes_on(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    adopted = []
    _orphan(monkeypatch, lambda params, root=None: adopted.append(params["run_id"]) or {"ok": True})
    _put(repo, tshirt="S", route="spec-dispatch", accepted=ACCEPTED, acceptance_rows=CONCRETE_ROWS)
    v = gate(repo, REL)
    assert adopted == ["ask-20261029T010101-aaaaaa"] and v.halt is None


def test_orphan_pending_halts_without_a_blind_second_adopt_when_the_adopt_fails(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    _orphan(monkeypatch, lambda params, root=None: calls.append(1) or {"ok": False, "reason": "no-session"})
    _put(repo, tshirt="S", route="spec-dispatch", accepted=ACCEPTED, acceptance_rows=CONCRETE_ROWS)
    v = gate(repo, REL)
    assert len(calls) == 1 and v.halt["kind"] == "orphan_pending"
    assert v.halt["orphan_run"] == "ask-20261029T010101-aaaaaa" and "no-session" in v.halt["reason"]


def test_held_sizing_lock_that_frees_inside_the_wait_is_not_a_refusal(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    held = iter(["locked by 42", None])
    monkeypatch.setattr(ask_gate, "_held_lock_refusal", lambda root, target: next(held))
    assert ask_gate._clear_held_lock(repo, repo / REL) is None


def test_held_sizing_lock_that_never_frees_is_the_refusal(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    monkeypatch.setattr(ask_gate, "_held_lock_refusal", lambda root, target: "locked by 42")
    v = ask_gate._clear_held_lock(repo, repo / REL)
    assert v.halt == {"kind": "refusal", "reason": "locked by 42"}


def test_a_refusal_naming_a_sizing_defect_keeps_kind_reason_and_extras(repo) -> None:
    """No engine repair exists for a defect in the sizing's own fields: the bounded tries end in the same halt."""
    from coordinator_core.ops.dispatch_emit import ask_gate

    v = ask_gate._refuse("status: draft", design_route={"x": 1})
    assert v.arm is None and v.halt == {"kind": "refusal", "reason": "status: draft", "design_route": {"x": 1}}


def test_resume_reuses_every_open_sibling_row_of_a_split_ledger_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.dispatch_emit import ask_gate
    from coordinator_core.ops.dispatch_emit import ledger_remaining_paths as lrp
    from coordinator_core.ops import plan_tasks_render

    plan = tmp_path / "docs/plans/p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("x", encoding="utf-8")
    spine = [
        {"id": "LR1", "register_rows": ["LR1"], "disposition": "open"},
        {"id": "LR1-2", "register_rows": ["LR1"], "disposition": "open"},
        {"id": "LR1-3", "register_rows": ["LR1"], "disposition": "done"},
        {"id": "L9", "register_rows": ["OTHER"], "disposition": "open"},
    ]
    monkeypatch.setattr(
        plan_tasks_render, "load_rows", lambda _t: SimpleNamespace(status=LocateStatus.LOCATED, rows=spine)
    )
    monkeypatch.setattr(lrp, "plan_rows_serving", lambda *_a, **_k: [])
    out = ask_gate._derive_resume_rows(tmp_path, "docs/plans/p.md", {"blocking": ["LR1"]})
    assert out == ["LR1", "LR1-2"]


_UP_RUN = "warp-2026-10-01-gate-20261027T142436-989a2d"


def _fire(repo) -> dict:
    from coordinator_core.ops.dispatch_emit import ask_gate

    _put(repo, tshirt="S", route="spec-dispatch")
    return ask_gate._handler({"sizing_path": REL, "run_id": _UP_RUN, "writes": ["o1"]}, repo)


def _base(repo: Path) -> Path:
    """A per-test directory beside the repo for the origin and its clones (`repo.parent` is shared)."""
    base = repo.parent / f"{repo.name}-base"
    base.mkdir(exist_ok=True)
    return base


def _upstream_world(repo: Path):
    from coordinator_core.ops.dispatch_emit.tests import test_upstream_behind as ub

    ub.git(repo, "init", "-q")
    ub.commit(repo, "seed")
    return ub, ub.give_upstream(repo, _base(repo))


def _land_ref_refusal(out: dict) -> str:
    reason = (out.get("halt") or {}).get("reason", "")
    return reason if reason.startswith("land ref ") else ""


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_fire_accepts_local_work_on_a_diverged_land_ref(repo) -> None:
    ub, origin = _upstream_world(repo)
    (repo / "o1").write_text("local clash\n", encoding="utf-8", newline="\n")
    ub.git(repo, "add", "o1")
    ub.git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "local-1")
    ub.origin_advances(repo, origin, _base(repo), "o1")
    ub.origin_advances(repo, origin, _base(repo), "o2")
    head = ub.git(repo, "rev-parse", "HEAD")

    out = _fire(repo)

    assert out.get("halt") is None, out
    assert (repo / "o1").read_text(encoding="utf-8") == "local clash\n"
    assert not (repo / "o2").exists()
    assert ub.git(repo, "rev-parse", "HEAD") == head


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_fire_fast_forwards_a_land_ref_behind_its_upstream_with_no_unique_commits(repo) -> None:
    ub, origin = _upstream_world(repo)
    ub.origin_advances(repo, origin, _base(repo), "o1")
    tip = ub.git(repo, "rev-parse", "refs/remotes/origin/" + ub.git(repo, "branch", "--show-current"))

    out = _fire(repo)

    assert _land_ref_refusal(out) == "", out
    assert ub.git(repo, "rev-parse", "HEAD") == tip


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("has_upstream", [True, False])
def test_fire_with_an_up_to_date_or_untracked_land_ref_does_not_touch_head(repo, has_upstream) -> None:
    from coordinator_core.ops.dispatch_emit.tests import test_upstream_behind as ub

    if has_upstream:
        ub, _origin = _upstream_world(repo)
    else:
        ub.git(repo, "init", "-q")
        ub.commit(repo, "seed")
    head = ub.git(repo, "rev-parse", "HEAD")

    out = _fire(repo)

    assert _land_ref_refusal(out) == "", out
    assert ub.git(repo, "rev-parse", "HEAD") == head


def test_peer_review_is_a_coordination_route_that_waits_for_a_reply_and_message_does_not() -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    assert ask_gate._coordination_route({}, {"delivery_route": "peer-review"}) == "peer-review"
    assert "peer-review" in ask_gate.REVIEW_ROUTES
    assert "message" not in ask_gate.REVIEW_ROUTES
    assert ask_gate.REVIEW_ROUTES <= ask_gate.COORDINATION_ROUTES
    assert ask_gate._coordination_route({}, {"delivery_route": "repo-write"}) is None
    assert ask_gate.RECIPIENT_STATES == ("delivered", "held", "refused", "unregistered")
