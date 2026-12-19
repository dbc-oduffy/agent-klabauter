"""The emitted research script checks each probe's file before Scout: retry a required one once, then halt; note an optional one."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import coordinator_core.ops.dispatch_emit as _pkg
from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit import research_emit
from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.skipif(shutil.which("node") is None, reason="node absent"),
]

_PROBE_ROOT = Path(__file__).parent / "fixtures" / "pipeline_research_probe"
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_Q_LOCAL, _Q_OTHER = "Which keys exist in the config?", "Which settings tree exists?"

# Runs the composed script with stubbed host globals and a virtual file system: a probe agent writes the file named in
# its prompt on the call numbers the scenario lists, the check agent answers from that file system.
_DRIVER = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8').replace(/^export const meta/m, 'const meta');
const sc = JSON.parse(process.argv[3]);
const files = {};
const calls = [];
const counts = {};
const slugOf = (path) => (/probe-(.+)\.md$/.exec(path) || [])[1];
const agent = async (prompt, opts) => {
  const label = (opts && opts.label) || '';
  calls.push({ label, prompt });
  if (label.startsWith('probe:')) {
    const path = (/Write your report to: `([^`]+)`/.exec(prompt) || [])[1];
    const slug = slugOf(path);
    counts[slug] = (counts[slug] || 0) + 1;
    if ((sc.throwFor || []).includes(slug)) throw new Error('probe agent died');
    const on = (sc.writeOn || {})[slug];
    if (on !== undefined && on !== null && counts[slug] >= on) files[path] = (sc.emptyFor || []).includes(slug) ? '' : 'report';
    return 'done';
  }
  if (label.startsWith('probe-check')) {
    if (sc.check === 'none') return null;
    if (sc.check === 'throw') throw new Error('check died');
    const listed = prompt.split('not empty, and change nothing: ')[1].split('. Return missing')[0].split('; ');
    return { missing: listed.filter((p) => !files[p]) };
  }
  if (label === 'probe-note') {
    if (sc.noteFails) throw new Error('note died');
    return 'done';
  }
  return 'done';
};
const parallel = async (fns) => Promise.all(fns.map((f) => (typeof f === 'function' ? f() : f)));
const run = new Function('agent', 'parallel', 'phase', 'log', 'return (async () => {' + src + '\n})();');
run(agent, parallel, () => {}, () => {}).then((ret) => {
  console.log(JSON.stringify({ ret, calls, counts }));
}, (e) => { console.error(String((e && e.stack) || e)); process.exit(1); });
"""


@pytest.fixture
def repo(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_pkg, "admission", type("_A", (), {"await_admission": staticmethod(lambda *a, **k: {"verdict": "disabled"})}), raising=False)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _PROBE_ROOT)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-probe-file-gate")
    return tmp_path


def _script(repo, questions, mode="split", rerun_labels=None) -> str:
    ctx, _, _ = op_module._research_route_setup({"scout_questions": questions, "scout_mode": mode}, repo, None, "Feasibility ask")
    return compose_chain_script(
        ctx["segments"], run_id=ctx["run_id"], agent_type_host=None, legs=ctx["legs"], rerun_labels=rerun_labels,
    )


