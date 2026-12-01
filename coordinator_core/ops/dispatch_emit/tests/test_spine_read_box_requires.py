"""spine_read withholds a row whose declared box_requires is unmet on the emitting box."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.ops.dispatch_emit import box_requirements
from coordinator_core.ops.dispatch_emit.spine_read import read_spine

PLAN_REL = "docs/plans/2026-12/2026-12-01-box.md"


def _plan(tmp_path: Path, decl: str = "", dependent: bool = False) -> Path:
    body = (
        "- id: C1\n  title: row\n  change_kind: code-edit\n  surface: pkg/a.py\n"
        f"  writes:\n    - pkg/a.py\n  agent_type: coordinator:executor\n{decl}"
    )
    if dependent:
        body += (
            "- id: C2\n  title: dep\n  change_kind: code-edit\n  surface: pkg/b.py\n"
            "  writes:\n    - pkg/b.py\n  agent_type: coordinator:executor\n"
            "  depends_on:\n    - chunk: C1\n      gate_kind: output-consumption-runtime\n      note: n\n"
        )
    plan = (
        "---\ndeliverable_id: dlv-box-abc123\n---\n# Box\n\n## Tasks\n\n```yaml plan-tasks\n"
        + body + "```\n"
    )
    path = tmp_path / PLAN_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(plan, encoding="utf-8", newline="\n")
    return path


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg = tmp_path / "settings"
    reg.mkdir()
    monkeypatch.setattr(machine_resolver, "registry_dir", lambda: reg)

    def write(text: str) -> None:
        (reg / "registry.local.toml").write_text(text, encoding="utf-8", newline="\n")

    return write


GLOB = "  box_requires:\n    settings_keys: [box_req_probe.never_set.*]\n"
TOKEN = "  box_requires:\n    serve_token: box_req_probe.token\n"


def _ids(path: Path, exclusions=None) -> list:
    return [r.id for r in read_spine(path, exclusions=exclusions)]


def test_unmet_glob_key_is_withheld_with_named_reason(tmp_path, registry) -> None:
    registry("")
    exclusions: list = []
    assert _ids(_plan(tmp_path, GLOB), exclusions) == []
    (entry,) = exclusions
    assert entry["reason"] == "box-env-unmet"
    assert entry["detail"].startswith("EM STEP")
    assert "box-env-unmet" in entry["detail"]
    assert "box_req_probe.never_set.*" in entry["detail"]


def test_unmet_serve_token_is_withheld(tmp_path, registry) -> None:
    registry("")
    exclusions: list = []
    assert _ids(_plan(tmp_path, TOKEN), exclusions) == []
    assert "box_req_probe.token" in exclusions[0]["detail"]


def test_met_keys_dispatch_unchanged(tmp_path, registry) -> None:
    registry('"box_req_probe.never_set.x" = "v"\n"box_req_probe.token" = "t"\n')
    exclusions: list = []
    path = _plan(tmp_path, GLOB + "    serve_token: box_req_probe.token\n")
    assert _ids(path, exclusions) == ["C1"]
    assert exclusions == []


def test_withheld_with_exclusions_none_too(tmp_path, registry) -> None:
    registry("")
    assert _ids(_plan(tmp_path, GLOB)) == []


@pytest.mark.parametrize("with_exclusions", [True, False])
def test_dependent_of_a_box_unmet_row_is_not_dispatched(tmp_path, registry, with_exclusions) -> None:
    registry("")
    path = _plan(tmp_path, GLOB, dependent=True)
    assert _ids(path, [] if with_exclusions else None) == []


def test_raising_registry_dispatches_with_advisory(tmp_path, monkeypatch, caplog) -> None:
    def boom():
        raise OSError("disk gone")

    monkeypatch.setattr(box_requirements, "_read_strict", boom)
    exclusions: list = []
    with caplog.at_level(logging.WARNING):
        ids = _ids(_plan(tmp_path, GLOB), exclusions)
    assert ids == ["C1"]
    assert exclusions == []
    assert any("box_requires not verified" in r.getMessage() for r in caplog.records)


def test_unreadable_registry_file_dispatches_with_advisory(tmp_path, registry, caplog) -> None:
    registry("this is [not toml")
    with caplog.at_level(logging.WARNING):
        ids = _ids(_plan(tmp_path, GLOB))
    assert ids == ["C1"]
    assert any("box_requires not verified" in r.getMessage() for r in caplog.records)


def test_no_registry_read_when_no_row_declares(tmp_path, monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(box_requirements, "_read_strict", lambda: calls.append(1) or {})
    assert _ids(_plan(tmp_path)) == ["C1"]
    assert calls == []


def test_registry_read_once_for_many_declaring_rows(tmp_path, monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(box_requirements, "_read_strict", lambda: calls.append(1) or {})
    path = _plan(tmp_path, GLOB, dependent=True)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "  depends_on:\n", GLOB + "  depends_on:\n"
        ),
        encoding="utf-8", newline="\n",
    )
    _ids(path)
    assert calls == [1]
