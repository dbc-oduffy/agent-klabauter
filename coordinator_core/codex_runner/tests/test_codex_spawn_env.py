"""shape_codex_child: PATH placement, writable TEMP/TMP, trailing preflight."""

from __future__ import annotations

import json
import os

import tomllib
from pathlib import Path

import pytest

from coordinator_core.codex_runner import sandbox_preflight
from coordinator_core.codex_runner.codex_spawn_env import place_installed_pwsh, rekey_hook_trust, shape_codex_child
from coordinator_core.codex_runner.sandbox_preflight import SandboxSetupRefused


def _dir_with_pwsh(root, *parts) -> str:
    d = root.joinpath(*parts)
    d.mkdir(parents=True)
    (d / "pwsh.exe").write_text("")
    return str(d)


@pytest.fixture
def win(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: True)


def _layout(tmp_path, *, ps7: bool = True) -> tuple[dict[str, str], str, str, str]:
    pf = tmp_path / "ProgramFiles"
    ps7_dir = _dir_with_pwsh(pf, "PowerShell", "7") if ps7 else str(pf / "PowerShell" / "7")
    apps = _dir_with_pwsh(tmp_path, "WindowsApps")
    private = tmp_path / "private-bin"
    private.mkdir()
    return {"ProgramFiles": str(pf)}, ps7_dir, apps, str(private)


def _path(env):
    return env["PATH"].split(os.pathsep)


def test_windowsapps_first_gets_ps7_first_and_alias_dropped(tmp_path: Path, win) -> None:
    environ, ps7, apps, _ = _layout(tmp_path)
    env = {"PATH": os.pathsep.join([apps, "other"])}
    out = shape_codex_child(env, writable_root=None, environ=environ, windows=True)
    assert out is env
    assert _path(env) == [ps7, "other"]


def test_leading_private_bin_stays_first(tmp_path: Path, win) -> None:
    environ, ps7, apps, private = _layout(tmp_path)
    env = {"PATH": os.pathsep.join([private, apps, "other"])}
    shape_codex_child(env, writable_root=None, environ=environ, windows=True)
    assert _path(env) == [private, ps7, "other"]


def test_later_ps7_duplicate_dropped(tmp_path: Path, win) -> None:
    environ, ps7, apps, private = _layout(tmp_path)
    env = {"PATH": os.pathsep.join([private, apps, ps7])}
    shape_codex_child(env, writable_root=None, environ=environ, windows=True)
    assert _path(env) == [private, ps7]


def test_ps7_already_first_holder_alias_still_dropped(tmp_path: Path, win) -> None:
    environ, ps7, apps, private = _layout(tmp_path)
    env = {"PATH": os.pathsep.join([private, ps7, apps])}
    shape_codex_child(env, writable_root=None, environ=environ, windows=True)
    assert _path(env) == [private, ps7]


def test_windowsapps_dir_without_pwsh_kept(tmp_path: Path, win) -> None:
    environ, ps7, _, _ = _layout(tmp_path)
    bare = tmp_path / "WindowsApps2" / "WindowsApps"
    bare.mkdir(parents=True)
    env = {"PATH": os.pathsep.join([str(bare), ps7])}
    shape_codex_child(env, writable_root=None, environ=environ, windows=True)
    assert _path(env) == [str(bare), ps7]


def test_place_installed_pwsh_no_real_pwsh_leaves_env(tmp_path: Path) -> None:
    environ, _, apps, _ = _layout(tmp_path, ps7=False)
    env = {"PATH": apps}
    assert place_installed_pwsh(env, environ, windows=True) is env
    assert env == {"PATH": apps}


def test_place_installed_pwsh_non_windows_leaves_env(tmp_path: Path) -> None:
    environ, _, apps, _ = _layout(tmp_path)
    env = {"PATH": apps}
    assert place_installed_pwsh(env, environ, windows=False) is env
    assert env == {"PATH": apps}


def test_ps7_appended_when_no_entry_holds_pwsh(tmp_path: Path, win) -> None:
    environ, ps7, _, private = _layout(tmp_path)
    env = {"PATH": private}
    shape_codex_child(env, writable_root=None, environ=environ, windows=True)
    assert _path(env) == [private, ps7]


