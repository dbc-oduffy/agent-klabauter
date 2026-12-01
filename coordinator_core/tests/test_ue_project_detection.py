"""Tests for coordinator_core.ue_project_detection."""

import pytest

from coordinator_core.ue_project_detection import declared_ue, is_ue_repo, ue_evidence
from pathlib import Path


def _decl(tmp_path, body):
    (tmp_path / "coordinator.local.md").write_text(body, encoding="utf-8")
    return declared_ue(tmp_path)


def test_missing_file_is_none(tmp_path: Path) -> None:
    assert declared_ue(tmp_path) is None


@pytest.mark.parametrize(
    "body",
    [
        "no frontmatter here\nproject_type: unreal\n",
        "---\nproject_subtypes: []\n---\n",
        "---\nother: 1\n---\n",
        "---\nproject_type:\n---\n",
    ],
)
def test_none_cases(tmp_path: Path, body) -> None:
    assert _decl(tmp_path, body) is None


def test_unreal_type(tmp_path: Path) -> None:
    assert _decl(tmp_path, "---\nproject_type: unreal\n---\n") is True


def test_quoted_unreal_type(tmp_path: Path) -> None:
    assert _decl(tmp_path, '---\nproject_type: "unreal"  # c\n---\n') is True


def test_block_subtypes(tmp_path: Path) -> None:
    body = "---\nproject_type: game-dev\nproject_subtypes:\n  - unreal\n---\n"
    assert _decl(tmp_path, body) is True


def test_flow_subtypes(tmp_path: Path) -> None:
    assert _decl(tmp_path, "---\nproject_subtypes: [unreal]\n---\n") is True
    assert _decl(tmp_path, "---\nproject_subtypes: [a, 'unreal']\n---\n") is True


def test_unreal_engine_type_and_subtype(tmp_path: Path) -> None:
    assert _decl(tmp_path, "---\nproject_type: unreal-engine\n---\n") is True
    assert _decl(tmp_path, "---\nproject_subtypes: [unreal-engine]\n---\n") is True
    assert _decl(tmp_path, "---\nproject_type: unreal-engine-tools\n---\n") is False


_UE_SHAPES = {
    "example-game-repo": {"coordinator.local.md": "---\nproject_type: unreal-engine\n---\n"},
    "declared-unreal": {"coordinator.local.md": "---\nproject_type: unreal\n---\n"},
    "game-dev-subtype-no-uproject": {
        "coordinator.local.md": "---\nproject_type: game-dev\nproject_subtypes: [unreal]\n---\n"},
    "fifa-code-git": {"coordinator.local.md": "---\nproject_type: game-dev\nproject_subtypes: [unreal]\n---\n",
                      "ProjectAragorn.uproject": "{}"},
    "root-uproject-no-config": {"PlayerPreview.uproject": "{}"},
    "dot-claude-declares-general-with-root-uproject-is-undeclared": {
        ".claude/coordinator.local.md": "---\nproject_type: general\n---\n", "G.uproject": "{}"},
    "root-uproject-beside-a-local-md-declaring-nothing": {"coordinator.local.md": "---\nowner: me\n---\n",
                                                          "G.uproject": "{}"},
}
_OTHER_SHAPES = {
    "project-rag": {"pyproject.toml": ""},
    "example-stats-repo": {"coordinator.local.md": "---\nproject_type: web-dev+data-science\n---\n"},
    "declared-general-with-root-uproject": {"coordinator.local.md": "---\nproject_type: general\n---\n",
                                            "G.uproject": "{}"},
    "declared-game-dev-without-unreal-with-root-uproject": {
        "coordinator.local.md": "---\nproject_type: game-dev\n---\n", "G.uproject": "{}"},
    "split-declaration-root-general-wins": {".claude/coordinator.local.md": "---\nproject_type: unreal-engine\n---\n",
                                            "coordinator.local.md": "---\nproject_type: general\n---\n"},
    "game-dev-other-engine": {"coordinator.local.md": "---\nproject_type: game-dev\n---\n"},
    "root-uplugin": {"P.uplugin": "{}"},
    "nested-uplugin": {"Plugins/P/P.uplugin": "{}"},
    "uproject-one-level-down": {"Game/G.uproject": "{}"},
    "fixture-uproject": {"tests/fixtures/x/F.uproject": "{}"},
    "unreal-named-folders": {"Plugins/example-game-repo/x.py": "", "Source/a.cpp": ""},
}


