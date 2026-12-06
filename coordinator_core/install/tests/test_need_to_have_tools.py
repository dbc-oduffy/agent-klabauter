"""need_to_have_tools: apply, check and revert on tmp paths only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.install import need_to_have_tools as ntt
from coordinator_core.install import resolution_journal

pytestmark = pytest.mark.complete

PLUGINS = ntt._plugin_keys()
SERVER = ntt._HOLO_SERVER
EXAMPLE_FLEET_SLUG = "example-store-repo".replace("example-fleet", "delp" + "hi")


@pytest.fixture(autouse=True)
def _no_journal(monkeypatch):
    rows = []
    monkeypatch.setattr(resolution_journal, "record_resolution", lambda *a, **k: rows.append(a))
    return rows


@pytest.fixture
def box(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    return {"config": config, "ledger": tmp_path / "ledger.json", "tmp": tmp_path}


def make_repo(tmp_path: Path, name: str, *, ue: str | None = None) -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / ".git").mkdir()
    if ue == "marker":
        (root / "Game.uproject").write_text("{}", encoding="utf-8")
    elif ue == "declared":
        (root / "coordinator.local.md").write_text(
            "---\nproject_type: game-dev\nproject_subtypes: [unreal]\n---\n", encoding="utf-8"
        )
    return root


def kw(box, repos, *, ue_peer=True):
    if ue_peer:
        peer = box["tmp"] / "_ue_peer"
        if not peer.exists():
            peer = make_repo(box["tmp"], "_ue_peer", ue="marker")
        repos = {**repos, "_ue_peer": peer}
    return {"repos": repos, "config_dir": box["config"], "ledger": box["ledger"]}


def local(root: Path) -> dict:
    return json.loads((root / ".claude" / "settings.local.json").read_text(encoding="utf-8"))


def write_local(root: Path, doc: dict) -> None:
    (root / ".claude").mkdir(exist_ok=True)
    (root / ".claude" / "settings.local.json").write_text(json.dumps(doc), encoding="utf-8")


def user(box) -> dict:
    return json.loads((box["config"] / "settings.json").read_text(encoding="utf-8"))


def test_non_ue_repo_gets_connectors_off_plugins_off_and_server_denied(box):
    root = make_repo(box["tmp"], "plain")
    ntt.apply(**kw(box, {"plain": root}))
    doc = local(root)
    assert doc["disableClaudeAiConnectors"] is True
    assert all(doc["enabledPlugins"][k] is False for k in PLUGINS)
    assert doc["deniedMcpServers"] == [{"serverName": SERVER}]
    assert user(box)["env"]["CLAUDE_CODE_ENABLE_CFC"] == "0"


@pytest.mark.parametrize("how", ["marker", "declared"])
def test_ue_repo_enables_plugins_and_does_not_deny_server(box, how):
    root = make_repo(box["tmp"], "ue", ue=how)
    ntt.apply(**kw(box, {"ue": root}))
    doc = local(root)
    assert all(doc["enabledPlugins"][k] is True for k in PLUGINS)
    assert "deniedMcpServers" not in doc
    assert doc["disableClaudeAiConnectors"] is True


def test_example_store_repo_by_slug_gets_no_connector_write(box):
    root = make_repo(box["tmp"], "anything")
    ntt.apply(**kw(box, {EXAMPLE_FLEET_SLUG: root}))
    assert "disableClaudeAiConnectors" not in local(root)
    assert "enabledPlugins" in local(root)


def test_example_store_repo_by_origin_name_gets_no_connector_write(box):
    root = make_repo(box["tmp"], "renamed")
    (root / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/acme/' + EXAMPLE_FLEET_SLUG + ".git\n", encoding="utf-8"
    )
    ntt.apply(**kw(box, {"other": root}))
    assert "disableClaudeAiConnectors" not in local(root)


@pytest.mark.parametrize("value", [True, False])
def test_operator_values_in_local_file_are_kept(box, value):
    root = make_repo(box["tmp"], "plain")
    write_local(
        root,
        {
            "disableClaudeAiConnectors": value,
            "enabledPlugins": {PLUGINS[0]: value},
            "other": {"keep": 1},
        },
    )
    (box["config"] / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_ENABLE_CFC": "1", "X": "y"}}))
    ntt.apply(**kw(box, {"plain": root}))
    doc = local(root)
    assert doc["disableClaudeAiConnectors"] is value
    assert doc["enabledPlugins"][PLUGINS[0]] is value
    assert doc["other"] == {"keep": 1}
    assert user(box)["env"] == {"CLAUDE_CODE_ENABLE_CFC": "1", "X": "y"}
    if value:
        assert "deniedMcpServers" not in doc
    else:
        assert doc["deniedMcpServers"] == [{"serverName": SERVER}]
    ok, _ = ntt.check(**kw(box, {"plain": root}))
    assert ok


def test_committed_settings_json_is_never_written_and_its_keys_win(box):
    root = make_repo(box["tmp"], "plain")
    committed = root / ".claude" / "settings.json"
    committed.parent.mkdir()
    text = json.dumps({"disableClaudeAiConnectors": False, "enabledPlugins": {PLUGINS[1]: True}})
    committed.write_text(text, encoding="utf-8")
    ntt.apply(**kw(box, {"plain": root}))
    assert committed.read_text(encoding="utf-8") == text
    doc = local(root)
    assert "disableClaudeAiConnectors" not in doc
    assert PLUGINS[1] not in doc["enabledPlugins"]
    assert "deniedMcpServers" not in doc


def test_second_apply_is_idempotent(box):
    root = make_repo(box["tmp"], "plain")
    ntt.apply(**kw(box, {"plain": root}))
    before = ((root / ".claude" / "settings.local.json").read_bytes(), box["ledger"].read_bytes())
    assert ntt.apply(**kw(box, {"plain": root})) == []
    assert before == ((root / ".claude" / "settings.local.json").read_bytes(), box["ledger"].read_bytes())


def test_verdict_flips_both_ways(box):
    root = make_repo(box["tmp"], "plain")
    ntt.apply(**kw(box, {"plain": root}))
    (root / "Game.uproject").write_text("{}", encoding="utf-8")
    ntt.apply(**kw(box, {"plain": root}))
    doc = local(root)
    assert all(doc["enabledPlugins"][k] is True for k in PLUGINS)
    assert "deniedMcpServers" not in doc
    (root / "Game.uproject").unlink()
    ntt.apply(**kw(box, {"plain": root}))
    doc = local(root)
    assert all(doc["enabledPlugins"][k] is False for k in PLUGINS)
    assert doc["deniedMcpServers"] == [{"serverName": SERVER}]


def test_example_store_repo_match_clears_a_ledger_connector_write(box):
    root = make_repo(box["tmp"], "plain")
    ntt.apply(**kw(box, {"plain": root}))
    assert local(root)["disableClaudeAiConnectors"] is True
    ntt.apply(**kw(box, {EXAMPLE_FLEET_SLUG: root}))
    assert "disableClaudeAiConnectors" not in local(root)


def test_operator_takeover_is_never_rewritten(box):
    root = make_repo(box["tmp"], "plain")
    ntt.apply(**kw(box, {"plain": root}))
    doc = local(root)
    doc["disableClaudeAiConnectors"] = False
    del doc["enabledPlugins"][PLUGINS[0]]
    write_local(root, doc)
    ntt.apply(**kw(box, {"plain": root}))
    ntt.apply(**kw(box, {"plain": root}))
    doc = local(root)
    assert doc["disableClaudeAiConnectors"] is False
    assert PLUGINS[0] not in doc["enabledPlugins"]
    ok, _ = ntt.check(**kw(box, {"plain": root}))
    assert ok


def test_check_fails_on_a_missing_key_and_passes_after_apply(box):
    root = make_repo(box["tmp"], "plain")
    ok, lines = ntt.check(**kw(box, {"plain": root}))
    assert not ok and any("missing" in ln for ln in lines)
    ntt.apply(**kw(box, {"plain": root}))
    ok, lines = ntt.check(**kw(box, {"plain": root}))
    assert ok and len(lines) == 3


def test_revert_restores_original_parsed_content_and_removes_created_files(box):
    existing = make_repo(box["tmp"], "existing")
    original = {"permissions": {"allow": ["x"]}, "enabledPlugins": {"other@m": True}}
    write_local(existing, original)
    fresh = make_repo(box["tmp"], "fresh")
    (box["config"] / "settings.json").write_text(json.dumps({"env": {"A": "b"}, "model": "m"}))
    ntt.apply(**kw(box, {"existing": existing, "fresh": fresh}))
    assert (fresh / ".claude" / "settings.local.json").exists()
    ntt.revert(**kw(box, {}))
    assert local(existing) == original
    assert not (fresh / ".claude").exists()
    assert user(box) == {"env": {"A": "b"}, "model": "m"}


def test_revert_leaves_values_the_operator_changed(box):
    root = make_repo(box["tmp"], "plain")
    ntt.apply(**kw(box, {"plain": root}))
    doc = local(root)
    doc["disableClaudeAiConnectors"] = False
    write_local(root, doc)
    ntt.revert(**kw(box, {}))
    assert local(root) == {"disableClaudeAiConnectors": False}


def test_opt_out_survives_a_later_apply_and_check_passes(box):
    root = make_repo(box["tmp"], "plain")
    ntt.apply(**kw(box, {"plain": root}))
    ntt.revert(**kw(box, {"plain": root}))
    assert ntt.apply(**kw(box, {"plain": root})) == []
    assert not (root / ".claude").exists()
    ok, _ = ntt.check(**kw(box, {"plain": root}))
    assert ok


def test_main_apply_clears_the_opt_out(box, monkeypatch):
    root = make_repo(box["tmp"], "plain")
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(ntt, "_default_repos", lambda: {"plain": root})
    monkeypatch.setattr(ntt, "_default_config_dir", lambda: box["config"])
    monkeypatch.setattr(ntt, "_default_ledger", lambda: box["ledger"])
    assert ntt.main(["--revert"]) == 0
    assert not (root / ".claude").exists()
    assert ntt.main(["--apply"]) == 0
    assert local(root)["disableClaudeAiConnectors"] is True
    assert ntt.main(["--check"]) == 0


def test_main_refuses_apply_and_revert_under_the_machine_mutation_switch(box, monkeypatch, capsys):
    root = make_repo(box["tmp"], "plain")
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    monkeypatch.setattr(ntt, "_default_repos", lambda: {"plain": root})
    monkeypatch.setattr(ntt, "_default_config_dir", lambda: box["config"])
    monkeypatch.setattr(ntt, "_default_ledger", lambda: box["ledger"])
    assert ntt.main(["--apply"]) != 0
    assert ntt.main(["--revert"]) != 0
    assert not (root / ".claude").exists() and not box["ledger"].exists()
    assert ntt.main(["--check"]) == 1


def test_root_whose_claude_is_the_config_dir_is_skipped(box):
    home = box["tmp"] / "home"
    home.mkdir()
    config = home / ".claude"
    config.mkdir()
    box["config"] = config
    ntt.apply(**kw(box, {"home": home}))
    assert not (config / "settings.local.json").exists()
    assert user(box)["env"]["CLAUDE_CODE_ENABLE_CFC"] == "0"


def test_malformed_and_non_object_json_untouched_and_other_repos_still_written(box):
    bad = make_repo(box["tmp"], "bad")
    arr = make_repo(box["tmp"], "arr")
    good = make_repo(box["tmp"], "good")
    (bad / ".claude").mkdir()
    (bad / ".claude" / "settings.local.json").write_text("{nope", encoding="utf-8")
    write_local(arr, {})
    (arr / ".claude" / "settings.local.json").write_text("[]", encoding="utf-8")
    lines = ntt.apply(**kw(box, {"bad": bad, "arr": arr, "good": good}))
    assert (bad / ".claude" / "settings.local.json").read_text(encoding="utf-8") == "{nope"
    assert (arr / ".claude" / "settings.local.json").read_text(encoding="utf-8") == "[]"
    assert local(good)["disableClaudeAiConnectors"] is True
    assert sum(ln.startswith("skipped") for ln in lines) == 2
    ok, _ = ntt.check(**kw(box, {"bad": bad}))
    assert not ok


def test_created_file_is_excluded_from_git_and_revert_removes_the_line(box):
    root = make_repo(box["tmp"], "plain")
    exclude = root / ".git" / "info" / "exclude"
    ntt.apply(**kw(box, {"plain": root}))
    assert ".claude/settings.local.json" in exclude.read_text(encoding="utf-8").splitlines()
    ntt.apply(**kw(box, {"plain": root}))
    assert exclude.read_text(encoding="utf-8").splitlines().count(".claude/settings.local.json") == 1
    ntt.revert(**kw(box, {}))
    assert not exclude.exists()


def test_existing_file_is_not_added_to_exclude_and_git_file_is_skipped(box):
    tracked = make_repo(box["tmp"], "tracked")
    write_local(tracked, {})
    worktree = make_repo(box["tmp"], "wt")
    (worktree / ".git").rmdir()
    (worktree / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    ntt.apply(**kw(box, {"tracked": tracked, "wt": worktree}))
    assert not (tracked / ".git" / "info" / "exclude").exists()
    assert local(worktree)["disableClaudeAiConnectors"] is True


def test_interruption_between_ledger_and_target_write_resumes(box, monkeypatch):
    root = make_repo(box["tmp"], "plain")
    real = ntt.atomic_write_bytes

    def dying(target, data, **kw_):
        if Path(target).name == "settings.local.json":
            raise OSError("killed")
        return real(target, data, **kw_)

    monkeypatch.setattr(ntt, "atomic_write_bytes", dying)
    lines = ntt.apply(**kw(box, {"plain": root}))
    assert any(ln.startswith("skipped") for ln in lines)
    ledger = json.loads(box["ledger"].read_text(encoding="utf-8"))
    states = {r["state"] for t in ledger["targets"].values() for r in t["items"].values()}
    assert "pending" in states
    monkeypatch.setattr(ntt, "atomic_write_bytes", real)
    ntt.apply(**kw(box, {"plain": root}))
    assert local(root)["disableClaudeAiConnectors"] is True
    ledger = json.loads(box["ledger"].read_text(encoding="utf-8"))
    assert all(
        r["state"] == "written"
        for t in ledger["targets"].values()
        for r in t["items"].values()
    )
    ok, _ = ntt.check(**kw(box, {"plain": root}))
    assert ok


def test_interruption_after_target_write_is_not_read_as_takeover(box, monkeypatch):
    root = make_repo(box["tmp"], "plain")
    real = ntt._save_ledger
    calls = {"n": 0}

    def flaky(path, ledger):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("killed after target write")
        return real(path, ledger)

    monkeypatch.setattr(ntt, "_save_ledger", flaky)
    ntt.apply(**kw(box, {"plain": root}))
    monkeypatch.setattr(ntt, "_save_ledger", real)
    ntt.apply(**kw(box, {"plain": root}))
    ok, lines = ntt.check(**kw(box, {"plain": root}))
    assert ok, lines
    assert not any("operator-kept" in ln for ln in lines)


def test_apply_journals_the_files_it_wrote(box, _no_journal):
    root = make_repo(box["tmp"], "plain")
    ntt.apply(**kw(box, {"plain": root}))
    assert {row[0] for row in _no_journal} == {"need-to-have-tools"}
    assert {row[1] for row in _no_journal} == {0, 1, 2}


def test_plugin_source_and_publish_mirror_clones_are_never_written(box):
    plugin = make_repo(box["tmp"], "plugin")
    (plugin / ".claude-plugin").mkdir()
    mirror = make_repo(box["tmp"], "mirror")
    (mirror / "PUBLISH_MIRROR").write_text("x", encoding="utf-8")
    lines = ntt.apply(**kw(box, {"plugin": plugin, "mirror": mirror}))
    assert not (plugin / ".claude" / "settings.local.json").exists()
    assert not (mirror / ".claude" / "settings.local.json").exists()
    assert any("skipped plugin" in ln for ln in lines) and any("skipped mirror" in ln for ln in lines)


def test_box_without_a_ue_repo_gets_no_example_game_repo_entries(box):
    root = make_repo(box["tmp"], "plain")
    ntt.apply(**kw(box, {"plain": root}, ue_peer=False))
    doc = local(root)
    assert doc["disableClaudeAiConnectors"] is True
    assert "enabledPlugins" not in doc and "deniedMcpServers" not in doc
    ok, _ = ntt.check(**kw(box, {"plain": root}, ue_peer=False))
    assert ok
