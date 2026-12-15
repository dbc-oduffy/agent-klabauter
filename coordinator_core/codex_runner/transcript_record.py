"""Per-leg transcript record: where a leg's transcript landed, appended to the run's transcript index."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.atomic_append import append_line

INDEX_ENV = "COORDINATOR_TRANSCRIPT_INDEX"
INDEX_NAME = "transcript-index.jsonl"
ERROR_NAME = "transcript-record-error.txt"

_STDOUT_BACKENDS = frozenset({"codex", "grok", "muse", "mistral", "claude-headless"})


def host_transcript_path(backend: str, artifact_dir: Path, native_id: str | None = None) -> Path | None:
    """Path of the leg's transcript on its host, or None when the backend has no known location."""
    if backend == "agy":
        if not native_id:
            return None
        from coordinator_core.codex_runner.workflow import _agy_transcript_path

        return _agy_transcript_path(native_id)
    if backend in _STDOUT_BACKENDS:
        return Path(artifact_dir) / "stdout.jsonl"
    return None


def index_path(artifact_dir: Path) -> Path:
    """The run's transcript index: one file in the agents dir shared by every leg."""
    return Path(artifact_dir).parent / INDEX_NAME


def record(
    artifact_dir: Path, *, backend: str, label: str, transcript: Path | None, chunk_key: str | None = None,
) -> None:
    """Append a completed leg. Supply the manifest chunk key for scouts and None for other legs."""
    try:
        path = Path(transcript).absolute() if transcript is not None else None
        try:
            exists = path is not None and path.is_file()
        except OSError:
            exists = False
        row = {
            "chunk_label": label,
            "chunk_key": chunk_key,
            "host": backend,
            "backend": backend,
            "transcript_path": str(path) if path is not None else None,
            "exists": exists,
        }
        line = (json.dumps(row) + "\n").encode("utf-8")
        if not append_line(index_path(artifact_dir).absolute(), line):
            raise TimeoutError("transcript index append queued; completion unconfirmed")
    except Exception as exc:  # DR-402: a recorder that cannot run allows, and says so
        try:
            (Path(artifact_dir) / ERROR_NAME).write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
        except Exception:
            pass
