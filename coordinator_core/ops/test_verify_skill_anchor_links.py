from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops import verify_skill_anchor_links as gate_mod
from coordinator_core.ops.verify_skill_anchor_links import _plugin_root, main, scan


DOCTRINE_A = """## How to Plan and Hand Off

### Fan-out is the default dispatch shape

## How to Decide
"""

DOCTRINE_B = """## Exit Routing

## Only In File B
"""

GLOBAL_DOCTRINE = """## Engineering Defaults

## Operating Assumptions
"""


def _make_tree(tmp_path: Path, skill_md_body: str) -> Path:
    repo_root = tmp_path / "repo"
    plugin_root = repo_root / "coordinator"
    (plugin_root / "snippets").mkdir(parents=True)
    (plugin_root / "skills" / "plan").mkdir(parents=True)
    (repo_root / "global-doctrine").mkdir(parents=True)

    (plugin_root / "snippets" / "doctrine-a.md").write_text(DOCTRINE_A)
    (plugin_root / "snippets" / "doctrine-b.md").write_text(DOCTRINE_B)
    (repo_root / "global-doctrine" / "CLAUDE.md").write_text(GLOBAL_DOCTRINE)
    (plugin_root / "skills" / "plan" / "SKILL.md").write_text(skill_md_body)
    (plugin_root / "skills" / "review").mkdir(parents=True)
    (plugin_root / "skills" / "review" / "SKILL.md").write_text("# review\n")
    return plugin_root


def _consumers(plugin_root: Path):
    return [str(plugin_root / "skills" / "plan" / "SKILL.md")]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("COORDINATOR_DOCTRINE_MANIFEST", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)


def _write_manifest(tmp_path: Path, monkeypatch, payload) -> Path:
    path = tmp_path / "doctrine-surfaces.json"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    monkeypatch.setenv("COORDINATOR_DOCTRINE_MANIFEST", str(path))
    return path


def test_ok_match_exact_heading(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n",
    )
    report = scan(str(root), _consumers(root))
    assert report.error == ""
    assert not report.skipped
    assert [r.kind for r in report.results] == ["OK"]
    assert report.results[0].value == "How to Decide"


def test_dead_when_heading_absent_from_cited_file(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § Nonexistent Heading._\n",
    )
    report = scan(str(root), _consumers(root))
    assert report.error == ""
    assert [r.kind for r in report.results] == ["DEAD"]


def test_ok_and_dead_against_different_cited_files_in_one_consumer(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n"
        "_See `coordinator/snippets/doctrine-b.md` § How to Decide._\n",
    )
    report = scan(str(root), _consumers(root))
    assert [(r.kind, r.line_no) for r in report.results] == [("OK", 1), ("DEAD", 2)]


def test_heading_present_only_in_another_file_is_DEAD_not_unioned(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § Only In File B._\n",
    )
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["DEAD"]


def test_longest_prefix_match_prefers_subsection(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § Fan-out is the default "
        "dispatch shape._\n",
    )
    report = scan(str(root), _consumers(root))
    assert report.results[0].kind == "OK"
    assert report.results[0].value == "Fan-out is the default dispatch shape"


def test_path_resolves_relative_to_plugin_root(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `snippets/doctrine-a.md` § How to Decide._\n",
    )
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["OK"]


def test_path_resolves_relative_to_the_citing_files_own_directory(tmp_path):
    root = _make_tree(tmp_path, "_See `sibling.md` § Local Heading._\n")
    (root / "skills" / "plan" / "sibling.md").write_text("## Local Heading\n")
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["OK"]


def test_second_section_marker_on_a_line_carries_the_cited_path_forward(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § How to Decide and "
        "§ How to Plan and Hand Off._\n",
    )
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["OK", "OK"]
    assert {r.cited_path for r in report.results} == {"coordinator/snippets/doctrine-a.md"}


