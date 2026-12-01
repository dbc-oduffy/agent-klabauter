import pytest

from coordinator_core.ops import repo_setup
from coordinator_core.ops.repo_induct._doctrine_fill import fill_doctrine
from coordinator_core.ue_project_detection import declared_project

KEY = "repos.fifa_main"
_TEMPLATE = (
    "# {{PROJECT_NAME}}\n{{GLOBAL_EXTENDS_LINE}}\ntype={{PROJECT_TYPE}} subtypes=[{{SUBTYPES}}]\n{{PROJECT_TYPE_BLOCK}}\n"
)


@pytest.fixture(autouse=True)
def plugin_templates(tmp_path_factory, monkeypatch):
    plugin = tmp_path_factory.mktemp("plugin")
    tdir = plugin / "skills" / "repo-setup" / "templates"
    tdir.mkdir(parents=True)
    (tdir / "CLAUDE.md.template").write_text(_TEMPLATE, encoding="utf-8")
    (tdir / "project-type-block.game-dev.template").write_text("GAME-BLOCK", encoding="utf-8")
    monkeypatch.setattr(repo_setup, "_plugin_root", lambda: plugin)
    return plugin


def _by_step(records):
    return {r["step"]: r for r in records}


def test_absent_files_created_and_declared(tmp_path):
    recs = _by_step(fill_doctrine(tmp_path, KEY, "game-dev"))
    assert recs["agents_md"]["status"] == "done"
    assert recs["agents_md"]["changed"] == [str(tmp_path / "AGENTS.md")]
    assert recs["coordinator_local_md"]["status"] == "done"
    agents = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "# fifa_main" in agents and "type=game-dev" in agents and "GAME-BLOCK" in agents
    assert not (tmp_path / "CLAUDE.md").exists()
    assert declared_project(tmp_path).project_type == "game-dev"


def test_agents_md_without_resolvable_templates_fails_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(repo_setup, "_plugin_root", lambda: None)
    recs = _by_step(fill_doctrine(tmp_path, KEY, "general"))
    assert recs["agents_md"]["status"] == "failed"
    assert not (tmp_path / "AGENTS.md").exists()
    assert recs["coordinator_local_md"]["status"] == "done"


def test_agents_md_with_unsubstituted_token_fails_and_writes_nothing(tmp_path, plugin_templates):
    (plugin_templates / "skills" / "repo-setup" / "templates" / "CLAUDE.md.template").write_text(
        "{{UNKNOWN_TOKEN}}", encoding="utf-8"
    )
    recs = _by_step(fill_doctrine(tmp_path, KEY, "general"))
    assert recs["agents_md"]["status"] == "failed"
    assert not (tmp_path / "AGENTS.md").exists()


def test_second_run_changes_nothing(tmp_path):
    fill_doctrine(tmp_path, KEY, "general")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    recs = fill_doctrine(tmp_path, KEY, "general")
    assert [r["status"] for r in recs] == ["skipped", "skipped"]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_existing_claude_md_becomes_byte_identical_agents_md(tmp_path):
    original = b"# mine\r\n\xc3\xa9 keep\r\n\xff"
    (tmp_path / "CLAUDE.md").write_bytes(original)
    recs = _by_step(fill_doctrine(tmp_path, KEY, "general"))
    assert recs["agents_md"]["status"] == "done"
    assert recs["agents_md"]["changed"] == [str(tmp_path / "AGENTS.md"), str(tmp_path / "CLAUDE.md")]
    assert (tmp_path / "AGENTS.md").read_bytes() == original
    assert not (tmp_path / "CLAUDE.md").exists()

    again = _by_step(fill_doctrine(tmp_path, KEY, "general"))
    assert again["agents_md"]["status"] == "skipped"
    assert again["agents_md"]["changed"] == []
    assert (tmp_path / "AGENTS.md").read_bytes() == original


def test_both_files_merge_keeps_both_texts_and_rerun_appends_nothing(tmp_path):
    (tmp_path / "AGENTS.md").write_bytes(b"agents text\n")
    (tmp_path / "CLAUDE.md").write_bytes(b"claude text\n")
    recs = _by_step(fill_doctrine(tmp_path, KEY, "general"))
    assert recs["agents_md"]["status"] == "done"
    merged = (tmp_path / "AGENTS.md").read_bytes()
    assert b"agents text\n" in merged and b"claude text\n" in merged
    assert not (tmp_path / "CLAUDE.md").exists()
    fill_doctrine(tmp_path, KEY, "general")
    assert (tmp_path / "AGENTS.md").read_bytes() == merged


def test_blocked_migration_is_failed_and_removes_nothing(tmp_path):
    (tmp_path / "AGENTS.md").mkdir()
    (tmp_path / "CLAUDE.md").write_bytes(b"keep\n")
    recs = _by_step(fill_doctrine(tmp_path, KEY, "general"))
    assert recs["agents_md"]["status"] == "failed"
    assert (tmp_path / "CLAUDE.md").read_bytes() == b"keep\n"