def test_path_key_case_preserved(tmp_path: Path, win) -> None:
    environ, ps7, apps, _ = _layout(tmp_path)
    env = {"Path": apps}
    shape_codex_child(env, writable_root=None, environ=environ, windows=True)
    assert env["Path"].split(os.pathsep) == [ps7] and "PATH" not in env


def test_no_ps7_with_windowsapps_only_refuses(tmp_path: Path, win) -> None:
    environ, _, apps, _ = _layout(tmp_path, ps7=False)
    env = {"PATH": apps}
    with pytest.raises(SandboxSetupRefused):
        shape_codex_child(env, writable_root=None, environ=environ, windows=True)


def test_writable_root_sets_existing_temp_tmp(tmp_path: Path, win) -> None:
    environ, _, apps, _ = _layout(tmp_path)
    root = tmp_path / "repo"
    root.mkdir()
    env = {"PATH": apps, "TEMP": "x", "TMP": "y"}
    shape_codex_child(env, writable_root=root, environ=environ, windows=True)
    want = root / "scratch" / "codex-tmp"
    assert want.is_dir()
    assert env["TEMP"] == env["TMP"] == str(want)


def test_writable_root_none_leaves_temp_tmp(tmp_path: Path, win) -> None:
    environ, _, apps, _ = _layout(tmp_path)
    env = {"PATH": apps, "TEMP": "x", "TMP": "y"}
    shape_codex_child(env, writable_root=None, environ=environ, windows=True)
    assert (env["TEMP"], env["TMP"]) == ("x", "y")
    assert not (tmp_path / "scratch").exists()


def test_non_windows_leaves_path_untouched_but_sets_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    environ, _, apps, _ = _layout(tmp_path)
    env = {"PATH": apps}
    shape_codex_child(env, writable_root=tmp_path, environ=environ, windows=False)
    assert env["PATH"] == apps
    assert env["TEMP"] == str(tmp_path / "scratch" / "codex-tmp")


def test_preflight_runs_last_on_shaped_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    environ, ps7, apps, _ = _layout(tmp_path)
    seen = []
    monkeypatch.setattr(
        "coordinator_core.codex_runner.codex_spawn_env.check_pwsh_launchable",
        lambda e: seen.append((_path(e)[0], e.get("TEMP"))),
    )
    env = {"PATH": apps}
    shape_codex_child(env, writable_root=tmp_path, environ=environ, windows=True)
    assert seen == [(ps7, str(tmp_path / "scratch" / "codex-tmp"))]


def _real_home(tmp_path):
    real = tmp_path / "real-codex"
    real.mkdir()
    hooks = real / "hooks.json"
    hooks.write_text('{"hooks": {}}')
    other = str(tmp_path / "project" / ".codex" / "hooks.json")
    (real / "config.toml").write_text(
        f"[hooks.state.'{hooks}:pre_tool_use:0:0']\ntrusted_hash = \"sha256:aa\"\n\n"
        f"[hooks.state.'{hooks}:session_start:0:1']\ntrusted_hash = \"sha256:bb\"\n\n"
        f"[hooks.state.'{other}:session_start:0:0']\ntrusted_hash = \"sha256:cc\"\n"
    )
    (real / "auth.json").write_text("{}")
    return real, hooks, other


def _isolated(tmp_path, real):
    root = tmp_path / "repo"
    root.mkdir(exist_ok=True)
    env = {"CODEX_HOME": str(real)}
    shape_codex_child(
        env,
        writable_root=root,
        environ={"CODEX_SANDBOX": "seatbelt"},
        windows=False,
    )
    return root / "scratch" / "codex-home", env


