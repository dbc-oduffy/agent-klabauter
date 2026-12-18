"""dispatch.ask_gate record kind design_approval: halt, record, refire stages the planned rows."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone

import pytest
import yaml

from coordinator_core import ipc
from coordinator_core.canvas_harvest import record as harvest_record
from coordinator_core.group_em import human_entry
from coordinator_core.ops import canvas_harvest
from coordinator_core.ops.dispatch_emit import design_route
from coordinator_core.ops.dispatch_emit.ask_gate import _handler
from coordinator_core.ops.dispatch_emit.ask_stage import AskStageError, _handler as stage_handler, stage
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import repo as _bare_repo

pytestmark = pytest.mark.complete

BOARD_URL = "https://claude.ai/artifact/fixture-canvas-001"
PLAN_REL = "docs/plans/2026-10-16-canvas-fixture.md"
HARVEST = "docs/design/canvas-fixture/harvest/harvest.json"
PM_RULING = "Approved. Ship the canvas."
RULING_REF = "chat 2026-10-16 23:40"
RECORD = {"kind": "design_approval", "board_url": BOARD_URL, "pm_ruling": PM_RULING, "ruling_ref": RULING_REF}
SESSION = "canvas-replay"

PLAN = f"""---
deliverable_id: dlv-fixture-abc123
sizing_object: {REL}
---
# Canvas fixture plan

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  change_kind: code-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
```
"""

BLOCK = {"route": "canvas", "authority": "PM", "board_url": None, "approval": None}


@pytest.fixture
def repo(_bare_repo, monkeypatch):
    (_bare_repo / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    monkeypatch.setattr(human_entry, "transcript_paths", lambda sid: [_bare_repo / "read.jsonl"] if sid == SESSION else [])
    monkeypatch.setitem(ipc._REGISTRY, "canvas.harvest", canvas_harvest._handler)
    monkeypatch.setitem(ipc._REGISTRY, "dispatch.ask_gate", _handler)
    monkeypatch.setitem(ipc._REGISTRY, "dispatch.ask_stage", stage_handler)
    return _bare_repo


def _read_board(
    repo, *, version="v1", comment_at="2026-12-17T12:00:00Z", comment="Review comment",
    observed_at=None, url=BOARD_URL, frame_text=None, append=False, sidechain=False,
):
    frame_path = "project/board.html"
    frame = (frame_text or f"<html>{version}</html>").encode()
    (repo / "board.html").write_bytes(frame)
    board = {"url": url, "ver": version}
    rows = []
    for tool, inputs, payload in (
        ("list_files", {}, {"file_list": {**board, "files": [{"path": frame_path}]}}),
        ("read_file", {"path": frame_path}, {"file_read": {
            **board, "path": frame_path, "saved_to": "board.html", "sha256": hashlib.sha256(frame).hexdigest(),
        }}),
        ("read_all_comments", {}, {"threads": [{
            "id": "thread-1", "comments": [{"text": comment, "created_at": comment_at}],
        }]}),
    ):
        rows.extend((
            {"message": {"content": [{
                "type": "tool_use", "name": f"mcp__claude-artifacts__{tool}", "id": f"toolu_{tool}",
                "input": {"url": url, **inputs},
            }]}},
            {"message": {"content": [{
                "type": "tool_result", "tool_use_id": f"toolu_{tool}", "content": "result",
            }]}, "toolUseResult": payload, "sessionId": SESSION,
             "timestamp": observed_at or "2000-01-01T00:00:00Z"},
        ))
    with (repo / "read.jsonl").open("a" if append else "w", encoding="utf-8") as transcript:
        transcript.writelines(json.dumps({**row, "isSidechain": sidechain}) + "\n" for row in rows)


def _rpc(repo, method, params):
    reply = asyncio.run(ipc.dispatch_message({
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params, "_origin_worktree": str(repo),
    }))
    assert "result" in reply, reply
    return reply["result"]


def _harvest(repo, url=BOARD_URL):
    result = _rpc(repo, "canvas.harvest", {"mode": "harvest", "url": url, "out": str((repo / HARVEST).parent)})
    assert result["ok"], result


def _planned(repo, block=BLOCK, harvested: bool = True) -> None:  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch", name="canvas-fixture", design_route=block, plan=PLAN_REL)
    (repo / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (repo / "pkg").mkdir(exist_ok=True)
    (repo / PLAN_REL).write_text(PLAN, encoding="utf-8", newline="\n")
    _read_board(repo)
    if harvested:
        _harvest(repo)


def _call(repo, record=None, **extra):  # noqa: F811
    params = {"sizing_path": REL, "writes": ["pkg/a.py"], **extra}
    if record is not None:
        params["record"] = record
    return _rpc(repo, "dispatch.ask_gate", params)


def _block(repo):  # noqa: F811
    return yaml.safe_load((repo / REL).read_text(encoding="utf-8"))["design_route"]


def test_halt_record_refire_stages_the_planned_rows(repo) -> None:  # noqa: F811
    _planned(repo)
    with pytest.raises(AskStageError) as err:
        stage(repo, run_id="canvas-a", plan_rel=PLAN_REL)
    assert str(err.value).startswith(design_route.STAGE_REFUSAL_PREFIX)

    reply = _call(repo, record=RECORD)
    assert reply["recorded"] == {"ok": True, "pm_ruling": PM_RULING, "ruling_ref": RULING_REF}
    assert reply["design_route"]["approved"] is True
    block = _block(repo)
    assert block["board_url"] == BOARD_URL
    assert block["approval"]["by"] == "pm" and block["approval"]["at"].endswith("Z")
    assert PM_RULING not in yaml.safe_dump(block) and "pm_ruling" not in block

    refire = _call(repo, run_id="canvas-b")
    assert refire["halt"] is None and refire["resume_plan"] == PLAN_REL
    assert refire["resume_rows"] == ["C1"]
    staged = _rpc(repo, "dispatch.ask_stage", {"run_id": "canvas-b", "plan_path": PLAN_REL, "writes": ["pkg/a.py"]})
    assert "manifest_handle" in staged, staged


def test_a_bare_string_block_is_upgraded_to_the_full_block(repo) -> None:  # noqa: F811
    _planned(repo, block="canvas")
    assert _call(repo, record=RECORD)["recorded"]["ok"] is True
    block = _block(repo)
    assert set(block) == {"route", "authority", "board_url", "approval"} and block["route"] == "canvas"


def test_next_action_names_the_record_shape_the_gate_accepts(repo) -> None:  # noqa: F811
    text = design_route.next_action(REL) + design_route.approval_touchpoint(REL)
    assert f"kind: {design_route.RECORD_KIND}" in text
    for name in ("board_url", "pm_ruling", "ruling_ref"):
        assert name in text
    from coordinator_core.ops.dispatch_emit.ask_gate import _record_refusal

    assert _record_refusal(RECORD) is None
    assert RECORD["kind"] == design_route.RECORD_KIND


@pytest.mark.parametrize("name", ["pm_ruling", "ruling_ref", "board_url"])
@pytest.mark.parametrize("empty", [True, False])
def test_missing_or_empty_testimony_is_refused_and_writes_nothing(repo, name, empty) -> None:  # noqa: F811
    _planned(repo)
    before = (repo / REL).read_bytes()
    record = {**RECORD, name: " "} if empty else {k: v for k, v in RECORD.items() if k != name}
    assert name in _call(repo, record=record)["error"]
    assert (repo / REL).read_bytes() == before


def test_a_record_carrying_apm_ruling_is_refused(repo) -> None:  # noqa: F811
    _planned(repo)
    before = (repo / REL).read_bytes()
    assert "apm_ruling" in _call(repo, record={**RECORD, "apm_ruling": "approved"})["error"]
    assert (repo / REL).read_bytes() == before


def _refused(repo, record: dict[str, str] = RECORD):  # noqa: F811
    before = (repo / REL).read_bytes()
    reply = _call(repo, record=record)
    assert reply["recorded"]["ok"] is False and reply["recorded"]["error"]
    assert "pm_ruling" not in reply["recorded"]
    assert (repo / REL).read_bytes() == before
    return reply["recorded"]["error"]


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/artifact/x",
        f"see {BOARD_URL} for the board",
        f"{BOARD_URL} trailing",
        "claude.ai/artifact/fixture-canvas-001",
    ],
)
def test_a_non_artifact_url_is_refused(repo, url) -> None:  # noqa: F811
    _planned(repo)
    assert "artifact" in _refused(repo, {**RECORD, "board_url": url})


@pytest.mark.parametrize("route", ["reviewer", "none"])
def test_a_non_canvas_route_is_refused(repo, route) -> None:  # noqa: F811
    _planned(repo, block={**BLOCK, "route": route})
    assert "canvas" in _refused(repo)


def test_an_absent_block_is_refused(repo) -> None:  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch", name="canvas-fixture")
    (repo / "pkg").mkdir(exist_ok=True)
    assert "design_route" in _refused(repo)


def test_an_already_approved_canvas_is_refused(repo) -> None:  # noqa: F811
    _planned(repo)
    assert _call(repo, record=RECORD)["recorded"]["ok"] is True
    assert "already approved" in _refused(repo)


def test_a_missing_harvest_is_refused(repo) -> None:  # noqa: F811
    _planned(repo, harvested=False)
    assert "harvest.json" in _refused(repo)


@pytest.mark.parametrize("new_read", [
    {"version": "v2"}, {"frame_text": "<html>Changed</html>"}, {"comment_at": "2026-12-17T12:15:00Z"},
    {"comment": "Edited without a new creation time"},
])
def test_approval_stays_blocked_until_current_evidence_is_published(repo, monkeypatch, new_read):
    _planned(repo)
    if "comment" in new_read:
        new_read = {**new_read, "observed_at": datetime.now(timezone.utc).isoformat()}
    _read_board(repo, append=True, **new_read)
    assert "stale" in _refused(repo)
    replace_bytes = harvest_record.replace_bytes
    observed = []

    def pause_at_publication(path, data):
        if path != repo / HARVEST:
            return replace_bytes(path, data)
        assert "stale" in _refused(repo)
        assert _block(repo)["approval"] is None
        written = replace_bytes(path, data)
        assert _block(repo)["approval"] is None
        observed.append(_call(repo, record=RECORD)["recorded"]["ok"])
        return written

    monkeypatch.setattr(harvest_record, "replace_bytes", pause_at_publication)
    _harvest(repo)
    assert observed == [True]
    assert _block(repo)["board_url"] == BOARD_URL
    assert _block(repo)["approval"]["by"] == "pm"
    assert [r.id for r in stage(repo, run_id="canvas-current", plan_rel=PLAN_REL).rows] == ["C1"]


@pytest.mark.parametrize("content", ["{}", "{bad json", " " * (256 * 1024 + 1)],
                         ids=["missing-fields", "broken-json", "over-limit"])
def test_malformed_manifest_is_refused(repo, content):
    _planned(repo)
    (repo / HARVEST).write_text(content, encoding="utf-8")
    assert "harvest.json" in _refused(repo)


def test_unrelated_harvest_is_refused(repo):
    _planned(repo, harvested=False)
    other_url = "https://claude.ai/artifact/other"
    _read_board(repo, url=other_url)
    _harvest(repo, other_url)
    assert "board" in _refused(repo)


@pytest.mark.parametrize("unrelated_read", [{"url": "https://claude.ai/artifact/other"}, {"sidechain": True}])
def test_matching_manifest_without_current_session_read_is_refused(repo, unrelated_read):
    _planned(repo)
    _read_board(repo, **unrelated_read)
    assert "main-loop" in _refused(repo)


PAD = json.dumps({"type": "user", "message": {"content": "x" * (17 * 1024 * 1024)}}) + "\n"


def test_a_transcript_over_the_old_cap_with_reads_before_the_tail_is_recorded(repo):  # noqa: F811
    _planned(repo)
    with (repo / "read.jsonl").open("a", encoding="utf-8") as transcript:
        transcript.write(PAD)
    assert _call(repo, record=RECORD)["recorded"]["ok"] is True
    assert _block(repo)["approval"]["by"] == "pm"


def test_a_transcript_over_the_old_cap_with_reads_in_the_tail_is_recorded(repo):  # noqa: F811
    _planned(repo)
    reads = (repo / "read.jsonl").read_text(encoding="utf-8")
    (repo / "read.jsonl").write_text(PAD + reads, encoding="utf-8")
    assert _call(repo, record=RECORD)["recorded"]["ok"] is True


def test_a_large_transcript_still_refuses_stale_evidence(repo):  # noqa: F811
    _planned(repo)
    with (repo / "read.jsonl").open("a", encoding="utf-8") as transcript:
        transcript.write(PAD)
    _read_board(repo, append=True, version="v2")
    assert "stale" in _refused(repo)