@pytest.mark.parametrize("bad", ["web", "a..b"])
def test_refused_project_type_moves_nothing(tmp_path, bad):
    (tmp_path / "CLAUDE.md").write_bytes(b"keep\n")
    recs = _by_step(fill_doctrine(tmp_path, KEY, bad))
    assert recs["agents_md"]["status"] == "failed"
    assert (tmp_path / "CLAUDE.md").read_bytes() == b"keep\n"
    assert not (tmp_path / "AGENTS.md").exists()


def test_conflicting_type_refused_without_write(tmp_path):
    local = tmp_path / "coordinator.local.md"
    local.write_bytes(b"---\nproject_type: general\n---\nbody\n")
    before = local.read_bytes()
    recs = _by_step(fill_doctrine(tmp_path, KEY, "game-dev"))
    assert recs["coordinator_local_md"]["status"] == "failed"
    assert "project_type_conflict" in recs["coordinator_local_md"]["detail"]
    assert local.read_bytes() == before
    assert declared_project(tmp_path).project_type == "general"


def test_existing_local_md_without_key_gains_it_and_keeps_rest(tmp_path):
    local = tmp_path / "coordinator.local.md"
    local.write_bytes(b"---\r\ntest_cmd: pytest\r\n---\r\nbody\r\n")
    recs = _by_step(fill_doctrine(tmp_path, KEY, "general"))
    assert recs["coordinator_local_md"]["status"] == "done"
    assert local.read_bytes() == b"---\r\nproject_type: general\r\ntest_cmd: pytest\r\n---\r\nbody\r\n"
    assert declared_project(tmp_path).project_type == "general"


def test_local_md_without_frontmatter_gets_one(tmp_path):
    local = tmp_path / "coordinator.local.md"
    local.write_bytes(b"# notes\n")
    fill_doctrine(tmp_path, KEY, "general")
    assert local.read_bytes() == b"---\nproject_type: general\n---\n\n# notes\n"
    assert declared_project(tmp_path).project_type == "general"


def test_dot_claude_local_md_is_ignored_and_the_root_file_is_created(tmp_path):
    (tmp_path / ".claude").mkdir()
    dot = tmp_path / ".claude" / "coordinator.local.md"
    dot.write_bytes(b"---\nfoo: 1\n---\n")
    fill_doctrine(tmp_path, KEY, "general")
    assert dot.read_bytes() == b"---\nfoo: 1\n---\n"
    assert declared_project(tmp_path).source_file == tmp_path / "coordinator.local.md"


def test_unsafe_project_type_refused_and_nothing_declared(tmp_path):
    recs = _by_step(fill_doctrine(tmp_path, KEY, "x\n---\nevil: 1"))
    assert recs["coordinator_local_md"]["status"] == "failed"
    assert not (tmp_path / "coordinator.local.md").exists()


@pytest.mark.parametrize("bad", ["a..b", "..", "general\n"])
def test_dotdot_or_newline_project_type_fails_both_steps(tmp_path, bad):
    recs = fill_doctrine(tmp_path, KEY, bad)
    assert [r["status"] for r in recs] == ["failed", "failed"]
    assert not (tmp_path / "coordinator.local.md").exists() and not (tmp_path / "AGENTS.md").exists()


@pytest.mark.parametrize("legacy", ["web", "meta", "unreal", "python"])
def test_non_canonical_project_type_fails_local_md_without_write(tmp_path, legacy):
    recs = _by_step(fill_doctrine(tmp_path, KEY, legacy))
    assert recs["coordinator_local_md"]["status"] == "failed"
    assert "not canonical" in recs["coordinator_local_md"]["detail"]
    assert recs["agents_md"]["status"] == "failed"
    assert not (tmp_path / "AGENTS.md").exists()
    assert not (tmp_path / "coordinator.local.md").exists()


@pytest.mark.parametrize("canonical", ["general", "game-dev", "web-dev", "data-science"])
def test_each_canonical_project_type_is_declared(tmp_path, canonical):
    recs = _by_step(fill_doctrine(tmp_path, KEY, canonical))
    assert recs["coordinator_local_md"]["status"] == "done"
    assert declared_project(tmp_path).project_type == canonical


def test_root_with_dotdot_segment_fails_both_steps(tmp_path):
    (tmp_path / "sub").mkdir()
    recs = fill_doctrine(tmp_path / "sub" / "..", KEY, "general")
    assert [r["status"] for r in recs] == ["failed", "failed"]
    assert not (tmp_path / "coordinator.local.md").exists()


def test_missing_root_fails_both_steps(tmp_path):
    recs = fill_doctrine(tmp_path / "nope", KEY, "general")
    assert [r["status"] for r in recs] == ["failed", "failed"]
