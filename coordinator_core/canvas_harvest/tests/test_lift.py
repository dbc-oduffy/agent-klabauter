"""Tests for canvas_harvest.lift over synthetic transcripts built under tmp_path."""

import json

import pytest

from coordinator_core.canvas_harvest import lift as lift_mod
from coordinator_core.canvas_harvest import model
from pathlib import Path

AID = "Qz7LmPx2NcVt9RkHdYw3Fe"
OTHER = "Zz0OtherArtifactId0000"
URL = f"https://claude.ai/artifact/{AID}"


class T:
    def __init__(self, tmp_path, name: str = "t.jsonl") -> None:
        self.path = tmp_path / name
        self.n = 0
        self.lines = []

    def _add(self, obj) -> None:
        self.lines.append(json.dumps(obj))

    def call(self, name, inp, tid, side: bool = False) -> None:
        self.n += 1
        self._add({
            "type": "assistant", "isSidechain": side, "sessionId": "sess-1",
            "timestamp": f"2026-10-13T10:00:{self.n:02d}Z",
            "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]},
        })

    def result(self, tid, payload, text: str = "rendered", error: bool = False, side: bool = False) -> None:
        self.n += 1
        block = {"type": "tool_result", "tool_use_id": tid, "content": text}
        if error:
            block["is_error"] = True
        self._add({
            "type": "user", "isSidechain": side, "sessionId": "sess-1",
            "timestamp": f"2026-10-13T10:00:{self.n:02d}Z",
            "message": {"content": [block]}, "toolUseResult": payload,
        })

    def write(self, torn=None):
        body = "\n".join(self.lines) + "\n"
        data = body.encode("utf-8")
        if torn is not None:
            data += torn.encode("utf-8")
        self.path.write_bytes(data)
        return self.path


def frame(path):
    return {"path": path, "saved_to": f"frames/{path}", "sha256": "ab" * 32}


def files_read(ver: str = "v1", paths=("project/index.html",), url=URL):
    return {"files_read": {"url": url, "title": "Doc", "ver": ver, "files": [frame(p) for p in paths],
                           "type": {"url": "", "title": "plain"}}}


def file_list(ver: str = "v1", paths=("project/index.html",), kind: str = "dashboard"):
    return {"file_list": {"url": URL, "ver": ver, "files": [{"path": p} for p in paths],
                          "type": {"url": "", "title": kind}}}


def thread(tid):
    return {"id": tid, "comments": [{"id": tid + "c", "created_at": "2026-10-01T00:00:00Z", "text": "body " + tid}]}


def read_artifact(t, tid: str = "r1", **kw) -> None:
    t.call("Artifact", {"action": "read", "url": URL, "paths": ["index.html"]}, tid)
    t.result(tid, files_read(**kw))


def test_whole_read(tmp_path: Path) -> None:
    t = T(tmp_path)
    read_artifact(t, paths=("project/index.html", "project/b.html"))
    t.call("ArtifactComments", {"action": "read", "artifact_id": AID}, "c1")
    t.result("c1", {"threads": [thread("t1"), thread("t2")]}, text="THREADS")
    got = lift_mod.lift([t.write()], AID)
    assert [f.path for f in got.artifact_read.frames] == ["project/index.html", "project/b.html"]
    assert got.artifact_read.version == "v1" and got.artifact_read.type == "plain"
    assert got.artifact_read.url == URL and got.artifact_read.read_at == "2026-10-13T10:00:02Z"
    assert model.thread_ids(got.comments.threads) == ["t1", "t2"]
    assert got.comments.rendered_text == "THREADS"
    assert got.comments.read_at == "2026-10-13T10:00:04Z"
    assert got.version.version == "v1" and got.error is None
    assert got.transcript_dir == tmp_path and got.session_id == "sess-1"


def test_file_read_and_listing_type(tmp_path: Path) -> None:
    t = T(tmp_path)
    t.call("Artifact", {"action": "list", "url": URL}, "l1")
    t.result("l1", file_list(paths=("project/index.html",)))
    t.call("Artifact", {"action": "read", "url": URL, "path": "project/index.html"}, "r1")
    t.result("r1", {"file_read": {**frame("project/index.html"), "url": URL, "title": "Doc", "ver": "v1"}})
    got = lift_mod.lift([t.write()], AID)
    assert got.artifact_read.type == "dashboard"
    assert [f.path for f in got.artifact_read.frames] == ["project/index.html"]


