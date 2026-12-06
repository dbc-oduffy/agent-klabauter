"""repo.induct through the coordinator-invoke entry (_dispatch_argv): AGENTS.md is written, CLAUDE.md never left, user bytes unchanged."""
import json

from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ops.repo_induct.tests.test_e2e_invoke import KEY, PROJECT_TYPE, box  # noqa: F401

USER_BYTES = b"# mine\r\nbytes \xff\xfe\x80 not utf-8\r\n"


def _induct(root, tmp_path, project_type=PROJECT_TYPE):
    params = {"root": str(root), "repo_key": KEY, "project_type": project_type}
    out, err, code = _dispatch_argv(["repo.induct", json.dumps(params)], str(tmp_path), allow_warm=False)
    assert code == 0, (out, err)
    return json.loads(out)["result"]


def _agents_step(result):
    return next(s for s in result["steps"] if s["step"] == "agents_md")


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and ".git" not in p.parts}


def test_fresh_root_gets_agents_md_and_no_claude_md(box):  # noqa: F811
    root, _, tmp_path = box
    result = _induct(root, tmp_path)

    assert result["ok"] is True, result
    assert _agents_step(result)["status"] == "done"
    assert (root / "AGENTS.md").read_bytes().startswith(b"# fifa_main")
    assert not (root / "CLAUDE.md").exists()


def test_claude_md_only_becomes_agents_md_with_user_bytes_unchanged(box):  # noqa: F811
    root, _, tmp_path = box
    (root / "CLAUDE.md").write_bytes(USER_BYTES)
    result = _induct(root, tmp_path)

    assert result["ok"] is True, result
    assert (root / "AGENTS.md").read_bytes() == USER_BYTES
    assert "CLAUDE.md" not in {p.name for p in root.iterdir()}
    assert _agents_step(result)["status"] == "done"


def test_both_files_merge_keeps_both_texts_byte_for_byte(box):  # noqa: F811
    root, _, tmp_path = box
    agents = b"agents text\r\n"
    (root / "AGENTS.md").write_bytes(agents)
    (root / "CLAUDE.md").write_bytes(USER_BYTES)
    result = _induct(root, tmp_path)

    merged = (root / "AGENTS.md").read_bytes()
    assert result["ok"] is True, result
    assert merged == agents + b"\r\n" + USER_BYTES
    assert "CLAUDE.md" not in {p.name for p in root.iterdir()}


def test_second_call_on_a_migrated_claude_md_root_changes_nothing(box):  # noqa: F811
    root, spawns, tmp_path = box
    (root / "CLAUDE.md").write_bytes(USER_BYTES)
    _induct(root, tmp_path)
    before = _tree(root)
    again = _induct(root, tmp_path)

    assert again["ok"] is True
    assert _agents_step(again)["status"] == "skipped"
    assert _agents_step(again)["changed"] == []
    assert _tree(root) == before
    assert len(spawns) == 1


def test_noncanonical_project_type_moves_nothing(box):  # noqa: F811
    root, _, tmp_path = box
    (root / "CLAUDE.md").write_bytes(USER_BYTES)
    before = _tree(root)
    result = _induct(root, tmp_path, project_type="web")

    assert result["ok"] is False
    assert _agents_step(result)["status"] == "failed"
    assert _tree(root) == before
    assert not (root / "AGENTS.md").exists()
