"""rag-registration probe: silent when example-retrieval-repo is absent, one defect line per unregistered repo."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

from coordinator_core.install import rag_fleet_registration as rfr
import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "workday_start_health_probes_under_test_rr", _BIN_DIR / "workday-start-health-probes.py"
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()


def _no_spawn(monkeypatch) -> None:
    def boom(*a, **k):
        raise AssertionError("probe spawned a subprocess")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)


def test_absent_rag_is_silent_exit_zero(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _no_spawn(monkeypatch)
    monkeypatch.setattr(rfr, "detect_project_rag", lambda: None)
    assert _mod.main(["rag-registration"]) == 0
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_unregistered_repos_each_get_a_defect_line(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    _no_spawn(monkeypatch)
    rag = rfr.RagInstall(root=tmp_path, interpreter="py")
    monkeypatch.setattr(rfr, "detect_project_rag", lambda: rag)
    monkeypatch.setattr(rfr, "unregistered_repos", lambda r: [("a", tmp_path / "a"), ("b", tmp_path / "b")])
    assert _mod.main(["rag-registration"]) == 1
    lines = capsys.readouterr().err.strip().splitlines()
    assert lines == [rfr.remedy_line("a"), rfr.remedy_line("b")]


def _tree(root: Path, *, agents: str | None = None, repo_id: str | None = None) -> Path:
    if agents is not None:
        (root / "AGENTS.md").write_text(agents, encoding="utf-8")
    if repo_id is not None:
        manifest = root / "docs" / "install" / "agent-install-manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text('{"repo_id": "%s"}' % repo_id, encoding="utf-8")
    return root


_MIRROR_FIRST_LINE = "# agent-" + "klabauter entry point\n"


@pytest.mark.parametrize(
    ("markers", "expected"),
    [
        ({"repo_id": "agent-klabauter"}, "engine-authoring"),
        ({"agents": _MIRROR_FIRST_LINE}, "engine-mirror"),
        ({"agents": _MIRROR_FIRST_LINE, "repo_id": "agent-klabauter"}, "engine-mirror"),
        ({"agents": "", "repo_id": "agent-klabauter"}, "engine-authoring"),
        ({}, None),
        ({"agents": "# something else\n", "repo_id": "other-repo"}, None),
    ],
)
def test_repo_identity_from_shipped_markers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, markers: dict, expected: str | None
) -> None:
    monkeypatch.setattr(_mod, "_REPO_ROOT", str(_tree(tmp_path, **markers)))
    assert _mod._resolve_repo_identity() == expected


def test_repo_identity_of_this_checkout_needs_no_setup_script() -> None:
    assert _mod._resolve_repo_identity() == "engine-authoring"


def test_all_registered_is_silent_exit_zero(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    rag = rfr.RagInstall(root=tmp_path, interpreter="py")
    monkeypatch.setattr(rfr, "detect_project_rag", lambda: rag)
    monkeypatch.setattr(rfr, "unregistered_repos", lambda r: [])
    assert _mod.main(["rag-registration"]) == 0
    assert capsys.readouterr().err == ""


def test_unknown_argument_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert _mod.main(["rag-registration", "--bogus"]) == 2


def test_listed_in_usage_and_subcommands(capsys: pytest.CaptureFixture[str]) -> None:
    assert "rag-registration" in _mod._SUBCOMMANDS
    _mod.main([])
    assert "rag-registration" in capsys.readouterr().err