def test_unread_runtime_files_do_not_make_listing_incomplete(tmp_path: Path) -> None:
    t = T(tmp_path)
    read_artifact(t, paths=("project/index.html", "app.js", "reference/x.md"))
    t.call("Artifact", {"action": "list", "url": URL}, "l1")
    t.result("l1", file_list(paths=("project/index.html", "app.js", "SKILL.md", "index.html")))
    got = lift_mod.lift([t.write()], AID)
    assert [f.path for f in got.artifact_read.frames] == ["project/index.html"]


def test_unread_project_file_still_incomplete_beside_runtime_files(tmp_path: Path) -> None:
    t = T(tmp_path)
    read_artifact(t, paths=("app.js",))
    t.call("Artifact", {"action": "list", "url": URL}, "l1")
    t.result("l1", file_list(paths=("app.js", "project/a.html")))
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t.write()], AID)
    assert err.value.reason == model.FRAMES_READ_INCOMPLETE


def test_listing_not_covered_is_incomplete(tmp_path: Path) -> None:
    t = T(tmp_path)
    read_artifact(t)
    t.call("Artifact", {"action": "list", "url": URL}, "l1")
    t.result("l1", file_list(paths=("project/index.html", "project/missing.html")))
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t.write()], AID)
    assert err.value.reason == model.FRAMES_READ_INCOMPLETE


def _listing_and_comments(t, comments: bool = True) -> None:
    t.call("Artifact", {"action": "list", "url": URL}, "l1")
    t.result("l1", file_list(paths=("project/a.html", "project/b.html")))
    if comments:
        t.call("ArtifactComments", {"action": "read", "artifact_id": AID}, "c1")
        t.result("c1", {"threads": [thread("t1")]}, text="THREADS")


def test_listing_without_frame_reads_lifts_version_and_comments_when_frames_not_required(tmp_path: Path) -> None:
    t = T(tmp_path)
    _listing_and_comments(t)
    path = t.write()
    got = lift_mod.lift([path], AID, require_frames=False)
    assert got.version.version == "v1" and got.artifact_read is None
    assert model.thread_ids(got.comments.threads) == ["t1"]
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([path], AID)
    assert err.value.reason == model.FRAMES_READ_INCOMPLETE


def test_frames_not_required_still_refuses_incomplete_comments(tmp_path: Path) -> None:
    t = T(tmp_path)
    _listing_and_comments(t, comments=False)
    t.call("ArtifactComments", {"action": "read", "artifact_id": AID}, "c1")
    t.result("c1", {"threads": [thread("t1")], "cursor": "CUR1"})
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t.write()], AID, require_frames=False)
    assert err.value.reason == model.COMMENTS_READ_INCOMPLETE


def test_api_probe_lifts_without_frames_and_harvest_requires_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.canvas_harvest import api

    seen = []

    def spy(transcripts, artifact_id, **kw):
        seen.append(kw)
        raise model.HarvestError(model.NO_MAIN_LOOP_READ, "stop")

    monkeypatch.setattr(lift_mod, "lift", spy)
    t = T(tmp_path)
    _listing_and_comments(t)
    for call in (
        lambda: api.probe(URL, tmp_path / "out", session_id="sess-1", transcript=str(t.write())),
        lambda: api.harvest(URL, tmp_path / "out", session_id="sess-1", transcript=str(t.write())),
    ):
        with pytest.raises(model.HarvestError):
            call()
    assert seen[0].get("require_frames") is False
    assert seen[1].get("require_frames", True) is True


def test_api_probe_hands_stamp_the_version_and_comments_of_a_frameless_transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.canvas_harvest import api, probe_stamp

    seen = []

    def fake_stamp(lifted, out_dir, session_id, now, *, artifact_id=None) -> Path:
        seen.append(lifted)
        return tmp_path / "harvest.json"

    monkeypatch.setattr(probe_stamp, "stamp_probe", fake_stamp)
    t = T(tmp_path)
    _listing_and_comments(t)
    api.probe(URL, tmp_path / "out", session_id="sess-1", transcript=str(t.write()))
    assert seen[0].version.version == "v1" and model.thread_ids(seen[0].comments.threads) == ["t1"]


def test_newer_version_drops_older_reads(tmp_path: Path) -> None:
    t = T(tmp_path)
    read_artifact(t, ver="v1")
    t.call("Artifact", {"action": "list", "url": URL}, "l1")
    t.result("l1", file_list(ver="v2", paths=("project/index.html",)))
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t.write()], AID)
    assert err.value.reason == model.FRAMES_READ_INCOMPLETE


