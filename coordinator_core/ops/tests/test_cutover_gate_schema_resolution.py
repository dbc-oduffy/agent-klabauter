
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.cutover_gate import (
    CutoverSchemaResolutionError,
    resolve_cutover_schema,
)
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_SCHEMA_BODY = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "x-schema-name": "cutover",
    "title": "cutover-schema-resolution-fixture",
}


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    **no_console_creationflags(),
)


@pytest.fixture()
def fake_doe(tmp_path: Path) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git not available")
    repo = tmp_path / "DoE-fake"
    schemas = repo / "coordinator" / "schemas"
    schemas.mkdir(parents=True)
    (schemas / "cutover.schema.json").write_text(
        json.dumps(_SCHEMA_BODY, indent=2) + "\n", encoding="utf-8"
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "cutover schema resolution test")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed cutover schema")
    return repo


def test_resolves_schema_via_explicit_doe_repo_path(fake_doe: Path) -> None:
    schema = resolve_cutover_schema(doe_repo_path=fake_doe)
    assert schema == _SCHEMA_BODY


def test_resolves_schema_via_resolve_doe_repo_path(
    fake_doe: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "coordinator_core.ops.cutover_gate.resolve_doe_repo_path", lambda: fake_doe
    )
    schema = resolve_cutover_schema()
    assert schema == _SCHEMA_BODY


def test_unresolvable_doe_clone_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "coordinator_core.ops.cutover_gate.resolve_doe_repo_path", lambda: None
    )
    with pytest.raises(CutoverSchemaResolutionError, match="could not be resolved"):
        resolve_cutover_schema()


def test_bad_ref_raises(fake_doe: Path) -> None:
    with pytest.raises(CutoverSchemaResolutionError):
        resolve_cutover_schema(doe_repo_path=fake_doe, ref="not-a-real-ref")


def test_schema_absent_at_ref_raises(fake_doe: Path) -> None:
    _git(fake_doe, "checkout", "-q", "--orphan", "empty-branch")
    _git(fake_doe, "rm", "-r", "-f", "-q", ".")
    (fake_doe / "placeholder.txt").write_text("nothing here\n", encoding="utf-8")
    _git(fake_doe, "add", "-A")
    _git(fake_doe, "commit", "-q", "-m", "empty commit, no schema")
    with pytest.raises(CutoverSchemaResolutionError):
        resolve_cutover_schema(doe_repo_path=fake_doe, ref="empty-branch")


def test_not_a_git_repo_raises(tmp_path: Path) -> None:
    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()
    with pytest.raises(CutoverSchemaResolutionError):
        resolve_cutover_schema(doe_repo_path=non_repo)


def test_malformed_json_at_ref_raises(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not available")
    repo = tmp_path / "DoE-malformed"
    schemas = repo / "coordinator" / "schemas"
    schemas.mkdir(parents=True)
    (schemas / "cutover.schema.json").write_text("{not valid json", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "cutover schema resolution test")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed malformed schema")
    with pytest.raises(CutoverSchemaResolutionError, match="not valid JSON"):
        resolve_cutover_schema(doe_repo_path=repo)