def test_isolated_home_carries_hooks_and_rekeys_trust(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    real, hooks, other = _real_home(tmp_path)
    home, env = _isolated(tmp_path, real)
    assert env["CODEX_HOME"] == str(home)
    assert (home / "hooks.json").read_text() == hooks.read_text()
    cfg = (home / "config.toml").read_text()
    mine = home / "hooks.json"
    assert f"[hooks.state.'{mine}:pre_tool_use:0:0']" in cfg
    assert f"[hooks.state.'{mine}:session_start:0:1']" in cfg
    assert str(hooks) not in cfg
    assert f"[hooks.state.'{other}:session_start:0:0']" in cfg
    assert 'trusted_hash = "sha256:aa"' in cfg


def test_interactive_caller_keeps_real_home_and_gets_no_hooks_seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    real, _, _ = _real_home(tmp_path)
    env = {"CODEX_HOME": str(real)}
    shape_codex_child(env, writable_root=None, environ={}, windows=False)
    assert env["CODEX_HOME"] == str(real)


def test_worker_launch_always_gets_seeded_home_even_on_writable_real_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    real, _, _ = _real_home(tmp_path)
    root = tmp_path / "repo"
    root.mkdir()
    env = {"CODEX_HOME": str(real)}
    shape_codex_child(env, writable_root=root, environ={}, windows=False)
    assert env["CODEX_HOME"] == str(root / "scratch" / "codex-home")
    assert (root / "scratch" / "codex-home" / "hooks.json").is_file()


def test_refreshed_config_is_rekeyed_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    real, hooks, _ = _real_home(tmp_path)
    home, _ = _isolated(tmp_path, real)
    cfg = real / "config.toml"
    cfg.write_text(cfg.read_text() + f"\n[hooks.state.'{hooks}:stop:0:0']\ntrusted_hash = \"sha256:dd\"\n")
    st = (home / "config.toml").stat().st_mtime + 10
    os.utime(cfg, (st, st))
    _isolated(tmp_path, real)
    assert f"[hooks.state.'{home / 'hooks.json'}:stop:0:0']" in (home / "config.toml").read_text()


_EXAMPLE_RETRIEVAL_REPO = '[mcp_servers.example_retrieval_repo]\nurl = "http://127.0.0.1:8767/mcp"\n\n[mcp_servers.example_retrieval_repo.env]\nA = "1"\n'


def test_newer_isolated_config_gains_real_mcp_servers_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    real, hooks, _ = _real_home(tmp_path)
    home, _ = _isolated(tmp_path, real)
    cfg = real / "config.toml"
    cfg.write_text(cfg.read_text() + "\n" + _EXAMPLE_RETRIEVAL_REPO)
    old = (home / "config.toml").stat().st_mtime - 10
    os.utime(cfg, (old, old))
    _isolated(tmp_path, real)
    text = (home / "config.toml").read_text()
    assert _EXAMPLE_RETRIEVAL_REPO in text
    assert text.count("[mcp_servers.example_retrieval_repo]") == 1
    assert f"[hooks.state.'{home / 'hooks.json'}:pre_tool_use:0:0']" in text
    assert str(hooks) not in text
    before = text
    _isolated(tmp_path, real)
    assert (home / "config.toml").read_text() == before


def test_isolated_mcp_server_changed_or_removed_follows_real_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    real, _, _ = _real_home(tmp_path)
    cfg = real / "config.toml"
    cfg.write_text(_EXAMPLE_RETRIEVAL_REPO + "\n" + cfg.read_text())
    home, _ = _isolated(tmp_path, real)
    assert "8767" in (home / "config.toml").read_text()
    cfg.write_text(cfg.read_text().replace("8767", "9999"))
    older = (home / "config.toml").stat().st_mtime - 10
    os.utime(cfg, (older, older))
    _isolated(tmp_path, real)
    assert "9999" in (home / "config.toml").read_text()
    cfg.write_text(cfg.read_text().replace(_EXAMPLE_RETRIEVAL_REPO.replace("8767", "9999"), ""))
    os.utime(cfg, (older, older))
    _isolated(tmp_path, real)
    text = (home / "config.toml").read_text()
    assert "mcp_servers" not in text
    assert "[hooks.state." in text


def test_stale_pre_rekey_home_is_rekeyed_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    real, hooks, _ = _real_home(tmp_path)
    home = tmp_path / "repo" / "scratch" / "codex-home"
    home.mkdir(parents=True)
    stale = home / "config.toml"
    stale.write_text((real / "config.toml").read_text())
    st = (real / "config.toml").stat().st_mtime + 10
    os.utime(stale, (st, st))
    _isolated(tmp_path, real)
    cfg = stale.read_text()
    assert f"[hooks.state.'{home / 'hooks.json'}:pre_tool_use:0:0']" in cfg
    assert str(hooks) not in cfg
    assert (home / "hooks.json").is_file()


_TEN_SKILLS = tuple(f"skill{i}" for i in range(10))


def _stale_manifest_root(tmp_path: Path) -> Path:
    """A plugin root listing ten core skills whose manifest carries a stale pin for an unrelated file."""
    import hashlib
    import json

    root = tmp_path / "installed"
    files = {f"skills/{n}/SKILL.md": f"{n}\n" for n in _TEN_SKILLS}
    files["skills/codex-core-skills.txt"] = "# core\n" + "".join(f"{n}\n" for n in _TEN_SKILLS)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="")
    paths = {rel: hashlib.sha1(b"blob %d\0" % len(t.encode()) + t.encode()).hexdigest() for rel, t in files.items()}
    paths[".claude-plugin/plugin.json"] = "ef9603ea" + "0" * 32
    (root / ".coordinator").mkdir()
    (root / ".coordinator" / "expected-manifest.json").write_text(json.dumps({"schema": 1, "paths": paths}), encoding="utf-8")
    return root


