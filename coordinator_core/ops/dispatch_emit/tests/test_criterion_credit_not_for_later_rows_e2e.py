"""A met criterion verdict does not credit a row that arrived after it, through both landing ops."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_run, terminal_commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    StageManifest,
    record_dir,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.session import core as session_core
from coordinator_core.session import scope as session_scope
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SELF = "5e1f0000-0000-4000-8000-0000000000e2"
RUN = "ask-20261223T000000-e2e2e2"
SIZING = "state/sizings/2026-12-23-later-rows.yaml"
PLAN = "docs/plans/later-rows.md"
DLV = "dlv-later-rows-aaaaaa"
SCRIPT = "run.mjs"
PRODUCTS = {"X1": "pkg/a.py", "X2": "pkg/b.py"}
OPS = ["dispatch.terminal_commit", "dispatch.land_run"]


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _plan_text(rows: list[tuple[str, str]]) -> str:
    spine = "".join(
        f"- id: {chunk}\n  title: t\n  register_rows: [{row}]\n  disposition: open\n  body: |\n    b\n"
        for chunk, row in rows
    )
    return (
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\n---\n\n"
        f"## Tasks\n\n```yaml plan-tasks\n{spine}```\n"
    )


def _author(root: Path, rel: str, text: str) -> None:
    """Write `rel` with the session's write record, which a landing needs to credit the path."""
    _write(root, rel, text)
    session_scope.touch(SELF, rel, cwd=str(root))
    touch_record.append_event(
        touch_record.sink_path(session_dir_for(root / ".git", SELF)),
        session_id=SELF, agent_id=None, verb="T", path=rel,
        content_hash=touch_record.compute_content_hash(root / rel), kind="w",
    )


def _met(item_id: str) -> dict:
    return {"id": item_id, "status": "met", "wired": True, "met_by": [PRODUCTS["X1"]]}


