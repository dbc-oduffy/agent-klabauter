"""groupem.enter stores peer_name on the holder record, resolving a Grok name when omitted."""

from __future__ import annotations

import json

import pytest

from coordinator_core.group_em import nomination
from coordinator_core.ipc import get_op_handler
from coordinator_core.ops import group_em_enter as gee
from coordinator_core.tui_status import fields
from pathlib import Path

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    config = tmp_path / "claude"
    (config / "projects" / "proj-a").mkdir(parents=True)
    settings = tmp_path / "settings"
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    for key in ("MACHINE_LOCAL_COORDINATOR_GROUP_EM_HOME", "MACHINE_LOCAL_COORDINATOR_GENERAL_WORK_HOME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(nomination, "_session_is_real", lambda sid: True)
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_send_pass, "build_send_digest", lambda *a, **k: {"entries": []})
    monkeypatch.setattr(
        gee.group_em_baseline, "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )
    return config, settings / "group-em"


def _transcript(config: Path, cwd: Path) -> None:
    line = json.dumps({
        "type": "attachment", "uuid": "u-1", "timestamp": "2026-10-21T00:00:05Z",
        "cwd": str(cwd), "entrypoint": "cli",
    })
    path = config / "projects" / "proj-a" / f"{SID}.jsonl"
    path.write_text(json.dumps({"type": "mode"}) + "\n" + line + "\n", encoding="utf-8")


def _enter(repo: Path, **extra):
    return get_op_handler("groupem.enter")(
        {"repo_root": str(repo), "caller_session_id": SID, "entry_evidence": "home-start", **extra}
    )


def test_explicit_peer_name_is_stored(env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, home = env
    _transcript(config, home)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(fields, "resolve_name", lambda vendor, ids: "resolved-should-not-win")

    result = _enter(repo, peer_name="given-name")

    assert result["standing"]["claimed"] is True
    assert nomination.read_record(str(repo))["peer_name"] == "given-name"


def test_absent_peer_name_uses_resolved_grok_name(env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, home = env
    _transcript(config, home)
    repo = tmp_path / "repo"
    repo.mkdir()
    seen = {}

    def resolve(vendor, ids):
        seen["vendor"] = vendor
        seen["ids"] = list(ids)
        return "grok-alpha"

    monkeypatch.setattr(fields, "resolve_name", resolve)

    result = _enter(repo)

    assert result["standing"]["claimed"] is True
    assert seen == {"vendor": "grok", "ids": [SID]}
    assert nomination.read_record(str(repo))["peer_name"] == "grok-alpha"


def test_unresolved_peer_name_stays_empty(env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, home = env
    _transcript(config, home)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(fields, "resolve_name", lambda vendor, ids: None)

    result = _enter(repo, peer_name="")

    assert result["standing"]["claimed"] is True
    assert nomination.read_record(str(repo))["peer_name"] is None
