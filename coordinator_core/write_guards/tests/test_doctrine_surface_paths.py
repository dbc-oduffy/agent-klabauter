"""Tests for the shared doctrine-surface predicate."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.write_guards import _doctrine_edit_sentinel as sentinel
from coordinator_core.write_guards import _doctrine_surface_paths as dsp


@pytest.fixture(autouse=True)
def roots(tmp_path, monkeypatch):
    content = tmp_path / "doe"
    cfg = tmp_path / "claude-home"
    content.mkdir()
    cfg.mkdir()
    dsp._content_root_memo.clear()
    monkeypatch.setattr(dsp, "read_content_root", lambda: str(content))
    monkeypatch.setattr(dsp, "claude_config_dir", lambda: cfg)
    monkeypatch.setattr(sentinel, "read_content_root", lambda: str(content))
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "nohome"))
    yield {"content": content, "cfg": cfg, "tmp": tmp_path}
    dsp._content_root_memo.clear()


HITS = [
    ("coordinator/templates/global-doctrine/CLAUDE.md", "doctrine-file"),
    ("coordinator/templates/global-doctrine/rules/x.md", "template-global-doctrine"),
    ("global-doctrine/rules/x.md", "global-doctrine"),
    ("global-doctrine/CLAUDE.md", "doctrine-file"),
    ("coordinator/docs/wiki/CLAUDE.md", "doctrine-file"),
    ("coordinator/skills/s/AGENTS.md", "doctrine-file"),
    ("coordinator/skills/x/SKILL.md", "skills"),
    ("coordinator/docs/wiki/x.md", "wiki"),
    ("docs/decisions/DR-x.md", "decisions"),
    ("CLAUDE.md", "doctrine-file"),
    ("AGENTS.md", "doctrine-file"),
    ("sub/deep/CLAUDE.md", "doctrine-file"),
    ("sub/AGENTS.md", "doctrine-file"),
]


@pytest.mark.parametrize("rel,label", HITS)
def test_content_root_surfaces_are_labelled(roots, rel, label):
    assert dsp.doctrine_surface_label(str(roots["content"] / rel)) == label


def test_nested_claude_md_outside_any_root_is_labelled(roots):
    assert dsp.doctrine_surface_label(str(roots["tmp"] / "other-repo" / "CLAUDE.md")) == "doctrine-file"


def test_config_rules_are_labelled_rules(roots):
    assert dsp.doctrine_surface_label(str(roots["cfg"] / "rules" / "x.md")) == "rules"


def test_derived_live_copy_is_none(roots):
    assert dsp.doctrine_surface_label(str(roots["cfg"] / "CLAUDE.md")) is None


@pytest.mark.parametrize(
    "rel",
    [
        "install/coordinator-content-repo.md",
        "MY-AGENTS.md",
        "coordinator/templates/other/x.md",
        "coordinator/snippets/x.md",
        "coordinator/code/x.py",
        "global-doctrine",
        "coordinator.local.md",
    ],
)
def test_non_surfaces_are_none(roots, rel):
    assert dsp.doctrine_surface_label(str(roots["content"] / rel)) is None


def test_degenerate_input_never_raises():
    for bad in ("", None, 5, "\x00"):
        assert dsp.doctrine_surface_label(bad) is None


def test_case_variants_match(roots):
    p = str(roots["content"] / "coordinator" / "templates" / "global-doctrine" / "rules" / "x.md")
    assert dsp.doctrine_surface_label(p.upper()) == "template-global-doctrine"
    assert dsp.doctrine_surface_label(str(roots["content"] / "Sub" / "claude.MD")) == "doctrine-file"


def test_content_root_unresolvable_leaves_rules_and_basenames(roots, monkeypatch):
    dsp._content_root_memo.clear()
    monkeypatch.setattr(dsp, "read_content_root", lambda: "")
    assert dsp.doctrine_surface_label(str(roots["content"] / "coordinator/skills/x.md")) is None
    assert dsp.doctrine_surface_label(str(roots["cfg"] / "rules" / "x.md")) == "rules"
    assert dsp.doctrine_surface_label(str(roots["content"] / "CLAUDE.md")) == "doctrine-file"


def test_is_rules_path_covers_the_template_rules_root(roots):
    assert sentinel.is_rules_path(str(roots["content"] / "coordinator/templates/global-doctrine/rules/x.md"))
    assert sentinel.is_rules_path(str(roots["content"] / "global-doctrine/rules/x.md"))
    assert sentinel.is_rules_path(str(roots["cfg"] / "rules" / "x.md"))
    assert not sentinel.is_rules_path(str(roots["content"] / "coordinator/templates/global-doctrine/CLAUDE.md"))


DENIED = [
    "coordinator/templates/global-doctrine/CLAUDE.md",
    "coordinator/templates/global-doctrine/rules/x.md",
    "global-doctrine/rules/x.md",
    "global-doctrine/CLAUDE.md",
    "CLAUDE.md",
    "sub/deep/AGENTS.md",
]
ADVISORY_ONLY = [
    "coordinator/docs/wiki/x.md",
    "coordinator/skills/x/SKILL.md",
    "docs/decisions/DR-x.md",
]


@pytest.mark.parametrize("rel", DENIED)
def test_sentinel_gated_surfaces_have_a_deny_label(roots, rel):
    assert dsp.doctrine_deny_label(str(roots["content"] / rel)) is not None


@pytest.mark.parametrize("rel", ADVISORY_ONLY)
def test_wiki_skills_decisions_are_labelled_but_not_denied(roots, rel):
    assert dsp.doctrine_surface_label(str(roots["content"] / rel)) is not None
    assert dsp.doctrine_deny_label(str(roots["content"] / rel)) is None


def test_derived_live_copy_has_no_deny_label(roots):
    assert dsp.doctrine_deny_label(str(roots["cfg"] / "CLAUDE.md")) is None


def test_no_bash_guards_import():
    import ast

    tree = ast.parse(Path(dsp.__file__).read_text(encoding="utf-8"))
    imported = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert not any("bash_guards" in m for m in imported)