def test_mismatched_manifest_installed_root_projects_all_ten_skills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    root = _stale_manifest_root(tmp_path)
    monkeypatch.setattr(cse, "live_plugin_root", lambda: "")
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(root))
    monkeypatch.setattr(cse, "installed_plugin_root", lambda: "")
    projection = cse.project_core_skills(tmp_path / "home", {})
    receipt = cse.projection_receipt(projection)
    assert receipt["status"] == "projected" and receipt["reason"] == ""
    assert sorted(receipt["skills"]) == sorted(_TEN_SKILLS)
    assert os.path.normcase(receipt["root"]) == os.path.normcase(str(root))


def _stale_breadcrumb_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, breadcrumb: str = "0.1.10") -> dict[str, Path]:
    """A box whose registry installs 0.1.13 and whose breadcrumb (CRLF-terminated) names the 0.1.<breadcrumb> cache."""
    import json
    import shutil

    from coordinator_core.codex_runner import codex_spawn_env as cse

    seed = _stale_manifest_root(tmp_path / "seed")
    claude = tmp_path / "claude"
    cache = claude / "plugins" / "cache" / "agent-coordinator" / "coordinator"
    roots = {"old": cache / "0.1.10", "new": cache / "0.1.13", "checkout": tmp_path / "checkout"}
    for root in roots.values():
        shutil.copytree(seed, root)
    registry = {"plugins": {"coordinator@agent-coordinator": [{"version": "0.1.13", "installPath": str(roots["new"])}]}}
    (claude / "plugins" / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")
    named = roots["old"] if breadcrumb == "0.1.10" else roots["new"]
    (claude / ".coordinator-plugin-root").write_bytes(str(named).encode() + b"\r\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(roots["new"]))
    monkeypatch.setattr(cse, "installed_plugin_root", lambda: "")
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", lambda *, environ=None, repo_root=None: None)
    monkeypatch.setattr(cse, "check_pwsh_launchable", lambda env: None)
    return roots


def test_stale_breadcrumb_is_rejected_and_the_next_trusted_rung_is_selected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _stale_breadcrumb_box(tmp_path, monkeypatch)
    root, rung, trail = cse.select_plugin_root({})
    assert (rung, os.path.normcase(root)) == ("installed_cache", os.path.normcase(str(roots["new"])))
    rejected = [t for t in trail if t.startswith("live_root|")]
    assert len(rejected) == 1 and rejected[0].startswith(f"live_root|{roots['old']}|rejected:older-than-installed")


def test_launch_projection_record_and_child_root_follow_the_trusted_rung(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _stale_breadcrumb_box(tmp_path, monkeypatch)
    real = tmp_path / "real-codex"
    real.mkdir()
    env: dict[str, str] = {}
    _, projection = cse.shape_codex_child_launch(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(real)})
    assert projection.status == "projected" and projection.rung == "installed_cache"
    assert os.path.normcase(env["CLAUDE_PLUGIN_ROOT"]) == os.path.normcase(str(roots["new"]))
    record_path = next(Path(env["CODEX_HOME"]).glob("skills-projection.*.json"))
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert any(c.startswith(f"live_root|{roots['old']}|rejected:") for c in record["candidates"])


def test_breadcrumb_naming_the_installed_cache_is_trusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _stale_breadcrumb_box(tmp_path, monkeypatch, breadcrumb="0.1.13")
    root, rung, trail = cse.select_plugin_root({})
    assert (rung, os.path.normcase(root)) == ("live_root", os.path.normcase(str(roots["new"])))
    assert not any("rejected" in t for t in trail)


def test_pin_wins_over_a_stale_inherited_child_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _stale_breadcrumb_box(tmp_path, monkeypatch)
    root, rung, trail = cse.select_plugin_root({"CLAUDE_PLUGIN_ROOT": str(roots["old"])}, roots["checkout"])
    assert (rung, root) == ("plugin_root", str(roots["checkout"]))
    assert trail[0].startswith(f"CLAUDE_PLUGIN_ROOT|{roots['old']}|rejected:older-than-installed")


def test_pin_against_a_trusted_differing_child_root_is_root_split(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _stale_breadcrumb_box(tmp_path, monkeypatch)
    other = tmp_path / "other-checkout"
    other.mkdir()
    for child in (roots["new"], other):
        chosen = cse.select_plugin_root({"CLAUDE_PLUGIN_ROOT": str(child)}, roots["checkout"])
        assert not isinstance(chosen, tuple) and chosen.status == cse.ROOT_SPLIT


def _ordered_ladder_stubs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, live_cache: bool = False) -> dict[str, Path]:
    """Every ladder rung stubbed to one tmp root; the live root is a `plugins/cache` root when `live_cache`."""
    from coordinator_core.codex_runner import codex_spawn_env as cse

    seed = _stale_manifest_root(tmp_path / "seed")
    import shutil

    roots = {name: tmp_path / name for name in ("live", "content", "registry", "cache", "plugin")}
    if live_cache:
        roots["live"] = tmp_path / "home" / ".claude" / "plugins" / "cache" / "agent-coordinator" / "coordinator" / "0.1.14"
    for root in roots.values():
        shutil.copytree(seed, root)
    monkeypatch.setattr(cse, "judge_plugin_root", lambda root, **kw: (True, ""))
    monkeypatch.setattr(cse, "live_plugin_root", lambda: str(roots["live"]))
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", lambda *, environ=None, repo_root=None: str(roots["content"]))
    monkeypatch.setattr(cse, "registry_install_root", lambda **kw: str(roots["registry"]))
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(roots["cache"]))
    monkeypatch.setattr(cse, "installed_plugin_root", lambda: str(roots["plugin"]))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    return roots


def test_ladder_lookup_order_is_content_live_cache_registry_cache_plugin_for_a_cache_breadcrumb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    _ordered_ladder_stubs(tmp_path, monkeypatch, live_cache=True)
    rungs = [rung for _root, rung in cse._ladder_candidates({})]
    assert rungs == ["content_root", "live_root", "registry_install", "installed_cache", "installed_plugin"]


def test_ladder_keeps_a_checkout_breadcrumb_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    _ordered_ladder_stubs(tmp_path, monkeypatch)
    rungs = [rung for _root, rung in cse._ladder_candidates({})]
    assert rungs == ["live_root", "content_root", "registry_install", "installed_cache", "installed_plugin"]


def test_a_checkout_breadcrumb_is_taken_before_the_content_root_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _ordered_ladder_stubs(tmp_path, monkeypatch)

    def _boom(*_a, **_k):
        raise AssertionError("content_root looked up before a checkout breadcrumb was taken")

    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", _boom)
    assert next(cse._ladder_candidates({})) == (str(roots["live"]), "live_root")


def _checkout_and_breadcrumb_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, breadcrumb: str, checkout: bool) -> dict[str, Path]:
    """The stale-breadcrumb box (registry installs 0.1.13) plus HOME and USERPROFILE on the tmp home, with the content
    ladder yielding the configured checkout when `checkout`, else nothing."""
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _stale_breadcrumb_box(tmp_path, monkeypatch, breadcrumb=breadcrumb)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    content = str(roots["checkout"]) if checkout else None
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", lambda *, environ=None, repo_root=None: content)
    return roots