def test_cursor_chain_of_two_pages(tmp_path: Path) -> None:
    t = T(tmp_path)
    t.call("ArtifactComments", {"action": "read", "url": URL}, "c1")
    t.result("c1", {"threads": [thread("t1")], "cursor": "CUR1"}, text="P1")
    t.call("ArtifactComments", {"action": "read", "url": URL, "cursor": "CUR1"}, "c2")
    t.result("c2", {"threads": [thread("t2")]}, text="P2")
    got = lift_mod.lift([t.write()], AID)
    assert model.thread_ids(got.comments.threads) == ["t1", "t2"]
    assert got.comments.rendered_text == "P1\nP2"
    assert got.artifact_read is None


def test_unterminated_chain(tmp_path: Path) -> None:
    t = T(tmp_path)
    t.call("ArtifactComments", {"action": "read", "url": URL}, "c1")
    t.result("c1", {"threads": [thread("t1")], "cursor": "CUR1"})
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t.write()], AID)
    assert err.value.reason == model.COMMENTS_READ_INCOMPLETE


def test_thread_id_read_is_not_whole(tmp_path: Path) -> None:
    t = T(tmp_path)
    t.call("ArtifactComments", {"action": "read", "url": URL, "thread_id": "t1"}, "c1")
    t.result("c1", {"threads": [thread("t1")], "thread_filter": "t1"})
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t.write()], AID)
    assert err.value.reason == model.COMMENTS_READ_INCOMPLETE


def test_thread_id_read_after_whole_read_is_ignored(tmp_path: Path) -> None:
    t = T(tmp_path)
    t.call("ArtifactComments", {"action": "read", "url": URL}, "c1")
    t.result("c1", {"threads": [thread("t1"), thread("t2")]}, text="WHOLE")
    t.call("ArtifactComments", {"action": "read", "url": URL, "thread_id": "t1"}, "c2")
    t.result("c2", {"threads": [thread("t1")], "thread_filter": "t1"}, text="ONE")
    got = lift_mod.lift([t.write()], AID)
    assert model.thread_ids(got.comments.threads) == ["t1", "t2"]
    assert got.comments.rendered_text == "WHOLE\nONE"


@pytest.mark.parametrize(
    "text,kind",
    [
        ("Error: artifact not found -- it may have been deleted", model.NOT_FOUND),
        ("Nothing was done. This needs a yes to: \"read\"", model.NEEDS_APPROVAL),
        ("Something else broke\nsecond line", None),
    ],
)
def test_error_result_kinds(tmp_path: Path, text, kind) -> None:
    t = T(tmp_path)
    read_artifact(t)
    t.call("ArtifactComments", {"action": "read", "artifact_id": AID}, "c1")
    t.result("c1", "Error: " + text, text=text, error=True)
    got = lift_mod.lift([t.write()], AID)
    assert got.error.kind == kind
    assert got.error.first_line == text.split("\n")[0]
    assert got.error.at == "2026-10-13T10:00:04Z"


def test_success_after_error_clears_it(tmp_path: Path) -> None:
    t = T(tmp_path)
    t.call("ArtifactComments", {"action": "read", "artifact_id": AID}, "c1")
    t.result("c1", "Error: artifact not found", text="artifact not found", error=True)
    read_artifact(t)
    assert lift_mod.lift([t.write()], AID).error is None


def test_failed_write_is_skipped(tmp_path: Path) -> None:
    t = T(tmp_path)
    read_artifact(t)
    t.call("Artifact", {"action": "write", "artifact_id": AID, "files": []}, "w1")
    t.result("w1", "Error: nope", text="You haven't viewed the latest version", error=True)
    assert lift_mod.lift([t.write()], AID).error is None


def test_second_artifact_ignored(tmp_path: Path) -> None:
    t = T(tmp_path)
    t.call("Artifact", {"action": "read", "url": f"https://claude.ai/artifact/{OTHER}", "paths": ["x"]}, "r9")
    t.result("r9", files_read(ver="v9", url=f"https://claude.ai/artifact/{OTHER}"))
    read_artifact(t)
    got = lift_mod.lift([t.write()], AID)
    assert got.version.version == "v1"
    t2 = T(tmp_path, "u.jsonl")
    t2.call("ArtifactComments", {"action": "read", "artifact_id": OTHER}, "c9")
    t2.result("c9", "Error: artifact not found", text="artifact not found", error=True)
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t2.write()], AID)
    assert err.value.reason == model.NO_MAIN_LOOP_READ


