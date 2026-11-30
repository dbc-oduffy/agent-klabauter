"""dispatch.stage_rag_gate excuses halted-segment agents and scouts superseded by a passing rescout."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import rag_use
from coordinator_core.ops.dispatch_emit import stage_rag_gate_op as gate

SESSION = "sess-excuse"
RUN_ID = "pipeline-research-20261129T173946-43c8ec"
CLAIM = "coordinator:research-scout"
SEGMENTS = ["seg-a", "seg-b"]
RAG = "mcp__project-rag__project_symbol"


def _tool_use(msg_id, name):
    return json.dumps({"requestId": f"r-{msg_id}", "message": {
        "id": msg_id, "model": "claude-sonnet-5-5", "role": "assistant",
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "content": [{"type": "tool_use", "id": f"t-{msg_id}", "name": name, "input": {}}]}})


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(rag_use, "rag_tier", lambda _root, **_kw: "rag")
    roles = tmp_path / "plugin" / rag_use.GATED_ROLES_RELPATH
    roles.parent.mkdir(parents=True)
    roles.write_text(json.dumps({"gated": ["*research-scout*"], "exempt": ["*executor*"]}), encoding="utf-8")
    scratch = tmp_path / "scratch-run"
    wf = tmp_path / "projects" / "slug" / SESSION / "subagents" / "workflows" / "wf_one"
    wf.mkdir(parents=True)
    agents: list[tuple[str, str]] = []

    def add(agent_id, label, rag_calls, where="seg-a", agent_type=CLAIM, prompt=None):
        agents.append((agent_id, label))
        (wf / "journal.jsonl").write_text(
            "\n".join(json.dumps({"type": "started", "agentId": a, "label": l}) for a, l in agents) + "\n",
            encoding="utf-8")
        text = prompt if prompt is not None else (
            f"run {RUN_ID}: write under {scratch}/{where}/out.md" if where else f"run {RUN_ID}: write {scratch}/x.md")
        head = json.dumps({"type": "user", "message": {"role": "user", "content": text}})
        lines = [head] + [_tool_use(f"{agent_id}-{i}", n) for i, n in enumerate([RAG] * rag_calls + ["Read"])]
        (wf / f"agent-{agent_id}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (wf / f"agent-{agent_id}.meta.json").write_text(json.dumps({"agentType": agent_type}), encoding="utf-8")

    def call(**over):
        params = {"repo_root": str(repo), "run_id": RUN_ID, "session_id": SESSION,
                  "plugin_root": str(tmp_path / "plugin"), "segment_dirs": SEGMENTS,
                  "scratch_dir": str(scratch), "halted_segments": []}
        params.update(over)
        return gate._handler(params)

    call.add = add
    call.scratch = scratch
    return call


def _by_label(out):
    return {w["label"]: w for w in out["per_worker"]}


def test_silent_claim_agent_in_halted_segment_is_excused(env):
    env.add("a1", "specialist:1", 2, where="seg-b")
    env.add("a2", "notebooklm-research-scout", 0, where="seg-a")
    out = env(halted_segments=["seg-a"])
    assert "halted_by" not in out and out["verdict"] == "ok"
    row = _by_label(out)["notebooklm-research-scout"]
    assert row["verdict"] == "excused" and row["excused_by"] == "halted_segment"


def test_silent_claim_agent_in_live_segment_still_halts(env):
    env.add("a1", "specialist:1", 0, where="seg-b")
    env.add("a2", "other:1", 0, where="seg-a")
    out = env(halted_segments=["seg-a"])
    assert out["verdict"] == rag_use.RAG_NOT_USED
    assert [a["agent_id"] for a in out["halted_by"]["agents"]] == ["a1"]
    assert _by_label(out)["specialist:1"]["verdict"] == "fail"


def test_agent_naming_a_live_segment_as_well_is_not_excused(env):
    env.add("a1", "spec:1", 0, prompt=f"run {RUN_ID} {env.scratch}/seg-a/x and {env.scratch}/seg-b/y")
    out = env(halted_segments=["seg-a"])
    assert [a["agent_id"] for a in out["halted_by"]["agents"]] == ["a1"]
    assert "excused_by" not in out["per_worker"][0]


def test_empty_segment_dirs_excuses_nothing(env):
    env.add("a1", "spec:1", 0, where="seg-a")
    out = env(halted_segments=["seg-a"], segment_dirs=[])
    assert out["halted_by"]["halted"] == rag_use.HALT_EXAMPLE_RETRIEVAL_REPO_UNUSED
    out = env(halted_segments=["seg-a"], segment_dirs=None, scratch_dir="")
    assert out["verdict"] == rag_use.RAG_NOT_USED


def test_backslash_forms_attribute_the_segment(env):
    win = str(env.scratch).replace("/", "\\") + "\\seg-a\\out.md"
    env.add("a1", "spec:1", 0, prompt=f"run {RUN_ID} write {win}")
    assert "halted_by" not in env(halted_segments=["seg-a"])


def test_json_escaped_backslashes_in_an_unparseable_head_attribute_the_segment(env):
    env.add("a1", "spec:1", 0, prompt="placeholder")
    escaped = json.dumps(str(env.scratch).replace("/", "\\") + "\\seg-a\\out.md")[1:-1]
    path = next(env.scratch.parent.rglob("agent-a1.jsonl"))
    path.write_text(f'{{"type":"user","message":{{"content":"run {RUN_ID} {escaped}', encoding="utf-8")
    assert "halted_by" not in env(halted_segments=["seg-a"])


def test_root_segment_agent_is_halted_when_a_halted_name_is_not_a_segment_dir(env):
    env.add("a1", "spec:1", 0, where=None)
    assert "halted_by" not in env(halted_segments=["root-pipeline"])
    assert env(halted_segments=["seg-a"])["verdict"] == rag_use.RAG_NOT_USED
    assert env(halted_segments=[])["verdict"] == rag_use.RAG_NOT_USED


def test_agent_naming_neither_scratch_nor_segment_is_never_excused(env):
    env.add("a1", "spec:1", 0, prompt=f"run {RUN_ID} elsewhere")
    assert env(halted_segments=["seg-a", "root-pipeline"])["verdict"] == rag_use.RAG_NOT_USED


def test_halted_segment_agent_is_excused_from_ue_cadence_too(env, monkeypatch):
    monkeypatch.setattr(rag_use, "rag_tier", lambda _root, **_kw: "ue")
    monkeypatch.setattr("coordinator_core.bash_guards._rag_serving.serves_repo", lambda _cwd=None: True)
    roles = env.scratch.parent / "plugin" / rag_use.GATED_ROLES_RELPATH
    roles.write_text(json.dumps({"gated": ["*research-scout*"],
                                 "ue_cadence": {"window_tool_calls": 3, "min_rag_calls": 1}}), encoding="utf-8")
    env.add("a1", "spec:1", 1, where="seg-a")
    path = next(env.scratch.parent.rglob("agent-a1.jsonl"))
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(lines + [_tool_use(f"a1-r{i}", "Read") for i in range(6)]) + "\n", encoding="utf-8")
    assert env()["halted_by"]["halted"] == rag_use.HALT_EXAMPLE_RETRIEVAL_REPO_CADENCE
    assert "halted_by" not in env(halted_segments=["seg-a"])


def test_silent_scout_with_a_passing_rescout_is_excused(env):
    env.add("a1", "scout-sonnet:1", 0)
    env.add("a2", "rescout:1", 2)
    out = env()
    assert "halted_by" not in out and out["verdict"] == "ok"
    row = _by_label(out)["scout-sonnet:1"]
    assert row["verdict"] == "excused" and row["excused_by"] == "rescout"
    assert _by_label(out)["rescout:1"]["verdict"] == "pass"


def test_scout_without_a_rescout_halts(env):
    env.add("a1", "scout-haiku:1", 0)
    env.add("a2", "scout-haiku:2", 3)
    out = env()
    assert [a["agent_id"] for a in out["halted_by"]["agents"]] == ["a1"]


def test_a_silent_rescout_leaves_everything_halting(env):
    env.add("a1", "scout-sonnet:1", 0)
    env.add("a2", "rescout:1", 2)
    env.add("a3", "rescout:2", 0)
    out = env()
    assert {a["agent_id"] for a in out["halted_by"]["agents"]} == {"a1", "a3"}


def test_rescout_must_share_the_subject_and_segment(env):
    env.add("a1", "subj:scout:2", 0, where="seg-a")
    env.add("a2", "subj:rescout:1", 1, where="seg-b")
    env.add("a3", "other:rescout:1", 1, where="seg-a")
    out = env()
    assert [a["agent_id"] for a in out["halted_by"]["agents"]] == ["a1"]
    env.add("a4", "subj:rescout:2", 1, where="seg-a")
    out = env()
    assert "halted_by" not in out and _by_label(out)["subj:scout:2"]["excused_by"] == "rescout"


def test_fallback_suffix_and_halted_segment_wins_over_rescout(env):
    env.add("a1", "scout-sonnet:1:fallback", 0, where="seg-a")
    env.add("a2", "rescout:1", 1, where="seg-a")
    assert _by_label(env())["scout-sonnet:1:fallback"]["excused_by"] == "rescout"
    assert _by_label(env(halted_segments=["seg-a"]))["scout-sonnet:1:fallback"]["excused_by"] == "halted_segment"


def test_non_scout_silent_agent_is_not_rescued_by_a_rescout(env):
    env.add("a1", "specialist:1", 0)
    env.add("a2", "rescout:1", 2)
    assert [a["agent_id"] for a in env()["halted_by"]["agents"]] == ["a1"]


def test_excused_rows_is_pure_and_skips_unknown_and_ungated():
    roles = {"gated": ["*research-scout*"], "exempt": []}
    rows = [
        {"agent_id": "g", "agent_type": CLAIM, "label": "scout-sonnet:1", "rag_calls": 0},
        {"agent_id": "r", "agent_type": CLAIM, "label": "rescout:1", "rag_calls": 1},
        {"agent_id": "u", "agent_type": CLAIM, "label": "scout-haiku:1", "rag_calls": None},
        {"agent_id": "x", "agent_type": "coordinator:executor", "label": "scout-haiku:2", "rag_calls": 0},
    ]
    assert gate.excused_rows(rows, roles, set(), {}) == {"g": "rescout"}
    assert gate.excused_rows(rows, roles, {"u", "x", "r"}, {}) == {"g": "rescout", "r": "halted_segment"}
