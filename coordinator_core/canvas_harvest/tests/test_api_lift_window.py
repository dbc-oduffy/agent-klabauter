"""A transcript over lift's default byte ceiling never refuses harvest or probe: api lifts the tail window, then the whole stream."""

from __future__ import annotations

from coordinator_core.canvas_harvest import api, lift, model


def _transcript(tmp_path, size):
    path = tmp_path / "t.jsonl"
    path.write_bytes(b'{"type":"user"}\n' * (size // 16 + 1))
    return path


def test_an_oversized_transcript_reads_the_tail_then_the_whole_stream(tmp_path, monkeypatch):
    path = _transcript(tmp_path, 4096)
    monkeypatch.setattr(api, "_TAIL_WINDOW_BYTES", 1024)
    monkeypatch.setattr(lift, "_MAX_TRANSCRIPT_BYTES", 1024)
    calls = []
    real = lift.lift

    def _spy(transcripts, artifact_id, **kwargs):
        calls.append({k: kwargs.get(k) for k in ("tail_bytes", "unbounded")})
        return real(transcripts, artifact_id, **kwargs)

    monkeypatch.setattr(lift, "lift", _spy)
    try:
        api._lift([path], "AuzEyH5urpC8ESVdDvUBwz", require_frames=False)
    except model.HarvestError as exc:
        assert exc.args[0] != model.RECORD_TOO_LARGE
    assert calls == [{"tail_bytes": 1024, "unbounded": None}, {"tail_bytes": None, "unbounded": True}]


def test_a_transcript_under_the_window_streams_whole_once(tmp_path, monkeypatch):
    path = _transcript(tmp_path, 256)
    calls = []
    monkeypatch.setattr(lift, "lift", lambda t, a, **kw: calls.append(kw) or model.Lifted.__new__(model.Lifted))
    monkeypatch.setattr(model.Lifted, "error", None, raising=False)
    api._lift([path], "AuzEyH5urpC8ESVdDvUBwz")
    assert [c.get("unbounded") for c in calls] == [True] and "tail_bytes" not in calls[0]