def test_double_marker_citation_is_scanned(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` §§ How to Decide / How to "
        "Plan and Hand Off._\n",
    )
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["OK"]


def test_formerly_annotation_is_historical_not_dead(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § How to Decide (formerly "
        "§ Push Back, Ask, Don't-Ask, and Close)._\n",
    )
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["OK"]
    assert report.historical == 1


def test_carried_citation_missing_on_a_global_line_is_qualified_not_dead(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § How to Decide and "
        "§ Operating Assumptions (global `~/.claude/CLAUDE.md`)._\n",
    )
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["OK", "QUALIFIED"]


def test_path_naming_citation_missing_on_a_global_line_is_still_dead(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § No Such Heading "
        "(global `~/.claude/CLAUDE.md` also applies)._\n",
    )
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["DEAD"]


def test_line_without_a_md_citation_is_ignored(tmp_path):
    root = _make_tree(tmp_path, "This line has a § but no .md path in front of it.\n")
    report = scan(str(root), _consumers(root))
    assert report.error == ""
    assert report.results == []


def test_bare_section_marker_with_drifted_punctuation_is_dropped_but_counted(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md`: § How to Decide._\n",
    )
    report = scan(str(root), _consumers(root))
    assert report.results == []
    assert report.dropped_section_lines == 1


def _make_unreadable(monkeypatch, path: Path) -> None:
    real_open = open
    target = os.path.normpath(str(path))

    def _open(file, *args, **kwargs):
        if os.path.normpath(str(file)) == target:
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(gate_mod, "open", _open, raising=False)


def test_missing_consumer_is_skipped_and_unreadable_one_forces_exit_2_through_main(
    tmp_path, monkeypatch, capsys
):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n"
    )
    consumers = _consumers(root) + [str(root / "skills" / "nonexistent" / "SKILL.md")]
    report = scan(str(root), consumers)
    assert report.error == ""
    assert len(report.skipped) == 1
    assert len(report.results) == 1

    _make_unreadable(monkeypatch, root / "skills" / "review" / "SKILL.md")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    captured = capsys.readouterr()
    assert "SKIPPED (unreadable)" in captured.err
    assert "skills/review/SKILL.md" in captured.err.replace("\\", "/")
    assert "ok=1" in captured.out


def test_skipped_consumer_exit_2_outranks_a_dead_anchor(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § Nonexistent Heading._\n"
    )
    _make_unreadable(monkeypatch, root / "skills" / "review" / "SKILL.md")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    assert "DEAD" in capsys.readouterr().out


def test_unreadable_cited_file_exits_2_not_a_traceback(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n"
    )
    _make_unreadable(monkeypatch, root / "snippets" / "doctrine-a.md")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    assert "doctrine-a.md" in capsys.readouterr().err


def test_unlistable_directory_exits_2_in_both_modes(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n"
    )
    locked = root / "skills" / "locked"
    locked.mkdir()
    real_scandir = os.scandir

    def _scandir(path="."):
        if os.path.normpath(str(path)) == os.path.normpath(str(locked)):
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", _scandir)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    for argv in ([], ["--list"]):
        assert main(argv) == 2
        assert f"SKIPPED (unreadable): {locked}" in capsys.readouterr().err


def test_unreadable_manifest_exits_2_not_a_traceback(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n"
    )
    manifest = root / "doctrine-surfaces.json"
    manifest.write_text("{}", encoding="utf-8")
    _make_unreadable(monkeypatch, manifest)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    assert "cannot be read" in capsys.readouterr().err


_DEAD_CITATION = "_See `coordinator/snippets/doctrine-a.md` § Nonexistent Heading._\n"


