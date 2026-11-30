
from __future__ import annotations

import importlib.util
from pathlib import Path

from coordinator_core.git import published_tree_classification as ptc

_REPO_ROOT = Path(__file__).resolve().parents[3]

_PORTABLE_TWO_ROWS = (
    "agent-klabauter|mirror|publish-mirror:agent_klabauter|coordinator_core|"
    "coordinator_core||foo.py,bar,!baz\n"
    "agent-klabauter-coordinator-bin|mirror|publish-mirror:agent_klabauter|"
    "coordinator/bin|coordinator/bin||setup.py\n"
)

_DECLARATIONS_ONE_DENY = """
rows:
  agent-klabauter:
    deny:
      - quux
      - name: also-denied
"""


def test_touched_published_names_empty_when_nothing_touched():
    assert ptc.touched_published_names(["docs/reference/x.md", "setup/y.yaml"]) == {}


def test_touched_published_names_finds_top_level_name_under_each_subdir():
    touched = ptc.touched_published_names(
        [
            "coordinator_core/newmod.py",
            "coordinator_core/ops/thing.py",
            "coordinator/bin/newcli.py",
            "unrelated/file.py",
        ]
    )
    assert touched == {
        "agent-klabauter": frozenset({"newmod.py", "ops"}),
        "agent-klabauter-coordinator-bin": frozenset({"newcli.py"}),
    }


def test_touched_published_names_ignores_bare_subdir_entry():
    assert ptc.touched_published_names(["coordinator_core"]) == {}


def test_field7_inclusions_splits_and_drops_empty_and_bang_entries():
    inclusions = ptc.field7_inclusions(_PORTABLE_TWO_ROWS, "agent-klabauter")
    assert inclusions == frozenset({"foo.py", "bar"})


def test_field7_inclusions_empty_for_absent_row():
    assert ptc.field7_inclusions(_PORTABLE_TWO_ROWS, "no-such-row") == frozenset()


def test_deny_names_reads_str_and_mapping_entries():
    assert ptc.deny_names(_DECLARATIONS_ONE_DENY, "agent-klabauter") == frozenset(
        {"quux", "also-denied"}
    )


def test_deny_names_empty_for_absent_row():
    assert ptc.deny_names(_DECLARATIONS_ONE_DENY, "no-such-row") == frozenset()


def test_unclassified_refuses_touched_name_not_in_field7_or_deny():
    touched = {"agent-klabauter": frozenset({"newmod.py"})}
    reads = {ptc.PORTABLE_PATH: _PORTABLE_TWO_ROWS, ptc.DECLARATIONS_PATH: _DECLARATIONS_ONE_DENY}
    result = ptc.unclassified(touched, reads.get)
    assert result == [("agent-klabauter", "newmod.py")]


def test_unclassified_allows_name_present_in_field7():
    touched = {"agent-klabauter": frozenset({"foo.py"})}
    reads = {ptc.PORTABLE_PATH: _PORTABLE_TWO_ROWS, ptc.DECLARATIONS_PATH: _DECLARATIONS_ONE_DENY}
    result = ptc.unclassified(touched, reads.get)
    assert result == []


def test_unclassified_allows_name_present_in_deny():
    touched = {"agent-klabauter": frozenset({"quux"})}
    reads = {ptc.PORTABLE_PATH: _PORTABLE_TWO_ROWS, ptc.DECLARATIONS_PATH: _DECLARATIONS_ONE_DENY}
    result = ptc.unclassified(touched, reads.get)
    assert result == []


def test_unclassified_does_not_read_declarations_when_field7_covers_everything():
    calls = []

    def read_landing(rel):
        calls.append(rel)
        if rel == ptc.PORTABLE_PATH:
            return _PORTABLE_TWO_ROWS
        raise AssertionError(f"deny yaml should not be read: {rel}")

    touched = {"agent-klabauter": frozenset({"foo.py"})}
    result = ptc.unclassified(touched, read_landing)
    assert result == []
    assert calls == [ptc.PORTABLE_PATH]


def test_unclassified_no_refusal_when_landing_portable_missing():
    touched = {"agent-klabauter": frozenset({"newmod.py"})}
    result = ptc.unclassified(touched, lambda rel: None)
    assert result == []


def test_unclassified_no_refusal_when_landing_declarations_missing():
    touched = {"agent-klabauter": frozenset({"newmod.py"})}
    reads = {ptc.PORTABLE_PATH: _PORTABLE_TWO_ROWS}
    result = ptc.unclassified(touched, reads.get)
    assert result == []


def test_rows_and_allowlist_field_parity_with_generator():
    """AC10: load the generator by file path (no spawn) and assert its
    `_ROWS` / `_ALLOWLIST_FIELD` equal this module's duplicates."""
    generator_path = _REPO_ROOT / "coordinator" / "bin" / "publish-allowlist-generate.py"
    spec = importlib.util.spec_from_file_location(
        "publish_allowlist_generate_parity", generator_path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert tuple(module._ROWS) == ptc._ROWS
    assert module._ALLOWLIST_FIELD == ptc._ALLOWLIST_FIELD


def test_with_inclusions_admits_names_sorted_and_keeps_exclusions_and_other_rows():
    out = ptc.with_inclusions(_PORTABLE_TWO_ROWS, {"agent-klabauter": ["alpha", "bar"]})
    assert out.splitlines()[0].endswith("||alpha,bar,foo.py,!baz")
    assert out.splitlines()[1] == _PORTABLE_TWO_ROWS.splitlines()[1]
    assert out.endswith("\n")


def test_with_inclusions_no_additions_is_identity():
    assert ptc.with_inclusions(_PORTABLE_TWO_ROWS, {}) == _PORTABLE_TWO_ROWS


def test_mirror_source_path_maps_every_spelling_to_the_agent_klabauter_path():
    for spelling in (
        "C:/dev/agent-klabauter/coordinator/bin/x.py",
        r"C:\dev\agent-klabauter\coordinator\bin\x.py",
        "/home/u/agent-klabauter/coordinator/bin/x.py",
        "../agent-klabauter/coordinator/bin/x.py",
        "coordinator/bin/x.py",
    ):
        assert ptc.mirror_source_path(spelling, "agent-klabauter") == "coordinator/bin/x.py"
    assert ptc.mirror_source_path("D:/k/agent-klabauter/coordinator_core/a/b.py", "agent-klabauter") == (
        "coordinator_core/a/b.py"
    )


def test_mirror_source_path_refuses_klabauter_only_and_foreign_owner():
    assert ptc.mirror_source_path("C:/dev/agent-klabauter/README.md", "agent-klabauter") is None
    assert ptc.mirror_source_path("C:/dev/agent-klabauter/coordinator/other/x.py", "agent-klabauter") is None
    assert ptc.mirror_source_path("C:/dev/elsewhere/coordinator/bin/x.py", "agent-klabauter") is None
    assert ptc.mirror_source_path("coordinator/bin/x.py", "some-other-repo") is None