def test_sidechain_ignored(tmp_path: Path) -> None:
    t = T(tmp_path)
    t.call("Artifact", {"action": "read", "url": URL, "paths": ["index.html"]}, "r1", side=True)
    t.result("r1", files_read(), side=True)
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t.write()], AID)
    assert err.value.reason == model.NO_MAIN_LOOP_READ


def test_binding_by_url_artifact_id_and_result_url(tmp_path: Path) -> None:
    t = T(tmp_path)
    t.call("ArtifactComments", {"action": "read", "artifact_id": AID}, "c1")
    t.result("c1", {"threads": [thread("a")]})
    t.call("ArtifactComments", {"action": "read", "url": URL}, "c2")
    t.result("c2", {"threads": [thread("b")]})
    got = lift_mod.lift([t.write()], AID)
    assert model.thread_ids(got.comments.threads) == ["b"]
    t2 = T(tmp_path, "u.jsonl")
    t2.call("Artifact", {"action": "read", "paths": ["index.html"]}, "r1")
    t2.result("r1", files_read())
    assert lift_mod.lift([t2.write()], AID).artifact_read.version == "v1"


def test_no_call_at_all(tmp_path: Path) -> None:
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([p], AID)
    assert err.value.reason == model.NO_MAIN_LOOP_READ


def test_no_transcript(tmp_path: Path) -> None:
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([tmp_path / "absent.jsonl"], AID)
    assert err.value.reason == model.NO_TRANSCRIPT


def test_torn_final_line_skipped(tmp_path: Path) -> None:
    t = T(tmp_path)
    read_artifact(t)
    torn = '{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "ArtifactComments"'
    got = lift_mod.lift([t.write(torn=torn)], AID)
    assert got.artifact_read.version == "v1" and got.comments is None


def side_call(t, agent, name, inp, tid) -> None:
    t.n += 1
    t._add({
        "type": "assistant", "isSidechain": True, "agentId": agent, "sessionId": "sess-1",
        "timestamp": f"2026-10-13T10:00:{t.n:02d}Z",
        "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]},
    })


def side_result(t, agent, tid, payload, text: str = "rendered") -> None:
    t.n += 1
    t._add({
        "type": "user", "isSidechain": True, "agentId": agent, "sessionId": "sess-1",
        "timestamp": f"2026-10-13T10:00:{t.n:02d}Z",
        "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]},
        "toolUseResult": payload,
    })


def test_named_reader_sidechain_lifts(tmp_path: Path) -> None:
    t = T(tmp_path)
    side_call(t, "aX", "Artifact", {"action": "read", "url": URL, "paths": ["index.html"]}, "r1")
    side_result(t, "aX", "r1", files_read())
    got = lift_mod.lift([t.write()], AID, reader_agent_id="aX")
    assert [f.path for f in got.artifact_read.frames] == ["project/index.html"]


def test_other_sidechain_ignored_beside_named_reader(tmp_path: Path) -> None:
    t = T(tmp_path)
    side_call(t, "aY", "Artifact", {"action": "read", "url": URL, "paths": ["b.html"]}, "r0")
    side_result(t, "aY", "r0", files_read(paths=("project/other.html",)))
    side_call(t, "aX", "Artifact", {"action": "read", "url": URL, "paths": ["index.html"]}, "r1")
    side_result(t, "aX", "r1", files_read())
    got = lift_mod.lift([t.write()], AID, reader_agent_id="aX")
    assert [f.path for f in got.artifact_read.frames] == ["project/index.html"]


def test_default_none_over_all_sidechain_refuses(tmp_path: Path) -> None:
    t = T(tmp_path)
    side_call(t, "aX", "Artifact", {"action": "read", "url": URL, "paths": ["index.html"]}, "r1")
    side_result(t, "aX", "r1", files_read())
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t.write()], AID)
    assert err.value.reason == model.NO_MAIN_LOOP_READ


