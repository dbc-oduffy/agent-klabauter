"""A plan whose only blocker is an EM-owed row answers `em_owed` from the gate and the stage, with a discharge call `plan.tasks.mutate` accepts."""

from __future__ import annotations

import asyncio
import shlex

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, reply_sidecar
from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.ops.dispatch_emit.ask_stage import _handler as stage_handler
from coordinator_core.ops.dispatch_emit.em_owed_halt import owed_handover
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_nothing_executable_prefire import _GATED
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.plan_tasks_mutate import _handler as mutate_handler

pytestmark = pytest.mark.complete

_EM = "  performer: em\n"
_AFTER_E1 = "  depends_on:\n    - chunk: E1\n      gate_kind: output-consumption-runtime\n"


def _spine(repo, rows) -> None:  # noqa: F811
    """`rows` is `[(id, disposition, extra yaml), ...]`; ids starting `C` are code rows, the rest write a doc."""
    body = ""
    for i, disposition, extra in rows:
        path = f"pkg/{i}.py" if i.startswith("C") else f"docs/x/{i}.md"
        body += (
            f"- id: {i}\n  title: T{i}\n  disposition: {disposition}\n  change_kind: code-edit\n  surface: {path}\n"
            f"  writes:\n    - {path}\n{extra}"
        )
    plan = repo / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(f"---\ntitle: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n", encoding="utf-8", newline="\n")


def _git_repo(repo):  # noqa: F811
    if (repo / ".git").exists():
        return repo
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "t@example.com"], repo)
    _git(["config", "user.name", "t"], repo)
    _git(["add", "."], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    return repo


def _halt(repo, rows):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _spine(repo, rows)
    verdict = gate(repo, REL)
    assert verdict.arm is None and verdict.halt["kind"] == "nothing-executable", verdict.halt
    return verdict.halt


def _stage(repo, rows):  # noqa: F811
    _spine(repo, rows)
    _git_repo(repo)
    write_run_scripts(repo, "r1")
    reply = stage_handler({"run_id": "r1", "plan_path": PLAN_REL}, repo_root=repo)
    assert "error" in reply, reply
    return reply


def _params(call: str) -> dict:
    """The JSON argument of a printed `coordinator-invoke plan.tasks.mutate '<json>'` call."""
    import json

    words = shlex.split(call)
    assert words[:2] == ["coordinator-invoke", "plan.tasks.mutate"], call
    return json.loads(words[2])


def _accepted(repo, call: str, **fill) -> dict:  # noqa: F811
    _git_repo(repo)
    params = {**_params(call), **fill}
    result = asyncio.run(mutate_handler(params, repo_root=repo / ".git"))
    assert result["exit_code"] == 0, (result, params)
    return result


def test_e1_only_gate_halt_names_row_plan_and_em_discharge(repo):  # noqa: F811
    em = _halt(repo, [("E1", "open", _EM)])["em_owed"]
    assert em["plan"] == PLAN_REL and em["waiting"] == []
    (row,) = em["rows"]
    assert row["id"] == "E1"
    params = _params(row["discharge"])
    assert params["verb"] == "em-discharge" and params["id"] == "E1" and params["plan_path"] == PLAN_REL
    _accepted(repo, row["discharge"], text="did it")


def test_e1_only_stage_refusal_carries_the_same_field(repo):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    reply = _stage(repo, [("E1", "open", _EM)])
    gate_em = _halt(repo, [("E1", "open", _EM)])["em_owed"]
    assert reply["em_owed"] == gate_em
    assert reply["owed_em_ids"] == ["E1"] and reply["owed_plan"] == PLAN_REL
    _accepted(repo, reply["em_owed"]["rows"][0]["discharge"], text="did it")


def test_code_row_behind_e1_waits_and_names_no_command(repo):  # noqa: F811
    for em in (
        _halt(repo, [("E1", "open", _EM), ("C1", "open", _AFTER_E1)])["em_owed"],
        _stage_em(repo, [("E1", "open", _EM), ("C1", "open", _AFTER_E1)]),
    ):
        assert [r["id"] for r in em["rows"]] == ["E1"]
        assert em["waiting"] == ["C1"]
        assert "C1" not in str(em["rows"])


def _stage_em(repo, rows):  # noqa: F811
    return _stage(repo, rows)["em_owed"]


def test_em_row_behind_another_em_row_waits(repo):  # noqa: F811
    em = _halt(repo, [("E1", "open", _EM), ("E2", "open", _EM + _AFTER_E1)])["em_owed"]
    assert [r["id"] for r in em["rows"]] == ["E1"]
    assert em["waiting"] == ["E2"]


def test_an_externally_gated_row_beside_e1_carries_no_field(repo):  # noqa: F811
    halt = _halt(repo, [("E1", "open", _EM), ("G1", "open", _GATED)])
    assert "em_owed" not in halt
    assert "em_owed" not in _stage(repo, [("E1", "open", _EM), ("G1", "open", _GATED)])


def test_operator_row_prints_a_resolve_call(repo):  # noqa: F811
    em = _halt(repo, [("E1", "open", "  execution_mode: operator\n")])["em_owed"]
    call = em["rows"][0]["discharge"]
    assert _params(call)["verb"] == "resolve" and _params(call)["disposition"] == "coded"
    _git_repo(repo)
    (repo / "docs" / "x").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "x" / "E1.md").write_text("done\n", encoding="utf-8", newline="\n")
    _git(["add", "docs/x/E1.md"], repo)
    _git(["commit", "-q", "-m", "operator work"], repo)
    _accepted(repo, call, disposition_ref=_git(["rev-parse", "HEAD"], repo).strip())