def test_symlinked_skill_directory_is_scanned_once_despite_a_cycle(
    tmp_path, monkeypatch, capsys
):
    root = _make_tree(tmp_path, "# plan\n")
    outside = tmp_path / "linked-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text(_DEAD_CITATION, encoding="utf-8")
    try:
        os.symlink(outside, root / "skills" / "linked", target_is_directory=True)
        os.symlink(outside, outside / "loop", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 1
    out = capsys.readouterr().out
    assert "skills/linked/SKILL.md:1" in out
    assert "dead=1 " in out


def test_trailing_separator_on_plugin_root_keeps_reported_paths_relative(
    tmp_path, monkeypatch, capsys
):
    root = _make_tree(tmp_path, _DEAD_CITATION)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root) + os.sep)
    assert main([]) == 1
    assert " skills/plan/SKILL.md:1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "rel",
    ["skills/other/SKILL.md", "commands/some-command.md", "skills/plan/refs/deep/residue.md"],
)
def test_default_run_checks_every_skill_and_command_file(tmp_path, monkeypatch, capsys, rel):
    root = _make_tree(tmp_path, "# plan\n")
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_DEAD_CITATION, encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))

    assert main([]) == 1
    assert f"{rel}:1" in capsys.readouterr().out
    assert main(["--list"]) == 0
    assert rel in capsys.readouterr().out.replace("\\", "/")


def test_no_files_is_nothing_checked(tmp_path, monkeypatch, capsys):
    root = tmp_path / "bare-plugin-root"
    root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    captured = capsys.readouterr()
    assert "nothing was checked" in captured.err
    assert "summary: total=0" in captured.out


@pytest.mark.parametrize(
    "body",
    [
        "# no citations\n",
        "_See `OVERVIEW.md` § Some Cluster._\n",
        "_See ~/.claude/CLAUDE.md § Anything At All._\n",
        "_See `coordinator/snippets/doctrine-a.md` (formerly § Old Heading)._\n",
    ],
    ids=["none", "only-unresolved", "only-qualified", "only-historical"],
)
def test_run_with_no_ok_and_no_dead_exits_2(tmp_path, monkeypatch, capsys, body):
    root = _make_tree(tmp_path, body)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    captured = capsys.readouterr()
    assert "nothing was checked" in captured.err
    assert "summary:" in captured.out


def test_all_consumers_missing_is_could_not_check_not_a_clean_zero(tmp_path):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n"
    )
    consumers = [
        str(root / "skills" / "gone-a" / "SKILL.md"),
        str(root / "skills" / "gone-b" / "SKILL.md"),
    ]
    report = scan(str(root), consumers)
    assert report.error != ""
    assert "consumer" in report.error.lower()
    assert len(report.skipped) == 2
    assert report.results == []


# --- UNRESOLVED ---------------------------------------------------------------