def test_named_reader_cursor_chain_and_toolsearch(tmp_path: Path) -> None:
    t = T(tmp_path)
    side_call(t, "aX", "ToolSearch", {"query": "select:Artifact"}, "ts1")
    side_call(t, "aX", "ArtifactComments", {"action": "read", "url": URL}, "c1")
    side_result(t, "aX", "c1", {"threads": [thread("t1")], "cursor": "CUR1"}, text="P1")
    side_call(t, "aX", "ToolSearch", {"query": "again Artifact"}, "ts2")
    side_call(t, "aX", "ArtifactComments", {"action": "read", "url": URL, "cursor": "CUR1"}, "c2")
    side_result(t, "aX", "c2", {"threads": [thread("t2")]}, text="P2")
    got = lift_mod.lift([t.write()], AID, reader_agent_id="aX")
    assert model.thread_ids(got.comments.threads) == ["t1", "t2"]


def test_named_reader_absent_refuses_whole(tmp_path: Path) -> None:
    t = T(tmp_path)
    side_call(t, "aY", "Artifact", {"action": "read", "url": URL, "paths": ["index.html"]}, "r1")
    side_result(t, "aY", "r1", files_read())
    with pytest.raises(model.HarvestError) as err:
        lift_mod.lift([t.write()], AID, reader_agent_id="aX")
    assert err.value.reason == model.NO_MAIN_LOOP_READ


def test_named_reader_relative_saved_to_resolves_in_transcript_dir(tmp_path: Path) -> None:
    sub = tmp_path / "subagents"
    sub.mkdir()
    t = T(sub, "agent-aX.jsonl")
    side_call(t, "aX", "Artifact", {"action": "read", "url": URL, "paths": ["index.html"]}, "r1")
    side_result(t, "aX", "r1", files_read())
    got = lift_mod.lift([t.write()], AID, reader_agent_id="aX")
    assert got.transcript_dir == sub
    assert [f.path for f in got.artifact_read.frames] == ["project/index.html"]


def test_harvest_refuses_a_read_that_belongs_to_a_different_session(tmp_path: Path) -> None:
    from coordinator_core.canvas_harvest import api

    t = T(tmp_path)
    read_artifact(t)
    t.call("ArtifactComments", {"action": "read", "artifact_id": AID}, "c1")
    t.result("c1", {"threads": [thread("t1")]})
    with pytest.raises(model.HarvestError) as err:
        api.harvest(URL, tmp_path / "out", session_id="a-foreign-session", transcript=str(t.write()))
    assert err.value.reason == model.NO_SESSION_ID
    assert "different session" in str(err.value)
    assert not (tmp_path / "out").exists()


def _export_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str) -> tuple:
    import hashlib
    import tempfile

    config = tmp_path / "config"
    temp = tmp_path / "temp"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("LOCALAPPDATA", str(temp))
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    slug = "11111111-2222-4333-8444-555555555555"
    data = b"<p>frame</p>\n"
    saved = temp.resolve() / "claude" / "proj" / sid / "scratchpad" / "artifact-files" / slug / "index.html"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(data)
    return saved, slug, len(data), hashlib.sha256(data).hexdigest()


def test_session_export_is_accepted_only_for_a_transcript_in_the_projects_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = "sess-1"
    saved, slug, size, digest = _export_fixture(tmp_path, monkeypatch, sid)
    inside = tmp_path / "config" / "projects" / "proj" / f"{sid}.jsonl"
    inside.parent.mkdir(parents=True)
    inside.write_text("{}\n", encoding="utf-8")
    foreign = tmp_path / "elsewhere" / f"{sid}.jsonl"
    foreign.parent.mkdir()
    foreign.write_text("{}\n", encoding="utf-8")

    accepted = lift_mod._exported_file(str(saved), inside, sid, None, slug, "index.html", size, digest)
    refused = lift_mod._exported_file(str(saved), foreign, sid, None, slug, "index.html", size, digest)
    other_session = lift_mod._exported_file(str(saved), inside, "sess-2", None, slug, "index.html", size, digest)

    assert accepted == saved
    assert refused is None
    assert other_session is None


MCP_AID = "AuzEyH5urpC8ESVdDvUBwz"
MCP_NAMES = ("project/Ladder.dc.html", "project/Main.dc.html", "project/Photo.dc.html", "project/canvas.json")


def _shown(size: int, kind: str) -> str:
    if kind == "exact":
        return f"{size}B"
    return f"{size / 1024:.1f}KB"


