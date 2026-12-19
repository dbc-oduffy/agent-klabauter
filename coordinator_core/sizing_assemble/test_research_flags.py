"""Tests for `sizing-assemble --research-*`: the flags write a schema-valid `research:` block."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete
import yaml

import coordinator_core.sizing_assemble as sa
from coordinator_core.frontmatter.schema_validate import validate_frontmatter
from coordinator_core.session import record_homes

_NAME = "2026-10-08-r.yaml"


def _rel(repo: Path) -> str:
    return Path(record_homes.record_path(str(repo), "sizings", _NAME)).relative_to(repo).as_posix()


_SCHEMA = (
    Path(sa.__file__).resolve().parent.parent / "frontmatter" / "schemas" / "sizing-object.schema.json"
)
_DRAFT = """schema: sizing-object
intent: "Research the thing"
estimate:
  tshirt: XS
  provisional: true
route: dispatch
detents: []
fork: null
xl_exit: null
status: draft
premise:
  provenance: unrecorded
  evidence: PLACEHOLDER - cite the evidence
deliverable_id: null
"""


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    Path(record_homes.record_path(str(tmp_path), "sizings", _NAME)).parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run(repo: Path, *extra: str) -> tuple[int, dict]:
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(_DRAFT, encoding="utf-8")
    rel = _rel(repo)
    code = sa.main(["--tshirt", "XS", "--interaction-mode", "pm", "--write", rel, "--json", *extra])
    return code, yaml.safe_load(path.read_text(encoding="utf-8"))


def test_full_flag_set_writes_a_schema_valid_block(repo: Path) -> None:
    code, doc = _run(
        repo,
        "--research-class", "corpus",
        "--research-appetite", "large",
        "--research-source", "web",
        "--research-source", "repo",
        "--research-source", "web",
        "--research-depth", "deeper",
        "--research-target", "repo=coordinator_core/ops",
        "--research-target", "web=https://example.com/a=b",
    )
    assert code == sa.EXIT_OK
    assert doc["research"] == {
        "value_class": "corpus",
        "appetite": "large",
        "sources": ["web", "repo"],
        "depth": "deeper",
        "targets": [
            {"source": "repo", "ref": "coordinator_core/ops"},
            {"source": "web", "ref": "https://example.com/a=b"},
        ],
    }
    assert validate_frontmatter(doc, _SCHEMA) == []


def test_only_given_keys_are_written(repo: Path) -> None:
    code, doc = _run(repo, "--research-class", "scouts")
    assert code == sa.EXIT_OK
    assert doc["research"] == {"value_class": "scouts"}


# Resolver is stubbed here; the real registry read is covered by tests/test_research_targets_view.py.
@pytest.fixture()
def registered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    from coordinator_core import machine_resolver as mr

    clone = (tmp_path / "clones" / "Glean").as_posix()
    rows = [{"key": "research_glean", "path": clone}]
    monkeypatch.setattr(mr, "research_targets", lambda: rows)
    monkeypatch.setattr(
        mr, "resolve_research_target",
        lambda name: clone if name in ("research_glean", "glean") else None,
    )
    return clone


@pytest.mark.parametrize("ref", ["research_glean", "glean"])
def test_registered_key_lands_as_its_path(repo: Path, registered: str, ref: str) -> None:
    code, doc = _run(repo, "--research-class", "corpus", "--research-target", f"repo={ref}")
    assert code == sa.EXIT_OK
    assert doc["research"]["targets"] == [{"source": "repo", "ref": registered}]


def test_unregistered_bare_token_is_refused_with_the_key_list(
    repo: Path, registered: str, capsys: pytest.CaptureFixture[str]
) -> None:
    import re

    from coordinator_core.ops.dispatch_emit.ask_contract import RESEARCH_TARGET_REFUSAL_RE

    code, doc = _run(repo, "--research-class", "corpus", "--research-target", "repo=nope")
    assert code == sa.EXIT_USAGE
    assert "research" not in doc
    err = capsys.readouterr().err
    assert (
        "--research-target repo=nope: not a registered research target; "
        "pass a path, one of: research_glean, or a repo registered in the repos registry"
    ) in err
    assert re.search(RESEARCH_TARGET_REFUSAL_RE[1:-2], err, re.IGNORECASE)


def test_bare_registered_repo_name_resolves_through_repos_registry(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reg = tmp_path / "reg"
    reg.mkdir()
    clone = (tmp_path / "example-game-repo").as_posix()
    (reg / "registry.toml").write_text(f'[repos]\nclaude-unreal-example-game-repo = "{clone}"\n', encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    code, doc = _run(
        repo, "--research-class", "corpus", "--research-target", "repo=example-game-workbench-repo"
    )
    assert code == sa.EXIT_OK
    assert doc["research"]["targets"] == [{"source": "repo", "ref": clone}]
    code, _ = _run(repo, "--research-class", "corpus", "--research-target", "repo=not-registered")
    assert code == sa.EXIT_USAGE


def test_unregistered_bare_token_with_empty_registry_says_none_registered(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from coordinator_core import machine_resolver as mr

    monkeypatch.setattr(mr, "research_targets", lambda: [])
    monkeypatch.setattr(mr, "resolve_research_target", lambda name: None)
    code, _ = _run(repo, "--research-class", "corpus", "--research-target", "repo=nope")
    assert code == sa.EXIT_USAGE
    assert "pass a path, one of: none registered, or a repo registered" in capsys.readouterr().err


def test_bare_existing_directory_passes_through(repo: Path, registered: str) -> None:
    (repo / "localdir").mkdir()
    code, doc = _run(repo, "--research-class", "corpus", "--research-target", "repo=localdir")
    assert code == sa.EXIT_OK
    assert doc["research"]["targets"] == [{"source": "repo", "ref": "localdir"}]


def test_path_shaped_repo_refs_are_unchanged(repo: Path, registered: str) -> None:
    code, doc = _run(
        repo, "--research-class", "corpus",
        "--research-target", "repo=a/b", "--research-target", "repo=coordinator_core/ops",
    )
    assert code == sa.EXIT_OK
    assert [t["ref"] for t in doc["research"]["targets"]] == ["a/b", "coordinator_core/ops"]


def test_research_appetite_never_touches_top_level_appetite(repo: Path) -> None:
    code, doc = _run(repo, "--research-class", "unblock", "--research-appetite", "small")
    assert code == sa.EXIT_OK
    assert "appetite" not in doc
    assert doc["research"]["appetite"] == "small"


def test_research_depth_deep_is_accepted(repo: Path) -> None:
    code, doc = _run(repo, "--research-class", "corpus", "--research-depth", "deep")
    assert code == sa.EXIT_OK
    assert doc["research"]["depth"] == "deep"


def test_no_research_flags_writes_no_research_key(repo: Path) -> None:
    code, doc = _run(repo)
    assert code == sa.EXIT_OK
    assert "research" not in doc


@pytest.mark.parametrize(
    "flags",
    [
        ("--research-class", "bogus"),
        ("--research-class", "deep"),
        ("--research-class", "unblock", "--research-appetite", "huge"),
        ("--research-class", "unblock", "--research-source", "dns"),
        ("--research-class", "unblock", "--research-depth", "abyssal"),
        ("--research-class", "unblock", "--research-target", "dns=x"),
        ("--research-class", "unblock", "--research-target", "web"),
        ("--research-appetite", "small"),
    ],
)
def test_bad_values_are_refused_with_usage_exit_and_nothing_written(
    repo: Path, flags: tuple[str, ...]
) -> None:
    code, doc = _run(repo, *flags)
    assert code == sa.EXIT_USAGE
    assert "research" not in doc
    assert doc["status"] == "draft"


def test_research_flags_without_write_are_refused(
    capsys: pytest.CaptureFixture[str], repo: Path
) -> None:
    code = sa.main(["--tshirt", "XS", "--interaction-mode", "pm", "--research-class", "unblock"])
    assert code == sa.EXIT_USAGE
    assert "--research-* requires --write" in capsys.readouterr().err


def test_one_refusal_per_bad_value(capsys: pytest.CaptureFixture[str], repo: Path) -> None:
    code, _ = _run(
        repo, "--research-class", "x", "--research-depth", "y", "--research-source", "z"
    )
    assert code == sa.EXIT_USAGE
    assert len(capsys.readouterr().err.strip().splitlines()) == 3


def test_a_research_sizing_routes_to_the_research_fire_not_plan(repo: Path, capsys) -> None:
    code, _ = _run(repo, "--research-class", "corpus", "--research-source", "repo")
    assert code == sa.EXIT_OK
    reply = json.loads(capsys.readouterr().out)
    assert reply["stages"]["rows"] == list(sa.RESEARCH_STAGES)
    assert "emit-dispatch-workflow --from-sizing" in reply["next_move"]
    assert "Route to" not in reply["next_move"]


def test_a_research_sizing_is_written_with_the_research_route_and_validates(repo: Path, capsys) -> None:
    code, doc = _run(repo, "--research-class", "corpus", "--research-source", "repo")
    assert code == sa.EXIT_OK
    assert doc["route"] == "research"
    assert json.loads(capsys.readouterr().out)["route"] == "research"
    assert validate_frontmatter(doc, _SCHEMA) == []


def test_a_non_research_write_still_routes_plan(repo: Path) -> None:
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(_DRAFT, encoding="utf-8")
    rel = _rel(repo)
    code = sa.main(["--tshirt", "M", "--interaction-mode", "pm", "--write", rel, "--json"])
    assert code == sa.EXIT_OK
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["route"] == "plan"


def test_amend_research_changes_one_field_and_keeps_the_rest(repo: Path, capsys) -> None:
    _run(repo, "--research-class", "corpus", "--research-source", "repo", "--research-target", "repo=a/b")
    rel = _rel(repo)
    assert sa.main(["--amend-research", rel, "--research-depth", "deeper"]) == sa.EXIT_OK
    doc = yaml.safe_load(Path(record_homes.record_path(str(repo), "sizings", _NAME)).read_text(encoding="utf-8"))
    assert doc["research"] == {
        "value_class": "corpus", "sources": ["repo"], "depth": "deeper",
        "targets": [{"source": "repo", "ref": "a/b"}],
    }
    assert sa.main(["--amend-research", rel, "--research-class", "nope"]) == sa.EXIT_BUSINESS_FAIL


def test_research_primary_repo_is_written_kept_on_amend_and_validated(repo: Path) -> None:
    code, doc = _run(
        repo, "--research-class", "corpus", "--research-target", "repo=a/b", "--research-primary", "repo"
    )
    assert code == sa.EXIT_OK
    assert doc["research"]["primary"] == "repo"
    assert validate_frontmatter(doc, _SCHEMA) == []
    rel = _rel(repo)
    assert sa.main(["--amend-research", rel, "--research-depth", "deeper"]) == sa.EXIT_OK
    doc = yaml.safe_load(Path(record_homes.record_path(str(repo), "sizings", _NAME)).read_text(encoding="utf-8"))
    assert doc["research"]["primary"] == "repo"


def test_research_primary_refuses_bad_value_and_missing_repo_input(repo: Path) -> None:
    code, _ = _run(repo, "--research-class", "corpus", "--research-source", "repo", "--research-primary", "web")
    assert code == sa.EXIT_USAGE
    code, _ = _run(repo, "--research-class", "corpus", "--research-source", "web", "--research-primary", "repo")
    assert code == sa.EXIT_USAGE
    code, doc = _run(repo, "--research-class", "corpus", "--research-source", "repo", "--research-primary", "repo")
    assert code == sa.EXIT_OK
    assert doc["research"]["primary"] == "repo"


def test_research_questions_are_written_and_amended(repo: Path) -> None:
    code, doc = _run(repo, "--research-class", "corpus", "--research-question", "What is X?", "--research-question", "Why Y?")
    assert code == sa.EXIT_OK
    assert doc["research"]["questions"] == ["What is X?", "Why Y?"]
    assert validate_frontmatter(doc, _SCHEMA) == []
    rel = _rel(repo)
    assert sa.main(["--amend-research", rel, "--research-question", "Only Z?"]) == sa.EXIT_OK
    doc = yaml.safe_load(Path(record_homes.record_path(str(repo), "sizings", _NAME)).read_text(encoding="utf-8"))
    assert doc["research"] == {"value_class": "corpus", "questions": ["Only Z?"]}


def test_amend_research_from_a_subdirectory_resolves_the_repo_root(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(repo, "--research-class", "corpus")
    sub = repo / "scratch" / "deep"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    rel = _rel(repo)
    absolute = str(Path(record_homes.record_path(str(repo), "sizings", _NAME)))
    assert sa.main(["--amend-research", absolute, "--research-depth", "deeper"]) == sa.EXIT_OK
    assert sa.main(["--amend-research", rel, "--research-depth", "deepest"]) == sa.EXIT_OK
    doc = yaml.safe_load(Path(absolute).read_text(encoding="utf-8"))
    assert doc["research"]["depth"] == "deepest"


def test_research_destination_is_written_amended_and_validated(repo: Path) -> None:
    code, doc = _run(repo, "--research-class", "corpus", "--research-destination", "local-only")
    assert code == sa.EXIT_OK
    assert doc["research"]["destination"] == "local-only"
    assert validate_frontmatter(doc, _SCHEMA) == []
    rel = _rel(repo)
    assert sa.main(["--amend-research", rel, "--research-depth", "deeper"]) == sa.EXIT_OK
    doc = yaml.safe_load(Path(record_homes.record_path(str(repo), "sizings", _NAME)).read_text(encoding="utf-8"))
    assert doc["research"]["destination"] == "local-only"
    assert sa.main(["--amend-research", rel, "--research-destination", "elsewhere"]) == sa.EXIT_BUSINESS_FAIL


def test_seeds_are_written_through_the_real_path_and_validate(repo: Path) -> None:
    code, doc = _run(
        repo, "--research-class", "corpus",
        "--research-seed", "video=https://youtu.be/x", "--research-seed", "repo=https://h/o/r",
    )
    assert code == sa.EXIT_OK
    assert doc["research"]["seeds"] == [
        {"kind": "video", "url": "https://youtu.be/x"},
        {"kind": "repo", "url": "https://h/o/r"},
    ]
    assert validate_frontmatter(doc, _SCHEMA) == []


def test_seeds_build_in_order_with_repeats_dropped_and_equals_kept() -> None:
    block, errors = sa.build_research_block(
        "corpus", None, [], None, [], None, None, None, None,
        [
            "video=https://youtu.be/x?t=1",
            "repo=git@host:o/r.git",
            "video=https://youtu.be/x?t=1",
            "doc=https://example.com/a",
        ],
    )
    assert errors == []
    assert block["seeds"] == [
        {"kind": "video", "url": "https://youtu.be/x?t=1"},
        {"kind": "repo", "url": "git@host:o/r.git"},
        {"kind": "doc", "url": "https://example.com/a"},
    ]
    assert "targets" not in block


@pytest.mark.parametrize(
    "seed", ["bogus=https://x", "https://x", "doc=", "doc=   ", "doc=a b"]
)
def test_bad_seeds_are_refused_with_usage_exit(repo: Path, seed: str) -> None:
    code, doc = _run(repo, "--research-class", "corpus", "--research-seed", seed)
    assert code == sa.EXIT_USAGE
    assert "research" not in doc


def test_seed_without_research_class_is_refused(repo: Path) -> None:
    code, doc = _run(repo, "--research-seed", "doc=https://x")
    assert code == sa.EXIT_USAGE
    assert "research" not in doc


def test_amend_forwards_seeds_to_build_research_block(repo: Path, monkeypatch) -> None:
    captured = {}
    real = sa.build_research_block

    def spy(*args):
        captured["args"] = args
        return real(*args)

    monkeypatch.setattr(sa, "build_research_block", spy)
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(_DRAFT + "research:\n  value_class: scouts\n", encoding="utf-8")
    rel = _rel(repo)
    sa.main(["--amend-research", rel, "--research-seed", "repo=https://h/o/r"])
    assert captured["args"][9] == ["repo=https://h/o/r"]


def test_amend_reopens_the_research_obligation(repo: Path, monkeypatch) -> None:
    import coordinator_core.hooks.watchdog_undischarged_next_move as wd

    opened = []
    monkeypatch.setattr(wd, "open_sizing_routed", lambda root, rel, sid: opened.append(rel))
    monkeypatch.setattr("coordinator_core.session.touch_record.append_touch_claims", lambda *a, **k: None)
    _run(repo, "--research-class", "corpus")
    opened.clear()
    rel = _rel(repo)
    assert sa.main(["--amend-research", rel, "--research-depth", "deeper"]) == sa.EXIT_OK
    assert opened == [rel]


_QS = ["a?", "b?", "c?"]


def _block(mode=None, targets=(), questions=_QS):
    return sa.build_research_block("scouts", None, [], None, [], list(questions), None, mode, list(targets))


def test_question_mode_and_target_build_the_block() -> None:
    block, errors = _block("combine", ["2=repo:.", "3=local:claude-json-keys", "1=web"])
    assert errors == []
    assert block["question_mode"] == "combine"
    assert block["question_targets"] == [
        {"question": 2, "source": "repo", "ref": "."},
        {"question": 3, "source": "local", "ref": "claude-json-keys"},
        {"question": 1, "source": "web"},
    ]


def test_question_target_ref_keeps_a_colon() -> None:
    block, errors = _block(targets=["1=repo:drive:sub/x"])
    assert errors == []
    assert block["question_targets"] == [{"question": 1, "source": "repo", "ref": "drive:sub/x"}]


@pytest.mark.parametrize(
    "mode,targets,fragment",
    [
        ("both", [], "--research-question-mode must be one of"),
        (None, ["0=web"], "positive integer"),
        (None, ["-1=web"], "positive integer"),
        (None, ["x=web"], "positive integer"),
        (None, ["4=web"], "exceeds"),
        (None, ["1=both"], "source must be one of"),
        (None, ["1=repo"], "needs a ref"),
        (None, ["1=local:"], "needs a ref"),
        (None, ["1=web:x"], "takes no ref"),
        (None, ["web"], "expected <n>="),
    ],
)
def test_question_target_bad_values_are_refused(mode, targets, fragment) -> None:
    block, errors = _block(mode, targets)
    assert block is None
    assert len(errors) == 1 and fragment in errors[0]


def test_question_target_unreal_and_need_suffix_build_the_block() -> None:
    block, errors = _block(None, ["2=unreal@optional", "3=repo:drive:sub/x@required", "1=web@optional", "2=local:p"])
    assert errors == []
    assert block["question_targets"] == [
        {"question": 2, "source": "unreal", "need": "optional"},
        {"question": 3, "source": "repo", "ref": "drive:sub/x", "need": "required"},
        {"question": 1, "source": "web", "need": "optional"},
        {"question": 2, "source": "local", "ref": "p"},
    ]


def test_question_target_unreal_without_need_has_no_need_key() -> None:
    block, errors = _block(None, ["1=unreal"])
    assert errors == []
    assert block["question_targets"] == [{"question": 1, "source": "unreal"}]


@pytest.mark.parametrize(
    "target,fragment",
    [
        ("1=unreal:Foo", "takes no ref"),
        ("1=unreal@maybe", "need must be one of"),
        ("1=repo@optional", "needs a ref"),
    ],
)
def test_question_target_need_and_unreal_bad_values_are_refused(target, fragment) -> None:
    block, errors = _block(None, [target])
    assert block is None
    assert len(errors) == 1 and fragment in errors[0]


def test_amend_question_target_carries_need_back_to_flag_spelling(repo: Path, monkeypatch) -> None:
    import coordinator_core.sizing_assemble as mod

    captured = {}
    real = mod.build_research_block

    def spy(*args):
        captured["args"] = args
        return real(*args)

    monkeypatch.setattr(mod, "build_research_block", spy)
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(
        _DRAFT
        + "research:\n  value_class: scouts\n  questions: ['a?', 'b?']\n  question_mode: split\n"
        "  question_targets:\n    - {question: 2, source: unreal, need: optional}\n",
        encoding="utf-8",
    )
    sa.main(["--amend-research", _rel(repo), "--research-question-mode", "combine"])
    assert captured["args"][8] == ["2=unreal@optional"]


def test_question_target_without_questions_is_refused() -> None:
    block, errors = _block(targets=["1=web"], questions=())
    assert block is None
    assert any("needs --research-question" in e for e in errors)


def test_question_mode_repeat_and_bad_target_are_cli_refusals(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(_DRAFT, encoding="utf-8")
    rel = _rel(repo)
    base = ["--tshirt", "XS", "--interaction-mode", "pm", "--write", rel, "--research-class", "scouts"]
    code = sa.main([*base, "--research-question", "q?", "--research-question-mode", "split",
                    "--research-question-mode", "combine"])
    assert code == sa.EXIT_USAGE
    capsys.readouterr()
    code = sa.main([*base, "--research-question", "q?", "--research-question-target", "1=repo"])
    assert code == sa.EXIT_USAGE
    assert "needs a ref" in capsys.readouterr().err
    assert "research" not in yaml.safe_load(path.read_text(encoding="utf-8"))


def test_amend_question_target_merges_prior_targets_back_to_flag_spelling(repo: Path, monkeypatch) -> None:
    import coordinator_core.sizing_assemble as mod

    captured = {}
    real = mod.build_research_block

    def spy(*args):
        captured["args"] = args
        return real(*args)

    monkeypatch.setattr(mod, "build_research_block", spy)
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(
        _DRAFT
        + "research:\n  value_class: scouts\n  questions: ['a?', 'b?']\n  question_mode: split\n"
        "  question_targets:\n    - {question: 2, source: repo, ref: .}\n",
        encoding="utf-8",
    )
    rel = _rel(repo)
    sa.main(["--amend-research", rel, "--research-question-mode", "combine"])
    assert captured["args"][7] == "combine"
    assert captured["args"][8] == ["2=repo:."]


@pytest.mark.parametrize("ref", ["what does MetaHumanCore do?", "two words", "q?"])
def test_notebooklm_question_ref_is_refused_naming_the_repo_first_route(
    repo: Path, capsys: pytest.CaptureFixture[str], ref: str
) -> None:
    code, doc = _run(
        repo, "--research-class", "corpus", "--research-notebooklm-need", "youtube",
        "--research-target", f"notebooklm={ref}",
    )
    err = capsys.readouterr().err
    assert code == sa.EXIT_USAGE
    assert "research" not in doc
    assert "--research-primary repo" in err and "--research-target repo=<path>" in err


def test_notebooklm_id_or_alias_ref_passes_the_ref_check() -> None:
    block, errors = sa.build_research_block(
        "corpus", None, [], None, ["notebooklm=my-alias_01"], None, None, None, None, None, None, ["podcast"]
    )
    assert errors == []
    assert block["targets"] == [{"source": "notebooklm", "ref": "my-alias_01"}]


def test_notebooklm_source_or_target_alone_is_valid_without_need(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc = _run(repo, "--research-class", "corpus", "--research-source", "notebooklm")
    assert code == sa.EXIT_OK, capsys.readouterr().err
    assert doc["research"]["sources"] == ["notebooklm"]
    assert "notebooklm_need" not in doc["research"]
    assert validate_frontmatter(doc, _SCHEMA) == []

    code, doc = _run(repo, "--research-class", "corpus", "--research-target", "notebooklm=alias1")
    assert code == sa.EXIT_OK, capsys.readouterr().err
    assert doc["research"]["targets"] == [{"source": "notebooklm", "ref": "alias1"}]
    assert validate_frontmatter(doc, _SCHEMA) == []


def test_notebooklm_with_a_named_need_writes_the_need_into_a_schema_valid_record(repo: Path) -> None:
    code, doc = _run(
        repo, "--research-class", "corpus", "--research-source", "notebooklm",
        "--research-notebooklm-need", "youtube", "--research-notebooklm-need", "google-search",
    )
    assert code == sa.EXIT_OK
    assert doc["research"]["sources"] == ["notebooklm"]
    assert doc["research"]["notebooklm_need"] == ["youtube", "google-search"]
    assert validate_frontmatter(doc, _SCHEMA) == []


def test_built_block_with_a_need_validates_and_the_schema_refuses_a_bad_need() -> None:
    block, errors = sa.build_research_block(
        "corpus", None, ["notebooklm"], None, [], None, None, None, None, None, None, ["podcast", "podcast"]
    )
    assert errors == [] and block["notebooklm_need"] == ["podcast"]
    schema = json.loads(_SCHEMA.read_text(encoding="utf-8"))
    base = yaml.safe_load(_DRAFT)
    base["status"] = "routed"
    base["route"] = "plan"
    base["research"] = block
    assert [e for e in validate_frontmatter(base, _SCHEMA) if e["field"].startswith("research")] == []
    for bad in ([], ["tiktok"]):
        base["research"] = {**block, "notebooklm_need": bad}
        assert [e for e in validate_frontmatter(base, _SCHEMA) if e["field"].startswith("research")]
    assert schema["properties"]["research"]["properties"]["notebooklm_need"]["minItems"] == 1


def test_amend_of_a_notebooklm_record_keeps_optional_need_and_repicking_notebooklm_without_need_succeeds(
    repo: Path, capsys
) -> None:
    _run(repo, "--research-class", "corpus", "--research-source", "notebooklm",
         "--research-notebooklm-need", "podcast")
    rel = _rel(repo)
    capsys.readouterr()
    assert sa.main(["--amend-research", rel, "--research-depth", "deeper"]) == sa.EXIT_OK
    kept = yaml.safe_load(Path(record_homes.record_path(str(repo), "sizings", _NAME)).read_text(encoding="utf-8"))
    assert kept["research"]["notebooklm_need"] == ["podcast"]
    assert sa.main(["--amend-research", rel, "--research-source", "web"]) == sa.EXIT_OK
    assert sa.main(["--amend-research", rel, "--research-source", "notebooklm"]) == sa.EXIT_OK
    repicked = yaml.safe_load(Path(record_homes.record_path(str(repo), "sizings", _NAME)).read_text(encoding="utf-8"))
    assert repicked["research"]["sources"] == ["notebooklm"]


@pytest.mark.parametrize(
    "need,sources,fragment",
    [("tiktok", ["notebooklm"], "must be one of"), ("podcast", ["web"], "needs --research-source notebooklm")],
)
def test_bad_or_orphan_notebooklm_need_is_refused(need, sources, fragment) -> None:
    block, errors = sa.build_research_block("corpus", None, sources, None, [], None, None, None, None, None, None, [need])
    assert block is None
    assert any(fragment in e for e in errors)


def _seeded_video_sizing(repo: Path) -> tuple[str, Path]:
    _run(repo, "--research-class", "corpus", "--research-source", "notebooklm",
         "--research-seed", "video=https://youtu.be/x", "--research-seed", "repo=https://h/o/r")
    rel = _rel(repo)
    return rel, Path(record_homes.record_path(str(repo), "sizings", _NAME))


def test_amend_source_excluding_a_seed_source_is_refused_naming_seeds_and_the_flag(
    repo: Path, capsys
) -> None:
    rel, path = _seeded_video_sizing(repo)
    capsys.readouterr()
    assert sa.main(["--amend-research", rel, "--research-source", "repo"]) == sa.EXIT_BUSINESS_FAIL
    err = capsys.readouterr().err
    assert "video=https://youtu.be/x" in err and "--clear-research-seeds" in err
    assert len(yaml.safe_load(path.read_text(encoding="utf-8"))["research"]["seeds"]) == 2


def test_clear_research_seeds_drops_them_and_lets_the_source_amend_land(repo: Path) -> None:
    rel, path = _seeded_video_sizing(repo)
    code = sa.main(["--amend-research", rel, "--clear-research-seeds",
                    "--research-source", "repo", "--research-target", "repo=a/b"])
    assert code == sa.EXIT_OK
    research = yaml.safe_load(path.read_text(encoding="utf-8"))["research"]
    assert "seeds" not in research and research["sources"] == ["repo"]


def test_research_seed_on_amend_replaces_the_prior_seeds(repo: Path) -> None:
    rel, path = _seeded_video_sizing(repo)
    code = sa.main(["--amend-research", rel, "--research-seed", "repo=https://h/o/r2",
                    "--research-source", "repo"])
    assert code == sa.EXIT_OK
    research = yaml.safe_load(path.read_text(encoding="utf-8"))["research"]
    assert research["seeds"] == [{"kind": "repo", "url": "https://h/o/r2"}]


@pytest.mark.parametrize("ref", ["alias1", "what does X do?"])
def test_notebooklm_is_not_a_question_target_source(ref: str) -> None:
    block, errors = sa.build_research_block(
        "corpus", None, [], None, [], ["one"], None, "split", [f"1=notebooklm:{ref}"], None, None, ["podcast"]
    )
    assert block is None
    assert any("source must be one of" in e for e in errors)


def _req_block(requirements, questions=_QS):
    return sa.build_research_block(
        "scouts", None, [], None, [], list(questions), None, None, None, None, None, None, False, list(requirements)
    )


def test_question_requirement_flag_builds_a_schema_valid_grouped_block(repo: Path) -> None:
    block, errors = _req_block(["2=R1", "2=ask-1:N1", "1=R2", "2=R1"])
    assert errors == []
    assert block["question_requirements"] == [
        {"question": 1, "requirements": ["R2"]},
        {"question": 2, "requirements": ["R1", "ask-1:N1"]},
    ]
    code, doc = _run(
        repo, "--research-class", "scouts", "--research-question", "a?", "--research-question", "b?",
        "--research-question-requirement", "2=R1", "--research-question-requirement", "1=R2",
    )
    assert code == 0
    assert doc["research"]["question_requirements"] == [
        {"question": 1, "requirements": ["R2"]},
        {"question": 2, "requirements": ["R1"]},
    ]
    assert validate_frontmatter(doc, _SCHEMA) == []


@pytest.mark.parametrize(
    "raw,fragment",
    [("R1", "expected <n>="), ("x=R1", "positive integer"), ("0=R1", "positive integer"), ("1=", "expected <n>="), ("4=R1", "exceeds")],
)
def test_question_requirement_bad_values_are_refused(raw, fragment) -> None:
    block, errors = _req_block([raw])
    assert block is None
    assert len(errors) == 1 and fragment in errors[0]


def test_question_requirement_without_questions_is_refused() -> None:
    block, errors = _req_block(["1=R1"], questions=())
    assert block is None
    assert any("needs --research-question" in e for e in errors)


def test_amend_question_requirement_merges_prior_entries_back_to_flag_spelling(repo: Path, monkeypatch) -> None:
    import coordinator_core.sizing_assemble as mod

    captured = {}
    real = mod.build_research_block

    def spy(*args):
        captured["args"] = args
        return real(*args)

    monkeypatch.setattr(mod, "build_research_block", spy)
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(
        _DRAFT
        + "research:\n  value_class: scouts\n  questions: ['a?', 'b?']\n"
        "  question_requirements:\n    - {question: 2, requirements: [R1, R2]}\n",
        encoding="utf-8",
    )
    sa.main(["--amend-research", _rel(repo), "--research-question-requirement", "1=R3"])
    assert captured["args"][13] == ["1=R3"]
    path.write_text(
        _DRAFT
        + "research:\n  value_class: scouts\n  questions: ['a?', 'b?']\n"
        "  question_requirements:\n    - {question: 2, requirements: [R1, R2]}\n",
        encoding="utf-8",
    )
    sa.main(["--amend-research", _rel(repo), "--research-question-mode", "combine"])
    assert captured["args"][13] == ["2=R1", "2=R2"]


_THREE = "Research brief.\n\n1. What does the web say about X?\n2. How does Y\n   wrap onto a second line?\n3) Is Z present?\n"


def test_numbered_relayed_ask_writes_one_mapped_question_per_item(repo: Path) -> None:
    (repo / "ask.md").write_text(_THREE, encoding="utf-8")
    code, doc = _run(repo, "--research-class", "scouts", "--relayed-ask-file", "ask.md")
    assert code == sa.EXIT_OK
    assert doc["research"]["questions"] == [
        "What does the web say about X?", "How does Y wrap onto a second line?", "Is Z present?",
    ]
    assert doc["research"]["question_requirements"] == [
        {"question": n, "requirements": ["R1"]} for n in (1, 2, 3)
    ]
    assert validate_frontmatter(doc, _SCHEMA) == []


def test_unnumbered_relayed_ask_writes_exactly_one_question_mapped_to_r1(repo: Path) -> None:
    (repo / "ask.md").write_text("Is the thing\nfeasible at all?\n", encoding="utf-8")
    code, doc = _run(repo, "--research-class", "scouts", "--relayed-ask-file", "ask.md")
    assert code == sa.EXIT_OK
    assert doc["research"]["questions"] == ["Is the thing feasible at all?"]
    assert doc["research"]["question_requirements"] == [{"question": 1, "requirements": ["R1"]}]


def test_explicit_research_questions_win_over_the_ask(repo: Path) -> None:
    (repo / "ask.md").write_text(_THREE, encoding="utf-8")
    code, doc = _run(
        repo, "--research-class", "scouts", "--relayed-ask-file", "ask.md", "--research-question", "Only this?",
    )
    assert code == sa.EXIT_OK
    assert doc["research"]["questions"] == ["Only this?"]
    assert "question_requirements" not in doc["research"]


def test_a_non_research_sizing_derives_no_questions(repo: Path) -> None:
    (repo / "ask.md").write_text(_THREE, encoding="utf-8")
    code, doc = _run(repo, "--relayed-ask-file", "ask.md")
    assert "research" not in doc


def test_derive_research_questions_blank_ask_is_empty() -> None:
    assert sa.derive_research_questions("  \n") == [] and sa.derive_research_questions(None) == []


_LIVE = "read-only inventory of builds and process ids on the {box} box"


@pytest.mark.parametrize("box", ["Gipsy", "Atlas"])
def test_live_host_ask_drops_the_research_block_and_says_why(repo: Path, capsys, box: str) -> None:
    code, doc = _run(
        repo, "--research-class", "scouts", "--research-question", _LIVE.format(box=box)
    )
    assert code == sa.EXIT_OK
    assert "research" not in doc
    assert doc["route"] != "research"
    assert "dropped the research block" in capsys.readouterr().err


def test_live_host_question_with_a_local_target_keeps_the_block(repo: Path) -> None:
    code, doc = _run(
        repo, "--research-class", "scouts", "--research-question", _LIVE.format(box="Gipsy"),
        "--research-question-target", "1=local:claude-settings-tree",
    )
    assert code == sa.EXIT_OK
    assert doc["research"]["questions"] == [_LIVE.format(box="Gipsy")]
    assert doc["route"] == "research"


def test_mixed_ask_keeps_its_block(repo: Path) -> None:
    code, doc = _run(
        repo, "--research-class", "scouts",
        "--research-question", _LIVE.format(box="Gipsy"),
        "--research-question", "How does Unreal's build process work on Windows",
    )
    assert code == sa.EXIT_OK
    assert len(doc["research"]["questions"]) == 2


def test_non_live_topic_text_keeps_its_block(repo: Path) -> None:
    code, doc = _run(
        repo, "--research-class", "scouts", "--research-question", "How are process ids assigned on Linux"
    )
    assert code == sa.EXIT_OK
    assert doc["research"]["questions"]


def test_amend_research_refuses_a_block_the_write_path_would_drop(repo: Path) -> None:
    _run(repo, "--research-class", "corpus", "--research-source", "repo")
    with pytest.raises(sa.SizingAssembleError, match="would be dropped"):
        sa.amend_research(repo, _rel(repo), {"questions": [_LIVE.format(box="Atlas")]})
