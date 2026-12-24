"""canvas.harvest handler: params validation, refusals, one real dispatch."""

from __future__ import annotations

from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.testing import git_setup

import asyncio
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

import coordinator_core.ops.canvas_harvest as op
from coordinator_core import ipc
from coordinator_core.canvas_harvest import api, model
from coordinator_core.session import claimed_write, touch_record
from coordinator_core.win_portability import no_console_passthrough_kwargs

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

URL = "https://claude.ai/artifact/abc"


def _call(params, repo_root=None):
    return op._handler(params, repo_root=repo_root)


def _ok_params(**extra):
    return {"mode": "harvest", "url": URL, "out": "rec", **extra}


def test_unknown_mode_is_a_params_refusal():
    r = _call({"mode": "bogus", "url": URL, "out": "x"}, repo_root="/r")
    assert r["ok"] is False and r["reason"] == op.BAD_PARAMS


@pytest.mark.parametrize("missing", ["url", "out"])
def test_missing_required_param(missing):
    params = _ok_params()
    del params[missing]
    r = _call(params, repo_root="/r")
    assert r["ok"] is False and r["reason"] == op.BAD_PARAMS


def test_relative_out_without_repo_root_is_refused():
    r = _call(_ok_params())
    assert r["ok"] is False and r["reason"] == op.BAD_PARAMS


def test_relative_out_resolves_against_repo_root(monkeypatch, tmp_path):
    seen = {}

    def fake(url, out_dir, **kw):
        seen["out"] = out_dir
        seen["kw"] = kw
        return model.RecordWrite(written=(Path(out_dir) / "harvest.json",), deleted=())

    monkeypatch.setattr(api, "harvest", fake)
    r = _call(_ok_params(session_id="s1", transcript="t.jsonl"), repo_root=str(tmp_path))
    assert seen["out"] == tmp_path / "rec"
    assert seen["kw"] == {"session_id": "s1", "transcript": "t.jsonl", "reader": False}
    assert r["ok"] is True and r["wrote"] == [str(tmp_path / "rec" / "harvest.json")]


def test_probe_mode_calls_probe(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "probe", lambda url, out, **kw: model.RecordWrite(written=(Path(out) / "p",), deleted=()))
    monkeypatch.setattr(api, "harvest", lambda *a, **k: pytest.fail("harvest called"))
    r = _call({"mode": "probe", "url": URL, "out": str(tmp_path)})
    assert r["ok"] is True and r["wrote"] == [str(tmp_path / "p")]


def test_harvest_error_is_ok_false_with_its_reason(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise model.HarvestError(model.NO_TRANSCRIPT, "none")

    monkeypatch.setattr(api, "harvest", boom)
    r = _call(_ok_params(), repo_root=str(tmp_path))
    assert r["ok"] is False and r["reason"] == model.NO_TRANSCRIPT and r["detail"] == "none"
    assert r["wrote"] == []


def test_deleted_is_passed_through(monkeypatch, tmp_path):
    gone = tmp_path / "old.json"
    monkeypatch.setattr(api, "harvest", lambda *a, **k: model.RecordWrite(written=(), deleted=(gone,)))
    r = _call(_ok_params(), repo_root=str(tmp_path))
    assert r["deleted"] == [str(gone)]


def test_reader_dispatch_needs_only_url_and_never_probes(monkeypatch):
    monkeypatch.setattr(api, "probe", lambda *a, **k: pytest.fail("probe called"))
    monkeypatch.setattr(api, "harvest", lambda *a, **k: pytest.fail("harvest called"))
    r = _call({"mode": "reader-dispatch", "url": "https://claude.ai/artifact/LvATpzxR9vvEBxJsy84rjx"})
    assert r["ok"] is True and r["wrote"] == [] and r["deleted"] == []
    assert r["dispatch"]["description"] == "canvas-reader LvATpzxR9vvEBxJsy84rjx"


def test_reader_dispatch_non_canvas_url_is_bad_params():
    r = _call({"mode": "reader-dispatch", "url": "https://example.com/x"})
    assert r["ok"] is False and r["reason"] == op.BAD_PARAMS


def test_reader_without_transcript_is_bad_params(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "harvest", lambda *a, **k: pytest.fail("harvest called"))
    r = _call(_ok_params(reader=True), repo_root=str(tmp_path))
    assert r["ok"] is False and r["reason"] == op.BAD_PARAMS


def test_non_bool_reader_is_bad_params(tmp_path):
    r = _call(_ok_params(reader="yes", transcript="t"), repo_root=str(tmp_path))
    assert r["ok"] is False and r["reason"] == op.BAD_PARAMS


def test_reader_with_probe_is_bad_params(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "probe", lambda *a, **k: pytest.fail("probe called"))
    r = _call({"mode": "probe", "url": URL, "out": "o", "reader": True, "transcript": "t"}, repo_root=str(tmp_path))
    assert r["ok"] is False and r["reason"] == op.BAD_PARAMS


def test_reader_is_forwarded_to_harvest(monkeypatch, tmp_path):
    seen = {}

    def fake(url, out_dir, **kw):
        seen.update(kw)
        return model.RecordWrite(written=(), deleted=())

    monkeypatch.setattr(api, "harvest", fake)
    r = _call(_ok_params(reader=True, transcript="t.jsonl"), repo_root=str(tmp_path))
    assert r["ok"] is True and seen["reader"] is True


def _git_repo(path):
    kw = no_console_passthrough_kwargs()
    git_setup.run(["git", "init", "-q"], cwd=path, check=True, **kw)
    git_setup.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True, **kw)
    git_setup.run(["git", "config", "user.name", "t"], cwd=path, check=True, **kw)
    (path / "README.md").write_text("x")
    git_setup.run(["git", "add", "."], cwd=path, check=True, **kw)
    git_setup.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True, **kw)