def test_unresolved_path_is_reported_but_not_fatal(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path,
        "_See `OVERVIEW.md` § Some Cluster._\n"
        "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n",
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    rc = main([])
    assert rc == 0
    out = capsys.readouterr().out
    assert "UNRESOLVED" in out
    assert "unresolved=1" in out
    assert "dead=0" in out


def test_qualified_global_tilde_path_when_no_manifest(tmp_path):
    root = _make_tree(tmp_path, "_See ~/.claude/CLAUDE.md § Anything At All._\n")
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["QUALIFIED"]


def test_qualified_global_word_marker_when_path_does_not_resolve(tmp_path):
    root = _make_tree(
        tmp_path, "_See the global doctrine.md § Operating Assumptions (global)._\n"
    )
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["QUALIFIED"]


def test_manifest_absent_is_not_an_error_and_notes_it(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path,
        "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n"
        "_See ~/.claude/CLAUDE.md § Anything At All._\n",
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    rc = main([])
    assert rc == 0
    captured = capsys.readouterr()
    assert "ok=1" in captured.out
    assert "qualified=1" in captured.out
    assert "no doctrine-surface manifest" in captured.err


def test_manifest_absent_still_exits_1_on_a_dead_anchor(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § Nonexistent._\n"
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 1
    assert "dead=1" in capsys.readouterr().out


def _valid_manifest_payload():
    return {
        "schema_version": 1,
        "surfaces": [
            "coordinator/snippets/doctrine-a.md",
            "global-doctrine/CLAUDE.md",
        ],
        "aliases": {"~/.claude/CLAUDE.md": "global-doctrine/CLAUDE.md"},
    }


def test_valid_manifest_makes_an_alias_citation_checkable_OK(tmp_path, monkeypatch):
    root = _make_tree(tmp_path, "_See ~/.claude/CLAUDE.md § Engineering Defaults._\n")
    _write_manifest(tmp_path, monkeypatch, _valid_manifest_payload())
    report = scan(str(root), _consumers(root))
    assert report.error == ""
    assert [r.kind for r in report.results] == ["OK"]
    assert report.results[0].value == "Engineering Defaults"


def test_valid_manifest_makes_an_alias_citation_checkable_DEAD(tmp_path, monkeypatch):
    root = _make_tree(tmp_path, "_See ~/.claude/CLAUDE.md § No Such Heading._\n")
    _write_manifest(tmp_path, monkeypatch, _valid_manifest_payload())
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["DEAD"]


def test_valid_manifest_emits_no_absent_note(tmp_path, monkeypatch):
    root = _make_tree(tmp_path, "_See ~/.claude/CLAUDE.md § Engineering Defaults._\n")
    _write_manifest(tmp_path, monkeypatch, _valid_manifest_payload())
    report = scan(str(root), _consumers(root))
    assert report.notes == []


def test_unparseable_manifest_exits_2(tmp_path, monkeypatch, capsys):
    root = _make_tree(tmp_path, "_See `coordinator/snippets/doctrine-a.md` § X._\n")
    _write_manifest(tmp_path, monkeypatch, "{not json at all")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    assert "unparseable JSON" in capsys.readouterr().err


def test_wrong_schema_version_manifest_exits_2(tmp_path, monkeypatch, capsys):
    root = _make_tree(tmp_path, "_See `coordinator/snippets/doctrine-a.md` § X._\n")
    payload = _valid_manifest_payload()
    payload["schema_version"] = 2
    _write_manifest(tmp_path, monkeypatch, payload)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    assert "unknown schema_version" in capsys.readouterr().err


def test_manifest_missing_schema_version_exits_2(tmp_path, monkeypatch, capsys):
    root = _make_tree(tmp_path, "_See `coordinator/snippets/doctrine-a.md` § X._\n")
    payload = _valid_manifest_payload()
    del payload["schema_version"]
    _write_manifest(tmp_path, monkeypatch, payload)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    assert "unknown schema_version" in capsys.readouterr().err


def test_manifest_surfaces_entry_missing_from_disk_exits_2(tmp_path, monkeypatch, capsys):
    root = _make_tree(tmp_path, "_See `coordinator/snippets/doctrine-a.md` § X._\n")
    payload = _valid_manifest_payload()
    payload["surfaces"].append("coordinator/snippets/vanished.md")
    _write_manifest(tmp_path, monkeypatch, payload)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    err = capsys.readouterr().err
    assert "missing from disk" in err
    assert "vanished.md" in err


def test_manifest_alias_target_missing_from_disk_exits_2_with_alias_wording(
    tmp_path, monkeypatch, capsys
):
    root = _make_tree(tmp_path, "_See `coordinator/snippets/doctrine-a.md` § X._\n")
    payload = _valid_manifest_payload()
    payload["aliases"]["~/.claude/CLAUDE.md"] = "global-doctrine/vanished-alias-target.md"
    _write_manifest(tmp_path, monkeypatch, payload)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    err = capsys.readouterr().err
    assert "missing from disk" in err
    assert "~/.claude/CLAUDE.md" in err
    assert "vanished-alias-target.md" in err
    assert "surfaces entry" not in err


def test_manifest_malformed_shape_exits_2(tmp_path, monkeypatch, capsys):
    root = _make_tree(tmp_path, "_See `coordinator/snippets/doctrine-a.md` § X._\n")
    _write_manifest(tmp_path, monkeypatch, {"schema_version": 1, "surfaces": "not-a-list"})
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 2
    assert "malformed" in capsys.readouterr().err


def test_missing_plugin_root_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "nowhere"))
    assert main([]) == 2
    assert "plugin root not found" in capsys.readouterr().err


def test_main_exit_code_0_on_clean(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n"
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 0
    assert "dead=0" in capsys.readouterr().out


def test_main_exit_code_1_on_dead(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § Nonexistent Heading._\n"
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 1
    out = capsys.readouterr().out
    assert "DEAD" in out
    assert "dead=1" in out


def test_main_list_mode(tmp_path, monkeypatch, capsys):
    root = _make_tree(
        tmp_path, "_See `coordinator/snippets/doctrine-a.md` § How to Decide._\n"
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main(["--list"]) == 0
    out = capsys.readouterr().out.replace("\\", "/")
    listed = [line[len(str(root)) + 1:] for line in out.splitlines()]
    assert listed == ["skills/plan/SKILL.md", "skills/review/SKILL.md"]


def test_main_list_mode_does_not_require_any_doctrine_file(tmp_path, monkeypatch, capsys):
    root = tmp_path / "bare-plugin-root"
    (root / "commands").mkdir(parents=True)
    (root / "commands" / "c.md").write_text("# c\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main(["--list"]) == 0
    assert "c.md" in capsys.readouterr().out


def test_main_list_mode_with_no_files_exits_2(tmp_path, monkeypatch, capsys):
    root = tmp_path / "bare-plugin-root"
    root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main(["--list"]) == 2
    assert "nothing was checked" in capsys.readouterr().err


def test_plugin_root_claude_plugin_root_env_wins_verbatim(monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/some/explicit/plugin/root")
    assert _plugin_root() == "/some/explicit/plugin/root"


def test_plugin_root_unset_resolves_via_content_root(monkeypatch):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(
        "coordinator_core.ops.verify_skill_anchor_links.read_content_root",
        lambda: "/scratch/content-root",
    )
    assert _plugin_root() == os.path.join("/scratch/content-root", "coordinator")


def test_plugin_root_unset_and_unresolvable_exits_2(monkeypatch, capsys):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(
        "coordinator_core.ops.verify_skill_anchor_links.read_content_root",
        lambda: "",
    )
    with pytest.raises(SystemExit) as exc_info:
        _plugin_root()
    assert exc_info.value.code == 2
    assert "cannot resolve the coordinator root" in capsys.readouterr().err


# --- citation forms -----------------------------------------------------------


@pytest.mark.parametrize(
    "citation",
    [
        "`${CLAUDE_PLUGIN_ROOT}/snippets/doctrine-a.md` § How to Decide",
        "`doctrine-a.md` § How to Decide",
        "`snippets/doctrine-a.md` § \"How to Decide\"",
        "[A](../../snippets/doctrine-a.md) § How to Decide",
        "([A](../../snippets/doctrine-a.md) § How to Decide)",
    ],
)
def test_citation_form_is_tested_against_the_cited_file(tmp_path, citation):
    root = _make_tree(tmp_path, f"See {citation}.\n")
    report = scan(str(root), _consumers(root))
    assert [(r.kind, r.value) for r in report.results] == [("OK", "How to Decide")]


@pytest.mark.parametrize(
    "citation",
    [
        "`${CLAUDE_PLUGIN_ROOT}/snippets/doctrine-a.md` § Gone",
        "`doctrine-a.md` § Gone",
        "[A](../../snippets/doctrine-a.md) § Gone",
    ],
)
def test_citation_form_with_an_absent_heading_is_dead(tmp_path, citation):
    root = _make_tree(tmp_path, f"See {citation}.\n")
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["DEAD"]


def test_plugin_root_variable_path_is_reported_as_written(tmp_path, monkeypatch, capsys):
    cited = "${CLAUDE_PLUGIN_ROOT}/snippets/doctrine-a.md"
    root = _make_tree(tmp_path, f"See `{cited}` § Gone.\n")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == 1
    assert f" {cited} § Gone" in capsys.readouterr().out


def test_bare_basename_shared_by_two_files_is_not_guessed(tmp_path):
    root = _make_tree(tmp_path, "See `doctrine-a.md` § How to Decide.\n")
    (root / "docs").mkdir()
    (root / "docs" / "doctrine-a.md").write_text(DOCTRINE_A)
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["UNRESOLVED"]


def test_heading_with_an_underscore_is_matched_and_italic_close_still_ends_it(tmp_path):
    root = _make_tree(
        tmp_path,
        "_See `doctrine-a.md` § Awaiting_gate aging_\n"
        "_See `doctrine-a.md` § Awaiting_gate gone_\n",
    )
    (root / "snippets" / "doctrine-a.md").write_text("## Awaiting_gate aging\n")
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["OK", "DEAD"]


@pytest.mark.parametrize(
    "section, kind", [("Engineering Defaults", "OK"), ("Gone", "DEAD")]
)
def test_global_claude_md_is_checked_through_the_alias(
    tmp_path, monkeypatch, section, kind
):
    root = _make_tree(tmp_path, f"(`global CLAUDE.md § {section}`).\n")
    _write_manifest(
        tmp_path,
        monkeypatch,
        {
            "schema_version": 1,
            "surfaces": [],
            "aliases": {"~/.claude/CLAUDE.md": "global-doctrine/CLAUDE.md"},
        },
    )
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == [kind]


@pytest.mark.parametrize(
    "citation, code",
    [("§ Invoke Gating)", 0), ("§ Invoke Nonsense)", 1)],
)
def test_main_accepts_a_heading_start_and_refuses_an_unknown_one(
    tmp_path, monkeypatch, capsys, citation, code
):
    root = _make_tree(tmp_path, f"(`spike/SKILL.md {citation}\n")
    (root / "skills" / "spike").mkdir()
    (root / "skills" / "spike" / "SKILL.md").write_text(
        "## Invoke Gating — Structural, Not Self-Classified\n", encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert main([]) == code
    out = capsys.readouterr().out
    assert f"ok={1 - code} " in out
    assert f"dead={code} " in out


_HEADINGS = """## Chunking rules (Phase 0 step 3)

## Invoke Gating — Structural, Not Self-Classified

## Phase 8 — Repo onboarding

### A.3 — Sequencing

## The `plan⇄spike` back-edge

## Gateway rules

## coordinator:review routing
"""


@pytest.mark.parametrize(
    "tail, heading",
    [
        ("Chunking rules", "Chunking rules (Phase 0 step 3)"),
        ("Chunking rules; then", "Chunking rules (Phase 0 step 3)"),
        ("Invoke Gating. Then", "Invoke Gating — Structural, Not Self-Classified"),
        ("invoke gating", "Invoke Gating — Structural, Not Self-Classified"),
        ("`Invoke` Gating", "Invoke Gating — Structural, Not Self-Classified"),
        ('"Invoke Gating" then', "Invoke Gating — Structural, Not Self-Classified"),
        ("The plan⇄spike back-edge`), then", "The `plan⇄spike` back-edge"),
        ("The `plan⇄spike` back-edge), then", "The `plan⇄spike` back-edge"),
        ("Phase 8 and follow it as this phase", "Phase 8 — Repo onboarding"),
        ("A.3 governs", "A.3 — Sequencing"),
        ("A.3). This branch", "A.3 — Sequencing"),
    ],
)
def test_citation_naming_the_start_of_a_heading_is_ok(tmp_path, tail, heading):
    opener = "`" if tail.count("`") % 2 else ""
    root = _make_tree(tmp_path, f"({opener}snippets/doctrine-a.md § {tail}\n")
    (root / "snippets" / "doctrine-a.md").write_text(_HEADINGS, encoding="utf-8")
    report = scan(str(root), _consumers(root))
    assert [(r.kind, r.value) for r in report.results] == [("OK", heading)]


@pytest.mark.parametrize(
    "tail",
    [
        "Invoke Nonsense",
        "Invoke the gate",
        "Gate",
        "Chunk",
        "Structural, Not Self-Classified",
        "Only In File B",
        "``",
        "A",
        "Phase 8.1",
        "coordinator:plan",
    ],
)
def test_citation_no_heading_starts_with_stays_dead(tmp_path, tail):
    root = _make_tree(tmp_path, f"See snippets/doctrine-a.md § {tail}\n")
    (root / "snippets" / "doctrine-a.md").write_text(_HEADINGS, encoding="utf-8")
    report = scan(str(root), _consumers(root))
    assert [r.kind for r in report.results] == ["DEAD"]