def build_case(
    root: Path, *, row_kind: str = "revision", marker: str = "basis", arrivals: bool = True, own_item: bool = False,
) -> dict:
    """Write a repo at `root` (empty or absent) whose run judged R1 and the criterion, then took R2,
    and return the landing params (no `run_id`). `row_kind` is `revision` or `pm` (a `pm_verbatims`
    row); `marker` is `basis` (the verify read's), `none` or `1`; `arrivals=False` drops the recorded
    arrival; `own_item` puts R2's own met item in the verdict."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    for key, value in (
        ("user.email", "t@example.com"), ("user.name", "t"),
        ("commit.gpgsign", "false"), ("core.autocrlf", "false"),
    ):
        _git(root, "config", key, value)
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
    _write(
        root, SIZING,
        "schema: sizing-object\nintent: Test intent.\nestimate:\n  tshirt: M\n  provisional: true\n"
        "route: plan\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship it\n",
    )
    _write(root, PLAN, _plan_text([("X1", "R1")]))
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    base = _git(root, "rev-parse", "HEAD")
    session_core.init(SELF, cwd=str(root))

    rl.start(root, RUN)
    rl.bind(root, RUN, SIZING)
    dir_ = record_dir(root, RUN)
    live = [item.id for item in rl.read_ledger(root, dir_).items]
    read = rl._late_rows_handler({"run_id": RUN, "verify_read": True, "served": live}, repo_root=root)
    assert live == ["R1"] and read.get("late_rows") == [], (live, read)

    revision = {"run_id": RUN, "verbatim": "also cover the later ask"}
    if row_kind == "pm":
        revision.update(origin="pm", turn={"session": SELF, "ts": "2026-12-23T00:00:00Z"})
    added = rl._handler(revision, repo_root=root)
    assert added.get("item") == "R2", added

    marker_path = dir_ / rl.VERIFY_READ_MARKER
    if marker == "none":
        marker_path.unlink()
    elif marker == "1":
        marker_path.write_bytes(b"1\n")
    if not arrivals:
        (dir_ / rl.ROW_ARRIVALS_FILE).unlink(missing_ok=True)

    _write(root, PLAN, _plan_text([("X1", "R1"), ("X2", "R2")]))
    chunks = []
    for chunk, product in PRODUCTS.items():
        report = f"reports/{chunk}.md"
        _author(root, product, f"{chunk} = 1\n")
        _write(root, report, f"DONE: {chunk}\n")
        chunks.append(ChunkCommit(id=chunk, title="t", paths=(product,), report=report))
    marker_rel = f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt"
    request = CommitRequest(chunks=tuple(chunks), deliverable_id=DLV, plan_path=PLAN)
    _write(root, marker_rel, render_marker(request) + "\n")
    _write(root, f"scratch/warp/{RUN}/run-base", base + "\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(), review_code_paths=(),
        marker_path=marker_rel,
    )
    _write(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, SCRIPT, f"// emitted\n{ASK_MANIFEST_MARKER}{RECORD_DIR_ROOT}/{RUN}/manifest.json\n")

    items = [_met("R1"), _met(rl.CRITERION_ITEM_ID)]
    if own_item:
        items.append(_met("R2"))
    return {
        "script_path": SCRIPT,
        "session_id": SELF,
        "incomplete_chunks": [],
        "inline_review": {**reviewed(), "prep": {"run_base_sha": base}},
        "ledger_verdict": {"items": items},
    }


def _land(op: str, root: Path, params: dict) -> dict:
    handler = terminal_commit._handler if op == "dispatch.terminal_commit" else land_run._handler
    return handler(params, repo_root=root / ".git")


def _named(reply: dict) -> list:
    return [*(reply.get("judgeable_ids") or []), *(f["id"] for f in reply.get("ledger_failures") or [])]


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    return tmp_path / "repo"


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize(
    "case",
    [{}, {"row_kind": "pm"}, {"marker": "none"}, {"marker": "1"}],
    ids=["revision", "pm_verbatims", "no-marker", "old-marker"],
)
def test_a_row_that_came_after_the_verdict_is_refused(op, case, root):
    params = build_case(root, **case)
    head = _git(root, "rev-parse", "HEAD")

    reply = _land(op, root, params)

    assert reply.get("refused") in ("ledger-row-judgeable", "ledger-unmet"), reply
    assert "R2" in _named(reply), reply
    assert not reply.get("committed"), reply
    assert _git(root, "rev-parse", "HEAD") == head


def _assert_judgeable(reply: dict, root: Path, head: str, item_id: str) -> None:
    assert reply.get("refused") == "ledger-row-judgeable", reply
    assert item_id in reply["judgeable_ids"], reply
    assert rl.judge_call(record_dir(root, RUN), RUN, root, SIZING) in reply["error"], reply
    assert not reply.get("committed"), reply
    assert _git(root, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("marker", ["none", "1"])
def test_a_late_pm_row_with_no_basis_and_no_recorded_arrival_is_refused(op, marker, root):
    params = build_case(root, row_kind="pm", marker=marker, arrivals=False)
    head = _git(root, "rev-parse", "HEAD")

    _assert_judgeable(_land(op, root, params), root, head, "R2")


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("marker", ["none", "1"])
def test_an_original_row_of_a_run_with_no_basis_lands_after_one_more_judgment(op, marker, root):
    params = build_case(root, marker=marker, own_item=True)
    full = params["ledger_verdict"]
    params["ledger_verdict"] = {"items": [i for i in full["items"] if i["id"] != "R1"]}
    head = _git(root, "rev-parse", "HEAD")

    _assert_judgeable(_land(op, root, params), root, head, "R1")

    params["ledger_verdict"] = full
    reply = _land(op, root, {**params, "run_id": RUN})

    assert reply.get("committed") is True, reply


@pytest.mark.parametrize("op", OPS)
def test_a_row_given_the_id_of_one_live_at_the_verify_read_is_refused(op, root):
    params = build_case(root, own_item=True)
    items = params["ledger_verdict"]["items"]
    params["ledger_verdict"] = {"items": [i for i in items if i["id"] != "R1"]}

    def reuse(rows):
        rows[0][rl.rr.ROW_TEXT] = "another run's requirement"
        return rows

    rl._mutate_register(root, SIZING, reuse)
    head = _git(root, "rev-parse", "HEAD")

    _assert_judgeable(_land(op, root, params), root, head, "R1")


@pytest.mark.parametrize("op", OPS)
def test_a_mapped_row_live_at_the_verify_read_is_credited(op, root):
    params = build_case(root, own_item=True)
    items = params["ledger_verdict"]["items"]
    params["ledger_verdict"] = {"items": [i for i in items if i["id"] != "R1"]}

    reply = _land(op, root, params)

    assert reply.get("committed") is True, reply


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("row_kind", ["revision", "pm"])
def test_the_later_rows_own_met_item_passes_the_ledger_gate(op, row_kind, root):
    params = build_case(root, row_kind=row_kind, own_item=True)

    reply = _land(op, root, params)

    assert reply.get("committed") is True, reply
