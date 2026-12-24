"""run_shell: facts, the size-bounded shell, and the day index that rolls to a new part."""

from __future__ import annotations

import json

from coordinator_core.distill import run_shell
from coordinator_core.distill.run_shell import RunFacts

RUN = "warp-2026-12-20-demo-20261220T101500-abcdef"
DAY = "2026-12-20"


def _put(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _facts(**kw):
    base = dict(run=RUN, started=DAY, ended=DAY, sizing="state/sizings/s.yaml",
                outcome="landed", wiki=("docs/wiki/a.md",), ask_line="do the thing")
    base.update(kw)
    return RunFacts(**base)


def test_gather_facts_reads_the_run_records(tmp_path):
    run_dir = f"state/warp/{RUN}"
    _put(tmp_path, f"{run_dir}/run.json", json.dumps({"sizing_rel": "state/sizings/s.yaml"}))
    _put(tmp_path, f"{run_dir}/halted.json",
         json.dumps({"state": "abandoned", "superseded_evidence": {"at": "2026-12-21T01:00:00Z"}}))
    _put(tmp_path, f"{run_dir}/pm-intent.md", "## PM intent (verbatim)\n\n> make it small\n")
    _put(tmp_path, f"state/run-evidence/{RUN}/outcome.json",
         json.dumps({"state": "landed", "closure": {"verdict": "finished"}}))
    facts = run_shell.gather_facts(tmp_path, RUN, "docs/wiki/a.md")
    assert facts == RunFacts(RUN, DAY, "2026-12-21", "state/sizings/s.yaml",
                             "landed (finished)", ("docs/wiki/a.md",), "make it small")


def test_gather_facts_writes_unknown_for_what_is_absent(tmp_path):
    facts = run_shell.gather_facts(tmp_path, "adhoc", [])
    assert facts == RunFacts("adhoc", "unknown", "unknown", "unknown", "unknown", ("unknown",), "unknown")
    text = run_shell.render_shell(facts, "state/records/ask-index/x.md")
    for key in ("started", "ended", "sizing", "outcome", "wiki"):
        assert f"- {key}: unknown" in text


def test_shell_of_the_longest_inputs_fits_and_has_no_heading(tmp_path):
    long = "é" * 2000
    facts = _facts(run=long, started=long, ended=long, sizing=long, outcome=long,
                   wiki=tuple(f"{long}{n}" for n in range(12)), ask_line=long)
    text = run_shell.render_shell(facts, long)
    assert len(text.encode("utf-8")) <= run_shell.SHELL_MAX_BYTES == 1024
    assert not [ln for ln in text.split("\n") if ln.startswith("## ")]
    assert "more" in text
    assert run_shell.is_shell(text) and run_shell.is_shell(text.encode("utf-8"))


def test_shell_names_three_pages_then_counts_the_rest():
    pages = tuple(f"docs/wiki/{n}.md" for n in range(5))
    text = run_shell.render_shell(_facts(wiki=pages), "i.md")
    assert "- wiki: docs/wiki/0.md, docs/wiki/1.md, docs/wiki/2.md, +2 more\n" in text


def test_is_shell_tests_the_first_line_only():
    assert not run_shell.is_shell(f"# Requirements\n{run_shell.SHELL_MARK}\n")
    assert not run_shell.is_shell(b"")
    assert run_shell.is_shell(run_shell.SHELL_MARK + "\r\nmore")


def test_index_line_escapes_and_caps(tmp_path):
    line = run_shell.render_index_line(_facts(ask_line="a|b\nc" + "x" * 500))
    assert line.count("\n") == 1 and line.endswith("\n")
    ask = line.split(" | ")[1]
    assert ask.startswith("a\\|b c") and len(ask.replace("\\|", "|")) == 200


def test_day_index_rolls_to_a_second_part_before_the_limit(tmp_path):
    size = len(run_shell.render_index_line(_facts()).encode("utf-8"))
    first = run_shell.index_file_for(tmp_path, DAY, size)
    assert first == "state/records/ask-index/2026-12/2026-12-20.md"
    _put(tmp_path, first, "x" * (run_shell.INDEX_MAX_BYTES - size))
    assert run_shell.index_file_for(tmp_path, DAY, size) == first
    assert run_shell.index_file_for(tmp_path, DAY, size, {first: 1}).endswith("/2026-12-20-2.md")
    assert run_shell.index_file_for(tmp_path, DAY, size + 1).endswith("/2026-12-20-2.md")


def test_indexed_runs_spans_every_part_of_the_day_only(tmp_path):
    folder = "state/records/ask-index/2026-12"
    _put(tmp_path, f"{folder}/{DAY}.md", run_shell.render_index_line(_facts(run="one")))
    _put(tmp_path, f"{folder}/{DAY}-2.md", run_shell.render_index_line(_facts(run="two")))
    _put(tmp_path, f"{folder}/2026-12-21.md", run_shell.render_index_line(_facts(run="other")))
    assert run_shell.indexed_runs(tmp_path, DAY) == {"one", "two"}
    assert run_shell.indexed_runs(tmp_path, "2027-01-01") == set()