def test_memo_send_row_prints_the_memo_close_route(repo):  # noqa: F811
    from coordinator_core.ops.dispatch_emit.spine_read import memo_close_route

    raw = {"id": "E1", "kind": "memo-send", "surface": "x"}
    em = owed_handover(PLAN_REL, [{"id": "E1", "reason": "memo-send", "detail": "d"}], {"E1": raw})
    assert em["rows"][0]["discharge"].startswith(memo_close_route("E1", None).split("`")[0])
    assert "em-discharge" not in em["rows"][0]["discharge"]


def test_other_owed_row_carries_commit_and_evidence(repo):  # noqa: F811
    _spine(repo, [("E1", "open", "")])
    _git_repo(repo)
    exclusion = [{"id": "E1", "reason": "walk-blocked-hosted", "detail": "needs a host"}]
    em = owed_handover(PLAN_REL, exclusion, {"E1": {"id": "E1", "change_kind": "code-edit"}})
    row = em["rows"][0]
    assert row["detail"] == "needs a host"
    params = _params(row["discharge"])
    assert params["verb"] == "em-discharge" and params["commit"] == "<sha>" and params["evidence"] == "<proof>"
    sha = _git(["rev-parse", "HEAD"], repo).strip()
    _accepted(repo, row["discharge"], text="did it", commit=sha, evidence="ran the check")


@pytest.mark.parametrize(
    "exclusions",
    [
        [],
        [{"id": "C1", "reason": "withheld_by_owed_dependency", "detail": ""}],
        [{"id": "E1", "reason": "em-performed"}, {"id": "G1", "reason": "external_gate"}],
        [{"id": "E1", "reason": "em-performed", "predecessors_unsatisfied": True}],
    ],
)
def test_helper_refuses_without_a_root_or_with_another_reason(exclusions):
    assert owed_handover(PLAN_REL, exclusions, {}) is None


def test_composed_script_relays_the_field():
    from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
    from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

    script = compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", script_path="x.mjs", **REVIEW_KW,
    )
    assert "em_owed: (r.em_owed && typeof r.em_owed === 'object'" in script
    assert "em_owed: _stageOwedEm?.em_owed ?? null" in script
    assert "...(_manifest?.em_owed ? { em_owed: _manifest.em_owed } : {})" in script
    assert "em_owed" in ask_compose._MANIFEST_SCHEMA["properties"]
    assert "em_owed" in reply_sidecar.STAGE_REPLY_SCHEMA["properties"]


def test_sizing_only_stage_mints_e1_and_its_call_is_accepted(tmp_path):
    import yaml

    from coordinator_core.ops.dispatch_emit.tests._git_fixture import seed_repo
    from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_ledger_footprint import SIZING_REL, _repo

    root = seed_repo(tmp_path / "repo")
    _repo(root, "edit AGENTS.md")
    sizing = yaml.safe_load((root / SIZING_REL).read_text(encoding="utf-8"))
    sizing["requirement_register"]["rows"][0]["source_text"] = "edit AGENTS.md"
    (root / SIZING_REL).write_text(yaml.safe_dump(sizing), encoding="utf-8", newline="\n")
    (root / "AGENTS.md").write_text("x\n", encoding="utf-8", newline="\n")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "fixture"], root)
    write_run_scripts(root, "r1")
    reply = stage_handler({"run_id": "r1", "sizing_path": SIZING_REL, "writes": ["AGENTS.md"]}, repo_root=root)
    em = reply["em_owed"]
    assert [r["id"] for r in em["rows"]] == ["E1"] and em["plan"] == reply["owed_plan"]
    assert (root / em["plan"]).is_file()
    _accepted(root, em["rows"][0]["discharge"], text="edited it")