def _drive(script: str, tmp_path: Path, **scenario) -> dict:
    (tmp_path / "driver.js").write_text(_DRIVER, encoding="utf-8")
    (tmp_path / "script.js").write_text(script, encoding="utf-8")
    out = subprocess.run(
        ["node", str(tmp_path / "driver.js"), str(tmp_path / "script.js"), json.dumps(scenario)],
        capture_output=True, text=True, creationflags=_NOWIN,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _labels(run: dict, prefix: str) -> list[str]:
    return [c["label"] for c in run["calls"] if c["label"].startswith(prefix)]


def _scout_ran(run: dict) -> bool:
    return any(c["label"].startswith("scout") for c in run["calls"])


def _slug(text: str) -> str:
    return research_emit.scout_slugs([text])[0]


def _local(text, ref="claude-json-keys", **extra):
    return {"text": text, "targets": [{"target": "local", "ref": ref, **extra}]}


def _halt(run: dict) -> list[str]:
    return run["ret"]["segment_halts"][0]["decision_required"]


def test_every_probe_file_present_dispatches_each_probe_once_and_adds_nothing(repo, tmp_path):
    a, b = _slug(_Q_LOCAL), _slug(_Q_OTHER)
    script = _script(repo, [_local(_Q_LOCAL), _local(_Q_OTHER, "claude-settings-tree")])
    run = _drive(script, tmp_path, writeOn={a: 1, b: 1})
    assert run["counts"] == {a: 1, b: 1}
    assert _labels(run, "probe-check") == ["probe-check"] and not _labels(run, "probe-note")
    assert _scout_ran(run) and not run["ret"]["segment_halts"]


def test_required_probe_written_on_the_retry_runs_twice_and_scout_runs(repo, tmp_path):
    a, b = _slug(_Q_LOCAL), _slug(_Q_OTHER)
    script = _script(repo, [_local(_Q_LOCAL), _local(_Q_OTHER, "claude-settings-tree")])
    run = _drive(script, tmp_path, writeOn={a: 2, b: 1})
    assert run["counts"] == {a: 2, b: 1}
    assert _labels(run, "probe-check") == ["probe-check", "probe-check:retry"]
    assert _scout_ran(run) and not run["ret"]["segment_halts"]


@pytest.mark.parametrize("scenario", [
    {"writeOn": {}},
    {"writeOn": {"@": 1}, "emptyFor": ["@"]},
    {"writeOn": {}, "throwFor": ["@"]},
    {"writeOn": {"@": 99}},
])
def test_required_probe_still_missing_after_the_retry_halts_before_scout(repo, tmp_path, scenario):
    slug = _slug(_Q_LOCAL)
    scenario = json.loads(json.dumps(scenario).replace("@", slug))
    run = _drive(_script(repo, [_local(_Q_LOCAL)]), tmp_path, **scenario)
    assert run["counts"][slug] == 2 and not _scout_ran(run)
    assert not any(c["label"].startswith(("grounding", "close")) for c in run["calls"])
    halt = run["ret"]["segment_halts"][0]
    assert halt["halted"] == "scouts.probe"
    text = "\n".join(_halt(run))
    assert "claude-json-keys" in text and f"probe-{slug}.md" in text and "keys" in text


def test_a_check_with_no_verdict_is_a_missing_file(repo, tmp_path):
    slug = _slug(_Q_LOCAL)
    for check in ("none", "throw"):
        run = _drive(_script(repo, [_local(_Q_LOCAL)]), tmp_path, writeOn={slug: 1}, check=check)
        assert run["counts"][slug] == 2 and not _scout_ran(run)
        assert _halt(run)


def test_halt_names_the_command_for_the_host_os(repo, tmp_path):
    slug = _slug(_Q_LOCAL)
    run = _drive(_script(repo, [_local(_Q_LOCAL)]), tmp_path, writeOn={})
    commands = research_emit.probe_commands(_PROBE_ROOT)["claude-json-keys"]
    assert commands[research_emit.host_os_key()] in "\n".join(_halt(run))


def test_explicit_optional_need_runs_scout_and_states_the_probe_as_not_researched(repo, tmp_path):
    slug = _slug(_Q_LOCAL)
    script = _script(repo, [_local(_Q_LOCAL, need="optional")])
    run = _drive(script, tmp_path, writeOn={})
    assert run["counts"][slug] == 1 and _scout_ran(run) and not run["ret"]["segment_halts"]
    calls = [c["label"] for c in run["calls"]]
    assert calls.index("probe-note") < calls.index(next(c for c in calls if c.startswith("scout")))
    note = next(c["prompt"] for c in run["calls"] if c["label"] == "probe-note")
    assert _Q_LOCAL in note and "not researched" in note and f"probe-{slug}.md" in note


def test_the_return_value_names_the_unresearched_probe_when_the_brief_line_cannot_be_written(repo, tmp_path):
    slug = _slug(_Q_LOCAL)
    run = _drive(_script(repo, [_local(_Q_LOCAL, need="optional")]), tmp_path, writeOn={}, noteFails=True)
    assert _scout_ran(run)
    entry = next(r["returns"]["probe-check"] for r in run["ret"]["results"] if "probe-check" in r["returns"])
    assert entry["not_researched"][0]["probe"] == "claude-json-keys" and entry["not_researched"][0]["path"].endswith(f"probe-{slug}.md")


def test_explicit_required_need_halts_a_question_that_also_has_a_web_target(repo, tmp_path):
    question = {"text": _Q_LOCAL, "targets": ["web", {"target": "local", "ref": "claude-json-keys", "need": "required"}]}
    run = _drive(_script(repo, [question]), tmp_path, writeOn={})
    assert not _scout_ran(run) and _halt(run)


def test_no_need_given_is_required_for_a_local_only_question_and_optional_beside_another_target(repo, tmp_path):
    alone = _drive(_script(repo, [_local(_Q_LOCAL)]), tmp_path, writeOn={})
    assert not _scout_ran(alone) and _halt(alone)
    beside = _drive(_script(repo, [{"text": _Q_LOCAL, "targets": ["web", "local:claude-json-keys"]}]), tmp_path, writeOn={})
    assert _scout_ran(beside) and not beside["ret"]["segment_halts"] and _labels(beside, "probe-note")


def test_combine_mode_is_required_when_any_question_is(repo, tmp_path):
    questions = [_local(_Q_LOCAL), {"text": _Q_OTHER, "targets": ["web", "local:claude-settings-tree"]}]
    run = _drive(_script(repo, questions, mode="combine"), tmp_path, writeOn={})
    assert run["counts"] == {"question": 2} and not _scout_ran(run)
    assert "claude-json-keys" in "\n".join(_halt(run)) and "claude-settings-tree" in "\n".join(_halt(run))
    only_optional = [{"text": _Q_LOCAL, "targets": ["web", "local:claude-json-keys"]}]
    soft = _drive(_script(repo, only_optional, mode="combine"), tmp_path, writeOn={})
    assert _scout_ran(soft) and soft["counts"] == {"question": 1}


def test_a_rerun_with_labels_checks_only_the_probes_it_reruns(repo, tmp_path):
    a, b = _slug(_Q_LOCAL), _slug(_Q_OTHER)
    questions = [_local(_Q_LOCAL), _local(_Q_OTHER, "claude-settings-tree")]
    script = _script(repo, questions, rerun_labels=("probe:2",))
    run = _drive(script, tmp_path, writeOn={a: 1, b: 1})
    assert run["counts"] == {b: 1}
    check = next(c["prompt"] for c in run["calls"] if c["label"] == "probe-check")
    assert f"probe-{b}.md" in check and f"probe-{a}.md" not in check


def test_a_script_with_no_local_target_has_no_probe_check(repo):
    script = _script(repo, ["Plain web question about the subject?"])
    assert "probe-check" not in script and "probe-note" not in script


@pytest.mark.parametrize("platform, os_key", [("darwin", "macOS"), ("win32", "Windows"), ("linux", "Linux")])
def test_the_command_is_the_allowlist_form_for_each_os_with_the_ref_filled(platform, os_key):
    assert research_emit.host_os_key(platform) == os_key
    commands = research_emit.probe_commands(_PROBE_ROOT)
    questions = [
        _local(_Q_LOCAL, "credential-entries:github-token"),
    ]
    normal = [{"text": q["text"], "targets": [{"target": "local", "ref": q["targets"][0]["ref"]}]} for q in questions]
    (check,) = research_emit.probe_checks_for(normal, [{}], "split", commands, os_key)
    assert check.need == "required"
    assert check.commands == (commands["credential-entries"][os_key].replace("{ref}", "github-token"),)
    assert "{ref}" not in check.commands[0]


def test_the_ordinary_research_route_emits_the_check_ahead_of_the_first_scout(repo, capsys):
    argv = ["--research", "--ask", "Which top-level keys exist in the Claude config file?", "--target", "local=claude-json-keys"]
    assert cli_module.main(argv) == cli_module.EXIT_OK
    script = Path(json.loads(capsys.readouterr().out)["path"]).read_text(encoding="utf-8")
    command = research_emit.probe_commands(_PROBE_ROOT)["claude-json-keys"][research_emit.host_os_key()]
    assert "probe-check" in script and "'scout:'" in script
    assert script.index("probe-check") < script.index("'scout:'")
    assert json.dumps(command, ensure_ascii=True)[1:-1] in script