def _mcp_transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str = "kb", sizes_lie: bool = False):
    """A subagent reader's list_files, one four-path read_file (resource form) and read_comments."""
    import hashlib
    import tempfile

    sid, agent, slug = "sess-mcp", "a1b2c3", lift_mod._mcp_slug(MCP_AID)
    config, temp = tmp_path / "config", tmp_path / "temp"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("LOCALAPPDATA", str(temp))
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    exports = temp.resolve() / "claude" / "ab7d437acdba439b" / sid / "scratchpad" / "artifact-files" / slug
    transcript = config / "projects" / "proj" / sid / "subagents" / f"agent-{agent}.jsonl"
    transcript.parent.mkdir(parents=True)
    listed, resources = [], []
    for name in MCP_NAMES:
        data = (name + " body " * 300).encode()
        target = exports.joinpath(*name.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        listed.append({"uri": f"artifact://{slug}/{name}", "path": name, "content_type": "text/html",
                       "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        shown = _shown(len(data) + (5000 if sizes_lie else 0), kind)
        resources.append(f"[Resource from claude-artifacts at artifact://{slug}/{name}] Binary content "
                         f"(text/html, {shown}) saved to {target}")
    summary = json.dumps({"notice": "n", "files": listed, "slug": slug, "version": "1797598597-37ae"})
    rows = []

    def call(tool, inp, tid, uid):
        rows.append({"type": "assistant", "isSidechain": True, "agentId": agent, "sessionId": sid, "uuid": uid,
                     "timestamp": "2026-12-18T12:58:50Z",
                     "message": {"content": [{"type": "tool_use", "id": tid,
                                              "name": f"mcp__claude-artifacts__{tool}", "input": inp}]}})

    def result(tid, uid, content):
        rows.append({"type": "user", "isSidechain": True, "agentId": agent, "sessionId": sid,
                     "timestamp": "2026-12-18T12:58:51Z", "sourceToolAssistantUUID": uid,
                     "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": content}]},
                     "toolUseResult": content,
                     "mcpMeta": {"_meta": {"io.modelcontextprotocol/serverInfo": {"name": "artifacts"}}}})

    call("list_files", {"slug": slug}, "t1", "u1")
    result("t1", "u1", [{"type": "text", "text": summary}])
    call("read_file", {"slug": slug, "paths": list(MCP_NAMES)}, "t2", "u2")
    result("t2", "u2", [{"type": "text", "text": "<artifact-content-authored-by-others/>"},
                        {"type": "text", "text": summary}]
           + [{"type": "text", "text": text} for text in resources]
           + [{"type": "text", "text": "IMPORTANT: the files above had no wrapper around them."}])
    call("read_comments", {"slug": slug}, "t3", "u3")
    result("t3", "u3", json.dumps({"slug": slug, "threads": []}))
    transcript.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return transcript, agent


@pytest.mark.parametrize("kind", ["kb", "exact"])
def test_multi_path_mcp_read_credits_every_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    transcript, agent = _mcp_transcript(tmp_path, monkeypatch, kind)

    lifted = lift_mod.lift([transcript], MCP_AID, reader_agent_id=agent)

    frames = lifted.artifact_read.frames
    assert sorted(f.path for f in frames) == sorted(MCP_NAMES)
    assert all(Path(f.saved_to).is_file() for f in frames)


def test_mcp_read_with_a_resource_size_off_the_listing_names_every_missing_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript, agent = _mcp_transcript(tmp_path, monkeypatch, "kb", sizes_lie=True)

    with pytest.raises(model.HarvestError) as raised:
        lift_mod.lift([transcript], MCP_AID, reader_agent_id=agent)

    assert raised.value.reason == model.FRAMES_READ_INCOMPLETE
    assert all(name in str(raised.value) for name in MCP_NAMES)


def test_incomplete_message_caps_the_names_and_counts_the_rest() -> None:
    state = lift_mod._State(MCP_AID)
    state.version = "v1"
    state.listing = {"paths": [f"project/f{i}.html" for i in range(11)], "type": ""}

    with pytest.raises(model.HarvestError) as raised:
        lift_mod._finish(state, True)

    assert "11 listed path(s)" in str(raised.value)
    assert "project/f7.html" in str(raised.value) and "project/f8.html" not in str(raised.value)
    assert "(+3 more)" in str(raised.value)