def test_real_dispatch_claims_every_file_past_the_default_cap(monkeypatch, tmp_path):
    _git_repo(tmp_path)
    n = 24
    assert n <= model.MAX_RECORD_FILES
    monkeypatch.setenv("CLAUDE_SESSION_ID", "sid-canvas")
    for var in ("CLAUDE_CODE_SESSION_ID", "COORDINATOR_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)

    def fake(url, out_dir, **kw):
        paths = []
        for i in range(n):
            paths.append(claimed_write.replace_bytes(Path(out_dir) / f"f{i}.bin", b"x"))
        return model.RecordWrite(written=tuple(paths), deleted=())

    monkeypatch.setattr(api, "harvest", fake)
    saved = ipc._REGISTRY.get("canvas.harvest")
    ipc._REGISTRY["canvas.harvest"] = op._handler
    try:
        msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "canvas.harvest",
            "params": _ok_params(),
            "_origin_worktree": str(tmp_path),
        }
        d = asyncio.run(ipc.dispatch_message(msg))
    finally:
        if saved is None:
            ipc._REGISTRY.pop("canvas.harvest", None)
        else:
            ipc._REGISTRY["canvas.harvest"] = saved
    assert "error" not in d
    assert d["result"]["ok"] is True and len(d["result"]["wrote"]) == n
    assert ipc._SCOPE_TOUCH_PATHS_KEY not in d["result"]
    log = session_dir_for(tmp_path / ".git", "sid-canvas") /"touch-record.jsonl"
    events = [touch_record.decode_line(x) for x in touch_record.iter_complete_lines(log.read_bytes())]
    assert len(events) == n


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("complete", ""),
        ("missing-file", model.FRAMES_READ_INCOMPLETE),
        ("unrelated-board", model.NO_MAIN_LOOP_READ),
        ("failed", model.READ_ERROR_UNCLASSIFIED),
        ("unmatched", model.NO_MAIN_LOOP_READ),
        ("sidechain", model.NO_MAIN_LOOP_READ),
        ("foreign-provider", model.NO_MAIN_LOOP_READ),
        ("write-tool", model.NO_MAIN_LOOP_READ),
    ],
)
def test_registered_harvest_of_mcp_transcript(monkeypatch, tmp_path, case, reason):
    frame = b"<html>Board</html>"
    sha256 = hashlib.sha256(frame).hexdigest()
    (tmp_path / "board.html").write_bytes(frame)
    path = "project/board.html"
    url = "https://claude.ai/artifact/other" if case == "unrelated-board" else URL
    files = [{"path": path}]
    if case == "missing-file":
        files.append({"path": "project/unread.html"})
    prefix = "mcp__other-provider__" if case == "foreign-provider" else "mcp__claude-artifacts__"
    transcript = tmp_path / "read.jsonl"
    rows = []
    for tool, inputs, payload in (
        ("list_files", {}, {"file_list": {"url": url, "ver": "v1", "files": files}}),
        (
            "read_file",
            {"path": path},
            {"file_read": {"url": url, "ver": "v1", "path": path, "saved_to": "board.html", "sha256": sha256}},
        ),
        ("read_all_comments", {}, {"threads": []}),
    ):
        tid = f"toolu_{tool}"
        name = "publish_files" if case == "write-tool" else tool
        rows.append({
            "isSidechain": case == "sidechain",
            "message": {"content": [{"type": "tool_use", "name": prefix + name, "id": tid,
                                     "input": {"url": url, **inputs}}]},
        })
        rows.append({
            "isSidechain": case == "sidechain",
            "message": {"content": [{
                "type": "tool_result", "tool_use_id": tid + "_other" if case == "unmatched" else tid,
                "is_error": case == "failed", "content": [{"type": "text", "text": "result"}],
            }]},
            "toolUseResult": payload,
        })
    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    out = tmp_path / "harvest"
    monkeypatch.setitem(ipc._REGISTRY, "canvas.harvest", op._handler)
    envelope = asyncio.run(ipc.dispatch_message({
        "jsonrpc": "2.0", "id": 1, "method": "canvas.harvest",
        "params": _ok_params(out=str(out), transcript=str(transcript), session_id="mcp-replay"),
        "_origin_worktree": str(tmp_path),
    }))
    result = envelope["result"]
    manifest = out / "harvest.json"
    assert result["reason"] == reason
    assert result["ok"] is (case == "complete")
    if case == "complete":
        record = json.loads(manifest.read_text(encoding="utf-8"))
        assert record["artifact"]["id"] == "abc"
        assert record["harvest"]["version"] == "v1"
        assert record["harvest"]["thread_ids"] == []
        assert record["harvest"]["frames"] == [{"path": path, "sha256": sha256}]
        assert (out / "frames" / path).read_bytes() == frame
    else:
        assert not manifest.exists()