def test_fresh_trusted_cache_breadcrumb_defers_to_a_configured_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _checkout_and_breadcrumb_box(tmp_path, monkeypatch, breadcrumb="0.1.13", checkout=True)
    root, rung, trail = cse.select_plugin_root({})
    assert (rung, os.path.normcase(root)) == ("content_root", os.path.normcase(str(roots["checkout"])))
    deferred = [t for t in trail if "|deferred:" in t]
    assert len(deferred) == 1 and deferred[0].startswith(f"live_root|{roots['new']}|deferred:")
    assert "configured checkout" in deferred[0]
    assert trail[-1] == f"content_root|{roots['checkout']}|selected"


def test_cache_breadcrumb_is_still_selected_when_no_checkout_is_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _checkout_and_breadcrumb_box(tmp_path, monkeypatch, breadcrumb="0.1.13", checkout=False)
    root, rung, trail = cse.select_plugin_root({})
    assert (rung, os.path.normcase(root)) == ("live_root", os.path.normcase(str(roots["new"])))
    assert not any("deferred" in t for t in trail)


def test_case_d_stale_breadcrumb_without_a_checkout_selects_the_registry_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _checkout_and_breadcrumb_box(tmp_path, monkeypatch, breadcrumb="0.1.10", checkout=False)
    root, rung, trail = cse.select_plugin_root({})
    assert (rung, os.path.normcase(root)) == ("installed_cache", os.path.normcase(str(roots["new"])))
    assert any(t.startswith(f"live_root|{roots['old']}|rejected:older-than-installed") for t in trail)