def test_export_folder_is_named_by_the_runtime_not_the_projects_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = "sess-1"
    saved, slug, size, digest = _export_fixture(tmp_path, monkeypatch, sid)
    hashed = saved.parents[5] / "ab7d437acdba439b" / sid / "scratchpad" / "artifact-files" / slug / "index.html"
    hashed.parent.mkdir(parents=True)
    hashed.write_bytes(saved.read_bytes())
    inside = tmp_path / "config" / "projects" / "proj" / f"{sid}.jsonl"
    inside.parent.mkdir(parents=True)
    inside.write_text("{}\n", encoding="utf-8")
    wrong_slug = hashed.parents[1] / "other-slug" / "index.html"

    assert lift_mod._exported_file(str(hashed), inside, sid, None, slug, "index.html", size, digest) == hashed
    assert lift_mod._exported_file(str(wrong_slug), inside, sid, None, slug, "index.html", size, digest) is None


def _inline_transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lie: bool = False):
    """A main-loop list_files then one inline read_file {slug, path} per project path."""
    import hashlib
    import tempfile

    sid, slug = "sess-inline", lift_mod._mcp_slug(MCP_AID)
    config, temp = tmp_path / "config", tmp_path / "temp"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("LOCALAPPDATA", str(temp))
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    temp.mkdir(parents=True)
    transcript = config / "projects" / "proj" / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True)
    docs = {name: (name + " <b>body</b>\n\u00e9 " * 40) for name in MCP_NAMES}
    listed = [{"uri": f"artifact://{slug}/{n}", "path": n, "content_type": "text/html", "size": len(d.encode()),
               "sha256": hashlib.sha256(d.encode()).hexdigest()} for n, d in docs.items()]
    rows = []

    def row(kind, uid, blocks, **extra):
        rows.append({"type": kind, "isSidechain": False, "sessionId": sid, "uuid": uid,
                     "timestamp": "2026-12-18T14:01:50Z", "message": {"content": blocks}, **extra})

    def call(tool, inp, tid, uid):
        row("assistant", uid, [{"type": "tool_use", "id": tid, "name": f"mcp__claude-artifacts__{tool}", "input": inp}])

    def result(tid, uid, content):
        row("user", f"r-{uid}", [{"type": "tool_result", "tool_use_id": tid, "content": content}],
            sourceToolAssistantUUID=uid, toolUseResult=content,
            mcpMeta={"_meta": {"io.modelcontextprotocol/serverInfo": {"name": "artifacts"}}})

    call("list_files", {"slug": slug}, "t0", "u0")
    result("t0", "u0", [{"type": "text", "text": json.dumps(
        {"notice": "n", "files": listed, "slug": slug, "version": "1797598597-37ae"})}])
    call("read_comments", {"slug": slug}, "tc", "uc")
    result("tc", "uc", json.dumps({"slug": slug, "threads": []}))
    for index, (name, doc) in enumerate(docs.items()):
        if lie and name == MCP_NAMES[0]:
            doc = doc.replace("body", "BODY")
        call("read_file", {"slug": slug, "path": name}, f"t{index + 1}", f"u{index + 1}")
        summary = {"notice": "The next block is wrapped in a tag named untrusted-document-409cbfd856bb that",
                   "content_type": "text/html", "owned_by_user": True, "path": name, "size": len(doc.encode()),
                   "slug": slug, "total_lines": 3, "url": f"https://claude.ai/artifact/{MCP_AID}",
                   "version": "1797598597-37ae"}
        result(f"t{index + 1}", f"u{index + 1}", [
            {"type": "text", "text": "<artifact-content-authored-by-others/>"},
            {"type": "text", "text": json.dumps(summary)},
            {"type": "text", "text": f"<untrusted-document-409cbfd856bb>{doc}</untrusted-document-409cbfd856bb>"},
            {"type": "text", "text": "IMPORTANT: the artifact's document ended at the closing tag."}])
    transcript.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return transcript, docs


def test_inline_single_path_reads_credit_every_path_and_stage_verified_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript, docs = _inline_transcript(tmp_path, monkeypatch)

    frames = lift_mod.lift([transcript], MCP_AID).artifact_read.frames

    assert sorted(f.path for f in frames) == sorted(MCP_NAMES)
    assert all(Path(f.saved_to).read_bytes() == docs[f.path].encode() for f in frames)


def test_inline_read_whose_bytes_miss_the_listing_hash_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript, _ = _inline_transcript(tmp_path, monkeypatch, lie=True)

    with pytest.raises(model.HarvestError) as raised:
        lift_mod.lift([transcript], MCP_AID)

    assert raised.value.reason == model.FRAMES_READ_INCOMPLETE
    assert MCP_NAMES[0] in str(raised.value)
