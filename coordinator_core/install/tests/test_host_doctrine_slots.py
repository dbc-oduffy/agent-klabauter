"""host_doctrine_slots: one live copy, five host slots, user bytes kept."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from coordinator_core.install import host_doctrine_slots as hds

seed = hds._seed()
B, E = seed.DOCTRINE_BEGIN, seed.DOCTRINE_END
CLAUDE_V1 = "# Doctrine\n\nLine one.\n"
RULES_V1 = "- Rule alpha.\n"
COPY_HOSTS = ("codex", "agy", "mistral", "muse")
USER_TEXTS = {
    "lf": b"user line\n",
    "crlf": b"user line\r\nsecond\r\n",
    "bom": b"\xef\xbb\xbfuser line\n",
    "no-final-newline": b"user line, no newline",
    "invalid-utf8": b"user \xff\xfe bytes\n",
}


@pytest.fixture(autouse=True)
def _mutation_allowed(monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    for var in [v for v in os.environ if v.startswith("GROK_CLAUDE_")]:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def box(tmp_path):
    source = tmp_path / "source"
    (source / "rules").mkdir(parents=True)
    (source / "AGENTS.md").write_text(CLAUDE_V1, encoding="utf-8", newline="")
    (source / "rules" / "rules.md").write_text(RULES_V1, encoding="utf-8", newline="")
    home, settings = tmp_path / "home", tmp_path / "settings"
    home.mkdir()
    return {"source": source, "home": home, "settings": settings, "env": {}, "live": hds.live_dir(settings)}


def _refresh(box, **kw):
    return hds.refresh_live_copy(box["source"], box["settings"], **kw)


def _apply(box, hosts, **kw):
    return hds.apply_slots(hosts, box["settings"], home=box["home"], env=box["env"], **kw)


def _remove(box, hosts):
    return hds.remove_slots(hosts, box["settings"], home=box["home"], env=box["env"])


def _slot(box, host):
    return hds.slot_path(host, box["home"], box["env"])


def _outside(path):
    text = path.read_bytes().decode("utf-8", errors="surrogateescape")
    before, _, after, note = seed._managed_parts(text, B, E)
    return seed._outside(before, after, note).encode("utf-8", errors="surrogateescape")


def _by_host(results):
    return {r.host: r for r in results}


def test_live_copy_holds_three_files_and_is_idempotent(box):
    assert {n for n, s in _refresh(box)} == {"AGENTS.md", "rules/rules.md", "doctrine.md"}
    assert (box["live"] / "AGENTS.md").read_text(encoding="utf-8") == CLAUDE_V1
    assert (box["live"] / "doctrine.md").read_text(encoding="utf-8").startswith(B + "\n")
    assert {s for _, s in _refresh(box)} == {"present"}


def test_check_writes_nothing(box):
    assert {s for _, s in _refresh(box, check=True)} == {"would-write"}
    assert not box["live"].exists()
    _refresh(box)
    for host in hds.HOSTS:
        _slot(box, host).parent.mkdir(parents=True, exist_ok=True)
    results = _apply(box, hds.HOSTS, check=True)
    assert {r.status for r in results} == {"would-created"}
    assert not any(_slot(box, h).exists() for h in hds.HOSTS)


@pytest.mark.parametrize("empty", ["", "  \n"])
def test_empty_or_missing_source_raises_and_live_copy_stays(box, empty):
    _refresh(box)
    before = (box["live"] / "doctrine.md").read_bytes()
    (box["source"] / "AGENTS.md").write_text(empty, encoding="utf-8")
    with pytest.raises(hds.DoctrineSourceError):
        _refresh(box)
    shutil.rmtree(box["source"])
    with pytest.raises(hds.DoctrineSourceError):
        _refresh(box)
    assert (box["live"] / "doctrine.md").read_bytes() == before


def test_non_utf8_source_raises_doctrine_source_error_and_live_copy_stays(box):
    _refresh(box)
    before = (box["live"] / "doctrine.md").read_bytes()
    (box["source"] / "rules" / "rules.md").write_bytes(b"- bad \xff\xfe byte\n")
    with pytest.raises(hds.DoctrineSourceError):
        _refresh(box)
    assert (box["live"] / "doctrine.md").read_bytes() == before


def test_live_copy_and_slots_survive_deletion_of_the_source_tree(box):
    _refresh(box)
    _apply(box, hds.HOSTS)
    shutil.rmtree(box["source"])
    assert "Line one." in (box["live"] / "doctrine.md").read_text(encoding="utf-8")
    for host in COPY_HOSTS:
        assert "Line one." in _slot(box, host).read_text(encoding="utf-8")
    assert "Line one." in _slot(box, "grok").read_text(encoding="utf-8")


def test_resolve_source_order(tmp_path):
    root = tmp_path / "plugin"
    assert hds.resolve_source(root) is None
    flat = root / "global-doctrine"
    flat.mkdir(parents=True)
    (flat / "CLAUDE.md").write_text("x")
    assert hds.resolve_source(root) == flat
    templated = root / "templates" / "global-doctrine"
    templated.mkdir(parents=True)
    (templated / "CLAUDE.md").write_text("x")
    assert hds.resolve_source(root) == templated
    authoring = tmp_path / "global-doctrine"
    authoring.mkdir()
    (authoring / "CLAUDE.md").write_text("x")
    assert hds.resolve_source(root) == templated
    (tmp_path / ".coordinator-dev-repo").write_text("")
    assert hds.resolve_source(root) == authoring


@pytest.mark.parametrize("host", COPY_HOSTS)
@pytest.mark.parametrize("kind", sorted(USER_TEXTS))
def test_user_bytes_kept_across_absent_existing_rerun_change_and_remove(box, host, kind):
    user = USER_TEXTS[kind]
    path = _slot(box, host)
    _refresh(box)

    assert _apply(box, [host])[0].status == "created"
    assert _apply(box, [host])[0].status == "present"
    assert _remove(box, [host])[0].status == "removed"
    assert not path.exists()

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(user)
    assert _apply(box, [host])[0].status == "added"
    assert path.read_bytes().startswith(user)
    assert _outside(path) == user
    assert _apply(box, [host])[0].status == "present"

    (box["source"] / "AGENTS.md").write_text("# Doctrine\n\nLine two.\n", encoding="utf-8", newline="")
    _refresh(box)
    assert _apply(box, [host])[0].status == "updated"
    text = path.read_bytes().decode("utf-8", errors="surrogateescape")
    assert "Line two." in text and "Line one." not in text
    assert _outside(path) == user

    assert _remove(box, [host])[0].status == "removed"
    assert path.read_bytes() == user


def test_a_failed_write_leaves_the_old_slot_bytes(box, monkeypatch):
    _refresh(box)
    path = _slot(box, "codex")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"user\n")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    result = _apply(box, ["codex"])[0]
    assert result.status == "error" and "disk full" in result.note
    assert path.read_bytes() == b"user\n"
    assert [p.name for p in path.parent.iterdir()] == ["AGENTS.md"]


def test_concurrent_edit_before_replace_is_not_overwritten(box, monkeypatch):
    _refresh(box)
    path = _slot(box, "codex")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"user\n")
    real = seed._managed_parts

    def edit_then_parse(text, begin, end):
        path.write_bytes(b"user\nedited by a peer\n")
        return real(text, begin, end)

    monkeypatch.setattr(seed, "_managed_parts", edit_then_parse)
    result = _apply(box, ["codex"])[0]
    assert result.status == "error"
    assert path.read_bytes() == b"user\nedited by a peer\n"


def test_half_marker_leaves_the_slot_unchanged(box):
    _refresh(box)
    path = _slot(box, "agy")
    path.parent.mkdir(parents=True)
    path.write_bytes(f"user\n{B}\nhalf a block\n".encode())
    before = path.read_bytes()
    assert _apply(box, ["agy"])[0].status == "half-marker"
    assert _remove(box, ["agy"])[0].status == "half-marker"
    assert path.read_bytes() == before


def test_user_symlink_slot_is_followed_and_stays_a_link(box):
    _refresh(box)
    path = _slot(box, "codex")
    path.parent.mkdir(parents=True)
    elsewhere = box["home"] / "dotfiles" / "agents.md"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"my dotfile\n")
    path.symlink_to(elsewhere)
    assert _apply(box, ["codex"])[0].status == "added"
    assert path.is_symlink()
    assert elsewhere.read_bytes().startswith(b"my dotfile\n") and B.encode() in elsewhere.read_bytes()


@pytest.mark.parametrize("host", COPY_HOSTS)
def test_slot_linked_into_the_live_copy_is_refused(box, host):
    _refresh(box)
    path = _slot(box, host)
    path.parent.mkdir(parents=True)
    path.symlink_to(box["live"] / "AGENTS.md")
    before = (box["live"] / "AGENTS.md").read_bytes()
    assert _apply(box, [host])[0].status == "refused"
    assert _remove(box, [host])[0].status == "refused"
    assert (box["live"] / "AGENTS.md").read_bytes() == before


def test_codex_prefers_a_nonblank_override(box):
    base = box["home"] / ".codex"
    base.mkdir()
    (base / "AGENTS.override.md").write_text("  \n")
    assert _slot(box, "codex") == base / "AGENTS.md"
    (base / "AGENTS.override.md").write_text("override text\n")
    assert _slot(box, "codex") == base / "AGENTS.override.md"
    _refresh(box)
    _apply(box, ["codex"])
    assert not (base / "AGENTS.md").exists()
    assert _outside(base / "AGENTS.override.md") == b"override text\n"


def test_env_homes_move_the_slots(box, tmp_path):
    box["env"] = {"CODEX_HOME": str(tmp_path / "c"), "VIBE_HOME": str(tmp_path / "v"),
                  "XDG_CONFIG_HOME": str(tmp_path / "x"), "GROK_HOME": str(tmp_path / "g")}
    assert _slot(box, "codex") == tmp_path / "c" / "AGENTS.md"
    assert _slot(box, "mistral") == tmp_path / "v" / "AGENTS.md"
    assert _slot(box, "muse") == tmp_path / "x" / "muse" / "AGENTS.md"
    assert _slot(box, "grok") == tmp_path / "g" / "rules" / hds.GROK_SLOT_NAME
    assert _slot(box, "agy") == box["home"] / ".gemini" / "GEMINI.md"


def test_caps_and_unknown_caps(box):
    _refresh(box)
    big = "x" * 30000
    (box["source"] / "AGENTS.md").write_text(big, encoding="utf-8")
    _refresh(box)
    by = _by_host(_apply(box, ["codex", "agy", "mistral", "muse"]))
    assert by["codex"].status == "created"
    assert by["agy"].status == "error" and "24000-byte" in by["agy"].note
    assert by["mistral"].status == "created" and "bytes; host cap unknown" in by["mistral"].note
    assert by["muse"].status == "created" and "host cap unknown" in by["muse"].note
    assert not _slot(box, "agy").exists()


def test_one_failed_host_never_stops_the_others(box):
    _refresh(box)
    _slot(box, "codex").parent.mkdir(parents=True)
    _slot(box, "codex").mkdir()
    by = _by_host(_apply(box, ["codex", "agy"]))
    assert by["codex"].status == "error"
    assert by["agy"].status == "created"


def test_paths_override_names_explicit_slots(box, tmp_path):
    _refresh(box)
    explicit = tmp_path / "explicit" / "rules.md"
    result = _apply(box, ["codex"], paths={"codex": explicit})[0]
    assert result.status == "created" and result.path == explicit and explicit.is_file()
    assert not _slot(box, "codex").exists()


def test_machine_mutation_switch_refuses_live_copy_and_slots(box, monkeypatch):
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(OSError):
        _refresh(box)
    assert not box["live"].exists()
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION")
    _refresh(box)
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    by = _by_host(_apply(box, ["codex", "grok"]))
    assert by["codex"].status == by["grok"].status == "refused"
    assert not _slot(box, "codex").exists() and not os.path.lexists(_slot(box, "grok"))


def test_apply_without_a_live_copy_reports_it(box):
    assert {r.status for r in _apply(box, hds.HOSTS)} == {"no-live-copy"}


def test_unknown_host_is_an_error_result(box):
    _refresh(box)
    assert _apply(box, ["vim"])[0].status == "error"
    assert _remove(box, ["vim"])[0].status == "error"


def test_grok_links_to_the_live_doctrine_and_follows_refresh(box):
    _refresh(box)
    result = _apply(box, ["grok"])[0]
    path = _slot(box, "grok")
    assert (result.status, result.mode) == ("created", "link")
    assert path.is_symlink() and os.path.realpath(path) == os.path.realpath(box["live"] / "doctrine.md")
    (box["source"] / "AGENTS.md").write_text("# Doctrine\n\nLine two.\n", encoding="utf-8")
    _refresh(box)
    assert "Line two." in path.read_text(encoding="utf-8")
    assert _apply(box, ["grok"])[0].status == "present"
    assert _remove(box, ["grok"])[0].status == "removed"
    assert not os.path.lexists(path) and (box["live"] / "doctrine.md").is_file()


def test_grok_symlink_refused_falls_back_to_a_copy(box, monkeypatch):
    _refresh(box)

    def refused(src, dst, *a, **k):
        raise OSError("privilege not held")

    monkeypatch.setattr(os, "symlink", refused)
    result = _apply(box, ["grok"])[0]
    path = _slot(box, "grok")
    assert (result.status, result.mode) == ("created", "copy")
    assert path.is_file() and not path.is_symlink()
    assert path.read_bytes() == (box["live"] / "doctrine.md").read_bytes()
    assert _apply(box, ["grok"])[0].status == "present"
    (box["source"] / "AGENTS.md").write_text("# Doctrine\n\nLine two.\n", encoding="utf-8")
    _refresh(box)
    assert _apply(box, ["grok"])[0].status == "updated"
    assert "Line two." in path.read_text(encoding="utf-8")
    assert [p.name for p in path.parent.iterdir()] == [hds.GROK_SLOT_NAME]
    assert _remove(box, ["grok"])[0].status == "removed"


def test_grok_user_owned_file_is_left_and_reported(box):
    _refresh(box)
    path = _slot(box, "grok")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"my own grok rule\n")
    assert _apply(box, ["grok"])[0].status == "user-file"
    assert _remove(box, ["grok"])[0].status == "user-file"
    assert path.read_bytes() == b"my own grok rule\n"


def test_grok_symlink_to_another_file_is_user_text(box):
    _refresh(box)
    path = _slot(box, "grok")
    path.parent.mkdir(parents=True)
    mine = box["home"] / "mine.md"
    mine.write_bytes(b"mine\n")
    path.symlink_to(mine)
    assert _apply(box, ["grok"])[0].status == "user-file"
    assert path.is_symlink() and mine.read_bytes() == b"mine\n"


def test_grok_half_marker_file_is_left(box):
    _refresh(box)
    path = _slot(box, "grok")
    path.parent.mkdir(parents=True)
    path.write_bytes(f"{B}\nhalf\n".encode())
    assert _apply(box, ["grok"])[0].status == "half-marker"
    assert path.read_bytes() == f"{B}\nhalf\n".encode()


def _claude_covers(box):
    claude = box["home"] / ".claude"
    (claude / "rules").mkdir(parents=True)
    (claude / "CLAUDE.md").write_bytes((box["live"] / "AGENTS.md").read_bytes())
    (claude / "rules" / "rules.md").write_bytes((box["live"] / "rules" / "rules.md").read_bytes())


def test_claude_covering_grok_writes_no_slot_and_removes_ours(box):
    _refresh(box)
    assert _apply(box, ["grok"])[0].status == "created"
    _claude_covers(box)
    result = _apply(box, ["grok"])[0]
    assert (result.status, result.mode) == ("removed", "covered")
    assert not os.path.lexists(_slot(box, "grok"))
    assert _apply(box, ["grok"])[0].status == "covered"
    assert not os.path.lexists(_slot(box, "grok"))


def test_claude_with_other_text_does_not_cover_grok(box):
    _refresh(box)
    _claude_covers(box)
    (box["home"] / ".claude" / "CLAUDE.md").write_bytes(b"my own text\n")
    assert _apply(box, ["grok"])[0].status == "created"


def test_claude_covering_leaves_a_user_grok_file(box):
    _refresh(box)
    _claude_covers(box)
    path = _slot(box, "grok")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"mine\n")
    assert _apply(box, ["grok"])[0].status == "covered"
    assert path.read_bytes() == b"mine\n"


@pytest.mark.parametrize("scan_off", ["config-agents", "config-rules", "env-agents", "env-rules", "config-unparsable"])
def test_claude_scan_off_in_grok_writes_the_slot(box, scan_off):
    _refresh(box)
    _claude_covers(box)
    grok = box["home"] / ".grok"
    grok.mkdir()
    if scan_off.startswith("config-agents"):
        (grok / "config.toml").write_text("[compat.claude]\nagents = false\n")
    elif scan_off == "config-rules":
        (grok / "config.toml").write_text("[compat.claude]\nrules = false\n")
    elif scan_off == "config-unparsable":
        (grok / "config.toml").write_text("[compat.claude\n")
    elif scan_off == "env-agents":
        box["env"] = {"GROK_CLAUDE_AGENTS_ENABLED": "false"}
    else:
        box["env"] = {"GROK_CLAUDE_RULES_ENABLED": "False"}
    assert _apply(box, ["grok"])[0].status == "created"


def test_claude_scan_on_config_still_covers(box):
    _refresh(box)
    _claude_covers(box)
    grok = box["home"] / ".grok"
    grok.mkdir()
    (grok / "config.toml").write_text("[compat.claude]\nagents = true\nrules = true\n")
    assert _apply(box, ["grok"])[0].status == "covered"
    assert not os.path.lexists(_slot(box, "grok"))


def test_grok_slot_dir_inside_the_live_copy_is_refused(box):
    _refresh(box)
    (box["home"] / ".grok").mkdir()
    (box["home"] / ".grok" / "rules").symlink_to(box["live"], target_is_directory=True)
    assert _apply(box, ["grok"])[0].status == "refused"
    assert sorted(p.name for p in box["live"].iterdir()) == ["AGENTS.md", "doctrine.md", "rules"]


def test_source_names_prefer_agents_and_mirror_the_seed_module():
    assert hds.SOURCE_NAMES == ("AGENTS.md", "CLAUDE.md") == seed.SOURCE_NAMES


def test_doctrine_source_file_prefers_agents_then_falls_back(tmp_path):
    assert hds.doctrine_source_file(tmp_path) is None
    (tmp_path / "CLAUDE.md").write_text("legacy")
    assert hds.doctrine_source_file(tmp_path) == tmp_path / "CLAUDE.md"
    (tmp_path / "AGENTS.md").write_text("new")
    assert hds.doctrine_source_file(tmp_path) == tmp_path / "AGENTS.md"


def test_resolve_source_accepts_either_name(tmp_path):
    root = tmp_path / "plugin"
    flat = root / "global-doctrine"
    flat.mkdir(parents=True)
    (flat / "AGENTS.md").write_text("x")
    assert hds.resolve_source(root) == flat


def test_legacy_claude_source_still_refreshes_into_live_agents(box):
    (box["source"] / "AGENTS.md").unlink()
    (box["source"] / "CLAUDE.md").write_text(CLAUDE_V1, encoding="utf-8", newline="")
    assert {n for n, s in _refresh(box)} == {"AGENTS.md", "rules/rules.md", "doctrine.md"}
    assert (box["live"] / "AGENTS.md").read_text(encoding="utf-8") == CLAUDE_V1
    assert not (box["live"] / "CLAUDE.md").exists()


def test_agents_wins_over_a_legacy_claude_beside_it(box):
    (box["source"] / "CLAUDE.md").write_text("# Legacy\n", encoding="utf-8")
    _refresh(box)
    assert (box["live"] / "AGENTS.md").read_text(encoding="utf-8") == CLAUDE_V1


def test_stale_live_claude_is_removed_after_agents_is_written(box):
    _refresh(box)
    stale = box["live"] / "CLAUDE.md"
    stale.write_text("old doctrine\n", encoding="utf-8")
    assert ("CLAUDE.md", "would-remove") in _refresh(box, check=True)
    assert stale.exists()
    assert ("CLAUDE.md", "removed") in _refresh(box)
    assert not stale.exists() and (box["live"] / "AGENTS.md").is_file()
    assert "CLAUDE.md" not in {n for n, _ in _refresh(box)}


def test_stale_live_claude_stays_when_the_source_is_refused(box):
    _refresh(box)
    stale = box["live"] / "CLAUDE.md"
    stale.write_text("old doctrine\n", encoding="utf-8")
    (box["source"] / "AGENTS.md").write_text("", encoding="utf-8")
    with pytest.raises(hds.DoctrineSourceError):
        _refresh(box)
    assert stale.exists()


def test_stale_live_claude_removal_honours_the_machine_mutation_switch(box, monkeypatch):
    _refresh(box)
    stale = box["live"] / "CLAUDE.md"
    stale.write_text("old doctrine\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(OSError):
        _refresh(box)
    assert stale.exists()


def test_apply_slots_renders_the_codex_block_from_live_agents(box):
    _refresh(box)
    assert _apply(box, ["codex"])[0].status == "created"
    text = _slot(box, "codex").read_text(encoding="utf-8")
    assert "Line one." in text and "Rule alpha." in text


def test_apply_slots_falls_back_to_a_legacy_live_claude(box):
    _refresh(box)
    (box["live"] / "AGENTS.md").rename(box["live"] / "CLAUDE.md")
    assert _apply(box, ["codex"])[0].status == "created"
    assert "Line one." in _slot(box, "codex").read_text(encoding="utf-8")


def test_write_surface_is_declared():
    assert hds.WRITE_SURFACE.writer_id == "host-doctrine-slots"