def test_a_breadcrumb_naming_a_checkout_wins_over_the_content_root_rung(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    import shutil

    roots = _checkout_and_breadcrumb_box(tmp_path, monkeypatch, breadcrumb="0.1.13", checkout=True)
    other = tmp_path / "breadcrumb-checkout"
    shutil.copytree(roots["checkout"], other)
    monkeypatch.setattr(cse, "live_plugin_root", lambda: str(other))
    root, rung, trail = cse.select_plugin_root({})
    assert (rung, os.path.normcase(root)) == ("live_root", os.path.normcase(str(other)))
    assert not any("deferred" in t for t in trail)


def test_an_explicit_pin_and_child_root_ignore_the_deferral(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _checkout_and_breadcrumb_box(tmp_path, monkeypatch, breadcrumb="0.1.13", checkout=True)
    assert cse.select_plugin_root({}, roots["new"])[:2] == (str(roots["new"]), "plugin_root")
    assert cse.select_plugin_root({"CLAUDE_PLUGIN_ROOT": str(roots["new"])})[:2] == (str(roots["new"]), "CLAUDE_PLUGIN_ROOT")


def test_a_pinned_root_never_reaches_the_ladder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _ordered_ladder_stubs(tmp_path, monkeypatch)

    def _boom(*_a, **_k):
        raise AssertionError("ladder consulted despite a pinned root")

    for name in ("live_plugin_root", "resolve_content_root_spawn_free", "registry_install_root", "installed_cache_plugin_root"):
        monkeypatch.setattr(cse, name, _boom)
    assert [c for c in cse._root_candidates({"CLAUDE_PLUGIN_ROOT": str(roots["live"])})] == [(str(roots["live"]), "CLAUDE_PLUGIN_ROOT")]
    assert [c for c in cse._root_candidates({}, roots["cache"])] == [(str(roots["cache"]), "plugin_root")]


def test_a_cache_never_reaches_the_content_root_rung_and_registry_install_picks_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _stale_breadcrumb_box(tmp_path, monkeypatch)
    monkeypatch.setattr(cse, "live_plugin_root", lambda: "")
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", lambda *, environ=None, repo_root=None: str(roots["new"]))
    child_env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}
    root, rung, trail = cse.select_plugin_root(child_env)
    assert (rung, os.path.normcase(root)) == ("registry_install", os.path.normcase(str(roots["new"])))
    assert not any(t.startswith("content_root|") for t in trail)


def _scoped_registry_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries) -> dict[str, Path]:
    """A claude home whose registry holds `entries(roots)` and whose every other ladder rung is stubbed empty."""
    import json
    import shutil

    from coordinator_core.codex_runner import codex_spawn_env as cse

    seed = _stale_manifest_root(tmp_path / "seed")
    claude = tmp_path / "claude"
    cache = claude / "plugins" / "cache" / "agent-coordinator" / "coordinator"
    roots = {"user": cache / "0.1.10", "proj": cache / "0.1.12", "newer": cache / "0.1.20", "repo": tmp_path / "repo", "claude": claude}
    for name in ("user", "proj", "newer"):
        shutil.copytree(seed, roots[name])
    roots["repo"].mkdir()
    (claude / "plugins").mkdir(parents=True, exist_ok=True)
    (claude / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"coordinator@agent-coordinator": entries(roots)}}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(cse, "live_plugin_root", lambda: "")
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: "")
    monkeypatch.setattr(cse, "installed_plugin_root", lambda: "")
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", lambda *, environ=None, repo_root=None: None)
    monkeypatch.setattr(cse, "check_pwsh_launchable", lambda env: None)
    return roots