def _shape(root: Path, files: dict) -> Path:
    root.mkdir(exist_ok=True)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def _answers(root: Path, monkeypatch) -> dict:
    """What every detector in the engine says about `root`."""
    import importlib.util

    from coordinator_core.hooks import ue_knowledge_distrust
    from coordinator_core.ops import setup_rag_decision
    from coordinator_core.ops.dispatch_emit import rag_use, ue_route_source
    from coordinator_core.orientation import regenerate_cache

    monkeypatch.delenv("SETUP_RAG_IS_UE_REPO", raising=False)
    monkeypatch.setattr(ue_knowledge_distrust, "_run_bootstrap", lambda *_a: (True, ""))
    lib = Path(__file__).resolve().parents[2] / "coordinator" / "lib" / "ue_review_signal.py"
    spec = importlib.util.spec_from_file_location("ue_review_signal_shapes", lib)
    signal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(signal)
    box = {"mcp_names": ["project-rag", "example-retrieval-repo-ue-addon", "example-game-repo-control"], "plugin_roots": [],
           "settings": root / "no-settings"}
    return {
        "is_ue_repo": is_ue_repo(root),
        "evidence": bool(ue_evidence(root)),
        "routing": ue_route_source.is_ue_repo(root),
        "rag_use": rag_use.is_ue_repo(root),
        "rag_tier": rag_use.rag_tier(root, **box) == "ue",
        "session_banner": bool(ue_knowledge_distrust.run(str(root), "unused").banner),
        "orientation": bool(regenerate_cache.detect_uproject(root)),
        "review_signal": signal.ue_signal_for_writes(["Plugins/P/P.uplugin", "Source/a.cpp"], root),
        "rag_setup": setup_rag_decision._is_ue_repo(str(root)) == 0,
    }


@pytest.mark.parametrize("name", sorted(_UE_SHAPES))
def test_every_detector_calls_this_shape_unreal(tmp_path: Path, monkeypatch, name: str) -> None:
    got = _answers(_shape(tmp_path / "repo", _UE_SHAPES[name]), monkeypatch)
    assert [k for k, v in got.items() if not v] == []


@pytest.mark.parametrize("name", sorted(_OTHER_SHAPES))
def test_no_detector_calls_this_shape_unreal(tmp_path: Path, monkeypatch, name: str) -> None:
    got = _answers(_shape(tmp_path / "repo", _OTHER_SHAPES[name]), monkeypatch)
    assert [k for k, v in got.items() if v] == []


def test_evidence_names_the_declaring_file_else_the_root_uproject(tmp_path: Path) -> None:
    assert ue_evidence(tmp_path) == ""
    (tmp_path / "B.uproject").write_text("{}", encoding="utf-8")
    assert ue_evidence(tmp_path) == "B.uproject"
    _shape(tmp_path, _UE_SHAPES["example-game-repo"])
    assert ue_evidence(tmp_path) == "coordinator.local.md"


def test_an_answer_is_never_remembered(tmp_path: Path) -> None:
    assert is_ue_repo(tmp_path) is False
    (tmp_path / "G.uproject").write_text("{}", encoding="utf-8")
    assert is_ue_repo(tmp_path) is True


def test_general_is_false(tmp_path: Path) -> None:
    body = "---\nproject_type: general\nproject_subtypes: []\n---\n"
    assert _decl(tmp_path, body) is False


def test_declared_project_values_and_source(tmp_path: Path) -> None:
    from coordinator_core.ue_project_detection import declared_project

    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "coordinator.local.md").write_text("---\nproject_type: general\n---\n", encoding="utf-8")
    assert declared_project(tmp_path) is None
    root_file = tmp_path / "coordinator.local.md"
    root_file.write_text("---\nproject_type: game-dev\nproject_subtypes:\n  - unreal\n  - 'x'\n---\n", encoding="utf-8")
    found = declared_project(tmp_path)
    assert (found.project_type, found.project_subtypes, found.source_file) == ("game-dev", ("unreal", "x"), root_file)
    assert found.ue is True and declared_ue(tmp_path) is True


def test_declared_project_none_when_undeclared(tmp_path: Path) -> None:
    from coordinator_core.ue_project_detection import declared_project

    assert declared_project(tmp_path) is None
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "coordinator.local.md").write_text("---\nother: 1\n---\n", encoding="utf-8")
    (tmp_path / "coordinator.local.md").write_text("---\nproject_type: web-dev\n---\n", encoding="utf-8")
    assert declared_project(tmp_path).source_file == tmp_path / "coordinator.local.md"


def test_block_subtypes_without_unreal_is_false(tmp_path: Path) -> None:
    body = "---\nproject_subtypes:\n  - web\n---\n"
    assert _decl(tmp_path, body) is False
