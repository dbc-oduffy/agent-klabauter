"""Two PM-word register rows owed only by one after-publish em-performed row land the code open: the gate
passes, each row lists `owed-after-publish <id>`, and each becomes a Requirement-Open trailer."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import completion_receipt as cr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_run, own_edit_journal, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as tcl
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, RUN_DIR_ROOT, OwedRow, StageManifest
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

DLV = "dlv-alpha-aaaaaa"
RUN = "run1"
SIZING = "state/sizings/20260101-a.yaml"
PLAN = "docs/plans/p.md"
DETAIL = "publish, then run the live firing"
_REVIEWED = reviewed()
_SID = "11111111-2222-3333-4444-555555555555"
_OWED = (OwedRow(id="C5", reason="em-performed", detail=DETAIL),)


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _ledger():
    return rl.Ledger(
        (rl.Item("R1", "a", "pm", "t", "ask"), rl.Item("T27", "b", "pm", "t", "ask"), rl.Item("R2", "c", "pm", "t", "ask")),
        False,
    )


def _verdict(**owed):
    return {"items": [
        {"id": "R1", "status": "met", "wired": True},
        {"id": "T27", "status": "not_met", **owed},
        {"id": "R2", "status": "not_met", **owed},
    ]}


_SHAPES = [
    pytest.param({"owed_by": ["C5"]}, id="owed_by"),
    pytest.param({"withheld_by": "C5"}, id="withheld_by"),
    pytest.param({"remaining": ["C5: EM-performed live firing; the only undelivered part"]}, id="remaining"),
]


@pytest.mark.parametrize("owed", _SHAPES)
def test_gate_passes_two_rows_owed_by_one_after_publish_row(owed):
    verdict = _verdict(**owed)
    operator = rl.owed_rows(_OWED)
    result = tcl._land_em_blocked_rows(rl.judge(_ledger(), verdict, operator=operator), verdict, [], operator)
    assert result["pass"] is True and result["failures"] == []
    assert [o["reason"] for o in result["open"]] == ["owed-after-publish C5"] * 2
    assert [o["id"] for o in result["open"]] == ["T27", "R2"]
    assert tcl._requirement_trailers(result["open"]) == [
        "Requirement-Open: T27 owed-after-publish C5", "Requirement-Open: R2 owed-after-publish C5",
    ]


def test_a_row_owed_by_a_chunk_that_is_not_owed_still_fails():
    verdict = {"items": [
        {"id": "R1", "status": "met", "wired": True},
        {"id": "T27", "status": "not_met", "owed_by": ["C5"]},
        {"id": "R2", "status": "not_met", "owed_by": ["C9"]},
    ]}
    operator = rl.owed_rows(_OWED)
    result = tcl._land_em_blocked_rows(rl.judge(_ledger(), verdict, operator=operator), verdict, [], operator)
    assert result["pass"] is False
    assert [f["id"] for f in result["failures"]] == ["R2"]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
    _write(root, "README.md", "seed\n")
    _write(
        root, SIZING,
        "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship a.py\n"
        "- turn: 2\n  text: and prove it live\n- turn: 3\n  text: and measure the box slot\n",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _write(
        root, PLAN,
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\nprime_exit_criterion:\n"
        "  statement: done\n  falsifier:\n    how: pytest t.py::test_x -q\n    expected_when_true: passes\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n  body: |\n    b\n"
        "- id: C5\n  title: live firing\n  performer: em\n  disposition: open\n  body: |\n    live check\n```\n",
    )
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",)),), deliverable_id=DLV, plan_path=PLAN)
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", owed=_OWED,
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, "run.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{RUN}/manifest.json\n")
    _write(root, "a.py", "a\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    own_edit_journal.append(record_dir(root, RUN), "a.py", "write", "", "a\n")
    rl.bind(root, RUN, SIZING)
    monkeypatch.setattr(cr, "_actual_loe", lambda r, s: "S")
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    return root


@pytest.mark.parametrize("handler", [land_run._handler, terminal_commit._handler], ids=["land_run", "terminal_commit"])
@pytest.mark.parametrize("owed", _SHAPES)
def test_terminal_commit_lands_two_rows_owed_by_one_after_publish_row(repo, handler, owed):
    ids = [i.id for i in rl.read_ledger(repo, repo / RUN_DIR_ROOT / RUN).items]
    assert len(ids) == 3, ids
    verdict = {"items": [
        {"id": ids[0], "status": "met", "wired": True, "evidence": "a.py"},
        *({"id": i, "status": "not_met", **owed} for i in ids[1:]),
    ]}
    params = {
        "script_path": "run.mjs", "incomplete_chunks": ["C5"], "inline_review": _REVIEWED,
        "session_id": _SID, "ledger_verdict": verdict,
    }
    out = handler(params, repo_root=repo / ".git")
    assert out["committed"] is True, out
    assert out.get("refused") != "ledger-unmet"
    trailers = _git(repo, "log", "-1", "--format=%(trailers:key=Requirement-Open,valueonly)", out["sha"]).split("\n")
    assert [t for t in trailers if t.strip()] == [f"{i} owed-after-publish C5" for i in ids[1:]]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("owner, evidence, hint", [
    (["C5"], False, False), (["C9"], False, False), (["C5"], True, False), (["C9"], True, False),
    (None, True, False), (None, False, False), ("C9", True, False), ("C5", True, False),
    ("C5", False, False), ("C9", False, False), (False, True, False), (0, True, False),
    (["C6"], True, False), (["C7"], True, False), (["C8"], True, False), (["C10"], True, False),
    (["C9"], False, True), (["C9"], True, True), (["C9", "C5"], False, True),
    (["C9", "C5"], True, True), (["C5", None], True, True), (None, True, True), ([], True, True),
])
def test_emitted_owed_verdict_reaches_landing(repo, monkeypatch, owner, evidence, hint):
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text
    from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_commit_pending_e2e import (
        _project_terminal_verdict, _run,
    )

    literal_script_text(monkeypatch)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    ids = [i.id for i in rl.read_ledger(repo, repo / RUN_DIR_ROOT / RUN).items]
    assert len(ids) == 3
    owners = _OWED
    gated = ()
    reasons = {"C6": "operator", "C7": "live-measure", "C8": "memo-send"}
    if isinstance(owner, list) and len(owner) == 1 and owner[0] in (*reasons, "C10"):
        from coordinator_core.ops.dispatch_emit.ask_contract import GatedRow

        manifest_path = f"{RUN_DIR_ROOT}/{RUN}/manifest.json"
        manifest = json.loads((repo / manifest_path).read_text(encoding="utf-8"))
        if owner[0] == "C10":
            gated = ("C10",)
            manifest["gated"] = [GatedRow("C10", "external_gate", "external").to_json()]
        else:
            owners = (*owners, OwedRow(id=owner[0], reason=reasons[owner[0]], detail="run it"))
            manifest["owed"] = [row.to_json() for row in owners]
        _write(repo, manifest_path, json.dumps(manifest))
    pending = {"status": "not_met", "essential": True, "wired": False}
    if evidence:
        pending["evidence"] = "em cell outstanding"
    if owner is not None:
        pending["owed_by"] = owner
    if hint:
        pending["remaining"] = ["owed after publish C5"]
    items = [
        {"id": ids[0], "status": "met", "wired": True, "evidence": "a.py"},
        *({"id": i, **pending} for i in ids[1:]),
    ]
    (emitted,) = _run(
        [{"items": items, "conflicts": []}], in_run_commit=False,
        owed=tuple(row.to_json() for row in owners), gated=gated,
        test_result={"status": "pass", "tests_run": 1, "sidecar_path": "tests.md"},
    )
    # An invalid owner halts before commit; exercise the same projection on the returned ledger
    # to check the terminal gate also refuses it even if a caller bypasses the composed halt.
    projection = emitted["next_action"].get("params") or _project_terminal_verdict(emitted["ledger"]["items"])
    params = {
        "script_path": "run.mjs", "incomplete_chunks": ["C5"], "inline_review": _REVIEWED,
        "session_id": _SID, "ledger_verdict": projection["ledger_verdict"],
    }
    forwarded = params["ledger_verdict"]["items"][1:]
    assert len(forwarded) == 2
    expected_owner = ["C5"] if hint and owner in (None, "", []) else owner
    if expected_owner in (None, "", []):
        assert all("owed_by" not in row for row in forwarded)
    else:
        assert all(row["owed_by"] == expected_owner and row["status"] == "not_met" for row in forwarded)
    if evidence:
        assert all(row["evidence"] == pending["evidence"] for row in forwarded)
    before = _git(repo, "rev-parse", "HEAD")
    handler = terminal_commit._handler if emitted["halted_by"] is None else land_run._handler
    out = handler(params, repo_root=repo / ".git")
    if (expected_owner not in (None, "", [], ["C5"], ["C6"], ["C10"])) or (expected_owner in (None, "", []) and not evidence):
        assert out["committed"] is False and out["refused"] == "ledger-unmet", out
        assert _git(repo, "rev-parse", "HEAD") == before
        if expected_owner in (["C7"], ["C8"]):
            assert emitted["halted_by"] is None, emitted
            assert expected_owner[0] in out["error"], out
        return
    assert out["committed"] is True, out
    trailers = _git(repo, "log", "-1", "--format=%(trailers:key=Requirement-Open,valueonly)", out["sha"])
    labels = {"C5": "owed-after-publish C5", "C6": "awaiting_operator C6", "C10": "owed-external C10"}
    expected = [f"{i} {labels[expected_owner[0]]}" for i in ids[1:]] if expected_owner else []
    assert [t for t in trailers.splitlines() if t.strip()] == expected


@pytest.mark.parametrize("owner", [["C5"], ["C9"], "C9", "C5", False, 0])
@pytest.mark.parametrize("status", ["met", "not_met"])
def test_halted_terminal_commit_recovers_owed_verdict(repo, owner, status):
    ids = [i.id for i in rl.read_ledger(repo, repo / RUN_DIR_ROOT / RUN).items]
    items = [
        {"id": ids[0], "status": "met", "wired": True, "met_by": "a.py"},
        *({"id": i, "status": status, "owed_by": owner} for i in ids[1:]),
    ]
    script = f"scratch/warp/{RUN}.workflow.mjs"
    _write(repo, script, (repo / "run.mjs").read_text(encoding="utf-8"))
    failing = ["test_base.py::test_existing"]
    digest = {
        "run_id": RUN, "incomplete": ["C5"], "ledger": {"items": items},
        "halted_by": {"halted": "review_blocked", "blocker": "failing_test", "failing": failing},
        "review": {
            "wave": _REVIEWED["wave_reviews"], "prep": None, "delivery": None,
            "reverify": {"status_before": "fail", "status_after": "fail",
                         "failing": failing, "pre_existing": failing},
        },
        "next_action": {"kind": "revise_and_refire", "params": {"run_id": RUN}},
    }
    path = repo / "task-output.json"
    _write(repo, path.name, json.dumps(digest))
    before = _git(repo, "rev-parse", "HEAD")
    out = terminal_commit._handler({"task_output_path": str(path)},
                                   repo_root=repo / ".git")
    if owner == ["C5"]:
        assert out["committed"] is True, out
        trailers = _git(repo, "log", "-1", "--format=%(trailers:key=Requirement-Open,valueonly)", out["sha"])
        assert [t for t in trailers.splitlines() if t.strip()] == [f"{i} owed-after-publish C5" for i in ids[1:]]
        assert _git(repo, "show", "HEAD:a.py") == "a\n"
    else:
        assert out["committed"] is False and out["refused"] == "ledger-unmet", out
        assert _git(repo, "rev-parse", "HEAD") == before

@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("leg", ["remnant", "reopen"])
@pytest.mark.parametrize("prior,fresh,expected", [
    (["C9"], None, ["C9"]), (["C5"], None, ["C5"]), (None, None, None),
    (["C9"], ["C5"], ["C5"]), (["C5"], ["C9"], ["C9"]), ("C5", [], "C5"),
])
def test_replacement_verdict_keeps_explicit_owner_through_landing(repo, monkeypatch, leg, prior, fresh, expected):
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_ledger_recovery_loop as loop
    from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text
    from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_commit_pending_e2e import _project_terminal_verdict

    literal_script_text(monkeypatch)
    ids = [i.id for i in rl.read_ledger(repo, repo / RUN_DIR_ROOT / RUN).items]
    done = [{"id": i, "status": "met", "wired": True, "evidence": "a.py"} for i in ids]
    pending = dict(loop._ORPHAN, id=ids[0])
    if prior is not None:
        pending["owed_by"] = prior
    replacement = dict(done[0])
    if fresh is not None:
        replacement["owed_by"] = fresh
    items = [pending, *done[1:]]
    manifest = dict(loop._DISK, owed=[o.to_json() for o in _OWED],
                    rows=[dict(loop._ROWS[0], register_rows=ids)])
    if leg == "remnant":
        items[1] = dict(loop._ORPHAN, id=ids[1])
        fix = {"status": "DONE", "paths": ["pkg/a.py"], "reason": "completed"}
        replies = {"remnant-reverify": {"items": [done[2], replacement, done[1]]},
                   **loop._snap(fix, "pkg/a.py", cid="remnant")}
    else:
        replies = {"reopen": {"items": [replacement]}}
    with monkeypatch.context() as mp:
        out = loop._run(loop._script(mp, manifest), items=items, manifest=manifest, replies=replies)
    if leg == "remnant":
        assert "remnant-reverify" in loop._labels(out)
    else:
        assert loop._labels(out).count("verify") == 2
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    verdict = _project_terminal_verdict(out["result"]["ledger"]["items"])["ledger_verdict"]
    params = {"script_path": "run.mjs", "incomplete_chunks": ["C5"], "inline_review": _REVIEWED,
              "session_id": _SID, "ledger_verdict": verdict}
    before = _git(repo, "rev-parse", "HEAD")
    result = land_run._handler(params, repo_root=repo / ".git")
    if expected not in (None, ["C5"]):
        assert not result["committed"] and result["refused"] == "ledger-unmet", result
        assert _git(repo, "rev-parse", "HEAD") == before
    else:
        assert result["committed"], result
        trailers = _git(repo, "log", "-1", "--format=%(trailers:key=Requirement-Open,valueonly)", result["sha"])
        assert trailers.strip() == (f"{ids[0]} owed-after-publish C5" if expected else "")
    by_id = {i["id"]: i for i in verdict["items"]}
    assert by_id[ids[0]].get("owed_by") == expected
    assert by_id[ids[0]]["status"] == ("not_met" if expected else "met")
    assert all("owed_by" not in by_id[i] for i in ids[1:])