def _user_and_project(roots: dict[str, Path]) -> list[dict]:
    user = {"scope": "user", "version": "0.1.10", "installPath": str(roots["user"])}
    proj = {"scope": "project", "version": "0.1.12", "installPath": str(roots["proj"]), "projectPath": str(roots["repo"])}
    return [user, proj]


def _user_and_foreign_newer(roots: dict[str, Path]) -> list[dict]:
    user = {"scope": "user", "version": "0.1.10", "installPath": str(roots["user"])}
    foreign = {"scope": "project", "version": "0.1.20", "installPath": str(roots["newer"]), "projectPath": str(roots["repo"].parent / "elsewhere")}
    return [user, foreign]


def test_matching_project_record_wins_through_select_plugin_root_and_the_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _scoped_registry_box(tmp_path, monkeypatch, _user_and_project)
    child = {"CLAUDE_CONFIG_DIR": str(roots["claude"])}
    root, rung, _trail = cse.select_plugin_root(child, None, roots["repo"])
    assert (rung, os.path.normcase(root)) == ("registry_install", os.path.normcase(str(roots["proj"])))
    root, rung, _trail = cse.select_plugin_root(child)
    assert (rung, os.path.normcase(root)) == ("registry_install", os.path.normcase(str(roots["user"])))

    real = tmp_path / "real-codex"
    real.mkdir()
    env: dict[str, str] = dict(child)
    _, projection = cse.shape_codex_child_launch(env, writable_root=roots["repo"], environ={"CODEX_HOME": str(real)})
    assert projection.status == "projected" and projection.rung == "registry_install"
    assert os.path.normcase(projection.root) == os.path.normcase(str(roots["proj"]))
    assert os.path.normcase(env["CLAUDE_PLUGIN_ROOT"]) == os.path.normcase(str(roots["proj"]))


def test_project_record_for_another_repo_is_not_selected_and_does_not_age_the_user_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import codex_spawn_env as cse

    roots = _scoped_registry_box(tmp_path, monkeypatch, _user_and_foreign_newer)
    child = {"CLAUDE_CONFIG_DIR": str(roots["claude"])}
    root, rung, trail = cse.select_plugin_root(child, None, roots["repo"])
    assert (rung, os.path.normcase(root)) == ("registry_install", os.path.normcase(str(roots["user"])))
    assert not any("older-than-installed" in t for t in trail)
    assert not any(os.path.normcase(str(roots["newer"])) in os.path.normcase(t) and t.endswith("selected") for t in trail)
    assert cse.judge_plugin_root(str(roots["user"]), repo_root=roots["repo"])[0] is True


@pytest.mark.parametrize("old, new", [
    ("/home/me/.codex/hooks.json", "/run/codex-home/hooks.json"),
    ('/home/a "b"\\c/hooks.json', "/run/é\\d/hooks.json"),
])
def test_hook_trust_follows_the_copy_when_codex_wrote_double_quoted_keys(old, new):
    """Codex's own spelling on macOS and Linux; an unmoved key leaves the copied hook guard untrusted."""
    text = "".join(f'[hooks.state.{json.dumps(p + ":pre_tool_use:0:0")}]\ntrusted_hash = "sha256:aa"\n' for p in (old, "/other/hooks.json"))
    keys = set(tomllib.loads(rekey_hook_trust(text, Path(old), Path(new)))["hooks"]["state"])
    assert keys == {f"{Path(new)}:pre_tool_use:0:0", "/other/hooks.json:pre_tool_use:0:0"}
