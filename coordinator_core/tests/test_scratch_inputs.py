"""coordinator_core.scratch_inputs: data files, data keys and state/scratch, both sides of each decision."""

from __future__ import annotations

import json

import pytest

from coordinator_core import scratch_inputs as mod
from coordinator_core.scratch_inputs import InputRead

ROOT = "/srv/sroot"
KW = {"repo_root": "/srv/repo", "scratch_root": ROOT}


def data(text, rel="tools/x/clone_inputs.json", **kw):
    return mod.data_reads(rel, text, **{**KW, **kw})


def found(value, rel="cfg/inputs.json", key="path", **kw):
    return data(json.dumps({key: value}), rel, **kw)


def code(text, rel="pkg/a.py", **kw):
    return mod.code_reads(rel, text, **{**KW, **kw})


def test_object_under_inputs_lists_only_scratch_entries_with_key_paths():
    text = json.dumps(
        {
            "inputs": {
                "acc_breach": {"env": "LIKENESS_ACC_BREACH", "rel": "scratch/acc-breach"},
                "kept": {"env": "LIKENESS_KEPT", "rel": "state/likeness/kept"},
                "other": {"rel": "state/scratch/other"},
            }
        }
    )

    assert data(text) == [
        InputRead(None, "inputs.acc_breach.rel", "scratch/acc-breach"),
        InputRead(None, "inputs.other.rel", "state/scratch/other"),
    ]


def test_top_level_list_of_objects():
    text = json.dumps([{"rel": "state/likeness/a"}, {"rel": "scratch/b"}])

    assert data(text) == [InputRead(None, "[1].rel", "scratch/b")]


@pytest.mark.parametrize(
    "rel, text",
    [
        ("c/inputs.yaml", "model:\n  path: scratch/m.bin\n"),
        ("c/inputs.yml", "model:\n  path: scratch/m.bin\n"),
        ("c/inputs.toml", "[model]\npath = 'scratch/m.bin'\n"),
    ],
)
def test_yaml_and_toml(rel, text):
    assert data(text, rel) == [InputRead(None, "model.path", "scratch/m.bin")]


@pytest.mark.parametrize("key", ["output_dir", "outputDir", "log-path", "build_root", "scratchDir", "cache"])
def test_output_keys_are_skipped(key):
    assert found("scratch/x", key=key) == []


def test_output_word_rules_the_list_below_it():
    assert found(["scratch/x"], key="outputs") == []
    assert found(["scratch/x"], key="paths") == [InputRead(None, "paths[0]", "scratch/x")]


def test_a_file_and_keys_that_name_no_input_are_skipped():
    assert data('{"path": "scratch/x"}', "c/notes.json") == []
    assert data('{"modelPath": "scratch/x"}', "c/notes.json") == [InputRead(None, "modelPath", "scratch/x")]


@pytest.mark.parametrize(
    "value, shown",
    [
        ("${repos.x}/scratch/a", "${repos.x}/scratch/a"),
        ("$ROOT/state/scratch/a", "$ROOT/state/scratch/a"),
        ("{root}/scratch/a", "{root}/scratch/a"),
        ("%ROOT%\\scratch\\a", "%ROOT%/scratch/a"),
        ("${paths.scratch_root}/a", "${paths.scratch_root}/a"),
    ],
)
def test_a_leading_variable_is_kept(value, shown):
    assert found(value) == [InputRead(None, "path", shown)]


def test_a_variable_with_no_scratch_below_it_is_silent():
    assert found("${repos.x}/data/a") == []


def test_windows_value_under_a_drive_letter_root():
    assert found("D:\\Work\\Temp-Root\\m.bin", scratch_root="d:/work/temp-root") == [
        InputRead(None, "path", "d:/work/temp-root/m.bin")
    ]
    assert found("D:\\Work\\Temp-Rootless\\m.bin", scratch_root="d:/work/temp-root") == []


@pytest.mark.parametrize("value", ["scratch/warp/a", "state/scratchpad/a", "mystate/scratchy/a", "scratch/a\nscratch/b"])
def test_exempt_partial_and_multiline_values_are_silent(value):
    assert found(value) == []


def test_another_repos_absolute_state_scratch_is_listed_once():
    assert found("/srv/other/state/scratch/a") == [InputRead(None, "path", "/srv/other/state/scratch/a")]


@pytest.mark.parametrize(
    "rel, text",
    [("a.json", "{scratch"), ("a.yaml", "a: [scratch"), ("a.toml", "= scratch"), ("a.json", "[" * 100000)],
)
def test_unparseable_is_none(rel, text):
    assert data(text, rel) is None


def test_yaml_of_two_documents_and_an_alias_cycle():
    two = "model: scratch/a\n---\nmodel: scratch/b\n"
    cycle = "inputs: &a\n  rel: scratch/c\n  again: *a\n"

    assert [r.path for r in data(two, "m.yaml")] == ["scratch/a", "scratch/b"]
    assert data(cycle, "m.yaml") == [InputRead(None, "inputs.rel", "scratch/c")]


@pytest.mark.parametrize(
    "rel, expected", [("a.JSON", True), ("a.yml", True), ("a.toml", True), ("a.py", False), ("a.md", False)]
)
def test_data_scannable(rel, expected):
    assert mod.data_scannable(rel) is expected


@pytest.mark.parametrize(
    "text, shown, line",
    [
        ("x = 1\nopen('state/scratch/m')", "state/scratch/m", 2),
        ("open('state\\\\scratch\\\\m')", "state/scratch/m", 1),
        ("x = 1\n(repo / 'state' / 'scratch' / 'm').read_bytes()", "state/scratch/m", 2),
        ("open(os.path.join(repo, 'state', 'scratch', 'm'))", "state/scratch/m", 1),
        ("open(os.path.join(repo, 'state',\n    'scratch', 'm'))\nopen('scratch/n')", "state/scratch/m", 1),
    ],
)
def test_state_scratch_in_python(text, shown, line):
    assert InputRead(line, None, shown) in code(text)


def test_plain_and_state_scratch_reads_are_listed_once_each():
    assert code("open('scratch/a')\nopen('state/scratch/b')") == [
        InputRead(1, None, "scratch/a"),
        InputRead(2, None, "state/scratch/b"),
    ]


@pytest.mark.parametrize("path", ["mystate/scratch/m", "state/scratchpad/m"])
def test_state_scratch_matches_whole_segments_only(path):
    assert code(f"open('{path}')") == []


@pytest.mark.parametrize("root", [ROOT, "/srv/x/state/scratch"])
def test_absolute_state_scratch_is_listed_once(root):
    assert code("open('/srv/x/state/scratch/a')", scratch_root=root) == [
        InputRead(1, None, "/srv/x/state/scratch/a")
    ]


@pytest.mark.parametrize(
    "key, expected",
    [
        ("stores.demo.path", True),
        ("stores.scratch_build.path", True),
        ("paths.data_root", True),
        ("paths.durable_root", True),
        ("demo.model", True),
        ("paths.scratch_root", False),
        ("paths.build_root", False),
        ("demo.staging_dir", False),
        ("demo.logs", False),
        ("demo.provenance.source", False),
        ("repos.x", False),
        ("engine.working_repos.x", False),
        ("external_workspaces.x.path", False),
        ("plugin.mirrors.x", False),
        ("publish.x", False),
        ("repo_bundle.x", False),
    ],
)
def test_is_data_key(key, expected):
    assert mod.is_data_key(key) is expected


def test_looks_secret():
    assert mod.looks_secret("scratch/AKIA" + "A" * 16)
    assert not mod.looks_secret("scratch/model.bin")
