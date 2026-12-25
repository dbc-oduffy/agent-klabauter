"""CLI research route: --from-sizing and --research --ask emit one chained script through the real op."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

import coordinator_core.ops.dispatch_emit as _pkg
import coordinator_core.sizing_assemble as sa
from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit import script_minify
from coordinator_core.session import record_homes

_FIXTURE = Path(__file__).parent / "fixtures" / "pipeline_research"
_NAME = "2026-10-08-r.yaml"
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


class _Admitted:
    @staticmethod
    def await_admission(start_dir, *, hold_allowed):
        return {"verdict": "disabled"}


@pytest.fixture
def repo(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_pkg, "admission", _Admitted, raising=False)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _FIXTURE)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-research")
    return tmp_path


def _write_sizing(repo: Path, *flags: str) -> str:
    home = Path(record_homes.home_dir(str(repo), "sizings"))
    home.mkdir(parents=True, exist_ok=True)
    (home / _NAME).write_text(_DRAFT, encoding="utf-8")
    rel = Path(record_homes.record_path("", "sizings", _NAME)).as_posix()
    assert sa.main(["--tshirt", "XS", "--interaction-mode", "pm", "--write", rel, *flags]) == sa.EXIT_OK
    return rel


def _run(capsys, argv):
    code = cli_module.main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip().startswith("{") else None


def test_from_sizing_emits_a_chain_with_halts_and_brief(repo, capsys):
    rel = _write_sizing(
        repo, "--research-class", "corpus", "--research-appetite", "medium",
        "--research-source", "web", "--research-source", "notebooklm", "--research-notebooklm-need", "youtube", "--research-target", "notebooklm=A",
    )
    capsys.readouterr()
    code, reply = _run(capsys, ["--from-sizing", rel])
    assert code == cli_module.EXIT_OK
    assert reply["ok"] and reply["tier"] == "corpus"
    assert reply["pipelines"] == ["nlm-preflight", "web", "notebooklm"]
    assert "corpus" in reply["reason"]
    script = Path(reply["path"]).read_text(encoding="utf-8")
    assert "halted: 'nlm-preflight." in script
    assert rel in script
    receipt = json.loads(Path(reply["receipt"]).read_text(encoding="utf-8"))
    assert receipt["tier"] == "corpus" and receipt["pipelines"] == reply["pipelines"]
    close = reply["next_action"]
    assert close["op"] == "research.close"
    rerun = close["params"]["rerun_emit"]
    rerun = {**rerun, "from_sizing": Path(rerun["from_sizing"]).as_posix()}
    assert {**close["params"], "rerun_emit": rerun} == {
        "scratch_dir": (repo / reply["scratch_dir"]).as_posix(),
        "tier": "corpus",
        "run_id": reply["run_id"],
        "topic_slug": "r",
        "segment_dirs": ["web", "notebooklm"],
        "value_class": "corpus",
        "sizing": rel,
        "require_claims": ["notebooklm/merged-claims.json"],
        "rerun_emit": {
            "from_sizing": (repo / rel).as_posix(),
            "target_root": repo.as_posix(),
            "scratch_dir": (repo / reply["scratch_dir"]).as_posix(),
        },
    }
    delivered_close = script_minify.unquote_keys(json.dumps(close, sort_keys=True), lambda _line: False)
    assert f"const NEXT_ACTION = {delivered_close};" in script


def test_from_sizing_honours_a_given_list(repo, capsys):
    rel = _write_sizing(repo, "--research-class", "corpus", "--research-source", "notebooklm", "--research-notebooklm-need", "youtube")
    ctx, _, _ = op_module._research_route_setup(
        {"lists": {"notebooks": ["A", "B"]}}, repo, rel, None
    )
    bound = {m.pipeline: i.lists for m, i, _ in ctx["segments"]}
    assert bound["notebooklm"]["notebooks"] == ("A", "B")
    assert "notebooks" not in bound["nlm-preflight"]


def test_a_notebooklm_sizing_with_no_notebooks_derives_one_per_question(repo, capsys):
    rel = _write_sizing(
        repo, "--research-class", "corpus", "--research-source", "notebooklm", "--research-notebooklm-need", "youtube",
        "--research-question", "One?", "--research-question", "Two?",
    )
    capsys.readouterr()
    code, reply = _run(capsys, ["--from-sizing", rel])
    assert code == cli_module.EXIT_OK and reply["ok"]
    ctx, _, _ = op_module._research_route_setup({}, repo, rel, None)
    bound = {m.pipeline: i.lists for m, i, _ in ctx["segments"]}
    assert bound["notebooklm"]["notebooks"] == ("A", "B")


def test_a_notebooklm_sizing_with_no_notebooks_and_no_questions_defaults_to_notebook_a(repo, capsys):
    rel = _write_sizing(repo, "--research-class", "corpus", "--research-source", "notebooklm")
    capsys.readouterr()
    code, reply = _run(capsys, ["--from-sizing", rel])
    assert code == cli_module.EXIT_OK and reply["ok"]
    nlm = next(s for s in reply["segments"] if s["pipeline"] == "notebooklm")
    assert nlm["lists"] == {"notebooks": ["A"]}


def test_a_given_notebook_list_wins_over_the_derived_one(repo):
    rel = _write_sizing(
        repo, "--research-class", "corpus", "--research-source", "notebooklm", "--research-notebooklm-need", "youtube",
        "--research-question", "One?", "--research-question", "Two?", "--research-question", "Three?",
    )
    ctx, _, _ = op_module._research_route_setup({"lists": {"notebooks": ["Z"]}}, repo, rel, None)
    bound = {m.pipeline: i.lists for m, i, _ in ctx["segments"]}
    assert bound["notebooklm"]["notebooks"] == ("Z",)


def test_research_ask_writes_ask_md_and_binds_it_as_the_brief(repo, capsys):
    code, reply = _run(
        capsys, ["--research", "--ask", "What is X?", "--list", "questions=What is X?"]
    )
    assert code == cli_module.EXIT_OK
    assert reply["tier"] == "scouts" and reply["pipelines"] == ["scouts"]
    ask = repo / reply["scratch_dir"] / "ask.md"
    assert ask.is_file() and "What is X?" in ask.read_text(encoding="utf-8")
    script = Path(reply["path"]).read_text(encoding="utf-8")
    assert f"{reply['scratch_dir']}/ask.md" in script
    assert "what-is-x" in script
    assert reply["next_action"]["params"]["topic_slug"] == "what-is-x"
    assert reply["next_action"]["params"]["tier"] == "scouts"
    assert reply["next_action"]["params"]["value_class"] == "scouts"
    assert "sizing" not in reply["next_action"]["params"]


def test_research_ask_spawns_no_process(repo, capsys, monkeypatch):
    spawns: list[str] = []

    def counter(name):
        def count(*args, **kwargs):
            spawns.append(name)
            raise AssertionError(f"{name} called on the research route")
        return count

    monkeypatch.setattr(subprocess, "Popen", counter("subprocess.Popen"))
    for attr in ("posix_spawn", "fork"):
        if hasattr(os, attr):
            monkeypatch.setattr(os, attr, counter(f"os.{attr}"))
    code, reply = _run(capsys, ["--research", "--ask", "What is X?"])
    assert code == cli_module.EXIT_OK and reply["ok"]
    assert spawns == []


def test_sizing_without_research_block_is_refused(repo, capsys):
    rel = _write_sizing(repo)
    assert cli_module.main(["--from-sizing", rel]) == cli_module.EXIT_DATA_ERROR
    assert "no research block" in capsys.readouterr().err


def test_slug_flag_carries_topic_slug_to_the_op(repo, monkeypatch):
    seen = []

    def _stub(params, repo_root=None):
        seen.append(params)
        return {"ok": True}

    monkeypatch.setattr(cli_module, "_dispatch_emit", _stub)
    assert cli_module.main(["--research", "--ask", "What is X?", "--slug", "my-topic"]) == cli_module.EXIT_OK
    assert seen[0]["topic_slug"] == "my-topic"
    seen.clear()
    assert cli_module.main(["--research", "--ask", "What is X?"]) == cli_module.EXIT_OK
    assert "topic_slug" not in seen[0]


def test_permanence_and_audience_flags_reach_the_op_and_default_to_absent(repo, monkeypatch):
    seen = []
    monkeypatch.setattr(cli_module, "_dispatch_emit", lambda params, repo_root=None: seen.append(params) or {"ok": True})
    argv = ["--research", "--ask", "What is X?"]
    assert cli_module.main([*argv, "--permanence", "permanent", "--audience", "internal"]) == cli_module.EXIT_OK
    assert seen[0]["permanence"] == "permanent" and seen[0]["audience"] == "internal"
    seen.clear()
    assert cli_module.main(argv) == cli_module.EXIT_OK
    assert "permanence" not in seen[0] and "audience" not in seen[0]


@pytest.mark.parametrize("argv", [["--permanence", "forever"], ["--audience", "public"]])
def test_an_unknown_permanence_or_audience_is_a_usage_error(repo, capsys, argv):
    with pytest.raises(SystemExit) as exc:
        cli_module.main(["--research", "--ask", "What is X?", *argv])
    assert exc.value.code != 0


def test_permanence_without_a_research_route_is_refused(repo, capsys):
    assert cli_module.main(["--permanence", "permanent"]) == cli_module.EXIT_USAGE
    assert "--permanence requires --from-sizing or --research" in capsys.readouterr().err


def test_a_permanent_research_emit_carries_permanence_and_audience_to_close(repo, capsys):
    code, reply = _run(
        capsys, ["--research", "--ask", "What is X?", "--permanence", "permanent", "--audience", "internal"]
    )
    assert code == cli_module.EXIT_OK and reply["ok"], reply
    params = reply["next_action"]["params"]
    assert params["permanence"] == "permanent" and params["audience"] == "internal"


def test_a_working_research_emit_leaves_close_params_without_permanence(repo, capsys):
    code, reply = _run(capsys, ["--research", "--ask", "What is X?"])
    assert code == cli_module.EXIT_OK
    params = reply["next_action"]["params"]
    assert "permanence" not in params and "audience" not in params


def test_a_permanent_emit_with_no_audience_is_refused_before_any_script(repo, capsys):
    code = cli_module.main(["--research", "--ask", "What is X?", "--permanence", "permanent"])
    assert code == cli_module.EXIT_DATA_ERROR
    assert "needs research.audience" in capsys.readouterr().err


def test_a_sizing_audience_satisfies_a_permanent_emit(repo, capsys):
    import yaml

    rel = _write_sizing(repo, "--research-class", "corpus", "--research-source", "web")
    path = repo / rel
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["research"]["audience"] = "client"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    capsys.readouterr()
    code, reply = _run(capsys, ["--from-sizing", rel, "--permanence", "permanent"])
    assert code == cli_module.EXIT_OK, reply
    params = reply["next_action"]["params"]
    assert params["permanence"] == "permanent" and params["audience"] == "client"


@pytest.mark.parametrize("slug", ["Bad Slug", "a_b", "-a", "a--b", "x" * 49])
def test_an_unsafe_slug_is_refused_before_any_emit(repo, monkeypatch, slug):
    monkeypatch.setattr(cli_module, "_dispatch_emit", lambda *a, **k: pytest.fail("emitted"))
    assert cli_module.main(["--research", "--ask", "q", f"--slug={slug}"]) == cli_module.EXIT_USAGE


def test_slug_off_the_research_route_is_a_usage_error(repo):
    assert cli_module.main(["--pipeline", "p", "--brief", "b.md", "--slug", "x"]) == cli_module.EXIT_USAGE


def test_research_without_ask_is_a_usage_error(repo):
    assert cli_module.main(["--research"]) == cli_module.EXIT_USAGE
    assert cli_module.main(["--research", "--ask"]) == cli_module.EXIT_USAGE


@pytest.mark.parametrize(
    "extra",
    [["--ask", "q"], ["--plan", "p.md"], ["--inventory", "i.md"], ["--sizing", "s.yaml"],
     ["--pipeline", "p"], ["--fire"], ["--writes", "a"]],
)
def test_from_sizing_is_exclusive_of_other_selectors(repo, extra):
    assert cli_module.main(["--from-sizing", "s.yaml", *extra]) == cli_module.EXIT_USAGE


def test_over_the_cap_scout_questions_are_refused(repo, capsys):
    from coordinator_core.ops import _research_contract as rc

    over = ",".join(f"q{n}" for n in range(rc.MAX_SCOUT_QUESTIONS + 1))
    argv = ["--research", "--ask", "t", "--list", f"questions={over}"]
    assert cli_module.main(argv) == cli_module.EXIT_DATA_ERROR


def test_context_file_is_named_in_the_brief_and_needs_a_research_route(repo, capsys):
    (repo / "notes.md").write_text("n\n", encoding="utf-8")
    code, reply = _run(capsys, ["--research", "--ask", "What is X?", "--context", "notes.md"])
    assert code == cli_module.EXIT_OK
    assert "- `notes.md`" in (repo / reply["scratch_dir"] / "ask.md").read_text(encoding="utf-8")
    assert cli_module.main(["--pipeline", "scouts", "--context", "notes.md"]) == cli_module.EXIT_USAGE


def _real_content_root() -> Path:
    from coordinator_core.conftest import _REAL_CONTENT_ROOT

    content = op_module.content_root_for(_REAL_CONTENT_ROOT) if _REAL_CONTENT_ROOT else None
    if not (content and (Path(content) / "pipelines").is_dir()):
        pytest.skip("coordinator-content-repo tree not present")
    return Path(content)


def test_a_repo_and_web_corpus_sizing_emits_with_the_scope_templates_lists(repo, monkeypatch):
    monkeypatch.setattr(op_module, "_pipeline_content_root", _real_content_root)
    rel = _write_sizing(
        repo, "--research-class", "corpus", "--research-source", "repo", "--research-source", "web",
        "--research-target", "repo=C:/some/repo",
    )
    ctx, _, _ = op_module._research_route_setup({}, repo, rel, None)
    segments = {s["pipeline"]: s for s in ctx["shape"]["segments"]}
    assert segments["repo"]["lists"] == {"chunks": ["A", "B", "C", "D"], "haiku_scouts": ["1", "2"]}
    assert segments["web"]["lists"] == {"topics": ["a", "b", "c", "d"]}


def test_a_flag_reaches_the_pipeline_that_declares_it_and_an_unclaimed_one_is_refused(repo, monkeypatch):
    monkeypatch.setattr(op_module, "_pipeline_content_root", _real_content_root)
    rel = _write_sizing(repo, "--research-class", "corpus", "--research-source", "repo")
    ctx, _, _ = op_module._research_route_setup({"flags": {"compare": "true"}}, repo, rel, None)
    assert ctx["shape"]["segments"][0]["flags"] == {"compare": "true"}
    with pytest.raises(op_module.PipelineEmitRefused) as exc:
        op_module._research_route_setup({"flags": {"nope": "true"}}, repo, rel, None)
    assert any("--flag nope" in r for r in exc.value.reasons)


def test_every_segments_refusals_arrive_together(repo, monkeypatch):
    monkeypatch.setattr(op_module, "_pipeline_content_root", _real_content_root)
    rel = _write_sizing(
        repo, "--research-class", "corpus", "--research-source", "web", "--research-source", "notebooklm",
    )
    with pytest.raises(op_module.PipelineEmitRefused) as exc:
        op_module._research_route_setup({"lists": {"topics": ["BAD"]}, "flags": {"nope": "1"}}, repo, rel, None)
    reasons = exc.value.reasons
    assert any("--list topics=BAD" in r for r in reasons) and any("--flag nope" in r for r in reasons)


def test_notebooklm_source_alone_emits_with_default_notebook_a(repo, monkeypatch):
    monkeypatch.setattr(op_module, "_pipeline_content_root", _real_content_root)
    rel = _write_sizing(repo, "--research-class", "corpus", "--research-source", "notebooklm")
    ctx, _, _ = op_module._research_route_setup({}, repo, rel, None)
    nlm = next(s for s in ctx["shape"]["segments"] if s["pipeline"] == "notebooklm")
    assert nlm["lists"] == {"notebooks": ["A"]}


def test_sizing_questions_do_not_fix_web_topics(repo, monkeypatch):
    monkeypatch.setattr(op_module, "_pipeline_content_root", _real_content_root)
    rel = _write_sizing(
        repo, "--research-class", "corpus", "--research-source", "web",
        "--research-question", "One?", "--research-question", "Two?", "--research-question", "Three?",
    )
    ctx, _, _ = op_module._research_route_setup({}, repo, rel, None)
    assert ctx["shape"]["segments"][0]["lists"] == {"topics": ["a", "b", "c", "d"]}



def test_list_values_the_scope_templates_cannot_key_on_are_refused():
    from coordinator_core.ops.dispatch_emit import research_emit

    refusals = research_emit.list_key_refusals(
        "repo", {"chunks": ("A", "B"), "haiku_scouts": ("repo-census", "1")}
    ) + research_emit.list_key_refusals("web", {"topics": ("a", "A-backend-inventory")})
    assert refusals == [
        "--list haiku_scouts=repo-census: values must be the repo scope's Haiku scout keys 1 and 2",
        "--list topics=A-backend-inventory: values must be the web scope's lowercase topic letters a, b, c, ...",
    ]
    assert research_emit.list_key_refusals("web", research_emit.corpus_default_lists("web", ["q"] * 6)) == []
    assert research_emit.list_key_refusals("repo", research_emit.CORPUS_DEFAULT_LISTS["repo"]) == []


def test_an_unkeyable_list_value_refuses_the_emit(repo):
    rel = _write_sizing(repo, "--research-class", "corpus", "--research-source", "notebooklm", "--research-notebooklm-need", "youtube")
    with pytest.raises(op_module.PipelineEmitRefused) as exc:
        op_module._research_route_setup({"lists": {"notebooks": ["web-docs"]}}, repo, rel, None)
    assert exc.value.reasons == [
        "pipeline 'notebooklm': --list notebooks=web-docs: values must be "
        "the notebooklm scope's uppercase notebook letters A-Z"
    ]
    with pytest.raises(op_module.PipelineEmitRefused) as exc:
        op_module._research_route_setup({"lists": {"notebooks": ["A"] * 27}}, repo, rel, None)
    assert "at most 26" in exc.value.reasons[0]


def test_from_sizing_judges_the_given_notebook_list(repo, capsys):
    rel = _write_sizing(repo, "--research-class", "corpus", "--research-source", "notebooklm", "--research-notebooklm-need", "youtube")

    def emit(values):
        capsys.readouterr()
        code = cli_module.main(["--from-sizing", rel, "--list", f"notebooks={values}"])
        out = capsys.readouterr()
        return code, out.out + out.err

    code, text = emit("web-docs")
    assert code != 0 and "--list notebooks=web-docs" in text and "uppercase notebook letters A-Z" in text
    code, text = emit(",".join(["A"] * 27))
    assert code != 0 and "at most 26" in text
    code, text = emit("A,B")
    assert code == 0, text


@pytest.fixture
def split(monkeypatch, tmp_path):
    """A repo and a local-only root side by side, the root outside the checkout."""
    repo_dir, local = tmp_path / "repo", tmp_path / "local"
    (repo_dir / ".git").mkdir(parents=True)
    local.mkdir()
    monkeypatch.chdir(repo_dir)
    monkeypatch.setattr(_pkg, "admission", _Admitted, raising=False)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _FIXTURE)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-research")
    monkeypatch.setenv("MACHINE_LOCAL_RESEARCH_LOCAL_ROOT", local.as_posix())
    return repo_dir, local


def test_local_only_puts_scratch_and_the_close_destination_outside_the_repo(split, capsys):
    repo_dir, local = split
    rel = _write_sizing(repo_dir, "--research-class", "corpus", "--research-source", "web")
    capsys.readouterr()
    code = cli_module.main(["--from-sizing", rel, "--local-only"])
    captured = capsys.readouterr()
    assert code == cli_module.EXIT_OK, captured.err
    reply = json.loads(captured.out)
    scratch = Path(reply["scratch_dir"])
    assert scratch.is_absolute() and local.resolve() in scratch.resolve().parents
    params = reply["next_action"]["params"]
    assert params["local_root"] == local.resolve().as_posix()
    assert Path(params["scratch_dir"]).resolve() == scratch.resolve()


def test_local_only_refuses_a_root_inside_a_checkout(split, capsys, monkeypatch):
    repo_dir, _ = split
    monkeypatch.setenv("MACHINE_LOCAL_RESEARCH_LOCAL_ROOT", (repo_dir / "corpus").as_posix())
    rel = _write_sizing(repo_dir, "--research-class", "corpus", "--research-source", "web")
    capsys.readouterr()
    assert cli_module.main(["--from-sizing", rel, "--local-only"]) == cli_module.EXIT_DATA_ERROR
    assert "inside the git checkout" in capsys.readouterr().err


def test_a_local_only_sizing_runs_local_only_without_the_flag(split, capsys):
    repo_dir, local = split
    rel = _write_sizing(
        repo_dir, "--research-class", "corpus", "--research-source", "web",
        "--research-destination", "local-only",
    )
    capsys.readouterr()
    code = cli_module.main(["--from-sizing", rel])
    captured = capsys.readouterr()
    assert code == cli_module.EXIT_OK, captured.err
    params = json.loads(captured.out)["next_action"]["params"]
    assert params["local_root"] == local.resolve().as_posix()


@pytest.mark.parametrize("link", [False, True])
def test_emit_refuses_nested_checkout_before_creating_local_scratch(split, link):
    from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

    root, local = split
    checkout = local / "nested"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
    parent = checkout
    if link:
        parent = local / "alias"
        try:
            parent.symlink_to(checkout, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlinks unavailable")
    with pytest.raises(PipelineEmitRefused, match="inside the git checkout"):
        op_module._research_route_setup(
            {"local_only": True, "scratch_dir": (parent / "new").as_posix()}, root, None, "What is X?"
        )
    assert not (checkout / "new").exists()
